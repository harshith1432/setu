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


def _cleanup_test_entities(user_ids: list[str], shed_ids: list[str], device_ids: list[str]) -> None:
    """Removes ephemeral test users, sheds, and devices from local stores and Firestore."""
    from app.services import db_service

    with db_service._fallback_users_lock:
        users = db_service._load_fallback_users()
        changed = False
        for uid in user_ids:
            if uid in users:
                users.pop(uid, None)
                changed = True
        if changed:
            with open(db_service.FALLBACK_USERS_FILE, "w", encoding="utf-8") as f:
                json.dump(users, f, indent=2)

    with db_service._fallback_sheds_lock:
        sheds = db_service._load_fallback_sheds()
        changed = False
        for sid in shed_ids:
            if sid in sheds:
                sheds.pop(sid, None)
                changed = True
        if changed:
            with open(db_service.FALLBACK_SHEDS_FILE, "w", encoding="utf-8") as f:
                json.dump(sheds, f, indent=2)

    with db_service._fallback_devices_lock:
        devs = db_service._load_fallback_devices()
        changed = False
        for did in device_ids:
            if did in devs:
                devs.pop(did, None)
                changed = True
        if changed:
            db_service._write_fallback_devices(devs)

    if firestore_service.is_available and firestore_service.client is not None:
        for uid in user_ids:
            try:
                firestore_service.client.collection("users").document(uid).delete()
            except Exception:
                pass
        for sid in shed_ids:
            try:
                firestore_service.client.collection("sheds").document(sid).delete()
            except Exception:
                pass
        for did in device_ids:
            try:
                firestore_service.client.collection("devices").document(did).delete()
            except Exception:
                pass

    for sid in shed_ids:
        telemetry_service.sheds.pop(sid, None)
    db_service.invalidate_user_cache()
    db_service.invalidate_device_cache()


def test_unique_shed_allocation_firebase_only(monkeypatch):
    """
    Verify get_next_available_shed_id allocates unique shed_XX sequentially even
    when USE_FIREBASE_ONLY=true / is_postgres_available() is False.
    """
    from app.services import db_service

    monkeypatch.setattr(db_service, "is_postgres_available", lambda: False)
    fake_farmers = [{"id": "f1", "shed_id": "shed_01", "role": "farmer"}]
    monkeypatch.setattr(db_service, "get_all_farmers", lambda: list(fake_farmers))
    monkeypatch.setattr(db_service, "_load_fallback_users", lambda: {})
    monkeypatch.setattr(db_service, "_load_fallback_sheds", lambda: {"shed_01": {"id": "shed_01"}})
    monkeypatch.setattr(firestore_service, "_db", None)

    next_1 = db_service.get_next_available_shed_id()
    assert next_1 == "shed_02"
    fake_farmers.append({"id": "f2", "shed_id": next_1, "role": "farmer"})
    next_2 = db_service.get_next_available_shed_id()
    assert next_2 == "shed_03"
    assert next_1 != next_2


