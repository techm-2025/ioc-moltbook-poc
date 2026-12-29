#!/usr/bin/env python3
"""The bridge builds its CONCORD runner from the config: the upstream concord-initiator 0.2 script runner."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bridge_service as bs  # noqa: E402
from protocols.concord_script_runner import ConcordScriptRunner  # noqa: E402


class BuildConcordRunnerTests(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)

    @staticmethod
    def _cfg():
        return bs.make_config_from_env()

    def test_the_runner_is_built_from_the_agents_and_state_path(self):
        cfg = self._cfg()
        runner = bs.build_concord_runner(cfg, bus=object())
        self.assertEqual(runner.agents, tuple(cfg.agent_handles))
        self.assertEqual(runner.me, cfg.concord_sender_id)
        self.assertEqual(runner.state_path, cfg.concord_state_path)

    def test_the_bridge_wires_the_script_runner_by_default(self):
        for k, v in (("MOLTBOOK_API_KEY", "test-key"), ("BUS_URL", "http://bus.invalid")):
            os.environ[k] = v
        bridge = bs.MoltbookConcordBridge(bs.make_config_from_env())
        self.assertIsInstance(bridge.concord, ConcordScriptRunner)


if __name__ == "__main__":
    unittest.main(verbosity=2)
