"""Issue #384: every park or arm close says who did it and why."""

import time
from unittest.mock import MagicMock, patch

import pytest

import src.dashboard as dash
from alpaca.safety_manager import SafetyManager
from src import park_log


@pytest.fixture(autouse=True)
def clean_log():
    park_log.reset_for_tests()
    yield
    park_log.reset_for_tests()


@pytest.fixture
def node():
    tel = MagicMock()
    tel.park.return_value = "parked"
    tel.is_parked.return_value = True
    tel.arm_position.return_value = 1
    tel.last_park_detail = None
    with patch.object(dash, "_tel", tel), \
            patch.object(dash, "_safety_mgr", None), \
            patch.object(dash, "_cam", None), \
            patch.dict(dash._state["telescope"]):
        yield dash.app.test_client(), tel


def test_park_request_names_the_client_and_shows_in_status(node):
    client, _tel = node
    client.post("/api/telescope/park", json={"reason": "done for tonight"},
                headers={"X-Telescope-Client": "claude-desktop"})
    last = client.get("/api/status").get_json()["last_park"]
    assert (last["source"], last["actor"], last["reason"], last["result"]) == (
        "request", "claude-desktop", "done for tonight", "parked")


def test_arm_close_is_recorded(node):
    client, tel = node
    with patch.object(dash, "_seestar_arm", tel):
        client.post("/api/arm/close")
    last = park_log.latest()
    assert (last["action"], last["source"]) == ("arm_close", "request")


def test_failed_park_is_recorded(node):
    client, tel = node
    tel.park.side_effect = RuntimeError("no reply")
    client.post("/api/telescope/park")
    assert park_log.latest()["result"] == "failed: no reply"


def test_stand_down_reports_a_failed_park(node):
    client, tel = node
    tel.park.side_effect = RuntimeError("no reply")
    try:
        reply = client.post("/api/standdown", json={
            "reason": "rain", "disable_auto_run": False}).get_json()
    finally:
        dash._clear_stand_down_latch("test")
        dash._expose_cancel.clear()
    assert reply["park_result"] == "failed"
    assert park_log.latest()["source"] == "stand_down"
    assert park_log.latest()["reason"] == "rain"


def test_safety_park_record_outlives_the_cleared_latch():
    tel = MagicMock()
    tel.park.return_value = "parked"
    safety = SafetyManager(config={})
    safety.on_park = dash._record_safety_park
    safety.attach_telescope(tel)
    safety.emergency_park("telescope unreachable for 120s")
    safety.reset()
    last = park_log.latest()
    assert last["source"] == "safety"
    assert last["reason"].startswith("telescope unreachable")
    assert last["result"] == "parked"


def test_close_with_no_command_is_external():
    park_log.observe(False)
    park_log.observe(None)
    park_log.observe(True)
    park_log.observe(True)
    assert [e["source"] for e in park_log.history()] == ["external"]


def test_own_park_is_not_called_external():
    park_log.observe(False)
    with park_log.commanded("request", "x"):
        park_log.observe(True)
    park_log.observe(False)
    park_log.observe(True)  # late arm movement, inside the grace period
    assert [e["source"] for e in park_log.history()] == ["request"]


def test_already_closed_at_connect_is_not_blamed_on_anyone():
    park_log.observe(True)
    park_log.observe(False)
    park_log.forget_mount()
    park_log.observe(True)
    assert park_log.history() == []


def test_history_survives_a_restart(tmp_path):
    path = str(tmp_path / "park_history.json")
    park_log.load(path)
    with park_log.commanded("safety", "SIGTERM"):
        pass
    park_log.reset_for_tests()
    park_log.load(path)
    assert park_log.latest()["reason"] == "SIGTERM"


def test_off_target_stack_names_the_park(node):
    _client, tel = node
    tel.is_slewing.return_value = True
    with park_log.commanded("stand_down", "rain"):
        pass
    with patch.object(dash, "_commanded_slew_snapshot", return_value=None):
        why = dash._stack_left_target(None, 1.0, 2.0)
    assert "stand_down: rain" in why
