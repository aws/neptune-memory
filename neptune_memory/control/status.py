# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``neptune-memory status`` (one fast screen) and ``neptune-memory logs``.

``status`` reads only local state — no network, no subprocess beyond ``git``
for the version — so it stays fast enough to run on every prompt.
``logs`` tails the right file for each component; ``-f`` follows by polling.

@module neptune_memory.control.status
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from . import fsutil, output, paths, registry

EX_OK, EX_FAIL = 0, 1
LOG_KINDS = ("launch", "daemon", "supervisor", "index", "telemetry", "hooks")


# ------------------------------------------------- is memory on here?


def acting_harnesses(data: dict | None = None) -> list:
    """Harnesses that will act on a bound directory.

    A control-center record with at least one target (kiro-cli, claude-code),
    a tmux record, or kiro-cli agents wired by legacy bin/setup (they read the
    scope-id file themselves). Never raises.
    """
    if data is None:
        try:
            data = registry.load()
        except registry.RegistryError:
            data = registry._empty()  # noqa: SLF001 — degrade, don't fail
    recs = data.get("harnesses") or {}
    names = [n for n in ("kiro-cli", "claude-code")
             if isinstance(recs.get(n), dict) and recs[n].get("targets")]
    if isinstance(recs.get("tmux"), dict):
        names.append("tmux")
    if "kiro-cli" not in names:
        try:
            from . import adapters

            scans = (adapters.get("kiro-cli").status() or {}).get("targets") or {}
            if any((s.get("counts") or {}).get("bound-by-bin-setup") for s in scans.values()
                   if isinstance(s, dict)):
                names.insert(0, "kiro-cli")
        except Exception:  # noqa: BLE001 — a broken adapter just doesn't count
            pass
    return names


def memory_here(directory: str, data: dict | None = None) -> dict:
    """``scope show``, ``status`` and doctor's "this directory" share this.

    ON only when the directory is bound AND some harness will use the binding.
    ``via`` is the bound directory when it is not the one asked about (a
    binding may cover subdirectories).
    """
    b = registry.binding_for(directory, data)
    acting = acting_harnesses(data) if b.bound else []
    asked = registry._dir_key(directory)  # noqa: SLF001 — the key binding_for used
    return {"binding": b, "on": bool(b.bound and acting), "harnesses": acting,
            "via": b.directory if b.directory != asked else "", "asked": asked,
            "remedy": off_remedy(data)}


def off_remedy(data: dict | None = None) -> str:
    """What turns memory on when the directory is bound but no harness is:
    ``setup`` binds them — unless the user opted them out, and then setup
    binds nothing until they are re-enabled."""
    try:
        reg = data if data is not None else registry.load()
    except registry.RegistryError:
        reg = {}
    out = registry.harness_optouts(reg) if isinstance(reg, dict) and "settings" in reg else []
    if out:
        return (f"{', '.join(out)} opted out: neptune-memory harness unignore NAME && "
                "neptune-memory harness auto on, then neptune-memory harness sync")
    return "neptune-memory setup binds your harnesses"


def memory_text(m: dict) -> str:
    """One line: ``<dir>: …`` saying whether memory is on and why."""
    b = m["binding"]
    where = m["asked"] if m["via"] else b.directory
    via = f" (via {m['via']})" if m["via"] else ""
    if b.bound and m["on"]:
        return (f"{where}: bound to {b.scope} on graph {b.graph}{via} — memory is ON here "
                f"({', '.join(m['harnesses'])})")
    if b.bound:
        return (f"{where}: bound to {b.scope} on graph {b.graph}{via}, but no harness is bound — "
                f"memory is OFF ({m.get('remedy') or off_remedy()})")
    return f"{where}: " + {
        "unbound": "unbound — memory is OFF here (nothing is captured or injected); "
                   "bind it with `neptune-memory scope bind S-…`",
        "untrusted": f"has a scope-id file ({b.scope}) that was never trusted — memory is OFF; "
                     + (f"run `neptune-memory scope trust {b.directory}` if you wrote it" if m["via"]
                        else "run `neptune-memory scope trust` if you wrote it"),
        "changed": "its scope-id file no longer matches the recorded binding — memory is OFF; "
                   "re-run `neptune-memory scope bind`",
    }.get(b.state, f"{b.state} — memory is OFF") + via


