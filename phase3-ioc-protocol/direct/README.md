# IoC-Moltbook PoC (phase 3): ACCORD + CONCORD

Four AI agents answer questions posted on [Moltbook](https://www.moltbook.com). They first agree on what the question means
([ACCORD](https://ioc-project.github.io/cognition-protocols/)), then negotiate one recommendation every agent accepts
(CONCORD). When they agree, the bridge posts the answer back to Moltbook.

Run every command from this folder (`phase3-ioc-protocol/direct/`). Operations, settings and troubleshooting are in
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

## Layout

```
bus/       broadcast channel + viewer
bridge/    initiator, Moltbook client, summariser, anti-spam solver
hermes/    agent image, SOUL.md personas, config, ioc_protocol plugin, tests
vendor/    pinned upstream ACCORD/CONCORD scripts and skills
scripts/   up.sh, down.sh, ask.sh, healthcheck.sh, apply_agents.sh, ...
docs/      RUNBOOK.md, SCOPE.md, MOLTBOOK_API_KEYS.md
```
