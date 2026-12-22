"""Issue #370: a session must not end with the arm left open by default."""

import unittest
from unittest.mock import MagicMock

from telescope_mcp.client import AgentClient
from telescope_mcp.local_server import END_OF_SESSION, build_server
from tests.test_mcp_guards import call


class PutAwayGuidanceTest(unittest.TestCase):
    def setUp(self):
        self.agent = MagicMock(spec=AgentClient)
        self.agent.get.return_value = {}
        self.agent.post.return_value = {"released": True}
        self.agent.delete.return_value = {"ok": True}
        self.server = build_server(agent=self.agent, with_cloud=False)

    def test_both_servers_say_to_put_the_telescope_away(self):
        cloud = build_server(agent=self.agent, client=MagicMock())
        for server in (self.server, cloud):
            self.assertIn(END_OF_SESSION, server.instructions)
        self.assertIn("leave the\n    telescope alone", END_OF_SESSION)

    def test_release_and_schedule_abort_remind(self):
        for name in ("node_release_control", "node_schedule_abort"):
            ok, out = call(self.server, name)
            self.assertTrue(ok, out)
            self.assertIn("before_you_finish", out)

    def test_forced_release_does_not_remind(self):
        ok, out = call(self.server, "node_release_control",
                       {"force": True, "confirm": True})
        self.assertTrue(ok, out)
        self.assertNotIn("before_you_finish", out)

    def test_reminding_never_moves_the_telescope(self):
        call(self.server, "node_release_control")
        call(self.server, "node_schedule_abort")
        call(self.server, "sky_tour", {"action": "stop"})
        self.assertEqual([c.args[0] for c in self.agent.post.call_args_list],
                         ["/api/control/release"])
        self.assertEqual([c.args[0] for c in self.agent.delete.call_args_list],
                         ["/api/schedule/abort"])


if __name__ == "__main__":
    unittest.main()
