"""Issue #387: a file of one star must not be reported under another.

POST /api/photometry/enqueue let any target_name replace the FITS OBJECT, so
an "R Tri" frame could be measured and reported as "RX And"."""
import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from astropy.io import fits

import src.dashboard as dash


class EnqueueNamesTheStarInTheFile(unittest.TestCase):
    def _post(self, header_object, **body):
        client = dash.app.test_client()
        with tempfile.TemporaryDirectory() as td:
            export = os.path.join(td, "fits_export", dash._fits_export_night_utc())
            os.makedirs(export)
            path = os.path.join(export, "frame.fits")
            hdu = fits.PrimaryHDU(np.zeros((4, 4), dtype=np.float32))
            if header_object is not None:
                hdu.header["OBJECT"] = header_object
            hdu.writeto(path)
            queued = []
            with patch.object(dash, "_fits_export_dir",
                              return_value=os.path.join(td, "fits_export")), \
                 patch.object(dash, "_enqueue_photometry",
                              side_effect=lambda p, **kw: queued.append(kw)):
                resp = client.post("/api/photometry/enqueue",
                                   json={"path": path, **body})
        return resp, queued

    def test_another_stars_name_is_refused(self):
        resp, queued = self._post("R Tri", target_name="RX And")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(queued, [])
        data = resp.get_json()
        self.assertEqual(data["status"], "refused_object_mismatch")
        self.assertEqual(data["object"], "R Tri")
        self.assertIn("allow_object_mismatch", data["error"])

    def test_auid_against_a_named_frame_is_refused(self):
        resp, queued = self._post("R Tri", auid="000-BCP-220")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(queued, [])

    def test_caller_can_confirm_an_alias(self):
        resp, queued = self._post("R Tri", auid="000-BCP-220",
                                  allow_object_mismatch=True)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(queued), 1)

    def test_string_false_does_not_confirm(self):
        resp, _ = self._post("R Tri", target_name="RX And",
                             allow_object_mismatch="false")
        self.assertEqual(resp.status_code, 409)

    def test_same_star_spelled_differently_is_accepted(self):
        for name in ("R Tri", "r tri", "R_Tri", "RTri"):
            resp, queued = self._post("R Tri", target_name=name)
            self.assertEqual(resp.status_code, 200, name)
            self.assertEqual(len(queued), 1, name)

    def test_placeholder_or_missing_object_takes_the_callers_name(self):
        for obj in (None, "", "Manual", "Manual RA 2.6167h"):
            resp, queued = self._post(obj, target_name="RX And")
            self.assertEqual(resp.status_code, 200, obj)
            self.assertEqual(queued[0]["target_name"], "RX And")


if __name__ == "__main__":
    unittest.main()
