"""Layer 2: the real .pkg on a clean CI Mac, then the same "ready" check.

Installs software into the current account, so it only runs on a CI runner.
The package must have been built with the cloud URL set to CLOUD_PORT below.
"""
import os
import subprocess
import sys
import time
from pathlib import Path

import requests

from tests.fuzz import pgtmp
from tests.setup_harness.harness import Sandbox

CLOUD_PORT = 8765
AGENT_PORT = 5173


class InstalledMac(Sandbox):
    def __init__(self, dsn: str):
        super().__init__(dsn)
        self.cloud = f"http://127.0.0.1:{CLOUD_PORT}"
        self.cloud_port = CLOUD_PORT
        self.agent = f"http://127.0.0.1:{AGENT_PORT}"
        self.session = Path.home() / ".telescopenet" / "mcp_session"
        self.install_log = self.root / "install.log"

    def run_installer(self, package: str) -> None:
        done = subprocess.run(
            ["installer", "-pkg", package, "-target", "CurrentUserHomeDirectory",
             "-verboseR", "-dumplog"], capture_output=True, text=True, timeout=900)
        assert done.returncode == 0, done.stdout[-6000:] + done.stderr[-6000:]
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                if requests.get(f"{self.agent}/api/status", timeout=5).ok:
                    return
            except requests.RequestException:
                time.sleep(1)
        raise AssertionError("the installed agent never answered")

    def log(self, name: str = "node") -> str:
        if name != "node":
            return super().log(name)
        path = (Path.home() / "Library" / "Application Support" / "TelescopeNet"
                / "NodeAgent" / "logs" / "node_agent.log")
        return path.read_text(errors="replace")[-6000:] if path.exists() else ""


def main(package: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        sys.exit("refusing to install on a computer that is not a CI runner")
    with pgtmp.TempPostgres(base_dir="/tmp") as pg:
        mac = InstalledMac(pg.dsn)
        try:
            # The installed agent starts under launchd, not from this shell.
            subprocess.run(["launchctl", "setenv", "TELESCOPE_MCP_CLOUD_BASE",
                            mac.cloud], check=True)
            mac.start_world()
            for attempt in ("clean install", "reinstall"):
                mac.run_installer(package)
                mac.assert_ready()
                assert mac.session_works(), f"{attempt}: sign-in not accepted"
                print(f"{attempt}: ready")
        finally:
            print(mac.log())
            mac.close()


if __name__ == "__main__":
    main(sys.argv[1])
