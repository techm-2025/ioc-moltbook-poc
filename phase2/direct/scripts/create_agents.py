"""Step 1: one Hermes agent per author of a thread, written so that a replay shows the failures SCOPE found in the original.

  uv run scripts/create_agents.py <thread.json> <failures.json>          PAID model calls; the file extract_failures.py saved
  uv run scripts/create_agents.py <thread.json> --scope-session <id>     the same, with the failures read from SCOPE
  uv run scripts/create_agents.py --render <scenario>                    its files again from an edited personas.json; free
  uv run scripts/create_agents.py --split <folder of <handle>.md>        agents from texts that exist already; free

Writes agents/hermes/<id>/ (SOUL.md and skills/discussion-topic/SKILL.md) and, with --scenario, scenarios/<name>/ for
scripts/run_scenario.sh. The key and address of the model are BASE_LLM_KEY and BASE_LLM_URL in .env. The model is Opus 5.5 unless
PERSONA_SKILL_MODEL is set. Moltbook is not called.
"""
import argparse
import os

import common


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("thread", nargs="?")
    ap.add_argument("failures", nargs="?")
    ap.add_argument("--scope-session", metavar="ID", help="read the failures from this SCOPE session")
    ap.add_argument("--render", metavar="SCENARIO")
    ap.add_argument("--split", metavar="FOLDER")
    ap.add_argument("--scenario", metavar="NAME", help="also write scenarios/<name>/ (one more paid call)")
    ap.add_argument("--prefix", help="put before each agent id")
    ap.add_argument("--port", help="the scenario's first host port")
    ap.add_argument("--force", action="store_true", help="replace agents and scenarios that exist")
    a = ap.parse_args()
    if [bool(a.thread), bool(a.render), bool(a.split)].count(True) != 1:
        ap.error("give a thread, or --render, or --split")
    if a.thread and bool(a.failures) == bool(a.scope_session):
        ap.error("give the thread's failures: a file, or --scope-session")
    if not a.thread and (a.scenario or a.scope_session):
        ap.error("--scenario and --scope-session go with a thread")

    options = [x for name in ("prefix", "port") if getattr(a, name) for x in (f"--{name}", getattr(a, name))]
    options += ["--force"] * a.force + ["--root", str(common.DIRECT)]
    if a.render:
        command = ["render", "--scenario", a.render]
    elif a.split:
        command = ["split", "--texts", a.split]
    else:
        from tracing.scope_trigger import bare_session_id
        common.load_env()
        for key in ("BASE_LLM_KEY", "BASE_LLM_URL"):
            if not os.getenv(key):
                raise ValueError(f"set {key} in {common.ENV_FILE}")
        os.environ.update(LITELLM_API_KEY=os.environ["BASE_LLM_KEY"], LITELLM_URL=common.on_host(os.environ["BASE_LLM_URL"]))
        command = ["create", "--thread", a.thread]
        command += ["--failures", a.failures] if a.failures else ["--scope-session", bare_session_id(a.scope_session)]
        command += ["--scenario", a.scenario] if a.scenario else []
    from simulator.personas import persona_service   # after load_env: its modules read the settings
    persona_service.main(command + options)


if __name__ == "__main__":
    common.run(main)
