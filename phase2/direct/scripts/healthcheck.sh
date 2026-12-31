#!/usr/bin/env bash
# Health check for the whole stack: containers, the CONCORD bus, the Hermes agents (gateway,
# ioc-protocol platform, dashboard login), the LLM proxy and the Moltbook API keys. Ends with the list of
# UIs / dashboards / APIs you can open. The agents are the 4 stock ones, or those of a scenario (--scenario).
#
# On the host:
#   scripts/healthcheck.sh             # check once
#   scripts/healthcheck.sh --wait      # retry until everything passes (default timeout 180 s)
#   scripts/healthcheck.sh --wait 300  # custom timeout in seconds
#   scripts/healthcheck.sh --scenario <name>      # the persona agents of scenarios/<name> instead (also with --wait)
#
# Inside Docker (the `stack-health` service in docker-compose.yml runs this automatically):
#   healthcheck.sh --watch             # re-check every HC_INTERVAL s (default 10 s), mark the container
#                                      # healthy while everything passes, so `docker compose up -d --wait`
#                                      # knows when to return.
#
# Exit code 0 = all checks passed, 1 = at least one failed. Host mode needs bash, curl and docker
# (Linux, macOS, WSL or Git Bash). Secrets are never printed.
set -uo pipefail

MODE=once; TIMEOUT=180; SCENARIO=
usage() { echo "usage: $0 [--scenario NAME] [--wait [seconds]] | --watch" >&2; exit 2; }
while [ $# -gt 0 ]; do
  case "$1" in
    --wait)     MODE=wait; case "${2:-}" in ''|*[!0-9]*) ;; *) TIMEOUT="$2"; shift ;; esac ;;
    --watch)    MODE=watch ;;
    --scenario) [ -n "${2:-}" ] || usage; SCENARIO="$2"; shift ;;
    *) usage ;;
  esac
  shift
done
[ "$MODE" = watch ] && [ -n "$SCENARIO" ] && usage   # the stack-health container watches the stock stack only

if [ "$MODE" = watch ]; then
  # Container mode: settings come from the compose environment; services are reached by name.
  IN_DOCKER=1
else
  IN_DOCKER=0
  cd "$(dirname "$0")/.."
  [ -f .env ] || { echo "No .env found in $(pwd); copy .env.example to .env first." >&2; exit 1; }
  . scripts/lib.sh
  # Read, not run: .env is no shell script, and an unquoted value with a space or a $ would break or change here.
  for v in {UI,BUS}_PORT {FINANCEGUARD,CAREERMAX,STUDENTLIFE,RISKANALYST}_PORT HERMES_DASHBOARD_{USER,PASSWORD} MOLTBOOK_BASE_URL \
           MOLTBOOK_API_KEY{,_FINANCEGUARD,_CAREERMAX,_STUDENTLIFE,_RISKANALYST}; do
    x=$(file_setting "$v" .env); [ -z "$x" ] || printf -v "$v" '%s' "$x"
  done
fi

UI_PORT="${UI_PORT:-8090}"; BUS_PORT="${BUS_PORT:-8091}"
START="docker compose up -d"; APPLY="scripts/apply_agents.sh"
[ -n "$SCENARIO" ] && START="scripts/run_scenario.sh $SCENARIO --up-only" && APPLY="scripts/run_scenario.sh $SCENARIO --down, then --up-only"
DASH_USER="${HERMES_DASHBOARD_USER:-admin}"
AGENTS=(financeguard careermax studentlife riskanalyst)
if [ -n "$SCENARIO" ]; then
  AGENTS=()
  IFS=, read -r -a AGENTS <<<"$(sed -n 's/^AGENT_HANDLES=//p' "scenarios/$SCENARIO/scenario.env" 2>/dev/null | tail -1 | tr -d '[:space:]')"
  [ ${#AGENTS[@]} -gt 0 ] || { echo "no AGENT_HANDLES in scenarios/$SCENARIO/scenario.env" >&2; exit 2; }
fi
agent_port() {  # host port of an agent's dashboard
  case "$1" in
    financeguard) echo "${FINANCEGUARD_PORT:-8641}" ;;
    careermax)    echo "${CAREERMAX_PORT:-8645}" ;;
    studentlife)  echo "${STUDENTLIFE_PORT:-8643}" ;;
    riskanalyst)  echo "${RISKANALYST_PORT:-8644}" ;;
    *)            docker port "ioc_direct_spoke_$1" 9119 2>/dev/null | head -1 | sed 's/.*://' ;;   # a persona agent
  esac
}

