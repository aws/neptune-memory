# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``NM_FAULT_AT`` / ``NM_FAULT_MODE``: the crash-point seam of the v2
executor, planner and pin script (backfill v2 design §7.2; test plan §2.6). TEST-ONLY behaviour, honoured ONLY on a local endpoint.

A v2 call site marks a point it can be crashed at::

    faults.fault_point("after_unit_create")
    faults.fault_point("after_evidence", k)      # k = claim ordinal, 1-based

Unarmed (no ``NM_FAULT_AT``) a call fires nothing; its cost is the two
endpoint checks of ``_local()`` (about 1.5-2 µs measured), negligible per claim. On a local endpoint
the call site itself is validated every time, armed or not, so a misspelt
point or a missing / stray ordinal fails the first test that reaches it
rather than silently never firing. Against a non-local endpoint nothing is
validated and nothing raises (a test-only seam never aborts a real run).

**Arming.** ``NM_FAULT_AT=<point>[:<k>]``. An indexed point (``after_*:<k>``
in the plan) with ``:<k>`` fires only at ordinal ``k``; a bare indexed point
fires at its first hit. An un-indexed point takes no ``:<k>``. A malformed
spec, an unknown point or a struck point raises ``ValueError`` at the first
call site reached while armed.

**Modes** (``NM_FAULT_MODE``, default ``kill``):

* ``kill`` — ``SIGKILL`` to this process (a crash: no cleanup, no finally);
* ``exit`` — ``raise SystemExit(137)`` (unwinds ``finally`` blocks);
* ``stop`` — ``SIGSTOP`` to this process (design v3.2 F5): the test resumes
  it with ``SIGCONT`` (e.g. after its lease has passed) and execution
  continues PAST the point.

A point fires at most once per process, so a resumed ``stop`` never stops
again; the check-and-set is under a lock, so concurrent threads fire once.
**Once across processes:** with ``NM_FAULT_ONCE=<path>``
the firing process first creates ``<path>`` with ``O_CREAT|O_EXCL``; any
process that finds it already there (e.g. the replay attempt of
``c_fence::test_stale_attempt_mid_unit``, which inherits the same env)
runs through the point. Without it, every process that inherits
``NM_FAULT_AT`` fires once.

