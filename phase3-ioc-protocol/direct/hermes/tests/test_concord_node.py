"""Four ConcordNode participants + an initiator over an in-memory broadcast, with scripted "models".

No Hermes, no network, no LLM. Run from phase3-ioc-protocol/direct/:

    python3 -m unittest hermes.tests.test_concord_node -v      (or: python3 hermes/tests/test_concord_node.py)

Needs only the standard library; ioc_concord comes from vendor/ (added to sys.path below).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
V3 = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, os.path.join(V3, "vendor"))
sys.path.insert(0, os.path.join(V3, "hermes", "agents", "common", "plugins", "concord_room"))

from ioc_concord.agent import Agent  # noqa: E402
from node import ConcordNode, extract_json  # noqa: E402

NAMES = ["financeguard", "careermax", "studentlife", "riskanalyst"]
WHY = "Reasoning that is long enough to count as real reasoning about this candidate, judged from my own role only."


class FakeModel:
    """Answers each task from a table of keyword -> raw rating, and records what it was asked."""

    def __init__(self, name, ratings, seed, repair_text, repair_raw, glitches=0):
        self.name, self.ratings, self.seed = name, ratings, seed
        self.repair_text, self.repair_raw = repair_text, repair_raw
        self.glitches = glitches            # replies to ruin first, to exercise the refusal/retry path
        self.prompts = []

    def raw(self, text):
        for kw, v in self.ratings.items():
            if kw in text:
                return v
        return 50

    async def __call__(self, prompt, run_id):
        self.prompts.append(prompt)
        if self.glitches > 0:
            self.glitches -= 1
            return "Sure! Here is my thinking, without any JSON."
        if '"raw_reject"' in prompt.rsplit("ANSWER FORMAT", 1)[-1]:
            return json.dumps({"raw_reject": 10, "raw_ideal": 95, "candidate": self.seed,
                               "rationale": "Rationale: " + WHY, "raw": self.raw(self.seed), "reasoning": WHY})
        if '"scores"' in prompt.rsplit("ANSWER FORMAT", 1)[-1]:
            found = re.findall(r"^candidate (\S+) \(proposed by [^)]*\): (.*)$", prompt, re.M)
            return "```json\n" + json.dumps({"scores": [{"id": i, "raw": self.raw(t), "reasoning": WHY} for i, t in found]}) + "\n```"
        return json.dumps({"candidate": self.repair_text, "rationale": "Repair: " + WHY, "raw": self.repair_raw, "reasoning": WHY})


class AccordFakeModel(FakeModel):
    """FakeModel that also answers ACCORD phase requests with canned, valid JSON (the lens decides what each agent holds)."""

    LENS = {"financeguard": "cost", "careermax": "careers", "studentlife": "campus", "riskanalyst": "risk"}

    def __init__(self, *a, accord_bad_first=0, **kw):
        super().__init__(*a, **kw)
        self.accord_prompts = []
        self.accord_bad_first = accord_bad_first

    @staticmethod
    def _json_after(label, text):
        m = re.search(label + r":\s*(\[\]|\[.*?\n\])", text, re.S)
        return json.loads(m.group(1)) if m else []

    async def __call__(self, prompt, run_id):
        if "ACCORD receiver handlers" not in prompt:
            return await super().__call__(prompt, run_id)
        self.accord_prompts.append(prompt)
        if self.accord_bad_first > 0:
            self.accord_bad_first -= 1
            return "I would be glad to help, but here is prose instead."
        req = prompt.split("=== Request ===", 1)[1]
        me, lens = self.name, self.LENS[self.name]
        if "CONVENE_REQUEST" in req:
            out = {"agent": me, "roles": [lens + " specialist"], "capabilities": ["assess " + lens], "access_scopes": [lens + " data"],
                   "holdings_summary": "knows about " + lens}
        elif "FRAME_REQUEST" in req:
            out = {"agent": me, "atoms": [{"text": "Choose between NYU and Arizona State University", "type": "objective"},
                                          {"text": f"Judge the options on {lens} only", "type": "constraint"}]}
        elif "GROUND_REQUEST" in req:
            terms = self._json_after("KEY_TERMS", req)
            out = {"agent": me, "units": {t: "US dollars per year" for t in terms}}
        elif "CLARIFY_REQUEST" in req:
            out = {"agent": me, "term": "term", "extended_definition": "a fuller definition", "distinguishing_context": "used in " + lens}
        else:  # VERIFY_REQUEST
            required = self._json_after("REQUIRED_KNOWLEDGE", req)
            clauses = self._json_after("OBJECTIVE_CLAUSES", req)
            idx = list(self.LENS).index(me)
            holds = required[idx:idx + 1]
            out = {"agent": me, "holds": holds, "checks": [{"criterion": f"{lens} evidence is stated for both options", "covers": clauses[idx:idx + 1]}]}
        return json.dumps(out)


class Net:
    """In-memory broadcast: every message reaches every other node, in order."""

    def __init__(self):
        self.nodes = {}
        self.initiator = None
        self.log = []
        self.q = asyncio.Queue()

    async def post(self, sender, text):
        self.log.append((sender, text))
        await self.q.put((sender, text))

    async def pump(self):
        while True:
            sender, text = await self.q.get()
            for name, node in self.nodes.items():
                if name != sender:
                    await node.on_message(text)
            if self.initiator is not None and sender != "bridge":
                for out in self.initiator.receive(text).send:
                    await self.post("bridge", out)


async def run_scenario(models, budget, tau="0.6", timeout=5):
    net = Net()
    tmp = tempfile.mkdtemp()
    for name in NAMES:
        async def bc(text, name=name):
            await net.post(name, text)
        net.nodes[name] = ConcordNode(name, bc, models[name], store_path=os.path.join(tmp, f"{name}.json"))
    bridge = Agent("bridge")
    net.initiator = bridge
    step = bridge.start(NAMES, "Choose NYU (no aid) or ASU ($25k/yr scholarship)", "heavy debt, no job leads, lost aid",
                        "no debt, strong placement, thriving, safe renewal",
                        {"type": "string", "description": "a recommendation: the school and the conditions"},
                        params={"satisfaction_threshold": tau, "B": budget, "timeout": timeout, "retries": 1})
    tasks = [asyncio.create_task(net.pump())] + [asyncio.create_task(n.run_forever(poll=0.05)) for n in net.nodes.values()]
    try:
        for text in step.send:
            await net.post("bridge", text)
        for _ in range(400):                                    # up to ~20 s
            await asyncio.sleep(0.05)
            rep = bridge.report()
            if rep and rep.get("outcome"):
                break
        await asyncio.sleep(0.3)                                # let the confirmations settle
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return net, bridge, {n: node.reports for n, node in net.nodes.items()}


def models_split(glitch_for=None):
    ratings = {
        "financeguard": {"safeguards": 85, "ASU": 90, "NYU": 20},
        "careermax": {"safeguards": 85, "ASU": 30, "NYU": 80},
        "studentlife": {"safeguards": 85, "ASU": 40, "NYU": 80},
        "riskanalyst": {"safeguards": 85, "ASU": 20, "NYU": 40},
    }
    seeds = {"financeguard": "ASU with scholarship", "careermax": "NYU", "studentlife": "NYU", "riskanalyst": "ASU only if safe"}
    return {n: FakeModel(n, ratings[n], seeds[n], "ASU with renewal safeguards and career fund", 85,
                         glitches=1 if n == glitch_for else 0) for n in NAMES}


class ConcordNodeTests(unittest.TestCase):
    def test_extract_json(self):
        self.assertEqual(extract_json('x ```json\n{"a": 1}\n``` y'), {"a": 1})
        self.assertEqual(extract_json('{"a": {"b": 2}} trailing'), {"a": {"b": 2}})
        self.assertIsNone(extract_json("no json here"))
        self.assertIsNone(extract_json("[1, 2]"))

    def test_success_on_seeds(self):
        happy = {n: {"ASU": 85, "NYU": 75} for n in NAMES}
        models = {n: FakeModel(n, happy[n], "ASU with scholarship", "unused", 90) for n in NAMES}
        net, bridge, reports = asyncio.run(run_scenario(models, budget=3))
        self.assertEqual(bridge.report()["outcome"], "SUCCESS")
        for n in NAMES:
            (rep,) = reports[n].values()
            self.assertEqual(rep["outcome"], "SUCCESS")
            self.assertEqual(rep["rounds"], 0)

    def test_success_after_repair_and_all_agree(self):
        net, bridge, reports = asyncio.run(run_scenario(models_split(), budget=3))
        rep = bridge.report()
        self.assertEqual(rep["outcome"], "SUCCESS", rep)
        self.assertIn("safeguards", rep["winner"]["candidate"])
        winners = {next(iter(r.values()))["winner"]["id"] for r in reports.values()}
        self.assertEqual(len(winners), 1)
        self.assertTrue(all(next(iter(r.values()))["status"] == "confirmed" for r in reports.values()))

    def test_best_effort_when_budget_runs_out(self):
        models = models_split()
        models["riskanalyst"].ratings["safeguards"] = 10      # never satisfied by the repair
        net, bridge, reports = asyncio.run(run_scenario(models, budget=2))
        self.assertEqual(bridge.report()["outcome"], "BEST_EFFORT")

    def test_refused_reply_is_retried_with_the_refusal(self):
        models = models_split(glitch_for="careermax")
        net, bridge, reports = asyncio.run(run_scenario(models, budget=3))
        self.assertEqual(bridge.report()["outcome"], "SUCCESS")
        second = models["careermax"].prompts[1]
        self.assertIn("refused", second)
        self.assertIn("ANSWER FORMAT", second)

    def test_run_description_is_given_once_per_run(self):
        # RUN_DESCRIPTION's heading appears in the first prompt of a run only
        models = models_split()
        asyncio.run(run_scenario(models, budget=3))
        for m in models.values():
            with_heading = [p for p in m.prompts if "How you decide together: CONCORD" in p]
            self.assertEqual(len(with_heading), 1, m.name)


class AccordPromptTests(unittest.TestCase):
    def test_only_the_matching_handler_is_given(self):
        """Each request gets the skill's shared sections and its own handler only. The EXECUTION_REQUEST handler,
        which this deployment never sends, documents the `LOCKED_INTENT_CONTRACT:` marker; pasted into every
        prompt it made SCOPE's AccordRelayedValid read the documentation as a malformed relayed contract."""
        import accord
        os.environ.setdefault("ACCORD_VENDOR_DIR", os.path.join(V3, "vendor", "accord"))
        phases = ("CONVENE_REQUEST", "FRAME_REQUEST", "GROUND_REQUEST", "CLARIFY_REQUEST", "VERIFY_REQUEST")
        for phase in phases:
            prompt = accord.build_prompt("a", f"<accord-delivery state=\"s\" check=\"c\"></accord-delivery>\n\n{phase}\nTASK: x")
            self.assertIn(f"## Handler: {phase}", prompt, phase)
            for other in phases + ("EXECUTION_REQUEST",):
                if other != phase:
                    self.assertNotIn(f"## Handler: {other}", prompt, (phase, other))
            self.assertNotIn("LOCKED_INTENT_CONTRACT", prompt, phase)
            self.assertIn("## MANDATORY OVERRIDE", prompt, phase)
            self.assertIn("## Rules", prompt, phase)

    def test_frame_guidance_only_on_frame_requests(self):
        import accord
        os.environ.setdefault("ACCORD_VENDOR_DIR", os.path.join(V3, "vendor", "accord"))
        self.assertIn("Frame guidance", accord.build_prompt("a", "FRAME_REQUEST\nTASK: x"))
        self.assertNotIn("Frame guidance", accord.build_prompt("a", "VERIFY_REQUEST\nTASK: x"))

    def test_ground_guidance_only_on_ground_requests_and_rejects_not_applicable(self):
        """Task 6: the not-applicable fix moved here (the merge no longer filters it out of the recorded
        script call), so the model has to be told not to answer that way in the first place."""
        import accord
        os.environ.setdefault("ACCORD_VENDOR_DIR", os.path.join(V3, "vendor", "accord"))
        prompt = accord.build_prompt("a", "GROUND_REQUEST\nTASK: x")
        self.assertIn("Ground guidance", prompt)
        self.assertIn("not applicable", prompt)              # the guidance names the exact phrase to avoid
        self.assertNotIn("Ground guidance", accord.build_prompt("a", "VERIFY_REQUEST\nTASK: x"))
        self.assertNotIn("Ground guidance", accord.build_prompt("a", "CLARIFY_REQUEST\nTASK: x"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
