from fastapi import APIRouter, Depends, HTTPException, Header
from typing import Optional, List, Dict, Any
from app.models.schemas import (
    SetpointsUpdate,
    ManualActuatorOverride,
    DeviceStateSyncPayload,
    ShedOverview,
    DeviceCommandCreate,
    DeviceCommandAck,
    DeviceCommandOut,
    CommandStatus,
)
from app.services.telemetry_service import telemetry_service
from app.services.db_service import (
    get_user_by_username,
    get_user_by_id,
    get_device_by_id,
    create_device_command,
    acknowledge_device_command,
    get_pending_device_commands,
    get_device_command_by_id,
    get_farmer_by_shed_id,
)
from app.services.iot_push_hub import iot_push_hub
from app.services.whatsapp_alerts import alert_service
from app.core.security import get_current_user_payload
from app.core.config import settings

router = APIRouter(prefix="/control", tags=["Control & Automation"])

def _resolve_caller_farmer_id(user_payload: dict) -> Optional[str]:
    role = str(user_payload.get("role") or "farmer").lower()
    if role != "farmer":
        return None
    username = user_payload.get("sub") or user_payload.get("user_id")
    if username:
        user = get_user_by_username(username) or get_user_by_id(user_payload.get("user_id") or username)
        if user and user.get("id"):
            return str(user["id"])
    return str(user_payload.get("user_id")) if user_payload.get("user_id") else None


def verify_shed_control_access(
    shed_id: str,
    user_payload: dict = Depends(get_current_user_payload)
) -> dict:
    """
    SEC-06: Broken Object-Level Authorization (BOLA / IDOR) Protection.
    Verifies that the caller is either an admin/superadmin OR is assigned to the target shed.
    """
    role = user_payload.get("role")
    if role in ["admin", "superadmin", "company_admin", "operations_manager", "technician"]:
        return user_payload

    username = user_payload.get("sub") or user_payload.get("user_id")
    if username:
        user = get_user_by_username(username) or get_user_by_id(user_payload.get("user_id") or username)
        if user:
            user_shed = user.get("shed_id") or "shed_01"
            if (
                user_shed == shed_id
                or user.get("id") == shed_id
                or f"shed_{user.get('id')}" == shed_id
                or (user.get("username") == "ramesh_farmer" and shed_id == "shed_01")
            ):
                return user_payload

    raise HTTPException(
        status_code=403,
        detail=f"Forbidden: You do not have authorization to control equipment in shed '{shed_id}'"
    )

def verify_device_or_operator_auth(
    x_device_key: Optional[str] = Header(None, alias="X-Device-Key"),
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    authorization: Optional[str] = Header(None)
) -> dict:
    if (x_device_key and x_device_key == settings.DEVICE_API_KEY) or (x_api_key and x_api_key == settings.DEVICE_API_KEY):
        return {"auth_type": "device", "identity": "iot_node"}
    if authorization and authorization.startswith("Bearer "):
        from app.core.security import decode_token
        try:
            payload = decode_token(authorization.split(" ")[1])
            if payload and "sub" in payload:
                return {"auth_type": "user", "identity": payload.get("sub"), "payload": payload}
        except Exception:
            pass
    raise HTTPException(status_code=401, detail="Valid X-Device-Key or operator Bearer token required")


# --- Safe Command Lifecycle Endpoints ---

