# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Commands, skills and routes an edition adds to this app (edition hooks v4, E6).

The public app ships with none: ``app.json`` declares no Command Bar command
and no skill, and :meth:`EditionContext.app_extensions` of the public
``DefaultEditionContext`` is empty, so a public install loads no plugin code
and changes nothing here. An edition companion may add:

* ``commands``: Command Bar records in ``app.json``'s
  ``contributes.commands`` shape. KiroCrew reads commands only from the
  app's installed manifest (``<crew>/apps/neptune-memory/app.json``, the copy
  it made at install and re-reads on every listing; there is no runtime
  registration), so :func:`sync_commands` merges them into that copy, and
  only that copy: a manifest in a checkout or any other tree is never
  written. Merged ids are recorded in the app's data dir, so a later run
  that adds fewer removes the rest, and a command the manifest itself
  declares is never replaced.
* ``skills``: skill dirs relative to the app root. :func:`skill_dirs` is the
  set ``wiring.install_skills`` links (the namespaced and the flat link,
  KiroCrew's own convention), and :func:`unlink_skills` removes the links at
  teardown, as KiroCrew's deregistration did for a declared skill.
* ``routes``: ``{method, path, handler}``; :func:`app_routes` turns them into
  the extra ``AppRoute`` rows ``register_routes`` declares. A path the app
  or KiroCrew core already serves is refused.

The edition comes from the NeptuneMemory tree the app pairs with
(:func:`edition_root`): the tree this app runs inside when it runs from a
checkout, else the configured checkout (the tree the package was installed
from). Its core and companion are loaded together by ``nmcore.edition``,
which fails closed: an internal tree whose companion does not load adds
nothing, and :func:`load` reports the error for the caller to show.

Never raises to its callers, like the rest of the app's startup path.
Pure stdlib.

@module nmcore.extensions
"""

from __future__ import annotations

import copy
import inspect
import json
import os
import tempfile
from pathlib import Path

#: Merged command ids, kept in the app's data dir.
STATE_FILE = "app-extensions.json"
#: The empty answer: what the public edition adds.
EMPTY = {"commands": [], "skills": [], "routes": []}


def edition_root(cfg: dict | None = None) -> Path | None:
    """The NeptuneMemory tree whose edition supplies the extensions, or None.

    The tree this app runs inside (``<root>/integrations/kirocrew``) when it
    has a core; otherwise the configured checkout. The installed copy KiroCrew
    runs holds only the app, so a host install reads the checkout.
    """
    from . import checkout_root, load_config  # noqa: PLC0415 — nmcore imports wiring
    from . import edition as _edition  # noqa: PLC0415

    here = _edition.app_root()
    if (here / "neptune_memory" / "plugins.py").is_file():
        return here
    try:
        root = checkout_root(cfg if cfg is not None else load_config())
    except Exception:  # noqa: BLE001 — a locator never raises
        root = ""
    return Path(root) if root else None


def _context(cfg: dict | None):
    """The edition context of :func:`edition_root`, or None without a tree.

    @raises nmcore.edition.EditionUnavailable the tree's edition cannot load
    """
    from . import edition as _edition  # noqa: PLC0415

    root = edition_root(cfg)
    if root is None:
        return None
    return _edition.tree_context(root)


def load(cfg: dict | None = None) -> dict:
    """``{commands, skills, routes, error}`` the edition adds. Never raises.

    ``error`` is empty when the answer is the edition's own (the public one
    is empty); otherwise it says why nothing was added.
    """
    out = {**copy.deepcopy(EMPTY), "error": ""}
    try:
        ctx = _context(cfg)
        if ctx is None:
            return out
        ext = ctx.app_extensions()
    except Exception as exc:  # noqa: BLE001 — fail closed: add nothing, say why
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out
    if not isinstance(ext, dict):
        out["error"] = f"app_extensions returned {type(ext).__name__}, not a dict"
        return out
    for key in EMPTY:
        out[key] = list(ext.get(key) or [])
    return out


def _log(msg: str) -> None:
    try:
        from . import log  # noqa: PLC0415

        log(msg)
    except Exception:  # noqa: BLE001 — logging must never be the failure
        pass


# ---------------------------------------------------------------------------
# Skills
# ---------------------------------------------------------------------------


def skill_dirs(cfg: dict | None = None) -> tuple:
    """Skill dirs to link, relative to the app root: the app's own plus the
    edition's, in order, without duplicates."""
    from .wiring import SKILL_DIRS  # noqa: PLC0415 — wiring imports nmcore

    dirs = list(SKILL_DIRS)
    for rel in load(cfg)["skills"]:
        if isinstance(rel, str) and rel not in dirs:
            dirs.append(rel)
    return tuple(dirs)


