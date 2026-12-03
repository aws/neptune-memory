# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Refresh the installed KiroCrew app copy from the checkout.

KiroCrew runs a COPY under ``<crew>/apps/neptune-memory``; after Update code
pulled the checkout the gateway kept running the old copy. Not
the gateway's update route: it is owner only (kiro_crew/apps/routes_install.py:64;
an app request fails source_providers.py:898), and the CLI mints an owner
token from the local secret (app_lifecycle_client.py:178-186), which the app
must not do. A manifest change needing the owner's consent is refused.
Stdlib only, no relative imports: test/ loads this file by path.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path

#: Gateway-owned names at the app root: never copied, never deleted.
ROOT_PROTECTED = frozenset({"data", ".app_secret", "installed.json", "approved-grants.json"})
#: Skipped at any depth: KiroCrew's copy ignore list
#: (kiro_crew/apps/manager_tree.py:123-134) plus test caches.
IGNORED_NAMES = frozenset({"node_modules", ".git", "__pycache__", ".venv", ".pytest_cache",
                           "installed.json", "approved-grants.json"})
#: app.json sections KiroCrew registers on enable; a change needs a toggle.
REGISTERED = ("skills", "notifications", "contributes", "jobFamilies", "ui", "mcpServers", "agents", "crons")
_TMP = ".nm-refresh-tmp"


def excluded(rel: tuple) -> bool:
    """Whether a path (parts relative to the app root) is outside the sync."""
    if rel and rel[0] in ROOT_PROTECTED:
        return True
    return any(p in IGNORED_NAMES or p.startswith(".kirocrew-deps") or p.endswith((".pyc", _TMP)) for p in rel)


def manifest(root: Path) -> dict:
    """``{relpath: entry}`` for the synced part of a tree, symlinks not followed.
    An entry is ``("d")``, ``("f", sha256, executable)`` or ``("l", target)``."""
    root, out = Path(root), {}
    for dirpath, dirnames, filenames in os.walk(root):
        base, keep = Path(dirpath), []
        for name in sorted(dirnames) + sorted(filenames):
            p = base / name
            rel = p.relative_to(root)
            if excluded(rel.parts):
                continue
            if p.is_symlink():
                out[rel.as_posix()] = ("l", os.readlink(p))
            elif name in dirnames:
                out[rel.as_posix()] = ("d",)
                keep.append(name)
            else:
                out[rel.as_posix()] = ("f", hashlib.sha256(p.read_bytes()).hexdigest(),
                                       bool(p.stat().st_mode & 0o111))
        dirnames[:] = keep
    return out


def fingerprint(m: dict) -> str:
    """A short content digest of a :func:`manifest`."""
    return hashlib.sha256(json.dumps(sorted(m.items())).encode()).hexdigest()[:12]


def plan(src: dict, dst: dict, last: tuple = ()) -> dict:
    """``{delete (deepest first), mkdirs (shallowest first), copy}`` making dst
    match src. ``last`` (hook files, app.json) is copied after everything else,
    so a hook reload mid-sync sees the new tree."""
    delete = sorted((k for k, v in dst.items() if src.get(k, (None,))[0] != v[0] or (v[0] == "l" and src[k] != v)),
                    key=lambda k: -k.count("/"))
    gone = set(delete)
    mkdirs = sorted((k for k, v in src.items() if v[0] == "d" and (k not in dst or k in gone)),
                    key=lambda k: k.count("/"))
    copy = sorted((k for k, v in src.items() if v[0] != "d" and (dst.get(k) != v or k in gone)),
                  key=lambda k: (k in last, last.index(k) if k in last else 0, k))
    return {"delete": delete, "mkdirs": mkdirs, "copy": copy}


def hook_files(app: dict) -> tuple:
    """The backend hook modules app.json declares, as relative paths."""
    hooks = (app.get("backend") or {}).get("hooks") or {}
    return tuple(sorted({v.split(":", 1)[0].replace(".", "/") + ".py" for v in hooks.values() if isinstance(v, str)}))


def consent_gate(src_app: dict, dst_app: dict) -> str:
    """Why a file sync would bypass the owner's consent, else ""."""
    if src_app.get("name") != dst_app.get("name"):
        return f"the checkout is app {src_app.get('name')!r}, the installed copy is {dst_app.get('name')!r}"
    if src_app.get("permissions") != dst_app.get("permissions"):
        return "app.json changes permissions"
    a, b = dict(src_app.get("contributes") or {}), dict(dst_app.get("contributes") or {})
    a.pop("commands", None)
    b.pop("commands", None)
    return "" if a == b else "app.json changes contributed grants"  # messageActions, link previews, ...


def _apply(src: Path, dst: Path, p: dict) -> None:
    real = os.path.realpath(dst)

    def target(rel: str) -> Path:
        t = dst / rel
        parent = os.path.realpath(t.parent)
        if parent != real and not parent.startswith(real + os.sep):
            raise OSError(f"refusing to write outside the app dir: {t}")
        return t

    for rel in p["delete"]:
        t = target(rel)
        if t.is_dir() and not t.is_symlink():
            shutil.rmtree(t)
        else:
            t.unlink(missing_ok=True)
    for rel in p["mkdirs"]:
        target(rel).mkdir(exist_ok=True)
    for rel in p["copy"]:
        s, t = src / rel, target(rel)
        tmp = t.with_name(t.name + _TMP)
        tmp.unlink(missing_ok=True)
        if s.is_symlink():
            os.symlink(os.readlink(s), tmp)
        else:
            shutil.copy2(s, tmp)
        os.replace(tmp, t)


def _read_json(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = None
    return doc if isinstance(doc, dict) else {}


def refresh(src: Path, dst: Path) -> dict:
    """Make the installed copy ``dst`` match the checkout's app dir ``src``.
    ``status`` is skipped, refused (consent or unsafe target), same, or synced
    (with copied, deleted, verified, hooks_changed and toggle)."""
    src, dst = Path(src), Path(dst)
    rs, rd = os.path.realpath(src), os.path.realpath(dst)
    res = {"status": "skipped", "reason": "", "src": rs, "dst": rd}
    if rs == rd:
        return {**res, "reason": "the app runs from the checkout"}
    if not (dst / "installed.json").is_file():
        return {**res, "reason": f"{rd} is not a KiroCrew-installed app copy (no installed.json)"}
    res["recorded_source"] = str(_read_json(dst / "installed.json").get("source") or "")
    src_app, dst_app = _read_json(src / "app.json"), _read_json(dst / "app.json")
    if rd.startswith(rs + os.sep) or rs.startswith(rd + os.sep):
        reason = "the checkout and the app copy are nested"
    else:
        reason = consent_gate(src_app, dst_app) if src_app else f"{rs}/app.json is missing or not JSON"
    if reason:
        return {**res, "status": "refused", "reason": reason}
    sm, dm = manifest(src), manifest(dst)
    res.update(before=fingerprint(dm), after=fingerprint(sm))
    hooks = hook_files(src_app)
    p = plan(sm, dm, last=hooks + ("app.json",))
    if not any(p.values()):
        return {**res, "status": "same"}
    _apply(src, dst, p)
    return {**res, "status": "synced", "copied": len(p["copy"]), "deleted": len(p["delete"]),
            "verified": fingerprint(manifest(dst)) == res["after"],
            "hooks_changed": bool(set(p["copy"]) & set(hooks)) or src_app.get("version") != dst_app.get("version"),
            "toggle": sorted(k for k in REGISTERED if src_app.get(k) != dst_app.get(k))}
