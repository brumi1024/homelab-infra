#!/usr/bin/env bash
# Hermes webhook route script: turns an Uptime Kuma or Home Assistant alert into a detached diagnose job, with no model turn.
# Installed as /home/hermes/.hermes/scripts/alert-dispatch.sh; the payload arrives on standard input.

set -Euo pipefail

log=$HOME/.hermes/logs/alert-dispatch.log
mkdir -p "$(dirname "$log")"
payload=$(head -c 65536)

if jq -e 'has("monitor") and has("heartbeat")' <<<"$payload" >/dev/null 2>&1; then
    # Uptime Kuma: heartbeat.status 0 is DOWN; recoveries and pending beats start nothing.
    if ! jq -e '.heartbeat.status == 0' <<<"$payload" >/dev/null 2>&1; then
        printf '[SILENT]\n'
        exit 0
    fi
    repo=komodo-app-stacks
    event=$(jq -c '{source: "uptime-kuma", service: (.monitor.name // ""), detail: ((.msg // "") | .[0:2000])}' <<<"$payload")
elif jq -e '.source == "home-assistant"' <<<"$payload" >/dev/null 2>&1; then
    repo=ha-config
    event=$(jq -c '{source: "home-assistant", service: (.service // ""), detail: ((.detail // "") | tostring | .[0:2000])}' <<<"$payload")
else
    printf '%s unrecognised payload ignored\n' "$(date -Is)" >> "$log"
    printf '[SILENT]\n'
    exit 0
fi

result=$(printf '%s' "$event" | /usr/local/bin/ops-dispatch "$repo" diagnose --detach 2>&1)
printf '%s %s %s\n' "$(date -Is)" "$repo" "$(jq -c '{status, job_id, stop_reason, summary}' <<<"$result" 2>/dev/null || printf '%s' "$result" | head -c 300)" >> "$log"
printf '[SILENT]\n'
