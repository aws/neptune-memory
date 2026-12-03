# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 ``pause`` and ``resume``: park a project's run on this computer.

``pause --scope S [--reason "<why>"]`` and ``resume --scope S``.

DevEx review D4: chunked runs (re-vend the credentials between chunks) are
the normal way to read a backfill past a 60-minute credential window, and
nothing parked a run at that horizon. Run 6 was stopped with ``kill`` and its
task became ``[lost]``; two hours later run 7's supervisor swept it and read
run 6's task again. ``revoke-run`` abandons a run; ``pause`` keeps it
resumable.

What ``pause`` does: it sets ``paused {at, reason}`` in the project's local
status file (``local_status.set_paused``; no graph write). While it is set,
the requeue sweep never starts the project's tasks again
(``local_status.sweep_allows``) and ``step`` refuses with :data:`IS_PAUSED`.
A worker that is reading when the project is paused keeps reading: the
operator stops the supervisor and that worker by PID (the SOP's "Pausing at
a credential horizon" lists the commands; ``pause`` prints them on stderr).
What the run already wrote stays, so ``resume``, then ``step``, goes on from
the last item written.

``resume`` clears the mark. The next requeue sweep, or ``step``, starts the
run's stopped task again.

@module neptune_memory.backfill.pause
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone

from neptune_memory.backfill import cli, local_status

#: Owner lines (each passes owner_text_ok; asserted by test_bf2_step).
PAUSED = ("The backfill of this project is paused on this computer. Nothing starts it again "
          "until you run resume.")
ALREADY_PAUSED = "The backfill of this project was already paused; nothing changed."
RESUMED = "The backfill of this project is no longer paused. The next step goes on from where it stopped."
NOT_PAUSED = "The backfill of this project was not paused; nothing changed."
IS_PAUSED = ("The backfill of this project is paused on this computer, so nothing was started. "
             "Run resume first.")
NOT_SAVED = "The pause could not be saved on this computer. Try again."
REASON_MAX = 300

#: The operator's next steps after ``pause`` (stderr only: commands and paths).
NEXT = ("[bf2-pause] paused {scope}. A worker reading now keeps reading: stop the supervisor "
        "and its workers by PID: pgrep -u \"$USER\" -af 'bin/worker-supervisor|bin/worker-loop' "
        "then kill -TERM <pid> for each (the supervisor does not stop its workers). "
        "resume --scope {scope} undoes this.")


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise cli._Usage(message)


def add_options(p) -> None:
    """``pause``'s own options (its parser and ``pause --help``)."""
    p.add_argument("--reason", help=f"why it is paused (at most {REASON_MAX} characters)")


def add_resume_options(p) -> None:
    """``resume`` takes no options of its own."""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def handler(ctx: cli.Context) -> int:
    out = ctx.out
    p = _Parser(prog=f"{cli.PROG} pause", add_help=False)
    add_options(p)
    try:
        a = p.parse_args(ctx.extra)
    except cli._Usage:
        cli._say(out, cli.USAGE)
        return cli.ERROR
    reason = " ".join((a.reason or "").split())[:REASON_MAX]
    try:
        if local_status.paused(ctx.scope_iri):
            cli._say(out, ALREADY_PAUSED)
            return cli.OK
        local_status.set_paused(ctx.scope_iri, {"at": _now(), "reason": reason})
    except (OSError, ValueError) as exc:
        print(f"[bf2-pause] not saved: {type(exc).__name__}", file=sys.stderr)
        cli._say(out, NOT_SAVED)
        return cli.ERROR
    cli._say(out, PAUSED)
    print(NEXT.format(scope=ctx.scope_iri.rsplit("/", 1)[-1]), file=sys.stderr)
    return cli.OK


def resume_handler(ctx: cli.Context) -> int:
    out = ctx.out
    if ctx.extra:
        cli._say(out, cli.USAGE)
        return cli.ERROR
    try:
        if not local_status.paused(ctx.scope_iri):
            cli._say(out, NOT_PAUSED)
            return cli.OK
        local_status.set_paused(ctx.scope_iri, None)
    except (OSError, ValueError) as exc:
        print(f"[bf2-pause] not saved: {type(exc).__name__}", file=sys.stderr)
        cli._say(out, NOT_SAVED)
        return cli.ERROR
    cli._say(out, RESUMED)
    return cli.OK
