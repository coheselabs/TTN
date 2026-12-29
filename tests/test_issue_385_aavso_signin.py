"""Issue #385: Auth0 two-step sign-in, Auth0 error reporting, and in-app AAVSO sign-in."""

import pytest

from src import aavso_submission as S
from src import aavso_webobs as W
from src import credential_store as CS
from src import dashboard as dash
from tests.test_aavso_webobs import FakeResponse, FakeSession, UPLOAD_PAGE

AUTH0_IDENTIFIER_URL = "https://auth.aavso.org/u/login/identifier?state=s1"
AUTH0_PASSWORD_URL = "https://auth.aavso.org/u/login/password?state=s1"
AUTH0_SINGLE_URL = "https://auth.aavso.org/u/login?state=s1"

IDENTIFIER_PAGE = """<html><body>
<form method="POST" action="https://auth.aavso.org/u/login/identifier">
  <input type="hidden" name="state" value="s1">
  <input type="text" name="username" value="">
  <button type="submit" name="action" value="default">Continue</button>
</form></body></html>"""

PASSWORD_PAGE = """<html><body>
<form method="POST" action="https://auth.aavso.org/u/login/password">
  <input type="hidden" name="state" value="s1">
  <input type="hidden" name="username" value="obs@example.com">
  <input type="password" name="password">
  <button type="submit" name="action" value="default">Continue</button>
</form></body></html>"""

AUTH0_WRONG_PW_PAGE = """<html><body>
<div class="ulp-error-info aria-error-check"><span>Please enter an email address</span></div>
<span id="error-element-password" class="ulp-input-error-message">Wrong email or password</span>
<form method="POST" action="https://auth.aavso.org/u/login">
  <input type="hidden" name="state" value="s1">
  <input type="text" name="username" value="obs@example.com">
  <input type="password" name="password">
  <button type="submit" name="action" value="default">Continue</button>
</form></body></html>"""


@pytest.fixture
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setattr(CS, "_FILE_DIR", tmp_path)
    monkeypatch.setattr(CS, "_KEY_PATH", tmp_path / ".node_credential_key")
    monkeypatch.setattr(CS, "_STORE_PATH", tmp_path / "credentials.enc")
    CS.reset_for_tests()
    yield tmp_path
    CS.reset_for_tests()


def test_two_step_auth0_identifier_then_password_signs_in():
    session = FakeSession([
        FakeResponse(IDENTIFIER_PAGE, url=AUTH0_IDENTIFIER_URL),
        FakeResponse(PASSWORD_PAGE, url=AUTH0_PASSWORD_URL),
        FakeResponse(UPLOAD_PAGE, url=W.SUBMIT_URL),
        FakeResponse(UPLOAD_PAGE, url=W.SUBMIT_URL),
    ])
    res = W.check_access({"username": "obs@example.com", "password": "secret"}, session=session)
    assert res.status == "ready"
    posts = [c for c in session.calls if c[0] == "POST"]
    assert len(posts) == 2
    assert ("username", "obs@example.com") in posts[0][2]
    assert ("password", "secret") in posts[1][2]


def test_auth0_visible_error_is_extracted_without_hidden_templates():
    session = FakeSession([
        FakeResponse(AUTH0_WRONG_PW_PAGE, url=AUTH0_SINGLE_URL),
        FakeResponse(AUTH0_WRONG_PW_PAGE, url=AUTH0_SINGLE_URL),
    ])
    res = W.check_access({"username": "obs@example.com", "password": "bad"}, session=session)
    assert res.status == "error"
    assert "Wrong email or password" in res.message
    assert "Please enter an email address" not in res.message


def test_encrypted_store_supplies_credentials_to_preflight_and_webobs(isolated_store, monkeypatch):
    monkeypatch.delenv("AAVSO_USERNAME", raising=False)
    monkeypatch.delenv("AAVSO_PASSWORD", raising=False)
    monkeypatch.delenv("AAVSO_SESSION_COOKIE", raising=False)

    CS.set_aavso_credentials(username="obs@example.com", password="pw")
    pf = S.preflight({"aavso": {"observer_code": "EGBA", "dry_run": False}})
    assert pf["ok"] is True
    assert pf["credentials_set"] is True
    assert pf["session_cookie_set"] is False

    resolved = W.resolve_aavso_credentials({})
    assert resolved["username"] == "obs@example.com"
    assert resolved["password"] == "pw"

    CS.clear_aavso_credentials()
    pf2 = S.preflight({"aavso": {"observer_code": "EGBA", "dry_run": False}})
    assert pf2["ok"] is False
    assert pf2["credentials_set"] is False


def test_signin_page_and_api_verify_and_store_locally(isolated_store, monkeypatch):
    monkeypatch.setattr(W, "check_access", lambda cfg: W.Result("ready", message="ok", http_status=200))
    client = dash.app.test_client()

    page = client.get("/aavso/signin", environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert page.status_code == 200
    assert b"AAVSO Sign-In" in page.data

    # Non-localhost is refused
    remote = client.post("/api/aavso/signin", json={"username": "a", "password": "b"},
                         environ_base={"REMOTE_ADDR": "192.168.1.50"})
    assert remote.status_code == 403

    # Localhost sign-in verifies and saves in encrypted store without echoing password
    resp = client.post("/api/aavso/signin", json={
        "observer_code": "EGBA",
        "username": "obs@example.com",
        "password": "top-secret-password",
    }, environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert "top-secret-password" not in resp.get_data(as_text=True)
    assert CS.get_aavso_credentials() == {"username": "obs@example.com", "password": "top-secret-password"}

    # Failed verification does not overwrite saved credentials
    monkeypatch.setattr(W, "check_access", lambda cfg: W.Result("error", message="WebObs 2.0 sign-in did not complete", http_status=200))
    bad = client.post("/api/aavso/signin", json={
        "username": "obs@example.com",
        "password": "wrong",
    }, environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert bad.status_code == 401
    assert CS.get_aavso_credentials()["password"] == "top-secret-password"

    # Sign-out removes stored credentials
    out = client.post("/api/aavso/signout", environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert out.status_code == 200
    assert CS.get_aavso_credentials() == {}

def test_observer_code_mismatch_refuses_upload():
    page_smza = UPLOAD_PAGE.replace("</body>", "<p>Observer Code: SMZA</p></body>")
    session = FakeSession([FakeResponse(page_smza, url=W.SUBMIT_URL)])
    res = W.submit("HEADER\nrow\n", "batch.txt",
                   {"observer_code": "EGBA", "session_cookie": "s=1"}, session=session)
    assert res.status == "error"
    assert "SMZA" in res.message and "EGBA" in res.message
    # Must never POST the upload form when the signed-in account mismatches
    assert not any(c[0] == "POST" for c in session.calls)

    session2 = FakeSession([FakeResponse(page_smza, url=W.SUBMIT_URL)])
    chk = W.check_access({"observer_code": "EGBA", "session_cookie": "s=1"}, session=session2)
    assert chk.status == "error"
    assert "SMZA" in chk.message and "EGBA" in chk.message
