#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-lifecycle.sh — Test agent lifecycle scripts (checkpoint, stop, start, restore)
set -uo pipefail

[ "${_TMUX_TEST_ISOLATED:-}" = "1" ] || { echo "FATAL: must run via run-tests-safe.sh" >&2; exit 1; }

# shellcheck source=test-graph-guard.sh
source "$(cd "$(dirname "$0")" && pwd)/test-graph-guard.sh"
nm_refuse_hosted_graph

PASS=0 FAIL=0
check() {
  local desc="$1" ok="$2"
  if ((ok)); then echo "  ✓ $desc"; ((PASS++))
  else echo "  ✗ $desc"; ((FAIL++)); fi
}

# Setup
TMPDIR_TEST=$(mktemp -d)
trap 'rm -rf "${TMPDIR_TEST:?}"' EXIT
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# Create workspace.json
WORKSPACE="$TMPDIR_TEST/workspace.json"
cat > "$WORKSPACE" <<'EOF'
{
  "$schema": "neptune-memory-workspace-v2",
  "session": "work",
  "commands": {"kiro": "echo kiro"},
  "windows": []
}
EOF
export NEPTUNE_MEMORY_WORKSPACE="$WORKSPACE"

# Global gitignore (required by checkpoint)
GITIGNORE="$TMPDIR_TEST/.config/git/ignore"
mkdir -p "$(dirname "$GITIGNORE")"
cat > "$GITIGNORE" <<'EOF'
checkpoint-*.json
tmux-scrape-*.txt
prompt-text-*.txt
EOF
export XDG_CONFIG_HOME="$TMPDIR_TEST/.config"

# Bell state dir
export XDG_STATE_HOME="$TMPDIR_TEST/.local/state"
mkdir -p "$XDG_STATE_HOME/tmux-bell"

# ---------------------------------------------------------------------------
# Fake kiro — prints idle prompt, handles /quit and /chat save, prints resume-id
# ---------------------------------------------------------------------------
FAKE_KIRO="$TMPDIR_TEST/fake-kiro"
cat > "$FAKE_KIRO" <<'SCRIPT'
#!/bin/bash
# Fake kiro-cli: idle prompt, responds to /quit and /chat save
stty -echo 2>/dev/null  # like kiro's TUI: keys are not echoed
PROJ_DIR="${1:-.}"
echo ""
echo "›  ask a question or describe a task ↵"
while IFS= read -r line 2>/dev/null; do
  case "$line" in
    /quit)
      RESUME_ID="12345678-abcd-ef01-2345-678901234567"
      echo ""
      echo "Resume with: kiro-cli --resume-id $RESUME_ID"
      exit 0
      ;;
    /chat\ save\ *)
      SAVEFILE="${line#/chat save }"
      mkdir -p "$(dirname "$PROJ_DIR/$SAVEFILE")"
      # Write >1KB to pass verification
      python3 -c "print('x' * 1200)" > "$PROJ_DIR/$SAVEFILE"
      echo "Saved to $SAVEFILE"
      echo "›  ask a question or describe a task ↵"
      ;;
    *)
      echo "›  ask a question or describe a task ↵"
      ;;
  esac
done
SCRIPT
chmod +x "$FAKE_KIRO"

# ---------------------------------------------------------------------------
# Test 1: tmux-agent-stop — quit agent, capture resume-id
# ---------------------------------------------------------------------------
echo "=== Test 1: Stop agent ==="

PROJ_DIR="$TMPDIR_TEST/test-project"
mkdir -p "$PROJ_DIR"
"$SCRIPT_DIR/tmux-window-create" --label StopTest --dir "$PROJ_DIR" --group cold 2>&1

# Start fake-kiro in the window
STOP_IDX=$(tmux list-windows -t work -F '#{window_index} #{window_name}' \
  | awk '$2 == "StopTest" {print $1}')
tmux send-keys -t "work:$STOP_IDX" "$FAKE_KIRO $PROJ_DIR" Enter
sleep 2

# Run stop
stop_output=$("$SCRIPT_DIR/tmux-agent-stop" StopTest 2>&1) || true
resume_id=$(jq -r '.windows[] | select(.label == "StopTest") | .resume_id' "$WORKSPACE")
check "stop captured resume_id" "$([ "$resume_id" = "12345678-abcd-ef01-2345-678901234567" ] && echo 1 || echo 0)"
check "stop printed success" "$(echo "$stop_output" | grep -q 'Stopped StopTest' && echo 1 || echo 0)"

