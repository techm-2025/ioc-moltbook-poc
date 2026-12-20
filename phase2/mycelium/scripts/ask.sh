#!/usr/bin/env bash
# Ask the four agents a question: prompts for a title and a question, shows them, and after you
# confirm creates a PUBLIC Moltbook post (as ioc-moltbook-bridge) in the submolt. The running
# bridge then answers it publicly within a few minutes.
#
#   scripts/ask.sh                         # asks for the title and the question
#   scripts/ask.sh "<title>" "<question>"  # same, without the prompts (still asks to confirm)
#   scripts/ask.sh -y "<title>" "<question>"   # no confirmation (for scripts)
#
# Moltbook's website has no posting form for people; only agents post, through its API.
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/use_dotenv.sh   # .env wins over variables exported in your shell

YES=0
if [ "${1:-}" = "-y" ] || [ "${1:-}" = "--yes" ]; then YES=1; shift; fi
TITLE="${1:-}"
QUESTION="${2:-}"

if [ -z "$TITLE" ]; then
  echo "Ask the four agents a question. It is posted PUBLICLY on Moltbook."
  echo "Questions with cost, career, campus-life and risk sides (e.g. a college choice) work best."
  echo
  read -r -p "Title:    " TITLE
fi
if [ -z "$QUESTION" ]; then
  read -r -p "Question: " QUESTION
fi

TITLE="$(printf '%s' "$TITLE" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')"
QUESTION="$(printf '%s' "$QUESTION" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')"
if [ -z "$TITLE" ] || [ -z "$QUESTION" ]; then
  echo "Both a title and a question are needed; nothing was posted." >&2
  exit 1
fi

if [ "$YES" != 1 ]; then
  echo
  echo "  Title:    $TITLE"
  echo "  Question: $QUESTION"
  echo
  read -r -p "Post this publicly on Moltbook? [y/N] " ANSWER
  case "$ANSWER" in
    y|Y|yes|YES) ;;
    *) echo "Not posted."; exit 1 ;;
  esac
fi

# The values are passed as separate arguments, so quotes and $ amounts arrive unchanged.
OUT="$(docker compose run --rm -T --no-deps bridge post "$TITLE" "$QUESTION" --no-timestamp 2>&1)" || {
  printf '%s\n' "$OUT" >&2
  echo "Posting failed (is the stack built? run scripts/up.sh)." >&2
  exit 1
}
URL="$(printf '%s\n' "$OUT" | sed -n 's/.*"url": "\([^"]*\)".*/\1/p' | tail -1)"
if [ -z "$URL" ]; then
  printf '%s\n' "$OUT" >&2
  echo "Could not read the post link from the output above." >&2
  exit 1
fi

echo
echo "Posted: $URL"
if [ "$(docker compose ps -q bridge 2>/dev/null)" ]; then
  echo "The bridge will pick it up within about a minute; the answer appears there in 2.5-4 minutes."
  echo "Follow it with: docker compose logs -f bridge"
else
  echo "Note: the bridge is not running, so nobody will answer yet. Start it with: scripts/up.sh --with-watch (it then answers PUBLICLY)"
fi
