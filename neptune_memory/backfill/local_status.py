# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 local status file (design R40, R43).

Every v2 entry point writes ``~/.local/share/neptune-memory/backfill-status/<graph-key>/<scope-hex>.json``
before its first graph call (``<graph-key>`` is the graph's dispatch partition
name, ``notify.graph_key``: a project scope id is the same on every graph, so
each graph keeps its own files; a flat file of the older layout is moved on
first use, :func:`adopt_legacy`), and records how the call ended
(``last_sync_attempt {time, verb, result, reason}``), so an owner whose
sign-in expired, or whose graph is unreachable, still has a current local
answer. The daily sync job (``step --scheduled``) writes the same record to
``last_scheduled_attempt`` too, which no other verb writes, so a later
``status`` does not erase the job's result. ``status`` mirrors its verdict here.

The file is 0600 under a 0700 directory, written to a sibling and renamed into
place (a symlink planted at the path or on the directory fails the write), and
its JSON is redacted before it is written.

The **rates file**, ``~/.local/share/neptune-memory/backfill-rates.json``,
keeps the seconds per item each work attempt on this computer measured, per
source family (``code``, ``slack``): the newest :data:`RATES_STORED` samples
of ``{units, seconds, at}``. ``status`` and the executor's estimate read the
family's rate from it (total seconds over total items of the newest
:data:`RATES_KEPT` samples, more when those cover fewer than
:data:`RATE_WINDOW_UNITS` items, so a few small daily runs cannot outvote a
first read) and fall back to a measured seed (``status.SEED_RATE_S``). It is local, not a
graph record: the rate is measured where the worker runs, the project's status
record is written by ``settle``, which never sees an attempt's timing, and a
new property would need an IA allowlist change. It holds numbers only, under
the same file rules as the status file. Two attempts that finish at the same
moment can lose one sample (read, merge, rename); a lost sample only leaves the
rate a little older.

**Operator binding and pause**. The first write of a
project's status file (normally its ``register``) records ``operator_dir``,
the operator data dir in force (``NM_KIROCREW_DATA_DIR``, else the app's
``data`` dir), and ``graph_id``. The requeue sweep only resumes a project
bound to its own operator dir and graph (:func:`sweep_allows`): otherwise a
supervisor started from another data dir could resume another run's task. A
file from an older version carries no binding; only the app's own operator (its
default data dir, whether or not ``NM_KIROCREW_DATA_DIR`` names it) sweeps it. ``pause`` sets ``paused`` here; while it
is set neither the sweep nor ``step`` starts the project's work again, until
``resume`` clears it.

@module neptune_memory.backfill.local_status
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import math
import os
import re
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Tuple, Union

from neptune_memory.backfill.notify import (GRAPH_KEY_RE, _move, _redact, adopt_outbox,
                                            alias_key, data_dir, graph_dir, graph_key,
                                            outbox_owners, private_dir, scope_hex)


def path(scope_iri: str, home: Optional[Path] = None) -> Path:
    """``backfill-status/<graph-key>/<scope-hex>.json`` (flat with no graph);
    an older flat file of this graph is moved there first (:func:`adopt_legacy`).
    When it could not move (a file system with no hard links, a refused
    directory) and this graph has no file of its own, the flat file is the
    project's file still (:func:`legacy_path`)."""
    _adopt_quietly(scope_iri, home)
    return legacy_path("backfill-status", scope_iri, home)


def _adopt_quietly(scope_iri: str, home: Optional[Path] = None) -> None:
    try:
        adopt_legacy(scope_iri, home)
    except OSError as exc:
        # A refused move (a symlinked directory) leaves the flat file in place.
        print(f"[neptune-memory-backfill] local files not moved: {type(exc).__name__}",
              file=sys.stderr)


