"""CONCORD for the bridge: drives the real upstream concord-initiator 0.2.0 script as a subprocess.
Every script call goes through `skill_calls.run_skill_script`, so SCOPE lists CONCORD as activated.

    runner = ConcordScriptRunner(HttpBus("http://bus:8080"), agents=(...), state_path="/data/concord-state.json")
    payload = runner.run(topic, context, x_reject, x_ideal)     # blocks until the run ends or times out
"""
from __future__ import annotations

import json
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from accord_runner import LIVE_TURN_BUDGET
from observability import (INITIATOR, bridge_records_agent_turns, last_turn_ids, note_requests, record_turn,
                           task_span, traced)
from protocol_context import ProtocolLog, concord_reply_text
from skill_calls import ScriptRun, concord02_path, run_skill_script
import turn_text

# The candidate format; CONCORD 0.2 enforces it via `--schema` (a JSON Schema object).
DEFAULT_SCHEMA = {"type": "string",
                  "description": "a recommendation: the option chosen and the conditions attached to it, in one or two sentences"}

_SKILL = "l9-concord-initiator"


# --------------------------------------------------------------------------
# parse_output: what one `concord_initiator.py` call printed on stdout
# --------------------------------------------------------------------------

@dataclass
class ScriptStep:
    status: Optional[str]                       # SEND | NONE | ASK | ERROR | None
    blocks: List[Tuple[List[str], str]] = field(default_factory=list)   # (recipients, text) per `--- to:` block
    phase: Optional[str] = None                  # from a literal `Phase: X` line (`init`, `status`);
                                                 # `handle`/`mark-missing` never print one, see `_phase_from_blocks`
    outcome: Optional[str] = None                # SUCCESS | BEST_EFFORT | None
    complete: bool = False                       # the call's own NEXT text says "the run is over"
    state_path: Optional[str] = None             # from `init`'s `State: <path>` line


_STATUS_RE = re.compile(r"^STATUS:\s*(SEND|NONE|ASK|ERROR)\s*$", re.M)
_STATE_RE = re.compile(r"^State:\s*(\S.*?)\s*$", re.M)
_PHASE_RE = re.compile(r"^Phase:\s*([A-Za-z]+)(?:\s*—\s*(\S+))?", re.M)   # "Phase: Complete — SUCCESS"
_BLOCK_RE = re.compile(r"^--- to:\s*(.+?)\r?\n", re.M)
_OUTCOME_RE = re.compile(r"RUN COMPLETE:\s*outcome\s+(SUCCESS|BEST_EFFORT)")
# Not a bare "RUN COMPLETE" substring check: every ordinary SEND/ASK call's NEXT text already mentions that
# phrase as a reminder, which is not the run finishing. "the run is over" is said only by the completing call.
_COMPLETE_RE = re.compile(r"the run is over", re.I)


def parse_output(stdout: str) -> ScriptStep:
    """One `concord_initiator.py` call's stdout: the status line, every `--- to:` block (recipients, text),
    the `Phase:` line when there is one, whether the run is finished, and the outcome when it is present in
    this stdout (on the call that completes the run with something left to relay, the outcome is on stderr
    instead; see `ConcordScriptRunner.run`'s `advance`, which asks again with an empty-input `handle` call)."""
    status_m = _STATUS_RE.search(stdout)
    state_m = _STATE_RE.search(stdout)
    phase_m = _PHASE_RE.search(stdout)
    outcome_m = _OUTCOME_RE.search(stdout)

    blocks: List[Tuple[List[str], str]] = []
    marks = list(_BLOCK_RE.finditer(stdout))
    for i, m in enumerate(marks):
        recipients = [r.strip() for r in m.group(1).split(",") if r.strip()]
        start = m.end()
        end = marks[i + 1].start() if i + 1 < len(marks) else len(stdout)
        blocks.append((recipients, stdout[start:end].rstrip("\n")))

    return ScriptStep(
        status=status_m.group(1) if status_m else None,
        blocks=blocks,
        phase=(phase_m.group(1) if phase_m else None),
        outcome=(phase_m.group(2) if phase_m and phase_m.group(2) else (outcome_m.group(1) if outcome_m else None)),
        complete=bool(_COMPLETE_RE.search(stdout)),
        state_path=(state_m.group(1) if state_m else None),
    )


