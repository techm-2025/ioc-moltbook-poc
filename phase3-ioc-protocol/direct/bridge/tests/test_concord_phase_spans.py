#!/usr/bin/env python3
"""Offline test: SCOPE shows CONCORD grouped by its phases. Under `concord.task`, in order, for a run that needs one
repair round: initialize, propose_score, select, repair, propose_score, select, stop. The select spans carry the
engine's decision, the run record (`concord_run`, read by SCOPE's CONCORD metrics) is under stop, and every phase but
select announces the SCOPE marker from inside its own span.

Drives the real ConcordRunner against four scripted ConcordNode participants on an in-memory bus (the fakes of
test_concord_runner), with the real Observe SDK and an unreachable collector; spans are read from an in-memory exporter.
    docker run --rm -v <direct dir>:/d -w /d/bridge -e CONCORD_VENDOR_DIR=/d/vendor --entrypoint python \
        ioc-direct-bridge:latest tests/test_concord_phase_spans.py
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, ".."))
# No collector here: the SDK's synchronous topology events would take seconds of retries per span, so they are off.
os.environ.update(OTLP_HTTP_ENDPOINT="http://127.0.0.1:9", OBSERVE_ENABLED="true", OBSERVE_TRACE_CONTENT="true",
                  OBSERVE_REALTIME_OBSERVABILITY_ENABLED="false")
import observability as obs  # noqa: E402
import test_concord_runner as T  # noqa: E402  (sets up the paths and the scripted participants)
from concord_runner import ConcordRunner  # noqa: E402

EXPECTED = ["initialize", "propose_score", "select", "repair", "propose_score", "select", "stop"]


def main() -> int:
    if not obs._ensure():
        print("FAIL  Observe SDK did not initialise")
        return 1
    from opentelemetry import trace
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))

    announced = []
    real_init = ConcordRunner.__init__

    def init(self, *a, **k):                       # record which span is active each time the run announces itself
        real_init(self, *a, **k)
        self.announce = lambda: announced.append(trace.get_current_span().get_span_context().span_id)

    ConcordRunner.__init__ = init
    with obs.observe_session():
        payload, _bus = T.run_bridge(T.models_split())
    spans = exporter.get_finished_spans()

    by_id = {s.context.span_id: s for s in spans}
    concord = next((s for s in spans if s.name == "concord.task"), None)
    groups = sorted((s for s in spans if concord and s.parent and s.parent.span_id == concord.context.span_id),
                    key=lambda s: s.start_time)
    names = [s.name[:-len(".task")] if s.name.endswith(".task") else s.name for s in groups]
    selects = [json.loads(dict(s.attributes).get("ioa_observe.entity.input", "{}")).get("kwargs", {})
               for s in groups if s.name == "select.task"]
    record = [s for s in spans if s.name.endswith(".agent") and "concord_run" in str(dict(s.attributes).get("ioa_observe.entity.output", ""))]
    announcing = [s.context.span_id for s in groups if s.name != "select.task"]
    checks = [
        ("CONCORD committed after one repair", payload.get("status") == "session_complete"
         and payload["plan"]["repair_rounds"] == 1),
        ("phase spans in protocol order", names == EXPECTED),
        ("phase spans follow each other without overlap",
         all(a.end_time <= b.start_time for a, b in zip(groups, groups[1:]))),
        ("first select sends the bottleneck to repair",
         len(selects) == 2 and selects[0].get("state") == "repair" and selects[0].get("bottleneck")),
        ("second select is the commit", len(selects) == 2 and selects[1].get("state") == "done"),
        ("the run record is under stop.task",
         len(record) == 1 and by_id.get(record[0].parent.span_id) is not None
         and by_id[record[0].parent.span_id].name == "stop.task"),
        ("each phase but select announced from inside its own span",
         announced[1:] == announcing),
        ("phase spans carry the session", all(dict(s.attributes).get("session.id") for s in groups)),
    ]
    print("phase spans:", names)
    print("select decisions:", [(d.get("state"), d.get("round"), d.get("bottleneck")) for d in selects])
    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    failed = sum(not ok for _, ok in checks)
    print(f"\n{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
