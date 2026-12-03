# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 runs of a project: what ``step`` resumes and what ``status`` budgets
(design R15, R36, R37).

A run is a ``ProcedureRun(run_key)`` run scope: its id derives from (procedure,
target scope, run_key) exactly as the server derives it (:func:`run_scope_hex`,
pinned against ``server._procedure_run_keyed`` by test_bf2_planner), it carries
``memory:contextScope`` to the project and its label is ``run:<title>:<run_key>``.
The read is anchored on the project id and bounded (R37); a second read counts
each run's ``backfill-v2 `` tasks and their terminal statuses. Whether a run is
*reported* comes from the status record's ``nm-status`` line, which the write
verb writes (``settle.reported_key`` reads it). The line names
only the newest reported run; a run created before it was reported earlier
(``step`` mints a key only once the newest run is settled), so it counts as
reported too. Without a reported key no run is settled and the newest run is
resumed (an idempotent ``ProcedureRun`` re-call).

A run stopped by hand (``revoke-run``) has its open tasks
superseded with an outcome starting :data:`REVOKED_PREFIX`; the task-count
read counts them (``revoked``). A revoked run whose tasks are all terminal is
settled whatever the status record says, so ``step`` plans a new run with a
new key and never resumes it; one stopped part-way is never resumed either
(``step`` asks for the stop to be run again).

@module neptune_memory.backfill.runs
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Callable, Optional

from neptune_memory.vocab import (
    DCTERMS_CREATED, DCTERMS_IS_PART_OF, DCTERMS_TITLE, MEMORY_CONTEXT_SCOPE, MEMORY_OUTCOME,
    MEMORY_STATUS, MEMORY_TASK, RDFS_LABEL,
)

#: Most runs read per project (newest first); R37 bounds every read.
LIMIT = 50
TERMINAL = ("done", "superseded", "failed", "blocked")
_V = "http://aws.amazon.com/neptune/memory/vocab#status-"
#: The outcome ``revoke-run`` writes on every task it supersedes (the
#: same words R33 puts on a revoked Decision's outcome).
REVOKED_PREFIX = "revoked: "

RUNS = (
    f"MATCH (r)-[:`{MEMORY_CONTEXT_SCOPE}`]->(p {{id: $sid}}) "
    f"WHERE r.`{RDFS_LABEL}` STARTS WITH 'run:' "
    f"RETURN r.id AS id, r.`{RDFS_LABEL}` AS label, toString(r.`{DCTERMS_CREATED}`) AS created "
    f"ORDER BY created DESC LIMIT {LIMIT}")

TASKS = (
    f"UNWIND $ids AS rid "
    f"MATCH (t:`{MEMORY_TASK}`)-[:`{DCTERMS_IS_PART_OF}`]->(r {{id: rid}}) "
    f"WHERE t.`{DCTERMS_TITLE}` STARTS WITH 'backfill-v2 ' "
    f"OPTIONAL MATCH (t)-[:`{MEMORY_STATUS}`]->(c) "
    f"RETURN rid AS id, count(t) AS tasks, "
    f"sum(CASE WHEN c.id IN $terminal THEN 1 ELSE 0 END) AS terminal, "
    f"sum(CASE WHEN c.id = $superseded AND t.`{MEMORY_OUTCOME}` STARTS WITH '{REVOKED_PREFIX}' "
    f"THEN 1 ELSE 0 END) AS revoked, "
    f"sum(CASE WHEN c.id IN $closed THEN 1 ELSE 0 END) AS closed LIMIT {LIMIT}")


@dataclass(frozen=True)
class RunInfo:
    key: str
    created: str
    tasks: int = 0
    terminal: int = 0
    reported: Optional[str] = None
    #: The run scope's IRI ("" when the reader did not return it).
    id: str = ""
    #: Tasks ``revoke-run`` superseded; > 0 means the run was stopped by hand.
    revoked: int = 0
    #: Tasks done or superseded (a blocked task is terminal for ``settled`` but
    #: still open for a stop: ``revoke-run`` supersedes it). None: not read
    #: (a revoked run is then never called finished).
    closed: Optional[int] = None


def settled(run: RunInfo) -> bool:
    """Every ``backfill-v2 `` task terminal (or source-blocked), and the status
    record reports this key (R15, R20), or the run was stopped by hand
    (``revoke-run``): a revoked run is settled once every task is
    terminal, before the status record says so."""
    if run.tasks <= 0 or run.terminal < run.tasks:
        return False
    if run.revoked > 0:
        return revoke_finished(run)
    return run.reported == run.key


