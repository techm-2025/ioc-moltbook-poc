"""Reproduce the SCOPE cognitive failures of a Moltbook thread with agent skills.

  failure_replay.py ping                                        one tiny call per model
  failure_replay.py analyse RUN.json OUT.json                   SCOPE's claim extractor and failure rules on a thread
  failure_replay.py stored RUN.json SESSION OUT.json            the failures SCOPE has stored for its own analysis of the thread
  failure_replay.py inventory ANALYSIS.json OUT.md              the failures, with SCOPE's definitions
  failure_replay.py build RUN.json ANALYSES_DIR OUTDIR [PREV_ROUND_DIR]   the persona service (../bridge/personas/persona_service.py) writes or repairs
  failure_replay.py replay ORIGINAL.json SKILLSDIR OUT.json     each turn after the post is written again, in the same order
  failure_replay.py compare ORIGINAL_ANALYSIS REPLAY_ANALYSIS   the match criteria
  failure_replay.py selftest                                    no model calls

RUN.json is {"post": {id,title,content,author,created_at}, "comments": [{id,parent_id,author,content,created_at}]}.
Environment: BASE_LLM_KEY and BASE_LLM_URL for the skills and the comments, ANALYSIS_LLM_KEY and ANALYSIS_LLM_URL for the
analysis (analysis_env.sh takes them from SCOPE's settings). The keys are never printed."""
import collections, json, logging, os, re, sys, time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCOPE_PARTS = ("ontology/src", "backend/symbolic-extractor/src", "backend/failure-detection/src")
for part in SCOPE_PARTS:
    sys.path.insert(0, str(HERE / "scope" / part))
sys.path.append(str(HERE.parent / "bridge"))  # last: its module names must not hide the plugin's in after/
from personas.persona_service import check_reports, copied, create, inventory, prompt, scope_failures, transcript, words  # noqa: E402,F401  words: for after/

BASE_MODEL = os.getenv("BASE_LLM_MODEL") or "bedrock/global.anthropic.claude-haiku-4-5-20251001-v1:0"
ANALYSIS_MODEL = os.getenv("ANALYSIS_MODEL") or "openai/gpt-4o"  # SCOPE's model: counts of two models cannot be compared
SKILL_MODEL = os.getenv("SKILL_MODEL") or "bedrock/global.anthropic.claude-opus-5-5"
# FAILURE_DETECTION_FAILURES as SCOPE runs it here
CODES = "DR-1 DR-2 CR-1 CR-2 DC-3 DC-4 CC-1 CC-2 CC-3 CC-4 DE-1 CE-1 CS-1 CS-2".split()
NO_CACHE = {"cache": {"no-cache": True}}  # LiteLLM: a repeated run must ask the model again
SAME_LEVEL = 3  # as bridge/tracing/scope_ingest.py

load = lambda p: json.loads(Path(p).read_text())


def save(path, value):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(value if isinstance(value, str) else json.dumps(value, indent=1, ensure_ascii=False))


# ---------------------------------------------------------------- the thread, as the bridge sends it to SCOPE

def context(comments, i):
    """Indexes of the trail down to the comment answered, and of the latest earlier replies to that same comment."""
    at = {c["id"]: n for n, c in enumerate(comments)}
    parent = [at[c["parent_id"]] if at.get(c["parent_id"], n) < n else -1 for n, c in enumerate(comments)]
    trail, p = [], parent[i]
    while p >= 0:
        trail.insert(0, p)
        p = parent[p]
    return trail, [n for n in range(i) if parent[n] == parent[i]][-SAME_LEVEL:]


def input_text(post, comments, i):
    trail, level = context(comments, i)
    out = [f"Original Post (@{post['author']}):\n{post['title']}\n\n{post['content']}"]
    if trail[:-1]:
        out.append("Thread Trail:\n" + "\n".join(
            f"- [Level {n}, Turn {t + 1}, @{comments[t]['author']}]: {comments[t]['content']}"
            for n, t in enumerate(trail[:-1], 1)))
    if trail:
        t = trail[-1]
        out.append(f"Replying To (Level {len(trail)}, Turn {t + 1}, @{comments[t]['author']}):\n{comments[t]['content']}")
    else:
        out.append(f"Replying To: the original post (@{post['author']})")
    if level:
        out.append(f"Earlier Replies on the Same Level (Level {len(trail) + 1}):\n" + "\n".join(
            f"- [Turn {t + 1}, @{comments[t]['author']}]: {comments[t]['content']}" for t in level))
    return "\n\n".join(out)


