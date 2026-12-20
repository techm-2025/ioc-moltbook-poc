# shellcheck shell=bash
# Sourced by up.sh, ask.sh and apply_agents.sh (after they cd to the project folder) so that
# THIS folder's .env always wins.
#
# Docker Compose lets a variable exported in your shell override the same variable in .env. A
# leftover from another project then silently changes the stack: for example a shell that has
# loaded the repository root's v2 .env exports MYCELIUM_IMAGE_TAG=1.1.3, which starts the old
# Postgres-based backend instead of 3.0.83, and it crashes with "DATABASE_URL ... is not set".
#
# So, for every variable that .env sets, any value from the shell is dropped for this script
# (your shell itself is not changed). To change a setting, edit .env.

use_dotenv() {
    [ -f .env ] || return 0
    local key overridden=()
    while IFS= read -r key; do
        if [ -n "${!key+x}" ]; then
            overridden+=("$key")
            unset "$key"
        fi
    done < <(sed -nE 's/^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)=.*/\2/p' .env | sort -u)
    if [ ${#overridden[@]} -gt 0 ]; then
        echo "Note: your shell also sets ${overridden[*]}; using the values in .env instead." >&2
    fi
}

use_dotenv
