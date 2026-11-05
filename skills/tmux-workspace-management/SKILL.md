---
name: tmux-workspace-management
description: "Tmux multi-agent workspace operations: fleet status detection, consistency checks, rolling restart, troubleshooting, key rules, super agent pattern. Load when managing tmux agent fleets, diagnosing agent failures, running rolling restarts, or setting up a super/switchboard agent."
---

# Tmux Workspace Management

Operational knowledge for managing a multi-agent tmux workspace.
For agent lifecycle basics (create/park/resume/named workers), see the
`agent-fleet-management` skill. This skill covers workspace-level
operations: status detection, consistency, fleet restarts,
troubleshooting, and the super agent pattern.

## Workspace Registry

`~/.neptune-memory/workspace.json` is the canonical agent registry.
`tmux-setup` reads it to create the session; lifecycle scripts read and
write it for park/resume/restart. Structure:

```json
{
  "windows": [
    {
      "label": "my-project",
      "directory": "~/my-project",
      "group": "dev",
      "scope_id": "S-00008005",
      "agent_iri": "actor/AG-xxxxx",
      "commands": {
        "kiro": "kiro-cli chat --agent NeptuneMemory --trust-all-tools"
      }
    }
  ]
}
```

Key fields: `label` (unique window name), `directory` (agent's project
dir — one per agent), `scope_id` (graph scope; every launch copies it to
`{directory}/neptune-memory-state/scope-id`, which the hooks read),
`agent_iri` (graph
SoftwareAgent node), `commands.kiro` (launch command template).

**Agent identity lives in workspace.json.** `agent_iri` (`actor/AG-…`) is
the agent's identity; its graph `schema:name` is the label and is not
unique in the shared graph. Look an agent up here and reuse its
`agent_iri`; never find or create one by name. New agents come from
`tmux-window-create`, which mints the id and stores it. Do not call
`ActorCreate(kind="agent", name=LABEL)`: it returns whichever graph agent
has that name, possibly another user's.

Parked agents have `"parked": true` and a `resume_id` field. On resume,
the script reads the resume-id and clears the parked flag.

## Agent Status Detection

Agents run inside zsh so process-name detection (`pane_current_command`,
`pgrep`) always shows `zsh`. The only reliable method is screen scraping
via `tmux capture-pane`.

```bash
for w in $(tmux list-windows -t work -F '#{window_index}:#{window_name}'); do
  idx="${w%%:*}"; name="${w#*:}"
  content=$(tmux capture-pane -t "work:${idx}.0" -p -S -30 2>/dev/null)
  if echo "$content" | grep -q "Agent connection closed unexpectedly"; then
    state="CRASHED"
  elif echo "$content" | grep -q "Kiro is working\|Type to steer"; then
    state="WORKING"
  elif echo "$content" | grep -q "BLOCKED"; then
    state="BLOCKED"
  elif echo "$content" | grep -q "◔\|◑\|Context:"; then
    if echo "$content" | grep -q "ask a question\|copy to clipboard"; then
      state="IDLE"
    else
      state="ACTIVE"
    fi
  elif echo "$content" | grep -qE "❯|\$|dev-dsk.*%"; then
    state="SHELL"
  else
    state="?"
  fi
  printf "%-12s %3s %-20s\n" "$state" "$idx" "$name"
done
```

**States:**
- **WORKING** — mid-turn, do not interrupt
- **BLOCKED** — waiting on external dependency
- **IDLE** — at prompt with context, ready for work
- **ACTIVE** — kiro TUI visible but not at standard prompt
- **CRASHED** — `Agent connection closed unexpectedly` in scrollback.
  The agent auto-reconnected into a blank session (lost context).
  Needs restart with `--resume-id` to recover.
- **SHELL** — no kiro running, bare shell prompt

**CRASHED vs IDLE:** A crashed agent looks idle (TUI is present) but
has lost its session context. Always check for `Agent connection closed
unexpectedly` in the recent scrollback (last 30 lines) before
classifying as IDLE. Stale crash messages deeper in scrollback (>30
lines) can cause false positives — scope the check to recent output.

## Consistency Verification

workspace.json and tmux must agree on the set of windows. Check after
any window operation:

```bash
WS_LABELS=$(jq -r '.windows[].label' ~/.neptune-memory/workspace.json | sort)
TMUX_NAMES=$(tmux list-windows -t work -F '#{window_name}' | sort)
echo "workspace.json: $(echo "$WS_LABELS" | wc -l) | tmux: $(echo "$TMUX_NAMES" | wc -l)"
echo "In tmux only:";   comm -23 <(echo "$TMUX_NAMES") <(echo "$WS_LABELS")
echo "In ws.json only:"; comm -13 <(echo "$TMUX_NAMES") <(echo "$WS_LABELS")
```

