#!/usr/bin/env bash

set -Eeuo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
python=${RSYNC_PUSH_TEST_PYTHON:-$repo_root/.venv/bin/python}
tmp_dir=$(mktemp -d "${TMPDIR:-/tmp}/rsync-push-notify-test.XXXXXX")
trap 'rm -rf "$tmp_dir"' EXIT

script=$tmp_dir/notify
fake_bin=$tmp_dir/bin
mkdir -p "$fake_bin"

"$python" - "$repo_root/ansible/roles/rsync_push/templates/rsync-notify-failure.sh.j2" "$script" <<'PY'
import sys
import jinja2
src, dest = sys.argv[1:]
with open(src) as f:
    rendered = jinja2.Template(f.read(), keep_trailing_newline=True).render(inventory_hostname="testhost")
with open(dest, "w") as f:
    f.write(rendered)
PY
chmod +x "$script"
shellcheck -s sh "$script"

cat > "$fake_bin/journalctl" <<'SH'
#!/bin/sh
printf 'rsync: connection unexpectedly closed\n'
SH
cat > "$fake_bin/curl" <<'SH'
#!/bin/sh
printf '%s\n' "$*" > "$CURL_ARGS"
cat > "$CURL_CONFIG"
SH
chmod +x "$fake_bin"/*

run_notify() {
    PATH="$fake_bin:$PATH" CURL_ARGS=$tmp_dir/args CURL_CONFIG=$tmp_dir/config "$script" rsync-photos.service
}

# With a token, it travels as a curl config line on stdin and never in argv.
NTFY_URL=https://ntfy.invalid/homelab-alerts NTFY_TOKEN=tk_rsync_test run_notify
grep -qx 'header = "Authorization: Bearer tk_rsync_test"' "$tmp_dir/config"
if grep -q tk_rsync_test "$tmp_dir/args"; then
    printf 'token leaked into curl argv\n' >&2
    exit 1
fi
grep -q -- '--config -' "$tmp_dir/args"
grep -q 'Title: rsync push failed on testhost: photos' "$tmp_dir/args"
grep -q 'connection unexpectedly closed' "$tmp_dir/args"
grep -q 'https://ntfy.invalid/homelab-alerts$' "$tmp_dir/args"

# Without a token, no Authorization header is sent.
NTFY_URL=https://ntfy.invalid/open NTFY_TOKEN='' run_notify
[[ ! -s "$tmp_dir/config" ]]
grep -q 'https://ntfy.invalid/open$' "$tmp_dir/args"

printf 'rsync push notification tests passed\n'
