# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Stamp the build edition into the tree that runs (R22b, T111).

``neptune_memory/edition.py`` keeps ``EDITION = "oss"`` in source. When
``NEPTUNE_MEMORY_BUILD_EDITION`` is set at install time, the installer
rewrites that assignment in its own copy of the file. Three installers use
this one helper, each loading it by file path:

* ``setup.py`` (``build_py``), for the built wheel;
* ``bin/setup`` (``_deploy_package``), for the workspace deploy copy that
  ``bin/mcp-server`` and the hooks import. bin/setup records the deployed
  edition in a marker file next to the deploy dir and refuses to redeploy an
  amazon tree as oss unless the variable is set explicitly;
* the Fargate bundle bootstrap (``ci/fargate/fargate_ci.py``
  BUNDLE_BOOTSTRAP) and the per-commit test image
  (``docker/build-nm-test-image.sh``), for ``/app`` (on ``PYTHONPATH``):
  ``python3 neptune_memory/edition_stamp.py .`` from ``/app``.

This is an install step, never a runtime switch: nothing in the runtime
reads the variable. The module is stdlib-only and imports nothing from
``neptune_memory``, so ``setup.py`` and ``bin/setup`` can load it by file
path before any dependency is installed.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from typing import Iterable, Mapping, Optional

ENV_VAR = "NEPTUNE_MEMORY_BUILD_EDITION"
#: Kept equal to ``neptune_memory.edition.EDITIONS``.
EDITIONS = ("oss", "amazon")
ENTRY_POINT_GROUP = "neptune_memory.plugins"
_EDITION_LINE = re.compile(r'^EDITION = "([a-z]+)"$', re.MULTILINE)


class EditionStampError(Exception):
    """The edition cannot be stamped; the install must stop."""


def requested_edition(environ: Optional[Mapping[str, str]] = None
                      ) -> Optional[str]:
    """Return NEPTUNE_MEMORY_BUILD_EDITION, or None when it is unset/empty.

    Raises:
        EditionStampError: the value is not a known edition.
    """
    env = os.environ if environ is None else environ
    value = env.get(ENV_VAR)
    if not value:
        return None
    if value not in EDITIONS:
        raise EditionStampError(
            f"{ENV_VAR}={value!r} is not one of {EDITIONS}")
    return value


def rewrite_edition(path: str, value: str) -> None:
    """Rewrite the single EDITION assignment in ``path`` to ``value``.

    Raises:
        EditionStampError: unknown value, missing file, or not exactly one
            EDITION assignment.
    """
    if value not in EDITIONS:
        raise EditionStampError(f"edition {value!r} is not one of {EDITIONS}")
    try:
        with open(path) as f:
            text = f.read()
    except OSError as exc:
        raise EditionStampError(f"{path}: cannot read: {exc}") from exc
    new, count = _EDITION_LINE.subn(f'EDITION = "{value}"', text)
    if count != 1:
        raise EditionStampError(
            f"{path}: expected one EDITION assignment, found {count}")
    # Write a new file and rename it over the old one. If the target links
    # back to the source tree (build_lib, a symlinked copy), this replaces the
    # link instead of writing through it, so the checked-in edition.py is
    # never stamped.
    tmp = f"{path}.edition-tmp"
    with open(tmp, "w") as f:
        f.write(new)
    os.replace(tmp, path)


def edition_file(tree: str) -> str:
    """Path of ``neptune_memory/edition.py`` under ``tree``."""
    return os.path.join(tree, "neptune_memory", "edition.py")


def stamp_tree(tree: str, environ: Optional[Mapping[str, str]] = None
               ) -> Optional[str]:
    """Stamp ``tree``'s edition.py from the environment.

    Returns the stamped edition, or None when the variable is unset (no-op).

    Raises:
        EditionStampError: unknown value, or the tree has no stampable
            edition.py.
    """
    value = requested_edition(environ)
    if value is None:
        return None
    rewrite_edition(edition_file(tree), value)
    return value


def read_edition(tree: str) -> Optional[str]:
    """EDITION of ``tree``'s edition.py, parsed (not imported); None if absent
    or not a single plain assignment."""
    try:
        with open(edition_file(tree)) as f:
            found = _EDITION_LINE.findall(f.read())
    except OSError:
        return None
    return found[0] if len(found) == 1 else None


def marker_path(deploy_dir: str) -> str:
    """Marker recording the edition of the tree deployed at ``deploy_dir``.

    It sits in the deploy dir's root, which the staging swap does not
    replace (the swap renames only the package parts), so it survives a
    swap that fails and rolls back. Inside, not next to the deploy dir, so
    setup adds nothing to the user's folder.
    """
    return os.path.join(os.path.realpath(deploy_dir), ".edition")


