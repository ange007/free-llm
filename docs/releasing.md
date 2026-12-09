# Releasing

For maintainers. `tools/release` is the core's own tag-cutting tool; it is not installed on a gateway host. The
logic is in `tools/releasecut.py` (the refusals of `cut`) and `lib/release.py` (semver, `release.toml`, tag
checks); `tools/release` only reads the command line and the machine's facts. Branches and how a release reaches
`main` are in [CONTRIBUTING.md](../CONTRIBUTING.md#branches).

## Commands

```
tools/release describe [<rev>]                      0.4.0, or 0.4.0+5.g1a2b3c4d when <rev> is past its tag; on a tag also its private tag and public export commit
tools/release mark-green                            record that the full suite is green for this tree (what `cut` reads)
tools/release cut --candidate [patch|minor|major]   tag a clean, suite-green tree (--dry-run: every check, no change)
tools/release withdraw vX.Y.Z                       a candidate that failed: never offered, its number skipped
tools/release publish vX.Y.Z                        offer a verified tag to the mirror; publish a squashed export to RELEASE_UPSTREAM (when set)
```

## Environment

| variable | meaning |
|---|---|
| `FREE_LLM_RELEASE_MIRROR` | the remote tags go to (default `origin`) |
| `RELEASE_UPSTREAM` | the public remote for `publish`; unset or empty publishes to the mirror only |

Release tags are annotated, not signed. The trust is the one most open-source projects and container images have:
whoever can write to the private origin and to the GitHub repository can publish a release. A user checks a
release by its commit id on the public line (`main` of the GitHub repository), not by a signature.

`cut` refuses a dirty or suite-unproven tree, a failing `install.sh --dry-run`, an engine the previous tag cannot
read, and a `release.toml` `contract` that is not the level [contract.md](contract.md) section 0 states.

## Publishing a tag

`tools/release publish vX.Y.Z` freezes one tag object before checking it: the tag's object ID is read
once, and that object is what is checked, pushed to the mirror, and read for the commit it names. A tag that
moves on this machine mid-run cannot change what is published. Both endpoints are resolved once, before anything
is written, and each push and each `gh` call is bound to the one endpoint that was resolved: a push URL changed
after the mirror accepted cannot redirect the upstream push, and `gh` is asked about the repository that was
validated. Publication is atomic per endpoint, so the mirror must have exactly one push URL and support atomic
pushes; a destination git cannot bind to a single endpoint (several push URLs, a URL a configured
`insteadOf`/`pushInsteadOf` would rewrite, or a URL git cannot carry on a command line) is refused before
writing, not guessed. `RELEASE_UPSTREAM` follows the same rule: unset or empty publishes to the mirror only, and
otherwise it must be a GitHub.com HTTPS or Git SSH URL or a remote with exactly one GitHub.com push URL.

The mirror is private and receives the tag with its full history. The upstream is public and never does:
it receives the export described next, and the tool checks its tag object through GitHub before accepting or
creating a release with the export tag's message as its notes.

Exit `0` means all requested steps succeeded, `1` means a step failed, and `2` means publication was refused
before writing. If a later step fails, earlier steps stay published. Fix the reported problem and rerun with
the same tag and destinations. A matching tag and an existing published GitHub release can be reused; a
conflicting tag is never overwritten, and a draft or prerelease requires operator review.

## The public export

The public remote must never carry the private history, so `publish` builds an export instead of pushing the
tag. It is made from the tag's own objects (`ls-tree`, a temporary index, `write-tree`, `commit-tree`), never
from a checkout, so every blob, line ending included, is byte-identical to the tag's.

1. **Tree.** The tag's tree minus the `[public] exclude` globs of `release.toml` (the task-record directory is
   excluded; `*` stays inside one path segment, `**` crosses segments, `[S]` is a character class).
