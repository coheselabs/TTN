"""WebObs 2.0 upload transport.

AAVSO retired the WebObs 1.0 form endpoint, which is what the node and the
cloud used to POST to; it answers 403 now, so every submission failed at the
last hop.  WebObs 2.0 is an authenticated web form with no documented write
API, so the transport signs in, discovers the upload form on the submission
page and posts the file through it.

These tests pin the behaviour that matters under that uncertainty: the hidden
fields are carried through, sign-in failures are explicit (never silently
"submitted"), and an HTTP 200 with no acceptance count is still an error.
"""

import pytest
from urllib.parse import urlparse

from cloud import data_pipeline as DP
from src import aavso_submission as A
from src import aavso_webobs as W

SUBMIT = "https://apps.aavso.org/v2/data/submit/photometry/"

UPLOAD_PAGE = """<html><body>
<form method="post" action="/v2/data/submit/photometry/upload/"
      enctype="multipart/form-data">
  <input type="hidden" name="csrfmiddlewaretoken" value="tok-123">
  <input type="hidden" name="obstype" value="CCD">
  <input type="file" name="datafile">
  <button type="submit">Preview</button>
</form></body></html>"""

LOGIN_PAGE = """<html><body>
<form method="post" action="/v2/accounts/login/">
  <input type="hidden" name="csrfmiddlewaretoken" value="csrf-1">
  <input type="text" name="username" value="">
  <input type="password" name="password" value="">
  <button type="submit">Sign in</button>
</form></body></html>"""

PREVIEW_PAGE = """<html><body>
<p>Review 3 observations before submitting.</p>
<form method="post" action="/v2/data/submit/photometry/confirm/">
  <input type="hidden" name="submission_id" value="42">
  <button type="submit">Submit observations</button>
</form></body></html>"""

SUCCESS = "<html><p>Thanks! 3 observations were uploaded successfully.</p></html>"


class FakeResponse:
    def __init__(self, text="", status_code=200, url=SUBMIT):
        self.text = text
        self.status_code = status_code
        self.url = url


