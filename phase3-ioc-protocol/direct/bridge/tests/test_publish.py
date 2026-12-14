#!/usr/bin/env python3
"""Offline test: a topic is marked final_posted only if the summary and every agent reply reached
Moltbook. A network failure while publishing gives publish_incomplete (nothing is sent). The token audit reports the
use since a snapshot taken before the run, also in watch mode, and that snapshot never reaches the summariser.
Fully offline: every Moltbook and LiteLLM call is faked, and any real HTTP request fails the test.

    docker compose run --rm -T --no-deps --entrypoint python bridge tests/test_publish.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bridge_service as bs  # noqa: E402

AGENTS = ["financeguard", "careermax", "studentlife", "riskanalyst"]
SNAPSHOT = {"key1_cluster": {"total_tokens": 7, "spend": bs.Decimal("0.01")}}   # what the fake proxy reports
NETWORK_CALLS = []                                   # real HTTP requests the test tried to make (must stay empty)


def no_network(*args, **kwargs):
    NETWORK_CALLS.append(args[:3])
    raise AssertionError(f"offline test made a real HTTP request: {args[:3]}")


bs.MoltbookClient._request = no_network              # the one path every Moltbook call goes through
bs.requests.get = no_network                         # the LiteLLM usage query


def make_bridge(fail: bool):
    os.environ["BRIDGE_STATE_PATH"] = os.path.join(tempfile.mkdtemp(), "state.json")
    for k, v in (("MOLTBOOK_API_KEY", "test-key"), ("LITELLM_API_KEY", "test-key"), ("LITELLM_API_KEY2", ""),
                 ("LITELLM_USER_ID1", ""), ("LITELLM_USER_ID2", ""), ("BUS_URL", "http://bus.invalid")):
        os.environ[k] = v             # dummies, also inside the bridge container: a real key never reaches this test
    bridge = bs.MoltbookConcordBridge(bs.make_config_from_env())

    def comment(self, post_id, content, parent_id=None):
        kickoff = "negotiation started" in content   # only publishing should fail
        if fail and not kickoff:
            raise ConnectionError("Network is unreachable")
        return {"comment": {"id": "root-1"}}

    bs.MoltbookClient.comment_on_post = comment
    bs.MoltbookClient.comment_is_visible = lambda self, post_id, comment_id: True     # the kickoff read-back
    bs.MoltbookClient.get_post = lambda self, post_id: {"id": post_id, "content": "the full post"}
    bs.time.sleep = lambda _s: None
    bridge.summarised, bridge.audited = [], []         # what the summariser and the token audit were given
    def summarise(payload):
        bridge.summarised.append(payload)
        return {"consensus_outcome": "Agreed.", "agent_comments": [{"agent": a, "comment": f"{a} view"} for a in AGENTS]}
    bridge.summarize_consensus_for_moltbook = summarise
    bridge.get_proxy_snapshot = lambda: SNAPSHOT
    bridge.print_token_audit = lambda baseline_snapshot: bridge.audited.append(baseline_snapshot)
    bridge.get_topic_by_id = lambda post_id, limit=100: {"id": post_id, "title": "t"}
    def negotiate(topic, on_started=None):
        if on_started:
            on_started("s1")
        return {"status": "session_complete"}
    bridge.negotiate = negotiate
    return bridge


def snapshot_free(payload) -> bool:
    return "baseline_snapshot" not in payload and SNAPSHOT not in payload.values()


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
        checks.append((f"network {'down' if fail else 'up'}: audit measured from the snapshot taken before the run",
                       b.audited == [SNAPSHOT]))
        checks.append((f"network {'down' if fail else 'up'}: the summariser gets no snapshot",
                       b.summarised and all(snapshot_free(p) for p in b.summarised)))
    b = make_bridge(False)
    result = b.rerun_topic_by_id("p2", post_kickoff_comment=False, post_final_comment=False)
    checks.append(("rerun without publishing -> rerun_complete_not_published", result["status"] == "rerun_complete_not_published"))
    checks.append(("rerun without publishing: the summariser gets no snapshot",
                   b.summarised and all(snapshot_free(p) for p in b.summarised)))
    checks.append(("no real HTTP request was made", not NETWORK_CALLS))
    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    failed = sum(not ok for _, ok in checks)
    print(f"\n{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
