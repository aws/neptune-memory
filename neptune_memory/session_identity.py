# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unified session identity: the single resolver and writer (USI design v10.1).

Design: features/unified-session-identity.md (Layer 1, 1b, Layout).
Model:  features/tlaplus/StagingPoolId_v1.tla (ProcUsesEntrySession,
        SessionDomain), features/TOOLTRAP/HookPipeline.tla (HookSession).

Every consumer resolves the session through this module; hand-copied
resolvers are not allowed (that is how F2 and F6 happened).

  * read_session_id(cwd)    file > None             read-only consumers
  * require_session_id(cwd) file > violation        MCP server, stop hook,
                                                    episodes, capture
  * write_session_file(cwd, sid)                    launchers and bin/setup only

The file is the ONE copy: there is no session env var and no
session in any agent config. NEPTUNE_MEMORY_SESSION_ID is never read here.

There is no generate-and-persist fallback: the state-dir file is a launch
requirement. Consumers never create a session; a missing id is
a SessionContractViolation (logged with the run directory, emitted as
telemetry), and the caller skips its write instead of creating an orphan.

The supervisor and worker-loop are not agents: they never call
require_session_id.

Layout: {cwd}/neptune-memory-state/session-id (one per run directory, no
{agent} segment), directory mode 0o700, never followed through a symlink
(CN-034). The file holds the IRI form "session/s-{hex}"; readers accept the
IRI or the bare short id, 8-hex (generated) or 12-hex (derived).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import shlex
import stat as _stat
from pathlib import Path

__all__ = [
    "STATE_DIR_NAME",
    "SessionContractViolation",
    "agent_segment",
    "agent_state_dir",
    "derive_session_id",
    "mint_session_id",
    "read_session_id",
    "require_session_id",
    "session_file",
    "short_id",
    "state_dir",
    "to_iri",
    "valid_agent_segment",
    "valid_session_id",
    "valid_state_file_id",
    "write_session_file",
    "pin_session_id",
    "pinned_session_id",
]

_LOG = logging.getLogger("neptune_memory")

STATE_DIR_NAME = "neptune-memory-state"
_FILE_NAME = "session-id"
_DIR_MODE = 0o700
_FILE_MODE = 0o600
_MAX_READ = 512

# Short id: "s-" plus a path-safe token. Generated ids are 8 hex, derived ids
# 12 hex; the token is only required to be a single safe path/glob segment
# because it keys tooltrap JSONL and episode filenames.
_SHORT_RE = re.compile(r"^s-[A-Za-z0-9]{1,32}$")
# The state file holds only launcher-minted ids: 12 hex (mint_session_id) or
# 8 hex (older fleet entries). Same rule as nm-run-state's SESSION_RE, so the
# one writer and every reader agree. Host payload ids
# (KiRoom and other hosts) keep the looser _SHORT_RE.
_FILE_RE = re.compile(r"^s-(?:[0-9a-f]{12}|[0-9a-f]{8})$")
# {agent} scratch segment (F5): one sanitized path segment, else "default".
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class SessionContractViolation(RuntimeError):
    """No session id in the state file for an agent process.

    The launcher contract (Layer 1) guarantees the state file before any agent
    process starts; this means a launcher or bin/setup did not run.
    """

    def __init__(self, cwd: str | None):
        self.cwd = cwd
        # Quoted, so a folder name with a space, ';' or '$(...)' stays one
        # --target argument when the command is copied into a shell.
        folder = shlex.quote(cwd) if cwd else "<that folder>"
        super().__init__(
            f"no NeptuneMemory session id in "
            f"{cwd or '<cwd unknown>'}/{STATE_DIR_NAME}/{_FILE_NAME}; "
            f"run bin/setup --session-only --target {folder} "
            "(session file is a launch requirement)")


# ── id forms ──────────────────────────────────────────────────────────

def short_id(value: str) -> str:
    """'session/s-x' or 's-x' -> 's-x' (whitespace stripped)."""
    value = value.strip()
    return value.rsplit("/", 1)[-1] if "/" in value else value


def to_iri(value: str) -> str:
    """'s-x' or 'session/s-x' -> 'session/s-x'."""
    return f"session/{short_id(value)}"


