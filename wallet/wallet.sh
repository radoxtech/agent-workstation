#!/usr/bin/env bash
# Secrets wallet for macOS: one age-encrypted file, readable only with Touch ID.
#
# The key is created inside this Mac's Secure Enclave (age-plugin-se) and cannot
# leave it, so a copy of the wallet is useless on another machine. With the access
# control "current-biometry" every read needs a fingerprint, and a change of the
# enrolled fingerprints stops the key from working. Knowing the Mac's password is
# therefore not enough to read the wallet.
#
# One file for all secrets, so a sync needs one touch. Works in bash 3.2 (macOS).
# WHY no here-strings or here-documents with secrets: bash 3.2 writes them to a
# temporary file. Plaintext stays in this process and in pipes.
set -euo pipefail
umask 077

# shellcheck source=sync-list.sh
. "$(dirname "${BASH_SOURCE[0]}")/sync-list.sh"

WALLET_DIR="${AGENT_WALLET_DIR:-/opt/agent-wallet}"
IDENTITY_FILE="$WALLET_DIR/identity.txt"   # handle of the Secure Enclave key, not the key
RECIPIENT_FILE="$WALLET_DIR/recipient.txt" # public key, for encrypting
WALLET_FILE="$WALLET_DIR/wallet.age"       # encrypted "NAME<TAB>base64(value)" lines
NAMES_FILE="$WALLET_DIR/names.txt"         # names only, so "list" needs no touch
ACCESS_CONTROL="current-biometry"

usage() {
    cat >&2 <<USAGE
Usage: $0 <command>

  init           create the Secure Enclave key and an empty wallet
  set <NAME>     add or replace a secret (hidden prompt, or stdin)
  get <NAME>     print a secret
  list           list the names (no fingerprint needed)
  delete <NAME>  delete a secret
  sync-export    print the secrets named in $SYNC_LIST
                 as NAME<TAB>base64 lines (for Ansible)

Examples:
  $0 set OPENROUTER_API_KEY
  openssl rand -hex 32 | $0 set MY_API_KEY
USAGE
    exit 2
}

check_name() {
    valid_name "$1" || die "This is not a valid name: use letters, digits, '_' and '-', at most 64."
}

require_tools() {
    command -v age >/dev/null 2>&1 || die "age is not installed (brew install age)."
    command -v age-plugin-se >/dev/null 2>&1 \
        || die "age-plugin-se is not installed (brew install age-plugin-se). It needs a Mac with a Secure Enclave; without one use pass-export.sh."
}

ensure_wallet() {
    require_tools
    [ -f "$IDENTITY_FILE" ] && [ -f "$RECIPIENT_FILE" ] && [ -f "$WALLET_FILE" ] \
        || die "There is no wallet in $WALLET_DIR. Run '$0 init' first."
}

# Prints the decrypted wallet. This is the step that asks for Touch ID.
decrypt_wallet() {
    age --decrypt -i "$IDENTITY_FILE" "$WALLET_FILE" \
        || die "Could not decrypt the wallet (no fingerprint given, or the enrolled fingerprints changed since 'init')."
}

# stdin: the new content. Replaces the wallet and the list of names, each in one step.
save_wallet() {
    local content tmp
    content="$(awk 'NF')"
    tmp="$WALLET_FILE.tmp.$$"
    printf '%s\n' "$content" | age --encrypt -r "$(cat "$RECIPIENT_FILE")" -o "$tmp" \
        || { rm -f "$tmp"; die "Could not encrypt the wallet. Nothing was changed."; }
    mv -f "$tmp" "$WALLET_FILE"
    printf '%s\n' "$content" | cut -f1 | awk 'NF' | LC_ALL=C sort > "$NAMES_FILE.tmp.$$"
    mv -f "$NAMES_FILE.tmp.$$" "$NAMES_FILE"
}

# stdin: wallet content. Prints it without the entry $1.
without() { awk -F'\t' -v k="$1" '$1 != k'; }

# stdin: wallet content. Prints the base64 value of $1; fails when there is none.
encoded_value() { awk -F'\t' -v k="$1" '$1 == k { print $2; found = 1 } END { exit !found }'; }

