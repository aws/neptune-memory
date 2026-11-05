# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Migration framework — shared utilities for graph schema migrations.

Provides graph connection, verification helpers, GraphVersion management,
and lease-based worksharing for concurrent migration agents.

STABILITY CONTRACT
──────────────────
Migration scripts (NNN_*.py) depend on this module. Existing functions
must preserve their signatures and semantics across releases so that
older migrations continue to work without modification.

Safe changes:
  - Add new functions
  - Add optional parameters with defaults to existing functions
  - Bug fixes that don't change return types or error behavior

Unsafe changes (require migration script review):
  - Rename or remove functions
  - Change parameter names, order, or required-ness
  - Change return types or structure
  - Change error/exception behavior

Validators (NNN_validate.py) do NOT import this module — they are
fully self-contained with inline constants and stdlib-only imports.
"""

import json, os, time
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Graph connection
# ---------------------------------------------------------------------------

_client = None

def _get_client():
    global _client
    if _client is None:
        import boto3
        from botocore.config import Config
        ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL")
        ckw = {"config": Config()}
        if ep:
            ckw["endpoint_url"] = ep
            if ep.startswith("https://localhost") or ep.startswith("https://127."):
                ckw["verify"] = False
        _client = boto3.Session(
            profile_name=os.environ.get("NEPTUNE_MEMORY_AWS_PROFILE") or None,
            region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1")
        ).client("neptune-graph", **ckw)
    return _client

def query(cypher, params=None, retries=5):
    """Execute openCypher query, return results list. Retries on conflict
    with exponential backoff + jitter."""
    import random
    kw = {
        "graphIdentifier": os.environ.get("NEPTUNE_GRAPH_ID", "local"),
        "queryString": cypher,
        "language": "OPEN_CYPHER",
        "planCache": "DISABLED",  # FIXME: remove when NA query plan cache bug is fixed
    }
    if params:
        kw["parameters"] = params
    for attempt in range(retries):
        try:
            return json.loads(
                _get_client().execute_query(**kw)["payload"].read()
            ).get("results", [])
        except Exception as e:
            if "ConflictException" in str(e) or "conflicting concurrent" in str(e):
                if attempt < retries - 1:
                    delay = min(0.25 * (2 ** attempt) + random.uniform(0, 0.25), 8.0)
                    time.sleep(delay)
                    continue
            raise

def now():
    return datetime.now(timezone.utc).isoformat()

# ---------------------------------------------------------------------------
# GraphVersion management
# ---------------------------------------------------------------------------

_GV_LABEL = "http://aws.amazon.com/neptune/memory/vocab#GraphVersion"

def get_graph_versions(status_filter=None):
    """Return set of GraphVersion IDs, optionally filtered by status."""
    if status_filter:
        results = query(
            f"MATCH (gv:`{_GV_LABEL}`) WHERE gv.status IN $statuses RETURN gv.id AS id, gv.status AS status",
            {"statuses": status_filter})
    else:
        results = query(f"MATCH (gv:`{_GV_LABEL}`) RETURN gv.id AS id, gv.status AS status")
    return {r["id"]: r["status"] for r in results}

def create_graph_version(gv_id, summary, status="active"):
    """Create a GraphVersion node."""
    query(
        f"MERGE (gv:`{_GV_LABEL}` {{id: $id}}) SET gv.summary = $summary, gv.status = $status, gv.created = $ts",
        {"id": gv_id, "summary": summary, "status": status, "ts": now()})

def update_graph_version_status(gv_id, status, eol_date=None):
    """Update a GraphVersion node's status and optional EOL date."""
    sets = "gv.status = $status, gv.updated = $ts"
    params = {"id": gv_id, "status": status, "ts": now()}
    if eol_date:
        sets += ", gv.eol_date = $eol"
        params["eol"] = eol_date
    query(f"MATCH (gv:`{_GV_LABEL}` {{id: $id}}) SET {sets}", params)

def delete_graph_version(gv_id):
    """Delete a GraphVersion node (after contract phase complete)."""
    query(f"MATCH (gv:`{_GV_LABEL}` {{id: $id}}) DETACH DELETE gv", {"id": gv_id})

# ---------------------------------------------------------------------------
# Verification helpers
# ---------------------------------------------------------------------------

def edge_census():
    """Return dict of edge_type → count for all edges in graph."""
    results = query("MATCH ()-[r]->() RETURN type(r) AS t, count(*) AS cnt")
    return {r["t"]: r["cnt"] for r in results}

def node_census():
    """Return dict of label → count for all nodes in graph."""
    results = query("MATCH (n) RETURN labels(n) AS l, count(*) AS cnt")
    return {str(r["l"]): r["cnt"] for r in results}

def check_no_duplicates(edge_type):
    """Verify no duplicate (src, type, dst) edges exist for given type.
    Returns list of duplicates (empty = clean)."""
    results = query(
        f"MATCH (a)-[r:`{edge_type}`]->(b) "
        f"WITH a, b, count(r) AS cnt WHERE cnt > 1 "
        f"RETURN a.id AS src, b.id AS dst, cnt")
    return results

