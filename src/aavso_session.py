"""The owner's own AAVSO sign-in, made in a real browser window (issue #385).

WebObs sign-in goes through Auth0, which can show a challenge only a person can
answer.  The macOS node ships a small window (build/macos/aavso_signin) where
the owner signs in to AAVSO themselves; nothing here types for them or answers
a challenge.  When AAVSO shows the upload page, the window hands the session
cookie to the local agent, which keeps it in the node's own encrypted
credential file (src/credential_store.py).  The password is never seen.
"""

from __future__ import annotations

import hmac
import logging
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from src import aavso_webobs, app_version, credential_store

logger = logging.getLogger("aavso_session")

ACCOUNT = "aavso-session-cookie"
HELPER_NAME = "AAVSO Sign-in.app"
_AAVSO_HOST = urlsplit(aavso_webobs.SUBMIT_URL).netloc
_TOKEN_LIFETIME_S = 30 * 60

_lock = threading.Lock()
_token: str = ""
_token_expires: float = 0.0


def saved_cookie() -> str:
    return credential_store.read_file_only(ACCOUNT) or ""


def save_cookie(cookie: str) -> None:
    credential_store.set_password(ACCOUNT, cookie)


def with_saved_session(aavso_cfg: dict) -> dict:
    """``aavso_cfg`` using the in-app sign-in, if there is one.

    It wins over ``aavso.session_cookie``: a cookie pasted into config.yaml
    earlier must not shadow a sign-in the owner has just made.  It is only
    ever used for the AAVSO host it came from.
    """
    cfg = dict(aavso_cfg or {})
    if urlsplit(aavso_webobs.submission_url(cfg)).netloc.lower() == _AAVSO_HOST:
        cookie = saved_cookie()
        if cookie:
            cfg["session_cookie"] = cookie
    return cfg


def cookie_string(cookies) -> str:
    """"name=value; ..." from the window's cookies that belong to WebObs."""
    parts = []
    for c in cookies if isinstance(cookies, list) else []:
        if not isinstance(c, dict):
            continue
        name, value, domain = (str(c.get(k) or "") for k in ("name", "value", "domain"))
        bare = domain.lstrip(".").lower()
        ours = bare == _AAVSO_HOST or (
            domain.startswith(".") and _AAVSO_HOST.endswith("." + bare)
            and bare.count(".") >= 1)
        if name and ours and not any(ch in name + value for ch in ";\r\n"):
            parts.append(f"{name}={value}")
    return "; ".join(parts)


def helper_app() -> Optional[Path]:
    """The sign-in window shipped inside the installed macOS app, or None."""
    if sys.platform != "darwin":
        return None
    bundle = app_version.bundle_path()
    if bundle is None:
        return None
    app = bundle / "Contents" / "Helpers" / HELPER_NAME
    return app if app.is_dir() else None


def open_window(callback_url: str) -> bool:
    """Show the sign-in window. False if this install has none or it won't open."""
    global _token, _token_expires
    app = helper_app()
    if app is None:
        return False
    with _lock:
        _token = secrets.token_urlsafe(32)
        _token_expires = time.monotonic() + _TOKEN_LIFETIME_S
        token = _token
    try:
        subprocess.run(["/usr/bin/open", "-n", str(app), "--args", callback_url, token],
                       check=True, timeout=30, capture_output=True)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Could not open the AAVSO sign-in window: %s", type(exc).__name__)
        return False
    return True


def token_ok(token) -> bool:
    """True if ``token`` belongs to the sign-in window opened most recently."""
    with _lock:
        return bool(_token) and time.monotonic() < _token_expires and \
            hmac.compare_digest(_token.encode(), str(token or "").encode())


def end_window() -> None:
    global _token
    with _lock:
        _token = ""
