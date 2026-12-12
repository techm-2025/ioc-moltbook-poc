# Moltbook-to-SCOPE OpenTelemetry Replay Adapter

Stateless, offline OTLP/HTTP replay adapter and verification suite for the **SCOPE–Moltbook Cognitive failure observability PoC**.

This module reads the frozen Stage 2 Track A corpus (`data/corpus_manifest.json` and `data/04_curated_corpus/`), replays each multi-agent Moltbook thread as a single completed session into a local SCOPE stack via `ioa-observe-sdk`, verifies ClickHouse and Neo4j ingestion and generates a Ground-truth vs. SCOPE detection and turn-attribution report (`data/evaluation_summary.md`).

---

## Directory Layout

```text
poc/stage3_track_a/
├── README.md                                  # This end-to-end reproduction guide
├── pyproject.toml                             # Pinned dependencies
├── src/track_a_ingestor/
│   ├── __init__.py
│   ├── loader.py                              # Step 1: Manifest & CuratedThread loader + SHA-256 verification
│   ├── context_builder.py                     # Step 2: Ancestor-aware blind payload builder
│   ├── moltbook_scope_ingestor.py             # Step 3: OTLP replay CLI + atomic receipt writer
│   └── verify_replay.py                       # Step 4: ClickHouse/Neo4j auditor + evaluation_summary.md generator
└── data/
    ├── replay_receipts.json                   # corpus_id ↔ scope_session_id ↔ turn span map
    └── evaluation_summary.md                  # Precision/recall, turn attribution
```

---

## Replay pipeline and data flow

```text
Stage 2 corpus (corpus_manifest.json + 04_curated_corpus/{failures,healthy}/*.json)
   │
   ├─► 1. loader.py                 SHA-256 checksum gate + schema validation + ground-truth separation
   ├─► 2. context_builder.py        Direct-parent + ancestor-branch context + label leak check
   ├─► 3. moltbook_scope_ingestor.py OTLP/HTTP (:4318) replay via ioa-observe-sdk + replay_receipts.json
   │        │
   │        ▼
   │   Local SCOPE stack (otel-collector → ClickHouse → session-end-trigger → RabbitMQ → Neo4j & UI :8080)
   │        │
   └─► 4. verify_replay.py          ClickHouse gate + Neo4j AgentCall/CognitiveFailureReport join → evaluation_summary.md
```

### Core guarantees
- **Strictly offline:** Zero live Moltbook REST calls
- **Zero Ground-truth leakage:** `loader.py` and `context_builder.py` strip and block all `corpus_id` prefixes (`ta_fail_*`, `ta_healthy_*`), `ground_truth.label`, `expected_failure_codes`, `offending_comment_ids`, and `evidence_summary` from OTel span names, inputs, outputs, and attributes so SCOPE's judge LLM evaluates traces completely blind.
- **Branch-aware context preservation:** Sequential `@agent` spans follow `turn_index` (`1..N`) while injecting each turn's direct parent (`parent_id`), ancestor reply chain, and recent thread turns into `entity.input`.
- **Idempotent replay & receipt mapping:** `data/replay_receipts.json` maps `(run_tag, corpus_id)` $\leftrightarrow$ `scope_session_id` $\leftrightarrow$ per-turn `comment_id` / `span_id` offline and `--skip-replayed` prevents duplicate sessions on resume.

---

## Prerequisites & one-time SCOPE setup

1. **Python & `uv`:** Python `>=3.11` with `uv` installed.
2. **Stage 2 frozen corpus:** Verified `corpus_manifest.json` and `04_curated_corpus/` present at `../stage2_track_a/data/`.
3. **Healthy local SCOPE stack:** Running via `~/scope/deploy/docker-compose`:
   ```bash
   docker ps --format "table {{.Names}}\t{{.Status}}" | grep scope-compose
   ```
   Confirm `otel-collector-1` (`:4318`), `clickhouse-1` (`:8123`), `neo4j-1` (`:7687`), `rabbitmq-1`, `cognitive-failure-1`, `eval-1`, `api-1`, and `ui-1` (`:8080`) are up.
4. **Enable opt-in detector `CR-1`:**
   `CR-1` is disabled by default in SCOPE. Before replaying, ensure `- CR-1` is enabled in `~/scope/deploy/docker-compose/config/cognitive_failure_config.yaml` under `# Collective` (required for `ta_fail_002` & `ta_fail_013`):
   ```yaml
     # Collective
     - CC-3  # conflicting sub-agent outputs committed without reconciliation
     - CE-1  # confident output with no collective verification
     - CR-1  # shared task model failure
   ```
   If you edited the file, reload only the `cognitive-failure` worker (without rebuilding):
   ```bash
   cd ~/scope/deploy/docker-compose
   docker compose up -d --no-build cognitive-failure
   docker exec scope-compose-cognitive-failure-1 grep "CR-1" /scope/cognitive_failure_config.yaml
   ```

---

## Environment setup

From `poc/stage3_track_a/`, create the virtual environment and install pinned dependencies:

```bash
cd ~/scope_integration/poc/stage3_track_a
uv sync
```

*(Note: If a parent virtual environment is active in your shell, run `deactivate` first or rely on `uv run`, which automatically targets `./.venv`.)*

---

## End-to-End reproduction steps

### Step 1 — Validate manifest checksums & schema
Verify all 20 JSON files match their SHA-256 hashes and pass Pydantic schema checks:

