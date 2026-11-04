# tmux-bell-system Design Document

## Overview

Heat-tracked bell notifications for multi-agent tmux workspaces. Agents
ring a bell when they need attention. Window tabs light up yellow and age
through orange to red the longer completed work goes unacknowledged.

## Problem Statement

Running many AI agents in parallel creates an attention management problem.
Agents complete work at unpredictable times. Without signaling, the human
must poll each window manually — O(n) per check cycle. With 30+ windows,
this is unsustainable.

## Design Principles

1. **Active-time heat, not wall-clock.** Colors deepen only when the user
   has had tmux input within the last 5 minutes. Overnight or idle periods
   do not advance the ramp. Measures *conscious deferral*, not elapsed time.

2. **Immediate bell on completion.** The stop hook calls `tmux-bell --now`
   which fires the bell immediately. No deferred/pending mechanism needed
   because the stop hook only runs after the agent is done.

3. **Toggle, not dismiss.** F-key double-tap toggles between acked (no
   color) and unacked (restore heat color). Visiting a window clears tmux's
   native bell flag, but heat color persists — the user explicitly acks via
   F-key when they've addressed the work.

4. **Gradual ramp.** Six color bands give a visual gradient from "just
   arrived" (bright yellow) to "long overdue" (red). The 15-minute cron
   cadence provides a slow, non-distracting progression.

5. **New bell resets heat.** `active_mins` resets to 0 on each new bell.
   Heat measures time since the *last* bell, not cumulative time.

## Architecture

```
Agent completes work
  → stop hook calls $NEPTUNE_MEMORY_BELL --now <window_index>
    → tmux-bell-real sends \a to pane TTY
    → writes win-N state (bell_epoch, acked=0, active_mins=0)
    → tmux-bell-color applies yellow background
    → heat.log event recorded

Cron (every 15min):
  → tmux-bell-age increments active_mins (idle guard: skips if no input for 5min)
    → tmux-bell-color shifts color toward red
    → prunes stale win-N files for closed windows

User presses F12 (or double-taps F-key on current window):
  → tmux-bell-toggle acks → color clears
  → press again → un-ack → resets to fresh yellow
```

### Components

| Component | Role |
|-----------|------|
| **tmux-bell** | Entry point: `--now` fires immediately, else writes pending marker |
| **tmux-bell-real** | Send terminal bell to pane TTY, write state, apply color (30s debounce) |
| **tmux-bell-age** | Cron (15min): advance heat counters, prune stale state, truncate logs |
| **tmux-bell-color** | Map active_mins → terminal color (6-band configurable ramp) |
| **tmux-bell-toggle** | F-key: ack/un-ack bell state; creates fresh bell if no state exists |
| **tmux-heat** | Query heat state for all windows (analytics) |
| **tmux-setup** | Create tmux session from workspace.json |
| **install** | Idempotent: copies scripts to ~/.neptune-memory/bin/, workspace.json, cron |
| **tmux-bell-check** | Cron (1min): fires pending bells when pane shows idle prompt |
| **lib-pane-idle.sh** | Sourced: `_pane_is_idle` — the one "is this agent pane idle?" test (bell-check, bell-toggle) |

## Heat Color Ramp

Default bands (doubled for 30+ window workspaces):

| Minutes | Color | Code | Foreground |
|---------|-------|------|------------|
| 0–29 | Yellow | 226 | black |
| 30–89 | Gold | 220 | black |
| 90–239 | Orange | 214 | black |
| 240–479 | Dark orange | 208 | black |
| 480–959 | Red-orange | 202 | colour226 (yellow) |
| 960+ | Red | 196 | colour226 (yellow) |

### Custom Bands

Drop a file at `${XDG_STATE_HOME}/tmux-bell/color-bands`:

```
# min_minutes  bg_color  fg_color
# First match wins (check top-down, highest threshold first)
960 196 colour226
480 202 colour226
240 208 black
90  214 black
30  220 black
0   226 black
```