def test_cloud_first_websocket_ownership_isolation_and_reconnect():
    """
    End-to-end verification of Cloud-First -> Backend Push -> ESP32 WebSocket:
    1. Unique shed_id allocation for newly registered Farmer A & Farmer B.
    2. WebSocket auth gate (rejects bad key with 1008) & ONLINE -> REGISTERED (UNASSIGNED).
    3. Unassigned ESP32 NEVER receives commands from any farmer.
    4. Admin assigns ESP32 to Farmer A -> live WS receives ASSIGNED; admin/farmers & admin/devices update.
    5. Farmer A overrides shed_A -> WS receives SET_STATE with matching farmer_id and sends ACK -> APPLIED.
    6. Farmer B cannot control Farmer A's shed or device_id (403); Farmer B operating shed_B sends ZERO commands to Farmer A's ESP32.
    7. Disconnect + reconnect -> ONLINE receives SYNC_STATE with latest cloud actuator state.
    8. Reassignment clears previous farmer's assigned_device_id; unassign pushes UNASSIGNED + all OFF.
    """
    from starlette.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect
    from app.services import db_service

    suffix = uuid.uuid4().hex[:6]
    dev_id = f"esp32_ws_test_{suffix}"
    created_users: list[str] = []
    created_sheds: list[str] = []
    created_devices: list[str] = [dev_id]

    try:
        with TestClient(app) as client:
            # 1. Register Farmer A and Farmer B -> must get distinct shed_ids
            reg_a = client.post(
                "/api/v1/auth/register",
                json={
                    "username": f"farmer_a_{suffix}",
                    "password": "Password@123",
                    "full_name": "Farmer Alpha",
                    "phone": f"+9191{int(suffix, 16) % 100000000:08d}",
                    "farm_name": "Alpha Silk Farm",
                    "region": "Kolar",
                },
            )
            assert reg_a.status_code == 200, reg_a.text
            data_a = reg_a.json()
            farmer_a = data_a["user"]
            farmer_a_id = farmer_a["id"]
            shed_a = farmer_a["shed_id"]
            hdrs_a = {"Authorization": f"Bearer {data_a['access_token']}"}
            created_users.append(farmer_a_id)
            created_sheds.append(shed_a)

            reg_b = client.post(
                "/api/v1/auth/register",
                json={
                    "username": f"farmer_b_{suffix}",
                    "password": "Password@123",
                    "full_name": "Farmer Beta",
                    "phone": f"+9192{int(suffix, 16) % 100000000:08d}",
                    "farm_name": "Beta Silk Farm",
                    "region": "Mandya",
                },
            )
            assert reg_b.status_code == 200, reg_b.text
            data_b = reg_b.json()
            farmer_b = data_b["user"]
            farmer_b_id = farmer_b["id"]
            shed_b = farmer_b["shed_id"]
            hdrs_b = {"Authorization": f"Bearer {data_b['access_token']}"}
            created_users.append(farmer_b_id)
            created_sheds.append(shed_b)

            assert shed_a != shed_b
            assert shed_a != "shed_01" and shed_b != "shed_01"

            admin_token = create_access_token(data={"sub": "admin", "role": "superadmin"})
            admin_hdrs = {"Authorization": f"Bearer {admin_token}"}

            # 2a. WebSocket auth gate via bad query param
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect("/api/v1/iot/ws?device_key=wrong-key") as bad_ws:
                    bad_ws.receive_json()

            # 2b. WebSocket auth gate via bad device_key in ONLINE frame
            with client.websocket_connect("/api/v1/iot/ws") as bad_frame_ws:
                bad_frame_ws.send_json({
                    "type": "ONLINE",
                    "device_id": dev_id,
                    "device_key": "invalid-frame-key",
                })
                with pytest.raises(WebSocketDisconnect) as exc_info:
                    bad_frame_ws.receive_json()
                assert exc_info.value.code == 1008

            # 3. Valid ESP32 connect -> ONLINE -> REGISTERED (UNASSIGNED)
            with client.websocket_connect(f"/api/v1/iot/ws?device_key={settings.DEVICE_API_KEY}") as ws:
                ws.send_json({
                    "type": "ONLINE",
                    "device_id": dev_id,
                    "mac_address": "AA:BB:CC:11:22:33",
                    "firmware_version": "v2.5.0",
                })
                reg_msg = ws.receive_json()
                assert reg_msg["type"] == "REGISTERED"
                assert reg_msg["assigned"] is False
                assert reg_msg["assignment_status"] == "UNASSIGNED"
                assert reg_msg["device_id"] == dev_id
                assert reg_msg["farmer_id"] is None
                assert reg_msg["shed_id"] is None

                # Ensure device appears in /admin/devices as UNASSIGNED & ws_connected=True, without fake GW devices
                devs_res = client.get("/api/v1/admin/devices", headers=admin_hdrs)
                assert devs_res.status_code == 200
                all_devs = devs_res.json()
                assert not any(d.get("device_id") == "GW-ESP32-SHED_01" for d in all_devs)
                matched_dev = next((d for d in all_devs if d.get("device_id") == dev_id), None)
                assert matched_dev is not None
                assert matched_dev["ws_connected"] is True
                assert matched_dev["assignment_status"] == "UNASSIGNED"

                # Unassigned ESP32 MUST NOT receive commands from Farmer A or Farmer B
                res_unassigned_a = client.post(
                    f"/api/v1/control/{shed_a}/override",
                    json={"actuator": "cooler", "state": True},
                    headers=hdrs_a,
                )
                assert res_unassigned_a.status_code == 200
                res_unassigned_b = client.post(
                    f"/api/v1/control/{shed_b}/override",
                    json={"actuator": "heater", "state": True},
                    headers=hdrs_b,
                )
                assert res_unassigned_b.status_code == 200

                # Deterministic FIFO check: PING yields PONG immediately with ZERO SET_STATE frames
                ws.send_json({"type": "PING"})
                pong_msg = ws.receive_json()
                assert pong_msg["type"] == "PONG"

                # 4. Admin assigns ESP32 to Farmer A -> live WS receives ASSIGNED immediately
                assign_res = client.post(
                    f"/api/v1/admin/devices/{dev_id}/assign",
                    json={"farmer_id": farmer_a_id, "shed_id": shed_a},
                    headers=admin_hdrs,
                )
                assert assign_res.status_code == 200, assign_res.text
                assigned_msg = ws.receive_json()
                assert assigned_msg["type"] == "ASSIGNED"
                assert assigned_msg["assigned"] is True
                assert assigned_msg["assignment_status"] == "ASSIGNED"
                assert assigned_msg["device_id"] == dev_id
                assert assigned_msg["farmer_id"] == farmer_a_id
                assert assigned_msg["shed_id"] == shed_a

                # Check /admin/farmers & /admin/devices & /iot/devices/status & /sheds/{shed_a}/overview
                farmers_res = client.get("/api/v1/admin/farmers", headers=admin_hdrs)
                assert farmers_res.status_code == 200
                farmers_map = {f["id"]: f for f in farmers_res.json()}
                assert farmers_map[farmer_a_id]["assigned_device_id"] == dev_id
                assert farmers_map[farmer_a_id]["assigned_device_status"] == "ONLINE"
                assert farmers_map[farmer_b_id]["assigned_device_id"] is None
                assert farmers_map[farmer_b_id]["assigned_device_status"] == "UNASSIGNED"

                status_a = client.get("/api/v1/iot/devices/status", headers=hdrs_a)
                assert status_a.status_code == 200
                assert status_a.json()["assigned_device_id"] == dev_id
                assert status_a.json()["device_online"] is True

                status_b = client.get("/api/v1/iot/devices/status", headers=hdrs_b)
                assert status_b.status_code == 200
                assert status_b.json()["assigned_device_id"] is None
                assert status_b.json()["device_online"] is False
                assert status_b.json()["devices"] == []

                ov_a = client.get(f"/api/v1/sheds/{shed_a}/overview", headers=hdrs_a)
                assert ov_a.status_code == 200
                assert ov_a.json()["assigned_device_id"] == dev_id
                assert ov_a.json()["device_online"] is True
                assert ov_a.json()["assignment_status"] == "ASSIGNED"

                # 5. Farmer A toggles cooler ON -> WS receives SET_STATE -> sends ACK -> APPLIED
                ov_cooler = client.post(
                    f"/api/v1/control/{shed_a}/override",
                    json={"actuator": "cooler", "state": True},
                    headers=hdrs_a,
                )
                assert ov_cooler.status_code == 200
                set_state_msg = ws.receive_json()
                assert set_state_msg["type"] == "SET_STATE"
                assert set_state_msg["device_id"] == dev_id
                assert set_state_msg["farmer_id"] == farmer_a_id
                assert set_state_msg["shed_id"] == shed_a
                assert set_state_msg["actuators"]["cooler"] is True
                assert set_state_msg["actuators"]["motor"] is True
                assert set_state_msg["actuators"]["cooler_motor"] is True
                assert set_state_msg["actuators"]["heater"] is False
                cmd_id = set_state_msg.get("command_id")
                assert cmd_id

                ws.send_json({
                    "type": "ACK",
                    "device_id": dev_id,
                    "command_id": cmd_id,
                    "status": "APPLIED",
                    "applied_state": set_state_msg["actuators"],
                })
                # Confirm PING roundtrip ensures ACK processing completed
                ws.send_json({"type": "PING"})
                assert ws.receive_json()["type"] == "PONG"

                cmd_status = client.get(f"/api/v1/control/commands/status/{cmd_id}", headers=hdrs_a)
                assert cmd_status.status_code == 200
                assert cmd_status.json()["status"] == "APPLIED"

                # 6. Farmer B tries to control Farmer A's shed or device_id -> 403 Forbidden
                forbid_shed = client.post(
                    f"/api/v1/control/{shed_a}/override",
                    json={"actuator": "heater", "state": True},
                    headers=hdrs_b,
                )
                assert forbid_shed.status_code == 403

                forbid_cmd = client.post(
                    "/api/v1/control/commands",
                    json={
                        "device_id": dev_id,
                        "command_type": "SET_ACTUATOR",
                        "command_payload": {"actuator": "heater", "state": True},
                    },
                    headers=hdrs_b,
                )
                assert forbid_cmd.status_code == 403

                # Farmer B controlling their OWN shed pushes ZERO commands to Farmer A's ESP32
                own_b = client.post(
                    f"/api/v1/control/{shed_b}/override",
                    json={"actuator": "fan", "state": True},
                    headers=hdrs_b,
                )
                assert own_b.status_code == 200

                ws.send_json({"type": "PING"})
                assert ws.receive_json()["type"] == "PONG"

            # 7. After disconnect (power cut), device is OFFLINE; Farmer A updates fan -> reconnect gets SYNC_STATE
            dev_offline = db_service.get_device_by_id(dev_id)
            assert dev_offline is not None
            assert dev_offline["ws_connected"] is False
            assert dev_offline["status"] == "OFFLINE"

            ov_fan = client.post(
                f"/api/v1/control/{shed_a}/override",
                json={"actuator": "fan", "state": True},
                headers=hdrs_a,
            )
            assert ov_fan.status_code == 200

            with client.websocket_connect(f"/api/v1/iot/ws?device_key={settings.DEVICE_API_KEY}") as ws_reconnected:
                ws_reconnected.send_json({
                    "type": "ONLINE",
                    "device_id": dev_id,
                    "mac_address": "AA:BB:CC:11:22:33",
                    "firmware_version": "v2.5.0",
                })
                sync_msg = ws_reconnected.receive_json()
                assert sync_msg["type"] == "SYNC_STATE"
                assert sync_msg["assigned"] is True
                assert sync_msg["device_id"] == dev_id
                assert sync_msg["farmer_id"] == farmer_a_id
                assert sync_msg["shed_id"] == shed_a
                assert sync_msg["actuators"]["cooler"] is True
                assert sync_msg["actuators"]["cooler_motor"] is True
                assert sync_msg["actuators"]["fan"] is True

                # 8. Reassign dev_id to Farmer B -> Farmer A loses assigned_device_id; Farmer B gets it
                reassign_res = client.post(
                    f"/api/v1/admin/devices/{dev_id}/assign",
                    json={"farmer_id": farmer_b_id, "shed_id": shed_b},
                    headers=admin_hdrs,
                )
                assert reassign_res.status_code == 200
                reassigned_msg = ws_reconnected.receive_json()
                assert reassigned_msg["type"] == "ASSIGNED"
                assert reassigned_msg["farmer_id"] == farmer_b_id
                assert reassigned_msg["shed_id"] == shed_b

                farmers_after_reassign = {
                    f["id"]: f for f in client.get("/api/v1/admin/farmers", headers=admin_hdrs).json()
                }
                assert farmers_after_reassign[farmer_a_id]["assigned_device_id"] is None
                assert farmers_after_reassign[farmer_b_id]["assigned_device_id"] == dev_id

                # Unassign pushes UNASSIGNED + all relays OFF
                unassign_res = client.post(f"/api/v1/admin/devices/{dev_id}/unassign", headers=admin_hdrs)
                assert unassign_res.status_code == 200
                unassigned_msg = ws_reconnected.receive_json()
                assert unassigned_msg["type"] == "UNASSIGNED"
                assert unassigned_msg["assigned"] is False
                assert unassigned_msg["assignment_status"] == "UNASSIGNED"
                assert unassigned_msg["actuators"]["cooler"] is False
                assert unassigned_msg["actuators"]["cooler_motor"] is False
                assert unassigned_msg["actuators"]["fan"] is False
                assert unassigned_msg["actuators"]["heater"] is False
                assert unassigned_msg["actuators"]["light"] is False
    finally:
        _cleanup_test_entities(created_users, created_sheds, created_devices)


