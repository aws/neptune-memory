# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""R6: the public tree builds with public tooling only.

Two installs from a copy of the tracked files (in the public tree committed
in a fresh git repository, as a clone has it: the tracked
``.nm-public-export`` carries no manifest, so setup.py builds a public tree
only from a git checkout or an sdist), each with a fresh cache so every
download shows in the log:

- ``pip install --isolated --index-url https://pypi.org/simple
  ".[web,dev,ontology]"`` with ``-v``;
- ``uv sync --locked`` with ``--no-config`` and ``-v``, using a uv pinned to
  the version the trusted shard image uses (ci/trusted/Dockerfile.shard),
  itself installed from public PyPI.

Each must exit 0, and every URL its log names must be on pypi.org or
files.pythonhosted.org (or a local file:// URL). The uv case also checks
that uv.lock records only those hosts, so ``--locked`` cannot pull from
anywhere else on a warm cache.

Needs network access to pypi.org (registry lane H, no trusted shard: the
trusted tasks have no internet). No graph, no AWS credentials.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests.fleet_env import is_git_checkout  # noqa: E402
PUBLIC_INDEX = "https://pypi.org/simple"
PUBLIC_HOSTS = frozenset({"pypi.org", "files.pythonhosted.org"})
# The uv the trusted shard image pins (ci/trusted/Dockerfile.shard).
UV_PIN = "uv==0.13.7"
# Any scheme://netloc in a log line. A host named without a scheme would be
# missed, but neither pip -v nor uv -v names a remote without one.
_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>)\]]*")


def _clean_env(**extra: str) -> dict:
    """The caller's environment minus anything that could redirect an index
    or inject credentials (PIP_*/UV_* config, AWS_*, a venv or PYTHONPATH)."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("AWS_", "NEPTUNE_", "NM_", "PIP_", "UV_"))
           and k not in ("PYTHONPATH", "VIRTUAL_ENV")}
    env.update(extra)
    return env


def _tracked_copy(dest: Path) -> Path:
    """Copy the tracked files as they are on disk now.

    A public tree's copy (it carries ``.nm-public-export``) is committed in
    a fresh git repository, so setup.py builds it in git mode as it builds a
    clone; the marker is constant text with no manifest, and a public tree
    with no .git builds only as an sdist. The internal tree's copy has no
    .git and is classified."""
    files = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"],
                           check=True, capture_output=True).stdout
    for rel in files.decode().split("\0"):
        src = ROOT / rel
        if not rel or not src.is_file() or src.is_symlink():
            continue
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, out)
    if (dest / ".nm-public-export").is_file():
        git = ["git", "-C", str(dest), "-c", "user.name=r6", "-c", "user.email=r6@example.invalid",
               "-c", "commit.gpgsign=false"]
        for args in (["init", "-q"], ["add", "-A", "-f", "."], ["commit", "-q", "-m", "tracked copy"]):
            subprocess.run([*git, *args], check=True, capture_output=True)
    return dest


def _foreign_urls(log: str) -> list[str]:
    """URLs in ``log`` whose host is not public PyPI (file:// is local)."""
    bad = []
    for url in _URL.findall(log):
        parts = urlsplit(url)
        if parts.scheme == "file" and not parts.hostname:
            continue
        if parts.scheme != "https" or parts.hostname not in PUBLIC_HOSTS:
            bad.append(url)
    return sorted(set(bad))


def _public_hosts_seen(log: str) -> set[str]:
    return {urlsplit(u).hostname for u in _URL.findall(log)} & PUBLIC_HOSTS


def _venv(path: Path) -> Path:
    subprocess.run([sys.executable, "-m", "venv", str(path)], check=True,
                   capture_output=True, timeout=300)
    return path / "bin" / "python"


@pytest.fixture(scope="module")
def src(tmp_path_factory):
    if not is_git_checkout(ROOT):
        pytest.skip("no git checkout or no git binary (an archive or export of the "
                    "source has no .git), so the tracked-file copy (git ls-files) "
                    "cannot be made")
    return _tracked_copy(tmp_path_factory.mktemp("r6") / "src")


def test_pip_install_extras_from_public_index_only(src, tmp_path):
    py = _venv(tmp_path / "venv")
    proc = subprocess.run(
        [str(py), "-m", "pip", "install", "-v", "--isolated", "--no-cache-dir",
         "--disable-pip-version-check", "--index-url", PUBLIC_INDEX,
         f"{src}[web,dev,ontology]"],
        capture_output=True, text=True, timeout=1500,
        env=_clean_env(), cwd=str(tmp_path))
    log = proc.stdout + proc.stderr
    assert proc.returncode == 0, log[-4000:]
    # Not vacuous: with no cache, every dependency came over the network, so
    # both the index (pypi.org) and the file host appear. (pip prints
    # "Looking in indexes" only for a non-default index, so it is not used.)
    assert _public_hosts_seen(log) == PUBLIC_HOSTS, log[-2000:]
    assert _foreign_urls(log) == []


def test_uv_sync_locked_contacts_only_public_hosts(src, tmp_path):
    lock = tomllib.loads((src / "uv.lock").read_text())
    for pkg in lock["package"]:
        source = pkg.get("source", {})
        if "registry" in source:
            assert source["registry"] == PUBLIC_INDEX, pkg["name"]
        else:
            # The project itself (editable/virtual); nothing else may come
            # from a git, URL or path source.
            assert set(source) <= {"editable", "virtual"}, (pkg["name"], source)
        for art in [pkg.get("sdist", {}), *pkg.get("wheels", [])]:
            if "url" in art:
                assert urlsplit(art["url"]).hostname in PUBLIC_HOSTS, art["url"]

    tool_py = _venv(tmp_path / "tool")
    inst = subprocess.run(
        [str(tool_py), "-m", "pip", "install", "-v", "--isolated", "--no-cache-dir",
         "--disable-pip-version-check", "--only-binary", ":all:",
         "--index-url", PUBLIC_INDEX, UV_PIN],
        capture_output=True, text=True, timeout=600, env=_clean_env())
    assert inst.returncode == 0, (inst.stdout + inst.stderr)[-4000:]
    assert _foreign_urls(inst.stdout + inst.stderr) == []

    proc = subprocess.run(
        [str(tool_py.parent / "uv"), "sync", "--locked", "--no-config", "-v",
         "--cache-dir", str(tmp_path / "uv-cache"),
         "--python", sys.executable, "--no-python-downloads"],
        capture_output=True, text=True, timeout=1500,
        env=_clean_env(), cwd=str(src))
    log = proc.stdout + proc.stderr
    assert proc.returncode == 0, log[-4000:]
    # Not vacuous: a cold cache means uv fetched every wheel it installed.
    assert "files.pythonhosted.org" in _public_hosts_seen(log), log[-2000:]
    assert _foreign_urls(log) == []


def test_foreign_url_detector_flags_other_hosts():
    """The log check itself: a non-PyPI host, plain http, or another scheme
    is flagged; public PyPI and local file:// URLs are not."""
    log = ("GET https://files.pythonhosted.org/packages/x.whl\n"
           "Looking in indexes: https://pypi.org/simple\n"
           "file:///tmp/src\n"
           "GET https://pypi.internal.example/simple/boto3/\n"
           "http://pypi.org/simple\n"
           "git+ssh://git.example.com/pkg\n")
    assert _foreign_urls(log) == ["git+ssh://git.example.com/pkg",
                                  "http://pypi.org/simple",
                                  "https://pypi.internal.example/simple/boto3/"]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
