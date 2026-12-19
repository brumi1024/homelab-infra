#!/usr/bin/env bash

set -Eeuo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
script=$repo_root/scripts/maint/auth-check.sh
tmp_dir=$(mktemp -d "${TMPDIR:-/tmp}/auth-check-test.XXXXXX")
trap 'rm -rf "$tmp_dir"' EXIT

fake_bin=$tmp_dir/bin
mkdir -p "$fake_bin"

cat > "$fake_bin/claude" <<'SH'
#!/usr/bin/env bash
case $(cat "$AUTH_TEST_MODE") in
    ok) printf '{"loggedIn":true,"email":"someone@example.invalid","loginExpiresAt":"2026-12-30T22:17:23.485Z"}\n' ;;
    logged-out) printf '{"loggedIn":false}\n' ;;
    no-expiry) printf '{"loggedIn":true}\n' ;;
    broken) printf 'Not logged in\n' >&2; exit 1 ;;
esac
SH
cat > "$fake_bin/curl" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$CURL_LOG"
while (( $# > 0 )); do
    [[ "$1" == --config ]] && cat "$2" >> "$CURL_LOG.config"
    shift
done
SH
chmod +x "$fake_bin"/*

run_check() {
    : > "$tmp_dir/curl"
    : > "$tmp_dir/curl.config"
    printf '%s\n' "$1" > "$tmp_dir/mode"
    PATH="$fake_bin:$PATH" \
        AUTH_TEST_MODE="$tmp_dir/mode" \
        CURL_LOG="$tmp_dir/curl" \
        AUTH_CHECK_HOST=testbox \
        AUTH_CHECK_NOW="$2" \
        NTFY_URL=https://ntfy.invalid/homelab-alerts \
        NTFY_TOKEN=tk_auth_test \
        "$script"
}

# 2026-12-19 00:00 UTC: eleven days left, so no push.
out=$(run_check ok 1797638400)
[[ "$out" == 'auth_check status=ok days_left=11 notified=0' ]]
[[ ! -s "$tmp_dir/curl" ]]

# 2026-12-28 00:00 UTC: inside the three-day window, one authenticated push.
out=$(run_check ok 1798416000)
[[ "$out" == 'auth_check status=expiring days_left=2 notified=1' ]]
grep -q 'expires 2026-12-30 22:17 UTC (2 days)' "$tmp_dir/curl"
grep -qx 'header = "Authorization: Bearer tk_auth_test"' "$tmp_dir/curl.config"
if grep -q -e tk_auth_test -e someone@ "$tmp_dir/curl"; then exit 1; fi
if grep -q someone@ <<< "$out"; then exit 1; fi

# A failing or logged-out CLI pushes at once and fails the unit.
for mode in broken logged-out; do
    if out=$(run_check "$mode" 1797638400); then
        printf '%s unexpectedly succeeded\n' "$mode" >&2
        exit 1
    fi
    [[ "$out" == 'auth_check status=logged_out days_left=unknown notified=1' ]]
    grep -q 'reports no login on testbox' "$tmp_dir/curl"
done

if out=$(run_check no-expiry 1797638400); then exit 1; fi
[[ "$out" == 'auth_check status=unknown_expiry days_left=unknown notified=1' ]]

printf 'auth check tests passed\n'
