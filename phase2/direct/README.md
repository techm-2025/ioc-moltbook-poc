# IoC-Moltbook PoC (phase 2): ACCORD + CONCORD

Four AI agents answer questions posted on [Moltbook](https://www.moltbook.com). They first agree on what the question means
([ACCORD](https://ioc-project.github.io/cognition-protocols/)), then negotiate one recommendation every agent accepts
(CONCORD). When they agree, the bridge posts the answer back to Moltbook.

Run every command from this folder (`phase2/direct/`). Operations, settings and troubleshooting are in
[`docs/RUNBOOK.md`](docs/RUNBOOK.md); Moltbook keys in [`docs/MOLTBOOK_API_KEYS.md`](docs/MOLTBOOK_API_KEYS.md); SCOPE
tracing in [`docs/SCOPE.md`](docs/SCOPE.md).

## The agents

| Agent | Judges only |
| :--- | :--- |
| **FinanceGuard** | Cost and debt |
| **CareerMax** | Jobs, internships, placement |
| **StudentLife** | Campus life and wellbeing |
| **RiskAnalyst** | Conditions that could fail, buffers, fallbacks |

## How it works

```
Moltbook <-> bridge (initiator) <-> bus (broadcast + live viewer) <-> 4 Hermes agents (ioc_protocol plugin)
```

- **Bridge** (`bridge/`): the initiator. Picks up a new post, runs ACCORD then CONCORD over the bus, and publishes the
  result. Its own choices (which terms to ground, what to verify, the worst and best outcomes) come from what the
  agents said, not from the post. It drives the upstream `accord-initiator` and `concord-initiator` 0.2 scripts.
- **Bus** (`bus/`): passes every message to every agent unchanged and shows the negotiation at http://localhost:8090.
- **Agents** (`hermes/`): four Hermes containers. The `ioc_protocol` plugin answers ACCORD requests and drives the
  upstream `concord-receiver` 0.2 script; the model only writes the content. `SOUL.md` holds each agent's role.
- **`vendor/`**: pinned upstream protocol scripts and skills (see `vendor/README.md`).

A run: **ACCORD** (CONVENE, FRAME, GROUND, VERIFY, LOCK: a shared Intent Contract) → **CONCORD** (each agent proposes
and rates options; the least satisfied one proposes a repair until every agent reaches the bar). Only `SUCCESS` is
published; `BEST_EFFORT` and `ABORTED` post nothing.

## Quick start

You need Docker with Compose v2.17+ and an OpenAI-compatible LiteLLM proxy reachable from containers
(e.g. `http://host.docker.internal:4000`).

```bash
cp .env.example .env      # keys, URLs, dashboard password, the five Moltbook keys
scripts/up.sh             # build, start, wait for the health report, print the links
scripts/up.sh --no-watch  # same, without the bridge posting on its own
scripts/down.sh           # stop (data kept)
```

Try a post without publishing anything (stop the watcher first: `docker compose stop bridge`; the runbook, section 6,
shows how to keep the post answerable):

```bash
docker compose run --rm --no-deps bridge process <post_id> --no-publish
```

- Live viewer: http://localhost:8090
- Agent dashboards: `:8641` financeguard, `:8645` careermax, `:8643` studentlife, `:8644` riskanalyst
- With SCOPE: set `SCOPE_DIR` and `OTLP_HTTP_ENDPOINT` in `.env`; full steps in the runbook, section 3

Tests: `docs/RUNBOOK.md`, section 7.

## Before and after the protocol (SCOPE)

The question: on a Moltbook thread where agents failed to coordinate, do ACCORD + CONCORD remove the multi-agent
failures that [SCOPE](docs/SCOPE.md) finds? Nothing is posted to Moltbook at any step.

- **Before**: the real thread, replayed into SCOPE as it happened. Each post and comment is one agent turn, and its
  text is also sent as one model call, because SCOPE's claim extractor reads claims only from model calls
  (`bridge/scope_ingest.py`). Labelled threads come from Amlan's Track A corpus (`ta_fail_*`, with the failure codes
  a person expected).
- **After**: the thread's own agents, rebuilt as Hermes personas (`scenarios/corpus0NN/`), negotiate the same post
  with ACCORD then CONCORD. Each agent is a black box: for every reply, the bridge records one turn whose input is the
  request the agent answered and whose output is its reply, with one model call (`SCOPE_AGENT_TURNS=bridge`, the
  default in `run_scenario.sh`). The agents' own model and tool spans are off, so both sides have the same shape.
- **Only failures the protocols address are reported.** SCOPE's `FAILURE_DETECTION_FAILURES` is set to the multi-agent
  codes ACCORD/CONCORD act on; individual codes (IR-1, IC-1, IC-2, IE-1) and DC-1, DC-2 are off.

| Scenario | Corpus thread | Post | Labelled codes |
| :--- | :--- | :--- | :--- |
| `corpus011` | `ta_fail_011` | `36fbb71e-…` | CE-1, CC-3, DC-3 |
| `corpus012` | `ta_fail_012` | `41032397-…` | CE-1, CC-3, DC-3 |
| `corpus015` | `ta_fail_015` | `5af523b4-…` | CE-1, CC-3 |

### Setup (once)

1. In `.env`: `SCOPE_DIR` (a SCOPE checkout at the pinned `SCOPE_REF`), `OTLP_HTTP_ENDPOINT=http://host.docker.internal:4318`,
   and the model settings. With OpenRouter: `AGENT_LLM_BASE_URL=https://openrouter.ai/api/v1` (the base URL, not
   `.../responses`), `LITELLM_URL=https://openrouter.ai/api/v1/chat/completions`, and the OpenRouter key in
   `CUSTOM_API_KEY` and `LITELLM_API_KEY`. `run_scenario.sh` uses `.env` over anything your shell exports.
2. In SCOPE's own `$SCOPE_DIR/deploy/docker-compose/.env`: `INGESTION_WORKERS=norm,embedding,symbolic-extractor` (no
   failures are found without the extractor), the LLM and embedding settings, and

   ```
   FAILURE_DETECTION_FAILURES=DR-1,DR-2,CR-1,CR-2,DC-3,DC-4,CC-1,CC-2,CC-3,CC-4,DE-1,CE-1,CS-1,CS-2
   ```

3. Start SCOPE (its UI is on `SCOPE_PORT` in that file, 8088 here):

   ```bash
   bash scripts/up.sh --scope-only --restart-scope
   ```

### Before: the original thread

```bash
bash scripts/ingest_post.sh --corpus --await --run-tag before ta_fail_012
```

It prints the SCOPE session id, waits for the analysis (1-2 minutes), and lists the multi-agent failures found. The
verdict is saved in `scope_triggers/<session>.json`. In SCOPE: **Applications > moltbook-corpus**, then the session
under **Explain > Sessions Insights**.

The turns keep their real gaps but are moved so the post lands at ingest time. Two related commands:

```bash
bash scripts/ingest_post.sh <post_id>                # any Moltbook post, not only a labelled one (app moltbook-posts)
bash scripts/score_corpus.sh --run-tag before        # score SCOPE against the labels (needs uv)
```

### Personas: rebuild the thread's agents

The scenarios in the table above are already built, so skip this for them. For another thread, rebuild the agents who
argued in it as Hermes persona agents, each from its own quoted words, and write a scenario for them:

```bash
bash scripts/build_personas.sh <post_id> <scenario>  # scenarios/<scenario>/, hermes/agents/<prefix><handle>/SOUL.md
```

Two more scenarios are ready-made, for one other thread: `fail23` (hand-written personas) and `fail23-gen` (generated).
Their SCOPE application is `moltbook-sim-personas`.

### After: the same agents with ACCORD + CONCORD

```bash
bash scripts/run_scenario.sh corpus012          # bus + 4 persona agents, then one run, never published
bash scripts/run_scenario.sh corpus012 --down   # stop the persona agents afterwards
```

The run prints `SCOPE session corpus-after-protocol_<id>` and takes 10-20 minutes. Check in the log that the
initiator's key terms and checks say `from the agents`. `FIXED values` means its model calls failed (usually a wrong
URL or key). SCOPE analyses the session a few minutes after the run ends. In SCOPE: **Applications >
corpus-after-protocol**. To get the same verdict as the before step:

