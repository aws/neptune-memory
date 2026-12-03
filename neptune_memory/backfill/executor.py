# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 executor: ``exec --task <iri>`` runs one planned work or gate task
(design R1, R17-R20, R35, R36, R38-R40, §4.7; C11).

The supervisor claims the task (only the supervisor claims; settled decision)
and ``bin/worker-loop`` runs this module for a title that starts with
``backfill-v2 ``, with its cwd the worker run dir (where the Claim-minted
session file was written) and ``NEPTUNE_TASK_ID`` set. The argv carries the
task iri and nothing from the task's description (F9).

One attempt, in this order:

1. **Session first** (R38 F1): ``graph._get_session_id()`` once, before
   anything else; none means ``failed [config] no run session``.
2. **The task**: one bounded read. It must be ``active``, claimed for its
   current generation (``memory:claimed_gen == memory:dispatch_gen``: that
   generation is this attempt's fence), titled ``backfill-v2 <role>:
   <source key>`` and carry the id the planner derives from (run scope, source
   key, role); anything else is a forged task and nothing runs (F9).
3. **The pin and the registration**: a v2 pin whose body has its
   ``construal-rules`` block (R16 v3.3); an enabled contract-2 registration
   for the source. Otherwise ``blocked [config]``.
4. **Heartbeat** (R19, R35 F5): a thread writes ``[running] host=<h> v=<ver>
   <phase> k/N t0=<iso> [pg=<gen>]`` every 60 s through
   ``server._task_update_fenced``. A zero-row write means
   the lease was lost: the attempt writes nothing more and exits. The thread
   is joined before the terminal update, so a late beat cannot overwrite the
   verdict. Progress also touches ``<cwd>/neptune-memory-state/bf2-progress``,
   which worker-loop's idle deadline watches (R36): after each
   unit listed or covered, and also after each unit fetched, before each
   model call attempt and every 20 store calls or 30 s of the graph-write
   phase (:meth:`Executor.alive`, :class:`_ActiveStore`). Each of those steps is
   bounded well inside the idle deadline (a ``git show`` by its timeout, a
   model attempt by its read timeout), so only a step stuck past its own bound
   can let the deadline fire (one 12-unit batch
   fetched and construed with no touch at all until worker-loop killed it).
5. **Work** (role ``work``): the single-writer check (R35 v3.3: among the
   claimed, active, heartbeating ``work`` tasks of the source the lowest
   ``(claimed_at, id)`` wins; a loser blocks ``[transient]``); the listing
   through the fetcher contract (``fetch_proc``: the committed
   ``bin/neptune-memory-fetch`` run from this checkout); the manifest record,
   once per run (a requeued attempt reads it and never lists again, R36); then
   every uncovered unit is fetched and written by the writer in
   batches of at most 12, with the lease checked between batches and every
   write of the attempt behind the attempt fence (below). A unit the
   construer cannot answer for, even alone (cut off or rejected; the writer
   halves the batch first), is skipped and named: the work task is done with
   "read k of n items; skipped m because ...: <unit keys>", the status record
   lists the skipped units, and the unit stays uncovered for the next run.
   It is never the plain "unexpected error"
   block. The model calls and tokens go to the worker log.
6. **Gate** (role ``gate``): the coverage reads (``coverage``), the run core's
   gate (``core.gate``) and the watermark CAS (``watermark.advance``, write
   shape 1), with fault points ``before_cas`` and ``after_cas``.
7. **Terminal update** (fenced), then **settle** for the source (gate; or
   work blocked on a class that will not be retried by itself), R20 v3.3.
8. **Result line**: the last stdout line is ``NM-EXEC-RESULT <json>`` (status,
   verdict class, lease_lost), which worker-loop reads instead of the kiro
   envelope (§4.7).

Exit: 0 the task's verdict is written; 3 it is written and needs a person (or
the lease was lost: nothing written); 4 paused on sign-in; 1 an error: either
before a verdict could be written (worker-loop classifies it), or an
unexpected error after the task was read, for which the attempt writes the
plain block that worker-loop's classifier would write for a crash (R18) and
worker-loop, seeing the task terminal, writes nothing more.

**Attempt fence** (R35 option (d)): from
setup to the end of the work or gate step, every write-classified graph query
of this process carries the phase-1 guard (``graph._fence_arm``; the hook is
``graph._raw_query``): the task ``active`` and both of its generations the one
this attempt claimed. A stale attempt (reaped, requeued, superseded by a newer
claim) therefore writes no claim node, pass or watermark: its next write batch
matches nothing, one bounded task read confirms the lease is gone, and
``LeaseLost`` ends the attempt (exit 3, nothing more written). A write that
matches nothing on a live lease (a CAS miss) returns its zero rows as before.
The heartbeat and the terminal update keep their own CAS
(``_task_update_fenced``, not fenced twice), and the fence is off again before
the terminal update and settle, which run once the task is no longer active.

**Request budget** (F12): every graph request of the attempt, from
any thread and retries included, takes one token of a per-task token bucket
(:class:`RequestBudget`, ``NM_BF2_GRAPH_RPS``, default 10 per second, burst
10) just before it is sent (``graph._send_query``, the one place requests
leave the process). The attempt logs ``[bf2-exec] graph requests=N ...``.

For the requeue sweep (``requeue``), which starts a stopped task again
on its own, each attempt records on this computer the graph's covered count it
started from (:meth:`Deps.record_start`; best effort, never the verdict), and
an attempt the sweep started logs ``[bf2-exec] started again on its own: ...``.

**Pipeline**: while one batch's claims are written,
the next batch is fetched and its model calls run on one ``bf2-prefetch``
daemon thread (``Writer.prefetch``); nothing of it is written before its own
turn, and its answers are dropped when they no longer fit (a unit blocked when
staged, stored records found) or when the attempt stops. ``construal_concurrency``
in the app's config.json sets ``k`` (1 to 4, default 1), with the host pool
when above 1.

Not here (each is recorded in the CR description): the lease reaper;
the repair window (no carrier from ``step`` to here without a new property);
agent fetch (C5, GA); a host-wide graph request cap across tasks.

@module neptune_memory.backfill.executor
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional, Sequence

from neptune_memory.backfill import construal as C
from neptune_memory.backfill import faults, planner
from neptune_memory.backfill import verdict as V
from neptune_memory.backfill.construal import ConstrualFailed, ConstrualTruncated
from neptune_memory.backfill.units import AuthExpired, UnitRef
from neptune_memory.vocab import (
    DCTERMS_IS_PART_OF, DCTERMS_MODIFIED, DCTERMS_TITLE, MEMORY_BODY, MEMORY_CLAIMED_AT,
    MEMORY_CLAIMED_GEN, MEMORY_CONTEXT_SCOPE, MEMORY_DISPATCH_GEN, MEMORY_OUTCOME,
    MEMORY_STATUS, MEMORY_TASK, RDFS_LABEL, STATUS_ACTIVE,
)

RESULT_PREFIX = "NM-EXEC-RESULT "
HEARTBEAT_S = 60
LEASE_S = 600
#: Units per write batch (the construal batch bound, R36).
BATCH = 12
#: Longest task outcome (design §4.6 size bound).
OUTCOME_BYTES = 512
#: Most competing work tasks the single-writer check reads (R37).
COMPETITOR_LIMIT = 50
PROGRESS_FILE = Path("neptune-memory-state") / "bf2-progress"
#: The graph-write phase touches progress after this many store calls or this
#: many seconds, whichever comes first (one batch's
#: ~980 writes ran past the 900 s idle deadline with no touch and was killed).
ALIVE_EVERY_CALLS = 20
ALIVE_EVERY_S = 30.0
#: F12 (design §4.7 "one writer thread per work task"): graph requests per
#: second one task may send, and the burst it may send at once.
GRAPH_RPS = 10.0
GRAPH_RPS_ENV = "NM_BF2_GRAPH_RPS"
#: Lowest rate the knob takes (a lower value is raised to it).
GRAPH_RPS_MIN = 0.1

# ── owner lines (each passes owner_text_ok; test_bf2_exec pins them) ─────
NO_SESSION = "the backfill step has no run session, so nothing was read"
NOT_V2 = "this project is not set up for the new backfill, so nothing was read"
NO_RULES = "the backfill procedure of this project has no reading rules, so nothing was read"
NO_SOURCE = "this source is not switched on or not set up for the new backfill"
OTHER_RUN = "another run is reading this source"
READ_DONE = "read {k} of {n} items"
NOT_SAVED = "{b} of {n} items could not be saved yet; the next run tries them again"
NEEDS_PERSON = "{b} of {n} items need a person before they can be saved"
#: After NEEDS_PERSON: the first such item and why (status-slowness §5.2: the
#: outcome named only a count, so neither status nor the SOP's "fix what it
#: names" could say what to fix without the worker log).
NEEDS_PERSON_FIRST = "; the first is {key}: {why}"
#: After NEEDS_PERSON when the first item's key cannot be named: the reason
#: alone (a torn item behind a long key still says it is torn).
NEEDS_PERSON_WHY = "; the first of them: {why}"
#: Longest item key :func:`first_held` names: a github key can be a
#: URL of 200-400 characters, which would push the rest of the outcome past
#: :data:`OUTCOME_BYTES`.
FIRST_HELD_KEY_MAX = 120


def first_held(person) -> str:
    """:data:`NEEDS_PERSON_FIRST` for the first ``writer.WriteBlocked`` of
    ``person``: its item key and the first sentence of its owner line. "" when
    that would not pass owner_text_ok (the key is any source's text) or the
    key is longer than :data:`FIRST_HELD_KEY_MAX`."""
    from neptune_memory.backfill.owner_text import owner_text_ok
    b = person[0] if person else None
    key = str(getattr(b, "unit_key", "") or "")
    why = str(getattr(b, "owner_line", "") or "").split(". ", 1)[0].strip().rstrip(".")
    if not key or not why or "\n" in key or len(key) > FIRST_HELD_KEY_MAX:
        return ""
    first = why.split(" ", 1)[0]
    if not any(c.isupper() or c.isdigit() for c in first[1:]):
        # Lower the first letter of a plain word ("A newer copy"), not of a
        # name written with more capitals or digits ("AWS", "GitHub", "S3":
        # review N7). The writer's owner lines all start with a plain word.
        why = why[:1].lower() + why[1:]
    text = NEEDS_PERSON_FIRST.format(key=key, why=why)
    return text if owner_text_ok(text) else ""


