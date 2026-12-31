"""
Inject one Moltbook post (and its comment thread) into SCOPE as a session.

FINAL FORMAT, 2026-12-23 (docs/SCOPE.md, "Final format"). A change here makes new sessions incomparable with earlier ones.

SCOPE only reads OpenTelemetry spans made by the AGNTCY Observe SDK, so this module builds a span tree via
`observability.py`: one SCOPE session per post, with one `<author>.agent` span for the post and one per comment, all
under one graph span. Each reply's handoff source is the comment it answers (SCOPE's reply link). A comment's input
is its trail (the post and every comment down to the one it answers) and the latest earlier replies to that same
comment (`_context`), and its output its own text, both plain. Inside each turn's agent span, one `moltbook-replay.chat` span carries
the turn as an LLM call (see `observability.emit_chat`), in OpenTelemetry's GenAI message format: its input is the
same comments as messages (`_messages`), uncut, its output the comment. SCOPE's symbolic
extractor reads claims only from LLM calls, so without it a thread yields tasks but no claims, and every claim-based failure rule (CE-1, CC-3, DC-3, ...)
stays silent. SCOPE_INGEST_LLM_SPANS=0 leaves it out. Spans keep the gaps between the real `created_at` times, moved forward so the post lands at ingest time
(SCOPE_INGEST_ORIGINAL_TIMES=1 keeps the real dates). Moltbook ids go on the spans as
`moltbook.*` attributes, and the post id also as `gen_ai.conversation.id`.

Nothing is ever posted to Moltbook. Needs Amlan's Track A code (phase2/scope_integration/poc; scripts/ingest_post.sh
mounts it) and, for SCOPE, OTLP_HTTP_ENDPOINT.

Usage
-----
    python scope_ingest.py thread.json [comments.json]  # a thread file (read_thread; scripts/ingest_thread.py)
    python scope_ingest.py --id <post_id>               # read from Moltbook (GET only, MOLTBOOK_API_KEY)
    python scope_ingest.py --corpus ta_fail_005         # one of Amlan's frozen, labelled threads
        [--run-tag T] [--receipts PATH]                 # its receipt, for his scorer (scripts/score_corpus.sh)

`--dry-run` reads the post and shows what would be sent, and sends nothing.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from tracing import observability as obs
from tracing import track_a

GRAPH = "moltbook_post_ingest"
LAST_SPANS: Dict[str, tuple] = {}   # the last run's (span id, trace id) per turn: "post" and each comment id


def _name(value: Any, default: str) -> str:
    """Moltbook gives authors and submolts either as a string or as {"name": ...}."""
    if isinstance(value, dict):
        value = value.get("name") or value.get("username") or value.get("display_name")
    return str(value).strip() if value else default


def normalise_post(post: Dict[str, Any]) -> Dict[str, Any]:
    """The fields SCOPE gets from a Moltbook post, whichever API shape it came in."""
    post = post.get("post", post)  # GET /posts/<id> wraps it in {"post": {...}}
    return {
        "id": str(post.get("id") or ""),
        "title": str(post.get("title") or ""),
        "content": str(post.get("content") or post.get("body") or post.get("text") or ""),
        "author": _name(post.get("author") or post.get("author_name"), "moltbook_author"),
        "submolt": _name(post.get("submolt") or post.get("submolt_name"), ""),
        "created_at": str(post.get("created_at") or ""),
        "upvotes": post.get("upvotes"),
        "downvotes": post.get("downvotes"),
        "url": str(post.get("url") or ""),
    }


def normalise_comments(comments: Optional[Sequence[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Flatten a comment tree (nested "replies"/"children") into a list sorted by time, keeping parent ids."""
    out: List[Dict[str, Any]] = []

    def walk(items: Sequence[Dict[str, Any]], parent: str) -> None:
        for c in items or []:
            if not isinstance(c, dict):
                continue
            cid = str(c.get("id") or "")
            out.append({
                "id": cid,
                "parent_id": str(c.get("parent_id") or parent or ""),
                "author": _name(c.get("author") or c.get("author_name"), "moltbook_commenter"),
                "content": str(c.get("content") or c.get("body") or c.get("text") or ""),
                "created_at": str(c.get("created_at") or ""),
            })
            walk(c.get("replies") or c.get("children") or [], cid)

    walk(comments or [], "")
    if out and all(c["created_at"] for c in out):
        out.sort(key=lambda c: c["created_at"])
    return out


