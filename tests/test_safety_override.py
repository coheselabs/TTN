"""24h safety override: explicit opt-in, lifts refusals, ends cleanly."""

import json
import time

import pytest

import src.dashboard as dash
from alpaca.safety_manager import SafetyManager
from src.safety_override import CONFIRMATION_PHRASE, DURATION_S, SafetyOverride


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def override(tmp_path, clock, monkeypatch):
    ov = SafetyOverride(str(tmp_path / "o.json"), clock=clock)
    mgr = SafetyManager(config={"safety": {"horizon_mask": [[30, 0], [30, 180]]}})
    mgr.override_active = ov.active
    monkeypatch.setattr(dash, "_safety_override", ov)
    monkeypatch.setattr(dash, "_safety_mgr", mgr)
    dash._clear_stand_down_latch("test")
    yield ov
    dash._clear_stand_down_latch("test")


def test_needs_exact_phrase(override):
    client = dash.app.test_client()
    for body in ({}, {"confirmation": True}, {"confirmation": "yes"}, []):
        res = client.post("/api/safety/override", json=body)
        assert res.status_code == 400
        assert "FIRE" in res.get_json()["warning"]
    assert not override.active()


def test_lifts_refusals_then_expires(override, clock):
    mgr = dash._safety_mgr
    mgr.emergency_park("dawn — sun 10°")
    assert not mgr.is_safe()
    assert dash._slew_rejection(1.0, 1.0)

    res = dash.app.test_client().post(
        "/api/safety/override", json={"confirmation": CONFIRMATION_PHRASE})
    assert res.status_code == 200 and res.get_json()["active"]
    assert mgr.is_safe() and mgr.is_target_safe(15) and mgr.is_pointing_safe(1, 0)
    assert mgr.status()["safety_override"] is True
    assert dash._slew_rejection(1.0, 1.0) is None

    clock.now += DURATION_S + 1
    mgr.sync_override()
    assert not override.active()
    assert not mgr.is_pointing_safe(1, 0)
    # The watchdog must be able to park again after the override ends.
    mgr.emergency_park("dawn — sun 10°")
    assert not mgr.is_safe()


def test_park_latched_during_override_is_cleared_at_expiry(override, clock):
    mgr = dash._safety_mgr
    override.enable(CONFIRMATION_PHRASE)
    mgr.sync_override()
    mgr.emergency_park("SIGINT (Ctrl+C)")
    clock.now += DURATION_S + 1
    mgr.sync_override()
    assert not mgr._park_latched


def test_enable_clears_stand_down_and_new_stand_down_ends_it(override):
    client = dash.app.test_client()
    dash._set_stand_down_latch("earlier")
    client.post("/api/safety/override", json={"confirmation": CONFIRMATION_PHRASE})
    assert not dash._stand_down_latched()
    dash._set_stand_down_latch("stop now")
    assert not override.active()
    assert dash._stand_down_latched()


def test_off_by_delete(override):
    client = dash.app.test_client()
    override.enable(CONFIRMATION_PHRASE)
    assert client.delete("/api/safety/override").get_json()["active"] is False


def test_survives_restart_without_extending(tmp_path, clock):
    path = str(tmp_path / "o.json")
    SafetyOverride(path, clock).enable(CONFIRMATION_PHRASE)
    clock.now += 3600
    assert SafetyOverride(path, clock).status()["remaining_s"] == DURATION_S - 3600


def test_tampered_or_broken_file_is_off(tmp_path):
    path = tmp_path / "o.json"
    path.write_text(json.dumps({"until": time.time() + 10 * DURATION_S}))
    assert not SafetyOverride(str(path)).active()
    path.write_text("nonsense")
    assert not SafetyOverride(str(path)).active()
