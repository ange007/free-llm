# -*- coding: utf-8 -*-
"""Where a gateway tool reads a host setting from. Stdlib only; core-bound (it ships with the gateway, not with the orchestrator).

`setting(name, default)` answers in this order, and the first hit wins:

  1. the process environment (a unit's `EnvironmentFile=`, a shell `export`, a test);
  2. the host's `hooks.env`, `<etc>/hooks.env` - non-secret `KEY=VALUE` lines the consumer of the gateway owns
     (a consumer may keep `FREE_LLM_NOTIFY` there). Keys and tokens stay in `<etc>/.env`; they are not read here;
  3. the default the caller gave.

AN EMPTY VALUE IS AN UNSET ONE - the rule of every setting reader, spelled once in `first_set`: `NAME=` in the environment or in
hooks.env never beats the next source or the default with "". (It used to: `FREE_LLM_NOTIFY= tool` switched the hook off for one
call, and `LEAD_CALLERS=` fitted no caller. Neither works now; name something that cannot match instead - a hook `/bin/true`, a
pattern no alias has - because an empty line in a seeded file, or a unit's `NAME=` left blank, must mean "not set".) Nothing is
cached: the file is small and a tool run by hand must see what the unit saw a minute ago.

Paths (each can be moved, for a test or a different layout):
  FREE_LLM_ETC  the directory with hooks.env       (default /etc/litellm)
  FREE_LLM_LIB  the directory of the shared helpers (default /usr/local/lib/free-llm)

hooks.env syntax: `KEY=VALUE`, one per line; blank lines and `#` comments are skipped; an optional leading
`export `; a value may be wrapped in one pair of single or double quotes. No expansion, no continuation lines -
systemd reads the same file with `EnvironmentFile=-/etc/litellm/hooks.env` and a bash tool may `source` it.
"""
import os
import shlex

DEFAULT_ETC = "/etc/litellm"
DEFAULT_LIB = "/usr/local/lib/free-llm"
HOOKS_NAME = "hooks.env"


def etc_dir():
    return os.environ.get("FREE_LLM_ETC") or DEFAULT_ETC


def lib_dir():
    return os.environ.get("FREE_LLM_LIB") or DEFAULT_LIB


def hooks_path():
    return os.path.join(etc_dir(), HOOKS_NAME)


def parse(text):
    """`KEY=VALUE` lines -> dict. A later line for the same key wins, as it does for systemd."""
    out = {}
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[key] = value
    return out


def hooks():
    """The whole of hooks.env, or {} when it is absent or unreadable (a missing file is not an error)."""
    try:
        with open(hooks_path(), encoding="utf-8") as fh:
            return parse(fh.read())
    except (OSError, UnicodeError):
        return {}


def first_set(*values):
    """The first of `values` that is set: not None and not an empty string; None when none is. THE rule of every setting reader of the
    core: an EMPTY value is an unset one, so `NAME=` in an environment or a file never beats the next source or the default with "".
    The orchestrator's `rigconf.first_set` is the same rule for the orchestrator's own settings."""
    for value in values:
        if value is not None and value != "":
            return value
    return None


def environ(name, default=None):
    """A setting of the process environment alone (a unit's `Environment=`), `default` when it is unset or empty (`first_set`)."""
    value = first_set(os.environ.get(name))
    return default if value is None else value


def setting(name, default=None):
    value = first_set(os.environ.get(name), hooks().get(name))
    return default if value is None else value


# --- the gateway's own env file (`<etc>/.env`): keys and addresses, read as bash reads them ---------------------------------------------
# Before this there were five copies of `master_key`, five of `env_value` and three of `ollama_base`, each with its own idea of a quote, a
# comment, an `export` prefix, a repeated name and whether the process environment counts. One reader now; the tools pass the path they
# hold (a test moves it) or leave it out for `<etc>/.env`.
GATEWAY_ENV_NAME = ".env"
MASTER_KEY_NAME = "LITELLM_MASTER_KEY"


def gateway_env_path():
    return os.path.join(etc_dir(), GATEWAY_ENV_NAME)


def _assigned(raw):
    """What the right-hand side of `NAME=raw` means: quotes and backslashes as a shell has them, an unquoted ` #` (a `#` after a space)
    starts a comment while a `#` inside a word stays, the first word when there are several. An unbalanced quote is taken as it
    stands, quotes stripped."""
    raw = raw.strip()
    if not any(char in raw for char in "'\"\\"):
        if raw.startswith("#"):
            return ""
        words = (raw[:raw.index(" #")] if " #" in raw else raw).split()
        return words[0] if words else ""
    lexer = shlex.shlex(raw, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        return raw.strip("'\"").strip()
    return words[0].strip() if words else ""


def file_value(name, path=None):
    """NAME's value in an env file (default `<etc>/.env`): "" when the file, the name or its value is missing or empty.
    A line may start with `export `. The LAST assignment of a name wins, as for bash, systemd and compose."""
    found = ""
    try:
        with open(path or gateway_env_path(), encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                line = raw.strip()
                if line.startswith("export "):
                    line = line[7:].lstrip()
                if line.startswith(name + "="):
                    found = _assigned(line.split("=", 1)[1])
    except OSError:
        return ""
    return found


def env_value(name, path=None, file_first=False):
    """A secret or an address by name: the process environment, then the env file (`file_value`); "" when neither has it. An empty
    value is an unset one in both (`first_set`). `file_first` swaps the order, for a value the panel writes into the file and an old
    process environment must not shadow (`local_base`)."""
    if not name:
        return ""
    sources = (file_value(name, path), os.environ.get(name))
    if not file_first:
        sources = sources[::-1]
    value = first_set(*(None if item is None else str(item).strip() for item in sources))
    return "" if value is None else value


def _config_master_key(config):
    """What the `general_settings:` block of a LiteLLM config says `master_key` is, as written (None when it says nothing or the
    file cannot be read). No YAML parser here: the block is the indented lines under the top-level `general_settings:`."""
    try:
        with open(config, encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return None
    inside = False
    for raw in lines:
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if not raw[0].isspace():
            inside = raw.split("#", 1)[0].strip() == "general_settings:"
            continue
        if inside and raw.strip().startswith("master_key:"):
            return _assigned(raw.strip().split(":", 1)[1])
    return None


def master_key(config=None, path=None):
    """The key the proxy was started with, or "". With a `config` path, the config's `general_settings.master_key` is the authority: a
    literal is returned as written and an `os.environ/NAME` reference is resolved through `env_value` (so "" when NAME is unset);
    a config that says nothing (or cannot be read) falls through to `LITELLM_MASTER_KEY`, which is what every tool without a config
    asks for. Never raises."""
    said = _config_master_key(config) if config else None
    if said:
        if said.startswith("os.environ/"):
            return env_value(said.split("/", 1)[1].strip(), path)
        return said
    return env_value(MASTER_KEY_NAME, path)


def local_base(names, path=None, fallback=""):
    """Where a local runtime answers, without a trailing slash: the first of `names` that is set - read from the env file first and
    the process environment second, because the panel's "set endpoint" writes the file - else `fallback` (the registry's `api_base`,
    or a default; the caller owns both, this library knows no provider)."""
    for name in names:
        value = env_value(name, path, file_first=True)
        if value:
            return value.rstrip("/")
    return str(fallback or "").rstrip("/")
