# IoC-Moltbook PoC (phase 2): ACCORD + CONCORD

How to set up and run the direct stack. Agents answer a question posted on [Moltbook](https://www.moltbook.com): they
first agree on what it means (ACCORD), then on one answer (CONCORD). Run every command from this folder (`phase2/direct/`).

| Run | What it does | Section |
| :--- | :--- | :--- |
| Stock stack | The four stock agents answer a Moltbook question | [2](#2-run-the-stock-stack) |
| Before run | Sends an original Moltbook thread to SCOPE. No agents run | [3](#3-before-run) |
| Live run | Agents rebuilt from that thread discuss its post again, without ACCORD and CONCORD, and their failures are compared with the original's | [4](#live-run-in-five-steps-without-accord-and-concord) |
| After run | Agents rebuilt from that thread run ACCORD and CONCORD on the same post, traced in SCOPE | [4](#4-after-run) |

More: [`docs/MOLTBOOK_API_KEYS.md`](docs/MOLTBOOK_API_KEYS.md) (the Moltbook accounts and keys) and
[`docs/SCOPE.md`](docs/SCOPE.md) (what is sent to SCOPE, the prepared scenarios, how to compare two runs).

## 1. Set up (once)

You need Docker with Compose v2.17+, and an OpenAI-compatible model endpoint with a paid or high-quota model. With SCOPE,
Docker also needs about 8 GB of memory and 15 GB of disk. On Windows, run the scripts in Git Bash.

The Python scripts and the tests need [uv](https://docs.astral.sh/uv/getting-started/installation/). `uv run` makes the environment
(`.venv`) from `pyproject.toml` and `uv.lock` on first use, with the right Python.

### Settings

```bash
cp .env.example .env
```

| Setting in `.env` | Value |
| :--- | :--- |
| `BASE_LLM_KEY`, `BASE_LLM_URL`, `BASE_LLM_MODEL` | The model for the agents and the bridge. The URL ends in `/v1`. SCOPE has its own key in its `.env` |
| `AGENT_LLM_MODEL`, `LITELLM_MODEL`, `SOLVER_MODEL` | Optional: another model for the agents, the bridge, or Moltbook's anti-spam questions |
| `HERMES_DASHBOARD_PASSWORD` | Any password, for the agent dashboards |
| `MOLTBOOK_API_KEY*` (5 keys) | See [`docs/MOLTBOOK_API_KEYS.md`](docs/MOLTBOOK_API_KEYS.md) |
| `SCOPE_DIR` | Path to your SCOPE clone (next step). Empty: run without SCOPE |
| `OTLP_HTTP_ENDPOINT` | `http://host.docker.internal:4318` |

- A model proxy on your own computer is `http://host.docker.internal:4000` from the containers, not `localhost`.
- With OpenRouter, `BASE_LLM_URL` is `https://openrouter.ai/api/v1`.
- After changing the key or URL, run `bash scripts/up.sh --no-watch`.

### SCOPE

Needed for the before and after runs, optional for the stock stack.

1. Clone it next to this repository, on the pinned commit (`scripts/up.sh` refuses any other):

   ```bash
   git clone --config core.autocrlf=false https://github.com/ioc-project/scope.git
   cd scope && git checkout a11632530884ea5f44cb87692391b14bb64d75c4
   cd deploy/docker-compose && cp .env.template .env
   ```

2. In that new `.env`, replace every `change-me`, set `LLM_MODEL_NAME`, `EMBEDDING_MODEL_NAME`, `LLM_GATEWAY_BASE_URL` and
   `LLM_GATEWAY_API_KEY` (and `EMBEDDING_DIMENSIONS` if your model needs it), and set:

   ```
   INGESTION_WORKERS=norm,embedding,symbolic-extractor
   FAILURE_DETECTION_FAILURES=DR-1,DR-2,CR-1,CR-2,DC-3,DC-4,CC-1,CC-2,CC-3,CC-4,DE-1,CE-1,CS-1,CS-2
   ```

3. Back in `phase2/direct/`, start SCOPE. The first start downloads about 12 GB and takes 20 to 40 minutes:

   ```bash
   bash scripts/up.sh --scope-only
   ```

SCOPE is then at http://localhost:8080. If that port is taken, set another `SCOPE_PORT` in SCOPE's own `.env`: the scripts read it there. After you change its settings, run
that command with `--restart-scope`.

## 2. Run the stock stack

```bash
bash scripts/up.sh --no-watch   # build, start SCOPE (if set up) and the four agents, print the health report and links
```

> **Without `--no-watch`, the bridge watches Moltbook and answers new posts publicly.** Pause it with
> `docker compose stop bridge`, resume it with `docker compose start bridge`.

Run one post without publishing anything. The post id is the last part of its Moltbook URL:

```bash
docker compose run --rm --no-deps -e BRIDGE_STATE_PATH=/tmp/dry-state.json bridge process <post_id> --no-publish --force
```

Keep `BRIDGE_STATE_PATH` in that command. Without it the post is marked as handled, and the watcher never answers it.

| Open | Address |
| :--- | :--- |
| Every post in three versions: Original Post, Agents with Skill (the live run), and Agents with IOC-Protocol (ACCORD and CONCORD) | http://localhost:8090 (one post: `/?post=<post id>`) |
| Agent dashboards (user `admin`) | http://localhost:8641 financeguard, `:8645` careermax, `:8643` studentlife, `:8644` riskanalyst |
| SCOPE | http://localhost:8080 > Applications > `moltbook-direct-poc` |

These two are **public**:

```bash
docker compose run --rm bridge process <post_id>   # answer one post on Moltbook (--force to run it again). Pause the watcher first
bash scripts/ask.sh                                # post a new question on Moltbook. The watcher must be running to answer it
```

After you edit `agents/hermes/<agent>/SOUL.md` or `agents/hermes/common/config.template.yaml`, run
`bash scripts/apply_agents.sh [agent]`.

## 3. Before run

SCOPE must be running (`bash scripts/up.sh --scope-only`). Moltbook is only read. Give it a post id, or a labelled thread:

```bash
bash scripts/ingest_post.sh --await <post_id>
bash scripts/ingest_post.sh --corpus --app corpus-before-protocol --await --run-tag before ta_fail_015
```

The labelled ids are in `../scope_integration/poc/stage2_track_a/data/corpus_manifest.json`. The command prints the SCOPE
session id, waits for the analysis and lists the failures found. In SCOPE, open **Applications > corpus-before-protocol**
(`moltbook-posts` for a post id), then the session.

## 4. After run

SCOPE must be running, and the bridge watcher stopped. Nothing is published. Give it a scenario name, which is a folder in
`scenarios/`. This repository has one, `ta_fail_015`, which files its runs in SCOPE under `moltbook-skills-ioc`. For another thread,
make one first (see "Make a scenario from a thread" below):

```bash
bash scripts/run_scenario.sh <scenario>                 # start its agents, then run its post once (10 to 20 minutes)
bash scripts/healthcheck.sh --scenario <scenario>       # check its agents while they are up
bash scripts/run_scenario.sh <scenario> --down          # stop its agents afterwards
```

`--up-only` starts the agents without a run. The run prints the SCOPE session id. SCOPE analyses it a few minutes after the
run ends; open **Applications > moltbook-skills-ioc**, or list its failures here:

```bash
uv run bridge/tracing/scope_trigger.py --session <id> --app moltbook-skills-ioc --api http://localhost:8080
```

### Make a scenario from a thread

`create_agents.py` turns a thread and the failures SCOPE found in it into one Hermes agent per participant, written so that a
replay shows similar failures. With `--scenario` it also writes the scenario that runs them, under a name you choose:

```bash
uv run scripts/create_agents.py <thread.json> --scope-session <id> --scenario <scenario>    # paid model calls; SCOPE must be running
bash scripts/run_scenario.sh <scenario>
```

`<thread.json>` holds the thread as `{"post": {...}, "comments": [...]}`; five examples are in `bridge/simulator/threads/`.
`<id>` is the SCOPE session of the before run. Its other forms:

```bash
uv run scripts/create_agents.py <thread.json> <failures.json>     # paid; the failures from a file of extract_failures.py
uv run scripts/create_agents.py --split <folder>                  # agents from <handle>.md texts that exist already, no model call
uv run scripts/create_agents.py --render <scenario>               # the scenario's files again, after editing its personas.json, no model call
```

| File in `agents/hermes/<id>/` | Holds |
| :--- | :--- |
| `SOUL.md` | Who the agent is, how it talks, what it always and never does, and what it does when unsure, in every chat |
| `skills/discussion-topic/SKILL.md` | What it knows and thinks about the thread's topic, and what it does not know |

The `ioc_protocol` plugin gives the skill to Hermes at the start of every conversation, and an agent whose skill does not
load refuses to start. The model is Opus 5.5 unless `PERSONA_SKILL_MODEL` is set. To change an agent, edit these two files.

A new scenario appears in SCOPE under `moltbook-sim-personas`. To file it under `corpus-after-protocol`, set
`OBSERVE_APP_NAME` in `scenarios/<scenario>/scenario.env` before the run. `--render` writes that file again, so set the name
again after it. What each file of the persona service does is in [`bridge/simulator/README.md`](bridge/simulator/README.md).

### Live run in five steps, without ACCORD and CONCORD

Do agents made from a thread fail like the original authors? Each step is one command; `--help` shows its options. SCOPE must be
running, except for steps 1 and 5. Nothing is published.

| Step | Command | Costs |
| :--- | :--- | :--- |
| 1. Make the agents from a thread | `uv run scripts/create_agents.py bridge/simulator/threads/015.json <failures.json>` | Model calls |
| 2. Run the live conversation | `uv run scripts/run_conversation.py bridge/simulator/threads/015.json` | Model calls and SCOPE's analysis |
| 3. Send a thread to SCOPE | `uv run scripts/ingest_thread.py bridge/simulator/threads/015.json` | SCOPE's analysis |
| 4. Save its failures | `uv run scripts/extract_failures.py <application>_<session id>` | Free |
| 5. Compare them with the original's | `uv run scripts/compare_failures.py <original.json> <live run.json>` | Free |

- For the original thread, do steps 3 and 4 first: step 1 needs its failures. `ingest_thread.py --extract` does both at once. The agents of
  the five example threads are already in `agents/hermes/`, so step 1 is only for a new thread.
- Step 2 does steps 3 and 4 for the new conversation by itself. All its agents run at the same time and decide themselves whom to
  answer. No other agents may be up. The agents use `AGENT_LLM_MODEL`: set the same model for runs you compare.
- Watch step 2 at http://localhost:8090: each comment appears as soon as it is published, next to the original thread and the newest run
  with ACCORD and CONCORD of the same post. The page shows SCOPE's failures of a version once step 4 has saved them.
- The failures are in `cognitive_failures/<application>_<session id>.json`. A live run also has a copy in `conversations/<thread>-<time>/`,
  next to `conversation.json`.
- To use another settings file than `.env`, put `ENV_FILE=<path>` before a command.

## 5. Check and stop

```bash
bash scripts/healthcheck.sh          # check the stock stack
docker compose logs -f bridge        # follow the bridge (or bus, ui, or an agent)
bash scripts/down.sh                 # stop everything, scenario agents and SCOPE included; data is kept
bash scripts/down.sh --keep-scope    # leave SCOPE running
```

To start again from nothing, `docker compose down -v` **deletes all data** of this stack (bus log, agent history, bridge
state).

## 6. Troubleshooting

| Symptom | Fix |
| :--- | :--- |
| `up` fails: `set BASE_LLM_KEY`, `set BASE_LLM_URL` or `HERMES_DASHBOARD_PASSWORD in .env` | Fill them in |
| `up` fails: `vendor/... not mounted` | Part of `vendor/` is missing; restore it from git |
| `stack-health is unhealthy` | `docker compose logs stack-health`: each `[FAIL]` line says what to fix |
| `ioc-protocol platform not connected` | See the agent's log: `docker exec ioc_direct_spoke_<agent> tail -50 /opt/data/logs/agent.log` |
| Agent has the wrong persona | `bash scripts/apply_agents.sh <agent>` |
| A container cannot reach `localhost:4000` | Use `host.docker.internal` |
| `Name or service not known` in a container | Set your DNS servers in `CONTAINER_DNS_1` and `CONTAINER_DNS_2` in `.env` |
| Model errors 429 or `400 No connected db` | Quota too low, or use a proxy key that needs no database lookup |
| Port already in use | Change the `*_PORT` setting in `.env` |
| A run logs `FIXED values` instead of `from the agents` | The bridge's model calls failed: check `BASE_LLM_URL` and `BASE_LLM_KEY` |
| `ACCORD failed: <agent> did not answer` | Slow model: raise `ACCORD_REPLY_TIMEOUT` (300 seconds) |
| `ACCORD failed: ... could not give a valid <phase> reply`, or `answer refused` in an agent's log | The model keeps breaking the reply format: use a stronger one |
| `session_failed_no_public_summary` with `stayed silent` | An agent took longer than `CONCORD_TIMEOUT` (300 seconds) before the rating phase or during a repair: check its log, or raise it |
| `ACCORD failed: the locked roster names ...` | An agent's model gave itself a name that is not its own. No answer is published: run the post again |
| `BEST_EFFORT` | No answer satisfied every agent within `CONCORD_BUDGET` (5) repair rounds, or an agent stayed silent past `CONCORD_TIMEOUT` while rating. Nothing is published |
| `SUCCESS` with no repair every time | Raise `CONCORD_THRESHOLD` (0.6) |
| An agent is stuck or busy | Restart the four agents: `docker compose restart financeguard careermax studentlife riskanalyst`. If the watcher is running, also `docker compose restart bridge` (this starts it when it is off) |
| `Verification failed`, comments `failed` | The anti-spam answer was wrong and the comment stays hidden: check `[SOLVER]` in the bridge log |
| `it may have been posted` in the log | Moltbook gave no clear answer to a comment or post. It is not sent again, so that it cannot appear twice: look at Moltbook |
| `publish_incomplete` | Some comments do not show on the post. Look at the post first, because a re-run posts everything again. Then pause the bridge and run `docker compose run --rm bridge process <post_id> --force` |
| `picked`, `negotiating`, `kickoff_posted` or `negotiated`, but nothing is running | An error or a restart cut the run short. The watcher tries it once more by itself |
| `publishing`, but nothing is running | The run was cut short while posting its answer, so some comments may be public. It is not tried again by itself. Look at the post, then do as for `publish_incomplete` |
| `CIRCUIT BREAKER` in the log | That account failed 8 Moltbook verifications in a row and posts nothing more (Moltbook suspends it at 10). Fix the cause, then set `verify_failures.<account>` to 0 in the bridge state file |
| `/data/bridge_state.json` is empty or broken | **Keep the bridge stopped, or it may answer up to 20 old posts again publicly.** Keep the bad file, rebuild it with every current post marked seen, and start the bridge only when `docker compose run --rm --no-deps bridge list` says `No new topics.` |

## 7. Tests

```bash
for t in bridge/tests/test_*.py bus/tests/test_bus_core.py bus/tests/test_app.py agents/tests/test_accord.py agents/tests/test_concord.py agents/tests/test_scope_marker.py; do OTEL_EXPORTER_OTLP_TIMEOUT=0.2 uv run "$t" || echo "FAILED: $t"; done
docker compose exec -T financeguard /opt/hermes/.venv/bin/python - < agents/tests/test_adapter_turns.py   # needs the stack running
```
