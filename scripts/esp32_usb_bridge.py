#!/usr/bin/env python3
"""
Setu / SeriCare - ESP32 USB Serial Bridge
=========================================
Bridges a USB-connected ESP32 microcontroller (115200 baud JSON-lines protocol)
with Cloud Firestore (`sheds/{shed_id}` + `device_commands`) and/or the FastAPI
backend (`/api/v1/control/{shed_id}/device-state`, `/api/v1/telemetry/record`).

Usage:
    python scripts/esp32_usb_bridge.py [--port COMx] [--shed shed_01] [--backend http://127.0.0.1:8000]
    python scripts/esp32_usb_bridge.py --list-ports

Environment Variables (read from .env / backend/.env, never hardcoded):
    DEVICE_API_KEY               Device API key matching backend settings.DEVICE_API_KEY
    FIREBASE_PROJECT_ID          Firebase project ID (default: setu-a767c)
    FIREBASE_CREDENTIALS_PATH    Optional path to Firebase service account JSON
    FIREBASE_SERVICE_ACCOUNT_B64 Optional base64-encoded service account JSON
    FIREBASE_SERVICE_ACCOUNT_JSON Optional inline JSON service account string
"""

from __future__ import annotations

import argparse
import base64
from collections import deque
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

try:
    import httpx
except ImportError:  # pragma: no cover
    httpx = None

try:
    import serial
    import serial.tools.list_ports
except ImportError:  # pragma: no cover
    serial = None  # type: ignore[assignment]


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("esp32_usb_bridge")

REPO_ROOT = Path(__file__).resolve().parent.parent

ESP32_USB_KEYWORDS = (
    "cp210",
    "ch340",
    "ch341",
    "ch9102",
    "usb serial",
    "usb-serial",
    "uart",
    "esp32",
    "espressif",
    "silicon labs",
    "wch",
    "ftdi",
    "usb jtag",
)

# Common USB-UART Vendor IDs used on ESP32 dev boards
ESP32_USB_VIDS = {0x10C4, 0x1A86, 0x0403, 0x303A, 0x2341}

ACTUATOR_KEYS = ("cooler", "motor", "fan", "heater", "light", "light_brightness")


def load_environment() -> None:
    """Loads .env configuration from repository root or backend/.env without overriding OS env."""
    if load_dotenv is None:
        return
    for candidate in (REPO_ROOT / ".env", REPO_ROOT / "backend" / ".env"):
        if candidate.exists():
            load_dotenv(dotenv_path=candidate, override=False)


def normalize_actuator_state(
    state: Dict[str, Any],
    *,
    prefer_heater: bool = False,
) -> Dict[str, Any]:
    """
    Normalizes actuator dictionary and enforces hardware safety invariants:
    - cooler and heater cannot both be True simultaneously
    - motor strictly mirrors cooler state
    - light_brightness is clamped to [0, 100] and synced with light boolean
    """
    cooler = bool(state.get("cooler") or state.get("cooler_motor") or False)
    heater = bool(state.get("heater", False))
    if cooler and heater:
        if prefer_heater:
            cooler = False
        else:
            heater = False

    fan = bool(state.get("fan", False))
    raw_lb = state.get("light_brightness", 0)
    try:
        light_brightness = max(0, min(100, int(raw_lb if raw_lb is not None else 0)))
    except (TypeError, ValueError):
        light_brightness = 0

    if "light" in state:
        light = bool(state["light"])
        if not light:
            light_brightness = 0
        elif light_brightness == 0:
            light_brightness = 35
    else:
        light = light_brightness > 0

    return {
        "cooler": cooler,
        "motor": cooler,
        "fan": fan,
        "heater": heater,
        "light": light,
        "light_brightness": light_brightness,
    }


