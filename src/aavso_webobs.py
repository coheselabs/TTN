#!/usr/bin/env python3
"""WebObs 2.0 upload transport for AAVSO photometry.

AAVSO retired WebObs 1.0 on 2025-06-06.  The old form endpoint
(``www.aavso.org/apps/webobs/submit/``) now answers 403 from the WAF in front
of it, so every submission the node and the cloud made through it failed.
WebObs 2.0 (``apps.aavso.org/v2/data/submit/photometry/``) is an authenticated
web application.  Its documented API is read-only — ``GET`` and ``DELETE`` on
``/v2/api/observations/photometry/`` — so the only way to file an observation
programmatically is to drive the same multipart upload the browser does.

Nothing about that form is published, so no field name is hard-coded here.
The module fetches the submission page, finds the form that carries the file
input, and posts the Extended Format document back to that form's own action
with that form's own hidden fields (CSRF token and friends).  The preview page
that follows is confirmed the same way, through the form it renders.

Sign-in is Auth0.  Two routes are supported:

* ``aavso.session_cookie`` (or ``AAVSO_SESSION_COOKIE``) — the cookie string
  from a browser that is already signed in.  This is the durable route, and
  it is what the network uses.
* ``aavso.username`` / ``aavso.password`` — the login form is filled and
  submitted.  Auth0 can interpose a challenge this module cannot answer; that
  path fails closed with an explicit message rather than pretending to submit.

Config keys under ``aavso``::

    submit_url       submission page override (retired WebObs 1.0 URL uses SUBMIT_URL)
    session_cookie   "name=value; name2=value2" from a signed-in browser
    username         fallback sign-in username
    password         fallback sign-in password
    auto_confirm     confirm the preview page (default: true)
    timeout_seconds  per-request timeout (default: 60)

Public API::

    from src.aavso_webobs import submit
    result = submit(text, "batch.txt", aavso_cfg)
    result.status, result.accepted, result.rejected, result.message
"""

import logging
import re
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlsplit

from src.shared_models import expand_env

logger = logging.getLogger("aavso_webobs")

# WebObs 2.0 photometry submission page.  The Auth0-protected page redirects
# to /v2/accounts/login/ when the session is missing or has expired.
SUBMIT_URL = "https://apps.aavso.org/v2/data/submit/photometry/"
_LEGACY_SUBMIT_HOSTS = {"aavso.org", "www.aavso.org"}
_LEGACY_SUBMIT_PATH = "/apps/webobs/submit"

# A response is a sign-in page when it came from one of these paths, or when it
# renders a password field and no file field.
_LOGIN_URL_MARKERS = ("/accounts/login", "/accounts/auth0", "/authorize", "/u/login")

# AAVSO's own wording on success: "Thanks! N observation(s) were uploaded
# successfully."  A count alone is not enough: the preview page says "Review N
# observations before submitting", and reading that as an acceptance would mark
# a batch submitted while nothing reached the archive.
_COUNT_RE = re.compile(r"(\d+)\s+observations?\b", re.IGNORECASE)
_SUCCESS_PHRASE_RE = re.compile(
    r"(uploaded successfully|submitted successfully|successfully uploaded|"
    r"successfully submitted|have been submitted|has been submitted|"
    r"were uploaded|were submitted|are now in the archive)",
    re.IGNORECASE,
)
# The page shown after "Continue": the observations are listed, nothing is sent
# until "Submit" is pressed. It is the upload page itself, at the same address
# and with the same form, so only its wording and buttons tell them apart.
_PREVIEW_RE = re.compile(r"submission preview|review your submission",
                         re.IGNORECASE)
_CONTINUE_LABEL_RE = re.compile(r"\b(continue|preview|next)\b", re.IGNORECASE)
_MESSAGE_CLASS_RE = re.compile(
    r"(errorlist|invalid-feedback|alert-danger|alert-error|text-danger|"
    r"messages?\b)", re.IGNORECASE)

# The signed-in account's own observations, as the archive holds them.
_MY_OBSERVATIONS_PATH = "/v2/data/search/user/"
# The site's default page size. Asking for more is answered with a human check,
# which is AAVSO's to set and not ours to get around.
_LIST_PAGE_SIZE = 25
_LIST_MAX_PAGES = 20
_LIST_PAUSE_S = 1.0
_VERIFY_ATTEMPTS = 3
_VERIFY_WAIT_S = 5.0

_ERROR_RE = re.compile(r"\b(error|errors|reject|rejected|invalid|fail|failed)\b",
                       re.IGNORECASE)

_CONFIRM_LABEL_RE = re.compile(r"\b(submit|confirm|upload|preview)\b",
                               re.IGNORECASE)
_CANCEL_LABEL_RE = re.compile(r"\b(cancel|back|reset|clear|delete)\b",
                              re.IGNORECASE)

_USER_FIELD_RE = re.compile(r"^(username|user|email|login|logon)$", re.IGNORECASE)
_PASSWORD_FIELD_RE = re.compile(r"^(password|passwd|pass|pwd)$", re.IGNORECASE)

# Auth0's redirect dance is a handful of hops; more than this means a challenge
# page the module cannot answer.
_MAX_LOGIN_HOPS = 6


# ── Result ─────────────────────────────────────────────────────────────────────

@dataclass
class Result:
    """Outcome of one upload attempt."""

    # "accepted" | "rejected" | "error" | "unconfirmed" (Submit was pressed but
    # nothing shows the archive took it)
    status: str
    accepted: int = 0
    rejected: int = 0
    message: str = ""
    http_status: Optional[int] = None
    response_text: str = ""
    content_type: str = ""
    # One flag per ``expected`` observation: is it in the archive? None when
    # the caller gave nothing to check.
    delivered: Optional[List[bool]] = None