class FakeSession:
    """Programmed stand-in for requests.Session."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.post_headers = []
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, None, None))
        return self._next()

    def post(self, url, data=None, files=None, **kwargs):
        self.calls.append(("POST", url, data, files))
        self.post_headers.append(kwargs.get("headers") or {})
        return self._next()

    def close(self):
        pass

    def _next(self):
        if not self._responses:
            raise AssertionError("unexpected extra HTTP request")
        return self._responses.pop(0)


def _posts(session):
    return [c for c in session.calls if c[0] == "POST"]


# ── upload ─────────────────────────────────────────────────────────────────────

def test_upload_form_is_discovered_and_its_hidden_fields_are_carried_through():
    session = FakeSession([FakeResponse(UPLOAD_PAGE), FakeResponse(SUCCESS)])

    result = W.submit("HEADER\nrow\n", "batch.txt", {"session_cookie": "s=1"},
                      session=session)

    assert result.status == "accepted"
    assert result.accepted == 3

    method, url, data, files = _posts(session)[0]
    assert url.endswith("/v2/data/submit/photometry/upload/")
    assert ("csrfmiddlewaretoken", "tok-123") in data
    assert ("obstype", "CCD") in data
    assert files["datafile"][0] == "batch.txt"
    assert files["datafile"][1].startswith("HEADER")


@pytest.mark.parametrize("legacy_url", [
    "https://www.aavso.org/apps/webobs/submit/",
    "https://aavso.org/apps/webobs/submit",
])
def test_legacy_submission_url_uses_webobs_2(legacy_url, monkeypatch):
    session = FakeSession([
        FakeResponse(UPLOAD_PAGE), FakeResponse(PREVIEW_PAGE), FakeResponse(SUCCESS),
    ])
    monkeypatch.setattr(W, "build_session", lambda cfg: session)

    result = W.submit("HEADER\nrow\n", "batch.txt", {"submit_url": legacy_url})

    assert result.status == "accepted"
    assert session.calls == [
        ("GET", SUBMIT, None, None),
        ("POST", "https://apps.aavso.org/v2/data/submit/photometry/upload/",
         [("csrfmiddlewaretoken", "tok-123"), ("obstype", "CCD")],
         {"datafile": ("batch.txt", "HEADER\nrow\n", "text/plain")}),
        ("POST", "https://apps.aavso.org/v2/data/submit/photometry/confirm/",
         [("submission_id", "42")], None),
    ]


def test_custom_submission_override_is_preserved():
    url = "https://webobs.example.test/apps/webobs/submit/"
    session = FakeSession([FakeResponse(UPLOAD_PAGE, url=url), FakeResponse(SUCCESS)])

    result = W.submit("HEADER\nrow\n", "batch.txt", {"submit_url": url}, session=session)

    assert result.status == "accepted"
    assert session.calls[0] == ("GET", url, None, None)
    assert session.calls[1][:2] == (
        "POST", "https://webobs.example.test/v2/data/submit/photometry/upload/",
    )


def test_signed_out_session_says_so_instead_of_pretending_to_submit():
    session = FakeSession([
        FakeResponse(LOGIN_PAGE,
                     url="https://apps.aavso.org/v2/accounts/login/"),
    ])

    result = W.submit("HEADER\nrow\n", "batch.txt", {}, session=session)

    assert result.status == "error"
    assert "not signed in" in result.message
    assert "session_cookie" in result.message
    assert _posts(session) == []


def test_username_and_password_are_filled_into_the_login_form():
    session = FakeSession([
        FakeResponse(LOGIN_PAGE,
                     url="https://apps.aavso.org/v2/accounts/login/"),
        FakeResponse(UPLOAD_PAGE),   # after sign-in, back on the app
        FakeResponse(UPLOAD_PAGE),   # the explicit re-fetch of the submit page
        FakeResponse(SUCCESS),
    ])

    result = W.submit("HEADER\nrow\n", "batch.txt",
                      {"username": "observer", "password": "hunter2"},
                      session=session)

    assert result.status == "accepted"
    _, login_url, login_data, _ = _posts(session)[0]
    assert login_url.endswith("/v2/accounts/login/")
    assert ("username", "observer") in login_data
    assert ("password", "hunter2") in login_data
    assert ("csrfmiddlewaretoken", "csrf-1") in login_data


def test_unfinished_sign_in_is_an_explicit_error():
    """Auth0 can present a page this module cannot answer — fail closed."""
    challenge = "<html><body><p>Verify your identity</p></body></html>"
    session = FakeSession([
        FakeResponse(LOGIN_PAGE,
                     url="https://apps.aavso.org/v2/accounts/login/"),
        FakeResponse(challenge,
                     url="https://auth.aavso.org/u/mfa"),
    ])

    result = W.submit("HEADER\nrow\n", "batch.txt",
                      {"username": "observer", "password": "hunter2"},
                      session=session)

    assert result.status == "error"
    assert "did not complete" in result.message


def test_preview_page_is_confirmed_through_the_form_it_renders():
    session = FakeSession([
        FakeResponse(UPLOAD_PAGE),
        FakeResponse(PREVIEW_PAGE),
        FakeResponse(SUCCESS),
    ])

    result = W.submit("HEADER\nrow\n", "batch.txt", {"session_cookie": "s=1"},
                      session=session)

    assert result.status == "accepted"
    posts = _posts(session)
    assert len(posts) == 2
    confirm_url, confirm_data = posts[1][1], posts[1][2]
    assert confirm_url.endswith("/v2/data/submit/photometry/confirm/")
    assert ("submission_id", "42") in confirm_data


def test_auto_confirm_can_be_turned_off():
    session = FakeSession([FakeResponse(UPLOAD_PAGE), FakeResponse(PREVIEW_PAGE)])

    result = W.submit("HEADER\nrow\n", "batch.txt",
                      {"session_cookie": "s=1", "auto_confirm": False},
                      session=session)

    assert len(_posts(session)) == 1
    assert result.status == "error"          # preview is not an acceptance


def test_http_error_is_reported():
    session = FakeSession([
        FakeResponse(UPLOAD_PAGE),
        FakeResponse("Forbidden", status_code=403),
    ])

    result = W.submit("HEADER\nrow\n", "batch.txt", {"session_cookie": "s=1"},
                      session=session)

    assert result.status == "error"
    assert "403" in result.message


@pytest.mark.parametrize(("pages", "stage", "method"), [
    ([], "submission page", "GET"),
    ([UPLOAD_PAGE], "upload", "POST"),
    ([UPLOAD_PAGE, PREVIEW_PAGE], "confirmation", "POST"),
])
def test_http_404_stops_at_the_failing_stage(pages, stage, method):
    response = FakeResponse(UPLOAD_PAGE + PREVIEW_PAGE, status_code=404)
    response.headers = {"Content-Type": "text/html"}
    session = FakeSession([*(FakeResponse(page) for page in pages), response])

    result = W.submit("HEADER\nrow\n", "batch.txt", {}, session=session)

    assert (result.status, result.http_status) == ("error", 404)
    assert result.message == f"WebObs 2.0 {stage}: HTTP 404"
    assert result.response_text == response.text
    assert result.content_type == "text/html"
    assert len(session.calls) == len(pages) + 1
    assert session.calls[-1][0] == method


def test_a_page_without_an_upload_form_is_an_error():
    session = FakeSession([FakeResponse("<html><body>No form here</body></html>")])

    result = W.submit("HEADER\nrow\n", "batch.txt", {"session_cookie": "s=1"},
                      session=session)

    assert result.status == "error"
    assert "upload form" in result.message


def test_a_200_without_an_acceptance_count_is_not_success():
    session = FakeSession([
        FakeResponse(UPLOAD_PAGE),
        FakeResponse("<html><body>All good.</body></html>"),
    ])

    result = W.submit("HEADER\nrow\n", "batch.txt", {"session_cookie": "s=1"},
                      session=session)

    assert result.status == "error"


# ── session / wiring ──────────────────────────────────────────────────────────

def test_session_cookie_string_becomes_session_cookies():
    session = W.build_session({"session_cookie": "sessionid=abc; csrftoken=def"})

    assert session.cookies.get("sessionid") == "abc"
    assert session.cookies.get("csrftoken") == "def"


def test_session_cookie_placeholder_is_expanded(monkeypatch):
    """config.yaml ships ``${AAVSO_SESSION_COOKIE}`` and is not pre-expanded."""
    monkeypatch.setenv("AAVSO_SESSION_COOKIE", "sessionid=abc; csrftoken=def")

    session = W.build_session({"session_cookie": "${AAVSO_SESSION_COOKIE}"})

    assert session.cookies.get("sessionid") == "abc"
    assert session.cookies.get("csrftoken") == "def"


def test_unset_session_cookie_placeholder_sets_no_cookies(monkeypatch):
    monkeypatch.delenv("AAVSO_SESSION_COOKIE", raising=False)

    session = W.build_session({"session_cookie": "${AAVSO_SESSION_COOKIE}"})

    assert len(session.cookies) == 0


def test_imported_cookie_is_scoped_to_the_app_host_over_https():
    """The session follows Auth0 across hosts; the app cookie must not go too."""
    session = W.build_session({"session_cookie": "sessionid=abc"})

    cookie = next(c for c in session.cookies if c.name == "sessionid")
    assert cookie.domain == "apps.aavso.org"
    assert cookie.secure is True
    assert session.cookies.get_dict(domain="auth.aavso.org") == {}


def test_cookie_uses_webobs_2_host_with_a_legacy_override():
    session = W.build_session({
        "session_cookie": "sessionid=abc",
        "submit_url": "https://www.aavso.org/apps/webobs/submit/",
    })

    assert session.cookies.get_dict(domain="apps.aavso.org") == {"sessionid": "abc"}
    assert session.cookies.get_dict(domain="www.aavso.org") == {}


def test_both_submitters_point_at_webobs_2():
    parsed = urlparse(W.SUBMIT_URL)
    assert parsed.hostname == "apps.aavso.org"
    assert A._WEBOBS_URL == W.SUBMIT_URL
    assert DP._WEBOBS_URL == W.SUBMIT_URL


def test_cloud_batch_delegates_to_the_webobs_2_transport(monkeypatch):
    seen = {}

    def fake_submit(text, filename, cfg=None, **kwargs):
        seen["filename"] = filename
        seen["cfg"] = cfg
        return W.Result("accepted", accepted=4, message="accepted=4")

    monkeypatch.setattr(W, "submit", fake_submit)

    status, accepted, rejected, message, response_path = DP._post_batch(
        "HEADER\nrow\n", "observer", "hunter2", W.SUBMIT_URL,
        {"chart_id": "X42585HPK", "session_cookie": "s=1"})

    assert (status, accepted, rejected) == ("accepted", 4, 0)
    assert seen["filename"].endswith(".txt")
    assert seen["cfg"]["username"] == "observer"
    assert seen["cfg"]["session_cookie"] == "s=1"


def test_cloud_batch_without_credentials_is_skipped():
    status, accepted, rejected, message, response_path = DP._post_batch(
        "HEADER\nrow\n", "", "", "")

    assert status == "skipped"
    assert response_path is None
    assert "credentials" in message


def test_standalone_node_with_a_cookie_but_no_password_uploads(tmp_path, monkeypatch):
    """Cookie-only sign-in is the network's route; it must not be skipped."""
    seen = {}

    def fake_submit(text, filename, cfg=None, **kwargs):
        seen["cfg"] = cfg
        return W.Result("accepted", accepted=1, message="accepted=1")

    monkeypatch.setattr(W, "submit", fake_submit)

    result = A.submit(
        {"target_name": "SS Cyg", "hjd": 2460000.500000, "bjd": 2460000.500800,
         "magnitude": 11.2, "uncertainty": 0.05, "quality_flag": "good"},
        {"aavso": {"observer_code": "EGBA", "session_cookie": "sessionid=abc",
                   "audit_dir": str(tmp_path)},
         "cloud": {"enabled": False}},
    )

    assert result["status"] == "accepted"
    assert seen["cfg"]["session_cookie"] == "sessionid=abc"


