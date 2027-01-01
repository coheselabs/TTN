"""Issue #367: a motion command does not queue behind a busy device lock."""

import threading
from unittest.mock import MagicMock, patch

import pytest

import src.dashboard as dash


@pytest.fixture
def node():
    """A node whose device lock another thread holds until the test ends."""
    tel = MagicMock()
    tel.is_slewing.return_value = False
    tel.ra.return_value = 5.0
    tel.dec.return_value = 10.0
    lock = threading.RLock()
    held, release = threading.Event(), threading.Event()

    def hold():
        with lock:
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold, daemon=True)
    with patch.object(dash, "_device_lock", lock), \
            patch.object(dash, "_DEVICE_LOCK_WAIT_S", 0.05), \
            patch.object(dash, "_DEVICE_LOCK_SLEW_WAIT_S", 0.05), \
            patch.object(dash, "_DEVICE_LOCK_READ_WAIT_S", 0.05), \
            patch.object(dash, "_tel", tel), \
            patch.object(dash, "_cover", None), \
            patch.object(dash, "_seestar_arm", tel), \
            patch.object(dash, "_safety_mgr", None), \
            patch.object(dash, "_science_capture_active", return_value=False), \
            patch.object(dash, "_stand_down_latched", return_value=False), \
            patch.object(dash, "_slew_rejection", return_value=None), \
            patch.dict(dash._state["telescope"]):
        holder.start()
        assert held.wait(5)
        try:
            yield dash.app.test_client(), tel, release
        finally:
            release.set()
            holder.join(5)


@pytest.mark.parametrize("path, body", [
    ("/api/slew", {"ra": 5.0, "dec": 10.0}),
    ("/api/slew", {"mode": "altaz", "alt": 45.0, "az": 180.0}),
    ("/api/telescope/nudge", {"direction": "n"}),
    ("/api/telescope/moveaxis", {"ra_rate": 1.0}),
    ("/api/telescope/tracking", {"enabled": True}),
    ("/api/telescope/sync", {"ra": 5.0, "dec": 10.0, "confirm": True}),
    ("/api/telescope/unpark", {}),
    ("/api/arm/open", {}),
])
def test_busy_lock_refuses_the_command_and_never_sends_it(node, path, body):
    client, tel, release = node
    before = dict(dash._state["telescope"])
    resp = client.post(path, json=body)
    assert resp.status_code == 409
    assert resp.get_json()["busy"] is True
    assert "will not run later" in resp.get_json()["error"]
    release.set()
    for name in ("begin_slew", "begin_slew_altaz", "move_axis", "set_tracking",
                 "sync_to_coordinates", "unpark"):
        getattr(tel, name).assert_not_called()
    # The operation holding the lock keeps its own status.
    assert dash._state["telescope"] == before


def test_site_time_read_reports_busy(node):
    client, tel, _release = node
    resp = client.get("/api/telescope/site-time")
    assert resp.status_code == 409
    tel.read_site_and_time.assert_not_called()


def test_arm_close_says_it_is_queued_not_moving(node):
    client, tel, release = node
    tel.park.return_value = "parked"
    tel.arm_position.return_value = 1
    with patch.object(dash, "_ARM_REPLY_WAIT_S", 0.05):
        body = client.post("/api/arm/close").get_json()
    assert body["started"] is False and body["queued"] is True
    tel.park.assert_not_called()
    release.set()
    for thread in threading.enumerate():
        if thread.name == "seestar-arm":
            thread.join(5)
    tel.park.assert_called_once_with()
