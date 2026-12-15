# NeptuneMemory — Telemetry Skill

How to answer operational questions from NeptuneMemory telemetry:
- Is a run stalled, or just slow?
- Why is a tool slow?
- What fills the context window?
- What failed?
- Is the worker fleet alive and healthy?
- How much time, tokens or credits did agent turns use?
- Is telemetry flowing?

The questions below are ordered by how often they come up.

## Data sources

All paths are under `~/.local/share/neptune-memory/`.

| Source | Path | What it holds |
|---|---|---|
| Telemetry (EMF JSONL) | `telemetry/{graph}/{user}/{host}/{UTC-date}/{bucket}/{session}.jsonl` | One line per server tool call, per supervisor window (about a minute), per worker start/end and per hook event |
| Supervisor log | `supervisor.jsonl` | Dispatch events per task: `launch`, `evict_blocked`, `evict_unclaimable`, `drop_stale_gen`, `drop_future_terminal`, `dep_poll_error`, `evict_consumed` (a file for a generation Claim already consumed), `migrate_bare` (a legacy bare file renamed to `.g<n>`), `relaunch`, `reconcile_done` (`evict_soft` only in records before 2.42.1) |
| Worker metrics | `worker-metrics.jsonl` | Per-attempt lifecycle: `attempt_start`, `attempt_complete`, `attempt_incomplete`, `attempt_crash`, `attempts_exhausted`, `capture_failures` |
| Audit log | `audit/{graph}/{user}/{host}/{date}/{cwd}_{session}.jsonl` (`.jsonl.gz` once rotated) | Arguments and results of **mutating** tools (TaskCreate, Submit, TaskUpdate, and the other mutating tools) |

- **Content and arguments:** telemetry records no content: no query text or task bodies. For a tool's arguments, such as the `depends_on` a TaskCreate passed, use the audit log.
- **Hook records are JSONL-only** (2.41.10): nothing from a hook process goes to stderr, because kiro-cli injects hook stderr into the model context. Missing hook records mean a JSONL or upload problem.
- **Graph scope:** the supervisor and worker logs aren't split by graph. Supervisor events carry `partition`.
- **CloudWatch:** upload (`bin/telemetry-install`) is optional. The graph is shared, so CloudWatch holds other users' data too. The local files hold only yours. Logs Insights queries need `logs:StartQuery` on `/neptune-memory/*` plus `logs:GetQueryResults` and `logs:StopQuery` (bin/setup prints the policy).
- **Version:** this skill describes records from server 2.38.0 on (`service.version`). Older records use per-tick SupervisorTick fields and only `success`/`error` Status.

## Query setup

```bash
G=${NEPTUNE_GRAPH_ID:?}; NM=~/.local/share/neptune-memory; T=$NM/telemetry/$G
tel() { find "$T" -name '*.jsonl' "$@" -print0 | xargs -0 cat | jq -cR 'fromjson? // empty'; }
#   tel -path "*/$(date -u +%F)/*"    today (dates are UTC)
#   tel -mmin -60                     files written in the last hour
tel | jq -c 'select(.Component=="server")' > /tmp/nm-server.jsonl
tel | jq -c 'select(.Component=="supervisor" or .Component=="worker")' > /tmp/nm-sw.jsonl
```

Files are read in arbitrary order. Always `sort` by timestamp. `fromjson?` skips a line still being written.

## Record schema

**Dimensions:**
- `Component`: `server`, `supervisor`, `worker` or `hooks`.
- `Tool`: an MCP tool name or a lifecycle event name.
- `Status`:
  - `success`
  - `error`
  - `not_ready`: Claim found the task's dependencies unfinished.
  - `timeout`: a TaskAwait or Submit wait ran out of time.
- `ErrorCategory`: `none` unless Status is `error`. Otherwise one of `validation_error`, `graph_error`, `timeout_error`, `auth_error`, `conflict_error` or `other`.

**Metrics:** `Duration` (ms) and `Count`. `_aws.Timestamp` is the end of the event.

