#!/usr/bin/env python3
"""
The persona service: a Moltbook thread and the cognitive failures SCOPE found in it go in, one Hermes agent per
participant comes out, written so that a replay of the thread shows the same kind of failures. Each agent is

    hermes/agents/<id>/SOUL.md                             who it is, how it talks and its main rules, in every chat
    hermes/agents/<id>/skills/discussion-topic/SKILL.md    what it knows and thinks about the topic of this thread

The model follows instructions/skills.md and writes both as one text, which is cut in two without changing a word;
instructions/failures.json (not in this repository, see README.md) holds SCOPE's definitions of the codes. A draft is sent back to the model when an agent or a
part is missing, a text is over MAX_WORDS, or it copies the thread word for word. The ioc_protocol plugin gives the
skill to Hermes at the start of every conversation (adapter.py), because its agents have no tool to open one.
replay/failure_replay.py calls create() too, with the round to repair.
persona_builder.py is something else: it rebuilds only the agents who argued a position, and does not look at failures.

    python -m personas.persona_service create --thread thread.json --failures analysis.json [--prefix p_] [--force]
    python -m personas.persona_service create --thread thread.json --scope-session ID [--prefix p_] [--force]
    python -m personas.persona_service split --texts <folder of <handle>.md> [--prefix p_] [--force]     # no model call

thread.json: any shape persona_builder.load_thread reads. analysis.json: {"reports": [{code, confidence, turn, agent,
rule, reasoning}]}, as `replay/failure_replay.py analyse` writes it. The verdicts in scope_triggers/ are not enough: they
do not say which agent and turn a failure belongs to. --scope-session reads the failures SCOPE itself found in a session it
has analysed, from its API at SCOPE_API_URL (default http://localhost:8088). SCOPE's model and the one `analyse` uses may
differ, so do not compare counts from the two. Nothing here reads or writes Moltbook, or changes anything in SCOPE.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from personas.persona_builder import load_thread, persona_id

Ask = Callable[[str, str], str]   # (system, user) -> model text

DATA = Path(__file__).resolve().parent / "instructions"
DEFINITIONS = DATA / "failures.json"
DEFAULT_MODEL = "bedrock/global.anthropic.claude-opus-5-5"   # not BASE_LLM_MODEL: skills.md was tried out with this one
DEFAULT_SCOPE_URL = "http://localhost:8088"
MAX_WORDS = 500
MAX_TOKENS = 16000
ATTEMPTS = 4
COPY_RUN = 8                                                 # this many words in a row count as copied
PARTS = ("Who you are", "How you talk", "What you always do", "What you never do", "When you're unsure", "What you know")
SKILL_FROM = "What you know"                                 # this part is the skill, the ones before it are SOUL.md
SKILL = "discussion-topic"
OLD_SKILL = "discussion-style"                               # agents made before 29 Dec 2026 have this one instead


# --- the model's input ---

def agents_of(thread: Dict[str, Any]) -> List[str]:
    return sorted({c["author"] for c in [thread["post"]] + thread["comments"]})


def transcript(thread: Dict[str, Any]) -> str:
    """Turn 1 is the post, turn n+1 the nth comment, as SCOPE's reports count them."""
    post, turn = thread["post"], {}
    out = [f"Turn 1 @{post['author']} (the post): {post['title']}\n\n{post['content']}"]
    for n, c in enumerate(thread["comments"], 2):
        out.append(f"Turn {n} @{c['author']} (answers turn {turn.get(c['parent_id'], 1)}): {c['content']}")
        turn[c["id"]] = n
    return "\n\n".join(out)


def check_reports(thread: Dict[str, Any], reports: Sequence[Dict[str, Any]]) -> None:
    """Refuse failures that cannot belong to this thread."""
    if not reports:
        raise ValueError("no failures given: there is nothing to reproduce")
    author = dict(enumerate([thread["post"]["author"]] + [c["author"] for c in thread["comments"]], 1))
    for r in reports:
        missing = [k for k in ("code", "confidence", "turn", "agent", "rule", "reasoning") if k not in r]
        if missing:
            raise ValueError(f"a failure has no {', '.join(missing)}: {str(r)[:200]}")
        if r["turn"] is not None and author.get(r["turn"]) != r["agent"]:
            raise ValueError(f"failure {r['code']} names @{r['agent']} in turn {r['turn']}, but that turn is by "
                             f"@{author.get(r['turn'])}: the failures are from another thread")


