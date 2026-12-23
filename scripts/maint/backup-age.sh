#!/usr/bin/env bash
# Lists "<vmid><tab><0 or 1><tab><text>" for each guest that needs a backup; 1 means its last one is missing or too old.

set -Eeuo pipefail

die() {
    printf 'backup-age: %s\n' "$*" >&2
    exit 1
}

host=${MAINT_BACKUP_HOST:-}
storage=${MAINT_BACKUP_STORAGE:-pbs}
max_age_hours=${MAINT_BACKUP_MAX_AGE_HOURS:-26}
extra_guests=${MAINT_BACKUP_GUESTS:-}

[[ -n "$host" ]] || die 'MAINT_BACKUP_HOST is required'
[[ "$storage" =~ ^[A-Za-z0-9._-]+$ ]] || die "invalid MAINT_BACKUP_STORAGE: $storage"
[[ "$max_age_hours" =~ ^[1-9][0-9]*$ ]] || die "invalid MAINT_BACKUP_MAX_AGE_HOURS: $max_age_hours"
[[ "$extra_guests" =~ ^[0-9\ ]*$ ]] || die "invalid MAINT_BACKUP_GUESTS: $extra_guests"

answers=$(timeout 120 ssh -o BatchMode=yes -o ConnectTimeout=10 -- "$host" "set -e
pvesh get /cluster/resources --type vm --output-format json; echo
pvesh get /cluster/backup-info/not-backed-up --output-format json; echo
pvesh get /nodes/\$(hostname)/storage/$storage/content --content backup --output-format json") ||
    die "could not read the backups of $storage on $host"

jq -rs --argjson max_age "$max_age_hours" --arg extra "$extra_guests" '
    if length != 3 or any(.[]; type != "array") or (.[0] | length) == 0 then error("unexpected answer from pvesh") else . end
    | . as [$guests, $uncovered, $backups]
    | ($extra | split(" ") | map(select(. != "") | tonumber)) as $wanted
    | ($guests | map(.vmid)) as $known
    | (($known - ($uncovered | map(.vmid))) + $wanted | unique)[] as $vmid
    | ([$guests[] | select(.vmid == $vmid) | .name // empty] | first // "unknown guest") as $name
    | ([$backups[] | select(.vmid == $vmid and (.size // 0) > 0) | .ctime] | max) as $last
    | if $last == null then [$vmid, 1, "guest \($vmid) (\($name)) has no backup"]
      elif now - $last > $max_age * 3600 then
        [$vmid, 1, "guest \($vmid) (\($name)): the last backup, from \($last | todate), is older than \($max_age) hours"]
      else [$vmid, 0, "guest \($vmid) (\($name)): the last backup is recent"] end
    | @tsv' <<<"$answers"
