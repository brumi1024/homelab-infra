#!/usr/bin/env bash
# Sends real packets through the rendered rules: a host with a published port, and its neighbours, as network namespaces.

set -Eeuo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
python=${TAILNET_PORTS_TEST_PYTHON:-$repo_root/.venv/bin/python}

fail() {
    printf 'tailnet ports: %s\n' "$1" >&2
    exit 1
}

render() {
    "$python" - "$repo_root/ansible/roles/host_baseline/templates/homelab-tailnet-ports.nft.j2" "$1" <<'PY'
import json
import sys
import jinja2
src, ports = sys.argv[1:]
with open(src) as f:
    template = jinja2.Template(f.read(), trim_blocks=True, keep_trailing_newline=True)
print(template.render(homelab_tailnet_only_ports=json.loads(ports), homelab_security_tailscale_interface="tailscale0"), end="")
PY
}

if [[ "${1:-}" != packets ]]; then
    tmp_dir=$(mktemp -d "${TMPDIR:-/tmp}/tailnet-ports-test.XXXXXX")
    trap 'rm -rf "$tmp_dir"' EXIT
    render '[{"port": 4000, "sources": ["192.0.2.14", "2001:db8::14"]}, {"port": 5514, "protocols": ["tcp", "udp"]}]' >"$tmp_dir/rules"
    render '[]' >"$tmp_dir/empty"
    grep -q 'ip saddr 192.0.2.14 tcp dport 4000 accept' "$tmp_dir/rules" || fail 'the IPv4 source is missing'
    grep -q 'ip6 saddr 2001:db8::14 tcp dport 4000 accept' "$tmp_dir/rules" || fail 'the IPv6 source is missing'
    [[ $(grep -c ' dport .* drop$' "$tmp_dir/rules") == 3 ]] || fail 'not every port and protocol is closed'
    ! grep -q '{' "$tmp_dir/empty" || fail 'an empty list still defines a chain'

    if [[ "$(uname -s)" != Linux ]] || ! command -v nft >/dev/null || ! sudo -n true 2>/dev/null; then
        [[ -z "${CI:-}" ]] || fail 'CI has to run the packet tests, which need Linux, nft and sudo'
        printf 'tailnet port rendering passed; the packet tests need Linux, nft and sudo\n'
        exit 0
    fi
    sudo bash "$0" packets "$tmp_dir/rules" "$tmp_dir/empty"
    exit 0
fi

rules=$2 empty=$3
prefix=tnp$$
declare -a pids=()

