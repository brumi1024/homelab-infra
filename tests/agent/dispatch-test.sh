#!/usr/bin/env bash

set -Eeuo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
script=$repo_root/scripts/agent/agent-dispatch
tmp_dir=$(mktemp -d "${TMPDIR:-/tmp}/agent-dispatch-test.XXXXXX")
trap 'rm -rf "$tmp_dir"' EXIT

unset SUDO_USER
fake=$tmp_dir/claude
scenario_file=$tmp_dir/scenario
args_file=$tmp_dir/args
env_capture=$tmp_dir/env
projects=$tmp_dir/projects
state=$tmp_dir/state
env_file=$tmp_dir/worker.env
ntfy_file=$tmp_dir/ntfy.env
fake_curl=$tmp_dir/curl
curl_log=$tmp_dir/curl.log

mkdir -p "$projects"
git init --quiet --bare --initial-branch=main "$tmp_dir/origin.git"
git clone --quiet "$tmp_dir/origin.git" "$projects/homelab-infra" 2>/dev/null
git -C "$projects/homelab-infra" -c user.name=t -c user.email=t@t commit --quiet --allow-empty -m init
git -C "$projects/homelab-infra" push --quiet origin main
mkdir -p "$projects/homelab-infra/.venv"
: > "$env_file"
printf 'NTFY_URL=https://ntfy.test/agent-hub\nNTFY_TOKEN=tk_testtoken\n' > "$ntfy_file"

cat > "$fake_curl" <<EOF
#!/usr/bin/env bash
{
    printf 'ARGS %s\n' "\$*"
    while (( \$# > 0 )); do
        [[ "\$1" == --config ]] && printf 'CONFIG %s\n' "\$(cat "\$2")"
        shift
    done
    printf 'BODY %s\n' "\$(cat)"
} >> "$curl_log"
EOF
chmod 755 "$fake_curl"

cat > "$fake" <<EOF
#!/usr/bin/env bash
set -Eeuo pipefail
scenario=\$(cat "$scenario_file")
if [[ "\${1:-}" == auth ]]; then
    if [[ "\$scenario" == api-login ]]; then
        printf '%s\n' '{"loggedIn":true,"authMethod":"api_key"}'
    else
        printf '%s\n' '{"loggedIn":true,"authMethod":"claude.ai"}'
    fi
    exit 0
fi
printf '%s\n' "\$@" > "$args_file"
env > "$env_capture"
pwd > "$tmp_dir/cwd"
git branch --show-current > "$tmp_dir/branch" 2>/dev/null || true
prompt=\$(cat)
[[ "\$prompt" == *"check the estate"* || "\$prompt" == *"make a change"* ]]
init='{"type":"system","subtype":"init","apiKeySource":"none"}'
ok='{"status":"ok","summary":"All hosts match.","artifacts":[{"kind":"report","ref":"make verify"}],"approval":null,"followups":[]}'
case "\$scenario" in
    valid)
        printf '%s\n' "\$init" "{\"type\":\"result\",\"subtype\":\"success\",\"session_id\":\"sess-1\",\"total_cost_usd\":0.02,\"structured_output\":\$ok}"
        ;;
    api-key)
        printf '%s\n' '{"type":"system","subtype":"init","apiKeySource":"ANTHROPIC_API_KEY"}' \
            "{\"type\":\"result\",\"subtype\":\"success\",\"session_id\":\"sess-1\",\"total_cost_usd\":0.02,\"structured_output\":\$ok}"
        ;;
    invalid)
        printf '%s\n' "\$init" '{"type":"result","subtype":"success","session_id":"sess-1","total_cost_usd":0.02,"structured_output":{"status":"great","summary":"x"}}'
        ;;
    budget)
        printf '%s\n' "\$init" '{"type":"result","subtype":"error_max_budget_usd","session_id":"sess-1","total_cost_usd":0.51}'
        ;;
    not-logged-in)
        printf '%s\n' "\$init" '{"type":"result","subtype":"error_during_execution","is_error":true,"result":"Not logged in. Please run /login"}'
        ;;
    timeout)
        sleep 5
        ;;
    pr)
        printf '%s\n' "\$init" '{"type":"result","subtype":"success","session_id":"sess-2","total_cost_usd":0.4,"structured_output":{"status":"ok","summary":"Opened a pull request.","artifacts":[{"kind":"pull_request","ref":"https://example.test/pr/1"}],"approval":null,"followups":[]}}'
        ;;
    asks-approval)
        printf '%s\n' "\$init" '{"type":"result","subtype":"success","session_id":"sess-3","total_cost_usd":0.1,"structured_output":{"status":"needs_approval","summary":"Run it?","artifacts":[],"approval":{"command":"make baseline APPLY=1","hosts":["docker"],"diff_summary":"x"},"followups":[]}}'
        ;;
