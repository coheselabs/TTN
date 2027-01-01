"""Issue #383: a coadd with no RA/DEC was rejected, then could not be retried.

Coordinates may only come from real data: the named star's catalogue position
and a plate solve of the frame itself, never a pointing-derived WCS.
"""
import os
from unittest.mock import patch

import numpy as np
import pytest
from astropy.io import fits

from src import dashboard as dash
from src import photometry as phot

RX_AND = (16.14808, 41.29939)


def _coadd(tmp_path, **cards):
    hdr = fits.Header()
    hdr["OBJECT"] = "RX And"
    hdr["STACKN"] = 6
    for key, value in cards.items():
        hdr[key] = value
    data = np.random.default_rng(1).normal(1000, 10, (64, 64)).astype(np.float32)
    path = tmp_path / "RX_And_coadd06_test.fits"
    fits.PrimaryHDU(data=data, header=hdr).writeto(path)
    return str(path)


def test_vsp_chart_position_is_parsed():
    class Resp:
        status_code = 200

        def json(self):
            return {"ra": "01:04:35.54", "dec": "41:17:57.8"}

    with patch("requests.get", return_value=Resp()):
        ra, dec = phot._vsp_target_position("RX And")
    assert ra == pytest.approx(16.14808, abs=1e-4)
    assert dec == pytest.approx(41.29939, abs=1e-4)


def test_coadd_without_radec_is_solved_at_the_catalogue_position(tmp_path):
    path = _coadd(tmp_path)
    failed = phot.AstapResult(False, "No solution found!")
    with patch.object(phot, "_vsp_target_position", return_value=RX_AND), \
         patch.object(phot, "_run_astap", return_value=failed) as solve:
        result, rejection = phot.run_pipeline_ex(path, {"photometry": {}})
    assert result is None
    assert solve.call_args[0][1:3] == RX_AND
    # No solve, so no WCS and no coordinates are made up.
    assert rejection["reason_code"] == "plate_solve_failed"
    header = fits.getheader(path)
    assert not {"RA", "DEC", "CRVAL1", "CRVAL2", "BS_WCS"} & set(header.keys())


def test_unknown_star_is_still_rejected_for_no_coordinates(tmp_path):
    with patch.object(phot, "_vsp_target_position", return_value=None):
        _, rejection = phot.run_pipeline_ex(_coadd(tmp_path), {"photometry": {}})
    assert rejection["reason_code"] == "no_target_coords"


def test_require_solve_ignores_an_unsolved_header_wcs(tmp_path):
    path = _coadd(tmp_path, CTYPE1="RA---TAN", CTYPE2="DEC--TAN", CRVAL1=1.0,
                  CRVAL2=2.0, CDELT1=-0.001, CDELT2=0.001)
    failed = phot.AstapResult(False, "No solution found!")
    with patch.object(phot, "_run_astap", return_value=failed):
        assert phot._ensure_wcs(path, *RX_AND, require_solve=True) is None


def test_dead_lettered_frame_can_be_retried_once_the_file_changes(tmp_path):
    path = _coadd(tmp_path)
    key = dash._phot_key(path)
    try:
        for _ in range(dash._PHOT_MAX_ATTEMPTS):
            dash._record_photometry_outcome(path, False, "no_target_coords")
        assert dash._photometry_dead_lettered(key)
        with fits.open(path, mode="update") as hdul:
            hdul[0].header["RA"] = RX_AND[0]
        os.utime(path, ns=(1, 1))
        assert dash._photometry_dead_lettered(key) is None
    finally:
        dash._clear_photometry_dead_letter("rx_and_coadd06_test")
