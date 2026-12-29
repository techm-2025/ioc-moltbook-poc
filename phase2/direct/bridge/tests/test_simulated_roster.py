#!/usr/bin/env python3
"""Offline test: AGENT_HANDLES (a simulated roster, scenarios/) replaces the four stock agents in the bridge config
and the summariser, and while it is set every Moltbook write is refused before any request is made.
Without it, nothing changes. Each case runs in a fresh interpreter, because the modules read the environment on import.

    docker compose run --rm -T --no-deps --entrypoint python bridge tests/test_simulated_roster.py
"""
import os
import subprocess
import sys

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")

CASE = r"""
import json, sys
sys.path.insert(0, %r)
import bridge_service as bs
from moltbook import summariser_module as sm
cfg = bs.make_config_from_env()
calls = []
client = bs.MoltbookClient("test-key")
client._request = lambda *a, **k: calls.append(a) or {"ok": True}   # no real HTTP either way
refused = None
try:
    client.comment_on_post("post-1", "hello")
except RuntimeError as e:
    refused = str(e)
print(json.dumps({"handles": list(cfg.agent_handles), "expected": sorted(sm.EXPECTED_AGENTS),
                  "prompt_has_roster": all(h in sm.SUMMARIZER_PROMPT for h in cfg.agent_handles),
                  "prompt_placeholders": "__AGENT_" in sm.SUMMARIZER_PROMPT,
                  "refused": refused, "requests": len(calls)}))
""" % HERE


def run(env_extra):
    env = {k: v for k, v in os.environ.items() if k != "AGENT_HANDLES"}
    env.update(env_extra)
    out = subprocess.run([sys.executable, "-c", CASE], env=env, capture_output=True, text=True, check=True).stdout
    import json
    return json.loads(out.strip().splitlines()[-1])


stock = run({})
assert stock["handles"] == ["financeguard", "careermax", "studentlife", "riskanalyst"], stock
assert stock["expected"] == sorted(stock["handles"]), stock
assert stock["prompt_has_roster"] and not stock["prompt_placeholders"], stock
assert stock["refused"] is None and stock["requests"] >= 1, stock   # the stock roster may publish as before

sim = run({"AGENT_HANDLES": " sim_a, SIM_B ,sim_c,, "})
assert sim["handles"] == ["sim_a", "sim_b", "sim_c"], sim
assert sim["expected"] == ["sim_a", "sim_b", "sim_c"], sim
assert sim["prompt_has_roster"] and not sim["prompt_placeholders"], sim
assert sim["refused"] and "AGENT_HANDLES" in sim["refused"], sim
assert sim["requests"] == 0, sim                                     # refused before any request

print("ok: simulated roster replaces the stock agents and never writes to Moltbook")
