#!/usr/bin/env python3
"""Offline test: a topic is marked final_posted only if the summary and every agent reply reached
Moltbook. A network failure while publishing gives publish_incomplete (nothing is sent).

    docker compose run --rm -T --no-deps --entrypoint python bridge tests/test_publish.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bridge_service as bs  # noqa: E402

AGENTS = ["financeguard", "careermax", "studentlife", "riskanalyst"]


def make_bridge(fail: bool):
    os.environ["BRIDGE_STATE_PATH"] = os.path.join(tempfile.mkdtemp(), "state.json")
    for k, v in (("MOLTBOOK_API_KEY", "test-key"), ("LITELLM_API_KEY", "test-key"),
                 ("MYCELIUM_BASE_URL", "http://mycelium.invalid")):
        os.environ.setdefault(k, v)   # dummies: the fakes below never send anything
    bridge = bs.MoltbookMyceliumBridge(bs.make_config_from_env())

    def comment(self, post_id, content, parent_id=None):
        kickoff = "negotiation started" in content   # only publishing should fail
        if fail and not kickoff:
            raise ConnectionError("Network is unreachable")
        return {"comment": {"id": "root-1"}}

    bs.MoltbookClient.comment_on_post = comment
    bs.MoltbookClient.comment_is_visible = lambda self, post_id, comment_id: True
    bs.time.sleep = lambda _s: None
    bridge.summarize_consensus_for_moltbook = lambda payload: {
        "consensus_outcome": "Agreed.",
        "agent_comments": [{"agent": a, "comment": f"{a} view"} for a in AGENTS]}
    bridge.print_token_audit = lambda baseline_snapshot: None
    bridge.run_accord_phase = lambda topic: ("work/t1", None)
    bridge.open_concord = lambda topic, row_id, agreed: {"task_row_id": "work/t1"}
    bridge.poll_for_summary = lambda topic, post_id: {"status": "session_complete"}
    return bridge


def main() -> int:
    checks = []
    for fail, expected in ((True, "publish_incomplete"), (False, "final_posted")):
        b = make_bridge(fail)
        result = b.process_topic({"id": "p1", "title": "t"})
        pub = result["final_summary"]["published"]
        checks.append((f"network {'down' if fail else 'up'} -> {expected}", result["status"] == expected))
        checks.append((f"network {'down' if fail else 'up'}: replies recorded",
                       (pub["failed_replies"] if fail else pub["replies"]) and len(
                           pub["failed_replies"] if fail else pub["replies"]) == 4))
    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    failed = sum(not ok for _, ok in checks)
    print(f"\n{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