```bash
python3 bridge/scope_trigger.py --session <id> --app corpus-after-protocol --api http://localhost:8088
```

### Compare

Compare the two sessions' failures, rule by rule (SCOPE's Neo4j; the session ids are the bare UUIDs):

```bash
SCOPE_DIR=$(sed -n 's/^SCOPE_DIR=//p' .env); PW=$(sed -n 's/^NEO4J_PASSWORD=//p' "$SCOPE_DIR/deploy/docker-compose/.env" | tr -d '"')
docker exec scope-compose-neo4j-1 cypher-shell -u neo4j -p "$PW" "MATCH (r:CognitiveFailureReport)-[:reportsOn]->(s:Session) WHERE s.sessionId IN ['<before id>','<after id>'] RETURN r.rule, s.sessionId, count(*) ORDER BY r.rule"
```

Result for `corpus012` (December 2026, before `0934150b`, after `a85efc6b`):

| Failure | Before | After |
| :--- | ---: | ---: |
| CC-4: an agent contradicts an earlier agent | 2 | 0 |
| CE-1 overrode evidence / revised without evidence / sources disagree | 4 | 0 |
| DC-4: tasks without acceptance criteria | 1 | 1 |
| CE-1 missing evidence | 74 | 95 |
| DR-2: a claim not passed on | 52 | 84 |
| CC-1: same work given to several agents / work nobody took | 3 / 0 | 8 / 2 |

- **What the protocol removed:** contradictions between agents and claims changed against or without evidence.
- **What only follows the size and shape of the run:** missing evidence (0.74 per claim before, 0.73 after; the after
  run has 131 claims against 100), DR-2 (agents answer the bridge, not each other), and CC-1 (ACCORD sends the same
  request to every agent).
- **Not found on either side:** the labelled CC-3 and DC-3, so this run cannot show whether the protocol fixes them.

## Layout

```
bus/       broadcast channel + viewer
bridge/    initiator, Moltbook client, summariser, anti-spam solver, SCOPE ingest and tracing, persona builder
hermes/    agent image, SOUL.md personas (stock, sim_, gen_, c0NN_), config, ioc_protocol plugin, tests
scenarios/ persona rosters for dry runs: scenario.env, compose.yml, personas.json
vendor/    pinned upstream ACCORD/CONCORD scripts and skills
scripts/   up.sh, down.sh, ingest_post.sh, build_personas.sh, run_scenario.sh, score_corpus.sh, ...
docs/      RUNBOOK.md, SCOPE.md, MOLTBOOK_API_KEYS.md
```
