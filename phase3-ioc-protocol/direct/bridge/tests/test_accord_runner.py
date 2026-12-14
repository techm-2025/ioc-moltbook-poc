"""accord_runner: the fixes it applies to the vendored merge script (no network: a fake embedder stands in), and
AccordRunner driving that script against four participants on an in-memory bus. Each participant is the agents' own
ACCORD code (`accord.answer` of the ioc_protocol plugin) with a scripted model in place of Hermes.
Run from phase3-ioc-protocol/direct/bridge:  python3 tests/test_accord_runner.py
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

import accord_runner  # noqa: E402
from accord_runner import AccordRunner, parse_reply, render_contract, wrap_request  # noqa: E402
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


def _record_calls(test_case):
    """Monkeypatches `accord_runner.run_skill_script` to keep calling the real implementation while recording
    every call, so a test can assert on the sequence and shape of script invocations without mocking the actual
    `accord_initiator.py` subprocess (mirrors `test_concord_script_runner._record_calls`)."""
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
    skill call (Task 6): the script run directly, no `--state` argument (the state path goes in `$ACCORD_STATE`,
    so the recorded `args[0]` stays the bare subcommand), and the locking call's own recorded stdout -- not
    anything the bridge computed -- carries the locked contract."""

    def test_accord_script_calls_are_recorded_as_skill_calls(self):
        import json as _json

        calls = _record_calls(self)
        result, _bus = run_accord(accord_models())
        self.assertEqual(result["status"], "locked", result.get("error"))

        self.assertTrue(calls, "run_skill_script was never called")
        self.assertTrue(all(c["skill"] == "l9-accord-initiator" for c in calls))
        self.assertTrue(all(c["script"] == "accord_initiator.py" for c in calls))
        self.assertEqual(calls[0]["args"][0], "init")                     # the first call is the init phase
        # One recorded call per phase merge, named by the script's own phase subcommand, so SCOPE's
        # AccordPhaseCoverage sees every phase (it reads `args[0]`); `handle` merges them invisibly.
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
        """`run_skill_script` lets `subprocess.TimeoutExpired` propagate (its own docstring); `_cli` must catch
        it like every other script failure, not let it escape `AccordRunner.run`."""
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
ENV_KEYS = ("ACCORD_EMBEDDING", "ACCORD_EMBEDDING_URL", "LITELLM_URL")


class EnvTestCase(unittest.TestCase):
    """Sets ACCORD_EMBEDDING for the class and puts every touched variable back afterwards."""
    EMBEDDING = "off"

    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in ENV_KEYS}
        os.environ["ACCORD_EMBEDDING"] = self.EMBEDDING

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def load(self):
        return accord_runner.load_script(SCRIPT, f"accord_test_{self.id().rsplit('.', 1)[-1]}")


TERMS = [
    ("campus life", "qualitative scale of community, belonging and wellness", "studentlife"),
    ("campus life", "not applicable", "financeguard"),
    ("campus life", "not applicable — outside my lens", "careermax"),
    ("campus life", "N/A (cost evaluation outside my lens)", "riskanalyst"),
    ("job placement", "not applicable", "financeguard"),
    ("job placement", "Not applicable — outside financeguard lens", "studentlife"),
    ("out-of-pocket cost", "USD per year after aid", "financeguard"),
    ("out-of-pocket cost", "a letter grade from A to F", "riskanalyst"),
]


