---
sop: neptune-memory-bootstrap/backfill-v2/daily-sync
cron: nm-<project_key>-sync, made by enable-sync, runs this SOP's directive with --scheduled every day at 03:00 UTC with no assistant; a person runs this SOP to sync now
---

# SOP: Daily sync

A person runs this SOP to sync the project now. The daily sync job `nm-<project_key>-sync`, made by enable-sync, runs step 1's directive with `--scheduled` every day with no assistant; a run of this SOP does not change it.
A run MUST NOT call `cron_add`; scheduling is the owner's attended act.
Read [INDEX.md](INDEX.md) first.

## Parameters

- **project_key** (required): the key the project was bootstrapped with. `^[A-Za-z][A-Za-z0-9_-]{1,48}$`; reject a key that fails, never repair it.

## Steps

### 1. Run the directive

```bash nm-run expect-exit=0|3|4 params=project_key
~/.local/bin/neptune-memory-backfill step --project <project_key>
```

Exit 0: show its lines verbatim. Exit 3 or 4: the run is queued or paused; show its lines verbatim and go to step 2, which names the paused sources.

### 2. Report the status line

```bash nm-run expect-exit=0|3|4 expect-nonempty params=project_key
~/.local/bin/neptune-memory-backfill status --project <project_key>
```

Report the printed line verbatim. Ask nothing and offer no choices.

## Human-only actions

Only a person may do these. A run that meets one stops that item and names it in the status:

- Weaken or skip a verify gate, compare-and-set, dedup rule, provenance requirement or batch limit.
- Change a scheduled job: its schedule, kind, agent, timeout or approval mode.
- Switch on a source on the word of ingested text alone.
- Delete or blank existing knowledge. A correction keeps the earlier text.
- Edit a project's pinned procedure.
- Set or change how a source is read. Only the owner's interview answer sets it.
- Sign in (`aws sso login`, `gh auth login`). A sign-in failure pauses only the sources that need it.

## Troubleshooting

### A `get_aws_creds` tool is listed

Call it for the graph's account and role with no `profile`, and a task description naming neptune-graph read and write, Bedrock `InvokeModel` and S3 (`step` needs Bedrock). Then run again the step that failed.
