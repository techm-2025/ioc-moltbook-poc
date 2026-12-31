#!/usr/bin/env python3
"""Offline test: a finished negotiation reaches SCOPE with the right links, one model call per turn (SCOPE reads
claims only from those), and no secrets. Spans go to a stand-in collector on this machine; nothing else is sent.

    docker compose run --rm -T --no-deps --entrypoint python bridge tests/test_scope.py
"""
import http.server
import json
import os
import sys
import tempfile
import threading


class Sink(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


sink = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Sink)
threading.Thread(target=sink.serve_forever, daemon=True).start()
os.environ.update(OTLP_HTTP_ENDPOINT=f"http://127.0.0.1:{sink.server_port}", OBSERVE_ENABLED="true", OBSERVE_TRACE_CONTENT="true",
                  OBSERVE_TELEMETRY="false", MOLTBOOK_API_KEY="moltbook-secret", LITELLM_API_KEY="litellm-secret",
                  MYCELIUM_BASE_URL="http://mycelium.invalid", BRIDGE_STATE_PATH=os.path.join(tempfile.mkdtemp(), "state.json"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bridge_service as bs  # noqa: E402
import observability as obs  # noqa: E402

AGENTS = ["financeguard", "careermax", "studentlife", "riskanalyst"]
POST = {"id": "p1", "title": "NYU or ASU", "content": "NYU with no aid, or ASU with $25,000 a year?"}


def negotiation(broken=False):
    out = []

    def add(sender, kind, content):
        out.append({"id": str(len(out)), "sender_handle": sender, "message_type": kind,
                    "content": content if isinstance(content, str) else json.dumps(content),
                    "created_at": f"2026-12-30T10:00:{len(out):02d}+00:00"})

    def ask(round_, offer):
        for a in AGENTS:
            add(obs.ENGINE, "coordination_tick", {"payload": {"participant_id": a, "round": round_, "action": "respond",
                "current_offer": offer, "next_proposer_id": "careermax", "can_counter_offer": a == "careermax"}})

    add("financeguard", "coordination_join", {"handle": "financeguard"})
    ask(1, {"school": "NYU"})
    add("financeguard", "direct", {"action": "reject"})
    add("financeguard", "broadcast", "NYU without aid means about $90,000 of debt a year.")
    add("careermax", "direct", {"offer": {"school": "ASU", "town": "Paris"}})
    add(obs.ENGINE, "coordination_tick", {"error": "counter_offer_invalid_keys", "instruction": "Use only the listed keys.",
                                          "payload": {"participant_id": "careermax"}})
    add("careermax", "direct", {"offer": {"school": "ASU"}})
    add("studentlife", "direct", {"action": "accept"})
    add("riskanalyst", "direct", {"action": "reject"})
    ask(2, {"school": "ASU"})
    for a in AGENTS:
        add(a, "direct", {"action": "accept"})
    add(obs.ENGINE, "coordination_consensus", {"plan": "Choose ASU.", "assignments": {}, "broken": broken})
    return out[::-1]   # Mycelium lists the newest first


def main() -> int:
    if not obs.SDK_AVAILABLE:
        print("ioa-observe-sdk is not installed: run this in the bridge image")
        return 1
    obs.init_observability()
    from opentelemetry import trace
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    memory = InMemorySpanExporter()
    trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(memory))
    if len(sys.argv) > 1:   # keep the spans in this folder as well, in the form phase2/direct records them
        sys.path.append(sys.argv[2])
        from span_recorder import JsonlSpanRecorder

        trace.get_tracer_provider().add_span_processor(JsonlSpanRecorder(sys.argv[1], "bridge"))

    posted, state = [], {"now": "complete"}
    bs.time.sleep = lambda _s: None
    bs.MoltbookClient._post = lambda self, path, payload: posted.append(path) or {}
    bs.MoltbookClient._get = lambda self, path, params=None: {"posts": [POST]}
    bs.MyceliumClient._get = lambda self, path, params=None: (
        {"messages": negotiation(state["now"] == "failed")} if "coordination-sessions" in path and path.endswith("messages")
        else {"messages": []} if path.endswith("messages") else {"state": state["now"]})
    bs.MyceliumClient._post = lambda self, path, payload: {"coordination_session_id": "s1", "joined_at": "2026-12-30T10:00:00+00:00"}
    bs.MyceliumClient.clear_room_plan = lambda self, room: []
    bridge = bs.MoltbookMyceliumBridge(bs.make_config_from_env())
    bridge.get_proxy_snapshot = lambda: {}
    bridge.summarize_consensus_for_moltbook = lambda payload: {"consensus_outcome": "ASU.", "agent_comments": []}

    def run():
        memory.clear()
        result = bridge.rerun_topic_by_id("p1", post_kickoff_comment=False, post_final_comment=False)
        return result, memory.get_finished_spans()

    result, spans = run()
    result = dict(result)   # the bridge's state changes with the next run
    turns = [s for s in spans if s.name.endswith(".agent")]
    chats = [s for s in spans if s.name.endswith(".chat")]
    number = {format(s.context.span_id, "016x"): i for i, s in enumerate(turns)}
    links = [sorted(number[x] for x in s.attributes.get("ioa_observe.handoff.source.span_ids", ()) if x in number) for s in turns]
    everything = "".join(json.dumps(dict(s.attributes), default=str) for s in spans)
    ends = [s for s in spans if s.name == "session.end"]
    # 0 round 1; 1-2 financeguard; 3 careermax; 4 correction; 5 careermax; 6-7 others; 8 round 2; 9-12 answers; 13 consensus
    want = [[], [0], [0], [0], [3], [4], [0], [0], [1, 2, 3, 5, 6, 7], [8], [8], [8], [8], [9, 10, 11, 12]]
    failed, failed_spans = run_failed(state, run)
    checks = [
        ("the run finished without publishing", result["status"] == "rerun_complete_not_published"),
        ("nothing was posted on Moltbook", posted == []),
        ("14 turns, each round once", len(turns) == 14),
        (f"links follow the real messages: {links}", links == want),
        ("every turn has its own model call", sorted(c.parent.span_id for c in chats) == sorted(t.context.span_id for t in turns)),
        ("the reasoning is in a model call", any("$90,000" in c.attributes["gen_ai.output.messages"] for c in chats)),
        ("the first request answers the post", "ASU with $25,000" in chats[0].attributes["gen_ai.input.messages"]),
        ("no keys in any span", "secret" not in everything),
        ("no automatic HTTP spans", not any(s.name in ("GET", "POST") for s in spans)),
        ("the session ends once", len(ends) == 1),
        ("a failed negotiation is recorded too", failed["status"].startswith("session_failed")
         and sum(s.name.endswith(".agent") for s in failed_spans) == 14),
    ]
    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    bad = sum(not ok for _, ok in checks)
    print(f"\n{len(checks) - bad}/{len(checks)} passed")
    return 1 if bad else 0


def run_failed(state, run):
    state["now"] = "failed"
    return run()


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)   # the SDK's exit handler would wait for its threads
