#!/usr/bin/env python3
"""Offline test of the persona service's scenarios (bridge/simulator/personas/scenario.py): what scenario.env and compose.yml hold, the
file layout, and what is never replaced without force. No LLM, bus or Moltbook call is made.

    python3 bridge/tests/test_scenario.py
"""
import contextlib
import copy
import io
import re
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from simulator.personas import persona_service as ps, scenario as sc  # noqa: E402

SAVED = HERE / "fixtures" / "persona_render.txt"
DOC = {"post": {"id": "p-persona-1", "title": "Should a backup job run when its restore test is stale?", "submolt": "ops",
                "author": "asker", "url": ""},
       "unsettled": "Whether a stale restore test stops the backup.",
       "accord": {"key_terms": ["restore test", "stale, by age"], "required_knowledge": ["When is a test stale|really"],
                  "objective_clauses": ["A backup records its restore test"]},
       "concord": {"x_reject": "backups nobody can restore", "x_ideal": "every backup tied to a recent restore"},
       "personas": [{"id": "alice_ops", "handle": "Alice_Ops"}, {"id": "bob_smith", "handle": "bob.smith"}]}


class RenderTest(unittest.TestCase):
    def test_same_files_as_saved(self):
        """Byte for byte as when fixtures/persona_render.txt was saved."""
        got = sc.render_scenario_env(DOC, "backup1") + sc.render_compose(DOC, "backup1", 8700)
        self.assertEqual(got, SAVED.read_text(encoding="utf-8"))

    def test_scenario_env_reads_like_run_scenario(self):
        lines = sc.render_scenario_env(DOC, "backup1").splitlines()
        for line in lines:
            self.assertTrue(line == "" or line.startswith("#") or re.match(r"[A-Z_]+=", line), line)
        self.assertIn("ACCORD_KEY_TERMS=restore test,stale; by age", lines)              # no comma inside a term
        self.assertIn("ACCORD_REQUIRED_KNOWLEDGE=When is a test stale/really", lines)    # no '|' inside an item


class FilesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for p in DOC["personas"]:
            for name in ("SOUL.md", "skills/discussion-topic/SKILL.md"):
                path = self.root / "agents/hermes" / p["id"] / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("written once\n")

    def put(self, name, text):
        path = self.root / "scenarios" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def test_layout_and_ports(self):
        self.put("other/compose.yml", '      - "127.0.0.1:8661:9119"\n')
        for _ in range(2):                                       # its own files may be written again
            written = sc.write_files(DOC, "backup1", str(self.root))
            self.assertEqual([str(Path(p).relative_to(self.root)) for p in written],
                             ["scenarios/backup1/compose.yml", "scenarios/backup1/scenario.env"])
        self.assertEqual(re.findall(r"127\.0\.0\.1:(\d+):9119", Path(written[0]).read_text()), ["8671", "8672"])
        self.assertEqual({p.read_text() for p in self.root.glob("agents/hermes/**/*.md")}, {"written once\n"})

    def test_render_command(self):
        sc.save_doc(DOC, str(self.root), "backup1")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ps.main(["render", "--scenario", "backup1", "--root", str(self.root), "--port", "8800"]), 0)
        self.assertIn("127.0.0.1:8800:9119", (self.root / "scenarios/backup1/compose.yml").read_text())
        self.assertEqual(sc.load_doc(str(self.root), "backup1"), DOC)

    def test_a_scenario_written_by_hand_is_not_replaced(self):
        path = self.put("hand/compose.yml", "services: {}\n")
        with self.assertRaisesRegex(FileExistsError, "scenarios/hand/compose.yml"):
            sc.write_files(DOC, "hand", str(self.root))
        self.assertEqual(path.read_text(), "services: {}\n")
        sc.write_files(DOC, "hand", str(self.root), force=True)
        self.assertIn(sc.GENERATED_MARK, path.read_text())

    def test_what_is_refused(self):
        with self.assertRaisesRegex(ValueError, "scenario name"):
            sc.write_files(DOC, "Bad Name", str(self.root))
        for change, why in ((lambda d: d["personas"].pop(), "at least two"), (lambda d: d["post"].pop("id"), "no post id"),
                            (lambda d: d["personas"][0].pop("handle"), "alice_ops has no handle"),
                            (lambda d: d["personas"][0].update(id="nobody"), "nobody has no SOUL.md or no skill"),
                            (lambda d: d["concord"].pop("x_ideal"), "no concord.x_ideal")):
            doc = copy.deepcopy(DOC)
            change(doc)
            with self.assertRaisesRegex(ValueError, why):
                sc.write_files(doc, "backup1", str(self.root))
        self.assertFalse((self.root / "scenarios").exists())


if __name__ == "__main__":
    unittest.main()
