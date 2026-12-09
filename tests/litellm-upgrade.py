# -*- coding: utf-8 -*-
"""litellm/litellm-upgrade moves a gateway's LiteLLM to the core's pin, rolls back when it does not verify, and writes the lock of a live environment.

Plain assertions, offline, nothing installed, nothing real touched: `python3 tests/litellm-upgrade.py` (Python 3.11+: release.toml is read with tomllib).

The only things replaced are the boundaries the tool names: its subprocess door (uv, prisma, psql, pg_dump, systemctl, runuser), the local
proxy's HTTP door, and the upstream read door (PyPI and the advisory databases, answered from tests/fixtures/litellm-upgrade/). Everything
between them - the pin, the lock, the backup, the hard-linked environment, the config files, the locks, the ledger, the history - is the
real code on a real temporary directory, which a test removes. LITELLM_UPGRADE_UNDER_TEST points at another copy of the tool (the tests
were seen failing against copies with one behaviour broken).

Each test builds its own gateway and is one behaviour:
  the pin is read from release.toml and is the target                        a version that is not the pin is refused without --off-pin and --why
  a bad version, or one PyPI does not have, is refused                        a downgrade is refused
  a locally patched LiteLLM is refused without --post-install                  an upgrade without DISABLE_SCHEMA_UPDATE=true is refused
  --dry-run changes nothing                                                    a gateway that never goes idle is not upgraded
  an upgrade installs the pin from its lock, migrates, restarts and verifies  a failed verify rolls back, and a failed install does too
  status reports an advisory, tells the notice hook, and agrees or not with the lock, and asks no upstream with --no-refresh
  freeze-lock equals the live environment, writes nothing it cannot read back, is read-only on the gateway, and refuses a package PyPI has no file for
  schema-switch writes once and keeps the secrets, and --dry-run writes nothing                baseline --dry-run changes nothing
"""
import base64
import contextlib
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error

if sys.version_info < (3, 11):
    print("skip: litellm-upgrade reads release.toml with tomllib (Python 3.11+); this is %d.%d" % sys.version_info[:2])
    sys.exit(0)

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, ".."))
FIX = os.path.join(HERE, "fixtures", "litellm-upgrade")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
sys.path.insert(0, os.path.join(ROOT, "lib"))
import pins  # noqa: E402

sys.dont_write_bytecode = True                                           # loading the tool must not leave a __pycache__ beside it
TOOL = os.environ.get("LITELLM_UPGRADE_UNDER_TEST") or os.path.join(ROOT, "litellm", "litellm-upgrade")
loader = importlib.machinery.SourceFileLoader("litellm_upgrade_under_test", TOOL)
U = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(U)

PACKAGES = {"litellm": None, "prisma": "0.15.0", "google-cloud-aiplatform": "1.71.1", "httpx": "0.27.2"}   # None: the version of the gateway
PIN = "1.100.4"
RECORD_BODY = "x = 1\n"
DB_URL = "postgresql://litellm:s3cr3t-pw@127.0.0.1:5432/litellm"
MASTER = "sk-master-not-printed"


def fake_hash(name, version):
    return hashlib.sha256(("%s==%s" % (name, version)).encode()).hexdigest()


