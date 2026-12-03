# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One crash classifier for every post-run path (backfill v2 design R18, C16).

The classifier is a pure module: it reads an ``Observation`` of
how an attempt stopped and returns the one ``Verdict`` every path must write
(DEC B4 rows 1-4, 7-8, 10-12, 13 and the pane-destroyed / session-ended /
timeout part of 15). The worker plane (bin/worker-loop,
bin/worker-supervisor, live_dispatch.py) and the ProcedureRun / TaskAwait
replies are wired to it, behind decision D9 (the v4 "crash = failed" becomes
"crash = blocked" for backfill run tasks).

Rules (design R18, R36, R40):

* Any stop without an agent verdict is ``blocked`` (resumable). "worker-loop
  lost" gives the same status as "child exited".
* Configuration errors (DEC B4 row 13: malformed session, agent config,
  backend refused) stay ``failed [config]``.
* Pre-run / dispatch refusals (rows 5, 6, 9, 14 and the busy / not-ready
  part of 15) keep today's mainline verdicts unchanged; they are listed here
  only so every automated writer of blocked/failed reads one table.
* The outcome text is ``[<class> <n>/<cap>] <plain reason>``. The prefix is
  for display: the requeue cap is counted from ``memory:dispatch_gen`` and
  the last-progress gen (v3.2 F6), never parsed back from the outcome, because
  any caller can overwrite the outcome. An overwrite can only make the count
  larger (fail safe): ``pg=`` is read only from the executor's own heartbeat
  shape ``[running] host=<h> ...``, so an outside write that carries a
  ``pg=`` cannot reset it. A write that forges
  the heartbeat itself is not detected here.
* Attempts that ended with executor exit 4 (``[auth]``) are excluded from the
  cap (v3.3 M2): a graph sign-in pause never consumes the ``[lost]`` cap.

The classifier writes only ``memory:outcome`` (plus the status edge); no
property outside ``ia_schema.allowed_properties(memory:Task)``.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Iterable, Optional

from neptune_memory.redact import redact_text

log = logging.getLogger(__name__)

# ── vocabulary ──────────────────────────────────────────────────────────────

#: Outcome prefix classes (design C16). ``None`` (no prefix) is a plain block
#: that waits for a person.
TRANSIENT = "transient"
TIMEOUT = "timeout"
TIMEOUT_PROGRESS = "timeout-progress"
AUTH = "auth"
LOST = "lost"
CONFIG = "config"
CLASSES = frozenset({TRANSIENT, TIMEOUT, TIMEOUT_PROGRESS, AUTH, LOST, CONFIG})

#: Classes the requeue sweep (``requeue``, launched by the supervisor)
#: requeues automatically, bounded by ``CAP`` attempts without progress.
#: ``[auth]`` and ``[config]`` wait for a person, so neither is in this set.
REQUEUE_CLASSES = frozenset({TRANSIENT, TIMEOUT, TIMEOUT_PROGRESS, LOST})

#: Attempts without progress before a requeueable block stays blocked (R18 F6,
#: R20, R36).
CAP = 3

#: Executor exit code of an attempt that stopped on expired sign-in (design
#: §4.9 error table: ``AuthExpired`` → exit 4 → ``[auth]``).
EXIT_AUTH = 4

#: Observers (R18).
CHILD_EXIT = "child-exit"
WORKER_LOOP_LOST = "worker-loop-lost"
SLOT_LOST = "slot-lost"
OBSERVED_TIMEOUT = "timeout"
#: Not a post-run observer: a dispatch / pre-run refusal (rows 5, 6, 9, 14,
#: 15-busy) or a configuration check reported by the writer.
REFUSAL = "refusal"
OBSERVERS = frozenset({CHILD_EXIT, WORKER_LOOP_LOST, SLOT_LOST, OBSERVED_TIMEOUT, REFUSAL})

#: Deterministic title prefixes of generated tasks (R36: the deadline is set
#: per role in code, keyed on the title; no task property carries it, V-4).
TITLE_PREFIX = "backfill-v2 "
#: Idle timeout per role, seconds (R36 default 900 s). The wall cap is 24 h.
IDLE_TIMEOUT_S = {"work": 900, "gate": 900}
#: Wall cap (R36, design §9.1 "idle 900 s, wall 24 h"), applied per attempt
#: by worker-loop's executor branch (``_bf2_deadlines``); a task it stops
#: after progress is ``[timeout-progress]`` and the requeue sweep starts it
#: again. Pinned by test_role_deadline_from_title.
WALL_CAP_S = 24 * 3600