@dataclass
class Expected:
    """One observation to look for in the account's own AAVSO list.

    ``jd`` is the geocentric Julian date AAVSO lists, not the HJD in the file.
    """

    name: str
    jd: float
    magnitude: float
    tolerance_days: float = 0.0003


# ── HTML form discovery ────────────────────────────────────────────────────────

@dataclass
class Form:
    """One <form> on a page: where it posts and what it carries."""

    action: str
    method: str = "post"
    fields: List[Tuple[str, str]] = field(default_factory=list)
    text_fields: List[str] = field(default_factory=list)
    labels: List[str] = field(default_factory=list)
    has_file: bool = False
    file_field: Optional[str] = None
    has_password: bool = False
    # Named submit buttons. A browser sends only the one that was pressed.
    buttons: List[Tuple[str, str]] = field(default_factory=list)
    # Select name -> [(option value, option text)].
    options: Dict[str, List[Tuple[str, str]]] = field(default_factory=dict)

    def payload(self, press: Tuple[str, str] = None) -> List[Tuple[str, str]]:
        """The form's fields as requests-style (name, value) pairs.

        ``press`` names the button to click. Without it every named button is
        sent, which the sign-in pages accept.
        """
        return self.fields + ([press] if press else self.buttons)

    def button(self, pattern) -> Optional[Tuple[str, str]]:
        """The first named button whose caption matches ``pattern``."""
        return next((b for b in self.buttons if pattern.search(b[1])), None)


class _FormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: List[Form] = []
        self._form: Optional[Form] = None
        self._button_text: Optional[List[str]] = None
        self._select: Optional[str] = None
        self._selected: Optional[str] = None
        self._option: Optional[List[str]] = None

    def _end_option(self) -> None:
        if self._option is not None and self._form is not None and self._select:
            value, text = self._option[0], "".join(self._option[1:]).strip()
            self._form.options[self._select].append((value, text))
        self._option = None

    def handle_starttag(self, tag: str, attrs) -> None:
        a = {k.lower(): (v if v is not None else "") for k, v in attrs}
        if tag == "form":
            self._form = Form(
                action=a.get("action", ""),
                method=(a.get("method") or "post").lower(),
            )
            self.forms.append(self._form)
            return
        if self._form is None:
            return

        if tag == "input":
            itype = (a.get("type") or "text").lower()
            name = a.get("name")
            if itype == "file":
                self._form.has_file = True
                if name:
                    self._form.file_field = name
            elif itype == "password":
                self._form.has_password = True
                if name:
                    self._form.fields.append((name, ""))
                    self._form.text_fields.append(name)
            elif itype in ("submit", "image"):
                if name:
                    self._form.buttons.append((name, a.get("value", "")))
                self._form.labels.append(a.get("value", ""))
            elif itype == "button":
                self._form.labels.append(a.get("value", ""))
            elif itype in ("checkbox", "radio"):
                # Browsers leave an unticked box out of the request.
                if name and "checked" in a:
                    self._form.fields.append((name, a.get("value") or "on"))
            elif name:
                self._form.fields.append((name, a.get("value", "")))
                if itype in ("", "text", "email", "tel"):
                    self._form.text_fields.append(name)
        elif tag == "button":
            self._button_text = []
            if a.get("name"):
                self._form.buttons.append((a["name"], a.get("value", "")))
        elif tag == "select" and a.get("name"):
            self._select, self._selected = a["name"], None
            self._form.options[self._select] = []
        elif tag == "option" and self._select:
            self._end_option()
            self._option = [a.get("value", "")]
            if "selected" in a:
                self._selected = a.get("value", "")
        elif tag == "textarea" and a.get("name"):
            self._form.fields.append((a["name"], ""))

    def handle_data(self, data: str) -> None:
        if self._button_text is not None:
            self._button_text.append(data)
        if self._option is not None:
            self._option.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "button" and self._button_text is not None:
            if self._form is not None:
                self._form.labels.append(" ".join(self._button_text).strip())
            self._button_text = None
        elif tag == "option":
            self._end_option()
        elif tag == "select" and self._select:
            self._end_option()
            options = self._form.options[self._select] if self._form else []
            value = self._selected
            if value is None and options:
                value = options[0][0]
            if self._form is not None and value is not None:
                self._form.fields.append((self._select, value))
            self._select = None
        elif tag == "form":
            self._form = None
            self._button_text = None


def parse_forms(html: str, base_url: str = "") -> List[Form]:
    """Every <form> in ``html``, with actions resolved against ``base_url``."""
    parser = _FormParser()
    try:
        parser.feed(html or "")
        parser.close()
    except Exception as exc:  # malformed markup must not abort a submission
        logger.warning("Could not fully parse a WebObs page: %s", exc)
    for form in parser.forms:
        form.action = urljoin(base_url or "", form.action) or base_url
    return parser.forms


def _find_upload_form(forms: Sequence[Form]) -> Optional[Form]:
    for form in forms:
        if form.has_file and form.file_field:
            return form
    return None


def _find_login_form(forms: Sequence[Form]) -> Optional[Form]:
    """The form that takes credentials, else the one that continues to Auth0."""
    for form in forms:
        if form.has_password:
            return form
    for form in forms:
        if form.fields and not form.has_file:
            return form
    return None


def _host(url: str) -> str:
    try:
        return urlsplit(url or "").netloc.lower()
    except ValueError:
        return ""


