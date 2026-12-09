#!/bin/bash
# install.sh — put the gateway and its watchdogs on this host.
#
# What it installs: LiteLLM behind a systemd unit, the policy and the catalogue, the `model-*` tools and
# their timers, and a Postgres database for the spend log. The spend log is not optional decoration - four
# of the watchdogs read it, and without it they cannot tell a spent allowance from a broken model. `--no-db`
# leaves it out anyway, for a host that only wants a proxy.
#
# It asks for **one** provider key. Everything else can be added later with `model-setup` or by hand, and the
# script says which providers exist and what each is good for.
#
# Every step is idempotent: re-running is safe, and the first thing anybody does after a failure is run it
# again.
#
#   bash install.sh                          interactive
#   bash install.sh --unattended             no questions; reads keys from the environment
#   bash install.sh --no-db                  no Postgres, no spend log, no history-based watchdogs
#   bash install.sh --prefix /usr/local      where the tools go (default /usr/local)
#   bash install.sh --destdir /tmp/root      lay the files under /tmp/root and stop: nothing is installed,
#                                            enabled or started, and root is not needed (a smoke test, a package)
#   bash install.sh --retire-only            only retire the paths install/retired.tsv lists (back up, then remove)
#   bash install.sh --dry-run                say what would be retired, change nothing, and stop
#   bash install.sh --rebuild                a gateway being restored from a backup: the same LiteLLM install from the pin and its
#                                            lock, the files, and the (empty, migrated) database - then STOP, before the master key,
#                                            the provider key, the catalogue, the plan, the routes and before anything is started.
#                                            Restore the saved /etc/litellm and the database dump next (docs/upgrading.md). Run it with
#                                            the saved /etc/litellm/.env already in place: the database role gets the password of its
#                                            DATABASE_URL. Works with --destdir and --dry-run like every mode.
#   LITELLM_VERSION=1.2.3 bash install.sh --rebuild --off-pin
#                                            restore onto the release the backup was written by. A version that is not the pin has no
#                                            lock, so it is refused unless --off-pin says it is meant: it is then installed from its
#                                            spec alone (not hash-checked, its dependencies the day's newest) with a warning, and
#                                            the pin's `with` packages (prisma) still apply. LITELLM_VERSION equal to the pin installs
#                                            from the lock as usual; --off-pin needs LITELLM_VERSION
#
# What goes where is install/manifest.tsv: this script holds no list of files. What no longer goes anywhere is
# install/retired.tsv: a listed path that exists on the host is backed up under
# /var/backups/free-llm-retired/<date>/ (the path mirrored) and removed, on every install.
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
PREFIX="/usr/local"
UNATTENDED=0
# Off by default: `DATABASE_URL` makes LiteLLM load Prisma, which is a separate install and a migration on
# boot. A first run should produce a working gateway in minutes; the spend log - and the watchdogs that read
# it - is a deliberate second step.
WITH_DB=0
# FREE_LLM_ETC and FREE_LLM_SYSTEMD move the two directories a real install writes outside the prefix, so a test can run the
# whole script as a stand-in root without touching the host (FREE_LLM_ETC is the variable every tool already reads).
ETC="${FREE_LLM_ETC:-/etc/litellm}"
SYSTEMD="${FREE_LLM_SYSTEMD:-/etc/systemd/system}"
# The logs of the slow steps; they are named in the message of the step that fails.
LOGDIR="${TMPDIR:-/tmp}"
DESTDIR=""
MANIFEST="$HERE/install/manifest.tsv"
RETIRED="$HERE/install/retired.tsv"
RETIRE_ONLY=0
DRY_RUN=0
REBUILD=0
NO_DB=0
OFF_PIN=0

while [ $# -gt 0 ]; do
    case "$1" in
        --unattended) UNATTENDED=1 ;;
        --no-db) WITH_DB=0; NO_DB=1 ;;
        --rebuild) REBUILD=1 ;;
        --off-pin) OFF_PIN=1 ;;
        --with-db) WITH_DB=1 ;;
        --prefix) shift; PREFIX="${1:-/usr/local}" ;;
        --destdir) shift; DESTDIR="${1:-}"; [ -n "$DESTDIR" ] || { echo "--destdir needs a directory"; exit 2; } ;;
        --retire-only) RETIRE_ONLY=1 ;;
        --dry-run) DRY_RUN=1 ;;
        -h|--help) sed -n '2,38p' "$0" | sed 's/^# \?//'; exit 0 ;;
        *) echo "unknown argument: $1"; exit 2 ;;
    esac
    shift
done
# A rebuild restores a database: it is never without one.
if [ "$REBUILD" = 1 ]; then
    [ "$NO_DB" = 0 ] || { echo "--rebuild restores a database and cannot be combined with --no-db"; exit 2; }
    WITH_DB=1
fi
# The release a restore must come back on; any other than the pin is a deliberate act (see --off-pin).
LITELLM_VERSION="${LITELLM_VERSION:-}"
case "$LITELLM_VERSION" in
    "") ;;
    *[!0-9.]*|.*|*.|*..*) echo "LITELLM_VERSION must be a final release such as 1.100.4, not '$LITELLM_VERSION'"; exit 2 ;;
esac
[ "$OFF_PIN" = 0 ] || [ -n "$LITELLM_VERSION" ] || { echo "--off-pin installs the LiteLLM release named by LITELLM_VERSION, and it is not set"; exit 2; }

step() { printf '\n== %s\n' "$1"; }
note() { printf '   %s\n' "$1"; }
die()  { printf '\n[!!] %s\n' "$1"; exit 1; }