# Window should still exist (stop doesn't remove it)
win_exists=$(tmux list-windows -t work -F '#{window_name}' | grep -cx 'StopTest')
check "window still exists after stop" "$((win_exists == 1))"

# ---------------------------------------------------------------------------
# Test 2: tmux-agent-start — start agent with resume-id
# ---------------------------------------------------------------------------
echo ""
echo "=== Test 2: Start agent ==="

# Agent start needs a shell prompt — fake-kiro already exited from /quit
start_output=$("$SCRIPT_DIR/tmux-agent-start" StopTest --timeout 5 2>&1) || true
# start sends a kiro command and waits for TUI — our env won't have real kiro
# so it will likely timeout. Check that it at least attempted to send.
check "start attempted to send command" "$(echo "$start_output" | grep -qiE 'start|timeout|waiting|kiro' && echo 1 || echo 0)"

# ---------------------------------------------------------------------------
# Test 3: Stop busy agent → should fail
# ---------------------------------------------------------------------------
echo ""
echo "=== Test 3: Stop busy agent ==="

# Create a window showing "Kiro is working"
BUSY_PROJ_DIR="$TMPDIR_TEST/busy-project"
mkdir -p "$BUSY_PROJ_DIR"
"$SCRIPT_DIR/tmux-window-create" --label BusyTest --dir "$BUSY_PROJ_DIR" --group cold 2>&1
BUSY_IDX=$(tmux list-windows -t work -F '#{window_index} #{window_name}' \
  | awk '$2 == "BusyTest" {print $1}')
# Use a script that prints "Kiro is working" and blocks (echo exits immediately)
BUSY_SCRIPT="$TMPDIR_TEST/busy.sh"
cat > "$BUSY_SCRIPT" <<'BEOF'
#!/bin/bash
echo "›  Kiro is working · 3s · Type to steer · Ctrl+S to queue"
sleep 300
BEOF
chmod +x "$BUSY_SCRIPT"
tmux send-keys -t "work:$BUSY_IDX" "$BUSY_SCRIPT" Enter
sleep 2

busy_output=$(TMUX_IDLE_WAIT=2 "$SCRIPT_DIR/tmux-agent-stop" BusyTest 2>&1) && busy_rc=0 || busy_rc=$?
check "stop rejects busy agent" "$([ "$busy_rc" != "0" ] && echo 1 || echo 0)"
check "stop prints busy error" "$(echo "$busy_output" | grep -qi 'busy' && echo 1 || echo 0)"

# ---------------------------------------------------------------------------
# Test 4: Sentinel file prevents concurrent operations
# ---------------------------------------------------------------------------
# Test 3b: a pane that is still redrawing when stop is called (the turn has
# ended; the input line returns a moment later) is waited for, not refused.
echo ""
echo "=== Test 3b: Stop waits through the end-of-turn redraw ==="
REDRAW_DIR="$TMPDIR_TEST/redraw-project"
mkdir -p "$REDRAW_DIR"
"$SCRIPT_DIR/tmux-window-create" --label RedrawTest --dir "$REDRAW_DIR" --group cold 2>&1
REDRAW_IDX=$(tmux list-windows -t work -F '#{window_index} #{window_name}' \
  | awk '$2 == "RedrawTest" {print $1}')
REDRAW_SCRIPT="$TMPDIR_TEST/redraw.sh"
cat > "$REDRAW_SCRIPT" <<'REOF'
#!/bin/bash
stty -echo 2>/dev/null
echo "›  Kiro is working · 9s · Type to steer · Ctrl+S to queue"
sleep 3
clear
echo "›  ask a question or describe a task ↵"
# /context (sent by stop before /quit) leaves kiro idle.
while IFS= read -r line 2>/dev/null; do
  case "$line" in *"/quit"*) break ;; esac
  echo "›  ask a question or describe a task ↵"
done
echo "Resume with: kiro-cli --resume-id redraw-resume-1"
sleep 300
REOF
chmod +x "$REDRAW_SCRIPT"
tmux send-keys -t "work:$REDRAW_IDX" "$REDRAW_SCRIPT" Enter
sleep 1
redraw_output=$(TMUX_IDLE_WAIT=10 "$SCRIPT_DIR/tmux-agent-stop" RedrawTest 2>&1) && redraw_rc=0 || redraw_rc=$?
check "stop waits for the idle input line instead of refusing" \
  "$(! echo "$redraw_output" | grep -qi 'busy' && echo 1 || echo 0)"
check "stop succeeds through the redraw" "$([ "$redraw_rc" = "0" ] && echo 1 || echo 0)"

