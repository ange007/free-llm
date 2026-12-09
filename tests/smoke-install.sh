#!/bin/bash
# A fresh install, into a temporary root: does every row of install/manifest.tsv land, with the right mode and the
# right bytes, and does the manifest cover everything the repository ships?
#
#   bash tests/smoke-install.sh
#
# Runs `install.sh --destdir`, which lays the files and stops: no package is installed, no unit is enabled, and
# root is not needed. What it cannot show - that the gateway starts and answers - is what install.sh itself
# proves at its end, on a real host.
#
# Checks, in order:
#   1. the manifest is well formed: five fields, a known role, a known enable value, an octal mode, a source that
#      exists, no destination twice;
#   2. nothing is left out: every file under litellm/, lib/, systemd/, policy/ and install/ has a row;
#   3. a first install, then a second over it: every destination exists with its mode and its bytes, a seed that
#      the host has changed is not overwritten, and the second run changes nothing else;
#   4. the callbacks `model-bootstrap` wires are module rows; every unit runs a tool that is a row; every timer has
#      its service; the planner release imports; the seeded hooks.env is read the way the tools read it.
set -u

HERE="$(cd "$(dirname "$0")/.." && pwd)"
MANIFEST="$HERE/install/manifest.tsv"
TAB=$'\t'
PREFIX=/usr/local
ETC=/etc/litellm
SYSTEMD=/etc/systemd/system
ROOT="$(mktemp -d)"
trap 'rm -rf "$ROOT"' EXIT

failures=0
bad() { printf 'FAIL: %s\n' "$1"; failures=$((failures + 1)); }
ok()  { printf 'ok:   %s\n' "$1"; }

rows() { awk -F"$TAB" '!/^[ \t]*(#|$)/' "$MANIFEST"; }
expand() {
    local path="$1"
    path="${path//\{prefix\}/$PREFIX}"
    path="${path//\{etc\}/$ETC}"
    path="${path//\{lib\}/$PREFIX/lib/free-llm}"
    path="${path//\{systemd\}/$SYSTEMD}"
    printf '%s' "$path"
}

[ -f "$MANIFEST" ] || { echo "FAIL: no install/manifest.tsv"; exit 1; }

# ---------------------------------------------------------------- 1. the manifest is well formed
before=$failures
declare -A seen_dest=()
declare -A role_count=()
nrows=0
while IFS= read -r line; do
    nrows=$((nrows + 1))
    IFS="$TAB" read -r src dest mode role enable extra <<<"$line"
    if [ -z "$enable" ] || [ -n "$extra" ]; then bad "row $nrows has not five fields: $line"; continue; fi
    [ -f "$HERE/$src" ] || bad "$src is in the manifest and not in the tree"
    case "$role" in tool|module|lib|planner|launcher|data|seed|unit) ;; *) bad "$src: unknown role '$role'" ;; esac
    [[ "$mode" =~ ^[0-7]{3,4}$ ]] || bad "$src: mode '$mode' is not octal"
    if [ "$role" = "unit" ]; then
        case "$enable" in yes|proxy|timer|no) ;; *) bad "$src: unit with enable '$enable'" ;; esac
    else
        [ "$enable" = "-" ] || bad "$src: only a unit has an enable value, not '$enable'"
    fi
    [ -z "${seen_dest[$dest]:-}" ] || bad "$dest is the destination of $src and of ${seen_dest[$dest]}"
    seen_dest[$dest]="$src"
    role_count[$role]=$(( ${role_count[$role]:-0} + 1 ))
done < <(rows)
[ "$failures" = "$before" ] && ok "the manifest is well formed ($nrows rows)"

# ---------------------------------------------------------------- 2. nothing is left out
before=$failures
declared="$(rows | cut -d"$TAB" -f1 | sort)"
shipped="$(cd "$HERE" && find litellm lib systemd policy install -type f ! -name '*.pyc' ! -name '*.bak-*' ! -path '*/__pycache__/*' \
           ! -name manifest.tsv ! -name retired.tsv | sort)"
for file in $shipped; do
    grep -qxF "$file" <<<"$declared" || bad "$file ships in the tree and has no manifest row"
done
[ "$failures" = "$before" ] && ok "every shipped file has a row"

# ---------------------------------------------------------------- 3. install, twice
before=$failures
out="$(bash "$HERE/install.sh" --destdir "$ROOT" 2>&1)" || { printf '%s\n' "$out"; bad "install.sh --destdir failed"; }
printf '%s\n' "$out" | sed 's/^/      /'

