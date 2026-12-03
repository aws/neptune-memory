# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 code planner (design R6, R42).

For a v2 pin, ``ProcedureRun(run_key)`` does not ask a model for the task
graph: ``server._decompose`` calls :func:`plan` on the project's enabled
SourceRegistration nodes and writes the result with
``graph.write_task_dag_atomic`` (caller ids).

The shape is fixed: per enabled source one ``work`` and one ``gate`` task,
the gate requiring its own work task, nothing else (no report task, no
cross-source edge). Ids are deterministic in (run scope, source key, role),
so the same run_key always plans the same ids and a replay writes nothing.

Pure: no graph access, no environment reads.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from typing import Iterable

from neptune_memory.backfill.verdict import TITLE_PREFIX

#: The two roles a source gets. The verdict classifier keys its idle
#: timeouts on the same role names after ``TITLE_PREFIX``.
ROLES = ("work", "gate")
#: Role name hashed into the bookkeeping task's id (``DECOMPOSE: <title>``,
#: written ``done`` in the plan's batch so the keyed-resume path recognises
#: the run). It is not a source task and never appears in :func:`plan`.
BOOKKEEPING_ROLE = "bookkeeping"
_SEP = "\x1f"


class ShapeError(ValueError):
    """A task list that is not exactly one work + one gate per source."""


class NoEnabledSources(ValueError):
    """No source is switched on for the project (design R9)."""


@dataclass(frozen=True)
class Source:
    """One SourceRegistration as the planner sees it.

    ``enabled`` must be the boolean ``True``: design R11 makes a string in
    ``memory:enabled`` malformed, and a malformed registration is never
    planned.
    """
    source_key: str
    enabled: bool


@dataclass(frozen=True)
class PlannedTask:
    ref: str
    id: str
    role: str
    source_key: str
    title: str
    depends_on: tuple

    def _replace_deps(self, deps: tuple) -> "PlannedTask":
        return replace(self, depends_on=tuple(deps))


def task_id(run_scope_iri: str, source_key: str, role: str) -> str:
    """``T-<md5("backfill-v2\\x1f{run_scope_iri}\\x1f{source_key}\\x1f{role}")[:12]>``
    (design R6). 12 hex: the telemetry and dispatch validators accept it
   ."""
    raw = _SEP.join(("backfill-v2", run_scope_iri, source_key, role)).encode()
    return "T-" + hashlib.md5(raw).hexdigest()[:12]  # noqa: S324 - an id, not security


def bookkeeping_id(run_scope_iri: str) -> str:
    return task_id(run_scope_iri, "", BOOKKEEPING_ROLE)


def title(role: str, source_key: str) -> str:
    return f"{TITLE_PREFIX}{role}: {source_key}"


def brief(task_iri: str, version: str) -> str:
    """The task description (design §4.3 Tasks row; R42 version check).

    The first line lets an older worker refuse a newer brief; the fenced
    command is what the worker-loop executor branch runs.
    """
    return (f"requires neptune-memory >= {version}\n\n"
            f"Backfill v2 task. Run it with:\n\n"
            f"```\nneptune-memory-backfill exec --task {task_iri}\n```\n")


def _ref(role: str, source_key: str) -> str:
    return f"{role}:{source_key}"


def plan(sources: Iterable[Source], run_scope_iri: str) -> list[PlannedTask]:
    """Plan the run: enabled sources only, sorted by key, one task pair each.

    A source key registered twice is planned once (it is the registry's
    dedupe identity). Raises :class:`NoEnabledSources` when nothing is left.
    """
    keys = sorted({s.source_key for s in sources
                   if s.enabled is True and isinstance(s.source_key, str) and s.source_key})
    if not keys:
        raise NoEnabledSources("no source is switched on for this project")
    out = []
    for key in keys:
        w = _ref("work", key)
        out.append(PlannedTask(ref=w, id=task_id(run_scope_iri, key, "work"), role="work",
                               source_key=key, title=title("work", key), depends_on=()))
        out.append(PlannedTask(ref=_ref("gate", key), id=task_id(run_scope_iri, key, "gate"),
                               role="gate", source_key=key, title=title("gate", key),
                               depends_on=(w,)))
    validate_shape(out, run_scope_iri)
    return out


def validate_shape(tasks: list[PlannedTask], run_scope_iri: str) -> None:
    """Raise :class:`ShapeError` unless ``tasks`` is exactly the R6 shape."""
    refs = [t.ref for t in tasks]
    if len(set(refs)) != len(refs):
        raise ShapeError("duplicate task ref")
    by_ref = {t.ref: t for t in tasks}
    per_source: dict = {}
    for t in tasks:
        if t.role not in ROLES:
            raise ShapeError(f"unexpected role {t.role!r}")
        if t.id != task_id(run_scope_iri, t.source_key, t.role):
            raise ShapeError(f"task {t.ref} does not carry its deterministic id")
        if t.title != title(t.role, t.source_key):
            raise ShapeError(f"task {t.ref} has a non-canonical title")
        if (t.source_key, t.role) in per_source:
            raise ShapeError(f"two {t.role} tasks for {t.source_key}")
        per_source[(t.source_key, t.role)] = t
    for t in tasks:
        other = "gate" if t.role == "work" else "work"
        if (t.source_key, other) not in per_source:
            raise ShapeError(f"{t.source_key} has no {other} task")
        if t.role == "work" and t.depends_on:
            raise ShapeError(f"work task {t.ref} must not depend on anything")
        if t.role == "gate":
            own = per_source[(t.source_key, "work")].ref
            if tuple(t.depends_on) != (own,) or own not in by_ref:
                raise ShapeError(f"gate task {t.ref} must require only its own work task")
