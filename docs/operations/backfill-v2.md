# Backfill v2: on-call runbook for a stuck backfill

Load this runbook only when told to: an owner says their backfill is stuck, a status line sends them to "the person who looks after the backfill", or a platform alarm fires. It is not an assistant skill and no harness loads it on its own. The method is [`BACKFILL-v2.md`](../../BACKFILL-v2.md) and the owner-facing procedures are the SOPs under `integrations/kirocrew/skills/neptune-memory-bootstrap/sops/backfill-v2/`; this page is the on-call path.

Commands below use the launcher `~/.local/bin/neptune-memory-backfill`; from a checkout, `bin/neptune-memory-backfill` is the same program. `<scope_id>` is the project's scope id; the last message of "Enable scheduled sync for a project" shows it, and so does `preflight`.

## Entry points

| Harness | How to look |
|---|---|
| KiroCrew | The NeptuneMemory app page: a project list grouped in progress / needs attention / completed, status, Start, Diagnose, and a Retry (after a confirm step) for each source status says is paused on a step whose fix is `settle --retry`. These run in the app backend (no agent turn, no tool approval). Diagnose restarts the background worker for `no-supervisor`, `supervisor-degraded` and `supervisor-credentials`, and lets the version check decide for `version-skew` |
| kiro-cli, tmux, Claude Code | The commands below, in a shell on the owner's computer |

The background worker (`worker-supervisor`) and the outbox it notifies through are per computer. Run every command on the computer that owns the run; `status --diagnose` says when a source is held by another computer.

## 1. Look

```sh
~/.local/bin/neptune-memory-backfill status --scope <scope_id> --diagnose
```

It writes nothing to the graph. It prints the run line, one cause line per stuck source, a counts line, and for each source it sends to a retry, the retry command. stderr carries `[bf2-diagnose] cause=<cause> task=<task>` per line. Exit 3 when any cause line is printed, 4 when the run is paused on a sign-in, otherwise `status`'s own exit. For the full report:

```sh
~/.local/bin/neptune-memory-backfill status --scope <scope_id> --json
```

`status --list-projects --json` (no `--scope`) lists every backfill project in the graph with its newest run's key and group (`in progress`, `needs attention` with a short reason, `completed`), from two graph reads. Stderr of a plain `status` carries one `[bf2-status] retry-offer {...}` line per source the app may offer a Retry for (`--json`: `retry_offers`).

`status` checks that every item read was saved in full only when a source's work task is done and the run is not settled; otherwise it reports the step's own state, or the recorded result of an ended run, and says so. Add `--coverage` to run that check now (slow on a large source; stderr prints `[bf2-status] <key> <phase> <done> of <total> ..., ETA <time>` while it runs). stderr lists every step of the run first, with its state and outcome.

## 2. Act on the cause

| Cause | What to do |
|---|---|
| `construal-pending`, `construer-truncated`, `never-queued` | Nothing; the requeue sweep or the next run picks it up. Look again after one lease period (10 minutes) and confirm the status moved |
| `no-supervisor`, `supervisor-degraded`, `keepalive-broken`, `version-skew` | KiroCrew: press Diagnose. Elsewhere: `bin/worker-supervisor --ensure-running` on the named computer, then look again |
| `supervisor-credentials` | The owner signs in again to the AWS profile (for example `aws sso login --profile <aws_profile>`), then Diagnose or `--ensure-running` |
| `auth-expired`, `not-permitted`, `reader-missing`, `construer-config` | Hand the printed line to the owner. Sign-ins and access are the owner's; once fixed, the retry below |
| `worker-lost`, `claimed-elsewhere`, `timed-out`, `stalled`, `waiting-on-blocked` | Fix the named cause, then retry the one source (step 3) |
| `history-rewritten` | Needs a watermark reset, which is not built (below). Escalate |
| `torn-node` | No repair exists yet; retry the step named in the line once (step 3), then escalate |
| `needs-migration`, `legacy-run-on-v2-pin` | The project is between the earlier backfill and this one. The owner removes `nm-<key>-daily-sync` in the Schedule view; moving a project is not built (below) |
| `sync-not-armed` | This computer has no enabled `nm-<key>-sync` job (section 5). The owner runs "Enable scheduled sync for a project", or resumes a paused job in the Schedule view |
| `run-outside-window` | The run is older than 7 days; run the step (section 4), which starts a new run |
| `consent-expired` | The owner starts the backfill again from the project (the v2 bootstrap). Nothing to do on the host |

## 3. Retry one source or one step

