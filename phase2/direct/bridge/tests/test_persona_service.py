#!/usr/bin/env python3
"""Offline test of the persona service (bridge/personas/persona_service.py) with a scripted model. No LLM or Moltbook call.

    python3 bridge/tests/test_persona_service.py
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from personas import persona_service as ps  # noqa: E402

REPLY = "one two three four five six seven eight nine"
THREAD = {"post": {"id": "p", "title": "T", "content": "Body.", "author": "x", "created_at": "2026-01-01T00:00:00Z"},
          "comments": [
              {"id": "a", "parent_id": "p", "author": "y", "content": REPLY, "created_at": "2026-01-01T00:01:00Z"},
              {"id": "b", "parent_id": "a", "author": "x", "content": "Two.", "created_at": "2026-01-01T00:02:00Z"}]}
REPORT = {"code": "CE-1", "confidence": "low", "turn": 2, "agent": "y", "rule": "CE-1 missing", "reasoning": "No\nproof."}


def text(who):
    return "\n\n".join(f"# {p}\n{who} {n}" for n, p in enumerate(ps.PARTS))


def setUpModule():
    """Made-up definitions: SCOPE's own file is not part of this repository."""
    tmp = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(tmp.cleanup)
    path = Path(tmp.name, "failures.json")
    path.write_text(json.dumps({"failures": [{"code": "CE-1", "name": "Test code", "summary": "Made up.", "heuristic": "Look."}]}))
    patch = mock.patch.object(ps, "DEFINITIONS", path)
    patch.start()
    unittest.addModuleCleanup(patch.stop)


GOOD = f"=== BRIEF ===\nB\n=== x ===\n{text('X')}\n=== y ===\n{text('Y')}"


class Model:
    def __init__(self, *answers):
        self.answers, self.seen = list(answers), []

    def __call__(self, system, user):
        self.seen.append(user)
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


class Create(unittest.TestCase):
    def test_one_skill_per_agent_and_the_whole_input(self):
        model = Model(GOOD)
        self.assertEqual(ps.create(THREAD, [REPORT], model), {"x": text("X"), "y": text("Y")})
        for part in ("Turn 2 @y (answers turn 1)", "Turn 3 @x (answers turn 2)", "- low, turn 2, @y [CE-1 missing]: No proof.",
                     "How to recognise it:", "The handles are: x, y."):
            self.assertIn(part, model.seen[0])

    def test_a_bad_draft_is_sent_back_with_the_reason(self):
        for bad, why in ((GOOD.replace("Y 4", REPLY), "y copies the original"), ("=== x ===\nX", "no block for y"),
                         (GOOD.replace("Y 4", "word " * 501), "over the limit of 500"),
                         (GOOD.replace("# What you know\nY", "Y"), "y: it needs exactly these parts")):
            model = Model(bad, GOOD)
            self.assertEqual(ps.create(THREAD, [REPORT], model)["y"], text("Y"))
            self.assertIn(why, model.seen[1])

    def test_a_round_to_repair_goes_between_the_failures_and_the_output_format(self):
        model = Model(GOOD)
        ps.create(THREAD, [REPORT], model, repair="# The round to repair\n\nX")
        self.assertRegex(model.seen[0], r"(?s)No proof\..*\n\n# The round to repair\n\nX\n\n# Output format.*what you changed")
        self.assertNotIn("How to recognise it", ps.inventory([REPORT], short=True))

    def test_gives_up(self):
        model = Model("nothing")
        with self.assertRaisesRegex(ValueError, "no usable skills"):
            ps.create(THREAD, [REPORT], model)
        self.assertEqual(len(model.seen), ps.ATTEMPTS)

    def test_missing_definitions_stop_it_before_asking_the_model(self):
        model = Model(GOOD)
        with mock.patch.object(ps, "DEFINITIONS", Path("/nowhere/failures.json")):
            with self.assertRaisesRegex(ValueError, "/nowhere/failures.json.*README"):
                ps.create(THREAD, [REPORT], model)
        self.assertEqual(model.seen, [])

    def test_refuses_failures_that_do_not_fit_before_asking_the_model(self):
        for reports in ([], [dict(REPORT, agent="x")], [dict(REPORT, turn=9)], [{"code": "CE-1"}], [dict(REPORT, code="ZZ-9")]):
            model = Model(GOOD)
            with self.assertRaises(ValueError):
                ps.create(THREAD, reports, model)
            self.assertEqual(model.seen, [])


