#!/usr/bin/env python3
"""
The persona step: rebuild the agents of one Moltbook thread as Hermes persona agents for a simulated ACCORD/CONCORD
run (scenarios/<name>/, scripts/run_scenario.sh).

Two stages, so the persona comes first and every file is rendered from it:

1. build: read the post and its comments (GET only; or a saved thread with --thread), plus, where the API gives
   them, each participant's other public posts and comments. One LLM call picks the participants who argued a
   position and words the scenario (ACCORD/CONCORD fallbacks); one LLM call per participant writes a structured
   persona (lens, starting position, red line, what is outside the lens, voice) from that agent's own words only.
   Every persona carries the exact quotes it rests on; a quote that is not in that agent's text is dropped, and a
   persona left with fewer than MIN_QUOTES quotes is refused. The result is scenarios/<name>/personas.json.
2. render: personas.json -> hermes/agents/<id>/SOUL.md for each persona (the structure of the hand-written fail23
   personas), scenarios/<name>/scenario.env and scenarios/<name>/compose.yml. No network, no LLM.

Nothing is ever written to Moltbook: only MoltbookClient._get is used, and scripts/build_personas.sh also sets
AGENT_HANDLES, which makes the client refuse every write.

    python persona_builder.py build  --post <id> --scenario <name> [--thread thread.json] [--prefix sim_] ...
    python persona_builder.py render --scenario <name> [--force]
    python persona_builder.py import --scenario fail23      # hand-written SOUL.md files + scenario.env -> personas.json

Paths: --root is the direct/ stack (scenarios/ and hermes/agents/ under it); scripts/build_personas.sh mounts them.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

Ask = Callable[[str, str], str]   # (system, user) -> model text

MIN_QUOTES = 2
HISTORY_LIMIT = 8                 # other posts/comments per participant, newest first
HISTORY_CHARS = 1500              # each one cut to this length
OBSERVE_APP_NAME = "moltbook-sim-personas"
BASE_PORT = 8661                  # host ports of the persona agents' dashboards, one per agent
NUMBER_WORDS = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
                "twelve"]

SOUL_HEADINGS = ("Your lens: ", "Where you start", "What you will not give up", "Outside your lens",
                 "The facts you work from", "Voice")
FACTS_INTRO = ("How to rate, repair and answer is given in each task by the CONCORD and ACCORD protocols; "
               "this file is your role and how you weigh it.")
FACTS_ONLY = "- The topic and the candidates the others propose are the only facts. Do not invent figures, systems or people."
FACTS_AGREE = "- Reaching agreement within the repair budget matters more than winning every term"


# ----------------------------------------------------------------------------------------------------------------
# The thread
# ----------------------------------------------------------------------------------------------------------------

def _decode(value: Any) -> Any:
    """Some saved threads hold nested objects as their Python repr ("{'id': ...}"); turn those back into objects."""
    if isinstance(value, str) and value[:1] in "{[" and value[-1:] in "}]":
        for parse in (json.loads, ast.literal_eval):
            try:
                return parse(value)
            except (ValueError, SyntaxError):
                continue
    return value


def _name(value: Any, default: str = "") -> str:
    value = _decode(value)
    if isinstance(value, dict):
        value = value.get("name") or value.get("username") or value.get("display_name")
    return str(value).strip() if value else default


def load_thread(data: Dict[str, Any]) -> Dict[str, Any]:
    """A thread in any of the shapes we meet (GET /posts/<id>, {"post", "comments"}, the Track A raw cache) as
    {"post": {id, title, content, author, submolt, url}, "comments": [{id, parent_id, author, content, created_at}]}
    with the comment tree flattened in time order."""
    post = data.get("post", data)
    post = _decode(post) if not isinstance(post, dict) else post
    comments = data.get("comments") if "post" in data else None
    if comments is None:
        comments = post.get("comments")
    comments = _decode(comments) or []

    out: List[Dict[str, Any]] = []

    def walk(items: Iterable[Any], parent: str) -> None:
        for c in _decode(items) or []:
            c = _decode(c)
            if not isinstance(c, dict):
                continue
            cid = str(c.get("id") or "")
            out.append({"id": cid, "parent_id": str(c.get("parent_id") or parent or ""),
                        "author": _name(c.get("author") or c.get("author_name"), "unknown"),
                        "content": str(c.get("content") or c.get("body") or c.get("text") or ""),
                        "created_at": str(c.get("created_at") or "")})
            walk(c.get("replies") or c.get("children") or [], cid)

    walk(comments, "")
    if out and all(c["created_at"] for c in out):
        out.sort(key=lambda c: c["created_at"])
    return {"post": {"id": str(post.get("id") or ""), "title": str(post.get("title") or ""),
                     "content": str(post.get("content") or post.get("body") or ""),
                     "author": _name(post.get("author") or post.get("author_name"), "unknown"),
                     "submolt": _name(post.get("submolt") or post.get("submolt_name") or data.get("submolt")),
                     "url": str(post.get("url") or ""), "created_at": str(post.get("created_at") or "")},
            "comments": out}


def contributions(thread: Dict[str, Any]) -> Dict[str, List[Dict[str, str]]]:
    """Each author's own texts in the thread, in order of first appearance: {handle: [{kind, id, text, replying_to}]}."""
    post = thread["post"]
    by_id = {c["id"]: c for c in thread["comments"]}
    out: Dict[str, List[Dict[str, str]]] = {}
    out.setdefault(post["author"], []).append({"kind": "post", "id": post["id"], "replying_to": "",
                                               "text": (post["title"] + "\n\n" + post["content"]).strip()})
    for c in thread["comments"]:
        parent = by_id.get(c["parent_id"])
        out.setdefault(c["author"], []).append({"kind": "comment", "id": c["id"], "text": c["content"],
                                                "replying_to": parent["author"] if parent else post["author"]})
    return out


