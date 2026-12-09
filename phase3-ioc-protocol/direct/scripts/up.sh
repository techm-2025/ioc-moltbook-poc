#!/usr/bin/env bash
# Start the whole stack (and SCOPE first, if SCOPE_DIR is set), wait until it is set up and verified,
# then print the health report and the list of UIs / dashboards to open.
#
#   scripts/up.sh                       # = docker compose up -d --build --wait, then the report
#   scripts/up.sh --no-watch            # everything but the bridge watcher (it posts PUBLICLY on Moltbook);
#                                       # run topics by hand: docker compose run --rm --no-deps bridge process <id> --no-publish
#   scripts/up.sh --build-scope         # also rebuild SCOPE's images from its checkout (after pulling or editing it)
#   scripts/up.sh --wait-timeout 600    # any other argument goes to `docker compose up`
#
# SCOPE: set SCOPE_DIR in .env to a SCOPE checkout (a plain clone of github.com/ioc-project/scope: stock SCOPE) (the folder holding deploy/docker-compose), relative to this
# folder or absolute. SCOPE then starts first as its own Compose project (scope-compose, with its own .env and
# volumes, so its stored sessions are kept), and this stack starts once SCOPE's collector and API answer. Point
# the spans at it with OTLP_HTTP_ENDPOINT=http://host.docker.internal:4318. Leave SCOPE_DIR empty to start
# this stack alone. Stop both with scripts/down.sh.
#
# Why a script: in detached mode (-d) Docker Compose prints only container states, never container
# output, so the report that the stack-health container prints is not shown by `docker compose up -d`.
# It is always available afterwards with: docker compose logs stack-health
set -uo pipefail
cd "$(dirname "$0")/.."

# A value from the environment, else from .env (first `KEY=value`, inline comment and quotes removed).
setting() {
  local v="${!1:-}"
  if [ -z "$v" ] && [ -f .env ]; then
    v=$(grep -E "^$1=" .env | tail -1 | cut -d= -f2- | sed -e 's/[[:space:]]#.*$//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/")
  fi
  printf '%s' "$v"
}

watch=1
build_scope=0
args=()
for a in "$@"; do
  case "$a" in
    --no-watch) watch=0 ;;
    --build-scope) build_scope=1 ;;
    *) args+=("$a") ;;
  esac
done