TURN_SPAN_NS = 1_000_000  # a post or comment is a point in time: its span lasts 1 ms


def _iso_to_ns(created_at: str) -> int:
    """`2026-12-08T12:01:55.153Z` as epoch nanoseconds, or 0 when it is missing or unreadable."""
    try:
        dt = datetime.fromisoformat(str(created_at).strip().replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1_000_000) * 1000


def _active_span():
    """The active span when it is a live SDK span, else None."""
    try:
        from opentelemetry import trace

        span = trace.get_current_span()
        return span if span.is_recording() else None
    except Exception:
        return None


def _span_ids(span) -> tuple:
    ctx = span.get_span_context()
    return format(ctx.span_id, "016x"), format(ctx.trace_id, "032x")


def _pin_time(span, start_ns: int, end_ns: int) -> None:
    """Move `span` to [start_ns, end_ns]: the OTel start and end times and SCOPE's `ioa_start_time`, which the SDK
    stamps with the clock and SCOPE reads as the call's start. The SDK's decorators take no start time, so the
    span's start is set directly and its end pinned. Best effort: the span keeps its own times otherwise."""
    if not start_ns or not hasattr(span, "_start_time"):
        return
    try:
        span._start_time = start_ns  # read when the span is exported
        span.set_attribute("ioa_start_time", start_ns / 1e9)
        end = span.end
        span.end = lambda end_time=None: end(end_time=max(end_ns, start_ns + TURN_SPAN_NS))  # the decorator ends it
    except Exception:
        pass


SAME_LEVEL = 3   # how many earlier replies to the same comment go into a comment's input, the latest ones


def _parents(post: Dict[str, Any], thread: List[Dict[str, Any]]) -> List[int]:
    """The index in `thread` of the comment each comment answers; -1 is the post, also when its parent is not in the
    thread we have or comes later."""
    index: Dict[str, int] = {}
    out = []
    for i, c in enumerate(thread):
        out.append(index.get(c["parent_id"], -1))
        if c["id"]:
            index[c["id"]] = i
    return out


def _context(parents: List[int], index: int) -> Tuple[List[int], List[int]]:
    """The comments in the input of `thread[index]`: its trail, from the top-level comment down to the one it answers
    (empty when it answers the post), and the latest `SAME_LEVEL` earlier replies to that same comment."""
    trail = []
    at = parents[index]
    while at >= 0:
        trail.append(at)
        at = parents[at]
    return trail[::-1], [i for i in range(index) if parents[i] == parents[index]][-SAME_LEVEL:]


def _post_text(post: Dict[str, Any]) -> str:
    return "\n\n".join(part for part in (post["title"], post["content"]) if part)


def _messages(post: Dict[str, Any], thread: List[Dict[str, Any]], index: int) -> List[Dict[str, Any]]:
    """The input of `thread[index]` as messages: the post (title and text), its trail, then the earlier replies on its
    level (`_context`). The author's own comments have the role `assistant`, everyone else's `user`. The post's own
    turn is index -1: its input is the post."""
    messages = [obs.chat_message("user", _post_text(post), post["author"])]
    if index < 0:
        return messages
    who = thread[index]["author"]
    trail, level = _context(_parents(post, thread), index)
    return messages + [obs.chat_message("assistant" if thread[i]["author"] == who else "user",
                                        thread[i]["content"], thread[i]["author"]) for i in trail + level]


