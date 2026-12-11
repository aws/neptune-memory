# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``neptune-memory-backfill``: the skeleton every v2 verb runs under.

This module owns what all verbs share and nothing a verb does:

* the env fill: an unset ``NEPTUNE_GRAPH_ID``, ``AWS_PROFILE`` or ``AWS_REGION``
  comes from the NeptuneMemory app's ``config.json``, with the app's own rules
  (``nmcore.graph_env``): no ``AWS_PROFILE`` while the edition's credential
  session file is in use, and never ``AWS_DEFAULT_REGION``. No graph id
  anywhere -> exit 1;
* the exit table (below) and its scheduled-run mapping;
* the verb table, with ``--scope`` or ``--project`` on every verb
  (``--project <project_key>`` names the scope through ``selection``, so the
  interview never shows the agent a scope id);
* the scope read every verb needs, through the bootstrap engine's bounded,
  label-bound resolution (read-only);
* the rule that every owner line it prints passes ``owner_text_ok``.
  Raw errors are never echoed: they carry ids, ARNs and paths. ``--help`` is
  not owner text: it names the verbs, and ``reset-watermark`` is one.

Verbs are handlers ``handler(ctx) -> exit code`` passed to :func:`main`
(``register``, ``pin``, ``status``, ``record-answers``, ``step``, ``exec``,
``settle``, ...). An unregistered verb exits 1 with a plain line, before any
graph call.

Usage errors exit 1, not argparse's 2: exit 2 means "refused" here, and a SOP
step that lists 2 as expected must never mistake a typo for a refusal.

@module neptune_memory.backfill.cli
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, MutableMapping, Optional

from neptune_memory.backfill.owner_text import (
    GENERIC, SIGNIN_AWS, SIGNIN_GIT, owner_text_ok, translate,
)

PROG = "neptune-memory-backfill"

# ── exit table ───────────────────────────────────────────────
OK = 0             # handed off, done, or nothing to do
ERROR = 1          # error
REFUSED = 2        # refused (no consent, legacy pin, worker context)
NEEDS_PERSON = 3   # needs a person, or queued
PAUSED_SIGNIN = 4  # paused on sign-in
DECLINED = 5       # owner declined (record-answers --open only)
PROGRESSED = 6     # progressed; run the same step again (in-session only)

EXIT_MEANING = {
    OK: "handed off, done, or nothing to do",
    ERROR: "error",
    REFUSED: "refused (no consent, legacy pin, worker context)",
    NEEDS_PERSON: "needs a person, or queued",
    PAUSED_SIGNIN: "paused on sign-in",
    DECLINED: "owner declined (record-answers --open only)",
    PROGRESSED: "progressed; run the same step again (in-session only)",
}


def scheduled_exit(code: int) -> int:
    """The exit a scheduled ``step`` returns: only 0, 1, 2 (3, 4, 6 -> 0).

    5 is ``record-answers --open`` only and never reaches a scheduled run, so it
    passes through unchanged rather than being hidden.
    """
    return OK if code in (NEEDS_PERSON, PAUSED_SIGNIN, PROGRESSED) else code


#: Every verb, in its order. Options beyond ``--scope`` and
#: ``--project`` belong to each verb and reach it in ``ctx.extra``.
VERBS = ("step", "status", "exec", "settle", "register", "pin",
         "record-answers", "revoke-run", "pause", "resume", "disable", "enable",
         "link", "enrich", "reset-watermark", "migrate-project")

#: The verbs that write on the caller's Session and so take ``--session``.
#: The value overrides the current directory's
#: ``neptune-memory-state/session-id``: a KiroCrew chat's shell does not run in
#: the NeptuneMemory server's run directory, so its file is not there; the chat
#: reads its session from ``ServerVersion`` and passes it here.
SESSION_VERBS = ("register", "pin", "record-answers", "settle", "revoke-run")
#: A handler's ``scopeless(extra)`` names the calls ``main`` runs with neither
#: ``--scope`` nor ``--project``: record-answers' project-name and conflict
#: answers, which pick the scope themselves. Every other call
#: needs one of the two.

# ── owner lines this module prints (each passes owner_text_ok) ─────────────
NO_GRAPH = ("This computer has no memory graph set up for NeptuneMemory. "
            "Set it up on the NeptuneMemory app page, then retry.")
