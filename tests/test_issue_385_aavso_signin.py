"""Issue #385: sign in to AAVSO in a window, with no file editing.

Nothing here reaches AAVSO: the access check and the window are faked.
"""

import asyncio
from pathlib import Path

import pytest

from src import aavso_session, aavso_submission, aavso_webobs, credential_store
from src import dashboard as dash

REPO = Path(__file__).resolve().parents[1]

COOKIES = [
    {"name": "sessionid", "value": "s3cret", "domain": "apps.aavso.org"},
    {"name": "shared", "value": "v", "domain": ".aavso.org"},
    {"name": "auth0", "value": "no", "domain": "auth.aavso.org"},
    {"name": "other", "value": "no", "domain": ".example.org"},
    {"name": "bad", "value": "a; injected=1", "domain": "apps.aavso.org"},
]


@pytest.fixture(autouse=True)
def _private_store(tmp_path, monkeypatch):
    monkeypatch.setattr(credential_store, "_FILE_DIR", tmp_path)
    monkeypatch.setattr(credential_store, "_KEY_PATH", tmp_path / ".key")
    monkeypatch.setattr(credential_store, "_STORE_PATH", tmp_path / "creds.enc")
    aavso_session.end_window()
    yield
    aavso_session.end_window()


@pytest.fixture
def window(monkeypatch, tmp_path):
    """A fake installed sign-in window; returns the commands used to open it."""
    opened = []
    monkeypatch.setattr(aavso_session, "helper_app", lambda: tmp_path / "w.app")
    monkeypatch.setattr(aavso_session.subprocess, "run",
                        lambda cmd, **kw: opened.append(cmd))
    return opened


def _check(monkeypatch, status, message=""):
    seen = []

    def fake(cfg, **kw):
        seen.append(cfg)
        return aavso_webobs.Result(status, message=message)

    monkeypatch.setattr(aavso_webobs, "check_access", fake)
    return seen


def _open(client, window):
    assert client.post("/api/aavso/signin").get_json()["window_opened"]
    callback, token = window[-1][-2:]
    assert callback.startswith("http://127.0.0.1:")
    assert callback.endswith("/api/aavso/session")
    return token


def test_only_webobs_cookies_are_kept():
    assert aavso_session.cookie_string(COOKIES) == "sessionid=s3cret; shared=v"
    assert aavso_session.cookie_string("nonsense") == ""


def test_window_sign_in_is_saved_encrypted_and_used(window, monkeypatch, tmp_path):
    seen = _check(monkeypatch, "ready")
    client = dash.app.test_client()
    token = _open(client, window)
    res = client.post("/api/aavso/session", json={"token": token, "cookies": COOKIES})
    assert res.get_json()["ok"]
    assert "s3cret" not in res.get_data(as_text=True)
    # Checked on its own, without a password to lean on.
    assert seen[0]["username"] == "" and seen[0]["password"] == ""
    assert b"s3cret" not in (tmp_path / "creds.enc").read_bytes()
    used = aavso_session.with_saved_session({"session_cookie": "old=1"})
    assert used["session_cookie"] == "sessionid=s3cret; shared=v"
    # The token works once.
    again = client.post("/api/aavso/session", json={"token": token, "cookies": COOKIES})
    assert again.status_code == 403
    preflight = aavso_submission.preflight({"aavso": {"observer_code": "XYZ"}})
    assert "aavso.username/password" not in preflight["problems"]


def test_a_sign_in_that_does_not_work_is_not_saved(window, monkeypatch):
    _check(monkeypatch, "error", "not signed in to WebObs 2.0")
    client = dash.app.test_client()
    token = _open(client, window)
    res = client.post("/api/aavso/session", json={"token": token, "cookies": COOKIES})
    assert res.get_json()["ok"] is False
    assert aavso_session.saved_cookie() == ""


def test_cookies_are_refused_without_the_window_token(monkeypatch):
    seen = _check(monkeypatch, "ready")
    res = dash.app.test_client().post(
        "/api/aavso/session", json={"token": "guess", "cookies": COOKIES})
    assert res.status_code == 403
    assert seen == [] and aavso_session.saved_cookie() == ""


def test_saved_cookie_stays_with_the_aavso_host():
    aavso_session.save_cookie("sessionid=s3cret")
    cfg = aavso_session.with_saved_session(
        {"submit_url": "https://elsewhere.example/submit/"})
    assert "session_cookie" not in cfg


def test_install_without_the_window_says_so(monkeypatch):
    monkeypatch.setattr(aavso_session, "helper_app", lambda: None)
    body = dash.app.test_client().post("/api/aavso/signin").get_json()
    assert body["window_opened"] is False


def test_advice_offers_the_window_instead_of_a_config_edit(window, monkeypatch):
    out = dash._aavso_public_result(
        {"status": "error", "message": "WebObs 2.0 sign-in did not complete"})
    assert "sign-in window" in out["tell_the_user"]
    _check(monkeypatch, "error", "not signed in to WebObs 2.0 — set aavso.session_cookie")
    body = dash.app.test_client().get("/api/aavso/check").get_json()
    assert "session_cookie" not in body["message"]
    assert "sign-in window" in body["tell_the_user"]


def test_signing_in_is_not_blocked_by_the_control_lock():
    assert dash._control_lock.acquire("someone-else")[0]
    for path in ("/api/aavso/signin", "/api/aavso/session"):
        assert dash._control_lock.check("POST", path, "") is None
        assert dash._control_lock.check("POST", path, "me") is None
    assert dash._control_lock.holder() == "someone-else"


def test_mcp_tool_opens_the_window():
    from mcp.server.mcpserver import MCPServer
    from telescope_mcp.tools import hardware

    posted = []

    class Agent:
        def post(self, path, body, timeout=None):
            posted.append(path)
            return {"window_opened": True}

    server = MCPServer("t")
    hardware.register(server, Agent())
    asyncio.run(server.call_tool("node_aavso_signin", {}))
    assert posted == ["/api/aavso/signin"]


def test_window_never_fills_or_submits_anything():
    swift = (REPO / "build/macos/aavso_signin/main.swift").read_text()
    assert ".click()" not in swift and ".submit()" not in swift
    assert ".value =" not in swift
    assert "aavso_signin/build.sh" in (REPO / "build/macos/build_dmg.sh").read_text()
