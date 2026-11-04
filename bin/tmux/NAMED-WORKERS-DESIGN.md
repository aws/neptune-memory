# Named Workers — Design (v4)

v4: agents are registered at create, not lazily by the
orchestrator; the identity is the minted `actor/AG-` id, the name is the label;
every launch writes the id to the run directory. See Agent Identity.
How a matched task is executed (pane swapped into a staging slot, or a
staging pane created for a parked agent) is specified by
`features/live-agent-dispatch.md` and `StagingPool_v1.tla`; the headless
kiro path described under Design is the v3 history.

## Problem

Headless workers launched by the supervisor are ephemeral — each task
gets a fresh kiro-cli session in a temp directory that's deleted on
exit. There's no session continuity between tasks dispatched to the
same logical worker. A "green" worker that runs 3 tasks over a day
starts cold each time, losing accumulated project context.

## Goal

Allow the orchestrator to assign a task to a **parked tmux agent**.
The worker-loop launches it in the agent's project directory with the
stored resume-id, giving it full session continuity. The agent's
`parked` flag stays true throughout (it means "no tmux window", not
"idle") and workspace.json is never modified by the worker-loop.

A parked agent can be woken by either:
1. **tmux-window-resume** — human unparks into tmux
2. **supervisor dispatch** — task assigned to the agent's IRI

Both paths read workspace.json for the resume-id and project directory.
workspace.json is the single source of truth.

## Agent Identity

### The problem

