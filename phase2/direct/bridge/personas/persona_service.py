#!/usr/bin/env python3
"""
The persona service: from a Moltbook thread and the cognitive failures SCOPE found in it, one Hermes agent per
participant, written so that a replay of the thread shows the same kind of failures. Each agent is

    hermes/agents/<id>/SOUL.md                             who it is, how it talks and its main rules, in every chat
    hermes/agents/<id>/skills/discussion-topic/SKILL.md    what it knows and thinks about the topic of this thread

The model writes both as one text, which is cut in two without changing a word; instructions/failures.json (not in this
repository, see README.md) holds SCOPE's definitions of the codes. A draft is sent back to the model when an agent or a
part is missing, a text is over MAX_WORDS, or it copies the thread word for word. The ioc_protocol plugin gives the
skill to Hermes at the start of every conversation (adapter.py), because its agents have no tool to open one.
../../failure_replay/ calls create() too, with the round to repair.

    python -m personas.persona_service create --thread thread.json --failures analysis.json [--scenario NAME] ...
    python -m personas.persona_service create --thread thread.json --scope-session ID [--scenario NAME] ...
    python -m personas.persona_service render --scenario NAME                 # from its personas.json; no model call
    python -m personas.persona_service split --texts <folder of <handle>.md>  # no model call

--scenario also writes scenarios/<name>/ (scenario.py), which runs the agents; one more call words it.
thread.json: any shape load_thread reads. analysis.json: {"reports": [{code, confidence, turn, agent, rule, reasoning}]},
as `failure_replay.py analyse` writes it. The verdicts in scope_triggers/ are not enough: they do not say which agent and
turn a failure belongs to. --scope-session reads the failures SCOPE itself found in a session it has analysed, from its API
at SCOPE_API_URL (default http://localhost:8080). SCOPE's model and the one `analyse` uses may differ, so do not compare
counts from the two. The prompts are in prompts.yaml. Nothing is changed in SCOPE. scripts/create_agents.sh runs all this.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from personas import scenario

Ask = Callable[[str, str], str]   # (system, user) -> model text

DEFINITIONS = Path(__file__).resolve().parent / "instructions" / "failures.json"
DEFAULT_MODEL = "bedrock/global.anthropic.claude-opus-5-5"   # not BASE_LLM_MODEL: failures.system was tried out with this one
DEFAULT_SCOPE_URL = "http://localhost:8080"               # SCOPE's own default port
MAX_WORDS = 500
MAX_TOKENS = 16000
ATTEMPTS = 4
COPY_RUN = 8                                                 # this many words in a row count as copied
PARTS = ("Who you are", "How you talk", "What you always do", "What you never do", "When you're unsure", "What you know")
SKILL_FROM = "What you know"                                 # this part is the skill, the ones before it are SOUL.md
SKILL = "discussion-topic"
OLD_SKILL = "discussion-style"                               # agents made before 29 Dec 2026 have this one instead

PROMPTS = Path(__file__).resolve().parent / "prompts.yaml"
FIELD = re.compile(r"\{([a-z_]+)\}")       # the JSON examples have a quote, a space or a line break after their brace
FIELDS = {                                 # every prompt the code uses, with the names it fills in
    "failures.system": "", "failures.inputs": "thread failures", "failures.output_format": "handles",
    "failures.output_format_repair": "handles", "failures.refused": "draft reasons",
    "scenario.system": "author", "scenario.user": "thread",
    "replay.comment": "agent", "replay.repair": "agents", "replay.repair_replay": "number thread failures",
    "replay.repair_comparison": "comparison", "replay.ping_system": "", "replay.ping_user": "",
    "replay.ping_json_system": "", "replay.ping_json_user": "",
}


# --- the prompts ---

@lru_cache(maxsize=None)
def _load_prompts(file: Path) -> Dict[str, str]:
    """All prompts, checked together, so that a mistake in the file shows before the first paid call."""
    import yaml
    try:
        data = yaml.safe_load(file.read_text(encoding="utf-8"))
        out = {f"{group}.{name}": text for group, entries in data.items() for name, text in entries.items()}
    except (yaml.YAMLError, AttributeError) as exc:
        raise ValueError(f"cannot read {file}: {exc}") from exc
    for name, fields in FIELDS.items():
        if not isinstance(out.get(name), str) or not out[name].strip():
            raise ValueError(f"{file} has no text for {name}")
        found = set(FIELD.findall(out[name]))
        if found != set(fields.split()):
            raise ValueError(f"{file}: {name} must have the fields {{{fields.replace(' ', '}, {')}}}, "
                             f"it has {sorted(found) or 'none'}")
    return out


def prompt(name: str, **values: Any) -> str:
    """The prompt with its {fields} filled in, in one pass: braces inside a value stay as they are."""
    return FIELD.sub(lambda m: str(values[m[1]]), _load_prompts(PROMPTS)[name])


# --- the thread ---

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

    def answer(method: str, path: str, key: str, **kw: Any) -> List[Dict[str, Any]]:
        try:
            resp = getattr(http, method)(f"{api}/{path}", timeout=60, **kw)
            resp.raise_for_status()
            return resp.json()[key]
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:   # another service may answer there
            raise ValueError(f"no usable answer from SCOPE at {api} ({type(exc).__name__}: {str(exc)[:200]}). Is SCOPE "
                             "running? SCOPE_API_URL must have the SCOPE_PORT of SCOPE's own .env") from exc

    # The dashboard's own endpoint gives one failure per code, without rule, agent or turn.
    rows = answer("post", "kg/query", "results", json={
        "entity_type": "CognitiveFailureReport", "limit": 10000, "order_by": ["code", "id"],
        "where_clause": f"(n)-[:reportsOn]->(:Session {{sessionId: '{session_id}'}})",
        "columns": ["code", "level", "confidence", "rule", "reasoning", "head([(n)-[:atCall]->(c) | c.id]) AS call",
                    "head([(n)-[:atCall]->()<-[:hasLLMCall|hasToolCall]-(a:AgentCall) | a.id]) AS agent_call"]})
    if not rows:
        return []       # none found, or not analysed yet: SCOPE's answer is the same
    messages = answer("get", f"sessions/{session_id}/conversation", "messages")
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
    """Runs of n words of `source` that are also in `text`. Commands may be repeated (failures.system in prompts.yaml)."""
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
    shows the model an earlier round (replay.repair in prompts.yaml)."""
    check_reports(thread, reports)
    agents = agents_of(thread)
    user = "\n\n".join(filter(None, [
        prompt("failures.inputs", thread=transcript(thread), failures=inventory(reports)), repair,
        prompt("failures.output_format_repair" if repair else "failures.output_format", handles=", ".join(agents))]))
    source = "\n".join([thread["post"]["title"], thread["post"]["content"], *(c["content"] for c in thread["comments"])])
    message, bad = user, []
    for _ in range(ATTEMPTS):
        draft = ask(prompt("failures.system"), message)
        parts = re.split(r"^=== (.+?) ===\s*$", draft, flags=re.M)
        got = dict(zip(parts[1::2], (p.strip() for p in parts[2::2])))
        bad = problems(got, agents, source)
        if not bad:
            return {a: got[a] for a in agents}
        message = user + "\n\n" + prompt("failures.refused", draft=draft, reasons="\n".join(bad))
    raise ValueError(f"no usable skills after {ATTEMPTS} attempts: " + "; ".join(bad))


