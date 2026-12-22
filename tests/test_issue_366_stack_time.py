"""Issue #366: a stack is timed by its exposures, not by when it was saved."""
import numpy as np
import pytest
from astropy.io import fits
from astropy.time import Time

import src.dashboard as dashboard
from src.photometry import _compute_airmass_ex, _compute_bjd_ex
from src.stacking import LiveStacker

T0 = Time("2026-12-21T02:14:00", scale="utc").unix
CONFIG = {"safety": {"observer": {"latitude": 31.5, "longitude": -99.4}}}


def _frame(dx=0):
    rng = np.random.default_rng(1)
    img = np.random.default_rng(dx).normal(100, 2, (300, 300))
    y, x = np.mgrid[:300, :300]
    for sx, sy, flux in zip(rng.uniform(40, 260, 12), rng.uniform(40, 260, 12),
                            rng.uniform(800, 3000, 12)):
        img += flux * np.exp(-((x - sx - dx) ** 2 + (y - sy) ** 2) / 8.0)
    return img


def _stack(starts, exposure=10.0):
    stacker = LiveStacker()
    for i, start in enumerate(starts):
        assert stacker.add_frame(_frame(i % 3), started_at=start,
                                 exposure_s=exposure)["accepted"]
    return stacker


def test_midpoint_allows_for_the_gaps_between_frames(tmp_path):
    # Three frames, then a two-minute wait, then one more.
    stacker = _stack([T0, T0 + 14, T0 + 28, T0 + 150])
    # A frame that is not stacked does not move the time.
    assert not stacker.add_frame(np.zeros((300, 300)), started_at=T0 + 900,
                                 exposure_s=10.0)["accepted"]
    assert stacker.write_fits(str(tmp_path), "s.fits",
                              header_cards={"RA": 325.6784, "DEC": 43.5861})
    header = dict(fits.getheader(tmp_path / "s.fits"))

    assert header["DATE-OBS"] == "2026-12-21T02:14:00.000"
    assert header["DATE-END"] == "2026-12-21T02:16:40.000"
    assert header["EXPTIME"] == 40.0
    _, prov = _compute_bjd_ex(header, 325.6784, 43.5861, CONFIG)
    assert prov["time_ref"] == "mid_exposure"
    assert Time(prov["date_obs"], scale="utc").unix == pytest.approx(T0 + 53, abs=0.01)
    assert _compute_airmass_ex(header, CONFIG)[1]["known"]
    # Callers that take another frame need one sub's length, not the sum.
    assert dashboard._read_exptime_s(str(tmp_path / "s.fits")) == 10.0


def test_an_untimed_stack_says_so_instead_of_inventing_a_time(tmp_path):
    stacker = LiveStacker()
    stacker.add_frame(_frame())
    stacker.write_fits(str(tmp_path), "s.fits")
    header = dict(fits.getheader(tmp_path / "s.fits"))
    assert "DATE-OBS" not in header and "DATE-AVG" not in header
    # No clock fallback either: the observation time is reported as unknown.
    assert _compute_bjd_ex(header, 10.0, 10.0, {})[1]["time_ref"] == "coadd_timing_unavailable"


def test_reset_forgets_the_old_times():
    stacker = _stack([T0])
    stacker.reset()
    assert stacker.timing_cards() == {}


def test_single_frames_still_use_half_the_exposure():
    header = {"DATE-OBS": "2026-12-21T02:14:00", "EXPTIME": 10.0,
              "DATE-AVG": "2020-01-01T00:00:00"}
    _, prov = _compute_bjd_ex(header, 10.0, 10.0, {})
    assert prov["date_obs"] == "2026-12-21T02:14:00"
    assert prov["time_ref"] == "mid_exposure"
