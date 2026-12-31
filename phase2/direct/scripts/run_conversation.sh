#!/usr/bin/env bash
# The live run: the agents of a Moltbook thread discuss its post again, without ACCORD and CONCORD, and SCOPE looks for failures in
# what they wrote (bridge/conversation.py). PAID: the agents' model calls and SCOPE's analysis. Moltbook is never contacted.
#
#   scripts/run_conversation.sh <thread.json> [--app NAME]           # e.g. failure_replay/threads/015.json
#   scripts/run_conversation.sh --send-only <folder> [--app NAME]    # a conversation that was held but not sent to SCOPE yet
#
# Steps: start the bus and one agent per author, hold the conversation, stop the agents, send it to SCOPE as one session (application
# NAME, default moltbook-skills), wait until SCOPE has analysed it, export its failures. Every run makes a new SCOPE session.
# Results: conversations/<thread>-<time>/ with conversation.json, bus.json (every message) and failures.json.
#
# Needs .env (the agents' model is AGENT_LLM_MODEL there, else BASE_LLM_MODEL), a running SCOPE, and the agents in hermes/agents/
# (scripts/create_agents.sh). The same post with ACCORD and CONCORD: scripts/run_scenario.sh.
set -euo pipefail
export MSYS_NO_PATHCONV=1   # Git Bash on Windows: keep /out/... container paths as they are
usage() { sed -n '2,/^set -/p' "$0" | sed -e '$d' -e 's/^# \{0,1\}//'; }
abs() { (cd "$1" && (pwd -W 2>/dev/null || pwd)); }

APP=moltbook-skills; THREAD=""; OUT=""
while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --app|--send-only)
      [ $# -ge 2 ] && [ -n "$2" ] || { echo "$1 needs a value" >&2; exit 2; }
      if [ "$1" = --app ]; then APP="$2"; else OUT="$2"; fi
      shift ;;
    -*) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
    *) [ -z "$THREAD" ] || { echo "one thread at a time (see --help)" >&2; exit 2; }; THREAD="$1" ;;
  esac
  shift
done
if { [ -n "$THREAD" ] && [ -n "$OUT" ]; } || [ -z "$THREAD$OUT" ]; then usage >&2; exit 2; fi
# SCOPE splits "<application>_<session>" at underscores
[[ "$APP" =~ ^[A-Za-z0-9-]+$ ]] || { echo "--app: use only letters, digits and '-'" >&2; exit 2; }
if [ -n "$THREAD" ]; then
  [ -f "$THREAD" ] || { echo "no such file: $THREAD" >&2; exit 1; }
  THREAD="$(abs "$(dirname "$THREAD")")/$(basename "$THREAD")"
else
  [ -f "$OUT/bus.json" ] && [ -f "$OUT/conversation.json" ] || { echo "$OUT has no finished conversation" >&2; exit 1; }
  OUT="$(abs "$OUT")"
fi

cd "$(dirname "$0")/.."
HERE="$(abs .)"
[ -f .env ] || { echo "no .env in $HERE" >&2; exit 1; }
. scripts/lib.sh
. scripts/use_dotenv.sh
SCOPE_URL="$(scope_url)"

# Everything SCOPE needs, before anything is paid.
[ -n "$(setting OTLP_HTTP_ENDPOINT)" ] || { echo "OTLP_HTTP_ENDPOINT is not set in .env, so SCOPE would get nothing" >&2; exit 1; }
curl -sf -o /dev/null "$SCOPE_URL/api/v1/healthz" || { echo "SCOPE does not answer at $SCOPE_URL; start it: bash scripts/up.sh --scope-only" >&2; exit 1; }
docker ps --format '{{.Label "com.docker.compose.service"}}' | grep -qx failure-detection || { echo "SCOPE's failure-detection worker is not running" >&2; exit 1; }
PY=""
for c in python3 python; do
  if "$c" -c 'import sys; sys.exit(sys.version_info < (3, 8))' 2>/dev/null; then PY="$c"; break; fi
done
[ -n "$PY" ] || { echo "needs Python 3.8+ on this machine" >&2; exit 1; }

