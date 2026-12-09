#!/usr/bin/env bash
# Send Moltbook posts to SCOPE by id: each post and its comment thread becomes one SCOPE session
# (bridge/scope_ingest.py). Reads Moltbook with GET requests only; nothing is posted.
#
#   scripts/ingest_post.sh <post_id> [<post_id> ...]       # one SCOPE session per post
#   scripts/ingest_post.sh --dry-run <post_id>             # fetch and show the post, send nothing
#   scripts/ingest_post.sh --app my-app <post_id>          # SCOPE application name (default: moltbook-posts)
#
# Runs in the bridge image with the stack's .env (MOLTBOOK_API_KEY, OTLP_HTTP_ENDPOINT); the agents and
# the bus are not needed. Every run of a post makes a new session, and SCOPE's judge workers run on each one.
set -euo pipefail
cd "$(dirname "$0")/.."
export MSYS_NO_PATHCONV=1   # Git Bash on Windows: keep /app/... container paths as they are

APP="moltbook-posts"
DRY=0
IDS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run|-n) DRY=1 ;;
    --app) [ $# -ge 2 ] || { echo "--app needs a name" >&2; exit 2; }; APP="$2"; shift ;;
    -h|--help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
    *) IDS+=("$1") ;;
  esac
  shift
done
[ ${#IDS[@]} -gt 0 ] || { echo "usage: scripts/ingest_post.sh [--dry-run] [--app NAME] <post_id> [...]" >&2; exit 2; }
[ -f .env ] || { echo "no .env in $(pwd); the Moltbook key and SCOPE endpoint come from it" >&2; exit 1; }

# Mount the script so it works before the bridge image is rebuilt with it.
HERE="$(pwd -W 2>/dev/null || pwd)"
ENVS=(-e "OBSERVE_APP_NAME=$APP")
EXTRA=()
if [ "$DRY" = 1 ]; then
  ENVS+=(-e OBSERVE_ENABLED=false)   # no tracing at all in a dry run
  EXTRA=(--dry-run)
fi

status=0
for id in "${IDS[@]}"; do
  echo "== $id"
  # hide compose's container lines and the unverified-TLS warnings of the Moltbook client
  set +e
  docker compose run --rm --no-deps -T "${ENVS[@]}" \
      -v "$HERE/bridge/scope_ingest.py:/app/scope_ingest.py:ro" \
      --entrypoint python bridge scope_ingest.py --id "$id" "${EXTRA[@]}" 2>&1 \
    | grep -v -e '^ *Container ' -e 'InsecureRequestWarning' -e 'warnings.warn'
  rc=${PIPESTATUS[0]}
  set -e
  [ "$rc" -eq 0 ] || { echo "!! $id failed (exit $rc)" >&2; status=1; }
done
[ "$DRY" = 1 ] || echo "Open http://localhost:8080 > Applications > $APP > Inspect"
exit $status
