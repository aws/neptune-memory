# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 ``step``: start or resume a project's run (design R14, R15, R19, R32, R42).

``step --scope S [--repair <source_key> --from <cursor> [--to <cursor>]]`` is
the one byte-equal directive every v2 procedure carries (R15). It plans
nothing itself: it checks, then hands the run to the worker-supervisor plane
through ``ProcedureRun(run_key)``, whose v2 planner builds the DAG in code.

Checks, in order, each before any write:

1. the pin: none (or half made) exits 2; a legacy pin exits 2 with "this
   project needs to be moved to the new backfill first" and notifies once a
   day (R42);
2. the owner's yes to ``start``, no older than 90 days; an expired one exits 2
   and notifies once a day (R32);
3. the registry: a source still set up the old way exits 2 (R41); no source
   switched on exits 3;
4. the model-access check, one ``InvokeModel`` (R10; ``model_check``);
5. a live worker-supervisor (it holds ``supervisor.lock``). Without one,
   ``step`` exits 3 and starts nothing: it never forks or signals a
   supervisor (R19), and the in-session fallback needs the executor (6-c-3).
   A running supervisor whose own graph calls fail on sign-in (its
   ``auth-failed`` marker) makes ``step`` exit 4 and hand nothing off.
   A supervisor whose ``supervisor.meta`` does not advertise ``backfill_v2``
   (an older checkout, whose worker-loop would run the tasks as an assistant
   prompt) makes ``step`` exit 3 and hand nothing off. One
   started from an older checkout after this check makes ``ProcedureRun``
   refuse the run or its tasks, and ``step`` says the same and exits 3
  .

When the run to resume cannot move (it has a blocked task and every other
unfinished task is blocked or a gate waiting on one), ``step`` hands nothing
off: it prints the paused line and each paused source, names the blocked task
on stderr, and exits 3 (before, it said "running in the
background" while nothing could run).

A run stopped by hand (``revoke-run``) is settled once
every task of it is done or superseded, so the next ``step`` plans a fresh run
with a new key. A stop that did not finish (a task left open) is never
resumed: ``step`` hands nothing off, asks for ``revoke-run`` again and exits 3.

Then ``run_key`` (``runs.next_run_key``) and ``engine_key``
(``pin.engine_key``) go to ``ProcedureRun``; a refused Submit is surfaced as
exit 1 (R8), read from the reply's ``error`` or ``submit_errors`` (a live
run with one unqueued task carries no ``error``). The first hand-off of a run notifies "started".

``--repair`` validates its source and cursors and derives a ``repair-`` key,
then exits 1: the repair window is read by the executor (6-c-3), and handing
it to today's planner would plan an ordinary run instead.

@module neptune_memory.backfill.step
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from typing import Optional

from neptune_memory.backfill import answers, cli, model_check, notify, registry
from neptune_memory.backfill import pin as pins
from neptune_memory.backfill.runs import RunInfo, next_run_key, repair_run_key, settled  # noqa: F401
from neptune_memory.backfill.runs import revoked as revoked_run

NOT_SET_UP = ("The backfill for this project is not set up yet. Ask the assistant in the "
              "project chat to set it up.")
NO_SOURCE = ("No source is switched on for this project, so there is nothing to read. Switch "
             "a source on, then run this again.")
NO_WORKER = ("The background worker is not running on this computer, so the backfill did "
             "not start. Start the NeptuneMemory background worker, then run this again.")
NO_WORKER_APP = ("Backfill for {project} is queued. Press Diagnose on the NeptuneMemory app "
                 "page; it restarts the background worker.")
HANDED_OFF = "Backfill for {project} is running in the background."
#: The running background worker is from a NeptuneMemory version that cannot
#: run backfill steps: its tasks would reach an
#: assistant as a prompt. Exit 3, nothing handed off.
WORKER_TOO_OLD = ("The background worker on this computer is from an older version of "
                  "NeptuneMemory that cannot run the backfill, so the backfill did not "
                  "start. Restart the NeptuneMemory background worker, then run this again.")
#: The background worker runs but its own sign-in to the memory service fails
#: (it lost the profile and looked healthy). Exit 4.
WORKER_SIGNIN = ("The background worker on this computer cannot sign in to the memory "
                 "service, so the backfill did not start. Fix the worker's sign-in, then "
                 "run this again.")
#: Each source's list of items is made by its work task just after
#: the hand-off, so ``step`` cannot know the size yet; ``status`` shows the
#: time estimate from the list before the first item is read. Printed before
#: :data:`HANDED_OFF`, which stays the last line (test_bf2_e2e_operator).
ESTIMATE_HINT = ("The status command shows an estimate of the reading time once each "
                 "source's list of items is made.")
