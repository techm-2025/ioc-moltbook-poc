#!/usr/bin/env python3
"""Offline test: the bridge opens an accord and waits for its summary BEFORE opening the concord,
carries on to the concord if the accord never finishes, and skips it when ACCORD_ENABLED=0.

    docker compose run --rm -T --no-deps --entrypoint python bridge tests/test_accord.py
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bridge_service as bs  # noqa: E402

TOPIC = {"id": "p1", "title": "NYU vs ASU", "content": "Which one?"}


bridge_asks = {}


def make_bridge(accord_done_after: int, enabled: bool = True, timeout: int = 30, saved=None):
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
        return (saved or {"points": []}) if polls["n"] >= accord_done_after else None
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
assert "Agreed framing" not in bridge_asks["concord"]   # an empty summary adds nothing

# The accord's saved summary is carried into the concord's ask (one line, no mentions/fixes).
SAVED = {"key": "context/summary/t1", "created_by": "conductor", "value": {
    "points": [{"kind": "objective", "text": "lowest debt that still keeps @careermax internships"},
               "constraint: no loans above $20k"],
    "terms": {"out-of-pocket": "USD per year after aid"},
    "open_items": ["renewal GPA unknown\n(set fixes=9?)"]}}
b, calls = make_bridge(accord_done_after=2, saved=SAVED)
b.trigger_mycelium(TOPIC)
con = bridge_asks["concord"]
assert calls == ["accord", "concord"], calls
for needle in ("NYU vs ASU", "Agreed framing", "lowest debt", "no loans above $20k",
               "out-of-pocket: USD per year after aid", "renewal GPA unknown"):
    assert needle in con, (needle, con)
assert "@" not in con and "fixes=" not in con and "\n" not in con, con
assert "created_by" not in con and "context/summary" not in con, con

# Other summary shapes: JSON text, plain markdown, overly long text, nothing usable.
assert bs.format_accord_summary({"value": '{"points": ["a", "b"]}'}) == "points: a; b"
assert bs.format_accord_summary("## Summary\n- objective: x") == "## Summary - objective: x"
long = bs.format_accord_summary("x" * 5000)
assert len(long) == bs.ACCORD_SUMMARY_MAX_CHARS and long.endswith("..."), len(long)

# The conductor's real summary: {"value": {"text": markdown}} whose first ~1,400 characters echo
# the accord's own ask. The echo, title and footer must go; the agreed sections must come through.
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "accord_summary_purdue_ucla.json")) as f:
    REAL = json.load(f)
agreed = bs.format_accord_summary(REAL)
assert len(agreed) <= bs.ACCORD_SUMMARY_MAX_CHARS, len(agreed)
for gone in ("The ask:", "Shared mission", "STRICT ROLE ISOLATION", "# Shared summary", "Worked out by",
             "discuss it", "mycelium board send", "**", "stated by", "Only one person said this", "p1"):
    assert gone not in agreed, (gone, agreed)
for kept in ("Objective: Determine the most affordable", "(financeguard)", "(careermax)",
             "Constraints:", "(financeguard, careermax, riskanalyst)", "Assumptions:",
             "directly reduces UCLA's annual out-of-pocket costs", "Checks:", "renewal terms of the UCLA scholarship",
             "Open:"):
    assert kept in agreed, (kept, agreed)
assert agreed.index("Objective:") < agreed.index("Constraints:") < agreed.index("Checks:"), agreed
assert "outside my lens" not in agreed   # a lens declining to check is not a check
assert "\n" not in agreed and "...." not in agreed and "@" not in agreed, agreed
# A smaller cap keeps whole items (in section order) instead of cutting one mid-word.
small = bs.format_accord_summary(REAL, max_chars=400)
assert len(small) <= 400 and small.startswith("Objective:") and small.endswith(".") and "..." not in small[-4:-1], small
assert bs.format_accord_summary(None) is None and bs.format_accord_summary({"value": {}}) is None

b, calls = make_bridge(accord_done_after=10**6, timeout=20)   # never finishes -> still concord
b.trigger_mycelium(TOPIC)
assert calls == ["accord", "concord"], calls
assert "Agreed framing" not in bridge_asks["concord"]

b, calls = make_bridge(accord_done_after=1, enabled=False)
b.trigger_mycelium(TOPIC)
assert calls == ["concord"], calls
assert bs.MyceliumClient.memory_slug("work/nyu-x") == "nyu-x" and bs.MyceliumClient.memory_slug("nyu-x") == "nyu-x"
print("OK")
