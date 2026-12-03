# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The verbs ``bin/neptune-memory-backfill`` runs, and the local-file wrapper.

:func:`main` is the launcher's entry: before :func:`cli.main` makes its first
graph call it records the attempt in the project's local status file (R40),
and after the verb returns it records how it ended (``last_sync_attempt``,
R43; ``step --scheduled`` also writes ``last_scheduled_attempt``), so a
sign-in that expired, or a graph that cannot be reached, still leaves a
current local answer. ``settle`` is the write verb of the status
split. ``exec --task <iri>`` is worker-loop's executor branch: it
takes no ``--scope`` (the task names its project) and runs
:func:`executor.main` directly, so nothing from a task description reaches its
argv. ``settle --sweep`` is the requeue sweep the supervisor launches
(``requeue.main``): host-wide, no ``--scope``, so it is dispatched here
too. ``revoke-run`` stops an unfinished run by hand; ``pause`` and
``resume`` park and release a project on this computer, and
``disable`` / ``enable`` switch one source off or on;
``link`` adds the cross-source links of units already written (dry run
unless ``--apply``, cross-source links CR), and ``enrich`` gives the GitHub
items already read their enrich-only pass (dry run unless ``--apply``);
pause and
resume touch
only the local status file, so they run here without a graph read and work
after the memory service's sign-in has expired;
``reset-watermark`` and ``migrate-project`` land with their CRs (10).
``step --scheduled`` is the daily sync job's command (R43): this wrapper
records the terminal exit, then returns ``step.scheduled_result`` of it
and of the handler's ``Context.cause`` (0, with an owner notice, for 3, 4
and a missing or expired go-ahead; 0 with none for a project its owner
paused; 1 and every other 2 stay failures). The scope it records under is
the one ``cli.main`` resolved, the pin's included (``on_context``).

