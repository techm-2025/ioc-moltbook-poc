#!/usr/bin/env bash
# Usage: [ENV_FILE=<.env with BASE_LLM_KEY and BASE_LLM_URL, default the one of this stack>] [MODEL=...] [OUT=folder in phase2/failure-replay, default rounds-gpt4o/<thread>] bash run.sh ping | originals | rounds [N]
#   originals   the failures of the original thread, from SCOPE's own analysis of it (free; SCOPE must be running).
#               SESSION=<id> if it is not ta-fail-<thread>-original; SESSION= (empty) sends it to SCOPE three times, paid
#   rounds  up to N rounds (3): Opus writes or repairs the skills, three replays each, which SCOPE analyses (paid);
#           the average is compared; stops at a match, resumes where it left off
set -euo pipefail
cd "$(dirname "$0")"
SCRIPTS=../../../scripts
export ENV_FILE="$(realpath "${ENV_FILE:-../../../.env}")"   # the scripts read it too
val() { grep -E "^$1=" "$ENV_FILE" | tail -1 | cut -d= -f2- | sed -E "s/^[\"']|[\"'][[:space:]]*$//g; s/[[:space:]]+$//"; }
export BASE_LLM_KEY="$(val BASE_LLM_KEY)" BASE_LLM_URL="$(val BASE_LLM_URL)"
export BASE_LLM_MODEL="${MODEL:-bedrock/global.anthropic.claude-opus-5-5}"
DEFS=../personas/instructions/failures.json
[ -f "$DEFS" ] || case "${1:-}" in originals|rounds) echo "missing $DEFS: copy it from the SCOPE repository, see ../README.md" >&2; exit 1 ;; esac
export SCOPE_API_URL="$(. $SCRIPTS/lib.sh; scope_url "$ENV_FILE")"
mkdir -p ../../../../failure-replay
RUNS="$(cd ../../../../failure-replay && pwd)"   # results, outside the code
replay() { uv run -q --project ../../.. failure_replay.py "$@"; }
ORIG="${ORIG:-../threads/015.json}"; T="$(basename "$ORIG" .json)"
R="$RUNS/${OUT:-rounds-gpt4o/$T}"; O=$R/original; mkdir -p "$O"   # rounds/ was scored with Opus
SESSION="${SESSION-ta-fail-$T-original}"

each() { local pids=() n; for n in 1 2 3; do "$@" $n & pids+=($!); done; for n in "${pids[@]}"; do wait "$n"; done; }
# scoped THREAD OUT: the running SCOPE analyses the thread; its failures become OUT
scoped() { local name; name="$(uv run -q --project ../../.. $SCRIPTS/ingest_thread.py "$1" --app moltbook-replay | sed -n 's/^SCOPE session: *//p')"
           uv run -q --project ../../.. $SCRIPTS/extract_failures.py "$name"; replay extracted "$1" "../../../cognitive_failures/$name.json" "$2"; }
original() { [ -s "$O/analysis$1.json" ] || scoped "$ORIG" "$O/analysis$1.json"; }
one() { [ -s "$2/replay$3.json" ] || replay replay "$ORIG" "$1" "$2/replay$3.json"
        [ -s "$2/analysis$3.json" ] || scoped "$2/replay$3.json" "$2/analysis$3.json"; }
score() { mkdir -p "$2"; each one "$1" "$2"; replay compare "$O" "$2" > "$2/compare.json" || { rm -f "$2/compare.json"; exit 1; }; echo "== $2"; cat "$2/compare.json"; }

case "${1:-}" in
ping) replay selftest; replay ping ;;
originals)
  if [ -z "$SESSION" ]; then each original; else [ -s "$O/analysis1.json" ] || replay stored "$ORIG" "$SESSION" "$O/analysis1.json"; fi
  replay inventory "$O/analysis1.json" $R/failures.md ;;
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
*) sed -n 2,6p "$0"; exit 1 ;;
esac
