# Graph Migration Plan

**Created:** 2026-03-14T1642Z
**Issue:** resolved (one position adopted)
**Related:** SKOS hierarchy unification

## Design Decisions

- **GraphVersion nodes as ETags**: Each schema version is a node in the graph with status `active|expand|contract`. Agents check compatibility on tool calls (cached, short TTL). No overlap with active/expand versions = refuse.
- **Assert skos:narrower only**: Query both directions via UNION. No double-assertion.
- **scopedTo and implements are rdfs:subPropertyOf skos:related**: Query-time expansion until SWI reasoner handles inference.
- **No Goal node type**: A goal is a root task (no skos:narrower parent).
- **Lease-based worksharing**: Scope-level leases (minutes) for migration agents. Concurrent safety via WHERE NOT EXISTS guards, not leases — leases are for efficiency.
- **Expand/contract lifecycle**: No deletion of old data until EOL. Contract phase is separate from expand.
- **Per-graph timelines**: SchemaTransition/GraphVersion nodes are per-graph, not global. EOL dates are calendar-based and updatable.

## Current Graph State (2026-03-14)

964 nodes, 3615 edges. Three schema generations coexist:

### Legacy LPG (pre-RDF migration residue)
- Nodes: 4 `Interaction`, 2 `Session`, 2 `Constraint`, 1 `Evidence`, 1 `Issue`
- Edges: 4 `PART_OF`, 2 `DECLARED_IN`, 1 `FOUND_IN`, 1 `RAISED_IN`, 1 `SUPPORTS`

### Current IRI schema
- 208 `ibis#specializes` edges (issue hierarchy)
- 5 `scope#inWorkspace` edges (scope→workspace)
- 1 `skos:broader` edge (from earlier scope work)
- 125 `scope#scopedTo` edges
- 7 `task#implements` edges

### Prototype residue
- 2 `ConversationSession` nodes (persistence prototype)

## Migrations

### M-001: Legacy LPG cleanup

Migrate ~11 nodes with bare labels to IRI labels, ~9 edges with bare types to IRI types. Small, low risk. Validates the migration framework.

**Expand:**
- For each bare-label node, add the IRI label, copy properties
- For each bare-type edge, create IRI-typed edge between same endpoints
- Guard: `WHERE NOT EXISTS` to prevent duplicates

**Contract:**
- Remove bare-label nodes (after verifying IRI equivalents exist)
- Remove bare-type edges

### M-002: SKOS hierarchy unification

Replace hierarchy edges with skos:narrower.

**Expand:**
- 208 `specializes` → `skos:narrower` (parent→child direction matches narrower semantics)
- 5 `inWorkspace` → `skos:narrower`
- Handle existing `skos:broader` edge (verify correctness, remove if redundant)
- Guard: `WHERE NOT EXISTS` on each

**Contract:**
- Remove `specializes` edges
- Remove `inWorkspace` edges

**MCP server changes (deploy with expand):**
- Queries: UNION across old and new edge types
- Writes: use `skos:narrower` only
- Add `skos:narrower` to SUPPORTED_GRAPH_VERSIONS

### M-003: ConversationSession cleanup

- 2 nodes from persistence prototype
- Decision: remove (prototype data, not production)

## Test Infrastructure

### Test graph setup

```bash
# Export live graph
python3 bin/neptune-export --endpoint http://localhost:9100 --output snapshots/pre-migration.json

# Start test NA container on port 9200
docker run -d --name ibis-neptune-test -p 9200:8182 \
  public.ecr.aws/neptune/neptune-analytics:latest

# Load snapshot into test graph
python3 bin/neptune-import --endpoint http://localhost:9200 --input snapshots/pre-migration.json
```

Migration scripts accept `--endpoint` to target either graph.

### Verification checks

Run after each expand and contract phase:

1. **Edge type census**: count of each edge type, compare against expected
2. **No duplicates**: for each migrated edge type, verify no (src, type, dst) appears more than once
3. **No orphans**: no nodes with zero edges (that had edges before)
4. **Referential integrity**: every edge endpoint exists
5. **Total counts**: nodes and edges match expectations (expand increases edges, contract decreases)
6. **Idempotency**: run expand twice, verify counts unchanged

### Single-agent validation

```
1. Load snapshot into test graph
2. Run dry_run() — review counts
3. Run expand() — verify new + old coexist
4. Run expand() again — verify idempotent (counts unchanged, no duplicates)
5. Run verify_expand()
6. Run contract()
7. Run verify_contract()
8. Full census
```

### Concurrent-agent validation

Test that two agents racing on the same migration produce correct results:

