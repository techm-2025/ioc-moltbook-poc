#!/usr/bin/env python3
"""Offline test: while the concord runs, each poll replays the thread's new conductor messages (once each),
so SCOPE's Live Sessions view sees them as they happen instead of in one burst at the end.

    docker compose run --rm -T --no-deps -e OBSERVE_ENABLED=0 --entrypoint python bridge tests/test_live_replay.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ["OBSERVE_ENABLED"] = "0"   # no SDK; the replay itself is captured below
import bridge_service as bs  # noqa: E402


def main() -> int:
    os.environ["BRIDGE_STATE_PATH"] = os.path.join(tempfile.mkdtemp(), "state.json")
    for k, v in (("MOLTBOOK_API_KEY", "test-key"), ("LITELLM_API_KEY", "test-key"),
                 ("MYCELIUM_BASE_URL", "http://mycelium.invalid")):
        os.environ.setdefault(k, v)
    bridge = bs.MoltbookMyceliumBridge(bs.make_config_from_env())
    bridge.cfg.poll_interval_seconds = 0

    # The thread grows by one conductor message (and one agent reply) per poll; the decision lands on poll 4.
    thread, polls = [], {"n": 0}
    replayed = []

    def messages(room, row_id, limit=200):
        return list(thread)

    def decision(room, row_id):
        polls["n"] += 1
        n = polls["n"]
        thread.append({"id": f"c{n}", "sender_handle": "conductor", "content": f"round {n}",
                       "created_at": f"2026-12-08T18:1{n}:00+00:00"})
        thread.append({"id": f"a{n}", "sender_handle": "careermax", "content": f"reply {n}",
                       "created_at": f"2026-12-08T18:1{n}:30+00:00"})
        return {"value": {"text": "Everyone meets the bar."}} if n >= 4 else None

    bridge.mycelium.task_messages_untraced = messages
    bridge.mycelium.task_messages = messages
    bridge.mycelium.decision = decision
    bridge.current_task_row_id = "work/t1"
    bridge.current_concord_question = "q"
    bs.tracing_enabled = lambda: True
    bs.record_room_trajectory = lambda msgs, mission="": replayed.append([m["id"] for m in msgs]) or len(msgs)
    bs.time.sleep = lambda _s: None

    result = bridge.poll_for_summary({"id": "p1", "title": "t"}, "p1")
    flat = [i for batch in replayed for i in batch]
    checks = [
        ("session completes", result["status"] == "session_complete"),
        ("conductor turns replayed while polling", replayed[:3] == [["c1"], ["c2"], ["c3"]]),
        ("last turn replayed with the decision", replayed[-1] == ["c4"]),
        ("each conductor turn replayed once", sorted(flat) == ["c1", "c2", "c3", "c4"]),
        ("agent turns not replayed (the plugin traces them)", not any(i.startswith("a") for i in flat)),
    ]
    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    failed = sum(not ok for _, ok in checks)
    print(f"\n{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
