"""The core's release library (lib/release.py): semver, `release.toml`, the version record, `describe`, tag verification.

The release process is docs/releasing.md. Stdlib only, no host path and no host name: another
release tool may load this file (for example to verify a tag of this repository); a test stubs the same interface.

Everything git is asked through one callable, `git(*args, input=None) -> (returncode, stdout text)`, so a test hands it a fake.
"""
import re
import subprocess
import tomllib

API = 1
HEX40 = re.compile(r"^[0-9a-f]{40}$")
SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
NAME = re.compile(r"^[a-z][a-z0-9-]{0,63}$")   # a product or a host role: the operator's own names, no fixed list
VERBS = ("enable", "disable", "restart", "recreate")
WITHDRAWN = "refs/rig/withdrawn/"          # a withdrawn candidate: never offered, its number skipped
PUBLISHED = "refs/rig/published/"          # a published release: what the updater may offer
PUBLIC_MAIN = "refs/public/main"           # the public export line, kept in the private repository only
PUBLIC_TAGS = "refs/public/tags/"          # the annotated tag of each export commit (the same name as the private tag)
PUBLIC_BRANCH = "refs/heads/main"          # where the export line lands on the public remote
PLACEHOLDER_DOMAIN = "example.invalid"     # an author with this e-mail domain is the shipped placeholder: nobody has set it yet
AUTHOR = re.compile(r"^([^<>\n]+?) <([^<>\s@]+@[^<>\s@]+)>$")


class ReleaseError(Exception):
    """A manifest or a version that breaks the schema; `problems` lists every reason."""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


# ---- semver -----------------------------------------------------------------------------------------------

def parse_semver(text):
    """'0.4.0' or 'v0.4.0' -> (0, 4, 0). ReleaseError when it is not MAJOR.MINOR.PATCH (no pre-release, no build: v1 has one channel)."""
    text = str(text)
    found = SEMVER.match(text[1:] if text.startswith("v") else text)
    if not found:
        raise ReleaseError(["%r is not MAJOR.MINOR.PATCH" % (text,)])
    return tuple(int(n) for n in found.groups())


def tag_of(version):
    return "v" + ".".join(str(n) for n in (parse_semver(version) if isinstance(version, str) else version))


def bump(version, kind):
    """The next version after `version` (a tuple) for kind patch|minor|major."""
    major, minor, patch = version
    if kind == "major":
        return (major + 1, 0, 0)
    if kind == "minor":
        return (major, minor + 1, 0)
    if kind == "patch":
        return (major, minor, patch + 1)
    raise ReleaseError(["unknown bump %r: patch, minor or major" % (kind,)])


def next_version(kind, tags, withdrawn=()):
    """The version a `cut --candidate <kind>` takes: the bump of the highest number there is, withdrawn ones included, so a failed candidate's
    number is skipped and never reused. `tags`/`withdrawn`: names like 'v0.3.2'. No number at all: 0.1.0 (the first release, design section 2)."""
    every = [parse_semver(t) for t in list(tags) + list(withdrawn)]
    return bump(max(every), kind) if every else (0, 1, 0)


def latest(tags):
    """The highest of `tags` (names), or None."""
    return max(tags, key=parse_semver) if tags else None


# ---- release.toml -----------------------------------------------------------------------------------------

def _is_name(value):
    return isinstance(value, str) and bool(NAME.match(value))


