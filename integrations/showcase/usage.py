# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Cost tab's source: agent usage from this machine's telemetry.

The stop hook writes a ``TurnUsage`` record per turn and kiro-cli V3's
``TurnCredits`` records, and the server records the tokens of its own Bedrock
calls per purpose (``bedrock_{embed,summary,pdf}_*``). All of them go to the
local telemetry JSONL (skills/neptune-memory-telemetry/SKILL.md, "Agent usage
per turn"). This module reads those files and totals them by scope, engine and
model for the Cost tab (cost.py).

What it shows, and what it does not:
- Measured usage only: turns, minutes, provider-reported tokens and kiro
  credits. Nothing is priced; the telemetry records no cost.
- Only this machine's records, for the graph the showcase reads
  (``{NEPTUNE_MEMORY_TELEMETRY_DIR}/{graph}/``). The records uploaded to
  CloudWatch from other hosts are not read.
- Tokens are split by model with the per-model slots (``model_1`` ..
  ``model_3``); a turn's count and minutes go to its main model (``model``).
  Tokens of a fourth or later model are added to the main model's row.
- kiro credits are kept once per ``kiro_turn_id`` and joined to that turn's
  ``TurnUsage`` record for its scope and model; a kiro turn's credits usually
  arrive with the next turn.

Nothing is written, and no path comes from the HTTP request: the directory is
the one the telemetry writer uses.
"""

from __future__ import annotations

import json
import os
import re
import stat as stat_mod
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

from neptune_memory.graph import BEDROCK_PURPOSES
from neptune_memory.turn_usage import COUNT_KEYS, MAX_MODEL_SLOTS

# The telemetry writer's directory (neptune_memory/telemetry.py).
DEFAULT_TELEMETRY_DIR = Path.home() / ".local" / "share" / "neptune-memory" / "telemetry"

#: The writer rotates a file at 1 MB; anything past this is not read.
MAX_FILE_BYTES = 4 * 1024 * 1024
#: Longest text value kept from a record (model ids, engine names, ids).
MAX_TEXT = 128

NO_SCOPE = "(no scope)"
NOT_RECORDED = "(not recorded)"
SERVER_SCOPE = "(server)"

_GRAPH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_WINDOW_DAYS = {"7d": 7, "30d": 30}

DIMENSIONS = [
    {"key": "scope", "label": "Scope"},
    {"key": "engine", "label": "Engine"},
    {"key": "model", "label": "Model"},
]
METRICS = [
    {"key": "turns", "label": "Turns", "unit": ""},
    {"key": "minutes", "label": "Minutes", "unit": ""},
    {"key": "input_tokens", "label": "Input", "unit": "tokens"},
    {"key": "output_tokens", "label": "Output", "unit": "tokens"},
    {"key": "cached_input_tokens", "label": "Cache read", "unit": "tokens"},
    {"key": "cache_creation_input_tokens", "label": "Cache write", "unit": "tokens"},
    {"key": "credits", "label": "kiro credits", "unit": ""},
]

SOURCE = "TurnUsage, TurnCredits and server Bedrock telemetry on this machine"


def telemetry_root(graph_id: Optional[str] = None) -> Optional[Path]:
    """This graph's telemetry directory, or None for a graph id that is not
    one path component. Honours NEPTUNE_MEMORY_TELEMETRY_DIR, as the writer
    does."""
    gid = graph_id if graph_id is not None else os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid or not _GRAPH_RE.fullmatch(gid) or ".." in gid:
        return None
    base = Path(os.environ.get("NEPTUNE_MEMORY_TELEMETRY_DIR", str(DEFAULT_TELEMETRY_DIR)))
    return base / gid


def _text(value: object) -> str:
    """A record value as short printable text ("" for anything else)."""
    if not isinstance(value, str):
        return ""
    return re.sub(r"[^\x20-\x7e]", "", value)[:MAX_TEXT]


def _count(value: object) -> Optional[int]:
    """A token count, or None when the record has none (a missing key or a
    value that is not a number)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0, int(value))


def _counts(rec: dict, prefix: str = "") -> dict:
    """The token counts a record holds, by COUNT_KEYS key; a count it does
    not hold is left out (not recorded, which is not zero)."""
    out = {}
    for k in COUNT_KEYS:
        v = _count(rec.get(prefix + k))
        if v is not None:
            out[k] = v
    return out


