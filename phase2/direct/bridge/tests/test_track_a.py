#!/usr/bin/env python3
"""Offline test: Amlan's Track A code in this stack's SCOPE ingest (bridge/track_a.py).

Checks that

* his loader is used: a changed thread fails its checksum, an unknown id is refused;
* a corpus thread becomes our post and comments with the real reply links, his context on every comment span and
  nothing of the labels anywhere;
* his context can be built for a live thread too: replies, deep branches and replies whose parent is missing;
* the ingest's own input (`scope_ingest.comment_inputs`) is the default, and passes his leak guard on a corpus thread;
* the receipt is valid in his own format, with one receipt turn per agent span (his scorer's span check).

Needs the Observe SDK and his code, so run it in the bridge image with phase2/scope_integration/poc mounted:

    docker run --rm -v <direct dir>/bridge:/w -v <repo>/phase2/scope_integration/poc:/scope_integration:ro -w /w \
        --entrypoint python ioc-direct-bridge:latest tests/test_track_a.py
"""
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ.update(OTLP_HTTP_ENDPOINT="http://127.0.0.1:9", OBSERVE_ENABLED="true", OBSERVE_TRACE_CONTENT="true",
                  OBSERVE_SESSION_END_DELAY="0", OBSERVE_REALTIME_OBSERVABILITY_ENABLED="false")
import track_a  # noqa: E402

FAILS = []
CID = "ta_fail_005"


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + ("" if ok else f"\n      {detail}"))
    if not ok:
        FAILS.append(name)


if not os.path.isdir(track_a.TRACK_A_SRC):
    print(f"SKIP: Amlan's code is not mounted at {track_a.TRACK_A_SRC}")
    sys.exit(0)
loader, _ = track_a._modules()

# --- his loader ---
loaded = track_a.load_thread(CID)
check("loads a thread by corpus id", loaded.corpus_id == CID)
gt = loaded.ground_truth
check("labels are kept apart from the blind thread", not hasattr(loaded.blind, "ground_truth") and gt.label)
try:
    track_a.load_thread("ta_fail_999")
    check("unknown corpus id refused", False, "no error")
except loader.IntegrityError:
    check("unknown corpus id refused", True)

tmp = tempfile.mkdtemp()
try:
    data = os.path.dirname(track_a.DEFAULT_MANIFEST)
    shutil.copytree(data, os.path.join(tmp, "data"))
    manifest = json.load(open(track_a.DEFAULT_MANIFEST, encoding="utf-8"))
    rel = next(e["relative_path"] for e in manifest["entries"] if e["corpus_id"] == CID)
    path = os.path.join(tmp, "data", rel)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(" ")
    try:
        track_a.load_thread(CID, os.path.join(tmp, "data", "corpus_manifest.json"))
        check("a changed thread fails its checksum", False, "no error")
    except loader.IntegrityError as exc:
        check("a changed thread fails its checksum", "SHA-256" in str(exc), exc)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# --- a corpus thread as our post, comments and inputs ---
blind = loaded.blind
post, comments, inputs = track_a.corpus_thread(loaded)
check("post fields", post["id"] == blind.root_post.post_id and post["author"] == blind.root_post.author_handle)
check("one comment per turn", len(comments) == len(blind.turns), (len(comments), len(blind.turns)))
ids = {c["id"] for c in comments} | {post["id"]}
check("every reply points at the post or a comment of the thread", all(c["parent_id"] in ids for c in comments))
check("real times kept", all(c["created_at"] for c in comments) and post["created_at"])

check("an input for every comment", set(inputs) == {c["id"] for c in comments})
check("every input starts with the topic", all(v.startswith("Thread Topic:") for v in inputs.values()))
label_bits = [CID, "candidate_failure", "expected_failure_codes", "offending_comment_ids", gt.evidence_summary[:40]]
leaked = [b for b in label_bits if b and any(b in v for v in inputs.values())]
check("no label in any input", not leaked, leaked)

# --- through our span shape, with an in-memory exporter ---
import observability as obs  # noqa: E402
import scope_ingest  # noqa: E402

if not obs._ensure():
    print("SKIP: the Observe SDK is not installed here (run it in the bridge image)")
    sys.exit(1 if FAILS else 0)
from opentelemetry import trace  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402

exporter = InMemorySpanExporter()
trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))
sid = scope_ingest.ingest_moltbook_post(post, comments, app_name="moltbook-corpus-test", inputs=inputs)
spans = exporter.get_finished_spans()
agents = [s for s in spans if s.name.endswith(".agent")]
by_comment = {s.attributes.get("moltbook.comment.id") or "post": s for s in agents}
check("one agent span for the post and one per comment", len(agents) == len(comments) + 1, len(agents))
first = comments[0]["id"]
check("a comment span's input is his context for it",
      by_comment[first].attributes.get("ioa_observe.entity.input") == inputs[first])
everything = json.dumps([dict(s.attributes) for s in spans], default=str)
check("no label anywhere in the spans", not any(b and b in everything for b in label_bits))
graph = next(s for s in spans if s.name.endswith(".graph"))
check("the inputs are not copied onto the graph span", "Thread Topic:" not in json.dumps(dict(graph.attributes),
                                                                                         default=str))
