# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 local notifications: the one sender (design C25, §5.4; R38).

Every v2 path that tells the owner something (``step``, ``status``, and later
the gate and settle) calls :func:`notify_local`. It appends one redacted event
to two local files, nothing else:

* the project's outbox ``~/.local/share/neptune-memory/backfill-notify/<graph-key>/<scope-hex>.jsonl``
  (per graph, :func:`graph_key`),
  which the KiroCrew app pushes to the bell
  (``integrations/kirocrew/backend/backfill_notify.py``) and the context
  hook prints to an agent of that project only (:func:`take_hook_notices`,
  design §5.1 Delivery);
* ``~/.local/share/neptune-memory/backfill.jsonl``, the backfill log.

On a tmux host (``NEPTUNE_TMUX_SESSION`` set) a notice that needs a person,
or the end of a run, is also shown with ``tmux display-message`` and rings
the bell once (:func:`tmux_deliver`). Every reader delivers the outbox
``text`` unchanged.

Both are created 0600 under a 0700 directory and opened with ``O_NOFOLLOW``,
so a planted symlink fails the write instead of being followed.

The text comes only from :data:`TEMPLATES` (a closed set); values are cut,
put on one line and their link, code and HTML markdown escaped, then the
whole line is redacted. A tool's error text or a task outcome is never a
template, so an injected "ignore previous instructions" cannot reach the
owner verbatim.

Redaction: this is local operator text, not harvested text, so the row 31
fail-closed rule does not apply: the harvested-text redactor runs
when it can, and the regex-only worker-log redactor runs when the scanner is
missing. An event is never dropped for want of a scanner: it is the owner's
only signal.

@module neptune_memory.backfill.notify
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import re
import stat
import string
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Optional

#: The closed set of owner messages (design §5.4 "Messages", R15, R32, R36).
TEMPLATES = {
    "started": "Backfill for {project} started: reading {n} sources.",
    "source-done": "{source} in {project} is done: {k} of {k} items read.",
    "paused": "{source} in {project} is paused: {reason}.",
    "run-done": "Backfill for {project} is done: {n} sources, {m} items.",
    "run-paused": ("Backfill for {project} finished with {b} of {n} sources paused; "
                   "run the status command for the next step."),
    "needs-migration": ("Backfill for {project} did not start: this project needs to be moved "
                        "to the new backfill first."),
    "consent-expired": ("Backfill for {project} did not start: the owner's go-ahead for this "
                        "backfill has expired; start it again from the project."),
    "over-budget": ("Backfill for {project} has been running for too long, so it was stopped. "
                    "Run the status command for the next step."),
    # The daily sync job (``step --scheduled``, R43): exit 3 and exit 4 of a
    # terminal run, which the job turns into 0 (``step.scheduled_result``).
    "sync-held": ("The daily sync for {project} did not start: it needs a person. Run the "
                  "status command for the next step."),
    "sync-signin": ("The daily sync for {project} did not start: a sign-in on this computer "
                    "failed. Sign in again, then run the status command for the next step."),
    # Exit 3 with the worker down or too old: the status command names no next
    # step, so the notice is ``step.SCHEDULED_HELD_OPENING`` plus the step's
    # own line (``step.SCHEDULED_HELD_KIND``; test_bf2_owner_text pins both).
    "sync-held-no-worker": ("The daily sync for {project} needs a person. The background "
                            "worker is not running on this computer, so the backfill did not "
                            "start. Start the NeptuneMemory background worker, then run this "
                            "again."),
    "sync-held-worker-app": ("The daily sync for {project} needs a person. Backfill for "
                             "{project} is queued. Press Diagnose on the NeptuneMemory app "
                             "page; it restarts the background worker."),
    "sync-held-worker-old": ("The daily sync for {project} needs a person. The background "
                             "worker on this computer is from an older version of NeptuneMemory "
                             "that cannot run the backfill, so the backfill did not start. "
                             "Restart the NeptuneMemory background worker, then run this "
                             "again."),
    # Exit 2 for a missing or expired go-ahead (R32): the job exits 0 and keeps
    # polling, so it goes on by itself once the owner gives the go-ahead again.
    "sync-consent": ("The daily sync for {project} did not start: the owner's go-ahead for "
                     "this backfill is missing or has expired. Give it again with 'Bootstrap a "
                     "project into NeptuneMemory' in the project chat; the daily sync goes on "
                     "by itself after that."),
}

_MAX_VALUE = 200
#: Markdown the KiroCrew bell would render in a value: links, images, code
#: and HTML. ``#`` is not here: it makes a heading only at the start of a
#: line, so :func:`render` escapes a leading one only. ``_``,
#: ``*`` and ``|`` are not here either: project keys hold ``_``, and the
#: context hook and tmux show the text as is, so an owner read ``bf2\\_e2e``.
#: On the bell they can at most emphasise a word; a one-line
#: notice cannot make a table.
_MD = re.compile(r"([\\`{}\[\]()<>!])")