def _same_action(a: str, b: str) -> bool:
    try:
        return urlsplit(a).path.rstrip("/") == urlsplit(b).path.rstrip("/")
    except ValueError:
        return a == b


def _find_confirm_form(forms: Sequence[Form],
                       exclude_action: str = "") -> Optional[Form]:
    """The preview page's "submit these observations" form, if it has one."""
    for form in forms:
        if form.has_file or form.has_password or form.method != "post":
            continue
        if not form.fields:
            continue
        if exclude_action and _same_action(form.action, exclude_action):
            continue
        labels = " ".join(form.labels)
        if _CONFIRM_LABEL_RE.search(labels) and not _CANCEL_LABEL_RE.search(labels):
            return form
    return None


def _find_preview_submit(text: str, forms: Sequence[Form]
                         ) -> Optional[Tuple[Form, Tuple[str, str]]]:
    """WebObs 2.0's preview page: its form and the button that submits it.

    The form still has a file field and posts to the upload address, so
    ``_find_confirm_form`` cannot see it.
    """
    if not _PREVIEW_RE.search(_visible_text(text)):
        return None
    for form in forms:
        if form.has_password or form.method != "post":
            continue
        # "Submit" before "Submit and Return".
        button = (form.button(re.compile(r"^\s*submit\s*$", re.IGNORECASE))
                  or form.button(re.compile(r"^\s*submit\b", re.IGNORECASE)))
        if button:
            return form, button
    return None


def _set_option(data: List[Tuple[str, str]], form: Form, name: str,
                wanted: str) -> List[Tuple[str, str]]:
    """Choose the option whose text starts with ``wanted``, if there is one."""
    for value, text in form.options.get(name, []):
        if text.lower().startswith(wanted.lower()):
            return [(k, value if k == name else v) for k, v in data]
    return data


def _file_mode(data: List[Tuple[str, str]], form: Form,
               document: str) -> List[Tuple[str, str]]:
    """Set the page's "File" mode and the observation type the file declares."""
    data = _set_option(data, form, "_obscount", "File")
    match = re.search(r"^#OBSTYPE=(\w+)", document, re.MULTILINE | re.IGNORECASE)
    return _set_option(data, form, "obstype", match.group(1)) if match else data


# ── Reading a page ─────────────────────────────────────────────────────────────

_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
              "meta", "source", "track", "wbr"}


