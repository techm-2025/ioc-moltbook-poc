"""The bridge as CONCORD initiator: open a run, keep its timers, return the result.

Replaces the Mycelium client. The bridge is the *initiator* but not a participant: it sends `<concord-init>`,
re-sends and cancels when the protocol says so, and learns the outcome from the reporter's `<concord-result>`.
The four Hermes agents negotiate among themselves over the bus (see ../bus).

    runner = ConcordRunner(HttpBus("http://bus:8080"), agents=("financeguard", ...), state_path="/data/concord_bridge.json")
    payload = runner.run(topic, context, x_reject, x_ideal)     # blocks until the run ends or times out

The payload keeps the shape bridge_service/summariser already use (`status`, `messages`, `plan`, ...).
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
import xml.etree.ElementTree as ET
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from contextlib import ExitStack

from observability import record_room_trajectory, record_turn, task_span, traced

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.environ.get("CONCORD_VENDOR_DIR", ""), os.path.join(_HERE, "_vendor"), os.path.join(_HERE, "..", "vendor")):
    if _p and os.path.isdir(os.path.join(_p, "ioc_concord")) and os.path.abspath(_p) not in sys.path:
        sys.path.insert(0, os.path.abspath(_p))

from ioc_concord.agent import Agent  # noqa: E402
from ioc_concord.engine import add_anchor, add_proposal, add_ratings, evaluate, new_engine_state  # noqa: E402
from ioc_concord.store import FileStore  # noqa: E402
from ioc_concord.wire import locate, parse_message  # noqa: E402

logger = logging.getLogger("concord_runner")


def _replay_agent_turns() -> bool:
    return (os.getenv("OBSERVE_REPLAY_AGENT_TURNS") or "").strip().lower() in {"1", "true", "yes", "on"}

DEFAULT_SCHEMA = {"type": "string",
                  "description": "a recommendation: the option chosen and the conditions attached to it, in one or two sentences"}


class HttpBus:
    """Client of ../bus: POST /messages, GET /messages?after=N."""

    def __init__(self, base_url: str, session=None, timeout: float = 15.0) -> None:
        import requests
        self.base = base_url.rstrip("/")
        self.http = session or requests.Session()
        self.http.trust_env = False
        self.timeout = timeout

    def post(self, sender: str, text: str) -> int:
        r = self.http.post(f"{self.base}/messages", json={"from": sender, "text": text}, timeout=self.timeout)
        r.raise_for_status()
        return int(r.json()["seq"])

    def fetch(self, after: int) -> Tuple[List[Dict[str, Any]], int]:
        r = self.http.get(f"{self.base}/messages", params={"after": after, "limit": 500}, timeout=self.timeout)
        r.raise_for_status()
        data = r.json()
        return data["messages"], int(data["last"])

    def last(self) -> int:
        r = self.http.get(f"{self.base}/health", timeout=self.timeout)
        r.raise_for_status()
        return int(r.json()["last"])


def _doc(text: str) -> Optional[ET.Element]:
    """The CONCORD element of a bus message (unwrapping a resend), or None."""
    try:
        root = ET.fromstring(text[text.index("<concord-"):text.rindex(">") + 1])
    except (ValueError, ET.ParseError):
        return None
    if root.tag == "concord-resend":
        root = next((c for c in root if c.tag.startswith("concord-")), root)
    return root


def transcript(bus_messages: Sequence[Dict[str, Any]], run_id: str) -> Dict[str, Any]:
    """Readable view of one run from its bus messages: per-message summaries plus anchors, raw scores and candidates.

    Also what SCOPE needs to rebuild the run: each score's reasoning, each candidate's round (``seed-<agent>`` is round 0,
    ``r<n>-<agent>`` round n), the run's result, and when the bridge saw each message (``seen``: [(time, kind)], from the
    ``_received`` time `ConcordRunner` stamps on each bus message)."""
    anchors: Dict[str, Tuple[float, float]] = {}
    raw: Dict[str, Dict[str, float]] = {}
    reasoning: Dict[str, Dict[str, str]] = {}
    cands: Dict[str, Dict[str, str]] = {}
    msgs: List[Dict[str, str]] = []
    seen_at: List[Tuple[float, str]] = []
    result: Optional[Dict[str, Optional[str]]] = None
    seen = set()
    for m in bus_messages:
        el = _doc(m["text"])
        if el is None or el.get("run_id") != run_id:
            continue
        sender, tag = el.get("from") or m.get("from", ""), el.tag
        uid = el.get("uuid")
        if uid in seen:                       # a re-send carries the original message again
            continue
        seen.add(uid)
        if m.get("_received") is not None:
            seen_at.append((float(m["_received"]), tag[len("concord-"):]))
        if tag in ("concord-init-reply", "concord-repair"):
            if tag == "concord-init-reply":
                a = el.find("anchors")
                anchors[sender] = (float(a.findtext("raw_reject")), float(a.findtext("raw_ideal")))
            p = el.find("proposal")
            cid = p.get("id")
            if cid not in cands:
                cands[cid] = {"by": sender, "candidate": p.findtext("candidate", ""), "rationale": p.findtext("rationale", ""),
                              "round": _round_of(cid)}
                raw.setdefault(sender, {})[cid] = float(p.findtext("score/raw"))
                reasoning.setdefault(sender, {})[cid] = p.findtext("score/reasoning", "")
                msgs.append({"sender_handle": sender, "kind": "proposal", "candidate_id": cid,
                             "content": f"Proposal {cid}: {p.findtext('candidate', '')}\nRationale: {p.findtext('rationale', '')}\n"
                                        f"Own rating reasoning: {p.findtext('score/reasoning', '')}"})
        elif tag == "concord-score":
            parts = []
            for s in el.findall("score"):
                raw.setdefault(sender, {})[s.get("candidate_id")] = float(s.findtext("raw"))
                reasoning.setdefault(sender, {})[s.get("candidate_id")] = s.findtext("reasoning", "")
                parts.append(f"{s.get('candidate_id')}: {s.findtext('reasoning', '')}")
            if parts:
                msgs.append({"sender_handle": sender, "kind": "ratings", "content": "Ratings:\n" + "\n".join(parts)})
        elif tag == "concord-result":
            result = {"outcome": el.findtext("outcome"), "winner": el.findtext("winning_candidate_id")}
            msgs.append({"sender_handle": sender, "kind": "result",
                         "content": f"Result: {el.findtext('outcome')} with {el.findtext('winning_candidate_id')}"})
    return {"anchors": anchors, "raw": raw, "reasoning": reasoning, "candidates": cands, "messages": msgs,
            "seen": seen_at, "result": result}


def _fraction(value: Any) -> Any:
    """A threshold as a fraction: the CONCORD node keeps them in millionths (600000 is 0.6)."""
    return value / 1_000_000 if isinstance(value, (int, float)) and value > 1 else value


def _round_of(cid: str) -> int:
    """The repair round of a candidate id: 0 for `seed-<agent>`, n for `r<n>-<agent>`."""
    if cid.startswith("r") and "-" in cid and cid[1:cid.index("-")].isdigit():
        return int(cid[1:cid.index("-")])
    return 0


def run_record(tr: Dict[str, Any], run_id: str, agents: Sequence[str], params: Dict[str, Any], schema: Any,
               started: float, report: Dict[str, Any]) -> Dict[str, Any]:
    """The run as SCOPE's CONCORD metrics read it (``concord_run``): who took part, the parameters, every anchor, candidate
    and score from the bus, the result, and when each phase started (``marks``: [time, phase], the phases being
    ``anchors`` (from the init; the init replies carry the seeds too), ``scores``, ``repair`` and ``after_commit``; a
    mark is added each time the kind of message the run is on changes, so every repair round opens with one)."""
    phase_of = {"init-reply": "anchors", "score": "scores", "repair": "repair", "result": "after_commit"}
    marks = [[started, "anchors"]]
    for at, kind in sorted(tr.get("seen") or []):
        phase = phase_of.get(kind)
        if phase and phase != marks[-1][1] and marks[-1][1] != "after_commit":
            marks.append([at, phase])
    result = tr.get("result") or {}
    winner = (report.get("winner") or {}).get("id") or result.get("winner")
    return {
        "version": 1,
        "run_id": run_id,
        "agents": list(agents),
        "params": {k: _fraction(params.get(k)) if k != "B" else params.get(k)
               for k in ("satisfaction_threshold", "eps", "B") if params.get(k) is not None},
        "schema": schema if isinstance(schema, str) else json.dumps(schema, ensure_ascii=False),
        "anchors": {a: list(v) for a, v in tr["anchors"].items()},
        "candidates": tr["candidates"],
        "scores": {a: {cid: {"raw": r, "reasoning": tr["reasoning"].get(a, {}).get(cid, "")} for cid, r in rated.items()}
                   for a, rated in tr["raw"].items()},
        "outcome": report.get("outcome") or result.get("outcome"),
        "winner": winner,
        "rounds": max((c["round"] for c in tr["candidates"].values()), default=0),
        "marks": marks,
    }


def normalised(tr: Dict[str, Any], agent: str, cid: str) -> Optional[float]:
    a, r = tr["anchors"].get(agent), tr["raw"].get(agent, {}).get(cid)
    if a is None or r is None or a[1] == a[0]:
        return None
    return round(min(1.0, max(0.0, (r - a[0]) / (a[1] - a[0]))), 6)


class _Phases:
    """SCOPE spans for CONCORD's phases under `concord.task`, opened and closed as the run moves on:

        initialize     the init goes out; each agent answers with its anchors (and its seed proposal and own score)
        propose_score  every proposal is out; each agent scores the others' proposals
        select         the option whose worst-off agent is best off, and what follows (an instant: its input is the
                       decision: state, round, best candidate, floor, scores, bottleneck, outcome)
        repair         below the bar: the bottleneck agent, and only it, writes the next option; once it is out, the run
                       goes back to propose_score (at most B rounds)
        stop           commit, or report who does not clear the bar: the result, the confirmations, the run record

    The bridge is the initiator, and its CONCORD node keeps no scores, so it never evaluates the run. This keeps a
    shadow copy of the engine state, fed the participants' messages from the bus exactly as each participant's own
    node is, and asks the vendored engine (`evaluate`) what follows: the same decision every participant takes.
    Each phase but select announces the SCOPE marker as it opens, so the agents' own turns nest under it."""

    def __init__(self, agents: Sequence[str], announce: Optional[Callable[[], None]]) -> None:
        self.agents, self.announce = list(agents), announce
        self.stack, self.group, self.engine = ExitStack(), None, None
        self.selected: Optional[Tuple[Any, ...]] = None  # the last decision recorded as a select span

    def start(self, params: Dict[str, Any]) -> None:
        self.engine = new_engine_state(self.agents, params)

    def enter(self, group: str, _announce: bool = True, **inputs: Any) -> None:
        if group == self.group:
            return
        self.stack.close()
        self.stack.enter_context(task_span(group, **inputs))
        self.group = group
        if _announce and self.announce:
            self.announce()

    def select(self, ev: Dict[str, Any]) -> None:
        decision = (ev.get("state"), ev.get("round"), ev.get("t"))
        if decision == self.selected:
            return
        self.selected = decision
        self.enter("select", False, state=ev.get("state"), outcome=ev.get("outcome"), round=ev.get("round"),
                   best=ev.get("x_star"), floor=_fraction(ev.get("floor")), bottleneck=ev.get("bottleneck"),
                   scores={a: _fraction(s) for a, s in (ev.get("scores") or {}).items()})
        self.stack.close()                             # an instant: the decision is its input
        self.group = "select"

    def _feed(self, text: str) -> str:
        """Record one participant message in the shadow engine; returns its kind ("" when it is not one)."""
        msg = parse_message(locate(text))
        if msg["kind"] == "resend":
            msg = parse_message(locate(msg["inner"]))
        kind, author = msg["kind"], msg["from"]
        if kind == "init-reply":
            add_anchor(self.engine, author, msg["raw_reject"], msg["raw_ideal"])
        if kind in ("init-reply", "repair"):
            q = msg["proposal"]
            add_proposal(self.engine, author, q["id"], q["candidate"], q["rationale"], q["raw"], q["reasoning"])
        elif kind == "score":
            add_ratings(self.engine, author, [(e["id"], e["raw"], e["reasoning"]) for e in msg["scores"]])
        return kind

    def update(self, texts: List[str], done: bool) -> None:
        """Move on after a fetch: `texts` are the participants' new bus messages, `done` whether the run has ended."""
        kinds = set()
        for text in texts:
            try:
                kinds.add(self._feed(text))
            except Exception:                          # not a CONCORD message, or one the engine refuses: no change
                pass
        ev = evaluate(self.engine) if self.engine is not None else {}
        if done or ev.get("state") == "done" or "result" in kinds:
            if self.group != "stop":
                if ev.get("state") == "done":
                    self.select(ev)
                self.enter("stop")
        elif ev.get("state") == "repair" and (ev["state"], ev.get("round"), ev.get("t")) != self.selected:
            self.select(ev)
            self.enter("repair", round=ev.get("round"), bottleneck=ev.get("bottleneck"))
        elif self.group == "initialize" and self.engine is not None and len(self.engine["anchors"]) == len(self.agents):
            self.enter("propose_score")
        elif self.group == "repair" and "repair" in kinds:
            self.enter("propose_score")

    def close(self) -> None:
        self.stack.close()


