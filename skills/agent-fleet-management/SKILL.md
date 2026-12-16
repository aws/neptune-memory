---
name: agent-fleet-management
description: "How to manage the tmux agent fleet: create/park/resume agents, use named workers for headless dispatch, lifecycle operations (checkpoint/stop/start/restore). Load when creating agents, parking agents, dispatching work to named workers, or doing fleet restarts."
---

---
name: agent-fleet-management
description: "How to manage the tmux agent fleet: create/park/resume agents, use named workers for headless dispatch, lifecycle operations (checkpoint/stop/start/restore). Load when creating agents, parking agents, dispatching work to named workers, or doing fleet restarts."
---

# Agent Fleet Management

## Agent Lifecycle

Agents run in tmux windows managed by `workspace.json` (`~/.neptune-memory/workspace.json`).
Every window operation uses the scripts in `bin/tmux/` — never raw `tmux new-window` or `tmux kill-window`.

### Create an Agent

```bash
tmux-window-create --label LABEL --dir ~/project-dir --group GROUP \
  [--scope S-… | --parent-scope S-… | --template DIR] [--after EXISTING_LABEL] [--start]
```

- A new agent always gets a scope: `--scope S-…` (an existing scope), or
  `--parent-scope S-…` / `--template DIR`, which create the agent's feature
  scope named after LABEL (under `--parent-scope` when given). With none of them it
  gets the human user's default scope `/Users/{login}` (login =
  `NEPTUNE_MEMORY_USER_LOGIN`, else the OS user; `neptune_memory/user_scope.py`
  ensures it, so every caller gets the same scope). If no login resolves, the
  create is refused and nothing is written. Prefer a real work scope; the
  default scope is the simple default. Resuming a parked entry is not a
  create: one without `scope_id` is resumed with a warning

- Creates workspace.json entry + tmux window atomically (flock)
- Always registers the agent in the graph (`prov:SoftwareAgent` named LABEL)
  and stores its `actor/AG-*` id as `agent_iri` — the agent is dispatchable
  as soon as the command returns. Needs `NEPTUNE_GRAPH_ID`; if registration
  fails the command exits non-zero and writes nothing.
- `--template DIR` writes AGENTS.md and also creates the agent's feature
  scope (`--parent-scope S-xxx` to nest it)
- Every launch (`--start`, resume, reboot via `tmux-setup-v3.sh`,
  `tmux-agent-start`, parked dispatch) writes the entry's `agent_iri` to
  `DIR/neptune-memory-state/agent-iri` (Rooms reads it) via
  `nm-run-state`; an entry without `agent_iri` gets a warning and no file
- `--after LABEL` positions the window after an existing one
- `--start` launches kiro immediately
- `--resume` launches kiro with the stored `--resume-id`
- Every create mints the entry's `session_id`. A create that does not
  launch (`--parked`, or no `--start`) deploys the run dir itself with
  the `commands.kiro` `bin/setup` step (`neptune-memory/`, `.kiro` agent
  config, session file), as a launch would, so a parked agent's named
  worker has NeptuneMemory. It needs what a launch needs (credentials),
  refuses while `.worker-lock` is held, and a failed deploy rolls the
  entry back
- `--scope S-…` sets the agent's scope at create (see below); `--template`
  scopes get the same treatment

### Set an Agent's Scope

```bash
tmux-agent-scope LABEL --scope S-xxxxxxxx
```

- The one supported way to set or change an agent's scope.
  Never hand-edit `scope_id` in workspace.json, and `ScopeAddMember` alone
  does nothing for the hooks
- Under the workspace.json flock it writes all three, or none: the graph
  membership (agent `dcterms:isPartOf` scope), the entry's `scope_id`,
  and the run dir's `neptune-memory-state/scope-id` (what the hooks read
  every turn). A change removes the old scope's membership
- The scope must already exist; `--check --scope S-…` only verifies that

### Park an Agent (remove window, preserve context)

```bash
tmux-window-park LABEL
```

- Sends `/quit`, records the resume-id in workspace.json, kills window
- Agent must be idle (not mid-turn)
- Checks `.worker-lock` — refuses to park if a headless task is running
- Records the agent's context level first (see "Find an Agent's Context Level")
- Parked agents can still receive headless work via named workers

### Find an Agent's Context Level

Park and stop type `/context` into the idle agent and store the level in
`~/.local/state/nm-agent-context/<entry id>.json` (not workspace.json).

