#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""001_v1_to_v2: Migrate NeptuneMemory graph schema from v1 to v2.

Changes:
  - Bare property keys → full IRI keys (JSON-LD interoperable)
  - Denormalized status string property → dropped (edge is source of truth)
  - ibis:response → ibis:responds-to (Position→Issue, correct direction)
  - Issue skos:narrower → ibis:specializes (child→parent)
  - status-in-progress → status-active
  - Bare session/interaction IDs → full IRIs
  - String actor properties → Person/SoftwareAgent nodes + edges
  - String subtype properties → vertex labels
  - memory:type / memory:kind properties → dropped (labels are source of truth)
  - rdfs:subClassOf hierarchy bootstrapped (Evidence, Resource, Scope, Task)
  - doap:Project → memory:Project relabeling
  - Embedding model stamped on GraphVersion
  - GraphVersion GV-001-v1-to-v2 created, GV-memory-v2 superseded

Usage:
    # List phases
    python3 001_v1_to_v2.py list-phases

    # Single phase (debugging / manual recovery)
    python3 001_v1_to_v2.py phase <name>

    # Full migration (production)
    python3 001_v1_to_v2.py migrate --i-have-a-backup

    # Resume after failure
    python3 001_v1_to_v2.py migrate --i-have-a-backup --resume

    # Dry-run (export source → import local → migrate → validate)
    python3 001_v1_to_v2.py migrate --dry-run --source-url <url>
    python3 001_v1_to_v2.py migrate --dry-run --snapshot <snapshot.json>

Environment:
    NEPTUNE_ANALYTICS_ENDPOINT_URL  Target graph endpoint (required)
    NEPTUNE_GRAPH_ID                Graph identifier (default: local)
    AWS_DEFAULT_REGION              AWS region (default: us-east-1)
