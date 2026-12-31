"""ACCORD for the bridge: establishes shared intent before the CONCORD run, orchestrated by the vendored
`accord_initiator.py` merge script, driven as a subprocess. The bridge only moves messages: it sends each phase
request to the addressed agent over the bus, hands the agent's reply back to the script unedited, and sends
whatever the script says is next. When the script reports LOCKED it returns the Intent Contract.

    runner = AccordRunner(bus, agents, state_path)
    result = runner.run(task, key_terms, required_knowledge, objective_clauses)
    result["status"]    # "locked" or "failed"
    result["contract"]  # roster, problem_frame, glossary, verifiable_objective, flagged_items
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from tracing.observability import (INITIATOR, bridge_records_agent_turns, last_turn_ids, note_requests, record_turn,
                           task_span, traced)
from tracing.protocol_context import ProtocolLog
from tracing.protocol_turns import ProtocolTurns, read_state
from protocols.skill_calls import run_skill_script
from tracing import turn_text

logger = logging.getLogger("accord_runner")

_REPLY = re.compile(r'\A<accord-reply from="([A-Za-z0-9_-]{1,64})" id="([^"\n]{1,200})">\n(.*)\n</accord-reply>\s*\Z', re.S)

# SCOPE groups the run by ACCORD's phases (CONVENE, FRAME, GROUND, VERIFY, LOCK): one `<group>.task` span each
# under `accord.task`. The script's own phase names map onto them: `frame_<n>` is FRAME, `clarify` is GROUND.
PHASE_GROUPS = {"convene": "convene", "frame": "frame", "ground": "ground", "clarify": "ground", "verify": "verify",
                "locked": "lock"}


# Recording a turn waits on the Observe SDK (~60ms with SCOPE up, seconds of retries without). A turn slower
# than this stops live recording for the rest of the run, so a slow or absent SCOPE never stalls ACCORD.
LIVE_TURN_BUDGET = float(os.getenv("OBSERVE_LIVE_TURN_BUDGET", "2") or 2)
# The agents record their own turns in SCOPE (scope_observe: what they were asked, what they answered, with
# their LLM calls under it), so by default the bridge records only its own: a second copy of each reply would
# show every answer twice. Set true for agents that do not trace themselves.
BRIDGE_RECORDS_REPLIES = (os.getenv("SCOPE_BRIDGE_RECORDS_REPLIES") or "").strip().lower() in {"1", "true", "yes", "on"}


def phase_group(phase: str) -> str:
    """The ACCORD phase a script phase (`convene`, `frame_0`, `clarify`, `locked`, ...) belongs to."""
    kind = (phase or "").split("_")[0]
    return PHASE_GROUPS.get(kind, kind or "accord")


class AccordCliError(Exception):
    """The merge script refused a command (`ok: false`); `hint` is its `next` line."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


# =========================================================================== the vendored merge script

class AccordMergeError(Exception):
    """A phase merge the script refused: the run cannot go on (unlike a refused reply, which the agent retries)."""


# The script's phase subcommand that merges each completed phase (`frame_N` -> `frame`). CLARIFY re-grounds the
# ambiguous terms, which the script merges with `glossary` too.
MERGE_COMMAND = {"convene": "roster", "ground": "glossary", "clarify": "glossary", "verify": "verify"}


def find_script(explicit: str = "") -> str:
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # bridge/
    for p in (explicit, os.environ.get("ACCORD_SCRIPT", ""), os.path.join(here, "_vendor", "accord", "accord_initiator.py"),
              os.path.join(here, "..", "vendor", "accord", "accord_initiator.py")):
        if p and os.path.isfile(p):
            return os.path.abspath(p)
    raise FileNotFoundError("accord_initiator.py not found (vendor/accord)")