NOT_HANDED = ("The backfill could not be started. Run this again; if it keeps failing, ask "
              "the person who set this up.")
REPAIR_HELD = ("A repair run cannot be started in this version of NeptuneMemory yet; "
               "nothing was changed.")
BAD_REPAIR = "That repair range is not accepted. Check the source and the range, then retry."
#: Resuming a run whose every movable task is blocked: the same
#: words as the paused status record (``settle.SUMMARY["blocked"]``).
PAUSED = ("The backfill of this project is paused; run the status command for the next "
          "step.")
#: The newest run was stopped by hand but a task of it is still open.
REVOKE_UNFINISHED = ("The run {run} was stopped by hand but the stop did not finish, so "
                     "nothing was started. Run revoke-run for it again, then run this again.")


def signin_detail(rec: dict) -> str:
    """The operator line for the supervisor's sign-in failure marker (shared with ``status``)."""
    rec = rec if isinstance(rec, dict) else {}
    return (f"the worker-supervisor's graph calls fail on sign-in "
            f"(since {rec.get('since') or '?'}, {rec.get('error') or 'unknown error'}, "
            f"{rec.get('ticks') or '?'} ticks; marker <dispatch root>/auth-failed); "
            f"fix the credentials it runs with (SOP: The background worker cannot sign "
            f"in), then wait a minute and run step again")


def _plain(why: str) -> str:
    """A task's plain reason, or a generic one when it would not pass
    ``owner_text_ok`` (an outcome is any writer's text)."""
    from neptune_memory.backfill.owner_text import owner_text_ok
    return why if why and owner_text_ok(why) else "it needs a person"


def _refused_worker_too_old(reply) -> bool:
    """ProcedureRun refused the run, or a task of it, because the running
    worker-supervisor is too old for backfill tasks: the planner's
    ``cause`` on a fresh run, a ``submit_errors`` entry's code on a resume."""
    if not isinstance(reply, dict):
        return False
    if reply.get("cause") == "worker-too-old":
        return True
    errs = reply.get("submit_errors")
    return isinstance(errs, list) and any(
        isinstance(e, dict) and e.get("submit_error") == "worker_too_old" for e in errs)


def _paused_run(d, run, scope_iri: str = "") -> dict:
    """source key -> (task id, reason) when ``run`` cannot move without a
    person: it has a blocked task and no task that can still run (a gate
    waiting on a blocked work task cannot), and the requeue sweep starts none
    of them again on its own. Empty otherwise, or when the run scope
    is not known (no read is made)."""
    if not getattr(run, "id", ""):
        return {}
    from neptune_memory.backfill import requeue, settle
    try:
        rows = d.run_tasks(run.id) or []
    except Exception as exc:  # noqa: BLE001 — the probe only picks the message
        # A failed read keeps today's behaviour (resume and hand off); the
        # hand-off itself reports a graph that cannot be reached.
        print(f"[bf2-step] run tasks not read: {type(exc).__name__}", file=sys.stderr)
        return {}
    reader = getattr(d, "requeue_view", None)
    view = (reader(scope_iri, rows) or {}) if reader is not None else {}
    waiting = requeue.waiting_ids(view)
    _ended, _blocked, live = settle.run_view(rows, waiting=waiting, held=requeue.held_ids(view))
    paused = {k: v for k, v in settle.paused_tasks(rows).items() if v[0] not in waiting}
    return paused if paused and not live else {}