def _number(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value >= 0 else None


def _bare(scope: object) -> str:
    """A scope id's last path segment (records hold bare ids or IRIs)."""
    return _text(scope).rstrip("/").rsplit("/", 1)[-1]


def _extract(rec: dict) -> Optional[dict]:
    """The fields this module uses, from one telemetry record, or None for a
    record it does not count."""
    aws = rec.get("_aws")
    ts = aws.get("Timestamp") if isinstance(aws, dict) else None
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return None
    tool = rec.get("Tool")
    if tool == "TurnUsage" and rec.get("Component") == "hooks":
        out = {"kind": "turn", "ts": int(ts),
               "scope": _bare(rec.get("scope_id")),
               "engine": _text(rec.get("engine")),
               "model": _text(rec.get("model")),
               "ms": _count(rec.get("Duration")) or 0,
               "kiro_turn_id": _text(rec.get("kiro_turn_id")),
               "partial": rec.get("usage_partial") is True,
               "subagents": rec.get("subagents_unmeasured") is True,
               "totals": _counts(rec),
               "slots": []}
        for n in range(1, MAX_MODEL_SLOTS + 1):
            model = _text(rec.get(f"model_{n}"))
            if model:
                out["slots"].append((model, _counts(rec, f"model_{n}_")))
        return out
    if tool == "TurnCredits" and rec.get("Component") == "hooks":
        credits = _number(rec.get("credits"))
        turn_id = _text(rec.get("kiro_turn_id"))
        if credits is None or not turn_id:
            return None
        return {"kind": "credits", "ts": int(ts), "kiro_turn_id": turn_id,
                "credits": credits, "scope": _bare(rec.get("scope_id")),
                "engine": _text(rec.get("engine"))}
    if rec.get("Component") == "server":
        calls = []
        for purpose in BEDROCK_PURPOSES:
            model = _text(rec.get(f"bedrock_{purpose}_model"))
            if model:
                calls.append((purpose, model,
                              _count(rec.get(f"bedrock_{purpose}_input_tokens")),
                              _count(rec.get(f"bedrock_{purpose}_output_tokens"))))
        if calls:
            return {"kind": "bedrock", "ts": int(ts), "calls": calls}
    return None


# ── reading the files ───────────────────────────────────────────────────

_cache_lock = threading.Lock()
_cache: dict[str, tuple[int, int, list[dict]]] = {}


def _read_file(path: Path) -> list[dict]:
    """The counted records of one JSONL file. The file must be a regular
    file owned by this user (O_NOFOLLOW: a symlink is not followed). A file
    is parsed again only when its size or mtime changed."""
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return []
    try:
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return []
        key = str(path)
        with _cache_lock:
            hit = _cache.get(key)
        if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
            return hit[2]
        with os.fdopen(os.dup(fd), "rb") as f:
            data = f.read(MAX_FILE_BYTES)
    except OSError:
        return []
    finally:
        os.close(fd)
    records = []
    for line in data.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue  # a line still being written, or not JSON
        if isinstance(rec, dict):
            got = _extract(rec)
            if got:
                records.append(got)
    with _cache_lock:
        _cache[key] = (st.st_mtime_ns, st.st_size, records)
    return records


def _files(root: Path, since_day: Optional[str]) -> list[Path]:
    """The JSONL files under root ({user}/{host}/{UTC date}/...), skipping
    date directories before since_day. Symlinked directories are not
    followed."""
    out = []
    try:
        root_real = root.resolve(strict=True)
    except OSError:
        return out
    for dirpath, dirnames, filenames in os.walk(root_real, followlinks=False):
        rel = Path(dirpath).relative_to(root_real).parts
        if len(rel) == 2 and since_day:  # dirnames are the date directories
            dirnames[:] = [d for d in dirnames
                           if not _DATE_RE.fullmatch(d) or d >= since_day]
        out.extend(Path(dirpath) / n for n in filenames if n.endswith(".jsonl"))
    return out


def load(root: Optional[Path], since_ms: Optional[int]) -> list[dict]:
    """Every counted record under root. Files are chosen by their date
    directory (UTC), with one day before the window so that a kiro turn's
    credits written the next day can still find the turn."""
    if root is None:
        return []
    since_day = None
    if since_ms is not None:
        since_day = (datetime.fromtimestamp(since_ms / 1000, timezone.utc)
                     - timedelta(days=1)).strftime("%Y-%m-%d")
    paths = _files(root, since_day)
    with _cache_lock:  # forget files that are gone (rotated away or removed)
        for key in [k for k in _cache if not os.path.lexists(k)]:
            del _cache[key]
    records = []
    for p in paths:
        records.extend(_read_file(p))
    return records


# ── totals ──────────────────────────────────────────────────────────────

def since_ms(window: str, now: Optional[float] = None) -> Optional[int]:
    """The window's start in epoch ms (UTC), or None for "all"."""
    now = time.time() if now is None else now
    if window == "today":
        day = datetime.fromtimestamp(now, timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0)
        return int(day.timestamp() * 1000)
    if window in _WINDOW_DAYS:
        return int((now - _WINDOW_DAYS[window] * 86400) * 1000)
    return None


def totals(records: Iterable[dict], since: Optional[int] = None,
           scope_id: Optional[str] = None) -> tuple[dict, dict]:
    """Totals per (scope, engine, model), and how many turns were partial.

    scope is the bare scope id ("" for no scope, SERVER_SCOPE for the
    server's own calls). A metric stays None in a row until a record of that
    row carries it: kiro turns have no tokens, Claude Code turns no credits,
    and a turn whose start is not known no minutes."""
    records = sorted(records, key=lambda r: r["ts"])
    want = _bare(scope_id) if scope_id else None
    rows: dict[tuple, dict] = {}
    flags = {"partial": 0, "subagents": 0}

    def row(scope, engine, model):
        k = (scope, engine or "unknown", model or "")
        return rows.setdefault(k, {m["key"]: None for m in METRICS})

    def add(target, key, value):
        if value is not None:
            target[key] = (target[key] or 0) + value

    turns_by_id: dict[str, dict] = {}
    for r in records:
        if r["kind"] == "turn" and r["kiro_turn_id"]:
            turns_by_id[r["kiro_turn_id"]] = r

    for r in records:
        if r["kind"] != "turn" or (since is not None and r["ts"] < since):
            continue
        if want is not None and r["scope"] != want:
            continue
        flags["partial"] += r["partial"]
        flags["subagents"] += r["subagents"]
        main = row(r["scope"], r["engine"], r["model"])
        add(main, "turns", 1)
        if r["ms"]:
            add(main, "minutes", r["ms"] / 60000)
        left = dict(r["totals"])
        for model, counts in r["slots"]:
            target = row(r["scope"], r["engine"], model)
            for k, v in counts.items():
                add(target, k, v)
                if k in left:
                    left[k] -= v
        for k, v in left.items():  # tokens of models past the slots
            add(main, k, max(0, v))

    credits: dict[str, dict] = {}
    for r in records:
        if r["kind"] == "credits":
            prev = credits.get(r["kiro_turn_id"])
            if prev is None or r["credits"] > prev["credits"]:
                credits[r["kiro_turn_id"]] = r
    for turn_id, c in credits.items():
        turn = turns_by_id.get(turn_id)
        ts = turn["ts"] if turn else c["ts"]
        scope = turn["scope"] if turn else c["scope"]
        if (since is not None and ts < since) or (want is not None and scope != want):
            continue
        target = (row(scope, turn["engine"], turn["model"]) if turn
                  else row(scope, c["engine"] or "kiro-v3", ""))
        add(target, "credits", c["credits"])

    if want is None:
        for r in records:
            if r["kind"] != "bedrock" or (since is not None and r["ts"] < since):
                continue
            for purpose, model, i, o in r["calls"]:
                target = row(SERVER_SCOPE, f"server {purpose}", model)
                add(target, "input_tokens", i)
                add(target, "output_tokens", o)
    return rows, flags


def _note(flags: dict, empty: bool) -> str:
    parts = []
    if empty:
        parts.append("No usage is recorded on this machine for this window. The stop "
                     "hook writes TurnUsage records once the hooks from this release "
                     "are installed (bin/setup).")
    parts.append("Measured usage only, not priced. Read from this machine's "
                 "telemetry files; other hosts' uploads are not included. kiro "
                 "records credits but no tokens, and a kiro turn's credits usually "
                 "arrive with the next turn. A turn's count and minutes are under "
                 "its main model.")
    if flags["partial"]:
        parts.append(f"{flags['partial']} turn(s) have partial token counts.")
    if flags["subagents"]:
        parts.append(f"{flags['subagents']} Claude Code turn(s) ran a subagent, whose "
                     "tokens are not counted.")
    return " ".join(parts)


def report(window: str = "all", scope_id: Optional[str] = None,
           scope_names: Optional[Callable[[list[str]], dict]] = None,
           root: Optional[Path] = None, now: Optional[float] = None) -> dict:
    """The Cost tab's table (the cost.py source contract).

    scope_names maps bare scope ids to names; a failing or missing lookup
    leaves the ids as they are."""
    start = since_ms(window, now)
    rows, flags = totals(load(root if root is not None else telemetry_root(), start),
                         start, scope_id)
    names: dict = {}
    real = sorted({k[0] for k in rows if k[0] and k[0] != SERVER_SCOPE})
    if scope_names and real:
        try:
            names = scope_names(real) or {}
        except Exception:  # noqa: BLE001 — names are a nicety
            names = {}
    out = []
    for (scope, engine, model), m in rows.items():
        label = (NO_SCOPE if not scope else
                 scope if scope == SERVER_SCOPE else
                 _text(names.get(scope)) or scope)
        metrics = {k: (v if v is None else round(v, 1) if k == "minutes" else
                       round(v, 4) if k == "credits" else v) for k, v in m.items()}
        out.append({"dimensions": {"scope": label, "engine": engine,
                                   "model": model or NOT_RECORDED},
                    "metrics": metrics})
    out.sort(key=lambda r: (-((r["metrics"]["input_tokens"] or 0)
                              + (r["metrics"]["output_tokens"] or 0)),
                            -(r["metrics"]["turns"] or 0), r["dimensions"]["scope"]))
    as_of = datetime.fromtimestamp(time.time() if now is None else now, timezone.utc)
    return {
        "source": SOURCE,
        "as_of": as_of.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "note": _note(flags, not out),
        "dimensions": DIMENSIONS,
        "metrics": METRICS,
        "rows": out,
    }
