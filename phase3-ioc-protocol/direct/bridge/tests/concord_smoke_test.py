#!/usr/bin/env python3
"""Smoke test for the IOC `ioc-concord` library: 1 initiator (bridge) + 4 scripted participants,
an in-memory list as the broadcast channel, no LLM, no network.

Usage:  python3 concord_smoke_test.py /path/to/cognition-protocols/packages/ioc-concord/src

Scenarios: SUCCESS on seeds, SUCCESS after a repair, BEST_EFFORT (budget exhausted).
Exit code 0 only if every scenario ends as expected on every agent.
"""
import sys

sys.path.insert(0, sys.argv[1])
from ioc_concord.agent import Agent  # noqa: E402

NAMES = ["financeguard", "careermax", "studentlife", "riskanalyst"]
R = ("Reasoning text that is long enough to count as actual reasoning about this candidate, "
     "judged from my own lens and criteria only.")


def run(scores, seeds, repair_text, repair_raw, budget):
    """scores[agent][keyword] -> raw 0-100 for any candidate containing keyword."""
    bridge = Agent("bridge")
    agents = {n: Agent(n) for n in NAMES}
    everyone = {"bridge": bridge, **agents}
    bus, events = [], []

    def handle(sender, step):
        bus.extend((sender, t) for t in step.send)
        events.extend((sender, e.get("event")) for e in step.events)

    def raw(n, cand):
        for kw, v in scores[n].items():
            if kw in cand:
                return v
        return 50

    handle("bridge", bridge.start(
        NAMES, "Choose NYU (no aid) or ASU ($25k/yr scholarship)",
        "heavy debt, no job leads, isolated, lost aid",
        "no debt, strong placement, thriving, safe renewal",
        {"type": "string", "description": "a recommendation: the school and conditions"},
        params={"satisfaction_threshold": "0.6", "B": budget}))

    for _ in range(100):
        progressed = False
        while bus:
            sender, text = bus.pop(0)
            for n, a in everyone.items():
                if n != sender:
                    handle(n, a.receive(text))
                    progressed = True
        for n, a in agents.items():
            for task in a.due():
                progressed = True
                if task["kind"] == "init-reply":
                    cand = seeds[n]
                    handle(n, a.submit_init_reply(task["run_id"], 10, 95, cand,
                                                  "Rationale from my lens. " + R, raw(n, cand), R))
                elif task["kind"] == "score":
                    handle(n, a.submit_score(task["run_id"],
                                             [(c["id"], raw(n, c["candidate"]), R) for c in task["candidates"]]))
                elif task["kind"] == "repair":
                    handle(n, a.submit_repair(task["run_id"], repair_text,
                                              "Repair rationale. " + R, repair_raw, R))
        if not progressed:
            break
    return {n: a.report() for n, a in everyone.items()}, sorted({e for _, e in events})


def show(title, reports, evs):
    print(f"\n== {title}")
    for n, r in reports.items():
        print(f"  {n:13s}", {k: r.get(k) for k in ("outcome", "winner", "rounds", "status")} if isinstance(r, dict) else r)
    print("  events:", evs)


def outcomes(reports):
    return {n: (r.get("outcome") if isinstance(r, dict) else None) for n, r in reports.items()}


ok = True

# 1. SUCCESS on seeds: everyone rates ASU high enough.
happy = {n: {"ASU": 85, "NYU": 75} for n in NAMES}
rep, ev = run(happy, {n: "ASU with scholarship" for n in NAMES}, "unused", 90, budget=3)
show("1. expect SUCCESS on seeds", rep, ev)
ok &= set(outcomes(rep).values()) == {"SUCCESS"}

# 2. SUCCESS after a repair: seeds split, repair text clears everyone.
split = {
    "financeguard": {"safeguards": 85, "ASU": 90, "NYU": 20},
    "careermax": {"safeguards": 85, "ASU": 30, "NYU": 80},
    "studentlife": {"safeguards": 85, "ASU": 40, "NYU": 80},
    "riskanalyst": {"safeguards": 85, "ASU": 20, "NYU": 40},
}
seeds = {"financeguard": "ASU with scholarship", "careermax": "NYU", "studentlife": "NYU", "riskanalyst": "ASU only if safe"}
rep, ev = run(split, seeds, "ASU with renewal safeguards and career fund", 85, budget=3)
show("2. expect SUCCESS after >=1 repair round", rep, ev)
ok &= set(outcomes(rep).values()) == {"SUCCESS"}

# 3. BEST_EFFORT: repair still rated low by one agent.
stubborn = {n: dict(v) for n, v in split.items()}
stubborn["riskanalyst"]["safeguards"] = 10
rep, ev = run(stubborn, seeds, "ASU with renewal safeguards and career fund", 85, budget=2)
show("3. expect BEST_EFFORT (budget 2)", rep, ev)
ok &= set(outcomes(rep).values()) == {"BEST_EFFORT"}

print("\nRESULT:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
