"""One CONCORD participant: the protocol node plus the loop that asks a model for the content it owes.

No Hermes imports here, so it can be tested on its own. The mechanics (XML, integrity checks, timers,
resends, errors, the decision engine, the outcome) are all `ioc_concord.agent.Agent`; the model only writes
content (anchors, a seed, ratings with reasoning, a repair), as the library's README prescribes.

    node = ConcordNode("careermax", broadcast=post_to_bus, ask=ask_hermes, store_path="/opt/data/concord/careermax.json")
    await node.on_message(text)      # every message that arrives on the bus (own messages are skipped by the caller)
    await node.run_forever()         # timers (tick) and the work loop; cancel to stop

`ask(prompt, run_id)` returns the model's reply text for one task. `broadcast(text)` sends one message to
every other agent. Both are async callables.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.environ.get("CONCORD_VENDOR_DIR", ""), os.path.join(_HERE, "_vendor")):
    if _p and os.path.isdir(os.path.join(_p, "ioc_concord")) and _p not in sys.path:
        sys.path.insert(0, _p)

from ioc_concord.agent import Agent  # noqa: E402
from ioc_concord.errors import ConcordError, InvalidMessage  # noqa: E402
from ioc_concord.guidance import (  # noqa: E402
    RUN_DESCRIPTION, check_answer, refusal, render_delivery, render_end, run_view, settled,
)
from ioc_concord.store import FileStore  # noqa: E402

try:
    from . import accord  # when loaded as a package (Hermes)
except ImportError:  # pragma: no cover - flat import in tests
    import accord  # type: ignore

logger = logging.getLogger("concord_room.node")

MAX_ATTEMPTS = 3          # refusals in a row before the task is left to the timers
ANSWER_FORMATS = {
    "init-reply": (
        'ANSWER FORMAT: reply with ONE JSON object and nothing else, with exactly these fields:\n'
        '{"raw_reject": <number 0-100>, "raw_ideal": <number 0-100, above raw_reject>, "candidate": "<your proposal>", '
        '"rationale": "<text>", "raw": <number 0-100, your rating of your own proposal>, "reasoning": "<text>"}'),
    "score": (
        'ANSWER FORMAT: rate the DECISION each candidate recommends against YOUR criteria, using the scenario facts; do not '
        'mark a candidate down because its wording or reasons concern other roles. Reply with ONE JSON object and nothing else, '
        'with one entry per candidate listed above:\n'
        '{"scores": [{"id": "<candidate id exactly as printed>", "raw": <number 0-100>, "reasoning": "<text>"}]}'),
    "repair": (
        # The library's repair text lets an agent fall back to its own earlier proposal "if you believe none exists". In practice a
        # model then re-sent the same option on every round, after the others had already rated it below the bar, and the run
        # spent its whole budget on one candidate. Adding loans, conditions or safeguards to that option did not help either: the
        # others rate the decision, so the same decision got the same numbers every round. This rule makes the fallback a last
        # resort and tells the agent to change the decision, not its details.
        'BEFORE YOU FALL BACK: the others rate the DECISION a candidate recommends (which option is chosen), not its details. A '
        'candidate that chooses the same option as one already rated below the bar by another agent (your own earlier proposal '
        'included) is the SAME decision, even with added loans, funding plans, conditions, safeguards, fallbacks or new wording, '
        'and it will get the same ratings again. So:\n'
        '1. Start from the option the other agents rated highest (their ratings of the incumbent and of every candidate).\n'
        '2. Keep that option and add what serves YOUR criteria: a condition, a step or a safeguard within that option.\n'
        '3. Propose that if you would rate it at or above the bar. Rate it honestly from your criteria: with your additions it may '
        'meet them well enough, even if it is not the option you would pick first.\n'
        'Choose an option the others rated below the bar only if you can name a NEW fact, not yet in the run, that changes the very '
        'property they objected to; then state that fact and that property at the start of your rationale. In every case, say in '
        "your rationale which version of the others' preferred option you considered and, if you rejected it, why it fails your "
        'criteria.\n\n'
        'ANSWER FORMAT: reply with ONE JSON object and nothing else, with exactly these fields:\n'
        '{"candidate": "<your proposal>", "rationale": "<text>", "raw": <number 0-100, your rating of it>, "reasoning": "<text>"}'),
}

Broadcast = Callable[[str], Awaitable[None]]
Ask = Callable[[str, str], Awaitable[str]]


def extract_json(text: str) -> Optional[Dict[str, Any]]:
    """The first JSON object in a model reply (it may be wrapped in a code fence or in prose), or None."""
    if not text:
        return None
    dec = json.JSONDecoder()
    i = text.find("{")
    while i != -1:
        try:
            obj, _ = dec.raw_decode(text[i:])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        i = text.find("{", i + 1)
    return None


class ConcordNode:
    def __init__(self, me: str, broadcast: Broadcast, ask: Ask, store_path: Optional[str] = None,
                 clock: Callable[[], float] = time.time, max_attempts: int = MAX_ATTEMPTS) -> None:
        if store_path:
            os.makedirs(os.path.dirname(store_path) or ".", exist_ok=True)
        self.me = me
        self.agent = Agent(me, store=FileStore(store_path) if store_path else None, clock=clock)
        self._broadcast = broadcast
        self._ask = ask
        self._clock = clock
        self._max_attempts = max_attempts
        self._lock = asyncio.Lock()            # guards self.agent
        self._work = asyncio.Event()           # set when there may be a task to write
        self._inbox: List[str] = []            # messages of the others the model has not read yet
        self._briefed: set = set()             # runs whose standing context was already given
        self._ended: set = set()
        self._pending_steps: List[Any] = []
        self._bg: set = set()                  # background ACCORD answers
        self.reports: Dict[str, dict] = {}     # run_id -> report at the end, for tests and logs

    # ------------------------------------------------------------------ input

    async def on_message(self, text: str) -> None:
        req = accord.parse_request(text, self.me)
        if req is not None:                    # an ACCORD phase request addressed to this agent
            task = asyncio.create_task(self._answer_accord(*req))
            self._bg.add(task)
            task.add_done_callback(self._bg.discard)
            return
        async with self._lock:
            step = self.agent.receive(text)
            self._inbox.extend(step.accepted)
            await self._handle(step)
        self._work.set()

    async def _handle(self, step) -> None:
        for text in step.send:
            try:
                await self._broadcast(text)
            except Exception:  # noqa: BLE001 - a lost message is recovered by the protocol's own timers
                logger.exception("%s: broadcast failed", self.me)
        for ev in step.events:
            logger.info("%s: %s %s", self.me, ev.get("event"), {k: v for k, v in ev.items() if k not in ("event", "at")})
        self._note_ends()

    def _note_ends(self) -> None:
        for run_id, run in self.agent.state["runs"].items():
            if run_id in self._ended:
                continue
            rep = self.agent.report(run_id)
            if rep and rep.get("outcome") and rep.get("status") in ("confirmed", "disputed", "aborted", "unverified"):
                self._ended.add(run_id)
                self.reports[run_id] = rep
                logger.info("%s: run %s over: %s", self.me, run_id[:8], render_end(self.me, rep).splitlines()[0])

    # ------------------------------------------------------------------ ACCORD

    async def _answer_accord(self, req_id: str, request: str) -> None:
        """Answer one ACCORD phase request: the model writes the JSON, code adds the delivery line and the envelope."""
        state = re.search(r'state="([^"]+)"', request)
        chat = "accord-" + (state.group(1) if state else req_id)
        prompt = accord.build_prompt(self.me, request)
        for attempt in range(1, self._max_attempts + 1):
            data = extract_json(await self._ask(prompt, chat))
            if data is not None:
                await self._broadcast(accord.wrap_reply(
                    self.me, req_id, accord.build_reply(request, json.dumps(data, ensure_ascii=False))))
                return
            logger.warning("%s: ACCORD %s: no JSON object in the reply (attempt %d/%d)", self.me, req_id, attempt, self._max_attempts)
            prompt = ("refused: your reply had no JSON object. Nothing was sent.\nNEXT: reply with ONE JSON object in the shape "
                      "the handler for this request specifies, and nothing else.\n\n" + accord.build_prompt(self.me, request))
        logger.error("%s: ACCORD %s: gave up; the initiator's timeout will decide", self.me, req_id)

    # ------------------------------------------------------------------ loops

    async def run_forever(self, poll: float = 1.0) -> None:
        await asyncio.gather(self._ticker(poll), self._worker())

    async def _ticker(self, poll: float) -> None:
        while True:
            await asyncio.sleep(poll)
            async with self._lock:
                wake = self.agent.next_wakeup()
                if wake is not None and wake <= self._clock():
                    await self._handle(self.agent.tick())
            self._work.set()

    async def _worker(self) -> None:
        while True:
            await self._work.wait()
            self._work.clear()
            try:
                await self.work_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("%s: work loop error", self.me)

    # ------------------------------------------------------------------ tasks

    async def work_once(self) -> int:
        """Answer every task that is due now, one at a time. Returns how many were answered."""
        done = 0
        while True:
            async with self._lock:
                tasks = self.agent.due()
                if not tasks:
                    return done
                task = tasks[0]
                inbox, self._inbox = self._inbox, []
                prompt = self._first_prompt(task, inbox)
            if not await self._answer(task, prompt):
                return done
            done += 1

    def _first_prompt(self, task: dict, inbox: List[str]) -> str:
        parts = []
        if task["run_id"] not in self._briefed:
            self._briefed.add(task["run_id"])
            parts.append(RUN_DESCRIPTION)
        delivery = render_delivery(inbox)
        if delivery:
            parts.append(delivery)
        parts.append(self.agent.instructions(task))
        parts.append(ANSWER_FORMATS[task["kind"]])
        return "\n\n".join(parts)

    def _anchors(self, run_id: str) -> Optional[dict]:
        try:
            view = run_view(self.agent.state["runs"][run_id], self.me)
            a = view["anchors"]
            return {"raw_reject": float(a["raw_reject"]), "raw_ideal": float(a["raw_ideal"])} if a else None
        except Exception:  # noqa: BLE001
            return None

    async def _answer(self, task: dict, prompt: str) -> bool:
        """Ask the model until an answer is accepted. Returns False if every attempt was refused (the timers decide then)."""
        run_id, kind = task["run_id"], task["kind"]
        last_problem, repeats = None, 0
        for attempt in range(1, self._max_attempts + 1):
            reply = await self._ask(prompt, run_id)
            async with self._lock:
                problem, error = self._try_submit(kind, run_id, reply)
                steps, self._pending_steps = self._pending_steps, []
                for step in steps:
                    await self._handle(step)
            if problem is None:
                return True
            if error is not None and settled(error):
                return True                                  # already answered, or not ours to answer
            repeats = repeats + 1 if problem == last_problem else 1
            last_problem = problem
            logger.warning("%s: %s answer refused (attempt %d/%d): %s", self.me, kind, attempt, self._max_attempts, problem)
            prompt = refusal(error if error is not None else problem, repeats) + "\n\n" + ANSWER_FORMATS[kind]
        logger.error("%s: gave up on a %s task after %d refusals; the run's timers will decide", self.me, kind, self._max_attempts)
        return False

    def _try_submit(self, kind: str, run_id: str, reply: str):
        """(None, None) when the reply was accepted and sent; else (problem text, library error or None)."""
        data = extract_json(reply)
        if data is None:
            return "your reply had no JSON object. Reply with ONE JSON object in the answer format, and nothing else.", None
        issues = check_answer(kind, data, self._anchors(run_id))
        if issues:
            return " ".join(issues), None
        try:
            step = self._submit(kind, run_id, data)
        except ConcordError as exc:
            return str(exc), exc
        except (KeyError, TypeError, ValueError) as exc:
            return f"the answer has the wrong shape or lacks a field: {exc!r}", None
        # sending is async: _answer takes the step from _pending_steps and sends it
        self._pending_steps.append(step)
        return None, None

    def _submit(self, kind: str, run_id: str, d: dict):
        if kind == "init-reply":
            return self.agent.submit_init_reply(run_id, d["raw_reject"], d["raw_ideal"], d["candidate"], d["rationale"],
                                                d["raw"], d["reasoning"])
        if kind == "score":
            entries = d["scores"]
            if not isinstance(entries, list):
                raise TypeError("`scores` must be a list")
            return self.agent.submit_score(run_id, [(e["id"], e["raw"], e["reasoning"]) for e in entries])
        if kind == "repair":
            return self.agent.submit_repair(run_id, d["candidate"], d["rationale"], d["raw"], d["reasoning"])
        raise ValueError(f"unknown task kind {kind!r}")
