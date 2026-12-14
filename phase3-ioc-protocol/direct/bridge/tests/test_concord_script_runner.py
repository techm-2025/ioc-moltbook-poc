"""Tests for `concord_script_runner`: the CONCORD runner that drives the real vendored
concord-initiator 0.2.0 script. `test_runs_to_success_with_scripted_receivers` and
`test_silent_agent_marked_missing` drive the real concord-receiver 0.2.0 script too (as four
scripted, non-LLM participants), not mocks: both sides of the wire are the actual vendored
protocol code; only the "agent" deciding what to answer is scripted.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import concord_script_runner
from concord_script_runner import ConcordScriptRunner, parse_output
from skill_calls import concord02_path

FIXTURES = Path(__file__).parent / "fixtures" / "concord02"


def _read(name: str) -> str:
    return (FIXTURES / name).read_text()


class ParseOutputTests(unittest.TestCase):
    def test_parse_output_init_state_path(self):
        step = parse_output(_read("init_quiet.txt"))
        self.assertEqual(step.state_path, "run-41441417.json")
        self.assertIsNone(step.status)          # `init` never prints a STATUS: line
        self.assertEqual(step.blocks, [])
        self.assertFalse(step.complete)

    def test_parse_output_handle_send_blocks(self):
        step = parse_output(_read("handle_send_anchor.txt"))
        self.assertEqual(step.status, "SEND")
        self.assertEqual(len(step.blocks), 1)
        recipients, text = step.blocks[0]
        self.assertEqual(recipients, ["a", "b"])
        self.assertIn("<concord-anchor>", text)
        self.assertIn("<instructions>", text)
        self.assertNotIn("--- to:", text)
        self.assertFalse(step.complete)
        self.assertIsNone(step.outcome)

    def test_parse_output_complete_send_has_no_stdout_outcome(self):
        """The call that finishes the run while it still has something to relay: `RUN COMPLETE` is already
        in stdout (`complete` is True), but the outcome/winner/scores text only goes to stderr -- stdout
        alone cannot give an outcome here (see `ConcordScriptRunner`'s docstring)."""
        step = parse_output(_read("handle_complete_send_no_outcome.txt"))
        self.assertEqual(step.status, "SEND")
        self.assertTrue(step.complete)
        self.assertIsNone(step.outcome)
        self.assertEqual(len(step.blocks), 1)
        self.assertEqual(step.blocks[0][0], ["a"])

    def test_parse_output_final_complete_success(self):
        step = parse_output(_read("handle_final_complete.txt"))
        self.assertEqual(step.status, "NONE")
        self.assertTrue(step.complete)
        self.assertEqual(step.outcome, "SUCCESS")
        self.assertEqual(step.blocks, [])


# --------------------------------------------------------------------------
# an in-memory bus, and four scripted (non-LLM) participants that drive the real
# concord-receiver 0.2.0 script to answer it
# --------------------------------------------------------------------------

class MemBus:
    """Same shape as `test_concord_runner.MemBus`: `post`/`fetch`/`last`. Additionally notifies every
    registered participant, synchronously, whenever `bridge` posts a message -- so a participant's reply is
    already on the bus by the time the runner's very next `fetch()` call looks for it (no sleeping needed to
    make the test deterministic). Participants never react to each other directly on the bus: CONCORD's own
    relay (kept on; see the module docstring) is what lets them learn of each other's replies, exactly as it
    would with a real bus where only the bridge is a subscriber on everyone's behalf."""

    def __init__(self):
        self.lock = threading.Lock()
        self.msgs = []
        self.on_bridge_message = []

    def post(self, sender, text):
        with self.lock:
            seq = len(self.msgs) + 1
            self.msgs.append({"seq": seq, "from": sender, "text": text, "ts": time.time()})
        if sender == "bridge":
            for fn in list(self.on_bridge_message):
                fn(text)
        return seq

    def fetch(self, after):
        with self.lock:
            out = [m for m in self.msgs if m["seq"] > after]
        return out, (out[-1]["seq"] if out else after)

    def last(self):
        with self.lock:
            return len(self.msgs)


RECEIVER = concord02_path("receiver")

_TASK_RE = re.compile(r"^TASK: (anchor|seed|repair|score)\s*(\S*)", re.M)
_MIN_REASON_PAD = ", which is long enough to pass the minimum reasoning length the receiver enforces"


class ScriptedParticipant:
    """Drives the real `concord_receiver.py` for one agent. Always answers anchor/seed/repair honestly and
    deterministically; `score_for` gives this agent's raw (0-100) score for each candidate id, defaulting to
    50 for any id not listed. When `silent_on_score` is set, score (and repair) requests are seen -- the
    receiver still records that a question is pending -- but never answered, so the run can go silent on
    this agent exactly the way a real agent that stopped responding would. `silent_on_repair` is the same,
    but only for a repair request (not score) -- for a test that needs this agent to score normally (so it is
    the one `advance()` picks to repair) and only go silent once asked to repair."""

    def __init__(self, agent_id, bus, state_dir, score_for=None, silent_on_score=False, silent_on_repair=False):
        self.id = agent_id
        self.bus = bus
        self.env = dict(os.environ, CONCORD_STATE_DIR=state_dir)
        self.score_for = score_for or {}
        self.silent_on_score = silent_on_score
        self.silent_on_repair = silent_on_repair
        bus.on_bridge_message.append(self.observe)

    def _run(self, args, stdin=""):
        return subprocess.run([sys.executable, RECEIVER, "--me", self.id, *args],
                               input=stdin, capture_output=True, text=True, env=self.env, timeout=30)

    def observe(self, text):
        self._react(self._run(["handle"], stdin=text))

    def _react(self, proc):
        status_line, _, rest = proc.stdout.partition("\n")
        status = status_line.replace("STATUS:", "").strip()
        if status == "SEND":
            self.bus.post(self.id, rest.strip())
        elif status == "ASK":
            self._answer(rest)
        # NONE / anything else: nothing to do

    def _answer(self, ask_text):
        m = _TASK_RE.search(ask_text)
        if not m:
            return
        kind, arg = m.group(1), m.group(2)
        if kind == "anchor":
            self._react(self._run(["answer", "--reject", "0", "--ideal", "100"]))
        elif kind == "seed":
            self._react(self._run(["answer", "--candidate", f"Plan {self.id}",
                                    "--rationale", f"{self.id}'s own plan" + _MIN_REASON_PAD]))
        elif kind == "score":
            if self.silent_on_score:
                return
            args = ["answer"]
            for cid in arg.split(","):
                args += ["--score", cid, str(self.score_for.get(cid, 50)),
                         f"{self.id} rates {cid}" + _MIN_REASON_PAD]
            self._react(self._run(args))
        elif kind == "repair":
            if self.silent_on_score or self.silent_on_repair:
                return
            args = ["answer", "--candidate", f"Repair by {self.id}",
                    "--rationale", f"{self.id}'s repair proposal" + _MIN_REASON_PAD,
                    "--score", arg, "60", f"{self.id} rates its own repair" + _MIN_REASON_PAD]
            self._react(self._run(args))


def _record_calls(test_case):
    """Monkeypatches `concord_script_runner.run_skill_script` to keep calling the real implementation while
    recording every call, so a test can assert on the sequence of script invocations without mocking the
    actual `concord_initiator.py` subprocess."""
    calls = []
    real = concord_script_runner.run_skill_script

    def recording(skill, script_path, args, stdin="", **kw):
        result = real(skill, script_path, args, stdin=stdin, **kw)
        calls.append({"skill": skill, "args": list(args), "stdin": stdin, "exit_code": result.exit_code})
        return result

    concord_script_runner.run_skill_script = recording
    test_case.addCleanup(lambda: setattr(concord_script_runner, "run_skill_script", real))
    return calls


class RunnerIntegrationTests(unittest.TestCase):
    def _state_path(self):
        tmp = tempfile.mkdtemp(prefix="concord-script-runner-test-")
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        return os.path.join(tmp, "run.json"), tmp

    def test_runs_to_success_with_scripted_receivers(self):
        agents = ["a", "b", "c", "d"]
        bus = MemBus()
        state_path, state_dir = self._state_path()
        for agent in agents:
            # Every agent scores seed-a highest (0.8 normalised, clears a 0.6 threshold); everything else
            # scores low enough that no other seed could win instead.
            ScriptedParticipant(agent, bus, state_dir, score_for={"seed-a": 80, "seed-b": 40, "seed-c": 40, "seed-d": 40})

        calls = _record_calls(self)
        runner = ConcordScriptRunner(bus, agents, me="bridge", state_path=state_path,
                                      poll_seconds=0.01, overall_timeout=30.0)
        started = {}
        payload = runner.run({"topic": "t"}, "pick a plan", "worst plan", "best plan",
                             on_started=lambda sid: started.setdefault("id", sid))

        self.assertEqual(payload["status"], "session_complete")
        self.assertEqual(payload["plan"]["outcome"], "SUCCESS")
        self.assertEqual(payload["plan"]["winning_candidate"]["id"], "seed-a")
        self.assertEqual(payload["plan"]["winning_candidate"]["by"], "a")
        self.assertEqual(payload["expected_agents"], agents)
        self.assertEqual(payload["coordination_session_id"], started.get("id"))
        self.assertIn("id", started)

        self.assertTrue(calls, "run_skill_script was never called")
        self.assertEqual(calls[0]["args"][0], "init")
        self.assertTrue(all(c["skill"] == "l9-concord-initiator" for c in calls))
        handle_calls = [c for c in calls if c["args"][0] == "handle"]
        self.assertTrue(handle_calls)
        bus_texts = {m["text"] for m in bus.msgs if m["from"] != "bridge"}
        self.assertTrue(any(c["stdin"] in bus_texts for c in handle_calls if c["stdin"]),
                        "expected at least one handle call whose stdin is a participant's reply verbatim")

        # Every block relayed to agent X is also posted (unaddressed) to every other agent, and a fetch
        # batch can be drained one message per outer-loop iteration, re-fetching the rest -- both are
        # ways the same underlying reply could end up recorded more than once in `messages` if collection
        # (or the transcript built from it) did not dedupe. This run never needs a repair round (seed-a
        # already clears the threshold for everyone), so each agent appears in `messages` exactly once per
        # kind: one anchor, one seed proposal, one set of scores.
        by_kind_agent = {}
        for msg in payload["messages"]:
            by_kind_agent.setdefault(msg["kind"], []).append(msg["sender_handle"])
        for kind in ("anchor", "candidate", "scores"):
            counts = by_kind_agent.get(kind, [])
            self.assertEqual(sorted(counts), sorted(agents),
                             f"expected exactly one {kind!r} message per agent, got {counts!r}")

    def test_silent_agent_marked_missing(self):
        agents = ["a", "b", "c", "d"]
        bus = MemBus()
        state_path, state_dir = self._state_path()
        for agent in agents[:-1]:
            ScriptedParticipant(agent, bus, state_dir, score_for={"seed-a": 80, "seed-b": 40, "seed-c": 40, "seed-d": 40})
        # "d" anchors and seeds normally (the protocol has no way to skip an agent that owes those), then
        # goes silent for every scoring/repair request from here on.
        ScriptedParticipant("d", bus, state_dir, silent_on_score=True)

        calls = _record_calls(self)
        runner = ConcordScriptRunner(bus, agents, me="bridge", state_path=state_path,
                                      poll_seconds=0.02, overall_timeout=30.0)
        payload = runner.run({"topic": "t"}, "pick a plan", "worst plan", "best plan",
                             params={"reply_timeout": 0.1, "B": 1})

        mark_missing_calls = [c for c in calls if c["args"][0] == "mark-missing"]
        self.assertTrue(mark_missing_calls, "expected the runner to call mark-missing for the silent agent")
        self.assertTrue(any(c["args"][1] == "d" for c in mark_missing_calls))
        self.assertIn(payload["plan"]["outcome"], ("SUCCESS", "BEST_EFFORT"))
        self.assertIn(payload["status"], ("session_complete", "session_best_effort_no_public_summary"))
        # The sweep must only ever offer a pair `status` itself says "d" still owes -- never a candidate it
        # has already scored, and never a bare guess -- so a clean run records zero failing calls.
        failing = [c for c in mark_missing_calls if c["exit_code"] != 0]
        self.assertEqual(failing, [], f"a clean run must record no failing mark-missing calls, got {failing!r}")
        self.assertTrue(any(c["args"][0] == "status" for c in calls),
                        "expected the runner to ask `status` before sweeping")

    def test_init_error_fails_cleanly(self):
        bus = MemBus()
        state_path, _ = self._state_path()
        calls = _record_calls(self)
        bad_schema = concord_script_runner.DEFAULT_SCHEMA
        concord_script_runner.DEFAULT_SCHEMA = {"type": "string"}   # no description/enum: parse_schema rejects it
        self.addCleanup(lambda: setattr(concord_script_runner, "DEFAULT_SCHEMA", bad_schema))

        runner = ConcordScriptRunner(bus, ["a", "b"], me="bridge", state_path=state_path)
        payload = runner.run({"topic": "t"}, "pick a plan", "worst plan", "best plan")

        self.assertEqual(payload["status"], "session_failed_no_public_summary")
        self.assertIsNone(payload["plan"]["outcome"])
        self.assertEqual(bus.msgs, [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["args"][0], "init")


class StateFileNamingTests(unittest.TestCase):
    """SCOPE's cognition-protocols metrics source finds a run's state_id by matching a replayed `State:`
    path against `concord-state-([0-9a-f]+)\\.json` (see `bridge_service.concord_state_path`'s docstring,
    and `/tmp/.../scopecheck/check.py`'s own side-by-side run against the real `concord_mce_metrics` package,
    which showed the old `concord_bridge.json` base name leaving `anchored`/`pool` empty and every `steps`
    flag false, against this base name resolving all of them). The real vendored `init` call must therefore
    report a state path matching that regex for the bridge's actual default base name."""

    def test_init_state_path_matches_scope_regex(self):
        tmp = tempfile.mkdtemp(prefix="concord-state-naming-test-")
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        runner = ConcordScriptRunner(MemBus(), ["a", "b"], me="bridge",
                                      state_path=os.path.join(tmp, "concord-state.json"))
        run, err = runner._call(
            ["init", "--quiet", "--agents", "a,b", "--satisfaction-threshold", "0.6",
             "--schema", json.dumps(concord_script_runner.DEFAULT_SCHEMA, ensure_ascii=False, sort_keys=True),
             "--context", "ctx", "--x-reject", "worst", "--x-ideal", "best", "--state", runner.state_path])
        self.assertIsNone(err, err)
        step = parse_output(run.stdout)
        self.assertIsNotNone(step.state_path, "init did not report a State: path")
        self.assertRegex(os.path.basename(step.state_path), r"^concord-state-[0-9a-f]+\.json$")


class MarkMissingPhaseRestrictionTests(unittest.TestCase):
    """`mark-missing` only ever records a candidate as unscored by an agent, so it is only a valid move in
    the Score phase: Anchor and Seed have no candidate yet to mark anyone missing on, and the single agent
    `advance()` picks to Repair was chosen precisely because it already has a score for every pool candidate
    including the incumbent (`min(rated)` over agents who do) -- so any `mark-missing` pair offered for it
    would die with "already has a score" (`cmd_mark_missing`'s own check). A run gone silent in any of these
    three phases must end promptly as failed instead, never attempt a doomed mark-missing call, and never
    wait out the (much longer) overall timeout."""

    def _state_path(self):
        tmp = tempfile.mkdtemp(prefix="concord-script-runner-sweep-test-")
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        return os.path.join(tmp, "concord-state.json"), tmp

    def test_silent_agent_during_anchor_ends_the_run_promptly_not_mark_missing(self):
        agents = ["a", "b"]
        bus = MemBus()
        state_path, state_dir = self._state_path()
        ScriptedParticipant("a", bus, state_dir)
        # "b" has no participant at all: it never anchors, exactly like a real agent that never answers.

        calls = _record_calls(self)
        runner = ConcordScriptRunner(bus, agents, me="bridge", state_path=state_path,
                                      poll_seconds=0.02, overall_timeout=30.0)
        started = time.time()
        payload = runner.run({"topic": "t"}, "pick a plan", "worst plan", "best plan",
                             params={"reply_timeout": 0.2})
        elapsed = time.time() - started

        self.assertLess(elapsed, 15.0, "a silent Anchor-phase agent must not wait out the overall timeout")
        self.assertEqual(payload["status"], "session_failed_no_public_summary")
        mark_missing_calls = [c for c in calls if c["args"][0] == "mark-missing"]
        self.assertEqual(mark_missing_calls, [], "Anchor has no valid mark-missing target; none should be attempted")
        self.assertTrue(any(c["args"][0] == "status" for c in calls),
                        "expected the runner to ask `status` before giving up")

    def test_silent_agent_during_repair_ends_the_run_promptly_not_mark_missing(self):
        agents = ["a", "b", "c", "d"]
        bus = MemBus()
        state_path, state_dir = self._state_path()
        # A near-impossible threshold forces at least one repair round. "d" scores everything low, including
        # its own seed, so `advance()`'s REPAIR branch (`min(rated)` over agents already scoring x_star)
        # always picks "d" first -- confirmed empirically against the real scripts with this exact setup.
        # "d" answers score normally (so it is actually the one picked) but goes silent once asked to repair.
        for agent in agents:
            if agent == "d":
                score_for = {"seed-a": 30, "seed-b": 20, "seed-c": 20, "seed-d": 20}
            else:
                score_for = {"seed-a": 90, "seed-b": 40, "seed-c": 40, "seed-d": 40}
            ScriptedParticipant(agent, bus, state_dir, score_for=score_for, silent_on_repair=(agent == "d"))

        calls = _record_calls(self)
        runner = ConcordScriptRunner(bus, agents, me="bridge", state_path=state_path,
                                      poll_seconds=0.02, overall_timeout=30.0)
        started = time.time()
        payload = runner.run({"topic": "t"}, "pick a plan", "worst plan", "best plan",
                             params={"tau": 0.95, "B": 3, "reply_timeout": 0.2})
        elapsed = time.time() - started

        self.assertLess(elapsed, 20.0, "a silent Repair-phase agent must not wait out the overall timeout")
        self.assertEqual(payload["status"], "session_failed_no_public_summary")
        mark_missing_calls = [c for c in calls if c["args"][0] == "mark-missing"]
        self.assertEqual(mark_missing_calls, [], "Repair has no valid mark-missing target for the pending agent")


class NonConcordBusMessageTests(unittest.TestCase):
    """A message left on the bus by something other than a CONCORD participant -- a late ACCORD reply, say
    -- carries no `<concord-` element. The runner must consume it (advance past it, same as any other
    message) without ever handing it to `handle`: doing so would still 'work' (the script just reprints its
    current nudge) but would add a recorded `run_skill_script` span with nothing CONCORD-related in it, next
    to the real traffic."""

    def _state_path(self):
        tmp = tempfile.mkdtemp(prefix="concord-script-runner-noise-test-")
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        return os.path.join(tmp, "concord-state.json"), tmp

    def test_pre_run_noise_is_skipped_not_relayed_to_handle(self):
        agents = ["a", "b"]
        bus = MemBus()
        state_path, state_dir = self._state_path()
        ScriptedParticipant("a", bus, state_dir, score_for={"seed-a": 80, "seed-b": 80})
        ScriptedParticipant("b", bus, state_dir, score_for={"seed-a": 80, "seed-b": 80})

        noise = "<accord-reply>late reply from a previous ACCORD round</accord-reply>"

        def post_noise():
            time.sleep(0.05)   # after the runner's `init` (and its cursor read) but before it next fetches
            bus.post("some-other-agent", noise)

        threading.Thread(target=post_noise, daemon=True).start()
        calls = _record_calls(self)
        runner = ConcordScriptRunner(bus, agents, me="bridge", state_path=state_path,
                                      poll_seconds=0.02, overall_timeout=30.0)
        payload = runner.run({"topic": "t"}, "pick a plan", "worst plan", "best plan",
                             params={"reply_timeout": 5.0})

        self.assertEqual(payload["status"], "session_complete")
        handle_stdins = [c["stdin"] for c in calls if c["args"][0] == "handle"]
        self.assertFalse(any(noise in (s or "") for s in handle_stdins),
                         "the non-CONCORD bus message must never be handed to `handle`")


if __name__ == "__main__":
    unittest.main()
