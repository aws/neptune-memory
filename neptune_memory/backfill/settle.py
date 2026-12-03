# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 ``settle``: the write verb of the status split (design R20, §4.6, §4.11).

It splits ``backfill-status`` into a read verb (``status``, which
writes only the local file) and a write verb, this one. ``settle`` is run
by each gate for its own source, and by the executor when a work task stops
on a block that will not be retried on its own (R20 v3.3 G5, per-source
settle); ``settle --scope S [--source K]`` runs it by hand.

What it writes is the project's one **status record** (design §4.6):

* a ``memory:Resource`` with the deterministic id
  ``resource/R-<local_id(project, "backfill-status")>``, created once by
  ``CreateEntity`` with no ``dcterms:source`` (so its first body is the lazy
  v/1, not an S3-backed promotion), ``isPartOf`` the project and tagged
  ``backfill-status``;
* then every write is ``ResourceUpdate(content_body, summary, tags,
  expected_version=v)``: a version swap, never a metadata-only update (v3.4
  M-5), so two settlers holding the same version serialise and the loser gets
  ``version_conflict``, re-reads and stays silent. The body carries a
  monotonic ``seq``, so its sha always changes;
* the body (< 4 KB) is the project verdict, one verdict per source, the
  owner lines, ``run`` and ``reported``, and each source's counts and run
  numbers (``status.record_numbers``, dropped after the lines when it is too
  long); the description is one plain line
  plus ``nm-status v1 | run=<run scope> | reported=<run_key>``; the tags are
  ``backfill-status`` plus one of ``backfill-done``/``-incomplete``/``-blocked``.

The verdict is ``status.evaluate`` over ``coverage.read_evidence``: coverage
is the only input (row 6 (a)).

Notifications (C25, closed templates) go out only from the write that won:
one per source whose verdict changed (``source-done``, ``paused``), and one
run-end message from the write that moves ``reported=`` to the run's key, when
every ``backfill-v2`` task of the run is terminal or source-terminal-blocked
(R20). A settle that changed no verdict and moved nothing sends nothing.

``settle --retry <source key>`` is the write half of the owner's retry (the
test plan names it ``status --retry``): in the newest run that planned the source, its blocked or failed
work and gate tasks go back to backlog (``TaskUpdate``) and are Submitted
again; the other sources' tasks are not touched (``g_settle::
test_retry_one_source_no_cascade``). The per-source skip ledger it would also
clear is not built yet (R18 M5).

Skipped units: a work task that skipped units the
construer could not answer for settles with them; the body keeps them per
source under ``skipped`` (at most ``executor.SKIPPED_RECORDED`` keys and why)
and ``skipped_count``, with one owner line per source naming the first ones.
A source that is done drops its list. A blocked task pauses its source
whatever its class (``paused_tasks``), and a settle by hand reads
the newest run for that, without moving ``reported=``.

A run stopped by hand (``revoke-run``): its tasks carry
the ``revoked: <why> (by <who> at <when>)`` outcome (:func:`revoked_tasks`).
The verb's own settle moves ``reported=`` to the stopped run's key like any
ended run, keeps who/when/why under ``revoked`` in the body (the newest
:data:`REVOKED_KEPT` runs) and sends no run-end message: the run neither
finished nor paused. Its sources read "stopped by hand" until a newer run
lists them.

@module neptune_memory.backfill.settle
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

from neptune_memory.backfill import cli, nm_lines, notify, registry, status
from neptune_memory.backfill import verdict as V
from neptune_memory.bootstrap_engine import local_id
from neptune_memory.vocab import (
    DCTERMS_DESC, DCTERMS_IS_PART_OF, DCTERMS_MODIFIED, DCTERMS_SOURCE, DCTERMS_TITLE,
    IANA_LATEST_VER, MEMORY_DISPATCH_GEN, MEMORY_OUTCOME, MEMORY_PROCEDURE, MEMORY_PROJECT_KEY,
    MEMORY_SEQ, MEMORY_STATUS, MEMORY_TASK,
)

TAG_STATUS = "backfill-status"
TAG_VERDICT = {"done": "backfill-done", "incomplete": "backfill-incomplete",
               "blocked": "backfill-blocked"}
#: The status body stays under 4 KB so it is never abstracted (§4.6 F12).
BODY_MAX = 4000
#: Owner lines kept in the body.
LINES_MAX = 20
#: Most tasks one run's settle reads (R37): two per source, and the planner
#: plans at most ``registry.LIMIT`` sources, so a planned run never exceeds it.
TASK_LIMIT = 2 * registry.LIMIT

