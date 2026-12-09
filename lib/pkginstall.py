"""The generic half of installing a Python package as an atomically swapped release - shared by the orchestrator's `install`
(the orchestrator package, with a container, a bridge and a review server around it) and `modelplan-install`
(the `modelplan` package on the gateway: nothing around it). Design: section 5.2 of the core-module design and 2.2 of the planner split.

What every package install is:

  release   `<root>/.<label>-releases/<sha12>/<package>/...` and `MANIFEST.json` beside the package (never inside it: the manifest is
            not part of the package's own md5 set). `<label>` is the package's name.
  link      `<root>/<package>` is a relative symlink at `.<label>-releases/<sha12>/<package>`; one `os.replace` of a fresh link moves
            the whole package, and moving it back is `--rollback`.
  manifest  `{"sha", "installed_at", "files": {relative path: md5}}` of every `.py` file of the release.
  guard     a release whose live files do not match the manifest of the one installed is not overwritten (`precheck`): somebody edited
            a live file, or an install stopped half way.

Pure file operations: nothing here starts a process but `compileall`'s own and `run_visible`'s, and nothing restarts anything - the
callers decide what depends on the package and restart it. It lives beside `install` (and in /usr/local/lib/free-llm on a host that
installs only a package) and is imported by name; it imports nothing of this repo.
"""
import hashlib
import json
import os
import shutil
import subprocess
import time

KEEP_RELEASES = 5


class InstallError(Exception):
    pass


# --------------------------------------------------------------------------------------------
# md5 / manifest
# --------------------------------------------------------------------------------------------

def md5_file(path):
    if not os.path.isfile(path):
        return None
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def iter_py_files(root):
    """`(rel_path, full_path)` for every `.py` file under `root`, `rel_path` with forward slashes
    regardless of platform, so a MANIFEST written on Windows (tests) reads the same as one written on
    109."""
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in sorted(filenames):
            if fn.endswith(".py"):
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                yield rel, full


def manifest_of(package_dir, sha, extra_files=None):
    """The MANIFEST of the release this tree would make: every `.py` under `package_dir`, plus `extra_files` (`{path inside the package:
    file to copy there}`, e.g. the planner's entry file `_entry.py`), by md5."""
    files = {rel: md5_file(full) for rel, full in iter_py_files(package_dir)}
    for rel, source in (extra_files or {}).items():
        files[rel] = md5_file(source)
    return {"sha": sha, "installed_at": time.time(), "files": files}


def read_current_manifest(live_link):
    """The MANIFEST.json of whatever release the package symlink currently points at, or None on a
    fresh host (no symlink yet)."""
    if not os.path.islink(live_link):
        return None
    target_dir = os.path.realpath(live_link)
    manifest_path = os.path.join(os.path.dirname(target_dir), "MANIFEST.json")
    if not os.path.isfile(manifest_path):
        return None
    with open(manifest_path, encoding="utf-8") as fh:
        return json.load(fh)


def live_matches_manifest(manifest, live_link):
    """True only if every file the manifest names still has that exact md5 live, and no file exists
    live that the manifest does not know about - the idempotency check has to be this strict, or a
    hand-edited live file would be silently accepted as 'already installed'."""
    live_dir = os.path.realpath(live_link) if os.path.islink(live_link) else live_link
    if not os.path.isdir(live_dir):
        return False
    for rel, expected in manifest.get("files", {}).items():
        if md5_file(os.path.join(live_dir, rel)) != expected:
            return False
    found = {rel for rel, _ in iter_py_files(live_dir)}
    return found == set(manifest.get("files", {}))


def precheck(new_manifest, current_manifest, live_link):
    """For every module `new_manifest` changes relative to `current_manifest`, the *live* file must
    still carry the md5 `current_manifest` recorded for it - design section 5.2 step 3. Returns a list
    of human-readable problems; empty means clear to proceed."""
    problems = []
    if current_manifest is None:
        return problems
    live_dir = os.path.realpath(live_link) if os.path.islink(live_link) else live_link
    old_files = current_manifest.get("files", {})
    for rel, new_md5 in new_manifest["files"].items():
        old_md5 = old_files.get(rel)
        if old_md5 == new_md5:
            continue  # this ref does not touch this module
        live_md5 = md5_file(os.path.join(live_dir, rel)) if os.path.isdir(live_dir) else None
        if old_md5 is not None and live_md5 != old_md5:
            problems.append(
                "%s: live md5 %s != the currently-installed release's %s - someone else's install "
                "or a hand edit is unfinished (parity first)" % (rel, live_md5, old_md5))
    return problems


