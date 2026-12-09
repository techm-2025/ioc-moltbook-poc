#!/usr/bin/env python3
"""Offline test: the SCOPE span tree of one run is grouped by phase, as in the mycelium stack:

    moltbook_topic_negotiation.graph
      moltbook_fetch_topic.task   (the Moltbook read)
      accord.task
      concord.task
      summarize.task              (consensus_summarizer.tool inside)
      moltbook_publish.task       (only when publishing)

Uses the real Observe SDK with an unreachable collector; spans are read from an in-memory exporter. The ACCORD and
CONCORD runners' `run` is called with their `_run` stubbed, so no bus or agent is needed.
    docker run --rm -v <bridge dir>:/w -w /w --entrypoint python ioc-direct-bridge:latest tests/test_span_tree.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ.update(OTLP_HTTP_ENDPOINT="http://127.0.0.1:9", OBSERVE_ENABLED="true", OBSERVE_TRACE_CONTENT="true")
import observability as obs  # noqa: E402
from accord_runner import AccordRunner  # noqa: E402
from concord_runner import ConcordRunner  # noqa: E402
from test_publish import make_bridge  # noqa: E402


class _Stub:
    def __init__(self, out):
        self._run = lambda *a, **k: out


def tree(spans):
    """{span name: parent span name} for the spans of interest (the last one of each name wins)."""
    by_id = {s.context.span_id: s for s in spans}
    return {s.name: (by_id[s.parent.span_id].name if s.parent and s.parent.span_id in by_id else None) for s in spans}


def run(publish: bool, exporter):
    exporter.clear()
    bridge = make_bridge(False)

    def negotiate(topic, on_started=None):        # the real phases' spans, without the bus or the agents
        AccordRunner.run(_Stub({"transcript": []}), "task", [], [], [])
        ConcordRunner.run(_Stub({"status": "session_complete"}), topic, "ctx", "x-", "x+")
        return {"status": "session_complete"}

    bridge.negotiate = negotiate
    bridge.rerun_topic_by_id("p1", post_kickoff_comment=False, post_final_comment=publish)
    return tree(exporter.get_finished_spans())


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
    phases = ["moltbook_fetch_topic.task", "accord.task", "concord.task", "summarize.task"]
    checks = []
    for publish in (False, True):
        t = run(publish, exporter)
        label = "publish" if publish else "no publish"
        for p in phases:
            checks.append((f"{label}: {p} directly under the graph", t.get(p) == graph))
        checks.append((f"{label}: no extra negotiation group", "accord_concord_negotiation.task" not in t))
        checks.append((f"{label}: moltbook_publish.task " + ("under the graph" if publish else "absent"),
                       (t.get("moltbook_publish.task") == graph) if publish else "moltbook_publish.task" not in t))
    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    failed = sum(not ok for _, ok in checks)
    print(f"\n{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