# -------------------------------------------------------------------- status


def _graph_view(cwd: str) -> dict:
    """What a harness launch here would use, and whether the env would differ."""
    launch = registry.resolve(cwd=cwd, harness="status")
    env_view = registry.resolve(cwd=cwd, harness="")
    view = {"alias": launch.alias, "graph_id": launch.entry.get("graph_id", ""), "source": launch.source,
            "ok": launch.ok, "detail": launch.describe(), "env_differs": False}
    if (env_view.alias, env_view.entry.get("graph_id", "")) != (view["alias"], view["graph_id"]):
        view["env_differs"] = True
        view["env_view"] = {"alias": env_view.alias, "graph_id": env_view.entry.get("graph_id", ""),
                            "source": env_view.source, "detail": env_view.describe()}
    return view


def _daemon_snapshot() -> dict:
    from . import fsutil

    p = paths.state_dir() / "status.json"
    out = {"path": str(p), "running": False, "age_s": None}
    try:
        age = max(0.0, time.time() - p.stat().st_mtime)
    except OSError:
        out["detail"] = "daemon not running (no status snapshot)"
        return out
    out["age_s"] = round(age, 1)
    doc, err = fsutil.read_json(p, own=True)
    if err or not isinstance(doc, dict):
        out["detail"] = f"snapshot unreadable: {err or 'not an object'}"
        return out
    # Same threshold as the daemon's own doctor row: a long job (an upload, a
    # fetch) can hold the next tick for minutes.
    try:
        from .daemon import SNAPSHOT_STALE_S
    except ImportError:
        SNAPSHOT_STALE_S = 300
    out["running"] = age < SNAPSHOT_STALE_S
    out["detail"] = (f"snapshot {age:.0f}s old" if out["running"]
                     else f"daemon not running (last snapshot {age:.0f}s old)")
    out["snapshot"] = {k: doc.get(k) for k in ("pid", "ticked_at", "jobs") if k in doc}
    return out


def _harnesses() -> dict:
    from . import adapters

    out = {}
    for name in adapters.names():
        try:
            st = adapters.get(name).status()
            out[name] = st if isinstance(st, dict) else {"summary": str(st)}
        except Exception as exc:  # noqa: BLE001 — status never fails on one adapter
            out[name] = {"bound": False, "error": f"{type(exc).__name__}: {exc}"}
    return out


def _auto_bind() -> dict:
    try:
        from . import autobind

        last = autobind.last_sync()
        return {"enabled": autobind.enabled(), "last_sync": last.get("at"),
                "results": [{"name": r.get("name"), "action": r.get("action"), "ok": bool(r.get("ok"))}
                            for r in last.get("results", []) if isinstance(r, dict)]}
    except Exception as exc:  # noqa: BLE001 — status never fails on one section
        return {"enabled": None, "error": f"{type(exc).__name__}: {exc}"}


