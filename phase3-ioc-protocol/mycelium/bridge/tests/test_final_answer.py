#!/usr/bin/env python3
"""Offline test: the summariser's span is marked as the session's final response for SCOPE
(`mas.response.final=true`) and its output carries the summary under `final_answer`.

Uses the real Observe SDK with an unreachable collector; spans are read from an in-memory exporter.
    docker compose run --rm -T --no-deps --entrypoint python bridge tests/test_final_answer.py
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ.update(OTLP_HTTP_ENDPOINT="http://127.0.0.1:9", OBSERVE_ENABLED="true", OBSERVE_TRACE_CONTENT="true")
import observability as obs  # noqa: E402
import summariser_module as sm  # noqa: E402

AGENTS = ["financeguard", "careermax", "studentlife", "riskanalyst"]
REPLY = {"consensus_outcome": "No agreement: option A is the best found.",
         "agent_comments": [{"agent": a, "comment": f"{a} view"} for a in AGENTS]}


class FakeResponse:
    status_code = 200
    text = ""

    def json(self):
        return {"choices": [{"message": {"content": json.dumps(REPLY)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}


def main() -> int:
    if not obs._ensure():
        print("FAIL  Observe SDK did not initialise")
        return 1
    from opentelemetry import trace
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))
    sm.requests.Session.post = lambda self, *a, **k: FakeResponse()

    result = sm.summarize_for_moltbook({"topic": {"title": "t"}}, api_key="test-key", model="m")
    spans = [s for s in exporter.get_finished_spans() if s.name == "consensus_summarizer.agent"]
    span = spans[-1] if spans else None
    output = json.loads((span.attributes.get("ioa_observe.entity.output") or "{}")) if span else {}
    checks = [
        ("result carries final_answer", result.get("final_answer") == REPLY["consensus_outcome"]),
        ("summariser span exported", span is not None),
        ("span marked mas.response.final", bool(span) and span.attributes.get("mas.response.final") is True),
        ("span output has final_answer", output.get("final_answer") == REPLY["consensus_outcome"]),
        ("api key not in span input", bool(span) and "test-key" not in str(span.attributes.get("ioa_observe.entity.input"))),
    ]
    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    failed = sum(not ok for _, ok in checks)
    print(f"\n{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