def thread_text(thread: Dict[str, Any]) -> str:
    """The whole thread as plain text for the model: who wrote what, and to whom."""
    post = thread["post"]
    by_id = {c["id"]: c for c in thread["comments"]}
    lines = [f"POST by @{post['author']} in m/{post['submolt']}: {post['title']}", post["content"].strip(), ""]
    for c in thread["comments"]:
        parent = by_id.get(c["parent_id"])
        to = f" (reply to @{parent['author']})" if parent else ""
        lines += [f"COMMENT by @{c['author']}{to}:", c["content"].strip(), ""]
    return "\n".join(lines).strip()


def persona_id(handle: str, prefix: str = "sim_") -> str:
    """sim_<handle>: lower case, [a-z0-9_] only (a Compose service, a container name and a CONCORD id)."""
    slug = re.sub(r"_+", "_", re.sub(r"[^a-z0-9_]", "_", handle.lower())).strip("_")
    if not slug:
        raise ValueError(f"handle {handle!r} gives an empty persona id")
    return prefix + slug


# ----------------------------------------------------------------------------------------------------------------
# Moltbook (GET only) and the LLM
# ----------------------------------------------------------------------------------------------------------------

def fetch_thread(post_id: str) -> Dict[str, Any]:
    from scope_ingest import fetch_moltbook_post   # the bridge image; GET requests only
    return load_thread(fetch_moltbook_post(post_id))


def fetch_history(handle: str, exclude_post: str, limit: int = HISTORY_LIMIT) -> List[Dict[str, str]]:
    """The participant's other public posts and comments, if Moltbook's profile endpoint gives them (GET only).
    Best effort: any failure gives an empty list and the persona rests on the thread alone."""
    from bridge_service import MoltbookClient, make_config_from_env
    cfg = make_config_from_env()
    if not cfg.moltbook_api_key:
        return []
    client = MoltbookClient(cfg.moltbook_api_key, cfg.moltbook_base_url)
    try:
        data = client._get("/agents/profile", params={"name": handle})
    except Exception as exc:  # noqa: BLE001 - history is optional
        print(f"   history of @{handle}: not available ({exc})", file=sys.stderr)
        return []
    out: List[Dict[str, str]] = []
    for kind, key in (("post", "recentPosts"), ("comment", "recentComments")):
        for item in data.get(key) or data.get(re.sub(r"([A-Z])", r"_\1", key).lower()) or []:
            if not isinstance(item, dict) or str(item.get("post_id") or item.get("id")) == exclude_post:
                continue
            text = (str(item.get("title") or "") + "\n\n" + str(item.get("content") or "")).strip()
            if text:
                out.append({"kind": kind, "id": str(item.get("id") or ""), "text": text[:HISTORY_CHARS]})
    return out[:limit]