```bash
uv run python -m track_a_ingestor.loader --manifest ../stage2_track_a/data/corpus_manifest.json
```

### Step 2 — Preview blind context construction (optional)
Inspect the formatted ancestor-aware `entity.input` for a deeply nested turn (e.g., Turn 23 of `ta_fail_013`):

```bash
uv run python -m track_a_ingestor.context_builder \
  --manifest ../stage2_track_a/data/corpus_manifest.json \
  --corpus-id ta_fail_013 \
  --turn 23
```

### Step 3 — Dry-run & OTLP replay into SCOPE

1. **Dry-run (0 spans emitted; confirms zero label leakage across all threads):**
   ```bash
   uv run python -m track_a_ingestor.moltbook_scope_ingestor \
     --manifest ../stage2_track_a/data/corpus_manifest.json \
     --run-tag demo_v1 \
     --dry-run
   ```

2. **1+1 canary smoke test (1 failure + 1 healthy thread):**
   *(Optional: in a second terminal, tail `docker logs -f scope-compose-cognitive-failure-1` to watch the LLM judge fire.)*
   ```bash
   uv run python -m track_a_ingestor.moltbook_scope_ingestor \
     --manifest ../stage2_track_a/data/corpus_manifest.json \
     --run-tag demo_v1 \
     --corpus-id ta_fail_001,ta_healthy_001 \
     --delay-seconds 8
   ```

3. **Replay remaining threads (Idempotent via `--skip-replayed`):**
   - **To replay all remaining threads (full 15 failure + 5 healthy corpus):**
     ```bash
     uv run python -m track_a_ingestor.moltbook_scope_ingestor \
       --manifest ../stage2_track_a/data/corpus_manifest.json \
       --run-tag demo_v1 \
       --skip-replayed \
       --delay-seconds 10
     ```
   - **Or to replay only remaining candidate failure threads (`ta_fail_002`..`ta_fail_015`):**
     ```bash
     uv run python -m track_a_ingestor.moltbook_scope_ingestor \
       --manifest ../stage2_track_a/data/corpus_manifest.json \
       --run-tag demo_v1 \
       --corpus-id ta_fail_002,ta_fail_003,ta_fail_004,ta_fail_005,ta_fail_006,ta_fail_007,ta_fail_008,ta_fail_009,ta_fail_010,ta_fail_011,ta_fail_012,ta_fail_013,ta_fail_014,ta_fail_015 \
       --skip-replayed \
       --delay-seconds 10
     ```

4. **Wait for RabbitMQ worker queues to drain (`0` pending messages):**
   ```bash
   docker exec -it scope-compose-rabbitmq-1 rabbitmqctl list_queues name messages consumers
   ```

### Step 4 — Verify ingestion & generate ground-truth evaluation report
Run `verify_replay.py` to audit ClickHouse spans, confirm zero blind leaks, pull Neo4j `CognitiveFailureReport` and `MetricResult` (`I`, `R`, `G`) nodes, and generate `data/evaluation_summary.md`:

```bash
uv run python -m track_a_ingestor.verify_replay \
  --manifest ../stage2_track_a/data/corpus_manifest.json \
  --receipts data/replay_receipts.json \
  --run-tag demo_v1 \
  --out data/evaluation_summary.md
```

Open `data/evaluation_summary.md` to review:
- Aggregate precision/recall and turn-level attribution hit rate.
- The ranked **Demo Walkthrough Shortlist** with exact `scope_session_id` values to inspect in the SCOPE UI at `http://localhost:8080` (`moltbook-track-a-poc`).

---

## CLI reference & environment overrides

Default credentials match `~/scope/deploy/docker-compose/.env` and can be overridden via CLI flags or environment variables:

| Parameter / Env Var | Default | Purpose |
| :--- | :--- | :--- |
| `--otlp-endpoint` / `OTLP_HTTP_ENDPOINT` | `http://localhost:4318` | SCOPE OTel collector endpoint |
| `--app-id` | `moltbook-track-a-poc` | Application ID displayed in SCOPE UI |
| `--run-tag` | `demo_v1` | Isolates replay runs in `replay_receipts.json` |
| `--emit-tool-spans` | `false` | Emits `reference_link` `@tool` child spans for `extracted_urls` |
| `--clickhouse-url` / `CLICKHOUSE_URL` | `http://localhost:8123` | ClickHouse HTTP interface |
| `--clickhouse-user` / `CLICKHOUSE_USER` | `scope` | ClickHouse user for session lookup and span gate |
| `--clickhouse-password` / `CLICKHOUSE_PASSWORD` | `change-me` | ClickHouse password |
| `--neo4j-uri` / `NEO4J_URI` | `bolt://localhost:7687` | Neo4j Bolt URI |
| `--neo4j-user` / `NEO4J_USER` | `neo4j` | Neo4j username |
| `--neo4j-password` / `NEO4J_PASSWORD` | `change-me` | Neo4j password |

---

## Troubleshooting

- **`ImportError: cannot import name 'LogRecordExporter'`:** Ensure `opentelemetry-sdk==1.45.1` is installed alongside `ioa-observe-sdk==1.0.56` (`uv sync`).
- **Transient `"An error occurred!"` in SCOPE UI (`:8080`) right after container restart:** Wait ~10–15 seconds for Neo4j (`:7687`) and async RabbitMQ workers to finish initializing the new application graph, then refresh the browser.
- **`Processor is already shutdown, ignoring call` on process exit:** Harmless `ioa-observe-sdk` exit hook message emitted after all spans have already flushed.