def revoked(run: RunInfo) -> bool:
    """The run was stopped by hand (at least one task superseded by
    ``revoke-run``), whether or not the stop finished."""
    return run.revoked > 0


def revoke_finished(run: RunInfo) -> bool:
    """A revoked run with no task left open (each done or superseded).
    Without a ``closed`` count the stop is not called finished: ``terminal``
    cannot stand in, since it counts blocked and failed tasks too, so ``step`` asks for the stop again rather than plan
    past an open task."""
    if run.closed is None:
        return False
    return revoked(run) and run.tasks > 0 and run.closed >= run.tasks


def _real(runs):
    return [r for r in runs if r.tasks > 0 and not r.key.startswith("repair-")]


def next_run_key(runs, *, today: str) -> str:
    """``initial`` for a first run; the newest unsettled run's key (resume);
    else ``inc-<today>-<n>``, n = 1 + today's settled runs. A run scope with no
    ``backfill-v2 `` task is not a run; a repair key is never resumed."""
    real = sorted(_real(runs), key=lambda r: r.created, reverse=True)
    if not real:
        return "initial"
    if not settled(real[0]):
        return real[0].key
    n = sum(1 for r in real if settled(r) and r.created[:10] == today)
    return f"inc-{today}-{n + 1}"


def repair_run_key(runs, *, today: str) -> str:
    n = sum(1 for r in runs if r.key.startswith(f"repair-{today}-"))
    return f"repair-{today}-{n + 1}"


def run_scope_hex(procedure_iri: str, target_iri: str, run_key: str) -> str:
    """The 12-hex run scope id ``ProcedureRun(run_key)`` derives."""
    return hashlib.md5(f"procedure-run\x1f{procedure_iri}\x1f{target_iri}\x1f{run_key}"
                       .encode()).hexdigest()[:12]


def _read(cypher, params):
    from neptune_memory.backfill.write_shapes import graph_read
    return graph_read(cypher, params)


def list_runs(scope_iri: str, *, read_fn: Callable = None, reported: Optional[str] = None):
    """The project's runs, newest first."""
    read_fn = read_fn or _read
    rows = read_fn(RUNS, {"sid": scope_iri}) or []
    if not rows:
        return []
    counts = {r.get("id"): r for r in read_fn(TASKS, {
        "ids": [r.get("id") for r in rows], "terminal": [_V + s for s in TERMINAL],
        "superseded": _V + "superseded", "closed": [_V + "done", _V + "superseded"]}) or []}
    out = []
    for r in rows:
        key = str(r.get("label") or "").rsplit(":", 1)[-1]
        c = counts.get(r.get("id")) or {}
        out.append(RunInfo(key, str(r.get("created") or ""), int(c.get("tasks") or 0),
                           int(c.get("terminal") or 0), id=str(r.get("id") or ""),
                           revoked=int(c.get("revoked") or 0),
                           closed=int(c["closed"]) if c.get("closed") is not None else None))
    # The reported run and every run created before it are reported (module
    # docstring). A reported key that names no listed run reports nothing.
    marks = [r.created for r in out if reported and r.key == reported]
    if marks:
        upto = max(marks)
        out = [RunInfo(r.key, r.created, r.tasks, r.terminal, r.key, r.id, r.revoked, r.closed)
               if r.created <= upto and not r.key.startswith("repair-") else r for r in out]
    return out


def newest(scope_iri: str, *, read_fn: Callable = None,
           reported: Optional[str] = None) -> Optional[dict]:
    """The newest non-repair run with work, for the status budget."""
    for run in list_runs(scope_iri, read_fn=read_fn, reported=reported):
        if run.tasks and not run.key.startswith("repair-"):
            return {"key": run.key, "started": run.created, "settled": settled(run),
                    "id": run.id, "revoked": revoked(run)}
    return None


def revoked_ids(scope_iri: str, *, read_fn: Callable = None) -> frozenset:
    """The scopes of the project's runs stopped by hand: their
    manifests are not the source's list any more (``coverage``)."""
    return frozenset(r.id for r in list_runs(scope_iri, read_fn=read_fn)
                     if revoked(r) and r.id)
