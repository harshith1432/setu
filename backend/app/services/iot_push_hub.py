"""
Cloud-First Real-Time IoT Push Hub & Firestore Watcher Service.

Maintains live ESP32 WebSocket connections indexed by device_id, enforces strict
Farmer-to-ESP32 ownership before pushing any actuator/setpoint commands,
deduplicates rapid dual REST + Firestore triggers, and listens to Cloud Firestore
`sheds`, `device_commands`, and `devices` snapshots for instant push delivery.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from fastapi import WebSocket

from app.services.db_service import (
    get_device_by_id,
    get_devices_by_shed,
    get_farmers_by_shed_id,
    get_user_by_id,
    get_user_by_username,
    sync_device_record_cache,
)
from app.services.firestore_service import firestore_service

logger = logging.getLogger("iot_push_hub")


@dataclass
class DeviceConnection:
    """Represents a live authenticated ESP32 WebSocket session."""

    websocket: WebSocket
    device_id: str
    mac_address: Optional[str] = None
    firmware_version: Optional[str] = None
    ip_address: Optional[str] = None
    connected_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    last_fingerprint: Optional[str] = None
    last_pushed_at: float = 0.0
    last_cmd_id: Optional[str] = None
    last_assignment_key: Optional[Tuple[str, Optional[str], Optional[str]]] = None
    loop: Optional[asyncio.AbstractEventLoop] = None
    recent_cmd_ids: deque = field(default_factory=lambda: deque(maxlen=64))


def _parse_iso_dt(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except Exception:
            return None
    return None


def _log_future_exception(fut: Any) -> None:
    try:
        exc = fut.exception()
        if exc is not None:
            logger.debug("Async WebSocket send notice: %s", exc)
    except Exception:
        pass


class IoTPushHub:
    """Thread-safe WebSocket connection registry and Cloud-First command dispatcher."""

    DEDUP_WINDOW_SECONDS = 2.0

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._connections: Dict[str, DeviceConnection] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._watcher_unsubscribes: List[Any] = []
        self._watchers_started: bool = False
        self._watcher_started_at: Optional[datetime] = None
        self._last_shed_cloud_state: Dict[str, str] = {}

    def set_event_loop(self, loop: Optional[asyncio.AbstractEventLoop]) -> None:
        with self._lock:
            if loop is not None and not loop.is_closed():
                self._loop = loop

    @staticmethod
    def normalize_actuators(
        raw: Optional[Dict[str, Any]] = None,
        *,
        prefer_heater: bool = False,
    ) -> Dict[str, Any]:
        """Normalizes actuator dict and enforces cooler/heater interlock and motor coupling."""
        src = dict(raw or {})
        cooler = bool(src.get("cooler") or src.get("cooler_motor") or src.get("motor") or False)
        heater = bool(src.get("heater", False))
        if cooler and heater:
            if prefer_heater:
                cooler = False
            else:
                heater = False

        fan = bool(src.get("fan", False))
        try:
            light_brightness = max(0, min(100, int(src.get("light_brightness", 0) or 0)))
        except (TypeError, ValueError):
            light_brightness = 0

        if "light" in src:
            light = bool(src.get("light"))
            if not light:
                light_brightness = 0
            elif light_brightness == 0:
                light_brightness = 35
        else:
            light = light_brightness > 0

        return {
            "cooler": cooler,
            "motor": cooler,
            "cooler_motor": cooler,
            "fan": fan,
            "heater": heater,
            "light": light,
            "light_brightness": light_brightness,
        }

    @staticmethod
    def targets_payload(state: Dict[str, Any]) -> Dict[str, float]:
        """Thresholds for the board. Air and light are left out when unknown, so the board keeps its own."""
        targets = {
            "temp_target": float(state["temp_target"]) if state.get("temp_target") is not None else 26.0,
            "humidity_target": float(state["humidity_target"]) if state.get("humidity_target") is not None else 75.0,
        }
        for key in ("air_quality_target", "light_lux_target"):
            if state.get(key) is not None:
                targets[key] = float(state[key])
        return targets

    @classmethod
    def build_set_state_payload(
        cls,
        *,
        device_id: str,
        farmer_id: Optional[str],
        shed_id: str,
        state: Dict[str, Any],
        cmd_id: Optional[str] = None,
        source: str = "backend",
    ) -> Dict[str, Any]:
        act_src = state.get("actuators") if isinstance(state.get("actuators"), dict) else state
        norm_act = cls.normalize_actuators(act_src)
        payload: Dict[str, Any] = {
            "type": "SET_STATE",
            "cmd": "SET_STATE",
            "device_id": device_id,
            "farmer_id": farmer_id,
            "shed_id": shed_id,
            "is_auto_mode": bool(state.get("is_auto_mode", False)),
            **IoTPushHub.targets_payload(state),
            "actuators": norm_act,
            **norm_act,
            "source": source,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        if cmd_id:
            payload["command_id"] = cmd_id
            payload["cmd_id"] = cmd_id
        return payload

    def register_connection(
        self,
        *,
        device_id: str,
        websocket: WebSocket,
        mac_address: Optional[str] = None,
        firmware_version: Optional[str] = None,
        ip_address: Optional[str] = None,
        loop: Optional[asyncio.AbstractEventLoop] = None,
        assignment_key: Optional[Tuple[str, Optional[str], Optional[str]]] = None,
    ) -> DeviceConnection:
        clean_id = str(device_id).strip()
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
        if loop is not None:
            self.set_event_loop(loop)

        conn = DeviceConnection(
            websocket=websocket,
            device_id=clean_id,
            mac_address=mac_address,
            firmware_version=firmware_version,
            ip_address=ip_address,
            last_assignment_key=assignment_key,
            loop=loop,
        )
        with self._lock:
            self._connections[clean_id] = conn
        return conn

    def unregister_connection(self, device_id: str, websocket: Optional[WebSocket] = None) -> bool:
        clean_id = str(device_id or "").strip()
        if not clean_id:
            return False
        with self._lock:
            existing = self._connections.get(clean_id)
            if existing is None:
                return False
            if websocket is not None and existing.websocket is not websocket:
                return False
            self._connections.pop(clean_id, None)
            return True

    def is_device_connected(self, device_id: str) -> bool:
        clean_id = str(device_id or "").strip()
        if not clean_id:
            return False
        with self._lock:
            return clean_id in self._connections

    def get_live_connection_info(self, device_id: str) -> Optional[Dict[str, Any]]:
        clean_id = str(device_id or "").strip()
        if not clean_id:
            return None
        with self._lock:
            conn = self._connections.get(clean_id)
            if conn is None:
                return None
            return {
                "device_id": conn.device_id,
                "mac_address": conn.mac_address,
                "firmware_version": conn.firmware_version,
                "ip_address": conn.ip_address,
                "connected_at": conn.connected_at,
                "ws_connected": True,
            }

    def list_connected_devices(self) -> List[str]:
        with self._lock:
            return list(self._connections.keys())

    async def _async_send(self, conn: DeviceConnection, payload: Dict[str, Any]) -> None:
        try:
            await conn.websocket.send_json(payload)
        except Exception as e:
            logger.debug("WebSocket send failed for %s: %s", conn.device_id, e)
            self.unregister_connection(conn.device_id, conn.websocket)

    def _schedule_send(self, conn: DeviceConnection, payload: Dict[str, Any]) -> bool:
        target_loop = conn.loop or self._loop
        if target_loop is None or target_loop.is_closed():
            try:
                running_loop = asyncio.get_running_loop()
                if not running_loop.is_closed():
                    running_loop.create_task(self._async_send(conn, payload))
                    return True
            except RuntimeError:
                return False
            return False

        try:
            fut = asyncio.run_coroutine_threadsafe(self._async_send(conn, payload), target_loop)
            fut.add_done_callback(_log_future_exception)
            return True
        except Exception as e:
            logger.debug("Could not schedule WebSocket send for %s: %s", conn.device_id, e)
            return False

    @staticmethod
    def _state_fingerprint(payload: Dict[str, Any]) -> str:
        act_src = payload.get("actuators") if isinstance(payload.get("actuators"), dict) else payload
        norm_act = IoTPushHub.normalize_actuators(act_src)
        fp_data = {
            "type": payload.get("type"),
            "farmer_id": payload.get("farmer_id"),
            "shed_id": payload.get("shed_id"),
            "is_auto_mode": bool(payload.get("is_auto_mode", False)),
            "temp_target": payload.get("temp_target"),
            "humidity_target": payload.get("humidity_target"),
            "air_quality_target": payload.get("air_quality_target"),
            "light_lux_target": payload.get("light_lux_target"),
            "actuators": norm_act,
        }
        return json.dumps(fp_data, sort_keys=True)

    def push_to_device_sync(
        self,
        device_id: str,
        payload: Dict[str, Any],
        *,
        target_farmer_id: Optional[str] = None,
        target_shed_id: Optional[str] = None,
        cmd_id: Optional[str] = None,
        enforce_ownership: bool = True,
        deduplicate: bool = True,
    ) -> bool:
        """
        Non-blocking WebSocket push to a specific device_id.
        Enforces strict Farmer-ESP32 ownership when enforce_ownership=True:
        unassigned devices and devices owned by other farmers are never pushed.
        """
        clean_id = str(device_id or "").strip()
        if not clean_id:
            return False

        send_payload = dict(payload)
        if enforce_ownership:
            dev = get_device_by_id(clean_id)
            if not dev or dev.get("assignment_status") != "ASSIGNED":
                return False
            dev_farmer_id = dev.get("assigned_farmer_id")
            dev_shed_id = dev.get("shed_id")
            if not dev_farmer_id or not dev_shed_id:
                return False
            if target_farmer_id and dev_farmer_id != target_farmer_id:
                return False
            if target_shed_id and str(dev_shed_id).strip().lower() != str(target_shed_id).strip().lower():
                return False
            send_payload["device_id"] = clean_id
            send_payload["farmer_id"] = dev_farmer_id
            send_payload["shed_id"] = dev_shed_id

        with self._lock:
            conn = self._connections.get(clean_id)
            if conn is None:
                return False

            if deduplicate:
                resolved_cmd_id = cmd_id or send_payload.get("command_id") or send_payload.get("cmd_id")
                fp = self._state_fingerprint(send_payload)
                now_mono = time.monotonic()

                if resolved_cmd_id and resolved_cmd_id in conn.recent_cmd_ids:
                    return False
                if (
                    not resolved_cmd_id
                    and conn.last_fingerprint == fp
                    and (now_mono - conn.last_pushed_at) < self.DEDUP_WINDOW_SECONDS
                ):
                    return False

                conn.last_fingerprint = fp
                conn.last_pushed_at = now_mono
                if resolved_cmd_id:
                    conn.last_cmd_id = resolved_cmd_id
                    conn.recent_cmd_ids.append(resolved_cmd_id)

        return self._schedule_send(conn, send_payload)

    def push_shed_state_to_assigned_devices(
        self,
        shed_id: str,
        *,
        farmer_id: Optional[str] = None,
        state: Optional[Dict[str, Any]] = None,
        cmd_id: Optional[str] = None,
        source: str = "backend",
    ) -> int:
        """
        Pushes SET_STATE ONLY to connected ESP32 device(s) assigned to (farmer_id, shed_id).
        Unassigned devices and other farmers' devices never receive commands.
        """
        clean_shed = str(shed_id or "").strip()
        if not clean_shed:
            return 0

        owner_farmer_id = farmer_id
        if not owner_farmer_id:
            try:
                farmers = get_farmers_by_shed_id(clean_shed)
                if farmers:
                    owner_farmer_id = farmers[0].get("id")
            except Exception:
                owner_farmer_id = None

        assigned_devices = get_devices_by_shed(clean_shed, farmer_id=owner_farmer_id)
        if not assigned_devices:
            return 0

        resolved_state = dict(state) if isinstance(state, dict) else None
        if resolved_state is None:
            try:
                from app.services.telemetry_service import telemetry_service
                resolved_state = telemetry_service.get_device_actuator_state(clean_shed)
            except Exception:
                resolved_state = {}

        pushed = 0
        for dev in assigned_devices:
            dev_id = dev.get("device_id")
            dev_farmer_id = dev.get("assigned_farmer_id")
            if not dev_id or not dev_farmer_id:
                continue
            payload = self.build_set_state_payload(
                device_id=dev_id,
                farmer_id=dev_farmer_id,
                shed_id=clean_shed,
                state=resolved_state,
                cmd_id=cmd_id,
                source=source,
            )
            if self.push_to_device_sync(
                dev_id,
                payload,
                target_farmer_id=dev_farmer_id,
                target_shed_id=clean_shed,
                cmd_id=cmd_id,
                enforce_ownership=True,
                deduplicate=True,
            ):
                pushed += 1
        return pushed

    def push_assigned_sync(
        self,
        device_id: str,
        device_record: Optional[Dict[str, Any]] = None,
        *,
        skip_if_unchanged: bool = True,
    ) -> bool:
        """Immediately sends ASSIGNED + current shed actuator state to a connected ESP32."""
        dev = device_record or get_device_by_id(device_id)
        if not dev or dev.get("assignment_status") != "ASSIGNED":
            return False
        farmer_id = dev.get("assigned_farmer_id")
        shed_id = dev.get("shed_id")
        if not farmer_id or not shed_id:
            return False

        new_key = ("ASSIGNED", farmer_id, shed_id)
        with self._lock:
            conn = self._connections.get(device_id)
            if conn is None:
                return False
            if skip_if_unchanged and conn.last_assignment_key == new_key:
                return False
            conn.last_assignment_key = new_key
            conn.last_fingerprint = None

        try:
            from app.services.telemetry_service import telemetry_service
            state = telemetry_service.get_device_actuator_state(shed_id)
        except Exception:
            state = {}

        norm_act = self.normalize_actuators(state)
        payload = {
            "type": "ASSIGNED",
            "assigned": True,
            "assignment_status": "ASSIGNED",
            "device_id": device_id,
            "farmer_id": farmer_id,
            "farmer_name": dev.get("assigned_farmer_name"),
            "shed_id": shed_id,
            "is_auto_mode": bool(state.get("is_auto_mode", True)),
            **IoTPushHub.targets_payload(state),
            "actuators": norm_act,
            **norm_act,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        return self._schedule_send(conn, payload)

    def push_unassigned_sync(
        self,
        device_id: str,
        *,
        skip_if_unchanged: bool = True,
    ) -> bool:
        """Immediately sends UNASSIGNED + all-OFF actuator state to a connected ESP32."""
        new_key: Tuple[str, Optional[str], Optional[str]] = ("UNASSIGNED", None, None)
        with self._lock:
            conn = self._connections.get(device_id)
            if conn is None:
                return False
            if skip_if_unchanged and conn.last_assignment_key == new_key:
                return False
            conn.last_assignment_key = new_key
            conn.last_fingerprint = None

        all_off = self.normalize_actuators({})
        payload = {
            "type": "UNASSIGNED",
            "assigned": False,
            "assignment_status": "UNASSIGNED",
            "device_id": device_id,
            "farmer_id": None,
            "farmer_name": None,
            "shed_id": None,
            "is_auto_mode": False,
            "actuators": all_off,
            **all_off,
            "message": "Device unassigned by administrator. All relays turned OFF.",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        return self._schedule_send(conn, payload)

    # -------------------------------------------------------------------------
    # Cloud Firestore Real-Time Watchers
    # -------------------------------------------------------------------------

    def _shed_state_signature(self, data: Dict[str, Any]) -> Optional[str]:
        act_raw = data.get("actuators")
        if not isinstance(act_raw, dict):
            return None
        norm = self.normalize_actuators(act_raw)
        sig = {
            "actuators": norm,
            "is_auto_mode": bool(data.get("is_auto_mode", True)),
            "temp_target": data.get("temp_target"),
            "humidity_target": data.get("humidity_target"),
        }
        return json.dumps(sig, sort_keys=True)

    def mark_shed_cloud_state(self, shed_id: str, data: Dict[str, Any]) -> None:
        sig = self._shed_state_signature(data)
        if sig is not None:
            with self._lock:
                self._last_shed_cloud_state[shed_id] = sig

    def start_firestore_watchers(self) -> bool:
        """
        Attaches non-blocking Firestore on_snapshot listeners on `sheds`,
        `device_commands` (status == PENDING), and `devices` collections.
        Fails gracefully on mock/offline/quota-limited environments.
        """
        with self._lock:
            if self._watchers_started:
                return True
            if not firestore_service.is_available or firestore_service.client is None:
                logger.info("Firestore unavailable; skipping real-time IoT watchers.")
                return False
            self._watcher_started_at = datetime.now(timezone.utc)
            db = firestore_service.client

        started_any = False

        # 1. Watch `sheds` collection
        try:
            sheds_col = db.collection("sheds")
            if hasattr(sheds_col, "on_snapshot"):
                sheds_state = {"initial": True}

                def _on_sheds_snapshot(doc_snapshot, changes, read_time) -> None:
                    try:
                        if sheds_state["initial"]:
                            for doc in doc_snapshot or []:
                                d_data = doc.to_dict() or {}
                                sid = d_data.get("shed_id") or doc.id
                                self.mark_shed_cloud_state(sid, d_data)
                            sheds_state["initial"] = False
                            return

                        for change in changes or []:
                            ctype = getattr(getattr(change, "type", None), "name", str(getattr(change, "type", "")))
                            if ctype not in ("ADDED", "MODIFIED"):
                                continue
                            doc = change.document
                            data = doc.to_dict() or {}
                            sid = data.get("shed_id") or doc.id
                            sig = self._shed_state_signature(data)
                            if sig is None:
                                continue
                            with self._lock:
                                if self._last_shed_cloud_state.get(sid) == sig:
                                    continue
                                self._last_shed_cloud_state[sid] = sig

                            norm_act = self.normalize_actuators(data.get("actuators"))
                            owner_id = data.get("owner_farmer_id") or data.get("farmer_id")
                            if not owner_id:
                                farmers = get_farmers_by_shed_id(sid)
                                if farmers:
                                    owner_id = farmers[0].get("id")

                            push_state: Dict[str, Any] = {
                                "actuators": norm_act,
                                "is_auto_mode": bool(data.get("is_auto_mode", True)),
                                "temp_target": data.get("temp_target", 26.0),
                                "humidity_target": data.get("humidity_target", 75.0),
                                "air_quality_target": data.get("air_quality_target"),
                                "light_lux_target": data.get("light_lux_target"),
                            }
                            try:
                                from app.services.telemetry_service import telemetry_service
                                telemetry_service.apply_cloud_shed_snapshot(sid, {
                                    **data,
                                    "actuators": norm_act,
                                })
                                # Same resolved thresholds as the REST path, so both pushes agree.
                                push_state = telemetry_service.get_device_actuator_state(sid)
                            except Exception as te:
                                logger.debug("Shed watcher cache sync notice: %s", te)

                            self.push_shed_state_to_assigned_devices(
                                sid,
                                farmer_id=owner_id,
                                state=push_state,
                                source="firestore_sheds_watcher",
                            )
                    except Exception as cb_err:
                        logger.warning("Firestore sheds snapshot callback error: %s", cb_err)

                unsub = sheds_col.on_snapshot(_on_sheds_snapshot)
                self._watcher_unsubscribes.append(unsub)
                started_any = True
        except Exception as e:
            logger.warning("Could not start Firestore sheds watcher: %s", e)

        # 2. Watch `device_commands` where status == "PENDING"
        try:
            cmds_col = db.collection("device_commands")
            try:
                from google.cloud.firestore_v1.base_query import FieldFilter
                cmds_query = cmds_col.where(filter=FieldFilter("status", "==", "PENDING"))
            except Exception:
                cmds_query = cmds_col.where("status", "==", "PENDING")

            if hasattr(cmds_query, "on_snapshot"):
                cmds_state = {"initial": True}
                seen_pending_ids: deque = deque(maxlen=256)

                def _on_commands_snapshot(doc_snapshot, changes, read_time) -> None:
                    try:
                        is_initial = cmds_state["initial"]
                        cmds_state["initial"] = False
                        now_dt = datetime.now(timezone.utc)
                        startup_dt = self._watcher_started_at or now_dt

                        for change in changes or []:
                            ctype = getattr(getattr(change, "type", None), "name", str(getattr(change, "type", "")))
                            if ctype not in ("ADDED", "MODIFIED"):
                                continue
                            doc = change.document
                            data = doc.to_dict() or {}
                            if data.get("status") != "PENDING":
                                continue

                            cmd_id = data.get("command_id") or doc.id
                            if cmd_id in seen_pending_ids:
                                continue

                            created_dt = _parse_iso_dt(data.get("created_at"))
                            if is_initial:
                                if created_dt is None or created_dt < (startup_dt - timedelta(seconds=10)):
                                    continue

                            exp_dt = _parse_iso_dt(data.get("expires_at"))
                            if exp_dt is not None and exp_dt <= now_dt:
                                continue

                            seen_pending_ids.append(cmd_id)

                            device_id = str(data.get("device_id") or "").strip()
                            shed_id = str(data.get("shed_id") or "").strip()
                            req_farmer_ref = data.get("farmer_id") or data.get("requested_by")

                            dev = get_device_by_id(device_id) if device_id else None
                            if dev is None and shed_id:
                                matched_devs = get_devices_by_shed(shed_id)
                                dev = matched_devs[0] if matched_devs else None
                                device_id = dev.get("device_id", "") if dev else device_id

                            if not dev or dev.get("assignment_status") != "ASSIGNED" or not dev.get("assigned_farmer_id"):
                                try:
                                    doc.reference.set({
                                        "status": "REJECTED",
                                        "error_message": "Target device is unassigned or unregistered.",
                                        "updated_at": now_dt.isoformat(),
                                    }, merge=True)
                                except Exception:
                                    pass
                                continue

                            dev_farmer_id = dev["assigned_farmer_id"]
                            dev_shed_id = dev.get("shed_id") or shed_id
                            if shed_id and dev_shed_id and shed_id.lower() != dev_shed_id.lower():
                                try:
                                    doc.reference.set({
                                        "status": "REJECTED",
                                        "error_message": "Device shed mismatch.",
                                        "updated_at": now_dt.isoformat(),
                                    }, merge=True)
                                except Exception:
                                    pass
                                continue

                            if req_farmer_ref and req_farmer_ref not in ("admin", "superadmin", "system", "operator"):
                                resolved_req = get_user_by_id(req_farmer_ref) or get_user_by_username(req_farmer_ref)
                                req_role = (resolved_req.get("role") if resolved_req else "farmer")
                                req_uid = resolved_req.get("id") if resolved_req else req_farmer_ref
                                if req_role == "farmer" and req_uid != dev_farmer_id:
                                    try:
                                        doc.reference.set({
                                            "status": "REJECTED",
                                            "error_message": "Forbidden: Farmer does not own target device.",
                                            "updated_at": now_dt.isoformat(),
                                        }, merge=True)
                                    except Exception:
                                        pass
                                    continue

                            from app.services.telemetry_service import telemetry_service
                            current_state = telemetry_service.get_device_actuator_state(dev_shed_id)
                            payload_map = dict(data.get("command_payload") or {})
                            if not payload_map:
                                for k in ("actuator", "state", "value", "actuators", "cooler", "motor", "cooler_motor", "fan", "heater", "light", "light_brightness", "is_auto_mode"):
                                    if k in data:
                                        payload_map[k] = data[k]

                            merged_act = dict(current_state)
                            prefer_heater = False
                            if isinstance(payload_map.get("actuators"), dict):
                                merged_act.update(payload_map["actuators"])
                            elif payload_map.get("actuator"):
                                act_name = str(payload_map["actuator"])
                                act_val = payload_map.get("state")
                                if act_name == "cooler":
                                    merged_act["cooler"] = bool(act_val)
                                    merged_act["motor"] = bool(act_val)
                                    if act_val:
                                        merged_act["heater"] = False
                                elif act_name == "heater":
                                    merged_act["heater"] = bool(act_val)
                                    if act_val:
                                        merged_act["cooler"] = False
                                        merged_act["motor"] = False
                                        prefer_heater = True
                                elif act_name == "fan":
                                    merged_act["fan"] = bool(act_val)
                                elif act_name == "light":
                                    merged_act["light"] = bool(act_val)
                                    if not act_val:
                                        merged_act["light_brightness"] = 0
                                elif act_name == "light_brightness":
                                    val = max(0, min(100, int(payload_map.get("value") or 0)))
                                    merged_act["light_brightness"] = val
                                    merged_act["light"] = val > 0
                            else:
                                for k in ("cooler", "motor", "cooler_motor", "fan", "heater", "light", "light_brightness"):
                                    if k in payload_map:
                                        merged_act[k] = payload_map[k]
                                if payload_map.get("heater") is True and payload_map.get("cooler") is not True:
                                    prefer_heater = True

                            norm_act = self.normalize_actuators(merged_act, prefer_heater=prefer_heater)
                            is_auto = bool(payload_map.get("is_auto_mode", False if ("actuator" in payload_map or "actuators" in payload_map) else current_state.get("is_auto_mode", True)))
                            next_state = {
                                "actuators": norm_act,
                                "is_auto_mode": is_auto,
                                "temp_target": float(payload_map.get("temp_target") or current_state.get("temp_target") or 26.0),
                                "humidity_target": float(payload_map.get("humidity_target") or current_state.get("humidity_target") or 75.0),
                                "air_quality_target": payload_map.get("air_quality_target") or current_state.get("air_quality_target"),
                                "light_lux_target": payload_map.get("light_lux_target") or current_state.get("light_lux_target"),
                            }

                            self.mark_shed_cloud_state(dev_shed_id, next_state)
                            telemetry_service.apply_cloud_shed_snapshot(dev_shed_id, next_state)
                            try:
                                firestore_service.update_shed_actuators(dev_shed_id, {**next_state, "owner_farmer_id": dev_farmer_id})
                            except Exception:
                                pass

                            sent_iso = datetime.now(timezone.utc).isoformat()
                            try:
                                doc.reference.set({
                                    "status": "SENT",
                                    "sent_at": sent_iso,
                                    "updated_at": sent_iso,
                                }, merge=True)
                            except Exception:
                                pass

                            ws_payload = self.build_set_state_payload(
                                device_id=device_id,
                                farmer_id=dev_farmer_id,
                                shed_id=dev_shed_id,
                                state=next_state,
                                cmd_id=cmd_id,
                                source="firestore_command_watcher",
                            )
                            self.push_to_device_sync(
                                device_id,
                                ws_payload,
                                target_farmer_id=dev_farmer_id,
                                target_shed_id=dev_shed_id,
                                cmd_id=cmd_id,
                                enforce_ownership=True,
                                deduplicate=True,
                            )
                    except Exception as cb_err:
                        logger.warning("Firestore device_commands snapshot callback error: %s", cb_err)

                unsub = cmds_query.on_snapshot(_on_commands_snapshot)
                self._watcher_unsubscribes.append(unsub)
                started_any = True
        except Exception as e:
            logger.warning("Could not start Firestore device_commands watcher: %s", e)

        # 3. Watch `devices` collection for assignment changes
        try:
            devs_col = db.collection("devices")
            if hasattr(devs_col, "on_snapshot"):
                devs_state = {"initial": True}

                def _on_devices_snapshot(doc_snapshot, changes, read_time) -> None:
                    try:
                        if devs_state["initial"]:
                            devs_state["initial"] = False
                            return
                        for change in changes or []:
                            ctype = getattr(getattr(change, "type", None), "name", str(getattr(change, "type", "")))
                            if ctype not in ("ADDED", "MODIFIED"):
                                continue
                            doc = change.document
                            data = doc.to_dict() or {}
                            dev_id = str(data.get("device_id") or doc.id).strip()
                            if not dev_id:
                                continue
                            normalized = {**data, "id": dev_id, "device_id": dev_id}
                            sync_device_record_cache(normalized)

                            is_assigned = (
                                normalized.get("assignment_status") == "ASSIGNED"
                                and bool(normalized.get("assigned_farmer_id"))
                                and bool(normalized.get("shed_id"))
                            )
                            assign_key: Tuple[str, Optional[str], Optional[str]] = (
                                ("ASSIGNED", normalized.get("assigned_farmer_id"), normalized.get("shed_id"))
                                if is_assigned
                                else ("UNASSIGNED", None, None)
                            )
                            with self._lock:
                                conn = self._connections.get(dev_id)
                                if conn is None or conn.last_assignment_key == assign_key:
                                    continue
                            if is_assigned:
                                self.push_assigned_sync(dev_id, normalized)
                            else:
                                self.push_unassigned_sync(dev_id)
                    except Exception as cb_err:
                        logger.warning("Firestore devices snapshot callback error: %s", cb_err)

                unsub = devs_col.on_snapshot(_on_devices_snapshot)
                self._watcher_unsubscribes.append(unsub)
                started_any = True
        except Exception as e:
            logger.warning("Could not start Firestore devices watcher: %s", e)

        with self._lock:
            self._watchers_started = started_any
        return started_any

    def stop_firestore_watchers(self) -> None:
        with self._lock:
            for unsub in self._watcher_unsubscribes:
                try:
                    if hasattr(unsub, "unsubscribe"):
                        unsub.unsubscribe()
                    elif callable(unsub):
                        unsub()
                except Exception:
                    pass
            self._watcher_unsubscribes.clear()
            self._watchers_started = False


iot_push_hub = IoTPushHub()