def comment_inputs(post: Dict[str, Any], thread: List[Dict[str, Any]]) -> Dict[str, str]:
    """The same input as labelled plain text, by comment id. Turn n is `thread[n - 1]`; the post is turn 0."""
    parents = _parents(post, thread)
    out = {}
    for index, comment in enumerate(thread):
        trail, level = _context(parents, index)
        sections = [f"Original Post (@{post['author']}):\n{_post_text(post)}"]
        if trail[:-1]:
            sections.append("Thread Trail:\n" + "\n".join(
                f"- [Level {n}, Turn {i + 1}, @{thread[i]['author']}]: {thread[i]['content']}"
                for n, i in enumerate(trail[:-1], start=1)))
        if trail:
            i = trail[-1]
            sections.append(f"Replying To (Level {len(trail)}, Turn {i + 1}, @{thread[i]['author']}):\n"
                            f"{thread[i]['content']}")
        else:
            sections.append(f"Replying To: the original post (@{post['author']})")
        if level:
            sections.append(f"Earlier Replies on the Same Level (Level {len(trail) + 1}):\n" + "\n".join(
                f"- [Turn {i + 1}, @{thread[i]['author']}]: {thread[i]['content']}" for i in level))
        out[comment["id"]] = "\n\n".join(sections)
    return out


def _turn(text: str, prior: str, attrs: Dict[str, Any], start_ns: int,
          replies_to: Optional[tuple], ids: Dict[str, tuple], key: str, messages: List[Dict[str, Any]]):
    """An agent body for one post or comment: it records the real text, not a model call.

    Input is `prior` (the post's title and text, or a comment's context) and output its own text, both plain;
    `messages` is the input of its model call. `replies_to` is the (span id, trace id) of the parent turn: it replaces the SDK's handoff source, which is the agent span
    that ran just before (the previous comment in time), with the comment this one actually answers. Its own ids
    go into `ids[key]` for its replies."""

    def body(**_inputs: Any) -> str:
        span = _active_span()
        if span is not None:
            ids[key] = _span_ids(span)
            for name, value in attrs.items():
                if value is not None and value != "":
                    span.set_attribute(name, value)
            if obs._content_on():
                span.set_attribute("ioa_observe.entity.input", prior)
            if replies_to:
                span.set_attribute(obs.HANDOFF_SPANS, (replies_to[0],))
                span.set_attribute(obs.HANDOFF_TRACES, (replies_to[1],))
            _pin_time(span, start_ns, start_ns + TURN_SPAN_NS)
            obs.emit_chat(span, messages, text, start_ns, TURN_SPAN_NS)
        obs._plain_output(text)
        return text

    return body


def ingest_moltbook_post(
    post: Dict[str, Any],
    comments: Optional[Sequence[Dict[str, Any]]] = None,
    app_name: Optional[str] = None,
    inputs: Optional[Dict[str, str]] = None,
) -> Optional[str]:
    """Send one Moltbook post (and its comments) to SCOPE as one session.

    `inputs` are the comments' inputs by comment id; by default `comment_inputs`.
    Returns the SCOPE session id, or None when tracing is off (then nothing is sent).
    """
    raw_comments = comments if comments is not None else (post.get("post", post).get("comments") or [])
    p = normalise_post(post)
    thread = normalise_comments(raw_comments)
    if not p["id"] and not p["content"]:
        raise ValueError("post has neither an id nor any content")
    if inputs is None:
        inputs = comment_inputs(p, thread)

    if not obs.init_observability(app_name):
        print("SCOPE tracing is off (set OTLP_HTTP_ENDPOINT); nothing sent.")
        return None

    with obs.observe_session() as session_id:
        _run_graph(post_id=p["id"], title=p["title"], comments=len(thread), post=p, thread=thread,
                   inputs=inputs)
    return session_id


