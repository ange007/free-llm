# -*- coding: utf-8 -*-
"""tools/release publish to the public remote: the squashed export, never the private history.

Throwaway repositories under a temporary directory (the World of tests/release-cut.py: a private mirror and a stand-in for the GitHub remote are
bare repositories there). Nothing leaves the machine. `python3 tests/release-export.py`; needs Python 3.11+ and git, else it skips.
"""
import importlib.util
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("release_cut_tests", os.path.join(HERE, "release-cut.py"))
rc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rc)                      # skips (exit 0) itself without Python 3.11+ or git
lib, releasecut, run_tests = rc.lib, rc.releasecut, rc.base.run_tests

FILES = {"crlf.txt": "a\r\nb\r\n", "keep/x.txt": "x\n", "private/notes.md": "internal notes\n"}      # private/** is `exclude` in the fixture
TASKS = "docs/TASK" + "S"                          # spelled in two parts: tests/private-refs.sh must not find the path in this file
PUBLIC = "Public Maintainers <maint@public.test>"


def released(tmp, files=None):
    """A World with a v0.1.0 cut, and the stand-in GitHub remote (empty bare repository) that `publish` is bound to."""
    w = rc.World(tmp)
    w.edit(FILES if files is None else files)
    assert w.cut("minor")[0] == 0
    ctx, bare = rc.github_upstream(w)
    return w, ctx, rc.init_bare(w, bare)


def refs(git, prefix=""):
    return sorted(line.split()[-1] for line in git("for-each-ref", *([prefix] if prefix else []))[1].splitlines())


def tree(git, rev):
    """{path: (mode, blob id)} of a revision."""
    entries = {}
    for line in git("ls-tree", "-r", "--full-tree", rev)[1].splitlines():
        meta, path = line.split("\t", 1)
        mode, _, sha = meta.split()
        entries[path] = (mode, sha)
    return entries


def test_the_export_tree_is_the_tag_tree_minus_the_excluded_paths_byte_for_byte(tmp):
    w, ctx, up = released(tmp)
    code, lines = releasecut.publish(ctx, "v0.1.0")
    assert code == 0, lines
    private, public = tree(w.git, "v0.1.0"), tree(up, "main")
    assert "private/notes.md" in private and "private/notes.md" not in public
    assert public == {path: entry for path, entry in private.items() if not path.startswith("private/")}
    assert public["crlf.txt"] == private["crlf.txt"]                                    # the CRLF file is the same blob, not re-encoded
    assert up("cat-file", "blob", public["crlf.txt"][1])[1] == "a\r\nb\r\n"


def test_the_first_export_is_a_root_commit_and_the_second_has_the_first_as_its_only_parent(tmp):
    w, ctx, up = released(tmp)
    assert releasecut.publish(ctx, "v0.1.0")[0] == 0
    first = up("rev-parse", "main")[1].strip()
    assert up("rev-list", "--parents", "-n1", first)[1].split() == [first]
    w.add_notes("- the second change")
    assert w.cut("patch")[0] == 0
    code, lines = releasecut.publish(ctx, "v0.1.1")
    assert code == 0, lines
    second = up("rev-parse", "main")[1].strip()
    assert up("rev-list", "--parents", "-n1", second)[1].split() == [second, first]
    assert w.git("rev-parse", lib.PUBLIC_MAIN)[1].strip() == second


def test_an_export_commit_and_tag_carry_only_the_public_identity_and_the_changelog_section(tmp):
    w, ctx, up = released(tmp)
    assert releasecut.publish(ctx, "v0.1.0")[0] == 0
    commit = up("cat-file", "commit", "main")[1]
    header, _, message = commit.partition("\n\n")
    assert "author %s " % PUBLIC in header and "committer %s " % PUBLIC in header
    assert message.startswith("free-llm v0.1.0\n\n- the first change"), message
    tag = up("cat-file", "tag", "v0.1.0")[1]
    assert "tagger %s " % PUBLIC in tag and "t@localhost" not in tag
    assert "tag v0.1.0\n" in tag and "type commit" in tag


def test_no_private_commit_is_reachable_from_the_public_remote(tmp):
    w, ctx, up = released(tmp)
    w.add_notes("- the second change")
    assert releasecut.publish(ctx, "v0.1.0")[0] == 0
    assert w.cut("patch")[0] == 0
    assert releasecut.publish(ctx, "v0.1.1")[0] == 0
    private = set(w.git("rev-list", "HEAD")[1].split())             # every private commit; the public line lives under refs/public
    public = set(up("rev-list", "--all")[1].split())
    assert len(public) == 2 and not public & private, (public, private)


