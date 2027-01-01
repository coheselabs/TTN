"""A throwaway computer for setup tests.

A temporary HOME, the real cloud on a temporary Postgres, a simulated Seestar
and the node agent run from this checkout. `install()` mirrors what the macOS
postinstall script does to the member's files; the real installer is covered by
the setup-harness workflow, not here.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests
import yaml

from sim.observatory.rig import free_port, free_udp_port

REPO = Path(__file__).resolve().parents[2]
GUARD = Path(__file__).resolve().parent / "guard"
SITE = {"latitude": 31.5, "longitude": -99.2}


def _wait(check, what: str, timeout: float, log=lambda: ""):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            value = check()
        except (requests.RequestException, ValueError):
            value = None
        if value:
            return value
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what}\n{log()}")


def _body(response) -> dict:
    """The JSON reply, or the bare status when the page gets no message."""
    try:
        return response.json()
    except ValueError:
        return {"status": response.status_code}


class Sandbox:
    def __init__(self, dsn: str):
        self.dsn = dsn
        self.root = Path(tempfile.mkdtemp(prefix="ttn_setup_"))
        self.home = self.root / "home"
        self.data_dir = (self.home / "Library" / "Application Support"
                         / "TelescopeNet" / "NodeAgent")
        self.config = self.data_dir / "config.yaml"
        self.credentials = self.data_dir / "data" / "credentials.enc"
        self.credential_key = self.data_dir / "data" / ".node_credential_key"
        self.session = self.home / ".telescopenet" / "mcp_session"
        self.claude_config = (self.home / "Library" / "Application Support"
                              / "Claude" / "claude_desktop_config.json")
        if sys.platform.startswith("linux"):
            self.claude_config = (self.home / ".config" / "Claude"
                                  / "claude_desktop_config.json")
        self.home.mkdir()
        self.cloud_port, self.node_port, self.scope_port = (
            free_port(), free_port(), free_port())
        self.cloud = f"http://127.0.0.1:{self.cloud_port}"
        self.agent = f"http://127.0.0.1:{self.node_port}"
        self._procs: dict[str, subprocess.Popen] = {}

    # ── processes ─────────────────────────────────────────────
    def env(self) -> dict:
        # Built from scratch: nothing from the developer's shell leaks in.
        return {
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(self.home),
            "LANG": "en_US.UTF-8",
            "TMPDIR": str(self.root),
            "PYTHONPATH": os.pathsep.join([str(GUARD), str(REPO)]),
            "PYTHON_KEYRING_BACKEND": "tests.memory_keyring.MemoryKeyring",
            "TTN_HARNESS_GUARD": "1",
            "TELESCOPE_MCP_CLOUD_BASE": self.cloud,
            "TELESCOPE_MCP_AGENT_BASE": self.agent,
        }

    def _spawn(self, name: str, *args: str) -> None:
        with open(self.root / f"{name}.log", "ab") as log:
            self._procs[name] = subprocess.Popen(
                [sys.executable, *args], cwd=str(REPO), env=self.env(),
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True)

    def _kill(self, name: str) -> None:
        proc = self._procs.pop(name, None)
        if proc is None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
        except ProcessLookupError:
            pass

    def log(self, name: str = "node") -> str:
        try:
            return (self.root / f"{name}.log").read_text(errors="replace")[-4000:]
        except OSError:
            return ""

    def cli(self, *flags: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "src.main_service", *flags,
             "--data-dir", str(self.data_dir)],
            cwd=str(REPO), env=self.env(), capture_output=True, text=True,
            timeout=120)

    def start_world(self) -> None:
        """The parts that are not on the member's computer."""
        self._spawn("cloud", "-m", "tests.setup_harness.cloud_main",
                    self.dsn, str(self.cloud_port))
        self._spawn("scope", "-m", "sim", "observatory",
                    "--port", str(self.scope_port))
        _wait(lambda: requests.get(f"{self.cloud}/api/v1/health", timeout=2).ok,
              "the cloud", 60, lambda: self.log("cloud"))

    def start_node(self) -> None:
        self._spawn("node", "-m", "src.main_service", "--data-dir",
                    str(self.data_dir), "--port", str(self.node_port),
                    "--no-browser")

        def up():
            assert self._procs["node"].poll() is None, \
                f"node exited during start-up\n{self.log()}"
            return requests.get(f"{self.agent}/api/status", timeout=5).ok
        _wait(up, "the node agent", 90, self.log)

    def stop_node(self) -> None:
        self._kill("node")

    def close(self) -> None:
        for name in list(self._procs):
            self._kill(name)
        shutil.rmtree(self.root, ignore_errors=True)

    # ── what the installer does ───────────────────────────────
    def seed_config(self) -> None:
        """Like postinstall: seed a missing config.yaml, repair a damaged one."""
        (self.data_dir / "data").mkdir(parents=True, exist_ok=True)
        cfg = yaml.safe_load((REPO / "build" / "config.template.yaml").read_text())
        cfg["cloud"]["url"] = self.cloud
        # Never search for real telescopes; the guard would block it anyway.
        cfg["alpaca"]["discovery_port"] = free_udp_port()
        cfg["alpaca"]["discovery_timeout"] = 1
        template = self.home / "config.template.yaml"
        template.write_text(yaml.safe_dump(cfg))
        if not self.config.exists():
            self.config.write_text(template.read_text())
        self.config.chmod(0o600)  # postinstall resets this every time
        self.cli("--repair-config", str(template))

    def install(self) -> subprocess.CompletedProcess:
        """Install, or run the installer again over what is already there."""
        self.stop_node()
        self.seed_config()
        registered = self.cli("--register-mcp")
        self.start_node()
        return registered

    # ── what the member does ──────────────────────────────────
    def status(self) -> dict:
        return requests.get(f"{self.agent}/api/setup/status", timeout=15).json()

    def complete_setup(self, timeout: float = 20) -> dict:
        """Click through the setup page: pick the telescope, then link."""
        connected = requests.post(f"{self.agent}/api/connect", timeout=60, json={
            "host": "127.0.0.1", "port": self.scope_port, "set_as_default": True})
        reply = None

        def link():
            nonlocal reply
            reply = requests.post(f"{self.agent}/api/setup/link", timeout=60,
                                  json={"display_name": "Harness", **SITE})
            return reply.status_code == 200
        try:
            _wait(link, "linking", timeout, self.log)
        except AssertionError:
            pass
        return {"connect": _body(connected),
                "link": None if reply is None else _body(reply)}

    def assert_ready(self) -> None:
        result = self.complete_setup()
        status = self.status()
        assert result["link"] and result["link"].get("ok"), \
            f"setup did not link: {result}\n{self.log()}"
        assert status["telescope"]["connected"], f"{result}\n{status}"
        assert status["linked"], status
        assert status["location"]["latitude"] == SITE["latitude"], status

    def session_works(self) -> bool:
        """Whether the saved sign-in is one the cloud still accepts."""
        try:
            token = json.loads(self.session.read_text())["token"]
        except (OSError, ValueError, KeyError, TypeError):
            return False
        return requests.get(f"{self.cloud}/api/v1/me", timeout=15, headers={
            "Authorization": f"Bearer {token}"}).ok

    def is_ready(self) -> bool:
        try:
            self.assert_ready()
        except (AssertionError, requests.RequestException, ValueError):
            return False
        return self.session_works()

    def what_the_member_sees(self) -> str:
        """The sentences setup shows a person: no keys, no logs."""
        sentences: list[str] = []

        def collect(value):
            if isinstance(value, dict):
                for item in value.values():
                    collect(item)
            elif isinstance(value, list):
                for item in value:
                    collect(item)
            elif isinstance(value, str) and " " in value:
                sentences.append(value)

        collect(self.status())
        collect(self.complete_setup(timeout=10))
        collect(self.cli("--doctor").stdout)
        return "\n".join(sentences)