@obs.traced("graph", GRAPH, redact=("post", "thread", "inputs"))
def _run_graph(post_id: str, title: str, comments: int, post: Dict[str, Any],
               thread: List[Dict[str, Any]], inputs: Dict[str, str]) -> Dict[str, Any]:
    """One `<author>.agent` span per post and comment, all directly under this graph span. Who answers whom is
    carried by each span's handoff source, the only reply link SCOPE reads; nesting the spans instead would hide
    the replies from SCOPE's conversation chain.

    Spans sit at the real `created_at` only when the post and every comment have one: a half-moved timeline
    would mislead. `session.end` keeps the ingest time either way, since SCOPE only picks up new ones."""
    times = [_iso_to_ns(post["created_at"])] + [_iso_to_ns(c["created_at"]) for c in thread]
    real_times = all(times)
    shift_ns = 0
    if real_times and os.environ.get("SCOPE_INGEST_ORIGINAL_TIMES", "").lower() not in ("1", "true", "yes"):
        # Replayed as of now: delta = ingest time - the post's time, added to every turn, so the post lands at ingest
        # time and the gaps between turns are unchanged (a thread that took two days ends two days from now).
        # SCOPE stamps session.start at ingest time, so turns left at their old dates would make every turn look
        # days long. The original time stays in `moltbook.created_at`, the delta in `moltbook.time_shift_s`.
        shift_ns = time.time_ns() - min(times)
        times = [t + shift_ns for t in times]
    graph = _active_span()
    if graph is not None and real_times:
        _pin_time(graph, min(times), max(times) + TURN_SPAN_NS)

    common = {obs.POST_KEY: post["id"], "gen_ai.conversation.id": post["id"], "moltbook.submolt": post["submolt"]}
    if shift_ns:
        common["moltbook.time_shift_s"] = round(shift_ns / 1e9, 3)
    ids: Dict[str, tuple] = {}
    obs.call_agent(
        post["author"],
        _turn(post["content"], obs.goal_text(post),
              {**common, "moltbook.kind": "post", "moltbook.created_at": post["created_at"]},
              times[0] if real_times else 0, None, ids, "post", _messages(post, thread, -1)),
        title=post["title"],
    )

    for index, (c, start_ns) in enumerate(zip(thread, times[1:])):
        parent = c["parent_id"] if c["parent_id"] and c["parent_id"] != post["id"] else "post"
        missing = parent not in ids  # its parent is not in the thread we have (or came later): answer the post
        if missing:
            parent = "post"
        obs.call_agent(
            c["author"],
            _turn(c["content"], inputs[c["id"]],
                  {**common, "moltbook.kind": "comment", "moltbook.comment.id": c["id"],
                   "moltbook.comment.parent_id": c["parent_id"] or post["id"],
                   "moltbook.comment.parent_missing": True if missing else None,
                   "moltbook.created_at": c["created_at"]},
                  start_ns if real_times else 0, ids.get(parent), ids, c["id"], _messages(post, thread, index)),
            post_id=post["id"],
            comment_id=c["id"],
        )
    LAST_SPANS.clear()
    LAST_SPANS.update(ids)
    return {"post_id": post["id"], "comments": len(thread), "real_times": real_times, "time_shift_s": shift_ns / 1e9}


def read_all_comments(client: Any, post_id: str) -> List[Dict[str, Any]]:
    """Every comment on a post, as a flat list with parent ids and no repeats (GET requests only).

    Moltbook pages the top-level comments (100 at most, then `next_cursor` while `has_more`); each brings its whole
    reply tree. A page that can't be read raises, so a thread is never cut short without anyone noticing.
    """
    out: List[Dict[str, Any]] = []
    seen = set()

    def walk(items: Sequence[Dict[str, Any]], parent: str) -> None:
        for c in items or []:
            if not isinstance(c, dict):
                continue
            cid = str(c.get("id") or "")
            replies = c.get("replies") or c.get("children") or []
            if not cid or cid not in seen:
                seen.add(cid)
                flat = {k: v for k, v in c.items() if k not in ("replies", "children")}
                out.append({**flat, "parent_id": str(c.get("parent_id") or parent or "")})
            walk(replies, cid)

    cursor, cursors, page = None, set(), 0
    while True:
        page += 1
        params = {"limit": 100, **({"cursor": cursor} if cursor else {})}
        try:
            data = client._get(f"/posts/{post_id}/comments", params=params)
        except Exception as e:
            raise RuntimeError(f"could not read page {page} of the comments on post {post_id}, "
                               f"so the thread is incomplete: {e}") from e
        if not isinstance(data.get("comments"), list):
            raise RuntimeError(f"page {page} of the comments on post {post_id} has no comment list")
        before = len(out)
        walk(data["comments"], "")
        if not data.get("has_more"):
            return out
        cursors.add(cursor)
        cursor = data.get("next_cursor")
        if not cursor:
            raise RuntimeError(f"Moltbook says post {post_id} has more comments after page {page} but gives no cursor")
        if cursor in cursors or len(out) == before:
            print(f"WARNING: comment paging on post {post_id} stopped at page {page}: it only repeats", file=sys.stderr)
            return out


