# -*- coding: utf-8 -*-
"""The shared release library `lib/release.py`: semver, the release.toml schema, the version record schema, describe, tag immutability.

Real throwaway repositories under a temporary directory, no host, nothing leaves the machine: `python3 tests/release-lib.py`.
tests/release-cut.py loads this file for its helpers (make_repo, commit, git_env) and its tiny runner.
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

if sys.version_info < (3, 11):
    print("skip: release-lib needs Python 3.11+ (tomllib); this is %d.%d" % sys.version_info[:2])
    sys.exit(0)
if shutil.which("git") is None or os.name == "nt":
    print("skip: release-lib needs git and a POSIX file system")
    sys.exit(0)

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import releasecut  # noqa: E402

lib = releasecut.load_lib(ROOT)
SHA = "a" * 40
MANIFEST = '''product = "free-llm"
version = "0.4.0"
contract = 1
engine = { writes = 1, reads = [1] }
side_effects = ["model-guard-sweep"]

[[post]]
role = "gateway"
enable = "model-policy.timer"

[[post]]
role = "gateway"
recreate = "litellm"
'''
RECORD = {"product": "free-llm", "commit": SHA, "tree": "b" * 40, "tag": "v0.4.0", "applied_as": None,
          "previous": {"commit": "c" * 40, "tag": None}, "engine": {"writes": 1, "reads": [1]}, "pre_update_snapshots": {"gw": "abc123"}}


def git_env(tmp):
    env = dict(os.environ, HOME=str(tmp), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_AUTHOR_NAME="t",
               GIT_AUTHOR_EMAIL="t@localhost", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@localhost")
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(key, None)
    return env


def make_repo(tmp, name="repo", files=None):
    """A repository with one commit holding `files` ({path: text}); -> (root, git callable)."""
    root = Path(tmp) / name
    root.mkdir()
    env = git_env(tmp)
    subprocess.run(["git", "-C", str(root), "init", "-q", "-b", "main"], env=env, check=True)
    git = lib.run_git(root, env)
    commit(root, git, files or {"a.txt": "a\n"}, "first")
    return root, git


def commit(root, git, files, message):
    for rel, text in files.items():
        path = Path(root) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    assert git("add", "-A")[0] == 0
    rc, out = git("commit", "-q", "-m", message)
    assert rc == 0, out
    return git("rev-parse", "HEAD")[1].strip()


def raises(fragment, fn, *args):
    """fn(*args) must raise lib.ReleaseError whose text holds `fragment`."""
    try:
        fn(*args)
    except lib.ReleaseError as err:
        assert fragment in str(err), "%r not in %r" % (fragment, str(err))
        return
    raise AssertionError("no ReleaseError for %r" % (fragment,))


def run_tests(namespace):
    """Run every `test_*` function of `namespace` (each gets a fresh temporary directory as `tmp` when it takes one); exit 1 on a failure."""
    failed = 0
    for name, fn in list(namespace.items()):
        if not (name.startswith("test_") and callable(fn)):
            continue
        with tempfile.TemporaryDirectory(prefix="tmp-release-") as tmp:
            try:
                fn(tmp) if fn.__code__.co_argcount else fn()
                print("ok:   " + name)
            except Exception:  # noqa: BLE001 - a failed check of any kind is a failure
                failed += 1
                print("FAIL: " + name)
                traceback.print_exc()
    print("\n%s" % ("%d failed" % failed if failed else "all passed"))
    return 1 if failed else 0


# ---- semver ------------------------------------------------------------------------------------------------

def test_semver_parses_a_tag_and_a_version_and_refuses_anything_else():
    assert lib.parse_semver("v0.4.10") == lib.parse_semver("0.4.10") == (0, 4, 10)
    for bad in ("0.4", "v1.2.3-rc1", "01.2.3", "v1.2.3+b", "x", ""):
        raises("MAJOR.MINOR.PATCH", lib.parse_semver, bad)
    assert lib.tag_of((1, 2, 3)) == "v1.2.3" and lib.tag_of("0.1.0") == "v0.1.0"
    assert [lib.bump((0, 4, 2), k) for k in ("patch", "minor", "major")] == [(0, 4, 3), (0, 5, 0), (1, 0, 0)]


def test_the_next_version_skips_a_withdrawn_number_and_starts_at_0_1_0():
    assert lib.next_version("minor", []) == (0, 1, 0)
    assert lib.next_version("minor", ["v0.3.2", "v0.2.0"]) == (0, 4, 0)
    assert lib.next_version("minor", ["v0.3.2"], withdrawn=["v0.4.0"]) == (0, 5, 0)          # v0.4.0 failed: its number is never reused
    assert lib.next_version("patch", ["v0.3.2"], withdrawn=["v0.3.3"]) == (0, 3, 4)
    assert lib.latest(["v0.9.0", "v0.10.0", "v0.2.1"]) == "v0.10.0"                          # numbers, not text


# ---- release.toml ------------------------------------------------------------------------------------------

def test_the_manifest_of_the_design_loads_and_its_post_steps_are_listed():
    m = lib.load_manifest(MANIFEST, "free-llm")
    assert m["contract"] == 1 and m["engine"] == {"writes": 1, "reads": [1]}
    assert lib.post_entries(m) == [("enable", "gateway", "model-policy.timer"), ("recreate", "gateway", "litellm")]


def test_the_repos_own_release_toml_is_sound_and_keeps_its_pins():
    with open(os.path.join(ROOT, "release.toml"), encoding="utf-8") as fh:
        m = lib.load_manifest(fh.read(), "free-llm")
    assert m["contract"] == 1 and m["engine"] == {"writes": 1, "reads": [1]} and m["side_effects"] == []
    assert m["third_party"]["litellm"]["spec"].startswith("litellm[proxy]==")          # the pins install.sh reads are still there


def test_a_manifest_that_breaks_the_schema_is_refused_with_its_reason():
    cases = [
        ("not = toml = at all", "does not parse"),
        (MANIFEST.replace('"free-llm"', '"other"'), "product"),
        (MANIFEST.replace('"0.4.0"', '"0.4"'), "version"),
        (MANIFEST.replace("contract = 1", "contract = 0"), "contract"),
        (MANIFEST.replace("contract = 1", 'contract = 1\ncore = "main"'), "core"),
        (MANIFEST.replace("reads = [1]", "reads = [2]"), "engine"),
        (MANIFEST.replace('enable = "model-policy.timer"', 'enable = "x"\nrestart = "y"'), "post[0]"),
        (MANIFEST.replace('role = "gateway"\nenable', 'role = "No Where"\nenable'), "post[0]"),
        (MANIFEST.replace('["model-guard-sweep"]', '"model-guard-sweep"'), "side_effects"),
    ]
    for text, fragment in cases:
        raises(fragment, lib.load_manifest, text, "free-llm")
    raises("product", lib.load_manifest, MANIFEST.replace('"free-llm"', '"Free LLM"'))


def test_a_manifest_names_the_operators_own_product_and_host_roles():
    # the library carries no list of products or hosts: any lowercase name is a product or a role of the operator's own
    text = MANIFEST.replace('"free-llm"', '"acme-tool"').replace('role = "gateway"\nenable', 'role = "edge-1"\nenable')
    m = lib.load_manifest(text)
    assert m["product"] == "acme-tool" and lib.post_entries(m)[0] == ("enable", "edge-1", "model-policy.timer")
    assert lib.validate_record(dict(RECORD, product="acme-tool")) == []


def test_with_version_rewrites_the_one_line_and_keeps_the_rest():
    assert lib.with_version(MANIFEST, "0.5.0") == MANIFEST.replace('version = "0.4.0"', 'version = "0.5.0"')
    raises("no version line", lib.with_version, "product = 'x'\n", "1.0.0")
    aligned = 'product      = "free-llm"\nversion      = "0.0.0"                          # a comment\n\n[third_party.x]\nspec = "a==1"\n'
    assert lib.with_version(aligned, "0.1.0") == aligned.replace('version      = "0.0.0"', 'version      = "0.1.0"')    # the layout of the real file: one line moves


# ---- describe ----------------------------------------------------------------------------------------------

def test_describe_text_reads_git_describe_output():
    assert lib.describe_text("v0.4.0") == "0.4.0"
    assert lib.describe_text("v0.4.0-5-g1a2b3c4d") == "0.4.0+5.g1a2b3c4d"
    assert lib.describe_text("", 7, "1a2b3c4d") == "0.0.0+7.g1a2b3c4d"
    raises("unexpected describe output", lib.describe_text, "release-1")


def test_describe_on_a_repository_counts_the_commits_after_the_nearest_tag(tmp):
    root, git = make_repo(tmp)
    assert lib.describe(git).startswith("0.0.0+1.g")
    assert git("tag", "-a", "v0.4.0", "-m", "x")[0] == 0
    assert lib.describe(git) == "0.4.0"
    commit(root, git, {"b.txt": "b\n"}, "second")
    commit(root, git, {"c.txt": "c\n"}, "third")
    sha8 = git("rev-parse", "--short=8", "HEAD")[1].strip()
    assert lib.describe(git) == "0.4.0+2.g" + sha8
    assert lib.describe(git, "v0.4.0") == "0.4.0"
    assert git("tag", "not-a-version")[0] == 0                                             # a stray tag is not a version
    assert lib.describe(git) == "0.4.0+2.g" + sha8


# ---- tags are immutable ------------------------------------------------------------------------------------

def test_a_tag_that_moved_upstream_is_reported_and_a_new_one_is_not(tmp):
    root, git = make_repo(tmp)
    first = git("rev-parse", "HEAD")[1].strip()
    git("tag", "-a", "v0.1.0", "-m", "x")
    known = lib.tag_commits(git)
    assert known == {"v0.1.0": first}                                                      # the annotated tag is dereferenced to its commit
    second = commit(root, git, {"b.txt": "b\n"}, "second")
    git("tag", "-a", "-f", "v0.1.0", "-m", "moved", second)
    git("tag", "-a", "v0.2.0", "-m", "new")
    fetched = lib.tag_commits(git)
    assert lib.moved_tags(known, fetched) == [("v0.1.0", first, second)]
    assert lib.moved_tags(known, known) == []


# ---- the version record ------------------------------------------------------------------------------------

def test_the_record_schema_accepts_a_hosts_record_and_a_guest_copy():
    assert lib.validate_record(RECORD) == []
    assert lib.validate_record(dict(RECORD, role="gateway", installed_at="2026-10-26T01:00:00Z"), guest=True) == []
    assert lib.validate_record(dict(RECORD, tag=None, previous=None, applied_as=SHA)) == []                 # an operator commit, after a rollback


def test_a_record_that_breaks_the_schema_names_the_field():
    cases = [({"commit": "abc"}, "commit is not 40-hex"), ({"tree": ""}, "tree is not 40-hex"), ({"tag": "0.4.0"}, "tag"),
             ({"applied_as": "x"}, "applied_as"), ({"previous": {"tag": "v1.0.0"}}, "previous"), ({"engine": {"writes": 1}}, "engine"),
             ({"pre_update_snapshots": []}, "pre_update_snapshots"), ({"product": "X y"}, "product")]
    for change, fragment in cases:
        problems = lib.validate_record(dict(RECORD, **change))
        assert any(fragment in p for p in problems), problems


def test_a_guest_copy_needs_its_role_and_a_record_needs_every_field():
    assert lib.validate_record(RECORD, guest=True) == ["missing role", "missing installed_at"]
    assert lib.validate_record({k: v for k, v in RECORD.items() if k != "tree"}) == ["missing tree"]


# ---- the interface another release tool loads -------------------------------------------------------------------------

def test_the_library_has_the_public_names_a_consumer_loads_and_stays_stdlib_only():
    names = ("API ReleaseError parse_semver tag_of bump next_version latest load_manifest post_entries with_version describe_text describe "
             "tag_commits moved_tags withdrawn_tags published_tags verify_tag validate_record run_git WITHDRAWN PUBLISHED").split()
    assert [n for n in names if not hasattr(lib, n)] == [] and lib.API == 1
    with open(os.path.join(ROOT, "lib", "release.py"), encoding="utf-8") as fh:
        imports = {line.split()[1].split(".")[0] for line in fh if line.startswith(("import ", "from "))}
    assert imports <= {"re", "subprocess", "tomllib"}, imports


# ---- the command --------------------------------------------------------------------------------------------

def test_release_describe_prints_the_version_of_the_checkout(tmp):
    root, git = make_repo(tmp)
    git("tag", "-a", "v0.4.0", "-m", "x")
    commit(root, git, {"b.txt": "b\n"}, "second")
    code, lines = releasecut.describe(releasecut.Ctx(root, lib, env=git_env(tmp)))
    assert code == 0 and lines[0].startswith("0.4.0+1.g")


if __name__ == "__main__":
    sys.exit(run_tests(globals()))
