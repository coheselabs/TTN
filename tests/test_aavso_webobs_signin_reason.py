"""WebObs 2.0 sign-in against the page shapes AAVSO served on 2026-12-21.

Walked without credentials from the box that night:

1. GET /v2/data/submit/photometry/ -> 302 /v2/accounts/login/ -> 302
   /v2/accounts/auth0/login/, a "Please wait while you are redirected" page
   whose only form is a CSRF token and a Continue button that JavaScript
   submits.
2. POST of that form -> 302 auth.aavso.org/authorize -> 302 /u/login, the
   Auth0 Universal Login page with email and password on one form (state,
   username, password, action=default). No captcha widget was rendered; the
   word "captcha" appears only in Auth0's bundled script.

The node parsed both pages and filled them correctly, so these tests pin that
shape and check that a failed sign-in now says where it stopped.
"""

from src import aavso_webobs as W
from src import dashboard as dash
from tests.test_aavso_webobs import FakeResponse, FakeSession, UPLOAD_PAGE, SUCCESS

REDIRECT_URL = ("https://apps.aavso.org/v2/accounts/auth0/login/"
                "?next=%2Fv2%2Fdata%2Fsubmit%2Fphotometry%2F")
AUTH0_URL = "https://auth.aavso.org/u/login?state=abc"

REDIRECT_PAGE = """<html><body>
<div><h6>Please wait while you are redirected</h6>
<form method="POST" class="mt-8" id="oauth2Form">
  <input type="hidden" name="csrfmiddlewaretoken" value="csrf-live">
  <div><button type="submit">Continue</button></div>
</form></div>
<script>document.getElementById("oauth2Form").submit();</script>
</body></html>"""

AUTH0_PAGE = """<html><head><script>var q="recaptcha_v2",R="hcaptcha";
/* ulp-captcha code shipped on every Auth0 page */</script></head><body>
<form class="c2a" data-form-primary="true" method="POST">
  <input type="hidden" name="state" value="abc"/>
  <input inputMode="email" id="username" type="text" name="username" value=""/>
  <input id="password" type="password" name="password"/>
  <button type="button" aria-label="Show password" data-action="toggle"></button>
  <button type="submit" value="default" name="action">Continue</button>
</form></body></html>"""

AUTH0_PAGE_WITH_CAPTCHA = AUTH0_PAGE.replace(
    "<button type=\"submit\"", '<div data-captcha-provider="auth0_v2" '
    'data-captcha-sitekey="0x123"></div><button type="submit"')

CFG = {"username": "observer@example.org", "password": "not-a-real-password"}


def _chain(*after_password):
    return FakeSession([
        FakeResponse(REDIRECT_PAGE, url=REDIRECT_URL),
        FakeResponse(AUTH0_PAGE, url=AUTH0_URL),
        *after_password,
    ])


def test_live_page_shapes_are_parsed_and_filled():
    session = _chain(FakeResponse(UPLOAD_PAGE),
                     FakeResponse(UPLOAD_PAGE),
                     FakeResponse(SUCCESS))
    result = W.submit("HEADER\nrow\n", "batch.txt", CFG, session=session)
    assert result.status == "accepted"
    posts = [c for c in session.calls if c[0] == "POST"]
    assert posts[0][1] == REDIRECT_URL
    assert ("csrfmiddlewaretoken", "csrf-live") in posts[0][2]
    assert posts[1][1] == AUTH0_URL
    assert ("state", "abc") in posts[1][2]
    assert ("username", "observer@example.org") in posts[1][2]
    assert ("password", "not-a-real-password") in posts[1][2]
    assert ("action", "default") in posts[1][2]


def test_login_form_shown_again_is_named_in_the_reason():
    session = _chain(FakeResponse(AUTH0_PAGE, status_code=400, url=AUTH0_URL))
    result = W.submit("HEADER\nrow\n", "batch.txt", CFG, session=session)
    assert result.status == "error"
    assert "did not complete" in result.message
    assert "auth.aavso.org/u/login was shown again" in result.message
    assert "state=" not in result.message          # never echo the Auth0 state
    assert len([c for c in session.calls if c[0] == "POST"]) == 2


def test_captcha_widget_is_named_but_bundled_captcha_code_is_not():
    assert not W._page_shows_captcha(FakeResponse(AUTH0_PAGE, url=AUTH0_URL))
    session = _chain(FakeResponse(AUTH0_PAGE_WITH_CAPTCHA, status_code=400,
                                  url=AUTH0_URL))
    result = W.submit("HEADER\nrow\n", "batch.txt", CFG, session=session)
    assert "asked for a captcha" in result.message


def test_page_with_no_form_is_named():
    session = _chain(FakeResponse("<html><p>Verify your identity</p></html>",
                                  url="https://auth.aavso.org/u/mfa-otp-challenge?state=z"))
    result = W.submit("HEADER\nrow\n", "batch.txt", CFG, session=session)
    assert "auth.aavso.org/u/mfa-otp-challenge offered no form" in result.message
    assert "state=" not in result.message


def test_tool_result_carries_the_sign_in_reason():
    out = dash._aavso_public_result({
        "status": "error",
        "message": ("WebObs 2.0 sign-in did not complete (Auth0 may require a "
                     "browser challenge) — set aavso.session_cookie from a "
                     "signed-in browser: the sign-in form at auth.aavso.org/u/login "
                     "was shown again after the password was sent"),
    })
    assert out["message"].startswith("AAVSO submission failed; see NodeAgent log: ")
    assert "sign-in did not complete" in out["message"]
    assert "auth.aavso.org/u/login" in out["message"]


def test_tool_result_does_not_repeat_exception_text():
    out = dash._aavso_public_result({
        "status": "error", "message": "connection error: /Users/someone/secret path"})
    assert out["message"] == "AAVSO submission failed; see NodeAgent log: connection error"
    out = dash._aavso_public_result({"status": "error", "message": "odd internal detail"})
    assert out["message"] == "AAVSO submission failed; see NodeAgent log"
