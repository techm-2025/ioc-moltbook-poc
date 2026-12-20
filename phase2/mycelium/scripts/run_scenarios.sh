#!/usr/bin/env bash
# Replay Moltbook posts from any submolt through the four-agent negotiation, one at a time, so each
# run becomes one SCOPE session. Uses `process --no-publish --force`: NOTHING is posted to Moltbook.
#
#   scripts/run_scenarios.sh                 # every scenario in scenarios/moltbook_scenarios.json
#   scripts/run_scenarios.sh 4 5 12          # only these scenario numbers ("n" in the file)
#   scripts/run_scenarios.sh --list          # show the scenarios and exit
#
# Each run takes about 2-4 minutes and spends LLM tokens. Pause the auto-answering watcher first
# (`docker compose stop bridge`) so two negotiations do not share the room. For SCOPE, set
# OTLP_HTTP_ENDPOINT in .env (see ../direct/docs/SCOPE.md); sessions appear under OBSERVE_APP_NAME.
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/use_dotenv.sh   # .env wins over variables exported in your shell

FILE=scenarios/moltbook_scenarios.json
PY=$(command -v python3 || command -v python)

rows=$("$PY" - "$FILE" "$@" <<'EOF'
import json, sys
want = {a for a in sys.argv[2:] if a != "--list"}
for s in json.load(open(sys.argv[1], encoding="utf-8"))["scenarios"]:
    if not want or str(s["n"]) in want:
        print(f'{s["n"]}\t{s["post_id"]}\t{s["submolt"]}\t{s["category"]}\t{s["title"][:70]}')
EOF
)
[ -n "$rows" ] || { echo "No matching scenarios in $FILE" >&2; exit 1; }

if [ "${1:-}" = "--list" ]; then
    printf '%s\n' "$rows" | awk -F'\t' '{printf "%3s  %-14s %-22s %s\n", $1, $3, $4, $5}'
    exit 0
fi

if docker compose ps --status running --services 2>/dev/null | grep -qx bridge; then
    echo "The bridge watcher is running. Stop it first: docker compose stop bridge" >&2
    exit 1
fi

failed=0
while IFS=$'\t' read -r n post_id submolt category title; do
    echo "=== [$n] $submolt / $category: $title"
    if ! docker compose run --rm -T bridge process "$post_id" --no-publish --force; then
        echo "    scenario $n did not complete" >&2
        failed=$((failed + 1))
    fi
done <<< "$rows"

echo "Done. $failed scenario(s) did not complete. Open SCOPE > Applications > ${OBSERVE_APP_NAME:-moltbook-mycelium-poc} > Inspect."
[ "$failed" -eq 0 ]
