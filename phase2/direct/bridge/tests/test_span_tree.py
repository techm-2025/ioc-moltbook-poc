#!/usr/bin/env python3
"""Offline test: the SCOPE span tree of one run is grouped by phase, as in the mycelium stack:

    moltbook_topic_negotiation.graph
      moltbook_fetch_topic.task   (the Moltbook read)
      moltbook_bridge.agent       (the bridge as ACCORD and CONCORD initiator)
        accord.task
        concord.task
      summarize.task              (consensus_summarizer.tool inside)
      moltbook_publish.task       (only when publishing)

Uses the real Observe SDK with an unreachable collector; spans are read from an in-memory exporter.
The ACCORD and CONCORD runners' `run` is called with their `_run` stubbed, so no bus or agent is
needed. The protocol phases sit under the bridge's own agent span because SCOPE files a tool call
under an agent only through the `ioa_observe.agent.span_id` the SDK stamps on spans inside an
`@agent` span.

    docker run --rm -v <bridge dir>:/w -w /w --entrypoint python ioc-direct-bridge:latest tests/test_span_tree.py
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ.update(OTLP_HTTP_ENDPOINT="http://127.0.0.1:9", OBSERVE_ENABLED="true", OBSERVE_TRACE_CONTENT="true")
import observability as obs  # noqa: E402
from accord_runner import AccordRunner  # noqa: E402
from concord_script_runner import ConcordScriptRunner  # noqa: E402
from test_publish import make_bridge  # noqa: E402


class _Stub:
    def __init__(self, out):
        self._run = lambda *a, **k: out


def tree(spans):
    """{span name: parent span name} for the spans of interest (the last one of each name wins)."""
    by_id = {s.context.span_id: s for s in spans}
    return {s.name: (by_id[s.parent.span_id].name if s.parent and s.parent.span_id in by_id else None) for s in spans}


class _Accord:
    """Stands in for `bridge.accord`: the real `accord.task` span, plus one real `run_skill_script` call in it."""

    def run(self, *a, **k):
        from skill_calls import run_skill_script
        AccordRunner.run(_Stub({"transcript": []}), "task", [], [], [])
        run_skill_script("l9-accord-initiator", sys.executable, ["-c", "pass"])
        return {"status": "locked", "contract": {}}


class _Concord:
    """Stands in for `bridge.concord`: the real `concord.task` span."""

    def run(self, topic, *a, **k):
        return ConcordScriptRunner.run(_Stub({"status": "session_complete"}), topic, "ctx", "x-", "x+")


def run(publish: bool, exporter):
    exporter.clear()
    bridge = make_bridge(False)
    bridge.accord, bridge.concord = _Accord(), _Concord()   # the real `negotiate`, without the bus or the agents
    del bridge.negotiate                                    # make_bridge stubs it on the instance
    bridge.rerun_topic_by_id("p1", post_kickoff_comment=False, post_final_comment=publish)
    return exporter.get_finished_spans()


def main() -> int:
    if not obs._ensure():
        print("FAIL  Observe SDK did not initialise")
        return 1
    from opentelemetry import trace
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))
    graph = "moltbook_topic_negotiation.graph"
    agent = "moltbook_bridge.agent"
    checks = []
    for publish in (False, True):
        spans = run(publish, exporter)
        t = tree(spans)
        label = "publish" if publish else "no publish"
        for p in ["moltbook_fetch_topic.task", agent, "summarize.task"]:
            checks.append((f"{label}: {p} directly under the graph", t.get(p) == graph))
        for p in ["accord.task", "concord.task"]:
            checks.append((f"{label}: {p} under the bridge's agent span", t.get(p) == agent))
        checks.append((f"{label}: no extra negotiation group", "accord_concord_negotiation.task" not in t))
        checks.append((f"{label}: moltbook_publish.task " + ("under the graph" if publish else "absent"),
                       (t.get("moltbook_publish.task") == graph) if publish else "moltbook_publish.task" not in t))
        bridge_span = next(s for s in spans if s.name == agent)
        chats = [s for s in spans if s.name.endswith(".chat")]
        checks.append((f"{label}: the bridge's input is the post in plain text",
                       bridge_span.attributes.get("ioa_observe.entity.input") == "Title: t\n\nthe full post"))
        checks.append((f"{label}: its output is the outcome in plain text, as the last model call too",
                       bridge_span.attributes.get("ioa_observe.entity.output") == "The agents reached no recommendation."
                       and json.loads(chats[-1].attributes["gen_ai.output.messages"])[0]["parts"]
                       == [{"type": "text", "content": "The agents reached no recommendation."}]
                       and chats[-1].parent.span_id == bridge_span.context.span_id))
        agent_ids = {format(s.context.span_id, "016x") for s in spans if s.name == agent}
        tools = [s for s in spans if s.name == "run_skill_script.tool"]
        checks.append((f"{label}: run_skill_script names its owning agent span (SCOPE files it under the agent)",
                       bool(tools) and all(s.attributes.get("ioa_observe.agent.span_id") in agent_ids for s in tools)))
    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    failed = sum(not ok for _, ok in checks)
    print(f"\n{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