def format_set_state_command(state: Dict[str, Any]) -> str:
    """Formats the normalized SET_STATE JSON-line payload expected by the ESP32 firmware."""
    norm = normalize_actuator_state(state)
    payload = {
        "cmd": "SET_STATE",
        "cooler": norm["cooler"],
        "motor": norm["motor"],
        "fan": norm["fan"],
        "heater": norm["heater"],
        "light": norm["light"],
        "light_brightness": norm["light_brightness"],
    }
    return json.dumps(payload, separators=(",", ":")) + "\n"


def state_signature(state: Dict[str, Any]) -> Tuple[bool, bool, bool, bool, bool, int]:
    """Returns a comparable tuple representing actuator state for change detection."""
    norm = normalize_actuator_state(state)
    return (
        norm["cooler"],
        norm["motor"],
        norm["fan"],
        norm["heater"],
        norm["light"],
        norm["light_brightness"],
    )


def list_serial_ports() -> List[Dict[str, Any]]:
    """Returns metadata for all currently attached serial COM ports."""
    if serial is None:
        return []
    ports: List[Dict[str, Any]] = []
    for p in serial.tools.list_ports.comports():
        ports.append(
            {
                "device": p.device,
                "description": getattr(p, "description", "") or "",
                "manufacturer": getattr(p, "manufacturer", "") or "",
                "product": getattr(p, "product", "") or "",
                "hwid": getattr(p, "hwid", "") or "",
                "vid": getattr(p, "vid", None),
                "pid": getattr(p, "pid", None),
            }
        )
    return ports


def is_esp32_usb_port(port_info: Dict[str, Any]) -> bool:
    """Checks whether a serial port matches common ESP32 USB-UART bridges."""
    desc = " ".join(
        str(port_info.get(k) or "")
        for k in ("description", "manufacturer", "product", "hwid")
    ).lower()
    if "bluetooth" in desc:
        return False
    vid = port_info.get("vid")
    if vid in ESP32_USB_VIDS:
        return True
    return any(kw in desc for kw in ESP32_USB_KEYWORDS)


def auto_detect_esp32_port() -> Optional[str]:
    """Finds the first connected ESP32 USB-UART COM port, or None if unavailable."""
    ports = list_serial_ports()
    for p in ports:
        if is_esp32_usb_port(p):
            return str(p["device"])
    return None


def parse_interactive_command(
    raw_line: str,
    current_state: Dict[str, Any],
) -> Tuple[str, Optional[Dict[str, Any]], str]:
    """
    Parses an interactive terminal command into (action, new_state, message).
    Actions: 'update', 'status', 'help', 'quit', 'noop', 'error'.
    """
    cmd = raw_line.strip()
    if not cmd:
        return ("noop", None, "")

    parts = cmd.lower().split()
    head = parts[0]

    if head in ("quit", "exit", "q"):
        return ("quit", None, "Shutting down bridge...")
    if head == "status":
        return ("status", None, "")
    if head in ("help", "?"):
        return (
            "help",
            None,
            "Commands: cooler on|off | fan on|off | heater on|off | light on|off|<0-100> | status | quit",
        )

    if len(parts) < 2:
        return ("error", None, f"Invalid command '{cmd}'. Type 'help' for usage.")

    arg = parts[1]
    next_state = dict(current_state)

    if head in ("cooler", "fan", "heater"):
        if arg not in ("on", "off", "1", "0", "true", "false"):
            return ("error", None, f"Usage: {head} on|off")
        val = arg in ("on", "1", "true")
        next_state[head] = val
        prefer_heater = False
        if head == "cooler":
            next_state["motor"] = val
            if val:
                next_state["heater"] = False
        elif head == "heater" and val:
            next_state["cooler"] = False
            next_state["motor"] = False
            prefer_heater = True
        norm = normalize_actuator_state(next_state, prefer_heater=prefer_heater)
        return ("update", norm, f"Updated {head} -> {'ON' if val else 'OFF'}")

    if head == "light":
        if arg in ("on", "true"):
            next_state["light"] = True
            if int(next_state.get("light_brightness") or 0) == 0:
                next_state["light_brightness"] = 35
        elif arg in ("off", "false"):
            next_state["light"] = False
            next_state["light_brightness"] = 0
        else:
            try:
                pct = max(0, min(100, int(arg)))
            except ValueError:
                return ("error", None, "Usage: light on|off|<0-100>")
            next_state["light_brightness"] = pct
            next_state["light"] = pct > 0
        norm = normalize_actuator_state(next_state)
        return (
            "update",
            norm,
            f"Updated light -> {'ON' if norm['light'] else 'OFF'} ({norm['light_brightness']}%)",
        )

    return ("error", None, f"Unknown command '{cmd}'. Type 'help' for usage.")


