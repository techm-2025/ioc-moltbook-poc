#!/bin/sh
# One-shot `mycelium-setup` service (see docker-compose.yml): makes sure the negotiation room
# exists, has a `conductor` engine registered, and the 4 Hermes agent handles are known to it,
# on every `docker compose up`. Safe to repeat:
#   POST /api/rooms                           -> 200/201, idempotent (returns the existing room)
#   POST /api/rooms/<room>/engines             -> 200/201 created, or 409 "already exists" (both fine)
#   POST /api/rooms/<room>/memory (agents/*)   -> upserts the agent manifest memory (what
#                                                 `mycelium agent create` itself writes); always 201
# Exits non-zero if the room still has no conductor engine, so the agents (which wait for this) do
# not start against a broken room. Needs curl + python3 (it runs on the mycelium-backend image).
set -eu

API="${MYCELIUM_API_URL:-http://mycelium-backend:8000}"
ROOM="${MYCELIUM_ROOM:?MYCELIUM_ROOM is not set}"
AGENT_HANDLES="${MYCELIUM_AGENT_HANDLES:-financeguard careermax studentlife riskanalyst}"
log() { echo "[room-setup] $*"; }

field() {  # field <name>: read one top-level field from JSON on stdin
  python3 -c 'import json,sys
try: print(json.load(sys.stdin).get(sys.argv[1]) or "")
except Exception: pass' "$1"
}

code=$(curl -s -m 15 -o /tmp/create.json -w '%{http_code}' -X POST "$API/api/rooms" \
  -H 'Content-Type: application/json' -d "{\"name\":\"$ROOM\",\"is_public\":true}") || code=000
case "$code" in
  200|201) log "room '$ROOM' ready" ;;
  400|409) log "room '$ROOM' already exists" ;;
  *) log "ERROR: creating room '$ROOM' failed (HTTP $code): $(cat /tmp/create.json 2>/dev/null)" >&2; exit 1 ;;
esac

# Register the `conductor` engine: the first-party cognition engine the agents' negotiations
# (board coordinate ... conductor "concord ..." / "accord ...") run on. One per room, idempotent.
engine_ready=0
for i in 1 2 3 4 5; do
  code=$(curl -s -m 30 -o /tmp/engine.json -w '%{http_code}' \
    -X POST "$API/api/rooms/$ROOM/engines" \
    -H 'Content-Type: application/json' \
    -d '{"handle":"conductor","kind":"conductor","description":"Mediates structured negotiation (concord/accord) inside board tasks."}') || code=000
  case "$code" in
    200|201) log "registered conductor engine in room '$ROOM'"; engine_ready=1; break ;;
    409)     log "conductor engine already registered in room '$ROOM'"; engine_ready=1; break ;;
    *)       log "engine-create attempt $i: HTTP $code: $(head -c 300 /tmp/engine.json 2>/dev/null)"; sleep 3 ;;
  esac
done
if [ "$engine_ready" != 1 ]; then
  log "ERROR: could not register the conductor engine in room '$ROOM'; negotiations would fail. Check: docker compose logs mycelium-backend" >&2
  exit 1
fi

# Pre-register each Hermes agent's manifest (what `mycelium agent create` itself writes: a memory
# entry at agents/<handle>) so `mycelium await`/`respond` work on the agent's very first boot,
# without racing its own container to register itself first.
for handle in $AGENT_HANDLES; do
  payload=$(printf '{"items":[{"key":"agents/%s","value":{"handle":"%s","adapter":"claude_code"},"created_by":"room-setup"}]}' "$handle" "$handle")
  code=$(curl -s -m 15 -o /tmp/agent.json -w '%{http_code}' -X POST "$API/api/rooms/$ROOM/memory" \
    -H 'Content-Type: application/json' -d "$payload") || code=000
  case "$code" in
    200|201) log "registered agent handle '$handle' in room '$ROOM'" ;;
    *) log "ERROR: registering agent handle '$handle' failed (HTTP $code): $(cat /tmp/agent.json 2>/dev/null)" >&2; exit 1 ;;
  esac
done
exit 0
