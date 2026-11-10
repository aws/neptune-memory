#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-human-active.sh — Integration tests for human-active heat reset state model.
#
# Tests the full color state machine in a real tmux session:
#   KLD-05: yellow → green → yellow (bell → prompt → done → bell)
#   KLD-06: window-status-current-format changes alongside style
#   KLD-07: @agent_state dispatch guard (EBUSY during human-active)
#   KLD-08: unacked bell dispatch guard (EBUSY when acked=0)
#   KLD-09: pane-has-agent BFS (kiro under shell, not exec -a)
#   KLD-10: flock prevents lost writes under concurrent bell+prompt
#   KLD-11: F12 toggle during human-active (state written, color unchanged)
#
# Runs inside run-tests-safe.sh isolation (isolated tmux server).
set -uo pipefail

[ "${_TMUX_TEST_ISOLATED:-}" = "1" ] || { echo "FATAL: must run via run-tests-safe.sh" >&2; exit 1; }

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
_TMPDIR="$(mktemp -d)"
trap 'rm -rf "$_TMPDIR"' EXIT
export XDG_STATE_HOME="$_TMPDIR"
BELL_STATE="$_TMPDIR/tmux-bell"
SESSION="${TMUX_BELL_SESSION:-work}"
PASS=0 FAIL=0

check() {
  if [ "$2" = "1" ]; then
    printf '  \033[32m✓\033[0m %s\n' "$1"; ((PASS++))
  else
    printf '  \033[31m✗\033[0m %s (%s)\n' "$1" "$3"; ((FAIL++))
  fi
}

mkdir -p "$BELL_STATE"

# Use window index 3 (one of the mock windows created by run-tests-safe.sh)
IDX=3
WIN="$SESSION:$IDX"
# Resolve @nm_id for bell state keying
NM_ID=$(tmux show-option -wqv -t "$WIN" @nm_id 2>/dev/null || true)
STATE_KEY="${NM_ID:-$IDX}"

# Ensure the pane has kiro-like prompt content so dispatch prompt check passes
tmux send-keys -t "$WIN" "PS1='' PROMPT='' RPS1='' RPROMPT=''; clear; printf '›  ask a question or describe a task ↵\n'" Enter
for _i in $(seq 1 25); do tmux capture-pane -t "$WIN" -p | grep -q '^›  ask a question' && break; sleep 0.2; done

# Helper: set human-active (simulates what userPromptSubmit hook does)
set_human_active() {
  tmux set-option -w -t "$WIN" @agent_state human-active
  tmux set-option -t "$WIN" window-status-style "fg=colour231,bg=colour28"
  tmux set-option -t "$WIN" window-status-current-format \
    "#[fg=#282a36,bg=colour28]  #[fg=#282a36,bg=#f8f8f2,bold] #I:#W #[fg=#282a36,bg=colour28]  "
  # Reset heat state (preserve bell_epoch)
  local epoch="0"
  if [ -f "$BELL_STATE/win-$STATE_KEY" ]; then
    epoch=$(grep '^bell_epoch=' "$BELL_STATE/win-$STATE_KEY" | cut -d= -f2)
    [[ "$epoch" =~ ^[0-9]+$ ]] || epoch="0"
  fi
  printf 'bell_epoch=%s\nacked=0\nactive_mins=0\n' "$epoch" > "$BELL_STATE/win-$STATE_KEY.tmp"
  mv "$BELL_STATE/win-$STATE_KEY.tmp" "$BELL_STATE/win-$STATE_KEY"
}

# Helper: clear human-active (simulates what stop hook does)
clear_human_active() {
  tmux set-option -w -u -t "$WIN" @agent_state 2>/dev/null
  tmux set-option -u -t "$WIN" window-status-style 2>/dev/null
  tmux set-option -u -t "$WIN" window-status-current-format 2>/dev/null
  "$SCRIPT_DIR/tmux-bell-color" "$IDX"
}

echo ""
echo "=== Human-Active State Model Integration Tests ==="
echo ""

# ── KLD-05: yellow → green → yellow ────────────────────────────────
echo "Color transitions:"

# Start: ring bell → yellow
"$SCRIPT_DIR/tmux-bell-real" "$IDX"
sleep 0.5
style_yellow=$(tmux show-option -wqv -t "$WIN" window-status-style)
check "KLD-05a: bell → yellow style" \
  "$([[ "$style_yellow" == *"colour226"* ]] && echo 1 || echo 0)" \
  "got: $style_yellow"

# Prompt: set human-active → green
set_human_active
sleep 0.3
style_green=$(tmux show-option -wqv -t "$WIN" window-status-style)
state=$(tmux show-option -wqv -t "$WIN" @agent_state)
check "KLD-05b: prompt → green style" \
  "$([[ "$style_green" == *"colour28"* ]] && echo 1 || echo 0)" \
  "got: $style_green"
check "KLD-05c: @agent_state=human-active" \
  "$([[ "$state" == "human-active" ]] && echo 1 || echo 0)" \
  "got: $state"

