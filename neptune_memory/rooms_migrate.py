# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Move local room posts into the graph.

Room posts used to follow NEPTUNE_MEMORY_EPISODE_STORAGE, so with the
fleet default (local) they were written only to this host's room files
under ROOM_RUN_ROOT. Since 2.42.2 RoomPost writes only to the graph and
the feed reads only the graph. This module copies the local posts into
the graph so they stay in search and in the room's history. It is run by
hand with bin/rooms-migrate-to-graph, once per host and user
(rooms-design §3.7).

Each local post keeps its id (E-...), author, text, abstract, session,
scope and created time. Posts are stitched into the room's graph chain in
posting-time order (ties by id), between the graph posts already there:
interleaving with graph posts and other hosts' posts is the normal case.

Every chain change is one splice transaction with its own preconditions:
the link it replaces (X precededBy Y, or the room's chainHead -> Y) still
exists and none of the inserted posts is on a chain. A failed precondition
writes nothing; the chain is re-read and the splice recomputed. A splice
inserts at most SPLICE_MAX posts, so a transaction stays small however
many local posts a room has. An interrupted run leaves a valid chain plus
nodes not yet linked; the next run links them. Posts spliced below an
agent's saved feed cursor are not shown in its feed (they were delivered
by the local feed already); search finds them.

Post nodes are written off the chain first, with the same guarded write
as RoomPost (_room_post_graph_write, append=False). A node already in the
graph is reused only if its audience is this room and its author the
local record's author; any other node with the id is a conflict and is
skipped. The tool is a non-agent process (USI v10.1): run from a shell
with no neptune-memory-state/session-id, it has no session, so migrated
nodes get no prov:wasGeneratedBy Interaction, like supervisor writes. Each
post keeps its own author and posting session.
"""
from __future__ import annotations

import datetime
import os
import random
import re
import time
from typing import Callable, Optional

_ROOM_DIR_RE = re.compile(r"^ORG-[0-9a-f]{8}$")

SPLICE_MAX = 20
"""Most posts one splice transaction inserts."""

SPLICE_ATTEMPTS = 5
"""Failed splice preconditions in a row (with backoff) before a room gives
up; its remaining posts are reported splice_failed and a re-run resumes."""

CHAIN_WALK_MAX = 100_000
"""Bound on the room chain walk (a cycle or fork must not loop forever)."""


def _local_rooms() -> list[str]:
    """Short ids (ORG-xxxxxxxx) of the room run directories on this host."""
    from neptune_memory.rooms import ROOM_RUN_ROOT
    try:
        names = os.listdir(ROOM_RUN_ROOT)
    except FileNotFoundError:
        return []
    return sorted(n for n in names if _ROOM_DIR_RE.match(n))


def _local_posts(sid: str) -> list[dict]:
    """The room's local records, oldest first, one per id (first copy wins).

    Ids are compared resolved, so E-x and episode/E-x are one post (two
    copies of one post in a splice would link it to itself).
    """
    from neptune_memory.episodes import read_room_file_family
    from neptune_memory.graph import _resolve_id  # type: ignore[attr-defined]
    from neptune_memory.rooms import room_run_path
    run_dir = room_run_path(sid)
    if run_dir is None:
        return []
    recs = read_room_file_family(cwd=run_dir, session_id=sid, limit=10 ** 9)
    seen: set = set()
    out: list[dict] = []
    for r in reversed(recs):
        i = r.get("@id") and _resolve_id(r["@id"])
        if i and i not in seen:
            seen.add(i)
            out.append(r)
    return out


def _ts(value) -> Optional[datetime.datetime]:
    """Parse an ISO-8601 time from either store; naive means UTC."""
    s = str(value or "").strip().replace(" ", "T")
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # Normalize the fraction to 6 digits (Python 3.10 fromisoformat
    # accepts only 3 or 6).
    m = re.match(r"^(.*T\d\d:\d\d:\d\d)(?:\.(\d+))?(.*)$", s)
    if m:
        frac = (m.group(2) or "")[:6].ljust(6, "0")
        s = f"{m.group(1)}.{frac}{m.group(3)}"
    try:
        t = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)


def _fmt(t: datetime.datetime) -> str:
    """The graph's created format (graph._now): UTC, milliseconds, Z."""
    t = t.astimezone(datetime.timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def _key(t: Optional[datetime.datetime], eid: str):
    """Posting-time order, ties by id; an unknown time sorts oldest."""
    return (t or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc), eid)