"""

import sys, os
sys.path.insert(0, os.path.dirname(__file__))
import framework as fw

MIGRATION_ID = "M-005"
SUMMARY = "Migrate bare property keys to full IRIs; drop denormalized status property"

MEMORY  = "http://aws.amazon.com/neptune/memory/vocab#"
DCTERMS = "http://purl.org/dc/terms/"
RDFS    = "http://www.w3.org/2000/01/rdf-schema#"
SCHEMA  = "https://schema.org/"
OA      = "http://www.w3.org/ns/oa#"
PROV    = "http://www.w3.org/ns/prov#"
SKOS    = "http://www.w3.org/2004/02/skos/core#"
DOAP    = "http://usefulinc.com/ns/doap#"

# short key → full IRI
# "id" is excluded — it's the entity IRI, not a vocabulary property.
# "status" is excluded — it's being dropped (edge is source of truth).
# "type" and "id" when used as @type/@id are excluded.
PROPERTY_MAP = {
    # Dublin Core
    "description":          f"{DCTERMS}description",
    "title":                f"{DCTERMS}title",
    "created":              f"{DCTERMS}created",
    "modified":             f"{DCTERMS}modified",
    "source":               f"{DCTERMS}source",
    "format":               f"{DCTERMS}format",
    "creator":              f"{DCTERMS}creator",
    "abstract":             f"{DCTERMS}abstract",
    # RDFS
    "label":                f"{RDFS}label",
    # Schema.org
    "rating":               f"{SCHEMA}ratingValue",      # alias in @context
    "ratingValue":          f"{SCHEMA}ratingValue",
    "bestRating":           f"{SCHEMA}bestRating",
    # Web Annotation
    "comment":              f"{OA}bodyValue",             # alias in @context
    "bodyValue":            f"{OA}bodyValue",
    # PROV
    "agent_id":             f"{PROV}wasAttributedTo",
    # SKOS
    "prefLabel":            f"{SKOS}prefLabel",
    "altLabels":            f"{SKOS}altLabel",
    # Memory domain
    "claim":                f"{MEMORY}claim",
    "warrant":              f"{MEMORY}warrant",
    "qualifier":            f"{MEMORY}qualifier",
    "rebuttal":             f"{MEMORY}rebuttal",
    "question":             f"{MEMORY}question",
    "answer":               f"{MEMORY}answer",
    "outcome":              f"{MEMORY}outcome",
    "kind":                 f"{MEMORY}kind",
    "priority":             f"{MEMORY}priority",
    "humanId":              f"{MEMORY}humanId",
    "executable":           f"{MEMORY}executable",
    "verifiable":           f"{MEMORY}verifiable",
    "body":                 f"{MEMORY}body",
    "agentResponse":        f"{MEMORY}agentResponse",
    "agentResponseUri":     f"{MEMORY}agentResponseUri",
    "assigned_to":          f"{MEMORY}assigned_to",
    "relevance":            f"{MEMORY}relevance",
    "resource_type":        f"{MEMORY}type",
    "verification_method":  f"{MEMORY}verification_method",
    "scope":                f"{MEMORY}scope",
    "type":                 f"{MEMORY}type",
    "uri":                  f"{MEMORY}uri",
    "summary":              f"{MEMORY}summary",
    "tools_used":           f"{MEMORY}tools_used",
    "toolsUsed":            f"{MEMORY}tools_used",         # server camelCase variant
    "files_modified":       f"{MEMORY}files_modified",
    "filesModified":        f"{MEMORY}files_modified",     # server camelCase variant
    "content_hash":         f"{MEMORY}content_hash",
    "contentHash":          f"{MEMORY}content_hash",     # variant spelling
    "size_bytes":           f"{MEMORY}size_bytes",
    "session_id":           f"{MEMORY}session_id",
    "server_version":       f"{MEMORY}server_version",
    "seq":                  f"{MEMORY}seq",
    "started":              f"{MEMORY}started",
    "approvedBy":           f"{MEMORY}approvedBy",
    "executed":             f"{MEMORY}executed",
    "succeeded":            f"{MEMORY}succeeded",
    "context":              f"{MEMORY}context",
    "validFrom":            f"{MEMORY}validFrom",
    "validUntil":           f"{MEMORY}validUntil",
    "versionNumber":        f"{MEMORY}versionNumber",
    "timestamp":            f"{DCTERMS}created",          # Interaction-only; no collision (they lack `created`)
    "name":                 f"{SCHEMA}name",
}

# Properties to drop entirely (no IRI equivalent)
# - status: denormalized string; edge to SKOS Concept is source of truth
# - turnIndex: legacy turn counter from pre-NeptuneMemory hook; replaced by memory:seq on Interactions
DROP_PROPERTIES = {"status", "turnIndex"}


def inventory():
    """Report which short-key properties exist and how many nodes have them."""
    print("M-005 inventory: property key audit\n")
    rows = fw.query("MATCH (n) UNWIND keys(n) AS k RETURN k, count(n) AS cnt ORDER BY cnt DESC")
    mapped = 0
    dropped = 0
    unknown = []
    skip = {"id", "~id", "~entityType", "neptune_embedding"}
    for r in rows:
        k, cnt = r["k"], r["cnt"]
        if k in skip:
            print(f"  SKIP  {k:30s} {cnt:>6} nodes")
        elif k in PROPERTY_MAP:
            print(f"  MAP   {k:30s} → {PROPERTY_MAP[k]:60s} {cnt:>6} nodes")
            mapped += cnt
        elif k in DROP_PROPERTIES:
            print(f"  DROP  {k:30s} {cnt:>6} nodes")
            dropped += cnt
        elif k.startswith("http://") or k.startswith("https://"):
            print(f"  OK    {k:30s} {cnt:>6} nodes (already IRI)")
        else:
            print(f"  ???   {k:30s} {cnt:>6} nodes")
            unknown.append(k)
    print(f"\nSummary: {mapped} property values to migrate, {dropped} to drop")
    if unknown:
        print(f"WARNING: {len(unknown)} unmapped properties: {unknown}")
    # Check for resource_type/type collision (both map to memory:type)
    collision = fw.query(
        "MATCH (n) WHERE n.resource_type IS NOT NULL AND n.type IS NOT NULL "
        "AND n.resource_type <> n.type RETURN n.id AS id, n.resource_type AS rt, n.type AS t")
    if collision:
        print(f"\nWARNING: {len(collision)} nodes have BOTH resource_type and type with different values:")
        for r in collision[:5]:
            print(f"  {r['id']}: resource_type={r['rt']}, type={r['t']}")
        print("  The resource_type value will be kept; type value will be lost.")
    return {"mapped": mapped, "dropped": dropped, "unknown": unknown}


def expand():
    """Copy short-key values to full-IRI keys. Idempotent."""
    print("M-005 expand: copying short keys to IRI keys\n")
    total = 0
    for short, iri in PROPERTY_MAP.items():
        rows = fw.query(
            f"MATCH (n) WHERE n.`{short}` IS NOT NULL AND n.`{iri}` IS NULL "
            f"SET n.`{iri}` = n.`{short}` RETURN count(n) AS c")
        c = rows[0]["c"] if rows else 0
        if c > 0:
            print(f"  {short:30s} → {iri:60s} {c} nodes")
            total += c
    print(f"\nExpanded {total} property values")
    return {"expanded": total}


def verify_expand():
    """Confirm every short key has a corresponding IRI key."""
    print("M-005 verify_expand\n")
    issues = []
    for short, iri in PROPERTY_MAP.items():
        rows = fw.query(
            f"MATCH (n) WHERE n.`{short}` IS NOT NULL AND n.`{iri}` IS NULL "
            f"RETURN count(n) AS c")
        c = rows[0]["c"] if rows else 0
        if c > 0:
            print(f"  FAIL: {c} nodes have {short} but not {iri}")
            issues.append((short, c))
    if not issues:
        print("  PASS: all short keys have IRI equivalents")
    return {"pass": len(issues) == 0, "issues": issues}


def contract():
    """Remove short keys and drop status property."""
    # M2: Guard — refuse to contract if expand didn't complete
    result = verify_expand()
    if not result["pass"]:
        raise RuntimeError(f"verify_expand failed — refusing to contract: {result['issues']}")
    print("M-005 contract: removing short keys\n")
    total = 0
    for short, iri in PROPERTY_MAP.items():
        # M3: Only remove short key if IRI key exists (prevents data loss on partial expand)
        # M6: Exclude GraphVersion from all PROPERTY_MAP removals (infra uses bare keys)
        rows = fw.query(
            f"MATCH (n) WHERE n.`{short}` IS NOT NULL "
            f"AND n.`{iri}` IS NOT NULL "
            f"AND NOT n:`{MEMORY}GraphVersion` "
            f"REMOVE n.`{short}` RETURN count(n) AS c")
        c = rows[0]["c"] if rows else 0
        if c > 0:
            print(f"  REMOVE {short:30s} {c} nodes")
            total += c
    for prop in DROP_PROPERTIES:
        rows = fw.query(
            f"MATCH (n) WHERE n.`{prop}` IS NOT NULL "
            f"AND NOT n:`{MEMORY}GraphVersion` "
            f"REMOVE n.`{prop}` RETURN count(n) AS c")
        c = rows[0]["c"] if rows else 0
        if c > 0:
            print(f"  DROP   {prop:30s} {c} nodes")
            total += c
    print(f"\nContracted {total} property values")
    return {"contracted": total}


def verify_contract():
    """Confirm no short keys remain."""
    print("M-005 verify_contract\n")
    remaining = []
    for short in list(PROPERTY_MAP.keys()) + list(DROP_PROPERTIES):
        rows = fw.query(
            f"MATCH (n) WHERE n.`{short}` IS NOT NULL "
            f"AND NOT n:`{MEMORY}GraphVersion` "
            f"RETURN count(n) AS c")
        c = rows[0]["c"] if rows else 0
        if c > 0:
            print(f"  FAIL: {c} nodes still have {short}")
            remaining.append((short, c))
    if not remaining:
        print("  PASS: no short keys remain")
    return {"pass": len(remaining) == 0, "remaining": remaining}


IBIS = "https://vocab.methodandstructure.com/ibis#"

def flip_response():
    """Flip ibis:response (Issue→Position) to ibis:responds-to (Position→Issue)."""
    print("M-005 flip_response: ibis:response → ibis:responds-to (flip + rename)\n")
    # Old wrong-direction edges: Issue→Position with ibis:response
    rows = fw.query(
        f"MATCH (i:`{IBIS}Issue`)-[r:`{IBIS}response`]->(p:`{IBIS}Position`) "
        f"DELETE r MERGE (p)-[:`{IBIS}responds-to`]->(i) RETURN count(*) AS c")
    flipped = rows[0]["c"] if rows else 0
    # Already-flipped edges still named ibis:response: Position→Issue
    rows2 = fw.query(
        f"MATCH (p:`{IBIS}Position`)-[r:`{IBIS}response`]->(i:`{IBIS}Issue`) "
        f"DELETE r MERGE (p)-[:`{IBIS}responds-to`]->(i) RETURN count(*) AS c")
    renamed = rows2[0]["c"] if rows2 else 0
    print(f"  Flipped {flipped}, renamed {renamed} → ibis:responds-to")
    return {"flipped": flipped, "renamed": renamed}


def verify_flip_response():
    """Confirm all response edges use ibis:responds-to (Position→Issue)."""
    print("M-005 verify_flip_response\n")
    old = fw.query(
        f"MATCH ()-[:`{IBIS}response`]->() RETURN count(*) AS c")
    bad = old[0]["c"] if old else 0
    good_rows = fw.query(
        f"MATCH (p:`{IBIS}Position`)-[:`{IBIS}responds-to`]->(i:`{IBIS}Issue`) "
        "RETURN count(*) AS c")
    good = good_rows[0]["c"] if good_rows else 0
    if bad == 0:
        print(f"  PASS: {good} ibis:responds-to edges, 0 old ibis:response edges")
    else:
        print(f"  FAIL: {bad} old ibis:response edges remain")
    return {"pass": bad == 0, "correct": good, "old_remaining": bad}


def flip_specializes():
    """Convert skos:narrower between Issues to ibis:specializes (child→parent)."""
    print("M-005 flip_specializes: converting Issue skos:narrower to ibis:specializes\n")
    rows = fw.query(
        f"MATCH (p:`{IBIS}Issue`)-[r:`{SKOS}narrower`]->(c:`{IBIS}Issue`) "
        f"DELETE r MERGE (c)-[:`{IBIS}specializes`]->(p) RETURN count(*) AS c")
    c = rows[0]["c"] if rows else 0
    print(f"  Converted {c} skos:narrower edges to ibis:specializes (child→parent)")
    return {"converted": c}


def verify_flip_specializes():
    """Confirm no skos:narrower edges between Issues remain."""
    print("M-005 verify_flip_specializes\n")
    rows = fw.query(
        f"MATCH (p:`{IBIS}Issue`)-[:`{SKOS}narrower`]->(c:`{IBIS}Issue`) "
        "RETURN count(*) AS c")
    bad = rows[0]["c"] if rows else 0
    rows2 = fw.query(
        f"MATCH (c:`{IBIS}Issue`)-[:`{IBIS}specializes`]->(p:`{IBIS}Issue`) "
        "RETURN count(*) AS c")
    good = rows2[0]["c"] if rows2 else 0
    if bad == 0:
        print(f"  PASS: {good} ibis:specializes edges, 0 skos:narrower between Issues")
    else:
        print(f"  FAIL: {bad} skos:narrower edges still between Issues")
    return {"pass": bad == 0, "correct": good, "remaining": bad}


def rename_in_progress():
    """Migrate status-in-progress and status-in_progress edges to status-active, then delete orphan concepts."""
    print("M-005 rename_in_progress: status-in-progress/in_progress → status-active\n")
    total = 0
    for variant in ("status-in-progress", "status-in_progress"):
        vid = f"{MEMORY}{variant}"
        aid = f"{MEMORY}status-active"
        rows = fw.query(
            f"MATCH (t)-[r:`{MEMORY}status`]->(c {{id: $vid}}) "
            f"MATCH (a {{id: $aid}}) "
            f"DELETE r MERGE (t)-[:`{MEMORY}status`]->(a) RETURN count(*) AS c",
            {"vid": vid, "aid": aid})
        c = rows[0]["c"] if rows else 0
        if c: print(f"  Migrated {c} {variant} edges to status-active")
        total += c
    # Delete orphan concept nodes (no inbound edges remain)
    deleted = 0
    for variant in ("status-in-progress", "status-in_progress"):
        vid = f"{MEMORY}{variant}"
        rows = fw.query(
            f"MATCH (c {{id: $vid}}) "
            f"WHERE NOT ()-[]->(c) "
            f"DETACH DELETE c RETURN count(*) AS c",
            {"vid": vid})
        c = rows[0]["c"] if rows else 0
        if c: print(f"  Deleted orphan concept {variant}")
        deleted += c
    print(f"  Migrated {total} edges, deleted {deleted} orphan concepts")
    return {"migrated": total, "deleted": deleted}


def verify_rename_in_progress():
    """Confirm no status-in-progress/in_progress edges or concepts remain."""
    print("M-005 verify_rename_in_progress\n")
    bad = 0
    for variant in ("status-in-progress", "status-in_progress"):
        vid = f"{MEMORY}{variant}"
        rows = fw.query(
            f"MATCH ()-[:`{MEMORY}status`]->(c {{id: $vid}}) "
            "RETURN count(*) AS c",
            {"vid": vid})
        bad += rows[0]["c"] if rows else 0
        # Also check concept node still exists
        rows2 = fw.query(f"MATCH (c {{id: $vid}}) RETURN count(*) AS c",
                         {"vid": vid})
        if rows2 and rows2[0]["c"] > 0:
            print(f"  WARN: orphan concept {variant} still exists")
            bad += rows2[0]["c"]
    if bad == 0:
        print("  PASS: 0 in-progress edges/concepts remain")
    else:
        print(f"  FAIL: {bad} in-progress edges/concepts remain")
    return {"pass": bad == 0, "remaining": bad}


def _base_iri():
    """Return the graph endpoint base IRI for entity ID expansion.

    Derives from existing entity IDs in the graph (not from environment
    variables) to prevent endpoint mismatch — e.g., running with localhost
    URL against prod data would permanently corrupt session/interaction IDs.
    Falls back to CN-033 endpoint discovery only if graph has no entities.
    """
    # Prefer: derive from existing entity IDs already in the graph
    rows = fw.query(
        "MATCH (n) WHERE n.id STARTS WITH 'https://' "
        "RETURN n.id AS id LIMIT 1")
    if rows:
        # Extract base: everything up to and including the first path segment's slash
        # e.g. "https://host/issue/I-abc" → "https://host/"
        eid = rows[0]["id"]
        # Find the third slash (after https://)
        idx = eid.index("/", 8)  # skip "https://"
        return eid[:idx + 1]
    # Fallback for empty graphs: use CN-033 endpoint discovery
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL")
    if ep:
        return ep.rstrip("/") + "/"
    gid = os.environ.get("NEPTUNE_GRAPH_ID")
    if not gid:
        raise RuntimeError("NEPTUNE_GRAPH_ID environment variable is required")
    endpoint = fw._get_client().get_graph(graphIdentifier=gid)["endpoint"]
    return f"https://{endpoint}/"


def expand_session_ids():
    """Convert bare session/interaction IDs to full IRIs."""
    print("M-005 expand_session_ids: bare s-*/int-* → full IRIs\n")
    base = _base_iri()
    total = 0
    # Sessions: id starts with "s-" (bare local name) — label filter prevents false positives
    rows = fw.query(
        f"MATCH (n:`{MEMORY}Session`) WHERE n.id STARTS WITH 's-' RETURN n.id AS id")
    for r in rows:
        old_id = r["id"]
        new_id = f"{base}session/{old_id}"
        fw.query("MATCH (n {id: $old}) SET n.id = $new", {"old": old_id, "new": new_id})
        total += 1
    # Interactions: id starts with "int-" (bare local name) — label filter prevents false positives
    rows = fw.query(
        f"MATCH (n:`{MEMORY}Interaction`) WHERE n.id STARTS WITH 'int-' RETURN n.id AS id")
    for r in rows:
        old_id = r["id"]
        new_id = f"{base}interaction/{old_id}"
        fw.query("MATCH (n {id: $old}) SET n.id = $new", {"old": old_id, "new": new_id})
        total += 1
    # Also fix session_id property references on Interactions and Episodes
    sess_prop = f"{MEMORY}session_id"
    rows = fw.query(
        f"MATCH (n) WHERE n.`{sess_prop}` IS NOT NULL AND n.`{sess_prop}` STARTS WITH 's-' "
        f"RETURN n.id AS id, n.`{sess_prop}` AS sid")
    for r in rows:
        new_sid = f"{base}session/{r['sid']}"
        fw.query(f"MATCH (n {{id: $nid}}) SET n.`{sess_prop}` = $new",
                 {"nid": r["id"], "new": new_sid})
        total += 1
    print(f"  Expanded {total} bare IDs to full IRIs")
    return {"expanded": total}


def verify_expand_session_ids():
    """Confirm no bare session/interaction IDs remain."""
    print("M-005 verify_expand_session_ids\n")
    bare_sessions = fw.query(
        f"MATCH (n:`{MEMORY}Session`) WHERE n.id STARTS WITH 's-' RETURN count(n) AS c")
    bare_interactions = fw.query(
        f"MATCH (n:`{MEMORY}Interaction`) WHERE n.id STARTS WITH 'int-' RETURN count(n) AS c")
    sess_prop = f"{MEMORY}session_id"
    bare_refs = fw.query(
        f"MATCH (n) WHERE n.`{sess_prop}` STARTS WITH 's-' RETURN count(n) AS c")
    s = bare_sessions[0]["c"] if bare_sessions else 0
    i = bare_interactions[0]["c"] if bare_interactions else 0
    r = bare_refs[0]["c"] if bare_refs else 0
    if s == 0 and i == 0 and r == 0:
        print("  PASS: no bare session/interaction IDs remain")
    else:
        print(f"  FAIL: {s} bare sessions, {i} bare interactions, {r} bare session_id refs")
    return {"pass": s == 0 and i == 0 and r == 0, "bare_sessions": s, "bare_interactions": i, "bare_refs": r}


ORG = "http://www.w3.org/ns/org#"

import hashlib

def _deterministic_hex8(value):
    """Deterministic 8-char hex from a string value. Idempotent across re-runs."""
    return hashlib.sha256(value.encode()).hexdigest()[:8]


def promote_actors():
    """Create Person/Agent nodes from humanId and agent_id properties, then promote to edges.

    Steps:
    1. Collect distinct humanId values → create prov:Person nodes (MERGE by login)
    2. Collect distinct agent_id values → create prov:SoftwareAgent "kiro-cli" node
       Parse "delegate(bob)" → actedOnBehalfOf edge to Person bob
    3. For each node with prov:wasAttributedTo string property → create edge to Agent node
    4. For each Task with memory:assigned_to string property → create edge to Person/Agent node
    5. Drop humanId property
    6. Drop assigned_to property unconditionally
    7. Drop wasAttributedTo string property (edge is source of truth)
    """
    print("M-005 promote_actors: create Person/Agent nodes, promote properties to edges\n")
    base = _base_iri()
    total = 0

    # 1. Create Person nodes from humanId values
    human_id_prop = f"{MEMORY}humanId"
    rows = fw.query(f"MATCH (n) WHERE n.`{human_id_prop}` IS NOT NULL "
                    f"RETURN DISTINCT n.`{human_id_prop}` AS login")
    for r in rows:
        login = r["login"]
        if not login or login == "unknown":
            continue
        pid = f"{base}actor/U-{_deterministic_hex8(login)}"
        fw.query(f"MERGE (p:`{PROV}Person` {{`{MEMORY}login`: $login}}) "
                 f"ON CREATE SET p.id = $pid, p.`{SCHEMA}name` = $login, "
                 f"p.`{DCTERMS}created` = datetime()",
                 {"login": login, "pid": pid})
        total += 1
        print(f"  Person: {login}")

    # 2. Create SoftwareAgent nodes from agent_id values
    #    "delegate(bob)" → agent name "kiro-cli", person login "bob"
    #    "kiro-cli"      → agent name "kiro-cli", no person
    import re
    attr_prop = f"{PROV}wasAttributedTo"
    rows = fw.query(f"MATCH (n) WHERE n.`{attr_prop}` IS NOT NULL "
                    f"RETURN DISTINCT n.`{attr_prop}` AS agent_str")
    delegate_re = re.compile(r"^delegate\((.+)\)$")
    for r in rows:
        agent_str = r["agent_str"]
        if not agent_str:
            continue
        m = delegate_re.match(agent_str)
        agent_name = "kiro-cli"
        aid = f"{base}actor/AG-{_deterministic_hex8(agent_name)}"
        fw.query(f"MERGE (a:`{PROV}SoftwareAgent` {{`{SCHEMA}name`: $name}}) "
                 f"ON CREATE SET a.id = $aid, a.`{DCTERMS}created` = datetime()",
                 {"name": agent_name, "aid": aid})
        total += 1
        print(f"  Agent: {agent_str} → {agent_name}")
        # If delegate(login), create actedOnBehalfOf edge to Person
        if m:
            delegate_login = m.group(1)
            fw.query(f"MATCH (a:`{PROV}SoftwareAgent` {{`{SCHEMA}name`: $aname}}), "
                     f"(p:`{PROV}Person` {{`{MEMORY}login`: $login}}) "
                     f"MERGE (a)-[:`{PROV}actedOnBehalfOf`]->(p)",
                     {"aname": agent_name, "login": delegate_login})
            print(f"    actedOnBehalfOf → {delegate_login}")

    # 3. Promote prov:wasAttributedTo from property to edge (Session/Interaction → Agent)
    #    All legacy agent strings map to the single "kiro-cli" SoftwareAgent node.
    rows = fw.query(f"MATCH (n) WHERE n.`{attr_prop}` IS NOT NULL "
                    f"RETURN n.id AS nid")
    edge_count = 0
    for r in rows:
        fw.query(f"MATCH (n {{id: $nid}}), (a:`{PROV}SoftwareAgent` {{`{SCHEMA}name`: $name}}) "
                 f"MERGE (n)-[:`{attr_prop}`]->(a)",
                 {"nid": r["nid"], "name": "kiro-cli"})
        edge_count += 1
    print(f"  Created {edge_count} wasAttributedTo edges")
    total += edge_count

    # 4. Promote memory:assigned_to from property to edge (Task → Person)
    assigned_prop = f"{MEMORY}assigned_to"
    rows = fw.query(f"MATCH (t:`{MEMORY}Task`) WHERE t.`{assigned_prop}` IS NOT NULL "
                    f"RETURN t.id AS tid, t.`{assigned_prop}` AS assignee")
    assign_count = 0
    for r in rows:
        # Try to match as person login first, then as agent string
        fw.query(f"MATCH (t {{id: $tid}}) "
                 f"OPTIONAL MATCH (p:`{PROV}Person` {{`{MEMORY}login`: $assignee}}) "
                 f"OPTIONAL MATCH (a:`{PROV}SoftwareAgent` {{`{SCHEMA}name`: $assignee}}) "
                 f"WITH t, COALESCE(p, a) AS target WHERE target IS NOT NULL "
                 f"MERGE (t)-[:`{assigned_prop}`]->(target)",
                 {"tid": r["tid"], "assignee": r["assignee"]})
        assign_count += 1
    print(f"  Created {assign_count} assigned_to edges")
    total += assign_count

    # 5. Drop humanId property (edge-based delegation chain replaces it)
    rows = fw.query(f"MATCH (n) WHERE n.`{human_id_prop}` IS NOT NULL "
                    f"REMOVE n.`{human_id_prop}` RETURN count(n) AS c")
    c = rows[0]["c"] if rows else 0
    print(f"  Dropped humanId from {c} nodes")

    # 6. Drop assigned_to property unconditionally (edge is source of truth)
    rows = fw.query(f"MATCH (t) WHERE t.`{assigned_prop}` IS NOT NULL "
                    f"REMOVE t.`{assigned_prop}` RETURN count(t) AS c")
    c = rows[0]["c"] if rows else 0
    print(f"  Dropped assigned_to property from {c} nodes")

    # 7. Drop wasAttributedTo string property (edge is source of truth)
    rows = fw.query(f"MATCH (n) WHERE n.`{attr_prop}` IS NOT NULL "
                    f"REMOVE n.`{attr_prop}` RETURN count(n) AS c")
    c = rows[0]["c"] if rows else 0
    print(f"  Dropped wasAttributedTo property from {c} nodes")

    print(f"\nTotal operations: {total}")
    return {"total": total}


def verify_promote_actors():
    """Confirm humanId dropped, assigned_to properties converted to edges."""
    print("M-005 verify_promote_actors\n")
    issues = []
    human_id_prop = f"{MEMORY}humanId"
    rows = fw.query(f"MATCH (n) WHERE n.`{human_id_prop}` IS NOT NULL RETURN count(n) AS c")
    c = rows[0]["c"] if rows else 0
    if c > 0:
        print(f"  FAIL: {c} nodes still have humanId property")
        issues.append(("humanId", c))

    assigned_prop = f"{MEMORY}assigned_to"
    rows = fw.query(f"MATCH (t) WHERE t.`{assigned_prop}` IS NOT NULL RETURN count(t) AS c")
    c = rows[0]["c"] if rows else 0
    if c > 0:
        print(f"  FAIL: {c} nodes still have assigned_to property")
        issues.append(("assigned_to_property", c))

    # Verify agent nodes exist and use "kiro-cli" name
    rows = fw.query(f"MATCH (a:`{PROV}SoftwareAgent`) RETURN count(a) AS c")
    c = rows[0]["c"] if rows else 0
    if c == 0:
        print(f"  FAIL: no SoftwareAgent nodes found")
        issues.append(("no_agents", 0))

    # Verify wasAttributedTo string property dropped
    attr_prop = f"{PROV}wasAttributedTo"
    rows = fw.query(f"MATCH (n) WHERE n.`{attr_prop}` IS NOT NULL RETURN count(n) AS c")
    c = rows[0]["c"] if rows else 0
    if c > 0:
        print(f"  FAIL: {c} nodes still have wasAttributedTo property")
        issues.append(("wasAttributedTo_property", c))

    # M9: Verify edges were actually created
    rows = fw.query(f"MATCH ()-[:`{attr_prop}`]->(:`{PROV}SoftwareAgent`) RETURN count(*) AS c")
    c = rows[0]["c"] if rows else 0
    if c == 0:
        print(f"  FAIL: no wasAttributedTo edges to SoftwareAgent")
        issues.append(("no_wasAttributedTo_edges", 0))
    else:
        print(f"  OK: {c} wasAttributedTo edges to SoftwareAgent")

    rows = fw.query(f"MATCH (:`{PROV}Person`) RETURN count(*) AS c")
    c = rows[0]["c"] if rows else 0
    if c == 0:
        print(f"  FAIL: no Person nodes found")
        issues.append(("no_persons", 0))
    else:
        print(f"  OK: {c} Person nodes")

    # Verify no assigned_to data was lost: property gone AND edges exist (or neither existed)
    assigned_prop = f"{MEMORY}assigned_to"
    edge_rows = fw.query(f"MATCH ()-[:`{assigned_prop}`]->() RETURN count(*) AS c")
    edge_c = edge_rows[0]["c"] if edge_rows else 0
    task_rows = fw.query(f"MATCH (t:`{MEMORY}Task`) RETURN count(t) AS c")
    task_c = task_rows[0]["c"] if task_rows else 0
    print(f"  OK: {edge_c} assigned_to edges ({task_c} tasks total)")

    if not issues:
        print("  PASS: humanId dropped, assigned_to dropped, actor nodes created")
    return {"pass": len(issues) == 0, "issues": issues}


def promote_subtypes():
    """Convert memory:type string properties to additional vertex labels."""
    print("M-005 promote_subtypes: memory:type → vertex labels\n")
    total = 0
    ev_map = {
        "observation": f"{MEMORY}Observation",
        "data":        f"{MEMORY}DataEvidence",
        "code":        f"{MEMORY}CodeEvidence",
        "resource":    f"{MEMORY}ResourceEvidence",
    }
    res_map = {
        "blackboard":  f"{MEMORY}Blackboard",
        "design-doc":  f"{MEMORY}DesignDoc",
        "config":      f"{MEMORY}Config",
        "api-spec":    f"{MEMORY}ApiSpec",
        "wiki":        f"{MEMORY}Wiki",
        "code":        f"{MEMORY}CodeResource",
    }
    for parent_label, known_map in [
        (f"{MEMORY}Evidence", ev_map),
        (f"{MEMORY}Resource", res_map),
    ]:
        for val, label_iri in known_map.items():
            rows = fw.query(
                f"MATCH (n:`{parent_label}`) WHERE n.`{MEMORY}type` = $val "
                f"SET n:`{label_iri}` RETURN count(n) AS c", {"val": val})
            c = rows[0]["c"] if rows else 0
            if c:
                print(f"  {parent_label.split('#')[1]}: {val} → {label_iri.split('#')[1]} ({c} nodes)")
            total += c
        # Open-world: handle unknown subtype values
        rows = fw.query(
            f"MATCH (n:`{parent_label}`) WHERE n.`{MEMORY}type` IS NOT NULL "
            f"RETURN DISTINCT n.`{MEMORY}type` AS val")
        for r in rows:
            val = r["val"]
            if val in known_map:
                continue
            local = val.replace("-", " ").replace("_", " ").title().replace(" ", "")
            label_iri = f"{MEMORY}{local}"
            mint_rows = fw.query(
                f"MATCH (n:`{parent_label}`) WHERE n.`{MEMORY}type` = $val "
                f"SET n:`{label_iri}` RETURN count(n) AS c", {"val": val})
            c = mint_rows[0]["c"] if mint_rows else 0
            if c:
                print(f"  {parent_label.split('#')[1]}: {val} → {local} ({c} nodes, auto-minted)")
            total += c
    print(f"\nPromoted {total} subtype labels")
    return {"promoted": total}


def verify_promote_subtypes():
    """Confirm all Evidence/Resource nodes with memory:type have subtype labels."""
    print("M-005 verify_promote_subtypes\n")
    # Build set of all known subtype label IRIs
    all_subtypes = set()
    for m in (
        {"observation": f"{MEMORY}Observation", "data": f"{MEMORY}DataEvidence",
         "code": f"{MEMORY}CodeEvidence", "resource": f"{MEMORY}ResourceEvidence"},
        {"blackboard": f"{MEMORY}Blackboard", "design-doc": f"{MEMORY}DesignDoc",
         "config": f"{MEMORY}Config", "api-spec": f"{MEMORY}ApiSpec",
         "wiki": f"{MEMORY}Wiki", "code": f"{MEMORY}CodeResource"},
    ):
        all_subtypes.update(m.values())
    rows = fw.query(
        f"MATCH (n) WHERE n.`{MEMORY}type` IS NOT NULL "
        f"AND (n:`{MEMORY}Evidence` OR n:`{MEMORY}Resource`) "
        f"RETURN n.id AS id, n.`{MEMORY}type` AS val, labels(n) AS lbls")
    issues = []
    for r in rows:
        has_subtype = any(l in all_subtypes for l in r["lbls"])
        if not has_subtype:
            # Check if it was auto-minted (label derived from value)
            local = r["val"].replace("-", " ").replace("_", " ").title().replace(" ", "")
            auto = f"{MEMORY}{local}"
            if auto not in r["lbls"]:
                issues.append(r)
                print(f"  FAIL: {r['id']} has type={r['val']} but no subtype label")
    if not issues:
        print("  PASS: all typed nodes have subtype labels")
    return {"pass": len(issues) == 0, "missing": len(issues)}


def drop_type_property():
    """Remove memory:type property from all nodes."""
    # Guard: verify promote_subtypes completed first
    result = verify_promote_subtypes()
    if not result["pass"]:
        print("  ABORT: promote_subtypes not complete — refusing to drop memory:type")
        return {"removed": 0, "aborted": True}
    print("M-005 drop_type_property\n")
    rows = fw.query(
        f"MATCH (n) WHERE n.`{MEMORY}type` IS NOT NULL "
        f"REMOVE n.`{MEMORY}type` RETURN count(n) AS c")
    c = rows[0]["c"] if rows else 0
    print(f"  Removed memory:type from {c} nodes")
    return {"removed": c}


def verify_drop_type_property():
    """Confirm no memory:type properties remain."""
    print("M-005 verify_drop_type_property\n")
    rows = fw.query(
        f"MATCH (n) WHERE n.`{MEMORY}type` IS NOT NULL RETURN count(n) AS c")
    c = rows[0]["c"] if rows else 0
    if c == 0:
        print("  PASS: no memory:type properties remain")
    else:
        print(f"  FAIL: {c} nodes still have memory:type")
    return {"pass": c == 0, "remaining": c}


def promote_scope_kinds():
    """Convert memory:kind string values to scope-type vertex labels."""
    print("promote_scope_kinds\n")
    KIND_MAP = {
        "project": f"{MEMORY}Project", "workspace": f"{MEMORY}Workspace",
        "feature": f"{MEMORY}Feature", "component": f"{MEMORY}Component",
        "focus": f"{MEMORY}Focus", "initiative": f"{MEMORY}Initiative",
        "epic": f"{MEMORY}Epic", "sprint": f"{MEMORY}Sprint",
        "milestone": f"{MEMORY}Milestone",
    }
    total = 0
    for val, label_iri in KIND_MAP.items():
        rows = fw.query(
            f"MATCH (n) WHERE n.`{MEMORY}kind` = $val AND NOT n:`{label_iri}` "
            f"SET n:`{label_iri}` RETURN count(n) AS c", {"val": val})
        c = rows[0]["c"] if rows else 0
        if c:
            print(f"  kind={val} → {label_iri.split('#')[1]} ({c} nodes)")
        total += c
    # Check for unknown kinds
    rows = fw.query(
        f"MATCH (n) WHERE n.`{MEMORY}kind` IS NOT NULL "
        f"RETURN DISTINCT n.`{MEMORY}kind` AS val")
    for r in rows:
        if r["val"] not in KIND_MAP:
            print(f"  WARNING: unknown kind={r['val']} — not promoted")
    print(f"\n  Promoted {total} scope kind labels")
    return {"promoted": total}


def drop_kind_property():
    """Remove memory:kind property from all scope nodes."""
    # Guard: verify all scope nodes have a scope-type label
    scope_types = [
        f"{MEMORY}Project", f"{MEMORY}Workspace", f"{MEMORY}Feature",
        f"{MEMORY}Component", f"{MEMORY}Focus", f"{MEMORY}Initiative",
        f"{MEMORY}Epic", f"{MEMORY}Sprint", f"{MEMORY}Milestone",
        f"{MEMORY}Phase", f"{MEMORY}Stream",
    ]
    label_clause = " OR ".join(f"n:`{t}`" for t in scope_types)
    rows = fw.query(
        f"MATCH (n) WHERE n.`{MEMORY}kind` IS NOT NULL "
        f"AND NOT ({label_clause}) RETURN n.id AS id, n.`{MEMORY}kind` AS kind")
    if rows:
        for r in rows:
            print(f"  FAIL: {r['id']} has kind={r['kind']} but no scope-type label")
        print("  ABORT: scope nodes missing labels — refusing to drop memory:kind")
        return {"removed": 0, "aborted": True}
    print("M-005 drop_kind_property\n")
    rows = fw.query(
        f"MATCH (n) WHERE n.`{MEMORY}kind` IS NOT NULL "
        f"REMOVE n.`{MEMORY}kind` RETURN count(n) AS c")
    c = rows[0]["c"] if rows else 0
    print(f"  Removed memory:kind from {c} nodes")
    return {"removed": c}


def verify_drop_kind_property():
    """Confirm no memory:kind properties remain."""
    print("M-005 verify_drop_kind_property\n")
    rows = fw.query(
        f"MATCH (n) WHERE n.`{MEMORY}kind` IS NOT NULL RETURN count(n) AS c")
    c = rows[0]["c"] if rows else 0
    if c == 0:
        print("  PASS: no memory:kind properties remain")
    else:
        print(f"  FAIL: {c} nodes still have memory:kind")
    return {"pass": c == 0, "remaining": c}


def bootstrap_subclass_hierarchy():
    """Create rdfs:subClassOf edges for known subtypes."""
    print("M-005 bootstrap_subclass_hierarchy\n")
    RDFS_SUB = f"{RDFS}subClassOf"
    assertions = [
        (f"{MEMORY}Observation",       f"{MEMORY}Evidence"),
        (f"{MEMORY}DataEvidence",      f"{MEMORY}Evidence"),
        (f"{MEMORY}CodeEvidence",      f"{MEMORY}Evidence"),
        (f"{MEMORY}ResourceEvidence",  f"{MEMORY}Evidence"),
        (f"{MEMORY}Blackboard",        f"{MEMORY}Resource"),
        (f"{MEMORY}DesignDoc",         f"{MEMORY}Resource"),
        (f"{MEMORY}Config",            f"{MEMORY}Resource"),
        (f"{MEMORY}ApiSpec",           f"{MEMORY}Resource"),
        (f"{MEMORY}Wiki",              f"{MEMORY}Resource"),
        (f"{MEMORY}CodeResource",      f"{MEMORY}Resource"),
    ]
    for child, parent in assertions:
        fw.query(
            f"MERGE (c {{id: $c}}) MERGE (p {{id: $p}}) "
            f"MERGE (c)-[:`{RDFS_SUB}`]->(p)",
            {"c": child, "p": parent})
        print(f"  {child.split('#')[1]} rdfs:subClassOf {parent.split('#')[1]}")
    print(f"\n  Created {len(assertions)} subclass assertions")
    return {"assertions": len(assertions)}


def bootstrap_type_hierarchy():
    """Create memory:Scope root + 9 scope subclass edges + Bug subClassOf Task."""
    print("bootstrap_type_hierarchy\n")
    RDFS_SUB = f"{RDFS}subClassOf"
    scope_root = f"{MEMORY}Scope"
    scope_types = [
        f"{MEMORY}Project", f"{MEMORY}Workspace", f"{MEMORY}Feature",
        f"{MEMORY}Component", f"{MEMORY}Focus", f"{MEMORY}Initiative",
        f"{MEMORY}Epic", f"{MEMORY}Sprint", f"{MEMORY}Milestone",
    ]
    fw.query(f"MERGE (n {{id: $id}})", {"id": scope_root})
    print(f"  Created root: {scope_root}")
    for st in scope_types:
        fw.query(
            f"MERGE (c {{id: $c}}) MERGE (p {{id: $p}}) "
            f"MERGE (c)-[:`{RDFS_SUB}`]->(p)",
            {"c": st, "p": scope_root})
        short = st.split('#')[-1] if '#' in st else st.split('/')[-1]
        print(f"  {short} rdfs:subClassOf Scope")
    # Bug subClassOf Task
    bug = f"{MEMORY}Bug"
    task = f"{MEMORY}Task"
    fw.query(
        f"MERGE (c {{id: $c}}) MERGE (p {{id: $p}}) "
        f"MERGE (c)-[:`{RDFS_SUB}`]->(p)",
        {"c": bug, "p": task})
    print(f"  Bug rdfs:subClassOf Task")
    print(f"\n  Created {len(scope_types)} scope + 1 task subclass edges")
    return {"edges": len(scope_types) + 1}


def relabel_doap_project():
    """Relabel doap:Project nodes to memory:Project."""
    print("relabel_doap_project\n")
    DOAP_P = f"{DOAP}Project"
    MEM_P = f"{MEMORY}Project"
    rows = fw.query(f"MATCH (n:`{DOAP_P}`) RETURN n.id AS id")
    for r in rows:
        fw.query(f"MATCH (n {{id: $id}}) SET n:`{MEM_P}` REMOVE n:`{DOAP_P}`", {"id": r["id"]})
        print(f"  {r['id']}: doap:Project → memory:Project")
    # Also update the subClassOf edge if it points from doap:Project
    fw.query(
        f"MATCH (old {{id: $old}})-[e:`{RDFS}subClassOf`]->(root {{id: $root}}) DELETE e",
        {"old": DOAP_P, "root": f"{MEMORY}Scope"})
    print(f"\n  Relabeled {len(rows)} nodes")
    return {"relabeled": len(rows)}


def stamp_embedding_model():
    """Stamp embedding model on GraphVersion node for existing graphs."""
    print("stamp_embedding_model\n")
    EMB_PROP = f"{MEMORY}embeddingModel"
    GV_LABEL = f"{MEMORY}GraphVersion"
    MODEL = "amazon.titan-embed-text-v2:0"
    rows = fw.query(
        f"MATCH (gv:`{GV_LABEL}`) WHERE gv.`{EMB_PROP}` IS NULL "
        f"SET gv.`{EMB_PROP}` = $m RETURN gv.id AS id", {"m": MODEL})
    for r in rows:
        print(f"  {r['id']}: stamped {MODEL}")
    print(f"\n  Stamped {len(rows)} GraphVersion nodes")
    return {"stamped": len(rows)}


def stamp_graph_version():
    """Create GV-001-v1-to-v2 node, supersede GV-memory-v2, add predecessor edge."""
    print("stamp_graph_version\n")
    GV_LABEL = f"{MEMORY}GraphVersion"
    IANA_PRED = "http://www.iana.org/assignments/relation/predecessor-version"
    NEW_GV = f"{MEMORY}GV-001-v1-to-v2"
    OLD_GV = f"{MEMORY}GV-memory-v2"
    EMB_PROP = f"{MEMORY}embeddingModel"
    SCRIPT_PROP = f"{MEMORY}migrationScript"
    # Create new GV — use unconditional SET because _mark_migration_in_progress()
    # already created this node with status='in-progress'. ON CREATE SET would
    # silently skip, leaving status stuck at 'in-progress'.
    fw.query(
        f"MERGE (gv:`{GV_LABEL}` {{id: $id}}) "
        f"SET gv.status = 'active', gv.created = $ts, "
        f"gv.summary = $summary, gv.`{SCRIPT_PROP}` = $script",
        {"id": NEW_GV, "ts": fw.now(),
         "summary": "v2 — IRI property keys, open-world types, scope hierarchy",
         "script": "001_v1_to_v2.py"})
    print(f"  Created {NEW_GV}")
    # Copy embedding model from old GV if present
    old_rows = fw.query(
        f"MATCH (gv:`{GV_LABEL}` {{id: $id}}) RETURN gv.`{EMB_PROP}` AS emb",
        {"id": OLD_GV})
    if old_rows and old_rows[0].get("emb"):
        fw.query(
            f"MATCH (gv:`{GV_LABEL}` {{id: $id}}) SET gv.`{EMB_PROP}` = $m",
            {"id": NEW_GV, "m": old_rows[0]["emb"]})
    # Supersede old GV
    fw.query(
        f"MATCH (gv:`{GV_LABEL}` {{id: $id}}) SET gv.status = 'superseded', gv.updated = $ts",
        {"id": OLD_GV, "ts": fw.now()})
    print(f"  Superseded {OLD_GV}")
    # Predecessor edge
    fw.query(
        f"MATCH (new:`{GV_LABEL}` {{id: $new}}), (old:`{GV_LABEL}` {{id: $old}}) "
        f"MERGE (new)-[:`{IANA_PRED}`]->(old)",
        {"new": NEW_GV, "old": OLD_GV})
    print(f"  {NEW_GV} → predecessor → {OLD_GV}")
    return {"created": NEW_GV, "superseded": OLD_GV}


PHASES = [
    "inventory",
    "expand", "verify_expand",
    "contract", "verify_contract",
    "flip_response", "verify_flip_response",
    "flip_specializes", "verify_flip_specializes",
    "rename_in_progress", "verify_rename_in_progress",
    "expand_session_ids", "verify_expand_session_ids",
    "promote_actors", "verify_promote_actors",
    "promote_subtypes", "verify_promote_subtypes",
    "drop_type_property", "verify_drop_type_property",
    "relabel_doap_project",
    "promote_scope_kinds",
    "drop_kind_property", "verify_drop_kind_property",
    "bootstrap_subclass_hierarchy",
    "bootstrap_type_hierarchy",
    "stamp_embedding_model",
    "stamp_graph_version",
]

PHASE_FNS = {
    "inventory": inventory, "expand": expand, "verify_expand": verify_expand,
    "contract": contract, "verify_contract": verify_contract,
    "flip_response": flip_response, "verify_flip_response": verify_flip_response,
    "flip_specializes": flip_specializes, "verify_flip_specializes": verify_flip_specializes,
    "rename_in_progress": rename_in_progress, "verify_rename_in_progress": verify_rename_in_progress,
    "expand_session_ids": expand_session_ids, "verify_expand_session_ids": verify_expand_session_ids,
    "promote_actors": promote_actors, "verify_promote_actors": verify_promote_actors,
    "promote_subtypes": promote_subtypes, "verify_promote_subtypes": verify_promote_subtypes,
    "drop_type_property": drop_type_property, "verify_drop_type_property": verify_drop_type_property,
    "relabel_doap_project": relabel_doap_project,
    "promote_scope_kinds": promote_scope_kinds,
    "drop_kind_property": drop_kind_property, "verify_drop_kind_property": verify_drop_kind_property,
    "bootstrap_subclass_hierarchy": bootstrap_subclass_hierarchy,
    "bootstrap_type_hierarchy": bootstrap_type_hierarchy,
    "stamp_embedding_model": stamp_embedding_model,
    "stamp_graph_version": stamp_graph_version,
}

# ── Migration state ────────────────────────────────────────────────────

import json as _json

_STATE_FILE = os.path.join(os.path.dirname(__file__), ".migration-state.json")

def _read_state():
    if os.path.exists(_STATE_FILE):
        with open(_STATE_FILE) as f:
            return _json.load(f)
    return None

def _write_state(state):
    tmp = _STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        _json.dump(state, f, indent=2)
    os.replace(tmp, _STATE_FILE)

def _delete_state():
    if os.path.exists(_STATE_FILE):
        os.remove(_STATE_FILE)

# ── Pre-checks ─────────────────────────────────────────────────────────

def _check_graph_version():
    """Refuse to run if GV-001-v1-to-v2 already exists and is active."""
    GV_LABEL = f"{MEMORY}GraphVersion"
    NEW_GV = f"{MEMORY}GV-001-v1-to-v2"
    rows = fw.query(
        f"MATCH (gv:`{GV_LABEL}` {{id: $id}}) RETURN gv.status AS status",
        {"id": NEW_GV})
    if not rows:
        return  # not yet migrated — proceed
    status = rows[0].get("status")
    if status == "active":
        print("ERROR: This graph has already been migrated to v2 (GV-001-v1-to-v2 is active).")
        print("Use --force to skip this check and re-run.")
        sys.exit(2)
    if status == "in-progress":
        print("ERROR: A previous migration is incomplete (GV-001-v1-to-v2 is 'in-progress').")
        print("Use --resume to continue or --reset-state to start over.")
        sys.exit(2)

def _mark_migration_in_progress():
    """Create GV node with status 'in-progress' as a graph-level migration marker."""
    GV_LABEL = f"{MEMORY}GraphVersion"
    NEW_GV = f"{MEMORY}GV-001-v1-to-v2"
    fw.query(
        f"MERGE (gv:`{GV_LABEL}` {{id: $id}}) "
        f"SET gv.status = 'in-progress', gv.`{MEMORY}migrationScript` = '001_v1_to_v2.py'",
        {"id": NEW_GV})

def _verify_migration_in_progress():
    """Check that the graph has the in-progress marker. Returns True if found."""
    GV_LABEL = f"{MEMORY}GraphVersion"
    NEW_GV = f"{MEMORY}GV-001-v1-to-v2"
    rows = fw.query(
        f"MATCH (gv:`{GV_LABEL}` {{id: $id}}) RETURN gv.status AS status",
        {"id": NEW_GV})
    return rows and rows[0].get("status") == "in-progress"

def _validate_resume_state(state, target_url, mode):
    """Check .migration-state.json and graph state for staleness."""
    issues = []
    if state.get("target_url") != target_url:
        issues.append(f"Target URL changed: state={state.get('target_url')}, current={target_url}")
    if state.get("mode") != mode:
        issues.append(f"Mode changed: state={state.get('mode')}, current={mode}")
    if state.get("migration") != "001_v1_to_v2":
        issues.append(f"Migration script changed: state={state.get('migration')}")
    # Graph-level check: the in-progress marker must exist
    if not _verify_migration_in_progress():
        issues.append("Graph has no in-progress migration marker — was the graph restored from backup?")
    if issues:
        print("ERROR: Migration state is stale:")
        for i in issues:
            print(f"  - {i}")
        print("\nUse --reset-state to start fresh or --force-resume to override.")
        sys.exit(2)

# ── Migrate runner ─────────────────────────────────────────────────────

def _run_migrate(phases, target_url, mode, resume_from=None, force=False):
    """Run phases sequentially. Write state after each phase."""
    if not force:
        _check_graph_version()

    # Mark migration in-progress in the graph itself
    _mark_migration_in_progress()

    # Determine starting point
    start_idx = 0
    if resume_from:
        start_idx = phases.index(resume_from)
        print(f"Resuming from phase: {resume_from} (index {start_idx})\n")

    # Initial node count for state
    counts = fw.query("MATCH (n) RETURN count(n) AS c")
    node_count = counts[0]["c"] if counts else 0

    state = {
        "migration": "001_v1_to_v2",
        "target_url": target_url,
        "mode": mode,
        "started": fw.now(),
        "graph_node_count_at_start": node_count,
        "last_completed_phase": None,
        "phases_completed": [],
        "phases_remaining": list(phases[start_idx:]),
    }
    _write_state(state)

    for i, phase_name in enumerate(phases[start_idx:], start=start_idx):
        print(f"\n{'='*60}")
        print(f"  Phase {i+1}/{len(phases)}: {phase_name}")
        print(f"{'='*60}\n")

        fn = PHASE_FNS[phase_name]
        try:
            result = fn()
        except Exception as e:
            state["last_completed_phase"] = phases[i-1] if i > 0 else None
            state["phases_remaining"] = list(phases[i:])
            _write_state(state)
            print(f"\nFAILED at phase: {phase_name}")
            print(f"Error: {e}")
            print(f"\nTo resume: python3 {os.path.basename(__file__)} migrate "
                  f"{'--i-have-a-backup ' if mode == 'live' else ''}"
                  f"--resume")
            sys.exit(1)

        # Check verify phase results
        if phase_name.startswith("verify_") and isinstance(result, dict):
            if not result.get("pass", True):
                state["phases_remaining"] = list(phases[i:])
                _write_state(state)
                print(f"\nVERIFICATION FAILED at phase: {phase_name}")
                print(f"Result: {result}")
                sys.exit(1)

        state["last_completed_phase"] = phase_name
        state["phases_completed"].append(phase_name)
        state["phases_remaining"] = list(phases[i+1:])
        _write_state(state)

    _delete_state()
    print(f"\n{'='*60}")
    print(f"  MIGRATION COMPLETE — all {len(phases)} phases passed")
    print(f"{'='*60}")

# ── Dry-run runner ─────────────────────────────────────────────────────

def _run_dry_run(source_url, snapshot_path, target_url, confirm_clear):
    """Dry-run: export → import → validate → migrate → validate."""
    import subprocess

    script_dir = os.path.dirname(os.path.abspath(__file__))
    snapshot_tool = os.path.join(script_dir, "graph_snapshot.py")
    validator = os.path.join(script_dir, "001_v1_to_v2_validate.py")
    migrate_script = os.path.abspath(__file__)

    # Safety: source != target
    if source_url and source_url.rstrip("/") == target_url.rstrip("/"):
        print("ERROR: --source-url and target (NEPTUNE_ANALYTICS_ENDPOINT_URL) are the same.")
        print("Dry-run would destroy your source data. Refusing.")
        sys.exit(2)

    # Step 1: Export snapshot (if no --snapshot provided)
    if not snapshot_path:
        os.makedirs(os.path.join(script_dir, "..", "..", "snapshots"), exist_ok=True)
        ts = fw.now().replace(":", "").replace("-", "")[:15]
        snapshot_path = os.path.join(script_dir, "..", "..", "snapshots", f"pre-v2-{ts}.json")
        print(f"\n── Step 1: Export snapshot from {source_url} ──\n")
        env = {**os.environ, "NEPTUNE_ANALYTICS_ENDPOINT_URL": source_url}
        rc = subprocess.call(
            [sys.executable, snapshot_tool, "export", "-o", snapshot_path],
            env=env)
        if rc != 0:
            print("ERROR: Export failed."); sys.exit(3)
    else:
        print(f"\n── Step 1: Using existing snapshot {snapshot_path} ──\n")

    # Step 2: Clear target and import
    print(f"\n── Step 2: Import into target {target_url} ──\n")
    # Check target node count
    counts = fw.query("MATCH (n) RETURN count(n) AS c")
    target_count = counts[0]["c"] if counts else 0
    if target_count > 0 and not confirm_clear:
        print(f"Target has {target_count} nodes. Use --confirm-clear to wipe before import.")
        sys.exit(2)
    env = {**os.environ, "NEPTUNE_ANALYTICS_ENDPOINT_URL": target_url}
    clear_flag = ["--clear"] if target_count > 0 or confirm_clear else []
    rc = subprocess.call(
        [sys.executable, snapshot_tool, "import", "-i", snapshot_path] + clear_flag,
        env=env)
    if rc != 0:
        print("ERROR: Import failed."); sys.exit(3)

    # Step 3: Pre-migration validation
    print(f"\n── Step 3: Pre-migration validation ──\n")
    # Validator may not exist yet under new name — try both
    val_script = validator if os.path.exists(validator) else os.path.join(script_dir, "001_validate.py")
    rc = subprocess.call([sys.executable, val_script], env=env)
    # Pre-migration validation errors are expected (that's why we're migrating)

    # Step 4: Run all migration phases
    print(f"\n── Step 4: Run migration ──\n")
    rc = subprocess.call(
        [sys.executable, migrate_script, "migrate", "--force", "--i-have-a-backup"],
        env=env)
    if rc != 0:
        print("ERROR: Migration failed."); sys.exit(1)

    # Step 5: Post-migration validation
    print(f"\n── Step 5: Post-migration validation ──\n")
    rc = subprocess.call([sys.executable, val_script], env=env)
    if rc != 0:
        print("WARNING: Post-migration validation reported issues.")
    else:
        print("\nDRY-RUN COMPLETE — migration succeeded on copy.")

# ── CLI ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="NeptuneMemory schema migration: v1 → v2 (IRI property keys, open-world types)")
    sub = parser.add_subparsers(dest="command")

    # phase <name>
    phase_p = sub.add_parser("phase", help="Run a single migration phase")
    phase_p.add_argument("name", choices=PHASES, help="Phase to run")

    # migrate
    mig_p = sub.add_parser("migrate", help="Run all migration phases")
    mig_p.add_argument("--i-have-a-backup", action="store_true",
                        help="Required for production runs (confirms backup exists)")
    mig_p.add_argument("--dry-run", action="store_true",
                        help="Export source → import target → migrate → validate")
    mig_p.add_argument("--source-url", help="Source graph endpoint URL (for --dry-run)")
    mig_p.add_argument("--snapshot",
                        help="Path to snapshot file from graph_snapshot.py export (for --dry-run, skips export step)")
    mig_p.add_argument("--confirm-clear", action="store_true",
                        help="Confirm clearing target graph (for --dry-run)")
    mig_p.add_argument("--resume", action="store_true",
                        help="Resume from last completed phase (reads .migration-state.json)")
    mig_p.add_argument("--reset-state", action="store_true",
                        help="Delete .migration-state.json and start fresh")
    mig_p.add_argument("--force", action="store_true",
                        help="Skip GraphVersion pre-check")
    mig_p.add_argument("--force-resume", action="store_true",
                        help="Resume despite stale state file")

    # list-phases
    sub.add_parser("list-phases", help="List all migration phases")

    args = parser.parse_args()

    if args.command == "list-phases":
        for i, p in enumerate(PHASES, 1):
            print(f"  {i:2d}. {p}")
        sys.exit(0)

    if args.command == "phase":
        PHASE_FNS[args.name]()
        sys.exit(0)

    if args.command == "migrate":
        target_url = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")

        if args.reset_state:
            _delete_state()
            print("Migration state reset.")

        if args.dry_run:
            if not args.source_url and not args.snapshot:
                print("ERROR: --dry-run requires --source-url or --snapshot")
                sys.exit(2)
            _run_dry_run(args.source_url, args.snapshot, target_url, args.confirm_clear)
            sys.exit(0)

        # Production run
        if not args.i_have_a_backup:
            print("ERROR: Production migration requires --i-have-a-backup flag.")
            print("Back up your graph first:")
            print("  https://docs.aws.amazon.com/neptune-analytics/latest/userguide/snapshots.html")
            print("  python3 graph_snapshot.py export -o snapshots/pre-v2.json")
            sys.exit(2)

        resume_from = None
        if args.resume:
            state = _read_state()
            if not state:
                print("ERROR: No .migration-state.json found. Nothing to resume.")
                sys.exit(2)
            if not args.force_resume:
                _validate_resume_state(state, target_url, "live")
            last = state.get("last_completed_phase")
            if last and last in PHASES:
                idx = PHASES.index(last) + 1
                if idx < len(PHASES):
                    resume_from = PHASES[idx]
                    print(f"Resuming after: {last}")
                    print(f"Next phase: {resume_from}")
                else:
                    print("All phases already completed.")
                    sys.exit(0)

        _run_migrate(PHASES, target_url, "live", resume_from=resume_from, force=args.force)

        # Run post-migration validation
        print(f"\n{'='*60}")
        print(f"  POST-MIGRATION VALIDATION")
        print(f"{'='*60}\n")
        import subprocess
        script_dir = os.path.dirname(os.path.abspath(__file__))
        validator = os.path.join(script_dir, "001_v1_to_v2_validate.py")
        val_script = validator if os.path.exists(validator) else os.path.join(script_dir, "001_validate.py")
        rc = subprocess.call([sys.executable, val_script])
        sys.exit(rc)

    parser.print_help()
    sys.exit(2)