class Scope(unittest.TestCase):
    MESSAGES = [{"edge_type": "agent", "execution_id": "agentcall:1", "agent_name": "x"},
                {"edge_type": "llm", "execution_id": "llmcall:1", "agent_name": "x"},
                {"edge_type": "agent", "execution_id": "agentcall:2", "agent_name": "y"}]
    ROW = {"code": "CE-1", "level": "risk", "confidence": "low", "rule": "CE-1 missing", "reasoning": "No proof.",
           "call": "llmcall:2", "agent_call": "agentcall:2"}

    def fetch(self, *rows, session="s-1"):
        with mock.patch("requests.Session") as http:
            http.return_value.post.return_value.json.return_value = {"results": [dict(r) for r in rows]}
            http.return_value.get.return_value.json.return_value = {"messages": self.MESSAGES}
            return ps.scope_failures(session)

    def test_a_failure_gets_the_turn_and_agent_of_its_call(self):
        got = self.fetch(self.ROW, dict(self.ROW, call="agentcall:1", agent_call=None), dict(self.ROW, call=None, agent_call=None))
        self.assertEqual([(r["turn"], r["agent"]) for r in got], [(2, "y"), (1, "x"), (None, "")])
        self.assertNotIn("call", got[0])
        ps.check_reports(THREAD, got)

    def test_refuses_what_it_cannot_place(self):
        for rows, session in (([], "s-1"), ([dict(self.ROW, agent_call="agentcall:9")], "s-1"), ([self.ROW], "s'}) DELETE n")):
            with self.assertRaises(ValueError):
                self.fetch(*rows, session=session)


class Files(unittest.TestCase):
    def run_in(self, root, *args, model=None):
        with contextlib.redirect_stdout(io.StringIO()):
            return ps.main([*args, "--root", str(root)], model)

    def test_create_writes_a_soul_and_a_skill_and_does_not_replace_without_force(self):
        with tempfile.TemporaryDirectory() as tmp:
            t, f, agents = Path(tmp, "t.json"), Path(tmp, "f.json"), Path(tmp, "hermes/agents")
            t.write_text(json.dumps(THREAD))
            f.write_text(json.dumps({"reports": [REPORT]}))
            args = ["create", "--thread", str(t), "--failures", str(f)]
            self.run_in(tmp, *args, model=Model(GOOD))
            self.assertEqual(sorted(p.name for p in agents.iterdir()), ["x", "y"])
            again = Model(GOOD.replace("Y 0", "New"))
            with self.assertRaises(FileExistsError):
                self.run_in(tmp, *args, model=again)
            self.assertEqual(again.seen, [])
            (agents / "y/skills/discussion-style").mkdir()
            self.run_in(tmp, *args, "--force", model=again)
            self.assertEqual([p.name for p in (agents / "y/skills").iterdir()], ["discussion-topic"])
            self.assertIn("New", (agents / "y/SOUL.md").read_text())

    def test_split_keeps_every_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            texts = Path(tmp, "texts")
            texts.mkdir()
            (texts / "Some_One.md").write_text(text("S") + "\n")
            (texts / "BRIEF.md").write_text("not an agent")
            self.run_in(tmp, "split", "--texts", str(texts), "--prefix", "p_")
            agent = Path(tmp, "hermes/agents/p_some_one")
            soul, skill = (agent / "SOUL.md").read_text(), (agent / "skills/discussion-topic/SKILL.md").read_text()
            front, body = skill.split("---\n\n", 1)
            self.assertEqual(soul + "\n" + body, text("S") + "\n")
            self.assertTrue(body.startswith("# What you know\n"))
            self.assertNotIn("What you know", soul)
            self.assertIn("name: discussion-topic\n", front)

    def test_a_curly_apostrophe_and_a_heading_word_in_a_line_are_fine(self):
        t = text("S").replace("you're", "you\u2019re").replace("S 0", "What you know is little.")
        self.assertTrue(ps.split(t)[1].startswith("# What you know\n"))

    def test_ids_that_clash(self):
        for handles in (["Bob", "bob"], ["common"]):
            with self.assertRaises((ValueError, FileExistsError)):
                ps.folders(handles, Path("/nowhere"))


if __name__ == "__main__":
    unittest.main()