# Done: clear + bell → yellow
clear_human_active
"$SCRIPT_DIR/tmux-bell-real" "$IDX"
sleep 0.5
style_back=$(tmux show-option -wqv -t "$WIN" window-status-style)
state_after=$(tmux show-option -wqv -t "$WIN" @agent_state)
check "KLD-05d: done+bell → yellow style" \
  "$([[ "$style_back" == *"colour226"* ]] && echo 1 || echo 0)" \
  "got: $style_back"
check "KLD-05e: @agent_state cleared" \
  "$([[ -z "$state_after" ]] && echo 1 || echo 0)" \
  "got: '$state_after'"

# ── KLD-06: window-status-current-format matches style ─────────────
echo ""
echo "Current-format sync:"

"$SCRIPT_DIR/tmux-bell-real" "$IDX"
sleep 0.3
cfmt_yellow=$(tmux show-option -wqv -t "$WIN" window-status-current-format)
check "KLD-06a: bell → current-format has colour226" \
  "$(echo "$cfmt_yellow" | grep -q 'colour226' && echo 1 || echo 0)" \
  "got: $cfmt_yellow"

set_human_active
sleep 0.3
cfmt_green=$(tmux show-option -wqv -t "$WIN" window-status-current-format)
check "KLD-06b: prompt → current-format has colour28" \
  "$(echo "$cfmt_green" | grep -q 'colour28' && echo 1 || echo 0)" \
  "got: $cfmt_green"

clear_human_active
"$SCRIPT_DIR/tmux-bell-real" "$IDX"
sleep 0.3
cfmt_back=$(tmux show-option -wqv -t "$WIN" window-status-current-format)
check "KLD-06c: done+bell → current-format has colour226" \
  "$(echo "$cfmt_back" | grep -q 'colour226' && echo 1 || echo 0)" \
  "got: $cfmt_back"

# ── KLD-07: @agent_state dispatch guard ─────────────────────────────
echo ""
echo "Dispatch guards:"

# Set human-active, then try dispatch — should get exit 6
set_human_active
sleep 0.3

# Create a fake pane-has-agent that always returns 0
FAKE_SCRIPTS="$_TMPDIR/fake-bin"
mkdir -p "$FAKE_SCRIPTS"
cat > "$FAKE_SCRIPTS/pane-has-agent" <<'EOF'
#!/bin/bash
exit 0
EOF
chmod +x "$FAKE_SCRIPTS/pane-has-agent"

# Actually run dispatch-task — it should exit 6 (EBUSY) on @agent_state
PANE_ID=$(tmux display-message -t "$WIN" -p '#{pane_id}')
_WIN_NAME=$(tmux display-message -t "$WIN" -p '#{window_name}')
# Temporarily set SCRIPT_DIR override so dispatch finds our fake pane-has-agent
# dispatch-task resolves SCRIPT_DIR from its own location, so we copy it + our fake
cp "$SCRIPT_DIR/tmux-dispatch-task" "$FAKE_SCRIPTS/tmux-dispatch-task"
rc=0
"$FAKE_SCRIPTS/tmux-dispatch-task" --session "$SESSION" --label "$_WIN_NAME" --task T-00000007 2>/dev/null || rc=$?
check "KLD-07: dispatch returns exit 6 during human-active" \
  "$([[ "$rc" == "6" ]] && echo 1 || echo 0)" \
  "dispatch exit code: $rc (expected 6)"

clear_human_active

# ── KLD-08: unacked bell dispatch guard ─────────────────────────────
# Ring bell (acked=0), run dispatch-task — should get EBUSY
"$SCRIPT_DIR/tmux-bell-real" "$IDX"
sleep 0.3
rc=0
"$FAKE_SCRIPTS/tmux-dispatch-task" --session "$SESSION" --label "$_WIN_NAME" --task T-0000008a 2>/dev/null || rc=$?
check "KLD-08a: dispatch returns exit 6 on unacked bell" \
  "$([[ "$rc" == "6" ]] && echo 1 || echo 0)" \
  "dispatch exit code: $rc (expected 6)"

# Ack via toggle, run dispatch-task — should NOT get EBUSY.
# Force STAGING_POOL_SIZE=0 so dispatch passes guards but fails at slot
# acquisition (exit 2), preventing an actual pane swap to staging.
"$SCRIPT_DIR/tmux-bell-toggle" "$IDX"
sleep 0.3
rc=0
NEPTUNE_STAGING_POOL_SIZE=0 "$FAKE_SCRIPTS/tmux-dispatch-task" \
  --session "$SESSION" --label "$_WIN_NAME" --task T-0000008b 2>/dev/null || rc=$?
check "KLD-08b: dispatch does NOT return exit 6 after ack (rc=$rc)" \
  "$([[ "$rc" != "6" ]] && echo 1 || echo 0)" \
  "dispatch exit code: $rc (expected != 6)"

# ── KLD-09: pane-has-agent BFS detection ────────────────────────────
echo ""
echo "Process detection:"

