# Upgrading LiteLLM, and moving the pin

`litellm/litellm-upgrade` (installed as `/usr/local/bin/litellm-upgrade`) is the one tool that changes which LiteLLM a
gateway runs. It runs on the gateway host, as root, and talks only to the local proxy, its Postgres, systemd, `uv` and
(read-only) PyPI. Every command that changes something takes `--dry-run`, which runs the read-only half and prints the plan.

The core pins one LiteLLM: `release.toml`, table `[third_party.litellm]` (the version in `spec`, the extra packages in
`with`, the Python, and `lock`: `litellm/litellm.lock`, every package of the environment with its sha256). `install.sh`
installs a new gateway from it, and `litellm-upgrade upgrade` moves an installed one to it. The pin has one writer: a commit
of `release.toml` with a new lock made by `litellm-upgrade freeze-lock`. Nothing edits it by hand or on a host.

| command | what it does |
|---|---|
| `litellm-upgrade status [--json] [--no-refresh] [--notify]` | read-only: installed and running version, the pin, whether the live environment equals the pin's lock, the latest settled release, security advisories against the installed version (with their severity), the migration ledger, locally patched files. `--notify` tells the notice hook (`FREE_LLM_NOTIFY`) about an advisory, once per advisory set and installed version |
| `litellm-upgrade freeze-lock FILE` | writes the full lock of the live environment to FILE: `uv pip freeze` of the tool environment, plus every file PyPI lists for each package (sha256) that installs on that Python, linux x86_64. Read-only on the gateway |
| `litellm-upgrade upgrade [VERSION] [--dry-run] [--post-install CMD]` | the upgrade (below) |
| `litellm-upgrade schema-switch [--dry-run]` | `DISABLE_SCHEMA_UPDATE=true` in `/etc/litellm/.env` (`install.sh` already writes it; this is for a gateway installed before that), no restart |
| `litellm-upgrade baseline [--dry-run]` | a database that has no `_prisma_migrations` ledger (its schema was pushed) gets the ledger it has earned: a shadow database is built from the installed migrations and diffed against the live schema; only a set of migrations that reproduces it exactly is recorded as applied, and it refuses (with the diff saved) when none does |
| `litellm-upgrade migrate-only [--dry-run]` | applies exactly the migrations the baseline left pending, with the installed version, without a reinstall or a restart |

## The upgrade

```
litellm-upgrade status
litellm-upgrade upgrade --dry-run --post-install "litellm-local-fixes --tool-dir {tool}"
litellm-upgrade upgrade           --post-install "litellm-local-fixes --tool-dir {tool}"
```

It refuses, before anything changes, a version that is not the pin (`--off-pin --why "..."` installs another one and records the
reason in `litellm-upgrade.jsonl` under `LITELLM_UPGRADE_STATE`), a version that is not a final release on PyPI, a downgrade,
failed migrations in the ledger, a gateway without `DISABLE_SCHEMA_UPDATE=true`, and a LiteLLM whose files differ from their
wheel's RECORD (a local fix that `uv tool install --force` would silently drop) unless `--post-install` puts them back or
`--drop-local-patches` says to lose them. Then, in order:

1. stage the version in a scratch directory (no downtime; warms the cache and lists the migrations it brings);
2. wait, bounded by `--wait`, for the gateway to have nothing in flight, and hold `litellm-reload`'s lock so no guard restarts the proxy under the upgrade;
3. back up to `LITELLM_UPGRADE_BACKUPS` (default `/var/backups/litellm-upgrade/litellm-<stamp>`): `pg_dump -Fc`, `config.yaml`, `.env`, `providers.yaml` and the tool environment as hard links (the three newest are kept);
4. install in place: the pin's own version from its lock, then the lock's hashes (`--require-hashes`) and a check that the environment equals the lock; any other version from the spec alone;
5. run each `--post-install` command (`{tool}` is the tool directory), `prisma generate`, `prisma migrate deploy`;
6. restart and wait (`--boot-wait`) for `/health/readiness` to come up as the target version;
7. verify: readiness and database, a key written and deleted through Prisma, every configured hook loaded and no patch FAILED, optionally a real completion (`--probe-model ALIAS`) and `llm-verify` (no alias that answered before may fail now).

