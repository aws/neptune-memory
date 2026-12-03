# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 ``status``: the single done predicate, read-only (design R9, R36, R40).

``status --scope S [--json] [--coverage]``. ``status`` is the read verb of's
split: it reads the graph and writes only the local status file; the status
*record* in the graph is written by the write verb (settle).

A source is **done** iff its newest contiguous manifest is listing-exhausted,
every manifest unit (lookback units included) is covered, the watermark sits
at the end of the contiguous covered prefix (``core.advance_target``), and
none of the gating counters (:data:`GATING`) is above zero. A source that is
not done reads "<k> of <n> items read." while it is only unfinished (units not
read yet, ``uncovered``), and "...; some need a repair." (state ``needs
repair``) only when a :data:`REPAIR` counter is above zero. A row
lists at most :data:`MISSING_SHOWN` missing unit keys; ``missing_count`` is the
full number. Coverage is the
only input: a work task marked done by hand without coverage stays
``incomplete`` (row 6 (a)). A seed watermark is not coverage;
depth counters never gate. A source with no manifest yet is ``not started``.

A source whose newest run has a stopped task that the requeue sweep starts
again on its own (``requeue``) reads "<reason>; it starts again on its
own at about <time> UTC." (state ``waiting``, verdict ``incomplete``), and one
the sweep left for a person reads "paused, <reason>; <what to do>."; every row
the sweep touched carries ``requeue`` in ``--json``.

A source whose newest run has a blocked task (any class) the sweep has not
decided on, and is not done, reads "paused, <reason>." (state ``blocked``);
``--json`` names the task in ``blocked_task`` and the retry in ``next``, and
stderr repeats both for the operator (owner lines carry no ids,
The run-3 status said "0 of 251 items read." while nothing could
run). A failed task pauses its source the same way, and the work task is named
rather than the gate blocked on it; the row adds ``blocked_status`` and
``blocked_outcome``.

A source whose newest run was stopped by hand (``revoke-run``) and that has no newer list of items reads "its last run was
stopped by hand; the next step starts a new one." (state ``revoked``, verdict
``incomplete``: not running, not paused); ``--json`` carries who stopped it,
when and why in ``revoked``. The stopped run's list of items is not the
source's list any more: coverage skips it (``runs.revoked_ids``). How far the
stopped run got is still shown: "...stopped by hand after
<k> of <n> items were read; ...", with the counts under ``revoked`` in
``--json`` and in the row while the source has no newer list.

A source whose items are all read but whose final check (the gate) waits in
backlog untouched past ``requeue.GATE_STALE_S`` reads "<k> of <n> items read;
the final check has been waiting to be picked up since <time> UTC." (state
``gate waiting``, verdict ``incomplete``; ``gate_waiting`` in ``--json``: run 3's gate sat in backlog ~30 h while this said
"reading"). The requeue sweep submits such a gate again on its home computer.

The **project** is ``blocked`` when no source is switched on, when a
registration is malformed, or when an enabled registration is still in the
old format (``needs-migration``, R41); ``done`` when every enabled source is
done; otherwise ``incomplete``. A run older than its budget (default 7 days,
R36) blocks every unfinished source and notifies once.

Exit: 0 done, 3 not done (incomplete or blocked), 4 paused on sign-in, 1 error.

A running worker-supervisor whose ``supervisor.meta`` does not advertise
``backfill_v2`` (an older checkout) claims queued backfill tasks with its own
code, which no newer check can reach, and its worker-loop hands them to an
assistant. When it holds tasks of the newest run (active, or queued on this
computer), status prints ``step.WORKER_TOO_OLD`` and
:data:`WORKER_TOO_OLD_TASKS` with their count first and exits 3, even for a
project that reads done; ``--json`` adds ``worker_too_old``.

``--diagnose`` (R27): one plain cause line per source that waits
for a person (``diagnose``), the counts and each one's retry command; exit 3
when any cause line is printed. ``--retry <adapter>:<root_id> | T-<hex>`` (C15)
checks the form before any graph read, then ``settle`` writes on the shell's
session, or, with no session file in the current directory, on the project's
assistant session whose run directory is on this computer.
``--diagnose`` also names a project with no armed daily sync job
(``sync-not-armed``) and a tv8 daily job still enabled on this computer
(``legacy-run-on-v2-pin``), read from KiroCrew's job store (``sync_job``,
R43); off a KiroCrew computer neither line is printed. ``--sync-job`` prints
``sync_job=<id|none|unknown>`` for the enable-sync SOP; it reads nothing
from the graph beyond the project lookup every verb makes.
``--json``, ``--diagnose``, ``--retry`` and ``--sync-job`` exclude each other.

