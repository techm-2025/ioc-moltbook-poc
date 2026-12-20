#!/usr/bin/env bash
# Start the whole stack, wait until it is set up and verified, then print the health report and
# the list of UIs / dashboards to open.
#
#   scripts/up.sh                       # everything but the bridge watcher, then the report
#   scripts/up.sh --with-watch          # also start the bridge watcher: it posts PUBLICLY on Moltbook
#   scripts/up.sh --wait-timeout 600    # any other argument goes to `docker compose up`
#
# Without --with-watch the bridge is only built; run topics by hand (nothing is posted unless --publish):
#   docker compose run --rm bridge process <post_id>
#
# Why a script: in detached mode (-d) Docker Compose prints only container states, never container
# output, so the report that the stack-health container prints is not shown by `docker compose up -d`.
# It is always available afterwards with: docker compose logs stack-health
set -uo pipefail
cd "$(dirname "$0")/.."
. scripts/use_dotenv.sh   # .env wins over variables exported in your shell

watch=0
args=()
for a in "$@"; do
  case "$a" in
    --with-watch) watch=1 ;;
    *) args+=("$a") ;;
  esac
done

docker compose build bridge || exit 1    # built for manual runs; started only with --with-watch
if [ $watch -eq 1 ]; then
  echo "Starting the bridge watcher too (--with-watch): new topics will be answered PUBLICLY on Moltbook."
  docker compose --profile watch up -d --build --wait "${args[@]}"
else
  echo "Leaving the bridge watcher off (start it with --with-watch)."
  docker compose up -d --build --wait "${args[@]}"
fi
rc=$?

# The latest report block (stack-health prints one whenever the result changes).
report=$(docker compose logs --no-log-prefix stack-health 2>/dev/null \
  | awk '/^===== /{buf=""} {buf=buf $0 "\n"} END{printf "%s", buf}')

echo
if [ -n "$report" ]; then
  printf '%s\n' "$report"
else
  echo "No health report yet: stack-health did not start (a service it waits for failed)."
  echo "Check:  docker compose ps -a ; docker compose logs mycelium-setup ; docker compose logs mycelium-backend"
fi

if [ $rc -ne 0 ]; then
  echo
  echo "docker compose up failed (exit $rc). Fix the [FAIL] items above; full log: docker compose logs stack-health"
fi
exit $rc