# --------------------------------------------------------------------------
# the finished run's own report ("RUN COMPLETE: outcome ...") -- stdout of the
# trailing empty-input `handle` call, or stderr of the completing one
# --------------------------------------------------------------------------

_REPORT_RE = re.compile(
    r"RUN COMPLETE: outcome (?P<outcome>SUCCESS|BEST_EFFORT)\.\s*"
    r"Winning candidate (?P<wid>\S+) \(proposed by (?P<wby>\S+)\): (?P<wcand>.+?)\s*"
    r"Final scores: (?P<scores>.+?) \(threshold",
    re.S,
)
_SCORE_ENTRY_RE = re.compile(r"(\S+) (no reply|-?\d+\.\d+)")

# The script's own answer to "who are we still waiting on" (NEXT text on a STATUS: NONE call). Used instead
# of `--- to:` recipients, which are noisy: a delivery is resent to a straggler on every call until it acks.
_WAITING_RE = re.compile(r"Wait for a reply from:\s*([^.\n]+)\.")


def _waiting_for(stdout: str) -> Optional[List[str]]:
    m = _WAITING_RE.search(stdout)
    if not m:
        return None
    return [a.strip() for a in m.group(1).split(",") if a.strip()]


def _parse_report(text: str) -> Optional[Dict[str, Any]]:
    m = _REPORT_RE.search(text)
    if not m:
        return None
    scores = {a: (None if v == "no reply" else float(v)) for a, v in _SCORE_ENTRY_RE.findall(m.group("scores"))}
    return {
        "outcome": m.group("outcome"),
        "winning_candidate": {"id": m.group("wid"), "by": m.group("wby"), "candidate": m.group("wcand")},
        "normalised_scores": scores,
    }


# --------------------------------------------------------------------------
# `status`'s own account of the run (read-only), used only to decide a mark-missing sweep (see `run`)
# --------------------------------------------------------------------------

_STATUS_PHASE_RE = re.compile(r"^Phase:\s*(\S+)", re.M)
# Only the text format's "Awaiting replies:" section gives the exact candidate ids a Score-phase agent still
# owes; `status --format json` omits that per-agent breakdown. Anchor/Seed/Repair bullets never carry a
# "(candidates: ...)" suffix, so `cids` is `None` there.
_AWAIT_HEADER_RE = re.compile(r"^Awaiting replies:\s*$", re.M)
_AWAIT_LINE_RE = re.compile(r"^\* (\S+)(?: \(candidates: ([^)]*)\))?\s*$")


def _owed_pairs(status_text: str) -> Dict[str, List[str]]:
    """{agent: [candidate ids]} from `status`'s "Awaiting replies:" section. Empty (not absent) for an
    awaited agent whose line carries no "(candidates: ...)" (Anchor/Seed/Repair)."""
    header_m = _AWAIT_HEADER_RE.search(status_text)
    owed: Dict[str, List[str]] = {}
    if not header_m:
        return owed
    started = False
    for line in status_text[header_m.end():].splitlines():
        if not line.strip():
            if started:
                break
            continue   # the blank line printed right after the "Awaiting replies:" header itself
        m = _AWAIT_LINE_RE.match(line)
        if not m:
            break      # "(none)" / "(none -- broadcast to all participants)": nothing to collect
        started = True
        agent, cids = m.group(1), m.group(2)
        owed[agent] = [c.strip() for c in cids.split(",") if c.strip()] if cids else []
    return owed


# --------------------------------------------------------------------------
# a readable transcript of the run, from the bus messages the bridge itself posted and fetched
# --------------------------------------------------------------------------

_REPLY_DOC_RE = re.compile(r"<(concord-(?:anchor|candidate|score)-reply)\b[^>]*>.*?</\1\s*>", re.S)


def _round_of(cid: str) -> int:
    if cid.startswith("r") and "-" in cid and cid[1:cid.index("-")].isdigit():
        return int(cid[1:cid.index("-")])
    return 0


