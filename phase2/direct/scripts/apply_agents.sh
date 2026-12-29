#!/usr/bin/env bash
# Apply the tracked agent definitions in ./hermes/agents (and the vendored protocol files in ./vendor) to the 4 Hermes agents.
#
# Each agent's container re-applies ./hermes/agents on every boot (hermes/agent-seed.sh, installed
# as /etc/cont-init.d/03-agent-seed), so all this script has to do is rebuild the image if
# needed, recreate the agents, and verify the result.
#
#   scripts/apply_agents.sh            # all four agents
#   scripts/apply_agents.sh careermax  # just one
#
# A changed SOUL.md archives that agent's conversation history (state.db) to
# /opt/data/backups/persona-change-<timestamp>/ inside its volume, so the new persona applies.
set -euo pipefail
cd "$(dirname "$0")/.."

AGENTS=("$@")
[ ${#AGENTS[@]} -eq 0 ] && AGENTS=(financeguard careermax studentlife riskanalyst)

docker compose build "${AGENTS[0]}"
docker compose up -d --force-recreate "${AGENTS[@]}"

# s6 does not forward cont-init output to `docker logs`, so wait for the bus connection (~15-40 s after boot).
. scripts/lib.sh
echo "Waiting for the agents to finish booting..."
declare -A connected
for a in "${AGENTS[@]}"; do connected[$a]=$(wait_connected "$a" 60) || connected[$a]=NO; done

fail=0
for a in "${AGENTS[@]}"; do
  c="ioc_direct_spoke_$a"
  soul_ok=$(docker exec "$c" sh -c "cmp -s /opt/data/SOUL.md /opt/agent-def/$a/SOUL.md && echo yes || echo NO")
  lib_ok=$(docker exec "$c" sh -c "[ -f /opt/data/plugins/ioc_protocol/_vendor/concord-0.2/concord-receiver/scripts/concord_receiver.py ] && [ -f /opt/data/plugins/ioc_protocol/_vendor/accord/accord-receiver.SKILL.md ] && echo yes || echo NO")
  id=$(docker exec "$c" sh -c "grep -E '^ +agent: ' /opt/data/config.yaml | head -1 | awk '{print \$2}'")
  printf '%-13s SOUL.md matches repo: %-3s  protocol files: %-3s  agent id: %-13s  bus connected: %s\n' "$a" "$soul_ok" "$lib_ok" "$id" "${connected[$a]}"
  [ "$soul_ok" = yes ] && [ "$lib_ok" = yes ] && [ "$id" = "$a" ] && [ "${connected[$a]}" != NO ] || fail=1
done
exit $fail
