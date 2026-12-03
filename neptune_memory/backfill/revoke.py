# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 ``revoke-run``: stop an unfinished run by hand (design R15, R20, R33).

``revoke-run --scope S --run <run key> --reason "<why>" [--dry-run]``

A run that listed a source unbounded and then stopped kept being resumed, so ``register --update --lookback-days 14``
could never reach it (the executor never lists twice in a run), and nothing
could abandon it. This verb abandons it, so the next ``step`` plans a fresh
run with a new key (R15) that reads the source as it is set up now.

What it writes, only through existing shapes (no new tool, node type or
vocabulary):

1. every open ``backfill-v2`` task of the run (backlog, blocked or failed),
   gates first, goes to ``superseded`` through the in-process ``TaskUpdate``
   (its compare-and-set from a non-terminal status), with the outcome
   ``revoked: <why> (by <who> at <when>)`` (``settle.revoked_outcome``).
   Gates go first: superseding a work task releases its dependents, and its
   gate must not be submitted by that;
2. then the status record, by ``settle.settle`` with the run's key: every
   task is now terminal, so settle's own compare-and-set moves ``reported=``
   to it (the 7a rule, so an older ``step`` sees the run settled too), and
   the body keeps who/when/why under ``revoked``. No run-end message is sent.

Nothing is deleted (Floor 4). What the run already wrote (passes, claims)
stays; the next run's idempotent writes find it. R33's undo of a run's
writes (superseding passes and derived Decisions, resetting watermarks, a
DecisionRecord) is not this verb's job yet (an open question).

Refusals, each before any write: no session file (exit 1); no reason of at
least :data:`REASON_MIN` characters (exit 1); no such run, or a repair run
(exit 1); a run that was not stopped by hand and is settled, or has nothing
left open (exit 2); a task of the run running now (exit 3). Running it again
on a stopped run writes nothing (exit 0); on a stop that was cut short it
finishes the stop.

