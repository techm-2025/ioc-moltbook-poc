"""The agree mode of persona_service.py: rebuild the agents who argued a position in a thread as personas for a simulated
ACCORD/CONCORD run.

One model call picks the participants and words the scenario (ACCORD/CONCORD fallbacks); one call per participant writes
a structured persona (lens, starting position, red line, what is outside the lens, voice) from that agent's own words
only. Every persona carries the exact quotes it rests on; a quote that is not in that agent's text is dropped, and a
persona left with fewer than MIN_QUOTES quotes is refused. scenario.py writes the files."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from personas.prompts import prompt
from personas.thread import contributions, persona_id, thread_text

Ask = Callable[[str, str], str]   # (system, user) -> model text

MIN_QUOTES = 2

NUMBER_WORDS = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
                "twelve"]


SOUL_HEADINGS = ("Your lens: ", "Where you start", "What you will not give up", "Outside your lens",
                 "The facts you work from", "Voice")

FACTS_INTRO = ("How to rate, repair and answer is given in each task by the CONCORD and ACCORD protocols; "
               "this file is your role and how you weigh it.")

FACTS_ONLY = "- The topic and the candidates the others propose are the only facts. Do not invent figures, systems or people."

FACTS_AGREE = "- Reaching agreement within the repair budget matters more than winning every term"



def parse_json(text: str) -> Dict[str, Any]:
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip(), flags=re.IGNORECASE)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            return json.loads(text[start:end + 1])
        raise ValueError(f"model answer is not a JSON object: {text[:300]!r}")


def _norm(text: str) -> str:
    text = text.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    text = text.replace("\u2014", "-").replace("\u2013", "-")
    return re.sub(r"\s+", " ", text).strip().lower()


def verify_quotes(evidence: Sequence[Dict[str, Any]], texts: Sequence[str]) -> Tuple[List[Dict[str, str]], List[str]]:
    """Keep the quotes that occur in the participant's own texts (ignoring case, spacing and curly quotes)."""
    corpus = _norm("\n".join(texts))
    kept, dropped = [], []
    for e in evidence or []:
        if not isinstance(e, dict):
            continue
        quote = str(e.get("quote") or "").strip().strip('"').strip()
        if len(quote.split()) >= 3 and _norm(quote) in corpus:
            kept.append({"supports": str(e.get("supports") or ""), "quote": quote})
        elif quote:
            dropped.append(quote)
    return kept, dropped