@dataclass(frozen=True)
class Observation:
    """What the observing process saw when an attempt stopped.

    ``event`` names the DEC B4 trigger the writer detected (see ``_EVENTS``);
    ``exit_code`` is the child's exit code (negative = signal, as subprocess
    reports it); ``shutdown`` is the worker-loop shutdown flag; ``transient``
    is this attempt's log-tail TRANSIENT verdict (``_crash_was_transient``)
    and ``transient_exhausted`` that worker-loop's own in-process TRANSIENT
    retries are spent; ``progressed`` is whether this attempt staged or
    covered a unit; ``detail`` is free text for the reason. ``classify``
    redacts it (``neptune_memory.redact``) before it enters the outcome, so
    no writer has to."""

    observer: str
    event: str
    exit_code: Optional[int] = None
    shutdown: bool = False
    transient: bool = False
    transient_exhausted: bool = False
    progressed: bool = False
    detail: str = ""

    def __post_init__(self):
        # A string or bool exit code would compare wrongly (or raise a bare
        # TypeError) deep in classify(); refuse it here.
        if self.exit_code is not None and (isinstance(self.exit_code, bool)
                                           or not isinstance(self.exit_code, int)):
            raise TypeError(f"exit_code must be an int or None, not {self.exit_code!r}")


@dataclass(frozen=True)
class Verdict:
    status: str                 # "blocked" | "failed"
    cls: Optional[str]          # one of CLASSES, or None for a plain block
    reason: str                 # plain words, no ids or codes beyond the prefix
    human_step: str = ""        # what a person does when it is not requeued

    @property
    def resumable(self) -> bool:
        """Blocked is resumable (TaskUpdate backlog + Submit re-runs only this
        task); failed is the permanent state."""
        return self.status == "blocked"


# Event -> (observer, status, class, reason, human step). Row numbers are
# DEC B4, the design's crash table.
_STEP_RESUME = ("Read the outcome, fix what it names if anything, then set the "
                "task back to backlog and submit it; the run resumes from what "
                "is already covered.")
_STEP_CONFIG = ("Fix the configuration the outcome names, then retry the task; "
                "retrying without a fix fails the same way.")
_EVENTS = {
    # rows 1-2: worker-supervisor reaps a dead worker-loop (was failed
    # worker_crashed[_no_pid]; D9 reverses it to blocked [lost]).
    "no-pid": (WORKER_LOOP_LOST, "blocked", LOST,
               "the worker stopped before it recorded its process", _STEP_RESUME),
    "loop-dead": (WORKER_LOOP_LOST, "blocked", LOST,
                  "the worker process was lost (killed, out of memory, or the "
                  "computer slept or restarted)", _STEP_RESUME),
    # rows 3-4: staging slot, named worker-loop dead.
    "pre-break": (SLOT_LOST, "blocked", LOST,
                  "the worker stopped before its window was opened", _STEP_RESUME),
    "staging-recovered": (SLOT_LOST, "blocked", LOST,
                          "the worker stopped and its window was recovered",
                          _STEP_RESUME),
    # row 7: the child exited nonzero (class decided in classify()).
    "child-nonzero": (CHILD_EXIT, "blocked", None,
                      "the assistant process exited with an error", _STEP_RESUME),
    # row 7: the child did not die after SIGTERM + SIGKILL ("unkillable");
    # a stop, not a verdict on the work.
    "child-unkillable": (CHILD_EXIT, "blocked", None,
                         "the assistant process could not be stopped", _STEP_RESUME),
    # row 8: the child exited 0 three times without a terminal status.
    "no-terminal-3x": (CHILD_EXIT, "blocked", None,
                       "the assistant exited 3 times without finishing the task",
                       _STEP_RESUME),
    # row 10: shutdown between attempts.
    "shutdown-between-attempts": (CHILD_EXIT, "blocked", None,
                                  "the worker stopped before the task finished",
                                  _STEP_RESUME),
    # row 11: any exception in worker-loop main.
    "loop-exception": (CHILD_EXIT, "blocked", None,
                       "the worker hit an unexpected error", _STEP_RESUME),
    # row 12: _finalize_task sees a non-terminal task.
    "finalize-nonterminal": (CHILD_EXIT, "blocked", None,
                             "the assistant exited without finishing the task",
                             _STEP_RESUME),
    # row 13: configuration refused (failed) vs session I/O / assignee
    # (blocked).
    "malformed-session": (REFUSAL, "failed", CONFIG,
                          "the assistant's saved session is not valid", _STEP_CONFIG),
    "agent-config": (REFUSAL, "failed", CONFIG,
                     "the assistant's configuration was refused", _STEP_CONFIG),
    "backend-refused": (REFUSAL, "failed", CONFIG,
                        "the assistant backend refused to start", _STEP_CONFIG),
    "session-io": (REFUSAL, "blocked", None,
                   "the assistant's session could not be read", _STEP_RESUME),
    "unresolved-assignee": (REFUSAL, "blocked", None,
                            "the task's assignee could not be found", _STEP_RESUME),
    # row 15, post-run part: the live slot was lost or timed out.
    "pane-destroyed": (SLOT_LOST, "blocked", LOST,
                       "the assistant's window was closed", _STEP_RESUME),
    "session-ended": (SLOT_LOST, "blocked", LOST,
                      "the assistant's session ended", _STEP_RESUME),
    "live-timeout": (OBSERVED_TIMEOUT, "blocked", TIMEOUT,
                     "the assistant made no progress before the time limit",
                     _STEP_RESUME),
    # Idle / wall timeout of a work or gate task (R36); class decided in
    # classify() from ``progressed``.
    "idle-timeout": (OBSERVED_TIMEOUT, "blocked", TIMEOUT,
                     "the task made no progress before the time limit", _STEP_RESUME),
    # Pre-run / dispatch refusals: mainline verdicts, unchanged (rows 5, 6,
    # 9, 14, 15-busy). The classifier is not called for these by the
    # wiring; they are listed so the table is complete and a test pins them.
    "dependency-failed": (REFUSAL, "blocked", None, "Dependency failed", ""),
    "named-no-session": (REFUSAL, "blocked", None, "Named agent not dispatched", ""),
    "previous-pump-attached": (REFUSAL, "blocked", None,
                               "A process from the previous attempt is still running", ""),
    "live-dispatch-failed": (REFUSAL, "failed", None, "Live dispatch failed", ""),
    "slot-busy": (REFUSAL, "blocked", None, "No assistant window is free", ""),
}

