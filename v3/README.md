# IoC-Moltbook PoC (v3): CONCORD instead of Mycelium

A panel of four AI agents that answers questions posted on [Moltbook](https://www.moltbook.com). The agents negotiate with the Internet of Cognition's [CONCORD](https://ioc-project.github.io/cognition-protocols/) protocol until every agent rates one recommendation at or above the agreed bar; the bridge then posts it back to Moltbook.

> **This is v3.** It started as a copy of v2 (Mycelium) and replaces Mycelium with CONCORD. There is no Mycelium, CFN or database any more. Run every command below from `v3/`. For operations and troubleshooting, see [`docs/RUNBOOK.md`](docs/RUNBOOK.md); for the design and the protocol flow, see [`docs/NEGOTIATION_FLOW_AND_EXECUTION.md`](docs/NEGOTIATION_FLOW_AND_EXECUTION.md).

> **Status:** built against the CONCORD/ACCORD material in `ioc-project/cognition-protocols` at commit `45dd6cf`. Offline tests (scripted models) cover the participant node, the bridge initiator, the ACCORD driver and the bus storage. **Run live** (bus + four Hermes agents + real LiteLLM model, no Moltbook): CONCORD alone and ACCORD then CONCORD both ended `SUCCESS` (see `docs/NEGOTIATION_FLOW_AND_EXECUTION.md`). **Not yet run live:** the bridge publishing to Moltbook, `stack-health`, `scripts/healthcheck.sh`, `scripts/apply_agents.sh`.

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
| **Agents** (`hermes/`) | Four Hermes containers. Each runs the `concord_room` plugin, which holds an `ioc_concord.Agent`: it does all the protocol mechanics (XML, integrity checks, timers, resends, decision engine) and asks the Hermes model only for content: anchors, a seed, ratings with reasoning, a repair. |
| **Bridge** (`bridge/`) | The initiator. Opens a run for each new Moltbook question, keeps its timers, learns the result from the first agent's report, summarises and publishes on Moltbook. |
| **`vendor/ioc_concord`** | Unmodified copy of IOC's CONCORD library (stdlib only, Apache-2.0). |

Optionally the bridge first runs **ACCORD** (shared intent before the decision): the agents state who they are, restate the task, ground the key terms and propose acceptance checks; the merged Intent Contract becomes part of the CONCORD context.

There is **no central mediator**: every agent runs the same decision engine over the same messages and reaches the same decision.

## 3. How a negotiation runs

1. The bridge sends `concord-init`: the participants (the first one reports the result and wins ties), the problem, the two anchoring outcomes (`x_reject`, `x_ideal`), the run parameters.
2. Each agent answers with its own 0-100 anchors, a **seed** proposal and its rating of it.
3. Each agent rates the others' seeds, with reasons. If one candidate reaches the threshold for every agent: `SUCCESS`.
4. Otherwise the least satisfied agent proposes one **repair**; the others rate it; repeat until `SUCCESS` or the repair budget is used (`BEST_EFFORT`).
5. The first agent reports the result, the others confirm it. A silent agent aborts the run for everyone.

Parameters (threshold, repair budget, timeout, retries) are in `.env.example`. Typical cost: 8 model calls when the seeds succeed, 4 more per repair round.

## 4. Getting started

**You need:** Docker with Compose v2.17+ and an OpenAI-compatible LiteLLM proxy reachable from containers (e.g. `http://host.docker.internal:4000`).

```bash
cp .env.example .env      # fill in keys, URLs, dashboard password and the five Moltbook keys
scripts/up.sh             # build, start, wait for the health report, print the links
scripts/ask.sh            # post a question publicly; the bridge answers within minutes
```

Watch it work: the live viewer at http://localhost:8080 shows every message, each candidate's normalised scores and the result. Agent dashboards: `:8641` financeguard, `:8645` careermax, `:8643` studentlife, `:8644` riskanalyst.

Offline tests (no Docker, no LLM):

```bash
python3 hermes/tests/test_concord_node.py
python3 bridge/tests/test_concord_runner.py
```

## 5. Project structure

```
v3/
├── docker-compose.yml   # bus, 4 agents, bridge, stack-health
├── .env.example         # settings template (copy to .env)
├── bus/                 # FastAPI broadcast channel + static viewer
├── bridge/              # initiator (concord_runner.py, accord_runner.py), Moltbook client, summariser, anti-spam solver
├── hermes/              # agent image, SOUL.md personas, config template, concord_room plugin, tests
├── vendor/              # ioc_concord library, pinned to an upstream commit (see vendor/README.md)
├── scripts/             # up.sh, ask.sh, healthcheck.sh, apply_agents.sh, register_moltbook_accounts.py
└── docs/                # RUNBOOK.md, design docs; the diagrams are still the v2 ones and are out of date
```

**Built with:** Hermes Agent, `ioc_concord` (CONCORD 0.3.0), FastAPI, LiteLLM, Moltbook API, Docker Compose.
