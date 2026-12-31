#!/usr/bin/env python3
"""Offline test: the SCOPE span tree `scope_ingest.py` builds for a post and its comment thread.

A post with three comments: c1 and c2 answer the post, c3 answers c1 (and is written after c2). Checks that

* each reply's handoff source (`ioa_observe.handoff.source.span_ids`, the only reply link SCOPE reads) is the
  span of the comment it answers, not the one written just before it;
* inputs and outputs are plain text: the post's input is its title and text (SCOPE's goal), a comment's the input it is given (stand-ins
  here; the real one is checked on its own);
* there is no stand-in reader agent or fetch tool;
* each span sits at the comment's real `created_at` moved by one delta so the post lands at ingest time (OTel start
  time and SCOPE's `ioa_start_time`), or at the real date with SCOPE_INGEST_ORIGINAL_TIMES=1;
* every span carries the post id;
* each turn has one `moltbook-replay.chat` span (an LLM call to SCOPE, the only place its symbolic extractor reads
  claims from): a child of the turn's agent span, linked by `ioa_observe.agent.span_id`, starting after it, with
  the post, the comment's trail and the latest replies on its level as its input messages and the turn's text as its
  output message (OpenTelemetry's GenAI format); none with SCOPE_INGEST_LLM_SPANS=0;
* which comments are in that input, as messages and as text, on a thread five levels deep (`nested_checks`).

Uses the real Observe SDK with an unreachable collector; spans are read from an in-memory exporter.

    docker run --rm -v <bridge dir>:/w -w /w --entrypoint python ioc-direct-bridge:latest tests/test_scope_ingest.py
"""
import json
import os
import time
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ.update(OTLP_HTTP_ENDPOINT="http://127.0.0.1:9", OBSERVE_ENABLED="true", OBSERVE_TRACE_CONTENT="true",
                  OBSERVE_SESSION_END_DELAY="0")
from tracing import observability as obs  # noqa: E402
from tracing import scope_ingest  # noqa: E402

POST = {
    "id": "p1",
    "title": "NYU or ASU?",
    "content": "Which university should I choose?",
    "author": {"name": "asker"},
    "created_at": "2026-12-08T12:00:00.000Z",
    "comments": [
        {"id": "c1", "author": {"name": "alice"}, "content": "ASU: the scholarship matters.",
         "created_at": "2026-12-08T12:01:00.000Z",
         "replies": [{"id": "c3", "author": "carol", "content": "Agree with alice, debt is the risk.",
                      "created_at": "2026-12-08T12:03:00.000Z"}]},
        {"id": "c2", "author": "bob", "content": "NYU: the network pays off.",
         "created_at": "2026-12-08T12:02:00.000Z"},
    ],
}


def ns(iso):
    return scope_ingest._iso_to_ns(iso)


def ingest(post):
    """Ingest a post with a stand-in input per comment."""
    comments = scope_ingest.normalise_comments(post["comments"])
    return scope_ingest.ingest_moltbook_post(post, inputs={c["id"]: f"context of {c['id']}" for c in comments})


def said(span, which):
    """[(role, name, text)] of a chat span's `input` or `output` messages."""
    return [(m["role"], m.get("name"), "".join(p["content"] for p in m["parts"] if p["type"] == "text"))
            for m in json.loads(span.attributes.get(f"gen_ai.{which}.messages") or "[]")]


# (id, the comment it answers, author, text), five levels deep; ids are the order of posting, the post is 0.
NESTED = [(1, 0, "A", "ASU. The scholarship covers most of the cost."), (2, 1, "B", "But NYU is close to Wall Street."),
          (3, 1, "C", "Compare the total cost."), (4, 1, "D", "Cost matters less if NYU leads to a better job."),
          (5, 0, "E", "Which city do you prefer?"), (6, 4, "A", "The debt is certain. " + "x" * 3000),
          (7, 4, "B", "NYU's network makes a job more likely. " + "y" * 3000), (8, 7, "C", "Only if you use it."),
          (9, 7, "D", "Alumni referrals open doors."), (10, 9, "A", "ASU has alumni too."),
          (11, 9, "C", "Referrals get interviews, not offers."), (12, 9, "E", "How many students get one?"),
          (13, 9, "A", "Then compare hiring numbers."), (14, 9, "B", "Fair. Check hiring numbers."),
          (15, 9, "C", "Written after 14."), (16, 0, "F", "Third top-level comment."), (17, 0, "G", "Fourth."),
          (18, 0, "H", "Fifth."), (19, 99, "I", "Its parent is missing.")]


