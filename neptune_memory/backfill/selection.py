# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Which project scope a project key names on this computer.

The bootstrap's project choice writes
``~/.local/share/neptune-memory/backfill-selection/<graph-key>/<project_key>.json``
(per graph; :func:`path` moves an older flat file): the
project-name conflict answer (``record-answers --question
project_name_conflict``) for the existing project, and the project-name answer
(``record-answers --question project_name``) for a new or resumed one. Every
verb then takes ``--project <project_key>`` in place of ``--scope``, so no
command the interview runs prints a scope id or needs one typed in (E-A1: the
agent echoed every scope id it was shown into owner text).

It is a separate file from the local status file (``local_status``), under the
same file rules (0600 under a 0700 directory, written to a sibling and renamed,
never through a symlink). It holds the scope's short id and the graph it is
in; a file written for another graph is not read. With no file, the scope is
the one holding a pinned procedure under the key (:func:`resolve`), so a
project bootstrapped on another computer still resolves after its pin.

@module neptune_memory.backfill.selection
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Callable, Optional

from neptune_memory.vocab import DCTERMS_IS_PART_OF, MEMORY_PROCEDURE, MEMORY_PROJECT_KEY

SUBDIR = "backfill-selection"

#: The scope holding a pinned procedure under the key; two rows is ambiguous.
PINNED = (f"MATCH (p:`{MEMORY_PROCEDURE}`)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
          f"WHERE p.`{MEMORY_PROJECT_KEY}` = $key RETURN DISTINCT s.id AS id LIMIT 2")


def _key(project_key: str) -> str:
    from neptune_memory.bootstrap_engine import PROJECT_KEY_RE
    if not isinstance(project_key, str) or not PROJECT_KEY_RE.match(project_key):
        raise ValueError("not a project key")
    return project_key


def path(project_key: str, home: Optional[Path] = None, environ=None) -> Path:
    """``backfill-selection/<graph-key>/<project_key>.json`` (flat
    with no graph). An older flat file whose ``graph_id`` is this graph's,
    or empty, is moved there first (as ``local_status.adopt_legacy`` moves a
    status file); one written for another graph stays. A wrong move costs one
    pin read (:func:`resolve`)."""
    from neptune_memory.backfill import local_status
    from neptune_memory.backfill.notify import data_dir, graph_dir, graph_key
    name = f"{_key(project_key)}.json"
    key = graph_key(environ)
    new = graph_dir(SUBDIR, home, environ) / name
    if key:
        left = _adopt_alias(name, new, home, environ)
        if left is not None:
            return left
    flat = data_dir(home) / SUBDIR / name
    if not key or not os.path.lexists(flat):
        return new
    ours = False
    try:
        with local_status.adopt_lock(data_dir(home)):
            ours = local_status.legacy_ours(local_status._read_json(flat), _graph(environ))
            if ours:
                local_status._move(flat, new)
    except OSError:
        pass  # a refused move (a symlinked directory) leaves the file
    # A file of this graph that could not move is still the one to use.
    return flat if ours and not os.path.lexists(new) and os.path.lexists(flat) else new


def _adopt_alias(name: str, new: Path, home: Optional[Path] = None,
                 environ=None) -> Optional[Path]:
    """Move this graph's file from its older endpoint-named
    directory (``backfill-selection/<host>_<port>/``,
    ``notify.alias_key``) to ``new`` when its ``graph_id`` is this graph's or
    empty, as the flat move does (never over another file). Returns the old
    path when that file is this graph's, could not move and ``new`` is
    absent (it is still the one to use), else None."""
    from neptune_memory.backfill import local_status
    from neptune_memory.backfill.notify import alias_key, data_dir
    alias = alias_key(environ)
    if not alias:
        return None
    old = data_dir(home) / SUBDIR / alias / name
    if not os.path.lexists(old) or os.path.islink(old.parent) \
            or os.path.islink(old.parent.parent):
        return None
    ours = False
    try:
        with local_status.adopt_lock(data_dir(home)):
            ours = local_status.legacy_ours(local_status._read_json(old), _graph(environ))
            if ours:
                local_status._move(old, new)
    except OSError:
        pass  # a refused move (a symlinked directory) leaves the file
    return old if ours and not os.path.lexists(new) and os.path.lexists(old) else None


def _graph(environ=None) -> str:
    return ((os.environ if environ is None else environ).get("NEPTUNE_GRAPH_ID") or "").strip()


def write(project_key: str, scope_iri: str, home: Optional[Path] = None, environ=None) -> Path:
    """Record ``scope_iri`` as the project ``project_key`` names (replaces any earlier one)."""
    from neptune_memory.backfill.local_status import _replace
    from neptune_memory.backfill.notify import private_dir
    from neptune_memory.bootstrap_engine import require_scope_id
    short = require_scope_id(str(scope_iri).rsplit("/", 1)[-1], "scope")
    p = path(project_key, home, environ)
    private_dir(p.parent)
    _replace(p, json.dumps({"project_key": project_key, "scope_id": short,
                            "graph_id": _graph(environ)}, sort_keys=True))
    return p


def read(project_key: str, home: Optional[Path] = None, environ=None) -> Optional[str]:
    """The selected scope's short id, or None: no file, an unreadable one (a
    bad key or a file error included), or one written for
    another graph."""
    from neptune_memory.backfill.local_status import _read_json
    from neptune_memory.bootstrap_engine import InvalidRequest, require_scope_id
    try:
        doc = _read_json(path(project_key, home, environ))
    except (OSError, ValueError):
        return None
    if not doc or doc.get("project_key") != project_key:
        return None
    graph = _graph(environ)
    if doc.get("graph_id") and graph and doc["graph_id"] != graph:
        return None
    try:
        return require_scope_id(doc.get("scope_id"), "scope").rsplit("/", 1)[-1]
    except InvalidRequest:
        return None


def resolve(project_key: str, query: Callable, home: Optional[Path] = None,
            environ=None) -> Optional[str]:
    """The short scope id ``--project <project_key>`` names: this computer's
    selection, else the one scope holding a pin under the key, else None."""
    short = read(project_key, home, environ)
    if short:
        return short
    ids = sorted({str(r.get("id")) for r in query(PINNED, {"key": project_key}) or []
                  if r.get("id")})
    return ids[0].rsplit("/", 1)[-1] if len(ids) == 1 else None
