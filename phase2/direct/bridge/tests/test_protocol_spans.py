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
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, ".."))
os.environ.update(OTLP_HTTP_ENDPOINT="http://127.0.0.1:9", OBSERVE_ENABLED="true", OBSERVE_TRACE_CONTENT="true",
                  OBSERVE_REALTIME_OBSERVABILITY_ENABLED="false")
import observability as obs  # noqa: E402
import test_accord_runner as T  # noqa: E402
import accord_runner  # noqa: E402
from accord_runner import AccordRunner  # noqa: E402
import tempfile  # noqa: E402
import test_concord_script_runner as C  # noqa: E402
from concord_script_runner import ConcordScriptRunner  # noqa: E402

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
        ("no reply_to after the session", "reply_to" not in (after or "")),
    ]
    checks += concord_checks(exporter)
    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    failed = sum(not ok for _, ok in checks)
    print(f"\n{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


def concord_checks(exporter):
    """A CONCORD run with two scripted receivers (the real concord-receiver script): the same context and links."""
    exporter.clear()
    bus, tmp = C.MemBus(), tempfile.mkdtemp(prefix="protocol-spans-")
    for name in ("a", "b"):
        C.ScriptedParticipant(name, bus, tmp, score_for={"seed-a": 80, "seed-b": 80})
    markers = []
    runner = ConcordScriptRunner(bus, ["a", "b"], me="bridge", state_path=os.path.join(tmp, "state.json"),
                                 poll_seconds=0.02, overall_timeout=60.0)
    runner.announce = lambda: markers.append(obs.scope_marker())
    with obs.observe_session():
        payload = runner.run({"title": "Pick a plan"}, "pick a plan", "worst plan", "best plan",
                             params={"reply_timeout": 10.0})
    turns = [s for s in exporter.get_finished_spans() if s.name == f"{obs.INITIATOR}.agent"]
    inputs = [dict(s.attributes).get("ioa_observe.entity.input", "") for s in turns]
    by_hex = {format(s.context.span_id, "016x"): i for s, i in zip(turns, inputs)}
    named = [pair.partition(":")[::2] for m in markers for pair in (REPLY_TO.search(m or "") or [None, ""])[1].split(",") if pair]
    return [
        ("CONCORD: run completes", payload.get("status") == "session_complete"),
        ("CONCORD: every bridge turn's input is a context",
         bool(inputs) and all(i.startswith("Negotiation topic: Pick a plan\nProtocol / phase: CONCORD") for i in inputs)),
        ("CONCORD: a later request quotes an agent's reply",
         any(re.search(r"Replies this request follows:\n- \[@[ab], ", i) for i in inputs[1:])),
        ("CONCORD: markers name a request for both agents", {a for a, _ in named} == {"a", "b"}),
        ("CONCORD: each named request was sent to that agent",
         bool(named) and all(span in by_hex and agent in re.search(r"^Sent to: (.+)$", by_hex[span], re.M).group(1).split(", ")
                             for agent, span in named)),
    ]


if __name__ == "__main__":
    sys.exit(main())
