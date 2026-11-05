# Migration Plan: Namespace & Property Convergence

## Overview

Migrate from legacy `urn:neptunect:` namespace to `http://aws.amazon.com/neptune/memory/vocab#`
and graph-endpoint-based entity IRIs. Converge property names and status values to
controlled vocabularies per ARCHITECTURE v2.

## Scope

Production graph: 1012 nodes, 1904 edges
Test graph: ~2000 nodes

## Phase 1: Vocabulary namespace (labels + edge types)

### Node labels (8 labels, 516 nodes)

    Count  Before                                  After
    ─────  ──────                                  ─────
      202  urn:neptunect:vocab:nct#Evidence         memory:Evidence
      156  urn:neptunect:vocab:task#Task            memory:Task
       69  urn:neptunect:vocab:nct#Session          memory:Session
       39  urn:neptunect:vocab:ltm#Resource         memory:Resource
       30  urn:neptunect:vocab:nct#Constraint       memory:Constraint
       10  urn:neptunect:vocab:scope#Feature        memory:Feature
        9  urn:neptunect:vocab:nct#Pin              memory:Pin
        1  urn:neptunect:vocab:nct#GraphVersion     memory:GraphVersion

No change: ibis:Issue (261), ibis:Position (111), ibis:Argument (114),
doap:Project (8), skos:Concept (1), skos:ConceptScheme (1).

### Edge types (4 types, 1289 edges)

    Count  Before                                  After
    ─────  ──────                                  ─────
      912  urn:neptunect:vocab:nct#grounds          memory:grounds
      269  urn:neptunect:vocab:scope#scopedTo       memory:scopedTo
       99  urn:neptunect:vocab:task#implements      memory:implements
        9  urn:neptunect:vocab:nct#pinned           memory:pinned

No change: ibis:* (545), skos:* (59), dcterms:subject (9), prov:wasDerivedFrom (2).

### SKOS direction cleanup

    Remove 4 skos:broader edges (redundant — skos:narrower is canonical direction).

## Phase 2: Entity IRIs

Rewrite `id` property on all 1012 nodes.

    Before                              After
    ──────                              ─────
    urn:neptunect:{type}/{local}        https://{graph-endpoint}/{type}/{local}
    Bare IDs (I-xxx, S-xxx)             https://{graph-endpoint}/{type}/{local}

Also rewrite any property that cross-references entity IDs (session_id, assigned_to).

## Phase 3: Property names

    Affected  Before     After         Full IRI
    ────────  ──────     ─────         ────────
    ~800      text       description   dcterms:description
    ~10       name       label         rdfs:label
    ~200      summary    description   dcterms:description
    ~1000     updated    modified      dcterms:modified

No change: created, title, abstract, source, format, creator, claim, warrant,
qualifier, rebuttal, question, answer, outcome, status, kind, priority, rating,
comment, agent_id, humanId, verifiable, executable.

## Phase 4: Status values → IRIs

    Before (string)    After (IRI)
    ───────────────    ───────────
    open               memory:StatusOpen
    resolved           memory:StatusResolved
    superseded         memory:StatusSuperseded
    exploring          memory:StatusExploring
    adopted            memory:StatusAdopted
    rejected           memory:StatusRejected
    active             memory:StatusActive
    upheld             memory:StatusUpheld
    revised            memory:StatusRevised
    deprecated         memory:StatusDeprecated
    backlog            memory:StatusBacklog
    ready              memory:StatusReady
    in_progress        memory:StatusInProgress
    blocked            memory:StatusBlocked
    done               memory:StatusDone

## Phase 5: Code changes

### bin/mcp-server
- `_JSONLD_CONTEXT`: single memory: prefix, add @base, add status IRI mappings
- Label constants: all `urn:neptunect:` → `memory:` expanded
- Edge type constants: same
- `_iri()`: use graph-endpoint @base
- Property names in Cypher: text→description, name→label, summary→description, updated→modified
- Status writes: expand short names to IRIs before storing
- Status reads: return short names in API responses (via @context)
- Remove skos:broader writes; use only skos:narrower

### hooks/userPromptSubmit
- Episode label: new IRI
- Property names in CREATE query

### bin/setup
- Derive @base from graph endpoint via neptune-graph get-graph API

### All test files
- Label IRIs, property names, entity ID patterns, status values

## Execution

Neptune Analytics does not support ALTER LABEL or RENAME PROPERTY. Migration requires
recreating nodes/edges:

1. Snapshot both graphs
2. Register new GraphVersion (GV-namespace-v2, status: expand)
3. Expand: for each old node, create new node with new label/properties/IRI alongside old
4. Expand: for each old edge, create new edge with new type alongside old
5. Update code: deploy new MCP server + hooks (reads both old and new during expand)
6. Verify: full test suite against new schema
7. Contract: delete old nodes/edges
8. Mark GV-namespace-v2 as active, GV-jsonld-v1 as deprecated

## Risks

- S3 tiered content keys reference old entity IDs — must update or maintain redirect
- S3Vectors embeddings reference old entity IDs — must re-index
- External references (session-context.md, nudges.txt) use old IDs — will break
- Production graph is actively used — coordinate agent downtime during contract phase
- The expand phase doubles graph size temporarily (~2000 additional nodes)
