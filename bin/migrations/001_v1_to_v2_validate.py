#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Closed-world validator for NeptuneMemory graphs.

Enumerates all node labels, edge types, and properties in the graph and
compares against the known IA vocabulary. Reports anything unexpected.

Usage:
    NEPTUNE_GRAPH_ID=g-xxx python3 bin/migrations/001_v1_to_v2_validate.py
"""
import json, os, sys

MEMORY  = "http://aws.amazon.com/neptune/memory/vocab#"
IBIS    = "https://vocab.methodandstructure.com/ibis#"
SKOS    = "http://www.w3.org/2004/02/skos/core#"
DCTERMS = "http://purl.org/dc/terms/"
PROV    = "http://www.w3.org/ns/prov#"
OA      = "http://www.w3.org/ns/oa#"
IANA    = "http://www.iana.org/assignments/relation/"
RDFS    = "http://www.w3.org/2000/01/rdf-schema#"
SCHEMA  = "https://schema.org/"
DOAP    = "http://usefulinc.com/ns/doap#"
XSD     = "http://www.w3.org/2001/XMLSchema#"
RDF     = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"

# ── Known vocabulary ───────────────────────────────────────────────────

KNOWN_LABELS = {
    # Long-term memory
    f"{MEMORY}Episode", f"{MEMORY}Decision", f"{MEMORY}Procedure",
    f"{MEMORY}ProcedureVersion", f"{MEMORY}Resource", f"{MEMORY}ResourceVersion",
    f"{MEMORY}Evidence",
    f"{MEMORY}Constraint", f"{MEMORY}Task", f"{MEMORY}Bug",
    # Organization
    f"{MEMORY}Workspace", f"{MEMORY}Project", f"{MEMORY}Feature",
    f"{MEMORY}Component", f"{MEMORY}Focus",
    f"{MEMORY}Initiative", f"{MEMORY}Epic", f"{MEMORY}Sprint",
    f"{MEMORY}Milestone", f"{MEMORY}Phase", f"{MEMORY}Stream",
    f"{MEMORY}Scope",  # abstract root for scope hierarchy
    f"{MEMORY}Session", f"{MEMORY}Interaction",
    # Actors
    f"{PROV}Person", f"{PROV}SoftwareAgent",
    f"http://www.w3.org/ns/org#Organization",
    # IBIS
    f"{IBIS}Issue", f"{IBIS}Position", f"{IBIS}Argument",
    # SKOS
    f"{SKOS}Concept", f"{SKOS}ConceptScheme",
    # Annotation
    f"{OA}Annotation",
    # Infrastructure
    f"{MEMORY}GraphVersion",
    # Evidence subtypes
    f"{MEMORY}Observation", f"{MEMORY}DataEvidence", f"{MEMORY}CodeEvidence",
    f"{MEMORY}ResourceEvidence",
    # Resource subtypes
    f"{MEMORY}Blackboard", f"{MEMORY}DesignDoc", f"{MEMORY}Config",
    f"{MEMORY}ApiSpec", f"{MEMORY}Wiki", f"{MEMORY}CodeResource",
}

KNOWN_EDGES = {
    # IBIS
    f"{IBIS}responds-to", f"{IBIS}supports", f"{IBIS}opposes", f"{IBIS}specializes",
    # SKOS
    f"{SKOS}narrower", f"{SKOS}inScheme",
    # Dublin Core
    f"{DCTERMS}isPartOf", f"{DCTERMS}subject",
    # Provenance
    f"{PROV}wasGeneratedBy", f"{PROV}wasDerivedFrom",
    # Annotation
    f"{OA}hasTarget",
    # IANA link relations
    f"{IANA}latest-version", f"{IANA}predecessor-version", f"{IANA}version-history",
    # Memory
    f"{MEMORY}grounds", f"{MEMORY}backs", f"{MEMORY}status", f"{MEMORY}implements",
    f"{MEMORY}precededBy", f"{MEMORY}rationaleIn", f"{MEMORY}overrides",
    f"{MEMORY}assigned_to", f"{MEMORY}dispatchedBy",
    # Provenance — actor edges
    f"{PROV}wasAttributedTo", f"{PROV}actedOnBehalfOf",
    # Organization
    "http://www.w3.org/ns/org#hasMember", "http://www.w3.org/ns/org#subOrganizationOf",
    # RDFS
    f"{RDFS}subClassOf",
}

KNOWN_PROPERTIES = {
    # Standard vocabulary (full IRIs — the correct form)
    f"{DCTERMS}title", f"{DCTERMS}description", f"{DCTERMS}created",
    f"{DCTERMS}modified", f"{DCTERMS}source", f"{DCTERMS}format",
    f"{DCTERMS}creator", f"{DCTERMS}abstract",
    f"{RDFS}label",
    f"{SCHEMA}ratingValue",
    f"{SCHEMA}name",
    f"{OA}bodyValue",
    # Pre-migration: wasAttributedTo and assigned_to may exist as properties
    f"{PROV}wasAttributedTo", f"{MEMORY}assigned_to",
    # Memory domain
    f"{MEMORY}claim", f"{MEMORY}warrant", f"{MEMORY}qualifier",
    f"{MEMORY}rebuttal", f"{MEMORY}question", f"{MEMORY}answer",
    f"{MEMORY}outcome", f"{MEMORY}priority",
    f"{MEMORY}humanId", f"{MEMORY}executable", f"{MEMORY}verifiable",
    f"{MEMORY}body", f"{MEMORY}login",
    # Episode
    f"{MEMORY}agentResponse", f"{MEMORY}agentResponseUri", f"{MEMORY}tools_used", f"{MEMORY}files_modified",
    # Annotation
    f"{SCHEMA}bestRating",
    f"{MEMORY}context",
    # Task
    # Evidence
    f"{MEMORY}relevance",
    # Resource
    f"{MEMORY}uri",
    # Constraint
    f"{MEMORY}verification_method", f"{MEMORY}scope",
    # Tag/Concept
    f"{SKOS}prefLabel", f"{SKOS}altLabel",
    # S3 tiering
    f"{MEMORY}content_hash", f"{MEMORY}size_bytes", f"{MEMORY}summary",
    # Session/Interaction
    f"{MEMORY}session_id", f"{MEMORY}server_version",
    f"{MEMORY}embeddingModel", f"{MEMORY}migrationScript",
    f"{MEMORY}seq", f"{MEMORY}started",
    # Decision
    f"{MEMORY}approvedBy",
    # Versioning
    f"{MEMORY}validFrom", f"{MEMORY}validUntil", f"{MEMORY}versionNumber",
    # Neptune Analytics internal
    "~id", "~entityType",
    # Node identity (always present, graph-local)
    "id",
    # Embedding
    "neptune_embedding",
}

# Bare-key properties allowed ONLY on GraphVersion infrastructure nodes
GRAPHVERSION_BARE_KEYS = {
    "status", "summary", "created", "updated", "eol_date",
    "description", "label", "server_version",  # expand copies to IRI keys; contract skips GV
}

KNOWN_STATUS_IRIS = {
    f"{MEMORY}status-open", f"{MEMORY}status-resolved", f"{MEMORY}status-superseded",
    f"{MEMORY}status-exploring", f"{MEMORY}status-adopted", f"{MEMORY}status-rejected",
    f"{MEMORY}status-active", f"{MEMORY}status-upheld", f"{MEMORY}status-revised",
    f"{MEMORY}status-deprecated",
    f"{MEMORY}status-backlog", f"{MEMORY}status-ready",
    f"{MEMORY}status-blocked", f"{MEMORY}status-done",
}

# ── Graph queries ──────────────────────────────────────────────────────

def _connect(graph_id, region):
    import boto3
    from botocore.config import Config
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL")
    ckw = {"endpoint_url": ep} if ep else {}
    client = boto3.Session(
        profile_name=os.environ.get("NEPTUNE_MEMORY_AWS_PROFILE") or None,
        region_name=region
    ).client(
        "neptune-graph", config=Config(), **ckw)
    def q(cypher, params=None):
        kw = {"graphIdentifier": graph_id, "queryString": cypher, "language": "OPEN_CYPHER"}
        if params: kw["parameters"] = params
        return json.loads(client.execute_query(**kw)["payload"].read()).get("results", [])
    return q

def validate(graph_id, region="us-east-1"):
    q = _connect(graph_id, region)
    findings = []

    # 1. Unknown node labels
    rows = q("MATCH (n) UNWIND labels(n) AS lbl RETURN DISTINCT lbl ORDER BY lbl")
    for r in rows:
        lbl = r["lbl"]
        if lbl not in KNOWN_LABELS:
            findings.append(("WARN", "unknown-label", lbl))

    # 2. Unknown edge types
    rows = q("MATCH ()-[r]->() RETURN DISTINCT type(r) AS t ORDER BY t")
    for r in rows:
        t = r["t"]
        if t not in KNOWN_EDGES:
            findings.append(("WARN", "unknown-edge", t))

    # 3. Unknown node properties (context-aware: bare keys only allowed on GraphVersion)
    rows = q("MATCH (n) UNWIND keys(n) AS k RETURN DISTINCT k ORDER BY k")
    for r in rows:
        k = r["k"]
        if k in KNOWN_PROPERTIES:
            continue
        if k in GRAPHVERSION_BARE_KEYS:
            # Check if this bare key appears on non-GraphVersion nodes
            non_gv = q(
                f"MATCH (n) WHERE n.`{k}` IS NOT NULL AND NOT n:`{MEMORY}GraphVersion` "
                "RETURN count(n) AS c")
            c = non_gv[0]["c"] if non_gv else 0
            if c > 0:
                findings.append(("WARN", "unknown-property",
                                 f"{k} (bare key on {c} non-GraphVersion nodes)"))
            continue
        findings.append(("WARN", "unknown-property", k))

    # 3b. Unknown edge properties
    rows = q("MATCH ()-[r]->() UNWIND keys(r) AS k RETURN DISTINCT k ORDER BY k")
    for r in rows:
        k = r["k"]
        if k not in KNOWN_PROPERTIES:
            findings.append(("WARN", "unknown-edge-property", k))

    # 4. Status concepts not in StatusScheme
    scheme_id = f"{MEMORY}StatusScheme"
    rows = q(
        f"MATCH (c:`{SKOS}Concept`) "
        f"WHERE c.id STARTS WITH '{MEMORY}status-' "
        f"AND NOT (c)-[:`{SKOS}inScheme`]->(:`{SKOS}ConceptScheme` {{id: $sid}}) "
        "RETURN c.id AS id",
        {"sid": scheme_id})
    for r in rows:
        findings.append(("WARN", "orphan-status", r["id"]))

    # 5. Unknown status concepts (not in known set)
    rows = q(
        f"MATCH (c:`{SKOS}Concept`) "
        f"WHERE c.id STARTS WITH '{MEMORY}status-' "
        "RETURN c.id AS id")
    for r in rows:
        if r["id"] not in KNOWN_STATUS_IRIS:
            findings.append(("WARN", "unknown-status", r["id"]))

    # 6. Entities without scope membership
    # Exclude: infrastructure, scopes, and types linked via domain edges (not isPartOf)
    infra_labels = [
        f"{MEMORY}Session", f"{MEMORY}Interaction", f"{MEMORY}GraphVersion",
        f"{SKOS}Concept", f"{SKOS}ConceptScheme",
    ]
    scope_labels = [f"{MEMORY}Workspace", f"{MEMORY}Project", f"{MEMORY}Feature",
                    f"{MEMORY}Component", f"{MEMORY}Focus", f"{MEMORY}Initiative",
                    f"{MEMORY}Epic", f"{MEMORY}Sprint", f"{MEMORY}Milestone",
                    f"{MEMORY}Phase", f"{MEMORY}Stream"]
    domain_linked = [
        f"{MEMORY}Episode",          # → Session via prov:wasGeneratedBy
        f"{MEMORY}ProcedureVersion", # → Procedure via iana:version-history
        f"{MEMORY}Evidence",         # → Argument via memory:grounds
        f"{OA}Annotation",           # → entity via oa:hasTarget
        f"{IBIS}Position",           # → Issue via ibis:responds-to
        f"{IBIS}Argument",           # → Position via ibis:supports/opposes
    ]
    actor_labels = [f"{PROV}Person", f"{PROV}SoftwareAgent",
                    "http://www.w3.org/ns/org#Organization"]
    exclude = infra_labels + scope_labels + domain_linked + actor_labels
    exclude_clause = " AND ".join(f"NOT n:`{l}`" for l in exclude)
    rows = q(
        f"MATCH (n) WHERE {exclude_clause} "
        f"AND NOT (n)-[:`{DCTERMS}isPartOf`]->() "
        "RETURN labels(n) AS labels, count(n) AS cnt")
    for r in rows:
        if r["cnt"] > 0:
            findings.append(("INFO", "unscoped-entities",
                             f"{r['cnt']} {r['labels'][0] if r['labels'] else '?'} nodes without scope"))

    # 7. StatusScheme exists
    rows = q(f"MATCH (s:`{SKOS}ConceptScheme` {{id: $id}}) RETURN s.id AS id",
             {"id": scheme_id})
    if not rows:
        findings.append(("ERROR", "missing-status-scheme", "StatusScheme not found — run bin/setup"))

    # 8. GraphVersion exists
    gv_id = f"{MEMORY}GV-001-v1-to-v2"
    rows = q(f"MATCH (gv:`{MEMORY}GraphVersion` {{id: $id}}) RETURN gv.id AS id",
             {"id": gv_id})
    if not rows:
        findings.append(("ERROR", "missing-graph-version", "GV-001-v1-to-v2 not found — run bin/setup"))

    # 9. ibis:responds-to: must be Position→Issue; no old ibis:response edges
    rows = q(
        f"MATCH ()-[:`{IBIS}response`]->() "
        "RETURN count(*) AS cnt")
    if rows and rows[0]["cnt"] > 0:
        findings.append(("ERROR", "ibis-response-old",
                         f"{rows[0]['cnt']} old ibis:response edges remain (should be ibis:responds-to)"))
    rows = q(
        f"MATCH (i:`{IBIS}Issue`)-[:`{IBIS}responds-to`]->(p:`{IBIS}Position`) "
        "RETURN count(*) AS cnt")
    if rows and rows[0]["cnt"] > 0:
        findings.append(("ERROR", "ibis-responds-to-reversed",
                         f"{rows[0]['cnt']} ibis:responds-to edges go Issue→Position (should be Position→Issue)"))

    # 10. ibis:specializes direction: must be child→parent, not parent→child
    #     Also: Issue hierarchy must not use skos:narrower
    rows = q(
        f"MATCH (p:`{IBIS}Issue`)-[:`{SKOS}narrower`]->(c:`{IBIS}Issue`) "
        "RETURN count(*) AS cnt")
    if rows and rows[0]["cnt"] > 0:
        findings.append(("ERROR", "issue-narrower-not-specializes",
                         f"{rows[0]['cnt']} Issue→Issue edges use skos:narrower (should be ibis:specializes child→parent)"))

    # 11. Session/Interaction IDs must be full IRIs, not bare local names
    rows = q(f"MATCH (n:`{MEMORY}Session`) WHERE n.id STARTS WITH 's-' RETURN count(n) AS c")
    if rows and rows[0]["c"] > 0:
        findings.append(("WARN", "bare-session-id",
                         f"{rows[0]['c']} Session nodes have bare local-name IDs (should be full IRIs)"))
    rows = q(f"MATCH (n:`{MEMORY}Interaction`) WHERE n.id STARTS WITH 'int-' RETURN count(n) AS c")
    if rows and rows[0]["c"] > 0:
        findings.append(("WARN", "bare-interaction-id",
                         f"{rows[0]['c']} Interaction nodes have bare local-name IDs (should be full IRIs)"))

    # 12. General: all entity IDs should be full IRIs (http/https) or vocabulary IRIs
    #     Exceptions: vocabulary-namespace IDs (memory:StatusScheme, memory:status-*, etc.)
    vocab_prefix = MEMORY
    rows = q(
        "MATCH (n) WHERE n.id IS NOT NULL "
        "AND NOT n.id STARTS WITH 'http' "
        "AND NOT n.id STARTS WITH $vp "
        "RETURN n.id AS id, labels(n) AS labels LIMIT 20",
        {"vp": vocab_prefix})
    if rows:
        examples = [r["id"] for r in rows[:5]]
        findings.append(("WARN", "bare-entity-id",
                         f"{len(rows)} entities have non-IRI IDs (examples: {examples})"))

    return findings


def main():
    graph_id = os.environ.get("NEPTUNE_GRAPH_ID")
    if not graph_id:
        print("ERROR: Set NEPTUNE_GRAPH_ID"); sys.exit(1)
    region = os.environ.get("AWS_DEFAULT_REGION", "us-east-1")

    print(f"Validating graph {graph_id}...")
    findings = validate(graph_id, region)

    if not findings:
        print("✓ No issues found")
        return

    errors = [f for f in findings if f[0] == "ERROR"]
    warns  = [f for f in findings if f[0] == "WARN"]
    infos  = [f for f in findings if f[0] == "INFO"]

    for level, category, detail in findings:
        icon = {"ERROR": "✗", "WARN": "⚠", "INFO": "ℹ"}[level]
        print(f"  {icon} [{category}] {detail}")

    print(f"\nSummary: {len(errors)} errors, {len(warns)} warnings, {len(infos)} info")
    if errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
