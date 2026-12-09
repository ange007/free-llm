"""`filestore` - the one way a file of the gateway or its consumer is written: atomic replace, a path lock,
a read that says what it found, a locked read-modify-write, a locked append.

Standard library only and no import-time side effects, so the SAME FILE can be copied unchanged to any host
(gateway /usr/local/lib/free-llm/, the app host, a room client's hooks directory) and imported by bare name there:
`import filestore as fs`, from the directory beside the importer or from `$FREE_LLM_LIB`.
Nothing in it knows a path, a project, a provider or a model.

Why it exists: every script used to carry its own "tmp + replace" with its own failure default. A torn or
unreadable file then read as `{}`, and the next writer saved that `{}` over the real data.
"""
import contextlib
import copy
import errno
import json
import os
import stat
import sys
import tempfile
import threading
import time

try:                                                              # Linux only; elsewhere the lock is a no-op
    import fcntl
except ImportError:                                               # pragma: no cover
    fcntl = None

LOCK_WAIT = 60.0               # seconds a writer waits for another writer of the same path
_HELD = {}                     # (lock file, thread id) -> depth: a lock is re-entrant inside one thread


def atomic_write(path, data, mode=0o644, keep=True):
    """Replace `path` with `data` (str or bytes) so that a reader sees the old file or the new one, never half.

    The temp file is made in the same directory (0600 from the start, so a secret is never readable), filled,
    fsynced, given its final mode and replaced over `path`. An existing file keeps its mode and owner when
    `keep` is true (the default); `mode` is for a file that does not exist yet, or for every write when `keep`
    is false. A failure leaves the old file untouched and removes the temp file.
    """
    path = os.path.abspath(path)
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    owner = None
    try:
        info = os.stat(path)
        owner = (info.st_uid, info.st_gid)
        if keep:
            mode = stat.S_IMODE(info.st_mode)
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".%s." % os.path.basename(path)[:40])
    try:
        with os.fdopen(fd, "wb") as handle:
            if mode is not None:
                os.fchmod(handle.fileno(), mode)
            handle.write(data if isinstance(data, bytes) else str(data).encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        if owner is not None and owner != (os.getuid(), os.getgid()):
            try:
                os.chown(tmp, *owner)
            except OSError:
                pass
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def write_json(path, value, mode=0o644, keep=True, **dump):
    """`atomic_write` of `value` as JSON. `dump` is passed to `json.dumps` (indent, ensure_ascii, ...)."""
    atomic_write(path, json.dumps(value, **dump), mode=mode, keep=keep)


@contextlib.contextmanager
def path_lock(path, wait=None):
    """Hold the exclusive lock of `path` (flock on `<path>.lock`). Re-entrant inside one thread.

    Two processes share it through the file. A lock that cannot be had in `wait` seconds raises TimeoutError:
    a writer never goes on unlocked. The lock file is checked after the flock: if its owner removed it (see
    `discard`) while we waited, we lock the new one, so removing a lock file cannot split two writers.
    """
    lock_file = os.path.abspath(path) + ".lock"
    key = (lock_file, threading.get_ident())
    if _HELD.get(key):
        _HELD[key] += 1
        try:
            yield
        finally:
            _HELD[key] -= 1
            if not _HELD[key]:
                del _HELD[key]
        return
    handle = None
    if fcntl is not None:
        os.makedirs(os.path.dirname(lock_file), exist_ok=True)
        deadline = time.time() + float(LOCK_WAIT if wait is None else wait)
        while True:
            handle = open(lock_file, "a")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    if os.fstat(handle.fileno()).st_ino == os.stat(lock_file).st_ino:
                        break
                except OSError:
                    pass                                  # the file was removed under us: take the new one
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError as exc:
                if exc.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                    handle.close()
                    raise
                if time.time() >= deadline:
                    handle.close()
                    raise TimeoutError("%s is locked by another writer" % path)
            handle.close()
            time.sleep(0.05)
    _HELD[key] = 1
    try:
        yield
    finally:
        _HELD.pop(key, None)
        if handle is not None:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()


def try_lock(path, strict=False, mode=None):
    """Take the exclusive lock of the file `path` itself, without waiting: the open handle - the lock lasts until it
    is closed - or None when another process holds it (or the file cannot be opened). For a whole-run lock a caller
    holds from the start of a job to its end and answers "somebody else is running" when it is not got.

    `strict` is for a caller that may not wait out a broken file: an error of the open (ENOSPC, EACCES, ...) or of the
    flock that is not contention propagates at once - None answers only a lock another process holds, or a flock a
    signal interrupted. `mode` is the mode a file that does not exist yet is made with (umask applies, an existing
    file keeps its mode); without it the file is made by the append open, 0666 & umask, as before. A flock that fails
    closes its handle before it is answered."""
    try:
        # one open, wrapped by Python's own hand. The audit event that guards a creation fires before the opener is
        # called (a refusal there costs no descriptor) and an open whose wrap fails closes the descriptor itself -
        # the nested os.fdopen(os.open(...)) leaked it between the two, and it is the door's file it leaked.
        handle = open(path, "a") if mode is None else open(path, "a+", opener=lambda name, flags: os.open(name, flags, mode))
    except OSError:
        if strict:
            raise
        return None
    try:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except OSError as exc:
        handle.close()
        if strict and exc.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EINTR):
            raise
        return None