def fixture(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as handle:
        return handle.read()


class World:
    """One gateway in a temporary directory, and the three boundaries answering for it."""

    def __init__(self, installed="1.99.0", pin=PIN, schema_switch=True, db=True, ledger=True, in_flight=0, no_file_for=()):
        self.root = tempfile.mkdtemp(prefix="tmp-litellm-upgrade-test-")
        self.installed, self.in_flight, self.no_file_for = installed, in_flight, set(no_file_for)
        self.up, self.started, self.keygen_fails_on, self.fail_install, self.ledger_exists = True, time.time() + 10, None, False, ledger
        self.applied = ["20260101000000_a", "20260201000000_b"] if ledger else []
        self.calls, self.upstream, self.local = [], [], []
        self.paths = {k: os.path.join(self.root, k) for k in ("etc", "tool", "backups", "state")}
        self.paths["tool"] = os.path.join(self.root, "tools", "litellm")
        self.config_text = "litellm_settings:\n  callbacks:\n    - strip_thinking.handler\n"
        os.makedirs(self.paths["etc"])
        lines = ["LITELLM_MASTER_KEY=%s" % MASTER] + (["DATABASE_URL=%s" % DB_URL] if db else []) + (["DISABLE_SCHEMA_UPDATE=true"] if schema_switch else [])
        self.write(os.path.join(self.paths["etc"], ".env"), "\n".join(lines) + "\nPROVIDER_KEY=also-secret\n", 0o600)
        self.write(os.path.join(self.paths["etc"], "config.yaml"), self.config_text)
        self.install_files(self.paths["tool"], installed, ["20260101000000_a", "20260201000000_b"])
        self.lock_text = U.build_lock(self.freeze_text_for(PIN), lambda n, v: [fake_hash(n, v)], ["a lock made for the test"])
        self.write(os.path.join(self.root, "litellm.lock"), self.lock_text)
        self.write(os.path.join(self.root, "release.toml"), '[third_party.litellm]\nspec = "litellm[proxy]==%s"\nwith = ["prisma", "google-cloud-aiplatform"]\n'
                                                           'python = "3.12"\nlock = "litellm.lock"\ndrift_allow = []\n' % pin)
        self.env = {"FREE_LLM_ETC": self.paths["etc"], "LITELLM_TOOL_DIR": self.paths["tool"], "LITELLM_UPGRADE_BACKUPS": self.paths["backups"],
                    "LITELLM_UPGRADE_STATE": self.paths["state"], "FREE_LLM_LITELLM_LOCK": os.path.join(self.root, "reload.lock"),
                    "FREE_LLM_RELEASE_TOML": os.path.join(self.root, "release.toml"), "FREE_LLM_NOTICES": os.path.join(self.root, "notices.jsonl"),
                    "FREE_LLM_HOOKSTATE_FILE": os.path.join(self.root, "hooks.json"), "FREE_LLM_NOTIFY": "", "LITELLM_SETTLE_DAYS": "7",
                    "PATH": os.path.join(self.root, "nobin")}          # no llm-verify, no real uv: the tool finds none of them

    # -- the files of a gateway
    @staticmethod
    def write(path, text, mode=0o644):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(path, mode)

    def install_files(self, tool, version, migrations):
        """What `uv tool install` leaves: the dist-info with a RECORD that matches the files, the proxy extras and a receipt."""
        site = os.path.join(tool, "lib", "python3.12", "site-packages")
        shutil.rmtree(site, ignore_errors=True)
        digest = base64.urlsafe_b64encode(hashlib.sha256(RECORD_BODY.encode()).digest()).rstrip(b"=").decode()
        self.write(os.path.join(site, "litellm", "__init__.py"), RECORD_BODY)
        self.write(os.path.join(site, "litellm-%s.dist-info" % version, "RECORD"), "litellm/__init__.py,sha256=%s,%d\n" % (digest, len(RECORD_BODY)))
        self.write(os.path.join(site, "litellm_proxy_extras-0.5.0.dist-info", "RECORD"), "")
        self.write(os.path.join(site, "litellm_proxy_extras", "schema.prisma"), "model Key {\n}\n")
        for name in migrations:
            self.write(os.path.join(site, "litellm_proxy_extras", "migrations", name, "migration.sql"), 'CREATE TABLE "t_%s" ();\n' % name)
        self.write(os.path.join(tool, "uv-receipt.toml"), '[tool]\nrequirements = [{ name = "litellm", extras = ["proxy"], specifier = "==%s" }, '
                                                          '{ name = "prisma" }]\n' % version)
        self.write(os.path.join(tool, "pyvenv.cfg"), "version_info = 3.12.3\n")
        self.write(os.path.join(tool, "bin", "prisma"), "#!/bin/sh\n", 0o755)

    def tool_version(self):
        return U.dist("litellm", self.paths["tool"])[0]

    def freeze_text_for(self, version):
        return "".join("%s==%s\n" % (n, v or version) for n, v in sorted(PACKAGES.items()))

    def freeze_text(self):
        return self.freeze_text_for(self.tool_version())

    def tree(self):
        """Every file of the gateway the tool could change, with its bytes' hash."""
        out = {}
        for base in (self.paths["etc"], self.paths["tool"], self.paths["backups"], self.paths["state"]):
            for here, _, files in os.walk(base):
                for name in files:
                    path = os.path.join(here, name)
                    with open(path, "rb") as handle:
                        out[path] = hashlib.sha256(handle.read()).hexdigest()
        return out

    # -- the boundaries
    def run(self, cmd, extra=None, timeout=900, stdin=None, stdin_path=None):
        self.calls.append(list(cmd))
        name, rest = os.path.basename(cmd[0]), list(cmd[1:])
        done = lambda out="", rc=0, err="": subprocess.CompletedProcess(cmd, rc, out, err)   # noqa: E731
        if name == "uv":
            return self.uv(cmd, rest, extra or {}, done)
        if name == "prisma":
            if rest[:2] == ["migrate", "deploy"]:
                self.applied += [n for n in self.migrations_here() if n not in self.applied]
            return done()
        if name == "psql":
            sql = rest[-1]
            if "to_regclass" in sql:
                return done("t" if self.ledger_exists else "f")
            if "information_schema.tables" in sql:
                return done("80")
            if "migration_name" in sql:
                return done("\n".join("%s|t|f" % n for n in self.applied))
            return done("1048576")
        if name == "pg_dump":
            self.write(rest[rest.index("-f") + 1], "dump")
            return done()
        if name == "pg_restore" and "--list" in rest:
            return done("; 1; TABLE DATA public spend\n")
        if name == "date":
            return done(str(int(self.started)))
        if name == "systemctl":
            return self.systemctl(rest, done)
        if name in ("runuser", "pg_restore", "journalctl", "fixer"):
            self.local.append(list(cmd))
            return done()
        raise AssertionError("an unexpected command: %r" % (cmd,))

    def migrations_here(self):
        return U.extras(self.paths["tool"])[2]

    def uv(self, cmd, rest, extra, done):
        if rest[:2] == ["pip", "freeze"]:
            return done(self.freeze_text())
        if rest[:2] == ["pip", "install"]:
            return done()
        assert rest[:2] == ["tool", "install"], cmd
        if self.fail_install and "stage-" not in extra.get("UV_TOOL_DIR", ""):      # the scratch install works, the one in place fails
            return done("", 1, "resolution failed")
        version = next(a.split("==")[1] for a in rest if "==" in a)
        self.install_files(extra["UV_TOOL_DIR"] + "/litellm", version, self.migrations_here() + ["20260901000000_new"] if version != self.installed else self.migrations_here())
        return done()

    def systemctl(self, rest, done):
        if rest[0] == "show":
            return done("Wed 2026-12-09 10:00:00 UTC" if "ExecMainStartTimestamp" in rest else "4242")
        if rest[0] in ("restart", "start"):
            self.up, self.started = True, time.time() + 10
        elif rest[0] == "stop":
            self.up = False
        elif rest[0] == "is-active":
            return done("active" if self.up else "inactive")
        return done()

    def http(self, url, method="GET", body=None, headers=None, timeout=15):
        path = url.split("127.0.0.1:4000", 1)[1]
        if path == "/health/readiness":
            return (200, {"status": "healthy", "db": "connected"}) if self.up else (503, None)
        if path == "/health/backlog":
            return 200, {"in_flight_requests": self.in_flight + 1}
        if path == "/key/generate":
            return (500, None) if self.keygen_fails_on == self.tool_version() else (200, {"key": "sk-probe"})
        if path == "/key/delete":
            return 200, {}
        raise AssertionError("an unexpected request: %s" % url)

    def fetch(self, url, headers=None, timeout=20):
        self.upstream.append(url)
        if url == "https://pypi.org/pypi/litellm/json":
            return fixture("pypi-litellm.json")
        if url == "https://api.github.com/advisories/GHSA-7hp6-4w63-5g45":
            return fixture("github-GHSA-7hp6-4w63-5g45.json")
        found = url.split("/")
        if url.startswith("https://pypi.org/pypi/") and len(found) == 7:      # one release's page: its files (for the lock) and its advisories
            name, version = found[4], found[5]
            page = json.loads(fixture("pypi-litellm-1.99.0.json")) if (name, version) == ("litellm", "1.99.0") else {"vulnerabilities": []}
            page["urls"] = [] if name in self.no_file_for else [{"filename": "%s-%s-py3-none-any.whl" % (name.replace("-", "_"), version),
                                                                "digests": {"sha256": fake_hash(name, version)}}]
            return json.dumps(page)
        raise urllib.error.URLError("no network in tests: " + url)

    # -- running the tool against this gateway
    def __enter__(self):
        self.saved = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        self.patched = {k: getattr(U, k) for k in ("run", "http", "fetch", "sleep")}
        U.run, U.http, U.fetch, U.sleep = self.run, self.http, self.fetch, lambda seconds: None
        return self

    def __exit__(self, *exc):
        for key, value in self.patched.items():
            setattr(U, key, value)
        for key, value in self.saved.items():
            os.environ.pop(key, None) if value is None else os.environ.__setitem__(key, value)
        shutil.rmtree(self.root, ignore_errors=True)

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = U.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def changed(self):
        """The commands this run issued that change something on the host (everything that is not a read)."""
        def is_read(call):
            name, rest = os.path.basename(call[0]), call[1:]
            return (name in ("date", "psql") or (name == "uv" and rest[:2] == ["pip", "freeze"]) or (name == "systemctl" and rest[:1] == ["show"])
                    or (name == "pg_restore" and "--list" in rest))
        return [c for c in self.calls if not is_read(c)]

    def notices(self):
        path = self.env["FREE_LLM_NOTICES"]
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def history(self):
        path = os.path.join(self.paths["state"], "litellm-upgrade.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def upgraded(self, *extra_args):
        return self.main("upgrade", "--post-install", "fixer --apply {tool}", "--boot-wait", "1", "--wait", "1", *extra_args)


def index_of(calls, *words, after=-1):
    for i, call in enumerate(calls):
        if i > after and all(w in [os.path.basename(call[0])] + call[1:] for w in words):
            return i
    return -1


# ---------------------------------------------------------------------------------------------- the pin
def test_the_pin_in_release_toml_is_the_target():
    for pin in ("1.100.4", "1.100.5"):
        with World(pin=pin) as w:
            code, out, err = w.main("upgrade", "--dry-run", "--post-install", "fixer")
            assert code == 0, (code, out, err)
            assert "target %s" % pin in out, out
            assert "from %s" % os.path.join(w.root, "release.toml") in out, out


def test_a_version_that_is_not_the_pin_is_refused_without_off_pin():
    with World() as w:
        code, out, err = w.upgraded("1.100.5")
        assert code == 2 and "is not the pin (1.100.4)" in err, (code, err)
        assert w.changed() == [] and w.tool_version() == "1.99.0"


def test_off_pin_without_a_why_is_refused():
    with World() as w:
        code, out, err = w.upgraded("1.100.5", "--off-pin")
        assert code == 2 and "--why" in err, (code, err)
        assert w.changed() == [] and w.history() == []


def test_a_bad_version_is_refused_before_anything_is_asked():
    for bad in ("latest", "1.2.x", ">=1.100"):
        with World() as w:
            code, out, err = w.upgraded(bad, "--off-pin", "--why", "x")
            assert code == 2 and "is not a version" in err, (bad, code, err)
            assert w.upstream == [] and w.changed() == []


def test_a_version_pypi_does_not_list_is_refused():
    with World() as w:
        code, out, err = w.upgraded("9.9.9", "--off-pin", "--why", "x")
        assert code == 2 and "not a final release on PyPI" in err, (code, err)
        assert w.changed() == [] and w.tool_version() == "1.99.0"


def test_a_downgrade_is_refused():
    with World(installed="1.100.4", pin="1.98.0") as w:
        code, out, err = w.upgraded()
        assert code == 2 and "older than the installed 1.100.4" in err, (code, err)
        assert w.changed() == [] and w.tool_version() == "1.100.4"


def test_a_locally_patched_litellm_is_refused_without_post_install():
    with World() as w:
        w.write(os.path.join(w.paths["tool"], "lib", "python3.12", "site-packages", "litellm", "__init__.py"), "x = 2  # a local fix\n")
        code, out, err = w.main("upgrade", "--boot-wait", "1", "--wait", "1")
        assert code == 2 and "locally patched" in err and "litellm/__init__.py" in err, (code, err)
        assert w.changed() == [] and w.tool_version() == "1.99.0"


def test_an_upgrade_without_the_schema_switch_is_refused():
    with World(schema_switch=False) as w:
        code, out, err = w.upgraded()
        assert code == 2 and "DISABLE_SCHEMA_UPDATE=true" in err, (code, err)
        assert w.changed() == [] and w.tool_version() == "1.99.0"


# ---------------------------------------------------------------------------------------------- dry run, idle
def test_dry_run_changes_nothing():
    with World() as w:
        before, version = w.tree(), w.tool_version()
        code, out, err = w.main("upgrade", "--dry-run", "--post-install", "fixer --apply {tool}")
        assert code == 0 and "--dry-run: nothing was changed" in out and "backup to" in out, (code, out, err)
        assert w.changed() == [], w.changed()
        assert w.tree() == before and w.tool_version() == version
        assert w.notices() == [] and w.history() == [] and not os.path.exists(os.path.join(w.root, "reload.lock"))


def test_dry_run_lists_what_a_real_run_would_refuse():
    with World(schema_switch=False) as w:
        code, out, err = w.main("upgrade", "--dry-run", "--post-install", "fixer")
        assert code == 3 and "a real run would REFUSE: DISABLE_SCHEMA_UPDATE=true" in out, (code, out)
        assert w.changed() == []


def test_a_gateway_that_never_goes_idle_is_not_upgraded():
    with World(in_flight=5) as w:
        code, out, err = w.upgraded()
        assert code == 2 and "5 request(s) in flight" in err, (code, err)
        assert index_of(w.calls, "pg_dump") == -1 and w.tool_version() == "1.99.0", "no backup was made and nothing was installed in place"
        assert not [c for c in w.calls if c[:2] == ["systemctl", "restart"]]


# ---------------------------------------------------------------------------------------------- the upgrade and its rollback
def test_an_upgrade_installs_the_pin_from_its_lock_migrates_restarts_and_verifies():
    with World() as w:
        code, out, err = w.upgraded()
        assert code == 0, (code, out, err)
        assert w.tool_version() == PIN
        calls = w.calls
        dump = index_of(calls, "pg_dump")
        install = calls[index_of(calls, "tool", "install", "--force", after=dump)]
        assert "--with-requirements" in install and install[install.index("--with-requirements") + 1] == os.path.join(w.root, "litellm.lock"), install
        assert index_of(calls, "pip", "install", "--require-hashes") > index_of(calls, "tool", "install", "--force", after=dump)
        order = [dump, index_of(calls, "tool", "install", "--force", after=dump), index_of(calls, "fixer"), index_of(calls, "prisma", "migrate", "deploy"),
                 index_of(calls, "systemctl", "restart")]
        assert all(i >= 0 for i in order) and order == sorted(order), order
        assert "20260901000000_new" in w.applied
        backup = [d for d in os.listdir(w.paths["backups"]) if d.startswith("litellm-")]
        assert len(backup) == 1 and os.path.exists(os.path.join(w.paths["backups"], backup[0], "db.dump"))
        assert U.dist("litellm", os.path.join(w.paths["backups"], backup[0], "uv-tool"))[0] == "1.99.0"
        assert [h["outcome"] for h in w.history()][-1].startswith("ok") and "verified" in w.notices()[-1]["text"]
        assert "s3cr3t-pw" not in out + err and MASTER not in out + err


def test_a_failed_verify_rolls_back_to_the_old_version_and_restores_the_database():
    with World() as w:
        w.keygen_fails_on = PIN                                          # the new version cannot write a key through Prisma
        code, out, err = w.upgraded()
        assert code == 1 and "rolling back" in out and "rollback verified: 1.99.0 is back" in out, (code, out, err)
        assert w.tool_version() == "1.99.0" and w.up
        assert "20260901000000_new" not in w.migrations_here()
        assert [c for c in w.local if "dropdb" in c] and [c for c in w.local if "pg_restore" in c], w.local   # the migration ran, so the database goes back
        assert len([c for c in w.calls if c[0] == "fixer"]) == 2, "the local fixes run after the install and again after the rollback"
        assert w.history()[-1]["outcome"].startswith("rolled back") and "rolled back" in w.notices()[-1]["text"]
        with open(os.path.join(w.paths["etc"], "config.yaml"), encoding="utf-8") as handle:
            assert handle.read() == w.config_text
        assert not os.path.exists(w.paths["tool"] + ".upgrade-failed")


def test_a_failed_install_rolls_back_and_leaves_the_old_version_running():
    with World() as w:
        w.fail_install = True
        code, out, err = w.upgraded()
        assert code == 1 and "uv tool install failed" in out, (code, out, err)
        assert w.tool_version() == "1.99.0" and w.up
        assert not [c for c in w.local if "dropdb" in c], "no migration ran, so the database is left alone"
        assert w.history()[-1]["outcome"].startswith("rolled back")


def test_an_upgrade_at_the_pin_is_a_no_op():
    with World(installed=PIN) as w:
        code, out, err = w.upgraded()
        assert code == 0 and "nothing to do" in out and w.changed() == [], (code, out)


# ---------------------------------------------------------------------------------------------- status
def test_status_reports_the_advisory_against_the_installed_version():
    with World() as w:
        code, out, err = w.main("status", "--json")
        row = json.loads(out)
        assert code == 0 and row["installed"] == "1.99.0" and row["pin"] == PIN, row
        assert [a["id"] for a in row["advisories"]] == ["GHSA-7hp6-4w63-5g45"], row["advisories"]
        assert row["advisories"][0]["severity"] == "high" and row["advisories"][0]["cvss"] == 8.1
        assert row["latest"] == "1.100.4", "the smallest release that fixes it, not the newest settled one (1.100.5)"
        assert "litellm-upgrade upgrade 1.100.4 --off-pin" in row["security_command"]
        assert w.changed() == []


def test_status_tells_the_notice_hook_once_about_a_high_advisory():
    with World() as w:
        assert w.main("status", "--notify")[0] == 0
        assert w.main("status", "--notify")[0] == 0
        notes = w.notices()
        assert len(notes) == 1 and notes[0]["urgent"] is True and "GHSA-7hp6-4w63-5g45" in notes[0]["text"] and notes[0]["source"] == "litellm-upgrade", notes


def test_status_without_an_advisory_says_none_and_sends_nothing():
    with World(installed=PIN) as w:
        code, out, err = w.main("status", "--json", "--notify")
        assert code == 0 and json.loads(out)["advisories"] == [] and w.notices() == []


def test_status_no_refresh_asks_no_upstream():
    with World() as w:
        code, out, err = w.main("status", "--no-refresh")
        assert code == 0 and w.upstream == [] and "installed 1.99.0" in out, (code, out)


def test_status_says_whether_the_live_environment_agrees_with_the_lock():
    with World(installed=PIN) as w:
        assert "the live environment agrees with it" in w.main("status", "--no-refresh")[1]
    with World(installed="1.99.0") as w:
        out = w.main("status", "--no-refresh")[1]
        assert "the live environment DIFFERS" in out and "litellm: environment 1.99.0, lock 1.100.4" in out, out


# ---------------------------------------------------------------------------------------------- freeze-lock
def test_freeze_lock_equals_the_live_environment():
    with World() as w:
        target = os.path.join(w.root, "out", "litellm.lock")
        code, out, err = w.main("freeze-lock", target)
        assert code == 0, (code, out, err)
        with open(target, encoding="utf-8") as handle:
            lock = pins.parse_lock(handle.read())
        assert pins.diff(lock, w.freeze_text()) == [], "the lock and the environment name the same packages at the same versions"
        assert set(lock) == {"litellm", "prisma", "google-cloud-aiplatform", "httpx"}
        assert lock["httpx"] == ("0.27.2", [fake_hash("httpx", "0.27.2")]), "each package carries the sha256 PyPI lists"
        assert pins.main(["pins.py", "check-lock", target]) == 0


def test_freeze_lock_is_read_only_on_the_gateway():
    with World() as w:
        before = w.tree()
        assert w.main("freeze-lock", os.path.join(w.root, "out.lock"))[0] == 0
        assert w.changed() == [] and w.tree() == before
        assert all(u.startswith("https://pypi.org/pypi/") for u in w.upstream), w.upstream


def test_freeze_lock_refuses_a_package_pypi_has_no_file_for_and_writes_nothing():
    with World(no_file_for=["httpx"]) as w:
        target = os.path.join(w.root, "out.lock")
        code, out, err = w.main("freeze-lock", target)
        assert code == 2 and "PyPI lists no file for httpx==0.27.2" in err, (code, err)
        assert not os.path.exists(target)


# ---------------------------------------------------------------------------------------------- schema-switch, baseline
def test_schema_switch_sets_the_switch_once_and_keeps_every_secret():
    with World(schema_switch=False) as w:
        path = os.path.join(w.paths["etc"], ".env")
        with open(path, encoding="utf-8") as handle:
            before = handle.read()
        assert w.main("schema-switch")[0] == 0 and w.main("schema-switch")[0] == 0
        with open(path, encoding="utf-8") as handle:
            after = handle.read()
        assert after.count("DISABLE_SCHEMA_UPDATE=true") == 1 and after.startswith(before.rstrip("\n")), after
        assert "LITELLM_MASTER_KEY=%s" % MASTER in after and "PROVIDER_KEY=also-secret" in after
        assert oct(os.stat(path).st_mode & 0o777) == "0o600" and os.path.exists(path + ".bak-schema-switch")
        out = w.main("schema-switch")[1]
        assert MASTER not in out and "also-secret" not in out


def test_schema_switch_dry_run_writes_nothing():
    with World(schema_switch=False) as w:
        before = w.tree()
        code, out, err = w.main("schema-switch", "--dry-run")
        assert code == 0 and "nothing was changed" in out and w.tree() == before


def test_baseline_dry_run_changes_nothing_and_says_what_it_would_prove():
    with World(ledger=False) as w:
        before = w.tree()
        code, out, err = w.main("baseline", "--dry-run")
        assert code == 0 and "no ledger" in out and "shadow database" in out and "nothing was changed" in out, (code, out, err)
        assert w.changed() == [] and w.tree() == before


def test_baseline_refuses_a_database_that_is_not_on_this_host():
    with World(ledger=False) as w:
        env_path = os.path.join(w.paths["etc"], ".env")
        with open(env_path, encoding="utf-8") as handle:
            text = handle.read().replace("@127.0.0.1:", "@db.example.net:")
        w.write(env_path, text, 0o600)
        code, out, err = w.main("baseline")
        assert code == 2 and "not on this host" in err, (code, err)
        assert w.changed() == []


# ---------------------------------------------------------------------------------------------- the runner
def main():
    names = [n for n in sorted(globals()) if n.startswith("test_")]
    names.sort(key=lambda n: globals()[n].__code__.co_firstlineno)
    failed = []
    for name in names:
        label = name[5:].replace("_", " ")
        try:
            globals()[name]()
            print("ok:   " + label)
        except BaseException:                                            # noqa: BLE001 - one test failing must not hide the others
            print("FAIL: " + label)
            traceback.print_exc(limit=-3)
            failed.append(label)
    print("\n%d tests, %d failed" % (len(names), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
