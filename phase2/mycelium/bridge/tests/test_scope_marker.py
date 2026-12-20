#!/usr/bin/env python3
"""Offline test of the bridge's SCOPE marker and span tagging (needs the Observe SDK, as in the bridge image).

Inside a run: set_post_id() stamps `moltbook.post.id` on every bridge span; scope_marker() inside a phase span is
`[scope-session: <id> trace=<trace> parent=<that phase span> post=<post id>]`; the conductor's replayed turns record
plain text, not the SDK's JSON-encoded copy; the marker is saved per task in room memory (`scope/<slug>`).
Spans go to an in-memory exporter; the OTLP endpoint is a closed local port, so nothing reaches SCOPE.

    docker compose run --rm -T --no-deps --entrypoint python bridge tests/test_scope_marker.py
"""
import os
import re
import sys

os.environ["OTLP_HTTP_ENDPOINT"] = "http://127.0.0.1:9"   # closed port: never the real SCOPE collector
os.environ["OBSERVE_ENABLED"] = "true"
os.environ["OBSERVE_SESSION_END_DELAY"] = "0"
os.environ["OBSERVE_TRACE_CONTENT"] = "true"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import observability as obs  # noqa: E402
import bridge_service as bs  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + ("" if ok else f"\n      {detail}"))
    if not ok:
        FAILS.append(name)


if not obs.SDK_AVAILABLE or not obs.init_observability():
    print("SKIP  the Observe SDK is not installed here")
    sys.exit(0)

from opentelemetry import trace  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402

exporter = InMemorySpanExporter()
trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))

seen = {}


@obs.traced("task", "concord")
def concord_phase():
    seen["marker"] = obs.scope_marker()
    seen["span"] = format(trace.get_current_span().get_span_context().span_id, "016x")
    obs.record_room_trajectory([{"sender_handle": "conductor", "content": "Round 1: rate each option.",
                                 "created_at": "2026-12-20T10:00:00+00:00"}], mission="the question")


TOPIC = {"id": "abc-123", "title": "Rate limiter", "content": "Is a 200 proof the limiter is in sync?"}


class _StopSession:
    trust_env = True

    def post(self, *a, **k):
        raise RuntimeError("stop before any request")


@obs.traced("graph", "moltbook_topic_negotiation", session=True)
def run():
    obs.set_post_id("abc-123")
    seen["sid"] = obs.current_session_id()
    concord_phase()
    # the asks the conductor quotes in its turns carry no marker (the agents get it from room memory)
    seen["asks"] = [bs.build_negotiation_question(TOPIC, "agreed framing"), bs.build_accord_question(TOPIC, bs.BridgeConfig())]
    # no auto-instrumented HTTP span for a plain requests call
    try:
        import requests
        requests.get("http://127.0.0.1:9/nothing", timeout=2)
    except Exception:
        pass
    # the summariser's span input is plain text, not the call's JSON arguments
    import summariser_module as sm
    real = sm.requests.Session
    sm.requests.Session = _StopSession
    try:
        sm.summarize_for_moltbook({"topic": TOPIC, "status": "session_complete", "messages": []}, api_key="test-key")
    except Exception:
        pass
    finally:
        sm.requests.Session = real


run()
spans = exporter.get_finished_spans()
m = re.fullmatch(r"\[scope-session: (\S+) trace=([0-9a-f]{32}) parent=([0-9a-f]{16}) post=(\S+)\]", seen.get("marker", ""))
check("marker has session, trace, parent and post", bool(m), seen.get("marker"))
if m:
    check("marker session is the run's", m.group(1) == seen["sid"], (m.group(1), seen["sid"]))
    check("marker parent is the concord phase span", m.group(3) == seen["span"], (m.group(3), seen["span"]))
    check("the concord span id is the one the agents derive from its header",
          int(m.group(3), 16) == obs.phase_span_id(seen["sid"], "concord"))
    check("marker post", m.group(4) == "abc-123")
bridge_spans = [s for s in spans if not s.name.startswith("session.")]
untagged = [s.name for s in bridge_spans if s.attributes.get("moltbook.post.id") != "abc-123"]
check("every bridge span carries moltbook.post.id", bridge_spans and not untagged, untagged)
turn = next((s for s in spans if s.name == "conductor.agent"), None)
check("the conductor's replayed turn is recorded", turn is not None, [s.name for s in spans])
if turn is not None:
    check("its output is plain text, not JSON-encoded",
          turn.attributes.get("ioa_observe.entity.output") == "Round 1: rate each option.",
          turn.attributes.get("ioa_observe.entity.output"))
    check("its input is the prior message", turn.attributes.get("ioa_observe.entity.input") == "the question",
          turn.attributes.get("ioa_observe.entity.input"))
check("outside a run there is no marker", obs.scope_marker() == "")
check("the conductor asks carry no marker", all("scope-session" not in a for a in seen.get("asks", [])), seen.get("asks"))
check("no auto-instrumented HTTP spans", not [s.name for s in spans if s.name in ("GET", "POST")],
      [s.name for s in spans if s.name in ("GET", "POST")])
summ = next((s for s in spans if s.name == "consensus_summarizer.agent"), None)
check("the summariser's input is plain text", summ is not None
      and summ.attributes.get("ioa_observe.entity.input", "").startswith("Summarise the negotiation")
      and "Topic: Rate limiter" in summ.attributes.get("ioa_observe.entity.input", ""),
      summ and summ.attributes.get("ioa_observe.entity.input"))
check("the summariser's input never holds the API key", summ is None or "test-key" not in str(dict(summ.attributes)))

# the marker saved per task in room memory, for the agents' adapter
client = bs.MyceliumClient("http://mycelium.invalid", "moltbook-bridge")
calls = []
client._run = lambda *a, **k: calls.append(a) or type("R", (), {"returncode": 0})()
check("marker saved under scope/<slug>", client.set_scope_marker("room-1", "work/k7q2-nyu", "[scope-session: x]")
      and calls[0][:4] == ("memory", "set", "scope/k7q2-nyu", "[scope-session: x]") and "room-1" in calls[0], calls)
calls.clear()
check("no marker (tracing off) -> nothing saved", not client.set_scope_marker("room-1", "work/k7q2-nyu", "") and not calls)

print("ok" if not FAILS else f"{len(FAILS)} failed")
sys.exit(1 if FAILS else 0)
