# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The control registry (``control.json``): graphs, directory bindings, harness records.

**Graphs.** One MCP or hook process serves exactly one graph for its whole
life (``graph.py`` caches one client), so "multi-graph" is a registry of named
graphs plus a rule every spawn applies afresh.

**Bindings (trust on first use).** A directory is bound to a (scope, graph)
pair by ``neptune-memory scope bind``. The scope also lands in the existing
``<dir>/neptune-memory-state/scope-id`` file (``run_scope``), but the file alone
is not trusted: git writes cloned files as you, mode 0644, so a committed
``scope-id`` would pass every ownership check. The launcher honors a scope
only when control.json records that directory — or the nearest ancestor that
covers it — with that exact scope (the direnv ``allow`` model). A file nobody
recorded is reported by doctor, never used, and it stops the walk up: a nested
repository shipping its own ``scope-id`` never inherits its parent's binding.

**Resolution** (:func:`resolve`):

* harness launches (``--harness`` given — every entry an adapter writes):
  ``--graph`` flag > the directory binding's graph > ``current_graph``.
  Ambient environment never selects the graph: an MCP child and a hook of the
  same session then always resolve from the same inputs, whatever env the
  harness forwards (finding: kiro-cli versions differ in what reaches MCP
  children), and a leftover ``NEPTUNE_GRAPH_ID`` cannot redirect a session.