@contextlib.contextmanager
def dir_lock(path):
    """Hold an exclusive lock on the directory that holds `path`: it serialises every writer of any file there and
    leaves no `.lock` file behind (for a consumer's config file and `.env` files, where a stray file is clutter). Not
    re-entrant; an unusable directory raises OSError."""
    fd = os.open(os.path.dirname(os.path.abspath(path)), os.O_RDONLY)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)                                              # closing releases the lock


def read_status(path, default=None, want=None):
    """(value, status): status is "ok", "missing", "corrupt" or "unreadable"; `default` stands in otherwise.

    "corrupt" is a file that is there but is not JSON (or is not a `want` instance, e.g. dict). The bad file is
    copied aside as `<name>.corrupt-<mtime>` once and one line says so on stderr: a damaged store is never
    silently taken for an empty one. "unreadable" is any other OS error (permissions, I/O): the caller must not
    treat it as "nothing there".
    """
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        return copy.deepcopy(default), "missing"
    except UnicodeDecodeError:                                 # bytes that are not text: damaged, not "nothing there"
        return copy.deepcopy(default), "corrupt"
    except OSError:
        return copy.deepcopy(default), "unreadable"
    try:
        value = json.loads(text)
        if want is not None and not isinstance(value, want):
            raise ValueError("expected %s, found %s" % (want.__name__, type(value).__name__))
        return value, "ok"
    except ValueError as exc:
        try:
            aside = "%s.corrupt-%d" % (path, int(os.stat(path).st_mtime))
            if not os.path.exists(aside):                  # said once per damaged state, not on every read
                atomic_write(aside, text.encode("utf-8"), mode=0o600)
                print("filestore: %s is corrupt (%s); kept as %s" % (path, str(exc)[:80], aside),
                      file=sys.stderr, flush=True)
        except OSError:
            print("filestore: %s is corrupt (%s); could not keep a copy" % (path, str(exc)[:80]),
                  file=sys.stderr, flush=True)
        return copy.deepcopy(default), "corrupt"


def update_json(path, fn, default=None, want=dict, mode=0o644, keep=True, lock_on=None, reset_corrupt=True,
                **dump):
    """Lock, read, `fn(value)`, atomic write: the only read-modify-write. Returns the value written.

    `fn` mutates the value it is given or returns a replacement (None means "the same object"). `default`
    is what a missing file reads as. A corrupt file is kept aside and read as `default` unless
    `reset_corrupt` is false (then ValueError); an unreadable one always raises OSError. `lock_on` names
    another path whose lock to take (one lock for a directory of files); `dump` goes to `json.dumps`.
    """
    with path_lock(lock_on or path):
        value, status = read_status(path, want() if default is None and want else default, want)
        if status == "unreadable" or (status == "corrupt" and not reset_corrupt):
            raise (OSError if status == "unreadable" else ValueError)("%s is %s" % (path, status))
        out = fn(value)
        out = value if out is None else out
        write_json(path, out, mode=mode, keep=keep, **dump)
        return out


def append_jsonl(path, row, keep=None):
    """Append one JSON row to `path` under its lock; with `keep`, cut the file to its last `keep` rows."""
    line = json.dumps(row, ensure_ascii=False) + "\n"
    with path_lock(path):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
        if keep:
            with open(path, encoding="utf-8") as handle:
                rows = handle.readlines()
            if len(rows) > keep:
                atomic_write(path, "".join(rows[-keep:]))


