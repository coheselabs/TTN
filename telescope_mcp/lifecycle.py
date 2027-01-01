"""Say when an MCP server process starts, and why it ends (issue #368).

The assistant app only records that the server's process went away, which
reads the same for a crash, an installer closing it and a normal quit. These
lines go to stderr, which Claude Desktop keeps in its own log for the server,
and to whatever log file the process has set up (node_agent.log in the app).
"""

from __future__ import annotations

import logging
import os
import signal
import sys
from typing import Callable

from src import app_version

logger = logging.getLogger("telescope_mcp.lifecycle")

#: Signals whose default is to end the process without a word. macOS installers
#: use `killall`, which sends SIGTERM.
_ENDING_SIGNALS = ("SIGTERM", "SIGHUP")


def serve(build: Callable[[], object]) -> None:
    """Build a server and serve it on stdio, logging the start and the end."""
    handler = _log_to_stderr()
    try:
        who = f"pid {os.getpid()}"
        _watch_signals(who)
        try:
            logger.info("MCP server starting: %s, parent pid %d, version %s",
                        who, os.getppid(), app_version.current_version())
            build().run("stdio")
        except KeyboardInterrupt:
            logger.info("MCP server interrupted: %s", who)
            raise
        except BaseException:
            logger.exception("MCP server crashed: %s", who)
            raise
        logger.info("MCP server stopped: %s, the app closed the connection", who)
    finally:
        logger.removeHandler(handler)


def _log_to_stderr() -> logging.Handler:
    # stderr, never stdout: stdout carries the protocol.
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logger.addHandler(handler)
    # The root logger is left at WARNING, which would drop these.
    logger.setLevel(logging.INFO)
    return handler


def _watch_signals(who: str) -> None:
    """Log a terminating signal, then let it end the process as before."""

    def _ending(signum, frame):
        try:
            logger.warning(
                "MCP server stopped: %s, ended by %s from outside the app "
                "(an install, update or uninstall does this)",
                who, signal.Signals(signum).name)
        finally:
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)

    for name in _ENDING_SIGNALS:
        signum = getattr(signal, name, None)   # no SIGHUP on Windows
        if signum is None or signal.getsignal(signum) != signal.SIG_DFL:
            continue
        try:
            signal.signal(signum, _ending)
        except ValueError:      # not the main thread
            return
