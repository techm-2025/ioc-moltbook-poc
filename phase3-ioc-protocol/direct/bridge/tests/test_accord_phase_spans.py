#!/usr/bin/env python3
"""Offline test: SCOPE shows ACCORD grouped by its phases. Under `accord.task` there is one span per phase, in order
(convene, frame, ground, verify, lock), each holding that phase's turns as they happened, and the run announces the
SCOPE marker again at the start of each phase so the agents' own turns nest under it.

Drives the real AccordRunner and merge script against four scripted participants on an in-memory bus (the fakes of
test_accord_runner), with the real Observe SDK and an unreachable collector; spans are read from an in-memory exporter.
    docker run --rm -v <direct dir>:/d -w /d/bridge -e CONCORD_VENDOR_DIR=/d/vendor --entrypoint python \
        ioc-direct-bridge:latest tests/test_accord_phase_spans.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, ".."))
# No collector here: the SDK's synchronous topology events would take seconds of retries per turn, so they are off
# (the fallback for a slow SCOPE is tested on its own below).
os.environ.update(OTLP_HTTP_ENDPOINT="http://127.0.0.1:9", OBSERVE_ENABLED="true", OBSERVE_TRACE_CONTENT="true",
                  OBSERVE_REALTIME_OBSERVABILITY_ENABLED="false")
import observability as obs  # noqa: E402
import test_accord_runner as T  # noqa: E402  (sets up the paths and the scripted participants)
import accord_runner  # noqa: E402
from accord_runner import AccordRunner, phase_group  # noqa: E402

ORDER = ["convene", "frame", "ground", "verify", "lock"]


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
    real_init = AccordRunner.__init__

    def init(self, *a, **k):                       # record which span is active each time the run announces itself
        real_init(self, *a, **k)
        self.announce = lambda: announced.append(trace.get_current_span().get_span_context().span_id)

    AccordRunner.__init__ = init
    with obs.observe_session():
        result, _bus = T.run_accord(T.accord_models())
    spans = exporter.get_finished_spans()

    by_id = {s.context.span_id: s for s in spans}
    accord = next((s for s in spans if s.name == "accord.task"), None)
    groups = sorted((s for s in spans if accord and s.parent and s.parent.span_id == accord.context.span_id),
                    key=lambda s: s.start_time)
    names = [s.name for s in groups]
    turns = [s for s in spans if s.name.endswith(".agent")]
    turn_group = {s.context.span_id: by_id[s.parent.span_id].name for s in turns if s.parent and s.parent.span_id in by_id}
    phase_ok = all(phase_group(dict(s.attributes).get("moltbook.message.phase", "")) + ".task" == turn_group.get(s.context.span_id)
                   for s in turns)
    group_ids = {s.context.span_id for s in groups}
    checks = [
        ("ACCORD locked", result.get("status") == "locked"),
        ("accord.task exported", accord is not None),
        ("phase spans in protocol order", [n for n in names] == [p + ".task" for p in ORDER]),
        ("nothing but phase spans directly under accord.task", all(n.endswith(".task") for n in names)),
        ("every turn sits under the span of its own phase", bool(turns) and phase_ok),
        ("the lock record is under lock.task",
         any(dict(s.attributes).get("moltbook.message.phase") == "locked" and
             turn_group.get(s.context.span_id) == "lock.task" for s in turns)),
        ("phase spans follow each other without overlap",
         all(a.end_time <= b.start_time for a, b in zip(groups, groups[1:]))),
        ("each phase announced from inside its own span", set(announced[1:]) == group_ids and len(announced) == 1 + len(groups)),
        ("phase spans carry the session", all(dict(s.attributes).get("session.id") for s in groups)),
    ]
    # SCOPE slow: after the first turn, the rest are recorded after the run; the run itself is not held up.
    exporter.clear()
    accord_runner.LIVE_TURN_BUDGET = -1.0
    with obs.observe_session():
        slow, _bus = T.run_accord(T.accord_models())
    slow_turns = [s for s in exporter.get_finished_spans() if s.name.endswith(".agent")]
    checks += [
        ("slow SCOPE: ACCORD still locks", slow.get("status") == "locked"),
        ("slow SCOPE: every turn still recorded", len(slow_turns) == len(slow.get("transcript") or [None])),
    ]
    print("phase spans:", names)
    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    failed = sum(not ok for _, ok in checks)
    print(f"\n{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