esac
EOF
chmod 755 "$fake"

pass=0
fail() {
    printf 'FAIL: %s\n' "$*" >&2
    exit 1
}

dispatch() {
    local prompt=$1
    shift
    printf '%s' "$prompt" | AGENT_DISPATCH_LIB="$repo_root/scripts/agent" \
        AGENT_DISPATCH_PROJECTS="$projects" AGENT_DISPATCH_STATE="$state" \
        AGENT_DISPATCH_ENV_FILE="$env_file" AGENT_DISPATCH_CLAUDE_BIN="$fake" \
        AGENT_DISPATCH_NTFY_FILE="$ntfy_file" AGENT_DISPATCH_CURL_BIN="$fake_curl" AGENT_DISPATCH_DETACH_INLINE=1 \
        AGENT_DISPATCH_TIMEOUT="${test_timeout:-30}" ANTHROPIC_API_KEY=fake-key-must-not-leak \
        "$script" "$@"
}

query() {
    AGENT_DISPATCH_STATE="$state" "$script" --job "$1"
}

has_pair() {
    grep -qx -- "$2" < <(grep -A1 -x -- "$1" "$args_file")
}

expect() {
    local name=$1 output=$2
    shift 2
    jq -e "$@" <<<"$output" >/dev/null || fail "$name: $output"
    pass=$((pass + 1))
}

echo valid > "$scenario_file"
out=$(dispatch 'check the estate' homelab-infra read)
expect 'valid result' "$out" '.status == "ok" and .session_id == "sess-1" and .cost_usd == 0.02 and .repo == "homelab-infra" and .mode == "read" and (.job_id | test("^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}$")) and .stop_reason == null'
job=$(jq -r .job_id <<<"$out")
[[ -r "$state/jobs/$job/result.json" ]] || fail 'result not stored'
has_pair --permission-mode dontAsk || fail 'dontAsk not passed'
has_pair --permission-prompts none || fail 'permission prompts not disabled'
for flag in --permission-prompts --strict-mcp-config --mcp-config --settings --json-schema --max-budget-usd --max-turns; do
    grep -qx -- "$flag" "$args_file" || fail "missing $flag"
done
! grep -qx -- '--bare' "$args_file" || fail '--bare passed'
! grep -q '^ANTHROPIC_' "$env_capture" || fail 'ANTHROPIC_ variable reached the worker'
[[ "$(cat "$tmp_dir/cwd")" == "$projects/homelab-infra" ]] || fail 'read worker not in the main checkout'
pass=$((pass + 1))

out=$(dispatch 'check the estate again' homelab-infra read --resume "$job")
expect 'resume' "$out" '.status == "ok"'
has_pair --resume sess-1 || fail 'resume session not passed'

out=$(dispatch 'check the estate' homelab-infra read --resume 20260101T000000Z-abcdef) && fail 'unknown job accepted'
expect 'unknown resume job' "$out" '.status == "blocked"'

out=$(dispatch 'check the estate' homelab-infra read --resume '../../etc') && fail 'malformed job accepted'
expect 'malformed resume job' "$out" '.status == "blocked"'

out=$(dispatch 'check the estate' some-other-repo read) && fail 'repo outside allowlist accepted'
expect 'allowlist' "$out" '.status == "blocked" and .stop_reason == "usage"'

