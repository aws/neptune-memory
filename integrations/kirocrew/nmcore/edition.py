# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The EditionContext of the tree this app runs from (edition hooks v4, 3.0).

KiroCrew runs the app from the store clone, the whole NeptuneMemory repo at
the installed commit, so the app tree carries ``neptune_memory/plugins.py``
and, on an internal tree, ``edition/``. :func:`tree_context` asks that
tree's own core (``plugins.load_tree_context``, the loader ``bin/setup``
uses) for its edition context, so the app and the server agree on the
edition and contract version.

Rule: the core and the companion always come from the same tree. The core
is imported from the app's root by path; a ``neptune_memory`` package
already imported from somewhere else is refused rather than paired with
this tree's companion.

Fails closed: an internal tree whose companion cannot load raises
:class:`EditionUnavailable`, and the caller shows the error instead of
falling back to the public behaviour. A public tree loads no plugin code.
KiroCrew's installed copy of the app holds no core; :func:`app_root` pairs it
with the tree it was installed from (or the App Store's clone).

Pure stdlib, like the rest of ``nmcore``.

@module nmcore.edition
"""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path


class EditionUnavailable(RuntimeError):
    """The app tree's edition context cannot be built."""


#: Successful contexts by (root, edition); failures are not cached, so a
#: fixed install is picked up without a gateway restart.
_cache: dict = {}
_lock = threading.Lock()


def _has_core(root: Path) -> bool:
    return (root / "neptune_memory" / "plugins.py").is_file()


def _installed_source_tree(app: Path) -> Path | None:
    """The tree KiroCrew copied this installed app from, or None.

    KiroCrew records the copy's origin in ``<app>/installed.json``
    (``source``: the ``<tree>/integrations/kirocrew`` it installed from). Only
    that shape is trusted, and only when the tree still has a core.
    """
    try:
        rec = json.loads((app / "installed.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    src = rec.get("source") if isinstance(rec, dict) else None
    if not isinstance(src, str) or not src.strip():
        return None
    src_dir = Path(os.path.realpath(os.path.expanduser(src.strip())))
    if src_dir.name != "kirocrew" or src_dir.parent.name != "integrations":
        return None
    tree = src_dir.parents[1]
    return tree if _has_core(tree) else None


def app_root() -> Path:
    """Root of the NeptuneMemory tree this app is paired with.

    In order:

    1. The tree this module sits in (``<root>/integrations/kirocrew/nmcore/
       edition.py``), when it has a core: a checkout or the store clone run
       in place.
    2. KiroCrew's installed copy (``<crew>/apps/neptune-memory``) holds only
       the app, so ``parents[3]`` is ``<crew>``, which has no core (E6 found
       this). Its ``installed.json`` names the tree it was copied from; that
       tree is the pair when it still has a core.
    3. The App Store's clone of this KiroCrew instance
       (``<crew>/app-sources/neptune-memory``), when it has a core.

    Otherwise ``parents[3]`` as before: a directory without a core, so
    :func:`tree_context` fails closed on it and a caller with its own
    fallback (the configured checkout, ``nmcore.extensions.edition_root``)
    keeps using it.
    """
    here = Path(__file__).resolve()
    own = here.parents[3]
    if _has_core(own):
        return own
    app = here.parents[1]
    found = _installed_source_tree(app)
    if found is not None:
        return found
    if app.parent.name == "apps":
        store = Path(os.path.realpath(app.parents[1] / "app-sources" / app.name))
        if _has_core(store):
            return store
    return own


def _within(path: str, root: Path) -> bool:
    real = os.path.realpath(path or "")
    return real.startswith(str(root) + os.sep)


def _plugins_of(root: Path):
    """``neptune_memory.plugins`` imported from ``root`` itself.

    Puts ``root`` first on ``sys.path`` only for the import. Refuses a
    ``neptune_memory`` already imported from another tree.
    """
    if not (root / "neptune_memory" / "plugins.py").is_file():
        raise EditionUnavailable(f"{root} has no neptune_memory/plugins.py")
    loaded = sys.modules.get("neptune_memory")
    if loaded is not None and not _within(getattr(loaded, "__file__", ""),
                                          root):
        raise EditionUnavailable(
            f"neptune_memory is already imported from "
            f"{getattr(loaded, '__file__', '?')}, not from {root}")
    added = str(root) not in sys.path
    if added:
        sys.path.insert(0, str(root))
    try:
        from neptune_memory import plugins  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001 — reported, never a fallback
        raise EditionUnavailable(
            f"cannot import neptune_memory.plugins from {root}: {exc}"
        ) from exc
    finally:
        if added and str(root) in sys.path:
            sys.path.remove(str(root))
    if not _within(getattr(plugins, "__file__", ""), root):
        raise EditionUnavailable(
            f"neptune_memory.plugins came from {plugins.__file__}, "
            f"not from {root}")
    return plugins


def tree_context(root: str | os.PathLike | None = None,
                 edition: str | None = None):
    """The EditionContext of the app tree (or of ``root``), once per process.

    @param root tree to read; defaults to :func:`app_root`
    @param edition edition to load instead of the tree's own (tests, or a
        caller that knows the deployed edition)
    @returns the tree's ``neptune_memory.plugins.EditionContext``
    @raises EditionUnavailable the context cannot be built (fail closed)
    """
    base = Path(os.path.realpath(root)) if root else app_root()
    key = (str(base), edition)
    with _lock:
        if key in _cache:
            return _cache[key]
        plugins = _plugins_of(base)
        try:
            ctx = plugins.load_tree_context(str(base), edition)
        except plugins.EditionLoadError as exc:
            raise EditionUnavailable(str(exc)) from exc
        _cache[key] = ctx
        return ctx


def credential_session_in_use(environ=None, root: str | os.PathLike | None = None) -> bool:
    """Whether ``environ``'s ``AWS_SHARED_CREDENTIALS_FILE`` is the app
    tree's credential session file (T148; wave 7 review L7).

    Which file that is belongs to the edition
    (``EditionContext.credential_session``), and the match is the core's own
    (``plugins.session_file_in_use``: a directory component of the path, not
    a substring), so the app, the graph client and the companion agree on
    every path. The public edition has no session file: always False there.

    @param environ mapping to read; defaults to ``os.environ``
    @param root tree to ask; defaults to :func:`app_root`
    @raises EditionUnavailable the tree's edition context cannot be built
    """
    base = Path(os.path.realpath(root)) if root else app_root()
    ctx = tree_context(base)
    plugins = _plugins_of(base)
    return bool(plugins.session_file_in_use(
        os.environ if environ is None else environ,
        plugins.credential_session(ctx)))