class _TextParser(HTMLParser):
    """Text a reader would see, the page's own messages, and table rows."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.text: List[str] = []
        self.messages: List[str] = []
        self.rows: List[List[str]] = []
        self._stack: List[Tuple[str, bool, bool]] = []   # tag, hidden, message
        self._cell: Optional[List[str]] = None

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in _VOID_TAGS:
            return
        a = {k.lower(): (v or "") for k, v in attrs}
        hidden, message = self._stack[-1][1:] if self._stack else (False, False)
        style = a.get("style", "").replace(" ", "").lower()
        hidden = (hidden or tag in ("script", "style", "template", "title")
                  or "display:none" in style)
        if not message and _MESSAGE_CLASS_RE.search(a.get("class", "")):
            message = True
            self.messages.append("")
        self._stack.append((tag, hidden, message))
        if tag == "tr":
            self.rows.append([])
        elif tag == "td":
            self._cell = []

    def handle_data(self, data: str) -> None:
        hidden, message = self._stack[-1][1:] if self._stack else (False, False)
        if hidden:
            return
        self.text.append(data)
        if message:
            self.messages[-1] += " " + data
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "td" and self._cell is not None:
            if self.rows:
                self.rows[-1].append(" ".join("".join(self._cell).split()))
            self._cell = None
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                del self._stack[i:]
                break


def _read(html: str) -> _TextParser:
    parser = _TextParser()
    try:
        parser.feed(html or "")
        parser.close()
    except Exception as exc:
        logger.warning("Could not fully read a WebObs page: %s", exc)
    return parser


def _visible_text(html: str) -> str:
    return " ".join(" ".join(_read(html).text).split())


def _page_messages(html: str) -> str:
    """What the page itself says went wrong, or ""."""
    seen = []
    for message in _read(html).messages:
        message = " ".join(message.split())
        if message and message not in seen:
            seen.append(message)
    return "; ".join(seen)[:400]


# ── What the archive already holds ─────────────────────────────────────────────

def _my_observations(session, url: str, name: str, jd_min: float, jd_max: float,
                     timeout: float) -> Optional[List[Tuple[float, float]]]:
    """(JD, magnitude) of the account's observations of one star, or None when
    the list could not be read."""
    found: List[Tuple[float, float]] = []
    for page_no in range(1, _LIST_MAX_PAGES + 1):
        params = {"target": name, "start_date": f"{jd_min:.4f}",
                  "end_date": f"{jd_max:.4f}", "submit": "Search"}
        if page_no > 1:
            params["page"] = str(page_no)
            time.sleep(_LIST_PAUSE_S)
        page = session.get(urljoin(url, _MY_OBSERVATIONS_PATH), params=params,
                           timeout=timeout, allow_redirects=True)
        text = getattr(page, "text", "") or ""
        if _human_check(page):
            logger.warning("AAVSO asked for a human check on the observation list")
            return None
        if _needs_sign_in(page) or (getattr(page, "status_code", 200) or 200) >= 400:
            return None
        rows = [r for r in _read(text).rows if r]
        if not rows:
            return None                  # not the list page as we know it
        if any("no observations found" in " ".join(r).lower() for r in rows):
            return found
        for cells in rows:
            try:                         # tick box, target, JD, UTC, magnitude …
                found.append((float(cells[2]), float(cells[4].lstrip("<"))))
            except (IndexError, ValueError):
                return None
        if len(rows) < _LIST_PAGE_SIZE:
            return found
    return None


def _in_archive(session, url: str, expected: Sequence[Expected],
                timeout: float) -> Optional[List[bool]]:
    """Which of ``expected`` the account already has, or None if unreadable."""
    flags = [False] * len(expected)
    by_name: Dict[str, List[int]] = {}
    for i, obs in enumerate(expected):
        by_name.setdefault(obs.name, []).append(i)
    for n, (name, indexes) in enumerate(by_name.items()):
        if n:
            time.sleep(_LIST_PAUSE_S)
        jds = [expected[i].jd for i in indexes]
        listed = _my_observations(session, url, name, min(jds) - 0.02,
                                  max(jds) + 0.02, timeout)
        if listed is None:
            return None
        for i in indexes:
            obs = expected[i]
            near = [entry for entry in listed
                    if abs(entry[0] - obs.jd) <= obs.tolerance_days
                    and abs(entry[1] - obs.magnitude) < 0.0015]
            if near:
                # One listed observation accounts for one of ours.
                listed.remove(min(near, key=lambda e: abs(e[0] - obs.jd)))
                flags[i] = True
    return flags


def _without_rows(text: str, skip: Sequence[bool]) -> str:
    """The document less the data rows flagged in ``skip`` (in file order)."""
    out, i = [], 0
    for line in text.splitlines():
        if line.strip() and not line.startswith("#"):
            i += 1
            if skip[i - 1]:
                continue
        out.append(line)
    return "\n".join(out) + "\n"


# ── Sign-in state ──────────────────────────────────────────────────────────────

def submission_url(aavso_cfg: dict) -> str:
    """Use WebObs 2.0 even if an existing config pins the retired AAVSO URL."""
    url = aavso_cfg.get("submit_url") or SUBMIT_URL
    parts = urlsplit(url)
    if (parts.scheme in ("http", "https") and parts.netloc.lower() in _LEGACY_SUBMIT_HOSTS
            and parts.path.rstrip("/") == _LEGACY_SUBMIT_PATH):
        return SUBMIT_URL
    return url


def resolve_aavso_credentials(aavso_cfg: dict = None) -> dict:
    """Return a copy of *aavso_cfg* with encrypted-store fallback credentials.

    Explicit values in *aavso_cfg* (including expanded env vars) always win.
    When neither a session cookie nor a username+password pair is present in
    *aavso_cfg*, any credentials saved through the in-app AAVSO sign-in
    (``src.credential_store``) are filled in. Never mutates *aavso_cfg*.
    """
    cfg = dict(aavso_cfg or {})
    username = str(expand_env(cfg.get("username")) or "").strip()
    password = str(expand_env(cfg.get("password")) or "").strip()
    cookie = str(expand_env(cfg.get("session_cookie")) or "").strip()
    if not cookie and not (username and password):
        try:
            from src import credential_store
            stored = credential_store.get_aavso_credentials()
        except Exception:
            stored = {}
        if stored:
            if not cookie and stored.get("session_cookie"):
                cfg["session_cookie"] = stored["session_cookie"]
            if not username and stored.get("username"):
                cfg["username"] = stored["username"]
            if not password and stored.get("password"):
                cfg["password"] = stored["password"]
    return cfg


def build_session(aavso_cfg: dict = None):
    """A requests.Session carrying the configured WebObs cookie, if any.

    The shipped config carries ``session_cookie: ${AAVSO_SESSION_COOKIE}`` and
    is loaded without expanding every value, so the reference is resolved here.
    A cookie copied from a browser belongs to the WebObs application host only:
    the same session follows Auth0 redirects through other login hosts, and a
    cookie with no domain would be sent to all of them.  It is scoped to the
    submission host and marked HTTPS-only for the same reason.
    """
    import requests

    cfg = resolve_aavso_credentials(aavso_cfg)
    session = requests.Session()
    session.headers.update({
        "User-Agent": "The Telescope Net Node (AAVSO WebObs 2.0 uploader)",
        "Accept": "text/html,application/xhtml+xml",
    })
    cookie = str(expand_env(cfg.get("session_cookie")) or "").strip()
    host = _host(submission_url(cfg))
    for part in cookie.split(";"):
        name, sep, value = part.partition("=")
        if sep and name.strip():
            session.cookies.set(name.strip(), value.strip(),
                                domain=host or None, secure=bool(host))
    return session


def _needs_sign_in(resp) -> bool:
    url = (getattr(resp, "url", "") or "").lower()
    if any(marker in url for marker in _LOGIN_URL_MARKERS):
        return True
    forms = parse_forms(getattr(resp, "text", "") or "", getattr(resp, "url", "") or "")
    return any(f.has_password for f in forms) and not any(f.has_file for f in forms)


def _fill(fields: List[Tuple[str, str]], names: Sequence[str],
          value: str) -> List[Tuple[str, str]]:
    """Replace the field named like ``names``; append if the form lacks one."""
    for index, (name, _) in enumerate(fields):
        if name in names:
            fields[index] = (name, value)
            return fields
    if names:
        fields.append((names[0], value))
    return fields


def _username_fields(form: Form) -> List[str]:
    for name in form.text_fields:
        if _USER_FIELD_RE.match(name):
            return [name]
    for name in form.text_fields:
        if re.search(r"user|email|login", name, re.IGNORECASE):
            return [name]
    return form.text_fields[:1]


def _password_fields(form: Form) -> List[str]:
    for name in form.text_fields:
        if _PASSWORD_FIELD_RE.match(name):
            return [name]
    return [n for n in form.text_fields if _PASSWORD_FIELD_RE.match(n)] or ["password"]


def _referer(page) -> dict:
    """The Referer a browser would send when posting a form on ``page``.

    WebObs 2.0 answers 403 to any HTTPS form post without one (its CSRF
    check), which stopped every sign-in at the first button.
    """
    url = getattr(page, "url", "") or ""
    return {"Referer": url} if url else {}


def _where(resp) -> str:
    """Host and path of a response, never its query (Auth0 state lives there)."""
    try:
        parts = urlsplit(getattr(resp, "url", "") or "")
        return f"{parts.netloc.lower()}{parts.path}" or "an unknown page"
    except ValueError:
        return "an unknown page"


def _page_shows_captcha(resp) -> bool:
    """A rendered captcha widget, not the captcha code Auth0 ships on every page."""
    text = getattr(resp, "text", "") or ""
    return bool(re.search(
        r"""data-captcha-sitekey\s*=|id=["']ulp-(recaptcha|hcaptcha|"""
        r"""friendly-captcha|arkose|auth0-v2-captcha)|class=["'][^"']*g-recaptcha""",
        text, re.IGNORECASE))