def test_node_live_submission_uses_webobs_2_with_a_legacy_override(tmp_path, monkeypatch):
    session = FakeSession([
        FakeResponse(LOGIN_PAGE, url="https://apps.aavso.org/v2/accounts/login/"),
        FakeResponse(UPLOAD_PAGE), FakeResponse(UPLOAD_PAGE),
        FakeResponse(PREVIEW_PAGE), FakeResponse(SUCCESS),
    ])
    monkeypatch.setattr(W, "build_session", lambda cfg: session)

    result = A.submit(
        {"target_name": "SS Cyg", "hjd": 2460000.500000, "bjd": 2460000.500800,
         "magnitude": 11.2, "uncertainty": 0.05, "quality_flag": "good"},
        {"cloud": {"enabled": True}, "aavso": {
            "observer_code": "TEST", "username": "observer", "password": "test-password",
            "submit_from_node": True, "dry_run": False, "submit_poor_quality": False,
            "submit_url": "https://www.aavso.org/apps/webobs/submit/",
            "audit_dir": str(tmp_path),
        }},
    )

    assert result["status"] == "accepted"
    assert session.calls[0] == ("GET", SUBMIT, None, None)
    login, upload, confirm = _posts(session)
    assert login == (
        "POST", "https://apps.aavso.org/v2/accounts/login/",
        [("csrfmiddlewaretoken", "csrf-1"), ("username", "observer"),
         ("password", "test-password")], None,
    )
    assert upload[:3] == (
        "POST", "https://apps.aavso.org/v2/data/submit/photometry/upload/",
        [("csrfmiddlewaretoken", "tok-123"), ("obstype", "CCD")],
    )
    filename, body, content_type = upload[3]["datafile"]
    assert filename.endswith(".txt")
    assert "#OBSCODE=TEST\n" in body
    assert "SS Cyg,2460000.500000," in body
    assert content_type == "text/plain"
    assert confirm == (
        "POST", "https://apps.aavso.org/v2/data/submit/photometry/confirm/",
        [("submission_id", "42")], None,
    )


