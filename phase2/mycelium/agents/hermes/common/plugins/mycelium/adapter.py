# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Mycelium Contributors

"""MyceliumRoomAdapter — hermes-side ``BasePlatformAdapter`` implementation.

Mycelium 3.0.83 replaced the old REST + SSE room API (``/api/rooms/{room}/messages``,
``/api/coordination-sessions``) with a long-poll CLI primitive, ``mycelium await``: one
call blocks (per-request timeout ~45s) until a message addresses this handle, then
returns a self-describing JSON "turn" — a ``digest`` string that already says why the
agent woke, what it should do, and the exact ``mycelium respond`` command to answer with
(see Mycelium's own "Bring Your Own Harness" guide, ``mycelium docs guides
bring-your-own-harness``). There is no over-the-wire protocol for us to track here: the
CLI (baked into the image by ``agents/Dockerfile``) is the only thing that has to agree
with the backend's wire format, so this adapter shells out to it for every call instead
of hand-rolling HTTP/SSE against endpoints that break on the backend's next release.

Owns the side-effecting half of the plugin:
  - ``connect()`` — spawn one ``_await_loop`` task per configured room+handle pair.
  - ``disconnect()`` — cancel every loop task.
  - ``send()`` — shell out to ``mycelium respond`` with the model's reply, routed into
    the task's thread when the inbound turn named one (``metadata["task"]``), into the
    room otherwise. Dropped when the model already ran ``mycelium respond`` in this turn (answered.py).
  - ``_await_loop`` — inbound delivery: repeatedly run ``mycelium await --json``,
    translate each returned turn's ``digest`` into a hermes ``MessageEvent``.

Negotiation itself (``mycelium board coordinate ... conductor "concord ..."``), board
work (``board claim`` / ``resolve``), and plain replies are all things the *model* does
by running ``mycelium`` commands directly via its own terminal tool, exactly as the
room's skill (``mycelium skill print``, installed as skills/mycelium/SKILL.md) tells it
to — this adapter only has to get each wake in front of the model and the model's own
chat-style replies back out. It does not parse or route by message "type": every wake
reason (a mention, a board assignment, a conductor turn, a person's answer to an
``ask``) arrives as the same uniform ``digest`` text, by design.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, NamedTuple

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
)

try:  # loaded as the `mycelium` plugin package by Hermes, or as a plain module by the tests
    from . import answered, scope
except ImportError:  # pragma: no cover
    import answered  # type: ignore[no-redef]
    import scope  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

PLATFORM_NAME = "mycelium-room"

# await exit codes (see `mycelium docs guides bring-your-own-harness`):
#   0 = a turn was handed over; 1 = nothing arrived / retryable error; 3 = hub refused
#   this member (needs a fresh join code — nothing this adapter can self-heal).
_AWAIT_OK = 0
_AWAIT_REFUSED = 3
_RETRY_DELAY_S = 2.0
_SCOPE_LOOKUP_TIMEOUT_S = 10.0
_REFUSED_BACKOFF_S = 60.0
_AWAIT_TIMEOUT_S = 50  # a few seconds above the CLI's own ~45s per-request long-poll


class RoomHandle(NamedTuple):
    """One Mycelium room+handle pair this adapter keeps a resident `await` loop for."""

    room: str
    handle: str


class MyceliumRoomAdapter(BasePlatformAdapter):
    """Hermes platform adapter that surfaces Mycelium rooms as chats."""

    name = PLATFORM_NAME

    def __init__(self, config: PlatformConfig) -> None:
        super().__init__(config, Platform(PLATFORM_NAME))
        extra: dict[str, Any] = dict(config.extra or {})
        self._handle: str = str(extra.get("handle") or "").strip()
        self._rooms: list[RoomHandle] = list(self._coerce_rooms(extra.get("rooms")))
        self._loop_tasks: list[asyncio.Task] = []

    # ── config coercion ─────────────────────────────────────────────────────

    def _coerce_rooms(self, raw: Any) -> list[RoomHandle]:
        """Each entry is ``{"room": "<name>", "handle": "<override, optional>"}``.
        A bare list of room-name strings is also accepted, using the adapter's
        top-level ``handle``."""
        if not isinstance(raw, list):
            return []
        out: list[RoomHandle] = []
        for entry in raw:
            if isinstance(entry, str) and entry:
                room, handle = entry, self._handle
            elif isinstance(entry, dict):
                room = str(entry.get("room") or "")
                handle = str(entry.get("handle") or self._handle)
            else:
                continue
            if room and handle:
                out.append(RoomHandle(room=room, handle=handle))
            else:
                logger.debug("mycelium-room: skipping room entry with no room/handle: %r", entry)
        return out

    # ── lifecycle ───────────────────────────────────────────────────────────

    async def connect(self, *args, **kwargs) -> bool:
        if not self._rooms:
            logger.warning(
                "mycelium-room: no rooms configured — adapter is idle until "
                "platforms.mycelium-room.extra.rooms is populated"
            )
        for rh in self._rooms:
            task = asyncio.create_task(self._await_loop(rh), name=f"mycelium-room:{rh.room}:{rh.handle}")
            self._loop_tasks.append(task)
        self._mark_connected()
        logger.info("mycelium-room: connected — awaiting on %d room(s)", len(self._rooms))
        return True

    async def disconnect(self) -> None:
        for task in self._loop_tasks:
            task.cancel()
        if self._loop_tasks:
            await asyncio.gather(*self._loop_tasks, return_exceptions=True)
        self._loop_tasks.clear()
        self._mark_disconnected()
        logger.info("mycelium-room: disconnected")

    # ── inbound: one resident `mycelium await` loop per room+handle ─────────

    async def _await_loop(self, rh: RoomHandle) -> None:
        while True:
            try:
                proc = await asyncio.create_subprocess_exec(
                    "mycelium", "await",
                    "--room", rh.room, "--handle", rh.handle,
                    "--timeout", str(_AWAIT_TIMEOUT_S), "--json",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, stderr = await proc.communicate()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("mycelium-room: failed to spawn `mycelium await` for %s/%s", rh.room, rh.handle)
                await asyncio.sleep(_RETRY_DELAY_S)
                continue

            code = proc.returncode
            if code == _AWAIT_OK:
                try:
                    turn = json.loads(stdout.decode(errors="replace") or "{}")
                except json.JSONDecodeError:
                    logger.warning("mycelium-room: `await` printed non-JSON turn for %s/%s", rh.room, rh.handle)
                    continue
                await self._dispatch(rh, turn)
                continue

            if code == _AWAIT_REFUSED:
                logger.error(
                    "mycelium-room: hub refused member %s in room %s (needs a fresh join code): %s",
                    rh.handle, rh.room, stderr.decode(errors="replace").strip(),
                )
                await asyncio.sleep(_REFUSED_BACKOFF_S)
                continue

            # code 1: nothing arrived within --timeout, or a retryable error. Either way,
            # just await again — this is the normal idle case, not a failure.
            err = stderr.decode(errors="replace").strip()
            if err:
                logger.debug("mycelium-room: await (%s/%s) exit %s: %s", rh.room, rh.handle, code, err)

    async def _dispatch(self, rh: RoomHandle, turn: dict[str, Any]) -> None:
        """Translate one `mycelium await` turn into a hermes MessageEvent.

        Every wake — a mention, a board assignment, a conductor negotiation turn, a
        person's answer to an `ask` — arrives as the same shape: a self-describing
        `digest` the model reads as its next message, verbatim, per "Bring Your Own
        Harness". `task` (when present) is where a reply belongs and is threaded
        through on chat_id so `send()` can route the model's reply back to the same
        place without re-parsing the digest.
        """
        digest = str(turn.get("digest") or turn.get("prompt") or "").strip()
        if not digest:
            logger.debug("mycelium-room: empty turn for %s/%s, skipping: %r", rh.room, rh.handle, turn)
            return
        task = str(turn.get("task") or "")
        if task and scope.wanted():
            digest = scope.tag(digest, await self._scope_marker(rh.room, task))
        sender = str(turn.get("sender") or "")
        message_id = str(turn.get("message_id") or "")
        # chat_id carries room+handle+task so send() can reply to the right place without
        # re-deriving it; hermes keys one session per distinct chat_id, which is what we
        # want here too — a negotiation turn in a different task is a different thread.
        chat_id = f"{rh.room}:{rh.handle}:{task}"
        source = self.build_source(
            chat_id=chat_id,
            chat_name=f"{rh.room}/{rh.handle}" + (f" ({task})" if task else ""),
            chat_type="group",
            user_id=sender or rh.room,
            user_name=sender or rh.room,
            message_id=message_id,
        )
        event = MessageEvent(
            text=digest,
            message_type=MessageType.TEXT,
            source=source,
            raw_message=turn,
            message_id=message_id,
        )
        await self.handle_message(event)

    async def _scope_marker(self, room: str, task: str) -> str | None:
        """The bridge's SCOPE marker for `task` (room memory `scope/<slug>`, see scope.py), or None. Best effort:
        a missing key (tracing off, an older bridge) or a CLI error leaves the prompt as it is."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "mycelium", "memory", "get", scope.memory_key(task), "--room", room, "--json",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=_SCOPE_LOOKUP_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 — tracing must never block a turn
            logger.debug("mycelium-room: SCOPE marker lookup for %s failed: %s", task, exc)
            return None
        if proc.returncode != 0:
            return None
        return scope.find_marker(stdout.decode(errors="replace"))

    # ── outbound: the model's chat reply → `mycelium respond` ───────────────

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: str | None = None,  # noqa: ARG002 — mycelium has no reply-to threading beyond --task
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        """Post *content* as this chat's handle's reply, via `mycelium respond`.

        chat_id is `<room>:<handle>:<task>` (task may be empty — see `_dispatch`).
        `--task` is omitted when empty, which lands the reply in the room instead of
        a thread, matching how the inbound turn was addressed.
        """
        parts = chat_id.split(":", 2)
        if len(parts) < 2:
            return SendResult(success=False, error=f"mycelium-room: malformed chat_id {chat_id!r}")
        room, handle = parts[0], parts[1]
        task = parts[2] if len(parts) > 2 else ""
        if answered.take(task):
            logger.info("mycelium-room: %s already answered %s this turn; closing text not posted", handle, task or room)
            return SendResult(success=True, message_id=None)

        cmd = ["mycelium", "respond", "--room", room, "--handle", handle, "--body", content]
        if task:
            cmd += ["--task", task]

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
        except Exception as exc:  # noqa: BLE001 — surfaced as a retryable send failure
            return SendResult(success=False, error=f"mycelium respond failed to start: {exc}", retryable=True)

        if proc.returncode != 0:
            err = stderr.decode(errors="replace").strip() or stdout.decode(errors="replace").strip()
            return SendResult(success=False, error=f"mycelium respond failed: {err}", retryable=True)

        message_id = None
        try:
            parsed = json.loads(stdout.decode(errors="replace") or "{}")
            message_id = parsed.get("message_id") or parsed.get("id")
        except json.JSONDecodeError:
            pass
        return SendResult(success=True, message_id=str(message_id) if message_id else None)

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        chat_type = "task" if chat_id.count(":") > 1 and chat_id.rpartition(":")[2] else "group"
        return {"name": chat_id, "type": chat_type}