```bash
nm-agent-context list            # parked agents
nm-agent-context list --all      # stopped agents too
nm-agent-context list --min 45   # candidates for a compact
tmux-heat --ctx                  # CTX column: p parked, s stopped, ? unknown or stale
```

- A parked headless dispatch marks the level stale: treat it as unknown
- Agents parked before context capture was added show `?` until parked or stopped again
- `TMUX_CONTEXT_CAPTURE=0` skips `/context` (status-bar level only)

### Resume a Parked Agent

```bash
tmux-window-resume LABEL
```

- Creates window from workspace.json, launches kiro with stored resume-id
- Clears `parked` flag
- Registers the agent and fills in `agent_iri` if the entry lacks one; an
  existing `agent_iri` is never changed

### Named Workers (Headless Dispatch)

Parked agents can execute tasks without a tmux window. The supervisor
(`bin/worker-loop`) watches for tasks assigned to agent IRIs and dispatches
them to the matching agent's project directory.

**To dispatch work to a named worker:**

1. Create a task assigned to the agent's IRI:
   ```
   TaskCreate(title="...", assigned_to="actor/AG-xxxxx", scope_id="S-xxxxx")
   ```
2. Submit it:
   ```
   Submit(task_id="T-xxxxx")
   ```
3. The supervisor picks it up, acquires `.worker-lock` in the agent's
   directory, runs kiro headlessly, and marks the task done/failed.

**Finding an agent's IRI:** the `agent_iri` field of its workspace.json
entry (`jq -r '.windows[] | select(.label=="LABEL") | .agent_iri'
~/.neptune-memory/workspace.json`). Entries created before agents were registered at create may
lack it; `tmux-window-resume` fills it in.


**Dispatch modes (default to anonymous pool):**

- **Anonymous pool dispatch** (DEFAULT): `TaskCreate(title=..., scope_id=...)` + `Submit()`.
  No `assigned_to`. The supervisor picks any available worker from the pool.
  Use this for all routine work delegation. No authorization needed.
- **Named agent dispatch** (EXCEPTION): `TaskCreate(assigned_to="actor/AG-xxxxx", ...)`.
  Targets a specific agent by IRI. Requires either explicit human direction
  or a pre-established collaborative work agreement documented in AGENTS.md.
  Use only when the task requires that specific agent's project context.
- **Direct interaction** (tmux window): For interactive exploration, multi-turn
  conversation, design work, or tasks needing human oversight.

**When to use which:**
- Short, well-scoped tasks with clear completion criteria → anonymous pool
- Task requires a specific agent's repo/context → named dispatch (with authorization)
- Interactive exploration, multi-turn conversation, design work → direct (tmux window)
- Tasks that need human oversight or steering → direct
- Batch operations → anonymous pool via Submit()

### Fleet Lifecycle Operations

**Checkpoint one agent:**
```bash
tmux-agent-checkpoint LABEL [--datetime DATETIME]
```
Scrapes scrollback, saves prompt text, sends `/chat save`, verifies file on disk.

**Stop one agent:**
```bash
tmux-agent-stop LABEL
```
Sends `/quit`, captures resume-id to workspace.json. Window stays at shell prompt.

**Start one agent:**
```bash
tmux-agent-start LABEL [--timeout SECS]
```
Reads resume-id from workspace.json, launches kiro with `--resume-id`.

**Restore one agent:**
```bash
tmux-agent-restore LABEL [--datetime DATETIME]
```
Checks for welcome banner (fresh session → sends `/chat load`).
No banner means resume-id worked — skips load.

**Fleet operations:**
```bash
tmux-checkpoint-all [--yes] [--skip LABEL,...]
tmux-restore-all [--yes] [--skip LABEL,...]
tmux-rolling-restart [--yes] [--skip LABEL,...] [--stagger SECS] [--dry-run]
```

All fleet operations use a sentinel file (`~/.neptune-memory/.lifecycle-active`)
to prevent concurrent runs and suppress bell-check during the operation.

### Setup Ceremony: Creating a New Named Worker

To add a new specialist agent to the fleet:

1. **Create the project directory:**
   ```bash
   mkdir -p ~/project-dir
   cd ~/project-dir
   git clone https://github.com/aws/neptune-memory.git  # or relevant repo
   ```

2. **Create AGENTS.md** in the project directory with:
   - Agent identity and purpose
   - The parent scope it works under (its lead's or project's scope);
     step 3 creates the agent's own scope beneath it
   - First-boot checklist