def test_a_private_reference_in_the_export_refuses_publish_and_pushes_nothing(tmp):
    w = rc.World(tmp)
    w.edit({"docs/guide.md": "see private-doc-ref for the notes\n"})
    assert w.cut("minor")[0] == 0
    ctx, bare = rc.github_upstream(w)
    up = rc.init_bare(w, bare)
    code, lines = releasecut.publish(ctx, "v0.1.0")
    assert code == 2 and "docs/guide.md (leak)" in "\n".join(lines), lines
    assert refs(up) == [] and refs(lib.run_git(w.tmp / "mirror.git", w.env), "refs/rig/published/") == []         # not even the private mirror was written
    assert refs(w.git, "refs/public/") == [] and not any(c[0] == "gh" for c in w.calls)


def test_a_project_name_from_the_local_patterns_file_in_the_export_refuses_publish(tmp):
    w = rc.World(tmp)
    w.edit({"docs/guide.md": "built for secret-proj-name\n"})
    assert w.cut("minor")[0] == 0
    ctx, bare = rc.github_upstream(w)
    up = rc.init_bare(w, bare)
    code, lines = releasecut.publish(ctx, "v0.1.0")
    assert code == 2 and "docs/guide.md (project-name)" in "\n".join(lines), lines
    assert refs(up) == [] and refs(lib.run_git(w.tmp / "mirror.git", w.env), "refs/rig/published/") == []


def test_publish_without_the_local_patterns_file_goes_ahead_on_the_generic_patterns_and_says_so(tmp):
    w, ctx, up = released(tmp)
    ctx.patterns = str(w.tmp / "no-such-file")
    code, lines = releasecut.publish(ctx, "v0.1.0")
    text = "\n".join(lines)
    assert code == 0 and "refs/heads/main" in refs(up) and "refs/tags/v0.1.0" in refs(up), lines
    assert "no local private-patterns file" in text and "generic patterns only" in text, lines


def test_publish_without_the_local_patterns_file_still_refuses_a_generic_match(tmp):
    w, ctx, up = released(tmp, dict(FILES, **{"docs/leak.md": "see private-doc-re" + "f here\n"}))
    ctx.patterns = str(w.tmp / "no-such-file")
    code, lines = releasecut.publish(ctx, "v0.1.0")
    assert code == 2 and refs(up) == [], lines


def test_a_malformed_local_patterns_file_refuses_publish(tmp):
    w, ctx, up = released(tmp)
    w.patterns.write_text("project-name no tab here\n", encoding="utf-8")
    code, lines = releasecut.publish(ctx, "v0.1.0")
    assert code == 2 and "line 1" in "\n".join(lines), lines
    assert refs(up) == []


def test_a_private_reference_in_an_excluded_path_does_not_refuse(tmp):
    w, ctx, up = released(tmp, {"private/leaky.md": "private-doc-ref\n"})
    code, lines = releasecut.publish(ctx, "v0.1.0")
    assert code == 0 and "private/leaky.md" not in tree(up, "main"), lines


def test_the_placeholder_public_author_refuses_publish_and_pushes_nothing(tmp):
    w = rc.World(tmp)
    w.edit({"release.toml": w.read("release.toml").replace(PUBLIC, "free-llm maintainers <noreply@example.invalid>")})
    assert w.cut("minor")[0] == 0
    ctx, bare = rc.github_upstream(w)
    up = rc.init_bare(w, bare)
    code, lines = releasecut.publish(ctx, "v0.1.0")
    assert code == 2 and "placeholder" in "\n".join(lines), lines
    assert refs(up) == [] and refs(lib.run_git(w.tmp / "mirror.git", w.env), "refs/rig/published/") == []


def test_the_public_remote_receives_only_main_and_the_version_tag_while_the_mirror_receives_the_private_tag(tmp):
    w, ctx, up = released(tmp)
    assert releasecut.publish(ctx, "v0.1.0")[0] == 0
    assert refs(up) == ["refs/heads/main", "refs/tags/v0.1.0"]
    mirror = lib.run_git(w.tmp / "mirror.git", w.env)
    assert refs(mirror) == ["refs/rig/published/v0.1.0", "refs/tags/v0.1.0"]
    assert mirror("rev-parse", "refs/tags/v0.1.0") == w.git("rev-parse", "refs/tags/v0.1.0")        # the private tag, history and all
    assert up("rev-parse", "v0.1.0^{commit}") == up("rev-parse", "main")                             # the public tag is on the export


def test_publishing_the_same_version_again_creates_no_second_export(tmp):
    w, ctx, up = released(tmp)
    assert releasecut.publish(ctx, "v0.1.0")[0] == 0
    local, remote = w.git("rev-parse", lib.PUBLIC_MAIN), up("rev-parse", "main")
    code, lines = releasecut.publish(ctx, "v0.1.0")
    assert code == 0, lines
    assert w.git("rev-parse", lib.PUBLIC_MAIN) == local and up("rev-parse", "main") == remote
    assert refs(w.git, lib.PUBLIC_TAGS) == [lib.PUBLIC_TAGS + "v0.1.0"] and len(up("rev-list", "--all")[1].split()) == 1


