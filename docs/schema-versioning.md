# Schema Versioning

NeptuneMemory tracks graph schema evolution via **GraphVersion** nodes stored in the graph itself. Each version is an IRI-identified entity with controlled vocabulary status.

## How It Works

### Version Nodes

Each graph contains one or more `nct:GraphVersion` nodes:

```
(:nct:GraphVersion {
  id: "urn:neptunect:graph-version/GV-jsonld-v1",
  label: "JSON-LD core v1",
  description: "IRI-based IDs, JSON-LD _store_jsonld core, 30 MCP tools...",
  status: "urn:neptunect:vocab:nct#VersionActive",
  server_version: "2026.03.28T2259Z",
  created: "2026-03-28T22:59:00Z"
})
```

### Status Lifecycle

| Status | IRI | Meaning |
|---|---|---|
| Active | `nct:VersionActive` | Current schema. Server reads and writes this format. |
| Expand | `nct:VersionExpand` | Migration in progress. New schema added alongside old. Server reads both, writes new. |
| Contract | `nct:VersionContract` | Old schema being removed. Server refuses if this is the only version it supports. |
| EOL | `nct:VersionEOL` | End of life. Kept for audit trail. |

### Compatibility Check

Every write operation checks the graph's active versions against the server's `REQUIRED_GRAPH_VERSION`. The check is cached (60s TTL) to avoid per-query overhead.

- **No versions in graph** → allow (pre-bootstrap)
- **Required version present (Active or Expand)** → allow
- **Required version missing** → raise with actionable error:

```
Graph schema mismatch. Graph has: {versions}.
This server requires: urn:neptunect:graph-version/GV-jsonld-v1
The graph needs migration. See bin/migrations/README.md for instructions:
  python3 bin/migrations/001_v1_to_v2.py migrate --dry-run --source-url <endpoint>
  python3 bin/migrations/001_v1_to_v2.py migrate --i-have-a-backup
```

## Migration Workflow

Migrations are per-graph. Each graph evolves independently based on when its users pull and deploy.

### Expand/Contract Pattern

1. **Write migration script** with `expand()` and `contract()` phases
2. **Expand**: add new schema alongside old (idempotent, `WHERE NOT EXISTS` guards)
3. **Update server**: `REQUIRED_GRAPH_VERSION` points to new version, queries read both old+new, writes use new
4. **Deploy**: users pull, run setup, server checks version
5. **Contract** (after EOL): remove old schema, mark old version EOL

### Commands

```bash
# Check current graph version:
NEPTUNE_GRAPH_ID=g-abc python3 bin/migrations/migrate.py --check

# Bootstrap (first time):
NEPTUNE_GRAPH_ID=g-abc python3 bin/migrations/migrate.py

# Migrate from legacy bare-string versions:
NEPTUNE_GRAPH_ID=g-abc python3 bin/migrations/migrate.py --from-legacy
```

### Testing Migrations

1. Use the test graph (`g-example004`) — its state doesn't matter, can be cleaned
2. Or clone the production graph via Neptune Analytics export/import
3. Run migration against test graph
4. Verify with `--check`
5. Run full test suite against migrated graph
6. Apply to production

## Current Version

**GV-jsonld-v1** — JSON-LD core v1
- IRI-based entity IDs (`urn:neptunect:{type}/{localName}`)
- `_store_jsonld` core with 11 thin wrapper tools + `CreateEntity`
- 30 MCP tools total
- Controlled vocabulary status IRIs
- S3Vectors overflow index
- Provenance via `prov:wasGeneratedBy`
- Hook deployment via `bin/setup`

<!-- trusted-preview test (2026-12-02): throwaway change, never merge -->
