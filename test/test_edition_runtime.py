# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The edition travels with the tree that actually runs (R22, T111).

T32 stamps ``EDITION`` into the built wheel, but no runtime path imports the
wheel: ``bin/setup`` copies the checkout's ``neptune_memory/`` into the
workspace deploy dir and ``bin/mcp-server`` and the hooks put that copy first
on ``sys.path``; Fargate and the test image put ``/app`` first via
``PYTHONPATH``. These tests check that the stamp lands in those trees, and
that an installed companion with an ``oss`` tree is reported instead of
silently ignored.
"""
import importlib.machinery
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SETUP = ROOT / "bin" / "setup"
SRC_EDITION = ROOT / "neptune_memory" / "edition.py"
STAMP = ROOT / "neptune_memory" / "edition_stamp.py"
ENV = "NEPTUNE_MEMORY_BUILD_EDITION"


def _load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader, origin=str(path))
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = str(path)
    loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def nm_setup():
    return _load("nm_setup_t111", SETUP)


@pytest.fixture(scope="module")
def stamp():
    return _load("nm_edition_stamp_t111", STAMP)


def _edition_seen_from(tree):
    """EDITION as an interpreter with ``tree`` first on sys.path sees it.

    ``-S`` keeps the test venv's (editable) install of the checkout out of
    the picture: the question is what the tree itself carries. The insert
    mirrors bin/mcp-server and the hooks.
    """
    code = ("import sys; sys.path.insert(0, sys.argv[1]); "
            "from neptune_memory import edition; "
            "print(edition.EDITION, edition.__file__)")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    out = subprocess.run([sys.executable, "-S", "-c", code, str(tree)],
                         check=True, capture_output=True, text=True,
                         env=env, cwd="/").stdout.split()
    assert Path(out[1]).resolve().is_relative_to(Path(tree).resolve()), out
    return out[0]


def _src_edition_line():
    return re.search(r'^EDITION = "[a-z]+"$', SRC_EDITION.read_text(),
                     re.MULTILINE).group(0)


# Edition of the tree under test, read once before any test runs. The
# checked-in source says "oss"; a tree stamped for an internal run (Fargate
# /app with build_edition=amazon) says "amazon". Tests compare against this,
# never a literal, so they check the same things in either tree.
TREE_EDITION = re.search(r'^EDITION = "([a-z]+)"$', SRC_EDITION.read_text(),
                         re.MULTILINE).group(1)
TREE_EDITION_LINE = f'EDITION = "{TREE_EDITION}"'
# The edition the tree is not: stamping to it must visibly change the tree.
OTHER_EDITION = "amazon" if TREE_EDITION == "oss" else "oss"


# ---------------------------------------------------------------------------
# bin/setup deploy copy
# ---------------------------------------------------------------------------

def test_deployed_copy_stamped(nm_setup, monkeypatch, tmp_path, capsys):
    deploy = tmp_path / "neptune-memory"

    monkeypatch.setenv(ENV, "amazon")
    nm_setup._deploy_package(str(ROOT), str(deploy))
    assert _edition_seen_from(deploy) == "amazon"
    # The checkout is never stamped.
    assert _src_edition_line() == TREE_EDITION_LINE
    # The deployed launcher still finds the stamped copy via its own
    # sys.path insert (its parent dir), not the checkout.
    assert (deploy / "bin" / "mcp-server").is_file()

    # The deployed edition is recorded inside the deploy dir, and nothing
    # new appears next to it in the user's folder.
    marker = deploy / ".edition"
    assert marker.read_text().strip() == "amazon"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["neptune-memory"]

    # A redeploy with the variable unset is refused: it would silently ship
    # the checked-in oss edition over an amazon deploy. Nothing is touched.
    monkeypatch.delenv(ENV)
    with pytest.raises(SystemExit) as exc:
        nm_setup._deploy_package(str(ROOT), str(deploy))
    assert exc.value.code != 0
    err = capsys.readouterr().err
    assert "amazon" in err and ENV in err
    assert _edition_seen_from(deploy) == "amazon"
    assert marker.read_text().strip() == "amazon"
    assert not (tmp_path / "neptune-memory.staging").exists()

    # Naming the edition keeps it ...
    monkeypatch.setenv(ENV, "amazon")
    nm_setup._deploy_package(str(ROOT), str(deploy))
    assert _edition_seen_from(deploy) == "amazon"
    # ... and an explicit oss is the only way back to the public edition.
    monkeypatch.setenv(ENV, "oss")
    nm_setup._deploy_package(str(ROOT), str(deploy))
    assert _edition_seen_from(deploy) == "oss"
    assert marker.read_text().strip() == "oss"
    # Over an oss deploy the variable stays optional: the tree's own
    # edition is deployed (oss as checked in, amazon in a stamped tree).
    monkeypatch.delenv(ENV)
    nm_setup._deploy_package(str(ROOT), str(deploy))
    assert _edition_seen_from(deploy) == TREE_EDITION
    assert marker.read_text().strip() == TREE_EDITION

    # An unknown value stops setup before the deployed package is touched.
    monkeypatch.setenv(ENV, "bogus")
    before = (deploy / "neptune_memory" / "edition.py").read_text()
    with pytest.raises(SystemExit) as exc:
        nm_setup._deploy_package(str(ROOT), str(deploy))
    assert exc.value.code != 0
    assert "bogus" in capsys.readouterr().err
    assert (deploy / "neptune_memory" / "edition.py").read_text() == before
    assert not (tmp_path / "neptune-memory.staging").exists()
    assert _src_edition_line() == TREE_EDITION_LINE


@pytest.mark.parametrize("marker", [None, "oss", "garbage"])
def test_downgrade_refused_whatever_the_marker_says(nm_setup, monkeypatch,
                                                    tmp_path, capsys, marker):
    # An amazon tree with no marker (deployed before markers existed), a
    # stale oss marker (a run that failed after writing it) or an unreadable
    # one must still block an unset redeploy: a non-oss value in either the
    # marker or the tree wins.
    deploy = tmp_path / "neptune-memory"
    monkeypatch.setenv(ENV, "amazon")
    nm_setup._deploy_package(str(ROOT), str(deploy))
    path = deploy / ".edition"
    if marker is None:
        path.unlink()
    else:
        path.write_text(marker + "\n")
    monkeypatch.delenv(ENV)
    with pytest.raises(SystemExit):
        nm_setup._deploy_package(str(ROOT), str(deploy))
    assert "amazon" in capsys.readouterr().err
    assert _edition_seen_from(deploy) == "amazon"


def test_resolve_deploy_edition(stamp):
    r = stamp.resolve_deploy_edition
    assert r(None, None) is None
    assert r(None, "oss") is None
    assert r("oss", "amazon") == "oss"
    assert r("amazon", None) == "amazon"
    with pytest.raises(stamp.EditionStampError, match=ENV):
        r(None, "amazon")


def test_marker_sits_inside_deploy_and_follows_links(stamp, tmp_path):
    real = tmp_path / "disk" / "neptune-memory"
    real.mkdir(parents=True)
    link = tmp_path / "neptune-memory"
    link.symlink_to(real)
    assert stamp.marker_path(str(link)) == str(real / ".edition")
    assert stamp.marker_path(str(real) + "/") == str(real / ".edition")
    with pytest.raises(stamp.EditionStampError):
        stamp.write_marker(str(real), "bogus")


# ---------------------------------------------------------------------------
# Fargate / test image: /app on PYTHONPATH
# ---------------------------------------------------------------------------

def test_shard_imports_the_tree_under_test():
    # The interpreter tests run in (PYTHONPATH=/app on Fargate) imports the
    # tree under test, not some other installed copy. In a Fargate or test
    # image shard (NM_SHARD_ID set) that tree carries the task's edition:
    # amazon under the internal config, oss when the task names none.
    out = subprocess.run(
        [sys.executable, "-c",
         "from neptune_memory import edition; print(edition.EDITION)"],
        check=True, capture_output=True, text=True, cwd="/").stdout
    seen = out.strip()
    if os.environ.get("PYTHONPATH", "").split(os.pathsep)[0] == str(ROOT):
        assert seen == TREE_EDITION
    if os.environ.get("NM_SHARD_ID"):
        assert TREE_EDITION == (os.environ.get(ENV) or "oss")
        assert seen == TREE_EDITION


def _git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args],
                          capture_output=True, text=True)


def _edition_of_source(text):
    m = re.search(r'^EDITION = "([^"\n]*)"$', text, re.MULTILINE)
    assert m, "neptune_memory/edition.py has no plain EDITION assignment"
    return m.group(1)


def test_checked_in_edition_source_says_oss():
    # The public build is whatever the checked-in source says, so the
    # committed edition.py must say "oss". Stamping happens only in build
    # copies (setup.py, bin/setup, Fargate /app); a stamp committed by
    # running edition_stamp.py on a checkout would ship an amazon public
    # build. TREE_EDITION cannot catch that (it reads the tree itself), so
    # read the committed blob, and the staged one, which no stamp of the
    # running tree touches.
    try:
        top = _git("rev-parse", "--is-inside-work-tree")
    except FileNotFoundError:
        top = None
    if top is not None and top.returncode == 0 and top.stdout.strip() == "true":
        for rev in ("HEAD", ""):  # "" is the index (":./path")
            blob = _git("show", f"{rev}:./neptune_memory/edition.py")
            assert blob.returncode == 0, blob.stderr
            where = rev or "index"
            assert _edition_of_source(blob.stdout) == "oss", (
                f"{where}:neptune_memory/edition.py is stamped; the checked-in "
                "edition must be oss")
        return
    # No git (Fargate /app is a git-archive export): the committed blob is
    # gone, so the tree's edition must be explained by the run. Outside a
    # shard nothing stamps, so the tree must be oss; in a shard it is the
    # edition the task names (test_shard_imports_the_tree_under_test).
    expected = (os.environ.get(ENV) or "oss") if os.environ.get("NM_SHARD_ID") \
        else "oss"
    assert _edition_of_source(SRC_EDITION.read_text()) == expected


def _app_tree(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    shutil.copytree(ROOT / "neptune_memory", app / "neptune_memory",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    return app


@pytest.mark.parametrize("form", ["script", "module"])
def test_fargate_app_tree_stamped(tmp_path, form):
    app = _app_tree(tmp_path)
    if form == "script":
        # Stdlib only: runs in BUNDLE_BOOTSTRAP before any pip install.
        cmd = [sys.executable, "-S",
               str(app / "neptune_memory" / "edition_stamp.py"), str(app)]
    else:
        cmd = [sys.executable, "-S", "-m", "neptune_memory.edition_stamp",
               str(app)]
    base = {k: v for k, v in os.environ.items()
            if k not in (ENV, "PYTHONPATH")}
    run = dict(cwd=str(app), capture_output=True, text=True)

    # Unset: no-op, exit 0; the copy keeps the tree's edition.
    proc = subprocess.run(cmd, env=base, **run)
    assert proc.returncode == 0, proc.stderr
    assert _edition_seen_from(app) == TREE_EDITION

    # oss: stamped explicitly, whatever the tree said; unset then keeps it.
    proc = subprocess.run(cmd, env=dict(base, **{ENV: "oss"}), **run)
    assert proc.returncode == 0, proc.stderr
    assert _edition_seen_from(app) == "oss"
    proc = subprocess.run(cmd, env=base, **run)
    assert proc.returncode == 0, proc.stderr
    assert _edition_seen_from(app) == "oss"

    # amazon: the tree PYTHONPATH=/app imports carries it.
    proc = subprocess.run(cmd, env=dict(base, **{ENV: "amazon"}), **run)
    assert proc.returncode == 0, proc.stderr
    assert _edition_seen_from(app) == "amazon"
    # Re-stamping is idempotent.
    proc = subprocess.run(cmd, env=dict(base, **{ENV: "amazon"}), **run)
    assert proc.returncode == 0, proc.stderr
    assert _edition_seen_from(app) == "amazon"

    # Unknown value: non-zero exit, file untouched.
    before = (app / "neptune_memory" / "edition.py").read_text()
    proc = subprocess.run(cmd, env=dict(base, **{ENV: "bogus"}), **run)
    assert proc.returncode != 0
    assert "bogus" in proc.stderr
    assert (app / "neptune_memory" / "edition.py").read_text() == before

    # A tree with no edition.py fails loudly rather than stamping nothing.
    empty = tmp_path / "empty"
    empty.mkdir()
    proc = subprocess.run(cmd[:-1] + [str(empty)],
                          env=dict(base, **{ENV: "amazon"}), **run)
    assert proc.returncode != 0
    assert _src_edition_line() == TREE_EDITION_LINE


def test_setup_py_and_helper_stamp_identically(stamp, tmp_path):
    # setup.py (wheel) and edition_stamp (deploy copy, /app) must agree, or
    # the wheel and the running tree could carry different editions.
    a, b = tmp_path / "a.py", tmp_path / "b.py"
    a.write_text(SRC_EDITION.read_text())
    b.write_text(SRC_EDITION.read_text())
    code = ("import runpy, sys; sys.argv = ['setup.py', '--name']; "
            "ns = runpy.run_path(%r, "
            "run_name='nm_setup_probe'); ns['rewrite_edition'](%r)"
            % (str(ROOT / "setup.py"), str(a)))
    subprocess.run([sys.executable, "-c", code], check=True, cwd=str(ROOT),
                   env=dict(os.environ, **{ENV: "amazon"}))
    stamp.rewrite_edition(str(b), "amazon")
    assert a.read_text() == b.read_text()
    assert 'EDITION = "amazon"' in b.read_text()


def test_setup_py_uses_the_shared_helper():
    # One stamp implementation: setup.py loads edition_stamp by path and
    # carries no regex or rewrite of its own.
    text = (ROOT / "setup.py").read_text()
    assert "edition_stamp.py" in text
    assert "subn(" not in text and "re.compile" not in text
    assert "import re" not in text


# ---------------------------------------------------------------------------
# Installed companion + oss tree: warn, from metadata only
# ---------------------------------------------------------------------------

class _EP:
    group = "neptune_memory.plugins"

    def __init__(self, name):
        self.name = name
        self.value = f"nm_edition_companion:{name}"

    def load(self):  # pragma: no cover - must never run
        raise AssertionError("oss must not import plugin code")


def test_companion_installed_but_oss_warns(stamp, nm_setup, tmp_path,
                                           capsys, monkeypatch):
    msg = stamp.companion_warning("oss", entry_points=[_EP("amazon")])
    assert msg and "amazon" in msg and "oss" in msg
    assert stamp.companion_warning("oss", entry_points=[]) is None
    assert stamp.companion_warning("amazon",
                                   entry_points=[_EP("amazon")]) is None
    # Default discovery reads installed metadata and never raises.
    assert stamp.companion_warning("oss") is None or isinstance(
        stamp.companion_warning("oss"), str)

    # bin/setup reports it for an oss deployed tree after the deploy. The
    # edition is named: the tree under test may itself be stamped amazon.
    deploy = tmp_path / "neptune-memory"
    monkeypatch.setenv(ENV, "oss")
    nm_setup._deploy_package(str(ROOT), str(deploy))
    capsys.readouterr()
    nm_setup._warn_companion_with_oss(str(deploy),
                                      entry_points=[_EP("amazon")])
    out = capsys.readouterr().out
    assert "amazon" in out and "oss" in out

    monkeypatch.setenv(ENV, "amazon")
    nm_setup._deploy_package(str(ROOT), str(deploy))
    capsys.readouterr()
    nm_setup._warn_companion_with_oss(str(deploy),
                                      entry_points=[_EP("amazon")])
    assert "oss" not in capsys.readouterr().out


def _companion_site(tmp_path):
    """A site dir holding only a companion's metadata (no code)."""
    site = tmp_path / "other-venv-site"
    dist = site / "nm_edition_companion-1.0.dist-info"
    dist.mkdir(parents=True)
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: nm-edition-companion\nVersion: 1.0\n")
    (dist / "entry_points.txt").write_text(
        "[neptune_memory.plugins]\namazon = nm_edition_companion:plugin\n")
    return site


