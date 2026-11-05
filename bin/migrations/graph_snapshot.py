#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Export/import Neptune Analytics graph data via openCypher queries.

For local NA containers where the managed StartExportTask API isn't available.
Exports all nodes (with labels + properties) and edges (with type + properties)
to a JSON file that can be re-imported.

Note: Vector embeddings (neptune_embedding) are NOT exported. After restoring
from a snapshot, embeddings must be regenerated.

Usage:
    # Export
    python3 bin/migrations/graph_snapshot.py export -o snapshots/pre-migration.json

    # Import into a different endpoint
    NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:9200 \
    python3 bin/migrations/graph_snapshot.py import -i snapshots/pre-migration.json
"""

import sys, os, json, argparse
sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
import framework as fw

_INTERNAL_KEYS = {"~id", "~entityType", "neptune_embedding"}

# Types that should NOT get embeddings (infrastructure/vocab nodes)
_SKIP_EMBED_TYPES = {"GraphVersion", "ConceptScheme", "Concept", "Session", "Interaction", "ProcedureVersion", "ResourceVersion", "ConstraintVersion", "DecisionVersion"}


def export_graph(output_path):
    """Export all nodes and edges to JSON."""
    # Pre-check: refuse if any nodes lack an id property
    null_id = fw.query("MATCH (n) WHERE n.id IS NULL RETURN count(n) AS c")
    null_count = null_id[0]["c"] if null_id else 0
    if null_count > 0:
        print(f"ERROR: {null_count} nodes have no 'id' property. Fix before exporting.")
        print("  These nodes cannot be reliably re-imported (MERGE requires id).")
        sys.exit(1)

    # Nodes: id, labels, properties
    nodes = fw.query(
        "MATCH (n) RETURN n.id AS id, labels(n) AS labels, properties(n) AS props")
    for node in nodes:
        for k in _INTERNAL_KEYS:
            node["props"].pop(k, None)

    # Edges: src id, dst id, type, properties
    edges = fw.query(
        "MATCH (a)-[r]->(b) "
        "RETURN a.id AS src, b.id AS dst, type(r) AS edge_type, properties(r) AS props")
    for edge in edges:
        for k in _INTERNAL_KEYS:
            edge.get("props", {}).pop(k, None)

    snapshot = {
        "exported": fw.now(),
        "endpoint": os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", ""),
        "nodes": nodes,
        "edges": edges,
        "node_count": len(nodes),
        "edge_count": len(edges),
    }

    # Verify export completeness against source graph
    actual_n = fw.query("MATCH (n) RETURN count(n) AS c")[0]["c"]
    actual_e = fw.query("MATCH ()-[r]->() RETURN count(r) AS c")[0]["c"]
    if len(nodes) != actual_n or len(edges) != actual_e:
        print(f"ERROR: export mismatch — fetched {len(nodes)} nodes/{len(edges)} edges "
              f"but graph has {actual_n}/{actual_e}")
        sys.exit(1)

    print("Note: vector embeddings are not exported (derived data).")

    # Atomic write: temp file + rename
    tmp = output_path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(snapshot, f, indent=2, default=str)
    os.replace(tmp, output_path)

    print(f"Exported {len(nodes)} nodes, {len(edges)} edges to {output_path}")
    return snapshot


def import_graph(input_path, clear=False, rebuild_embeddings=False):
    """Import nodes and edges from JSON snapshot."""
    with open(input_path) as f:
        snapshot = json.load(f)

    if clear:
        # Batched delete to avoid OOM on large graphs
        while True:
            rows = fw.query("MATCH (n) WITH n LIMIT 10000 DETACH DELETE n RETURN count(*) AS c")
            deleted = rows[0]["c"] if rows else 0
            if deleted == 0:
                break
            print(f"  Cleared {deleted} nodes...", flush=True)
        print("Cleared target graph")

    # Create nodes
    created_nodes = 0
    errors = 0
    for node in snapshot["nodes"]:
        labels = node["labels"]
        props = node["props"]
        nid = props.get("id", node.get("id"))
        if not nid:
            print(f"  SKIP: node with no id (labels={labels})")
            errors += 1
            continue
        # MERGE on id only, then SET labels separately
        # This avoids multi-label MERGE issues
        try:
            fw.query("MERGE (n {id: $id}) SET n += $props", {"id": nid, "props": props})
            for lbl in labels:
                fw.query(f"MATCH (n {{id: $id}}) SET n:`{lbl}`", {"id": nid})
            created_nodes += 1
        except Exception as e:
            print(f"  ERROR importing node {nid}: {e}")
            errors += 1
        if created_nodes % 500 == 0:
            print(f"  nodes: {created_nodes}/{len(snapshot['nodes'])}", flush=True)

    # Create edges
    created_edges = 0
    for edge in snapshot["edges"]:
        props = edge.get("props", {})
        # Filter internal keys from edge properties
        props = {k: v for k, v in props.items() if k not in _INTERNAL_KEYS}
        try:
            if props:
                fw.query(
                    f"MATCH (a {{id: $src}}), (b {{id: $dst}}) "
                    f"MERGE (a)-[r:`{edge['edge_type']}`]->(b) SET r += $props",
                    {"src": edge["src"], "dst": edge["dst"], "props": props})
            else:
                fw.query(
                    f"MATCH (a {{id: $src}}), (b {{id: $dst}}) "
                    f"MERGE (a)-[r:`{edge['edge_type']}`]->(b)",
                    {"src": edge["src"], "dst": edge["dst"]})
            created_edges += 1
        except Exception as e:
            print(f"  ERROR importing edge {edge['src']}→{edge['dst']}: {e}")
            errors += 1
        if created_edges % 500 == 0:
            print(f"  edges: {created_edges}/{len(snapshot['edges'])}", flush=True)

    print(f"Imported {created_nodes} nodes, {created_edges} edges from {input_path}")
    if errors:
        print(f"WARNING: {errors} errors during import")

    # Post-import count verification
    actual_nodes = fw.query("MATCH (n) RETURN count(n) AS c")
    actual_edges = fw.query("MATCH ()-[r]->() RETURN count(r) AS c")
    an = actual_nodes[0]["c"] if actual_nodes else 0
    ae = actual_edges[0]["c"] if actual_edges else 0
    expected_n = snapshot.get("node_count", 0)
    expected_e = snapshot.get("edge_count", 0)
    print(f"Verification: nodes {an}/{expected_n}, edges {ae}/{expected_e}")
    if an < expected_n:
        print(f"WARNING: {expected_n - an} nodes missing after import")
    if ae < expected_e:
        print(f"WARNING: {expected_e - ae} edges missing after import")

    if rebuild_embeddings:
        _rebuild_embeddings()


def _rebuild_embeddings():
    """Re-embed all content nodes and upsert vectors."""
    try:
        from neptune_memory.graph import _embed, _query as gquery
    except ImportError:
        print("WARNING: neptune_memory not importable — skipping embedding rebuild")
        return

    # Get all nodes with their internal ~id and string properties
    rows = fw.query(
        "MATCH (n) WHERE n.id IS NOT NULL "
        "RETURN id(n) AS nid, n.id AS eid, labels(n) AS labels, properties(n) AS props")

    embedded = 0
    skipped = 0
    errors = 0
    for r in rows:
        labels = r.get("labels", [])
        # Skip infrastructure nodes
        if any(t.split("#")[-1] in _SKIP_EMBED_TYPES for t in labels):
            skipped += 1
            continue
        # Skip unlabeled vocab nodes
        if not labels:
            skipped += 1
            continue

        props = r.get("props", {})
        # Collect string properties > 3 chars (same logic as _store_jsonld)
        parts = [v for v in props.values() if isinstance(v, str) and len(v) > 3]
        if not parts:
            skipped += 1
            continue

        text = " ".join(parts)[:8000]
        try:
            emb = _embed(text)
            emb_str = "[" + ",".join(str(x) for x in emb) + "]"
            fw.query(f'CALL neptune.algo.vectors.upsert("{r["nid"]}", {emb_str}) YIELD success RETURN success')
            embedded += 1
            if embedded % 100 == 0:
                print(f"  embeddings: {embedded}...", flush=True)
        except Exception as e:
            print(f"  ERROR embedding {r['eid']}: {e}")
            errors += 1

    print(f"Embeddings: {embedded} rebuilt, {skipped} skipped, {errors} errors")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Export/import NA graph snapshots")
    sub = parser.add_subparsers(dest="command")

    exp = sub.add_parser("export")
    exp.add_argument("-o", "--output", required=True)

    imp = sub.add_parser("import")
    imp.add_argument("-i", "--input", required=True)
    imp.add_argument("--clear", action="store_true", help="Clear target graph before import")
    imp.add_argument("--rebuild-embeddings", action="store_true",
                     help="Re-embed all content nodes via Bedrock after import")

    args = parser.parse_args()
    if args.command == "export":
        export_graph(args.output)
    elif args.command == "import":
        import_graph(args.input, clear=args.clear,
                     rebuild_embeddings=args.rebuild_embeddings)
    else:
        parser.print_help()