NOT_AVAILABLE = "This command is not available in this version of NeptuneMemory yet."
BAD_SCOPE = "That project id does not look right. Use the id shown when the project was set up."
NO_PROJECT = "No project with that id was found in this computer's memory graph."
BAD_KEY = "That project key does not look right. Use the key the project was set up with."
NO_KEY = ("No project with that key was set up on this computer or pinned in its memory "
          "graph. Set the project up first, then retry.")
USAGE = f"Run {PROG} --help to see the commands."
BAD_SESSION = ("That session id does not look right. Use the session id the assistant's "
               "memory tools report, then retry. Nothing was changed.")

#: The translations that mean "a person must sign in again" -> exit 4.
_SIGNIN_LINES = frozenset({SIGNIN_AWS, SIGNIN_GIT})

#: config.json key -> env var, as nmcore.graph_env emits them. The last three
#: name the graph's account, role and sign-in provider, for the edition's own
#: credential handling (nmcore.graph_env); the public build reads none of them.
_CONFIG_ENV = (("graph_id", "NEPTUNE_GRAPH_ID"),
               ("aws_profile", "AWS_PROFILE"),
               ("aws_region", "AWS_REGION"),
               ("account_id", "NEPTUNE_MEMORY_AWS_ACCOUNT_ID"),
               ("iam_role", "NEPTUNE_MEMORY_AWS_ROLE"),
               ("aws_provider", "NEPTUNE_MEMORY_AWS_PROVIDER"))

#: The NeptuneMemory app's name under ``$KIROCREW_HOME/apps`` (nmcore.APP_NAME).
_APP_NAME = "neptune-memory"


def config_path(environ: Mapping[str, str]) -> Path:
    """Where the app keeps ``config.json``; the same resolution as ``nmcore.data_dir``."""
    data = (environ.get("NM_KIROCREW_DATA_DIR") or "").strip()
    if data:
        return Path(data) / "config.json"
    root = (environ.get("KIROCREW_HOME") or "").strip()
    if not root:
        # HOME from ``environ``, as ``sync_job`` reads the job store under it,
        # so the app config and the job store never come from two homes.
        from neptune_memory.backfill.sync_job import _home
        root = os.path.join(_home(environ), ".kiro", "crew")
    return Path(root) / "apps" / _APP_NAME / "data" / "config.json"


def _credential_session_in_use(environ: Mapping[str, str]) -> bool:
    """nmcore._in_credential_sandbox for ``environ``: AWS_SHARED_CREDENTIALS_FILE
    is the edition's credential session file (the public edition has none).
    False when the edition cannot be loaded."""
    try:
        from neptune_memory import graph, plugins
        return plugins.session_file_in_use(environ, plugins.credential_session(graph._edition()))
    except Exception:  # noqa: BLE001 — the env fill never fails on the edition
        return False


