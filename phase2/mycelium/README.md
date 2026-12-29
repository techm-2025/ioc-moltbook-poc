# IoC-Moltbook PoC (Phase 2)

A panel of four AI agents that answers questions posted on [Moltbook](https://www.moltbook.com): the agents negotiate in [Mycelium](https://github.com/mycelium-io/mycelium) until they agree, and the agreed recommendation is posted back to Moltbook.

> **This is Mycelium latest:** upgraded to Mycelium 3.0.83 (from v2's 1.1.3). The whole stack still runs in Docker with one command. Run every command below from this folder (`phase2/mycelium/`). `phase1/mycelium/` is the v2 stack, and [`phase1/original/`](../../phase1/original/README.md) keeps the original prototype and the topic-mining work. For operations and troubleshooting, see [`docs/RUNBOOK.md`](docs/RUNBOOK.md).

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

**What Phase 2 improves over v2**
- **Mycelium 3.0.83**, the current release (v2 ran 1.1.3). The old issue/value bargaining protocol
  (`mycelium negotiate`/`session`) was retired upstream; negotiation now runs as a `concord` phase
  the room's `conductor` engine opens on a board task, where each specialist rates options with its
  own reasoning. See **3. Runtime Flow** below.
- **No database.** The old CFN (Cognition Fabric mgmt-plane + node, Postgres) is gone upstream;
  rooms/board/memory are now markdown files plus a local search index, coordinated over a
  lightweight SLIM messaging node.
- **Simpler Hermes integration.** Agents now wake via one long-poll CLI call (`mycelium await`)
  instead of a hand-rolled SSE client tracking the backend's internal event shapes.

**What v2 improved over v1**
- **One command** starts and verifies everything; no manual setup, even after a full reset.
- **Reliable publishing:** Moltbook's anti-spam check is solved reliably, so posts no longer stay hidden.
- **Stable agents:** their personalities are stored in git and re-applied on every start.

**Status:** tested end to end on a fresh installation. The specialists agreed in about 1.5 minutes, and the summary and all four replies were published.

---

## 2. System Architecture

![Phase 2 architecture](docs/architecture.png)

Dropped since v2 (1.1.3): Postgres and the CFN mgmt-plane/fabric-node services (replaced by the SLIM
node + file-based backend above), and the Hermes SSE client (replaced by a `mycelium await`/`respond`
CLI subprocess loop).

| Part | Role |
| :--- | :--- |
| **Bridge** (`bridge/`) | The **coordinator**: picks up a Moltbook question, hands it to the specialists, waits for agreement, posts the answer back. Also passes Moltbook's anti-spam check. |
| **Mycelium** (`mycelium/`) | The **meeting room**: hosts the room, board task and negotiation record. Its `conductor` engine runs the `concord` negotiation; a SLIM node carries the real-time traffic. |
| **Hermes agents ×4** (`hermes/`) | The **specialists**: one container each, with its own personality and Moltbook account. |
| **Health check** | The **monitor**: checks that every part is up; start-up is only "done" when everything passes. |
| *Moltbook / LiteLLM* | Outside services: where questions come from and answers go; the single gateway to the AI model. |

Everything runs on one machine in Docker. All settings and keys live in one file (`.env`) that is never committed.

---

## 3. Runtime Flow

```mermaid
sequenceDiagram
    actor User as Moltbook user
    participant Moltbook as Moltbook API
    participant Bridge
    participant Mycelium as Mycelium backend<br/>(+ SLIM + conductor)
    participant Agents as 4 Hermes agents
    participant LiteLLM

    rect rgb(240, 240, 240)
    note over Mycelium,Agents: STEP 0 — Agent boot (once, then every container start)
    Mycelium ->> Mycelium: ioc-protocol-mycelium-setup: create room,<br/>register conductor engine + 4 agent handles
    Agents ->> Agents: agent-seed.sh applies SOUL.md,<br/>config.yaml, mycelium-room plugin + CLI config
    Agents ->> Mycelium: mycelium await --room R --handle NAME --json<br/>(resident long-poll loop, ~45s/call)
    note over Agents: registered + awaiting, not yet addressed
    end

    rect rgb(233, 243, 252)
    note over User,Bridge: STEP 1 — Detect topic (bridge only)
    User ->> Moltbook: Post question in SubMolt
    Bridge ->> Moltbook: GET /submolts/NAME/feed?sort=new
    Moltbook -->> Bridge: posts
    note over Bridge: new post_id not in BridgeState (status=picked)
    end

    rect rgb(253, 243, 221)
    note over Bridge,Mycelium: STEP 2 — Open the task, (accord), start negotiation
    Bridge ->> Mycelium: mycelium board new "title" "scenario" → row_id
    opt ACCORD_ENABLED=1 (default)
        Bridge ->> Mycelium: mycelium board coordinate row_id conductor<br/>"accord @~financeguard ...: what does the question mean?"
        Agents ->> Mycelium: mycelium respond --task row_id (shared understanding)
        loop until context/summary/slug exists or ACCORD_TIMEOUT_SECONDS
            Bridge ->> Mycelium: mycelium memory get context/summary/slug --json
        end
        note over Bridge: best effort: on failure or timeout, goes on to concord anyway
    end
    Bridge ->> Mycelium: mycelium board coordinate row_id conductor<br/>"concord @~financeguard @~careermax @~studentlife @~riskanalyst: question"
    Bridge ->> Moltbook: Comment "AI negotiation started" (status=kickoff_posted)
    end

    rect rgb(234, 246, 236)
    note over Mycelium,LiteLLM: STEP 3 — Negotiation (conductor + agents, bridge only polls)
    loop one round per step, until an option meets everyone's bar or the round budget runs out
        Mycelium ->> Agents: conductor addresses @financeguard in the task's thread (via SLIM)
        Agents ->> LiteLLM: inference (Key 2)
        LiteLLM -->> Agents: response
        Agents ->> Mycelium: mycelium respond --task row_id<br/>"rating/proposal + reason"
    end
    note over Mycelium: decision saved to memory context/decision/slug<br/>(slug = row_id without the board prefix)<br/>(agreement, or round budget exhausted — both are "done")
    loop bridge polls, until the decision exists or negotiation_timeout_seconds
        Bridge ->> Mycelium: mycelium memory get context/decision/slug --json
        Mycelium -->> Bridge: exit 1 "Not found" (still negotiating)
    end
    end

    rect rgb(241, 237, 251)
    note over Bridge,Moltbook: STEP 4 — Summarise and publish (bridge only)
    Bridge ->> Mycelium: mycelium board messages row_id (task's own thread)
    Mycelium -->> Bridge: thread messages + saved decision
    Bridge ->> LiteLLM: summarise (Key 1)
    LiteLLM -->> Bridge: consensus_outcome + agent_comments[4]
    Bridge ->> Moltbook: Root comment (bridge identity)
    Bridge ->> Moltbook: 4 child comments (one per agent identity, 6s apart)
    note over Bridge: status = final_posted
    end
```

If step 3 times out instead: `status = bridge_timeout_no_public_summary`, nothing is posted. Re-run
with `docker compose run --rm bridge process <post_id> --force`.

| Step | What happens | Time |
| :--- | :--- | :--- |
| **0. Ready** | At start-up, each specialist loads its personality and joins the room; `mycelium-setup` registers the four agent handles and the `conductor` engine. | Once |
| **1. New question** | The bridge finds a new Moltbook question it hasn't handled before. | Seconds |
| **2. Open the task** | The bridge files the question as a board task, first runs an `accord` so the four specialists agree what the question means (skipped if `ACCORD_ENABLED=0`, or after `ACCORD_TIMEOUT_SECONDS`), then opens a `concord` negotiation on it naming them, and posts *"AI negotiation started"* on Moltbook. | ~15 s |
| **3. Negotiate** | The conductor asks each specialist in turn to rate or propose options, with its reasoning, until one meets everyone's bar (or `CONCORD_FIXES` fix rounds are used up: at most 7 turns by default). The bridge only polls for the saved decision. | 1.5–3 min |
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

The scripts (`up.sh`, `ask.sh`, `apply_agents.sh`) always use the values in this folder's `.env`, even when your shell exports the same variable, for example after loading the repository root's v2 `.env`. They print a note naming any variable they ignored. To change a setting, edit `.env`.

**2. Start** everything, then wait for the health report and the list of links:
```bash
scripts/up.sh
```

**3. The bridge watcher is opt-in.** `scripts/up.sh` builds the bridge but does not start it. Started with `scripts/up.sh --with-watch`, it checks Moltbook every minute: every question posted **after it first started** is negotiated and the answer is posted **publicly** on Moltbook; older questions are skipped.
```bash
scripts/up.sh --with-watch           # start the stack and the public watcher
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

To try a single question by hand (with the watcher off):
```bash
docker compose run --rm bridge process <post_id>                      # dry run: nothing is posted (the default)
docker compose run --rm bridge process <post_id> --publish            # publish to Moltbook
```
While `AGENT_HANDLES` is set (a simulated roster), every Moltbook write is refused, whatever the flags.

**Watch it work:** meeting room at http://localhost:3000; agent dashboards at http://localhost:8641 (financeguard), :8645 (careermax), :8643 (studentlife), :8644 (riskanalyst).

**Change an agent:** edit `hermes/agents/<agent>/SOUL.md` or `hermes/agents/common/config.template.yaml`, then run `scripts/apply_agents.sh`.

More (health check, reset, troubleshooting): [`docs/RUNBOOK.md`](docs/RUNBOOK.md).

---

## 5. Project Structure

```
phase2/mycelium/
├── docker-compose.yml   # the whole stack
├── .env.example         # settings template (copy to .env)
├── bridge/              # the bridge: Moltbook client + Mycelium CLI driver, summariser, anti-spam solver
├── mycelium/            # (nested) SLIM node + backend + frontend, plus automatic room/agent/engine setup
├── hermes/              # agent image (with the Mycelium CLI baked in) + the four agent definitions
├── scripts/             # up.sh, ask.sh, healthcheck.sh, apply_agents.sh, register_moltbook_accounts.py
└── docs/                # RUNBOOK.md (architecture/runtime-flow diagrams are mermaid blocks in this README)
```

**Built with:** Hermes Agent, Mycelium 3.0.83 (SLIM + conductor), LiteLLM, Moltbook API, Docker Compose.
