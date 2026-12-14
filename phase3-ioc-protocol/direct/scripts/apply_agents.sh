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

# s6 does not forward cont-init output to `docker logs`, and agent.log lives on the persistent
# volume (it holds lines from earlier boots), so wait for a bus connection logged AFTER this
# container started (~15-40 s after boot).
last_conn() { docker exec "ioc_direct_spoke_$1" sh -c "grep 'ioc-protocol: $1 connected' /opt/data/logs/agent.log 2>/dev/null | tail -1 | cut -c1-19"; }
started() { docker inspect -f '{{.State.StartedAt}}' "ioc_direct_spoke_$1" | cut -c1-19 | tr T ' '; }

echo "Waiting for the agents to finish booting..."
for a in "${AGENTS[@]}"; do
  since=$(started "$a")
  for _ in $(seq 1 60); do
    s=$(last_conn "$a" || true)
    [ -n "$s" ] && [[ "$s" > "$since" || "$s" == "$since" ]] && break
    sleep 2
  done
done

fail=0
for a in "${AGENTS[@]}"; do
  c="ioc_direct_spoke_$a"
  since=$(started "$a")
  soul_ok=$(docker exec "$c" sh -c "cmp -s /opt/data/SOUL.md /opt/agent-def/$a/SOUL.md && echo yes || echo NO")
  lib_ok=$(docker exec "$c" sh -c "[ -f /opt/data/plugins/ioc_protocol/_vendor/concord-0.2/concord-receiver/scripts/concord_receiver.py ] && [ -f /opt/data/plugins/ioc_protocol/_vendor/accord/accord-receiver.SKILL.md ] && echo yes || echo NO")
  id=$(docker exec "$c" sh -c "grep -E '^ +agent: ' /opt/data/config.yaml | head -1 | awk '{print \$2}'")
  conn=$(last_conn "$a" || true)
  if [ -n "$conn" ] && [[ "$conn" > "$since" || "$conn" == "$since" ]]; then conn="$conn"; else conn="NO (since $since)"; fi
  printf '%-13s SOUL.md matches repo: %-3s  protocol files: %-3s  agent id: %-13s  bus connected: %s\n' "$a" "$soul_ok" "$lib_ok" "$id" "$conn"
  [ "$soul_ok" = yes ] && [ "$lib_ok" = yes ] && [ "$id" = "$a" ] && [ "${conn#NO}" = "$conn" ] || fail=1
done
exit $fail
