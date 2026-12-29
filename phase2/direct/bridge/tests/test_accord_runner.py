"""Tests AccordRunner driving the vendored merge script (no network: a fake embedder stands in)
against four participants on an in-memory bus; each participant runs the agents' own ACCORD code
with a scripted model in place of Hermes.

Run from phase2/direct/bridge:  python3 tests/test_accord_runner.py
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
V3 = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(V3, "hermes", "agents", "common", "plugins", "ioc_protocol"))
os.environ["ACCORD_EMBEDDING"] = "off"
os.environ.setdefault("ACCORD_VENDOR_DIR", os.path.join(V3, "vendor", "accord"))

from tracing import protocol_turns  # noqa: E402
from protocols import accord_runner  # noqa: E402
from protocols.accord_runner import AccordRunner, parse_reply, render_contract, wrap_request  # noqa: E402
import accord as participant  # noqa: E402  (the plugin's ACCORD side: what each agent runs)

NAMES = ["financeguard", "careermax", "studentlife", "riskanalyst"]

KEY_TERMS = ["out-of-pocket cost", "scholarship renewal"]
RK = ["Yearly cost of each option", "Scholarship renewal terms", "Internship outcomes", "Campus life"]
OC = ["The student can afford the option", "The student has job prospects", "Campus life is supported", "Aid is protected"]
TASK = "Choose NYU (no aid) or ASU ($25k/yr scholarship)"


class MemBus:
    def __init__(self):
        self.lock, self.msgs = threading.Lock(), []

    def post(self, sender, text):
        with self.lock:
            self.msgs.append({"seq": len(self.msgs) + 1, "from": sender, "text": text, "ts": time.time()})
            return len(self.msgs)

    def fetch(self, after):
        with self.lock:
            out = [m for m in self.msgs if m["seq"] > after]
        return out, (out[-1]["seq"] if out else after)

    def last(self):
        with self.lock:
            return len(self.msgs)


class AccordFakeModel:
    """Answers ACCORD phase requests with canned, valid JSON (the lens decides what each agent holds)."""

    LENS = {"financeguard": "cost", "careermax": "careers", "studentlife": "campus", "riskanalyst": "risk"}

    def __init__(self, name, bad_first=0):
        self.name, self.bad_first = name, bad_first
        self.accord_prompts = []

    @staticmethod
    def _json_after(label, text):
        m = re.search(label + r":\s*(\[\]|\[.*?\n\])", text, re.S)
        return json.loads(m.group(1)) if m else []

    async def __call__(self, prompt, run_id):
        self.accord_prompts.append(prompt)
        if self.bad_first > 0:
            self.bad_first -= 1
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
            out = {"agent": me, "holds": required[idx:idx + 1],
                   "checks": [{"criterion": f"{lens} evidence is stated for both options", "covers": clauses[idx:idx + 1]}]}
        return json.dumps(out)


class Participants(threading.Thread):
    """The four agents: each reads the bus and answers the ACCORD requests addressed to it, as the plugin does."""

    def __init__(self, bus, models):
        super().__init__(daemon=True)
        self.bus, self.models, self.stop = bus, models, threading.Event()

    def run(self):
        asyncio.run(self._main())

    async def _main(self):
        tasks, cursor = set(), 0
        while not self.stop.is_set():
            msgs, cursor = self.bus.fetch(cursor)
            for m in msgs:
                for n in NAMES:
                    req = participant.parse_request(m["text"], n) if m["from"] != n else None
                    if req is None:
                        continue

                    async def post(text, n=n):
                        self.bus.post(n, text)
                    task = asyncio.create_task(participant.answer(n, *req, ask=self.models[n], broadcast=post))
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
            await asyncio.sleep(0.05)
        for t in list(tasks):
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def accord_models(**kw):
    return {n: AccordFakeModel(n, bad_first=kw.get("bad_first", 0) if n == "careermax" else 0) for n in NAMES}


def run_accord(models, **kw):
    bus = MemBus()
    parts = Participants(bus, models)
    parts.start()
    try:
        runner = AccordRunner(bus, NAMES, state_path=os.path.join(tempfile.mkdtemp(), "accord.json"), poll_seconds=0.05,
                              reply_timeout=kw.get("reply_timeout", 20), resends=kw.get("resends", 1), overall_timeout=60)
        runner.initiator = kw.get("initiator")
        result = runner.run(TASK, KEY_TERMS, RK, OC)
    finally:
        parts.stop.set()
        parts.join(timeout=3)
    return result, bus


def _capture_turns(test_case, module, agent_turns):
    """Replaces `module.record_turn` with a recorder for the run, SCOPE_AGENT_TURNS set to `agent_turns`."""
    calls = []
    real, old = module.record_turn, os.environ.get("SCOPE_AGENT_TURNS")

    def recording(entry, prior="", index=0, replies_to=None, chat=False):
        calls.append({"entry": dict(entry), "prior": prior, "chat": chat})
        return prior

    module.record_turn = recording
    os.environ["SCOPE_AGENT_TURNS"] = agent_turns

    def restore():
        module.record_turn = real
        if old is None:
            os.environ.pop("SCOPE_AGENT_TURNS", None)
        else:
            os.environ["SCOPE_AGENT_TURNS"] = old

    test_case.addCleanup(restore)
    return calls


def _capture_protocol_turns(test_case):
    """Records every turn the standard format would send (protocol_turns.py), with SCOPE_AGENT_TURNS=bridge."""
    calls = []
    real, old = protocol_turns.record_protocol_turn, os.environ.get("SCOPE_AGENT_TURNS")

    def recording(agent, text, messages, **kw):
        calls.append({"agent": agent, "text": text, "messages": messages, "id": f"span-{len(calls)}", **kw})
        return calls[-1]["id"], "trace"

    protocol_turns.record_protocol_turn = recording
    os.environ["SCOPE_AGENT_TURNS"] = "bridge"

    def restore():
        protocol_turns.record_protocol_turn = real
        if old is None:
            os.environ.pop("SCOPE_AGENT_TURNS", None)
        else:
            os.environ["SCOPE_AGENT_TURNS"] = old

    test_case.addCleanup(restore)
    return calls


class AccordTests(unittest.TestCase):
    def test_bridge_records_each_agent_reply_as_that_agents_turn(self):
        plain = _capture_turns(self, accord_runner, "bridge")
        calls = _capture_protocol_turns(self)
        result, _ = run_accord(accord_models())
        self.assertEqual(result["status"], "locked", result.get("error"))
        self.assertEqual(plain, [], "bridge mode records the standard format only")
        by_id = {c["id"]: c for c in calls}
        replies = [c for c in calls if c["agent"] in NAMES]
        self.assertEqual({c["agent"] for c in replies}, set(NAMES))
        for c in replies:
            request = by_id[c["reads"][0][0]]
            self.assertEqual(len(c["reads"]), 1, "a reply links to the one request it answers")
            self.assertEqual((request["agent"], request["phase"]), ("accord_protocol", c["phase"]))
            heads = ["PROBLEM STATEMENT", "PROTOCOL", "INPUT FROM THE BRIDGE", "TASK"]
            self.assertEqual([h for h in c["ask"].split("\n") if h in heads], heads)
            self.assertIn(f"Phase: {c['phase']}\n", c["ask"])
            self.assertTrue(any(request["text"] in m["parts"][0]["content"] for m in c["messages"]), "it holds that request")
            self.assertNotIn("<accord-", c["text"])                       # plain text, not the wire envelope
            self.assertLess(c["start"], c["end"])
        phases = {c["phase"] for c in replies}
        self.assertTrue({"CONVENE", "FRAME", "GROUND", "VERIFY"} <= phases, phases)
        steps = [c for c in calls if c["agent"] == "accord_protocol"]
        self.assertEqual(len(steps) + len(replies), len(calls))
        for step in steps[1:]:
            self.assertTrue(step["reads"], step["phase"])
            self.assertTrue(all(by_id[r[0]]["agent"] in NAMES for r in step["reads"]), "a step links only to replies")
        lock = calls[-1]
        self.assertEqual(lock["phase"], "LOCK")
        self.assertTrue(lock["text"].startswith("ACCORD outcome: intent locked with "), lock["text"])
        self.assertEqual(lock["result"]["tool"], "accord_lock")
        self.assertEqual(lock["result"]["output"]["status"], "INTENT-LOCKED")

    def test_agents_mode_leaves_the_replies_to_the_agents(self):
        calls = _capture_turns(self, accord_runner, "agents")
        result, _ = run_accord(accord_models())
        self.assertEqual(result["status"], "locked", result.get("error"))
        if not accord_runner.BRIDGE_RECORDS_REPLIES:
            self.assertFalse([c for c in calls if c["entry"].get("from") in NAMES])
        self.assertFalse(any(c["chat"] for c in calls))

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
        lock = result["transcript"][-1]                                              # the kernel's own result, last
        self.assertEqual(lock["phase"], "locked")
        self.assertEqual(lock["lock"]["locked_intent_contract"], c)
        self.assertLessEqual(lock["timing"]["started_at"], lock["timing"]["locked_at"])  # the run's real times
        self.assertTrue(c["verifiable_objective"]["checks"])
        text = render_contract(c)
        self.assertIn("Shared problem frame", text)
        self.assertIn("Choose between NYU and Arizona State University", text)
        for m in models.values():                                                    # the model got the upstream handlers
            self.assertTrue(m.accord_prompts and "CONVENE_REQUEST" in m.accord_prompts[0])
            self.assertNotIn("<accord-delivery", m.accord_prompts[0].split("=== Request ===")[1])   # delivery line is code's job

    def test_the_initiator_chooses_terms_and_checks_from_the_agents_frame(self):
        """GROUND's key terms and VERIFY's knowledge and clauses are chosen after FRAME, from the merged frame."""
        class Initiator:
            def __init__(self):
                self.calls = []

            def key_terms(self, task, frame):
                self.calls.append(("terms", [a["text"] for a in frame]))
                return ["Arizona State University"]

            def checks(self, task, frame):
                self.calls.append(("checks", [a["text"] for a in frame]))
                return ["what each school costs", "jobs", "campus", "risks"], [frame[0]["text"]]
        init = Initiator()
        result, bus = run_accord(accord_models(), initiator=init)
        self.assertEqual(result["status"], "locked", result.get("error"))
        self.assertEqual([c[0] for c in init.calls], ["terms", "checks"])              # each once, in protocol order
        self.assertIn("Choose between NYU and Arizona State University", init.calls[0][1])   # the agents' frame
        ground = [m["text"] for m in bus.msgs if "GROUND_REQUEST" in m["text"]]
        self.assertTrue(ground and all("Arizona State University" in t and KEY_TERMS[0] not in t for t in ground))
        self.assertEqual({g["term"] for g in result["contract"]["glossary"]}, {"Arizona State University"})
        verify = [m["text"] for m in bus.msgs if "VERIFY_REQUEST" in m["text"]]
        self.assertTrue(verify and all("what each school costs" in t and OC[0] not in t for t in verify))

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

    def test_a_reply_the_script_refuses_is_asked_for_again(self):
        """JSON in the wrong shape gets past the agent and is refused by the bridge (tracing off, as in this file)."""
        models = accord_models()
        answer, first = models["careermax"].__call__, [True]

        async def wrong_shape_first(prompt, run_id):
            return '{"hello": 1}' if first and first.pop() else await answer(prompt, run_id)
        models["careermax"] = wrong_shape_first
        result, bus = run_accord(models)
        self.assertEqual(result["status"], "locked", result.get("error"))
        self.assertTrue(any("REFUSED:" in m["text"] for m in bus.msgs))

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

    def test_the_locked_contract_is_what_the_concord_context_gets(self):
        """The bridge appends `render_contract(contract)` to the CONCORD context (bridge_service._negotiate)."""
        result, _ = run_accord(accord_models())
        self.assertEqual(result["status"], "locked", result.get("error"))
        text = render_contract(result["contract"])
        self.assertIn("Choose between NYU and Arizona State University", text)
        for term in KEY_TERMS:
            self.assertIn(term, text)

    def test_the_concord_context_gets_every_point_and_each_meaning_of_an_open_term(self):
        text = render_contract({"problem_frame": [{"text": f"Point {i}."} for i in range(20)], "glossary": [
            {"term": "ledger", "status": "flagged", "variants": [{"agent": "a", "definition": "a log"},
                                                                  {"agent": "b", "definition": "a queue"}]}]})
        self.assertIn("Point 19.", text)
        self.assertIn("- ledger: flagged\n  - a means: a log\n  - b means: a queue", text)


def _record_calls(test_case):
    """Monkeypatches `accord_runner.run_skill_script` to record every call while still calling the real
    implementation, so a test can assert on call sequence/shape without mocking the subprocess."""
    calls = []
    real = accord_runner.run_skill_script

    def recording(skill, script_path, args, stdin="", **kw):
        result = real(skill, script_path, args, stdin=stdin, **kw)
        calls.append({"skill": skill, "script": os.path.basename(script_path), "args": list(args),
                      "stdout": result.stdout})
        return result

    accord_runner.run_skill_script = recording
    test_case.addCleanup(lambda: setattr(accord_runner, "run_skill_script", real))
    return calls


class AccordScriptCallTests(unittest.TestCase):
    """Every ACCORD merge step is a `run_skill_script` call, so SCOPE records it as an `l9-accord-initiator`
    skill call: the script runs directly with no `--state` argument, and the locking call's own recorded
    stdout -- not anything the bridge computed -- carries the locked contract."""

    def test_accord_script_calls_are_recorded_as_skill_calls(self):
        import json as _json

        calls = _record_calls(self)
        result, _bus = run_accord(accord_models())
        self.assertEqual(result["status"], "locked", result.get("error"))

        self.assertTrue(calls, "run_skill_script was never called")
        self.assertTrue(all(c["skill"] == "l9-accord-initiator" for c in calls))
        self.assertTrue(all(c["script"] == "accord_initiator.py" for c in calls))
        self.assertEqual(calls[0]["args"][0], "init")                     # the first call is the init phase
        # One recorded call per phase merge, named by the script's own subcommand; `handle` merges them invisibly.
        commands = [c["args"][0] for c in calls]
        self.assertEqual(set(commands), {"init", "roster", "frame", "glossary", "verify"}, commands)
        self.assertNotIn("handle", commands)
        self.assertEqual(commands.count("roster"), 1, commands)
        self.assertEqual(commands.count("frame"), 2, commands)                 # MAX_FRAME_ROUNDS rounds
        self.assertEqual(commands[-1], "verify", commands)                     # the lock is the last merge

        locked = [c for c in calls if c["args"][0] == "verify"
                  and (_json.loads(c["stdout"]).get("data") or {}).get("locked_intent_contract", {}).get("status")
                  == "INTENT-LOCKED"]
        self.assertTrue(locked, "expected the verify call's recorded stdout to carry the locked contract")
        self.assertEqual(_json.loads(locked[0]["stdout"])["data"]["locked_intent_contract"],
                         result["contract"])            # the recorded stdout, unmodified, is the real contract

    def test_a_hung_script_call_fails_the_run_cleanly(self):
        """`_cli` must catch `subprocess.TimeoutExpired` like any other script failure, not let it escape."""
        real = accord_runner.run_skill_script

        def hangs(skill, script_path, args, **kw):
            raise subprocess.TimeoutExpired(cmd=[script_path, *args], timeout=120)

        accord_runner.run_skill_script = hangs
        self.addCleanup(lambda: setattr(accord_runner, "run_skill_script", real))

        result, _bus = run_accord(accord_models())
        self.assertEqual(result["status"], "failed")
        self.assertIn("timed out", result["error"])
        self.assertIsNone(result["contract"])

    def test_cli_turns_a_timeout_into_an_accord_cli_error(self):
        """The same catch, exercised directly against `_cli` rather than through a full run."""
        runner = AccordRunner(MemBus(), NAMES, state_path=os.path.join(tempfile.mkdtemp(), "accord.json"))
        real = accord_runner.run_skill_script

        def hangs(skill, script_path, args, **kw):
            raise subprocess.TimeoutExpired(cmd=[script_path, *args], timeout=120)

        accord_runner.run_skill_script = hangs
        self.addCleanup(lambda: setattr(accord_runner, "run_skill_script", real))

        with self.assertRaises(accord_runner.AccordCliError) as ctx:
            runner._cli("init", "--specialists", "a", "--key-terms", "t", "--task", "x")
        self.assertIn("init timed out after 120", str(ctx.exception))


# --------------------------------------------------------------------------- the fixes to the vendored script

SCRIPT = os.path.join(HERE, "..", "..", "vendor", "accord", "accord_initiator.py")

if __name__ == "__main__":
    unittest.main(verbosity=2)
