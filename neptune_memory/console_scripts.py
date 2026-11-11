# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Console entry points: the launchers, the episode-index daemon and the
worker supervisor (pyproject.toml ``[project.scripts]``, design 5.8 R7f).

Each entry point runs the script of the same job under the interpreter pip
installed it for, so a wheel install needs no ``<repo>/.venv`` and no
checkout beside it.

Where the scripts are:

- A wheel or non-editable install carries ``bin/``, ``hooks/`` and
  ``resources/`` as package data in ``neptune_memory/_files/`` (setup.py
  build_py copies them there; the code identity skips that directory,
  neptune_memory/_identity.py).
- An editable install has no ``_files/``: the scripts are read from the
  checkout its ``direct_url.json`` names. Any other install without
  ``_files/`` is broken and its entry points say so; none falls back to the
  directory beside the package (site-packages).

The scripts run in this process as ``__main__`` (``runpy``), with
``sys.argv[0]`` set to the script path, so a script that locates siblings
from its own path (the supervisor starting ``bin/worker-loop``) finds them.
The bash launchers in ``bin/`` and the paths ``bin/setup`` writes into
agent configs are unchanged (features/github-oss/packaging-hook-paths.md).

Standard library only: an entry point must load even when a dependency is
broken, so the script itself reports what is missing.
"""
from __future__ import annotations

import os
import runpy
import sys

#: Directory of the shipped scripts inside an installed package.
FILES_DIR = "_files"
#: The distribution name (pyproject.toml [project].name).
PROJECT_NAME = "neptune-memory"


def _editable_checkout(pkg: str) -> str | None:
    """The checkout an editable install imports this package from, or None.

    pip and uv record an editable install in the distribution's
    ``direct_url.json`` (PEP 610: ``dir_info.editable``, ``url`` the source
    directory). Only that record, naming the directory that holds this
    package, makes the package's parent a checkout. A bare directory beside
    the package (site-packages for a wheel) never is: another distribution
    could put its own ``bin/`` there.
    """
    import json
    from importlib.metadata import PackageNotFoundError, distribution
    from urllib.parse import unquote, urlparse
    try:
        raw = distribution(PROJECT_NAME).read_text("direct_url.json")
        info = json.loads(raw or "null")
    except (PackageNotFoundError, OSError, ValueError):
        return None
    if not isinstance(info, dict):
        return None
    dir_info = info.get("dir_info")
    # Only the JSON boolean true: the string "false" is truthy in Python.
    if not isinstance(dir_info, dict) or dir_info.get("editable") is not True:
        return None
    url = urlparse(str(info.get("url", "")))
    if url.scheme != "file":
        return None
    root = os.path.dirname(pkg)
    if os.path.realpath(unquote(url.path)) != os.path.realpath(root):
        return None
    return root


def files_root() -> str | None:
    """The directory that holds ``bin/``, ``hooks/`` and ``resources/``.

    The package's ``_files/`` when the install carries it, else the checkout
    of an editable install. None for a non-editable install without
    ``_files/`` (a broken install): it never falls back to the directory
    beside the package, which for a wheel is site-packages.
    """
    pkg = os.path.dirname(os.path.abspath(__file__))
    shipped = os.path.join(pkg, FILES_DIR)
    if os.path.isdir(shipped):
        return shipped
    return _editable_checkout(pkg)


def _script_path(rel: str) -> str | None:
    root = files_root()
    return os.path.join(root, *rel.split("/")) if root else None


#: Root override the capture and context scripts read (developer -> checkout).
HOME_ENV = "NEPTUNE_MEMORY_HOME"


def _home_script(rel: str, name: str) -> tuple[str | None, int]:
    """``(path, 0)`` of ``rel`` in the ``NEPTUNE_MEMORY_HOME`` checkout,
    ``(None, 0)`` when the variable is unset, ``(None, 1)`` when it is not
    an absolute path or names a directory without that script (both
    reported on stderr)."""
    home = os.environ.get(HOME_ENV)
    if not home:
        return None, 0
    if not os.path.isabs(home):
        # These scripts run as hooks in whatever directory the agent works
        # in, so a relative value (or an unexpanded ~) would name a path
        # inside that repository.
        print(f"{name}: {HOME_ENV}={home} is not an absolute path; set it to "
              "the absolute path of a checkout, or unset it", file=sys.stderr)
        return None, 1
    path = os.path.join(os.path.realpath(home), *rel.split("/"))
    if os.path.isfile(path):
        return path, 0
    print(f"{name}: {HOME_ENV}={home} has no {rel}, so this console script "
          "would run its own copy against that directory's library; unset "
          f"{HOME_ENV} or point it at a checkout", file=sys.stderr)
    return None, 1


def _run_script(rel: str, name: str, honours_home: bool = False) -> int:
    if honours_home:
        # The script's own root override: run that checkout's script, as the
        # ~/.local/bin symlink to it does (it re-execs into the checkout's
        # .venv itself), never this install's copy against the checkout's
        # neptune_memory/.
        path, failed = _home_script(rel, name)
        if failed:
            return failed
    else:
        path = None
    if path is None:
        path = _script_path(rel)
    if path is None:
        pkg = os.path.dirname(os.path.abspath(__file__))
        print(f"{name}: {os.path.join(pkg, FILES_DIR)} is missing and this is "
              "not an editable install, so there is no copy of "
              f"{rel} to run; reinstall neptune-memory from a wheel or a "
              "checkout", file=sys.stderr)
        return 1
    if not os.path.isfile(path):
        print(f"{name}: {rel} is not installed (looked in {files_root()}); "
              "reinstall neptune-memory from a wheel or a checkout",
              file=sys.stderr)
        return 1
    sys.argv[0] = path
    runpy.run_path(path, run_name="__main__")
    return 0


def _script_entry(rel: str, name: str, honours_home: bool = False):
    """An entry point that runs the shipped script ``rel``. With
    ``honours_home`` (the scripts that read NEPTUNE_MEMORY_HOME) a set
    variable selects that checkout's script instead."""
    def main() -> int:
        return _run_script(rel, name, honours_home)

    main.__name__ = name.replace("-", "_")
    main.__doc__ = f"Run {rel} (console script {name})."
    # Where the script is, without running it (tests and diagnostics).
    main.script_path = lambda: _script_path(rel)
    return main


mcp = _script_entry("bin/mcp-server", "neptune-memory-mcp")
capture = _script_entry("bin/neptune-memory-capture", "neptune-memory-capture",
                        honours_home=True)
context = _script_entry("bin/neptune-memory-context", "neptune-memory-context",
                        honours_home=True)
worker_supervisor = _script_entry("bin/worker-supervisor",
                                  "neptune-memory-worker-supervisor")


def episode_index() -> int:
    """Run the episode-index daemon (``python -m neptune_memory.episode_index``)
    under this interpreter; ``bin/episode-index`` uses whatever ``python3``
    is first on PATH."""
    from neptune_memory.episode_index.__main__ import main
    main()
    return 0
