# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""KiroCrew harness adapter: the NeptuneMemory KiroCrew app, delegated to KiroCrew.

KiroCrew already owns everything harness-shaped for its sessions: the app
latches the ``neptune-memory`` MCP entry (via ``nm-kirocrew-mcp-shim``) onto
the agents it manages, registers its own capture hooks, and re-wires itself on
every gateway start. So this adapter never writes an agent config. It:

* installs / enables / uninstalls the app with KiroCrew's own CLI
  (``kirocrew app install <checkout>/integrations/kirocrew``), after
  confirmation, and refuses to replace an app installed from a different
  source unless ``--takeover``;
* reports the app's state, whether its source is THIS checkout, how many
  agents carry the shim, and whether the app's graph is the registry's current
  one;
* folds the app's own ``nmcore.doctor`` into ours (``app:`` rows) through
  :mod:`nmbridge` with ``control_center=False``, so the two doctors never recurse.

It NEVER restarts the KiroCrew gateway: the gateway hosts every chat session,
and a restart drops them all. Reloading app code is the app's own
"Update code" / "Re-wire" action, or a restart the user chooses to do.

@module neptune_memory.control.adapters.kirocrew
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from .. import fsutil, output, paths, registry
from . import base

NAME = "kirocrew"
APP_NAME = "neptune-memory"
SECTION = f"harness:{NAME}"

#: ``kirocrew --version`` prints ``kirocrew 0.9.0.4``.
_VERSION_RE = re.compile(r"kirocrew\s+([0-9][0-9A-Za-z.+-]{0,40})")

#: Agent configs larger than this are not scanned for the shim marker.
_MAX_AGENT_BYTES = 4 * 1024 * 1024

#: KiroCrew CLI calls are local and quick; a hung one must not hang setup.
_RUN_TIMEOUT_S = 120


def _run(argv: list, timeout: float = _RUN_TIMEOUT_S) -> subprocess.CompletedProcess:
    """The one place this adapter starts a process (tests monkeypatch it)."""
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout,  # noqa: S603 — argv list
                          check=False, stdin=subprocess.DEVNULL)


def _spawn_error(exc: BaseException) -> str:
    """Why a command did not run, for an error result."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return (f"timed out after {exc.timeout:.0f}s — it may have partly run; "
                "`neptune-memory harness status kirocrew` shows what is installed")
    return getattr(exc, "strerror", None) or str(exc) or type(exc).__name__


def _kirocrew_bin() -> str:
    return shutil.which("kirocrew") or ""


def _app_dir() -> Path | None:
    root = paths.checkout_root()
    if root is None:
        return None
    cand = root / "integrations" / "kirocrew"
    return cand if (cand / "app.json").is_file() else None


def _same_path(a: str, b) -> bool:
    if not a or b is None:
        return False
    try:
        return os.path.realpath(a) == os.path.realpath(str(b))
    except OSError:
        return False


def _source_is_this_checkout(source: str) -> bool:
    """KiroCrew records the directory it installed from; either the app dir or
    the checkout root counts as THIS checkout."""
    root = paths.checkout_root()
    return _same_path(source, _app_dir()) or _same_path(source, root)


def _shim_agents() -> list:
    """Agent configs in ``~/.kiro/agents`` that carry the KiroCrew MCP shim."""
    d = paths.home() / ".kiro" / "agents"
    out = []
    try:
        files = sorted(d.glob("*.json"))
    except OSError:
        return out
    for f in files:
        try:
            text, err = fsutil.read_text_file(f, limit=_MAX_AGENT_BYTES)
            if err or text is None:
                continue
            if base.KIROCREW_SHIM_MARKER in text:
                out.append(f.name)
        except OSError:
            continue
    return out


def _app_graph_id() -> str:
    from .. import importers

    doc, _err = fsutil.read_json(importers.kirocrew_data_dir() / "config.json")
    return str(doc.get("graph_id") or "") if isinstance(doc, dict) else ""


def _registry_graph_id() -> tuple:
    """``(alias, graph_id)`` of the registry's current graph, or ``("", "")``."""
    try:
        data = registry.load()
    except registry.RegistryError:
        return "", ""
    alias = data.get("current_graph") or ""
    # `or {}`: a present-but-null "graphs" is not absent.
    entry = (data.get("graphs") or {}).get(alias) or {}
    return alias, str(entry.get("graph_id") or "") if isinstance(entry, dict) else ""