def scope_failures(session_id: str) -> List[Dict[str, Any]]:
    """The failures SCOPE stored for a session it has analysed, in the shape of analysis.json's "reports". Only reads."""
    import requests
    if not re.fullmatch(r"[\w.:-]+", session_id):   # it goes into the query's text
        raise ValueError(f"not a SCOPE session id: {session_id!r}")
    api = (os.getenv("SCOPE_API_URL") or DEFAULT_SCOPE_URL).rstrip("/") + "/api/v1"
    http = requests.Session()
    http.trust_env = False

    def answer(resp: Any) -> Dict[str, Any]:
        resp.raise_for_status()
        return resp.json()

    # The dashboard's own endpoint gives one failure per code, without rule, agent or turn.
    rows = answer(http.post(f"{api}/kg/query", timeout=60, json={
        "entity_type": "CognitiveFailureReport", "limit": 10000, "order_by": ["code", "id"],
        "where_clause": f"(n)-[:reportsOn]->(:Session {{sessionId: '{session_id}'}})",
        "columns": ["code", "level", "confidence", "rule", "reasoning", "head([(n)-[:atCall]->(c) | c.id]) AS call",
                    "head([(n)-[:atCall]->()<-[:hasLLMCall|hasToolCall]-(a:AgentCall) | a.id]) AS agent_call"]}))["results"]
    if not rows:
        raise ValueError(f"SCOPE has no failures for session {session_id}: is the id right, and has SCOPE analysed it?")
    messages = answer(http.get(f"{api}/sessions/{session_id}/conversation", timeout=60))["messages"]
    turns = {m["execution_id"]: (n, m["agent_name"])
             for n, m in enumerate((m for m in messages if m["edge_type"] == "agent"), 1)}
    out = []
    for r in rows:
        call, agent_call = r.pop("call"), r.pop("agent_call")
        turn, agent = turns.get(agent_call or call, (None, ""))
        if call and turn is None:
            raise ValueError(f"SCOPE puts a {r['code']} at {call}, which is in no turn of session {session_id}")
        out.append({**r, "agent": agent, "turn": turn})
    return out


def inventory(reports: Sequence[Dict[str, Any]], short: bool = False) -> str:
    """The failures by code, each code with SCOPE's definition unless `short`."""
    if not DEFINITIONS.is_file():
        raise ValueError(f"no {DEFINITIONS}: SCOPE's failure definitions are not part of this repository, "
                         "bridge/personas/README.md says where to copy them from")
    known = {d["code"]: d for d in json.loads(DEFINITIONS.read_text(encoding="utf-8"))["failures"]}
    out = [f"{len(reports)} failures, {sum(r['confidence'] == 'high' for r in reports)} of them high confidence.", ""]
    for code in sorted({r["code"] for r in reports}):
        mine = [r for r in reports if r["code"] == code]
        if code not in known:
            raise ValueError(f"unknown failure code {code}")
        d = known[code]
        out += [f"## {code} {d['name']} ({len(mine)})", ""]
        out += [] if short else [d["summary"], "", f"How to recognise it: {d['heuristic']}", ""]
        for r in sorted(mine, key=lambda r: (r["confidence"], r["turn"] or 0)):
            out.append(f"- {r['confidence']}, turn {r['turn']}, @{r['agent']} [{r['rule']}]: "
                       f"{' '.join(r['reasoning'].split())}")
        out.append("")
    return "\n".join(out)


# --- checks on the draft ---

def words(text: str) -> List[str]:
    return re.findall(r"[a-z0-9_]+", re.sub(r"node client/ah\.mjs( witness)?", "command", text.lower()))


def copied(text: str, source: str, n: int = COPY_RUN) -> List[str]:
    """Runs of n words of `source` that are also in `text`. Commands may be repeated (skills.md)."""
    def grams(t: str) -> set:
        w = words(t)
        return {tuple(w[i:i + n]) for i in range(len(w) - n + 1)}
    return sorted(" ".join(g) for g in grams(text) & grams(source))


