#!/usr/bin/env python3
"""`PROTOCOL_DRIVER` selects the CONCORD runner the bridge builds: `scripts` (default) is
`ConcordScriptRunner`, driving the real concord-initiator 0.2.0 script. `legacy` (the 0.3.0
`ConcordRunner`) was dropped once the agents moved to the 0.2 receiver script (Task 5): `ConcordRunner`'s
vendored `ioc_concord` 0.3.0 `Agent` cannot talk to it, so asking for `legacy` fails clearly instead of
building a runner that would silently never get a reply.

    python3 -m unittest tests.test_protocol_driver -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bridge_service as bs  # noqa: E402
from concord_script_runner import ConcordScriptRunner  # noqa: E402


class ProtocolDriverTests(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)

    @staticmethod
    def _cfg(driver=None):
        os.environ.pop("PROTOCOL_DRIVER", None)
        if driver is not None:
            os.environ["PROTOCOL_DRIVER"] = driver
        return bs.make_config_from_env()

    def test_default_driver_is_scripts(self):
        self.assertEqual(self._cfg().protocol_driver, "scripts")

    def test_unset_protocol_driver_builds_the_script_runner(self):
        runner = bs.build_concord_runner(self._cfg(), bus=object())
        self.assertIsInstance(runner, ConcordScriptRunner)

    def test_explicit_scripts_builds_the_script_runner(self):
        runner = bs.build_concord_runner(self._cfg("scripts"), bus=object())
        self.assertIsInstance(runner, ConcordScriptRunner)

    def test_legacy_is_dropped_with_a_clear_error(self):
        with self.assertRaisesRegex(ValueError, "legacy"):
            bs.build_concord_runner(self._cfg("legacy"), bus=object())

    def test_unknown_driver_raises_a_clear_error(self):
        with self.assertRaisesRegex(ValueError, "bogus"):
            bs.build_concord_runner(self._cfg("bogus"), bus=object())

    def test_the_runner_is_built_from_the_agents_and_state_path(self):
        cfg = self._cfg()
        runner = bs.build_concord_runner(cfg, bus=object())
        self.assertEqual(runner.agents, tuple(cfg.agent_handles))
        self.assertEqual(runner.me, cfg.concord_sender_id)
        self.assertEqual(runner.state_path, cfg.concord_state_path)

    def test_the_bridge_wires_the_script_runner_by_default(self):
        os.environ.pop("PROTOCOL_DRIVER", None)
        for k, v in (("MOLTBOOK_API_KEY", "test-key"), ("BUS_URL", "http://bus.invalid")):
            os.environ[k] = v
        bridge = bs.MoltbookConcordBridge(bs.make_config_from_env())
        self.assertIsInstance(bridge.concord, ConcordScriptRunner)


if __name__ == "__main__":
    unittest.main(verbosity=2)
