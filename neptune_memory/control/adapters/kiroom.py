# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""KiRoom harness adapter: the bare-name launchers the KiRoom plugin execs.

The NeptuneMemory KiRoom plugin owns its own wiring (room bindings, capture at
turn end, context injection, session MCP contribution) and calls the package
only through three bare-name launchers on ``PATH``: ``neptune-memory-mcp``,
``neptune-memory-context`` and ``neptune-memory-capture``. So binding KiRoom
means: those launchers exist and resolve into THIS checkout
(``bin/install-launchers``), and the plugin is installed and enabled in
KiRoom — which is a KiRoom UI step this adapter prints rather than performs.

Uninstall never removes the launchers: ``~/.local/bin/neptune-memory-*`` is
shared with bin/setup, the KiroCrew app's hooks and any shell use, and other
hosts break the moment they vanish. It prints the KiRoom steps instead.

@module neptune_memory.control.adapters.kiroom
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from .. import fsutil, output, paths
from . import base

NAME = "kiroom"
SECTION = f"harness:{NAME}"

#: What the plugin manifest execs (``permissions.process.exec``).
LAUNCHERS = ("neptune-memory-mcp", "neptune-memory-context", "neptune-memory-capture")

PLUGIN_ID = "neptune-memory"

ENABLE_STEPS = (
    "open KiRoom → Settings → Plugins (marketplace) and install the NeptuneMemory plugin",
    "enable it, then pick a memory scope from the room panel's NeptuneMemory picker",
)
DISABLE_STEPS = (
    "open KiRoom → Settings → Plugins and disable (or uninstall) the NeptuneMemory plugin",
    "the neptune-memory-* launchers stay: bin/setup, KiroCrew and shells share them",
)

_RUN_TIMEOUT_S = 120


def _run(argv: list, timeout: float = _RUN_TIMEOUT_S) -> subprocess.CompletedProcess:
    """The one place this adapter starts a process (tests monkeypatch it)."""
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout,  # noqa: S603 — argv list
                          check=False, stdin=subprocess.DEVNULL)


def kiroom_home() -> Path:
    return paths.home() / ".kiroom"


def plugin_manifest() -> Path | None:
    p = kiroom_home() / "plugins" / PLUGIN_ID / "manifest.json"
    return p if p.is_file() else None


def launcher_report() -> dict:
    """``{name: {"path", "resolves", "ours", "broken"}}`` for each launcher on ``PATH``.

    A broken link (its target is gone) is never ``ours``, even into this
    checkout: KiRoom could not run it."""
    root = paths.checkout_root()
    root_real = os.path.realpath(root) if root else ""
    out = {}
    local = paths.local_bin()
    for name in LAUNCHERS:
        # Where install-launchers puts it first: the doctor's own PATH is not
        # the PATH KiRoom spawns launchers with.
        candidate = local / name
        found = str(candidate) if os.path.lexists(candidate) else (shutil.which(name) or "")
        real = os.path.realpath(found) if found else ""
        broken = bool(found) and not os.path.exists(real)
        ours = bool(real and not broken and root_real
                    and (real == root_real or real.startswith(root_real + os.sep)))
        out[name] = {"path": found, "resolves": real, "ours": ours, "broken": broken}
    return out