## State Files

All state in `${XDG_STATE_HOME:-~/.local/state}/tmux-bell/`:

| File | Format | Purpose |
|------|--------|---------|
| `win-N` | `key=value` lines | Per-window: bell_epoch, acked, active_mins |
| `pending-N` | unix timestamp | Bell waiting for idle pane (fired by tmux-bell-check) |
| `heat.log` | `<timestamp> <id>` | Full-resolution events (truncated to 24h) |
| `heat.log.lock` | flock file | Concurrent access protection |
| `heat-daily.log` | `<hour> <id> <count>` | Hourly rollup (retained 30 days) |
| `color-bands` | whitespace-delimited | Optional custom color thresholds |

## Environment Variables

| Variable | Default | Used by | Purpose |
|----------|---------|---------|---------|
| `TMUX_BELL_SESSION` | `work` | all scripts | tmux session name to target |
| `NEPTUNE_MEMORY_WORKSPACE` | `~/.neptune-memory/workspace.json` | tmux-bell, tmux-bell-age, tmux-heat, tmux-setup | Path to workspace config |
| `NEPTUNE_MEMORY_BELL` | (not set) | stop hook | Path to tmux-bell script; set in workspace.json command template |
| `TMUX_BELL_EXCLUDE` | (empty) | tmux-bell, tmux-bell-real | Comma-separated window indices to skip |
| `XDG_STATE_HOME` | `~/.local/state` | all scripts | Base directory for state files |
| `KIRO_DELAY` | `5` | tmux-setup | Seconds between window command launches |

## Design Decisions

