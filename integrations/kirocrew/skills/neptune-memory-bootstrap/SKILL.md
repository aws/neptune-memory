---
name: neptune-memory-bootstrap
description: "Bootstrap a project into NeptuneMemory with backfill v2 and keep it current. Interview the owner into a project scope, register the GitHub repositories to read (their commits, and their pull requests and issues), hand the initial backfill to the background worker, then set up the daily sync job and the optional weekly report. Use when an owner asks to bootstrap, backfill or sync a project in NeptuneMemory."
triggers: neptune memory, bootstrap a project, backfill, project scope, source registry, daily sync, weekly report, project memory
---

# NeptuneMemory project bootstrap (backfill v2)

One project is one NeptuneMemory **Scope** in a graph shared with every other project.
The scope id is the only thing that separates them, so every read, every count and every
write is scope-filtered or it is wrong.

Start with [sops/backfill-v2/INDEX.md](sops/backfill-v2/INDEX.md). It lists the SOPs, the
commands they run and how answers are recorded:

| SOP | Driver | Outcome |
|---|---|---|
| [sops/backfill-v2/bootstrap-project.sop.md](sops/backfill-v2/bootstrap-project.sop.md) | a person, in a dashboard chat | answers recorded, sources registered, the procedure pinned, the backfill handed to the background worker |
| [sops/backfill-v2/enable-sync.sop.md](sops/backfill-v2/enable-sync.sop.md) | a person, in a dashboard chat, after the bootstrap | the daily sync job, and the weekly report job after the owner's yes |
| [sops/backfill-v2/daily-sync.sop.md](sops/backfill-v2/daily-sync.sop.md) | a person who wants to sync now | the project synced in this chat |
| [sops/backfill-v2/weekly-report.sop.md](sops/backfill-v2/weekly-report.sop.md) | the weekly report job, unattended | one report posted to the owner's channel |

The interview questions are in [resources/interview.json](resources/interview.json); the
actions only a person may take are in [resources/floors.json](resources/floors.json). The
method behind every step is the `neptune-memory-backfill-v2` skill (`BACKFILL-v2.md`).
