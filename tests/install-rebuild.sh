#!/bin/bash
# install.sh --rebuild: a gateway being restored from a backup gets LiteLLM, the files and a migrated, empty database, and the
# installer stops there - before the master key, the catalogue, the plan and the start, which would overwrite the state about to be
# restored. LITELLM_VERSION names the release the backup was written by; one that is not the pin has no lock and needs --off-pin.
#
#   bash tests/install-rebuild.sh        (needs Python 3.11+ for lib/pins.py, which reads release.toml)
#
# Runs a copy of install.sh as a stand-in root: `id`, apt-get, systemctl, uv, su, psql and prisma are stubs that log what they were
# asked, and FREE_LLM_ETC / FREE_LLM_SYSTEMD / TMPDIR / --prefix point everything else into one temporary directory. The tree beside
# the copy is the real release.toml, lock and lib/ with a three-row manifest and a stub model-catalog, so a model-catalog that runs
# leaves a marker. Cases:
#   1. --rebuild installs, migrates, and stops before the catalogue, the master key and every start; the control run, without
#      --rebuild, does reach the catalogue
#   2. the database role takes the password of the restored .env, and the restored .env keeps one DATABASE_URL
#   3. a failed migration with --rebuild stops and leaves the restored .env's DATABASE_URL in place
#   4. LITELLM_VERSION that is not the pin is refused (nothing installed) without --off-pin; with it, it is installed from its spec
#      alone and loudly; equal to the pin it is the locked install
#   5. --off-pin without LITELLM_VERSION, and --rebuild with --no-db, are refused
#   6. --rebuild with --destdir lays the files and stops; with --dry-run it changes nothing; both say what a real run adds
#   7. the Prisma client is generated before the local fixes (their stand-in refuses until `prisma generate` ran): fresh install,
#      --rebuild and --no-db; a failed generation stops --rebuild before the fixes
set -u

HERE="$(cd "$(dirname "$0")/.." && pwd)"
TAB=$'\t'
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    echo "skip: install-rebuild needs Python 3.11+ (release.toml pins 3.12)"
    exit 0
fi
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT
failures=0
bad() { printf 'FAIL: %s\n' "$1"; failures=$((failures + 1)); }
ok()  { printf 'ok:   %s\n' "$1"; }
check() { if eval "$2"; then ok "$1"; else bad "$1"; [ -z "${OUT:-}" ] || printf '%s\n' "$OUT" | sed 's/^/      /'; fi; }

PIN="$(python3 "$HERE/lib/pins.py" version "$HERE/release.toml" litellm)"
OTHER="0.9.9"
[ "$PIN" != "$OTHER" ] || OTHER="0.9.8"

# ---- the tree install.sh runs from: the real pin, lock and helpers, a tiny manifest
TREE="$T/tree"
mkdir -p "$TREE/install" "$TREE/lib" "$TREE/litellm" "$TREE/policy"
cp "$HERE/install.sh" "$TREE/install.sh"
cp "$HERE/release.toml" "$TREE/release.toml"
cp "$HERE/lib/pins.py" "$HERE/lib/envfile.py" "$HERE/lib/filestore.py" "$TREE/lib/"
cp "$HERE/litellm/litellm.lock" "$TREE/litellm/litellm.lock"
printf 'general_settings: {}\n' > "$TREE/policy/providers.example.yaml"
# the fixes' probe imports the generated Prisma client: the stand-in refuses (rc 2, like the real one) until `prisma generate` has run
printf 'import os, sys\nif not os.path.exists(%s):\n    print("RuntimeError: The Client has not been generated yet"); sys.exit(2)\nprint("fixes-applied")\n' "\"$T/calls/generated\"" > "$TREE/litellm/litellm-local-fixes"
printf '#!/bin/sh\ntouch "$FREE_LLM_ETC/catalogue-ran"\n' > "$TREE/litellm/model-catalog"
{
    printf 'litellm/model-catalog%s{prefix}/bin/model-catalog%s755%stool%s-\n' "$TAB" "$TAB" "$TAB" "$TAB"
    printf 'lib/envfile.py%s{lib}/envfile.py%s644%slib%s-\n' "$TAB" "$TAB" "$TAB" "$TAB"
    printf 'lib/filestore.py%s{lib}/filestore.py%s644%slib%s-\n' "$TAB" "$TAB" "$TAB" "$TAB"
    printf 'policy/providers.example.yaml%s{etc}/providers.yaml%s644%sseed%s-\n' "$TAB" "$TAB" "$TAB" "$TAB"
} > "$TREE/install/manifest.tsv"