#: The project's own name when this computer knows none (E-A1).
NO_NAME = "this project"
#: A scope id in any form a caller holds one (full IRI, ``scope/S-...``, bare).
_SCOPE_ID = re.compile(r"(?:^|/)S-[0-9a-f]{8}(?:[0-9a-f]{4})?$")


def fields(kind: str) -> list[str]:
    """The placeholders template ``kind`` needs, in order."""
    return [f for _, f, _, _ in string.Formatter().parse(TEMPLATES[kind]) if f]


def _clean(value) -> str:
    text = " ".join(str(value).split())[:_MAX_VALUE]
    return _MD.sub(r"\\\1", text)


def project_name(scope_iri: str, known: str = "", home: Optional[Path] = None) -> str:
    """How an owner line names the project of ``scope_iri`` (E-A1).

    ``known`` (a caller's project key) when it is a name, else the key ``pin``
    remembered in this computer's local status file, else :data:`NO_NAME`.
    Never the scope id: owners read the project's key, and the id goes to
    stderr only. Never raises.
    """
    if known and not _SCOPE_ID.search(str(known)):
        return str(known)
    try:
        from neptune_memory.backfill import local_status
        key = (local_status.read(scope_iri, home) or {}).get("project_key")
    except Exception:  # noqa: BLE001 — no readable file (or no hex scope): no name
        key = None
    if isinstance(key, str) and key.strip() and not _SCOPE_ID.search(key):
        return key
    return NO_NAME


def render(kind: str, **values) -> str:
    """One owner line from a template; refuses an unknown kind or a missing field.

    A ``project`` value that is a scope id, or empty, is shown as
    :data:`NO_NAME` (E-A1: an owner never sees a graph id); callers name the
    project with :func:`project_name`.
    """
    if kind not in TEMPLATES:
        raise ValueError(f"unknown notify template {kind!r}")
    need = fields(kind)
    missing = [f for f in need if f not in values]
    if missing:
        raise ValueError(f"notify template {kind!r} needs {missing}")
    vals = dict(values)
    if "project" in need and (not str(vals["project"]).strip()
                              or _SCOPE_ID.search(str(vals["project"]).strip())):
        vals["project"] = NO_NAME
    line = TEMPLATES[kind].format(**{f: _clean(vals[f]) for f in need})
    # A leading "#" would make the bell show a heading.
    return "\\" + line if line.startswith("#") else line


def _redact(text: str) -> str:
    from neptune_memory.backfill.redaction import RedactionUnavailable, redact_harvested
    try:
        return redact_harvested(text)
    except RedactionUnavailable:
        from neptune_memory.redact import redact_text
        return redact_text(text)


def scope_hex(scope_iri: str) -> str:
    """The hex part of ``.../scope/S-<hex>`` (the local file names)."""
    m = re.search(r"(?:^|/)S-([0-9a-f]{8}(?:[0-9a-f]{4})?)$", str(scope_iri))
    if not m:
        raise ValueError("not a scope id")
    return m.group(1)


def data_dir(home: Optional[Path] = None) -> Path:
    """``~/.local/share/neptune-memory`` (HOME read at call time)."""
    base = Path(home) if home is not None else Path(os.path.expanduser("~"))
    return base / ".local" / "share" / "neptune-memory"


# --- Per-graph local files ---
#
# A project scope id is md5(kind, name), the same on every graph, so the
# backfill's local files (status, requeue ledger, outbox, selection) live in
# one subdirectory per graph: ``backfill-status/<graph-key>/<scope-hex>.json``
# and so on. The key is the graph id (``NEPTUNE_GRAPH_ID``) whatever the
# endpoint: the files bind, and every ownership check
# compares, the graph id, and the KiroCrew app reads ``<graph id>/``. In an
# older layout the key was the dispatch partition name, ``<host>_<port>`` when
# ``NEPTUNE_ANALYTICS_ENDPOINT_URL`` is set (:func:`alias_key`); a process
# with that endpoint moves those files into the graph id's directory
# (``local_status.adopt_legacy``). With no graph set the older flat layout is
# used.

#: A graph key as a directory name (also what the readers accept as one).
GRAPH_KEY_RE = re.compile(r"\A[A-Za-z0-9:][A-Za-z0-9._:-]{0,254}\Z")  # ":" for an IPv6 host (::1_8182)
#: ``backfill-notify/moved.json``: flat outbox name -> ``<graph-key>/<name>``,
#: written before a flat outbox moves, so each reader carries its cursor over.
MOVED_FILE = "moved.json"
_MOVED_LOCK = "moved.lock"