def message(role, text, name, **extra):
    return {"role": role, "name": name, **extra, "parts": [{"type": "text", "content": text}]}


def session(run):
    """(SessionData, SessionTrajectory): one agent call and one model call per turn, linked by who answers whom."""
    from symbolic_extractor.models import SessionData, SessionTrajectory
    post, comments = run["post"], run["comments"]
    when = lambda s: datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    at = {c["id"]: n + 1 for n, c in enumerate(comments)}
    agents, llms, steps, handoffs = [], [], [], []
    for n, c in enumerate([post] + comments):
        who, t0 = c["author"], when(c["created_at"])
        messages = [message("user", f"{post['title']}\n\n{post['content']}", post["author"])]
        if n == 0:
            prior = f"Title: {post['title']}\n\n{post['content']}"
        else:
            prior = input_text(post, comments, n - 1)
            trail, level = context(comments, n - 1)
            messages += [message("assistant" if comments[t]["author"] == who else "user", comments[t]["content"],
                                 comments[t]["author"]) for t in trail + level]
            parent = at.get(c["parent_id"], 0)
            handoffs.append({"from_call": f"agentcall:{parent if parent < n else 0:03}", "to_call": f"agentcall:{n:03}",
                             "kind": "handoff"})
        a, l = f"agentcall:{n:03}", f"llmcall:{n:03}"
        li = json.dumps(messages, ensure_ascii=False)
        lo = json.dumps([message("assistant", c["content"], who, finish_reason="stop")], ensure_ascii=False)
        agents.append(dict(id=a, name=who, agentName=who, startTime=t0, endTime=t0 + .001, inputContent=prior,
                           outputContent=c["content"]))
        llms.append(dict(id=l, startTime=t0 + .0001, endTime=t0 + .0009, inputContent=li, outputContent=lo,
                         prompt=li, completion=lo, modelName="moltbook-replay", llmName="moltbook-replay"))
        base = dict(name=who, agent_id=who, success=True, description="")
        steps += [dict(base, call_id=a, span_id=a, kind="agent", parent_id="", start_time=t0, duration_ms=1.0,
                       input_text=prior, output_text=c["content"]),
                  dict(base, call_id=l, span_id=l, kind="llm", parent_id=a, start_time=t0 + .0001, duration_ms=.8,
                       input_text=li, output_text=lo)]
    sid = post["id"]
    data = SessionData(session_id=sid, session={"id": sid}, agent_spans=agents, llm_spans=llms, tool_spans=[],
                       input_text=agents[0]["inputContent"], output_text=agents[-1]["outputContent"])
    return data, SessionTrajectory(session_id=sid, steps=steps, handoffs=handoffs,
                                   final_agent_call=agents[-1]["id"])


# ---------------------------------------------------------------- analysis

def reports(nodes, edges, trajectory):
    from failure_detection.engine import Engine
    from failure_detection.reports import detections
    from failure_detection.state import SymbolicState, build_delta
    engine = Engine(trajectory.session_id)
    found = engine.process(build_delta(SymbolicState.from_rows(nodes, edges), trajectory)) + engine.finalize()
    owner = {s["call_id"]: s for s in trajectory.steps}
    out = []
    for d in detections([f for f in found if f.failure in CODES], engine.graph):
        call = owner.get(d["call_id"]) or {}
        out.append({k: d[k] for k in ("code", "level", "confidence", "rule", "reasoning")}
                   | {"agent": call.get("agent_id", ""), "turn": turn_of(d["call_id"])})
    return out


def turn_of(call_id):
    m = re.fullmatch(r"(?:agent|llm)call:(\d{3})", call_id or "")
    return int(m[1]) + 1 if m else None


