# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The run session a Claim minted for a task (USI 3a; not a test module).

Tests that Claim a task and then launch bin/worker-loop themselves must hand
over that session with --session, as the supervisor does: worker-loop never
mints one and blocks the task without it.
"""
from __future__ import annotations


def claimed_session(task_iri: str) -> str:
    """The single Session isPartOf the task, as 'session/s-...'. Fails loudly if
    the claim linked none or more than one (one session per run)."""
    from neptune_memory.graph import _query_read, _resolve_id
    from neptune_memory.vocab import DCTERMS_IS_PART_OF, MEMORY_SESSION
    rows = _query_read(
        f"MATCH (s:`{MEMORY_SESSION}`)-[:`{DCTERMS_IS_PART_OF}`]->(t {{id: $t}}) "
        f"RETURN s.id AS id",
        {"t": _resolve_id(task_iri)})
    ids = sorted({r["id"] for r in rows})
    assert len(ids) == 1, f"expected exactly one claimed run session for {task_iri}, got {ids}"
    # The graph stores the full IRI; the launcher contract (what the
    # supervisor passes to --session) is the 'session/s-...' form.
    from neptune_memory import session_identity as si
    return si.to_iri(si.short_id(ids[0].rsplit("/", 1)[-1]))


def session_args(task_iri: str) -> list[str]:
    """['--session', <claimed session>] for a worker-loop argv; [] when the
    task was never claimed (worker-loop then blocks it, as in production)."""
    from neptune_memory.graph import _query_read, _resolve_id
    from neptune_memory.vocab import DCTERMS_IS_PART_OF, MEMORY_SESSION
    rows = _query_read(
        f"MATCH (s:`{MEMORY_SESSION}`)-[:`{DCTERMS_IS_PART_OF}`]->(t {{id: $t}}) "
        f"RETURN count(s) AS n", {"t": _resolve_id(task_iri)})
    if not rows or not rows[0]["n"]:
        return []
    return ["--session", claimed_session(task_iri)]


def launcher_session(cwd) -> str:
    """Simulate the launcher (bin/setup / tmux launch, USI 2a-2d): write
    {cwd}/neptune-memory-state/session-id once and return its short id
    ('s-<hex12>'). Hooks never invent a session (USI 4b/4f), so a test that
    runs a hook in ``cwd`` must provide one, as a real launch does."""
    import os
    import secrets
    from neptune_memory import session_identity as si
    os.makedirs(str(cwd), exist_ok=True)
    existing = si._read_disk(str(cwd))
    if existing:
        return existing
    sid = f"session/s-{secrets.token_hex(6)}"
    si.write_session_file(str(cwd), sid)
    return si.short_id(sid)
