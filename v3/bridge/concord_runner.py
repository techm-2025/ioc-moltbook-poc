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

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.environ.get("CONCORD_VENDOR_DIR", ""), os.path.join(_HERE, "_vendor"), os.path.join(_HERE, "..", "vendor")):
    if _p and os.path.isdir(os.path.join(_p, "ioc_concord")) and os.path.abspath(_p) not in sys.path:
        sys.path.insert(0, os.path.abspath(_p))

from ioc_concord.agent import Agent  # noqa: E402
from ioc_concord.store import FileStore  # noqa: E402

logger = logging.getLogger("concord_runner")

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
    """Readable view of one run from its bus messages: per-message summaries plus anchors, raw scores and candidates."""
    anchors: Dict[str, Tuple[float, float]] = {}
    raw: Dict[str, Dict[str, float]] = {}
    cands: Dict[str, Dict[str, str]] = {}
    msgs: List[Dict[str, str]] = []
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
        if tag in ("concord-init-reply", "concord-repair"):
            if tag == "concord-init-reply":
                a = el.find("anchors")
                anchors[sender] = (float(a.findtext("raw_reject")), float(a.findtext("raw_ideal")))
            p = el.find("proposal")
            cid = p.get("id")
            if cid not in cands:
                cands[cid] = {"by": sender, "candidate": p.findtext("candidate", ""), "rationale": p.findtext("rationale", "")}
                raw.setdefault(sender, {})[cid] = float(p.findtext("score/raw"))
                msgs.append({"sender_handle": sender, "kind": "proposal", "candidate_id": cid,
                             "content": f"Proposal {cid}: {p.findtext('candidate', '')}\nRationale: {p.findtext('rationale', '')}\n"
                                        f"Own rating reasoning: {p.findtext('score/reasoning', '')}"})
        elif tag == "concord-score":
            parts = []
            for s in el.findall("score"):
                raw.setdefault(sender, {})[s.get("candidate_id")] = float(s.findtext("raw"))
                parts.append(f"{s.get('candidate_id')}: {s.findtext('reasoning', '')}")
            if parts:
                msgs.append({"sender_handle": sender, "kind": "ratings", "content": "Ratings:\n" + "\n".join(parts)})
        elif tag == "concord-result":
            msgs.append({"sender_handle": sender, "kind": "result",
                         "content": f"Result: {el.findtext('outcome')} with {el.findtext('winning_candidate_id')}"})
    return {"anchors": anchors, "raw": raw, "candidates": cands, "messages": msgs}


def normalised(tr: Dict[str, Any], agent: str, cid: str) -> Optional[float]:
    a, r = tr["anchors"].get(agent), tr["raw"].get(agent, {}).get(cid)
    if a is None or r is None or a[1] == a[0]:
        return None
    return round(min(1.0, max(0.0, (r - a[0]) / (a[1] - a[0]))), 6)


class ConcordRunner:
    def __init__(self, bus, agents: Sequence[str], me: str = "bridge", state_path: Optional[str] = None,
                 poll_seconds: float = 1.0, overall_timeout: float = 1500.0,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep) -> None:
        self.bus, self.agents, self.me = bus, tuple(agents), me
        self.state_path, self.poll, self.overall_timeout = state_path, poll_seconds, overall_timeout
        self.clock, self.sleep = clock, sleep

    def _send(self, step) -> None:
        for text in step.send:
            self.bus.post(self.me, text)

    def run(self, topic: Dict[str, Any], context: str, x_reject: str, x_ideal: str,
            schema: Optional[Dict[str, Any]] = None, params: Optional[Dict[str, Any]] = None,
            options: Optional[Sequence[str]] = None, on_started: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
        spec = {"enum": list(options)} if options else (schema or DEFAULT_SCHEMA)
        if self.state_path:
            os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
        agent = Agent(self.me, store=FileStore(self.state_path) if self.state_path else None, clock=self.clock)
        cursor = self.bus.last()
        step = agent.start(list(self.agents), context, x_reject, x_ideal, spec, params=params or {})
        run_id = agent.state["active"]
        self._send(step)
        logger.info("run %s opened with %s", run_id, ", ".join(self.agents))
        if on_started:
            on_started(run_id)

        started, collected = self.clock(), []
        status = "bridge_timeout_no_public_summary"
        while self.clock() - started < self.overall_timeout:
            msgs, cursor = self.bus.fetch(cursor)
            for m in msgs:
                collected.append(m)
                if m.get("from") != self.me:
                    self._send(agent.receive(m["text"]))
            wake = agent.next_wakeup()
            if wake is not None and wake <= self.clock():
                self._send(agent.tick())
            rep = agent.report(run_id)
            if rep and rep.get("outcome"):
                # one more fetch so the last confirmations and any mismatch error are in the transcript
                self.sleep(self.poll)
                msgs, cursor = self.bus.fetch(cursor)
                for m in msgs:
                    collected.append(m)
                    if m.get("from") != self.me:
                        self._send(agent.receive(m["text"]))
                status = "session_complete" if rep["outcome"] == "SUCCESS" else (
                    "session_best_effort_no_public_summary" if rep["outcome"] == "BEST_EFFORT"
                    else "session_failed_no_public_summary")
                break
            self.sleep(self.poll)
        return self._payload(topic, context, agent, run_id, collected, status)

    def _payload(self, topic, context, agent, run_id, collected, status) -> Dict[str, Any]:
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
                "context": context, "status": status}
