"""Issue #389: Mount mode/tracking-rate/epoch readout and per-item schedule outcome history."""

from unittest.mock import MagicMock
from alpaca.telescope import Telescope
from alpaca.client import AlpacaError, NOT_IMPLEMENTED


def test_read_site_and_time_reports_alignment_tracking_rate_and_epoch():
    client = MagicMock()
    vals = {
        "utcdate": "2026-12-28T02:00:00Z",
        "sitelatitude": 31.742,
        "sitelongitude": -99.3217,
        "siteelevation": 520.0,
        "alignmentmode": 0,
        "trackingrate": 0,
        "equatorialsystem": 2,
    }
    client._get.side_effect = lambda attr, **kw: vals[attr]
    tel = Telescope("127.0.0.1", 32323)
    tel._c = client
    out = tel.read_site_and_time()
    assert out["alignment_mode"] == "alt_az"
    assert out["tracking_rate"] == "sidereal"
    assert out["equatorial_system"] == "j2000"


def test_read_site_and_time_omits_unsupported_mode_properties_cleanly():
    client = MagicMock()
    def _get(attr, **kw):
        if attr == "utcdate":
            return "2026-12-28T02:00:00Z"
        if attr == "sitelatitude":
            return 31.742
        if attr == "sitelongitude":
            return -99.3217
        if attr == "siteelevation":
            return 520.0
        raise AlpacaError("not implemented", code=NOT_IMPLEMENTED)
    client._get.side_effect = _get
    tel = Telescope("127.0.0.1", 32323)
    tel._c = client
    out = tel.read_site_and_time()
    assert "alignment_mode" not in out
    assert "tracking_rate" not in out
    assert "equatorial_system" not in out
    assert not out["errors"]
