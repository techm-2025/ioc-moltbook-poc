#!/usr/bin/env bash
# Start the whole stack (and SCOPE first, if SCOPE_DIR is set), wait until it is set up and verified,
# then print the health report and the list of UIs / dashboards to open.
#
#   scripts/up.sh                       # = docker compose up -d --build --wait, then the report
#   scripts/up.sh --no-watch            # everything but the bridge watcher (it posts PUBLICLY on Moltbook);
#                                       # run topics by hand: docker compose run --rm --no-deps bridge process <id> --no-publish
#   scripts/up.sh --restart-scope       # start/rebuild SCOPE even when it is already running
#   scripts/up.sh --wait-timeout 600    # any other argument goes to `docker compose up`
#
# SCOPE: set SCOPE_DIR in .env to a checkout of github.com/ioc-project/scope (stock SCOPE) (the folder holding
# deploy/docker-compose), relative to this folder or absolute, pinned to exactly commit a116325 (full sha in
# SCOPE_REF below; this stack is tested against this commit -- its backend uv.lock pins the cognition-protocols
# metrics code at 45dd6cf, and a different SCOPE commit could pin a different one). A checkout on any other
# commit is refused with a message below, and this script never fetches, pulls or checks it out itself -- fix
# the checkout by hand, or set SCOPE_REF to the commit you deliberately want. SCOPE then starts first as its
# own Compose project (scope-compose, with its own .env and volumes, so its stored sessions are kept) -- unless it
# is already running and answering, in which case it is left as it is (pass --restart-scope to start it anyway) --
# built from source (at this pinned commit its released images don't cover every service any more -- its
# compose file's failure-detection and ui-lite services have no published image under either name), with its
# own FF_COGNITION_PROTOCOLS turned on (shows the Cognition Protocols tab, which lists this stack's ACCORD/CONCORD
# runs) and FF_COGNITIVE_OBSERVABILITY turned on (the separate cognitive-failures view; see docs/SCOPE.md); this
# stack starts once SCOPE's collector and API answer. Point the spans at it
# with OTLP_HTTP_ENDPOINT=http://host.docker.internal:4318. Leave SCOPE_DIR empty to start this stack alone.
# Stop both with scripts/down.sh.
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
restart_scope=0
args=()
for a in "$@"; do
  case "$a" in
    --no-watch) watch=0 ;;
    --restart-scope) restart_scope=1 ;;
    *) args+=("$a") ;;
  esac
done

# --------------------------------------------------------------------------- SCOPE (optional)
scope_dir=$(setting SCOPE_DIR)
if [ -z "$scope_dir" ] && [ $restart_scope -eq 1 ]; then
  echo "--restart-scope: SCOPE is not enabled (SCOPE_DIR is empty in .env), so there is no SCOPE to restart."
  echo "Starting only the ioc-protocol-direct stack."
  echo