3. **Create the tmux window:**
   ```bash
   tmux-window-create --label LABEL --dir ~/project-dir --after NEIGHBOR --group GROUP --parent-scope S-… --start
   ```

4. **Bootstrap the agent:** Send it instructions to read AGENTS.md and verify graph access.

4b. **Set the agent's scope** in its run directory. The hooks read it every
    turn for steering, constraint injection and episode scoping. Set the
    window's workspace.json `scope_id`; every launch writes it to
    `neptune-memory-state/scope-id` (`nm-run-state scope-id`). To write it
    now without a relaunch:
    ```bash
    ~/.neptune-memory/bin/nm-run-state scope-id --dir ~/project-dir --label LABEL
    ```
    It takes effect on the next turn. With no file, the stop hook files
    episodes under the session's scope edge, if any.

5. **Park the agent** when bootstrap is complete:
   ```bash
   tmux-window-park LABEL
   ```

The agent is now available for named worker dispatch or can be resumed
with `tmux-window-resume LABEL` for interactive work.

### Workspace trust (kiro-cli V3)

Every launcher writes kiro's trust record for the agent's run directory
before starting kiro (features/v3-workspace-trust.md). If a launch fails
with "workspace ... is not trusted" / "trust record kiro cannot use": the
message names the directory or file; fix or remove that file, then
relaunch. Dispatch exit 7 = workspace trust; the task is `failed`. A pane
showing "Trust this workspace?" is never typed into by the fleet scripts;
answer it in the window.

### Key Rules

- **Never `tmux kill-window` directly** — leaves workspace.json stale + orphan processes
- **Never `tmux new-window` directly** — no workspace.json entry, no @nm_id
- **Always use `--resume-id {UUID}`** not bare `--resume` (25% miss rate with bare resume)
- **Where the resume-id comes from**: the prompt hook records each turn's
  harness session id in `{directory}/neptune-memory-state/harness-session`.
  Parked dispatch copies it into the entry's `resume_id`; stop and park use
  it when no `Resume with:` line is on screen and kiro has quit. For a live agent:
  `tmux-agent-resume-id LABEL` (no restart; `--print` only shows it)
- **Checkpoint file on disk is a hard gate** — verify before proceeding
- **Scripts must NOT call `tmux select-window`** — only `send-keys -t` and `capture-pane -t`
- **workspace.json `directory` is canonical** — `.dir` accepted as fallback
- **Every entry carries a `session_id`** (`session/s-{8 or 12 hex}`, USI).
  Every launch path writes it to `{directory}/neptune-memory-state/session-id`
  with `nm-run-state session-id` before kiro starts, and does not start kiro
  if that fails. That file is the agent's only session channel (no env var,
  nothing in agent configs). Never edit or delete it by hand; an entry
  without a `session_id` gets one from any `bin/setup` run, and a named
  task for an agent without one is set to `blocked`.
- **After code changes, deploy bell/dispatch scripts** — hooks auto-load from
  disk each turn, but bell scripts (`tmux-bell-toggle`, `tmux-bell-color`, etc.)
  and dispatch scripts are copied to `~/.neptune-memory/bin/` by `install`.
  Run `bin/tmux/install --no-cron` from the updated checkout. No restart needed —
  scripts are loaded fresh on every invocation. `tmux-rolling-restart` runs
  install automatically; manual restarts require this step.
  Exception: `tmux-window-create` is installed as a symlink to the checkout
  that ran `install` (it needs that checkout's `.venv`; `NEPTUNE_MEMORY_HOME`
  overrides the root). Never `cp` onto it — that writes through the link
  into the checkout. Re-run `install` instead.

### Supervisor Management

The worker-supervisor is a single-instance process per graph, enforced by
an exclusive flock on `~/.local/share/neptune-memory/dispatch/{graph}/supervisor.lock`.

**Finding the active supervisor:**
```bash
# Who holds the lock?
fuser ~/.local/share/neptune-memory/dispatch/g-{GRAPH_ID}/supervisor.lock
# Check its environment and code path
cat /proc/{PID}/environ | tr '\0' '\n' | grep NEPTUNE
cat /proc/{PID}/cmdline | tr '\0' ' '
```

