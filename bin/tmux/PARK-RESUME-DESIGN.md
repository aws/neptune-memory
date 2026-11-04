# Park/Resume — Design (v2)

## Problem

This machine runs 68 agents in tmux windows. CPU context switching
pressure degrades all agents. We need to park idle agents (freeing
resources) and resume them on demand — without losing conversation
state.

## Design

Park and resume are operations on workspace.json entries. A parked
entry has `"parked": true` and a `"resume_id"`. tmux-setup skips
parked entries. Resume clears `parked` and starts the agent with
`--resume-id`.

No new files, no new directories, no new data stores. workspace.json
is the single source of truth, guarded by the existing flock.

### Parked entry

```json
{
  "id": "W47",
  "label": "scaleout",
  "directory": "~/scaleout-monorepo",
  "command": "kiro",
  "group": "cold",
  "parked": true,
  "resume_id": "12345678-abcd-ef01-2345-678901234567"
}
```

Two fields added by park:
- `parked`: true when the agent has no tmux window. Stays true even
  during headless task execution by the supervisor. Cleared only by
  `tmux-window-resume` (which creates a tmux window).
- `resume_id`: kiro-cli session UUID (captured from /quit output).
  Persists after resume as a recovery breadcrumb. Reused by headless
  dispatch for session continuity.

### Identifiers

The **label** is the canonical identifier. It is the workspace.json
`.label` field and the tmux window name (set by `--label` on create).
Session operations resolve to a label first, then operate on the
workspace.json entry. Tmux indices are a convenience shorthand —
volatile, resolved to label immediately.

## Scripts

### tmux-window-park

```
tmux-window-park LABEL|TMUX_INDEX
```

1. Acquire flock
2. Resolve to tmux index and label
3. Verify label exists in workspace.json
4. Check agent is idle (`ask a question` pattern, same as
   tmux-bell-check). If busy → error. `/quit` mid-turn aborts
   work in progress and can leave files half-edited.
5. Send `/quit` to pane
6. Wait up to 10s for kiro-cli to exit
7. Capture resume-id from pane output (ANSI-stripped, UUID-36 regex)
8. If capture fails → error, window left in place
9. Update workspace.json: set `parked=true`, `resume_id`
10. Kill process tree (defense-in-depth for orphan MCP servers)
11. Kill tmux window, renumber

### tmux-window-resume

```
tmux-window-resume LABEL [--after LABEL|TMUX_INDEX]
```

1. Read parked entry from workspace.json
2. Auto-resolve `--after` from workspace.json array order
   (nearest preceding live window's **label**, not index)
3. Delegate to `tmux-window-create --label --dir --agent
   --resume-id --after`
4. Create detects the parked entry, clears `parked`, keeps
   `resume_id` as recovery breadcrumb

### tmux-window-create (change)

- New flag: `--resume-id UUID` (implies `--start`, mutually
  exclusive with `--resume`)
- When workspace.json entry already exists with `parked=true`,
  reuses it instead of erroring on duplicate label

### tmux-setup (change)

One change to the deployed script, additive:

1. **Skip parked entries** — per-label jq lookup for `.parked`,
   `continue` if true. No change to the colon-delimited parsing
   or loop structure.

Future improvements (not yet implemented):

2. **Inject `--resume-id`** — per-label jq lookup for `.resume_id`.
   If present, appends `--resume-id UUID` to the kiro command
   before pasting.

3. **`--tick LABEL`** — operates on a single agent. Looks up the
   entry in workspace.json, checks the tmux window state, and acts
   accordingly. Tick is the unit of work for one agent; the
   `create_session` batch path is for cold starts.

4. **`--dry-run`** — prefix flag for both tick and full setup.
   Reports what would happen without taking action.

Versioning: deployed script is versioned as `~/.tmux-setup-v{N}.sh`.
Symlink `~/.tmux-setup.sh` points to the active version. Rollback is
a symlink change. Previous versions are never modified.

### nm-session-list

Read-only query. Cross-references workspace.json with live tmux
windows. States: active, parked, orphan. `--verbose` joins
against `{cwd}/AGENTS.md` for purpose.

## Resume-ID Capture

Tested pattern (handles ANSI codes):
```bash
tmux capture-pane -t :${IDX}.0 -p -S -200 \
  | sed 's/\x1b\[[0-9;]*m//g' \
  | grep -oP '(?<=--resume-id )[0-9a-f-]{36}' \
  | tail -1
```

If capture fails, park aborts. Window is left in place.

## Safety

- Park aborts if resume-id capture fails — no data loss path
- Park refuses busy agents (idle check from tmux-bell-check)
- workspace.json written BEFORE window killed
- resume-id persists after resume as recovery breadcrumb
- Supervisor never touches workspace.json
- All operations under flock

## Testing

Verified by live-fire test:
- Park idle agent: captures resume-id, removes window ✓
- Resume parked agent: restores position, restores session ✓
- Park mid-turn agent: idle check rejects correctly ✓
- Batch park 15 agents: all resume-ids captured ✓
- Round-trip: park → resume → verify 14% context preserved ✓
- Canary test: sent "MANGO TELESCOPE RAVEN" → parked → resumed →
  agent recalled phrase correctly. Session continuity proven. ✓

Automated tests (test-park.sh via run-tests-safe.sh isolated tmux):
- Park captures resume-id and removes window ✓
- Resume restores window and clears parked flag ✓
- Double-park rejected ✓
- Resume non-parked rejected ✓
- nm-session-list shows parked state ✓

## Named Workers via Supervisor

See `NAMED-WORKERS-DESIGN.md` for the full design. Summary:

Named workers are parked tmux agents dispatched by the supervisor.
workspace.json is the single source of truth for both tmux resume
and headless dispatch. Each agent has an `agent_iri` (`actor/AG-…`,
minted by `tmux-window-create`, named by its label) used as the
`memory:assigned_to` target. The worker-loop reads workspace.json
for the project directory and resume-id, launches kiro-cli in the
project dir, reusing the stored resume-id. The `parked` flag stays
true throughout (worker-loop never writes workspace.json). No separate session
files — workspace.json is the unified registry.