def print_md5_table(manifest):
    print("MANIFEST %s" % manifest.get("sha"))
    for rel in sorted(manifest.get("files", {})):
        print("  %s  %s" % (manifest["files"][rel], rel))


# --------------------------------------------------------------------------------------------
# releases
# --------------------------------------------------------------------------------------------

def releases_dir_of(root, package):
    return os.path.join(root, ".%s-releases" % package)


def installed_at(releases_dir, entry):
    manifest_path = os.path.join(releases_dir, entry, "MANIFEST.json")
    try:
        with open(manifest_path, encoding="utf-8") as fh:
            return json.load(fh).get("installed_at", 0)
    except (OSError, ValueError):
        return os.path.getmtime(os.path.join(releases_dir, entry))


def prune_old_releases(releases_dir, keep=KEEP_RELEASES):
    if not os.path.isdir(releases_dir) or keep <= 0:
        return
    entries = [e for e in os.listdir(releases_dir) if os.path.isdir(os.path.join(releases_dir, e))]
    entries.sort(key=lambda entry: installed_at(releases_dir, entry))
    for stale in entries[:-keep]:
        shutil.rmtree(os.path.join(releases_dir, stale), ignore_errors=True)


def stage_release(release_dir, package_dir, package, manifest, extra_files=None):
    """Copy `package_dir` to `<release_dir>/<package>/`, put each of `extra_files` (`{path inside the package: file}`) in it, and write
    the release's MANIFEST.json beside it. An earlier try at the same release is removed first."""
    os.makedirs(os.path.dirname(release_dir), exist_ok=True)
    if os.path.isdir(release_dir):
        shutil.rmtree(release_dir)
    staged = os.path.join(release_dir, package)
    shutil.copytree(package_dir, staged)
    for rel, source in (extra_files or {}).items():
        shutil.copyfile(source, os.path.join(staged, rel))
    with open(os.path.join(release_dir, "MANIFEST.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2, sort_keys=True)
        fh.write("\n")
    return staged


def swap_link(live_link, package, sha12, label=None):
    """Point the package symlink at the release `sha12`: a fresh relative link beside it, then one `os.replace` - atomic, same directory,
    same filesystem - so a process starting meanwhile sees the old package or the new one, never neither."""
    new_link_tmp = live_link + ".new"
    if os.path.islink(new_link_tmp) or os.path.exists(new_link_tmp):
        os.remove(new_link_tmp)
    os.symlink(os.path.join(".%s-releases" % (label or package), sha12, package), new_link_tmp)
    os.replace(new_link_tmp, live_link)


def current_release(live_link):
    """The sha12 of the release the package symlink points at. The target is `.<label>-releases/<sha12>/<package>`: the directory two
    levels up from its basename names the release (a bare basename once rolled back onto the release already live, a no-op taken for a
    rollback, until a rehearsal on 109 caught it)."""
    return os.path.basename(os.path.dirname(os.readlink(live_link)))


def previous_release(releases_dir, current_sha12):
    """The newest installed release other than `current_sha12`; InstallError when there is none."""
    candidates = [e for e in os.listdir(releases_dir)
                  if os.path.isdir(os.path.join(releases_dir, e)) and e != current_sha12]
    if not candidates:
        raise InstallError("no earlier release under %s to roll back to" % releases_dir)
    candidates.sort(key=lambda entry: installed_at(releases_dir, entry))
    return candidates[-1]


# --------------------------------------------------------------------------------------------
# verify
# --------------------------------------------------------------------------------------------

def verify_compileall(package_dir):
    import compileall
    ok = compileall.compile_dir(package_dir, quiet=1, force=True)
    if not ok:
        raise InstallError("compileall failed for %s (host interpreter) - see output above" % package_dir)


def run_visible(cmd):
    print("  $ %s" % " ".join(cmd))
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.stdout:
        print(r.stdout, end="" if r.stdout.endswith("\n") else "\n")
    if r.stderr:
        print(r.stderr, end="" if r.stderr.endswith("\n") else "\n")
    if r.returncode != 0:
        raise InstallError("%s failed (exit %s)" % (" ".join(cmd), r.returncode))