class Deps:
    """Every graph, host and model touch of ``step``; tests override them."""

    def pin_state(self, scope_iri):
        return pins.state(scope_iri)

    def consent(self, scope_iri):
        return answers.consent(scope_iri)

    def read_registry(self, scope_iri):
        return registry.read(scope_iri)

    def supervisor_running(self) -> bool:
        from neptune_memory.dispatch import supervisor_running
        return supervisor_running()

    def supervisor_auth_failed(self):
        """The running supervisor's sign-in failure record, or None."""
        from neptune_memory.dispatch import supervisor_auth_failed
        return supervisor_auth_failed()

    def supervisor_runs_backfill_v2(self) -> bool:
        """The last supervisor to start says its worker-loop runs backfill
        tasks with the executor."""
        from neptune_memory.dispatch import supervisor_runs_backfill_v2
        return supervisor_runs_backfill_v2()

    def model_check(self, scope_iri) -> None:
        from neptune_memory.backfill.construal import ConstruerUnavailable
        from neptune_memory.backfill.construer_select import select
        try:
            selection = select()
        except ConstruerUnavailable as e:
            raise model_check.CheckFailed("construer-config" if e.cause != "construer-not-allowed"
                                          else "not-permitted") from None
        except Exception as exc:  # noqa: BLE001 — a sign-in is classified; anything else re-raised
            # No keys yet, or a profile the agent credential sandbox never
            # vended: the STS lookup or boto3.Session fails before any model
            # call. The owner gets the sign-in line; the operator the cause.
            if not model_check.signin_failure(exc):
                raise
            print(f"[bf2-step] model check: {cli.signin_cause(exc)}", file=sys.stderr)
            raise model_check.CheckFailed("auth-expired") from None
        model_check.probe(selection.construer)

    def runs(self, scope_iri):
        # The status record's reported= key decides which runs are settled
        # (without it every step resumed the newest run).
        from neptune_memory.backfill import runs, settle
        return runs.list_runs(scope_iri, reported=settle.reported_key(scope_iri))

    def procedure_run(self, **kw) -> dict:
        from neptune_memory import server
        return json.loads(server.ProcedureRun(**kw))

    def run_tasks(self, run_scope: str) -> list:
        """The run's ``backfill-v2`` tasks (one bounded read, ``settle.RUN_TASKS``)."""
        from neptune_memory.backfill import settle
        from neptune_memory.backfill.write_shapes import graph_read
        return graph_read(settle.RUN_TASKS, {"run": run_scope}) or []

    def requeue_view(self, scope_iri: str, rows: list) -> dict:
        """What the requeue sweep decided for the run's stopped tasks."""
        from neptune_memory.backfill import settle
        return settle.Deps().requeue_view(scope_iri, rows)

    def notify(self, scope_iri, kind, **kw):
        return notify.notify_local(scope_iri, kind, **kw)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise cli._Usage(message)


def add_options(p) -> None:
    """The verb's own options (its parser and ``step --help``)."""
    p.add_argument("--repair", metavar="SOURCE", help="re-read a window of this source")
    p.add_argument("--from", dest="from_", metavar="FROM", help="start of the repair window")
    p.add_argument("--to", help="end of the repair window")
    p.add_argument("--scheduled", action="store_true",
                   help="run as the project's daily sync job (nm-<project_key>-sync): exit "
                        "only 0, 1 or 2 and tell the owner when a person is needed")


#: The owner notice of a scheduled run that needs a person, by the exit a
#: terminal would see (``notify.TEMPLATES``; R43).
SCHEDULED_NOTICE = {cli.NEEDS_PERSON: "sync-held", cli.PAUSED_SIGNIN: "sync-signin"}
#: How a worker-held notice opens; the step's own line follows it.
SCHEDULED_HELD_OPENING = "The daily sync for {project} needs a person. "
#: The exit-3 causes the status command gives no next step for (the worker is
#: down or too old, nm F1): their notice is :data:`SCHEDULED_HELD_OPENING`
#: plus the step's own line, the line the dedupe key already hashes. Every
#: other exit 3 keeps ``sync-held``, which sends the owner to ``status``.
SCHEDULED_HELD_KIND = {NO_WORKER: "sync-held-no-worker", NO_WORKER_APP: "sync-held-worker-app",
                       WORKER_TOO_OLD: "sync-held-worker-old"}
#: ``Context.cause`` values :func:`handler` sets for the daily sync job.
CAUSE_PAUSED = "paused-by-owner"
CAUSE_CONSENT = frozenset({"no-consent", "consent-expired"})
#: ``last_sync_attempt``'s reason for a run its owner's pause held.
PAUSED_REASON = "paused by owner"


def _held_kind(line: str) -> str:
    """The notice kind of an exit-3 scheduled run whose first owner line is
    ``line`` (an exact :data:`SCHEDULED_HELD_KIND` line, its project filled)."""
    for text, kind in SCHEDULED_HELD_KIND.items():
        head, sep, tail = text.partition("{project}")
        if (line == text) if not sep else (
                len(line) > len(head) + len(tail) and line.startswith(head)
                and line.endswith(tail)):
            return kind
    return "sync-held"