def graph_key(environ=None) -> Optional[str]:
    """The current graph's subdirectory name: its graph id, with or without
    an endpoint, or None when no graph is set
    (``NEPTUNE_GRAPH_ID`` empty: the flat layout). Raises ValueError on a
    graph id that makes no safe directory name."""
    env = os.environ if environ is None else environ
    graph = (env.get("NEPTUNE_GRAPH_ID") or "").strip()
    if not graph:
        return None
    # dispatch.partition_name's guard, then the directory-name rule.
    if "/" in graph or "\\" in graph or ".." in graph or not GRAPH_KEY_RE.match(graph):
        raise ValueError(f"not a safe graph directory name: {graph!r}")
    return graph


def alias_key(environ=None) -> Optional[str]:
    """The directory an older layout used for this environment's graph when it
    differs from :func:`graph_key`: the dispatch partition name
    ``<host>_<port>``, with ``NEPTUNE_ANALYTICS_ENDPOINT_URL`` set. None with
    no endpoint, no graph, or a name that is not a safe directory name (no
    such directory was ever written). Never raises."""
    env = os.environ if environ is None else environ
    if not (env.get("NEPTUNE_ANALYTICS_ENDPOINT_URL") or "").strip():
        return None
    try:
        key = graph_key(env)
        from neptune_memory.dispatch import partition_name
        old = partition_name(env)
    except (ValueError, RuntimeError):
        return None
    return old if key and old != key and GRAPH_KEY_RE.match(old) else None


def graph_dir(sub: str, home: Optional[Path] = None, environ=None) -> Path:
    """``<data dir>/<sub>/<graph-key>``, or ``<data dir>/<sub>`` with no graph."""
    key = graph_key(environ)
    base = data_dir(home) / sub
    return base / key if key else base


def read_moved(box_root: Path) -> dict:
    """The outbox move record (flat name -> ``<graph-key>/<name>``); {} when absent."""
    try:
        fd = os.open(Path(box_root) / MOVED_FILE, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return {}
    with os.fdopen(fd, "r", encoding="utf-8") as f:
        try:
            doc = json.loads(f.read())
        except ValueError:
            return {}
    moved = doc.get("moved") if isinstance(doc, dict) else None
    return {k: v for k, v in moved.items() if isinstance(k, str) and isinstance(v, str)} \
        if isinstance(moved, dict) else {}


def record_moved(box_root: Path, name: str, new: Optional[str]) -> None:
    """Set (``new``) or drop (None) the move record of flat outbox ``name``,
    under ``moved.lock``; written to a sibling and renamed."""
    box_root = private_dir(Path(box_root))
    lock = os.open(box_root / _MOVED_LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        moved = read_moved(box_root)
        if new is None:
            moved.pop(name, None)
        else:
            moved[name] = new
        tmp = box_root / f"{MOVED_FILE}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, json.dumps({"v": 1, "moved": moved}, sort_keys=True).encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp, box_root / MOVED_FILE)
    finally:
        os.close(lock)


def private_dir(path: Path) -> Path:
    """Create ``path`` (and parents) and leave it mode 0700.

    Every directory from ``neptune-memory`` down to ``path`` must be a real
    directory: a symlink planted on any of them raises instead of being
    followed (``O_NOFOLLOW`` on the leaf file guards only the file). The home-side parents above it are created as usual.
    """
    path = Path(path)
    chain = [path, *path.parents]
    top = next((i for i, p in enumerate(chain) if p.name == "neptune-memory"), 0)
    chain = list(reversed(chain[:top + 1]))
    chain[0].parent.mkdir(parents=True, exist_ok=True)
    for p in chain:
        if os.path.islink(p):
            raise OSError(errno.ELOOP, "refusing a symlinked directory", str(p))
        try:
            os.mkdir(p, 0o700)
        except FileExistsError:
            pass
        if os.path.islink(p) or not p.is_dir():
            raise OSError(errno.ELOOP, "not a real directory", str(p))
        os.chmod(p, 0o700)
    return path


def append_private(path: Path, line: str) -> None:
    """Append one line to a 0600 file, never following a symlink at ``path``."""
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, (line + "\n").encode("utf-8"))
    finally:
        os.close(fd)


def _now(now: Optional[str]) -> str:
    return now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_marker(marker: Path) -> dict:
    """The daily marker's JSON, read without following a symlink."""
    try:
        fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return {}
    with os.fdopen(fd, "r", encoding="utf-8") as f:
        try:
            sent = json.loads(f.read())
        except ValueError:
            return {}
    return sent if isinstance(sent, dict) else {}


def _already_sent(box_dir: Path, hexid: str, key: str, day: str) -> bool:
    """True when ``key`` was sent for this scope on ``day``."""
    return _read_marker(box_dir / f"{hexid}.sent.json").get(key) == day


def _mark_sent(box_dir: Path, hexid: str, key: str, day: str) -> None:
    """Record ``key`` as sent today; only after the event was written, so a
    failed write is retried the same day."""
    marker = box_dir / f"{hexid}.sent.json"
    sent = _read_marker(marker)
    sent[key] = day
    try:
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    except OSError as e:
        # The notice is already written; a marker that cannot be written only
        # means it may repeat today.
        print(f"[neptune-memory-backfill] notify marker not written: {type(e).__name__}",
              file=sys.stderr)
        return
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, json.dumps(sent, sort_keys=True).encode("utf-8"))
    finally:
        os.close(fd)