def test_iot_push_hub_deduplication_and_watcher_safety():
    """Verify IoTPushHub deduplicates identical rapid states while honoring distinct command IDs."""
    from app.services.iot_push_hub import IoTPushHub
    from app.services import db_service

    hub = IoTPushHub()
    dev_id = f"esp32_dedup_{uuid.uuid4().hex[:6]}"
    shed_id = f"shed_dedup_{uuid.uuid4().hex[:6]}"
    farmer_id = "usr_001"
    sent_messages: list[dict] = []

    class DummyWS:
        async def send_json(self, payload: dict) -> None:
            sent_messages.append(payload)

    db_service.register_device(
        device_id=dev_id,
        shed_id=shed_id,
        assigned_farmer_id=farmer_id,
        assigned_farmer_name="Ramesh Gowda",
        assignment_status="ASSIGNED",
    )
    try:
        hub.register_connection(device_id=dev_id, websocket=DummyWS(), loop=None)  # type: ignore[arg-type]
        scheduled: list[dict] = []
        hub._schedule_send = lambda conn, payload: scheduled.append(payload) or True  # type: ignore[method-assign]

        p1 = hub.build_set_state_payload(
            device_id=dev_id,
            farmer_id=farmer_id,
            shed_id=shed_id,
            state={"actuators": {"cooler": True}},
            cmd_id="cmd_1",
        )
        assert hub.push_to_device_sync(dev_id, p1, target_farmer_id=farmer_id, target_shed_id=shed_id) is True
        # Duplicate cmd_id is dropped
        assert hub.push_to_device_sync(dev_id, p1, target_farmer_id=farmer_id, target_shed_id=shed_id) is False

        # Watcher push with NO cmd_id and identical state within 2s is deduplicated
        p_watcher = hub.build_set_state_payload(
            device_id=dev_id,
            farmer_id=farmer_id,
            shed_id=shed_id,
            state={"actuators": {"cooler": True}},
            cmd_id=None,
        )
        assert hub.push_to_device_sync(dev_id, p_watcher, target_farmer_id=farmer_id, target_shed_id=shed_id) is False

        # Distinct cmd_id is honored
        p2 = hub.build_set_state_payload(
            device_id=dev_id,
            farmer_id=farmer_id,
            shed_id=shed_id,
            state={"actuators": {"cooler": True}},
            cmd_id="cmd_2",
        )
        assert hub.push_to_device_sync(dev_id, p2, target_farmer_id=farmer_id, target_shed_id=shed_id) is True

        # State diff even without cmd_id is honored
        p3 = hub.build_set_state_payload(
            device_id=dev_id,
            farmer_id=farmer_id,
            shed_id=shed_id,
            state={"actuators": {"heater": True}},
            cmd_id=None,
        )
        assert hub.push_to_device_sync(dev_id, p3, target_farmer_id=farmer_id, target_shed_id=shed_id) is True

        # Wrong farmer_id is strictly blocked
        assert hub.push_to_device_sync(dev_id, p3, target_farmer_id="other_farmer", target_shed_id=shed_id) is False

        assert len(scheduled) == 3
    finally:
        _cleanup_test_entities([], [], [dev_id])
