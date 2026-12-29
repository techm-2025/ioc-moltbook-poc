#!/usr/bin/env python3
"""Offline test: the ACCORD turns the bridge records in SCOPE carry a structured context, and each agent's reply
is linked to the exact request it answers.

* Every bridge request turn's input is a context (protocol_context.py): topic, protocol / phase, recipients,
  completed phases, the replies it follows.
* Before each batch of requests the bridge announces a SCOPE marker whose `reply_to=<agent>:<span id>` names the
  request span each agent is answering (the agents' own scope_observe spans link to it).
* With SCOPE_BRIDGE_RECORDS_REPLIES the bridge's copy of each reply links to that request too.

    docker run --rm -v <direct dir>:/d -w /d/bridge -e CONCORD_VENDOR_DIR=/d/vendor --entrypoint python \
        ioc-direct-bridge:latest tests/test_protocol_spans.py
"""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, ".."))
os.environ.update(OTLP_HTTP_ENDPOINT="http://127.0.0.1:9", OBSERVE_ENABLED="true", OBSERVE_TRACE_CONTENT="true",
                  OBSERVE_REALTIME_OBSERVABILITY_ENABLED="false",
                  SCOPE_AGENT_TURNS="agents")   # the ACCORD part checks the debugging layout; concord_checks the final one
from tracing import observability as obs  # noqa: E402
import test_accord_runner as T  # noqa: E402
from protocols import accord_runner  # noqa: E402
from protocols.accord_runner import AccordRunner  # noqa: E402
import tempfile  # noqa: E402
import test_concord_script_runner as C  # noqa: E402
from protocols.concord_script_runner import ConcordScriptRunner  # noqa: E402

HANDOFF = "ioa_observe.handoff.source.span_ids"
REPLY_TO = re.compile(r"reply_to=([^\]\s]+)")


