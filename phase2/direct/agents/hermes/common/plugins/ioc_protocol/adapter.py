"""Hermes side of the ioc_protocol plugin: bus in, Hermes agent as the model, bus out.

ACCORD requests addressed to this agent go to accord.answer; CONCORD documents go to concord.ConcordParticipant.
The bridge's `[scope-session: <id>]` / `[scope-session-end: <id>]` lines are taken off the stream here and never
reach either protocol; while a session is open its marker is appended to each prompt (scope.py, for SCOPE tracing).

Each prompt is one Hermes turn: the turn's answer is its last message holding a JSON object, else its last text,
so a mid-turn status send is never mistaken for the answer and a reply can never land on a later prompt.
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

import aiohttp
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, MessageEvent, MessageType, SendResult

from . import accord, scope, talk
from .concord import ConcordParticipant, default_script_path, looks_like_concord
from .replies import extract_json

logger = logging.getLogger(__name__)

PLATFORM_NAME = "ioc-protocol"


def agent_skill(skills_dir: str) -> Optional[str]:
    """The name of this agent's own skill (bridge/simulator/personas/persona_service.py writes it), or None if it has none. An agent
    that has one but cannot load it must not run: Hermes would only log a warning, and the agent would answer without it."""
    names = sorted(p.name for p in Path(skills_dir).iterdir() if p.is_dir()) if Path(skills_dir).exists() else []
    if not names:
        return None
    if len(names) > 1:
        raise RuntimeError(f"{skills_dir} must hold one skill, not {', '.join(names)}")
    from tools.skills_tool import skill_view
    loaded = json.loads(skill_view(names[0]))
    if not loaded.get("success"):
        raise RuntimeError(f"Hermes cannot load {skills_dir}/{names[0]}: {loaded.get('error')}")
    return names[0]


def add_skill(event: MessageEvent, skill: str, chat_id: str) -> None:
    """Put the skill before the event's text, with the function Hermes uses for `MessageEvent.auto_skill`. Setting
    auto_skill is not enough: Hermes 1.0.4 has already opened the conversation when a plugin's first message is run
    (gateway/session_authority.py, _reserve_route), so it does not count as new and gets no skill."""
    from gateway.run_turn_prepare import GatewayTurnPrepareMixin
    prompt = event.text
    GatewayTurnPrepareMixin._hmwa_auto_load_skills(None, event, skill, chat_id, chat_id)
    if event.text == prompt:                               # Hermes only logs a warning
        raise RuntimeError(f"Hermes did not load the skill {skill} into {chat_id}")


class _Turn:
    """One prompt's Hermes turn: the messages Hermes sent in it, and the future its answer resolves."""

    def __init__(self, chat_id: str, fut: asyncio.Future) -> None:
        self.chat_id, self.fut = chat_id, fut
        self.replies: list[str] = []
        self.abandoned = False                         # the ask timed out; the turn is still running

    def answer(self) -> str:
        """The turn's last message that holds a JSON object, else its last non-empty message, else ""."""
        for text in reversed(self.replies):
            if extract_json(text) is not None:
                return text
        return next((t for t in reversed(self.replies) if t.strip()), "")