def deployed_edition(deploy_dir: str) -> Optional[str]:
    """Edition of the existing deploy, from its marker and its edition.py.

    A non-oss value in either wins, so a marker left stale by a failed run,
    or a deploy made before the marker existed, cannot hide an amazon tree.
    None when nothing is deployed or neither names a known edition.
    """
    found = []
    try:
        with open(marker_path(deploy_dir)) as f:
            found.append(f.read().strip())
    except OSError:
        pass
    found.append(read_edition(deploy_dir))
    known = [v for v in found if v in EDITIONS]
    for value in known:
        if value != "oss":
            return value
    return "oss" if known else None


def write_marker(deploy_dir: str, value: str) -> None:
    """Record ``value`` as the edition deployed at ``deploy_dir``."""
    if value not in EDITIONS:
        raise EditionStampError(f"edition {value!r} is not one of {EDITIONS}")
    path = marker_path(deploy_dir)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        f.write(value + "\n")
    os.replace(tmp, path)


def resolve_deploy_edition(requested: Optional[str],
                           previous: Optional[str]) -> Optional[str]:
    """Edition to stamp into a redeploy, refusing a silent downgrade.

    ``requested`` is NEPTUNE_MEMORY_BUILD_EDITION (None when unset);
    ``previous`` is :func:`deployed_edition` of the existing deploy. An
    unset variable over a non-oss deploy would ship the checked-in oss
    edition and drop the companion without a word (R22 fail-open), so it
    is refused: the caller must name the edition, oss included.

    Returns the edition to stamp, or None to keep the source edition (oss).

    Raises:
        EditionStampError: unset variable over a non-oss deploy.
    """
    if requested is not None:
        return requested
    if previous not in (None, "oss"):
        raise EditionStampError(
            f"the existing deploy is edition {previous!r} and {ENV_VAR} is "
            f"unset, which would redeploy it as oss. Set {ENV_VAR}="
            f"{previous} to keep it, or {ENV_VAR}=oss to switch to the "
            f"public edition.")
    return None


# Run by the deploy target's interpreter: list the plugin entry points it
# sees with the deploy tree first on sys.path (as bin/mcp-server sets it up).
# Metadata only; no entry point is loaded.
_LIST_EPS = (
    "import json, sys; sys.path.insert(0, sys.argv[1]); "
    "from importlib.metadata import entry_points; "
    "print(json.dumps([[e.name, e.value] for e in "
    "entry_points(group=sys.argv[2])]))")


class _ListedEP:
    def __init__(self, name: str, value: str):
        self.name, self.value = name, value


def target_entry_points(python: str, tree: str) -> list:
    """Plugin entry points visible to interpreter ``python`` running ``tree``.

    This is what the deployed server and hooks see, which can differ from the
    interpreter running setup (a different venv, or site-packages setup
    injected only into its own process).

    Raises:
        EditionStampError: the interpreter could not be queried.
    """
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    try:
        proc = subprocess.run([python, "-c", _LIST_EPS, tree,
                               ENTRY_POINT_GROUP], capture_output=True,
                              text=True, timeout=60, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        raise EditionStampError(f"{python}: cannot list entry points: {exc}"
                                ) from exc
    if proc.returncode != 0:
        raise EditionStampError(f"{python}: cannot list entry points: "
                                f"{proc.stderr.strip()[-500:]}")
    try:
        return [_ListedEP(n, v) for n, v in json.loads(proc.stdout)]
    except (ValueError, TypeError) as exc:
        raise EditionStampError(f"{python}: bad entry point listing: {exc}"
                                ) from exc


def _installed_entry_points() -> list:
    from importlib.metadata import entry_points

    try:
        return list(entry_points(group=ENTRY_POINT_GROUP))
    except Exception:  # noqa: BLE001 - a broken dist must not stop setup
        return []


def companion_warning(edition: Optional[str],
                      entry_points: Optional[Iterable] = None
                      ) -> Optional[str]:
    """Warning text when a companion is installed but the edition is oss.

    Reads entry-point metadata only (name/value); it never calls ``load()``,
    so the public build still runs no plugin code. Returns None when there
    is nothing to report.
    """
    if edition != "oss":
        return None
    eps = list(_installed_entry_points() if entry_points is None
               else entry_points)
    if not eps:
        return None
    names = ", ".join(f"{getattr(ep, 'name', '?')} "
                      f"({getattr(ep, 'value', '?')})" for ep in eps)
    return (f"{ENTRY_POINT_GROUP} companion installed ({names}) but this "
            f"tree's edition is oss, so the companion is ignored. Set "
            f"{ENV_VAR}=amazon when installing to use it.")


def main(argv: Optional[list] = None) -> int:
    """CLI: ``edition_stamp.py TREE`` stamps TREE/neptune_memory/edition.py."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: edition_stamp.py TREE", file=sys.stderr)
        return 2
    try:
        value = stamp_tree(args[0])
    except EditionStampError as exc:
        print(f"edition_stamp: {exc}", file=sys.stderr)
        return 1
    if value is not None:
        print(f"edition_stamp: {edition_file(args[0])} -> {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
