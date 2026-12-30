# personas

The persona service: it writes Hermes agents, and the scenario that runs them, from a Moltbook thread. Run it with
`scripts/create_agents.sh` (`--help` lists the options). It has two modes:

| Mode | Agents | Scenario |
|---|---|---|
| `--mode failures`, the default | One per participant, with a `SOUL.md` and a skill, so that a replay of the thread shows the cognitive failures SCOPE found in it. The failures come from a file, or with `--scope-session <id>` from SCOPE's own analysis. | With `--scenario <name>` |
| `--mode agree` | Only those who argued a position, as personas with a `SOUL.md`, who negotiate an agreement | Always |

| Path | What it is |
|---|---|
| `persona_service.py` | The command, and the failures mode. |
| `agreement.py` | The agree mode: choosing the participants, checking their quotes, and the text of `SOUL.md`. |
| `scenario.py` | Writes `../../scenarios/<name>/` for both modes. |
| `thread.py` | Reads a thread, from a file or from Moltbook. |
| `prompts.yaml` | Every prompt, by mode, with a comment on when it is used. Edit the wording here; `prompts.py` loads it. |
| `instructions/failures.json` | SCOPE's definitions of the failures: not in this repository, see below. |
| `replay/failure_replay.py` | Analyses a thread, has the skills written or repaired, replays the thread and compares the failures. Without arguments it prints its commands. |
| `replay/run.sh` | Runs it: `ping`, `originals`, then `rounds [N]`. Paid model calls, except `originals`. |
| `replay/analysis_env.sh` | Gives the analysis SCOPE's model, address and key, from the SCOPE clone (`SCOPE_DIR` in `.env`). |
| `replay/scope/` | Not in this repository: your copy of SCOPE's claim extractor and failure rules, see below. |
| `replay/threads/` | The original threads `005`, `014` and `015`. |

Failures are always counted with SCOPE's model, gpt-4o. The original's come from SCOPE's stored analysis; a replay is a new text, so
`failure_replay.py` analyses it with the copy in `replay/scope/`. Skills and comments are written by Opus 5.5.

The failures mode of `create_agents.sh` and `run.sh originals` and `rounds` need `instructions/failures.json`. It is SCOPE's file and not
part of this repository: copy it from `backend/workers/cognitive-failure-worker/src/cognitive_failure_worker/data/failures.json` in the
SCOPE repository. It holds a `failures` list; each entry has at least a `code`, `name`, `summary` and `heuristic`.

The copy of SCOPE's code is not part of this repository either. To add it, copy these folders of the SCOPE repository to the same paths under
`replay/scope/`: `ontology/src`, `backend/symbolic-extractor/src` and `backend/failure-detection/src`.

| Works without the copy of the code | Needs the copy of the code |
|---|---|
| `scripts/create_agents.sh`, in all its forms (`--scope-session` needs SCOPE running) | `run.sh ping` and `run.sh rounds` |
| `run.sh originals` (needs SCOPE running) | `run.sh originals` with an empty `SESSION=` |
| | `failure_replay.py analyse` and `selftest` |

Results and the Python environment go to `phase2/failure-replay/`, which `run.sh` creates and git ignores. Another thread than 015, as an
example (run `originals` first):

    cd replay && ENV_FILE=../../../.env ORIG=threads/014.json bash run.sh rounds

Free check, from `replay/`, once `run.sh` has made the environment: `../../../../failure-replay/.venv/bin/python failure_replay.py selftest`
