# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Harness discovery and automatic binding.

Installing NeptuneMemory is the only step: every harness found on the machine is
bound, and harnesses or agents that appear later are bound too. Nothing has to
be installed per harness.

What runs ``sync``:
- ``neptune-memory setup``.
- ``neptune-memory harness sync``.
- The daemon's ``tick``, every ``INTERVAL_S``.

What ``sync`` does:
- **Bound harnesses:** re-applies the recorded selection, so a new kiro-cli
  agent gets the entries.
- **Detected but unbound harnesses:** installs them.

Never fighting the user:
- A harness the user uninstalled or ignored is never re-added. The opt-out is
  recorded in control.json by ``registry.forget_harness``.
- ``opts.auto`` tells adapters not to recreate an entry the user removed by
  hand.
- Turn it all off with ``harness auto off``, or with
  ``NEPTUNE_MEMORY_NO_AUTO_BIND=1`` (``true``/``yes``/``on`` or any other
  value also opts out; unset, empty, ``0``, ``false``, ``no`` and ``off`` do
  not).

Which harnesses are bound automatically:
- **kiro-cli and Claude Code:** yes. Their binding is config entries the
  harness reads at spawn. Those entries do nothing outside directories bound
  with ``scope bind``, and they add no tool approvals.
- **The KiroCrew app and the KiRoom plugin:** never. They bind themselves.
- **tmux:** never. Its tooling edits tmux and cron state, so it needs an
  explicit ``harness install tmux``.

@module neptune_memory.control.autobind
"""

from __future__ import annotations

import argparse
import calendar
import os
import shutil
import time

from . import fsutil, output, paths, registry

AUTO_HARNESSES = ("kiro-cli", "claude-code")
SELF_MANAGED = {
    "kirocrew": "the KiroCrew app binds its own sessions (Apps → NeptuneMemory)",
    "kiroom": "the KiRoom NeptuneMemory plugin binds KiRoom",
}
INTERVAL_S = 600


def _self_managed_present(name: str) -> bool:
    """Presence without calling the adapter: ``doctor --no-kirocrew`` (run by the
    KiroCrew app itself) must never reach back into KiroCrew."""
    if name == "kirocrew":
        from .adapters.base import kirocrew_home

        return bool(shutil.which("kirocrew")) or kirocrew_home().is_dir()
    if name == "kiroom":
        return (paths.home() / ".kiroom").is_dir()
    return False
ENV_OFF = "NEPTUNE_MEMORY_NO_AUTO_BIND"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _load() -> dict:
    try:
        return registry.load()
    except registry.RegistryError:
        return registry._empty()


def env_disabled(environ=None) -> bool:
    """Whether ``NEPTUNE_MEMORY_NO_AUTO_BIND`` opts out (rule: ``paths.opted_out``)."""
    return paths.opted_out(ENV_OFF, environ)


def enabled(data: dict | None = None) -> bool:
    """On by default; off via ``harness auto off`` or ``NEPTUNE_MEMORY_NO_AUTO_BIND``."""
    if env_disabled():
        return False
    data = _load() if data is None else data
    return data.get("settings", {}).get("auto_bind", True) is not False


def set_auto(on: bool) -> None:
    def _apply(data):
        data["settings"]["auto_bind"] = bool(on)

    registry.mutate(_apply)


def state_file():
    return paths.state_dir() / "autobind.json"


def last_sync() -> dict:
    data, _err = fsutil.read_json(state_file(), own=True)
    return data if isinstance(data, dict) else {}


def note_result(name: str, res: dict, via: str) -> None:
    """Make an explicit bind of *name* the outcome doctor reports for it, so
    a confirming install clears the last sync's skips and one that skipped
    files shows them. Never raises."""
    try:
        last = last_sync()
        results = [r for r in last.get("results") or [] if isinstance(r, dict) and r.get("name") != name]
        results.append({"name": name, "action": via, "ok": bool(res.get("ok", True)), "at": _now(),
                        "skipped": [s for s in res.get("skipped") or [] if isinstance(s, dict)]})
        last["results"] = results
        last.setdefault("at", _now())
        fsutil.atomic_write_json(state_file(), last, own=True)
    except Exception:  # noqa: BLE001 — bookkeeping for doctor only
        pass


def plan(data: dict | None = None) -> list:
    """One row per known harness: what sync would do and why.

    Row keys: name, detected, bound, optout, action (install|refresh|none), reason.
    """
    from . import adapters

    data = _load() if data is None else data
    optouts = set(registry.harness_optouts(data))
    rows = []
    for name in adapters.names():
        row = {"name": name, "detected": False, "bound": name in data.get("harnesses", {}),
               "optout": name in optouts, "action": "none", "reason": ""}
        if name in SELF_MANAGED:
            row["detected"] = _self_managed_present(name)
            row["reason"] = SELF_MANAGED[name] if row["detected"] else "not installed"
            rows.append(row)
            continue
        try:
            info = adapters.get(name).detect() or {}
            row["detected"] = bool(info.get("installed"))
            row["version"] = str(info.get("version") or "")
        except Exception as exc:  # noqa: BLE001 — a broken adapter is reported, not fatal
            row["reason"] = f"detect failed: {type(exc).__name__}: {exc}"
            rows.append(row)
            continue
        if row["optout"]:
            row["reason"] = f"ignored (neptune-memory harness unignore {name})"
        elif name not in AUTO_HARNESSES:
            row["reason"] = ("bind explicitly: neptune-memory harness install " + name) if row["detected"] \
                else "not installed"
        elif not row["detected"]:
            row["reason"] = "not installed" + (" (binding recorded; harness missing)" if row["bound"] else "")
        elif row["bound"]:
            row["action"], row["reason"] = "refresh", "bound; new agents get the entries"
        else:
            row["action"], row["reason"] = "install", "found, not bound yet"
        rows.append(row)
    return rows


CHECK_FAILED = "could not check whether this checkout was accepted"


def _checkout_ok(data: dict | None = None) -> tuple:
    """``(ok, reason)``: may automation bind harnesses to this checkout's code?
    See ``checkout.checkout_accepted``. Fails CLOSED on an unexpected error