def _auth0_error_message(resp) -> str:
    """Visible server-side error banner on an Auth0 Universal Login page.

    Auth0 ships hidden client-side validation templates (``aria-error-check``)
    inside every page; this skips those and reads only rendered server error
    elements (``error-element-*``, ``prompt-alert``, ``ulp-input-error-message``).
    """
    text = getattr(resp, "text", "") or ""
    if not text:
        return ""
    pat = (
        r"""<[^>]*(?:id=["'](?:error-element-[^"']+|prompt-alert)["']|"""
        r"""class=["'][^"']*ulp-input-error-message[^"']*["'])[^>]*>(.*?)</(?:span|div|p)>"""
    )
    found: List[str] = []
    for match in re.finditer(pat, text, re.IGNORECASE | re.DOTALL):
        snippet = match.group(0)
        if "aria-error-check" in snippet.lower():
            continue
        plain = _visible_text(match.group(1)).strip()
        if plain and plain not in found:
            found.append(plain)
    return "; ".join(found)[:200]


def _sign_in(session, resp, username: str, password: str, timeout: float,
             app_url: str = SUBMIT_URL, stop: Optional[list] = None):
    """Walk the login pages, filling credentials where a form asks for them.

    Supports both single-page (email + password together) and two-step
    identifier-first (email page, then password page) Auth0 Universal Login.

    Returns the page that got us back into the application, or None when the
    chain stopped somewhere this module cannot answer (Auth0 challenge, MFA).
    When ``stop`` is a list, a sentence saying where and why it stopped is
    appended to it, so the failure can be reported without reading the log.
    """
    if stop is None:
        stop = []
    identifier_sent = False
    password_sent = False
    last = resp
    for _ in range(_MAX_LOGIN_HOPS):
        forms = parse_forms(getattr(resp, "text", "") or "",
                            getattr(resp, "url", "") or "")
        if forms and not any(f.has_password for f in forms) and any(
                f.has_file for f in forms):
            return resp                      # already back on the app
        form = _find_login_form(forms)
        if form is None:
            stop.append(f"the page at {_where(resp)} offered no form to continue")
            return None                      # a page with no way forward

        if form.has_password and password_sent:
            # refused; retrying could lock the account
            if _page_shows_captcha(resp):
                stop.append(f"the sign-in at {_where(resp)} asked for a captcha, "
                            "which only a person in a browser can answer")
            else:
                auth0_err = _auth0_error_message(resp)
                if auth0_err:
                    stop.append(
                        f"the sign-in form at {_where(resp)} was shown again "
                        f"after the password was sent ({auth0_err})"
                    )
                else:
                    stop.append(f"the sign-in form at {_where(resp)} was shown again "
                                "after the password was sent (refused credentials, "
                                "or a check this node cannot answer)")
            return None
        user_fields = _username_fields(form)
        if not form.has_password and user_fields and identifier_sent:
            if _page_shows_captcha(resp):
                stop.append(f"the sign-in at {_where(resp)} asked for a captcha, "
                            "which only a person in a browser can answer")
            else:
                auth0_err = _auth0_error_message(resp)
                detail = f" ({auth0_err})" if auth0_err else ""
                stop.append(
                    f"the sign-in form at {_where(resp)} was shown again "
                    f"after the username was sent{detail}"
                )
            return None
        data = form.payload()
        if form.has_password:
            password_sent = True
            if user_fields:
                data = _fill(data, user_fields, username)
            data = _fill(data, _password_fields(form), password)
        elif user_fields:
            # Two-step Auth0 identifier-first login: fill username/email first.
            identifier_sent = True
            data = _fill(data, user_fields, username)
        logger.info("AAVSO sign-in: POST %s", form.action)
        try:
            resp = session.post(form.action, data=data, timeout=timeout,
                                headers=_referer(resp), allow_redirects=True)
        except Exception as exc:
            stop.append(f"posting the sign-in form at {_where(last)} failed "
                        f"({type(exc).__name__})")
            raise
        last = resp
        status = getattr(resp, "status_code", None)
        if status is not None and status >= 400 and not form.has_password:
            stop.append(f"posting the sign-in form at {_where(resp)} answered HTTP {status}")
            return None
        # Only a page back on the application counts as signed in; an Auth0
        # host (challenge, MFA, consent) means the chain is not finished.
        if not _needs_sign_in(resp) and _host(getattr(resp, "url", "")) == _host(app_url):
            return resp
    if _page_shows_captcha(resp):
        stop.append(f"the sign-in stopped at {_where(resp)}, which shows a captcha")
    else:
        stop.append(f"the sign-in was still not finished after {_MAX_LOGIN_HOPS} "
                    f"steps; last page {_where(resp)}")
    return None