class ConcordRunner:
    def __init__(self, bus, agents: Sequence[str], me: str = "bridge", state_path: Optional[str] = None,
                 poll_seconds: float = 1.0, overall_timeout: float = 1500.0,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep) -> None:
        self.bus, self.agents, self.me = bus, tuple(agents), me
        self.state_path, self.poll, self.overall_timeout = state_path, poll_seconds, overall_timeout
        self.clock, self.sleep = clock, sleep
        # Called first thing inside run()'s span, before the bus cursor is taken (the bridge posts its SCOPE
        # session marker there, so the agents' turns nest under this phase and the run never reads it).
        self.announce: Optional[Callable[[], None]] = None

    def _send(self, step) -> None:
        for text in step.send:
            self.bus.post(self.me, text)

    def _pump(self, agent, cursor: int, collected: List[Dict[str, Any]],
              texts: Optional[List[str]] = None) -> int:
        """Hand every new bus message to the CONCORD node (and keep it for the transcript); returns the new cursor.
        `texts` collects the text of each new message from the others (for the SCOPE phases)."""
        msgs, cursor = self.bus.fetch(cursor)
        now = self.clock()
        for m in msgs:
            collected.append(dict(m, _received=now))
            if m.get("from") != self.me:
                self._send(agent.receive(m["text"]))
                if texts is not None:
                    texts.append(m["text"])
        return cursor

    @traced("task", "concord")
    def run(self, topic: Dict[str, Any], context: str, x_reject: str, x_ideal: str,
            params: Optional[Dict[str, Any]] = None, on_started: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
        payload = self._run(topic, context, x_reject, x_ideal, params, on_started)
        # SCOPE: `_run` groups the run by phase (see `_Phases`) and records the run record (`concord_run`, which
        # SCOPE's CONCORD metrics read) under `stop`. The specialists' turns are not copied: they trace their own
        # (scope_observe), and a copy made a second, flat list of every turn. OBSERVE_REPLAY_AGENT_TURNS=true copies
        # them here, after the run, for agents that do not trace themselves.
        if _replay_agent_turns():
            try:
                record_room_trajectory(payload.get("messages") or [], context)
            except Exception as exc:  # telemetry must never break the pipeline
                print(f"WARN: SCOPE trajectory tracing skipped: {exc}")
        return payload

    def _run(self, topic: Dict[str, Any], context: str, x_reject: str, x_ideal: str,
             params: Optional[Dict[str, Any]] = None, on_started: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
        if self.state_path:
            os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
        agent = Agent(self.me, store=FileStore(self.state_path) if self.state_path else None, clock=self.clock)
        if self.announce:
            self.announce()
        cursor = self.bus.last()
        opened = self.clock()
        phases = _Phases(self.agents, self.announce)
        try:
            phases.enter("initialize", agents=list(self.agents))
            step = agent.start(list(self.agents), context, x_reject, x_ideal, DEFAULT_SCHEMA, params=params or {})
            run_id = agent.state["active"]
            phases.start((agent.state["runs"].get(run_id) or {}).get("params") or {})
            self._send(step)
            logger.info("run %s opened with %s", run_id, ", ".join(self.agents))
            if on_started:
                on_started(run_id)

            started, collected = self.clock(), []
            status = "bridge_timeout_no_public_summary"
            while self.clock() - started < self.overall_timeout:
                texts: List[str] = []
                cursor = self._pump(agent, cursor, collected, texts)
                wake = agent.next_wakeup()
                if wake is not None and wake <= self.clock():
                    self._send(agent.tick())
                rep = agent.report(run_id)
                done = bool(rep and rep.get("outcome"))
                self._phase(phases, texts, done)
                if done:
                    # one more fetch so the last confirmations and any mismatch error are in the transcript
                    self.sleep(self.poll)
                    cursor = self._pump(agent, cursor, collected)
                    status = "session_complete" if rep["outcome"] == "SUCCESS" else (
                        "session_best_effort_no_public_summary" if rep["outcome"] == "BEST_EFFORT"
                        else "session_failed_no_public_summary")
                    break
                self.sleep(self.poll)
            payload = self._payload(topic, context, agent, run_id, collected, status, opened)
            if payload.get("concord_run"):              # the bridge's last turn, under `stop` (or the phase it ended in)
                record_turn({"concord_run": payload["concord_run"]}, context)
            return payload
        finally:
            phases.close()

    @staticmethod
    def _phase(phases: "_Phases", texts: List[str], done: bool) -> None:
        """Move the SCOPE phase spans on (telemetry: never breaks the run)."""
        try:
            phases.update(texts, done)
        except Exception as exc:
            logger.warning("SCOPE phase tracking skipped: %s", exc)

    def _payload(self, topic, context, agent, run_id, collected, status, opened: Optional[float] = None) -> Dict[str, Any]:
        rep = agent.report(run_id) or {}
        tr = transcript(collected, run_id)
        win = rep.get("winner") or None
        scores = {a: normalised(tr, a, win["id"]) for a in self.agents} if win else {}
        rounds = sum(1 for cid in tr["candidates"] if not cid.startswith("seed-"))
        plan = {"protocol": "CONCORD", "outcome": rep.get("outcome"), "winning_candidate": win,
                "normalised_scores": scores, "repair_rounds": rounds, "report_status": rep.get("status")}
        return {"topic": topic, "protocol": "CONCORD", "room": None, "coordination_session_id": run_id,
                "session": {"state": rep.get("outcome"), "status": rep.get("status"), "reason": rep.get("reason")},
                "plan": plan, "messages": tr["messages"], "expected_agents": list(self.agents),
                "context": context, "status": status,
                "concord_run": run_record(tr, run_id, self.agents, (agent.state["runs"].get(run_id) or {}).get("params") or {},
                                          (agent.state["runs"].get(run_id) or {}).get("schema", DEFAULT_SCHEMA),
                                          opened if opened is not None else self.clock(), rep)}
