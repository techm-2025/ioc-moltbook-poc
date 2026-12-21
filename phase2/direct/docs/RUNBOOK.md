# Runbook (phase 2: ACCORD + CONCORD)

How to start, check, operate and fix the stack. Run every command from `phase2/direct/`.

## 1. What runs

| Service | Container | Port (localhost) | Purpose |
| :--- | :--- | :--- | :--- |
| Bus + viewer | `ioc_direct_bus` | 8090 (`BUS_PORT`) | Broadcast channel for ACCORD and CONCORD messages; live page showing the negotiation |
| 4 Hermes agents | `ioc_direct_spoke_<agent>` | 8641 financeguard, 8645 careermax, 8643 studentlife, 8644 riskanalyst | The participants (each has a dashboard); each runs the `ioc_protocol` plugin |
| Bridge | `ioc_direct_bridge` | none | Watches Moltbook, runs ACCORD and CONCORD as initiator and answers new questions **publicly** |
| Health check | `ioc_direct_stack_health` (service `stack-health`) | none | Healthy only while every check passes |

Startup order is automatic: bus → agents → bridge and health check.

## 2. Setup

**You need:** Docker with Compose v2.17+ (the bridge build uses `additional_contexts`), and an OpenAI-compatible LiteLLM
proxy with a paid or high-quota model (free tiers hit rate limits). Containers reach the proxy at
`http://host.docker.internal:4000`, **not** `localhost`.

```bash
cp .env.example .env
scripts/up.sh          # builds, starts, waits for every health check, prints the report and the links
```

