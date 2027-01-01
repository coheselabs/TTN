"""Issue #387: Stale standing config photometry.target must not mislabel another star's frame."""

import numpy as np
import pytest
from astropy.io import fits

from src import photometry


def test_target_name_from_filename_extracts_real_stars_and_ignores_placeholders():
    assert photometry._target_name_from_filename("/tmp/R Tri_01_fc7b3386f1_1798248960863290000.fits") == "R Tri"
    assert photometry._target_name_from_filename("/tmp/RX_And_coadd06_4113a2da.fits") == "RX And"
    assert photometry._target_name_from_filename("/tmp/Manual RA 23.7322h_01_abc.fits") == ""
    assert photometry._target_name_from_filename("/tmp/stack_coadd05_1234.fits") == ""


def test_stale_config_target_does_not_hijack_r_tri_frame_with_manual_object(tmp_path, monkeypatch):
    p = tmp_path / "R Tri_01_fc7b3386f1_1798248960863290000.fits"
    hdr = fits.Header()
    hdr["OBJECT"] = "Manual RA 2.6167h"
    hdr["RA"] = 39.25
    hdr["DEC"] = 34.26
    hdr["DATE-OBS"] = "2026-12-25T01:36:00"
    hdr["EXPTIME"] = 10.0
    fits.PrimaryHDU(data=np.zeros((32, 32), dtype=np.float32), header=hdr).writeto(p)

    seen = {}
    def _fake_ensure_wcs(path, ra_deg, dec_deg, **kw):
        seen["ra"] = ra_deg
        seen["dec"] = dec_deg
        return None
    monkeypatch.setattr(photometry, "_ensure_wcs", _fake_ensure_wcs)

    # Standing config target is RX And (no _explicit flag, no ra/dec)
    cfg = {"photometry": {"target": {"name": "RX And"}}}
    res, rej = photometry.run_pipeline_ex(str(p), cfg)
    assert res is None
    assert rej["target_name"] == "R Tri"
    assert rej["target_name"] != "RX And"


def test_explicit_override_still_wins_over_filename(tmp_path, monkeypatch):
    p = tmp_path / "R Tri_01_fc7b3386f1_1798248960863290000.fits"
    hdr = fits.Header()
    hdr["OBJECT"] = "Manual RA 2.6167h"
    hdr["RA"] = 39.25
    hdr["DEC"] = 34.26
    hdr["DATE-OBS"] = "2026-12-25T01:36:00"
    hdr["EXPTIME"] = 10.0
    fits.PrimaryHDU(data=np.zeros((32, 32), dtype=np.float32), header=hdr).writeto(p)
    monkeypatch.setattr(photometry, "_ensure_wcs", lambda *a, **k: None)
    cfg = {"photometry": {"target": {"name": "000-BBW-936", "_explicit": True}}}
    _, rej = photometry.run_pipeline_ex(str(p), cfg)
    assert rej["target_name"] == "000-BBW-936"