class KiroCrewAdapter:
    name = NAME

    # ------------------------------------------------------------------ detect

    def detect(self) -> dict:
        kc = _kirocrew_bin()
        if not kc:
            return {"installed": False, "version": "", "detail": "kirocrew not on PATH"}
        version = ""
        try:
            proc = _run([kc, "--version"], timeout=15)
            m = _VERSION_RE.search((proc.stdout or "") + (proc.stderr or ""))
            version = m.group(1) if m else ""
        except (OSError, subprocess.SubprocessError):
            pass
        app = base.kirocrew_app_state()
        detail = kc
        if app["installed"]:
            detail += f"; app {'enabled' if app['enabled'] else 'disabled'}"
            detail += " from this checkout" if _source_is_this_checkout(app["source"]) else \
                f" from {app['source'] or 'an unknown source'}"
        return {"installed": True, "version": version, "detail": detail, "path": kc,
                "app": app, "app_source_is_this_checkout": _source_is_this_checkout(app["source"])}

    # ------------------------------------------------------------------ status

    def status(self) -> dict:
        app = base.kirocrew_app_state()
        mine = _source_is_this_checkout(app["source"])
        shim = _shim_agents()
        app_gid = _app_graph_id()
        alias, reg_gid = _registry_graph_id()
        mismatch = bool(app_gid and reg_gid and app_gid != reg_gid)
        if not app["installed"]:
            summary = "app not installed"
        else:
            summary = (f"app {'enabled' if app['enabled'] else 'disabled'}, "
                       f"source {'this checkout' if mine else (app['source'] or '?')}, "
                       f"shim on {len(shim)} agent(s)")
            if mismatch:
                summary += f"; app graph {app_gid} != registry graph {reg_gid} ({alias})"
        return {"bound": bool(app["installed"] and app["enabled"]), "summary": summary,
                "installed": app["installed"], "enabled": app["enabled"], "source": app["source"],
                "source_is_this_checkout": mine, "shim_agents": len(shim), "shim_agent_files": shim,
                "app_graph_id": app_gid, "registry_graph": alias, "registry_graph_id": reg_gid,
                "graph_mismatch": mismatch}

    # ------------------------------------------------------------------ doctor

    def doctor(self) -> list:
        rows = []
        app = base.kirocrew_app_state()
        if not _kirocrew_bin() and not app["installed"]:
            return [output.check("kirocrew", output.SKIP, "kirocrew not on PATH", section=SECTION)]
        if not app["installed"]:
            rows.append(output.check("app installed", output.SKIP, "the NeptuneMemory KiroCrew app is not installed",
                                     remedy="neptune-memory harness install kirocrew", section=SECTION))
            return rows
        rows.append(output.check(
            "app enabled", output.OK if app["enabled"] else output.WARN,
            "enabled" if app["enabled"] else "installed but disabled",
            remedy="kirocrew app enable neptune-memory", section=SECTION))
        if _source_is_this_checkout(app["source"]):
            rows.append(output.check("app source", output.OK, f"this checkout ({app['source']})", section=SECTION))
        else:
            rows.append(output.check(
                "app source", output.WARN, f"installed from {app['source'] or 'an unknown source'}, not this checkout",
                remedy="neptune-memory harness install kirocrew --takeover (or update that checkout instead)",
                section=SECTION))
        app_gid = _app_graph_id()
        alias, reg_gid = _registry_graph_id()
        if app_gid and reg_gid and app_gid != reg_gid:
            rows.append(output.check(
                "app graph", output.WARN, f"the app uses {app_gid}, the registry's current graph is {reg_gid} ({alias})",
                remedy="pick one graph in the app's Settings, or `neptune-memory graph use` the app's graph",
                section=SECTION))
        else:
            rows.append(output.check("app graph", output.OK, app_gid or "not configured in the app", section=SECTION))
        shim = _shim_agents()
        rows.append(output.check("shim agents", output.OK, f"{len(shim)} agent(s) carry {base.KIROCREW_SHIM_MARKER}",
                                 section=SECTION))
        rows.extend(self._app_doctor_rows())
        return rows

    def _app_doctor_rows(self) -> list:
        """``nmcore.doctor`` (the app's own Health checks), as ``app:`` rows."""
        from .. import nmbridge

        res = nmbridge.app_doctor()
        if not res.get("ok"):
            return [output.check("app:doctor", output.WARN, f"the app's doctor did not run: {res.get('error')}",
                                 section=SECTION)]
        doc = res.get("result") or {}
        rows = []
        for c in doc.get("checks") or []:
            if not isinstance(c, dict) or c.get("name") == "control_center":
                continue  # never fold our own doctor back into itself
            rows.append(output.check(f"app:{c.get('name', '?')}", output.OK if c.get("ok") else output.ERROR,
                                     str(c.get("detail") or ""), section=SECTION))
        return rows

    # ------------------------------------------------------------------ install

    def plan(self, opts) -> dict:
        plan = {"changes": [], "skipped": [], "warnings": []}
        kc = _kirocrew_bin()
        app_dir = _app_dir()
        if not kc:
            plan["warnings"].append("kirocrew is not on PATH — install Kiro Crew first")
            plan["blocked"] = True  # install cannot run: not a success
            return plan
        if app_dir is None:
            plan["warnings"].append("this checkout has no integrations/kirocrew app")
            plan["blocked"] = True
            return plan
        app = base.kirocrew_app_state()
        mine = _source_is_this_checkout(app["source"])
        if app["installed"] and not mine and not getattr(opts, "takeover", False):
            plan["refuse"] = (f"the NeptuneMemory app is installed from {app['source'] or 'another source'}; "
                              "pass --takeover to reinstall it from this checkout")
            return plan
        if not app["installed"] or not mine:
            plan["changes"].append({"file": "kirocrew app", "action": "install",
                                    "detail": f"kirocrew app install {app_dir}", "argv": [kc, "app", "install", str(app_dir)]})
        else:
            plan["skipped"].append({"file": "kirocrew app", "reason": "already installed from this checkout"})
        if not (app["installed"] and app["enabled"] and mine):
            plan["changes"].append({"file": "kirocrew app", "action": "enable",
                                    "detail": f"kirocrew app enable {APP_NAME}", "argv": [kc, "app", "enable", APP_NAME]})
        plan["warnings"].append("the running gateway is NOT restarted; the app wires itself on its next start "
                                "(or use Re-wire in the app)")
        return plan

    def install(self, opts) -> dict:
        base.require_graph(NAME, getattr(opts, "graph", "") or "")
        plan = self.plan(opts)
        if plan.get("refuse"):
            return {"ok": False, "error": plan["refuse"], "changes": [], "skipped": [], "warnings": plan["warnings"]}
        if getattr(opts, "dry_run", False):
            base.print_plan(plan)
            if plan.get("blocked"):
                # A dry run reports what the real run would: an install that
                # cannot run is not a success here either.
                return {"ok": False, "dry_run": True, "error": plan["warnings"][0], **plan}
            return {"ok": True, "dry_run": True, **plan}
        if plan.get("blocked"):
            # Nothing can be installed: the warning is the error, nothing is
            # recorded.
            return {"ok": False, "error": plan["warnings"][0], "changes": [], "skipped": plan["skipped"],
                    "warnings": plan["warnings"]}
        if not base.confirm(plan, yes=bool(getattr(opts, "yes", False)), what="install the KiroCrew app"):
            return {"ok": False, "cancelled": True, "error": "not confirmed", "changes": [], "skipped": plan["skipped"],
                    "warnings": plan["warnings"]}
        done = []
        for change in plan["changes"]:
            try:
                proc = _run(change["argv"])
            except (OSError, subprocess.SubprocessError) as exc:
                # A hung or missing kirocrew is a failed step, not a traceback
                #; what already ran stays recorded.
                self._record(done)
                return {"ok": False, "error": f"`{change['detail']}` did not run: {_spawn_error(exc)}",
                        "changes": done, "skipped": plan["skipped"], "warnings": plan["warnings"]}
            if proc.returncode != 0:
                tail = ((proc.stderr or proc.stdout or "").strip().splitlines() or [""])[-1][:300]
                self._record(done)
                return {"ok": False, "error": f"`{change['detail']}` failed (exit {proc.returncode}): {tail}",
                        "changes": done, "skipped": plan["skipped"], "warnings": plan["warnings"]}
            done.append({k: v for k, v in change.items() if k != "argv"})
        self._record(done)
        return {"ok": True, "changes": done, "skipped": plan["skipped"], "warnings": plan["warnings"], "backup": ""}

    def _record(self, done: list) -> None:
        if not done:
            return
        prev = registry.harness_record(NAME) or {}
        actions = {c["action"] for c in done}
        registry.record_harness(NAME, {
            "app_source": str(_app_dir() or ""),
            "installed_by_us": bool(prev.get("installed_by_us")) or "install" in actions,
            "enabled_by_us": bool(prev.get("enabled_by_us")) or "enable" in actions,
        })

    def uninstall(self, opts) -> dict:
        rec = registry.harness_record(NAME) or {}
        kc = _kirocrew_bin()
        app = base.kirocrew_app_state()
        if not app["installed"]:
            if rec:
                registry.forget_harness(NAME)
            return {"ok": True, "changes": [], "skipped": [{"file": "kirocrew app", "reason": "not installed"}],
                    "warnings": []}
        if not rec.get("installed_by_us") and not getattr(opts, "takeover", False):
            return {"ok": False, "changes": [], "skipped": [], "warnings": [],
                    "error": "the KiroCrew app was not installed by the control center — "
                             "uninstall it from Kiro Crew (or pass --takeover)"}
        if not kc:
            return {"ok": False, "error": "kirocrew is not on PATH", "changes": [], "skipped": [], "warnings": []}
        plan = {"changes": [{"file": "kirocrew app", "action": "remove",
                             "detail": f"kirocrew app uninstall {APP_NAME} (app data is preserved)"}],
                "skipped": [], "warnings": []}
        if not base.confirm(plan, yes=bool(getattr(opts, "yes", False)), what="uninstall the KiroCrew app"):
            return {"ok": False, "cancelled": True, "error": "not confirmed", "changes": [], "skipped": [], "warnings": []}
        try:
            proc = _run([kc, "app", "uninstall", APP_NAME])
        except (OSError, subprocess.SubprocessError) as exc:
            return {"ok": False, "error": f"kirocrew app uninstall did not run: {_spawn_error(exc)}",
                    "changes": [], "skipped": [], "warnings": []}
        if proc.returncode != 0:
            tail = ((proc.stderr or proc.stdout or "").strip().splitlines() or [""])[-1][:300]
            return {"ok": False, "error": f"kirocrew app uninstall failed (exit {proc.returncode}): {tail}",
                    "changes": [], "skipped": [], "warnings": []}
        registry.forget_harness(NAME)
        return {"ok": True, "changes": plan["changes"], "skipped": [], "warnings": []}

    def refresh(self, opts) -> dict:
        return {"ok": True, "changes": [], "skipped": [], "warnings": [
            "nothing to refresh here: the KiroCrew app re-wires itself on every gateway start — "
            "use Update code or Re-wire in the app's Maintenance page"]}


ADAPTER = KiroCrewAdapter()