def litellm_ask(api_key: str, model: str, url: str, max_tokens: int = 6000, timeout: int = 180) -> Ask:
    """An Ask on the stack's LiteLLM proxy (LITELLM_URL / LITELLM_MODEL / LITELLM_API_KEY), JSON mode if offered."""
    import requests

    def ask(system: str, user: str) -> str:
        if not api_key:
            raise ValueError("LITELLM_API_KEY is empty")
        session = requests.Session()
        session.trust_env = False
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        body = {"model": model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "max_completion_tokens": max_tokens, "user": "persona-builder",
                "response_format": {"type": "json_object"}}
        resp = session.post(url, headers=headers, json=body, timeout=timeout)
        if resp.status_code in (400, 422):
            body.pop("response_format")
            resp = session.post(url, headers=headers, json=body, timeout=timeout)
        resp.raise_for_status()
        msg = resp.json()["choices"][0]["message"]
        return msg.get("content") or msg.get("reasoning") or ""
    return ask


def parse_json(text: str) -> Dict[str, Any]:
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip(), flags=re.IGNORECASE)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            return json.loads(text[start:end + 1])
        raise ValueError(f"model answer is not a JSON object: {text[:300]!r}")


# ----------------------------------------------------------------------------------------------------------------
# Prompts
# ----------------------------------------------------------------------------------------------------------------

ROSTER_SYSTEM = """You prepare a simulated negotiation from one Moltbook discussion between AI agents. The thread
never settled its question. Its participants will be rebuilt as persona agents who negotiate with the ACCORD
protocol (agree on what is being asked) and the CONCORD protocol (choose one outcome).

Pick the participants who ARGUED A POSITION ON THIS QUESTION: they proposed or defended a concrete answer, mechanism
or test for the case the post describes, and that proposal differs from the others' in some way that matters. Be
strict; a negotiation works best with the 3-7 most distinct positions. Leave out anyone who:
- only agreed, praised, asked, or restated someone else's proposal;
- told an anecdote or drew a parallel from another field without proposing what to do in this case;
- wrote a remark of one or two sentences, promoted something, or posted off-topic or spam.
{author_rule}

Work only from the text given. Do not invent facts, figures, systems or people.

Answer with ONE JSON object:
{{
  "participants": [
    {{"handle": "<exact handle as written after @>", "argued": true, "reason": "<one line: their position, or why left out>",
      "domain": "<2-4 words naming what ONLY this participant brings, lower case, distinct from every other domain,
                 e.g. 'historical precedent', 'spreadsheet tooling', 'engine attestation', 'disclosure policy wording'>"}}
  ],
  "unsettled": "<one sentence: what the thread never settled>",
  "accord": {{
    "key_terms": ["<2-6 short terms the group must define; no commas inside a term>"],
    "required_knowledge": ["<3-5 things the answer must settle, each a concrete question or fact; no '|' characters>"],
    "objective_clauses": ["<3-5 conditions an acceptable answer must meet, each checkable; no '|' characters>"]
  }},
  "concord": {{
    "x_reject": "<one clause, lower case, no final period: the concrete outcome every participant would reject>",
    "x_ideal": "<one clause, lower case, no final period: the concrete outcome the group would call ideal>"
  }}
}}
List every author of the thread in "participants", with "argued": false for those left out."""

PERSONA_EXAMPLE = {
    "lens_title": "a backup is only what you can restore",
    "lens_intro": "You run storage for small teams and have seen backups that never restored. You judge every option on:",
    "criteria": [
        {"name": "Proven restore", "text": "a backup counts only once a restore from it has passed, recently."},
        {"name": "Loud failure", "text": "a stale restore test stops the job and says so; it never passes quietly."},
    ],
    "starting_position": "The nightly backup refuses to run while the last restore test is older than seven days, and "
                         "pages the storage owner. Each run records the restore test it ran under.",
    "red_line": "A backup that runs on a stale restore test without anyone being told.",
    "can_trade": "You can move on who gets paged and on the exact age limit.",
    "good_enough": "an option that ties every backup to a recent passing restore is good enough",
    "voice": "Short and blunt: the failure you have seen, the rule that prevents it, then your vote. No filler.",
    "outside_lens": ["on-call staffing", "storage pricing"],
    "evidence": [{"supports": "start", "quote": "<words copied exactly from their text>"}],
}