def test_companion_warning_checks_the_deploy_interpreter(nm_setup, tmp_path,
                                                         capsys, monkeypatch):
    # The companion is installed in the venv the deployed server runs with,
    # not in the interpreter running setup: the warning must still fire.
    site = _companion_site(tmp_path)
    target_python = tmp_path / "python"
    target_python.write_text(
        f"#!/bin/sh\nPYTHONPATH={site} exec {sys.executable} \"$@\"\n")
    target_python.chmod(0o755)
    deploy = tmp_path / "neptune-memory"
    monkeypatch.setenv(ENV, "oss")  # an oss deploy, whatever the tree says
    nm_setup._deploy_package(str(ROOT), str(deploy))
    capsys.readouterr()

    # Not visible to this process ...
    from importlib.metadata import entry_points
    assert not [e for e in entry_points(group="neptune_memory.plugins")
                if e.name == "amazon"]
    # ... but visible to the deploy's interpreter, which is what is checked.
    nm_setup._warn_companion_with_oss(str(deploy),
                                      pythons=[str(target_python)])
    out = capsys.readouterr().out
    assert "nm_edition_companion:plugin" in out and "oss" in out

    # The server and hooks run with sys.executable; the worker, supervisor
    # and daemon prefer the checkout's .venv python. Both are checked.
    pythons = nm_setup._target_pythons()
    assert pythons[0] == sys.executable
    venv_python = ROOT / ".venv" / "bin" / "python"
    assert (str(venv_python) in pythons) == os.access(venv_python, os.X_OK)

    # An amazon deploy needs no warning.
    monkeypatch.setenv(ENV, "amazon")
    nm_setup._deploy_package(str(ROOT), str(deploy))
    capsys.readouterr()
    nm_setup._warn_companion_with_oss(str(deploy),
                                      pythons=[str(target_python)])
    assert "oss" not in capsys.readouterr().out


