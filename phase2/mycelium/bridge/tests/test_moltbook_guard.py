#!/usr/bin/env python3
"""Offline test of the Moltbook safety rules. Nothing is sent anywhere.

1. While AGENT_HANDLES is set (a simulated roster), every Moltbook write is refused before any request is made;
   without it, writes go through as before. Each case runs in a fresh interpreter.
2. `process <post_id>` writes nothing to Moltbook unless --publish is given (--no-publish is still accepted).

    docker compose run --rm -T --no-deps --entrypoint python bridge tests/test_moltbook_guard.py
"""
import json
import os
import subprocess
import sys
import tempfile
from types import SimpleNamespace

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, HERE)

CASE = r"""
import json, sys
sys.path.insert(0, %r)
import bridge_service as bs
calls = []
client = bs.MoltbookClient("test-key")
client._request = lambda *a, **k: calls.append(a) or {"ok": True}   # no real HTTP either way
refused = []
for write in (lambda: client.comment_on_post("post-1", "hello"),
              lambda: client.create_post("submolt", "title", "body"),
              lambda: client.create_submolt("submolt", "Name", "Description")):
    try:
        write()
    except RuntimeError as e:
        refused.append(str(e))
    except Exception:
        pass   # a fake reply the caller does not like: the request was still made
print(json.dumps({"refused": refused, "requests": len(calls)}))
""" % HERE


def guard_case(env_extra):
    env = {k: v for k, v in os.environ.items() if k != "AGENT_HANDLES"}
    env.update(env_extra)
    out = subprocess.run([sys.executable, "-c", CASE], env=env, capture_output=True, text=True, check=True).stdout
    return json.loads(out.strip().splitlines()[-1])


stock = guard_case({})
assert not stock["refused"] and stock["requests"] >= 1, stock

sim = guard_case({"AGENT_HANDLES": " sim_a, SIM_B ,, "})
assert len(sim["refused"]) == 3 and all("AGENT_HANDLES" in r for r in sim["refused"]), sim
assert sim["requests"] == 0, sim
print("ok: AGENT_HANDLES refuses every Moltbook write before any request")

# --- process: no publishing unless --publish ------------------------------------------------------------------
os.environ["BRIDGE_STATE_PATH"] = os.path.join(tempfile.mkdtemp(), "state.json")
import run_bridge  # noqa: E402


class FakeBridge:
    def __init__(self):
        self.calls = []
        self.state = SimpleNamespace(has_seen_topic=lambda pid: False, get_topic=lambda pid: {})

    def rerun_topic_by_id(self, post_id, post_kickoff_comment=True, post_final_comment=True, force=True):
        self.calls.append(("rerun", post_kickoff_comment, post_final_comment))
        return {"status": "rerun_complete_not_published"}

    def process_topic_by_id(self, post_id):
        self.calls.append(("process", True, True))
        return {"status": "final_posted"}


def process(*flags):
    bridge = FakeBridge()
    args = SimpleNamespace(post_id="p1", force="--force" in flags, publish="--publish" in flags,
                           no_publish="--no-publish" in flags)
    rc = run_bridge.cmd_process(bridge, args)
    return rc, bridge.calls


assert process() == (0, [("rerun", False, False)]), process()
assert process("--no-publish") == (0, [("rerun", False, False)])
assert process("--force") == (0, [("rerun", False, False)])
assert process("--publish") == (0, [("process", True, True)])
assert process("--publish", "--force") == (0, [("rerun", True, True)])
assert process("--publish", "--no-publish") == (1, [])
print("ok: process writes nothing to Moltbook unless --publish is given")