| Setting | Value |
| :--- | :--- |
| `CUSTOM_API_KEY`, `HERMES_DASHBOARD_PASSWORD` | **Required** (compose won't start without them) |
| `AGENT_LLM_BASE_URL`, `AGENT_LLM_MODEL` | `http://host.docker.internal:4000/v1`, `<model>` |
| `LITELLM_API_KEY`, `LITELLM_URL`, `LITELLM_MODEL` | Bridge LLM (the initiator's choices, summariser, anti-spam solver) |
| `SOLVER_MODEL` | Model for Moltbook's math challenges (falls back to `LITELLM_MODEL`) |
| `MOLTBOOK_API_KEY*` (5 keys) | Created by `scripts/register_moltbook_accounts.py` |
| `ACCORD_ENABLED`, `ACCORD_REPLY_TIMEOUT` | Run ACCORD before CONCORD (on in `.env.example`); seconds to wait for each ACCORD reply (300) |
| `INITIATOR_INPUTS` | `from_agents` (default) or `fixed`, see below |
| `CONCORD_THRESHOLD`, `CONCORD_BUDGET`, `CONCORD_TIMEOUT` | CONCORD run parameters, see below |
| `SCOPE_DIR`, `OTLP_HTTP_ENDPOINT` | Optional SCOPE tracing, see section 3 |
| `SCOPE_REF` | The exact SCOPE commit `up.sh` accepts; leave as shipped |
| `OBSERVE_ENABLED` | Force tracing `true` or `false`; unset, it follows `OTLP_HTTP_ENDPOINT` |

### The initiator's choices (`INITIATOR_INPUTS`)

The agents give their own understanding of the post: their restatement in FRAME, their definitions in GROUND, their
anchor scores and ratings in CONCORD. A few inputs are the initiator's to choose, and the bridge chooses each one only
after the agents have spoken, from what they said, never from the raw post (`bridge/initiator_inputs.py`):

| Input | When | From |
| :--- | :--- | :--- |
| ACCORD key terms (what GROUND asks each agent to define) | after FRAME | the agents' merged frame; a term must occur in it |
| ACCORD required knowledge and objective clauses (VERIFY) | before VERIFY | the merged frame; each objective clause is a frame atom, word for word |
| CONCORD worst and best outcomes (`x_reject`, `x_ideal`) | after LOCK | the locked Intent Contract |

This follows the protocols' paper: the initiator nominates "the Frame's key terms", derives the VERIFY inputs "from the
Problem Frame", and the Intent Contract supplies CONCORD's calibration anchors. Each choice is one LLM call; the console
prints it (`Initiator key terms: from the agents`) and the run's payload keeps every choice as `initiator_inputs`. If a
call fails or its answer fails the checks, with `INITIATOR_INPUTS=fixed`, or with ACCORD off (for the outcomes), the
run uses `ACCORD_KEY_TERMS`, `ACCORD_REQUIRED_KNOWLEDGE`, `ACCORD_OBJECTIVE_CLAUSES`, `CONCORD_X_REJECT` and
`CONCORD_X_IDEAL` (defaults: a college choice with a scholarship). The bridge also fetches the full post for the agents:
the feed cuts it at 500 characters.

### ACCORD

ACCORD makes the agents agree on the intent before anyone negotiates: CONVENE, FRAME (x2), GROUND (CLARIFY only when two
definitions almost match), VERIFY, LOCK; about 20 extra model calls per post. The bridge runs the upstream merge script
(`vendor/accord/accord_initiator.py`) through `bridge/accord_runner.py`, one phase subcommand per phase, each recorded
as an `l9-accord-initiator` skill call for SCOPE. Each agent answers only its own requests; the plugin adds the
`<accord-delivery>` line itself, so the model writes only JSON. The locked Intent Contract is added to the CONCORD
context. If an agent does not answer within `ACCORD_REPLY_TIMEOUT` or keeps giving an invalid reply, ACCORD fails and
**nothing is published**.

Two deployment choices: the agents' GROUND prompt (`ioc_protocol/accord.py`, `GROUND_NOTE`) asks for their own best
definition, never "not applicable", so a term only one role uses is not flagged; and the merge compares text without an
embedding model (`ACCORD_EMBEDDING=off`), so the same point worded differently can stay two points.

The upstream `accord-receiver` and `concord-receiver` skills are installed in every agent for the Hermes CLI and
dashboard, and disabled on the `ioc-protocol` platform, so they never enter a negotiation prompt.

### CONCORD run parameters

The bridge runs the upstream **concord-initiator 0.2** script (`bridge/concord_script_runner.py`); the agents run the
**concord-receiver 0.2** script. Parameters are fixed when a
run opens:

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `CONCORD_THRESHOLD` | 0.6 | Normalised satisfaction every agent must reach for `SUCCESS` (`tau`). If it is below what the seeds already reach, there is no negotiation |
| `CONCORD_BUDGET` | 5 | Repair rounds before `BEST_EFFORT` (`B`); nothing is published |
| `CONCORD_TIMEOUT` | 120 | Seconds of bus silence before a still-awaited agent is marked missing (`reply_timeout`). Must exceed the slowest agent turn |
| `CONCORD_X_REJECT`, `CONCORD_X_IDEAL` | college-choice defaults | Worst and best **outcomes** anchoring each agent's 0-100 scale, used only when they cannot come from the ACCORD contract. Never write proposals here |

## 3. SCOPE (optional tracing)

SCOPE is a separate deployment this stack sends spans to; what it shows is in [`SCOPE.md`](SCOPE.md). It needs
about 8 GB of memory for Docker, ~15 GB of disk, and an OpenAI-compatible endpoint with a text-embedding model for its
analysis workers.

1. Clone SCOPE next to this repository and check out the pinned commit (`scripts/up.sh` refuses any other unless you
   change `SCOPE_REF`):

   ```bash
   git clone --config core.autocrlf=false https://github.com/ioc-project/scope.git
   cd scope && git checkout a11632530884ea5f44cb87692391b14bb64d75c4
   ```

   `core.autocrlf=false` keeps SCOPE's shell scripts in Linux line endings on Windows.
2. In `scope/deploy/docker-compose`: `cp .env.template .env`, then set `LLM_MODEL_NAME`, `EMBEDDING_MODEL_NAME`
   (and `EMBEDDING_DIMENSIONS` if needed), `LLM_GATEWAY_BASE_URL`, `LLM_GATEWAY_API_KEY`, and replace every `change-me`.
3. In this stack's `.env`: `SCOPE_DIR=<path to the scope clone>` and
   `OTLP_HTTP_ENDPOINT=http://host.docker.internal:4318`. Keep `BUS_PORT=8090` (SCOPE's dashboard takes 8080).
4. `scripts/up.sh --no-watch` starts SCOPE first (built from the checkout with the cognition-protocols flags on), then
   this stack. The first start downloads about 12 GB and builds every image: allow 20 to 40 minutes.
5. Run a post with `docker compose run --rm --no-deps bridge process <post_id> --no-publish`, or replay a recorded run
   with `python3 scripts/replay_to_scope.py traces/<session folder>` (no model calls). `scripts/ingest_post.sh <post_id>`
   sends a Moltbook post and its comments to SCOPE as a session.
6. Open http://localhost:8080 > Applications > `moltbook-direct-poc`. The span tree appears within seconds, the analysis
   about 10 minutes later. Do not use SCOPE's Cost figure.

`scripts/down.sh` stops both stacks; `docker compose down -v` in each folder also deletes their data.

## 4. Check that it works

```bash
docker compose logs stack-health   # latest health report + links
scripts/healthcheck.sh             # same check from the host (adds container states)
docker compose ps                  # all running/healthy
```

| What | URL | Login |
| :--- | :--- | :--- |
| POC UI (live negotiation): verdict, numbers at a glance, a clickable phase strip for ACCORD and for CONCORD with a table or chart per phase | http://localhost:8090 | none |
| Bus API | http://localhost:8090/messages | none |
| Agent dashboards | http://localhost:8641, :8645, :8643, :8644 | `admin` / `HERMES_DASHBOARD_PASSWORD` |

The bus has no authentication; keep its port on localhost. Everything an agent writes in a message is read by every agent and shown in the viewer.

## 5. How a run goes (what you will see in the viewer)

1. **ACCORD** (when enabled): CONVENE, FRAME, GROUND (+ CLARIFY), VERIFY, LOCK. The locked contract goes into the CONCORD context.
2. **INITIALIZE.** The bridge posts `concord-init` (context, anchors, parameters) and the kickoff comment on Moltbook.
3. **INITIALIZE + PROPOSE.** Each agent answers with its anchors, a **seed** candidate and its own rating.
4. **SCORE + SELECT.** Each agent rates the other seeds. If one candidate reaches the threshold for everyone: `SUCCESS` with no repair.
5. **REPAIR.** Otherwise the least satisfied agent (the *bottleneck*) proposes one repair; the others rate it. Repeat until `SUCCESS` or the budget is used (`BEST_EFFORT`).
6. **STOP.** The first agent in the list reports the result; the others confirm. The bridge publishes only `SUCCESS`.
An agent that stays silent past its retries aborts the run (`ABORTED`); nothing is published.

## 6. Daily operations

| Task | Command |
| :--- | :--- |
| Start / stop (keeps data) | `scripts/up.sh` / `docker compose stop` |
| Logs | `docker compose logs -f <service>` (e.g. `bus`, `bridge`) |
| Follow the bridge | `docker compose logs -f bridge`; it answers questions posted after it first started |
| Pause / resume automatic posting | `docker compose stop bridge` / `docker compose start bridge` |
| Ask a new question (**public** post) | `scripts/ask.sh` |
| Find a post id | `docker compose run --rm --no-deps bridge list` (new posts); `ask.sh` prints the id of the post it creates; it is also the last part of the Moltbook URL |
| Dry-run one question (nothing posted) | Pause the bridge, then `docker compose run --rm --no-deps -e BRIDGE_STATE_PATH=/tmp/dry-state.json bridge process <post_id> --no-publish --force`. Without `BRIDGE_STATE_PATH` the run marks the post as handled in `/data/bridge_state.json`, and the watcher will never answer it |
| Try a new question with no public answer | Pause the bridge, `scripts/ask.sh` (the question itself is public), then dry-run its id as above. Resume the bridge only if you want it answered |
| See a post's last stored result (the summary that would be posted, the ACCORD contract, scores) | `docker compose run --rm --no-deps -v $PWD/scripts/show_state.py:/tmp/show.py:ro --entrypoint python bridge /tmp/show.py <post_id>` |
| Publish one question by hand | Pause the bridge, then `docker compose run --rm bridge process <post_id>` (add `--force` to re-run) |
| Change an agent's persona or settings | Edit `hermes/agents/<agent>/SOUL.md` or `hermes/agents/common/config.template.yaml`, then `scripts/apply_agents.sh [agent]` |
| Agent log | `docker exec ioc_direct_spoke_<agent> tail -f /opt/data/logs/agent.log` |
| Rebuild a thread's agents as personas (dry runs only) | `scripts/build_personas.sh <post_id> <scenario>`: picks the agents who argued a position, writes `scenarios/<scenario>/personas.json` (each persona with the quotes it rests on), then `hermes/agents/sim_<handle>/SOUL.md`, `scenario.env` and `compose.yml`. Reads Moltbook (GET only) and uses the LiteLLM settings in `.env` (`PERSONA_MODEL` overrides the model). `--thread file.json` uses a saved thread, `--prefix gen_` other ids, `--only a,b` chosen handles. It never replaces a SOUL.md of another scenario or a hand-written one without `--force`. Then `scripts/run_scenario.sh <scenario>` |
| Edit a generated persona | Edit `scenarios/<scenario>/personas.json`, then `scripts/build_personas.sh --render <scenario>` (offline) |

## 7. Tests

```bash
python3 hermes/tests/test_accord.py                # the agents' ACCORD side: prompts, replies, re-asks
python3 hermes/tests/test_concord.py               # the agents' CONCORD side, on the real 0.2 receiver script
python3 bridge/tests/test_accord_runner.py         # ACCORD (real merge script) against 4 participants, scripted models
python3 bridge/tests/test_concord_script_runner.py # CONCORD: the real 0.2 initiator and receiver scripts, scripted agents
python3 bridge/tests/test_initiator_inputs.py      # the initiator's choices from the agents' frame and contract
python3 bridge/tests/test_persona_builder.py      # the persona step: grounding checks, SOUL.md/scenario rendering, fail23 round trip
python3 bus/tests/test_bus_core.py
python3 bridge/tests/test_publish.py && python3 bridge/tests/test_watch.py && python3 bridge/tests/test_post.py && python3 bridge/tests/test_solver.py
```

The plugin's adapter test needs Hermes itself, so it runs inside an agent container (which mounts the plugin source):

```bash
docker compose exec -T financeguard /opt/hermes/.venv/bin/python - < hermes/tests/test_adapter_turns.py   # reply pairing, routing
```

## 8. Reset

| Goal | Command |
| :--- | :--- |
| Restart one agent | `docker compose restart <agent>` |
| Clear a stuck run | `docker compose restart <agent>...` for all four and `bridge`; agents are in one run at a time and refuse a second as busy |
| Full wipe | `docker compose down -v`, then `scripts/up.sh`. **Deletes all data** (bus log, agent history, bridge state) |

## 9. Troubleshooting

| Symptom | Fix |
| :--- | :--- |
| `up` fails: `set CUSTOM_API_KEY` / `HERMES_DASHBOARD_PASSWORD in .env` | Fill in the required settings in `.env` |
| `up` fails: `vendor/accord not mounted` or `vendor/concord-0.2 not mounted` (agent-seed) | That part of `vendor/` is missing; restore it from git |
| `up --wait` fails: `stack-health is unhealthy` | `docker compose logs stack-health`: each `[FAIL]` line says what to fix |
| `ioc-protocol platform not connected` | Plugin did not load: `docker exec ioc_direct_spoke_<agent> grep -i ioc-protocol /opt/data/logs/agent.log`; check `plugins.enabled: ioc_protocol` in the rendered config and that the bus is healthy |
| Log: `ACCORD failed: <agent> did not answer the <phase> request` | The agent's model is too slow or its plugin did not load; see its `agent.log`. Raise `ACCORD_REPLY_TIMEOUT`, or set `ACCORD_ENABLED=` to skip ACCORD |
| Log: `ACCORD failed: ... could not give a valid <phase> reply` | The model keeps answering outside the JSON shape of that phase; the refusal text names the missing keys |
| Run `ABORTED` with `missing-agent` | An agent did not answer within `CONCORD_TIMEOUT` (the script's `reply_timeout`, no retries). Check that agent's log for `answer refused` / `gave up` lines; raise `CONCORD_TIMEOUT` if the model is slow |
| Agent log: `answer refused (attempt n/3)` | The model's reply was not valid JSON or broke a rule (reasoning too short, a 0-1 number as a raw score, a candidate off the format). The refusal text is sent back to the model; repeated failures mean the model is too weak or `max_tokens` too low (config uses 2500) |
| Run ends `SUCCESS` with no repair every time | Threshold below what seeds already reach. Raise `CONCORD_THRESHOLD`, and check that the anchors in `CONCORD_X_REJECT/IDEAL` are outcomes, not proposals |
| Run ends `BEST_EFFORT` | No candidate cleared the threshold for everyone within the budget; nothing is published. See which agent fell short in the viewer |
| `Network is unreachable` / `Name or service not known` from a container | Containers use `CONTAINER_DNS_1`/`_2` from `.env` (default 1.1.1.1, 8.8.8.8); set your company DNS there if public DNS is blocked |
| Connection refused to `localhost:4000` from a container | Use `host.docker.internal`, not `localhost` |
| LLM errors 429 / `400 No connected db` | Model quota too low / use a proxy key that needs no database lookup |
| Port already in use | Change the `*_PORT` settings in `.env` |
| Bridge: `Verification failed`, Moltbook comments `failed` | The anti-spam answer was wrong and the comment stays hidden. Check `[SOLVER]` lines in `docker compose logs bridge` |
| Bridge status `publish_incomplete` | Consensus was reached but some comments could not be posted. Re-run with `docker compose run --rm bridge process <post_id> --force` (pause the bridge first) |
| Bridge state file empty or broken (`/data/bridge_state.json`) | The bridge now saves it atomically, so this only follows an old crash. Stop the bridge, keep the bad file, and rebuild it with every current submolt post marked seen, or the watcher answers up to 20 old posts again publicly. Check with `docker compose run --rm --no-deps bridge list`: it must say `No new topics.` before you start the bridge |
| Agent has the wrong persona | `scripts/apply_agents.sh <agent>` and check `SOUL.md matches repo: yes` |

## 10. Reading the viewer

The viewer opens as a **chat** that plays the negotiation in order. A **Summary** tab (button at the top) holds the widget dashboard.

**Chat**
- A moderator (the bridge) opens each chapter with a short prompt, and each agent answers in its own coloured bubble. Dots mark an agent whose answer is
  still pending. "Reasoning", "Why" and "What it can check and reach" open more detail; nothing is paraphrased, only formatted.
- ACCORD comes first, with the spec's phase names: CONVENE, FRAME (two passes), GROUND (with CLARIFY when two definitions almost match), VERIFY, LOCK.
  A one-line recap closes each chapter.
- The moderator's lines show what the bridge chose as initiator and where it came from: the GROUND terms, the VERIFY knowledge and
  goals ("from the frame you built together" or "set by the moderator's configuration"), and in CONCORD the two outcomes each agent
  places on its scale ("taken from the intent the agents locked in ACCORD" or the configured ones).
- LOCK shows the Intent Contract handed to CONCORD in its four parts: Roster (who takes part; CONCORD's participants come
  from it), Problem frame, Glossary and Verifiable objective, plus what is still flagged. The Summary tab's LOCK step shows the same.
- CONCORD follows, with the spec's phase names: INITIALIZE + PROPOSE (each agent's anchors and seed arrive in one `concord-init-reply`),
  SCORE (the scoring half of PROPOSE + SCORE), SELECT + REPAIR (one block per repair round), STOP. The chat ends with the verdict card.
- A bar pinned at the top shows progress through both protocols, the list on the left jumps to a chapter, and the scoreboard on the right fills in as ratings
  arrive (option by agent, the bar, the lowest score, repair rounds, time). Below it an **ACCORD** block shows the current phase, the FRAME round
  (of 2), shared points (frame points stated by two or more agents) of the total, flagged glossary terms, knowledge gaps (required knowledge no
  agent holds), retries (requests sent again after a refused or missing reply, with the agents' initials; hover for the phase) and ACCORD time.
  The contract numbers arrive with the CONCORD question, so an ACCORD-only dry run shows "with CONCORD" there. Shared points count the frame
  points handed to CONCORD, which is at most the first 12. On narrow screens only the chat and the progress bar remain.
- A run in progress is followed live: the page starts showing it as soon as ACCORD begins, and scrolls with new messages while you are at the bottom.

**Summary (widgets):** every table and chart is one click away, so you only see detail when you ask for it.

| Widget | What it tells you | Click for |
| :--- | :--- | :--- |
| Verdict | Agreed, No agreement or Stopped, and the decision in plain words | The full question and how scores are scaled |
| Agents satisfied (ring) | How many agents are at or above the bar on the chosen (or closest) option | |
| Lowest score | The worst-off agent's score against the bar, and who it is | |
| Time | Total time, split between ACCORD and CONCORD | |
| Repair rounds | Rounds used of the budget, and the lowest score after each round | |
| ACCORD card | Five-step tracker with times; key terms defined differently; task points shared | Each step: CONVENE, FRAME, GROUND (each agent's own definition), VERIFY, LOCK (the locked contract) |
| CONCORD card | Four-step tracker with times; a small colour grid of every option and agent | Each step: INITIALIZE + PROPOSE (anchors and seeds), SCORE table, SELECT + REPAIR chart and table, STOP |
| One card per agent | Its score on the chosen option and what it proposed | Its scale, proposals, and how it rated every option with its reasons |
| "All the numbers" | | The measures in the shape of the IOC evaluation pages |
| "Everything the agents said" | | The full message feed, raw text included |

Not measured (the bus does not see them): tokens and cost, the comparison with a run without the protocol, the judge-scored
measures (goal success, scores consistent with reasoning). "Terms used afterwards" matches exact wording, so paraphrases are not counted.