def _same(a: Path, b: Path) -> bool:
    """``a`` and ``b`` both exist and are one file (one inode)."""
    try:
        sa, sb = os.lstat(a), os.lstat(b)
    except OSError:
        return False
    return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)


def _move(src: Path, dst: Path) -> bool:
    """Move a regular file by ``os.link`` then ``os.unlink``: never over another
    file (both are kept), never a symlink; a link left by an interrupted move
    is finished, and a file another process moved first counts as moved. A
    file system with no hard links leaves the file where it is. True when
    ``dst`` now holds the file. Raises OSError only when ``dst``'s directory
    is refused (``private_dir``)."""
    try:
        st = os.lstat(src)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    private_dir(dst.parent)
    try:
        os.link(src, dst, follow_symlinks=False)
    except FileExistsError:
        if not _same(src, dst):
            return False
    except FileNotFoundError:
        # Another process moved it between the lstat and the link.
        return os.path.lexists(dst) and not os.path.lexists(src)
    except OSError:
        return False  # EPERM, EXDEV, ENOTSUP, EIO: no hard link here; the file stays
    if _same(src, dst):
        try:
            os.unlink(src)
        except FileNotFoundError:
            pass
    # else: a writer replaced src after the link (an older process): its
    # new file is left where it is, never deleted.
    return True


def _taken(dst: Path, src: Path) -> bool:
    """``dst`` holds a file other than ``src`` (a move would be refused)."""
    return os.path.lexists(dst) and not _same(dst, src)


def outbox_owners(root: Path, hexid: str) -> set:
    """Graph keys that hold the scope's outbox or daily marker in their
    directory, or that ``moved.json`` names for its flat outbox (a move begun)."""
    base = Path(root) / "backfill-notify"
    out = set()
    for flat, new in read_moved(base).items():
        if flat == f"{hexid}.jsonl":
            out.add(new.split("/", 1)[0])
    try:
        names = os.listdir(base)
    except OSError:
        return out
    for d in names:
        p = base / d
        if GRAPH_KEY_RE.match(d) and not os.path.islink(p) and p.is_dir() and any(
                os.path.lexists(p / n) for n in (f"{hexid}.jsonl", f"{hexid}.sent.json")):
            out.add(d)
    return out


def adopt_outbox(root: Path, hexid: str, key: str, dry: bool = False,
                 src_dir: Optional[str] = None) -> list:
    """Move an older flat outbox ``<hex>.jsonl`` and its daily marker into
    ``backfill-notify/<key>/`` (``local_status.adopt_legacy`` decides whether
    they are this graph's); with ``src_dir``, those of the graph directory
    ``backfill-notify/<src_dir>/`` instead (this graph's older
    endpoint-named directory, :func:`alias_key`). The outbox is recorded
    in :data:`MOVED_FILE` (``<name>`` or ``<src_dir>/<name>`` ->
    ``<key>/<name>``) before it moves, and the record dropped when it did not
    move, so a reader never shows it twice or loses its place. ``dry``: only
    which source files exist. Returns the moved paths (new places)."""
    base = Path(root) / "backfill-notify"
    from_dir = base / src_dir if src_dir else base
    if src_dir and (os.path.islink(from_dir) or not from_dir.is_dir()):
        return []
    names = [n for n in (f"{hexid}.sent.json", f"{hexid}.jsonl")
             if os.path.lexists(from_dir / n)]
    if dry:
        return names
    moved = []
    for name in names:
        src, dst = from_dir / name, base / key / name
        rec = f"{src_dir}/{name}" if src_dir else name
        box = name.endswith(".jsonl")
        if box:
            if _taken(dst, src):
                continue
            other = {f: n for f, n in read_moved(base).items() if f == rec}
            if other and other[rec] != f"{key}/{name}" \
                    and os.path.lexists(base / other[rec]):
                continue  # recorded as moved to another directory: left as it is
            record_moved(base, rec, f"{key}/{name}")
        try:
            done = _move(src, dst)
        except OSError:
            done = False
        if done:
            moved.append(dst)
        elif box and not _same(src, dst) and not (os.path.lexists(dst)
                                                 and not os.path.lexists(src)):
            # Not moved (the two names are not one file), and no other
            # process moved it: drop the record.
            record_moved(base, rec, None)
    return moved