class KiRoomAdapter:
    name = NAME

    def detect(self) -> dict:
        home = kiroom_home()
        if not home.is_dir():
            return {"installed": False, "version": "", "detail": f"{home} not found"}
        version = ""
        mf = plugin_manifest()
        if mf is not None:
            doc, _err = fsutil.read_json(mf)
            version = str(doc.get("version") or "") if isinstance(doc, dict) else ""
        return {"installed": True, "version": "", "plugin_version": version,
                "detail": str(home) + ("; NeptuneMemory plugin present" if mf else "; plugin not installed")}

    def status(self) -> dict:
        det = self.detect()
        rep = launcher_report()
        ours = [n for n, r in rep.items() if r["ours"]]
        mf = plugin_manifest()
        summary = (f"{len(ours)}/{len(LAUNCHERS)} launchers resolve into this checkout"
                   + ("; plugin present" if mf else "; plugin not found"))
        return {"bound": bool(det["installed"] and len(ours) == len(LAUNCHERS) and mf),
                "summary": summary if det["installed"] else "KiRoom not found (~/.kiroom)",
                "kiroom": det["installed"], "launchers": rep, "plugin_manifest": str(mf or "")}

    def doctor(self) -> list:
        det = self.detect()
        if not det["installed"]:
            return [output.check("kiroom", output.SKIP, "~/.kiroom not found", section=SECTION)]
        rows = []
        for name, r in launcher_report().items():
            if r["ours"]:
                rows.append(output.check(name, output.OK, r["resolves"], section=SECTION))
            elif r.get("broken"):
                rows.append(output.check(name, output.WARN, f"{r['path']} is a broken link (its target "
                                         f"{r['resolves']} is gone)",
                                         remedy="neptune-memory harness install kiroom", section=SECTION))
            elif r["path"]:
                rows.append(output.check(name, output.WARN, f"{r['path']} resolves to {r['resolves']}, not this checkout",
                                         remedy="neptune-memory harness install kiroom", section=SECTION))
            else:
                # WARN, as the install section reports the same launcher: a
                # missing bare-name launcher is a setup step, not a failure.
                rows.append(output.check(name, output.WARN, "not installed (not in ~/.local/bin or on PATH)",
                                         remedy="neptune-memory harness install kiroom", section=SECTION))
        mf = plugin_manifest()
        rows.append(output.check("plugin", output.OK if mf else output.WARN,
                                 str(mf) if mf else "NeptuneMemory plugin not found under ~/.kiroom/plugins",
                                 remedy="; ".join(ENABLE_STEPS), section=SECTION))
        return rows

    def plan(self, opts) -> dict:
        plan = {"changes": [], "skipped": [], "warnings": []}
        root = paths.checkout_root()
        script = root / "bin" / "install-launchers" if root else None
        if script is None or not script.is_file():
            plan["warnings"].append("this checkout has no bin/install-launchers")
            return plan
        py = paths.venv_python(root)
        if all(r["ours"] for r in launcher_report().values()):
            plan["skipped"].append({"file": str(paths.local_bin()), "reason": "launchers already point at this checkout"})
            return plan
        plan["changes"].append({"file": str(paths.local_bin()), "action": "link",
                                "detail": f"bin/install-launchers ({', '.join(LAUNCHERS)} → this checkout)",
                                # Never take over another checkout's links.
                                "argv": [str(py) if py else "python3", str(script), "--keep-foreign"]})
        return plan

    def install(self, opts) -> dict:
        base.require_graph(NAME, getattr(opts, "graph", "") or "")
        plan = self.plan(opts)
        if getattr(opts, "dry_run", False):
            base.print_plan(plan)
            if not plan["changes"] and plan["warnings"]:
                # The same failure the real run returns below (the `elif
                # plan["warnings"]` branch): a dry run reports it too.
                return {"ok": False, "dry_run": True, "error": "; ".join(plan["warnings"]), **plan,
                        "steps": list(ENABLE_STEPS)}
            return {"ok": True, "dry_run": True, **plan, "steps": list(ENABLE_STEPS)}
        if plan["changes"]:
            if not base.confirm(plan, yes=bool(getattr(opts, "yes", False)), what="install the launchers"):
                return {"ok": False, "cancelled": True, "error": "not confirmed", "changes": [], "skipped": [], "warnings": []}
            change = plan["changes"][0]
            # A hung or unstartable script must be a result, not a traceback:
            # the harness dispatcher only catches AdapterError (as tmux.install).
            try:
                proc = _run(change["argv"])
            except (OSError, subprocess.SubprocessError) as exc:
                why = (f"timed out after {exc.timeout:.0f}s — it may have partly run; "
                       "`neptune-memory harness status kiroom` shows what is installed"
                       if isinstance(exc, subprocess.TimeoutExpired)
                       else getattr(exc, "strerror", None) or str(exc) or type(exc).__name__)
                return {"ok": False, "error": f"bin/install-launchers did not run: {why}",
                        "changes": [], "skipped": [], "warnings": []}
            if proc.returncode != 0:
                tail = ((proc.stderr or proc.stdout or "").strip().splitlines() or [""])[-1][:300]
                return {"ok": False, "error": f"bin/install-launchers failed (exit {proc.returncode}): {tail}",
                        "changes": [], "skipped": [], "warnings": []}
            # The script runs with --keep-foreign, so it exits 0 while leaving
            # another checkout's launcher in place: re-check, and a launcher
            # that still resolves elsewhere is not an install.
            rep = launcher_report()
            broken = {n: r for n, r in rep.items() if r["path"] and r["broken"]}
            foreign = {n: r for n, r in rep.items() if r["path"] and not r["ours"] and not r["broken"]}
            if broken:
                # A dangling link, wherever it points, is broken, not another
                # checkout's launcher.
                where = ", ".join(f"{r['path']} → {r['resolves']}" for _n, r in sorted(broken.items()))
                return {"ok": False,
                        "error": (f"broken link(s) left where a launcher goes (the target is missing): {where} — remove "
                                  "them, then re-run `neptune-memory harness install kiroom`"),
                        "changes": [], "skipped": [], "warnings": []}
            if foreign:
                where = ", ".join(f"{n} → {r['resolves'] or r['path']}" for n, r in sorted(foreign.items()))
                return {"ok": False,
                        "error": (f"launcher(s) still resolve outside this checkout: {where} — bin/install-launchers "
                                  "keeps another checkout's links (--keep-foreign); remove or repoint them, then "
                                  "re-run `neptune-memory harness install kiroom`"),
                        "changes": [], "skipped": [], "warnings": []}
            missing = sorted(n for n, r in rep.items() if not r["path"])
            if missing:
                # Not created at all: neither broken, foreign nor ours, and
                # status would say bound: False.
                return {"ok": False,
                        "error": (f"launcher(s) missing after bin/install-launchers (not in {paths.local_bin()} "
                                  f"or on PATH): {', '.join(missing)} — re-run `neptune-memory harness install "
                                  "kiroom`, or run bin/install-launchers and check its output"),
                        "changes": [], "skipped": [], "warnings": []}
        elif plan["warnings"]:
            return {"ok": False, "error": "; ".join(plan["warnings"]), **plan}
        from .. import registry

        registry.record_harness(NAME, {"launchers": list(LAUNCHERS)})
        for step in ENABLE_STEPS:
            print(f"  next: {step}")
        return {"ok": True, "changes": [{k: v for k, v in c.items() if k != "argv"} for c in plan["changes"]],
                "skipped": plan["skipped"], "warnings": plan["warnings"], "backup": "", "steps": list(ENABLE_STEPS)}

    def uninstall(self, opts) -> dict:
        from .. import registry

        if not registry.harness_record(NAME):
            # Nothing recorded, nothing to remove - and no forget, which would
            # record an auto-bind opt-out for a harness the user never had,
            # as the kiro-cli and Claude Code adapters do.
            return {"ok": True, "changes": [], "skipped": [],
                    "warnings": [f"{NAME} is not bound — nothing to remove"], "steps": []}
        for step in DISABLE_STEPS:
            print(f"  manual: {step}")
        registry.forget_harness(NAME)
        return {"ok": True, "changes": [], "skipped": [], "warnings": [], "steps": list(DISABLE_STEPS)}

    def refresh(self, opts) -> dict:
        if getattr(opts, "repoint_only", False):
            return {"ok": True, "changes": [], "skipped": [], "warnings": []}
        return {"ok": True, "changes": [], "skipped": [], "warnings": [
            "KiRoom has nothing to refresh beyond the launchers — `harness install kiroom` re-links them"]}


ADAPTER = KiRoomAdapter()
