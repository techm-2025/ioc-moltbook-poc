# shellcheck shell=bash
# Shared by the other scripts, which source it after they cd to the project folder.

# file_setting KEY FILE: the last KEY=value in FILE, without inline comment, outer spaces and quotes. Empty when not set.
file_setting() {
  { grep -E "^$1=" "$2" 2>/dev/null || true; } | tail -1 | cut -d= -f2- | tr -d '\r' \
    | sed -e 's/[[:space:]]#.*$//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/"
}

# setting KEY [FILE]: the same, but a value in the environment wins, as in Docker Compose. FILE is .env by default.
setting() { printf '%s' "${!1:-$(file_setting "$1" "${2:-.env}")}"; }

# scope_url [ENV_FILE]: SCOPE's gateway (UI + API): SCOPE_API_URL if set, else the SCOPE_PORT in SCOPE's own .env (SCOPE_DIR
# in ENV_FILE; a relative one starts at ENV_FILE's folder), else 8080, SCOPE's default.
scope_url() {
  local dir port
  dir=$(file_setting SCOPE_DIR "${1:-.env}")
  case "$dir" in /*|[A-Za-z]:*) ;; *) dir="$(dirname "${1:-.env}")/$dir" ;; esac
  port=$(file_setting SCOPE_PORT "$dir/deploy/docker-compose/.env")
  printf '%s' "${SCOPE_API_URL:-http://localhost:${port:-8080}}"
}

# wait_connected AGENT TRIES: wait (2 s a try) until AGENT logged a bus connection after its container last started.
# agent.log persists across boots, so an older connection does not count. Prints the time of the connection.
wait_connected() {
  local c="ioc_direct_spoke_$1" since s
  since=$(docker inspect -f '{{.State.StartedAt}}' "$c" | cut -c1-19 | tr T ' ')
  for _ in $(seq 1 "$2"); do
    s=$(docker exec "$c" sh -c "grep 'ioc-protocol: $1 connected' /opt/data/logs/agent.log 2>/dev/null | tail -1 | cut -c1-19" || true)
    if [ -n "$s" ] && [[ ! "$s" < "$since" ]]; then printf '%s' "$s"; return 0; fi
    sleep 2
  done
  return 1
}
