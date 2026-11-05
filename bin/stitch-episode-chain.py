#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Retroactive episode chain stitching — graph + local JSONL.

Creates memory:precededBy edges (newer→older) and memory:chainHead
pointers for existing Episodes that predate the forward-looking chain.

Modes:
  --graph     Stitch graph episodes (requires Neptune container or endpoint)
  --local     Stitch local JSONL episodes (adds prev_episode_id field)
  --both      Both (default)

Graph stitching:
  Per-session: find all Episodes linked to each Session, order by
  dcterms:created, MERGE precededBy edges between adjacent pairs,
  set chainHead on Session to the latest Episode.

Local stitching:
  Per-JSONL-file: read episodes, sort by timestamp, add prev_episode_id
  field to each doc, rewrite the file atomically.

Usage:
  NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:9876 \
    python3 bin/stitch-episode-chain.py --graph

  python3 bin/stitch-episode-chain.py --local

  python3 bin/stitch-episode-chain.py --both  # default
"""
import argparse
import glob
import gzip
import json
import os
import stat
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def stitch_graph(dry_run: bool = False):
    """Stitch graph episodes into per-session chains."""
    from neptune_memory.graph import _query_read, CypherBatch
    from neptune_memory.vocab import (
        MEMORY_SESSION, MEMORY_EPISODE, MEMORY_PRECEDED_BY,
        MEMORY_CHAIN_HEAD, DCTERMS_IS_PART_OF, DCTERMS_CREATED,
    )

    # Find all Sessions that have Episodes
    print("Finding sessions with episodes...")
    sessions = _query_read(
        f"MATCH (e:`{MEMORY_EPISODE}`)-[:`{DCTERMS_IS_PART_OF}`]->(s:`{MEMORY_SESSION}`) "
        f"RETURN DISTINCT s.id AS sid")
    print(f"Found {len(sessions)} sessions with episodes")

    total_edges = 0
    total_heads = 0
    failed_sessions = 0

    for i, row in enumerate(sessions):
        sid = row["sid"]

        try:
                # Get all Episodes in this session, ordered by created timestamp
            episodes = _query_read(
                f"MATCH (e:`{MEMORY_EPISODE}`)-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
                f"RETURN e.id AS eid, e.`{DCTERMS_CREATED}` AS created "
                f"ORDER BY e.`{DCTERMS_CREATED}`, e.id",
                {"sid": sid})

            if len(episodes) == 1:
                # Single episode — just set chainHead if missing
                eid = episodes[0]["eid"]
                existing_head = _query_read(
                    f"MATCH (s {{id: $sid}})-[:`{MEMORY_CHAIN_HEAD}`]->(:`{MEMORY_EPISODE}`) "
                    f"RETURN count(*) AS cnt",
                    {"sid": sid})
                if not existing_head or existing_head[0]["cnt"] == 0:
                    if not dry_run:
                        batch = CypherBatch()
                        batch.add(
                            f"MATCH (s:`{MEMORY_SESSION}` {{id: $sid}}), (h {{id: $eid}}) "
                            f"CREATE (s)-[:`{MEMORY_CHAIN_HEAD}`]->(h)",
                            {"sid": sid, "eid": eid})
                        batch.execute(retry_on_conflict=True)
                    total_heads += 1
                continue

            if len(episodes) < 2:
                continue

            # Build precededBy chain: newer → older
            batch = CypherBatch()
            edges_in_batch = 0

            for j in range(1, len(episodes)):
                newer = episodes[j]["eid"]
                older = episodes[j - 1]["eid"]
                # MERGE is idempotent — safe to re-run
                batch.add(
                    f"MATCH (curr:`{MEMORY_EPISODE}` {{id: $curr}}), "
                    f"(prev:`{MEMORY_EPISODE}` {{id: $prev}}) "
                    f"MERGE (curr)-[:`{MEMORY_PRECEDED_BY}`]->(prev)",
                    {"curr": newer, "prev": older})
                edges_in_batch += 1

            # Set chainHead to the latest Episode
            latest = episodes[-1]["eid"]
            batch.add(
                f"MATCH (s:`{MEMORY_SESSION}` {{id: $sid}}) "
                f"OPTIONAL MATCH (s)-[old:`{MEMORY_CHAIN_HEAD}`]->(:`{MEMORY_EPISODE}`) DELETE old "
                f"WITH DISTINCT s "
                f"MATCH (head {{id: $head}}) "
                f"CREATE (s)-[:`{MEMORY_CHAIN_HEAD}`]->(head)",
                {"sid": sid, "head": latest})

            if not dry_run:
                batch.execute(retry_on_conflict=True)

            total_edges += edges_in_batch
            total_heads += 1

            if (i + 1) % 50 == 0:
                print(f"  ... {i + 1}/{len(sessions)} sessions, {total_edges} edges, {total_heads} heads")
        except Exception as e:
            failed_sessions += 1
            print(f"  ERROR session {sid}: {e}", file=sys.stderr)

    print(f"Graph stitching complete: {total_edges} precededBy edges, {total_heads} chainHead pointers"
          + (f", {failed_sessions} failed sessions" if failed_sessions else ""))
    return total_edges, total_heads


def _is_episode_type(type_val) -> bool:
    """Check if @type indicates an Episode — handles string or list (JSON-LD)."""
    if isinstance(type_val, str):
        return type_val.endswith("Episode")
    if isinstance(type_val, list):
        return any(isinstance(t, str) and t.endswith("Episode") for t in type_val)
    return False


def stitch_local(episodes_dir: str | None = None, dry_run: bool = False):
    """Stitch local JSONL episode files — add prev_episode_id field."""
    from pathlib import Path

    base = episodes_dir or os.path.join(
        os.path.expanduser("~"), ".local", "share", "neptune-memory", "episodes")
    if not os.path.isdir(base):
        print(f"Episodes directory not found: {base}")
        return 0

    # Find all JSONL and .jsonl.gz files
    all_files = (
        glob.glob(os.path.join(base, "**", "*.jsonl"), recursive=True) +
        glob.glob(os.path.join(base, "**", "*.jsonl.gz"), recursive=True))

    # Sort by first episode's dcterms:created timestamp (not mtime).
    # mtime is unreliable for archived/restored/rotated files.
    # Peek at the first JSON line to extract the timestamp.
    def _first_episode_ts(filepath):
        """Return earliest dcterms:created across all episodes in a file."""
        is_gz = filepath.endswith(".gz")
        min_ts = None
        try:
            fd = os.open(filepath, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return ''
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                os.close(fd)
                return ''
            if is_gz:
                raw = os.fdopen(fd, "rb")
                fd = -1
                try:
                    with gzip.open(raw, "rt", errors="replace") as f:
                        for line in f:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                doc = json.loads(line)
                                ts = doc.get("dcterms:created", "") if isinstance(doc, dict) else ""
                                if ts and (min_ts is None or ts < min_ts):
                                    min_ts = ts
                            except (json.JSONDecodeError, ValueError):
                                continue
                finally:
                    raw.close()
            else:
                f = os.fdopen(fd, "rt", errors="replace")
                fd = -1
                try:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            doc = json.loads(line)
                            ts = doc.get("dcterms:created", "") if isinstance(doc, dict) else ""
                            if ts and (min_ts is None or ts < min_ts):
                                min_ts = ts
                        except (json.JSONDecodeError, ValueError):
                            continue
                finally:
                    f.close()
        except OSError:
            if fd >= 0:
                os.close(fd)
        return min_ts or ''

    files = sorted(all_files, key=_first_episode_ts)

    print(f"Found {len(files)} JSONL files in {base}")
    total_patched = 0

    # Track last episode per session across files for cross-file stitching
    session_last_episode = {}  # session_id → (episode_id, created_ts)

    for filepath in files:
        # Read episodes from file (O_NOFOLLOW + fstat for symlink protection, CN-034)
        docs = []
        is_gz = filepath.endswith(".gz")
        try:
            fd = os.open(filepath, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError as e:
            print(f"  SKIP {filepath}: {e}")
            continue
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                print(f"  SKIP {filepath}: not a regular file owned by us")
                os.close(fd)
                continue
            # Wrap fd in a Python file object — ownership transfers to raw/f.
            # GzipFile.close() does NOT close a passed-in fileobj (only one
            # it opened by name), so we must close raw explicitly after f.
            if is_gz:
                raw = os.fdopen(fd, "rb")
                fd = -1  # ownership transferred to raw
                try:
                    with gzip.open(raw, "rt", errors="replace") as f:
                        for line in f:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                docs.append(json.loads(line))
                            except (json.JSONDecodeError, ValueError):
                                docs.append(line)
                finally:
                    raw.close()  # close underlying fd — GzipFile won't
            else:
                f = os.fdopen(fd, "rt", errors="replace")
                fd = -1  # ownership transferred to f
                try:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            docs.append(json.loads(line))
                        except (json.JSONDecodeError, ValueError):
                            docs.append(line)
                finally:
                    f.close()
        except OSError as e:
            print(f"  SKIP {filepath}: {e}")
            if fd >= 0:
                os.close(fd)
            continue

        if not docs:
            continue

        # Sort by timestamp (preserve original order for non-episode docs)
        episode_docs = [(i, d) for i, d in enumerate(docs)
                        if isinstance(d, dict) and _is_episode_type(d.get("@type"))]

        if not episode_docs:
            continue

        # Sort ALL episodes by created timestamp to get correct chain order
        episode_docs.sort(key=lambda x: x[1].get("dcterms:created", ""))

        # Add prev_episode_id — within-file chain (per session) + cross-file via session tracking
        patched = 0

        # Group episodes by session_id for within-file chaining —
        # only chain episodes with the same memory:session_id.
        from collections import defaultdict
        session_groups = defaultdict(list)
        for idx, doc in episode_docs:
            sid = doc.get("memory:session_id", "")
            session_groups[sid].append((idx, doc))

        for sid, group in session_groups.items():
            # For the first episode in this session group, check cross-file linkage
            first_idx, first_doc = group[0]
            if not first_doc.get("memory:prev_episode_id"):
                if sid and sid in session_last_episode:
                    prev_id, _prev_ts = session_last_episode[sid]
                    if prev_id:
                        docs[first_idx]["memory:prev_episode_id"] = prev_id
                        patched += 1

            # Within-file chain for this session
            for j in range(1, len(group)):
                idx, doc = group[j]
                if doc.get("memory:prev_episode_id"):
                    continue  # already stitched
                prev_idx, prev_doc = group[j - 1]
                prev_id = prev_doc.get("@id", "")
                if prev_id:
                    docs[idx]["memory:prev_episode_id"] = prev_id
                    patched += 1

            # Update session tracking with the last episode in this session group
            last_idx, last_doc = group[-1]
            last_id = last_doc.get("@id", "")
            last_created = last_doc.get("dcterms:created", "")
            if sid and last_id:
                existing = session_last_episode.get(sid)
                if not existing or last_created > existing[1]:
                    session_last_episode[sid] = (last_id, last_created)

        if patched == 0:
            continue

        if not dry_run:
            # Rewrite file atomically
            tmp = filepath + f".{os.getpid()}.tmp"
            try:
                # O_CREAT|O_EXCL|O_NOFOLLOW for symlink protection (CN-034)
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                if is_gz:
                    raw = os.fdopen(fd, "wb")
                    fd = -1  # ownership transferred
                    try:
                        with gzip.open(raw, "wt") as f:
                            for doc in docs:
                                if isinstance(doc, str):
                                    f.write(doc if doc.endswith("\n") else doc + "\n")
                                else:
                                    f.write(json.dumps(doc, ensure_ascii=False, separators=(",", ":")) + "\n")
                        raw.flush()
                        os.fsync(raw.fileno())
                    finally:
                        raw.close()
                else:
                    f = os.fdopen(fd, "wt")
                    fd = -1  # ownership transferred
                    try:
                        for doc in docs:
                            if isinstance(doc, str):
                                f.write(doc if doc.endswith("\n") else doc + "\n")
                            else:
                                f.write(json.dumps(doc, ensure_ascii=False, separators=(",", ":")) + "\n")
                        f.flush()
                        os.fsync(f.fileno())
                    finally:
                        f.close()
                os.chmod(tmp, os.lstat(filepath).st_mode)
                os.replace(tmp, filepath)
            except Exception as e:
                print(f"  FAIL {filepath}: {e}")
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                continue

        total_patched += patched

    print(f"Local stitching complete: {total_patched} episodes patched with prev_episode_id")
    return total_patched


def main():
    parser = argparse.ArgumentParser(description="Retroactive episode chain stitching")
    parser.add_argument("--graph", action="store_true", help="Stitch graph episodes")
    parser.add_argument("--local", action="store_true", help="Stitch local JSONL episodes")
    parser.add_argument("--both", action="store_true", help="Both (default)")
    parser.add_argument("--dry-run", action="store_true", help="Preview without writing")
    parser.add_argument("--episodes-dir", help="Override local episodes directory")
    args = parser.parse_args()

    if not args.graph and not args.local:
        args.both = True

    if args.both or args.local:
        stitch_local(episodes_dir=args.episodes_dir, dry_run=args.dry_run)

    if args.both or args.graph:
        stitch_graph(dry_run=args.dry_run)


if __name__ == "__main__":
    main()