class FailedSteps(logging.Handler):
    """The extractor logs a failed model call and goes on; a run with a hole in it must not look clean."""
    def __init__(self):
        super().__init__(logging.WARNING)
        self.seen = []

    def emit(self, record):
        text = record.getMessage()
        if " failed" in text:
            self.seen.append(text + (f": {record.exc_info[1]!r}"[:300] if record.exc_info else ""))


def llm_client(model):
    from symbolic_extractor.llm import OpenAIChatClient
    return OpenAIChatClient(api_key=os.environ["ANALYSIS_LLM_KEY"], base_url=os.environ["ANALYSIS_LLM_URL"], model=model)


def analyse(run, llm=None):
    from symbolic_extractor.graph import to_graph
    from symbolic_extractor.pipeline import build_pipeline
    failed = FailedSteps()
    logging.getLogger().addHandler(failed)
    try:
        data, trajectory = session(run)
        result = build_pipeline(llm or llm_client(ANALYSIS_MODEL)).process(data, trajectory=trajectory)
    finally:
        logging.getLogger().removeHandler(failed)
    graph = to_graph(result)
    nodes = [{"id": n["id"], "label": n["label"], "props": n["props"]} for n in graph.node_rows()]
    edges = [{"source": e["from_id"], "type": e["type"], "target": e["to_id"]} for e in graph.edge_rows()]
    return {"model": ANALYSIS_MODEL, "reports": reports(nodes, edges, trajectory), "failed_steps": failed.seen,
            "cost_usd": result.llm_usage.cost_usd, "calls": result.llm_usage.calls, "tokens": result.llm_usage.total_tokens, "nodes": nodes, "edges": edges}


# ---------------------------------------------------------------- comparison

def tally(rows):
    """What is compared: SCOPE's failures by code, confidence and agent."""
    c = collections.Counter
    return {"total": len(rows), "by_code": c(f"{r['code']} {r['confidence']}" for r in rows),
            "high_by_agent": c(f"{r['code']} {r['agent']}" for r in rows if r["confidence"] == "high"),
            "by_agent": c(r["agent"] for r in rows), "codes": sorted({r["code"] for r in rows})}


def pattern(runs):
    """Several analyses as one: what is in most of them, and the mean counts."""
    t, n = [tally(r) for r in runs], len(runs)
    most = lambda sets: sorted(k for k in set().union(*sets) if sum(k in x for x in sets) * 2 > n)
    mean = lambda key: {k: round(sum(x[key][k] for x in t) / n, 2) for k in sorted(set().union(*(x[key] for x in t)))}
    return {"runs": n, "total": round(sum(x["total"] for x in t) / n, 2), "codes": most([set(x["codes"]) for x in t]),
            "high_agents": most([set(x["high_by_agent"]) for x in t]), "by_code": mean("by_code"),
            "high_by_agent": mean("high_by_agent"), "totals": [x["total"] for x in t]}


def compare(originals, replays):
    """Both sides are lists of report lists."""
    a, b = pattern(originals), pattern(replays)
    high = lambda t: {k: v for k, v in t["by_code"].items() if k.endswith("high")}
    ha, hb = high(a), high(b)
    gaps = {k: round(abs(ha.get(k, 0) - hb.get(k, 0)), 2) for k in sorted({**ha, **hb})}
    checks = {
        "same codes, none extra": a["codes"] == b["codes"],
        "high-confidence failures from the same agents": a["high_agents"] == b["high_agents"],
        "high-confidence count of each code within 1": all(g <= 1 for g in gaps.values()),
        "total within 20%": abs(a["total"] - b["total"]) <= .2 * a["total"],
    }
    return {"match": all(checks.values()), "passed": sum(checks.values()), "high_gap": round(sum(gaps.values()), 2),
            "checks": checks, "original": a, "replay": b}


def runs_in(folder, kind="analysis"):
    return [load(p) for p in sorted(Path(folder).glob(f"{kind}[0-9].json"))]


def same_model(*analyses):
    """Refuse to compare failures that different models counted. SCOPE does not record its model: None, only a warning."""
    if any(a.get("model") is None for a in analyses):
        print("note: SCOPE does not record which model found its stored failures; the comparison is only fair if it was "
              f"{ANALYSIS_MODEL}", file=sys.stderr)
    models = {a["model"] for a in analyses if a.get("model") is not None}
    if len(models) > 1:
        sys.exit(f"these analyses were made with different models and cannot be compared: {sorted(map(str, models))}")