def load_manifest(text, product=None):
    """release.toml text -> dict, checked. product, version, contract (int >= 1), core (a tag name or ''), engine {writes:int, reads:[int]}
    containing writes, [[post]] entries (role + exactly one verb), side_effects [str]. ReleaseError names every problem."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ReleaseError(["release.toml does not parse: %s" % exc])
    bad = []
    if not _is_name(data.get("product")) or (product and data.get("product") != product):
        bad.append("product is %r, expected %s" % (data.get("product"), product or "a lowercase name"))
    try:
        parse_semver(data.get("version", ""))
    except ReleaseError as exc:
        bad.append("version: " + exc.problems[0])
    if not isinstance(data.get("contract"), int) or isinstance(data.get("contract"), bool) or data["contract"] < 1:
        bad.append("contract must be an integer level >= 1")
    core = data.get("core", "")
    if not isinstance(core, str) or (core and not SEMVER.match(core.lstrip("v"))):
        bad.append("core must be a tag name like v0.3.2, or empty")
    eng = data.get("engine")
    if not (isinstance(eng, dict) and isinstance(eng.get("writes"), int) and isinstance(eng.get("reads"), list)
            and all(isinstance(n, int) for n in eng["reads"]) and eng["writes"] in eng["reads"]):
        bad.append("engine must be { writes = N, reads = [..] } with writes among reads")
    for i, post in enumerate(data.get("post", [])):
        verbs = [v for v in VERBS if v in post]
        if not _is_name(post.get("role")) or len(verbs) != 1 or not isinstance(post[verbs[0]], str) or not post[verbs[0]]:
            bad.append("post[%d] needs role (a lowercase name) and exactly one of %s, each a name" % (i, "/".join(VERBS)))
    effects = data.get("side_effects", [])
    if not isinstance(effects, list) or not all(isinstance(s, str) for s in effects):
        bad.append("side_effects must be a list of names")
    if "public" in data:
        bad += public_problems(data["public"])
    if bad:
        raise ReleaseError(bad)
    return data


# ---- the public export ------------------------------------------------------------------------------------

def public_problems(public):
    """[problems] of the `[public]` table: exclude (list of globs), author ("Name <mail>"), refuse (table name -> regex)."""
    if not isinstance(public, dict):
        return ["[public] must be a table"]
    bad = []
    exclude = public.get("exclude", [])
    if not isinstance(exclude, list) or not all(isinstance(g, str) and g for g in exclude):
        bad.append("public.exclude must be a list of path globs")
    author = public.get("author", "")
    if not isinstance(author, str) or (author and not AUTHOR.match(author)):
        bad.append("public.author must look like `Name <mail@host>`")
    refuse = public.get("refuse", {})
    if not isinstance(refuse, dict) or not all(isinstance(r, str) for r in refuse.values()):
        bad.append("public.refuse must be a table of name = regex")
    else:
        for name, regex in refuse.items():
            try:
                re.compile(regex)
            except re.error as exc:
                bad.append("public.refuse.%s is not a regex: %s" % (name, exc))
    return bad


def public_author(manifest):
    """(name, email) the export commits and tags carry, or ReleaseError while `[public] author` is missing or still the placeholder."""
    found = AUTHOR.match((manifest.get("public") or {}).get("author", ""))
    if not found:
        raise ReleaseError(["release.toml [public] author is not set: a public export needs `Name <mail@host>`"])
    if found.group(2).lower().endswith("@" + PLACEHOLDER_DOMAIN):
        raise ReleaseError(["release.toml [public] author is still the placeholder (%s): set the real public identity first" % found.group(2)])
    return found.group(1), found.group(2)


def glob_regex(pattern):
    """A path glob -> regex: `*` and `?` stay inside one path segment, `**` crosses segments, `[abc]` is a class."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        elif pattern[i] == "[" and pattern.find("]", i + 2) > 0:
            end = pattern.find("]", i + 2)
            cls = pattern[i + 1:end]
            out, i = out + "[" + ("^" + cls[1:] if cls.startswith("!") else cls) + "]", end + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out + r"\Z")


def is_excluded(path, globs):
    return any(glob_regex(g).match(path) for g in globs)


SCAN_SKIP = ("private-refs.sh", "private-refs.baseline", ".gitignore", "checks.yml")      # what tests/private-refs.sh does not scan either


def private_refs(files, refuse):
    """[(path, name)] where a path or a text file's content matches a `[public.refuse]` pattern. `files`: {path: bytes}.
    Binary files (a NUL in the first 8 KB) are skipped by content, like `grep -I`."""
    rules = [(name, re.compile(regex, re.M)) for name, regex in refuse.items()]
    found = []
    for path, data in sorted(files.items()):
        if path.rsplit("/", 1)[-1] in SCAN_SKIP:
            continue
        text = None if b"\0" in data[:8192] else data.decode("utf-8", "replace")
        for name, rule in rules:
            if rule.search(path) or (text is not None and rule.search(text)):
                found.append((path, name))
    return found


