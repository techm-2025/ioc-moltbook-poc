# simulator

Creates agents from a Moltbook thread and checks whether they fail like the original ones.

| Folder | What it holds |
|---|---|
| `threads/` | The original threads `002`, `005`, `010`, `014` and `015`. |
| `personas/` | Creates the agents (`../../agents/hermes/<id>/`). |
| `checks/` | Has the agents write the thread again and compares the failures. |

## personas

The persona service. It takes a Moltbook thread and the cognitive failures SCOPE found in it, and writes one Hermes agent per
participant, so that a replay of the thread shows the same kind of failures. Run it with `scripts/create_agents.py` (`--help`
lists the options).

| File | What it does |
|---|---|
| `persona_service.py` | The command. Reads the thread and its failures, asks the model for the agents, checks the answer, and writes `SOUL.md` and `SKILL.md`. |
| `scenario.py` | Only for `--scenario`: writes `../../scenarios/<name>/`, which runs the agents in the stack. |
| `prompts.yaml` | Every prompt, with a comment on when it is used. Edit the wording here. |
| `instructions/failures.json` | SCOPE's definitions of the failures: not in this repository, see below. |

## checks

`checks/` answers the question "do the new agents fail like the original ones?". It has them write the thread again, finds
the failures in the new thread, compares them with the original's and, if they differ, has the persona service repair the agents.

| File | What it does |
|---|---|
| `run.sh` | The command: `ping`, `originals`, then `rounds [N]`. Paid model calls, except `originals`. |
| `failure_replay.py` | The steps of `run.sh`, one by one. Without arguments it prints them. |

All failures come from the running SCOPE. `run.sh rounds` sends each new thread to it with `scripts/ingest_thread.py` (application
`moltbook-replay`) and gets the failures with `scripts/extract_failures.py`, so each replay is a paid analysis by SCOPE. SCOPE does not
record which model it used: keep `LLM_MODEL_NAME` in its `.env` the same for runs you compare. Skills and comments are written by Opus 5.5.

`create_agents.py` and `run.sh originals` and `rounds` need `personas/instructions/failures.json`. It is SCOPE's file and not
part of this repository: copy it from `backend/workers/cognitive-failure-worker/src/cognitive_failure_worker/data/failures.json` in the
SCOPE repository. It holds a `failures` list; each entry has at least a `code`, `name`, `summary` and `heuristic`.

Results go to `phase2/failure-replay/`, which `run.sh` creates and git ignores. Another thread than 015, as an
example (run `originals` first):

    cd checks && ORIG=../threads/014.json bash run.sh rounds

`run.sh` and `create_agents.py` take SCOPE's port from its own `.env`. If you call the Python files yourself and it is not 8080, set
`SCOPE_API_URL`, for example `http://localhost:8088`.

Free check, from `phase2/direct/`: `uv run bridge/simulator/checks/failure_replay.py selftest`