def load_script(script_path: str, name: str = "accord_initiator_vendored"):
    """Import the vendored script from its path as module `name` (without running its command line)."""
    spec = importlib.util.spec_from_file_location(name, script_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# =========================================================================== bus messages


def wrap_request(to: str, req_id: str, text: str) -> str:
    return f'<accord-request to="{to}" id="{req_id}">\n{text}\n</accord-request>'


def parse_reply(text: str) -> Optional[Tuple[str, str, str]]:
    """(agent, request id, reply body) of an <accord-reply> bus message, else None."""
    m = _REPLY.match(text.strip())
    return (m.group(1), m.group(2), m.group(3)) if m else None


def roster_agents(contract: Optional[Dict[str, Any]], configured: Sequence[str]) -> List[str]:
    """CONCORD's participants: the agents the locked roster names, in the configured order (the first one reports the
    result). Without a contract or a roster, the configured agents. The models write the names, so case, spaces and signs
    do not matter; a name that is still no agent's is an error, or that agent would be left out without anybody noticing."""
    def key(name: Any) -> str:
        return re.sub(r"[^a-z0-9]", "", str(name).lower())
    roster = {key(r["identity"]): r["identity"] for r in (contract or {}).get("roster") or [] if r.get("identity")}
    unknown = [name for k, name in roster.items() if k not in map(key, configured)]
    if unknown:
        raise ValueError(f"the locked roster names {unknown}, but the agents are {list(configured)}")
    return [a for a in configured if key(a) in roster] or list(configured)


def render_contract(contract: Dict[str, Any]) -> str:
    """The locked Intent Contract as plain text for the CONCORD `context`: its four parts (paper: Roster, Problem
    Frame, Glossary, Verifiable Objective), then what is still flagged."""
    lines: List[str] = []
    roster = [r for r in contract.get("roster") or [] if r.get("identity")]
    if roster:
        lines.append("Roster (who takes part, and what each can check):")
        for r in roster:
            what = "; ".join(str(x) for x in (r.get("roles") or []) + (r.get("capabilities") or []))
            lines.append(f"- {r['identity']}: {what}" if what else f"- {r['identity']}")
    atoms = contract.get("problem_frame") or []
    if atoms:
        lines.append("Shared problem frame (agreed by the agents, with how many stated each):")
        for a in atoms:
            note = "" if a.get("support", 1) > 1 else " [stated by one agent only]"
            lines.append(f"- {a.get('text')}{note}")
    gloss = [g for g in (contract.get("glossary") or []) if g.get("term") and not g.get("unused")]
    if gloss:
        lines.append("Glossary:")
        for g in gloss:
            used_by = g.get("agents") or []
            note = f" (used by {', '.join(used_by)} only)" if g.get("not_applicable") and used_by else ""
            lines.append(f"- {g.get('term')}: {g.get('definition') or g.get('unit') or g.get('status')}{note}")
            lines += [f"  - {v['agent']} means: {v['definition']}" for v in g.get("variants") or []]
    checks = (contract.get("verifiable_objective") or {}).get("checks") or []
    if checks:
        lines.append("Acceptance checks (who verifies what):")
        for c in checks:
            lines.append(f"- {c.get('criterion')} (assigned to {c.get('assigned_to')})")
    gaps = (contract.get("verifiable_objective") or {}).get("uncovered") or []
    if gaps:
        lines.append("Knowledge gaps (held by no agent): " + "; ".join(str(g) for g in gaps))
    flagged = contract.get("flagged_items") or []
    if flagged:
        lines.append("Flagged, not resolved: " + "; ".join(str(f) for f in flagged))
    return "\n".join(lines)


# =========================================================================== the run


class AccordRunner:
    def __init__(self, bus, agents: Sequence[str], state_path: str, script_path: str = "", me: str = "bridge",
                 reply_timeout: float = 300.0, resends: int = 1, max_refusals: int = 2, poll_seconds: float = 1.0,
                 overall_timeout: float = 1500.0, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, python: str = sys.executable) -> None:
        self.bus, self.agents, self.me = bus, tuple(agents), me
        self.state_path, self.script = state_path, find_script(script_path)
        self.reply_timeout, self.resends, self.max_refusals = reply_timeout, resends, max_refusals
        self.poll, self.overall_timeout = poll_seconds, overall_timeout
        self.clock, self.sleep, self.python = clock, sleep, python
        # Called first thing inside run()'s span, so the agents' turns nest under this phase.
        self.announce: Optional[Callable[[], None]] = None
        # The run's turns in SCOPE when the bridge records the agents (SCOPE_AGENT_TURNS=bridge), shared with CONCORD.
        # None: `run` starts one from the task alone.
        self.turns: Optional[ProtocolTurns] = None
        # The initiator's own choices (`initiator_inputs.Initiator`). None: the fixed values given to run() are
        # used throughout.
        self.initiator = None
        self._mod = None
        self._task, self._rk, self._oc, self._chosen = "", "[]", "[]", set()

    # ------------------------------------------------------------------ the merge script

    def _cli(self, *args: str) -> Dict[str, Any]:
        """Run one merge step of the vendored, unmodified `accord_initiator.py` as a recorded `run_skill_script`
        call. `args[0]` is the subcommand; the state path is never a `--state` argument, so it stays the first
        recorded argument, which is what SCOPE reads as the phase.

        `ACCORD_EMBEDDING` is forced to `off` in the subprocess's own environment: any other value is not one
        the script recognises, so it would read as "on" and try to load a local embedding model."""
        os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
        env = dict(os.environ, ACCORD_STATE=self.state_path, ACCORD_EMBEDDING="off")
        try:
            run = run_skill_script("l9-accord-initiator", self.script, list(args), env=env, python=self.python)
        except subprocess.TimeoutExpired as exc:
            raise AccordCliError(f"{args[0]} timed out after {exc.timeout}s")
        try:
            out = json.loads(run.stdout)
        except json.JSONDecodeError:
            raise AccordCliError(f"unreadable output (exit {run.exit_code}): {(run.stdout or run.stderr)[:300]}")
        if not out.get("ok"):
            raise AccordCliError(str(out.get("error", "error")), str(out.get("next", "")))
        return out["data"]

    def _initiator_choices(self, st: Dict[str, Any], mod) -> None:
        """Make the initiator's choice for the phase about to be requested, from what the agents have said so
        far. Called with the script's state locked, just before `current_action` builds the next requests.
        Each choice is made once per run."""
        if self.initiator is None:
            return
        upcoming = mod._infer_phase_key(st)
        if upcoming == "ground" and "terms" not in self._chosen:
            self._chosen.add("terms")
            st["key_terms"] = list(self.initiator.key_terms(self._task, st.get("frame") or []))
        elif upcoming == "verify" and "checks" not in self._chosen:
            self._chosen.add("checks")
            knowledge, clauses = self.initiator.checks(self._task, st.get("frame") or [])
            st["required_knowledge"], st["objective_clauses"] = knowledge, clauses
            self._rk, self._oc = json.dumps(knowledge), json.dumps(clauses)

    def _move_past_clarify(self) -> Tuple[str, Dict[str, str]]:
        """Leave a CLARIFY that did not resolve every ambiguous term, and issue the VERIFY requests.

        While `clarify_terms` is non-empty, the upstream self-driving `handle` keeps answering "clarify" with
        nobody left to ask, and never reaches VERIFY. The term stays `flagged` in the glossary; this records
        the fact as a defect, clears the pending list, and asks the script for the next action."""
        mod = self._script_module()
        with mod.locked_state(Path(self.state_path)) as st:
            left = sorted({str(c.get("term")) for c in st.get("clarify_terms") or []})
            st["clarify_terms"] = []
            st["defects"].append(f"clarify_unresolved: {', '.join(left)}")
            self._initiator_choices(st, mod)
            action = mod.current_action(st)
            mod._mark_issued(st, action["phase"], list(action["messages"]), action["messages"])
        logger.warning("ACCORD: CLARIFY left %s ambiguous; moving on to %s with the term(s) flagged", left, action["phase"])
        return action["phase"], action["messages"]

    def _script_module(self):
        """The vendored script imported in-process (once), for the per-reply bookkeeping `_record_reply` does."""
        if self._mod is None:
            self._mod = load_script(self.script)
        return self._mod

    def _record_reply(self, agent: str, reply: str, rk: str, oc: str) -> Dict[str, Any]:
        """What the script's self-driving `handle` does with one reply, with its merge made visible: the
        checks and bookkeeping run in-process through the script's own functions, and the merge is a
        recorded call of the script's own phase subcommand, so SCOPE sees the phase that actually ran
        rather than reading every run as `init` alone. The returned dict has `handle`'s shape."""
        mod = self._script_module()
        path = Path(self.state_path)
        agent, reply = agent.strip(), (reply or "").strip()
        try:
            with mod.locked_state(path) as st:
                if st.get("locked_contract"):
                    return {"status": "LOCKED", "phase": "locked", "awaiting": [], "messages": {}}
                st["required_knowledge"], st["objective_clauses"] = json.loads(rk), json.loads(oc)
                phase_key = mod._infer_phase_key(st)
                mod.verify_reply_check(st, phase_key, agent, reply)
                if reply:
                    mod.validate_reply(st, phase_key, agent, reply)
                replies = st["handle_replies"].setdefault(phase_key, {})
                replies[agent] = reply
                pending_after = [a for a in st["specialists"] if a not in replies]
                raw = list(replies.values())
        except mod.AccordError as exc:
            raise AccordCliError(str(exc), mod._hint_for(str(exc)))
        extras = {} if pending_after else self._merge(phase_key, raw, rk, oc)
        with mod.locked_state(path) as st:
            self._initiator_choices(st, mod)
            action = mod.current_action(st)
            messages = {r: m for r, m in (action.get("messages") or {}).items() if not mod._is_issued(st, action["phase"], r)}
            if action.get("messages"):
                mod._mark_issued(st, action["phase"], list(messages), messages)
            if action["phase"] == "locked":
                return {"status": "LOCKED", "phase": "locked", "awaiting": [], "messages": {},
                        "locked_intent_contract": st.get("locked_contract"), **extras}
        return {"status": "SEND" if messages else "NONE", "phase": action["phase"],
                "awaiting": action.get("recipients", []), "messages": messages,
                "still_waiting_this_phase": pending_after, **extras}

    def _merge(self, phase_key: str, raw: List[str], rk: str, oc: str) -> Dict[str, Any]:
        """Run the completed phase's merge as the script's own subcommand (a recorded skill call)."""
        command = "frame" if phase_key.startswith("frame_") else MERGE_COMMAND.get(phase_key)
        if command is None:
            raise AccordMergeError(f"no merge command for ACCORD phase {phase_key!r}")
        args = [command, "--responses", json.dumps(raw)]
        if command == "verify":
            args += ["--required-knowledge", rk, "--objective-clauses", oc]
        try:
            data = self._cli(*args)
        except AccordCliError as exc:
            raise AccordMergeError(f"the {phase_key} merge ({command}) failed: {exc}")
        if phase_key in ("ground", "clarify"):
            # `handle` keeps the still-ambiguous terms for CLARIFY; the `glossary` subcommand only reports them.
            mod = self._script_module()
            with mod.locked_state(Path(self.state_path)) as st:
                st["clarify_terms"] = data.get("ambiguous") or []
        return data

    # ------------------------------------------------------------------ the run

    @traced("task", "accord")
    def run(self, task: str, key_terms: Sequence[str], required_knowledge: Sequence[str],
            objective_clauses: Sequence[str]) -> Dict[str, Any]:
        """One span per ACCORD phase opens inside this one, and every turn is recorded there as it happens."""
        self._task, self._chosen = task, set()
        self._rk, self._oc = json.dumps(list(required_knowledge)), json.dumps(list(objective_clauses))
        if self.initiator is not None:
            key_terms = ()                                 # nominated from the agents' frame once FRAME closes
        if os.path.exists(self.state_path):
            os.remove(self.state_path)                    # one session per file; `init` resets it anyway
        if self.announce:
            self.announce()
        cursor = self.bus.last()
        transcript: List[Dict[str, str]] = []
        pending: Dict[Tuple[str, str], Dict[str, Any]] = {}   # (phase, agent) -> {text, sent, attempt, refusals}
        spans = ExitStack()                               # the open ACCORD phase span (SCOPE)
        trace = {"group": None, "phase": None, "index": 0, "live": True}
        deferred: List[Tuple[Dict[str, Any], str, Any, bool, Any]] = []   # turns left to record after the run (SCOPE was slow)
        agent_turns = bridge_records_agent_turns()        # each reply recorded here as the agent's turn, model call too
        log = ProtocolLog("ACCORD", task, INITIATOR)      # what each request's SCOPE input says (protocol_context.py)
        asked: Dict[str, Tuple[Any, str]] = {}            # agent -> (span ids, text) of the request it is answering
        turns = (self.turns or ProtocolTurns(task)) if agent_turns else None   # the standard format (protocol_turns.py)

        def enter(phase: str) -> None:
            """Close the previous phase's span and open this one's, then announce it, so the agents' own turns for
            this phase nest under it. Every phase starts here, before its first request goes out."""
            group = phase_group(phase)
            if group == trace["group"]:
                return
            spans.close()
            spans.enter_context(task_span(group, phase=phase))
            trace["group"] = group
            if self.announce:
                self.announce()

        def log_turn(entry: Dict[str, Any], scope: Optional[Dict[str, Any]] = None) -> None:
            """Keep `entry` in the run's transcript (the payload, unchanged), and record `scope` in SCOPE: the
            entry itself by default, nothing when `scope` is {} (a turn recorded elsewhere)."""
            transcript.append(entry)
            scope_turn(entry if scope is None else scope)

        def scope_turn(entry: Dict[str, Any], prior: Optional[str] = None, replies_to: Any = None,
                       chat: bool = False, turn: Any = None, again: bool = False) -> Any:
            """Record `entry` in SCOPE with input `prior` and reply link `replies_to`. Without `prior` it is a request
            (`again`: one repeated to an agent): its input is the context of its phase, and it links to every reply it
            follows. `turn` is a reply's entry in `log`, which keeps the new span's ids for those links. Returns the
            new span's (span id, trace id), or None (not recorded, or deferred)."""
            if not entry:
                return None
            if prior is None:
                replies_to = log.followed(again)
                prior = log.context(entry.get("phase", ""), (entry.get("to") or "").split(","), follows=replies_to)
            if not trace["live"]:
                deferred.append((entry, prior, replies_to, chat, turn))
                return None
            began = time.monotonic()
            record_turn(entry, prior, trace["index"], chat=chat,
                        replies_to=log.sources(replies_to) if isinstance(replies_to, list) else replies_to)
            if turn is not None:
                turn.ids = last_turn_ids()
            trace["index"] += 1
            if time.monotonic() - began > LIVE_TURN_BUDGET:
                trace["live"] = False
                logger.warning("SCOPE is slow to take spans; the rest of the ACCORD turns are recorded after the run")
            return last_turn_ids()

        def asking(agents: Sequence[str], phase: str, entry: Dict[str, Any], again: bool = False) -> None:
            """Record one request turn for `agents` and announce the marker naming it, before the request goes out
            (the agents tag their answer's prompt with the last marker they saw, which links it to this turn)."""
            if phase != trace["phase"]:
                if trace["phase"]:
                    log.phase_done(trace["phase"])
                trace["phase"] = phase
            if turns is None:
                ids = scope_turn(entry, again=again)
            elif again:
                reason = entry.get("request", "").partition("\n\nREFUSED:")[2].split("\nNEXT:")[0].strip()
                ids = turns.accord_again(agents[0], f"The last answer was refused: {reason}" if reason
                                         else "No answer has come yet.", (log.sources(log.followed(True)) or []) if reason else [])
            else:
                ids = turns.accord_request(phase, agents, read_state(self.state_path), log.sources(log.followed()) or [])
            log.add_request(phase, turn_text.request_text(entry.get("request", "")), minor=again)
            for agent in agents:
                asked[agent] = (ids, entry.get("display") or "")
            if ids:
                note_requests({agent: ids for agent in agents})
                if self.announce:
                    self.announce()

        def readable(agents: Sequence[str], text: str, note: str = "") -> Dict[str, Any]:
            """The SCOPE turn for one request sent to `agents`: who it went to and what it asks, in plain text."""
            return {"to": ",".join(agents), "phase": "", "request": text,
                    "display": f"{turn_text.recipients_line(agents)}{note}\n{turn_text.request_text(text)}"}

        def issue(phase: str, agent: str, text: str, attempt: int = 0, refusals: int = 0, grouped: bool = False) -> None:
            """Post one request (its SCOPE turn first, unless `grouped`: issue_all records those)."""
            rid = f"{phase}:{agent}:{attempt}"
            if not grouped:
                note = " (refused, asked again)" if refusals and attempt else " (asked again)" if attempt else ""
                asking([agent], phase, {**readable([agent], text, note), "phase": phase}, again=attempt > 0)
            self.bus.post(self.me, wrap_request(agent, rid, text))
            pending[(phase, agent)] = {"text": text, "sent": self.clock(), "attempt": attempt, "refusals": refusals}
            transcript.append({"to": agent, "phase": phase, "request": text})

        def issue_all(phase: str, messages: Dict[str, str]) -> None:
            """Send each agent its request; SCOPE gets one turn per distinct request, naming every agent it went to."""
            if messages:
                enter(phase)
            if messages and turns is not None:                # one request to all of them, each with its own role
                asking(list(messages), phase, {**readable(list(messages), next(iter(messages.values()))), "phase": phase})
                for agent, text in messages.items():
                    issue(phase, agent, text, grouped=True)
                return
            groups: Dict[str, List[str]] = {}
            for agent, text in messages.items():
                groups.setdefault(turn_text.request_text(text), []).append(agent)
            for shown, agents in groups.items():
                asking(agents, phase, {**readable(agents, messages[agents[0]]), "phase": phase})
            for agent, text in messages.items():
                issue(phase, agent, text, grouped=True)

        try:
            def fail(why: str, **extra: Any) -> Dict[str, Any]:
                logger.error("ACCORD failed: %s", why)
                return {"status": "failed", "error": why, "contract": None, "transcript": transcript, **extra}

            opened = self.clock()                             # when the run started, for SCOPE's cost window
            enter("convene")                                  # init's script run is what produces the CONVENE requests
            try:
                first = self._cli("init", "--specialists", ",".join(self.agents), "--key-terms", ",".join(key_terms), "--task", task)
            except AccordCliError as exc:
                return fail(f"init refused: {exc}")
            issue_all(first.get("phase", "convene"), first.get("messages", {}))

            started = self.clock()
            while self.clock() - started < self.overall_timeout:
                msgs, cursor = self.bus.fetch(cursor)
                for m in msgs:
                    parsed = parse_reply(m["text"]) if m.get("from") != self.me else None
                    if not parsed:
                        continue
                    agent, rid, body = parsed
                    phase = rid.rsplit(":", 2)[0] if rid.count(":") >= 2 else ""
                    slot = pending.get((phase, agent))
                    if slot is None or not rid.startswith(f"{phase}:{agent}:"):
                        continue                              # stale, duplicate or unexpected reply
                    reply = {"from": agent, "phase": phase, "reply": body}
                    transcript.append(reply)
                    turn = log.add_reply(agent, phase, turn_text.reply_text(body))
                    if turns is not None:
                        turn.ids = turns.accord_reply(agent, body)
                    elif BRIDGE_RECORDS_REPLIES:           # the agent's own span links to its request the same way
                        ids, request = asked.get(agent, (None, ""))
                        scope_turn({**reply, "display": turn_text.reply_text(body)}, prior=request, replies_to=ids,
                                   turn=turn)
                    try:
                        out = self._record_reply(agent, body, self._rk, self._oc)
                    except AccordMergeError as exc:
                        return fail(str(exc))
                    except AccordCliError as exc:
                        if slot["refusals"] >= self.max_refusals:
                            return fail(f"{agent} could not give a valid {phase} reply: {exc}")
                        note = f"\n\nREFUSED: {exc}. Nothing was recorded.\nNEXT: {exc.hint or 'answer again in the shape the handler specifies.'}"
                        issue(phase, agent, slot["text"].split("\n\nREFUSED:")[0] + note, slot["attempt"] + 1, slot["refusals"] + 1)
                        continue
                    del pending[(phase, agent)]
                    if out.get("status") == "LOCKED":
                        enter("locked")
                        lock = {"lock": out, "phase": "locked",                    # the kernel's own result
                                "timing": {"started_at": opened, "locked_at": self.clock()}}
                        if turns is not None:
                            turns.accord_locked(out.get("locked_intent_contract") or {}, log.sources(log.followed()) or [],
                                                read_state(self.state_path))
                        log_turn(lock, {} if turns is not None else {**lock, "display": turn_text.accord_lock_text(out)})
                        return {"status": "locked", "contract": out.get("locked_intent_contract"), "transcript": transcript,
                                "error": None}
                    issue_all(out.get("phase", phase), out.get("messages") or {})
                    if (out.get("status") == "NONE" and out.get("phase") == "clarify" and not out.get("awaiting")
                            and not out.get("still_waiting_this_phase")):
                        next_phase, next_messages = self._move_past_clarify()
                        issue_all(next_phase, next_messages)
                now = self.clock()
                for (phase, agent), slot in list(pending.items()):
                    if now - slot["sent"] < self.reply_timeout:
                        continue
                    if slot["attempt"] >= self.resends:
                        return fail(f"{agent} did not answer the {phase} request within {self.reply_timeout:.0f}s "
                                    f"({slot['attempt'] + 1} attempts)")
                    issue(phase, agent, slot["text"], slot["attempt"] + 1, slot["refusals"])
                self.sleep(self.poll)
            return fail(f"ACCORD did not finish within {self.overall_timeout:.0f}s")
        finally:
            spans.close()                                 # the open phase span, however the run ends
            for entry, prior, replies_to, chat, turn in deferred:   # under accord.task, after the run
                record_turn(entry, prior, trace["index"], chat=chat,
                            replies_to=log.sources(replies_to) if isinstance(replies_to, list) else replies_to)
                if turn is not None:
                    turn.ids = last_turn_ids()
                trace["index"] += 1