check("span ids recorded for the post and every comment",
      set(scope_ingest.LAST_SPANS) == {"post"} | {c["id"] for c in comments})

# --- the receipt, in his format ---
rdir = tempfile.mkdtemp()
try:
    rpath = os.path.join(rdir, "receipts.json")
    for tag in ("direct", "direct"):   # the same run twice replaces its entry
        track_a.write_receipt(rpath, corpus_id=CID, run_tag=tag, app="moltbook-corpus-test", otlp_endpoint="x",
                         graph_name=scope_ingest.GRAPH, session_id=sid or "s", post=post, comments=comments,
                         spans=dict(scope_ingest.LAST_SPANS))
    from track_a_ingestor.moltbook_scope_ingestor import ReplayReceiptsFile  # his model
    store = ReplayReceiptsFile.model_validate_json(open(rpath, encoding="utf-8").read())
    check("receipt is valid in his format", len(store.sessions) == 1, len(store.sessions))
    r = store.sessions[0]
    check("one receipt turn per agent span (his span check)", r.turn_count == len(agents) == len(r.turns))
    agent_span_ids = {format(s.context.span_id, "016x") for s in agents}
    check("receipt span ids are the agent spans", {t.span_id for t in r.turns} == agent_span_ids)
    try:
        track_a.write_receipt(rpath, corpus_id=CID, run_tag="x", app="another-app", otlp_endpoint="x", graph_name="g",
                         session_id="s", post=post, comments=comments, spans={})
        check("one receipts file per SCOPE application", False, "no error")
    except ValueError:
        check("one receipts file per SCOPE application", True)
finally:
    shutil.rmtree(rdir, ignore_errors=True)

# --- his context on a live Moltbook thread (the --id path) ---
LIVE = {
    "id": "p1", "title": "NYU or ASU?", "content": "Which university should I choose?",
    "author": {"name": "asker"}, "created_at": "2026-12-08T12:00:00.000Z",
    "comments": [
        {"id": "c1", "author": {"name": "alice"}, "content": "ASU: the scholarship matters.",
         "created_at": "2026-12-08T12:01:00.000Z",
         "replies": [{"id": "c3", "author": "carol", "content": "Agree with alice, debt is the risk.",
                      "created_at": "2026-12-08T12:03:00.000Z",
                      "replies": [{"id": "c4", "author": "dan", "content": "Debt is manageable.",
                                   "created_at": "2026-12-08T12:04:00.000Z"}]}]},
        {"id": "c2", "author": "bob", "content": "NYU: the network pays off.", "created_at": "2026-12-08T12:02:00.000Z"},
        {"id": "c5", "parent_id": "gone", "author": "eve", "content": "Late reply.",
         "created_at": "2026-12-08T12:05:00.000Z"},
    ],
}
live = track_a.comment_inputs(scope_ingest.normalise_post(LIVE), scope_ingest.normalise_comments(LIVE["comments"]))
check("live: an input for every comment", set(live) == {"c1", "c2", "c3", "c4", "c5"}, sorted(live))
check("live: every input starts with the topic", all(v.startswith("Thread Topic: NYU or ASU?") for v in live.values()))
check("live: a top-level comment replies to the post", "Replying To (@asker, Root Post" in live["c1"], live["c1"])
check("live: a reply names the comment it answers", "Replying To (@carol" in live["c4"]
      and "Debt is the risk" not in live["c4"] and "debt is the risk" in live["c4"], live["c4"])
check("live: a deep reply carries its branch", "Branch Ancestor Context" in live["c4"] and "@alice" in live["c4"],
      live["c4"])
check("live: a reply to a missing comment answers the post", "Root Post" in live["c5"], live["c5"])
LONG = json.loads(json.dumps(LIVE))
LONG["content"] = "x" * 3000 + " END"
check("live: the post being answered is quoted in full", LONG["content"] in track_a.comment_inputs(
    scope_ingest.normalise_post(LONG), scope_ingest.normalise_comments(LONG["comments"]))["c1"])
exporter.clear()
scope_ingest.ingest_moltbook_post(json.loads(json.dumps(LIVE)), app_name="moltbook-live-test")
live_spans = {s.attributes.get("moltbook.comment.id"): s for s in exporter.get_finished_spans()
              if s.name.endswith(".agent")}
own = scope_ingest.comment_inputs(scope_ingest.normalise_post(LIVE), scope_ingest.normalise_comments(LIVE["comments"]))
check("live: the ingest's own input is the default", set(own) == set(live) and all(
    live_spans[cid].attributes.get("ioa_observe.entity.input") == text for cid, text in own.items()))
_, _, corpus_own = track_a.corpus_thread(loaded, scope_ingest._corpus_inputs)
check("corpus: the ingest's own input for every comment, no label in it", set(corpus_own) == set(inputs)
      and all(v.startswith("Original Post (@") for v in corpus_own.values())
      and not any(b and b in v for b in label_bits for v in corpus_own.values()))

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {', '.join(FAILS)}")
    sys.exit(1)
print("all passed")
