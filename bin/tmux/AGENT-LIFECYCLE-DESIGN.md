# Agent Lifecycle Operations — Design

## Problem

Managing a fleet of ~50 kiro-cli agents in tmux requires four
mechanical operations that are currently manual:

1. **Checkpoint all agents** before a planned restart, reboot, or sign-in expiry
2. **Stop all agents** gracefully (capturing resume-ids for later restart)
3. **Start agents** after a reboot or code update
4. **Restore context** after agents have been (re)started

Today these are done by hand, one agent at a time, following the
checkpoint procedure. With 50 agents at ~2 minutes
each, a full cycle takes ~100 minutes of mechanical work.

## Use Cases

These four actions compose differently for each scenario:

| Scenario | Actions | Notes |
|----------|---------|-------|
| **Pre-reboot checkpoint** | checkpoint all | Save state before machine goes down |
| **Post-reboot restore** | start all → restore all | tmux-setup created windows; agents need launch + context |
| **Rolling restart** (code update) | for each: checkpoint → stop → start → restore | One at a time, staggered, skip active agents |
| **Selective restart** | checkpoint one → stop → start → restore | Single agent that's misbehaving |
| **Pre-sign-in-expiry checkpoint** | checkpoint all | Same as pre-reboot — credentials expire, save state |
| **Park agent** | checkpoint → stop → remove window | Existing tmux-window-park does stop+remove; checkpoint is the new addition |
| **Resume parked agent** | tmux-window-resume → restore | Existing tmux-window-resume handles window creation + launch |

The four actions are independently useful. The scripts that compose
them (rolling-restart, checkpoint-all, restore-all) are thin loops.

## Relationship to Existing Scripts

The lifecycle actions are built on top of existing primitives, not
replacements for them.

### Existing infrastructure (unchanged)