# ---------------------------------------------------------------- the manifest
# install/manifest.tsv: src, dest, mode, role, enable - TAB separated, '#' comments (its header says what each is).
TAB=$'\t'
manifest_rows() { awk -F"$TAB" '!/^[ \t]*(#|$)/' "$MANIFEST"; }

# {prefix} {etc} {lib} {systemd} in a destination, then under DESTDIR.
expand() {
    local path="$1"
    path="${path//\{prefix\}/$PREFIX}"
    path="${path//\{etc\}/$ETC}"
    path="${path//\{lib\}/$PREFIX/lib/free-llm}"
    path="${path//\{systemd\}/$SYSTEMD}"
    printf '%s%s' "$DESTDIR" "$path"
}

# ---------------------------------------------------------------- retired paths
# install/retired.tsv: path, reason - TAB separated, '#' comments. A path a release moved or removed; the old copy
# stays on a host that had it installed, so each install takes it away: copied under
# /var/backups/free-llm-retired/<date>/ (the path mirrored), then removed. It acts on the exact paths listed, never
# on a glob and never on "a file the manifest does not know", and refuses a path outside the roots the manifest
# installs into ({prefix}/bin, {etc}, {lib}, {systemd}), a path with `..`, and a directory. --dry-run only reports.
# Returns 1 when a row was refused.
retire_files() {
    local path reason rel real backup stamp refused=0 acted=0 root
    local roots=('{prefix}/bin/' '{etc}/' '{lib}/' '{systemd}/')
    local day="${FREE_LLM_RETIRE_DATE:-$(date +%Y-%m-%d)}"
    [ -f "$RETIRED" ] || return 0
    while IFS="$TAB" read -r path reason; do
        [ -n "$path" ] || continue
        rel=""
        for root in "${roots[@]}"; do
            case "$path" in "$root"*) rel="${path#"$root"}" ;; esac
        done
        case "$rel" in ""|/*|*..*|*//*|*/|*[\*\?\[\]]*|*" "*)
            note "refused (not an exact path under the install roots): $path"; refused=1; continue ;;
        esac
        real="$(expand "$path")"
        if [ -d "$real" ] && [ ! -L "$real" ]; then note "refused (a directory): $path"; refused=1; continue; fi
        [ -e "$real" ] || [ -L "$real" ] || continue
        backup="$DESTDIR/var/backups/free-llm-retired/$day${real#"$DESTDIR"}"
        if [ "$DRY_RUN" = 1 ]; then note "would retire $real (${reason:-no reason}) -> $backup"; acted=$((acted + 1)); continue; fi
        if [ -e "$backup" ] || [ -L "$backup" ]; then stamp="$(date +%H%M%S)"; backup="$backup.$stamp"; fi
        if mkdir -p "$(dirname "$backup")" && cp -a "$real" "$backup" && cmp -s "$real" "$backup"; then
            rm -f "$real"
        else
            note "kept $real: the backup to $backup failed"; refused=1; continue
        fi
        note "retired $real (${reason:-no reason}); backup $backup"
        acted=$((acted + 1))
    done < <(awk -F"$TAB" '!/^[ 	]*(#|$)/' "$RETIRED")
    [ "$acted" = 0 ] && note "nothing to retire"
    return "$refused"
}

# The units whose `enable` column is $1, by file name.
units_enabled() {
    manifest_rows | awk -F"$TAB" -v want="$1" '$4 == "unit" && $5 == want { n = split($2, p, "/"); print p[n] }'
}

# Every row except the planner's, laid as the manifest says; a seed is written only when the host has none.
# The planner is one atomically swapped release (lay_planner).
lay_files() {
    local src dest mode role enable path kept=0 summary=""
    declare -A count=()
    [ -f "$MANIFEST" ] || die "no install manifest: expected install/manifest.tsv in the tree"
    while IFS="$TAB" read -r src dest mode role enable; do
        [ -f "$HERE/$src" ] || die "the manifest names $src, which is not in the tree"
        case "$role" in planner|launcher) continue ;; esac
        path="$(expand "$dest")"
        if [ "$role" = "seed" ] && [ -e "$path" ]; then
            kept=$((kept + 1)); continue
        fi
        install -D -m "$mode" "$HERE/$src" "$path"
        count[$role]=$(( ${count[$role]:-0} + 1 ))
    done < <(manifest_rows)
    for role in tool module lib unit data seed; do
        [ -n "${count[$role]:-}" ] && summary="$summary $role ${count[$role]},"
    done
    note "laid:${summary%,}${kept:+; $kept host file(s) kept}"
}

# The planner (model-plan, modelplan/, the launcher) is one release, swapped atomically by `modelplan-install`,
# which reads a tree laid out like this repository's own `litellm/`: the rows of role planner and launcher
# are staged into one.
lay_planner() {
    local src dest mode role enable stage ref launcher="" out libdir
    libdir="$(expand '{lib}')"
    stage="$(mktemp -d)"
    while IFS="$TAB" read -r src dest mode role enable; do
        case "$role" in
            planner) install -D -m 644 "$HERE/$src" "$stage/$src" ;;
            launcher) install -D -m 755 "$HERE/$src" "$stage/$src"; launcher="$(expand "$dest")" ;;
        esac
    done < <(manifest_rows)
    [ -n "$launcher" ] || { rm -rf "$stage"; return 0; }
    # Named by what is in it, so a re-run says "already installed".
    ref="$(cd "$stage" && find litellm -type f -print0 | sort -z | xargs -0 md5sum | md5sum | cut -c1-32)"
    if ! out="$(FREE_LLM_LIB="$libdir" "$(expand "$PREFIX/bin/modelplan-install")" --ref "$ref" \
            --source-dir "$stage" --root "$libdir" --launcher-path "$launcher" --install-launcher 2>&1)"; then
        printf '%s\n' "$out" | sed 's/^/   /'
        rm -rf "$stage"
        die "the planner could not be installed"
    fi
    printf '%s\n' "$out" | sed 's/^/   /'
    rm -rf "$stage"
}

