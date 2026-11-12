# tmux-bell-system

Heat-tracked bell notifications for multi-agent tmux workspaces.

Agents ring a bell when they need attention. Window tabs light up yellow
and age through orange to red the longer you ignore them.

## Prerequisites

- tmux ≥ 3.2
- bash ≥ 4.4
- jq (JSON processor — `apt install jq` or `brew install jq`)
- `flock(1)` from util-linux, used by the launch and bell scripts
  (`lib-launch-command.sh`, `tmux-agent-start`, `tmux-agent-stop`,
  `tmux-bell-check` and others). Linux distributions ship it; stock macOS
  does not (`brew install flock`).

## Install

```bash
bin/tmux/install
```

Scripts are copied to `~/.neptune-memory/bin/` (`tmux-window-create` is
symlinked to the checkout so it can use the checkout's `.venv`), cron jobs are installed,
and `~/.neptune-memory/workspace.json` is created from a template (if
it doesn't exist).

Options:
- `--no-cron` — skip cron (for containers or CI)

Upgrade: `git pull && bin/tmux/install` (re-copies scripts, config untouched).

## How It Works

1. Agent completes work → stop hook calls `tmux-bell --now <window>`
2. Bell fires immediately (terminal bell + window-status-style set to yellow)
3. `tmux-bell-age` (cron, every 15 min) advances color: yellow → gold → orange → red
4. You visit the window → acknowledge with F-key double-tap or `tmux-bell-toggle <index>`

## Configuration

Edit `~/.neptune-memory/workspace.json`:

```json
{
  "bell": {
    "age_interval_minutes": 15
  }
}
```

The installer never overwrites this file after initial creation.

## Key Bindings (optional)

Source `tmux.conf.snippet` from your `~/.tmux.conf`:

```tmux
# After install, copy the snippet:
#   cp ~/NeptuneMemory/bin/tmux/tmux.conf.snippet ~/.neptune-memory/tmux-bell.conf
source-file ~/.neptune-memory/tmux-bell.conf
```

Or copy the bindings directly. F1–F10 navigate to windows 0–9;
double-tap the current window's key to acknowledge the bell.
F12 acknowledges the current window regardless of index.

> **Note:** `bind -n` captures keys globally (no prefix). If you use
> nested tmux sessions, these will intercept in the outer session.

## Scripts

| Script | Purpose |
|--------|---------|
| `tmux-bell` | Ring the bell (called by agents via `$NEPTUNE_MEMORY_BELL`) |
| `tmux-bell-real` | Send terminal bell + write state (30s debounce) |
| `tmux-bell-age` | Cron: advance heat color, prune stale state |
| `tmux-bell-check` | Cron: fire pending bells when pane is idle |
| `tmux-bell-color` | Compute and apply color from active_mins |
| `tmux-bell-toggle` | Ack/unack a window (clear/restore color) |
| `tmux-heat` | Show heat analytics for all windows (`--ctx`: context level, live or stored at park/stop) |
| `tmux-setup` | Create tmux session from workspace.json |
| `tmux-window-create` | Create a workspace window with durable identity (`@nm_id`) and graph identity (`agent_iri`; registration failure exits non-zero) |
| `tmux-window-remove` | Remove a window and its workspace.json entry |
| `tmux-window-park` | Park an agent: `/context` (level stored by `nm-agent-context`), /quit, capture resume-id, remove window |
| `tmux-window-resume` | Resume a parked agent from workspace.json resume-id |
| `tmux-tag-windows` | One-shot: set `@nm_id` on existing windows from workspace.json |
| `pane-has-agent` | Detect whether a pane has a running kiro agent |
| `tmux-agent-checkpoint` | Checkpoint one agent: scrape + prompt text + `/chat save` |
| `tmux-agent-stop` | Stop one agent: `/context` (level stored by `nm-agent-context`), /quit + capture resume-id to workspace.json |
| `nm-agent-context` | Per-agent context level at park/stop, `~/.local/state/nm-agent-context/<id>.json` (not workspace.json); `list` shows parked agents |
| `tmux-agent-start` | Start one agent: launch with `--resume-id` from workspace.json |
| `tmux-agent-restore` | Restore one agent: welcome banner detection + `/chat load` if needed |
| `tmux-checkpoint-all` | Checkpoint all idle agents in the fleet |
| `tmux-restore-all` | Restore context for all agents at TUI prompt |
| `tmux-rolling-restart` | Full fleet restart: checkpoint → stop → start → restore cycle |

## Window Identity (`@nm_id`)

Each tmux window has a durable identity stored as the tmux user option
`@nm_id`. This ID (e.g., `W307`) is defined in workspace.json (the `id`
field) and set on the tmux window at creation time.

**Why:** Bell state files are keyed by `@nm_id` instead of window index.
Window indices change on park/remove/sort; `@nm_id` travels with the
window object and survives all tmux operations.

**How it's maintained:**

| Operation | @nm_id handling |
|-----------|----------------|
| `tmux-setup-v3.sh` (reboot) | Sets `@nm_id` from workspace.json `id` field |
| `tmux-window-create` | Sets `@nm_id` from `--id` arg or auto-generated |
| `tmux-window-park` → `tmux-window-resume` | Park kills window; resume calls window-create which re-sets @nm_id |
| `tmux-agent-stop` / `tmux-agent-start` | No effect — window survives, @nm_id preserved |
| `tmux swap-window` / `tmux move-window` | @nm_id travels with window (tmux user options are per-window-object) |
| `install` | Runs `tmux-tag-windows` to fill in missing @nm_id on existing windows |

**Fallback:** When `@nm_id` is not set (manually created windows), bell
scripts fall back to index-based keying — the pre-existing behavior.

**Workspace.json `id` field:** Each window entry MUST have an `id` field
with a unique, filesystem-safe value matching `^[A-Za-z0-9_.-]+$`. The
`install` script and `tmux-setup-v3.sh` read this field to set `@nm_id`.

## Rules

- **Each agent MUST have its own directory.** Two kiro agents sharing a
  directory clobber each other's `.kiro/run/` session state (context,
  resume-id, MCP config), causing silent data loss and session corruption.
  `tmux-window-create` enforces this — it rejects a directory already used
  by an active (non-parked) window. For review agents, create a sibling
  directory (e.g., `~/project-review` alongside `~/project`).
- **Never use `tmux kill-window` or `tmux new-window` directly** — use
  `tmux-window-remove` and `tmux-window-create` to keep workspace.json
  in sync and clean up processes.
- **Use `--resume-id {UUID}`**, not bare `--resume` (25% miss rate).

## Heat Color Ramp

| Minutes waiting | Color |
|----------------|-------|
| 0–29 | Yellow (just belled) |
| 30–89 | Gold |
| 90–239 | Orange |
| 240–479 | Dark orange |
| 480–959 | Red-orange |
| 960+ | Red |

Configurable via `~/.local/state/tmux-bell/color-bands` (whitespace-delimited:
threshold bg fg per line).

## Advanced: Split Windows

To create a window with split panes, add `splits` and `panes`:

```json
{
  "label": "dashboard",
  "directory": "~",
  "splits": ["-v -l 36"],
  "panes": [
    { "command": "kiro" },
    { "command": null }
  ]
}
```

`splits` is an array of tmux split-window flags (one per additional pane).
`panes` lists the command for each pane (first pane is the original, rest match splits).

## Testing

```bash
bin/tmux/run-tests-safe.sh all
```

Runs in an isolated tmux server. Never touches your live session.

Retired: the one-time fill script for `agent_iri`/`scope_id` (it found agents by name).