_V = "http://aws.amazon.com/neptune/memory/vocab#status-"
_TERMINAL = {_V + s for s in ("done", "superseded", "failed")}

#: Runs stopped by hand whose who/when/why the body keeps.
REVOKED_KEPT = 5
#: The outcome ``revoke-run`` writes; :func:`revoked_tasks` reads it back.
_REVOKED_RE = re.compile(
    r"\Arevoked: (?P<why>.*) \(by (?P<by>[^()]*) at (?P<at>[^()]*)\)\Z", re.S)

#: The record's plain line, by project verdict (passes owner_text_ok).
SUMMARY = {"done": "The backfill of this project is done.",
           "incomplete": "The backfill of this project is still reading.",
           "blocked": "The backfill of this project is paused; run the status command for the "
                      "next step."}

#: The run's ``backfill-v2`` tasks. ``gen`` (``memory:dispatch_gen``, the
#: attempt) and ``modified`` (when the task last changed: for a stopped task,
#: when it stopped) are what the requeue sweep decides on; both are
#: existing properties, read only.
RUN_TASKS = (
    f"MATCH (t:`{MEMORY_TASK}`)-[:`{DCTERMS_IS_PART_OF}`]->(r {{id: $run}}) "
    f"WHERE t.`{DCTERMS_TITLE}` STARTS WITH 'backfill-v2 ' "
    f"OPTIONAL MATCH (t)-[:`{MEMORY_STATUS}`]->(s) "
    f"RETURN t.id AS id, t.`{DCTERMS_TITLE}` AS title, s.id AS status, "
    f"t.`{MEMORY_OUTCOME}` AS outcome, t.`{MEMORY_DISPATCH_GEN}` AS gen, "
    f"toString(t.`{DCTERMS_MODIFIED}`) AS modified LIMIT {TASK_LIMIT + 1}")

#: The record and its latest version (its body's S3 object). The body is read
#: straight from that object, never through ``ResourceGet``, which counts the
#: read in ``memory:fetchCount`` (a property v2 must not write on a Resource).
RECORD = (
    f"MATCH (r {{id: $rid}}) OPTIONAL MATCH (r)-[:`{IANA_LATEST_VER}`]->(v) "
    f"RETURN r.id AS id, r.`{DCTERMS_DESC}` AS description, v.id AS vid, v.`{MEMORY_SEQ}` AS seq, "
    f"v.`{DCTERMS_SOURCE}` AS src LIMIT 1")


#: The project key of the scope's pinned procedure (``pin`` writes it).
PINNED_KEY = (
    f"MATCH (p:`{MEMORY_PROCEDURE}`)-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
    f"WHERE p.`{MEMORY_PROJECT_KEY}` IS NOT NULL "
    f"RETURN p.`{MEMORY_PROJECT_KEY}` AS key LIMIT 2")


def _pinned_key(d, project_iri: str) -> str:
    """The one pinned key of ``project_iri``, or "" (none, two, or no read).
    Naming the project never stops a settle."""
    try:
        rows = d.read(PINNED_KEY, {"sid": d.resolve(project_iri)}) or []
    except Exception as exc:  # noqa: BLE001 — the notice still goes out, as "this project"
        print(f"[bf2-settle] project key not read: {type(exc).__name__}", file=sys.stderr)
        return ""
    keys = {r.get("key") for r in rows if isinstance(r.get("key"), str)}
    return keys.pop() if len(keys) == 1 else ""


def record_id(project_iri: str) -> str:
    """The project's status record id (design §4.6)."""
    return "resource/" + local_id("R-", project_iri, "backfill-status")


def reported_key(project_iri: str, *, read: Callable = None,
                 resolve: Callable = None) -> Optional[str]:
    """The run key the status record reports (``reported=`` on its
    ``nm-status`` line), or None: no record yet, no line, a malformed line or
    no ``reported`` field. One bounded read by id (R37). ``step`` and
    ``status`` read this to tell a settled run."""
    if read is None:
        from neptune_memory.backfill.write_shapes import graph_read as read
    if resolve is None:
        from neptune_memory.graph import _resolve_id as resolve
    rows = read(RECORD, {"rid": resolve(record_id(project_iri))}) or []
    line = nm_lines.parse(rows[0].get("description")) if rows else None
    if not isinstance(line, nm_lines.Line) or line.kind != "nm-status":
        return None
    value = line.fields.get("reported")
    return value if isinstance(value, str) and value else None


