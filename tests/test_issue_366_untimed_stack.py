"""Issue #366: a stack without accepted-frame timing is never given a made-up time."""

from src import photometry
from src import aavso_submission as A
from src import dashboard as dash
from src import aavso_webobs as W

RX_AND = 16.148, 41.299


def test_old_stack_with_export_date_obs_is_marked_unknown():
    header = {"STACKN": 11, "DATE-OBS": "2026-12-22T01:53:21Z",
              "HISTORY": "TTN LiveStacker coadd of 11 frames (issue #132 science export)"}
    bjd, prov = photometry._compute_bjd_ex(header, *RX_AND, {})
    assert prov["time_ref"] == "coadd_timing_unavailable"
    assert prov["hjd_utc"] is None


def test_stack_without_any_date_is_marked_unknown_not_system_clock():
    _, prov = photometry._compute_bjd_ex({"STACKN": 3}, *RX_AND, {})
    assert prov["time_ref"] == "coadd_timing_unavailable"


def test_stack_with_date_avg_uses_it_without_half_exposure():
    header = {"STACKN": 4, "DATE-OBS": "2026-12-21T02:14:00.000",
              "DATE-AVG": "2026-12-21T02:14:53.000", "EXPTIME": 40.0}
    bjd, prov = photometry._compute_bjd_ex(header, 325.6784, 43.5861, {})
    assert prov["time_ref"] == "mid_exposure"
    bjd2, _ = photometry._compute_bjd_ex(dict(header, EXPTIME=4000.0), 325.6784, 43.5861, {})
    assert abs(bjd - bjd2) < 1e-9


def test_single_frames_are_unchanged():
    _, prov = photometry._compute_bjd_ex({"DATE-OBS": "2026-12-22T01:53:21Z", "EXPTIME": 10}, *RX_AND, {})
    assert prov["time_ref"] == "mid_exposure"


def test_submission_refuses_unknown_stack_time(tmp_path):
    m = {"target_name": "RX And", "bjd": 0.0, "magnitude": 11.7, "uncertainty": 0.04,
         "quality_flag": "good",
         "provenance": {"time": {"time_ref": "coadd_timing_unavailable"}}}
    cfg = {"aavso": {"observer_code": "EGBA", "username": "u", "password": "p",
                     "dry_run": False, "submit_from_node": True, "audit_dir": str(tmp_path)}}
    out = A.submit(m, cfg)
    assert out["status"] == "skipped"
    assert out["message"].startswith("observation time unknown")
    assert not list(tmp_path.rglob("*.txt"))
    pub = dash._aavso_public_result(out)
    assert "observation time unknown" in pub["message"]


def test_aavso_file_writes_hjd_under_date_hjd():
    m = {"target_name": "RX And", "bjd": 2461396.582092, "hjd": 2461396.581307,
         "magnitude": 11.705, "uncertainty": 0.043}
    text = A._format_extended(m, "EGBA", {})
    assert "#DATE=HJD" in text
    row = [l for l in text.splitlines() if l.startswith("RX And")][0]
    assert row.split(",")[1] == "2461396.581307"


def _client(monkeypatch, result, calls):
    monkeypatch.setattr(W, "check_access", lambda cfg, **kw: calls.append(1) or result)
    monkeypatch.setattr(dash, "_load_config", lambda: {"aavso": {"observer_code": "EGBA"}})
    return dash.app.test_client()


def test_signin_check_reports_success_once(monkeypatch):
    calls = []
    body = _client(monkeypatch, W.Result("ready", message="signed in"), calls).get("/api/aavso/check").get_json()
    assert body["sign_in_working"] is True and body["uploaded"] is False
    assert len(calls) == 1


def test_signin_check_repeats_the_submit_reason(monkeypatch):
    calls = []
    msg = ("WebObs 2.0 sign-in did not complete (Auth0 may require a browser challenge) — "
           "set aavso.session_cookie from a signed-in browser: the sign-in form at "
           "auth.aavso.org/u/login was shown again after the password was sent")
    body = _client(monkeypatch, W.Result("error", message=msg), calls).get("/api/aavso/check").get_json()
    assert body["sign_in_working"] is False
    assert "auth.aavso.org/u/login was shown again" in body["message"]
    assert len(calls) == 1


def test_signin_check_hides_exception_text(monkeypatch):
    calls = []
    body = _client(monkeypatch, W.Result("error", message="connection error: /Users/x/secret"), calls).get("/api/aavso/check").get_json()
    assert "secret" not in body["message"]