init_wallet() {
    require_tools
    [ -d "$WALLET_DIR" ] && [ -w "$WALLET_DIR" ] || die "$WALLET_DIR does not exist or is not writable. Create it once:
  sudo install -d -o \"\$(id -un)\" -m 700 \"$WALLET_DIR\""
    chmod 700 "$WALLET_DIR"

    if [ -f "$IDENTITY_FILE" ]; then
        printf '%s\n' "${YELLOW}There is already a wallet in $WALLET_DIR.${NC}" \
            "A new one starts empty, and the secrets in the old one can never be read again."
        local answer=''
        read -rp "Type 'reset' to continue: " answer || true
        [ "$answer" = "reset" ] || die "Nothing was changed."
        rm -f "$IDENTITY_FILE" "$RECIPIENT_FILE" "$WALLET_FILE" "$NAMES_FILE"
    fi

    age-plugin-se keygen --access-control="$ACCESS_CONTROL" -o "$IDENTITY_FILE" >/dev/null
    sed -n 's/^# public key: //p' "$IDENTITY_FILE" > "$RECIPIENT_FILE"
    [ -s "$RECIPIENT_FILE" ] || die "Could not read the public key from $IDENTITY_FILE."
    printf '' | save_wallet
    printf '%s\n' "${GREEN}Wallet created in $WALLET_DIR. Reading it needs your fingerprint.${NC}"
}

set_secret() {
    check_name "$1"
    ensure_wallet
    local value encoded current
    if [ -t 0 ]; then
        read -rsp "Value of $1: " value
        echo
    else
        value="$(cat)"
        # $(...) cut the last line break. Tokens must not have one, but OpenSSH
        # refuses a private key without it.
        case "$value" in *$'\n'*) value="$value"$'\n' ;; esac
    fi
    [ -n "$value" ] || die "The value is empty. Nothing was changed."
    encoded="$(printf '%s' "$value" | base64 | tr -d '\n')"
    current="$(decrypt_wallet)"
    { printf '%s\n' "$current" | without "$1"; printf '%s\t%s\n' "$1" "$encoded"; } | save_wallet
    printf '%s\n' "${GREEN}$1 stored.${NC}"
}

get_secret() {
    check_name "$1"
    ensure_wallet
    local current encoded
    current="$(decrypt_wallet)"
    encoded="$(printf '%s\n' "$current" | encoded_value "$1")" || die "$1 is not in the wallet."
    printf '%s' "$encoded" | base64 --decode
}

list_secrets() {
    [ -f "$NAMES_FILE" ] || die "There is no wallet in $WALLET_DIR. Run '$0 init' first."
    cat "$NAMES_FILE"
}

delete_secret() {
    check_name "$1"
    ensure_wallet
    local current
    current="$(decrypt_wallet)"
    printf '%s\n' "$current" | encoded_value "$1" >/dev/null || die "$1 is not in the wallet."
    printf '%s\n' "$current" | without "$1" | save_wallet
    printf '%s\n' "${GREEN}$1 deleted.${NC}"
}

# One decryption, so one touch. Only names from the allowlist leave this process.
# base64 keeps line breaks in a value intact.
sync_export() {
    local names current name encoded out='' missing=''
    names="$(sync_names)"
    ensure_wallet
    current="$(decrypt_wallet)"
    for name in $names; do
        if encoded="$(printf '%s\n' "$current" | encoded_value "$name")"; then
            out="$out$name"$'\t'"$encoded"$'\n'
        else
            missing="$missing $name"
        fi
    done
    [ -z "$missing" ] || die "Not in the wallet:$missing. Add each one with '$0 set NAME', or take it off $SYNC_LIST."
    printf '%s' "$out"
}

[ "$#" -ge 1 ] || usage
COMMAND="$1"
shift
case "$COMMAND" in
    set | get | delete)
        [ "$#" -ge 1 ] || usage
        [ "$#" -eq 1 ] || die "Give only the name. A value on the command line would stay in your shell history."
        "${COMMAND}_secret" "$1"
        ;;
    init) init_wallet ;;
    list) list_secrets ;;
    sync-export) sync_export ;;
    *) usage ;;
esac
