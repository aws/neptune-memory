#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""002_subject_to_contextScope: Migrate run scope dcterms:subject edges to memory:contextScope.

Background:
    ProcedureRun creates run scopes under __execution/YYYY-MM and originally
    linked them to the target feature scope via dcterms:subject. This was
    semantically incorrect (dcterms:subject means "aboutness") and functionally
    broken (the scope walker didn't follow it, so constraint inheritance failed
    for nested auto-decompositions).

    The fix: memory:contextScope — a new directional, functional edge from
    run scope → governance scope. The walker now follows it on scope_walk="up".

Changes:
    - dcterms:subject edges FROM Scope nodes UNDER __execution → TO other Scopes
      are replaced with memory:contextScope edges
    - Only targets edges where BOTH endpoints are memory:Scope nodes and the
      source is reachable from __execution via skos:narrower (i.e., a run scope)
    - Leaves legitimate dcterms:subject edges (tag classification) untouched

Usage:
    # Dry-run (count affected edges)
    python3 002_subject_to_contextScope.py count

    # Migrate
    python3 002_subject_to_contextScope.py migrate

    # Verify (check no stale dcterms:subject remain on run scopes)
    python3 002_subject_to_contextScope.py verify

Environment:
    NEPTUNE_ANALYTICS_ENDPOINT_URL  Target graph endpoint (required)
    NEPTUNE_GRAPH_ID                Graph identifier (default: local)
    AWS_DEFAULT_REGION              AWS region (default: us-east-1)
"""

import sys, os, json
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))))

from neptune_memory.vocab import (
    MEMORY, MEMORY_SCOPE_TYPE, MEMORY_CONTEXT_SCOPE,
    DCTERMS_SUBJECT, SKOS_NARROWER, RDFS_LABEL,
)

# Use graph.py's _query directly
from neptune_memory.graph import _query


EXECUTION_ROOT_LABEL = "__execution"


def _find_affected_edges():
    """Find dcterms:subject edges from run scopes (under __execution) to other scopes."""
    # Strategy: find all Scope nodes that are descendants of the __execution root,
    # then find dcterms:subject edges from those to other Scope nodes.
    rows = _query(
        f"MATCH (exec_root:`{MEMORY_SCOPE_TYPE}` {{`{RDFS_LABEL}`: $root_name}})"
        f"-[:`{SKOS_NARROWER}`*1..10]->(run_scope:`{MEMORY_SCOPE_TYPE}`) "
        f"MATCH (run_scope)-[subj:`{DCTERMS_SUBJECT}`]->(target:`{MEMORY_SCOPE_TYPE}`) "
        f"RETURN run_scope.`~id` AS run_id, target.`~id` AS target_id",
        {"root_name": EXECUTION_ROOT_LABEL})
    return rows


def cmd_count():
    """Count edges that would be migrated."""
    rows = _find_affected_edges()
    print(f"Found {len(rows)} dcterms:subject edge(s) on run scopes to migrate:")
    for r in rows:
        print(f"  {r['run_id']} → {r['target_id']}")
    return len(rows)


def cmd_migrate():
    """Replace dcterms:subject with memory:contextScope on run scopes."""
    rows = _find_affected_edges()
    if not rows:
        print("No edges to migrate.")
        return 0

    print(f"Migrating {len(rows)} edge(s)...")
    migrated = 0
    for r in rows:
        run_id = r["run_id"]
        target_id = r["target_id"]
        # Atomic: create memory:contextScope and delete old dcterms:subject in one query
        _query(
            f"MATCH (run {{`~id`: $run_id}})-[old:`{DCTERMS_SUBJECT}`]->(target {{`~id`: $target_id}}) "
            f"MERGE (run)-[:`{MEMORY_CONTEXT_SCOPE}`]->(target) "
            f"DELETE old",
            {"run_id": run_id, "target_id": target_id})
        migrated += 1
        print(f"  ✓ {run_id} → {target_id}")

    print(f"\nMigrated {migrated} edge(s).")
    return migrated


def cmd_verify():
    """Verify no stale dcterms:subject edges remain on run scopes pointing to Scopes."""
    rows = _find_affected_edges()
    if rows:
        print(f"FAIL: {len(rows)} stale dcterms:subject edge(s) remain:")
        for r in rows:
            print(f"  {r['run_id']} → {r['target_id']}")
        return 1
    else:
        # Check that memory:contextScope edges exist
        ctx_rows = _query(
            f"MATCH (exec_root:`{MEMORY_SCOPE_TYPE}` {{`{RDFS_LABEL}`: $root_name}})"
            f"-[:`{SKOS_NARROWER}`*1..10]->(run_scope:`{MEMORY_SCOPE_TYPE}`) "
            f"MATCH (run_scope)-[:`{MEMORY_CONTEXT_SCOPE}`]->(target:`{MEMORY_SCOPE_TYPE}`) "
            f"RETURN run_scope.`~id` AS run_id, target.`~id` AS target_id",
            {"root_name": EXECUTION_ROOT_LABEL})
        print(f"OK: 0 stale edges. {len(ctx_rows)} memory:contextScope edge(s) present.")
        return 0


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in ("count", "migrate", "verify"):
        print(__doc__)
        sys.exit(1)

    cmd = sys.argv[1]
    if cmd == "count":
        cmd_count()
    elif cmd == "migrate":
        cmd_migrate()
    elif cmd == "verify":
        sys.exit(cmd_verify())
