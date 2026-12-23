#!/usr/bin/env bash
# Stop this stack, then SCOPE if SCOPE_DIR is set in .env (the one scripts/up.sh started). Data is kept: the
# agents' memory, the bridge state and SCOPE's stored sessions are in volumes, which this never removes.
# Persona agents that scripts/run_scenario.sh started are stopped too, whatever the scenario (--remove-orphans).
#
#   scripts/down.sh                     # stop both
#   scripts/down.sh --keep-scope        # stop this stack only, leave SCOPE running
set -uo pipefail
cd "$(dirname "$0")/.."

keep_scope=0
[ "${1:-}" = "--keep-scope" ] && keep_scope=1

scope_dir="${SCOPE_DIR:-}"
if [ -z "$scope_dir" ] && [ -f .env ]; then
  scope_dir=$(grep -E '^SCOPE_DIR=' .env | tail -1 | cut -d= -f2- | sed -e 's/[[:space:]]#.*$//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/")
fi

docker compose down --remove-orphans
rc=$?
if [ -n "$scope_dir" ] && [ $keep_scope -eq 0 ]; then
  echo "Stopping SCOPE ($scope_dir/deploy/docker-compose)..."
  (cd "$scope_dir/deploy/docker-compose" && docker compose --profile full down) || rc=1
fi
exit $rc