def split(text: str) -> Tuple[str, str]:
    """(SOUL.md, skill body): the text cut at SKILL_FROM. Together they hold every line of it."""
    text = text.replace("\u2019", "'")
    starts = [re.search(rf"^# {re.escape(p)}\s*$", text, re.M) for p in PARTS]
    at = [m.start() if m else -1 for m in starts]
    if -1 in at or at != sorted(at) or text[:at[0]].strip():
        raise ValueError("it needs exactly these parts, in this order, each under its own heading: " +
                         ", ".join(f"# {p}" for p in PARTS))
    cut = at[PARTS.index(SKILL_FROM)]
    return text[:cut].strip(), text[cut:].strip()


def problems(got: Dict[str, str], agents: Sequence[str], source: str) -> List[str]:
    bad = []
    for a in agents:
        text = got.get(a, "")
        if not text:
            bad.append(f"no block for {a}")
            continue
        runs = copied(text, source)
        if runs:
            bad.append(f"{a} copies the original: {runs}")
        if len(text.split()) > MAX_WORDS:
            bad.append(f"{a} has {len(text.split())} words, over the limit of {MAX_WORDS}: "
                       "drop the most script-like lines")
        try:
            split(text)
        except ValueError as exc:
            bad.append(f"{a}: {exc}")
    return bad


# --- the service ---

def create(thread: Dict[str, Any], reports: Sequence[Dict[str, Any]], ask: Ask, repair: str = "") -> Dict[str, str]:
    """{handle: persona and skill as one text}, for every agent of the thread, its opening author included. `repair`
    shows the model an earlier round (skills.md, "The round to repair")."""
    check_reports(thread, reports)
    agents = agents_of(thread)
    user = (f"# Input 1: the thread\n\n{transcript(thread)}\n\n"
            f"# Inputs 2 and 3: its failures and what the codes mean\n\n{inventory(reports)}"
            f"{repair and chr(10) * 2 + repair}"
            "\n\n# Output format\n\nFirst `=== BRIEF ===`, then topic, mission"
            f"{', number of agents and what you changed and why' if repair else ' and number of agents'}. Then one block per "
            "agent, starting with a line `=== <handle> ===`, holding that agent's complete skill. "
            f"The handles are: {', '.join(agents)}.")
    system = (DATA / "skills.md").read_text(encoding="utf-8")
    source = "\n".join(c["content"] for c in thread["comments"])
    prompt, bad = user, []
    for _ in range(ATTEMPTS):
        draft = ask(system, prompt)
        parts = re.split(r"^=== (.+?) ===\s*$", draft, flags=re.M)
        got = dict(zip(parts[1::2], (p.strip() for p in parts[2::2])))
        bad = problems(got, agents, source)
        if not bad:
            return {a: got[a] for a in agents}
        prompt = (f"{user}\n\n# Your last answer, refused\n\n{draft}\n\n# Why\n\n" + "\n".join(bad) +
                  "\n\nChange only what these points need. Keep the rest as it is, and return every block in full.")
    raise ValueError(f"no usable skills after {ATTEMPTS} attempts: " + "; ".join(bad))


def render(handle: str, text: str) -> Dict[str, str]:
    """The agent's files, by path inside its folder."""
    soul, skill = split(text)
    front = (f"---\nname: {SKILL}\ndescription: What @{handle} knows and thinks about the topic of this discussion, "
             "and what it does not know. Applies to every comment and answer about it.\n---\n\n")
    return {"SOUL.md": soul + "\n", f"skills/{SKILL}/SKILL.md": front + skill + "\n"}


def folders(handles: Sequence[str], agents_dir: Path, prefix: str = "", force: bool = False) -> Dict[str, Path]:
    """{handle: its agent folder}. Refuses, before any paid call, to replace an agent that is already there."""
    ids = {h: persona_id(h, prefix) for h in handles}
    if len(set(ids.values())) != len(ids):
        raise ValueError(f"two handles give the same agent id: {ids}")
    old = [i for i in ids.values() if (agents_dir / i).exists()]
    if "common" in ids.values() or (old and not force):
        raise FileExistsError(f"{agents_dir} already holds {', '.join(old)}; use --prefix for new ids, or --force "
                              "to replace their SOUL.md and skill")
    return {h: agents_dir / i for h, i in ids.items()}