def init_firestore_client() -> Optional[Any]:
    """
    Initializes Firebase Admin Firestore client if credentials are configured.
    Returns None cleanly if Firebase Admin SDK or credentials are not available.
    """
    try:
        import firebase_admin
        from firebase_admin import credentials, firestore
    except ImportError:
        logger.info("firebase-admin not installed; Firestore listener disabled.")
        return None

    project_id = os.getenv("FIREBASE_PROJECT_ID", "setu-a767c").strip() or "setu-a767c"
    sa_b64 = os.getenv("FIREBASE_SERVICE_ACCOUNT_B64", "").strip()
    sa_json = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()

    cred_candidates = [
        os.getenv("FIREBASE_CREDENTIALS_PATH", "").strip(),
        os.getenv("FIREBASE_SERVICE_ACCOUNT_KEY", "").strip(),
        os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip(),
        str(REPO_ROOT / "credentials" / "firebase-service-account.json"),
        str(REPO_ROOT / "firebase-service-account.json"),
    ]
    sa_path = next((p for p in cred_candidates if p and os.path.exists(p)), None)

    cred = None
    if len(sa_b64) > 20:
        try:
            decoded = base64.b64decode(sa_b64).decode("utf-8")
            cred = credentials.Certificate(json.loads(decoded))
        except Exception as e:
            logger.warning("Failed parsing FIREBASE_SERVICE_ACCOUNT_B64: %s", e)

    if cred is None and len(sa_json) > 20:
        try:
            cred = credentials.Certificate(json.loads(sa_json))
        except Exception as e:
            logger.warning("Failed parsing FIREBASE_SERVICE_ACCOUNT_JSON: %s", e)

    if cred is None and sa_path:
        try:
            cred = credentials.Certificate(sa_path)
        except Exception as e:
            logger.warning("Failed loading Firebase service account file: %s", e)

    if cred is None:
        logger.info("No Firebase credentials detected; using backend HTTP polling mode.")
        return None

    try:
        if not firebase_admin._apps:
            firebase_admin.initialize_app(cred, options={"projectId": project_id})
        client = firestore.client()
        logger.info("Connected to Cloud Firestore (project=%s)", project_id)
        return client
    except Exception as e:
        logger.warning("Firestore initialization skipped (%s); using backend HTTP polling.", e)
        return None


