# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""nmcore.edition.app_root() for KiroCrew's installed copy of the app (E3).

KiroCrew does not run the app inside a NeptuneMemory tree: it copies
``integrations/kirocrew`` to ``<crew>/apps/neptune-memory`` and records where
the copy came from in that directory's ``installed.json`` (``source``). From
there ``Path(__file__).parents[3]`` is ``<crew>``, which has no core, so every
caller of ``tree_context()`` (the tool catalog, host tooling, app extensions)
failed or fell back. ``app_root()`` must find the paired tree: the app's own
tree when it runs in one, else the tree the installed copy came from, else
the App Store's clone. With none of them it keeps the old answer, a directory
without a core, so a caller's own fallback (the configured checkout) applies.

Each case runs in a fresh interpreter importing nmcore from the copy, like
test_nmcore_edition.py, because what is under test is where modules load from.

@module test.test_nmcore_edition_app_root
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


def _tree(dest: Path) -> Path:
    """A public NeptuneMemory tree: the core package and the app's nmcore."""
    shutil.copytree(REPO_ROOT / "neptune_memory", dest / "neptune_memory",
                    ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(APP_ROOT / "nmcore", dest / "integrations" / "kirocrew" / "nmcore",
                    ignore=shutil.ignore_patterns("__pycache__"))
    (dest / "bin").mkdir()
    (dest / "bin" / "setup").write_text("", encoding="utf-8")
    return dest


def _installed_copy(crew: Path, source: str | None) -> Path:
    """``<crew>/apps/neptune-memory`` as KiroCrew lays it out (app files only)."""
    app = crew / "apps" / "neptune-memory"
    shutil.copytree(APP_ROOT / "nmcore", app / "nmcore",
                    ignore=shutil.ignore_patterns("__pycache__"))
    (app / "data").mkdir()
    if source is not None:
        (app / "installed.json").write_text(json.dumps(
            {"name": "neptune-memory", "source": source}), encoding="utf-8")
    return app


def _run(app: Path, code: str, env_extra: dict | None = None) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "KIROCREW_HOME")}
    env["NM_KIROCREW_DATA_DIR"] = str(app / "data")
    env.update(env_extra or {})
    prelude = (f"import sys, json\nsys.path.insert(0, {str(app)!r})\n"
               "from nmcore import edition as E\n")
    proc = subprocess.run([sys.executable, "-c", prelude + textwrap.dedent(code)],
                          capture_output=True, text=True, env=env, cwd=str(app), timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


_DESCRIBE = """
out = {"root": str(E.app_root())}
try:
    ctx = E.tree_context()
    out["cls"] = type(ctx).__name__
    out["nm"] = sys.modules["neptune_memory"].__file__
except E.EditionUnavailable as exc:
    out["error"] = str(exc)
print(json.dumps(out))
"""


def test_the_installed_copy_reads_the_tree_it_was_installed_from(tmp_path):
    tree = _tree(tmp_path / "checkout")
    app = _installed_copy(tmp_path / "crew", str(tree / "integrations" / "kirocrew"))
    got = _run(app, _DESCRIBE)
    assert got["root"] == str(tree.resolve()), got
    assert got["cls"] == "DefaultEditionContext", got
    assert got["nm"].startswith(str(tree.resolve()) + os.sep), got


def test_without_a_source_the_store_clone_is_the_tree(tmp_path):
    crew = tmp_path / "crew"
    store = _tree(crew / "app-sources" / "neptune-memory")
    (store / ".git").mkdir()
    app = _installed_copy(crew, None)
    got = _run(app, _DESCRIBE)
    assert got["root"] == str(store.resolve()), got
    assert got["nm"].startswith(str(store.resolve()) + os.sep), got


def test_a_source_that_is_not_a_tree_is_skipped(tmp_path):
    """A recorded source with no core next to it (moved, deleted, or not an
    ``integrations/kirocrew`` dir) is not trusted; the store clone is next."""
    crew = tmp_path / "crew"
    store = _tree(crew / "app-sources" / "neptune-memory")
    (store / ".git").mkdir()
    stray = tmp_path / "stray" / "integrations" / "kirocrew"
    stray.mkdir(parents=True)
    app = _installed_copy(crew, str(stray))
    assert _run(app, _DESCRIBE)["root"] == str(store.resolve())
    (app / "installed.json").write_text("not json", encoding="utf-8")
    assert _run(app, _DESCRIBE)["root"] == str(store.resolve())


def test_with_no_tree_the_answer_has_no_core_and_the_loader_fails_closed(tmp_path):
    """Nothing to pair with: the old answer stands (``<crew>``, no core), so a
    caller's own fallback to the configured checkout still applies, and
    ``tree_context()`` fails closed instead of answering public."""
    crew = tmp_path / "crew"
    app = _installed_copy(crew, None)
    got = _run(app, _DESCRIBE)
    assert got["root"] == str(crew.resolve()), got
    assert not (Path(got["root"]) / "neptune_memory" / "plugins.py").exists()
    assert "has no neptune_memory/plugins.py" in got["error"], got


def test_an_app_inside_a_tree_still_uses_that_tree(tmp_path):
    """The source checkout case (the app run in place, e.g. a dev install)
    wins over any installed.json the tree might carry."""
    tree = _tree(tmp_path / "checkout")
    other = _tree(tmp_path / "other")
    app = tree / "integrations" / "kirocrew"
    (app / "data").mkdir()
    (app / "installed.json").write_text(json.dumps(
        {"source": str(other / "integrations" / "kirocrew")}), encoding="utf-8")
    assert _run(app, _DESCRIBE)["root"] == str(tree.resolve())