class IocProtocolAdapter(BasePlatformAdapter):
    name = PLATFORM_NAME

    def __init__(self, config: PlatformConfig) -> None:
        super().__init__(config, Platform(PLATFORM_NAME))
        extra: Dict[str, Any] = dict(config.extra or {})
        self._bus_url = str(extra.get("bus_url") or "").rstrip("/")
        self._me = str(extra.get("agent") or "")
        self._store_dir = str(extra.get("store_dir") or "/opt/data/concord")
        self._ask_timeout = float(extra.get("ask_timeout") or 240)
        self._skills_dir = str(extra.get("skills_dir") or "")
        self._skill: Optional[str] = None                  # given to every new conversation (see agent_skill)
        # shortcut: in memory, so an agent restarted during a run gets its skill a second time; harmless
        self._skilled: set[str] = set()                    # chat_ids whose conversation has the skill
        self._http: Optional[aiohttp.ClientSession] = None
        self._concord: Optional[ConcordParticipant] = None
        self._tasks: list[asyncio.Task] = []
        self._accord_tasks: set[asyncio.Task] = set()      # ACCORD answers in progress
        self._talker: Optional[talk.Talker] = None         # the free conversation this agent is in (talk.py)
        self._turns: Dict[str, _Turn] = {}                 # prompt message_id -> its turn, until Hermes completes it
        self._active: Dict[str, str] = {}                  # chat_id -> message_id of the turn Hermes is running there
        self._ask_lock = asyncio.Lock()                    # one model turn at a time
        self._scope_marker: Optional[str] = None           # SCOPE session of the run in progress (see scope.py)

    # ------------------------------------------------------------------ lifecycle

    async def connect(self, *args, **kwargs) -> bool:
        if not self._bus_url or not self._me:
            self._set_fatal_error("bad_config", f"platforms.{PLATFORM_NAME}.extra needs bus_url and agent", retryable=False)
            return False
        try:
            self._skill = agent_skill(self._skills_dir) if self._skills_dir else None
        except Exception as exc:  # noqa: BLE001 - whatever the cause, never run without the skill
            self._set_fatal_error("bad_skill", str(exc), retryable=False)
            return False
        logger.info("%s: %s skill: %s", PLATFORM_NAME, self._me, self._skill or "none")
        self._http = aiohttp.ClientSession()
        self._concord = ConcordParticipant(
            self._me, broadcast=self._post, ask=self._ask,
            script_path=default_script_path(), state_dir=self._store_dir)
        self._tasks = [asyncio.create_task(self._subscribe(), name="ioc-bus-sse")]
        self._mark_connected()
        logger.info("%s: %s connected to %s", PLATFORM_NAME, self._me, self._bus_url)
        return True

    async def disconnect(self) -> None:
        tasks = [*self._tasks, *self._accord_tasks]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._accord_tasks.clear()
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
        assert self._http is not None
        # Start at the bus's current end: a restarted agent must not replay old runs (CONCORD's stored state
        # and resend mechanism cover a run that was in progress).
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
                                await self._on_bus_message(msg["text"], msg.get("from"))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reconnect; the protocol's timers cover any gap
                logger.warning("%s: bus stream error (%s); reconnecting", PLATFORM_NAME, exc)
                await asyncio.sleep(2)

    async def _on_bus_message(self, text: str, sender: Optional[str]) -> None:
        """Route one bus message: an ACCORD request addressed to this agent is answered in the background (the
        initiator waits for every agent, so one slow answer must not hold up the stream); a message carrying a
        CONCORD document goes to the CONCORD participant; a message of the forum (bridge/conversation.py) goes to the
        free conversation; anything else is not for this agent."""
        forum = talk.forum_message(text) if sender == "forum" else None
        if forum is not None:
            if forum["forum"] == 0:                            # the post: a new conversation
                self._talker = talk.Talker(self._me, forum["run"], ask=self._ask, post=self._post)
            if self._talker is not None:
                self._talker.on_forum(forum)
            return
        req = accord.parse_request(text, self._me)
        if req is not None:
            task = asyncio.create_task(accord.answer(self._me, *req, ask=self._ask, broadcast=self._post))
            self._accord_tasks.add(task)
            task.add_done_callback(self._accord_tasks.discard)
        elif looks_like_concord(text) and self._concord is not None:
            await self._concord.on_message(text, sender or "")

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
        """Give `prompt` to the Hermes agent in the conversation of this run and return its reply text: the answer
        of the turn this prompt starts (see the module docstring), or "" if that turn does not finish in time."""
        chat_id = f"ioc:{run_id}:{self._me}"
        async with self._ask_lock:
            msg_id = str(uuid.uuid4())
            turn = _Turn(chat_id, asyncio.get_running_loop().create_future())
            self._turns[msg_id] = turn
            try:
                source = self.build_source(chat_id=chat_id, chat_name=f"ioc/{run_id[:8]}", chat_type="group",
                                           user_id="ioc-initiator", user_name="ioc-initiator",
                                           message_id=str(uuid.uuid4()))
                event = MessageEvent(text=scope.tag(prompt, self._scope_marker), message_type=MessageType.TEXT, source=source,
                                     raw_message=None, message_id=msg_id)
                if self._skill and chat_id not in self._skilled:
                    add_skill(event, self._skill, chat_id)
                    self._skilled.add(chat_id)
                await self.handle_message(event)
                try:
                    return await asyncio.wait_for(asyncio.shield(turn.fut), timeout=self._ask_timeout)
                except asyncio.TimeoutError:
                    logger.warning("ioc-protocol: no model answer within %ss", self._ask_timeout)
                    return ""
            finally:
                # A turn still running keeps its record until Hermes completes it, so what it still sends stays with it.
                if turn.fut.done():
                    self._turns.pop(msg_id, None)
                else:
                    turn.abandoned = True

    async def on_processing_start(self, event: MessageEvent) -> None:
        await super().on_processing_start(event)
        turn = self._turns.get(event.message_id)
        if turn is not None:
            self._active[turn.chat_id] = event.message_id

    async def on_processing_complete(self, event: MessageEvent, outcome: Any) -> None:
        await super().on_processing_complete(event, outcome)
        turn = self._turns.get(event.message_id)
        if turn is None:
            return
        if self._active.get(turn.chat_id) == event.message_id:
            del self._active[turn.chat_id]
        if not turn.fut.done():
            turn.fut.set_result(turn.answer())
        if turn.abandoned:
            self._turns.pop(event.message_id, None)
            logger.info("ioc-protocol: a turn that had timed out finished; its reply was dropped")

    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None,
                   metadata: Optional[Dict[str, Any]] = None) -> SendResult:
        """Hermes delivers what the agent says here: kept with the turn Hermes is running in this chat."""
        turn = self._turns.get(self._active.get(chat_id, ""))
        if turn is None:
            logger.info("ioc-protocol: dropped a message sent outside any prompt's turn: %r", content[:160])
        elif (metadata or {}).get("_interim_send"):
            logger.info("ioc-protocol: ignored a mid-turn status message: %r", content[:160])
        else:
            if extract_json(content) is None and content.strip():
                logger.info("ioc-protocol: a message without JSON in the turn: %r", content[:160])
            turn.replies.append(content)
        return SendResult(success=True, message_id=str(uuid.uuid4()))

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        return {"name": chat_id, "type": "group"}
