#!/usr/bin/env python3
"""A large pointing miss ends with a reason and a next step (#382).

On 2026-12-24 RX And landed about 12 degrees off twice and the person was told
only that the telescope could not point accurately enough.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from alpaca.platesolve import CenterResult, center_on_target
from src import dashboard

TARGET = (16.15, 41.68)  # RX And, degrees


def _run(misses_arcmin, **kw):
    """Center with solves that miss the target by the given Dec offsets."""
    misses = iter(misses_arcmin)

    def solve(*_a):
        miss = next(misses)
        return None if miss is None else (TARGET[0], TARGET[1] - miss / 60.0)

    kw.setdefault("max_iterations", len(misses_arcmin))
    return center_on_target(lambda *a: None, lambda: object(), solve,
                            *TARGET, settle_s=0, **kw)


def test_persistent_large_miss_says_what_to_do():
    result = _run([720.0, 718.0, 721.0])
    assert not result.success
    assert "12.0°" in result.message
    assert "not in the frame" in result.message
    assert "level" in result.message
    assert "node_mount_sync(ra_hours=1.07667, dec_deg=29.66333, confirm=true)" \
        in result.message


def test_very_large_miss_names_the_sync_override():
    result = _run([1200.0, 1199.0])
    assert "allow_large_offset=true" in result.message


def test_no_sync_advice_after_a_sync_was_already_tried():
    result = _run([720.0, 720.0], sync_fn=lambda *a: None)
    assert "not in the frame" in result.message
    assert "node_mount_sync(" not in result.message


def test_no_sync_advice_when_the_mount_moved_after_the_last_solve():
    result = _run([720.0, None])
    assert "not in the frame" in result.message
    assert "node_mount_sync(" not in result.message


def test_small_miss_asks_to_run_again():
    result = _run([10.0, 9.0])
    assert "9.0′" in result.message
    assert "Run centering again" in result.message
    assert "not in the frame" not in result.message


def test_divergence_stop_also_gives_the_next_step():
    result = _run([766.5, 1042.4], max_iterations=4)
    assert "not in the frame" in result.message


@pytest.mark.parametrize("miss_arcmin,stacks", [(720.0, False), (10.0, True)])
def test_imaging_does_not_stack_a_field_without_the_target(miss_arcmin, stacks):
    target = {"id": "M42", "type": "Nebula", "ra": 5.588, "dec": -5.39}

    def centering(ra_deg, dec_deg, *_a):
        result = CenterResult(False, ra_deg, dec_deg, ra_deg, dec_deg,
                              miss_arcmin, [], "why and what next")
        with dashboard._center_lock:
            dashboard._center_state.update({
                "run_id": int(dashboard._center_state.get("run_id") or 0) + 1,
                "target_ra_deg": ra_deg, "target_dec_deg": dec_deg,
                "result": result.as_dict()})

    tel, thread = MagicMock(), MagicMock()
    saved_center = dict(dashboard._center_state)
    saved_imaging = dict(dashboard._imaging_state)
    with dashboard._sched_lock:
        dashboard._sched_state["cancelled"] = True  # leave the hold loop at once
    try:
        with patch.object(dashboard, "_tel", tel), \
                patch.object(dashboard, "_slew_rejection", return_value=None), \
                patch.object(dashboard, "_run_centering_bg", centering), \
                patch.object(dashboard, "_safety_mgr", None), \
                patch("threading.Thread", thread):
            dashboard._run_imaging_block(target)
        stacked = any(c.kwargs.get("name") == "imaging-stack"
                      for c in thread.call_args_list)
        assert stacked is stacks
        if not stacks:
            tel.park.assert_called()
            assert dashboard._imaging_state["error"] == "why and what next"
    finally:
        with dashboard._sched_lock:
            dashboard._sched_state["cancelled"] = False
        dashboard._center_state.clear()
        dashboard._center_state.update(saved_center)
        dashboard._imaging_state.clear()
        dashboard._imaging_state.update(saved_imaging)
