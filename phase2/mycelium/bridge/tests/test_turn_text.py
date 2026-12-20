#!/usr/bin/env python3
"""Offline test: turn_text.py has two identical copies (bridge, agents' scope_observe plugin), strips SCOPE markers
from what SCOPE's Conversation tab shows, leaves the conductor's plain text readable, and renders JSON replies.

    docker compose run --rm -T --no-deps --entrypoint python bridge tests/test_turn_text.py
"""
import filecmp
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import turn_text as T  # noqa: E402

PLUGIN_COPY = os.path.join(HERE, "..", "..", "hermes", "agents", "common", "plugins", "scope_observe", "turn_text.py")
MARKER = "[scope-session: app_123 trace=3618bde98923331540ed97d1c3bdc930 parent=dad182d100c7fb31 post=abc-1]"
FAILS = []


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + ("" if ok else f"\n      {detail}"))
    if not ok:
        FAILS.append(name)


if os.path.exists(PLUGIN_COPY):   # inside the bridge image only the bridge copy exists
    check("the bridge and plugin copies are identical", filecmp.cmp(os.path.join(HERE, "..", "turn_text.py"),
                                                                     PLUGIN_COPY, shallow=False))

wake = "│ concord · score · turn 3 of 7 · financeguard\nRate each option from your own lens.\n\n" + MARKER
out = T.request_text(wake)
check("marker line removed from a wake", "scope-session" not in out, out)
check("the conductor's text kept", "Rate each option from your own lens." in out and "concord · score" in out, out)

reply = '{"scores": [{"id": "opt-a", "raw": 70, "reasoning": "cheaper"}, {"id": "opt-b", "raw": 40}]}'
out = T.reply_text(reply)
check("a JSON reply is rendered as lines", out.startswith("Ratings:") and "- opt-a: 70/100 — cheaper" in out, out)
check("plain prose reply unchanged", T.reply_text("I prefer option A.") == "I prefer option A.")
check("non-string input does not raise", isinstance(T.reply_text({"a": 1}), str))

print("ok" if not FAILS else f"{len(FAILS)} failed")
sys.exit(1 if FAILS else 0)