# ── Upload ─────────────────────────────────────────────────────────────────────

def _content_type(resp) -> str:
    try:
        return (getattr(resp, "headers", {}) or {}).get("Content-Type", "")[:120]
    except Exception:
        return ""


def _human_check(resp) -> bool:
    """AAVSO's firewall wants a person to answer a challenge."""
    headers = getattr(resp, "headers", None) or {}
    return bool(headers.get("x-amzn-waf-action"))


def _http_error(resp, stage: str) -> Optional[Result]:
    status = getattr(resp, "status_code", None)
    if _human_check(resp):
        return Result(
            "error",
            message=(f"WebObs 2.0 {stage}: AAVSO asked for a human check, so this "
                     "needs a person signed in to AAVSO"),
            http_status=status, response_text=getattr(resp, "text", "") or "",
            content_type=_content_type(resp),
        )
    if status is not None and status >= 400:
        return Result(
            "error", message=f"WebObs 2.0 {stage}: HTTP {status}",
            http_status=status, response_text=getattr(resp, "text", "") or "",
            content_type=_content_type(resp),
        )
    return None


def _classify(resp) -> Result:
    """Read an upload response the conservative way: an explicit success or nothing."""
    if (error := _http_error(resp, "upload")) is not None:
        return error
    text = getattr(resp, "text", "") or ""
    status_code = getattr(resp, "status_code", None)
    match = _COUNT_RE.search(text)
    accepted = int(match.group(1)) if match else 0
    if accepted > 0 and _SUCCESS_PHRASE_RE.search(text):
        return Result("accepted", accepted=accepted,
                      message=f"accepted={accepted}",
                      http_status=status_code, response_text=text)

    # A preview that was never confirmed lists the observations without saying
    # they were submitted.
    forms = parse_forms(text, getattr(resp, "url", "") or "")
    messages = _page_messages(text)
    if _find_preview_submit(text, forms) or _find_confirm_form(forms):
        return Result(
            "error",
            message=("WebObs 2.0 returned its preview page and nothing was submitted"
                     + (f": {messages}" if messages else "")),
            http_status=status_code, response_text=text,
        )

    # Only what the page shows counts: its scripts and the form's own labels
    # ("Magnitude Error") use the same words as a rejection.
    if messages and _ERROR_RE.search(messages) or (
            messages and _find_upload_form(forms) is not None):
        return Result("rejected", rejected=1, message=f"WebObs 2.0 said: {messages}",
                      http_status=status_code, response_text=text)
    visible = _visible_text(text)
    if _find_upload_form(forms) is None and (hit := _ERROR_RE.search(visible)):
        around = visible[max(0, hit.start() - 120):hit.end() + 180].strip()
        return Result("rejected", rejected=1, message=f"WebObs 2.0 said: {around}",
                      http_status=status_code, response_text=text)

    # An HTTP 200 with no count is NOT a success: the apps.aavso.org stack
    # returns 200 challenge/preview pages that never reached the archive, and
    # counting those as accepted would mark the batch submitted while it was
    # lost.
    logger.warning("Unrecognised WebObs 2.0 response — treating as error. Raw: %.300s",
                   text)
    return Result("error", message="unrecognised WebObs 2.0 response (no success token)",
                  http_status=status_code, response_text=text)


_SIGNED_IN_OBSCODE_PATTERNS = (
    re.compile(r"""(?:observer\s*code|obscode)\s*[:=]\s*</?[^>]*>\s*([A-Za-z0-9]{2,10})\b""", re.IGNORECASE),
    re.compile(r"""(?:observer\s*code|obscode)\s*[:=]\s*([A-Za-z0-9]{2,10})\b""", re.IGNORECASE),
    re.compile(r"""name=["'](?:obs_?code|observer_code)["'][^>]*value=["']([A-Za-z0-9]{2,10})["']""", re.IGNORECASE),
    re.compile(r"""value=["']([A-Za-z0-9]{2,10})["'][^>]*name=["'](?:obs_?code|observer_code)["']""", re.IGNORECASE),
    re.compile(r"""data-obs(?:erver)?-?code=["']([A-Za-z0-9]{2,10})["']""", re.IGNORECASE),
)


def _signed_in_observer_code(html: str) -> Optional[str]:
    """Extract an explicitly labeled AAVSO observer code from a WebObs page, or None."""
    if not html:
        return None
    for pat in _SIGNED_IN_OBSCODE_PATTERNS:
        m = pat.search(html)
        if m:
            code = m.group(1).strip().upper()
            if code and code not in ('NONE', 'NULL', 'NA', 'OBSCODE'):
                return code
    return None


def _check_observer_code_mismatch(page, aavso_cfg: dict) -> Optional[Result]:
    """Refuse to proceed if the signed-in WebObs page shows a different OBSCODE."""
    expected = str((aavso_cfg or {}).get("observer_code") or "").strip().upper()
    if not expected:
        return None
    found = _signed_in_observer_code(getattr(page, "text", "") or "")
    if found and found != expected:
        return Result(
            "error",
            message=(
                f"WebObs 2.0 account mismatch: signed-in AAVSO account is "
                f"observer code {found}, but this node is configured for "
                f"{expected} — sign in to the {expected} AAVSO account "
                "before submitting"
            ),
            http_status=getattr(page, "status_code", None),
            response_text=getattr(page, "text", "") or "",
        )
    return None

