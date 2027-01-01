"""Issue #347: the sky moving under a mount that claims to track.

Starfront 2026-12-18: blind-solved frames drifted about 0.2 deg/min away from
the target while the Seestar reported tracking: true and a fixed RA/Dec.
"""
from __future__ import annotations

import os
import tempfile
import time
import unittest

import pytest
import unittest.mock
from datetime import datetime, timezone
from unittest.mock import patch

import numpy as np
from astropy.io import fits

import src.dashboard as dash
from src.photometry import _rejection


class SkyDriftTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = time.time()
        self.count = 0
        dash._drift_reference = None
        dash._drift_last_event_mono = None
        saved = dict(dash._state["telescope"])
        self.addCleanup(lambda: dash._state["telescope"].update(saved))
        dash._state["telescope"].update(
            tracking=True, slewing=False, ra=21.713, dec=43.586, sky_drift=None)
        patcher = patch.object(dash._telemetry, "event")
        self.event = patcher.start()
        self.addCleanup(patcher.stop)

    def _check(self, minute, solved_ra, solved_dec=43.586, queue_lag_s=2.0,
               **detail):
        """Queue a frame exposed *minute* minutes in, then check its solve."""
        self.count += 1
        path = os.path.join(self.tmp.name, f"f{self.count}.fits")
        observed = self.now - 3600 + minute * 60
        hdu = fits.PrimaryHDU(np.zeros((4, 4), dtype=np.uint16))
        hdu.header["DATE-OBS"] = datetime.fromtimestamp(
            observed, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        hdu.writeto(path)
        with patch.object(dash.time, "time", return_value=observed + queue_lag_s):
            dash._record_frame_tracking(path)
        # Built as the pipeline builds it: the solve is nested under "detail".
        return dash._check_sky_drift(path, _rejection(
            "field", "pointing_model_off", "Off.", path,
            solved_ra_hours=solved_ra, solved_dec_deg=solved_dec, **detail))

    def test_drift_with_fixed_readout_is_reported(self):
        self.assertIsNone(self._check(0, 18.70))
        drift = self._check(10, 18.70 + 10 * 0.25 / 15)
        self.assertAlmostEqual(drift["rate_deg_per_min"], 0.18, delta=0.01)
        self.assertEqual(dash._state["telescope"]["sky_drift"], drift)
        self.assertIn("not tracking the sky", drift["message"])
        self.assertEqual(self.event.call_args.args[0], "sky_drift_while_tracking")

    def test_report_carries_what_the_mount_said_at_each_frame(self):
        tel = unittest.mock.Mock()
        tel.pointing_readout.side_effect = [{"azimuth": 90.0}, {"azimuth": 92.5}]
        with patch.object(dash, "_tel", tel):
            self._check(0, 18.70)
            self._check(10, 18.70 + 10 * 0.25 / 15)
        detail = self.event.call_args.kwargs["detail"]
        self.assertEqual(detail["mount_from"]["azimuth"], 90.0)
        self.assertEqual(detail["mount_to"]["azimuth"], 92.5)

    def test_steady_solve_is_not_drift(self):
        """A large but constant pointing error stays quiet."""
        self._check(0, 18.70)
        self.assertIsNone(self._check(10, 18.701))
        self.event.assert_not_called()

    def test_close_frames_keep_the_longer_baseline(self):
        self._check(0, 18.70)
        self.assertIsNone(self._check(0.5, 18.70 + 0.5 * 0.25 / 15))
        self.assertEqual(self._check(4, 18.70 + 4 * 0.25 / 15)["over_s"], 240)

    def test_frames_a_minute_apart_still_add_up(self):
        """0.18 deg/min moves under 0.5 deg between neighbouring frames."""
        reports = [self._check(m, 18.70 + m * 0.25 / 15) for m in range(6)]
        self.assertEqual(reports[:3], [None, None, None])
        self.assertEqual(reports[3]["over_s"], 180)

    def test_a_long_steady_stretch_moves_the_baseline_on(self):
        for minute in range(0, 13, 2):
            self.assertIsNone(self._check(minute, 18.70))
        self.assertGreater(dash._drift_reference["at"], self.now - 3600)

    def test_lost_north_is_named_instead_of_tracking(self):
        self._check(0, 18.70, azimuth_error_deg=134.2)
        drift = self._check(10, 18.70 + 10 * 0.25 / 15,
                            azimuth_error_deg=134.2)
        self.assertIn("compass direction is 134° off", drift["message"])
        self.assertNotIn("not tracking", drift["message"])
        self.assertEqual(
            self.event.call_args.kwargs["detail"]["azimuth_error_deg"], 134.2)

    def test_slew_between_frames_is_not_compared(self):
        self._check(0, 18.70)
        dash._mark_slew_started()
        dash._state["telescope"]["slewing"] = False
        self.assertIsNone(self._check(10, 19.0))

    def test_moved_readout_is_not_compared(self):
        self._check(0, 18.70)
        dash._state["telescope"]["ra"] = 21.9
        self.assertIsNone(self._check(10, 19.0))

    def test_no_claim_of_tracking_no_report(self):
        dash._state["telescope"]["tracking"] = False
        self._check(0, 18.70)
        self.assertIsNone(self._check(10, 19.0))

    def test_backlogged_frame_is_ignored(self):
        self._check(0, 18.70)
        self.assertIsNone(self._check(10, 19.0, queue_lag_s=900))

    def test_jump_faster_than_the_sky_is_not_drift(self):
        self._check(0, 18.70)
        self.assertIsNone(self._check(2, 20.0))

    def test_rejection_from_the_pipeline_carries_the_warning(self):
        drift = {"message": "DRIFT"}
        rejection = {"reason_code": "pointing_model_off", "message": "Off."}
        with patch.object(dash, "_check_sky_drift", return_value=drift), \
                patch.object(dash, "_load_config", return_value={}), \
                patch.object(dash, "_handle_empty_field_rejection"), \
                patch("src.photometry.run_pipeline_ex",
                      return_value=(None, rejection)):
            dash._run_photometry_bg(os.path.join(self.tmp.name, "x.fits"))
        self.assertEqual(
            dash._state["photometry"]["last_rejection"]["message"], "Off. DRIFT")


if __name__ == "__main__":
    unittest.main()


@pytest.mark.parametrize("when,ra_h,dec", [
    ("2026-12-20T00:30:52", 1.92187, 32.4227),
    ("2026-12-20T00:59:50", 2.82249, 32.56308),
    ("2026-12-20T01:04:55", 2.98189, 32.50317),
])
def test_the_reported_frames_are_a_mount_that_lost_north(when, ra_h, dec):
    """Same height as SS Cyg, 134 degrees round the compass, on every frame."""
    from src.photometry import _lost_north
    site = {"safety": {"observer": {"latitude": 31.547, "longitude": -99.382}}}
    turned = _lost_north({"DATE-OBS": when}, 325.6784, 43.5861,
                         {"solved_ra_hours": ra_h, "solved_dec_deg": dec}, site)
    assert turned == pytest.approx(134.2, abs=0.6)


def test_other_pointing_errors_are_not_blamed_on_north():
    from src.photometry import _lost_north
    site = {"safety": {"observer": {"latitude": 31.547, "longitude": -99.382}}}
    solved = {"solved_ra_hours": 21.7, "solved_dec_deg": 20.0}
    header = {"DATE-OBS": "2026-12-20T00:30:52"}
    assert _lost_north(header, 325.6784, 43.5861, solved, site) is None
    assert _lost_north(header, 325.6784, 43.5861, solved, {}) is None
    assert _lost_north(header, 325.6784, 43.5861, {}, site) is None