| Script | Role | Used by lifecycle actions |
|--------|------|--------------------------|
| `tmux-window-park` | /quit → capture resume-id → write workspace.json → kill window → renumber | stop extracts its /quit + resume-id capture pattern |
| `tmux-window-resume` | Read parked entry → auto-resolve --after → delegate to tmux-window-create | Used directly for post-park resume |
| `tmux-window-create` | Create window + workspace.json entry, minting its `session_id` (flock, atomic+fsync, rollback on failure). Handles --resume-id, --resume, --start. Without a launch (--parked, no --start) it deploys the run dir with the `commands.kiro` bin/setup step after the flock, and rolls the entry back if that fails. Clears `parked` on reuse. | start delegates to this for post-reboot case (window doesn't exist yet) |
| `tmux-window-remove` | Write workspace.json → kill process tree → kill window → renumber (all under flock) | Not used by lifecycle (stop keeps the window) |
| `tmux-setup` | Cold start: create entire session from workspace.json. Skips parked entries. Staggered launch. | Post-reboot creates windows; lifecycle start/restore follow |
| `pane-has-agent` | BFS /proc agent detection (shell + Python versions) | All actions use for idle/alive detection |
| `agent-state.sh` | Fleet-wide state scan (active/idle/dead) | rolling-restart uses for initial classify |
| `nm-session-list` | Cross-reference workspace.json with live tmux windows | Diagnostic |

### What stop borrows from tmux-window-park

tmux-window-park (PARK-RESUME-DESIGN.md) does five things:
1. Idle check (prompt `›` + `ask a question|Type to steer`)
2. Send `/quit`
3. Capture resume-id (ANSI-stripped, UUID-36 regex from pane output)
4. Write resume-id + `parked: true` to workspace.json (atomic under flock)
5. Kill process tree + window + renumber

Stop needs 1–3 and a variant of 4 (write `resume_id` but NOT
`parked: true` — the window stays alive at a shell prompt). Stop
does NOT do step 5. The /quit and resume-id capture code can be
factored into a shared helper, or stop can inline the same pattern.

### What start borrows from tmux-window-create

tmux-window-create handles:
- workspace.json entry creation/update (atomic under flock, rollback)
- tmux window creation + positioning (--after, swap-bubble)
- Command template substitution (${AGENT})
- --resume-id appended to command
- @nm_id durable identity

For rolling restart (window already exists at shell prompt), start
does NOT need window creation. It needs:
- Read resume-id + directory from workspace.json
- Build command from `.commands.kiro` template (same substitution as tmux-window-create)
- Append --resume-id (same logic as tmux-window-create lines 155-163)
- Paste + Enter via load-buffer

For post-reboot (tmux-setup already created windows), start fills the
same role — the window exists but has no agent running.

### How named workers interact (NAMED-WORKERS-DESIGN.md)

Named workers are parked agents dispatched headlessly by the
supervisor. The key interactions with lifecycle:

1. **`parked` semantics:** `parked: true` means "no tmux window."
   It does NOT mean idle — a parked agent may be running a headless
   task. The `.worker-lock` file distinguishes idle from busy.

2. **resume-id lifecycle:** Park captures resume-id. Both
   tmux-window-resume and worker-loop consume it. Worker-loop does
   NOT produce a new resume-id (headless kiro doesn't print one).
   To refresh: resume to tmux → interact → park again.

3. **Concurrency guards:** `.worker-lock` prevents two headless
   tasks on the same worker. `parked` check prevents headless
   dispatch to a live tmux agent. Rolling restart should check
   `.worker-lock` before stopping a recently-unparked agent.

4. **Rolling restart skips parked agents.** Parked agents have no
   tmux window — nothing to checkpoint/stop/start/restore. A parked
   dispatch does NOT run `bin/setup`: a parked agent runs the
   `neptune-memory/` copy deployed into its run dir when it was created
   (tmux-window-create) or last launched. To give it new code,
   resume it or re-run `bin/setup --target DIR`.

## workspace.json Locking

All existing scripts that mutate workspace.json (`tmux-window-create`,
`tmux-window-remove`, `tmux-window-park`, `tmux-window-resume`) acquire
an exclusive flock on `${WORKSPACE}.lock` for the duration of their
mutation. This prevents TOCTOU races on concurrent invocations.

The lifecycle actions follow the same discipline:

- **stop** acquires flock for the atomic `resume_id` write (same as
  tmux-window-park). Held only for the JSON read-modify-write, NOT
  for the /quit wait or resume-id capture.
- **start** reads workspace.json for resume-id and directory. Uses a
  shared (read) flock for the read, matching the pattern in
  NAMED-WORKERS-DESIGN.md (`_lookup_named_worker` uses `LOCK_SH`).
- **checkpoint** and **restore** do not touch workspace.json — no
  lock needed.

**The composition loops (rolling-restart, checkpoint-all, restore-all)
do NOT hold the lock across the entire run.** Each inner action
acquires and releases the lock for its own workspace.json access.
This ensures that concurrent operations (human running
tmux-window-create, supervisor dispatching named workers, another
agent calling tmux-window-park) are not blocked for the full
duration of a fleet-wide operation.

## Preconditions

### Global gitignore

Checkpoint files, scrapes, and prompt-text files live in each agent's
project CWD (where `/chat save` writes by default). These MUST NOT
be accidentally committed. The lifecycle scripts check for the
required patterns in the global gitignore on startup and error if
missing.

**Required patterns in `~/.config/git/ignore`:**
```
checkpoint-*.json
tmux-scrape-*.txt
prompt-text-*.txt
.worker-output.log
.worker-lock
```

**Precondition check (all composition scripts):**
```bash
GLOBAL_IGNORE="${XDG_CONFIG_HOME:-$HOME/.config}/git/ignore"
REQUIRED_PATTERNS=("checkpoint-*.json" "tmux-scrape-*.txt" "prompt-text-*.txt")
MISSING=()
for pat in "${REQUIRED_PATTERNS[@]}"; do
  grep -qF "$pat" "$GLOBAL_IGNORE" 2>/dev/null || MISSING+=("$pat")
done
if [ ${#MISSING[@]} -gt 0 ]; then
  echo "Error: global gitignore ($GLOBAL_IGNORE) is missing patterns:" >&2
  printf "  %s\n" "${MISSING[@]}" >&2
  echo "Add them to prevent accidental commits of checkpoint data." >&2
  exit 1
fi
```

The alternative — writing files to a per-agent state directory under
`~/.neptune-memory/checkpoints/{label}/` — was considered but
rejected: `/chat save` writes to the agent's CWD and changing that
would require modifying kiro-cli. Global gitignore is simpler.

## Lifecycle Sentinel File

Fleet-wide lifecycle operations (rolling-restart, checkpoint-all,
restore-all) create a sentinel file on entry and remove it on exit:

```
~/.neptune-memory/.lifecycle-active
```

Contents: PID and ISO timestamp of the lifecycle script.

**This solves three problems:**

1. **Prevents concurrent rolling-restarts.** The sentinel is flocked
   (`flock -n`). A second instance fails immediately with a clear
   error instead of racing on workspace.json writes and agent state.

2. **Suppresses bell-check during lifecycle.** `tmux-bell-check`
   exits early if the sentinel exists, preventing false bells from
   startup transitions (the "Known Issue: Startup False Bells" from
   the fleet restart procedure). This replaces the snapshot/restore workaround for
   the duration of the lifecycle operation.

3. **Reduces TOCTOU window on /quit.** With bell-check suppressed,
   no Slack-bridge-triggered work arrives during the idle-check →
   /quit window. The remaining TOCTOU risk is only direct human
   input (~60ms window, acceptable).

**Cleanup:** The sentinel is removed in a `trap EXIT` handler so it
is cleared even on script failure or Ctrl+C.

**All lifecycle operations send keys to agent panes, which can steal
tmux focus from the human's active window.** If the user is typing
while a lifecycle script runs, keystrokes may land in the wrong pane.

**Mitigation — run from outside the tmux session:**

```bash
# From a separate terminal (ssh session, screen, etc.):
tmux-rolling-restart --session work
```

The scripts target panes by absolute ID (`work:N.0`), so they work
from any context. They MUST NOT call `tmux select-window` — only
`send-keys -t` and `capture-pane -t`, which do not move focus.

The bell-state restore step in the fleet restart procedure does `select-window` to
clear bell flags — that step must be deferred or dropped when running
from inside the session.

**Each script prints a warning on startup:**

```
⚠  This script sends commands to agent panes.
   Do not type in the tmux session while it runs.
   Press Enter to continue, or Ctrl+C to abort.
```

The `--yes` flag skips the prompt for unattended use.

## Actions

### 1. tmux-agent-checkpoint LABEL

Save the agent's conversation state to a checkpoint file on disk.

**Steps:**
1. Resolve LABEL to tmux index
2. Verify agent is idle (same check as tmux-window-park: prompt `›`
   visible AND `ask a question|Type to steer` in last 5 lines)
3. Scrape full scrollback: `tmux capture-pane -p -S -` to
   `{cwd}/tmux-scrape-{DATETIME}.txt`
4. Check if prompt has text (non-empty input line after `›`)
   - If yes: save to `{cwd}/prompt-text-{DATETIME}.txt`, send Ctrl+U
5. Send `/chat save checkpoint-{DATETIME}.json` + Enter
6. Wait up to 30s for file to appear on disk
7. Verify: file exists AND size > 1KB
8. If prompt text was saved: restore it via load-buffer + paste-buffer
   (no Enter)

**Outputs:**
- `{cwd}/checkpoint-{DATETIME}.json` — primary restore artifact
- `{cwd}/tmux-scrape-{DATETIME}.txt` — scrollback for restore verify
- `{cwd}/prompt-text-{DATETIME}.txt` — saved prompt (if any)

**Exit code:** 0 if checkpoint file exists and > 1KB.

**On failure after prompt clear:** if `/chat save` fails (file not
found after 15s) AND prompt text was cleared in step 4, restore the
prompt text from `prompt-text-{DATETIME}.txt` before exiting. The
prompt text file is the recovery artifact.

**Edge cases:**
- Agent WORKING → exit 1, do not checkpoint mid-turn
- Agent in tool-output view → exit 1, needs human intervention
- Claude window → `/chat save` unsupported, exit 1
- super (self) → cannot self-checkpoint, exit 1

### 2. tmux-agent-stop LABEL

Gracefully quit the agent and capture the resume-id.

**Steps:**
1. Resolve LABEL to tmux index and read directory from workspace.json
2. Check `.worker-lock` in agent's directory (non-blocking flock).
   If locked → exit 1 ("headless task running, skipping")
3. Verify agent is idle (same check as tmux-window-park, plus
   negative check: `Kiro is working` → exit 1)
4. Set `QUIT_SENT=0`. Install signal trap (see below).
5. Send `/quit` + Enter. Set `QUIT_SENT=1`.
6. Wait up to 10s for kiro-cli to exit
7. Capture resume-id from pane output:
   ```
   tmux capture-pane -t :N.0 -p -S -200 \
     | sed 's/\x1b\[[0-9;]*m//g' \
     | grep -oP '(?<=Resume with: kiro-cli --resume-id )[0-9a-f-]{36}' \
     | tail -1
   ```
   This is the same capture pattern used by tmux-window-park
   (PARK-RESUME-DESIGN.md, "Resume-ID Capture"). Note the full
   prefix match (`Resume with: kiro-cli --resume-id`) rather than
   just `--resume-id` — this prevents injection from prior pane
   content.
8. Acquire LOCK_EX on workspace.json. Write resume-id (atomic
   tmp+mv). Release LOCK_EX. **The lock is held ONLY for this
   step**, not for the /quit wait or capture.
9. Verify: pane shows shell prompt, resume-id is valid UUID-36

**Signal trap:** If interrupted (SIGINT/SIGTERM) after /quit was sent
but before resume-id is written, the trap handler attempts emergency
capture from the pane and best-effort write to workspace.json. If
capture fails, prints the manual recovery command:
```
tmux capture-pane -t work:N.0 -p -S -200 | grep resume-id
```

**Exit code:** 0 if resume-id captured and written.

**Critical:** if resume-id capture fails, abort. Leave window in
place for investigation. Same safety as tmux-window-park.

**Why `--resume-id`, not bare `--resume`:** bare `--resume` searches
by CWD and misses ~25% of the time. `--resume-id {UUID}` is explicit.
This is the primary failure mode from the Sep 5 restart (fleet restart procedure
"Known Issue: --resume Does Not Guarantee Context").

**Lock scope difference from tmux-window-park:** tmux-window-park
currently holds LOCK_EX for its entire execution (idle check through
window kill — 10+ seconds). This is overbroad: the lock protects
workspace.json, not tmux pane operations. Stop splits the lock into
two brief acquisitions: one for the initial parked/idle check (or
no lock — just a pane scrape), and one for the JSON write. This
reduces contention from ~10s to ~100ms per agent.

### 3. tmux-agent-start LABEL

Launch the agent in the existing tmux window using the stored
resume-id.

**Steps:**
1. Read resume-id from workspace.json (written by stop)
2. Read directory and command template from workspace.json
3. Verify pane shows shell prompt (not already running kiro)
4. `cd` to the agent's directory
5. Build kiro command from `.commands.kiro` template — same
   substitution as tmux-window-create:
   - Replace `${AGENT}` with per-window agent name (workspace.json
     `.agent` field, default `NeptuneMemory`)
   - Append `--resume-id {UUID}` (same logic as tmux-window-create
     lines 155–163)
   - Env vars (NEPTUNE_MEMORY_AWS_PROFILE, NEPTUNE_MEMORY_BELL,
     NEPTUNE_GRAPH_ID, NEPTUNE_MEMORY_AGENT_NAME) are already
     embedded in the `.commands.kiro` template
6. Paste via tmux load-buffer + paste-buffer + Enter
7. Wait up to 60s for TUI (poll for `◔|Context:|Kiro is working`)
8. Verify: `pane-has-agent` reports agent process present

**Exit code:** 0 if kiro TUI visible and agent process detected.

**Post-reboot variant:** after tmux-setup, windows exist at shell
prompts. start is the same — read workspace.json, paste command,
wait for TUI. The only difference is tmux-setup may have already
sent the command (if it was a fresh cold start with `--start`).
start should detect an already-running agent and skip.

### 4. tmux-agent-restore LABEL

Load the checkpoint and verify context was recovered.

**Steps:**
1. Verify agent is idle (TUI visible, at prompt)
2. Find most recent checkpoint: `ls -t {cwd}/checkpoint-*.json | head -1`
3. Find the matching scrape: `ls -t {cwd}/tmux-scrape-*.txt | head -1`
4. Wait for agent to be idle (poll every 10s, up to 2 minutes).
   Initial 5s delay prevents matching stale scrollback from
   pre-restart pane.
5. Check if resume already restored context: look for the kiro
   welcome banner (`⠀⡴⡶`, `What's new:`). No banner = resume-id
   worked, skip `/chat load`. Banner present = fresh session,
   send `/chat load`.
6. If context missing (welcome banner detected):
   - Send `/chat load {checkpoint-file}` + Enter
   - Wait up to 30s for load to complete (poll for return to prompt)
7. If prompt-text file exists: paste via load-buffer + paste-buffer
   (no Enter)

**Verification — welcome banner detection:**

The kiro TUI shows a welcome banner with ASCII art and "What's new:"
on fresh sessions. After `--resume-id` restores context, the banner
is absent. This is a robust, single-signal check that avoids fragile
scrape comparison (which breaks due to TUI re-rendering differences
between pre-checkpoint and post-restart scrollback).

The scrape file captured during checkpoint is retained as a
human-readable backup but does not drive the load/skip decision.

**Exit code:** 0 if verification passes.

**Exit code:** 0 if verification passes.

## Composition Scripts

### tmux-checkpoint-all [--yes] [--skip LABEL,...]

Loop over all non-utility, non-parked, non-self agents. Checkpoint
each idle one. Skip active — report them at the end.

Also snapshots bell state (same as the fleet restart procedure, step 3):
```bash
SNAPSHOT_DIR="$HOME/.local/state/tmux-bell/snapshot"
rm -rf "$SNAPSHOT_DIR" && mkdir -p "$SNAPSHOT_DIR"
cp ~/.local/state/tmux-bell/win-* "$SNAPSHOT_DIR/"
```

### tmux-restore-all [--yes] [--skip LABEL,...]

Loop over all agents at TUI prompt. Restore each one.

Also restores bell state from snapshot (fleet restart procedure restore step 4).

### tmux-rolling-restart [--yes] [--skip LABEL,...] [--stagger SECS]

Full cycle for code updates:

1. Snapshot bell state
2. Classify all agents: IDLE vs ACTIVE (via agent-state.sh)
3. For each IDLE agent (serial, with stagger):
   a. tmux-agent-checkpoint LABEL
   b. tmux-agent-stop LABEL
   c. tmux-agent-start LABEL
   d. tmux-agent-restore LABEL
   e. If any step fails → log + skip to next
4. Re-pass: check previously-ACTIVE agents. If now idle, restart.
   One re-pass only.
5. Restore bell state from snapshot
6. Report: restarted N, skipped M (still active), failed F (with labels)

Default stagger: 5s (MCP startup contention).
`--dry-run`: print the plan without acting.
Logging: `~/.neptune-memory/rolling-restart-{DATETIME}.log`

## Known Problem Points (from the fleet restart procedure and operational experience)

1. **`--resume` vs `--resume-id`**: bare `--resume` searches by CWD,
   misses ~25%. Always `--resume-id {UUID}`. The Sep 5 restart proved
   this — 15 of 61 agents failed to resume.

2. **Resume doesn't guarantee context**: even with `--resume-id`,
   some agents start fresh (welcome banner visible). Restore with
   `/chat load` is the safety net. Detection: presence of `⠀⡴⡶`
   (kiro ASCII art banner) or "What's new:" in scrollback.

3. **Prompt text preservation**: some agents have user-placed hint
   text (e.g., "PROCEDURE REFACTORING...", "NEED APPROVALS...").
   Checkpoint saves this to a file, clears with Ctrl+U, and restore
   re-pastes it (without Enter) after `/chat load`.

4. **Stagger is mandatory**: launching all at once causes MCP startup
   contention and timeouts. tmux-setup uses KIRO_DELAY (default 5s).
   Same stagger applies to rolling restart.

5. **Bell state clobber**: tmux-bell-check Phase 2 fires false bells
   during startup transitions. Snapshot before first stop, restore
   after last start. (fleet restart procedure "Known Issue: Startup False Bells")

6. **Working agents**: never checkpoint/stop mid-turn. Skip and
   re-pass. The idle check (same as tmux-window-park) prevents this.

7. **Self-checkpoint**: the agent running the script cannot checkpoint
   itself. Must be done separately by the human.

8. **`.worker-lock` collision**: if a recently-unparked agent has a
   headless task running (NAMED-WORKERS-DESIGN.md), stop should check
   `.worker-lock` before proceeding. tmux-window-resume already does
   this check.

## Implementation Plan

1. `tmux-agent-checkpoint` — shell script in `bin/tmux/`
2. `tmux-agent-stop` — shell script, factored from tmux-window-park
3. `tmux-agent-start` — shell script, adapts launch from command template
4. `tmux-agent-restore` — shell script
5. `tmux-checkpoint-all` — thin loop + bell snapshot
6. `tmux-restore-all` — thin loop + bell restore
7. `tmux-rolling-restart` — composed loop + sentinel file
8. Tests: extend `run-tests-safe.sh` with isolated-tmux tests
9. `tmux-window-park` lock scope fix (follow-up)

All scripts use `#!/bin/bash`. Atomic action scripts use `set -euo pipefail`;
composition scripts use `set -uo pipefail` (no `-e`) because loops must
survive individual agent failures. This matches
existing scripts. GNU grep `-P` (PCRE lookbehind) is required for
resume-id capture.

## Review Findings Incorporated

This design was reviewed by security, POSIX shell, Python,
operations, and concurrency experts. Key findings incorporated:

| Finding | Source | Resolution |
|---------|--------|------------|
| Sentinel file prevents concurrent restarts + suppresses bell-check | Concurrency, Ops | Added § Lifecycle Sentinel File |
| `.worker-lock` check before stop | Concurrency, Python | Added as stop step 2 |
| Signal trap for /quit → resume-id window | POSIX | Added to stop (step 4, signal trap) |
| Split lock scope in stop (don't hold during /quit wait) | Concurrency | Explicit in stop step 8 + lock scope note |
| `grep -F -e` for lines starting with `-` | POSIX | Updated restore verification |
| Strip ANSI from both scrapes | POSIX, Python | Updated restore verification |
| Full prefix match for resume-id capture | Security | Updated stop step 7 |
| Restore prompt text on checkpoint failure | POSIX | Added to checkpoint |
| Checkpoint files to global gitignore | Security | Added § Preconditions |
| Validate checkpoint filename before /chat load | Security | Added as note in restore |
| `tmux-window-park` lock scope is overbroad | Concurrency | Noted as follow-up in Non-Goals |
| Report confidence in scrape comparison | Ops | Updated restore verification |

**Findings accepted without design changes:**
- TOCTOU idle→/quit (~60ms) — inherent, bounded, mitigated by sentinel
- Resume-id staleness between stop and start — resilient (checkpoint fallback)
- 7/10 scrape threshold — reasonable with confidence reporting
- Python CLI rewrite — good future direction, not blocking for v1
- `--resume-from` statefile for re-runs — good idea, post-v1

## Non-Goals

- No changes to workspace.json schema
- No daemon — all scripts are one-shot commands
- No auto ESC-interrupt of working agents
- No Claude support (different CLI, no `/chat save`)
- No changes to tmux-window-resume, tmux-window-create,
  tmux-setup, or the supervisor
- **tmux-window-park lock scope fix** is a recommended follow-up:
  split its LOCK_EX from full-execution hold (~10s) to two brief
  acquisitions (check + write), matching stop's discipline. This
  reduces contention during batch park operations.