The graph is shared by multiple developers on multiple machines. A
task's `memory:assigned_to` edge must unambiguously identify which
local agent on which machine should execute it — not just "green"
(which could exist on every developer's devdesk).

### Identity and name

An agent's identity is its graph node, a `prov:SoftwareAgent` with id
`actor/AG-{8 hex}`. That id is the agent's IRI: tasks are assigned to
it, workspace.json stores it as `agent_iri`, and the agent reads it
from its run directory.

The node's `schema:name` is the workspace.json label. Names are not
unique in the graph and need not be: the graph is shared, and other
users and hosts reuse labels. Nothing finds an agent by name.
Uniqueness is local: workspace.json labels are unique, and an entry's
stored `agent_iri` is reused, never re-minted.

### Registration: at create

`tmux-window-create` registers every agent, with or without
`--template`:

1. If the workspace.json entry already has `agent_iri` (a parked
   entry being resumed), keep it.
2. Otherwise mint a new `prov:SoftwareAgent` named by the label
   (`CreateEntity`, so the write is audited). It
   never looks up an existing node by name, so it cannot bind to
   another user's same-named agent.
3. Store the id as `agent_iri` in the entry (under flock, with the
   rest of the entry). Values a concurrent writer stored since the
   pre-flight read win; a create of a new label that finds the label
   taken under the flock lost a race and exits non-zero.
4. Any failure — no graph, no venv, timeout, a malformed id — exits
   non-zero and writes nothing.

With `--template`, create also creates (or adopts, under the parent
scope) the agent's feature scope and stores `scope_id`.

Registration runs before the flock (graph calls are slow).
A create that fails after minting, or loses a concurrent race, leaves
an unreferenced agent node. Accepted: harmless, nothing is assigned
to it.

`ActorCreate(kind="agent")` returns any existing node with the given
name, graph-wide, so it is not used for fleet agents. Its tool string
is integration-neutral (look the agent up in your integration's local
registry first, never by name); the tmux-workspace-management skill
gives the tmux form (workspace.json). Entries created before this change
were filled by a one-time fill script,
now retired (it found agents by name). Create and resume fill a missing id. A stored value
that is not exactly `actor/AG-{8 hex}` (a legacy full IRI or URN)
counts as absent and is replaced.

### Run-directory identity file

Every launch writes the entry's `agent_iri` to
`{directory}/neptune-memory-state/agent-iri` (`actor/AG-` + 8 hex +
newline), so the agent can tell who it is (Rooms reads it,
rooms-design.md §6). Rewriting on every launch repairs a missing or
wrong file. The launch paths are `tmux-window-create --start` (which
`tmux-window-resume` uses), `tmux-setup-v3.sh`, `tmux-agent-start` and
`tmux-dispatch-task --parked`.

One writer, `bin/tmux/nm-run-state agent-iri`, does it: directory 0700,
file 0600, `O_NOFOLLOW` on both, temp file renamed into place. An
entry without a well-formed `agent_iri` gets a warning, and any
existing file is removed (a reused directory must not keep another
agent's identity); a launch never fails because of the file. A live
dispatch (pane swap of a running agent) is not a launch and does not
rewrite it. The file is not modeled in `StagingPool_v1.tla`: it is
written before the pane exists and every write is idempotent.

The same launch paths then run `nm-run-state scope-id`, which writes the
entry's `scope_id` (normalised to `scope/S-{hex}`) to
`{directory}/neptune-memory-state/scope-id` with the same safety rules.
The hooks read that file every turn (`neptune_memory/run_scope.py`). Unlike agent-iri, an entry with no `scope_id` leaves an
existing file alone (scope is optional and not an identity), and a
malformed one only warns.

### Running registration from the installed script

Registration imports `neptune_memory`, so `tmux-window-create` must
find a checkout and its `.venv`. `bin/tmux/install` therefore links
`~/.neptune-memory/bin/tmux-window-create` to the checkout it runs
from (as `bin/neptune-memory-mcp` does), and refuses a checkout with
no `.venv` or under `/tmp`. Fleet scripts run under kiro-cli, which
strips the environment, so the link — not `NEPTUNE_MEMORY_HOME` — is
what selects the checkout: it is whichever checkout last ran install
(`tmux-rolling-restart` re-runs install from an idle agent's checkout;
the fleet-wide scripts are slated for removal).

### Claim filtering

The worker-loop matches a task's `assigned_to` id against the
`agent_iri` of the entries in its workspace.json. A match is a named
dispatch; an `assigned_to` that matches no entry blocks the task and
spawns nothing (`_resolve_assignment`). Only a task with no
`assigned_to` goes to an unnamed worker.
Developer A's tasks are never claimed by Developer B's worker-loop
because B's entries hold different `actor/AG-…` ids.

## Design

### Routing: `memory:assigned_to` edge

The orchestrator assigns a task to a named worker:

```python
# agent_iri from the agent's workspace.json entry (registered at create)
TaskCreate(title="Build scatter queue", assigned_to="actor/AG-xxx", ...)
```

The worker-loop reads this from `TaskGet(mode="full")`:

```json
{
  "edges": {
    "memory:assigned_to": [
      {"id": "actor/AG-xxx",
       "name": "green",
       "type": ["prov:SoftwareAgent"]}
    ]
  }
}
```

### Worker-loop changes

All changes are in `worker-loop`. The supervisor is unchanged.

#### 1. Extract worker identity from task

In `execute_task()`, after `TaskGet`:

```python
edges = task_data.get("edges", {})
assigned = edges.get("memory:assigned_to", [])
assigned_iri = assigned[0].get("name") if assigned else None
```

If `assigned_iri` is None → unchanged behavior (unnamed worker).

#### 2. Workspace.json lookup

Match `assigned_iri` against workspace.json entries:

```python
# v3 history (superseded): the derived URN never matches an actor/AG- id
import getpass, socket

def _derive_agent_iri(label):
    """Compute default agent IRI from user + hostname + label."""
    user = getpass.getuser()
    host = socket.gethostname().lower()
    return f"urn:neptune-memory:{user}:{host}:{label}"

def _lookup_named_worker(assigned_iri):
    """Find workspace.json entry matching an agent IRI.

    Returns (label, entry) or (None, None).
    Acquires shared flock for the read.
    """
    ws_path = Path.home() / ".neptune-memory" / "workspace.json"
    lock_path = Path(str(ws_path) + ".lock")
    with open(lock_path, 'a') as lf:
        fcntl.flock(lf, fcntl.LOCK_SH)
        ws = json.loads(ws_path.read_text())
    for entry in ws.get("windows", []):
        entry_iri = entry.get("agent_iri") or _derive_agent_iri(entry.get("label", ""))
        if entry_iri == assigned_iri:
            return entry.get("label"), entry
    return None, None
```

Shipped worker-loop matches by id only and blocks a task whose
`assigned_to` does not resolve (`_resolve_assignment`);
the `_derive_agent_iri` fallback above can only match an entry with no
`agent_iri`, which create no longer produces.

If no match → the task is blocked; nothing is spawned.
If match but `parked` is not true → block the task:

```python
if entry and not entry.get("parked"):
    TaskUpdate(task_id, status="blocked",
               outcome=f"Worker '{label}' is running in tmux — cannot dispatch")
    return
```

#### 3. `parked` field semantics

`parked: true` means the agent is **not running in a tmux window**.
It does NOT mean idle — a parked agent may be executing a headless
task dispatched by the supervisor. The `.worker-lock` file in the
project directory is the concurrency guard, not the parked flag.

The worker-loop does NOT modify `parked` or any other field in
workspace.json. It reads workspace.json (shared flock) for
`directory` and `resume_id`, acquires `.worker-lock`, runs the task,
releases the lock. The `parked` flag stays `true` throughout.

Concurrency is enforced by two mechanisms:
1. `.worker-lock` in the project dir — prevents two headless tasks
   from running on the same worker simultaneously
2. `parked` check — prevents headless dispatch to an agent that is
   live in tmux (not parked)

`tmux-window-resume` SHOULD check `.worker-lock` before launching
to avoid colliding with a running headless task.

#### 4. Kiro-cli invocation

```python
project_dir = os.path.realpath(os.path.expanduser(entry["directory"]))

# Validate: must exist, must be under $HOME, must be a directory
home = os.path.expanduser("~")
if not os.path.isdir(project_dir):
    raise ValueError(f"Project dir does not exist: {project_dir}")
if not (project_dir == home or project_dir.startswith(home + os.sep)):
    raise ValueError(f"Project dir not under HOME: {project_dir}")

resume_id = entry.get("resume_id")

cmd = [_KIRO_CLI, "chat", "--no-interactive", "--agent", agent]
if resume_id:
    cmd.extend(["--resume-id", resume_id])
cmd.append(prompt)

# Per-task log: .worker-logs/{task-id}_{timestamp}.log
log_dir = os.path.join(project_dir, ".worker-logs")
os.makedirs(log_dir, exist_ok=True)
log_path = os.path.join(log_dir, f"{task_short}_{timestamp}.log")
# Atomic symlink: .worker-output.log → current log
tmp = f".worker-output.log.{os.getpid()}"
os.symlink(log_path, tmp)
os.rename(tmp, os.path.join(project_dir, ".worker-output.log"))

with open(log_path, 'w') as log_fd:
    proc = Popen(cmd, cwd=project_dir, stdout=log_fd, stderr=STDOUT)
```

The project directory is where the agent already lives — `.kiro/`,
hook state, conversation history, checked-out code. No separate state
directory. The worker-loop adds only:
- `.worker-logs/` — per-task log files (`{task-id}_{timestamp}.log`)
- `.worker-output.log` — symlink to the current task's log file
- `.worker-lock` — flock for concurrency guard

These should be added to `~/.config/git/ignore` to avoid accidental
commits and survive `git clean -xf`.

#### 5. Resume-id lifecycle

Resume-ids are captured by `tmux-window-park` — not by the worker-loop.
The headless dispatch consumes the stored resume-id but does NOT
produce a new one (kiro-cli `--no-interactive` doesn't output a
resume-id on exit).

The pattern:
1. Agent runs in tmux, accumulates context
2. `tmux-window-park` → `/quit` → captures resume-id → writes workspace.json
3. Supervisor dispatches task → worker-loop passes `--resume-id`
4. kiro-cli runs headless with session continuity from the park
5. Task completes → worker-loop restores `parked: true` with the
   SAME resume-id (unchanged — no capture from headless)
6. Subsequent dispatches reuse the same resume-id

To refresh the resume-id (e.g., after the session grows stale or
after many headless dispatches), resume the agent to tmux, interact
with it, then park again. This is the same cycle as the MANGO
TELESCOPE RAVEN canary test that proved session continuity.

The worker-loop's finally block only closes the `.worker-lock` fd.
It never writes to workspace.json — `parked` stays true throughout.

#### 6. Concurrency guard

Two tasks assigned to the same worker must NOT run concurrently.

Guard: `flock` on `{project_dir}/.worker-lock`. Non-blocking:

```python
lock_path = os.path.join(project_dir, ".worker-lock")
lock_fd = open(lock_path, 'a')  # 'a' avoids truncation
if not try_flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB):
    TaskUpdate(task_id, status="blocked",
               outcome=f"Worker '{label}' is busy with another task")
    lock_fd.close()
    return
```

The `.worker-lock` prevents collision between two headless dispatches.
The `parked` check prevents collision with a live tmux agent.

tmux-window-resume SHOULD also check `.worker-lock` before launching
to prevent collision with a running headless task.

### Full execute_task flow for named workers

```
 1. TaskGet → read assigned_to IRI
 2. Match IRI against workspace.json entries (shared flock)
 3. If no match → block the task, spawn nothing
 4. If match + not parked → block ("running in tmux")
 5. Acquire .worker-lock in project dir (non-blocking)
 6. If locked → block ("busy with another task")
 7. Launch kiro-cli with --resume-id, cwd=project_dir
 8. Wait for exit
 9. Release .worker-lock (fd close)
```

No workspace.json writes. The `parked` flag stays `true` throughout.

### What changes where

| Component | Change | Risk |
|-----------|--------|------|
| worker-loop | Read assigned_to from TaskGet edges | Low — read only |
| worker-loop | Read workspace.json for directory + resume_id | Low — shared flock, read only |
| worker-loop | Pass --resume-id and cwd to kiro-cli | Low — CLI flag + Popen arg |
| worker-loop | Concurrency lock in project dir | Low — flock |
| tmux-window-resume | Check .worker-lock before launch | Low — advisory |
| global gitignore | Add .worker-output.log, .worker-lock, .worker-logs/ | Low |
| supervisor | None | None |
| server.py | None | None |
| graph schema | None (uses existing assigned_to) | None |

### What does NOT change

- Supervisor dispatch logic
- TaskCreate API — `assigned_to` already exists
- TaskGet API — edges already in CBD
- Graph schema — `memory:assigned_to` edge already exists
- workspace.json schema — no new required fields
- Unnamed workers (no assigned_to) — behavior unchanged
- tmux-window-park/resume — unchanged (resume gets .worker-lock check)
- tmux-setup — unchanged
- Hook state — stays in project dir as always

### Lifecycle

```
                    tmux-window-park (captures resume-id)
    [tmux agent] ───────────────────► [parked in workspace.json]
         ▲                              parked: true, resume_id: abc-123
         │ tmux-window-resume                 │
         │ (checks .worker-lock)              │ supervisor dispatch
         │                                    │ (--resume-id abc-123)
         │                                    ▼
    [tmux agent]                      [worker-loop runs task headless]
                                      parked: true (unchanged)
                                      .worker-lock held
                                              │
                                              │ task done, lock released
                                              ▼
                                      [parked in workspace.json]
                                      parked: true, resume_id: abc-123
```

The `parked` flag is set by `tmux-window-park` and cleared by
`tmux-window-resume`. The worker-loop never touches it. A parked
agent that is running a headless task is still "parked" — it has no
tmux window. The `.worker-lock` distinguishes "parked and idle" from
"parked and busy."

Resume-id refresh cycle:
```
  park(captures new id) → dispatch(uses id) → dispatch(reuses id) → ...
       ▲                                                      │
       └── resume to tmux → interact → park again ────────────┘
```

### Failure modes

1. **Resume-id capture fails**: not applicable — resume-id is captured
   by `tmux-window-park`, not by the worker-loop. The stored resume-id
   in workspace.json is used as-is.

2. **Worker IRI not in workspace.json**: task blocked with an
   outcome naming the assignee; nothing spawned.

3. **Agent running in tmux (not parked)**: live dispatch
   (live-agent-dispatch.md).

4. **SIGKILL during headless task**: flock released on fd close
   (process death). `.worker-lock` released automatically. `parked`
   was never modified — no orphan state to recover. Next dispatch
   just works.

5. **Stale resume-id**: kiro-cli starts fresh session. Not fatal.

6. **Concurrent workspace.json reads**: worker-loop only reads
   workspace.json (shared flock). No write conflicts possible.

7. **Hostname change**: no effect; stored `agent_iri` values do not
   depend on the host.

8. **Two developers with same label**: each create mints its own
   node; both are named by the label, and each workspace.json holds its own id. Safe.

9. **git clean -xf deletes .worker-lock**: second dispatch could
   run concurrently. Mitigated by global gitignore.

### `agent_iri` convention

| Aspect | Value |
|--------|-------|
| Identity | `actor/AG-{8 hex}`, a `prov:SoftwareAgent` node |
| Name | `schema:name` = the label; not unique, never used to find the agent |
| Registration | `tmux-window-create` mints on every create without a stored id; failure exits non-zero |
| Stored | workspace.json `agent_iri`; `{directory}/neptune-memory-state/agent-iri` on every launch |
| Stability | The id never changes once stored |

### Operational procedures

**Register a new named worker:**
1. `tmux-window-create` — registers the agent, stores `agent_iri`
2. Park it (tmux-window-park) — captures resume-id
3. Dispatch with `assigned_to=<agent_iri from workspace.json>`

**Check if a parked agent is busy:**
1. `flock -n {dir}/.worker-lock true && echo idle || echo busy`

**Check which agents are dispatchable:**
1. `nm-session-list` — shows active, parked states
2. Parked agents with resume_ids are dispatchable
3. Check `.worker-lock` to distinguish idle vs busy

### Testing plan

1. **Create**: every create registers and stores `actor/AG-…`; the node's
   name is the label; a same-named agent already in the graph is not reused;
   no graph / timeout / bad id → non-zero, nothing written
1a. **Resume**: a parked entry with `agent_iri` keeps it, no re-registration
1b. **Run dir**: each launch path writes `neptune-memory-state/agent-iri`
   (0600 in 0700, symlinks refused, rewrite repairs); no `agent_iri` → warning, no file
1c. **Install**: tmux-window-create is linked to a checkout with a `.venv`;
   a checkout under /tmp is refused
2. **Unit**: workspace.json lookup by IRI (match, no match)
3. **Unit**: workspace.json lookup rejects non-parked entries
4. **Unit**: path validation (realpath, under HOME, exists)
5. **Integration**: parked entry → task with assigned_to → worker-loop
   → verify cwd, resume-id passed, parked stays true throughout
6. **Canary**: two tasks sequentially → second has context from first
7. **Concurrency**: two tasks in parallel → second blocked by .worker-lock
8. **Safety**: dispatch to non-parked → blocked
9. **Safety**: dispatch to unknown IRI → blocked, nothing spawned
10. **Safety**: SIGKILL during task → .worker-lock released, parked unchanged
