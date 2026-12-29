"""Plain text for SCOPE's Conversation tab: what each ACCORD/CONCORD turn asked and answered, readable by a person.

SCOPE shows every `*.agent` span as one message (its input, then its output), and its cognitive-failure judge reads
those same messages. The protocols themselves speak wire text (`<accord-delivery ...>` lines, handler instructions,
escaped JSON), which reads badly in both. This module turns that into prose. It is used for the agent turns only:
the `run_skill_script` tool spans, which SCOPE's ACCORD/CONCORD metrics replay, keep the wire text unchanged, and
each agent's LLM call spans keep the model's raw prompt and reply.

Stdlib only. Two identical copies, one per image: bridge/tracing/turn_text.py and
hermes/agents/common/plugins/scope_observe/turn_text.py (bridge/tests/test_turn_text.py checks they match).
"""
from __future__ import annotations

import html
import json
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

_MARKER = re.compile(r"^[ \t]*\[scope-session(?:-end)?:[^\]\n]*\][ \t]*$", re.M)
_DELIVERY = re.compile(r"<(accord|concord)-delivery\b[^>]*>\s*</\1-delivery>")
_FENCE = re.compile(r"^[ \t]*```[A-Za-z]*[ \t]*$", re.M)
_ACTIVATE = re.compile(r"^Activate your `accord-receiver` skill.*$", re.M)
_SECTION = re.compile(r"(?m)^([A-Z][A-Z_]{2,}):[ \t]?")

ACCORD_ASKS = {
    "CONVENE": "introduce yourself: your role, what you can check and what you hold",
    "FRAME": "state the problem as you see it, point by point",
    "GROUND": "define each key term from your own role",
    "CLARIFY": "sharpen your definition of a term the agents read differently",
    "VERIFY": "say which of the required knowledge you hold and which checks you can run",
    "EXECUTION": "carry out the task under the locked contract",
}
CONCORD_ASKS = {
    "anchor": "rate a bad outcome and an ideal outcome on your own 0-100 scale",
    "seed": "propose the one recommendation that best serves your role",
    "score": "rate each candidate on your own 0-100 scale",
    "repair": "propose a revised recommendation the others can accept",
}
_LABELS = {
    "roles": "Role", "capabilities": "Can check", "access_scopes": "Access", "accessScopes": "Access",
    "holdings_summary": "What I hold", "holdingsSummary": "What I hold", "atoms": "The problem as I see it",
    "units": "Definitions", "holds": "Knowledge I hold", "checks": "Checks I can run",
    "KEY_TERMS": "Key terms", "REQUIRED_KNOWLEDGE": "Knowledge needed", "OBJECTIVE_CLAUSES": "Objective",
    "PROBLEM_FRAME": "Problem frame", "CURRENT_FRAME": "Current frame", "YOUR_PREVIOUS_ATOMS": "Your previous points",
    "TERM": "Term", "VARIANTS": "Definitions given",
}