# Row 15 triggers with no event yet: agent not ready,
# agent starting, EBUSY, SIGTERM during dispatch, health check failed. DEC B4
# does not split row 15 into pre- and post-run, and R18 names only
# pane-destroyed / session-ended / timeout as post-run, so these are read as
# PRE-RUN refusals that keep their mainline live_dispatch verdicts; the
# wiring adds them to PRE_RUN_EVENTS with those verdicts.

#: Pre-run / dispatch refusals: their mainline verdicts are unchanged. Every
#: other event is a post-run row the wiring sends to ``classify``.
PRE_RUN_EVENTS = frozenset({"dependency-failed", "named-no-session",
                            "previous-pump-attached", "live-dispatch-failed",
                            "slot-busy"})
POST_RUN_EVENTS = frozenset(_EVENTS) - PRE_RUN_EVENTS


def classify(obs: Observation) -> Verdict:
    """The verdict for one stopped attempt (R18)."""
    if obs.observer not in OBSERVERS:
        raise ValueError(f"unknown observer {obs.observer!r}")
    row = _EVENTS.get(obs.event)
    if row is None:
        raise ValueError(f"unknown event {obs.event!r}")
    observer, status, cls, reason, step = row
    if observer != obs.observer:
        raise ValueError(f"event {obs.event!r} is observed by {observer!r}, "
                         f"not {obs.observer!r}")
    # An executor exit 4 is expired sign-in wherever it is seen (R40).
    if obs.event == "child-nonzero" and obs.exit_code == EXIT_AUTH:
        return Verdict("blocked", AUTH, "sign-in has expired",
                       "Sign in again on this computer; the run continues on its own.")
    if obs.event == "child-nonzero":
        if (obs.exit_code is not None and obs.exit_code < 0) or obs.shutdown:
            # SIGTERM from the supervisor (or a shutdown) is a stop, not a
            # verdict on the work.
            reason = "the assistant process was stopped"
        elif obs.transient and obs.transient_exhausted:
            reason = ("the assistant process kept failing on a temporary "
                      "service error (3 tries)")
        elif obs.transient:
            cls = TRANSIENT
            reason = "the assistant process failed on a temporary service error"
    elif obs.event == "idle-timeout" and obs.progressed:
        cls = TIMEOUT_PROGRESS
        reason = "the task stopped at the time limit after making progress"
    if obs.detail:
        # Redacted here, not by each writer: the outcome is written by several
        # paths (worker-loop, supervisor, live_dispatch) and R18 exists
        # so that they share one rule.
        reason = f"{reason}: {redact_text(obs.detail)}"
    return Verdict(status, cls, reason, step)


# ── outcome text (display only) ─────────────────────────────────────────────

