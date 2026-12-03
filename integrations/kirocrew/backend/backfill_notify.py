# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 owner notices on the KiroCrew bell (design §4.8 S0h-1, C25).

The backfill verbs (``step``, ``status``, the settle, ``pin``, ``register``)
write every owner notice to one outbox per project,
``~/.local/share/neptune-memory/backfill-notify/<graph-key>/<scope-hex>.jsonl``
(``neptune_memory/backfill/notify.py``; flat ``<scope-hex>.jsonl`` in an
older layout, still read until the backfill moves it). The bell shows every
graph's notices. This module is the KiroCrew reader:
a tick on the gateway's own event loop reads the lines it has not delivered
yet and pushes each one in-process through
``state.notification_bus.push(NotificationPayload)`` on the declared channel
``neptune-memory.backfill``. It makes no job and no HTTP call (``POST /api/notifications/push`` needs an app token and an
in-gateway self-call can deadlock the loop).

The guards copy the ops-mission-control precedent
(``kiro_crew/apps/builtins/ops_mission_control/backend/notify_out.py``
``_push``), in the HTTP handler's order: the app is enabled, the channel is
declared in the INSTALLED manifest, the channel is registered lazily once,
``payload.validate()`` runs before the shared
``notification_rate_limiter.allow`` (one 30-per-300 s budget). A push that is
refused stays unread and is tried again on the next tick; it is never counted
as delivered. Nothing here raises.

The body is the outbox ``text`` byte for byte: it was rendered from the
closed template set and redacted when it was written, and E-A15 compares the
delivered artifact to it.

Stdlib only at import. ``kiro_crew`` is imported lazily in :func:`_kc`, so the
module loads (and its tests run) outside a gateway.

