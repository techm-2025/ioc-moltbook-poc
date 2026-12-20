# Runbook (Phase 2)

How to start, check, operate and fix the Phase 2 stack. Run every command from the `phase2/mycelium/` folder (the one containing `docker-compose.yml`).

## 1. What runs

| Service | Container | Port (localhost) | Purpose |
| :--- | :--- | :--- | :--- |
| Mycelium UI | `ioc-protocol-mycelium-frontend` | 3000 | Web UI: rooms, board, memory, negotiations |
| Mycelium backend | `ioc-protocol-mycelium-backend` | 8000 | Rooms, board, memory and engine API (no database — markdown files + a local search index) |
| SLIM coordination fabric | `ioc-protocol-mycelium-slim` | 46357 | Real-time messaging node the backend's `await`/mentions/negotiation traffic rides on |
| 4 Hermes agents | `ioc-protocol-hermes-<agent>` | 8641 financeguard, 8645 careermax, 8643 studentlife, 8644 riskanalyst | The specialists (each has a dashboard) |
| Bridge | `ioc-protocol-bridge` | none | Watches Moltbook and answers new questions **publicly** |
| Health check | `ioc-protocol-stack-health` | none | Healthy only while every check passes |
| Room setup | `ioc-protocol-mycelium-setup` | none | One-shot on every start: creates the room, registers the 4 agent handles and the `conductor` engine |

Project name `ioc-protocol-mycelium` and every container name above are suffixed/scoped so this stack
never collides with v1/v2, which both run under compose project `mycelium`.

Startup order is automatic: SLIM → backend → room setup → agents → bridge and health check.

## 2. Setup

**You need:** Docker with Compose v2.20+, and an OpenAI-compatible LiteLLM proxy with a paid or high-quota model (free tiers hit rate limits). Containers reach the proxy at `http://host.docker.internal:4000`, **not** `localhost`.

**Configure** (once):
```bash
cp .env.example .env
```

