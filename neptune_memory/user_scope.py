# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The human user's default scope, /Users/{login}.

One login resolver and one way to reach the scope, so every caller reaches
the same node: tmux-window-create calls ``ensure_user_scope()``, and other
callers use ``user_login()`` and ``derived_scope_id()``.

* ``user_login()`` is the HUMAN's login, never the agent's:
  ``NEPTUNE_MEMORY_USER_LOGIN``, else the OS user. It is the seam for a later
  Person IRI or access-control principal.
  The login is lower-cased and must be one plain token
  (``[a-z0-9][a-z0-9._-]{0,63}``). ``None`` when nothing resolves, when the
  login is ``unknown`` (any case: the placeholder other code writes for a
  missing user), or when it is not such a token: callers refuse, never the
  ``unknown`` scope under ``Users`` and never a scope under a path-like or
  ambiguous name.
* ``ensure_user_scope()`` ensures the root Workspace scope ``Users`` and its
  Feature child named after the login with ``ScopeCreate(ensure=True)``, then
  checks that each returned id IS the id derived from (kind, name, parent).
  ``ScopeCreate(ensure)`` also adopts a same-named scope (a hand-built
  ``Users`` workspace, or a scope named after the login anywhere under the
  root); for this scope that would be the wrong node, so the helper refuses
  instead (``UserScopeConflict``), as it does when the derived id is held by
  a node that is not a scope. Every caller reaches the same two nodes, or none.

Writes are idempotent: a failure after the root was ensured leaves only that
shared root. Placement grants and restricts nothing until FGAC enforces
access on the scope.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import unicodedata

USERS_ROOT_NAME = "Users"   # the /Users root (kind workspace, no parent)
USERS_ROOT_KIND = "workspace"
USER_SCOPE_KIND = "feature"  # /Users/{login}, parent = the root

_LOGIN = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_SCOPE_ID = re.compile(r"S-[0-9a-f]{8}(?:[0-9a-f]{4})?$")


class LoginRequired(RuntimeError):
    """No usable human login resolves; nothing may be written to /Users."""


class UserScopeConflict(RuntimeError):
    """ScopeCreate(ensure) returned a scope other than the derived one."""


def _clean(login: str | None) -> str | None:
    login = (login or "").strip().lower()
    if not login or login == "unknown" or not _LOGIN.fullmatch(login):
        return None
    return login


def user_login() -> str | None:
    """The human user's login: NEPTUNE_MEMORY_USER_LOGIN, else the OS user."""
    raw = os.environ.get("NEPTUNE_MEMORY_USER_LOGIN") or ""
    if not raw.strip():
        try:
            raw = getpass.getuser() or ""
        except Exception:  # no LOGNAME/USER and no passwd entry
            raw = ""
    return _clean(raw)


def derived_scope_id(kind: str, name: str, parent_iri: str | None = None) -> str:
    """The id ScopeCreate(ensure=True) derives (server._scope_ensure._local)."""
    name = unicodedata.normalize("NFC", name.strip())
    parts = (kind, name, parent_iri) if parent_iri else (kind, name)
    return "S-" + hashlib.md5("\x1f".join(parts).encode()).hexdigest()[:12]


def _ensure(name: str, kind: str, parent: str | None) -> str:
    from neptune_memory.graph import _resolve_id
    from neptune_memory.server import ScopeCreate
    r = json.loads(ScopeCreate(name=name, kind=kind, ensure=True,
                               parent_scope_id=parent, echo=False))
    err = r.get("error")
    if err:
        # A derived id held by a node that is not a scope (_scope_ensure's
        # taken-id probe) is the same conflict as an adopted scope.
        if re.search(r"\bis taken by\b", str(err)):
            raise UserScopeConflict(f"ScopeCreate(ensure) for {kind} {name!r}: {err}")
        raise RuntimeError(f"ScopeCreate(ensure) failed for {kind} {name!r}: {err}")
    m = _SCOPE_ID.search(r.get("id") or "")
    if not m:
        raise RuntimeError(f"ScopeCreate(ensure) for {kind} {name!r} returned no scope id")
    want = derived_scope_id(kind, name, _resolve_id(parent) if parent else None)
    if m.group(0) != want:
        raise UserScopeConflict(
            f"ScopeCreate(ensure) for {kind} {name!r} returned {m.group(0)}, not the "
            f"derived {want}: a same-named scope was adopted; refusing to use it")
    return "scope/" + m.group(0)


def ensure_user_scope(login: str | None = None) -> str:
    """Ensure /Users/{login}; return its id as ``scope/S-...``.

    Raises LoginRequired when no usable login resolves, and
    UserScopeConflict when a same-named scope would be adopted.
    """
    login = _clean(login) if login is not None and login.strip() else user_login()
    if not login:
        raise LoginRequired("no usable user login resolves (set NEPTUNE_MEMORY_USER_LOGIN "
                            "to one plain token); refusing to use the unknown user scope")
    root = _ensure(USERS_ROOT_NAME, USERS_ROOT_KIND, None)
    return _ensure(login, USER_SCOPE_KIND, root)
