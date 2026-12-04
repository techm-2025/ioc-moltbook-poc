#!/usr/bin/env python3
"""Offline test: the bridge opens an accord and waits for its summary BEFORE opening the concord,
carries on to the concord if the accord never finishes, and skips it when ACCORD_ENABLED=0.

    docker compose run --rm -T --no-deps --entrypoint python bridge tests/test_accord.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bridge_service as bs  # noqa: E402

TOPIC = {"id": "p1", "title": "NYU vs ASU", "content": "Which one?"}


bridge_asks = {}


def make_bridge(accord_done_after: int, enabled: bool = True, timeout: int = 30):
    os.environ["BRIDGE_STATE_PATH"] = os.path.join(tempfile.mkdtemp(), "state.json")
    for k, v in (("MOLTBOOK_API_KEY", "t"), ("LITELLM_API_KEY", "t"), ("MYCELIUM_BASE_URL", "http://x.invalid")):
        os.environ.setdefault(k, v)
    os.environ["ACCORD_ENABLED"] = "1" if enabled else "0"
    os.environ["ACCORD_TIMEOUT_SECONDS"] = str(timeout)
    bs.time.sleep = lambda _s: None
    clock = {"t": 0.0}
    bs.time.time = lambda: clock.__setitem__("t", clock["t"] + 5) or clock["t"]
    bridge = bs.MoltbookMyceliumBridge(bs.make_config_from_env())
    calls, polls = [], {"n": 0}
    asks = bridge_asks
    bridge.mycelium.new_task = lambda room, title, body: "work/t1"
    bridge.mycelium.coordinate = lambda room, row, members, q, phase="concord", fixes=None: (
        calls.append(phase), asks.__setitem__(phase, q)) and True

    def summary(room, row):
        polls["n"] += 1
        return {"points": []} if polls["n"] >= accord_done_after else None
    bridge.mycelium.accord_summary = summary
    return bridge, calls


b, calls = make_bridge(accord_done_after=3)
b.trigger_mycelium(TOPIC)
assert calls == ["accord", "concord"], calls
acc = bridge_asks["accord"]
for needle in ("Shared mission", "NYU vs ASU", "Which one?", "STRICT ROLE ISOLATION", "NO EXTERNAL ACTORS"):
    assert needle in acc, needle
assert "Agent lenses" not in acc
assert "Shared mission" not in bridge_asks["concord"]   # concord keeps the short question

b, calls = make_bridge(accord_done_after=10**6, timeout=20)   # never finishes -> still concord
b.trigger_mycelium(TOPIC)
assert calls == ["accord", "concord"], calls

b, calls = make_bridge(accord_done_after=1, enabled=False)
b.trigger_mycelium(TOPIC)
assert calls == ["concord"], calls
assert bs.MyceliumClient.memory_slug("work/nyu-x") == "nyu-x" and bs.MyceliumClient.memory_slug("nyu-x") == "nyu-x"
print("OK")