def notify_local(scope_iri: str, kind: str, *, once_per_day: Optional[str] = None,
                 now: Optional[str] = None, home: Optional[Path] = None, **values) -> bool:
    """Append one owner event for ``scope_iri``; return False when deduplicated.

    @param kind A :data:`TEMPLATES` key; ``values`` fill its fields
    @param once_per_day A dedupe key: the same key for the same scope is sent
        at most once per UTC day (a refusal that repeats on every call)
    """
    text = _redact(render(kind, **values))
    hexid = scope_hex(scope_iri)
    root = data_dir(home)
    # An older flat outbox of this graph moves into the graph's dir first.
    from neptune_memory.backfill import local_status
    try:
        local_status.adopt_legacy(scope_iri, home)
    except OSError as exc:
        # A refused move (a symlinked directory) leaves the flat file to be read.
        print(f"[neptune-memory-backfill] local files not moved: {type(exc).__name__}",
              file=sys.stderr)
    box_dir = private_dir(graph_dir("backfill-notify", home))
    ts = _now(now)
    if once_per_day and _already_sent(box_dir, hexid, once_per_day, ts[:10]):
        return False
    event = json.dumps({"event": "notify", "kind": kind, "scope": scope_iri, "time": ts,
                        "text": text}, sort_keys=True)
    # The internal log first, the owner's outbox last: a failed log write then
    # leaves no outbox line behind.
    append_private(private_dir(root) / "backfill.jsonl", event)
    append_private(box_dir / f"{hexid}.jsonl", event)
    if once_per_day:
        _mark_sent(box_dir, hexid, once_per_day, ts[:10])
    tmux_deliver(kind, text)
    return True


# --- Pull delivery: the kiro-cli / Claude Code context hook (design §5.1) ---
#
# The reading rules are those of the KiroCrew bell reader
# (``integrations/kirocrew/backend/backfill_notify.py``, which cannot import
# this package): whole lines only, never a symlinked file or directory, a
# line that is not a notify event is skipped, a notice older than 24 h is
# marked read without being shown. ``test_bf2_notify`` checks that both
# readers deliver the same texts from the same outbox. Each reader keeps its
# own cursor, so a host with both still shows every notice in each place.

#: The context hook's line: the agent repeats the notice to the owner.
HOOK_PREFIX = "Tell the user, word for word: "
#: At most this many notices per prompt; the rest come on the next prompt.
HOOK_MAX_LINES = 3
#: Same cut-off as the bell reader.
MAX_AGE_S = 24 * 3600
_MAX_TEXT = 2000
_BOX_RE = re.compile(r"^([0-9a-f]{8}(?:[0-9a-f]{4})?)\.jsonl$")
#: ``backfill-notify/hook-cursor.json``: the one cursor every project shared
#: in an older version (under ``hook-cursor.lock``, no longer taken). Only read
#: now, once per project, to start that project's own cursor
#: (:func:`_hook_cursor_start`); never written or deleted.
_HOOK_CURSOR = "hook-cursor.json"
#: ``<data dir>/backfill-hook-cursor/<scope-hex>.json`` (and ``<scope-hex>.lock``):
#: the context hook's cursor and lock per project.
#: Its keys are the outbox cursor keys of :func:`boxes`. Not under
#: ``backfill-notify/``, whose subdirectories the readers take for graphs.
HOOK_CURSOR_DIR = "backfill-hook-cursor"


def _box_hex(key: str) -> Optional[str]:
    """The scope hex of an outbox cursor key (``<hex>.jsonl``,
    ``<graph-key>/<hex>.jsonl``, either ``@recreated``), or None."""
    m = _BOX_RE.match(key.rsplit("/", 1)[-1].split("@", 1)[0])
    return m.group(1) if m else None


def _hook_cursor_start(box_dir: Path, hexid: str) -> dict:
    """A project's first cursor: the older shared cursor's entries for this
    project's outboxes (every graph, flat and recreated names), so no notice
    an earlier hook showed is shown again and none it left is lost."""
    return {k: v for k, v in _read_cursor(box_dir / _HOOK_CURSOR).items()
            if _box_hex(k) == hexid}


def hook_cursor_path(scope_iri: str, home: Optional[Path] = None) -> Path:
    """``<data dir>/backfill-hook-cursor/<scope-hex>.json``."""
    return data_dir(home) / HOOK_CURSOR_DIR / f"{scope_hex(scope_iri)}.json"