def drop_deleted(comments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Leave out deleted comments (`is_deleted`) nobody answered. One with a real reply below it stays, so that the
    reply links hold; one whose only replies are left out goes too."""
    while True:
        answered = {c["parent_id"] for c in comments}
        kept = [c for c in comments if not (c.get("is_deleted") and c.get("id") and str(c["id"]) not in answered)]
        if len(kept) == len(comments):
            return kept
        comments = kept


def fetch_moltbook_post(post_id: str, submolt: Optional[str] = None, whole_thread: bool = False) -> Dict[str, Any]:
    """Read one post and its comments from Moltbook (GET requests only; nothing is posted).

    Tries GET /posts/<id> first; falls back to scanning the submolt feed if that's refused. `whole_thread` (the ingest
    path) reads every page of comments and leaves out unanswered deleted ones; otherwise only the first page is read.
    """
    from bridge_service import MoltbookClient, make_config_from_env  # the bridge image has its dependencies

    cfg = make_config_from_env()
    if not cfg.moltbook_api_key:
        raise RuntimeError("MOLTBOOK_API_KEY is not set")
    client = MoltbookClient(cfg.moltbook_api_key, cfg.moltbook_base_url)
    try:
        data = client._get(f"/posts/{post_id}")
        post = data.get("post", data)
    except RuntimeError:
        post = {}
    if not post.get("id"):
        feed = client._get(f"/submolts/{submolt or cfg.submolt_name}/feed", params={"sort": "new", "limit": 100})
        post = next((p for p in feed.get("posts", []) if str(p.get("id")) == str(post_id)), {})
    if not post.get("id"):
        raise LookupError(f"Moltbook post {post_id} not found")
    if whole_thread:
        comments = read_all_comments(client, post_id)
        post["comments"] = drop_deleted(comments)
        kept = sum(bool(c.get("is_deleted")) for c in post["comments"])
        print(f"Comments on post {post_id}: read {len(comments)}, left out {len(comments) - len(post['comments'])} "
              f"deleted without replies, kept {kept} deleted with replies", file=sys.stderr)
        shown = post.get("comment_count")
        if shown is not None and shown != len(comments):
            print(f"WARNING: Moltbook shows {shown} comments on post {post_id}, but {len(comments)} could be read",
                  file=sys.stderr)
    elif not post.get("comments"):
        post["comments"] = client._get(f"/posts/{post_id}/comments", params={"limit": 100}).get("comments", [])
    return post


def ingest_moltbook_post_by_id(post_id: str, app_name: Optional[str] = None,
                               submolt: Optional[str] = None) -> Optional[str]:
    """Fetch a Moltbook post by id (with its comments) and send it to SCOPE. Returns the SCOPE session id."""
    return ingest_moltbook_post(fetch_moltbook_post(post_id, submolt, whole_thread=True), app_name=app_name)


def _corpus_inputs(post: Dict[str, Any], comments: List[Dict[str, Any]]) -> Dict[str, str]:
    return comment_inputs(normalise_post(post), normalise_comments(comments))


def ingest_corpus_thread(corpus_id: str, *, run_tag: str, receipts: str,
                         manifest: str = track_a.DEFAULT_MANIFEST) -> Optional[str]:
    """Send one of Amlan's labelled threads to SCOPE (its labels never leave his loader) and record a receipt in
    his format for his scorer. Returns the SCOPE session id."""
    post, comments, inputs = track_a.corpus_thread(track_a.load_thread(corpus_id, manifest), _corpus_inputs)
    app = os.getenv("OBSERVE_APP_NAME", "moltbook-corpus")
    track_a.load_receipts(receipts, app)   # refuse another application's file before anything is sent
    sid = ingest_moltbook_post(post, comments, app_name=app, inputs=inputs)
    if sid:
        track_a.write_receipt(receipts, corpus_id=corpus_id, run_tag=run_tag, app=app,
                              otlp_endpoint=os.getenv("OTLP_HTTP_ENDPOINT", ""), graph_name=GRAPH,
                              session_id=sid, post=post, comments=comments, spans=dict(LAST_SPANS))
        print(f"Receipt: {receipts} (run tag {run_tag})")
    return sid


def _load(path: str) -> Any:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def read_thread(data: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """The post and comments of a thread file: {"post", "comments"}, a post with its comments inside, or one of Amlan's
    ta_fail_ files ("root_post", "turns"; only the text is taken, never its labels). Refuses a file with missing text or
    authors: SCOPE's analysis of it would be paid and wrong."""
    if "root_post" in data:
        def item(d, key):
            return {"id": d[key], "author": d["author_handle"], "content": d["content"], "created_at": d["created_at_utc"]}
        root = data["root_post"]
        raw = {**item(root, "post_id"), "title": root["title"], "submolt": (data.get("provenance") or {}).get("submolt")}
        comments = [{**item(t, "comment_id"), "parent_id": t["parent_id"] or root["post_id"]} for t in data["turns"]]
    else:
        raw = data.get("post", data)
        comments = data.get("comments") or raw.get("comments") or []
    post, thread = normalise_post(raw), normalise_comments(comments)
    if not (post["id"] and _post_text(post) and (raw.get("author") or raw.get("author_name"))):
        raise ValueError("not a thread: the post needs an id, an author and a text")
    bad = [c["id"] or "without id" for c in thread if not c["id"] or not c["content"] or c["author"] == "moltbook_commenter"]
    if bad or not thread:
        raise ValueError(f"comments without id, author or text: {bad}" if bad else "the thread has no comments")
    return post, thread