# ---- the stand-in host
STUB="$T/stub"; VENV="$T/venv"; HOME_="$T/home"; ETC="$T/etc"; PREFIX="$T/usr"; SYSTEMD="$T/systemd"; LOGS="$T/logs"
stub() { printf '#!/bin/bash\n%s\n' "$2" > "$STUB/$1"; chmod +x "$STUB/$1"; }

new_host() {   # $1 = with | without: whether litellm is already installed
    rm -rf "$STUB" "$VENV" "$HOME_" "$ETC" "$PREFIX" "$SYSTEMD" "$LOGS" "$T/calls"
    mkdir -p "$STUB" "$VENV/bin" "$VENV/lib/litellm/proxy" "$VENV/lib/litellm_proxy_extras/migrations" "$HOME_/.local/bin" "$ETC" "$PREFIX" "$SYSTEMD" "$LOGS" "$T/calls"
    : > "$VENV/lib/litellm/proxy/schema.prisma"; : > "$VENV/lib/litellm_proxy_extras/schema.prisma"
    stub id 'echo 0'
    stub apt-get 'exit 0'
    stub systemctl 'echo "$*" >> "'"$T"'/calls/systemctl"; [ "$1" = is-active ] && exit 3; exit 0'
    stub su 'echo "$*" >> "'"$T"'/calls/su"; exit 0'
    stub psql 'case "$*" in *to_regclass*) echo f ;; *count*) echo 0 ;; esac'
    stub prisma 'echo "$*" >> "'"$T"'/calls/prisma"; [ "$1" = generate ] && [ -z "${PRISMA_FAIL:-}" ] && touch "'"$T"'/calls/generated"; [ -z "${PRISMA_FAIL:-}" ] || { echo "Error: boom" >&2; exit 1; }'
    mv "$STUB/prisma" "$VENV/bin/prisma"
    # uv: `tool install` makes the litellm entrypoint the way uv does (a link from ~/.local/bin to the tool environment)
    stub uv 'echo "$*" >> "'"$T"'/calls/uv"
case "$1 $2" in
  "tool install") printf "#!/bin/sh\necho litellm 1.0\n" > "'"$VENV"'/bin/litellm"; chmod +x "'"$VENV"'/bin/litellm"; ln -sf "'"$VENV"'/bin/litellm" "'"$HOME_"'/.local/bin/litellm" ;;
  "tool dir") echo "'"$T"'/uvtools" ;;
  "pip freeze") sed -nE "s/^([A-Za-z0-9][A-Za-z0-9._-]*==[^ ]+).*/\1/p" "'"$TREE"'/litellm/litellm.lock" ;;
esac
exit 0'
    if [ "$1" = with ]; then
        printf '#!/bin/sh\necho litellm 1.0\n' > "$VENV/bin/litellm"; chmod +x "$VENV/bin/litellm"
        ln -sf "$VENV/bin/litellm" "$HOME_/.local/bin/litellm"
    fi
}
restored_env() {
    printf 'DATABASE_URL="postgresql://litellm:restoredpw@127.0.0.1:5432/litellm"\nNVIDIA_NIM_API_KEY="nvapi-restored"\n' > "$ETC/.env"
    chmod 600 "$ETC/.env"
}
install_sh() {   # install.sh as the stand-in root; OUT and RC are the result
    OUT="$(env HOME="$HOME_" TMPDIR="$LOGS" FREE_LLM_ETC="$ETC" FREE_LLM_SYSTEMD="$SYSTEMD" PATH="$STUB:$PATH" \
        bash "$TREE/install.sh" --prefix "$PREFIX" "$@" 2>&1 </dev/null)"
    RC=$?
}
called() { [ -f "$T/calls/$1" ] && grep -q -- "$2" "$T/calls/$1"; }

