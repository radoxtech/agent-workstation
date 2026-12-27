#!/usr/bin/env bash
# Exports secrets from "pass" (https://www.passwordstore.org) for the workstation:
# the same allowlist and output as "wallet.sh sync-export", for any system with pass.
#
#   AGENT_PASS_PREFIX       folder in the password store (default agent-workstation/)
#   AGENT_WALLET_SYNC_LIST  names that may be exported (default workstation-secrets.local.txt)
#
# As usual with pass, the first line of an entry is the secret and the rest is
# notes. An entry that starts with "-----BEGIN" (a key) is exported whole.
set -euo pipefail
umask 077

# shellcheck source=sync-list.sh
. "$(dirname "${BASH_SOURCE[0]}")/sync-list.sh"

PREFIX="${AGENT_PASS_PREFIX-agent-workstation/}"
[ -z "$PREFIX" ] || PREFIX="${PREFIX%/}/"
STORE="${PASSWORD_STORE_DIR:-$HOME/.password-store}"

command -v pass >/dev/null 2>&1 || die "pass is not installed (https://www.passwordstore.org)."

names="$(sync_names)"

# Checked before anything is decrypted, so you see every missing entry at once.
# "pass show" would also list a folder of that name instead of failing.
missing=''
for name in $names; do
    [ -f "$STORE/$PREFIX$name.gpg" ] || missing="$missing $PREFIX$name"
done
[ -z "$missing" ] || die "Not in the password store:$missing. Add each one with 'pass insert', or take it off $SYNC_LIST."

# Printed only when every entry could be read: half an export is an error.
out=''
for name in $names; do
    value="$(pass show "$PREFIX$name")" || die "pass could not decrypt $PREFIX$name."
    case "$value" in
        # OpenSSH refuses a private key without the last line break.
        -----BEGIN*) value="$value"$'\n' ;;
        *) value="${value%%$'\n'*}" ;;
    esac
    [ -n "$value" ] || die "The first line of $PREFIX$name is empty."
    out="$out$name"$'\t'"$(printf '%s' "$value" | base64 | tr -d '\n')"$'\n'
done
printf '%s' "$out"