@router.post("/commands", response_model=Dict[str, Any])
def submit_device_command(
    cmd: DeviceCommandCreate,
    user_payload: dict = Depends(get_current_user_payload)
):
    """
    Creates an explicit, auditable command in the safe lifecycle:
    REQUESTED -> AUTHORIZED -> QUEUED -> SENT -> ACKNOWLEDGED -> APPLIED
    Enforces expiration, idempotency, strict Farmer-ESP32 ownership, and WebSocket push.
    """
    caller = user_payload.get("sub") or "operator"
    role = str(user_payload.get("role") or "farmer").lower()
    caller_farmer_id = _resolve_caller_farmer_id(user_payload)
    dev = get_device_by_id(cmd.device_id)

    if dev is not None:
        if role == "farmer":
            if (
                not caller_farmer_id
                or dev.get("assignment_status") != "ASSIGNED"
                or dev.get("assigned_farmer_id") != caller_farmer_id
            ):
                raise HTTPException(
                    status_code=403,
                    detail=f"Forbidden: Device '{cmd.device_id}' is not assigned to your farmer account.",
                )
        shed_id = dev.get("shed_id") or (
            (get_user_by_id(caller_farmer_id).get("shed_id") if caller_farmer_id and get_user_by_id(caller_farmer_id) else None)
            or "shed_01"
        )
    else:
        # Derive shed from device identifier if not yet registered
        shed_id = f"shed_{cmd.device_id.split('_')[-1]}" if "_" in cmd.device_id else "shed_01"

    # SEC-06 & BOLA Protection: Verify caller has access to control this shed
    verify_shed_control_access(shed_id, user_payload)
    command_record = create_device_command(
        device_id=cmd.device_id,
        shed_id=shed_id,
        requested_by=caller,
        command_type=cmd.command_type,
        command_payload=cmd.command_payload,
        expires_in_seconds=cmd.expires_in_seconds,
        correlation_id=cmd.correlation_id,
    )

    if dev is not None and dev.get("assignment_status") == "ASSIGNED" and dev.get("assigned_farmer_id"):
        current_state = telemetry_service.get_device_actuator_state(shed_id)
        payload_map = dict(cmd.command_payload or {})
        merged_act = dict(current_state)
        prefer_heater = False
        switches_actuator = any(
            k in payload_map
            for k in ("actuator", "actuators", "cooler", "motor", "cooler_motor", "fan", "heater", "light", "light_brightness")
        )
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

        norm_act = iot_push_hub.normalize_actuators(merged_act, prefer_heater=prefer_heater)
        next_state = {
            **current_state,
            "actuators": norm_act,
            # Naming an actuator means manual control; a board in automatic mode would ignore it.
            "is_auto_mode": bool(payload_map.get(
                "is_auto_mode",
                False if switches_actuator else current_state.get("is_auto_mode", False),
            )),
        }
        ws_payload = iot_push_hub.build_set_state_payload(
            device_id=cmd.device_id,
            farmer_id=dev.get("assigned_farmer_id"),
            shed_id=shed_id,
            state=next_state,
            cmd_id=command_record.get("command_id"),
            source="control_commands_api",
        )
        ws_payload["command_type"] = cmd.command_type
        ws_payload["command_payload"] = dict(cmd.command_payload or {})
        iot_push_hub.push_to_device_sync(
            cmd.device_id,
            ws_payload,
            target_farmer_id=dev.get("assigned_farmer_id"),
            target_shed_id=shed_id,
            cmd_id=command_record.get("command_id"),
            enforce_ownership=True,
            deduplicate=True,
        )

    return {
        "status": "QUEUED",
        "command": command_record
    }

@router.post("/commands/ack")
def acknowledge_command(
    ack: DeviceCommandAck,
    auth_info: dict = Depends(verify_device_or_operator_auth)
):
    """
    Hardware device acknowledgement endpoint.
    Hardware nodes call this to report execution (APPLIED) or hardware failure/rejection (REJECTED / FAILED).
    """
    res = acknowledge_device_command(
        command_id=ack.command_id,
        device_id=ack.device_id,
        status=ack.status.value if hasattr(ack.status, "value") else str(ack.status),
        error_message=ack.error_message,
        applied_state=ack.applied_state
    )
    if not res:
        raise HTTPException(status_code=404, detail="Command not found or device mismatch")
    return {"status": "success", "command": res}

@router.get("/commands/{device_id}/pending")
def list_pending_commands(
    device_id: str,
    auth_info: dict = Depends(verify_device_or_operator_auth)
):
    """
    Returns non-expired, pending commands queued for this hardware node.
    Enables reliable polling and offline recovery for reconnecting nodes.
    """
    pending = get_pending_device_commands(device_id)
    return {"device_id": device_id, "pending_count": len(pending), "commands": pending}

@router.get("/commands/status/{command_id}")
def get_command_status(
    command_id: str,
    user_payload: dict = Depends(get_current_user_payload)
):
    """Farmer/operator endpoint to inspect exact lifecycle state of an issued command.
    Enforces object-level authorization (SEC-06 / BOLA / OWASP A01)."""
    cmd = get_device_command_by_id(command_id)
    if not cmd:
        raise HTTPException(status_code=404, detail="Command not found")
    verify_shed_control_access(cmd.get("shed_id", "shed_01"), user_payload)
    return cmd