**Fast first, coverage only when it can change the verdict** (status-slowness §4; the full check took 850-1,300 s on valkey-github and the
verb printed nothing before it). The run line, then each source's line and
fix command, are printed and flushed from a few reads (:meth:`Deps.progress`:
the newest run's list by id, the items read so far). The coverage check
(:func:`coverage_plan`) runs only for a source whose work task is done in a
run not yet settled; a running or queued step reads "<k> of <n> items read
(not yet checked)." and never done, a blocked or failed one keeps its paused
line, a settled run shows the verdict its status record holds
(:func:`from_record`), and a last line says the check was skipped
(:data:`NOT_CHECKED_LINE`). ``--coverage`` (alias ``--deep``) forces it. The
check is batched (``coverage.chain_complete_batch``) and prints
``coverage.Progress`` lines on stderr. Stderr lists every step of the run
first (:func:`task_lines`).

Evidence: the per-source manifest, covered set and counters are read from the
pass, construal and manifest records the writer creates, by
``coverage.read_evidence`` (:meth:`Deps.evidence`). A source with no
manifest yet reads ``not started``.

**Time estimate** (the total backfill estimate is shown before the run
starts, so the owner knows when to expect it). A source's
list of items is made by its work task right after ``step`` hands the run off,
and written before its first item is read. From then on, every source that is
reading has one more line, ``<key>: <n> items, ~1h43m of reading if nothing
stops it, at 24.7 s per item (code, measured)`` (``<k> of <n> items left`` once
some are read), and the project a ``Total:`` line: the longest source when the
sources are read side by side (at most the worker count at once), their sum
one after another, and the worker count's packing when there are more sources
than workers. Each source is read by one worker, one item at a time (R6, R35),
which the total line says. The estimate is reading time only: making the list
of items, the final check (the gate) and any stop (a sign-in, a sleep, the
24 h cap on one work task) are not in it, and every line says "if nothing
stops it"; the total line names what it leaves out. The rate is the family's
rate learned on this computer (``local_status.read_rates``), else the measured
seed :data:`SEED_RATE_S`; a family with neither uses the code rate and says
"unmeasured", and the total says some sources have no measured rate yet. A
source over 24 h says that one reading step stops after 24 hours and starts
again on its own from where it stopped, for up to 7 days (the worker-loop wall
cap, ``verdict.WALL_CAP_S``, then the requeue sweep; named on stderr);
over 7 days it says the run will be stopped before it finishes (a run older than
its budget blocks every unfinished source, above). The total says the same
when its wall clock passes 24 h although no single source does. Owner lines
carry no requirement numbers (``owner_text_ok`` rejects ``R36``); stderr
names R36 for the operator.
``--json`` carries the same under ``estimate``. These lines are printed by the
verb only: ``evaluate`` (and so the status record ``settle`` writes) is
unchanged.

@module neptune_memory.backfill.status
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from neptune_memory.backfill import cli, core, local_status, notify, registry
from neptune_memory.vocab import (DCTERMS_CREATED, DCTERMS_IS_PART_OF, DCTERMS_TITLE,
                                  MEMORY_CONTEXT_SCOPE, MEMORY_DISPATCH_GEN, MEMORY_DISPATCHED_BY,
                                  MEMORY_OUTCOME, MEMORY_PROCEDURE, MEMORY_PROJECT_KEY,
                                  MEMORY_STATUS, MEMORY_TASK, RDFS_LABEL)

#: Counters that keep a source from done (R9).
GATING = ("malformed", "uncovered", "unembedded", "shrink_refused_unresolved",
          "clobbered_sources", "unscoped_derived", "duplicate_ids")
#: The gating counters that mean "needs a repair". ``uncovered`` is not one:
#: units not read yet are an unfinished run, not damage (an in-progress run read "some need a repair").
REPAIR = tuple(c for c in GATING if c != "uncovered")
#: Most missing unit keys one source row lists; ``missing_count`` has them all.
MISSING_SHOWN = 20

#: Default run budget (R36); ``NM_TEST_RUN_WALL_BUDGET_S`` overrides it on a
#: local endpoint only.
RUN_BUDGET_S = 7 * 86_400

NO_SOURCE = "No source is switched on for this project, so there is nothing to read."
MIGRATE = ("This project needs to be moved to the new backfill first: a source is still "
           "set up the old way.")
OVER_BUDGET = "this run has been going on for too long, so it was stopped"
#: A source of a run stopped by hand (passes owner_text_ok).
REVOKED_LINE = "{key}: its last run was stopped by hand; the next step starts a new one."
#: The same, with how far the stopped run got (passes owner_text_ok).
REVOKED_COUNTS_LINE = ("{key}: its last run was stopped by hand after {c} of {n} items were "
                       "read; the next step starts a new one.")
#: A source whose reading is finished and whose final check (the gate) waits in
#: backlog with nothing picking it up (``requeue.stale_gates``).
GATE_WAITING_LINE = ("{key}: {c} of {n} items read; the final check has been waiting to be "
                     "picked up since {since} UTC.")
#: The background worker runs but cannot sign in to the memory service (its
#: ``auth-failed`` marker). First line; exit 4 unless done.
WORKER_SIGNIN = ("The background worker on this computer cannot sign in to the memory "
                 "service, so nothing is being read right now. Fix the worker's sign-in, "
                 "then run this again.")
#: Under ``step.WORKER_TOO_OLD`` (the line itself is reused as is): how many
#: of the project's backfill steps an older running background worker has
#: queued or running, and the fix. Exit 3.
WORKER_TOO_OLD_TASKS = ("{n} backfill {steps} of this project {are} waiting on that worker or "
                        "running on it, and it would give {them} to an assistant instead of "
                        "running {them}. Restart the background worker from the updated "
                        "NeptuneMemory checkout.")


def too_old_lines(n: int) -> list:
    """The owner lines for ``n`` (>= 1) backfill tasks an older running
    background worker holds: step's WORKER_TOO_OLD line, then the count and
    the fix (:data:`WORKER_TOO_OLD_TASKS`)."""
    from neptune_memory.backfill.step import WORKER_TOO_OLD
    one = n == 1
    return [WORKER_TOO_OLD, WORKER_TOO_OLD_TASKS.format(
        n=n, steps="step" if one else "steps", are="is" if one else "are",
        them="it" if one else "them")]


def waiting_on_worker(rows, queued, running) -> list:
    """Ids of the ``backfill-v2`` tasks of ``rows`` (``settle.RUN_TASKS``) that
    this computer's worker-supervisor holds: active with an active file here
    (``running(task_id)``), or in backlog with a pending or active file here
    at the task's attempt or later (``queued(task_id, gen)``). A task of the
    run that another computer runs is not counted. The tasks an
    older supervisor would claim or is running."""
    from neptune_memory.backfill.verdict import TITLE_PREFIX
    out = []
    for r in rows or ():
        if not str(r.get("title") or "").startswith(TITLE_PREFIX):
            continue
        st = str(r.get("status") or "").rsplit("#status-", 1)[-1]
        try:
            gen = int(r.get("gen") or 0)
        except (TypeError, ValueError):
            gen = 0
        if (st == "active" and running(r.get("id"))) or (
                st == "backlog" and queued(r.get("id"), gen)):
            out.append(r.get("id"))
    return out


_DISABLED_WORDS = {"decision": "disabled by the owner",
                   "server-unwired": "its reader is not set up on this computer",
                   "auth": "its sign-in is not set up", "removed": "removed by the owner",
                   "untrusted": "its reader is not trusted", "none": "switched off"}


@dataclass
class SourceEvidence:
    """What the graph says about one source's newest run (writer records)."""

    manifest: Optional[core.Manifest] = None
    covered: frozenset = frozenset()
    watermark: Optional[str] = None
    watermark_origin: Optional[str] = None
    fetched: int = 0
    counters: dict = field(default_factory=dict)
    depth: dict = field(default_factory=dict)
    construer_calls: int = 0
    tokens: int = 0
    tasks_done: bool = False
    blocked: Optional[str] = None
    #: Reason -> documents the newest list left out.
    skipped: dict = field(default_factory=dict)
    #: Items read again alone for low yield, and the ones still empty.
    retried: int = 0
    low_yield: int = 0
    #: False for the fast reads of a source whose coverage was not checked
    #: (status-slowness §4 A): ``enumerated``/``exhausted`` from the newest
    #: run's list read by id, ``read`` the items read so far (the live
    #: attempt's count, or one count of construal records), never checked.
    #: Such a source is never ``done`` from these; ``recorded`` is the
    #: verdict a settled run's status record holds for it (settle wrote it
    #: from a full check).
    checked: bool = True
    enumerated: Optional[int] = None
    exhausted: Optional[bool] = None
    read: Optional[int] = None
    recorded: Optional[str] = None


def from_coverage(ev) -> SourceEvidence:
    """A ``coverage.Evidence`` as this module's ``SourceEvidence``."""
    names = SourceEvidence.__dataclass_fields__
    return SourceEvidence(**{k: getattr(ev, k) for k in names if hasattr(ev, k)})


@dataclass
class Report:
    verdict: str
    exit_code: int
    sources: list
    lines: list
    cause: Optional[str] = None
    over_budget: bool = False

    def as_json(self) -> dict:
        return {"verdict": self.verdict, "exit": self.exit_code, "cause": self.cause,
                "over_budget": self.over_budget, "sources": self.sources, "lines": self.lines}


def _count(v) -> Optional[int]:
    """``v`` when it is a count (an int >= 0, not a bool), else None."""
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _source(src: dict, ev: Optional[SourceEvidence]) -> dict:
    key = src["source_key"]
    ev = ev or SourceEvidence()
    out = {"source_key": key, "fetched": ev.fetched, "covered": 0, "enumerated": 0,
           "missing": [], "missing_count": 0,
           "counters": {c: int(ev.counters.get(c) or 0) for c in GATING},
           "construer_calls": ev.construer_calls, "tokens": ev.tokens,
           "watermark_origin": ev.watermark_origin}
    m = ev.manifest
    if ev.blocked:
        return dict(out, state="blocked", verdict="blocked", line=f"{key}: paused, {ev.blocked}.")
    if not ev.checked:
        return _unchecked(out, key, ev)
    if m is None:
        return dict(out, state="not started", verdict="incomplete",
                    line=f"{key}: not started yet.")
    units = list(m.units)
    covered = [u.key for u in units if u.key in ev.covered]
    missing = [u.key for u in units if u.key not in ev.covered]
    out.update(enumerated=len(units), covered=len(covered), missing=missing[:MISSING_SHOWN],
               missing_count=len(missing))
    target = core.advance_target(m, ev.covered, ev.watermark)
    at_prefix = (target is None and not any(not u.lookback for u in units)) \
        or target == ev.watermark
    if ev.watermark_origin == "seed":
        # A seeded watermark was set at registration, not by a gate: nothing
        # has been read yet, whatever the manifest says.
        return dict(out, state="reading", verdict="incomplete",
                    line=f"{key}: {len(covered)} of {len(units)} items read.")
    if not m.exhausted:
        return dict(out, state="reading", verdict="incomplete",
                    line=f"{key}: the list of items is not finished yet.")
    bad = [c for c in GATING if out["counters"][c]]
    if missing or bad or not at_prefix:
        if any(out["counters"][c] for c in REPAIR):
            return dict(out, state="needs repair", verdict="incomplete",
                        line=f"{key}: {len(covered)} of {len(units)} items read; "
                             f"some need a repair.")
        return dict(out, state="reading", verdict="incomplete",
                    line=f"{key}: {len(covered)} of {len(units)} items read.")
    return dict(out, state="done", verdict="done", line=f"{key}: done, {len(units)} items read.")


#: A source whose items were counted but not checked (status-slowness §4 A).
UNCHECKED_LINE = "{key}: {c} of {n} items read (not yet checked)."
#: A source of a settled run whose recorded verdict is not done.
RECORDED_LINE = "{key}: {c} of {n} items read when the run ended."


def _unchecked(out: dict, key: str, ev: SourceEvidence) -> dict:
    """The row of a source whose coverage was not checked: from the fast
    reads, or from the settled run's status record (``recorded``). Never
    ``done`` unless the record says so."""
    out = dict(out, checked=False)
    n, c = _count(ev.enumerated), _count(ev.read)
    if ev.recorded is not None:
        n, c = n or 0, min(c or 0, n or 0)
        out.update(enumerated=n, covered=n if ev.recorded == "done" else c,
                   missing_count=0 if ev.recorded == "done" else n - c, recorded=ev.recorded)
        if ev.recorded == "done":
            # No counts in the record: no "0 items read".
            said = f"done, {n} items read" if _count(ev.enumerated) is not None else "done"
            return dict(out, state="done", verdict="done", line=f"{key}: {said}.")
        return dict(out, state="reading", verdict="incomplete",
                    line=RECORDED_LINE.format(key=key, c=c, n=n))
    if n is None:
        return dict(out, state="not started", verdict="incomplete",
                    line=f"{key}: not started yet.")
    if not ev.exhausted:
        return dict(out, state="reading", verdict="incomplete",
                    line=f"{key}: the list of items is not finished yet.")
    c = min(c or 0, n)
    out.update(enumerated=n, covered=c, missing_count=n - c)
    return dict(out, state="reading", verdict="incomplete",
                line=UNCHECKED_LINE.format(key=key, c=c, n=n))


def _skip_row(key: str, ev) -> dict:
    """``skipped`` (reason -> count) and the plain ``skip_line`` for a source
    whose newest list left documents out, or {}.
    A source with no manifest, or one that counted none, adds nothing."""
    from neptune_memory.backfill import fetch_proc
    from neptune_memory.backfill.owner_text import owner_text_ok
    skipped = dict(getattr(ev, "skipped", None) or {})
    listed = getattr(ev, "manifest", None) is not None or (
        getattr(ev, "checked", True) is False and _count(getattr(ev, "enumerated", None))
        is not None)
    words = fetch_proc.skip_words(key, skipped) if listed else None
    if not words:
        return {}
    line = f"  {words}."  # under its source's line
    return {"skipped": skipped, "skip_line": line if owner_text_ok(line) else None}


def low_yield_words(retried: int, empty: int) -> Optional[str]:
    """The plain words for a source's low-yield items, or None
    when none was read again."""
    if not retried:
        return None
    items = "1 item" if retried == 1 else f"{retried} items"
    if not empty:
        tail = "each then gave something"
    else:
        tail = "1 still gave none" if empty == 1 else f"{empty} still gave none"
    return (f"{items} looked like they held decisions but gave none, so each was read "
            f"again on its own; {tail}")


def _low_yield_row(key: str, ev) -> dict:
    """``low_yield`` ({retried, empty}) and the plain ``low_yield_line`` for
    a source whose construal records count items read again for low yield
   ,
    or {}."""
    from neptune_memory.backfill.owner_text import owner_text_ok
    retried = _count(getattr(ev, "retried", 0)) or 0
    empty = _count(getattr(ev, "low_yield", 0)) or 0
    words = low_yield_words(retried, empty)
    if not words:
        return {}
    line = f"  {words}."
    return {"low_yield": {"retried": retried, "empty": empty},
            "low_yield_line": line if owner_text_ok(line) else None}


# ── time estimate ──────────────────────────────────────────────

#: Seconds per item by source family, measured with the shipped defaults:
#: code 24.7 s/unit is one measured run: 144 units in 3,555 s, one worker,
#: 12-unit batches, ``construer_max_tokens`` 8192, a shared graph. Other
#: families are not measured yet: they borrow the code rate
#: (``FALLBACK_FAMILY``) until this computer learns their own.
SEED_RATE_S = {"code": 24.7}
#: The family whose rate an unmeasured family borrows.
FALLBACK_FAMILY = "code"
#: Workers the supervisor runs when its config cannot be read
#: (``neptune_memory.config`` default).
DEFAULT_WORKERS = 4
ONE_DAY_S = 86_400
#: A seconds-per-item value outside this range is not a rate (a broken file).
_RATE_RANGE = (0.01, 86_400.0)
ESTIMATE_SERIAL = "one worker reads a source, one item at a time"
#: Every estimate line is reading time if nothing stops the run.
IF_NOTHING_STOPS = "of reading if nothing stops it"
#: What the total line says the estimate leaves out.
NOT_COUNTED = "making the list of items, the final check and any stops are not counted"
UNMEASURED_NOTE = "some sources have no measured rate of their own yet"
#: A long review, document or conversation is read
#: in parts (``construal.split_text``), each one model call; one run's
#: review in 10 parts took 13 minutes against an estimate of about one. The
#: parts are known once the reading step has fetched an item. A commit is
#: read as one part unless its message alone passes the cap
#: (``construal._code_parts``; at most 4.2 K characters in one measured run).
ONE_PART_FAMILIES = frozenset({"code"})
PARTS_UNKNOWN = ("a long item is read in parts, which are not counted until it is fetched, so "
                 "it can take longer")


def family(source_key: str) -> str:
    """The source family: the adapter before the first ``:``."""
    return str(source_key).split(":", 1)[0]


def rate_for(fam: str, learned: Optional[dict]) -> dict:
    """``{s_per_unit, rate, units, label}`` for a family: learned on this
    computer, else measured (seed), else the code rate marked unmeasured."""
    learned = learned or {}

    def _learned(f):
        got = learned.get(f) or {}
        v = got.get("s_per_unit")
        if isinstance(v, (int, float)) and not isinstance(v, bool) \
                and _RATE_RANGE[0] <= v <= _RATE_RANGE[1]:
            return float(v), int(got.get("units") or 0)
        return None

    got = _learned(fam)
    if got:
        out = {"s_per_unit": got[0], "rate": "learned", "units": got[1],
               "label": f"{fam}, learned from {got[1]} items on this computer"}
    elif fam in SEED_RATE_S:
        out = {"s_per_unit": SEED_RATE_S[fam], "rate": "measured", "units": 0,
               "label": f"{fam}, measured"}
    else:
        base = _learned(FALLBACK_FAMILY)
        v = base[0] if base else SEED_RATE_S[FALLBACK_FAMILY]
        out = {"s_per_unit": v, "rate": "unmeasured", "units": 0,
               "label": f"{fam}, unmeasured, using the {FALLBACK_FAMILY} rate"}
    # The rate per part, learned when this computer counted the
    # parts its items were read in, else the item rate with one part per
    # item (said so).
    part = (learned.get(fam) or {}) if out["rate"] == "learned" else {}
    v = part.get("s_per_part")
    if isinstance(v, (int, float)) and not isinstance(v, bool) \
            and _RATE_RANGE[0] <= v <= _RATE_RANGE[1] and _count(part.get("parts")):
        out.update(s_per_part=float(v),
                   part_label=f"{fam}, learned from {part['parts']} parts on this computer")
    else:
        out.update(s_per_part=out["s_per_unit"],
                   part_label=f"{out['label']}, each counted as one part")
    return out


def duration_text(seconds: float) -> str:
    """``~1h43m``, ``~41m``, or ``under a minute`` (rounded to the minute)."""
    minutes = int(round(max(0.0, float(seconds)) / 60.0))
    if minutes < 1:
        return "under a minute"
    if minutes < 60:
        return f"~{minutes}m"
    return f"~{minutes // 60}h{minutes % 60:02d}m"


def _budget_words(seconds: float) -> str:
    """What happens past a day: one work task stops at the worker-loop's 24 h
    wall cap (``verdict.WALL_CAP_S``) and the requeue sweep starts it again
    on its own from what is covered, while it progresses (R36); a run
    older than the 7-day budget blocks every unfinished source
    (:func:`evaluate`) and nothing is started again."""
    if seconds > RUN_BUDGET_S:
        return ("more than 7 days, the longest a run may last, so this run will be stopped "
                "before it finishes")
    return ("more than a day: one reading step stops after 24 hours and starts again on its "
            "own from where it stopped, for up to 7 days")


def _wall_clock(seconds: list, workers: int) -> tuple:
    """(wall-clock seconds, mode) for sources read one per worker: the
    longest when they all fit (side by side), the sum with one worker, else
    the longest-first packing onto ``workers`` (in turns)."""
    if len(seconds) <= 1:
        return (seconds[0] if seconds else 0.0), "one source"
    if workers <= 1:
        return float(sum(seconds)), "one after another"
    if len(seconds) <= workers:
        return float(max(seconds)), "side by side"
    loads = [0.0] * workers
    for s in sorted(seconds, reverse=True):
        i = loads.index(min(loads))
        loads[i] += s
    return max(loads), "in turns"


def estimate(rows, *, learned: Optional[dict] = None, workers: int = DEFAULT_WORKERS) -> dict:
    """The time estimate of ``rows`` (``(source_key, units, covered)``): one
    owner line per source and one total line (pure).

    @returns ``{"sources": [...], "total": {...}, "lines": [...]}``; each source
        row has ``source_key, family, units, covered, left, s_per_unit, rate,
        seconds, over_one_day, line``; the total has ``units, left, seconds``
        (wall clock), ``serial_seconds``, ``mode``, ``workers``,
        ``over_one_day``, ``line`` (``""`` when there are no rows).
    """
    workers = workers if isinstance(workers, int) and workers >= 1 else DEFAULT_WORKERS
    out = []
    for row in rows:
        key, units, covered = row[0], row[1], row[2]
        # The parts the items left are read in, (n, exact),
        # when the reading step has fetched them; else None.
        parts = row[3] if len(row) > 3 else None
        units, covered = int(units), min(int(covered), int(units))
        left = units - covered
        r = rate_for(family(key), learned)
        if parts is not None:
            n_parts, exact = int(parts[0]), bool(parts[1])
            secs = n_parts * r["s_per_part"]
            in_parts = f"in {'' if exact else 'about '}{n_parts} parts"
            what = f"{units} items {in_parts}" if not covered \
                else f"{left} of {units} items left, {in_parts}"
            rate = f"{r['s_per_part']:.1f} s per part ({r['part_label']})"
        else:
            n_parts = None
            secs = left * r["s_per_unit"]
            what = f"{units} items" if not covered else f"{left} of {units} items left"
            rate = f"{r['s_per_unit']:.1f} s per item ({r['label']})"
        line = f"{key}: {what}, {duration_text(secs)} {IF_NOTHING_STOPS}, at {rate}"
        over = secs > ONE_DAY_S
        if over:
            line += "; " + _budget_words(secs)
        out.append({"source_key": key, "family": family(key), "units": units,
                    "covered": covered, "left": left, "s_per_unit": r["s_per_unit"],
                    "rate": r["rate"], "seconds": secs, "over_one_day": over, "line": line})
        if n_parts is not None:
            # Only when the parts are known: the documented
            # ``--json`` row is unchanged otherwise.
            out[-1].update(parts=n_parts, parts_exact=exact, s_per_part=r["s_per_part"])
    each = [s["seconds"] for s in out]
    wall, mode = _wall_clock(each, workers)
    serial = float(sum(each))
    total_units = sum(s["units"] for s in out)
    total_left = sum(s["left"] for s in out)
    what = f"{total_units} items" if total_left == total_units else f"{total_left} items left"
    if mode == "one source":
        line = f"Total: {what}, {duration_text(wall)} {IF_NOTHING_STOPS}; {ESTIMATE_SERIAL}"
    else:
        n = len(out)
        how = {"side by side": f"with the sources read side by side (up to {workers} at once)",
               "in turns": f"with {workers} sources read at a time",
               "one after another": "with the sources read one after another"}[mode]
        line = f"Total: {what} in {n} sources, {duration_text(wall)} {IF_NOTHING_STOPS}, {how}"
        if mode != "one after another":
            line += f", {duration_text(serial)} one after another"
        line += f"; {ESTIMATE_SERIAL}"
    # The total can pass a day when no single source does (read one after
    # another, or in turns), so its caveat is its own wall clock's.
    total_over = wall > ONE_DAY_S or any(s["over_one_day"] for s in out)
    if wall > ONE_DAY_S:
        line += "; " + _budget_words(wall)
    if any(s["rate"] == "unmeasured" for s in out):
        line += "; " + UNMEASURED_NOTE
    if any("parts" not in s and s["family"] not in ONE_PART_FAMILIES for s in out):
        line += "; " + PARTS_UNKNOWN
    line += f"; {NOT_COUNTED}."
    if not out:
        # Nothing is reading from a list: no owner sentence about nothing.
        line = ""
    total = {"units": total_units, "left": total_left, "seconds": float(wall),
             "serial_seconds": serial, "mode": mode, "workers": workers,
             "over_one_day": total_over, "line": line}
    lines = [s["line"] for s in out] + ([line] if out else [])
    return {"sources": out, "total": total, "lines": lines}


# ── live attempts and stalls ────────────────────

#: The heartbeat fields a live work task carries (``executor.heartbeat_text``).
_HB_FIELD = re.compile(r"(?:^|\s)(t0|done|at|parts)=(\S+)")
#: ``parts=<n>`` (exact) or ``parts=~<n>`` (extrapolated from the items
#: fetched so far): the parts the attempt's unwritten items are read in.
_HB_PARTS = re.compile(r"\A(~?)([0-9]{1,7})\Z")
WORK_TITLE = "backfill-v2 work: "
#: A heartbeat older than this is no live attempt (it beats every 60 s).
LIVE_HB_S = 180
#: A source is stalled when no item finished for this many batches' time at
#: the learned rate, and never under STALL_MIN_S. An item counts as finished
#: when its writes land, and a batch's items are read together, so one batch
#: (``executor.BATCH`` items) is the unit of time between finishes. When the
#: heartbeat counts the parts the unwritten items are read in (``parts=``), one batch's parts at the learned rate per part is the unit
#: too: an item split in many parts finishes only when all are read and
#: written.
STALL_BATCHES = 3
STALL_MIN_S = 120


#: The heartbeat's ``k/n`` count (``executor.heartbeat_text``), ``list k/n``
#: while the list of items is made.
_HB_COUNT = re.compile(r"\s(list\s)?([0-9]{1,9})/([0-9]{1,9})(?=\s|$)")


def hb_count(text: str) -> Optional[tuple]:
    """``(listing, k, n)`` from a heartbeat outcome, or None."""
    m = _HB_COUNT.search(str(text or ""))
    return (bool(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


# ── when status checks coverage (status-slowness §4, owner spec 2026-11-26) ──

#: Why a source's coverage is not checked, as owner words (each passes
#: owner_text_ok): the verdict comes from its task, or from the record of a
#: run that has ended.
NOT_CHECKED_WHY = {
    "running": "a reading step is still running",
    "paused": "a reading step is paused",
    "settled": "the run has ended and the result recorded then is shown",
}
NOT_CHECKED_LINE = ("The saved items were not checked, because {why}; to check them now, "
                    "run {cmd}.")
CHECKING_LINE = ("Checking that every item read was saved in full; this can take some "
                 "minutes.")


def coverage_plan(reg, run: Optional[dict], rows, *, forced: bool = False) -> tuple:
    """``(to_check, skipped)``: the enabled sources whose coverage the verb
    checks, and source key -> why not (:data:`NOT_CHECKED_WHY`) for the rest.

    The check is the slow part of status (about 19,400 reads on valkey-github
    before it was batched); it can change the verdict only when the work
    task finished and the run is not settled yet. So it is skipped for a
    source whose work task is running or queued (``running``: its count is
    the task's), blocked or failed (``paused``: its reason is the task's),
    and for every source of a settled run (``settled``: settle recorded the
    verdict from its own full check). Anything else is checked: no run, a
    task read that failed (``rows`` None), a source the run has no work task
    for, a done or superseded work task. ``forced`` (``--coverage``) checks
    every source."""
    from neptune_memory.backfill.verdict import TITLE_PREFIX
    keys = [x["source_key"] for x in getattr(reg, "sources", [])
            if x.get("contract") == 2 and x.get("enabled") is True
            and x.get("disabled") == "none"]
    if forced or not run:
        return set(keys), {}
    if run.get("settled"):
        return set(), {k: "settled" for k in keys}
    if rows is None:
        return set(keys), {}
    work = {}
    for r in rows:
        title = str(r.get("title") or "")
        if title.startswith(TITLE_PREFIX + "work: "):
            work[title[len(TITLE_PREFIX + "work: "):]] = \
                str(r.get("status") or "").rsplit("#status-", 1)[-1]
    check, skipped = set(), {}
    for k in keys:
        st = work.get(k)
        if st in ("active", "backlog", "ready"):
            skipped[k] = "running"
        elif st in ("blocked", "failed"):
            skipped[k] = "paused"
        else:
            check.add(k)
    return check, skipped


def _queued_work(rows) -> set:
    """Source keys whose work task in ``rows`` is queued (backlog or ready)."""
    from neptune_memory.backfill.verdict import TITLE_PREFIX
    out = set()
    for r in rows or ():
        title = str(r.get("title") or "")
        if title.startswith(TITLE_PREFIX + "work: ") and \
                str(r.get("status") or "").rsplit("#status-", 1)[-1] in ("backlog", "ready"):
            out.add(title[len(TITLE_PREFIX + "work: "):])
    return out


def not_checked_line(skipped: dict, project: str) -> Optional[str]:
    """One owner line naming why the check was skipped, or None."""
    whys = [NOT_CHECKED_WHY[w] for w in ("running", "paused", "settled")
            if w in set(skipped.values())]
    if not whys:
        return None
    return NOT_CHECKED_LINE.format(why=" and ".join(whys),
                                   cmd=f"{RETRY_CMD} --project {project} --coverage")


def task_lines(rows) -> list:
    """Operator lines (stderr) for each ``backfill-v2`` task of the run: role,
    source, status, attempt, when it last changed and its own outcome."""
    from neptune_memory.backfill.verdict import TITLE_PREFIX
    out = []
    for r in rows or ():
        title = str(r.get("title") or "")
        if not title.startswith(TITLE_PREFIX):
            continue
        role, _, key = title[len(TITLE_PREFIX):].partition(": ")
        st = str(r.get("status") or "").rsplit("#status-", 1)[-1] or "unknown"
        out.append(f"[bf2-status] task {r.get('id')} {role} {key}: {st}, attempt "
                   f"{r.get('gen') or 0}, changed {r.get('modified') or '?'}; outcome "
                   f"{json.dumps(str(r.get('outcome') or ''))}")
    return out


def live_tasks(rows, now: Optional[str] = None) -> dict:
    """source key -> ``{"task", "t0", "done", "at", "count"}`` for the work
    tasks of ``rows`` whose outcome is a heartbeat written within
    :data:`LIVE_HB_S`; ``count`` is :func:`hb_count`'s ``(listing, k, n)``."""
    out = {}
    for r in rows or ():
        title, text = str(r.get("title") or ""), str(r.get("outcome") or "")
        if not title.startswith(WORK_TITLE) or not text.startswith("[running] host="):
            continue
        age = _age_s(r.get("modified"), now)
        if age is None or age > LIVE_HB_S:
            continue
        out[title[len(WORK_TITLE):]] = dict(_HB_FIELD.findall(text), task=r.get("id"),
                                            count=hb_count(text))
    return out


def stall(row: dict, hb: dict, learned: Optional[dict], now: Optional[str] = None) -> dict:
    """The ``live`` object of a reading source's row: seconds since its last
    item finished (or since the attempt started), whether that is a stall,
    the limit and the item in hand.

    The limit is the larger of one batch's items at the rate per item and,
    once the heartbeat counts parts and one batch holds more parts than
    items, one batch's parts at the rate per part (the item rate per part
    when no part rate is learned; at most 24 h, one work task's wall cap): a batch holding
    an item split in many parts is not "stalled" while it reads them.
    With more items left than one batch, the batch's parts are its
    share of the parts left. Never lower than the item limit, so a source of
    one-part items keeps the limit it had.

    The parts term is an estimate from the heartbeat's counts, which do not
    name the batch in hand. Known errors, each display-only:
    - early ("stalled" while working): the share is an average, so a later
      batch holding one item far longer than the rest gets too few parts;
      items the attempt set aside (skipped) still count in ``left`` but not
      in ``parts=``, which shrinks the share; with no learned part rate the
      seed or borrowed item rate, measured on one-part items, is short for
      the parts of a long review (the 11-16 shape: 815 s against ~13
      minutes of work, a thin margin);
    - late (a real stall shown later than 3 batches' time): ``parts=~``
      extrapolates the unfetched items at the parts per item fetched so far
      (one long early item inflates later shares); an item rate learned from
      multi-part items is long per part; parts already read but not yet
      written still count, so a hang while writing shows late; the
      heartbeat can be up to 180 s (``LIVE_HB_S``, normally a minute) older
      than the row's covered count, so an
      item just covered can still count in ``parts=`` (a one-part source's
      limit is then briefly a little longer).
    An exact limit needs the batch's own unfinished parts in the heartbeat,
    a new field."""
    from neptune_memory.backfill.executor import BATCH
    from neptune_memory.backfill.verdict import WALL_CAP_S
    left = max(1, int(row.get("enumerated") or 0) - int(row.get("covered") or 0))
    r = rate_for(family(row["source_key"]), learned)
    limit = max(STALL_BATCHES * r["s_per_unit"] * min(BATCH, left), STALL_MIN_S)
    parts = hb_parts(hb)
    if parts is not None and parts[0] > 0:
        in_batch = parts[0] if left <= BATCH else -(-parts[0] * BATCH // left)
        if in_batch > min(BATCH, left):
            # Only a batch with more parts than items: one-part items keep the
            # item limit (see the stale-heartbeat case above). At
            # most one work task's wall cap (24 h): no attempt runs longer,
            # whatever ``parts=`` says.
            limit = max(limit, min(STALL_BATCHES * r["s_per_part"] * in_batch, WALL_CAP_S))
    gap = _age_s(hb.get("done") or hb.get("t0"), now)
    return {"task": hb.get("task"), "finished": bool(hb.get("done")), "gap_s": gap,
            "stalled": gap is not None and gap > limit, "limit_s": limit,
            "current": hb.get("at")}


def live_words(lv: dict) -> str:
    from neptune_memory.backfill.owner_text import owner_text_ok
    gap = duration_text(lv.get("gap_s") or 0)
    if lv.get("stalled"):
        at = lv.get("current")
        now = f", now reading {at}" if at and owner_text_ok(at) else ""
        return f"stalled: no item finished for {gap}{now}"
    if lv.get("finished"):
        return f"last item finished {gap} ago"
    return f"no item finished yet; this attempt started {gap} ago"


def owner_lines(rep: "Report", est: Optional[dict]) -> list:
    """The status text: each source once, its count, time left,
    the clock rate and its last item on one line; notes indented under it;
    the total last."""
    rows = {s["source_key"]: s for s in (est or {}).get("sources", [])}
    live = {r["source_key"]: r["live"] for r in rep.sources if r.get("live")}
    out, seen = [], set()
    for line in rep.lines:
        key = next((k for k in (*rows, *live) if k not in seen and line.startswith(f"{k}: ")),
                   None)
        if key is None:
            out.append(line)
            continue
        seen.add(key)
        parts = [line.rstrip(".")]
        if key in rows:
            s = rows[key]
            tail = s["line"][len(key) + 2:]
            tail = tail.replace(f"{s['left']} of {s['units']} items left", f"{s['left']} left", 1) \
                if s["covered"] else tail.replace(f"{s['units']} items, ", "", 1) \
                .replace(f"{s['units']} items in ", "", 1)
            parts.append(tail)
            if s.get("clock_s_per_unit"):
                parts.append(f"so far {s['clock_s_per_unit']:.1f} s per item by the clock")
        if key in live:
            parts.append(live_words(live[key]))
        out.append("; ".join(parts) + ".")
    total = ((est or {}).get("total") or {}).get("line")
    return out + ([total] if total else [])


def _age_s(started: str, now: Optional[str]) -> Optional[float]:
    try:
        a = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
        b = datetime.fromisoformat(now.replace("Z", "+00:00")) if now \
            else datetime.now(timezone.utc)
    except (TypeError, ValueError):
        return None
    # Both sides aware: a time without an offset is UTC.
    if a.tzinfo is None:
        a = a.replace(tzinfo=timezone.utc)
    if b.tzinfo is None:
        b = b.replace(tzinfo=timezone.utc)
    return (b - a).total_seconds()


def evaluate(reg: registry.Registry, evidence: dict, *, run: Optional[dict] = None,
             now: Optional[str] = None, budget_s: int = RUN_BUDGET_S,
             paused: Optional[dict] = None, revoked: Optional[dict] = None,
             stopped: Optional[dict] = None, requeue: Optional[dict] = None,
             gate_waiting: Optional[dict] = None) -> Report:
    """The project's verdict from its registry and per-source evidence (pure).

    @param paused source key -> (task id, plain reason) for the blocked tasks
        of the newest run (``settle.paused_tasks``). A source that
        is not done reads "paused, <reason>." and its row names the task in
        ``blocked_task``: until the requeue sweep starts it again (``requeue``)
        the run waits for it or for ``status --retry``, so it is not still
        reading.
    @param revoked source key -> ``{"by", "at", "why"}`` for the sources of a
        newest run stopped by hand (``settle.revoked_tasks``). A source
        that is not done reads "its last run was stopped by hand"; its row
        carries the dict in ``revoked``. With ``enumerated``/``covered`` in
        the dict (the stopped run's own list, :meth:`Deps.revoked_counts`) the line says how far that run got, and a row with no
        newer list carries those counts.
    @param gate_waiting source key -> ``{"task", "since"}`` for a gate that
        waits in backlog behind its finished work task (``requeue.stale_gates``). A source that is still reading says the final check has
        been waiting to be picked up since then (state ``gate waiting``,
        verdict ``incomplete``); its row carries the dict.
    @param stopped source key -> ``{"id", "status", "outcome"}`` of the paused
        task (``settle.stopped_tasks``): its row then carries
        ``blocked_status`` (blocked or failed) and ``blocked_outcome``.
    @param requeue source key -> what the requeue sweep decided for its
        stopped task (``requeue.view``). ``waiting``: the source reads
        "<reason>; it starts again on its own at about <time> UTC." (state
        ``waiting``, verdict ``incomplete``: no person is needed); ``needs a
        person``: the paused line names what to do; ``started again``: the
        row only carries it. Every such row has a ``requeue`` object.
    """
    from neptune_memory.backfill.owner_text import owner_text_ok
    from neptune_memory.backfill import requeue as RQ
    paused = paused or {}
    revoked = revoked or {}
    stopped = stopped or {}
    requeue = requeue or {}
    gate_waiting = gate_waiting or {}
    # An old-format (contract-1) registration is reported once, by the
    # registry's "needs migration" line (reg.lines()); it never gets a
    # per-source "not started" or "switched off" line as well (each legacy source printed twice with conflicting states).
    legacy = [s for s in reg.sources if s.get("contract") != 2]
    current = [s for s in reg.sources if s.get("contract") == 2]
    enabled = [s for s in current if s["enabled"] is True and s.get("disabled") == "none"]
    off = [s for s in current if s not in enabled]
    lines = []
    sources = []
    over = False
    if run and not run.get("settled"):
        age = _age_s(run.get("started"), now)
        over = age is not None and age > budget_s
    for s in enabled:
        ev = evidence.get(s["source_key"])
        row = _source(s, ev)
        skip = _skip_row(s["source_key"], ev)
        skip.update(_low_yield_row(s["source_key"], ev))
        if s["source_key"] in revoked and row["verdict"] != "done":
            # Stopped by hand: neither still reading nor paused.
            rev = dict(revoked[s["source_key"]])
            c, n = rev.get("covered"), rev.get("enumerated")
            line = REVOKED_LINE.format(key=s["source_key"])
            if _count(c) is not None and _count(n) is not None:
                # How far the stopped run got: its own list,
                # which is not the source's list (coverage skips it).
                line = REVOKED_COUNTS_LINE.format(key=s["source_key"], c=c, n=n)
                if not row["enumerated"]:
                    row = dict(row, enumerated=n, covered=c)
            row = dict(row, state="revoked", verdict="incomplete", revoked=rev, line=line)
        elif over and row["verdict"] != "done":
            row = dict(row, state="blocked", verdict="blocked",
                       line=f"{s['source_key']}: paused, {OVER_BUDGET}.")
        elif (requeue.get(s["source_key"]) or {}).get("state") == "waiting" \
                and row["verdict"] != "done":
            # The requeue sweep starts the stopped step again on its own
            # : reading, not paused, and no person is needed.
            rq = requeue[s["source_key"]]
            row = dict(row, state="waiting", verdict="incomplete",
                       line=RQ.owner_line(s["source_key"], rq.get("reason") or "", rq))
        elif s["source_key"] in gate_waiting and row.get("state") == "reading" \
                and row["enumerated"] and s["source_key"] not in paused:
            # Every item read, and the final check waits in backlog with
            # nothing picking it up: not "still reading".
            gw = dict(gate_waiting[s["source_key"]])
            since = str(gw.get("since") or "").replace("T", " ")[:16]
            row = dict(row, state="gate waiting", gate_waiting=gw,
                       line=GATE_WAITING_LINE.format(key=s["source_key"], c=row["covered"],
                                                     n=row["enumerated"], since=since))
        elif s["source_key"] in paused and row["verdict"] not in ("done", "blocked"):
            tid, why = paused[s["source_key"]]
            if not why or not owner_text_ok(why):
                why = "it needs a person"
            row = dict(row, state="blocked", verdict="blocked", blocked_task=tid,
                       next=f"status --retry {s['source_key']}",
                       line=f"{s['source_key']}: paused, {why}.")
            got = stopped.get(s["source_key"]) or {}
            if got.get("id") == tid:
                # Operator detail: whether the step is blocked or
                # failed, and its own outcome ("worker_crashed" in run 3b).
                row.update(blocked_status=got.get("status"),
                           blocked_outcome=got.get("outcome"))
                k, _cls = RQ.kind(got.get("status") or "blocked", got.get("outcome") or "")
                if k in RQ.STEPS:
                    # One wording per cause: a stop
                    # that waits for a person reads as the requeue sweep will
                    # put it once it has looked, not "paused, <why>." first.
                    row["line"] = RQ.owner_line(s["source_key"], why, {"why": k})
        rq = requeue.get(s["source_key"])
        if rq and rq.get("state") == "needs a person" and row["verdict"] == "blocked" \
                and row.get("state") == "blocked" and s["source_key"] not in revoked and not over:
            # Left for a person by the requeue sweep: say why it is
            # not started again on its own and what to do.
            row = dict(row, line=RQ.owner_line(s["source_key"], rq.get("reason") or "", rq))
        if rq:
            row = dict(row, requeue={k: v for k, v in rq.items() if k != "next_epoch"})
        if skip:
            row = dict(row, **skip)
        sources.append(row)
    for s in off:
        why = _DISABLED_WORDS.get(s.get("disabled") or "none", "switched off")
        if s["enabled"] is not True and s.get("disabled") == "none":
            why = "switched off"
        sources.append({"source_key": s["source_key"], "state": "off", "verdict": "off",
                        "line": f"{s['source_key']}: {why}."})
    for s in legacy:
        # No "line": reg.lines() below carries this source's one line.
        sources.append({"source_key": s["source_key"], "state": "needs migration",
                        "verdict": "blocked" if s["enabled"] is True else "off"})
    cause = None
    if reg.untagged_enabled:
        verdict, cause = "blocked", "needs-migration"
        lines.append(MIGRATE)
    elif not enabled:
        verdict, cause = "blocked", "no-source"
        lines.append(NO_SOURCE)
    elif reg.malformed or any(r["verdict"] == "blocked" for r in sources):
        verdict = "blocked"
    elif all(r["verdict"] == "done" for r in sources if r["verdict"] != "off"):
        verdict = "done"
    else:
        verdict = "incomplete"
    for r in sources:
        if "line" in r:
            lines.append(r["line"])
        if r.get("skip_line"):
            # The items the newest list left out, right after the
            # source's own line.
            lines.append(r["skip_line"])
        if r.get("low_yield_line"):
            # Items read again for low yield.
            lines.append(r["low_yield_line"])
    lines += reg.lines()
    if reg.malformed and verdict != "blocked":
        verdict = "blocked"
    code = cli.OK if verdict == "done" else cli.NEEDS_PERSON
    # A run past its budget whose sources all finished is not over budget.
    over = over and verdict != "done"
    for r in sources:
        r.pop("line", None)
        r.pop("skip_line", None)
        r.pop("low_yield_line", None)
    return Report(verdict, code, sources, lines, cause, over)


class Deps:
    """Every graph touch of ``status`` (all reads); tests override them."""

    def read_registry(self, scope_iri):
        return registry.read(scope_iri)

    def nested_project(self, scope_iri) -> Optional[dict]:
        """The other backfill project this one is inside or holds."""
        return registry.nested_project(scope_iri)

    def evidence(self, scope_iri, reg, *, keys=None, newest_run: Optional[str] = None,
                 progress=None) -> dict:
        """The full coverage check: the pass/manifest/construal
        record reads, without the lists of runs stopped by hand.
        settle and the requeue sweep call it with no options and get every
        source. The status verb passes ``keys`` (only those sources),
        ``newest_run`` (its lists are read by id) and ``progress`` (source
        key -> ``coverage.Progress``)."""
        from neptune_memory.backfill import coverage, runs
        listed = self.__dict__.get("_listed_scopes", set())
        if scope_iri in listed:
            # The runs were listed by :meth:`run` already: no second read (§5.6).
            skip = frozenset(r.id for r in runs.list_runs(scope_iri, read_fn=self._runs_read)
                             if runs.revoked(r) and r.id)
        else:
            skip = runs.revoked_ids(scope_iri)
        kw = {k: v for k, v in (("keys", keys), ("newest_run", newest_run),
                                ("progress", progress)) if v is not None}
        return {k: from_coverage(v) for k, v in
                coverage.read_evidence(scope_iri, reg, skip_runs=skip, **kw).items()}

    def _runs_read(self, cypher, params):
        """``runs.RUNS``/``runs.TASKS``, read once per status (§5.6: the runs
        were listed twice, by :meth:`run` and by :meth:`evidence`)."""
        cache = self.__dict__.setdefault("_runs_cache", {})
        key = (cypher, json.dumps(params, sort_keys=True, default=str))
        if key not in cache:
            from neptune_memory.backfill import runs
            cache[key] = runs._read(cypher, params)
        return cache[key]

    def run(self, scope_iri) -> Optional[dict]:
        # A run the status record reports is settled and not budgeted.
        from neptune_memory.backfill import runs, settle
        got = runs.newest(scope_iri, read_fn=self._runs_read,
                          reported=settle.reported_key(scope_iri))
        self.__dict__.setdefault("_listed_scopes", set()).add(scope_iri)
        return got

    def progress(self, scope_iri, reg, run: Optional[dict], *, live: Optional[dict] = None,
                 count=frozenset()) -> dict:
        """source key -> an unchecked :class:`SourceEvidence` from the fast
        reads (status-slowness §4 A): the newest run's list read by its id
        (``records.manifest_id``; its line's ``units=`` and ``exhausted=``, no
        S3 read), and the items read so far from the live attempt's ``k/n``,
        else, for the sources in ``count``, one count of the construal
        records written since the run started. Never a coverage verdict."""
        from neptune_memory.backfill import coverage, nm_lines, records
        out: dict = {}
        live = live or {}
        gs = None
        for x in getattr(reg, "sources", []):
            if x.get("contract") != 2 or x.get("enabled") is not True:
                continue
            key = x["source_key"]
            ev = out[key] = SourceEvidence(checked=False, watermark=x.get("watermark"))
            if not run or not run.get("id"):
                continue
            if gs is None:
                from neptune_memory.backfill.writer import GraphStore
                gs = GraphStore()
            got = gs.read(coverage.RECORD,
                          {"nid": gs.resolve(records.manifest_id(run["id"], key))}) or []
            line = nm_lines.parse(got[0].get("description")) if got else None
            hb = (live.get(key) or {}).get("count")
            if getattr(line, "kind", None) == "nm-manifest":
                ev.enumerated = _count(line.fields.get("units"))
                ev.exhausted = bool(line.fields.get("exhausted"))
                ev.skipped = records.manifest_skipped(line.fields)
            elif hb and hb[0]:
                ev.enumerated, ev.exhausted = 0, False  # the list is being made
            if hb and not hb[0]:
                ev.read = hb[1]
            elif key in count and ev.enumerated:
                ev.read = self._read_count(gs, x, run)
        return out

    def _read_count(self, gs, reg_entry: dict, run: dict) -> Optional[int]:
        """Items of the source with a construal record written since the run
        started: one aggregate read, no S3. None when it fails."""
        from neptune_memory.backfill import coverage
        iri = reg_entry.get("_iri") or reg_entry.get("id")
        if not run.get("started"):
            # Review N6: since "" every record of the source ever counts.
            return None
        try:
            rows = gs.read(coverage.READ_SINCE, {"reg": iri, "since": str(run.get("started") or "")})
        except Exception as exc:  # noqa: BLE001 — a count never fails the verb
            from neptune_memory.backfill.owner_text import SIGNIN_AWS, translate
            if translate(cli._chain_text(exc)) == SIGNIN_AWS:
                raise
            print(f"[bf2-status] items read not counted: {type(exc).__name__}",
                  file=sys.stderr, flush=True)
            return None
        return _count((rows or [{}])[0].get("n"))

    def recorded(self, scope_iri) -> Optional[dict]:
        """The status record's body settle last wrote (its version's S3
        object): ``sources`` (key -> verdict; with ``done_omitted`` the done
        sources were dropped, so a missing key is checked, never read as
        done: :func:`from_record`), ``counts`` (key -> [covered, items]),
        ``numbers`` (key -> :func:`record_numbers`),
        ``run`` (the run it describes) and ``updated``.
        None without a readable body."""
        from neptune_memory.backfill import settle
        from neptune_memory.backfill.write_shapes import graph_read
        from neptune_memory.graph import _resolve_id
        rows = graph_read(settle.RECORD, {"rid": _resolve_id(settle.record_id(scope_iri))}) or []
        if not rows or not rows[0].get("src"):
            return None
        body = settle.Deps().load_body(rows[0]["src"])
        return body if isinstance(body, dict) and isinstance(body.get("sources"), dict) else None

    def list_read(self, cypher: str, params: dict) -> list:
        """One graph read of ``status --list-projects``."""
        from neptune_memory.backfill.write_shapes import graph_read
        return graph_read(cypher, params)

    def _run_tasks(self, run: dict) -> Optional[list]:
        """The run's ``backfill-v2`` tasks, read once per run and kept for the
        other reader (``paused`` and ``revoked`` share it). None when the read failed (not kept, so a later
        call tries again)."""
        cache = self.__dict__.setdefault("_tasks_by_run", {})
        if run["id"] in cache:
            return cache[run["id"]]
        from neptune_memory.backfill import settle
        from neptune_memory.backfill.write_shapes import graph_read
        try:
            rows = graph_read(settle.RUN_TASKS, {"run": run["id"]}) or []
        except Exception as exc:  # noqa: BLE001 — classified below
            # A sign-in failure is the CLI's exit 4, as for every other read;
            # any other failure of this one read leaves the paused (and
            # stopped) lines out and status still reports coverage.
            from neptune_memory.backfill.owner_text import SIGNIN_AWS, translate
            if translate(cli._chain_text(exc)) == SIGNIN_AWS:
                raise
            print(f"[bf2-status] run tasks not read: {type(exc).__name__}", file=sys.stderr)
            return None
        cache[run["id"]] = rows
        return rows

    def paused(self, run: Optional[dict]) -> dict:
        """source key -> (task id, reason) for the blocked or failed tasks of
        ``run`` (one bounded read, ``settle.RUN_TASKS``)."""
        if not run or not run.get("id"):
            return {}
        from neptune_memory.backfill import settle
        rows = self._run_tasks(run)
        return settle.paused_tasks(rows) if rows is not None else {}

    def stopped(self, run: Optional[dict]) -> dict:
        """source key -> the stopped task's id, state and own outcome
        (``settle.stopped_tasks``; the same read as :meth:`paused`), for the
        operator line and ``--json``."""
        if not run or not run.get("id"):
            return {}
        from neptune_memory.backfill import settle
        rows = self._run_tasks(run)
        return settle.stopped_tasks(rows) if rows is not None else {}

    def revoked(self, run: Optional[dict]) -> dict:
        """source key -> who/when/why for a newest run stopped by hand (the
        same read as :meth:`paused`). Empty otherwise."""
        if not run or not run.get("id") or not run.get("revoked"):
            return {}
        from neptune_memory.backfill import settle
        rows = self._run_tasks(run)
        return settle.revoked_tasks(rows) if rows is not None else {}

    def gate_waiting(self, run: Optional[dict], now: Optional[float] = None) -> dict:
        """source key -> ``{"task", "since"}`` for the gates of ``run`` that
        wait in backlog behind a finished work task, untouched past
        ``requeue.GATE_STALE_S`` (the same read as :meth:`paused`). Empty for a run stopped by hand."""
        if not run or not run.get("id") or run.get("revoked"):
            return {}
        rows = self._run_tasks(run)
        if rows is None:
            return {}
        import time as _time
        from neptune_memory.backfill import requeue
        got = requeue.stale_gates(rows, _time.time() if now is None else now)
        return {k: {"task": g["task"], "since": g["since"]} for k, g in got.items()}

    def revoked_counts(self, scope_iri, reg, run: Optional[dict], keys) -> dict:
        """source key -> ``{"enumerated", "covered"}`` of the list of items
        the newest run made before it was stopped by hand (the
        source read "0 items" after a stop). Read for those sources only,
        with that run's lists not skipped, and kept only when the list found
        is that run's own (``records.manifest_id``); never a verdict input."""
        if not run or not run.get("id") or not run.get("revoked") or not keys:
            return {}
        from neptune_memory.backfill import coverage, records, runs
        from neptune_memory.backfill.writer import GraphStore
        gs = GraphStore()
        skip = runs.revoked_ids(scope_iri) - {run["id"]}
        out = {}
        for s in reg.sources:
            key = s["source_key"]
            if key not in keys or s.get("enabled") is not True:
                continue
            ev = coverage.source_evidence(gs.read, gs.load_json, gs.resolve, scope_iri, s, skip)
            if ev.manifest is None or ev.manifest_iri != gs.resolve(
                    records.manifest_id(run["id"], key)):
                continue
            out[key] = {"enumerated": len(ev.manifest.units), "covered": len(ev.covered)}
        return out

    def requeue(self, scope_iri, run: Optional[dict]) -> dict:
        """What the requeue sweep decided for the run's stopped tasks
        (``requeue.view`` over this computer's requeue file and the same task
        read as :meth:`paused`). Empty without a run or a file."""
        if not run or not run.get("id"):
            return {}
        rows = self._run_tasks(run)
        if rows is None:
            return {}
        from neptune_memory.backfill import requeue
        try:
            return requeue.view(requeue.read_ledger(scope_iri), rows)
        except (OSError, ValueError):
            return {}

    def live(self, run: Optional[dict]) -> dict:
        """source key -> the live work task's heartbeat fields (the same read
        as :meth:`paused`)."""
        if not run or not run.get("id"):
            return {}
        return live_tasks(self._run_tasks(run))

    def item_log(self, task: str, key: str) -> Optional[str]:
        """The last line of the live attempt's own log (its run dir's
        ``output.log``, local) that names ``key``; None when there is none."""
        from neptune_memory import dispatch
        dirs = [x for x in dispatch.find_run_dirs(task) if dispatch.run_dir_alive(x)]
        if not dirs or not key:
            return None
        try:
            with open(dirs[-1] / "output.log", "rb") as fh:
                fh.seek(0, os.SEEK_END)
                fh.seek(max(0, fh.tell() - 65536))
                tail = fh.read().decode("utf-8", "replace").splitlines()
        except OSError:
            return None
        got = [x.strip() for x in tail if key in x]
        return got[-1][:300] if got else None

    def notify(self, scope_iri, kind, **kw):
        return notify.notify_local(scope_iri, kind, **kw)

    def worker_signin(self) -> Optional[dict]:
        """The running supervisor's sign-in failure record, or None (local files only, no graph)."""
        from neptune_memory.dispatch import supervisor_auth_failed, supervisor_running
        if not supervisor_running():
            return None
        return supervisor_auth_failed()

    def worker_too_old(self, run: Optional[dict]) -> list:
        """Ids of the newest run's backfill tasks queued for, or running on, a
        worker-supervisor that does not advertise ``backfill_v2`` in its
        ``supervisor.meta`` (``dispatch.running_supervisor_too_old_for_backfill_v2``). Empty when no such supervisor runs (no graph read then),
        without a run, or when the task read failed."""
        from neptune_memory import dispatch
        if not dispatch.running_supervisor_too_old_for_backfill_v2():
            return []
        if not run or not run.get("id"):
            return []
        rows = self._run_tasks(run)
        if rows is None:
            return []
        from neptune_memory.backfill import requeue
        return waiting_on_worker(rows, requeue.Deps().queued,
                                 lambda tid: bool(dispatch.list_active_entries(tid)))

    def rates(self) -> dict:
        """The rates learned on this computer (local, no graph)."""
        return local_status.read_rates()

    def workers(self) -> int:
        """How many tasks the supervisor runs at once (its config; the
        default when it cannot be read)."""
        try:
            from neptune_memory.config import get_supervisor_config
            n = get_supervisor_config().get("max_workers")
        except Exception:  # noqa: BLE001 — an estimate never fails the verb
            return DEFAULT_WORKERS
        return n if isinstance(n, int) and not isinstance(n, bool) and n >= 1 \
            else DEFAULT_WORKERS


def hb_parts(hb: Optional[dict]) -> Optional[tuple]:
    """``(n, exact)`` from a live heartbeat's ``parts=`` field, or None."""
    m = _HB_PARTS.match(str((hb or {}).get("parts") or ""))
    return (int(m.group(2)), not m.group(1)) if m else None


def _listed(ev, m) -> bool:
    """The source has a finished list of items: its manifest is exhausted,
    or, unchecked, the fast read of its list said so."""
    if m is not None:
        return bool(m.exhausted)
    return getattr(ev, "checked", True) is False and bool(getattr(ev, "exhausted", False)) \
        and _count(getattr(ev, "enumerated", None)) is not None


def project_estimate(rep: "Report", evidence: dict, d, live: Optional[dict] = None) -> dict:
    """The estimate over the sources of ``rep`` that are reading from a
    finished list of items. ``waiting_for_list``: the enabled
    sources with no list yet. A deps object without ``rates``/``workers`` (a
    test double) gets the seeds and the default worker count. ``live``: the
    live work tasks' heartbeat fields; one that counted its parts is
    estimated by part."""
    rows, waiting = [], []
    live = live or {}
    for r in rep.sources:
        ev = evidence.get(r["source_key"])
        m = getattr(ev, "manifest", None)
        if r.get("state") == "not started":
            waiting.append(r["source_key"])
        elif r.get("state") in ("reading", "waiting") and _listed(ev, m) \
                and r.get("recorded") is None \
                and int(r.get("covered") or 0) < int(r.get("enumerated") or 0):
            # Every item read but not yet checked (the gate) has nothing left
            # to estimate.
            rows.append((r["source_key"], int(r["enumerated"]), int(r.get("covered") or 0),
                         hb_parts(live.get(r["source_key"]))))
    learned = d.rates() if hasattr(d, "rates") else {}
    workers = d.workers() if hasattr(d, "workers") else DEFAULT_WORKERS
    est = estimate(rows, learned=learned, workers=workers)
    est["waiting_for_list"] = waiting
    return est


def budget_s(environ) -> int:
    raw = (environ or {}).get("NM_TEST_RUN_WALL_BUDGET_S")
    if raw:
        from neptune_memory.graph import _is_local_endpoint
        if _is_local_endpoint():
            try:
                return max(1, int(raw))
            except ValueError:
                pass
    return RUN_BUDGET_S


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise cli._Usage(message)


def _with_counts(revoked: dict, d, scope_iri, reg, run) -> dict:
    """``revoked`` with the stopped run's counts merged in. A
    failed read leaves the plain stopped line; a sign-in failure is still the
    CLI's exit 4, as for every other read."""
    try:
        counts = d.revoked_counts(scope_iri, reg, run, set(revoked)) or {}
    except Exception as exc:  # noqa: BLE001 — classified below
        from neptune_memory.backfill.owner_text import SIGNIN_AWS, translate
        if translate(cli._chain_text(exc)) == SIGNIN_AWS:
            raise
        print(f"[bf2-status] stopped run's counts not read: {type(exc).__name__}",
              file=sys.stderr)
        return revoked
    return {k: dict(v, **counts.get(k, {})) for k, v in revoked.items()}


def run_doc(run: Optional[dict]) -> Optional[dict]:
    """The current run as ``status --json`` names it:
    its key, scope id, start and whether it is settled; None without one."""
    if not run or not run.get("key"):
        return None
    return {"key": run.get("key"), "id": run.get("id"), "started": run.get("started"),
            "settled": bool(run.get("settled"))}


def run_line(run: Optional[dict]) -> Optional[str]:
    """``Run <key> started <time> UTC.``: the first text line, so the key
    ``revoke-run`` and ``pause`` take is shown; None without a run."""
    doc = run_doc(run)
    if doc is None:
        return None
    started = str(doc.get("started") or "").replace("T", " ")
    started = started[:16] if len(started) >= 16 else started
    return f"Run {doc['key']} started {started} UTC." if started else f"Run {doc['key']}."


def add_options(p) -> None:
    """The verb's own options (its parser and ``status --help``)."""
    g = p.add_mutually_exclusive_group()
    g.add_argument("--json", action="store_true", help="print the full report as JSON")
    g.add_argument("--diagnose", action="store_true", help="why each paused source is stuck")
    g.add_argument("--retry", metavar="TARGET", help="start <adapter>:<root_id> or one step "
                   "T-<hex> of the newest run again (on the assistant's session)")
    g.add_argument("--sync-job", action="store_true", help="print sync_job=<id|none|unknown>: "
                   "this computer's nm-<project_key>-sync job (read-only)")
    p.add_argument("--coverage", "--deep", dest="coverage", action="store_true",
                   help="check that every item read was saved in full now, also while a step "
                        "runs or after the run ended (slow on a large source)")
    p.add_argument("--list-projects", dest="list_projects", action="store_true",
                   help="list every backfill project in the graph with its newest run and "
                        "whether it is in progress, needs attention or completed, as JSON "
                        "(takes no --scope)")


#: ``--retry`` targets (design C15 grammar v3.4): a source key, or a task id.
_SOURCE_TARGET = re.compile(r"\A[a-z][a-z0-9-]*:[^\s:][^\s]*\Z")
_TASK_TARGET = re.compile(r"\A(?:task/)?T-[0-9a-f]{8}(?:[0-9a-f]{4})?\Z")
BAD_TARGET = ("Name a source as <family>:<name>, or one step as T- and its number, as the "
              "status names it. Nothing was changed.")
#: ``--retry`` from a terminal with no session file, when no session that
#: started this project's run has its run directory on this computer.
NO_PROJECT_SESSION = ("The assistant session that started this project's backfill does not run "
                      "on this computer, so the retry cannot be recorded here. Ask the assistant "
                      "in the project chat to retry it. Nothing was changed.")

#: The sessions that handed out a run's steps, newest first: Submit records
#: ``memory:dispatchedBy`` on each step (the session ``step`` ran on, or a
#: retry's). Raw openCypher: full IRIs (vocab constants).
DISPATCHERS = (
    f"MATCH (t:`{MEMORY_TASK}`)-[:`{DCTERMS_IS_PART_OF}`]->(r {{id: $run}}) "
    f"WHERE t.`{DCTERMS_TITLE}` STARTS WITH 'backfill-v2 ' "
    f"MATCH (t)-[e:`{MEMORY_DISPATCHED_BY}`]->(s) "
    f"RETURN s.id AS session, toString(e.`{DCTERMS_CREATED}`) AS at "
    f"ORDER BY at DESC LIMIT 50")
#: Newest runs whose dispatching sessions ``--retry`` looks at.
SESSION_RUNS = 3


def project_session(ctx: cli.Context, deps=None) -> Optional[str]:
    """The project's assistant session on this computer, for a ``--retry``
    run from a terminal with no session file (the
    11-16 retry had to ``cd`` into the session's run directory).

    The project's record of it is its newest runs' ``memory:dispatchedBy``
    edges; a session is used only when its run directory on this computer,
    ``<app data>/mcp-run/<id>/``, holds a session file with that same id
    (``session_identity.read_session_id``: ours, not a symlink, not writable
    by others). The file is read where it is, never copied. None when no
    such session is found."""
    from neptune_memory.backfill import runs, settle
    from neptune_memory.session_identity import read_session_id, short_id, valid_state_file_id
    d = deps if isinstance(deps, settle.RetryDeps) else settle.RetryDeps()
    root = cli.config_path(ctx.environ).parent / "mcp-run"
    if root.is_symlink():
        return None
    seen = set()
    for run in (d.read(runs.RUNS, {"sid": ctx.scope_iri}) or [])[:SESSION_RUNS]:
        for row in d.read(DISPATCHERS, {"run": run.get("id")}) or []:
            sid = str(row.get("session") or "").rsplit("/", 1)[-1]
            if sid in seen or not valid_state_file_id(sid):
                continue
            seen.add(sid)
            run_dir = root / short_id(sid)
            # The run directory itself, not only its state file, is the
            # session's own: a symlink there could point at another one's.
            if not run_dir.is_symlink() and read_session_id(run_dir) == short_id(sid):
                return short_id(sid)
    return None


def _retry(ctx: cli.Context, target: str, deps) -> int:
    """``status --retry <target>``: the owner's retry (R12, R27). The write
    is ``settle``'s; the form is checked before any graph read.
    With no session file in the current directory the write goes on the
    project's assistant session (:func:`project_session`), so the printed
    retry command works from the owner's own terminal."""
    from neptune_memory.backfill import answers
    out = ctx.out
    task = bool(_TASK_TARGET.match(target))
    if not task and not _SOURCE_TARGET.match(target):
        cli._say(out, BAD_TARGET)
        return cli.ERROR
    if not answers.session_id():
        # A terminal of the owner's own: the project's assistant
        # session on this computer, read where it is, else one plain line.
        sid = project_session(ctx, deps)
        if sid is None:
            cli._say(out, NO_PROJECT_SESSION)
            return cli.ERROR
        print(f"[bf2-status] retry: using the project's assistant session {sid} "
              f"(its run directory on this computer)", file=sys.stderr)
        cli._pin_session(sid)
        try:
            return _retry_on_session(ctx, target, deps, task)
        finally:
            cli._pin_session(None)
    return _retry_on_session(ctx, target, deps, task)


def _retry_on_session(ctx: cli.Context, target: str, deps, task: bool) -> int:
    from neptune_memory.backfill import settle
    out = ctx.out
    rd = deps if isinstance(deps, settle.RetryDeps) else settle.RetryDeps()
    # step's running-supervisor check, before any read or write:
    # both forms Submit tasks again.
    refused = settle.worker_too_old(rd, out)
    if refused is not None:
        return refused
    if task:
        n = settle.retry_task(ctx.scope_iri, target, deps=rd)
        if n is None:
            cli._say(out, settle.TASK_NOT_OURS)
            return cli.ERROR
        cli._say(out, settle.TASK_RETRIED if n else settle.TASK_NOT_WAITING)
        return cli.OK if n else cli.NEEDS_PERSON
    n = settle.retry(ctx.scope_iri, target, deps=rd)
    cli._say(out, settle.RETRIED.format(source=target, n=n) if n
             else settle.NOTHING_TO_RETRY.format(source=target))
    return cli.OK if n else cli.NEEDS_PERSON


def _project_key(ctx: cli.Context) -> str:
    """The project key a retry command names: ``--project``, else
    the key ``pin`` kept in this computer's status file, else a placeholder."""
    from neptune_memory.bootstrap_engine import PROJECT_KEY_RE
    key = getattr(ctx.args, "project", None)
    if not key:
        try:
            key = (local_status.read(ctx.scope_iri) or {}).get("project_key")
        except Exception:  # noqa: BLE001 — no readable file: the placeholder
            key = None
    return key if isinstance(key, str) and PROJECT_KEY_RE.match(key) else "<project_key>"


def _diagnose(ctx: cli.Context, rep: "Report", run, signin, d=None, held_old: int = 0) -> int:
    """``status --diagnose``: one cause line per stuck source (``diagnose``),
    the counts, then the retry command of each source a line sends there.
    ``held_old`` tasks held by an older running worker are a
    project cause: their lines come first and the counts never say "Nothing
    is stuck"."""
    from neptune_memory.backfill import diagnose as DG
    short = ctx.scope_iri.rsplit("/", 1)[-1]
    project = _project_key(ctx)
    got = DG.lines(rep, project=notify.project_name(ctx.scope_iri), signin=signin is not None,
                   aws_profile=os.environ.get("AWS_PROFILE") or "default")
    if rep.cause != "needs-migration":
        # This computer's scheduled jobs for the project (R43): project causes,
        # so the counts below never say "Nothing is stuck" without them.
        got += DG.sync_lines(project, ctx.environ)
    if run_line(run):
        cli._say(ctx.out, run_line(run))
    for line in too_old_lines(held_old) if held_old else ():
        cli._say(ctx.out, line)
    for cause, task, line in got:
        print(f"[bf2-diagnose] cause={cause} task={task}", file=sys.stderr)
        cli._say(ctx.out, line)
    for r in rep.sources:
        lv = r.get("live") or {}
        if lv.get("stalled"):
            # Live but stalled: the item in hand and its last log line.
            cur = lv.get("current")
            log = d.item_log(lv.get("task"), cur) if cur and hasattr(d, "item_log") else None
            print(f"[bf2-diagnose] stalled task={lv.get('task')} item={cur} log={log!r}",
                  file=sys.stderr)
            cli._say(ctx.out, DG.stalled_line(r["source_key"], duration_text(lv["gap_s"]),
                                              cur, log))
    stuck = {r["source_key"]: c for r in rep.sources
             if (c := DG.cause_of(r, over_budget=rep.over_budget))}
    cli._say(ctx.out, DG.counts_line(rep, len(stuck),
                                     project_cause=len(got) > len(stuck) or held_old > 0))
    for key, cause in stuck.items():
        if DG.RETRY_BELOW in DG.CAUSES[cause]:
            # Owner lines carry no graph id (cli._say refuses one): stdout
            # names the project by its key, stderr the scope id.
            cli._say(ctx.out, f"Retry {key}: {RETRY_CMD} --project {project} --retry {key}")
            from neptune_memory.backfill import switch
            # Or keep the project going without it.
            cli._say(ctx.out, f"Or disable {key}: {switch.command('disable', project, key)}")
            print(f"[bf2-diagnose] retry: {RETRY_CMD} --scope {short} --retry {key}",
                  file=sys.stderr)
    if any(DG.STEP_BELOW in DG.CAUSES[c] for c in stuck.values()):
        # A source with nothing stopped to retry (needs repair, stopped by
        # hand): the project's next run reads what is not counted.
        # ``step`` resumes an unsettled run, else starts the next one
        # (runs.next_run_key).
        cli._say(ctx.out, f"Start or resume the run: {STEP_CMD} --project {project}")
        print(f"[bf2-diagnose] start: {STEP_CMD} --scope {short}", file=sys.stderr)
    if rep.exit_code == cli.PAUSED_SIGNIN:
        return rep.exit_code
    return cli.NEEDS_PERSON if got or held_old else rep.exit_code


RETRY_CMD = "~/.local/bin/neptune-memory-backfill status"
#: The command that starts (or resumes) the project's run (ops doc §4).
STEP_CMD = "~/.local/bin/neptune-memory-backfill step"
#: Under a paused source: what the owner can do, as
#: exact commands. A paused source is retried, or switched off so the rest of
#: the project goes on without it.
PAUSE_COMMANDS = "  Retry it: {retry}; or disable it: {disable}"
#: Under a source the owner switched off.
ENABLE_COMMAND = "  To read it again: {enable}"


def _retry_command(project: str, key: str) -> str:
    return f"{RETRY_CMD} --project {project} --retry {key}"


def command_lines(row: dict, entry: Optional[dict], project: str) -> list:
    """The exact commands under one source's status line: for a paused
    source, retry it or disable it; for one the owner switched off, enable it.
    Each passes owner_text_ok, or nothing is added."""
    from neptune_memory.backfill import switch
    from neptune_memory.backfill.owner_text import owner_text_ok
    key = row["source_key"]
    if row.get("state") == "blocked" and row.get("blocked_task"):
        retry, off = _retry_command(project, key), switch.command("disable", project, key)
        lines = [PAUSE_COMMANDS.format(retry=retry, disable=off)]
    elif row.get("state") == "off" and (entry or {}).get("disabled") == "decision":
        lines = [ENABLE_COMMAND.format(enable=switch.command("enable", project, key))]
    else:
        return []
    return [ln for ln in lines if owner_text_ok(ln)]


def with_commands(lines: list, rep: "Report", reg, project: str) -> list:
    """``lines`` with :func:`command_lines` after each source's own line."""
    entries = {s["source_key"]: s for s in getattr(reg, "sources", [])}
    out = list(lines)
    for r in rep.sources:
        extra = command_lines(r, entries.get(r["source_key"]), project)
        at = next((i for i, ln in enumerate(out) if ln.startswith(f"{r['source_key']}: ")), None)
        if extra and at is not None:
            out[at + 1:at + 1] = extra
    return out


# ── the app's Retry button (Kiro Crew panel) ───────────────────

#: The stop kinds (``requeue.kind``) status words with a ``requeue.STEPS`` fix
#: that is a retry, while the requeue sweep has not decided on the stop: a
#: person's cause (``config``, ``failed``), another run reading the source
#: (``other-run``) and a crash (``crash``). Not ``auth`` (sign in first) and
#: not ``requeue`` (a transient, timeout or lost stop the sweep starts again
#: on its own). A ``crash`` is offered before the sweep decides although the
#: sweep starts a crash that made progress again on its own (review-2 N1): the
#: overlap is harmless, since a Retry moves the task to backlog and the sweep
#: skips a task that is no longer stopped.
RETRY_KINDS = frozenset({"config", "failed", "other-run", "crash"})
#: The sweep's reasons for leaving a stop to a person (``requeue.STEPS``) whose
#: step is a retry. Not ``auth``, ``consent`` or ``over-budget``.
RETRY_WHYS = frozenset({"config", "failed", "other-run", "crash", "cap", "no-age"})
#: ``diagnose.cause_of`` causes never offered a Retry, whatever the kind: a
#: torn node (no repair exists; owner ruling), a sign-in, and the causes whose
#: fix is something else (a rewritten history, the assistant's settings).
NOT_RETRY_CAUSES = frozenset({"torn-node", "auth-expired", "history-rewritten",
                              "construer-config", "run-outside-window", "consent-expired"})
#: The stderr prefix of one offer (a JSON object follows); the Kiro Crew app
#: reads it (``nmcore.backfill_retry_offers``).
RETRY_OFFER = "[bf2-status] retry-offer "
#: The held item in a needs-a-person outcome (``executor.NEEDS_PERSON_FIRST``).
_FIRST_HELD = re.compile(r"; the first is (\S+): (.+)\Z", re.S)
OFFER_TEXT_MAX = 400


def retry_offer(row: dict, *, over_budget: bool = False) -> Optional[dict]:
    """The Retry the app offers for one ``status`` source row, or None.

    Offered only for a source paused on a stopped step (state ``blocked`` with
    ``blocked_task``: the rows :func:`command_lines` gives a "Retry it" line)
    whose fix is a retry: the requeue sweep left it for a person for a reason
    in :data:`RETRY_WHYS`, or, with no decision of the sweep, its stop kind is
    in :data:`RETRY_KINDS` (the classification ``evaluate`` words the line
    with). Never for a cause in :data:`NOT_RETRY_CAUSES`. A running, waiting, done,
    revoked or not-started source is never ``blocked`` here. The offer carries
    the outcome and, for a needs-a-person stop, the first held item and why."""
    if row.get("state") != "blocked" or not row.get("blocked_task"):
        return None
    key = row["source_key"]
    outcome = str(row.get("blocked_outcome") or "")
    from neptune_memory.backfill import diagnose
    from neptune_memory.backfill import requeue as RQ
    from neptune_memory.backfill import verdict as V
    rq = row.get("requeue") or {}
    if rq.get("state") == "needs a person":
        if rq.get("why") not in RETRY_WHYS:
            return None
    elif RQ.kind(row.get("blocked_status") or "blocked", outcome)[0] not in RETRY_KINDS:
        return None
    cause = diagnose.cause_of(row, over_budget=over_budget)
    if cause in NOT_RETRY_CAUSES:
        return None
    reason = V.parse_outcome(outcome)[1].strip()
    m = _FIRST_HELD.search(reason)
    item, why = (m.group(1), m.group(2)) if m else (None, reason)
    return {"source": key, "status": row.get("blocked_status") or "blocked", "cause": cause,
            "outcome": outcome[:OFFER_TEXT_MAX],
            "item": item[:OFFER_TEXT_MAX] if item else None,
            "reason": why.strip().rstrip(".")[:OFFER_TEXT_MAX]}


def retry_offers(rep: "Report", *, held: bool = False, signin: bool = False) -> list:
    """:func:`retry_offer` for every source of ``rep``; none while the project
    is paused by its owner or the background worker cannot sign in."""
    if held or signin:
        return []
    return [o for o in (retry_offer(r, over_budget=rep.over_budget) for r in rep.sources) if o]


# ── status --list-projects (Kiro Crew panel) ───────────────────

#: Most run rows the project list reads (newest first, graph-wide).
PROJECT_RUNS_LIMIT = 2000
#: Most task rows of the newest runs the project list reads.
PROJECT_TASKS_LIMIT = 5000
#: Every backfill project's runs with work: a scope with a pinned procedure
#: (``memory:project_key``), its ``run:`` scopes, and each run's count of
#: ``backfill-v2`` tasks. One read, no per-project read.
PROJECT_RUNS = (
    f"MATCH (proc:`{MEMORY_PROCEDURE}`)-[:`{DCTERMS_IS_PART_OF}`]->(p) "
    f"WHERE proc.`{MEMORY_PROJECT_KEY}` IS NOT NULL "
    f"WITH DISTINCT p, proc.`{MEMORY_PROJECT_KEY}` AS key "
    f"MATCH (r)-[:`{MEMORY_CONTEXT_SCOPE}`]->(p) WHERE r.`{RDFS_LABEL}` STARTS WITH 'run:' "
    f"MATCH (t:`{MEMORY_TASK}`)-[:`{DCTERMS_IS_PART_OF}`]->(r) "
    f"WHERE t.`{DCTERMS_TITLE}` STARTS WITH 'backfill-v2 ' "
    f"RETURN p.id AS scope, key, r.id AS run, r.`{RDFS_LABEL}` AS label, "
    f"toString(r.`{DCTERMS_CREATED}`) AS created, count(t) AS tasks "
    f"ORDER BY created DESC LIMIT {PROJECT_RUNS_LIMIT}")
#: The ``backfill-v2`` tasks of the given runs with their id, status, outcome
#: and attempt (``settle.RUN_TASKS``'s rows, for many runs in one read; the
#: id and attempt match a stop to the requeue sweep's decision, review-2 S2).
PROJECT_TASKS = (
    f"UNWIND $runs AS rid "
    f"MATCH (t:`{MEMORY_TASK}`)-[:`{DCTERMS_IS_PART_OF}`]->(r {{id: rid}}) "
    f"WHERE t.`{DCTERMS_TITLE}` STARTS WITH 'backfill-v2 ' "
    f"OPTIONAL MATCH (t)-[:`{MEMORY_STATUS}`]->(s) "
    f"RETURN rid AS run, t.id AS id, t.`{DCTERMS_TITLE}` AS title, s.id AS status, "
    f"t.`{MEMORY_OUTCOME}` AS outcome, t.`{MEMORY_DISPATCH_GEN}` AS gen "
    f"LIMIT {PROJECT_TASKS_LIMIT}")
#: The project list's groups, in the order the app shows them.
GROUPS = ("in progress", "needs attention", "completed")
#: Words of a stopped step's outcome shown as a needs-attention reason.
REASON_WORDS = 8
_STATUS_V = "http://aws.amazon.com/neptune/memory/vocab#status-"


#: Most characters of a needs-attention reason (review-2 S6: one "word" of an
#: outcome can be 600 characters with no space).
REASON_CHARS = 120
#: Most runs of one PROJECT_TASKS read (review-2 S3): the read's LIMIT is
#: global, so fewer runs per read leave fewer runs with no rows.
PROJECT_TASKS_RUNS = 50
#: The reason of a project whose newest run's steps were not all read.
STEPS_NOT_READ = "steps not read"
#: The reason of a project whose only stops the requeue sweep starts again.
RESTARTS = "{source} starts again on its own"


def _short(text: str) -> str:
    words = text.split()
    out = " ".join(words[:REASON_WORDS])
    cut = len(words) > REASON_WORDS or len(out) > REASON_CHARS
    return out[:REASON_CHARS].rstrip() + (" ..." if cut else "")


def _restarts(st: str, out: str, decided: Optional[str]) -> bool:
    """Whether the requeue sweep starts this stopped task again on its own
    (review-2 S2), by the rule ``retry_offer`` applies: the sweep's decision
    on this computer (``decided``, a ``requeue.view`` state: ``waiting`` yes,
    ``needs a person`` no), else a blocked task of a requeue class
    (``requeue.kind``). The outcome's attempt count is display only (the
    sweep counts attempts in its own file), so it is not read here."""
    from neptune_memory.backfill import requeue as RQ
    if decided in ("waiting", "needs a person"):
        return decided == "waiting"
    return st == "blocked" and RQ.kind(st, out)[0] == "requeue"


def project_group(rows: list, view: Optional[dict] = None) -> tuple:
    """(group, reason) of a project from its newest run's task rows (pure).

    ``needs attention``: the run was stopped by hand (a task superseded with
    ``runs.REVOKED_PREFIX``), or a work or gate task is blocked or failed (a
    paused source; the work task's outcome wins, its first words are the
    reason) and the requeue sweep does not start it again on its own
    (:func:`_restarts` over ``view``, the sweep's ``requeue.view`` for these
    rows on this computer; such a stop is ``in progress``, :data:`RESTARTS`).
    Else ``in progress`` while any task is not done or superseded (queued,
    active, or with no status yet), else ``completed``. No rows (the run's
    steps were not read) is ``in progress``, :data:`STEPS_NOT_READ`, never
    ``completed``. A stopped step outranks a running one: a paused source
    waits for a person while the others read."""
    from neptune_memory.backfill import runs as RUNS
    from neptune_memory.backfill import verdict as V
    from neptune_memory.backfill.owner_text import owner_text_ok
    decided = {x.get("task"): x.get("state") for x in (view or {}).values()}
    states, again_ids = [], set()
    for r in rows:
        st = str(r.get("status") or "")
        x = (st[len(_STATUS_V):] if st.startswith(_STATUS_V) else "",
             str(r.get("title") or ""), str(r.get("outcome") or ""))
        states.append(x)
        if x[0] in ("blocked", "failed") and _restarts(x[0], x[2], decided.get(r.get("id"))):
            again_ids.add(len(states) - 1)
    if not states:
        return "in progress", STEPS_NOT_READ
    if any(st == "superseded" and out.startswith(RUNS.REVOKED_PREFIX) for st, _t, out in states):
        return "needs attention", "stopped by hand"
    order = (lambda x: 0 if x[1].startswith(V.TITLE_PREFIX + "work") else 1)
    stops = [(i, x) for i, x in enumerate(states) if x[0] in ("blocked", "failed")]
    stopped = sorted((x for i, x in stops if i not in again_ids), key=order)
    again = sorted((x for i, x in stops if i in again_ids), key=order)
    if stopped:
        st, title, out = stopped[0]
        source = title[len(V.TITLE_PREFIX):].partition(": ")[2] or "a source"
        words = _short(V.parse_outcome(out)[1].strip())
        reason = f"{source} {st}" + (f": {words}" if words else "")
        return "needs attention", reason if owner_text_ok(reason) else f"{source} {st}"
    if again:
        source = again[0][1][len(V.TITLE_PREFIX):].partition(": ")[2] or "a source"
        reason = RESTARTS.format(source=source)
        return "in progress", reason if owner_text_ok(reason) else None
    if any(st not in ("done", "superseded") for st, _t, _o in states):
        return "in progress", None
    return "completed", None


def list_projects(read, ledger=None) -> dict:
    """``status --list-projects``: every backfill project in the graph with its
    newest run's key, start and :func:`project_group`, from two reads
    (:data:`PROJECT_RUNS`, :data:`PROJECT_TASKS`). A scope pinned under two
    keys is left out (named on stderr); a repair run is never the newest.
    ``ledger``: scope iri -> this computer's requeue file
    (``requeue.read_ledger``), so a stop the sweep left for a person reads
    needs attention; None (or a failed read) groups by the stop's kind."""
    rows = read(PROJECT_RUNS, {}) or []
    keys: dict = {}
    newest: dict = {}
    for r in rows:
        scope, key, label = str(r.get("scope") or ""), r.get("key"), str(r.get("label") or "")
        if not scope or not isinstance(key, str) or not r.get("run"):
            continue
        keys.setdefault(scope, set()).add(key)
        run_key = label.rsplit(":", 1)[-1]
        if scope not in newest and not run_key.startswith("repair-"):
            newest[scope] = {"run": str(r["run"]), "run_key": run_key,
                             "run_started": str(r.get("created") or "")}
    for scope in [s for s, k in keys.items() if len(k) > 1]:
        print(f"[bf2-status] project list: {scope} is pinned under {len(keys[scope])} keys; "
              f"left out", file=sys.stderr)
        newest.pop(scope, None)
    tasks: dict = {}
    cut: set = set()
    runs = [v["run"] for v in newest.values()]
    for at in range(0, len(runs), PROJECT_TASKS_RUNS):
        # Review-2 S3: the LIMIT is per read; a read that reaches it may have
        # left out rows of any of its runs, so none of them reads completed.
        chunk = runs[at:at + PROJECT_TASKS_RUNS]
        got = read(PROJECT_TASKS, {"runs": chunk}) or []
        if len(got) >= PROJECT_TASKS_LIMIT:
            cut.update(chunk)
        for t in got:
            tasks.setdefault(str(t.get("run") or ""), []).append(t)
    out = []
    from neptune_memory.backfill import requeue as RQ
    for scope, v in newest.items():
        mine = tasks.get(v["run"], [])
        view = None
        if ledger is not None and mine:
            try:
                view = RQ.view(ledger(scope), mine)
            except (OSError, ValueError, TypeError, AttributeError):
                view = None
        group, reason = project_group(mine, view)
        if v["run"] in cut and group == "completed":
            group, reason = "in progress", STEPS_NOT_READ
        out.append({"project_key": next(iter(keys[scope])), "scope": scope.rsplit("/", 1)[-1],
                    "run_key": v["run_key"], "run_started": v["run_started"],
                    "group": group, "reason": reason})
    out.sort(key=lambda p: p["run_started"], reverse=True)
    out.sort(key=lambda p: GROUPS.index(p["group"]))  # stable: newest first in each group
    return {"projects": out, "truncated": len(rows) >= PROJECT_RUNS_LIMIT or bool(cut)}


def _scopeless(extra) -> bool:
    """``status --list-projects`` runs with neither ``--scope`` nor ``--project``."""
    return "--list-projects" in list(extra or [])


def _live_and_clock(rep: "Report", est: Optional[dict], run, d,
                    live: Optional[dict] = None) -> None:
    """Each reading source's ``live`` object from its work task's heartbeat,
    and each estimate row's ``clock_s_per_unit``: the run's time so far over
    the items it read, beside the learned rate. ``live``: the
    heartbeat fields already read (the handler reads them once)."""
    if live is None:
        live = d.live(run) if hasattr(d, "live") else {}
    learned = d.rates() if hasattr(d, "rates") else {}
    for r in rep.sources:
        hb = live.get(r["source_key"])
        if hb and r.get("state") == "reading":
            r["live"] = stall(r, hb, learned)
    age = _age_s((run or {}).get("started"), None) if (run or {}).get("started") else None
    for s in (est or {}).get("sources", []):
        if age and age > 0 and s["covered"]:
            s["clock_s_per_unit"] = age / s["covered"]


def _nested(scope_iri: str, d) -> Optional[dict]:
    """A project set up inside, or above, another backfill project by an
    older version: ``{relation, line}`` with the owner line, or None.
    Reported only; nothing is removed, and a failed read never fails status."""
    if not hasattr(d, "nested_project"):
        return None
    try:
        hit = d.nested_project(scope_iri)
    except Exception as exc:  # noqa: BLE001 — a report line never fails the verb
        print(f"[bf2-status] nested-project check not read: {type(exc).__name__}",
              file=sys.stderr)
        return None
    if hit is None:
        return None
    print(registry.nested_detail("status", hit), file=sys.stderr)
    return {"relation": hit.get("relation"),
            "line": registry.nested_line(hit, status=True)}


def _say_now(out, line: str) -> None:
    """One owner line, flushed: status streams its lines (§4 B)."""
    cli._say(out, line)
    flush = getattr(out, "flush", None)
    if flush is not None:
        flush()


def _err(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _signin_or(exc: BaseException) -> None:
    """Re-raise a sign-in failure (the CLI's exit 4); any other is reported."""
    from neptune_memory.backfill.owner_text import SIGNIN_AWS, translate
    if translate(cli._chain_text(exc)) == SIGNIN_AWS:
        raise exc


#: The verdicts settle records that :func:`from_record` shows; any other
#: (``off`` at settle, a value from a newer writer) is checked instead.
RECORDED_VERDICTS = ("done", "incomplete", "blocked")


def _run_tail(iri) -> str:
    """The run scope's own id (``S-...``), so a full IRI and a short
    ``scope/S-...`` name compare equal."""
    return str(iri or "").rstrip("/").rsplit("/", 1)[-1]


#: The run numbers settle records per source (``body["numbers"]``) beside its
#: verdict: what ``status --json`` reports after a full check, so a settled
#: run's row keeps them without the check.
NUMBER_FIELDS = ("fetched", "construer_calls", "tokens", "retried", "low_yield")


def record_numbers(row: dict) -> dict:
    """A report row's run numbers as settle records them: the
    :data:`NUMBER_FIELDS` and the non-zero gating counters."""
    low = row.get("low_yield") if isinstance(row.get("low_yield"), dict) else {}
    return {"fetched": int(row.get("fetched") or 0),
            "construer_calls": int(row.get("construer_calls") or 0),
            "tokens": int(row.get("tokens") or 0),
            "retried": int(low.get("retried") or 0),
            "low_yield": int(low.get("empty") or 0),
            "counters": {c: int(v) for c, v in (row.get("counters") or {}).items()
                         if c in GATING and v}}


def _recorded_numbers(body: dict, key: str) -> Optional[dict]:
    """``key``'s recorded run numbers, or None when the record has none (a
    record written before revision 2, or numbers dropped for size) or any of
    them is not a count: a number status has not read is never shown as 0."""
    nums = (body.get("numbers") or {}).get(key) if isinstance(body.get("numbers"), dict) \
        else None
    if not isinstance(nums, dict) or not isinstance(nums.get("counters"), dict):
        return None
    out = {f: _count(nums.get(f)) for f in NUMBER_FIELDS}
    counters = {c: _count(v) for c, v in nums["counters"].items() if c in GATING}
    if None in out.values() or None in counters.values():
        return None
    return dict(out, counters=counters)


def from_record(body: dict, key: str, *, run: Optional[dict] = None,
                registered: Optional[dict] = None) -> Optional[SourceEvidence]:
    """The unchecked evidence of ``key`` from a settled run's status record
    (settle's body), or None when the record cannot answer for it, so the
    coverage check decides:

    * the record does not name the source. With ``done_omitted`` settle
      dropped the done sources from a long body, so an absent key may be a
      done source or one registered after that settle; it is never read as
      done.
    * ``run`` is given and the record describes another run (``body["run"]``
      is not ``run["id"]``): a revoked run is settled before settle reports
      it, so the body may be an older run's.
    * ``registered`` (the source's registry entry) moved after the record was
      written: its ``checked_at`` (the watermark compare-and-set's time) is
      newer than the body's ``updated``, or the body has no ``updated`` to
      compare.
    * the verdict is not one of :data:`RECORDED_VERDICTS`.
    * the record has no run numbers for the source (:func:`_recorded_numbers`):
      ``fetched``, model calls, tokens and the counters would read 0, which
      is not what the run did."""
    verdicts = body.get("sources") or {}
    verdict = verdicts.get(key)
    if verdict is None or str(verdict) not in RECORDED_VERDICTS:
        return None
    if run is not None and (not _run_tail(run.get("id"))
                            or _run_tail(body.get("run")) != _run_tail(run.get("id"))):
        return None
    checked_at = (registered or {}).get("checked_at")
    if checked_at:
        # settle writes ``updated`` to the second and the compare-and-set
        # stamps ``checked_at`` to the millisecond, so a gate's settle in the
        # same second reads up to 1 s "older" than its own watermark move.
        age = _age_s(checked_at, body.get("updated")) if body.get("updated") else None
        if age is None or age <= -1.0:
            return None
    nums = _recorded_numbers(body, key)
    if nums is None:
        return None
    c, n = (list((body.get("counts") or {}).get(key) or []) + [None, None])[:2]
    return SourceEvidence(checked=False, recorded=str(verdict), read=_count(c),
                          enumerated=_count(n), exhausted=True, **nums)


def _blocks(lines: list, keys) -> tuple:
    """(the lines of the sources ``keys`` with their indented notes and
    commands, every other line), in order."""
    mine, rest, inside = [], [], False
    for ln in lines:
        if any(ln.startswith(f"{k}: ") for k in keys):
            inside = True
            mine.append(ln)
        elif inside and ln.startswith("  "):
            mine.append(ln)
        else:
            inside = False
            rest.append(ln)
    return mine, rest


def handler(ctx: cli.Context, *, deps: Deps = None) -> int:
    """``status``: the fast lines first, flushed (the run, each source's task
    line and the fix command, the items read), then, only when it can change
    the verdict, the batched coverage check (:func:`coverage_plan`;
    ``--coverage`` forces it), with progress lines on stderr."""
    out, d = ctx.out, deps or Deps()
    p = _Parser(prog=f"{cli.PROG} status", add_help=False)
    add_options(p)
    try:
        a = p.parse_args(ctx.extra)
    except cli._Usage:
        cli._say(out, cli.USAGE)
        return cli.ERROR
    if a.retry is not None:
        return _retry(ctx, a.retry, deps)
    if a.sync_job:
        # The daily sync job (R43): a read of KiroCrew's job store only, no
        # graph read. Printed as data for the enable-sync SOP, not owner text.
        from neptune_memory.backfill import sync_job
        key = _project_key(ctx)
        print(sync_job.job_line(key, ctx.environ) if key != "<project_key>"
              else "sync_job=unknown", file=out)
        return cli.OK
    if a.list_projects:
        # The Kiro Crew panel's project list: two graph reads, no scope.
        from neptune_memory.backfill import requeue as RQ
        print(json.dumps(list_projects(d.list_read, ledger=RQ.read_ledger), sort_keys=True),
              file=out)
        return cli.OK
    if ctx.scope_iri is None:
        cli._say(out, cli.USAGE)
        return cli.ERROR
    stream = not a.json and not a.diagnose
    reg = d.read_registry(ctx.scope_iri)
    run = d.run(ctx.scope_iri)
    if stream and run_line(run):
        _say_now(out, run_line(run))
    rows = d._run_tasks(run) if run and run.get("id") and hasattr(d, "_run_tasks") else None
    for line in task_lines(rows):
        # Each step of the run with its own state and outcome (operator
        # detail: ids), before anything slow (§4 B, §5.1).
        _err(line)
    paused = d.paused(run) if hasattr(d, "paused") else {}
    revoked = d.revoked(run) if hasattr(d, "revoked") else {}
    stopped = d.stopped(run) if hasattr(d, "stopped") else {}
    requeued = d.requeue(ctx.scope_iri, run) if hasattr(d, "requeue") else {}
    gates = d.gate_waiting(run) if hasattr(d, "gate_waiting") else {}
    try:
        live = d.live(run) if hasattr(d, "live") else {}
    except Exception as exc:  # noqa: BLE001 — a live reading never fails the verb
        print(f"[bf2-status] live attempts not read: {type(exc).__name__}", file=sys.stderr)
        live = None
    to_check, skipped = coverage_plan(reg, run, rows, forced=a.coverage)
    evidence: dict = {}
    if any(w == "settled" for w in skipped.values()):
        body = None
        try:
            body = d.recorded(ctx.scope_iri) if hasattr(d, "recorded") else None
        except Exception as exc:  # noqa: BLE001 — classified below
            _signin_or(exc)
            _err(f"[bf2-status] status record not read: {type(exc).__name__}")
        entries = {x.get("source_key"): x for x in getattr(reg, "sources", [])}
        for k in [k for k, w in skipped.items() if w == "settled"]:
            ev = from_record(body, k, run=run, registered=entries.get(k)) if body else None
            if ev is None:
                # No record of it: the check decides, as before (§4 A).
                to_check.add(k)
                skipped.pop(k)
            else:
                evidence[k] = ev
    fast_keys = [k for k in (*skipped, *sorted(to_check)) if k not in evidence]
    if fast_keys and hasattr(d, "progress"):
        count = {k for k, w in skipped.items() if w == "running" and k not in (live or {})}
        read_ok = True
        try:
            got = d.progress(ctx.scope_iri, reg, run, live=live or {}, count=count) or {}
        except Exception as exc:  # noqa: BLE001 — classified below
            _signin_or(exc)
            _err(f"[bf2-status] items read not read: {type(exc).__name__}")
            got = {}
            read_ok = False
        for k in fast_keys:
            evidence[k] = got.get(k) or SourceEvidence(checked=False)
        queued = _queued_work(rows) if read_ok else set()
        for k in [k for k, w in skipped.items() if w == "running"]:
            # Review-2 S1: only for a queued work task (backlog, ready). An
            # active one reads on its own list (its heartbeat comes soon),
            # and a failed fast read says nothing about the list: both keep
            # the unchecked row, never the slow check's "done".
            if k in queued and evidence[k].enumerated is None:
                # Review S2: the newest run's work task is queued (or just
                # claimed) and has made no list of its own yet, so its fast
                # reads would say "not started yet" for a source an earlier
                # run may have read in full. The check decides, on the newest
                # list there is, as status did before this was fast: a
                # finished source does not turn into "needs a person" while
                # the next run waits, and nothing reads done without a check.
                skipped.pop(k)
                to_check.add(k)
                evidence.pop(k)
    if revoked and hasattr(d, "revoked_counts"):
        revoked = _with_counts(revoked, d, ctx.scope_iri, reg, run)
    project = _project_key(ctx)
    try:
        held = local_status.paused(ctx.scope_iri)
    except (OSError, ValueError):
        held = None
    from neptune_memory.backfill.pause import PAUSED
    nested = None
    printed: set = set()
    offered: set = set()
    noted = False
    # Read before the check (local files only): the early Retry offers below
    # need it as the final ones do (review-2 S4).
    signin = d.worker_signin() if hasattr(d, "worker_signin") else None

    def report(ev):
        return evaluate(reg, ev, run=run, budget_s=budget_s(os.environ), paused=paused,
                        revoked=revoked, stopped=stopped, requeue=requeued, gate_waiting=gates)

    def save(rep, keep=frozenset()):
        rows = [{k: r.get(k) for k in ("source_key", "verdict", "covered", "enumerated")}
                for r in rep.sources]
        if keep:
            # Review S7: the sources about to be checked keep the file's
            # previous row (their fast reads have no count of covered items,
            # so this answer would say 0 of N); with none, covered is unknown.
            try:
                prev = {x.get("source_key"): x for x in
                        (local_status.read(ctx.scope_iri) or {}).get("sources") or []
                        if isinstance(x, dict)}
            except (OSError, ValueError, AttributeError):
                prev = {}
            rows = [(prev.get(r["source_key"]) or dict(r, covered=None))
                    if r["source_key"] in keep else r for r in rows]
        local_status.update(ctx.scope_iri, verdict=rep.verdict, cause=rep.cause, sources=rows)

    if to_check:
        # The fast lines, before the slow check (§4 B): the run (above), the
        # pause and nesting notes, and each source the check leaves alone.
        nested = _nested(ctx.scope_iri, d)
        rep1 = report(evidence)
        if stream:
            for line in ([PAUSED] if held else []) + ([nested["line"]] if nested else []):
                _say_now(out, line)
            noted = True
            est1 = None
            try:
                est1 = project_estimate(rep1, evidence, d, live=live)
            except Exception:  # noqa: BLE001 — an estimate never fails the verb
                pass
            try:
                # Review S1: a running source printed here keeps its live
                # words (the heartbeat's pace and stall warning), as on the
                # path with no check.
                _live_and_clock(rep1, est1, run, d, live=live or {})
            except Exception as exc:  # noqa: BLE001 — a live reading never fails the verb
                _err(f"[bf2-status] live attempts not read: {type(exc).__name__}")
            mine, _rest = _blocks(with_commands(owner_lines(rep1, est1), rep1, reg, project),
                                  skipped)
            for line in mine:
                _say_now(out, line)
            printed = set(skipped)
            # Review-2 S4: a paused source is never checked, so its Retry
            # offer is known now; printed before the check, so a status the
            # app's timeout cuts during the check still offers it.
            for o in retry_offers(rep1, held=bool(held), signin=signin is not None):
                if o["source"] not in to_check:
                    print(RETRY_OFFER + json.dumps(o, sort_keys=True), file=sys.stderr)
                    offered.add(o["source"])
            sys.stderr.flush()
        # The local status file holds this answer until the check ends, so a
        # status killed during the check does not leave an older one (§5.7).
        save(rep1, keep=frozenset(to_check))
        _err(f"[bf2-status] checking coverage of {len(to_check)} source(s): "
             f"{', '.join(sorted(to_check))}")
        from neptune_memory.backfill import coverage
        kw = {"keys": set(to_check), "progress": coverage.Progress}
        if run and run.get("id"):
            kw["newest_run"] = run["id"]
        got = d.evidence(ctx.scope_iri, reg, **kw)
        for k in to_check:
            # A checked source is its check's answer only: none is "not
            # started", as before (the fast counts are never kept for it).
            evidence.pop(k, None)
            if k in got:
                evidence[k] = got[k]
    else:
        nested = _nested(ctx.scope_iri, d)
    rep = report(evidence)
    if signin is not None:
        # A worker that cannot sign in reads nothing, however the
        # evidence looks; a finished project stays done.
        from neptune_memory.backfill.step import signin_detail
        print(f"[bf2-status] {signin_detail(signin)}", file=sys.stderr)
        if rep.verdict != "done":
            rep = dataclasses.replace(rep, exit_code=cli.PAUSED_SIGNIN,
                                      lines=[WORKER_SIGNIN] + list(rep.lines))
    held_old = d.worker_too_old(run) if hasattr(d, "worker_too_old") else []
    if held_old:
        # An older running supervisor claims
        # these tasks with its own checkout's code, which this one cannot
        # change, so status says so. A person must restart it: exit 3, the
        # code of every other "needs a person" state, also for a project
        # that reads done; a sign-in pause keeps its exit 4.
        print(f"[bf2-status] the running worker-supervisor does not advertise backfill v2 "
              f"(supervisor.meta has no backfill_v2) and holds {len(held_old)} backfill "
              f"task(s) of run {(run or {}).get('key')}: {', '.join(map(str, held_old[:5]))}; "
              f"restart it from the updated checkout", file=sys.stderr)
        code = rep.exit_code if rep.exit_code == cli.PAUSED_SIGNIN else cli.NEEDS_PERSON
        rep = dataclasses.replace(rep, exit_code=code,
                                  lines=too_old_lines(len(held_old)) + list(rep.lines))
    try:
        est = project_estimate(rep, evidence, d, live=live)
    except Exception as exc:  # noqa: BLE001 — an estimate never fails the verb
        print(f"[bf2-status] estimate not made: {type(exc).__name__}", file=sys.stderr)
        est = None
    try:
        _live_and_clock(rep, est, run, d, live=live or {})
    except Exception as exc:  # noqa: BLE001 — a live reading never fails the verb
        print(f"[bf2-status] live attempts not read: {type(exc).__name__}", file=sys.stderr)
    for s in (est or {}).get("sources", []):
        if s["over_one_day"]:
            # The design's names, for the operator (owner lines carry no
            # requirement numbers; owner_text_ok rejects them).
            print(f"[bf2-status] {s['source_key']}: estimate over 24 h; a work task stops at "
                  f"the R36 24 h wall cap and the requeue sweep starts it again while it "
                  f"progresses (settle --sweep); the run budget is 7 days",
                  file=sys.stderr)
    tot = (est or {}).get("total") or {}
    if tot.get("seconds", 0) > ONE_DAY_S and not any(
            s["over_one_day"] for s in (est or {}).get("sources", [])):
        print("[bf2-status] total estimate over 24 h; the R36 run budget is 7 days",
              file=sys.stderr)
    for r in rep.sources:
        if r.get("blocked_task"):
            # Operator detail (a graph id, the task's own outcome) on stderr
            # only: owner lines carry no ids (R13). The task named is the one
            # that stopped (a failed work task, not the gate waiting on it:
            # ).
            state = r.get("blocked_status") or "blocked"
            said = r.get("blocked_outcome")
            said = f" (outcome {json.dumps(said)})" if said else ""
            print(f"[bf2-status] {r['source_key']}: {state} task {r['blocked_task']}{said}; "
                  f"next: {r.get('next')}", file=sys.stderr)
        if r.get("revoked"):
            print(f"[bf2-status] {r['source_key']}: run {run.get('key')} revoked by "
                  f"{r['revoked'].get('by')} at {r['revoked'].get('at')}; next: step",
                  file=sys.stderr)
        gw = r.get("gate_waiting")
        if gw:
            # Operator detail: the sweep submits such a gate
            # again on its home computer; else step or settle --retry.
            print(f"[bf2-status] {r['source_key']}: gate task {gw.get('task')} in backlog "
                  f"since {gw.get('since')} behind its finished work task; the requeue "
                  f"sweep (settle --sweep) submits it again on its home computer",
                  file=sys.stderr)
        rq = r.get("requeue")
        if rq:
            # Operator detail of the requeue sweep.
            nxt = f"; next attempt at {rq['next_at']}" if rq.get("next_at") else ""
            print(f"[bf2-status] {r['source_key']}: requeue {rq.get('state')} task "
                  f"{rq.get('task')} [{rq.get('class') or 'crash'}] ({rq.get('why')}); "
                  f"started again on its own {rq.get('count') or 0} times{nxt}",
                  file=sys.stderr)
    offers = retry_offers(rep, held=bool(held), signin=signin is not None)
    for o in [o for o in offers if o["source"] not in offered]:
        # The Kiro Crew panel's Retry button (one per offer): the source, its
        # stopped step's state and outcome, and the first held item. Those
        # printed before the check are not printed twice.
        print(RETRY_OFFER + json.dumps(o, sort_keys=True), file=sys.stderr)
    if skipped:
        print(f"[bf2-status] coverage not checked: "
              f"{', '.join(f'{k} ({w})' for k, w in sorted(skipped.items()))}", file=sys.stderr)
    if rep.over_budget:
        d.notify(ctx.scope_iri, "over-budget", project=notify.project_name(ctx.scope_iri),
                 once_per_day=f"over-budget:{run.get('key')}")
    save(rep)
    # The output budget in use and where it came from.
    from neptune_memory.backfill.construer_select import max_tokens_setting, max_tokens_text
    budget_line, budget_warn = max_tokens_text(os.environ)
    print(f"[bf2-status] {budget_line}", file=sys.stderr)
    if budget_warn:
        print(f"[bf2-status] warning: {budget_warn}", file=sys.stderr)
    sys.stderr.flush()
    if a.diagnose:
        if nested is not None:
            cli._say(out, nested["line"])
        return _diagnose(ctx, rep, run, signin, d, held_old=len(held_old))
    if a.json:
        doc = rep.as_json()
        doc["run"] = run_doc(run)
        doc["paused"] = held
        value, source = max_tokens_setting(os.environ)
        doc["construer_max_tokens"] = {"value": value, "source": source}
        doc["coverage"] = {"checked": sorted(to_check), "not_checked": dict(sorted(
            skipped.items()))}
        if est is not None:
            doc["estimate"] = est
        if signin is not None:
            doc["worker_signin"] = {"failing": True, "since": signin.get("since"),
                                    "error": signin.get("error")}
        if held_old:
            doc["worker_too_old"] = {"tasks": len(held_old)}
        doc["retry_offers"] = offers
        if nested is not None:
            doc["nested"] = {"relation": nested["relation"], "line": nested["line"]}
        print(json.dumps(doc, sort_keys=True), file=out)
    else:
        first = []
        if not noted:
            first += [PAUSED] if held else []
            first += [nested["line"]] if nested is not None else []
        lines = with_commands(owner_lines(rep, est), rep, reg, project)
        if printed:
            _mine, lines = _blocks(lines, printed)
        tail = [not_checked_line(skipped, project)] if skipped else []
        for line in first + lines + [t for t in tail if t]:
            _say_now(out, line)
    return rep.exit_code


handler.scopeless = _scopeless
