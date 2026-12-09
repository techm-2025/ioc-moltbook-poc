"""
Inject one Moltbook post (and, optionally, its comment thread) into SCOPE as a session.

SCOPE does not take JSON uploads: it reads OpenTelemetry spans made by the AGNTCY Observe SDK and skips any other
span. So "the format" is a span tree, which this module builds with the SDK through `observability.py`:

    session.start / session.end                     one SCOPE session per post
    moltbook_post_ingest.graph                      the workflow
      moltbook_bridge.agent                         reads the post (input: post id, output: the post)
        moltbook_fetch_post.tool                    the post's fields as JSON (no network call)
      <post author>.agent                           input: the title, output: the post body
      <comment author>.agent  (one per comment)     input: the text it replies to, output: the comment

Each agent span carries `ioa_observe.entity.input` / `.output`, which SCOPE turns into the agent's input and output
states. Moltbook ids and times go on the spans as `moltbook.*` attributes.

Nothing is posted to Moltbook and no Moltbook API key is used: pass the post as a dict (e.g. the JSON that
`GET /posts/<id>` returned, or an entry of a submolt feed).

Usage
-----
    OTLP_HTTP_ENDPOINT=http://localhost:4318 OBSERVE_APP_NAME=moltbook-posts python scope_ingest.py post.json

`post.json` holds the post object; comments go in its "comments" list or in a second file.

Or by id (reads the post and its comments with GET requests, using MOLTBOOK_API_KEY like the bridge):

    python scope_ingest.py --id <post_id> [--dry-run]      # --dry-run: fetch and print only, send nothing
"""
from __future__ import annotations

import json
import sys
from typing import Any, Dict, List, Optional, Sequence

import observability as obs

GRAPH = "moltbook_post_ingest"
READER = obs.INITIATOR  # "moltbook_bridge", the same agent id the negotiation sessions use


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


def _turn(text: str, **attrs: Any):
    """An agent body that just returns `text`: the span records the real text, not a model call."""

    def body(**_inputs: Any) -> str:
        obs.annotate(**{f"moltbook.{k}": v for k, v in attrs.items()})
        return text

    return body


def ingest_moltbook_post(
    post: Dict[str, Any],
    comments: Optional[Sequence[Dict[str, Any]]] = None,
    app_name: Optional[str] = None,
) -> Optional[str]:
    """Send one Moltbook post (and its comments) to SCOPE as one session.

    `post` is a Moltbook post object; its "comments" list is used when `comments` is not given.
    `app_name` is the SCOPE application (default: $OBSERVE_APP_NAME, else moltbook-mycelium-poc).
    Needs OTLP_HTTP_ENDPOINT (or OBSERVE_ENABLED=true) and ioa-observe-sdk==1.0.56.
    Returns the SCOPE session id, or None when tracing is off (then nothing is sent).
    """
    raw_comments = comments if comments is not None else (post.get("post", post).get("comments") or [])
    p = normalise_post(post)
    thread = normalise_comments(raw_comments)
    if not p["id"] and not p["content"]:
        raise ValueError("post has neither an id nor any content")

    if not obs.init_observability(app_name):
        print("SCOPE tracing is off (set OTLP_HTTP_ENDPOINT); nothing sent.")
        return None

    with obs.observe_session() as session_id:
        _run_graph(post_id=p["id"], post=p, thread=thread)
    return session_id


@obs.traced("graph", GRAPH)
def _run_graph(post_id: str, post: Dict[str, Any], thread: List[Dict[str, Any]]) -> Dict[str, Any]:
    # 1. the reader fetches the post (the tool returns the given dict; no HTTP)
    obs.call_agent(READER, _read_post, post_id=post_id, post=post)

    # 2. the author writes the post
    obs.call_agent(
        post["author"],
        _turn(post["content"], post_id=post["id"], submolt=post["submolt"], created_at=post["created_at"],
              kind="post"),
        title=post["title"],
    )

    # 3. each comment answers the text it replies to (its parent comment, else the post)
    texts = {post["id"]: post["content"]}
    for c in thread:
        texts[c["id"]] = c["content"]
        obs.call_agent(
            c["author"],
            _turn(c["content"], post_id=post["id"], comment_id=c["id"], parent_id=c["parent_id"] or post["id"],
                  created_at=c["created_at"], kind="comment"),
            replying_to=texts.get(c["parent_id"], post["content"]),
        )
    return {"post_id": post["id"], "comments": len(thread)}


def _read_post(post_id: str, post: Dict[str, Any]) -> Dict[str, Any]:
    return obs.call_tool("moltbook_fetch_post", lambda post_id: post, post_id=post_id)


def fetch_moltbook_post(post_id: str, submolt: Optional[str] = None) -> Dict[str, Any]:
    """Read one post and its comments from Moltbook (GET requests only; nothing is posted).

    Uses MOLTBOOK_API_KEY / MOLTBOOK_BASE_URL from the environment, like the bridge. Tries GET /posts/<id> first;
    if the API refuses that, looks the post up in the submolt feed (the bridge's own way, `get_topic_by_id`).
    The returned post carries its comment tree under "comments". Runs before tracing starts, so no span is made.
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
    if not post.get("comments"):
        post["comments"] = client._get(f"/posts/{post_id}/comments", params={"limit": 100}).get("comments", [])
    return post


def ingest_moltbook_post_by_id(post_id: str, app_name: Optional[str] = None,
                               submolt: Optional[str] = None) -> Optional[str]:
    """Fetch a Moltbook post by id (with its comments) and send it to SCOPE. Returns the SCOPE session id."""
    return ingest_moltbook_post(fetch_moltbook_post(post_id, submolt), app_name=app_name)


def _load(path: str) -> Any:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _main(argv: List[str]) -> None:
    usage = ("usage: python scope_ingest.py post.json [comments.json]\n"
             "       python scope_ingest.py --id <post_id> [--dry-run]")
    if not argv:
        sys.exit(usage)
    if argv[0] == "--id":
        if len(argv) < 2:
            sys.exit(usage)
        if "--dry-run" in argv:  # fetch and show what would be sent, send nothing
            post = fetch_moltbook_post(argv[1])
            thread = normalise_comments(post.get("comments"))
            p = normalise_post(post)
            print(f"post {p['id']} by {p['author']}: {p['title']!r} | comments: {len(thread)} "
                  f"by {sorted({c['author'] for c in thread})}")
            return
        sid = ingest_moltbook_post_by_id(argv[1])
    else:
        comment_list = _load(argv[1]) if len(argv) > 1 else None
        if isinstance(comment_list, dict):
            comment_list = comment_list.get("comments", [])
        sid = ingest_moltbook_post(_load(argv[0]), comment_list)
    print(f"SCOPE session: {sid}" if sid else "No session sent.")


if __name__ == "__main__":
    _main(sys.argv[1:])