def verify_no_orphans(before_ids):
    """Check that no nodes in before_ids lost all their edges."""
    orphans = []
    for nid in before_ids:
        results = query(
            "MATCH (n {id: $id}) "
            "OPTIONAL MATCH (n)-[r]-() "
            "WITH n, count(r) AS edges WHERE edges = 0 "
            "RETURN n.id AS id", {"id": nid})
        orphans.extend(results)
    return orphans

# ---------------------------------------------------------------------------
# Lease management
# ---------------------------------------------------------------------------

LEASE_LABEL = "MigrationLease"
DEFAULT_LEASE_SECONDS = 300  # 5 minutes

def acquire_lease(migration_id, scope_id, agent_id, ttl=DEFAULT_LEASE_SECONDS):
    """Try to acquire a lease for a scope. Returns True if acquired."""
    # Expire stale leases first
    query(
        f"MATCH (l:{LEASE_LABEL}) WHERE l.expires < $now DETACH DELETE l",
        {"now": now()})
    # Check for existing lease
    existing = query(
        f"MATCH (l:{LEASE_LABEL} {{migration_id: $mid, scope_id: $sid}}) "
        f"WHERE l.expires >= $now RETURN l.agent_id AS agent",
        {"mid": migration_id, "sid": scope_id, "now": now()})
    if existing:
        return False  # someone else holds it
    # Create lease
    expires = datetime.fromtimestamp(
        time.time() + ttl, tz=timezone.utc
    ).isoformat()
    query(
        f"CREATE (l:{LEASE_LABEL} {{migration_id: $mid, scope_id: $sid, "
        f"agent_id: $aid, acquired: $now, expires: $exp}})",
        {"mid": migration_id, "sid": scope_id, "aid": agent_id,
         "now": now(), "exp": expires})
    return True

def release_lease(migration_id, scope_id):
    """Release a lease."""
    query(
        f"MATCH (l:{LEASE_LABEL} {{migration_id: $mid, scope_id: $sid}}) DETACH DELETE l",
        {"mid": migration_id, "sid": scope_id})

# ---------------------------------------------------------------------------
# Migration runner
# ---------------------------------------------------------------------------

def run_migration(migration_module, phase, scope_id=None, agent_id="migration-runner"):
    """Run a migration phase (dry_run, expand, verify_expand, contract, verify_contract).

    Args:
        migration_module: module with MIGRATION_ID, dry_run(), expand(), etc.
        phase: 'dry_run' | 'expand' | 'verify_expand' | 'contract' | 'verify_contract'
        scope_id: optional scope for lease-based partitioning
        agent_id: identifier for lease ownership
    """
    mid = migration_module.MIGRATION_ID
    fn = getattr(migration_module, phase)

    if phase in ("expand", "contract") and scope_id:
        if not acquire_lease(mid, scope_id, agent_id):
            return {"status": "skipped", "reason": f"lease held by another agent for {scope_id}"}
        try:
            result = fn(scope_id=scope_id)
        finally:
            release_lease(mid, scope_id)
    else:
        result = fn()

    return {"migration": mid, "phase": phase, "result": result}


def dedup_edges(edge_type, dry_run=False):
    """Remove duplicate (src, edge_type, dst) edges. Returns count removed.
    NA allows SPO duplicates unlike RDF — this cleans them up."""
    # Find duplicates: same src, same dst, same edge type, count > 1
    dups = query(
        f"MATCH (a)-[r:`{edge_type}`]->(b) "
        f"WITH a, b, collect(r) AS rels "
        f"WHERE size(rels) > 1 "
        f"RETURN a.id AS src, b.id AS dst, size(rels) AS cnt")
    if dry_run:
        return {"edge_type": edge_type, "duplicate_pairs": len(dups),
                "total_extra_edges": sum(d["cnt"] - 1 for d in dups)}
    # For each duplicate pair, delete all but one edge
    removed = 0
    for d in dups:
        # Get all edges, skip first, delete rest
        edges = query(
            f"MATCH (a {{id: $src}})-[r:`{edge_type}`]->(b {{id: $dst}}) "
            f"RETURN id(r) AS rid",
            {"src": d["src"], "dst": d["dst"]})
        for e in edges[1:]:  # keep first, delete rest
            query(f"MATCH ()-[r]->() WHERE id(r) = $rid DELETE r", {"rid": e["rid"]})
            removed += 1
    return {"edge_type": edge_type, "removed": removed}

# ---------------------------------------------------------------------------
# Graph snapshots
# ---------------------------------------------------------------------------

def create_snapshot(snapshot_name):
    """Create a graph snapshot. Returns snapshot ID."""
    gid = os.environ.get("NEPTUNE_GRAPH_ID")
    resp = _get_client().create_graph_snapshot(
        graphIdentifier=gid, snapshotName=snapshot_name)
    return resp["id"], resp["status"]

def wait_for_snapshot(snapshot_id, timeout=300):
    """Poll until snapshot is available. Returns final status."""
    import time
    gid = os.environ.get("NEPTUNE_GRAPH_ID")
    for _ in range(timeout // 5):
        resp = _get_client().get_graph_snapshot(snapshotIdentifier=snapshot_id)
        status = resp["status"]
        if status == "AVAILABLE":
            return status
        if status in ("FAILED", "DELETING"):
            raise RuntimeError(f"Snapshot {snapshot_id} failed: {status}")
        time.sleep(5)
    raise RuntimeError(f"Snapshot {snapshot_id} timed out after {timeout}s")
