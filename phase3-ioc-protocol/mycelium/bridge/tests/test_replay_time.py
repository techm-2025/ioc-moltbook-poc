#!/usr/bin/env python3
"""Offline test: a replayed message's span sits at the message's real time (created_at), not at the
moment the bridge replays it, so the conductor's turns do not pile up at the end of a phase in SCOPE.

    docker compose run --rm -T --no-deps -e OBSERVE_ENABLED=0 --entrypoint python bridge tests/test_replay_time.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ["OBSERVE_ENABLED"] = "0"   # no SCOPE export; spans go to the in-memory exporter below
import observability as obs  # noqa: E402
from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402

exporter = InMemorySpanExporter()
provider = TracerProvider()
provider.add_span_processor(SimpleSpanProcessor(exporter))
tracer = provider.get_tracer("test")
obs._ready = True   # annotate() writes to the active span


def replay(created_at: str):
    with tracer.start_as_current_span("conductor.agent"):
        obs._replay_turn("hello")(prior="", created_at=created_at, index=0, phase="concord")
    return exporter.get_finished_spans()[-1]


def main() -> int:
    checks = []
    real = "2026-12-08T17:13:52.934435+00:00"
    span = replay(real)
    want = obs._iso_to_ns(real)
    checks.append(("created_at parsed", want == 1796750032934435000))
    checks.append(("span starts at created_at", span.start_time == want))
    checks.append(("span lasts 1 ms", span.end_time - span.start_time == obs.REPLAY_SPAN_NS))
    checks.append(("marked real_time", span.attributes.get("moltbook.replay.real_time") is True))
    checks.append(("still marked replayed", span.attributes.get("moltbook.replayed") is True))
    checks.append(("Z suffix parsed", obs._iso_to_ns("2026-12-08T17:13:52.934435Z") == want))

    untimed = replay("")
    checks.append(("no created_at: replay time kept", untimed.start_time > want and untimed.end_time >= untimed.start_time))
    checks.append(("no created_at: not marked real_time", untimed.attributes.get("moltbook.replay.real_time") is False))
    checks.append(("bad created_at ignored", obs._iso_to_ns("not a date") == 0))

    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    failed = sum(not ok for _, ok in checks)
    print(f"\n{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