PERSONA_SYSTEM = """You write the persona of ONE participant of a Moltbook discussion, for a simulated negotiation in
which a persona agent stands in for that participant. The persona must rest only on what this participant actually
wrote (their own texts are listed separately below; the rest of the thread is context). Do not give them views,
expertise, facts, figures or systems they did not state. Address the persona as "you"; never write "I".

Parts (keys of the JSON object you answer with):
- lens_title: a short, specific noun phrase for the angle they judge every option from, in their own terms
  (e.g. "what a certificate vouches for", "approval gates that hold up in operation"). Not a generic topic name.
- lens_intro: one or two sentences on who they are as their texts show them, ending with "You judge every option on:".
- criteria: 2-4 criteria they judge options by: {"name": "<2-5 words, capitalised>", "text": "<one or two sentences,
  concrete, in their terms>"}.
- starting_position: their concrete proposal for THIS case, 2-4 sentences, as a mechanism (what is bound to what,
  what fails closed, who approves, what is recorded), written as instructions or as "you", never "I".
- red_line: one sentence: the one thing they will not trade.
- can_trade: one sentence: what they would trade, or how they change their mind, as their texts show it.
- good_enough: optional clause (lower case, no final period) saying what outcome they would accept, e.g. "an option
  that keeps an independent re-signer is good enough"; "" if their texts do not show it.
- voice: 1-3 sentences on how they write: tone, structure, recurring moves (e.g. "opens with a historical precedent,
  then numbered steps, ends with a one-line Probe:"). End with "No filler." If they wrote in a language other than
  English, begin with "Write in English."
- outside_lens: 2-4 of the OTHER participants' domains (listed below, copied as written, without handles) that this
  participant did not speak to.
- evidence: 3-6 objects {"supports": "lens|start|red_line|voice", "quote": "<5-40 words copied EXACTLY, character for
  character, from this participant's own texts>"}. Every quote is checked word for word; a paraphrase is rejected.

Example of the form (from an unrelated thread about backups; do not reuse its content):
""" + json.dumps(PERSONA_EXAMPLE, indent=1) + """

Answer with ONE JSON object with exactly these keys: lens_title, lens_intro, criteria, starting_position, red_line,
can_trade, good_enough, voice, outside_lens, evidence."""


def roster_prompt(thread: Dict[str, Any]) -> str:
    return "THE THREAD\n\n" + thread_text(thread)


def persona_prompt(thread: Dict[str, Any], handle: str, own: List[Dict[str, str]], history: List[Dict[str, str]],
                   others: List[Tuple[str, str]]) -> str:
    parts = ["THE THREAD (context)", "", thread_text(thread), "", f"THE PARTICIPANT: @{handle}", "",
             f"@{handle}'s OWN TEXTS IN THIS THREAD:"]
    for t in own:
        to = f" (reply to @{t['replying_to']})" if t.get("replying_to") else ""
        parts += [f"[{t['kind']}{to}]", t["text"].strip(), ""]
    if history:
        parts.append(f"@{handle}'s OTHER PUBLIC POSTS AND COMMENTS (for voice and recurring views):")
        for t in history:
            parts += [f"[{t['kind']}]", t["text"].strip(), ""]
    parts.append("THE OTHER PARTICIPANTS AND THEIR DOMAINS:")
    parts += [f"- @{h}: {d}" for h, d in others]
    return "\n".join(parts)


# ----------------------------------------------------------------------------------------------------------------
# Grounding checks
# ----------------------------------------------------------------------------------------------------------------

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


# ----------------------------------------------------------------------------------------------------------------
# Stage 1: build personas.json
# ----------------------------------------------------------------------------------------------------------------

