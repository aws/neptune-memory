# Migrations

## ⚠ Before You Start

1. **Stop all agents and writers.** Migration is NOT online-safe. The
   graph must be idle during migration — no concurrent reads or writes.

2. **Back up your graph.** The dry-run export doubles as your backup.
   If you haven't done a dry-run yet, export now:
   - Query-based: `NEPTUNE_GRAPH_ID=g-xxx python3 graph_snapshot.py export -o snapshots/prod-backup.json`
   - AWS managed snapshots:
     [Neptune Analytics snapshots](https://docs.aws.amazon.com/neptune-analytics/latest/userguide/snapshots.html)

3. **Run a dry-run first.** The dry-run exports your production data
   into a scratch graph, runs the full migration, and validates the
   result — without touching production.

## Files

| File | Purpose |
|---|---|
| `001_v1_to_v2.py` | Migration script: v1 → v2 (IRI keys, open-world types, scope hierarchy) |
| `001_v1_to_v2_validate.py` | Post-migration validator (closed-world check against known IA vocabulary) |
| `framework.py` | Shared utilities: graph connection, GraphVersion management, verification helpers |
| `graph_snapshot.py` | Export/import graph data via openCypher (backups and dry-run copies) |

## Snapshots

A snapshot is a JSON file produced by `graph_snapshot.py export`. It
contains all nodes (labels + properties) and all edges (type +
properties) from a Neptune Analytics graph. Snapshots are used for:

- **Backup** before migration (restore with `graph_snapshot.py import --clear`)
- **Dry-run input** (avoid re-exporting from production on each dry-run attempt)

Snapshots do NOT include vector embeddings (derived data — regenerated
by the server on next write).

```bash
# Export
python3 graph_snapshot.py export -o snapshots/pre-v2.json

# Import (into a different graph, such as a scratch graph)
NEPTUNE_ANALYTICS_ENDPOINT_URL=https://<scratch-graph-id>.<region>.neptune-graph.amazonaws.com \
python3 graph_snapshot.py import --clear -i snapshots/pre-v2.json
```

## Dry-Run (Run This First)

A dry-run exports production data, imports it into a scratch graph, runs
the full migration, and validates the result — without touching
production. The exported snapshot also serves as your production backup.

The scratch graph is a separate Neptune Analytics graph you create for the
dry-run (vector search dimension 1024, as for your production graph; see
`docs/getting-a-graph.md`) and delete afterwards. The dry-run clears it
before importing, so never point it at a graph that holds data you need.
Below, `<scratch-endpoint>` is its endpoint,
`https://<scratch-graph-id>.<region>.neptune-graph.amazonaws.com`.

### Automated dry-run

```bash
NEPTUNE_ANALYTICS_ENDPOINT_URL=<scratch-endpoint> \
NEPTUNE_GRAPH_ID=<scratch-graph-id> \
python3 001_v1_to_v2.py migrate --dry-run \
  --source-url https://g-xxx.us-east-1.neptune-graph.amazonaws.com \
  --confirm-clear
```

Or with an existing snapshot (skips the export step):

```bash
NEPTUNE_ANALYTICS_ENDPOINT_URL=<scratch-endpoint> \
NEPTUNE_GRAPH_ID=<scratch-graph-id> \
python3 001_v1_to_v2.py migrate --dry-run \
  --snapshot snapshots/pre-v2.json \
  --confirm-clear
```

### Manual dry-run (step by step)

If you prefer to run each step yourself:

```bash
# 1. Export from production (this IS your backup)
NEPTUNE_GRAPH_ID=g-xxx AWS_DEFAULT_REGION=us-east-1 \
python3 graph_snapshot.py export -o snapshots/prod-backup.json

# 2. Import into the scratch graph and verify counts match
NEPTUNE_ANALYTICS_ENDPOINT_URL=<scratch-endpoint> \
NEPTUNE_GRAPH_ID=<scratch-graph-id> AWS_DEFAULT_REGION=us-east-1 \
python3 graph_snapshot.py import --clear -i snapshots/prod-backup.json
# Output shows "Verification: nodes N/N, edges M/M" — both must match

# 3. Run migration
NEPTUNE_ANALYTICS_ENDPOINT_URL=<scratch-endpoint> \
NEPTUNE_GRAPH_ID=<scratch-graph-id> AWS_DEFAULT_REGION=us-east-1 \
python3 001_v1_to_v2.py migrate --force --i-have-a-backup

# 4. Validate
NEPTUNE_ANALYTICS_ENDPOINT_URL=<scratch-endpoint> \
NEPTUNE_GRAPH_ID=<scratch-graph-id> AWS_DEFAULT_REGION=us-east-1 \
python3 001_v1_to_v2_validate.py
```

The dry-run:
1. Exports a snapshot from `--source-url` (or uses `--snapshot`)
2. Clears the target and imports the snapshot
3. Runs pre-migration validation (errors expected — that's why we're migrating)
4. Runs all migration phases
5. Runs post-migration validation
6. Prints summary

Safety guards:
- Refuses if `--source-url` equals the target endpoint
- Requires `--confirm-clear` if the target has existing data (safe to
  always include — no-ops on empty graphs)

## Running Against Production

### Prerequisites

- [ ] Graph is idle (no agents, no writers)
- [ ] Backup exists (AWS snapshot or `graph_snapshot.py export`)
- [ ] Dry-run passed successfully
- [ ] AWS credentials are valid and won't expire during migration

### Command

```bash
NEPTUNE_ANALYTICS_ENDPOINT_URL=https://g-xxx.us-east-1.neptune-graph.amazonaws.com \
NEPTUNE_GRAPH_ID=g-xxx \
python3 001_v1_to_v2.py migrate --i-have-a-backup
```

The `--i-have-a-backup` flag is required. It confirms you have a backup.

### Resume After Failure

If the migration fails mid-way, it saves state to `.migration-state.json`
and prints the exact command to resume:

```bash
python3 001_v1_to_v2.py migrate --i-have-a-backup --resume
```

The resume checks that the target URL and mode haven't changed since the
failure. If the state file is stale or you want to start over:

```bash
python3 001_v1_to_v2.py migrate --i-have-a-backup --reset-state
```

### What Success Looks Like

```
============================================================
  MIGRATION COMPLETE — all 27 phases passed
============================================================

============================================================
  POST-MIGRATION VALIDATION
============================================================

Validating graph g-xxx...
  ✓ No issues found
```

## Rollback

1. Stop all agents
2. Restore from backup:
   - AWS: restore from the Neptune Analytics snapshot
   - Query-based: `python3 graph_snapshot.py import --clear -i snapshots/pre-v2.json`
     against the graph to restore
3. Restart agents — the restored graph has the old GraphVersion, so
   v1-compatible agents will work normally. V2 agents will refuse to
   start (correct — the graph is back to v1).

## Advanced Flags

| Flag | Purpose |
|---|---|
| `--force` | Skip the GraphVersion pre-check (re-run migration on an already-migrated graph). Does NOT skip `--i-have-a-backup`. |
| `--force-resume` | Resume despite stale `.migration-state.json` (target URL or mode changed). Use with `--resume`. |
| `--reset-state` | Delete `.migration-state.json` and start the migration from the beginning. |

## What This Migration Does

The v1→v2 migration converts the graph from bare property keys to full
IRI keys, making the data interoperable with SPARQL, federation, and
graph merges. It also:

- Flips `ibis:response` edges to `ibis:responds-to` (correct direction)
- Converts Issue `skos:narrower` to `ibis:specializes` (child→parent)
- Promotes string actor properties to Person/Agent nodes with edges
- Promotes string subtype properties to vertex labels
- Bootstraps `rdfs:subClassOf` hierarchy (scopes, evidence, resource types)
- Relabels `doap:Project` → `memory:Project`
- Creates `GV-001-v1-to-v2`, supersedes `GV-memory-v2`

All 27 phases are idempotent (MERGE-based, deterministic IDs). Each
mutating phase has a corresponding verify phase that checks the result.

Use `python3 001_v1_to_v2.py list-phases` to see the full phase list.
Use `python3 001_v1_to_v2.py phase <name>` for manual single-phase
execution (debugging only).

## Known Limitations

- **Not online-safe.** No write fencing — the graph must be idle.
- **Single operator.** No concurrent migration support.
- **Vector embeddings not preserved in snapshots.** Re-embed after restore.

## Writing New Migrations

- File naming: `NNN_description.py` (e.g., `002_add_provenance.py`)
- Validator: `NNN_description_validate.py`
- GraphVersion: `GV-NNN-description` (matches file prefix)
- CN-009: migration scripts MUST NOT import from `neptune_memory/` — self-contained
  with inline constants and stdlib-only imports (plus `framework.py`)
- Each phase must be idempotent (MERGE-based, deterministic IDs)
- Each mutating phase must have a corresponding verify phase
- Verify phases must return `{"pass": True/False, ...}`