@module neptune_memory.backfill.verbs
"""
from __future__ import annotations

import sys
from typing import Mapping, MutableMapping, Optional

from neptune_memory.backfill import (
    answers, cli, enrich, link, local_status, pause, pin, register, revoke, settle, status, step, switch,
)

HANDLERS = {
    "register": register.handler,
    "pin": pin.handler,
    "status": status.handler,
    "record-answers": answers.handler,
    "step": step.handler,
    "settle": settle.handler,
    "revoke-run": revoke.handler,
    "pause": pause.handler,
    "resume": pause.resume_handler,
    "disable": switch.disable_handler,
    "enable": switch.enable_handler,
    "link": link.handler,
    "enrich": enrich.handler,
}

#: Each verb's own options, for ``<verb> --help``.
OPTIONS = {
    "register": register.add_options,
    "pin": pin.add_options,
    "status": status.add_options,
    "record-answers": answers.add_options,
    "step": step.add_options,
    "settle": settle.add_options,
    "revoke-run": revoke.add_options,
    "pause": pause.add_options,
    "resume": pause.add_resume_options,
    "disable": switch.add_options,
    "enable": switch.add_options,
    "link": link.add_options,
    "enrich": enrich.add_options,
}


def _scope_of(argv) -> Optional[str]:
    """The ``--scope`` value, validated, or None (cli.main reports the error)."""
    from neptune_memory.bootstrap_engine import InvalidRequest, require_scope_id
    for i, a in enumerate(argv):
        value = argv[i + 1] if a == "--scope" and i + 1 < len(argv) else (
            a.split("=", 1)[1] if a.startswith("--scope=") else None)
        if value is not None:
            try:
                return require_scope_id(value, "scope")
            except InvalidRequest:
                return None
    return None


def _project_scope(argv, environ=None) -> Optional[str]:
    """The scope ``--project <key>`` names in this computer's selection file,
    or None (no graph read: the pin fallback is ``cli.main``'s)."""
    from neptune_memory.backfill import selection
    for i, a in enumerate(argv):
        value = argv[i + 1] if a == "--project" and i + 1 < len(argv) else (
            a.split("=", 1)[1] if a.startswith("--project=") else None)
        if value is not None:
            try:
                return selection.read(value, environ=environ)
            except (OSError, ValueError):
                return None
    return None


def _record(scope, verb, code, reason, scheduled=False) -> None:
    # Every verb writes ``last_sync_attempt`` (R40); the daily sync job also
    # writes ``last_scheduled_attempt``, which no other verb touches, so a
    # later ``status`` cannot erase the job's result.
    key = ("last_sync_attempt", "last_scheduled_attempt") if scheduled else "last_sync_attempt"
    try:
        local_status.record_attempt(scope, verb=verb, code=code, reason=reason, key=key)
    except (OSError, ValueError) as e:  # a planted symlink fails closed; the verb still runs
        print(f"[{cli.PROG}] local status file not written: {type(e).__name__}", file=sys.stderr)


def _local_verb(verb: str, rest: list, environ) -> int:
    """``pause`` / ``resume``: ``--scope`` is checked by its grammar
    only (no graph read); the other arguments reach the handler."""
    import argparse
    scope = _scope_of(rest) or _project_scope(rest, environ)
    extra, i = [], 0
    while i < len(rest):
        if rest[i] in ("--scope", "--project"):
            i += 2
            continue
        if not rest[i].startswith(("--scope=", "--project=")):
            extra.append(rest[i])
        i += 1
    if not scope:
        joined = " ".join(rest)
        cli._say(sys.stdout, cli.BAD_SCOPE if "--scope" in joined
                 else cli.NO_KEY if "--project" in joined else cli.USAGE)
        return cli.ERROR
    import os
    ctx = cli.Context(verb=verb, args=argparse.Namespace(scope=scope),
                      scope_iri=scope, environ=os.environ if environ is None else environ,
                      extra=extra, out=sys.stdout)
    return HANDLERS[verb](ctx)


def main(argv=None, *, environ: Optional[MutableMapping[str, str]] = None,
         handlers: Optional[Mapping] = None, query=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    verb = argv[0] if argv and not argv[0].startswith("-") else None
    if verb == "exec" and handlers is None:
        from neptune_memory.backfill import executor
        return executor.main(argv[1:])
    if verb == "settle" and "--sweep" in argv[1:] and handlers is None \
            and not {"-h", "--help"} & set(argv[1:]):
        # The requeue sweep: host-wide, launched by the supervisor,
        # so it takes no --scope; it reads this computer's projects itself.
        # With --help the verb's help is printed instead.
        from neptune_memory.backfill import requeue
        return requeue.main(argv[1:])
    # Gate on the table that is dispatched.
    active = handlers or HANDLERS
    helping = bool({"-h", "--help"} & set(argv[1:]))
    # Fill the graph/AWS variables from the app config first, as cli.main
    # does (it skips any already set): the project lookup files are per
    # graph, so ``--project`` read before this finds no scope when the
    # caller's environment has no NEPTUNE_GRAPH_ID, as in a KiroCrew command
    # job. A local file read only; no graph call. Only for a call cli.main
    # (or the local pause/resume) will run: --help, an unknown verb or
    # arguments its parser refuses leave the caller's environment as it was
    # (swe L7), as cli.main fills only after its own checks.
    import os
    if not helping and (verb in active or verb in ("pause", "resume")) and _parses(argv):
        cli.fill_env(os.environ if environ is None else environ)
    if verb in ("pause", "resume") and handlers is None and not helping:
        return _local_verb(verb, argv[1:], environ)
    scope = (_scope_of(argv) or _project_scope(argv, environ)) if verb in active else None
    # The daily sync job runs ``step --scheduled`` (R43): exits are mapped
    # after the run, including a sign-in failure cli.main reports before the
    # verb starts, so the mapping lives here and not in the handler.
    scheduled = verb == "step" and "--scheduled" in argv[1:] and not helping
    # Both records name the scheduled verb, so a run the job's timeout ended
    # (only ``started`` written) is told apart from a person's ``step``.
    named = "step --scheduled" if scheduled else verb
    if scope:
        _record(scope, named, None, "started", scheduled)
    seen = {}

    def on_context(ctx) -> None:
        # The scope cli.main resolved: with no selection file for this graph
        # it comes from the project's pin in the graph (graph HIGH-2), and is
        # recorded now, before the handler runs. No second graph read.
        seen["ctx"] = ctx
        if not scope and ctx.scope_iri:
            _record(ctx.scope_iri, named, None, "started", scheduled)
    tee = _Tee(sys.stdout) if scheduled else None
    if tee is not None:
        saved, sys.stdout = sys.stdout, tee
    try:
        code = cli.main(argv, environ=environ, handlers=active, query=query, options=OPTIONS,
                        on_context=on_context)
    finally:
        if tee is not None:
            sys.stdout = saved
    ctx = seen.get("ctx")
    resolved = scope or (ctx.scope_iri if ctx is not None else None)
    cause = getattr(ctx, "cause", None)
    if resolved:
        # The terminal code, so the local file says what really happened.
        held = scheduled and code == cli.NEEDS_PERSON and cause == step.CAUSE_PAUSED
        _record(resolved, named, code,
                step.PAUSED_REASON if held else cli.EXIT_MEANING.get(code, "error"), scheduled)
    if scheduled:
        return step.scheduled_result(resolved, _arg(argv, "--project") or "", code, tee.first,
                                     cause=cause)
    return code


def _parses(argv) -> bool:
    """``cli.main``'s parser accepts ``argv`` (no usage error). Parsing only:
    nothing is printed, nothing is read."""
    try:
        cli._parser(OPTIONS).parse_known_args(argv)
    except (cli._Usage, cli._Exit):
        return False
    return True


class _Tee:
    """sys.stdout for ``step --scheduled``: writes through, keeps the first
    line (the owner line a scheduled notice is deduplicated on)."""

    def __init__(self, stream):
        self._stream, self._buf, self.first = stream, "", ""

    def write(self, text):
        if not self.first:
            self._buf += text
            if "\n" in self._buf:
                self.first = self._buf.split("\n", 1)[0]
        return self._stream.write(text)

    def flush(self):
        return self._stream.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _arg(argv, name: str) -> Optional[str]:
    """The value of ``name`` (``--x v`` or ``--x=v``) in ``argv``, or None."""
    for i, a in enumerate(argv):
        if a == name and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return None