def held_tail(person) -> str:
    """What a needs-a-person outcome says after :data:`NEEDS_PERSON`: a
    damaged item (``writer.DAMAGED_ITEM``, torn or untrusted) first, since
    no retry clears it, then :func:`first_held`, or, when that names no key
    (too long, or not owner text), :data:`NEEDS_PERSON_WHY` with the reason
    alone. Review-2 M1: status (``diagnose.cause_of``) knows a torn item only
    by these words, and must not offer a Retry for it."""
    from neptune_memory.backfill import writer as W
    person = sorted(person or (), key=lambda b: 0 if getattr(b, "owner_line", "") ==
                    W.DAMAGED_ITEM else 1)
    tail = first_held(person)
    if tail or not person:
        return tail
    why = str(getattr(person[0], "owner_line", "") or "").split(". ", 1)[0].strip().rstrip(".")
    if why and not any(c.isupper() or c.isdigit() for c in why.split(" ", 1)[0][1:]):
        why = why[:1].lower() + why[1:]  # as first_held (N7)
    text = NEEDS_PERSON_WHY.format(why=why) if why else ""
    from neptune_memory.backfill.owner_text import owner_text_ok
    return text if text and owner_text_ok(text) else ""
NO_LIST = "the list of items for this source is missing, so it was not checked"
SIGN_IN = {"git-ssh": "the sign-in to the code host has expired",
           "git-https": "the sign-in to the code host has expired",
           # Gh's stored login, which the fetch reads.
           "github": "the GitHub sign-in on this computer is missing or cannot read this "
                     "repository; sign in with gh auth login",
           "aws": "this computer's sign-in to the memory service has expired"}
SIGN_IN_OTHER = "a sign-in this source needs has expired"
NOT_PERMITTED = "this computer's account is not allowed to use the language model"
NO_MODEL = "the language model for the backfill is not set up on this computer"
#: ``construal_concurrency`` in the app's config.json is not 1 to 4.
BAD_CONCURRENCY = ("the setting for how many questions the backfill asks the language model "
                   "at once on this computer is not a whole number from 1 to 4")
#: The language model service stayed busy past the bounded retries.
MODEL_BUSY = "the language model service was busy; the next run tries again"
STOPPED = "the backfill step hit an unexpected error"
#: A work task that skipped items the construer could not answer for, even
#: alone (the template's "an item that keeps failing is skipped
#: and named in the report"). ``{items}`` names them by unit key.
SKIPPED = "read {k} of {n} items; skipped {m} because {why}: {items}"
SKIPPED_MORE = " and {r} more"
#: The same when no key fits the outcome bound.
SKIPPED_COUNT = "read {k} of {n} items; skipped {m} the assistant could not read"
#: A construal failure that reached the attempt outside the batch loop.
#: A construal object the coverage check could not fetch after a repeat
#: (``coverage.FetchFailed``: S3 throttling, a dropped connection). A
#: transient stop, so the requeue sweep starts the step again with its backoff
#: (review-2 M2), never the unclassified "unexpected error" block.
SAVED_UNREAD = "the saved items could not be read this time; the next run tries again"
CONSTRUAL_STOPPED = ("the assistant's answers for some items could not be used; the next run "
                     "tries them again")
#: Most items one settle names per source (the status body stays under 4 KB).
SKIPPED_RECORDED = 10
#: Longest fetch-problem detail one worker-log line carries (the fetcher's
#: error line is cut at 200 chars and its stderr tail at 4 KB already).
FETCH_LOG_BYTES = 8192
#: Fewest items an attempt must cover before its seconds per item are
#: recorded as its family's rate on this computer: one batch, so a
#: daily run of a few items, mostly fixed cost, does not set the rate.
RATE_MIN_UNITS = BATCH
#: Most seconds per item a batch may take and still count toward the rate:
#: 3x the measured code seed (24.7) and 2.5x the slowest 12-item batch one
#: measured run logged (30.0 s per item). A batch slower than this held a
#: pause, a host sleep or a stall between items (such as a laptop sleep), not
#: reading, so it is left out of the sample: a 15-minute
#: pause in a 12-item batch is always left out. A family that truly reads
#: slower than this records no rate and keeps its seed.
RATE_ITEM_MAX_S = 75.0

_TASK = (
    f"MATCH (t:`{MEMORY_TASK}` {{id: $tid}}) "
    f"OPTIONAL MATCH (t)-[:`{MEMORY_STATUS}`]->(s) "
    f"OPTIONAL MATCH (t)-[:`{DCTERMS_IS_PART_OF}`]->(r)-[:`{MEMORY_CONTEXT_SCOPE}`]->(p) "
    f"RETURN t.id AS id, t.`{DCTERMS_TITLE}` AS title, s.id AS status, "
    f"t.`{MEMORY_DISPATCH_GEN}` AS dispatch_gen, t.`{MEMORY_CLAIMED_GEN}` AS claimed_gen, "
    f"t.`{MEMORY_OUTCOME}` AS outcome, r.id AS run, r.`{RDFS_LABEL}` AS run_label, "
    f"p.id AS project LIMIT 2")

_COMPETITORS = (
    f"MATCH (r)-[:`{MEMORY_CONTEXT_SCOPE}`]->(p {{id: $project}}) "
    f"WHERE r.`{RDFS_LABEL}` STARTS WITH 'run:' "
    f"MATCH (t:`{MEMORY_TASK}`)-[:`{DCTERMS_IS_PART_OF}`]->(r) "
    f"WHERE t.`{DCTERMS_TITLE}` = $title "
    f"MATCH (t)-[:`{MEMORY_STATUS}`]->(s {{id: $active}}) "
    f"WHERE t.`{MEMORY_CLAIMED_AT}` IS NOT NULL "
    f"RETURN t.id AS id, toString(t.`{MEMORY_CLAIMED_AT}`) AS claimed_at, "
    f"toString(t.`{DCTERMS_MODIFIED}`) AS modified "
    # Ordered before the bound, so the rows kept are the lowest (claimed_at,
    # id): a cut can never drop the real winner.
    f"ORDER BY claimed_at, id LIMIT {COMPETITOR_LIMIT}")

_PIN_BODY = f"MATCH (v {{id: $vid}}) RETURN v.`{MEMORY_BODY}` AS body LIMIT 1"


# The task's generation moved (reaped, requeued, finished elsewhere). One
# class with the attempt fence's (``graph.LeaseLost``), so a write the fence
# refused ends the attempt the same way a lost heartbeat does.
from neptune_memory.graph import LeaseLost  # noqa: E402


class Stop(Exception):
    """The attempt ends with this verdict (status, class, plain reason)."""

    def __init__(self, status: str, cls: Optional[str], reason: str, *, settle: bool = False,
                 code: int = 0):
        super().__init__(reason)
        self.status = status
        self.cls = cls
        self.reason = reason
        self.settle = settle
        self.code = code


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(text: str) -> Optional[float]:
    try:
        d = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


def host_id(home: Optional[Path] = None) -> str:
    """This computer's backfill host id (design R19 v3.3 G20): a UUID made
    once, 0600 and never through a symlink; the hostname is display only."""
    base = Path(home or Path.home()) / ".local" / "share" / "neptune-memory"
    try:
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        return "unknown"
    path = base / "host-id"
    corrupt = False
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as f:
            value = f.read().strip()
        uuid.UUID(value)
        return value
    except FileNotFoundError:
        pass
    except ValueError:
        corrupt = True  # made again below
    except OSError:
        return "unknown"
    value = str(uuid.uuid4())
    if corrupt:
        tmp = base / f".host-id.{os.getpid()}"
        try:
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(value + "\n")
            os.replace(tmp, path)
            return value
        except OSError:
            return "unknown"
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(value + "\n")
    except FileExistsError:
        return host_id(home)
    except OSError:
        return "unknown"
    return value


def _cut(text: str) -> str:
    """Cut to the outcome bound on a character boundary (callers redact first:
    the fenced update redacts again, and a cut never splits a token it saw)."""
    raw = text.encode("utf-8")
    if len(raw) <= OUTCOME_BYTES:
        return text
    return raw[:OUTCOME_BYTES].decode("utf-8", "ignore")


def skipped_line(k: int, n: int, failed: Sequence) -> str:
    """The done outcome of a work task that skipped items: how
    many were read, how many were skipped and why, and the skipped units by
    key, as many as fit the outcome bound (``and <r> more`` for the rest).

    Grouped by the first reason; a second reason is folded into "could not
    read". Falls back to the count alone when no key fits or a key would not
    pass ``owner_text_ok``.
    """
    from neptune_memory.backfill.owner_text import owner_text_ok
    reasons = {f.reason for f in failed}
    why = next(iter(reasons)) if len(reasons) == 1 else "the assistant could not read them"
    head = SKIPPED.format(k=k, n=n, m=len(failed), why=why, items="")
    names: list = []
    for i, f in enumerate(failed):
        rest = len(failed) - i - 1
        tail = SKIPPED_MORE.format(r=rest) if rest else ""
        text = head + ", ".join(names + [f.unit_key]) + tail
        if len(text.encode("utf-8")) > OUTCOME_BYTES - 24:  # room for "[class n/3] "
            break
        names.append(f.unit_key)
    if names:
        rest = len(failed) - len(names)
        line = head + ", ".join(names) + (SKIPPED_MORE.format(r=rest) if rest else "")
        if owner_text_ok(line):
            return line
    return SKIPPED_COUNT.format(k=k, n=n, m=len(failed))


def heartbeat_text(host: str, version: str, phase: str, k: int, n: int, t0: str,
                   pg: Optional[int], done: Optional[str] = None,
                   at: Optional[str] = None, parts: Optional[str] = None) -> str:
    """The heartbeat outcome (design C27 grammar; ``pg=`` once progressed;
    ``done=`` when this attempt last wrote an item, ``at=`` the item in hand:
    ``status`` names a stalled source from them; ``parts=`` the
    parts the unwritten items are read in, ``~`` when extrapolated)."""
    fields = [f"[running] host={host}", f"v={version}"]
    if phase == "list":
        fields.append(f"list {k}/{n}")
    else:
        fields.append(f"{k}/{n}")
    fields.append(f"t0={t0}")
    if pg is not None:
        fields.append(f"pg={pg}")
    fields += [f"{name}={v}" for name, v in (("parts", parts), ("done", done), ("at", at))
               if v and " " not in v]
    return _cut(" ".join(fields))


@dataclass
class TaskInfo:
    iri: str
    title: str
    role: str
    source_key: str
    gen: int
    run_scope: str
    run_key: str
    project: str
    outcome: str = ""