# ---------------------------------------------------------------- 1. stops before the catalogue
new_host with; restored_env
install_sh --rebuild
check "--rebuild finishes with exit 0" '[ "$RC" = 0 ]'
check "--rebuild says it installed and did not start" 'grep -q "installed, not started (--rebuild)" <<<"$OUT"'
check "--rebuild never runs the catalogue" '[ ! -e "$ETC/catalogue-ran" ] && ! grep -q "== the catalogue" <<<"$OUT"'
check "--rebuild makes no master key and no config" '! grep -q "^LITELLM_MASTER_KEY" "$ETC/.env" && [ ! -e "$ETC/config.yaml" ]'
check "--rebuild starts and enables no gateway unit and no timer (only the database server)" \
    '! called systemctl "enable --now litellm" && ! called systemctl "\.timer" && ! called systemctl "restart" && called systemctl "enable --now postgresql"'
check "--rebuild migrates the database (migrate deploy)" 'called prisma "migrate deploy"'
check "--rebuild leaves the restored provider key alone" 'grep -qx "NVIDIA_NIM_API_KEY=\"nvapi-restored\"" "$ETC/.env"'
check "--rebuild lays the files" '[ -f "$PREFIX/bin/model-catalog" ] && [ -f "$ETC/providers.yaml" ]'

new_host with; restored_env
install_sh
check "without --rebuild the same install does reach the catalogue" '[ -e "$ETC/catalogue-ran" ]'

# ---------------------------------------------------------------- 2. the restored password
new_host with; restored_env
install_sh --rebuild
check "the database role is created with the restored DATABASE_URL's password" 'called su "restoredpw"'
check "the restored .env keeps one DATABASE_URL, unchanged" '[ "$(grep -c "^DATABASE_URL=" "$ETC/.env")" = 1 ] && grep -q "litellm:restoredpw@" "$ETC/.env"'

# ---------------------------------------------------------------- 3. a failed migration
new_host with; restored_env
OUT="$(env PRISMA_FAIL=1 HOME="$HOME_" TMPDIR="$LOGS" FREE_LLM_ETC="$ETC" FREE_LLM_SYSTEMD="$SYSTEMD" PATH="$STUB:$PATH" bash "$TREE/install.sh" --prefix "$PREFIX" --rebuild 2>&1)"; RC=$?
check "--rebuild stops with an error when prisma fails" '[ "$RC" != 0 ] && grep -q "prisma .* failed" <<<"$OUT"'
check "... and the restored .env still has its DATABASE_URL, not commented out" 'grep -q "^DATABASE_URL=\"postgresql://litellm:restoredpw@" "$ETC/.env"'

# ---------------------------------------------------------------- 4. LITELLM_VERSION
new_host without; restored_env
LITELLM_VERSION="$OTHER" install_sh --rebuild
check "LITELLM_VERSION off the pin is refused without --off-pin" '[ "$RC" != 0 ] && grep -q -- "--off-pin" <<<"$OUT" && grep -q "$PIN" <<<"$OUT"'
check "... and nothing was installed or laid" '[ ! -e "$T/calls/uv" ] && [ ! -e "$PREFIX/bin/model-catalog" ]'

new_host without; restored_env
LITELLM_VERSION="$OTHER" install_sh --rebuild --off-pin
check "--off-pin installs the named release from its spec" '[ "$RC" = 0 ] && called uv "tool install litellm\[proxy\]==$OTHER"'
check "--off-pin keeps the pin's packages and drops its lock" 'called uv "--with prisma" && ! called uv "--with-requirements" && ! called uv "require-hashes"'
check "--off-pin says loudly that it is off the pin" 'grep -q "OFF THE PIN" <<<"$OUT"'

new_host without; restored_env
LITELLM_VERSION="$PIN" install_sh --rebuild
check "LITELLM_VERSION equal to the pin is the locked install" '[ "$RC" = 0 ] && called uv "--with-requirements" && called uv "require-hashes" && ! grep -q "OFF THE PIN" <<<"$OUT"'

