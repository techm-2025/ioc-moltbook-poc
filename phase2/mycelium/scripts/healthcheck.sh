#!/usr/bin/env bash
# Health check for the whole stack: containers, Mycelium (SLIM + backend + frontend), the 4 Hermes
# agents (gateway, room connection, dashboard login), the LLM proxy and the 5 Moltbook API keys.
# Ends with the list of UIs / dashboards / APIs you can open.
#
# On the host:
#   scripts/healthcheck.sh             # check once
#   scripts/healthcheck.sh --wait      # retry until everything passes (default timeout 180 s)
#   scripts/healthcheck.sh --wait 300  # custom timeout in seconds
#
# Inside Docker (the `stack-health` service in docker-compose.yml runs this automatically):
#   healthcheck.sh --watch             # re-check every HC_INTERVAL s (default 60), print the report
#                                      # whenever the result changes, and mark the container healthy
#                                      # (/tmp/stack-healthy) while everything passes.
#   `docker compose up -d --wait` therefore returns only once the whole stack is verified.
#
# Exit code 0 = all checks passed, 1 = at least one failed. Host mode needs bash, curl and docker
# (Linux, macOS, WSL or Git Bash). Secrets are never printed.
set -uo pipefail

MODE=once; TIMEOUT=180
case "${1:-}" in
  --wait)  MODE=wait;  [ -n "${2:-}" ] && TIMEOUT="$2" ;;
  --watch) MODE=watch ;;
  "") ;;
  *) echo "usage: $0 [--wait [seconds] | --watch]" >&2; exit 2 ;;
esac

if [ "$MODE" = watch ]; then
  # Container mode: settings come from the compose environment; services are reached by name.
  IN_DOCKER=1
else
  IN_DOCKER=0
  cd "$(dirname "$0")/.."
  [ -f .env ] || { echo "No .env found in $(pwd); copy .env.example to .env first." >&2; exit 1; }
  set -a; # shellcheck disable=SC1091
  . ./.env >/dev/null 2>&1; set +a
fi

BACKEND_PORT="${MYCELIUM_BACKEND_PORT:-8000}"
UI_PORT="${MYCELIUM_UI_PORT:-3000}"
SLIM_PORT="${MYCELIUM_SLIM_PORT:-46357}"
ROOM="${MYCELIUM_ROOM:-moltbook-mycelium-demo}"
DASH_USER="${HERMES_DASHBOARD_USER:-admin}"
AGENTS=(financeguard careermax studentlife riskanalyst)
agent_port() {  # host port of an agent's dashboard
  case "$1" in
    financeguard) echo "${FINANCEGUARD_PORT:-8641}" ;;
    careermax)    echo "${CAREERMAX_PORT:-8645}" ;;
    studentlife)  echo "${STUDENTLIFE_PORT:-8643}" ;;
    riskanalyst)  echo "${RISKANALYST_PORT:-8644}" ;;
  esac
}

if [ $IN_DOCKER = 1 ]; then
  BACKEND_URL=http://ioc-protocol-mycelium-backend:8000
  UI_URL=http://ioc-protocol-mycelium-frontend:3000
  agent_url() { echo "http://$1:9119"; }            # compose service name, container port
  where() { echo "$1"; }
  # The frontend refuses requests whose Host isn't loopback/an IP (ui.public_host) — a container
  # DNS name like ioc-protocol-mycelium-frontend gets HTTP 421. Resolve to its IP for the healthcheck only.
  ui_check_url() { ip=$(getent hosts ioc-protocol-mycelium-frontend 2>/dev/null | awk '{print $1}'); echo "http://${ip:-ioc-protocol-mycelium-frontend}:3000"; }
else
  BACKEND_URL=http://127.0.0.1:$BACKEND_PORT
  UI_URL=http://127.0.0.1:$UI_PORT
  agent_url() { echo "http://127.0.0.1:$(agent_port "$1")"; }
  where() { echo "$1 (:$(agent_port "$1"))"; }
  ui_check_url() { echo "$UI_URL"; }
fi

