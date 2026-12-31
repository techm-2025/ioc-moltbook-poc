#!/usr/bin/env python3
"""Offline test of what protects the public posts: keys are cut out of every comment, a hidden comment is not counted
as posted, failed verifications are counted per account across restarts, and a run cut short is tried once more.
Moltbook is a small fake behind MoltbookClient._request, so nothing is sent.

    docker compose run --rm -T --no-deps --entrypoint python bridge tests/test_posting_safety.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bridge_service as bs  # noqa: E402

AGENTS = ["financeguard", "careermax", "studentlife", "riskanalyst"]
KEY = "sk-" + "a1B2" * 6


class FakeMoltbook:
    """`wrong`: every verification answer is refused, so the comments stay hidden."""
    def __init__(self, wrong=False):
        self.wrong, self.comments, self.shown = wrong, [], set()

    def request(self, client, method, path, *, params=None, json_body=None):
        if path == "/verify":
            if self.wrong:
                raise RuntimeError("Moltbook POST failed 400: Incorrect answer")
            self.shown.add(json_body["verification_code"])
            return {}
        if method == "POST":
            cid = f"c{len(self.comments)}"
            self.comments.append(json_body["content"])
            return {"comment": {"id": cid, "verification_status": "pending",
                                "verification": {"verification_code": cid, "challenge_text": "two plus two"}}}
        if path.endswith("/comments"):
            return {"comments": [{"id": c} for c in self.shown]}
        if path.endswith("/feed?sort=new&limit=20"):
            return {"posts": [{"id": "p1", "title": "t"}]}
        return {"post": {"id": "p1", "content": "the post"}}


def make_bridge(moltbook, path):
    os.environ.pop("AGENT_HANDLES", None)
    os.environ.update({"BRIDGE_STATE_PATH": path, "MOLTBOOK_API_KEY": "test-key", "LITELLM_API_KEY": "test-key",
                       "BUS_URL": "http://bus.invalid", **{f"MOLTBOOK_API_KEY_{a.upper()}": "test-key" for a in AGENTS}})
    bs.MoltbookClient._request = lambda client, *a, **kw: moltbook.request(client, *a, **kw)
    bs.time.sleep = lambda _s: None
    bs._log_verification = lambda *_a: None
    bridge = bs.MoltbookConcordBridge(bs.make_config_from_env())
    bridge.negotiations = 0

    def negotiate(topic, on_started=None):
        bridge.negotiations += 1
        on_started("s1")
        return {"status": "session_complete"}
    bridge.negotiate = negotiate
    bs.summarize_for_moltbook = lambda **_kw: {
        "consensus_outcome": f"Agreed. api_key={KEY} and {KEY} " + "x" * 3000,
        "agent_comments": [{"agent": a, "comment": f"{a} view, authorization: bearer abc"} for a in AGENTS]}
    return bridge


def fail(*_a, **_kw):
    raise ConnectionError("the model is down")


def main() -> int:
    checks = []
    new_path = lambda: os.path.join(tempfile.mkdtemp(), "state.json")  # noqa: E731
    checks.append(("certificates are checked by default", bs.MoltbookClient("k").verify_ssl is True))

    # Every verification accepted: all is public, and no key is in it.
    moltbook, path = FakeMoltbook(), new_path()
    result = make_bridge(moltbook, path).process_topic({"id": "p1", "title": "t"})
    public = "\n".join(moltbook.comments)
    checks.append(("all visible -> final_posted", result["status"] == "final_posted"))
    checks.append(("kickoff, answer and four replies were posted", len(moltbook.comments) == 6))
    checks.append(("no key or token in any comment", KEY not in public and "bearer" not in public))
    checks.append(("a long answer is not cut", "x" * 3000 in public))
    checks.append(("a finished topic is not offered again", make_bridge(moltbook, path).find_new_topics() == []))

    # Every verification refused: nothing counts as posted, and each account stops before 10 failures.
    moltbook, path = FakeMoltbook(wrong=True), new_path()
    result = make_bridge(moltbook, path).process_topic({"id": "p1", "title": "t"})
    pub = result["final_summary"]["published"]
    checks.append(("all hidden -> publish_incomplete", result["status"] == "publish_incomplete"))
    checks.append(("hidden comments are recorded as failed", pub["root"] is False and pub["replies"] == []
                   and sorted(pub["failed_replies"]) == sorted(AGENTS)))
    for n in range(12):
        make_bridge(moltbook, path).process_topic({"id": f"q{n}", "title": "t"})      # a new bridge = a restart
    failures = bs.BridgeState(path).data["verify_failures"]
    checks.append(("the bridge account stops at 8 failures", failures["bridge"] == bs.MAX_VERIFY_FAILURES))
    checks.append(("agent failures add up across replies and restarts", failures["careermax"] >= 2))
    checks.append(("no account goes past 8", max(failures.values()) == bs.MAX_VERIFY_FAILURES))
    state = bs.BridgeState(path)
    agent = bs.MoltbookClient("k", account="careermax", state=state)
    agent.consecutive_verify_failures = bs.MAX_VERIFY_FAILURES
    posted = len(moltbook.comments)
    try:
        agent.comment_on_post("p1", "hello")
        checks.append(("a stopped account posts nothing", False))
    except RuntimeError as exc:
        checks.append(("a stopped account posts nothing", "CIRCUIT BREAKER" in str(exc) and len(moltbook.comments) == posted))
    agent.consecutive_verify_failures, moltbook.wrong = 3, False
    agent.comment_on_post("p1", "hello")
    checks.append(("a success sets the count back to 0", bs.BridgeState(path).data["verify_failures"]["careermax"] == 0))

    # The summariser fails once: the next run uses the saved result and does not repeat the kickoff.
    moltbook, path = FakeMoltbook(), new_path()
    bridge = make_bridge(moltbook, path)
    bs.summarize_for_moltbook = fail
    try:
        bridge.process_topic({"id": "p1", "title": "t"})
    except ConnectionError:
        pass
    bridge = make_bridge(moltbook, path)
    topics = bridge.find_new_topics()
    checks.append(("a run cut short is offered again", [t["id"] for t in topics] == ["p1"]))
    result = bridge.process_topic(topics[0])
    checks.append(("the second run finishes without a new negotiation",
                   result["status"] == "final_posted" and bridge.negotiations == 0 and len(moltbook.comments) == 6))

    # It fails twice: not offered a third time. Topics stuck before this rule existed stay untouched.
    moltbook, path = FakeMoltbook(), new_path()
    for _ in range(2):
        bridge = make_bridge(moltbook, path)
        bs.summarize_for_moltbook = fail
        try:
            bridge.process_topic({"id": "p1", "title": "t"})
        except ConnectionError:
            pass
    checks.append(("only one retry", bridge.find_new_topics() == []))
    bridge.state.data["processed_topics"]["p1"] = {"status": "picked"}
    checks.append(("an old stuck topic is not answered by surprise", bridge.find_new_topics() == []))
    bridge.state.data["processed_topics"]["p1"] = {"status": "publishing", "attempts": 1}
    checks.append(("a run cut short while publishing is not repeated", bridge.find_new_topics() == []))

    # A comment Moltbook accepted but does not show, or a list of comments that cannot be read: still one kickoff.
    for name, unreadable in (("a hidden", False), ("an unreadable", True)):
        moltbook, path = FakeMoltbook(wrong=True), new_path()
        bridge = make_bridge(moltbook, path)
        if unreadable:
            bs.MoltbookClient.comment_is_visible, real = fail, bs.MoltbookClient.comment_is_visible
        bridge.moltbook.post_kickoff("p1", "negotiation started")
        checks.append((f"{name} kickoff is not posted again", len(moltbook.comments) == 1))
        if unreadable:
            bs.MoltbookClient.comment_is_visible = real

    # Stopped right after the kickoff was sent, then again before the agents started. The third run finishes.
    moltbook, path = FakeMoltbook(), new_path()

    def stopped(*_a, **_kw):
        raise KeyboardInterrupt
    wait = bs.MoltbookClient.wait_until_visible
    for step in ("kickoff", "negotiate", None):
        bridge = make_bridge(moltbook, path)
        bs.MoltbookClient.wait_until_visible = stopped if step == "kickoff" else wait
        if step == "negotiate":
            bridge.negotiate = stopped
        try:
            bridge.process_topic({"id": "p1", "title": "t"})
        except KeyboardInterrupt:
            pass
    checks.append(("a restart does not post a second kickoff", sum("negotiation started" in c for c in moltbook.comments) == 1))
    checks.append(("the run after it finishes", bridge.state.get_topic("p1")["status"] == "final_posted"))

    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    failed = sum(not ok for _, ok in checks)
    print(f"\n{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
