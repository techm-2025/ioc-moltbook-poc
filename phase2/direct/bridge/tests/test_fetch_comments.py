#!/usr/bin/env python3
"""Offline test: `scope_ingest.fetch_moltbook_post` reads every page of a post's comments for the ingest path.

A fake Moltbook client serves the pages. Checks paging, repeats, pages that can't be read, the count warning, deleted
comments with and without replies, and that the default (used by the persona builder) still reads one page only.

    docker run --rm -v <bridge dir>:/w -w /w --entrypoint python ioc-direct-bridge:latest tests/test_fetch_comments.py
"""
import contextlib
import io
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ["OBSERVE_ENABLED"] = "false"
from tracing import scope_ingest  # noqa: E402


def c(cid, *replies, deleted=False, **more):
    return {"id": cid, "author": {"name": "a"}, "content": "Deleted comment" if deleted else f"text {cid}",
            "is_deleted": deleted, "created_at": f"2026-12-08T12:00:{int(cid[1:]):02d}.000Z",
            "replies": list(replies), **more}


class Client:
    """Pages: {cursor or None: response or exception}. Records every request."""
    pages, count, calls = {}, 0, []

    def __init__(self, *_a, **_k):
        pass

    def _get(self, path, params=None):
        Client.calls.append((path, params))
        if not path.endswith("/comments"):
            return {"post": {"id": "p1", "title": "T", "content": "x", "comment_count": Client.count}}
        page = Client.pages[(params or {}).get("cursor")]
        if isinstance(page, Exception):
            raise page
        return page


sys.modules["bridge_service"] = types.SimpleNamespace(
    MoltbookClient=Client, make_config_from_env=lambda: types.SimpleNamespace(
        moltbook_api_key="test", moltbook_base_url="http://unused", submolt_name="s"))


def page(comments, cursor=None):
    return {"comments": comments, "has_more": bool(cursor), **({"next_cursor": cursor} if cursor else {})}


def fetch(pages, count, **kw):
    """(comment ids or the error text, what was printed, normalised comments)"""
    Client.pages, Client.count, Client.calls = pages, count, []
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        try:
            post = scope_ingest.fetch_moltbook_post("p1", **{"whole_thread": True, **kw})
        except RuntimeError as e:
            return str(e), err.getvalue(), []
    flat = scope_ingest.normalise_comments(post["comments"])
    return [x["id"] for x in flat], err.getvalue(), flat


def main() -> int:
    checks = []
    three = {None: page([c("c1", c("c4", c("c5")))], "A"), "A": page([c("c2")], "B"), "B": page([c("c3")])}
    ids, out, flat = fetch(three, 5)
    checks.append(("every page is read, in time order", ids == ["c1", "c2", "c3", "c4", "c5"]))
    checks.append(("nested replies keep their parent", {x["id"]: x["parent_id"] for x in flat}
                   == {"c1": "", "c2": "", "c3": "", "c4": "c1", "c5": "c4"}))
    checks.append(("matching count gives no warning", "WARNING" not in out))

    ids, out, _ = fetch({None: page([c("c1"), c("c2")], "A"), "A": page([c("c2", c("c4")), c("c3")])}, 4)
    checks.append(("a comment on two pages counts once, with its new reply", ids == ["c1", "c2", "c3", "c4"]))

    ids, _, _ = fetch({None: page([c("c1")], "A"), "A": RuntimeError("503")}, 2)
    checks.append(("a failing page stops the read with its number", "page 2" in ids and "503" in ids))
    ids, _, _ = fetch({None: {"error": "x"}}, 2)
    checks.append(("a page without a comment list is an error", "no comment list" in ids))
    ids, _, _ = fetch({None: {"comments": [c("c1")], "has_more": True}}, 2)
    checks.append(("more comments but no cursor is an error", "no cursor" in ids))

    ids, out, _ = fetch({None: page([c("c1")], "A"), "A": page([c("c2")], "A")}, 3)
    checks.append(("a repeated cursor ends the read, with a warning", ids == ["c1", "c2"] and "repeats" in out))
    ids, out, _ = fetch({None: page([c("c1")], "A"), "A": page([c("c1")], "B")}, 1)
    checks.append(("a page with nothing new ends the read", ids == ["c1"] and "repeats" in out and len(Client.calls) == 3))

    ids, out, _ = fetch({None: page([c("c1")])}, 9)
    checks.append(("a count mismatch warns with both numbers", "shows 9" in out and "but 1 could be read" in out))

    d = lambda cid, *r: c(cid, *r, deleted=True)  # noqa: E731
    ids, out, flat = fetch({None: page([d("c1"), d("c2", c("c3")), d("c4", d("c5", d("c6"))),
                                        c("c7", d("c8", d("c9"), c("c10")))])}, 10)
    checks.append(("deleted without replies go, also in chains; with a real reply they stay",
                   ids == ["c2", "c3", "c7", "c8", "c10"]))
    checks.append(("reply links hold after that", {x["parent_id"] for x in flat} <= {"", *ids}))
    checks.append(("the numbers are printed", "read 10, left out 5 " in out and "kept 2 deleted" in out))
    ids, _, _ = fetch({None: page([c("c1", content="Deleted comment")])}, 1)
    checks.append(("only the API's flag marks a comment deleted, not its text", ids == ["c1"]))

    ids, out, _ = fetch(three, 5, whole_thread=False)
    checks.append(("default: first page only, as before", ids == ["c1", "c4", "c5"] and not out and len(Client.calls) == 2))
    ids, _, _ = fetch({None: page([d("c1")])}, 1, whole_thread=False)
    checks.append(("default: deleted comments are kept, as before", ids == ["c1"]))

    failed = [name for name, ok in checks if not ok]
    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