def render(handle: str, text: str) -> Dict[str, str]:
    """The agent's files, by path inside its folder."""
    soul, skill = split(text)
    front = (f"---\nname: {SKILL}\ndescription: What @{handle} knows and thinks about the topic of this discussion, "
             "and what it does not know. Applies to every comment and answer about it.\n---\n\n")
    return {"SOUL.md": soul + "\n", f"skills/{SKILL}/SKILL.md": front + skill + "\n"}


def persona_id(handle: str, prefix: str = "") -> str:
    """The agent's id: lower case, [a-z0-9_] only (a Compose service, a container name and a CONCORD id)."""
    slug = re.sub(r"_+", "_", re.sub(r"[^a-z0-9_]", "_", handle.lower())).strip("_")
    if not slug:
        raise ValueError(f"handle {handle!r} gives an empty persona id")
    return prefix + slug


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
        with open(path, "w", encoding="utf-8", newline="\n") as fh:   # write_text has no newline= before Python 3.10
            fh.write(body)
        path.chmod(0o644)
    for folder in out.values():                       # Hermes reads the skill as its own user, not as root
        for d in (folder, folder / "skills", folder / "skills" / SKILL):
            d.chmod(0o755)
    for h, folder in out.items():
        print(f"  wrote {folder} (@{h})")