def collect_status(cwd: str | None = None) -> dict:
    """The status document (``--json`` payload minus the schema)."""
    cwd = cwd or os.getcwd()
    doc: dict = {}
    try:
        from .cli import _version_info

        doc["version"] = _version_info()
    except Exception as exc:  # noqa: BLE001
        doc["version"] = {"error": str(exc)}
    try:
        data = registry.load()
        reg_err = ""
    except registry.RegistryError as exc:
        data, reg_err = registry._empty(), str(exc)  # noqa: SLF001 — degrade, don't fail
    doc["registry_error"] = reg_err
    doc["current_graph"] = data.get("current_graph", "")
    # The graph and binding sections degrade like every other section
    #: an error string here, never an exception out of status.
    # The error shapes keep the keys cmd_status prints.
    try:
        doc["graph"] = _graph_view(cwd)
    except Exception as exc:  # noqa: BLE001 — degrade, don't fail
        err = f"{type(exc).__name__}: {exc}"
        doc["graph"] = {"alias": "", "graph_id": "", "source": "", "ok": False,
                        "detail": f"unavailable ({err})", "env_differs": False, "error": err}
    try:
        m = memory_here(cwd, data if not reg_err else None)
        b = m["binding"]
        doc["binding"] = {"directory": b.directory, "state": b.state, "scope": b.scope, "graph": b.graph,
                          "memory": "on" if m["on"] else "off", "harnesses": m["harnesses"], "via": m["via"],
                          "remedy": m["remedy"]}
    except Exception as exc:  # noqa: BLE001 — degrade, don't fail
        err = f"{type(exc).__name__}: {exc}"
        doc["binding"] = {"directory": cwd, "state": f"unknown ({err})", "scope": "", "graph": "",
                          "memory": "off", "harnesses": [], "via": "", "remedy": "", "error": err}
    doc["daemon"] = _daemon_snapshot()
    sups = []
    try:
        from . import services

        for alias, entry in sorted(data["graphs"].items()):
            if isinstance(entry, dict) and entry.get("supervisor", True):
                st = services.supervisor_status(alias, scan_foreign=False)
                sups.append({k: st.get(k) for k in ("alias", "graph_id", "running", "pid", "wedged",
                                                     "pending", "active_workers", "heartbeat_age_s",
                                                     "stopped_by_user", "partition", "error")})
    except Exception as exc:  # noqa: BLE001
        sups.append({"error": f"{type(exc).__name__}: {exc}"})
    doc["supervisors"] = sups
    doc["harnesses"] = _harnesses()
    doc["auto_bind"] = _auto_bind()
    stored = data.get("settings", {}).get("update")
    stored = stored if isinstance(stored, dict) else {}
    doc["update"] = {"policy": {**stored, "policy": _effective_update_policy(data)},
                     "last": (data.get("services", {}).get("update") or {})}
    return doc


def _effective_update_policy(data: dict) -> str:
    """The policy the updater acts on: the env opt-out forces
    ``off`` and an unknown value reads as ``check``. Uses ``update`` when this
    build has it, else the same rule."""
    try:
        from . import update
    except ImportError:
        if paths.opted_out("NEPTUNE_MEMORY_NO_AUTO_UPDATE"):
            return "off"
        stored = data.get("settings", {}).get("update")
        pol = stored.get("policy") if isinstance(stored, dict) else None
        return pol if pol in ("off", "check", "apply") else "check"
    return update.effective_policy(data)


def cmd_status(args) -> int:
    doc = collect_status()
    if args.json:
        output.emit_json(doc)
        return EX_OK
    v = doc["version"]
    print(f"neptune-memory {v.get('package') or '?'}"
          + (f" ({v.get('git_branch')} {v.get('git_sha')})" if v.get("git_sha") else ""))
    if doc["registry_error"]:
        print(f"  ! control registry: {doc['registry_error']}")
    g = doc["graph"]
    print(f"graph:    {g['detail']}")
    if g.get("env_differs"):
        print(f"          (your shell env would resolve {g['env_view']['detail']} — harness launches ignore it)")
    b = doc["binding"]
    via = f" (via {b['via']})" if b.get("via") else ""
    if b["memory"] == "on":
        print(f"here:     memory ON ({', '.join(b['harnesses'])}) — {b['scope']} on {b['graph']}{via}")
    elif b["state"] == "bound":
        print(f"here:     memory OFF — bound to {b['scope']} on {b['graph']}{via}, but no harness is bound "
              f"({b.get('remedy') or 'neptune-memory setup binds your harnesses'})")
    else:
        print(f"here:     memory OFF — {b['state']}{via}")
    print(f"daemon:   {doc['daemon'].get('detail', '')}")
    for s in doc["supervisors"]:
        if s.get("error"):
            print(f"supervisor {s.get('alias', '?')}: {s['error']}")
            continue
        state = ("wedged" if s["wedged"] else "running") if s["running"] else (
            "stopped by you" if s["stopped_by_user"] else "not running")
        print(f"supervisor {s['alias']}: {state} — {s['pending']} pending, {s['active_workers']} active")
    for name, st in doc["harnesses"].items():
        text = st.get("error") or st.get("summary") or ("bound" if st.get("bound") else "not bound")
        print(f"harness {name}: {text}")
    ab = doc.get("auto_bind") or {}
    if ab.get("error"):
        print(f"auto-bind: {ab['error']}")
    else:
        bound = sum(1 for r in ab.get("results", []) if r.get("ok"))
        print(f"auto-bind: {'on' if ab.get('enabled') else 'off'}"
              + (f" (last sync {ab['last_sync']}, {bound} ok)" if ab.get("last_sync") else " (never synced)"))
    pol = doc["update"]["policy"]
    last = doc["update"]["last"]
    if pol or last:
        print(f"update:   policy {pol.get('policy', 'check') if isinstance(pol, dict) else pol}"
              + (f", last check {last.get('checked_at')}" if isinstance(last, dict) and last.get("checked_at") else ""))
    if isinstance(last, dict) and last.get("result") == "applied" and last.get("stale"):
        # Optional like the other ``update`` imports here: a record written
        # by an earlier build can outlive the module, and status degrades
        # instead of failing.
        try:
            from . import update as _update
        except ImportError:
            _update = None
        if _update is not None:
            still = _update._still_stale(last["stale"])
            if still:
                print(f"          {_update.stale_note(still)}")
    return EX_OK