def nested_checks() -> list:
    post = {"id": "p", "author": "Asker", "title": "NYU or ASU?", "content": "For a finance master's."}
    thread = [{"id": f"n{i}", "parent_id": f"n{to}" if to else "p", "author": who, "content": text}
              for i, to, who, text in NESTED]
    by_text = {text: i for i, _to, _who, text in NESTED}
    inputs = scope_ingest.comment_inputs(post, thread)

    def turns(n):
        """The turn numbers in comment n's messages, after the post."""
        messages = scope_ingest._messages(post, thread, n - 1)
        return [by_text[m["parts"][0]["content"]] for m in messages[1:]]

    def same_in_text(n):
        return all((c["content"] in inputs[f"n{n}"]) == (i in turns(n)) for i, c in enumerate(thread, start=1))

    everyone = range(1, len(thread) + 1)
    text = inputs["n14"]
    order = ["Original Post (@Asker):\nNYU or ASU?\n\nFor a finance master's.", "Thread Trail:\n- [Level 1, Turn 1, @A]",
             "- [Level 2, Turn 4, @D]", "- [Level 3, Turn 7, @B]", "Replying To (Level 4, Turn 9, @D):\nAlumni",
             "Earlier Replies on the Same Level (Level 5):\n- [Turn 11, @C]", "- [Turn 12, @E]", "- [Turn 13, @A]"]
    at = [text.find(part) for part in order]
    return [
        ("nested: the whole trail, then the latest 3 earlier replies on the same level", turns(14) == [1, 4, 7, 9, 11, 12, 13]),
        ("nested: a later reply on the same level is left out", 15 not in turns(14)),
        ("nested: fewer than 3 earlier replies are all in", turns(12) == [1, 4, 7, 9, 10, 11] and turns(9) == [1, 4, 7, 8]),
        ("nested: the first reply to a comment has the trail only", turns(8) == [1, 4, 7] and turns(2) == [1]),
        ("nested: a top-level comment has up to 3 earlier top-level ones", turns(1) == [] and turns(18) == [5, 16, 17]),
        ("nested: a reply to a missing comment answers the post", turns(19) == [16, 17, 18]),
        ("nested: the post comes first in every input", all(
            scope_ingest._messages(post, thread, n - 1)[0]["parts"][0]["content"] == "NYU or ASU?\n\nFor a finance master's."
            for n in everyone)),
        ("nested: only the author's own comments are assistant messages",
         [(m["role"], m["name"]) for m in scope_ingest._messages(post, thread, 13)]
         == [("user", n) for n in ("Asker", "A", "D")] + [("assistant", "B")] + [("user", n) for n in "DCEA"]),
        ("nested: the text holds the same comments, uncut, for every comment", all(map(same_in_text, everyone))),
        ("nested: the text labels its parts in order", -1 not in at and at == sorted(at)),
        ("nested: a reply to the post says so", "Replying To: the original post (@Asker)" in inputs["n5"]
         and "Thread Trail" not in inputs["n5"]),
        ("nested: comments without ids answer the post", scope_ingest._parents(post, [
            {"id": "", "parent_id": ""}, {"id": "", "parent_id": ""}]) == [-1, -1]),
    ]