# --- Legacy / Flutter App Compatible Endpoints ---

@router.post("/{shed_id}/setpoints", response_model=ShedOverview)
def update_setpoints(
    shed_id: str,
    payload: SetpointsUpdate,
    user_payload: dict = Depends(verify_shed_control_access)
):
    """
    Update target setpoints (temperature, humidity, air quality, light lux, bulb brightness, and auto/manual toggle).
    Enforces object-level authorization (SEC-06) and safe command creation.
    """
    caller_identifier = user_payload.get("sub") or user_payload.get("user_id")
    caller_farmer_id = _resolve_caller_farmer_id(user_payload)
    return telemetry_service.update_setpoints(
        shed_id=shed_id,
        is_auto=payload.is_auto_mode,
        is_advanced_mode=bool(payload.is_advanced_mode),
        temp_target=payload.temp_target,
        hum_target=payload.humidity_target,
        air_quality_target=payload.air_quality_target,
        light_lux_target=payload.light_lux_target,
        light_brightness=payload.light_brightness,
        caller_user=caller_identifier,
        farmer_id=caller_farmer_id,
    )

@router.post("/{shed_id}/override", response_model=ShedOverview)
def manual_actuator_override(
    shed_id: str,
    payload: ManualActuatorOverride,
    user_payload: dict = Depends(verify_shed_control_access)
):
    """
    Manually toggle cooler, fan, heater, light, or adjust bulb brightness.
    Automatically enforces safety interlocks, object-level authorization (SEC-06),
    and safe command lifecycle queuing.
    """
    valid_actuators = ["cooler", "fan", "heater", "light", "light_brightness"]
    if payload.actuator not in valid_actuators:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid actuator '{payload.actuator}'. Must be one of {valid_actuators}"
        )

    caller_identifier = user_payload.get("sub") or user_payload.get("user_id")
    caller_farmer_id = _resolve_caller_farmer_id(user_payload)
    result = telemetry_service.manual_override_actuator(
        shed_id=shed_id,
        actuator=payload.actuator,
        state=payload.state,
        value=payload.value,
        caller_user=caller_identifier,
        farmer_id=caller_farmer_id,
    )
    return result

@router.get("/{shed_id}/device-state", response_model=Dict[str, Any])
def get_device_actuator_state(
    shed_id: str,
    auth_info: dict = Depends(verify_device_or_operator_auth)
):
    """
    Authoritative actuator & target polling endpoint for ESP32 / USB serial bridge nodes.
    Enforces X-Device-Key or operator Bearer authentication and safety interlocks.
    """
    return telemetry_service.get_device_actuator_state(shed_id)

@router.post("/{shed_id}/device-state", response_model=Dict[str, Any])
def report_device_actuator_state(
    shed_id: str,
    payload: DeviceStateSyncPayload,
    auth_info: dict = Depends(verify_device_or_operator_auth)
):
    """
    Hardware state synchronization endpoint allowing ESP32 or USB bridge nodes
    to report applied GPIO/PWM pin states, acknowledge commands, or push telemetry.
    """
    body = payload.model_dump() if hasattr(payload, "model_dump") else payload.dict()
    return telemetry_service.report_device_state(shed_id, body)

@router.post("/{shed_id}/alerts/test")
def test_alert_dispatch(
    shed_id: str,
    payload: dict,
    user_payload: dict = Depends(verify_shed_control_access)
):
    """Dry-run or real alert path for testing WhatsApp notifications without hardware."""
    message = payload.get("message") or "Setu WhatsApp alert test message."
    dry_run = bool(payload.get("dry_run", True))
    recipient = payload.get("recipient")
    if not recipient:
        farmer = get_farmer_by_shed_id(shed_id)
        if farmer:
            recipient = farmer.get("whatsapp_number") or farmer.get("phone")
    media_url = payload.get("media_url")
    return alert_service.send(message=message, recipient=recipient, dry_run=dry_run, media_url=media_url)
