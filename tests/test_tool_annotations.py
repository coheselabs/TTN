"""Only lookups may be labelled read-only: members approve that group in bulk."""

import asyncio
import unittest

from telescope_mcp.cloud_server import build_server as build_cloud
from telescope_mcp.local_server import build_server as build_node

#: Name fragments of tools that act. None of them may be labelled read-only.
ACTS = ("start", "stop", "set", "cancel", "abort", "open", "close", "move",
        "slew", "nudge", "park", "expose", "delete", "submit", "accept",
        "decline", "resume", "stand_down", "attach", "claim", "rename",
        "disconnect", "connect", "clear", "enqueue", "install", "sync",
        "logout", "sign_in", "add", "update", "mark", "broadcast")


def tools(server):
    return asyncio.run(server.list_tools())


class ToolAnnotationTest(unittest.TestCase):
    def test_read_only_labels(self):
        for server in (build_node(), build_node(with_cloud=False), build_cloud()):
            listed = {t.name: t.annotations for t in tools(server)}
            read_only = {n for n, a in listed.items() if a and a.read_only_hint}
            self.assertIn("diagnose", read_only | ({"diagnose"} - set(listed)))
            for name in read_only - {"star_catalog_status", "node_standdown_status",
                                     "node_horizon_scan_status"}:
                words = f"_{name}_"
                self.assertFalse(
                    [a for a in ACTS if f"_{a}_" in words], name)
            for name in ("node_slew", "node_expose", "member_delete_account"):
                if name in listed:
                    self.assertNotIn(name, read_only)