class NotApplicableTests(EnvTestCase):
    def test_upstream_flags_a_term_only_one_role_uses(self):
        entries, _ = self.load().build_glossary(TERMS)
        self.assertEqual({e["term"]: e["status"] for e in entries}["campus life"], "flagged")

    def test_not_applicable_is_not_a_definition(self):
        mod = self.load()
        accord_runner.patch_not_applicable(mod)
        accord_runner.patch_not_applicable(mod)                 # idempotent
        by = {e["term"]: e for e in mod.build_glossary(TERMS)[0]}
        self.assertEqual(by["campus life"]["status"], "agreed")
        self.assertEqual(by["campus life"]["agents"], ["studentlife"])
        self.assertEqual(by["campus life"]["not_applicable"], ["financeguard", "careermax", "riskanalyst"])
        self.assertEqual(by["job placement"]["status"], "agreed")               # nobody uses it: not a defect,
        self.assertTrue(by["job placement"]["unused"])                         # and only the published statuses
        self.assertIn("not applicable", by["job placement"]["definition"])
        self.assertTrue({e["status"] for e in by.values()} <= {"agreed", "flagged"})
        self.assertEqual(by["out-of-pocket cost"]["status"], "flagged")         # a real disagreement stays flagged
        self.assertNotIn("not_applicable", by["out-of-pocket cost"])

    def test_detection(self):
        for t in ("not applicable", "N/A", "n / a — outside", "None", "outside my lens", "Not relevant to my role"):
            self.assertTrue(accord_runner.is_not_applicable(t), t)
        for t in ("USD per year", "binary pass/fail", "nonessential fees in USD", "annual cost"):
            self.assertFalse(accord_runner.is_not_applicable(t), t)

    def test_install_without_embedding_leaves_similarity_alone(self):
        mod = self.load()
        accord_runner.install_fixes(mod)
        self.assertNotIn("_vectors", vars(mod.sim))               # no wrapper set on the instance: upstream similarity
        self.assertFalse(getattr(mod, "_embedding_patch", False))
        self.assertTrue(mod._not_applicable_patch)

    def test_main_without_arguments_is_a_usage_error(self):
        self.assertEqual(accord_runner.main([]), 2)


class FakeEmbedder:
    """Same fact -> same direction, whatever the wording."""
    def encode(self, texts):
        return [[1.0, 0.0] if "scholarship" in t else [0.0, 1.0] for t in texts]


class Broken:
    def encode(self, texts):
        raise OSError("endpoint down")


class EmbeddingTests(EnvTestCase):
    EMBEDDING = "litellm"
    A = "The $25,000/year scholarship at ASU is renewable with a 3.0 GPA."
    B = "ASU offers a $25,000/yr scholarship, renewable with a 3.0 GPA."

    def test_embeddings_merge_reworded_facts(self):
        mod = self.load()
        os.environ["ACCORD_EMBEDDING"] = "off"
        before = mod.sim("scholarship renewable at ASU with 3.0 GPA!", "Arizona State grant, 3.0 GPA needed to keep it")
        os.environ["ACCORD_EMBEDDING"] = "litellm"
        accord_runner.install_fixes(mod, FakeEmbedder())
        self.assertLess(before, mod.GROUP_THRESHOLD)
        self.assertGreaterEqual(mod.sim(self.A, "Arizona State grant: scholarship is kept at a 3.0 GPA"), mod.GROUP_THRESHOLD)
        self.assertLess(mod.sim(self.A, "ASU has a large, friendly campus."), 0.5)

    def test_install_twice_wraps_similarity_once(self):
        mod = self.load()
        accord_runner.install_fixes(mod, FakeEmbedder())
        wrapped = mod.sim._vectors
        accord_runner.install_fixes(mod, Broken())                      # ignored: already installed
        self.assertIs(mod.sim._vectors, wrapped)
        self.assertGreaterEqual(mod.sim(self.A, self.B), mod.GROUP_THRESHOLD)

    def test_endpoint_failure_falls_back_to_text_matching(self):
        mod = self.load()
        accord_runner.install_fixes(mod, Broken())
        self.assertGreater(mod.sim(self.A, self.B), 0.5)          # text matching still answers (no exception)
        self.assertEqual(mod.sim("same", "same"), 1.0)

    def test_url_from_chat_completions_url(self):
        os.environ.pop("ACCORD_EMBEDDING_URL", None)
        os.environ["LITELLM_URL"] = "https://proxy.example/v1/chat/completions"
        self.assertEqual(accord_runner.embeddings_url(), "https://proxy.example/v1/embeddings")
        for given in ("https://proxy.example", "https://proxy.example/v1", "https://proxy.example/v1/"):
            os.environ["LITELLM_URL"] = given
            self.assertEqual(accord_runner.embeddings_url(), "https://proxy.example/v1/embeddings", given)


if __name__ == "__main__":
    unittest.main(verbosity=2)
