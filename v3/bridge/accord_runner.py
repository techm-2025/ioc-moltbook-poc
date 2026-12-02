"""ACCORD initiator for the bridge: establish shared intent before the CONCORD run.

ACCORD is orchestrated by one deterministic merge script (upstream `accord_initiator.py`, vendored), driven here as a
subprocess so its own state file, delivery checks and merge rules stay exactly as published. The bridge only moves
messages: it sends each phase request to the addressed agent over the bus, hands the agent's reply back to the script
unedited, and sends whatever the script says is next. When the script reports LOCKED it returns the Intent Contract.

    runner = AccordRunner(bus, agents, script_path, state_path)
    result = runner.run(task, key_terms, required_knowledge, objective_clauses)
    result["status"]    # "locked" or "failed"
    result["contract"]  # roster, problem_frame, glossary, verifiable_objective, flagged_items

Request/reply envelopes (see hermes/.../concord_room/accord.py):
    <accord-request to="<agent>" id="<phase>:<agent>:<attempt>"> ... </accord-request>
    <accord-reply   from="<agent>" id="<phase>:<agent>:<attempt>"> ... </accord-reply>
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("accord_runner")

_REPLY = re.compile(r'\A<accord-reply from="([A-Za-z0-9_-]{1,64})" id="([^"\n]{1,200})">\n(.*)\n</accord-reply>\s*\Z', re.S)


class AccordCliError(Exception):
    """The merge script refused a command (`ok: false`); `hint` is its `next` line."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


def find_script(explicit: str = "") -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (explicit, os.environ.get("ACCORD_SCRIPT", ""), os.path.join(here, "_vendor", "accord", "accord_initiator.py"),
              os.path.join(here, "..", "vendor", "accord", "accord_initiator.py")):
        if p and os.path.isfile(p):
            return os.path.abspath(p)
    raise FileNotFoundError("accord_initiator.py not found (vendor/accord)")


def wrap_request(to: str, req_id: str, text: str) -> str:
    return f'<accord-request to="{to}" id="{req_id}">\n{text}\n</accord-request>'


def parse_reply(text: str) -> Optional[Tuple[str, str, str]]:
    """(agent, request id, reply body) of an <accord-reply> bus message, else None."""
    m = _REPLY.match(text.strip())
    return (m.group(1), m.group(2), m.group(3)) if m else None