: automation must not bind code nobody accepted just because
    the check broke. An explicit ``harness install`` is consent and is not
    gated here."""
    try:
        from . import checkout

        return checkout.checkout_accepted(data=data)
    except Exception as exc:  # noqa: BLE001
        return False, (f"{CHECK_FAILED} ({type(exc).__name__}: {str(exc)[:200]}) — not binding automatically")


def sync(*, dry_run: bool = False, only=(), data: dict | None = None, consented: bool = False,
         explicit: bool = False, attended: bool = False) -> dict:
    """Bind found harnesses and refresh bound ones. Never raises.

    Returns ``{"at", "enabled", "results": [row + ok/changes/warnings/error]}``
    and persists it (0600) for ``status`` / ``doctor``. Refuses, with
    ``skipped`` set and no results, when this checkout is an unusual one a
    person never accepted.

    *consented*: a person is running this pass (``setup``), so a symlinked
    config is followed and recorded rather than refused as unattended.

    *explicit*: the caller already decided this checkout may be bound for
    this run (``setup`` after its checkout question, including ``--yes``
    without a terminal, which binds for that run only); the acceptance check
    is skipped and nothing is recorded as accepted.

    *attended*: a person at a terminal ran ``harness sync`` without having
    been asked anything yet, so each adapter runs as ``harness install`` does
    at a terminal: attended, and asking before it writes (``yes`` false), so
    a symlinked config is offered and is recorded only after an explicit yes. The daemon's tick never passes it.
    """
    summary = {"at": _now(), "enabled": False, "dry_run": bool(dry_run), "results": []}
    # The preamble is inside the never-raise guard too: _load only absorbs a
    # RegistryError, and cmd_sync calls this directly.
    try:
        from . import adapters
        from .adapters.base import make_opts

        data = _load() if data is None else data
        summary["enabled"] = enabled(data)
        ok, why = (True, "") if explicit else _checkout_ok(data)
    except Exception as exc:  # noqa: BLE001
        summary["error"] = f"{type(exc).__name__}: {exc}"
        return summary
    if not ok:
        summary["skipped"] = why
        return summary
    if not summary["enabled"] and not (attended or explicit or dry_run):
        # The opt-out turns it ALL off (module docstring): only a person at a
        # terminal running `harness sync`, or setup after its own question,
        # binds while it is off. doctor --fix and scripted syncs did not check
        #.
        summary["skipped"] = (f"auto-bind is off ({ENV_OFF} is set)" if env_disabled()
                              else "auto-bind is off (neptune-memory harness auto on)") \
            + "; bind one harness with: neptune-memory harness install NAME"
        return summary
    try:
        rows = plan(data)
    except Exception as exc:  # noqa: BLE001
        summary["error"] = f"{type(exc).__name__}: {exc}"
        return summary
    # setup's pass already asked (consented): it writes with yes. An attended
    # sync has asked nothing, so the adapter asks, as harness install does.
    present = bool(consented or attended)
    yes = not (attended and not consented)
    for row in rows:
        if row["action"] == "none" or (only and row["name"] not in only):
            continue
        res = dict(row, ok=True, changes=[], warnings=[])
        if dry_run:
            # What would change, without writing. plan computes
            # an install with the default selection: for a bound harness that is
            # what a refresh re-applies unless the binding was narrowed.
            try:
                pl = adapters.get(row["name"]).plan(make_opts(yes=yes, auto=True, consented=present,
                                                              attended=present)) or {}
                res.update(changes=list(pl.get("changes") or []), warnings=list(pl.get("warnings") or []),
                           skipped=list(pl.get("skipped") or []))  # as the real run prints
            except Exception as exc:  # noqa: BLE001 — a preview never fails the run
                res["warnings"] = [f"cannot preview: {type(exc).__name__}: {exc}"]
        else:
            try:
                adapter = adapters.get(row["name"])
                # consented comes from setup at a terminal, attended from harness sync at
                # one; the guard needs both.
                opts = make_opts(yes=yes, auto=True, consented=present, attended=present)
                out = adapter.install(opts) if row["action"] == "install" else adapter.refresh(opts)
                out = out or {}
                res.update(ok=bool(out.get("ok", True)), changes=list(out.get("changes") or []),
                           warnings=list(out.get("warnings") or []), skipped=list(out.get("skipped") or []))
            except Exception as exc:  # noqa: BLE001 — one harness never blocks the rest
                res.update(ok=False, error=f"{type(exc).__name__}: {exc}")
        summary["results"].append(res)
    if not dry_run:
        state = summary
        if only:
            # A subset run refreshes only its own harnesses' rows: doctor and
            # status read the other harnesses' last outcome from this file,
            # so merge by name as note_result does.
            ran = {r.get("name") for r in summary["results"]}
            kept = [r for r in last_sync().get("results") or []
                    if isinstance(r, dict) and r.get("name") not in ran]
            state = dict(summary, results=kept + summary["results"])
        try:
            fsutil.atomic_write_json(state_file(), state, own=True)
        except (OSError, fsutil.UnsafePath):
            pass
    return summary


def tick(*, force: bool = False) -> dict:
    """The daemon's entry point: sync at most every INTERVAL_S. Never raises."""
    try:
        if not enabled():
            return {"skipped": "auto-bind is off"}
        last = last_sync()
        if not force and last.get("at"):
            try:
                age = time.time() - calendar.timegm(time.strptime(last["at"], "%Y-%m-%dT%H:%M:%SZ"))
            except (TypeError, ValueError, OverflowError):
                age = INTERVAL_S
            if 0 <= age < INTERVAL_S:
                return {"skipped": "recent", "last": last.get("at")}
        return sync()
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