```
1. Load fresh snapshot into test graph
2. Launch two migration processes simultaneously against same graph:
   - Agent A: expand() on scope S-ibis
   - Agent B: expand() on scope S-ibis (same scope — worst case race)
3. Verify:
   a. No duplicate edges created
   b. All expected edges exist
   c. Edge counts match single-agent run
   d. No partial/corrupt state
4. Repeat with agents targeting different scopes (S-ibis vs S-onto)
   — verify no interference
5. Repeat expand() after both complete — verify idempotent
```

Concurrent test script launches two Python processes with multiprocessing, both calling expand() against the test graph. Collects results and runs verification.

## Migration Script Structure

```
bin/migrations/
  framework.py          # Shared: graph connection, verification, lease management
  M-001-lpg-cleanup.py
  M-002-skos-hierarchy.py
  M-003-session-cleanup.py
```

Each script implements:

```python
MIGRATION_ID = "M-001"
SUMMARY = "Migrate bare LPG labels/edges to IRI equivalents"
REQUIRES = []  # GraphVersion IDs that must be active/expand

def dry_run(graph) -> dict:
    """Report what would change. No writes. Returns counts."""

def expand(graph, scope_id=None) -> dict:
    """Create new data alongside old. Idempotent.
    scope_id: optional, for lease-based partitioning.
    All writes use WHERE NOT EXISTS guards."""

def verify_expand(graph) -> dict:
    """Confirm new data exists, old data still present. Returns pass/fail."""

def contract(graph) -> dict:
    """Remove old data. Only run after EOL."""

def verify_contract(graph) -> dict:
    """Confirm old data gone, new data intact, no orphans."""
```

## GraphVersion Bootstrapping

Before any migration, seed the graph with current-state versions:

```cypher
CREATE (:GraphVersion {id: 'GV-lpg-v0', summary: 'Legacy bare LPG labels/edges', status: 'active'})
CREATE (:GraphVersion {id: 'GV-hierarchy-v1', summary: 'specializes/inWorkspace/parentTask edges', status: 'active'})
CREATE (:GraphVersion {id: 'GV-ibis-rdf-v1', summary: 'IRI-based IBIS/scope/task labels and edges', status: 'active'})
```

MCP server declares:
```python
SUPPORTED_GRAPH_VERSIONS = {"GV-lpg-v0", "GV-ibis-rdf-v1", "GV-hierarchy-v1"}
```

## ETag Cache in MCP Server

```python
_gv_cache = None
_gv_cache_ts = 0
GV_CACHE_TTL = 60  # seconds

def _check_graph_versions():
    """Check agent compatibility with graph. Cached with TTL."""
    global _gv_cache, _gv_cache_ts
    now = time.time()
    if _gv_cache is not None and (now - _gv_cache_ts) < GV_CACHE_TTL:
        return _gv_cache
    versions = {r['id'] for r in _query("MATCH (gv:GraphVersion) WHERE gv.status IN ['active','expand'] RETURN gv.id AS id")}
    _gv_cache = versions
    _gv_cache_ts = now
    overlap = SUPPORTED_GRAPH_VERSIONS & versions
    if not overlap and versions:
        raise Exception(f"Incompatible graph: has {versions}, server supports {SUPPORTED_GRAPH_VERSIONS}. Restart with updated MCP server.")
    return versions
```

Called at start of each tool function. Raises on incompatibility, otherwise returns silently.

## Workflow: Deploying a Migration

```
1. Write migration script, test against test graph:
   a. Single-agent: dry_run, expand, verify, expand again (idempotent), contract, verify
   b. Concurrent: two agents racing expand on same scope, verify no duplicates
2. Update MCP server:
   a. Add new GraphVersion ID to SUPPORTED_GRAPH_VERSIONS
   b. Update queries to UNION old + new edge types
   c. Update writes to use new schema
   d. Bump SERVER_VERSION
3. Bootstrap GraphVersion nodes in live graph (if not already present)
4. Run expand() against live graph
5. Add new GraphVersion node (status: active), move old to expand status
6. Set eol_date on old GraphVersion
7. Agents restart at their convenience — they read both, write new
8. After EOL:
   a. Move old GraphVersion to contract status (agents refused)
   b. Run contract() against live graph
   c. Verify contract
   d. Delete old GraphVersion node
```

## Implementation Order

1. `bin/migrations/framework.py` — graph connection, verification helpers, lease management
2. GraphVersion bootstrapping (seed live graph)
3. ETag cache check in MCP server
4. M-001 (LPG cleanup) — validates framework
5. Test M-001: single-agent + concurrent
6. Deploy M-001 to live graph
7. M-002 (SKOS hierarchy) — the main migration
8. Test M-002: single-agent + concurrent
9. Deploy M-002 to live graph
10. Update MCP server queries for SKOS
11. M-003 (ConversationSession cleanup)
