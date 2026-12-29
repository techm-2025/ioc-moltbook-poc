#!/usr/bin/env bash
# Score SCOPE's verdicts on Amlan's corpus threads sent through this stack (scripts/ingest_post.sh --corpus)
# with his own scorer, phase2/scope_integration/poc/stage3_track_a verify_replay.py, unchanged: TP/FP/TN/FN per thread,
# whether SCOPE named the labelled failure code, and whether it blamed the labelled comment.
#
#   scripts/score_corpus.sh                       # every run tag in corpus_runs/receipts.json, one report each
#   scripts/score_corpus.sh --run-tag direct      # one run tag
#   scripts/score_corpus.sh --app NAME            # threads sent with ingest_post.sh --app NAME (receipts.NAME.json)
#
# Runs on the host with uv (his project's own environment, made on first use). Reads SCOPE's ClickHouse and Neo4j
# on localhost with the credentials in SCOPE's own .env (SCOPE_DIR in this stack's .env). Reports go to
# corpus_runs/<run_tag>/.
set -euo pipefail
cd "$(dirname "$0")/.."

TAG=""
APP=""
while [ $# -gt 0 ]; do
  case "$1" in
    --run-tag) [ $# -ge 2 ] || { echo "--run-tag needs a name" >&2; exit 2; }; TAG="$2"; shift ;;
    --app) [ $# -ge 2 ] || { echo "--app needs a name" >&2; exit 2; }; APP="$2"; shift ;;
    -h|--help) sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
  esac
  shift
done

RECEIPTS="$(pwd)/corpus_runs/receipts${APP:+.$APP}.json"
[ -f "$RECEIPTS" ] || { echo "no $RECEIPTS yet: send threads first (scripts/ingest_post.sh --corpus <id>)" >&2; exit 1; }
command -v uv >/dev/null || { echo "uv is needed on the host (https://docs.astral.sh/uv/)" >&2; exit 1; }
TRACK_A="$(cd ../scope_integration/poc && pwd)"

# SCOPE's database credentials, from its own .env (never printed)
. scripts/lib.sh
scope_dir=$(file_setting SCOPE_DIR .env)
[ -n "$scope_dir" ] || { echo "SCOPE_DIR is not set in .env" >&2; exit 1; }
SCOPE_ENV="$scope_dir/deploy/docker-compose/.env"
[ -f "$SCOPE_ENV" ] || { echo "SCOPE's .env not found at $SCOPE_ENV" >&2; exit 1; }
v() { local x; x=$(file_setting "$1" "$SCOPE_ENV"); echo "${x:-$2}"; }
export CLICKHOUSE_URL="http://localhost:$(v CLICKHOUSE_HTTP_PORT 8123)"
export CLICKHOUSE_USER="$(v CLICKHOUSE_USERNAME scope)"
export CLICKHOUSE_PASSWORD="$(v CLICKHOUSE_PASSWORD change-me)"
export NEO4J_URI="bolt://localhost:$(v NEO4J_BOLT_PORT 7687)"
export NEO4J_USER=neo4j
export NEO4J_PASSWORD="$(v NEO4J_PASSWORD change-me)"
export PYTHONIOENCODING=utf-8

if [ -n "$TAG" ]; then
  TAGS=("$TAG")
else
  mapfile -t TAGS < <(grep -oE '"run_tag": *"[^"]+"' "$RECEIPTS" | sed 's/.*"\([^"]*\)"$/\1/' | sort -u)
fi
[ ${#TAGS[@]} -gt 0 ] || { echo "no runs in $RECEIPTS" >&2; exit 1; }

status=0
for tag in "${TAGS[@]}"; do
  out="$(pwd)/corpus_runs/$tag"
  mkdir -p "$out"
  echo "== $tag"
  ( cd "$TRACK_A/stage3_track_a" && uv run --quiet python -m track_a_ingestor.verify_replay \
      --manifest "$TRACK_A/stage2_track_a/data/corpus_manifest.json" --receipts "$RECEIPTS" \
      --run-tag "$tag" --out "$out/evaluation_summary.md" ) || status=1
done
exit $status
