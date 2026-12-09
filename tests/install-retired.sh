#!/bin/bash
# Retired install paths (install/retired.tsv): when a release moves or removes an installed file, the old copy stays
# on the host. Measured 2026-11-21: budget_gate.py, prune_guard.py, rating_match.py and tool_probe.py moved from
# lib/ to litellm/ and the old copies stayed in /usr/local/lib/free-llm until someone removed them by hand.
#
#   bash tests/install-retired.sh
#
# Runs install.sh --retire-only / --dry-run with --destdir against a temporary root (never the real /etc or /usr), with
# a copy of install.sh beside a retired.tsv the test writes. Cases:
#   1. a listed file is backed up (the path mirrored under /var/backups/free-llm-retired/<date>/) and removed;
#   2. a file that is not listed is kept, even beside a listed one and even when the manifest does not know it;
#   3. a path outside the install roots, with `..`, a glob or a directory is refused and nothing there changes;
#   4. a dry run reports and changes nothing;
#   5. a second run finds nothing; the real list names the four files, none of them a manifest destination.
set -u

HERE="$(cd "$(dirname "$0")/.." && pwd)"
TAB=$'\t'
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
failures=0
bad() { printf 'FAIL: %s\n' "$1"; failures=$((failures + 1)); }
ok()  { printf 'ok:   %s\n' "$1"; }

# A tree of its own: install.sh reads install/retired.tsv beside itself.
TREE="$TMP/tree"; ROOT="$TMP/root"; DAY="2026-01-02"
mkdir -p "$TREE/install" "$ROOT/usr/local/lib/free-llm" "$ROOT/etc/litellm" "$ROOT/usr/bin" "$ROOT/usr/local/bin"
cp "$HERE/install.sh" "$TREE/install.sh"
run() { FREE_LLM_RETIRE_DATE="$DAY" bash "$TREE/install.sh" --destdir "$ROOT" "$@" 2>&1; }

printf 'old gate\n' > "$ROOT/usr/local/lib/free-llm/gone.py"
printf 'new gate\n' > "$ROOT/etc/litellm/gone.py"
printf 'stale but unlisted\n' > "$ROOT/usr/local/lib/free-llm/stale-unlisted.py"
printf 'precious\n' > "$ROOT/usr/bin/passwd-like"
printf 'precious\n' > "$ROOT/etc/litellm/outside-a.py"
printf 'precious\n' > "$ROOT/usr/local/bin/glob-victim"
mkdir -p "$ROOT/usr/local/lib/free-llm/adir"; printf 'inside\n' > "$ROOT/usr/local/lib/free-llm/adir/f"
{
    printf '# header\n\n'
    printf '{lib}/gone.py%smoved to {etc}\n' "$TAB"
    printf '{lib}/never-existed.py%snothing there\n' "$TAB"
    printf '/usr/bin/passwd-like%soutside every root\n' "$TAB"
    printf '{etc}/../../usr/bin/passwd-like%sdot dot\n' "$TAB"
    printf '{prefix}/bin/glob-*%sa glob\n' "$TAB"
    printf '{lib}/adir%sa directory\n' "$TAB"
    printf '{prefix}/sbin/x%snot a manifest root\n' "$TAB"
} > "$TREE/install/retired.tsv"

snapshot() { (cd "$ROOT" && find . \( -type f -o -type d \) -print0 | sort -z | xargs -0 md5sum 2>/dev/null; find . -type d | sort) | md5sum; }

# ---- 4 first: a dry run changes nothing and says what it would do
before="$(snapshot)"
out="$(run --dry-run)"; rc=$?
[ "$rc" = 1 ] || bad "dry run exit $rc (1: the list has refused rows)"
[ "$(snapshot)" = "$before" ] || bad "the dry run changed the tree"
grep -q "would retire .*gone.py" <<<"$out" || bad "the dry run did not name gone.py: $out"
[ -f "$ROOT/usr/local/lib/free-llm/gone.py" ] || bad "the dry run removed the listed file"
[ ! -e "$ROOT/var/backups" ] || bad "the dry run made a backup"
[ "$failures" = 0 ] && ok "a dry run reports and changes nothing"

# ---- 1, 2, 3
f0=$failures
out="$(run --retire-only)"; rc=$?
[ "$rc" = 1 ] || bad "refused rows should make --retire-only exit 1, got $rc"
[ ! -e "$ROOT/usr/local/lib/free-llm/gone.py" ] || bad "the listed file is still there"
cmp -s "$ROOT/var/backups/free-llm-retired/$DAY/usr/local/lib/free-llm/gone.py" <(printf 'old gate\n') || bad "no backup with the old bytes at the mirrored path"
[ "$(cat "$ROOT/etc/litellm/gone.py")" = "new gate" ] || bad "the new copy was touched"
[ "$failures" = "$f0" ] && ok "a listed file is backed up at the mirrored path and removed"

f0=$failures
[ "$(cat "$ROOT/usr/local/lib/free-llm/stale-unlisted.py")" = "stale but unlisted" ] || bad "an unlisted stale file was removed"
[ "$failures" = "$f0" ] && ok "an unlisted stale file is kept"

f0=$failures
for f in usr/bin/passwd-like etc/litellm/outside-a.py usr/local/bin/glob-victim usr/local/lib/free-llm/adir/f; do
    [ "$(cat "$ROOT/$f" 2>/dev/null)" ] || bad "$f was removed or changed"
done
for want in "/usr/bin/passwd-like" "{etc}/../../usr/bin/passwd-like" "{prefix}/bin/glob-\*" "{lib}/adir" "{prefix}/sbin/x"; do
    grep -q "refused.*$want" <<<"$out" || bad "no refusal for $want: $out"
done
[ "$failures" = "$f0" ] && ok "a path outside the roots (or with .., a glob, a directory) is refused"

f0=$failures
out="$(run --retire-only)" || true
grep -q "nothing to retire" <<<"$out" || bad "a second run did not find nothing: $out"
[ "$(find "$ROOT/var/backups" -type f | wc -l)" = 1 ] || bad "a second run made another backup"
# the same file back again the same day: a second backup beside the first, never an overwrite
printf 'again\n' > "$ROOT/usr/local/lib/free-llm/gone.py"; run --retire-only >/dev/null
[ "$(find "$ROOT/var/backups" -type f | wc -l)" = 2 ] || bad "a repeat the same day did not keep both backups"
[ "$failures" = "$f0" ] && ok "a second run changes nothing; a repeat the same day keeps both backups"

# ---- 5. the real list
f0=$failures
list="$HERE/install/retired.tsv"
for n in budget_gate prune_guard rating_match tool_probe; do
    grep -q "^{lib}/$n.py$TAB" "$list" || bad "$n.py is not in retired.tsv"
done
while IFS="$TAB" read -r path reason; do
    [ -n "$reason" ] || bad "$path has no reason"
    awk -F"$TAB" -v want="$path" '!/^[ \t]*(#|$)/ && $2 == want { f = 1 } END { exit f }' "$HERE/install/manifest.tsv" \
        || bad "$path is retired and the manifest still installs it"
done < <(awk -F"$TAB" '!/^[ \t]*(#|$)/' "$list")
cp "$list" "$TREE/install/retired.tsv"
out="$(run --dry-run)"; ! grep -q refused <<<"$out" || bad "the real list has a refused row: $out"
[ "$failures" = "$f0" ] && ok "the real retired.tsv names the four moved modules, all well formed"

[ "$failures" = 0 ] || { printf '%s failure(s)\n' "$failures"; exit 1; }
echo "all retired-path checks passed"
