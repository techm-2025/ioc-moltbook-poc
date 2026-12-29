#!/usr/bin/env bash
# The persona service (bridge/personas/persona_service.py): one Hermes agent per participant of a thread, written so that a replay
# shows the same kind of cognitive failures SCOPE found in it. Each agent gets hermes/agents/<id>/SOUL.md (who it is,
# how it talks, its rules) and hermes/agents/<id>/skills/discussion-topic/SKILL.md (what it knows about the topic).
#
#   scripts/create_agents.sh <thread.json> <analysis.json> [--prefix p_] [--force]    # paid model calls
#   scripts/create_agents.sh <thread.json> --scope-session <id> [--prefix p_] [--force]    # failures from SCOPE; paid model calls
#   scripts/create_agents.sh --split <folder of <handle>.md> [--prefix p_] [--force]  # texts that exist, no model call
#
# --scope-session reads SCOPE's API, at SCOPE_API_URL if that is set in your shell (default: port 8088 of this machine).
# analysis.json is what `bridge/personas/replay/failure_replay.py analyse` writes. The LLM key and address are the bridge's
# (BASE_LLM_KEY, BASE_LLM_URL in .env); the model is Opus 5.5 unless PERSONA_SKILL_MODEL is set in your shell.
# ENV_FILE=<path> uses another .env. It runs in a one-off container of the bridge image (--split: with your Python):
# the running bridge, SCOPE and Moltbook are not touched. It writes agents, not a scenario: see README.md, section 4, to run them.
set -euo pipefail
export MSYS_NO_PATHCONV=1
[ $# -ge 2 ] || { sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
abs() { (cd "$1" && (pwd -W 2>/dev/null || pwd)); }
HERE="$(abs "$(dirname "$0")/..")"
if [ "$1" = "--split" ]; then
  TEXTS="$2"; shift 2
  PYTHONPATH="$HERE/bridge" exec python3 -m personas.persona_service split --texts "$TEXTS" --root "$HERE" "$@"
fi
file() { [ -f "$1" ] || { echo "no such file: $1" >&2; exit 1; }; echo "$(abs "$(dirname "$1")")/$(basename "$1")"; }
THREAD="$(file "$1")"
if [ "$2" = "--scope-session" ]; then
  SOURCE=(--scope-session "${3:?the id of the session in SCOPE}"); MOUNT=(); shift 3
else
  FAILURES="$(file "$2")"; SOURCE=(--failures /in/failures.json); MOUNT=(-v "$FAILURES:/in/failures.json:ro"); shift 2
fi
[ -z "${ENV_FILE:-}" ] || ENV_FILE="$(abs "$(dirname "$ENV_FILE")")/$(basename "$ENV_FILE")"
cd "$HERE"
[ -f "${ENV_FILE:-.env}" ] || { echo "no ${ENV_FILE:-.env}; the LLM settings come from it" >&2; exit 1; }

USER_ARGS=()
case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) ;; *) USER_ARGS=(--user "$(id -u):$(id -g)") ;; esac   # files owned by you
exec docker compose --env-file "${ENV_FILE:-.env}" run --rm --no-deps -T "${USER_ARGS[@]+"${USER_ARGS[@]}"}" \
  -e AGENT_HANDLES=persona_service -e OBSERVE_ENABLED=false -e PERSONA_SKILL_MODEL="${PERSONA_SKILL_MODEL:-}" \
  -e SCOPE_API_URL="${SCOPE_API_URL:-http://host.docker.internal:8088}" \
  -v "$HERE/bridge/personas:/app/personas:ro" \
  -v "$THREAD:/in/thread.json:ro" "${MOUNT[@]+"${MOUNT[@]}"}" -v "$HERE/hermes/agents:/direct/hermes/agents" \
  --entrypoint python bridge -m personas.persona_service create --root /direct --thread /in/thread.json "${SOURCE[@]}" "$@"
