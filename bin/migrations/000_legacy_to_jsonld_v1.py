#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Bootstrap or migrate GraphVersion nodes in a Neptune Analytics graph.

Usage:
    # Bootstrap (first time — creates GV-jsonld-v1):
    NEPTUNE_GRAPH_ID=g-abc python3 bin/migrations/migrate.py

    # Check current versions:
    NEPTUNE_GRAPH_ID=g-abc python3 bin/migrations/migrate.py --check

    # Migrate from old bare-string versions to IRI versions:
    NEPTUNE_GRAPH_ID=g-abc python3 bin/migrations/migrate.py --from-legacy
"""
import argparse, json, os, sys
from datetime import datetime, timezone

def _client():
    import boto3
    from botocore.config import Config
    return boto3.Session(
        profile_name=os.environ.get("NEPTUNE_MEMORY_AWS_PROFILE") or None,
        region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1")
    ).client("neptune-graph", config=Config())

def _query(graph_id, cypher, params=None):
    kw = {"graphIdentifier": graph_id, "queryString": cypher, "language": "OPEN_CYPHER"}
    if params: kw["parameters"] = params
    return json.loads(_client().execute_query(**kw)["payload"].read()).get("results", [])

# ---------------------------------------------------------------------------
# Constants — must match bin/mcp-server
# ---------------------------------------------------------------------------
L_GV      = "urn:neptunect:vocab:nct#GraphVersion"
GV_ACTIVE = "urn:neptunect:vocab:nct#VersionActive"
GV_EXPAND = "urn:neptunect:vocab:nct#VersionExpand"
GV_EOL    = "urn:neptunect:vocab:nct#VersionEOL"

CURRENT_VERSION = {
    "id":          "urn:neptunect:graph-version/GV-jsonld-v1",
    "label":       "JSON-LD core v1",
    "description": "IRI-based IDs, JSON-LD _store_jsonld core, 30 MCP tools, "
                   "controlled vocab status IRIs, S3Vectors overflow, "
                   "provenance via prov:wasGeneratedBy",
    "server":      "2026.03.28T2259Z",
}

LEGACY_IDS = {"GV-ibis-rdf-v1", "GV-hierarchy-v1", "GV-hierarchy-v2", "GV-lpg-v0"}

# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------

def check(graph_id):
    """Show current GraphVersion nodes."""
    # Check IRI-labeled versions
    rows = _query(graph_id,
        f"MATCH (gv:`{L_GV}`) RETURN gv.id AS id, gv.status AS s, gv.label AS l, gv.created AS c")
    # Check legacy bare-labeled versions
    legacy = _query(graph_id,
        "MATCH (gv:GraphVersion) RETURN gv.id AS id, gv.status AS s, gv.summary AS l, gv.created AS c")

    if not rows and not legacy:
        print("  No GraphVersion nodes found (pre-bootstrap graph)")
        return False

    for r in rows:
        status_short = r["s"].rsplit("#", 1)[-1] if r["s"] else "?"
        print(f"  {r['id']}  [{status_short}]  {r.get('l', '')}")
    for r in legacy:
        print(f"  {r['id']}  [LEGACY:{r.get('s','')}]  {r.get('l', '')}")

    current = {r["id"] for r in rows}
    if CURRENT_VERSION["id"] in current:
        print(f"\n  ✓ Graph is current ({CURRENT_VERSION['label']})")
        return True
    else:
        print(f"\n  ⚠ Graph needs migration to {CURRENT_VERSION['id']}")
        return False


def bootstrap(graph_id):
    """Create the current GraphVersion node. Idempotent."""
    ts = datetime.now(timezone.utc).isoformat()
    v = CURRENT_VERSION

    existing = _query(graph_id, f"MATCH (gv:`{L_GV}` {{id: $id}}) RETURN gv.id AS id",
                      {"id": v["id"]})
    if existing:
        print(f"  ✓ {v['id']} already exists")
        return

    _query(graph_id,
        f"CREATE (gv:`{L_GV}` {{id: $id, label: $label, description: $desc, "
        f"status: $status, server_version: $sv, created: $ts}})",
        {"id": v["id"], "label": v["label"], "desc": v["description"],
         "status": GV_ACTIVE, "sv": v["server"], "ts": ts})
    print(f"  ✓ Created {v['id']} [{v['label']}]")


def from_legacy(graph_id):
    """Migrate from bare-string GraphVersion nodes to IRI-labeled ones."""
    legacy = _query(graph_id,
        "MATCH (gv:GraphVersion) RETURN gv.id AS id, gv.status AS s")

    if not legacy:
        print("  No legacy GraphVersion nodes found")
    else:
        for r in legacy:
            print(f"  Removing legacy: {r['id']} [{r.get('s', '')}]")
        _query(graph_id, "MATCH (gv:GraphVersion) DETACH DELETE gv")
        print(f"  ✓ Removed {len(legacy)} legacy GraphVersion nodes")

    bootstrap(graph_id)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="GraphVersion management")
    p.add_argument("--graph-id", help="Override NEPTUNE_GRAPH_ID")
    p.add_argument("--check", action="store_true", help="Show current versions")
    p.add_argument("--from-legacy", action="store_true", help="Migrate from bare-string versions")
    args = p.parse_args()

    gid = args.graph_id or os.environ.get("NEPTUNE_GRAPH_ID")
    if not gid:
        print("ERROR: Set NEPTUNE_GRAPH_ID or pass --graph-id"); sys.exit(1)

    if args.check:
        sys.exit(0 if check(gid) else 1)
    elif args.from_legacy:
        from_legacy(gid)
        check(gid)
    else:
        bootstrap(gid)
        check(gid)