def _build_transcript(bus_messages: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    anchors: Dict[str, Tuple[float, float]] = {}
    candidates: Dict[str, Dict[str, Any]] = {}
    messages: List[Dict[str, Any]] = []
    # Reply docs carry no id, so a score-reply seen again via a later relay is recognised by (agent, the
    # exact set of candidate ids it rates) -- two submissions share that pair only in the same round.
    seen_scores: set = set()
    for m in bus_messages:
        text = m.get("text") or ""
        for doc_m in _REPLY_DOC_RE.finditer(text):
            try:
                root = ET.fromstring(doc_m.group(0))
            except ET.ParseError:
                continue
            agent = root.get("agent") or m.get("from")
            if not agent:
                continue
            if root.tag == "concord-anchor-reply":
                rej, ide = root.find("raw_reject"), root.find("raw_ideal")
                if rej is not None and ide is not None and agent not in anchors:
                    anchors[agent] = (float(rej.text), float(ide.text))
                    messages.append({"sender_handle": agent, "kind": "anchor", "content": doc_m.group(0)})
            elif root.tag == "concord-candidate-reply":
                cid, cand_el, rat_el = root.get("id"), root.find("candidate"), root.find("rationale")
                if cid and cand_el is not None and cid not in candidates:
                    candidate_text = (cand_el.text or "").strip()
                    rationale = (rat_el.text or "").strip() if rat_el is not None else ""
                    candidates[cid] = {"by": agent, "candidate": candidate_text, "rationale": rationale,
                                       "round": _round_of(cid)}
                    messages.append({"sender_handle": agent, "kind": "candidate", "candidate_id": cid,
                                     "content": f"Proposal {cid}: {candidate_text}\nRationale: {rationale}"})
            elif root.tag == "concord-score-reply":
                parts, cids = [], []
                for sc in root.findall("score"):
                    cid, raw_el, reas_el = sc.get("candidate_id"), sc.find("raw"), sc.find("reasoning")
                    if cid and raw_el is not None:
                        reasoning = (reas_el.text or "").strip() if reas_el is not None else ""
                        parts.append(f"{cid}: {reasoning}")
                        cids.append(cid)
                key = (agent, tuple(sorted(cids)))
                if parts and key not in seen_scores:
                    seen_scores.add(key)
                    messages.append({"sender_handle": agent, "kind": "scores", "content": "Ratings:\n" + "\n".join(parts)})
    return {"anchors": anchors, "candidates": candidates, "messages": messages}


# --------------------------------------------------------------------------
# SCOPE phase spans: inferred from the request tag inside a freshly-issued (`<instructions>`-bearing) block,
# since `handle`/`mark-missing` never print a literal `Phase:` line.
# --------------------------------------------------------------------------

_PHASE_TAGS = (
    ("<concord-repair", "repair"),
    ("<concord-score", "score"),
    ("<concord-propose-seed", "seed"),
    ("<concord-anchor", "anchor"),
)


# The request kinds an agent's reply answers, newest first wins: a candidate reply answers a seed or a repair request.
_REPLY_ANSWERS = {"concord-anchor-reply": ("anchor",), "concord-candidate-reply": ("repair", "seed"),
                  "concord-score-reply": ("score", "repair")}


_SHOWN_KIND_RE = re.compile(r"^CONCORD (anchor|seed|score|repair)\b", re.M)


def _block_kind(shown: str) -> Optional[str]:
    """The kind of request (anchor/seed/score/repair) in a block's SCOPE text (turn_text.concord_block_text), or
    None: a relay of other agents' replies ("Forwarded: ...") asks nothing."""
    m = _SHOWN_KIND_RE.search(shown or "")
    return m.group(1) if m else None


def _phase_from_blocks(blocks: Sequence[Tuple[List[str], str]]) -> Optional[str]:
    for _, text in blocks:
        if "<instructions>" not in text:
            continue
        for tag, name in _PHASE_TAGS:
            if tag in text:
                return name
    return None


class _PhaseSpans:
    def __init__(self) -> None:
        self.stack, self.current = ExitStack(), None

    def enter(self, name: Optional[str]) -> None:
        if name is None or name == self.current:
            return
        self.stack.close()
        self.stack.enter_context(task_span(name))
        self.current = name

    def close(self) -> None:
        self.stack.close()


# --------------------------------------------------------------------------
# the runner
# --------------------------------------------------------------------------

class ConcordScriptRunner:
    """Drives the real concord-initiator 0.2.0 script.

        runner = ConcordScriptRunner(bus, agents=("financeguard", ...), state_path="/data/concord-state.json")
        payload = runner.run(topic, context, x_reject, x_ideal)

    `params` (passed to `run`) may carry `tau` (`--satisfaction-threshold`, default 0.6), `B` (the repair
    budget, `--budget`; omitted -> the script's own default of 8), and `reply_timeout` (seconds of bus
    silence before a still-awaited agent is given up on with `mark-missing`; default 30.0).
    """

    def __init__(self, bus, agents: Sequence[str], me: str = "bridge", state_path: Optional[str] = None,
                 poll_seconds: float = 1.0, overall_timeout: float = 1500.0,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep) -> None:
        self.bus, self.agents, self.me = bus, tuple(agents), me
        self.state_path, self.poll, self.overall_timeout = state_path, poll_seconds, overall_timeout
        self.clock, self.sleep = clock, sleep
        # A caller that sets `runner.announce = ...` (the SCOPE "session started" hook) gets it called
        # once, at the top of `run()`.
        self.announce: Optional[Callable[[], None]] = None

    # -- one script call, with the global constraint that a hung call must never take the run down with it --

    def _call(self, args: List[str], stdin: str = "") -> Tuple[Optional[ScriptRun], Optional[str]]:
        try:
            run = run_skill_script(_SKILL, concord02_path("initiator"), args, stdin=stdin)
        except subprocess.TimeoutExpired as exc:
            return None, f"{args[0]} timed out after {exc.timeout}s"
        if run.exit_code != 0:
            return run, (run.stderr or run.stdout or "the script exited non-zero").strip()
        return run, None

    @traced("task", "concord")
    def run(self, topic: Dict[str, Any], context: str, x_reject: str, x_ideal: str,
            params: Optional[Dict[str, Any]] = None, on_started: Optional[Callable[[str], None]] = None,
            agents: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """Traced entry point: everything happens in `_run`, nested under the `concord.task` span this opens,
        so SCOPE's span tree nests the sub-phase and `run_skill_script` spans under it."""
        return self._run(topic, context, x_reject, x_ideal, params, on_started, agents)

    def _run(self, topic: Dict[str, Any], context: str, x_reject: str, x_ideal: str,
             params: Optional[Dict[str, Any]] = None, on_started: Optional[Callable[[str], None]] = None,
             agents: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        if self.announce:
            self.announce()
        params = params or {}
        agents = list(agents or self.agents)          # this run's participants
        tau = params.get("tau", 0.6)
        reply_timeout = float(params.get("reply_timeout", 30.0))

        init_args = ["init", "--quiet", "--agents", ",".join(agents),
                     "--satisfaction-threshold", str(tau),
                     "--schema", json.dumps(DEFAULT_SCHEMA, ensure_ascii=False, sort_keys=True),
                     "--context", context, "--x-reject", x_reject, "--x-ideal", x_ideal]
        if self.state_path:
            init_args += ["--state", self.state_path]
        if params.get("B") is not None:
            init_args += ["--budget", str(params["B"])]

        run, err = self._call(init_args)
        if err is not None:
            return self._failed(topic, context, agents, None, f"init failed: {err}")
        step = parse_output(run.stdout)
        state_path = step.state_path
        if not state_path:
            return self._failed(topic, context, agents, None, "init did not report a state path")
        state_id = Path(state_path).stem.rsplit("-", 1)[-1]
        if on_started:
            try:
                on_started(state_id)
            except Exception:
                pass

        phases, collected, bus_cursor = _PhaseSpans(), [], self.bus.last()
        collected_seqs: set = set()
        awaited: set = set()
        started = self.clock()
        last_activity = started
        report: Optional[Dict[str, Any]] = None
        failure: Optional[str] = None

        said: Dict[str, Any] = {"live": True, "later": [], "phase": None, "order": 0}   # the bridge's SCOPE turns
        agent_turns = bridge_records_agent_turns()        # each reply recorded here as the agent's turn, model call too
        asked: Dict[Tuple[str, Optional[str]], Tuple[int, Any, str]] = {}   # (agent, kind) -> (order, span ids, text)
        log = ProtocolLog("CONCORD", topic or context, INITIATOR)   # each turn's SCOPE input (protocol_context.py)

        def say(display: str, recipients: Sequence[str] = ()) -> Optional[Tuple[str, str]]:
            """One bridge turn in SCOPE's Conversation tab (the agents' own turns come from their processes), its
            input the run's context so far. Like ACCORD's turns: recorded as they happen while SCOPE takes spans
            quickly, else after the run, so a slow collector never holds up the negotiation. Returns the turn's
            (span id, trace id), or None when it was not recorded now."""
            phase = phases.current or ""
            if phase != said["phase"]:
                if said["phase"]:
                    log.phase_done(said["phase"])
                said["phase"] = phase
            prior = log.context(phase, recipients)
            log.add_request(phase, display)
            if not said["live"]:
                said["later"].append(({"request": display, "display": display}, prior, None, False))
                return None
            began = time.monotonic()
            record_turn({"request": display, "display": display}, prior)
            if time.monotonic() - began > LIVE_TURN_BUDGET:
                said["live"] = False
            return last_turn_ids()

        def agent_said(agent: str, text: str) -> None:
            """SCOPE_AGENT_TURNS=bridge: one turn for `agent`'s reply (input: the block it answers; output: its reply,
            in plain text), linked to that block's turn, with a model-call span, so SCOPE reads its claims."""
            doc = _REPLY_DOC_RE.search(text)
            if not agent or not doc:                       # an ack or relay is plumbing, not something said
                return
            # The request it answers: the newest of its kinds sent to this agent (a later block to the same agent
            # can go out before this reply is read), else the newest block of any kind.
            kinds = _REPLY_ANSWERS.get(doc.group(1), ())
            mine = [(v, k) for (a, k), v in asked.items() if a == agent]
            pick = max((p for p in mine if p[1] in kinds), default=None, key=lambda p: p[0][0]) \
                or max(mine, default=((0, None, ""), None), key=lambda p: p[0][0])
            (_, ids, request), kind = pick
            entry = {"from": agent, "phase": kind or (kinds[0] if kinds else phases.current or ""), "reply": text,
                     "display": concord_reply_text(text)}
            if not said["live"]:
                said["later"].append((entry, request, ids, True))
                return
            began = time.monotonic()
            record_turn(entry, request, replies_to=ids, chat=True)
            if time.monotonic() - began > LIVE_TURN_BUDGET:
                said["live"] = False

        def post_blocks(blocks: List[Tuple[List[str], str]]) -> None:
            for recipients, text in blocks:
                shown = turn_text.concord_block_text(recipients, text)   # None: a relay of other agents' replies
                ids = say(shown, recipients) if shown else None
                if shown:
                    kind = _block_kind(shown)
                    for r in recipients:
                        said["order"] += 1
                        asked[(r, kind)] = (said["order"], ids, shown)
                if ids:                                   # before the block, so its recipients link their answers
                    note_requests({r: ids for r in recipients})
                    if self.announce:
                        self.announce()
                self.bus.post(self.me, text)

        def advance(run_result: ScriptRun) -> None:
            """Apply one `handle`/`mark-missing` result: post its blocks, track who is still owed a reply,
            and -- once the run is complete -- resolve the actual outcome. If the completing call's report
            is on stderr rather than stdout, ask again with one extra no-input `handle` call."""
            nonlocal report
            step = parse_output(run_result.stdout)
            phases.enter(_phase_from_blocks(step.blocks))
            post_blocks(step.blocks)
            # Re-sync from the script's own answer (a STATUS: NONE call's NEXT text): a block's recipients
            # can include agents who owe nothing more, so that is not used to guess who is still awaited.
            waiting = _waiting_for(run_result.stdout)
            if waiting is not None:
                awaited.clear()
                awaited.update(waiting)
            if step.complete and report is None:
                parsed = _parse_report(run_result.stdout) or _parse_report(run_result.stderr)
                if parsed is None:
                    extra, extra_err = self._call(["handle", "--state", state_path], stdin="")
                    if extra_err is None:
                        parsed = _parse_report(extra.stdout)
                report = parsed

        def sweep_missing() -> None:
            """A still-awaited agent has gone bus-silent for `reply_timeout`. Ask `status` (read-only) what
            it is actually waiting on, rather than guessing a candidate id: `mark-missing` is only ever valid
            in the Score phase. In Anchor, Seed and Repair there is no honest (agent, candidate) pair to
            offer, so this ends the run with a clear reason instead of looping until `overall_timeout`."""
            nonlocal failure
            status_run, status_err = self._call(["status", "--state", state_path])
            if status_err is not None:
                return  # transient status failure: leave `awaited` as is and try again once more accrues
            phase_m = _STATUS_PHASE_RE.search(status_run.stdout)
            phase = phase_m.group(1) if phase_m else None
            if phase == "Score":
                for agent, cids in sorted(_owed_pairs(status_run.stdout).items()):
                    for cid in cids:
                        if self.clock() - started >= self.overall_timeout:
                            return
                        run, err = self._call(["mark-missing", agent, cid, "--state", state_path])
                        if err is None:
                            advance(run)
                            if report is not None:
                                return
            elif phase in ("Anchor", "Seed", "Repair"):
                failure = (f"{', '.join(sorted(awaited))} stayed silent past the {reply_timeout:g}s reply "
                           f"timeout during {phase}, which has no (agent, candidate) pair mark-missing can "
                           "honestly use; ending the run now rather than waiting out the overall timeout.")
            # phase in (None, "Complete"): status didn't parse, or the run finished just now; `handle` settles it.

        # The first call: no input, prints the Anchor message.
        run, err = self._call(["handle", "--state", state_path], stdin="")
        if err is not None:
            return self._failed(topic, context, agents, state_id, f"handle failed: {err}")
        advance(run)

        while report is None and failure is None and self.clock() - started < self.overall_timeout:
            msgs, fetched_cursor = self.bus.fetch(bus_cursor)
            # A whole batch is fetched each time but only one message is consumed per iteration, so collect
            # each bus message once by its own stable `seq` or the transcript would hold duplicates.
            for msg in msgs:
                seq = msg.get("seq")
                if seq not in collected_seqs:
                    collected_seqs.add(seq)
                    collected.append(msg)
            theirs = [m for m in msgs if m.get("from") != self.me]
            if theirs:
                # Catching up on a backlog is not silence: a real reply still waiting its turn in the queue
                # must never be mistaken for that agent having gone quiet.
                last_activity = self.clock()
                # One message per iteration, not the whole batch, so a large batch cannot delay the
                # overall-timeout check below; the rest of `theirs` is fetched again next time around.
                m = theirs[0]
                bus_cursor = m["seq"]
                text = m.get("text") or ""
                if "<concord-" not in text:
                    # Noise from before this run (e.g. a late ACCORD reply): handing it to `handle` would
                    # still "work" but costs a recorded span with nothing CONCORD-related in it.
                    pass
                else:
                    awaited.discard(m.get("from"))
                    log.add_reply(m.get("from") or "", phases.current or "", concord_reply_text(text))
                    if agent_turns:
                        agent_said(m.get("from") or "", text)
                    run, err = self._call(["handle", "--state", state_path], stdin=text)
                    if err is not None:
                        failure = f"handle failed: {err}"
                        break
                    advance(run)
            else:
                bus_cursor = fetched_cursor
                if awaited and (self.clock() - last_activity) >= reply_timeout:
                    sweep_missing()
                    last_activity = self.clock()
            if report is not None or failure is not None:
                break
            self.sleep(self.poll)

        phases.enter("stop" if report is not None else None)
        if report is not None:
            say(turn_text.concord_result_text(report, tau))
        phases.close()
        for entry, prior, replies_to, chat in said["later"]:   # under concord.task, after the run
            record_turn(entry, prior, replies_to=replies_to, chat=chat)

        if failure is not None:
            return self._failed(topic, context, agents, state_id, failure)
        if report is None:
            return self._failed(topic, context, agents, state_id, "bridge timed out waiting for the run to finish",
                                timed_out=True)

        tr = _build_transcript(collected)
        rounds = max((c["round"] for c in tr["candidates"].values()), default=0)
        outcome = report["outcome"]
        status = "session_complete" if outcome == "SUCCESS" else "session_best_effort_no_public_summary"
        plan = {"protocol": "CONCORD", "outcome": outcome, "winning_candidate": report["winning_candidate"],
                "normalised_scores": report["normalised_scores"], "repair_rounds": rounds}
        return {"topic": topic, "protocol": "CONCORD", "coordination_session_id": state_id,
                "session": {"state": outcome, "status": status, "reason": None},
                "plan": plan, "messages": tr["messages"], "expected_agents": agents,
                "context": context, "status": status}

    @staticmethod
    def _failed(topic: Dict[str, Any], context: str, agents: List[str], state_id: Optional[str], reason: str,
               timed_out: bool = False) -> Dict[str, Any]:
        status = "bridge_timeout_no_public_summary" if timed_out else "session_failed_no_public_summary"
        plan = {"protocol": "CONCORD", "outcome": None, "winning_candidate": None, "normalised_scores": {},
                "repair_rounds": 0}
        return {"topic": topic, "protocol": "CONCORD", "coordination_session_id": state_id,
                "session": {"state": None, "status": status, "reason": {"reason": reason}},
                "plan": plan, "messages": [], "expected_agents": agents,
                "context": context, "status": status}