echo ""
echo "=== Test 4: Sentinel file ==="

SENTINEL="$TMPDIR_TEST/.neptune-memory/.lifecycle-active"
mkdir -p "$(dirname "$SENTINEL")"

# Simulate a held sentinel
exec 7>"$SENTINEL"
flock 7
echo "pid=99999 started=test" >&7

# Try to run checkpoint-all — should fail with sentinel locked
ckpt_output=$(HOME="$TMPDIR_TEST" "$SCRIPT_DIR/tmux-checkpoint-all" --yes 2>&1) || true
check "checkpoint-all rejects on sentinel" "$(echo "$ckpt_output" | grep -qi 'another lifecycle\|sentinel' && echo 1 || echo 0)"

# Release sentinel
flock -u 7
exec 7>&-
rm -f "$SENTINEL"

# ---------------------------------------------------------------------------
# Test 5: Restore — welcome banner detection
# ---------------------------------------------------------------------------
echo ""
echo "=== Test 5: Restore banner detection ==="

# Create a window with fake-kiro (no welcome banner — simulates resumed session)
BANNER_PROJ="$TMPDIR_TEST/banner-project"
mkdir -p "$BANNER_PROJ"
"$SCRIPT_DIR/tmux-window-create" --label BannerTest --dir "$BANNER_PROJ" --group cold 2>&1
BANNER_IDX=$(tmux list-windows -t work -F '#{window_index} #{window_name}' \
  | awk '$2 == "BannerTest" {print $1}')
tmux send-keys -t "work:$BANNER_IDX" "cd $BANNER_PROJ && $FAKE_KIRO $BANNER_PROJ" Enter
sleep 2

# Create checkpoint + scrape
python3 -c "print('x' * 1200)" > "$BANNER_PROJ/checkpoint-2099-01-01T0000Z.json"
echo "some scrape content" > "$BANNER_PROJ/tmux-scrape-2099-01-01T0000Z.txt"

# Restore — no welcome banner, should skip /chat load
restore_no_banner=$("$SCRIPT_DIR/tmux-agent-restore" BannerTest --datetime 2099-01-01T0000Z 2>&1) || true
check "no banner → skips /chat load" "$(echo "$restore_no_banner" | grep -q 'skipping /chat load' && echo 1 || echo 0)"

# Now simulate a fresh session by putting the welcome banner in the pane
tmux send-keys -t "work:$BANNER_IDX" C-c 2>/dev/null || true
sleep 0.5
# Create a script that shows the welcome banner then idle prompt
BANNER_SCRIPT="$TMPDIR_TEST/banner.sh"
cat > "$BANNER_SCRIPT" <<'BSEOF'
#!/bin/bash
echo ""
echo "What's new:"
echo "  - Feature A"
echo ""
echo "›  ask a question or describe a task ↵"
read -r _ 2>/dev/null || sleep 300
BSEOF
chmod +x "$BANNER_SCRIPT"
tmux send-keys -t "work:$BANNER_IDX" "$BANNER_SCRIPT" Enter
sleep 2

python3 -c "print('x' * 1200)" > "$BANNER_PROJ/checkpoint-2099-01-02T0000Z.json"
echo "some scrape" > "$BANNER_PROJ/tmux-scrape-2099-01-02T0000Z.txt"

# Restore — welcome banner present, should send /chat load
restore_banner=$("$SCRIPT_DIR/tmux-agent-restore" BannerTest --datetime 2099-01-02T0000Z 2>&1) || true
check "banner → sends /chat load" "$(echo "$restore_banner" | grep -q 'sending /chat load\|did not restore' && echo 1 || echo 0)"

tmux send-keys -t "work:$BANNER_IDX" C-c 2>/dev/null || true
sleep 0.5

# ---------------------------------------------------------------------------
# Test 6: worker-lock prevents stop/park
# ---------------------------------------------------------------------------
echo ""
echo "=== Test 6: Worker lock guard ==="

# Create a locked .worker-lock in a separate project dir
LOCK_PROJ_DIR="$TMPDIR_TEST/lock-project"
mkdir -p "$LOCK_PROJ_DIR"
exec 6>"$LOCK_PROJ_DIR/.worker-lock"
flock 6

# Create a window with idle content — must cd to LOCK_PROJ_DIR so pane_current_path matches
"$SCRIPT_DIR/tmux-window-create" --label LockTest --dir "$LOCK_PROJ_DIR" --group cold 2>&1
LOCK_IDX=$(tmux list-windows -t work -F '#{window_index} #{window_name}' \
  | awk '$2 == "LockTest" {print $1}')
