"""A free conversation in a forum thread, without ACCORD and CONCORD. The agent sees each comment when it is published, and decides
itself whether and whom to answer. No Hermes imports.

The forum (bridge/conversation.py) publishes {"forum": number, "run", "by": agent id, "author", "reply_to", "text"}, the post as
number 0, and ends with {"forum": "closed", "run"}. An agent answers with {"run", "comment", "reply_to", "seen"} or
{"run", "pass": true, "seen"}: `seen` is the newest comment it had read. Its own comment counts only once the forum has published it."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional

try:
    from .replies import extract_json
except ImportError:  # flat import in tests
    from replies import extract_json  # type: ignore

logger = logging.getLogger("ioc_protocol.talk")
TASK = ('Write your next comment if you want to answer someone, or pass if you have nothing to add right now. Answer with ONE JSON object: '
        '{"reply_to": <number of the post or comment you answer>, "comment": "<your comment>"} or {"pass": true}')


def forum_message(text: str) -> Optional[Dict[str, Any]]:
    try:
        d = json.loads(text)
    except ValueError:
        return None
    return d if isinstance(d, dict) and "forum" in d else None


def show(d: Dict[str, Any], me: str) -> str:
    n, mine = d["forum"], d["by"] == me
    if n == 0:
        return f"[0] Original Post (@{d['author']}{', you' if mine else ''}):\n{d['text']}"
    if mine:
        return f"[{n}] is your own comment, now published."
    return f"[{n}] @{d['author']}, replying to [{d['reply_to']}]:\n{d['text']}"


class Talker:
    """One agent in one conversation. `run` is also the name of its Hermes conversation, so nothing is remembered from an earlier run."""

    def __init__(self, me: str, run: str, ask: Callable[[str, str], Awaitable[str]], post: Callable[[str], Awaitable[None]]) -> None:
        self.me, self.run, self.ask, self.post = me, run, ask, post
        self.unread: List[Dict[str, Any]] = []
        self.task: Optional[asyncio.Task] = None
        self.closed = False

    def on_forum(self, d: Dict[str, Any]) -> None:
        if d["run"] != self.run:
            return
        if d["forum"] == "closed":
            self.closed = True
            return
        self.unread.append(d)
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._talk())

    async def _say(self, **answer: Any) -> None:
        await self.post(json.dumps({"run": self.run, **answer}, ensure_ascii=False))

    async def _talk(self) -> None:
        """Comments that arrive while the agent writes are read right afterwards. Only another one's words need an answer."""
        while not self.closed and any(d["by"] != self.me for d in self.unread):
            new, self.unread = self.unread, []
            seen = new[-1]["forum"]
            prompt = "New in the thread:\n\n" + "\n\n".join(show(d, self.me) for d in new) + "\n\n" + TASK
            for _ in range(2):
                a = extract_json(await self.ask(prompt, self.run))
                if a and a.get("pass") is True:
                    await self._say(**{"pass": True}, seen=seen)
                    break
                if a and isinstance(a.get("comment"), str) and a["comment"].strip() and type(a.get("reply_to")) is int and 0 <= a["reply_to"] <= seen:
                    await self._say(comment=a["comment"].strip(), reply_to=a["reply_to"], seen=seen)
                    break
                prompt = "Your answer was not in the right form, so nothing was published. " + TASK
            else:
                logger.error("%s: no usable answer", self.me)
                await self._say(error="no usable answer", seen=seen)
