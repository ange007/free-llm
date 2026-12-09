"""The one reader and the one writer of `KEY=value` files: every stack `.env`, the gateway's env file, and (through
a consumer's config library) `/etc/<consumer>.conf`. Standard library only, no import-time side effects, one source file copied byte-identical
to every host that needs it (`/usr/local/lib`, the gateway's `/etc/litellm`).

Why it exists: about 40 private parsers disagreed on what a quote is, and three writers put a secret on disk
before tightening its mode. One rule now, for both directions:

  * A value is written with `shlex.quote`: bare when it is made of safe characters, single-quoted otherwise.
    A file written here can be sourced by bash (`. file`), read by `docker compose` (`env_file:`) and read by
    `get()` below, and all three give the same value.
  * A value is read as bash would read it: quotes and backslashes are honoured, an unquoted `#` after a space
    starts a comment. A hand-written bare value with spaces (`KEY=a b`) is taken whole, as compose does.
  * When a name appears twice the last one wins, as it does for bash and compose.

Writing goes through `filestore` (one file, copied beside this one): the file is made 0600
and given its final mode BEFORE it is published, the owner of an existing file is kept, the replace is atomic, and
read-modify-write holds `filestore.dir_lock` for its whole length - on the directory, so no `.lock` file is left behind.
"""
import os
import shlex
import sys

# The one store helper: the single file `filestore.py` installed beside this one, in $FREE_LLM_LIB or in
# /usr/local/lib/free-llm. There is no other place: an importer of this module must not load a package to get it (a
# package that itself imports this module while it is half loaded made the read of a config file fail silently).
sys.path.append(os.path.dirname(os.path.abspath(__file__)))
if os.environ.get("FREE_LLM_LIB"):
    sys.path.append(os.environ["FREE_LLM_LIB"])
sys.path.append("/usr/local/lib/free-llm")
try:
    import filestore as _fs
except ImportError as error:
    raise ImportError("envfile needs filestore.py beside it, in $FREE_LLM_LIB or in /usr/local/lib/free-llm (%s)" % error)


def quote(value):
    """`value` as one shell word that every reader above turns back into `value` (nothing, for an empty one)."""
    return shlex.quote(str(value)) if str(value) else ""


def parse_value(raw):
    """What the right-hand side of an assignment means."""
    raw = raw.strip()
    if not any(char in raw for char in "'\"\\"):
        return raw[:raw.index(" #")].rstrip() if " #" in raw else ("" if raw.startswith("#") else raw)
    lexer = shlex.shlex(raw, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return raw.strip("'\"")
    return tokens[0] if tokens else ""


def key_of(line):
    """The name an assignment line sets, or "" for a comment, a blank or anything else."""
    text = line.strip()
    if not text or text.startswith("#") or "=" not in text:
        return ""
    name = text.split("=", 1)[0].strip()
    if name.startswith("export "):
        name = name[7:].strip()
    return name if name.replace("_", "a").isalnum() else ""


def parse(text):
    """{name: value} for a whole file; the last assignment of a name wins."""
    out = {}
    for line in text.splitlines():
        name = key_of(line)
        if name:
            out[name] = parse_value(line.split("=", 1)[1])
    return out


def read(path):
    return parse(_fs.read_text(path))


def get(path, name, default=""):
    """One value out of one file. Callers never print it."""
    return read(path).get(name, default)


def duplicates(text):
    """Names assigned more than once in `text`."""
    seen, twice = set(), set()
    for line in text.splitlines():
        name = key_of(line)
        if name:
            (twice if name in seen else seen).add(name)
    return sorted(twice)


def write_text(path, text, mode=0o600):
    """The one low-level write: `path` becomes `text`, atomically, and was never readable wider than `mode`.

    `mode` is the widest the file may be: an existing file keeps its owner and its own mode, narrowed to `mode` if it
    was wider (a panel run as another user must not take a file over, and a secret must not stay readable). The
    write itself is `filestore.atomic_write`: its temporary file starts 0600 and gets its final mode before the
    replace, so there is no moment with a secret in a file anybody else can read; the owner is kept.
    """
    try:
        mode &= os.stat(path).st_mode
    except OSError:
        pass
    _fs.atomic_write(path, text, mode=mode, keep=False)


def set_values(path, changes, mode=0o600, backup=None, backup_once=True, refuse_duplicates=False):
    """Set (or, for a value of None, remove) names in a file, leaving every other line exactly as it was.

    Returns "" on success or the reason nothing was written. A name that is not there yet is appended; one that
    is there keeps its place (and a leading `export`), and a repeated one is collapsed to that first place - or,
    with `refuse_duplicates`, refused, for a file a person keeps by hand. `backup` is a suffix: the text as it was
    goes to `path + backup`, once (the copy worth keeping is from before the first change) or on every change.
    """
    changes = dict(changes)
    path = os.fspath(path)                 # a pathlib.Path is a path too: `path + backup` below needs the str
    for name, value in changes.items():
        if not key_of(name + "="):
            return "refused: %r is not a name" % name
        if value is not None and any(char in str(value) for char in "\n\r\0"):
            return "refused: the value of %s has a line break in it" % name
    try:
        with _fs.dir_lock(path):
            before = _fs.read_text(path)
            if refuse_duplicates:
                again = [name for name in duplicates(before) if name in changes]
                if again:
                    return "refused: %s is assigned more than once in %s - resolve that by hand first" % (
                        ", ".join(again), path)
            out, done = [], set()
            for line in before.splitlines():
                name = key_of(line)
                if name not in changes:
                    out.append(line)
                    continue
                if name in done or changes[name] is None:
                    done.add(name)
                    continue
                done.add(name)
                out.append("%s%s=%s" % ("export " if line.lstrip().startswith("export ") else "", name,
                                         quote(changes[name])))
            for name, value in changes.items():
                if name not in done and value is not None:
                    out.append("%s=%s" % (name, quote(value)))
            text = "\n".join(out) + "\n" if out else ""
            if text == before:
                return ""
            gone = {key_of(line) for line in before.splitlines()} - {key_of(line) for line in out} - {""}
            if gone - {name for name, value in changes.items() if value is None}:
                return "refused: the write would have dropped " + ", ".join(sorted(gone))
            if backup and before and not (backup_once and os.path.exists(path + backup)):
                write_text(path + backup, before, mode)
            write_text(path, text, mode)
    except OSError as error:
        return str(error)[:120]
    return ""


if __name__ == "__main__":
    import sys
    if len(sys.argv) == 5 and sys.argv[1] == "set":                # for bash: envfile.py set FILE NAME VALUE
        # VALUE `-` reads the value from stdin (one trailing newline dropped): a secret on the command line is
        # readable by every user in /proc/*/cmdline, so a script that sets one pipes it in.
        value = sys.stdin.read().rstrip("\n") if sys.argv[4] == "-" else sys.argv[4]
        problem = set_values(sys.argv[2], {sys.argv[3]: value})
        sys.exit(problem or 0)
    if len(sys.argv) == 4 and sys.argv[1] == "get":
        print(get(sys.argv[2], sys.argv[3]))
    else:
        sys.exit("usage: envfile.py set FILE NAME VALUE|- (- = value on stdin) | get FILE NAME")
