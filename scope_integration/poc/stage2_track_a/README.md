# Stage 2 — Track A: Moltbook corpus curator

Curates, normalizes public threads for using with Open telemetry in Stage 3 moltbook scope adapter

## Quickstart 

a. Install the package in editable mode to import typed Pydantic v2 models (`HarvestedThread`, `CuratedThread`, `CorpusManifest`) directly:

```bash
pip install -e .

b. Check CONTRACT.md and utilize the above models while building the adapter

c. Use the schema available in data/02_harvested_raw/ (use root_post.post_id as session.id for now)


## Parsing threads

```python
from pathlib import Path
from track_a_curator.models import HarvestedThread

#adapter testing against harvested threads (data/02_harvested_raw/*.json):
raw = HarvestedThread.model_validate_json(
    Path("data/02_harvested_raw/<post_id>.json").read_text(encoding="utf-8")
)