# What --rebuild does on a real host, said where the run stops short of doing it.
rebuild_plan() {
    note "--rebuild: on a host this would also install LiteLLM $( [ -n "$LITELLM_VERSION" ] && echo "$LITELLM_VERSION" || echo "from the pin" ), create and migrate the database,"
    note "and stop before the master key, the provider key, the catalogue, the plan and the start"
}

if [ "$DRY_RUN" = 1 ] || [ "$RETIRE_ONLY" = 1 ]; then
    [ -n "$DESTDIR" ] || [ "$DRY_RUN" = 1 ] || [ "$(id -u)" = "0" ] || die "retiring paths on this host needs root (or --destdir)"
    step "retired paths (install/retired.tsv)${DESTDIR:+ under $DESTDIR}"
    retire_files || exit 1
    [ "$REBUILD" = 1 ] && rebuild_plan
    [ "$DRY_RUN" = 1 ] && note "dry run: nothing was changed"
    exit 0
fi

if [ -n "$DESTDIR" ]; then
    step "laying the files under $DESTDIR"
    lay_files
    lay_planner
    step "retired paths"
    retire_files || note "a retired.tsv row was refused (see above)"
    [ "$REBUILD" = 1 ] && rebuild_plan
    note "nothing was installed, enabled or started"
    exit 0
fi

[ "$(id -u)" = "0" ] || die "this needs root: it writes /etc/litellm and installs systemd units"

# Its own directories on the PATH, whatever the caller's is: under `pct exec`, cron or a bare unit the PATH is
# /sbin:/bin:/usr/sbin:/usr/bin, and a second run did not see the litellm the first had installed and installed it again.
export PATH="$PREFIX/bin:$HOME/.local/bin:$PATH"

# ---------------------------------------------------------------- 1. what is already here
step "looking at what is already installed"
HAVE_LITELLM=0
PINS="$HERE/release.toml"
PINPY="$HERE/lib/pins.py"
# LITELLM_VERSION other than the pin: refused before anything changes unless --off-pin says it is meant.
OFF_PIN_ACTIVE=0
if [ -n "$LITELLM_VERSION" ]; then
    [ -f "$PINS" ] && [ -f "$PINPY" ] || die "no pin: expected release.toml and lib/pins.py in the tree"
    PIN_VERSION="$(python3 "$PINPY" version "$PINS" litellm)" || die "the litellm pin in release.toml could not be read"
    if [ "$LITELLM_VERSION" != "$PIN_VERSION" ]; then
        [ "$OFF_PIN" = 1 ] || die "LITELLM_VERSION=$LITELLM_VERSION is not the core's pin ($PIN_VERSION), and only the pin has a lock. Run it again with --off-pin to install $LITELLM_VERSION from its spec alone, or unset LITELLM_VERSION for the pin"
        OFF_PIN_ACTIVE=1
    fi
fi
command -v litellm >/dev/null 2>&1 && { HAVE_LITELLM=1; note "litellm: $(litellm --version 2>/dev/null | grep -m1 .)"; }
[ -f "$ETC/providers.yaml" ] && note "policy: $ETC/providers.yaml exists and will be kept"
[ -f "$ETC/.env" ] && note "keys: $ETC/.env exists and will be kept"
systemctl is-active --quiet litellm 2>/dev/null && note "the service is running; it will be restarted at the end"

# ---------------------------------------------------------------- 2. packages
step "packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null 2>&1 || note "apt-get update complained; carrying on with what is cached"
PKGS="python3 python3-pip python3-venv python3-yaml curl jq openssl"
[ "$WITH_DB" = "1" ] && PKGS="$PKGS postgresql"
apt-get install -y -qq $PKGS >/dev/null 2>&1 || die "the packages could not be installed"
note "installed: $PKGS"

