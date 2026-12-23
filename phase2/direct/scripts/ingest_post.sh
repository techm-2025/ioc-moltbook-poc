#!/usr/bin/env bash
# Send Moltbook threads to SCOPE: each post and its comments become one SCOPE session (bridge/scope_ingest.py),
# each comment's input its trail from the post and the latest replies on its level. Moltbook is only read.
#
#   scripts/ingest_post.sh <post_id> [<post_id> ...]       # one SCOPE session per post
#   scripts/ingest_post.sh --dry-run <post_id>             # read and show the thread, send nothing
#   scripts/ingest_post.sh --app my-app <post_id>          # SCOPE application name (default: moltbook-posts)
#   scripts/ingest_post.sh --await <post_id>               # then wait for SCOPE's failure analysis and decide
#                                                          # whether the persona step runs (bridge/scope_trigger.py)
#   scripts/ingest_post.sh --corpus ta_fail_005 [...]      # Amlan's labelled threads by corpus id (app
#        [--run-tag T]                                     # moltbook-corpus); receipts for his scorer go to
#                                                          # corpus_runs/receipts.json (scripts/score_corpus.sh)
#
# Runs in the bridge image with the stack's .env (MOLTBOOK_API_KEY, OTLP_HTTP_ENDPOINT); the agents and the bus are
# not needed. Needs phase2/scope_integration/poc. Every run makes a new SCOPE session.
set -euo pipefail
cd "$(dirname "$0")/.."
export MSYS_NO_PATHCONV=1   # Git Bash on Windows: keep /app/... container paths as they are

APP="moltbook-posts"
DRY=0
AWAIT=0
CORPUS=0
RUN_TAG=""
IDS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run|-n) DRY=1 ;;
    --await|-w) AWAIT=1 ;;
    --corpus) CORPUS=1 ;;
    --run-tag) [ $# -ge 2 ] || { echo "--run-tag needs a name" >&2; exit 2; }; RUN_TAG="$2"; shift ;;
    --app) [ $# -ge 2 ] || { echo "--app needs a name" >&2; exit 2; }; APP="$2"; shift ;;
    -h|--help) sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
    *) IDS+=("$1") ;;
  esac
  shift
done
[ ${#IDS[@]} -gt 0 ] || { echo "usage: scripts/ingest_post.sh [--dry-run] [--await] [--app NAME] [--corpus [--run-tag T]] <id> [...]" >&2; exit 2; }
[ -f .env ] || { echo "no .env in $(pwd); the Moltbook key and SCOPE endpoint come from it" >&2; exit 1; }

# Mount our scripts (so they work before the bridge image is rebuilt) and Amlan's Track A code, read only.
HERE="$(pwd -W 2>/dev/null || pwd)"
TRACK_A="$(cd ../scope_integration/poc 2>/dev/null && (pwd -W 2>/dev/null || pwd))" \
  || { echo "phase2/scope_integration/poc not found" >&2; exit 1; }
MOUNTS=(-v "$HERE/bridge/scope_ingest.py:/app/scope_ingest.py:ro"
        -v "$HERE/bridge/track_a.py:/app/track_a.py:ro"
        -v "$HERE/bridge/observability.py:/app/observability.py:ro"
        -v "$TRACK_A:/scope_integration:ro")
EXTRA=()
if [ "$CORPUS" = 1 ]; then
  mkdir -p corpus_runs   # the receipts his scorer reads
  if [ "$APP" = "moltbook-posts" ]; then APP="moltbook-corpus"; fi
  MOUNTS+=(-v "$HERE/corpus_runs:/corpus_runs")
  if [ -n "$RUN_TAG" ]; then EXTRA+=(--run-tag "$RUN_TAG"); fi
fi
ENVS=(-e "OBSERVE_APP_NAME=$APP")
if [ "$DRY" = 1 ]; then
  ENVS+=(-e OBSERVE_ENABLED=false)   # no tracing at all in a dry run
  EXTRA+=(--dry-run)
fi

# --await runs the trigger on the host: it reads the SCOPE worker's container log through docker.
PY=""
if [ "$AWAIT" = 1 ] && [ "$DRY" = 0 ]; then
  for c in python python3; do
    if "$c" -c 'import sys; sys.exit(sys.version_info < (3, 8))' 2>/dev/null; then PY="$c"; break; fi
  done
  [ -n "$PY" ] || { echo "--await needs Python 3.8+ on the host (python or python3)" >&2; exit 1; }
fi

# SCOPE's gateway (UI + API): SCOPE_API_URL if set, else the SCOPE_PORT in SCOPE's own .env (SCOPE_DIR in .env),
# else 8080. Same value parsing as scripts/up.sh: inline comment and quotes removed.
setting() {
  grep -E "^$1=" "$2" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '\r' \
    | sed -e 's/[[:space:]]#.*$//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/"
}
SCOPE_URL="${SCOPE_API_URL:-}"
if [ -z "$SCOPE_URL" ]; then
  scope_dir=$(setting SCOPE_DIR .env)
  scope_port=""
  [ -n "$scope_dir" ] && scope_port=$(setting SCOPE_PORT "$scope_dir/deploy/docker-compose/.env")
  SCOPE_URL="http://localhost:${scope_port:-8080}"
fi

SRC_FLAG=--id
if [ "$CORPUS" = 1 ]; then SRC_FLAG=--corpus; fi
status=0
for id in "${IDS[@]}"; do
  echo "== $id"
  # hide compose's container lines and the unverified-TLS warnings of the Moltbook client
  set +e
  out=$(docker compose run --rm --no-deps -T "${ENVS[@]}" \
      "${MOUNTS[@]}" \
      --entrypoint python bridge scope_ingest.py "$SRC_FLAG" "$id" "${EXTRA[@]}" 2>&1; echo "rc=$?")
  rc=${out##*rc=}
  out=${out%rc=*}
  printf '%s' "$out" | grep -v -e '^ *Container ' -e 'InsecureRequestWarning' -e 'warnings.warn'
  set -e
  [ "$rc" -eq 0 ] || { echo "!! $id failed (exit $rc)" >&2; status=1; continue; }
  if [ "$AWAIT" = 1 ] && [ "$DRY" = 0 ]; then
    sid=$(printf '%s' "$out" | sed -n 's/^SCOPE session: *//p' | tail -1 | tr -d '\r')
    if [ -z "$sid" ]; then
      echo "!! $id: no SCOPE session id in the output, nothing to wait for" >&2; status=1; continue
    fi
    set +e
    "$PY" bridge/scope_trigger.py --session "$sid" --app "$APP" --post "$id" --api "$SCOPE_URL"
    trc=$?
    set -e
    # 0: triggered, 3: no multi-agent failure (both fine); anything else is a failure of the wait
    [ "$trc" -eq 0 ] || [ "$trc" -eq 3 ] || status=1
  fi
done
[ "$DRY" = 1 ] || echo "Open $SCOPE_URL > Applications > $APP > Inspect"
exit $status