- **In tmux only** → window created manually (no workspace.json entry,
  no @nm_id). Fix: `tmux-tag-windows` or remove + recreate properly.
- **In ws.json only** → stale entry (window died without going through
  `tmux-window-remove`). Fix: remove entry:
  ```bash
  jq --arg l "STALE" '.windows |= map(select(.label != $l))' \
    ~/.neptune-memory/workspace.json > /tmp/ws.tmp && \
    mv /tmp/ws.tmp ~/.neptune-memory/workspace.json
  ```

## Rolling Restart

After pulling code updates, restart all agents to pick up changes:

```bash
tmux-rolling-restart --dry-run                       # preview
tmux-rolling-restart --yes --skip super --stagger 5  # execute
```

Per-agent cycle: checkpoint → stop → start (with resume-id) → restore.

**Known issues with the rolling restart script:**
- The restore step checks for "no welcome banner" too early — before
  kiro finishes loading. This can falsely declare success when the
  agent never started or crashed during startup.
- Some agents end up at a shell prompt (DEAD) or with a blank session
  (CRASHED) after the script reports success.
- **Mitigation:** After a rolling restart, run a full fleet status scan
  (see detection script above). Restart any CRASHED or SHELL agents
  manually with `tmux-agent-stop` + `tmux-agent-start`.

**Sentinel file:** All fleet operations create
`~/.neptune-memory/.lifecycle-active` to prevent concurrent runs and
suppress bell-check during transitions.

## Key Rules

These are non-negotiable. Violating them causes data loss or session
corruption.

**Never use raw tmux commands.** Always use the management scripts
(`tmux-window-create`, `tmux-window-remove`, `tmux-window-park`, etc.).
They maintain workspace.json consistency, clean up processes, and set
the `@nm_id` durable identity.

**One agent per directory.** Two kiro agents sharing a directory clobber
`.kiro/run/` session state (context, resume-id, MCP config). This
causes silent data loss. `tmux-window-create` enforces this at creation
time. For review agents, create a sibling directory (`~/project-review`
alongside `~/project`).

**Always `--resume-id {UUID}`, never bare `--resume`.** The bare flag
searches by CWD and has a ~25% miss rate. The scripts always capture
and use the explicit UUID.