# ---------------------------------------------------------------------- logs


def _mac_logs() -> Path:
    return paths.home() / "Library" / "Logs" / "neptune-memory"


def _supervisor_partition_name(graph: str) -> str:
    from . import services

    res = registry.resolve(flag_alias=graph, harness="") if graph else registry.resolve(harness="")
    if not res.ok:
        return ""
    try:
        return services.partition(res.entry).name
    except ValueError:
        return ""


def _filter_supervisor(lines: list, part: str) -> list:
    if not part:
        return lines
    out = []
    for ln in lines:
        try:
            pf = json.loads(ln).get("partition")
        except (ValueError, AttributeError):
            pf = None
        if not pf or pf == part:
            out.append(ln)
    return out


def _is_hook_line(ln: str) -> bool:
    _ts, _, rest = ln.partition(" ")
    return rest.startswith("hook")


def log_sources(kind: str, graph: str = "") -> list:
    """``[(label, path, line_filter)]`` for one log kind; a ``None`` path
    carries a hint instead (e.g. journalctl)."""
    from . import services

    ld = paths.log_dir()
    if kind == "launch":
        return [("launch", ld / "launch.log", None)]
    if kind == "hooks":
        return [("hooks", ld / "launch.log", lambda lines: [ln for ln in lines if _is_hook_line(ln)])]
    if kind == "daemon":
        return [("daemon", ld / "daemon.log", None), ("daemon (launchd)", _mac_logs() / "control.log", None)]
    if kind == "supervisor":
        part = _supervisor_partition_name(graph)
        srcs = [("supervisor events", services.supervisor_log_path(),
                 lambda lines, _p=part: _filter_supervisor(lines, _p))]
        if part:
            srcs.append(("supervisor launch", paths.dispatch_base() / part / "launch.log", None))
        return srcs
    if kind == "index":
        srcs = [("index", _mac_logs() / "episode-index.log", None),
                ("index (no unit)", ld / "episode-index.log", None)]
        if sys.platform != "darwin":
            srcs.append((f"index: journalctl --user -u {services.INDEX_UNIT} -n 50", None, None))
        return srcs
    if kind == "telemetry":
        root = paths.checkout_root()
        if root is None:
            # Not a hint for a log elsewhere: there is no log to locate. Say
            # why instead of a bare header.
            return [("telemetry: no checkout found (non-editable install); the "
                     "telemetry upload log lives in the checkout root", None, None)]
        return [("telemetry", root / "telemetry-upload.log", None)]
    raise ValueError(kind)


_LOGS_TAIL_BYTES = 1024 * 1024


def _log_roots() -> list:
    """The known log roots. A root itself may be a symlink (a relocated data
    dir stays supported); nothing BELOW a root is ever followed."""
    from . import services

    roots = [paths.log_dir(), _mac_logs(), paths.dispatch_base(),
             services.supervisor_log_path().parent]
    root = paths.checkout_root()
    if root is not None:
        roots.append(root)
    return roots


def _split_root(path: Path):
    """``(root, relative parts)`` for the longest known root *path* lies under
    (lexically: every log path is built by joining onto a root), else None."""
    best = None
    for root in _log_roots():
        try:
            rel = Path(path).relative_to(root)
        except ValueError:
            continue
        if rel.parts and (best is None or len(root.parts) > len(best[0].parts)):
            best = (Path(root), rel.parts)
    return best


