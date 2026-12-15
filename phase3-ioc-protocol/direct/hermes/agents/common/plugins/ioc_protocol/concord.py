"""One CONCORD participant, driven by the upstream concord-receiver 0.2.0 script: every CONCORD message on the bus
is handed to `concord_receiver.py --me <me> handle`, and the script's own decision engine says what is due. The
model only ever writes the JSON judgement the script's `ASK` prompt asks for; this module runs the script, feeds
that JSON to `answer`, and broadcasts whatever the script prints under `SEND`. ACCORD requests never come here.

Only a message that carries a `<concord-...>` element is handed to the script: `handle` on any other message
falls back to re-printing whatever CONCORD task is still due from a previous run, which looks exactly like a
fresh `ASK`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import subprocess
import sys
from typing import Awaitable, Callable, List, Optional, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))

try:
    from .replies import extract_json  # when loaded as a package (Hermes)
except ImportError:  # pragma: no cover - flat import in tests
    from replies import extract_json  # type: ignore

logger = logging.getLogger("ioc_protocol.concord")

Broadcast = Callable[[str], Awaitable[None]]
Ask = Callable[[str, str], Awaitable[str]]

MAX_ANSWER_ATTEMPTS = 3   # the first try plus at most 2 retries on a refused ("ASK" again) answer
DEFAULT_SCRIPT_TIMEOUT = 30.0

# Same rule text as config.template.yaml's agent.system_prompt -- repeated here because the 0.2 script's own
# prompt never mentions it, and it must appear in every CONCORD turn, not only at session start.
RULE_TEXT = (
    "Apply your SOUL.md role strictly: rate options only against your own criteria. Reply with ONE JSON object and "
    "nothing else: no greeting, no explanation outside the JSON, never protocol XML, never a tool call."
)

# Added to every repair task: without it, a model tends to re-propose the same decision (even dressed up with new
# detail) once the others have already rated it below the bar, burning the run's budget on one candidate. This
# makes the fallback a last resort and pushes the agent to change the decision, not just its wording.
REPAIR_RULE = (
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
    'criteria.')

# The script's prompt tells the agent to answer by running a command; here the model only ever replies with one
# JSON object (passed to `answer`), so those lines are rewritten into the JSON shape `answer` expects -- left
# as-is they contradict RULE_TEXT and the model "runs" the command with a tool instead of answering.
_RUN_LINE_RE = re.compile(r"python3 <this script> [^\n]*?\banswer (?P<flags>[^\n]*)")
_ANSWER_BLOCK_RE = re.compile(r"Answer by running: python3 <this script> [^\n]*\n\(N is a number;[^\n]*\n"
                              r"It prints STATUS: SEND[^\n]*")
_NO_ANSWER_RE = re.compile(r"You gave no answer\. Run: python3 <this script> [^\n]*")
_UNREADABLE_RE = re.compile(r"(Your answer could not be read \([^\n]*?\))\. Give it with the flags the task shows: "
                            r"python3 <this script> [^\n]*")
_AGAIN_FLAGS = "run `answer` again with `--reject N --ideal N`."
_N = "__N__"


def _json_shape(flags: str, repair: bool) -> Optional[str]:
    """The JSON object `answer` accepts for these command-line flags, with N for each number and TEXT for each text:
    `--reject N --ideal N` -> {"anchor": ...}, `--candidate/--rationale` -> {"seed"|"repair": ...}, and each
    `--score ID N "reasons"` -> an entry of {"scores": [...]}."""
    try:
        tokens = shlex.split(flags)
    except ValueError:
        return None
    shape: dict = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("--reject", "--ideal"):
            shape.setdefault("anchor", {})["raw_reject" if tok == "--reject" else "raw_ideal"] = _N
            i += 2
        elif tok in ("--candidate", "--rationale"):
            shape.setdefault("repair" if repair else "seed", {})[tok[2:]] = "TEXT"
            i += 2
        elif tok == "--score" and i + 1 < len(tokens):
            shape.setdefault("scores", []).append({"id": tokens[i + 1], "raw": _N, "reasoning": "TEXT"})
            i += 4
        else:
            i += 1
    return json.dumps(shape).replace(f'"{_N}"', "N") if shape else None


def _as_json_task(ask_payload: str) -> str:
    """The script's task text with every "run this command" instruction replaced by the JSON answer to give."""
    match = _RUN_LINE_RE.search(ask_payload)
    shape = _json_shape(match.group("flags"), _is_repair_task(ask_payload)) if match else None
    if shape is None:
        return ask_payload
    text = _ANSWER_BLOCK_RE.sub("", ask_payload)
    text = _NO_ANSWER_RE.sub("You gave no answer.", text)
    text = _UNREADABLE_RE.sub(r"\1: it must be one JSON object.", text)
    text = text.replace(_AGAIN_FLAGS, "answer again.")
    text = _RUN_LINE_RE.sub("", text)   # any other form of the command, should the script word it differently
    return (text.rstrip() + "\n\nAnswer with this one JSON object, filled in (N is a number, TEXT is your text), "
            "and nothing else; never run a command or a tool for it:\n" + shape + "\n")