def _event(line: bytes) -> Optional[dict]:
    """A notify event, or None for a line that is not one."""
    try:
        ev = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(ev, dict) or ev.get("event") != "notify":
        return None
    text = ev.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > _MAX_TEXT:
        return None
    return ev


def _age_s(ev: dict, now: float) -> float:
    try:
        t = datetime.strptime(str(ev.get("time")), "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return float("inf")
    return now - t.replace(tzinfo=timezone.utc).timestamp()


def _read_box(path: Path, offset: int) -> tuple[bytes, int]:
    """Bytes from ``offset`` to EOF, never following a symlink. A file shorter
    than ``offset`` was replaced, so it is read from the start."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        size = os.fstat(fd).st_size
        if size < offset:
            offset = 0
        os.lseek(fd, offset, os.SEEK_SET)
        return os.read(fd, size - offset), offset
    finally:
        os.close(fd)


def _box_dir_ok(box_dir: Path) -> bool:
    """The outbox directory is a real directory under a real data dir, as the
    writer requires (:func:`private_dir`)."""
    return not any(os.path.islink(d) for d in (box_dir, box_dir.parent)) and box_dir.is_dir()


#: The cursor key of a flat outbox recreated after its move (an older
#: writer still running): a new file, so it does not take the moved one's offset.
RECREATED = "@recreated"


#: Hops a reader follows through ``moved.json`` (flat -> ``<host>_<port>/`` ->
#: ``<graph id>/`` is two); a longer or cyclic record stops there.
_MAX_HOPS = 4


def hops(moved: dict, key: str) -> list:
    """The places ``moved.json`` records ``key`` as moved to, in order (a
    flat outbox moved into a ``<host>_<port>`` directory, then into the graph
    id's); [] when ``key`` is not recorded. At most
    :data:`_MAX_HOPS`, never round a cycle."""
    out, seen, cur = [], {key}, moved.get(key)
    while cur is not None and cur not in seen and len(out) < _MAX_HOPS:
        out.append(cur)
        seen.add(cur)
        cur = moved.get(cur)
    return out


def last_hop(moved: dict, key: str) -> Optional[str]:
    """Where ``moved.json`` records ``key`` as moved to after every hop
    (:func:`hops`); None when ``key`` is not recorded."""
    chain = hops(moved, key)
    return chain[-1] if chain else None


def boxes(box_dir: Path, mine: Optional[str] = None, graph_id: str = "",
          hexid: Optional[str] = None, environ=None) -> list[tuple[str, Path]]:
    """``[(cursor key, path)]`` of the outboxes to read, sorted by key.

    A graph's outboxes are ``<graph-key>/<hex>.jsonl`` (key ``<graph-key>/<hex>.jsonl``);
    an older flat ``<hex>.jsonl`` (key ``<hex>.jsonl``) is read until it moves.
    A file ``moved.json`` names (a flat one, or one in a graph's
    older ``<host>_<port>`` directory) is skipped while it is the
    same file as its last recorded place (:func:`last_hop`; mid-move: it is
    read there); one whose new place is absent (a move that stopped before the
    link) is read as before; one that is another file (recreated after the
    move) is read under ``<key>@recreated``.
    The record is read after the directories are listed, so a file listed
    in a graph directory always has its record. ``mine`` set: only that
    graph's outboxes (its directory, and its older endpoint-named one,
    :func:`alias_key` of ``environ``, for the projects that
    directory holds for this graph, ``local_status._alias_ours``), and flat
    ones whose status file is bound to ``graph_id`` or to no graph
    (``local_status._flat_ours``); else every graph's. ``environ`` defaults
    to ``{"NEPTUNE_GRAPH_ID": graph_id}`` (no endpoint). ``hexid`` set: only that project's outbox (the
    context hook).
    """
    from neptune_memory.backfill import local_status
    env = {"NEPTUNE_GRAPH_ID": graph_id} if environ is None else environ
    mine_dirs = {mine, alias_key(env)} - {None} if mine is not None else None
    flat, subs = [], []
    for name in os.listdir(box_dir):
        p = box_dir / name
        m = _BOX_RE.match(name)
        if m:
            if os.path.islink(p) or (hexid is not None and m.group(1) != hexid):
                continue
            if mine is not None and not local_status._flat_ours(
                    box_dir.parent, m.group(1), mine, env):
                continue  # the CLI's ownership rule for flat files
            flat.append((name, p))
        elif GRAPH_KEY_RE.match(name) and (mine_dirs is None or name in mine_dirs) \
                and not os.path.islink(p) and p.is_dir():
            for sub in os.listdir(p):
                q = p / sub
                sm = _BOX_RE.match(sub)
                if not sm or os.path.islink(q) or (hexid is not None and sm.group(1) != hexid):
                    continue
                subs.append((f"{name}/{sub}", q))
    moved = read_moved(box_dir)
    out = []
    for name, p in [*subs, *flat]:
        folder = name.split("/", 1)[0] if "/" in name else None
        if mine is not None and folder is not None and folder != mine \
                and not local_status._alias_ours(box_dir.parent, _box_hex(name), env) \
                and moved.get(name, "").split("/", 1)[0] != mine:
            # The endpoint's directory, but another graph's project; one the
            # move record sends into this graph's directory is this graph's
            # (recreated there by a still-running older writer).
            continue
        last = last_hop(moved, name)
        if last is None:
            out.append((name, p))
            continue
        if mine_dirs is not None and last.split("/", 1)[0] not in mine_dirs:
            continue  # moved into another graph's directory: that graph's file
        # Compared with the last place on its recorded chain that exists, so a
        # recreated file keeps one key while a later hop is being made.
        new = next((box_dir / h for h in reversed(hops(moved, name))
                    if os.path.lexists(box_dir / h)), None)
        if new is None:
            out.append((name, p))
        elif not _same(p, new):
            out.append((name + RECREATED, p))
    return sorted(out)


def offset(cursor: dict, key: str, moved: dict) -> int:
    """The cursor's offset for ``key``; a moved outbox with no entry of its own
    starts where the reader got furthest under the names it moved from, back
    through every recorded hop (flat -> ``<host>_<port>/`` -> ``<graph id>/``).
    Each of those names was this same file when it moved, so the furthest
    entry is the reader's place in it; a name with no entry (the reader never
    read it) is passed through to its own predecessors."""
    if key in cursor:
        return cursor[key]
    best, seen, todo = 0, {key}, [key]
    for _ in range(_MAX_HOPS):
        nxt = []
        for cur in todo:
            for k, v in moved.items():
                if v == cur and k not in seen:
                    seen.add(k)
                    if k in cursor:
                        best = max(best, cursor[k])
                    else:
                        nxt.append(k)
        if not nxt:
            break
        todo = nxt
    return best


def unread(box_dir: Path, cursor: dict, mine: Optional[str] = None,
           graph_id: str = "", hexid: Optional[str] = None,
           environ=None) -> list[tuple[str, int, Optional[dict]]]:
    """``[(box, end_offset, event_or_None)]`` past ``cursor``, oldest file first
    (``box`` is the cursor key; the filters are :func:`boxes`')."""
    if not _box_dir_ok(box_dir):
        return []
    try:
        names = boxes(box_dir, mine, graph_id, hexid, environ)
        moved = read_moved(box_dir)
    except OSError:
        return []
    out = []
    for name, path in names:
        try:
            data, start = _read_box(path, offset(cursor, name, moved))
        except OSError:
            continue
        pos = start
        for line in data.split(b"\n")[:-1]:
            pos += len(line) + 1
            out.append((name, pos, _event(line)))
    return out


def _read_cursor(path: Path) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return {}
    with os.fdopen(fd, "r", encoding="utf-8") as f:
        try:
            data = json.loads(f.read())
        except ValueError:
            return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, int)} \
        if isinstance(data, dict) else {}