Any failure after the backup stops the proxy, puts back the environment, the database (when a migration ran) and the config files,
runs the `--post-install` commands again, starts the proxy, verifies it, and tells the notice hook. Exit codes: 0 done, 1 failed and
rolled back, 2 refused before anything changed, 3 a `--dry-run` found something a real run would refuse.

## Moving the pin

On a gateway that already runs the version to pin (an `--off-pin` upgrade, or a staging gateway):

```
litellm-upgrade freeze-lock litellm/litellm.lock
# edit `spec` (and `with`, `python`, `migrations`) of [third_party.litellm] in release.toml, review the lock's diff, commit both
```

`status` names the smallest release that closes an advisory against the installed version (it skips the settle rule, by default 7
days, for that; `LITELLM_SETTLE_DAYS`) and prints the command that moves there.

## Restoring a gateway

A gateway lost and rebuilt from a backup must not be "installed" the ordinary way: that generates a master key, asks the providers
what they serve and plans `config.yaml`, and each of those overwrites a file the backup holds. `install.sh --rebuild` does the
first half only:

```bash
# 1. put the saved /etc/litellm/.env back first: the database role is created with the password of its DATABASE_URL
sudo bash install.sh --rebuild
```

It installs LiteLLM from the pin and its lock (the packages, `litellm-local-fixes`, the Prisma pin), lays the files and units,
creates the database `litellm` with the role from the restored `.env`, runs `prisma migrate deploy` on it, writes
`DISABLE_SCHEMA_UPDATE=true`, and **stops**: no master key is made, no provider is asked, no catalogue, plan or routes are built,
and nothing is enabled or started (only the database server). A failed migration stops it with an error and leaves `.env` as it was.
Then restore the rest of the saved state (`/etc/litellm`, the state directories), load the database dump, `systemctl enable --now
litellm`, wait for `/health/readiness`, and enable the timers (the units `install/manifest.tsv` marks `yes`). `--rebuild` works
with `--destdir` (the files are laid and it stops) and `--dry-run` (it changes nothing and says what a real run adds); it cannot be
combined with `--no-db`.

**The release.** A backup was written by one LiteLLM release, and its database may be ahead of the pin. `LITELLM_VERSION=X` names
that release. When `X` is the pin it is the ordinary locked install. When it is not, there is no lock for it, so the installer
refuses until the flag says it is meant:

```bash
sudo LITELLM_VERSION=1.99.0 bash install.sh --rebuild --off-pin
```

`--off-pin` installs `litellm[proxy]==X` from its spec alone, with the pin's `with` packages (Prisma) and Python: its dependencies
are the day's newest and are not hash-checked, the installer says so, and `litellm-local-fixes` that do not apply to that release
are a warning, not a stop. `litellm-upgrade upgrade` then moves the gateway to the pin with its lock when the time comes (its own `--off-pin --why` is how it
is moved the other way, with a record). `--off-pin` without `LITELLM_VERSION` is refused, and so is a value that is not a release number.
When LiteLLM is already installed it is left as it is and `LITELLM_VERSION` is reported as not applied.

## Settings

Read as every gateway tool reads them (the environment, then `/etc/litellm/hooks.env`, then the default; an empty value is unset):

| setting | default | meaning |
|---|---|---|
| `FREE_LLM_ETC` | `/etc/litellm` | where `.env` (`DATABASE_URL`, `LITELLM_MASTER_KEY`) and `config.yaml` are |
| `LITELLM_TOOL_DIR` | `$UV_TOOL_DIR/litellm`, else `~/.local/share/uv/tools/litellm` | the uv tool environment of litellm |
| `LITELLM_UNIT` | `litellm` | the systemd unit |
| `LITELLM_URL` | `http://127.0.0.1:4000` | the proxy |
| `LITELLM_UPGRADE_BACKUPS` | `/var/backups/litellm-upgrade` | backups, dumps, baseline records |
| `LITELLM_UPGRADE_STATE` | `/var/lib/free-llm` | the history file and the advisory-notice state |
| `FREE_LLM_LITELLM_LOCK` | `/run/litellm-reload.lock` | `litellm-reload`'s lock, held during an upgrade |
| `FREE_LLM_RELEASE_TOML` | the checkout's, else `/usr/local/lib/free-llm/release.toml` | the file holding the pin |
| `LITELLM_SETTLE_DAYS` | `7` | a release younger than this is not offered unless it closes an advisory |

Secrets (the database password, the master key) are read where they live and never printed or put on a command line.
