"""A failed AAVSO upload is explained in plain words, and the beginner is not
sent to a hidden folder to upload the report by hand (issue #369)."""

import asyncio

import pytest
from unittest.mock import MagicMock

from src import dashboard as dash
from telescope_mcp.client import AgentClient, CloudClient
from telescope_mcp.local_server import build_server

SIGN_IN = ("WebObs 2.0 sign-in did not complete (Auth0 may require a browser "
           "challenge) — set aavso.session_cookie from a signed-in browser")


@pytest.mark.parametrize("status, raw, expected", [
    ("error", SIGN_IN, "could not sign in to AAVSO"),
    ("error", "not signed in to WebObs 2.0 — set aavso.session_cookie",
     "could not sign in to AAVSO"),
    ("error", "WebObs 2.0 session expired during the upload", "could not sign in"),
    ("skipped", "credentials not configured", "no AAVSO sign-in is set up"),
    ("error", "observer_code not configured", "no AAVSO observer code"),
    ("error", "WebObs 2.0 upload timed out after 30 s", "may or may not"),
    ("error", "unrecognised WebObs 2.0 response (no success token)", "may or may not"),
    ("error", "connection error: /Users/someone/secret", "could not be sent"),
    ("rejected", "WebObs 2.0 reported errors", "did not accept"),
    ("unconfirmed", "Submit was pressed; not in the archive yet", "may or may not"),
])
def test_failure_is_explained_plainly(status, raw, expected):
    out = dash._aavso_public_result({"status": status, "message": raw})
    advice = out["tell_the_user"]
    assert expected in advice
    for jargon in ("cookie", "WebObs", "NodeAgent", "Library", "by hand", "/Users"):
        assert jargon not in advice


@pytest.mark.parametrize("status, raw", [
    ("accepted", "accepted=1"),
    ("dry_run", "dry_run: file saved, no POST"),
    ("skipped", "quality=poor, submission skipped"),
])
def test_nothing_to_explain_when_nothing_failed(status, raw):
    assert "tell_the_user" not in dash._aavso_public_result(
        {"status": status, "message": raw})


def _status_with(last, monkeypatch):
    monkeypatch.setitem(dash._state["aavso"], "last_submission", last)
    return dash.app.test_client().get("/api/aavso").get_json()["last_submission"]


def test_status_explains_a_failure_and_gives_no_file_paths(monkeypatch):
    last = {"status": "error", "message": SIGN_IN,
            "file_path": "aavso_submissions/2026-12-22/RX_And.txt",
            "response_path": "aavso_submissions/2026-12-22/RX_And_response.txt",
            "record_path": "aavso_submissions/2026-12-22/RX_And.json"}
    out = _status_with(last, monkeypatch)
    assert "could not sign in to AAVSO" in out["tell_the_user"]
    assert not {"file_path", "response_path", "record_path"} & set(out)
    assert "file_path" in last  # the node's own record is left alone


def test_status_keeps_an_accepted_submission_as_it_was(monkeypatch):
    last = {"status": "accepted", "message": "accepted=1", "file_path": "a.txt"}
    assert _status_with(last, monkeypatch) == last


@pytest.mark.parametrize("with_cloud", [True, False])
def test_assistant_is_told_not_to_ask_for_a_manual_upload(with_cloud):
    server = build_server(MagicMock(spec=AgentClient), MagicMock(spec=CloudClient),
                          with_cloud=with_cloud)
    assert "upload the\n    report file to AAVSO by hand" in server.instructions
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    for name in ("node_aavso", "node_aavso_submit"):
        text = " ".join(tools[name].description.split())
        assert "tell_the_user" in text
        assert "by hand" in text