_PREFIX = re.compile(r"^\[(?P<cls>[a-z-]+)(?: (?P<n>\d+)/(?P<cap>\d+))?\] ?(?P<reason>.*)$",
                     re.S)


def render_outcome(v: Verdict, n: int) -> str:
    """``[<class> <n>/<cap>] <reason>``; a plain block carries no prefix. ``n``
    is the attempts-without-progress count from ``attempts_without_progress``
    (display only, R18 F6)."""
    if v.cls is None:
        return v.reason
    if v.cls in REQUEUE_CLASSES:
        # Display only: a count past the cap (e.g. attempts before an [auth]
        # exclusion was recorded) reads as the cap, never "5/3".
        return f"[{v.cls} {min(max(n, 0), CAP)}/{CAP}] {v.reason}"
    return f"[{v.cls}] {v.reason}"


def parse_outcome(outcome: str) -> tuple[Optional[str], str]:
    """The class prefix and plain reason of an outcome, for the readers that
    must share this vocabulary (ProcedureRun, TaskAwait, the SOPs). An
    unknown bracket is not a class."""
    m = _PREFIX.match(outcome or "")
    if m and m.group("cls") in CLASSES:
        return m.group("cls"), m.group("reason")
    return None, outcome or ""


def task_update_args(v: Verdict, n: int) -> dict:
    """The only write the classifier asks for: the status edge and
    ``memory:outcome`` (no ``memory:attempt``, V-5)."""
    return {"status": v.status, "outcome": render_outcome(v, n)}


# ── attempt count (R18 F6, v3.3 M2) ─────────────────────────────────────────

_PG = re.compile(r"(?:^|\s)pg=(\S*)")
#: The executor's heartbeat outcome (design C27 lease:
#: ``[running] host=<h> v=<ver> ... pg=<gen> try=<class>:<n>``). ``pg=`` is
#: read only from an outcome of this shape.
_HEARTBEAT = re.compile(r"\[running\] host=\S+(?:\s|$)")


def last_progress_gen(outcome: str, pass_gens: Iterable[int],
                      first_claim_gen: int, dispatch_gen: int) -> Optional[int]:
    """The newest gen known to have made progress, or ``None`` when the
    evidence is malformed (the caller then treats the count as the cap).

    Sources, newest wins: the ``pg=<gen>`` of the outcome (written by the
    first heartbeat of a progressing attempt), the ``gen=`` of this run's
    ``nm-pass`` lines of the source, and the first-claim gen recorded in this
    run's manifest line. A foreign overwrite that erases ``pg=`` falls back to
    the older sources, so the count can only grow. ``pg=`` is read only when
    the outcome is the executor's heartbeat (``[running] host=<h> ...``); in
    any other text it is ignored, so an outside write carrying
    ``pg=<dispatch_gen>`` cannot lower the count either. In a heartbeat, a malformed ``pg=``, or one newer than the
    current ``dispatch_gen``, is not trusted.

    The first-claim source is the gen BEFORE the first claim
    (``first_claim_gen - 1``): the first attempt is itself an attempt that
    may make no progress, so a task that never progresses counts 1, 2, 3 on
    its attempts 1, 2, 3 and attempt 3 is the last (design R18 F6 "capped at
    3"; R24 torn-node correction v3.6.7 SE11-2 "[transient 1/3]" after the
    first, "after attempt 3 the unit is not requeued")."""
    cands = [_own_gen("first-claim gen", first_claim_gen, dispatch_gen) - 1]
    cands += [_own_gen("pass-line gen", g, dispatch_gen) for g in pass_gens]
    # Only the heartbeat shape carries a trusted pg=: an operator
    # note or another writer's outcome with "pg=<gen>" is not progress.
    m = _PG.search(outcome) if outcome and _HEARTBEAT.match(outcome) else None
    if m:
        raw = m.group(1)
        if not (raw.isascii() and raw.isdigit()) or int(raw) > dispatch_gen:
            log.warning("malformed progress gen in task outcome; counting the "
                        "attempt cap as reached: %s", _redact(outcome))
            return None
        cands.append(int(raw))
    return max(cands)