out=$(dispatch 'check the estate' homelab-infra apply) && fail 'apply mode accepted'
expect 'apply not built' "$out" '.status == "blocked" and .stop_reason == "usage"'

out=$(dispatch '   ' homelab-infra read) && fail 'empty prompt accepted'
expect 'empty prompt' "$out" '.status == "blocked"'

out=$(dispatch "$(head -c 40000 /dev/zero | tr '\0' a)" homelab-infra read) && fail 'oversized prompt accepted'
expect 'oversized prompt' "$out" '.status == "blocked"'

printf 'OP_SERVICE_ACCOUNT_TOKEN="op-test"\n' > "$env_file"
out=$(dispatch 'check the estate' homelab-infra read)
expect 'env file passthrough' "$out" '.status == "ok"'
grep -qx 'OP_SERVICE_ACCOUNT_TOKEN=op-test' "$env_capture" || fail 'env file value not passed'

printf 'ANTHROPIC_API_KEY=fake-key\n' > "$env_file"
out=$(dispatch 'check the estate' homelab-infra read) && fail 'API key in env file accepted'
expect 'API key in env file' "$out" '.status == "failed" and .stop_reason == "setup"'
: > "$env_file"

echo api-login > "$scenario_file"
out=$(dispatch 'check the estate' homelab-infra read) && fail 'non-plan login accepted'
expect 'auth self-test' "$out" '.stop_reason == "self_test"'

echo api-key > "$scenario_file"
out=$(dispatch 'check the estate' homelab-infra read) && fail 'API key source accepted'
expect 'api key source' "$out" '.stop_reason == "self_test" and (.summary | contains("--bare"))'

echo not-logged-in > "$scenario_file"
out=$(dispatch 'check the estate' homelab-infra read) && fail 'unauthenticated run accepted'
expect 'bare default detection' "$out" '.stop_reason == "self_test"'

echo invalid > "$scenario_file"
out=$(dispatch 'check the estate' homelab-infra read) && fail 'invalid output accepted'
expect 'schema validation' "$out" '.stop_reason == "invalid_output"'

echo budget > "$scenario_file"
out=$(dispatch 'check the estate' homelab-infra read) && fail 'budget stop accepted'
expect 'budget stop' "$out" '.stop_reason == "budget"'

echo timeout > "$scenario_file"
out=$(test_timeout=1 dispatch 'check the estate' homelab-infra read) && fail 'timeout accepted'
expect 'timeout' "$out" '.stop_reason == "timeout"'

echo valid > "$scenario_file"
mkdir -p "$state/locks"
exec {lock_a}>"$state/locks/slot-1"
exec {lock_b}>"$state/locks/slot-2"
flock -n "$lock_a"
flock -n "$lock_b"
out=$(dispatch 'check the estate' homelab-infra read) && fail 'third concurrent job accepted'
expect 'concurrency limit' "$out" '.stop_reason == "busy"'
exec {lock_a}>&- {lock_b}>&-

echo pr > "$scenario_file"
out=$(dispatch 'make a change' homelab-infra change)
expect 'change result' "$out" '.status == "ok" and .mode == "change" and .artifacts[0].kind == "pull_request"'
change_job=$(jq -r .job_id <<<"$out")
worktree=$(jq -r .worktree "$state/jobs/$change_job/request.json")
[[ "$worktree" == "$projects/.dispatch/homelab-infra/$change_job" && -d "$worktree" ]] || fail "change worktree not recorded: $worktree"
[[ "$(cat "$tmp_dir/cwd")" == "$worktree" ]] || fail 'change worker did not run in its worktree'
[[ "$(cat "$tmp_dir/branch")" == "dispatch/$change_job" ]] || fail 'change worker not on its own branch'
has_pair --permission-mode auto || fail 'change mode not in auto'
grep -qx -- "$repo_root/scripts/agent/change.settings.json" "$args_file" || fail 'change settings not passed'
has_pair --max-budget-usd 3.00 || fail 'change budget not passed'
[[ "$(git -C "$projects/homelab-infra" branch --show-current)" == main ]] || fail 'main checkout moved'
[[ -L "$worktree/.venv" ]] || fail 'virtualenv not linked into the worktree'
[[ ! -s "$curl_log" ]] || fail 'attached job notified'
pass=$((pass + 1))

