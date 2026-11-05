# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An in-gateway reload must run the NEW nmcore, with no gateway restart.

KiroCrew reloads an app in-process (enable, reinstall, trust grant): it tears
the old generation down, drops every ``sys.modules`` key under
``_kirocrew_app_<name>.*`` and re-imports the hook module. This test drives
that sequence the way ``kiro_crew/apps/module_loader.py`` does — a dotted
synthetic package plus ``spec_from_file_location`` — over a copy of the app,
edits ``nmcore/wiring.py`` between the two loads, and checks the reloaded
hook module sees the edit. Before ``backend/_nm.py`` it did not: ``nmcore``
was cached as a plain top-level module the cleanup never touches.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import shutil
import sys
from pathlib import Path

import pytest

APP_SRC = Path(__file__).resolve().parent.parent
NS = "_kirocrew_app_neptune-memory"


def _load_like_kirocrew(app_dir: Path, dotted: str):
    """Mirror module_loader.load_app_module: synthetic parents, dotted key."""

    for name, d in [(NS, app_dir)] + [
        (f"{NS}.{seg}", app_dir / seg) for seg in dotted.split(".")[:-1]
    ]:
        if name not in sys.modules:
            pkg = importlib.util.module_from_spec(
                importlib.machinery.ModuleSpec(name, None, is_package=True)
            )
            pkg.__path__ = [str(d)]
            sys.modules[name] = pkg

    unique = f"{NS}.{dotted}"
    spec = importlib.util.spec_from_file_location(
        unique, app_dir / (dotted.replace(".", "/") + ".py")
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[unique] = mod
    spec.loader.exec_module(mod)
    return mod


def _unload_like_kirocrew():
    for key in [k for k in sys.modules if k == NS or k.startswith(NS + ".")]:
        sys.modules.pop(key, None)


@pytest.fixture
def isolated_modules():
    """Restore sys.modules/sys.path so the rest of the suite keeps its nmcore."""
    saved_mods = {k: v for k, v in sys.modules.items()
                  if k == "nmcore" or k.startswith("nmcore.") or k.startswith(NS)}
    saved_path = list(sys.path)
    yield
    for key in [k for k in sys.modules
                if k == "nmcore" or k.startswith("nmcore.") or k.startswith(NS)]:
        sys.modules.pop(key, None)
    sys.modules.update(saved_mods)
    sys.path[:] = saved_path


def test_reload_picks_up_edited_nmcore(tmp_path, isolated_modules):
    app = tmp_path / "neptune-memory"
    shutil.copytree(APP_SRC / "backend", app / "backend",
                    ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(APP_SRC / "nmcore", app / "nmcore",
                    ignore=shutil.ignore_patterns("__pycache__"))

    first = _load_like_kirocrew(app, "backend.hooks")
    assert Path(first.wiring.__file__).resolve().parent == (app / "nmcore").resolve()
    assert not hasattr(first.wiring, "RELOAD_MARKER")

    # A reinstall/upgrade lands new code on disk...
    wiring_py = app / "nmcore" / "wiring.py"
    wiring_py.write_text(wiring_py.read_text(encoding="utf-8")
                         + "\nRELOAD_MARKER = 'gen2'\n", encoding="utf-8")

    # ...KiroCrew tears down the old generation and re-imports the hook module.
    _unload_like_kirocrew()
    second = _load_like_kirocrew(app, "backend.hooks")

    assert getattr(second.wiring, "RELOAD_MARKER", None) == "gen2"
    assert second.nmcore is not first.nmcore
    assert sys.modules["nmcore.wiring"] is second.wiring


def test_two_modules_in_one_load_share_one_nmcore(tmp_path, isolated_modules):
    """The on_startup/on_shutdown pair loads hooks.py twice in one generation;
    both executions must bind the SAME nmcore, not purge each other's."""
    app = tmp_path / "neptune-memory"
    shutil.copytree(APP_SRC / "backend", app / "backend",
                    ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(APP_SRC / "nmcore", app / "nmcore",
                    ignore=shutil.ignore_patterns("__pycache__"))
    a = _load_like_kirocrew(app, "backend.hooks")
    b = _load_like_kirocrew(app, "backend.hooks")
    assert a.nmcore is b.nmcore and a.wiring is b.wiring


def _copy_app(tmp_path):
    app = tmp_path / "neptune-memory"
    for sub in ("backend", "nmcore"):
        shutil.copytree(APP_SRC / sub, app / sub,
                        ignore=shutil.ignore_patterns("__pycache__"))
    return app


def test_a_reload_during_a_maintenance_job_keeps_the_running_generation(
        tmp_path, isolated_modules):
    """purging nmcore under a running admin job hands it the next
    generation's submodules and frees its single-job slot."""
    app = _copy_app(tmp_path)
    first = _load_like_kirocrew(app, "backend._nm")
    admin = sys.modules.setdefault("nmcore.admin", type(sys)("nmcore.admin"))
    admin.running = lambda: True
    _unload_like_kirocrew()
    second = _load_like_kirocrew(app, "backend._nm")
    assert second.DEFERRED is True and second.EVICTED == []
    assert second.nmcore is first.nmcore

    admin.running = lambda: False
    _unload_like_kirocrew()
    third = _load_like_kirocrew(app, "backend._nm")
    assert third.DEFERRED is False and "nmcore" in third.EVICTED
    assert third.nmcore is not first.nmcore


def test_state_and_admin_locks_survive_a_reload(tmp_path, isolated_modules):
    """Old-generation request threads and the new generation must share one
    _STATE_LOCK / admin lock, or a bindings RMW can be lost across them."""
    app = _copy_app(tmp_path)
    first = _load_like_kirocrew(app, "backend._nm")
    lock1 = first.nmcore._STATE_LOCK
    admin_lock1 = __import__("nmcore.admin", fromlist=["_lock"])._lock
    _unload_like_kirocrew()
    second = _load_like_kirocrew(app, "backend._nm")
    assert second.nmcore is not first.nmcore
    assert second.nmcore._STATE_LOCK is lock1
    assert __import__("nmcore.admin", fromlist=["_lock"])._lock is admin_lock1


def test_doctor_reports_nmcore_changed_on_disk(tmp_path, isolated_modules):
    """A Maintenance Update / hand copy changes nmcore/ without a reload."""
    app = _copy_app(tmp_path)
    mod = _load_like_kirocrew(app, "backend._nm")
    nm = mod.nmcore

    def check():
        return next(c for c in nm.doctor({})["checks"] if c["name"] == "nmcore_current")

    assert check()["ok"], check()
    (app / "nmcore" / "wiring.py").write_text(
        (app / "nmcore" / "wiring.py").read_text() + "\n# upgraded\n")
    c = check()
    assert not c["ok"] and "!= on disk" in c["detail"]
