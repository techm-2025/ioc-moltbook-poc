"""ACCORD (AccordRunner driving the vendored merge script) and the full ACCORD -> CONCORD flow, against four
participants with scripted models on an in-memory bus. Run from v3/bridge:  python3 tests/test_accord_runner.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
V3 = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(V3, "vendor"))
sys.path.insert(0, os.path.join(V3, "hermes", "agents", "common", "plugins", "concord_room"))
sys.path.insert(0, os.path.join(V3, "hermes", "tests"))
os.environ["ACCORD_EMBEDDING"] = "off"

from accord_runner import AccordRunner, parse_reply, render_contract, wrap_request  # noqa: E402
from concord_runner import ConcordRunner  # noqa: E402
from test_concord_node import NAMES, AccordFakeModel  # noqa: E402
from test_concord_runner import MemBus, Participants  # noqa: E402

KEY_TERMS = ["out-of-pocket cost", "scholarship renewal"]
RK = ["Yearly cost of each option", "Scholarship renewal terms", "Internship outcomes", "Campus life"]
OC = ["The student can afford the option", "The student has job prospects", "Campus life is supported", "Aid is protected"]
TASK = "Choose NYU (no aid) or ASU ($25k/yr scholarship)"


def accord_models(**kw):
    ratings = {n: {"safeguards": 85, "ASU": 85, "NYU": 80} for n in NAMES}
    seeds = {n: "ASU with scholarship" for n in NAMES}
    return {n: AccordFakeModel(n, ratings[n], seeds[n], "unused", 85, **({"accord_bad_first": kw.get("bad_first", 0)} if n == "careermax" else {}))
            for n in NAMES}


def run_accord(models, **kw):
    bus = MemBus()
    parts = Participants(bus, models)
    parts.start()
    try:
        runner = AccordRunner(bus, NAMES, state_path=os.path.join(tempfile.mkdtemp(), "accord.json"), poll_seconds=0.05,
                              reply_timeout=kw.get("reply_timeout", 20), resends=kw.get("resends", 1), overall_timeout=60)
        result = runner.run(TASK, KEY_TERMS, RK, OC)
    finally:
        parts.stop.set()
        parts.join(timeout=3)
    return result, bus


class AccordTests(unittest.TestCase):
    def test_envelope_helpers(self):
        text = wrap_request("careermax", "convene:careermax:0", "<accord-delivery state=\"s\" check=\"c\"></accord-delivery>\n\nCONVENE_REQUEST")
        self.assertIn('to="careermax"', text)
        self.assertIsNone(parse_reply(text))
        self.assertEqual(parse_reply('<accord-reply from="a" id="x:a:0">\nbody\n</accord-reply>'), ("a", "x:a:0", "body"))

    def test_accord_locks_a_contract(self):
        models = accord_models()
        result, bus = run_accord(models)
        self.assertEqual(result["status"], "locked", result.get("error"))
        c = result["contract"]
        self.assertEqual(c["status"], "INTENT-LOCKED")
        self.assertEqual({r["identity"] for r in c["roster"]}, set(NAMES))
        self.assertTrue(any(a["support"] == 4 for a in c["problem_frame"]))          # all four stated the shared objective
        self.assertEqual({g["term"] for g in c["glossary"]}, set(KEY_TERMS))
        self.assertTrue(c["verifiable_objective"]["checks"])
        text = render_contract(c)
        self.assertIn("Shared problem frame", text)
        self.assertIn("Choose between NYU and Arizona State University", text)
        for m in models.values():                                                    # the model got the upstream handlers
            self.assertTrue(m.accord_prompts and "CONVENE_REQUEST" in m.accord_prompts[0])
            self.assertNotIn("<accord-delivery", m.accord_prompts[0].split("=== Request ===")[1])   # delivery line is code's job

    def test_replies_echo_the_delivery_line_that_the_script_checks(self):
        result, bus = run_accord(accord_models())
        replies = [parse_reply(m["text"]) for m in bus.msgs if parse_reply(m["text"])]
        self.assertTrue(replies)
        for agent, rid, body in replies:
            self.assertTrue(body.startswith("<accord-delivery"), (agent, rid))
        self.assertEqual(result["status"], "locked")

    def test_a_prose_reply_is_retried_by_the_agent(self):
        result, _ = run_accord(accord_models(bad_first=1))
        self.assertEqual(result["status"], "locked", result.get("error"))

    def test_unresolved_clarify_moves_on_to_verify(self):
        """Upstream's self-driving `handle` stays in CLARIFY (nobody left to ask) while a term is still ambiguous."""
        import json as _json
        path = os.path.join(tempfile.mkdtemp(), "accord.json")
        runner = AccordRunner(MemBus(), NAMES, state_path=path, reply_timeout=5, overall_timeout=10)
        runner._cli("init", "--specialists", ",".join(NAMES), "--key-terms", "t", "--task", "x")
        st = _json.load(open(path))
        st.update(roster=[{"identity": n, "roles": ["r"], "capabilities": ["c"], "access_scopes": ["s"], "holdings_summary": "h"}
                          for n in NAMES],
                  frame_rounds=2, glossary=[{"term": "t", "status": "flagged", "variants": []}],
                  clarify_terms=[{"term": "t", "agents": ["a", "b"], "units": ["x", "y"], "sim": 0.6}],
                  required_knowledge=RK, objective_clauses=OC)
        st["handle_replies"]["clarify"] = {n: "{}" for n in NAMES}
        _json.dump(st, open(path, "w"))
        phase, msgs = runner._move_past_clarify()
        self.assertEqual(phase, "verify")
        self.assertEqual(set(msgs), set(NAMES))
        self.assertIn("VERIFY_REQUEST", msgs[NAMES[0]])
        after = _json.load(open(path))
        self.assertEqual(after["clarify_terms"], [])
        self.assertTrue(any("clarify_unresolved" in str(d) for d in after["defects"]))

    def test_a_silent_agent_fails_accord(self):
        models = accord_models()

        async def silent(prompt, run_id):
            await asyncio.sleep(3600)
        models["studentlife"] = silent
        result, _ = run_accord(models, reply_timeout=1.5, resends=1)
        self.assertEqual(result["status"], "failed")
        self.assertIn("studentlife", result["error"])

    def test_accord_then_concord_carries_the_contract_into_the_context(self):
        models = accord_models()
        bus = MemBus()
        parts = Participants(bus, models)
        parts.start()
        try:
            acc = AccordRunner(bus, NAMES, state_path=os.path.join(tempfile.mkdtemp(), "a.json"), poll_seconds=0.05,
                               reply_timeout=20, overall_timeout=60)
            res = acc.run(TASK, KEY_TERMS, RK, OC)
            self.assertEqual(res["status"], "locked", res.get("error"))
            context = TASK + "\n\nIntent agreed by the agents before negotiating (ACCORD):\n" + render_contract(res["contract"])
            payload = ConcordRunner(bus, NAMES, poll_seconds=0.05, overall_timeout=60,
                                    state_path=os.path.join(tempfile.mkdtemp(), "c.json")).run(
                {"id": "t"}, context, "bad outcome", "good outcome",
                params={"satisfaction_threshold": "0.6", "B": 3, "timeout": 10, "retries": 1})
        finally:
            parts.stop.set()
            parts.join(timeout=3)
        self.assertEqual(payload["status"], "session_complete")
        init = next(m["text"] for m in bus.msgs if "<concord-init " in m["text"])
        self.assertIn("Shared problem frame", init)
        concord_prompt = next(p for p in models["careermax"].prompts if "How you decide together" in p)
        self.assertIn("Choose between NYU and Arizona State University", concord_prompt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
