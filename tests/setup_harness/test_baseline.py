"""A clean install reaches "ready". Nothing else here means much if this fails."""
import json
import subprocess
import sys


def test_the_harness_cannot_reach_the_internet(sandbox):
    code = ("import socket; s=socket.socket(); s.settimeout(3); "
            "s.connect(('1.1.1.1', 443))")
    done = subprocess.run([sys.executable, "-c", code], env=sandbox.env(),
                          capture_output=True, text=True, timeout=60)
    assert "setup harness blocks" in done.stderr


def test_clean_install_reaches_ready(sandbox):
    registered = sandbox.install()
    assert registered.returncode == 0, registered.stdout + registered.stderr
    sandbox.assert_ready()
    entry = json.loads(sandbox.claude_config.read_text())["mcpServers"]
    assert "telescope-net" in entry
    assert sandbox.session.exists()


def test_reinstall_over_a_good_install_stays_ready(sandbox):
    sandbox.install()
    sandbox.assert_ready()
    sandbox.install()
    sandbox.assert_ready()
