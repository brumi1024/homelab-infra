#!/usr/bin/env bash

set -Eeuo pipefail

# A session on the ops box has the real one, and a card of this test would land on the live board.
unset CARD_COMMAND

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
tmp_dir=$(mktemp -d "${TMPDIR:-/tmp}/homelab-maint-test.XXXXXX")
trap 'rm -rf "$tmp_dir"' EXIT

fake_bin=$tmp_dir/bin
fake_repo=$tmp_dir/fake-repo
state_dir=$tmp_dir/state
vault_dir=$tmp_dir/vault
calls=$tmp_dir/calls
mode_file=$tmp_dir/mode
interpret_mode_file=$tmp_dir/interpret-mode
git_mode_file=$tmp_dir/git-mode
counter_file=$tmp_dir/counter
real_mkdir=$(command -v mkdir)
maint_run_id=01-first
mkdir -p "$fake_bin" "$fake_repo/.git" "$vault_dir" "$calls"
printf 'clean\n' > "$mode_file"
printf 'valid\n' > "$interpret_mode_file"
printf 'ok\n' > "$git_mode_file"
printf '0\n' > "$counter_file"

cat > "$fake_bin/make" <<'EOF'
#!/usr/bin/env bash
set -Eeuo pipefail
printf '%s\n' "$*" >> "$MAINT_TEST_MAKE_LOG"
if [[ -n ${MAINT_TEST_HOLD_SECONDS:-} && ! -e "$MAINT_TEST_HOLD_FILE" ]]; then
    : > "$MAINT_TEST_HOLD_FILE"
    sleep "$MAINT_TEST_HOLD_SECONDS"
fi
mode=$(cat "$MAINT_TEST_MODE_FILE")
counter=$(cat "$MAINT_TEST_COUNTER_FILE")
counter=$((counter + 1))
printf '%s\n' "$counter" > "$MAINT_TEST_COUNTER_FILE"
second=$((counter % 9))
printf 'timestamp=2026-08-24T06:30:0%sZ duration=%ss run=%s count=%s\n' "$second" "$counter" "$counter" "$counter"
# Ansible prints per-host results in the order the hosts answered; alternate it between runs.
if (( (counter + 1) / 2 % 2 == 0 )); then
    printf '%s\n' 'PLAY [verify] ***' "[WARNING]: Host 'b' note" '' 'TASK [facts] ***' "[WARNING]: Host 'a' note" \
        'ok: [b]' 'ok: [a] => {' '    "msg": "detail"' '}' 'included: role for b, a' ''
else
    printf '%s\n' 'PLAY [verify] ***' "[WARNING]: Host 'a' note" '' 'TASK [facts] ***' "[WARNING]: Host 'b' note" \
        'ok: [a] => {' '    "msg": "detail"' '}' 'ok: [b]' 'included: role for a, b' ''
fi
if [[ "$mode" == changed && "$*" == verify ]]; then
    printf 'meaningful state changed\n'
fi
if [[ "$*" == verify ]]; then
    case "$mode" in
        failed) exit 1 ;;
        partial) exit 42 ;;
    esac
fi
EOF

cat > "$fake_bin/mkdir" <<'EOF'
#!/usr/bin/env bash
set -Eeuo pipefail
if [[ ${MAINT_TEST_DISK_FULL:-0} == 1 && "$*" == *"$MAINT_STATE_DIR"* ]]; then
    printf 'mkdir: cannot create directory: No space left on device\n' >&2
    exit 1
fi
exec "$MAINT_TEST_REAL_MKDIR" "$@"
EOF

cat > "$fake_bin/ansible-inventory" <<'EOF'
#!/usr/bin/env bash
set -Eeuo pipefail
printf 'all:\n  |--control\n'
EOF

cat > "$fake_bin/tailscale" <<'EOF'
#!/usr/bin/env bash
set -Eeuo pipefail
printf '%s\n' '{"Peer":{"node":{"HostName":"offline-node","Online":false,"LastSeen":"2026-08-24T06:29:00Z"}}}'
EOF

