"""The initiator's own choices in ACCORD and CONCORD, made from what the agents said.

Both protocols leave a few inputs to the initiator (paper "Agreeing on Purpose, Deciding Under Conflict", the
accord-initiator skill and the CONCORD spec):

* ACCORD GROUND: which of **the Frame's key terms** the agents must define ("terms the orchestrator nominated").
  The agents give the definitions; the initiator only names the terms.
* ACCORD VERIFY: the required knowledge and the objective clauses, "derived from the Problem Frame"; objective
  clauses "are the Frame atoms that need to be verified as done".
* CONCORD: the worst and best outcomes (`x_reject`, `x_ideal`), outcome states not proposals. After ACCORD, the
  locked Intent Contract supplies CONCORD's "calibration anchors".

So each choice is made only after the agents have spoken, from their merged frame or their locked contract, never
from the raw post: the understanding of the post stays the agents' own. The bridge, as initiator, makes each choice
with one LLM call and checks it against what the agents said (a key term must occur in the frame; an objective
clause must be one of the frame's atoms, word for word). If the call fails or the answer does not pass, the
configured fixed values are used and the reason is logged. `INITIATOR_INPUTS=fixed` always uses them.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("initiator_inputs")

Ask = Callable[[str, str], str]          # (system prompt, user prompt) -> the model's reply text

MAX_TERMS, MAX_ITEMS = 5, 6
_FIGURE = re.compile(r"[\d$%€£]")

KEY_TERMS_PROMPT = """
You are the initiator of an ACCORD session. The agents have each restated the task; their statements were merged
into the problem frame below (with how many agents stated each atom). Nominate the key terms for the GROUND phase:
the words or short phrases in the frame whose meaning or unit the agents could read differently, so each agent will
state its own definition.