def _open_submission_page(session, url: str, username: str, password: str,
                          timeout: float):
    """GET the submission page, signing in if asked. (page, None) or (None, Result)."""
    import requests

    logger.info("Opening WebObs 2.0 submission page: GET %s", url)
    try:
        page = session.get(url, timeout=timeout, allow_redirects=True)
    except requests.exceptions.Timeout:
        return None, Result("error", message=f"WebObs 2.0 GET timed out after {timeout:.0f} s")
    except requests.exceptions.ConnectionError as exc:
        return None, Result("error", message=f"connection error: {exc}")

    if _needs_sign_in(page):
        if not username or not password:
            return None, Result(
                "error",
                message=("not signed in to WebObs 2.0 — set aavso.session_cookie "
                         "(the cookie string from a signed-in browser) or "
                         "aavso.username/password"),
                http_status=getattr(page, "status_code", None),
                response_text=getattr(page, "text", "") or "",
            )
        stop: List[str] = []
        page = _sign_in(session, page, username, password, timeout, url, stop)
        if page is None or _needs_sign_in(page):
            if page is not None and not stop:
                stop.append(f"the sign-in ended back at {_where(page)}, "
                            "which still asks for a sign-in")
            detail = f": {stop[-1]}" if stop else ""
            return None, Result(
                "error",
                message=("WebObs 2.0 sign-in did not complete (Auth0 may require a "
                         "browser challenge) — set aavso.session_cookie from a "
                         f"signed-in browser{detail}"),
                http_status=getattr(page, "status_code", None),
                response_text=getattr(page, "text", "") or "",
            )
        page = session.get(url, timeout=timeout, allow_redirects=True)

    if (error := _http_error(page, "submission page")) is not None:
        return None, error
    if _find_upload_form(parse_forms(getattr(page, "text", "") or "",
                                     getattr(page, "url", "") or url)) is None:
        return None, Result(
            "error",
            message=("could not find the WebObs 2.0 upload form on the submission "
                     "page (the page layout may have changed)"),
            http_status=getattr(page, "status_code", None),
            response_text=getattr(page, "text", "") or "",
        )
    return page, None


def check_access(aavso_cfg: dict = None, *, session=None) -> Result:
    """Sign in and find the upload form, without uploading anything.

    Status "ready" means a batch could be attempted now. It does not show that
    AAVSO would accept one. Never raises.
    """
    cfg = resolve_aavso_credentials(aavso_cfg)
    owns_session = session is None
    try:
        url = submission_url(cfg)
        session = session or build_session(cfg)
        page, failure = _open_submission_page(
            session, url,
            str(expand_env(cfg.get("username")) or "").strip(),
            str(expand_env(cfg.get("password")) or "").strip(),
            float(cfg.get("timeout_seconds") or 60))
        if failure is not None:
            return failure
        mismatch = _check_observer_code_mismatch(page, cfg)
        if mismatch is not None:
            return mismatch
        return Result("ready", message="signed in and found the upload form",
                      http_status=getattr(page, "status_code", None),
                      response_text=getattr(page, "text", "") or "")
    except Exception as exc:
        return Result("error", message=f"access check failed: {exc}")
    finally:
        if owns_session and session is not None:
            try:
                session.close()
            except Exception:
                pass


def find_delivered(expected: Sequence[Expected], aavso_cfg: dict = None, *,
                   session=None) -> Optional[List[bool]]:
    """Which of ``expected`` the account's archive list shows. Sends nothing.

    None when the list could not be read. Never raises.
    """
    cfg = resolve_aavso_credentials(aavso_cfg)
    owns_session = session is None
    try:
        url = submission_url(cfg)
        session = session or build_session(cfg)
        timeout = float(cfg.get("timeout_seconds") or 60)
        _page, failure = _open_submission_page(
            session, url,
            str(expand_env(cfg.get("username")) or "").strip(),
            str(expand_env(cfg.get("password")) or "").strip(), timeout)
        if failure is not None:
            logger.warning("Could not check the AAVSO archive: %s", failure.message)
            return None
        return _in_archive(session, url, expected, timeout)
    except Exception as exc:
        logger.warning("Could not check the AAVSO archive: %s", exc)
        return None
    finally:
        if owns_session and session is not None:
            try:
                session.close()
            except Exception:
                pass


def _verify(result: Result, session, url: str, expected: Sequence[Expected],
            already: Sequence[bool], timeout: float) -> None:
    """Let the archive's own list decide what was delivered.

    Its answer replaces the page's wording, except that an explicit success
    message stands if the list has not caught up yet.
    """
    flags = None
    for attempt in range(_VERIFY_ATTEMPTS):
        if attempt:
            time.sleep(_VERIFY_WAIT_S)
        try:
            flags = _in_archive(session, url, expected, timeout)
        except Exception as exc:
            logger.warning("Could not check the AAVSO archive: %s", exc)
            flags = None
        if flags and all(flags):
            break
    said = result.message
    if flags and (all(flags) or sum(flags) > sum(already)):
        result.status, result.delivered = "accepted", flags
        result.accepted, result.rejected = sum(flags), 0
        result.message = f"{sum(flags)} of {len(flags)} found in the AAVSO archive"
        if not all(flags):
            result.message += f" ({said})"
    elif result.status == "accepted":
        result.delivered = [True] * len(expected)
        result.accepted += sum(already)
        result.message += " (not in the archive's list yet)"
    else:
        result.delivered = flags or list(already)
        if result.status == "error":
            result.status = "unconfirmed"
        result.message = f"Submit was pressed, but the archive does not list it: {said}"


