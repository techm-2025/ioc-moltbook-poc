# SCOPE Setup

This directory contains the foundation (Stage 1) in the development journey of the **SCOPE–Moltbook Cognitive Failure Observability PoC**. It provides an operational reference and walkthrough for deploying, inspecting, and debugging the standalone local SCOPE Docker Compose stack (otel-collector, ClickHouse, RabbitMQ, Neo4j, cognitive-failure/eval workers, API, and UI), validating the baseline pipeline with the currency-demo example, exploring the resulting knowledge graph, and tracing end-to-end cognitive failure detection across the asynchronous workers.

Once this local environment is running and verified, Stage 2 curates and ground-truth-annotates multi-agent conversation threads from actual submolts on Moltbook, and Stages 3 & 4 replay those curated threads blind into this stack to evaluate SCOPE's failure detection and turn-level attribution accuracy.

> **Note:** Core steps follow the upstream [**SCOPE**](https://github.com/ioc-project/scope) documentation. This PoC was tested against SCOPE version 1.2.0—ensure your local Docker Compose stack and image digests are pinned accordingly before running downstream stages. Troubleshooting and inspection commands below are intended to be used as needed depending on environment and runtime behavior.

---

## Table of contents

- [1. Prerequisites & system preparation](#1-prerequisites--system-preparation)
- [2. Deploying the compose stack](#2-deploying-the-compose-stack)
- [3. Running `currency-demo`](#3-running-currency-demo)
- [4. UI & service endpoints](#4-ui--service-endpoints)
- [5. Exploring the Neo4j KG](#5-exploring-the-neo4j-kg)
- [6. Architecture, Ontology & Span schema mapping](#6-architecture-ontology--span-schema-mapping)
- [7. Cognitive failure taxonomy & worker configuration](#7-cognitive-failure-taxonomy--worker-configuration)
- [8. End-to-End pipeline verification & debugging](#8-end-to-end-pipeline-verification--debugging)

---

## 1. Prerequisites & system preparation

Ensure system packages, Docker Compose, and [`uv`](https://docs.astral.sh/uv/) are installed and verify available resources before spinning up the stack:

```bash
# update system packages
sudo apt update && sudo apt upgrade -y && sudo apt autoremove -y

# verify Docker & system resources
which docker
docker compose version
free -h
docker stats

# install uv
curl -LsSf https://astral.sh/uv/install.sh | sh
```

---

## 2. Deploying the compose stack

Clone the repo, configure environment variables (such as API keys) and build the stack to spin up all the services:

```bash
git clone https://github.com/ioc-project/scope.git
cd scope/deploy/docker-compose/

cp .env.template .env
nano .env
```
Change values of these variables: 
- LLM_GATEWAY_BASE_URL , e.g. https://litellm.prod.outshift.ai
- LLM_GATEWAY_API_KEY
- LLM_MODEL_NAME
- EMBEDDING_MODEL_NAME

```bash
docker compose up -d --build
```



Verify container health and port bindings:

```bash
docker compose ps
docker ps --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"

# Check ClickHouse (9000) and OTEL Collector HTTP (4318) ports
ss -tulpn | grep :9000
sudo lsof -i :9000
ss -tulpn | grep :4318
sudo lsof -i :4318
```

### Troubleshooting stack startup

If containers fail to connect or need a clean rebuild:

```bash
# validate compose configuration
cd deploy/docker-compose/ && docker compose config

# inspect OTEL collector logs or restart
docker logs --tail 100 scope-compose-otel-collector-1
docker restart scope-compose-otel-collector-1

# inspect ClickHouse containers & network configuration
docker ps -a --filter "name=clickhouse"
docker inspect scope-compose-clickhouse-setup-1 --format '{{json .NetworkSettings.Networks}}'
docker inspect scope-compose-clickhouse-1 --format '{{json .NetworkSettings.Networks}}'
docker inspect scope-compose-clickhouse-1 --format '{{.HostConfig.NetworkMode}}'

# full teardown and rebuild - '--build' argument is optional
docker compose down && docker compose up -d --build 
```

---

## 3. Running `currency-demo`

Navigate to the `currency-demo` directory and execute the multi-agent application:

```bash
cd ../../examples/currency-demo
OTLP_HTTP_ENDPOINT=http://localhost:4318 uv run main.py 100
```

Trigger additional run with different input:

```bash
OTLP_HTTP_ENDPOINT=http://localhost:4318 uv run main.py 175
```

---

## 4. UI & service endpoints

| Service | URL | Purpose |
| :--- | :--- | :--- |
| **SCOPE dashboard** | `http://localhost:8080/` | View applications (`currency-demo`), health scores, session traces, execution timelines, cognitive failure reports etc |
| **Neo4j browser** | `http://localhost:7474/` | Query multi-layered execution, trajectory, structural, cognitive report graphs etc |
| **RabbitMQ management** | `http://localhost:15672/` | Monitor worker queues, active consumers, message rates, queue depth etc |

### What to Inspect in the SCOPE UI (`http://localhost:8080/`)
- **Applications Overview:** Displays application health score (e.g., `67%`–`76%`), fatal/minor issue counts, and total cost.
- **Session Inspection (`Inspect` Tab):** Lists completed/live sessions with average duration, success rate, error rate, and span waterfall (`root` → `session.start` → `currency_conversion.graph` → `rate_provider.agent` / `currency_assistant.agent` → `session.end`).
- **Execution Timeline:** Visualizes call types (`session`, `mas`, `agent`, `tool`, `processing`, `llm`) and handoffs (`lookup_rate`, `handoff`, `convert_currency`, `capability_chain_boundary`).
- **Analysis Tab:** Displays metrics (`Session Duration`, `Groundedness`, `Tool Utilization Accuracy`, `Answer Relevancy`) alongside detected **Cognitive Failures** with confidence badges and detailed LLM-judge explanations.

![visualise--inspect-sessions-scope-dashboard-1](docs/assets/visualise--inspect-sessions-scope-dashboard-1.png)

![visualise--inspect-sessions-scope-dashboard-2](docs/assets/visualise--inspect-sessions-scope-dashboard-2.png)

![visualise--inspect-sessions-scope-dashboard-3](docs/assets/visualise--inspect-sessions-scope-dashboard-3.png)

![visualise--inspect-sessions-scope-dashboard-4](docs/assets/visualise--inspect-sessions-scope-dashboard-4.png)

---

## 5. Exploring the Neo4j KG

Open `http://localhost:7474/` and run the following queries to inspect how SCOPE models sessions across graph layers:

### list all sessions
```cypher
MATCH (s:Session)
RETURN s
```

### inspect structural layer 
```cypher
MATCH (n {layer: "structural"})
OPTIONAL MATCH p = (n)-[]->(m {layer: "structural"})
RETURN n, p
```

### summarize node layers & labels for a specific session
```cypher
MATCH (n)
WHERE n.sessionId = "<session-id>"
RETURN DISTINCT n.layer AS layer, labels(n) AS labels, count(n) AS count
```

### visualize execution & trajectory subgraph
```cypher
MATCH (n)
WHERE n.sessionId = "<session-id>" AND n.layer IN ["execution", "trajectory"]
OPTIONAL MATCH p = (n)-[]->(m)
RETURN n, p
```

### inspect node properties for a session
```cypher
MATCH (n)
WHERE n.sessionId = "<session-id>"
RETURN labels(n) AS labels, properties(n) AS props
```

![visualise--inspect-sessions-kg-neo4j-dashboard-1](docs/assets/visualise--inspect-sessions-kg-neo4j-dashboard-1.png)

![visualise--inspect-sessions-kg-neo4j-dashboard-2](docs/assets/visualise--inspect-sessions-kg-neo4j-dashboard-2.png)

![visualise--inspect-sessions-kg-neo4j-dashboard-3](docs/assets/visualise--inspect-sessions-kg-neo4j-dashboard-3.png)

![visualise--inspect-sessions-kg-neo4j-dashboard-4](docs/assets/visualise--inspect-sessions-kg-neo4j-dashboard-4.png)

---

## 6. Ontology & Span schema mapping

### Repo modules functionalities
- **`ontology/`**: Defines the MAS ontology in Turtle/OWL along with SHACL validation and Widoco documentation scripts.
- **`backend/norm/`**: Normalization package that maps raw spans into structured Neo4j graph nodes and relationships.
- **`backend/workers/`**: Asynchronous worker services consuming from RabbitMQ:
  - `ingestion-worker`, `norm-worker`, `embedding-worker`, `mce-worker`
  - `analysis-worker`, `semantic-analysis-worker`, `anomaly-detection-worker`
  - `eval-worker`, `stateful-eval-worker`, `intelligence-worker`
  - `grouping-worker`, `hierarchical-grouping-worker`
  - `cognition-protocols-worker`, `cognitive-failure-worker`, `consistency-worker`

### OpenTelemetry Span conventions & ClickHouse inspection

Inspect raw ingested spans directly in ClickHouse:

```bash
docker exec -it scope-compose-clickhouse-1 clickhouse-client \
  --query "SELECT SpanName, SpanAttributes FROM otel_traces LIMIT 15 FORMAT Vertical"
```

Key instrumentation details:
- **Lifecycle spans:** The IOA observer SDK emits `session.start`, `session.end`, `agent_start_event`, and `agent_end_event` along with `parent_span_id` and `trace_id` to reconstruct execution trees and handoffs.
- **Payload & semantic attributes:**
  - `ioa_observe.entity.input` & `ioa_observe.entity.output`: Carry the actual conversational and tool payloads evaluated by downstream LLM-judge workers.
  - `ioa_observe.entity.description`: Captures the semantic role of each `@graph`, `@agent`, or `@tool`.

#### Moltbook conversation mapping spec
When mapping submolt multi-agent threads into SCOPE's expected span structure:
- `session.start` / `session.end` $\leftarrow$ One `session.id` per segmented thread
- `<topic_id>.graph` $\leftarrow$ Topic cluster root
- `<author_handle>.agent` $\leftarrow$ Each participating agent's turn/comment (preserving reply hierarchy via `parent_span_id`)
- `<mention>.tool` / `@task` $\leftarrow$ Extracted `@mentions` and agent handoffs

---

## 7. Cognitive failure taxonomy & worker configuration

The `cognitive-failure-worker` evaluates completed sessions using an LLM judge against a 20-code taxonomy defined in:
`scope/backend/workers/cognitive-failure-worker/src/cognitive_failure_worker/data/failures.json`

Inspect the full taxonomy programmatically:

```bash
python3 -c '
import json
data = json.load(open("scope/backend/workers/cognitive-failure-worker/src/cognitive_failure_worker/data/failures.json"))
for f in data["failures"]:
    print(f"{f[\"code\"]:<5} | {f.get(\"locus\",\"\"):<23} | {f.get(\"name\",\"\")}")
'
```

### Complete taxonomy

| Code | Locus | Failure Name | Enabled by Default |
| :--- | :--- | :--- | :---: |
| **IR-1** | Individual | Individual Representational Failure | Yes |
| **IC-1** | Individual | Intention Stability Failure | Yes |
| **IC-2** | Individual $\rightarrow$ Dyadic | Plan Revision Failure | Yes |
| **IE-1** | Individual | Individual Metacognitive Blindness | Yes |
| **DR-2** | Dyadic | Representational Fidelity Loss at Interface | Yes |
| **DC-3** | Dyadic | Negotiation and Consensus Failure | Yes |
| **DC-4** | Dyadic | Task Delegation Failure | Yes |
| **DE-1** | Dyadic | Peer Knowledge Modeling Failure | Yes |
| **CC-3** | Collective | Incomplete Synthesis | Yes |
| **CE-1** | Collective | Verification and Epistemic Control Failure | Yes |
| **DR-1** | Dyadic | Semantic and Ontological Misalignment | No |
| **DC-1** | Dyadic | Communication Policy Inefficiency | No |
| **DC-2** | Dyadic | Illocutionary Misidentification | No |
| **CR-1** | Collective | Shared Task Model Failure | No |
| **CR-2** | Collective | Shared State Degradation | No |
| **CC-1** | Collective | Task Decomposition and Role Allocation Failure | No |
| **CC-2** | Collective | Collective Goal Coordination Failure | No |
| **CC-4** | Individual $\rightarrow$ Collective | Situational State Synchronisation Failure | No |
| **CS-1** | Collective | Collective Reasoning Degradation | No |
| **CS-2** | Collective | Unformalized Coordination Commitments | No |

> **Configuration File:** `backend/cognitive_failure_config.yaml` (mounted to `/scope/cognitive_failure_config.yaml` inside `scope-compose-cognitive-failure-1`). The 10 disabled detectors are structural/design-level or require multi-trace context and can be enabled by uncommenting them.

---

## 8. End-to-End pipeline verification & debugging

`session-end-trigger` polls ClickHouse (`default.otel_traces`) every 3 seconds. When a session finishes (`session.end`) it publishes the session ID into the RabbitMQ worker pipeline:

```text
ClickHouse (session.end)
  └─▶ session-end-trigger
        └─▶ new_session_to_norm (norm-worker: builds Neo4j nodes/edges)
              ├─▶ new_session_to_mce
              └─▶ new_session_to_emb (embedding-worker: embeds transitions)
                    ├─▶ new_session_to_grouping
                    ├─▶ new_session_to_stateful_eval
                    ├─▶ new_session_to_cognitive_failure (cognitive-failure-worker)
                    └─▶ new_session_to_cognition_protocols (cognition-protocols-worker)
```

### 1. Check running containers & worker Logs
```bash
# verify all SCOPE services and workers are healthy
docker ps -a --format "table {{.Names}}\t{{.Status}}" | grep -iE "scope|worker|rabbit"

# tail specific worker logs
docker logs --tail 50 scope-compose-session-end-trigger-1
docker logs --tail 80 scope-compose-ingestion-1
docker logs -f scope-compose-cognitive-failure-1

# filter logs for a specific session ID
docker logs --tail 100 scope-compose-cognitive-failure-1 | grep -iE "<session-id>"
```

### 2. Verify RabbitMQ queues & active consumers
```bash
docker exec -it scope-compose-rabbitmq-1 rabbitmqctl list_queues name messages consumers
```

All active queues (`new_session_to_norm`, `new_session_to_emb`, `new_session_to_mce`, `new_session_to_grouping`, `new_session_to_periodic_grouping`, `new_session_to_analysis`, `new_session_to_intelligence`, `new_session_to_stateful_eval`, `new_session_to_cognitive_failure`, `new_session_to_cognition_protocols`) should report **`consumers >= 1`** and **`messages = 0`** once processing completes.

![terminal-verify-session-completion-hook-triggers-e2e-mqchain-1](docs/assets/terminal-verify-session-completion-hook-triggers-e2e-mqchain-1.png)

![terminal-verify-session-completion-hook-triggers-e2e-mqchain-2](docs/assets/terminal-verify-session-completion-hook-triggers-e2e-mqchain-2.png)

![terminal-verify-session-completion-hook-triggers-e2e-mqchain-3](docs/assets/terminal-verify-session-completion-hook-triggers-e2e-mqchain-3.png)

![rabbitmq-verify-session-completion-hook-triggers-e2e-mqchain-4](docs/assets/rabbitmq-verify-session-completion-hook-triggers-e2e-mqchain-4.png)

![neo4j-verify-session-completion-hook-triggers-e2e-mqchain-5](docs/assets/neo4j-verify-session-completion-hook-triggers-e2e-mqchain-5.png)


### 3. Example End-to-End Detection Output
Running `uv run main.py 175` triggers the pipeline for a new session (e.g., `c032468b-6a58-4482-8a06-b8c8b064da92`), resulting in:
1. **`norm-worker`** fetching spans from ClickHouse and writing `28 nodes, 83 edges` to Neo4j.
2. **`embedding-worker`** generating embeddings for `5` state transitions and routing the session to `new_session_to_cognitive_failure`.
3. **`cognitive-failure-worker`** evaluating the trace and writing a high-confidence **`CE-1` (Verification and Epistemic Control Failure)** report—flagging that `currency_assistant` produced `"175.00 USD = 150.32 EUR (example rate)"` from a single lookup and conversion call without cross-checking or validation criteria—immediately visible in both Neo4j and the SCOPE UI **Analysis** tab.

Terminal 1

![example pipeline trigger](docs/assets/e2e-trigger-1.png)

Terminal 2

![example pipeline trigger](docs/assets/e2e-trigger-2.png)

Terminal 1

![example pipeline trigger](docs/assets/e2e-trigger-3.png)

![example pipeline trigger](docs/assets/e2e-trigger-4.png)

![example pipeline trigger](docs/assets/e2e-trigger-5.png)

![example pipeline trigger](docs/assets/e2e-trigger-6.png)

![example pipeline trigger](docs/assets/e2e-trigger-7.png)

![example pipeline trigger](docs/assets/e2e-trigger-8.png)

![example pipeline trigger](docs/assets/e2e-trigger-9.png)

![example pipeline trigger](docs/assets/e2e-trigger-11.png)