def main() -> int:
    if not obs._ensure():
        print("FAIL  Observe SDK did not initialise")
        return 1
    from opentelemetry import trace
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))
    t0 = time.time_ns()
    ingest(json.loads(json.dumps(POST)))
    t1 = time.time_ns()
    spans = exporter.get_finished_spans()

    agents = [s for s in spans if s.name.endswith(".agent")]
    by_comment = {s.attributes.get("moltbook.comment.id") or "post": s for s in agents}
    graph = next((s for s in spans if s.name == f"{scope_ingest.GRAPH}.graph"), None)

    def hx(span):
        return format(span.context.span_id, "016x")

    def source(key):
        return tuple(by_comment[key].attributes.get("ioa_observe.handoff.source.span_ids") or ())

    def attr(key, name):
        return by_comment[key].attributes.get(name)

    checks = nested_checks() + [("graph span exists", graph is not None),
              ("one agent span for the post and one per comment", sorted(by_comment) == ["c1", "c2", "c3", "post"]),
              ("no stand-in reader agent", not any(s.name == f"{obs.INITIATOR}.agent" for s in spans)),
              ("no stand-in fetch tool", not any(s.name.endswith(".tool") for s in spans))]
    if graph is None or sorted(by_comment) != ["c1", "c2", "c3", "post"]:
        return report(checks)

    checks += [
        ("post agent is its author", by_comment["post"].name == "asker.agent"),
        ("comment agents are their authors", [by_comment[k].name for k in ("c1", "c2", "c3")]
         == ["alice.agent", "bob.agent", "carol.agent"]),
        ("all agent spans are children of the graph span",
         all(s.parent and s.parent.span_id == graph.context.span_id for s in agents)),
        ("c1 replies to the post", source("c1") == (hx(by_comment["post"]),)),
        ("c2 replies to the post", source("c2") == (hx(by_comment["post"]),)),
        ("c3 replies to c1, not to c2 (written just before it)", source("c3") == (hx(by_comment["c1"]),)),
        ("post has no handoff source", not source("post")),
        ("c3 handoff trace id is c1's", tuple(attr("c3", "ioa_observe.handoff.source.trace_ids") or ())
         == (format(by_comment["c1"].context.trace_id, "032x"),)),
        ("post output is its plain text", attr("post", "ioa_observe.entity.output") == POST["content"]),
        ("post input is its title and text", attr("post", "ioa_observe.entity.input")
         == "Title: NYU or ASU?\n\nWhich university should I choose?"),
        ("c3 output is its plain text", attr("c3", "ioa_observe.entity.output") == "Agree with alice, debt is the risk."),
        ("c3 input is the input it was given", attr("c3", "ioa_observe.entity.input") == "context of c3"),
        ("c2 input is the input it was given", attr("c2", "ioa_observe.entity.input") == "context of c2"),
        ("c3 records its parent id", attr("c3", "moltbook.comment.parent_id") == "c1"),
        ("every agent span carries the post id", all(s.attributes.get("moltbook.post.id") == "p1" for s in agents)),
        ("every agent span carries the conversation id", all(s.attributes.get("gen_ai.conversation.id") == "p1" for s in agents)),
        ("graph input is small (no whole thread)", len(graph.attributes.get("ioa_observe.entity.input") or "") < 300),
    ]
    times = {"post": POST["created_at"], "c1": "2026-12-08T12:01:00.000Z", "c2": "2026-12-08T12:02:00.000Z",
             "c3": "2026-12-08T12:03:00.000Z"}
    # Replayed as of now: one delta (ingest time - the post's time) moves every turn, so the gaps are kept.
    shift = by_comment["post"].start_time - ns(POST["created_at"])
    checks.append(("post lands at ingest time", t0 <= by_comment["post"].start_time <= t1))
    checks.append(("delta is recorded on the spans",
                   abs(float(attr("c2", "moltbook.time_shift_s")) - shift / 1e9) < 1e-3))
    checks.append(("original created_at is kept", attr("c2", "moltbook.created_at") == times["c2"]))
    for key, iso in times.items():
        checks.append((f"{key} span starts at its created_at + delta", by_comment[key].start_time == ns(iso) + shift))
        checks.append((f"{key} ioa_start_time is its created_at + delta",
                       abs(float(by_comment[key].attributes.get("ioa_start_time")) - (ns(iso) + shift) / 1e9) < 1e-3))
        checks.append((f"{key} span ends after it starts", by_comment[key].end_time > by_comment[key].start_time))
    checks.append(("gaps between turns are unchanged",
                   by_comment["c3"].start_time - by_comment["c1"].start_time == ns(times["c3"]) - ns(times["c1"])))
    checks.append(("graph span covers the thread",
                   graph.start_time <= ns(POST["created_at"]) + shift and graph.end_time >= ns(times["c3"]) + shift))
    checks.append(("session.end stays at ingest time (SCOPE's trigger only sees new ones)",
                   all(t0 <= s.start_time <= t1 for s in spans if s.name == "session.end")))

    # One LLM call per turn, for SCOPE's claim extractor.
    chats = [s for s in spans if s.name == f"{obs.REPLAY_MODEL}.chat"]
    agent_of = {s.context.span_id: k for k, s in by_comment.items()}
    chat_by = {agent_of.get(s.parent.span_id if s.parent else None): s for s in chats}
    checks.append(("one chat span per turn", len(chats) == 4 and sorted(k for k in chat_by if k) == sorted(by_comment)))
    if sorted(k for k in chat_by if k) == sorted(by_comment):
        for key in ("post", "c3"):
            c, a = chat_by[key], by_comment[key]
            checks += [
                (f"{key} chat links its agent span", c.attributes.get("ioa_observe.agent.span_id") == hx(a)),
                (f"{key} chat starts after its agent span", a.start_time < c.start_time),
                (f"{key} chat ends within its agent span", c.end_time <= a.end_time),
                (f"{key} chat ioa_start_time (what SCOPE reads) is its own start, not the clock's",
                 abs(float(c.attributes.get("ioa_start_time")) - c.start_time / 1e9) < 1e-5),
                (f"{key} chat output is one assistant message, the turn's text",
                 said(c, "output") == [("assistant", a.name[:-len(".agent")], a.attributes.get("ioa_observe.entity.output"))]
                 and json.loads(c.attributes["gen_ai.output.messages"])[0].get("finish_reason") == "stop"),
                (f"{key} chat is a chat operation", c.attributes.get("gen_ai.operation.name") == "chat"),
                (f"{key} chat is in the agent's session",
                 c.attributes.get("session.id") and c.attributes.get("session.id") == a.attributes.get("session.id")),
                (f"{key} chat carries the agent id", c.attributes.get("agent_id") == a.attributes.get("agent_id")),
                (f"{key} chat is marked replayed", c.attributes.get("moltbook.replayed") is True),
                (f"{key} chat names its model", c.attributes.get("gen_ai.request.model") == obs.REPLAY_MODEL),
            ]

        post_said = ("user", "asker", "NYU or ASU?\n\nWhich university should I choose?")
        texts = {k: by_comment[k].attributes.get("ioa_observe.entity.output") for k in ("c1", "c2")}
        checks += [
            ("post chat input is the post", said(chat_by["post"], "input") == [post_said]),
            ("c1 chat input is the post only", said(chat_by["c1"], "input") == [post_said]),
            ("c2 chat input is the post and the earlier reply on its level",
             said(chat_by["c2"], "input") == [post_said, ("user", "alice", texts["c1"])]),
            ("c3 chat input is the post and the comment it answers, not c2 from another branch",
             said(chat_by["c3"], "input") == [post_said, ("user", "alice", texts["c1"])]),
        ]
        long, own = "x" * 5000, scope_ingest._messages(
            {"author": "asker", "title": "T", "content": "B"},
            [{"id": "1", "parent_id": "", "author": "alice", "content": "x" * 5000},
             {"id": "2", "parent_id": "1", "author": "asker", "content": "ok"},
             {"id": "3", "parent_id": "2", "author": "alice", "content": "later"}], 2)
        checks.append(("an author's own earlier comment is an assistant message, and nothing is cut",
                       [(m["role"], m["name"], m["parts"][0]["content"]) for m in own]
                       == [("user", "asker", "T\n\nB"), ("assistant", "alice", long), ("user", "asker", "ok")]))

    # A live protocol turn (accord_runner / concord_script_runner with SCOPE_AGENT_TURNS=bridge): record_turn(chat=True).
    exporter.clear()
    obs.record_turn({"from": "alice", "phase": "frame", "reply": "x", "display": "FRAME: we must cut cost."},
                    prior="Request to alice: frame the problem.", chat=True)
    obs.record_turn({"to": "alice", "phase": "frame", "request": "y", "display": "Bridge asks."}, prior="ctx")
    live = exporter.get_finished_spans()
    l_agent = next((s for s in live if s.name == "alice.agent"), None)
    l_chats = [s for s in live if s.name.endswith(".chat")]
    checks.append(("record_turn(chat=True): one chat span, under the agent's turn",
                   l_agent is not None and len(l_chats) == 1 and l_chats[0].parent.span_id == l_agent.context.span_id))
    if l_agent is not None and l_chats:
        checks.append(("record_turn(chat=True): chat input is the bridge's request, output the agent's reply",
                       said(l_chats[0], "input") == [("user", obs.INITIATOR, "Request to alice: frame the problem.")]
                       and said(l_chats[0], "output") == [("assistant", "alice", "FRAME: we must cut cost.")]))
        checks.append(("record_turn(chat=True): chat starts after its agent span", l_agent.start_time < l_chats[0].start_time))

    exporter.clear()
    os.environ["SCOPE_INGEST_LLM_SPANS"] = "0"
    try:
        ingest(json.loads(json.dumps(POST)))
    finally:
        os.environ.pop("SCOPE_INGEST_LLM_SPANS", None)
    checks.append(("SCOPE_INGEST_LLM_SPANS=0: no chat spans",
                   not any(s.name.endswith(".chat") for s in exporter.get_finished_spans())))

    # SCOPE_INGEST_ORIGINAL_TIMES=1 keeps the real dates.
    exporter.clear()
    os.environ["SCOPE_INGEST_ORIGINAL_TIMES"] = "1"
    try:
        ingest(json.loads(json.dumps(POST)))
    finally:
        os.environ.pop("SCOPE_INGEST_ORIGINAL_TIMES", None)
    r_agents = {s.attributes.get("moltbook.comment.id") or "post": s for s in exporter.get_finished_spans()
                if s.name.endswith(".agent")}
    for key, iso in times.items():
        checks.append((f"original times: {key} starts at its created_at", r_agents[key].start_time == ns(iso)))
    checks.append(("original times: no delta recorded", "moltbook.time_shift_s" not in r_agents["c2"].attributes))

    # A reply whose parent is not in the thread (e.g. past the fetched page) answers the post, and says so.
    exporter.clear()
    orphan = json.loads(json.dumps(POST))
    orphan["comments"] = [{"id": "c9", "parent_id": "gone", "author": "dave", "content": "Late reply.",
                           "created_at": "2026-12-08T12:05:00.000Z"}]
    ingest(orphan)
    o_agents = {s.attributes.get("moltbook.comment.id") or "post": s for s in exporter.get_finished_spans()
                if s.name.endswith(".agent")}
    checks.append(("orphan reply's handoff source is the post",
                   tuple(o_agents["c9"].attributes.get("ioa_observe.handoff.source.span_ids") or ())
                   == (hx(o_agents["post"]),)))
    checks.append(("orphan reply is marked", o_agents["c9"].attributes.get("moltbook.comment.parent_missing") is True))

    # Without timestamps on every message, no span is moved (a half-moved timeline would mislead).
    exporter.clear()
    untimed = json.loads(json.dumps(POST))
    untimed["comments"][1]["created_at"] = ""
    ingest(untimed)
    u_agents = [s for s in exporter.get_finished_spans() if s.name.endswith(".agent")]
    checks.append(("missing created_at: spans keep ingest time", all(s.start_time > ns(times["c3"]) for s in u_agents)))
    u_chats = {s.parent.span_id: s for s in exporter.get_finished_spans() if s.name.endswith(".chat") and s.parent}
    checks.append(("missing created_at: each chat still starts after its agent span",
                   len(u_chats) == len(u_agents)
                   and all(a.context.span_id in u_chats and a.start_time < u_chats[a.context.span_id].start_time
                           for a in u_agents)))
    return report(checks)