def test_node_writes_the_raw_response_beside_the_submission(tmp_path, monkeypatch):
    monkeypatch.setattr(W, "submit", lambda *a, **k: W.Result(
        "accepted", accepted=1, message="accepted=1",
        http_status=200, response_text="Thanks! 1 observation"))

    response_path = tmp_path / "obs_response.txt"
    result = A._post_to_webobs(
        "HEADER\nrow\n", "observer", "hunter2", W.SUBMIT_URL,
        str(tmp_path / "obs.txt"), str(response_path))

    assert result["status"] == "accepted"
    assert result["accepted"] == 1
    assert response_path.read_text() == "Thanks! 1 observation"


def test_session_cookie_is_passed_through_to_the_transport(tmp_path, monkeypatch):
    seen = {}

    def fake_submit(text, filename, cfg=None, **kwargs):
        seen["cfg"] = cfg
        return W.Result("accepted", accepted=1, message="accepted=1")

    monkeypatch.setattr(W, "submit", fake_submit)

    A._post_to_webobs(
        "HEADER\nrow\n", "", "", W.SUBMIT_URL,
        str(tmp_path / "obs.txt"), str(tmp_path / "obs_response.txt"),
        {"session_cookie": "sessionid=abc"})

    assert seen["cfg"]["session_cookie"] == "sessionid=abc"


