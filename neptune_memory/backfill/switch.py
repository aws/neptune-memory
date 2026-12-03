# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 ``disable`` and ``enable``: switch one source off or on.

``disable --project K --source <adapter>:<root> --reason "<why>"`` and
``enable --project K --source <adapter>:<root> --reason "<why>"``.

A source can stop on a reply shape the backfill does not know; without
``disable`` the owner's only ways out are to retry it (which stops it again)
or to wait for a fix. ``disable`` lets the owner keep
the rest of the project reading without them; ``enable`` undoes it. Works for
every source family.

What it writes, only through existing shapes (no new tool, node type or
vocabulary):

1. the registration's ``memory:enabled`` and its ``nm-reg`` line's
   ``disabled`` field (``decision`` when off, ``none`` when on), through
   :func:`registry.update_fields` (write shape 2, compare-and-set on the read
   command's sha, which does not change);
2. then a DecisionRecord quoting the owner's reason (R11), as ``register
   --update`` does for a changed command.

Every reader that plans or runs a source already skips one that is not
enabled or not ``disabled=none`` (``registry.plannable``, the executor's
source check), so the next ``step`` does not plan it and a step of it that is
started again stops at once. What the source already wrote stays. A source
switched off for another reason (its reader is not trusted, it was removed)
is not switched on by ``enable``.

@module neptune_memory.backfill.switch
"""
from __future__ import annotations

import argparse
from typing import Optional

from neptune_memory.backfill import answers, cli, nm_lines, registry

#: Shortest and longest accepted reason (it is quoted in the decision record).
REASON_MIN, REASON_MAX = 10, 500
#: The installed command an owner line names (as ``status``'s retry line).
BIN = "~/.local/bin/neptune-memory-backfill"

#: Owner lines (each passes owner_text_ok; asserted by test_bf2_switch).
DISABLED = ("{key} is switched off: the backfill does not read it until it is switched on "
            "again with: {cmd}")
ENABLED = "{key} is switched on again; the next step reads it."
ALREADY_OFF = "{key} was already switched off by the owner; nothing changed."
ALREADY_ON = "{key} is already switched on; nothing changed."
OTHER_REASON = ("{key} is switched off because {why}, so it was not switched on. Ask the "
                "person who looks after the backfill.")
NO_SOURCE = ("This project has no source {key}. Use the source's name as status shows it, "
             "for example code:github.com/example/repo.")
DAMAGED = "The registration of {key} could not be read, so nothing was changed."
CHANGED = ("The registration of {key} changed while this ran, so nothing was changed. Run "
           "this again.")
NOT_RECORDED = ("{key} was switched, but the reason could not be recorded. Run this again to "
                "record it.")
BAD_REASON = (f"Say why, in at least {REASON_MIN} characters, with --reason, then run this "
              "again.")

#: Why a source is off, in words, by its ``nm-reg`` ``disabled`` value.
_WHY = {"server-unwired": "its reader is not set up on this computer",
        "auth": "its sign-in is not set up", "removed": "it was removed by the owner",
        "untrusted": "its reader is not trusted"}


def command(verb: str, project: str, key: str) -> str:
    """The exact owner command for ``verb`` (``disable`` or ``enable``)."""
    return f'{BIN} {verb} --project {project} --source {key} --reason "<why>"'


def question(key: str) -> str:
    return f"Is the source {key} read by the backfill?"


def answer(on: bool) -> str:
    return "Yes: switched on by the owner." if on else "No: switched off by the owner."


class Deps:
    """Every graph touch of ``disable`` / ``enable``; tests override them."""

    def session(self):
        return answers.session_id()

    def read_registry(self, scope_iri):
        return registry.read(scope_iri)

    def update_fields(self, **kw):
        return registry.update_fields(**kw)

    def decision_record(self, **kw):
        return answers.ServerTools.decision_record(**kw)

    def scope_add_member(self, scope, entity):
        return answers.ServerTools.scope_add_member(scope, entity)

    def has_decision(self, scope_iri, question, answer) -> bool:
        from neptune_memory.backfill.register import Deps as RegisterDeps
        return RegisterDeps().has_decision(scope_iri, question, answer)


def _description(entry: dict, disabled: str) -> Optional[str]:
    """The registration's description with its ``nm-reg`` line's ``disabled``
    set, every other field kept; None when it has no readable line."""
    desc = entry.get("_description")
    line = nm_lines.parse(desc)
    if not isinstance(line, nm_lines.Line) or line.kind != "nm-reg":
        return None
    f = line.fields
    head = [ln for ln in desc.splitlines() if not ln.startswith("nm-")]
    return "\n".join([*head, nm_lines.render("nm-reg", {
        "contract": f["contract"], "disabled": disabled, "private": f.get("private"),
        "reader_tools_sha256": f.get("reader_tools_sha256")})])


def switch(scope_iri: str, key: str, on: bool, reason: str, project: str, *,
           deps: Deps = None) -> tuple:
    """Switch the source ``key`` of a project on or off. Returns (exit code, owner line)."""
    d = deps or Deps()
    reg = d.read_registry(scope_iri)
    found = [s for s in reg.sources if s.get("source_key") == key and s.get("contract") == 2]
    broken = [m for m in reg.malformed if m.get("source_key") == key]
    if broken:
        return cli.NEEDS_PERSON, DAMAGED.format(key=key)
    if not found:
        return cli.ERROR, NO_SOURCE.format(key=key)
    entry = found[0]
    disabled = entry.get("disabled") or "none"
    if on:
        if disabled not in ("none", "decision"):
            why = _WHY.get(disabled, "of a setting on this computer")
            return cli.REFUSED, OTHER_REASON.format(key=key, why=why)
        if entry.get("enabled") is True and disabled == "none":
            return _record(d, scope_iri, key, on, reason, ALREADY_ON.format(key=key))
    elif entry.get("enabled") is not True and disabled == "decision":
        return _record(d, scope_iri, key, on, reason, ALREADY_OFF.format(key=key))
    cmd = entry.get("fetch_command")
    # Switching off keeps another reason (``untrusted``...): ``enable`` must
    # never clear it.
    keep = disabled if disabled not in ("none", "decision") else "decision"
    desc = _description(entry, "none" if on else keep)
    if not cmd or desc is None:
        return cli.NEEDS_PERSON, DAMAGED.format(key=key)
    try:
        d.update_fields(reg_iri=entry["_iri"], expected_sha=registry.command_sha(cmd),
                        fetch_command=cmd, enabled=on, description=desc)
    except registry.RegistrationChanged:
        return cli.NEEDS_PERSON, CHANGED.format(key=key)
    done = ENABLED.format(key=key) if on else \
        DISABLED.format(key=key, cmd=command("enable", project, key))
    return _decide(d, scope_iri, key, on, reason, done)


def _decide(d, scope_iri, key, on, reason, line) -> tuple:
    """The DecisionRecord quoting the owner's reason (R11), then ``line``."""
    reply = d.decision_record(question=question(key), answer=answer(on),
                              human_statement=" ".join(reason.split()), scope_id=scope_iri)
    if not isinstance(reply, dict) or not reply.get("id"):
        return cli.ERROR, NOT_RECORDED.format(key=key)
    answers._scope_scaffold(scope_iri, (reply.get("scaffold_position"),
                                        reply.get("scaffold_argument"),
                                        reply.get("scaffold_evidence")), d)
    return cli.OK, line


def _record(d, scope_iri, key, on, reason, line) -> tuple:
    """Already in the asked state: nothing is switched, but a reason a
    previous run could not record is recorded now, so NOT_RECORDED's "run
    this again" works."""
    if d.has_decision(scope_iri, question(key), answer(on)):
        return cli.OK, line
    return _decide(d, scope_iri, key, on, reason, line)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise cli._Usage(message)


def add_options(p) -> None:
    """``disable`` / ``enable``'s own options (their parser and ``--help``)."""
    p.add_argument("--source", required=True, metavar="ADAPTER:ROOT",
                   help="the source to switch, as status names it "
                        "(for example code:github.com/example/repo)")
    p.add_argument("--reason", help=f"why ({REASON_MIN} to {REASON_MAX} characters; kept in "
                                    f"the project's decision record)")


def _handler(ctx: cli.Context, on: bool, deps: Optional[Deps]) -> int:
    out = ctx.out
    p = _Parser(prog=f"{cli.PROG} {'enable' if on else 'disable'}", add_help=False)
    add_options(p)
    try:
        a = p.parse_args(ctx.extra)
    except cli._Usage:
        cli._say(out, cli.USAGE)
        return cli.ERROR
    d = deps or Deps()
    if not d.session():
        cli._say(out, answers.NO_SESSION)
        return cli.ERROR
    text = (a.reason or "").strip()
    if not REASON_MIN <= len(text) <= REASON_MAX:
        cli._say(out, BAD_REASON)
        return cli.ERROR
    from neptune_memory.backfill.status import _project_key
    code, line = switch(ctx.scope_iri, a.source, on, text, _project_key(ctx), deps=d)
    cli._say(out, line)
    return code


def disable_handler(ctx: cli.Context, *, deps: Deps = None) -> int:
    """``disable --project K --source <adapter>:<root> --reason "<why>"``."""
    return _handler(ctx, False, deps)


def enable_handler(ctx: cli.Context, *, deps: Deps = None) -> int:
    """``enable --project K --source <adapter>:<root> --reason "<why>"``."""
    return _handler(ctx, True, deps)
