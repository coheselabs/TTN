#!/usr/bin/env python3
"""A tool call reports progress and comes back in bounded time (issue #367).

No telescope or node is involved: the slow tools here only sleep, and the
exposure test drives a fake agent on a fake clock.
"""

import asyncio
import threading
import unittest
from unittest import mock

from mcp.server.mcpserver.exceptions import ToolError

from telescope_mcp import deadline
from telescope_mcp.cloud_server import build_server as build_cloud
from telescope_mcp.guard import READ_ONLY
from telescope_mcp.local_server import build_server as build_node
from telescope_mcp.node_server import NodeMCPServer
from telescope_mcp.tools import hardware


class _Context:
    def __init__(self):
        self.progress = []

    async def report_progress(self, progress, total=None, message=None):
        self.progress.append((progress, total, message))


class DeadlineTest(unittest.TestCase):
    def setUp(self):
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        for name, value in (("DEFAULT_LIMIT_S", 0.3),
                            ("PROGRESS_EVERY_S", 0.05)):
            patcher = mock.patch.object(deadline, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.server = NodeMCPServer(name="t")

        @self.server.tool()
        def move_something() -> dict:
            self.release.wait(10)
            return {}

        @self.server.tool(annotations=READ_ONLY)
        def look_at_something() -> dict:
            self.release.wait(10)
            return {}

        @self.server.tool()
        def quick() -> dict:
            return {"ok": True}

        @self.server.tool()
        def refuses() -> dict:
            raise ToolError("refused for a reason")

    def call(self, name, context=None):
        async def run():
            try:
                return await self.server.call_tool(name, {}, context)
            finally:
                # Let the abandoned worker end before the loop closes.
                self.release.set()

        return asyncio.run(run())

    def test_stuck_motion_tool_fails_with_the_state_unknown_and_next_step(self):
        context = _Context()
        with self.assertRaises(ToolError) as caught:
            self.call("move_something", context)
        message = str(caught.exception)
        for part in ("did not finish", "NOT cancelled", "may still be moving",
                     "node_status", "node_center_cancel"):
            self.assertIn(part, message)
        self.assertTrue(context.progress, "no progress was reported")
        self.assertIn("still running", context.progress[0][2])

    def test_stuck_read_only_tool_does_not_claim_motion(self):
        with self.assertRaises(ToolError) as caught:
            self.call("look_at_something")
        self.assertIn("nothing was changed", str(caught.exception))
        self.assertNotIn("moving", str(caught.exception))

    def test_quick_results_and_refusals_are_unchanged(self):
        self.assertTrue(self.call("quick"))
        with self.assertRaisesRegex(ToolError, "refused for a reason"):
            self.call("refuses")

    def test_every_server_is_bounded(self):
        for server in (build_node(), build_node(with_cloud=False),
                       build_cloud()):
            self.assertIsInstance(server, deadline.BoundedMCPServer)


class _Clock:
    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class _NeverFinishes:
    def __init__(self):
        self.post_timeout = None

    def post(self, path, body=None, timeout=None):
        self.post_timeout = timeout
        return {"ok": True, "request_id": "r1", "readout_timeout": 20.0}

    def get(self, path, params=None, timeout=None):
        return {"camera": {"last_exposure": {
            "request_id": "r1", "done": False, "phase": "waiting_for_camera"}}}


class ExposeWaitTest(unittest.TestCase):
    def test_many_short_frames_do_not_wait_for_eighteen_minutes(self):
        agent, clock, tools = _NeverFinishes(), _Clock(), {}

        class Server:
            def tool(self, **_):
                return lambda fn: tools.setdefault(fn.__name__, fn)

        hardware.register(Server(), agent)
        with mock.patch.object(hardware, "time", clock), \
                mock.patch.object(hardware, "require_non_production"):
            result = tools["node_expose"](seconds=1.0, count=50)
        self.assertLessEqual(clock.now, hardware.EXPOSE_WAIT_MAX_S + 1)
        self.assertLessEqual(agent.post_timeout, 60.0)
        self.assertFalse(result["done"])
        self.assertIn("node_exposure_result('r1')", result["error"])


if __name__ == "__main__":
    unittest.main()
