"""Boards with firmware 1.1+ apply the thresholds themselves ("edge control"). These tests cover the
backend's side: sending all four thresholds, and showing what the board reports instead of its own guess."""
import uuid

import pytest
from starlette.testclient import TestClient

from app.core.config import settings
from app.core.security import create_access_token
from app.main import app
from app.models.schemas import TelemetryPayload
from app.services import db_service
from app.services import telemetry_service as telemetry_module
from app.services.firestore_service import firestore_service
from app.services.telemetry_service import telemetry_service
from tests.test_esp32_control import _cleanup_test_entities

ADMIN = {"Authorization": f"Bearer {create_access_token(data={'sub': 'admin', 'role': 'superadmin'})}"}

OFF = {"cooler": False, "fan": False, "heater": False, "light": False, "light_brightness": 0}


def _frame(**overrides) -> dict:
    frame = {
        "type": "TELEMETRY",
        "edge_control": True,
        "temperature": 29.0,
        "humidity": 70.0,
        "air_quality": 91.0,
        "light_lux": 18.0,
        "actuators": {**OFF, "cooler": True, "cooler_motor": True, "fan": True},
        "metrics": {"temp_hum_ok": True, "air_ok": True, "light_ok": True, "dew_point_c": 23.0},
    }
    frame.update(overrides)
    return {k: v for k, v in frame.items() if v is not None}


@pytest.fixture
def shed():
    shed_id = f"shed_edge_{uuid.uuid4().hex[:6]}"
    yield shed_id
    telemetry_service.sheds.pop(shed_id, None)


@pytest.fixture
def saved(monkeypatch):
    rows = []
    monkeypatch.setattr(firestore_service, "record_telemetry", lambda sid, r: rows.append(r))
    return rows


def _report(shed_id: str, **overrides) -> None:
    telemetry_service.record_device_report(shed_id, "esp32_x", _frame(**overrides))


def test_overview_shows_what_the_board_switched(shed, saved):
    _report(shed, temperature=26.0)  # the cloud rules alone would leave the cooler off
    overview = telemetry_service.get_shed_overview(shed)
    assert overview.edge_control is True
    assert overview.actuators.cooler and overview.actuators.motor and overview.actuators.fan
    assert overview.overall_status == "TOO_WARM"
    assert overview.metrics["dew_point_c"] == 23.0


def test_zero_readings_are_kept(shed, saved):
    _report(shed, air_quality=0.0, light_lux=0.0)
    overview = telemetry_service.get_shed_overview(shed)
    assert overview.indoor_air_quality == 0.0
    assert overview.indoor_light_lux == 0.0


def test_missing_sensor_is_not_replaced_by_a_made_up_value(shed, saved):
    _report(shed, air_quality=None, actuators=OFF, temperature=25.8,
            metrics={"temp_hum_ok": True, "air_ok": False, "light_ok": True})
    overview = telemetry_service.get_shed_overview(shed)
    assert overview.indoor_air_quality == 0.0
    assert overview.metrics["air_ok"] is False
    assert overview.overall_status != "AIR_LOW"


def test_lost_temperature_sensor_is_reported_while_the_rest_stays_live(shed, saved):
    _report(shed)
    _report(shed, temperature=None, humidity=None, light_lux=44.0, actuators=OFF,
            metrics={"temp_hum_ok": False, "air_ok": True, "light_ok": True})
    overview = telemetry_service.get_shed_overview(shed)
    assert overview.status_headline == "Temperature Sensor Not Responding"
    assert overview.indoor_light_lux == 44.0
    assert overview.actuators.cooler is False


def test_history_is_thinned_but_relay_changes_are_always_saved(shed, saved):
    _report(shed)
    _report(shed, temperature=29.1)
    _report(shed, temperature=29.2)
    assert len(saved) == 1
    _report(shed, actuators=OFF)
    assert len(saved) == 2


def test_phone_copy_cannot_overwrite_a_live_board(shed, saved):
    _report(shed)
    telemetry_service.record_reading(TelemetryPayload(shed_id=shed, temperature=35.0, humidity=40.0))
    assert telemetry_service.get_shed_overview(shed).indoor_temp == 29.0


def test_board_gone_silent_falls_back_to_cloud_rules(shed, saved, monkeypatch):
    _report(shed)
    monkeypatch.setattr(telemetry_module, "LIVE_REPORT_SECONDS", -1.0)
    overview = telemetry_service.get_shed_overview(shed)
    assert overview.edge_control is False
    assert overview.metrics == {}