def submit(text: str, filename: str, aavso_cfg: dict = None, *,
           session=None, timeout: float = None,
           expected: Sequence[Expected] = None) -> Result:
    """Upload one Extended Format document to WebObs 2.0.

    ``expected`` describes the document's rows, in order. With it, rows the
    archive already has are left out, and the archive's own list decides which
    were delivered (``Result.delivered``). Nothing is sent if that list cannot
    be read, so a retry can never submit an observation twice.

    ``filename`` must end in .txt/.csv/.tsv — AAVSO rejects anything else.
    ``session`` is injectable for tests.  Never raises; a failure is a
    ``Result`` with status ``"error"``.
    """
    import requests

    cfg = resolve_aavso_credentials(aavso_cfg)
    timeout = float(timeout or cfg.get("timeout_seconds") or 60)
    auto_confirm = cfg.get("auto_confirm", True)
    username = str(expand_env(cfg.get("username")) or "").strip()
    password = str(expand_env(cfg.get("password")) or "").strip()

    owns_session = session is None
    try:
        url = submission_url(cfg)
        session = session or build_session(cfg)
        page, failure = _open_submission_page(session, url, username, password, timeout)
        if failure is not None:
            return failure
        mismatch = _check_observer_code_mismatch(page, cfg)
        if mismatch is not None:
            return mismatch
        form = _find_upload_form(parse_forms(getattr(page, "text", "") or "",
                                             getattr(page, "url", "") or url))

        already = None
        if expected:
            already = _in_archive(session, url, expected, timeout)
            if already is None:
                return Result("error", message=(
                    "could not read the account's own observations on AAVSO, so "
                    "nothing was sent (it might have been a duplicate)"))
            if all(already):
                return Result("accepted", accepted=len(expected), delivered=already,
                              message="already in the AAVSO archive")
            if any(already):
                logger.info("%d of %d observations are already in the AAVSO "
                            "archive; sending the rest", sum(already), len(expected))
                text = _without_rows(text, already)

        press = form.button(_CONTINUE_LABEL_RE)
        data = _file_mode(form.payload(press), form, text)
        logger.info("Uploading %d bytes to WebObs 2.0: POST %s", len(text), form.action)
        try:
            resp = session.post(
                form.action, data=data,
                files={form.file_field: (filename, text, "text/plain")},
                headers=_referer(page), timeout=timeout, allow_redirects=True,
            )
        except requests.exceptions.Timeout:
            return Result("error", message=f"WebObs 2.0 upload timed out after {timeout:.0f} s")
        except requests.exceptions.ConnectionError as exc:
            return Result("error", message=f"connection error: {exc}")

        if _needs_sign_in(resp):
            return Result(
                "error",
                message=("WebObs 2.0 session expired during the upload — refresh "
                         "aavso.session_cookie"),
                http_status=getattr(resp, "status_code", None),
                response_text=getattr(resp, "text", "") or "",
            )
        if (error := _http_error(resp, "upload")) is not None:
            return error

        pressed_submit = False
        if auto_confirm:
            page_text = getattr(resp, "text", "") or ""
            forms = parse_forms(page_text, getattr(resp, "url", "") or form.action)
            confirm_args = {}
            preview = _find_preview_submit(page_text, forms)
            if preview is not None:
                confirm, button = preview
                confirm_data = _file_mode(confirm.payload(button), confirm, text)
                if confirm.file_field:
                    # A browser cannot refill a file field; it posts it empty.
                    confirm_args["files"] = {
                        confirm.file_field: ("", "", "application/octet-stream")}
            else:
                confirm = _find_confirm_form(forms, exclude_action=form.action)
                confirm_data = confirm.payload() if confirm is not None else None
            if confirm is not None:
                pressed_submit = True
                logger.info("Confirming WebObs 2.0 preview: POST %s", confirm.action)
                try:
                    resp = session.post(confirm.action, data=confirm_data,
                                        headers=_referer(resp), timeout=timeout,
                                        allow_redirects=True, **confirm_args)
                except requests.exceptions.Timeout:
                    return Result("unconfirmed",
                                  message=f"WebObs 2.0 confirm timed out after {timeout:.0f} s")
                except requests.exceptions.ConnectionError as exc:
                    return Result("unconfirmed", message=f"connection error: {exc}")
                if _needs_sign_in(resp):
                    return Result(
                        "error",
                        message=("WebObs 2.0 session expired during confirmation — "
                                 "refresh aavso.session_cookie"),
                        http_status=getattr(resp, "status_code", None),
                        response_text=getattr(resp, "text", "") or "",
                    )
                if (error := _http_error(resp, "confirmation")) is not None:
                    return error

        result = _classify(resp)
        result.content_type = _content_type(resp)
        if expected and (pressed_submit or result.status == "accepted"):
            _verify(result, session, url, expected, already, timeout)
        elif pressed_submit and result.status == "error":
            result.status = "unconfirmed"
            result.message = f"Submit was pressed, but {result.message}"
        return result
    except Exception as exc:                      # never raise into the pipeline
        logger.error("WebObs 2.0 upload failed: %s", exc)
        return Result("error", message=f"upload failed: {exc}")
    finally:
        if owns_session and session is not None:
            try:
                session.close()
            except Exception:
                pass