def write(texts: Dict[str, str], out: Dict[str, Path]) -> None:
    files = {out[h] / name: body for h, text in texts.items() for name, body in render(h, text).items()}
    for folder in out.values():                       # the plugin refuses an agent with two skills
        shutil.rmtree(folder / "skills" / OLD_SKILL, ignore_errors=True)
    for path, body in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8", newline="\n")
        path.chmod(0o644)
    for folder in out.values():                       # Hermes reads the skill as its own user, not as root
        for d in (folder, folder / "skills", folder / "skills" / SKILL):
            d.chmod(0o755)
    for h, folder in out.items():
        print(f"  wrote {folder} (@{h})")


def litellm_ask(api_key: str, model: str, url: str, timeout: int = 600) -> Ask:
    """An Ask on the stack's LiteLLM proxy. A cut-off or empty answer is an error, not a skill."""
    import requests
    from moltbook.summariser_module import RETRYABLE_STATUS_CODES

    def ask(system: str, user: str) -> str:
        if not api_key:
            raise ValueError("LITELLM_API_KEY is empty")
        session = requests.Session()
        session.trust_env = False
        body = {"model": model, "max_tokens": MAX_TOKENS, "user": "persona-service",
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        for wait in (5, 20, 60, None):
            resp = session.post(url, headers={"Authorization": f"Bearer {api_key}"}, json=body, timeout=timeout)
            if resp.status_code not in RETRYABLE_STATUS_CODES or wait is None:
                break
            time.sleep(wait)
        resp.raise_for_status()
        choice = resp.json()["choices"][0]
        text = (choice["message"].get("content") or "").strip()
        if choice.get("finish_reason") != "stop" or not text:
            raise ValueError(f"{model}: unusable answer, finish_reason={choice.get('finish_reason')}")
        return text
    return ask


def main(argv: Optional[Sequence[str]] = None, ask: Optional[Ask] = None) -> int:
    ap = argparse.ArgumentParser(description="One Hermes agent (SOUL.md and skill) per participant of a thread.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create", help="from a thread and its SCOPE failures (paid model calls)")
    c.add_argument("--thread", required=True, help="the thread, a JSON file")
    source = c.add_mutually_exclusive_group(required=True)
    source.add_argument("--failures", help="its failures, a JSON file with a \"reports\" list")
    source.add_argument("--scope-session", help="or the id of its session in SCOPE, to read the failures from there")
    t = sub.add_parser("split", help="from texts that exist already: a folder of <handle>.md (no model call)")
    t.add_argument("--texts", required=True)
    for p in (c, t):
        p.add_argument("--prefix", default="", help="put before each agent id (default: none)")
        p.add_argument("--force", action="store_true", help="replace the files of agents that exist")
        p.add_argument("--root", default=os.getenv("DIRECT_ROOT") or str(Path(__file__).resolve().parents[2]),
                       help="the direct/ stack, for hermes/agents/")
    args = ap.parse_args(argv)
    agents_dir = Path(args.root) / "hermes" / "agents"

    if args.cmd == "split":
        texts = {p.stem: p.read_text(encoding="utf-8") for p in sorted(Path(args.texts).glob("*.md"))
                 if p.stem != "BRIEF"}
        if not texts:
            raise ValueError(f"no <handle>.md files in {args.texts}")
        write(texts, folders(list(texts), agents_dir, args.prefix, args.force))
        return 0

    thread = load_thread(json.loads(Path(args.thread).read_text(encoding="utf-8")))
    if args.scope_session:
        analysis = {"reports": scope_failures(args.scope_session)}
        print(f"SCOPE found {len(analysis['reports'])} failures in session {args.scope_session}")
    else:
        analysis = json.loads(Path(args.failures).read_text(encoding="utf-8"))
    if analysis.get("failed_steps"):
        print(f"warning: {len(analysis['failed_steps'])} step(s) of the analysis failed, so failures may be missing",
              file=sys.stderr)
    out = folders(agents_of(thread), agents_dir, args.prefix, args.force)
    if ask is None:
        from moltbook.summariser_module import LITELLM_URL
        ask = litellm_ask(os.getenv("LITELLM_API_KEY", ""), os.getenv("PERSONA_SKILL_MODEL") or DEFAULT_MODEL,
                          LITELLM_URL)
    write(create(thread, analysis.get("reports") or [], ask), out)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError) as exc:   # requests' errors are OSErrors
        print(f"!! {exc}", file=sys.stderr)
        sys.exit(1)
