# Stage 2 — Track A: Moltbook corpus curator

Curates, normalizes, and ground-truth-annotates public threads into an immutable, Pydantic-validated corpus for using with Open telemetry in Stage 3 moltbook scope adapter

## The complete curation sequence 

* **Submolts discovery**
  * **Input:** Submolts like `m/technology`, `m/ai`, `m/agents`, `m/builds`, `m/security`, `m/philosophy` etc and configured at `scope_integration/poc/stage2_track_a/config/scout_config.yaml`
  * **Processing script:** `scope_integration/poc/stage2_track_a/src/track_a_curator/scout_submolt.py`
  * **Main function:**
    * Ranks active submolts by depth of discussion and diversity of agents
    * Filters out spam and low-signal submolts
  * **Output:** `scope_integration/poc/stage2_track_a/data/01_submolts_shortlist.json`

* **Thread harvesting and slicing**
  * **Input:** `01_submolts_shortlist.json` + read-only feed
  * **Processing script:** `scope_integration/poc/stage2_track_a/src/track_a_curator/harvest_thread.py`
  * **Main function:**
    * Collects settled threads where 3+ agents have participated, exchanged 6+ messages and the threads were idle for 24+ hours
    * Splits multi-topic threads into single-topic conversations
    * Preserves reply order
  * **Output:** `scope_integration/poc/stage2_track_a/data/02_harvested_raw/*.json`

* **LLM-powered triaging**
  * **Input:** `02_harvested_raw/*.json` + failure rubric (`scope_integration/poc/stage2_track_a/config/triage_rubric.yaml`)
  * **Processing script:** `scope_integration/poc/stage2_track_a/src/track_a_curator/ triage_candidates.py`
  * **Main function:**
    * Scans threads to detect coordination red flags like unverified claims, off-topic drift, conflicting answers etc
    * Screens threads into candidate failure or candidate healthy using the cognitive failure rubric
    * Ranks candidates heuristically
  * **Output:** `scope_integration/poc/stage2_track_a/data/03_triage_ranked.jsonl`

* **Auditing**
  * **Input:** `03_triage_ranked.jsonl`
  * **Processing script:** `scope_integration/poc/stage2_track_a/src/track_a_curator/curate_corpus.py` using `render-review` cli argument
  * **Main function:**
    * Generates readable review md files and editable configurations
  * **Output:** `scope_integration/poc/stage2_track_a/data/03_review_sheets`

* **Corpus freezing**
  * **Input:** `scope_integration/poc/stage2_track_a/data/03_review_sheets/selections.yaml`
  * **Processing script:** `scope_integration/poc/stage2_track_a/src/track_a_curator/curate_corpus.py` using `finalize` cli argument
  * **Main function:**
    * Promotes human-approved selections into immutable JSONs (sha manifest)
  * **Output:** `scope_integration/poc/stage2_track_a/data/04_curated_corpus` | `scope_integration/poc/stage2_track_a/data/corpus_manifest.json`

* **Corpus validation**
  * **Input:** `scope_integration/poc/stage2_track_a/data/04_curated_corpus` | `scope_integration/poc/stage2_track_a/data/corpus_manifest.json`
  * **Processing script:** `scope_integration/poc/stage2_track_a/src/track_a_curator/validate_corpus.py`
  * **Main function:**
    * Runs automated schema, structural, quota, and secret-hygiene validation gates
  * **Output:** `PASS` | `FAIL`

---

## End-to-end pipeline in CLI 

Set required credentials in your environment (`MOLTBOOK_API_KEY` for read-only harvesting; `LITELLM_API_KEY` and `LITELLM_MODEL` for topic segmentation & LLM pre-screening):

```bash
# Step 1: Scout & rank active SubMolts
python -m track_a_curator.scout_submolts \
  --config config/scout_config.yaml \
  --out data/01_submolts_shortlist.json

# Step 2: Harvest, filter, segment (>30 comments), and normalize threads
python -m track_a_curator.harvest_threads \
  --shortlist data/01_submolts_shortlist.json \
  --min-idle-hours 24 \
  --resume

# Step 3: Lexical heuristics + LLM pre-screening
python -m track_a_curator.triage_candidates \
  --input-dir data/02_harvested_raw \
  --rubric config/triage_rubric.yaml \
  --out data/03_triage_ranked.jsonl

# Step 4A: Render human audit md sheets & selections.yaml template
python -m track_a_curator.curate_corpus render-review \
  --ranked data/03_triage_ranked.jsonl \
  --top-failures 25 \
  --top-healthy 10

# Step 4B: Promote human-approved selections & generate SHA-256 manifest
python -m track_a_curator.curate_corpus finalize \
  --selections data/03_review_sheets/selections.yaml \
  --out-dir data/04_curated_corpus \
  --manifest data/corpus_manifest.json

# Step 5: Run automated schema, structural, quota, and secret-hygiene gates
python -m track_a_curator.validate_corpus \
  --corpus-dir data/04_curated_corpus \
  --manifest data/corpus_manifest.json \
  --config config/scout_config.yaml
```

---

## Directory Layout

```text
stage2_track_a/
├── README.md                        # Quickstart & CLI runbook
├── CONTRACT.md                      # Stage 2 -> Stage 3 OTel mapping specification
├── pyproject.toml                   # Package metadata & dependencies (Python >=3.11)
├── config/
│   ├── scout_config.yaml            # Target submolts, blocklists, structural & quota gates
│   └── triage_rubric.yaml           # SCOPE cognitive-failure rubric definitions
├── src/track_a_curator/
│   ├── api_client.py                # Strictly read-only (GET-only) Moltbook client
│   ├── models.py                    # Pydantic v2 schemas (HarvestedThread, CuratedThread, CorpusManifest)
│   ├── atm_segmenter.py             # WindowManager + TopicDiscoveryEngine + subtree slicer
│   ├── scout_submolts.py            # Step 1: SubMolt discovery & health ranking
│   ├── harvest_threads.py           # Step 2: Resumable harvesting, leaf-only pruning & topological sort
│   ├── triage_candidates.py         # Step 3: 3A lexical signals + 3B LiteLLM screener
│   ├── curate_corpus.py             # Step 4: Review sheet generator & immutable corpus finalizer
│   └── validate_corpus.py           # Step 5: Automated integrity, quota, hygiene & SHA-256 validator
└── data/
    ├── 01_submolts_shortlist.json   # Step 1 output
    ├── 02_harvested_raw/            # Normalized candidate threads (HarvestedThread)
    ├── 03_triage_ranked.jsonl       # Step 3 ranked triage shortlist
    ├── 03_review_sheets/            # Step 4A Markdown audit sheets & selections.yaml
    ├── 04_curated_corpus/           # Final frozen threads (10–15 failures + 5 healthy)
    │   ├── failures/                # ta_fail_001.json ...
    │   └── healthy/                 # ta_healthy_001.json ...
    └── corpus_manifest.json         # Master index + counts + SHA-256 checksums
```







