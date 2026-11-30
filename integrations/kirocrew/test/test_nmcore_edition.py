# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""nmcore.edition: the app tree's EditionContext (edition hooks v4, E1).

Each case runs in a fresh interpreter, because the loader's whole point is
which tree ``neptune_memory`` and the companion are imported from, and this
test process may already hold a copy.

@module test.test_nmcore_edition
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import pytest  # noqa: F401  (the trusted lane runs a wrapped file directly only when it imports pytest)
import textwrap
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = APP_ROOT.parent.parent
OVERLAY = REPO_ROOT / "edition" / "deploy_overlay.py"


def _run(code: str, *args: str) -> dict:
    """Run ``code`` with nmcore importable; it prints one JSON object."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    prelude = (f"import sys, json\nsys.path.insert(0, {str(APP_ROOT)!r})\n"
               "from nmcore import edition as E\n")
    proc = subprocess.run([sys.executable, "-c", prelude + textwrap.dedent(code),
                           *args], capture_output=True, text=True, env=env,
                          cwd=str(APP_ROOT), timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


_DESCRIBE = """
def describe(root=None, edition=None):
    try:
        ctx = E.tree_context(root, edition)
    except E.EditionUnavailable as exc:
        return {"error": str(exc)}
    mod = sys.modules[type(ctx).__module__]
    return {"cls": type(ctx).__name__, "file": getattr(mod, "__file__", ""),
            "version": ctx.contract_version,
            "nm": sys.modules["neptune_memory"].__file__}
"""


def _copy_core(dest: Path) -> Path:
    """A tree holding a copy of this repo's core package only."""
    shutil.copytree(REPO_ROOT / "neptune_memory", dest / "neptune_memory",
                    ignore=shutil.ignore_patterns("__pycache__"))
    return dest


def test_app_root_is_the_repo_root():
    assert _run("print(json.dumps({'root': str(E.app_root())}))") == {
        "root": str(REPO_ROOT.resolve())}


def test_this_tree_loads_its_own_edition():
    """The app tree's answer comes from the app tree: the core is imported
    from it, and on an internal tree (deploy overlay present) so is the one
    companion; a public tree gets the defaults."""
    got = _run(_DESCRIBE + "print(json.dumps(describe()))")
    root = str(REPO_ROOT.resolve())
    assert got["nm"].startswith(root + os.sep), got
    if OVERLAY.is_file():
        assert got["cls"] != "DefaultEditionContext", got
        assert got["file"].startswith(os.path.join(root, "edition") + os.sep)
    else:
        assert got["cls"] == "DefaultEditionContext", got
    assert got["version"] == 6


def test_public_copy_gets_defaults_and_loads_no_plugin_code(tmp_path):
    """No deploy overlay: oss, even with a companion's sources in the tree."""
    tree = _copy_core(tmp_path / "pub")
    pkg = tree / "edition" / "nm_fixture_spy"
    pkg.mkdir(parents=True)
    (pkg / "pyproject.toml").write_text(
        '[project]\nname = "nm-fixture-spy"\nversion = "0.1.0"\n\n'
        '[project.entry-points."neptune_memory.plugins"]\n'
        'fixture = "nm_fixture_spy:Ctx"\n')
    (pkg / "__init__.py").write_text("raise SystemExit('companion imported')\n")
    got = _run(_DESCRIBE + """
out = describe(sys.argv[1])
out["spy"] = "nm_fixture_spy" in sys.modules
print(json.dumps(out))
""", str(tree))
    assert got["cls"] == "DefaultEditionContext", got
    assert got["nm"].startswith(str(tree.resolve()) + os.sep)
    assert got["spy"] is False


def test_internal_tree_without_its_companion_fails_closed(tmp_path):
    """An internal tree whose companion cannot load raises; no silent
    fallback to the public behaviour. A failure is not cached: once the
    companion is there, the next call loads it."""
    tree = _copy_core(tmp_path / "internal")
    (tree / "edition").mkdir()
    (tree / "edition" / "deploy_overlay.py").write_text(
        'DEFAULT_EDITION = "amazon"\n')
    pkg = tree / "edition" / "nm_fixture_companion"
    got = _run(_DESCRIBE + """
from pathlib import Path
first = describe(sys.argv[1])
pkg = Path(sys.argv[2])
pkg.mkdir()
(pkg / "pyproject.toml").write_text(
    '[project]\\nname = "nm-fixture-companion"\\nversion = "0.1.0"\\n\\n'
    '[project.entry-points."neptune_memory.plugins"]\\n'
    'fixture = "nm_fixture_companion:Ctx"\\n')
(pkg / "__init__.py").write_text(
    "from neptune_memory.plugins import DefaultEditionContext\\n"
    "class Ctx(DefaultEditionContext):\\n    contract_version = 6\\n")
second = describe(sys.argv[1])
again = E.tree_context(sys.argv[1]) is E.tree_context(sys.argv[1])
print(json.dumps({"first": first, "second": second, "cached": again}))
""", str(tree), str(pkg))
    assert "exactly one" in got["first"]["error"], got
    assert got["second"]["cls"] == "Ctx", got
    assert got["second"]["file"].startswith(str(pkg.resolve()))
    assert got["cached"] is True


def test_core_imported_from_another_tree_is_refused(tmp_path):
    """Core and companion always come from the same tree."""
    other = _copy_core(tmp_path / "other")
    got = _run(_DESCRIBE + """
sys.path.insert(0, sys.argv[1])
import neptune_memory
sys.path.remove(sys.argv[1])
print(json.dumps(describe()))
""", str(other))
    assert "already imported from" in got["error"], got


def test_tree_without_a_core_is_refused(tmp_path):
    got = _run(_DESCRIBE + "print(json.dumps(describe(sys.argv[1])))",
               str(tmp_path))
    assert "no neptune_memory/plugins.py" in got["error"], got
