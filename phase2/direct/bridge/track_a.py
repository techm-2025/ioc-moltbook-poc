"""
Amlan's Track A code (phase2/scope_integration/poc) in this stack's SCOPE ingest.

Three things are taken from it, imported and never copied:

* **Comment context.** His context for a comment (`context_builder._format_turn_input`): the thread's topic, the
  comment it answers, the earlier comments of its branch and the latest turns. The ingest now builds its own input
  (`scope_ingest.comment_inputs`: the whole trail and the latest replies on the same level); his stays here to compare.
* **The labelled corpus.** His 20 frozen threads (15 failures, 5 healthy), loaded by his own loader: checksum,
  schema and secret checks, labels split off so they never reach SCOPE.
* **His receipt format** (`replay_receipts.json`), so his scorer (`verify_replay.py`) scores our sessions unchanged.

His code is found at `TRACK_A_ROOT` (scripts/ingest_post.sh mounts phase2/scope_integration/poc at /scope_integration).
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

TRACK_A_ROOT = os.getenv("TRACK_A_ROOT", "/scope_integration")
TRACK_A_SRC = os.path.join(TRACK_A_ROOT, "stage3_track_a", "src")
DEFAULT_MANIFEST = os.path.join(TRACK_A_ROOT, "stage2_track_a", "data", "corpus_manifest.json")

Post = Dict[str, Any]       # scope_ingest.normalise_post
Comment = Dict[str, Any]    # one item of scope_ingest.normalise_comments
SpanIds = Tuple[str, str]   # (span id, trace id)


def _modules():
    """His loader and context builder modules, imported on first use."""
    if TRACK_A_SRC not in sys.path:
        sys.path.insert(0, TRACK_A_SRC)
    try:
        from track_a_ingestor import context_builder, loader
    except ImportError as exc:
        raise RuntimeError(f"Amlan's Track A code is not at {TRACK_A_SRC} (set TRACK_A_ROOT): {exc}") from exc
    return loader, context_builder


# --- comment context ---

def _turn_input(builder, turn, by_id, turns, root) -> str:
    """His context for one comment, with the post or comment it answers in full: he cuts that at 1,600 characters,
    and SCOPE then reads a reply to the missing part as unsupported. The other quoted turns keep his short excerpts."""
    return builder._format_turn_input(turn, by_id, turns, root, max_parent_chars=sys.maxsize)


def comment_inputs(post: Post, comments: List[Comment]) -> Dict[str, str]:
    """His context for every comment of a thread, by comment id. A comment whose parent is not in the thread (a
    top-level comment, or one past the fetched page) answers the post."""
    loader, builder = _modules()
    root = loader.RootPost(post_id=post["id"] or "post", author_handle=post["author"],
                           created_at_utc=post.get("created_at") or "", title=post.get("title") or "",
                           content=post.get("content") or "")
    ids = {c["id"] for c in comments}
    parent = {c["id"]: c["parent_id"] if c["parent_id"] in ids and c["parent_id"] != c["id"] else None
              for c in comments}
    author = {c["id"]: c["author"] for c in comments}

    def depth(cid: str) -> int:
        level, seen = 1, {cid}
        while parent.get(cid) and parent[cid] not in seen:
            cid = parent[cid]
            seen.add(cid)
            level += 1
        return level

    turns = [loader.Turn(turn_index=i, comment_id=c["id"], parent_id=parent[c["id"]],
                         reply_to_author=author.get(parent[c["id"]] or "", post["author"]), depth=depth(c["id"]),
                         author_handle=c["author"], created_at_utc=c.get("created_at") or "",
                         content=c.get("content") or "")
             for i, c in enumerate(comments, start=1)]
    by_id = {t.comment_id: t for t in turns}
    return {t.comment_id: _turn_input(builder, t, by_id, turns, root) for t in turns}


# --- the labelled corpus ---

def load_thread(corpus_id: str, manifest: str = DEFAULT_MANIFEST):
    """One curated thread by corpus id (e.g. ta_fail_005), as his `LoadedThread` (`.blind`, `.ground_truth`).
    Raises his `IntegrityError` on a checksum mismatch, a schema error or an unknown id."""
    loader, _ = _modules()
    _, loaded = loader.load_corpus(Path(manifest), corpus_ids=[corpus_id])
    if not loaded:
        raise LookupError(f"{corpus_id} is not in {manifest}")
    return loaded[0]


def corpus_thread(loaded, inputs_for: Optional[Callable] = None) -> Tuple[Post, List[Comment], Dict[str, str]]:
    """A loaded corpus thread as the post, comments and comment inputs `scope_ingest.ingest_moltbook_post` takes.
    `inputs_for(post, comments)` builds the inputs; without it they are his context.
    Only the blind thread is used, and every input passes his leak guard (no label token can reach SCOPE)."""
    _, builder = _modules()
    blind = loaded.blind
    root = blind.root_post
    post = {"id": root.post_id, "title": root.title, "content": root.content, "author": root.author_handle,
            "submolt": blind.provenance.submolt, "created_at": root.created_at_utc,
            "url": blind.provenance.post_url or ""}
    turns = sorted(blind.turns, key=lambda t: t.turn_index)
    comments = [{"id": t.comment_id, "parent_id": t.parent_id or root.post_id, "author": t.author_handle,
                 "content": t.content, "created_at": t.created_at_utc} for t in turns]
    by_id = {t.comment_id: t for t in turns}
    built = inputs_for(post, comments) if inputs_for else {}
    inputs = {}
    for t in turns:
        text = built[t.comment_id] if inputs_for else _turn_input(builder, t, by_id, turns, root)
        builder.assert_blind_text(text, f"turn[{t.turn_index}].input")
        inputs[t.comment_id] = text
    return post, comments, inputs


# --- receipts for his scorer ---

def write_receipt(path: str, *, corpus_id: str, run_tag: str, app: str, otlp_endpoint: str, graph_name: str,
                  session_id: str, post: Post, comments: List[Comment], spans: Dict[str, SpanIds]) -> None:
    """Add or replace this run's entry in a receipts file of his format (`ReplayReceiptsFile`).

    Our trace gives the post its own agent span, so it is turn 0 here and his span check (one agent span per
    receipt turn) holds. The session id is stored as SCOPE keys it, without the SDK's `<app>_` prefix."""
    if session_id.startswith(app + "_"):
        session_id = session_id[len(app) + 1:]

    def turn(index: int, comment_id: str, parent_id: Optional[str], who: str, key: str) -> Dict[str, Any]:
        return {"turn_index": index, "comment_id": comment_id, "parent_id": parent_id, "author_handle": who,
                "safe_agent_name": who, "span_id": (spans.get(key) or ("", ""))[0]}

    turns = [turn(0, post["id"], None, post["author"], "post")]
    turns += [turn(i, c["id"], c["parent_id"], c["author"], c["id"]) for i, c in enumerate(comments, start=1)]
    now = datetime.now(timezone.utc).isoformat()
    receipt = {
        "run_tag": run_tag, "corpus_id": corpus_id, "submolt": post.get("submolt", ""), "post_id": post["id"],
        "graph_name": graph_name, "scope_session_id": session_id,
        "trace_id": next((ids[1] for ids in spans.values() if ids), ""),
        "turn_count": len(turns), "replayed_at_utc": now, "turns": turns,
    }

    file = Path(path)
    store: Dict[str, Any] = {"sessions": []}
    if file.exists():
        store = json.loads(file.read_text(encoding="utf-8"))
        if store.get("application_id") not in (None, app):
            raise ValueError(f"{path} holds application {store.get('application_id')!r}, not {app!r}: "
                             "use one receipts file per SCOPE application")
    store.update(updated_at_utc=now, otlp_endpoint=otlp_endpoint, application_id=app)
    store["sessions"] = [s for s in store.get("sessions", [])
                         if (s.get("run_tag"), s.get("corpus_id")) != (run_tag, corpus_id)] + [receipt]
    file.parent.mkdir(parents=True, exist_ok=True)
    tmp = file.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(store, indent=2) + "\n", encoding="utf-8")
    tmp.replace(file)
