# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""tmux harness adapter: the tmux bell/fleet scripts (``bin/tmux/install``).

tmux is not a harness that runs turns; it is the window layer around kiro-cli
and Claude Code panes. Binding it means installing the bell system the hooks
drive (``~/.neptune-memory/bin/tmux-bell`` & co.). The hooks themselves come
from the kiro-cli / Claude Code adapters — a pane only rings when the agent
running in it is bound, which ``doctor`` says.

Install delegates to ``bin/tmux/install`` (idempotent, the script's own
contract) under the user's environment. Uninstall removes only what that
script demonstrably put there: a copied script whose bytes still equal the
checkout's source, a link that still points into this checkout, and the
``~/.tmux-setup.sh`` link to the installed setup script. ``workspace.json``
(user-edited) and the crontab entries are left alone and reported as manual
steps — rewriting a crontab is not something an uninstall does silently.

Checks never depend on ``tmux show-environment`` (a server may not be running,
and a pane's environment is not this process's).

@module neptune_memory.control.adapters.tmux
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from .. import fsutil, output, paths
from . import base

NAME = "tmux"
SECTION = f"harness:{NAME}"

_VERSION_RE = re.compile(r"tmux\s+(\S{1,32})")
#: ``SCRIPTS=( ... )`` in bin/tmux/install — the files it copies/links.
_SCRIPTS_RE = re.compile(r"^SCRIPTS=\((.*?)^\)", re.M | re.S)
_SCRIPT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")

_RUN_TIMEOUT_S = 300


def _run(argv: list, timeout: float = _RUN_TIMEOUT_S, env=None) -> subprocess.CompletedProcess:
    """The one place this adapter starts a process (tests monkeypatch it)."""
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout,  # noqa: S603 — argv list
                          check=False, env=env, stdin=subprocess.DEVNULL)


def _tmux_bin() -> str:
    return shutil.which("tmux") or ""


def _install_script() -> Path | None:
    root = paths.checkout_root()
    p = root / "bin" / "tmux" / "install" if root else None
    return p if p is not None and p.is_file() else None


def _bin_dir() -> Path:
    # bin/tmux/install's own CONFIG_DIR: $HOME/.neptune-memory (not the control dir).
    return paths.home() / ".neptune-memory" / "bin"


def _installed_scripts() -> list:
    """The script names bin/tmux/install installs (parsed from its SCRIPTS array)."""
    p = _install_script()
    if p is None:
        return []
    text, err = fsutil.read_text_file(p)
    if err or text is None:
        return []
    m = _SCRIPTS_RE.search(text)
    if not m:
        return []
    names = []
    for line in m.group(1).splitlines():
        line = line.split("#", 1)[0]
        names += [t for t in line.split() if _SCRIPT_NAME_RE.fullmatch(t)]
    return names


def _bound_harnesses() -> list:
    """Which of kiro-cli / claude-code report bound (best-effort; adapters may be absent)."""
    from . import get

    out = []
    for name in ("kiro-cli", "claude-code"):
        try:
            st = get(name).status()
        except Exception:  # noqa: BLE001 — another adapter's failure is not ours
            continue
        if isinstance(st, dict) and st.get("bound"):
            out.append(name)
    return out


def _with(opts, **overrides):
    """A copy of *opts* (namespace or dict) with *overrides* applied."""
    import argparse

    data = dict(opts) if isinstance(opts, dict) else dict(vars(opts)) if opts is not None else {}
    data.update(overrides)
    return argparse.Namespace(**data)


