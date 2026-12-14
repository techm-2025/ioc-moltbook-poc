"""One CONCORD participant, driven by the upstream concord-receiver 0.2.0 script instead of `ioc_concord.Agent`
0.3.0: every CONCORD message on the bus is handed to `concord_receiver.py --me <me> handle`, and the script's own
decision engine (bundled inline in the script, unmodified) says what is due. The model only ever writes the JSON
judgement the script's `ASK` prompt asks for; this module runs the script, feeds that JSON to `answer`, and
broadcasts whatever the script prints under `SEND`, exactly as printed.

    node = ReceiverNode("careermax", broadcast=post_to_bus, ask=ask_hermes,
                         script_path=default_script_path(), state_dir="/opt/data/concord")
    await node.on_message(text, sender)   # every message that arrives on the bus (own messages are skipped by the caller)
    await node.run_forever()              # kept running so the adapter's task group has something to await; cancel to stop

`ask(prompt, run_id)` returns the model's reply text for one task. `broadcast(text)` sends one message to every
other agent. Both are async callables, same as `node.ConcordNode`'s.

The ACCORD path is untouched: `accord.parse_request` is tried first, exactly as `ConcordNode.on_message` did, and
a matching request is answered the same way (`accord.build_prompt` / `accord.wrap_reply`). Only when a message is
not an ACCORD request addressed to this agent is it even considered for CONCORD, and only when it carries at
least one `<concord-...>...</concord-...>` element -- an ACCORD envelope addressed elsewhere, a SCOPE session
marker, or plain chat never does -- is it handed to the script at all. That check matters, not just saves a
subprocess call: once a real CONCORD task has been asked and refused `MAX_ANSWER_ATTEMPTS` times, it stays due
in the script's own state (nothing was ever recorded for it), and `handle` on a message that carries no CONCORD
document at all falls back to printing that *same* pending task again (see `concord_receiver.py`'s `cmd_observe`,
the `not DOC_RE.search(text)` branch) -- which looks exactly like a fresh `ASK` to a caller that only reads the
`STATUS:` line. Without the pre-check, every later irrelevant message (chat, another agent's ACCORD traffic)
would re-ask the model and re-submit an answer for a task that message said nothing about. The script's own
"no CONCORD message was found" note (printed on that same fallback) is also treated as nothing-to-do, as a
second line of defence, in case some text matches the element pattern without being a real CONCORD document.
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
    from . import accord  # when loaded as a package (Hermes)
    from .node import ANSWER_FORMATS, extract_json
except ImportError:  # pragma: no cover - flat import in tests
    import accord  # type: ignore
    from node import ANSWER_FORMATS, extract_json  # type: ignore

logger = logging.getLogger("concord_room.receiver02")

Broadcast = Callable[[str], Awaitable[None]]
Ask = Callable[[str, str], Awaitable[str]]

MAX_ANSWER_ATTEMPTS = 3   # the first try plus at most 2 retries on a refused ("ASK" again) answer
DEFAULT_SCRIPT_TIMEOUT = 30.0

# Today's rule text, unchanged from `config.template.yaml`'s `agent.system_prompt`: the model's role comes from
# its own SOUL.md, and it answers with one JSON object only. Repeated here because the 0.2 script's own prompt
# never mentions either (it only states the task), and the two must travel together so the model is reminded
# of both on every CONCORD turn, not only at session start.
RULE_TEXT = (
    "Apply your SOUL.md role strictly: rate options only against your own criteria. Reply with ONE JSON object and "
    "nothing else: no greeting, no explanation outside the JSON, never protocol XML, never a tool call."
)

# The repair guard from `node.py`'s own `ANSWER_FORMATS["repair"]` (the 0.1-based protocol), minus its trailing
# "ANSWER FORMAT: ..." line: the JSON shape comes from the script's own task text (see `_as_json_task`), but not
# this guard against re-proposing the same rejected decision with new wording. Sliced out at import time, not
# copied, so the two never drift apart.
REPAIR_RULE = ANSWER_FORMATS["repair"].partition("\n\nANSWER FORMAT:")[0].strip()

# The script tells an agent to answer by running it with flags ("Answer by running: python3 <this script> ... answer
# --reject N --ideal N", and the same command in its refusals). Here the model never runs anything: it replies with
# one JSON object, which this module passes to `answer` (the script's JSON form). Left in the prompt, that command
# line contradicts RULE_TEXT, and the model "runs" it with a code tool and replies with the tool's text, which is
# not an answer. So those lines are rewritten into the JSON object `answer` reads, built from the same flags.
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

# A complete <concord-...> element anywhere in the text -- the same pattern `concord_receiver.py` itself uses
# (its `DOC_RE`) to decide whether a message carries any CONCORD document at all. Duplicated, not imported: the
# script is a single self-contained file by design (no `ioc_concord` import, no PYTHONPATH), and this check must
# run *before* the script does, to decide whether to call it in the first place (see the module docstring).
_CONCORD_DOC_RE = re.compile(r"<(concord-[a-z-]+)\b[^>]*>.*?</\1\s*>", re.DOTALL)
_NO_CONCORD_DOC_NOTE = "no CONCORD message was found"


def _looks_like_concord(text: str) -> bool:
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


class ReceiverNode:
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
        self._bg: set = set()   # background ACCORD answers

    # ------------------------------------------------------------------ input

    async def on_message(self, text: str, sender: str) -> None:
        req = accord.parse_request(text, self.me)
        if req is not None:                    # an ACCORD phase request addressed to this agent: unchanged path
            task = asyncio.create_task(self._answer_accord(*req))
            self._bg.add(task)
            task.add_done_callback(self._bg.discard)
            return
        if not _looks_like_concord(text):
            # Not even considered: an ACCORD envelope addressed to someone else, a SCOPE session marker, plain
            # chat. Must not reach `handle` at all -- on a message with no CONCORD document it falls back to
            # re-printing whatever is still due from a *previous* real task (see the module docstring), which
            # this method would otherwise mistake for a fresh ASK and re-ask the model about.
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
            # Second line of defence (see the module docstring): the script itself says this message carried no
            # CONCORD document, so whatever STATUS it printed alongside that note describes a *previous* task,
            # not this message. Never act on it.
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

    # ------------------------------------------------------------------ ACCORD (unchanged)

    async def _answer_accord(self, req_id: str, request: str) -> None:
        """Answer one ACCORD phase request: the model writes the JSON, code adds the delivery line and the envelope.
        Identical to `ConcordNode._answer_accord`: the ACCORD path is kept unchanged, only CONCORD switches to the
        0.2 script."""
        state = re.search(r'state="([^"]+)"', request)
        chat = "accord-" + (state.group(1) if state else req_id)
        prompt = accord.build_prompt(self.me, request)
        for attempt in range(1, self._max_answer_attempts + 1):
            data = extract_json(await self._ask(prompt, chat))
            if data is not None:
                await self._broadcast(accord.wrap_reply(
                    self.me, req_id, accord.build_reply(request, json.dumps(data, ensure_ascii=False))))
                return
            logger.warning("%s: ACCORD %s: no JSON object in the reply (attempt %d/%d)", self.me, req_id, attempt,
                           self._max_answer_attempts)
            prompt = ("refused: your reply had no JSON object. Nothing was sent.\nNEXT: reply with ONE JSON object in the "
                      "shape the handler for this request specifies, and nothing else.\n\n" + accord.build_prompt(self.me, request))
        logger.error("%s: ACCORD %s: gave up; the initiator's timeout will decide", self.me, req_id)

    # ------------------------------------------------------------------ CONCORD (0.2 script)

    async def _resolve_ask(self, ask_payload: str) -> None:
        """Ask the model, feed its JSON to `answer`, and broadcast the `SEND` it prints. A refused answer comes
        back as another `ASK`, carrying the refusal reason ahead of the same task text: retried, with that reason
        in the next prompt, at most twice more before the task is left to the initiator's own timers."""
        payload = ask_payload
        for attempt in range(1, self._max_answer_attempts + 1):
            state_id = _extract_state_id(payload)
            # "default" only when the script names no --state-id yet (true for a single run per agent process,
            # today's one-agent-per-container deployment); several concurrent runs on one agent would need a
            # real id here to keep their `ask()` chat groupings apart, which the script does supply once a
            # run's state_id is set (from its very first message on).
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

    # ------------------------------------------------------------------ loop

    async def run_forever(self) -> None:
        """Kept running for the adapter's task group to await (same call site as `ConcordNode.run_forever`); the
        0.2 script is purely reactive to messages it is handed -- there is nothing of its own to poll or tick --
        so this never returns on its own. Cancel the task to stop it."""
        await asyncio.Event().wait()
