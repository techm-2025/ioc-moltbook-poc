#!/usr/bin/env python3
"""Offline test for `run_bridge.py watch`: only topics posted after the watcher first started are
processed; older ones are recorded as skipped; the start time survives a restart.

    docker compose run --rm -T --no-deps --entrypoint python bridge tests/test_watch.py
    python3 bridge/tests/test_watch.py      # from v2/, if `requests` is installed
"""
import argparse
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import run_bridge  # noqa: E402
from bridge_service import BridgeState  # noqa: E402


class StopLoop(Exception):
    pass


class FakeBridge:
    def __init__(self, state, topics):
        self.state, self.topics, self.processed = state, topics, []
        self.cfg = argparse.Namespace(submolt_name="test-submolt")

    def ensure_submolt(self):
        pass

    def find_new_topics(self, limit=20):
        return [t for t in self.topics if not self.state.has_seen_topic(t["id"])]

    def process_topic(self, topic):
        self.processed.append(topic["id"])
        self.state.mark_topic(topic["id"], status="final_posted")
        return self.state.get_topic(topic["id"])


def run_once(bridge, **flags):
    args = argparse.Namespace(confirm_public_posting=True, include_existing=False, interval=0, limit=20)
    vars(args).update(flags)
    run_bridge.time.sleep = lambda _s: (_ for _ in ()).throw(StopLoop())
    try:
        run_bridge.cmd_watch(bridge, args)
    except StopLoop:
        pass


def main() -> int:
    path = os.path.join(tempfile.mkdtemp(), "state.json")
    checks = []

    # First start: the state has no watch_since, so "now" becomes the baseline.
    state = BridgeState(path)
    old = [{"id": "old1", "title": "old", "created_at": "2026-11-25T18:43:06.899Z"},
           {"id": "nodate", "title": "no date"}]
    b = FakeBridge(state, old)
    run_once(b)
    since = state.data.get("watch_since")
    checks.append(("baseline stored on first start", bool(since)))
    checks.append(("old topics not processed", b.processed == []))
    checks.append(("old topics recorded as skipped",
                   all(state.get_topic(t["id"]).get("status") == "skipped_before_watch" for t in old)))

    # Restart: same state file, a topic posted after the baseline arrives.
    state2 = BridgeState(path)
    new = {"id": "new1", "title": "new", "created_at": "2099-01-01T00:00:00.000Z"}
    b2 = FakeBridge(state2, old + [new])
    run_once(b2)
    checks.append(("baseline kept across restart", state2.data.get("watch_since") == since))
    checks.append(("new topic processed exactly once", b2.processed == ["new1"]))

    # --include-existing processes older topics too.
    b3 = FakeBridge(BridgeState(os.path.join(tempfile.mkdtemp(), "s.json")), old[:1])
    run_once(b3, include_existing=True)
    checks.append(("--include-existing processes old topics", b3.processed == ["old1"]))

    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    failed = sum(not ok for _, ok in checks)
    print(f"\n{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