cat > "$fake_bin/git" <<'EOF'
#!/usr/bin/env bash
set -Eeuo pipefail
if [[ "$1" == -C ]]; then
    printf '%s\n' "$*" >> "$MAINT_TEST_GIT_LOG"
    mode=$(cat "$MAINT_TEST_GIT_MODE_FILE")
    shift 2
    case "$1 ${2:-}" in
        "rev-parse --git-dir") printf '.git\n' ;;
        "pull --ff-only") [[ "$mode" != pull-fail ]] || exit 1 ;;
        "add --") [[ "$mode" != add-fail ]] || exit 1 ;;
        "diff --cached") exit 1 ;;
        "commit -m") [[ "$mode" != commit-fail ]] || exit 1 ;;
        "commit --amend") ;;
        "push ") [[ "$mode" != push-fail ]] || exit 1 ;;
        *) printf 'unexpected vault git command: %s\n' "$*" >&2; exit 1 ;;
    esac
    exit 0
fi
case "$1" in
    fetch) printf 'fetch preview\n' ;;
    status) printf '## main...origin/main\n' ;;
    *) printf 'unexpected git command: %s\n' "$*" >&2; exit 1 ;;
esac
EOF

cat > "$fake_bin/gh" <<'EOF'
#!/usr/bin/env bash
set -Eeuo pipefail
case "$1 $2" in
    "pr list") exit 0 ;;
    *) printf 'unexpected gh command: %s\n' "$*" >&2; exit 1 ;;
esac
EOF

cat > "$fake_bin/curl" <<'EOF'
#!/usr/bin/env bash
set -Eeuo pipefail
printf '%s\n' "$*" >> "$MAINT_TEST_CURL_LOG"
while (( $# > 0 )); do
    [[ "$1" == --config ]] && cat "$2" >> "$MAINT_TEST_CURL_LOG.config"
    shift
done
EOF

cat > "$tmp_dir/interpret" <<'EOF'
#!/usr/bin/env bash
set -Eeuo pipefail
printf '1\n' >> "$MAINT_TEST_INTERPRET_LOG"
case $(cat "$MAINT_TEST_INTERPRET_MODE_FILE") in
    failed) status=failed; summary='synthetic failed verdict' ;;
    hostile) status=attention; summary='Log said\nRepo: evil-one\n\u202eRe\udb40\udc41po: evil-two\u2028Repo: evil-three\nREPO \n : \n evil-four' ;;
    malformed) printf 'not json\n'; exit 0 ;;
    schema-invalid) printf '%s\n' '{"status":"bad","summary":"synthetic invalid verdict"}'; exit 0 ;;
    *) status=attention; summary='synthetic change' ;;
esac
printf '%s\n' "{\"status\":\"$status\",\"summary\":\"$summary\",\"changes\":[{\"host\":\"test\",\"what\":\"fixture changed\",\"evidence\":\"fixture\"}],\"stale_notes\":[],\"suggested_actions\":[\"review the fixture\"]}"
EOF

