"""Vendoring check for CONCORD 0.2: the concord-initiator and concord-receiver 0.2.0 skill scripts
(upstream commit `22d36f8`) and the ioc-concord 0.1.0 library (upstream commit `fb0b674`) are vendored
under `vendor/concord-0.2/`, found via `skill_calls.concord02_path`, runnable, and self-contained (each
skill script bundles its own copy of ioc_concord 0.1.0 inline, so it needs nothing on PYTHONPATH and runs
fine with `python3 -I`).

    python3 -m unittest tests.test_vendor_concord02 -v     # from bridge/
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from skill_calls import concord02_path  # noqa: E402

DIRECT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "direct"))


class ConcordPathTest(unittest.TestCase):
    def test_initiator_path_exists(self):
        path = concord02_path("initiator")
        self.assertTrue(os.path.isfile(path), path)
        self.assertEqual(os.path.basename(path), "concord_initiator.py")

    def test_receiver_path_exists(self):
        path = concord02_path("receiver")
        self.assertTrue(os.path.isfile(path), path)
        self.assertEqual(os.path.basename(path), "concord_receiver.py")

    def test_rejects_unknown_kind(self):
        with self.assertRaises(ValueError):
            concord02_path("merger")


class InitiatorScriptTest(unittest.TestCase):
    def test_init_help_exits_zero_and_mentions_agents(self):
        completed = subprocess.run(
            [sys.executable, concord02_path("initiator"), "init", "--help"],
            capture_output=True, text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("--agents", completed.stdout)

    def test_self_contained_runs_isolated(self):
        """The script bundles its own copy of ioc_concord 0.1.0 (no runtime `import ioc_concord`), so it
        needs no PYTHONPATH and runs under `-I` (ignores the environment and site packages)."""
        with open(concord02_path("initiator"), encoding="utf-8") as fh:
            source = fh.read()
        self.assertNotIn("\nimport ioc_concord", source)
        self.assertNotIn("from ioc_concord", source)
        completed = subprocess.run(
            [sys.executable, "-I", concord02_path("initiator"), "init", "--help"],
            capture_output=True, text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)


class ReceiverScriptTest(unittest.TestCase):
    def test_help_lists_handle_and_answer(self):
        completed = subprocess.run(
            [sys.executable, concord02_path("receiver"), "--help"],
            capture_output=True, text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("handle", completed.stdout)
        self.assertIn("answer", completed.stdout)

    def test_self_contained_runs_isolated(self):
        with open(concord02_path("receiver"), encoding="utf-8") as fh:
            source = fh.read()
        self.assertNotIn("\nimport ioc_concord", source)
        self.assertNotIn("from ioc_concord", source)
        completed = subprocess.run(
            [sys.executable, "-I", concord02_path("receiver"), "--help"],
            capture_output=True, text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)


class VendoredLibraryTest(unittest.TestCase):
    """The vendored ioc-concord 0.1.0 package itself (not imported by the self-contained scripts, but
    vendored as the source of truth for them, per vendor/README.md)."""

    def test_ioc_concord_0_1_0_is_importable_with_its_own_version(self):
        candidates = [
            os.path.join(DIRECT, "bridge", "_vendor", "concord-0.2", "ioc_concord"),
            os.path.join(DIRECT, "vendor", "concord-0.2", "ioc_concord"),
        ]
        pkg_dir = next((c for c in candidates if os.path.isdir(c)), None)
        self.assertIsNotNone(pkg_dir, f"no ioc_concord package under {candidates}")

        init_path = os.path.join(pkg_dir, "__init__.py")
        self.assertTrue(os.path.isfile(init_path), init_path)
        spec = importlib.util.spec_from_file_location("ioc_concord_0_1_0", init_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(module.__version__, "0.1.0")


if __name__ == "__main__":
    unittest.main()
