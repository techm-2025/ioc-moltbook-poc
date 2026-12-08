#!/usr/bin/env python3
"""Offline test: a concord that ends on a best found (some members below the bar) is reported as no
consensus, to the summariser and on Moltbook, and an agreed one as a consensus.

    docker compose run --rm -T --no-deps --entrypoint python bridge tests/test_outcome.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ["OBSERVE_ENABLED"] = "0"   # offline test: no tracing SDK, no spans
import bridge_service as bs  # noqa: E402

AGENTS = ["financeguard", "careermax", "studentlife", "riskanalyst"]

# The shape `mycelium memory get context/decision/<slug> --json` returns (Mycelium 3.0.83), trimmed.
STUCK = {
    "key": "context/decision/t1",
    "value": {"text": "# Decision: t\n\nGoing with F: Clarify the scholarship terms.\n\n"
                      "Best found, below the bar: careermax is short of the bar, because no career data."},
    "meta": {"decision": {
        "pick": "F", "agreed": False, "threshold": 60,
        "short": [{"member": "careermax", "placed": 0.1, "why": "No career data in the scenario."},
                  {"member": "studentlife", "placed": 0.5, "why": "Outside my student-life lens."}],
    }},
}
AGREED = {
    "key": "context/decision/t2",
    "value": {"text": "# Decision: t\n\nGoing with C: UCLA with the scholarship.\n\nEveryone meets the bar."},
    "meta": {"decision": {"pick": "C", "agreed": True, "threshold": 60, "short": []}},
}
# An older record with no meta: fall back to the conductor's wording.
STUCK_TEXT_ONLY = {"value": {"text": STUCK["value"]["text"]}}


def make_bridge():
    os.environ["BRIDGE_STATE_PATH"] = os.path.join(tempfile.mkdtemp(), "state.json")
    for k, v in (("MOLTBOOK_API_KEY", "test-key"), ("LITELLM_API_KEY", "test-key"),
                 ("MYCELIUM_BASE_URL", "http://mycelium.invalid")):
        os.environ.setdefault(k, v)   # dummies: the fakes below never send anything
    bridge = bs.MoltbookMyceliumBridge(bs.make_config_from_env())
    posted = []

    def comment(self, post_id, content, parent_id=None):
        posted.append(content)
        return {"comment": {"id": "root-1"}}

    seen = {}

    def summarise(consensus_payload, **_kw):
        seen["payload"] = consensus_payload
        return {"consensus_outcome": "The panel weighed the options.",
                "agent_comments": [{"agent": a, "comment": f"{a} view"} for a in AGENTS]}

    bs.MoltbookClient.comment_on_post = comment
    bs.time.sleep = lambda _s: None
    bs.summarize_for_moltbook = summarise
    return bridge, posted, seen


def main() -> int:
    checks = []

    stuck = bs.decision_outcome(STUCK)
    checks.append(("stuck record -> not agreed", stuck["agreed"] is False))
    checks.append(("stuck record -> both members short", [s["member"] for s in stuck["short"]] == ["careermax", "studentlife"]))
    checks.append(("agreed record -> agreed", bs.decision_outcome(AGREED)["agreed"] is True))
    checks.append(("text-only stuck record -> not agreed", bs.decision_outcome(STUCK_TEXT_ONLY)["agreed"] is False))
    checks.append(("no decision -> unknown", bs.decision_outcome(None)["agreed"] is None))

    for name, decision, agreed in (("stuck", STUCK, False), ("agreed", AGREED, True)):
        bridge, posted, seen = make_bridge()
        summary = bridge.publish_summarized_result("p1", {"status": "session_complete", "decision": decision,
                                                           "messages": []})
        told = str(seen["payload"].get("negotiation_outcome", ""))
        root = posted[0] if posted else ""
        if agreed:
            checks.append((f"{name}: summariser told AGREED", told.startswith("AGREED")))
            checks.append((f"{name}: root comment is a consensus summary", root.startswith("### Negotiation Consensus Summary")))
            checks.append((f"{name}: root comment does not say no consensus", "No consensus" not in root))
        else:
            checks.append((f"{name}: summariser told NOT AGREED", told.startswith("NOT AGREED")))
            checks.append((f"{name}: summariser told who is short", "careermax" in told and "studentlife" in told))
            checks.append((f"{name}: root comment says no consensus", root.startswith("### Negotiation Result: No Consensus")
                           and "careermax" in root and "studentlife" in root))
        checks.append((f"{name}: outcome kept on the summary", summary.get("negotiation_outcome", {}).get("agreed") is agreed))

    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    failed = sum(not ok for _, ok in checks)
    print(f"\n{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
