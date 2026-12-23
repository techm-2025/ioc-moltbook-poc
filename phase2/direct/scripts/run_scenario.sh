#!/usr/bin/env bash
# Run ACCORD + CONCORD on a Moltbook post with a simulated roster: persona agents rebuilt from the agents of a real
# thread (scenarios/<name>/). Nothing is ever posted: the run uses --no-publish, and AGENT_HANDLES makes the bridge
# refuse every Moltbook write anyway. The four stock agents and the bridge watcher are not started.
#
#   scripts/run_scenario.sh fail23            # start the bus + persona agents, then run the scenario's post once
#   scripts/run_scenario.sh fail23 --up-only  # only start them (check the agents in the bus viewer first)
#   scripts/run_scenario.sh fail23 --down     # stop and remove the persona agents (their data volumes are kept)
#
# Needs .env (keys, LLM settings, OTLP_HTTP_ENDPOINT for SCOPE) and scenarios/<name>/{scenario.env,compose.yml}.
set -euo pipefail
cd "$(dirname "$0")/.."
export MSYS_NO_PATHCONV=1   # Git Bash on Windows: keep /tmp/... container paths as they are

NAME="${1:?usage: scripts/run_scenario.sh <scenario> [--up-only|--down]}"
MODE="${2:-run}"
DIR="scenarios/$NAME"
[ -f "$DIR/scenario.env" ] && [ -f "$DIR/compose.yml" ] || { echo "missing $DIR/scenario.env or $DIR/compose.yml" >&2; exit 1; }
[ -f .env ] || { echo "no .env in $(pwd)" >&2; exit 1; }

. scripts/use_dotenv.sh   # .env wins over variables exported in your shell (scenario.env, below, wins over both)

# scenario.env values contain spaces and '|', so read it line by line rather than sourcing it.
while IFS= read -r line || [ -n "$line" ]; do
  line="${line%$'\r'}"
  case "$line" in ''|'#'*) continue ;; esac
  export "${line%%=*}=${line#*=}"
done < "$DIR/scenario.env"
: "${AGENT_HANDLES:?$DIR/scenario.env must set AGENT_HANDLES}" "${POST_ID:?$DIR/scenario.env must set POST_ID}"
# SCOPE sees each persona agent as a black box: the bridge records every ACCORD/CONCORD reply as that agent's turn
# (input: the request it answers, output: the reply), as scope_ingest.py records a Moltbook comment, so the before
# and after sessions have the same shape. The agents' own tracing is off. SCOPE_AGENT_TURNS=agents brings back
# their own model-call and tool spans, for debugging (from the shell, scenario.env or .env).
if [ -z "${SCOPE_AGENT_TURNS:-}" ]; then
  SCOPE_AGENT_TURNS=$(sed -n 's/^SCOPE_AGENT_TURNS=//p' .env | tail -1 | tr -d '"'"'"'\r')
fi
export SCOPE_AGENT_TURNS="${SCOPE_AGENT_TURNS:-bridge}"
if [ "$SCOPE_AGENT_TURNS" = "bridge" ]; then export AGENT_OBSERVE_ENABLED=false; else export AGENT_OBSERVE_ENABLED=true; fi
echo "SCOPE agent turns: recorded by the ${SCOPE_AGENT_TURNS}"
IFS=, read -r -a AGENTS <<< "$AGENT_HANDLES"
for a in "${AGENTS[@]}"; do
  [ -f "hermes/agents/$a/SOUL.md" ] || { echo "missing persona hermes/agents/$a/SOUL.md" >&2; exit 1; }
done

DC=(docker compose -f docker-compose.yml -f "$DIR/compose.yml")

if [ "$MODE" = "--down" ]; then
  "${DC[@]}" rm -sf "${AGENTS[@]}"
  exit 0
fi

# Same rule as the stock stack: one negotiation at a time on the shared bus.
if docker ps --format '{{.Names}}' | grep -qx ioc_direct_bridge; then
  echo "the bridge watcher (ioc_direct_bridge) is running; stop it first: docker compose stop bridge" >&2; exit 1
fi

"${DC[@]}" up -d bus "${AGENTS[@]}"

echo "Waiting for the ${#AGENTS[@]} persona agents to connect to the bus..."
for a in "${AGENTS[@]}"; do
  c="ioc_direct_spoke_$a"
  since=$(docker inspect -f '{{.State.StartedAt}}' "$c" | cut -c1-19 | tr T ' ')
  ok=""
  for _ in $(seq 1 90); do
    s=$(docker exec "$c" sh -c "grep 'ioc-protocol: $a connected' /opt/data/logs/agent.log 2>/dev/null | tail -1 | cut -c1-19" || true)
    if [ -n "$s" ] && { [[ "$s" > "$since" ]] || [[ "$s" == "$since" ]]; }; then ok=1; break; fi
    sleep 2
  done
  if [ -n "$ok" ]; then echo "  $a connected"; else echo "  $a did NOT connect: docker logs $c" >&2; exit 1; fi
done

[ "$MODE" = "--up-only" ] && { echo "Agents up. Bus viewer: http://localhost:${BUS_PORT:-8090}"; exit 0; }

echo "Running $POST_ID with the simulated roster (no publishing)..."
"${DC[@]}" run --rm --no-deps -T -e BRIDGE_STATE_PATH=/tmp/scenario-state.json \
  bridge process "$POST_ID" --no-publish --force
echo "SCOPE: http://localhost:8080 > Applications > $OBSERVE_APP_NAME"
