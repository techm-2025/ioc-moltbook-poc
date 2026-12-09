"""Span recording (span_recorder.py) and replay (scripts/replay_to_scope.py). No network, no SCOPE.

Needs the OpenTelemetry SDK, so run it in the bridge image with the repo mounted (from phase3-ioc-protocol/direct/):

    docker run --rm -v "$PWD":/w -w /w --entrypoint python ioc-direct-bridge:latest bridge/tests/test_span_recorder.py
"""
from __future__ import annotations

import filecmp
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
BRIDGE = os.path.dirname(HERE)
DIRECT = os.path.dirname(BRIDGE)
PLUGIN_COPY = os.path.join(DIRECT, "hermes", "agents", "common", "plugins", "scope_observe", "span_recorder.py")
sys.path.insert(0, BRIDGE)

import span_recorder  # noqa: E402


def load_replay():
    spec = importlib.util.spec_from_file_location("replay_to_scope", os.path.join(DIRECT, "scripts", "replay_to_scope.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SID = "moltbook-direct-poc_11111111-2222-3333-4444-555555555555"


class RecorderTest(unittest.TestCase):
    def setUp(self):
        from opentelemetry.sdk.trace import TracerProvider

        self.root = tempfile.mkdtemp()
        self.provider = TracerProvider()
        self.provider.add_span_processor(span_recorder.JsonlSpanRecorder(self.root, "financeguard"))
        self.tracer = self.provider.get_tracer("test")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _record_run(self):
        with self.tracer.start_as_current_span("accord.task", attributes={"session.id": SID}) as phase:
            with self.tracer.start_as_current_span("financeguard.agent", attributes={"session.id": SID, "agent_id": "financeguard"}) as agent:
                agent_hex = format(agent.get_span_context().span_id, "016x")
                trace_hex = format(phase.get_span_context().trace_id, "032x")
                phase_hex = format(phase.get_span_context().span_id, "016x")
                with self.tracer.start_as_current_span("gpt-4o.chat", attributes={
                        "session.id": SID, "gen_ai.usage.input_tokens": 1200,
                        "ioa_observe.agent.span_id": agent_hex,
                        "gen_ai.input.messages": f"[scope-session: {SID} trace={trace_hex} parent={phase_hex}] go"}):
                    pass
        with self.tracer.start_as_current_span("no-session.span"):
            pass
        with self.tracer.start_as_current_span("session.end", attributes={"session.id": SID, "session.ended_at": 1765000000.5}):
            pass
        return trace_hex, phase_hex, agent_hex

    def _file(self):
        return os.path.join(self.root, SID, "financeguard.jsonl")

    def test_records_otlp_json_lines_per_session(self):
        trace_hex, _phase, agent_hex = self._record_run()
        with open(self._file(), encoding="utf-8") as fh:
            lines = [json.loads(l) for l in fh]
        names = [l["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["name"] for l in lines]
        self.assertEqual(names, ["gpt-4o.chat", "financeguard.agent", "accord.task", "session.end"])  # no-session skipped
        chat = lines[0]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        self.assertEqual(chat["traceId"], trace_hex)          # hex, not base64
        self.assertEqual(chat["parentSpanId"], agent_hex)
        self.assertEqual(len(chat["spanId"]), 16)
        self.assertIsInstance(chat["kind"], int)

    def test_session_folder_is_writable_by_all(self):
        self._record_run()  # bridge and agents run as different users and share the folder
        self.assertEqual(os.stat(os.path.join(self.root, SID)).st_mode & 0o777, 0o777)

    def test_install_is_off_without_record_dir(self):
        os.environ.pop("OBSERVE_RECORD_DIR", None)
        self.assertIsNone(span_recorder.install("x", provider=self.provider))

    def test_replay_rewrites_ids_times_and_markers(self):
        trace_hex, phase_hex, agent_hex = self._record_run()
        replay = load_replay()
        items = replay.read_recording([os.path.join(self.root, SID)])
        rw = replay.Rewriter(items, now_ns=2_000_000_000 * replay.NS)
        out = {s["name"]: s for _r, _sc, s in rw.items(items)}

        new_sid = rw.sessions[SID]
        self.assertTrue(new_sid.startswith("moltbook-direct-poc_") and new_sid != SID)
        chat, agent, phase = out["gpt-4o.chat"], out["financeguard.agent"], out["accord.task"]
        for span in out.values():
            self.assertEqual(replay.attr(span, "session.id"), new_sid)
            self.assertNotEqual(span["traceId"], trace_hex)
        self.assertEqual(chat["parentSpanId"], agent["spanId"])                  # links kept
        self.assertEqual(agent["parentSpanId"], phase["spanId"])
        self.assertEqual(replay.attr(chat, "ioa_observe.agent.span_id"), agent["spanId"])
        marker = replay.attr(chat, "gen_ai.input.messages")
        self.assertIn(f"[scope-session: {new_sid} trace={phase['traceId']} parent={phase['spanId']}]", marker)
        self.assertNotIn(agent_hex, json.dumps(list(out.values())))
        self.assertEqual(replay.attr(chat, "gen_ai.usage.input_tokens"), "1200")  # other values untouched
        end = out["session.end"]
        self.assertEqual(int(max(int(s["endTimeUnixNano"]) for s in out.values())), 2_000_000_000 * replay.NS)  # ends "now"
        ended_at = float(replay.attr(end, "session.ended_at"))
        self.assertAlmostEqual(ended_at, 1765000000.5 + rw.delta_ns / replay.NS, places=3)

    def test_app_name_override(self):
        self._record_run()
        replay = load_replay()
        items = replay.read_recording([os.path.join(self.root, SID)])
        rw = replay.Rewriter(items, app_name="moltbook-direct-replay")
        self.assertTrue(rw.sessions[SID].startswith("moltbook-direct-replay_"))

    def test_requests_group_and_batch(self):
        self._record_run()
        replay = load_replay()
        items = replay.read_recording([os.path.join(self.root, SID)])
        reqs = replay.to_requests(items, batch=3)
        self.assertEqual([sum(len(ss["spans"]) for rs in r["resourceSpans"] for ss in rs["scopeSpans"]) for r in reqs], [3, 1])


class ClickHouseRowTest(unittest.TestCase):
    def test_row_to_item(self):
        replay = load_replay()
        row = {"Timestamp": "2026-12-09 07:41:34.817217607", "TraceId": "a" * 32, "SpanId": "b" * 16,
               "ParentSpanId": "", "TraceState": "", "SpanName": "x.agent", "SpanKind": "Internal",
               "ServiceName": "moltbook-direct-poc", "ResourceAttributes": {"service.name": "moltbook-direct-poc"},
               "ScopeName": "ioa_observe", "ScopeVersion": "", "SpanAttributes": {"session.id": SID},
               "Duration": 1500, "StatusCode": "Ok", "StatusMessage": "",
               "Events.Timestamp": [], "Events.Name": [], "Events.Attributes": [],
               "Links.TraceId": [], "Links.SpanId": [], "Links.TraceState": [], "Links.Attributes": []}
        resource, scope, span = replay.row_to_item(row)
        self.assertEqual(span["startTimeUnixNano"], "1796802094817217607")
        self.assertEqual(int(span["endTimeUnixNano"]) - int(span["startTimeUnixNano"]), 1500)
        self.assertEqual((span["kind"], span["status"]["code"]), (1, 1))
        self.assertNotIn("parentSpanId", span)
        self.assertEqual(replay.attr(span, "session.id"), SID)
        self.assertEqual(replay.attr(resource, "service.name"), "moltbook-direct-poc")


    def test_text_epoch_times_move_with_the_replay(self):
        """ClickHouse gives every value back as text; SCOPE lists a session by its ioa_start_time."""
        replay = load_replay()
        start = "2026-12-09 08:32:46.864087961"
        row = {"Timestamp": start, "TraceId": "a" * 32, "SpanId": "b" * 16, "SpanName": "session.start",
               "Duration": 0, "SpanAttributes": {"session.id": SID, "ioa_start_time": "1796805166.864148",
                                                  "session.started_at": "1796805166", "gen_ai.usage.input_tokens": "1796805166",
                                                  "note_at": "not a time"}}
        item = replay.row_to_item(row)
        rw = replay.Rewriter([item], now_ns=1796805166_864087961 + 3600 * replay.NS)
        span = rw.span(item[2])
        self.assertAlmostEqual(float(replay.attr(span, "ioa_start_time")), 1796805166.864148 + 3600, places=3)
        self.assertEqual(replay.attr(span, "session.started_at"), str(1796805166 + 3600))   # int text stays int text
        self.assertEqual(replay.attr(span, "gen_ai.usage.input_tokens"), "1796805166")     # not a time key
        self.assertEqual(replay.attr(span, "note_at"), "not a time")


    def test_times_inside_text_move_too(self):
        """The ACCORD lock record and the CONCORD run record carry real times in their JSON text; SCOPE reads the
        protocols' token windows from them, so they must move with the spans (plain and escaped quotes)."""
        replay = load_replay()
        item = replay.row_to_item({"Timestamp": "2026-12-09 08:32:46.000000000", "TraceId": "a" * 32, "SpanId": "b" * 16,
                                   "SpanName": "x.agent", "Duration": 0, "SpanAttributes": {"session.id": SID}})
        rw = replay.Rewriter([item], now_ns=1796805166 * replay.NS + 100 * replay.NS)
        plain = ('{"timing": {"started_at": 1796805000.25, "locked_at": 1796805060}, "count": 1700000000, '
                 '"marks": [[1796805100.5, "anchors"]], "id": "x1796805100"}')
        escaped = json.dumps(plain)
        self.assertEqual(json.loads(rw.text(plain))["timing"], {"started_at": 1796805100.25, "locked_at": 1796805160})
        moved = json.loads(rw.text(plain))
        self.assertEqual(moved["count"], 1700000000)                  # outside the run's time range
        self.assertEqual(moved["marks"], [[1796805200.5, "anchors"]])  # CONCORD's phase marks
        self.assertEqual(moved["id"], "x1796805100")                   # part of a word
        self.assertEqual(json.loads(json.loads(rw.text(escaped)))["timing"]["locked_at"], 1796805160)


class CopyTest(unittest.TestCase):
    @unittest.skipUnless(os.path.exists(PLUGIN_COPY), "plugin copy not mounted")
    def test_plugin_copy_is_identical(self):
        self.assertTrue(filecmp.cmp(os.path.join(BRIDGE, "span_recorder.py"), PLUGIN_COPY, shallow=False),
                        "hermes/.../scope_observe/span_recorder.py must stay identical to bridge/span_recorder.py")


if __name__ == "__main__":
    unittest.main()