class ESP32USBBridge:
    """Bidirectional serial + Cloud Firestore + FastAPI backend bridge for ESP32."""

    def __init__(
        self,
        port: str,
        baud: int = 115200,
        shed_id: str = "shed_01",
        device_id: Optional[str] = None,
        backend_url: str = "http://127.0.0.1:8000",
        device_api_key: str = "",
        poll_interval: float = 1.5,
    ) -> None:
        self.port = port
        self.baud = baud
        self.shed_id = shed_id
        self.device_id = device_id or f"esp32_{shed_id}"
        self.backend_url = backend_url.rstrip("/")
        self.device_api_key = device_api_key.strip()
        self.poll_interval = max(0.5, float(poll_interval))

        self._stop_event = threading.Event()
        self._state_lock = threading.RLock()
        self._serial_lock = threading.Lock()
        self._serial_conn: Optional[Any] = None

        self._desired_state: Dict[str, Any] = normalize_actuator_state({})
        self._last_sent_sig: Optional[Tuple[bool, bool, bool, bool, bool, int]] = None
        self._last_applied_state: Dict[str, Any] = {}
        self._local_override_until: float = 0.0
        self._processed_commands: deque = deque(maxlen=256)

        self._firestore_db: Optional[Any] = None
        self._snapshot_watches: List[Any] = []
        self._http_client = (
            httpx.Client(timeout=3.0) if httpx is not None else None
        )

    def _auth_headers(self) -> Dict[str, str]:
        if not self.device_api_key:
            return {}
        return {"X-Device-Key": self.device_api_key}

    def open_serial(self) -> bool:
        """Opens the USB serial connection to the ESP32."""
        if serial is None:
            logger.error("pyserial is not installed. Run: uv pip install pyserial")
            return False
        with self._serial_lock:
            if self._serial_conn is not None and getattr(self._serial_conn, "is_open", False):
                return True
            try:
                conn = serial.Serial(
                    port=self.port,
                    baudrate=self.baud,
                    timeout=0.5,
                    write_timeout=1.0,
                )
                self._serial_conn = conn
                logger.info("Opened USB serial port %s @ %d baud", self.port, self.baud)
                time.sleep(1.5)  # Allow ESP32 UART settle after port open
                return True
            except Exception as e:
                logger.warning("Could not open serial port %s: %s", self.port, e)
                self._serial_conn = None
                return False

    def close_serial(self) -> None:
        with self._serial_lock:
            if self._serial_conn is not None:
                try:
                    self._serial_conn.close()
                except Exception:
                    pass
                self._serial_conn = None

    def send_state_to_esp32(self, state: Dict[str, Any], *, force: bool = False) -> bool:
        """Writes SET_STATE JSON line to ESP32 over USB serial if state changed or forced."""
        norm = normalize_actuator_state(state)
        sig = state_signature(norm)

        with self._state_lock:
            if not force and self._last_sent_sig == sig:
                return False
            self._desired_state = dict(norm)

        cmd_line = format_set_state_command(norm)
        with self._serial_lock:
            conn = self._serial_conn
            if conn is None or not getattr(conn, "is_open", False):
                logger.debug("Serial port closed; queued state %s", cmd_line.strip())
                return False
            try:
                conn.write(cmd_line.encode("utf-8"))
                conn.flush()
                with self._state_lock:
                    self._last_sent_sig = sig
                logger.info("-> ESP32 (%s): %s", self.port, cmd_line.strip())
                return True
            except Exception as e:
                logger.warning("Serial write failed (%s): %s", self.port, e)
                self.close_serial()
                return False

    def apply_remote_state(self, state_map: Dict[str, Any], source: str) -> None:
        """Applies a state update received from Firestore or Backend if changed."""
        if not isinstance(state_map, dict):
            return
        has_any = any(k in state_map for k in ACTUATOR_KEYS)
        if not has_any:
            return

        with self._state_lock:
            if time.monotonic() < self._local_override_until:
                return
            merged = dict(self._desired_state)
            for k in ACTUATOR_KEYS:
                if k in state_map and state_map[k] is not None:
                    merged[k] = state_map[k]
            prefer_heater = bool(state_map.get("heater")) and not bool(state_map.get("cooler"))
            norm = normalize_actuator_state(merged, prefer_heater=prefer_heater)
            if state_signature(norm) == state_signature(self._desired_state) and self._last_sent_sig is not None:
                return

        logger.info("[%s] Actuator update detected -> %s", source, norm)
        self.send_state_to_esp32(norm)

    def sync_state_upstream(self, state: Dict[str, Any], command_id: Optional[str] = None) -> None:
        """Pushes local/hardware state confirmation to Backend and Firestore."""
        norm = normalize_actuator_state(state)
        if self._http_client is not None and self.device_api_key:
            try:
                body = {
                    "device_id": self.device_id,
                    "is_auto_mode": False,
                    **norm,
                }
                if command_id:
                    body["command_id"] = command_id
                self._http_client.post(
                    f"{self.backend_url}/api/v1/control/{self.shed_id}/device-state",
                    json=body,
                    headers=self._auth_headers(),
                )
            except Exception as e:
                logger.debug("Upstream backend device-state sync notice: %s", e)

        if self._firestore_db is not None:
            try:
                now_iso = datetime.now(timezone.utc).isoformat()
                self._firestore_db.collection("sheds").document(self.shed_id).set(
                    {
                        "shed_id": self.shed_id,
                        "actuators": norm,
                        "is_auto_mode": False,
                        "updated_at": now_iso,
                    },
                    merge=True,
                )
            except Exception as e:
                logger.debug("Upstream Firestore sync notice: %s", e)

    def acknowledge_command(self, command_id: str, state: Dict[str, Any], status: str = "APPLIED") -> None:
        """Marks a queued device command as APPLIED on Backend and Firestore."""
        norm = normalize_actuator_state(state)
        if self._http_client is not None and self.device_api_key:
            try:
                self._http_client.post(
                    f"{self.backend_url}/api/v1/control/commands/ack",
                    json={
                        "command_id": command_id,
                        "device_id": self.device_id,
                        "status": status,
                        "applied_state": norm,
                    },
                    headers=self._auth_headers(),
                )
            except Exception as e:
                logger.debug("Backend command ack notice: %s", e)

        if self._firestore_db is not None:
            try:
                now_iso = datetime.now(timezone.utc).isoformat()
                self._firestore_db.collection("device_commands").document(command_id).set(
                    {
                        "status": status,
                        "acknowledged_at": now_iso,
                        "applied_at": now_iso if status == "APPLIED" else None,
                        "applied_state": norm,
                        "updated_at": now_iso,
                    },
                    merge=True,
                )
            except Exception as e:
                logger.debug("Firestore command ack notice: %s", e)

    def forward_telemetry(self, msg: Dict[str, Any]) -> None:
        """Forwards parsed ESP32 sensor readings to FastAPI Backend (with Firestore fallback)."""
        temp = msg.get("temperature", msg.get("indoor_temp", msg.get("temp")))
        hum = msg.get("humidity", msg.get("indoor_hum", msg.get("hum")))
        if temp is None or hum is None:
            return

        payload: Dict[str, Any] = {
            "shed_id": msg.get("shed_id") or self.shed_id,
            "device_id": msg.get("device_id") or self.device_id,
            "temperature": float(temp),
            "humidity": float(hum),
        }
        if msg.get("air_quality", msg.get("aqi")) is not None:
            payload["air_quality"] = float(msg.get("air_quality", msg.get("aqi")))
        if msg.get("light_lux", msg.get("lux")) is not None:
            payload["light_lux"] = float(msg.get("light_lux", msg.get("lux")))
        if msg.get("outside_temperature") is not None:
            payload["outside_temperature"] = float(msg["outside_temperature"])
        if msg.get("outside_humidity") is not None:
            payload["outside_humidity"] = float(msg["outside_humidity"])
        if msg.get("sequence_number") is not None:
            payload["sequence_number"] = int(msg["sequence_number"])

        backend_ok = False
        if self._http_client is not None and self.device_api_key:
            try:
                resp = self._http_client.post(
                    f"{self.backend_url}/api/v1/telemetry/record",
                    json=payload,
                    headers=self._auth_headers(),
                )
                backend_ok = 200 <= resp.status_code < 300
                if not backend_ok:
                    logger.warning("Backend telemetry POST returned %d: %s", resp.status_code, resp.text[:160])
            except Exception as e:
                logger.debug("Backend telemetry POST unreachable: %s", e)

        if not backend_ok and self._firestore_db is not None:
            try:
                now_iso = datetime.now(timezone.utc).isoformat()
                with self._state_lock:
                    act = dict(self._desired_state)
                doc_ref = self._firestore_db.collection("shed_telemetry").document()
                fs_record = {
                    "id": doc_ref.id,
                    "shed_id": payload["shed_id"],
                    "timestamp": now_iso,
                    "indoor_temp": payload["temperature"],
                    "indoor_hum": payload["humidity"],
                    "air_quality": payload.get("air_quality", 88.0),
                    "light_lux": payload.get("light_lux", 22.0),
                    **act,
                }
                doc_ref.set(fs_record)
                self._firestore_db.collection("sheds").document(self.shed_id).set(
                    {"latest_reading": fs_record, "updated_at": now_iso},
                    merge=True,
                )
            except Exception as e:
                logger.debug("Firestore telemetry fallback error: %s", e)

    def handle_serial_json(self, msg: Dict[str, Any]) -> None:
        """Handles a parsed JSON message received from the ESP32 over USB serial."""
        msg_type = str(msg.get("type") or msg.get("event") or "").lower()

        if msg_type == "ack" or msg.get("ack") is True or "applied_state" in msg:
            if msg.get("ok") is False:
                logger.warning("<- ESP32 ACK ERROR: %s", msg)
                return
            applied = (
                msg.get("applied_state")
                if isinstance(msg.get("applied_state"), dict)
                else (msg.get("actuators") if isinstance(msg.get("actuators"), dict) else msg)
            )
            has_actuator_keys = any(
                k in applied for k in (*ACTUATOR_KEYS, "cooler_motor")
            )
            if not has_actuator_keys:
                logger.info("<- ESP32 ACK: %s", msg)
                return
            norm = normalize_actuator_state(applied)
            with self._state_lock:
                self._last_applied_state = norm
            logger.info("<- ESP32 ACK: %s", norm)
            self.sync_state_upstream(norm, command_id=msg.get("command_id"))
            if msg.get("command_id"):
                self.acknowledge_command(str(msg["command_id"]), norm, status=str(msg.get("status") or "APPLIED"))
            return

        if msg_type == "telemetry" or any(k in msg for k in ("temperature", "indoor_temp", "temp")):
            logger.info(
                "<- ESP32 TELEMETRY: T=%.1f°C RH=%.1f%%",
                float(msg.get("temperature", msg.get("indoor_temp", msg.get("temp", 0)))),
                float(msg.get("humidity", msg.get("indoor_hum", msg.get("hum", 0)))),
            )
            self.forward_telemetry(msg)
            return

        logger.info("<- ESP32 JSON: %s", msg)

    def _start_firestore_listeners(self) -> None:
        self._firestore_db = init_firestore_client()
        if self._firestore_db is None:
            return

        def on_shed_snapshot(doc_snapshot: Any, changes: Any, read_time: Any) -> None:
            for doc in doc_snapshot:
                if not doc.exists:
                    continue
                data = doc.to_dict() or {}
                act_map = data.get("actuators")
                if isinstance(act_map, dict) and act_map:
                    self.apply_remote_state(act_map, source="Firestore")

        def on_commands_snapshot(col_snapshot: Any, changes: Any, read_time: Any) -> None:
            for doc in col_snapshot:
                cmd = doc.to_dict() or {}
                cmd_id = cmd.get("command_id") or doc.id
                if cmd_id in self._processed_commands:
                    continue
                if cmd.get("status") not in ("PENDING", "QUEUED", "SENT"):
                    continue
                if cmd.get("device_id") not in (self.device_id, f"esp32_{self.shed_id}", None):
                    continue

                self._processed_commands.append(cmd_id)
                cmd_type = cmd.get("command_type", "SET_ACTUATOR")
                payload = cmd.get("command_payload") if isinstance(cmd.get("command_payload"), dict) else {}

                if cmd_type == "SET_ACTUATOR":
                    with self._state_lock:
                        next_state = dict(self._desired_state)
                    if any(k in payload for k in ACTUATOR_KEYS):
                        for k in ACTUATOR_KEYS:
                            if k in payload and payload[k] is not None:
                                next_state[k] = payload[k]
                    elif "actuator" in payload or "actuator" in cmd:
                        act_name = payload.get("actuator") or cmd.get("actuator")
                        act_val = payload.get("state") if "state" in payload else cmd.get("state")
                        if act_name == "light_brightness":
                            lb = max(0, min(100, int(payload.get("value") or act_val or 0)))
                            next_state["light_brightness"] = lb
                            next_state["light"] = lb > 0
                        elif act_name in ("cooler", "fan", "heater", "light"):
                            next_state[act_name] = bool(act_val)
                    prefer_heater = payload.get("actuator") == "heater" and bool(payload.get("state"))
                    norm = normalize_actuator_state(next_state, prefer_heater=prefer_heater)
                    self.send_state_to_esp32(norm)
                    self.acknowledge_command(cmd_id, norm, status="APPLIED")

        try:
            shed_watch = self._firestore_db.collection("sheds").document(self.shed_id).on_snapshot(on_shed_snapshot)
            cmd_watch = (
                self._firestore_db.collection("device_commands")
                .where("shed_id", "==", self.shed_id)
                .on_snapshot(on_commands_snapshot)
            )
            self._snapshot_watches.extend([shed_watch, cmd_watch])
            logger.info("Firestore real-time listeners active on sheds/%s & device_commands", self.shed_id)
        except Exception as e:
            logger.warning("Failed starting Firestore listeners: %s", e)

    def _serial_reader_loop(self) -> None:
        while not self._stop_event.is_set():
            if self._serial_conn is None or not getattr(self._serial_conn, "is_open", False):
                if self.open_serial():
                    with self._state_lock:
                        current = dict(self._desired_state)
                    self.send_state_to_esp32(current, force=True)
                else:
                    self._stop_event.wait(2.0)
                    continue

            try:
                raw_bytes = self._serial_conn.readline()
                if not raw_bytes:
                    continue
                line = raw_bytes.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                if line.startswith("{"):
                    try:
                        parsed = json.loads(line)
                        if isinstance(parsed, dict):
                            self.handle_serial_json(parsed)
                            continue
                    except json.JSONDecodeError:
                        pass
                logger.info("[ESP32] %s", line)
            except Exception as e:
                logger.warning("Serial read error (%s); reconnecting...", e)
                self.close_serial()
                self._stop_event.wait(1.0)

    def _backend_poller_loop(self) -> None:
        if self._http_client is None:
            logger.warning("httpx not installed; backend HTTP polling disabled.")
            return
        if not self.device_api_key:
            logger.warning(
                "DEVICE_API_KEY is not set in .env/environment; backend HTTP polling disabled to avoid 401s."
            )
            return

        logger.info("Backend HTTP poller active: %s/api/v1/control/%s/device-state", self.backend_url, self.shed_id)
        while not self._stop_event.is_set():
            try:
                resp = self._http_client.get(
                    f"{self.backend_url}/api/v1/control/{self.shed_id}/device-state",
                    headers=self._auth_headers(),
                )
                if resp.status_code == 200:
                    data = resp.json()
                    self.apply_remote_state(data, source="Backend")
                elif resp.status_code == 401:
                    logger.warning("Backend rejected DEVICE_API_KEY (401). Check .env DEVICE_API_KEY.")
            except Exception as e:
                logger.debug("Backend poll notice: %s", e)

            self._stop_event.wait(self.poll_interval)

    def _interactive_console_loop(self) -> None:
        if not sys.stdin or not sys.stdin.isatty():
            return
        print(
            "\nInteractive ESP32 Bridge Console ready. Type 'help' for commands "
            "(cooler on, fan on, heater on, light 50, status, quit)."
        )
        while not self._stop_event.is_set():
            try:
                line = input("esp32> ")
            except (EOFError, KeyboardInterrupt):
                self._stop_event.set()
                break

            with self._state_lock:
                snapshot = dict(self._desired_state)
            action, new_state, message = parse_interactive_command(line, snapshot)

            if action == "quit":
                print(message)
                self._stop_event.set()
                break
            elif action == "status":
                with self._state_lock:
                    desired = dict(self._desired_state)
                    applied = dict(self._last_applied_state)
                print(
                    f"Shed={self.shed_id} Port={self.port} "
                    f"SerialOpen={bool(self._serial_conn and getattr(self._serial_conn, 'is_open', False))} "
                    f"Firestore={'ON' if self._firestore_db else 'OFF'} "
                    f"Desired={desired} Applied={applied or 'pending'}"
                )
            elif action in ("help", "error") and message:
                print(message)
            elif action == "update" and new_state is not None:
                with self._state_lock:
                    self._local_override_until = time.monotonic() + 2.5
                self.send_state_to_esp32(new_state, force=True)
                self.sync_state_upstream(new_state)
                print(message)

    def run(self) -> int:
        if not self.open_serial():
            logger.error("Unable to open serial port '%s'. Check USB connection and permissions.", self.port)
            return 1

        self._start_firestore_listeners()

        threads = [
            threading.Thread(target=self._serial_reader_loop, name="serial-reader", daemon=True),
            threading.Thread(target=self._backend_poller_loop, name="backend-poller", daemon=True),
        ]
        for t in threads:
            t.start()

        try:
            if sys.stdin and sys.stdin.isatty():
                self._interactive_console_loop()
            else:
                while not self._stop_event.is_set():
                    self._stop_event.wait(0.5)
        except KeyboardInterrupt:
            logger.info("Interrupted by user.")
        finally:
            self.stop()
        return 0

    def stop(self) -> None:
        self._stop_event.set()
        for watch in self._snapshot_watches:
            try:
                watch.unsubscribe()
            except Exception:
                pass
        self._snapshot_watches.clear()
        self.close_serial()
        if self._http_client is not None:
            try:
                self._http_client.close()
            except Exception:
                pass


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Setu ESP32 USB Serial Bridge (Cloud Firestore + FastAPI Backend <-> USB UART)"
    )
    parser.add_argument("--port", default=None, help="ESP32 COM/ttyUSB port (auto-detected if omitted)")
    parser.add_argument("--baud", type=int, default=115200, help="Serial baud rate (default: 115200)")
    parser.add_argument("--shed", default="shed_01", help="Target shed ID (default: shed_01)")
    parser.add_argument("--device", default=None, help="Device ID (default: esp32_<shed>)")
    parser.add_argument(
        "--backend",
        default=os.getenv("SETU_BACKEND_URL", "http://127.0.0.1:8000"),
        help="FastAPI backend base URL (default: http://127.0.0.1:8000)",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=1.5,
        help="Backend device-state polling interval in seconds (default: 1.5)",
    )
    parser.add_argument(
        "--list-ports",
        action="store_true",
        help="List detected serial COM ports and exit",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    load_environment()
    args = build_arg_parser().parse_args(argv)

    if args.list_ports:
        ports = list_serial_ports()
        if not ports:
            print("No serial COM ports detected.")
        else:
            for p in ports:
                tag = " [ESP32 USB-UART]" if is_esp32_usb_port(p) else ""
                print(f"- {p['device']}: {p['description']}{tag}")
        return 0

    port = args.port or auto_detect_esp32_port()
    if not port:
        ports = list_serial_ports()
        print("No ESP32 USB-UART COM port detected yet.")
        if ports:
            print("Available serial ports:")
            for p in ports:
                print(f"  - {p['device']}: {p['description']}")
        print(
            "Next steps:\n"
            "  1. Connect your ESP32 board using a data-capable USB cable.\n"
            "  2. Install Silicon Labs CP210x or WCH CH340/CH9102 USB-UART drivers if needed.\n"
            "  3. Re-run with `python scripts/esp32_usb_bridge.py` or specify `--port COMx`."
        )
        return 0

    device_api_key = os.getenv("DEVICE_API_KEY", "").strip()
    bridge = ESP32USBBridge(
        port=port,
        baud=args.baud,
        shed_id=args.shed,
        device_id=args.device,
        backend_url=args.backend,
        device_api_key=device_api_key,
        poll_interval=args.poll_interval,
    )
    return bridge.run()


if __name__ == "__main__":
    raise SystemExit(main())