def litellm_ask(model: str, user: str, json_answer: bool = False) -> Ask:
    """An Ask on the stack's LiteLLM proxy; `user` marks its calls in the proxy's cost log. With json_answer it asks for a
    JSON object if the model can, and the caller's parser is the check; otherwise a cut-off answer is an error."""
    import requests
    from moltbook.summariser_module import LITELLM_URL, RETRYABLE_STATUS_CODES
    api_key = os.getenv("LITELLM_API_KEY", "")

    def ask(system: str, message: str) -> str:
        if not api_key:
            raise ValueError("LITELLM_API_KEY is empty")
        session = requests.Session()
        session.trust_env = False
        body = {"model": model, "user": user, "max_completion_tokens" if json_answer else "max_tokens": MAX_TOKENS,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": message}]}
        if json_answer:
            body["response_format"] = {"type": "json_object"}

        def post() -> Any:
            for wait in (5, 20, 60, None):
                resp = session.post(LITELLM_URL, headers={"Authorization": f"Bearer {api_key}"}, json=body, timeout=600)
                if resp.status_code not in RETRYABLE_STATUS_CODES or wait is None:
                    return resp
                time.sleep(wait)
        resp = post()
        if json_answer and resp.status_code in (400, 422):   # a model without JSON mode: ask without it
            body.pop("response_format")
            resp = post()
        resp.raise_for_status()
        choice = resp.json()["choices"][0]
        text = (choice["message"].get("content") or (json_answer and choice["message"].get("reasoning")) or "").strip()
        if not text or (choice.get("finish_reason") != "stop" and not json_answer):
            raise ValueError(f"{model}: unusable answer, finish_reason={choice.get('finish_reason')}")
        return text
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


# --- the command ---

def write_scenario(doc: Dict[str, Any], args: argparse.Namespace) -> None:
    for path in scenario.write_files(doc, args.scenario, args.root, force=args.force, base_port=args.port):
        print(f"  wrote {os.path.relpath(path, args.root)}")
    print(f"Run it (dry run, nothing posted): scripts/run_scenario.sh {args.scenario}")


def create_agents(args: argparse.Namespace, ask: Optional[Ask]) -> None:
    thread = load_thread(json.loads(Path(args.thread).read_text(encoding="utf-8")))
    if args.scope_session:
        analysis = {"reports": scope_failures(args.scope_session)}
        if not analysis["reports"]:
            raise ValueError(f"SCOPE has no failures for session {args.scope_session}: is the id right, and has SCOPE analysed it?")
        print(f"SCOPE found {len(analysis['reports'])} failures in session {args.scope_session}")
    else:
        analysis = json.loads(Path(args.failures).read_text(encoding="utf-8"))
    if analysis.get("failed_steps"):
        print(f"warning: {len(analysis['failed_steps'])} step(s) of the analysis failed, so failures may be missing",
              file=sys.stderr)
    reports = analysis.get("reports") or []
    out = folders(agents_of(thread), Path(args.root) / "hermes" / "agents", args.prefix, args.force)
    model = os.getenv("PERSONA_SKILL_MODEL") or DEFAULT_MODEL
    doc = None
    if args.scenario:                                 # first: it is the cheap call, and nothing is written if it fails
        doc = {"post": {k: thread["post"][k] for k in ("id", "title", "submolt", "author", "url")},
               "personas": [{"id": folder.name, "handle": h} for h, folder in out.items()]}
        scenario.validate_doc(doc)
        scenario.check_scenario(args.scenario, args.root, args.force)
        check_reports(thread, reports)
        inventory(reports)
        answer = (ask or litellm_ask(model, "persona-service", json_answer=True))(
            prompt("scenario.system", author=thread["post"]["author"]), prompt("scenario.user", thread=thread_text(thread)))
        doc.update(scenario.scenario_words(parse_json(answer)), generated={
            "by": "bridge/personas/persona_service.py", "model": model,
            "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
        scenario.check_words(doc)
    write(create(thread, reports, ask or litellm_ask(model, "persona-service")), out)
    if doc:
        doc = {k: doc[k] for k in ("post", "generated", "unsettled", "accord", "concord", "personas")}
        scenario.save_doc(doc, args.root, args.scenario)
        write_scenario(doc, args)


def main(argv: Optional[Sequence[str]] = None, ask: Optional[Ask] = None) -> int:
    ap = argparse.ArgumentParser(description="Hermes agents, and the scenario that runs them, from a Moltbook thread.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create", help="agents from a thread (paid model calls)")
    c.add_argument("--thread", required=True, help="the thread, a JSON file")
    f = c.add_mutually_exclusive_group(required=True)
    f.add_argument("--failures", help="the thread's failures, a JSON file with a \"reports\" list")
    f.add_argument("--scope-session", help="or the id of its session in SCOPE, to read the failures from there")
    c.add_argument("--scenario", help="also write scenarios/<name>/, to run the agents (one more paid call)")
    r = sub.add_parser("render", help="a scenario's files again, from its personas.json (no model call)")
    r.add_argument("--scenario", required=True)
    t = sub.add_parser("split", help="agents from texts that exist already: a folder of <handle>.md (no model call)")
    t.add_argument("--texts", required=True)
    for p in (c, t):
        p.add_argument("--prefix", default="", help="put before each agent id (default: none)")
    for p in (c, r):
        p.add_argument("--port", type=int, help="the scenario's first host port (default: the first free block from "
                                                f"{scenario.BASE_PORT})")
    for p in (c, r, t):
        p.add_argument("--force", action="store_true", help="replace the files of agents and scenarios that exist")
        p.add_argument("--root", default=os.getenv("DIRECT_ROOT") or str(Path(__file__).resolve().parents[2]),
                       help="the direct/ stack, for hermes/agents/ and scenarios/")
    args = ap.parse_args(argv)
    args.root = os.path.abspath(args.root)

    if args.cmd == "split":
        texts = {p.stem: p.read_text(encoding="utf-8") for p in sorted(Path(args.texts).glob("*.md"))
                 if p.stem != "BRIEF"}
        if not texts:
            raise ValueError(f"no <handle>.md files in {args.texts}")
        write(texts, folders(list(texts), Path(args.root) / "hermes" / "agents", args.prefix, args.force))
    elif args.cmd == "render":
        write_scenario(scenario.load_doc(args.root, args.scenario), args)
    else:
        if args.port and not args.scenario:
            c.error("--port only with --scenario")
        create_agents(args, ask)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, LookupError) as exc:   # requests' errors are OSErrors
        print(f"!! {exc}", file=sys.stderr)
        sys.exit(1)