def render_contract(contract: Dict[str, Any], max_atoms: int = 12) -> str:
    """The locked Intent Contract as plain text for the CONCORD `context`."""
    lines: List[str] = []
    atoms = contract.get("problem_frame") or []
    if atoms:
        lines.append("Shared problem frame (agreed by the agents, with how many stated each):")
        for a in atoms[:max_atoms]:
            note = "" if a.get("support", 1) > 1 else " [stated by one agent only]"
            lines.append(f"- {a.get('text')}{note}")
    gloss = [g for g in (contract.get("glossary") or []) if g.get("term")]
    if gloss:
        lines.append("Glossary:")
        for g in gloss:
            lines.append(f"- {g.get('term')}: {g.get('definition') or g.get('unit') or g.get('status')}")
    checks = (contract.get("verifiable_objective") or {}).get("checks") or []
    if checks:
        lines.append("Acceptance checks (who verifies what):")
        for c in checks:
            lines.append(f"- {c.get('criterion')} (assigned to {c.get('assigned_to')})")
    flagged = contract.get("flagged_items") or []
    if flagged:
        lines.append("Flagged, not resolved: " + "; ".join(str(f) for f in flagged))
    return "\n".join(lines)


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

    # ------------------------------------------------------------------ the merge script

    def _cli(self, *args: str) -> Dict[str, Any]:
        env = dict(os.environ, ACCORD_EMBEDDING=os.environ.get("ACCORD_EMBEDDING", "off"))
        os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
        cmd = [self.python, self.script, "--state", self.state_path, *args]
        if env["ACCORD_EMBEDDING"].lower() == "litellm":          # same script, similarity from the proxy's embedding model
            cmd = [self.python, os.path.join(os.path.dirname(os.path.abspath(__file__)), "accord_embed.py"), *cmd[1:]]
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
        for line in (proc.stderr or "").splitlines():
            if line.startswith("accord_embed:"):                   # the embedding endpoint failed and text matching was used
                print(f"[ACCORD] {line}", flush=True)
        try:
            out = json.loads(proc.stdout)
        except json.JSONDecodeError:
            raise AccordCliError(f"unreadable output (exit {proc.returncode}): {(proc.stdout or proc.stderr)[:300]}")
        if not out.get("ok"):
            raise AccordCliError(str(out.get("error", "error")), str(out.get("next", "")))
        return out["data"]

    def _move_past_clarify(self) -> Tuple[str, Dict[str, str]]:
        """Leave a CLARIFY that did not resolve every ambiguous term, and issue the VERIFY requests.

        The upstream self-driving `handle` infers the phase from its state, and while `clarify_terms` is non-empty it
        keeps answering "clarify" with nobody left to ask: it never reaches VERIFY. That happens when a term is still
        ambiguous after the clarification round. The term stays `flagged` in the glossary (and so in the contract); we
        record the fact as a defect, clear the pending list the way a resolved CLARIFY would, and ask the script for
        the next action. The vendored script itself is not modified.
        """
        import importlib.util
        from pathlib import Path
        spec = importlib.util.spec_from_file_location("accord_initiator_vendored", self.script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        if os.environ.get("ACCORD_EMBEDDING", "off").lower() == "litellm":      # same similarity as the subprocess calls
            import accord_embed
            accord_embed.install(mod)
        with mod.locked_state(Path(self.state_path)) as st:
            left = sorted({str(c.get("term")) for c in st.get("clarify_terms") or []})
            st["clarify_terms"] = []
            st["defects"].append(f"clarify_unresolved: {', '.join(left)}")
            action = mod.current_action(st)
            mod._mark_issued(st, action["phase"], list(action["messages"]), action["messages"])
        logger.warning("ACCORD: CLARIFY left %s ambiguous; moving on to %s with the term(s) flagged", left, action["phase"])
        return action["phase"], action["messages"]

    # ------------------------------------------------------------------ the run

    def run(self, task: str, key_terms: Sequence[str], required_knowledge: Sequence[str],
            objective_clauses: Sequence[str]) -> Dict[str, Any]:
        rk, oc = json.dumps(list(required_knowledge)), json.dumps(list(objective_clauses))
        if os.path.exists(self.state_path):
            os.remove(self.state_path)                    # one session per file; `init` resets it anyway
        cursor = self.bus.last()
        transcript: List[Dict[str, str]] = []
        pending: Dict[Tuple[str, str], Dict[str, Any]] = {}   # (phase, agent) -> {text, sent, attempt, refusals}

        def issue(phase: str, agent: str, text: str, attempt: int = 0, refusals: int = 0) -> None:
            rid = f"{phase}:{agent}:{attempt}"
            self.bus.post(self.me, wrap_request(agent, rid, text))
            pending[(phase, agent)] = {"text": text, "sent": self.clock(), "attempt": attempt, "refusals": refusals}
            transcript.append({"to": agent, "phase": phase, "request": text})

        def issue_all(phase: str, messages: Dict[str, str]) -> None:
            for agent, text in messages.items():
                issue(phase, agent, text)

        def fail(why: str, **extra: Any) -> Dict[str, Any]:
            logger.error("ACCORD failed: %s", why)
            return {"status": "failed", "error": why, "contract": None, "transcript": transcript, **extra}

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
                transcript.append({"from": agent, "phase": phase, "reply": body})
                try:
                    out = self._cli("handle", "--agent", agent, "--reply", body, "--required-knowledge", rk,
                                    "--objective-clauses", oc)
                except AccordCliError as exc:
                    if slot["refusals"] >= self.max_refusals:
                        return fail(f"{agent} could not give a valid {phase} reply: {exc}")
                    note = f"\n\nREFUSED: {exc}. Nothing was recorded.\nNEXT: {exc.hint or 'answer again in the shape the handler specifies.'}"
                    issue(phase, agent, slot["text"].split("\n\nREFUSED:")[0] + note, slot["attempt"] + 1, slot["refusals"] + 1)
                    continue
                del pending[(phase, agent)]
                if out.get("status") == "LOCKED":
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