# ---------------------------------------------------------------- 5. refused combinations
new_host with
install_sh --off-pin
check "--off-pin without LITELLM_VERSION is refused (exit 2)" '[ "$RC" = 2 ] && grep -q "LITELLM_VERSION" <<<"$OUT"'
install_sh --rebuild --no-db
check "--rebuild with --no-db is refused (exit 2) and lays nothing" '[ "$RC" = 2 ] && [ ! -e "$PREFIX/bin/model-catalog" ]'
LITELLM_VERSION="1.0; touch $T/pwned" install_sh --rebuild
check "a LITELLM_VERSION that is not a release number is refused (exit 2)" '[ "$RC" = 2 ] && [ ! -e "$T/pwned" ]'

# ---------------------------------------------------------------- 6. --destdir and --dry-run
new_host with
DEST="$T/dest"; rm -rf "$DEST"; mkdir -p "$DEST"
OUT="$(env HOME="$HOME_" bash "$TREE/install.sh" --rebuild --destdir "$DEST" --prefix /usr/local 2>&1)"; RC=$?
check "--rebuild --destdir lays the files under the destdir and stops" '[ "$RC" = 0 ] && [ -f "$DEST/usr/local/bin/model-catalog" ] && grep -q "nothing was installed, enabled or started" <<<"$OUT"'
check "--rebuild --destdir says what a real run adds" 'grep -q -- "--rebuild: on a host this would also install LiteLLM from the pin" <<<"$OUT"'
OUT="$(env HOME="$HOME_" LITELLM_VERSION="$OTHER" bash "$TREE/install.sh" --rebuild --off-pin --dry-run --destdir "$DEST/dry" --prefix /usr/local 2>&1)"; RC=$?
check "--rebuild --dry-run changes nothing" '[ "$RC" = 0 ] && [ ! -e "$DEST/dry/usr/local/bin/model-catalog" ] && grep -q "dry run: nothing was changed" <<<"$OUT"'
check "--rebuild --dry-run names the release it would install" 'grep -q "would also install LiteLLM $OTHER" <<<"$OUT"'

# ---------------------------------------------------------------- 7. the Prisma client exists before the local fixes
# The fixes' probe imports the generated client; generation needs no database, so it comes right after the LiteLLM install.
new_host without
install_sh --unattended --with-db   # it fails later, at the bootstrap this tree does not carry: only the lines before matter here
check "a fresh install generates the Prisma client before the local fixes, so they apply" '! grep -q "could not be applied" <<<"$OUT" && grep -q "litellm local fixes: fixes-applied" <<<"$OUT" && called prisma "generate"'
check "... and generates it once, not again in the database step" '[ "$(grep -c "^generate" "$T/calls/prisma")" = 1 ] && called prisma "migrate deploy"'
check "... and the summary names the litellm version" 'grep -q "^.*litellm: litellm 1.0" <<<"$OUT"'

new_host without; restored_env
LITELLM_VERSION="$PIN" install_sh --rebuild
check "--rebuild applies the local fixes on a fresh host" '[ "$RC" = 0 ] && grep -q "litellm local fixes: fixes-applied" <<<"$OUT"'

new_host without
install_sh --unattended --no-db
check "--no-db still generates the client first, so the local fixes apply" '! grep -q "could not be applied" <<<"$OUT" && grep -q "litellm local fixes: fixes-applied" <<<"$OUT" && called prisma "generate" && ! called prisma "migrate"'

new_host without; restored_env
OUT="$(env PRISMA_FAIL=1 HOME="$HOME_" TMPDIR="$LOGS" FREE_LLM_ETC="$ETC" FREE_LLM_SYSTEMD="$SYSTEMD" PATH="$STUB:$PATH" bash "$TREE/install.sh" --prefix "$PREFIX" --rebuild 2>&1)"; RC=$?
check "--rebuild stops at a failed prisma generate before the fixes, and names the step" '[ "$RC" != 0 ] && grep -q "prisma generate failed" <<<"$OUT" && ! grep -q "litellm local fixes:" <<<"$OUT" && [ ! -e "$T/calls/generated" ]'

if [ "$failures" -gt 0 ]; then printf '\n%d check(s) failed\n' "$failures"; exit 1; fi
echo "install-rebuild passed"
