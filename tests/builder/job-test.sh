#!/usr/bin/env bash
# Runs whole jobs through the real unit, handed over by the real dispatcher code, with a fake agent.

set -Eeuo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
role=$repo_root/ansible/roles/builder

fail() {
    printf 'builder job: %s\n' "$1" >&2
    exit 1
}

if [[ "${1:-}" != installed ]]; then
    if [[ ! -d /run/systemd/system ]] || ! command -v jq >/dev/null || ! sudo -n true 2>/dev/null; then
        [[ -z "${CI:-}" ]] || fail 'CI has to run the job tests, which need systemd, jq and sudo'
        printf 'the job tests need Linux with systemd, jq and sudo\n'
        exit 0
    fi
    for path in /etc/builder /var/lib/builder /usr/local/lib/builder /usr/local/sbin/build-job; do
        [[ ! -e "$path" ]] || fail "$path exists, so this may be a builder; the test would overwrite it"
    done
    ! id builder >/dev/null 2>&1 || fail 'a user named builder exists; the test would remove it'
    sudo bash "$0" installed
    exit 0
fi

tmp_dir=$(mktemp -d)
cleanup() {
    systemctl stop 'build-job@*.service' model-gateway.service 2>/dev/null || true
    rm -rf "$tmp_dir" /etc/builder /var/lib/builder /usr/local/lib/builder /usr/local/sbin/build-job \
        /etc/systemd/system/build-job@.service /etc/systemd/system/model-gateway.service
    systemctl daemon-reload
    userdel builder
}
trap cleanup EXIT

useradd --system --user-group --no-create-home --shell /usr/sbin/nologin builder
install -d /etc/builder /var/lib/builder /usr/local/lib/builder/agents
install -m 0755 "$role/files/build-job" /usr/local/sbin/build-job
install -m 0755 "$role/files/run-job" "$role/files/finish-job" "$role/files/read-progress" /usr/local/lib/builder/
install -m 0644 "$role/files/instructions.md" "$role/files/result.schema.json" /usr/local/lib/builder/
printf '#!/bin/sh\n' > /usr/local/lib/builder/check-isolation
chmod 0755 /usr/local/lib/builder/check-isolation
sed 's/{{ builder_job_timeout }}/5min/; s/{{ builder_memory_max }}/1G/; s/{{ builder_cpu_quota }}/200%/' "$role/templates/build-job@.service.j2" \
    > /etc/systemd/system/build-job@.service
printf '[Unit]\nStopWhenUnneeded=yes\n[Service]\nExecStart=/bin/sleep infinity\n' > /etc/systemd/system/model-gateway.service
printf 'secret\n' > /etc/builder/plan.conf
chmod 0600 /etc/builder/plan.conf
printf 'BUILD_AGENT=fake\nBUILD_JOBS=2\nBUILD_SETUP_TIMEOUT=1m\n' > /etc/builder/builder.env
cat > /usr/local/lib/builder/agents/fake <<'AGENT'
#!/usr/bin/env bash
set -eu
grep -q 'please build' "$1"
printf 'working\n' > "$5"
job=${PWD%/work/repo}
for path in /etc/builder/plan.conf "$job/state" "$job/in/request.json" "$job/planted" /var/lib/builder/planted; do
    if [[ -f "$path" && "$path" != */request.json ]] && cat "$path" >/dev/null 2>&1; then echo "can read $path" >> "$5"; fi
    if touch "$path/x" "$path" 2>/dev/null; then echo "can write $path" >> "$5"; fi
done
if grep -q 'then fail' "$1"; then exit 1; fi
if grep -q 'and wait' "$1"; then
    printf '{"type":"assistant","message":{"id":"m","usage":{},"content":[{"type":"tool_use","name":"Bash","input":{"command":"make test"}}]}}\n' >> "$5"
    printf 'private\n' > /tmp/mine
    while [[ ! -e "$BUILD_PICTURES/go" ]]; do sleep 0.2; done
fi
if grep -q 'and pry' "$1"; then
    for root in /proc/[0-9]*/root; do
        if cat "$root/tmp/mine" >/dev/null 2>&1; then echo 'reads the files of another job' >> "$5"; fi
    done
fi
printf 'b\n' > a.txt
git commit -qam 'Use b'
for name in after before alone; do printf '%s' "$name" > "$BUILD_PICTURES/$name.png"; done
jq -n '{status: "ok", summary: "Done.", title: "Use b", description: "", checks: [], check_live: [], undo: "",
    pictures: [{file: "after.png", before: "before.png", caption: "One"}, {file: "../alone.png", caption: "Two"}],
    followups: [], stop_reason: null, cost_usd: 0}' > "$4"
