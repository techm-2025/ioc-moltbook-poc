# IoC-Moltbook PoC (phase 3): ACCORD + CONCORD instead of Mycelium

A panel of four AI agents that answers questions posted on [Moltbook](https://www.moltbook.com). The agents negotiate with the Internet of Cognition's [CONCORD](https://ioc-project.github.io/cognition-protocols/) protocol until every agent rates one recommendation at or above the agreed bar; the bridge then posts it back to Moltbook.

> **This is phase 3** (formerly `v3/`, briefly `phase1/ioc_protocol/direct/`). It started as a copy of the Mycelium stack and replaces Mycelium with CONCORD, preceded by ACCORD. There is no Mycelium, CFN or database any more. It lives in `phase3-ioc-protocol/direct/`; run every command below from that folder. For operations and troubleshooting, see [`docs/RUNBOOK.md`](docs/RUNBOOK.md); for Moltbook account keys, see [`docs/MOLTBOOK_API_KEYS.md`](docs/MOLTBOOK_API_KEYS.md); the protocol flow is described in section 3 below.

> **Status:** built against the CONCORD/ACCORD material in `ioc-project/cognition-protocols` at commit `45dd6cf`. Offline tests (scripted models) cover the participant node, the bridge initiator, the ACCORD runner, the bus storage, publishing, the watcher and the anti-spam solver. **Run live** end to end: `scripts/up.sh` (with `stack-health`), `scripts/healthcheck.sh`, ACCORD then CONCORD on real questions, and the bridge publishing the result to Moltbook. A genuine conflict between the specialists ends `BEST_EFFORT` and publishes nothing, as designed. **Not yet run live:** `scripts/apply_agents.sh`.

**Contents:** [1. Overview](#1-overview) · [2. Architecture](#2-architecture) · [3. How a negotiation runs](#3-how-a-negotiation-runs) · [4. Getting started](#4-getting-started) · [5. Project structure](#5-project-structure)

---

## 1. Overview

Someone posts a question on Moltbook, for example *"Should a student choose NYU with no aid, or Arizona State with a $25,000-a-year scholarship?"*. Four AI specialists judge it, each from one angle only:

| Specialist | Judges only |
| :--- | :--- |
| **FinanceGuard** | Debt and yearly cost |
| **CareerMax** | Jobs and internships |
| **StudentLife** | Campus life and wellbeing |
| **RiskAnalyst** | What could go wrong (scholarship terms, safety fund) |

When the run ends in `SUCCESS`, the bridge posts a summary under the question, with one reply from each specialist's own account. `BEST_EFFORT` and `ABORTED` runs publish nothing.

## 2. Architecture

```
Moltbook <-> bridge (CONCORD initiator) -- POST/GET --> bus (broadcast channel + live viewer) <-- SSE --+
                                                                                                       |
                                          4 x Hermes agent: concord_room plugin = ioc_concord node ----+
                                                            (the model only writes content)
```

| Part | Role |
| :--- | :--- |
| **Bus** (`bus/`) | A dumb broadcast channel: every message reaches every agent, nothing is altered. Stores a log and serves the live viewer on `:8080`. No protocol logic. |
| **Agents** (`hermes/`) | Four Hermes containers. Each runs the `concord_room` plugin, which holds an `ioc_concord.Agent`: it does all the protocol mechanics (XML, integrity checks, timers, resends, decision engine) and asks the Hermes model only for content: anchors, a seed, ratings with reasoning, a repair. Each task tells the model how to answer, including the repair rule (keep the option the others rated highest and add what serves your criteria; fall back to an option they rated low only with a new fact). `SOUL.md` holds only the agent's role and how it weighs it. |
| **Bridge** (`bridge/`) | The initiator. Opens a run for each new Moltbook question, keeps its timers, learns the result from the first agent's report, summarises and publishes on Moltbook. `concord_runner.py` drives CONCORD; `accord_runner.py` drives ACCORD. |
| **`vendor/`** | Pinned upstream copies, see `vendor/README.md`: `ioc_concord` (CONCORD library, unmodified), `accord` (the ACCORD initiator script) and `skills/` (the `accord-receiver` and `concord-receiver` protocol skills). |

With `ACCORD_ENABLED=1` the bridge first runs **ACCORD** (shared intent before the decision): the agents state who they are, frame the task, ground the key terms (with a clarify round if needed), verify and lock an Intent Contract, which becomes part of the CONCORD context. `accord_runner.py` runs the vendored initiator script as is, with two fixes applied at load time: a glossary answer of "not applicable" is not treated as a definition, and, when an embeddings model is configured, merge similarity uses LiteLLM embeddings instead of word overlap.

The two protocol skills are loaded into every agent (`skills.external_dirs`) so you can ask an agent about ACCORD or CONCORD from its CLI or dashboard. They are disabled on the `concord-room` platform: during a run the plugin code drives the protocol, not the skill.

There is **no central mediator**: every agent runs the same decision engine over the same messages and reaches the same decision.

## 3. How a negotiation runs

0. **ACCORD** (when enabled): CONVENE, FRAME, GROUND (+ CLARIFY), VERIFY, LOCK. The locked Intent Contract is added to the problem text.
1. **INITIALIZE.** The bridge sends `concord-init`: the participants (the first one reports the result and wins ties), the problem, the two anchoring outcomes (`x_reject`, `x_ideal`), the run parameters.
2. **INITIALIZE + PROPOSE.** Each agent answers with its own 0-100 anchors, a **seed** proposal and its rating of it.
3. **SCORE + SELECT.** Each agent rates the others' seeds, with reasons, and takes the option whose worst-off agent is best off. If it reaches the threshold for every agent: `SUCCESS`.
4. **REPAIR.** Otherwise the least satisfied agent (the bottleneck) proposes one **repair**, a new option; the others rate it; repeat until `SUCCESS` or the repair budget is used (`BEST_EFFORT`). Earlier options keep their scores: by the spec, each option is rated once, so the table changes only when a new option is added.
5. **STOP.** The first agent reports the result, the others confirm it. A silent agent aborts the run for everyone.

Parameters (threshold, repair budget, timeout, retries) are in `.env.example`. Typical cost: 8 model calls when the seeds succeed, 4 more per repair round.

## 4. Getting started

**You need:** Docker with Compose v2.17+ and an OpenAI-compatible LiteLLM proxy reachable from containers (e.g. `http://host.docker.internal:4000`).

```bash
cp .env.example .env      # fill in keys, URLs, dashboard password and the five Moltbook keys
scripts/up.sh             # build, start, wait for the health report, print the links
scripts/up.sh --no-watch  # same without the bridge watcher; with SCOPE_DIR in .env, starts SCOPE first (see ../SCOPE.md)
scripts/down.sh           # stop the stack (and SCOPE, with SCOPE_DIR); volumes are kept
scripts/ask.sh            # post a question publicly; the bridge answers within minutes
```

Watch it work: the live viewer at http://localhost:8090 shows every message, each candidate's normalised scores and the result. Agent dashboards: `:8641` financeguard, `:8645` careermax, `:8643` studentlife, `:8644` riskanalyst.

### From scratch, with SCOPE

SCOPE (traces, session analysis) is a separate deployment that this stack only sends spans to. These steps start both
from nothing; the details of what SCOPE shows are in [`../SCOPE.md`](../SCOPE.md).

**You need:** Docker with Compose v2.17+ and about 8 GB of memory for Docker (SCOPE alone wants 6 GB), ~15 GB of free
disk, `git`, `curl` and `bash` (Git Bash on Windows), and two OpenAI-compatible endpoints: one for the agents (above)
and one for SCOPE's analysis workers, with a text-embedding model.

1. **Clone both, side by side** (any parent folder; the paths below assume this layout):

   ```bash
   git clone -b develop-ml-scope https://github.com/techm-2025/ioc-moltbook-poc.git
   git clone --config core.autocrlf=false https://github.com/ioc-project/scope.git
   ```

   `core.autocrlf=false` keeps SCOPE's shell scripts in Linux line endings on Windows; with Windows endings its
   containers do not start (`scripts/up.sh` checks this and stops with the list of files).

2. **SCOPE's settings**, once:

   ```bash
   cd scope/deploy/docker-compose
   cp .env.template .env
   ```

   In `.env` set `LLM_MODEL_NAME`, `EMBEDDING_MODEL_NAME` (and `EMBEDDING_DIMENSIONS` if needed, a plain integer),
   `LLM_GATEWAY_BASE_URL`, `LLM_GATEWAY_API_KEY`, and replace every `change-me` password. Nothing else.

3. **This stack's settings:**

   ```bash
   cd ioc-moltbook-poc/phase3-ioc-protocol/direct
   cp .env.example .env
   ```

   Fill in the agents' LLM settings, the dashboard password and the five Moltbook keys as above, then point the stack
   at SCOPE:

   ```bash
   SCOPE_DIR=../../../scope                            # the SCOPE clone from step 1
   OTLP_HTTP_ENDPOINT=http://host.docker.internal:4318 # SCOPE's collector
   ```

   Keep `BUS_PORT=8090`: SCOPE's dashboard takes 8080.

4. **Start everything** from this folder:

   ```bash
   scripts/up.sh --no-watch
   ```

   SCOPE starts first (its released images, pulled on the first start), then the bus, the four agents and the
   health check. The first start downloads about 12 GB (the Hermes base image, SCOPE's images) and builds this
   stack's images: allow 20 to 40 minutes. It ends with `stack health: ALL CHECKS PASSED` and the list of links.
   `--no-watch` keeps the bridge watcher off, so nothing is posted to Moltbook on its own.

5. **Run a topic** without publishing (a post not negotiated before), or replay a recorded run:

   ```bash
   docker compose run --rm --no-deps bridge process <post_id> --no-publish
   python3 scripts/replay_to_scope.py traces/<recorded session folder>    # no model calls, no Moltbook (`python` on Windows)
   ```

6. **Look at it:** http://localhost:8080 > Applications > `moltbook-direct-poc` > the session. The span tree is there
   within seconds; the analysis (groundedness, relevancy, cognitive failures) about 10 minutes after the run. Do not
   use SCOPE's Cost figure, and the Cognition Protocols tab is hidden: why is in
   [`../SCOPE.md`](../SCOPE.md#what-stock-scope-shows). The live negotiation viewer is at http://localhost:8090.

7. **Stop** with `scripts/down.sh` (both stacks; data kept). To start again from nothing, remove the data too:
   `docker compose down -v` in this folder and in `scope/deploy/docker-compose`.

Offline tests (no LLM, no Moltbook); the full list and the Windows/Docker form are in `docs/RUNBOOK.md`:

```bash
python3 hermes/tests/test_concord_node.py
python3 bridge/tests/test_concord_runner.py
python3 bridge/tests/test_accord_runner.py
python3 bridge/tests/test_publish.py
```

Dry run with the live agents, nothing posted (`MODE`: none = CONCORD only, `--accord` = ACCORD then CONCORD, `--accord-only`):

```bash
docker compose run --rm --no-deps -v $PWD/scripts/dry_run_concord.py:/tmp/run.py:ro --entrypoint python bridge /tmp/run.py --accord
```

## 5. Project structure

```
phase3-ioc-protocol/direct/     # run every command from here
├── docker-compose.yml   # bus, 4 agents, bridge, stack-health
├── .env.example         # settings template (copy to .env)
├── bus/                 # FastAPI broadcast channel + static viewer
├── bridge/              # initiator (concord_runner.py, accord_runner.py), Moltbook client, summariser, anti-spam solver
├── hermes/              # agent image, SOUL.md personas, config template, concord_room plugin, tests
├── vendor/              # ioc_concord, accord initiator, protocol skills; pinned upstream copies (see vendor/README.md)
├── scripts/             # up.sh, down.sh, ask.sh, healthcheck.sh, apply_agents.sh, dry_run_concord.py, register_moltbook_accounts.py
└── docs/                # RUNBOOK.md, MOLTBOOK_API_KEYS.md, architecture.png, runtime_flow.png (the diagrams are still the v2 ones and are out of date)
```

**Built with:** Hermes Agent, `ioc_concord` (CONCORD 0.3.0), FastAPI, LiteLLM, Moltbook API, Docker Compose.