1. **Bell state as files, not tmux variables** — survives tmux server restart, queryable by external tools
2. **Cron for aging, not a daemon** — simpler, no process management, survives crashes
3. **Immediate bell via stop hook** — the stop hook knows the agent is done; no idle detection needed
4. **PATH shim for test isolation** — intercepts all tmux calls, forces isolated socket
5. **Workspace.json as config** — one file to backup, version, or share
6. **Copy to ~/.neptune-memory/bin/** — isolates running agents from in-flight development; `git pull && install` to upgrade
7. **Key bindings opt-in** — copy-paste from README, installer never touches ~/.tmux.conf
8. **Durable window identity via @nm_id** — tmux window indices are fragile (change on swap/move/insert/renumber). Heat tracking needs a stable identifier that travels with the window. A tmux user option (`@nm_id`) is set at creation time and follows the window through all position changes. Resolution order: `@nm_id` → workspace.json label match → no logging.
9. **Workspace.json writes under flock** — `tmux-window-create` and `tmux-window-remove` use `flock` on `${WORKSPACE}.lock` to prevent TOCTOU races on concurrent invocation. Lock is held through the full create-or-rollback operation.
10. **JSON-first ordering** — `tmux-window-create` writes workspace.json before creating the tmux window (rollback on failure). `tmux-window-remove` writes workspace.json before killing the window. This ensures the config file is never missing an entry for a live window.

## Constraints

- MUST NOT affect the live tmux session during tests
- MUST be idempotent (install can be re-run safely)
- MUST work with tmux >= 3.2 and bash >= 4.4
- All state writes use atomic tmp+mv pattern
- All scripts set umask 077 when writing files
- All arithmetic validates numeric input from state files
- Tests MUST NOT manipulate crontab or trigger endpoint protection

## Idle Guard (tmux-bell-age)

Before incrementing counters, checks `#{client_activity}` — the epoch
of the last tmux keypress. If idle ≥ 5 minutes, exits without advancing
any clocks. This prevents heat from accumulating overnight or during
meetings.

## Debounce (tmux-bell-real)

Skips re-belling a window if it was belled within the last 30 seconds
and hasn't been acked. Prevents rapid-fire bells from agents that
produce multiple stop-hook events in quick succession.

---

## Installation & Configuration

### Prerequisites

- tmux ≥ 3.2
- bash ≥ 4.4
- jq (install fails fast if missing)
- crontab (optional — skipped with `--no-cron`)

### Install

```bash
bin/tmux/install                    # full install
bin/tmux/install --no-cron          # skip cron (containers, CI)
```

Steps:
1. Check prerequisites (jq, tmux; warn if no crontab)
2. Copy scripts to `~/.neptune-memory/bin/`
3. Create `~/.neptune-memory/workspace.json` from template (if missing)
4. Install cron jobs: `tmux-bell-age` every N minutes, `tmux-bell-check` every minute

### File Layout

```
~/.neptune-memory/
├── bin/                     # Deployed bell scripts
│   ├── tmux-bell
│   ├── tmux-bell-age
│   ├── tmux-bell-check
│   ├── tmux-bell-color
│   ├── tmux-bell-real
│   ├── tmux-bell-toggle
│   ├── tmux-heat
│   └── tmux-setup
└── workspace.json          # User's workspace config (never overwritten)

${XDG_STATE_HOME:-~/.local/state}/tmux-bell/
├── win-N                   # Per-window state
├── heat.log                # Event log (24h)
├── heat.log.lock           # flock file
├── heat-daily.log          # Hourly rollup (30 days)
└── color-bands             # Optional custom thresholds
```

### workspace.json Lifecycle

- **First install**: created from template, chmod 600
- **Subsequent installs**: validated (schema check), never overwritten
- **tmux-setup**: reads it to create the session

### Script Resolution

All scripts find siblings via their own location:

```bash
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
"$SCRIPT_DIR"/tmux-bell-color "$idx"
```

After copy to `~/.neptune-memory/bin/`, all siblings are co-located.

### Key Bindings (opt-in)

Not installed. Copy from `README.md` or `tmux.conf.snippet` into `~/.tmux.conf`:

- **F12**: toggle bell ack on current window
- **F1–F10**: go to window; double-tap = toggle ack
- **Shift/Ctrl+F1–F10**: windows 10–29

### Configuration Safety

| File | Created by | Updated by | User-editable |
|------|-----------|-----------|---------------|
| workspace.json | install (once) | user manually | ✅ Never overwritten |
| crontab | install | install (idempotent) | ⚠️ Bell entry replaced; others preserved |
| ~/.tmux.conf | user | user (copy-paste) | ✅ Installer never touches it |

---

## Testing

```bash
bin/tmux/run-tests-safe.sh          # all tests (81 assertions)
bin/tmux/run-tests-safe.sh bell     # just the entry point
bin/tmux/run-tests-safe.sh bell-color  # just the color ramp
```

Tests run in an isolated tmux server (PATH shim + dedicated socket).
Never touches the live session, crontab, or real state directory.

---

## Amendment: Dispatch Coloration & Heat-Map Integration (v2.30.0)

Shipping regrets from v2.29.0 fixed. Dispatch-to-heat-map integration
was absent: dispatched windows had no visual indicator, toggle could
corrupt state during dispatch, and prompt text on the agent pane caused
silent failures.

### Formal Models

Two TLA+ models verify correctness:

| Model | Scope | States | Invariants |
|-------|-------|--------|------------|
| StagingPool_v1.tla | Dispatch pool lifecycle | 44M | 6 safety + liveness |
| BellHeatMap_v1.tla | Heat-map + dispatch + human-active + turn origin | 1,658,944 distinct (safety cfg) | 8 (3 baseline + 2 dispatch + 1 human-active + D7 + D8) + liveness (HeatResumesAfterClear, EveryTurnRings) |

**BellHeatMap_v1 invariants:**

*Baseline (heat-map without dispatch):*
- **AckedMeansNoHeat**: acked + no dispatch ⇒ applied_color = "default"
- **NoStateMeansDefault**: no state file + no dispatch ⇒ applied_color = "default"
- **HeatOnlyWhenUnacked**: heat color ⇒ has_state ∧ acked=0

*Dispatch extension:*
- **DispatchColorStable**: dispatch active ⇒ applied_color ∈ {dispatch_live, dispatch_parked}
- **NoDoubleColor**: heat color ⇒ dispatch = "none"

*Human-active:*
- **HumanActiveImpliesNoDispatch**: human_active color ⇒ dispatch = "none"

*Dispatch lands clear:*
- **DispatchLandsClear (D7)**: dispatch ≠ "none" ⇒ no unacked bell
- **DispatchedTurnLandsClear (D8)**: a landed dispatch with no human action
  since (ghost variable `landed`) ⇒ no unacked bell.
  `origin` (the `origin=` line in `win-{nm_id}`) is set by DispatchSet and
  kept across DispatchClear, because the dispatched turn's stop hook can
  fire after swap-back. Only a human action resets it: F12 un-ack, or a
  prompt submitted while the window is current in an attached client with
  fresh `#{client_activity}`.

*Liveness:*
- **HeatResumesAfterClear**: After DispatchClear, if acked=0, BellAge eventually restores heat on next tick

### Dispatch Coloration

Dispatched windows display a distinctive color that overrides the heat ramp:

| Mode | Background | Foreground | Contrast |
|------|-----------|------------|----------|
| Live dispatched | colour24 (dark teal-blue, #005f87) | colour159 (light cyan, #afffff) | AAA (12.4:1) |
| Parked dispatched | colour97 (medium purple, #875faf) | colour231 (white, #ffffff) | AAA (7.2:1) |

**Mechanism:**

1. `tmux-dispatch-task` sets `@dispatch` window option ("live" or "parked")
   and applies the dispatch color via `window-status-style`.
2. `tmux-bell-color` checks `@dispatch` — if set, exits without touching
   color. This prevents BellAge and BellReal from overwriting dispatch color.
3. `tmux-swap-back` unsets `@dispatch` and runs `set-option -u` on both
   style options, reverting to tmux default. Heat resumes on the next
   BellAge tick (if acked=0) or stays default (if acked=1).

**DispatchClear always goes to default.** The `set-option -u` removes the
custom style unconditionally — it does not check acked state or restore
the previous heat color. This matches the TLA+ model where DispatchClear
sets applied_color = "default" for all states.

### Toggle Lockout During Dispatch

F12 (bell-toggle) is locked out when `@dispatch` is active. The user has
no direct control during dispatch — it is a one-way mirror. This prevents:
- Accidental ack that would suppress heat-map resume after dispatch ends
- State file mutations that could confuse the dispatch lifecycle

**Implementation:** bell-toggle reads `@dispatch` via `tmux show-option -v`.
If non-empty, exits 0 silently.

**Model:** All three Toggle actions (ToggleAck, ToggleUnack, ToggleNoState)
have `dispatch[w] = "none"` as a precondition.

### F12 Clears Human-Active (ESC recovery)

F12 (bell-toggle) is NOT locked out during human-active. When the user
presses F12 while `@agent_state=human-active` is set, bell-toggle:
1. Clears `@agent_state` and unsets green style
2. Proceeds with normal toggle (writes ack state)
3. bell-color applies the correct heat-map color (or default if acked)

This handles the ESC-cancel case: kiro-cli's ESC aborts the turn
without firing the stop hook, leaving green stuck. F12 lets the user
manually clear it. Additionally, `bell-check` (1-minute cron) detects
idle prompts with stale `@agent_state` and clears them automatically
as a self-healing backstop.

### Prompt Text EBUSY

When the agent pane has text on the prompt (human typing, debug output),
dispatch must not steal the pane — pasting the task instruction would
corrupt the existing text.

**Detection:** `tmux-dispatch-task` captures the prompt line and checks
for non-prompt content. If text is present, exits with code 6.

**Worker-loop handling:** Exit code 6 maps to `blocked` status with
outcome "prompt text present (EBUSY)". The task stays in the queue for
retry on the next supervisor tick.

**Model:** This maps to the `agent_ready = FALSE` precondition on
DispatchSet in StagingPool_v1.tla.

### HUMAN-ACTIVE Color

When a human submits a prompt, the window tab turns dark green to indicate
the agent is working. This is a system-managed color — not changeable by
F12 toggle (same lockout pattern as dispatch).

| State | Background | Foreground |
|-------|-----------|------------|
| Human-active | colour28 (#008700 dark green) | colour231 (white) |

**Mechanism:**

1. `hooks/userPromptSubmit` (prompt hook): finds pane via parent PID
   walk (`TMUX_PANE` may not be in hook env), sets `@agent_state=human-active`
   window option, applies green style. Skipped during dispatch
   (`@dispatch` takes priority).
2. `tmux-bell-color` checks `@agent_state` — if set, exits without
   touching color (same pattern as `@dispatch` guard).
3. `hooks/stop` (stop hook): clears `@agent_state`, unsets green style,
   calls `tmux-bell-color` directly to apply correct heat color. Bell
   fires → fresh yellow (active_mins=0). This runs on every stop path that
   ends the agent's turn, including kiro-cli V3 Stops that carry no response.

### Which hook runs end a turn (v2.39.12)

Both hooks touch a window only through `tmux_pane.owned_pane()`: the pane's
process must be an ancestor with exactly one agent session between. That
excludes pool workers that inherited another pane's `TMUX_PANE` and headless
kiro runs nested in an agent's shell. It does not exclude a hook
script run by the agent's own tool subprocess, or a subagent in the same
engine: both sit under the pane's one session.

The **turn owner** does. kiro-cli spawns hooks directly from its engine
(V3: the kas `node`/`bun` process; V2: `kiro-cli-chat`), so a turn's
userPromptSubmit and Stop share one parent PID (observed live on kiro-cli
2.27.1, 2.30 and 2.31; V2 by its process model). Claude Code runs a hook
command through `sh`, and setup's command ends in `|| exit 1`, so `sh` forks
Python and the hook's parent is a new `sh` each time (observed live on
2.1.308: `python3 <- sh <- claude`). That command therefore
passes the engine as `NEPTUNE_MEMORY_ENGINE_PID=$PPID`, which the hook takes
when it names its parent or grandparent (`tmux_pane._engine_id`).
userPromptSubmit records `<engine pid>:<start time>` as the pane option
`@nm_turn_owner` (`claim_turn`);
Stop does nothing when `owns_turn` says another live process owns the turn.

| Stop from | `owns_turn` | Result |
|---|---|---|
| The agent ending its turn (any session: `/chat new` keeps the engine) | True | ring, clear green, Episode |
| A tool subprocess running `hooks/stop` (any shell: zsh, bash, sh, python) while the agent lives | False | nothing: no ring, green kept, the saved prompt (`last-prompt-<session>.json`) kept |
| Pane with no record (pre-upgrade, until next prompt); tmux unreadable; recorded engine dead or unprovable (restarted since its last prompt; no /proc) | None | as before (fail open) |

`claim_turn` replaces a live record only from the same engine, so a tool
subprocess running `hooks/userPromptSubmit` cannot take a live pane over;
a dead or unprovable record is replaced by the next prompt. The record is
a pane option and follows the pane through window swaps.

Subagents are not distinguished: live, they fire neither userPromptSubmit
nor Stop (2.27.1, 2.30, 2.31; default and orchestrator roles). A Stop with
no readable V3 turn therefore ends the turn (clears and rings) and only
keeps the saved prompt.

Agent hook commands must keep exec'ing the hook (the engine's `sh -c` with a
single command does), or pass the engine as `NEPTUNE_MEMORY_ENGINE_PID`, as
setup's Claude Code commands do. A wrapper that forks without it gives each
hook its own short-lived parent. Every Stop then reads as unknown and fails
open, and a Stop that runs while another hook's `sh` is still alive (a
message typed during the turn: its userPromptSubmit runs at once) reads as
False and returns before it captures the turn.

### Missed-bell backstop (v2.39.12)

A turn whose Stop hook never rings — a crashed hook, an unreadable session
log, a Stop that does not match the turn owner — must not leave the agent
idle and unrung for days. userPromptSubmit stamps `turn-<nm_id>` (epoch,
0600, written atomically) for the pane's window unless this engine is a
proven non-owner (an unprovable owner fails open and stamps); only the hook
writes it. The cron keeps its first idle
sighting of that turn in `turn-idle-<nm_id>` (`<turn_ts> <idle_ts>`; a
sighting of another turn is void); only the cron writes it. On each tick,
for a non-dispatched pane that reads idle (below):

| `turn-<key>` | `bell_epoch` | Action |
|---|---|---|
| turn start only | older than turn start | record now as the first idle sighting |
| turn start + idle sighting, < grace ago | older | wait (the Stop hook rings first) |
| turn start + idle sighting, ≥ grace ago | older | ring once (`tmux-bell-real`) |
| any | > turn start (Stop, F12 or cron rang) | remove markers |
| any | F12 ack (window cleared) | tmux-bell-toggle removes markers: a seen window is not re-rung |
| any | state has `origin=dispatch` (dispatched turn, v2.39.12) | remove markers |

The markers are removed only after `bell_epoch` has moved past the turn
start, so a ring `tmux-bell-real` skipped (lock timeout) is retried next
tick. Markers of windows that no longer exist are swept. Windows without
`@nm_id` get no stamp (an index is not unique across sessions). A Stop that
finishes later than the grace rings a second time. Only the turn owner
stamps (a tool subprocess running userPromptSubmit schedules no bell). A turn
open when dispatch began is rung after dispatch clears, if still unrung.

A working pane drops a recorded idle sighting, so grace restarts at the next
real idle. Grace (`TMUX_BELL_TURN_GRACE`, default 120 s, floor 30 s) counts
from idleness, so it always outlasts `tmux-bell-real`'s 30 s debounce, and only an idle pane is ever
rung. The old working→idle backstop stays, but it skips the steady state
(`acked=0` after every prompt). Model: `features/tlaplus/BellHeatMap_v1.tla`,
liveness `EveryTurnRings` — holds with `BackstopEnabled = TRUE`, fails with
`BellHeatMap_v1_nobackstop.cfg`.

### Idle detection (v2.39.12)

`tmux-bell-check` and `tmux-bell-toggle` used to treat any `ask a question`
or `!>` text anywhere in a capture as an idle prompt. The visible pane is
mostly the agent's own output, and that output often contains the text: an
agent polling another window with `grep 'ask a question'`, a pasted message,
a test fixture. A working agent then read as idle, so every minute the cron
cleared its green and, when a working marker existed, rang it.

`lib-pane-idle.sh` reads only the TUI input line: the last line starting with
`›` among the bottom 15 non-empty lines. It must read exactly the
placeholder, and every line below it must be a `/command` hint (`/sessions
to resume · /copy to clipboard`, the only trailer seen fleet-wide) or popup
row (`/command  description`). Text after the placeholder on the input line
itself is allowed (planner/tangent modes append a hint there); typed text
never contains `↵`. A reworded prompt would silently stop bells, so
`test/test_110_integration_kiro_cli.py` (Fargate shard 10b) runs the real
`_pane_is_idle` against a live kiro-cli prompt and fails on drift;
`test-pane-idle.sh` also pins it against `tui.js` where one exists. Typed text, `Kiro is working`, or any other line below — tool
output, a y/n approval, an echoed copy of the idle prompt above live output
— is not idle. Captures use `capture-pane -J`, so a narrow pane's wrapped
input line arrives as one line.

| Input line | Meaning |
|---|---|
| `›  ask a question or describe a task ↵` | idle |
| `›  Kiro is working · 2m 3s · Type to steer · …` | working |
| `› <typed text>` | a human is typing: not idle |

Classic (non-TUI) mode is idle only when its last non-empty line is the `!>`
prompt. ESC-cancel recovery is unchanged: the input line returns to the
placeholder, and the backstop clears the stale green within a minute.

**State restore on dispatch clear:** `tmux-swap-back` calls `bell-color`
after unsetting `@dispatch`. bell-color reads `acked` + `active_mins`
from the state file and applies the correct heat band (or default if
acked). No saved-color variable needed — the state file IS the saved
state.

**Color priority stack (highest wins):**

1. Dispatch (live/parked) — `@dispatch` window option
2. Human-active — `@agent_state` window option
3. Heat ramp (yellow→red) — from state file
4. Default (no color) — acked or no state

### Security: Slot Info Files

Staging slot info files (`${STAGING_LOCK}/info`) contain worker PID,
task ID, pane ID, and staging session name. Both info file writes
(early-EOF and full) now `chmod 0600` after atomic mv.

### Design Decisions (addendum)

11. **Dispatch color via @dispatch window option** — a tmux user option
    (`@dispatch`) flags the window as dispatched. Bell-color and
    bell-toggle read it to skip their normal behavior. This is the same
    pattern as `@nm_id` for durable window identity — user options survive
    window moves and swaps. They stay with the window, not the pane:
    break-pane takes the agent's window (and `@nm_id`) to staging, so
    tmux-dispatch-task copies `@nm_id` onto the placeholder.
12. **Toggle lockout, not toggle-and-restore** — blocking toggle during
    dispatch is simpler and safer than letting toggle write state and
    trying to restore dispatch color. The one-way mirror metaphor is
    clean: no user interaction with the window during dispatch.
13. **EBUSY as exit code 6** — distinct from other dispatch failures
    (staging busy = blocked, crash = failed). Exit 6 is retryable.
14. **DispatchClear to default, not conditional** — the real code does
    `set-option -u` which always unsets. Trying to conditionally restore
    heat color at clear time would require reading the state file during
    swap-back, adding complexity and a race condition. Let BellAge handle
    it on the next tick.

### Integration Tests (addendum)

| Test ID | Description |
|---------|-------------|
| GD-INT-15 | Double ESC latch: second ESC within window does not re-cancel |
| GD-INT-17 | ESC/done race: ESC arrives after task completes, no double-swap |
| GD-INT-18 | Prompt text EBUSY: dispatch rejected with exit 6 when prompt has text |

### Constraints (addendum)

- bell-toggle MUST NOT apply color when @dispatch is set. When @agent_state is set, bell-toggle MUST clear it before proceeding (ESC recovery).
- bell-color MUST exit without applying color when @dispatch is set
- tmux-bell and tmux-bell-real MUST NOT bell or write bell state when @dispatch is set, and tmux-bell-real MUST NOT when the state has origin=dispatch (BellHeatMap_v1 D7, D8)
- Every bell-state writer MUST keep an origin=dispatch line unless the write is a human action (F12 un-ack, human prompt)
- tmux-dispatch-task MUST write origin=dispatch in the same flock as the EBUSY bell check, and remove it if the dispatch fails before the prompt is sent
- tmux-dispatch-task MUST refuse (EBUSY) while a bell is owed to the human: a pending-{idx} file, or an open turn-{nm_id} on a window whose origin is human
- Dispatch color MUST have ≥ AAA contrast ratio (WCAG 2.1 Level AAA)
- Staging slot info files MUST be chmod 0600
- EBUSY (exit 6) MUST map to blocked, not failed