* worker launches (``NEPTUNE_TASK_ID`` set by worker-loop; for a harness
  launch also a ``worker-loop`` ancestor, :func:`worker_context`) and manual CLI use:
  ``--graph`` > ``NEPTUNE_MEMORY_GRAPH`` (alias) > ``NEPTUNE_GRAPH_ID``
  (passthrough: today's contract, companion env untouched) > binding >
  ``current_graph``.

@module neptune_memory.control.registry
"""

from __future__ import annotations

import copy
import os
import re
import stat
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import CONTROL_SCHEMA_VERSION, fsutil, paths

#: Alias grammar: short, lowercase, filename- and shell-safe.
ALIAS_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")

#: The package's graph-id rule (``telemetry.GRAPH_ID_RE``), copied
#: so this module stays import-light; a test asserts the two stay identical.
PACKAGE_GRAPH_ID_RE = re.compile(r"(?!\.$)(?!.*\.\.)[A-Za-z0-9._-]+")
#: Stricter rule for registry writes: must also start alphanumeric (an id that
#: begins with '-' reads as a flag in any argv) and be at most 64 chars.
REGISTRY_GRAPH_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")

_FIELD_RULES = {
    # graph.AWS_REGION_RE without its anchors (fullmatch anchors it): a value
    # this rule accepts is exported as NEPTUNE_GRAPH_REGION, and graph.py skips
    # one that pattern rejects, falling back to us-east-1. So the two must
    # accept the same strings, in both directions; a test pins that.
    "aws_region": re.compile(r"(?:[a-z]{2}|eusc-[a-z]{2})(-gov)?(-iso[a-z]?)?-[a-z]+-\d"),
    "aws_profile": re.compile(r"[A-Za-z0-9._@+=,-]{1,128}"),
    "account_id": re.compile(r"\d{12}"),
    "iam_role": re.compile(r"[A-Za-z0-9+=,.@_/-]{1,128}"),
    "aws_provider": re.compile(r"[a-z][a-z0-9_-]{0,31}"),
    "s3_bucket": re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]"),
}
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
STORAGE_MODES = ("local", "graph", "both")
DEFAULT_REGION = "us-east-1"

#: Scope reference, path form (run_scope.parse_scope_id output).
_SCOPE_PATH_RE = re.compile(r"scope/S-(?:[0-9a-f]{8}|[0-9a-f]{12})")


class RegistryError(ValueError):
    """A registry value failed validation, or the file is unusable."""


# ----------------------------------------------------------------- validation


def is_local_endpoint(url: object) -> bool:
    """Only loopback endpoints may be pinned (local test containers).

    A remote ``endpoint_url`` would ship every captured turn to whoever runs
    it, so anything else — including userinfo tricks like
    ``http://localhost@evil.example`` — is refused.
    """
    from urllib.parse import urlsplit

    if not isinstance(url, str) or not url or any(c in url for c in "\r\n\t "):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port  # raises on a malformed port
    except ValueError:
        return False
    del port
    if parts.scheme not in ("http", "https") or "@" in parts.netloc:
        return False
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return False
    return (parts.hostname or "") in _LOCAL_HOSTS


def validate_alias(alias: object) -> str:
    if not isinstance(alias, str) or not ALIAS_RE.fullmatch(alias):
        raise RegistryError(
            f"invalid graph alias {alias!r}: 1-32 chars of lowercase letters, digits, '-' or '_', "
            "starting with a letter")
    return alias


def validate_graph_id(graph_id: object) -> str:
    if (not isinstance(graph_id, str) or not REGISTRY_GRAPH_ID_RE.fullmatch(graph_id)
            or not PACKAGE_GRAPH_ID_RE.fullmatch(graph_id)):
        raise RegistryError(
            f"invalid graph id {graph_id!r}: start with a letter or digit, then letters, digits, "
            "'.', '_' or '-' (no '..', at most 64 chars)")
    return graph_id


def is_valid_region(region: object) -> bool:
    """Whether *region* has the form ``validate_entry`` accepts for ``aws_region``."""
    return isinstance(region, str) and bool(_FIELD_RULES["aws_region"].fullmatch(region))


def validate_entry(entry: object) -> dict:
    """Validate a graph entry; returns a cleaned copy (unknown keys kept)."""
    if not isinstance(entry, dict):
        raise RegistryError("graph entry must be an object")
    clean = dict(entry)
    clean["graph_id"] = validate_graph_id(clean.get("graph_id"))
    for key, rule in _FIELD_RULES.items():
        val = clean.get(key) or ""
        if val and not (isinstance(val, str) and rule.fullmatch(val)):
            raise RegistryError(f"invalid {key} {val!r}")
        clean[key] = val
    if not clean["aws_region"]:
        clean["aws_region"] = DEFAULT_REGION
    ep = clean.get("endpoint_url") or ""
    if ep and not is_local_endpoint(ep):
        raise RegistryError("endpoint_url may only name a loopback endpoint (http://localhost:PORT)")
    clean["endpoint_url"] = ep
    storage = clean.get("episode_storage") or "both"
    if storage not in STORAGE_MODES:
        raise RegistryError(f"invalid episode_storage {storage!r} (one of {', '.join(STORAGE_MODES)})")
    clean["episode_storage"] = storage
    clean["supervisor"] = bool(clean.get("supervisor", True))
    if "embedding_env" in clean:
        clean["embedding_env"] = validate_embedding_env(clean["embedding_env"])
    return clean


def validate_embedding_env(value: object) -> dict:
    """Only non-secret embedding settings may be persisted for a graph: the
    configuration path plus the runtime keys installed providers declare,
    each validated by the provider that owns it."""
    from neptune_memory.embedding_providers import (
        CONFIG_ENV, EmbeddingError, persisted_env_keys, validate_runtime_env)

    if not isinstance(value, dict):
        raise RegistryError("embedding_env must be an object")
    config_path = value.get(CONFIG_ENV) if isinstance(value.get(CONFIG_ENV), str) else None
    try:
        allowed = set(persisted_env_keys(config_path))
    except EmbeddingError as exc:
        raise RegistryError(f"embedding_env: {exc}") from exc
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise RegistryError(f"embedding_env contains unsupported settings: {', '.join(unknown)}")
    if not value:
        return {}
    bad = sorted(k for k, v in value.items()
                 if not isinstance(v, str) or not v or any(c in v for c in "\r\n\0"))
    if bad:
        raise RegistryError(f"embedding_env values must be nonempty strings without control "
                            f"characters: {', '.join(bad)}")
    if CONFIG_ENV not in value or not os.path.isabs(value[CONFIG_ENV]):
        raise RegistryError(f"embedding_env requires an absolute {CONFIG_ENV} path")
    try:
        validate_runtime_env({k: v for k, v in value.items() if k != CONFIG_ENV}, config_path)
    except EmbeddingError as exc:
        raise RegistryError(f"embedding_env: {exc}") from exc
    return dict(value)


def validate_scope(scope: object) -> str:
    """Normalise a scope reference (S-…, scope/S-…, or an IRI) to ``scope/S-…``."""
    from neptune_memory.run_scope import parse_scope_id

    parsed = parse_scope_id(scope if isinstance(scope, str) else "")
    if not parsed:
        raise RegistryError(f"invalid scope {scope!r}: expected S-<8 or 12 hex> or scope/S-…")
    return parsed


# ------------------------------------------------------------------ file I/O


def _empty() -> dict:
    return {"version": CONTROL_SCHEMA_VERSION, "current_graph": "", "graphs": {},
            "bindings": {}, "harnesses": {}, "services": {}, "settings": {}}


def load() -> dict:
    """Read control.json. A missing file is an empty registry; a corrupt,
    symlinked or foreign-owned one raises — we never silently start over."""
    data, err = fsutil.read_json(paths.control_file(), own=True)
    if err:
        raise RegistryError(err)
    if data is None:
        return _empty()
    if not isinstance(data, dict):
        raise RegistryError(f"{paths.control_file()} is not a JSON object")
    version = data.get("version", CONTROL_SCHEMA_VERSION)
    if not isinstance(version, int) or version > CONTROL_SCHEMA_VERSION:
        raise RegistryError(
            f"{paths.control_file()} has schema version {version!r}; this neptune-memory "
            f"understands up to {CONTROL_SCHEMA_VERSION} — update the checkout")
    base = _empty()
    for key, val in data.items():
        if key in base or key.startswith("x-"):
            base[key] = val
    # A known key of the wrong type is corruption, not "empty": coercing it to
    # {} / "" here would be persisted by the next mutate/save and silently
    # drop the user's graphs or bindings. A MISSING key is
    # fine — _empty supplied its default above.
    for key in ("graphs", "bindings", "harnesses", "services", "settings"):
        if not isinstance(base.get(key), dict):
            raise RegistryError(
                f"{paths.control_file()} key {key!r} is corrupt (expected an object, got "
                f"{type(base.get(key)).__name__}) — fix or restore the file; nothing was changed")
    if not isinstance(base.get("current_graph"), str):
        raise RegistryError(
            f"{paths.control_file()} key 'current_graph' is corrupt (expected a string, got "
            f"{type(base.get('current_graph')).__name__}) — fix or restore the file; nothing was changed")
    return base


def save(data: dict) -> Path:
    data = dict(data)
    data["version"] = CONTROL_SCHEMA_VERSION
    return fsutil.atomic_write_json(paths.control_file(), data, own=True)


def mutate(fn, *, on_error=None, after=None):
    """Locked read → ``fn(data)`` → write. Returns fn's result.

    ``on_error`` runs when ``fn`` or the write raises, and ``after(result)``
    after a successful write; both still hold the registry lock, so a file
    change that goes with a record cannot interleave with another writer's.
    """
    with fsutil.locked(paths.control_file()):
        data = load()
        try:
            result = fn(data)
            save(data)
        except BaseException:
            if on_error is not None:
                on_error()
            raise
        if after is not None:
            after(result)
        return result


# ----------------------------------------------------------------- graph CRUD


def add_graph(alias: str, entry: dict, *, make_current: bool | None = None,
              replace: bool = False) -> dict:
    validate_alias(alias)
    clean = validate_entry(entry)
    clean.setdefault("added_at", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))

    def _apply(data):
        if alias in data["graphs"] and not replace:
            raise RegistryError(f"graph {alias!r} already exists (pass --replace to overwrite it)")
        data["graphs"][alias] = clean
        if make_current or (make_current is None and not data.get("current_graph")):
            data["current_graph"] = alias
        return clean

    return mutate(_apply)


def remove_graph(alias: str, *, force: bool = False) -> list:
    """Remove a graph. Returns ``[(directory, file_kept)]`` for the
    directories unbound with it.

    With ``force`` the directories bound to it are unbound too — their records
    dropped and their scope-id files removed (when still the recorded scope) —
    because a binding to a graph that is no longer registered fails
    :func:`resolve` for that directory instead of falling back. A file another record relies on, or one the control center
    did not write (``trust``), is kept; ``file_kept`` says so.
    """
    validate_alias(alias)
    dropped: dict = {}
    remaining: list = []
    kept: list = []

    def _apply(data):
        if alias not in data["graphs"]:
            raise RegistryError(f"no graph named {alias!r}")
        if data.get("current_graph") == alias and not force:
            raise RegistryError(f"{alias!r} is the current graph; `graph use` another first or pass --force")
        bound = [d for d, b in data["bindings"].items() if isinstance(b, dict) and b.get("graph") == alias]
        if bound and not force:
            raise RegistryError(f"{len(bound)} directories are bound to {alias!r} "
                                f"(e.g. {bound[0]}); unbind them, or pass --force to unbind them too")
        for d in bound:
            dropped[d] = data["bindings"].pop(d)
        remaining.extend(data["bindings"])
        del data["graphs"][alias]
        if data.get("current_graph") == alias:
            data["current_graph"] = ""

    def _after(_result):
        # Under the lock. A directory another remaining record also names
        # (two spellings of one directory on a case-insensitive volume) keeps
        # its file: that binding relies on it. So
        # does a file the control center did not write: `trust` recorded the
        # tmux tooling's own run state, which only the record is ours of
        #.
        keep = _dir_identities(remaining)
        for d, rec in dropped.items():
            if rec.get("trusted_existing") or _dir_identity(d) in keep:
                kept.append(d)
            elif not _remove_scope_file(d, expect_scope=str(rec.get("scope") or "")) \
                    and os.path.lexists(os.path.join(d, "neptune-memory-state", "scope-id")):
                kept.append(d)  # rewritten since the bind (nm-run-state): not ours to remove

    mutate(_apply, after=_after)
    return [(d, d in kept) for d in sorted(dropped)]


def _dir_identity(directory: str):
    """``(st_dev, st_ino)`` of *directory*, or None when it cannot be read."""
    try:
        st = os.stat(directory)
    except OSError:
        return None
    return st.st_dev, st.st_ino


def _dir_identities(directories) -> set:
    return {i for i in (_dir_identity(d) for d in directories) if i is not None}


def use_graph(alias: str) -> None:
    validate_alias(alias)

    def _apply(data):
        if alias not in data["graphs"]:
            raise RegistryError(f"no graph named {alias!r} (see `neptune-memory graph list`)")
        data["current_graph"] = alias

    mutate(_apply)


def alias_for_graph_id(data: dict, graph_id: str) -> str:
    return next((a for a, e in sorted(data.get("graphs", {}).items())
                 if isinstance(e, dict) and e.get("graph_id") == graph_id), "")


# --------------------------------------------------------- directory bindings


def _dir_key(directory: str | os.PathLike) -> str:
    return os.path.realpath(os.fspath(directory))


def _scope_file(directory: str) -> Path:
    from neptune_memory.run_scope import scope_file_path

    return Path(scope_file_path(directory))


#: Shared roots no project lives at; binding one would cover other users'
#: and every project below it.
_SHARED_ROOTS = ("/tmp", "/private/tmp", "/var/tmp", "/private/var", "/var", "/private", "/Users", "/home",
                 "/Volumes", "/opt", "/usr", "/mnt", "/media", "/srv", "/usr/local",
                 "/opt/homebrew", "/opt/local", "/System", "/System/Volumes/Data", "/Library", "/Applications")

#: macOS reaches the data volume through this firmlink prefix too.
_DARWIN_DATA = "/System/Volumes/Data"


def _too_broad(key: str) -> bool:
    """A binding covers every subdirectory, so refuse a directory that
    would cover far more than a project: ``/``, the home directory or any of
    its ancestors, a shared root, or a mounted volume's root."""
    home = os.path.realpath(os.fspath(paths.home()))
    roots = {os.path.realpath(r) for r in _SHARED_ROOTS} | set(_SHARED_ROOTS)
    if sys.platform == "darwin":
        # APFS is usually case-insensitive, and /System/Volumes/Data/Users is
        # /Users: compare the way the filesystem does.
        if key.startswith(_DARWIN_DATA + os.sep):
            key = key[len(_DARWIN_DATA):]
        key, home = key.casefold(), home.casefold()
        roots = {r.casefold() for r in roots}
    if key == os.path.realpath(os.sep) or key == home or home.startswith(key.rstrip(os.sep) + os.sep):
        return True
    if key in roots:
        return True
    # Another user's home (any direct child of a home root, macOS's shared
    # users folder included) is as broad as ours, and not ours to cover. The
    # realpaths catch hosts where /home is a link to another directory, and
    # /local/home is where some hosts link /home/<user> to.
    home_roots = {"/Users", "/home", "/local/home"}
    home_roots |= {os.path.realpath(r) for r in home_roots}
    if os.path.dirname(key) in {d.casefold() if sys.platform == "darwin" else d for d in home_roots}:
        return True
    return os.path.dirname(key) in {d.casefold() if sys.platform == "darwin" else d
                                    for d in ("/Volumes", "/mnt", "/media")}


def _require_alias(graph_alias: str) -> None:
    """Fail BEFORE any file is written when the alias is not registered."""
    try:
        known = load()["graphs"]
    except RegistryError:
        return  # mutate reports the unreadable registry itself
    if graph_alias not in known:
        raise RegistryError(f"no graph named {graph_alias!r} (see `neptune-memory graph list`)")


def bind(directory: str | os.PathLike, scope: str, graph_alias: str) -> dict:
    """Bind *directory* to (scope, graph): write the scope-id file and record it.

    The binding covers the directory's subdirectories too (:func:`binding_for`).
    """
    scope = validate_scope(scope)
    validate_alias(graph_alias)
    key = _dir_key(directory)
    # Breadth first: a shared root is refused as too broad even on a host
    # where it does not exist (/Users on Linux).
    if _too_broad(key):
        raise RegistryError(f"{key} is too broad — bind a project directory")
    if not os.path.isdir(key):
        raise RegistryError(f"{directory} is not a directory")
    _require_alias(graph_alias)
    # No content digest is recorded: binding_for compares the parsed scope,
    # which is what trust means here (A-10; an old record's "sha256" is ignored).
    rec = {"scope": scope, "graph": graph_alias,
           "bound_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    written = (scope + "\n").encode("utf-8")
    undo: list = []

    def _apply(data):
        if graph_alias not in data["graphs"]:
            raise RegistryError(f"no graph named {graph_alias!r} (see `neptune-memory graph list`)")
        # Written under the registry lock, after the alias check: a bind that
        # fails leaves no scope-id file nobody recorded.
        snap = _scope_file_snapshot(key)
        undo.append(snap)  # before the write: a write that fails part-way is undone too
        _write_scope_bytes(key, written)
        data["bindings"][key] = rec
        return rec

    def _undo():
        # Still under the lock: no other bind of
        # this directory can land between our write and this restore.
        if undo:
            _restore_scope_file(key, undo[0], written)

    return mutate(_apply, on_error=_undo)


def trust(directory: str | os.PathLike, graph_alias: str) -> dict:
    """Record an EXISTING scope-id file (written by tmux tooling) as trusted."""
    from neptune_memory.run_scope import read_scope_id

    validate_alias(graph_alias)
    key = _dir_key(directory)
    if _too_broad(key):
        raise RegistryError(f"{key} is too broad — bind a project directory")
    scope = read_scope_id(key)
    if not scope:
        raise RegistryError(f"no valid, safely-owned scope-id file in {key}")
    rec = {"scope": scope, "graph": graph_alias,
           "bound_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "trusted_existing": True}

    def _apply(data):
        if graph_alias not in data["graphs"]:
            raise RegistryError(f"no graph named {graph_alias!r}")
        data["bindings"][key] = rec
        return rec

    return mutate(_apply)


def unbind(directory: str | os.PathLike, *, remove_file: bool = True, kept: list | None = None) -> bool:
    """Drop *directory*'s binding and (unless *remove_file* is false) its
    scope-id file. A file the control center did not write (``trust``
    recorded the tmux tooling's own run state) or one another record also
    names is kept; *kept*, when given, collects those directories."""
    key = _dir_key(directory)
    removed: list = []

    def _apply(data):
        rec = data["bindings"].pop(key, None)
        return rec, list(data["bindings"])

    def _after(result):
        # Under the lock, through a descriptor of the state dir, and not when another record names the same directory
        # or the file is not ours (as remove_graph --force).
        rec, remaining = result
        if not remove_file:
            return
        if not isinstance(rec, dict):
            # Nothing was bound here: a scope-id file with no
            # record is not ours — a cloned repo's committed one, or another
            # tool's — so it is never deleted; the caller reports "not bound".
            return
        if (isinstance(rec, dict) and rec.get("trusted_existing")) or \
                _dir_identity(key) in _dir_identities(remaining):
            if kept is not None and rec is not None:
                kept.append(key)
            return
        # Only a file that still holds the recorded scope: nm-run-state may
        # have rewritten it for a tmux window since,
        # as graph remove --force already checks.
        if _remove_scope_file(key, expect_scope=str(rec.get("scope") or "")):
            removed.append(key)
        elif kept is not None and os.path.lexists(os.path.join(key, "neptune-memory-state", "scope-id")):
            kept.append(key)

    rec, _remaining = mutate(_apply, after=_after)
    return rec is not None or bool(removed)


def _open_state_dir(run_dir: str, *, create: bool) -> int:
    """A descriptor of ``<run_dir>/neptune-memory-state``: never through a
    symlink (O_NOFOLLOW), and only one owned by the current user. Every
    scope-id read, write and removal goes through it, so the directory cannot
    be swapped between a check and the change. Raises OSError."""
    from neptune_memory.run_scope import STATE_DIRNAME

    d = os.path.join(run_dir, STATE_DIRNAME)
    if create:
        try:
            os.mkdir(d, 0o700)
        except FileExistsError:
            pass
    dfd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if os.fstat(dfd).st_uid != os.getuid():
            raise fsutil.UnsafePath(f"{d} is not owned by the current user")
    except BaseException:
        os.close(dfd)
        raise
    return dfd


def _write_scope_file(run_dir: str, scope: str) -> None:
    """Same writer rules as ``bin/tmux/nm-run-state.write_state_file``."""
    _write_scope_bytes(run_dir, (scope + "\n").encode("utf-8"))


def _write_scope_bytes(run_dir: str, content: bytes, *, mode: int = 0o600) -> None:
    dfd = _open_state_dir(run_dir, create=True)
    try:
        os.fchmod(dfd, 0o700)
        _write_scope_into(dfd, content, mode)
    finally:
        os.close(dfd)


def _write_scope_into(dfd: int, content: bytes, mode: int) -> None:
    """Atomically replace ``scope-id`` in the state dir *dfd* with *content*."""
    import secrets

    from neptune_memory.run_scope import SCOPE_FILENAME

    tmp = f".{SCOPE_FILENAME}.{os.getpid()}.{secrets.token_hex(4)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
    renamed = False
    try:
        try:
            os.fchmod(fd, mode)
            os.write(fd, content)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(tmp, SCOPE_FILENAME, src_dir_fd=dfd, dst_dir_fd=dfd)
        renamed = True
        # Persist the rename too, as fsutil.atomic_write_text does: the content
        # fsync alone does not survive a crash right after the rename.
        try:
            os.fsync(dfd)
        except OSError as exc:
            if exc.errno not in fsutil._DIR_FSYNC_UNSUPPORTED:
                raise
    finally:
        if not renamed:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except OSError:
                pass


#: Largest prior scope-id file a bind keeps to put back if it fails. The
#: reader accepts at most 512 bytes; anything larger is not a scope-id.
_PRIOR_MAX_BYTES = 4096


def _read_entry(dfd: int, limit: int) -> bytes | None:
    """``scope-id``'s bytes in the state dir *dfd* when it is a regular file of
    at most *limit* bytes, else None. Never follows a symlink, never blocks."""
    from neptune_memory.run_scope import SCOPE_FILENAME

    try:
        fd = os.open(SCOPE_FILENAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        data = os.read(fd, limit + 1)
        return data if len(data) <= limit else None
    except OSError:
        return None
    finally:
        os.close(fd)


def _scope_file_snapshot(run_dir: str) -> tuple:
    """What a bind is about to replace, so a failed bind can put it back
    exactly: ``(state dir existed, None | (bytes, mode))``.

    Refuses (RegistryError) an existing entry it could not put back exactly —
    one that is not a regular file the user owns (a symlink, FIFO, directory)
    or is too large to be a scope-id file. Replacing such an entry and then
    failing would turn an ``untrusted`` stop into inheritance. When the state dir cannot be opened at all, the writer that
    follows raises the same error.
    """
    from neptune_memory.run_scope import SCOPE_FILENAME, STATE_DIRNAME

    d = os.path.join(run_dir, STATE_DIRNAME)
    existed = os.path.lexists(d)
    try:
        dfd = _open_state_dir(run_dir, create=False)
    except OSError:
        return existed, None
    try:
        name = os.path.join(d, SCOPE_FILENAME)
        try:
            st = os.stat(SCOPE_FILENAME, dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError:
            return existed, None
        except OSError as exc:
            raise RegistryError(f"cannot read {name}: {exc.strerror or exc}") from exc
        if not stat.S_ISREG(st.st_mode):
            raise RegistryError(f"{name} is not a regular file — remove it, then bind again")
        if st.st_uid != os.getuid():
            raise RegistryError(f"{name} is not owned by you — remove it, then bind again")
        data = _read_entry(dfd, _PRIOR_MAX_BYTES)
        if data is None:
            raise RegistryError(f"{name} is not a readable scope-id file (larger than "
                                f"{_PRIOR_MAX_BYTES} bytes?) — remove it, then bind again")
        return existed, (data, stat.S_IMODE(st.st_mode))
    finally:
        os.close(dfd)


def _restore_scope_file(run_dir: str, snap: tuple, written: bytes) -> None:
    """Undo a failed bind's scope-id write: the prior file back (content and
    mode), or ours removed (and the state dir, when the bind created it).

    Only our own write is undone: the file must still hold exactly *written*.
    Everything goes through a descriptor of the state dir. Best effort; never
    raises.
    """
    from neptune_memory.run_scope import SCOPE_FILENAME, STATE_DIRNAME

    existed, prior = snap
    try:
        dfd = _open_state_dir(run_dir, create=False)
    except OSError:
        return
    try:
        if _read_entry(dfd, _PRIOR_MAX_BYTES) == written:
            if prior is not None:
                _write_scope_into(dfd, prior[0], prior[1])
                return
            os.unlink(SCOPE_FILENAME, dir_fd=dfd)
    except OSError:
        return
    finally:
        os.close(dfd)
    if not existed:
        try:
            os.rmdir(os.path.join(run_dir, STATE_DIRNAME))  # only an empty dir; never through a symlink
        except OSError:
            pass


def _remove_scope_file(run_dir: str, *, expect_scope: str | None = None) -> bool:
    """Remove ``<run_dir>/neptune-memory-state/scope-id`` through a descriptor
    of the state dir — a path swapped for a symlink is never followed — and
    only a regular file; with *expect_scope*, only one that still parses to
    it (one changed since then reads ``untrusted``). Returns whether it was
    removed. Never raises."""
    from neptune_memory.run_scope import SCOPE_FILENAME, parse_scope_id

    if expect_scope == "":
        return False
    try:
        dfd = _open_state_dir(run_dir, create=False)
    except OSError:
        return False
    try:
        if expect_scope is not None:
            data = _read_entry(dfd, 512)
            # Both sides canonical: a legacy or hand-edited record (`S-x`,
            # uppercase hex) still matches the file it wrote.
            want = parse_scope_id(expect_scope)
            if data is None or want is None or parse_scope_id(data.decode("utf-8", "replace")) != want:
                return False
        elif not stat.S_ISREG(os.stat(SCOPE_FILENAME, dir_fd=dfd, follow_symlinks=False).st_mode):
            return False
        os.unlink(SCOPE_FILENAME, dir_fd=dfd)
        return True
    except OSError:
        return False
    finally:
        os.close(dfd)


@dataclass
class Binding:
    """The trusted binding for a directory, or why there is none.

    ``directory`` is the RECORDED directory that decided (the queried one
    itself, or the ancestor whose binding covers it); ``queried`` is the
    directory that was asked about, so callers can print "(via …)".
    """

    directory: str
    scope: str = ""
    graph: str = ""
    state: str = "unbound"  # bound | unbound | untrusted | changed
    queried: str = ""

    @property
    def bound(self) -> bool:
        return self.state == "bound"

    @property
    def inherited(self) -> bool:
        """True when an ancestor's record decided (not the queried dir's own)."""
        return bool(self.queried) and self.queried != self.directory


def binding_for(directory: str | os.PathLike, data: dict | None = None) -> Binding:
    """The TOFU check, covering subdirectories.

    Walk from *directory* up to ``/``. At each level:

    * a control.json record for that exact directory decides, with the TOFU
      rule — its scope-id file must parse to the recorded scope (``bound``),
      else ``changed`` (OFF);
    * otherwise a ``neptune-memory-state/scope-id`` entry nobody recorded
      stops the walk as ``untrusted`` (OFF). A nested repository that ships its
      own scope-id therefore never inherits its parent's scope — fail closed,
      even when that file cannot be read;
    * otherwise go up one level.
    """
    from neptune_memory.run_scope import STATE_DIRNAME, parse_scope_id, read_scope_id, scope_file_path

    queried = _dir_key(directory)
    try:
        reg = data if data is not None else load()
    except RegistryError:
        return Binding(queried, state="unbound", queried=queried)
    bindings = reg.get("bindings", {})
    bindings = bindings if isinstance(bindings, dict) else {}
    cur = queried
    while True:
        rec = bindings.get(cur)
        if isinstance(rec, dict):
            file_scope = read_scope_id(cur) or ""
            graph = str(rec.get("graph") or "")
            # Both sides canonical, as unbind compares them: a legacy or
            # hand-edited record (`S-x`, uppercase hex) is the same scope; one
            # that does not parse is changed.
            if not file_scope or file_scope != parse_scope_id(rec.get("scope")):
                return Binding(cur, scope=file_scope, graph=graph, state="changed", queried=queried)
            return Binding(cur, scope=file_scope, graph=graph, state="bound", queried=queried)
        state_dir = os.path.join(cur, STATE_DIRNAME)
        if os.path.islink(state_dir) or (os.path.lexists(state_dir) and not os.path.isdir(state_dir)):
            # A real state dir is always a directory; a symlink or a file in its
            # place is planted, and stops the walk (fail closed).
            return Binding(cur, state="untrusted" if cur != queried else "unbound", queried=queried)
        if os.path.lexists(scope_file_path(cur)):
            file_scope = read_scope_id(cur) or ""
            return Binding(cur, scope=file_scope, state="untrusted" if file_scope or cur != queried
                           else "unbound", queried=queried)
        parent = os.path.dirname(cur)
        if parent == cur:
            return Binding(queried, state="unbound", queried=queried)
        cur = parent


# ---------------------------------------------------------------- resolution


@dataclass
class Resolved:
    """The graph a spawn will use and why."""

    source: str  # flag | env-alias | env-id | binding | current | none
    alias: str = ""
    entry: dict = field(default_factory=dict)
    error: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.entry.get("graph_id")) and not self.error

    def describe(self) -> str:
        if self.error:
            return self.error
        if not self.ok:
            return "no graph configured — run `neptune-memory setup` (or `neptune-memory graph add`)"
        gid = self.entry.get("graph_id")
        label = f"{self.alias} ({gid})" if self.alias else str(gid)
        why = {
            "flag": "the --graph flag",
            "env-alias": "NEPTUNE_MEMORY_GRAPH",
            "env-id": "NEPTUNE_GRAPH_ID in the environment",
            "binding": "this directory's binding",
            "current": "the current graph",
        }.get(self.source, self.source)
        return f"{label} — from {why}"


#: A task id as worker-loop exports it (``T-<8 or 12 hex>``, optionally
#: ``task/``- or IRI-prefixed). Backfill v2's deterministic task ids are
#: 12 hex.
_TASK_ID_RE = re.compile(r"(?:(?:https?://[^/\s]+/)?task/)?T-[0-9a-f]{8}(?:[0-9a-f]{4})?")
#: Most parent hops walked looking for worker-loop (worker-loop → kiro-cli →
#: kiro-cli-chat → shell → launcher is five).
_WORKER_ANCESTRY_DEPTH = 24


_PYTHON_RE = re.compile(r"python(\d+(\.\d+)*)?", re.IGNORECASE)
#: glibc and musl dynamic loaders. A Python started through its loader shows
#: the loader first: ``/lib64/ld-linux-x86-64.so.2 --library-path <dir>
#: <python> <script> …`` (found on build-fleet interpreters).
_LOADER_RE = re.compile(r"ld-linux(?:-[a-z0-9_-]+)?\.so\.\d+|ld64\.so\.\d+|ld-musl-[a-z0-9_-]+\.so\.\d+"
                        r"|ld\.so(?:\.\d+)?")
#: Loader options that take a value, and the one flag that does not. Any other
#: option (``--list``, ``--verify``, …) does not run the program the way a
#: worker runs, so the argv is not a worker's.
_LOADER_VALUE_OPTS = frozenset({"--library-path", "--inhibit-rpath", "--audit", "--preload", "--argv0",
                                "--glibc-hwcaps-prepend", "--glibc-hwcaps-mask"})
_LOADER_FLAG_OPTS = frozenset({"--inhibit-cache"})


def _strip_loader(argv: list) -> list:
    """*argv* without a leading dynamic loader and its options (else unchanged)."""
    if not argv or not os.path.isabs(argv[0]) or not _LOADER_RE.fullmatch(os.path.basename(argv[0])):
        return argv
    i = 1
    while i < len(argv) and argv[i].startswith("--"):
        opt, eq, _value = argv[i].partition("=")
        if opt in _LOADER_VALUE_OPTS:
            i += 1 if eq else 2
        elif opt in _LOADER_FLAG_OPTS and not eq:
            i += 1
        else:
            return []
    return argv[i:]


def _is_worker_loop_argv(argv: list) -> bool:
    """``[python…, <checkout>/bin/worker-loop, …]`` — how worker-supervisor
    starts it — and nothing looser: ``vim bin/worker-loop`` or
    ``sh x worker-loop`` is not a worker. An
    interpreter started through its dynamic loader counts as that interpreter.
    """
    argv = _strip_loader(list(argv or []))
    # python, python3, python3.12 — and macOS framework builds, which re-exec
    # as .../Python.app/Contents/MacOS/Python (found on a real worker).
    if len(argv) < 2 or not _PYTHON_RE.fullmatch(os.path.basename(argv[0])):
        return False
    script = argv[1]
    if not os.path.isabs(script):
        return False
    real = os.path.realpath(script)
    if os.path.basename(real) != "worker-loop" or not os.path.isfile(real):
        return False
    return paths.is_checkout(Path(os.path.dirname(os.path.dirname(real))))


def worker_ancestor(start_pid: int | None = None) -> bool:
    """Whether a ``bin/worker-loop`` process is an ancestor of *start_pid*
    (default: our parent). Unknown ancestry is ``False``. Never raises."""
    try:
        from neptune_memory import procinfo

        pid = os.getppid() if start_pid is None else int(start_pid)
        seen: set = set()
        for _ in range(_WORKER_ANCESTRY_DEPTH):
            if pid <= 1 or pid in seen:
                return False
            seen.add(pid)
            if _is_worker_loop_argv(procinfo.argv(pid)):
                return True
            pid, _comm = procinfo.parent_and_comm(pid)
    except Exception:
        return False
    return False


def worker_context(environ, *, harness: str = "", ancestry=None) -> bool:
    """A supervisor-dispatched worker turn.

    Manual CLI use (no *harness*): ``NEPTUNE_TASK_ID`` set — today's contract.
    A harness launch: the variable alone is ambient state a shell
    started from a worker pane, or an exported test value, also carries, so it
    must be a well-formed task id AND ``worker-loop`` must be among the
    launcher's ancestors (*ancestry*, default :func:`worker_ancestor`).
    """
    task = (environ.get("NEPTUNE_TASK_ID") or "").strip()
    if not task:
        return False
    if not harness:
        return True
    if not _TASK_ID_RE.fullmatch(task):
        return False
    return bool((ancestry or worker_ancestor)())


def _passthrough_entry(reg: dict | None, env_id: str, alias: str) -> dict:
    """A passthrough entry; carries the registry entry for that graph id (if
    any) so envbuild can tell a matching bucket/endpoint from a leftover one."""
    entry = {"graph_id": env_id, "passthrough": True}
    if reg is not None and alias:
        try:
            entry["registry_entry"] = validate_entry(reg["graphs"].get(alias) or {})
        except RegistryError:
            pass
    return entry


def resolve(*, flag_alias: str = "", cwd: str | None = None, environ=None,
            data: dict | None = None, harness: str = "", worker: bool | None = None) -> Resolved:
    """Apply the precedence rule (module docstring). Never raises.

    *worker*: the caller's already-made :func:`worker_context` decision
    (``None``: decide here)."""
    env = os.environ if environ is None else environ
    reg_error = ""
    try:
        reg = data if data is not None else load()
    except RegistryError as exc:
        reg, reg_error = None, str(exc)

    def _by_alias(alias: str, source: str) -> Resolved:
        if reg is None:
            return Resolved(source, alias, {}, f"cannot read the control registry: {reg_error}")
        if not ALIAS_RE.fullmatch(alias or ""):
            return Resolved(source, alias, {}, f"{alias!r} is not a valid graph alias")
        entry = reg["graphs"].get(alias)
        if not entry:
            return Resolved(source, alias, {}, f"graph {alias!r} is not registered "
                                                "(see `neptune-memory graph list`)")
        try:
            return Resolved(source, alias, validate_entry(entry))
        except RegistryError as exc:
            return Resolved(source, alias, {}, f"graph {alias!r} is invalid in the registry: {exc}")

    if flag_alias:
        return _by_alias(flag_alias, "flag")
    if worker is None:
        worker = worker_context(env, harness=harness) if harness else False
    if not harness or worker:
        env_alias = (env.get("NEPTUNE_MEMORY_GRAPH") or "").strip()
        if env_alias:
            return _by_alias(env_alias, "env-alias")
        env_id = (env.get("NEPTUNE_GRAPH_ID") or "").strip()
        if env_id:
            if not PACKAGE_GRAPH_ID_RE.fullmatch(env_id):
                return Resolved("env-id", "", {}, "NEPTUNE_GRAPH_ID in the environment is malformed")
            alias = alias_for_graph_id(reg, env_id) if reg is not None else ""
            return Resolved("env-id", alias, _passthrough_entry(reg, env_id, alias))
    if reg is None:
        return Resolved("none", "", {}, f"cannot read the control registry: {reg_error}")
    if not cwd:
        try:
            cwd = os.getcwd()
        except OSError:
            # A deleted working directory has no binding: resolve it as
            # unbound (hooks then do nothing there), never raise.
            cwd = ""
    b = binding_for(cwd, reg) if cwd else Binding("", state="unbound", queried="")
    if b.bound and b.graph:
        return _by_alias(b.graph, "binding")
    if reg.get("current_graph"):
        return _by_alias(reg["current_graph"], "current")
    return Resolved("none")


def resolve_scope(cwd: str, environ, res: Resolved, data: dict | None = None, *,
                  harness: str = "", worker: bool | None = None) -> str:
    """The scope a turn in *cwd* belongs to, under *res*'s graph, or ``""``.

    Worker turns (:func:`worker_context`) use their run scope
    (``NEPTUNE_MEMORY_SCOPE_ID``). Everything else needs a TRUSTED binding
    covering this directory (:func:`binding_for`: its own or the nearest
    recorded ancestor's) whose graph is the graph this spawn resolved — a
    scope belongs to one graph, and filing a turn under a scope of another
    graph would leave the episode unscoped there.
    """
    from neptune_memory.run_scope import parse_scope_id

    if worker is None:
        worker = worker_context(environ, harness=harness)
    if worker:
        return parse_scope_id(environ.get("NEPTUNE_MEMORY_SCOPE_ID", "")) or ""
    b = binding_for(cwd, data)
    if not b.bound:
        return ""
    if res.alias and b.graph and b.graph != res.alias:
        return ""
    if not res.alias and res.source == "env-id":
        return ""
    return b.scope


# ------------------------------------------------------------ harness records


def harness_optouts(data: dict) -> list:
    """Harnesses the user removed or ignored: auto-bind never (re)adds these."""
    raw = data.get("settings", {}).get("harness_optout")
    return sorted({n for n in raw if isinstance(n, str)}) if isinstance(raw, list) else []


def _set_optout(data: dict, name: str, on: bool) -> None:
    names = set(harness_optouts(data))
    (names.add if on else names.discard)(name)
    data["settings"]["harness_optout"] = sorted(names)


def set_harness_optout(name: str, on: bool) -> None:
    mutate(lambda data: _set_optout(data, name, on))


def record_harness(name: str, record: dict) -> None:
    """Record what an install added. Installing is consent: clears any opt-out."""
    update_harness(name, lambda _cur: dict(record))


def update_harness(name: str, fn) -> dict:
    """One LOCKED read-modify-write of ``harnesses[name]``.

    *fn* gets a copy of the current record (``{}`` when there is none) and
    returns the new one, so an adapter merges into what is on disk NOW, not
    into a snapshot read before another process (the daemon tick, a second
    ``harness install``) recorded its own target. Like :func:`record_harness`
    it clears the opt-out. Returns the record written.
    """
    def _apply(data):
        cur = data["harnesses"].get(name)
        rec = dict(fn(copy.deepcopy(cur) if isinstance(cur, dict) else {}) or {})
        rec.setdefault("installed_at", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        data["harnesses"][name] = rec
        _set_optout(data, name, False)
        return rec

    return mutate(_apply)


def forget_harness(name: str, *, optout: bool = True) -> dict:
    """Drop a harness record. By default this is the user removing the
    binding, so it also records an opt-out that auto-bind honors."""
    def _apply(data):
        rec = data["harnesses"].pop(name, {}) or {}
        if optout:
            _set_optout(data, name, True)
        return rec

    return mutate(_apply)


def harness_record(name: str) -> dict:
    try:
        return dict(load()["harnesses"].get(name) or {})
    except RegistryError:
        return {}