@module backend.backfill_notify
"""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

APP_NAME = "neptune-memory"
CHANNEL_ID = "backfill"
FULL_CHANNEL = f"{APP_NAME}.{CHANNEL_ID}"
TITLE = "NeptuneMemory backfill"
#: Path-only: the bus refuses anything that is not an internal URL.
APP_URL = "/apps/neptune-memory"
#: Seconds between ticks, and before the first one.
TICK_S = 30.0
FIRST_TICK_S = 5.0
#: At most this many pushes per tick, well under the shared 30-per-300 s budget.
MAX_PER_TICK = 10
#: An event older than this is marked read without a push: a gateway that was
#: down for a day, or a first enable over an old outbox, must not ring the bell
#: with yesterday's news.
MAX_AGE_S = 24 * 3600
_MAX_TEXT = 2000
_BOX_RE = re.compile(r"^([0-9a-f]{8}(?:[0-9a-f]{4})?)\.jsonl$")
#: A per-graph outbox directory: ``notify.GRAPH_KEY_RE``.
_GRAPH_KEY_RE = re.compile(r"\A[A-Za-z0-9:][A-Za-z0-9._:-]{0,254}\Z")
#: ``notify.RECREATED``: the key of a flat outbox recreated after its move.
_RECREATED = "@recreated"
#: ``notify.MOVED_FILE``: flat outbox name -> ``<graph-key>/<name>``.
_MOVED_FILE = "moved.json"
_CURSOR_FILE = "backfill-notify-cursor.json"
_LOCK_FILE = "backfill-notify.lock"

_TASK: Optional[asyncio.Task] = None
#: The gateway's ``DashboardState``, from ``ctx.http_app["state"]`` at startup
#: or ``request.app["state"]`` in a route, whichever reaches us first.
_STATE: Any = None


def outbox_dir(home: Optional[Path] = None) -> Path:
    """The outbox directory ``notify.py`` writes (HOME read at call time)."""
    base = Path(home) if home is not None else Path(os.path.expanduser("~"))
    return base / ".local" / "share" / "neptune-memory" / "backfill-notify"


def _kc():
    """The KiroCrew names the push needs, or None outside a gateway."""
    try:
        from kiro_crew.apps.manager import get_app_manifest, is_app_enabled  # noqa: PLC0415
        from kiro_crew.notifications.bus import (  # noqa: PLC0415
            NotificationPayload, NotificationValidationError)
    except Exception:  # noqa: BLE001 — absent outside the gateway
        return None
    return {"get_app_manifest": get_app_manifest, "is_app_enabled": is_app_enabled,
            "NotificationPayload": NotificationPayload,
            "NotificationValidationError": NotificationValidationError}


def _read_cursor(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, int)} \
        if isinstance(data, dict) else {}


def _write_cursor(path: Path, cursor: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(cursor, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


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


def unread(home: Optional[Path], cursor: dict) -> list[tuple[str, int, Optional[dict]]]:
    """``[(box, end_offset, event_or_None)]`` past ``cursor``, oldest file first.

    Only whole lines (ending in a newline) are returned; a line the writer is
    still appending is read on a later tick. ``None`` marks a line to skip.
    """
    box_dir = outbox_dir(home)
    # The writer refuses a symlinked directory from ``neptune-memory`` down
    # (``notify.private_dir``); the reader does the same, so a planted link
    # cannot point the bell at another tree.
    if any(os.path.islink(d) for d in (box_dir, box_dir.parent)) or not box_dir.is_dir():
        return []
    try:
        names = _boxes(box_dir)
        moved = _read_moved(box_dir)
    except OSError:
        return []
    out = []
    for name, path in names:
        try:
            data, start = _read_box(path, _offset(cursor, name, moved))
        except OSError:
            continue
        pos = start
        for line in data.split(b"\n")[:-1]:
            pos += len(line) + 1
            out.append((name, pos, _event(line)))
    return out


def _read_moved(box_dir: Path) -> dict:
    """``notify.read_moved``: the outbox move record, {} when absent."""
    try:
        fd = os.open(box_dir / _MOVED_FILE, os.O_RDONLY | os.O_NOFOLLOW)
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


def _same(a: Path, b: Path) -> bool:
    """``notify._same``: both exist and are one file."""
    try:
        sa, sb = os.lstat(a), os.lstat(b)
    except OSError:
        return False
    return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)


def _boxes(box_dir: Path) -> list[tuple[str, Path]]:
    """``notify.boxes`` with no graph filter (the bell shows every graph's
    notices): ``[(cursor key, path)]``, the per-graph ``<graph-key>/<hex>.jsonl``
    outboxes and the older flat ``<hex>.jsonl`` ones. A file the move
    record names (flat, or in an older ``<host>_<port>`` directory)
    is skipped while it is the same file as its last recorded place, read as
    before while that is absent, and read under ``<name>@recreated`` when it
    is another file; the record is read after the directories are listed."""
    flat, subs = [], []
    for name in os.listdir(box_dir):
        p = box_dir / name
        if _BOX_RE.match(name):
            if not os.path.islink(p):
                flat.append((name, p))
        elif _GRAPH_KEY_RE.match(name) and not os.path.islink(p) and p.is_dir():
            for sub in os.listdir(p):
                q = p / sub
                if _BOX_RE.match(sub) and not os.path.islink(q):
                    subs.append((f"{name}/{sub}", q))
    moved = _read_moved(box_dir)
    out = []
    # A graph's older ``<host>_<port>`` directory
    # moves into its graph id's, recorded as ``<host>_<port>/<name>``; the
    # rule is the flat one, judged at the last recorded place.
    for name, p in [*subs, *flat]:
        # Compared with the last place on its recorded chain that exists.
        new = next((box_dir / h for h in reversed(_hops(moved, name))
                    if os.path.lexists(box_dir / h)), None)
        if new is None:
            out.append((name, p))
        elif not _same(p, new):
            out.append((name + _RECREATED, p))
    return sorted(out)


#: ``notify._MAX_HOPS``.
_MAX_HOPS = 4


def _hops(moved: dict, key: str) -> list:
    """``notify.hops``: the places ``key`` was recorded as moved to, in order
    (flat -> ``<host>_<port>/`` -> ``<graph id>/``); [] when not recorded."""
    out, seen, cur = [], {key}, moved.get(key)
    while cur is not None and cur not in seen and len(out) < _MAX_HOPS:
        out.append(cur)
        seen.add(cur)
        cur = moved.get(cur)
    return out


def _last_hop(moved: dict, key: str) -> Optional[str]:
    """``notify.last_hop``: where ``key`` was moved to after every recorded
    hop; None when not recorded."""
    chain = _hops(moved, key)
    return chain[-1] if chain else None


def _offset(cursor: dict, key: str, moved: dict) -> int:
    """``notify.offset``: a moved outbox with no cursor entry of its own starts
    where the reader got furthest under the names it moved from, back through
    every recorded hop."""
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


def push(state: Any, text: str, box: str, *, kc=None) -> str:
    """Push one notice. ``"sent"``, ``"retry"`` (leave it unread) or ``"drop"``
    (it can never be sent). Never raises."""
    kc = kc if kc is not None else _kc()
    bus = getattr(state, "notification_bus", None) if state is not None else None
    if kc is None or bus is None:
        return "retry"
    try:
        if not kc["is_app_enabled"](APP_NAME):
            return "retry"
        manifest = kc["get_app_manifest"](APP_NAME)
        channels = getattr(getattr(manifest, "notifications", None), "channels", None) or []
        declared = {getattr(c, "id", None): getattr(c, "defaultPriority", None) for c in channels}
        if CHANNEL_ID not in declared:
            return "retry"
        if not bus.is_registered(FULL_CHANNEL):
            if declared[CHANNEL_ID]:
                bus.register_channel(FULL_CHANNEL, declared[CHANNEL_ID])
            else:
                bus.register_channel(FULL_CHANNEL)
        m = _BOX_RE.match(box.rsplit("/", 1)[-1].split("@", 1)[0])
        payload = kc["NotificationPayload"](
            source=f"app:{APP_NAME}", channel=FULL_CHANNEL, title=TITLE, body=text,
            group_key=f"backfill:{m.group(1) if m else 'project'}", url=APP_URL)
        try:
            payload.validate()
        except kc["NotificationValidationError"]:
            return "drop"
        limiter = getattr(state, "notification_rate_limiter", None)
        if limiter is not None and not limiter.allow(APP_NAME):
            return "retry"
        bus.push(payload)
    except Exception:  # noqa: BLE001 — a push must never take down the tick
        return "retry"
    return "sent"


async def drain(state: Any, data_dir: Path, *, home: Optional[Path] = None, kc=None,
                stopped: Callable[[], bool] = lambda: False, now: Optional[float] = None,
                log: Callable[[str], None] = lambda _m: None) -> dict:
    """One tick: push unread notices in order until one is refused. Never raises.

    File reads and cursor writes run off the event loop; the push runs on it,
    where the gateway's bus lives. The cursor advances past a line only once
    it was sent, was too old, or can never be sent; a refusal ends the tick so
    later notices keep their order behind it.
    """
    counts = {"sent": 0, "stale": 0, "drop": 0, "retry": 0}
    lock = None
    try:
        if stopped():
            return counts
        # One drain at a time across every copy of this module in the process
        # (an app reload, or hooks and routes loaded as separate copies): a
        # second tick that overlaps the first skips instead of pushing the
        # same line twice.
        lock = os.open(Path(data_dir) / _LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            counts["busy"] = 1
            return counts
        cpath = Path(data_dir) / _CURSOR_FILE
        cursor = await asyncio.to_thread(_read_cursor, cpath)
        items = await asyncio.to_thread(unread, home, cursor)
        t = time.time() if now is None else now
        for name, end, ev in items:
            if counts["sent"] >= MAX_PER_TICK:
                break
            if ev is None:
                verdict = "drop"
            elif _age_s(ev, t) > MAX_AGE_S:
                verdict = "stale"
            else:
                verdict = push(state, ev["text"], name, kc=kc)
            counts[verdict] += 1
            if verdict == "retry":
                break
            cursor[name] = end
            await asyncio.to_thread(_write_cursor, cpath, dict(cursor))
    except Exception as exc:  # noqa: BLE001 — never fatal to the gateway
        log(f"backfill-notify: tick failed ({type(exc).__name__}: {exc})")
    finally:
        if lock is not None:
            os.close(lock)  # releases the flock
    if counts["sent"] or counts["drop"]:
        log(f"backfill-notify: {counts}")
    return counts


async def _loop(state_fn: Callable[[], Any], data_dir: Path, stopped, log) -> None:
    await asyncio.sleep(FIRST_TICK_S)
    while True:
        await drain(state_fn(), data_dir, stopped=stopped, log=log)
        await asyncio.sleep(TICK_S)


def state_of(app: Any) -> Any:
    """``app["state"]`` of an aiohttp Application, or None. Never raises."""
    try:
        return app["state"] if app is not None and "state" in app else None
    except Exception:  # noqa: BLE001
        return None


def ensure(state: Any, data_dir: Path, *, stopped=lambda: False, log=lambda _m: None) -> bool:
    """Remember ``state`` (when given) and start the tick once. Never raises.

    Called from ``on_startup`` with ``ctx.http_app``'s state, and from the
    status route with ``request.app``'s, so a gateway whose startup hook ran
    off the loop, or that does not hand the app over, still gets the tick.
    """
    global _STATE
    try:
        if state is not None:
            _STATE = state
        return start(lambda: _STATE, data_dir, stopped=stopped, log=log)
    except Exception:  # noqa: BLE001
        return False


def start(state_fn: Callable[[], Any], data_dir: Path, *, stopped=lambda: False,
          log=lambda _m: None) -> bool:
    """Start the tick on the running loop, once. False when no loop is running."""
    global _TASK
    if _TASK is not None and not _TASK.done():
        return True
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    _TASK = loop.create_task(_loop(state_fn, Path(data_dir), stopped, log))
    return True


def stop() -> bool:
    """Cancel the tick. True when one was running."""
    global _TASK
    task, _TASK = _TASK, None
    if task is None or task.done():
        return False
    task.cancel()
    return True