def refuse_incomplete(*folders):
    """An analysis with failed steps misses failures: it can neither show a match nor guide a repair."""
    bad = [f"{p}: {len(a['failed_steps'])} failed step(s), the first: {a['failed_steps'][0]}" for folder in folders
           for p in sorted(Path(folder).glob("analysis[0-9].json")) for a in [load(p)] if a.get("failed_steps")]
    if bad:
        sys.exit("\n  ".join(["incomplete analysis, so no result. Delete these files and run it again:", *bad]))


def best(root):
    """The round to repair: most checks passed, then the smallest gap in high-confidence counts."""
    done = [(-c["passed"], c["high_gap"], str(p.parent)) for p in Path(root).glob("round[0-9]/compare.json") for c in [load(p)]]
    return min(done)[2] if done else None


# ---------------------------------------------------------------- models

def chat(model, system, user, max_tokens):
    from openai import OpenAI
    client = OpenAI(api_key=os.environ["BASE_LLM_KEY"], base_url=os.environ["BASE_LLM_URL"], max_retries=4)
    r = client.chat.completions.create(model=model, max_tokens=max_tokens, extra_body=NO_CACHE, messages=[
        {"role": "system", "content": system}, {"role": "user", "content": user}])
    choice = r.choices[0]
    if choice.finish_reason != "stop" or not (choice.message.content or "").strip():
        raise RuntimeError(f"{model}: unusable reply, finish_reason={choice.finish_reason}")
    return choice.message.content.strip()


def replay(original, skills, ask=chat):
    """The same post, reply order and reply tree; every comment after the post is written again by its agent."""
    post, done = original["post"], []
    for i, c in enumerate(original["comments"]):
        done.append(dict(c, content=""))
        done[i]["content"] = ask(BASE_MODEL, skills[c["author"]] + "\n\n" + prompt("replay.comment", agent=c["author"]),
                                 input_text(post, done, i), 6000)
    return {"post": post, "comments": done}


# ---------------------------------------------------------------- skills

def build(run, analyses, previous=None):
    """One skill per agent. `previous` is (skills, replays, their analyses) of the round to repair."""
    repair = ""
    if previous:
        skills, replays, found = previous
        repair = "\n\n".join(
            [prompt("replay.repair", agents="\n\n".join(f"=== {k} ===\n{v}" for k, v in skills.items()))]
            + [prompt("replay.repair_replay", number=n, thread=transcript(one), failures=inventory(its["reports"], short=True))
               for n, (one, its) in enumerate(zip(replays, found), 1)]
            + [prompt("replay.repair_comparison", comparison=json.dumps(compare(
                [a["reports"] for a in analyses], [a["reports"] for a in found]), indent=1))])
    drafts = []

    def ask(system, user):
        drafts.append(chat(SKILL_MODEL, system, user, 16000))
        return drafts[-1]
    skills = create(run, analyses[0]["reports"], ask, repair)
    return {"BRIEF": drafts[-1].partition("=== BRIEF ===")[2].partition("\n=== ")[0].strip(), **skills}


def read_skills(folder):
    return {p.stem: p.read_text() for p in sorted(Path(folder).glob("*.md")) if p.stem != "BRIEF"}


# ---------------------------------------------------------------- command line

