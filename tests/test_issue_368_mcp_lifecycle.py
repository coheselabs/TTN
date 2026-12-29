"""Issue #368: an MCP server process says when it starts and why it ends.

Claude Desktop logs only that the process went away, so a "stopped running"
notice could not be traced to a crash, an installer or a normal quit.
"""

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# A stand-in server: serve() only needs something with run("stdio"), and the
# real one would reach for a telescope and the cloud.
SCRIPT = """
import sys, time
from telescope_mcp import lifecycle

class Server:
    def run(self, transport):
        print("ready", flush=True)
        if sys.argv[1] == "crash":
            raise RuntimeError("boom")
        if sys.argv[1] == "wait":
            time.sleep(30)

lifecycle.serve(Server)
"""


def start(mode):
    return subprocess.Popen(
        [sys.executable, "-c", SCRIPT, mode], cwd=ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def finish(proc):
    try:
        return proc.communicate(timeout=20)
    finally:
        if proc.poll() is None:
            proc.kill()


def test_a_normal_end_is_logged_and_stdout_stays_clean():
    proc = start("return")
    out, err = finish(proc)
    assert out == "ready\n"       # stdout is the protocol: nothing added
    assert f"MCP server starting: pid {proc.pid}" in err
    assert f"MCP server stopped: pid {proc.pid}, the app closed" in err
    assert proc.returncode == 0


def test_a_crash_is_logged_with_its_traceback():
    proc = start("crash")
    _, err = finish(proc)
    assert f"MCP server crashed: pid {proc.pid}" in err
    assert "RuntimeError: boom" in err
    assert "MCP server stopped" not in err
    assert proc.returncode != 0


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_a_kill_from_outside_is_logged_and_still_ends_the_process(name):
    signum = getattr(signal, name)
    proc = start("wait")
    assert proc.stdout.readline() == "ready\n"
    proc.send_signal(signum)
    _, err = finish(proc)
    assert f"ended by {name}" in err
    assert proc.returncode == -signum