**Absolute tmux targets only.** Always `work:=LABEL.0` or `work:N.0`,
never `{right}` or `{left}` (resolves to the human's focused window).

**workspace.json is config; tmux is runtime.**

| Layer | Source | What it knows |
|-------|--------|---------------|
| **workspace.json** | `~/.neptune-memory/workspace.json` | Canonical: label, directory, scope_id, agent_iri, resume_id, group |
| **tmux session** | `tmux list-windows -t work` | Live state: index, name, pane_pid |
| **@nm_id** | `tmux show-option -w -t work:N @nm_id` | Durable identity linking window → workspace.json |

The `@nm_id` window option survives swap, move, and renumber. Window
indices are ephemeral — never cache them.

**Checkpoint file on disk is a hard gate.** Never proceed past
checkpoint without verifying the file exists and is >1KB.

**Scripts must NOT call `tmux select-window`.** Only `send-keys -t` and
`capture-pane -t`. `select-window` steals the human's cursor.

## Troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| "Session is active in another process" | Orphan kiro-cli holding lock | `tmux-window-remove --force LABEL` |
| Agent has bare zsh, no kiro | Credential expired / startup error | Scrape pane, fix creds, `tmux-agent-start LABEL` |
| workspace.json entry, no tmux window | Window died | Remove stale entry (see consistency check) |
| tmux window, no workspace.json entry | Created manually | `tmux-tag-windows` or remove + recreate |
| Agent fails to resume context | Used bare `--resume` | Always `--resume-id {UUID}`. Fall back to `/chat load`. |
| False bells during restart | Bell-check during transitions | Use `tmux-rolling-restart` (sentinel suppresses) |
| Two agents in same directory | Session corruption | Move one immediately |
| Stuck flock | Process holding lock | `fuser ~/.neptune-memory/workspace.json.lock` → kill |
| Agent shows IDLE but lost context | CRASHED — connection closed | Check scrollback for "Agent connection closed unexpectedly", restart |

## Super Agent Pattern

With 20+ agents, a dedicated "super" agent serves as a switchboard:
dispatching work, monitoring fleet health, triaging incoming requests,
and coordinating cross-agent tasks. This is optional — everything
works without it, but it scales human attention.

A super agent is just another agent window with an AGENTS.md that
describes its coordination role. It uses the same tools as any agent
plus these workspace-specific capabilities:

**Fleet status detection** — the screen-scraping script above,
classifying all agents as WORKING/IDLE/BLOCKED/SHELL/CRASHED.

**Cross-window dispatch** — sending messages to other agents:
```bash
printf 'Your task here' | tmux load-buffer -
tmux paste-buffer -t "work:=LABEL.0"
tmux send-keys -t "work:=LABEL.0" Enter
```
Always use `tmux load-buffer` + `tmux paste-buffer` (not `send-keys`
with complex strings — escaping is unreliable). Single-line commands
only — multi-line buffers submit on first newline.

**Task intake** — receiving requests (e.g., from the Slack bridge via
`!!dispatch`) and routing to the appropriate specialist agent.

**Restart monitoring** — running fleet status scans after rolling
restarts to catch CRASHED/DEAD agents the script missed.

The Slack bridge ([`agent-bridge-for-slack/README.md`](../agent-bridge-for-slack/README.md))
integrates with this pattern: the super agent receives `!!dispatch`
messages from Slack and routes them.

## Script Reference

### Window Management (`bin/tmux/`)

| Script | Purpose |
|--------|---------|
| `tmux-setup` | Cold start: create session from workspace.json |
| `tmux-window-create` | Create window + workspace.json entry (atomic); without `--start` also deploys the run dir |
| `tmux-window-remove` | Remove window + entry + kill process tree |
| `tmux-window-park` | Park: /quit → capture resume-id → remove window |
| `tmux-window-resume` | Resume parked agent with stored resume-id |
| `tmux-tag-windows` | Set @nm_id on existing windows (migration) |

### Lifecycle (`bin/tmux/`)

| Script | Purpose |
|--------|---------|
| `tmux-agent-checkpoint` | Checkpoint one agent (scrape + /chat save) |
| `tmux-agent-stop` | Stop one agent (/quit + capture resume-id) |
| `tmux-agent-start` | Start one agent (launch with --resume-id) |
| `tmux-agent-restore` | Restore one agent (banner detection + /chat load) |
| `tmux-checkpoint-all` | Checkpoint all idle agents |
| `tmux-restore-all` | Restore all agents at TUI prompt |
| `tmux-rolling-restart` | Full fleet restart cycle |

### Bell System (`bin/tmux/`)

| Script | Purpose |
|--------|---------|
| `tmux-bell` | Ring bell (called by stop hook via `$NEPTUNE_MEMORY_BELL`) |
| `tmux-bell-age` | Cron: advance heat color (yellow → red) |
| `tmux-bell-check` | Cron: fire pending bells when pane is idle |
| `tmux-bell-color` | Compute and apply color from active_mins |
| `tmux-bell-toggle` | Ack/un-ack a window's bell |
| `tmux-heat` | Show heat analytics for all windows |

### Diagnostics

| Script | Path | Purpose |
|--------|------|---------|
| `pane-has-agent` | `bin/tmux/` | Detect running kiro in a pane |
| `agent-state.sh` | `agent-bridge-for-slack/` | Fleet-wide state scan |
| `nm-session-list` | `bin/tmux/` | Cross-reference workspace.json ↔ tmux |
| `dispatch-status` | `bin/` | Show async dispatch queue state |

### Async Workers (`bin/`)

| Script | Purpose |
|--------|---------|
| `worker-loop` | Single-shot: claim → execute → done/fail |
| `worker-supervisor` | Long-running: poll queue, launch workers |
| `worker-install` | Cron setup for supervisor keep-alive |

## File Layout

```
~/.neptune-memory/
├── bin/                          # Deployed scripts
├── workspace.json                # Canonical agent registry
├── workspace.json.lock           # flock for atomic mutations
└── .lifecycle-active             # Sentinel during fleet operations

~/.local/state/tmux-bell/
├── win-N                         # Per-window bell state
├── pending-N                     # Bells waiting for idle pane
├── heat.log                      # 24h event log
├── color-bands                   # Custom color thresholds (optional)
└── snapshot/                     # Bell state snapshot (pre-restart)

~/agent-project-dir/
├── AGENTS.md                     # Agent identity and config
├── .kiro/                        # Kiro session state (one per directory!)
├── checkpoint-*.json             # Chat save checkpoints
├── tmux-scrape-*.txt             # Scrollback captures
├── .worker-lock                  # Headless task lock
└── .worker-output.log            # Headless task output
```