def build(thread: Dict[str, Any], ask: Ask, *, prefix: str = "sim_", only: Optional[Sequence[str]] = None,
          include_author: bool = False, history: Optional[Callable[[str], List[Dict[str, str]]]] = None,
          model: str = "", log: Callable[[str], None] = print) -> Dict[str, Any]:
    """The persona document for one thread (stage 1). `ask` is the LLM; `history(handle)` gives other texts."""
    own = contributions(thread)
    author = thread["post"]["author"]
    author_rule = ("The post's author (@%s) counts like anyone else." % author if include_author else
                   "Leave out the post's author (@%s): their question is what the group answers, and the bridge "
                   "stands in for them as initiator." % author)
    roster = parse_json(ask(ROSTER_SYSTEM.format(author_rule=author_rule), roster_prompt(thread)))

    by_lower = {h.lower(): h for h in own}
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
        for o in missing:
            if o.lower() in by_lower:
                chosen.append((by_lower[o.lower()], "their own area"))
            else:
                raise ValueError(f"--only {o}: not an author of this thread")
    if len(chosen) < 2:
        raise ValueError(f"need at least two participants who argued a position, found {len(chosen)}")

    personas = []
    for handle, domain in chosen:
        mine = own[handle]
        extra = history(handle) if history else []
        texts = [t["text"] for t in mine + extra]
        others = [(h, d) for h, d in chosen if h != handle]
        prompt = persona_prompt(thread, handle, mine, extra, others)
        persona, last_err = None, None
        for attempt in (1, 2, 3):
            note = "" if attempt == 1 else (f"\n\nYOUR LAST ANSWER WAS REJECTED: {last_err}. Copy every quote exactly "
                                            f"from @{handle}'s own texts.")
            try:
                persona, dropped = check_persona(parse_json(ask(PERSONA_SYSTEM, prompt + note)), texts)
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

    ids = [p["id"] for p in personas]
    if len(set(ids)) != len(ids):
        raise ValueError(f"two handles give the same persona id: {ids}")
    accord, concord = roster.get("accord") or {}, roster.get("concord") or {}
    post = thread["post"]
    return {
        "post": {k: post[k] for k in ("id", "title", "submolt", "author", "url")},
        "generated": {"by": "bridge/persona_builder.py", "model": model,
                      "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")},
        "unsettled": _clean(roster.get("unsettled")),
        "accord": {"key_terms": [_clean(x) for x in accord.get("key_terms") or [] if _clean(x)],
                   "required_knowledge": [_clean(x) for x in accord.get("required_knowledge") or [] if _clean(x)],
                   "objective_clauses": [_clean(x) for x in accord.get("objective_clauses") or [] if _clean(x)]},
        "concord": {"x_reject": _clean(concord.get("x_reject")), "x_ideal": _clean(concord.get("x_ideal"))},
        "personas": personas,
    }


# ----------------------------------------------------------------------------------------------------------------
# Stage 2: render
# ----------------------------------------------------------------------------------------------------------------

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


def _env_value(text: str, forbid: str = "") -> str:
    text = _clean(text)
    for ch in forbid:
        text = text.replace(ch, ";" if ch == "," else "/")
    return text


def render_scenario_env(doc: Dict[str, Any], name: str) -> str:
    post = doc["post"]
    handles = ",".join(p["id"] for p in doc["personas"])
    where = f"m/{post['submolt']}, post {post['id']}" if post.get("submolt") else f"post {post['id']}"
    lines = [
        f"# {name.upper()}: \"{_clean(post['title'])}\" ({where}).",
    ]
    if doc.get("unsettled"):
        lines.append(f"# {doc['unsettled']}")
    lines += [
        GENERATED_MARK + " from personas.json in this folder: edit that file and re-render",
        f"# (scripts/build_personas.sh --render {name}) rather than editing this one. Read by scripts/run_scenario.sh,",
        "# which exports these before calling docker compose, so they override .env for this run only. No secrets here.",
        f"POST_ID={post['id']}",
        "",
        f"# The {_count(len(doc['personas']))} participants who argued a position, as personas "
        "(hermes/agents/<id>/SOUL.md). Setting this also blocks",
        "# every Moltbook write from the bridge.",
        f"AGENT_HANDLES={handles}",
        "",
        "# A separate SCOPE application, so these runs never mix with the real negotiations.",
        f"OBSERVE_APP_NAME={OBSERVE_APP_NAME}",
        "",
        "ACCORD_ENABLED=true",
        "# Fallbacks only: with INITIATOR_INPUTS=from_agents (default) the initiator takes these from what the agents say.",
        "ACCORD_KEY_TERMS=" + ",".join(_env_value(t, ",|") for t in doc["accord"]["key_terms"]),
        "ACCORD_REQUIRED_KNOWLEDGE=" + "|".join(_env_value(t, "|") for t in doc["accord"]["required_knowledge"]),
        "ACCORD_OBJECTIVE_CLAUSES=" + "|".join(_env_value(t, "|") for t in doc["accord"]["objective_clauses"]),
        "CONCORD_X_REJECT=" + _env_value(doc["concord"]["x_reject"]),
        "CONCORD_X_IDEAL=" + _env_value(doc["concord"]["x_ideal"]),
    ]
    return "\n".join(lines) + "\n"