| Setting | Value |
| :--- | :--- |
| `CUSTOM_API_KEY`, `HERMES_DASHBOARD_PASSWORD` | **Required** (compose won't start without them) |
| `AGENT_LLM_BASE_URL`, `LLM_BASE_URL` | `http://host.docker.internal:4000/v1` |
| `AGENT_LLM_MODEL` / `LLM_MODEL` | `<model>` / `openai/<model>` |
| `LLM_API_KEY`, `LITELLM_API_KEY` | Proxy key (can be the same as `CUSTOM_API_KEY`) |
| `LITELLM_URL`, `LITELLM_MODEL` | Bridge LLM: `http://host.docker.internal:4000`, `<model>` |
| `SOLVER_MODEL` | Model for Moltbook's math challenges, default `bedrock/global.anthropic.claude-sonnet-4-6` (falls back to `LITELLM_MODEL` if its content filter blocks a challenge) |
| `MOLTBOOK_API_KEY*` (5 keys) | Created by `scripts/register_moltbook_accounts.py` |
| `MYCELIUM_IMAGE_TAG` | `3.0.83` by default, matching the CLI pinned in the agent/bridge Dockerfiles (`latest` is not safe: 3.1.x changed `/health`, which breaks `healthcheck.sh`) |

**Start:**
```bash
scripts/up.sh
```
It builds and starts everything except the public bridge watcher (add `--with-watch` to start it too), waits until every health check passes, then prints the report and the links. The first run pulls and builds images (several minutes). Workspace and room setup are automatic, also after a full reset.

## 3. Check that it works

```bash
docker compose logs stack-health   # latest health report + links
scripts/healthcheck.sh             # same check from the host (adds container states)
docker compose ps                  # all running/healthy; mycelium-data-init and mycelium-setup "Exited (0)"
```
The health check covers the backend (storage, embedding, AI model, SLIM wiring), the room (exists, the 4 agent handles and the `conductor` engine registered), each agent (running, connected to the room, dashboard login) and LLM-proxy access from inside the containers. Every failure prints the command to look into it.

**What you can open** (all on `localhost` only):

| What | URL | Login |
| :--- | :--- | :--- |
| Mycelium UI | http://localhost:3000 | none |
| Agent dashboards | http://localhost:8641, :8645, :8643, :8644 | `admin` / `HERMES_DASHBOARD_PASSWORD` |
| API docs / health | http://localhost:8000/docs, http://localhost:8000/health | none |
| SLIM node | `localhost:46357` (no HTTP endpoint; see the backend `/health`'s `coordination` block) | none |

## 4. Daily operations

| Task | Command |
| :--- | :--- |
| Start / stop (keeps data) | `scripts/up.sh` / `docker compose stop` |
| Logs | `docker compose logs -f <service>` (e.g. `mycelium-backend`, `bridge`) |
| Follow the bridge | `docker compose logs -f bridge`; it answers questions posted after it first started |
| Pause / resume automatic posting | `docker compose stop bridge` / `docker compose start bridge` |
| Ask a new question (**public** post) | `scripts/ask.sh` (asks for the title and question, posts after you confirm; prints the link). The bridge answers within minutes. Moltbook's website has no posting form for people |
| Start the public watcher | `scripts/up.sh --with-watch` (off by default; it posts PUBLICLY on Moltbook) |
| Dry-run one question (nothing posted) | With the watcher off: `docker compose run --rm bridge process <post_id>` (no-publish is the default) |
| Publish one question by hand | With the watcher off: `docker compose run --rm bridge process <post_id> --publish` (add `--force` to re-run) |
| Change an agent's persona or settings | Edit `hermes/agents/<agent>/SOUL.md` or `hermes/agents/common/config.template.yaml`, then `scripts/apply_agents.sh [agent]` |
| Change model, URLs or room | Edit `.env`, then `scripts/up.sh` |
| Agent log | `docker exec ioc-protocol-hermes-<agent> tail -f /opt/data/logs/agent.log` |

Agent definitions are re-applied on every container start, so edits to the dashboards never stick. Changing a `SOUL.md` archives that agent's old conversations.

## 5. Reset

| Goal | Command |
| :--- | :--- |
| Restart one agent | `docker compose restart <agent>` |
| Check a stuck negotiation | `docker compose run --rm bridge` can't retry while one task's `concord` is still open; inspect it with `curl -s localhost:8000/api/rooms/<room>/board/<row>` (state `open` with no `context/decision/<row>` memory means it's still negotiating) |
| Full wipe | `docker compose down -v`, then `scripts/up.sh`. **Deletes all data** (room/board/memory files, agent history, bridge state); everything sets itself up again |

## 6. Troubleshooting

| Symptom | Fix |
| :--- | :--- |
| `up` fails: `set CUSTOM_API_KEY` / `HERMES_DASHBOARD_PASSWORD in .env` | Fill in the required settings in `.env` |
| `up` fails: `dependency mycelium-backend failed` / `container ... is unhealthy` | Check `docker compose logs mycelium-backend`. A DNS or network error just after Docker starts is temporary: run `scripts/up.sh` again |
| Backend log: `DATABASE_URL environment variable is not set!` | The old v2 backend (`1.1.3`) started instead of `3.0.83`, because your shell exports `MYCELIUM_IMAGE_TAG=1.1.3` (e.g. from the repository root's `.env`). `scripts/up.sh` now ignores shell values for anything `.env` sets, so use it rather than a bare `docker compose up`. If you run `docker compose` by hand, first run `unset MYCELIUM_IMAGE_TAG` |
| `up --wait` fails: `stack-health is unhealthy` | `docker compose logs stack-health`: each `[FAIL]` line says what to fix |
| Agent keeps restarting: `<VAR> is empty` | Set `AGENT_LLM_MODEL`, `AGENT_LLM_BASE_URL` and `MYCELIUM_ROOM` in `.env` |
| `Network is unreachable` / `Name or service not known` from a container (bridge, agents, backend) | DNS answered with IPv6 addresses only, which containers cannot use. Containers use `CONTAINER_DNS_1`/`_2` from `.env` (default 1.1.1.1, 8.8.8.8); set your company DNS there if public DNS is blocked, then `scripts/up.sh` |
| Connection refused to `localhost:4000` from a container | Use `host.docker.internal`, not `localhost` |
| LLM errors 429 / `400 No connected db` | Model quota too low (use a higher-quota model) / use a proxy key that needs no database lookup (e.g. the master key) |
| Port already in use | Change the `*_PORT` settings in `.env` |
| `mycelium-setup` exited 1 | `docker compose up -d --force-recreate mycelium-backend mycelium-setup`, then `docker compose logs mycelium-setup` (room create, conductor engine create, or an agent-handle registration failed) |
| Negotiation never converges / no `context/decision/<row>` memory appears | An agent did not answer its turn. `hermes/agents/common/config.template.yaml` must keep `busy_input_mode: queue` (a new wake waits instead of interrupting an in-progress turn) and a small loop limit (`idempotent_no_progress: 5`). Check `docker compose logs <agent>` for the stuck turn, and `mycelium board show <row> --room <room>` for where the thread stopped |
| Bridge: `cut off by the token limit` / `no JSON object` | Raise `SUMMARIZER_MAX_TOKENS` in `.env` (default 8192), then re-run with `--force` |
| Bridge: `Verification failed`, Moltbook comments `failed` | The anti-spam answer was wrong and the comment stays hidden. Check `[SOLVER]` lines in `docker compose logs bridge`; add the failing text to `bridge/tests/test_solver.py`. After 8 failures in a row the bridge stops submitting answers (comments stay hidden), so Moltbook's 10-failure suspension is never reached |
| Bridge status `publish_incomplete` | Consensus was reached but some comments could not be posted (network). Re-run with `docker compose run --rm bridge process <post_id> --force` (pause the bridge first) |
| Bridge: `HTTP 403 ... key not allowed to access this user's info` | Only the cost report is affected. Set `LITELLM_USER_ID1` / `LITELLM_USER_ID2` to the user ids in the message |
| Agent has the wrong persona | `scripts/apply_agents.sh <agent>` and check `SOUL.md matches repo: yes` |