fi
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
  # Pinned to one exact commit (not "at or after"): a different SCOPE commit can pin a different
  # cognition-protocols commit in its own backend uv.lock, which would silently change the metrics this
  # stack's runs are checked against. Read-only: never fetches, pulls or checks out the clone -- fix the
  # checkout by hand (or set SCOPE_REF deliberately), then run again.
  scope_ref=$(setting SCOPE_REF); scope_ref=${scope_ref:-a11632530884ea5f44cb87692391b14bb64d75c4}
  scope_head=$(git -C "$scope_dir" rev-parse HEAD 2>/dev/null)
  if [ -z "$scope_head" ]; then
    echo "SCOPE_DIR=$scope_dir does not look like a git checkout (git -C \"$scope_dir\" rev-parse HEAD failed)." >&2
    echo "Fix SCOPE_DIR in .env, or re-clone SCOPE there, then run again." >&2
    exit 1
  fi
  scope_pin=$(git -C "$scope_dir" rev-parse "$scope_ref" 2>/dev/null)
  if [ "$scope_head" != "$scope_pin" ]; then
    echo "SCOPE_DIR=$scope_dir is not on the pinned SCOPE commit:" >&2
    echo "  it is on:  $scope_head" >&2
    echo "  pinned to: $scope_ref  (SCOPE_REF in .env; defaults to the commit this stack is tested against)" >&2
    echo "Fix it with:" >&2
    echo "  git -C \"$scope_dir\" fetch origin && git -C \"$scope_dir\" checkout $scope_ref   # a detached HEAD" >&2
    echo "or, if you deliberately want a different SCOPE commit, set SCOPE_REF in .env to it and run again." >&2
    exit 1
  fi
  # Both stacks default to host port 8080 (the bus viewer and SCOPE's gateway).
  bus_port=$(setting BUS_PORT); bus_port=${bus_port:-8090}
  gw_port=$(cd "$compose_dir" && setting SCOPE_PORT); gw_port=${gw_port:-8080}
  if [ "$bus_port" = "$gw_port" ]; then
    echo "BUS_PORT and SCOPE's SCOPE_PORT are both $bus_port. Set another BUS_PORT in .env (e.g. BUS_PORT=8090)." >&2
    exit 1
  fi

  scope_port=$(cd "$compose_dir" && setting SCOPE_PORT); scope_port=${scope_port:-8080}
  otlp_port=$(cd "$compose_dir" && setting OTLP_HTTP_PORT); otlp_port=${otlp_port:-4318}
  scope_answers() {
    curl -s -o /dev/null --max-time 3 "http://localhost:$otlp_port/" &&
      [ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "http://localhost:$scope_port/api/v1/ui/applications")" = 200 ]
  }
  # SCOPE already up: every service of its full profile running, except one-shot jobs that exited cleanly
  # (clickhouse-setup), and its collector and API answering. Then it is left alone -- no rebuild, no restart.
  scope_is_up() {
    local svc state code missing=0
    while read -r svc; do
      read -r state code < <(cd "$compose_dir" &&
        docker compose --profile full ps -a --format '{{.State}} {{.ExitCode}}' "$svc" 2>/dev/null | head -1)
      case "$state" in
        running) ;;
        exited) [ "$code" = 0 ] || missing=1 ;;
        *) missing=1 ;;
      esac
    done < <(cd "$compose_dir" && docker compose --profile full config --services 2>/dev/null)
    [ $missing -eq 0 ] && scope_answers
  }

  if [ $restart_scope -eq 0 ] && scope_is_up; then
    echo "SCOPE is already running; leaving it as it is (pass --restart-scope to start or rebuild it anyway)."
  else
  branch=$(git -C "$scope_dir" branch --show-current 2>/dev/null || true)
  echo "Starting SCOPE from $compose_dir${branch:+ (branch $branch)}, built from source..."
  # This stack's bridge runs the real upstream ACCORD/CONCORD initiator scripts and records each run as an
  # l9-accord-initiator / l9-concord-initiator run_skill_script call, so stock SCOPE's cognition-protocols
  # worker lists them as enabled and activated: always on, not an opt-in flag.
  # SCOPE's cognition-protocols worker installs its metrics from GitHub (a git dependency in SCOPE's
  # backend/uv.lock). Builds inside Docker cannot always reach GitHub (e.g. behind a DNS-rewriting security
  # agent) while this host can, so: fetch exactly the commit the lock pins into .cache/ on this host, and
  # build that worker with SCOPE's own Dockerfile plus two lines that point git at the local copy.
  # SCOPE's checkout is not edited; the same commit is installed.
  cp_url=https://github.com/ioc-project/cognition-protocols.git
  cp_sha=$(grep -oE 'cognition-protocols\.git\?[^"]*#[0-9a-f]{40}' "$scope_dir/backend/uv.lock" | sed 's/.*#//' | sort -u)
  if [ "$(printf '%s\n' "$cp_sha" | grep -c .)" -ne 1 ]; then
    echo "Could not find one cognition-protocols commit in $scope_dir/backend/uv.lock (found: ${cp_sha:-none})." >&2
    exit 1
  fi
  cache=$PWD/.cache
  cp_dir=$cache/cognition-protocols-$cp_sha
  if ! git -C "$cp_dir" cat-file -e "$cp_sha^{commit}" 2>/dev/null; then
    echo "Fetching cognition-protocols $cp_sha (the commit SCOPE's lock file pins) into $cp_dir..."
    rm -rf "$cp_dir" && git init -q "$cp_dir" &&
      git -C "$cp_dir" fetch -q --depth 1 "$cp_url" "$cp_sha" &&
      git -C "$cp_dir" update-ref refs/heads/main "$cp_sha" &&
      git -C "$cp_dir" config uploadpack.allowAnySHA1InWant true ||
      { echo "Could not fetch $cp_url at $cp_sha on this host." >&2; exit 1; }
  fi
  worker_df=$scope_dir/backend/workers/cognition-protocols-worker/deploy/docker/Dockerfile
  sync_line='RUN uv sync --package cognition-protocols-worker'
  if ! grep -q "^$sync_line" "$worker_df"; then
    echo "$worker_df has no '$sync_line' line any more; update the local-metrics build step in up.sh." >&2
    exit 1
  fi
  awk -v line="$sync_line" -v url="$cp_url" 'index($0, line) == 1 {
      print "COPY --from=cognition_protocols . /src/cognition-protocols"
      print "RUN git config --global url.\"file:///src/cognition-protocols\".insteadOf \"" url "\""
    } { print }' "$worker_df" > "$cache/cognition-protocols-worker.Dockerfile"
  cat > "$cache/scope-local-metrics.yml" <<EOF