def legacy_path(sub: str, scope_iri: str, home: Optional[Path] = None) -> Path:
    """``<sub>/<graph-key>/<hex>.json``, or the flat ``<sub>/<hex>.json`` when
    that is absent and the flat one is this graph's: its flat status file is
    :func:`legacy_ours` (or absent, as :func:`adopt_legacy` decides)."""
    hexid = scope_hex(scope_iri)
    new = graph_dir(sub, home) / f"{hexid}.json"
    key = graph_key()
    if not key or os.path.lexists(new):
        return new
    # This graph's endpoint-named directory when its file
    # could not move.
    alias = alias_key()
    if alias and _alias_ours(data_dir(home), hexid, os.environ):
        old = data_dir(home) / sub / alias / f"{hexid}.json"
        if os.path.lexists(old) and not _linked_dirs(old):
            return old
    flat = data_dir(home) / sub / f"{hexid}.json"
    if os.path.lexists(flat) and _flat_ours(data_dir(home), hexid, key, os.environ):
        return flat
    return new


# ── older flat files ─────────────────────

def legacy_ours(doc: Optional[dict], graph_id: str) -> bool:
    """A flat status file belongs to graph ``graph_id``: bound to it, or to no
    graph (written with none set). An unreadable one belongs to none."""
    if not isinstance(doc, dict):
        return False
    bound = doc.get("graph_id")
    return not bound or bound == graph_id


#: ``<data dir>/backfill-adopt/<hex>.claim``: the graph key that began moving
#: the scope's flat files, written under :func:`adopt_lock` before the first
#: move, so only that graph finishes an interrupted move.
CLAIM_DIR = "backfill-adopt"


def read_claim(root: Path, hexid: str) -> Optional[str]:
    """The graph key that claimed the scope's flat files, or None."""
    p = Path(root) / CLAIM_DIR / f"{hexid}.claim"
    if _linked_dirs(p):
        return None
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(fd, "r", encoding="utf-8") as f:
        text = f.read(300).strip()
    return text if GRAPH_KEY_RE.match(text) else None


def _flat_ours(root: Path, hexid: str, key: str, env) -> bool:
    """The scope's flat files belong to this graph: its flat status file is
    bound to this graph; or it is bound to no graph (or absent) and the
    scope's claim (:func:`read_claim`) is this graph's; or, with no claim, no
    other graph has begun to take the scope (none holds its status, ledger,
    outbox or daily marker in its directory, nor is named by the outbox move
    record)."""
    flat = root / "backfill-status" / f"{hexid}.json"
    if os.path.lexists(flat):
        doc = _read_json(flat)
        if not legacy_ours(doc, (env.get("NEPTUNE_GRAPH_ID") or "").strip()):
            return False
        if doc.get("graph_id"):
            return True
    # This graph's older endpoint-named directory (alias_key)
    # is this graph too: a claim it wrote, or files it holds, are ours.
    mine = {key, alias_key(env)} - {None}
    claim = read_claim(root, hexid)
    if claim is not None:
        return claim in mine
    others = set(outbox_owners(root, hexid))
    for sub in ("backfill-status", "backfill-requeue"):
        try:
            names = os.listdir(root / sub)
        except OSError:
            continue
        others |= {d for d in names if os.path.lexists(root / sub / d / f"{hexid}.json")}
    return not (others - mine)


def _alias_ours(root: Path, hexid: str, env) -> bool:
    """The scope's files in this graph's endpoint-named directory
    (:func:`notify.alias_key`) are this graph's: that
    directory's status file for the scope is bound to this graph or to none.
    One bound to another graph reached through the same endpoint, or
    unreadable, is not. The directory is named by the endpoint only, so it
    may hold another graph's files: with no status file there, its ledger or
    outbox is this graph's only when a move of the flat files into it began
    under that name (the scope's claim, :func:`read_claim`, names it; that
    move took the ledger and outbox before the status file) and the flat status
    file, if still there, is this graph's (:func:`legacy_ours`)."""
    alias = alias_key(env)
    if not alias:
        return False
    graph = (env.get("NEPTUNE_GRAPH_ID") or "").strip()
    st = Path(root) / "backfill-status" / alias / f"{hexid}.json"
    if os.path.lexists(st):
        doc = _read_json(st)
        if not legacy_ours(doc, graph):
            return False
        # Bound to this graph; or unbound (an older flat file moved here,
        # whose move wrote the claim under this name first): any graph id
        # behind the endpoint could say the same, so only with the claim.
        return bool(doc.get("graph_id")) or read_claim(root, hexid) == alias
    if read_claim(root, hexid) != alias:
        return False
    flat = Path(root) / "backfill-status" / f"{hexid}.json"
    return not os.path.lexists(flat) or legacy_ours(_read_json(flat), graph)