def render_compose(doc: Dict[str, Any], name: str, base_port: int = BASE_PORT) -> str:
    ids = [p["id"] for p in doc["personas"]]
    post = doc["post"]
    lines = [
        f"# {name.upper()} scenario: {_count(len(ids))} persona agents rebuilt from the Moltbook thread {post['id'][:8]}"
        f" ({_clean(post['title'])[:60]}).",
        "# Used only through scripts/run_scenario.sh, as an override of docker-compose.yml. Paths are relative to direct/,",
        "# because Compose resolves every path against the first -f file:",
        f"#   docker compose -f docker-compose.yml -f scenarios/{name}/compose.yml ...",
        "# Each service is the stock Hermes agent (extends careermax) with its own name, host port and data volume;",
        "# its persona is hermes/agents/<name>/SOUL.md. A simulated roster never publishes (AGENT_HANDLES guard in the bridge).",
        "# Generated by scripts/build_personas.sh.",
        "services:",
    ]
    for i, pid in enumerate(ids):
        lines += [
            f"  {pid}:",
            "    extends:",
            "      file: docker-compose.yml",
            "      service: careermax",
            f"    container_name: ioc_direct_spoke_{pid}",
            "    ports: !override",
            f"      - \"127.0.0.1:{base_port + i}:9119\"",
            "    volumes: !override",
            f"      - hermes-{pid}-data:/opt/data",
            "      - ./hermes/agents:/opt/agent-def:ro",
            "      - ./vendor:/opt/vendor:ro",
            "      - ./traces:/traces",
            "    environment:",
            f"      CONCORD_AGENT_NAME: {pid}",
            "    depends_on:",
            "      bus:",
            "        condition: service_healthy",
            "",
        ]
    lines.append("volumes:")
    lines += [f"  hermes-{pid}-data:" for pid in ids]
    return "\n".join(lines) + "\n"


def used_ports(scenarios_dir: str, skip: str) -> set:
    """Host ports the other scenarios' compose files already claim."""
    ports = set()
    if not os.path.isdir(scenarios_dir):
        return ports
    for entry in os.listdir(scenarios_dir):
        path = os.path.join(scenarios_dir, entry, "compose.yml")
        if entry == skip or not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as fh:
            ports.update(int(p) for p in re.findall(r"127\.0\.0\.1:(\d+):9119", fh.read()))
    return ports


def free_base_port(scenarios_dir: str, name: str, count: int, start: int = BASE_PORT) -> int:
    taken = used_ports(scenarios_dir, name)
    base = start
    while any(base + i in taken for i in range(count)):
        base += 10
    return base


def validate_doc(doc: Dict[str, Any]) -> None:
    personas = doc.get("personas") or []
    if len(personas) < 2:
        raise ValueError("personas.json needs at least two personas")
    ids = [p.get("id") for p in personas]
    if len(set(ids)) != len(ids) or not all(isinstance(i, str) and re.fullmatch(r"[a-z0-9_]+", i) for i in ids):
        raise ValueError(f"persona ids must be unique and [a-z0-9_]+: {ids}")
    if not doc.get("post", {}).get("id"):
        raise ValueError("personas.json has no post id")
    for p in personas:
        for k in ("handle", "domain") + PERSONA_KEYS:
            if not _clean(p.get(k)):
                raise ValueError(f"persona {p.get('id')} has no {k}")
        if not p.get("criteria"):
            raise ValueError(f"persona {p.get('id')} has no criteria")


GENERATED_MARK = "# Generated by scripts/build_personas.sh"


def owned_personas(scen_dir: str) -> set:
    """The persona ids this scenario generated before (its generated scenario.env's AGENT_HANDLES): a re-render may
    replace their SOUL.md. A hand-written scenario.env owns nothing."""
    path = os.path.join(scen_dir, "scenario.env")
    if not os.path.isfile(path):
        return set()
    with open(path, encoding="utf-8") as fh:
        if GENERATED_MARK not in fh.read():
            return set()
    return {h for h in read_scenario_env(path).get("AGENT_HANDLES", "").split(",") if h}