_TASK_RE = re.compile(r"^TASK: (anchor|seed|repair|score)\b", re.M)
_STATE_ID_RE = re.compile(r"--state-id\s+(\S+)")

# Same pattern as concord_receiver.py's own DOC_RE, duplicated rather than imported (the script is a single
# self-contained file, no PYTHONPATH) -- must run before the script does, to decide whether to call it at all
# (see the module docstring).
_CONCORD_DOC_RE = re.compile(r"<(concord-[a-z-]+)\b[^>]*>.*?</\1\s*>", re.DOTALL)
_NO_CONCORD_DOC_NOTE = "no CONCORD message was found"


def looks_like_concord(text: str) -> bool:
    """True if `text` carries at least one complete `<concord-...>` element (see the module docstring)."""
    return bool(_CONCORD_DOC_RE.search(text))


def default_script_path() -> str:
    """Where the vendored concord-receiver 0.2.0 script lives: `_vendor/concord-0.2/concord-receiver/scripts/
    concord_receiver.py` next to this file (the layout `hermes/agent-seed.sh` seeds every agent with), falling
    back to the source tree's `vendor/concord-0.2/...` (five levels up from this plugin's directory) when run
    from a checkout, or `CONCORD02_VENDOR_DIR` if set."""
    rel = os.path.join("concord-0.2", "concord-receiver", "scripts", "concord_receiver.py")
    for base in (os.path.join(_HERE, "_vendor"), os.path.join(_HERE, "..", "..", "..", "..", "..", "vendor"),
                 os.environ.get("CONCORD02_VENDOR_DIR", "")):
        path = os.path.join(base, rel) if base else ""
        if path and os.path.isfile(path):
            return path
    raise FileNotFoundError(f"concord_receiver.py not found under any of the _vendor/{rel} locations")


def _split_status(stdout: str) -> Tuple[str, str]:
    """(`STATUS` word, rest of the output) from one of the script's replies."""
    first, _, rest = stdout.partition("\n")
    return first.replace("STATUS:", "").strip(), rest


def _is_repair_task(ask_payload: str) -> bool:
    return "repair" in _TASK_RE.findall(ask_payload)


def _extract_state_id(payload: str) -> Optional[str]:
    """The run's `--state-id`, read off the script's own "Answer by running: ..." line, when it names one (a
    single active run per agent needs none: the script finds its one state file on its own)."""
    m = _STATE_ID_RE.search(payload)
    return m.group(1) if m else None