@contextlib.contextmanager
def adopt_lock(root: Path):
    """One move of older flat files at a time on this computer (two graphs may
    both claim a file bound to no graph): ``<data dir>/backfill-adopt.lock``."""
    fd = os.open(private_dir(Path(root)) / "backfill-adopt.lock",
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def adopt_legacy(scope_iri: str, home: Optional[Path] = None, environ=None) -> list:
    """Move the project's older flat files into this graph's subdirectories
    when they are this graph's (:func:`_flat_ours`): the requeue ledger, the
    outbox with its daily marker (``notify.adopt_outbox``), the status file
    last. A flat file bound to another graph stays where it is. Under
    :func:`adopt_lock`, the ownership read again inside it. Idempotent; never
    overwrites or deletes a file's content (``notify._move``). Returns the
    moved paths (new places)."""
    env = os.environ if environ is None else environ
    key = graph_key(env)
    if not key:
        return []
    hexid = scope_hex(scope_iri)
    root = data_dir(home)
    moved = _adopt_alias(root, hexid, key, env)
    ledger = ("backfill-requeue", f"{hexid}.json")
    status = ("backfill-status", f"{hexid}.json")
    if not adopt_outbox(root, hexid, key, dry=True) and not any(
            os.path.lexists(root / sub / name) for sub, name in (ledger, status)):
        return moved
    return moved + _adopt_flat(root, hexid, key, env, ledger, status)


def _adopt_alias(root: Path, hexid: str, key: str, env) -> list:
    """Move the scope's files from this graph's older
    endpoint-named directory (``<sub>/<host>_<port>/``,
    :func:`notify.alias_key`) into ``<sub>/<graph id>/``, when they are this
    graph's (:func:`_alias_ours`), by the rules of the flat move: the ledger,
    the outbox with its daily marker (recorded in ``moved.json`` first), the
    status file last; never over another file (a file this graph already has
    is kept, and so is the old one), never a symlinked directory, never a
    deleted file's content. Returns the moved paths (new places)."""
    alias = alias_key(env)
    if not alias:
        return []
    subs = ("backfill-requeue", "backfill-status")
    name = f"{hexid}.json"
    if not adopt_outbox(root, hexid, key, dry=True, src_dir=alias) and not any(
            os.path.lexists(root / sub / alias / name) for sub in subs):
        return []
    moved = []
    with adopt_lock(root):
        if not _alias_ours(root, hexid, env):
            return []

        def one(sub: str) -> None:
            src_dir = root / sub / alias
            if os.path.islink(src_dir) or os.path.islink(root / sub):
                return  # never moved out of a planted link
            try:
                if _move(src_dir / name, root / sub / key / name):
                    moved.append(root / sub / key / name)
            except OSError:
                pass  # a refused directory: the file stays (legacy_path)

        one("backfill-requeue")
        moved += adopt_outbox(root, hexid, key, src_dir=alias)
        # As the flat move: the status file stays while the outbox could not move.
        if f"{hexid}.jsonl" not in adopt_outbox(root, hexid, key, dry=True, src_dir=alias):
            one("backfill-status")
        # A claim under the endpoint name is any graph's behind that endpoint:
        # once the status file has left the folder, name this graph instead,
        # so files left there later are not taken as this project's.
        if read_claim(root, hexid) == alias and not os.path.lexists(
                root / "backfill-status" / alias / name):
            _replace(root / CLAIM_DIR / f"{hexid}.claim", key)
    return moved


def _adopt_flat(root: Path, hexid: str, key: str, env, ledger: tuple, status: tuple) -> list:
    """The older flat files' move, see :func:`adopt_legacy`."""
    with adopt_lock(root):
        if not _flat_ours(root, hexid, key, env):
            return []
        if read_claim(root, hexid) is None:
            private_dir(root / CLAIM_DIR)
            _replace(root / CLAIM_DIR / f"{hexid}.claim", key)
        moved = []
        try:
            if _move(root / ledger[0] / ledger[1], root / ledger[0] / key / ledger[1]):
                moved.append(root / ledger[0] / key / ledger[1])
        except OSError:
            pass  # a refused ledger directory: the ledger stays flat (legacy_path)
        # The outbox and its daily marker (notify.py owns the outbox), before
        # the status file, which decides ownership: while the outbox stays
        # flat (its move refused) so does the status file, so a reader keeps
        # knowing whose the flat outbox is.
        moved += adopt_outbox(root, hexid, key)
        if f"{hexid}.jsonl" not in adopt_outbox(root, hexid, key, dry=True):
            if _move(root / status[0] / status[1], root / status[0] / key / status[1]):
                moved.append(root / status[0] / key / status[1])
    return moved


def read(scope_iri: str, home: Optional[Path] = None) -> Optional[dict]:
    """The file's JSON, or None when absent, unreadable or under a symlink."""
    return _read_json(path(scope_iri, home))


def _linked_dirs(p: Path) -> bool:
    """A directory above ``p`` is a symlink: every one up to and including
    ``neptune-memory`` (as :func:`notify.private_dir` refuses on write), else
    the two above ``p``."""
    chain = list(Path(p).parents)
    top = next((i for i, d in enumerate(chain) if d.name == "neptune-memory"), None)
    return any(os.path.islink(d) for d in (chain[:top + 1] if top is not None else chain[:2]))


def _read_json(p: Path) -> Optional[dict]:
    if _linked_dirs(p):
        return None
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(fd, "r", encoding="utf-8") as f:
        try:
            data = json.loads(f.read())
        except ValueError:
            return None
    return data if isinstance(data, dict) else None


def write(scope_iri: str, payload: dict, home: Optional[Path] = None) -> Path:
    """Replace the file with ``payload`` (plus ``host`` and ``written_at``)."""
    return _write_at(path(scope_iri, home), payload)


def _write_at(p: Path, payload: dict) -> Path:
    private_dir(p.parent)
    body = dict(payload)
    body.setdefault("host", socket.gethostname())
    # The first write binds the project to this operator dir and graph.
    body.setdefault("operator_dir", operator_dir())
    graph = (os.environ.get("NEPTUNE_GRAPH_ID") or "").strip()
    if graph:
        body.setdefault("graph_id", graph)
    body["written_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    text = _redact(json.dumps(body, sort_keys=True))
    _replace(p, text)
    return p


def _replace(p: Path, text: str) -> None:
    """Write ``text`` to ``p`` (0600): a sibling renamed into place, never
    through a symlink."""
    if os.path.islink(p):
        raise OSError(errno.ELOOP, "refusing a symlinked status file", str(p))
    # Write a sibling and rename it into place, so a write that dies part way
    # leaves the previous answer.
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, text.encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def _file_lock(p: Path):
    """One read-merge-write of the status file ``p`` at a time, across
    processes and threads: ``fcntl.flock`` on the sidecar ``<name>.lock``
    (graph MEDIUM-3, swe M3: the daily sync job's records and a person's
    ``pause`` both rewrite the file). The write itself stays a rename
    (:func:`_replace`), so a reader never sees a part-written file."""
    private_dir(p.parent)
    lock = p.with_name(f"{p.name}.lock")
    if os.path.islink(lock):
        raise OSError(errno.ELOOP, "refusing a symlinked status lock", str(lock))
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _modify(scope_iri: str, home: Optional[Path], change) -> Path:
    """Read the file, apply ``change`` to its JSON (``{}`` when absent) and
    write it back, all under :func:`_file_lock`."""
    p = path(scope_iri, home)
    with _file_lock(p):
        current = _read_json(p) or {}
        change(current)
        return _write_at(p, current)


def update(scope_iri: str, home: Optional[Path] = None, **fields) -> Path:
    """Merge ``fields`` into the file (created when absent)."""
    return _modify(scope_iri, home, lambda current: current.update(fields))


def operator_dir(environ=None) -> str:
    """The operator data dir in force: ``NM_KIROCREW_DATA_DIR``, else the
    NeptuneMemory app's ``data`` dir (``cli.config_path``'s directory)."""
    from neptune_memory.backfill.cli import config_path
    env = os.environ if environ is None else environ
    return os.path.normpath(str(config_path(env).parent))


def sweep_allows(doc: Optional[dict], environ=None) -> tuple:
    """``(True, "")`` when this process's requeue sweep may resume the project
    whose status file is ``doc``; else ``(False, why)``.

    Refused: a paused project; one bound to another operator dir or graph;
    an unbound (older) one unless this operator dir is the app's default."""
    env = os.environ if environ is None else environ
    doc = doc if isinstance(doc, dict) else {}
    if doc.get("paused"):
        return False, "paused"
    bound = doc.get("operator_dir")
    if bound is None:
        # The app's own operator may name its data dir explicitly (nmbridge
        # sets NM_KIROCREW_DATA_DIR for its children): compare paths.
        default = {k: v for k, v in env.items() if k != "NM_KIROCREW_DATA_DIR"}
        if operator_dir(env) != operator_dir(default):
            return False, "not bound to an operator dir; this sweep is an isolated operator's"
    elif os.path.normpath(str(bound)) != operator_dir(env):
        return False, f"bound to operator dir {bound}"
    graph, mine = doc.get("graph_id"), (env.get("NEPTUNE_GRAPH_ID") or "").strip()
    if graph and mine and graph != mine:
        return False, f"bound to graph {graph}"
    return True, ""


def paused(scope_iri: str, home: Optional[Path] = None) -> Optional[dict]:
    """The project's ``paused`` record (``at``, ``reason``), or None."""
    doc = read(scope_iri, home) or {}
    got = doc.get("paused")
    return got if isinstance(got, dict) else None


def set_paused(scope_iri: str, record: Optional[dict], home: Optional[Path] = None) -> Path:
    """Set (a dict) or clear (None) the project's ``paused`` record."""
    def change(current: dict) -> None:
        if record is None:
            current.pop("paused", None)
        else:
            current["paused"] = record
    return _modify(scope_iri, home, change)


def record_attempt(scope_iri: str, *, verb: str, code: int, reason: str,
                   now: Optional[str] = None, home: Optional[Path] = None,
                   key: Union[str, Tuple[str, ...]] = "last_sync_attempt") -> Path:
    """Record how a verb ended (R43 ``last_sync_attempt``).

    ``key`` names the field, or fields, the record is written to; several
    get the same record in one locked write. The daily sync job also writes
    ``last_scheduled_attempt``, which later verbs leave alone."""
    ts = now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    keys = (key,) if isinstance(key, str) else tuple(key)
    record = {"time": ts, "verb": verb, "result": code, "reason": reason}
    return update(scope_iri, home, **{k: dict(record) for k in keys})


# ── the rates file ─────────────────────────────────────────────

#: Fewest newest samples the rate is taken over; the rate is their total
#: seconds over their total items.
RATES_KEPT = 5
#: Items the samples the rate is taken over must reach: when the newest
#: RATES_KEPT cover fewer (five 12-item daily runs), older samples are added
#: until they do, so small runs cannot outvote a first read of 144 items.
RATE_WINDOW_UNITS = 100
#: Samples stored per family: enough 12-item samples to reach
#: RATE_WINDOW_UNITS twice over.
RATES_STORED = 20
#: A family name as the registry spells an adapter (``registry.ADAPTER_RE``
#: shape: lowercase slug).
_FAMILY_RE = re.compile(r"\A[a-z][a-z0-9-]{0,31}\Z")


def rates_path(home: Optional[Path] = None) -> Path:
    return data_dir(home) / "backfill-rates.json"


def _count(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def _seconds(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0


def _families(doc: Optional[dict]) -> dict:
    """The file's ``families`` object; ``{}`` when it is any other shape, so a
    damaged file is no rate and the next write replaces it."""
    fams = (doc or {}).get("families")
    return fams if isinstance(fams, dict) else {}


def _samples(doc: Optional[dict], family: str) -> list:
    fam = _families(doc).get(family) or {}
    raw = fam.get("samples") if isinstance(fam, dict) else None
    return [s for s in (raw if isinstance(raw, list) else [])
            if isinstance(s, dict) and _count(s.get("units")) and _seconds(s.get("seconds"))]


def _window(samples: list) -> list:
    """The newest samples the rate is taken over: at least RATES_KEPT, more
    until they cover RATE_WINDOW_UNITS items (or none are left)."""
    kept = samples[-RATES_KEPT:]
    rest = samples[:-RATES_KEPT] if len(samples) > RATES_KEPT else []
    while rest and sum(s["units"] for s in kept) < RATE_WINDOW_UNITS:
        kept.insert(0, rest.pop())
    return kept


def read_rates(home: Optional[Path] = None) -> dict:
    """family -> ``{s_per_unit, units, seconds, samples}`` over the newest
    samples (at least :data:`RATES_KEPT`, more until they cover
    :data:`RATE_WINDOW_UNITS` items); ``{}`` when the file is absent,
    unreadable or under a symlink.
    A sample that is not a positive count and a positive finite time is
    skipped, never read as a rate."""
    doc = _read_json(rates_path(home))
    out = {}
    for family in _families(doc):
        if not isinstance(family, str) or not _FAMILY_RE.match(family):
            continue
        kept = _window(_samples(doc, family)[-RATES_STORED:])
        if not kept:
            continue
        units = sum(s["units"] for s in kept)
        seconds = float(sum(s["seconds"] for s in kept))
        out[family] = {"s_per_unit": seconds / units, "units": units, "seconds": seconds,
                       "samples": len(kept)}
        # A sample that counted the parts its items were read
        # in (a long review or document is several) also gives a rate per
        # part; older samples have none and are left out of it.
        with_parts = [s for s in kept if _count(s.get("parts"))]
        if with_parts:
            parts = sum(s["parts"] for s in with_parts)
            out[family].update(s_per_part=sum(s["seconds"] for s in with_parts) / parts,
                               parts=parts)
    return out


def record_rate(family: str, units: int, seconds: float, *, now: Optional[str] = None,
                home: Optional[Path] = None, parts: Optional[int] = None) -> Path:
    """Add one attempt's measurement (``units`` items covered in ``seconds``,
    read in ``parts`` parts when counted) for ``family``; keep the newest
    :data:`RATES_STORED`.

    @raises ValueError on a family that is not a slug, a count that is not a
        positive int, or a time that is not positive and finite
    @raises OSError when the file or a directory on its path is a symlink
    """
    if not isinstance(family, str) or not _FAMILY_RE.match(family):
        raise ValueError("not a source family")
    if not _count(units) or not _seconds(seconds):
        raise ValueError("a rate needs a positive item count and time")
    p = rates_path(home)
    private_dir(p.parent)
    doc = _read_json(p) or {}
    families = {k: {"samples": _samples(doc, k)[-RATES_STORED:]}
                for k in _families(doc)
                if isinstance(k, str) and _FAMILY_RE.match(k)}
    kept = families.setdefault(family, {"samples": []})["samples"]
    sample = {"units": units, "seconds": round(float(seconds), 3),
              "at": now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    if _count(parts) and parts >= units:
        sample["parts"] = parts
    kept.append(sample)
    families[family]["samples"] = kept[-RATES_STORED:]
    _replace(p, json.dumps({"v": 1, "families": families}, sort_keys=True))
    return p