def unlink_skills(crew_dir: Path | None = None) -> list:
    """Remove the skill links this app made. Returns the names removed.

    Every symlink in the app's namespace dir (``<crew>/skills/neptune-memory``)
    is this app's, and the flat ``<crew>/skills/<name>`` link is removed only
    when it is a symlink to the same target. A real directory is never
    touched (``wiring.install_skills`` refuses to replace one, too).
    """
    from . import APP_NAME, kirocrew_config_dir  # noqa: PLC0415

    skills_root = (crew_dir or kirocrew_config_dir()) / "skills"
    ns_dir = skills_root / APP_NAME
    removed = []
    try:
        links = sorted(p for p in ns_dir.iterdir() if p.is_symlink())
    except OSError:
        return removed
    for link in links:
        target = os.readlink(link)
        flat = skills_root / link.name
        try:
            if flat.is_symlink() and os.readlink(flat) == target:
                flat.unlink()
            link.unlink()
            removed.append(link.name)
        except OSError as exc:
            _log(f"extensions: skill link {link.name} not removed ({exc})")
    return removed


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def installed_manifest(app_dir: Path) -> Path | None:
    """KiroCrew's installed manifest of this app, when ``app_dir`` is that copy.

    ``<crew>/apps/neptune-memory`` holding ``installed.json`` (the host's own
    record) and ``app.json``. Any other tree, a checkout included, is None:
    it is never written.
    """
    from . import APP_NAME, kirocrew_config_dir  # noqa: PLC0415

    try:
        here = Path(app_dir).resolve()
        expected = (kirocrew_config_dir() / "apps" / APP_NAME).resolve()
    except (OSError, RuntimeError):
        return None
    manifest = here / "app.json"
    if here != expected or not (here / "installed.json").is_file() or not manifest.is_file():
        return None
    return manifest


def base_command_ids(app_dir: Path, cfg: dict | None = None) -> set | None:
    """Ids of the commands the app's own source manifest declares, or None.

    The source is the ``app.json`` KiroCrew installed from (``installed.json``
    ``source``), else the edition tree's ``integrations/kirocrew/app.json``.
    None when neither reads: :func:`sync_commands` then treats every command
    it did not merge itself as the app's.
    """
    from . import CHECKOUT_APP_REL  # noqa: PLC0415

    candidates = []
    try:
        src = json.loads((Path(app_dir) / "installed.json").read_text(encoding="utf-8"))
        if isinstance(src, dict) and src.get("source"):
            candidates.append(Path(str(src["source"])) / "app.json")
    except (OSError, ValueError):
        pass
    root = edition_root(cfg)
    if root is not None:
        candidates.append(root / CHECKOUT_APP_REL / "app.json")
    for path in candidates:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        cmds = ((doc.get("contributes") or {}).get("commands") or []) if isinstance(doc, dict) else []
        return {c.get("id") for c in cmds if isinstance(c, dict)}
    return None