class ConcordParticipant:
    def __init__(self, me: str, broadcast: Broadcast, ask: Ask, script_path: str, state_dir: str,
                 max_answer_attempts: int = MAX_ANSWER_ATTEMPTS, script_timeout: float = DEFAULT_SCRIPT_TIMEOUT) -> None:
        os.makedirs(state_dir, exist_ok=True)
        self.me = me
        self.script_path = script_path
        self.state_dir = state_dir
        self._broadcast = broadcast
        self._ask = ask
        self._max_answer_attempts = max_answer_attempts
        self._script_timeout = script_timeout

    # ------------------------------------------------------------------ input

    async def on_message(self, text: str, sender: str) -> None:
        if not looks_like_concord(text):
            # No CONCORD document at all (ACCORD traffic, a SCOPE marker, plain chat): must not reach `handle`,
            # which would fall back to re-printing a stale due task as if it were a fresh ASK (see the module
            # docstring).
            return
        args = ["handle"]
        if sender:
            args += ["--from", sender]
        try:
            proc = await self._run_script(args, stdin=text)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.exception("%s: concord-receiver script failed to run: %s", self.me, exc)
            return
        await self._react(proc)

    async def _react(self, proc: "subprocess.CompletedProcess[str]") -> None:
        if _NO_CONCORD_DOC_NOTE in proc.stdout:
            # Second line of defence (see the module docstring): the script says this message carried no CONCORD
            # document, so whatever STATUS came with that note describes a previous task, not this one.
            return
        status, payload = _split_status(proc.stdout)
        if status == "SEND":
            await self._broadcast(payload)
        elif status == "ASK":
            await self._resolve_ask(payload)
        elif status == "NONE":
            return
        elif status == "ERROR":
            logger.error("%s: concord-receiver: %s", self.me, payload.strip())
        else:
            logger.error("%s: concord-receiver: unexpected output (exit %s): %r", self.me, proc.returncode,
                         proc.stdout or proc.stderr)

    # ------------------------------------------------------------------ answering

    async def _resolve_ask(self, ask_payload: str) -> None:
        """Ask the model, feed its JSON to `answer`, and broadcast the `SEND` it prints. A refused answer comes
        back as another `ASK`, carrying the refusal reason ahead of the same task text: retried, with that reason
        in the next prompt, at most twice more before the task is left to the initiator's own timers."""
        payload = ask_payload
        for attempt in range(1, self._max_answer_attempts + 1):
            state_id = _extract_state_id(payload)
            # "default" only while the script names no --state-id (today's one-run-per-agent deployment);
            # concurrent runs would need the real id to keep their ask() chat groupings apart, which the script
            # supplies once a run's state_id is set.
            reply = await self._ask(self._build_prompt(payload), state_id or "default")
            data = extract_json(reply)
            text_arg = json.dumps(data, ensure_ascii=False) if data is not None else reply
            args = []
            if state_id:
                args += ["--state-id", state_id]
            args += ["answer", text_arg]
            try:
                proc = await self._run_script(args)
            except (OSError, subprocess.SubprocessError) as exc:
                logger.exception("%s: concord-receiver script failed to run: %s", self.me, exc)
                return
            status, new_payload = _split_status(proc.stdout)
            if status == "SEND":
                await self._broadcast(new_payload)
                return
            if status == "NONE":
                return
            if status == "ERROR":
                logger.error("%s: concord-receiver: %s", self.me, new_payload.strip())
                return
            if status != "ASK":
                logger.error("%s: concord-receiver: unexpected answer status %r: %r", self.me, status, new_payload)
                return
            logger.warning("%s: CONCORD answer refused (attempt %d/%d)", self.me, attempt, self._max_answer_attempts)
            payload = new_payload
        logger.error("%s: gave up on a CONCORD task after %d refusals; the initiator's timers will decide", self.me,
                     self._max_answer_attempts)

    def _build_prompt(self, ask_payload: str) -> str:
        """Today's rule text (role from SOUL.md, one JSON object, and -- only for a repair task -- the repair
        guard) plus the script's own task text, verbatim."""
        parts = [RULE_TEXT]
        if _is_repair_task(ask_payload):
            parts.append(REPAIR_RULE)
        parts.append(_as_json_task(ask_payload))
        return "\n\n".join(parts)

    async def _run_script(self, args: List[str], stdin: str = "") -> "subprocess.CompletedProcess[str]":
        loop = asyncio.get_running_loop()
        env = dict(os.environ)
        env["CONCORD_STATE_DIR"] = self.state_dir
        cmd = [sys.executable, self.script_path, "--me", self.me, *args]
        return await loop.run_in_executor(
            None,
            lambda: subprocess.run(cmd, input=stdin, capture_output=True, text=True, env=env,
                                   timeout=self._script_timeout))