@dataclass
class Result:
    status: str
    cls: Optional[str]
    reason: str
    code: int
    lease_lost: bool = False
    written: int = 0
    covered: int = 0
    units: int = 0
    events: list = field(default_factory=list)
    #: Units skipped because the construer could not answer for them
    #: (``construal.ItemFailure``), in order.
    skipped: list = field(default_factory=list)

    def line(self) -> str:
        # Never an empty status: an attempt that wrote no verdict says why.
        status = self.status or ("lease-lost" if self.lease_lost else "unwritten")
        return RESULT_PREFIX + json.dumps({"status": status, "verdict_class": self.cls,
                                           "lease_lost": self.lease_lost, "units": self.units,
                                           "covered": self.covered,
                                           "skipped": len(self.skipped)}, sort_keys=True)


# ── request budget (F12) ───────────────────────────────────────────────────

class RequestBudget:
    """A token bucket over one task's graph requests (design F12).

    :meth:`take` is called once per request, from any thread, just before it
    is sent; it returns at once while a token is left and otherwise waits
    (outside the lock) until one is. ``rate`` tokens come back per second, up
    to ``burst``. ``clock`` and ``sleep`` are seams for tests.
    """

    def __init__(self, rate: float, burst: Optional[float] = None, *,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        if not rate > 0:
            raise ValueError("a request budget needs a positive rate")
        self.rate = float(rate)
        self.burst = float(burst) if burst else max(1.0, self.rate)
        self.clock = clock
        self.sleep = sleep
        self.tokens = self.burst
        self._at = clock()
        self._lock = threading.Lock()
        #: Requests that passed; requests that had to wait; seconds waited.
        self.requests = 0
        self.delayed = 0
        self.waited_s = 0.0

    def take(self) -> None:
        waited = False
        while True:
            with self._lock:
                now = self.clock()
                self.tokens = min(self.burst, self.tokens + max(0.0, now - self._at) * self.rate)
                self._at = now
                # The tolerance: refilled by exactly the wait below, a token can
                # come back as 0.999...; without it the loop would wait again
                # for a sliver the clock cannot even represent, and spin.
                if self.tokens >= 1.0 - 1e-9:
                    self.tokens = max(0.0, self.tokens - 1.0)
                    self.requests += 1
                    if waited:
                        self.delayed += 1
                    return
                wait = (1.0 - self.tokens) / self.rate
            self.sleep(wait)
            with self._lock:
                self.waited_s += wait
            waited = True

    def line(self) -> str:
        return (f"[bf2-exec] graph requests={self.requests} delayed={self.delayed} "
                f"waited={self.waited_s:.1f}s budget={self.rate:g}/s")


def graph_rps() -> Optional[float]:
    """The per-task request rate (``NM_BF2_GRAPH_RPS``; default 10).

    A value above 10, or ``0`` (no budget), is honoured on a local endpoint
    only: on any other graph it falls back to 10 with a log line, so the
    shared graph never sees more than 10 per second from one task. None means
    no budget."""
    raw = os.environ.get(GRAPH_RPS_ENV)
    if raw is None or not raw.strip():
        return GRAPH_RPS
    try:
        value = float(raw)
    except ValueError:
        value = float("nan")
    if value != value or value in (float("inf"), float("-inf")) or value < 0:
        print(f"[bf2-exec] {GRAPH_RPS_ENV}={raw!r} is not a rate; using {GRAPH_RPS:g}",
              file=sys.stderr)
        return GRAPH_RPS
    try:
        from neptune_memory.graph import _is_local_endpoint
        local = _is_local_endpoint()
    except Exception:  # noqa: BLE001 — unknown endpoint: treated as shared
        local = False
    if not local and (value == 0 or value > GRAPH_RPS):
        print(f"[bf2-exec] {GRAPH_RPS_ENV}={raw} is for a local graph only; using "
              f"{GRAPH_RPS:g}", file=sys.stderr)
        return GRAPH_RPS
    if value == 0:
        return None
    return max(GRAPH_RPS_MIN, value)


# ── deps ───────────────────────────────────────────────────────────────────

class Deps:
    """Every graph, host and model touch of the executor; tests override them."""

    def session(self) -> Optional[str]:
        from neptune_memory.graph import _get_session_id
        return _get_session_id()

    def resolve(self, node_id: str) -> str:
        from neptune_memory.graph import _resolve_id
        return _resolve_id(node_id)

    def read(self, cypher: str, params: dict) -> list:
        from neptune_memory.backfill.write_shapes import graph_read
        return graph_read(cypher, params)

    def update(self, task_iri: str, *, gen: int, status: Optional[str], outcome: str) -> list:
        from neptune_memory import server
        return server._task_update_fenced(task_iri, gen=gen, status=status, outcome=outcome)

    def pin(self, project: str):
        from neptune_memory.backfill import pin
        return pin.state(project)

    def registry(self, project: str):
        from neptune_memory.backfill import registry
        return registry.read(project)

    def tags(self) -> dict:
        from neptune_memory.backfill import tags
        return tags.ensure()

    def harvested(self, project: str) -> str:
        from neptune_memory import server
        reply = json.loads(server.ScopeCreate("harvested", kind="component", ensure=True,
                                              parent_scope_id=project))
        if not reply.get("id"):
            raise RuntimeError("the harvested scope could not be made")
        return self.resolve(reply["id"])

    def store(self):
        from neptune_memory.backfill.writer import GraphStore
        return GraphStore()

    def construer(self):
        from neptune_memory.backfill.construer_select import select
        return select().construer

    def concurrency(self):
        """``construal_concurrency`` from the app's config.json as written, or
        None (``construal.concurrency`` checks it)."""
        from neptune_memory.backfill.construer_select import concurrency_setting
        return concurrency_setting(os.environ)

    def pool(self):
        """The host pool of construal calls (design §4.2)."""
        return C.HostPool.default()

    def fetch(self, entry: dict):
        from neptune_memory.backfill.fetch_proc import ProcessFetch
        return ProcessFetch(entry["fetch_command"], entry["source_key"])

    def repo(self, entry: dict):
        """What ``watermark_kinds.compare`` needs for git-sha: the local mirror
        (ancestry only; no network)."""
        if entry.get("watermark_kind") != "git-sha":
            return None
        from neptune_memory.backfill.fetchers.code import CodeFetcher
        return CodeFetcher.from_registration(entry)

    def evidence(self, project: str, entry: dict):
        from neptune_memory.backfill import coverage
        from neptune_memory.backfill.writer import GraphStore
        gs = GraphStore()
        return coverage.source_evidence(gs.read, gs.load_json, gs.resolve, project, entry)

    def advance(self, project: str, entry: dict, expected, new, repo) -> int:
        from neptune_memory.backfill import watermark
        try:
            return watermark.advance(project, entry, expected, new, repo=repo)
        except watermark.CasLost:
            return 0

    def settle(self, project: str, *, run_scope: str, run_key: str, source: str,
               paused: Optional[dict] = None, skipped: Optional[dict] = None,
               skipped_count: Optional[dict] = None):
        # skipped / skipped_count name the units a work task skipped.
        # Without them here every settle that had skipped units
        # raised TypeError.
        from neptune_memory.backfill import settle
        extra = {k: v for k, v in (("skipped", skipped), ("skipped_count", skipped_count))
                 if v is not None}
        return settle.settle(project, run_scope=run_scope, run_key=run_key, source=source,
                             paused=paused, **extra)

    def version(self) -> str:
        try:
            from neptune_memory.server import _SERVER_VERSION
            return _SERVER_VERSION
        except Exception:  # noqa: BLE001
            return "unknown"

    def host(self) -> str:
        return host_id()

    def now(self) -> float:
        return time.time()

    def rates(self) -> dict:
        """The seconds per item learned on this computer."""
        from neptune_memory.backfill import local_status
        return local_status.read_rates()

    def record_rate(self, family: str, units: int, seconds: float,
                    parts: Optional[int] = None) -> None:
        from neptune_memory.backfill import local_status
        local_status.record_rate(family, units, seconds, parts=parts)

    def budget(self) -> Optional[RequestBudget]:
        """This task's graph request budget (F12), or None for none."""
        rate = graph_rps()
        return RequestBudget(rate) if rate is not None else None

    def record_start(self, project: str, task_iri: str, gen: int, *, covered: Optional[int],
                     manifest: bool) -> None:
        """This attempt's start on this computer, for the requeue sweep
       : the covered count it read from the graph (None before)."""
        from neptune_memory.backfill import requeue
        requeue.record_start(project, task_iri, gen, covered=covered, manifest=manifest)


# ── the attempt ────────────────────────────────────────────────────────────

class _Active:
    """A construer that touches the progress file before every model call and,
    for Bedrock, before every HTTP attempt botocore makes (``on_attempt``).

    The construal loop retries a truncated or invalid answer; each call is
    bounded by the construer's own timeouts, so touching per call (and per
    attempt) keeps a slow but working model from reading as a dead worker.
    """

    def __init__(self, inner, touch: Callable[[], None]):
        self.inner = inner
        self.name = getattr(inner, "name", "")
        self._touch = touch
        if hasattr(inner, "on_attempt"):
            inner.on_attempt = touch

    def complete(self, prompt):
        self._touch()
        return self.inner.complete(prompt)

    def describe(self) -> dict:
        return self.inner.describe()

    def __getattr__(self, name):
        return getattr(self.inner, name)


class _ActiveStore:
    """A writer store that touches the progress file after every ``every``
    calls or ``every_s`` seconds, whichever comes first. Each
    call is bounded (graph and S3 timeouts), so a call stuck past its own
    bound still lets the idle deadline fire; a busy write phase does not."""

    def __init__(self, inner, touch: Callable[[], None], *, every: Optional[int] = None,
                 every_s: Optional[float] = None, clock: Callable[[], float] = time.monotonic):
        self._inner, self._touch, self._clock = inner, touch, clock
        self._every = every or ALIVE_EVERY_CALLS
        self._every_s = ALIVE_EVERY_S if every_s is None else every_s
        self._calls, self._last = 0, clock()
        self._lock = threading.Lock()

    def _pulse(self) -> None:
        with self._lock:
            self._calls += 1
            now = self._clock()
            if self._calls < self._every and now - self._last < self._every_s:
                return
            self._calls, self._last = 0, now
        self._touch()

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def call(*a, **kw):
            try:
                return attr(*a, **kw)
            finally:
                self._pulse()
        return call


class Heartbeat:
    """The fenced heartbeat thread (R19, R35 F5)."""

    def __init__(self, ex: "Executor", interval: float):
        self.ex = ex
        self.interval = interval
        self.lost = threading.Event()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="bf2-heartbeat", daemon=True)
        self.joined = False
        #: How long join waits past one interval for a beat in flight (a hung
        #: graph call is abandoned, the thread is a daemon).
        self.join_grace = 30.0

    def beat(self) -> None:
        with self._lock:
            if self.joined:
                raise RuntimeError("heartbeat after join")
        # The write itself is outside the lock (a hung graph call must not hold
        # join). A beat still in flight when the
        # terminal update lands cannot overwrite it: the fenced update needs
        # the task active, and a terminal task is not.
        rows = self.ex.d.update(self.ex.task.iri, gen=self.ex.task.gen, status=None,
                                outcome=self.ex.heartbeat_text())
        if not rows:
            self.lost.set()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.beat()
            except Exception as exc:  # noqa: BLE001 — a failed beat is retried next tick
                print(f"[bf2-exec] heartbeat failed: {type(exc).__name__}", file=sys.stderr)
            if self.lost.is_set():
                return

    def start(self) -> None:
        self._thread.start()

    def join(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=min(self.interval, 60) + self.join_grace)
        got = self._lock.acquire(timeout=30)
        try:
            self.joined = True
        finally:
            if got:
                self._lock.release()