def selftest():
    c = lambda i, p, a, s: dict(id=i, parent_id=p, author=a, content=s, created_at=f"2026-01-01T00:0{len(i)}:00Z")
    run = {"post": dict(id="p", title="T", content="Body.", author="x", created_at="2026-01-01T00:00:00Z"),
           "comments": [c("a", "p", "y", "One."), c("bb", "a", "x", "Two."), c("ccc", "a", "y", "Three."), c("dddd", "ccc", "x", "Four.")]}
    assert context(run["comments"], 3) == ([0, 2], []) and context(run["comments"], 2) == ([0], [1])
    data, trajectory = session(run)
    assert [h["from_call"][-1] for h in trajectory.handoffs] == ["0", "1", "1", "3"]
    seen = []
    new = replay(run, {"x": "X", "y": "Y"}, lambda m, s, u, n: seen.append((s[0], u)) or f"new {len(seen)}")
    assert [s for s, _ in seen] == list("yxyx".upper()) and "new 3" in seen[3][1] and "Three." not in seen[3][1]
    row = lambda code, conf, who: dict(code=code, confidence=conf, agent=who)
    base = [row("CE-1", "low", "x")] * 8 + [row("CC-4", "high", "x")] * 2
    match = lambda *runs: compare([base], list(runs))["match"]
    extra, none = base + [row("CS-1", "low", "x")], base[:8]
    assert match(base) and match(base[:-1]) and match(base, base, extra) and match(base, base, none)
    assert not match(none) and not match(base[:-2] + [row("CC-4", "high", "y")] * 2) and not match(extra)
    assert not match(base[3:]) and not match(base, none, none) and not match(base, extra, extra)
    same_model({"model": "m"}, {"model": "m"})
    try:
        same_model({"model": "m"}, {"model": "n"})
    except SystemExit:
        pass
    else:
        raise AssertionError("analyses of two models were compared")
    print("selftest ok")


def main(args):
    cmd, a = args[0], args[1:]
    missing = [part for part in SCOPE_PARTS if not (HERE / "scope" / part).is_dir()]
    if missing and cmd in ("selftest", "ping", "analyse"):
        sys.exit(f"{cmd} needs a copy of SCOPE's code; missing in {HERE / 'scope'}: {', '.join(missing)}. See ../bridge/personas/README.md")
    if cmd == "selftest":
        selftest()
    elif cmd == "ping":
        for model in (BASE_MODEL, SKILL_MODEL):
            print(model, "->", chat(model, prompt("replay.ping_system"), prompt("replay.ping_user"), 2000))
        print("json mode ->", llm_client(ANALYSIS_MODEL).complete_json(prompt("replay.ping_json_system"), prompt("replay.ping_json_user")).data)
    elif cmd == "analyse":
        start, result = time.time(), analyse(load(a[0]))
        save(a[1], result)
        t = tally(result["reports"])
        print(json.dumps({"total": t["total"], "by_code": t["by_code"], "high_by_agent": t["high_by_agent"], "failed_steps": len(result["failed_steps"]),
                          "calls": result["calls"], "tokens": result["tokens"], "cost_usd": result["cost_usd"], "seconds": round(time.time() - start)}))
        if result["failed_steps"]:
            print("INCOMPLETE:", *result["failed_steps"][:5], sep="\n  ")
    elif cmd == "stored":
        try:
            found = scope_failures(a[1])
        except ValueError as exc:
            sys.exit(f"!! {exc}")
        check_reports(load(a[0]), found)
        save(a[2], {"model": None, "scope_session": a[1], "reports": found})
        print(f"{len(found)} failures from SCOPE's session {a[1]}")
    elif cmd == "inventory":
        save(a[1], inventory(load(a[0])["reports"]))
    elif cmd == "build":
        refuse_incomplete(a[1], *a[3:])
        prev = (read_skills(Path(a[3]) / "skills"), runs_in(a[3], "replay"), runs_in(a[3])) if len(a) > 3 else None
        same_model(*runs_in(a[1]), *(prev[2] if prev else []))
        for name, text in build(load(a[0]), runs_in(a[1]), prev).items():
            save(Path(a[2]) / f"{name}.md", text + "\n")
    elif cmd == "best":
        print(best(a[0]) or "")
    elif cmd == "replay":
        original = load(a[0])
        new = replay(original, read_skills(a[1]))
        save(a[2], new)
        print("runs of 8 words shared with the original replies:",
              len(copied("\n".join(c["content"] for c in new["comments"]), "\n".join(c["content"] for c in original["comments"]))))
    elif cmd == "compare":
        refuse_incomplete(*a[:2])
        both = [runs_in(folder) for folder in a[:2]]
        same_model(*both[0], *both[1])
        print(json.dumps(compare(*([x["reports"] for x in found] for found in both)), indent=1))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:] or ["help"])