AGENT
chmod 0755 /usr/local/lib/builder/agents/fake
systemctl daemon-reload

export HOME=$tmp_dir GIT_CONFIG_NOSYSTEM=1
git init -q -b main "$tmp_dir/repo"
printf 'a\n' > "$tmp_dir/repo/a.txt"
git -C "$tmp_dir/repo" add a.txt
git -C "$tmp_dir/repo" -c user.name=t -c user.email=t@example.invalid commit -qm 'Start'

# Hands a job over as the dispatcher does, whose files only their owner can read.
submit() (
    umask 077
    git -C "$tmp_dir/repo" bundle create --quiet "$tmp_dir/repo.bundle" --branches
    PYTHONDONTWRITEBYTECODE=1 python3 - "$repo_root/scripts/agent" "$1" "$tmp_dir/repo.bundle" "$2" <<'PY'
import subprocess
import sys
from pathlib import Path
library, job, bundle, prompt = sys.argv[1:]
sys.path.insert(0, library)
import build_change
class Here:
    def call(self, action, job, stdin=None, timeout=None):
        subprocess.run(["build-job", action, job], stdin=stdin, timeout=timeout, check=True)
build_change.submit(Here(), job, Path(bundle), f"builder/{job}", "main", prompt)
PY
)

ended() {
    local state
    for _ in $(seq 1 100); do
        state=$(build-job status "$1")
        [[ "$(jq -r .state <<<"$state")" == running ]] || break
        sleep 0.2
    done
    printf '%s\n' "$state"
}

good=20260101T000000Z-aaaaaa
# Another submit is on its way at the same moment; this one waits for it.
exec 8>/run/build-job.lock
flock 8
( sleep 2 ) 8>&8 &
exec 8>&-
submit "$good" 'please build'
state=$(ended "$good")
[[ "$(jq -r '"\(.state) \(.result)"' <<<"$state")" == 'finished success' ]] \
    || fail "a good job ended as $state: $(build-job fetch "$good" setup.log 2>&1 | tail -n 3)"
[[ "$(build-job fetch "$good" worker.log)" == working ]] || fail "the job reaches too much: $(build-job fetch "$good" worker.log)"
[[ "$(build-job fetch "$good" result.json | jq -r '.title')" == 'Use b' ]] || fail 'the answer is not handed over'
build-job fetch "$good" change.patch | git -C "$tmp_dir/repo" apply --check || fail 'the patch does not apply'
[[ -z "$(ls -A "/var/lib/builder/$good/work")" ]] || fail 'the working copy stays behind'

bad=20260101T000000Z-bbbbbb
submit "$bad" 'please build, then fail'
state=$(ended "$bad")
[[ "$(jq -r '"\(.state) \(.result)"' <<<"$state")" == 'finished exit-code' ]] || fail "a failed job ended as $state"
[[ "$(build-job fetch "$bad" result.json | jq -r .status)" == failed ]] || fail 'a failed job leaves no answer'

# Two jobs run beside each other, a third one waits, and neither sees the other.
long=20260101T000000Z-cccccc pry=20260101T000000Z-dddddd third=20260101T000000Z-eeeeee
submit "$long" 'please build and wait'
for _ in $(seq 1 50); do
    state=$(build-job status "$long")
    [[ "$(jq -r '.progress.actions[0].what? // empty' <<<"$state")" != 'make test' ]] || break
    sleep 0.2
done
[[ "$(jq -r '"\(.state) \(.progress.phase) \(.progress.actions[0].what)"' <<<"$state")" == 'running build make test' ]] || fail "the progress of a job is $state"
grep -q 'make test' < <(build-job tail "$long") || fail 'the log of a running job is not shown'
submit "$pry" 'please build and pry'
[[ "$(jq -r .result <<<"$(ended "$pry")")" == success ]] || fail 'a second job did not run beside the first'
# An older systemd ignores the setting that hides the processes of another job.
if (( $(systemctl --version | sed -n '1s/^systemd \([0-9]*\).*/\1/p') >= 257 )); then
    [[ "$(build-job fetch "$pry" worker.log)" == working ]] || fail "$(build-job fetch "$pry" worker.log)"
fi
sed -i 's/^BUILD_JOBS=.*/BUILD_JOBS=1/' /etc/builder/builder.env
if submit "$third" 'please build' 2>/dev/null; then fail 'a job started although all slots are taken'; fi
build-job stop "$long"
[[ "$(jq -r .state <<<"$(ended "$long")")" == finished ]] || fail 'a stopped job goes on'

for job in "$good" "$bad" "$long" "$pry"; do
    build-job remove "$job"
done
[[ -z "$(ls -A /var/lib/builder)" ]] || fail 'a removed job leaves files behind'
printf 'builder job: whole jobs passed\n'
