# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 projects for the showcase's Backfill section (read-only).

Every function takes the showcase's read function ``q(cypher, params)``
(``graph.read_query``, which refuses any write clause) and only reads. The
project list is the backfill's own ``status --list-projects`` read
(``status.list_projects``) and the project page reads the newest run's steps
and the project's source registrations the way ``status`` does, so the
showcase and the backfill CLI agree on what a project's state is.

What it does not read: this computer's local backfill files (the requeue
file and the session file). A stopped step is grouped by its kind of stop,
as ``status --list-projects`` does when it has no requeue file, so a step
the requeue sweep would start again on its own can read "needs attention"
here.
"""
from __future__ import annotations

from typing import Callable, Optional

from neptune_memory.backfill import registry as _registry
from neptune_memory.backfill import status as _status
from neptune_memory.backfill.owner_text import source_name
from neptune_memory.backfill.verdict import TITLE_PREFIX, parse_outcome
from neptune_memory.vocab import (
    DCTERMS_CREATED, DCTERMS_IS_PART_OF, DCTERMS_TITLE, MEMORY_CONTEXT_SCOPE,
    MEMORY_PROCEDURE, MEMORY_PROJECT_KEY, MEMORY_TASK, RDFS_LABEL)

#: The project list's groups, in the order the section shows them.
GROUPS = _status.GROUPS
#: Most characters of a step's outcome the project page shows.
OUTCOME_CHARS = 300
#: Most runs of one project the project page reads to find the newest one.
PROJECT_RUNS_LIMIT = 50
#: Most source rows the project page shows (the registry's own bound).
SOURCES_LIMIT = _registry.LIMIT

#: The keys a scope is pinned under (a Procedure with ``memory:project_key``
#: in the scope): what makes a scope a backfill project.
PIN_KEYS = (
    f"MATCH (proc:`{MEMORY_PROCEDURE}`)-[:`{DCTERMS_IS_PART_OF}`]->(p {{id: $sid}}) "
    f"WHERE proc.`{MEMORY_PROJECT_KEY}` IS NOT NULL "
    f"RETURN DISTINCT proc.`{MEMORY_PROJECT_KEY}` AS key")
#: The names of the given scopes.
SCOPE_NAMES = (
    f"UNWIND $ids AS sid MATCH (p {{id: sid}}) "
    f"RETURN p.id AS id, coalesce(p.`{RDFS_LABEL}`, p.`{DCTERMS_TITLE}`) AS name")
#: One project's runs with backfill steps, newest first (``status.PROJECT_RUNS``
#: for one scope).
PROJECT_RUNS = (
    f"MATCH (r)-[:`{MEMORY_CONTEXT_SCOPE}`]->(p {{id: $sid}}) "
    f"WHERE r.`{RDFS_LABEL}` STARTS WITH 'run:' "
    f"MATCH (t:`{MEMORY_TASK}`)-[:`{DCTERMS_IS_PART_OF}`]->(r) "
    f"WHERE t.`{DCTERMS_TITLE}` STARTS WITH '{TITLE_PREFIX}' "
    f"RETURN r.id AS run, r.`{RDFS_LABEL}` AS label, "
    f"toString(r.`{DCTERMS_CREATED}`) AS created, count(t) AS tasks "
    f"ORDER BY created DESC LIMIT {PROJECT_RUNS_LIMIT}")

Read = Callable[[str, Optional[dict]], list]


def _names(q: Read, iris: list) -> dict:
    """scope iri -> its name, for the scopes that have one."""
    if not iris:
        return {}
    rows = q(SCOPE_NAMES, {"ids": iris}) or []
    return {r["id"]: r["name"] for r in rows if r.get("id") and r.get("name")}


def projects(q: Read, resolve: Callable[[str], str]) -> dict:
    """Every backfill project in the graph, newest run first in each group.

    ``resolve`` turns a scope's bare id into its IRI (``graph.resolve_id``),
    to read the scopes' names. Each project: ``scope_id`` (the bare id the
    project page takes), ``name``, ``project_key``, ``run_key``,
    ``run_started``, ``group`` (one of :data:`GROUPS`) and ``reason`` (why it
    needs attention, or None). ``counts``: projects per group.
    ``truncated``: the list stopped at a read's bound, so it can miss
    projects or read a project's state from part of its steps.
    """
    doc = _status.list_projects(q, ledger=None)
    rows = doc.get("projects") or []
    iris = {}
    for p in rows:
        try:
            iris[p["scope"]] = resolve(p["scope"])
        except Exception:  # noqa: BLE001 — a scope id that does not resolve has no name
            continue
    names = _names(q, sorted(set(iris.values())))
    out = [{"scope_id": p["scope"], "name": names.get(iris.get(p["scope"])),
            "project_key": p["project_key"], "run_key": p["run_key"],
            "run_started": p["run_started"], "group": p["group"], "reason": p["reason"]}
           for p in rows]
    counts = {g: sum(1 for p in out if p["group"] == g) for g in GROUPS}
    return {"projects": out, "groups": list(GROUPS), "counts": counts,
            "truncated": bool(doc.get("truncated"))}


def _newest_run(q: Read, scope_iri: str) -> Optional[dict]:
    """The project's newest run with backfill steps, not a repair run (as
    ``status.list_projects`` picks it), or None."""
    for r in q(PROJECT_RUNS, {"sid": scope_iri}) or []:
        label = str(r.get("label") or "")
        key = label.rsplit(":", 1)[-1]
        if r.get("run") and not key.startswith("repair-"):
            return {"id": str(r["run"]), "key": key, "started": str(r.get("created") or ""),
                    "tasks": r.get("tasks")}
    return None


def _step(row: dict) -> Optional[dict]:
    """One step of the run for the project page, or None for a task that is
    not a backfill step."""
    title = str(row.get("title") or "")
    if not title.startswith(TITLE_PREFIX):
        return None
    role, _, key = title[len(TITLE_PREFIX):].partition(": ")
    status = str(row.get("status") or "").rsplit("#status-", 1)
    state = status[1] if len(status) == 2 and status[1] else "queued"
    kind, reason = parse_outcome(str(row.get("outcome") or ""))
    reason = reason.strip()
    if len(reason) > OUTCOME_CHARS:
        reason = reason[:OUTCOME_CHARS].rstrip() + " ..."
    return {"role": role, "source": key or None, "state": state,
            "attempt": row.get("gen") or 0, "outcome_kind": kind, "outcome": reason or None}


def _sources(q: Read, scope_iri: str) -> dict:
    """The project's source registrations: the valid ones with their
    progress, the ones the backfill cannot use and why, and how many still
    need the move to backfill v2."""
    try:
        reg = _registry.read(scope_iri, query_fn=q)
    except _registry.TooManySources as exc:
        return {"sources": [], "unusable": [], "needs_migration": 0, "error": str(exc)}
    sources = [{"name": source_name(s.get("source_key"), s.get("adapter"), s.get("root_id"),
                                    s.get("_description")),
                "family": s.get("adapter"), "enabled": s.get("enabled") is True,
                "disabled": s.get("disabled") if s.get("disabled") != "none" else None,
                "watermark": s.get("watermark"), "watermark_kind": s.get("watermark_kind"),
                "checked_at": s.get("checked_at")}
               for s in reg.sources]
    unusable = [{"name": m.get("name"), "problem": m.get("plain") or m.get("reason")}
                for m in reg.malformed]
    return {"sources": sources[:SOURCES_LIMIT], "unusable": unusable,
            "needs_migration": len(reg.needs_migration), "error": None}


def project(q: Read, scope_iri: str) -> Optional[dict]:
    """One backfill project's page, or None when the scope is not a backfill
    project (no pinned procedure with a project key).

    ``run``: the newest run (``key``, ``started``, ``group``, ``reason``), or
    None before the first run. ``steps``: that run's backfill steps (``role``
    is work or gate, ``source``, ``state``, ``attempt``, ``outcome``).
    ``sources``/``unusable``/``needs_migration``: the registrations.
    ``project_keys``: more than one means the scope is pinned twice, which
    the project list leaves out.
    """
    keys = sorted({r["key"] for r in (q(PIN_KEYS, {"sid": scope_iri}) or [])
                   if isinstance(r.get("key"), str)})
    if not keys:
        return None
    name = _names(q, [scope_iri]).get(scope_iri)
    run = _newest_run(q, scope_iri)
    steps, run_doc = [], None
    if run is not None:
        rows = q(_status.PROJECT_TASKS, {"runs": [run["id"]]}) or []
        group, reason = _status.project_group(rows)
        if len(rows) >= _status.PROJECT_TASKS_LIMIT and group == "completed":
            group, reason = "in progress", _status.STEPS_NOT_READ
        steps = [s for s in (_step(r) for r in rows) if s is not None]
        steps.sort(key=lambda s: (str(s["source"] or ""), s["role"] != "work", s["role"]))
        run_doc = {"key": run["key"], "started": run["started"], "group": group,
                   "reason": reason}
    return {"scope_id": scope_iri.rsplit("/", 1)[-1], "name": name, "project_key": keys[0],
            "project_keys": keys, "run": run_doc, "steps": steps, **_sources(q, scope_iri)}
