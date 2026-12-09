#!/usr/bin/env python3
"""Offline test of what the bridge does for SCOPE around a run:

* it announces the SCOPE session on the bus before the protocols start and closes it afterwards, also when
  the run fails; with tracing off it posts nothing;
* each protocol runner calls `announce` inside its own span and before it takes its bus cursor, so the
  marker names that phase's span and the runner never reads it;
* the marker carries the active span (`trace=.. parent=..`);
* the declared topology names the agents SCOPE records.

Every bus, Moltbook and LiteLLM call is faked.

    python3 bridge/tests/test_scope_session_line.py
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import accord_runner  # noqa: E402
import bridge_service as bs  # noqa: E402
import concord_runner  # noqa: E402
import observability  # noqa: E402

POSTS = []
AGENTS = ["financeguard", "careermax", "studentlife", "riskanalyst"]


class FakeBus:
    def __init__(self, base=None, *a, **kw):
        self.events = []

    def post(self, sender, text):
        POSTS.append((sender, text))
        return len(POSTS)

    def last(self):
        self.events.append("cursor")
        raise RuntimeError("stop here")       # the test only needs the start of run()


bs.HttpBus = FakeBus


def make_bridge():
    os.environ["BRIDGE_STATE_PATH"] = os.path.join(tempfile.mkdtemp(), "state.json")
    for k, v in (("MOLTBOOK_API_KEY", "test-key"), ("LITELLM_API_KEY", "test-key"), ("BUS_URL", "http://bus.invalid"),
                 ("ACCORD_ENABLED", "")):
        os.environ[k] = v
    bridge = bs.MoltbookConcordBridge(bs.make_config_from_env())
    seen_at_start = []

    def run(topic, context, x_reject, x_ideal, params=None, on_started=None):
        seen_at_start.extend(POSTS)            # what was on the bus when the protocol began
        if topic.get("fail"):
            raise RuntimeError("bus down")
        return {"status": "session_complete", "messages": []}

    bridge.concord.run = run
    return bridge, seen_at_start


TOPIC = {"id": "p1", "title": "Purdue or Georgia Tech?", "content": "..."}


class ScopeSessionLine(unittest.TestCase):
    def setUp(self):
        POSTS.clear()

    def test_traced_run_is_announced_before_and_closed_after(self):
        bs.current_session_id = lambda: "app_s1"
        bs.scope_marker = lambda: "[scope-session: app_s1]"
        bridge, at_start = make_bridge()
        bridge.negotiate(TOPIC)
        self.assertEqual(at_start, [("bridge", "[scope-session: app_s1]")])
        self.assertEqual(POSTS, [("bridge", "[scope-session: app_s1]"), ("bridge", "[scope-session-end: app_s1]")])

    def test_failed_run_still_closes_the_session(self):
        bs.current_session_id = lambda: "app_s2"
        bs.scope_marker = lambda: "[scope-session: app_s2]"
        bridge, _ = make_bridge()
        with self.assertRaises(RuntimeError):
            bridge.negotiate(dict(TOPIC, fail=True))
        self.assertEqual(POSTS[-1], ("bridge", "[scope-session-end: app_s2]"))

    def test_untraced_run_posts_nothing(self):
        bs.current_session_id = lambda: None
        bs.scope_marker = lambda: ""
        bridge, _ = make_bridge()
        bridge.negotiate(TOPIC)
        self.assertEqual(POSTS, [])

    def test_the_bridge_hooks_both_runners(self):
        os.environ["ACCORD_ENABLED"] = "1"
        bridge = bs.MoltbookConcordBridge(bs.make_config_from_env())
        os.environ["ACCORD_ENABLED"] = ""
        self.assertEqual(bridge.concord.announce, bridge._announce_scope)
        self.assertEqual(bridge.accord.announce, bridge._announce_scope)


class RunnersAnnounceFirst(unittest.TestCase):
    def check(self, runner, start):
        runner.announce = lambda: runner.bus.events.append("announce")
        with self.assertRaises(RuntimeError):
            start()
        self.assertEqual(runner.bus.events, ["announce", "cursor"])

    def test_concord_runner(self):
        r = concord_runner.ConcordRunner(FakeBus(), AGENTS, state_path=os.path.join(tempfile.mkdtemp(), "c.json"))
        self.check(r, lambda: r.run(TOPIC, "context", "reject", "ideal"))

    def test_accord_runner(self):
        r = accord_runner.AccordRunner(FakeBus(), AGENTS, state_path=os.path.join(tempfile.mkdtemp(), "a.json"))
        self.check(r, lambda: r.run("task", [], [], []))


class MarkerNamesTheActiveSpan(unittest.TestCase):
    def tearDown(self):
        observability._current["id"] = None

    def test_off_when_no_session(self):
        observability._current["id"] = None
        self.assertEqual(observability.scope_marker(), "")

    def test_session_only_without_a_span(self):
        observability._current["id"] = "app_s3"
        self.assertEqual(observability.scope_marker(), "[scope-session: app_s3]")

    def test_trace_and_parent_of_the_active_span(self):
        from opentelemetry import trace
        from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

        observability._current["id"] = "app_s4"
        span = NonRecordingSpan(SpanContext(trace_id=0xABC, span_id=0x12, is_remote=False,
                                            trace_flags=TraceFlags(TraceFlags.SAMPLED)))
        with trace.use_span(span):
            marker = observability.scope_marker()
        self.assertEqual(marker, f"[scope-session: app_s4 trace={0xABC:032x} parent={0x12:016x}]")


class Topology(unittest.TestCase):
    def test_nodes_are_recorded_agent_ids_and_edges_join_them(self):
        bridge, _ = make_bridge()
        graph = json.loads(json.dumps(bridge.topology()))
        self.assertEqual(set(graph["nodes"]), {"moltbook_bridge", *AGENTS})
        edges = {(e["source"], e["target"]) for e in graph["edges"]}
        for a in AGENTS:
            self.assertIn(("moltbook_bridge", a), edges)
            self.assertIn((a, "moltbook_bridge"), edges)
            for b in AGENTS:                      # a star: no specialist-to-specialist edges
                self.assertNotIn((a, b), edges)
        self.assertNotIn("consensus_summarizer", graph["nodes"])   # a tool of the bridge, not an agent
        self.assertFalse(any(s == t for s, t in edges))
        self.assertTrue(all(s in graph["nodes"] and t in graph["nodes"] for s, t in edges))


class LockTurn(unittest.TestCase):
    def test_the_kernel_lock_is_the_initiators_turn_in_the_kernels_own_shape(self):
        contract = {"status": "INTENT-LOCKED", "roster": []}
        turn = observability._turn_fields({"lock": {"status": "LOCKED", "locked_intent_contract": contract},
                                           "phase": "locked"})
        self.assertEqual(turn["agent"], "moltbook_bridge")
        self.assertEqual(turn["phase"], "locked")
        self.assertEqual(json.loads(turn["content"]),
                         {"ok": True, "phase": "locked",
                          "data": {"status": "LOCKED", "locked_intent_contract": contract}})


    def test_the_lock_turn_carries_the_runs_real_times(self):
        turn = observability._turn_fields({"lock": {"status": "LOCKED"}, "phase": "locked",
                                           "timing": {"started_at": 1.0, "locked_at": 2.0}})
        self.assertEqual(json.loads(turn["content"])["timing"], {"started_at": 1.0, "locked_at": 2.0})

    def test_the_concord_run_record_is_the_initiators_turn(self):
        rec = {"version": 1, "outcome": "SUCCESS"}
        turn = observability._turn_fields({"concord_run": rec})
        self.assertEqual(turn["agent"], "moltbook_bridge")
        self.assertEqual(json.loads(turn["content"]), {"concord_run": rec})


if __name__ == "__main__":
    unittest.main(verbosity=2)
