#!/usr/bin/env bash
# The persona service (bridge/personas/persona_service.py): from a Moltbook thread and the failures SCOPE found in it, one
# Hermes agent per participant, written so that a replay shows the same kind of failures.
#
#   scripts/create_agents.sh <thread.json> <analysis.json> [options]         # paid model calls
#   scripts/create_agents.sh <thread.json> --scope-session <id> [options]    # the same, with the failures read from SCOPE
#   scripts/create_agents.sh --render <scenario>             # write its files again from an edited personas.json; no model call
#   scripts/create_agents.sh --split <folder of <handle>.md> # agents from texts that exist already; no model call
#
# Options:  --scenario <name> (write scenarios/<name>/ too, to run the agents; one more paid call), --prefix p_ (before each
#           agent id), --port N (the scenario's first host port), --force (replace agents and scenarios that exist)
#
# It writes hermes/agents/<id>/ (SOUL.md and skills/discussion-topic/SKILL.md) and, with --scenario, scenarios/<name>/
# (personas.json, scenario.env, compose.yml). Then: scripts/run_scenario.sh <name> (a dry run, nothing posted).
# analysis.json is what `failure_replay/failure_replay.py analyse` writes. --scope-session reads SCOPE's API, at
# SCOPE_API_URL if that is set in your shell, else on this machine at the SCOPE_PORT of SCOPE's own .env (default 8080).
# The LLM key and address are the bridge's (BASE_LLM_KEY, BASE_LLM_URL in .env). The model is Opus 5.5; PERSONA_SKILL_MODEL in
# your shell changes it. ENV_FILE=<path> uses another .env. It runs in a one-off container of the bridge image (--render,
# --split: with your Python). The running bridge and SCOPE are not touched, and Moltbook is not called.
set -euo pipefail
export MSYS_NO_PATHCONV=1   # Git Bash on Windows: keep /direct/... container paths as they are
usage() { sed -n '2,/^set -/p' "$0" | sed -e '$d' -e 's/^# \{0,1\}//'; }
abs() { (cd "$1" && (pwd -W 2>/dev/null || pwd)); }
file() { [ -f "$1" ] || { echo "no such file: $1" >&2; exit 1; }; echo "$(abs "$(dirname "$1")")/$(basename "$1")"; }
[ $# -gt 0 ] || { usage; exit 2; }

RENDER=""; TEXTS=""; SCENARIO=""
POS=(); ARGS=()
while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --render|--split|--scenario|--scope-session|--prefix|--port)
      [ $# -ge 2 ] && [ -n "$2" ] || { echo "$1 needs a value" >&2; exit 2; }
      case "$1" in
        --render) RENDER="$2" ;;
        --split) TEXTS="$2" ;;
        --scenario) SCENARIO="$2" ;;
        *) ARGS+=("$1" "$2") ;;
      esac
      shift ;;
    --force) ARGS+=("$1") ;;
    -*) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
    *) POS+=("$1") ;;
  esac
  shift
done

HERE="$(abs "$(dirname "$0")/..")"
[ -z "${ENV_FILE:-}" ] || ENV_FILE="$(file "$ENV_FILE")"
MOUNTS=(-v "$HERE/bridge/personas:/app/personas:ro" -v "$HERE/hermes/agents:/direct/hermes/agents")

if [ -n "$RENDER$TEXTS" ]; then
  [ ${#POS[@]} -eq 0 ] && [ -z "$SCENARIO" ] && { [ -z "$RENDER" ] || [ -z "$TEXTS" ]; } ||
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
  CMD=(create)
  { [ ${#POS[@]} -eq 1 ] || [ ${#POS[@]} -eq 2 ]; } ||
    { echo "usage: scripts/create_agents.sh <thread.json> <analysis.json> | --scope-session <id> [options] (see --help)" >&2; exit 2; }
  T="$(file "${POS[0]}")"; MOUNTS+=(-v "$T:/in/thread.json:ro"); CMD+=(--thread /in/thread.json)
  if [ ${#POS[@]} -eq 2 ]; then
    F="$(file "${POS[1]}")"; MOUNTS+=(-v "$F:/in/failures.json:ro"); CMD+=(--failures /in/failures.json)
  fi
  if [ -n "$SCENARIO" ]; then
    mkdir -p "$HERE/scenarios"; MOUNTS+=(-v "$HERE/scenarios:/direct/scenarios"); CMD+=(--scenario "$SCENARIO")
  fi
fi

cd "$HERE"
[ -f "${ENV_FILE:-.env}" ] || { echo "no ${ENV_FILE:-$HERE/.env}; the LLM settings come from it" >&2; exit 1; }
USER_ARGS=()
case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) ;; *) USER_ARGS=(--user "$(id -u):$(id -g)") ;; esac   # files owned by you

# this machine's localhost, as the container sees it
SCOPE_URL="$(. scripts/lib.sh; scope_url "${ENV_FILE:-.env}" | sed -E 's#//(localhost|127\.0\.0\.1)#//host.docker.internal#')"

# hide compose's container lines
set +e
docker compose --env-file "${ENV_FILE:-.env}" run --rm --no-deps -T "${USER_ARGS[@]+"${USER_ARGS[@]}"}" \
  -e AGENT_HANDLES=persona_service -e OBSERVE_ENABLED=false \
  -e PERSONA_SKILL_MODEL="${PERSONA_SKILL_MODEL:-}" \
  -e SCOPE_API_URL="$SCOPE_URL" "${MOUNTS[@]}" \
  --entrypoint python bridge -m personas.persona_service "${CMD[@]}" "${ARGS[@]+"${ARGS[@]}"}" --root /direct 2>&1 \
  | grep -v '^ *Container '
exit "${PIPESTATUS[0]}"