def doctor_rows() -> list:
    """Rows for the doctor's harness section."""
    rows = []
    data = _load()
    on = enabled(data)
    ok_src, why = _checkout_ok(data)
    # A check that raised says nothing about acceptance: setup cannot fix it,
    # so the rows name the error, not "never accepted".
    check_broke = not ok_src and why.startswith(CHECK_FAILED)
    remedy = ("fix the error above, then `neptune-memory harness sync` (`harness install NAME` is not "
              "gated)" if check_broke else
              "neptune-memory setup (from this checkout, then confirm), or bind from your main checkout")
    if env_disabled():
        rows.append(output.check("auto-bind", output.SKIP, f"off ({ENV_OFF} is set)", section="harness"))
    elif on and not ok_src:
        # The "auto-bind checkout" row below carries the warning and its remedy
        #: this one must not claim auto-bind works.
        rows.append(output.check("auto-bind", output.SKIP, "on, but paused for this checkout "
                                 "(see auto-bind checkout)", section="harness"))
    else:
        rows.append(output.check("auto-bind", output.OK if on else output.SKIP,
                                 "on: harnesses found later are bound automatically" if on
                                 else "off (neptune-memory harness auto on)", section="harness"))
    try:
        found = plan(data)
    except Exception as exc:  # noqa: BLE001
        return rows + [output.check("auto-bind plan", output.WARN, str(exc), section="harness")]
    for row in found:
        if row["action"] != "install":
            continue
        if not on:
            # Off is the user's choice: report it, offer no doctor --fix that
            # would bind it anyway.
            rows.append(output.check(f"{row['name']} binding", output.SKIP,
                                     "found, not bound (auto-bind is off)",
                                     f"neptune-memory harness install {row['name']}",
                                     section=f"harness:{row['name']}", harness=row["name"]))
        elif ok_src:
            rows.append(output.check(f"{row['name']} binding", output.WARN, "found but not bound",
                                     "neptune-memory harness sync", section=f"harness:{row['name']}",
                                     harness=row["name"], fix="autobind"))
        else:
            # `harness sync` (and so doctor --fix) refuses this checkout: point
            # at the step that can bind it instead.
            rows.append(output.check(f"{row['name']} binding", output.WARN,
                                     "found but not bound (the acceptance check failed)" if check_broke
                                     else "found but not bound (this checkout was never accepted)",
                                     remedy, section=f"harness:{row['name']}", harness=row["name"]))
    if on and not ok_src:
        rows.append(output.check("auto-bind checkout", output.WARN, f"paused: {why}",
                                 remedy if check_broke else
                                 "neptune-memory setup (from this checkout, then confirm)", section="harness"))
    last = last_sync()
    for res in last.get("results", []):
        if not res.get("ok"):
            rows.append(output.check(f"{res.get('name')} auto-bind", output.WARN,
                                     res.get("error") or "last sync failed",
                                     f"neptune-memory harness install {res.get('name')}",
                                     section=f"harness:{res.get('name')}", harness=res.get("name")))
            continue
        # An unattended bind that skipped a file (an unconfirmed symlinked
        # config, an unwritable file) is not healthy: the skip reason only
        # reached the daemon log.
        open_skips = [sk for sk in res.get("skipped") or []
                      if isinstance(sk, dict) and not _confirmed_since(res.get("name", ""), sk, data)]
        if open_skips:
            first = open_skips[0]
            more = f" (+{len(open_skips) - 1} more)" if len(open_skips) > 1 else ""
            when = res.get("at") or last.get("at", "?")
            rows.append(output.check(f"{res.get('name')} auto-bind", output.WARN,
                                     f"the last bind ({when}) skipped {first.get('file', '')}{more}: "
                                     f"{first.get('reason', '')}",
                                     f"neptune-memory harness install {res.get('name')} (at a terminal)",
                                     section=f"harness:{res.get('name')}", harness=res.get("name")))
    return rows


