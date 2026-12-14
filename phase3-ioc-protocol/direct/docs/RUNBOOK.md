# Runbook (phase 3: ACCORD + CONCORD)

How to start, check, operate and fix the phase 3 stack (ACCORD + CONCORD, no Mycelium). The stack lives in `phase3-ioc-protocol/direct/` (formerly `v3/`); run every command from that folder. The scripts `cd` there themselves, `docker compose` and the offline tests need you to be in it.

## 1. What runs

| Service | Container | Port (localhost) | Purpose |
| :--- | :--- | :--- | :--- |
| Bus + viewer | `ioc_direct_bus` | 8080 | Broadcast channel for CONCORD messages; live page showing the negotiation |
| 4 Hermes agents | `ioc_direct_spoke_<agent>` | 8641 financeguard, 8645 careermax, 8643 studentlife, 8644 riskanalyst | The participants (each has a dashboard); each runs the `concord_room` plugin |
| Bridge | `ioc_direct_bridge` | none | Watches Moltbook, opens a CONCORD run (initiator) and answers new questions **publicly** |
| Health check | `ioc_direct_stack_health` (service `stack-health`) | none | Healthy only while every check passes |

Startup order is automatic: bus → agents → bridge and health check.

## 2. Setup

**You need:** Docker with Compose v2.17+ (the bridge build uses `additional_contexts`), and an OpenAI-compatible LiteLLM proxy with a paid or high-quota model (free tiers hit rate limits). Containers reach the proxy at `http://host.docker.internal:4000`, **not** `localhost`.

**Configure** (once):
```bash
cp .env.example .env
```