def test_a_failed_push_is_retried_with_the_export_already_made(tmp):
    w = rc.World(tmp)
    w.edit(FILES)
    assert w.cut("minor")[0] == 0
    ctx, bare = rc.github_upstream(w)                  # the remote does not exist yet: the push fails after the export was recorded
    assert releasecut.publish(ctx, "v0.1.0")[0] == 1
    recorded = w.git("rev-parse", lib.PUBLIC_MAIN)
    up = rc.init_bare(w, bare)
    assert releasecut.publish(ctx, "v0.1.0")[0] == 0
    assert w.git("rev-parse", lib.PUBLIC_MAIN) == recorded and up("rev-parse", "main") == recorded


def test_a_version_older_than_the_last_export_is_refused(tmp):
    w, ctx, up = released(tmp)
    w.add_notes("- the second change")
    assert w.cut("minor")[0] == 0                                           # v0.2.0
    assert releasecut.publish(ctx, "v0.2.0")[0] == 0
    before = (up("rev-parse", "main"), refs(up))
    code, lines = releasecut.publish(ctx, "v0.1.0")
    assert code == 2 and "older than v0.2.0" in "\n".join(lines), lines
    assert (up("rev-parse", "main"), refs(up)) == before


def test_an_export_whose_tree_changed_since_it_was_recorded_is_refused(tmp):
    w, ctx, up = released(tmp)
    assert releasecut.publish(ctx, "v0.1.0")[0] == 0
    # the exclude list is part of the tag; a different recorded tree for the same tag must not be republished silently
    other = w.git("commit-tree", "-m", "x", w.git("rev-parse", "v0.1.0^{tree}")[1].strip())[1].strip()
    other = w.git("commit-tree", "-m", "x", w.git("rev-parse", "v0.1.0^{tree}")[1].strip() + "")[1].strip()
    assert w.git("update-ref", lib.PUBLIC_MAIN, other)[0] == 0            # a consistent line, whose tree is not the tag's export
    tag_object = releasecut.write_tag_object(w.ctx(), "v0.1.0", other, ("p", "p@public.test"), "x\n")[0]
    assert w.git("update-ref", lib.PUBLIC_TAGS + "v0.1.0", tag_object)[0] == 0
    code, lines = releasecut.publish(ctx, "v0.1.0")
    assert code == 2 and "different tree" in "\n".join(lines), lines


def test_describe_names_the_private_tag_and_the_public_export_commit(tmp):
    w, ctx, up = released(tmp)
    before = releasecut.describe(w.ctx(), "v0.1.0")[1]
    assert before[0] == "0.1.0" and before[-1] == "public export v0.1.0: none", before
    assert releasecut.publish(ctx, "v0.1.0")[0] == 0
    lines = releasecut.describe(w.ctx(), "v0.1.0")[1]
    assert lines[1].startswith("private tag v0.1.0 -> %s" % w.git("rev-parse", "--short=12", "v0.1.0^{commit}")[1].strip()), lines
    assert lines[2] == "public export v0.1.0 -> %s" % up("rev-parse", "main")[1].strip()[:12], lines


def test_an_exclude_glob_crosses_directories_only_with_two_stars():
    globs = ["docs/TASK[S]/**", "*.bak", "a/*/c"]
    assert lib.is_excluded(TASKS + "/x/y.md", globs) and not lib.is_excluded(TASKS, globs[:1]) and not lib.is_excluded("docs/tasks.md", globs)
    assert lib.is_excluded("x.bak", globs) and not lib.is_excluded("dir/x.bak", globs)
    assert lib.is_excluded("a/b/c", globs) and not lib.is_excluded("a/b/d/c", globs)


def test_the_real_release_manifest_has_a_valid_public_table_and_matches_none_of_its_own_patterns():
    with open(os.path.join(rc.ROOT, "release.toml"), encoding="utf-8") as fh:
        manifest = lib.load_manifest(fh.read(), "free-llm")
    refuse = manifest["public"]["refuse"]
    assert refuse and lib.is_excluded(TASKS + "/x.md", manifest["public"]["exclude"])
    tracked = subprocess.run(["git", "-C", rc.ROOT, "ls-files", "-z"], stdout=subprocess.PIPE, check=True).stdout.split(b"\0")
    files = {p.decode(): open(os.path.join(rc.ROOT, p.decode()), "rb").read() for p in tracked if p and os.path.isfile(os.path.join(rc.ROOT, p.decode()))
             and not lib.is_excluded(p.decode(), manifest["public"]["exclude"])}
    assert lib.private_refs(files, refuse) == []


if __name__ == "__main__":
    sys.exit(run_tests(globals()))