# --------------------------------------------------------------------------- SCOPE (optional)
scope_dir=$(setting SCOPE_DIR)
if [ -n "$scope_dir" ]; then
  compose_dir="$scope_dir/deploy/docker-compose"
  if [ ! -f "$compose_dir/docker-compose.yml" ]; then
    echo "SCOPE_DIR=$scope_dir: no deploy/docker-compose/docker-compose.yml there. Fix SCOPE_DIR in .env or leave it empty." >&2
    exit 1
  fi
  if [ ! -f "$compose_dir/.env" ]; then
    echo "SCOPE has no $compose_dir/.env yet: copy .env.template there and fill it in (LLM gateway, passwords)." >&2
    exit 1
  fi
  # A Windows checkout (core.autocrlf) gives shell scripts CRLF endings, and SCOPE's containers then fail to start.
  # (Counted with tr: Git Bash's grep matches a lone CR pattern in every file.)
  crlf=$(cd "$scope_dir" && for f in deploy/docker-compose/scripts/*.sh backend/*/deploy/docker/*.sh backend/workers/*/deploy/docker/*.sh; do
           [ -f "$f" ] && [ "$(tr -cd '\r' < "$f" | wc -c)" -gt 0 ] && echo "$f"
         done)
  if [ -n "$crlf" ]; then
    echo "These SCOPE scripts have Windows (CRLF) line endings, which breaks their containers:" >&2
    printf '  %s\n' $crlf >&2
    echo "Convert them first, e.g. in $scope_dir: sed -i 's/\r\$//' <file>, then run again with --build-scope." >&2
    echo "To keep it from coming back on this clone: echo '*.sh text eol=lf' >> .git/info/attributes" >&2
    exit 1
  fi

  # Both stacks default to host port 8080 (the bus viewer and SCOPE's gateway).
  bus_port=$(setting BUS_PORT); bus_port=${bus_port:-8090}
  gw_port=$(cd "$compose_dir" && setting SCOPE_PORT); gw_port=${gw_port:-8080}
  if [ "$bus_port" = "$gw_port" ]; then
    echo "BUS_PORT and SCOPE's SCOPE_PORT are both $bus_port. Set another BUS_PORT in .env (e.g. BUS_PORT=8090)." >&2
    exit 1
  fi

  branch=$(git -C "$scope_dir" branch --show-current 2>/dev/null || true)
  # Stock SCOPE detects ACCORD/CONCORD only from `l9-*` skill calls, which these runs do not make, so its Cognition
  # Protocols tab would always be empty: hide it with SCOPE's own UI flag (FF_COGNITION_PROTOCOLS) unless asked.
  protocols_tab=$(setting SCOPE_COGNITION_PROTOCOLS_TAB); protocols_tab=${protocols_tab:-false}
  echo "Starting SCOPE from $compose_dir${branch:+ (branch $branch)} (Cognition Protocols tab: $protocols_tab)..."
  if [ $build_scope -eq 1 ]; then
    (cd "$compose_dir" && FF_COGNITION_PROTOCOLS=$protocols_tab docker compose up -d --build) || { echo "SCOPE failed to start." >&2; exit 1; }
  else
    (cd "$compose_dir" && FF_COGNITION_PROTOCOLS=$protocols_tab docker compose up -d) || { echo "SCOPE failed to start." >&2; exit 1; }
  fi

  scope_port=$(cd "$compose_dir" && setting SCOPE_PORT); scope_port=${scope_port:-8080}
  otlp_port=$(cd "$compose_dir" && setting OTLP_HTTP_PORT); otlp_port=${otlp_port:-4318}
  echo "Waiting for SCOPE's collector (:$otlp_port) and API (:$scope_port)..."
  ready=0
  for _ in $(seq 1 90); do
    if curl -s -o /dev/null --max-time 3 "http://localhost:$otlp_port/" &&
       [ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "http://localhost:$scope_port/api/v1/ui/applications")" = 200 ]; then
      ready=1; break
    fi
    sleep 4
  done
  if [ $ready -eq 0 ]; then
    echo "SCOPE did not answer within 6 minutes. Check: (cd \"$compose_dir\" && docker compose ps -a)" >&2
    exit 1
  fi
  echo "SCOPE is up: dashboard http://localhost:$scope_port , collector http://localhost:$otlp_port"
  [ -z "$(setting OTLP_HTTP_ENDPOINT)" ] &&
    echo "Note: OTLP_HTTP_ENDPOINT is empty in .env, so this stack sends SCOPE nothing. Set it to http://host.docker.internal:$otlp_port"
  echo
fi

# --------------------------------------------------------------------------- this stack
services=()
if [ $watch -eq 0 ]; then
  mapfile -t services < <(docker compose config --services | grep -vx bridge)
  docker compose build bridge || exit 1          # built for manual runs, not started
  echo "Leaving the bridge watcher off (--no-watch)."
fi
docker compose up -d --build --wait "${args[@]}" "${services[@]}"
rc=$?

# The latest report block (stack-health prints one whenever the result changes).
report=$(docker compose logs --no-log-prefix stack-health 2>/dev/null \
  | awk '/^===== /{buf=""} {buf=buf $0 "\n"} END{printf "%s", buf}')

echo
if [ -n "$report" ]; then
  printf '%s\n' "$report"
else
  echo "No health report yet: stack-health did not start (a service it waits for failed)."
  echo "Check:  docker compose ps -a ; docker compose logs bus ; docker compose logs bridge"
fi

if [ $rc -ne 0 ]; then
  echo
  echo "docker compose up failed (exit $rc). Fix the [FAIL] items above; full log: docker compose logs stack-health"
fi
exit $rc