def migrate(apply: bool = False,
            out: Callable[[str], None] = print) -> dict:
    """Plan (dry run) or apply the migration. Returns per-room counts.

    Result: {"rooms": {sid: {...}}, "errors": n}. Each room entry has
    found, in_graph, to_write, to_insert, written, inserted, splices,
    skipped and a status: ok | dry_run | no_room | partial | failed.
    """
    report: dict = {"rooms": {}, "errors": 0}
    for sid in _local_rooms():
        entry = {"found": 0, "in_graph": 0, "to_write": 0, "to_insert": 0,
                 "written": 0, "inserted": 0, "splices": 0, "skipped": [],
                 "status": "ok"}
        report["rooms"][sid] = entry
        try:
            _migrate_room(sid, entry, apply, out)
        except Exception as exc:  # noqa: BLE001
            # One bad room (unsafe run dir, graph error) must not stop the
            # others; the run is idempotent, so re-run after fixing it.
            entry["status"] = "failed"
            out(f"{sid}: failed: {type(exc).__name__}: {str(exc)[:200]}")
        if entry["status"] in ("failed", "partial"):
            report["errors"] += max(1, len(entry["skipped"]))
    return report


def _read_chain(room_iri: str) -> list[dict]:
    """The room's chain, newest first: [{id, t}]. Raises on a fork or cycle."""
    from neptune_memory.graph import _query_read  # type: ignore[attr-defined]
    from neptune_memory.vocab import (
        DCTERMS_CREATED, MEMORY_CHAIN_HEAD, MEMORY_EPISODE, MEMORY_PRECEDED_BY,
    )
    rows = _query_read(
        f"MATCH (r {{id: $rid}})-[:`{MEMORY_CHAIN_HEAD}`]->(h:`{MEMORY_EPISODE}`) "
        f"RETURN h.id AS id, h.`{DCTERMS_CREATED}` AS t", {"rid": room_iri})
    if len(rows) > 1:
        raise RuntimeError(f"room has {len(rows)} chain heads")
    chain: list[dict] = []
    seen: set = set()
    while rows:
        cur = rows[0]
        if cur["id"] in seen or len(chain) >= CHAIN_WALK_MAX:
            raise RuntimeError(f"room chain loops or is too long at {cur['id']}")
        seen.add(cur["id"])
        chain.append({"id": cur["id"], "t": _ts(cur.get("t"))})
        rows = _query_read(
            f"MATCH (p {{id: $id}})-[:`{MEMORY_PRECEDED_BY}`]->(q:`{MEMORY_EPISODE}`) "
            f"RETURN q.id AS id, q.`{DCTERMS_CREATED}` AS t", {"id": cur["id"]})
        if len(rows) > 1:
            raise RuntimeError(f"room chain forks below {cur['id']}")
    return chain


def _next_splice(chain: list[dict], cands: list[dict]):
    """First run of candidates to insert: (x, y, run).

    *chain* is newest first; *cands* newest first by _key. Merging the two
    in posting-time order puts each candidate between the chain post just
    newer (x, or None for the head) and the one just older (y, or None
    for the tail). Returns the first maximal run sharing one (x, y), cut
    to SPLICE_MAX, or None when there is nothing to insert.
    """
    if not cands:
        return None
    i = 0                       # chain index of y (first chain post older)
    x = None
    run: list[dict] = []
    for c in cands:
        while i < len(chain) and _key(chain[i]["t"], chain[i]["id"]) > _key(c["t"], c["id"]):
            if run:
                return x, chain[i]["id"] if i < len(chain) else None, run
            x = chain[i]["id"]
            i += 1
        run.append(c)
        if len(run) == SPLICE_MAX:
            break
    y = chain[i]["id"] if i < len(chain) else None
    return x, y, run


