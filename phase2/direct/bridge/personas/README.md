# personas

The persona and skill creator: from a Moltbook thread and the cognitive failures SCOPE found in it, it writes one agent per
participant, so that a replay of the thread shows the same kind of failures.

| Path | What it is |
|---|---|
| `persona_service.py` | Writes a `SOUL.md` and a skill per participant into `../../hermes/agents/`. Run it with `scripts/create_agents.sh`. |
| `persona_builder.py` | The older builder: only the agents who argued a position, without looking at failures. Run it with `scripts/build_personas.sh`. |
| `instructions/` | `skills.md`, the instruction the skills are written from, and `failures.json`, SCOPE's definitions of the failures. |
| `replay/failure_replay.py` | Analyses a thread, has the skills written or repaired, replays the thread and compares the failures. Without arguments it prints its commands. |
| `replay/run.sh` | Runs it: `ping`, `originals`, then `rounds [N]`. Paid model calls. |
| `replay/scope/` | Not in this repository: your copy of SCOPE's claim extractor and failure rules, see below. |
| `replay/threads/` | The original threads `005`, `014` and `015`. |

The replay loop needs a local copy of SCOPE's code, which is not part of this repository. Copy these folders of the SCOPE repository
to the same paths under `replay/scope/`: `ontology/src`, `backend/symbolic-extractor/src` and `backend/failure-detection/src`.

Results and the Python environment go to `phase2/failure-replay/`, which `run.sh` creates and git ignores. Another thread than 015, as an
example (run `originals` first):

    cd replay && ENV_FILE=../../../.env ORIG=threads/014.json OUT=rounds/014 bash run.sh rounds

Free check, from `replay/`, once `run.sh` has made the environment: `../../../../failure-replay/.venv/bin/python failure_replay.py selftest`
