"""Issue #389: trails at first frame are surfaced, and skipped items are explained."""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import src.dashboard as dash
from tests.test_issue_261_trailing_and_clock import _frame


class _SchedState(unittest.TestCase):
    def setUp(self):
        with dash._sched_lock:
            self._saved = dict(dash._sched_state)

    def tearDown(self):
        with dash._sched_lock:
            dash._sched_state.clear()
            dash._sched_state.update(self._saved)


class ItemOutcomeTest(_SchedState):
    def _run(self, items, observe=None):
        with patch.object(dash, "_aavso_research_block_reason", return_value=None), \
             patch.object(dash, "_tonight_allows_observing", return_value=True), \
             patch.object(dash, "_research_window_expired", return_value=False), \
             patch.object(dash, "_sched_prepare_mount"), \
             patch.object(dash, "_wait_for_link"), \
             patch.object(dash, "_tel", None), \
             patch.object(dash, "_telemetry") as telemetry:
            if observe is None:
                dash._run_schedule_bg(items)
            else:
                with patch.object(dash, "_run_schedule_observation", observe):
                    dash._run_schedule_bg(items)
        return dash._sched_state["items"], telemetry

    def test_missed_start_window_is_explained(self):
        late = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        entries, telemetry = self._run(
            [{"target": "Z Cam", "expCount": 10, "latest_start_utc": late}])
        self.assertEqual(entries[0]["outcome"], "failed")
        self.assertIn("latest start window", entries[0]["reason"])
        self.assertIn("schedule_item_not_observed",
                      [c.args[0] for c in telemetry.event.call_args_list])

    def test_outcomes_survive_the_next_item_and_unrun_items_say_why(self):
        def observe(idx, item):
            with dash._sched_lock:
                if idx == 0:
                    dash._sched_state["current_item_outcome"] = "skipped"
                    dash._sched_state["current_failure_reason"] = "below horizon"
                else:
                    dash._sched_state["frames_completed"] = 1
                    dash._sched_state["cancelled"] = True

        entries, _ = self._run(
            [{"target": "A"}, {"target": "B", "expCount": 2}, {"target": "C"}],
            observe)
        self.assertEqual([e["outcome"] for e in entries],
                         ["skipped", "partial", "not_run"])
        self.assertEqual(entries[0]["reason"], "below horizon")
        self.assertIn("cancelled", entries[2]["reason"])

    def test_completed_item_is_observed(self):
        def observe(idx, item):
            with dash._sched_lock:
                dash._sched_state["frames_completed"] = 1

        entries, _ = self._run([{"target": "A"}], observe)
        self.assertEqual((entries[0]["outcome"], entries[0]["reason"]),
                         ("observed", ""))


class FirstFrameTrackingTest(_SchedState):
    def setUp(self):
        super().setUp()
        dash._trail_last_event_mono = None
        with dash._state_lock:
            self._tel_state = dict(dash._state["telescope"])
            dash._state["telescope"]["tracking"] = True
            dash._state["telescope"]["site_time"] = {"clock_offset_s": -0.534}
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        with dash._state_lock:
            dash._state["telescope"].clear()
            dash._state["telescope"].update(self._tel_state)
        self.tmp.cleanup()
        super().tearDown()

    def test_trailed_frame_reaches_schedule_status(self):
        frame = _frame(f"{self.tmp.name}/a.fits", 10.0, trailed=True)
        with patch.object(dash, "_telemetry"), patch.object(dash, "_tel", None):
            dash._check_item_tracking(frame, "Z Cam")
        warning = dash._sched_state["tracking_warning"]
        self.assertTrue(warning.startswith("Z Cam: Stars are trailed"))
        self.assertIn("clock is unlikely to be the cause", warning)
        self.assertNotIn("Shorter exposures", warning)

    def test_round_stars_raise_no_warning(self):
        frame = _frame(f"{self.tmp.name}/b.fits", 10.0, trailed=False)
        dash._sched_state["tracking_warning"] = None
        with patch.object(dash, "_telemetry"):
            dash._check_item_tracking(frame, "Z Cam")
        self.assertIsNone(dash._sched_state["tracking_warning"])


if __name__ == "__main__":
    unittest.main()