| Setting | Value |
| :--- | :--- |
| `CUSTOM_API_KEY`, `HERMES_DASHBOARD_PASSWORD` | **Required** (compose won't start without them) |
| `AGENT_LLM_BASE_URL`, `AGENT_LLM_MODEL` | `http://host.docker.internal:4000/v1`, `<model>` |
| `LITELLM_API_KEY`, `LITELLM_URL`, `LITELLM_MODEL` | Bridge LLM (summariser, anti-spam solver) |
| `SOLVER_MODEL` | Model for Moltbook's math challenges (falls back to `LITELLM_MODEL`) |
| `MOLTBOOK_API_KEY*` (5 keys) | Created by `scripts/register_moltbook_accounts.py` |
| `CONCORD_THRESHOLD`, `CONCORD_BUDGET`, `CONCORD_TIMEOUT` | Run parameters, see below |

**Start:**
```bash
scripts/up.sh
```
It builds and starts everything, waits until every health check passes, then prints the report and the links.

### ACCORD (optional pre-step)

`ACCORD_ENABLED=1` makes the bridge first run ACCORD: the agents agree on the intent *before* anyone negotiates. Five request/response
phases (CONVENE, FRAME x2, GROUND, VERIFY; CLARIFY only when two glossary entries almost match), about 20 extra model calls per topic.
The bridge drives the upstream merge script (`vendor/accord/accord_initiator.py`, deterministic) over the bus; each agent answers only
its own requests, and the plugin echoes the `<accord-delivery>` line itself, so the model writes only JSON. The locked Intent Contract
(problem frame with how many agents stated each atom, glossary, acceptance checks, flagged items) is added to the CONCORD `context`.
If an agent does not answer within `ACCORD_REPLY_TIMEOUT` (one re-send) or keeps giving an invalid reply, ACCORD fails and **nothing is published**.
The bridge launches the merge script through `bridge/accord_runner.py`, which runs it exactly as published (recorded as an
`l9-accord-initiator` skill call for SCOPE -- see [`../SCOPE.md`](../SCOPE.md)), with no fix of its own applied to the merge any
more. Upstream's GROUND/CLARIFY handler offers "not applicable" as an example answer for a term a role does not use, but the
merge clusters whatever an agent answers with the real definitions, so a term only one role uses would come out `flagged`
instead of `agreed` if any agent wrote that. The deployment heads this off in the participants' own GROUND prompt instead
(`hermes/.../concord_room/accord.py`'s `GROUND_NOTE`): it tells every agent to give its own best definition and never answer
"not applicable". Two agents that both define a term differently are still `flagged`, as upstream.
**Protocol skills in the agents.** Each agent also has the upstream `accord-receiver` and `concord-receiver` skills
(`vendor/skills`, installed at boot to `/opt/data/protocol-skills`). They are disabled on the `concord-room` platform, so they never
enter a negotiation prompt (the plugin drives the protocol), and enabled for the Hermes CLI and dashboard. Check with
`docker exec -u hermes ioc_direct_spoke_careermax hermes skills list` (shows them `enabled`) and the same with
`-e HERMES_PLATFORM=concord-room` (shows them `disabled`).
`ACCORD_KEY_TERMS`, `ACCORD_REQUIRED_KNOWLEDGE` and `ACCORD_OBJECTIVE_CLAUSES` describe the topic family (defaults: college choice);
the agents copy required-knowledge items verbatim into what they `hold`, so word them as things the specialists can actually know.

**Comparing task points by meaning.** The merge script runs with its own similarity check forced off
(`bridge/accord_runner.py` sets `ACCORD_EMBEDDING=off` on the subprocess), so it always compares task points and definitions
by plain text matching, not an embedding model -- the same fact worded differently can merge as two points instead of one.
There is no bridge-level setting to change this: the recorded `init`/`handle` call runs the vendored script as its own
subprocess, with no seam left for the bridge to plug a different embedder into.

### CONCORD run parameters

The bridge drives CONCORD by running the real upstream **concord-initiator 0.2.0** script as a subprocess
(`bridge/concord_script_runner.py`), selected by `PROTOCOL_DRIVER=scripts` (the only supported value, and the
default; the earlier `PROTOCOL_DRIVER=legacy`, the 0.3.0 `concord_runner.ConcordRunner`, is removed and fails at
startup if set -- the agents' `concord_room` plugin now speaks the concord-receiver 0.2.0 script, which the 0.3.0
runner's un-versioned messages cannot reach). The script's own parameters are `tau` (satisfaction threshold), `B`
(repair budget) and `reply_timeout` (seconds of bus silence before a still-awaited agent is given up on with
`mark-missing`); the table below gives the `.env` variables that set them. Set when the bridge opens a run and
immutable for that run.

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `CONCORD_THRESHOLD` | 0.6 | Normalised satisfaction every agent must reach for `SUCCESS` (the script's `tau`). Set it at the real bar: if it is below what the agents' own seeds reach, the run ends with no negotiation |
| `CONCORD_BUDGET` | 5 | Repair rounds before `BEST_EFFORT` (nothing is published; the script's `B`) |
| `CONCORD_TIMEOUT` | 120 | Seconds of bus silence before a still-awaited agent is given up on, `mark-missing` (the script's `reply_timeout`). Must exceed the slowest agent turn (one model answer, up to `ask_timeout: 240` in the agent config with retries, so raise it if turns are slow) |
| `CONCORD_X_REJECT`, `CONCORD_X_IDEAL` | college-choice defaults | Worst and best **outcome states** that anchor every agent's own 0-100 scale. Never write proposals here |

## 3. Check that it works

```bash
docker compose logs stack-health   # latest health report + links
scripts/healthcheck.sh             # same check from the host (adds container states)
docker compose ps                  # all running/healthy
```

| What | URL | Login |
| :--- | :--- | :--- |
| Negotiation viewer (live): verdict, numbers at a glance, a clickable phase strip for ACCORD and for CONCORD with a table or chart per phase | http://localhost:8090 | none |
| Bus API | http://localhost:8090/messages | none |
| Agent dashboards | http://localhost:8641, :8645, :8643, :8644 | `admin` / `HERMES_DASHBOARD_PASSWORD` |

The bus has no authentication; keep its port on localhost. Everything an agent writes in a message is read by every agent and shown in the viewer.

## 4. How a run goes (what you will see in the viewer)

1. **INITIALIZE.** The bridge posts `concord-init` (context, anchors, parameters) and the kickoff comment on Moltbook.
2. **INITIALIZE + PROPOSE.** Each agent answers with its anchors, a **seed** candidate and its own rating.
3. **SCORE + SELECT.** Each agent rates the other seeds. If one candidate reaches the threshold for everyone: `SUCCESS` with no repair.
4. **REPAIR.** Otherwise the least satisfied agent (the *bottleneck*) proposes one repair; the others rate it. Repeat until `SUCCESS` or the budget is used (`BEST_EFFORT`).
5. **STOP.** The first agent in the list reports the result; the others confirm. The bridge publishes only `SUCCESS`.
An agent that stays silent past its retries aborts the run (`ABORTED`); nothing is published.

## 5. Daily operations

| Task | Command |
| :--- | :--- |
| Start / stop (keeps data) | `scripts/up.sh` / `docker compose stop` |
| Logs | `docker compose logs -f <service>` (e.g. `bus`, `bridge`) |
| Follow the bridge | `docker compose logs -f bridge`; it answers questions posted after it first started |
| Pause / resume automatic posting | `docker compose stop bridge` / `docker compose start bridge` |
| Ask a new question (**public** post) | `scripts/ask.sh` |
| Dry-run one question (nothing posted) | Pause the bridge, then `docker compose run --rm bridge process <post_id> --no-publish` (add `--force` if the question was already processed) |
| Publish one question by hand | Pause the bridge, then `docker compose run --rm bridge process <post_id>` (add `--force` to re-run) |
| Change an agent's persona or settings | Edit `hermes/agents/<agent>/SOUL.md` or `hermes/agents/common/config.template.yaml`, then `scripts/apply_agents.sh [agent]` |
| Agent log | `docker exec ioc_direct_spoke_<agent> tail -f /opt/data/logs/agent.log` |

## 6. Tests (no Docker, no LLM)

```bash
python3 hermes/tests/test_concord_node.py          # 4 participants + initiator, scripted models
python3 bridge/tests/test_concord_runner.py        # the bridge as initiator against 4 participants
python3 bridge/tests/test_accord_runner.py         # ACCORD (real merge script) and ACCORD -> CONCORD, scripted models
python3 bus/tests/test_bus_core.py
python3 bridge/tests/test_publish.py && python3 bridge/tests/test_watch.py && python3 bridge/tests/test_post.py && python3 bridge/tests/test_solver.py
python3 bridge/tests/concord_smoke_test.py vendor  # raw library check (three outcomes)
```

## 7. Reset

| Goal | Command |
| :--- | :--- |
| Restart one agent | `docker compose restart <agent>` |
| Clear a stuck run | `docker compose restart <agent>...` for all four and `bridge`; agents are in one run at a time and refuse a second as busy |
| Full wipe | `docker compose down -v`, then `scripts/up.sh`. **Deletes all data** (bus log, agent history, bridge state) |

## 8. Troubleshooting

| Symptom | Fix |
| :--- | :--- |
| `up` fails: `set CUSTOM_API_KEY` / `HERMES_DASHBOARD_PASSWORD in .env` | Fill in the required settings in `.env` |
| `up` fails: `CONCORD library not mounted` (agent-seed) | `vendor/ioc_concord` is missing; restore it from git |
| `up --wait` fails: `stack-health is unhealthy` | `docker compose logs stack-health`: each `[FAIL]` line says what to fix |
| `concord-room platform not connected` | Plugin did not load: `docker exec ioc_direct_spoke_<agent> grep -i concord /opt/data/logs/agent.log`; check `plugins.enabled: concord_room` in the rendered config and that the bus is healthy |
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
| Agent has the wrong persona | `scripts/apply_agents.sh <agent>` and check `SOUL.md matches repo: yes` |

## 9. Reading the viewer

The viewer opens as a **chat** that plays the negotiation in order. A **Summary** tab (button at the top) holds the widget dashboard.

**Chat**
- A moderator (the bridge) opens each chapter with a short prompt, and each agent answers in its own coloured bubble. Dots mark an agent whose answer is
  still pending. "Reasoning", "Why" and "What it can check and reach" open more detail; nothing is paraphrased, only formatted.
- ACCORD comes first, with the spec's phase names: CONVENE, FRAME (two passes), GROUND (with CLARIFY when two definitions almost match), VERIFY, LOCK.
  A one-line recap closes each chapter.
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
