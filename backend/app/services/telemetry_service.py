from datetime import datetime, timezone, timedelta
from typing import List, Dict, Any, Optional
from collections import deque
import io
import csv
import asyncio
import logging
import time
from fastapi import WebSocket

from app.models.schemas import TelemetryPayload, TelemetryBatchPayload, ActuatorStates, ShedOverview
from app.services.rules_engine import rules_engine, STAGE_THRESHOLDS
from app.services.weather_service import weather_service
from app.core.config import settings
from app.services.db_service import (
    save_telemetry_reading,
    save_telemetry_batch,
    get_telemetry_history_from_db,
    get_latest_telemetry_reading_from_db,
    get_farmers_by_shed_id,
    create_device_command,
    acknowledge_device_command,
    update_device_heartbeat,
    get_devices_by_shed,
    get_shed_settings,
    save_shed_settings,
)
from app.services.whatsapp_alerts import alert_service
from app.services.voice_service import voice_service
from app.services.firestore_service import firestore_service

logger = logging.getLogger(__name__)


class ConnectionManager:
    """
    Manages active WebSocket and SSE connections for real-time telemetry streaming.
    Supports channel-based shed subscriptions and broadcast fan-out.
    """
    def __init__(self):
        # shed_id -> list of active WebSocket connections
        self.shed_connections: Dict[str, List[WebSocket]] = {}
        self.global_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket, shed_id: Optional[str] = None):
        await websocket.accept()
        if shed_id:
            if shed_id not in self.shed_connections:
                self.shed_connections[shed_id] = []
            self.shed_connections[shed_id].append(websocket)
        else:
            self.global_connections.append(websocket)

    def disconnect(self, websocket: WebSocket, shed_id: Optional[str] = None):
        if shed_id and shed_id in self.shed_connections:
            if websocket in self.shed_connections[shed_id]:
                self.shed_connections[shed_id].remove(websocket)
        if websocket in self.global_connections:
            self.global_connections.remove(websocket)

    async def broadcast_to_shed(self, shed_id: str, message: dict):
        targets = list(self.shed_connections.get(shed_id, [])) + list(self.global_connections)
        for connection in targets:
            try:
                await connection.send_json(message)
            except Exception:
                self.disconnect(connection, shed_id)

    async def broadcast(self, message: dict):
        all_conns = list(self.global_connections)
        for conns in self.shed_connections.values():
            all_conns.extend(conns)
        for connection in set(all_conns):
            try:
                await connection.send_json(message)
            except Exception:
                pass

    def broadcast_sync(self, message: dict):
        """Non-blocking schedule of broadcast if event loop is running."""
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                shed_id = message.get("shed_id")
                if shed_id:
                    asyncio.create_task(self.broadcast_to_shed(shed_id, message))
                else:
                    asyncio.create_task(self.broadcast(message))
        except Exception:
            pass


# A board's live report counts as current for this long (it reports at least once a minute).
LIVE_REPORT_SECONDS = 180.0
# Live readings stay in memory; the database gets one this often, or at once when a relay switches.
TELEMETRY_PERSIST_SECONDS = 60.0
MAX_METRICS = 32