def _open_log(path: Path):
    """Open a log for reading (binary file object) without following any
    symlink between its known root and the leaf.

    The root is opened normally (it may be a relocated, symlinked dir); each
    component below it with ``O_NOFOLLOW|O_DIRECTORY`` relative to its parent's
    descriptor, and the leaf with ``O_NOFOLLOW|O_NONBLOCK`` (a planted FIFO
    fails instead of hanging) and must be a regular file. A path under no known
    root falls back to the leaf-only guard. Raises OSError.
    """
    split = _split_root(path)
    if split is None:
        return fsutil.open_regular_readonly(path)
    return fsutil.open_regular_below(split[0], path)


def _log_size(path: Path):
    """The log's size through the same no-follow open, or None."""
    try:
        with _open_log(path) as fh:
            return os.fstat(fh.fileno()).st_size
    except OSError:
        return None


def _tail(path: Path, n: int, flt) -> list:
    # Same tail as services.read_tail, but through _open_log so no symlinked
    # component below the log root is followed.
    try:
        with _open_log(path) as fh:
            size = os.fstat(fh.fileno()).st_size
            if size > _LOGS_TAIL_BYTES:
                fh.seek(size - _LOGS_TAIL_BYTES)
                fh.readline()
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        lines = []
    if flt:
        lines = flt(lines)
    return lines[-n:] if n > 0 else lines


def cmd_logs(args) -> int:
    kind = args.kind or "launch"
    n = max(0, int(args.lines))
    srcs = log_sources(kind, getattr(args, "graph", "") or "")
    found = False
    for label, path, flt in srcs:
        if path is None:
            print(f"== {label}")
            continue
        if _log_size(Path(path)) is None:
            # Missing, or reached through a planted link (leaf or a component
            # below the log root): no log of ours, "no log yet" below.
            continue
        found = True
        print(f"== {label}: {path}")
        for ln in _tail(Path(path), n, flt):
            print(ln)
    if not found:
        looked = [str(p) for _l, p, _f in srcs if p is not None]
        # Only name where we looked when there was somewhere to look; the hint
        # lines above already say why when there was not.
        print(f"no {kind} log yet" + (f" (looked in: {', '.join(looked)})" if looked else ""))
    if not args.follow:
        return EX_OK
    files = [(Path(p), flt) for _l, p, flt in srcs if p is not None]
    pos = {}
    for p, _f in files:
        pos[p] = _log_size(p) or 0
    try:
        while True:
            time.sleep(1.0)
            for p, flt in files:
                _follow_step(p, flt, pos)
    except KeyboardInterrupt:
        return EX_OK


def _follow_step(p: Path, flt, pos: dict) -> None:
    """Print what was appended to *p* since ``pos[p]`` and advance it by the
    bytes actually read, so a line written between the size check and the
    read is printed once, not again on the next poll."""
    try:
        # Never a planted link (any component below the log root) or FIFO.
        with _open_log(p) as fh:
            size = os.fstat(fh.fileno()).st_size
            if size < pos.get(p, 0):  # rotated
                pos[p] = 0
            if size == pos.get(p, 0):
                return
            fh.seek(pos.get(p, 0))
            chunk = fh.read()
    except OSError:
        return
    pos[p] = pos.get(p, 0) + len(chunk)
    lines = chunk.decode("utf-8", "replace").splitlines()
    for ln in (flt(lines) if flt else lines):
        print(ln, flush=True)


def register(sub, mcp_sub) -> None:
    del mcp_sub
    p = sub.add_parser("status", help="one-screen view: graph, memory here, daemon, supervisors, harnesses",
                       description="One screen: the current graph, whether memory is on in this directory, "
                                   "and the state of the daemon, supervisors and harness bindings.")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=cmd_status)

    lg = sub.add_parser("logs", help="tail a component's log (launch, daemon, supervisor, index, telemetry, hooks)")
    lg.add_argument("kind", nargs="?", choices=LOG_KINDS, default="launch")
    lg.add_argument("-n", "--lines", type=int, default=50, help="lines to show (default 50)")
    lg.add_argument("-f", "--follow", action="store_true", help="keep printing new lines")
    lg.add_argument("--graph", default="", help="supervisor log: graph alias (default: the current graph)")
    lg.set_defaults(func=cmd_logs)
