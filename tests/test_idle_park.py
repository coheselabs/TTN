"""Issue #388: the node puts the telescope away when the driving chat stops.

The first group tests src/idle_park.py with a fake clock. The second drives the
NodeAgent's Flask app and its put-away tick against a fake mount.
"""

from unittest.mock import MagicMock

import pytest

from src import idle_park as ip
from src.control_lock import CLIENT_HEADER, ControlLock


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _idle(idle_s=1200):
    clock = Clock()
    return ip.IdlePark(idle_s=idle_s, monotonic=clock), clock


def test_silent_driver_is_due_after_the_idle_time():
    idle, clock = _idle()
    idle.note("POST", "/api/slew", "claude")
    clock.t += 1199
    assert idle.due(None, None) is None
    clock.t += 1
    ticket = idle.due(None, None)
    assert ticket["client"] == "claude" and ticket["idle_s"] == 1200


def test_running_work_is_never_due_and_restarts_the_idle_time():
    idle, clock = _idle()
    idle.note("POST", "/api/schedule/run", "claude")
    for _ in range(100):
        clock.t += 300
        assert idle.due(None, "a schedule") is None
    clock.t += 1199
    assert idle.due(None, None) is None
    clock.t += 1
    assert idle.due(None, None)


def test_a_held_control_lock_is_respected():
    idle, clock = _idle()
    idle.note("POST", "/api/slew", "claude")
    clock.t += 9999
    assert idle.due("claude", None) is None


def test_status_polls_from_the_driver_keep_it_alive():
    idle, clock = _idle()
    idle.note("POST", "/api/slew", "claude")
    clock.t += 1000
    idle.note("GET", "/api/status", "claude")
    clock.t += 1000
    assert idle.due(None, None) is None
    # Somebody else reading does not.
    idle.note("GET", "/api/status", "grok")
    idle.note("GET", "/api/status", "")
    clock.t += 200
    assert idle.due(None, None)


def test_only_driving_commands_arm_it():
    idle, clock = _idle()
    for method, path in (("GET", "/api/status"), ("POST", "/api/connect"),
                         ("POST", "/api/config"), ("POST", "/api/telescope/park"),
                         ("DELETE", "/api/stack/start")):
        idle.note(method, path, "claude")
    idle.note("POST", "/api/slew", "")
    clock.t += 9999
    assert idle.due(None, None) is None


def test_a_person_driving_or_breaking_the_lock_cancels_it():
    for cancel in (lambda i: i.note("POST", "/api/telescope/nudge", ""),
                   lambda i: i.taken_over("")):
        idle, clock = _idle()
        idle.note("POST", "/api/slew", "claude")
        cancel(idle)
        clock.t += 9999
        assert idle.due(None, None) is None


def test_a_new_command_voids_the_ticket():
    idle, clock = _idle()
    idle.note("POST", "/api/slew", "claude")
    clock.t += 1200
    ticket = idle.due(None, None)
    idle.note("POST", "/api/slew", "claude")
    assert not idle.still_due(ticket)


def test_failed_park_is_retried_a_few_times():
    idle, clock = _idle()
    idle.note("POST", "/api/slew", "claude")
    clock.t += 1200
    results = []
    for _ in range(ip.MAX_ATTEMPTS):
        ticket = idle.due(None, None)
        assert ticket
        results.append(idle.failed(ticket))
        assert idle.due(None, None) is None
        clock.t += ip.RETRY_S
    assert results == [True, True, False]
    assert idle.due(None, None) is None


@pytest.mark.parametrize("value,expected", [
    (None, 1200), ({}, 1200), ({"idle_park_s": 0}, 0),
    ({"idle_park_s": 5}, ip.MIN_IDLE_S), ({"idle_park_s": "x"}, 1200),
    ({"idle_park_s": 3600}, 3600),
])
def test_config(value, expected):
    idle, _ = _idle()
    idle.configure(value)
    assert idle.idle_s == expected
    assert (idle.notice() is None) == (expected == 0)