**Server tool calls** carry:
- `session_id`, `task_id` (task tools), `response_size` (bytes; about 4 per token), `result_count` (GraphSearch), `entity_type`, `server_version`, `caller_file` / `caller_func` / `caller_line`.
- `outcome`: Claim's `already_claimed` / `deps_unsatisfied`.
- `error_type`: for an error the tool returned, its error code (such as `task_not_backlog`) or `structured_error` when it has none; for an exception the tool raised, the exception class name. `error_message` holds the first line, at most 256 characters.
- Sub-durations, present only when non-zero, so use `// 0`: `neptune_ms`, `neptune_count`, `bedrock_ms`, `bedrock_input_tokens`, `bedrock_output_tokens`, `s3_ms` (S3 and S3 Vectors), `index_ms` (episode-daemon searches only).
- Bedrock tokens per purpose, present only when the tool call made that kind of call: `bedrock_{embed,summary,pdf}_model`, `_input_tokens` and `_output_tokens` (embeddings report input tokens only). The `bedrock_input_tokens` / `bedrock_output_tokens` totals sum all purposes; price each purpose with its own model. `bedrock_{purpose}_model` is `mixed` when one tool call used two models for the same purpose: its counts are still summed but cannot be priced by one model.

**SupervisorTick:** one record per supervisor per window of at least 60 s, emitted even when idle. A window closes when the first tick after the 60 s mark finishes, so a healthy supervisor writes a little under 60 per hour. Fields:
- `ticks`, `tick_errors`, `partition`, `max_workers`.
- `queue_depth_max` / `_last`, `active_workers_max` / `_last`, `oldest_pending_age_s_max`.
- Slowest-tick values: `Duration`, `reconcile_ms_max`, `reap_ms_max`, `dispatch_ms_max`, `scan_ms_max` (listing and stat of `pending/`; grows with queue size and is the file-system cost, high on EFS), `dep_poll_ms_max` (the batched dependency read, on ticks it ran).
- Waiting-queue gauges (window maximum, 2.42.1+): `waiting_max`, files kept because the task's dependencies aren't final yet; `future_gen_max`, files for a generation whose Submit hasn't bumped yet (or died before the bump).
- Per-window sums: `tasks_checked_sum`, `tasks_claimed_sum`, `ready` (polled ready and sent to Claim), `dep_polls` (batched dependency reads), `evicted_blocked`, `evicted_unclaimable`, `stale_unlinked`, `dropped_stale_gen` (an older dispatch generation's file), `deferred_old_worker` (a Claim held back while a previous worker of the task still has a pid file), `dead_pid_cleared` (a dead worker's pid with no active entry removed), `evicted_consumed` (Claim returned `gen_consumed`: the generation already ran; nonzero means a stale Submit or a supervisor crash was caught, or that a pre-2.39.11 server's bare-file ask for an already-run generation was dropped; check `migrate_bare` events for the same task), `migrated_bare` (legacy bare files renamed), `throttle_ms` (launch-throttle sleep, part of `dispatch_ms`), `capacity_stop` (ticks that stopped at `max_workers` with files left: saturation), `launch_cap_stop` (ticks that stopped at the 15-launch cap).
- `Status=error` means every tick in the window failed.

**Worker:**
- `WorkerStart` carries `task_id`.
- `WorkerEnd` carries `task_id` and `outcome`. Its `Duration` is the worker's lifetime. `outcome` is the task's final status (`done`, `failed`, `blocked`, `superseded`, ...) or one of `shutdown`, `already_terminal`, `killed`, `crashed`, `finished`.
- `WorkerLaunched` and `WorkerReaped` come from the supervisor and carry `task_id`.
- `TaskAttempt` (supervisor; USI T-PROV-07) is one record per dispatch attempt, including claim aborts: `task_id`, `attempt_kind` (`anonymous` | `named`), `attempt_outcome` (`launched`, `launch_failed`, `agent_busy`, `no_slot`, `lock_lost`, `trust_refused`) and, for anonymous runs, `run_session_id`. `Status=error` only for `launch_failed`, `lock_lost` and `trust_refused`; `agent_busy` and `no_slot` are backpressure (`success`). A `launch_failed` with no later `launched` for the same task means it is still pending (for example a crash-recovery relaunch whose session link failed; the next tick retries). `trust_refused` (named dispatch exit 7: kiro-cli workspace trust refused, or kiro at its trust dialog) is final: the task is already `failed` with the first `Error:` line as its outcome, and it is not retried.

**Session identity:**
- `SessionContractViolation` (`Status=error`, `component` = `server` | `hooks` | ...) means a process found no valid `{cwd}/neptune-memory-state/session-id` (8 or 12 hex). `run_dir` names the directory. The process created no session; fix the launcher (run `bin/setup`).
- `session_id` on every record is the process's state-file session; `unknown` for non-agent processes (supervisor, worker-loop) and for a process with no session file.

**Hooks:**
- `ToolActionCaptured` carries `tool_name` and `hook_event`. Its `Duration` runs from hook entry.
- `HookExecution` comes from userPromptSubmit and stop, and carries `hook_name`.
- userPromptSubmit injection volume (2.43.0), present only on turns that inject. These fields are counts and sizes:
  - `inject_items`: our own injected items (distinct ids) plus room posts. `inject_bytes`: size of the whole steering block (context cost).
  - Per source: `inj_rules` (prompt-matched steering), `output_steering_injected` (output-matched), `inj_constraints`, `inj_mca` (reflections, also counted in `inj_rules`/`output_steering_injected`), `room_feed_posts`.
  - `inj_repeat`: non-constraint ids (rules, reflections) already injected earlier in the same session; rules re-fire after their cooldown, so some repeats are by design. Constraints are excluded: they are refreshed on purpose every cooldown and on change (`inj_constraints` shows how often). With no session id the field is absent and `inj_repeat_session=unknown`.
  - `steering_count` is a line count (headers and room-post lines included). Use `inject_items` for item counts.
  - `inject_record=error: <class>`: the bookkeeping after the block failed (the turn still ran).
- `injected` / `injected_src` (2.43.0): the injected items as full IRIs (at most 50) and each one's source (`rule`, `output_rule`, `constraint`, `mca`). Properties, never dimensions. Absent when the hook has no graph endpoint.
- SteeringFeedback server records carry `steering_signal` and `steering_target` (the rated entity's full IRI, as a property, never a dimension). Join a rating to the turn that injected it on `session_id`, `steering_target` ∈ `injected`, and the window between that turn's userPromptSubmit and the next.
- `EpisodeCreated` and `S3Tiered`.
- `TurnUsage` (stop hook): one record per captured turn, written before the episode's graph copy, so a turn whose episode is not stored is still recorded. It has `episode_id` (absent when no episode id could be made, for example graph mode with the graph unreachable), `scope_id` and `engine` (`claude-code`, `kiro-v3`, `strands`, `kiro-v2`), plus `task_id` (bare `T-…`) on worker turns. `Duration` is the turn's duration (prompt submitted to Stop), also in `turn_duration_ms`; `Duration` is 0 when the turn's start is not known. When the harness records them: `model` (raw, as the harness names it), and the provider-reported `input_tokens`, `output_tokens`, `cached_input_tokens`, `cache_creation_input_tokens`: for Claude Code from its transcript (`usage_source=claude-code-transcript`; `usage_partial=true` when the turn's start was beyond 8 MiB of the transcript or the turn ran a subagent). Claude Code subagent (Task/Agent tool) tokens are not measured: a turn that ran one has `subagents_unmeasured=true`, and its counts are the main loop's only, for the Strands worker from the agent's metrics (`usage_source=strands-agent-metrics`). The token counts are the turn's totals over every model, and `model` is the model with the most tokens. Per model, most tokens first, in flat slots: `model_1`..`model_3` with `model_<n>_input_tokens`, `_output_tokens`, `_cached_input_tokens` and `_cache_creation_input_tokens`, plus `model_count`; `model_slots_partial=true` when the turn used more than three models (the totals still count them all). Price a turn by its slots, each with its own model. kiro-cli V3 adds `kiro_turn_id`. kiro records no token counts. `kiro-v2` turns have `engine` and duration only: no `model`, tokens or credits are read for them. Counts and ids only, never prompt or response text.
- `TurnCredits` (stop hook, kiro-cli V3): `kiro_turn_id`, `credits`, `scope_id` (the scope at the Stop that wrote it; that is the credited turn's scope too unless the agent's scope changed between the two turns), `usage_source=kiro-session-log`. kiro writes a turn's credits after its Stop hooks run, so a Stop usually reports the previous turn's: join to `TurnUsage` on `kiro_turn_id` and keep one record per `kiro_turn_id`. The last turn of a session gets its credits only if kiro had written them by its Stop. No record for accounts kiro does not bill in credits.
- `MCACriticRun` (prompt hook, once per finished critic task): `task_id`, `procedure`, `critic` (the critics enabled for that run, comma-separated), `verdict` (`fire` / `nothing` / `error`; `Status=error` only for `error`), `Duration` = submission to outcome read. Structure only, never outcome text.
- `EpisodeScopeLink` and `EpisodeSessionLink`, from `bin/neptune-memory-capture`, error only: the Episode was stored but its scope or session link was not written (the turn's ToolActions are still written). `error_type` is the exception class name.

**Wait-type durations:** TaskAwait, ProcedureRun, Submit with `await_completion`, TaskCancel, WorkerEnd and MCACriticRun (submission to outcome read) measure waiting or lifetime, not work. Keep them out of latency rankings.

## Diagnose a stalled or slow run

1. **Is the supervisor alive?**
   ```bash
   tel -mmin -5 | jq -r 'select(.Tool=="SupervisorTick")|[(._aws.Timestamp/1000|todate),.partition,.queue_depth_last,.active_workers_last,.waiting_max,.Status]|@tsv' | sort
   ```
   No record for more than two minutes means the supervisor is down or stuck in a tick. Check `fuser $NM/dispatch/$G/supervisor.lock`.
2. **Is a waiter timing out repeatedly?** Several `timeout` records in a row for the same `task_id` mean a stall. A single long wait means the task is slow.
   ```bash
   jq -r 'select(.Tool=="TaskAwait")|[(._aws.Timestamp/1000|todate),.session_id,.task_id,.Status,.Duration]|@tsv' /tmp/nm-server.jsonl | sort | tail -20
   ```
3. **Which tasks can't run?** Look for Claims that came back `not_ready`, and what the supervisor did with those tasks. A task that stays in `waiting_max` with no `launch` is waiting on dependencies that never finished. `evict_blocked` means a dependency failed. A rising `future_gen_max` means Submits died before their bump.
   ```bash
   jq -r 'select(.Tool=="Claim" and .Status=="not_ready")|[(._aws.Timestamp/1000|todate),.task_id]|@tsv' /tmp/nm-server.jsonl | sort | tail
   jq -r --arg t T-xxxxxxxx --arg g "$G" 'select(.task_id==$t and .partition==$g)|[.ts,.event]|@tsv' $NM/supervisor.jsonl
   ```
4. **What dependencies were created?** Read them from the audit log. If a task creates children that depend on the task itself and then waits for them, the run is deadlocked.
   ```bash
   DAY=$(date -u +%F)
   find $NM/audit/$G -path "*/$DAY/*" -name '*.jsonl*' -print0 | xargs -0 zcat -f \
    | jq -c 'select(.op=="TaskCreate")|{ts,id:(.res.id//""|split("/")[-1]),title:(.req.title//"")[0:45],deps:[(.req.depends_on//[])[]|split("/")[-1]]}'
   ```
5. **Worker lifecycle for the task:**
   ```bash
   jq -r --arg t T-xxxxxxxx 'select(.task_id==$t)|[.ts,.event,(.status//"")]|@tsv' $NM/worker-metrics.jsonl
   ```
6. **If the run is slow rather than stalled,** use the latency and context queries below, filtered to the run's `session_id` or `task_id`.

## What failed?

`SubmitAfterBumpFailure` (server, `Status=error`) marks a Submit step that failed after `dispatch_gen` was bumped; `step` names it (`dispatch_record`, or `enqueue` on the legacy path).

```bash
jq -r 'select(.Status=="error")|[.Tool,.ErrorCategory,.error_type]|@tsv' /tmp/nm-server.jsonl | sort | uniq -c | sort -rn | head
```
- `error_type=ValidationException` is only the exception class name, and both Neptune and Bedrock raise it. Read `error_message` to tell them apart: a Neptune message means bad Cypher or parameters; `Malformed input request` from InvokeModel is a Bedrock embedding-input failure (for example an empty query reaching the embedder). A query refused by the destructive-mutation guard (`BLOCKED: …`) is `structured_error`.
- `Status=not_ready` and `Status=timeout` aren't errors. Count them separately.

## Why is a tool slow?

```bash
jq -r 'select(.Tool|IN("TaskAwait","ProcedureRun","TaskCancel","Submit")|not)|[.Tool,.Duration,(.neptune_ms//0),(.neptune_count//0),(.bedrock_ms//0),(.s3_ms//0)]|@tsv' /tmp/nm-server.jsonl \
 | awk -F'\t' '{c[$1]++;d[$1]+=$2;n[$1]+=$3;q[$1]+=$4;b[$1]+=$5;s[$1]+=$6} END{for(t in c)printf "%-20s n=%-6d avg=%-6.0f neptune=%-6.0f queries=%-4.0f bedrock=%-6.0f s3=%.0f\n",t,c[t],d[t]/c[t],n[t]/c[t],q[t]/c[t],b[t]/c[t],s[t]/c[t]}' | sort -t= -k3 -rn | head
```
- Submit is excluded because with `await_completion` it waits; rank it separately if needed.
- Whatever time isn't accounted for by neptune, bedrock or s3 is spent in Python or waiting on locks.
- A high `queries` count points to an N+1 query pattern.

## What fills context?

```bash
jq -r 'select(.response_size)|"\(.Tool)\t\(.response_size)"' /tmp/nm-server.jsonl \
 | awk -F'\t' '{s[$1]+=$2;c[$1]++;if($2>m[$1])m[$1]=$2} END{for(t in s)printf "%-18s calls=%-6d avg=%-7.0f max=%-8d total=%d\n",t,c[t],s[t]/c[t],m[t],s[t]}' | sort -t= -k5 -rn | head
```
- Repeated calls cost more than a few huge ones. TaskGet polling and Claim, which returns the whole task body, are the usual leaders.
- Use `TaskGet(mode="status")` when polling.
- Filter by your own `session_id` to see your own cost.

## Which session is costly?

```bash
jq -r '[.session_id,.Duration,(.response_size//0)]|@tsv' /tmp/nm-server.jsonl \
 | awk -F'\t' '{c[$1]++;d[$1]+=$2;r[$1]+=$3} END{for(k in c)printf "%s\tcalls=%d\tms=%d\tbytes=%d\n",k,c[k],d[k],r[k]}' | sort -t= -k4 -rn | head -5
```
To map a session to its agent, use the audit file name or the `cwd` recorded in it.

## Is the worker fleet healthy?

```bash
jq -r 'select(.Tool=="SupervisorTick")|[(._aws.Timestamp/1000|strftime("%Y-%m-%dT%H")),.ticks,.queue_depth_max,.active_workers_max,.max_workers,.oldest_pending_age_s_max,.Duration,.tick_errors]|@tsv' /tmp/nm-sw.jsonl \
 | awk -F'\t' '{k=$1;n[k]++;t[k]+=$2;if($3>q[k])q[k]=$3;if($4>a[k])a[k]=$4;m[k]=$5;if($6>o[k])o[k]=$6;if($7>d[k])d[k]=$7;e[k]+=$8} END{for(k in n)printf "%s windows=%d ticks=%d maxq=%d maxactive=%d/%d oldest_s=%d maxtick_ms=%d tick_errors=%d\n",k,n[k],t[k],q[k],a[k],m[k],o[k],d[k],e[k]}' | sort | tail -12
jq -r 'select(.Tool=="WorkerEnd")|.outcome' /tmp/nm-sw.jsonl | sort | uniq -c | sort -rn
```
- **Expect 55–60 `windows` per hour** for each supervisor. Clearly fewer means it was down, or ticks were very slow, for part of the hour.
- **Saturation:** `active_workers_max` reaching `max_workers` means the fleet is full.
- **Slow ticks:** a slowest tick over about 30 s means reconcile, reap or dispatch is slow. Compare the three `_max` fields to find which.
- **Worker outcomes:** `done` and `finished` are normal. `shutdown`, `killed` (the supervisor stopped the worker) and `already_terminal` are benign. `crashed` and `failed` are failures. For an anonymous worker, `blocked` with `Status=error` means it used up its retries. For a named agent, `outcome` is the dispatch result; `Status=error` means the dispatch itself failed, and `outcome=busy` (success) means the agent was occupied and the task was set to blocked.

## Are hooks slowing every turn?

```bash
tel -mmin -1440 | jq -r 'select(.Tool=="HookExecution")|"\(.hook_name)\t\(.Duration)"' | awk -F'\t' '{c[$1]++;s[$1]+=$2;if($2>m[$1])m[$1]=$2}END{for(k in c)printf "%-18s n=%d avg=%.0fms max=%dms\n",k,c[k],s[k]/c[k],m[k]}'
```

## Is telemetry flowing?

```bash
find "$T" -name '*.jsonl' -mmin -60 | wc -l             # files written in the last hour
crontab -l | grep telemetry-upload                       # the CloudWatch upload cron (expect one entry)
```
CloudWatch metric queries (`aws cloudwatch get-metric-statistics --namespace NeptuneMemory`) need all four dimensions. Logs Insights runs against `/neptune-memory/mcp-server` and `/neptune-memory/worker`.

## Agent usage per turn

Tokens, credits and time by day, scope, engine and model, from `TurnUsage` and `TurnCredits` (stop hook). Locally:

```bash
tel -mmin -1440 | jq -r 'select(.Tool=="TurnUsage")|[(._aws.Timestamp/1000|strftime("%F")),.scope_id,.engine,(.model//"?"),.Duration,(.input_tokens//0),(.output_tokens//0)]|@tsv' \
 | awk -F'\t' '{k=$1"\t"$2"\t"$3"\t"$4;n[k]++;d[k]+=$5;i[k]+=$6;o[k]+=$7}END{for(k in n)printf "%s\tturns=%d\tmin=%.1f\tin=%d\tout=%d\n",k,n[k],d[k]/60000,i[k],o[k]}' | sort
tel -mmin -1440 | jq -s '[.[]|select(.Tool=="TurnCredits")]|unique_by(.kiro_turn_id)|map(.credits)|add'   # kiro credits, one per turn
```

All hosts that upload, in CloudWatch Logs Insights on `/neptune-memory/mcp-server`:

```
filter Tool = "TurnUsage"
| stats count(*) as turns, sum(Duration)/60000 as minutes,
        sum(input_tokens) as input, sum(output_tokens) as output,
        sum(cached_input_tokens) as cache_read, sum(cache_creation_input_tokens) as cache_write
  by datefloor(@timestamp, 1d) as day, scope_id, engine, model
```

```
Tokens per model, for pricing (each slot is priced by its own model):

```
filter Tool = "TurnUsage" and ispresent(model_1)
| stats sum(model_1_input_tokens) as input, sum(model_1_output_tokens) as output,
        sum(model_1_cached_input_tokens) as cache_read,
        sum(model_1_cache_creation_input_tokens) as cache_write
  by datefloor(@timestamp, 1d) as day, scope_id, model_1 as priced_model
```

Run it again with `model_2` and `model_3` in place of `model_1`, and add the rows by `priced_model`.

```
filter Tool = "TurnCredits"
| stats max(credits) as turn_credits by kiro_turn_id, session_id, scope_id
```

Sum the second query's `turn_credits` (one row per kiro turn) for totals. Cost is not recorded: a reader multiplies tokens by the provider's rates, or credits by the plan's dollar rate, and labels the result an estimate.

## Bedrock usage of the server itself

Tokens of NeptuneMemory's own Bedrock calls (embeddings, summaries, PDF extraction), per purpose and model:

```bash
jq -r 'select(.Component=="server")|. as $r|("embed","summary","pdf")|. as $p|select($r["bedrock_\($p)_model"])|[$p,$r["bedrock_\($p)_model"],($r["bedrock_\($p)_input_tokens"]//0),($r["bedrock_\($p)_output_tokens"]//0)]|@tsv' /tmp/nm-server.jsonl \
 | awk -F'\t' '{k=$1"\t"$2;n[k]++;i[k]+=$3;o[k]+=$4}END{for(k in n)printf "%s\tcalls=%d\tin=%d\tout=%d\n",k,n[k],i[k],o[k]}' | sort
```

## References

- **Design decisions:**
  - flat "NeptuneMemory" namespace.
  - no query text.
  - graph counters versus CloudWatch (see ARCHITECTURE.md).
- **Telemetry design:** `features/telemetry-design.md`.
- **Correctness epic:** `features/telemetry-epic/DESIGN.md`.
