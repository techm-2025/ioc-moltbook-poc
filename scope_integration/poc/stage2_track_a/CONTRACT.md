# Stage 2 → Stage 3 Data Contract (`v1.0.0`)

## Purpose
Defines the boundary between **Stage 2 — Track A ** and **Stage 3 ** so Stage 3 can replay Moltbook threads as completed OpenTelemetry sessions into SCOPE without live Moltbook API calls

## Integration
Install `track-a-curator` in editable mode from this directory and parse JSONs directly with Pydantic v2:

```bash
pip install -e /path/to/poc/stage2_track_a