def _read_state(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _write_json(path: Path, doc: dict) -> None:
    """Write ``doc`` atomically next to ``path``, keeping its mode."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = 0o644
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2)
            f.write("\n")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def sync_commands(commands: list, app_dir: Path, data_dir: Path,
                  base_ids: set | None = None) -> dict:
    """Make the installed manifest carry exactly the edition's ``commands``.

    A command in the installed manifest is the edition's when an earlier run
    merged it (its id is in the state file) or when it has the id of one
    being merged now that the app's own manifest does not declare
    (``base_ids``, the ids of the source ``app.json``; when unknown, every id
    not in the state file counts as the app's). The edition's commands are
    removed and the current ones appended. A command whose id the app
    declares is skipped, never replaced. Writes only when something changed.
    Never raises.

    @returns ``{written, added, removed, skipped: [(id, why)], error}``
    """
    res = {"written": False, "added": [], "removed": [], "skipped": [], "error": ""}
    manifest = installed_manifest(app_dir)
    state_path = Path(data_dir) / STATE_FILE
    if manifest is None:
        return res
    try:
        doc = json.loads(manifest.read_text(encoding="utf-8"))
        contributes = doc.get("contributes") if isinstance(doc, dict) else None
        if contributes is None:
            contributes = {}
        if not isinstance(contributes, dict):
            res["error"] = "the installed manifest's contributes is not an object"
            return res
        current = list(contributes.get("commands") or [])
        merged_before = set(_read_state(state_path).get("commands") or [])
        wanted = [c for c in commands if isinstance(c, dict)]
        ours = set(merged_before)
        if base_ids is not None:
            ours |= {c.get("id") for c in wanted} - set(base_ids)
        kept = [c for c in current if c.get("id") not in ours]
        kept_ids = {c.get("id") for c in kept}
        new = list(kept)
        for cmd in wanted:
            if cmd.get("id") in kept_ids:
                res["skipped"].append((cmd.get("id"), "the app manifest declares this id"))
                continue
            new.append(copy.deepcopy(cmd))
            res["added"].append(cmd.get("id"))
        res["removed"] = sorted(merged_before - set(res["added"]))
        if new != current:
            if new:
                contributes["commands"] = new
            else:
                contributes.pop("commands", None)
            if contributes:
                doc["contributes"] = contributes
            _write_json(manifest, doc)
            res["written"] = True
        _write_json(state_path, {"commands": res["added"]})
    except Exception as exc:  # noqa: BLE001 — startup degrades, never aborts
        res["error"] = f"{type(exc).__name__}: {exc}"
    return res


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def _as_handler(fn):
    """An ``async (request, ctx)`` handler around the edition's callable."""

    async def handler(request, ctx):
        result = fn(request, ctx)
        if inspect.isawaitable(result):
            result = await result
        return result

    handler.__name__ = getattr(fn, "__name__", "edition_route")
    return handler


def app_routes(routes: list, taken: set, core_owned: tuple, route_cls) -> tuple:
    """``AppRoute`` rows for the edition's routes, and the ones refused.

    A route whose ``(method, path)`` the app already declares, or whose path is
    (under) a subpath KiroCrew core owns, is refused: core dispatches to the
    first match, so either one would be silently shadowed.

    @returns ``(rows, refused: [(method path, why)])``
    """
    rows, refused = [], []
    for r in routes:
        if not isinstance(r, dict) or not callable(r.get("handler")):
            refused.append((repr(r)[:80], "not a {method, path, handler} record"))
            continue
        method, path = str(r.get("method", "")), str(r.get("path", ""))
        key = f"{method} {path}"
        if (method, path) in taken:
            refused.append((key, "the app already serves it"))
        elif any(path == p or path.startswith(p + "/") for p in core_owned):
            refused.append((key, "KiroCrew core owns this path"))
        else:
            rows.append(route_cls(method, path, _as_handler(r["handler"])))
            taken.add((method, path))
    return rows, refused


def summary(ext: dict) -> dict:
    """What the app page shows: each command's title, subtitle and argument
    hint, the skill names, and the error."""
    def hint(c):
        arg = c.get("argument")
        return str(arg.get("hint", "")) if isinstance(arg, dict) else ""

    return {
        "commands": [{"id": str(c.get("id", "")), "title": str(c.get("title", "")),
                      "subtitle": str(c.get("subtitle", "")), "hint": hint(c)}
                     for c in ext.get("commands") or [] if isinstance(c, dict)],
        "skills": [Path(s).name for s in ext.get("skills") or [] if isinstance(s, str)],
        "error": str(ext.get("error") or ""),
    }