def test_every_form_post_names_the_page_it_came_from():
    """WebObs 2.0 rejects an HTTPS form post with no Referer (403)."""
    session = FakeSession([FakeResponse(UPLOAD_PAGE), FakeResponse(SUCCESS)])
    W.submit("HEADER\nrow\n", "batch.txt", {"session_cookie": "s=1"}, session=session)
    assert session.post_headers and all(h.get("Referer") for h in session.post_headers)


def test_a_refused_password_is_not_sent_again():
    """Repeating a wrong password every batch could lock the AAVSO account."""
    login = ('<form method="post" action="/u/login"><input name="username">'
             '<input type="password" name="password"><button>Continue</button></form>')
    url = "https://auth.aavso.org/u/login"
    session = FakeSession([FakeResponse(login, url=url),
                           FakeResponse(login, status_code=400, url=url)])
    result = W.submit("HEADER\nrow\n", "batch.txt",
                      {"username": "u", "password": "wrong"}, session=session)
    assert result.status == "error" and len(_posts(session)) == 1


# ── the real WebObs 2.0 pages (seen 2026-12-21) ────────────────────────────────

_FORM = """<form method="post" enctype="multipart/form-data">
<input type="hidden" name="csrfmiddlewaretoken" value="tok-9">
<select name="_obscount"><option value="1">Manual (best for single observations)</option>
<option value="2">File (best for multiple observations)</option></select>
<select name="obstype"><option value="1">Visual</option><option value="2">CCD</option></select>
<label>Magnitude Error</label><input type="number" name="uncertainty">
<input type="checkbox" name="commentcode" value="B">
<input type="file" name="obsfile">
<input type="submit" name="continue" value="Continue">
<input type="button" name="back" value="Back">
<input type="submit" name="submit" value="Submit and Return">
<input type="submit" name="submit" value="Submit"></form>"""
BLANK = f"<html><title>Submit Data</title>{_FORM}</html>"
REAL_PREVIEW = f"""<html><script>const e = 'error';</script><h3>Submission Preview</h3>
<span id="message">Please review your submission below. You may toggle error bounds.</span>
<div style="display: none">including errors in your data</div>{_FORM}</html>"""
DOC = ("#TYPE=Extended\n#OBSTYPE=CCD\n#DATE=HJD\n"
       "SS Cyg,2461395.603849,10.976\nRX And,2461396.581307,11.706\n")
EXPECTED = [W.Expected("SS Cyg", 2461395.604352, 10.976),
            W.Expected("RX And", 2461396.579, 11.706)]


