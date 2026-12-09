#!/bin/bash
# What a file of this repository must not carry: a reference to the private tree it was carved out of.
#
#   bash tests/private-refs.sh                  every pattern
#   bash tests/private-refs.sh task-id          only the named ones
#   bash tests/private-refs.sh --update         rewrite tests/private-refs.baseline from what is there now
#
# It is a ratchet, not a wall: tests/private-refs.baseline holds the count of each pattern in each file at the
# time it was written, and the check fails when a count RISES or a clean file starts to match - never for a
# count that was already there. A file that arrives from the private tree byte for byte (a port) brings the
# references it has; nothing new may arrive, and every count that falls is a lower baseline (`--update`).
# The target is an empty baseline.
#
# The patterns are the same ones the private tree runs over the files it ports (its `rig/core-greps`), so the
# two sides agree on what a reference is.
set -u
cd "$(dirname "$0")/.." || exit 2

BASELINE=tests/private-refs.baseline

# name <TAB> extended regex
PATTERNS=$'rig-notify\trig-notify
rig-notify-path\t/usr/local/bin/rig-notify
on-failure-hook\tOnFailure=rig-notify
rig-import\t\\b(import|from) +(rigcore|rigconf)\\b|\\brigcore\\.|rig-core/
task-id\t\\brig-[a-z0-9]+-(20[0-9]{2}-[0-9]{2}-[0-9]{2}|[0-9]{1,3}\\b)
private-doc\tdocs/research/|docs/TASKS|\\bCT ?10[0-9]\\b|\\brig/(rig|one|modelplan)'

# The names of private projects and paths are not written here: they would be the leak. The maintainer keeps them in a local file
# (`.private-patterns` at the top of the main checkout, in .gitignore; `name<TAB>regex` per line), merged in when it exists.
# CI has no such file and runs the generic patterns above.
LOCAL="${FREE_LLM_PRIVATE_PATTERNS:-$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")/.private-patterns}"
if [ -r "$LOCAL" ]; then
    PATTERNS+=$'\n'"$(grep -vE '^[[:space:]]*(#|$)' "$LOCAL")"
    echo "private-refs: generic patterns plus the local file"
else
    echo "private-refs: generic patterns only (no local private-patterns file; the maintainer's scan is fuller)"
fi

update=0
want=()
for arg in "$@"; do
    case "$arg" in
        --update) update=1 ;;
        -*) echo "unknown argument: $arg"; exit 2 ;;
        *) want+=("$arg") ;;
    esac
done

# `file name count` for every file that matches, one line each.
scan() {
    local name regex
    while IFS=$'\t' read -r name regex; do
        [ -n "$name" ] || continue
        if [ "${#want[@]}" -gt 0 ] && [[ " ${want[*]} " != *" $name "* ]]; then continue; fi
        grep -rIoE --exclude-dir=.git --exclude-dir=.claude --exclude=checks.yml --exclude=private-refs.sh --exclude=private-refs.baseline --exclude=.gitignore --exclude=.private-patterns \
            -e "$regex" . 2>/dev/null | cut -d: -f1 | sed 's|^\./||' | sort | uniq -c \
            | awk -v name="$name" '{ print name, $2, $1 }'
    done <<<"$PATTERNS"
}

current="$(scan)"

if [ "$update" = "1" ]; then
    {
        echo "# The count of each pattern of tests/private-refs.sh in each file: a ratchet, so a count may fall and not rise."
        echo "# Regenerate with: bash tests/private-refs.sh --update    (name file count)"
        printf '%s\n' "$current" | sed '/^$/d'
    } > "$BASELINE"
    echo "wrote $BASELINE ($(grep -vc '^#' "$BASELINE") entries)"
    exit 0
fi

fail=0
declare -A base=()
if [ -f "$BASELINE" ]; then
    while read -r name file count; do
        case "$name" in ''|'#'*) continue ;; esac
        base["$name $file"]="$count"
    done < "$BASELINE"
fi

declare -A now=()
while read -r name file count; do
    [ -n "$name" ] || continue
    now["$name $file"]="$count"
    allowed="${base["$name $file"]:-0}"
    if [ "$count" -gt "$allowed" ]; then
        echo "::error file=$file::$name: $count match(es), the baseline allows $allowed"
        grep -nE -e "$(printf '%s\n' "$PATTERNS" | awk -F'\t' -v n="$name" '$1 == n { print $2 }')" "$file" | cut -c1-160 | head -5 | sed 's/^/    /'
        fail=1
    fi
done <<<"$current"

# A baseline entry that no longer matches is progress: say so, so the baseline gets lowered.
for key in "${!base[@]}"; do
    name="${key%% *}"
    if [ "${#want[@]}" -gt 0 ] && [[ " ${want[*]} " != *" $name "* ]]; then continue; fi
    have="${now[$key]:-0}"
    [ "$have" -lt "${base[$key]}" ] && echo "note: ${key} fell from ${base[$key]} to $have - run tests/private-refs.sh --update"
done

if [ "$fail" = "0" ]; then
    total=0
    for key in "${!now[@]}"; do total=$((total + ${now[$key]})); done
    echo "no new private references ($total known, held by the baseline)"
fi
exit $fail
