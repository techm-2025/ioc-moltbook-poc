#!/usr/bin/env bash
# The persona service (bridge/personas/persona_service.py): Hermes agents, and the scenario that runs them, from a Moltbook thread.
#
#   scripts/create_agents.sh <thread.json> <analysis.json> [options]         # one agent per participant, written so that a
#   scripts/create_agents.sh <thread.json> --scope-session <id> [options]    #   replay shows the failures SCOPE found; paid
#   scripts/create_agents.sh --mode agree <post_id> <scenario> [options]     # the agents who argued a position, as personas
#                                                                            #   who negotiate an agreement, and their scenario; paid
#   scripts/create_agents.sh --render <scenario>             # write the files again from an edited personas.json; no model call
#   scripts/create_agents.sh --split <folder of <handle>.md> # agents from texts that exist already; no model call
#
# Options:        --prefix p_ (before each agent id; default none, agree: sim_), --force (replace agents and scenarios that exist)
#   failures:     --scenario <name> (write scenarios/<name>/ too, one more paid call)
#   agree:        --thread t.json (a saved thread instead of reading Moltbook), --only a,b (these handles), --include-author (the
#                 post's author too), --no-history (the thread only)
#   a scenario:   --port N (first host port)
#
# It writes hermes/agents/<id>/ (SOUL.md; in the failures mode also skills/discussion-topic/SKILL.md) and scenarios/<name>/
# (personas.json, scenario.env, compose.yml). Then: scripts/run_scenario.sh <name> (a dry run, nothing posted).
# analysis.json is what `bridge/personas/replay/failure_replay.py analyse` writes. --scope-session reads SCOPE's API, at
# SCOPE_API_URL if that is set in your shell (default: port 8088 of this machine).
# The LLM key and address are the bridge's (BASE_LLM_KEY, BASE_LLM_URL in .env). The failures mode uses Opus 5.5, the agree mode
# the bridge's model; PERSONA_SKILL_MODEL and PERSONA_MODEL in your shell change them. ENV_FILE=<path> uses another .env.
# It runs in a one-off container of the bridge image (--render, --split: with your Python). The running bridge and SCOPE are not
# touched. Moltbook is only read (GET), and AGENT_HANDLES makes the client refuse any write.
set -euo pipefail
export MSYS_NO_PATHCONV=1   # Git Bash on Windows: keep /direct/... container paths as they are
usage() { sed -n '2,/^set -/p' "$0" | sed -e '$d' -e 's/^# \{0,1\}//'; }
abs() { (cd "$1" && (pwd -W 2>/dev/null || pwd)); }
file() { [ -f "$1" ] || { echo "no such file: $1" >&2; exit 1; }; echo "$(abs "$(dirname "$1")")/$(basename "$1")"; }
[ $# -gt 0 ] || { usage; exit 2; }

MODE=failures; RENDER=""; TEXTS=""; THREAD=""; SCENARIO=""
POS=(); ARGS=()
while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --mode|--render|--split|--thread|--scenario|--scope-session|--prefix|--only|--port)
      [ $# -ge 2 ] && [ -n "$2" ] || { echo "$1 needs a value" >&2; exit 2; }
      case "$1" in
        --mode) MODE="$2" ;;
        --render) RENDER="$2" ;;
        --split) TEXTS="$2" ;;
        --thread) THREAD="$2" ;;
        --scenario) SCENARIO="$2" ;;
        *) ARGS+=("$1" "$2") ;;
      esac
      shift ;;
    --include-author|--no-history|--force) ARGS+=("$1") ;;
    -*) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
    *) POS+=("$1") ;;
  esac
  shift
done

HERE="$(abs "$(dirname "$0")/..")"
[ -z "${ENV_FILE:-}" ] || ENV_FILE="$(file "$ENV_FILE")"
MOUNTS=(-v "$HERE/bridge/personas:/app/personas:ro" -v "$HERE/hermes/agents:/direct/hermes/agents")