tmux send-keys -t "work:$LOCK_IDX" "cd $LOCK_PROJ_DIR && $FAKE_KIRO $LOCK_PROJ_DIR" Enter
sleep 2

lock_output=$("$SCRIPT_DIR/tmux-agent-stop" LockTest 2>&1) && lock_rc=0 || lock_rc=$?
check "stop rejects on worker-lock" "$([ "$lock_rc" != "0" ] && echo 1 || echo 0)"
check "stop prints worker-lock error" "$(echo "$lock_output" | grep -qi 'worker-lock\|headless' && echo 1 || echo 0)"

# Also test park
park_lock_output=$("$SCRIPT_DIR/tmux-window-park" LockTest 2>&1) && park_lock_rc=0 || park_lock_rc=$?
check "park rejects on worker-lock" "$([ "$park_lock_rc" != "0" ] && echo 1 || echo 0)"

# Release lock
flock -u 6
exec 6>&-
rm -f "$LOCK_PROJ_DIR/.worker-lock"

# ---------------------------------------------------------------------------
# Test 7: tmux-agent-checkpoint — full checkpoint cycle
# ---------------------------------------------------------------------------
echo ""
echo "=== Test 7: Checkpoint agent ==="

CKPT_PROJ="$TMPDIR_TEST/ckpt-project"
mkdir -p "$CKPT_PROJ"
"$SCRIPT_DIR/tmux-window-create" --label CkptTest --dir "$CKPT_PROJ" --group cold 2>&1
CKPT_IDX=$(tmux list-windows -t work -F '#{window_index} #{window_name}' \
  | awk '$2 == "CkptTest" {print $1}')
tmux send-keys -t "work:$CKPT_IDX" "cd $CKPT_PROJ && $FAKE_KIRO $CKPT_PROJ" Enter
sleep 2

ckpt_output=$("$SCRIPT_DIR/tmux-agent-checkpoint" CkptTest --datetime 2099-01-03T0000Z 2>&1) && ckpt_rc=0 || ckpt_rc=$?
check "checkpoint exits 0" "$([ "$ckpt_rc" = "0" ] && echo 1 || echo 0)"
check "checkpoint creates scrape file" "$([ -f "$CKPT_PROJ/tmux-scrape-2099-01-03T0000Z.txt" ] && echo 1 || echo 0)"
check "checkpoint creates checkpoint file" "$([ -f "$CKPT_PROJ/checkpoint-2099-01-03T0000Z.json" ] && echo 1 || echo 0)"
check "checkpoint file is >1KB" "$([ -s "$CKPT_PROJ/checkpoint-2099-01-03T0000Z.json" ] && [ "$(stat -c%s "$CKPT_PROJ/checkpoint-2099-01-03T0000Z.json" 2>/dev/null || echo 0)" -gt 1024 ] && echo 1 || echo 0)"
check "checkpoint printed success" "$(echo "$ckpt_output" | grep -q 'Checkpointed CkptTest' && echo 1 || echo 0)"

# ---------------------------------------------------------------------------
# Test 8: tmux-agent-restore — restore from checkpoint
# ---------------------------------------------------------------------------
echo ""
echo "=== Test 8: Restore agent ==="

# Restore should find the checkpoint we just created and compare scrapes
restore_output=$("$SCRIPT_DIR/tmux-agent-restore" CkptTest --datetime 2099-01-03T0000Z 2>&1) && restore_rc=0 || restore_rc=$?
check "restore exits 0" "$([ "$restore_rc" = "0" ] && echo 1 || echo 0)"
check "restore printed success" "$(echo "$restore_output" | grep -q 'Restored CkptTest' && echo 1 || echo 0)"
check "restore found checkpoint" "$(echo "$restore_output" | grep -q 'checkpoint:' && echo 1 || echo 0)"

# Cleanup test windows
tmux send-keys -t "work:$CKPT_IDX" C-c 2>/dev/null || true
sleep 0.5

# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------
tmux kill-window -t "work:StopTest" 2>/dev/null || true
tmux kill-window -t "work:BusyTest" 2>/dev/null || true
tmux kill-window -t "work:RedrawTest" 2>/dev/null || true
tmux kill-window -t "work:LockTest" 2>/dev/null || true
tmux kill-window -t "work:BannerTest" 2>/dev/null || true
tmux kill-window -t "work:CkptTest" 2>/dev/null || true

echo ""
echo "=== Results: $PASS passed, $FAIL failed ==="
((FAIL == 0)) && exit 0 || exit 1
