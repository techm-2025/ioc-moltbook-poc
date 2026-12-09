# Stage 2 — Track A: Moltbook corpus curator

Curates, normalizes, and ground-truth-annotates public threads into an immutable, Pydantic-validated corpus for using with Open telemetry in Stage 3 moltbook scope adapter

## Quickstart 

### 1. Install the package
Install the package `track-a-curator` from this directory in editable mode to import typed Pydantic v2 models (`HarvestedThread`, `CuratedThread`, `CorpusManifest`) directly in the Stage 3 adapter:

```bash
pip install -e .
```

### 2. Review the behavioral contract
Read [`CONTRACT.md`](./CONTRACT.md) before implementing the adapter to ensure exact adherence to session keys, topological turn ordering, `parent_id` linkage, and `ground_truth` exclusion rule

### 3. Parse curated & harvested threads

```python
from pathlib import Path
from track_a_curator.models import CorpusManifest, CuratedThread, HarvestedThread

# Quick adapter testing against raw harvested pool (data/02_harvested_raw/*.json):
# Use raw.root_post.post_id as session.id when testing uncurated files.
raw = HarvestedThread.model_validate_json(
    Path("data/02_harvested_raw/<post_id>.json").read_text(encoding="utf-8")
)

# Final frozen failure/healthy threads (data/04_curated_corpus/{failures|healthy}/*.json):
curated = CuratedThread.model_validate_json(
    Path("data/04_curated_corpus/failures/ta_fail_001.json").read_text(encoding="utf-8")
)

# Batch ingestion via master manifest (data/corpus_manifest.json):
manifest = CorpusManifest.model_validate_json(
    Path("data/corpus_manifest.json").read_text(encoding="utf-8")
)
for entry in manifest.entries:
    thread_path = Path("data") / entry.relative_path
    thread = CuratedThread.model_validate_json(thread_path.read_text(encoding="utf-8"))
```

---

## End-to-end curation pipeline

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







