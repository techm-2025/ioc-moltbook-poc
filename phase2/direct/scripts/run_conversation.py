"""Step 2: the agents of a thread discuss its post again, live, without ACCORD and CONCORD. PAID: the agents' model calls, then
SCOPE's analysis.

  uv run scripts/run_conversation.py bridge/simulator/threads/015.json
  uv run scripts/run_conversation.py --send-only conversations/<folder>    one that was held but not sent to SCOPE yet

It starts the bus and one agent per author, holds the conversation (bridge/conversation.py), removes the agents, and then does steps 3
and 4. Results: conversations/<thread>-<time>/ with conversation.json, bus.json (every message) and failures.json (also in
cognitive_failures/).

Needs .env (the agents' model is AGENT_LLM_MODEL there, else BASE_LLM_MODEL), a running SCOPE, and the agents in agents/hermes/
(step 1). Moltbook is never contacted. The same post with ACCORD and CONCORD: scripts/run_scenario.sh.
"""
import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import common


def docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout


def wait_connected(agent, tries=90):
    """agent.log survives restarts, so only a connection after the container's last start counts."""
    container = f"ioc_direct_spoke_{agent}"
    since = docker("inspect", "-f", "{{.State.StartedAt}}", container)[:19].replace("T", " ")
    for _ in range(tries):
        log = docker("exec", container, "grep", f"ioc-protocol: {agent} connected", "/opt/data/logs/agent.log").splitlines()
        if since and log and log[-1][:19] >= since:
            return
        time.sleep(2)
    raise RuntimeError(f"{agent} did not connect: docker logs {container}")


def hold(file):
    """The conversation; returns its folder. The agents never stay on the bus after an error."""
    import conversation
    from protocols.bus_client import HttpBus
    thread = conversation.load_thread(json.loads(Path(file).read_text(encoding="utf-8")))
    agents = list(conversation.agent_ids(thread))
    for agent in agents:
        if not (common.DIRECT / "agents/hermes" / agent / "SOUL.md").is_file():
            raise ValueError(f"no agent agents/hermes/{agent}: make the thread's agents with scripts/create_agents.py")
    # The bus is shared, and every agent on it would join the conversation.
    others = re.findall(r"^ioc_direct_(?:bridge$|spoke_.*)", docker("ps", "--format", "{{.Names}}"), re.M)
    if others:
        raise ValueError(f"stop these first (bash scripts/down.sh --keep-scope): {' '.join(others)}")

    out = common.DIRECT / "conversations" / f"{Path(file).stem}-{datetime.now():%Y%m%d-%H%M%S}"
    out.mkdir(parents=True)
    (common.DIRECT / "traces").mkdir(exist_ok=True)   # else Docker makes it, owned by root
    conversation.compose(thread, out)
    stack = ["-f", "docker-compose.yml", "-f", str(out / "compose.yml")]
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))   # so that a kill stops the agents too
    held = False
    try:
        print(f"Starting {len(agents)} agents: {' '.join(agents)}", flush=True)
        common.compose(*stack, "up", "-d", "bus", "ui", *agents)
        print(f"Watch it live: http://localhost:{os.getenv('UI_PORT') or 8090}", flush=True)
        for agent in agents:
            wait_connected(agent)
        time.sleep(5)   # "connected" is logged just before an agent starts to read the bus
        bus = f"http://localhost:{os.getenv('BUS_PORT') or 8091}"
        print("The conversation", flush=True)
        conversation.converse(thread, out, HttpBus(bus))
        held = True
    finally:
        if not held:
            print(f"Stopping the agents. What was said is in {out}; to send it to SCOPE as it is: "
                  f"uv run scripts/run_conversation.py --send-only {out}", file=sys.stderr)
        common.compose(*stack, *(["rm", "-sf"] if held else ["stop"]), *agents)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("thread", nargs="?")
    ap.add_argument("--send-only", metavar="FOLDER", type=Path)
    ap.add_argument("--app", type=common.app_name, default="moltbook-skills", help="SCOPE application (default moltbook-skills)")
    a = ap.parse_args()
    if bool(a.thread) == bool(a.send_only):
        ap.error("give a thread, or --send-only")
    if a.send_only and not all((a.send_only / f).is_file() for f in ("bus.json", "conversation.json")):
        ap.error(f"{a.send_only} has no finished conversation")
    common.load_env()
    common.scope_ready()   # before anything is paid
    out = a.send_only or hold(a.thread)

    from extract_failures import extract
    from ingest_thread import ingest
    try:
        name = ingest(out / "conversation.json", a.app)
    except Exception as exc:
        raise RuntimeError(f"not sent ({exc}); try again without a new conversation: "
                           f"uv run scripts/run_conversation.py --send-only {out} --app {a.app}") from exc
    shutil.copy(extract(name), out / "failures.json")
    print(f"Results: {out}")


if __name__ == "__main__":
    common.run(main)
