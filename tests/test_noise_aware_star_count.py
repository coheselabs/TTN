"""A blank picture must not be reported as having hundreds of stars.

Starfront 2026-12-22: three 10 s RX And frames showed no stars, but the
luminance of the Bayer mosaic gave 342-367 DAOStarFinder detections, nearly
all ~4-sigma noise. The failed solve then said "the frame has enough round
stars ... the plate scale is likely wrong".
"""
from types import SimpleNamespace

import numpy as np
import pytest
from astropy.io import fits

import src.photometry as phot


def _bayer_blank(seed=1, hot=15):
    """Raw CFA mosaic of flat noise, quantized like the Seestar, plus hot pixels."""
    rng = np.random.default_rng(seed)
    data = rng.normal(496, 26, (1080, 1920))
    data = np.round(data / 16.0) * 16.0
    ys = rng.integers(5, 1075, hot)
    xs = rng.integers(5, 1915, hot)
    data[ys, xs] += rng.uniform(3000, 10000, hot)
    return data.astype(np.float32)


def _bayer_stars(seed=2, n=80, peak=400.0):
    rng = np.random.default_rng(seed)
    data = _bayer_blank(seed).astype(float)
    yy, xx = np.mgrid[0:1080, 0:1920]
    for cx, cy in rng.uniform(20, [1900, 1060], (n, 2)):
        data += peak * np.exp(-(((xx - cx) ** 2) + (yy - cy) ** 2) / (2 * 1.7 ** 2))
    return data.astype(np.float32)


def _write(tmp_path, name, data, bayer=True):
    hdu = fits.PrimaryHDU(data)
    if bayer:
        hdu.header["BAYERPAT"] = "CFA"
    path = tmp_path / name
    hdu.writeto(path, overwrite=True)
    return str(path)


def _luminance(path):
    lum = phot._bayer_luminance_copy(path)
    assert lum
    return lum


def test_blank_bayer_luminance_counts_as_no_real_stars(tmp_path):
    path = _write(tmp_path, "blank.fits", _bayer_blank())
    lum = _luminance(path)
    try:
        # The old count is fooled by noise on the smoothed mosaic ...
        assert phot._count_stars(lum) > 100
        # ... the noise-aware count is not.
        assert phot._count_real_stars(lum) <= phot._BLANK_PICTURE_MAX_REAL_STARS
    finally:
        phot._remove_solve_files(lum)


def test_starry_bayer_luminance_keeps_its_real_stars(tmp_path):
    path = _write(tmp_path, "stars.fits", _bayer_stars())
    lum = _luminance(path)
    try:
        assert phot._count_real_stars(lum) >= 30
    finally:
        phot._remove_solve_files(lum)


def test_faint_stars_still_count_as_real(tmp_path):
    path = _write(tmp_path, "faint.fits", _bayer_stars(peak=150.0))
    lum = _luminance(path)
    try:
        assert phot._count_real_stars(lum) >= 15
    finally:
        phot._remove_solve_files(lum)


def _fail_all(monkeypatch):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=1, stdout="No solution found!", stderr="")

    monkeypatch.setattr(phot.subprocess, "run", run)
    monkeypatch.setattr(phot, "find_databases", lambda: (None, ["d50"]))
    return calls


def test_blank_frame_failure_says_blank_not_plate_scale(tmp_path, monkeypatch):
    path = _write(tmp_path, "blank.fits", _bayer_blank())
    calls = _fail_all(monkeypatch)
    result = phot._run_astap(path, 16.19, 41.30, "astap", 10, fov_deg=0.718)
    assert not result.ok
    assert phot.BLANK_PICTURE_MESSAGE.rstrip(".") in result.message
    assert "plate scale is likely wrong" not in result.message
    assert "enough round stars" not in result.message
    # Solver attempts are unchanged: the blind search still ran.
    assert [c[c.index("-r") + 1] for c in calls] == ["10", "10", "180"]


def test_starry_frame_failure_keeps_plate_scale_advice(tmp_path, monkeypatch):
    path = _write(tmp_path, "stars.fits", _bayer_stars())
    _fail_all(monkeypatch)
    result = phot._run_astap(path, 16.19, 41.30, "astap", 10, fov_deg=0.718)
    assert not result.ok
    assert "plate scale is likely wrong" in result.message
    assert "looks blank" not in result.message


def test_solved_starry_frame_is_unaffected(tmp_path, monkeypatch):
    path = _write(tmp_path, "stars.fits", _bayer_stars())

    def run(cmd, **kwargs):
        p = cmd[cmd.index("-f") + 1]
        with fits.open(p, mode="update") as hdul:
            h = hdul[0].header
            h["CTYPE1"], h["CTYPE2"] = "RA---TAN", "DEC--TAN"
            h["CRVAL1"], h["CRVAL2"] = 16.19, 41.30
            h["CRPIX1"], h["CRPIX2"] = 960.5, 540.5
            h["CDELT1"], h["CDELT2"] = -0.0006647, 0.0006647
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(phot.subprocess, "run", run)
    monkeypatch.setattr(phot, "find_databases", lambda: (None, ["d50"]))
    assert phot._run_astap(path, 16.19, 41.30, "astap", 10, fov_deg=0.718).ok


def test_exposure_check_flags_blank_picture_only(tmp_path):
    blank = _write(tmp_path, "blank.fits", _bayer_blank())
    stars = _write(tmp_path, "stars.fits", _bayer_stars())
    report = phot.blank_picture_check(blank)
    assert report is not None
    assert report["message"] == phot.BLANK_PICTURE_MESSAGE
    assert phot.blank_picture_check(stars) is None
    assert phot.blank_picture_check(str(tmp_path / "missing.fits")) is None


def test_cropped_real_frames_if_present():
    """Starfront RX And frames, when the night's copies are on this machine."""
    import os
    base = "/workspace/starfront/rxand-diag"
    blank = os.path.join(base, "f02.fits")
    coadd = os.path.join(base, "coadd.fits")
    if not (os.path.exists(blank) and os.path.exists(coadd)):
        pytest.skip("real frames not available")
    assert phot.blank_picture_check(blank) is not None
    assert phot.blank_picture_check(coadd) is None