# ── Through the NodeAgent ────────────────────────────────────────────────────

@pytest.fixture
def node(monkeypatch):
    pytest.importorskip("flask")
    pytest.importorskip("astropy")
    import src.dashboard as dash
    clock = Clock()
    idle = ip.IdlePark(monotonic=clock)
    lock = ControlLock(ttl_s=600, monotonic=clock)
    tel = MagicMock()
    tel.is_slewing.return_value = False
    tel.is_parked.return_value = False
    tel.is_tracking.return_value = True
    tel.park.return_value = "parked"
    monkeypatch.setattr(dash, "_idle_park", idle)
    monkeypatch.setattr(dash, "_control_lock", lock)
    monkeypatch.setattr(dash, "_tel", tel)
    monkeypatch.setattr(dash, "_cover", None)
    monkeypatch.setattr(dash, "_imaging_window", None)
    monkeypatch.setitem(dash._sched_state, "running", False)
    client = dash.app.test_client()

    def drive(name="claude"):
        # The handler is stubbed: only the request hooks are under test.
        monkeypatch.setitem(dash.app.view_functions, "api_slew", lambda: ("", 204))
        client.post("/api/slew", json={}, headers={CLIENT_HEADER: name})

    return dash, client, clock, tel, drive


def test_node_parks_after_the_chat_goes_silent(node, caplog):
    dash, client, clock, tel, drive = node
    drive()
    clock.t += 700          # lock has run out, idle time has not
    dash._idle_park_tick()
    tel.park.assert_not_called()
    clock.t += 500
    with caplog.at_level("WARNING"):
        dash._idle_park_tick()
    tel.park.assert_called_once()
    assert "Idle put-away" in caplog.text and "'claude'" in caplog.text
    last = client.get("/api/status").get_json()["idle_park"]["last_park"]
    assert last["silent_client"] == "claude" and last["result"] == "parked"
    clock.t += 9999
    dash._idle_park_tick()
    tel.park.assert_called_once()


@pytest.mark.parametrize("work", ["schedule", "pending_imaging", "stack"])
def test_node_leaves_a_running_or_waiting_run_alone(node, monkeypatch, work):
    dash, _, clock, tel, drive = node
    drive()
    if work == "schedule":
        monkeypatch.setitem(dash._sched_state, "running", True)
    elif work == "pending_imaging":
        monkeypatch.setattr(dash, "_imaging_window", {"active": False})
    else:
        monkeypatch.setitem(dash._stack_state, "running", True)
    clock.t += 9999
    dash._idle_park_tick()
    tel.park.assert_not_called()


def test_node_does_not_repark_a_parked_mount(node):
    dash, _, clock, tel, drive = node
    tel.is_parked.return_value = True
    tel.is_tracking.return_value = False
    drive()
    clock.t += 1200
    dash._idle_park_tick()
    tel.park.assert_not_called()
    assert dash._idle_park.status()["watching"] is None


def test_node_forced_release_cancels_the_put_away(node):
    dash, client, clock, tel, drive = node
    drive()
    client.post("/api/control/release", json={"force": True})
    clock.t += 9999
    dash._idle_park_tick()
    tel.park.assert_not_called()


def test_node_plain_release_without_parking_is_still_put_away(node):
    dash, client, clock, tel, drive = node
    drive()
    client.post("/api/control/release", json={}, headers={CLIENT_HEADER: "claude"})
    clock.t += 1200
    dash._idle_park_tick()
    tel.park.assert_called_once()


def test_node_tells_a_chat_what_happens_if_it_stops(node):
    dash = node[0]
    with dash.app.test_request_context(headers={CLIENT_HEADER: "claude"}):
        assert "20 minutes" in dash._if_chat_stops()["if_chat_stops"]
    with dash.app.test_request_context():
        assert dash._if_chat_stops() == {}