def report(checks) -> int:
    failed = 0
    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
        failed += not ok
    print(f"\n{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


class ThreadFiles(unittest.TestCase):
    """read_thread: every kind of thread file gives the same post and comments, and a broken one is refused before SCOPE is paid."""
    POST = {"id": "p", "title": "T", "content": "B", "author": "x", "created_at": "2026-01-01T00:00:00Z"}
    REPLY = {"id": "a", "parent_id": "p", "author": "y", "content": "One.", "created_at": "2026-01-01T00:01:00Z"}

    def test_the_kinds(self):
        want = scope_ingest.read_thread({"post": self.POST, "comments": [self.REPLY]})
        self.assertEqual([c["id"] for c in want[1]], ["a"])
        self.assertEqual(scope_ingest.read_thread({**self.POST, "comments": [self.REPLY]}), want)
        corpus = {"root_post": {"post_id": "p", "title": "T", "content": "B", "author_handle": "x", "created_at_utc": self.POST["created_at"]},
                  "turns": [{"comment_id": "a", "parent_id": None, "author_handle": "y", "content": "One.", "created_at_utc": self.REPLY["created_at"]}],
                  "ground_truth": {"code": "SECRET LABEL"}}
        self.assertEqual(scope_ingest.read_thread(corpus), want)

    def test_refused(self):
        for bad in ({}, {"post": self.POST, "comments": []}, {"post": {**self.POST, "author": ""}, "comments": [self.REPLY]},
                    {"post": self.POST, "comments": [{**self.REPLY, "content": ""}]}):
            with self.assertRaises(ValueError):
                scope_ingest.read_thread(bad)


if __name__ == "__main__":
    ok = unittest.TextTestRunner().run(unittest.defaultTestLoader.loadTestsFromTestCase(ThreadFiles)).wasSuccessful()
    sys.exit(main() or not ok)