def _listing(*rows):
    body = "".join(f"<tr><td></td><td>{n}</td><td>{jd}</td><td>d</td><td>{m}</td></tr>"
                   for n, jd, m in rows) or "<tr><td>No Observations Found</td></tr>"
    return FakeResponse(f"<table><tr><th>#</th></tr>{body}</table>")


SS, RX = ("SS Cyg", "2461395.6044", "10.976"), ("RX And", "2461396.5790", "11.706")


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    monkeypatch.setattr(W.time, "sleep", lambda s: None)


def _submit(*pages, **kw):
    session = FakeSession(pages)
    return W.submit(DOC, "b.txt", {"session_cookie": "s=1"}, session=session, **kw), session


def test_the_preview_at_the_upload_address_is_submitted_like_a_browser():
    result, session = _submit(FakeResponse(BLANK), FakeResponse(REAL_PREVIEW),
                              FakeResponse(SUCCESS))
    assert result.status == "accepted"
    upload, confirm = _posts(session)
    assert ("continue", "Continue") in upload[2]
    assert not any(k in ("submit", "commentcode") for k, _ in upload[2])
    assert ("_obscount", "2") in upload[2] and ("obstype", "2") in upload[2]
    assert [v for k, v in confirm[2] if k in ("submit", "continue")] == ["Submit"]
    assert confirm[3]["obsfile"][:2] == ("", "")


def test_a_preview_is_not_called_a_rejection():
    result = W._classify(FakeResponse(REAL_PREVIEW))
    assert result.status == "error" and "preview" in result.message


def test_a_rejection_carries_aavsos_own_words():
    page = BLANK.replace("<html>", '<html><ul class="errorlist"><li>Unknown star</li></ul>')
    result = W._classify(FakeResponse(page))
    assert result.status == "rejected" and "Unknown star" in result.message


def test_a_redrawn_blank_form_is_unconfirmed_not_rejected():
    result, _ = _submit(FakeResponse(BLANK), FakeResponse(REAL_PREVIEW), FakeResponse(BLANK))
    assert result.status == "unconfirmed"


def test_the_archive_decides_what_was_delivered():
    result, _ = _submit(FakeResponse(BLANK), _listing(), _listing(),
                        FakeResponse(REAL_PREVIEW), FakeResponse(BLANK),
                        _listing(SS), _listing(RX), expected=EXPECTED)
    assert (result.status, result.accepted, result.delivered) == ("accepted", 2, [True, True])


def test_observations_already_there_are_not_sent_again():
    result, session = _submit(FakeResponse(BLANK), _listing(SS), _listing(RX),
                              expected=EXPECTED)
    assert result.status == "accepted" and not _posts(session)

    result, session = _submit(FakeResponse(BLANK), _listing(SS), _listing(),
                              FakeResponse(REAL_PREVIEW), FakeResponse(BLANK),
                              _listing(SS), _listing(RX), expected=EXPECTED)
    sent = _posts(session)[0][3]["obsfile"][1]
    assert "RX And" in sent and "SS Cyg" not in sent
    assert result.delivered == [True, True]


def test_nothing_new_in_the_archive_is_unconfirmed():
    checks = [_listing(SS), _listing()] * W._VERIFY_ATTEMPTS
    result, _ = _submit(FakeResponse(BLANK), _listing(SS), _listing(),
                        FakeResponse(REAL_PREVIEW), FakeResponse(BLANK), *checks,
                        expected=EXPECTED)
    assert result.status == "unconfirmed" and result.delivered == [True, False]


def test_nothing_is_sent_when_the_archive_cannot_be_read():
    check = FakeResponse("Human Verification", status_code=405)
    check.headers = {"x-amzn-waf-action": "captcha"}
    result, session = _submit(FakeResponse(BLANK), check, expected=EXPECTED)
    assert result.status == "error" and not _posts(session)


def test_a_different_magnitude_or_time_is_another_observation():
    session = FakeSession([_listing(("SS Cyg", "2461395.6044", "10.990"),
                                    ("SS Cyg", "2461395.6100", "10.976"))])
    assert W._in_archive(session, SUBMIT, EXPECTED[:1], 5) == [False]
