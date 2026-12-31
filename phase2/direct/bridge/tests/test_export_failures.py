"""scripts/export_failures.py: counts, and refusing a session of another application. No SCOPE needed.

    python3 bridge/tests/test_export_failures.py
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import export_failures as e  # noqa: E402

FAILURES = [{"code": "CE-1", "confidence": "high"}, {"code": "CE-1", "confidence": "low"}, {"code": "DC-3", "confidence": "high"}]


class Export(unittest.TestCase):
    def export(self, sessions):
        with mock.patch.object(e, "scope_failures", return_value=FAILURES), mock.patch.object(e.requests, "Session") as http:
            http.return_value.get.return_value.json.return_value = {"sessions": [{"sessionId": s} for s in sessions]}
            return e.export("app", "s1")

    def test_counts(self):
        got = self.export(["s1"])
        self.assertEqual((got["total"], got["by_confidence"]), (3, {"high": 2, "low": 1}))
        self.assertEqual(got["by_code"], {"CE-1": {"high": 1, "low": 1}, "DC-3": {"high": 1}})
        self.assertEqual(got["failures"], FAILURES)

    def test_session_of_another_application(self):
        with self.assertRaises(ValueError):
            self.export([])


if __name__ == "__main__":
    unittest.main()