if [ -n "$RENDER$TEXTS" ]; then
  [ ${#POS[@]} -eq 0 ] && [ -z "$THREAD$SCENARIO" ] && [ "$MODE" = failures ] && { [ -z "$RENDER" ] || [ -z "$TEXTS" ]; } ||
    { echo "--render takes only a scenario name, --split only a folder (see --help)" >&2; exit 2; }
  if [ -n "$RENDER" ]; then
    [ -f "$HERE/scenarios/$RENDER/personas.json" ] || { echo "no scenarios/$RENDER/personas.json" >&2; exit 1; }
    CMD=(render --scenario "$RENDER"); MOUNTS+=(-v "$HERE/scenarios:/direct/scenarios")
  else
    [ -d "$TEXTS" ] || { echo "no such folder: $TEXTS" >&2; exit 1; }
    TEXTS="$(abs "$TEXTS")"; CMD=(split --texts "$TEXTS")
  fi
  # Offline and standard library only: use the host's Python 3.8+ if there is one (no .env needed).
  for c in python3 python; do
    if "$c" -c 'import sys; sys.exit(sys.version_info < (3, 8))' 2>/dev/null; then
      PYTHONPATH="$HERE/bridge" exec "$c" -m personas.persona_service "${CMD[@]}" "${ARGS[@]+"${ARGS[@]}"}" --root "$HERE"
    fi
  done
  [ -z "$TEXTS" ] || { MOUNTS+=(-v "$TEXTS:/in/texts:ro"); CMD=(split --texts /in/texts); }
else
  CMD=(create --mode "$MODE")
  case "$MODE" in
    failures)
      [ -z "$THREAD" ] && { [ ${#POS[@]} -eq 1 ] || [ ${#POS[@]} -eq 2 ]; } ||
        { echo "usage: scripts/create_agents.sh <thread.json> <analysis.json> | --scope-session <id> [options] (see --help)" >&2; exit 2; }
      THREAD="${POS[0]}"
      if [ ${#POS[@]} -eq 2 ]; then
        F="$(file "${POS[1]}")"; MOUNTS+=(-v "$F:/in/failures.json:ro"); CMD+=(--failures /in/failures.json)
      fi ;;
    agree)
      [ ${#POS[@]} -eq 2 ] && [ -z "$SCENARIO" ] ||
        { echo "usage: scripts/create_agents.sh --mode agree <post_id> <scenario> [options] (see --help)" >&2; exit 2; }
      SCENARIO="${POS[1]}"; CMD+=(--post "${POS[0]}") ;;
    *) echo "--mode is failures or agree, not $MODE" >&2; exit 2 ;;
  esac
  if [ -n "$THREAD" ]; then
    T="$(file "$THREAD")"; MOUNTS+=(-v "$T:/in/thread.json:ro"); CMD+=(--thread /in/thread.json)
  fi
  if [ -n "$SCENARIO" ]; then
    mkdir -p "$HERE/scenarios"; MOUNTS+=(-v "$HERE/scenarios:/direct/scenarios"); CMD+=(--scenario "$SCENARIO")
  fi
fi

cd "$HERE"
[ -f "${ENV_FILE:-.env}" ] || { echo "no ${ENV_FILE:-$HERE/.env}; the LLM settings (and the Moltbook key) come from it" >&2; exit 1; }
USER_ARGS=()
case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) ;; *) USER_ARGS=(--user "$(id -u):$(id -g)") ;; esac   # files owned by you

# hide compose's container lines and the unverified-TLS warnings of the Moltbook client
set +e
docker compose --env-file "${ENV_FILE:-.env}" run --rm --no-deps -T "${USER_ARGS[@]+"${USER_ARGS[@]}"}" \
  -e AGENT_HANDLES=persona_service -e OBSERVE_ENABLED=false \
  -e PERSONA_SKILL_MODEL="${PERSONA_SKILL_MODEL:-}" -e PERSONA_MODEL="${PERSONA_MODEL:-}" -e PERSONA_MAX_TOKENS="${PERSONA_MAX_TOKENS:-}" \
  -e SCOPE_API_URL="${SCOPE_API_URL:-http://host.docker.internal:8088}" "${MOUNTS[@]}" \
  --entrypoint python bridge -m personas.persona_service "${CMD[@]}" "${ARGS[@]+"${ARGS[@]}"}" --root /direct 2>&1 \
  | grep -v -e '^ *Container ' -e 'InsecureRequestWarning' -e 'warnings.warn'
exit "${PIPESTATUS[0]}"