def move(path, folder, name=None):
    """Move a file into `folder` (made if needed), under its own name or `name`; an existing file there is replaced.
    Returns the new path. The one rename of a file that is not a store (an outbox file once sent, a failed item)."""
    os.makedirs(folder, exist_ok=True)
    target = os.path.join(folder, name or os.path.basename(path))
    os.replace(path, target)
    return target


CLAIMED = ".taking"            # what a claimed file's name ends with


def claim(path, suffix=CLAIMED):
    """Take a file by renaming it to `<path><suffix>`: atomic, so a writer that posts to `path` meanwhile makes a NEW
    file instead of landing in the one we are about to delete. Returns the claimed path, or None when `path` is gone
    (somebody else was first).

    The rename happens under the file's own lock, the one `update_json` holds for its read-modify-write: a claim that
    landed between a writer's read and its replace would hand the same content to the bridge twice."""
    held = path + suffix
    if not os.path.exists(path):
        return None                                               # no lock file made for a record that is not there
    with path_lock(path):
        try:
            os.rename(path, held)
        except FileNotFoundError:
            return None
    return held


def unclaim(path, suffix=CLAIMED, merge=None):
    """Put a claimed file back (the work on it is not done). If nothing new was posted to `path` meanwhile it simply
    returns; if something was, `merge(older, newer)` (both JSON objects) makes the file that stays, and without a
    `merge` the newer one wins and the claimed one is dropped."""
    held = path + suffix
    with path_lock(path):
        if not os.path.exists(held):
            return
        if not os.path.exists(path):
            os.replace(held, path)
            return
        if merge is not None:
            older = read_status(held, {}, dict)[0]
            update_json(path, lambda newer: merge(older, newer), default={}, ensure_ascii=False, indent=1)
        os.unlink(held)


def settle_claim(path, suffix=CLAIMED, into=None):
    """The work on a claimed file is done: remove it, or with `into` (a folder) move it there under its own name. Its
    lock file goes too unless a new file was posted meanwhile."""
    held = path + suffix
    with path_lock(path):
        if into:
            move(held, into, os.path.basename(path))
        else:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(held)
        if not os.path.exists(path):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path + ".lock")


def discard(path):
    """Remove `path` and its lock file under the lock, so lock files do not outlive their record."""
    with path_lock(path):
        for name in (path, path + ".lock"):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name)


def iter_json(folder, suffix=".json"):
    """`(name without suffix, dict)` for every readable JSON-object file in `folder` ending in `suffix`, in name
    order: the one directory walk. A damaged file is skipped (the read keeps a copy aside); nothing is written."""
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return
    for name in names:
        if name.endswith(suffix):
            value, status = read_status(os.path.join(folder, name), None, dict)
            if status == "ok":
                yield name[:-len(suffix)], value


def read_text(path, limit=None, default=""):
    """The text of a file (undecodable bytes replaced), at most `limit` characters; `default` when it cannot be read."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read() if limit is None else handle.read(limit)
    except OSError:
        return default


def names(folder, suffix=""):
    """The sorted file names in `folder` ending in `suffix`; none when the folder cannot be listed: the one listing."""
    try:
        return sorted(name for name in os.listdir(folder) if name.endswith(suffix))
    except OSError:
        return []


def read_json(path, default=None, want=None):
    """The JSON in `path`, or `default` when it is missing, damaged or not a `want` instance (`read_status` says which)."""
    return read_status(path, default, want)[0]


def read_yaml(path, default=None, want=dict):
    """The YAML in `path` (needs PyYAML, imported here so the module stays standard-library only), or `default`."""
    try:
        import yaml
        value = yaml.safe_load(read_text(path))
    except Exception:                                              # noqa: BLE001 - a bad or absent file is the default
        return copy.deepcopy(default)
    return value if want is None or isinstance(value, want) else copy.deepcopy(default)


def read_tail(path, nbytes):
    """The last `nbytes` of a text file as str, whole lines only (a cut first line is dropped); "" when unreadable."""
    try:
        with open(path, "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            if size > nbytes:
                handle.seek(size - nbytes)
                handle.readline()
            return handle.read().decode("utf-8", "replace")
    except OSError:
        return ""


def read_bytes(path, default=None):
    """The bytes of a file, or `default` when it cannot be read."""
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError:
        return default


def read_jsonl(path):
    """The JSON-object rows of a `.jsonl` file in file order; a line that is not an object is skipped, an unreadable file has none."""
    out = []
    for line in read_text(path).splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out
