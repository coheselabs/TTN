"""A wall-clock limit and progress reports for every tool call (issue #367).

Each request the tools make has its own timeout, but a tool that makes many of
them, or waits on the node in a loop, had no limit as a whole and said nothing
while it ran: the chat showed it as running with nothing to act on.

Stopping the wait does not stop the work. A tool runs on a worker thread that
cannot be killed, and a command already sent to the node goes on there, so the
error says that plainly instead of reading as "nothing happened".
"""

from __future__ import annotations

import asyncio
import logging

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

logger = logging.getLogger(__name__)

#: Longest a tool call may run before the chat is told to stop waiting. Above
#: the longest single node request (a slew or an AAVSO submit, 120 s).
DEFAULT_LIMIT_S = 180.0

#: Tools that chain several slow steps.
TOOL_LIMITS_S = {
    "connect_my_telescope": 240.0,
    "connect_telescope": 240.0,
    "node_expose": 210.0,
}

#: How often a running call reports that it is still running.
PROGRESS_EVERY_S = 10.0

_TOOL_NOTES = {
    "install_star_catalog": (
        "The download may still be going: check star_catalog_status in a few "
        "minutes rather than starting it again."),
}


def _timeout_message(name: str, limit: float, read_only: bool,
                     has_node: bool) -> str:
    head = (f"{name} did not finish within {limit:.0f}s, so this chat stopped "
            f"waiting for it.")
    if read_only:
        check = ("Call node_status to see whether the node is answering"
                 if has_node else "Try again in a minute")
        return f"{head} It only reads, so nothing was changed. {check}."
    state = (f"{head} It was NOT cancelled and may still be running: anything "
             f"it moves may still be moving, and where it ends up is not yet "
             f"known.")
    if has_node:
        step = ("Do not send it again yet. Call node_status and check "
                "telescope.slewing, telescope.arm_state and camera.exposing; "
                "node_logs says what it is doing. If the telescope must stop, "
                "use node_center_cancel, node_abort_exposure, "
                "node_schedule_abort or stop_stacking, then check node_status "
                "again.")
    else:
        step = ("Do not send it again yet. Check the telescope with "
                "member_list_nodes and tell the owner the outcome is unknown.")
    note = _TOOL_NOTES.get(name)
    return " ".join(part for part in (state, step, note) if part)


class BoundedMCPServer(MCPServer):
    """An MCPServer whose tool calls report progress and always come back."""

    #: True where the node_* tools exist, so errors can name them.
    has_node = False

    async def call_tool(self, name, arguments, context=None):
        limit = TOOL_LIMITS_S.get(name, DEFAULT_LIMIT_S)
        loop = asyncio.get_running_loop()
        started = loop.time()
        call = asyncio.ensure_future(
            super().call_tool(name, arguments, context))
        try:
            while True:
                left = limit - (loop.time() - started)
                done, _ = await asyncio.wait(
                    {call}, timeout=max(0.0, min(PROGRESS_EVERY_S, left)))
                if done:
                    return call.result()
                elapsed = loop.time() - started
                if elapsed >= limit:
                    break
                await _report(context, name, elapsed, limit)
        finally:
            if not call.done():
                # Left to finish: cancelling would not stop its thread.
                call.add_done_callback(lambda t, n=name: _log_late(n, t))
        logger.warning("Tool %r still running after %.0fs; reported to the "
                       "chat as unfinished", name, limit)
        tool = self._tool_manager.get_tool(name)
        hints = getattr(tool, "annotations", None)
        read_only = bool(hints and hints.read_only_hint)
        raise ToolError(_timeout_message(name, limit, read_only, self.has_node))


async def _report(context, name: str, elapsed: float, limit: float) -> None:
    """Send a progress note. A no-op when the client did not ask for them."""
    if context is None:
        return
    try:
        await context.report_progress(
            round(elapsed), limit,
            f"{name} is still running ({elapsed:.0f}s)")
    except Exception:  # noqa: BLE001 -- progress must never fail the call
        logger.debug("Could not report progress for %s", name, exc_info=True)


def _log_late(name: str, task: "asyncio.Task") -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is None:
        logger.info("Tool %r finished after the chat stopped waiting", name)
    else:
        logger.warning("Tool %r failed after the chat stopped waiting: %r",
                       name, str(exc))
