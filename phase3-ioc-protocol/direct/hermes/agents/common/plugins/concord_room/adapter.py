"""Hermes side of the concord_room plugin: bus in, Hermes agent as the model, bus out.

    bus (SSE) --> ReceiverNode.on_message --> concord-receiver 0.2 script --> prompt --> Hermes (handle_message)
    bus (POST) <-- node broadcast                                                      <-- Hermes reply (send())

The bridge's `[scope-session: <id>]` / `[scope-session-end: <id>]` lines are taken off the stream here and never
reach the node; while a session is open its marker is appended to each prompt (scope.py, for SCOPE tracing).

Only the gateway glue lives here. `send()` is how Hermes hands back the agent's reply, so it resolves the
future of the pending task. A reply that has no JSON object in it (progress notes, tool chatter) is ignored
rather than treated as the answer; if the agent never answers, the ask times out and the node retries.

Config (platforms.concord-room.extra in config.yaml):
    bus_url:   http://bus:8080
    agent:     careermax                 # this agent's CONCORD id ([A-Za-z0-9_-], <= 64)
    store_dir: /opt/data/concord         # node state, so a restart resumes a run
    ask_timeout: 240                     # seconds to wait for one model answer
    non_json_grace: 8                    # a reply without JSON is handed to the node (to be refused) after this long
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any, Dict, Optional

import aiohttp
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, MessageEvent, MessageType, SendResult

from . import scope
from .node import extract_json
from .receiver02 import ReceiverNode, default_script_path

logger = logging.getLogger(__name__)

PLATFORM_NAME = "concord-room"


class ConcordRoomAdapter(BasePlatformAdapter):
    name = PLATFORM_NAME

    def __init__(self, config: PlatformConfig) -> None:
        super().__init__(config, Platform(PLATFORM_NAME))
        extra: Dict[str, Any] = dict(config.extra or {})
        self._bus_url = str(extra.get("bus_url") or "").rstrip("/")
        self._me = str(extra.get("agent") or "")
        self._store_dir = str(extra.get("store_dir") or "/opt/data/concord")
        self._ask_timeout = float(extra.get("ask_timeout") or 240)
        self._grace = float(extra.get("non_json_grace") or 8)   # seconds a non-JSON reply waits for a JSON one
        self._http: Optional[aiohttp.ClientSession] = None
        self._node: Optional[ReceiverNode] = None
        self._tasks: list[asyncio.Task] = []
        self._pending: Dict[str, asyncio.Future] = {}      # chat_id -> future for the reply being awaited
        self._ask_lock = asyncio.Lock()                    # one model turn at a time
        self._scope_marker: Optional[str] = None           # SCOPE session of the run in progress (see scope.py)

    # ------------------------------------------------------------------ lifecycle

    async def connect(self, *args, **kwargs) -> bool:
        if not self._bus_url or not self._me:
            self._set_fatal_error("bad_config", "platforms.concord-room.extra needs bus_url and agent", retryable=False)
            return False
        self._http = aiohttp.ClientSession()
        self._node = ReceiverNode(
            self._me, broadcast=self._post, ask=self._ask,
            script_path=default_script_path(), state_dir=self._store_dir)
        self._tasks = [
            asyncio.create_task(self._node.run_forever(), name="concord-node"),
            asyncio.create_task(self._subscribe(), name="concord-bus-sse"),
        ]
        self._mark_connected()
        logger.info("concord-room: %s connected to %s", self._me, self._bus_url)
        return True

    async def disconnect(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        if self._http is not None:
            await self._http.close()
            self._http = None
        self._mark_disconnected()

    # ------------------------------------------------------------------ bus

    async def _post(self, text: str) -> None:
        assert self._http is not None
        async with self._http.post(f"{self._bus_url}/messages", json={"from": self._me, "text": text},
                                   timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"bus POST failed: HTTP {resp.status}")

    async def _subscribe(self) -> None:
        """Read the bus forever, resuming after the last seen sequence number."""
        assert self._http is not None and self._node is not None
        # Start at the current end of the bus: a restarted agent must not replay old runs. The node's own
        # stored state (FileStore) and the protocol's resend mechanism cover a run that was in progress.
        last = await self._current_last()
        while True:
            try:
                async with self._http.get(f"{self._bus_url}/stream", params={"after": last},
                                          timeout=aiohttp.ClientTimeout(total=None, sock_read=60)) as resp:
                    resp.raise_for_status()
                    data_lines: list[str] = []
                    async for raw in resp.content:
                        line = raw.decode("utf-8", "replace").rstrip("\r\n")
                        if line.startswith("data:"):
                            data_lines.append(line[5:].lstrip())
                        elif line == "" and data_lines:
                            msg = json.loads("\n".join(data_lines))
                            data_lines = []
                            last = max(last, int(msg["seq"]))
                            is_marker, self._scope_marker = scope.update(msg.get("text"), self._scope_marker)
                            if not is_marker and msg.get("from") != self._me:
                                await self._node.on_message(msg["text"], msg.get("from"))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reconnect; the protocol's timers cover any gap
                logger.warning("concord-room: bus stream error (%s); reconnecting", exc)
                await asyncio.sleep(2)

    async def _current_last(self) -> int:
        assert self._http is not None
        while True:
            try:
                async with self._http.get(f"{self._bus_url}/health", timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    return int((await resp.json()).get("last", 0))
            except Exception:  # noqa: BLE001
                await asyncio.sleep(2)

    # ------------------------------------------------------------------ model

    async def _ask(self, prompt: str, run_id: str) -> str:
        """Give `prompt` to the Hermes agent in the conversation of this run and return its reply text."""
        chat_id = f"concord:{run_id}:{self._me}"
        async with self._ask_lock:
            fut: asyncio.Future = asyncio.get_running_loop().create_future()
            self._pending[chat_id] = fut
            try:
                source = self.build_source(chat_id=chat_id, chat_name=f"concord/{run_id[:8]}", chat_type="group",
                                           user_id="concord-initiator", user_name="concord-initiator",
                                           message_id=str(uuid.uuid4()))
                event = MessageEvent(text=scope.tag(prompt, self._scope_marker), message_type=MessageType.TEXT, source=source,
                                     raw_message=None, message_id=str(uuid.uuid4()))
                await self.handle_message(event)
                try:
                    return await asyncio.wait_for(fut, timeout=self._ask_timeout)
                except asyncio.TimeoutError:
                    logger.warning("concord-room: no model answer within %ss", self._ask_timeout)
                    return ""
            finally:
                self._pending.pop(chat_id, None)

    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None,
                   metadata: Optional[Dict[str, Any]] = None) -> SendResult:
        """Hermes delivers the agent's reply here. Only a reply with a JSON object answers the pending task."""
        fut = self._pending.get(chat_id)
        if fut is not None and not fut.done():
            if extract_json(content) is not None:
                fut.set_result(content)
            elif content.strip():
                # No JSON: usually progress chatter, but also what Hermes returns when the model's stream was cut
                # (e.g. "runaway repetition loop"). Give a real answer a few seconds to follow, then hand this over
                # so the node refuses it and re-asks now instead of waiting out `ask_timeout`.
                asyncio.get_running_loop().call_later(
                    self._grace, lambda f=fut, c=content: f.done() or f.set_result(c))
        return SendResult(success=True, message_id=str(uuid.uuid4()))

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        return {"name": chat_id, "type": "group"}
