# Security

## Reporting a vulnerability

Report privately through GitHub Security Advisories: on the repository's **Security** tab choose **Report a
vulnerability**. Do not open a public issue or pull request for it, and do not put live keys or addresses in the
report; the *shape* of the problem and the steps to reproduce are enough. Response time is best effort; there is
no service-level promise. A confirmed problem is fixed in a new release and credited in the advisory unless you
prefer otherwise.

## Supported versions

Only the latest release (the newest `vX.Y.Z` tag on `main`) receives security fixes. Upgrade before reporting
something that an older release shows.

## What is in scope

* **The gateway's hooks and callbacks** (`litellm/*.py` loaded by the proxy): anything that lets a request bypass
  a gate (`quota_gate`, the key and lane checks), leak another caller's data, or run code it should not.
* **Key handling:** a master key, a virtual key or a provider key that is printed, logged, committed, written with
  a loose mode, or sent to a place other than its provider; a virtual key that reaches a model outside its list.
* **The installer and the units** (`install.sh`, `install/`, `systemd/`): a file laid down with the wrong owner or
  mode, a path an unprivileged user can replace, or a command that executes untrusted input as root.
* **The release artefacts:** a source archive or checksum file that does not match the tagged tree.

Out of scope: a public provider's own behaviour (what it logs or trains on), a host that exposes the gateway
port without the protections described below, and a model's wrong answer (that is data, not a vulnerability).

## What this gateway assumes

**The master key never leaves the gateway host.** It opens every route, including the paid ones, and has no
ceiling. It lives in `/etc/litellm/.env` at mode `0600` and `install.sh` generates it there. Anything that
travels — a laptop, a CI job, another machine — gets a virtual key from `workstation-key` instead: the free
lanes only, its own rate limit, its own budget, revocable. A key naming a model outside its list gets `403`.

**A paid provider arrives switched off.** Everything in the `paid:` map of the policy starts `false`. The
one mistake in that file which arrives as an invoice is a paid provider *absent* from the map, because an
absent provider is treated as free capacity — `provider-audit` checks for exactly that.

**A public provider sees your prompts.** That includes whatever a coding agent read on your disk before
sending it. Which providers are allowed is a policy decision in `providers.yaml`, and a model that trains on
submitted data can be denied there by name.

**No key is ever printed.** The tools report a key's *presence*, its variable name and its length. If you
find one printing a value, that is a bug worth reporting under the heading above.

**Releases are verifiable, not signed.** Tags carry no signature and there is no private signing key. Trust is
write access to the GitHub repository, as in most open-source projects, plus a build-provenance attestation: each
release's source archive is built by a GitHub Actions workflow, listed in `SHA256SUMS`, and attested. Check a
download with `sha256sum -c SHA256SUMS` and `gh attestation verify free-llm-<version>.tar.gz --repo ange007/free-llm`.

## Known weaker spots

- **The gateway binds `0.0.0.0:4000` by default**, because the point of it is to answer a workstation.
  There is no TLS and no authentication beyond the key. Put it on a private network, or behind something
  that terminates TLS, before it faces anything else. The address is fixed in `systemd/litellm.service`
  (`--host 0.0.0.0`); there is no setting for it. To narrow it, override `ExecStart` in a drop-in
  (`systemctl edit litellm`) and restart; the first, empty `ExecStart=` clears the shipped line:

  ```
  [Service]
  ExecStart=
  ExecStart=/usr/bin/env ${LITELLM_BIN} --config /etc/litellm/config.running.yaml --port 4000 --host 127.0.0.1
  ```

  Or leave the bind alone and close the port with a firewall except for the hosts that need it. Check the
  unit's current `ExecStart` first (`systemctl cat litellm`): a release may change it.
- **The spend log is a Postgres database with a generated password in `/etc/litellm/.env`.** If that file
  is readable, so is the database and so is the master key. `install.sh` sets `0600`; nothing re-checks it
  afterwards.
- **`/etc/litellm` is a git repository** once `litellm-snapshot` has run, so its history holds every
  version of the policy and the config. It does not hold `.env`, but treat the directory as secret.
- **The watchdogs edit the policy while running as root.** They mark every change (`# auto: model-guard`),
  date it and keep the value they started from — but a bug there is a bug with root and a live routing
  table. `--dry-run` exists on the ones that change things, and it is the right first move.
- **`FREE_LLM_NOTIFY` is executed.** Whatever you name there runs as root with the message as its argument.
  Point it at a script you wrote.