check_landed() {
    local src dest mode role enable path got
    while IFS="$TAB" read -r src dest mode role enable; do
        path="$ROOT$(expand "$dest")"
        if [ ! -f "$path" ]; then bad "$dest did not land"; continue; fi
        got="$(stat -c %a "$path")"
        [ "$got" = "$mode" ] || bad "$dest has mode $got, the manifest says $mode"
        cmp -s "$HERE/$src" "$path" || bad "$dest differs from $src"
    done < <(rows)
}
check_landed
[ "$failures" = "$before" ] && ok "every destination landed with its mode and its bytes"

before=$failures
hooks="$ROOT$ETC/hooks.env"
printf 'FREE_LLM_NOTIFY=/bin/true\n' > "$hooks"
out="$(bash "$HERE/install.sh" --destdir "$ROOT" 2>&1)" || { printf '%s\n' "$out"; bad "the second install.sh --destdir failed"; }
[ "$(cat "$hooks")" = "FREE_LLM_NOTIFY=/bin/true" ] || bad "the second install overwrote the host's hooks.env"
printf '%s\n' "$out" | grep -q "kept" || bad "the second install did not say it kept the host's files"
rm -f "$hooks"; bash "$HERE/install.sh" --destdir "$ROOT" >/dev/null 2>&1       # put the seed back for the checks below
check_landed
[ "$failures" = "$before" ] && ok "a second install changes nothing it should not"

# ---------------------------------------------------------------- 4. the pieces fit
before=$failures
# The callbacks the first config wires: each must be a module row, or the proxy would name a file nobody installs.
for module in $(grep -oE '"/etc/litellm/[A-Za-z0-9_]+\.py"' "$HERE/litellm/model-bootstrap" | tr -d '"' | sort -u); do
    rows | awk -F"$TAB" -v want="{etc}/$(basename "$module")" '$2 == want && $4 == "module" { found = 1 } END { exit !found }' \
        || bad "model-bootstrap wires $module and the manifest has no module row for it"
done
# Every tool a unit runs is installed. Units under litellm/ and systemd/ alike.
for unit in $(rows | awk -F"$TAB" '$4 == "unit" { print $1 }'); do
    for tool in $(grep -oE "$PREFIX/bin/[A-Za-z0-9_.-]+" "$HERE/$unit" | sort -u); do
        rows | awk -F"$TAB" -v want="{prefix}/bin/$(basename "$tool")" '$2 == want { found = 1 } END { exit !found }' \
            || bad "$unit runs $tool, which is not installed by any row"
    done
done
# Every timer starts a service that is a row.
for timer in $(rows | awk -F"$TAB" '$4 == "unit" && $1 ~ /\.timer$/ { print $1 }'); do
    stem="$(basename "$timer" .timer)"
    named="$(sed -n 's/^Unit=//p' "$HERE/$timer" | head -1)"
    service="${named:-$stem.service}"
    rows | awk -F"$TAB" -v want="{systemd}/$service" '$2 == want { found = 1 } END { exit !found }' \
        || bad "$timer starts $service, which is not a row"
done
[ "$failures" = "$before" ] && ok "callbacks, units and timers all resolve to rows"

before=$failures
if command -v python3 >/dev/null 2>&1; then
    lib="$ROOT$PREFIX/lib/free-llm"
    # The proxy's PYTHONPATH is /etc/litellm, where the planner finds gateway_store; the helpers sit in lib.
    python3 -I -c '
import sys
sys.path[:0] = sys.argv[1:]
from modelplan import _entry                       # the planner release, through its symlink
assert callable(_entry.main)
' "$lib" "$ROOT$ETC" 2>"$ROOT/planner.err" || { bad "the installed planner release does not import"; sed 's/^/      /' "$ROOT/planner.err"; }
    answer="$(FREE_LLM_ETC="$ROOT$ETC" python3 -I -c '
import sys
sys.path.insert(0, sys.argv[1])
import env
print(repr(env.setting("FREE_LLM_NOTIFY", "default")))
' "$lib" 2>&1)"
    [ "$answer" = "'default'" ] || bad "the seeded hooks.env (FREE_LLM_NOTIFY= left blank) should read as unset, so the caller's default stands, not $answer"
    out="$(bash -c 'set -a; . "$1"; set +a; echo "[${FREE_LLM_NOTIFY-unset}]"' _ "$ROOT$ETC/hooks.env")"
    [ "$out" = "[]" ] || bad "a bash tool sourcing the seeded hooks.env sees $out"
else
    printf 'skip: no python3 here, so the planner import and the hooks.env read are not checked\n'
fi
[ "$failures" = "$before" ] && ok "the planner imports and hooks.env reads the way the tools read it"

summary=""
for role in tool module lib planner launcher data seed unit; do summary="$summary${summary:+, }$role ${role_count[$role]:-0}"; done
printf '\nmanifest: %s\n' "$summary"
if [ "$failures" -gt 0 ]; then printf '%d check(s) failed\n' "$failures"; exit 1; fi
echo "smoke-install passed"