def load_private_patterns(text):
    """The maintainer's local pattern file -> {name: regex}. One `name<TAB>regex` per line; blank lines and `#` lines are skipped.
    ReleaseError names a line that is not that or a regex that does not compile."""
    out, bad = {}, []
    for number, line in enumerate((text or "").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, tab, regex = line.partition("\t")
        try:
            if not (name and tab and regex):
                raise ValueError("not `name<TAB>regex`")
            re.compile(regex)
        except (ValueError, re.error) as exc:
            bad.append("line %d: %s" % (number, exc))
            continue
        out[name] = regex
    if bad:
        raise ReleaseError(bad)
    return out


def changelog_section(text, version):
    """The body of `## <version> (<date>)` in CHANGELOG.md text, or ''."""
    found = re.search(r"^## %s(?: \([^)\n]*\))?[ \t]*\n(.*?)(?=^## |\Z)" % re.escape(version), text or "", re.M | re.S)
    return found.group(1).strip() + "\n" if found and found.group(1).strip() else ""


def post_entries(manifest):
    """[(verb, role, name)] of the manifest's [[post]] steps, in order."""
    out = []
    for post in manifest.get("post", []):
        verb = next(v for v in VERBS if v in post)
        out.append((verb, post["role"], post[verb]))
    return out


def with_version(text, version):
    """release.toml text with its `version = "..."` line set (one line is rewritten: comments and layout stay). ReleaseError when it has none."""
    new, n = re.subn(r'^(version\s*=\s*)"[^"]*"', lambda m: '%s"%s"' % (m.group(1), version), text, count=1, flags=re.M)
    if not n:
        raise ReleaseError(["release.toml has no version line"])
    return new


# ---- describe ---------------------------------------------------------------------------------------------

def describe_text(raw, commit_count=0, sha8=""):
    """`git describe --tags` output -> '0.4.0' (exactly on a tag) or '0.4.0+5.g1a2b3c4d'. No tag (raw empty): '0.0.0+<count>.g<sha8>'."""
    raw = (raw or "").strip()
    if not raw:
        return "0.0.0+%d.g%s" % (commit_count, sha8)
    found = re.match(r"^v(\d+\.\d+\.\d+)(?:-(\d+)-g([0-9a-f]+))?$", raw)
    if not found:
        raise ReleaseError(["unexpected describe output %r" % raw])
    return found.group(1) if not found.group(2) else "%s+%s.g%s" % (found.group(1), found.group(2), found.group(3))


def describe(git, rev="HEAD"):
    rc, raw = git("describe", "--tags", "--match", "v[0-9]*", "--abbrev=8", rev)
    if rc == 0:
        return describe_text(raw)
    count = git("rev-list", "--count", rev)[1].strip() or "0"
    return describe_text("", int(count), git("rev-parse", "--short=8", rev)[1].strip())


# ---- tags -------------------------------------------------------------------------------------------------

def tag_commits(git, prefix="refs/tags/"):
    """{name: 40-hex commit} of every `v*` tag (annotated ones are dereferenced)."""
    rc, out = git("for-each-ref", "--format=%(refname) %(objectname) %(*objectname)", prefix + "v*")
    tags = {}
    for line in out.splitlines() if rc == 0 else []:
        parts = line.split()
        if len(parts) >= 2 and SEMVER.match(parts[0][len(prefix):].lstrip("v")):
            tags[parts[0][len(prefix):]] = parts[-1]
    return tags


def moved_tags(known, fetched):
    """[(tag, known sha, fetched sha)] of the tags a fetch would MOVE. A tag is immutable: any entry is an attack signal, never updated."""
    return [(t, known[t], sha) for t, sha in sorted(fetched.items()) if t in known and known[t] != sha]


def withdrawn_tags(git):
    return sorted(tag_commits(git, WITHDRAWN))


def published_tags(git):
    return sorted(tag_commits(git, PUBLISHED))


def verify_tag(git, tag, product=None):
    """The structural checks on one tag -> {"ok": bool, "sha": 40-hex or "", "problems": [str]}: annotated; resolves to one commit;
    the tag equals release.toml's version at that commit; not withdrawn. Tags are not signed: trust is write access to the repository."""
    bad, sha = [], ""
    if git("cat-file", "-t", "refs/tags/" + tag)[1].strip() != "tag":
        bad.append("%s is not an annotated tag" % tag)
    rc, out = git("rev-parse", "--verify", "-q", "refs/tags/%s^{commit}" % tag)
    if rc != 0 or not is_sha(out.strip()):
        bad.append("%s does not resolve to one commit" % tag)
    else:
        sha = out.strip()
    if sha:
        rc, text = git("show", "%s:release.toml" % sha)
        try:
            manifest = load_manifest(text, product) if rc == 0 else None
        except ReleaseError as exc:
            manifest, bad = None, bad + ["release.toml at %s: %s" % (tag, exc)]
        if manifest is not None and tag_of(manifest["version"]) != tag:
            bad.append("%s names version %s in release.toml" % (tag, manifest["version"]))
        if rc != 0:
            bad.append("%s has no release.toml" % tag)
    if git("rev-parse", "-q", "--verify", WITHDRAWN + tag)[0] == 0:
        bad.append("%s is withdrawn" % tag)
    return {"ok": not bad, "sha": sha, "problems": bad}


def is_sha(text):
    return bool(HEX40.match(text))


# ---- the version record -----------------------------------------------------------------------------------

RECORD_FIELDS = ("product", "commit", "tree", "tag", "applied_as", "previous", "engine", "pre_update_snapshots")
GUEST_EXTRA = ("role", "installed_at")


def validate_record(rec, guest=False):
    """a host's `installed.json` (guest=False) or a guest's display copy (guest=True: also `role`, `installed_at`) -> [problems]; [] is sound.
    `tag` is null for an operator commit; `applied_as` names the rollback commit when one was shipped; `previous` is null or {commit, tag}."""
    bad = []
    for name in RECORD_FIELDS + (GUEST_EXTRA if guest else ()):
        if name not in rec:
            bad.append("missing %s" % name)
    if bad:
        return bad
    if not _is_name(rec["product"]):
        bad.append("product %r" % rec["product"])
    for name in ("commit", "tree"):
        if not is_sha(str(rec[name])):
            bad.append("%s is not 40-hex" % name)
    if rec["tag"] is not None and not (isinstance(rec["tag"], str) and SEMVER.match(rec["tag"].lstrip("v")) and rec["tag"].startswith("v")):
        bad.append("tag must be vMAJOR.MINOR.PATCH or null")
    if rec["applied_as"] is not None and not is_sha(str(rec["applied_as"])):
        bad.append("applied_as must be 40-hex or null")
    prev = rec["previous"]
    if prev is not None and not (isinstance(prev, dict) and is_sha(str(prev.get("commit"))) and isinstance(prev.get("tag"), (str, type(None)))):
        bad.append("previous must be null or {commit, tag}")
    eng = rec["engine"]
    if not (isinstance(eng, dict) and isinstance(eng.get("writes"), int) and isinstance(eng.get("reads"), list)):
        bad.append("engine must be {writes, reads}")
    if not isinstance(rec["pre_update_snapshots"], dict):
        bad.append("pre_update_snapshots must be {host: snapshot id}")
    if guest and not (isinstance(rec["role"], str) and isinstance(rec["installed_at"], str)):
        bad.append("role and installed_at must be strings")
    return bad


def run_git(root, env=None):
    """The `git` callable of this module for a repository at `root`."""
    def git(*args, input=None):
        p = subprocess.run(["git", "-C", str(root)] + list(args), input=input.encode() if isinstance(input, str) else input, env=env,
                           stdin=None if input is not None else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return p.returncode, p.stdout.decode("utf-8", "replace")
    return git