def fill_env(environ: MutableMapping[str, str]) -> list[str]:
    """Fill unset graph/AWS variables from the app config; return the keys filled.

    A missing or unreadable config is "no config", not an error: the caller
    then reports a missing graph id if there is none. An empty value (the
    default ``account_id``) fills nothing.
    """
    try:
        cfg = json.loads(config_path(environ).read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(cfg, dict):
        return []
    filled = []
    for key, var in _CONFIG_ENV:
        value = cfg.get(key)
        if environ.get(var) or not value or not isinstance(value, str):
            continue
        if var == "AWS_PROFILE" and _credential_session_in_use(environ):
            # While that file is in use ~/.aws may be unreadable: a named profile
            # turns a recoverable "no credentials" into ProfileNotFound
            # (nmcore.graph_env).
            continue
        if var == "AWS_PROFILE":
            # botocore reads AWS_DEFAULT_PROFILE before AWS_PROFILE, so an
            # inherited one would silently beat the profile filled here
            # Dropped, not set: like nmcore.graph_env, this
            # never writes an AWS_DEFAULT_* variable.
            environ.pop("AWS_DEFAULT_PROFILE", None)
        environ[var] = value
        filled.append(var)
    region = _decided_region(cfg)
    config_graph = cfg.get("graph_id")
    if (region and not environ.get("NEPTUNE_GRAPH_REGION")
            and isinstance(config_graph, str) and config_graph
            and environ.get("NEPTUNE_GRAPH_ID") == config_graph):
        # graph.py reads NEPTUNE_GRAPH_REGION, never AWS_REGION, so without
        # it a backfill run from a terminal reached a graph outside
        # us-east-1 in the wrong region, as nmcore.graph_env sets it.
        # Only for the config's own graph: the region belongs to it, and an
        # exported NEPTUNE_GRAPH_ID for another graph keeps its own rule.
        environ["NEPTUNE_GRAPH_REGION"] = region
        filled.append("NEPTUNE_GRAPH_REGION")
    return filled


def _decided_region(cfg: Mapping) -> str:
    """The app config's aws_region when it is a confirmed region, else "".

    A config_schema-1 file's region is still undecided (the app's
    ``nmcore.legacy_region_pending``): until the app confirms it, it must
    not steer the graph client. A file without the key is schema 1.
    """
    try:
        schema = int(cfg.get("config_schema") or 1)
    except (TypeError, ValueError):
        schema = 1
    region = cfg.get("aws_region")
    if schema < 2 or not isinstance(region, str):
        return ""
    from neptune_memory.graph import AWS_REGION_RE
    region = region.strip()
    return region if AWS_REGION_RE.match(region) else ""


@dataclass
class Context:
    """What a verb handler receives."""

    verb: str
    args: argparse.Namespace
    scope_iri: Optional[str]  # None only for a handler's ``scopeless`` call
    environ: MutableMapping[str, str]
    extra: list[str] = field(default_factory=list)
    out: object = None
    #: Why the handler stopped, when a caller acts on it: ``step`` sets it for
    #: a project its owner paused and for a missing or expired go-ahead, so
    #: the daily sync job (``step.scheduled_result``) maps the exit on the
    #: cause, never on the printed text.
    cause: Optional[str] = None


Handler = Callable[[Context], int]


class _Usage(Exception):
    """argparse wanted to exit; we exit 1 instead of its 2."""


class _Exit(Exception):
    """argparse finished on its own (``--help``); main() returns instead of exiting."""

    def __init__(self, status: int):
        super().__init__(status)
        self.status = status


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # noqa: D401 — argparse override
        raise _Usage(message)

    def exit(self, status=0, message=None):  # noqa: D401 — argparse override
        # argparse's help action prints and then calls exit(); raising SystemExit
        # here would kill an in-process caller, so main() turns it into a code.
        if message:
            print(message, file=sys.stderr, end="")
        raise _Exit(status)


def _shared_options(sp, verb: str) -> None:
    # One of the two names the project; record-answers runs two calls with
    # neither. main() checks.
    sp.add_argument("--scope", help="the project's scope id (S-...)")
    sp.add_argument("--project", help="the project key; names the scope this computer's "
                    "bootstrap chose, or the one its pin is in")
    if verb in SESSION_VERBS:
        sp.add_argument("--session", help="the chat's session id (s- plus 12 hex, as "
                        "ServerVersion reports it); overrides the current directory's "
                        "session file")


def _full_help(verb: str, add_options: Callable) -> type:
    """A ``-h/--help`` action that prints the verb's whole usage: the shared
    options and the verb's own (``add_options``), then exits 0 (each verb parses its own options from ``ctx.extra`` with
    ``add_help=False``, so the top-level help listed only ``--scope``). The
    verb's options are never added to the top-level parser, so they still
    reach the verb in ``ctx.extra``."""
    class _Help(argparse.Action):
        def __init__(self, option_strings, dest=argparse.SUPPRESS, default=argparse.SUPPRESS,
                     help=None):
            super().__init__(option_strings, dest=dest, default=default, nargs=0, help=help)

        def __call__(self, parser, namespace, values, option_string=None):
            full = _Parser(prog=f"{PROG} {verb}", description=f"{verb}")
            _shared_options(full, verb)
            add_options(full)
            full.print_help()
            parser.exit()
    return _Help


def _parser(options: Mapping[str, Callable] | None = None) -> argparse.ArgumentParser:
    """The top-level parser. ``options``: verb -> its ``add_options(parser)``,
    used only by that verb's ``--help`` (:func:`_full_help`)."""
    p = _Parser(prog=PROG, description="NeptuneMemory backfill v2.")
    sub = p.add_subparsers(dest="verb", metavar="{" + ",".join(VERBS) + "}")
    for verb in VERBS:
        adder = (options or {}).get(verb)
        sp = sub.add_parser(verb, help=f"{verb}", add_help=adder is None)
        if adder is not None:
            sp.add_argument("-h", "--help", action=_full_help(verb, adder),
                            help="show this help message and exit")
        _shared_options(sp, verb)
    return p


def _say(stream, line: str) -> None:
    """Print one owner line. A line that fails owner_text_ok is a bug here, so
    the generic line goes out instead of the jargon."""
    print(line if owner_text_ok(line) else GENERIC, file=stream)


def _resolve_scope(scope_id: str, query) -> str:
    """The scope's full IRI, read through the bootstrap engine (bounded, read-only)."""
    from neptune_memory.bootstrap_engine.pinning import _require_scope_short, _resolve_scope
    return _resolve_scope(query, _require_scope_short(scope_id))


def _chain_text(exc: BaseException) -> str:
    """Type and text of ``exc`` and every exception it was raised from.

    The graph layer wraps a failed credential retry in a RuntimeError whose
    own text may not name the botocore code; the original is its __cause__.
    """
    parts, seen = [], set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        parts.append(f"{type(exc).__name__}: {exc}")
        exc = exc.__cause__ or exc.__context__
    return "\n".join(parts)


def _exit_for(exc: BaseException, out, err) -> int:
    """Plain line for an exception; 4 when a person must sign in again.

    Harvested text that could not be scanned is exit 3: the verb
    wrote nothing, and a person has to install or repair the secret scanner.
    """
    from neptune_memory.backfill.redaction import RedactionUnavailable
    if isinstance(exc, RedactionUnavailable):
        _say(out, exc.owner_line)
        print(f"[{PROG}] {type(exc).__name__}", file=err)
        return NEEDS_PERSON
    line = translate(_chain_text(exc))
    _say(out, line)
    if line in _SIGNIN_LINES:
        # A sign-in failure also names its cause for the operator (the type alone did not say which credential failed).
        print(f"[{PROG}] {type(exc).__name__}: {signin_cause(exc)}", file=err)
        return PAUSED_SIGNIN
    # Operators get the exception type only; the text may carry ids and paths.
    print(f"[{PROG}] {type(exc).__name__}", file=err)
    return ERROR


#: How much of the deepest cause's first line ``signin_cause`` keeps.
CAUSE_MAX = 300


def signin_cause(exc: BaseException, environ: Mapping[str, str] | None = None) -> str:
    """One operator line for a sign-in failure: the botocore error code if
    any, the first line of the deepest cause with access keys, ARNs and graph
    endpoints removed (``graph._sanitize_error``), and the AWS profile in
    use. Never the credential hint or a secret; never raises."""
    environ = os.environ if environ is None else environ
    code, deepest, seen = None, exc, set()
    e = exc
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        deepest = e
        resp = getattr(e, "response", None)
        if code is None and isinstance(resp, dict):
            code = (resp.get("Error") or {}).get("Code") or None
        e = e.__cause__ or e.__context__
    text = (str(deepest).strip().splitlines() or [""])[0]
    try:
        from neptune_memory.graph import _sanitize_error
        text = _PATH.sub("<path>", _sanitize_error(text))[:CAUSE_MAX]
    except Exception:  # noqa: BLE001 — never hide the line behind an import
        text = ""
    # The graph client's order (graph._get_profile reads the NeptuneMemory
    # variable first), then botocore's own.
    var = next((v for v in ("NEPTUNE_MEMORY_AWS_PROFILE", "AWS_PROFILE", "AWS_DEFAULT_PROFILE")
                if environ.get(v)), None)
    head = [f"code={code}"] if code else []
    tail = [f"profile={environ[var]} ({var})" if var else "no AWS profile set"]
    # The line keeps this module's rule that nothing it prints carries ids or
    # paths: text that still fails owner_text_ok after the scrub is dropped,
    # and then the profile name, so the code and the type always remain.
    for parts in (head + [f"{type(deepest).__name__}: {text}"] + tail,
                  head + [type(deepest).__name__] + tail,
                  head + [type(deepest).__name__]):
        line = "; ".join(parts)
        if owner_text_ok(line):
            return line
    return type(deepest).__name__ if owner_text_ok(type(deepest).__name__) else "unknown"


#: An absolute or home path in an error text (``signin_cause``).
_PATH = re.compile(r"(?:~|(?<![\w.:])/)[^\s'\"(),;]+")


def main(argv: list[str] | None = None, *, environ: MutableMapping[str, str] | None = None,
         handlers: Mapping[str, Handler] | None = None, query=None,
         options: Mapping[str, Callable] | None = None,
         on_context: Callable[[Context], None] | None = None) -> int:
    """Run one verb; return its exit code (the caller exits with it).

    @param argv Arguments after the program name (default ``sys.argv[1:]``)
    @param environ The environment to fill and pass on (default ``os.environ``).
        The graph client reads ``os.environ`` itself, so a separate mapping
        only suits tests that inject ``query``.
    @param handlers verb -> handler; none are registered in this build
    @param query Graph read function (default the bootstrap engine's ``query``)
    @param options verb -> ``add_options(parser)``, so ``<verb> --help`` lists
        the verb's own options too (``verbs.OPTIONS``)
    @param on_context Called with the handler's Context just before the
        handler runs, so ``verbs.main`` learns the scope this call resolved
        (the selection file, or the pin in the graph) with no second graph
        read, and reads ``Context.cause`` after the handler returns
    """
    out, err = sys.stdout, sys.stderr
    environ = os.environ if environ is None else environ
    handlers = handlers or {}
    try:
        args, extra = _parser(options).parse_known_args(sys.argv[1:] if argv is None else argv)
    except _Usage as exc:
        print(f"[{PROG}] {exc}", file=err)
        _say(out, USAGE)
        return ERROR
    except _Exit as exc:  # --help / -h: argparse already printed the help
        return OK if exc.status == 0 else ERROR
    if not args.verb:
        _say(out, USAGE)
        return ERROR

    scopeless = getattr(handlers.get(args.verb), "scopeless", None)
    project = args.project
    if args.scope is not None and project is not None:
        print(f"[{PROG}] --scope and --project name the same thing; give one", file=err)
        _say(out, USAGE)
        return ERROR
    if args.scope is None and project is None and not (scopeless and scopeless(list(extra))):
        print(f"[{PROG}] the following arguments are required: --scope or --project", file=err)
        _say(out, USAGE)
        return ERROR
    from neptune_memory.bootstrap_engine import PROJECT_KEY_RE
    if project is not None and not PROJECT_KEY_RE.match(project):
        _say(out, BAD_KEY)
        return ERROR

    from neptune_memory.bootstrap_engine import InvalidRequest, require_scope_id
    try:
        if args.scope is not None:
            require_scope_id(args.scope, "scope")
    except InvalidRequest:
        _say(out, BAD_SCOPE)
        return ERROR

    session = getattr(args, "session", None)
    if session is not None and not session_ok(session):
        _say(out, BAD_SESSION)
        return ERROR

    fill_env(environ)
    if not environ.get("NEPTUNE_GRAPH_ID"):
        _say(out, NO_GRAPH)
        return ERROR

    handler = handlers.get(args.verb)
    if handler is None:
        _say(out, NOT_AVAILABLE)
        return ERROR

    if query is None:
        from neptune_memory.bootstrap_engine import query
    from neptune_memory.bootstrap_engine import BootstrapError
    try:
        if project is not None:
            from neptune_memory.backfill import selection
            args.scope = selection.resolve(project, query, environ=environ)
            if args.scope is None:
                _say(out, NO_KEY)
                return ERROR
        scope_iri = None if args.scope is None else _resolve_scope(args.scope, query)
    except InvalidRequest:
        _say(out, BAD_SCOPE)
        return ERROR
    except BootstrapError as exc:
        # pinning._resolve_scope has no typed "not found" error; adding one would
        # change bootstrap_engine, which this CR does not touch. Its wording is
        # pinned instead: test_unknown_scope_exits_1_plain drives the real
        # resolver with an empty-row query, so a reworded message fails there.
        if "not found" in str(exc):
            _say(out, NO_PROJECT)
            return ERROR
        return _exit_for(exc, out, err)
    except Exception as exc:  # noqa: BLE001 — every failure gets one plain line
        return _exit_for(exc, out, err)

    ctx = Context(verb=args.verb, args=args, scope_iri=scope_iri, environ=environ,
                  extra=list(extra), out=out)
    if on_context is not None:
        on_context(ctx)
    if session is not None:
        _pin_session(session)
    try:
        return int(handler(ctx))
    except Exception as exc:  # noqa: BLE001 — a verb's crash is still one plain line
        return _exit_for(exc, out, err)
    finally:
        if session is not None:
            _pin_session(None)  # an in-process caller's next verb reads its own file again


def session_ok(value: str) -> bool:
    """True for a session id the launchers mint or derive: ``s-`` plus 12
    lowercase hex (8 for older ids), bare or as ``session/s-...``. The same
    rule the session file is read with (``valid_state_file_id``), so the flag
    accepts exactly what the file could hold."""
    from neptune_memory.session_identity import valid_state_file_id
    return valid_state_file_id(value)


def _pin_session(value: str | None) -> None:
    """Pin (or clear) this process's session: ``graph._get_session_id`` then
    returns it before reading the current directory's file, so the verb's own
    check and every Interaction it writes use it."""
    from neptune_memory import graph
    graph.pin_session_id(value)