def scheduled_result(scope_iri: Optional[str], project_key: str, code: int, line: str, *,
                     cause: Optional[str] = None, notify_fn=None) -> int:
    """The exit of ``step --scheduled`` (the daily sync job, R43) for ``code``,
    the exit the same run returns in a terminal, and ``cause``, the
    ``Context.cause`` the handler set.

    KiroCrew counts every non-zero exit of a command job as a failure and
    pauses the job after five in a row (its default ``auto_pause_after_failures``,
    kept on purpose), so the outcomes that wait for a person exit 0 and the
    owner gets one notice through ``notify.notify_local`` instead:

    * 3 (needs a person or queued): ``sync-held``, or for a worker that is
      down or too old the notice that carries the step's own line
      (:data:`SCHEDULED_HELD_KIND`); a project its owner paused
      (:data:`CAUSE_PAUSED`) exits 0 with no notice: the owner chose it;
    * 4 (a sign-in failed): ``sync-signin``;
    * 2 for a missing or expired go-ahead (:data:`CAUSE_CONSENT`):
      ``sync-consent``, so the job keeps polling and goes on by itself once
      the owner gives it again. Every other 2 (a project still on the earlier
      backfill) stays a failure, as does 1: five of those in a row pausing
      the job is the intended alarm.

    At most one notice a day per exit and cause (the first owner line
    ``line``, or the consent cause), so a cause that changes is told the same
    day. 6 is in-session only and exits 0 with no notice. With no scope no
    notice can be filed, so the terminal exit is returned unmapped. A failed
    notice write never changes the exit.
    """
    if code == cli.NEEDS_PERSON and cause == CAUSE_PAUSED:
        return cli.OK
    if code == cli.REFUSED and cause in CAUSE_CONSENT:
        kind, key = "sync-consent", f"scheduled:{code}:{cause}"
    else:
        kind = SCHEDULED_NOTICE.get(code)
        if kind is not None:
            import hashlib
            digest = hashlib.sha256((line or "").encode("utf-8")).hexdigest()[:8]
            kind, key = (_held_kind(line) if code == cli.NEEDS_PERSON else kind,
                         f"scheduled:{code}:{digest}")
    if kind is None:
        return cli.scheduled_exit(code)
    if not scope_iri:
        print(f"[bf2-step] scheduled run exit {code}: no project scope, so no owner notice "
              f"could be filed; the exit is not mapped", file=sys.stderr)
        return code
    send = notify_fn or notify.notify_local
    try:
        send(scope_iri, kind, project=notify.project_name(scope_iri, project_key),
             once_per_day=key)
    except (OSError, ValueError) as exc:
        print(f"[bf2-step] scheduled run: owner notice not written: "
              f"{type(exc).__name__}", file=sys.stderr)
    return cli.OK


def _args(extra):
    p = _Parser(prog=f"{cli.PROG} step", add_help=False)
    add_options(p)
    return p.parse_args(extra)


def _check_repair(a, reg) -> None:
    from neptune_memory.backfill import watermark_kinds as wk
    src = next((s for s in registry.plannable(reg) if s.source_key == a.repair), None)
    entry = next((s for s in reg.sources if s["source_key"] == a.repair), None)
    if src is None or entry is None or not a.from_:
        raise ValueError("unknown source")
    for cursor in (a.from_, a.to):
        if cursor is not None:
            wk.validate(cursor, entry["watermark_kind"])