if [ $IN_DOCKER = 1 ]; then
  BUS_URL=http://bus:8080; UI_URL=http://ui:8080
  agent_url() { echo "http://$1:9119"; }            # compose service name, container port
  where() { echo "$1"; }
else
  BUS_URL=http://127.0.0.1:$BUS_PORT; UI_URL=http://127.0.0.1:$UI_PORT
  agent_url() { echo "http://127.0.0.1:$(agent_port "$1")"; }
  where() { echo "$1 (:$(agent_port "$1"))"; }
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
    # A scenario run has no bridge container of its own: run_scenario.sh starts one for the run and removes it.
    for c in ioc_direct_bus ioc_direct_ui "${AGENTS[@]/#/ioc_direct_spoke_}" $([ -n "$SCENARIO" ] || echo ioc_direct_bridge); do
      st=$(docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}-{{end}} {{.RestartCount}}' "$c" 2>/dev/null)
      if [ "$c" = ioc_direct_bridge ]; then            # the watcher may be off on purpose, and starting it answers posts publicly
        case "$st" in ''|created*|exited*|paused*)
          ok "$c is not running: the watcher is off, new posts are not answered (see README.md, section 2)"; continue ;;
        esac
      fi
      if [ -z "$st" ]; then bad "$c" "container not found; run: $START"; continue; fi
      read -r state health restarts <<<"$st"
      if [ "$state" = running ] && { [ "$health" = healthy ] || [ "$health" = - ]; }; then
        ok "$(printf '%-30s running%s' "$c" "$([ "$health" = - ] || echo ", $health")$([ "$restarts" = 0 ] || echo ", restarts=$restarts")")"
      else
        bad "$c is $state/$health" "docker logs --tail 50 $c"
      fi
    done
  fi

  hdr "2. Bus and web page"
  h=$(get "$BUS_URL/health")
  if printf '%s' "$h" | grep -q '"ok":true'; then ok "Bus /health ok ($(printf '%s' "$h" | grep -o '"last":[0-9]*' | cut -d: -f2) messages so far)"
  else bad "Bus /health not ok" "docker compose logs --tail 50 bus"; fi
  [ "$(code "$UI_URL/")" = 200 ] && ok "Web page responds (host port $UI_PORT)" \
    || bad "Web page not reachable (host port $UI_PORT)" "docker compose logs --tail 50 ui"

  hdr "3. Hermes agents"
  body="{\"provider\":\"basic\",\"username\":\"$(json_escape "$DASH_USER")\",\"password\":\"$(json_escape "${HERMES_DASHBOARD_PASSWORD:-}")\"}"
  for a in "${AGENTS[@]}"; do
    u=$(agent_url "$a"); s=$(get "$u/api/status")
    if [ -z "$s" ]; then bad "$(where "$a"): dashboard not reachable" "docker logs --tail 50 ioc_direct_spoke_$a"; continue; fi
    printf '%s' "$s" | grep -q '"overall":"ok"' && ok "$(where "$a") overall ok, gateway running" \
      || bad "$(where "$a") status not ok" "curl -s localhost:$(agent_port "$a")/api/status ; docker logs --tail 50 ioc_direct_spoke_$a"
    printf '%s' "$s" | grep -q '"ioc-protocol":{"state":"connected"' && ok "  $a: ioc-protocol platform connected" \
      || bad "  $a: ioc-protocol platform not connected" "bus down, or the plugin failed to load; then $APPLY"
    lc=$(code -H 'Content-Type: application/json' --data "$body" "$u/auth/password-login")
    [ "$lc" = 200 ] && ok "  $a dashboard login works (user '$DASH_USER')" \
      || bad "  $a dashboard login failed (HTTP $lc)" "check HERMES_DASHBOARD_USER/PASSWORD in .env, then $START"
  done

  remote_section
}