cleanup() {
    (( ${#pids[@]} == 0 )) || kill "${pids[@]}" 2>/dev/null || true
    for name in host lan guest tail app peer; do
        ip netns del "$prefix-$name" 2>/dev/null || true
    done
}
trap cleanup EXIT

in_ns() {
    local name=$1
    shift
    ip netns exec "$prefix-$name" "$@"
}

for name in host lan guest tail app peer; do
    ip netns add "$prefix-$name"
    in_ns "$name" ip link set lo up
    in_ns "$name" sysctl -qw net.ipv6.conf.default.accept_dad=0
done
in_ns host sysctl -qw net.ipv4.ip_forward=1
for bridge in lan0 br-app; do
    in_ns host ip link add "$bridge" type bridge
    in_ns host ip link set "$bridge" up
done

# connect <namespace> <interface on the host> <last octet> <subnet>
connect() {
    ip -n "$prefix-host" link add "$2" type veth peer name eth0 netns "$prefix-$1"
    ip -n "$prefix-host" link set "$2" up
    ip -n "$prefix-$1" address add "$4.$3/24" dev eth0
    ip -n "$prefix-$1" link set eth0 up
}
connect lan port1 50 192.0.2
connect guest port2 14 192.0.2
connect tail tailscale0 2 198.51.100
connect app app1 2 203.0.113
connect peer app2 3 203.0.113
for port in port1 port2; do
    in_ns host ip link set "$port" master lan0
done
for port in app1 app2; do
    in_ns host ip link set "$port" master br-app
done
in_ns host ip address add 192.0.2.7/24 dev lan0
in_ns host ip address add 2001:db8::7/64 dev lan0 nodad
in_ns host ip address add fe80::7/64 dev lan0 nodad
in_ns host ip address add 198.51.100.7/24 dev tailscale0
in_ns host ip address add 203.0.113.7/24 dev br-app
in_ns lan ip address add 2001:db8::50/64 dev eth0 nodad
in_ns guest ip address add 2001:db8::14/64 dev eth0 nodad
in_ns lan ip route add default via 192.0.2.7
in_ns guest ip route add default via 192.0.2.7
in_ns tail ip route add default via 198.51.100.7
in_ns app ip route add default via 203.0.113.7
in_ns peer ip route add default via 203.0.113.7

# What Docker does for "4000:80" and "4002:80": DNAT for IPv4, and docker-proxy for everything else.
# Its own drops for packets routed to a container are left out, so the rules have to hold without them.
in_ns host nft -f - <<'NFT'
table ip docker_nat {
    chain prerouting {
        type nat hook prerouting priority dstnat;
        iifname != "br-app" fib daddr type local tcp dport { 4000, 4002 } dnat to 203.0.113.2:80
    }
}
NFT

serve() {
    in_ns "$1" python3 -m http.server "$2" --bind "$3" >/dev/null 2>&1 &
    pids+=("$!")
}
serve app 80 0.0.0.0
serve host 4000 ::
serve lan 4000 0.0.0.0
serve host 4001 ::

answers() {
    in_ns "$1" curl -gsf --noproxy '*' --max-time 2 -o /dev/null "http://$2/"
}
expect() {
    local verdict=$1 who=$2 target=$3
    if [[ "$verdict" == open ]]; then
        answers "$who" "$target" || fail "$who should reach $target ($stage)"
    else
        ! answers "$who" "$target" || fail "$who should not reach $target ($stage)"
    fi
}

stage='before the servers are up'
for (( try = 0; try < 50; try++ )); do
    if answers tail 198.51.100.7:4000 && answers host '[::1]:4000' && answers host '[::1]:4001' && answers peer 192.0.2.50:4000; then break; fi
    sleep 0.2
done

stage='without rules'
expect open lan 192.0.2.7:4000
expect open lan '[2001:db8::7]:4000'
expect open lan '[fe80::7%25eth0]:4000'
expect open lan 192.0.2.7:4002
expect open lan 203.0.113.2:80
expect open peer 192.0.2.7:4000
expect open peer 203.0.113.2:80

in_ns host nft -f "$rules"
stage='with rules'
expect closed lan 192.0.2.7:4000
expect closed lan '[2001:db8::7]:4000'
expect closed lan '[fe80::7%25eth0]:4000'
# Routed straight to the container's address, past the published port.
expect closed lan 203.0.113.2:80
expect closed guest 203.0.113.2:80
# A container that calls the host is outside; on a shared network it reaches the service itself.
expect closed peer 192.0.2.7:4000
expect closed peer 203.0.113.7:4000
expect open peer 203.0.113.2:80
expect open tail 198.51.100.7:4000
expect open guest 192.0.2.7:4000
expect open guest '[2001:db8::7]:4000'
expect open host 127.0.0.1:4000
expect open host '[::1]:4000'
expect open peer 192.0.2.50:4000
expect open lan 192.0.2.7:4002
expect open lan '[2001:db8::7]:4001'

# verify compares these two texts, so nft has to print the rules the way they are written.
diff <(sed -e 's/^[[:space:]]*//' -e '/^#/d' -e '/^$/d' -e '/^delete /d' "$rules" | tail -n +2) \
    <(in_ns host nft list table inet homelab_tailnet_ports | sed -e 's/^[[:space:]]*//' -e '/^$/d') \
    || fail 'nft prints the rules differently from the template'

in_ns host nft -f "$rules"
stage='after a reload'
expect closed lan 192.0.2.7:4000

in_ns host nft -f "$empty"
stage='with an emptied list'
expect open lan 192.0.2.7:4000

printf 'tailnet port tests passed\n'