**Restarting the supervisor:**
```bash
# 1. Kill the existing supervisor (lock holder)
kill $(fuser ~/.local/share/neptune-memory/dispatch/g-{GRAPH_ID}/supervisor.lock 2>/dev/null | awk '{print $1}')
sleep 2
# 2. Start new supervisor from the correct code path
cd ~/review-monorepo/NeptuneMemory-review  # or wherever the target code is
NEPTUNE_GRAPH_ID=g-{GRAPH_ID} NEPTUNE_TMUX_SESSION=work \
  nohup python3 bin/worker-supervisor --max-workers 32 \
  --worker-agent NeptuneMemory --worker-options=--trust-all-tools \
  > /tmp/supervisor.log 2>&1 &
# 3. Verify it acquired the lock
sleep 2
fuser ~/.local/share/neptune-memory/dispatch/g-{GRAPH_ID}/supervisor.lock
```

**Common pitfalls:**
- **Never roll back to a pre-2.42.1 supervisor with a non-empty queue**: it
  drops every future-generation file (tasks waiting on dependencies, and a
  Submit between enqueue and bump), stranding those tasks in backlog. Drain
  the queue, or note the waiting tasks and re-Submit them after the start.
- **Lock contention**: `flock(LOCK_NB)` means a second supervisor exits silently
  (`sys.exit(0)`) — no error message. Always check who holds the lock FIRST.
- **Multiple graphs**: Each graph has its own lock file. Multiple supervisors
  can run concurrently for different graphs. Use `pgrep -a worker-supervisor`
  and check each PID's `NEPTUNE_GRAPH_ID` to find the right one.
- **Missing env vars**: The supervisor needs `NEPTUNE_GRAPH_ID` and
  `NEPTUNE_TMUX_SESSION=work`. Without `NEPTUNE_TMUX_SESSION`, it can't
  find workspace.json or tmux windows for live dispatch.
- **Code path matters**: The supervisor spawns worker-loop and dispatch scripts
  relative to its own location. Verify it's running from the branch you intend.


### Cold Start & Crash Recovery

**Bootstrap sequence (after host reboot):**

1. `@reboot` cron runs `~/.tmux-setup.sh` (10s delay for network)
2. tmux-setup-v3.sh creates the session and windows from workspace.json
3. `* * * * *` cron runs `worker-supervisor --ensure-running`
4. ensure-running detects no supervisor, forks one with correct env vars
5. First supervisor tick runs `phase_reap_staging()` to clean orphan slots

**Supervisor crash recovery:**

When the supervisor crashes mid-dispatch, agent panes may be stranded
in staging sessions. Recovery is automatic:

1. `--ensure-running` cron (every minute) detects missing supervisor
2. Forks new supervisor (propagates NEPTUNE_TMUX_SESSION, GRAPH_ID, etc.)
3. First tick: `phase_reap_staging()` scans all staging slots:
   - Dead worker PID → swap agent back to work, mark task blocked
   - Orphan slot (no info, age >30s) → rmtree
   - Zombie PID → waitpid, then reclaim
   - PID recycling → detect via /proc starttime mismatch
4. Blocked tasks are retryable on next supervisor tick

**Worker crash recovery:**

Worker-loop crashes leave the agent in staging. The supervisor's
`phase_reap_staging()` (every tick) detects the dead PID and:
- Calls `tmux-swap-back` to return the agent pane to work session
- Marks the task as blocked (not failed — retryable)
- Cleans the staging slot

**Manual intervention (when automatic recovery fails):**

```bash
# Check staging slots
ls ~/.local/share/neptune-memory/dispatch/*/staging/slot-*/info

# Check for stranded panes
tmux list-panes -a -F '#{session_name} #{pane_id} #{pane_current_command}'

# Force swap-back
~/.neptune-memory/bin/tmux-swap-back --pane-id %ID --label LABEL --session work --staging-session work-staging-N --slot N

# Restart supervisor
kill $(fuser ~/.local/share/neptune-memory/dispatch/g-{GRAPH_ID}/supervisor.lock 2>/dev/null | awk '{print $1}')
# ensure-running cron will restart within 1 minute
```

**Verification after recovery:**

```bash
# Supervisor running?
fuser ~/.local/share/neptune-memory/dispatch/g-{GRAPH_ID}/supervisor.lock

# All agents in work session?
tmux list-windows -t work -F '#{window_name} #{window_panes}'

# No orphan staging slots?
ls ~/.local/share/neptune-memory/dispatch/*/staging/slot-*/  # should be empty

# Heat map accurate?
~/.neptune-memory/bin/tmux-heat
```