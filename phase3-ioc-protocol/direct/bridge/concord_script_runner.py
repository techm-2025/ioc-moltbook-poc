"""The bridge as CONCORD initiator, driving the real upstream concord-initiator 0.2.0 script
(`concord02_path("initiator")`) as a subprocess. (It replaced the 0.3.0 `ConcordRunner`, which ran the vendored
`ioc_concord` 0.3.0 library; both have since been deleted.) Every script call goes through `skill_calls.run_skill_script`
(skill `l9-concord-initiator`), so SCOPE lists CONCORD as activated for the run.

    runner = ConcordScriptRunner(HttpBus("http://bus:8080"), agents=(...), state_path="/data/concord-state.json")
    payload = runner.run(topic, context, x_reject, x_ideal)     # blocks until the run ends or times out

`payload` keeps the shape `bridge_service`/`summariser` already read from `ConcordRunner.run()` --
`topic, protocol, coordination_session_id, session, plan, messages, expected_agents, context, status`
-- minus `concord_run` (that is SCOPE's 0.3 run-replay record; the 0.2 script's own state file plays that
role for the 0.2 protocol, so there is nothing to replay here).

`init`, `handle` and `mark-missing` drive the run; `watchdog` is never called (`handle` with no input
already gives the same "nudge" and "nothing due" information it would poll for). `status` (read-only --
`cmd_status`'s own docstring: "changes nothing") is called only to decide a mark-missing sweep (see `run`'s
silence-timeout branch): it is the script's own authoritative account of the current phase and exactly
which (agent, candidate) pairs are still owed, read instead of guessed.

How the script's own text is read (`parse_output`), and why it needs a trailing empty-input `handle` call
to see the finished run's outcome on stdout, is explained next to `parse_output` itself.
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

from observability import task_span, traced
from skill_calls import ScriptRun, concord02_path, run_skill_script

# Reused verbatim from the 0.3 runner: the candidate format the bridge has always asked for. CONCORD 0.2
# enforces it via `--schema` (a JSON Schema object), unlike 0.3's free-form `candidate_schema` string, but
# the text itself -- what the agents read as the format -- is unchanged.
DEFAULT_SCHEMA = {"type": "string",
                  "description": "a recommendation: the option chosen and the conditions attached to it, in one or two sentences"}

_SKILL = "l9-concord-initiator"


# --------------------------------------------------------------------------
# parse_output: what one `concord_initiator.py` call printed on stdout
# --------------------------------------------------------------------------

@dataclass
class ScriptStep:
    status: Optional[str]                       # SEND | NONE | ASK | ERROR | None (no STATUS: line at all, e.g. `init`)
    blocks: List[Tuple[List[str], str]] = field(default_factory=list)   # (recipients, text) per `--- to:` block
    phase: Optional[str] = None                  # from a literal `Phase: X` line (`init` without --quiet, `status`);
                                                 # `handle`/`mark-missing` never print one -- the runner infers the
                                                 # phase it is in from the request tag inside a fresh (`<instructions>`)
                                                 # block instead, see `_phase_from_blocks` below.
    outcome: Optional[str] = None                # SUCCESS | BEST_EFFORT | None
    complete: bool = False                       # the call's own NEXT text says "the run is over"
    state_path: Optional[str] = None             # from `init`'s `State: <path>` line


_STATUS_RE = re.compile(r"^STATUS:\s*(SEND|NONE|ASK|ERROR)\s*$", re.M)
_STATE_RE = re.compile(r"^State:\s*(\S.*?)\s*$", re.M)
_PHASE_RE = re.compile(r"^Phase:\s*([A-Za-z]+)(?:\s*—\s*(\S+))?", re.M)   # "Phase: Complete — SUCCESS"
_BLOCK_RE = re.compile(r"^--- to:\s*(.+?)\r?\n", re.M)
_OUTCOME_RE = re.compile(r"RUN COMPLETE:\s*outcome\s+(SUCCESS|BEST_EFFORT)")
# Not a bare "RUN COMPLETE" substring check: the standing NEXT instructions on every ordinary SEND/ASK call
# already say "...the script prints RUN COMPLETE." as a general reminder, which is not the run finishing.
# The call that completes the run -- whether or not it still has something to relay -- always says, in its
# own NEXT text, that "the run is over"; that phrase is what `complete` keys off.
_COMPLETE_RE = re.compile(r"the run is over", re.I)


def parse_output(stdout: str) -> ScriptStep:
    """What a `concord_initiator.py` call's stdout says: the status line, every `--- to:` block (recipients,
    text -- the text stops right before the next `--- to:` line, or at the end of stdout), the `Phase:` line
    when there is one, whether the run is finished (the call's own NEXT text says "the run is over", so this
    is true as soon as the completing `handle` call returns, even before the report text itself is in
    hand -- not a bare "RUN COMPLETE" substring check: the standing NEXT text on every ordinary SEND/ASK
    call already contains that phrase, as a reminder of what to watch for, which is not the run ending), and
    the outcome when `RUN COMPLETE: outcome SUCCESS.`/`BEST_EFFORT.` is actually present in this stdout (it
    is not, on the call that completes the run with something left to relay -- the script's full report
    goes to stderr there; see `ConcordScriptRunner.run`'s `advance`, which asks for it again with an
    empty-input `handle` call whose stdout always carries it, once stdout alone says the run is complete but
    not yet what the outcome was)."""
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

# The script's own, authoritative answer to "who are we still waiting on" (its NEXT text on a STATUS: NONE
# call, e.g. "Wait for a reply from: a, b."). Used in place of guessing it from `--- to:` recipients: those
# are noisy on their own (a delivery still gets re-sent, to agents who have not yet acked it, on every call
# until they do -- harmless, since an ack is never counted as a reply, but it means "was a recipient" is not
# "is still owed a reply").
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
# `status`'s own account of the run, used only to decide a mark-missing sweep (see `run`): `cmd_status` /
# `render_status` changes nothing (its own docstring: "Look at a run without changing it"), so it is safe to
# call at any time, as often as needed.
# --------------------------------------------------------------------------

_STATUS_PHASE_RE = re.compile(r"^Phase:\s*(\S+)", re.M)
# The default (text) format's "Awaiting replies:" section is the only place the script prints the exact
# candidate ids a Score-phase agent still owes (`render_status`'s `owed` dict; `status --format json` omits
# it -- its JSON only carries `phase`/`awaiting`/`messages`, the last being the one broadcast message text,
# not a per-agent breakdown). Anchor/Seed/Repair bullets never carry a "(candidates: ...)" suffix (`owed` is
# only ever populated for the "Score" phase in `current_action`), so `cids` is `None` there.
_AWAIT_HEADER_RE = re.compile(r"^Awaiting replies:\s*$", re.M)
_AWAIT_LINE_RE = re.compile(r"^\* (\S+)(?: \(candidates: ([^)]*)\))?\s*$")


def _owed_pairs(status_text: str) -> Dict[str, List[str]]:
    """{agent: [candidate ids]} exactly as `status`'s "Awaiting replies:" section lists them -- never guessed.
    Empty (not absent) for an awaited agent whose line carries no "(candidates: ...)" (Anchor/Seed/Repair)."""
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
# a readable transcript of the run, from the bus messages the bridge itself posted and fetched (CONCORD
# 0.2's wire tags -- `concord-anchor-reply`, `concord-candidate-reply`, `concord-score-reply` -- are not the
# 0.3 tags the deleted 0.3 runner's transcript parsed, so this is the 0.2 equivalent)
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
    # The deleted 0.3 runner deduped a resend of the same 0.3 doc by its `uuid` attribute; 0.2's
    # reply docs carry no such id, so a score-reply is recognised as the same submission, seen again
    # through a later relay to someone else, by (agent, the exact set of candidate ids it rates) instead
    # -- two submissions from one agent only share that pair when they are the same round's doc.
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
# since `handle`/`mark-missing` never print a literal `Phase:` line (only `init` without `--quiet`, and
# `status`, do -- and the runner calls neither: see the module docstring). Mirrors the deleted 0.3 runner's phase
# spans in spirit (one open `task_span` per protocol stage, closed when the stage changes), simplified: CONCORD 0.2
# makes every phase decision itself, so there is nothing here to shadow-evaluate.
# --------------------------------------------------------------------------

_PHASE_TAGS = (
    ("<concord-repair", "repair"),
    ("<concord-score", "score"),
    ("<concord-propose-seed", "seed"),
    ("<concord-anchor", "anchor"),
)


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
    """Same constructor and `run(...)` signature as the deleted 0.3 `ConcordRunner`; drives the real
    concord-initiator 0.2.0 script.

        runner = ConcordScriptRunner(bus, agents=("financeguard", ...), state_path="/data/concord-state.json")
        payload = runner.run(topic, context, x_reject, x_ideal)

    `params` (passed to `run`, like `ConcordRunner`) may carry `tau` (the satisfaction threshold the 0.2
    script calls `--satisfaction-threshold`; default 0.6, per the task brief -- intentionally not the
    `satisfaction_threshold` key the rest of the bridge uses, which this task's spec gives verbatim),
    `B` (the repair budget, `--budget`; omitted -> the script's own default of 8), and `reply_timeout`
    (seconds of no new bus traffic before a still-awaited agent is given up on with `mark-missing`;
    default 30.0 -- unrelated to any 0.2 script flag, this is purely the runner's own polling knob).
    """

    def __init__(self, bus, agents: Sequence[str], me: str = "bridge", state_path: Optional[str] = None,
                 poll_seconds: float = 1.0, overall_timeout: float = 1500.0,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep) -> None:
        self.bus, self.agents, self.me = bus, tuple(agents), me
        self.state_path, self.poll, self.overall_timeout = state_path, poll_seconds, overall_timeout
        self.clock, self.sleep = clock, sleep
        # Kept for interface parity with ConcordRunner: a caller that sets `runner.announce = ...` after
        # construction (the SCOPE "session started" hook) gets it called once, at the top of `run()`,
        # exactly as ConcordRunner does.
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
        """Thin, traced entry point (see `observability.traced`): everything happens in `_run`, nested under the
        `concord.task` span this opens, so SCOPE's span tree nests the sub-phase and `run_skill_script` spans
        under it, as SCOPE.md's span tree documents. Nothing is replayed afterwards -- there is no
        CONCORD-run-record turn for this protocol version (see the module docstring)."""
        return self._run(topic, context, x_reject, x_ideal, params, on_started, agents)

    def _run(self, topic: Dict[str, Any], context: str, x_reject: str, x_ideal: str,
             params: Optional[Dict[str, Any]] = None, on_started: Optional[Callable[[str], None]] = None,
             agents: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        if self.announce:
            self.announce()
        params = params or {}
        agents = list(agents or self.agents)          # this run's participants (the ACCORD roster, when there is one)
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

        def post_blocks(blocks: List[Tuple[List[str], str]]) -> None:
            for _, text in blocks:
                self.bus.post(self.me, text)

        def advance(run_result: ScriptRun) -> None:
            """Apply one `handle`/`mark-missing` result: post its blocks, track who is still owed a reply,
            and -- once the run is complete -- resolve the actual outcome. On the call that completes the
            run with something left to relay, the full report (winner, scores) is on *stderr*, not stdout
            (see `parse_output`'s docstring); this asks for it again with one extra no-input `handle` call,
            whose stdout always carries it in full, rather than parsing stderr as a second source of truth."""
            nonlocal report
            step = parse_output(run_result.stdout)
            phases.enter(_phase_from_blocks(step.blocks))
            post_blocks(step.blocks)
            # Re-sync "who are we still owed a reply from" from the script's own authoritative answer: a
            # STATUS: NONE call's NEXT text always gives one. A SEND call never does (its NEXT text is about
            # what to send, not who is still owed), and is not used to guess one either -- a block's
            # recipients can include agents who owe nothing more (a routine relay, sent along for
            # awareness), so treating "was addressed" as "is awaited" would plant agents back into
            # `awaited` that the very next NONE call would only have to evict again, and that bogus
            # evict-after-plant would then look exactly like real progress to the silence check below.
            # `awaited` is simply left as it was until the next NONE call says otherwise.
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
            """A still-awaited agent has gone bus-silent for `reply_timeout`. Ask the script itself
            (`status`, read-only -- see the module docstring) what it is actually waiting on before trying to
            give up on anyone, rather than guessing a candidate id: `mark-missing` records a candidate as
            unscored by that agent, so it is only ever valid in the Score phase -- the only phase
            `current_action` tracks a per-agent candidate gap for, via `_owed_pairs`. In Anchor and Seed there
            is no candidate yet to mark anyone missing on. In Repair the one awaited agent was chosen
            (`advance`'s REPAIR branch, `min(rated)` over agents who already have a score for `x_star`) from
            among agents who already have a score for every pool candidate including the incumbent, so every
            `mark-missing` pair for it would fail with "already has a score" (`cmd_mark_missing`'s own die()
            check) -- there is no honest pair to offer there either. For those phases this ends the run now,
            with a clear reason, instead of looping silently until `overall_timeout` (minutes away)."""
            nonlocal failure
            status_run, status_err = self._call(["status", "--state", state_path])
            if status_err is not None:
                return  # a transient status failure: leave `awaited` as is and try again once more accrues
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
            # phase in (None, "Complete"): nothing to do here -- either `status`'s own text did not parse, or
            # the run finished between the last `advance()` and this check; the next `handle` call settles it.

        # The first call: no input, prints the Anchor message.
        run, err = self._call(["handle", "--state", state_path], stdin="")
        if err is not None:
            return self._failed(topic, context, agents, state_id, f"handle failed: {err}")
        advance(run)

        while report is None and failure is None and self.clock() - started < self.overall_timeout:
            msgs, fetched_cursor = self.bus.fetch(bus_cursor)
            # One message is consumed (and `bus_cursor` moved past) per outer-loop iteration, but a whole
            # batch is still fetched every time -- the unconsumed remainder is fetched again, and again,
            # until its turn comes. Collect each bus message once, by its own stable `seq`, or the
            # transcript built from `collected` at the end would hold every message duplicated once per
            # extra time it showed up in a batch (a score reply relayed to a straggler for several calls
            # running shows up, and would otherwise be collected, that many times over).
            for msg in msgs:
                seq = msg.get("seq")
                if seq not in collected_seqs:
                    collected_seqs.add(seq)
                    collected.append(msg)
            theirs = [m for m in msgs if m.get("from") != self.me]
            if theirs:
                # Still catching up on a backlog (relayed deliveries are resent to a straggler on every
                # call until it acks, which can make one batch arbitrarily large) is not silence, whatever
                # it contains -- a real reply from an agent still waiting its turn in the queue must never
                # be mistaken for that agent having gone quiet. So this counts as activity on its own,
                # before even looking at what the message is; the quiet-timeout check below only runs once
                # a fetch comes back with nothing new at all, confirming the bus is genuinely caught up.
                last_activity = self.clock()
                # One message per outer-loop iteration, not the whole batch: `bus_cursor` only moves past
                # this one (the rest of `theirs`, if any, is simply fetched again next time around), so a
                # large batch cannot delay the overall-timeout check below by however long draining all of
                # it in one go would take.
                m = theirs[0]
                bus_cursor = m["seq"]
                text = m.get("text") or ""
                if "<concord-" not in text:
                    # Noise left on the bus before this run started (e.g. a late ACCORD reply): it carries no
                    # CONCORD element at all. Handing it to `handle` would still "work" (the script treats
                    # unrecognised text as prose and just reprints the current nudge) but costs a recorded
                    # run_skill_script span with nothing CONCORD-related in it, next to the real traffic.
                    # Already consumed (`bus_cursor` moved past it above); CONCORD traffic itself is
                    # untouched -- `awaited` is not updated for it either, since it is not a CONCORD reply.
                    pass
                else:
                    awaited.discard(m.get("from"))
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
        phases.close()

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
