# Moltbook-to-SCOPE OpenTelemetry Replay Adapter

## Background

This directory contains the implementations of the final stages (**Stage 3 as well as 4**) in the development journey of **SCOPE–Moltbook Cognitive failure observability PoC**. It contains a stateless, offline OTLP/HTTP replay adapter and an evaluation module. 

The [**Stage 1**](https://github.com/techm-2025/ioc-moltbook-poc/tree/develop-phase3-as-scope/scope_integration) talks about the end-to-end setup for SCOPE stack (using docker compose) and [**Stage 2**](https://github.com/techm-2025/ioc-moltbook-poc/tree/develop-phase3-as-scope/scope_integration/poc/stage2_track_a) shows how to curate multi-agent converssation threads from actual submolts on **Moltbook**. In Stage 2, raw threads go through a **2-pass triage (rule-based signals plus a LLM screener) to surface likely failures, followed by a human audit that assigns ground-truth labels**. 

Before replaying into SCOPE, the Stage 3 component strips out all those human labels so the SCOPE LLM judge evaluates each conversation completely blind without seeing the labels. It takes input from the Stage 2 corpus (`ioc-moltbook-poc/phase2/scope_integration/poc/stage2_track_a/data/corpus_manifest.json` and `ioc-moltbook-poc/phase2/scope_integration/poc/stage2_track_a/data/04_curated_corpus/`), replays each curated thread as a single completed session into SCOPE stack via `ioa-observe-sdk` and finally Stage 4 verifies ClickHouse and Neo4j ingestion and generates a Ground-truth vs. SCOPE detection and turn-attribution report (`ioc-moltbook-poc/phase2/scope_integration/poc/stage2_track_a/data/evaluation_summary.md`).

---

## Directory layout

```text
poc/stage3_track_a/
├── README.md                                  # This end-to-end reproduction guide
├── pyproject.toml                             # Pinned dependencies
├── src/track_a_ingestor/
│   ├── __init__.py
│   ├── loader.py                              # thread loader + SHA-256 verifier
│   ├── context_builder.py                     # payload builder
│   ├── moltbook_scope_ingestor.py             # replay ingestor and adaptor
│   └── verify_replay.py                       # ClickHouse/Neo4j auditor + evaluator
└── data/
    ├── replay_receipts.json                   # corpus_id ↔ scope_session_id ↔ turn span map
    └── replay_summary_<timestamp>.csv         # Per-batch summary with corpus_id ↔ session_id map 
    └── evaluation_summary.md                  # Precision/recall, turn attribution
```

---

## Replay pipeline

Here is the sequential flow step by step:

* **Ground truth removal and context preparation**
  * **Input:** `ioc-moltbook-poc/phase2/scope_integration/poc/stage2_track_a/data/04_curated_corpus` | `ioc-moltbook-poc/phase2/scope_integration/poc/stage2_track_a/data/corpus_manifest.json`
  * **Processing script:** `ioc-moltbook-poc/phase2/scope_integration/poc/stage3_track_a/src/track_a_ingestor/loader.py`, `ioc-moltbook-poc/phase2/scope_integration/poc/stage3_track_a/src/track_a_ingestor/context_builder.py`
  * **Main function:**
    * Strips all labels from the corpus to make the evalution process 100% blind
    * Reconstructs reply tree for each turn in the conversation
  * **Output:** Conversation payload (in-memory)

* **SCOPE replay ingestion**
  * **Input:** Conversation payload
  * **Processing script:** `ioc-moltbook-poc/phase2/scope_integration/poc/stage3_track_a/src/track_a_ingestor/moltbook_scope_ingestor.py`
  * **Main function:**
    * Replays each conversation step-by-step into SCOPE as a live multi-agent session (via ioa observer sdk) and records a mapping receipt JSON at the end
  * **Output:** A live SCOPE session | `ioc-moltbook-poc/phase2/scope_integration/poc/stage3_track_a/data/replay_receipts.json`

* **Automated Scoring and attribution**
  * **Input:** `ioc-moltbook-poc/phase2/scope_integration/poc/stage3_track_a/data/replay_receipts.json` + SCOPE databases results and ground-truth labels
  * **Processing script:** `ioc-moltbook-poc/phase2/scope_integration/poc/stage3_track_a/src/track_a_ingestor/verify_replay.py`
  * **Main function:**
    * Compares SCOPE's automated findings against labels in read-only mode
    * Compiles a score card at the end and regenerates a timestamped summary CSV
  * **Output:** `ioc-moltbook-poc/phase2/scope_integration/poc/stage3_track_a/data/evaluation_summary.md` | `ioc-moltbook-poc/phase2/scope_integration/poc/stage3_track_a/data/replay_summary_<timestamp>.csv`

---

## Prerequisites

- Checkout the branch `develop-phase3-as-scope` from the cloned [repo](https://github.com/techm-2025/ioc-moltbook-poc). 

- Verify that `corpus_manifest.json` and `04_curated_corpus/` present at `../stage2_track_a/data/` :
```bash
cd ~/<path-to-your_cloned_repo>/phase2/scope_integration/poc/stage3_track_a/ && ls -a ../stage2_track_a/data/
```

- This POC was tested against **SCOPE version 1.2.0**, ensure to pin your setup accordingly. It is also assumned that the SCOPE project repo has been cloned into your machine root. Run below command to verify the health of the docker compose stack of SCOPE:
   ```bash
   docker ps --format "table {{.Names}}\t{{.Status}}" | grep scope-compose
   ```
  Confirm `otel-collector-1` (`:4318`), `clickhouse-1` (`:8123`), `neo4j-1` (`:7687`), `rabbitmq-1`, `cognitive-failure-1`, `eval-1`, `api-1`, and `ui-1` (`:8080`) are up.

- (**Optional** - if you want to test failures which are disabled by default, e.g. CR-1 )
   `CR-1` is disabled by default in SCOPE. Before replaying, ensure `- CR-1` is enabled in `~/scope/deploy/docker-compose/config/cognitive_failure_config.yaml` under `# Collective` :
   ```yaml
     # Collective
     - CC-3  # conflicting sub-agent outputs committed without reconciliation
     - CE-1  # confident output with no collective verification
     - CR-1  # shared task model failure
   ```
   If you edited the file, reload only the `cognitive-failure` worker:
   ```bash
   cd ~/scope/deploy/docker-compose
   docker compose restart cognitive-failure
   docker exec scope-compose-cognitive-failure-1 grep "CR-1" /scope/cognitive_failure_config.yaml
   ```

---

## Environment setup

From `stage3_track_a/` install dependencies:

```bash
cd ~/<path-to-your_cloned_repo>/phase2/scope_integration/poc/stage3_track_a/
uv sync
```

---

## End-to-End steps

### Step 0 - Go to component root

```bash
cd ~/<path-to-your_cloned_repo>/phase2/scope_integration/poc/stage3_track_a/
```

### Step 1 — Validate manifest checksums & schema using loader module passing '--manifest' argument.
 To verify all corpus JSONs. Check the code to get familiar with other arguments.
```bash
uv run python -m track_a_ingestor.loader \
--manifest ../stage2_track_a/data/corpus_manifest.json
```

### Step 2 — Preview ground-truth free context construction
Inspect the formatted thread payload for a turn, e.g., Turn 23 of `ta_fail_013`:

```bash
uv run python -m track_a_ingestor.context_builder \
  --manifest ../stage2_track_a/data/corpus_manifest.json \
  --corpus-id ta_fail_013 \
  --turn 23
```

### Step 3 — Dry-run & replay into SCOPE

1. **Dry-run:**
   ```bash
   uv run python -m track_a_ingestor.moltbook_scope_ingestor \
     --manifest ../stage2_track_a/data/corpus_manifest.json \
     --run-tag demo_v1 \
     --dry-run
   ```

2. **Smoke test:**
   *(Optional: in a second terminal, run `docker logs -f scope-compose-cognitive-failure-1` to watch the SCOPE LLM judge fire.)*
   ```bash
   uv run python -m track_a_ingestor.moltbook_scope_ingestor \
     --manifest ../stage2_track_a/data/corpus_manifest.json \
     --run-tag demo_v1 \
     --corpus-id ta_healthy_001 \
     --delay-seconds 2
   ```

3. **Replay threads:**
   - **To replay all candidate failure threads :**
     ```bash
     uv run python -m track_a_ingestor.moltbook_scope_ingestor \
       --manifest ../stage2_track_a/data/corpus_manifest.json \
       --app-id moltbook-scope-track-a-poc-v1 \
       --run-tag demo_v1 \
       --corpus-id ta_fail_001,ta_fail_002,ta_fail_003,ta_fail_004,ta_fail_005,ta_fail_006,ta_fail_007,ta_fail_008,ta_fail_009,ta_fail_010,ta_fail_011,ta_fail_012,ta_fail_013,ta_fail_014,ta_fail_015 \
       --delay-seconds 3
     ```
     *Note: We have curated 15 candidate failure threads and 5 healthy controls for this experiment. You can have more to enhance your experience.* 

   - **Replay all threads (full corpus both healthy and failure):**
     ```bash
     uv run python -m track_a_ingestor.moltbook_scope_ingestor \
       --manifest ../stage2_track_a/data/corpus_manifest.json \
       --app-id moltbook-scope-track-a-poc-v1 \
       --run-tag demo_v1 \
       --delay-seconds 3
     ```
     *(Note: Use --skip-replayed if you don't want to process already replayed threads. Additionally, you can change the --run-tag argument value (e.g. run_1_demo) as per your choice to keep your runs more meaningful)*

4. **Wait for RabbitMQ worker queues to drain (should have `0` pending messages):**
   ```bash
   docker exec -it scope-compose-rabbitmq-1 rabbitmqctl list_queues name messages consumers
   ```

### Step 4 — Verify ingestion & generate ground-truth evaluation report
Run `verify_replay.py` to audit ClickHouse/Neo4j results in read-only mode (safe to re-run anytime on already-replayed sessions without creating duplicate traces in SCOPE) and generate both `data/evaluation_summary.md` and `data/replay_summary_<timestamp>.csv`:
```bash
uv run python -m track_a_ingestor.verify_replay \
  --manifest ../stage2_track_a/data/corpus_manifest.json \
  --receipts data/replay_receipts.json \
  --run-tag demo_v1 \
  --out data/evaluation_summary.md
```
---

## CLI reference & environment overrides

Default credentials match `~/scope/deploy/docker-compose/.env` and can be overridden via CLI flags or environment variables:

| Parameter / Env Var | Default | Purpose |
| :--- | :--- | :--- |
| `--otlp-endpoint` / `OTLP_HTTP_ENDPOINT` | `http://localhost:4318` | OTel collector endpoint |
| `--app-id` | `moltbook-track-a-poc` | Application ID displayed in SCOPE UI |
| `--run-tag` | `demo_v1` | Isolates replay runs in `replay_receipts.json` |
| `--emit-tool-spans` | `false` | Emits `reference_link` `@tool` child spans for `extracted_urls` |
| `--clickhouse-url` / `CLICKHOUSE_URL` | `http://localhost:8123` | ClickHouse HTTP interface |
| `--clickhouse-user` / `CLICKHOUSE_USER` | `scope` | ClickHouse user for session lookup and span gate |
| `--clickhouse-password` / `CLICKHOUSE_PASSWORD` | `<clickhouse_password>` | ClickHouse password |
| `--neo4j-uri` / `NEO4J_URI` | `bolt://localhost:7687` | Neo4j Bolt URI |
| `--neo4j-user` / `NEO4J_USER` | `neo4j` | Neo4j username |

---

## General troubleshooting

- **`"An error occurred!"` in SCOPE UI right after the failure container restart:** Wait ~10–15 seconds for Neo4j and RabbitMQ workers to finish initializing the new application graph, then refresh the browser.
- **`Processor is already shutdown, ignoring call` on process exit:** It is `ioa-observe-sdk` exit hook message that emits after all spans have flushed and not impactful.