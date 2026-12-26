#!/usr/bin/env bash
# Runs the real page-read with its sandbox, around a program that tries what a taken-over reader would.

set -Eeuo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
files=$repo_root/ansible/roles/web_reader/files
lib=/usr/local/lib/web-reader

fail() {
    printf 'web reader sandbox: %s\n' "$1" >&2
    exit 1
}

if [[ "${1:-}" != installed ]]; then
    if [[ ! -d /run/systemd/system ]] || ! command -v jq >/dev/null || ! sudo -n true 2>/dev/null; then
        [[ -z "${CI:-}" ]] || fail 'CI has to run the sandbox tests, which need systemd, jq and sudo'
        printf 'the sandbox tests need Linux with systemd, jq and sudo\n'
        exit 0
    fi
    for path in "$lib" /etc/web-reader /usr/local/bin/page-read; do
        [[ ! -e "$path" ]] || fail "$path exists, so this may be a reader; the test would overwrite it"
    done
    ! id web-reader >/dev/null 2>&1 || fail 'a user named web-reader exists; the test would remove it'
    sudo bash "$0" installed
    exit 0
fi

cleanup() {
    rm -rf "$lib" /usr/local/bin/page-read
    userdel web-reader
}
trap cleanup EXIT

useradd --system --user-group --no-create-home --shell /usr/sbin/nologin web-reader
install -d "$lib"
install -m 0755 "$files/page-read" /usr/local/bin/page-read
install -m 0755 "$files/page_read.py" "$lib/page_read.py"
isolated() {
    printf '#!/bin/sh\nexit %s\n' "$1" > "$lib/check-isolation"
    chmod 0755 "$lib/check-isolation"
}

isolated 0
for url in http://127.0.0.1/ 'http://[::1]/' http://2130706433/ file:///etc/passwd http://example.com:22/; do
    answer=$(/usr/local/bin/page-read <<<"$url")
    jq -e 'keys == ["error"] and (.error | contains("stopped") | not)' <<<"$answer" >/dev/null || fail "$url gave $answer"
done

cat > "$lib/page_read.py" <<'PY'
import json
import os
import pwd
import socket
import sys

did = []
for path in ("/tmp/x", "/var/tmp/x", "/dev/shm/x", "/etc/x", "/usr/local/lib/web-reader/x", "/run/x"):
    try:
        with open(path, "w") as file:
            file.write("x")
        did.append(f"wrote {path}")
    except OSError:
        pass
for family in (socket.AF_UNIX, socket.AF_INET6, socket.AF_NETLINK, socket.AF_PACKET):
    try:
        socket.socket(family, socket.SOCK_DGRAM).close()
        did.append(f"opened {family.name}")
    except OSError:
        pass
try:
    os.setuid(0)
    did.append("became root")
except OSError:
    pass
status = dict(line.split(":\t", 1) for line in open("/proc/self/status").read().splitlines())
print(json.dumps({"user": pwd.getpwuid(os.getuid()).pw_name, "given": sys.stdin.read(), "did": did,
                  "locked": status["NoNewPrivs"] == "1" and int(status["CapBnd"], 16) == 0}))
PY
# shellcheck disable=SC2016  # nothing may expand it
answer=$(printf 'https://site.test/$(id)' | /usr/local/bin/page-read)
jq -e '. == {user: "web-reader", given: "https://site.test/$(id)", did: [], locked: true}' <<<"$answer" >/dev/null || fail "the sandbox lets through: $answer"

printf 'import time\nprint("half", end="", flush=True)\nx = bytearray(600_000_000)\ntime.sleep(1)\nprint("whole")\n' > "$lib/page_read.py"
answer=$(/usr/local/bin/page-read <<<x)
jq -e '.error | contains("stopped")' <<<"$answer" >/dev/null || fail "a program over its memory gave $answer"

isolated 1
printf 'print("ran")\n' > "$lib/page_read.py"
! answer=$(/usr/local/bin/page-read <<<x) || fail 'a reader that reaches home reports success'
jq -e '.error | contains("closed off")' <<<"$answer" >/dev/null || fail "a reader that reaches home gave $answer"

printf 'web reader sandbox: passed\n'
