#!/usr/bin/env bash
# Sends requests through a real sshd with the role's own SSH files. It runs as the current user, on the loopback interface, with a fake sudo.

set -Eeuo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
role=$repo_root/ansible/roles/agent_box
sshd=/usr/sbin/sshd
port=${AGENT_BOX_TEST_PORT:-22422}

fail() {
    printf 'agent box ssh: %s\n' "$1" >&2
    [[ ! -s "$tmp_dir/sshd.log" ]] || tail -n 20 "$tmp_dir/sshd.log" >&2
    exit 1
}

if [[ ! -x "$sshd" ]]; then
    [[ -z "${CI:-}" ]] || { printf 'agent box ssh: CI has to run this test, which needs %s\n' "$sshd" >&2; exit 1; }
    printf 'the SSH test needs %s\n' "$sshd"
    exit 0
fi

tmp_dir=$(mktemp -d)
server=
cleanup() {
    [[ -z "$server" ]] || kill "$server" 2>/dev/null || true
    rm -rf "$tmp_dir"
}
trap cleanup EXIT

for key in host other-host gate stranger; do
    ssh-keygen -q -t ed25519 -N '' -C test -f "$tmp_dir/$key"
done

# The values that the role fills in on the ops box, and on the brain for its client files.
render() {
    sed -e '/^{%.*%}$/d' \
        -e 's|{{ agent_box_side.gate_user }}|'"$(id -un)"'|; s|{{ agent_box_side.peer_user }}|'"$(id -un)"'|' \
        -e 's|{{ agent_box_side.gate }}|ops-gate|; s|{{ agent_box_side.peer }}|ops|g' \
        -e "s|{{ agent_box_peer_address or 'unset.invalid' }}|127.0.0.1|; s|{{ agent_box_peer_address }}|127.0.0.1|" \
        -e "s|{{ agent_box_peer_gate_key.*}}|$(cut -d' ' -f1,2 "$tmp_dir/gate.pub")|" \
        -e "s|{{ agent_box_peer_host_key.*}}|$(cut -d' ' -f1,2 "$tmp_dir/host.pub")|" \
        -e "s|/etc/agent-box/ops.key|$tmp_dir/gate|; s|/etc/agent-box/|$tmp_dir/|; s|/usr/local/bin/|$tmp_dir/|; s|Port 22$|Port $port|" \
        "$role/templates/$1.j2" > "$tmp_dir/$2"
    ! grep -q '{{' "$tmp_dir/$2" || fail "$1 has a value this test does not know"
}
render authorized_keys authorized_keys
render known_hosts ops.known_hosts
render ssh_config ops.ssh_config
render sshd.conf gate.conf

cat > "$tmp_dir/sudo" <<'SUDO'
#!/usr/bin/env bash
printf '{"status":"ok","summary":"%s","stdin":"%s"}\n' "$*" "$(cat)"
SUDO
sed "s|/usr/bin/sudo|$tmp_dir/sudo|" "$repo_root/scripts/agent/ops-gate" > "$tmp_dir/ops-gate"
sed "s|/etc/agent-box/|$tmp_dir/|" "$repo_root/scripts/agent/ops-dispatch" > "$tmp_dir/ops-dispatch"
chmod 755 "$tmp_dir/sudo" "$tmp_dir/ops-gate" "$tmp_dir/ops-dispatch"
{
    printf 'ListenAddress 127.0.0.1\nPort %s\nPidFile none\nUsePAM no\nStrictModes no\nSubsystem sftp internal-sftp\n' "$port"
    printf 'HostKey %s\n' "$tmp_dir/host"
    cat "$tmp_dir/gate.conf"
} > "$tmp_dir/sshd_config"
"$sshd" -D -e -f "$tmp_dir/sshd_config" 2> "$tmp_dir/sshd.log" &
server=$!
for _ in $(seq 1 50); do
    ! grep -q 'Server listening' "$tmp_dir/sshd.log" || break
    sleep 0.1
done

called='-n -u agent /usr/local/bin/agent-dispatch'
answer=$(printf 'look' | "$tmp_dir/ops-dispatch" homelab-infra read --detach) || fail "a good request failed: $answer"
[[ "$(jq -r '"\(.summary)|\(.stdin)"' <<<"$answer")" == "$called homelab-infra read --detach|look" ]] || fail "a good request arrived as $answer"

# shellcheck disable=SC2016  # the request is meant to be literal
for request in 'sh -c "id"' 'read; id' $'read\nid' '$(id)' '-oProxyCommand=id'; do
    answer=$("$tmp_dir/ops-dispatch" "$request" </dev/null) && fail "accepted: $request"
    [[ "$(jq -r .stop_reason <<<"$answer")" == usage ]] || fail "$request gave $answer"
done

client=(ssh -F "$tmp_dir/ops.ssh_config")
answer=$("${client[@]}" -T ops </dev/null 2>/dev/null) || true
[[ "$(jq -r .stop_reason <<<"$answer")" == usage ]] || fail "asking for a shell gave $answer"
answer=$("${client[@]}" -s ops sftp </dev/null 2>/dev/null) || true
[[ "$(jq -r .summary <<<"$answer")" == "$called internal-sftp" ]] || fail "asking for sftp gave $answer"
! "${client[@]}" -o ClearAllForwardings=no -o ExitOnForwardFailure=yes -R 0:127.0.0.1:"$port" ops --job x </dev/null >/dev/null 2>&1 \
    || fail 'a remote forwarding was accepted'
answer=$("${client[@]}" -W 127.0.0.1:"$port" ops </dev/null 2>/dev/null) || true
[[ -z "$answer" ]] || fail 'the gate forwards connections'

unreachable() {
    answer=$("$tmp_dir/ops-dispatch" --job x </dev/null) && fail "$1 was accepted"
    [[ "$(jq -r .stop_reason <<<"$answer")" == unreachable ]] || fail "$1 gave $answer"
}
cp "$tmp_dir/authorized_keys" "$tmp_dir/good_keys"
sed 's|from="[^"]*"|from="192.0.2.1"|' "$tmp_dir/good_keys" > "$tmp_dir/authorized_keys"
unreachable 'a request from another address'
sed "s|ssh-ed25519 .*|$(cat "$tmp_dir/stranger.pub")|" "$tmp_dir/good_keys" > "$tmp_dir/authorized_keys"
unreachable 'an unknown key'
cp "$tmp_dir/good_keys" "$tmp_dir/authorized_keys"
printf 'ops %s\n' "$(cat "$tmp_dir/other-host.pub")" > "$tmp_dir/ops.known_hosts"
unreachable 'another host key'
kill "$server"
server=
unreachable 'a box that is away'

printf 'agent box ssh test passed\n'
