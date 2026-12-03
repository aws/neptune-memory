# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``neptune-memory harness`` — bind harnesses (kiro-cli, Claude Code, ...) to the launch contract.

Thin dispatch over ``adapters``: every subcommand works for every adapter
through the same interface, and an adapter that fails to import is reported
as unavailable instead of taking the command (or the CLI) down — the
kirocrew/tmux/kiroom adapters ship separately.

Exit codes: 0 ok · 1 failed / adapter unavailable · 2 usage or refusal
(``AdapterError``: no graph, no confirmation, foreign entry, ...; and a
confirmation the user declined).

@module neptune_memory.control.harness
"""

from __future__ import annotations

import os
import sys

from . import checkout, output
from .adapters import base

EX_OK, EX_FAIL, EX_USAGE = 0, 1, 2

SCOPE_HINT = ("memory is active only in bound directories — run `neptune-memory scope bind S-…` "
              "in a project to turn it on there")


def _adapters():
    from . import adapters

    return adapters


def _get(name: str):
    """(adapter, exit code). Prints the error itself."""
    try:
        return _adapters().get(name), EX_OK
    except KeyError as exc:
        output.error(str(exc.args[0] if exc.args else exc))
        return None, EX_USAGE
    except ImportError as exc:
        output.error(str(exc), "this harness adapter is not available in this build")
        return None, EX_FAIL


def notable_changes(name: str, changes) -> list:
    """Lines for the changes a user must know about: an agent we
    created, and a setting changed globally. ``create`` / ``set`` actions only.
    Setup and ``harness sync`` print them."""
    lines = []
    for c in changes or []:
        if not isinstance(c, dict):
            continue
        action, f, detail = c.get("action"), str(c.get("file") or ""), str(c.get("detail") or "")
        if action == "create" and name == "kiro-cli" and f.endswith(".json"):
            agent = os.path.basename(f)[:-5]
            lines.append(f"created agent {agent} (use: kiro-cli chat --agent {agent})")
        elif action == "set" and "memory.mode" in detail:
            lines.append("kiro-cli built-in memory: disabled globally "
                         "(restore: kiro-cli settings memory.mode read_write)")
        elif action in ("create", "set"):
            lines.append(f"{'created' if action == 'create' else 'set'} {f}" + (f" — {detail}" if detail else ""))
    return lines


def _print_result(res: dict, verb: str, name: str = "") -> None:
    for w in res.get("warnings") or []:
        sys.stdout.write(f"  {output.glyph(output.WARN)} {w}\n")
    written = res.get("written") or []
    # Adapters that run a script (kirocrew, tmux, kiroom) report what they did
    # through ``changes`` only, with no ``written``: that is not "nothing
    # changed". The file count still counts files.
    done = [c for c in res.get("changes") or [] if isinstance(c, dict)] if not written else []
    if res.get("dry_run"):
        print("dry run — nothing written")
    elif res.get("cancelled"):
        print("cancelled — nothing written")
    else:
        changed = (f"{len(written)} file(s) changed" if written else
                   f"{len(done)} change(s) made" if done else "nothing changed")
        if res.get("ok", True) is False:
            # A failed result is never success-shaped: an adapter may RETURN
            # {"ok": False, "error": ...} instead of raising.
            print(f"{verb}: failed — {changed}")
        else:
            print(f"{verb}: {changed}")
        for c in done:
            detail = str(c.get("detail") or "")
            print(f"  {c.get('action', '')} {c.get('file', '')}" + (f" — {detail}" if detail else ""))
        if written:
            # The file count replaces the per-change list, but never the
            # changes a person must know about: an agent created, kiro-cli's
            # global memory.mode turned off.
            for line in notable_changes(name, res.get("changes") or []):
                print(f"  {line}")
        # Skips found while writing are never silent.
        for sk in res.get("skipped") or []:
            if isinstance(sk, dict):
                print(f"  {output.glyph(output.WARN)} skip {sk.get('file', '')} — {sk.get('reason', '')}")
    if res.get("error"):  # the reason, in any mode
        print(f"  {output.glyph(output.WARN)} {res['error']}")
    if res.get("backup"):
        print(f"  backup: {res['backup']}")


# ------------------------------------------------------------------ commands


def _ignored() -> set:
    """Harnesses the user opted out of auto-binding (``harness ignore``)."""
    from . import registry

    try:
        return set(registry.harness_optouts(registry.load()))
    except registry.RegistryError:
        return set()


def cmd_list(args) -> int:
    ads = _adapters()
    rows = []
    ignored = _ignored()
    for name in ads.names():
        try:
            a = ads.get(name)
        except ImportError as exc:
            rows.append({"name": name, "available": False, "installed": False, "bound": False,
                         "version": "", "detail": str(exc)})
            continue
        try:
            det = a.detect() or {}
            st = a.status() or {}
        except Exception as exc:  # noqa: BLE001 — one adapter's bug is one row
            rows.append({"name": name, "available": True, "installed": False, "bound": False,
                         "version": "", "detail": f"{type(exc).__name__}: {exc}"})
            continue
        rows.append({"name": name, "available": True, "installed": bool(det.get("installed")),
                     "bound": bool(st.get("bound")), "version": det.get("version") or "",
                     "detail": det.get("detail") or ""})
    for r in rows:
        r["ignored"] = r["name"] in ignored
    if args.json:
        output.emit_json({"harnesses": rows})
        return EX_OK
    for r in rows:
        state = ("unavailable" if not r["available"] else
                 "bound" if r["bound"] else "installed" if r["installed"] else "not installed")
        print(f"  {r['name']:<12} {state:<14} {r['version']}" + ("  (ignored)" if r["ignored"] else ""))
    return EX_OK


def cmd_status(args) -> int:
    ads = _adapters()
    if args.name:
        a, err = _get(args.name)
        if a is None:
            return err
        loaded = {args.name: a}
    else:
        loaded = {}
    out = {}
    rc = EX_OK
    for name in ([args.name] if args.name else ads.names()):
        a = loaded.get(name)
        if a is None:
            try:
                a = ads.get(name)
            except ImportError as exc:
                out[name] = {"available": False, "detail": str(exc)}
                rc = EX_FAIL  # as `harness status <name>` exits for it
                continue
        try:
            out[name] = {"available": True, **(a.status() or {})}
        except Exception as exc:  # noqa: BLE001
            out[name] = {"available": True, "error": f"{type(exc).__name__}: {exc}"}
            rc = EX_FAIL
    ignored = _ignored()
    for name, st in out.items():
        st["ignored"] = name in ignored
    if args.json:
        output.emit_json({"harnesses": out})
        return rc
    for name, st in out.items():
        mark = " (ignored)" if st["ignored"] else ""
        if not st.get("available"):
            print(f"{name}{mark}: unavailable — {st.get('detail', '')}")
        elif st.get("error"):
            print(f"{name}{mark}: error — {st['error']}")
        else:
            print(f"{name}{mark}: {'bound' if st.get('bound') else 'not bound'}"
                  + (f" — {st['summary']}" if st.get("summary") else ""))
    return rc


def _run(args, method: str, verb: str) -> int:
    a, err = _get(args.name)
    if a is None:
        return err
    # A complete options namespace (fields this subcommand does not parse read
    # as their defaults), so every adapter can read every option it knows.
    make = getattr(base, "make_opts", None)
    attended = output.attended()
    opts = make(**dict(vars(args), attended=attended)) if callable(make) else args
    unaccepted = ""
    if method == "install":
        # Name the code an explicit install binds; installing is consent to it
        # (recorded below), as confirming setup is.
        try:
            ok_src, unaccepted = checkout.checkout_accepted()
            if not ok_src:
                print(f"  {output.glyph(output.WARN)} {unaccepted}")
        except Exception as exc:  # noqa: BLE001 — a broken check never blocks an explicit install
            # Installing is still consent, but nothing can be recorded without
            # the check, so say so now rather than leave the daemon to refuse
            # later with no visible cause.
            unaccepted = ""
            print(f"  {output.glyph(output.WARN)} could not check whether this checkout was accepted "
                  f"({type(exc).__name__}: {str(exc)[:200]}) — binding as you asked, but acceptance was not "
                  "recorded, so `harness sync` and the daemon will not bind from this checkout until the "
                  "check works and you run `neptune-memory setup` from it")
    try:
        res = getattr(a, method)(opts) or {}
    except base.AdapterError as exc:
        output.error(str(exc), "neptune-memory setup" if "graph" in str(exc) else "")
        return EX_USAGE
    except Exception as exc:  # noqa: BLE001 — one adapter's bug is a failed run, not a traceback (as cmd_list/cmd_status)
        output.error(f"{args.name} {method} failed: {type(exc).__name__}: {exc}")
        return EX_FAIL
    _print_result(res, verb, args.name)
    if method in ("install", "refresh") and not res.get("dry_run") and not res.get("cancelled"):
        try:  # doctor reports this bind's outcome, not an older sync's
            from . import autobind

            autobind.note_result(args.name, res, f"harness {method}")
        except ImportError:
            pass
        except Exception as exc:  # noqa: BLE001 — recording for doctor never fails a completed run
            print(f"  {output.glyph(output.WARN)} could not record this result for doctor: "
                  f"{type(exc).__name__}: {exc}")
    if method == "install" and res.get("ok") and not res.get("dry_run") and not res.get("cancelled"):
        if unaccepted and attended:
            try:
                checkout.accept_checkout()
            except Exception:  # noqa: BLE001
                pass
        elif unaccepted:
            # Acceptance is standing consent: it needs a person at a terminal
            #. This install still happened.
            print(f"  {output.glyph(output.WARN)} not recorded as accepted (no terminal): harness sync and "
                  "the daemon will not bind from this checkout — run this command at a terminal to allow it")
        print(SCOPE_HINT)
    if res.get("cancelled"):
        # A declined confirmation is a refusal, like the no-terminal one the
        # adapter raises as AdapterError: exit 2, not 1.
        return EX_USAGE
    return EX_OK if res.get("ok", True) else EX_FAIL


def cmd_install(args) -> int:
    return _run(args, "install", "installed")


def cmd_uninstall(args) -> int:
    return _run(args, "uninstall", "uninstalled")


def cmd_refresh(args) -> int:
    return _run(args, "refresh", "refreshed")


# -------------------------------------------------------------------- parser


def register(sub, mcp_sub) -> None:  # noqa: ARG001 — mcp_sub unused by this module
    h = sub.add_parser("harness", help="bind harnesses (kiro-cli, claude-code, kirocrew, tmux, kiroom)")
    # Same parser class as the top level, so usage errors exit 2 uniformly.
    hs = h.add_subparsers(dest="harness_cmd", metavar="<action>", parser_class=sub._parser_class)

    lp = hs.add_parser("list", help="known harnesses and whether they are installed/bound")
    lp.add_argument("--json", action="store_true", help="machine-readable output")
    lp.set_defaults(func=cmd_list)

    sp = hs.add_parser("status", help="binding status of one harness (default: all)")
    sp.add_argument("name", nargs="?", default="")
    sp.add_argument("--json", action="store_true", help="machine-readable output")
    sp.set_defaults(func=cmd_status)

    ip = hs.add_parser("install", help="bind a harness to NeptuneMemory")
    ip.add_argument("name")
    ip.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    ip.add_argument("--dry-run", action="store_true", help="print the plan and exit")
    ip.add_argument("--only", action="append", default=[], metavar="GLOB",
                    help="kiro-cli: only these agents (repeatable)")
    ip.add_argument("--exclude", action="append", default=[], metavar="GLOB",
                    help="kiro-cli: skip these agents (repeatable)")
    ip.add_argument("--no-hooks", action="store_true", help="do not add prompt/stop hooks")
    ip.add_argument("--no-mcp", action="store_true", help="do not add the MCP server")
    ip.add_argument("--force-mcp", action="store_true",
                    help="kiro-cli: add MCP entries even though the KiroCrew app is enabled")
    ip.add_argument("--project", default="", metavar="DIR", help="bind a project instead of the user config")
    ip.add_argument("--scope", choices=("user", "project"), default="user", help="claude-code: config scope")
    ip.add_argument("--allow-read-tools", action="store_true",
                    help="claude-code: pre-approve the read-only NeptuneMemory tools")
    ip.add_argument("--takeover", action="store_true",
                    help="claude-code: replace a neptune-memory MCP server we did not write")
    ip.add_argument("--steering", action="store_true", help="kiro-cli: also link the steering docs")
    ip.add_argument("--no-cron", action="store_true", help="tmux: do not install the cron entries")
    ip.add_argument("--graph", default="", metavar="ALIAS", help="pin this binding to a registered graph")
    ip.set_defaults(func=cmd_install)

    up = hs.add_parser("uninstall", help="remove exactly what install added")
    up.add_argument("name")
    up.add_argument("--yes", action="store_true")
    up.add_argument("--project", default="", metavar="DIR", help="only this project's binding")
    up.add_argument("--takeover", action="store_true",
                    help="kirocrew: remove the app even if this checkout did not install it")
    up.set_defaults(func=cmd_uninstall)

    rp = hs.add_parser("refresh", help="re-apply the recorded binding (latches new agents)")
    rp.add_argument("name")
    rp.add_argument("--repoint-only", action="store_true",
                    help="only rewrite existing entries whose launcher path/args changed")
    rp.add_argument("--yes", action="store_true")
    rp.add_argument("--project", default="", metavar="DIR", help="only this project's binding")
    rp.set_defaults(func=cmd_refresh)

    # `_harness_sub` lets cli.py attach the autobind subcommands (sync, auto,
    # ignore, unignore) to this group, as `_mcp_sub` does for `mcp`.
    h.set_defaults(func=lambda a: (h.print_help(), EX_USAGE)[1], _harness_sub=hs)