Return ONE JSON object: {"key_terms": ["2 to 5 words or short phrases, copied word for word from the frame"]}
Rules: copy each term exactly as it appears in the frame. A key term is never the name of an option, place, person
or organisation, and never a figure, amount, percentage or distance. Do not define the terms. No prose outside the JSON.
""".strip()

CHECKS_PROMPT = """
You are the initiator of an ACCORD session, preparing the VERIFY phase from the problem frame the agents built
(below, each atom with its id). Return ONE JSON object:
{
  "required_knowledge": ["2 to 6 items of information the task needs to be completed, each short"],
  "objective_clauses": ["the ids of the 2 to 6 frame atoms that need to be verified as done"]
}
Rules: use only what the frame says; introduce nothing it does not mention. objective_clauses are atom ids from the
frame, not new text, and only atoms that state what the asker wants, needs or must not exceed (a goal, a requirement,
a limit). Never pick an atom that only reports a fact about an option (its price, distance or rate), whatever type
the agents gave it. No prose outside the JSON.
""".strip()

ANCHORS_PROMPT = """
You are the initiator of a CONCORD negotiation. The agents have locked the intent contract below (their shared
problem frame, glossary and acceptance checks). Write the two anchor outcomes every agent will place on its own
0-100 scale. Return ONE JSON object:
{
  "x_reject": "one sentence: the outcome state in which every goal in the contract is missed",
  "x_ideal": "one sentence: the outcome state in which every goal in the contract is met"
}
Rules: describe outcome states, never a proposal, an option, an action or a mechanism (an anchor that names an
action biases the scale). Use only what the contract says. No prose outside the JSON.
""".strip()


@dataclass
class Choice:
    """One initiator choice: the values used, where they came from ("agents" or "fixed") and why."""
    values: Dict[str, Any]
    source: str
    note: str = ""
    dropped: Tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------- parsing helpers

def _json_object(reply: str) -> Dict[str, Any]:
    m = re.search(r"\{.*\}", reply or "", re.S)
    if not m:
        raise ValueError("no JSON object in the reply")
    obj = json.loads(m.group(0))
    if not isinstance(obj, dict):
        raise ValueError("the reply is not a JSON object")
    return obj


def _strings(obj: Dict[str, Any], key: str, lo: int, hi: int, max_len: int) -> List[str]:
    items = obj.get(key)
    if not isinstance(items, list):
        raise ValueError(f"{key} is not a list")
    out = list(dict.fromkeys(str(s).strip() for s in items if isinstance(s, (str, int)) and str(s).strip()))
    if len(out) < lo:
        raise ValueError(f"{key} has {len(out)} item(s), needs at least {lo}")
    if any(len(s) > max_len for s in out):
        raise ValueError(f"{key} has an item longer than {max_len} characters")
    return out[:hi]


def _sentence(obj: Dict[str, Any], key: str) -> str:
    s = obj.get(key)
    if not isinstance(s, str) or not s.strip():
        raise ValueError(f"{key} is missing")
    if len(s) > 400:
        raise ValueError(f"{key} is longer than 400 characters")
    return s.strip()


def _occurs(term: str, text: str) -> bool:
    return re.search(r"(?<!\w)" + re.escape(term.lower()) + r"(?!\w)", text.lower()) is not None


def frame_text(frame: Sequence[Dict[str, Any]]) -> str:
    """The merged frame as the model sees it: one atom per line, with its id and support."""
    return "\n".join(f"[{a.get('id')}] ({a.get('type') or 'atom'}, stated by {a.get('support', 1)}) {a.get('text', '')}"
                     for a in frame or [])


# --------------------------------------------------------------------------- the three parsers (pure, tested)

def looks_like_name(term: str, text: str) -> bool:
    """True when the frame always writes `term` with every word capitalised: the name of an option, place or
    organisation ("State University"), which agents asked to define can only invent. A single word counts only if it
    is capitalised somewhere other than the start of a sentence ("Budget matters" is not a name)."""
    found = list(re.finditer(r"(?<!\w)" + re.escape(term) + r"(?!\w)", text, re.I))
    if not found or not all(all(w[:1].isupper() for w in m.group(0).split()) for m in found):
        return False
    return len(term.split()) > 1 or any(not re.search(r"(^|[.!?:;]\s*)$", text[:m.start()]) for m in found)


def parse_key_terms(reply: str, frame: Sequence[Dict[str, Any]]) -> Tuple[List[str], Tuple[str, ...]]:
    """Key terms that occur in the frame (whole words) and are neither figures nor names. Raises ValueError when none
    are left."""
    text = " ".join(str(a.get("text", "")) for a in frame or [])
    terms = _strings(_json_object(reply), "key_terms", 1, 10, 60)
    kept = [t for t in terms if _occurs(t, text) and not _FIGURE.search(t) and not looks_like_name(t, text)][:MAX_TERMS]
    if not kept:
        raise ValueError("none of the nominated terms occurs in the agents' frame")
    return kept, tuple(t for t in terms if t not in kept)


def parse_checks(reply: str, frame: Sequence[Dict[str, Any]]) -> Tuple[List[str], List[str]]:
    """Required knowledge (free text) and objective clauses (frame atoms, word for word, picked by id)."""
    obj = _json_object(reply)
    knowledge = _strings(obj, "required_knowledge", 2, MAX_ITEMS, 200)
    by_id = {str(a.get("id")): str(a.get("text", "")) for a in frame or [] if a.get("text")}
    ids = _strings(obj, "objective_clauses", 1, 20, 40)
    clauses = list(dict.fromkeys(by_id[i] for i in ids if i in by_id))[:MAX_ITEMS]
    if not clauses:
        raise ValueError("no objective clause names an atom of the agents' frame")
    return knowledge, clauses


def names_in(text: str) -> List[str]:
    """The names a text uses: runs of two or more capitalised words ("State University", "City College")."""
    return list(dict.fromkeys(m.group(0) for m in re.finditer(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+\b", text or "")))


def parse_anchors(reply: str, names: Sequence[str] = ()) -> Tuple[str, str]:
    """The two outcomes. Refused when they are the same or name an option of the contract (the CONCORD spec: an
    anchor that names a proposal biases every agent's scale)."""
    obj = _json_object(reply)
    x_reject, x_ideal = _sentence(obj, "x_reject"), _sentence(obj, "x_ideal")
    if x_reject.lower() == x_ideal.lower():
        raise ValueError("x_reject and x_ideal are the same")
    named = [n for n in names if _occurs(n, f"{x_reject} {x_ideal}")]
    if named:
        raise ValueError(f"the outcomes name an option ({', '.join(named)})")
    return x_reject, x_ideal


def contract_text(contract: Dict[str, Any]) -> str:
    atoms = [a.get("text") for a in contract.get("problem_frame") or [] if a.get("text")]
    gloss = [f"{g.get('term')}: {g.get('definition') or g.get('unit') or g.get('status')}"
             for g in contract.get("glossary") or [] if g.get("term")]
    checks = [c.get("criterion") for c in (contract.get("verifiable_objective") or {}).get("checks") or []
              if c.get("criterion")]
    parts = ["Problem frame:"] + [f"- {a}" for a in atoms]
    if gloss:
        parts += ["Glossary:"] + [f"- {g}" for g in gloss]
    if checks:
        parts += ["Acceptance checks:"] + [f"- {c}" for c in checks]
    return "\n".join(parts)


# --------------------------------------------------------------------------- the initiator

class Initiator:
    """Makes the initiator's three choices, each from what the agents said, with the fixed values as fallback.

    `cfg` gives the fixed values (`accord_key_terms`, `accord_required_knowledge`, `accord_objective_clauses`,
    `concord_x_reject`, `concord_x_ideal`) and `initiator_inputs` ("from_agents" or "fixed"). `ask` is the LLM
    (None: always the fixed values). Every choice made is kept in `choices`, for the run's payload."""

    def __init__(self, cfg: Any, ask: Optional[Ask]) -> None:
        self.cfg, self.ask = cfg, ask
        self.choices: Dict[str, Dict[str, Any]] = {}

    @property
    def from_agents(self) -> bool:
        return str(getattr(self.cfg, "initiator_inputs", "from_agents")).lower() != "fixed" and self.ask is not None

    def _why_fixed(self) -> str:
        if str(getattr(self.cfg, "initiator_inputs", "from_agents")).lower() == "fixed":
            return "INITIATOR_INPUTS=fixed"
        return "no LLM to ask"

    def _choose(self, name: str, fixed: Dict[str, Any], attempt: Callable[[], Choice], empty: bool) -> Choice:
        if not self.from_agents:
            choice = Choice(fixed, "fixed", self._why_fixed())
        elif empty:
            choice = Choice(fixed, "fixed", "the agents' frame is empty")
        else:
            try:
                choice = attempt()
            except Exception as exc:  # the protocol still runs, on the configured values
                choice = Choice(fixed, "fixed", f"could not use the answer ({type(exc).__name__}: {exc})"[:300])
        self.choices[name] = choice.as_dict()
        print(render(name, choice))
        return choice

    def key_terms(self, task: str, frame: Sequence[Dict[str, Any]]) -> List[str]:
        """ACCORD GROUND: the key terms, nominated from the agents' merged frame."""
        def attempt() -> Choice:
            kept, dropped = parse_key_terms(self.ask(KEY_TERMS_PROMPT, f"TASK:\n{task}\n\nPROBLEM FRAME:\n{frame_text(frame)}"), frame)
            note = f"dropped (not in the frame, a figure or a name): {', '.join(dropped)}" if dropped else ""
            return Choice({"key_terms": kept}, "agents", note, dropped)
        return list(self._choose("key_terms", {"key_terms": list(self.cfg.accord_key_terms)}, attempt,
                                 not frame).values["key_terms"])

    def checks(self, task: str, frame: Sequence[Dict[str, Any]]) -> Tuple[List[str], List[str]]:
        """ACCORD VERIFY: required knowledge and objective clauses, derived from the agents' merged frame."""
        def attempt() -> Choice:
            knowledge, clauses = parse_checks(self.ask(CHECKS_PROMPT, f"TASK:\n{task}\n\nPROBLEM FRAME:\n{frame_text(frame)}"), frame)
            return Choice({"required_knowledge": knowledge, "objective_clauses": clauses}, "agents")
        fixed = {"required_knowledge": list(self.cfg.accord_required_knowledge),
                 "objective_clauses": list(self.cfg.accord_objective_clauses)}
        values = self._choose("checks", fixed, attempt, not frame).values
        return list(values["required_knowledge"]), list(values["objective_clauses"])

    def anchors(self, contract: Optional[Dict[str, Any]]) -> Tuple[str, str]:
        """CONCORD: x_reject and x_ideal, from the locked Intent Contract (fixed values without one)."""
        fixed = {"x_reject": self.cfg.concord_x_reject, "x_ideal": self.cfg.concord_x_ideal}
        if not contract:
            choice = Choice(fixed, "fixed", "no ACCORD contract (ACCORD is off)")
            self.choices["anchors"] = choice.as_dict()
            print(render("anchors", choice))
            return fixed["x_reject"], fixed["x_ideal"]

        text = contract_text(contract)
        names = names_in(text)

        def attempt() -> Choice:
            prompt = f"INTENT CONTRACT:\n{text}"
            try:
                x_reject, x_ideal = parse_anchors(self.ask(ANCHORS_PROMPT, prompt), names)
            except ValueError as exc:            # one more try, told what was wrong
                x_reject, x_ideal = parse_anchors(self.ask(ANCHORS_PROMPT, f"{prompt}\n\nYour last answer was refused: {exc}. "
                                                           "Describe outcome states only, naming no option."), names)
            return Choice({"x_reject": x_reject, "x_ideal": x_ideal}, "agents")
        values = self._choose("anchors", fixed, attempt, not contract.get("problem_frame")).values
        return values["x_reject"], values["x_ideal"]


def render(name: str, choice: Choice) -> str:
    """One console block per choice."""
    head = "from the agents" if choice.source == "agents" else f"FIXED values ({choice.note})"
    lines = [f"Initiator {name.replace('_', ' ')}: {head}"]
    for key, value in choice.values.items():
        shown = "; ".join(value) if isinstance(value, list) else value
        lines.append(f"  {key.replace('_', ' ')}: {shown}")
    if choice.source == "agents" and choice.note:
        lines.append(f"  {choice.note}")
    return "\n".join(lines)


def litellm_ask(api_key: str, model: str, url: str, timeout: int = 60) -> Ask:
    """An `Ask` that calls the LiteLLM proxy's chat-completions endpoint, asking for a JSON object."""
    import requests

    def ask(system: str, user: str) -> str:
        if not api_key:
            raise ValueError("LITELLM_API_KEY is empty")
        session = requests.Session()
        session.trust_env = False
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        body = {"model": model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "max_completion_tokens": 2048, "user": "initiator", "response_format": {"type": "json_object"}}
        resp = session.post(url, headers=headers, json=body, timeout=timeout)
        if resp.status_code in (400, 422):                  # a model without JSON mode: ask without it
            body.pop("response_format")
            resp = session.post(url, headers=headers, json=body, timeout=timeout)
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"] or ""
    return ask


__all__: Sequence[str] = ("Initiator", "Choice", "parse_key_terms", "parse_checks", "parse_anchors", "frame_text",
                          "contract_text", "litellm_ask", "render")