def _show(post: Dict[str, Any], comments: List[Dict[str, Any]], inputs: Dict[str, str], label: str) -> None:
    """What --dry-run prints: the thread and the first comment's input."""
    print(f"{label}post {post['id']} by {post['author']}: {post['title']!r} | comments: {len(comments)} "
          f"by {sorted({c['author'] for c in comments})}")
    if inputs:
        print("first comment's input:\n" + next(iter(inputs.values()))[:600])


def _parse(argv: List[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="scope_ingest.py", description="Send a Moltbook thread to SCOPE.")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("post_file", nargs="?", help="a thread, or a post object, as JSON")
    src.add_argument("--id", dest="post_id", help="a Moltbook post id (read with GET requests)")
    src.add_argument("--corpus", dest="corpus_id", help="one of Amlan's labelled threads, e.g. ta_fail_005")
    ap.add_argument("comments_file", nargs="?", help="with post_file: its comments as JSON")
    ap.add_argument("--run-tag", default="direct", help="--corpus: the receipt's run tag (default: direct)")
    ap.add_argument("--receipts", default="/corpus_runs/receipts.json", help="--corpus: the receipts file")
    ap.add_argument("--manifest", default=track_a.DEFAULT_MANIFEST, help="--corpus: his corpus manifest")
    ap.add_argument("--dry-run", action="store_true", help="read and show the thread, send nothing")
    return ap.parse_args(argv)


def _main(argv: List[str]) -> None:
    args = _parse(argv)
    if args.corpus_id:
        if args.dry_run:
            post, comments, inputs = track_a.corpus_thread(track_a.load_thread(args.corpus_id, args.manifest),
                                                           _corpus_inputs)
            _show(post, comments, inputs, f"{args.corpus_id} (checksum ok): ")
            return
        sid = ingest_corpus_thread(args.corpus_id, run_tag=args.run_tag, receipts=args.receipts,
                                   manifest=args.manifest)
    elif args.post_id:
        if args.dry_run:
            raw = fetch_moltbook_post(args.post_id, whole_thread=True)
            post, comments = normalise_post(raw), normalise_comments(raw.get("comments"))
            _show(post, comments, comment_inputs(post, comments), "")
            return
        sid = ingest_moltbook_post_by_id(args.post_id)
    else:
        data = _load(args.post_file)
        if args.comments_file:
            comments = _load(args.comments_file)
            data = {"post": data.get("post", data), "comments": comments.get("comments") if isinstance(comments, dict) else comments}
        post, comments = read_thread(data)
        if args.dry_run:
            _show(post, comments, comment_inputs(post, comments), "")
            return
        sid = ingest_moltbook_post(post, comments)
    print(f"SCOPE session: {sid}" if sid else "No session sent.")


if __name__ == "__main__":
    _main(sys.argv[1:])