def test_target_entry_points_reads_metadata_only(stamp, tmp_path):
    site = _companion_site(tmp_path)
    # The tree goes first on sys.path, as bin/mcp-server puts it.
    eps = stamp.target_entry_points(sys.executable, str(site))
    assert [(e.name, e.value) for e in eps
            if e.name == "amazon"] == [("amazon", "nm_edition_companion:plugin")]
    with pytest.raises(stamp.EditionStampError):
        stamp.target_entry_points(str(tmp_path / "no-such-python"), str(site))


def test_read_edition_parses_without_import(stamp, tmp_path):
    app = _app_tree(tmp_path)
    assert stamp.read_edition(str(app)) == TREE_EDITION
    stamp.rewrite_edition(stamp.edition_file(str(app)), OTHER_EDITION)
    assert stamp.read_edition(str(app)) == OTHER_EDITION
    assert stamp.read_edition(str(tmp_path / "missing")) is None


# ---------------------------------------------------------------------------
# uv: an edition change must invalidate the cached editable build
# ---------------------------------------------------------------------------

def test_uv_cache_keys_include_build_edition():
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text())
    keys = cfg["tool"]["uv"]["cache-keys"]
    assert {"env": ENV} in keys
    for f in ("pyproject.toml", "setup.py", "setup.cfg"):
        assert {"file": f} in keys


def test_dev_extra_has_build_tools_edition_tests_need():
    # test_edition_contract drives `python -m pip` and imports setuptools;
    # python:3.12-slim and uv venvs ship neither, so the dev extra must.
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text())
    dev = " ".join(cfg["project"]["optional-dependencies"]["dev"])
    assert re.search(r"\bsetuptools>=", dev)
    assert re.search(r"\bpip>=", dev)
    # test_fargate_ci_lib imports botocore directly.
    assert re.search(r"\bbotocore>=", dev)
