# -*- coding: utf-8 -*-
"""`litellm/modelplan-install`: which source layouts it accepts. Plain assertions, offline, nothing installed: `python3 tests/modelplan-install.py`.

The source tree it installs from is this repository's own layout (`litellm/modelplan/`, `litellm/model-plan`); the layout an older source tree
had (`devtools-stacks/litellm/...`) is still read.
"""
import importlib.machinery
import importlib.util
import os
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
SCRATCH = tempfile.mkdtemp(prefix="tmp-modelplan-install-")
os.environ["FREE_LLM_LIB"] = os.path.join(ROOT, "lib")
failed = []


def check(claim, ok, detail=""):
    print("  %-120s %s%s" % (claim, "ok" if ok else "FAILED", "  " + str(detail)[:400] if detail and not ok else ""))
    if not ok:
        failed.append(claim)


loader = importlib.machinery.SourceFileLoader("modelplan_install_tool", os.path.join(ROOT, "litellm", "modelplan-install"))
tool = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(tool)


def tree(*parts):
    """A source tree under SCRATCH with the package and the entry at `parts`; its path."""
    top = tempfile.mkdtemp(dir=SCRATCH)
    base = os.path.join(top, *parts)
    os.makedirs(os.path.join(base, "modelplan"))
    for name in (os.path.join("modelplan", "__init__.py"), "model-plan"):
        with open(os.path.join(base, name), "w", encoding="utf-8") as handle:
            handle.write("# fixture\n")
    return top


def loaded(source):
    """(the litellm directory load_source found, relative to the copied tree) or the refusal text."""
    try:
        copy, found = tool.load_source(types.SimpleNamespace(source_dir=source, source_tar=None))
    except tool.pkginstall.InstallError as error:
        return str(error)
    try:
        return os.path.relpath(found, copy)
    finally:
        shutil.rmtree(copy, ignore_errors=True)


try:
    check("a source laid out like this repository (litellm/modelplan, litellm/model-plan) is accepted", loaded(tree("litellm")) == "litellm")
    check("compat: a source laid out as devtools-stacks/litellm is still accepted",
          loaded(tree("devtools-stacks", "litellm")).replace(os.sep, "/") == "devtools-stacks/litellm")
    both = tree("litellm")
    shutil.copytree(os.path.join(both, "litellm"), os.path.join(both, "devtools-stacks", "litellm"))
    check("when both layouts are present the plain one is used", loaded(both) == "litellm")
    refusal = loaded(tempfile.mkdtemp(dir=SCRATCH))
    check("a source with neither layout is refused with a message that names the layout to use",
          "litellm/modelplan/" in refusal and "devtools" not in refusal, refusal)
finally:
    shutil.rmtree(SCRATCH, ignore_errors=True)

if failed:
    print("\n%d FAILED" % len(failed))
    sys.exit(1)
print("\nall modelplan-install checks hold")
