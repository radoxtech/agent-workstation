# shellcheck shell=bash
# shellcheck disable=SC2034  # the scripts that source this file use the colours
# Sourced by wallet.sh and pass-export.sh: messages and the list of names that may be exported.

RED='' GREEN='' YELLOW='' NC=''
# No colours when Ansible captures the output.
if [ -t 1 ] && [ -t 2 ]; then
    RED=$'\033[0;31m' GREEN=$'\033[0;32m' YELLOW=$'\033[1;33m' NC=$'\033[0m'
fi

die() { printf '%s\n' "${RED}Error: $*${NC}" >&2; exit 1; }

valid_name() { [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ ]]; }

SYNC_LIST="${AGENT_WALLET_SYNC_LIST:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/workstation-secrets.local.txt}"

# Prints the names in SYNC_LIST, once each. An allowlist, so a new secret stays
# where it is until you add its name.
sync_names() {
    [ -f "$SYNC_LIST" ] || die "$SYNC_LIST not found. Copy workstation-secrets.example.txt to it and list the secrets that may be exported."
    local line name names=''
    while IFS= read -r line || [ -n "$line" ]; do
        name="$(printf '%s' "${line%%#*}" | tr -d ' \t\r')"
        [ -n "$name" ] || continue
        # The line itself is not printed: someone may have pasted a value here.
        valid_name "$name" || die "$SYNC_LIST has a line that is not a valid name (letters, digits, '_' and '-')."
        case " $names " in *" $name "*) continue ;; esac
        names="$names $name"
        printf '%s\n' "$name"
    done < "$SYNC_LIST"
    [ -n "$names" ] || die "$SYNC_LIST lists no secrets."
}
