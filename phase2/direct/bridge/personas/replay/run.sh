#!/usr/bin/env bash
# Usage: ENV_FILE=<.env with BASE_LLM_KEY and BASE_LLM_URL> [MODEL=...] [OUT=folder in phase2/failure-replay] bash run.sh ping | originals | rounds [N]
#   originals   three analyses of the original thread; run it once before rounds
#   rounds  up to N rounds (3): Opus writes or repairs the skills, three replays each, SCOPE's rules score the
#           average; stops at a match, resumes where it left off
set -euo pipefail
cd "$(dirname "$0")"
: "${ENV_FILE:?set ENV_FILE}"
val() { grep -E "^$1=" "$ENV_FILE" | tail -1 | cut -d= -f2- | sed -E "s/^[\"']|[\"'][[:space:]]*$//g; s/[[:space:]]+$//"; }
export BASE_LLM_KEY="$(val BASE_LLM_KEY)" BASE_LLM_URL="$(val BASE_LLM_URL)"
export BASE_LLM_MODEL="${MODEL:-bedrock/global.anthropic.claude-opus-5-5}"
for d in ontology backend/symbolic-extractor backend/failure-detection; do
  [ -d "scope/$d/src" ] || { echo "missing scope/$d/src: copy it from the SCOPE repository, see ../README.md" >&2; exit 1; }
done
mkdir -p ../../../../failure-replay
RUNS="$(cd ../../../../failure-replay && pwd)"   # results and the Python environment, outside the code
[ -d "$RUNS/.venv" ] || { uv venv -q -p 3.13 "$RUNS/.venv" && uv pip install -q -p "$RUNS/.venv/bin/python" pydantic python-dotenv openai langchain-core langchain-openai rdflib; }
replay() { "$RUNS/.venv/bin/python" failure_replay.py "$@"; }
R="$RUNS/${OUT:-rounds/015}"; O=$R/original; mkdir -p "$O"
ORIG="${ORIG:-threads/015.json}"

each() { local pids=() n; for n in 1 2 3; do "$@" $n & pids+=($!); done; for n in "${pids[@]}"; do wait "$n"; done; }
original() { [ -s "$O/analysis$1.json" ] || replay analyse "$ORIG" "$O/analysis$1.json"; }
one() { [ -s "$2/replay$3.json" ] || replay replay "$ORIG" "$1" "$2/replay$3.json"
        [ -s "$2/analysis$3.json" ] || replay analyse "$2/replay$3.json" "$2/analysis$3.json"; }
score() { mkdir -p "$2"; each one "$1" "$2"; replay compare "$O" "$2" > "$2/compare.json"; echo "== $2"; cat "$2/compare.json"; }

case "${1:-}" in
ping) replay selftest; replay ping ;;
originals) each original; replay inventory "$O/analysis1.json" $R/failures.md ;;
rounds)
  for n in $(seq 1 "${2:-3}"); do
    d=$R/round$n
    if [ ! -d "$d/skills" ]; then
      from="$(replay best $R)"
      replay build "$ORIG" "$O" $d/skills ${from:+"$from"}
    fi
    [ -s "$d/compare.json" ] || score $d/skills $d
    grep -q '"match": true' $d/compare.json && { echo "MATCH in round $n"; break; }
  done
  echo "closest: $(replay best $R)" ;;
*) sed -n 2,5p "$0"; exit 1 ;;
esac
