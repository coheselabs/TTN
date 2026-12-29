"""Issue #388: Auto-park and stop tracking when a controlling session goes idle."""

from unittest.mock import MagicMock
import pytest

from src import dashboard as dash
from src.control_lock import ControlLock


class _FakeClock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


@pytest.fixture
def idle_env(monkeypatch):
    clock = _FakeClock()
    lock = ControlLock(ttl_s=60.0, monotonic=clock, wall=clock)
    monkeypatch.setattr(dash, "_control_lock", lock)
    tel = MagicMock()
    tel.is_parked.return_value = False
    tel.is_tracking.return_value = True
    tel.park.return_value = "parked"
    monkeypatch.setattr(dash, "_tel", tel)
    monkeypatch.setattr(dash, "_safety_mgr", None)
    # Ensure no background work flags are set
    monkeypatch.setitem(dash._sched_state, "running", False)
    monkeypatch.setitem(dash._imaging_state, "running", False)
    monkeypatch.setitem(dash._stack_state, "running", False)
    monkeypatch.setitem(dash._center_state, "running", False)
    monkeypatch.setitem(dash._focus_state, "running", False)
    monkeypatch.setitem(dash._state["camera"], "exposing", False)
    return clock, lock, tel


def test_idle_session_expiry_parks_and_stops_tracking(idle_env):
    clock, lock, tel = idle_env
    ok, _ = lock.acquire("claude-desktop", ttl_s=60.0)
    assert ok is True
    assert dash._idle_safety_tick() is None
    tel.park.assert_not_called()

    clock.advance(61.0)
    tel.is_parked.side_effect = [False, True]
    outcome = dash._idle_safety_tick()
    assert outcome["action"] == "auto_parked"
    assert outcome["client"] == "claude-desktop"
    tel.set_tracking.assert_called_once_with(False)
    tel.park.assert_called_once()
    # Second tick does not re-park
    assert dash._idle_safety_tick() is None


def test_idle_expiry_does_not_interrupt_unattended_schedule(idle_env, monkeypatch):
    clock, lock, tel = idle_env
    lock.acquire("claude-desktop", ttl_s=60.0)
    monkeypatch.setitem(dash._sched_state, "running", True)
    clock.advance(61.0)
    outcome = dash._idle_safety_tick()
    assert outcome["action"] == "deferred_active_run"
    tel.park.assert_not_called()
    tel.set_tracking.assert_not_called()


def test_idle_expiry_does_not_interrupt_live_stack_or_imaging(idle_env, monkeypatch):
    clock, lock, tel = idle_env
    lock.acquire("claude-desktop", ttl_s=60.0)
    monkeypatch.setitem(dash._stack_state, "running", True)
    clock.advance(61.0)
    assert dash._idle_safety_tick()["action"] == "deferred_active_run"
    tel.park.assert_not_called()


def test_explicit_release_does_not_trigger_idle_auto_park(idle_env):
    clock, lock, tel = idle_env
    lock.acquire("claude-desktop", ttl_s=60.0)
    lock.release("claude-desktop")
    clock.advance(120.0)
    assert dash._idle_safety_tick() is None
    tel.park.assert_not_called()


def test_already_parked_scope_is_noop(idle_env):
    clock, lock, tel = idle_env
    tel.is_parked.return_value = True
    tel.is_tracking.return_value = False
    lock.acquire("claude-desktop", ttl_s=60.0)
    clock.advance(61.0)
    assert dash._idle_safety_tick()["action"] == "already_safe"
    tel.park.assert_not_called()