# Sections 4 and 5 call services outside this machine. In --watch mode a passing result is reused for
# HC_REMOTE_INTERVAL s, so the 10-second local re-check does not call the LLM proxy and Moltbook each time.
REMOTE_CACHE=/tmp/stack-health-remote
remote_section() {
  if [ "$MODE" = watch ] && [ -f "$REMOTE_CACHE" ] &&
     [ $(( $(date +%s) - $(stat -c %Y "$REMOTE_CACHE") )) -lt "${HC_REMOTE_INTERVAL:-60}" ]; then
    [ $QUIET = 1 ] || cat "$REMOTE_CACHE"
    return
  fi
  local out rf
  out=$(FAILS=0; remote_checks; echo "__RF=$FAILS")
  rf=${out##*__RF=}; out=${out%__RF=*}
  printf '%s' "$out"
  FAILS=$((FAILS + rf))
  if [ "$MODE" = watch ] && [ "$rf" = 0 ]; then printf '%s' "$out" > "$REMOTE_CACHE"; else rm -f "$REMOTE_CACHE"; fi
}

remote_checks() {
  hdr "4. LLM proxy (from inside Docker)"
  la=$(llm_probe "ioc_direct_spoke_${AGENTS[0]}" AGENT_LLM_BASE_URL CUSTOM_API_KEY)
  [ "$la" = 200 ] && ok "LLM address reachable with the key" \
    || bad "LLM address not usable from Docker (HTTP ${la:-none})" "check BASE_LLM_URL / BASE_LLM_KEY in .env"

  # Same call as `scripts/register_moltbook_accounts.py --status`: GET /agents/status per key.
  # Keys go only to Moltbook, are never printed, and must be present AND claimed.
  hdr "5. Moltbook API keys"
  MB_URL="${MOLTBOOK_BASE_URL:-https://www.moltbook.com/api/v1}"
  pairs=(bridge:MOLTBOOK_API_KEY)                   # a scenario only reads Moltbook: its agents have no keys
  [ -n "$SCENARIO" ] || pairs+=(financeguard:MOLTBOOK_API_KEY_FINANCEGUARD careermax:MOLTBOOK_API_KEY_CAREERMAX
                                studentlife:MOLTBOOK_API_KEY_STUDENTLIFE riskanalyst:MOLTBOOK_API_KEY_RISKANALYST)
  for pair in "${pairs[@]}"; do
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
  printf '  %-34s %s\n' "Web page (live runs)" "http://localhost:$UI_PORT"
  printf '  %-34s %s\n' "Bus API (messages, JSON)" "http://localhost:$BUS_PORT/messages"
  for a in "${AGENTS[@]}"; do
    printf '  %-34s %s\n' "Hermes dashboard: $a" "http://localhost:$(agent_port "$a")   (status: /api/status)"
  done
  printf '  Dashboard login: user %s, password = HERMES_DASHBOARD_PASSWORD in .env\n' "'$DASH_USER'"
  printf '  All ports are bound to 127.0.0.1 only.\n'
}

if [ "$MODE" = watch ]; then
  # Fast retries until the first full pass, then every HC_INTERVAL s. The report is printed to the
  # container log only when the set of failures changes, so `docker compose logs stack-health` stays short.
  MARKER=/tmp/stack-healthy; INTERVAL="${HC_INTERVAL:-10}"; last=unset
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
printf '\n%s%d check(s) failed.%s See README.md (Troubleshooting).\n' "$R" "$FAILS" "$N"; exit 1
