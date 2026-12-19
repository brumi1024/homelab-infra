#!/usr/bin/env bash

set -Eeuo pipefail

umask 077

# Push an ntfy warning before the Claude CLI login expires, or at once when it is gone.
# Prints only a status line: claude auth status output carries account details.

warn_days=${AUTH_CHECK_WARN_DAYS:-3}
claude_bin=${AUTH_CHECK_CLAUDE_BIN:-claude}
host=${AUTH_CHECK_HOST:-$(hostname -s)}
now=${AUTH_CHECK_NOW:-$(date +%s)}
url=${AUTH_CHECK_NTFY_URL:-${NTFY_URL:-}}
token=${AUTH_CHECK_NTFY_TOKEN:-${NTFY_TOKEN:-}}

[[ "$warn_days" =~ ^[0-9]+$ ]] || { printf 'auth-check: AUTH_CHECK_WARN_DAYS must be a whole number\n' >&2; exit 2; }

notify() {
    local priority=$1
    local message=$2

    if [[ -z "$url" ]]; then
        printf 'auth-check: no ntfy URL configured, cannot send: %s\n' "$message" >&2
        return 1
    fi
    # The token reaches curl on a file descriptor, never on its command line.
    curl --fail --silent --show-error -X POST \
        --config <([[ -z "$token" ]] || printf 'header = "Authorization: Bearer %s"\n' "$token") \
        -H "Title: Claude login on $host" \
        -H "Priority: $priority" \
        -H "Tags: key" \
        --data-binary "$message" "$url" >/dev/null
}

report() {
    local status=$1
    local days=$2
    local notified=$3
    printf 'auth_check status=%s days_left=%s notified=%s\n' "$status" "$days" "$notified"
}

status_json=
if ! status_json=$(timeout 30 "$claude_bin" auth status --json 2>/dev/null); then
    status_json=
fi

logged_in=$(jq -r '.loggedIn // false' <<< "$status_json" 2>/dev/null || printf 'false')
expires_at=$(jq -r '.loginExpiresAt // empty' <<< "$status_json" 2>/dev/null || true)

if [[ "$logged_in" != true ]]; then
    notified=0
    notify high "claude auth status reports no login on $host; scheduled Claude jobs there will fail until it logs in again." && notified=1
    report logged_out unknown "$notified"
    exit 1
fi

if [[ -z "$expires_at" ]] || ! expires=$(jq -rn --arg t "$expires_at" '$t | sub("\\.[0-9]+Z$"; "Z") | fromdateiso8601' 2>/dev/null); then
    notified=0
    notify default "claude auth status on $host reports no login expiry, so its renewal cannot be tracked." && notified=1
    report unknown_expiry unknown "$notified"
    exit 1
fi

days_left=$(( (expires - now) / 86400 ))
if (( expires - now <= warn_days * 86400 )); then
    notified=0
    expiry_date=$(jq -rn --argjson t "$expires" '$t | strftime("%Y-%m-%d %H:%M UTC")')
    notify high "The Claude login on $host expires $expiry_date ($days_left days); log in again before then." && notified=1
    report expiring "$days_left" "$notified"
    exit 0
fi

report ok "$days_left" 0
