"""The logic behind tools/release: `cut --candidate` and its refusals, `withdraw`, `publish`, `describe`, `mark-green`.

Every check is a small function that answers a list of reasons (empty = pass); `cut` runs them all and refuses on any one. What a check needs
from the machine comes through `Ctx`: a git callable and a `run` for other programs (`install.sh --dry-run`, gh). A test hands a `Ctx` with a real throwaway repository and a stub `run`; nothing here talks to a host unless `run` does.

The core has no plan tool and no migrations, so two checks are the core's own: the install dry run (`install.sh --dry-run`
refuses a retired path it may not touch) and the contract level (`release.toml` `contract` equals the number `docs/contract.md` section 0 states).
"""
import datetime
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

HERE = os.path.dirname(os.path.realpath(__file__))
PRODUCT = "free-llm"
UNRELEASED = "## Unreleased"
PRIVATE_PATTERNS = ".private-patterns"                # optional, in .gitignore: `name<TAB>regex` lines naming private projects and paths
GREEN_FILE = "free-llm-suite-green"                 # in the git dir: one `tree <sha> <date>` line per full-suite-green tree
LEVEL = re.compile(r"^One number names the whole contract: \*\*level (\d+)\*\*", re.M)


def load_lib(root):
    """The shared release library: `lib/release.py` of the checkout being cut (API 1)."""
    path = os.path.join(root, "lib", "release.py")
    if os.path.isfile(path):
        spec = importlib.util.spec_from_file_location("release_lib", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        if getattr(mod, "API", None) == 1:
            return mod
    raise SystemExit("release: no release library (lib/release.py, API 1)")


def run_program(argv, cwd=None, input=None):
    """(returncode, merged output) of a program; a missing one is rc 127."""
    try:
        p = subprocess.run(argv, cwd=cwd, input=input, stdin=None if input is not None else subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as exc:
        return 127, str(exc)
    return p.returncode, p.stdout.decode("utf-8", "replace")


class Ctx:
    """What the machine says: the repository, the library, how to run a program, the mirror."""

    def __init__(self, root, lib, git=None, run=run_program, remote="origin", upstream="", today=None, env=None, patterns=None):
        self.root, self.lib, self.run, self.env = str(root), lib, run, env
        self.git = git or lib.run_git(root, env)
        self.remote, self.upstream = remote, upstream
        # the maintainer's own scan patterns (names of private projects and paths): optional, ignored by git, so never in the export
        self.patterns = patterns or os.environ.get("FREE_LLM_PRIVATE_PATTERNS") or self._main_checkout_file(PRIVATE_PATTERNS)
        self.notes = []                                            # what publish says on its way without refusing
        self.today = today or datetime.date.today().isoformat()

    def read(self, rev, path):
        rc, out = self.git("show", "%s:%s" % (rev, path))
        return out if rc == 0 else None

    def gitdir_file(self, name):
        return os.path.join(self.root, self.git("rev-parse", "--git-path", name)[1].strip())

    def _main_checkout_file(self, name):
        """`name` at the top of the main checkout, also when run from a linked worktree (an ignored file is not in a worktree)."""
        common = self.git("rev-parse", "--path-format=absolute", "--git-common-dir")[1].strip()
        return os.path.join(os.path.dirname(common) if common else self.root, name)


# ---- the checks of `cut`, each -> [reasons] ------------------------------------------------------------------------------------------

def check_tree(ctx):
    """1. The tree is clean and the operator's last full suite is green for this very tree (`mark-green` records it)."""
    bad = []
    if ctx.git("status", "--porcelain")[1].strip():
        bad.append("the tree is not clean: commit or stash first")
    tree = ctx.git("rev-parse", "HEAD^{tree}")[1].strip()
    try:
        with open(ctx.gitdir_file(GREEN_FILE), encoding="utf-8") as fh:
            green = {line.split()[1] for line in fh if line.startswith("tree ") and len(line.split()) > 1}
    except OSError:
        green = set()
    if tree not in green:
        bad.append("no green full suite is recorded for tree %s: run every tests/ script, then `tools/release mark-green`" % tree[:12])
    return bad


def check_install(ctx):
    """2. `install.sh --dry-run` of the committed tree passes: no retired row names a path the installer may not touch."""
    rc, out = ctx.run(["bash", os.path.join(ctx.root, "install.sh"), "--dry-run"], cwd=ctx.root)
    if rc == 0:
        return []
    refused = [line.strip() for line in out.splitlines() if "refused" in line]
    return ["install.sh --dry-run refused: " + (refused[0] if refused else out.strip()[-200:])] + refused[1:3]


def contract_level(text):
    """The number `docs/contract.md` section 0 states (`**level N**`), or None."""
    found = LEVEL.search(text or "")
    return int(found.group(1)) if found else None


def check_contract(ctx, manifest):
    """3. `release.toml contract` equals the level docs/contract.md section 0 states."""
    level = contract_level(ctx.read("HEAD", "docs/contract.md"))
    if level is None:
        return ["docs/contract.md has no `## 0. The contract level` with `**level N**`"]
    if level != manifest["contract"]:
        return ["contract mismatch: release.toml says level %s, docs/contract.md section 0 says level %s" % (manifest["contract"], level)]
    return []


def check_engine(manifest, previous):
    """4. `engine.writes` is among the previous tag's `engine.reads`; a changed contract level is a MAJOR release (kind is checked by the caller)."""
    if previous is not None and manifest["engine"]["writes"] not in previous["engine"]["reads"]:
        return ["engine: this release writes engine %s, the previous tag reads %s" % (manifest["engine"]["writes"], previous["engine"]["reads"])]
    return []


def roll_changelog(text, version, today):
    """CHANGELOG.md text -> (new text, notes): the body of `## Unreleased` moves under `## <version> (<date>)`. (None, "") when there is none."""
    found = re.search(r"^## Unreleased[ \t]*\n(.*?)(?=^## |\Z)", text or "", re.M | re.S)
    if not found or not found.group(1).strip():
        return None, ""
    notes = found.group(1).strip() + "\n"
    new = text[:found.start()] + "%s\n\n## %s (%s)\n\n%s\n" % (UNRELEASED, version, today, notes) + text[found.end():]
    return new, notes


# ---- cut ------------------------------------------------------------------------------------------------------------------------------

def facts(ctx):
    """What `cut` reads about the repository: manifest, tags, previous tag and its manifest. -> (dict, []) or (None, [reason])."""
    lib = ctx.lib
    try:
        with open(os.path.join(ctx.root, "release.toml"), encoding="utf-8") as fh:
            manifest = lib.load_manifest(fh.read(), PRODUCT)
    except OSError:
        return None, ["there is no release.toml at the repository root"]
    except lib.ReleaseError as exc:
        return None, ["release.toml: " + p for p in exc.problems]
    tags = lib.tag_commits(ctx.git)
    gone = lib.withdrawn_tags(ctx.git)
    prev = lib.latest([t for t in tags if t not in gone])
    prev_text = ctx.read(tags[prev], "release.toml") if prev else None
    try:
        prev_manifest = lib.load_manifest(prev_text, PRODUCT) if prev_text else None
    except lib.ReleaseError:
        prev_manifest = None
    return {"manifest": manifest, "tags": tags, "withdrawn": gone, "previous": prev, "previous_manifest": prev_manifest}, []


def cut(ctx, kind, dry_run=False):
    """`tools/release cut --candidate <kind>` -> (exit code, [lines]). 0 = the tag was cut (or, dry run, would be); 2 = refused, nothing changed."""
    lib = ctx.lib
    got, bad = facts(ctx)
    if got is None:
        return 2, ["REFUSED"] + ["  " + b for b in bad]
    manifest = got["manifest"]
    bad += check_tree(ctx)
    bad += check_install(ctx) + check_contract(ctx, manifest) + check_engine(manifest, got["previous_manifest"])
    if got["previous_manifest"] and got["previous_manifest"]["contract"] != manifest["contract"] and kind != "major":
        bad.append("the contract level moved from %s to %s: that is a MAJOR release" % (got["previous_manifest"]["contract"], manifest["contract"]))
    version = ".".join(str(n) for n in lib.next_version(kind, list(got["tags"]), got["withdrawn"]))
    tag = "v" + version
    new_log, notes = roll_changelog(ctx.read("HEAD", "CHANGELOG.md"), version, ctx.today)
    if new_log is None:
        bad.append("CHANGELOG.md has no `%s` section with text: the tag's message is the notes" % UNRELEASED)
    if bad:
        return 2, ["REFUSED %s - nothing was changed:" % tag] + ["  - " + b.replace("\n", "\n    ") for b in bad]
    sha = ctx.git("rev-parse", "HEAD")[1].strip()
    if dry_run:
        return 0, ["would cut %s (%s) on %s: every check passed" % (tag, kind, sha[:12])]
    return _tag_and_push(ctx, tag, version, new_log, notes)


def _tag_and_push(ctx, tag, version, new_log, notes):
    """Write release.toml and the CHANGELOG, commit `release <version>`, tag it (annotated, the notes as its message), check it, push the tag to the mirror ONLY."""
    lib, lines = ctx.lib, []
    path = os.path.join(ctx.root, "release.toml")
    with open(path, encoding="utf-8") as fh:
        text = lib.with_version(fh.read(), version)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    with open(os.path.join(ctx.root, "CHANGELOG.md"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(new_log)
    before = ctx.git("rev-parse", "HEAD")[1].strip()
    steps = (("add", "release.toml", "CHANGELOG.md"), ("commit", "-q", "-m", "release " + version),
             ("tag", "-a", tag, "-F", "-"))
    for i, step in enumerate(steps):
        rc, out = ctx.git(*step, input=notes) if i == 2 else ctx.git(*step)
        if rc != 0:
            ctx.git("tag", "-d", tag)
            ctx.git("reset", "-q", "--hard", before)
            return 1, ["FAILED at `git %s`: %s (the release commit is undone)" % (step[0] if i < 2 else "tag", out.strip()[-300:])]
    object_id = ctx.git("rev-parse", "--verify", "refs/tags/" + tag)[1].strip()
    verdict = verify_pinned_tag(ctx, tag, object_id)
    if not verdict["ok"]:
        ctx.git("tag", "-d", tag)
        ctx.git("reset", "-q", "--hard", before)
        return 1, ["FAILED: the tag is not a sound release tag (%s); the release commit is undone" % "; ".join(verdict["problems"])]
    lines.append("tagged %s at %s" % (tag, verdict["sha"][:12]))
    rc, out = ctx.git("push", ctx.remote, "%s:refs/tags/%s" % (object_id, tag))
    lines.append("pushed %s to %s (the mirror only)" % (tag, ctx.remote) if rc == 0 else "the tag is made here, but the push to %s FAILED: %s" % (ctx.remote, out.strip()[-200:]))
    return (0 if rc == 0 else 1), lines


# ---- withdraw, publish, trust, describe, mark-green ---------------------------------------------------------------------------------

def withdraw(ctx, tag):
    """A candidate that failed: `refs/rig/withdrawn/<tag>` on this clone and the mirror. Refused for a published tag or an unknown one."""
    lib = ctx.lib
    tags = lib.tag_commits(ctx.git)
    if tag not in tags:
        return 2, ["REFUSED: no tag %s here" % tag]
    if tag in lib.published_tags(ctx.git):
        return 2, ["REFUSED: %s is published: users may have it; cut a PATCH that fixes it instead" % tag]
    prefixes = rewrite_prefixes(ctx)
    if prefixes is None:
        return 1, ["FAILED reading the Git URL rewrites; the mirror cannot be named, so withdrawal is unsafe"]
    mirror = push_url(ctx, ctx.remote, prefixes)
    if mirror is None:
        return 2, ["REFUSED: the release mirror must be exactly one push URL this tool can bind: %s is not one." % ctx.remote]
    published = lib.PUBLISHED + tag
    # The mirror is the record of what users may already have: a publication recorded only there is still a publication.
    rc, out = at_endpoint(ctx, mirror, ("ls-remote", "--refs", "--exit-code"), published)
    if rc == 0:
        return 2, ["REFUSED: %s is published on the mirror: users may have it; cut a PATCH that fixes it instead" % tag]
    if rc != 2 or out.strip():
        return 1, ["FAILED checking publication on the mirror; withdrawal is unsafe: " + out.strip()[-400:]]

    withdrawn = lib.WITHDRAWN + tag
    rc, out = ctx.git("update-ref", withdrawn, tags[tag])
    if rc != 0:
        return 1, ["FAILED recording withdrawal locally: " + out.strip()[-400:]]
    rc, out = at_endpoint(ctx, mirror, PUSH, tags[tag] + ":" + withdrawn)
    if rc != 0:
        return 1, ["FAILED pushing withdrawal to the mirror: " + out.strip()[-400:],
                   "After resolving the error, rerun `tools/release withdraw %s` with the same mirror." % tag]
    return 0, ["withdrew %s: never offered, its number is skipped" % tag]


GITHUB_PUSH_URL = re.compile(
    r"(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)"
    r"([a-z0-9](?:[a-z0-9-]*[a-z0-9])?)/([a-z0-9_.-]+?)(?:\.git)?/?",
    re.I | re.ASCII,
)
PUSH = ("push", "--no-mirror", "--no-follow-tags")
ENDPOINT_PREFIX = "release-endpoint-"          # the alias a bound endpoint is reached through, never a configured name


def rewrite_prefixes(ctx):
    """The `url.<...>.insteadOf`/`pushInsteadOf` prefixes git applies to a URL on the command line, or None when git could not be asked."""
    rc, out = ctx.git("config", "--null", "--get-regexp", r"^url\..*\.(insteadof|pushinsteadof)$")
    if rc not in (0, 1):
        return None
    return [entry.partition("\n")[2] for entry in out.split("\0") if entry]


def push_url(ctx, destination, prefixes):
    """The one push URL of a destination, or None when there is not exactly one this tool can bind.
    A named remote answers `get-url --push --all`; anything else is used literally. More than one push URL, a URL a
    configured rewrite would redirect, and a URL git cannot carry on one command line are all a refusal, not a guess."""
    rc, out = ctx.git("remote", "get-url", "--push", "--all", "--", destination)
    if rc == 0:
        urls = out.splitlines()
        if len(urls) != 1 or not urls[0]:
            return None                      # no push URL, or several: which of them receives the tag is not provable
        url = urls[0]
    else:
        # `get-url` only answers for a remote name, so a literal endpoint must not be one git would rewrite.
        if not destination or destination.startswith("-") or destination.splitlines() != [destination]:
            return None
        if any(prefix and destination.startswith(prefix) for prefix in prefixes):
            return None
        url = destination
    if any(prefix and ENDPOINT_PREFIX.startswith(prefix) for prefix in prefixes):
        return None                          # a rewrite could hijack the alias this endpoint is reached through
    if "=" in url or any(character.isspace() for character in url):
        return None                          # git cannot carry it as `-c url.<url>.insteadOf=<alias>`
    return url


def at_endpoint(ctx, url, command, *refs):
    """Run `command` against one endpoint, bound by a one-hop Git URL rewrite (measured 2026-11-29 on git 2.43): the alias is
    rewritten to `url` and git does not rewrite the result again, so a rule configured after `url` was resolved cannot
    redirect this call."""
    alias = ENDPOINT_PREFIX + uuid.uuid4().hex
    return ctx.git("-c", "url.%s.insteadOf=%s" % (url, alias),
                   "-c", "url.%s.pushInsteadOf=%s" % (url, alias), *command, "--", alias, *refs)


def pinned_git(ctx, tag, object_id):
    """The git callable of this run with every read of the tag pointed at `object_id`, so what is verified and what is
    published are one object even if the local ref moves in between. An object that is not a sha is left unpinned: the
    reads then fail on their own."""
    ref = "refs/tags/" + tag
    if not ctx.lib.is_sha(object_id):
        return ctx.git

    def git(*args):
        pinned = tuple(object_id if arg in (ref, tag) else object_id + "^{commit}" if arg == ref + "^{commit}" else arg
                       for arg in args)
        return ctx.git(*pinned)

    return git


def verify_pinned_tag(ctx, tag, object_id):
    """`lib.verify_tag` on the pinned object: the shared gates, with the tag read as the object that will be published."""
    return ctx.lib.verify_tag(pinned_git(ctx, tag, object_id), tag, PRODUCT)


# ---- the public export ---------------------------------------------------------------------------------------------------------------

def plumb(ctx, *args, input=None, ident=None, index=None):
    """(returncode, stdout bytes, stderr text) of one git call in the repository. `ident` (name, email) is the author, committer and tagger;
    `index` a temporary index file. core.autocrlf is off: the export is built from objects and never touches a checkout or a line ending."""
    env = dict(ctx.env if ctx.env is not None else os.environ)
    if ident:
        for who in ("AUTHOR", "COMMITTER"):
            env["GIT_%s_NAME" % who], env["GIT_%s_EMAIL" % who] = ident
    if index:
        env["GIT_INDEX_FILE"] = index
    p = subprocess.run(["git", "-C", ctx.root, "-c", "core.autocrlf=false"] + list(args), input=input, env=env,
                       stdin=None if input is not None else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return p.returncode, p.stdout, p.stderr.decode("utf-8", "replace")


def public_tags(ctx):
    """{name: (tag object, commit)} of the annotated tags on the public export line."""
    rc, out = ctx.git("for-each-ref", "--format=%(refname) %(objectname) %(*objectname)", ctx.lib.PUBLIC_TAGS + "v*")
    found = {}
    for line in out.splitlines() if rc == 0 else []:
        parts = line.split()
        if len(parts) == 3:
            found[parts[0][len(ctx.lib.PUBLIC_TAGS):]] = (parts[1], parts[2])
    return found


def export_tree(ctx, commit, manifest):
    """The tag commit's tree minus the `[public] exclude` globs, written from the tag's own objects on a temporary index.
    -> (tree id or None, {path: blob id}, [problems])."""
    lib, public = ctx.lib, manifest.get("public") or {}
    rc, listing, err = plumb(ctx, "ls-tree", "-r", "-z", "--full-tree", commit)
    if rc != 0:
        return None, {}, ["could not list the tree of %s: %s" % (commit[:12], err.strip()[-200:])]
    entries, blobs = [], {}
    for raw in listing.split(b"\0"):
        if not raw:
            continue
        meta, _, path = raw.partition(b"\t")
        mode, kind, sha = meta.decode().split()
        path = path.decode("utf-8", "surrogateescape")
        if lib.is_excluded(path, public.get("exclude", [])):
            continue
        entries.append(b"%s %s\t%s\0" % (mode.encode(), sha.encode(), path.encode("utf-8", "surrogateescape")))
        if kind == "blob":
            blobs[path] = sha
    bad = []
    if not entries:
        return None, {}, ["the export tree is empty"]
    scratch = tempfile.mkdtemp(prefix="release-export-")
    try:
        index = os.path.join(scratch, "index")
        rc, _, err = plumb(ctx, "update-index", "-z", "--add", "--index-info", input=b"".join(entries), index=index)
        if rc != 0:
            return None, {}, ["could not stage the export tree: " + err.strip()[-200:]]
        rc, tree, err = plumb(ctx, "write-tree", index=index)
        if rc != 0:
            return None, {}, ["could not write the export tree: " + err.strip()[-200:]]
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return tree.decode().strip(), blobs, bad


def read_blobs(ctx, blobs):
    """{path: bytes} of blob ids, one `cat-file --batch` call."""
    ids = sorted(set(blobs.values()))
    rc, out, err = plumb(ctx, "cat-file", "--batch", input=b"".join(i.encode() + b"\n" for i in ids))
    if rc != 0:
        raise RuntimeError("cat-file --batch failed: " + err.strip()[-200:])
    data, pos = {}, 0
    while pos < len(out):
        end = out.index(b"\n", pos)
        sha, _, size = out[pos:end].decode().split()
        data[sha] = out[end + 1:end + 1 + int(size)]
        pos = end + 1 + int(size) + 1
    return {path: data[sha] for path, sha in blobs.items()}


def export_release(ctx, tag, commit):
    """Build, scan and record the public export of `tag` (tag commit `commit`) on the local public line, or find it again.
    Nothing is pushed here. -> (info {commit, tag_object, reused}, [problems]); a problem means nothing was recorded."""
    lib = ctx.lib
    rc, text = ctx.git("show", "%s:release.toml" % commit)
    try:
        manifest = lib.load_manifest(text, PRODUCT)
        ident = lib.public_author(manifest)
    except lib.ReleaseError as exc:
        return None, list(exc.problems)
    refuse = dict((manifest.get("public") or {}).get("refuse", {}))
    try:
        with open(ctx.patterns, encoding="utf-8") as fh:
            refuse.update(lib.load_private_patterns(fh.read()))
    except FileNotFoundError:
        ctx.notes.append("no local private-patterns file (%s): the export was scanned with the generic patterns only "
                         "(see docs/releasing.md)" % ctx.patterns)
    except OSError as exc:
        return None, ["the local private-patterns file %s cannot be read: %s" % (ctx.patterns, exc)]
    except lib.ReleaseError as exc:
        return None, ["the local private-patterns file %s: %s" % (ctx.patterns, p) for p in exc.problems]
    version = tag.lstrip("v")
    known = public_tags(ctx)
    last = lib.latest(list(known))
    if last and lib.parse_semver(tag) < lib.parse_semver(last):
        return None, ["%s is older than %s, the last public export: the public line only moves forward" % (tag, last)]
    rc, tip = ctx.git("rev-parse", "-q", "--verify", lib.PUBLIC_MAIN)
    tip = tip.strip() if rc == 0 else ""
    expected = known[last][1] if last else ""
    if tip != expected:
        return None, ["%s (%s) is not the commit of %s (%s): the public line is inconsistent; repair it before publishing"
                      % (lib.PUBLIC_MAIN, tip[:12] or "missing", last or "no export", expected[:12] or "none")]
    tree, blobs, bad = export_tree(ctx, commit, manifest)
    if bad:
        return None, bad
    leaks = lib.private_refs(read_blobs(ctx, blobs), refuse)
    if leaks:
        return None, ["the public export would carry a private reference: %s (%s)" % (path, name) for path, name in leaks[:10]]
    if tag in known:
        tag_object, existing = known[tag]
        if plumb(ctx, "rev-parse", existing + "^{tree}")[1].decode().strip() != tree:
            return None, ["%s was exported before from a different tree: its tree or the exclude list changed since" % tag]
        return {"commit": existing, "tag_object": tag_object, "reused": True}, []

    section = lib.changelog_section(ctx.read(commit, "CHANGELOG.md"), version)
    title = "%s v%s" % (manifest["product"], version)
    args = ["commit-tree", tree] + (["-p", tip] if tip else []) + ["-F", "-"]
    rc, out, err = plumb(ctx, *args, input=(title + "\n\n" + section if section else title + "\n").encode(), ident=ident)
    if rc != 0:
        return None, ["could not write the export commit: " + err.strip()[-200:]]
    new = out.decode().strip()
    tag_object, problem = write_tag_object(ctx, tag, new, ident, section or title + "\n")
    if problem:
        return None, [problem]
    # Only now is anything recorded: the line moves to the new commit (compare-and-set on the old tip) and the tag is kept beside it.
    rc, out = ctx.git("update-ref", lib.PUBLIC_MAIN, new, tip or "0" * 40)
    if rc != 0:
        return None, ["could not move %s: %s" % (lib.PUBLIC_MAIN, out.strip()[-200:])]
    rc, out = ctx.git("update-ref", lib.PUBLIC_TAGS + tag, tag_object, "0" * 40)
    if rc != 0:
        return None, ["could not record the public tag: " + out.strip()[-200:]]
    return {"commit": new, "tag_object": tag_object, "reused": False}, []


def write_tag_object(ctx, tag, commit, ident, message):
    """An annotated tag object `tag` on `commit`, written to the object store only (no ref in refs/tags: that name is the private tag's).
    The tagger is the public identity at a UTC timestamp, so neither the maintainer's name nor time zone reaches the public tag.
    -> (object id, "") or ("", problem)."""
    body = "object %s\ntype commit\ntag %s\ntagger %s <%s> %d +0000\n\n%s" % (commit, tag, ident[0], ident[1], int(time.time()), message)
    rc, out, err = plumb(ctx, "hash-object", "-t", "tag", "-w", "--stdin", input=body.encode())
    if rc != 0:
        return "", "could not write the public tag: " + err.strip()[-300:]
    return out.decode().strip(), ""


def publish(ctx, tag):
    """0 = all configured destinations succeeded; 1 = operational failure; 2 = refused before publishing."""
    lib = ctx.lib
    rc, out = ctx.git("rev-parse", "--verify", "refs/tags/" + tag)
    object_id = out.strip()
    if rc != 0 or not lib.is_sha(object_id):
        return 2, ["REFUSED to publish %s: could not resolve the tag object" % tag]
    verdict = verify_pinned_tag(ctx, tag, object_id)
    if not verdict["ok"]:
        return 2, ["REFUSED to publish %s:" % tag] + ["  - " + b for b in verdict["problems"]]

    repo, notes = None, None
    lines = []

    def failed(step, out):
        return 1, lines + ["FAILED %s: %s" % (step, out.strip()[-400:]),
                           "After resolving the error, rerun `tools/release publish %s` with the same destinations." % tag]

    # Every destination is named once, before anything is written, and each later step runs against what was named here.
    prefixes = rewrite_prefixes(ctx)
    if prefixes is None:
        return 1, ["FAILED reading the Git URL rewrites; no destination can be proven, so nothing was published"]
    mirror = push_url(ctx, ctx.remote, prefixes)
    if mirror is None:
        return 2, ["REFUSED: the release mirror must be exactly one push URL this tool can bind. %s is not one: a remote "
                   "with several push URLs, a URL a configured Git URL rewrite redirects, or a URL git cannot carry on a "
                   "command line." % ctx.remote]
    if ctx.upstream:
        upstream = push_url(ctx, ctx.upstream, prefixes)
        match = GITHUB_PUSH_URL.fullmatch(upstream) if upstream else None
        if not match or match[2] in (".", ".."):
            return 2, ["REFUSED: RELEASE_UPSTREAM must be a GitHub.com Git URL or a remote with exactly one GitHub.com push URL."]
        repo = "github.com/%s/%s" % match.groups()
        # The public remote gets an export, never the private history: build it (nothing is pushed) before any endpoint is written.
        export, problems = export_release(ctx, tag, verdict["sha"])
        if problems:
            return 2, ["REFUSED to publish %s to the upstream: nothing was pushed:" % tag] + ["  - " + b for b in problems]
        lines.extend(ctx.notes)
        rc, raw_tag = ctx.git("cat-file", "tag", export["tag_object"])
        _, separator, message = raw_tag.partition("\n\n")
        if rc != 0 or not separator:
            return 2, ["REFUSED to publish %s: could not read the notes of the public tag" % tag]
        notes = message

    tag_ref = "refs/tags/" + tag
    published_ref = lib.PUBLISHED + tag
    # Push the verified object as the publication marker; don't mark it locally until the mirror accepts both refs.
    tag_push = object_id + ":" + tag_ref
    rc, out = at_endpoint(ctx, mirror, PUSH + ("--atomic", "--force-with-lease=" + published_ref + ":"),
                          tag_push, verdict["sha"] + ":" + published_ref)
    if rc != 0:
        return failed("pushing to the mirror (%s)" % ctx.remote, out)
    lines.append("published %s on the mirror (%s; offered to updaters)" % (tag, ctx.remote))
    rc, out = ctx.git("update-ref", published_ref, verdict["sha"])
    if rc != 0:
        return failed("recording publication locally", out)
    if repo is None:
        return 0, lines + ["no upstream is set (RELEASE_UPSTREAM): nothing was pushed to GitHub"]

    # Only the export goes out: its commit as `main` (fast-forward only) and its annotated tag. Both are public objects; no private ref is named.
    object_id = export["tag_object"]
    rc, out = at_endpoint(ctx, upstream, PUSH + ("--atomic",), object_id + ":" + tag_ref, export["commit"] + ":" + lib.PUBLIC_BRANCH)
    if rc != 0:
        return failed("pushing the export to the upstream (%s)" % repo, out)
    lines.append("pushed the public export %s (%s) of %s to the upstream (%s)%s"
                 % (export["commit"][:12], "main", tag, repo, ", already recorded here" if export["reused"] else ""))

    # The repo GitHub reports the object in is the repo this tool just pushed to: no other repo can stand in for it.
    host, slug = repo.split("/", 1)
    rc, out = ctx.run(["gh", "api", "--hostname", host, "repos/%s/git/ref/tags/%s" % (slug, tag),
                       "--jq", ".object | select(.type == \"tag\") | .sha"], cwd=ctx.root)
    if rc != 0:
        return failed("checking the GitHub tag object in %s" % repo, out)
    if out.strip() != object_id:
        return failed("checking the GitHub tag object in %s" % repo,
                      "expected %s; found %s" % (object_id, out.strip() or "no annotated tag"))

    gh = ["gh", "release"]
    target = [tag, "--repo", repo]
    rc, out = ctx.run(gh + ["view"] + target + ["--json", "isDraft,isPrerelease"], cwd=ctx.root)
    if rc == 0:
        try:
            release = json.loads(out)
        except ValueError:
            return failed("reading the GitHub release state", out)
        if release == {"isDraft": False, "isPrerelease": False}:
            return 0, lines + ["GitHub release already exists in %s" % repo]
        return failed("checking the GitHub release in %s" % repo, "an existing release is a draft or prerelease; inspect it before retrying")
    if rc != 1 or out.strip() != "release not found":
        return failed("checking for an existing GitHub release in %s" % repo, out)

    rc, out = ctx.run(gh + ["create"] + target + ["--verify-tag", "--notes", notes], cwd=ctx.root)
    if rc != 0:
        return failed("creating the GitHub release in %s" % repo, out)
    return 0, lines + ["GitHub release created in %s" % repo]


def mark_green(ctx):
    """Record that the full suite is green for this tree. The tree must be clean: the record names HEAD's tree."""
    if ctx.git("status", "--porcelain")[1].strip():
        return 2, ["REFUSED: the tree is not clean; the record would name a tree that is not what was tested"]
    tree = ctx.git("rev-parse", "HEAD^{tree}")[1].strip()
    with open(ctx.gitdir_file(GREEN_FILE), "a", encoding="utf-8") as fh:
        fh.write("tree %s %s\n" % (tree, ctx.today))
    return 0, ["recorded: the full suite is green for tree %s" % tree[:12]]


def describe(ctx, rev="HEAD"):
    """The version of `rev`; and, for a rev that is exactly a release tag, the private tag and the public export commit made from it (if any)."""
    lines = [ctx.lib.describe(ctx.git, rev)]
    exported = public_tags(ctx)
    for tag in sorted([t for t in ctx.git("tag", "--points-at", rev + "^{commit}", "--list", "v[0-9]*")[1].split()
                        if ctx.lib.SEMVER.match(t[1:])], key=ctx.lib.parse_semver):
        lines.append("private tag %s -> %s" % (tag, ctx.git("rev-parse", "--short=12", rev + "^{commit}")[1].strip()))
        lines.append("public export %s -> %s" % (tag, exported[tag][1][:12]) if tag in exported else "public export %s: none" % tag)
    return 0, lines


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="release", description="Cut, withdraw and publish release tags of this repo.")
    ap.add_argument("--remote", default=os.environ.get("FREE_LLM_RELEASE_MIRROR", "origin"), help="the remote tags are pushed to (default origin)")
    sub = ap.add_subparsers(dest="verb", required=True)
    sub.add_parser("mark-green")
    d = sub.add_parser("describe")
    d.add_argument("rev", nargs="?", default="HEAD")
    c = sub.add_parser("cut")
    c.add_argument("--candidate", nargs="?", const="patch", choices=("patch", "minor", "major"), required=True)
    c.add_argument("--dry-run", action="store_true", help="run every check, change nothing")
    sub.add_parser("withdraw").add_argument("tag")
    sub.add_parser("publish").add_argument("tag")
    args = ap.parse_args(argv)
    root = subprocess.run(["git", "-C", HERE, "rev-parse", "--show-toplevel"], stdout=subprocess.PIPE, text=True).stdout.strip()
    ctx = Ctx(root, load_lib(root), remote=args.remote, upstream=os.environ.get("RELEASE_UPSTREAM", ""))
    code, lines = {"mark-green": lambda: mark_green(ctx), "describe": lambda: describe(ctx, getattr(args, "rev", "HEAD")),
                   "cut": lambda: cut(ctx, args.candidate, args.dry_run), "withdraw": lambda: withdraw(ctx, getattr(args, "tag", "")),
                   "publish": lambda: publish(ctx, getattr(args, "tag", ""))}[args.verb]()
    print("\n".join(lines))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
