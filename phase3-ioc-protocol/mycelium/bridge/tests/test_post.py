#!/usr/bin/env python3
"""Offline test for `run_bridge.py post`: parses the CLI and creates the post through a fake
Moltbook client (nothing is sent).

    docker compose run --rm -T --no-deps --entrypoint python bridge tests/test_post.py
    python3 bridge/tests/test_post.py       # from v2/, if `requests` is installed
"""
import argparse
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import run_bridge  # noqa: E402


class FakeMoltbook:
    def __init__(self):
        self.calls = []

    def create_post(self, submolt, title, content):
        self.calls.append((submolt, title, content))
        return "post-123"


class FakeBridge:
    def __init__(self):
        self.moltbook = FakeMoltbook()
        self.cfg = argparse.Namespace(submolt_name="test-submolt")


def run(argv):
    bridge = FakeBridge()
    sys.argv = ["run_bridge.py"] + argv
    run_bridge.build_bridge = lambda: bridge
    code = run_bridge.main()
    return code, bridge.moltbook.calls


def main() -> int:
    checks = []
    question = "Purdue or UCLA with a $20,000/year scholarship?"

    code, calls = run(["post", "Purdue vs UCLA", question])
    submolt, title, content = calls[0]
    checks.append(("exit code 0", code == 0))
    checks.append(("posted to the configured submolt", submolt == "test-submolt"))
    checks.append(("question kept exactly (incl. $ amount)", content == question))
    checks.append(("time added to title",
                   re.fullmatch(r"#[A-Z0-9]{6} Purdue vs UCLA \(asked \d{4}-\d{2}-\d{2} \d{2}:\d{2}\)", title) is not None))

    _, calls = run(["post", "Exact title", "Q?", "--no-timestamp"])
    checks.append(("--no-timestamp keeps the title", re.fullmatch(r"#[A-Z0-9]{6} Exact title", calls[0][1]) is not None))

    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    failed = sum(not ok for _, ok in checks)
    print(f"\n{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
