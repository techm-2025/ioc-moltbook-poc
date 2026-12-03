"""The bus's storage and fan-out, with no web framework (so it can be tested with the standard library only).

Messages are opaque text. `publish` assigns a sequence number, appends to a bounded in-memory deque and an
optional JSONL log, and wakes every waiter; `since`/`wait_after` read from a cursor.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from collections import deque
from typing import Deque, Dict, List

MAX_MESSAGES = int(os.getenv("BUS_MAX_MESSAGES", "20000"))


class Bus:
    def __init__(self, log_path: str = "", max_messages: int = MAX_MESSAGES) -> None:
        self._messages: Deque[Dict] = deque(maxlen=max_messages)
        self._seq = 0
        self._cond = asyncio.Condition()
        self._log_path = log_path
        if log_path and os.path.exists(log_path):
            with open(log_path, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    self._messages.append(msg)
                    self._seq = max(self._seq, int(msg["seq"]))

    @property
    def last(self) -> int:
        return self._seq

    async def publish(self, sender: str, text: str) -> int:
        async with self._cond:
            self._seq += 1
            msg = {"seq": self._seq, "from": sender, "text": text, "ts": time.time()}
            self._messages.append(msg)
            if self._log_path:
                with open(self._log_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(msg, ensure_ascii=False) + "\n")
            self._cond.notify_all()
            return self._seq

    def since(self, after: int, limit: int = 500) -> List[Dict]:
        out = [m for m in self._messages if m["seq"] > after]
        return out[:limit]

    async def wait_after(self, after: int, timeout: float) -> List[Dict]:
        async with self._cond:
            if self._seq <= after:
                try:
                    await asyncio.wait_for(self._cond.wait_for(lambda: self._seq > after), timeout)
                except asyncio.TimeoutError:
                    return []
        return self.since(after)
