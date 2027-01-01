"""Damaged files: setup must recover or say what to do, and reinstall must fix it.

Each scenario starts from a working install, damages one file and restarts the
node. Failures found on the first run are recorded in KNOWN below; they are
strict, so a fix turns the test red until its entry is removed.
"""
import json
import re

import pytest


def _write(attr, content):
    def damage(box):
        path = getattr(box, attr)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return damage


def _truncate(attr):
    def damage(box):
        path = getattr(box, attr)
        data = path.read_bytes()
        path.write_bytes(data[: len(data) // 2])
    return damage


def _chmod(attr, mode):
    return lambda box: getattr(box, attr).chmod(mode)


def _remove(attr):
    return lambda box: getattr(box, attr).unlink()


def _cloud_state(box):
    (box.data_dir / "data" / "cloud_state.json").write_text('{"node_id": "no')


def _session(token, base=None):
    def damage(box):
        box.session.write_text(json.dumps(
            {"cloud_base": base or box.cloud, "token": token}))
    return damage


def _stale_entry(box):
    box.claude_config.write_text(json.dumps({"mcpServers": {"telescope-net": {
        "command": str(box.home / "gone" / "TelescopeNetNode"),
        "args": ["--mcp"]}}}))


# name: (damage, words that would show the person has been told)
NODE = {
    "config-empty": (_write("config", b""), r"config\.yaml|configuration|settings file"),
    "config-cut-off": (_write("config", b"cloud:\n  url: 'http"), r"config\.yaml|configuration|settings file"),
    "config-wrong-shape": (_write("config", b"- one\n- two\n"), r"config\.yaml|configuration|settings file"),
    "config-binary": (_write("config", b"\x00\xff\xfe" * 20), r"config\.yaml|configuration|settings file"),
    "config-unreadable": (_chmod("config", 0), r"config\.yaml|configuration|settings file"),
    "credentials-cut-off": (_truncate("credentials"), r"credential|saved sign.?in"),
    "credential-key-garbage": (_write("credential_key", b"nope\n"), r"credential|saved sign.?in"),
    "credential-key-missing": (_remove("credential_key"), r"credential|saved sign.?in"),
    "cloud-state-garbage": (_cloud_state, r"credential|saved sign.?in|account file"),
    "session-garbage": (_write("session", b"\x00garbage"), r"saved sign.?in|sign in again"),
    "session-old-format": (_write("session", b"a-bare-token"), r"saved sign.?in|sign in again"),
    "session-other-cloud": (_session("abc", "https://elsewhere.example"), r"saved sign.?in|sign in again"),
    "session-rejected": (_session("revoked-token"), r"saved sign.?in|sign in again"),
}

# name: (damage, whether setup is allowed to rewrite the file)
CLAUDE = {
    "claude-invalid-json": (_write("claude_config", b'{"mcpServers": {'), False),
    "claude-wrong-shape": (_write("claude_config", b'{"mcpServers": []}'), False),
    "claude-stale-entry": (_stale_entry, True),
    "claude-read-only": (_chmod("claude_config", 0o400), True),
}

_UNPARSED = ("setup link returns a bare 500 and nothing names config.yaml")
_KEPT = ("the installer keeps an existing config.yaml, so a damaged one survives")

# "test_name[scenario]": why it fails today.
KNOWN = {
    "test_recovers_or_explains[config-empty]":
        "setup says the node is still starting, for ever",
    "test_recovers_or_explains[config-cut-off]": _UNPARSED,
    "test_recovers_or_explains[config-wrong-shape]": _UNPARSED,
    "test_recovers_or_explains[config-binary]": _UNPARSED,
    "test_recovers_or_explains[config-unreadable]": _UNPARSED,
    "test_reinstall_repairs[config-empty]": _KEPT,
    "test_reinstall_repairs[config-cut-off]": _KEPT,
    "test_reinstall_repairs[config-wrong-shape]": _KEPT,
    "test_reinstall_repairs[config-binary]": _KEPT,
    "test_claude_config_is_repaired_or_explained[claude-wrong-shape]":
        "the doctor says the node will re-add the entry, but it refuses to",
}


@pytest.fixture(autouse=True)
def _mark_known_failures(request):
    reason = KNOWN.get(request.node.name)
    if reason:
        request.applymarker(pytest.mark.xfail(
            reason=reason, strict=True, raises=AssertionError))


@pytest.fixture
def working(sandbox):
    assert sandbox.install().returncode == 0
    sandbox.assert_ready()
    sandbox.stop_node()
    return sandbox


@pytest.mark.parametrize("name", NODE)
def test_recovers_or_explains(working, name):
    damage, words = NODE[name]
    damage(working)
    working.start_node()
    if working.is_ready():
        return
    seen = working.what_the_member_sees()
    assert re.search(words, seen, re.I), f"not ready, and nothing says why:\n{seen}"


@pytest.mark.parametrize("name", NODE)
def test_reinstall_repairs(working, name):
    damage, _ = NODE[name]
    damage(working)
    working.install()
    assert working.is_ready(), working.what_the_member_sees()


def _registered(box) -> bool:
    try:
        entry = json.loads(box.claude_config.read_text())["mcpServers"]["telescope-net"]
        return str(box.data_dir) in entry["args"]
    except (OSError, ValueError, KeyError, TypeError):
        return False


@pytest.mark.parametrize("name", CLAUDE)
def test_claude_config_is_repaired_or_explained(working, name):
    damage, repairable = CLAUDE[name]
    damage(working)
    before = working.claude_config.read_bytes()
    result = working.install()
    if repairable:
        assert _registered(working), result.stdout + result.stderr
        return
    # Not ours to overwrite: it must be left alone and named to the person.
    assert working.claude_config.read_bytes() == before
    doctor = working.cli("--doctor").stdout
    for said in (result.stdout, doctor):
        assert str(working.claude_config) in said and "Traceback" not in result.stderr, (
            result.stdout + result.stderr + doctor)
