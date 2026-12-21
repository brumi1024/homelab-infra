#!/usr/bin/env bash

set -Eeuo pipefail

umask 077

die() {
    printf 'compare: %s\n' "$*" >&2
    exit 1
}

usage() {
    cat >&2 <<'EOF'
Usage: scripts/maint/compare.sh CURRENT_DIR [PREVIOUS_DIR]

Normalize check output, write CURRENT_DIR/diff.patch and
CURRENT_DIR/failed-checks.tsv, and return 1 when attention is needed.
EOF
    exit 2
}

(( $# == 1 || $# == 2 )) || usage

current=$1
previous=${2:-}
[[ -d "$current" ]] || die "current directory does not exist: $current"
[[ -z "$previous" || -d "$previous" ]] || die "previous directory does not exist: $previous"
[[ -r "$current/manifest.tsv" ]] || die "current manifest is missing: $current/manifest.tsv"

tmp_dir=$(mktemp -d "${TMPDIR:-/tmp}/homelab-maint-compare.XXXXXX")
trap 'rm -rf "$tmp_dir"' EXIT

normalize_file() {
    local source=$1

    sed -E \
        -e 's/[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}([.,][0-9]+)?(Z|[+-][0-9]{2}:?[0-9]{2})?/<timestamp>/g' \
        -e 's/[0-9]+([.][0-9]+)?[[:space:]]*(ms|msec|msecs|s|sec|secs|second|seconds|min|mins|minute|minutes|h|hr|hrs|hour|hours)([^[:alnum:]_]|$)/<duration>\3/g' \
        -e 's/([Rr]un|[Aa]ttempt|[Rr]equest|[Jj]ob|[Ee]xecution|[Ss]equence|[Cc]ounter|[Cc]ount|[Tt]otal|[Nn]umber)[[:space:]]*[:=][[:space:]]*[0-9]+/\1=<counter>/g' \
        "$source" | stable_order
}

# Ansible prints each task's per-host results, and the host list of an include, in the order the hosts
# happened to answer, and a warning about the first host can land before or after its task header.
# Within one task the result records are sorted, each with its continuation lines, and a play's warnings
# are sorted and moved to its end, so two runs of an unchanged estate compare equal.
stable_order() {
    awk '
        function emit(list, n,   i, j, held) {
            for (i = 2; i <= n; i++) {
                held = list[i]
                for (j = i - 1; j >= 1 && list[j] > held; j--) {
                    list[j + 1] = list[j]
                }
                list[j + 1] = held
            }
            for (i = 1; i <= n; i++) {
                print list[i]
            }
        }
        function flush() {
            emit(records, count)
            count = 0
        }
        function flush_warnings() {
            emit(warnings, warning_count)
            warning_count = 0
        }
        function sorted_hosts(line,   prefix, parts, n, i, j, held, joined) {
            prefix = line
            sub(/ for .*$/, " for ", prefix)
            sub(/^.* for /, "", line)
            n = split(line, parts, ", ")
            for (i = 2; i <= n; i++) {
                held = parts[i]
                for (j = i - 1; j >= 1 && parts[j] > held; j--) {
                    parts[j + 1] = parts[j]
                }
                parts[j + 1] = held
            }
            joined = parts[1]
            for (i = 2; i <= n; i++) {
                joined = joined ", " parts[i]
            }
            return prefix joined
        }
        /^included: .* for / { $0 = sorted_hosts($0) }
        /^\[WARNING\]: / {
            warnings[++warning_count] = $0
            next
        }
        /^(ok|changed|skipping|fatal|failed|unreachable|rescued|ignored|included): / {
            records[++count] = $0
            next
        }
        /^$/ || /^(PLAY|TASK|RUNNING HANDLER) / {
            flush()
            if ($0 ~ /^PLAY /) {
                flush_warnings()
            }
            print
            next
        }
        count > 0 {
            records[count] = records[count] "\n" $0
            next
        }
        { print }
        END { flush(); flush_warnings() }
    '
}

# Snapshot the gathered evidence only. run.sh writes its own artifacts into the
# same directory, and evidence.txt embeds the previous run's diff, so comparing
# a whole run directory folds every earlier run into the next one's diff and the
# bundle grows without bound. An allowlist cannot rot as new artifacts appear.
snapshot() {
    local source_dir=$1
    local destination=$2
    local file
    local relative
    local -a sources=()

    if [[ -d "$source_dir/checks" ]]; then
        sources+=("$source_dir/checks")
    fi
    if [[ -f "$source_dir/manifest.tsv" ]]; then
        sources+=("$source_dir/manifest.tsv")
    fi

    : > "$destination"
    (( ${#sources[@]} > 0 )) || return 0

    while IFS= read -r file; do
        relative=${file#"$source_dir/"}
        printf '%s\n' "--- $relative" >> "$destination"
        normalize_file "$file" >> "$destination"
    done < <(find "${sources[@]}" -type f -print | LC_ALL=C sort)
}

current_snapshot=$tmp_dir/current.snapshot
previous_snapshot=$tmp_dir/previous.snapshot
snapshot "$current" "$current_snapshot"

if [[ -n "$previous" ]]; then
    [[ -r "$previous/manifest.tsv" ]] || die "previous manifest is missing: $previous/manifest.tsv"
    snapshot "$previous" "$previous_snapshot"
else
    : > "$previous_snapshot"
fi

diff_file=$current/diff.patch
if diff -u -L previous.snapshot -L current.snapshot "$previous_snapshot" "$current_snapshot" > "$diff_file"; then
    : > "$diff_file"
else
    diff_status=$?
    if (( diff_status != 1 )); then
        die "diff failed with status $diff_status"
    fi
fi

failed_file=$current/failed-checks.tsv
awk -F '\t' 'NR > 1 && $2 != "0" && $2 != "skip" { print }' "$current/manifest.tsv" > "$failed_file"

if [[ -s "$diff_file" || -s "$failed_file" ]]; then
    exit 1
fi
exit 0