def _own_gen(what: str, g, dispatch_gen: int) -> int:
    """A gen from the system's own records (the run manifest's first-claim
    gen, an ``nm-pass`` line's ``gen=``). Unlike ``pg=`` (in the outcome,
    which any caller can overwrite, so it fails safe to the cap), these are
    not foreign text: a non-integer, or one newer than the current
    ``dispatch_gen`` (a stale line from another run, an upstream parse error,
    a gen reset after a re-create), is malformed input and raises. Trusting
    it would make the range (progress, dispatch_gen] empty and count 0
    forever, an unbounded requeue (the
    classifier rule that unknown input raises). Generations start at 1
    (Submit bumps an absent ``dispatch_gen`` 0 to 1), so 0 is malformed too:
    accepting it as a first-claim gen counted a phantom attempt -1..0
    (re-review 7daeb3eb L-b)."""
    if isinstance(g, bool):
        raise ValueError(f"malformed {what}: {g!r}")
    if isinstance(g, str) and g.isascii() and g.isdigit():
        g = int(g)
    if not isinstance(g, int) or g < 1:
        raise ValueError(f"malformed {what}: {g!r}")
    if g > dispatch_gen:
        raise ValueError(f"{what} {g} is newer than dispatch_gen {dispatch_gen}")
    return g


def attempts_without_progress(dispatch_gen: int, progress_gen: Optional[int],
                              auth_gens: Iterable[int] = ()) -> int:
    """Attempts since the last progress: gens in (progress_gen, dispatch_gen]
    that did not end with executor exit 4 (``[auth]``). Only Submit bumps
    ``dispatch_gen``, so each gen is one attempt. Unknown progress → ``CAP``."""
    if progress_gen is None:
        return CAP
    skip = set(auth_gens)
    return sum(1 for g in range(progress_gen + 1, dispatch_gen + 1) if g not in skip)


def requeue(cls: Optional[str], count: int, *, process_gone: bool) -> bool:
    """Whether the supervisor moves the block back to backlog and Submits it.
    ``[timeout-progress]`` is uncapped only while coverage increases: an
    attempt that progressed moves the progress gen, so its count stays 0.

    ``process_gone`` (amends D8): the worker side kills
    its own child at the deadline, and the supervisor requeues only after
    that process is gone; a supervisor on another machine, which cannot see
    the process, only marks the task lost. It is keyword-only with no
    default so every caller states which case it is in."""
    return process_gone and cls in REQUEUE_CLASSES and count < CAP


def human_step(v: Verdict, count: int) -> str:
    """The step a person takes when the block is not requeued; empty when it
    is requeued automatically. Answers for the process-gone case: while the
    process may still run, the home supervisor requeues once it is gone, so
    no person step is due yet."""
    if requeue(v.cls, count, process_gone=True):
        return ""
    return v.human_step or _STEP_RESUME


# ── role deadline (R36, V-4) ────────────────────────────────────────────────

def idle_timeout_s(role: str) -> int:
    return IDLE_TIMEOUT_S[role]


def deadline_for(title: str) -> Optional[int]:
    """The idle timeout of a generated task, keyed on its deterministic title
    prefix (``backfill-v2 work: …`` / ``backfill-v2 gate: …``); any other title
    keeps the legacy rule (no deadline)."""
    if not isinstance(title, str) or not title.startswith(TITLE_PREFIX):
        return None
    role, sep, _ = title[len(TITLE_PREFIX):].partition(":")
    if not sep or role not in IDLE_TIMEOUT_S:
        return None
    return idle_timeout_s(role)


# ── one vocabulary for the readers (R18: ProcedureRun, TaskAwait, SOPs) ─────

def run_reply(status: str, outcome: str, run_key: Optional[str]) -> dict:
    """How a reader reports a stopped task: blocked is resumable with the SAME
    run_key; failed is permanent and is never answered with "start over with a
    new run_key" (which orphans the partial DAG). The ProcedureRun reply uses this."""
    cls, reason = parse_outcome(outcome)
    if status == "blocked":
        how = (f"re-call ProcedureRun with the same run_key ('{run_key}')"
               if run_key is not None else "re-submit the task")
        return {"resumable": True, "class": cls, "reason": reason,
                "remediation": f"Blocked, not failed: fix the cause if one is "
                               f"named, set the task back to backlog, then {how}."}
    if status == "failed":
        if cls == CONFIG:
            text = ("Failed: fix the configuration the outcome names before "
                    "retrying this task; retrying unchanged fails the same way.")
        else:
            # Row 14 (live dispatch failed), an agent's own failed verdict and
            # a cascade "dependency cancelled: ..." name no configuration, so
            # they get no "fix the configuration" line.
            text = ("Failed: this is permanent and this run_key cannot resume "
                    "it; read the outcome for the cause before deciding what "
                    "to do next.")
        return {"resumable": False, "class": cls, "reason": reason,
                "remediation": text}
    raise ValueError(f"not a stopped status: {status!r}")


def _redact(text: str) -> str:
    # Redact first, then cut: the redactor matches only complete secrets, so
    # cutting first could log the head of one that straddles char 200.
    return redact_text(text or "")[:200]