def clean(text: Any) -> str:
    """`text` without the protocol's plumbing: SCOPE markers, delivery lines, code fences, HTML entities."""
    if text is None:
        return ""
    text = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)
    text = _MARKER.sub("", text)
    text = _DELIVERY.sub("", text)
    text = _FENCE.sub("", text)
    text = html.unescape(text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def first_json(text: str) -> Optional[Dict[str, Any]]:
    """The first JSON object in `text` (it may sit in prose or a fence), or None."""
    dec = json.JSONDecoder()
    i = text.find("{")
    while i != -1:
        try:
            obj, _ = dec.raw_decode(text[i:])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        i = text.find("{", i + 1)
    return None


def _label(key: str) -> str:
    return _LABELS.get(key) or key.replace("_", " ").strip().capitalize()


def _item(value: Any) -> str:
    """One list item on one line."""
    if isinstance(value, dict):
        text = value.get("text") or value.get("criterion") or value.get("term") or value.get("definition")
        if text:
            extra = [f"{k}: {_item(v)}" for k, v in value.items()
                     if k in ("type", "support", "covers", "assigned_to") and v not in (None, "", [])]
            return f"{text}" + (f" ({'; '.join(extra)})" if extra else "")
        return "; ".join(f"{_label(k)}: {_item(v)}" for k, v in value.items() if v not in (None, "", []))
    if isinstance(value, list):
        return ", ".join(_item(v) for v in value)
    return str(value)


def render(value: Any, indent: str = "") -> str:
    """Any JSON value as readable lines."""
    if isinstance(value, dict):
        lines = []
        for key, v in value.items():
            if v in (None, "", [], {}):
                continue
            if isinstance(v, (dict, list)) and not (isinstance(v, list) and all(isinstance(x, str) for x in v) and len(v) <= 3):
                lines.append(f"{indent}{_label(key)}:")
                lines.append(render(v, indent + "  "))
            else:
                lines.append(f"{indent}{_label(key)}: {_item(v)}")
        return "\n".join(lines)
    if isinstance(value, list):
        return "\n".join(f"{indent}- {_item(v)}" for v in value)
    return f"{indent}{value}"


def _sections(text: str) -> List[Tuple[str, str]]:
    """`NAME: value` sections of an ACCORD request, in order (a value runs to the next section)."""
    marks = list(_SECTION.finditer(text))
    out = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        out.append((m.group(1), text[m.end():end].strip()))
    return out


def _first_line(text: str, limit: int = 240) -> str:
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


# ---------------------------------------------------------------- requests (what a turn was asked)

def accord_request(text: str) -> Optional[str]:
    """An ACCORD phase request (the wire body, or a prompt holding it after `=== Request ===`) in plain text."""
    body = clean(text)
    if "=== Request ===" in body:                      # an agent's prompt: the handlers come first, the request last
        body = body.rsplit("=== Request ===", 1)[1]
    elif "=== ACCORD receiver handlers ===" in body:   # a prompt cut short: its request is not in it
        return None
    m = re.search(r"\b(CONVENE|FRAME|GROUND|CLARIFY|VERIFY|EXECUTION)_REQUEST\b", body)
    if not m:
        return None
    body = _ACTIVATE.sub("", body[m.end():])
    lines = [f"ACCORD {m.group(1).lower()}: {ACCORD_ASKS[m.group(1)]}."]
    for name, value in _sections(body):
        if name == "TASK":
            lines.append(f"Topic: {_first_line(value)}")
            continue
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = value
        if parsed in ("", [], {}, None):
            continue
        lines.append(f"{_label(name)}:\n{render(parsed, '  ') if not isinstance(parsed, str) else '  ' + parsed}")
    return "\n".join(lines)


def concord_request(text: str) -> Optional[str]:
    """A CONCORD task prompt (`TASK: anchor|seed|score|repair ...`) in plain text."""
    body = clean(text)
    m = re.search(r"^TASK: (anchor|seed|score|repair)\b", body, re.M)
    if not m:
        return None
    task = m.group(1)
    lines = [f"CONCORD {task}: {CONCORD_ASKS[task]}."]
    for key in ("x_reject", "x_ideal"):
        found = re.search(rf"^{key}: (.+)$", body, re.M)
        if found:
            lines.append(f"{'Bad outcome' if key == 'x_reject' else 'Ideal outcome'}: {found.group(1).strip()}")
    for cid, cand in re.findall(r"^candidate ([A-Za-z0-9]+-\S+?): (.+)$", body, re.M):  # ids: seed-x, r3-x
        lines.append(f"- {cid}: {cand.strip()}")
    return "\n".join(lines)


def request_text(text: Any) -> str:
    """What one prompt or protocol message asks, in plain text; other text is returned cleaned."""
    raw = text if isinstance(text, str) else clean(text)
    return accord_request(raw) or concord_request(raw) or clean(raw)


# ---------------------------------------------------------------- replies (what a turn answered)

def reply_text(text: Any) -> str:
    """A model's or agent's protocol reply in plain text; a reply holding no JSON object is returned cleaned."""
    body = clean(text)
    data = first_json(body)
    if data is None:
        return body
    data = {k: v for k, v in data.items() if k != "agent"}           # who answered is the span's agent already
    if isinstance(data.get("anchor"), dict):
        a = data["anchor"]
        return f"On my scale: bad outcome {a.get('raw_reject')}/100, ideal outcome {a.get('raw_ideal')}/100."
    for key in ("seed", "repair"):
        if isinstance(data.get(key), dict):
            p = data[key]
            return f"{'Proposal' if key == 'seed' else 'Revised proposal'}: {p.get('candidate', '')}\nWhy: {p.get('rationale', '')}".strip()
    if isinstance(data.get("scores"), list):
        rows = [f"- {s.get('id') or s.get('candidate_id')}: {s.get('raw')}/100 — {s.get('reasoning', '')}".rstrip(" —")
                for s in data["scores"] if isinstance(s, dict)]
        return "Ratings:\n" + "\n".join(rows)
    if data.get("term") and data.get("extended_definition"):
        out = f"{data['term']}: {data['extended_definition']}"
        return out + (f"\nHow mine differs: {data['distinguishing_context']}" if data.get("distinguishing_context") else "")
    if isinstance(data.get("units"), dict):
        return "Definitions:\n" + "\n".join(f"- {k}: {v}" for k, v in data["units"].items())
    return render(data)


# ---------------------------------------------------------------- the bridge's own turns

def recipients_line(agents: Iterable[str]) -> str:
    return "To " + ", ".join(agents) + ":"


def accord_lock_text(out: Dict[str, Any]) -> str:
    """The ACCORD kernel's LOCKED result as a summary of the contract the agents agreed."""
    c = out.get("locked_intent_contract") if isinstance(out, dict) else None
    c = c if isinstance(c, dict) else (out if isinstance(out, dict) else {})
    lines = ["ACCORD locked the shared intent."]
    frame = c.get("problem_frame") or []
    if frame:
        lines.append("Problem frame (how many agents stated each point):")
        lines += [f"- {a.get('text')} ({a.get('support', '?')})" for a in frame if isinstance(a, dict)]
    terms = c.get("glossary") or []
    if terms:
        lines.append("Key terms:")
        lines += [f"- {t.get('term')}: {t.get('status')}" for t in terms if isinstance(t, dict)]
    vo = c.get("verifiable_objective") or {}
    checks = vo.get("checks") or []
    if checks:
        lines.append("Acceptance checks:")
        lines += [f"- {k.get('criterion')} ({k.get('assigned_to')})" for k in checks if isinstance(k, dict)]
    if vo.get("uncovered"):
        lines.append("Knowledge no agent holds: " + "; ".join(map(str, vo["uncovered"])))
    if c.get("flagged_items"):
        lines.append("Flagged, not resolved: " + "; ".join(map(str, c["flagged_items"])))
    return "\n".join(lines)


_CONCORD_TAGS = (("<concord-repair", "repair"), ("<concord-score", "score"),
                 ("<concord-propose-seed", "seed"), ("<concord-anchor", "anchor"))


def _num(value: str) -> str:
    try:
        return f"{float(value):g}"
    except ValueError:
        return value.strip()


def _tag_line(xml: str, tag: str) -> str:
    """The text of the first `<tag>` in `xml`, on one line ("" when absent)."""
    m = re.search(rf"<{tag}>(.*?)</{tag}>", xml, re.S)
    return " ".join(clean(m.group(1)).split()) if m else ""


def concord_relay_text(recipients: Sequence[str], block: str) -> Optional[str]:
    """A block that forwards other agents' replies, in plain text. In CONCORD 0.2 this is also how the bridge asks
    for ratings: an agent that receives new candidates rates them (its own turn shows the ratings). Each forwarded
    reply is one line, then its rationale or reasoning, indented: SCOPE finds contradictions and evidence only in what
    a turn says. None for a block with nothing to show."""
    lines: List[str] = []
    candidates = re.findall(r'<concord-candidate-reply\s+id="([^"]+)"\s+agent="([^"]+)"[^>]*>\s*<candidate>(.*?)</candidate>'
                            r'(.*?)</concord-candidate-reply>', block, re.S)
    if candidates:
        lines.append(f"CONCORD score: {CONCORD_ASKS['score']}.")
    for cid, agent, text, rest in candidates:
        lines.append(f"- {cid} (by {agent}): {clean(text)}")
        why = _tag_line(rest, "rationale")
        if why:
            lines.append(f"  Why: {why}")
    for agent, body in re.findall(r'<concord-score-reply\s+agent="([^"]+)"[^>]*>(.*?)</concord-score-reply>', block, re.S):
        scores = re.findall(r'<score\s+candidate_id="([^"]+)"[^>]*>\s*<raw>([^<]*)</raw>(.*?)</score>', body, re.S)
        if scores:                                     # every rating first, so a cut excerpt still has them all
            lines.append(f"Forwarded: {agent} rated " + ", ".join(f"{cid} {_num(raw)}/100" for cid, raw, _ in scores))
            reasons = [(cid, _tag_line(rest, "reasoning")) for cid, _, rest in scores]
            lines += [f"  {cid}: {why}" for cid, why in reasons if why]
    for agent, body in re.findall(r'<concord-anchor-reply\s+agent="([^"]+)"[^>]*>(.*?)</concord-anchor-reply>', block, re.S):
        bad, ideal = re.search(r"<raw_reject>([^<]*)<", body), re.search(r"<raw_ideal>([^<]*)<", body)
        if bad and ideal:
            lines.append(f"Forwarded: {agent} put the bad outcome at {_num(bad.group(1))}/100 "
                         f"and the ideal at {_num(ideal.group(1))}/100")
    if not lines:
        return None
    return "\n".join([recipients_line(recipients)] + lines)


def concord_block_text(recipients: Sequence[str], block: str) -> Optional[str]:
    """One CONCORD block the bridge posts, in plain text: a request (`<instructions>`-bearing), or else the
    replies it forwards (`concord_relay_text`). None for a block with nothing to show."""
    if "<instructions>" not in block:
        return concord_relay_text(recipients, block)
    task = next((name for tag, name in _CONCORD_TAGS if f"{tag}>" in block or f"{tag} " in block), None)
    if task is None:
        return None
    lines = [recipients_line(recipients), f"CONCORD {task}: {CONCORD_ASKS[task]}."]
    for key, label in (("x_reject", "Bad outcome"), ("x_ideal", "Ideal outcome")):
        found = re.search(rf"<{key}>(.*?)</{key}>", block, re.S)
        if found:
            lines.append(f"{label}: {clean(found.group(1))}")
    ids = list(dict.fromkeys(re.findall(r'<candidate\s+id="([^"]+)"', block)))
    if ids:
        lines.append("Candidates: " + ", ".join(ids))
    return "\n".join(lines)


def concord_result_text(report: Dict[str, Any], tau: Any = None) -> str:
    """CONCORD's final report (outcome, winner, each agent's normalised score) in plain text."""
    outcome = report.get("outcome")
    win = report.get("winning_candidate") or {}
    scores = report.get("normalised_scores") or {}
    bar = f" of {tau}" if tau is not None else ""
    if outcome == "SUCCESS":
        head = f"CONCORD committed: every agent rated the winning recommendation at or above the bar{bar}."
    else:
        head = f"CONCORD ended best effort: no recommendation cleared every agent's bar{bar}."
    lines = [head]
    if isinstance(win, dict) and win:
        lines.append(f"Winning recommendation ({win.get('id')}, proposed by {win.get('by')}): {win.get('candidate')}")
    if scores:
        lines.append("How each agent rates it (0 = its bad outcome, 1 = its ideal): "
                     + ", ".join(f"{a} {'no reply' if s is None else f'{float(s):.2f}'}" for a, s in scores.items()))
        try:
            below = [a for a, s in scores.items() if tau is not None and (s is None or float(s) < float(tau))]
        except (TypeError, ValueError):
            below = []
        if below:
            lines.append("Below the bar: " + ", ".join(below))
    return "\n".join(lines)