def _splice(room_iri: str, x: Optional[str], y: Optional[str], run: list[str]) -> bool:
    """Insert *run* (newest first) between x and y in one guarded transaction.

    x None: run goes at the head (room chainHead -> y moves to run[0]).
    y None: run goes at the tail (x has no predecessor yet).
    Preconditions: the replaced link exists, and no run post is on a chain.
    Returns False (nothing written) when a precondition fails.
    """
    from neptune_memory.graph import (  # type: ignore[attr-defined]
        ConflictRetryExhausted, _now, _query_write,
    )
    from neptune_memory.vocab import (
        DCTERMS_MODIFIED, MEMORY_CHAIN_HEAD, MEMORY_EPISODE, MEMORY_PRECEDED_BY,
        MEMORY_ROOM,
    )
    if len(set(run)) != len(run) or x in run or y in run:
        raise ValueError("splice run repeats a post")
    pb, ch, ep = MEMORY_PRECEDED_BY, MEMORY_CHAIN_HEAD, MEMORY_EPISODE
    params: dict = {"rid": room_iri, "ts": _now()}
    match = [f"(r:`{MEMORY_ROOM}` {{id: $rid}})"]
    where: list[str] = []
    for k, pid in enumerate(run):
        params[f"p{k}"] = pid
        match.append(f"(p{k}:`{ep}` {{id: $p{k}}})")
        where += [f"NOT ()-[:`{pb}`]->(p{k})", f"NOT (p{k})-[:`{pb}`]->()",
                  f"NOT ()-[:`{ch}`]->(p{k})"]
    if y is not None:
        params["y"] = y
    if x is None:
        if y is None:
            where.append(f"NOT (r)-[:`{ch}`]->()")
        else:
            match.append(f"(r)-[old:`{ch}`]->(y:`{ep}` {{id: $y}})")
    else:
        params["x"] = x
        if y is None:
            match.append(f"(x:`{ep}` {{id: $x}})")
            where.append(f"NOT (x)-[:`{pb}`]->()")
        else:
            match.append(f"(x:`{ep}` {{id: $x}})-[old:`{pb}`]->(y:`{ep}` {{id: $y}})")
    q = "MATCH " + ", ".join(match)
    if where:
        q += " WHERE " + " AND ".join(where)
    creates = []
    if x is None:
        creates.append(f"(r)-[:`{ch}`]->(p0)")
    else:
        creates.append(f"(x)-[:`{pb}`]->(p0)")
    for k in range(len(run) - 1):
        creates.append(f"(p{k})-[:`{pb}`]->(p{k + 1})")
    if y is not None:
        creates.append(f"(p{len(run) - 1})-[:`{pb}`]->(y)")
    if (x is None and y is not None) or (x is not None and y is not None):
        q += " DELETE old"
    # SET on the room node: a concurrent RoomPost head CAS or another
    # splice then conflicts under MVCC instead of forking the chain.
    q += " CREATE " + ", ".join(creates) + f" SET r.`{DCTERMS_MODIFIED}` = datetime($ts)"
    q += " RETURN count(*) AS n"
    try:
        rows = _query_write(q, params, retry_on_conflict=True)
    except ConflictRetryExhausted:
        # Rolled back: same as a failed precondition (re-read, retry).
        return False
    n = rows[0].get("n") if rows else 0
    if n and n != 1:
        raise RuntimeError(f"splice matched {n} rows (duplicate node ids)")
    return bool(n)