def _write_cursor(path: Path, cursor: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, json.dumps(cursor, sort_keys=True).encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp, path)


def take_hook_notices(home: Optional[Path] = None, now: Optional[float] = None,
                      max_lines: int = HOOK_MAX_LINES,
                      log: Callable[[str], None] = lambda _m: None,
                      scope: Optional[str] = None,
                      ) -> tuple[list[str], Callable[[bool], None]]:
    """The context hook's lines, ``Tell the user, word for word: <text>``, and
    ``done(mark)``.

    The lines are the unread notices of the project ``scope`` names (the
    hook's own scope, ``run_scope.resolve_scope_id``),
    of this hook's graph only when ``NEPTUNE_GRAPH_ID`` is set,
    oldest file first, at most ``max_lines``. With no scope (or one that is
    not a scope id) there are none: an agent with no project scope is told
    nothing, and no file is read or written. Each project has its own cursor
    and lock (:data:`HOOK_CURSOR_DIR`), so one project's prompt never marks
    another's notices read. The caller prints them and calls
    ``done(True)`` once its whole output is out, which marks them read, or
    ``done(False)`` (or exits) to leave them for the next prompt: Claude Code
    drops the output of a hook it stops at its time limit. ``done`` also
    releases the lock that makes a second hook of the project at the same
    time get no lines, so a notice is shown once. A failed read yields no
    lines and moves no cursor. Never raises.
    """
    box_dir = data_dir(home) / "backfill-notify"
    state = {"lock": None, "read_ok": False}
    lines: list[str] = []
    cursor: dict = {}
    cur_path: Optional[Path] = None
    try:
        hexid = scope_hex(scope) if scope else None
    except ValueError:
        hexid = None
    if hexid is None:
        return [], lambda _mark: None
    try:
        # A hook that knows its graph (NEPTUNE_GRAPH_ID in its environment)
        # shows that graph's notices only; one that does not shows every
        # graph's of its project.
        mine = graph_key()
        graph_id = (os.environ.get("NEPTUNE_GRAPH_ID") or "").strip()
        cur_dir = data_dir(home) / HOOK_CURSOR_DIR
        cur_path = cur_dir / f"{hexid}.json"
        if _box_dir_ok(box_dir):
            private_dir(cur_dir)
            lock = os.open(cur_dir / f"{hexid}.lock",
                           os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                state["lock"] = lock
            except OSError:
                os.close(lock)
        if state["lock"] is not None:
            cursor = _read_cursor(cur_path) if os.path.lexists(cur_path) \
                else _hook_cursor_start(box_dir, hexid)
            t = time.time() if now is None else now
            for name, end, ev in unread(box_dir, cursor, mine, graph_id, hexid, os.environ):
                if ev is not None and _age_s(ev, t) <= MAX_AGE_S:
                    if len(lines) >= max_lines:
                        break
                    lines.append(HOOK_PREFIX + ev["text"])
                cursor[name] = end
            state["read_ok"] = True
    except Exception as exc:  # noqa: BLE001 — a notice must never fail the turn
        log(f"backfill notices not read: {type(exc).__name__}")
        lines = []

    def done(mark: bool) -> None:
        lock, state["lock"] = state["lock"], None
        if lock is None:
            return
        try:
            if mark and state["read_ok"] and cur_path is not None:
                _write_cursor(cur_path, cursor)
        except OSError as exc:
            log(f"backfill notices not marked read: {type(exc).__name__}")
        finally:
            os.close(lock)  # releases the flock

    return lines, done


@contextlib.contextmanager
def hook_notices(home: Optional[Path] = None, now: Optional[float] = None,
                 max_lines: int = HOOK_MAX_LINES,
                 scope: Optional[str] = None) -> Iterator[list[str]]:
    """:func:`take_hook_notices` as a ``with`` block: marked read when the
    block ends without an error."""
    lines, done = take_hook_notices(home, now, max_lines, scope=scope)
    try:
        yield lines
        done(True)
    finally:
        done(False)


# --- tmux delivery (design §5.1: display-message + bell on NEPTUNE_TMUX_SESSION) ---

#: The notices that show on tmux and ring the bell: a source or run needs a
#: person, or the run ended. ``started`` and a per-source ``source-done`` do not.
TMUX_KINDS = frozenset({"paused", "run-paused", "run-done", "needs-migration",
                        "consent-expired", "over-budget"})
_TMUX_SESSION_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_TTY_RE = re.compile(r"^/dev/(?:pts/[0-9]{1,6}|tty[A-Za-z0-9]{1,16})$")


def _ring(tty: str) -> bool:
    """Write one bell to ``tty``: only a terminal device this user owns."""
    if not _TTY_RE.match(tty):
        return False
    try:
        fd = os.open(tty, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISCHR(st.st_mode) or st.st_uid != os.getuid():
            return False
        os.write(fd, b"\a")
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def tmux_deliver(kind: str, text: str, environ: Optional[dict] = None) -> bool:
    """Show ``text`` on the tmux session ``NEPTUNE_TMUX_SESSION`` and ring its
    active pane's bell once; True when either reached it. Never raises.

    The bell rings even when no client is attached (tmux then refuses
    ``display-message``), so the window is flagged for the owner's return.
    ``#`` is doubled because tmux expands ``#`` formats in a message (on tmux
    2 and later a ``#(...)`` runs a command) and shows ``##`` as ``#``, so the
    owner reads the outbox text unchanged. tmux 1.8 (checked on a 1.8 server)
    runs no ``#(...)`` but shows ``##`` as is: a notice holding ``#`` (none of
    the templates does; only a source or project name can) shows it doubled
    there.
    """
    env = os.environ if environ is None else environ
    session = env.get("NEPTUNE_TMUX_SESSION", "")
    if kind not in TMUX_KINDS or not _TMUX_SESSION_RE.match(session):
        return False
    target = f"{session}:"
    try:
        shown = subprocess.run(["tmux", "display-message", "-t", target, text.replace("#", "##")],
                               capture_output=True, timeout=5, check=False).returncode == 0
        tty = subprocess.run(["tmux", "display-message", "-p", "-t", target, "#{pane_tty}"],
                             capture_output=True, text=True, timeout=5,
                             check=False).stdout.strip()
        return _ring(tty) or shown
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
