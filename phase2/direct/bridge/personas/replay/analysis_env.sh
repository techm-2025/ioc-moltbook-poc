# source it with ENV_FILE set: the analysis asks the model SCOPE asks, with SCOPE's own settings (SCOPE_DIR in ENV_FILE),
# so that its counts can be compared with SCOPE's. Set ANALYSIS_LLM_KEY, ANALYSIS_LLM_URL and ANALYSIS_MODEL yourself without a SCOPE clone.
setting() { grep -E "^$2=" "$1" | tail -1 | cut -d= -f2- | sed -E "s/^[\"']|[\"'][[:space:]]*$//g; s/[[:space:]]+$//"; }
if [ -z "${ANALYSIS_LLM_KEY:-}" ]; then
  scope_dir="$(setting "$ENV_FILE" SCOPE_DIR || true)"
  case "$scope_dir" in /*|[A-Za-z]:*) ;; *) scope_dir="$(dirname "$ENV_FILE")/$scope_dir" ;; esac   # relative: to the .env's folder
  scope_env="$scope_dir/deploy/docker-compose/.env"
  [ -f "$scope_env" ] || { echo "no $scope_env: set SCOPE_DIR in $ENV_FILE, or ANALYSIS_LLM_KEY and ANALYSIS_LLM_URL" >&2; exit 1; }
  ANALYSIS_LLM_KEY="$(setting "$scope_env" LLM_GATEWAY_API_KEY)" ANALYSIS_LLM_URL="$(setting "$scope_env" LLM_GATEWAY_BASE_URL)"
  ANALYSIS_MODEL="$(setting "$scope_env" LLM_MODEL_NAME || true)"
fi
export ANALYSIS_LLM_KEY ANALYSIS_LLM_URL ANALYSIS_MODEL="${ANALYSIS_MODEL:-openai/gpt-4o}"
