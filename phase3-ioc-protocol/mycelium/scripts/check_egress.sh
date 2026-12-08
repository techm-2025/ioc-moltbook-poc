#!/usr/bin/env bash
# Checks the agents' network sandbox (x-agent-sandbox in docker-compose.yml) from inside each agent:
# what they need is reachable, and nothing else is. Exit 0 only if every check passes.
#   bash scripts/check_egress.sh            # all 4 agents
#   bash scripts/check_egress.sh careermax  # one agent
set -u
AGENTS=("${@:-financeguard careermax studentlife riskanalyst}")
read -r -a AGENTS <<<"${AGENTS[*]}"
fails=0

# Runs in the agent container. Prints "<label> <result>" lines; secrets are read there, never printed.
probe='
code() { curl -s -m 8 -o /dev/null -w "%{http_code}" "$@" 2>/dev/null || true; }
echo "allow  mycelium-backend      $(code http://mycelium-backend:8000/health)"
echo "allow  llm-gateway           $(code "$AGENT_LLM_BASE_URL/models" -H "Authorization: Bearer $CUSTOM_API_KEY")"
echo "allow  scope-collector       $(code -X POST http://host.docker.internal:4318/v1/traces -H "Content-Type: application/json" -d "{}")"
echo "block  https://example.com   $(code https://example.com)"
echo "block  https://pypi.org      $(code https://pypi.org/simple/)"
echo "block  http://1.1.1.1        $(code http://1.1.1.1)"
echo "block  llm-gateway:80        $(code http://litellm.prod.outshift.ai)"
echo "block  python-socket-8.8.8.8 $(python3 -c "import socket; socket.create_connection((\"8.8.8.8\", 53), 5); print(\"open\")" 2>/dev/null || echo 000)"
echo "block  dns-google.com        $(python3 -c "import socket; print(socket.gethostbyname(\"google.com\"))" 2>/dev/null || echo 000)"
'

for a in "${AGENTS[@]}"; do
  echo "== $a"
  out=$(MSYS_NO_PATHCONV=1 docker exec "ioc-protocol-hermes-$a" sh -c "$probe" 2>&1)
  while read -r kind label result; do
    [ -z "${kind:-}" ] && continue
    if [ "$kind" = allow ]; then
      # Any HTTP answer from the collector means it is reachable (an empty export may be refused).
      if [ "$label" = scope-collector ]; then ok=$([ "$result" != 000 ] && echo y); else ok=$([ "$result" = 200 ] && echo y); fi
    else
      ok=$([ "$result" = 000 ] && echo y)
    fi
    if [ -n "${ok:-}" ]; then echo "  PASS  $kind $label ($result)"; else echo "  FAIL  $kind $label ($result)"; fails=$((fails + 1)); fi
  done <<<"$out"
done
echo
[ "$fails" -eq 0 ] && echo "egress OK: agents reach only the backend, the LLM gateway and the SCOPE collector" || echo "$fails check(s) failed"
exit $(( fails > 0 ))
