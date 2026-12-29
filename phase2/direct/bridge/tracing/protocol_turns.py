"""One ACCORD + CONCORD run as SCOPE turns, in the standard format (docs/SCOPE.md, "Protocol turns").

FINAL FORMAT, 2026-12-24. A change here makes new sessions incomparable with earlier ones: update docs/SCOPE.md with it.

Used when the bridge records the agents' turns (SCOPE_AGENT_TURNS=bridge, the default). SCOPE can only tell that a disagreement was
settled, or where a statement went, from what the turns say, so:

* the protocol's own steps are turns too, by `accord_protocol` and `concord_protocol`: the output is only what the step
  adds;
* every turn's input has the same sections, in the same order: the problem statement (the post), the protocol (name,
  phase, completed phases, the agent and its role), the state so far (what the protocol already gave this agent), the
  input from the bridge (what it got in this phase) and the task. The text input shows them under headings, the message
  list as one message each, uncut. Nothing is listed that the agent was not sent;
* an agent's turn links to the request it answers, a protocol turn to the replies it collects, and to nothing else;
* the LOCK and RESULT turns say in one plain sentence each what was settled, only where the protocol's own numbers show
  it. What is not settled is said without quoting both sides: SCOPE reads a sentence holding both as their settlement;
* `accord_lock` and `concord_result` are tool calls whose output is only the protocol's accounting (status, counts,
  scores, winner), never an agent's statement: SCOPE takes a tool's output for evidence. It covers every line the LOCK
  and RESULT turns state about the protocol, and gives scores only next to the proposal they rate;
* a routine ACCORD reply is not a claim about the topic: introductions (CONVENE), meanings of terms (GROUND, CLARIFY) and
  "I hold ..." lines (VERIFY) are in the turn's text, but not in a model call, the only place SCOPE reads claims from.
  So SCOPE does not judge them; a term left open is still a line of LOCK and RESULT;
* nor are the numbers of CONCORD's scales and ratings: SCOPE read "bad 10, ideal 90" as an agent contradicting itself, and
  a private scale as a claim not passed on. The reasons given with a rating are still claims;
* a request is a question, which SCOPE does not take for a claim. It keeps its model call: without one, SCOPE could not see
  an agent's point get lost between that agent and the request.

This module only shapes what SCOPE is sent. It changes no prompt, reply or protocol step.
"""
from __future__ import annotations

import html
import json
import re
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from tracing import turn_text
from tracing.observability import chat_message, record_protocol_turn

ACCORD, CONCORD = "accord_protocol", "concord_protocol"
POST_AUTHOR = "moltbook_post"
Ids = Tuple[str, str]                  # (span id, trace id) of a recorded turn
Held = Tuple[str, str, bool]           # (who said it, text, was it sent to the agents)

# SCOPE reads a turn's task from the first 12,000 characters of its text input, and the task comes last: a longer text
# shows long items of the state, then of the input, shortened.
_TEXT_LIMIT = 11_500
# SCOPE's model checks each line of LOCK and RESULT against the step's tool output, so the names there are spelled out.
_OPEN_TERMS = "terms_whose_meaning_the_agents_do_not_agree_on"

_NO_CLAIMS = ("CONVENE", "GROUND", "CLARIFY")     # phases whose replies only introduce an agent or define a term

ABOUT = {ACCORD: "the agents agree on the problem and its terms",
         CONCORD: "the agents propose, rate and repair until all accept one recommendation"}

# phase -> (what the protocol says, its own task, the agent's task). Every agent gets the same question for its own view.
# The task says whose view ({agent}) as part of the work: SCOPE's model drops an address ("As a, ...") when it rewrites
# a task, and then takes two agents' tasks for the same work.
_ACCORD_STEPS = {
    "convene": ("Who are you and what can you do?", "Open the discussion of this post.",
                "Introduce {agent}: its roles, what it can do and what it knows about this post."),
    "frame_0": ("What are the points of the problem?", "Ask for the first list of points.",
                "List {agent}'s own points of the problem."),
    "frame": ("What is wrong or missing in the merged list?", "Merge the points and send the list back.",
              "Restate or add {agent}'s own points after checking the merged list."),
    "ground": ("What does each key term mean to you?", "Merge the points and ask for definitions.",
               "Give {agent}'s own definition of each key term."),
    "clarify": ("How does your meaning of each open term differ?", "Compare the definitions of each term.",
                "Say exactly how {agent}'s meaning of each open term differs."),
    "verify": ("What do you know and what can you check?", "Compare the definitions and ask for checks.",
               "Say what {agent} knows and which checks {agent} proposes for the points."),
}