def valid_session_id(value: str | None) -> bool:
    """True for 's-{token}' or 'session/s-{token}' (a single safe segment)."""
    if not value:
        return False
    v = value.strip()
    if "/" in v:
        prefix, _, rest = v.rpartition("/")
        if prefix != "session":
            return False
        v = rest
    return bool(_SHORT_RE.match(v))


def valid_state_file_id(value: str | None) -> bool:
    """True for a launcher id the state file may hold: 's-{8 or 12 hex}' or
    'session/s-{8 or 12 hex}'. Stricter than valid_session_id."""
    if not valid_session_id(value):
        return False
    return bool(_FILE_RE.match(short_id(value)))


def mint_session_id() -> str:
    """A fresh 'session/s-{hex12}'. Launchers only, under their store's lock.

    12 hex (48 bits), as mainline: 8 hex reaches ~1% collision
    odds by ~9k sessions, which would merge two sessions' episode chains.
    Readers accept 8 and 12."""
    return f"session/s-{secrets.token_hex(6)}"


def derive_session_id(key: str | None) -> str | None:
    """Host-key derivation (KiroCrew, KiRoom): 'session/s-{sha256(key)[:12]}'.

    Empty key -> None (never a generated session). The cross-language contract
    is test/fixtures/session-derivation-vectors.json.
    """
    if not key:
        return None
    return f"session/s-{hashlib.sha256(key.encode('utf-8')).hexdigest()[:12]}"


# ── layout ────────────────────────────────────────────────────────────

def _cwd(cwd: str | os.PathLike | None) -> str | None:
    if cwd is not None:
        return os.fspath(cwd)
    try:
        return os.getcwd()
    except OSError:
        return None


def state_dir(cwd: str | os.PathLike | None = None) -> Path | None:
    base = _cwd(cwd)
    return Path(base) / STATE_DIR_NAME if base is not None else None


def session_file(cwd: str | os.PathLike | None = None) -> Path | None:
    d = state_dir(cwd)
    return d / _FILE_NAME if d is not None else None


def valid_agent_segment(name: str | None) -> bool:
    """True for a NEPTUNE_MEMORY_AGENT value agent_segment() keeps: one safe
    path segment."""
    return bool(name) and bool(_SEGMENT_RE.match(name)) and name not in (".", "..")


def agent_segment() -> str:
    """NEPTUNE_MEMORY_AGENT as one sanitized segment, else 'default' (F5).

    Never raises: an unusable value is logged and treated as 'default'.
    """
    raw = os.environ.get("NEPTUNE_MEMORY_AGENT")
    if not raw:
        return "default"
    if valid_agent_segment(raw):
        return raw
    _LOG.warning("NEPTUNE_MEMORY_AGENT %r is not a single path segment; using 'default'", raw)
    return "default"


def agent_state_dir(cwd: str | os.PathLike | None = None) -> Path | None:
    """{cwd}/neptune-memory-state/{agent}/ for per-hook scratch state."""
    d = state_dir(cwd)
    return d / agent_segment() if d is not None else None


# ── read ──────────────────────────────────────────────────────────────