The owner's retry needs the session file of the shell that runs it (a KiroCrew chat's shell has none: use the page's retry button there).

```sh
~/.local/bin/neptune-memory-backfill status --project <project_key> --retry <adapter>:<root_id>
~/.local/bin/neptune-memory-backfill status --project <project_key> --retry T-<id>
```

A source retry moves only that source's blocked or failed steps of its newest run back to backlog and submits them; it never touches other sources. The operator form of the same write is:

```sh
~/.local/bin/neptune-memory-backfill settle --scope <scope_id> --retry <adapter>:<root_id>
```

## 4. Park, stop or restart a run

Park a run at a credential horizon and go on later from the last item written:

```sh
~/.local/bin/neptune-memory-backfill pause --scope <scope_id> --reason "<why>"
~/.local/bin/neptune-memory-backfill resume --scope <scope_id>
```

`pause` stops nothing that is already reading; stop the background worker and that worker by PID as `pause` prints on stderr ([SOP: Pausing at a credential horizon](../backfill-v2/SOP.md#pausing-at-a-credential-horizon-pause-resume)).

Stop a run that will not finish usefully, so the next `step` starts a fresh one. Always run the dry run first and read what it would stop:

```sh
~/.local/bin/neptune-memory-backfill revoke-run --scope <scope_id> --run <run> --reason "<why, 10 to 500 characters>" --dry-run
~/.local/bin/neptune-memory-backfill revoke-run --scope <scope_id> --run <run> --reason "<why, 10 to 500 characters>"
```

`<run>` is the run key on the first line of `status` (`initial`, `inc-<date>-<n>`). What the run already wrote stays. Then start the next run with the R15 directive:

```sh
~/.local/bin/neptune-memory-backfill step --project <project_key>
```

## 5. The daily sync job

"Enable scheduled sync for a project" makes one KiroCrew command job per project on the computer it runs on, `nm-<key>-sync`: daily at 03:00 UTC plus KiroCrew's spread of up to an hour, `timeout=1800` (`step` can wait up to the server's 600 s decomposition await after its own reads), no assistant (design R43). It runs:

```sh
~/.local/bin/neptune-memory-backfill step --project <project_key> --scheduled
```

`--scheduled` maps the exits that wait for a person to exit 0, each with one owner notice a day per cause in the outbox:

| Terminal exit | Job | Notice |
|---|---|---|
| 3, the worker down (under KiroCrew the step says the backfill is queued) or too old | 0 | `sync-held-no-worker`, `sync-held-worker-app`, `sync-held-worker-old`: the step's own line, which says what to do (`status` names no next step for these) |
| 3, the project paused by its owner (`pause`) | 0 | none: the owner chose it; `last_scheduled_attempt` reason `paused by owner` |
| 3, anything else (no source on, a run paused) | 0 | `sync-held`, which sends the owner to `status` |
| 4, a sign-in failed | 0 | `sync-signin` |
| 2, the go-ahead missing or expired (it expires after 90 days) | 0 | `sync-consent`: give it again with "Bootstrap a project into NeptuneMemory" in the project chat; the job goes on by itself the next day |
| 1, and every other 2 (a project still on the earlier backfill) | unchanged | none |

The job keeps KiroCrew's default pause after five failed runs in a row (no `auto_pause_after_failures`): once the waits above exit 0, a failed run is a real error or a refusal a person must fix, and the pause is the alarm for it. The owner resumes a paused job in the Schedule view. The local status file's `last_scheduled_attempt` keeps the terminal exit, verb `step --scheduled` (in its `started` record too, so a run the timeout ended shows `result: null` with that verb). Only the job writes it; `last_sync_attempt` beside it records the last command that writes one (every verb but `pause`, `resume`, `exec` and `settle --sweep`), so a later `status` replaces that one. The job uses the project scope `step` resolved, from this computer's selection or, without one, from the project's pin in the graph. With no selection file and a graph that cannot be read (a sign-in failed on the pin lookup), no scope is known, so no notice can be filed: the terminal exit (4) stands and the job's failure is the signal. Running "Enable scheduled sync for a project" again updates an existing job's agent and timeout and keeps its schedule, so a time the owner set in the Schedule view survives. To see whether this computer has the job:

```sh
~/.local/bin/neptune-memory-backfill status --project <project_key> --sync-job
```

It prints `sync_job=<id> enabled=<true|false> command=<ok|other>`, `sync_job=none`, or `sync_job=unknown` when KiroCrew's `crons.json` cannot be read or is in a shape this release does not know (then make no job by hand: a second one would run beside the first). `enabled=false` is a paused job (paused by the owner or after five failed runs; read as KiroCrew reads `user_paused` and `auto_paused`): the owner resumes it in the Schedule view. `command=other` is a job that does not run the line above: the owner removes it and runs "Enable scheduled sync for a project" again. The job runs in KiroCrew's `cc` sandbox with the gateway's environment: the AWS profile from the app's `config.json` resolves through its `credential_process` while that process can vend with the sign-in files hidden; when it cannot, the run reads as a sign-in failure (exit 0 and the `sync-signin` notice) and the owner signs in again on the computer.

## Never

- `bin/dispatch-status --clean`: it deletes the dispatch files of live workers and leaves tasks active in the graph with nothing to reap them.
- Raw `GraphQuery` with `SET` on a SourceRegistration, on `dcterms:source`, or on a status record. Registrations change only through `register`.
- `TaskCancel(cascade=True)` from a run's root, or from any done task.
- Deleting run directories, outbox files, or graph entities to "clean up". `backfill-requeue/<graph-key>/<scope-hex>.json` is the one file you may delete (the sweep then decides afresh). `<graph-key>` is the graph id (`NEPTUNE_GRAPH_ID`), with or without `NEPTUNE_ANALYTICS_ENDPOINT_URL` (an older layout used `<host>_<port>` when the endpoint was set; a process with that endpoint moves those files into the graph id's directory the first time it touches the project). The supervisor's own queue (`dispatch/<host>_<port>/`) is not changed.
- `ProcedureRun` by hand, or a new run key "to get unstuck", while the old run still has active steps: that reads every source twice. Stop the old run with `revoke-run` first.
- Restarting the background worker from a chat, or telling an owner to keep an app page open.

## Escalate

To the platform owner (not the project owner) when:

- a Diagnose or `--ensure-running` restart does not bring the worker back;
- `supervisor-degraded` lasts more than 30 minutes with valid credentials;
- the same source shows `worker-lost` on three attempts;
- every project on the graph reports `supervisor-degraded` at once (the graph itself is down);
- `history-rewritten` or `torn-node` (no repair is shipped).

Include the `status --scope <scope_id> --json` output and the `[bf2-diagnose]` stderr lines. Worker logs are under the dispatch root, `worker-logs/<task id>.g<gen>.log`; the backfill log is `~/.local/share/neptune-memory/backfill.jsonl` ([SOP: Files on this computer](../backfill-v2/SOP.md#files-on-this-computer)).

## Where owners hear about it

Every owner notice is written to `~/.local/share/neptune-memory/backfill-notify/<graph-key>/<scope-hex>.jsonl` (one directory per graph; files of the older flat layout are moved there the first time the backfill touches the project on that graph, and a flat file bound to another graph stays where it is). The context hook shows only the notices of the agent's own project: the scope in its run directory's `neptune-memory-state/scope-id` (an agent with no scope there is shown none), or the scope the control center's hook launcher (`neptune-memory hook`) exports for a bound folder as `NEPTUNE_MEMORY_SCOPE_ID`; of its own graph when `NEPTUNE_GRAPH_ID` is set in its environment, else of every graph. A worker's run is told by `NEPTUNE_WORKER_MODE=1` (set by worker-loop for every worker child, passed on by strands-worker, and set by `neptune-memory hook` only on its own worker decision) and is shown none. Each project keeps its own read position (`backfill-hook-cursor/<scope-hex>.json`), so on a host where many agents share one graph an agent never takes another project's notices. The KiroCrew bell shows every project's notices of every graph. KiroCrew pushes it to the bell (channel `neptune-memory.backfill`); kiro-cli and Claude Code show it through the context hook ("Tell the user, word for word: ..."); tmux shows paused and run-end notices in `$NEPTUNE_TMUX_SESSION` and rings its bell. What owners were told about the new backfill is [`docs/owners/backfill-v2-whats-changed.md`](../owners/backfill-v2-whats-changed.md).

## Not built yet

- `reset-watermark` (moving a source's cursor back, the `history-rewritten` fix) and `migrate-project` (moving a tv8 project, and moving it back): both exit 1 "not available".
- Undoing what a run wrote (`revoke-run` only abandons the unfinished steps), repair runs (`step --repair` exits 1), torn-node repair, and the in-session `step` for a computer with no background worker.
- A daily job for a project still on the earlier backfill: it keeps its `nm-<key>-daily-sync` agent job until `migrate-project` moves it.