def handler(ctx: cli.Context, *, deps: Deps = None, today: Optional[str] = None) -> int:
    out, d = ctx.out, deps or Deps()
    try:
        a = _args(ctx.extra)
    except cli._Usage:
        cli._say(out, cli.USAGE)
        return cli.ERROR
    if (a.from_ or a.to) and not a.repair:
        cli._say(out, cli.USAGE)
        return cli.ERROR
    today = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    # A project paused on this computer starts nothing.
    from neptune_memory.backfill import local_status, pause
    try:
        held = local_status.paused(ctx.scope_iri)
    except (OSError, ValueError):
        held = None
    if held:
        print(f"[bf2-step] paused at {held.get('at')}: {held.get('reason') or 'no reason'}; "
              f"next: resume --scope {ctx.scope_iri.rsplit('/', 1)[-1]}", file=sys.stderr)
        cli._say(out, pause.IS_PAUSED)
        ctx.cause = CAUSE_PAUSED
        return cli.NEEDS_PERSON

    st = d.pin_state(ctx.scope_iri)
    # Owners read the project key, never the scope id (E-A1).
    project = notify.project_name(ctx.scope_iri, st.project_key)
    if not st.pinned or not st.version_id:
        cli._say(out, NOT_SET_UP)
        return cli.REFUSED
    if not st.v2:
        d.notify(ctx.scope_iri, "needs-migration", project=project, once_per_day="legacy-pin")
        cli._say(out, pins.LEGACY_LINE)
        return cli.REFUSED
    ok, cause = d.consent(ctx.scope_iri)
    if not ok:
        ctx.cause = cause
        if cause == "consent-expired" and not a.scheduled:
            # The daily sync job files its own ``sync-consent`` notice
            # (``scheduled_result``), which names how to give it again.
            d.notify(ctx.scope_iri, "consent-expired", project=project,
                     once_per_day="consent-expired")
        cli._say(out, answers.CONSENT_LINES[cause])
        return cli.REFUSED
    reg = d.read_registry(ctx.scope_iri)
    if registry.blocks_v2(reg):
        cli._say(out, pins.LEGACY_LINE)
        return cli.REFUSED
    sources = registry.plannable(reg)
    if not sources:
        cli._say(out, NO_SOURCE)
        return cli.NEEDS_PERSON
    if a.repair:
        try:
            _check_repair(a, reg)
        except ValueError:
            cli._say(out, BAD_REPAIR)
            return cli.ERROR
        cli._say(out, REPAIR_HELD)
        return cli.ERROR
    try:
        d.model_check(ctx.scope_iri)
    except model_check.CheckFailed as e:
        cli._say(out, e.line)
        return e.exit_code
    if not d.supervisor_running():
        cli._say(out, NO_WORKER_APP.format(project=project) if ctx.environ.get("KIROCREW_HOME")
                 else NO_WORKER)
        return cli.NEEDS_PERSON
    if not d.supervisor_runs_backfill_v2():
        # An older supervisor's worker-loop would run backfill tasks as an
        # assistant prompt: hand nothing off.
        cli._say(out, WORKER_TOO_OLD)
        print("[bf2-step] the running worker-supervisor does not advertise backfill v2 "
              "(supervisor.meta has no backfill_v2); restart it from this checkout",
              file=sys.stderr)
        return cli.NEEDS_PERSON
    failing = d.supervisor_auth_failed() if hasattr(d, "supervisor_auth_failed") else None
    if failing is not None:
        # Handing off would only queue work the worker cannot claim.
        cli._say(out, WORKER_SIGNIN)
        print(f"[bf2-step] {signin_detail(failing)}", file=sys.stderr)
        return cli.PAUSED_SIGNIN
    runs = d.runs(ctx.scope_iri)
    key = next_run_key(runs, today=today)
    fresh = key not in {r.key for r in runs}
    if not fresh:
        current = next(r for r in runs if r.key == key)
        if revoked_run(current):
            # A stop that did not finish: never resume a run someone stopped
            # ; finishing the stop is the person's step.
            cli._say(out, REVOKE_UNFINISHED.format(run=key))
            short = ctx.scope_iri.rsplit("/", 1)[-1]
            print(f"[bf2-step] run {key} is revoked with tasks still open; next: "
                  f"{cli.PROG} revoke-run --scope {short} --run {key} --reason <why>",
                  file=sys.stderr)
            return cli.NEEDS_PERSON
        stopped = _paused_run(d, current, ctx.scope_iri)
        if stopped:
            # Resuming would start nothing: every task of the run that could
            # move is blocked and the requeue sweep starts none of them again
            # (step said "running in the background").
            cli._say(out, PAUSED)
            for source, (tid, why) in sorted(stopped.items()):
                cli._say(out, f"{source}: paused, {_plain(why)}.")
                print(f"[bf2-step] {source}: blocked task {tid}; next: settle --retry {source}",
                      file=sys.stderr)
            return cli.NEEDS_PERSON
    reply = d.procedure_run(procedure_id=st.procedure_id, scope_id=ctx.scope_iri,
                            inputs={"engine_key": pins.engine_key(ctx.scope_iri,
                                                                  st.template_digest)},
                            run_key=key)
    # A task that could not be queued is not handed off (R8), whether the
    # reply names it in "error" (nothing was queued) or only in
    # "submit_errors" (the run is live, SHOULD 3): running step
    # again resumes the run with the same key and re-submits it.
    if _refused_worker_too_old(reply):
        # The supervisor was restarted from an older checkout after the check
        # above: the server refused to plan or queue the tasks.
        # Same line and exit code as that check.
        cli._say(out, WORKER_TOO_OLD)
        print("[bf2-step] the server refused the hand-off: the running worker-supervisor "
              "does not advertise backfill v2 (supervisor.meta has no backfill_v2); "
              "restart it from this checkout", file=sys.stderr)
        return cli.NEEDS_PERSON
    if not isinstance(reply, dict) or reply.get("error") or reply.get("submit_errors"):
        cli._say(out, NOT_HANDED)
        return cli.ERROR
    if fresh:
        d.notify(ctx.scope_iri, "started", project=project, n=len(sources))
    cli._say(out, ESTIMATE_HINT)
    cli._say(out, HANDED_OFF.format(project=project))
    return cli.OK