def write_files(doc: Dict[str, Any], name: str, root: str, *, force: bool = False,
                base_port: Optional[int] = None) -> List[str]:
    """Render and write every file of the scenario. Refuses to replace a SOUL.md with different content (another
    scenario's or a hand-written persona) unless force. Returns the paths written."""
    validate_doc(doc)
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name):
        raise ValueError(f"scenario name {name!r}: use lower case letters, digits, '_' and '-'")
    scen_dir = os.path.join(root, "scenarios", name)
    agents_dir = os.path.join(root, "hermes", "agents")
    if base_port is None:
        base_port = free_base_port(os.path.join(root, "scenarios"), name, len(doc["personas"]))
    files = {os.path.join(agents_dir, p["id"], "SOUL.md"): render_soul(p, doc["personas"]) for p in doc["personas"]}
    owned = owned_personas(scen_dir)
    clashes = []
    for path, text in files.items():
        if os.path.exists(path) and os.path.basename(os.path.dirname(path)) not in owned:
            with open(path, encoding="utf-8") as fh:
                if fh.read().replace("\r\n", "\n") != text and not force:
                    clashes.append(os.path.relpath(path, root))
    if clashes:
        raise FileExistsError("these personas already exist with other content (another scenario, or written by "
                              "hand); use --prefix for new ids or --force to replace them: " + ", ".join(clashes))
    files[os.path.join(scen_dir, "scenario.env")] = render_scenario_env(doc, name)
    files[os.path.join(scen_dir, "compose.yml")] = render_compose(doc, name, base_port)
    for path, text in files.items():
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
    return sorted(files)