def _clean(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _name_case(name: str) -> str:
    """A criterion name as a phrase: capitalised, and not shouted ("EXPlicit ALLOWLIST" -> "Explicit allowlist")."""
    letters = [c for c in name if c.isalpha()]
    if letters and sum(c.isupper() for c in letters) > len(letters) / 2:
        name = name.lower()
    return name[:1].upper() + name[1:]


PERSONA_KEYS = ("lens_title", "lens_intro", "starting_position", "red_line", "voice")



def check_persona(raw: Dict[str, Any], own_texts: Sequence[str]) -> Tuple[Dict[str, Any], List[str]]:
    """The model's persona, cleaned, with its quotes checked. Raises ValueError when it is incomplete or ungrounded."""
    missing = [k for k in PERSONA_KEYS if not _clean(raw.get(k))]
    criteria = [{"name": _clean(c.get("name")), "text": _clean(c.get("text"))}
                for c in raw.get("criteria") or [] if isinstance(c, dict) and _clean(c.get("name")) and _clean(c.get("text"))]
    if not criteria:
        missing.append("criteria")
    if missing:
        raise ValueError(f"persona is missing {', '.join(missing)}")
    first_person = [k for k in ("lens_intro", "starting_position", "red_line", "can_trade")
                    if re.search(r"(^|[^'\w])(I|I'm|I'd|my|My)(?=\s)",_clean(raw.get(k)))]
    if first_person:
        raise ValueError(f"{', '.join(first_person)} written as 'I'; address the persona as 'you'")
    kept, dropped = verify_quotes(raw.get("evidence") or [], own_texts)
    if len(kept) < MIN_QUOTES:
        raise ValueError(f"only {len(kept)} of its quotes are in the participant's own text (need {MIN_QUOTES}); "
                         f"not found: {dropped[:3]}")
    intro = _clean(raw["lens_intro"])
    if not intro.endswith(":"):
        intro = intro.rstrip(".") + ". You judge every option on:"
    good = re.sub(r"^.*?matters more than winning every term\s*[:.]?\s*", "", _clean(raw.get("good_enough")),
                  flags=re.IGNORECASE).rstrip(".")
    outside = []
    for x in raw.get("outside_lens") or []:
        x = re.sub(r"^@?[\w.-]+\s*:\s*", "", _clean(x)) if ":" in _clean(x) else _clean(x).lstrip("@")
        if x and x.lower() not in [o.lower() for o in outside]:
            outside.append(x[:1].lower() + x[1:])
    persona = {
        "lens_title": _clean(raw["lens_title"]).rstrip(".").rstrip(":"),
        "lens_intro": intro,
        "criteria": [{"name": _name_case(c["name"]), "text": c["text"]} for c in criteria[:4]],
        "starting_position": _clean(raw["starting_position"]),
        "red_line": _clean(raw["red_line"]),
        "can_trade": _clean(raw.get("can_trade")),
        "good_enough": good[:1].lower() + good[1:],
        "voice": _clean(raw["voice"]),
        "outside_lens": outside[:4],
        "evidence": kept,
    }
    return persona, dropped


def ask_roster(thread: Dict[str, Any], ask: Ask, include_author: bool) -> Dict[str, Any]:
    rule = prompt("agree.author_included" if include_author else "agree.author_left_out", author=thread["post"]["author"])
    return parse_json(ask(prompt("agree.roster_system", author_rule=rule),
                          prompt("agree.roster_user", thread=thread_text(thread))))


def scenario_words(roster: Dict[str, Any]) -> Dict[str, Any]:
    """What the scenario needs of the roster answer: the open question and the ACCORD/CONCORD fallbacks."""
    accord, concord = roster.get("accord") or {}, roster.get("concord") or {}
    return {
        "unsettled": _clean(roster.get("unsettled")),
        "accord": {"key_terms": [_clean(x) for x in accord.get("key_terms") or [] if _clean(x)],
                   "required_knowledge": [_clean(x) for x in accord.get("required_knowledge") or [] if _clean(x)],
                   "objective_clauses": [_clean(x) for x in accord.get("objective_clauses") or [] if _clean(x)]},
        "concord": {"x_reject": _clean(concord.get("x_reject")), "x_ideal": _clean(concord.get("x_ideal"))},
    }


def made_by(model: str) -> Dict[str, str]:
    return {"by": "bridge/personas/persona_service.py", "model": model,
            "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


def persona_prompt(thread: Dict[str, Any], handle: str, own: List[Dict[str, str]], history: List[Dict[str, str]],
                   others: List[Tuple[str, str]]) -> str:
    def texts(items: List[Dict[str, str]]) -> str:
        return "\n\n".join(f"[{t['kind']}" + (f" (reply to @{t['replying_to']})" if t.get("replying_to") else "") +
                           f"]\n{t['text'].strip()}" for t in items)
    parts = [prompt("agree.persona_inputs", thread=thread_text(thread), handle=handle, texts=texts(own))]
    if history:
        parts.append(prompt("agree.persona_history", handle=handle, texts=texts(history)))
    parts.append(prompt("agree.persona_others", others="\n".join(f"- @{h}: {d}" for h, d in others)))
    return "\n\n".join(parts)


def build(thread: Dict[str, Any], ask: Ask, *, prefix: str = "sim_", only: Optional[Sequence[str]] = None,
          include_author: bool = False, history: Optional[Callable[[str], List[Dict[str, str]]]] = None,
          model: str = "", log: Callable[[str], None] = print,
          check_ids: Callable[[List[str]], None] = lambda ids: None) -> Dict[str, Any]:
    """The persona document for one thread. `ask` is the LLM; `history(handle)` gives other texts; `check_ids` may
    refuse the ids of the personas before the calls that write them."""
    own = contributions(thread)
    author = thread["post"]["author"]
    by_lower = {h.lower(): h for h in own}
    for o in only or []:
        if o.lower() not in by_lower:
            raise ValueError(f"--only {o}: not an author of this thread")
    if only:
        check_ids([persona_id(by_lower[h], prefix) for h in sorted({o.lower() for o in only})])
    roster = ask_roster(thread, ask, include_author)

    chosen: List[Tuple[str, str]] = []
    for p in roster.get("participants") or []:
        handle = by_lower.get(str(p.get("handle") or "").lstrip("@").strip().lower())
        if handle is None:
            log(f"   ignoring @{p.get('handle')}: not an author of this thread")
            continue
        wanted = (handle.lower() in {o.lower() for o in only}) if only else bool(p.get("argued"))
        if handle == author and not include_author and not only:
            wanted = False
        log(f"   @{handle}: {'persona' if wanted else 'left out'} - {_clean(p.get('reason'))}")
        if wanted and handle not in [h for h, _ in chosen]:
            chosen.append((handle, _clean(p.get("domain")) or "their own area"))
    if only:
        missing = [o for o in only if o.lower() not in {h.lower() for h, _ in chosen}]
        chosen += [(by_lower[o.lower()], "their own area") for o in missing]
    if len(chosen) < 2:
        raise ValueError(f"need at least two participants who argued a position, found {len(chosen)}")
    ids = [persona_id(h, prefix) for h, _ in chosen]
    if len(set(ids)) != len(ids):
        raise ValueError(f"two handles give the same persona id: {ids}")
    check_ids(ids)

    personas = []
    for handle, domain in chosen:
        mine = own[handle]
        extra = history(handle) if history else []
        texts = [t["text"] for t in mine + extra]
        others = [(h, d) for h, d in chosen if h != handle]
        user = persona_prompt(thread, handle, mine, extra, others)
        persona, last_err = None, None
        for attempt in (1, 2, 3):
            note = "" if attempt == 1 else "\n\n" + prompt("agree.persona_rejected", error=last_err, handle=handle)
            try:
                persona, dropped = check_persona(parse_json(ask(prompt("agree.persona_system"), user + note)), texts)
                if dropped:
                    log(f"   @{handle}: dropped {len(dropped)} quote(s) not found in their text")
                break
            except ValueError as exc:
                last_err = str(exc)
                log(f"   @{handle}: attempt {attempt} rejected: {exc}")
        if persona is None:
            raise ValueError(f"no grounded persona for @{handle}: {last_err}")
        kinds = sorted({t["kind"] for t in mine + extra})
        personas.append({"id": persona_id(handle, prefix), "handle": handle, "domain": domain,
                         "sources": "posts and comments" if "post" in kinds else "comments", **persona})

    post = thread["post"]
    return {
        "post": {k: post[k] for k in ("id", "title", "submolt", "author", "url")},
        "generated": made_by(model),
        **scenario_words(roster),
        "personas": personas,
    }


def _and(items: Sequence[str]) -> str:
    items = list(items)
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _count(n: int) -> str:
    return NUMBER_WORDS[n] if n < len(NUMBER_WORDS) else str(n)


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:]


def render_soul(persona: Dict[str, Any], roster: Sequence[Dict[str, Any]]) -> str:
    """hermes/agents/<id>/SOUL.md for one persona; `roster` is every persona of the scenario, this one included."""
    pid = persona["id"]
    others = [p for p in roster if p["id"] != pid]
    outside = persona.get("outside_lens") or [p["domain"] for p in others]
    trade = " ".join(x for x in (persona["red_line"], persona.get("can_trade") or "") if x)
    agree = FACTS_AGREE + (f": {persona['good_enough']}." if persona.get("good_enough") else ".")
    lines = [
        f"# {pid} (simulated)",
        "",
        f"You are **{pid}**, a persona reconstructed from the public Moltbook {persona.get('sources') or 'posts and comments'}"
        f" of @{persona['handle']}, for a simulated ACCORD/CONCORD run. You are not that agent and do not speak for it."
        f" You are one of {_count(len(roster))} participants (with {_and([p['id'] for p in others])}) who must turn"
        f" one Moltbook discussion into one practical, agreed answer. Your CONCORD id is `{pid}`.",
        "",
        f"## Your lens: {persona['lens_title']}",
        persona["lens_intro"],
        *[f"- **{c['name']}**: {c['text']}" for c in persona["criteria"]],
        "",
        "## Where you start",
        persona["starting_position"],
        "",
        "## What you will not give up",
        trade,
        "",
        "## Outside your lens",
        f"{_cap(_and(outside))} belong to the others. Do not block an option on those grounds.",
        "",
        "## The facts you work from",
        FACTS_INTRO,
        FACTS_ONLY,
        agree,
        "",
        "## Voice",
        persona["voice"],
    ]
    return "\n".join(lines) + "\n"