@dataclass
class Outcome:
    """What one settle did."""

    won: bool
    verdict: str
    version: int = 0
    reported: Optional[str] = None
    run_ended: bool = False
    events: list = field(default_factory=list)


class Deps:
    """Every graph and local touch of ``settle``; tests override them."""

    def read_registry(self, scope_iri):
        return registry.read(scope_iri)

    def evidence(self, scope_iri, reg) -> dict:
        return status.Deps().evidence(scope_iri, reg)

    def read(self, cypher, params):
        from neptune_memory.backfill.write_shapes import graph_read
        return graph_read(cypher, params)

    def resolve(self, node_id):
        from neptune_memory.graph import _resolve_id
        return _resolve_id(node_id)

    def load_body(self, src: Optional[str]) -> Optional[dict]:
        """The previous status body from its version's S3 object (None when
        unreadable: the next write then starts the verdicts afresh)."""
        if not src:
            return None
        from neptune_memory.backfill.writer import GraphStore
        try:
            return json.loads(GraphStore().load_json(src).decode("utf-8"))
        except Exception:  # noqa: BLE001 — an unreadable body is no previous body
            return None

    def create(self, doc: dict) -> dict:
        from neptune_memory import server
        return json.loads(server.CreateEntity(json.dumps(doc)))

    def update(self, rid, *, body: str, summary: str, tags: list, expected: int) -> dict:
        from neptune_memory import server
        return json.loads(server.ResourceUpdate(rid, expected_version=expected, content_body=body,
                                                summary=summary, tags=tags))

    def tag_iri(self, label: str) -> str:
        from neptune_memory.backfill import tags
        found, _missing = tags.preflight()
        return found[label]

    def notify(self, scope_iri, kind, **kw):
        return notify.notify_local(scope_iri, kind, **kw)

    def now(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def newest_run(self, scope_iri) -> Optional[dict]:
        """The project's newest run (``runs.newest``), for a settle by hand."""
        from neptune_memory.backfill import runs
        return runs.newest(scope_iri, reported=reported_key(scope_iri))

    def requeue_view(self, scope_iri, rows) -> dict:
        """What the requeue sweep decided for the run's stopped tasks (this
        computer's requeue file). Empty when the file cannot be read."""
        from neptune_memory.backfill import requeue
        try:
            return requeue.view(requeue.read_ledger(scope_iri), rows)
        except (OSError, ValueError):
            return {}


def _version(vid: Optional[str], seq) -> int:
    if not vid:
        return 0
    try:
        return int(seq) if seq is not None else int(str(vid).rsplit("/", 1)[-1])
    except (TypeError, ValueError):
        return 0


def run_state(rows: list, *, waiting=frozenset(), held=frozenset()) -> tuple:
    """(every task settled, per source: the reason it is paused or None).

    A task is settled when it is done, superseded or failed, or blocked on a
    class that is not requeued (``[auth]`` waits for a sign-in, ``[config]``
    and a plain block for a person), or blocked on a requeue class that the
    requeue sweep left for a person (``held``). A gate still waiting
    on a work task blocked that way is source-terminal-blocked (R20). A task
    the sweep starts again on its own (``waiting``) keeps the run open, a
    failed one included.
    """
    ended, blocked_src, _live = run_view(rows, waiting=waiting, held=held)
    return ended, blocked_src


def run_view(rows: list, *, waiting=frozenset(), held=frozenset()) -> tuple:
    """:func:`run_state` plus whether any task of the run can still move:
    (ended, per source the not-requeued blocked reason, live). ``live`` is
    False when every task is terminal, blocked, or a gate waiting on a
    blocked work task of its source, unless the requeue sweep
    starts one of them again on its own (``waiting``: task ids from
    ``requeue.waiting_ids``). ``held``: blocked task ids the sweep
    left for a person (``requeue.held_ids``)."""
    if len(rows) > TASK_LIMIT:
        # Not a run the code planner made (it plans at most TASK_LIMIT tasks):
        # never report it ended from a partial read.
        print(f"[bf2-settle] run has more than {TASK_LIMIT} backfill tasks; not read",
              file=sys.stderr)
        return False, {}, True
    blocked_src: dict = {}
    any_blocked: set = set()
    pending = []
    for r in rows:
        title = r.get("title") or ""
        role, _, key = title[len(V.TITLE_PREFIX):].partition(": ")
        st = r.get("status") or ""
        if r.get("id") in waiting and st in (_V + "blocked", _V + "failed"):
            # Starts again on its own: the run is still going.
            pending.append((role, key, "waiting"))
            continue
        if st in _TERMINAL:
            continue
        if st == _V + "blocked":
            any_blocked.add(key)
            cls, reason = V.parse_outcome(r.get("outcome") or "")
            if cls not in V.REQUEUE_CLASSES or r.get("id") in held:
                blocked_src[key] = reason
                continue
        pending.append((role, key, st))
    still = [(role, key) for role, key, _st in pending
             if not (role == "gate" and key in blocked_src)]
    waits = {key for _role, key, st in pending if st == "waiting"}
    live = any(st == "waiting" or (st != _V + "blocked"
                                   and not (role == "gate" and key in any_blocked
                                            and key not in waits))
               for role, key, st in pending)
    return (bool(rows) and not still), blocked_src, live


#: The plain reason of a step that failed without a verdict of its own (the
#: supervisor's ``worker_crashed``, a worker-loop crash). Passes
#: owner_text_ok.
STEP_FAILED = "the backfill step stopped before it finished"


def stopped_tasks(rows: list) -> dict:
    """source key -> ``{"id", "status", "outcome", "reason"}`` for the task
    that holds each source of a run back: a blocked or failed ``backfill-v2``
    task, whatever its class.

    The work task wins over its gate: a gate blocked on "Dependency failed"
    only says that its work task failed, and run 3b's status named the gate
    ("it needs a person") instead of the work task that failed. ``status`` is
    ``blocked`` or ``failed``; ``outcome`` is the task's own text (operator
    detail, never an owner line); ``reason`` is the plain line: a blocked
    task's outcome without its ``[class n/3]`` prefix, a failed task's only
    when it is a classed verdict (``failed [config] ...``), else
    :data:`STEP_FAILED`.
    """
    out: dict = {}
    if len(rows) > TASK_LIMIT:
        return out
    for r in sorted(rows, key=lambda r: 0 if (r.get("title") or "").startswith(
            V.TITLE_PREFIX + "work") else 1):
        st = r.get("status") or ""
        if st not in (_V + "blocked", _V + "failed"):
            continue
        title = r.get("title") or ""
        _role, _, key = title[len(V.TITLE_PREFIX):].partition(": ")
        if not key or key in out:
            continue
        outcome = r.get("outcome") or ""
        cls, reason = V.parse_outcome(outcome)
        if st == _V + "failed" and cls is None:
            # A failure no verdict named (the supervisor's reaper writes
            # "worker_crashed"): a plain line, never the raw token.
            reason = STEP_FAILED
        out[key] = {"id": r.get("id") or "", "status": st[len(_V):], "outcome": outcome,
                    "reason": (reason or "it needs a person").rstrip(".")}
    return out


def paused_tasks(rows: list) -> dict:
    """source key -> (task id, plain reason) for every blocked or failed
    ``backfill-v2`` task of a run, whatever its class (failed:
). See :func:`stopped_tasks`, which this reads.

    A stopped step is paused, not "still reading", until something starts it
    again: the requeue sweep or ``settle --retry``. The callers drop
    the tasks the sweep starts again on its own (``requeue.waiting_ids``).
    The work task's reason wins over its gate's.
    """
    return {k: (v["id"], v["reason"]) for k, v in stopped_tasks(rows).items()}


def revoked_outcome(why: str, by: str, at: str) -> str:
    """The outcome ``revoke-run`` puts on every task it supersedes."""
    from neptune_memory.backfill.runs import REVOKED_PREFIX
    return f"{REVOKED_PREFIX}{why} (by {by} at {at})"


def revoked_tasks(rows: list) -> dict:
    """source key -> ``{"why", "by", "at"}`` for the sources of a run that
    ``revoke-run`` stopped: a superseded ``backfill-v2`` task whose outcome is
    :func:`revoked_outcome`'s. The work task's wins over its gate's."""
    out: dict = {}
    if len(rows) > TASK_LIMIT:
        return out
    for r in sorted(rows, key=lambda r: 0 if (r.get("title") or "").startswith(
            V.TITLE_PREFIX + "work") else 1):
        if (r.get("status") or "") != _V + "superseded":
            continue
        m = _REVOKED_RE.match(r.get("outcome") or "")
        title = r.get("title") or ""
        _role, _, key = title[len(V.TITLE_PREFIX):].partition(": ")
        if m and key and key not in out:
            out[key] = {"why": m["why"], "by": m["by"], "at": m["at"]}
    return out


def _merge_revoked(body: dict, prev: dict, revoked: Optional[dict]) -> None:
    """Who stopped which run, when and why: the previous body's
    entries plus this settle's, the newest :data:`REVOKED_KEPT` by time."""
    merged = {k: v for k, v in (prev.get("revoked") or {}).items() if isinstance(v, dict)}
    merged.update({k: dict(v) for k, v in (revoked or {}).items()})
    if merged:
        keep = sorted(merged, key=lambda k: str(merged[k].get("at") or ""))[-REVOKED_KEPT:]
        body["revoked"] = {k: merged[k] for k in keep}


def _line(run: Optional[str], reported: Optional[str]) -> str:
    return nm_lines.render("nm-status", {"run": run, "reported": reported})


#: The record's owner line for a source with skipped units (passes
#: owner_text_ok when the unit keys do).
SKIPPED_LINE = "{source}: skipped {m} items the assistant could not read: {items}"


def _merge_skipped(body: dict, prev: dict, rep, skipped: Optional[dict],
                   skipped_count: Optional[dict]) -> None:
    """The run report's skipped units (design R18 "skipped units
    are one per-source JSON object"): this settle's lists replace their
    sources' lists, the previous body's lists stay for the other sources, and
    a source that is done drops its list (every unit of it is covered). One
    owner line per source names the first units."""
    from neptune_memory.backfill.owner_text import owner_text_ok
    lists = {k: list(v) for k, v in (prev.get("skipped") or {}).items() if isinstance(v, list)}
    counts = {k: int(v) for k, v in (prev.get("skipped_count") or {}).items()
              if isinstance(v, int) and not isinstance(v, bool)}
    for k, v in (skipped or {}).items():
        lists[k] = list(v)
        counts[k] = int((skipped_count or {}).get(k, len(v)))
    done = {r["source_key"] for r in rep.sources if r.get("verdict") == "done"}
    lists = {k: v for k, v in lists.items() if k not in done and v}
    # Rebuilt from the lists, so a previous body with a list but no (or a
    # bad) count cannot leave a source without one.
    counts = {k: max(counts.get(k) or 0, len(v)) for k, v in lists.items()}
    if not lists:
        return
    body["skipped"] = lists
    body["skipped_count"] = counts
    for k in sorted(lists):
        names = ", ".join(str(e.get("unit")) for e in lists[k][:3] if isinstance(e, dict))
        more = counts[k] - min(3, len(lists[k]))
        line = SKIPPED_LINE.format(source=k, m=counts[k], items=names) + \
            (f" and {more} more" if more > 0 else "") + "."
        if owner_text_ok(line) and len(body["lines"]) < LINES_MAX:
            body["lines"].append(line)


def _events(project: str, prev: dict, new: dict, rep, paused: dict) -> list:
    """The per-source notifications this write owes (verdict changes only)."""
    out = []
    before = prev.get("sources") or {}
    absent = "done" if prev.get("done_omitted") else None
    for row in rep.sources:
        key, v = row["source_key"], row.get("verdict")
        if v == before.get(key, absent) or v not in ("done", "blocked"):
            continue
        if v == "done":
            out.append(("source-done", {"source": key, "project": project,
                                        "k": row.get("enumerated", 0)}))
        else:
            out.append(("paused", {"source": key, "project": project,
                                   "reason": paused.get(key) or "it needs a person"}))
    return out


def settle(project_iri: str, *, run_scope: Optional[str] = None, run_key: Optional[str] = None,
           source: Optional[str] = None, deps: Deps = None, project_label: str = "",
           paused: Optional[dict] = None, skipped: Optional[dict] = None,
           skipped_count: Optional[dict] = None, revoked: Optional[dict] = None) -> Outcome:
    """Write the project's status record once and emit what changed.

    @param run_scope The run scope whose end this settle may report
    @param run_key That run's key (the ``reported=`` value)
    @param source The source this settle is for (logging only: the record
        always carries every source, so a later settle never loses another
        source's verdict)
    @param paused source key -> plain reason, for sources this caller knows
        are blocked (the record's verdict is ``blocked`` for them)
    @param skipped source key -> ``[{"unit", "why"}]``: the units a work task
        skipped because the construer could not answer for them.
        They replace that source's list in the record; other sources keep
        theirs, and a source that is done drops its list.
    @param skipped_count source key -> how many were skipped (the list may be
        cut to ``executor.SKIPPED_RECORDED``)
    @param revoked run key -> ``{"run", "why", "by", "at"}``: the run
        ``revoke-run`` stopped, kept in the body's ``revoked``
    """
    d = deps or Deps()
    # Owners read the project key, never the scope id (E-A1).
    project = notify.project_name(project_iri, project_label)
    if project == notify.NO_NAME:
        # A worker computer has no local status file (pin ran on the owner's):
        # name the project by its pinned procedure's key in the graph.
        project = notify.project_name(project_iri, _pinned_key(d, project_iri))
    reg = d.read_registry(project_iri)
    evidence = d.evidence(project_iri, reg)
    blocked_now = dict(paused or {})
    ended = False
    stopped: dict = {}
    rq: dict = {}
    if run_scope:
        rows = d.read(RUN_TASKS, {"run": run_scope}) or []
        reader = getattr(d, "requeue_view", None)
        rq = (reader(project_iri, rows) or {}) if reader is not None else {}
        from neptune_memory.backfill import requeue
        waiting = requeue.waiting_ids(rq)
        ended, _run_blocked = run_state(rows, waiting=waiting, held=requeue.held_ids(rq))
        stopped = revoked_tasks(rows)
        # A stopped task pauses its source, whatever its class,
        # unless the requeue sweep starts it again on its own: that
        # source reads "starts again on its own" and sends no paused notice.
        for k, (tid, why) in paused_tasks(rows).items():
            if tid in waiting:
                blocked_now.pop(k, None)
                continue
            blocked_now.setdefault(k, why)
    for key, why in blocked_now.items():
        ev = evidence.get(key)
        if ev is None:
            evidence[key] = status.SourceEvidence(blocked=why or "it needs a person")
        elif getattr(ev, "blocked", None) is None:
            ev.blocked = why or "it needs a person"
    rep = status.evaluate(reg, evidence, revoked=stopped, requeue=rq)
    rid = d.resolve(record_id(project_iri))
    rows = d.read(RECORD, {"rid": rid}) or []
    version = _version(rows[0].get("vid"), rows[0].get("seq")) if rows else 0
    prev = (d.load_body(rows[0].get("src")) or {}) if version else {}
    if version and not prev:
        # The record has a body that cannot be read now: what was sent and
        # which run was reported are unknown, so this settle writes nothing
        # and sends nothing; the next settle (the gate's, a retry or the
        # supervisor's sweep) finds the body again (run-edf7a41f7a8b: writing would either re-send every notice or
        # lose reported=).
        print("[bf2-settle] the status record's body could not be read; nothing written",
              file=sys.stderr)
        return Outcome(False, rep.verdict, version)
    if not rows:
        doc = {"@type": "memory:Resource", "@id": rid,
               "dcterms:title": "Backfill status of this project",
               "dcterms:description": SUMMARY[rep.verdict] + "\n" + _line(None, None),
               "dcterms:isPartOf": project_iri, "dcterms:subject": d.tag_iri(TAG_STATUS)}
        reply = d.create(doc)
        err = str(reply.get("error") or "") if isinstance(reply, dict) else ""
        if err and "already exists" not in err:
            raise RuntimeError(f"status record not created: {err[:200]}")
    reported = prev.get("reported")
    moved = bool(ended and run_key and reported != run_key)
    if moved:
        reported = run_key
    body = {"v": 1, "seq": int(prev.get("seq") or 0) + 1, "verdict": rep.verdict,
            "run": run_scope or prev.get("run"), "reported": reported,
            "sources": {r["source_key"]: r.get("verdict") for r in rep.sources},
            "counts": {r["source_key"]: [r.get("covered", 0), r.get("enumerated", 0)]
                       for r in rep.sources},
            # The run numbers status shows for a settled run without its
            # check (status.from_record).
            "numbers": {r["source_key"]: status.record_numbers(r) for r in rep.sources
                        if r.get("verdict") in status.RECORDED_VERDICTS},
            "lines": rep.lines[:LINES_MAX], "updated": d.now()}
    _merge_skipped(body, prev, rep, skipped, skipped_count)
    _merge_revoked(body, prev, revoked)
    text = json.dumps(body, sort_keys=True)
    while len(text.encode("utf-8")) > BODY_MAX and body["lines"]:
        body["lines"] = body["lines"][:-1]
        text = json.dumps(body, sort_keys=True)
    if len(text.encode("utf-8")) > BODY_MAX and body.get("numbers"):
        # Next the run numbers: without them status checks the source again
        # (correct, slower), so they go before the skipped names and the
        # verdicts.
        body.pop("numbers", None)
        text = json.dumps(body, sort_keys=True)
    if len(text.encode("utf-8")) > BODY_MAX and body.get("skipped"):
        # The skipped units' names go before any verdict does: their counts
        # stay.
        body.pop("skipped", None)
        text = json.dumps(body, sort_keys=True)
    if len(text.encode("utf-8")) > BODY_MAX:
        # Many sources: keep only the ones that are not done (a missing key
        # reads as done, ``done_omitted``) and drop the counts.
        body["done_omitted"] = sum(1 for v in body["sources"].values() if v == "done")
        body["sources"] = {k: v for k, v in body["sources"].items() if v != "done"}
        body.pop("counts", None)
        text = json.dumps(body, sort_keys=True)
    if len(text.encode("utf-8")) > BODY_MAX:
        # Still over: the record would be abstracted (§4.6 F12). Write nothing
        # rather than an over-cap body; the
        # per-source map in machine JSON is the follow-up (CR description).
        print(f"[bf2-settle] status body over {BODY_MAX} bytes; nothing written",
              file=sys.stderr)
        return Outcome(False, rep.verdict, version)
    summary = SUMMARY[rep.verdict] + "\n" + _line(body["run"], reported)
    reply = d.update(rid, body=text, summary=summary,
                     tags=[TAG_STATUS, TAG_VERDICT[rep.verdict]], expected=version)
    if isinstance(reply, dict) and reply.get("error"):
        if "version_conflict" in str(reply.get("error")):
            # Another settle wrote first: it emits; this one stays silent.
            return Outcome(False, rep.verdict, version)
        raise RuntimeError(f"status record not written: {str(reply['error'])[:200]}")
    out = Outcome(True, rep.verdict, int(reply.get("current_version") or version + 1),
                  reported, ended)
    out.events = _events(project, prev, body, rep, blocked_now)
    if moved and not (stopped or revoked):
        # A run stopped by hand neither finished nor paused: no run-end
        # message.
        n = len([r for r in rep.sources if r.get("verdict") != "off"])
        b = len([r for r in rep.sources if r.get("verdict") == "blocked"])
        if b:
            out.events.append(("run-paused", {"project": project, "b": b, "n": n}))
        else:
            m = sum(int(r.get("enumerated") or 0) for r in rep.sources)
            out.events.append(("run-done", {"project": project, "n": n, "m": m}))
    for kind, values in out.events:
        # Best effort, after the commit point: a failed notice must not drop the
        # rest, since a later settle sees nothing changed.
        try:
            d.notify(project_iri, kind, **values)
        except Exception as exc:  # noqa: BLE001
            print(f"[bf2-settle] notice {kind} failed: {type(exc).__name__}", file=sys.stderr)
    return out


RETRIED = "{source} will be read again: {n} of its steps were started again."
NOTHING_TO_RETRY = "Nothing of {source} is waiting to be tried again."

_RETRYABLE = {_V + "blocked", _V + "failed"}


class RetryDeps(Deps):
    def task_update(self, tid, status):
        from neptune_memory import server
        return json.loads(server.TaskUpdate(tid, status=status))

    def submit(self, tid):
        from neptune_memory import server
        return json.loads(server.Submit(tid))

    def supervisor_running(self) -> bool:
        from neptune_memory.dispatch import supervisor_running
        return supervisor_running()

    def supervisor_runs_backfill_v2(self) -> bool:
        """The last supervisor to start says its worker-loop runs backfill
        tasks with the executor (``step`` reads the same)."""
        from neptune_memory.dispatch import supervisor_runs_backfill_v2
        return supervisor_runs_backfill_v2()


def worker_too_old(d: RetryDeps, out) -> Optional[int]:
    """``step``'s running-supervisor check, for the retries: a
    retry Submits tasks again, and an older running supervisor's worker-loop
    would run them as an assistant prompt. Same line
    (``step.WORKER_TOO_OLD``) and exit code as ``step``; None when the retry
    may go on. With no supervisor running a retry still queues, as before:
    ``step``'s own no-worker refusal is a separate check."""
    from neptune_memory.backfill.step import WORKER_TOO_OLD
    if not d.supervisor_running() or d.supervisor_runs_backfill_v2():
        return None
    cli._say(out, WORKER_TOO_OLD)
    print("[bf2-settle] the running worker-supervisor does not advertise backfill v2 "
          "(supervisor.meta has no backfill_v2); restart it from this checkout; "
          "nothing was started again", file=sys.stderr)
    return cli.NEEDS_PERSON


def retry(project_iri: str, source: str, *, deps: RetryDeps = None) -> int:
    """Set the source's stopped tasks of its newest run back to backlog and
    Submit them; returns how many moved. Work first, so its gate waits on it."""
    from neptune_memory.backfill import runs
    d = deps or RetryDeps()
    mine: list = []
    for run in d.read(runs.RUNS, {"sid": project_iri}) or []:
        rows = d.read(RUN_TASKS, {"run": run.get("id")}) or []
        mine = [r for r in rows if (r.get("title") or "").endswith(f": {source}")]
        if mine:
            break
    mine.sort(key=lambda r: 0 if (r.get("title") or "").startswith(V.TITLE_PREFIX + "work") else 1)
    moved = 0
    for r in mine:
        if r.get("status") not in _RETRYABLE:
            continue
        reply = d.task_update(r["id"], "backlog")
        if isinstance(reply, dict) and reply.get("error"):
            continue
        d.submit(r["id"])
        moved += 1
    return moved


TASK_RETRIED = "That step will be run again."
TASK_NOT_WAITING = "That step is not waiting to be tried again."
TASK_NOT_OURS = "That step is not part of this project's backfill, so nothing was started again."


def retry_task(project_iri: str, task: str, *, deps: RetryDeps = None) -> Optional[int]:
    """``status --retry T-<hex>`` (C15): the project's named stopped step back to
    backlog and Submitted: 1 moved, 0 not stopped, None when no run of the
    project has it (legacy tasks' 6 h / ``--confirm`` path is not built)."""
    from neptune_memory.backfill import runs
    d = deps or RetryDeps()
    suffix = "/" + (task if task.startswith("task/") else "task/" + task)
    for run in d.read(runs.RUNS, {"sid": project_iri}) or []:
        for r in d.read(RUN_TASKS, {"run": run.get("id")}) or []:
            if not str(r.get("id") or "").endswith(suffix):
                continue
            if r.get("status") not in _RETRYABLE:
                return 0
            reply = d.task_update(r["id"], "backlog")
            if isinstance(reply, dict) and reply.get("error"):
                return 0
            d.submit(r["id"])
            return 1
    return None


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise cli._Usage(message)


def add_options(p) -> None:
    """The verb's own options (its parser and ``settle --help``). ``--sweep``
    is listed for the help only: ``verbs.main`` runs it before this verb's
    parser (``requeue.main``, host-wide, no ``--scope``)."""
    p.add_argument("--source", help="settle only this source key")
    p.add_argument("--retry", metavar="SOURCE",
                   help="start this source's stopped steps of the newest run again")
    p.add_argument("--sweep", action="store_true",
                   help="the automatic requeue sweep of this computer (run by the background "
                        "worker; takes no --scope)")


def handler(ctx: cli.Context, *, deps: Deps = None) -> int:
    """``settle --scope S [--source K]``: write the status record now."""
    out = ctx.out
    p = _Parser(prog=f"{cli.PROG} settle", add_help=False)
    add_options(p)
    try:
        a = p.parse_args(ctx.extra)
    except cli._Usage:
        cli._say(out, cli.USAGE)
        return cli.ERROR
    if a.sweep:
        # verbs.main runs the sweep before this parser; reaching it here (an
        # injected verb table) is a usage error, as before --sweep was listed.
        cli._say(out, cli.USAGE)
        return cli.ERROR
    from neptune_memory.backfill import answers
    if not answers.session_id():
        cli._say(out, answers.NO_SESSION)
        return cli.ERROR
    if a.retry:
        rd = deps if isinstance(deps, RetryDeps) else RetryDeps()
        refused = worker_too_old(rd, out)
        if refused is not None:
            return refused
        n = retry(ctx.scope_iri, a.retry, deps=rd)
        cli._say(out, RETRIED.format(source=a.retry, n=n) if n
                 else NOTHING_TO_RETRY.format(source=a.retry))
        return cli.OK if n else cli.NEEDS_PERSON
    res = settle(ctx.scope_iri, source=a.source, deps=deps,
                 run_scope=_newest_run_scope(ctx.scope_iri, deps))
    cli._say(out, SUMMARY[res.verdict])
    return cli.OK if res.verdict == "done" else cli.NEEDS_PERSON


def _newest_run_scope(scope_iri: str, deps) -> Optional[str]:
    """The newest run's scope, so a settle by hand sees that run's blocked
    tasks and says "paused". Only the scope: without a run key a
    settle by hand never moves ``reported=``, as before. None when there is
    no run, or the deps cannot say (a test double)."""
    reader = getattr(deps or Deps(), "newest_run", None)
    if reader is None:
        return None
    run = reader(scope_iri)
    return (run or {}).get("id") or None