def _confirmed_since(name: str, skip: dict, data: dict) -> bool:
    """Was *skip*'s symlinked file confirmed after that sync (now recorded at
    its current target)? Then doctor need not repeat the old skip."""
    f = str(skip.get("file") or "")
    if not f or not os.path.islink(f):
        return False
    rec = (data.get("harnesses") or {}).get(name) or {}
    maps = [rec.get("symlinks")] + [t.get("symlinks") for t in (rec.get("targets") or {}).values()
                                    if isinstance(t, dict)]
    real = os.path.realpath(f)
    return any(isinstance(m, dict) and m.get(f) == real for m in maps)


# ---------------------------------------------------------------------- CLI


def cmd_sync(args) -> int:
    # A person at a terminal is attended, as for harness install;
    # --json is for a program, which cannot answer a prompt, so it stays unattended.
    as_json = bool(getattr(args, "json", False))
    summary = sync(dry_run=args.dry_run, attended=output.attended() and not as_json)
    if getattr(args, "json", False):
        output.emit_json({"sync": summary})
        # A planning failure is an error, not an empty success.
        if summary.get("skipped") or summary.get("error"):
            return 1
        return 0 if all(r.get("ok") for r in summary["results"]) else 1
    if summary.get("error"):
        output.error(f"sync failed: {summary['error']}")
        return 1
    if summary.get("skipped"):
        output.error(f"not binding: {summary['skipped']}")
        return 1
    if not summary["results"]:
        print("nothing to bind: every harness found is bound or ignored")
    for res in summary["results"]:
        verb = {"install": "bind", "refresh": "refresh"}[res["action"]]
        status = output.OK if res.get("ok") else output.ERROR
        changes = res.get("changes") or []
        if res.get("error"):
            detail = res["error"]
        elif not args.dry_run:
            detail = f"{len(changes)} change(s)"
        else:
            detail = f"would change {len(changes)} file(s)" if changes else "nothing would change"
        print(f"  {output.glyph(status)} {verb} {res['name']}: {detail}")
        for sk in res.get("skipped") or []:  # never silent
            print(f"      {output.glyph(output.WARN)} skip {sk.get('file', '')} — {sk.get('reason', '')}")
        if not args.dry_run:
            # The agent we create and the global setting we change are printed
            # here as in setup.
            from .harness import notable_changes

            for line in notable_changes(res["name"], changes):
                print(f"      {line}")
            for w in res.get("warnings") or []:
                print(f"      {output.glyph(output.WARN)} {w}")
        if args.dry_run:
            for c in changes:
                print(f"      {c.get('action', ''):<8} {c.get('file', '')}"
                      + (f" — {c['detail']}" if c.get("detail") else ""))
            for w in res.get("warnings") or []:
                print(f"      {output.glyph(output.WARN)} {w}")
    if not enabled():
        print("note: auto-bind is off — only this run bound harnesses (neptune-memory harness auto on)")
    return 0 if all(r.get("ok") for r in summary["results"]) else 1