services:
  cognition-protocols:
    build:
      dockerfile: $cache/cognition-protocols-worker.Dockerfile
      additional_contexts:
        cognition_protocols: $cp_dir
EOF
  # --profile full: SCOPE's full UI (the one with the Cognition Protocols tab); without a profile no UI starts.
  (cd "$compose_dir" && FF_COGNITION_PROTOCOLS=true FF_COGNITIVE_OBSERVABILITY=true \
     docker compose -f docker-compose.yml -f "$cache/scope-local-metrics.yml" --profile full up -d --build) ||
    { echo "SCOPE failed to start." >&2; exit 1; }
  fi

  echo "Waiting for SCOPE's collector (:$otlp_port) and API (:$scope_port)..."
  ready=0
  for _ in $(seq 1 90); do
    if scope_answers; then ready=1; break; fi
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
# A fresh stack-health on every run: an old one keeps its "all passed" marker for a few seconds after the
# agents are recreated, so `up --wait` would return while they are still booting. A new one starts with no
# marker (and a 300 s grace period), so --wait returns only after a full pass against the containers as they
# are now. It is a light container (a bash loop); the agents themselves are not touched by this.
docker compose rm -sf stack-health >/dev/null 2>&1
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

# SCOPE's links, when SCOPE was started (or found running) above. Its databases' ports are bound to 127.0.0.1.
if [ -n "$scope_dir" ]; then
  neo4j_port=$(cd "$compose_dir" && setting NEO4J_HTTP_PORT); neo4j_port=${neo4j_port:-7474}
  rabbit_port=$(cd "$compose_dir" && setting RABBITMQ_MANAGEMENT_PORT); rabbit_port=${rabbit_port:-15672}
  echo
  echo "SCOPE"
  printf '  %-34s %s\n' "SCOPE dashboard" "http://localhost:$scope_port   (open a session: Cognition Protocols tab)"
  printf '  %-34s %s\n' "OTLP collector (traces in)" "http://localhost:$otlp_port/v1/traces   (an endpoint, not a web page)"
  printf '  %-34s %s\n' "Neo4j browser (knowledge graph)" "http://localhost:$neo4j_port   (login: NEO4J_AUTH in SCOPE's .env)"
  printf '  %-34s %s\n' "RabbitMQ management (queues)" "http://localhost:$rabbit_port  (login: SCOPE's .env)"
fi

if [ $rc -ne 0 ]; then
  echo
  echo "docker compose up failed (exit $rc). Fix the [FAIL] items above; full log: docker compose logs stack-health"
fi
exit $rc
