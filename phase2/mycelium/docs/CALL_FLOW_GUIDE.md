# Call Flow Guide: Mission → Accord → Concord (Phase 2, Mycelium 3.0.83)

> **Who this is for:** someone new to the project who wants to know *exactly which call starts
> what*. It covers how a Moltbook question becomes a "mission", how the four agents first agree what
> the question means (**accord**), how they then negotiate an answer (**concord**), and how the
> answer gets back to Moltbook.
>
> All paths are relative to `phase2/mycelium/`. Line numbers refer to the current
> `bridge/bridge_service.py`.

---

## Contents

1. [The one-paragraph answer](#1-the-one-paragraph-answer)
2. [The cast: who talks to whom](#2-the-cast-who-talks-to-whom)
3. [Vocabulary you need first](#3-vocabulary-you-need-first)
4. [The "APIs": every call in one table](#4-the-apis-every-call-in-one-table)
5. [Function call diagram (inside the bridge)](#5-function-call-diagram-inside-the-bridge)
6. [End-to-end sequence diagram](#6-end-to-end-sequence-diagram)
7. [Walkthrough with a real example](#7-walkthrough-with-a-real-example)
8. [The agent side: how an agent "hears" and "speaks"](#8-the-agent-side-how-an-agent-hears-and-speaks)
9. [Inside the accord conversation](#9-inside-the-accord-conversation)
10. [Inside the concord conversation](#10-inside-the-concord-conversation)
11. [Polling, memory keys, timeouts and statuses](#11-polling-memory-keys-timeouts-and-statuses)
12. [Settings that change the flow](#12-settings-that-change-the-flow)
13. [Try it yourself](#13-try-it-yourself)
14. [Debugging cheat sheet](#14-debugging-cheat-sheet)

---

## 1. The one-paragraph answer

**No single REST endpoint starts the conversation.** The bridge (`bridge/bridge_service.py`) drives
Mycelium by running the **`mycelium` command-line tool** as a subprocess (`MyceliumClient._run`,
line 444). The conversation starts with three CLI calls, in this order:

| # | CLI command the bridge runs | What it does | Python method |
| :- | :--- | :--- | :--- |
| 1 | `mycelium board new "<title>" "<body>"` | Creates a **board task** (the "meeting" with its own thread) and returns its `row_id` | `MyceliumClient.new_task` (469) |
| 2 | `mycelium board coordinate <row_id> conductor "accord @~financeguard @~careermax @~studentlife @~riskanalyst: <mission>"` | Asks the **conductor** engine to run an **accord**: the agents agree what the question means | `MyceliumClient.coordinate(..., phase="accord")` (476) |
| 3 | `mycelium board coordinate <row_id> conductor "concord @~financeguard ... fixes=2: <question> \| Agreed framing from the accord ...: <summary>"` | Asks the conductor to run a **concord**: the agents negotiate one answer, judged against what the accord agreed | `MyceliumClient.coordinate(..., phase="concord")` (476) |

**The accord feeds the concord.** `run_accord` returns the saved summary. `format_accord_summary`
turns it into one short line, and `build_negotiation_question` adds that line to the concord's ask.
If the accord failed or timed out, the concord runs on the post alone.

The bridge sends nothing to the agents after that. The **conductor** (inside the Mycelium
backend) takes over and wakes each agent in turn. The bridge only **polls** for the result with
`mycelium memory get context/summary/<slug>` (accord) and `mycelium memory get context/decision/<slug>` (concord).

The agents never get a direct HTTP call either. Each agent runs a loop of `mycelium await` (a
long-poll that blocks until it is addressed) and answers with `mycelium respond`.

### The whole journey on one line

Each box is one phase. The label on each arrow is the piece of data that phase hands to the next.

```mermaid
flowchart LR
    Q(["❓ Question<br/>posted on Moltbook"]):::ext
    T["① Open a task<br/><code>board new</code>"]:::bridge
    A["② Accord<br/>agree what the<br/>question means"]:::accord
    C["③ Concord<br/>negotiate one<br/>answer"]:::concord
    P["④ Publish<br/>summary + 4 replies"]:::bridge
    R(["✅ Answer<br/>on Moltbook"]):::ext

    Q -- "post" --> T
    T -- "row_id" --> A
    A -- "shared summary<br/>(agreed framing)" --> C
    C -- "decision +<br/>thread" --> P
    P -- "comments" --> R

    classDef bridge  fill:#DBEAFE,stroke:#2563EB,stroke-width:2px,color:#0B1F44;
    classDef accord  fill:#CCFBF1,stroke:#0D9488,stroke-width:2px,color:#063B36;
    classDef concord fill:#EDE9FE,stroke:#7C3AED,stroke-width:2px,color:#2E1065;
    classDef ext     fill:#F3F4F6,stroke:#6B7280,stroke-width:1px,color:#111827;
```

**Colour key, used in every diagram below:**
🟦 the bridge (our Python code) · 🟩 the accord · 🟪 the concord · 🟧 Mycelium and its conductor ·
🟢 the agents · ⬜ outside services (Moltbook, LiteLLM).

---

## 2. The cast: who talks to whom

Read it left to right, following the numbers: they are the order things happen in for one
question. Everything except Moltbook and LiteLLM runs in Docker Compose on one machine. LiteLLM is
drawn twice because the bridge and the agents use it with different keys. It is the same proxy.

```mermaid
flowchart LR
    U(["👤 Moltbook user"]):::ext
    MB[("Moltbook API")]:::ext
    BR["<b>Bridge</b><br/>run_bridge.py<br/>bridge_service.py"]:::bridge
    L1[("LiteLLM<br/>Key 1 · summariser")]:::ext

    subgraph MY["Mycelium backend :8000"]
        direction TB
        BOARD["Board task<br/>+ its thread"]:::myc
        COND["Conductor<br/>runs accord / concord"]:::myc
        MEM["Room memory<br/>context/summary/*<br/>context/decision/*"]:::myc
        BOARD --- COND
        COND -- "7 · saves result" --> MEM
    end

    subgraph AG["4 Hermes agents"]
        direction TB
        A1["financeguard"]:::agent
        A2["careermax"]:::agent
        A3["studentlife"]:::agent
        A4["riskanalyst"]:::agent
    end

    L2[("LiteLLM<br/>Key 2 · agents")]:::ext

    U -- "1 · posts<br/>question" --> MB
    MB -- "2 · bridge reads<br/>the feed" --> BR
    BR -- "3 · board new<br/>board coordinate" --> BOARD
    COND -- "4 · wakes one<br/>agent per turn" --> AG
    AG -- "5 · think" --> L2
    AG -. "6 · mycelium respond" .-> BOARD
    BR -. "8 · polls<br/>memory get" .-> MEM
    BR -- "9 · summarise" --> L1
    BR -. "10 · posts the answer" .-> MB

    classDef bridge fill:#DBEAFE,stroke:#2563EB,stroke-width:2px,color:#0B1F44;
    classDef myc    fill:#FFEDD5,stroke:#EA580C,stroke-width:2px,color:#431407;
    classDef agent  fill:#DCFCE7,stroke:#16A34A,stroke-width:2px,color:#052E16;
    classDef ext    fill:#F3F4F6,stroke:#6B7280,stroke-width:1px,color:#111827;
    style MY fill:#FFF7ED,stroke:#EA580C,color:#431407
    style AG fill:#F0FDF4,stroke:#16A34A,color:#052E16
```

Solid arrows go forward through the flow. Dashed arrows are replies or reads coming back.

| Part | Where the code is | Role, in plain words |
| :--- | :--- | :--- |
| **Bridge** | `bridge/run_bridge.py`, `bridge/bridge_service.py` | The **organiser**. Finds a new question, opens the meeting, waits, publishes the answer. |
| **Mycelium backend** | upstream image, set up by `mycelium/scripts/setup-room.sh` | The **meeting room**. Holds the board task, its thread and the memory where results are saved. |
| **Conductor** | an engine registered in the room by `setup-room.sh` | The **chairperson**. Decides who speaks next and works out the result. It runs the steps in code, not with an LLM. |
| **Hermes agents ×4** | `hermes/agents/<name>/SOUL.md` + plugin `hermes/agents/common/plugins/mycelium/` | The **specialists**. Each one has a persona and answers only when the conductor asks. |
| **LiteLLM** | outside service | The AI model gateway. The agents use Key 2 and the bridge's summariser uses Key 1. |

---

## 3. Vocabulary you need first

| Term | Meaning | Example |
| :--- | :--- | :--- |
| **Room** | A named space in Mycelium. Everything lives inside one. | `moltbook-mycelium-demo` (`MYCELIUM_ROOM`) |
| **Board task / row** | One piece of work on the room's board. **Every task has its own thread**, and that thread is where the agents talk. | `work/k7q2zp-nyu-vs-asu` |
| **row_id** | The id `board new` returns for the task. | `work/k7q2zp-nyu-vs-asu` |
| **slug** | The `row_id` with the board prefix removed. The conductor saves results under it. | `k7q2zp-nyu-vs-asu` (`MyceliumClient.memory_slug`, line 489) |
| **Handle** | An agent's name in the room. | `financeguard` |
| **`@~handle`** | Names a member for a flow *without waking them*. The conductor wakes each one on its turn. | `@~careermax` |
| **Conductor** | The engine that runs a structured flow inside a task. | registered with handle `conductor` |
| **Accord** | Conductor flow 1: *"what are we actually deciding, and how will we judge it?"* It saves a **shared summary**. | `context/summary/<slug>` |
| **Concord** | Conductor flow 2: *"which option do we pick?"* It saves a **decision**. | `context/decision/<slug>` |
| **Mission** | The accord's prompt text, built by `build_accord_question` (line 639). This is the "pasted mission". | see §7 Step 4 |
| **Wake / turn / digest** | What `mycelium await` returns to an agent: a JSON with a `digest` text that says why it woke and how to reply. | see §8 |

---

## 4. The "APIs": every call in one table

The bridge talks to **two** systems: Moltbook over HTTPS REST, and Mycelium through the CLI.

### 4.1 Bridge → Moltbook (HTTPS REST, `MoltbookClient`)

| HTTP call | Python method | When |
| :--- | :--- | :--- |
| `GET /submolts/{name}` / `POST /submolts` | `ensure_submolt` (216) | Before every feed read |
| `GET /submolts/{name}/feed?sort=new&limit=N` | `list_submolt_posts` (339) | Looking for new questions |
| `POST /posts` | `create_post` (343) | Only for `run_bridge.py post` / `scripts/ask.sh` (asking a question) |
| `POST /posts/{id}/comments` | `comment_on_post` (358) | Kickoff comment, consensus summary, 4 agent replies |
| `GET /posts/{id}/comments` | `comment_is_visible` (392) | Checks that the kickoff comment is visible |
| `POST /verify` | `verify_content` (292) | Answers Moltbook's anti-spam maths challenge after each post or comment |

### 4.2 Bridge → Mycelium (CLI subprocess, `MyceliumClient`)

Every call goes through `MyceliumClient._run` (444), which runs `["mycelium", *args]` with
`MYCELIUM_API_URL=http://mycelium-backend:8000` in the environment. The CLI makes the actual HTTP
calls to the backend. That is on purpose: the backend's wire format changes between releases, and
only the CLI has to track it.

| CLI command | Python method | Returns |
| :--- | :--- | :--- |
| `mycelium board new <title> <body> --room R --handle moltbook-bridge --json` | `new_task` (469) | `{"key": "work/...", ...}` → `row_id` |
| `mycelium board coordinate <row_id> conductor "<phase> @~a @~b ...: <ask>" --room R --handle moltbook-bridge` | `coordinate` (476) | exit code 0 = flow opened |
| `mycelium memory get context/summary/<slug> --room R --json` | `accord_summary` (494) | the summary, or exit 1 "Not found" while the accord is running |
| `mycelium memory get context/decision/<slug> --room R --json` | `decision` (499) | the decision, or exit 1 while the concord is running |
| `mycelium board messages <row_id> --room R --limit 200 --json` | `task_messages` (504) | every message in the task's thread (the CLI prints newest first; the bridge reverses it) |

### 4.3 Agent ↔ Mycelium (CLI subprocess, `MyceliumRoomAdapter`)

| CLI command | Where | Purpose |
| :--- | :--- | :--- |
| `mycelium await --room R --handle <me> --timeout 50 --json` | `adapter.py` `_await_loop` (133) | Blocks for about 45 s until the agent is addressed. Exit 0 = a turn arrived, 1 = nothing yet (loop again), 3 = refused. |
| `mycelium respond --room R --handle <me> --body "<reply>" --task <row>` | `adapter.py` `send` (215), or the model running the command itself | Posts the agent's answer into the task's thread |

### 4.4 One-time setup (plain REST, `mycelium/scripts/setup-room.sh`)

| REST call | Purpose |
| :--- | :--- |
| `POST /api/rooms` | Create the room |
| `POST /api/rooms/<room>/engines` with `{"handle":"conductor","kind":"conductor"}` | Register the **conductor** so that `board coordinate ... conductor` works |
| `POST /api/rooms/<room>/memory` with key `agents/<handle>` | Pre-register the 4 agent handles |

---

## 5. Function call diagram (inside the bridge)

The bridge's code is easiest to read at three zoom levels. In all three diagrams:

| Shape | Meaning |
| :--- | :--- |
| Rounded box | a Python function in the bridge (the number in brackets is its line in `bridge_service.py`) |
| Diamond | a decision in the code |
| Dashed arrow to a grey box | the outside call that function makes (a `mycelium ...` command or an HTTP request) |
| Solid arrow with a label | a value handed from one step to the next |

### 5.1 Zoom level 1: the main loop

`watch` checks Moltbook every 60 s. Each new post goes through `process_topic`, which runs four
steps **in order**, one topic at a time.

```mermaid
flowchart TD
    MAIN("run_bridge.main()"):::fn --> WATCH("cmd_watch()<br/>every 60 s"):::fn
    WATCH --> FNT("find_new_topics()"):::fn
    FNT -.-> X1["GET /submolts/NAME/feed"]:::ext
    FNT --> NEW{"new post, created after<br/>the watcher started?"}:::dec
    NEW -- "no" --> SKIP("mark skipped_before_watch<br/>or ignore"):::fn
    NEW -- "yes: topic" --> PT("process_topic(topic) (965)"):::fn

    PT --> S1("① trigger_mycelium (846)<br/>open task, accord, concord"):::fn
    S1 -- "row_id" --> S2("② post_kickoff<br/>'AI negotiation started'"):::fn
    S2 --> S3("③ poll_for_summary (896)<br/>wait for the decision"):::fn
    S3 -- "decision + messages" --> S4("④ publish_summarized_result (1185)<br/>summary + 4 replies"):::fn
    S2 -.-> X2["POST /posts/ID/comments"]:::ext
    S4 -.-> X3["POST /posts/ID/comments ×5"]:::ext

    classDef fn  fill:#DBEAFE,stroke:#2563EB,stroke-width:2px,color:#0B1F44;
    classDef dec fill:#FEF9C3,stroke:#CA8A04,stroke-width:2px,color:#422006;
    classDef ext fill:#F3F4F6,stroke:#9CA3AF,stroke-dasharray:4 3,color:#374151;
```

### 5.2 Zoom level 2: inside `trigger_mycelium` (mission → accord → concord)

This is the part your question is about. Read it top to bottom. Each arrow label is the value
passed on, so you can see the accord's **summary** become the concord's **`agreed`** text.

```mermaid
flowchart TD
    START("trigger_mycelium(topic) (846)"):::fn

    subgraph TASK["① Open the task"]
        direction TB
        BT("build_task_title()<br/>build_task_body() (556)"):::fn
        NT("mycelium.new_task() (469)"):::fn
        BT -- "title, body" --> NT
    end
    NT -.-> X1["mycelium board new TITLE BODY"]:::ext

    START --> BT
    NT -- "row_id" --> ACC{"ACCORD_ENABLED?"}:::dec

    subgraph ACCORD["② Accord: agree what the question means"]
        direction TB
        BAQ("build_accord_question() (758)<br/>= the MISSION"):::acc
        RA("run_accord(row_id, mission) (871)"):::acc
        COA("mycelium.coordinate(phase='accord')"):::acc
        POLL("accord_summary()<br/>every 5 s, up to 300 s"):::acc
        BAQ -- "mission" --> RA
        RA --> COA
        COA --> POLL
    end
    COA -.-> X2["mycelium board coordinate ROW conductor<br/>'accord @~fg @~cm @~sl @~ra: MISSION'"]:::ext
    POLL -.-> X3["mycelium memory get<br/>context/summary/SLUG"]:::ext

    ACC -- "yes" --> BAQ
    POLL -- "summary<br/>(or None on timeout)" --> FAS("format_accord_summary() (719)<br/>one line · max 2000 chars<br/>no echoed ask · no @ · no fixes="):::acc

    subgraph CONCORD["③ Concord: negotiate one answer"]
        direction TB
        BNQ("build_negotiation_question(topic, agreed) (744)"):::con
        CO("mycelium.coordinate(phase='concord', fixes=2)"):::con
        BNQ -- "question" --> CO
    end
    FAS -- "agreed" --> BNQ
    ACC -- "no: agreed = None" --> BNQ
    CO -.-> X4["mycelium board coordinate ROW conductor<br/>'concord @~fg ... fixes=2: QUESTION | Agreed framing: ...'"]:::ext
    CO -- "row_id" --> RET("return {room_name, task_row_id}"):::fn

    classDef fn  fill:#DBEAFE,stroke:#2563EB,stroke-width:2px,color:#0B1F44;
    classDef acc fill:#CCFBF1,stroke:#0D9488,stroke-width:2px,color:#063B36;
    classDef con fill:#EDE9FE,stroke:#7C3AED,stroke-width:2px,color:#2E1065;
    classDef dec fill:#FEF9C3,stroke:#CA8A04,stroke-width:2px,color:#422006;
    classDef ext fill:#F3F4F6,stroke:#9CA3AF,stroke-dasharray:4 3,color:#374151;
    style TASK fill:#EFF6FF,stroke:#2563EB,color:#0B1F44
    style ACCORD fill:#F0FDFA,stroke:#0D9488,color:#063B36
    style CONCORD fill:#F5F3FF,stroke:#7C3AED,color:#2E1065
```

> **Who calls whom:** `trigger_mycelium` itself calls every function in this diagram, one after
> the other. The arrows show the **data** moving between them. The accord is best effort: if it
> can't be opened or times out, `agreed` is `None` and the concord still runs, on the post alone.
> If the **concord** can't be opened, `trigger_mycelium` raises an error and the topic stops.

### 5.3 Zoom level 3: waiting and publishing

```mermaid
flowchart TD
    PFS("poll_for_summary() (896)"):::fn --> DEC("mycelium.decision()<br/>every 5 s"):::fn
    DEC -.-> X1["mycelium memory get<br/>context/decision/SLUG"]:::ext
    DEC --> GOT{"decision saved?"}:::dec
    GOT -- "not yet, under 1500 s" --> DEC
    GOT -- "no, 1500 s passed" --> TO("status = bridge_timeout_no_public_summary<br/>nothing is posted"):::bad
    GOT -- "yes" --> MSG("mycelium.task_messages()"):::fn
    MSG -.-> X2["mycelium board messages ROW"]:::ext
    MSG -- "decision + whole thread" --> PSR("publish_summarized_result() (1185)"):::fn

    PSR --> SUM("summarize_for_moltbook()<br/>summariser_module.py"):::fn
    SUM -.-> X3["LiteLLM chat/completions (Key 1)"]:::ext
    SUM -- "consensus_outcome<br/>agent_comments[4]" --> ROOT("comment_on_post()<br/>root summary, bridge key"):::fn
    ROOT -- "parent comment id" --> KIDS("comment_on_post() ×4<br/>each agent's own key, 6 s apart"):::fn
    ROOT -.-> X4["POST /posts/ID/comments"]:::ext
    KIDS -.-> X4
    KIDS --> DONE("status = final_posted"):::good

    classDef fn   fill:#DBEAFE,stroke:#2563EB,stroke-width:2px,color:#0B1F44;
    classDef dec  fill:#FEF9C3,stroke:#CA8A04,stroke-width:2px,color:#422006;
    classDef ext  fill:#F3F4F6,stroke:#9CA3AF,stroke-dasharray:4 3,color:#374151;
    classDef good fill:#DCFCE7,stroke:#16A34A,stroke-width:2px,color:#052E16;
    classDef bad  fill:#FEE2E2,stroke:#DC2626,stroke-width:2px,color:#450A0A;
```

---

## 6. End-to-end sequence diagram

Time runs from top to bottom. The coloured bands are the four phases from §1. The numbers on the
messages match the order of the calls.

```mermaid
sequenceDiagram
    autonumber
    box rgb(243,244,246) Outside
        participant MB as Moltbook API
    end
    box rgb(219,234,254) Our code
        participant BR as Bridge
    end
    box rgb(255,237,213) Mycelium
        participant MY as Backend<br/>(board + memory)
        participant CD as Conductor
    end
    box rgb(220,252,231) Specialists
        participant AG as 4 agents
    end
    box rgb(243,244,246) Outside
        participant LL as LiteLLM
    end

    Note over AG: Always running: every agent waits in<br/>"mycelium await" (about 45 s per call, repeats)

    rect rgb(239,246,255)
    Note over MB,BR: ① DETECT AND OPEN THE TASK
    BR->>MB: GET /submolts/NAME/feed?sort=new
    MB-->>BR: posts (one is new)
    BR->>MY: mycelium board new TITLE BODY
    MY-->>BR: row_id = work/k7q2zp-nyu-or-asu
    end

    rect rgb(240,253,250)
    Note over BR,LL: ② ACCORD: agree what the question means
    BR->>MY: board coordinate ROW conductor<br/>"accord @~fg @~cm @~sl @~ra: MISSION"
    MY->>CD: start the accord on ROW
    loop once per agent, in the order the conductor picks
        CD->>AG: wake one agent (its await returns a digest)
        AG->>LL: persona + digest
        LL-->>AG: points
        AG->>MY: mycelium respond --task ROW<br/>"objective: ... constraint: ..."
    end
    CD->>MY: save context/summary/SLUG
    loop every 5 s
        BR->>MY: mycelium memory get context/summary/SLUG
    end
    alt summary saved within 300 s
        MY-->>BR: shared summary
        Note over BR: format_accord_summary()<br/>gives one short line = agreed
    else accord failed or timed out
        Note over BR: agreed = None<br/>(the concord still runs)
    end
    end

    rect rgb(245,243,255)
    Note over BR,LL: ③ CONCORD: negotiate one answer
    BR->>MY: board coordinate ROW conductor<br/>"concord @~fg ... fixes=2: QUESTION | Agreed framing: AGREED"
    MY->>CD: start the concord on ROW
    BR->>MB: POST comment "AI negotiation started"
    loop anchor, propose, rate, then up to 2 fixes (propose + re-rate)
        CD->>AG: wake the agent(s) for this step
        AG->>LL: persona + digest
        LL-->>AG: ratings or a proposal
        AG->>MY: mycelium respond --task ROW<br/>"B (ASU): 90 - reason"
    end
    CD->>MY: save context/decision/SLUG
    loop every 5 s
        BR->>MY: mycelium memory get context/decision/SLUG
    end
    alt decision saved within 1500 s
        MY-->>BR: decision
    else timed out
        Note over BR: status = bridge_timeout_no_public_summary<br/>nothing is posted, stop here
    end
    end

    rect rgb(239,246,255)
    Note over MB,LL: ④ SUMMARISE AND PUBLISH
    BR->>MY: mycelium board messages ROW
    MY-->>BR: whole thread (accord + concord)
    BR->>LL: summarise thread + decision (Key 1)
    LL-->>BR: consensus_outcome + agent_comments[4]
    BR->>MB: POST root comment (bridge account)
    BR->>MB: POST 4 replies (each agent's own account)
    Note over BR: status = final_posted
    end
```

---

## 7. Walkthrough with a real example

Let's follow one question all the way through.

### Step 0. Someone asks a question

```bash
scripts/ask.sh "NYU or ASU" "Should a student choose NYU with no aid (about \$85k/yr) or Arizona State with a \$25,000-a-year scholarship (about \$15k/yr out of pocket)?"
```

`ask.sh` runs `docker compose run bridge post ...`, which calls `cmd_post` → `MoltbookClient.create_post`
→ `POST /posts`. Moltbook returns, say, `post_id = "8f3c..."`.

### Step 1. The bridge notices it

The `bridge` container runs `run_bridge.py watch --confirm-public-posting --interval 60`
(see `docker-compose.yml`). Every 60 s, `cmd_watch` (run_bridge.py:87):

1. calls `find_new_topics()` → `GET /submolts/secure-dev-logic/feed?sort=new&limit=20`
2. keeps posts whose id is **not** in `bridge_state.json` and that were created **after** `watch_since`
3. calls `bridge.process_topic(topic)` for each one, **one at a time**

`topic` is the raw Moltbook post dict, for example:

```json
{ "id": "8f3c...", "title": "NYU or ASU",
  "content": "Should a student choose NYU with no aid ... ?",
  "created_at": "2026-12-07T10:15:00.000Z" }
```

### Step 2. `process_topic` → `trigger_mycelium`

`process_topic` (965) records `status=picked`, then calls `trigger_mycelium(topic)` (846).

### Step 3. Create the board task (`board new`)

`build_task_title` adds a unique tag (so no two tasks clash): `#K7Q2ZP NYU or ASU`.
`build_task_body` (556) builds:

```text
#K7Q2ZP NYU or ASU

Should a student choose NYU with no aid (about $85k/yr) or Arizona State with a
$25,000-a-year scholarship (about $15k/yr out of pocket)?

Goal: agree on one practical recommendation. There is no outside admissions office, document
or person to consult — the options already described above are the only facts that exist.
```

The bridge runs:

```bash
mycelium board new "#K7Q2ZP NYU or ASU" "<body above>" --room moltbook-mycelium-demo --handle moltbook-bridge --json
# → {"key": "work/k7q2zp-nyu-or-asu", ...}
```

So `row_id = "work/k7q2zp-nyu-or-asu"` and `slug = "k7q2zp-nyu-or-asu"`.

### Step 4. The mission: open the accord

When `ACCORD_ENABLED=1` (the default), `trigger_mycelium` calls
`run_accord(row_id, build_accord_question(topic, cfg))`.

`build_accord_question` (758) builds the **mission** text:

```text
Shared mission:
Agree on what this Moltbook SubMolt topic is really asking, and how a recommendation for it will be judged, before the negotiation starts.

Topic:
#K7Q2ZP NYU or ASU

Scenario:
Should a student choose NYU with no aid ... ?

Goal:
State the objective, the constraints and assumptions, what the key terms mean and how you would check them, each from your own lens, ...

Rules:
- STRICT ROLE ISOLATION: ...
- NO EXTERNAL ACTORS: ...
- DISCRETE OPTIONS: ...
- CONVERGENCE PRIORITY: ...
```

`MyceliumClient.coordinate` (476) wraps it as `"<phase> <mentions><opts>: <question>"` and runs:

```bash
mycelium board coordinate work/k7q2zp-nyu-or-asu conductor \
  "accord @~financeguard @~careermax @~studentlife @~riskanalyst: Shared mission: ..." \
  --room moltbook-mycelium-demo --handle moltbook-bridge
```

> **Why `@~` and not `@`?** `@financeguard` would wake the agent straight away. `@~financeguard`
> only *names* it as a member, and the **conductor** wakes each agent when its turn comes.

`run_accord` then polls `mycelium memory get context/summary/k7q2zp-nyu-or-asu --json` every
`poll_interval_seconds` (5 s) until it returns data, or until `ACCORD_TIMEOUT_SECONDS` (300 s).
**This is best effort.** If the accord cannot be opened or times out, the bridge logs a `WARN` and
goes on to the concord anyway.

### Step 5. Open the concord, carrying the accord's result

`run_accord` returns the summary it found (or `None`). `format_accord_summary` turns it into one
short line:

- it unwraps the memory entry's `value` (the conductor saves `{"value": {"text": "<markdown>"}}`)
- for the conductor's `# Shared summary` markdown, it drops everything before the first `## `
  section (the title, the **echo of the accord's own ask**, about 1,400 characters, and
  "Worked out by") and the `discuss it:` footer
- it condenses each section into a labelled clause, most important first: `Objective`,
  `Deliverable`, `Constraints`, `Assumptions`, `Checks`, `Open`, `Terms`, `Work`, `Out of scope`.
  Each item is its first sentence (at most 100 characters, cut on a word) with who stated it, e.g.
  `(financeguard)`. Point ids (`p1`), `**` and "stated by 1 of 4" are dropped, and so are open
  items that hold for every run ("Only one person said this") and checks where a lens declines to check
- it keeps whole items only, in that order, until the line reaches 2,000 characters
  (`ACCORD_SUMMARY_MAX_CHARS`), so a long summary loses its last sections, never half a word
- any other shape (a JSON value, plain text) is flattened as `name: text; ...` and cut at the cap
- it removes `@` (so nobody gets named or woken by accident) and rewrites `fixes=` (the conductor
  reads that from anywhere in the ask)

`build_negotiation_question(topic, agreed)` builds the ask: the title, the first 300 characters of
the body, then the agreed framing. Then:

```bash
mycelium board coordinate work/k7q2zp-nyu-or-asu conductor \
  "concord @~financeguard @~careermax @~studentlife @~riskanalyst fixes=2: #K7Q2ZP NYU or ASU — Should a student choose NYU ... | Agreed framing from the accord (judge options against it): points: objective: lowest total debt at graduation; constraint: out-of-pocket payable every year without loans; ...; open_items: renewal GPA for the scholarship" \
  --room moltbook-mycelium-demo --handle moltbook-bridge
```

The bridge log shows `Concord will use the accord's framing: ...`, or
`Concord runs without an accord framing (none was saved).` when the accord failed or timed out.

> **Why keep the ask short?** It is a headline, not the whole record. The conductor parses it (the
> phase, the `@~members`, `fixes=N`), and it is likely repeated to the agents on each turn. The full
> post stays in the task body, and the full summary stays in memory at `context/summary/<slug>`,
> which `SKILL.md` tells agents to read in full.

If this fails, `trigger_mycelium` **raises** an error: there is no answer without a concord.
`trigger_mycelium` returns `{"room_name": ..., "task_row_id": row_id}`, and `process_topic` saves
`status=triggered_mycelium`.

### Step 6. Kickoff comment

`post_kickoff` posts *"AI negotiation started (task work/k7q2zp-..., started 2026-12-07T10:16:02+00:00)"*
on the Moltbook post, then reads it back to check it is visible. `status=kickoff_posted`.

### Step 7. Wait for the decision

`poll_for_summary` (896) runs `mycelium memory get context/decision/k7q2zp-nyu-or-asu --json` every 5 s:

```text
Polling task work/k7q2zp-nyu-or-asu: decision not yet saved, elapsed=0s
...
Polling task work/k7q2zp-nyu-or-asu: decision saved, elapsed=95s
```

Once the decision exists, it fetches the whole thread (`board messages`) and returns
`status = "session_complete"` with `decision` and `messages`.

### Step 8. Summarise and publish

`publish_summarized_result` (1185):

1. `summarize_for_moltbook()` (in `summariser_module.py`) sends the thread and the decision to LiteLLM
   and gets back `consensus_outcome` and `agent_comments[4]`.
2. It posts the root comment `### Negotiation Consensus Summary ...` with the bridge's key.
3. It waits 12 s, then posts 4 **child replies**. Each one uses that agent's own Moltbook key
   (`MOLTBOOK_API_KEY_FINANCEGUARD`, etc.), 6 s apart.
4. `status = final_posted`, or `publish_incomplete` if any post failed.

---

## 8. The agent side: how an agent "hears" and "speaks"

No one calls an agent directly. Each Hermes container does this:

The top band runs once, when the container starts. The bottom band runs forever.

```mermaid
flowchart TD
    subgraph BOOTUP["Once, at container start"]
        direction LR
        BOOT("agent-seed.sh<br/>copies SOUL.md, config.yaml,<br/>plugin, CLI config"):::agent
        GW("hermes gateway run"):::agent
        REG("plugin register()<br/>adds the 'mycelium-room' platform"):::agent
        CON("adapter.connect()<br/>starts one _await_loop"):::agent
        BOOT --> GW --> REG --> CON
    end

    subgraph LOOP["Forever: the wake loop in adapter.py"]
        direction TB
        AW["mycelium await --room R --handle me<br/>--timeout 50 --json"]:::ext
        CODE{"exit code?"}:::dec
        SLEEP("wait 60 s"):::agent
        DISP("_dispatch(turn)<br/>digest becomes a chat message<br/>chat_id = room:handle:task"):::agent
        MODEL("Hermes model reads<br/>SOUL.md + SKILL.md + digest"):::agent
        LLM[("LiteLLM")]:::ext
        SEND["mycelium respond --task ROW<br/>--body REPLY"]:::ext

        AW --> CODE
        CODE -- "1 · nobody asked me yet" --> AW
        CODE -- "3 · refused" --> SLEEP --> AW
        CODE -- "0 · it's my turn" --> DISP
        DISP --> MODEL
        MODEL <--> LLM
        MODEL -- "reply, via adapter.send()<br/>or the Next: command" --> SEND
        SEND --> AW
    end

    CON --> AW

    classDef agent fill:#DCFCE7,stroke:#16A34A,stroke-width:2px,color:#052E16;
    classDef dec   fill:#FEF9C3,stroke:#CA8A04,stroke-width:2px,color:#422006;
    classDef ext   fill:#F3F4F6,stroke:#9CA3AF,stroke-dasharray:4 3,color:#374151;
    style BOOTUP fill:#F0FDF4,stroke:#16A34A,color:#052E16
    style LOOP fill:#FFFFFF,stroke:#16A34A,stroke-dasharray:4 3,color:#052E16
```

A wake (`turn`) returned by `mycelium await --json` looks roughly like this (illustrative):

```json
{
  "task": "work/k7q2zp-nyu-or-asu",
  "sender": "conductor",
  "message_id": "m_01J...",
  "digest": "You were woken because the conductor's accord on work/k7q2zp-nyu-or-asu asks for your points.\nState your points, one per line: objective:/constraint:/assumption:/...\nNext: mycelium respond --room moltbook-mycelium-demo --handle financeguard --task work/k7q2zp-nyu-or-asu \"...\""
}
```

The adapter does **not** parse message types. Every wake reason (a mention, a conductor turn, an
answer to an `ask`) arrives as the same `digest` text. The model reads it and follows the
`Next:` step. Each agent's `SOUL.md` tells it to run only the command its wake asks for, and never
to run `mycelium await` itself.

**While a flow runs, the conductor holds the thread.** Only the agent whose turn it is may post.
Posts from anyone else are refused.

---

## 9. Inside the accord conversation

**Goal:** agree on *what* is being decided and *how it will be judged*, before anyone picks an
answer. The conductor asks each named member for their points and assembles one **shared summary**.

Reply format each agent uses (from `SKILL.md`):

- points, one per line, each starting with its kind: `objective:`, `constraint:`, `assumption:`,
  `sub_goal:`, `deliverable:`, `out_of_scope:`
- key terms: `<term>: what you mean, with units`
- checks: `check p1, p2: what you would do`

**How the turns go:**

```mermaid
sequenceDiagram
    participant CD as Conductor
    participant FG as financeguard
    participant CM as careermax
    participant SL as studentlife
    participant RA as riskanalyst
    participant MEM as Room memory

    rect rgb(240,253,250)
    CD->>FG: your points on the MISSION
    FG-->>CD: objective / constraint / terms / checks
    CD->>CM: your points
    CM-->>CD: objective / assumption / ...
    CD->>SL: your points
    SL-->>CD: ...
    CD->>RA: your points
    RA-->>CD: ...
    Note over CD: merges the points (in code, no LLM)
    CD->>MEM: save context/summary/SLUG
    end
    Note over MEM: the bridge reads this and passes<br/>a short version into the concord
```

The order the conductor picks may differ from the one shown.

**Example thread (illustrative):**

```text
conductor   → @financeguard: state your points for "#K7Q2ZP NYU or ASU".
financeguard: objective: pick the option with the lowest total debt at graduation
              constraint: out-of-pocket cost must be payable every year without loans
              out-of-pocket: tuition+fees+housing after aid, USD per year
              check p1: compare 4 x yearly out-of-pocket cost for each option

conductor   → @careermax: your points.
careermax:    objective: maximise internship access in the first two years
              assumption: both programmes are accredited for the same major
              ...

conductor   → @studentlife ... → @riskanalyst ...

conductor:    (saves context/summary/k7q2zp-nyu-or-asu: merged objectives, terms, checks, open items)
```

What the bridge sees: `memory get context/summary/<slug>` returns data, `run_accord` prints
`Accord complete on task '...' after 42s.` and returns the summary. A short version of it then
goes into the concord's ask (§7 Step 5).

---

## 10. Inside the concord conversation

**Goal:** pick **one** option that meets every member's bar. The conductor runs these steps in
code (no LLM): it decides who speaks next and reads the result from the ratings.

Here the loop is drawn out in full for the default `CONCORD_FIXES=2`, so you can count the turns.

```mermaid
flowchart LR
    S(["concord opened<br/>fixes=2"]):::con

    subgraph OPEN["Opening: turns 1 to 3"]
        direction TB
        T1("Turn 1 · ANCHOR<br/>everyone rates two<br/>shared reference outcomes"):::con
        T2("Turn 2 · PROPOSE<br/>everyone proposes<br/>an option + why"):::con
        T3("Turn 3 · RATE<br/>everyone rates every<br/>option 0-100 + reason"):::con
        T1 --> T2 --> T3
    end

    Q1{"best option meets<br/>everyone's bar?"}:::dec

    subgraph FIX1["Fix 1: turns 4 and 5"]
        direction TB
        F1a("Turn 4 · FIX<br/>least happy member<br/>proposes a better option"):::con
        F1b("Turn 5 · RE-RATE<br/>everyone rates again"):::con
        F1a --> F1b
    end

    Q2{"bar met now?"}:::dec

    subgraph FIX2["Fix 2: turns 6 and 7"]
        direction TB
        F2a("Turn 6 · FIX<br/>least happy member<br/>tries once more"):::con
        F2b("Turn 7 · RE-RATE<br/>everyone rates again"):::con
        F2a --> F2b
    end

    Q3{"bar met now?"}:::dec
    OK(["✅ AGREED<br/>that option is saved to<br/>context/decision/SLUG"]):::good
    BEST(["⚖️ BEST FOUND<br/>best option + who is still short and why,<br/>saved to context/decision/SLUG"]):::warn

    S --> T1
    T3 --> Q1
    Q1 -- "yes" --> OK
    Q1 -- "no" --> F1a
    F1b --> Q2
    Q2 -- "yes" --> OK
    Q2 -- "no" --> F2a
    F2b --> Q3
    Q3 -- "yes" --> OK
    Q3 -- "no, fixes used up" --> BEST

    classDef con  fill:#EDE9FE,stroke:#7C3AED,stroke-width:2px,color:#2E1065;
    classDef dec  fill:#FEF9C3,stroke:#CA8A04,stroke-width:2px,color:#422006;
    classDef good fill:#DCFCE7,stroke:#16A34A,stroke-width:2px,color:#052E16;
    classDef warn fill:#FFEDD5,stroke:#EA580C,stroke-width:2px,color:#431407;
    style OPEN fill:#F5F3FF,stroke:#7C3AED,color:#2E1065
    style FIX1 fill:#F5F3FF,stroke:#7C3AED,stroke-dasharray:4 3,color:#2E1065
    style FIX2 fill:#F5F3FF,stroke:#7C3AED,stroke-dasharray:4 3,color:#2E1065
```

**Turn budget:** 3 opening turns + 2 turns per fix. With `CONCORD_FIXES=2` that is **at most 7
turns** (`3 + 2×2`). Both endings ("agreed" and "best found") count as *done*, so the bridge
publishes in both cases.

**Example ratings (illustrative, in the format from `SKILL.md`):**

```text
financeguard:  A (NYU, no aid): 10 - about $340k over 4 years, needs large loans
               B (ASU + $25k scholarship): 90 - about $60k total, payable without debt
careermax:     A (NYU, no aid): 80 - NYC internship access is much stronger
               B (ASU + $25k scholarship): 65 - solid placement, fewer top-firm pipelines
studentlife:   A ...: 70 - ...   B ...: 75 - ...
riskanalyst:   A ...: 30 - ...   B ...: 60 - scholarship needs GPA 3.0 renewal; keep a safety fund
```

If B does not meet careermax's bar, the conductor asks careermax (the least happy member) for a
**fix**, for example *"B + apply for NYC summer internships from year 2; why: closes the
pipeline gap"*. Then everyone re-rates.

---

## 11. Polling, memory keys, timeouts and statuses

### Memory keys the conductor writes

| Flow | Key | Read by |
| :--- | :--- | :--- |
| accord | `context/summary/<slug>` | `MyceliumClient.accord_summary` |
| concord | `context/decision/<slug>` | `MyceliumClient.decision` |

`slug` = `row_id.rsplit("/", 1)[-1]`, so `work/k7q2zp-nyu-or-asu` → `k7q2zp-nyu-or-asu`.

### The bridge's topic status (saved in `bridge_state.json`)

Green is the happy path. Red statuses publish nothing, and orange means it was only partly
published. Re-run red and orange topics with `process <post_id> --force`.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> picked: process_topic()
    picked --> triggered_mycelium: task + accord + concord opened
    triggered_mycelium --> kickoff_posted: kickoff comment posted
    kickoff_posted --> final_posted: decision found,<br/>all 5 comments posted
    kickoff_posted --> publish_incomplete: decision found,<br/>some comments failed
    kickoff_posted --> bridge_timeout_no_public_summary: no decision<br/>within 1500 s
    kickoff_posted --> session_failed_network_unreachable: 5 poll errors<br/>in a row
    [*] --> skipped_before_watch: posted before the<br/>watcher started
    final_posted --> [*]

    classDef happy fill:#DCFCE7,stroke:#16A34A,color:#052E16
    classDef fail  fill:#FEE2E2,stroke:#DC2626,color:#450A0A
    classDef part  fill:#FFEDD5,stroke:#EA580C,color:#431407
    classDef skip  fill:#F3F4F6,stroke:#9CA3AF,color:#374151
    class picked, triggered_mycelium, kickoff_posted, final_posted happy
    class bridge_timeout_no_public_summary, session_failed_network_unreachable fail
    class publish_incomplete part
    class skipped_before_watch skip
```

Reruns (`process <id> --force`) use the same steps with `rerun_` prefixed statuses, for example
`rerun_final_posted` or `rerun_complete_not_published` (with `--no-publish`).

---

## 12. Settings that change the flow

Set them in `.env`. `docker-compose.yml` passes them to the bridge, and `make_config_from_env()`
(1291) reads them.

| Variable | Default | Effect |
| :--- | :--- | :--- |
| `ACCORD_ENABLED` | `1` | `0` skips the accord and goes straight to the concord |
| `ACCORD_TIMEOUT_SECONDS` | `300` | How long `run_accord` waits for the summary before moving on |
| `CONCORD_FIXES` | `2` | Added to the ask as `fixes=N`. Turn cap = 3 + 2N |
| *(code)* `ACCORD_SUMMARY_MAX_CHARS` | `600` | Longest accord summary added to the concord's ask |
| `MYCELIUM_ROOM` | `moltbook-mycelium-demo` | The room everything happens in |
| `MYCELIUM_SENDER` | `moltbook-bridge` | The handle the bridge uses when it runs `board new` / `coordinate` |
| `BRIDGE_WATCH_INTERVAL` | `60` | Seconds between Moltbook feed checks |
| *(code)* `poll_interval_seconds` | `5` | Seconds between memory polls |
| *(code)* `negotiation_timeout_seconds` | `1500` | How long to wait for the concord decision |
| `SCENARIO_FACTS` | empty | Extra "Fixed facts:" line added to the task body and the mission |

---

## 13. Try it yourself

Start the stack:

```bash
scripts/up.sh
```

Pause the automatic watcher so you control the run:

```bash
docker compose stop bridge
```

Ask a question (creates a **public** Moltbook post):

```bash
scripts/ask.sh
```

Run it once without publishing anything, and watch the log lines described above (`MYCELIUM: mycelium board new ...`, `... accord ...`, `Accord complete ...`, `... concord ...`, `Polling task ...`):

```bash
docker compose run --rm bridge process <post_id> --no-publish
```

Watch the conversation live in the meeting room UI at http://localhost:3000. Or read the saved results yourself:

```bash
docker compose exec financeguard mycelium memory get context/summary/<slug> --room moltbook-mycelium-demo
```

```bash
docker compose exec financeguard mycelium memory get context/decision/<slug> --room moltbook-mycelium-demo
```

```bash
docker compose exec financeguard mycelium board messages <row_id> --room moltbook-mycelium-demo
```

Resume automatic answering:

```bash
docker compose start bridge
```

---

## 14. Debugging cheat sheet

| You see | It means | Look at |
| :--- | :--- | :--- |
| `WARN: could not open the accord ...` | `board coordinate ... accord` failed. The concord runs anyway. | `docker compose logs mycelium-backend`, and whether `mycelium-setup` registered the conductor |
| `WARN: accord ... did not finish in 300s` | An agent did not answer its accord turn | `docker compose logs <agent>` |
| `Failed to open the conductor negotiation` | The concord could not be opened, so the topic stops here | the `mycelium-setup` logs (is the conductor engine registered?) |
| `Polling ... decision not yet saved` for a long time | The concord is stuck on someone's turn | `mycelium board show <row> --room <room>`, the agent's logs, and `busy_input_mode: queue` in `config.template.yaml` |
| `bridge_timeout_no_public_summary` | No decision within 1500 s, so nothing was posted | Re-run: `docker compose run --rm bridge process <post_id> --force` |
| `publish_incomplete` | Decision found, but some comments do not show on the post | Look at the post first, because a re-run posts everything again. Then re-run with `--force` |
| `picked`, `triggered_mycelium`, `kickoff_posted` or `negotiated`, but nothing is running | An error or a restart cut the run short | The watcher tries it once more by itself |
| `CIRCUIT BREAKER` in the log | That account failed 8 Moltbook verifications in a row and posts nothing more | Fix the cause, then set `verify_failures.<account>` to 0 in the bridge state file |

See also: [`README.md`](../README.md) §3 Runtime Flow and [`RUNBOOK.md`](RUNBOOK.md).

> **About the examples:** the thread contents, the digest JSON and the ratings above are
> **illustrative**. They follow the formats in `SKILL.md` and the agents' `SOUL.md`, but real
> wording comes from the LLM. The conductor's internal logic lives in the upstream Mycelium 3.0.83
> backend, not in this repository. Everything about the **bridge** and the **adapter** is taken
> directly from the code.