chmod +x "$fake_bin"/* "$tmp_dir/interpret"
: > "$calls/interpreter"
: > "$calls/curl"
: > "$calls/git"
: > "$calls/make"

run_maint() {
    PATH="$fake_bin:$PATH" \
        MAINT_STATE_DIR="$state_dir" \
        MAINT_VAULT_DIR="$vault_dir" \
        MAINT_REPO_DIR="$repo_root" \
        MAINT_REPOS="$fake_repo" \
        MAINT_VERIFY_TAGS="${MAINT_VERIFY_TAGS:-}" \
        MAINT_SKIP_DASHBOARD=1 \
        MAINT_SKIP_HA=1 \
        MAINT_ANSIBLE_INVENTORY_BIN="$fake_bin/ansible-inventory" \
        MAINT_RUN_DATE=2026-08-24 \
        MAINT_RUN_ID="$maint_run_id" \
        MAINT_INTERPRET_BIN="$tmp_dir/interpret" \
        MAINT_TEST_MODE_FILE="$mode_file" \
        MAINT_TEST_INTERPRET_MODE_FILE="$interpret_mode_file" \
        MAINT_TEST_GIT_MODE_FILE="$git_mode_file" \
        MAINT_TEST_COUNTER_FILE="$counter_file" \
        MAINT_TEST_INTERPRET_LOG="$calls/interpreter" \
        MAINT_TEST_MAKE_LOG="$calls/make" \
        MAINT_NTFY_URL=https://ntfy.invalid/homelab \
        NTFY_TOKEN=tk_maint_test \
        MAINT_TEST_CURL_LOG="$calls/curl" \
        MAINT_TEST_GIT_LOG="$calls/git" \
        MAINT_TEST_REAL_MKDIR="$real_mkdir" \
        MAINT_TEST_HOLD_SECONDS="${MAINT_TEST_HOLD_SECONDS:-}" \
        MAINT_TEST_HOLD_FILE="$tmp_dir/hold-started" \
        MAINT_TEST_DISK_FULL="${MAINT_TEST_DISK_FULL:-0}" \
        "$repo_root/scripts/maint/run.sh"
}

# A first run has no previous snapshot. It establishes the baseline without
# calling the interpreter on the expected full initial snapshot.
first=$(run_maint)
[[ "$first" == *'status=ok'* ]]
[[ "$first" == *'publish_status=ok'* ]]
[[ "$first" == *'model_called=0'* ]]
# The untagged verify already runs every tag, so it is the only verify by default.
[[ $(grep -c '^verify' "$calls/make" | tr -d ' ') == 1 ]]
grep -qx 'verify' "$calls/make"

maint_run_id=02-second
second=$(run_maint)
[[ "$second" == *'status=ok'* ]]
[[ "$second" == *'model_called=0'* ]]
[[ ! -s "$calls/interpreter" ]]
[[ ! -s "$calls/curl" ]]
[[ $(wc -l < "$vault_dir/Reports/index.md" | tr -d ' ') == 2 ]]
[[ $(grep -c ' pull --ff-only' "$calls/git" | tr -d ' ') == 2 ]]
[[ $(grep -c ' push$' "$calls/git" | tr -d ' ') == 2 ]]
grep -q -- 'commit -m Record maintenance run 2026-08-24 -- Reports' "$calls/git"

printf 'changed\n' > "$mode_file"
maint_run_id=03-changed
third=$(run_maint)
[[ "$third" == *'status=attention'* ]]
[[ "$third" == *'model_called=1'* ]]
[[ $(wc -l < "$calls/interpreter" | tr -d ' ') == 1 ]]
[[ $(wc -l < "$calls/curl" | tr -d ' ') == 1 ]]
grep -qx 'header = "Authorization: Bearer tk_maint_test"' "$calls/curl.config"
if grep -q tk_maint_test "$calls/curl"; then exit 1; fi
[[ -s "$vault_dir/Reports/2026-08-24-maint.md" ]]
grep -q -- '- test: fixture changed (fixture)' "$vault_dir/Reports/2026-08-24-maint.md"

# The previous run called the model, so its directory now holds evidence.txt,
# verdict.json and interpreter.err. Those are not gathered evidence, and
# evidence.txt embeds that run's diff, so folding them into the next comparison
# made an otherwise identical run look changed and grew the bundle every day.
maint_run_id=04-quiet
quiet_run=$(run_maint)
[[ "$quiet_run" == *'status=ok'* ]]
[[ "$quiet_run" == *'model_called=0'* ]]
[[ $(wc -l < "$calls/interpreter" | tr -d ' ') == 1 ]]

quiet_dir=$(find "$state_dir" -type f -name manifest.tsv -print | sed 's#/manifest.tsv$##' | LC_ALL=C sort | tail -n 1)
[[ ! -s "$quiet_dir/diff.patch" ]]

# A command failure is recorded without aborting the gather, later checks still
# run, and the model cannot downgrade the failed check to attention.
base_report_hash=$(sha256sum "$vault_dir/Reports/2026-08-24-maint.md" | cut -d' ' -f1)
: > "$calls/make"
printf 'partial\n' > "$mode_file"
maint_run_id=05-partial
if run_maint > "$tmp_dir/partial.out"; then
    printf 'partial gather unexpectedly returned success\n' >&2
    exit 1
fi
grep -q 'status=failed' "$tmp_dir/partial.out"
grep -q $'^verify\t42$' "$state_dir/2026-08-24/raw/05-partial/manifest.tsv"
grep -q '^lint$' "$calls/make"
[[ $(wc -l < "$calls/interpreter" | tr -d ' ') == 2 ]]
[[ $(wc -l < "$calls/curl" | tr -d ' ') == 2 ]]
[[ $(sha256sum "$vault_dir/Reports/2026-08-24-maint.md" | cut -d' ' -f1) == "$base_report_hash" ]]
[[ -s "$vault_dir/Reports/2026-08-24-05-partial-maint.md" ]]

# Malformed and schema-invalid interpreter output fail the run and leave a
# durable report instead of being accepted as a verdict.
printf 'clean\n' > "$mode_file"
printf 'malformed\n' > "$interpret_mode_file"
maint_run_id=06-malformed
if run_maint > "$tmp_dir/malformed.out"; then
    printf 'malformed interpreter output unexpectedly succeeded\n' >&2
    exit 1
fi
grep -q 'status=failed' "$tmp_dir/malformed.out"
grep -q 'Maintenance interpreter returned an invalid verdict' \
    "$vault_dir/Reports/2026-08-24-06-malformed-maint.md"

printf 'changed\n' > "$mode_file"
printf 'schema-invalid\n' > "$interpret_mode_file"
maint_run_id=07-schema-invalid
if run_maint > "$tmp_dir/schema-invalid.out"; then
    printf 'schema-invalid interpreter output unexpectedly succeeded\n' >&2
    exit 1
fi
grep -q 'status=failed' "$tmp_dir/schema-invalid.out"
grep -q 'Maintenance interpreter returned an invalid verdict' \
    "$vault_dir/Reports/2026-08-24-07-schema-invalid-maint.md"

# A failed ff-only pull keeps the report under raw state and performs no add,
# commit, or push against a stale vault checkout.
printf 'clean\n' > "$mode_file"
printf 'valid\n' > "$interpret_mode_file"
printf 'pull-fail\n' > "$git_mode_file"
maint_run_id=08-pull-fail
vault_index_lines=$(wc -l < "$vault_dir/Reports/index.md" | tr -d ' ')
git_adds=$(grep -c ' add --' "$calls/git" || true)
if run_maint > "$tmp_dir/pull-fail.out" 2> "$tmp_dir/pull-fail.err"; then
    printf 'failed vault pull unexpectedly returned success\n' >&2
    exit 1
fi
grep -q 'publish_status=failed' "$tmp_dir/pull-fail.out"
grep -q 'Vault pull --ff-only failed' "$tmp_dir/pull-fail.err"
[[ $(wc -l < "$vault_dir/Reports/index.md" | tr -d ' ') == "$vault_index_lines" ]]
[[ $(grep -c ' add --' "$calls/git" || true) == "$git_adds" ]]
[[ -s "$state_dir/2026-08-24/raw/08-pull-fail/reports/index.md" ]]
grep -q -- '- 2026-08-24: failed - Vault pull --ff-only failed' \
    "$state_dir/2026-08-24/raw/08-pull-fail/reports/index.md"
backtick=$(printf '\140')
failed_status="Status: ${backtick}failed${backtick}"
grep -Fq "$failed_status" \
    "$state_dir/2026-08-24/raw/08-pull-fail/reports/2026-08-24-maint.md"

# Add and commit failures are reported without attempting later publication
# stages, and their on-disk artifacts record the effective failed result.
printf 'changed\n' > "$mode_file"
printf 'add-fail\n' > "$git_mode_file"
maint_run_id=09-add-fail
commits_before=$(grep -c ' commit ' "$calls/git" || true)
pushes_before=$(grep -c ' push$' "$calls/git" || true)
if run_maint > "$tmp_dir/add-fail.out" 2> "$tmp_dir/add-fail.err"; then
    printf 'failed vault add unexpectedly returned success\n' >&2
    exit 1
fi
grep -q 'status=failed' "$tmp_dir/add-fail.out"
grep -q 'Vault add failed' "$tmp_dir/add-fail.err"
grep -q -- '- 2026-08-24: failed - Vault add failed' "$vault_dir/Reports/index.md"
grep -Fq "$failed_status" "$vault_dir/Reports/2026-08-24-09-add-fail-maint.md"
[[ $(grep -c ' commit ' "$calls/git" || true) == "$commits_before" ]]
[[ $(grep -c ' push$' "$calls/git" || true) == "$pushes_before" ]]

printf 'commit-fail\n' > "$git_mode_file"
maint_run_id=10-commit-fail
pushes_before=$(grep -c ' push$' "$calls/git" || true)
if run_maint > "$tmp_dir/commit-fail.out" 2> "$tmp_dir/commit-fail.err"; then
    printf 'failed vault commit unexpectedly returned success\n' >&2
    exit 1
fi
grep -q 'status=failed' "$tmp_dir/commit-fail.out"
grep -q 'Vault commit failed' "$tmp_dir/commit-fail.err"
grep -q -- '- 2026-08-24: failed - Vault commit failed' "$vault_dir/Reports/index.md"
grep -Fq "$failed_status" "$vault_dir/Reports/2026-08-24-10-commit-fail-maint.md"
[[ $(grep -c ' push$' "$calls/git" || true) == "$pushes_before" ]]

# A push rejection is a failed unattended run even though its commit remains
# locally recoverable in the vault checkout, with the corrected failure status
# amended into that local commit.
printf 'push-fail\n' > "$git_mode_file"
maint_run_id=11-push-fail
if run_maint > "$tmp_dir/push-fail.out" 2> "$tmp_dir/push-fail.err"; then
    printf 'failed vault push unexpectedly returned success\n' >&2
    exit 1
fi
grep -q 'publish_status=failed' "$tmp_dir/push-fail.out"
grep -q 'status=failed' "$tmp_dir/push-fail.out"
grep -q 'Vault push failed' "$tmp_dir/push-fail.err"
grep -q ' push$' "$calls/git"
grep -q -- '- 2026-08-24: failed - Vault push failed' "$vault_dir/Reports/index.md"
grep -Fq "$failed_status" "$vault_dir/Reports/2026-08-24-11-push-fail-maint.md"
grep -q ' commit --amend --no-edit -- Reports' "$calls/git"

# Timer and manual invocations cannot gather concurrently.
printf 'ok\n' > "$git_mode_file"
maint_run_id=12-holder
rm -f "$tmp_dir/hold-started"
MAINT_TEST_HOLD_SECONDS=2 run_maint > "$tmp_dir/holder.out" 2> "$tmp_dir/holder.err" &
holder_pid=$!
for _ in {1..100}; do
    [[ -e "$tmp_dir/hold-started" ]] && break
    sleep 0.05
done
[[ -e "$tmp_dir/hold-started" ]]
maint_run_id=12-concurrent
make_calls=$(wc -l < "$calls/make" | tr -d ' ')
if run_maint > "$tmp_dir/concurrent.out" 2> "$tmp_dir/concurrent.err"; then
    printf 'concurrent maintenance run unexpectedly succeeded\n' >&2
    exit 1
fi
grep -q 'reason=already_running' "$tmp_dir/concurrent.out"
grep -q 'another maintenance run holds the lock' "$tmp_dir/concurrent.err"
[[ $(wc -l < "$calls/make" | tr -d ' ') == "$make_calls" ]]
wait "$holder_pid"

# A stale lock whose PID now belongs to an unrelated live process is reclaimed.
printf '%s\tstale-boot\tstale-start\tstale-token\n' "$$" > "$state_dir/run.lock"
maint_run_id=13-stale-lock
stale_lock=$(run_maint)
grep -q 'status=ok' <<< "$stale_lock"

# A state-directory ENOSPC is reported to the journal with a failed status even
# though no raw report can be written on the full filesystem.
maint_run_id=14-disk-full
if MAINT_TEST_DISK_FULL=1 run_maint > "$tmp_dir/disk-full.out" 2> "$tmp_dir/disk-full.err"; then
    printf 'disk-full maintenance run unexpectedly succeeded\n' >&2
    exit 1
fi
grep -q 'status=failed' "$tmp_dir/disk-full.out"
grep -q 'reason=internal_error' "$tmp_dir/disk-full.out"
grep -q 'No space left on device' "$tmp_dir/disk-full.err"
grep -q 'unexpected failure' "$tmp_dir/disk-full.err"

# MAINT_VERIFY_TAGS still adds tagged passes after the untagged run.
: > "$calls/make"
maint_run_id=15-extra-tags
MAINT_VERIFY_TAGS='security dns' run_maint > /dev/null
[[ $(grep '^verify' "$calls/make" | tr '\n' '|') == 'verify|verify TAGS=security|verify TAGS=dns|' ]]

# A timer's PATH holds neither the virtualenv nor a hactl: gather finds ansible-inventory in the
# repository's .venv and the Home Assistant launcher in its own checkout.
gather_repo=$tmp_dir/gather-repo
gather_projects=$tmp_dir/gather-projects
bare_bin=$tmp_dir/bare-bin
mkdir -p "$gather_repo/ansible" "$gather_repo/.venv/bin" "$gather_projects/ha-config" "$bare_bin"
cp "$fake_bin/ansible-inventory" "$gather_repo/.venv/bin/ansible-inventory"
for tool in make tailscale; do cp "$fake_bin/$tool" "$bare_bin/$tool"; done
cat > "$gather_projects/ha-config/hactl" <<'EOF'
#!/usr/bin/env bash
printf '%s in %s\n' "$*" "$(basename "$PWD")"
EOF
chmod +x "$gather_projects/ha-config/hactl"
gather_out=$tmp_dir/gather-out
PATH="$bare_bin:/usr/bin:/bin" MAINT_REPO_DIR="$gather_repo" MAINT_PROJECTS_DIR="$gather_projects" \
    MAINT_SKIP_REPOS=1 MAINT_SKIP_DASHBOARD=1 MAINT_TEST_MODE_FILE="$mode_file" \
    MAINT_TEST_COUNTER_FILE="$counter_file" MAINT_TEST_MAKE_LOG="$calls/make" \
    "$repo_root/scripts/maint/gather.sh" "$gather_out" > /dev/null
grep -qx $'inventory-graph\t0' "$gather_out/manifest.tsv"
for check in home-drift sequoia-drift home-validate sequoia-validate; do
    grep -qx "$check"$'\t0' "$gather_out/manifest.tsv"
done
[[ $(cat "$gather_out/checks/home-drift.out") == 'drift -i home in ha-config' ]]
[[ $(cat "$gather_out/checks/sequoia-validate.out") == 'validate -i sequoia in ha-config' ]]

# Anyone can open an issue in a public repository, and the dashboard text reaches the interpreter:
# only an issue that Renovate opened is read, whatever a stranger's issue is called.
dashboard_bin=$tmp_dir/dashboard-bin
dashboard_out=$tmp_dir/dashboard-out
mkdir -p "$dashboard_bin" "$gather_projects/komodo-app-stacks"
cat > "$dashboard_bin/gh" <<'EOF'
#!/usr/bin/env bash
set -Eeuo pipefail
case "$1 $2" in
    "issue list") if [[ " $* " == *" --author app/renovate "* ]]; then printf '6\n'; else printf '99\n'; fi ;;
    "issue view") if [[ $3 == 6 ]]; then printf 'dashboard body\n'; else printf 'planted text\n'; fi ;;
    *) printf 'unexpected gh command: %s\n' "$*" >&2; exit 1 ;;
esac
EOF
chmod +x "$dashboard_bin/gh"
PATH="$dashboard_bin:$bare_bin:/usr/bin:/bin" MAINT_REPO_DIR="$gather_repo" MAINT_PROJECTS_DIR="$gather_projects" \
    MAINT_SKIP_REPOS=1 MAINT_SKIP_HA=1 MAINT_TEST_MODE_FILE="$mode_file" \
    MAINT_TEST_COUNTER_FILE="$counter_file" MAINT_TEST_MAKE_LOG="$calls/make" \
    "$repo_root/scripts/maint/gather.sh" "$dashboard_out" > /dev/null
grep -qx $'renovate-dashboard\t0' "$dashboard_out/manifest.tsv"
[[ $(cat "$dashboard_out/checks/renovate-dashboard.out") == 'dashboard body' ]]

# The age of each guest's last backup, from one read-only SSH call.
cat > "$fake_bin/ssh" <<'EOF'
#!/usr/bin/env bash
set -Eeuo pipefail
printf '%s\n' "$*" | head -n 1 >> "$MAINT_TEST_SSH_LOG"
mode=$(cat "$MAINT_TEST_BACKUP_MODE")
[[ "$mode" != down ]] || { printf 'ssh: no route\n' >&2; exit 255; }
printf '%s\n' '[{"vmid":101,"name":"web"},{"vmid":102,"name":"db"},{"vmid":103,"name":"scratch"},{"vmid":104,"name":"new"}]' \
    '[{"vmid":103,"name":"scratch","type":"lxc"}]'
now=$(date +%s)
age=30
[[ "$mode" != fresh ]] || age=1
printf '[{"vmid":101,"ctime":%s,"size":5},{"vmid":101,"ctime":%s,"size":5},{"vmid":102,"ctime":%s,"size":5},{"vmid":104,"ctime":%s,"size":5}]\n' \
    "$((now - 900000))" "$((now - 3600))" "$((now - age * 3600))" "$((now - 3600))"
EOF
chmod +x "$fake_bin/ssh"
backup_mode=$tmp_dir/backup-mode
export MAINT_TEST_BACKUP_MODE=$backup_mode MAINT_TEST_SSH_LOG=$calls/ssh MAINT_BACKUP_HOST=root@pve-1
backup_age() { PATH="$fake_bin:$PATH" "$repo_root/scripts/maint/backup-age.sh"; }
echo stale > "$backup_mode"
ages=$(backup_age)
[[ $(cut -f1,2 <<<"$ages" | tr '\t\n' ':|') == '101:0|102:1|104:0|' ]] || { printf 'backup ages: %s\n' "$ages" >&2; exit 1; }
grep -q 'guest 102 (db): the last backup, from .*Z, is older than 26 hours' <<<"$ages"
[[ $(MAINT_BACKUP_MAX_AGE_HOURS=48 backup_age | cut -f2 | sort -u) == 0 ]]
MAINT_BACKUP_GUESTS='103 999' backup_age > "$tmp_dir/ages"
grep -qx $'103\t1\tguest 103 (scratch) has no backup' "$tmp_dir/ages"
grep -qx $'999\t1\tguest 999 (unknown guest) has no backup' "$tmp_dir/ages"
ssh_calls=$(wc -l < "$calls/ssh")
# shellcheck disable=SC2016  # nothing may expand it
if MAINT_BACKUP_STORAGE='pbs; $(id)' backup_age 2>/dev/null; then exit 1; fi
[[ $(wc -l < "$calls/ssh") == "$ssh_calls" ]]

# Each check that starts to fail makes one card, and a new one only after it passed in between.
card_mode=$tmp_dir/card-mode
cat > "$tmp_dir/card-command" <<EOF
#!/usr/bin/env bash
[[ "\$*" == 'ops card' ]] || exit 9
cat >> "$calls/cards"
[[ "\$(cat "$card_mode")" == ok ]] || exit 1
printf '{"id":"t_1"}\n'
EOF
chmod +x "$tmp_dir/card-command"
: > "$calls/cards"
echo clean > "$mode_file"
cards() { wc -l < "$calls/cards" | tr -d ' '; }
expect_cards() {
    [[ $(cards) == "$1" ]] || { printf '%s cards after %s, expected %s\n' "$(cards)" "$maint_run_id" "$1" >&2; exit 1; }
}
failing_run() {
    maint_run_id=$1
    if run_maint > "$tmp_dir/cards.out" 2> "$tmp_dir/cards.err"; then
        printf '%s unexpectedly succeeded\n' "$1" >&2
        exit 1
    fi
}

failing_run 16-cards-off
expect_cards 0
export CARD_COMMAND="$tmp_dir/card-command ops card"

echo down > "$card_mode"
pushes=$(wc -l < "$calls/curl")
failing_run 17-board-down
grep -q 'status=failed' "$tmp_dir/cards.out"
if grep -q internal_error "$tmp_dir/cards.out"; then exit 1; fi
grep -q 'no card for backup-102' "$tmp_dir/cards.err"
(( $(wc -l < "$calls/curl") > pushes ))

echo ok > "$card_mode"
: > "$calls/cards"
failing_run 18-card
expect_cards 1
jq -e 'keys == ["body", "key", "title"] and .key == "maint:backup-102:2026-08-24" and .title == "Maintenance check fails: backup-102"
    and (.body | contains("guest 102 (db)") and contains("- review the fixture"))' "$calls/cards" > /dev/null
failing_run 19-repeat
expect_cards 1
echo down > "$backup_mode"
failing_run 20-list-down
expect_cards 2
grep -q '"key":"maint:backup-ages:' "$calls/cards"
echo stale > "$backup_mode"
failing_run 21-list-back
expect_cards 2
echo fresh > "$backup_mode"
maint_run_id=22-resolved
run_maint > /dev/null
expect_cards 2
[[ -z "$(ls "$state_dir/cards")" ]]
echo stale > "$backup_mode"
echo hostile > "$interpret_mode_file"
failing_run 23-back-again
expect_cards 3
# No text of a report chooses the repository that board-dispatch reads from the card.
tail -n 1 "$calls/cards" | python3 -B -c '
import json, sys, unicodedata
sys.path.insert(0, sys.argv[1])
from board_dispatch import REPO
body = json.load(sys.stdin)["body"]
assert not REPO.search(body), body
assert not [c for c in body if c not in "\n\t" and (unicodedata.category(c)[0] == "C" or unicodedata.category(c) in ("Zl", "Zp"))], ascii(body)
assert all(f"evil-{n}" in body for n in ("one", "two", "three", "four")), body
' "$repo_root/scripts/agent"

printf 'maintenance gather, compare, and run tests passed\n'