@module neptune_memory.backfill.revoke
"""
from __future__ import annotations

import argparse
import getpass
import json
import sys
from typing import Optional

from neptune_memory.backfill import answers, cli, runs as RN, settle as ST
from neptune_memory.backfill import verdict as V
from neptune_memory.vocab import STATUS_ACTIVE, STATUS_DONE, STATUS_SUPERSEDED

#: Owner lines (each passes owner_text_ok; asserted by test_bf2_exec).
STOPPED = "The run {run} is stopped. The next step starts a new run."
ALREADY = "The run {run} was already stopped; nothing changed."
FINISHED = "The run {run} has already finished, so it was not stopped."
RUNNING = ("A step of the run {run} is running now, so nothing was stopped. Wait for it to "
           "end, then run this again.")
NO_RUN = "No run {run} was found for this project, so nothing was stopped."
PARTLY = "The run {run} was only partly stopped. Run this again to finish it."
WOULD = "The run {run} would be stopped: {n} of its steps would end."
#: Dry run on a stop whose record write did not happen.
WOULD_REPORT = ("The steps of the run {run} are already stopped; its record would be "
                "written now.")
BAD_REASON = ("Say why the run is stopped, in at least 10 characters, with --reason, then "
              "run this again.")

#: Shortest and longest accepted reason (the reason is stored on every task).
REASON_MIN, REASON_MAX = 10, 500

#: Statuses a stop leaves alone, and the one it refuses (not a rebuilt prefix).
_CLOSED = {STATUS_DONE, STATUS_SUPERSEDED}
_ACTIVE = STATUS_ACTIVE


class Deps(ST.Deps):
    """Every graph and host touch of ``revoke-run``; tests override them."""

    def runs(self, scope_iri):
        return RN.list_runs(scope_iri, reported=ST.reported_key(scope_iri))

    def run_tasks(self, run_scope: str) -> list:
        return self.read(ST.RUN_TASKS, {"run": run_scope}) or []

    def task_update(self, tid: str, *, status: str, outcome: str) -> dict:
        from neptune_memory import server
        return json.loads(server.TaskUpdate(tid, status=status, outcome=outcome))

    def who(self) -> str:
        try:
            return getpass.getuser() or "unknown"
        except Exception:  # noqa: BLE001 — no login name on this host
            return "unknown"

    def settle(self, project_iri, **kw):
        return ST.settle(project_iri, deps=self, **kw)


def _one_line(text: str) -> str:
    """One line: the outcome is read back by ``settle._REVOKED_RE``."""
    return " ".join(str(text).split())


def _clean(text: str) -> str:
    """One line, no parentheses: for ``by`` and ``at``, which the reader's
    ``(by ... at ...)`` tail matches as paren-free. The reason keeps its own
    parentheses (:func:`_one_line`): the reader's greedy ``why`` takes them
   ."""
    return _one_line(str(text).replace("(", "[").replace(")", "]"))


def revoke(project_iri: str, run_key: str, reason: str, *, deps: Deps = None,
           dry_run: bool = False) -> tuple:
    """Stop the run ``run_key`` of a project. Returns (exit code, owner line)."""
    d = deps or Deps()
    run = next((r for r in d.runs(project_iri)
                if r.key == run_key and not r.key.startswith("repair-") and r.tasks > 0), None)
    if run is None or not run.id:
        return cli.ERROR, NO_RUN.format(run=run_key)
    rows = d.run_tasks(run.id)
    if not rows or len(rows) > ST.TASK_LIMIT:
        return cli.ERROR, NO_RUN.format(run=run_key)
    open_ = [r for r in rows if (r.get("status") or "") not in _CLOSED]
    if any((r.get("status") or "") == _ACTIVE for r in open_):
        return cli.NEEDS_PERSON, RUNNING.format(run=run_key)
    stopped = ST.revoked_tasks(rows)
    if not stopped and RN.settled(run):
        # Settled (every task terminal and the run reported): step starts the
        # next run anyway, so there is nothing to stop; a task left blocked
        # there is not "open". A reported run that step would still resume
        # (a gate waiting on a blocked work task) can be stopped.
        return cli.REFUSED, FINISHED.format(run=run_key)
    if not open_:
        if not stopped:
            return cli.REFUSED, FINISHED.format(run=run_key)
        if run.reported == run.key:
            return cli.OK, ALREADY.format(run=run_key)
        # Stopped, but the record write after it did not happen: report it
        # now, with who/when/why read back from the tasks' outcomes.
        if dry_run:
            return cli.OK, WOULD_REPORT.format(run=run_key)
        first = stopped[sorted(stopped)[0]]
        d.settle(project_iri, run_scope=run.id, run_key=run.key,
                 revoked={run.key: dict(first, run=run.id)})
        return cli.OK, STOPPED.format(run=run_key)
    if dry_run:
        return cli.OK, WOULD.format(run=run_key, n=len(open_))
    who, at, why = _clean(d.who()) or "unknown", _clean(d.now()), _one_line(reason)
    outcome = ST.revoked_outcome(why, who, at)
    gates_first = sorted(open_, key=lambda r: 0 if (r.get("title") or "").startswith(
        V.TITLE_PREFIX + "gate") else 1)
    for r in gates_first:
        reply = d.task_update(r["id"], status="superseded", outcome=outcome)
        if isinstance(reply, dict) and reply.get("error"):
            # Operator detail only: the error may name ids.
            print(f"[bf2-revoke] task {r['id']} not stopped: {str(reply['error'])[:200]}",
                  file=sys.stderr)
            return cli.ERROR, PARTLY.format(run=run_key)
    d.settle(project_iri, run_scope=run.id, run_key=run.key,
             revoked={run.key: {"run": run.id, "why": why, "by": who, "at": at}})
    return cli.OK, STOPPED.format(run=run_key)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise cli._Usage(message)


def add_options(p) -> None:
    """The verb's own options (its parser and ``revoke-run --help``)."""
    p.add_argument("--run", required=True, help="the key of the run to stop")
    p.add_argument("--reason", help=f"why it is stopped ({REASON_MIN} to {REASON_MAX} "
                                     f"characters; kept on every task)")
    p.add_argument("--dry-run", action="store_true", help="say what would stop; write nothing")


def _args(extra):
    p = _Parser(prog=f"{cli.PROG} revoke-run", add_help=False)
    add_options(p)
    return p.parse_args(extra)


def reason_ok(reason: Optional[str]) -> bool:
    text = (reason or "").strip()
    return REASON_MIN <= len(text) <= REASON_MAX


def handler(ctx: cli.Context, *, deps: Deps = None) -> int:
    """``revoke-run --scope S --run <run key> --reason "<why>" [--dry-run]``."""
    out = ctx.out
    try:
        a = _args(ctx.extra)
    except cli._Usage:
        cli._say(out, cli.USAGE)
        return cli.ERROR
    if not answers.session_id():
        cli._say(out, answers.NO_SESSION)
        return cli.ERROR
    if not a.dry_run and not reason_ok(a.reason):
        cli._say(out, BAD_REASON)
        return cli.ERROR
    code, line = revoke(ctx.scope_iri, a.run, a.reason or "", deps=deps, dry_run=a.dry_run)
    cli._say(out, line)
    return code