2. **Scan.** Every path and text file of that tree is matched against the `[public.refuse]` patterns (the ones of
   `tests/private-refs.sh`), plus the maintainer's local patterns (below). A match refuses the publication before
   anything is pushed, the mirror included. A tracked pattern spells one character as a class (`[y]`) so that
   `release.toml` does not match itself.
3. **Commit.** One commit per release on the local line `refs/public/main`, its parent the previous export (the
   first release has none). Author, committer and tagger are `[public] author` at a UTC timestamp; the message
   is `free-llm vX.Y.Z` and the version's CHANGELOG section. No private commit is reachable from it.
4. **Tag.** An annotated tag `vX.Y.Z` on the export commit, written to the object store only and kept as
   `refs/public/tags/vX.Y.Z`. The private tag of the same name is untouched.
5. **Push.** Only the export commit as `main` (fast-forward only) and the export tag, in one atomic push. No
   `future`, `refs/rig/*` or private tag is ever named.

Publishing the same version again finds the recorded export and creates no second one (its tree must still equal
the tag's tree minus the excludes, or it is refused). A version older than the last exported one is refused: the
public line only moves forward. A push that failed is retried with the export already made.

The export refs live only in the private repository. After losing them, restore the line from the public remote:
`git fetch <upstream> main:refs/public/main 'refs/tags/*:refs/public/tags/*'`.

### The local patterns file

Patterns that would themselves reveal a private name (a private project, a path on one machine) cannot be
tracked: they would be the leak. They live in `.private-patterns` at the top of the main checkout (in `.gitignore`;
found from a linked worktree too) or in `$FREE_LLM_PRIVATE_PATTERNS`, one `name<TAB>regex` per line (extended regex;
blank lines and `#` lines are skipped). The file is optional. `tools/release publish` merges it with the tracked
`[public.refuse]` patterns; without it the export is scanned with the generic patterns only and publish says so.
A malformed file refuses publish. `bash tests/private-refs.sh`
merges it the same way when it exists; in CI there is no such file and it runs the generic patterns only, and
says so in its first line.

`tools/release describe v0.4.0` prints the version, the private tag and its commit, and the public export commit
(or `none`).

Before the first public release the owner sets, in `release.toml`, `[public] author` to the real public identity
(it ships as a placeholder with an `example.invalid` address, and `publish` refuses while it is one), and in the
environment `RELEASE_UPSTREAM`.

## Withdrawing

`tools/release withdraw` reconciles the mirror's publication state before recording a withdrawal: a tag
published on the mirror is refused even when the local marker is missing, and a mirror that cannot be checked
stops the withdrawal. A withdrawal recorded locally but not yet on the mirror is finished by rerunning it with
the same mirror; a conflicting marker on the mirror is never rewritten.

## Releases on GitHub

A release on GitHub is a tag `vX.Y.Z` pushed to `main`; `.github/workflows/release.yml` does the rest. This is the public
path; the commands above stay as they are until the old tool is retired.

1. Make sure `main` holds the release commit, that `version` in `release.toml` is `X.Y.Z`, and that `CHANGELOG.md` has a
   `## X.Y.Z (date)` section.
2. Push the tag: `git tag vX.Y.Z <commit> && git push origin vX.Y.Z`. The tag must equal `version` and point at a commit on
   `main`; the workflow refuses otherwise.
3. The workflow runs the same checks as `checks.yml`, then `git archive`s `free-llm-X.Y.Z.tar.gz`, writes `SHA256SUMS`,
   attests both with `actions/attest-build-provenance`, and creates the GitHub Release with the CHANGELOG section as its
   notes and both files attached. A version with a `-` suffix is marked a prerelease.

There is no signing key and tags are not signed: trust is write access to the repository plus the attestation. A user checks
a download with `sha256sum -c SHA256SUMS` and `gh attestation verify free-llm-X.Y.Z.tar.gz --repo ange007/free-llm`. A release
that failed is fixed by a new patch version; a published tag is not moved.