class TmuxAdapter:
    name = NAME

    def detect(self) -> dict:
        tm = _tmux_bin()
        if not tm:
            return {"installed": False, "version": "", "detail": "tmux not on PATH"}
        version = ""
        try:
            proc = _run([tm, "-V"], timeout=10)
            m = _VERSION_RE.search(proc.stdout or "")
            version = m.group(1) if m else ""
        except (OSError, subprocess.SubprocessError):
            pass
        return {"installed": True, "version": version, "detail": tm, "path": tm}

    def status(self) -> dict:
        det = self.detect()
        bell = _bin_dir() / "tmux-bell"
        bell_ok = bell.is_file() and os.access(bell, os.X_OK)
        bound = _bound_harnesses()
        in_tmux = bool(os.environ.get("TMUX"))
        summary = ("tmux " + (det["version"] or "?") if det["installed"] else "tmux not installed")
        summary += "; bell scripts installed" if bell_ok else "; bell scripts not installed"
        return {"bound": bool(det["installed"] and bell_ok), "summary": summary,
                "tmux": det["installed"], "tmux_present": det["installed"], "version": det["version"],
                "bell_installed": bell_ok, "bell_path": str(bell), "in_tmux": in_tmux,
                "agent_harnesses_bound": bound}

    def doctor(self) -> list:
        det = self.detect()
        if not det["installed"]:
            return [output.check("tmux", output.SKIP, "tmux not on PATH", section=SECTION)]
        rows = [output.check("tmux", output.OK, f"{det['version'] or '?'} at {det['path']}", section=SECTION)]
        bell = _bin_dir() / "tmux-bell"
        if bell.is_file() and os.access(bell, os.X_OK):
            rows.append(output.check("bell scripts", output.OK, str(bell), section=SECTION))
        else:
            rows.append(output.check("bell scripts", output.WARN, f"{bell} missing",
                                     remedy="neptune-memory harness install tmux", section=SECTION))
        bound = _bound_harnesses()
        if bound:
            rows.append(output.check("pane agents", output.OK, f"panes ring for: {', '.join(bound)}", section=SECTION))
        else:
            rows.append(output.check(
                "pane agents", output.WARN, "panes need kiro-cli or claude-code bound to ring",
                remedy="neptune-memory harness install kiro-cli (or claude-code)", section=SECTION))
        return rows

    def plan(self, opts) -> dict:
        plan = {"changes": [], "skipped": [], "warnings": []}
        script = _install_script()
        if script is None:
            plan["warnings"].append("this checkout has no bin/tmux/install")
            return plan
        if not _tmux_bin():
            plan["warnings"].append("tmux is not on PATH")
            return plan
        argv = ["bash", str(script)] + (["--no-cron"] if getattr(opts, "no_cron", False) else [])
        plan["changes"].append({"file": str(_bin_dir()), "action": "install",
                                "detail": " ".join(argv[1:]) + " (bell scripts"
                                + ("" if getattr(opts, "no_cron", False) else ", crontab entries") + ")",
                                "argv": argv})
        return plan

    def install(self, opts) -> dict:
        base.require_graph(NAME, getattr(opts, "graph", "") or "")
        plan = self.plan(opts)
        if not plan["changes"]:
            return {"ok": False, "error": "; ".join(plan["warnings"]) or "nothing to install", **plan}
        if getattr(opts, "dry_run", False):
            base.print_plan(plan)
            return {"ok": True, "dry_run": True, **plan}
        if not base.confirm(plan, yes=bool(getattr(opts, "yes", False)), what="install the tmux bell scripts"):
            return {"ok": False, "cancelled": True, "error": "not confirmed", "changes": [], "skipped": [], "warnings": []}
        change = plan["changes"][0]
        try:
            proc = _run(change["argv"], env=dict(os.environ))
        except (OSError, subprocess.SubprocessError) as exc:
            why = (f"timed out after {exc.timeout:.0f}s — it may have partly run; "
                   "`neptune-memory harness status tmux` shows what is installed"
                   if isinstance(exc, subprocess.TimeoutExpired)
                   else getattr(exc, "strerror", None) or str(exc) or type(exc).__name__)
            return {"ok": False, "error": f"bin/tmux/install did not run: {why}",
                    "changes": [], "skipped": [], "warnings": []}
        if proc.returncode != 0:
            tail = ((proc.stderr or proc.stdout or "").strip().splitlines() or [""])[-1][:300]
            return {"ok": False, "error": f"bin/tmux/install failed (exit {proc.returncode}): {tail}",
                    "changes": [], "skipped": [], "warnings": []}
        from .. import registry

        # The script names too, so uninstall reverses from the record and not
        # only from a re-parse of the current checkout.
        root = paths.checkout_root()
        registry.record_harness(NAME, {"bin_dir": str(_bin_dir()),
                                       "cron": not getattr(opts, "no_cron", False),
                                       "scripts": _installed_scripts(),
                                       "root": str(root) if root else ""})
        return {"ok": True, "changes": [{k: v for k, v in change.items() if k != "argv"}],
                "skipped": [], "warnings": plan["warnings"], "backup": ""}

    def _removable(self, names=None) -> tuple:
        """``(paths we may remove, manual steps)`` — only what install provably put there.

        *names* are the recorded script names (None: parse this checkout's
        bin/tmux/install, for a record made before the names were kept)."""
        root = paths.checkout_root()
        src_dir = root / "bin" / "tmux" if root else None
        bdir = _bin_dir()
        removable, manual = [], []
        for name in (_installed_scripts() if names is None else names):
            dst = bdir / name
            if not (dst.exists() or dst.is_symlink()):
                continue
            if src_dir is None:
                manual.append(f"{dst} cannot be checked against a checkout — left in place")
                continue
            src = src_dir / name
            try:
                if dst.is_symlink():
                    if os.path.realpath(dst) == os.path.realpath(src):
                        removable.append(dst)
                    else:
                        manual.append(f"{dst} links elsewhere — left in place")
                elif dst.is_file() and src.is_file() and dst.read_bytes() == src.read_bytes():
                    removable.append(dst)
                else:
                    manual.append(f"{dst} differs from this checkout's copy — left in place")
            except OSError:
                manual.append(f"{dst} unreadable — left in place")
        link = paths.home() / ".tmux-setup.sh"
        try:
            # Same guard as the loop above: the link can vanish or be replaced
            # between is_symlink and readlink.
            if link.is_symlink() and os.readlink(link) == str(bdir / "tmux-setup-v3.sh"):
                removable.append(link)
        except OSError:
            manual.append(f"{link} unreadable — left in place")
        manual.append(f"{paths.home() / '.neptune-memory' / 'workspace.json'} is yours to keep or delete")
        # Name the schedule lines too, not only their comments: they run the
        # scripts just removed, so cron would keep firing at missing files
        #. Matches the lines bin/tmux/install's grep -v replaces.
        manual.append("if installed with cron, `crontab -e` and remove the `# tmux-bell:` / "
                      "`# tmux-reboot:` comment lines AND the schedule lines they label: the ones "
                      f"running `{bdir / 'tmux-bell-age'}` and `{bdir / 'tmux-bell-check'}`, and "
                      "the `@reboot ... ~/.tmux-setup.sh` (tmux-setup) entry")
        return removable, manual

    def uninstall(self, opts) -> dict:
        from .. import registry

        if not registry.harness_record(NAME):
            # Nothing recorded: remove nothing and forget nothing. _removable
            # reads the disk, so without this a manual bin/tmux/install's
            # scripts would go, and forget_harness would record an auto-bind
            # opt-out for a harness the user never bound - the KiRoom bug of
            # Same shape as kiro-cli/Claude Code.
            return {"ok": True, "changes": [], "skipped": [], "written": [], "backup": "",
                    "warnings": [f"{NAME} was not installed by the control center"]}
        rec = registry.harness_record(NAME)
        names = rec.get("scripts") if isinstance(rec.get("scripts"), list) else None
        removable, manual = self._removable(names)
        # Scripts this run cannot verify (no checkout to compare with) or cannot
        # name at all (an older record and no bin/tmux/install to parse): they,
        # and the cron entries that run them, would be stranded if the record
        # were forgotten, so it is kept and the uninstall is not a clean one
        #.
        bdir = _bin_dir()
        listed = _installed_scripts() if names is None else names
        if paths.checkout_root() is None:
            unresolved = [str(bdir / n) for n in listed if (bdir / n).exists() or (bdir / n).is_symlink()]
        else:
            unresolved = []
        if not listed:
            unresolved.append(f"the scripts bin/tmux/install put in {bdir} (this checkout cannot name them)")
        plan = {"changes": [{"file": str(p), "action": "remove",
                             "detail": "" if p.name == ".tmux-setup.sh" else "matches this checkout's copy"}
                            for p in removable],
                "skipped": [], "warnings": [f"manual: {m}" for m in manual]}
        if any(p.name != ".tmux-setup.sh" for p in removable):
            # Identity with the checkout's
            # copy is the only test, so on a fleet host this also removes
            # scripts the fleet's own bin/tmux/install put there earlier.
            plan["warnings"].insert(0, f"scripts in {bdir} that match this checkout's copy are removed "
                                       "even if another bin/tmux/install (e.g. the tmux fleet's) put them there")
        if getattr(opts, "dry_run", False):
            base.print_plan(plan)
            return {"ok": True, "dry_run": True, **plan}
        if not base.confirm(plan, yes=bool(getattr(opts, "yes", False)), what="remove the tmux bell scripts"):
            return {"ok": False, "cancelled": True, "error": "not confirmed", "changes": [], "skipped": [], "warnings": plan["warnings"]}
        done, failed = [], []
        for p in removable:
            try:
                p.unlink()
                done.append({"file": str(p), "action": "remove"})
            except OSError as exc:
                plan["warnings"].append(f"could not remove {p}: {exc.strerror or exc}")
                failed.append(f"{p} ({exc.strerror or exc})")
        if failed:
            # A partial uninstall is not a clean one: keep the record so a
            # re-run finishes it.
            return {"ok": False, "error": "could not remove: " + ", ".join(failed),
                    "changes": done, "skipped": [], "warnings": plan["warnings"]}
        if unresolved:
            return {"ok": False,
                    "error": "kept recorded, could not verify what to remove: " + ", ".join(unresolved)
                             + " — re-run from the NeptuneMemory checkout that installed them",
                    "changes": done, "skipped": [], "warnings": plan["warnings"]}
        registry.forget_harness(NAME)
        return {"ok": True, "changes": done, "skipped": [], "warnings": plan["warnings"]}

    def _stale_scripts(self) -> list:
        """Installed scripts that no longer match this checkout's source: a
        copy whose bytes differ, a link (bin/tmux/install's LINKED ones) that
        points elsewhere, or a script the install has not put there yet."""
        root = paths.checkout_root()
        if root is None:
            return []
        src_dir, bdir = root / "bin" / "tmux", _bin_dir()
        stale = []
        for name in _installed_scripts():
            src, dst = src_dir / name, bdir / name
            if not src.is_file():
                continue
            try:
                if dst.is_symlink():
                    same = os.path.realpath(dst) == os.path.realpath(src)
                else:
                    same = dst.is_file() and dst.read_bytes() == src.read_bytes()
            except OSError:
                same = False
            if not same:
                stale.append(name)
        return stale

    def _linked_checkout(self) -> str:
        """The checkout bin/tmux/install's links in the bin dir point into
        (``<checkout>/bin/tmux/<script>``), or "" when there is none."""
        for name in ("tmux-window-create", "tmux-agent-scope"):  # its LINKED scripts
            link = _bin_dir() / name
            try:
                if link.is_symlink():
                    target = Path(os.path.realpath(link))
                    if target.parent.name == "tmux" and target.parent.parent.name == "bin":
                        return str(target.parent.parent.parent)
            except OSError:
                continue
        return ""

    def _refresh_scripts(self, rec: dict) -> dict:
        """The post-update refresh (``--repoint-only``): re-run bin/tmux/install
        when a script it copied into ~/.neptune-memory/bin is stale, so a
        launch-path change reaches the fleet (the copies are not links, and
        nothing else refreshed them). Quiet: no plan is printed, as for the
        other adapters' repoint. Only what the control center installed, and
        only from the checkout that installed it."""
        out = {"ok": True, "changes": [], "skipped": [], "warnings": []}
        if not rec:
            return out
        root = paths.checkout_root()
        owner = rec.get("root") or self._linked_checkout()
        if root is None or not owner or os.path.realpath(owner) != os.path.realpath(root):
            # A record made before the checkout was recorded names none; the
            # links bin/tmux/install made then do. Neither: do not guess.
            out["warnings"].append(
                f"tmux scripts were installed from {owner}; not refreshed from {root}" if owner else
                f"cannot tell which checkout installed the tmux scripts in {_bin_dir()} — run "
                "`neptune-memory harness refresh tmux` to refresh them from this one")
            return out
        script = _install_script()
        if script is None or not _tmux_bin():
            return out
        stale = self._stale_scripts()
        if not stale:
            return out
        argv = ["bash", str(script)] + (["--no-cron"] if rec.get("cron") is False else [])
        try:
            proc = _run(argv, env=dict(os.environ))
        except (OSError, subprocess.SubprocessError) as exc:
            return dict(out, ok=False, error=f"bin/tmux/install did not run: {exc}")
        if proc.returncode != 0:
            tail = ((proc.stderr or proc.stdout or "").strip().splitlines() or [""])[-1][:300]
            return dict(out, ok=False, error=f"bin/tmux/install failed (exit {proc.returncode}): {tail}")
        from .. import registry

        # New script names too, so uninstall reverses what is there now.
        registry.update_harness(NAME, lambda cur: dict(cur, scripts=_installed_scripts(),
                                                       root=str(root) if root else cur.get("root", "")))
        out["changes"].append({"file": str(_bin_dir()), "action": "refresh",
                               "detail": f"{len(stale)} script(s) refreshed: {', '.join(stale[:5])}"
                                         + (" …" if len(stale) > 5 else "")})
        return out

    def refresh(self, opts) -> dict:
        from .. import registry

        rec = registry.harness_record(NAME)
        if getattr(opts, "repoint_only", False):
            return self._refresh_scripts(rec)
        if not rec:
            return {"ok": True, "changes": [], "skipped": [], "warnings": ["tmux was not installed by the control center"]}
        # Refresh reinstalls what install recorded: an install with --no-cron
        # stays cron-free. `harness refresh` has no --no-cron flag,
        # so the recorded choice, not the parser default, decides.
        opts = _with(opts, no_cron=rec.get("cron") is False or bool(getattr(opts, "no_cron", False)))
        return self.install(opts)


ADAPTER = TmuxAdapter()
