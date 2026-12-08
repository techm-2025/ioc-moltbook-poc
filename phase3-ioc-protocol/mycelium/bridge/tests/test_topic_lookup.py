#!/usr/bin/env python3
"""Offline test for topic lookup: a post in the configured submolt's feed is used as is; any other
post (older, or from another submolt) is fetched by id. Nothing is sent.

    docker compose run --rm -T --no-deps --entrypoint python bridge tests/test_topic_lookup.py
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from bridge_service import MoltbookMyceliumBridge  # noqa: E402


class FakeMoltbook:
    def __init__(self, feed, posts):
        self.feed, self.posts, self.fetched = feed, posts, []

    def list_submolt_posts(self, submolt, limit=20):
        return self.feed

    def get_post(self, post_id):
        self.fetched.append(post_id)
        if post_id not in self.posts:
            raise RuntimeError("Moltbook GET failed 404")
        return self.posts[post_id]


def make_bridge(feed, posts):
    bridge = MoltbookMyceliumBridge.__new__(MoltbookMyceliumBridge)  # skip env/network setup
    bridge.cfg = argparse.Namespace(submolt_name="home")
    bridge.moltbook = FakeMoltbook(feed, posts)
    bridge.ensure_submolt = lambda: {}
    return bridge


def main() -> int:
    checks = []
    in_feed = {"id": "a", "title": "in feed"}
    elsewhere = {"id": "b", "title": "other submolt", "submolt": {"name": "security"}}

    b = make_bridge([in_feed], {"b": elsewhere})
    checks.append(("feed post found without a fetch", b.get_topic_by_id("a") is in_feed and not b.moltbook.fetched))
    checks.append(("other-submolt post fetched by id", b.get_topic_by_id("b") is elsewhere))

    try:
        b.get_topic_by_id("missing")
        checks.append(("unknown id raises ValueError", False))
    except ValueError:
        checks.append(("unknown id raises ValueError", True))

    b = make_bridge([], {"c": {"id": "other"}})
    try:
        b.get_topic_by_id("c")
        checks.append(("mismatched id raises ValueError", False))
    except ValueError:
        checks.append(("mismatched id raises ValueError", True))

    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    failed = sum(not ok for _, ok in checks)
    print(f"\n{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
