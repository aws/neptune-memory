# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 automatic requeue: ``settle --sweep`` (design R18 F6, R19 F11, R20 G5, R32, R36 F6).

Without it nothing starts a stopped backfill task again: a run over about 145
items can need a person to run ``settle --retry`` several times. A stop can be
written by the supervisor's reaper (``failed`` ``worker_crashed``) with no
backfill process left alive, and a ``[transient]`` retry needs a delay, so the requeue is a
periodic pass on the computer that runs the work, not an epilogue of the
attempt.

**Where it runs.** ``bin/worker-supervisor`` launches ``neptune-memory-backfill
settle --sweep`` as a detached child every :data:`SWEEP_S` (the first one a
minute after it starts), one at a time. :func:`main` takes a lock, so two
sweeps on one computer never overlap. Under the lock it pins the sweep's own
Session (:func:`sweep_session`), so every write the sweep
makes records its Interaction; without one it sweeps nothing. Before that, a
running worker-supervisor whose ``supervisor.meta`` does not advertise
``backfill_v2`` (one restarted from an older checkout) makes it sweep nothing
and exit 3, as ``step`` does. ``settle`` stays the one write verb
: the sweep's writes are ``TaskUpdate``, ``Submit`` and the
status record's ``settle``, all typed tools.

**Which projects.** The projects with a local status file or a requeue file on
this computer, touched within the run budget (R37 F11: the requeue reads are
anchored on this host's projects). For each, the newest run that was not
stopped by hand, and its ``backfill-v2`` tasks (one bounded read,
``settle.RUN_TASKS``).

**Which tasks.** Per source, the stopped task: the work task when it is blocked
or failed, else the gate (``settle.stopped_tasks``'s rule). A source with a
task in backlog or running is moving and is left alone, so a requeue never
runs a second attempt beside one (and Submit's ``dispatch_gen`` lets one claim
run, R35). Only the task's home computer requeues it (R19 F11): the manifest's
``host=`` is this computer's host id, or, before a manifest exists, this
computer ran that attempt.

**The rule** (:func:`decide`), for a task inside the 7-day run budget whose
owner's go-ahead is current (R36, R32):

* ``[timeout-progress]``, ``[timeout]``, ``[lost]`` and ``[transient]``: started
  again at once when the attempt that stopped increased the source's covered
  count in the graph (F6: measured from the graph, not self-reported), with
  no cap; without an increase it counts toward :data:`verdict.CAP` attempts
  without progress (counted from ``memory:dispatch_gen``, R18 F6) and is
  started again after a backoff of ``BACKOFF_S * 2**(n-1)``; at the cap it
  waits for a person. Progress resets the count.
* ``failed`` ``worker_crashed`` (the worker process died: a sleep, an expired
  key): like ``[timeout-progress]`` when that attempt increased coverage, at
  most once per :data:`CRASH_WINDOW_S`; without progress it waits for a
  person.
* ``[auth]``, ``[config]``, a plain block, any other failure, and "another run
  is reading this source" (the R35 loser) wait for a person; the status line
  says why and what to do.

**A gate nothing picks up**. A gate in backlog behind a
work task that is done counts as moving above, but a gate whose queue file is
gone (or was never made) waits for ever: run 3's gate sat in backlog ~30 h
while status said "reading". So each sweep also takes every gate of the run
that is in backlog, whose work task is done or superseded, untouched for more
than :data:`GATE_STALE_S` (:func:`stale_gates`) and with no pending or active
file at its attempt on this computer, and Submits it again: on the home
computer only, inside the budget with a current go-ahead, after reading it
again, at most :data:`GATE_RESUBMITS` times. ``status`` says "the final check
has been waiting to be picked up since <time> UTC" for such a gate.

A requeue is ``TaskUpdate(backlog)`` plus ``Submit`` on the same task, the work
task first and then its gate if the gate was blocked or failed with it (as
``settle --retry`` does). The run, its plan and its list of items stay: the
next attempt reads the manifest and never lists again (R36).

**Progress evidence.** The executor records, for each attempt (``gen``), the
covered count it read from the graph when it started (:func:`record_start`).
The sweep reads the source's coverage once when it decides and compares. An
attempt with no start count that left a list of items where there was none
made progress (listing is progress, F6). The count and the requeue history
live in this computer's requeue file, ``~/.local/share/neptune-memory/
backfill-requeue/<graph-key>/<scope-hex>.json`` (0600, written under a lock;
per graph): only the home
computer requeues, and nothing here is a graph property.

**Seen by people.** ``status`` (and ``--json`` under ``requeue``) and the status
record read the same file (:func:`view`): a task waiting for its backoff reads
"starts again on its own at about <time> UTC" and does not pause its source; a
task left for a person reads "paused, <reason>; <what to do>". The sweep logs
one line per decision (``[bf2-requeue] ...``, in the supervisor's
``bf2-sweep.log``), and the next attempt's worker log names the requeue.

@module neptune_memory.backfill.requeue
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from neptune_memory.backfill import verdict as V

#: How often the supervisor launches a sweep, seconds (R20 G5 "the 300 s
#: sweep"). The supervisor owns the timer; this is the documented value.
SWEEP_S = 300
#: First retry of an attempt that made no progress waits this long; each
#: further one twice as long (``BACKOFF_S * 2**(n-1)``).
BACKOFF_S = 300
#: A crashed attempt that made progress is started again at most once in
#: this window, so a worker that dies over and over is not restarted in a
#: tight loop.
CRASH_WINDOW_S = 3600
#: Start counts kept per task (newest gens).
STARTS_KEPT = 12
#: Requeue files and tasks older than this are dropped: past the run budget
#: nothing requeues (8 days: the 7-day budget plus a day).
KEEP_S = 8 * 86_400
#: The outcome a requeued task carries in backlog (operator text; the next
#: attempt's worker log repeats it).
REQUEUED_PREFIX = "requeued automatically: "

_V = "http://aws.amazon.com/neptune/memory/vocab#status-"

# ── owner lines (closed templates; each passes owner_text_ok) ───────────────

#: A source whose stopped step starts again on its own after a wait.
WAITING = "{source}: {reason}; it starts again on its own at about {time} UTC."
#: A source whose stopped step waits for a person: the reason, then the step.
HELD = "{source}: paused, {reason}; {step}."
#: The plain reason when a task's own outcome does not pass owner_text_ok.
REASON_FALLBACK = "it stopped before it finished"
#: What a person does, by why the sweep left the step (each passes owner_text_ok).
STEPS = {
    "auth": "it is not started again on its own: sign in again, then retry",
    "other-run": ("it is not started again on its own while another run reads this "
                  "source; retry it once that run is done"),
    "cap": ("it stopped {n} times without reading anything new, so it is not started "
            "again on its own; retry it once the cause is fixed"),
    "crash": ("it stopped before it finished and read nothing new, so it is not started "
              "again on its own; retry it"),
    "config": "it is not started again on its own; retry it once the cause is fixed",
    "failed": "it is not started again on its own; retry it once the cause is fixed",
    "consent": ("the owner's go-ahead for this backfill has expired, so it is not started "
                "again on its own; start the backfill again from the project"),
    "over-budget": ("this run has been going on for too long, so nothing is started "
                    "again on its own; the next step starts a new run"),
    "no-age": ("when this run started could not be read, so it is not started again on "
               "its own; retry it"),
}


# ── the decision (pure) ─────────────────────────────────────────────────────

@dataclass(frozen=True)
class Stopped:
    """One stopped ``backfill-v2`` task, as the sweep read it."""

    id: str
    role: str            # "work" | "gate"
    source: str
    status: str          # "blocked" | "failed"
    outcome: str
    gen: int             # memory:dispatch_gen: the attempt that stopped
    stopped_at: float    # epoch seconds of the stop (dcterms:modified)


@dataclass
class Decision:
    """What the sweep does with one stopped task.

    ``action``: ``requeue`` (now), ``wait`` (requeue at ``next_at``),
    ``person`` (left for a person; ``why`` names the step) or ``skip`` (not
    this computer's task: nothing is written).
    """

    action: str
    why: str
    cls: Optional[str] = None
    count: int = 0
    next_at: Optional[float] = None
    progressed: bool = False


def kind(status: str, outcome: str) -> tuple:
    """(kind, class) of a stop: kind ``requeue`` (a requeue class), ``crash``
    (failed ``worker_crashed``), or a person reason (``auth``, ``config``,
    ``other-run``, ``failed``)."""
    if status == "failed":
        if (outcome or "").startswith("worker_crashed"):
            return "crash", None
        return "failed", None
    cls, reason = V.parse_outcome(outcome or "")
    from neptune_memory.backfill.executor import OTHER_RUN
    if reason.rstrip(".").startswith(OTHER_RUN):
        # The R35 loser: another run's work task reads this source. Starting
        # this one again would only lose again while the winner reads.
        return "other-run", cls
    if cls == V.AUTH:
        return "auth", cls
    if cls in V.REQUEUE_CLASSES:
        return "requeue", cls
    return "config", cls


def progressed(entry: dict, gen: int, covered: Optional[int], manifest: bool,
               role: str) -> bool:
    """Whether attempt ``gen`` increased the source's coverage (F6). A gate
    reads no items, so it never progresses this way."""
    if role != "work":
        return False
    start = ((entry or {}).get("starts") or {}).get(str(gen))
    if not isinstance(start, dict):
        return False
    base = start.get("covered")
    if not isinstance(base, int) or isinstance(base, bool):
        # Stopped before it read its coverage: listing is progress when it
        # left a list of items where there was none (F6 "enumeration is
        # progress").
        return bool(manifest) and not start.get("manifest")
    return isinstance(covered, int) and covered > base


def attempts(entry: dict, gen: int) -> int:
    """Attempts without progress up to ``gen`` (this one included):
    ``verdict.attempts_without_progress`` over ``memory:dispatch_gen``, from
    the newest progressing gen this computer recorded (else the gen before
    the first attempt it saw), without the ``[auth]`` attempts (v3.3 M2)."""
    entry = entry or {}
    gens = [int(g) for g in (entry.get("starts") or {}) if str(g).isdigit()]
    # The first attempt the sweep itself saw stop counts too: an attempt that
    # stopped before the executor recorded its start (worker-loop died, the
    # executor failed at start) must still count, or a task that never gets
    # that far would read "1 attempt" forever and be requeued without end.
    first = entry.get("first")
    if isinstance(first, int) and not isinstance(first, bool) and 1 <= first <= gen:
        gens.append(first)
    base = (min(gens) - 1) if gens else gen - 1
    pg = entry.get("pg")
    pg = pg if isinstance(pg, int) and not isinstance(pg, bool) and pg <= gen else 0
    auth = [g for g in (entry.get("auth") or []) if isinstance(g, int)]
    return V.attempts_without_progress(gen, max(pg, base, 0), auth)


def decide(t: Stopped, entry: Optional[dict], *, covered: Optional[int], manifest: bool,
           home: bool, run_age_s: Optional[float], budget_s: float, consent_ok: bool,
           now: float) -> Decision:
    """The sweep's decision for one stopped task (pure; module docstring)."""
    entry = entry or {}
    if not home:
        return Decision("skip", "not-home")
    k, cls = kind(t.status, t.outcome)
    if run_age_s is None:
        # The run's start time could not be read: the budget cannot be
        # checked, so nothing is started again (fail safe).
        return Decision("person", "no-age", cls)
    if run_age_s > budget_s:
        return Decision("person", "over-budget", cls)
    if k in ("auth", "config", "other-run", "failed"):
        return Decision("person", k, cls)
    if not consent_ok:
        return Decision("person", "consent", cls)
    moved = progressed(entry, t.gen, covered, manifest, t.role)
    if k == "crash":
        if not moved:
            return Decision("person", "crash", cls)
        last = entry.get("crash_at")
        if isinstance(last, (int, float)) and now < last + CRASH_WINDOW_S:
            return Decision("wait", "crash", cls, 0, float(last + CRASH_WINDOW_S), True)
        return Decision("requeue", "crash", cls, 0, None, True)
    if moved:
        return Decision("requeue", "progress", cls, 0, None, True)
    n = attempts(entry, t.gen)
    if not V.requeue(cls, n, process_gone=True):
        return Decision("person", "cap", cls, n)
    at = t.stopped_at + BACKOFF_S * 2 ** max(n - 1, 0)
    if now < at:
        return Decision("wait", "backoff", cls, n, at)
    return Decision("requeue", "backoff", cls, n)


def _hhmm(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%H:%M")


def owner_line(source: str, reason: str, view: dict) -> str:
    """The status line of a source whose stopped step the sweep decided:
    WAITING or HELD. Falls back to the plain reason when a part would not
    pass owner_text_ok (a task outcome is any writer's text)."""
    from neptune_memory.backfill.owner_text import owner_text_ok
    why = (reason or "").rstrip(".")
    if not why or not owner_text_ok(why):
        why = REASON_FALLBACK
    if view.get("state") == "waiting" and view.get("next_epoch") is not None:
        line = WAITING.format(source=source, reason=why, time=_hhmm(view["next_epoch"]))
    else:
        step = STEPS.get(view.get("why") or "", STEPS["config"])
        line = HELD.format(source=source, reason=why,
                           step=step.format(n=view.get("attempts") or V.CAP))
    return line if owner_text_ok(line) else f"{source}: paused, {REASON_FALLBACK}."


# ── the requeue file (host-local) ───────────────────────────────────────────

def ledger_dir(home: Optional[Path] = None) -> Path:
    """``backfill-requeue/`` (the host-wide sweep lock lives here)."""
    from neptune_memory.backfill.notify import data_dir
    return data_dir(home) / "backfill-requeue"


def ledger_path(scope_iri: str, home: Optional[Path] = None) -> Path:
    """``backfill-requeue/<graph-key>/<scope-hex>.json`` (flat with
    no graph); an older flat file of this graph moves with the project's
    status file (``local_status.path`` moves them)."""
    from neptune_memory.backfill import local_status
    local_status.path(scope_iri, home)
    return local_status.legacy_path("backfill-requeue", scope_iri, home)


def read_ledger(scope_iri: str, home: Optional[Path] = None) -> dict:
    """The project's requeue file (``{"v": 1, "tasks": {iri: entry}}``);
    ``{"tasks": {}}`` when absent, unreadable or of the wrong shape."""
    from neptune_memory.backfill.local_status import _read_json
    try:
        doc = _read_json(ledger_path(scope_iri, home))
    except ValueError:
        doc = None
    tasks = (doc or {}).get("tasks")
    return {"v": 1, "tasks": tasks if isinstance(tasks, dict) else {}}


@contextlib.contextmanager
def ledger(scope_iri: str, home: Optional[Path] = None, *, now: Optional[float] = None):
    """Read, yield and write back the project's requeue file under an
    exclusive lock (the executor and the sweep both write it). Entries
    untouched for :data:`KEEP_S` before ``now`` (default: the real clock) are
    dropped on the way out; the sweep passes its own clock (:meth:`Deps.now`),
    so the entries it writes are aged by the same clock that stamped them."""
    from neptune_memory.backfill.local_status import _replace
    from neptune_memory.backfill.notify import private_dir
    p = ledger_path(scope_iri, home)
    private_dir(p.parent)
    lock = p.with_suffix(".lock")
    fd = os.open(str(lock), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        doc = read_ledger(scope_iri, home)
        yield doc
        _prune(doc, time.time() if now is None else now)
        _replace(p, json.dumps(doc, sort_keys=True))
    finally:
        os.close(fd)


def _prune(doc: dict, now: float) -> None:
    tasks = doc.get("tasks") or {}
    for tid in list(tasks):
        e = tasks[tid]
        at = e.get("touched") if isinstance(e, dict) else None
        if not isinstance(at, (int, float)) or now - at > KEEP_S:
            tasks.pop(tid, None)
            continue
        starts = e.get("starts") or {}
        if len(starts) > STARTS_KEPT:
            keep = sorted(starts, key=lambda g: int(g) if str(g).isdigit() else -1)
            e["starts"] = {g: starts[g] for g in keep[-STARTS_KEPT:]}


def record_start(scope_iri: str, task_iri: str, gen: int, *, covered: Optional[int],
                 manifest: bool, home: Optional[Path] = None) -> None:
    """The executor's record of one attempt on this computer: ``covered`` is
    the graph's covered count when the attempt began reading (None before it
    read it), ``manifest`` whether a list of items existed then."""
    with ledger(scope_iri, home) as doc:
        e = doc["tasks"].setdefault(task_iri, {})
        starts = e.setdefault("starts", {})
        cur = starts.get(str(gen)) if isinstance(starts.get(str(gen)), dict) else {}
        if covered is None and "covered" in cur:
            return
        starts[str(gen)] = {"covered": covered, "manifest": bool(manifest or cur.get("manifest")),
                            "at": round(time.time(), 3)}
        e["touched"] = time.time()


#: A waiting decision whose time passed this long ago is stale: no sweep has
#: acted on it (the supervisor is not running), so it is not shown as
#: "starts again on its own" any more and its source reads paused again.
STALE_S = 3 * SWEEP_S

#: A gate in backlog whose work task is done (or superseded) and that nothing
#: has touched for this long (``dcterms:modified``: Submit and Claim both set
#: it) is waiting to be picked up (a gate sat in backlog for ~30 h
#: while status said "reading"). The sweep submits it again; status says so.
GATE_STALE_S = 3 * SWEEP_S
#: Most times the sweep submits one waiting gate again; then it is left (the
#: status line keeps saying it waits to be picked up).
GATE_RESUBMITS = V.CAP


def stale_gates(rows: Iterable[dict], now: float, after_s: float = GATE_STALE_S) -> dict:
    """source key -> ``{"task", "gen", "since", "work", "work_gen"}`` for each
    gate of a run that waits in backlog behind a work task that is done or
    superseded, untouched for more than ``after_s`` (pure).
    ``since`` is the gate's ``dcterms:modified`` (ISO). A gate whose time
    cannot be read is not reported: its age is unknown."""
    by: dict = {}
    for r in rows or []:
        title = r.get("title") or ""
        role, _, key = title[len(V.TITLE_PREFIX):].partition(": ")
        if key and role in ("work", "gate"):
            by.setdefault(key, {})[role] = r
    out = {}
    for key, roles in by.items():
        gate, work = roles.get("gate"), roles.get("work")
        if gate is None or work is None:
            continue
        if (gate.get("status") or "")[len(_V):] != "backlog" \
                or (work.get("status") or "")[len(_V):] not in ("done", "superseded"):
            continue
        at = _epoch(gate.get("modified"))
        if at is None or now - at <= after_s:
            continue
        out[key] = {"task": gate.get("id") or "", "gen": _int(gate.get("gen")) or 0,
                    "since": _iso(at), "work": work.get("id") or "",
                    "work_gen": _int(work.get("gen")) or 0}
    return out


def view(ledger_doc: dict, rows: Iterable[dict], *, now: Optional[float] = None) -> dict:
    """source key -> the requeue state ``status``/``settle`` show, for the
    run's task rows (``settle.RUN_TASKS``): ``state`` ``waiting`` (a decision
    to start it again at ``next_at``), ``needs a person`` (left for a person,
    ``why``) or ``started again`` (a task the sweep started again and that is
    now waiting or running), plus ``task``, ``count`` (automatic restarts so
    far), ``class``, ``next_at`` (ISO) and ``why``. A decision applies only to
    the stop it was made for (the task's status, gen and outcome)."""
    tasks = (ledger_doc or {}).get("tasks") or {}
    out: dict = {}
    for r in sorted(rows or [], key=lambda r: 0 if (r.get("title") or "").startswith(
            V.TITLE_PREFIX + "work") else 1):
        title = r.get("title") or ""
        _role, _, key = title[len(V.TITLE_PREFIX):].partition(": ")
        tid = r.get("id") or ""
        e = tasks.get(tid)
        if not key or key in out or not isinstance(e, dict):
            continue
        st = (r.get("status") or "")[len(_V):]
        d = e.get("decided") if isinstance(e.get("decided"), dict) else {}
        cls, reason = V.parse_outcome(r.get("outcome") or "")
        if st == "failed" and cls is None:
            from neptune_memory.backfill.settle import STEP_FAILED
            reason = STEP_FAILED
        base = {"task": tid, "count": int(e.get("requeues") or 0),
                "class": d.get("cls"), "why": d.get("why"), "reason": reason.rstrip(".")}
        if st in ("blocked", "failed"):
            if not _matches(d, st, r):
                continue
            if d.get("action") == "wait":
                nxt = d.get("next_at")
                clock = time.time() if now is None else now
                if not isinstance(nxt, (int, float)) or clock > nxt + STALE_S:
                    continue  # nothing acted on it: shown paused, not waiting
                out[key] = dict(base, state="waiting", next_epoch=nxt,
                                next_at=_iso(nxt))
            elif d.get("action") == "person":
                out[key] = dict(base, state="needs a person", next_at=None,
                                attempts=d.get("count"))
        elif st in ("backlog", "active") and base["count"] and d.get("action") == "requeue":
            out[key] = dict(base, state="started again", next_at=None,
                            last_at=_iso(d.get("at")) if d.get("at") else None)
    return out


def _matches(d: dict, status: str, row: dict) -> bool:
    if not d or d.get("status") != status or d.get("outcome") != (row.get("outcome") or ""):
        return False
    # The decision stored the gen as an int (``_int``); the row's is coerced
    # the same way.
    gen = _int(row.get("gen"))
    return gen is None or d.get("gen") == gen


def _iso(epoch) -> Optional[str]:
    try:
        return datetime.fromtimestamp(float(epoch), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def waiting_ids(v: dict) -> frozenset:
    """Task ids a view says start again on their own (they keep a run open)."""
    return frozenset(x["task"] for x in (v or {}).values() if x.get("state") == "waiting")


def held_ids(v: dict) -> frozenset:
    """Task ids a view says wait for a person (they settle their source)."""
    return frozenset(x["task"] for x in (v or {}).values() if x.get("state") == "needs a person")


# ── the sweep ───────────────────────────────────────────────────────────────

def _task_state_query() -> str:
    """A task's state, attempt and outcome, read again just before it is
    moved (one bounded read by id)."""
    from neptune_memory.vocab import MEMORY_DISPATCH_GEN, MEMORY_STATUS, MEMORY_TASK
    return (f"MATCH (t:`{MEMORY_TASK}` {{id: $tid}}) "
            f"OPTIONAL MATCH (t)-[:`{MEMORY_STATUS}`]->(s) "
            f"RETURN s.id AS status, t.`{MEMORY_DISPATCH_GEN}` AS gen, "
            f"t.`http://aws.amazon.com/neptune/memory/vocab#outcome` AS outcome LIMIT 1")


class Deps:
    """Every graph, host and clock touch of the sweep; tests override them."""

    def projects(self) -> list:
        """Scope ids (``scope/S-<hex>``) with a local status or requeue file
        touched within :data:`KEEP_S` (R37 F11 anchor)."""
        from neptune_memory.backfill import local_status
        from neptune_memory.backfill.notify import data_dir, graph_dir, graph_key
        now, out = time.time(), []
        # This graph's files only: an older flat file of this
        # graph is moved into its directory first; one of another graph stays.
        dirs = [data_dir() / sub for sub in ("backfill-status", "backfill-requeue")]
        try:
            key = graph_key()
        except ValueError as exc:
            # No safe directory name for this graph (a misconfigured graph id
            # or endpoint): sweep nothing rather than another graph's files.
            print(f"[bf2-requeue] no local files swept: {exc}", file=sys.stderr)
            return []
        if key:
            mine = (os.environ.get("NEPTUNE_GRAPH_ID") or "").strip()
            for sid in self._recent(dirs, now):
                # Only a flat project bound to this graph: an unbound one (from
                # an older version) is left for an owner's verb to take, not claimed
                # by whichever supervisor's tick comes first. Its files move
                # here; one that could not move is still this graph's
                # (local_status.legacy_path).
                doc = local_status._read_json(dirs[0] / f"{sid.rsplit('-', 1)[-1]}.json")
                if not doc or doc.get("graph_id") != mine:
                    continue
                try:
                    left = [p for p in (local_status.path(sid), ledger_path(sid))
                            if p.parent in dirs and os.path.lexists(p)]
                except (OSError, ValueError):
                    left = []
                if left:
                    out.append(sid)
            # This graph's older endpoint-named
            # directory; as the flat rule, only a project whose
            # status file there is bound to this graph. path() moves it; one
            # that could not move is still listed.
            from neptune_memory.backfill.notify import alias_key
            alias = alias_key()
            if alias:
                old = [data_dir() / sub / alias for sub in ("backfill-status", "backfill-requeue")]
                for sid in self._recent([d for d in old if not os.path.islink(d)], now):
                    doc = local_status._read_json(old[0] / f"{sid.rsplit('-', 1)[-1]}.json")
                    if not doc or doc.get("graph_id") != mine or sid in out:
                        continue
                    try:
                        left = [p for p in (local_status.path(sid), ledger_path(sid))
                                if p.parent in old and os.path.lexists(p)]
                    except (OSError, ValueError):
                        left = []
                    if left:
                        out.append(sid)
            dirs = [graph_dir(sub) for sub in ("backfill-status", "backfill-requeue")]
        for sid in self._recent(dirs, now):
            if sid not in out:
                out.append(sid)
        return out

    @staticmethod
    def _recent(dirs, now: float) -> list:
        """Scope ids of the ``<hex>.json`` files in ``dirs`` touched within KEEP_S."""
        out = []
        for d in dirs:
            try:
                names = os.listdir(d)
            except OSError:
                continue
            for n in names:
                stem, ext = os.path.splitext(n)
                if ext != ".json" or not all(c in "0123456789abcdef" for c in stem) \
                        or len(stem) not in (8, 12):
                    continue
                try:
                    if now - os.lstat(d / n).st_mtime > KEEP_S:
                        continue
                except OSError:
                    continue
                sid = f"scope/S-{stem}"
                if sid not in out:
                    out.append(sid)
        return out

    def allowed(self, sid: str) -> tuple:
        """``local_status.sweep_allows`` over the project's status file."""
        from neptune_memory.backfill import local_status
        try:
            doc = local_status.read(sid)
        except (OSError, ValueError):
            doc = None
        return local_status.sweep_allows(doc)

    def resolve(self, node_id: str) -> str:
        from neptune_memory.graph import _resolve_id
        return _resolve_id(node_id)

    def read(self, cypher: str, params: dict) -> list:
        from neptune_memory.backfill.write_shapes import graph_read
        return graph_read(cypher, params)

    def newest_run(self, scope_iri: str) -> Optional[dict]:
        from neptune_memory.backfill import runs, settle
        return runs.newest(scope_iri, reported=settle.reported_key(scope_iri))

    def registry(self, scope_iri: str):
        from neptune_memory.backfill import registry
        return registry.read(scope_iri)

    def evidence(self, scope_iri: str, reg) -> dict:
        from neptune_memory.backfill import status
        return status.Deps().evidence(scope_iri, reg)

    def manifest_host(self, run_scope: str, source_key: str) -> Optional[str]:
        from neptune_memory.backfill import coverage, nm_lines, records as R
        rows = self.read(coverage.RECORD,
                         {"nid": self.resolve(R.manifest_id(run_scope, source_key))}) or []
        line = nm_lines.parse(rows[0].get("description")) if rows else None
        if not line or getattr(line, "kind", None) != "nm-manifest":
            return None
        host = line.fields.get("host")
        return host if isinstance(host, str) and host else None

    def host(self) -> str:
        from neptune_memory.backfill.executor import host_id
        return host_id()

    def consent(self, scope_iri: str) -> tuple:
        from neptune_memory.backfill import answers
        return answers.consent(scope_iri)

    def budget_s(self) -> float:
        from neptune_memory.backfill import status
        return float(status.budget_s(os.environ))

    def task_state(self, tid: str) -> tuple:
        rows = self.read(_task_state_query(), {"tid": tid}) or []
        if not rows:
            return None, None, None
        st = rows[0].get("status") or ""
        return st[len(_V):] if st.startswith(_V) else st, rows[0].get("gen"), \
            rows[0].get("outcome") or ""

    def task_update(self, tid: str, status: str, outcome: str) -> dict:
        from neptune_memory import server
        return json.loads(server.TaskUpdate(tid, status=status, outcome=outcome))

    def submit(self, tid: str) -> dict:
        from neptune_memory import server
        return json.loads(server.Submit(tid))

    def queued(self, tid: str, gen: int) -> bool:
        """Whether this computer's dispatch queue holds the task at attempt
        ``gen`` or later (a pending or active file; local files only). The
        supervisor claims such a task once a worker is free."""
        from neptune_memory import dispatch
        gens = [g for iri, g, _n in dispatch.list_pending_entries() if iri == tid]
        gens += [g for _iri, g, _n in dispatch.list_active_entries(tid)]
        return any(g >= gen for g in gens)

    def settle(self, scope_iri: str, run: dict) -> None:
        from neptune_memory.backfill import settle
        settle.settle(scope_iri, run_scope=run.get("id"), run_key=run.get("key"))

    def ledger(self, scope_iri: str):
        return ledger(scope_iri, now=self.now())

    def read_ledger(self, scope_iri: str) -> dict:
        return read_ledger(scope_iri)

    def now(self) -> float:
        return time.time()

    def log(self, line: str) -> None:
        print(f"[bf2-requeue] {line}", file=sys.stderr)


def _epoch(text) -> Optional[float]:
    try:
        d = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


def _int(v) -> Optional[int]:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and v.isdigit():
        return int(v)
    return None


def _stopped(rows: list) -> dict:
    """source key -> (role of the stopped task or None, rows of the source).
    A source is moving, so nothing of it is stopped, while a task of it runs,
    its work task waits in backlog, or its gate waits in backlog behind a work
    task that is done (a gate in backlog behind a stopped work task is not
    moving: it waits on that task)."""
    by: dict = {}
    for r in rows:
        title = r.get("title") or ""
        role, _, key = title[len(V.TITLE_PREFIX):].partition(": ")
        if key:
            by.setdefault(key, {})[role] = r
    out = {}
    for key, roles in by.items():
        states = {role: (r.get("status") or "")[len(_V):] for role, r in roles.items()}
        work = states.get("work")
        if "active" in states.values() or work == "backlog" \
                or (states.get("gate") == "backlog" and work in (None, "done", "superseded")):
            out[key] = (None, roles)
            continue
        pick = next((role for role in ("work", "gate")
                     if states.get(role) in ("blocked", "failed")), None)
        out[key] = (pick, roles)
    return out


@dataclass
class SweepResult:
    requeued: list = field(default_factory=list)
    waiting: list = field(default_factory=list)
    held: list = field(default_factory=list)


def sweep_project(scope_id: str, d: Deps) -> SweepResult:
    """One project's sweep (module docstring). Returns what it did."""
    from neptune_memory.backfill import settle as ST
    res = SweepResult()
    scope = d.resolve(scope_id)
    run = d.newest_run(scope)
    if not run or not run.get("id") or run.get("revoked"):
        return res
    rows = d.read(ST.RUN_TASKS, {"run": run["id"]}) or []
    if not rows or len(rows) > ST.TASK_LIMIT:
        return res
    submitted = _finish_submits(d, rows)
    picks = {k: v for k, v in _stopped(rows).items() if v[0] is not None}
    now = d.now()
    # Gates waiting in backlog behind a finished work task with nothing
    # queued for them; the ones _finish_submits just submitted
    # are not submitted twice.
    stale = {k: g for k, g in stale_gates(rows, now).items() if g["task"] not in submitted}
    if not picks and not stale:
        return res
    age = None
    started = _epoch(run.get("started"))
    if started is not None:
        age = now - started
    budget = d.budget_s()
    consent_ok, _cause = d.consent(scope)
    me = d.host()
    reg = evidence = None
    changed = False
    # Decide from a snapshot of the requeue file, with no lock held during the
    # graph calls: the executor writes its attempt starts to the same file,
    # and a coverage read can take minutes. The sweep's own keys are merged
    # back under a brief lock at the end (decided, pg, auth, requeues,
    # crash_at, touched; never ``starts``, which is the executor's).
    doc = d.read_ledger(scope)
    updates: dict = {}
    drop: set = set()
    for key, (role, roles) in sorted(picks.items()):
        r = roles[role]
        gen = _int(r.get("gen"))
        if gen is None or gen < 1:
            d.log(f"{key}: task {r.get('id')} has no attempt number; left alone")
            continue
        st = (r.get("status") or "")[len(_V):]
        outcome = r.get("outcome") or ""
        t_id = r.get("id") or ""
        entry = dict(doc["tasks"].get(t_id) or {})
        prev = entry.get("decided") if isinstance(entry.get("decided"), dict) else {}
        same = prev.get("gen") == gen and prev.get("status") == st \
            and prev.get("outcome") == outcome
        # When it stopped: the task's dcterms:modified, else the time this
        # sweep first saw the stop, kept with the decision so the backoff does
        # not move with every sweep.
        stopped_at = _epoch(r.get("modified"))
        if stopped_at is None:
            kept = prev.get("stopped_at") if same else None
            stopped_at = float(kept) if isinstance(kept, (int, float)) else now
        t = Stopped(t_id, role, key, st, outcome, gen, stopped_at)
        if same and prev.get("action") == "person":
            continue  # already left for a person: nothing changes until they act
        host = d.manifest_host(run["id"], key)
        home = (host == me) if host else (str(gen) in (entry.get("starts") or {}))
        covered, manifest = None, host is not None
        k, _cls = kind(st, t.outcome)
        if home and k in ("requeue", "crash") and role == "work":
            if same and prev.get("action") == "wait" and "covered" in prev:
                # The same stop as the last sweep: nothing has run since, so
                # its coverage read stands (one read per stop, not per sweep).
                covered, manifest = prev.get("covered"), bool(prev.get("manifest"))
            else:
                if evidence is None:
                    reg = d.registry(scope)
                    evidence = d.evidence(scope, reg) or {}
                ev = evidence.get(key)
                covered = len(getattr(ev, "covered", None) or ()) if ev is not None else None
                manifest = manifest or getattr(ev, "manifest", None) is not None
        dec = decide(t, entry, covered=covered, manifest=manifest, home=home,
                     run_age_s=age, budget_s=budget, consent_ok=consent_ok, now=now)
        if dec.action == "skip":
            d.log(f"{key}: task {t.id} belongs to another computer (host {host}); "
                  f"left alone")
            if not entry.get("starts") and t.id in doc["tasks"]:
                drop.add(t.id)
            continue
        upd = {"touched": now}
        old_first = entry.get("first")
        upd["first"] = min(old_first, gen) if isinstance(old_first, int) \
            and not isinstance(old_first, bool) and old_first >= 1 else gen
        if k == "auth":
            upd["auth"] = sorted(set((entry.get("auth") or []) + [gen]))[-STARTS_KEPT:]
        record = {"gen": gen, "status": st, "outcome": t.outcome, "action": dec.action,
                  "why": dec.why, "cls": dec.cls, "count": dec.count, "at": now,
                  "next_at": dec.next_at, "covered": covered, "manifest": manifest,
                  "stopped_at": t.stopped_at}
        if dec.progressed:
            upd["pg"] = max(int(entry.get("pg") or 0), gen)
        if dec.action == "wait":
            if not (same and prev.get("action") == "wait"):
                d.log(f"{key}: {st} task {t.id} attempt {gen} [{dec.cls or k}] "
                      f"{dec.why}; starts again at {_iso(dec.next_at)} "
                      f"(attempts without progress {dec.count}, covered {covered})")
            upd["decided"] = record
            updates[t.id] = upd
            res.waiting.append(key)
            continue
        if dec.action == "person":
            d.log(f"{key}: {st} task {t.id} attempt {gen} [{dec.cls or k}] left for a "
                  f"person: {dec.why} (attempts without progress {dec.count}, "
                  f"covered {covered})")
            upd["decided"] = record
            updates[t.id] = upd
            res.held.append(key)
            changed = True
            continue
        if _apply(d, t, roles, dec, now):
            upd["decided"] = record
            upd["requeues"] = int(entry.get("requeues") or 0) + 1
            if dec.why == "crash":
                upd["crash_at"] = now
            updates[t.id] = upd
            res.requeued.append(key)
            changed = True
        # Not moved (the task changed since it was read, or TaskUpdate
        # refused): no decision is kept; the next sweep reads it again.
    # The same R36 budget and R32 go-ahead rules as a requeue (``decide``).
    if age is None:
        unfit = "no-age"
    elif age > budget:
        unfit = "over-budget"
    elif not consent_ok:
        unfit = "consent"
    else:
        unfit = None
    for key, g in sorted(stale.items()):
        upd, sent = _resubmit_gate(d, run, key, g, doc, unfit=unfit, me=me, now=now)
        if upd:
            updates.setdefault(g["task"], {}).update(upd)
        if sent:
            res.requeued.append(key)
    if updates or drop:
        with d.ledger(scope) as cur:
            for tid in drop:
                cur["tasks"].pop(tid, None)
            for tid, upd in updates.items():
                cur["tasks"].setdefault(tid, {}).update(upd)
    if changed:
        try:
            d.settle(scope, run)
        except Exception as exc:  # noqa: BLE001 — a failed settle never undoes a requeue
            d.log(f"settle after the sweep failed: {type(exc).__name__}")
    return res


_NOTE_ATTEMPT = re.compile(r"\A" + re.escape(REQUEUED_PREFIX) + r"attempt (\d+)\b")


def _finish_submits(d: Deps, rows: list) -> set:
    """Submit a task this sweep (or an earlier one) set back to backlog but
    did not submit: its Submit failed, or the sweep was stopped between the
    two calls. Such a task is in backlog with the
    requeue note and still at the attempt the note names (only Submit raises
    ``memory:dispatch_gen``); it would otherwise read as moving forever.
    Returns the ids it tried to submit (the stale-gate pass skips them)."""
    tried: set = set()
    for r in rows:
        if (r.get("status") or "")[len(_V):] != "backlog":
            continue
        m = _NOTE_ATTEMPT.match(r.get("outcome") or "")
        if not m or _int(r.get("gen")) != int(m.group(1)):
            continue
        tried.add(r.get("id") or "")
        sub = d.submit(r.get("id") or "")
        if isinstance(sub, dict) and sub.get("error"):
            d.log(f"task {r.get('id')} is still waiting to be submitted: "
                  f"{str(sub.get('error'))[:200]}")
        else:
            d.log(f"submitted task {r.get('id')}, set back earlier without a submit")
    return tried


def _resubmit_gate(d: Deps, run: dict, key: str, g: dict, doc: dict, *,
                   unfit: Optional[str], me: str, now: float) -> tuple:
    """Submit again a gate that waits in backlog behind its finished work
    task with nothing queued for it on this computer. Returns
    (the sweep's keys for the gate's requeue-file entry or None, submitted).

    Only on the source's home computer (R19 F11), inside the run budget with
    a current go-ahead (R36, R32; ``unfit`` names the rule that fails), at
    most :data:`GATE_RESUBMITS` times per gate, and only after the task is
    read again and is still in backlog at the same attempt. The Submit is the
    typed tool, so a second Submit from elsewhere only makes a newer attempt
    that the supervisor claims instead (R35; Claim checks the gate's
    dependencies)."""
    tid = g["task"]
    entry = doc["tasks"].get(tid) if isinstance(doc["tasks"].get(tid), dict) else {}
    host = d.manifest_host(run["id"], key)
    work_entry = doc["tasks"].get(g["work"]) or {}
    home = (host == me) if host else \
        (str(g["work_gen"]) in ((work_entry.get("starts") if isinstance(work_entry, dict)
                                 else None) or {}))
    if not home:
        return None, False
    if unfit is not None:
        if entry.get("gate_left") != [g["gen"], unfit]:
            d.log(f"{key}: gate task {tid} waits in backlog since {g['since']}; not submitted "
                  f"again: {unfit}")
            return {"gate_left": [g["gen"], unfit], "touched": now}, False
        return None, False
    n = _int(entry.get("gate_resubmits")) or 0
    if n >= GATE_RESUBMITS:
        if entry.get("gate_left") != [g["gen"], "cap"]:
            d.log(f"{key}: gate task {tid} waits in backlog since {g['since']}; submitted "
                  f"again {n} times, so it is left for a person (settle --retry or step)")
            return {"gate_left": [g["gen"], "cap"], "touched": now}, False
        return None, False
    if d.queued(tid, g["gen"]):
        return None, False  # queued here: the supervisor claims it once a worker is free
    status, gen, _outcome = d.task_state(tid)
    if status != "backlog" or (_int(gen) or 0) != g["gen"]:
        d.log(f"{key}: gate task {tid} changed since it was read; left alone")
        return None, False
    sub = d.submit(tid)
    if isinstance(sub, dict) and sub.get("error"):
        d.log(f"{key}: gate task {tid} waits in backlog since {g['since']}; submit refused: "
              f"{str(sub.get('error'))[:200]}")
        return None, False
    d.log(f"{key}: submitted gate task {tid} again: it waited in backlog since {g['since']} "
          f"behind its finished work task with nothing queued ({n + 1} of {GATE_RESUBMITS})")
    return {"gate_resubmits": n + 1, "gate_at": now, "touched": now}, True


def _apply(d: Deps, t: Stopped, roles: dict, dec: Decision, now: float) -> bool:
    """TaskUpdate(backlog) + Submit, the work task first and its gate after it
    when the gate stopped too. Re-reads the task first: a task someone else
    moved since the sweep's read is left alone (no double run)."""
    status, gen, outcome = d.task_state(t.id)
    if status != t.status or _int(gen) != t.gen or (outcome or "") != t.outcome:
        d.log(f"{t.source}: task {t.id} changed since it was read; left alone")
        return False
    note = (f"{REQUEUED_PREFIX}attempt {t.gen} stopped [{dec.cls or 'crash'}] "
            f"({dec.why}) at {_iso(t.stopped_at)}; started again at {_iso(now)}")
    reply = d.task_update(t.id, "backlog", note[:V_OUTCOME_MAX])
    if isinstance(reply, dict) and reply.get("error"):
        d.log(f"{t.source}: task {t.id} could not be set back: "
              f"{str(reply.get('error'))[:200]}")
        return False
    sub = d.submit(t.id)
    if isinstance(sub, dict) and sub.get("error"):
        # Left in backlog without a queued attempt: the next sweep submits it
        # (``_finish_submits``, from the note and the unchanged gen).
        d.log(f"{t.source}: task {t.id} set back but not submitted yet: "
              f"{str(sub.get('error'))[:200]}")
    d.log(f"{t.source}: requeued {t.role} task {t.id} after attempt {t.gen} "
          f"[{dec.cls or 'crash'}] ({dec.why}); attempts without progress {dec.count}")
    gate = roles.get("gate")
    if t.role == "work" and gate is not None \
            and (gate.get("status") or "")[len(_V):] in ("blocked", "failed"):
        # Re-read like the work task: a gate moved
        # since the read (settle --retry) is left alone.
        g_status, g_gen, _g_out = d.task_state(gate["id"])
        if g_status not in ("blocked", "failed") or _int(g_gen) != _int(gate.get("gen")):
            d.log(f"{t.source}: gate task {gate['id']} changed since it was read; left alone")
            return True
        g_reply = d.task_update(gate["id"], "backlog",
                                f"{REQUEUED_PREFIX}attempt {_int(gate.get('gen')) or 0} "
                                f"with its reading step")
        if not (isinstance(g_reply, dict) and g_reply.get("error")):
            d.submit(gate["id"])
            d.log(f"{t.source}: requeued gate task {gate['id']} with its work task")
    return True


#: Longest outcome the sweep writes (the executor's bound, design §4.6).
V_OUTCOME_MAX = 512


def sweep(d: Deps = None) -> list:
    """Every anchored project of this computer, one at a time; a project
    whose sweep fails is logged and the others still run."""
    d = d or Deps()
    done = []
    for sid in d.projects():
        # A project paused, or bound to another operator dir or graph, is not
        # this sweep's to resume. Called directly: a Deps
        # without allowed() fails loudly instead of sweeping every project.
        ok, why = d.allowed(sid)
        if not ok:
            d.log(f"{sid}: not swept: {why}")
            continue
        try:
            done.append((sid, sweep_project(sid, d)))
        except Exception as exc:  # noqa: BLE001 — one project never stops the sweep
            d.log(f"{sid}: sweep failed: {type(exc).__name__}: {str(exc)[:200]}")
    return done


def main(argv=None) -> int:
    """``neptune-memory-backfill settle --sweep`` (host-wide; no ``--scope``).
    Exits 0 also when another sweep holds the lock; exits 3 and sweeps
    nothing while the running worker-supervisor is too old to run backfill
    tasks."""
    from neptune_memory.backfill import cli
    from neptune_memory.backfill.notify import private_dir
    cli.fill_env(os.environ)
    if not os.environ.get("NEPTUNE_GRAPH_ID"):
        print("[bf2-requeue] no graph id on this computer; nothing swept", file=sys.stderr)
        return cli.OK
    d = ledger_dir()
    try:
        private_dir(d)
        fd = os.open(str(d / "sweep.lock"), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        print(f"[bf2-requeue] sweep lock not taken: {type(exc).__name__}", file=sys.stderr)
        return cli.ERROR
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("[bf2-requeue] another sweep is running; nothing done", file=sys.stderr)
            return cli.OK
        if _sweep_refused():
            return cli.NEEDS_PERSON  # step's exit for an older supervisor
        # The sweep's writes go out under its own Session, never none and
        # never a session file that happens to sit in the supervisor's cwd.
        # Without one, a write would commit without its
        # Interaction, so the sweep does nothing (fail closed).
        try:
            sid = sweep_session()
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"[bf2-requeue] sweep session not set: {type(exc).__name__}: "
                  f"{str(exc)[:200]}; nothing swept", file=sys.stderr)
            return cli.ERROR
        from neptune_memory import graph
        graph.pin_session_id(sid)
        sweep()
        return cli.OK
    finally:
        os.close(fd)


def _sweep_refused() -> bool:
    """True, with the operator line, when the sweep must requeue nothing
    because the running worker-supervisor is too old (a sweep
    that outlived a supervisor restart from an older checkout, or one run by
    hand beside it). Checked once, before any write and before the sweep's
    Session is minted, so no task is set back to backlog without a Submit.
    An older supervisor's worker-loop would run a requeued task as an
    assistant prompt."""
    from neptune_memory.dispatch import running_supervisor_too_old_for_backfill_v2
    if not running_supervisor_too_old_for_backfill_v2():
        return False
    print("[bf2-requeue] the running worker-supervisor does not advertise backfill v2 "
          "(supervisor.meta has no backfill_v2); restart it from this checkout; "
          "nothing swept", file=sys.stderr)
    return True


#: The sweep's run directory under this graph's dispatch root
#: (``<dispatch root>/bf2-sweep/neptune-memory-state/session-id``). The supervisor and worker-loop carry no session ( 3),
#: but the sweep makes typed writes (TaskUpdate, Submit, the status record's
#: ResourceUpdate), and a versioned write with no session commits its swap
#: without its Interaction and then reports its own version as a concurrent
#: update. So the sweep has a Session of its own, one per computer and graph.
SWEEP_RUN_DIR = "bf2-sweep"


def sweep_session() -> str:
    """This computer's sweep Session for this graph (short id ``s-<hex>``).

    Read from the sweep's run directory; the first sweep mints it
    (``session_identity.mint_session_id``) and writes it through the one
    writer (``write_session_file``: dir 0700, file 0600, never through a
    symlink), then reads it back the way every reader does. The caller holds
    ``sweep.lock``, so two sweeps never mint at once. Raises OSError when the
    directory is unsafe or unwritable, RuntimeError without a graph id."""
    from neptune_memory import session_identity as SI
    from neptune_memory.backfill.notify import private_dir
    from neptune_memory.dispatch import _dispatch_root
    run_dir = private_dir(_dispatch_root() / SWEEP_RUN_DIR)  # refuses a symlinked dir
    sid = SI.read_session_id(run_dir)
    if sid is not None:
        return sid
    new = SI.mint_session_id()
    SI.write_session_file(run_dir, new)
    sid = SI.read_session_id(run_dir)
    if sid is None:
        raise OSError(f"the sweep session file in {run_dir} cannot be read back")
    print(f"[bf2-requeue] sweep session {SI.to_iri(sid)} created in {run_dir}", file=sys.stderr)
    return sid