USER_ARGS=()
case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) ;; *) USER_ARGS=(--user "$(id -u):$(id -g)") ;; esac   # files owned by you
DC=(docker compose)
# step ARGS..: Python in the bridge image, with this folder's code instead of the image's
step() {
  "${DC[@]}" run --rm --no-deps -T "${USER_ARGS[@]+"${USER_ARGS[@]}"}" -w /direct/bridge \
    -v "$HERE/bridge:/direct/bridge:ro" -v "$HERE/scripts:/direct/scripts:ro" -v "$OUT:/out" "${STEP_ARGS[@]+"${STEP_ARGS[@]}"}" \
    -e HOME=/tmp -e OBSERVE_APP_NAME="$APP" --entrypoint python bridge "$@"
}
STEP_ARGS=()

if [ -n "$THREAD" ]; then
  # The bus is shared, and every agent on it would join the conversation.
  others=$(docker ps --format '{{.Names}}' | grep -E '^ioc_direct_(bridge$|spoke_)' || true)
  [ -z "$others" ] || { echo "stop these first (bash scripts/down.sh --keep-scope):" $others >&2; exit 1; }

  OUT="$HERE/conversations/$(basename "$THREAD" .json)-$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$OUT" traces
  STEP_ARGS=(-v "$THREAD:/in/thread.json:ro")
  read -r -a AGENTS <<< "$(step -m conversation compose /in/thread.json /out)"
  [ ${#AGENTS[@]} -gt 0 ] || { echo "the agents of $THREAD could not be read" >&2; exit 1; }
  for a in "${AGENTS[@]}"; do
    [ -f "hermes/agents/$a/SOUL.md" ] || { echo "no agent hermes/agents/$a: make the thread's agents with scripts/create_agents.sh" >&2; exit 1; }
  done
  DC=(docker compose -f docker-compose.yml -f "$OUT/compose.yml")

  trap 'echo "Stopping the agents" >&2; "${DC[@]}" stop "${AGENTS[@]}" >/dev/null 2>&1' EXIT   # an error or Ctrl-C: they must not stay on the bus
  echo "Starting ${#AGENTS[@]} agents: ${AGENTS[*]}"
  "${DC[@]}" up -d bus "${AGENTS[@]}"
  for a in "${AGENTS[@]}"; do
    wait_connected "$a" 90 >/dev/null || { echo "$a did not connect: docker logs ioc_direct_spoke_$a" >&2; exit 1; }
  done
  sleep 5   # "connected" is logged just before an agent starts to read the bus

  echo "The conversation (live: http://localhost:$(p=$(setting BUS_PORT); echo "${p:-8090}"))"
  step -m conversation run /in/thread.json /out ||
    { echo "the conversation failed; what was said is in $OUT. Send it to SCOPE as it is: bash scripts/run_conversation.sh --send-only $OUT --app $APP" >&2; exit 1; }
  trap - EXIT
  "${DC[@]}" rm -sf "${AGENTS[@]}"
  STEP_ARGS=()
fi

sent=$(step -m conversation send /out) || { echo "not sent; try again without a new conversation: bash scripts/run_conversation.sh --send-only $OUT --app $APP" >&2; exit 1; }
SESSION=$(sed -n 's/^SCOPE session: *//p' <<< "$sent" | tail -1 | tr -d '\r')
[ -n "$SESSION" ] || { echo "no SCOPE session id in: $sent" >&2; exit 1; }
SESSION="${SESSION#"$APP"_}"
echo "SCOPE session: $SESSION"

rc=0
"$PY" bridge/tracing/scope_trigger.py --session "$SESSION" --app "$APP" --api "$SCOPE_URL" --timeout 2400 || rc=$?
# 0 and 3: analysed, with or without a failure between agents
[ $rc -eq 0 ] || [ $rc -eq 3 ] || { echo "no failures exported; once SCOPE is done: SCOPE_API_URL=$SCOPE_URL $PY scripts/export_failures.py $APP $SESSION" >&2; exit 1; }

STEP_ARGS=(-e SCOPE_API_URL="$(sed -E 's#//(localhost|127\.0\.0\.1)#//host.docker.internal#' <<< "$SCOPE_URL")")   # this machine, as the container sees it
step /direct/scripts/export_failures.py "$APP" "$SESSION" /out/failures.json
echo "Results: $OUT"
