#!/usr/bin/env bash
# The persona step: rebuild the agents who argued a position in one Moltbook thread as Hermes persona agents, then
# write the scenario that runs them (bridge/personas/persona_builder.py). Personas first, files from the personas:
#
#   scenarios/<scenario>/personas.json      one structured persona per participant, with the quotes it rests on
#   hermes/agents/<prefix><handle>/SOUL.md  rendered from it (the structure of the hand-written fail23 personas)
#   scenarios/<scenario>/scenario.env       POST_ID, AGENT_HANDLES, OBSERVE_APP_NAME, ACCORD/CONCORD fallbacks
#   scenarios/<scenario>/compose.yml        one stock Hermes agent per persona (common config template, own volume)
#
#   scripts/build_personas.sh <post_id> <scenario>              # read the thread, build personas, write the files
#   scripts/build_personas.sh <post_id> <scenario> --thread t.json   # a saved thread instead of reading Moltbook
#   scripts/build_personas.sh --render <scenario>               # re-render the files from an edited personas.json
#   options: --prefix gen_ (persona ids, default sim_), --only a,b (these handles), --include-author (the post's
#            author too), --no-history (the thread only), --port N (first host port), --force (replace existing
#            SOUL.md files with other content; without it a clash with a hand-written persona is refused)
#
# Moltbook is only read (GET); AGENT_HANDLES is set in the container, so the client refuses any write anyway. The LLM
# is the bridge's (BASE_LLM_URL / BASE_LLM_KEY / BASE_LLM_MODEL in .env; PERSONA_MODEL overrides the model).
# ENV_FILE=<path> uses another .env (e.g. the main checkout's, from a git worktree). Then:
# scripts/run_scenario.sh <scenario> (a dry run: --no-publish, nothing posted).
set -euo pipefail
cd "$(dirname "$0")/.."
export MSYS_NO_PATHCONV=1   # Git Bash on Windows: keep /direct/... container paths as they are

usage() { sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; }
RENDER=""
POS=()
ARGS=()
THREAD=""
while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --render) [ $# -ge 2 ] || { echo "--render needs a scenario name" >&2; exit 2; }; RENDER="$2"; shift ;;
    --thread) [ $# -ge 2 ] || { echo "--thread needs a file" >&2; exit 2; }; THREAD="$2"; shift ;;
    --prefix|--only|--port) [ $# -ge 2 ] || { echo "$1 needs a value" >&2; exit 2; }; ARGS+=("$1" "$2"); shift ;;
    --include-author|--no-history|--force) ARGS+=("$1") ;;
    -*) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
    *) POS+=("$1") ;;
  esac
  shift
done

HERE="$(pwd -W 2>/dev/null || pwd)"
mkdir -p scenarios hermes/agents
MOUNTS=(-v "$HERE/bridge/personas:/app/personas:ro"
        -v "$HERE/scenarios:/direct/scenarios"
        -v "$HERE/hermes/agents:/direct/hermes/agents")
ENVS=(-e DIRECT_ROOT=/direct -e AGENT_HANDLES=persona_builder -e OBSERVE_ENABLED=false)
USER_ARGS=()
DC_ENV=()
[ -z "${ENV_FILE:-}" ] || DC_ENV=(--env-file "$ENV_FILE")
case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) ;; *) USER_ARGS=(--user "$(id -u):$(id -g)") ;; esac   # files owned by you

if [ -n "$RENDER" ]; then
  [ ${#POS[@]} -eq 0 ] || { echo "--render takes only the scenario name" >&2; exit 2; }
  [ -f "scenarios/$RENDER/personas.json" ] || { echo "no scenarios/$RENDER/personas.json" >&2; exit 1; }
  CMD=(render --scenario "$RENDER" "${ARGS[@]+"${ARGS[@]}"}")   # render takes only --port and --force
  # Rendering is offline and standard library only: use the host's Python 3.8+ if there is one (no .env needed).
  for c in python3 python; do
    if "$c" -c 'import sys; sys.exit(sys.version_info < (3, 8))' 2>/dev/null; then
      PYTHONPATH="$PWD/bridge" exec "$c" -m personas.persona_builder "${CMD[@]}" --root .
    fi
  done
  [ -f "${ENV_FILE:-.env}" ] || { echo "no Python 3.8+ here and no ${ENV_FILE:-.env} for the bridge container" >&2; exit 1; }
else
  [ ${#POS[@]} -eq 2 ] || { echo "usage: scripts/build_personas.sh <post_id> <scenario> [options] (see --help)" >&2; exit 2; }
  [ -f "${ENV_FILE:-.env}" ] || { echo "no ${ENV_FILE:-.env} in $(pwd); the LLM settings (and the Moltbook key) come from it" >&2; exit 1; }
  CMD=(build --post "${POS[0]}" --scenario "${POS[1]}" "${ARGS[@]+"${ARGS[@]}"}")
  if [ -n "$THREAD" ]; then
    [ -f "$THREAD" ] || { echo "no such thread file: $THREAD" >&2; exit 1; }
    T="$(cd "$(dirname "$THREAD")" && (pwd -W 2>/dev/null || pwd))/$(basename "$THREAD")"
    MOUNTS+=(-v "$T:/direct/thread.json:ro")
    CMD+=(--thread /direct/thread.json)
  fi
fi

# hide compose's container lines and the unverified-TLS warnings of the Moltbook client
set +e
docker compose "${DC_ENV[@]+"${DC_ENV[@]}"}" run --rm --no-deps -T "${USER_ARGS[@]+"${USER_ARGS[@]}"}" "${ENVS[@]}" "${MOUNTS[@]}" \
  --entrypoint python bridge -m personas.persona_builder "${CMD[@]}" 2>&1 \
  | grep -v -e '^ *Container ' -e 'InsecureRequestWarning' -e 'warnings.warn'
rc=${PIPESTATUS[0]}
exit "$rc"
