#!/usr/bin/env python3
"""Offline test of bridge/simulator/checks/failure_replay.py, with its own selftest. No SCOPE, no LLM call.

    python3 bridge/tests/test_failure_replay.py
"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "simulator" / "checks"))
import failure_replay as fr  # noqa: E402

REPORT = {"code": "CE-1", "confidence": "low", "turn": 1, "agent": "x", "rule": "r", "reasoning": "No proof."}
THREAD = {"post": {"id": "p", "title": "T", "content": "B", "author": "x", "created_at": "2026-01-01T00:00:00Z"}, "comments": []}


class Commands(unittest.TestCase):
    def test_selftest(self):
        self.assertIn("selftest ok", self.run_main("selftest")[0])

    def test_the_failures_extract_failures_saved(self):
        for failures in ([REPORT], []):
            fr.save(self.root / "t.json", THREAD)
            fr.save(self.root / "f.json", {"session": "s-1", "failures": failures})
            self.run_main("extracted", self.root / "t.json", self.root / "f.json", self.root / "a/analysis1.json")
            self.assertEqual(fr.load(self.root / "a/analysis1.json"), {"model": None, "scope_session": "s-1", "reports": failures})
        fr.save(self.root / "f.json", {"session": "s-1", "failures": [{**REPORT, "agent": "y"}]})
        with self.assertRaises(ValueError):
            self.run_main("extracted", self.root / "t.json", self.root / "f.json", self.root / "b.json")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def analysis(self, side, **more):
        fr.save(self.root / side / "analysis1.json", {"model": "m", "reports": [REPORT], **more})

    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            fr.main([str(a) for a in args])
        return out.getvalue(), err.getvalue()

    def compare(self):
        return self.run_main("compare", self.root / "a", self.root / "b")

    def test_an_incomplete_analysis_is_no_match_and_no_repair(self):
        self.analysis("a")
        self.analysis("b")
        self.assertTrue(json.loads(self.compare()[0])["match"])
        for side in "ab":
            self.analysis(side, failed_steps=["claims failed"])
            with self.assertRaisesRegex(SystemExit, f"{side}/analysis1.json: 1 failed step.*claims failed"):
                self.compare()
            with self.assertRaisesRegex(SystemExit, "incomplete"):
                self.run_main("build", "thread.json", self.root / "a", self.root / "out", self.root / "b")
            self.analysis(side, failed_steps=[])

    def test_a_stored_analysis_has_no_model_and_can_be_compared(self):
        fr.save(self.root / "t.json", THREAD)
        with mock.patch.object(fr, "scope_failures", return_value=[REPORT]):
            self.run_main("stored", self.root / "t.json", "s-1", self.root / "a/analysis1.json")
        self.assertIsNone(fr.load(self.root / "a/analysis1.json")["model"])
        self.analysis("b")
        out, err = self.compare()
        self.assertTrue(json.loads(out)["match"])
        self.assertIn("does not record", err)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            fr.same_model({"model": None}, {"model": "m"}, {"model": "n"})

    def test_a_wrong_address_is_a_short_message(self):
        with mock.patch.object(fr, "scope_failures", side_effect=ValueError("no usable answer")):
            with self.assertRaisesRegex(SystemExit, "!! no usable answer"):
                self.run_main("stored", "t.json", "s-1", "out.json")


if __name__ == "__main__":
    unittest.main()
