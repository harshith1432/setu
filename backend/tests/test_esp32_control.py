import os
import sys
import uuid
import json
import pytest
import httpx

from app.main import app
from app.core.config import settings
from app.core.security import create_access_token
from app.services.telemetry_service import telemetry_service
from app.services.firestore_service import firestore_service
from app.services.db_service import (
    create_device_command,
    get_device_command_by_id,
    get_shed_settings,
    save_shed_settings,
)

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from scripts.esp32_usb_bridge import (  # noqa: E402
    ESP32USBBridge,
    format_set_state_command,
    is_esp32_usb_port,
    normalize_actuator_state,
    parse_interactive_command,
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def async_client():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


def _farmer_headers() -> dict:
    token = create_access_token(data={"sub": "ramesh_farmer", "role": "farmer"})
    return {"Authorization": f"Bearer {token}"}


def _device_headers() -> dict:
    return {"X-Device-Key": settings.DEVICE_API_KEY}


@pytest.mark.anyio
async def test_device_state_auth_gate(async_client):
    """GET /api/v1/control/shed_01/device-state rejects unauthenticated callers (401) and allows X-Device-Key (200)."""
    unauth = await async_client.get("/api/v1/control/shed_01/device-state")
    assert unauth.status_code == 401

    bad_key = await async_client.get(
        "/api/v1/control/shed_01/device-state",
        headers={"X-Device-Key": "invalid-device-key"},
    )
    assert bad_key.status_code == 401

    auth = await async_client.get(
        "/api/v1/control/shed_01/device-state",
        headers=_device_headers(),
    )
    assert auth.status_code == 200
    body = auth.json()
    assert body["shed_id"] == "shed_01"
    for key in (
        "is_auto_mode",
        "cooler",
        "motor",
        "fan",
        "heater",
        "light",
        "light_brightness",
        "temp_target",
        "humidity_target",
        "updated_at",
    ):
        assert key in body


@pytest.mark.anyio
async def test_actuator_overrides_motor_coupling_and_interlock(async_client):
    """Verify cooler/motor coupling, heater/cooler mutual exclusion, fan, and light/brightness overrides."""
    farmer_hdrs = _farmer_headers()
    device_hdrs = _device_headers()

    # Start with heater ON -> cooler & motor must be False
    res_heater_init = await async_client.post(
        "/api/v1/control/shed_01/override",
        json={"actuator": "heater", "state": True},
        headers=farmer_hdrs,
    )
    assert res_heater_init.status_code == 200
    state_init = (await async_client.get("/api/v1/control/shed_01/device-state", headers=device_hdrs)).json()
    assert state_init["heater"] is True
    assert state_init["cooler"] is False
    assert state_init["motor"] is False
    assert state_init["is_auto_mode"] is False

    # 1. Clicking cooler ON turns cooler=True AND motor=True and forces heater=False
    res_cooler = await async_client.post(
        "/api/v1/control/shed_01/override",
        json={"actuator": "cooler", "state": True},
        headers=farmer_hdrs,
    )
    assert res_cooler.status_code == 200
    assert res_cooler.json()["actuators"]["cooler"] is True
    assert res_cooler.json()["actuators"]["motor"] is True
    assert res_cooler.json()["actuators"]["heater"] is False

    dev_after_cooler = (await async_client.get("/api/v1/control/shed_01/device-state", headers=device_hdrs)).json()
    assert dev_after_cooler["cooler"] is True
    assert dev_after_cooler["motor"] is True
    assert dev_after_cooler["heater"] is False

    # 2. Clicking heater ON turns heater=True and forces cooler=False AND motor=False
    res_heater = await async_client.post(
        "/api/v1/control/shed_01/override",
        json={"actuator": "heater", "state": True},
        headers=farmer_hdrs,
    )
    assert res_heater.status_code == 200
    assert res_heater.json()["actuators"]["heater"] is True
    assert res_heater.json()["actuators"]["cooler"] is False
    assert res_heater.json()["actuators"]["motor"] is False

    dev_after_heater = (await async_client.get("/api/v1/control/shed_01/device-state", headers=device_hdrs)).json()
    assert dev_after_heater["heater"] is True
    assert dev_after_heater["cooler"] is False
    assert dev_after_heater["motor"] is False

    # 3. Clicking fan ON turns fan=True
    res_fan = await async_client.post(
        "/api/v1/control/shed_01/override",
        json={"actuator": "fan", "state": True},
        headers=farmer_hdrs,
    )
    assert res_fan.status_code == 200
    dev_after_fan = (await async_client.get("/api/v1/control/shed_01/device-state", headers=device_hdrs)).json()
    assert dev_after_fan["fan"] is True

    # 4. Clicking light / light_brightness updates light & light_brightness
    res_light_on = await async_client.post(
        "/api/v1/control/shed_01/override",
        json={"actuator": "light", "state": True},
        headers=farmer_hdrs,
    )
    assert res_light_on.status_code == 200
    dev_after_light = (await async_client.get("/api/v1/control/shed_01/device-state", headers=device_hdrs)).json()
    assert dev_after_light["light"] is True
    assert dev_after_light["light_brightness"] > 0

    res_pwm = await async_client.post(
        "/api/v1/control/shed_01/override",
        json={"actuator": "light_brightness", "state": True, "value": 72},
        headers=farmer_hdrs,
    )
    assert res_pwm.status_code == 200
    dev_after_pwm = (await async_client.get("/api/v1/control/shed_01/device-state", headers=device_hdrs)).json()
    assert dev_after_pwm["light"] is True
    assert dev_after_pwm["light_brightness"] == 72

    res_light_off = await async_client.post(
        "/api/v1/control/shed_01/override",
        json={"actuator": "light", "state": False},
        headers=farmer_hdrs,
    )
    assert res_light_off.status_code == 200
    dev_after_off = (await async_client.get("/api/v1/control/shed_01/device-state", headers=device_hdrs)).json()
    assert dev_after_off["light"] is False
    assert dev_after_off["light_brightness"] == 0


@pytest.mark.anyio
async def test_pending_commands_and_ack_lifecycle(async_client):
    """Verify pending commands are persisted & returned in pure Firebase/in-memory mode and transition on ack."""
    farmer_hdrs = _farmer_headers()
    device_hdrs = _device_headers()

    # Trigger an override on shed_01 -> queues a command for esp32_shed_01
    override_res = await async_client.post(
        "/api/v1/control/shed_01/override",
        json={"actuator": "cooler", "state": True},
        headers=farmer_hdrs,
    )
    assert override_res.status_code == 200

    pending_res = await async_client.get(
        "/api/v1/control/commands/esp32_shed_01/pending",
        headers=device_hdrs,
    )
    assert pending_res.status_code == 200
    pdata = pending_res.json()
    assert pdata["device_id"] == "esp32_shed_01"
    assert pdata["pending_count"] >= 1
    assert len(pdata["commands"]) >= 1

    latest_cmd = pdata["commands"][-1]
    cmd_id = latest_cmd["command_id"]
    assert latest_cmd["status"] in ("QUEUED", "SENT")

    # Acknowledge the command as APPLIED
    ack_res = await async_client.post(
        "/api/v1/control/commands/ack",
        json={
            "command_id": cmd_id,
            "device_id": "esp32_shed_01",
            "status": "APPLIED",
            "applied_state": {"cooler": True, "motor": True, "heater": False},
        },
        headers=device_hdrs,
    )
    assert ack_res.status_code == 200
    ack_data = ack_res.json()
    assert ack_data["status"] == "success"
    assert ack_data["command"]["command_id"] == cmd_id
    assert ack_data["command"]["status"] == "APPLIED"
    assert ack_data["command"]["applied_at"] is not None

    # Verify acknowledged command is no longer pending
    pending_after = (
        await async_client.get("/api/v1/control/commands/esp32_shed_01/pending", headers=device_hdrs)
    ).json()
    remaining_ids = [c["command_id"] for c in pending_after["commands"]]
    assert cmd_id not in remaining_ids

    # Verify status lookup reflects APPLIED
    stored = get_device_command_by_id(cmd_id)
    assert stored is not None
    assert stored["status"] == "APPLIED"


@pytest.mark.anyio
async def test_post_device_state_sync_and_command_ack(async_client):
    """POST /api/v1/control/{shed_id}/device-state syncs hardware pins, enforces interlock, and acks commands."""
    device_hdrs = _device_headers()
    cmd = create_device_command(
        device_id="esp32_shed_01",
        shed_id="shed_01",
        requested_by="test_runner",
        command_type="SET_ACTUATOR",
        command_payload={"actuator": "fan", "state": True},
        correlation_id=f"corr_{uuid.uuid4().hex[:6]}",
    )

    unauth = await async_client.post("/api/v1/control/shed_01/device-state", json={"fan": True})
    assert unauth.status_code == 401

    sync_res = await async_client.post(
        "/api/v1/control/shed_01/device-state",
        json={
            "device_id": "esp32_shed_01",
            "command_id": cmd["command_id"],
            "cooler": True,
            "heater": True,  # Invalid simultaneous hardware request -> interlock must force heater=False
            "fan": True,
            "light_brightness": 45,
        },
        headers=device_hdrs,
    )
    assert sync_res.status_code == 200
    body = sync_res.json()
    assert body["status"] == "synced"
    assert body["command_acknowledged"] is True
    assert body["cooler"] is True
    assert body["motor"] is True
    assert body["heater"] is False
    assert body["fan"] is True
    assert body["light"] is True
    assert body["light_brightness"] == 45

    acked = get_device_command_by_id(cmd["command_id"])
    assert acked is not None
    assert acked["status"] == "APPLIED"


def test_shed_settings_and_firestore_hydration(monkeypatch):
    """Verify shed_settings persist in pure Firebase mode and get_device_actuator_state hydrates from Firestore."""
    test_shed = f"shed_test_{uuid.uuid4().hex[:6]}"
    saved = save_shed_settings(
        shed_id=test_shed,
        is_advanced_mode=True,
        is_auto_mode=False,
        custom_temp_target=24.5,
        custom_hum_target=72.0,
        custom_light_brightness=60,
        updated_by="pytest",
    )
    assert saved["shed_id"] == test_shed
    assert saved["is_auto_mode"] is False

    loaded = get_shed_settings(test_shed)
    assert loaded is not None
    assert loaded["is_advanced_mode"] is True
    assert loaded["custom_temp_target"] == 24.5

    # Ensure cold hydration from firestore_service.get_shed_actuators enforces safety interlock & motor sync
    telemetry_service.sheds.pop(test_shed, None)
    monkeypatch.setattr(
        firestore_service,
        "get_shed_actuators",
        lambda sid: {
            "shed_id": sid,
            "is_auto_mode": False,
            "temp_target": 24.5,
            "humidity_target": 72.0,
            "actuators": {
                "cooler": True,
                "heater": True,  # Simulated conflict in Firestore document
                "fan": True,
                "light": True,
                "light_brightness": 55,
            },
        } if sid == test_shed else None,
    )

    hydrated = telemetry_service.get_device_actuator_state(test_shed)
    assert hydrated["shed_id"] == test_shed
    assert hydrated["is_auto_mode"] is False
    assert hydrated["cooler"] is True
    assert hydrated["motor"] is True
    assert hydrated["heater"] is False  # Safety interlock enforced on hydration
    assert hydrated["fan"] is True
    assert hydrated["light"] is True
    assert hydrated["light_brightness"] == 55
    telemetry_service.sheds.pop(test_shed, None)


def test_usb_bridge_protocol_and_cli_helpers():
    """Verify esp32_usb_bridge serial JSON formatting, safety interlocks, port detection, and CLI commands."""
    norm = normalize_actuator_state({"cooler": True, "heater": True, "fan": True, "light_brightness": 150})
    assert norm == {
        "cooler": True,
        "motor": True,
        "fan": True,
        "heater": False,
        "light": True,
        "light_brightness": 100,
    }

    line = format_set_state_command({"cooler": True, "fan": False, "heater": False, "light": True, "light_brightness": 50})
    assert line.endswith("\n")
    parsed = json.loads(line)
    assert parsed == {
        "cmd": "SET_STATE",
        "cooler": True,
        "motor": True,
        "fan": False,
        "heater": False,
        "light": True,
        "light_brightness": 50,
    }

    assert is_esp32_usb_port({"device": "COM4", "description": "Silicon Labs CP210x USB to UART Bridge", "vid": 0x10C4}) is True
    assert is_esp32_usb_port({"device": "COM5", "description": "USB-SERIAL CH340 (COM5)", "vid": 0x1A86}) is True
    assert is_esp32_usb_port({"device": "COM9", "description": "Standard Serial over Bluetooth link", "vid": None}) is False

    action1, st1, _ = parse_interactive_command("cooler on", {"heater": True})
    assert action1 == "update"
    assert st1["cooler"] is True and st1["motor"] is True and st1["heater"] is False

    action2, st2, _ = parse_interactive_command("heater on", st1)
    assert action2 == "update"
    assert st2["heater"] is True and st2["cooler"] is False and st2["motor"] is False

    action3, st3, _ = parse_interactive_command("light 50", st2)
    assert action3 == "update"
    assert st3["light"] is True and st3["light_brightness"] == 50

    assert parse_interactive_command("status", st3)[0] == "status"
    assert parse_interactive_command("quit", st3)[0] == "quit"

    # Verify ESP32 firmware emitAck nested 'actuators' payload is parsed accurately
    bridge = ESP32USBBridge(port="COM_TEST", shed_id="shed_01", backend_url="http://127.0.0.1:8000", device_api_key="")
    bridge.handle_serial_json(
        {
            "type": "ack",
            "ok": True,
            "cmd": "SET_STATE",
            "actuators": {
                "cooler": True,
                "cooler_motor": True,
                "fan": False,
                "heater": False,
                "light": True,
                "light_brightness": 35,
            },
        }
    )
    assert bridge._last_applied_state == {
        "cooler": True,
        "motor": True,
        "fan": False,
        "heater": False,
        "light": True,
        "light_brightness": 35,
    }
    bridge.stop()