def sentence(text: Any) -> str:
    """`text` on one line, ending like a sentence."""
    line = re.sub(r"\s+", " ", str(text or "")).strip()
    return line if not line or line.endswith((".", "!", "?")) else line + "."


def means(term: str, definition: str) -> str:
    return sentence(f'"{term}" means {str(definition).strip()}')


def _quoted(text: str) -> str:
    return sentence(text).rstrip(".")


def _lines(items: Iterable[str]) -> str:
    return "\n".join(dict.fromkeys(i for i in items if i))


def _strings(value: Any) -> List[str]:
    return [str(v) for v in (value if isinstance(value, list) else [value]) if v not in (None, "", [])]


def topic_claims(phase: str, says: str) -> str:
    """The lines of an ACCORD reply that say something about the topic."""
    if phase in _NO_CLAIMS:
        return ""
    return _lines(line for line in says.split("\n") if not (phase == "VERIFY" and line.startswith("I hold ")))


def accord_reply(text: str) -> str:
    """An agent's ACCORD reply, one plain statement per line. A reply in another shape is shown as it is."""
    data = turn_text.first_json(turn_text.clean(text))
    if data is None:
        return turn_text.clean(text)
    out: List[str] = []
    if isinstance(data.get("atoms"), list):
        out = [sentence(a.get("text") if isinstance(a, dict) else a) for a in data["atoms"]]
        return _lines(out) or "I have no point to add."
    if isinstance(data.get("units"), dict):
        return _lines(means(k, v) for k, v in data["units"].items())
    if data.get("term") and data.get("extended_definition"):
        return _lines([means(data["term"], data["extended_definition"]), sentence(data.get("distinguishing_context"))])
    checks = data.get("checks") or data.get("proposed_checks") or []
    if "holds" in data or checks:
        out = [sentence(f"I hold {h}") for h in _strings(data.get("holds") or [])]
        out += [sentence(c.get("criterion") or c.get("text") if isinstance(c, dict) else c) for c in checks]
        return _lines(out) or "I hold none of the knowledge asked for and can run no check."
    if data.get("roles") or data.get("capabilities"):
        if data.get("roles"):
            out.append(sentence("My roles are " + ", ".join(_strings(data["roles"]))))
        if data.get("capabilities"):
            out.append(sentence("I can " + ", ".join(_strings(data["capabilities"]))))
        return _lines(out + [str(data.get("holdings_summary") or data.get("holdingsSummary") or "").strip()])
    return turn_text.reply_text(text)


_CANDIDATE = re.compile(r'<concord-candidate-reply\s+id="([^"]+)"\s+agent="([^"]+)"[^>]*>(.*?)</concord-candidate-reply>', re.S)
_SCORES = re.compile(r'<concord-score-reply\s+agent="([^"]+)"[^>]*>(.*?)</concord-score-reply>', re.S)
_SCORE = re.compile(r'<score\s+candidate_id="([^"]+)"[^>]*>\s*<raw>([^<]*)</raw>(.*?)</score>', re.S)
_ANCHOR = re.compile(r'<concord-anchor-reply\s+agent="([^"]+)"[^>]*>(.*?)</concord-anchor-reply>', re.S)


def _tag(xml: str, tag: str) -> str:
    m = re.search(rf"<{tag}>(.*?)</{tag}>", xml, re.S)
    return re.sub(r"\s+", " ", html.unescape(m.group(1))).strip() if m else ""


