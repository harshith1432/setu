"""
IoT WebSocket Gateway & Device Status Router.

Provides the Cloud-First -> Backend Push -> ESP32 WebSocket channel:
- WS /api/v1/iot/ws and /api/v1/iot/ws/{path_device_id}
- GET /api/v1/iot/devices/status
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect, status

from app.core.config import settings
from app.core.security import get_current_user_payload
from app.models.schemas import TelemetryPayload
from app.services.db_service import (
    acknowledge_device_command,
    get_all_devices,
    get_device_by_id,
    get_devices_by_farmer,
    get_devices_by_shed,
    get_user_by_id,
    get_user_by_username,
    mark_device_offline,
    register_device,
    update_device_heartbeat,
)
from app.services.iot_push_hub import iot_push_hub
from app.services.telemetry_service import telemetry_service

logger = logging.getLogger("iot_router")

router = APIRouter(prefix="/iot", tags=["IoT WebSocket & Devices"])


def _extract_handshake_device_key(websocket: WebSocket) -> Optional[str]:
    hdr_key = websocket.headers.get("x-device-key") or websocket.headers.get("x-api-key")
    if hdr_key is not None and hdr_key.strip():
        return hdr_key.strip()
    qry_key = websocket.query_params.get("device_key")
    if qry_key is not None and qry_key.strip():
        return qry_key.strip()
    return None


async def _handle_esp32_websocket(
    websocket: WebSocket,
    path_device_id: Optional[str] = None,
) -> None:
    supplied_key = _extract_handshake_device_key(websocket)
    key_verified = False

    if supplied_key is not None:
        if supplied_key != settings.DEVICE_API_KEY:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid device key")
            return
        key_verified = True

    await websocket.accept()
    running_loop = asyncio.get_running_loop()
    iot_push_hub.set_event_loop(running_loop)

    active_device_id: Optional[str] = path_device_id.strip() if path_device_id else None
    registered_on_socket = False

    try:
        while True:
            raw_text = await websocket.receive_text()
            try:
                data = json.loads(raw_text)
            except Exception:
                if not key_verified:
                    await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid authentication frame")
                    return
                continue

            if not isinstance(data, dict):
                if not key_verified:
                    await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid authentication payload")
                    return
                continue

            msg_type = str(data.get("type") or data.get("event") or data.get("cmd") or "").strip().upper()

            if not key_verified:
                frame_key = str(data.get("device_key") or "").strip()
                if msg_type != "ONLINE" or frame_key != settings.DEVICE_API_KEY:
                    await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Device authentication failed")
                    return
                key_verified = True

            if msg_type == "ONLINE":
                dev_id = str(data.get("device_id") or active_device_id or "").strip()
                if not dev_id:
                    await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="device_id is required")
                    return

                active_device_id = dev_id
                mac_address = data.get("mac_address") or data.get("mac")
                firmware_version = str(data.get("firmware_version") or "1.0.0")
                ip_address = data.get("ip_address") or (websocket.client.host if websocket.client else None)
                device_name = data.get("device_name")
                now_iso = datetime.now(timezone.utc).isoformat()

                dev_record = register_device(
                    device_id=dev_id,
                    shed_id=None,
                    device_name=device_name,
                    firmware_version=firmware_version,
                    auth_mode="WS_DEVICE_KEY",
                    mac_address=mac_address,
                    ip_address=ip_address,
                    status="ONLINE",
                    ws_connected=True,
                    last_online_signal_at=now_iso,
                    last_seen_at=now_iso,
                )

                is_assigned = (
                    dev_record.get("assignment_status") == "ASSIGNED"
                    and bool(dev_record.get("assigned_farmer_id"))
                    and bool(dev_record.get("shed_id"))
                )
                assign_key = (
                    ("ASSIGNED", dev_record.get("assigned_farmer_id"), dev_record.get("shed_id"))
                    if is_assigned
                    else ("UNASSIGNED", None, None)
                )

                iot_push_hub.register_connection(
                    device_id=dev_id,
                    websocket=websocket,
                    mac_address=mac_address,
                    firmware_version=firmware_version,
                    ip_address=ip_address,
                    loop=running_loop,
                    assignment_key=assign_key,
                )
                registered_on_socket = True

                if not is_assigned:
                    await websocket.send_json({
                        "type": "REGISTERED",
                        "assigned": False,
                        "assignment_status": "UNASSIGNED",
                        "device_id": dev_id,
                        "farmer_id": None,
                        "shed_id": None,
                        "message": "Device registered and awaiting administrator assignment to a farmer.",
                    })
                else:
                    shed_id = str(dev_record["shed_id"])
                    state = telemetry_service.get_device_actuator_state(shed_id)
                    norm_act = iot_push_hub.normalize_actuators(state)
                    await websocket.send_json({
                        "type": "SYNC_STATE",
                        "assigned": True,
                        "assignment_status": "ASSIGNED",
                        "device_id": dev_id,
                        "farmer_id": dev_record.get("assigned_farmer_id"),
                        "farmer_name": dev_record.get("assigned_farmer_name"),
                        "shed_id": shed_id,
                        "is_auto_mode": bool(state.get("is_auto_mode", True)),
                        "temp_target": float(state.get("temp_target") if state.get("temp_target") is not None else 26.0),
                        "humidity_target": float(state.get("humidity_target") if state.get("humidity_target") is not None else 75.0),
                        "actuators": norm_act,
                        **norm_act,
                    })

            elif msg_type == "PING":
                if active_device_id:
                    update_device_heartbeat(active_device_id, ws_connected=True)
                await websocket.send_json({
                    "type": "PONG",
                    "device_id": active_device_id,
                    "ts": datetime.now(timezone.utc).isoformat(),
                })

            elif msg_type == "ACK":
                msg_dev_id = str(data.get("device_id") or active_device_id or "").strip()
                if not msg_dev_id or (active_device_id and msg_dev_id != active_device_id):
                    continue

                command_id = data.get("command_id") or data.get("cmd_id")
                raw_status = str(data.get("status") or ("APPLIED" if data.get("ok", True) else "REJECTED")).strip().upper()
                if raw_status not in ("ACKNOWLEDGED", "APPLIED", "REJECTED", "FAILED"):
                    raw_status = "APPLIED" if data.get("ok", True) else "REJECTED"

                applied_raw = data.get("applied_state") or data.get("actuators")
                applied_norm = iot_push_hub.normalize_actuators(applied_raw) if isinstance(applied_raw, dict) else None

                if command_id:
                    acknowledge_device_command(
                        command_id=str(command_id),
                        device_id=msg_dev_id,
                        status=raw_status,
                        error_message=data.get("error_message"),
                        applied_state=applied_norm,
                    )

                update_device_heartbeat(msg_dev_id, data.get("sequence_number"), ws_connected=True)
                dev_record = get_device_by_id(msg_dev_id)
                if dev_record and dev_record.get("assignment_status") == "ASSIGNED" and dev_record.get("shed_id"):
                    sync_payload: Dict[str, Any] = {
                        "device_id": msg_dev_id,
                        "status": raw_status,
                    }
                    if applied_norm is not None:
                        sync_payload["applied_state"] = applied_norm
                    if data.get("is_auto_mode") is not None:
                        sync_payload["is_auto_mode"] = bool(data["is_auto_mode"])
                    if data.get("sequence_number") is not None:
                        sync_payload["sequence_number"] = data["sequence_number"]
                    telemetry_service.report_device_state(str(dev_record["shed_id"]), sync_payload)

            elif msg_type == "TELEMETRY":
                if not active_device_id:
                    continue
                dev_record = get_device_by_id(active_device_id)
                if (
                    not dev_record
                    or dev_record.get("assignment_status") != "ASSIGNED"
                    or not dev_record.get("assigned_farmer_id")
                    or not dev_record.get("shed_id")
                ):
                    continue

                update_device_heartbeat(active_device_id, data.get("sequence_number"), ws_connected=True)
                if data.get("temperature") is not None and data.get("humidity") is not None:
                    try:
                        reading = TelemetryPayload(
                            shed_id=str(dev_record["shed_id"]),
                            device_id=active_device_id,
                            temperature=float(data["temperature"]),
                            humidity=float(data["humidity"]),
                            air_quality=float(data.get("air_quality", 88.0)),
                            light_lux=float(data.get("light_lux", 22.0)),
                            outside_temperature=data.get("outside_temperature"),
                            outside_humidity=data.get("outside_humidity"),
                            sequence_number=data.get("sequence_number"),
                            firmware_version=str(dev_record.get("firmware_version") or "1.0.0"),
                        )
                        telemetry_service.record_reading(reading)
                    except Exception as te:
                        logger.debug("WS telemetry validation/record notice for %s: %s", active_device_id, te)

    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.debug("ESP32 WebSocket loop ended for %s: %s", active_device_id, exc)
    finally:
        if registered_on_socket and active_device_id:
            removed = iot_push_hub.unregister_connection(active_device_id, websocket)
            if removed:
                mark_device_offline(active_device_id)


@router.websocket("/ws")
async def esp32_websocket_root(websocket: WebSocket):
    """Primary WebSocket endpoint for ESP32 hardware controllers."""
    await _handle_esp32_websocket(websocket, path_device_id=None)


@router.websocket("/ws/{path_device_id}")
async def esp32_websocket_with_device_id(websocket: WebSocket, path_device_id: str):
    """Device-ID path variant WebSocket endpoint for ESP32 hardware controllers."""
    await _handle_esp32_websocket(websocket, path_device_id=path_device_id)


@router.get("/devices/status")
def get_iot_devices_status(
    farmer_id: Optional[str] = Query(None),
    shed_id: Optional[str] = Query(None),
    user_payload: dict = Depends(get_current_user_payload),
) -> Dict[str, Any]:
    """
    Returns assigned ESP32 hardware status for the authenticated farmer (or queried farmer/shed for admins).
    """
    role = str(user_payload.get("role") or "farmer").lower()
    if role == "farmer":
        ident = user_payload.get("sub") or user_payload.get("user_id") or ""
        user = get_user_by_username(ident) or get_user_by_id(user_payload.get("user_id") or ident)
        target_farmer_id = str((user.get("id") if user else None) or user_payload.get("user_id") or "")
        target_shed_id = (user.get("shed_id") if user else None) or "shed_01"
        devices: List[Dict[str, Any]] = get_devices_by_farmer(target_farmer_id) if target_farmer_id else []
    else:
        if farmer_id:
            target_farmer_id = farmer_id
            devices = get_devices_by_farmer(farmer_id)
            target_shed_id = shed_id or (devices[0].get("shed_id") if devices else None)
        elif shed_id:
            target_shed_id = shed_id
            devices = get_devices_by_shed(shed_id)
            target_farmer_id = devices[0].get("assigned_farmer_id") if devices else None
        else:
            target_farmer_id = None
            target_shed_id = None
            devices = get_all_devices()

    online_devs = [d for d in devices if d.get("ws_connected") or d.get("status") == "ONLINE"]
    primary_dev = online_devs[0] if online_devs else (devices[0] if devices else None)

    return {
        "farmer_id": target_farmer_id,
        "shed_id": target_shed_id,
        "assigned_device_id": primary_dev.get("device_id") if primary_dev else None,
        "device_online": len(online_devs) > 0,
        "devices": devices,
    }
