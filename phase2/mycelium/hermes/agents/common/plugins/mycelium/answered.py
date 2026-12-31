"""One post per turn (stdlib only).

The agent answers a wake by running `mycelium respond` itself, then ends its turn, and Hermes hands its closing text
("I posted my reply...") to the adapter's send(). Posting that too gave the conductor a second message, which it took as the
answer to its next step. These hooks remember which task the agent answered in the current turn, so send() can drop it.
"""
from __future__ import annotations

import json
import re
import shlex
from typing import Any, Dict, Optional, Tuple

_ANSWERED: Dict[str, Tuple[str, str]] = {}   # task slug -> (Hermes session id, turn id) that answered it


def slug(task: str) -> str:
    return task.strip().rsplit("/", 1)[-1]


def answered_task(command: str) -> Optional[str]:
    """The task slug `command` replies to ("" for the room itself), or None when it is not a reply."""
    line = command.strip().split("\n", 1)[0].split("<<", 1)[0]   # the options, not a heredoc's text
    try:
        words = shlex.split(line)
    except ValueError:   # an unclosed quote: the reply text goes on over several lines
        words = line.split()
    if words[:3] == ["mycelium", "board", "send"]:
        return slug(words[3]) if len(words) > 3 else None
    if words[:2] != ["mycelium", "respond"]:
        return None
    m = re.search(r"--task[= ]+['\"]?([^\s'\"]+)", command)   # may stand after the text
    return slug(m.group(1)) if m else ""


def pre_api_request(**kw: Any) -> None:
    """A new turn of a session forgets what its earlier turns answered."""
    sid, turn = kw.get("session_id") or "", kw.get("turn_id") or ""
    for task, mark in list(_ANSWERED.items()):
        if mark[0] == sid and mark[1] != turn:
            _ANSWERED.pop(task, None)


def post_tool_call(**kw: Any) -> None:
    args = kw.get("args")
    task = answered_task(str(args.get("command") or "")) if isinstance(args, dict) else None
    if task is None:
        return
    try:
        result = kw.get("result")
        ok = (json.loads(result) if isinstance(result, str) else result).get("exit_code") == 0
    except (AttributeError, TypeError, ValueError):
        ok = False
    if ok:   # a failed command posted nothing, so the closing text must still go out
        _ANSWERED[task] = (kw.get("session_id") or "", kw.get("turn_id") or "")


def take(task: str) -> bool:
    """True once if the agent already answered `task` in this turn."""
    return _ANSWERED.pop(slug(task), None) is not None