def main() -> int:
    if not obs._ensure():
        print("FAIL  Observe SDK did not initialise")
        return 1
    from opentelemetry import trace
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))

    markers = []
    real_init = AccordRunner.__init__

    def init(self, *a, **k):
        real_init(self, *a, **k)
        self.announce = lambda: markers.append(obs.scope_marker())

    AccordRunner.__init__ = init
    accord_runner.BRIDGE_RECORDS_REPLIES = True
    with obs.observe_session():
        obs.open_goal("Title: The post\n\nIts text.")
        result, _bus = T.run_accord(T.accord_models())
    after = obs.scope_marker()
    spans = exporter.get_finished_spans()

    turns = [s for s in spans if s.name.endswith(".agent")]
    by_hex = {format(s.context.span_id, "016x"): s for s in turns}
    attrs = lambda s: dict(s.attributes)  # noqa: E731
    requests = [s for s in turns if s.name == f"{obs.INITIATOR}.agent" and
                attrs(s).get("moltbook.message.phase") != "locked"]
    replies = [s for s in turns if s.name != f"{obs.INITIATOR}.agent"]

    def sent_to(span):
        m = re.search(r"^Sent to: (.+)$", attrs(span).get("ioa_observe.entity.input", ""), re.M)
        return set(m.group(1).split(", ")) if m else set()

    targets = {}   # agent -> span ids named for it in any marker
    for marker in markers:
        m = REPLY_TO.search(marker or "")
        for pair in (m.group(1).split(",") if m else []):
            agent, _, span = pair.partition(":")
            targets.setdefault(agent, set()).add(span)

    first_input = attrs(requests[0]).get("ioa_observe.entity.input", "") if requests else ""
    checks = [
        ("ACCORD locked", result.get("status") == "locked"),
        ("every request turn's input is a context",
         bool(requests) and all(attrs(s).get("ioa_observe.entity.input", "").startswith("Negotiation topic: ")
                                and "Protocol / phase: ACCORD / " in attrs(s)["ioa_observe.entity.input"]
                                for s in requests)),
        ("the first request names its recipients and quotes no replies",
         "Sent to: " in first_input and "Replies this request follows" not in first_input),
        ("later requests quote the replies they follow",
         any("Replies this request follows:\n- [@" in attrs(s).get("ioa_observe.entity.input", "") for s in requests[1:])),
        ("later requests list the completed phases",
         any("Completed phases: CONVENE" in attrs(s).get("ioa_observe.entity.input", "") for s in requests)),
        ("markers name a request for every agent", set(targets) == set(T.NAMES)),
        ("each named request is a recorded request span sent to that agent",
         all(span in by_hex and agent in sent_to(by_hex[span]) for agent, spans_ in targets.items() for span in spans_)),
        ("every recorded reply links to a request sent to its agent",
         bool(replies) and all(
             (attrs(s).get(HANDOFF) or [None])[0] in by_hex
             and s.name[:-len(".agent")] in sent_to(by_hex[attrs(s)[HANDOFF][0]]) for s in replies)),
        ("a request links to every reply it follows, not only the last",
         any(len(attrs(s).get(HANDOFF) or ()) == len(T.NAMES) for s in requests[1:])),
        ("requests sent together link to the same replies",
         all(set(attrs(s)[HANDOFF]) <= {h for h, t in by_hex.items() if t in replies} for s in requests[1:])),
        ("only the first turn has a model call, and its input is the goal",
         [(c.parent.span_id, json.loads(c.attributes["gen_ai.input.messages"])) for c in spans if c.name.endswith(".chat")]
         == [(requests[0].context.span_id, [obs.chat_message("user", "Title: The post\n\nIts text.")])]),
        ("no reply_to after the session", "reply_to" not in (after or "")),
    ]
    checks += concord_checks(exporter)
    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    failed = sum(not ok for _, ok in checks)
    print(f"\n{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


def concord_checks(exporter):
    """A CONCORD run with two scripted receivers (the real concord-receiver script), recorded by the bridge in the
    standard format (protocol_turns.py): the protocol's steps and the agents' replies as real spans."""
    exporter.clear()
    os.environ["SCOPE_AGENT_TURNS"] = "bridge"
    bus, tmp = C.MemBus(), tempfile.mkdtemp(prefix="protocol-spans-")
    for name in ("a", "b"):
        C.ScriptedParticipant(name, bus, tmp, score_for={"seed-a": 80, "seed-b": 80})
    runner = ConcordScriptRunner(bus, ["a", "b"], me="bridge", state_path=os.path.join(tmp, "state.json"),
                                 poll_seconds=0.02, overall_timeout=60.0)
    with obs.observe_session():
        payload = runner.run({"title": "Pick a plan"}, "pick a plan", "worst plan", "best plan",
                             params={"reply_timeout": 10.0})
    done = exporter.get_finished_spans()
    turns = {format(s.context.span_id, "016x"): s for s in done
             if s.name in ("a.agent", "b.agent", "concord_protocol.agent")}
    chats = {format(s.parent.span_id, "016x"): s for s in done if s.name.endswith(".chat") and s.parent}
    tools = [s for s in done if s.name == "concord_result.tool"]
    said = {h: s for h, s in turns.items() if s.name != "concord_protocol.agent"}
    steps = sorted((s for s in turns.values() if s.name == "concord_protocol.agent"), key=lambda s: s.start_time)
    result = steps[-1] if steps else None
    phase = lambda s: s.attributes["protocol.phase"]  # noqa: E731
    links = lambda s: list(s.attributes.get(HANDOFF) or ())  # noqa: E731
    text = lambda s: s.attributes["ioa_observe.entity.output"]  # noqa: E731
    return [
        ("CONCORD: run completes", payload.get("status") == "session_complete"),
        ("CONCORD: the steps are turns by concord_protocol", [phase(s) for s in steps] == ["ANCHOR", "SEED", "SCORE", "RESULT"]),
        ("CONCORD: no other bridge turn is recorded", not [s for s in done if s.name == f"{obs.INITIATOR}.agent"]),
        ("CONCORD: every turn but a scale has one model call, whose output is the turn's text without the rating numbers",
         set(chats) == {h for h, s in turns.items() if h not in said or phase(s) != "ANCHOR"} and all(
             json.loads(chats[h].attributes["gen_ai.output.messages"])[0]["parts"][0]["content"]
             == "\n".join(line for line in text(turns[h]).split("\n") if not line.startswith("I rate ")) for h in chats)),
        ("CONCORD: each reply links to the request of its own kind",
         bool(said) and all(len(links(s)) == 1 and turns[links(s)[0]].name == "concord_protocol.agent"
                            and phase(turns[links(s)[0]]) == phase(s) for s in said.values())),
        ("CONCORD: the result links to every agent's rating",
         result is not None and {(turns[h].name, phase(turns[h])) for h in links(result)}
         == {("a.agent", "SCORE"), ("b.agent", "SCORE")}),
        ("CONCORD: the result is the last model call and says the outcome",
         result is not None and max(chats.values(), key=lambda s: s.start_time).parent.span_id == result.context.span_id
         and text(result).startswith("CONCORD outcome: SUCCESS")),
        ("CONCORD: the numbers are a tool call of the result turn",
         len(tools) == 1 and result is not None and tools[0].parent.span_id == result.context.span_id),
        ("CONCORD: every turn's input names the problem, the protocol, its phase and the task",
         all(all(part in s.attributes["ioa_observe.entity.input"] for part in
                 ("PROBLEM STATEMENT\n", "PROTOCOL\nProtocol: CONCORD", f"Phase: {phase(s)}\n", "\n\nTASK\n"))
             for s in turns.values())),
    ]


if __name__ == "__main__":
    sys.exit(main())