def cmd_auto(args) -> int:
    if args.state:
        set_auto(args.state == "on")
    on = enabled()
    print(f"auto-bind is {'on' if on else 'off'}"
          + (f" ({ENV_OFF} is set)" if env_disabled() else ""))
    return 0


def cmd_ignore(args) -> int:
    registry.set_harness_optout(args.name, args.ignore)
    if not args.ignore:
        print(f"{args.name}: auto-bind may bind it again")
    elif args.name in _load().get("harnesses", {}):
        # Ignoring is not uninstalling: the binding stays and keeps working.
        print(f"{args.name}: ignored — auto-bind will not bind it; it is still bound: "
              f"neptune-memory harness uninstall {args.name} turns it off")
    else:
        print(f"{args.name}: ignored — auto-bind will not bind it")
    return 0


def attach(sub) -> None:
    """Add ``sync|auto|ignore|unignore`` under the ``harness`` command."""
    hp = sub.choices.get("harness")
    if hp is None:
        return
    hsub = next((a for a in hp._actions if isinstance(a, argparse._SubParsersAction)), None)
    if hsub is None or "sync" in hsub.choices:
        return
    p = hsub.add_parser("sync", help="bind every harness found here; refresh bound ones")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_sync)
    p = hsub.add_parser("auto", help="show or set automatic binding of harnesses found later")
    p.add_argument("state", nargs="?", choices=("on", "off"))
    p.set_defaults(func=cmd_auto)
    for verb, flag in (("ignore", True), ("unignore", False)):
        p = hsub.add_parser(verb, help=("never auto-bind NAME" if flag else "let auto-bind bind NAME again"))
        p.add_argument("name")
        p.set_defaults(func=cmd_ignore, ignore=flag)
