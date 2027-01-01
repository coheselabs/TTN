"""Issues #383 & #386: Coadd sky-coordinate fallbacks and clear dead-letter errors/retries."""

import os
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
from astropy.io import fits

from src import dashboard as dash
from src import photometry


def test_export_uses_ref_mount_coords_when_sky_ra_absent_and_verified(tmp_path):
    written = {}
    stacker = SimpleNamespace(
        frames_stacked=6, filter_name=None,
        sky_ra_h=None, sky_dec=None, field_unverified=False,
        ref_ra_h=1.076, ref_dec=41.299,
        write_fits=lambda d, f, header_cards=None: written.update(header_cards or {}) or True,
    )
    with patch.object(dash, "_fits_export_dir", return_value=str(tmp_path)), \
         patch.object(dash, "_cam", None), \
         patch.object(dash, "_enqueue_photometry"):
        out = dash._export_live_stack_science(stacker, target_name="RX And", enqueue=False)
    assert out is not None
    assert written["RA"] == pytest.approx(1.076 * 15.0, rel=1e-4)
    assert written["DEC"] == pytest.approx(41.299, rel=1e-4)


def test_photometry_uses_crval_fallback_when_ra_dec_cards_missing(tmp_path, monkeypatch):
    p = tmp_path / "RX_And_coadd06.fits"
    hdr = fits.Header()
    hdr["OBJECT"] = "RX And"
    hdr["CRVAL1"] = 16.148
    hdr["CRVAL2"] = 41.299
    hdr["DATE-OBS"] = "2026-12-25T02:00:00"
    hdr["EXPTIME"] = 60.0
    fits.PrimaryHDU(data=np.zeros((32, 32), dtype=np.float32), header=hdr).writeto(p)
    seen = {}
    def _fake_ensure_wcs(path, ra_deg, dec_deg, **kw):
        seen["ra"] = ra_deg
        seen["dec"] = dec_deg
        return None
    monkeypatch.setattr(photometry, "_ensure_wcs", _fake_ensure_wcs)
    res, rej = photometry.run_pipeline_ex(str(p), {"photometry": {}})
    assert res is None
    assert rej["reason_code"] != "no_target_coords"
    assert seen["ra"] == pytest.approx(16.148)
    assert seen["dec"] == pytest.approx(41.299)


def test_dead_letter_409_explains_reason_and_allows_force_or_file_change(tmp_path, monkeypatch):
    dash._phot_failures.clear()
    night = dash._fits_export_night_utc()
    d = tmp_path / night
    d.mkdir(parents=True)
    f = d / "RX_And_01.fits"
    f.write_bytes(b"v1")
    monkeypatch.setattr(dash, "_fits_export_dir", lambda: str(tmp_path))
    for _ in range(dash._PHOT_MAX_ATTEMPTS):
        dash._record_photometry_outcome(str(f), False, "no_target_coords: no RA/Dec in FITS header")

    client = dash.app.test_client()
    r = client.post("/api/photometry/enqueue", json={"path": str(f)})
    assert r.status_code == 409
    body = r.get_json()
    assert body["status"] == "refused_dead_letter"
    assert body["attempts"] == dash._PHOT_MAX_ATTEMPTS
    assert "no_target_coords" in body["reason"]
    assert "no_target_coords" in body["error"]
    assert "force=true" in body["error"]
    assert "tell_the_user" in body

    # Force retry clears dead letter and enqueues
    r2 = client.post("/api/photometry/enqueue", json={"path": str(f), "force": True})
    assert r2.status_code == 200
    assert r2.get_json()["ok"] is True

    # Re-dead-letter and verify modifying the FITS file on disk auto-clears dead letter
    for _ in range(dash._PHOT_MAX_ATTEMPTS):
        dash._record_photometry_outcome(str(f), False, "astap_failed")
    assert dash._photometry_dead_lettered(dash._phot_key(str(f))) is not None
    f.write_bytes(b"v2-updated-fits-content")
    assert dash._photometry_dead_lettered(dash._phot_key(str(f))) is None
    dash._phot_failures.clear()