def _migrate_room(sid: str, entry: dict, apply: bool, out) -> None:
    """Plan or migrate one room; updates *entry* in place."""
    from neptune_memory.graph import (  # type: ignore[attr-defined]
        _query_read, _query_write, _redact_secrets, _resolve_id,
    )
    from neptune_memory.server import _room_post_graph_write
    from neptune_memory.vocab import (
        AS_AUDIENCE, DCTERMS_CREATED, MEMORY_CHAIN_HEAD, MEMORY_EPISODE,
        MEMORY_PRECEDED_BY, MEMORY_ROOM, MEMORY_SESSION, PROV_ATTRIBUTED_TO,
        PROV_SOFTWARE_AGENT, SCOPE_KIND_LABELS,
    )
    posts = _local_posts(sid)
    entry["found"] = len(posts)
    room_iri = _resolve_id(f"actor/{sid}")
    if not _query_read(f"MATCH (r:`{MEMORY_ROOM}` {{id: $rid}}) RETURN r.id AS id",
                       {"rid": room_iri}):
        entry["status"] = "no_room" if not posts else "partial"
        if posts:
            entry["skipped"] = [(p["@id"], "no_room") for p in posts]
        out(f"{sid}: {len(posts)} local posts; no memory:Room in the graph: skipped")
        return

    ids = [_resolve_id(p["@id"]) for p in posts]
    short_of = {i: p["@id"] for p, i in zip(posts, ids)}   # id as the file has it
    nodes = {r["id"]: r for r in _query_read(
        f"UNWIND $ids AS i MATCH (e {{id: i}}) "
        f"OPTIONAL MATCH (e)-[:`{AS_AUDIENCE}`]->(aud) "
        f"OPTIONAL MATCH (e)-[:`{PROV_ATTRIBUTED_TO}`]->(au) "
        f"OPTIONAL MATCH (n:`{MEMORY_EPISODE}`)-[:`{MEMORY_PRECEDED_BY}`]->(e) "
        f"OPTIONAL MATCH (o)-[:`{MEMORY_CHAIN_HEAD}`]->(e) "
        f"OPTIONAL MATCH (e)-[:`{MEMORY_PRECEDED_BY}`]->(below) "
        f"RETURN e.id AS id, labels(e) AS labels, collect(DISTINCT aud.id) AS aud, "
        "collect(DISTINCT au.id) AS au, count(n) + count(o) AS linked, "
        "count(below) AS below",
        {"ids": ids})}

    bad: dict[str, str] = {}
    to_write: list[dict] = []
    reuse: list[dict] = []      # nodes already written (earlier run), off the chain
    cands: list[dict] = []      # posts that belong on the chain but are not
    for p, i in zip(posts, ids):
        t = _ts(p.get("dcterms:created"))
        author = p.get("prov:wasAttributedTo")
        author_iri = _resolve_id(author) if author else None
        node = nodes.get(i)
        if node is not None:
            ours = (MEMORY_EPISODE in (node.get("labels") or [])
                    and room_iri in (node.get("aud") or [])
                    and author_iri in (node.get("au") or []))
            if not ours:
                bad[p["@id"]] = "id_conflict"
            elif not node.get("linked") and node.get("below"):
                # Points into a chain but nothing points at it: a splice
                # precondition would fail forever. Leave it for a human.
                bad[p["@id"]] = "dangling_link"
            elif not node.get("linked"):
                if t is None:
                    bad[p["@id"]] = "no_created"
                else:
                    reuse.append({"id": i, "t": t})
                    cands.append({"id": i, "t": t})
            continue
        if not author_iri or not _query_read(
                f"MATCH (a:`{PROV_SOFTWARE_AGENT}` {{id: $a}}) RETURN a.id AS id",
                {"a": author_iri}):
            bad[p["@id"]] = "unknown_author"
        elif not (p.get("dcterms:description") or "").strip():
            bad[p["@id"]] = "empty_text"
        elif t is None:
            bad[p["@id"]] = "no_created"
        else:
            to_write.append(p)
            cands.append({"id": i, "t": t})
    in_graph = len(nodes) - sum(1 for why in bad.values() if why == "id_conflict")
    entry.update(in_graph=in_graph, to_write=len(to_write), to_insert=len(cands),
                 skipped=list(bad.items()))
    out(f"{sid}: {len(posts)} local, {in_graph} in graph, "
        f"{len(to_write)} to write, {len(cands)} to insert")
    if bad:
        out("\n".join(f"  {i}: {why}" for i, why in bad.items()))
        entry["status"] = "partial"
    if not cands:
        return
    if not apply:
        if not bad:
            entry["status"] = "dry_run"
        return

    # 1. Write the post nodes, off the chain.
    scope_labels = list(SCOPE_KIND_LABELS.values())
    failed: list = []
    for p in to_write:
        i = _resolve_id(p["@id"])
        try:
            author_iri = _resolve_id(p["prov:wasAttributedTo"])
            created = _fmt(_ts(p["dcterms:created"]))
            session_iri: Optional[str] = None
            if p.get("memory:session_id"):
                session_iri = _resolve_id(p["memory:session_id"])
                # A session already attributed (to anyone) is left as is.
                _query_write(
                    f"MERGE (s:`{MEMORY_SESSION}` {{id: $sid}}) "
                    f"ON CREATE SET s.`{DCTERMS_CREATED}` = datetime($ts) "
                    f"WITH s WHERE NOT (s)-[:`{PROV_ATTRIBUTED_TO}`]->() "
                    f"MATCH (a:`{PROV_SOFTWARE_AGENT}` {{id: $aid}}) "
                    f"MERGE (s)-[:`{PROV_ATTRIBUTED_TO}`]->(a)",
                    {"sid": session_iri, "ts": created, "aid": author_iri},
                    retry_on_conflict=True)
            scope = p.get("memory:scope_id")
            scope_iri = _resolve_id(scope) if scope else None
            if scope_iri and not _query_read(
                    "MATCH (s {id: $s}) WHERE any(l IN labels(s) WHERE l IN $labels) "
                    "RETURN s.id AS id", {"s": scope_iri, "labels": scope_labels}):
                # Migrated without its scope; reported, not skipped.
                out(f"  {p['@id']}: scope_dropped ({scope})")
                scope_iri = None
            text, _ = _redact_secrets(p["dcterms:description"])
            abstract, _ = _redact_secrets(p.get("dcterms:abstract") or "")
        except Exception:  # noqa: BLE001
            failed.append((p["@id"], "graph_write_failed"))
            continue
        # A concurrent RoomPost moves the room node this write also touches
        # (as:audience); the losing transaction is rolled back, so retry.
        # After each failure, read back: a commit whose response was lost
        # goes to the reuse path, which restores its created time.
        for attempt in range(SPLICE_ATTEMPTS):
            res = _room_post_graph_write(
                p["@id"], text, room_iri, author_iri,
                session_iri=session_iri, scope_id=scope_iri,
                abstract=abstract or None, created=created, append=False)
            if res.get("error") != "graph_write_failed":
                break
            if _query_read(f"MATCH (e:`{MEMORY_EPISODE}` {{id: $i}}) RETURN e.id AS id",
                           {"i": i}):
                reuse.append({"id": i, "t": _ts(p["dcterms:created"])})
                res = {}
                break
            if attempt < SPLICE_ATTEMPTS - 1:
                time.sleep(0.100 * (2 ** (attempt + 1)) + random.uniform(0, 0.100))
        if "error" in res:
            failed.append((p["@id"], res["error"]))
        else:
            entry["written"] += 1
    # Nodes from an earlier run keep "now" if their created SET failed
    # (created_not_set): restore the local time before splicing.
    for c in reuse:
        try:
            _query_write(
                f"MATCH (e:`{MEMORY_EPISODE}` {{id: $eid}}) "
                f"SET e.`{DCTERMS_CREATED}` = datetime($ts)",
                {"eid": c["id"], "ts": _fmt(c["t"])}, retry_on_conflict=True)
        except Exception:  # noqa: BLE001
            failed.append((short_of[c["id"]], "created_not_set"))
    failed_ids = {_resolve_id(i) for i, _ in failed}
    pending = sorted((c for c in cands if c["id"] not in failed_ids),
                     key=lambda c: _key(c["t"], c["id"]), reverse=True)

    # 2. Stitch them into the chain in posting-time order.
    misses = 0
    while pending:
        chain = _read_chain(room_iri)
        on = {c["id"] for c in chain}
        pending = [c for c in pending if c["id"] not in on]
        nxt = _next_splice(chain, pending)
        if nxt is None:
            break
        x, y, run = nxt
        if _splice(room_iri, x, y, [c["id"] for c in run]):
            entry["inserted"] += len(run)
            entry["splices"] += 1
            done = {c["id"] for c in run}
            pending = [c for c in pending if c["id"] not in done]
            misses = 0
        else:
            misses += 1
            # A concurrent RoomPost moved the head (or another migrator the
            # link): back off as the project's retry schedule does, re-read.
            time.sleep(0.100 * (2 ** misses) + random.uniform(0, 0.100))
            if misses >= SPLICE_ATTEMPTS:
                failed += [(short_of[c["id"]], "splice_failed") for c in pending]
                break
    entry["skipped"] += failed
    if entry["skipped"]:
        entry["status"] = "partial"
    out(f"{sid}: wrote {entry['written']}, inserted {entry['inserted']} in "
        f"{entry['splices']} splices, skipped {len(entry['skipped'])}"
        # Plan-time skips were printed above; list only the new ones.
        + "".join(f"\n  {i}: {why}" for i, why in failed))