# Create a script named kiro-cli (the real binary name) that just sleeps.
# pane-has-agent checks /proc/PID/comm which returns the executable name,
# not argv[0]. exec -a only changes argv[0], so we need an actual file
# named kiro-cli.
FAKE_KIRO="$_TMPDIR/kiro-cli"
printf '#!/bin/bash\nsleep 300\n' > "$FAKE_KIRO"
chmod +x "$FAKE_KIRO"
# Create a wrapper that runs kiro-cli as a background job (mimics real deployment)
KLD09_WRAPPER="$_TMPDIR/kld09-wrapper.sh"
printf '#!/bin/bash\n%s &\nwait\n' "$FAKE_KIRO" > "$KLD09_WRAPPER"
chmod +x "$KLD09_WRAPPER"
tmux new-window -d -t "$SESSION:" -n kld09-test "$KLD09_WRAPPER"
sleep 1
KLD09_PANE=$(tmux display-message -t "$SESSION:=kld09-test" -p '#{pane_id}')

# pane_current_command will be 'bash' (the shell), not 'kiro-cli'
pane_cmd=$(tmux display-message -t "$KLD09_PANE" -p '#{pane_current_command}')

# But pane-has-agent BFS should find 'kiro-cli' in the tree
if "$SCRIPT_DIR/pane-has-agent" "$KLD09_PANE" >/dev/null 2>&1; then
  bfs_found=1
else
  bfs_found=0
fi
check "KLD-09: pane-has-agent finds kiro under shell (pane_cmd=$pane_cmd)" \
  "$bfs_found" \
  "pane-has-agent returned non-zero"

tmux kill-window -t "$SESSION:=kld09-test" 2>/dev/null

# ── KLD-10: flock prevents lost writes ──────────────────────────────
echo ""
echo "Flock correctness:"

# Write initial state
printf 'bell_epoch=1000\nacked=0\nactive_mins=15\n' > "$BELL_STATE/win-$STATE_KEY"

# Fire bell-real and bell-toggle concurrently 10 times
# Without flock, some writes would be lost (read-modify-write race)
for i in $(seq 1 10); do
  "$SCRIPT_DIR/tmux-bell-real" "$IDX" &
  "$SCRIPT_DIR/tmux-bell-toggle" "$IDX" &
done
wait

# The state file should exist and be parseable (no corruption). Two checks,
# each run once on every path: a missing file fails both.
_kld10="$BELL_STATE/win-$STATE_KEY"
check "KLD-10: concurrent bell+toggle leaves a state file" \
  "$([ -f "$_kld10" ] && echo 1 || echo 0)" "state file missing"
epoch=$(grep -s '^bell_epoch=' "$_kld10" | cut -d= -f2) || true
acked=$(grep -s '^acked=' "$_kld10" | cut -d= -f2) || true
mins=$(grep -s '^active_mins=' "$_kld10" | cut -d= -f2) || true
valid=0
[[ "$epoch" =~ ^[0-9]+$ ]] && [[ "$acked" =~ ^[01]$ ]] && [[ "$mins" =~ ^[0-9]+$ ]] && valid=1
check "KLD-10: concurrent bell+toggle produces valid state file" \
  "$valid" \
  "epoch=$epoch acked=$acked mins=$mins"

# ── KLD-11: F12 toggle during human-active ──────────────────────────
echo ""
echo "Toggle during human-active:"

# Ring bell, then set human-active
"$SCRIPT_DIR/tmux-bell-real" "$IDX"
sleep 0.3
set_human_active
sleep 0.3

# Toggle (F12) during human-active — should CLEAR green (ESC recovery)
"$SCRIPT_DIR/tmux-bell-toggle" "$IDX"
sleep 0.3

# @agent_state should be cleared by toggle
agent_state_after=$(tmux show-option -wqv -t "$WIN" @agent_state 2>/dev/null)
check "KLD-11a: F12 clears @agent_state during human-active" \
  "$([[ -z "$agent_state_after" ]] && echo 1 || echo 0)" \
  "got: '$agent_state_after'"

# State file should have acked=1 (toggle wrote it)
acked_during=$(grep '^acked=' "$BELL_STATE/win-$STATE_KEY" | cut -d= -f2)
check "KLD-11b: state file written (acked=1) after toggle" \
  "$([[ "$acked_during" == "1" ]] && echo 1 || echo 0)" \
  "acked=$acked_during"

# Color should be DEFAULT (acked=1 + no @agent_state = bell-color applies default)
style_default=$(tmux show-option -wqv -t "$WIN" window-status-style)
check "KLD-11c: color is default after F12 clears human-active (acked=1)" \
  "$([[ -z "$style_default" ]] && echo 1 || echo 0)" \
  "got: '$style_default'"

# ── Results ─────────────────────────────────────────────────────────
echo ""
echo "============================================================"
echo "  Results: $PASS passed, $FAIL failed"
echo "============================================================"
exit $((FAIL > 0 ? 1 : 0))