if [ "$HAVE_LITELLM" = "0" ]; then
    # `uv` keeps LiteLLM and its 200 dependencies out of the system python, which matters on a host that
    # also runs the tools: a broken pip upgrade must not take the watchdogs with it.
    if ! command -v uv >/dev/null 2>&1; then
        curl -fsSL https://astral.sh/uv/install.sh | sh >/dev/null 2>&1 || die "uv could not be installed"
        export PATH="$HOME/.local/bin:$PATH"
    fi
    # The version is the core's pin (release.toml, [third_party.litellm]) and the packages are its lock: every one of them at the
    # version and with the sha256 the lock names, so two installs of the same core run the same environment. An unpinned install
    # took the newest LiteLLM and prisma of the day (a prisma bump crash-looped a gateway on 2026-09-14). Prisma is what LiteLLM
    # uses for the spend log and is not part of `[proxy]`; the pin's `with` list carries it.
    [ -f "$PINS" ] && [ -f "$PINPY" ] || die "no pin: expected release.toml and lib/pins.py in the tree"
    UV_ARGS="$(python3 "$PINPY" uv-args "$PINS" litellm)" || die "the litellm pin in release.toml could not be read"
    mapfile -t UV_ARGS <<<"$UV_ARGS"
    if [ "$OFF_PIN_ACTIVE" = "1" ]; then
        # --off-pin: a release the backup was written by, which is not the pin. Its lock does not apply (it names the pin's packages),
        # so the spec alone is installed: the pin's `with` packages and Python stay, `--with-requirements LOCK` goes.
        OFF_ARGS=("litellm[proxy]==$LITELLM_VERSION")
        for ((i = 1; i < ${#UV_ARGS[@]}; i++)); do
            if [ "${UV_ARGS[$i]}" = "--with-requirements" ]; then i=$((i + 1)); else OFF_ARGS+=("${UV_ARGS[$i]}"); fi
        done
        note "[!!] OFF THE PIN: installing litellm $LITELLM_VERSION from its spec alone; the core's pin is $PIN_VERSION"
        note "[!!] its dependencies are the day's newest and are not hash-checked: this is the restore of a recorded release, not a locked install"
        uv tool install "${OFF_ARGS[@]}" >"$LOGDIR/litellm-install.log" 2>&1 || die "litellm $LITELLM_VERSION could not be installed (see $LOGDIR/litellm-install.log)"
    else
    LOCK="$(python3 "$PINPY" lock "$PINS" litellm)"
    LOCK_BAD="$(python3 "$PINPY" check-lock "$LOCK" </dev/null)" || die "the litellm lock is not a lock: $LOCK_BAD"
    note "installing litellm $(python3 "$PINPY" version "$PINS" litellm) from the lock (this is the slow part)"
    uv tool install "${UV_ARGS[@]}" >"$LOGDIR/litellm-install.log" 2>&1 || die "litellm could not be installed (see $LOGDIR/litellm-install.log)"
    # `uv tool install` takes the lock's versions but does not check its hashes; this pass reinstalls the same packages with
    # --require-hashes, so a file that is not the one the lock names stops the install. Then the environment must equal the lock.
    TOOLPY="$(uv tool dir)/litellm/bin/python"
    uv pip install --python "$TOOLPY" --reinstall --require-hashes --no-deps -r "$LOCK" >"$LOGDIR/litellm-lock.log" 2>&1         || die "the packages do not match the lock's hashes (see $LOGDIR/litellm-lock.log)"
    LOCK_BAD="$(uv pip freeze --python "$TOOLPY" 2>/dev/null | python3 "$PINPY" diff "$LOCK")"         || die "the installed environment is not the lock: $(printf '%s' "$LOCK_BAD" | head -3 | tr '\n' ';')"
    fi
    ln -sf "$HOME/.local/bin/litellm" "$PREFIX/bin/litellm" 2>/dev/null || true
    # The local fixes' probe imports the generated Prisma client, and generating it needs no database: so it is done here, right after the
    # install and before the fixes, on every path (also --no-db). The database step below reuses it and only migrates.
    LITELLM_BIN="$(dirname "$(readlink -f "$(command -v litellm 2>/dev/null || echo /usr/local/bin/litellm)")")"
    SCHEMA="$(find "$LITELLM_BIN/.." -name schema.prisma -path "*litellm/proxy*" 2>/dev/null | head -1)"
    PRISMA_GENERATED=0
    if [ -n "$SCHEMA" ] && [ -x "$LITELLM_BIN/prisma" ]; then
        if PATH="$LITELLM_BIN:$PATH" "$LITELLM_BIN/prisma" generate --schema "$SCHEMA" >"$LOGDIR/prisma-generate.log" 2>&1; then
            PRISMA_GENERATED=1
        else
            # --rebuild must not go on without the database it restores; otherwise the fixes below say what they could not do, and the
            # database step tries the generation once more and decides about the spend log as it always did.
            [ "$REBUILD" = "1" ] && die "--rebuild: prisma generate failed (see $LOGDIR/prisma-generate.log), so the database cannot be migrated and the local fixes cannot be applied"
            note "[!!] prisma generate failed (see $LOGDIR/prisma-generate.log): the local LiteLLM fixes below need the client"
        fi
    fi
    # The two local fixes the gateway needs on top of this LiteLLM (litellm/litellm-local-fixes): a fresh install gets them here, the
    # way an upgrade gets them through the update tool's `--post-install` step. Idempotent; it refuses (rc 2) a LiteLLM it does not recognise.
    if [ "$OFF_PIN_ACTIVE" = "1" ]; then
        # The fixes are written for the pin's release and refuse (rc 2) one they do not recognise: for a restore that is a warning to act on, not a reason to stop.
        python3 "$HERE/litellm/litellm-local-fixes" --tool-dir "$(uv tool dir)/litellm" >"$LOGDIR/litellm-local-fixes.log" 2>&1 \
            || note "[!!] the local LiteLLM fixes were not applied to $LITELLM_VERSION (see $LOGDIR/litellm-local-fixes.log): the gateway runs without them"
    else
    python3 "$HERE/litellm/litellm-local-fixes" --tool-dir "$(uv tool dir)/litellm" >"$LOGDIR/litellm-local-fixes.log" 2>&1 \
        || die "the local LiteLLM fixes could not be applied (see $LOGDIR/litellm-local-fixes.log)"
    fi
    note "litellm local fixes: $(tail -1 "$LOGDIR/litellm-local-fixes.log")"
else
    note "litellm is already installed and is left as it is; the core's pin is $(python3 "$PINPY" version "$PINS" litellm 2>/dev/null)"
    [ -z "$LITELLM_VERSION" ] || note "LITELLM_VERSION=$LITELLM_VERSION is not applied: litellm is already installed here (litellm-upgrade moves it)"
fi
command -v litellm >/dev/null 2>&1 || die "litellm is still not on the path"
note "litellm: $(litellm --version 2>/dev/null | grep -m1 .)"

# ---------------------------------------------------------------- 3. the database for the spend log
if [ "$WITH_DB" = "1" ]; then
    step "the spend log"
    systemctl enable --now postgresql >/dev/null 2>&1
    if su - postgres -c "psql -lqt" 2>/dev/null | cut -d'|' -f1 | grep -qw litellm; then
        note "the database litellm already exists"
    else
        mkdir -p "$ETC"
        # A restored `.env` carries the DATABASE_URL, and the role must have its password: a second, freshly generated URL appended
        # below it would leave two lines and a role that matches only one. Reuse the password that is there; generate one only when there is none.
        PWORD="$(sed -nE 's/^DATABASE_URL="?postgres(ql)?:\/\/litellm:([^@"]+)@.*/\2/p' "$ETC/.env" 2>/dev/null | tail -1)"
        NEWURL=0
        [ -n "$PWORD" ] || { PWORD="$(openssl rand -hex 16)"; NEWURL=1; }
        su - postgres -c "psql -q -c \"CREATE USER litellm WITH PASSWORD '$PWORD';\"" >/dev/null 2>&1
        su - postgres -c "createdb -O litellm litellm" >/dev/null 2>&1 || die "the database could not be created"
        if [ "$NEWURL" = "1" ]; then
            printf 'DATABASE_URL="postgresql://litellm:%s@127.0.0.1:5432/litellm"\n' "$PWORD" >> "$ETC/.env"
            note "created, and DATABASE_URL written into $ETC/.env"
        else
            note "created with the password already in $ETC/.env"
        fi
    fi

    # LiteLLM talks to Postgres through Prisma, and Prisma needs two things done once per host: the client
    # generated, and the schema created. Neither happens on its own - measured on a clean container, the
    # proxy refused to boot with "Unable to find Prisma binaries", and after that with
    # "table public.LiteLLM_VerificationToken does not exist".
    #
    # The schema is created by `prisma migrate deploy` of the migrations that ship with the installed LiteLLM
    # (litellm_proxy_extras): the database has a migration ledger from the first install and the next version's
    # migrations apply on top of it. Never `prisma db push`: it leaves no ledger, and with --accept-data-loss it may
    # drop what the model no longer has. This job is the one migrator; the proxy's own migration at boot is switched
    # off below (DISABLE_SCHEMA_UPDATE).
    #
    # The generator binary (`prisma-client-py`) sits in the same bin directory as the `prisma` CLI and is
    # not on PATH, which is why the PATH is set explicitly here.
    # `readlink -f`: uv symlinks only the tool's own entrypoints into ~/.local/bin, and prisma is not one
    # of them. The environment that holds both is where that symlink points.
    LITELLM_BIN="$(dirname "$(readlink -f "$(command -v litellm 2>/dev/null || echo /usr/local/bin/litellm)")")"
    SCHEMA="$(find "$LITELLM_BIN/.." -name schema.prisma -path "*litellm/proxy*" 2>/dev/null | head -1)"
    EXTRAS="$(find "$LITELLM_BIN/.." -name schema.prisma -path "*litellm_proxy_extras*" 2>/dev/null | head -1)"
    if [ -n "$SCHEMA" ] && [ -x "$LITELLM_BIN/prisma" ]; then
        db_ok=1
        db_step=""
        if [ "${PRISMA_GENERATED:-0}" != "1" ]; then   # not already generated for the local fixes
            PATH="$LITELLM_BIN:$PATH" "$LITELLM_BIN/prisma" generate --schema "$SCHEMA"             >"$LOGDIR/prisma-generate.log" 2>&1 || { db_ok=0; db_step="generate"; }
        fi
        if [ "$db_ok" = "1" ]; then
            set -a; . "$ETC/.env"; set +a
            if [ -z "${DATABASE_URL:-}" ]; then
                # The password lives only in .env: if the database exists and the URL is gone, nobody can
                # reconstruct it, and continuing quietly hides the only thing a person can fix.
                db_ok=0
                db_step="lookup: the database exists but DATABASE_URL is not in $ETC/.env"
            elif [ -z "$EXTRAS" ] || [ ! -d "$(dirname "$EXTRAS")/migrations" ]; then
                db_ok=0
                db_step="lookup: this litellm ships no migrations (litellm_proxy_extras)"
            else
                # libpq takes the URL without prisma's `?schema=` query.
                PGURL="${DATABASE_URL%%\?*}"
                HAS_LEDGER="$(psql "$PGURL" -Atc "select to_regclass('public._prisma_migrations') is not null" 2>/dev/null)"
                TABLES="$(psql "$PGURL" -Atc "select count(*) from information_schema.tables where table_schema = 'public'" 2>/dev/null)"
                if [ "$HAS_LEDGER" = "t" ] || [ "${TABLES:-x}" = "0" ]; then
                    PATH="$LITELLM_BIN:$PATH" "$LITELLM_BIN/prisma" migrate deploy --schema "$EXTRAS" >"$LOGDIR/prisma-migrate.log" 2>&1 \
                        || { db_ok=0; db_step="migrate deploy"; }
                else
                    # A schema with no ledger (made by an older `db push`) cannot take `migrate deploy`: it would try to
                    # create what is already there. Nothing is changed. The ledger is built from what the schema already
                    # contains (`prisma migrate resolve --applied` per migration it holds): a deliberate step, not an install's.
                    note "[!!] the database has ${TABLES:-?} table(s) and no migration ledger; the schema is left as it is - baseline the ledger, then re-run"
                    db_baseline=1
                fi
            fi
        fi
        if [ "$db_ok" = "1" ] && [ "${db_baseline:-0}" = "1" ]; then
            note "prisma client generated; no migration run"
        elif [ "$db_ok" = "1" ]; then
            note "prisma client generated and the migrations deployed (the ledger is the database's _prisma_migrations)"
        else
            if [ "$REBUILD" = "1" ]; then
                # The restored `.env` is the state being brought back and the database is what it points at: no quiet fallback to a gateway without one.
                for logfile in "$LOGDIR/prisma-generate.log" "$LOGDIR/prisma-migrate.log"; do
                    [ -s "$logfile" ] && note "     $(basename "$logfile"): $(grep -iE 'error|not found|refused' "$logfile" | tail -1 | cut -c1-140)"
                done
                die "--rebuild: prisma $db_step failed, so the database is not migrated; $ETC/.env was left as it is. Fix it and run --rebuild again"
            fi
            # A gateway that will not boot is worse than one with no spend log: comment the URL out, say so,
            # and let the rest of the install produce something that answers.
            sed -i 's/^DATABASE_URL=/# DATABASE_URL disabled by install.sh (prisma setup failed): /' \
                "$ETC/.env"
            WITH_DB=0
            note "[!!] prisma $db_step failed; the spend log is off and the gateway will start without it"
            for logfile in "$LOGDIR/prisma-generate.log" "$LOGDIR/prisma-migrate.log"; do
                [ -s "$logfile" ] && note "     $(basename "$logfile"): $(grep -iE 'error|not found|refused' "$logfile" | tail -1 | cut -c1-140)"
            done
            note "     the watchdogs that read history will say so; fix prisma and re-run with --with-db"
        fi
    else
        [ "$REBUILD" = "1" ] && die "--rebuild: no prisma CLI or schema found next to litellm, so the database cannot be migrated"
        sed -i 's/^DATABASE_URL=/# DATABASE_URL disabled by install.sh (no prisma found): /' "$ETC/.env"
        WITH_DB=0
        note "[!!] no prisma CLI or schema found next to litellm; continuing without the spend log"
    fi
fi

# ---------------------------------------------------------------- 4. the tools, the policy, the units
step "the tools"
mkdir -p "$ETC"
# install/manifest.tsv says what goes where: a tool into $PREFIX/bin; a module into $ETC, which is the proxy's
# PYTHONPATH (the callbacks it loads, and the modules the tools import beside themselves); a helper into
# $PREFIX/lib/free-llm; the registry and the rating set into $ETC; a seed (the policy, hooks.env) into $ETC
# only when the host has none; a unit into systemd. The planner is one release, swapped atomically.
#
# The proxy loads its callbacks from PYTHONPATH=/etc/litellm, which is why the modules are there and not in
# the tools directory. Without them the free heads return their entire thinking process as the answer, a
# provider's own retry-after can hold a deployment out for weeks, a local model's context window is invisible
# to the pre-call check, a stream can hang past its row's timeout, and a fallback chain has no wall clock.
# `model-bootstrap` wires the ones a first config needs into `litellm_settings.callbacks` below.
lay_files
lay_planner
step "retired paths"
retire_files || note "a retired.tsv row was refused (see above)"
# The caller classes replaced ROOM_STICKY_CALLERS and LANE_WAIT_CALLERS: a hooks.env that still sets them is translated once (nothing happens when it does not).
python3 "$ETC/caller_classes.py" --migrate "$ETC/hooks.env" "$ETC/providers.yaml" 2>&1 | sed 's/^/   /' || true
# The merged registry (the shipped one plus this host's overlay, with its hash) is the one copy a reader that cannot see the overlay is given:
# written once the files are laid, kept current by provider-apply and litellm-reload. Never fatal: a missing copy is said by its reader.
FREE_LLM_LIB="$PREFIX/lib/free-llm" python3 "$ETC/provider_map.py" --publish 2>&1 | sed 's/^/   /' || true
[ -f "$ETC/providers.yaml" ] || die "no policy to start from: expected policy/providers.example.yaml in the tree"

# The proxy's own switches that are not secrets. DISABLE_SCHEMA_UPDATE=true: a LiteLLM newer than 1.99 migrates its database at
# every boot unless told not to, and the migration job above (and the updater after it) is the one migrator. Written through
# envfile.py (every other line and the 0600 mode kept, one assignment however often this runs) and never printed. Later
# non-secret switches go in this step.
step "the proxy's switches"
FREE_LLM_LIB="$PREFIX/lib/free-llm" python3 "$PREFIX/lib/free-llm/envfile.py" set "$ETC/.env" DISABLE_SCHEMA_UPDATE true \
    || die "DISABLE_SCHEMA_UPDATE could not be written into $ETC/.env"
note "DISABLE_SCHEMA_UPDATE=true in $ETC/.env: the proxy never migrates its own database"

step "the schedule"
systemctl daemon-reload
note "$(units_enabled yes | grep -c '\.timer$') timers and $(units_enabled yes | grep -c '\.service$') services will be enabled once the gateway answers"

if [ "$REBUILD" = "1" ]; then
    # What follows is for a gateway with no past: it generates a master key, asks providers what they serve, and re-plans config.yaml.
    # On a restore all of that is in the saved state, and doing it first overwrites the state it should be restored from.
    cat <<REB

== installed, not started (--rebuild)

   LiteLLM, the tools, the units and the migrated, empty database are in place. No master key was made, no provider was asked,
   no catalogue or plan was built, and nothing was started. Next, in this order (docs/upgrading.md, restoring a gateway):
     1. restore the rest of the saved state: $ETC (.env, config.yaml, providers.yaml) and the state directories the backup holds
     2. load the database dump into the database 'litellm' (the role and its password already exist)
     3. systemctl enable --now litellm, wait for /health/readiness, then the timers install.sh would have
        started: the units the manifest marks 'yes' in install/manifest.tsv

REB
    exit 0
fi

# ---------------------------------------------------------------- 5. the keys
step "a provider key"
MASTER="$(grep -oP '(?<=^LITELLM_MASTER_KEY=")[^"]+' "$ETC/.env" 2>/dev/null | head -1)"
if [ -z "$MASTER" ]; then
    MASTER="sk-$(openssl rand -hex 16)"
    printf 'LITELLM_MASTER_KEY="%s"\n' "$MASTER" >> "$ETC/.env"
    note "a master key was generated; it stays in $ETC/.env and never leaves this host"
fi

# The registry is the product, not our private note: every provider tool reads it. It was laid with the rest
# above, so it is there before anything asks a question about keys.
if [ -f "$ETC/providers-registry.json" ]; then
    note "provider registry: $(python3 -c '
import io, json, sys
data = json.load(io.open(sys.argv[1], encoding="utf-8"))
free = sum(1 for item in data["providers"] if item.get("access") == "free_tier")
print("%d providers, %d with a free tier" % (len(data["providers"]), free))
' "$ETC/providers-registry.json")"
fi

# Which environment variables could hold a provider key: asked of the registry, so a new provider does not
# need this file edited. Falls back to the names we know if the registry is missing.
key_names() {
    python3 - "$ETC/providers-registry.json" <<'PY' 2>/dev/null || echo "NVIDIA_NIM_API_KEY OPENROUTER_API_KEY GEMINI_API_KEY MISTRAL_API_KEY GROQ_API_KEY"
import io, json, sys
try:
    data = json.load(io.open(sys.argv[1], encoding="utf-8"))
except OSError:
    raise SystemExit(1)
names = []
for item in data.get("providers") or []:
    for name in item.get("env") or []:
        if name.endswith(("_API_KEY", "_API_TOKEN", "_TOKEN")) and name not in names:
            names.append(name)
print(" ".join(names))
PY
}

have_any_key() {
    for name in $(key_names); do
        grep -qE "^${name}=\"[^\"]+\"" "$ETC/.env" 2>/dev/null && return 0
    done
    return 1
}

if have_any_key; then
    note "a provider key is already present"
elif [ "$UNATTENDED" = "1" ]; then
    wrote=0
    # Every key name the registry knows, so a run holding LLM7_API_KEY is not told it holds
    # nothing - and so a new provider needs no edit here.
    for name in $(key_names); do
        value="$(printenv "$name" || true)"
        [ -n "$value" ] && { printf '%s="%s"\n' "$name" "$value" >> "$ETC/.env"; note "$name taken from the environment"; wrote=1; }
    done
    [ "$wrote" = "1" ] || note "no key in the environment: the gateway will start with nothing to route to"
else
    # The menu is the registry, printed. Hardcoding seven providers is how LLM7 - the one that needs no
    # card at all - stayed invisible while the registry grew to 49.
    python3 - "$ETC/providers-registry.json" <<'PY'
import io, json, sys, textwrap
try:
    data = json.load(io.open(sys.argv[1], encoding="utf-8"))
except OSError:
    data = {"providers": []}
rows = [item for item in data["providers"]
        if item.get("access") == "free_tier" and (item.get("env") or []) and item.get("api_base") is not None]
print()
print("   Which provider do you have a key for? Every one of these has a free tier:")
print()
for number, item in enumerate(rows, 1):
    why = (item.get("why") or "").split(";")[0].split(" - ")[0].strip()
    print("    %2d  %-18s %s" % (number, item["name"][:18], textwrap.shorten(why, 74)))
print("     0  none for now       (the gateway starts, with nothing to route to)")
print()
print("   %d more providers are in the registry - paid, subscription or cloud - and `model-setup` can add"
      % (len(data["providers"]) - len(rows)))
print("   them later without touching this file.")
io.open("/tmp/install-key-choices", "w", encoding="utf-8").write(
    "\\n".join("%d %s" % (n, (item.get("env") or [""])[0]) for n, item in enumerate(rows, 1)))
PY
    printf '   choice [1]: '; read -r choice || choice=1
    VAR="$(awk -v want="${choice:-1}" '$1 == want { print $2 }' /tmp/install-key-choices)"
    [ "${choice:-1}" = "0" ] && VAR=""
    if [ -z "$VAR" ] && [ "${choice:-1}" != "0" ]; then
        VAR="$(awk 'NR == 1 { print $2 }' /tmp/install-key-choices)"
    fi
    rm -f /tmp/install-key-choices
    if [ -n "$VAR" ]; then
        printf '   %s: ' "$VAR"; read -r keyvalue || keyvalue=""
        [ -n "$keyvalue" ] && printf '%s="%s"\n' "$VAR" "$keyvalue" >> "$ETC/.env"
    fi
fi
chmod 600 "$ETC/.env"

# ---------------------------------------------------------------- 6. the catalogue and the plan
step "the catalogue"
set -a; . "$ETC/.env"; set +a
if [ -x "$PREFIX/bin/model-catalog" ]; then
    "$PREFIX/bin/model-catalog" 2>&1 | tail -3 | sed 's/^/   /'
else
    note "model-catalog is not in the tree; skipping"
fi

# `model-catalog` has a reader per provider and does not cover the newer ones. Discovery asks each provider
# we hold a key for about its own models - which on a clean host is the only way a basket appears at all.
# One GET each; measured on a container holding a single LLM7 key, this is the difference between six lanes
# and "no config was produced".
# `--merge`, as `model-refresh` does: a `--write` replaced each basket `model-catalog` had just built with what the listing alone allowed
# (measured 2026-09-22: 11 rows of a free-tier provider became the 3 its listing did not price).
if [ -x "$PREFIX/bin/provider-discover" ]; then
    "$PREFIX/bin/provider-discover" --all --merge 2>&1 | grep -vE "^$" | tail -8 | sed 's/^/   /'
fi

step "the routes"
if [ -x "$PREFIX/bin/model-plan" ] && [ -f "$ETC/config.yaml" ]; then
    "$PREFIX/bin/model-plan" --apply --write 2>&1 | grep -iE "Wrote|restart|led by" | tail -4 | sed 's/^/   /'
fi
if [ ! -f "$ETC/config.yaml" ]; then
    # Nothing has been measured yet, so there is nothing for the planner to sort by: every tier reports
    # "0 models pass the conditions". `model-bootstrap` writes a config from what the providers claim, and
    # `model-guard` replaces those claims with measurements within the hour.
    note "nothing measured yet - writing a starter config from what the providers claim"
    "$PREFIX/bin/model-bootstrap" 2>&1 | tail -9 | sed 's/^/   /'
fi
[ -f "$ETC/config.yaml" ] || die "no config was produced. $PREFIX/bin/model-bootstrap --show says why"

step "starting it"
for unit in $(units_enabled proxy); do
    systemctl enable --now "$unit" >/dev/null 2>&1
done
for _ in 1 2 3 4 5 6 7 8 9 10; do
    sleep 3
    code="$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:4000/health/readiness || true)"
    [ "$code" = "200" ] && break
done
note "health/readiness: ${code:-no answer}"

if [ "${code:-}" != "200" ]; then
    die "the gateway did not come up. journalctl -u litellm -n 40"
fi

# ---------------------------------------------------------------- 7. prove both protocols
step "answering as both an OpenAI and an Anthropic endpoint"
oa="$(curl -s -o /tmp/free-llm-oa.json -w '%{http_code}' http://127.0.0.1:4000/v1/models \
      -H "Authorization: Bearer $MASTER")"
an="$(curl -s -o /tmp/free-llm-an.json -w '%{http_code}' -X POST http://127.0.0.1:4000/v1/messages \
      -H "x-api-key: $MASTER" -H "anthropic-version: 2023-06-01" -H "Content-Type: application/json" \
      -d '{"model":"lane","max_tokens":20,"messages":[{"role":"user","content":"say ready"}]}')"
# `lane` is written by `model-bootstrap` and re-pointed by `model-guard`; if it is somehow absent, say which
# lane did answer rather than reporting a bare 400.
if [ "$an" != "200" ]; then
    an2="$(curl -s -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:4000/v1/messages \
          -H "x-api-key: $MASTER" -H "anthropic-version: 2023-06-01" -H "Content-Type: application/json" \
          -d '{"model":"code","max_tokens":20,"messages":[{"role":"user","content":"say ready"}]}')"
    note "the alias lane answered $an; the lane code answered $an2"
    an="$an2"
fi
note "GET  /v1/models    -> $oa"
note "POST /v1/messages  -> $an"
if [ "$an" != "200" ] || [ "$oa" != "200" ]; then
    # A non-200 here is usually the provider, not the install. Say which, in the gateway's own words.
    why="$(python3 - <<'PY' 2>/dev/null
import json
for path in ("/tmp/free-llm-an.json", "/tmp/free-llm-oa.json"):
    try:
        data = json.load(open(path, encoding="utf-8"))
    except Exception:
        continue
    message = ((data.get("error") or {}).get("message") if isinstance(data, dict) else None)
    if message:
        print(str(message)[:180])
        break
PY
)"
    [ -n "$why" ] && note "the gateway said: $why"
    note "a spent daily allowance and a lane with no deployment both look like this, and neither is a"
    note "broken install: model-guard --dry-run measures the lanes, provider-audit checks the providers."
fi

# ---------------------------------------------------------------- 8. a key for a workstation
step "the watchdogs"
# Installed above, started here: a timer that fires into a proxy which is not up yet writes an alarming
# journal entry for nothing. The gateway answered a moment ago, so now they can run.
# Which units: the manifest's `yes` rows. A unit it marks `no` (measured-rating, ollama-watchdog) is laid down
# and left off; `systemctl enable --now <unit>` turns it on.
started=0
for unit in $(units_enabled yes); do
    if systemctl enable --now "$unit" >/dev/null 2>&1; then
        started=$((started + 1))
    else
        note "[!!] $unit could not be enabled"
    fi
done
note "$started timers and services enabled"
systemctl list-timers --no-pager 2>/dev/null | sed -n '2,4p' | sed 's/^/   /'

step "a key for your agents"
if [ "$WITH_DB" != "1" ]; then
    # Virtual keys are rows in LiteLLM's database. Without it there is one key - the master key - and it
    # opens everything, which is why it must not travel to a laptop.
    note "no spend-log database, so there are no per-agent keys yet."
    note "the master key in $ETC/.env works from this host; run install.sh --with-db to get keys you can"
    note "hand out (free lanes only, its own ceiling, revocable)."
elif [ -x "$PREFIX/bin/workstation-key" ]; then
    # The proxy was started before the database existed on a first `--with-db` run, so it holds no Prisma
    # connection and every key call answers "Database not connected". One restart, then wait for it.
    systemctl restart litellm >/dev/null 2>&1 || true
    for _ in $(seq 1 40); do
        sleep 3
        [ "$(curl -s -o /dev/null -w '%{http_code}' -m 5 http://127.0.0.1:4000/health/readiness)" = "200" ] \
            && break
    done
    "$PREFIX/bin/workstation-key" 2>&1 | sed 's/^/   /'
else
    note "workstation-key is not in the tree; use the master key only on this host"
fi

cat <<DONE

== done

   endpoint      http://$(hostname -I 2>/dev/null | awk '{print $1}'):4000
   policy        $ETC/providers.yaml
   keys          $ETC/.env  (0600, and the master key never leaves this host)
   timers        systemctl list-timers 'model-*'

   From an agent:

     export ANTHROPIC_BASE_URL=http://$(hostname -I 2>/dev/null | awk '{print $1}'):4000
     export ANTHROPIC_AUTH_TOKEN=<the workstation key above>
     export ANTHROPIC_MODEL=lane
     claude

   Add more providers:  provider-audit        what is configured and whether it answers
                        provider-discover --all   what each one serves

DONE
