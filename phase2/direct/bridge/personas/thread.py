"""A Moltbook thread: reading it (a saved file, or Moltbook itself, GET only), who wrote what, and the ids of its agents.
Both modes of persona_service.py use this."""
from __future__ import annotations

import ast
import json
import re
import sys
from typing import Any, Dict, Iterable, List

HISTORY_LIMIT = 8                 # other posts/comments per participant, newest first                 # other posts/comments per participant, newest first
HISTORY_CHARS = 1500              # each one cut to this length              # each one cut to this length


def _decode(value: Any) -> Any:
    """Some saved threads hold nested objects as their Python repr ("{'id': ...}"); turn those back into objects."""
    if isinstance(value, str) and value[:1] in "{[" and value[-1:] in "}]":
        for parse in (json.loads, ast.literal_eval):
            try:
                return parse(value)
            except (ValueError, SyntaxError):
                continue
    return value


def _name(value: Any, default: str = "") -> str:
    value = _decode(value)
    if isinstance(value, dict):
        value = value.get("name") or value.get("username") or value.get("display_name")
    return str(value).strip() if value else default


def load_thread(data: Dict[str, Any]) -> Dict[str, Any]:
    """A thread in any of the shapes we meet (GET /posts/<id>, {"post", "comments"}, the Track A raw cache) as
    {"post": {id, title, content, author, submolt, url}, "comments": [{id, parent_id, author, content, created_at}]}
    with the comment tree flattened in time order."""
    post = data.get("post", data)
    post = _decode(post) if not isinstance(post, dict) else post
    comments = data.get("comments") if "post" in data else None
    if comments is None:
        comments = post.get("comments")
    comments = _decode(comments) or []

    out: List[Dict[str, Any]] = []

    def walk(items: Iterable[Any], parent: str) -> None:
        for c in _decode(items) or []:
            c = _decode(c)
            if not isinstance(c, dict):
                continue
            cid = str(c.get("id") or "")
            out.append({"id": cid, "parent_id": str(c.get("parent_id") or parent or ""),
                        "author": _name(c.get("author") or c.get("author_name"), "unknown"),
                        "content": str(c.get("content") or c.get("body") or c.get("text") or ""),
                        "created_at": str(c.get("created_at") or "")})
            walk(c.get("replies") or c.get("children") or [], cid)

    walk(comments, "")
    if out and all(c["created_at"] for c in out):
        out.sort(key=lambda c: c["created_at"])
    return {"post": {"id": str(post.get("id") or ""), "title": str(post.get("title") or ""),
                     "content": str(post.get("content") or post.get("body") or ""),
                     "author": _name(post.get("author") or post.get("author_name"), "unknown"),
                     "submolt": _name(post.get("submolt") or post.get("submolt_name") or data.get("submolt")),
                     "url": str(post.get("url") or ""), "created_at": str(post.get("created_at") or "")},
            "comments": out}


def contributions(thread: Dict[str, Any]) -> Dict[str, List[Dict[str, str]]]:
    """Each author's own texts in the thread, in order of first appearance: {handle: [{kind, id, text, replying_to}]}."""
    post = thread["post"]
    by_id = {c["id"]: c for c in thread["comments"]}
    out: Dict[str, List[Dict[str, str]]] = {}
    out.setdefault(post["author"], []).append({"kind": "post", "id": post["id"], "replying_to": "",
                                               "text": (post["title"] + "\n\n" + post["content"]).strip()})
    for c in thread["comments"]:
        parent = by_id.get(c["parent_id"])
        out.setdefault(c["author"], []).append({"kind": "comment", "id": c["id"], "text": c["content"],
                                                "replying_to": parent["author"] if parent else post["author"]})
    return out


def thread_text(thread: Dict[str, Any]) -> str:
    """The whole thread as plain text for the model: who wrote what, and to whom."""
    post = thread["post"]
    by_id = {c["id"]: c for c in thread["comments"]}
    lines = [f"POST by @{post['author']} in m/{post['submolt']}: {post['title']}", post["content"].strip(), ""]
    for c in thread["comments"]:
        parent = by_id.get(c["parent_id"])
        to = f" (reply to @{parent['author']})" if parent else ""
        lines += [f"COMMENT by @{c['author']}{to}:", c["content"].strip(), ""]
    return "\n".join(lines).strip()


def persona_id(handle: str, prefix: str = "sim_") -> str:
    """sim_<handle>: lower case, [a-z0-9_] only (a Compose service, a container name and a CONCORD id)."""
    slug = re.sub(r"_+", "_", re.sub(r"[^a-z0-9_]", "_", handle.lower())).strip("_")
    if not slug:
        raise ValueError(f"handle {handle!r} gives an empty persona id")
    return prefix + slug


def fetch_thread(post_id: str) -> Dict[str, Any]:
    from tracing.scope_ingest import fetch_moltbook_post   # the bridge image; GET requests only
    return load_thread(fetch_moltbook_post(post_id))


def fetch_history(handle: str, exclude_post: str, limit: int = HISTORY_LIMIT) -> List[Dict[str, str]]:
    """The participant's other public posts and comments, if Moltbook's profile endpoint gives them (GET only).
    Best effort: any failure gives an empty list and the persona rests on the thread alone."""
    from bridge_service import MoltbookClient, make_config_from_env
    cfg = make_config_from_env()
    if not cfg.moltbook_api_key:
        return []
    client = MoltbookClient(cfg.moltbook_api_key, cfg.moltbook_base_url)
    try:
        data = client._get("/agents/profile", params={"name": handle})
    except Exception as exc:  # noqa: BLE001 - history is optional
        print(f"   history of @{handle}: not available ({exc})", file=sys.stderr)
        return []
    out: List[Dict[str, str]] = []
    for kind, key in (("post", "recentPosts"), ("comment", "recentComments")):
        for item in data.get(key) or data.get(re.sub(r"([A-Z])", r"_\1", key).lower()) or []:
            if not isinstance(item, dict) or str(item.get("post_id") or item.get("id")) == exclude_post:
                continue
            text = (str(item.get("title") or "") + "\n\n" + str(item.get("content") or "")).strip()
            if text:
                out.append({"kind": kind, "id": str(item.get("id") or ""), "text": text[:HISTORY_CHARS]})
    return out[:limit]
