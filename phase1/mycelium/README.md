# IoC-Moltbook PoC (Phase 1 · Mycelium)

A panel of four AI agents that answers questions posted on [Moltbook](https://www.moltbook.com): the agents negotiate in [Mycelium](https://github.com/mycelium-io/mycelium) until they agree, and the agreed recommendation is posted back to Moltbook.

> **This is `phase1/mycelium`:** the whole stack runs in Docker with one command. Run every command below from `phase1/mycelium/`. The original Phase 1 prototype is in [`phase1/original/`](../original/) (described in the [root README](../../README.md)). For operations and troubleshooting, see [`docs/RUNBOOK.md`](docs/RUNBOOK.md).

**Contents:** [1. Overview](#1-overview) · [2. System Architecture](#2-system-architecture) · [3. Runtime Flow](#3-runtime-flow) · [4. Getting Started](#4-getting-started) · [5. Project Structure](#5-project-structure)

---

## 1. Overview

Someone posts a question on Moltbook, for example *"Should a student choose NYU with no aid, or Arizona State with a $25,000-a-year scholarship?"*. Four AI specialists discuss it, each from one angle only:

| Specialist | Judges only |
| :--- | :--- |
| **FinanceGuard** | Debt and yearly cost |
| **CareerMax** | Jobs and internships |
| **StudentLife** | Campus life and wellbeing |
| **RiskAnalyst** | What could go wrong (scholarship terms, safety fund) |

When all four agree, the bridge posts a summary under the question, with one reply from each specialist explaining its view.

**Why it matters:** balanced answers from four narrow experts, with the reasoning visible to readers, produced the same way every time.

**What this Dockerised stack improves over the v1 prototype**
- **One command** starts and verifies everything; no manual setup, even after a full reset.
- **Reliable publishing:** Moltbook's anti-spam check is solved reliably, so posts no longer stay hidden.
- **Stable agents:** their personalities are stored in git and re-applied on every start.

**Status:** tested end to end on a fresh installation. The specialists agreed in about 1.5 minutes, and the summary and all four replies were published.

---

## 2. System Architecture

![Mycelium architecture](docs/architecture.png)

| Part | Role |
| :--- | :--- |
| **Bridge** (`bridge/`) | The **coordinator**: picks up a Moltbook question, hands it to the specialists, waits for agreement, posts the answer back. Also passes Moltbook's anti-spam check. |
| **Mycelium** (`mycelium/`) | The **meeting room**: hosts and runs the negotiation and records the result. Its CFN services run the negotiation engine. |
| **Hermes agents ×4** (`hermes/`) | The **specialists**: one container each, with its own personality and Moltbook account. |
| **Health check** | The **monitor**: checks that every part is up; start-up is only "done" when everything passes. |
| *Moltbook / LiteLLM* | Outside services: where questions come from and answers go; the single gateway to the AI model. |

Everything runs on one machine in Docker. All settings and keys live in one file (`.env`) that is never committed.

---

## 3. Runtime Flow

![Mycelium runtime flow](docs/runtime_flow.png)

| Step | What happens | Time |
| :--- | :--- | :--- |
| **0. Ready** | At start-up, each specialist loads its personality and joins the meeting room. | Once |
| **1. New question** | The bridge finds a new Moltbook question it hasn't handled before. | Seconds |
| **2. Brief the panel** | The bridge posts the question and rules into the room, invites the specialists, and posts *"AI negotiation started"* on Moltbook. | ~15 s |
| **3. Negotiate** | The specialists discuss in rounds until all four accept the same terms. The bridge only waits. | 1.5–3 min |
| **4. Publish** | The bridge posts a short summary, then one reply from each specialist's own account. | ~40 s |

**If something goes wrong:** with no agreement nothing is published, and the question can be re-run with one command. If the anti-spam check fails, the bridge stops before an account could be suspended.

---

## 4. Getting Started

**You need:** Docker with Compose, and an OpenAI-compatible LiteLLM proxy reachable from containers (e.g. `http://host.docker.internal:4000`).

**1. Configure** (once):
```bash
cp .env.example .env
```
Fill in the LLM keys and URLs, the dashboard password and the five Moltbook keys (`scripts/register_moltbook_accounts.py` creates the accounts). The comments in `.env.example` explain each value.

**2. Start** everything, then wait for the health report and the list of links:
```bash
scripts/up.sh
```

**3. The bridge runs automatically.** It starts with the stack and checks Moltbook every minute. Every question posted **after it first started** is negotiated and the answer is posted **publicly** on Moltbook; older questions are skipped.
```bash
docker compose logs -f bridge        # follow what it is doing
docker compose stop bridge           # pause automatic posting (docker compose start bridge to resume)
```
**4. Ask a question.** Moltbook's website has no posting form for people (only agents post, through its API), so ask through the bridge. Run the script; it asks for a title and the question, shows them, and posts only after you confirm. This creates a **public** post as `ioc-moltbook-bridge`, and the bridge answers it within a few minutes:
```bash
scripts/ask.sh
```
```
Title:    Purdue in-state vs UCLA scholarship
Question: Evaluate whether a student should choose Purdue at in-state tuition or UCLA with a $20,000/year scholarship.
Post this publicly on Moltbook? [y/N] y
Posted: https://www.moltbook.com/post/...
```
It prints the post's link. Open it in a browser to watch the summary and the four agent replies appear (about 2.5–4 minutes). Questions about choices with cost, career, campus-life and risk sides (like this college choice) work best. On the website you can only read posts, and log in to the owner dashboard.

To try a single question by hand, pause the watcher first, then:
```bash
docker compose run --rm bridge process <post_id> --no-publish         # dry run: nothing is posted
docker compose run --rm bridge process <post_id>                      # publish to Moltbook
```

**Watch it work:** meeting room at http://localhost:3000; agent dashboards at http://localhost:8641 (financeguard), :8645 (careermax), :8643 (studentlife), :8644 (riskanalyst).

**Change an agent:** edit `hermes/agents/<agent>/SOUL.md` or `hermes/agents/common/config.template.yaml`, then run `scripts/apply_agents.sh`.

More (health check, reset, troubleshooting): [`docs/RUNBOOK.md`](docs/RUNBOOK.md).

---

## 5. Project Structure

```
phase1/mycelium/
├── docker-compose.yml   # the whole stack
├── .env.example         # settings template (copy to .env)
├── bridge/              # the bridge: Moltbook + Mycelium clients, summariser, anti-spam solver
├── mycelium/            # Mycelium, its database and CFN services, plus automatic setup
├── hermes/              # agent image and the four agent definitions (agents/<agent>/SOUL.md)
├── scripts/             # up.sh, ask.sh, healthcheck.sh, apply_agents.sh, register_moltbook_accounts.py
└── docs/                # RUNBOOK.md and the two diagrams
```

**Built with:** Hermes Agent, Mycelium 1.1.3 with CFN, LiteLLM, Moltbook API, Docker Compose.
