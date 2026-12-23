#!/usr/bin/env bash

set -Eeuo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
role=$repo_root/ansible/roles/forgejo_runner
python=${FORGEJO_RUNNER_TEST_PYTHON:-$repo_root/.venv/bin/python}
tmp_dir=$(mktemp -d "${TMPDIR:-/tmp}/forgejo-runner-test.XXXXXX")
trap 'rm -rf "$tmp_dir"' EXIT

fail() {
    printf 'forgejo runner: %s\n' "$1" >&2
    exit 1
}

# Jobs get no engine socket, and the token stays out of the configuration.
"$python" - "$role/templates/config.yaml.j2" "$role/defaults/main.yml" <<'PY'
import json
import sys
import jinja2
import yaml

env = jinja2.Environment(trim_blocks=True, undefined=jinja2.StrictUndefined)
env.filters["to_json"] = json.dumps
with open(sys.argv[2]) as f:
    values = yaml.safe_load(f)
values |= {
    "forgejo_runner_url": "https://git.example.org",
    "forgejo_runner_uuid": "00000000-0000-0000-0000-000000000000",
    "forgejo_runner_token": "test-token",
}
with open(sys.argv[1]) as f:
    text = env.from_string(f.read()).render(values)
config = yaml.safe_load(text)
assert config["container"]["docker_host"] == "-"
assert "--init" in config["container"]["options"].split()
assert config["container"]["privileged"] is False
assert config["container"]["valid_volumes"] == []
connection = config["server"]["connections"]["forgejo"]
assert connection["labels"] == values["forgejo_runner_labels"]
assert "token" not in connection and "test-token" not in text
PY

fake_bin=$tmp_dir/bin
mkdir -p "$fake_bin"
cat >"$fake_bin/systemctl" <<'SH'
#!/bin/sh
exit "${FAKE_UNIT:-0}"
SH
cat >"$fake_bin/timeout" <<'SH'
#!/bin/sh
shift 3
exec "$@"
SH
cat >"$fake_bin/podman" <<'SH'
#!/bin/sh
case "$1" in
    system) exit "${FAKE_STORAGE:-0}" ;;
    ps)
        printf '%s\n' "$*" >"$FAKE_DIR/ps"
        [ -z "${FAKE_OVERDUE:-}" ] || printf '%s\n' "$FAKE_OVERDUE"
        exit "${FAKE_PS:-0}"
        ;;
esac
SH
cat >"$fake_bin/ss" <<'SH'
#!/bin/sh
printf '%s\n' "${FAKE_SS-$DEFAULT_SS}"
SH
cat >"$fake_bin/curl" <<'SH'
#!/bin/sh
printf '%s\n' "$*" >"$FAKE_DIR/curl"
exit "${FAKE_CURL:-0}"
SH
chmod +x "$fake_bin"/*

readonly connection='0 0 192.0.2.10:40000 198.51.100.1:443 users:(("forgejo-runner",pid=1,fd=9)) cubic'
export FAKE_DIR=$tmp_dir DEFAULT_SS="$connection lastsnd:600 lastrcv:500 lastack:500"
export RUNNER_JOB_ALERT_MINUTES=60 RUNNER_FORGEJO_PORT=443 RUNNER_PUSH_CONFIG=$tmp_dir/push.conf
printf 'url = "https://uptime.invalid/api/push/push-secret"\n' >"$RUNNER_PUSH_CONFIG"

watchdog() {
    rm -f "$tmp_dir/curl"
    env PATH="$fake_bin:$PATH" "$@" bash "$role/files/forgejo-runner-watchdog" >"$tmp_dir/out" 2>&1
}
pings() {
    watchdog "$@" || fail "a healthy runner failed ($*): $(<"$tmp_dir/out")"
    [[ -e "$tmp_dir/curl" ]] || fail "a healthy runner sent no ping ($*)"
}
stays_silent() {
    local reason=$1
    shift
    ! watchdog "$@" || fail "a fault went unnoticed: $reason"
    [[ ! -e "$tmp_dir/curl" ]] || fail "a fault still sent a ping: $reason"
    grep -q "$reason" "$tmp_dir/out" || fail "the journal misses the reason: $reason"
}

pings FAKE_UNIT=0
grep -q -- 'until=60m' "$tmp_dir/ps" || fail 'the age limit of a job is not passed on'
! grep -q push-secret "$tmp_dir/curl" || fail 'the token of the push monitor is an argument'
pings FAKE_SS="$connection lastsnd:3"
pings FAKE_SS="$connection lastrcv:999999
$connection lastrcv:10"

stays_silent 'not running' FAKE_UNIT=3
stays_silent 'storage damaged' FAKE_STORAGE=125
stays_silent 'cannot list' FAKE_PS=125
stays_silent 'more than 60 minutes: FORGEJO-ACTIONS-TASK-1' FAKE_OVERDUE=FORGEJO-ACTIONS-TASK-1
stays_silent 'nothing heard' FAKE_SS="$connection lastrcv:120001"
stays_silent 'nothing heard' FAKE_SS=
stays_silent 'nothing heard' FAKE_SS='0 0 192.0.2.10:40000 198.51.100.1:443 users:(("curl",pid=2,fd=3)) lastrcv:1'

! watchdog FAKE_CURL=22 || fail 'a refused ping went unnoticed'

env PATH="$fake_bin:$PATH" bash -c 'rm -f "$FAKE_DIR/curl"; bash "$1" --check' _ "$role/files/forgejo-runner-watchdog" \
    || fail '--check failed on a healthy runner'
[[ ! -e "$tmp_dir/curl" ]] || fail '--check sent a ping'

rm "$RUNNER_PUSH_CONFIG"
watchdog FAKE_UNIT=0 || fail 'a runner without a push monitor failed'
[[ ! -e "$tmp_dir/curl" ]] || fail 'a ping went out without a push monitor'

printf 'forgejo runner tests passed\n'