out=$(dispatch 'make a change' homelab-infra change --resume "$change_job")
expect 'change resume' "$out" '.status == "ok"'
[[ "$(cat "$tmp_dir/cwd")" == "$worktree" ]] || fail 'change resume left the worktree'
has_pair --resume sess-2 || fail 'change resume session not passed'

out=$(dispatch 'check the estate' homelab-infra read --resume "$change_job") && fail 'cross-mode resume accepted'
expect 'cross-mode resume' "$out" '.status == "blocked"'

echo asks-approval > "$scenario_file"
out=$(dispatch 'make a change' homelab-infra change) && fail 'approval request accepted'
expect 'no approval without apply' "$out" '.status == "blocked" and .approval == null'

echo pr > "$scenario_file"
out=$(dispatch 'make a change' homelab-infra change --detach)
expect 'detach accepted' "$out" '.status == "running" and (.job_id | test("^[0-9]{8}T"))'
detached_job=$(jq -r .job_id <<<"$out")
for _ in $(seq 1 50); do
    [[ -s "$curl_log" ]] && break
    sleep 0.2
done
out=$(query "$detached_job")
expect 'detached result' "$out" '.status == "ok" and .artifacts[0].ref == "https://example.test/pr/1"'
grep -q '^BODY Opened a pull request\.' "$curl_log" || fail 'detached result not pushed'
grep -q 'pull_request: https://example.test/pr/1' "$curl_log" || fail 'pull request missing from push'
grep -q '^CONFIG header = "Authorization: Bearer tk_testtoken"' "$curl_log" || fail 'token not sent'
! grep -q tk_testtoken < <(grep '^ARGS' "$curl_log") || fail 'token on the curl command line'
grep -q -- 'Title: homelab-infra change: ok' "$curl_log" || fail 'push title'
! grep -q 'tk_testtoken' "$env_capture" || fail 'ntfy token reached the worker'
pass=$((pass + 1))

mkdir -p "$state/jobs/20260101T000000Z-aaaaaa"
printf '{"repo":"homelab-infra","mode":"change"}' > "$state/jobs/20260101T000000Z-aaaaaa/request.json"
out=$(query 20260101T000000Z-aaaaaa)
expect 'running job query' "$out" '.status == "running" and .repo == "homelab-infra"'
out=$(query 20260101T000000Z-bbbbbb) && fail 'unknown job query accepted'
expect 'unknown job query' "$out" '.status == "blocked"'
out=$(query '../x') && fail 'malformed job query accepted'
expect 'malformed job query' "$out" '.status == "blocked"'
out=$(SUDO_USER=hermes "$script" --run-job "$detached_job") && fail 'run-job under sudo accepted'
expect 'run-job is internal' "$out" '.status == "blocked"'
echo valid > "$scenario_file"

# Under sudo the overrides must be ignored. An oversized prompt stops the run before any worker starts,
# and a bogus library path would surface in the summary if it were honoured.
: > "$args_file"
out=$(head -c 40000 /dev/zero | tr '\0' a | SUDO_USER=hermes AGENT_DISPATCH_LIB="$tmp_dir/bogus" \
    AGENT_DISPATCH_PROJECTS="$projects" AGENT_DISPATCH_CLAUDE_BIN="$fake" "$script" homelab-infra read) || true
[[ ! -s "$args_file" ]] || fail 'overrides honoured under sudo'
# shellcheck disable=SC2016  # $tmp is a jq variable
expect 'sudo ignores overrides' "$out" --arg tmp "$tmp_dir" '.status != "ok" and (.summary | contains($tmp) | not)'

printf 'dispatch-test: %d checks passed\n' "$pass"