def _read_disk(cwd: str | None) -> str | None:
    d = state_dir(cwd)
    if d is None:
        return None
    try:
        dfd = os.open(str(d), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None  # absent, or a symlink (CN-034)
    try:
        # The directory too (REVIEW minor): ours, and no one else can swap
        # session-id inside it (nm-run-state creates it 0700).
        dst = os.fstat(dfd)
        if dst.st_uid != os.getuid() or dst.st_mode & (_stat.S_IWGRP | _stat.S_IWOTH):
            _LOG.warning("ignoring session file in unsafe directory %s (uid %d, mode %o; "
                         "a launch or bin/setup run repairs our own dir to 0700)",
                         d, dst.st_uid, _stat.S_IMODE(dst.st_mode))
            return None
        # O_NONBLOCK: O_NOFOLLOW does not exclude a FIFO, whose open would
        # block every consumer until a writer appears.
        fd = os.open(_FILE_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=dfd)
    except OSError:
        return None
    finally:
        os.close(dfd)
    try:
        st = os.fstat(fd)
        # A regular file of ours that no one else can write (nm-run-state
        # writes 0600); anything else is never trusted as the session.
        if (not _stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or st.st_mode & (_stat.S_IWGRP | _stat.S_IWOTH)):
            _LOG.warning("ignoring unsafe session file in %s", d)
            return None
        data = os.read(fd, _MAX_READ).decode("utf-8", errors="replace").strip()
    except OSError:
        return None
    finally:
        os.close(fd)
    if not valid_state_file_id(data):
        if data:
            _LOG.warning("ignoring malformed session file in %s", d)
        return None
    return short_id(data)


_pinned: str | None = None  # short id a host caller pinned (capture, stop hook)


def pin_session_id(sid: str | None) -> None:
    """Pin this process's session (None clears it): for a caller whose run
    directory is not the process cwd (capture's payload session, the stop
    hook's payload cwd). Episodes read it before the cwd file, so local
    storage needs no graph client. graph.pin_session_id also sets it."""
    global _pinned
    _pinned = short_id(sid) if sid else None


def pinned_session_id() -> str | None:
    return _pinned


def read_session_id(cwd: str | os.PathLike | None = None) -> str | None:
    """The state file, else None. Returns the short id. Never creates anything."""
    return _read_disk(_cwd(cwd))


def require_session_id(cwd: str | os.PathLike | None = None, *,
                       component: str = "server") -> str:
    """The state file, else SessionContractViolation. Returns the short id.

    On violation: logs the run directory and emits a telemetry event; creates
    no file and no session.
    """
    base = _cwd(cwd)
    sid = read_session_id(base)
    if sid:
        return sid
    _LOG.error("session contract violation: no session id for run dir %s", base)
    try:  # telemetry must never break the caller
        from neptune_memory import telemetry
        telemetry.emit("SessionContractViolation", 0, "error",
                       error_type="validation_error", component=component,
                       properties={"run_dir": base or ""})
    except Exception:  # noqa: BLE001
        pass
    raise SessionContractViolation(base)


# ── write (launchers and bin/setup only) ──────────────────────────────

def _nm_run_state() -> str:
    """The one writer: bin/tmux/nm-run-state beside this package, else the
    installed copy in ~/.neptune-memory/bin."""
    here = Path(__file__).resolve().parent.parent / "bin" / "tmux" / "nm-run-state"
    if here.is_file():
        return str(here)
    inst = Path.home() / ".neptune-memory" / "bin" / "nm-run-state"
    if inst.is_file():
        return str(inst)
    raise OSError("nm-run-state not found (run bin/tmux/install)")


_writer_mod = None


def _writer():
    """Load the one writer (nm-run-state, stdlib only) as a module, once."""
    global _writer_mod
    if _writer_mod is None:
        import importlib.machinery
        import importlib.util
        path = _nm_run_state()
        loader = importlib.machinery.SourceFileLoader("_nm_run_state", path)
        spec = importlib.util.spec_from_loader("_nm_run_state", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        _writer_mod = mod
    return _writer_mod


def write_session_file(cwd: str | os.PathLike, session_id: str) -> Path:
    """Write {cwd}/neptune-memory-state/session-id through the ONE writer,
    ``nm-run-state session-id --session`` (Layer 1, T-UNIT-20), run
    in-process (same code as the launchers' command line).

    The writer creates the state dir 0o700, refuses a symlinked dir, never
    follows a symlinked file (renames over it), and renames a fsynced temp
    file over session-id (readers see the old or the new value, never a
    partial one). Raises ValueError for a malformed id (writer exit 3) and
    OSError when the path is unsafe or unwritable (any other non-zero exit).
    """
    import contextlib
    import io
    if not valid_state_file_id(session_id):
        raise ValueError(f"malformed session id {session_id!r}")
    d = state_dir(cwd)
    assert d is not None
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        try:
            rc = _writer().main(["session-id", "--dir", str(Path(cwd)),
                                 "--session", to_iri(session_id)])
        except SystemExit as e:  # argparse usage error
            rc = e.code if isinstance(e.code, int) else 2
    if rc == 3:
        raise ValueError(err.getvalue().strip() or f"malformed session id {session_id!r}")
    if rc != 0:
        raise OSError(err.getvalue().strip() or f"nm-run-state exited {rc}")
    return d / _FILE_NAME