if [ -t 1 ]; then G=$'\e[32m'; R=$'\e[31m'; Y=$'\e[33m'; B=$'\e[1m'; N=$'\e[0m'; else G=; R=; Y=; B=; N=; fi
FAILS=0; QUIET=0
ok()   { [ $QUIET = 1 ] || printf '  %s[ OK ]%s %s\n' "$G" "$N" "$1"; }
bad()  { FAILS=$((FAILS+1)); [ $QUIET = 1 ] || printf '  %s[FAIL]%s %s\n         %s-> %s%s\n' "$R" "$N" "$1" "$Y" "$2" "$N"; }
hdr()  { [ $QUIET = 1 ] || printf '\n%s%s%s\n' "$B" "$1" "$N"; }
get()  { curl -s -m 5 "$@" 2>/dev/null; }
code() { curl -s -m 5 -o /dev/null -w '%{http_code}' "$@" 2>/dev/null; }
json_escape() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'; }
# LLM /models probe: from the host via docker exec in the given container, in Docker directly.
llm_probe() {  # llm_probe <container> <url var> <key var>
  if [ $IN_DOCKER = 1 ]; then
    curl -s -m 8 -o /dev/null -w '%{http_code}' "${!2:-}/models" -H "Authorization: Bearer ${!3:-}" 2>/dev/null
  else
    docker exec "$1" sh -c "curl -s -m 8 -o /dev/null -w '%{http_code}' \"\$$2/models\" -H \"Authorization: Bearer \$$3\"" 2>/dev/null
  fi
}