class Executor:
    def __init__(self, task_iri: str, *, deps: Deps = None, cwd: Optional[Path] = None,
                 heartbeat_s: Optional[float] = None, out=None, events: Callable = None):
        self.d = deps or Deps()
        self.task_iri = task_iri
        self.cwd = Path(cwd or os.getcwd())
        self.hb_s = heartbeat_s if heartbeat_s is not None else _heartbeat_interval()
        self.out = out or sys.stdout
        self._events = events
        self.task: Optional[TaskInfo] = None
        self.phase = "list"
        self.k = 0
        self.n = 0
        self.t0 = _now_iso()
        self.pg: Optional[int] = None
        self.hb: Optional[Heartbeat] = None
        self._host = None
        self._version = None
        #: Units this attempt skipped (``construal.ItemFailure``); the settle
        #: after it names them in the status record.
        self._settle_skipped: list = []
        #: What the fetcher is reading now: ``listing``, a unit key, or None;
        #: named in the worker log when a fetch fails.
        self._in_flight: Optional[str] = None
        #: Whether this run's list of items existed before this attempt (the
        #: requeue sweep counts making it as progress).
        self._had_manifest = False
        #: The environment the attempt fence replaced while it is on (R35).
        self._fence_saved: Optional[dict] = None
        #: This attempt's graph request budget (F12), once installed.
        self.budget: Optional[RequestBudget] = None
        #: When this attempt last wrote an item (UTC, the heartbeat's done=).
        self._last_done: Optional[str] = None
        #: The parts each fetched, unwritten item
        #: is read in (``construal.split_text``), the items not fetched yet,
        #: and the totals fetched, for the estimate by part.
        self._parts_of: dict = {}
        self._known_parts = 0
        self._unfetched = 0
        self._fetched_items = 0
        self._fetched_parts = 0
        #: Items written whose parts already left ``_known_parts``.
        self._parts_dropped: set = set()
        #: Whether this attempt printed the parts estimate / the
        #: ``construer_max_tokens`` warning (each once per attempt).
        self._parts_logged = False
        self._budget_warned = False

    # plumbing ---------------------------------------------------------------

    def event(self, name: str, **kw) -> None:
        if self._events is not None:
            self._events(name, **kw)

    def parts_left(self) -> Optional[tuple]:
        """``(n, exact)``: the parts this attempt's unwritten items are read
        in, those not fetched yet at the fetched items' parts per item; None
        before any item is fetched. Reads plain ints only: the
        heartbeat thread calls it while the main thread counts."""
        items, parts, known, unfetched = (self._fetched_items, self._fetched_parts,
                                          self._known_parts, self._unfetched)
        if not items:
            return None
        if not unfetched:
            return known, True
        return known + -(-unfetched * parts // items), False

    def _count_parts(self, units) -> None:
        """Count the parts of freshly fetched units (the writer's own split,
        ``construal.split_text``; before redaction, close enough for time)."""
        for u in units:
            try:
                n = len(C.split_text(u.body, adapter=u.ref.adapter))
            except Exception:  # noqa: BLE001 — a count for an estimate only
                n = 1
            key = u.ref.key
            if key in self._parts_of:
                continue
            self._parts_of[key] = n
            self._unfetched = max(0, self._unfetched - 1)
            self._fetched_items += 1
            self._fetched_parts += n
            self._known_parts += n

    def _written(self, key: str) -> None:
        n = self._parts_of.pop(key, None)
        if n and key not in self._parts_dropped:
            self._known_parts -= n
        self._parts_dropped.discard(key)

    def _drop_parts(self, key: str) -> None:
        """An item's writes landed (the writer's ``unit_written``): its parts
        leave the heartbeat's ``parts=`` now, when an item written in full is
        counted covered by ``status``, not when the batch's results come back
        (an item written only in part is not counted
        covered, and its parts are done with in this attempt either way).
        ``_parts_of`` keeps the count for the batch's rate sample."""
        n = self._parts_of.get(key)
        if n and key not in self._parts_dropped:
            self._parts_dropped.add(key)
            self._known_parts -= n

    def _parts_field(self) -> Optional[str]:
        got = self.parts_left() if self.phase == "write" else None
        if got is None:
            return None
        return f"{got[0]}" if got[1] else f"~{got[0]}"

    def heartbeat_text(self) -> str:
        at = self._in_flight if self._in_flight != "listing" else None
        return heartbeat_text(self._host or "unknown", self._version or "unknown", self.phase,
                              self.k, self.n, self.t0, self.pg, self._last_done, at,
                              self._parts_field())

    def _write_event(self, name: str, **kw) -> None:
        """The writer's per-item events: the item in hand, and when one was
        written (the heartbeat's at= and done=)."""
        if name == "unit_write":
            self._in_flight = kw.get("key")
        elif name == "unit_written":
            self._last_done = _now_iso()
            self._drop_parts(kw.get("key"))

    def progressed(self) -> None:
        """A unit was listed or covered: the idle deadline restarts (R36)."""
        if self.task is not None and self.pg is None:
            self.pg = self.task.gen
        self._touch_progress()

    def alive(self) -> None:
        """A bounded step finished or is about to start (a unit fetched, a model
        attempt): the idle deadline restarts, the ``k/N`` count stays.

        Thread-safe (the construal threads call it): one small atomic write.
        """
        self._touch_progress()

    def _touch_progress(self) -> None:
        p = self.cwd / PROGRESS_FILE
        try:
            p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if p.parent.is_symlink():
                raise OSError("progress directory is a symlink")
            # Never through a symlink: the run dir is
            # the worker's own, but a planted link must fail the write.
            fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(f"{time.time():.3f} {self.k}/{self.n}\n")
        except OSError:
            pass

    def check_lease(self) -> None:
        if self.hb is not None and self.hb.lost.is_set():
            raise LeaseLost("the task's lease was lost")

    def _fence_on(self) -> None:
        """Every write of this attempt from here on passes the attempt fence
        (R35 env fence hook): a stale attempt writes nothing."""
        from neptune_memory import graph
        if self._fence_saved is None:
            self._fence_saved = graph._fence_arm(self.task.iri, self.task.gen)

    def _fence_off(self) -> None:
        """Before the terminal update and settle (the task is not active
        after the first, so the guard would refuse the second); idempotent."""
        if self._fence_saved is not None:
            from neptune_memory import graph
            saved, self._fence_saved = self._fence_saved, None
            graph._fence_disarm(saved)

    def _record_start(self, covered: Optional[int], manifest: bool) -> None:
        """This attempt's start for the requeue sweep. A log line on
        any failure: it never changes the attempt."""
        rec = getattr(self.d, "record_start", None)
        if rec is None or self.task is None:
            return
        try:
            rec(self.task.project, self.task.iri, self.task.gen, covered=covered,
                manifest=manifest)
        except Exception as exc:  # noqa: BLE001
            print(f"[bf2-exec] attempt start not recorded: {type(exc).__name__}",
                  file=sys.stderr)

    # steps ------------------------------------------------------------------

    def read_task(self) -> TaskInfo:
        tid = self.d.resolve(self.task_iri)
        rows = self.d.read(_TASK, {"tid": tid}) or []
        if len(rows) != 1:
            raise Stop("failed", V.CONFIG, "this task is not a backfill task")
        r = rows[0]
        title = r.get("title") or ""
        if not title.startswith(V.TITLE_PREFIX):
            raise Stop("failed", V.CONFIG, "this task is not a backfill task")
        role, sep, key = title[len(V.TITLE_PREFIX):].partition(": ")
        run, project = r.get("run"), r.get("project")
        if role not in planner.ROLES or not sep or not key or not run or not project:
            raise Stop("failed", V.CONFIG, "this task is not a backfill task")
        # A task that is no longer active, or whose generation moved past the
        # claimed one, belongs to another attempt (reaped, requeued, finished):
        # this attempt has lost its lease, exit 3, and worker-loop writes
        # nothing over it. A malformed generation
        # is a data error: exit 1.
        if r.get("status") != STATUS_ACTIVE:
            raise LeaseLost("the task is not running")
        gen, claimed = r.get("dispatch_gen"), r.get("claimed_gen")
        if not isinstance(gen, int) or isinstance(gen, bool) or gen < 1:
            raise Stop("", None, "the task is not claimed for this attempt", code=1)
        if claimed != gen:
            raise LeaseLost("the task is not claimed for this attempt")
        expected = self.d.resolve(planner.task_id(run, key, role))
        if expected != tid:
            # F9: a task whose id is not the planner's for its run scope,
            # source and role was not planned by the code planner.
            raise _ForgedTask(gen)
        label = r.get("run_label") or ""
        return TaskInfo(iri=tid, title=title, role=role, source_key=key, gen=gen,
                        run_scope=run, run_key=label.rsplit(":", 1)[-1], project=project,
                        outcome=r.get("outcome") or "")

    def setup(self):
        pin = self.d.pin(self.task.project)
        if not getattr(pin, "pinned", False) or not getattr(pin, "v2", False):
            raise Stop("blocked", V.CONFIG, NOT_V2, settle=True)
        from neptune_memory.backfill import pin as pins
        rows = self.d.read(_PIN_BODY, {"vid": self.d.resolve(pin.version_id)}) or []
        rules = pins.rules_block(rows[0].get("body") if rows else "")
        if rules is None:
            raise Stop("blocked", V.CONFIG, NO_RULES, settle=True)
        reg = self.d.registry(self.task.project)
        entry = next((s for s in reg.sources if s.get("source_key") == self.task.source_key),
                     None)
        if entry is None or entry.get("enabled") is not True or entry.get("disabled") != "none" \
                or not entry.get("fetch_command"):
            raise Stop("blocked", V.CONFIG, NO_SOURCE, settle=True)
        return rules, entry

    def single_writer(self) -> None:
        """R35 v3.3: the lowest (claimed_at, id) among claimed, active, live
        ``work`` tasks of this source wins; a loser blocks [transient]."""
        rows = self.d.read(_COMPETITORS, {"project": self.task.project, "title": self.task.title,
                                          "active": STATUS_ACTIVE}) or []
        now = self.d.now()
        live = []
        for r in rows:
            mod = _parse_iso(r.get("modified"))
            if r.get("id") != self.task.iri and (mod is None or now - mod > LEASE_S):
                continue  # a heartbeat older than the lease does not compete
            live.append((str(r.get("claimed_at") or ""), str(r.get("id") or "")))
        if not live:
            return
        winner = min(live)
        if winner[1] != self.task.iri:
            raise Stop("blocked", V.TRANSIENT, OTHER_RUN)

    # work -------------------------------------------------------------------

    def _writer(self, rules, entry, store):
        from neptune_memory.backfill import records as R
        from neptune_memory.backfill.writer import Writer
        ctx = R.Context(project=self.task.project, harvested=self.d.harvested(self.task.project),
                        registration=entry["_iri"], source_key=entry["source_key"],
                        tags=self.d.tags())
        try:
            construer = self.d.construer()
        except Exception as exc:  # noqa: BLE001 — ConstruerUnavailable and kin
            cause = getattr(exc, "cause", "")
            if cause == "construer-not-allowed":
                raise Stop("blocked", V.CONFIG, NOT_PERMITTED, settle=True) from None
            from neptune_memory.backfill.construal import ConstruerUnavailable
            if isinstance(exc, ConstruerUnavailable):
                raise Stop("blocked", V.CONFIG, NO_MODEL, settle=True) from None
            raise
        # The construal concurrency ``k`` from the
        # app's config.json (``construal_concurrency``, 1 to 4, default 1:
        # model calls one at a time, as before). With k > 1 the host pool
        # (``construal.HostPool.default()``, 4 per computer) bounds the calls
        # across tasks too; the F12 request budget bounds the graph side for
        # any k. A bad value stops the task [config].
        raw = self.d.concurrency() if hasattr(self.d, "concurrency") else None
        try:
            k = C.concurrency(raw)
        except ValueError:
            raise Stop("blocked", V.CONFIG, BAD_CONCURRENCY, settle=True) from None
        pool = self.d.pool() if k > 1 and hasattr(self.d, "pool") else None
        # SE8-4: an attempt with gen > 1 makes the Decision an Issue resolved
        # with none is missing, instead of waiting one requeue; the attempt
        # fence (R35) refuses an earlier attempt's write whose guard runs
        # after this attempt's Claim. Why, and the limits: Writer's
        # token_requeued docs.
        return Writer(store, ctx, construer=_Active(construer, self.alive), rules=rules,
                      events=self._write_event, concurrency=k, pool=pool,
                      token_requeued=self.task.gen > 1)

    def _window(self, entry) -> Optional[dict]:
        if entry.get("watermark_kind") == "git-sha":
            # Only the frozen ``until``: a code source's ``--lookback-days``
            # first-read bound is measured from it by the fetcher;
            # code has no lookback overlap and no time cursor.
            return {"start": None, "until": int(self.d.now() * 1_000_000), "lookback_s": 0}
        from neptune_memory.backfill import fetch_proc, watermark_kinds as wk
        args = fetch_proc.parse(entry["fetch_command"])
        start = entry.get("watermark")
        return {"start": wk.to_us(start, entry["watermark_kind"]) if start else None,
                "until": int(self.d.now() * 1_000_000),
                "lookback_s": int(getattr(args, "lookback_s", 0) or 0)}

    @staticmethod
    def _use_manifest(writer, units: Sequence[dict]) -> None:
        """The manifest decides each listed unit's concept."""
        if hasattr(writer, "use_manifest"):
            writer.use_manifest(units)

    def _manifest(self, store, writer, fetch, entry) -> List[dict]:
        """This run's unit list: read when it exists (R36: never list twice in
        a run), else listed now and written once, before the first unit."""
        from neptune_memory.backfill import records as R
        # Each call a docs or review listing makes touches progress, and so does a fetch that waits (a GitHub rate
        # limit): set before the manifest early return, so an attempt that
        # reuses the manifest (R36) keeps its fetch-time waits alive too.
        try:
            fetch.on_progress = self.alive
        except AttributeError:
            pass
        rid = self.d.resolve(R.manifest_id(self.task.run_scope, entry["source_key"]))
        rec = store.record(rid)
        self._had_manifest = rec is not None
        if rec is not None:
            from neptune_memory.backfill import nm_lines
            line = nm_lines.parse(rec.get("description"))
            data = store.load_json(rec.get("source") or "").decode("utf-8")
            if not line or line.kind != "nm-manifest" or \
                    R.sha256_text(data) != line.fields.get("sha256"):
                raise Stop("blocked", V.CONFIG, NO_LIST, settle=True)
            units = json.loads(data)["units"]
            # Each unit is written under the concept
            # its entry names, where status reads it; this attempt makes no
            # adoption read over the whole list, as the first one did.
            self._use_manifest(writer, units)
            return units
        self.phase = "list"
        window = self._window(entry)
        self._in_flight = "listing"
        listing = fetch.list(entry.get("watermark"), window)
        self._in_flight = None
        self.n = self.k = len(listing.refs)
        self.progressed()
        # A docs listing's left-out documents:
        # in the worker log now, and in the manifest for ``status``.
        from neptune_memory.backfill import fetch_proc
        skipped = dict(getattr(listing, "skipped", None) or {})
        skip_log = fetch_proc.skip_line(self.task.source_key, skipped)
        if skip_log:
            print(skip_log, file=sys.stderr)
        urls = [listing.urls[r.key] for r in listing.refs]
        entries = [{"key": r.key, "cursor": listing.cursors[r.key],
                    "lookback": listing.lookback[r.key],
                    "unit": writer.unit_iri(listing.urls[r.key], r.key, urls), "rev": r.rev}
                   for r in listing.refs]
        # origin=code: listed by a committed fetcher (an agent-fetch listing,
        # C5, is origin=agent and never gates done). ``until`` is frozen here
        # (R1): the fetched head for code, the window's end for time kinds.
        until = listing.head if window is None or entry.get("watermark_kind") == "git-sha" \
            else window["until"]
        if until is None:
            until = entry.get("watermark") or "0"
        fields = {"origin": "code", "until": str(until), "contiguous": True, "exhausted": True,
                  "host": self._host}
        if entry.get("watermark"):
            fields["start"] = str(entry["watermark"])
        if skip_log:
            fields.update(R.manifest_skip_fields(skipped))
        writer.write_manifest(self.task.run_scope, entries, fields, skipped=skipped)
        self._use_manifest(writer, entries)
        self.event("manifest", units=len(entries))
        self._log_estimate(len(entries))
        return entries

    def _log_estimate(self, n: int) -> None:
        """The time estimate, once the list is made and before the first item
       : the same owner line ``status`` shows, in the worker log.
        Never ends the attempt."""
        from neptune_memory.backfill import status
        from neptune_memory.backfill.owner_text import owner_text_ok
        try:
            learned = self.d.rates() if hasattr(self.d, "rates") else {}
            (row,) = status.estimate([(self.task.source_key, n, 0)], learned=learned,
                                     workers=1)["sources"]
            line = f"{row['line']}; one worker reads this source, one item at a time"
            if status.family(self.task.source_key) not in status.ONE_PART_FAMILIES:
                # The parts are not known before the fetch.
                line += f"; {status.PARTS_UNKNOWN}"
            if owner_text_ok(line):
                print(f"[bf2-exec] estimate: {line}", file=sys.stderr)
            if row["over_one_day"]:
                print(f"[bf2-exec] estimate over 24 h for {self.task.source_key}; this task "
                      f"stops at the R36 24 h wall cap and the requeue sweep starts it again "
                      f"while it progresses (settle --sweep); the run budget is 7 days",
                      file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 — an estimate is a log line only
            print(f"[bf2-exec] estimate not made: {type(exc).__name__}", file=sys.stderr)

    def _warn_budget(self) -> None:
        """The ``construer_max_tokens`` warning, once per
        attempt in the worker log, however many parts or batches follow.
        Never ends the attempt."""
        if self._budget_warned:
            return
        self._budget_warned = True
        try:
            from neptune_memory.backfill.construer_select import max_tokens_text
            _line, warn = max_tokens_text(os.environ)
        except Exception as exc:  # noqa: BLE001 — a log line only
            print(f"[bf2-exec] construer_max_tokens not read: {type(exc).__name__}",
                  file=sys.stderr)
            return
        if warn:
            print(f"[bf2-exec] warning: {warn}", file=sys.stderr)

    def _log_parts_estimate(self, n: int, covered: int) -> None:
        """The estimate by part, once per attempt, as soon as a fetched item
        is found to be read in several parts (the
        11-16 run's 2 items were 11 parts and took 13 minutes against "~1m").
        Exact once every item left is fetched, else "about" (the items not
        fetched yet at the fetched ones' parts per item). Never ends the
        attempt."""
        if self._parts_logged or self._fetched_parts <= self._fetched_items:
            return
        self._parts_logged = True
        from neptune_memory.backfill import status
        from neptune_memory.backfill.owner_text import owner_text_ok
        try:
            learned = self.d.rates() if hasattr(self.d, "rates") else {}
            (row,) = status.estimate([(self.task.source_key, n, covered, self.parts_left())],
                                     learned=learned, workers=1)["sources"]
            line = f"{row['line']}; one worker reads this source, one part at a time"
            if owner_text_ok(line):
                print(f"[bf2-exec] estimate by part: {line}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 — an estimate is a log line only
            print(f"[bf2-exec] estimate by part not made: {type(exc).__name__}",
                  file=sys.stderr)

    def _record_rate(self, units: int, seconds: float, paused: int = 0,
                     parts: int = 0) -> None:
        """This attempt's seconds per item for its family on this computer
       , when it covered at least :data:`RATE_MIN_UNITS` items, or
        items in that many parts, in batches that held no pause
        (``paused`` batches were left out). A failed write is a log line; it
        never changes the verdict."""
        # A few long items read in many parts are as long a sample as many
        # short ones (2 items in 11 parts would otherwise record nothing).
        if max(units, parts) < RATE_MIN_UNITS or seconds <= 0:
            return
        rec = getattr(self.d, "record_rate", None)
        if rec is None:
            return
        # Everything that can raise is inside the try: this runs in work()'s
        # finally, where an escaping error would replace the attempt's verdict.
        try:
            from neptune_memory.backfill import status
            fam = status.family(self.task.source_key)
            # The parts the items were read in, when counted,
            # give the family a rate per part too.
            rec(fam, units, seconds, parts=parts if parts >= units else None)
        except Exception as exc:  # noqa: BLE001
            print(f"[bf2-exec] rate not recorded: {type(exc).__name__}", file=sys.stderr)
            return
        left_out = ""
        if paused:
            left_out = f"; {paused} batch{'es' if paused > 1 else ''} left out as a pause"
        print(f"[bf2-exec] rate: {fam} {seconds / units:.1f} s per item over {units} items "
              f"(recorded{left_out})", file=sys.stderr)

    def _fetch_batch(self, fetch, batch, *, live: bool) -> tuple:
        """``(units, skipped)`` for one batch's entries, streamed. ``live``:
        the heartbeat's item in flight follows the fetch (the batch in hand);
        a batch fetched ahead leaves it on the item being
        written and keeps its own in :attr:`_Ahead.in_flight`."""
        refs = [_ref(e) for e in batch]
        units, skipped = [], []
        # Answers come in ref order, one per ref (streamed), so the
        # unit in flight is the ref after the last answer.
        if live:
            self._in_flight = refs[0].key if refs else None
        for j, item in enumerate(fetch.fetch(refs), 1):
            if live:
                self._in_flight = refs[j].key if j < len(refs) else None
            self.alive()  # each unit arrives as it is read (streamed)
            if isinstance(item, tuple):
                skipped.append(item)
            else:
                units.append(item)
        return units, skipped

    def _fetch_ahead(self, fetch, writer, batch, start: int) -> "_Ahead":
        """The next batch fetched now and its model calls started. Any failure
        is kept and raised when the loop reaches that batch, after the batch
        in hand is written."""
        got = _Ahead(start=start)
        refs = [_ref(e) for e in batch]
        got.in_flight = refs[0].key if refs else None
        t0 = self.d.now()
        try:
            done = 0
            units, skipped = [], []
            for item in fetch.fetch(refs):
                done += 1
                got.in_flight = refs[done].key if done < len(refs) else None
                self.alive()
                (skipped if isinstance(item, tuple) else units).append(item)
            got.units, got.skipped = units, skipped
            got.fetch_s = self.d.now() - t0
            got.spec = writer.prefetch(units)
        except Exception as exc:  # noqa: BLE001 — raised at the batch's own turn
            got.error = exc
            got.fetch_s = self.d.now() - t0
        return got

    def work(self, rules, entry) -> Result:
        self.single_writer()
        store = _ActiveStore(self.d.store(), self.alive)
        writer = self._writer(rules, entry, store)
        fetch = self.d.fetch(entry)
        #: [items, seconds, batches left out]: this attempt's rate,
        #: summed per batch that covered an item. Each batch is timed on its
        #: own, so time between batches is never in it, and a batch slower
        #: than RATE_ITEM_MAX_S per item (a pause inside it) is left out.
        mark: Optional[list] = None
        #: The next batch, fetched and asked ahead: ``_Ahead``.
        ahead = None
        spec = None
        #: Items of this attempt blocked [transient] (the not-saved-yet lines).
        not_saved = 0
        try:
            self._warn_budget()
            entries = self._manifest(store, writer, fetch, entry)
            ev = self.d.evidence(self.task.project, entry)
            covered = set(ev.covered or ())
            todo = [e for e in entries if e["key"] not in covered]
            self.phase, self.n, self.k = "write", len(entries), len(entries) - len(todo)
            # The graph's covered count this attempt starts from: the requeue
            # sweep compares the count at the stop with it (R36 F6).
            # An attempt that made the list itself has progressed already
            # (listing is progress), so it records no count.
            if self._had_manifest:
                self._record_start(len(covered & {e["key"] for e in entries}), True)
            mark = [0, 0.0, 0, 0]
            self._unfetched = len(todo)
            blocked: list = []
            skipped: list = []
            #: Units the construer could not answer for, even alone: skipped
            #: and named, the run goes on.
            failed: list = []
            for i in range(0, len(todo), BATCH):
                self.check_lease()
                batch = todo[i:i + BATCH]
                t0, k0 = self.d.now(), self.k
                #: Seconds this batch's own fetch took while the batch before
                #: it was written: counted in this batch's time.
                lent = 0.0
                if ahead is not None and ahead.start == i:
                    # Fetched, and its model calls started, while the batch
                    # before it was written. A fetch failure is
                    # raised here, where an unprefetched batch is fetched.
                    got, ahead = ahead, None
                    if got.error is not None:
                        self._in_flight = got.in_flight
                        raise got.error
                    units, spec = got.units, got.spec
                    skipped.extend(got.skipped)
                    lent = got.fetch_s
                    fetch_skips = len(got.skipped)
                else:
                    units, sk = self._fetch_batch(fetch, batch, live=True)
                    skipped.extend(sk)
                    fetch_skips = len(sk)
                    # The first batch's model calls overlap its own staging.
                    spec = writer.prefetch(units) if hasattr(writer, "prefetch") else None
                # An item skipped at fetch is not left to fetch.
                self._unfetched = max(0, self._unfetched - fetch_skips)
                self._count_parts(units)
                #: The parts this batch's items are read in: the pause bound
                #: below is per part, so a batch of long items is not left out
                #: of the rate as a pause.
                batch_parts = sum(self._parts_of.get(u.ref.key, 1) for u in units)
                self._log_parts_estimate(len(entries), self.k)
                self.check_lease()
                # The batch's first item until the writer names the one it writes.
                self._in_flight = batch[0]["key"] if batch else None
                nxt = todo[i + BATCH:i + 2 * BATCH]

                def start_next(nxt=nxt, at=i + BATCH):
                    # Called by the writer once this batch's model answers are
                    # in, before its first claim is written: the next batch is
                    # fetched and its model calls start on the prefetch
                    # thread. Nothing of it is written until its own turn.
                    nonlocal ahead
                    if nxt:
                        ahead = self._fetch_ahead(fetch, writer, nxt, at)

                try:
                    results = writer.run(units, spec=spec, ahead=start_next) \
                        if hasattr(writer, "prefetch") else writer.run(units)
                except ConstrualFailed as exc:
                    # The writer halves and isolates by itself; a construal
                    # failure that still reaches here (another writer path)
                    # skips this batch's units by name, never the run.
                    why = C.ITEM_TRUNCATED if isinstance(exc, ConstrualTruncated) \
                        else C.ITEM_BUDGET if isinstance(exc, C.ConstrualOverBudget) \
                        else C.ITEM_REJECTED
                    cause = getattr(exc, "cause", "construal-rejected")
                    results = []
                    for u in units:
                        print(f"[bf2-exec] skipped {u.ref.key}: {cause}", file=sys.stderr)
                        failed.append(C.ItemFailure(u.ref.key, cause, why))
                        self._written(u.ref.key)
                written_parts = 0
                for res in results:
                    if res.blocked is not None:
                        blocked.append(res.blocked)
                        if getattr(res.blocked, "verdict_class", "") != "config":
                            # Operator detail, one line per item the next run
                            # tries again (the needs-a-person ones are printed
                            # below): its key and why, redacted and cut. At
                            # most SKIPPED_RECORDED per attempt, as those; the
                            # rest are counted after the batches.
                            not_saved += 1
                            if not_saved <= SKIPPED_RECORDED:
                                print(f"[bf2-exec] not saved yet: {_error_text(res.blocked)}",
                                      file=sys.stderr)
                    elif getattr(res, "skipped", None) is not None:
                        print(f"[bf2-exec] skipped {res.unit_key}: {res.skipped.cause}",
                              file=sys.stderr)
                        failed.append(res.skipped)
                    else:
                        written_parts += self._parts_of.get(res.unit_key, 1)
                        self.k += 1
                        self.progressed()
                    # Done with in this attempt either way: its parts are no
                    # longer left.
                    self._written(res.unit_key)
                if self.k > k0:
                    # Each batch is timed on its own: the
                    # next batch's fetch, done inside this batch's window, is
                    # that batch's time, not this one's.
                    lent_on = ahead.fetch_s if ahead is not None and ahead.start == i + BATCH \
                        else 0.0
                    dt = self.d.now() - t0 + lent - lent_on
                    if dt <= RATE_ITEM_MAX_S * max(len(batch), batch_parts):
                        mark[0] += self.k - k0
                        mark[1] += dt
                        mark[3] += written_parts
                    else:
                        mark[2] += 1
                self.event("batch", units=len(units), blocked=len(blocked), skipped=len(failed))
        finally:
            if not_saved > SKIPPED_RECORDED:
                print(f"[bf2-exec] not saved yet: ... and {not_saved - SKIPPED_RECORDED} more",
                      file=sys.stderr)
            # A batch asked ahead is never written; its model
            # calls stop after the one in flight (a daemon thread, so it
            # never holds the exit). The next attempt asks again, as for any
            # batch not reached.
            for pending in (spec, getattr(ahead, "spec", None)):
                if pending is not None:
                    pending.close()
            try:
                fetch.close()
            except Exception:  # noqa: BLE001 — closing the reader never changes the verdict
                pass
            # On every way out, as the totals below: run 3b attempt 2 covered
            # 144 items before its sign-in expired, and that is a rate. Up to
            # the last batch finished, not the batch in flight.
            if mark is not None and mark[0]:
                self._record_rate(mark[0], mark[1], mark[2], parts=mark[3])
            # On every way out, an error included: run 3b's auth exit printed
            # no totals although 24 calls had been made.
            print(f"[bf2-exec] construer calls={writer.construer_calls} "
                  f"input_tokens={getattr(writer, 'input_tokens', 0)} "
                  f"output_tokens={getattr(writer, 'output_tokens', 0)}", file=sys.stderr)
        n = len(entries)
        if blocked:
            person = [b for b in blocked if getattr(b, "verdict_class", "") == "config"]
            more = f"; skipped {len(failed)} the assistant could not read" if failed else ""
            self._settle_skipped = failed
            if person:
                for b in person[:SKIPPED_RECORDED]:
                    # Operator detail: every held item's cause (its key may
                    # not pass the owner line's check).
                    print(f"[bf2-exec] needs a person: {getattr(b, 'unit_key', '?')} "
                          f"cause={getattr(b, 'cause', '?')}", file=sys.stderr)
                # The skipped count before the first held item, so a cut at
                # OUTCOME_BYTES never loses it.
                raise Stop("blocked", V.CONFIG,
                           NEEDS_PERSON.format(b=len(person), n=n) + more + held_tail(person),
                           settle=True)
            raise Stop("blocked", V.TRANSIENT, NOT_SAVED.format(b=len(blocked), n=n) + more,
                       settle=bool(failed))
        if failed:
            reason = skipped_line(n - len(skipped) - len(failed), n, failed)
            res = Result("done", None, reason, 0, units=n, covered=self.k, skipped=failed)
            # The run report (the status record) names them (R18): settled now,
            # since a done work task is otherwise not settled until its gate.
            self._settle_skipped = failed
            return res
        reason = READ_DONE.format(k=n - len(skipped), n=n)
        return Result("done", None, reason, 0, units=n, covered=self.k)

    # gate -------------------------------------------------------------------

    def gate(self, entry) -> Result:
        from neptune_memory.backfill import core, watermark_kinds as wk
        self.phase = "check"
        ev = self.d.evidence(self.task.project, entry)
        if ev.manifest is None:
            raise Stop("blocked", V.TRANSIENT, NO_LIST, settle=True)
        kind = entry["watermark_kind"]
        repo = self.d.repo(entry)

        def cas(expected, new):
            faults.fault_point("before_cas")
            rows = self.d.advance(self.task.project, entry, expected, new, repo)
            faults.fault_point("after_cas")
            return rows

        # The lookback is the vetted command's (R4): the manifest line has no
        # field for it, and a time source's advance is capped by it.
        lookback_s = 0
        if kind != "git-sha":
            from neptune_memory.backfill import fetch_proc
            lookback_s = int(getattr(fetch_proc.parse(entry["fetch_command"]), "lookback_s", 0))
        manifest = core.Manifest(ev.manifest.source_key, kind, ev.manifest.units, True,
                                 ev.manifest.exhausted, lookback_s)
        self.n, self.k = len(manifest.units), len(ev.covered or ())
        try:
            res = core.gate(manifest, ev.covered, entry.get("watermark"), cas=cas,
                            compare=lambda a, b: wk.compare(a, b, kind, repo))
        except (core.ForwardOnlyViolation, wk.HistoryRewritten, wk.MalformedRegistration):
            raise Stop("blocked", V.CONFIG, "the saved position of this source cannot move "
                       "forward, so it was not changed", settle=True) from None
        outcome = f"{res.outcome}; {res.reason}" if res.reason else res.outcome
        if res.exit_code != 0:
            raise Stop("blocked", V.TRANSIENT, outcome, settle=True)
        return Result("done", None, outcome, 0, units=self.n, covered=self.k)

    # one attempt --------------------------------------------------------------

    def _terminal(self, status: str, cls: Optional[str], reason: str) -> bool:
        """The fenced terminal update; True when it landed."""
        verdict = V.Verdict(status, cls, reason)
        # The attempt is this task's memory:dispatch_gen (read_task checked it
        # is an int >= 1 and equals claimed_gen): only Submit bumps it, every
        # attempt follows one Submit, and a task belongs to one run, so gen N
        # is the run's N-th submit of it, its N-th attempt unless it was
        # submitted twice before one claim (a hard-coded 1 read
        # "1/3" on every attempt). render_outcome caps the display at 3. This
        # is the attempt number, not verdict.attempts_without_progress (which needs the
        # first-claim and nm-pass gens); the two agree until an attempt
        # progresses. Display only: the requeue sweep counts attempts without
        # progress from dispatch_gen and the coverage it reads in the graph
        # (requeue.attempts), never from this prefix.
        n = self.task.gen if cls in V.REQUEUE_CLASSES else 0
        text = _cut(V.render_outcome(verdict, n))
        faults.fault_point("before_terminal_update")
        rows = self.d.update(self.task.iri, gen=self.task.gen, status=status, outcome=text)
        if rows:
            return True
        # A lost reply of a write that landed reads back as ours.
        back = self.d.read(_TASK, {"tid": self.task.iri}) or []
        return bool(back) and back[0].get("outcome") == text and back[0].get("status") != \
            STATUS_ACTIVE

    def _settle(self, paused: Optional[dict] = None) -> None:
        faults.fault_point("before_settle")
        extra = {}
        if self._settle_skipped:
            # Only when there is something to name: settle doubles without the
            # keyword stay valid.
            extra["skipped"] = {self.task.source_key: [
                {"unit": f.unit_key, "why": f.reason}
                for f in self._settle_skipped[:SKIPPED_RECORDED]]}
            extra["skipped_count"] = {self.task.source_key: len(self._settle_skipped)}
        try:
            self.d.settle(self.task.project, run_scope=self.task.run_scope,
                          run_key=self.task.run_key, source=self.task.source_key, paused=paused,
                          **extra)
        except Exception as exc:  # noqa: BLE001 — a failed settle never changes the task
            # The error and its traceback (so the
            # cause took a code read).
            print(f"[bf2-exec] settle failed: {_error_text(exc)}\n{_traceback_text(exc)}",
                  file=sys.stderr)

    def run(self) -> Result:
        """One attempt, under this task's graph request budget (F12)."""
        from neptune_memory import graph
        budget = getattr(self.d, "budget", None)
        try:
            self.budget = budget() if budget is not None else None
        except Exception as exc:  # noqa: BLE001 — no budget is never a reason to stop
            print(f"[bf2-exec] request budget not made: {type(exc).__name__}", file=sys.stderr)
            self.budget = None
        prev = graph._set_request_budget(self.budget.take if self.budget else None)
        try:
            return self._attempt()
        finally:
            self._fence_off()
            graph._set_request_budget(prev)
            if self.budget is not None:
                print(self.budget.line(), file=sys.stderr)

    def _attempt(self) -> Result:
        # 1. Session first (R38 F1), before any other call.
        session = self.d.session()
        if os.environ.get("NEPTUNE_MEMORY_AUDIT") == "0":
            print("NM-BACKFILL WARN cause=audit-off", file=sys.stderr)
        try:
            self.task = self.read_task()
        except _ForgedTask as forged:
            return self._finish_unwritten("failed", V.CONFIG,
                                          "this task was not planned by the backfill",
                                          gen=forged.gen)
        except Stop as stop:
            if stop.code:
                return Result("", None, stop.reason, stop.code)
            return Result(stop.status, stop.cls, stop.reason, 1)
        except LeaseLost as lost:
            print(f"[bf2-exec] lease lost: {lost}; nothing written", file=sys.stderr)
            return Result("", None, "lease lost", 3, lease_lost=True)
        except Exception as exc:  # noqa: BLE001 — the task read itself failed
            # Nothing is known about the task yet, so no verdict can be
            # written: an expired sign-in is exit 4 (R40), anything else exit
            # 1, and worker-loop classifies it.
            auth = _is_auth(exc)
            print(f"[bf2-exec] task read failed: {_error_text(exc)} "
                  f"verdict={V.AUTH if auth else 'none'}; nothing written", file=sys.stderr)
            if auth:
                return Result("", V.AUTH, SIGN_IN["aws"], 4)
            return Result("", None, STOPPED, 1)
        from neptune_memory.backfill.requeue import REQUEUED_PREFIX
        if self.task.outcome.startswith(REQUEUED_PREFIX):
            # The worker log names an automatic restart.
            print(f"[bf2-exec] started again on its own: "
                  f"{self.task.outcome[len(REQUEUED_PREFIX):]}", file=sys.stderr)
        # This computer ran this attempt (the sweep's home check before a
        # list of items exists); its covered count comes after the list.
        self._record_start(None, False)
        if not session:
            return self._finish(Stop("failed", V.CONFIG, NO_SESSION))
        self._host, self._version = self.d.host(), self.d.version()
        self.hb = Heartbeat(self, self.hb_s)
        try:
            self.hb.beat()
            if self.hb.lost.is_set():
                raise LeaseLost("lost before the first beat")
            self.hb.start()
            self._fence_on()
            rules, entry = self.setup()
            result = self.work(rules, entry) if self.task.role == "work" else self.gate(entry)
            return self._finish(result)
        except Stop as stop:
            return self._finish(stop)
        except LeaseLost:
            self._fence_off()
            self.hb.join()
            print(f"[bf2-exec] lease lost: nothing more is written covered={self.k}/{self.n}",
                  file=sys.stderr)
            return Result("", None, "lease lost", 3, lease_lost=True, units=self.n,
                          covered=self.k)
        except AuthExpired as exc:
            reason = SIGN_IN.get(exc.credential, SIGN_IN_OTHER)
            self._log_stop(exc, V.AUTH)
            # code=4 through _finish: a verdict lost to a lease keeps exit 3.
            return self._finish(Stop("blocked", V.AUTH, reason, code=4))
        except Exception as exc:
            from neptune_memory.backfill.redaction import RedactionUnavailable
            if isinstance(exc, RedactionUnavailable):
                self._log_stop(exc, V.CONFIG)
                return self._finish(Stop("blocked", V.CONFIG, exc.owner_line.rstrip("."),
                                         settle=True))
            from neptune_memory.backfill.fetch_proc import FetchProblem
            if isinstance(exc, FetchProblem):
                # The worker log is the only record of why the source could
                # not be read.
                self._log_fetch_problem(exc)
                if exc.cls == "transient":
                    return self._finish(Stop("blocked", V.TRANSIENT,
                                             "the source could not be read this time"))
                why = (exc.line or "this source needs to be set up again").rstrip(".")
                return self._finish(Stop("blocked", V.CONFIG, why, settle=True))
            if _is_auth(exc):
                # An expired sign-in after the task was read (run 3b: the
                # construer's keys, after 3560 s): the verdict is written,
                # blocked [auth] (the SOP: blocked, never failed), before exit
                # 4. Only when that write itself fails (the
                # memory service's sign-in has expired too) is nothing
                # written, and the exit is still 4.
                self._log_stop(exc, V.AUTH)
                return self._finish(Stop("blocked", V.AUTH, SIGN_IN["aws"], code=4))
            from neptune_memory.backfill.coverage import FetchFailed
            if isinstance(exc, FetchFailed):
                # Review-2 M2: after _is_auth, so expired keys behind it stay
                # [auth] (exit 4). Raised out of d.evidence in the work loop
                # and the gate; transient, so the sweep requeues it (capped
                # at 3 attempts) and nobody is asked to press Retry.
                self._log_stop(exc, V.TRANSIENT)
                return self._finish(Stop("blocked", V.TRANSIENT, SAVED_UNREAD))
            if isinstance(exc, ConstrualFailed):
                # Never the plain "unexpected error" block: the
                # work loop skips such units by name; one that escapes it is a
                # retryable block with its own plain reason.
                self._log_stop(exc, V.TRANSIENT, extra=f"({exc.cause})")
                return self._finish(Stop("blocked", V.TRANSIENT, CONSTRUAL_STOPPED))
            from neptune_memory import graph as _graph
            if _graph._is_transient_bedrock_error(exc):
                # Bedrock stayed throttled or busy past the
                # construer's bounded retries (more likely with
                # construal_concurrency > 1): a retryable block, never the
                # plain crash block.
                self._log_stop(exc, V.TRANSIENT, extra="(model busy)")
                return self._finish(Stop("blocked", V.TRANSIENT, MODEL_BUSY))
            self._log_stop(exc, None)
            # The classifier's plain block for an unclassified crash (R18,
            # verdict.classify child-nonzero): not requeued by itself, exit 1.
            return self._finish(Stop("blocked", None, STOPPED), code=1)

    def _log_stop(self, exc: BaseException, cls: Optional[str], extra: str = "") -> None:
        """One worker-log line for an attempt an exception ended:
        the exception's class and message (redacted, then cut), the verdict
        class, the units covered of the units listed and the attempt."""
        task = self.task
        print(f"[bf2-exec] stopped: {_error_text(exc)}{(' ' + extra) if extra else ''} "
              f"verdict={cls or 'none'} covered={self.k}/{self.n} "
              f"attempt={task.gen if task else '-'}", file=sys.stderr)

    def _log_fetch_problem(self, exc) -> None:
        """One worker-log line for a fetch that did not deliver: its class,
        the source, the unit in flight (``listing`` while listing), the
        attempt and the problem's detail (the fetcher's error and its stderr
        tail), redacted first and then cut to ``FETCH_LOG_BYTES``."""
        from neptune_memory.backfill.fetch_proc import redact_detail
        detail = redact_detail(str(getattr(exc, "detail", "") or ""))
        raw = detail.encode("utf-8")
        if len(raw) > FETCH_LOG_BYTES:
            detail = raw[-FETCH_LOG_BYTES:].decode("utf-8", "ignore")
        task = self.task
        # The fetcher names the unit it failed on; without its error line (it
        # died) the unit in flight of the streamed answers is the next guess.
        unit = getattr(exc, "unit", "") or self._in_flight or "-"
        print(f"[bf2-exec] stopped: FetchProblem ({exc.cls}) "
              f"source={task.source_key if task else '-'} unit={unit} "
              f"attempt={task.gen if task else '-'}: {detail or 'no detail'}",
              file=sys.stderr)

    def _finish_unwritten(self, status, cls, reason, *, gen: int) -> Result:
        """A verdict for a task that is not ours to run (forged): fenced on
        the generation that was read; nothing else runs."""
        rows = self.d.update(self.d.resolve(self.task_iri), gen=gen, status=status,
                             outcome=_cut(V.render_outcome(V.Verdict(status, cls, reason), 0)))
        return Result(status, cls, reason, 0 if rows else 1)

    def _finish(self, outcome, code: Optional[int] = None) -> Result:
        # The terminal update keeps its own CAS, and the settle after it runs
        # once the task is no longer active: neither passes the fence.
        self._fence_off()
        if self.hb is not None:
            # No beat starts after this (F5 item 2). A beat already in flight
            # cannot overwrite the verdict: the fenced update needs the task
            # active, so after the terminal update it writes nothing.
            self.hb.join()
        if isinstance(outcome, Stop):
            res = Result(outcome.status, outcome.cls, outcome.reason,
                         outcome.code or (3 if outcome.status != "done" else 0),
                         units=self.n, covered=self.k)
            settle_after = outcome.settle
        else:
            res, settle_after = outcome, self.task.role == "gate" or bool(self._settle_skipped)
        if code is not None:
            res.code = code
        try:
            landed = self._terminal(res.status, res.cls, res.reason)
        except Exception as exc:  # noqa: BLE001 — an unwritable verdict: worker-loop classifies
            auth = _is_auth(exc)
            print(f"[bf2-exec] terminal update failed: {_error_text(exc)}; the verdict "
                  f"{res.status} [{res.cls or 'none'}] was not written", file=sys.stderr)
            if auth:
                return Result("", V.AUTH, SIGN_IN["aws"], 4, units=self.n, covered=self.k)
            # Not written: the result line says so ("unwritten"), not the
            # verdict it meant to write.
            return Result("", res.cls, res.reason, 1, units=self.n, covered=self.k)
        if not landed:
            print("[bf2-exec] lease lost: the verdict was not written", file=sys.stderr)
            return Result("", None, "lease lost", 3, lease_lost=True, units=self.n,
                          covered=self.k)
        if settle_after:
            paused = {self.task.source_key: res.reason} if res.status != "done" else None
            self._settle(paused)
        return res


class _ForgedTask(Exception):
    def __init__(self, gen: int):
        super().__init__("forged task")
        self.gen = gen


@dataclass
class _Ahead:
    """The next batch, fetched and asked ahead."""

    start: int
    units: list = field(default_factory=list)
    skipped: list = field(default_factory=list)
    spec: object = None
    error: Optional[BaseException] = None
    in_flight: Optional[str] = None
    #: Seconds its fetch took (the batch's own time in the rate).
    fetch_s: float = 0.0


def _ref(entry: dict) -> UnitRef:
    adapter, root, unit_id = entry["key"].split(":", 2)
    return UnitRef(adapter=adapter, root_id=root, unit_id=unit_id, rev=entry["rev"])


#: Longest exception message one worker-log line carries (after redaction).
ERROR_LOG_CHARS = 1000


def _error_text(exc: BaseException) -> str:
    """``<Class>: <message>`` for the worker log: redacted first (the
    backfill's fail-closed path, ``fetch_proc.redact_detail``), cut after, so
    a cut never leaves a fragment of a secret. The raw text
    is bounded before redaction only at a size no message reaches.

    Graph and STS errors name the graph endpoint (an infrastructure secret)
    or a role ARN with its account, which the secret scanner keeps; the graph
    layer's own error sanitiser (``graph._sanitize_error``) strips both
    first, as it does for the memory service's tool errors."""
    try:
        # Both imports inside the try: a failed import is
        # a log line, never an exception out of a settle error handler.
        from neptune_memory.backfill.fetch_proc import redact_detail
        from neptune_memory.graph import _sanitize_error
        msg = redact_detail(_sanitize_error(str(exc)[:16384]))
    except Exception:  # noqa: BLE001 — a log line never ends the attempt
        msg = "(message not shown: it could not be redacted)"
    msg = " ".join(msg.split())
    if len(msg) > ERROR_LOG_CHARS:
        msg = msg[:ERROR_LOG_CHARS] + "..."
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


#: Characters of a traceback in the worker log (after redaction).
TRACEBACK_LOG_CHARS = 4_000


def _traceback_text(exc: BaseException) -> str:
    """The traceback's frames for the worker log (a bare "settle failed:
    TypeError" names no line). Frames only: the message is
    :func:`_error_text`'s. Redacted like it, then cut from the front, so the
    innermost frames are kept."""
    try:
        # Both imports inside the try, as in _error_text.
        from neptune_memory.backfill.fetch_proc import redact_detail
        from neptune_memory.graph import _sanitize_error
        text = redact_detail(_sanitize_error(
            "Traceback (most recent call last):\n"
            + "".join(traceback.format_tb(exc.__traceback__))[-16384:])).rstrip()
    except Exception:  # noqa: BLE001 — a log line never ends the attempt
        return "(traceback not shown: it could not be redacted)"
    if len(text) > TRACEBACK_LOG_CHARS:
        text = "..." + text[-TRACEBACK_LOG_CHARS:]
    return text


def _is_auth(exc: BaseException) -> bool:
    """Only ExpiredToken / NoCredentials / no credentials are sign-in (R40 F21),
    and keys the graph refused (AccessDenied "Authentication Failed",
    ``graph._is_rejected_keys``; 7p). Any other AccessDenied (a
    missing permission) is not."""
    text = f"{type(exc).__name__}: {exc}"
    seen = set()
    cur = exc.__cause__ or exc.__context__
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        text += f"\n{type(cur).__name__}: {cur}"
        cur = cur.__cause__ or cur.__context__
    if any(m in text for m in ("ExpiredToken", "NoCredentials",
                               "Unable to locate credentials")):
        return True
    try:
        from neptune_memory.graph import _is_rejected_keys
    except Exception:  # noqa: BLE001 — a classifier never raises
        return False
    return _is_rejected_keys(text)


def _heartbeat_interval() -> float:
    raw = os.environ.get("NM_TEST_HEARTBEAT_S")
    if raw:
        try:
            from neptune_memory.graph import _is_local_endpoint
            if _is_local_endpoint():
                return max(0.05, float(raw))
        except Exception:  # noqa: BLE001
            pass
    return float(HEARTBEAT_S)


def main(argv: Optional[Sequence[str]] = None, *, deps: Deps = None, out=None) -> int:
    """``neptune-memory-backfill exec --task <iri>`` (worker-loop's executor branch)."""
    import argparse
    from neptune_memory.backfill import cli
    out = out or sys.stdout
    p = argparse.ArgumentParser(prog=f"{cli.PROG} exec", add_help=False)
    p.add_argument("--task", required=True)
    try:
        a, _extra = p.parse_known_args(list(sys.argv[1:] if argv is None else argv))
    except SystemExit:
        return cli.ERROR
    cli.fill_env(os.environ)
    ex = Executor(a.task, deps=deps, out=out)
    try:
        res = ex.run()
    except Exception as exc:  # noqa: BLE001 — the result line is the contract (§4.7)
        # Anything that escaped the attempt (the session read, a forged
        # task's verdict write): no verdict was written; worker-loop
        # classifies it from the exit code.
        auth = _is_auth(exc)
        print(f"[bf2-exec] stopped: {_error_text(exc)} verdict={V.AUTH if auth else 'none'} "
              f"covered={ex.k}/{ex.n}; nothing written", file=sys.stderr)
        res = (Result("", V.AUTH, SIGN_IN["aws"], 4, units=ex.n, covered=ex.k) if auth
               else Result("", None, STOPPED, 1, units=ex.n, covered=ex.k))
    print(res.line(), file=out)
    out.flush()
    return res.code
