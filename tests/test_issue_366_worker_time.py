"""Issue #366: the time reported for a stack the worker captured is the mid-time
of the frames it kept, however long the gaps and whatever it dropped."""
import threading
from types import SimpleNamespace

import numpy as np
import pytest
from astropy.coordinates import EarthLocation
from astropy.io import fits
from astropy.time import Time

import src.dashboard as dash
from src.photometry import _compute_bjd_ex
from src.timescales import heliocentric_jd_utc

T0 = Time("2026-12-21T02:14:00", scale="utc").unix
RA_DEG, DEC_DEG = 325.6784, 43.5861
EXPOSURE_S = 10.0


def _star_field():
    rng = np.random.default_rng(1)
    img = rng.normal(100, 2, (300, 300))
    y, x = np.mgrid[:300, :300]
    for sx, sy, flux in zip(rng.uniform(40, 260, 12), rng.uniform(40, 260, 12),
                            rng.uniform(800, 3000, 12)):
        img += flux * np.exp(-((x - sx) ** 2 + (y - sy) ** 2) / 8.0)
    return img


def test_worker_times_the_stack_by_the_frames_it_kept(monkeypatch, tmp_path):
    good, blank = _star_field(), np.full((300, 300), 100.0)
    # (start offset s, what the camera returns)
    shots = [(0, good), (14, blank), (150, good),
             (170, RuntimeError("readout failed")), (600, good)]
    now = {"t": T0}
    last = {}

    def expose(*_args, **_kwargs):
        _start, last["image"] = shots.pop(0)
        # The worker has read this frame's start; move on to the next one's.
        # The last move leaves the save long after the exposures.
        now["t"] = T0 + (shots[0][0] if shots else 3600)
        if isinstance(last["image"], Exception):
            raise last["image"]

    monkeypatch.setattr(dash.time, "time", lambda: now["t"])
    monkeypatch.setattr(dash, "_cam", SimpleNamespace(
        expose=expose, image_array=lambda: last["image"]))
    monkeypatch.setattr(dash, "_tel", None)
    monkeypatch.setattr(dash, "_device_lock", threading.RLock())
    monkeypatch.setattr(dash, "_stacker", None)
    monkeypatch.setattr(dash, "_stack_preview_b64", None)
    monkeypatch.setattr(dash, "_preview_commands_allowed", lambda: True)
    monkeypatch.setattr(dash, "_selected_filter_name", lambda: None)
    monkeypatch.setattr(dash, "_commanded_slew_start_record",
                        lambda: (RA_DEG / 15.0, DEC_DEG, False, None))
    monkeypatch.setattr(dash, "_fits_export_dir", lambda: str(tmp_path))
    monkeypatch.setattr(dash, "_fits_export_night_utc", lambda: "2026-12-21")
    monkeypatch.setattr("src.telescope_specs.is_bayer_camera", lambda _cam: False)
    monkeypatch.setattr("src.telescope_specs.camera_number", lambda *_a: None)
    monkeypatch.setattr(dash, "_stack_state", dict(dash._stack_state,
                                                   running=False, cancelled=False))

    dash._run_stacking_bg(len(shots), EXPOSURE_S, 10, target_name="SS Cyg",
                          enqueue_photometry=False)

    assert dash._stack_state["frames_stacked"] == 3
    assert dash._stack_state["frames_rejected"] == 1
    header = dict(fits.getheader(dash._stack_state["export_path"]))
    assert header["EXPTIME"] == 3 * EXPOSURE_S

    mid = T0 + (5 + 155 + 605) / 3
    _, prov = _compute_bjd_ex(header, RA_DEG, DEC_DEG, {})
    assert prov["time_ref"] == "mid_exposure"
    assert Time(prov["date_obs"], scale="utc").unix == pytest.approx(mid, abs=0.01)
    expected_hjd = heliocentric_jd_utc(
        Time(mid, format="unix", scale="utc"), RA_DEG, DEC_DEG,
        EarthLocation.from_geocentric(0, 0, 0, unit="m"))
    assert prov["hjd_utc"] == pytest.approx(expected_hjd, abs=1e-5)


def test_an_unreadable_stack_time_is_unknown_not_the_current_clock():
    header = {"STACKN": 3, "DATE-AVG": "not a time",
              "DATE-OBS": "2026-12-21T02:14:00", "EXPTIME": 30.0}
    bjd, prov = _compute_bjd_ex(header, RA_DEG, DEC_DEG, {})
    assert bjd == 0.0 and prov["hjd_utc"] is None
    assert prov["time_ref"] == "coadd_timing_unavailable"
