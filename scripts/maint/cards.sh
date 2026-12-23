#!/usr/bin/env bash
# Puts one card on the board for each check that starts to fail; a check that passed in between starts anew.

set -Eeuo pipefail

umask 077

(( $# == 3 )) || { printf 'Usage: scripts/maint/cards.sh RUN_DIR CARDS_DIR RUN_DATE\n' >&2; exit 2; }
[[ -n ${CARD_COMMAND:-} ]] || exit 0

current=$1
cards_dir=$2
run_date=$3
read -r -a card_command <<<"$CARD_COMMAND"
mkdir -p "$cards_dir"

verdict=$(jq -r '"Summary of the run: \(.summary)",
    (if (.suggested_actions | length) > 0 then "\nSuggested actions:" else empty end),
    (.suggested_actions[] | "- \(.)")' "$current/verdict.json" 2>/dev/null) || verdict=

result=0
while IFS=$'\t' read -r name status; do
    slug=$(printf '%s' "$name" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9._-' '-' | cut -c1-80)
    # Holds the day the check started to fail and, once the board has it, the word "sent".
    episode=$cards_dir/$slug
    if [[ "$status" == 0 ]]; then
        rm -f "$episode"
        continue
    fi
    [[ "$status" != skip ]] || continue
    [[ -s "$episode" ]] || printf '%s\n' "$run_date" > "$episode"
    read -r since sent < "$episode" || true
    [[ -z "$sent" ]] || continue

    detail=
    [[ ! "$name" =~ ^backup-[0-9]+$ ]] || detail=$(cat "$current/checks/$name.out")
    # The board builds in the repository of a "Repo:" line; only a person may write that one.
    if jq -cn --arg key "maint:$slug:$since" --arg title "Maintenance check fails: $slug" \
        --arg body "The check \`$name\` of the scheduled maintenance fails since $since (exit $status).
$detail

$verdict

The evidence is on the maintenance host in $current." '
        {key: $key, title: $title[0:120],
         body: ($body | gsub("[\\p{Zl}\\p{Zp}]"; " ") | gsub("[^\\P{C}\\n\\t]"; "") | gsub("repo(?=[^\\p{L}\\p{N}_]*:)"; "repository"; "i")
             | .[0:8000] | until(utf8bytelength <= 7500; .[0:(length * 3 / 4 | floor)]))}' |
        timeout 30 "${card_command[@]}" >/dev/null; then
        printf '%s sent\n' "$since" > "$episode"
    else
        printf 'cards: no card for %s; the next run tries again\n' "$name" >&2
        result=1
    fi
done < <(tail -n +2 "$current/manifest.tsv")
exit "$result"
