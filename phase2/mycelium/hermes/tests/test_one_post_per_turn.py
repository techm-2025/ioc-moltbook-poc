#!/usr/bin/env python3
"""Offline test of mycelium/answered.py: the closing text is dropped only after a reply that was really posted.

    python3 hermes/tests/test_one_post_per_turn.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "agents", "common", "plugins", "mycelium"))
import answered as a  # noqa: E402

T, OK, BAD = "work/xhi0za-nyu-or-asu", '{"output": "posted", "exit_code": 0, "error": null}', '{"output": "", "exit_code": 1}'
HEREDOC = f"mycelium respond --room r --handle careermax --task {T} --file - <<'EOF'\nA: 85 - it's $25,000\nEOF"


def turn(n, command, result=OK, session="s1"):
    a.pre_api_request(session_id=session, turn_id=n)
    a.post_tool_call(session_id=session, turn_id=n, tool_name="terminal", args={"command": command}, result=result)
    a.pre_api_request(session_id=session, turn_id=n)   # the call that writes the closing text


assert a.answered_task(HEREDOC) == "xhi0za-nyu-or-asu"
assert a.answered_task(f'mycelium respond "two\nlines" --task {T}') == "xhi0za-nyu-or-asu"
assert a.answered_task(f"mycelium board send {T} hello") == "xhi0za-nyu-or-asu"
assert a.answered_task("mycelium respond --room r hello") == ""
assert a.answered_task("mycelium board") is None and a.answered_task("") is None and a.answered_task("echo mycelium respond") is None

turn("t1", HEREDOC)
assert a.take(T) and not a.take(T)                       # the closing text is dropped, once
turn("t2", HEREDOC, BAD)
assert not a.take(T)                                     # the reply failed: the closing text goes out
turn("t3", "mycelium skill print")
assert not a.take(T)                                     # not a reply
turn("t4", HEREDOC)                                      # answered, no closing text
a.pre_api_request(session_id="s1", turn_id="t5")
assert not a.take(T)                                     # the next turn's text is not lost
turn("t6", HEREDOC)
a.pre_api_request(session_id="s2", turn_id="x")
assert not a.take("work/other-task") and a.take(T)       # other tasks and sessions do not interfere
print("ok")
