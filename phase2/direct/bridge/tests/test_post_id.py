#!/usr/bin/env python3
"""Offline test: a run's SCOPE spans carry the Moltbook post it negotiates (`moltbook.post.id`), the marker the
agents receive names it (`post=`), and the next run starts without it. Needs the Observe SDK (bridge image):

    docker run --rm -v <direct dir>:/direct -w /direct/bridge --entrypoint python ioc-direct-bridge:latest tests/test_post_id.py
"""
import os
import re
import sys

os.environ.update(OTLP_HTTP_ENDPOINT="http://127.0.0.1:9", OBSERVE_ENABLED="true", OBSERVE_TRACE_CONTENT="true",
                  OBSERVE_REALTIME_OBSERVABILITY_ENABLED="false")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from tracing import observability as obs  # noqa: E402

FAILS = []
POST = "4bdf9484-0fc0-417b-afe9-aa685a9ec2b4"


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + ("" if ok else f"\n      {detail}"))
    if not ok:
        FAILS.append(name)


if not obs._ensure():
    print("SKIP: the Observe SDK is not installed here (run it in the bridge image)")
    sys.exit(0)
from opentelemetry import trace  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402

exporter = InMemorySpanExporter()
trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))


@obs.traced("graph", "moltbook_topic_negotiation", session=True)
def run(post_id):
    obs.set_post_id(post_id)
    with obs.task_span("accord"):
        marker = obs.scope_marker()
        obs.record_turn({"to": "sim_a", "request": "<wire>", "display": "To sim_a:\nACCORD frame: say it."}, "")
    return marker


marker = run(POST)
spans = [s for s in exporter.get_finished_spans() if s.name not in ("session.start", "session.end")]
tagged = {s.name: dict(s.attributes).get(obs.POST_KEY) for s in spans}
check("the marker names the post", marker.endswith(f" post={POST}]") and re.search(r"trace=[0-9a-f]{32} parent=[0-9a-f]{16}", marker),
      marker)
for name in ("moltbook_topic_negotiation.graph", "accord.task", "moltbook_bridge.agent"):
    check(f"{name} carries moltbook.post.id", tagged.get(name) == POST, repr(tagged))

exporter.clear()


@obs.traced("graph", "moltbook_topic_negotiation", session=True)
def run_without_post():
    with obs.task_span("accord"):
        return obs.scope_marker()


marker = run_without_post()
check("the next run starts without the post", "post=" not in marker
      and not any(dict(s.attributes).get(obs.POST_KEY) for s in exporter.get_finished_spans()), marker)

print(f"\nFAIL: {len(FAILS)} failing" if FAILS else "\nok: post id on spans and marker")
sys.exit(1 if FAILS else 0)