**Local only (design R28 "one shared ``_is_local_endpoint()``
predicate", STM X-10).** When armed against a non-local endpoint the seam
prints one ``NM_FAULT_AT ignored (non-local endpoint)`` line to stderr and
does nothing: a stray env var can never crash a process that talks to a
real graph. "Local" is ``graph._is_local_endpoint()`` AND
``graph._sending_graph_is_local()`` (the cached client that would send is
local too; R28 11-M2).

**Reporting.** Before firing it prints
``[nm-fault] fire <spec> mode=<mode> pid=<pid>`` to stderr and, when
``NM_FAULT_LOG`` names a file, appends one JSON line
``{"event": "fire", "point", "ordinal", "spec", "mode", "pid", "ts"}``
(fsynced, so it survives the ``SIGKILL`` that follows). A ``stop`` that is
resumed appends ``{"event": "resumed", ...}``.
"""
from __future__ import annotations

import json
import os
import re
import signal
import sys
import threading
import time
from dataclasses import dataclass

ENV_AT = "NM_FAULT_AT"
ENV_MODE = "NM_FAULT_MODE"
ENV_LOG = "NM_FAULT_LOG"
ENV_ONCE = "NM_FAULT_ONCE"
MODES = ("kill", "exit", "stop")

# Test plan §2.6 (v1.3 per-unit order; struck names removed) and design
# §7.2 v3.3. Un-indexed points:
POINTS = (
    "after_manifest", "after_unit_create", "after_pass_create", "after_pass_body",
    "after_construal_record", "before_construed_stamp", "before_cas", "after_cas",
    "before_terminal_update", "before_settle", "planner_before_batch", "pin_after_create",
    # Not in TP §2.6's list but a parameter of the c_fence row
    # test_stale_attempt_mid_unit (TP v1.4 M-6; design M-6 machine JSON
    # content-addressed): the stale attempt stops after its model call and
    # before its machine-JSON upload. T-bf2-15 review M6(a); the TP §2.6
    # omission is routed to the conductor.
    "after_model_before_upload",
)
# Per-claim points, ``<point>:<k>``, written parent-first (design R24, F2).
# ``after_write_before_embedding`` (v3.6.5 SE9-4) NAMES the state left when
# the C18 write's ``embed_deferred`` segment zero-rows (node, edges and
# Interaction committed, the writer token ``memory:writerNonce`` set, no
# vector). Firing this point alone
# after a normal write does NOT make that torn node: the write already
# embedded. Neither this seam nor the fault proxy (no query rewriting) can
# produce the zero-row; the test must seed the torn node directly, which
# design R24 item 5 allows ("or by seeding that torn node directly").
INDEXED = (
    "after_write_before_embedding", "after_issue", "after_position", "after_argument",
    "after_evidence", "after_resolve", "after_resolve_before_decision",
    "after_decision_preread", "after_decision",
)

_fired = False
_warned = False
_fire_lock = threading.Lock()


@dataclass(frozen=True)
class FaultSpec:
    point: str
    ordinal: int | None
    spec: str

    def matches(self, point: str, k: int | None) -> bool:
        return point == self.point and (self.ordinal is None or self.ordinal == k)


def parse(spec: str) -> FaultSpec:
    """Parse ``<point>[:<k>]``; raise ``ValueError`` on anything else."""
    raw = (spec or "").strip()
    name, sep, n = raw.partition(":")
    if name in POINTS:
        if sep:
            raise ValueError(f"{ENV_AT}={spec!r}: {name!r} takes no ordinal")
        return FaultSpec(name, None, raw)
    if name in INDEXED:
        if not sep:
            return FaultSpec(name, None, raw)
        # ASCII digits only, no sign, no leading zero (str.isdigit took
        # Arabic-Indic digits).
        if not re.fullmatch(r"[1-9][0-9]*", n):
            raise ValueError(f"{ENV_AT}={spec!r}: ordinal must be an integer >= 1")
        return FaultSpec(name, int(n), raw)
    raise ValueError(f"{ENV_AT}={spec!r}: unknown fault point {name!r}")


def _check_call_site(point: str, k: int | None) -> None:
    if point in POINTS:
        if k is not None:
            raise ValueError(f"fault_point({point!r}): un-indexed point called with k={k!r}")
    elif point in INDEXED:
        if not isinstance(k, int) or isinstance(k, bool) or k < 1:
            raise ValueError(f"fault_point({point!r}): indexed point needs k >= 1, got {k!r}")
    else:
        raise ValueError(f"fault_point({point!r}): unknown fault point")


def _local() -> bool:
    # The ONE shared predicate (design §7 R28); never a private host list.
    # AND the client that would send must be local too (R28 11-M2): an env/_endpoint that reads local while a cached client
    # still points at the team graph is not a local process.
    from neptune_memory import graph as _graph
    return _graph._is_local_endpoint() and _graph._sending_graph_is_local()


def _report(event: str, s: FaultSpec, mode: str) -> None:
    path = os.environ.get(ENV_LOG)
    if not path:
        return
    rec = {"event": event, "point": s.point, "ordinal": s.ordinal, "spec": s.spec,
           "mode": mode, "pid": os.getpid(), "ts": time.time()}
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (json.dumps(rec) + "\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)


def _claim() -> bool:
    """Take this process's one shot, atomically across threads and, with
    ``NM_FAULT_ONCE``, across processes. False: someone already fired."""
    global _fired
    with _fire_lock:
        if _fired:
            return False
        _fired = True           # set first: a lost cross-process race still uses our shot
        path = os.environ.get(ENV_ONCE)
        if path:
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                return False
            try:
                os.write(fd, str(os.getpid()).encode())
            finally:
                os.close(fd)
        return True


def fault_point(point: str, k: int | None = None) -> None:
    """Crash, exit or stop here when ``NM_FAULT_AT`` names this point."""
    global _warned
    raw = os.environ.get(ENV_AT)
    # The call site is validated only on a local endpoint: there a misspelt point or a bad ordinal fails the first test that
    # reaches it, armed or not; against a real graph a test-only seam must
    # never abort the run, armed or not (the non-local "no
    # fault, no raise" rule below). The literal-name check for every call
    # site is static (test_bf2_static).
    if not _local():
        if raw and not _warned:
            _warned = True
            print(f"[nm-fault] {ENV_AT} ignored (non-local endpoint)", file=sys.stderr, flush=True)
        return
    _check_call_site(point, k)
    if not raw or _fired:
        return
    s = parse(raw)
    mode = (os.environ.get(ENV_MODE) or "kill").strip()
    if mode not in MODES:
        raise ValueError(f"{ENV_MODE}={mode!r}: expected one of {', '.join(MODES)}")
    if not s.matches(point, k):
        return
    if not _claim():
        return
    spec = f"{point}:{k}" if k is not None else point
    print(f"[nm-fault] fire {spec} mode={mode} pid={os.getpid()}", file=sys.stderr, flush=True)
    _report("fire", FaultSpec(point, k, s.spec), mode)
    if mode == "exit":
        raise SystemExit(137)
    if mode == "stop":
        os.kill(os.getpid(), signal.SIGSTOP)      # returns after SIGCONT
        _report("resumed", FaultSpec(point, k, s.spec), mode)
        return
    os.kill(os.getpid(), signal.SIGKILL)