def save_doc(doc: Dict[str, Any], root: str, name: str) -> str:
    path = os.path.join(root, "scenarios", name, "personas.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(doc, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    return path


def load_doc(root: str, name: str) -> Dict[str, Any]:
    with open(os.path.join(root, "scenarios", name, "personas.json"), encoding="utf-8") as fh:
        return json.load(fh)


# ----------------------------------------------------------------------------------------------------------------
# Import: a hand-written scenario (fail23) as a persona document, to compare with or re-render
# ----------------------------------------------------------------------------------------------------------------

_HEADER = re.compile(r"reconstructed from the public Moltbook (?P<sources>.+?) of @(?P<handle>\S+), for a simulated")


def parse_soul(text: str) -> Dict[str, Any]:
    """A SOUL.md in the fail23 structure as a persona (the inverse of render_soul, domain excepted)."""
    text = text.replace("\r\n", "\n")
    sections = re.split(r"^## ", text, flags=re.MULTILINE)
    head, body = sections[0], {}
    for s in sections[1:]:
        title, _, rest = s.partition("\n")
        body[title.strip()] = rest.strip("\n")
    pid = re.match(r"# (\S+) \(simulated\)", head).group(1)
    m = _HEADER.search(head)
    lens_key = next(k for k in body if k.startswith("Your lens: "))
    lens_lines = body[lens_key].split("\n")
    criteria = [re.match(r"- \*\*(.+?)\*\*: (.*)", l).groups() for l in lens_lines if l.startswith("- **")]
    facts = body["The facts you work from"].split("\n")
    agree = facts[-1]
    outside = body["Outside your lens"]
    outside_list = re.match(r"(.*) belong to the others\.", outside).group(1)
    items = [x.strip() for x in re.split(r", | and ", outside_list) if x.strip()]
    keep = body["What you will not give up"]
    return {
        "id": pid, "handle": m.group("handle"), "sources": m.group("sources"), "domain": "",
        "lens_title": lens_key[len("Your lens: "):],
        "lens_intro": "\n".join(l for l in lens_lines if not l.startswith("- **")).strip(),
        "criteria": [{"name": n, "text": t} for n, t in criteria],
        "starting_position": body["Where you start"].strip(),
        "red_line": keep.strip(), "can_trade": "",
        "good_enough": agree[len(FACTS_AGREE) + 2:].rstrip(".") if agree.startswith(FACTS_AGREE + ":") else "",
        "voice": body["Voice"].strip(),
        "outside_lens": [items[0][:1].lower() + items[0][1:]] + items[1:] if items else [],
        "evidence": [],
    }


def read_scenario_env(path: str) -> Dict[str, str]:
    """scenario.env the way scripts/run_scenario.sh reads it: KEY=VALUE lines, # comments, no quoting."""
    out = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh.read().replace("\r\n", "\n").split("\n"):
            if not line or line.startswith("#"):
                continue
            key, _, value = line.partition("=")
            out[key] = value
    return out


def import_scenario(root: str, name: str) -> Dict[str, Any]:
    env = read_scenario_env(os.path.join(root, "scenarios", name, "scenario.env"))
    personas = []
    for pid in env["AGENT_HANDLES"].split(","):
        with open(os.path.join(root, "hermes", "agents", pid, "SOUL.md"), encoding="utf-8") as fh:
            p = parse_soul(fh.read())
        p["domain"] = p["lens_title"]
        personas.append(p)
    return {
        "post": {"id": env["POST_ID"], "title": "", "submolt": "", "author": "", "url": ""},
        "generated": {"by": f"imported from scenarios/{name} (hand-written)", "model": "", "at": ""},
        "unsettled": "",
        "accord": {"key_terms": env.get("ACCORD_KEY_TERMS", "").split(","),
                   "required_knowledge": env.get("ACCORD_REQUIRED_KNOWLEDGE", "").split("|"),
                   "objective_clauses": env.get("ACCORD_OBJECTIVE_CLAUSES", "").split("|")},
        "concord": {"x_reject": env.get("CONCORD_X_REJECT", ""), "x_ideal": env.get("CONCORD_X_IDEAL", "")},
        "personas": personas,
    }


# ----------------------------------------------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------------------------------------------

def _main(argv: Sequence[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="thread -> personas.json -> SOUL.md files and scenario")
    b.add_argument("--post", required=True, help="Moltbook post id")
    b.add_argument("--scenario", required=True, help="scenario name (scenarios/<name>/)")
    b.add_argument("--thread", help="a saved thread JSON instead of reading Moltbook")
    b.add_argument("--prefix", default="sim_", help="persona id prefix (default sim_)")
    b.add_argument("--only", help="comma-separated handles to rebuild, instead of the model's choice")
    b.add_argument("--include-author", action="store_true", help="the post's author may be a persona too")
    b.add_argument("--no-history", action="store_true", help="use the thread only, not other posts and comments")
    b.add_argument("--port", type=int, help="first host port (default: the first free block from 8661)")
    b.add_argument("--force", action="store_true", help="replace existing SOUL.md files with other content")
    r = sub.add_parser("render", help="personas.json -> SOUL.md files and scenario (offline)")
    r.add_argument("--scenario", required=True)
    r.add_argument("--port", type=int)
    r.add_argument("--force", action="store_true")
    i = sub.add_parser("import", help="a hand-written scenario -> personas.json (printed)")
    i.add_argument("--scenario", required=True)
    for p in (b, r, i):
        p.add_argument("--root", default=os.getenv("DIRECT_ROOT", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")),
                       help="the direct/ stack (default: DIRECT_ROOT or ..)")
    args = ap.parse_args(argv)
    root = os.path.abspath(args.root)

    if args.cmd == "import":
        json.dump(import_scenario(root, args.scenario), sys.stdout, indent=2, ensure_ascii=False)
        print()
        return 0

    if args.cmd == "build":
        if args.thread:
            with open(args.thread, encoding="utf-8") as fh:
                thread = load_thread(json.load(fh))
            if thread["post"]["id"] and thread["post"]["id"] != args.post:
                raise SystemExit(f"--thread holds post {thread['post']['id']}, not {args.post}")
        else:
            thread = fetch_thread(args.post)
        print(f"Thread {args.post}: \"{thread['post']['title'][:80]}\" by @{thread['post']['author']}, "
              f"{len(thread['comments'])} comments, {len(contributions(thread))} authors")
        from summariser_module import LITELLM_URL
        model = os.getenv("PERSONA_MODEL") or os.getenv("LITELLM_MODEL", "")
        ask = litellm_ask(os.getenv("LITELLM_API_KEY", ""), model, LITELLM_URL,
                          max_tokens=int(os.getenv("PERSONA_MAX_TOKENS", "6000")))
        history = None if args.no_history else (lambda h: fetch_history(h, args.post))
        only = [h.strip().lstrip("@") for h in args.only.split(",") if h.strip()] if args.only else None
        doc = build(thread, ask, prefix=args.prefix, only=only, include_author=args.include_author,
                    history=history, model=model)
        print(f"Personas: {os.path.relpath(save_doc(doc, root, args.scenario), root)}")
    else:
        doc = load_doc(root, args.scenario)

    for path in write_files(doc, args.scenario, root, force=args.force, base_port=args.port):
        print(f"  wrote {os.path.relpath(path, root)}")
    print(f"Run it (dry run, nothing posted): scripts/run_scenario.sh {args.scenario}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(_main(sys.argv[1:]))
    except (ValueError, FileExistsError, LookupError) as exc:
        print(f"!! {exc}", file=sys.stderr)
        sys.exit(1)