def test_simple_mode_follows_stage_and_advanced_mode_follows_farmer(shed):
    telemetry_service.set_growth_stage(shed, 5)
    state = telemetry_service.get_device_actuator_state(shed)
    assert state["temp_target"] == pytest.approx(23.8, abs=0.06)
    assert state["light_lux_target"] == 10.0

    telemetry_service.update_setpoints(
        shed, is_auto=True, is_advanced_mode=True, temp_target=28.5, hum_target=66.0,
        air_quality_target=72.0, light_lux_target=40.0,
    )
    state = telemetry_service.get_device_actuator_state(shed)
    assert (state["temp_target"], state["humidity_target"]) == (28.5, 66.0)
    assert (state["air_quality_target"], state["light_lux_target"]) == (72.0, 40.0)


def test_thresholds_written_by_the_app_to_firestore_are_adopted(shed):
    telemetry_service.apply_cloud_shed_snapshot(shed, {
        "is_auto_mode": True, "is_advanced_mode": True, "temp_target": 24.0, "humidity_target": 68.0,
        "air_quality_target": 75.0, "light_lux_target": 35.0, "actuators": OFF,
    })
    state = telemetry_service.get_device_actuator_state(shed)
    assert state["is_advanced_mode"] is True
    assert state["temp_target"] == 24.0
    assert state["light_lux_target"] == 35.0


def test_board_receives_all_thresholds_over_websocket():
    suffix = uuid.uuid4().hex[:6]
    dev_id = f"esp32_edge_{suffix}"
    users, sheds = [], []
    try:
        with TestClient(app) as client:
            reg = client.post("/api/v1/auth/register", json={
                "username": f"farmer_edge_{suffix}", "password": f"Aa1@{uuid.uuid4().hex}", "full_name": "Edge Farmer",
                "phone": f"+9193{int(suffix, 16) % 100000000:08d}", "farm_name": "Edge Farm", "region": "Kolar",
            })
            assert reg.status_code == 200, reg.text
            farmer = reg.json()["user"]
            shed_id = farmer["shed_id"]
            users.append(farmer["id"])
            sheds.append(shed_id)
            headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}

            with client.websocket_connect(f"/api/v1/iot/ws?device_key={settings.DEVICE_API_KEY}") as ws:
                ws.send_json({"type": "ONLINE", "device_id": dev_id, "edge_control": True})
                assert ws.receive_json()["type"] == "REGISTERED"
                assert client.post(
                    f"/api/v1/admin/devices/{dev_id}/assign",
                    json={"farmer_id": farmer["id"], "shed_id": shed_id}, headers=ADMIN,
                ).status_code == 200
                assigned = ws.receive_json()
                assert assigned["type"] == "ASSIGNED"
                assert {"air_quality_target", "light_lux_target"} <= assigned.keys()

                res = client.post(f"/api/v1/control/{shed_id}/setpoints", headers=headers, json={
                    "is_auto_mode": True, "is_advanced_mode": True, "temp_target": 27.5, "humidity_target": 68,
                    "air_quality_target": 70, "light_lux_target": 45,
                })
                assert res.status_code == 200, res.text
                pushed = ws.receive_json()
                assert pushed["type"] == "SET_STATE"
                assert pushed["is_auto_mode"] is True
                assert pushed["temp_target"] == 27.5
                assert pushed["air_quality_target"] == 70
                assert pushed["light_lux_target"] == 45

                # The board switches, reports it, and gets no command back for its own decision.
                ws.send_json(_frame(device_id=dev_id))
                ws.send_json({"type": "PING"})
                assert ws.receive_json()["type"] == "PONG"
                overview = client.get(f"/api/v1/sheds/{shed_id}/overview", headers=headers).json()
                assert overview["actuators"]["cooler"] is True
                assert overview["metrics"]["temp_hum_ok"] is True

                # Admin switches to manual: the board is told, thresholds survive.
                assert client.post(
                    f"/api/v1/admin/sheds/{shed_id}/auto-mode", json={"is_auto_mode": False}, headers=ADMIN,
                ).status_code == 200
                manual = ws.receive_json()
                assert manual["is_auto_mode"] is False
                assert manual["temp_target"] == 27.5

                # A direct actuator command implies manual control.
                assert client.post("/api/v1/control/commands", headers=headers, json={
                    "device_id": dev_id, "command_type": "SET_ACTUATOR",
                    "command_payload": {"actuator": "fan", "state": True},
                }).status_code == 200
                assert ws.receive_json()["is_auto_mode"] is False
    finally:
        _cleanup_test_entities(users, sheds, [dev_id])
        db_service.invalidate_device_cache()