run_checks() {
  FAILS=0

  if [ $IN_DOCKER = 0 ]; then
    hdr "1. Containers"
    for c in ioc-protocol-mycelium-slim ioc-protocol-mycelium-backend ioc-protocol-mycelium-frontend \
             ioc-protocol-hermes-financeguard ioc-protocol-hermes-careermax ioc-protocol-hermes-studentlife ioc-protocol-hermes-riskanalyst \
             ioc-protocol-bridge; do
      st=$(docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}-{{end}} {{.RestartCount}}' "$c" 2>/dev/null)
      if [ "$c" = ioc-protocol-bridge ] && [ -z "$st" ]; then
        ok "$(printf '%-30s off (the public watcher is opt-in: scripts/up.sh --with-watch)' "$c")"; continue
      fi
      if [ -z "$st" ]; then bad "$c" "container not found; run: docker compose up -d"; continue; fi
      read -r state health restarts <<<"$st"
      if [ "$state" = running ] && { [ "$health" = healthy ] || [ "$health" = - ]; }; then
        ok "$(printf '%-30s running%s' "$c" "$([ "$health" = - ] || echo ", $health")$([ "$restarts" = 0 ] || echo ", restarts=$restarts")")"
      else
        bad "$c is $state/$health" "docker logs --tail 50 $c"
      fi
    done
    for c in ioc-protocol-mycelium-data-init ioc-protocol-mycelium-setup; do
      st=$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}}' "$c" 2>/dev/null)
      [ "$st" = "exited 0" ] && ok "$(printf '%-30s exited 0 (one-shot, expected)' "$c")" \
                             || bad "$c: ${st:-missing}" "docker logs $c"
    done
  fi

  hdr "2. Mycelium"
  h=$(get "$BACKEND_URL/health")
  if printf '%s' "$h" | grep -qE '"status":"(ok|degraded)".*"service":"mycelium-backend"'; then
    ok "Backend /health reachable (version $(printf '%s' "$h" | grep -o '"version":"[^"]*"' | head -1 | cut -d'"' -f4))"
    for part in storage embedding llm; do
      printf '%s' "$h" | grep -q "\"$part\":{\"status\":\"ok\"" && ok "  backend $part: ok" \
        || bad "  backend $part not ok" "curl -s localhost:$BACKEND_PORT/health  (check LLM_* vars in .env)"
    done
    printf '%s' "$h" | grep -q '"slim_enabled":true' && ok "  SLIM coordination fabric wired" \
      || bad "  SLIM coordination fabric not wired" "docker compose logs --tail 50 mycelium-slim mycelium-backend"
  else bad "Backend /health not ok" "docker compose logs --tail 50 mycelium-backend"; fi

  r=$(get "$BACKEND_URL/api/rooms/$ROOM")
  if printf '%s' "$r" | grep -q "\"name\":\"$ROOM\""; then ok "Room '$ROOM' exists"
  else bad "Room '$ROOM' does not exist" "docker compose up -d mycelium-setup ; docker compose logs mycelium-setup"; fi

  a=$(get "$BACKEND_URL/api/rooms/$ROOM/agents")
  missing=()
  for h2 in "${AGENTS[@]}"; do printf '%s' "$a" | grep -q "\"handle\":\"$h2\"" || missing+=("$h2"); done
  if [ "${#missing[@]}" = 0 ]; then ok "All 4 agent handles registered in '$ROOM'"
  else bad "Agent handle(s) not registered: ${missing[*]}" "docker compose up -d mycelium-setup ; docker compose logs mycelium-setup"; fi

  # Engines are registered via POST /engines (write-only; no GET) but show up on the room's
  # /agents list with adapter "engine" — the same response $a already holds above.
  printf '%s' "$a" | grep -q '"handle":"conductor".*"adapter":"engine"' && ok "conductor engine registered in '$ROOM'" \
    || bad "conductor engine not registered in '$ROOM'" "docker compose up -d mycelium-setup ; docker compose logs mycelium-setup"

  [ "$(code "$(ui_check_url)/")" = 200 ] && ok "Frontend UI responds (host port $UI_PORT)" \
    || bad "Frontend UI not reachable (host port $UI_PORT)" "docker compose logs --tail 50 mycelium-frontend"

  hdr "3. Hermes agents"
  body="{\"provider\":\"basic\",\"username\":\"$(json_escape "$DASH_USER")\",\"password\":\"$(json_escape "${HERMES_DASHBOARD_PASSWORD:-}")\"}"
  for a in "${AGENTS[@]}"; do
    u=$(agent_url "$a"); s=$(get "$u/api/status")
    if [ -z "$s" ]; then bad "$(where "$a"): dashboard not reachable" "docker compose logs --tail 50 $a"; continue; fi
    printf '%s' "$s" | grep -q '"overall":"ok"' && ok "$(where "$a") overall ok, gateway running" \
      || bad "$(where "$a") status not ok" "curl -s localhost:$(agent_port "$a")/api/status ; docker compose logs --tail 50 $a"
    printf '%s' "$s" | grep -q '"mycelium-room":{"state":"connected"' && ok "  $a connected to Mycelium room" \
      || bad "  $a not connected to the Mycelium room" "room missing or backend down; then scripts/apply_agents.sh $a"
    lc=$(code -H 'Content-Type: application/json' --data "$body" "$u/auth/password-login")
    [ "$lc" = 200 ] && ok "  $a dashboard login works (user '$DASH_USER')" \
      || bad "  $a dashboard login failed (HTTP $lc)" "check HERMES_DASHBOARD_USER/PASSWORD in .env, then docker compose up -d"
  done

  hdr "4. LLM proxy (from inside Docker)"
  lb=$(llm_probe ioc-protocol-mycelium-backend LLM_BASE_URL LLM_API_KEY)
  [ "$lb" = 200 ] && ok "LLM_BASE_URL reachable with LLM_API_KEY (backend)" \
    || bad "LLM_BASE_URL not usable from Docker (HTTP ${lb:-none})" "check LLM_BASE_URL / LLM_API_KEY; use host.docker.internal, not localhost"
  la=$(llm_probe ioc-protocol-hermes-financeguard AGENT_LLM_BASE_URL CUSTOM_API_KEY)
  [ "$la" = 200 ] && ok "AGENT_LLM_BASE_URL reachable with CUSTOM_API_KEY (agents)" \
    || bad "AGENT_LLM_BASE_URL not usable from Docker (HTTP ${la:-none})" "check AGENT_LLM_BASE_URL / CUSTOM_API_KEY in .env"

  # Same call as `scripts/register_moltbook_accounts.py --status`: GET /agents/status per key.
  # Keys go only to Moltbook, are never printed, and must be present AND claimed.
  hdr "5. Moltbook API keys"
  MB_URL="${MOLTBOOK_BASE_URL:-https://www.moltbook.com/api/v1}"
  for pair in bridge:MOLTBOOK_API_KEY financeguard:MOLTBOOK_API_KEY_FINANCEGUARD careermax:MOLTBOOK_API_KEY_CAREERMAX \
              studentlife:MOLTBOOK_API_KEY_STUDENTLIFE riskanalyst:MOLTBOOK_API_KEY_RISKANALYST; do
    name=${pair%%:*}; var=${pair#*:}; key="${!var:-}"
    if [ -z "$key" ]; then bad "Moltbook $name: $var is not set" "run scripts/register_moltbook_accounts.py, or add the key to .env"; continue; fi
    resp=$(curl -s -m 8 -w '\n%{http_code}' "$MB_URL/agents/status" -H "Authorization: Bearer $key" 2>/dev/null)
    mc=${resp##*$'\n'}; mbody=${resp%$'\n'*}
    if [ "$mc" = 200 ] && printf '%s' "$mbody" | grep -q '"status":"claimed"'; then ok "Moltbook $name key valid, account claimed"
    elif [ "$mc" = 200 ]; then bad "Moltbook $name key valid but account not claimed" "open its claim URL, verify email, post the verification tweet"
    elif [ "$mc" = 401 ]; then bad "Moltbook $name key rejected (HTTP 401)" "$var is invalid or stale; fix it in .env"
    else bad "Moltbook $name check failed (HTTP ${mc:-none})" "Moltbook unreachable from here? curl -s $MB_URL/agents/status"; fi
  done
}

print_links() {
  printf '\n%sWhat you can open%s\n' "$B" "$N"
  printf '  %-34s %s\n' "Mycelium UI (rooms, sessions)" "http://localhost:$UI_PORT"
  printf '  %-34s %s\n' "Mycelium API docs (Swagger)" "http://localhost:$BACKEND_PORT/docs"
  printf '  %-34s %s\n' "Mycelium API health" "http://localhost:$BACKEND_PORT/health"
  printf '  %-34s %s\n' "Mycelium room (JSON)" "http://localhost:$BACKEND_PORT/api/rooms/$ROOM"
  for a in "${AGENTS[@]}"; do
    printf '  %-34s %s\n' "Hermes dashboard: $a" "http://localhost:$(agent_port "$a")   (status: /api/status)"
  done
  printf '  %-34s %s\n' "SLIM coordination fabric" "localhost:$SLIM_PORT  (no HTTP endpoint; see backend /health's coordination block)"
  printf '  Dashboard login: user %s, password = HERMES_DASHBOARD_PASSWORD in .env\n' "'$DASH_USER'"
  printf '  All ports are bound to 127.0.0.1 only.\n'
}

if [ "$MODE" = watch ]; then
  # Fast retries until the first full pass, then every HC_INTERVAL s. The report is printed to the
  # container log only when the set of failures changes, so `docker compose logs stack-health` stays short.
  MARKER=/tmp/stack-healthy; INTERVAL="${HC_INTERVAL:-60}"; last=unset
  fast_until=$(( $(date +%s) + 300 ))   # retry every 5 s for the first 5 min after boot
  rm -f "$MARKER"
  while :; do
    report=$(run_checks; echo "__FAILS=$FAILS")
    FAILS=${report##*__FAILS=}; report=${report%__FAILS=*}
    sig=$(printf '%s' "$report" | grep -F '[FAIL]')
    if [ "$sig" != "$last" ]; then
      printf '\n===== %s  stack health: %s =====\n' "$(date -u '+%Y-%m-%d %H:%M:%SZ')" \
        "$([ "$FAILS" = 0 ] && echo 'ALL CHECKS PASSED' || echo "$FAILS check(s) failing")"
      printf '%s\n' "$report"
      [ "$FAILS" = 0 ] && print_links
      last=$sig
    fi
    if [ "$FAILS" = 0 ]; then touch "$MARKER"; sleep "$INTERVAL"
    else rm -f "$MARKER"; [ "$(date +%s)" -lt "$fast_until" ] && sleep 5 || sleep "$INTERVAL"; fi
  done
fi

if [ "$MODE" = wait ]; then
  deadline=$(( $(date +%s) + TIMEOUT ))
  QUIET=1
  until run_checks; [ $FAILS = 0 ] || [ "$(date +%s)" -ge "$deadline" ]; do
    printf 'waiting: %d check(s) failing, retrying in 5 s...\n' "$FAILS"; sleep 5
  done
  QUIET=0
fi
run_checks
print_links
if [ $FAILS = 0 ]; then printf '\n%sAll checks passed.%s\n' "$G" "$N"; exit 0; fi
printf '\n%s%d check(s) failed.%s See docs/RUNBOOK.md (Troubleshooting).\n' "$R" "$FAILS" "$N"; exit 1