class TelemetryService:
    def __init__(self):
        # In-memory session cache for active control overrides (setpoints, manual actuators)
        self.sheds: Dict[str, Dict[str, Any]] = {}
        # Bounded historical ring buffer (Max 1000 items in RAM to prevent OOM)
        self.history: deque = deque(maxlen=1000)
        self.ws_manager = ConnectionManager()
        self._shed_farmer_cache: Dict[str, Dict[str, Any]] = {}

    def _get_or_create_shed(self, shed_id: str) -> Dict[str, Any]:
        if shed_id not in self.sheds:
            self.sheds[shed_id] = {
                "current_stage": 3,
                "is_auto_mode": True,
                "temp_target": 26.0,
                "humidity_target": 75.0,
                "air_quality_target": 80.0,
                "light_lux_target": 25.0,
                "actuators": ActuatorStates(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        return self.sheds[shed_id]

    @staticmethod
    def _normalize_actuators(act: ActuatorStates) -> ActuatorStates:
        cooler = bool(getattr(act, "cooler", False))
        heater = bool(getattr(act, "heater", False))
        if cooler and heater:
            heater = False
        fan = bool(getattr(act, "fan", False))
        light_brightness = max(0, min(100, int(getattr(act, "light_brightness", 0) or 0)))
        light = bool(getattr(act, "light", False))
        if not light:
            light_brightness = 0
        return ActuatorStates(
            cooler=cooler,
            motor=cooler,
            fan=fan,
            heater=heater,
            light=light,
            light_brightness=light_brightness,
        )

    @staticmethod
    def _actuators_to_dict(act: ActuatorStates) -> Dict[str, Any]:
        cooler = bool(getattr(act, "cooler", False))
        heater = bool(getattr(act, "heater", False)) and not cooler
        light = bool(getattr(act, "light", False))
        light_brightness = max(0, min(100, int(getattr(act, "light_brightness", 0) or 0))) if light else 0
        return {
            "cooler": cooler,
            "motor": cooler,
            "fan": bool(getattr(act, "fan", False)),
            "heater": heater,
            "light": light,
            "light_brightness": light_brightness,
        }

    def _hydrate_shed_from_firestore(self, shed_id: str) -> Dict[str, Any]:
        already_cached = shed_id in self.sheds
        session = self._get_or_create_shed(shed_id)
        if already_cached:
            return session
        try:
            fs_doc = firestore_service.get_shed_actuators(shed_id)
            if fs_doc:
                act_map = fs_doc.get("actuators")
                if not isinstance(act_map, dict) or not act_map:
                    lr = fs_doc.get("latest_reading")
                    act_map = lr if isinstance(lr, dict) else {}
                if act_map:
                    cooler = bool(act_map.get("cooler", False))
                    heater = bool(act_map.get("heater", False))
                    if cooler and heater:
                        heater = False
                    lb = max(0, min(100, int(act_map.get("light_brightness", 0) or 0)))
                    light = bool(act_map.get("light", lb > 0))
                    if not light:
                        lb = 0
                    session["actuators"] = ActuatorStates(
                        cooler=cooler,
                        motor=cooler,
                        fan=bool(act_map.get("fan", False)),
                        heater=heater,
                        light=light,
                        light_brightness=lb,
                    )
                if "is_auto_mode" in fs_doc:
                    session["is_auto_mode"] = bool(fs_doc["is_auto_mode"])
                if fs_doc.get("temp_target") is not None:
                    session["temp_target"] = float(fs_doc["temp_target"])
                if fs_doc.get("humidity_target") is not None:
                    session["humidity_target"] = float(fs_doc["humidity_target"])
                if fs_doc.get("is_advanced_mode") is not None:
                    session["is_advanced_mode"] = bool(fs_doc["is_advanced_mode"])
                stage = fs_doc.get("current_stage")
                if isinstance(stage, int) and stage in STAGE_THRESHOLDS:
                    session["current_stage"] = stage
                for key in ("air_quality_target", "light_lux_target"):
                    if fs_doc.get(key) is not None:
                        session[key] = float(fs_doc[key])
                if fs_doc.get("updated_at"):
                    session["updated_at"] = fs_doc["updated_at"]
                settings_doc = fs_doc.get("settings")
                if isinstance(settings_doc, dict):
                    if "is_auto_mode" not in fs_doc and "is_auto_mode" in settings_doc:
                        session["is_auto_mode"] = bool(settings_doc["is_auto_mode"])
                    if settings_doc.get("custom_temp_target") is not None and fs_doc.get("temp_target") is None:
                        session["temp_target"] = float(settings_doc["custom_temp_target"])
                    if settings_doc.get("custom_hum_target") is not None and fs_doc.get("humidity_target") is None:
                        session["humidity_target"] = float(settings_doc["custom_hum_target"])
                self._adopt_cloud_settings(shed_id, fs_doc)
        except Exception as e:
            logger.debug("Firestore hydrate shed notice: %s", e)
        return session

    @staticmethod
    def _resolve_control(shed_id: str, session: Dict[str, Any]) -> Dict[str, Any]:
        """
        The one place that decides mode and thresholds for a shed: the farmer's own values in
        advanced mode, otherwise the standard for the current growth stage.
        """
        stage = session.get("current_stage") or 3
        defaults = STAGE_THRESHOLDS.get(stage, STAGE_THRESHOLDS[3])
        cfg = get_shed_settings(shed_id)
        if cfg:
            advanced = bool(cfg.get("is_advanced_mode", False))
            auto = bool(cfg.get("is_auto_mode", True))
            temp, hum = cfg.get("custom_temp_target"), cfg.get("custom_hum_target")
            air, lux = cfg.get("custom_air_quality_target"), cfg.get("custom_light_lux_target")
        else:
            advanced = bool(session.get("is_advanced_mode", False))
            auto = bool(session.get("is_auto_mode", True))
            temp, hum = session.get("temp_target"), session.get("humidity_target")
            air, lux = session.get("air_quality_target"), session.get("light_lux_target")

        if not advanced or temp is None:
            temp = round((defaults["temp_min"] + defaults["temp_max"]) / 2.0, 1)
            hum = round((defaults["hum_min"] + defaults["hum_max"]) / 2.0, 1)
        lux = float(lux or 25.0)
        if not advanced and stage == 5:
            lux = min(lux, 10.0)  # spinning larvae need dim light
        return {
            "is_advanced_mode": advanced,
            "is_auto_mode": auto,
            "temp_target": float(temp),
            "humidity_target": float(hum or 75.0),
            "air_quality_target": float(air or 80.0),
            "light_lux_target": lux,
        }

    def _adopt_cloud_settings(self, shed_id: str, data: Dict[str, Any]) -> None:
        """The app also writes sheds/{id} directly. Take its mode and thresholds over into the settings store."""
        if "is_auto_mode" not in data:
            return
        cfg = get_shed_settings(shed_id) or {}
        advanced = bool(data.get("is_advanced_mode", cfg.get("is_advanced_mode", False)))
        wanted = {
            "is_advanced_mode": advanced,
            "is_auto_mode": bool(data["is_auto_mode"]),
            "custom_temp_target": cfg.get("custom_temp_target"),
            "custom_hum_target": cfg.get("custom_hum_target"),
            "custom_air_quality_target": data.get("air_quality_target") or cfg.get("custom_air_quality_target") or 80.0,
            "custom_light_lux_target": data.get("light_lux_target") or cfg.get("custom_light_lux_target") or 25.0,
            "custom_light_brightness": cfg.get("custom_light_brightness") or 0,
        }
        if advanced:
            wanted["custom_temp_target"] = data.get("temp_target") or wanted["custom_temp_target"]
            wanted["custom_hum_target"] = data.get("humidity_target") or wanted["custom_hum_target"]
        if any(cfg.get(key) != value for key, value in wanted.items()):
            save_shed_settings(shed_id=shed_id, updated_by="cloud_sync", sync_firestore=False, **wanted)

    def set_edge_control(self, shed_id: str, enabled: bool) -> None:
        """Remembers whether this shed's board runs the thresholds itself (firmware 1.1 and later)."""
        self._get_or_create_shed(shed_id)["edge_control"] = enabled

    @staticmethod
    def _clean_metrics(raw: Any) -> Dict[str, Any]:
        if not isinstance(raw, dict):
            return {}
        items = [(str(k)[:40], v) for k, v in raw.items() if isinstance(v, (bool, int, float))]
        return dict(items[:MAX_METRICS])

    @staticmethod
    def _live_metrics(session: Dict[str, Any]) -> Dict[str, Any]:
        live = session.get("live")
        if live and time.monotonic() - live["at"] <= LIVE_REPORT_SECONDS:
            return live["metrics"]
        return {}

    @staticmethod
    def _describe_edge_status(
        act: ActuatorStates, metrics: Dict[str, Any], *, temp: float, hum: float, air: float, control: Dict[str, Any]
    ) -> Optional[tuple[str, str, str]]:
        """Status text for what the board is really doing, or None when nothing special is running."""
        if metrics.get("temp_hum_ok") is False:
            return (
                "CRITICAL",
                "Temperature Sensor Not Responding",
                "Check the DHT11 wiring. Heater and cooler stay off until it works again.",
            )
        target = control["temp_target"]
        if act.cooler:
            return ("TOO_WARM", "Too Warm — Cooling Active",
                    f"Shed is {temp:.1f}°C (target {target:.1f}°C). Water pump and fan are running.")
        if act.heater:
            return ("TOO_COOL", "Too Cool — Heating Active",
                    f"Shed is {temp:.1f}°C (target {target:.1f}°C). Heater is running.")
        if act.fan and metrics.get("air_ok") and air < control["air_quality_target"] + 4.0:
            return ("AIR_LOW", "Air Quality Low — Ventilation Active",
                    f"Air quality is {air:.0f}% (target {control['air_quality_target']:.0f}%). Fan is running.")
        if act.fan:
            return ("HIGH_HUMIDITY", "Too Humid — Ventilation Active",
                    f"Humidity is {hum:.0f}% (target {control['humidity_target']:.0f}%). Fan is running.")
        return None

    def record_device_report(
        self, shed_id: str, device_id: str, data: Dict[str, Any], firmware_version: str = "1.0.0"
    ) -> None:
        """Takes one TELEMETRY frame from a board, including frames where some sensors are not working."""
        edge = bool(data.get("edge_control"))
        metrics = self._clean_metrics(data.get("metrics"))
        reported = data.get("actuators")
        actuators = None
        if edge and isinstance(reported, dict):
            actuators = self._normalize_actuators(ActuatorStates(**{
                key: reported[key] for key in ActuatorStates.model_fields if reported.get(key) is not None
            }))

        if data.get("temperature") is not None and data.get("humidity") is not None:
            # A sensor that is silent stays None on new boards; old firmware always sends a number.
            self.record_reading(TelemetryPayload(
                shed_id=shed_id,
                device_id=device_id,
                temperature=float(data["temperature"]),
                humidity=float(data["humidity"]),
                air_quality=data.get("air_quality", None if edge else 88.0),
                light_lux=data.get("light_lux", None if edge else 22.0),
                outside_temperature=data.get("outside_temperature"),
                outside_humidity=data.get("outside_humidity"),
                sequence_number=data.get("sequence_number"),
                firmware_version=firmware_version,
                edge_control=edge,
                actuators=actuators,
                metrics=metrics,
            ))
            return
        if not edge:
            return

        # No temperature: nothing to store in the history, but keep air, light and relay state live.
        session = self._hydrate_shed_from_firestore(shed_id)
        session["edge_control"] = True
        session["live"] = {"at": time.monotonic(), "metrics": metrics}
        if actuators is not None and self._resolve_control(shed_id, session)["is_auto_mode"]:
            session["actuators"] = actuators
        session["latest_reading"] = {
            "indoor_temp": 0.0,
            "indoor_hum": 0.0,
            **(session.get("latest_reading") or {}),
            "shed_id": shed_id,
            "timestamp": datetime.now(timezone.utc),
            "air_quality": data.get("air_quality"),
            "light_lux": data.get("light_lux"),
        }
        session["latest_reading_at"] = time.monotonic()

    def set_auto_mode(self, shed_id: str, is_auto: bool, caller_user: Optional[str] = "operator") -> ShedOverview:
        """Switches between automatic and manual while keeping the thresholds as they are."""
        session = self._hydrate_shed_from_firestore(shed_id)
        control = self._resolve_control(shed_id, session)
        return self.update_setpoints(
            shed_id=shed_id,
            is_auto=is_auto,
            is_advanced_mode=control["is_advanced_mode"],
            temp_target=control["temp_target"],
            hum_target=control["humidity_target"],
            air_quality_target=control["air_quality_target"],
            light_lux_target=control["light_lux_target"],
            caller_user=caller_user,
        )

    def record_reading(self, payload: TelemetryPayload) -> ShedOverview:
        """
        Ultra-low-latency telemetry ingestion path.
        Processes rules, persists reading, evaluates variation alerts in background,
        and constructs overview directly without synchronous upstream HTTP or DB roundtrips.
        """
        session = self._hydrate_shed_from_firestore(payload.shed_id)
        edge = payload.edge_control
        if not edge and payload.device_id is None and self._live_metrics(session):
            # A real board is reporting this shed; a copy without a device ID must not overwrite it.
            return self.get_shed_overview(payload.shed_id)
        current_stage = session.get("current_stage", 3)

        control = self._resolve_control(payload.shed_id, session)
        is_advanced_mode = control["is_advanced_mode"]
        is_auto_mode = control["is_auto_mode"]
        temp_target = control["temp_target"]
        hum_target = control["humidity_target"]
        air_quality_target = control["air_quality_target"]
        light_lux_target = control["light_lux_target"]
        air_quality = payload.air_quality if payload.air_quality is not None else (0.0 if edge else 88.0)
        light_lux = payload.light_lux if payload.light_lux is not None else (0.0 if edge else 22.0)

        current_act = self._normalize_actuators(session.get("actuators", ActuatorStates()))

        # Evaluate deterministic rules engine
        status, headline, subline, next_actuators, photo_mode = rules_engine.evaluate(
            current_temp=payload.temperature,
            current_hum=payload.humidity,
            outside_temp=payload.outside_temperature or 30.0,
            stage=current_stage,
            is_auto_mode=is_auto_mode,
            current_actuators=current_act,
            is_advanced_mode=is_advanced_mode,
            manual_temp_target=temp_target,
            manual_hum_target=hum_target,
            current_air_quality=air_quality_target if payload.air_quality is None else air_quality,
            current_light_lux=light_lux_target if payload.light_lux is None else light_lux,
            air_quality_target=air_quality_target,
            light_lux_target=light_lux_target
        )
        next_actuators = self._normalize_actuators(next_actuators)
        alert_status = status
        if edge and payload.actuators is not None:
            # The board has already decided from the same thresholds; its relays are the truth.
            next_actuators = self._normalize_actuators(payload.actuators)
            if is_auto_mode:
                status, headline, subline = self._describe_edge_status(
                    next_actuators, payload.metrics or {},
                    temp=payload.temperature, hum=payload.humidity, air=air_quality, control=control,
                ) or (status, headline, subline)
        active_act = next_actuators if is_auto_mode else current_act
        active_dict = self._actuators_to_dict(active_act)

        reading_record = {
            "shed_id": payload.shed_id,
            "timestamp": payload.timestamp or datetime.now(timezone.utc),
            "indoor_temp": payload.temperature,
            "indoor_hum": payload.humidity,
            "air_quality": air_quality,
            "light_lux": light_lux,
            "outside_temp": payload.outside_temperature,
            "outside_hum": payload.outside_humidity,
            "cooler": active_dict["cooler"],
            "motor": active_dict["motor"],
            "heater": active_dict["heater"],
            "fan": active_dict["fan"],
            "light": active_dict["light"],
            "light_brightness": active_dict["light_brightness"],
            "mode": "AUTO" if is_auto_mode else "MANUAL"
        }

        prev_dict = self._actuators_to_dict(current_act)
        now_mono = time.monotonic()
        session["latest_reading"] = dict(reading_record)
        if edge:
            session["edge_control"] = True
            session["live"] = {"at": now_mono, "metrics": self._clean_metrics(payload.metrics)}
            # None marks a sensor without a reading, which 0.0 could not.
            session["latest_reading"].update(air_quality=payload.air_quality, light_lux=payload.light_lux)
        session["latest_reading_at"] = now_mono

        # Persist reading to Firestore (Primary) & L1/PostgreSQL
        relays_switched = any(active_dict[k] != prev_dict[k] for k in ("cooler", "heater", "fan", "light"))
        persist_due = now_mono - session.get("persisted_at", float("-inf")) >= TELEMETRY_PERSIST_SECONDS
        if not edge or relays_switched or persist_due:
            session["persisted_at"] = now_mono
            self.history.append(reading_record)
            stored = dict(session["latest_reading"])
            if payload.device_id:
                stored["device_id"] = payload.device_id
            if edge and payload.metrics:
                stored["metrics"] = self._clean_metrics(payload.metrics)
            try:
                firestore_service.record_telemetry(payload.shed_id, stored)
            except Exception as e:
                logger.debug("Firestore telemetry record fallback: %s", e)
            save_telemetry_reading(reading_record)

        # Update device heartbeat & sequence tracking if device_id supplied
        # (boards on the WebSocket already had theirs updated by the IoT router)
        if payload.device_id and not edge:
            try:
                update_device_heartbeat(payload.device_id, payload.sequence_number)
            except Exception:
                pass

        session["actuators"] = active_act
        session["photoperiod_mode"] = photo_mode
        session["updated_at"] = datetime.now(timezone.utc).isoformat()
        if is_auto_mode and active_dict != prev_dict:
            try:
                auto_state = {
                    "actuators": active_dict,
                    "is_auto_mode": True,
                    "temp_target": temp_target,
                    "humidity_target": hum_target,
                }
                if edge:
                    # The board did this itself; the Firestore watcher must not send it back.
                    from app.services.iot_push_hub import iot_push_hub
                    iot_push_hub.mark_shed_cloud_state(payload.shed_id, auto_state)
                firestore_service.update_shed_actuators(payload.shed_id, auto_state)
            except Exception as e:
                logger.debug("Firestore auto actuator sync notice: %s", e)

        # Check for temperature variation or microclimate anomaly
        if is_advanced_mode and temp_target is not None:
            target_temp_max = temp_target + 0.5
            target_temp_min = temp_target - 0.5
        else:
            thresholds = STAGE_THRESHOLDS.get(session.get("current_stage", 3), STAGE_THRESHOLDS[3])
            target_temp_max = thresholds.get("temp_max", 27.0)
            target_temp_min = thresholds.get("temp_min", 25.0)
        temp_deviation = abs(payload.temperature - temp_target)

        is_temp_varying = (
            alert_status in ["TOO_WARM", "TOO_COOL", "CRITICAL", "WARNING", "ALERT"]
            or payload.temperature > target_temp_max
            or payload.temperature < target_temp_min
            or payload.temperature >= 32.0
            or payload.temperature <= 18.0
            or temp_deviation >= 2.0
        )

        if is_temp_varying:
            try:
                farmers = get_farmers_by_shed_id(payload.shed_id)
                cooldown_sec = getattr(settings, "WHATSAPP_ALERT_COOLDOWN_SECONDS", 300)
                is_cooler_on = getattr(next_actuators, "cooler", False)
                is_heater_on = getattr(next_actuators, "heater", False)
                is_fan_on = getattr(next_actuators, "fan", False)

                for farmer in farmers:
                    recipient = farmer.get("whatsapp_number") or farmer.get("phone")
                    if not recipient or recipient == "N/A":
                        continue
                    farmer_name = farmer.get("full_name") or farmer.get("username", "Farmer")
                    farm_name = farmer.get("farm_name") or session.get("farm_name", f"Shed {payload.shed_id.upper()}")
                    farmer_lang = farmer.get("preferred_language", "en")

                    var_msg = alert_service.build_temperature_variation_alert(
                        farmer_name=farmer_name,
                        farm_name=farm_name,
                        shed_id=payload.shed_id,
                        current_temp=payload.temperature,
                        temp_target=temp_target,
                        temp_min=target_temp_min,
                        temp_max=target_temp_max,
                        current_hum=payload.humidity,
                        status=status,
                        headline=headline,
                        subline=subline,
                        cooler_active=is_cooler_on,
                        heater_active=is_heater_on,
                        fan_active=is_fan_on,
                        lang=farmer_lang,
                    )

                    voice_script = voice_service.build_voice_script(
                        farmer_name=farmer_name,
                        shed_id=payload.shed_id,
                        current_temp=payload.temperature,
                        temp_target=temp_target,
                        is_cooler_on=is_cooler_on,
                        is_heater_on=is_heater_on,
                        is_fan_on=is_fan_on,
                        lang=farmer_lang,
                    )
                    voice_url = voice_service.get_voice_url_for_text(voice_script, lang=farmer_lang)

                    alert_service.dispatch_in_background(
                        message=var_msg,
                        recipient=recipient,
                        voice_url=voice_url,
                        cooldown_key=f"temp_var:{payload.shed_id}:{farmer.get('id')}",
                        cooldown_seconds=cooldown_sec,
                    )
            except Exception as e:
                logger.error("Error dispatching temperature variation alerts: %s", e)

        # High-performance in-memory Overview assembly (<0.02ms)
        stage_name = STAGE_THRESHOLDS.get(current_stage, {}).get("name", f"Instar {current_stage}")
        farm_name = session.get("farm_name") or f"Shed {payload.shed_id.upper()}"
        region = session.get("region") or "Sericulture Shed"
        assigned_device_id, device_online, assignment_status = self._resolve_shed_device_summary(payload.shed_id)

        overview = ShedOverview(
            shed_id=payload.shed_id,
            farm_name=farm_name,
            region=region,
            overall_status=status,
            status_headline=headline,
            status_subline=subline,
            current_stage=current_stage,
            stage_name=stage_name,
            indoor_temp=payload.temperature,
            indoor_humidity=payload.humidity,
            indoor_air_quality=air_quality,
            indoor_light_lux=light_lux,
            outside_temp=payload.outside_temperature or 30.0,
            outside_humidity=payload.outside_humidity or 60.0,
            actuators=session["actuators"],
            is_auto_mode=is_auto_mode,
            temp_target=temp_target,
            humidity_target=hum_target,
            air_quality_target=air_quality_target,
            light_lux_target=light_lux_target,
            photoperiod_mode=photo_mode,
            assigned_device_id=assigned_device_id,
            device_online=device_online,
            assignment_status=assignment_status,
            last_updated=datetime.now(timezone.utc),
            metrics=self._live_metrics(session),
            edge_control=bool(session.get("edge_control")),
        )

        # Broadcast real-time update to WebSocket clients
        try:
            self.ws_manager.broadcast_sync({
                "type": "telemetry_update",
                "shed_id": payload.shed_id,
                "data": overview.model_dump() if hasattr(overview, "model_dump") else overview.dict()
            })
        except Exception:
            pass

        return overview

    def record_batch_readings(self, items: List[TelemetryPayload]) -> int:
        """
        High-throughput batch ingestion path.
        Takes hundreds/thousands of readings, saves them in one multi-row database write,
        and broadcasts latest states to active subscribers.
        """
        if not items:
            return 0

        records = []
        now_dt = datetime.now(timezone.utc)
        for item in items:
            session = self._get_or_create_shed(item.shed_id)
            current_stage = session.get("current_stage", 3)
            is_auto_mode = session.get("is_auto_mode", True)
            temp_target = session.get("temp_target", 26.0)
            hum_target = session.get("humidity_target", 75.0)
            current_act = session.get("actuators", ActuatorStates())

            status, _, _, next_actuators, photo_mode = rules_engine.evaluate(
                current_temp=item.temperature,
                current_hum=item.humidity,
                outside_temp=item.outside_temperature or 30.0,
                stage=current_stage,
                is_auto_mode=is_auto_mode,
                current_actuators=current_act,
                manual_temp_target=temp_target,
                manual_hum_target=hum_target,
            )
            session["actuators"] = next_actuators if is_auto_mode else current_act
            session["photoperiod_mode"] = photo_mode
            session["latest_reading"] = None  # superseded by the rows saved below

            records.append({
                "shed_id": item.shed_id,
                "timestamp": item.timestamp or now_dt,
                "indoor_temp": item.temperature,
                "indoor_hum": item.humidity,
                "air_quality": item.air_quality or 88.0,
                "light_lux": item.light_lux or 22.0,
                "outside_temp": item.outside_temperature,
                "outside_hum": item.outside_humidity,
                "cooler": next_actuators.cooler if is_auto_mode else current_act.cooler,
                "heater": next_actuators.heater if is_auto_mode else current_act.heater,
                "fan": next_actuators.fan if is_auto_mode else current_act.fan,
                "light": next_actuators.light if is_auto_mode else current_act.light,
                "light_brightness": next_actuators.light_brightness if is_auto_mode else current_act.light_brightness,
                "mode": "AUTO" if is_auto_mode else "MANUAL",
            })

        count = save_telemetry_batch(records)
        return count

    def get_shed_overview(
        self,
        shed_id: str,
        lat: Optional[float] = None,
        lon: Optional[float] = None,
        region_override: Optional[str] = None
    ) -> ShedOverview:
        # 1. Resolve farmer details from PostgreSQL or in-memory cache
        farm_name = None
        user_region = region_override
        farmer_lat = lat
        farmer_lon = lon
        user_stage = None

        try:
            from app.services.db_service import get_farmer_by_shed_id, get_db_cursor
            user = get_farmer_by_shed_id(shed_id)
            if user:
                if user.get("farm_name"):
                    farm_name = user["farm_name"]
                if user.get("region") and not user_region:
                    user_region = user["region"]
                if farmer_lat is None and user.get("latitude") is not None:
                    farmer_lat = float(user["latitude"])
                if farmer_lon is None and user.get("longitude") is not None:
                    farmer_lon = float(user["longitude"])

                # Save detected GPS coordinates from phone into DB profile if provided
                if lat is not None and lon is not None:
                    with get_db_cursor(commit=True) as cursor:
                        cursor.execute("""
                            UPDATE users 
                            SET latitude = %s, longitude = %s, region = COALESCE(%s, region)
                            WHERE id = %s
                        """, (lat, lon, region_override, user["id"]))
        except Exception:
            pass

        if not farm_name:
            farm_name = f"Shed {shed_id.upper()}"
        if not user_region:
            user_region = "Sericulture Shed"

        # 2. Fetch real-time weather dynamically from Open-Meteo for this exact phone location
        live_weather = weather_service.get_current_weather(
            lat=farmer_lat,
            lon=farmer_lon,
            region=user_region
        )
        outside_temp = float(live_weather["outside_temperature"])
        outside_hum = float(live_weather["outside_humidity"])
        display_region = region_override or live_weather.get("region") or user_region

        # 3. Retrieve real-time telemetry from database or L1 cache
        session = self._hydrate_shed_from_firestore(shed_id)
        current_stage = session.get("current_stage") or user_stage or 3

        control = self._resolve_control(shed_id, session)
        is_advanced_mode = control["is_advanced_mode"]
        is_auto_mode = control["is_auto_mode"]
        temp_target = control["temp_target"]
        hum_target = control["humidity_target"]
        air_quality_target = control["air_quality_target"]
        light_lux_target = control["light_lux_target"]

        metrics = self._live_metrics(session)
        edge = bool(session.get("edge_control")) and bool(metrics)
        # The app polls every few seconds; a reading we just received needs no database query.
        latest_reading = None
        if time.monotonic() - session.get("latest_reading_at", float("-inf")) <= LIVE_REPORT_SECONDS:
            latest_reading = session.get("latest_reading")
        if not latest_reading:
            latest_reading = get_latest_telemetry_reading_from_db(shed_id)
        if latest_reading:
            current_temp = float(latest_reading["indoor_temp"])
            current_hum = float(latest_reading["indoor_hum"])
            air_reading = latest_reading.get("air_quality", 88.0)
            lux_reading = latest_reading.get("light_lux", 22.0)
            current_air_quality = float(air_reading or 0.0)
            current_light_lux = float(lux_reading or 0.0)
            last_updated = latest_reading.get("timestamp") or datetime.now(timezone.utc)
            if isinstance(last_updated, str):
                try:
                    last_updated = datetime.fromisoformat(last_updated)
                except Exception:
                    last_updated = datetime.now(timezone.utc)
            db_actuators = self._normalize_actuators(ActuatorStates(
                cooler=bool(latest_reading.get("cooler", False)),
                motor=bool(latest_reading.get("cooler", False)),
                fan=bool(latest_reading.get("fan", False)),
                heater=bool(latest_reading.get("heater", False)),
                light=bool(latest_reading.get("light", False)),
                light_brightness=int(latest_reading.get("light_brightness", 35 if latest_reading.get("light") else 0))
            ))
            actuators = self._normalize_actuators(session.get("actuators") or db_actuators)
            if "is_auto_mode" not in session:
                is_auto_mode = (latest_reading.get("mode", "AUTO") == "AUTO")

            # Evaluate rules engine on real sensor reading
            status, headline, subline, next_actuators, photo_mode = rules_engine.evaluate(
                current_temp=current_temp,
                current_hum=current_hum,
                outside_temp=outside_temp,
                stage=current_stage,
                is_auto_mode=is_auto_mode,
                current_actuators=actuators,
                is_advanced_mode=is_advanced_mode,
                manual_temp_target=temp_target,
                manual_hum_target=hum_target,
                current_air_quality=air_quality_target if air_reading is None else current_air_quality,
                current_light_lux=light_lux_target if lux_reading is None else current_light_lux,
                air_quality_target=air_quality_target,
                light_lux_target=light_lux_target
            )
            if edge:
                next_actuators = actuators
                if is_auto_mode or metrics.get("temp_hum_ok") is False:
                    status, headline, subline = self._describe_edge_status(
                        actuators, metrics,
                        temp=current_temp, hum=current_hum, air=current_air_quality, control=control,
                    ) or (status, headline, subline)
        else:
            current_temp = 0.0
            current_hum = 0.0
            current_air_quality = 0.0
            current_light_lux = 0.0
            last_updated = datetime.now(timezone.utc)
            actuators = session.get("actuators", ActuatorStates())
            status = "OFFLINE"
            headline = "Sensors Disconnected"
            subline = "No active telemetry received from shed sensors."
            next_actuators = ActuatorStates()
            photo_mode = "STANDBY"

        stage_info = STAGE_THRESHOLDS.get(current_stage, STAGE_THRESHOLDS[3])
        stage_name = stage_info.get("name", "Instar")

        # Cache resolved farm & region
        session["farm_name"] = farm_name
        session["region"] = display_region
        session["is_advanced_mode"] = is_advanced_mode
        session["is_auto_mode"] = is_auto_mode
        session["temp_target"] = temp_target
        session["humidity_target"] = hum_target

        assigned_device_id, device_online, assignment_status = self._resolve_shed_device_summary(shed_id)

        return ShedOverview(
            shed_id=shed_id,
            farm_name=farm_name,
            region=display_region,
            overall_status=status,
            status_headline=headline,
            status_subline=subline,
            current_stage=current_stage,
            stage_name=stage_name,
            indoor_temp=current_temp,
            indoor_humidity=current_hum,
            indoor_air_quality=current_air_quality,
            indoor_light_lux=current_light_lux,
            outside_temp=outside_temp,
            outside_humidity=outside_hum,
            actuators=actuators if not is_auto_mode else next_actuators,
            is_auto_mode=is_auto_mode,
            is_advanced_mode=is_advanced_mode,
            temp_target=temp_target,
            humidity_target=hum_target,
            air_quality_target=air_quality_target,
            light_lux_target=light_lux_target,
            photoperiod_mode=photo_mode,
            assigned_device_id=assigned_device_id,
            device_online=device_online,
            assignment_status=assignment_status,
            last_updated=last_updated,
            metrics=metrics,
            edge_control=edge,
        )

    def _resolve_shed_device_summary(self, shed_id: str) -> tuple[Optional[str], bool, str]:
        try:
            assigned = get_devices_by_shed(shed_id)
            if not assigned:
                return (None, False, "UNASSIGNED")
            online = [d for d in assigned if d.get("ws_connected") or d.get("status") == "ONLINE"]
            primary = online[0] if online else assigned[0]
            return (primary.get("device_id"), len(online) > 0, "ASSIGNED")
        except Exception:
            return (None, False, "UNASSIGNED")

    def apply_cloud_shed_snapshot(self, shed_id: str, data: Dict[str, Any]) -> None:
        """Applies a cloud Firestore shed snapshot into RAM cache without writing back to Firestore."""
        session = self._get_or_create_shed(shed_id)
        act_map = data.get("actuators")
        if isinstance(act_map, dict):
            cooler = bool(act_map.get("cooler") or act_map.get("cooler_motor") or act_map.get("motor") or False)
            heater = bool(act_map.get("heater", False)) and not cooler
            light = bool(act_map.get("light", False))
            lb = max(0, min(100, int(act_map.get("light_brightness", 0) or 0))) if light else 0
            session["actuators"] = ActuatorStates(
                cooler=cooler,
                motor=cooler,
                fan=bool(act_map.get("fan", False)),
                heater=heater,
                light=light,
                light_brightness=lb,
            )
        if "is_auto_mode" in data:
            session["is_auto_mode"] = bool(data["is_auto_mode"])
        if data.get("temp_target") is not None:
            session["temp_target"] = float(data["temp_target"])
        if data.get("humidity_target") is not None:
            session["humidity_target"] = float(data["humidity_target"])
        for key in ("air_quality_target", "light_lux_target"):
            if data.get(key) is not None:
                session[key] = float(data[key])
        try:
            self._adopt_cloud_settings(shed_id, data)
        except Exception as e:
            logger.debug("Cloud settings adoption notice: %s", e)
        session["updated_at"] = data.get("updated_at") or datetime.now(timezone.utc).isoformat()

    def _dispatch_shed_push_and_commands(
        self,
        *,
        shed_id: str,
        owner_farmer_id: Optional[str],
        caller_user: Optional[str],
        command_type: str,
        command_payload: Dict[str, Any],
        state_dict: Dict[str, Any],
    ) -> None:
        resolved_farmer_id = owner_farmer_id
        if not resolved_farmer_id:
            try:
                farmers = get_farmers_by_shed_id(shed_id)
                if farmers:
                    resolved_farmer_id = farmers[0].get("id")
            except Exception:
                resolved_farmer_id = None

        assigned_devices = get_devices_by_shed(shed_id, farmer_id=resolved_farmer_id)
        if not assigned_devices:
            create_device_command(
                device_id=f"esp32_{shed_id}",
                shed_id=shed_id,
                requested_by=caller_user or "operator",
                command_type=command_type,
                command_payload=command_payload,
            )
            return

        from app.services.iot_push_hub import iot_push_hub
        for dev in assigned_devices:
            dev_id = dev.get("device_id")
            dev_farmer_id = dev.get("assigned_farmer_id")
            if not dev_id or not dev_farmer_id:
                continue
            cmd = create_device_command(
                device_id=dev_id,
                shed_id=shed_id,
                requested_by=caller_user or "operator",
                command_type=command_type,
                command_payload=command_payload,
            )
            ws_payload = iot_push_hub.build_set_state_payload(
                device_id=dev_id,
                farmer_id=dev_farmer_id,
                shed_id=shed_id,
                state=state_dict,
                cmd_id=cmd.get("command_id"),
                source="backend_rest",
            )
            iot_push_hub.push_to_device_sync(
                dev_id,
                ws_payload,
                target_farmer_id=dev_farmer_id,
                target_shed_id=shed_id,
                cmd_id=cmd.get("command_id"),
                enforce_ownership=True,
                deduplicate=True,
            )

    def update_setpoints(
        self,
        shed_id: str,
        is_auto: bool,
        is_advanced_mode: bool = False,
        temp_target: Optional[float] = 26.0,
        hum_target: Optional[float] = 75.0,
        air_quality_target: Optional[float] = None,
        light_lux_target: Optional[float] = None,
        light_brightness: Optional[int] = None,
        caller_user: Optional[str] = "operator",
        farmer_id: Optional[str] = None,
    ) -> ShedOverview:
        session = self._hydrate_shed_from_firestore(shed_id)
        now_iso = datetime.now(timezone.utc).isoformat()
        session["is_auto_mode"] = bool(is_auto)
        session["is_advanced_mode"] = bool(is_advanced_mode)
        session["temp_target"] = temp_target
        session["humidity_target"] = hum_target
        session["updated_at"] = now_iso
        if air_quality_target is not None:
            session["air_quality_target"] = air_quality_target
        if light_lux_target is not None:
            session["light_lux_target"] = light_lux_target
        current_act = self._normalize_actuators(session.get("actuators", ActuatorStates()))
        if light_brightness is not None:
            val = max(0, min(100, int(light_brightness)))
            current_act.light_brightness = val
            current_act.light = val > 0
        current_act = self._normalize_actuators(current_act)
        session["actuators"] = current_act
        actuator_snapshot = self._actuators_to_dict(current_act)

        owner_farmer_id = farmer_id
        if not owner_farmer_id:
            try:
                farmers = get_farmers_by_shed_id(shed_id)
                if farmers:
                    owner_farmer_id = farmers[0].get("id")
            except Exception:
                owner_farmer_id = None

        # Persist custom setpoints to in-memory store + single atomic Cloud Firestore write
        saved_cfg = None
        try:
            saved_cfg = save_shed_settings(
                shed_id=shed_id,
                is_advanced_mode=bool(is_advanced_mode),
                is_auto_mode=bool(is_auto),
                custom_temp_target=temp_target if is_advanced_mode else None,
                custom_hum_target=hum_target if is_advanced_mode else None,
                custom_air_quality_target=air_quality_target or session.get("air_quality_target", 80.0),
                custom_light_lux_target=light_lux_target or session.get("light_lux_target", 25.0),
                custom_light_brightness=current_act.light_brightness,
                updated_by=caller_user or "farmer",
                sync_firestore=False,
            )
        except Exception as e:
            logger.warning("save_shed_settings error: %s", e)

        # Simple mode follows the growth stage, whatever temperature the app sent along.
        cloud_state = {
            "actuators": actuator_snapshot,
            **self._resolve_control(shed_id, session),
            "owner_farmer_id": owner_farmer_id,
        }
        if saved_cfg is not None:
            cloud_state["settings"] = saved_cfg

        # Merge updated actuator & auto-mode state onto Firestore sheds/{shed_id} FIRST
        try:
            from app.services.iot_push_hub import iot_push_hub
            iot_push_hub.mark_shed_cloud_state(shed_id, cloud_state)
            firestore_service.update_shed_actuators(shed_id, cloud_state)
        except Exception as e:
            logger.debug("Firestore update_shed_actuators error: %s", e)

        # Record command in safe lifecycle table & push SET_STATE to assigned ESP32(s)
        try:
            self._dispatch_shed_push_and_commands(
                shed_id=shed_id,
                owner_farmer_id=owner_farmer_id,
                caller_user=caller_user,
                command_type="SET_SETPOINTS",
                command_payload={
                    "is_auto_mode": bool(is_auto),
                    "is_advanced_mode": bool(is_advanced_mode),
                    "temp_target": temp_target,
                    "humidity_target": hum_target,
                    "air_quality_target": air_quality_target,
                    "light_lux_target": light_lux_target,
                    "light_brightness": light_brightness,
                    **actuator_snapshot,
                },
                state_dict=cloud_state,
            )
        except Exception as e:
            logger.debug("create_device_command error: %s", e)

        return self.get_shed_overview(shed_id)

    def manual_override_actuator(
        self,
        shed_id: str,
        actuator: str,
        state: bool,
        value: Optional[int] = None,
        caller_user: Optional[str] = "operator",
        farmer_id: Optional[str] = None,
    ) -> ShedOverview:
        session = self._hydrate_shed_from_firestore(shed_id)
        now_iso = datetime.now(timezone.utc).isoformat()
        session["is_auto_mode"] = False
        session["updated_at"] = now_iso

        current_act = self._normalize_actuators(session.get("actuators", ActuatorStates()))

        # Safety Interlocks: Cooler and Heater cannot be ON simultaneously; motor tracks cooler
        if actuator == "cooler":
            current_act.cooler = bool(state)
            current_act.motor = bool(state)
            if state:
                current_act.heater = False
        elif actuator == "heater":
            current_act.heater = bool(state)
            if state:
                current_act.cooler = False
                current_act.motor = False
        elif actuator == "fan":
            current_act.fan = bool(state)
        elif actuator == "light":
            current_act.light = bool(state)
            if not state:
                current_act.light_brightness = 0
            elif current_act.light_brightness == 0:
                current_act.light_brightness = 35
        elif actuator == "light_brightness":
            val = max(0, min(100, value if value is not None else 0))
            current_act.light_brightness = val
            current_act.light = val > 0

        current_act = self._normalize_actuators(current_act)
        session["actuators"] = current_act
        actuator_snapshot = self._actuators_to_dict(current_act)

        owner_farmer_id = farmer_id
        if not owner_farmer_id:
            try:
                farmers = get_farmers_by_shed_id(shed_id)
                if farmers:
                    owner_farmer_id = farmers[0].get("id")
            except Exception:
                owner_farmer_id = None

        # Keep shed_settings.is_auto_mode in sync & persist single atomic write to Cloud Firestore
        saved_cfg = None
        try:
            existing_cfg = get_shed_settings(shed_id) or {}
            saved_cfg = save_shed_settings(
                shed_id=shed_id,
                is_advanced_mode=bool(existing_cfg.get("is_advanced_mode", session.get("is_advanced_mode", False))),
                is_auto_mode=False,
                custom_temp_target=existing_cfg.get("custom_temp_target"),
                custom_hum_target=existing_cfg.get("custom_hum_target"),
                custom_air_quality_target=existing_cfg.get("custom_air_quality_target", session.get("air_quality_target", 80.0)),
                custom_light_lux_target=existing_cfg.get("custom_light_lux_target", session.get("light_lux_target", 25.0)),
                custom_light_brightness=current_act.light_brightness,
                updated_by=caller_user or "operator",
                sync_firestore=False,
            )
        except Exception as e:
            logger.debug("save_shed_settings manual sync error: %s", e)

        cloud_state = {
            "actuators": actuator_snapshot,
            **self._resolve_control(shed_id, session),
            "is_auto_mode": False,
            "owner_farmer_id": owner_farmer_id,
        }
        if saved_cfg is not None:
            cloud_state["settings"] = saved_cfg

        # Persist actuator state & manual mode to Cloud Firestore sheds/{shed_id} FIRST
        try:
            from app.services.iot_push_hub import iot_push_hub
            iot_push_hub.mark_shed_cloud_state(shed_id, cloud_state)
            firestore_service.update_shed_actuators(shed_id, cloud_state)
        except Exception as e:
            logger.debug("Firestore update_shed_actuators error: %s", e)

        # Queue safe command & immediately push SET_STATE to assigned ESP32(s)
        try:
            self._dispatch_shed_push_and_commands(
                shed_id=shed_id,
                owner_farmer_id=owner_farmer_id,
                caller_user=caller_user,
                command_type="SET_ACTUATOR",
                command_payload={
                    "actuator": actuator,
                    "state": bool(state) if actuator != "light_brightness" else (current_act.light_brightness > 0),
                    "value": value,
                    **actuator_snapshot,
                },
                state_dict=cloud_state,
            )
        except Exception as e:
            logger.debug("create_device_command error: %s", e)

        # Trigger manual action notification
        try:
            farmer = get_farmers_by_shed_id(shed_id)
            if farmer:
                f_obj = farmer[0]
                recipient = f_obj.get("whatsapp_number") or f_obj.get("phone")
                farmer_lang = f_obj.get("preferred_language", "en")
                latest = get_latest_telemetry_reading_from_db(shed_id) or {}
                if state and actuator in ["cooler", "heater"]:
                    msg = alert_service.build_manual_alert(
                        actuator=actuator,
                        outside_temp=latest.get("outside_temp"),
                        outside_humidity=latest.get("outside_hum"),
                        region=session.get("region"),
                        current_temp=latest.get("indoor_temp"),
                        current_humidity=latest.get("indoor_hum"),
                        lang=farmer_lang,
                    )
                    alert_service.dispatch_in_background(
                        message=msg,
                        recipient=recipient,
                        cooldown_key=f"manual:{shed_id}:{actuator}",
                        cooldown_seconds=60,
                    )
        except Exception:
            pass

        return self.get_shed_overview(shed_id)

    def get_device_actuator_state(self, shed_id: str) -> Dict[str, Any]:
        """
        Returns authoritative actuator & target state for ESP32 / USB serial bridge polling.
        Hydrates from Cloud Firestore if shed is not yet cached in memory, and enforces
        mutual exclusion safety interlock (heater/cooler) and motor == cooler coupling.
        """
        session = self._hydrate_shed_from_firestore(shed_id)
        current_act = self._normalize_actuators(session.get("actuators", ActuatorStates()))
        session["actuators"] = current_act
        act_dict = self._actuators_to_dict(current_act)

        return {
            "shed_id": shed_id,
            **self._resolve_control(shed_id, session),
            **act_dict,
            "updated_at": session.get("updated_at") or datetime.now(timezone.utc).isoformat(),
        }

    def report_device_state(self, shed_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Handles applied pin state acknowledgements and optional hardware telemetry sync
        from an ESP32 node or USB serial bridge.
        """
        session = self._hydrate_shed_from_firestore(shed_id)
        now_iso = datetime.now(timezone.utc).isoformat()
        device_id = payload.get("device_id") or f"esp32_{shed_id}"

        try:
            update_device_heartbeat(device_id, payload.get("sequence_number"))
        except Exception:
            pass

        applied = dict(payload.get("applied_state") or {})
        for k in ("cooler", "motor", "fan", "heater", "light", "light_brightness"):
            if payload.get(k) is not None:
                applied[k] = payload[k]

        if applied:
            current_act = self._normalize_actuators(session.get("actuators", ActuatorStates()))
            cooler = current_act.cooler
            heater = current_act.heater
            fan = current_act.fan
            light = current_act.light
            lb = current_act.light_brightness

            if "cooler" in applied:
                cooler = bool(applied["cooler"])
            elif "motor" in applied:
                cooler = bool(applied["motor"])

            if "heater" in applied:
                heater = bool(applied["heater"])

            # Mutual exclusion interlock
            if cooler and heater:
                if applied.get("heater") is True and applied.get("cooler") is not True:
                    cooler = False
                else:
                    heater = False

            if "fan" in applied:
                fan = bool(applied["fan"])

            if "light_brightness" in applied and applied["light_brightness"] is not None:
                lb = max(0, min(100, int(applied["light_brightness"])))
                light = bool(applied["light"]) if "light" in applied else (lb > 0)
                if not light:
                    lb = 0
            elif "light" in applied:
                light = bool(applied["light"])
                if not light:
                    lb = 0
                elif lb == 0:
                    lb = 35

            session["actuators"] = ActuatorStates(
                cooler=cooler,
                motor=cooler,
                fan=fan,
                heater=heater,
                light=light,
                light_brightness=lb,
            )
            session["updated_at"] = now_iso

        if payload.get("is_auto_mode") is not None:
            session["is_auto_mode"] = bool(payload["is_auto_mode"])
            session["updated_at"] = now_iso

        act_dict = self._actuators_to_dict(session.get("actuators", ActuatorStates()))
        control = self._resolve_control(shed_id, session)
        cloud_ack_state = {
            "actuators": act_dict,
            "is_auto_mode": control["is_auto_mode"],
            "hardware_applied_state": act_dict,
            "last_device_sync_at": now_iso,
            "temp_target": control["temp_target"],
            "humidity_target": control["humidity_target"],
        }
        try:
            from app.services.iot_push_hub import iot_push_hub
            iot_push_hub.mark_shed_cloud_state(shed_id, cloud_ack_state)
            firestore_service.update_shed_actuators(shed_id, cloud_ack_state)
        except Exception as e:
            logger.debug("Firestore report_device_state error: %s", e)

        ack_res = None
        command_id = payload.get("command_id")
        if command_id:
            try:
                ack_res = acknowledge_device_command(
                    command_id=command_id,
                    device_id=device_id,
                    status=str(payload.get("status") or "APPLIED"),
                    error_message=payload.get("error_message"),
                    applied_state=act_dict,
                )
            except Exception as e:
                logger.debug("report_device_state ack error: %s", e)

        if payload.get("temperature") is not None and payload.get("humidity") is not None:
            try:
                self.record_reading(
                    TelemetryPayload(
                        shed_id=shed_id,
                        device_id=device_id,
                        temperature=float(payload["temperature"]),
                        humidity=float(payload["humidity"]),
                        air_quality=float(payload["air_quality"]) if payload.get("air_quality") is not None else 88.0,
                        light_lux=float(payload["light_lux"]) if payload.get("light_lux") is not None else 22.0,
                        outside_temperature=payload.get("outside_temperature"),
                        outside_humidity=payload.get("outside_humidity"),
                        sequence_number=payload.get("sequence_number"),
                    )
                )
            except Exception as e:
                logger.debug("report_device_state telemetry sync error: %s", e)

        state = self.get_device_actuator_state(shed_id)
        return {
            "status": "synced",
            "device_id": device_id,
            "command_acknowledged": ack_res is not None,
            "device_state": state,
            **state,
        }

    def set_growth_stage(self, shed_id: str, stage: int) -> ShedOverview:
        shed = self._hydrate_shed_from_firestore(shed_id)
        if 1 <= stage <= 5 and stage != shed.get("current_stage"):
            shed["current_stage"] = stage
            try:
                from app.services.iot_push_hub import iot_push_hub
                firestore_service.update_shed_actuators(shed_id, {"current_stage": stage})
                # A new stage means new thresholds, and the board is the one that applies them.
                iot_push_hub.push_shed_state_to_assigned_devices(
                    shed_id, state=self.get_device_actuator_state(shed_id), source="growth_stage"
                )
            except Exception as e:
                logger.debug("Growth stage sync notice: %s", e)
        return self.get_shed_overview(shed_id)

    def get_history(self, shed_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        db_history = get_telemetry_history_from_db(shed_id, limit=limit)
        if db_history:
            return db_history

        # Fallback to in-memory history if DB has no historical records yet
        matching = [r for r in self.history if r["shed_id"] == shed_id]
        if not matching:
            now = datetime.now(timezone.utc)
            return [
                {
                    "timestamp": (now - timedelta(minutes=i*10)).isoformat(),
                    "indoor_temp": 25.5,
                    "indoor_hum": 75.0,
                    "air_quality": 88.0,
                    "light_lux": 22.0,
                    "outside_temp": 32.0,
                    "outside_hum": 55.0,
                    "cooler": False,
                    "heater": False,
                    "fan": False,
                    "humidifier": False,
                    "light": False,
                    "light_brightness": 0,
                    "mode": "AUTO"
                }
                for i in range(12, 0, -1)
            ]
        return matching[-limit:]

    def generate_csv_export(self, shed_id: str) -> str:
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "Timestamp_UTC", "Shed_ID", "Indoor_Temp_C", "Indoor_Humidity_pct",
            "Indoor_Air_Quality_pct", "Indoor_Light_Lux", "Outside_Temp_C", "Outside_Humidity_pct",
            "Cooler_Active", "Heater_Active", "Fan_Active", "Light_Active", "Light_Brightness_pct"
        ])
        
        records = self.get_history(shed_id, limit=200)
        if not records:
            overview = self.get_shed_overview(shed_id)
            records = [{
                "timestamp": datetime.now(timezone.utc),
                "shed_id": shed_id,
                "indoor_temp": overview.indoor_temp,
                "indoor_hum": overview.indoor_humidity,
                "air_quality": overview.indoor_air_quality,
                "light_lux": overview.indoor_light_lux,
                "outside_temp": overview.outside_temp,
                "outside_hum": overview.outside_humidity,
                "cooler": overview.actuators.cooler,
                "heater": overview.actuators.heater,
                "fan": overview.actuators.fan,
                "light": overview.actuators.light,
                "light_brightness": overview.actuators.light_brightness
            }]

        for r in records:
            ts = r.get("timestamp")
            ts_str = ts.isoformat() if hasattr(ts, "isoformat") else str(ts)
            writer.writerow([
                ts_str,
                r.get("shed_id", shed_id),
                r.get("indoor_temp"),
                r.get("indoor_hum"),
                r.get("air_quality", 88.0),
                r.get("light_lux", 22.0),
                r.get("outside_temp"),
                r.get("outside_hum"),
                "YES" if r.get("cooler") else "NO",
                "YES" if r.get("heater") else "NO",
                "YES" if r.get("fan") else "NO",
                "YES" if r.get("light") else "NO",
                r.get("light_brightness", 0)
            ])
            
        return output.getvalue()


telemetry_service = TelemetryService()