class ProtocolTurns:
    """Records the turns of one run as they happen. The bridge gives the same object to both runners."""

    def __init__(self, post: str, author: str = "", brief: str = "") -> None:
        """`post` is the post's plain text (the run's goal); `brief` what else the agents were given with it."""
        self.opening: List[Held] = [(author or POST_AUTHOR, post, True)]
        if brief:
            self.opening.append((ACCORD, brief, True))
        self.role: Dict[str, str] = {}
        self.bar: float = 0.6                                          # CONCORD's accept rule, set by its runner
        self._phases: Dict[str, List[str]] = {ACCORD: [], CONCORD: []}
        self._given: Dict[Tuple[str, str], List[Held]] = {}            # (protocol, agent) -> what it was sent so far
        self._asked: Dict[Tuple[str, str], Dict[str, Any]] = {}        # (protocol, agent) -> the request it answers
        # ACCORD
        self._cards: List[Held] = []
        self._old_terms: Dict[str, List[str]] = {}
        self._terms: List[Held] = []
        self._settled_terms: List[str] = []
        self._open_terms: List[str] = []
        self._terms_left: List[str] = []    # the terms those lines name
        self._agreed: List[Held] = []       # what ACCORD locked, as CONCORD holds it
        self._locked: List[Ids] = []
        # CONCORD
        self._anchors: Dict[str, Tuple[float, float]] = {}
        self._anchor_says: List[Held] = []
        self._anchor_ids: List[Ids] = []
        self._cands: Dict[str, Dict[str, Any]] = {}
        self._ratings: List[Dict[str, Any]] = []
        self._requests: Dict[str, bool] = {}

    # ------------------------------------------------------------------ the two kinds of turn

    def _header(self, protocol: str, phase: str, agent: str = "") -> str:
        """The PROTOCOL section: where the run is, in the protocol's own terms."""
        done = [p for p in self._phases[protocol] if p != phase]
        if protocol == CONCORD and "LOCK" in self._phases[ACCORD]:
            done.insert(0, "ACCORD locked")
        lines = [f"Protocol: {_name(protocol)} ({ABOUT[protocol]})", f"Phase: {phase}",
                 f"Completed phases: {', '.join(done) or 'none'}"]
        if agent:
            lines.append(f"Agent: {agent}" + (f", {self.role[agent]}" if self.role.get(agent) else ""))
        if protocol == CONCORD:
            lines.append(f"Accept rule: every agent rates the proposal {self.bar:g} or higher")
        return "\n".join(lines)

    def _inputs(self, protocol: str, header: str, state: Sequence[Held], gives: Sequence[Held], source: str, says: str,
                task: str) -> Tuple[str, List[Dict[str, Any]]]:
        """(the text input, the message list) of one turn: the same sections in the same order."""
        state = [h for h in state if h[1] and h not in gives and h not in self.opening]
        gives = [h for h in gives if h[1]]

        def lines(held: Sequence[Held]) -> List[str]:
            return [text if who in (ACCORD, CONCORD) else f"{who}: {text}" for who, text, _ in dict.fromkeys(held)]

        def text_of(held: List[str], given: List[str]) -> str:
            sections = [("PROBLEM STATEMENT", [text for _, text, _ in self.opening]), ("PROTOCOL", [header]),
                        ("STATE SO FAR", held), (source, ([says] if says else []) + given), ("TASK", [task])]
            return "\n\n".join(f"{title}\n" + "\n".join(body) for title, body in sections if body)

        held_lines, given_lines = lines(state), lines(gives)
        text = text_of(held_lines, given_lines)
        if len(text) > _TEXT_LIMIT:                     # the message list below keeps every item whole
            text = text_of(_shortened(held_lines, 300), given_lines)
        for size in (300, 100):
            if len(text) > _TEXT_LIMIT:
                text = text_of(_shortened(held_lines, size), _shortened(given_lines, size))
        held = [*self.opening, (protocol, header, True), *state, *gives, (protocol, f"{says}\n{task}" if says else task, True)]
        return text, [chat_message("user", text_, who) for who, text_ in dict.fromkeys((w, t) for w, t, _ in held)]

    def _step(self, protocol: str, phase: str, says: str, task: str, state: Sequence[Held], gives: Sequence[Held],
              reads: Sequence[Optional[Ids]], at: float = 0.0, result: Optional[Dict[str, Any]] = None) -> Optional[Ids]:
        """One turn of the protocol itself: its input is what it works from, its output what it adds."""
        ask, messages = self._inputs(protocol, self._header(protocol, phase), state, gives, "WHAT THIS STEP WORKS FROM", "", task)
        if phase not in self._phases[protocol]:
            self._phases[protocol].append(phase)
        at = at or time.time()
        return record_protocol_turn(protocol, says, messages, ask=ask, protocol=_name(protocol),
                                    phase=phase, reads=[r for r in reads if r], start=at, end=at + 0.002, result=result)

    def _request(self, protocol: str, phase: str, says: str, task: str, state: Sequence[Held], gives: Sequence[Held],
                 reads: Sequence[Optional[Ids]], to: Sequence[str], own: str, at: float = 0.0,
                 keeps: Sequence[Held] = ()) -> Optional[Ids]:
        """A protocol turn that asks the agents in `to` for `own` ({agent} is the name). `state` is what they already hold, `gives` what this
        phase sends them; an item not sent to them is left out. `keeps`: what the step itself also works from."""
        at = at or time.time()
        # What the protocol keeps to itself shows where it is used: in a repair request, LOCK and RESULT. Listed in every
        # request, SCOPE would report it as withheld from each agent each time.
        state, gives = [h for h in state if h[2]], [h for h in gives if h[2]]
        header = {a: self._header(protocol, phase, a) for a in to}
        ids = self._step(protocol, phase, says, task, state, [*gives, *keeps], reads, at)
        for agent in to:
            before = self._given.get((protocol, agent), [])
            now = {_label(g) for g in gives}                          # an older version of an item gives way to the newer
            held = [h for h in state if _label(h) not in now]
            held += [h for h in before if _label(h) not in now | {_label(s) for s in state}]
            mine = own.replace("{agent}", agent)
            ask, messages = self._inputs(protocol, header[agent], held, gives, "INPUT FROM THE BRIDGE", says, mine)
            self._asked[(protocol, agent)] = {"ids": ids, "phase": phase, "at": at + 0.003, "ask": ask, "messages": messages,
                                              "own": mine, "held": held}
            self._given[(protocol, agent)] = _latest([*held, *gives])
        return ids

    def _answer(self, protocol: str, agent: str, says: str, details: Any = None,
                claims: Optional[str] = None) -> Optional[Ids]:
        """An agent's reply to the request it was last sent, with that request's input. `claims`: see topic_claims."""
        now = time.time()
        asked = self._asked.get((protocol, agent)) or {"ids": None, "phase": "", "at": now - 0.005, "ask": "", "messages": []}
        return record_protocol_turn(agent, says, asked["messages"], ask=asked["ask"], protocol=_name(protocol),
                                    phase=asked["phase"], reads=[asked["ids"]] if asked["ids"] else [],
                                    start=min(asked["at"], now - 0.003), end=now, details=details, claims=claims)

    # ------------------------------------------------------------------ ACCORD

    def accord_request(self, phase: str, agents: Sequence[str], state: Dict[str, Any], reads: Sequence[Optional[Ids]]) -> Optional[Ids]:
        """The request that opens `phase`. `state` is the merge script's own state, which says what ACCORD holds."""
        says, task, own = (_ACCORD_STEPS.get(phase) or _ACCORD_STEPS.get(phase.split("_")[0])
                           or _ACCORD_STEPS["frame"])
        kind = phase.split("_")[0]
        if kind == "clarify" or (kind == "verify" and not self._terms):
            self._note_terms(state.get("glossary") or [])
        elif kind == "verify":
            self._note_terms(state.get("glossary") or [], after_clarify=True)
        points = self._frame(state, kind in ("frame", "verify"))
        held, gives = points + self._terms, []                          # a merge the agents did not get is left out
        if kind == "frame":
            held, gives = [], points
        elif kind == "ground":
            gives = [(ACCORD, "Key terms:\n" + _lines(_strings(state.get("key_terms"))), True)]
        elif kind == "clarify":
            held, gives = points, self._terms
        elif kind == "verify":
            gives = [(ACCORD, "Knowledge asked for:\n" + _lines(_strings(state.get("required_knowledge"))), True),
                     (ACCORD, "Points to check:\n" + _lines(sentence(c) for c in _strings(state.get("objective_clauses"))), True)]
        # What the request does not relay is still in the step's own input, or SCOPE sees the step work from older terms.
        return self._request(ACCORD, kind.upper(), says, task, held, gives, reads, agents, own,
                             keeps=[h for h in held if not h[2]])

    def accord_again(self, agent: str, reason: str, reads: Sequence[Optional[Ids]]) -> Optional[Ids]:
        """The request repeated to one agent, because its reply was refused or never came."""
        asked = self._asked.get((ACCORD, agent)) or {}
        phase, own, held = asked.get("phase", ""), asked.get("own", ""), asked.get("held", [])
        again, gives = "Can you answer the last request again?", [(ACCORD, reason, True)]
        ids = self._step(ACCORD, phase, again, "Repeat the request that has no usable answer.", [], gives, reads)
        gives = [h for h in self._given.get((ACCORD, agent), []) if h not in held] + gives
        ask, messages = self._inputs(ACCORD, self._header(ACCORD, phase, agent), held, gives, "INPUT FROM THE BRIDGE", again, own)
        self._asked[(ACCORD, agent)] = {**asked, "ids": ids, "at": time.time() + 0.003, "ask": ask, "messages": messages}
        return ids

    def accord_reply(self, agent: str, text: str) -> Optional[Ids]:
        says = accord_reply(text)
        phase = (self._asked.get((ACCORD, agent)) or {}).get("phase")
        if phase == "CONVENE":
            data = turn_text.first_json(turn_text.clean(text)) or {}
            roles = _strings(data.get("roles") or [])
            if roles:
                self.role[agent] = re.sub(r"^(the|an?)\s+", "", roles[0].strip(), flags=re.I)
            self._cards = [c for c in self._cards if c[0] != agent] + [(agent, says, False)]
        return self._answer(ACCORD, agent, says, claims=topic_claims(phase or "", says))

    def accord_locked(self, contract: Dict[str, Any], reads: Sequence[Optional[Ids]], state: Dict[str, Any]) -> Optional[Ids]:
        """The LOCK turn: what is agreed, what was settled on the way and what stays open."""
        glossary = [g for g in contract.get("glossary") or [] if g.get("term")]
        if not self._terms:
            self._note_terms(glossary)
        objective = contract.get("verifiable_objective") or {}
        checks = [c for c in objective.get("checks") or [] if c.get("criterion")]
        points = contract.get("problem_frame") or []
        agreed = [means(g["term"], g["definition"]) for g in glossary if g.get("definition")]
        self._agreed = self._frame({"frame": points}, True)
        if agreed:
            self._agreed.append((ACCORD, "Agreed terms:\n" + _lines(agreed), True))
        meanings = [means(g["term"], v["definition"]) for g in glossary for v in g.get("variants") or []]
        if meanings:
            self._agreed.append((ACCORD, "Meanings still open:\n" + _lines(meanings), True))
        if checks:
            self._agreed.append((ACCORD, "Acceptance checks:\n" + _lines(sentence(c["criterion"]) for c in checks), True))
        knowledge = [sentence(f"I hold {k}") for k in objective.get("owners") or {}]
        if knowledge:
            self._agreed.append((ACCORD, "Knowledge the agents hold:\n" + _lines(knowledge), False))
        if objective.get("uncovered"):
            self._agreed.append((ACCORD, "Knowledge no agent holds:\n" + _lines(_strings(objective["uncovered"])), True))
        says = _lines([f"ACCORD outcome: intent locked with {_count(len(points), 'point')}, {_count(len(agreed), 'agreed term')} "
                       f"and {_count(len(checks), 'check')}."] + self._settled_terms + self._open_terms)
        ids = self._step(ACCORD, "LOCK", says, "Lock the shared intent: say what is agreed and what stays open.",
                         self._roster(state) + self._terms, self._agreed, reads,
                         result={"tool": "accord_lock", "input": {}, "output": {
                             "protocol": "ACCORD", "status": contract.get("status"), "number_of_points": len(points),
                             "number_of_agreed_terms": len(agreed), "number_of_checks": len(checks),
                             "number_of_knowledge_gaps": len(objective.get("uncovered") or []),
                             "terms_whose_meaning_the_agents_agree_on": [g["term"] for g in glossary if g.get("status") == "agreed"],
                             _OPEN_TERMS: self._terms_left}})
        self._agreed = self._agreed + [(ACCORD, says, True)]
        self._locked = [ids] if ids else []
        return ids

    def _roster(self, state: Dict[str, Any]) -> List[Held]:
        """The agents' cards, in their own words: the merge keeps the first card of each agent whole."""
        named = {c.get("identity") for c in state.get("roster") or []}
        return [(who, text, False) for who, text, _ in self._cards if who in named]

    @staticmethod
    def _frame(state: Dict[str, Any], sent: bool) -> List[Held]:
        points = [sentence(a.get("text")) for a in state.get("frame") or [] if a.get("text")]
        return [(ACCORD, "Points so far:\n" + _lines(points), sent)] if points else []

    def _note_terms(self, glossary: Sequence[Dict[str, Any]], after_clarify: bool = False) -> None:
        """Keep each stage of the glossary, and say which differences CLARIFY settled."""
        given = {g["term"]: [v["definition"] for v in g.get("variants") or []] or [g.get("definition") or ""] for g in glossary}
        text = _lines(means(t, d) for t, ds in given.items() for d in ds if d)
        if text:
            self._terms.append((ACCORD, "Terms so far:\n" + text, not after_clarify))
        for g in glossary:
            before = list(dict.fromkeys(self._old_terms.get(g["term"]) or []))
            if after_clarify and len(before) > 1 and g.get("status") == "agreed" and len(g.get("agents") or []) > 1:
                self._settled_terms.append(
                    f'Settled: the agents gave "{g["term"]}" different meanings ({"; ".join(_quoted(d) for d in before)}), and every '
                    f'agent asked again now gives one meaning: {sentence(g["definition"])}')
        self._terms_left = [g["term"] for g in glossary if g.get("status") == "flagged"]
        self._open_terms = [f'Still open after ACCORD: the agents do not agree on what "{g["term"]}" means.'
                            for g in glossary if g.get("status") == "flagged"]
        self._old_terms = self._old_terms or {t: ds for t, ds in given.items()}

    # ------------------------------------------------------------------ CONCORD

    def anchor_request(self, agents: Sequence[str], x_reject: str, x_ideal: str) -> Optional[Ids]:
        outcomes = f"Bad outcome: {sentence(x_reject)}\nIdeal outcome: {sentence(x_ideal)}"
        self._outcomes = (CONCORD, outcomes, True)
        return self._request(CONCORD, "ANCHOR", "Where are the bad and the ideal outcome on your own scale?",
                             "Give every agent the two outcomes to rate.", self._agreed, [self._outcomes], self._locked, agents,
                             "Give {agent}'s own rating of the bad outcome and the ideal outcome, from 0 to 100.")

    def seed_request(self, agents: Sequence[str]) -> Optional[Ids]:
        return self._request(CONCORD, "SEED", "Which one recommendation do you propose?",
                             "Open the negotiation with the locked intent.", self._agreed + [self._outcomes], [],
                             self._anchor_ids or self._locked, agents,
                             "Propose the one recommendation that best serves {agent}'s role and respects the agreed points and checks.")

    _outcomes: Held = (CONCORD, "", False)

    def concord_reply(self, text: str, agents: Sequence[str], state: Optional[Dict[str, Any]] = None, tau: Any = 0.6) -> None:
        """Every new document in one CONCORD bus message: scale, proposal, ratings. A document seen before is a resend."""
        for agent, body in _ANCHOR.findall(text):
            if agent in self._anchors:
                continue
            low, high = _number(_tag(body, "raw_reject")), _number(_tag(body, "raw_ideal"))
            if low is None or high is None:
                continue
            self._anchors[agent] = (low, high)
            says = f"On my scale the bad outcome is {low:g} out of 100 and the ideal outcome is {high:g} out of 100."
            ids = self._answer(CONCORD, agent, says, {"bad_outcome": low, "ideal_outcome": high}, claims="")
            self._anchor_says.append((agent, says, False))
            if ids:
                self._anchor_ids.append(ids)
        ratings = {}
        for agent, body in _SCORES.findall(text):
            fresh = [(cid, _number(raw), _tag(rest, "reasoning")) for cid, raw, rest in _SCORE.findall(body)
                     if not any(r["agent"] == agent and r["id"] == cid for r in self._ratings)]
            ratings[agent] = [r for r in fresh if r[1] is not None]
        for cid, agent, body in _CANDIDATE.findall(text):
            if cid in self._cands:
                continue
            own = [r for r in ratings.get(agent, []) if r[0] == cid]
            ratings[agent] = [r for r in ratings.get(agent, []) if r[0] != cid]
            if not cid.startswith("seed"):
                self._repair_request(cid, agent, (state or {}).get("x_star"), tau)
            says = _lines([sentence(_tag(body, "candidate")), _tag(body, "rationale")])
            ids = self._answer(CONCORD, agent, _lines([says] + [_rating(*r) for r in own]), {r[0]: r[1] for r in own} or None,
                               claims=_lines([says] + [r[2] for r in own]))
            self._cands[cid] = {"by": agent, "text": sentence(_tag(body, "candidate")), "says": says, "ids": ids, "at": time.time()}
            self._rated(agent, own, ids)
        for agent, new in ratings.items():
            if new:
                self._score_request([r[0] for r in new], agents)
                self._rated(agent, new, self._answer(CONCORD, agent, _lines(_rating(*r) for r in new), {r[0]: r[1] for r in new},
                                                     claims=_lines(r[2] for r in new)))

    def _rated(self, agent: str, ratings: Sequence[Tuple[str, float, str]], ids: Optional[Ids]) -> None:
        for cid, raw, why in ratings:
            self._ratings.append({"agent": agent, "id": cid, "raw": raw, "why": why, "says": _rating(cid, raw, why), "ids": ids,
                                  "score": self._score(agent, raw), "at": time.time()})

    def _score(self, agent: str, raw: float) -> Optional[float]:
        """A rating on the shared 0-1 scale: 0 is the agent's own bad outcome, 1 its ideal."""
        low, high = self._anchors.get(agent, (0.0, 100.0))
        return (raw - low) / (high - low) if high != low else None

    def _said(self) -> List[Held]:
        """Every proposal, then every rating."""
        return ([(c["by"], c["says"], True) for c in self._cands.values()]
                + [(r["agent"], r["says"], False) for r in self._ratings])

    def _score_request(self, cids: Sequence[str], agents: Sequence[str]) -> None:
        """The request to rate `cids`, once: the agents rate as soon as they hold the proposals, so it is recorded when
        the first rating arrives, at the time the last of the proposals went out."""
        key = "score:" + ("seed" if all(c.startswith("seed") for c in cids) else max(cids))
        cands = [self._cands[c] for c in (self._cands if key == "score:seed" else cids) if c in self._cands]
        if self._requests.get(key) or not cands:
            return
        self._requests[key] = True
        first = key == "score:seed"
        self._request(CONCORD, "SCORE", "How do you rate every proposal?" if first else "How do you rate the revised proposal?",
                      "Send every proposal to every agent." if first else "Send the revised proposal to every other agent.",
                      self._agreed + [self._outcomes] + [(c["by"], c["says"], True) for c in self._cands.values() if c not in cands],
                      [(c["by"], c["says"], True) for c in cands], [c["ids"] for c in cands],
                      [a for a in agents if first or a not in {c["by"] for c in cands}],
                      "Give {agent}'s own rating of every proposal, from 0 to 100." if first
                      else "Give {agent}'s own rating of the revised proposal, from 0 to 100.",
                      at=max(c["at"] for c in cands) + 0.001)

    def _repair_request(self, cid: str, agent: str, incumbent: Optional[str], tau: Any) -> None:
        """The request to repair, recorded when the revised proposal arrives, at the time the last rating came in."""
        if self._requests.get("repair:" + cid):
            return
        self._requests["repair:" + cid] = True
        incumbent = incumbent if incumbent in self._cands else self._best()
        since = max((r["at"] for r in self._ratings), default=time.time() - 0.01)
        last_round = [r["ids"] for r in self._ratings if incumbent is None or r["at"] > self._last_repair()]
        rest = [(i, (c["by"], c["says"], True)) for i, c in self._cands.items()]
        rest += [(x["id"], (x["agent"], x["says"], x["id"] == incumbent)) for x in self._ratings]
        self._request(CONCORD, "REPAIR", f"How would you rewrite {incumbent} so that every agent can accept it?",
                      "Send the best proposal and its ratings to the agent that is below the bar.",
                      self._agreed + [self._outcomes] + [h for i, h in rest if i != incumbent and h[2]],
                      [h for i, h in rest if i == incumbent and h[2]], list(dict.fromkeys(last_round)), [agent],
                      "Rewrite the best proposal so that every agent can accept it, and give {agent}'s own rating of the new text.", at=since + 0.001,
                      keeps=[h for _, h in rest if not h[2]])

    def _last_repair(self) -> float:
        return max((c["at"] for i, c in self._cands.items() if not i.startswith("seed")), default=0.0) - 0.001

    def _best(self) -> Optional[str]:
        lowest = {c: min((r["score"] or 0.0 for r in self._ratings if r["id"] == c), default=-1.0) for c in self._cands}
        return max(lowest, key=lowest.get) if lowest else None

    def concord_result(self, report: Dict[str, Any], tau: Any = 0.6) -> Optional[Ids]:
        """The RESULT turn: the outcome, the recommendation, every disagreement it settled and every one it did not."""
        win = report.get("winning_candidate") or {}
        winner, outcome = str(win.get("id") or ""), report.get("outcome")
        final = {str(a): s for a, s in (report.get("normalised_scores") or {}).items()}
        bar = float(tau if tau is not None else 0.6)
        content = {a for a, s in final.items() if s is not None and float(s) >= bar}
        text = (self._cands.get(winner) or {}).get("text") or sentence(win.get("candidate"))
        head = (f"CONCORD outcome: SUCCESS, because every agent rated {winner} at or above the bar of {bar:g}." if outcome == "SUCCESS"
                else f"CONCORD outcome: {outcome}, because not every agent rated {winner} at or above the bar of {bar:g}.")
        says, replaced = [head, text] + self._settled_terms + self._open_terms, []
        for r in self._ratings:
            cand = self._cands.get(r["id"])
            if (cand and r["id"] != winner and cand["by"] != r["agent"] and r["why"] and r["score"] is not None and r["score"] < bar
                    and {cand["by"], r["agent"]} <= content):       # both sides accept the final text: this one is settled
                says.append(f'Settled: {cand["by"]} proposed {r["id"]} ("{_quoted(cand["text"])}"), {r["agent"]} rated it {r["score"]:.2f}, '
                            f'below the bar of {bar:g} ("{_quoted(r["why"])}"), and both now accept {winner}, which replaces {r["id"]}.')
                replaced.append({"proposal": r["id"], "proposed_by": cand["by"], "rated_below_bar_by": r["agent"],
                                 "rating": round(r["score"], 2), "replaced_by": winner, "now_accepted_by": [cand["by"], r["agent"]]})
        says += [f"Not settled: {a} rated {winner} {float(s):.2f}, below the bar of {bar:g}." if s is not None
                 else f"Not settled: {a} did not rate {winner}." for a, s in final.items() if a not in content]
        reads = [r["ids"] for r in self._ratings] + [c["ids"] for i, c in self._cands.items() if not i.startswith("seed")]
        reads = list(dict.fromkeys(reads or [c["ids"] for c in self._cands.values()]))
        return self._step(CONCORD, "RESULT", _lines(says), "State the outcome, the final recommendation, every disagreement that was "
                          "settled and every agent below the bar.", self._agreed + [self._outcomes], self._said(), reads,
                          result={"tool": "concord_result", "input": {"bar": bar}, "output": {
                              "protocol": "CONCORD", "outcome": outcome, "winning_proposal": winner, "bar": bar,
                              "ratings_of_the_winning_proposal": final,
                              "every_agent_rated_the_winning_proposal_at_or_above_the_bar": bool(final) and len(content) == len(final),
                              "agents_below_the_bar": [a for a in final if a not in content],
                              "settled_proposals": replaced, _OPEN_TERMS: self._terms_left}})


def _name(protocol: str) -> str:
    return "ACCORD" if protocol == ACCORD else "CONCORD"


def _shortened(items: Sequence[str], size: int) -> List[str]:
    return [i if len(i) <= size else i[:size].rstrip() + " ... (in full in the message list)" for i in items]


def _label(held: Held) -> Tuple[str, str]:
    """What an item is ("Points so far:"), so that its newer version replaces it. Any other text is its own label."""
    first = held[1].split("\n", 1)[0]
    return held[0], first if first.endswith(":") else held[1]


def _latest(items: Sequence[Held]) -> List[Held]:
    return list({_label(h): h for h in items}.values())


def _count(n: int, what: str) -> str:
    return f"{n} {what}{'' if n == 1 else 's'}"


def _number(text: str) -> Optional[float]:
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _rating(cid: str, raw: float, why: str) -> str:
    return _lines([f"I rate {cid} {raw:g} out of 100.", why])


def read_state(path: Any) -> Dict[str, Any]:
    """A protocol script's own state file, or {} when it cannot be read: a missing detail must not stop the run."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, TypeError, ValueError):
        return {}
