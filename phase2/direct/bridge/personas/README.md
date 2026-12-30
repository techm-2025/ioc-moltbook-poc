# personas

The persona service. It takes a Moltbook thread and the cognitive failures SCOPE found in it, and writes one Hermes agent per
participant, so that a replay of the thread shows the same kind of failures. Run it with `scripts/create_agents.sh` (`--help`
lists the options).

| File | What it does |
|---|---|
| `persona_service.py` | The command. Reads the thread and its failures, asks the model for the agents, checks the answer, and writes `SOUL.md` and `SKILL.md`. |
| `scenario.py` | Only for `--scenario`: writes `../../scenarios/<name>/`, which runs the agents in the stack. |
| `prompts.yaml` | Every prompt, with a comment on when it is used. Edit the wording here. |
| `instructions/failures.json` | SCOPE's definitions of the failures: not in this repository, see below. |

## failure_replay

`../../failure_replay/` answers the question "do the new agents fail like the original ones?". It has them write the thread again, finds
the failures in the new thread, compares them with the original's and, if they differ, has the persona service repair the agents.

| File | What it does |
|---|---|
| `run.sh` | The command: `ping`, `originals`, then `rounds [N]`. Paid model calls, except `originals`. |
| `failure_replay.py` | The steps of `run.sh`, one by one. Without arguments it prints them. |
| `analysis_env.sh` | Gives the analysis SCOPE's model, address and key, from the SCOPE clone (`SCOPE_DIR` in `.env`). |
| `threads/` | The original threads `002`, `005`, `010`, `014` and `015`. |
| `scope/` | Your copy of SCOPE's claim extractor and failure rules: not in this repository, see below. |

Failures are always counted with SCOPE's model, gpt-4o. SCOPE does not record which model it used, so check `LLM_MODEL_NAME` in its
`.env`; a stored analysis has `"model": null`. An analysis with failed steps is refused, never a match. The original's come from SCOPE's stored analysis; a replay is a new text, so
`failure_replay.py` analyses it with the copy in `failure_replay/scope/`. Skills and comments are written by Opus 5.5.

`create_agents.sh` and `run.sh originals` and `rounds` need `instructions/failures.json`. It is SCOPE's file and not
part of this repository: copy it from `backend/workers/cognitive-failure-worker/src/cognitive_failure_worker/data/failures.json` in the
SCOPE repository. It holds a `failures` list; each entry has at least a `code`, `name`, `summary` and `heuristic`.

The copy of SCOPE's code is not part of this repository either. Some of its files are generated and not in SCOPE's git, so make them
first (needs `uv`; tested with SCOPE `a116325`), in the `ontology/` folder of your SCOPE clone:

    uv run scripts/generate_shacl_shapes.py && uv run scripts/generate_models.py

Then copy these folders of the SCOPE repository to the same paths under
`failure_replay/scope/`: `ontology/src`, `backend/symbolic-extractor/src` and `backend/failure-detection/src`.

| Works without the copy of the code | Needs the copy of the code |
|---|---|
| `scripts/create_agents.sh`, in all its forms (`--scope-session` needs SCOPE running) | `run.sh ping` and `run.sh rounds` |
| `run.sh originals` (needs SCOPE running) | `run.sh originals` with an empty `SESSION=` |
| | `failure_replay.py analyse` and `selftest` |

Results and the Python environment go to `phase2/failure-replay/`, which `run.sh` creates and git ignores. Another thread than 015, as an
example (run `originals` first):

    cd ../../failure_replay && ENV_FILE=../.env ORIG=threads/014.json bash run.sh rounds

`run.sh` and `create_agents.sh` take SCOPE's port from its own `.env`. If you call the Python files yourself and it is not 8080, set
`SCOPE_API_URL`, for example `http://localhost:8088`.

Free check, from `failure_replay/`, once `run.sh` has made the environment: `../../failure-replay/.venv/bin/python failure_replay.py selftest`
