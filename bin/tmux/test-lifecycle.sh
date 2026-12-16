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
      [ -n "${FAKE_NO_RESUME:-}" ] || echo "Resume with: kiro-cli --resume-id $RESUME_ID"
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
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label StopTest --dir "$PROJ_DIR" --group cold 2>&1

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
# Test 1b: the screen's id beats an older hook record; the record is the
# fallback when the screen shows none; another harness's record is not used.
# One directory per window (tmux-window-create refuses a shared one).
# ---------------------------------------------------------------------------
echo "=== Test 1b: Stop: screen first, recorded harness session second ==="
SCREEN_ID="12345678-abcd-ef01-2345-678901234567"
rec_case() {  # rec_case LABEL HARNESS FAKE_ENV
  local label="$1" harness="$2" fenv="$3" dir="$TMPDIR_TEST/rec-$1"
  mkdir -p "$dir/neptune-memory-state"
  printf '{"harness":"%s","session_id":"sess_rec-%s","updated":"2026-12-13T00:00:00Z"}\n' "$harness" "$label" \
    > "$dir/neptune-memory-state/harness-session"
  "$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "$label" --dir "$dir" --group cold >/dev/null 2>&1
  local idx; idx=$(tmux list-windows -t work -F '#{window_index} #{window_name}' | awk -v l="$label" '$2 == l {print $1}')
  tmux send-keys -t "work:$idx" "$fenv $FAKE_KIRO $dir" Enter
  sleep 2
  REC_OUT=$("$SCRIPT_DIR/tmux-agent-stop" "$label" 2>&1); REC_RC=$?
  REC_GOT=$(jq -r --arg l "$label" '.windows[] | select(.label == $l) | .resume_id // "none"' "$WORKSPACE")
}
rec_case RecScreen kiro-cli ""
check "stop keeps the screen's id over an older record" "$([ "$REC_GOT" = "$SCREEN_ID" ] && echo 1 || echo 0)"
check "stop writes the screen's id back into the record" "$(jq -r .session_id "$TMPDIR_TEST/rec-RecScreen/neptune-memory-state/harness-session" | grep -qx "$SCREEN_ID" && echo 1 || echo 0)"
rec_case RecFallback kiro-cli FAKE_NO_RESUME=1
check "no id on screen: stop records the hook's id" "$([ "$REC_GOT" = "sess_rec-RecFallback" ] && echo 1 || echo 0)"
check "stop says it used the recorded id" "$(echo "$REC_OUT" | grep -q 'prompt hook recorded' && echo 1 || echo 0)"
check "stop printed success (recorded id)" "$(echo "$REC_OUT" | grep -q 'Stopped RecFallback' && echo 1 || echo 0)"
# A kiro that ignores /quit and prints nothing: stop refuses, record unused
# tmux names a script by its interpreter, so the stuck fake runs under a copy
# of bash named kiro-cli (pane_current_command = kiro-cli, as for real kiro).
mkdir -p "$TMPDIR_TEST/stuck"; cp "$(command -v bash)" "$TMPDIR_TEST/stuck/kiro-cli"
printf 'stty -echo 2>/dev/null\necho\necho "›  ask a question or describe a task ↵"\nwhile read -r _l; do echo "›  ask a question or describe a task ↵"; done\n' > "$TMPDIR_TEST/stuck/body.sh"
SAVE_FAKE="$FAKE_KIRO"; FAKE_KIRO="$TMPDIR_TEST/stuck/kiro-cli $TMPDIR_TEST/stuck/body.sh"
rec_case RecStuck kiro-cli ""
FAKE_KIRO="$SAVE_FAKE"
check "kiro did not quit: stop refuses, record unused" "$([ "$REC_GOT" = "none" ] && [ "$REC_RC" != 0 ] && echo 1 || echo 0)"
check "stop says kiro is still running" "$(echo "$REC_OUT" | grep -q 'still running in the pane' && echo 1 || echo 0)"
rec_case RecOther claude-code FAKE_NO_RESUME=1
check "another harness's record is not used" "$([ "$REC_GOT" = "none" ] && [ "$REC_RC" != 0 ] && echo 1 || echo 0)"

# ---------------------------------------------------------------------------
# Test 2: tmux-agent-start — start agent with resume-id
# ---------------------------------------------------------------------------
# Test 2b: tmux-agent-start launches the entry's OWN .command template
# (own window and entry, written directly: no graph registration needed)
# ---------------------------------------------------------------------------
echo ""
echo "=== Test 2b: Start uses the entry's .command template ==="
_ws_edit() { local t; t=$(mktemp "$TMPDIR_TEST/ws.XXXX"); jq "$@" "$WORKSPACE" > "$t" && mv "$t" "$WORKSPACE"; }
# _pane_has WINDOW TEXT: wait up to 15 s for TEXT in the window's scrollback.
_pane_has() { local i; for i in $(seq 1 30); do
  tmux capture-pane -p -t "work:=$1" -S -50 2>/dev/null | grep -qF "$2" && return 0; sleep 0.5; done; return 1; }
ALT_DIR="$TMPDIR_TEST/alt-project"; mkdir -p "$ALT_DIR"
# A fake kiro-cli first on the template's PATH: never a real kiro in a test.
FAKE_BIN="$TMPDIR_TEST/fake-bin"; mkdir -p "$FAKE_BIN"
printf '#!/bin/bash\necho "FAKE-KIRO-CLI $*"\n' > "$FAKE_BIN/kiro-cli"; chmod +x "$FAKE_BIN/kiro-cli"
_ws_edit --arg d "$ALT_DIR" --arg fb "$FAKE_BIN" '.commands["kiro-alt"] = "(echo ALT-LAUNCH-MARKER-${AGENT} && PATH=\($fb):$PATH kiro-cli chat --agent ${AGENT})"
          | .commands["emacs"] = "echo EMACS-MARKER"
          | .windows += [{"id": "W2b", "label": "AltTest", "directory": $d, "command": "kiro-alt",
                          "group": "cold", "session_id": "session/s-0123456789ab"}]'
tmux new-window -d -t work -n AltTest -c "$ALT_DIR" "env PS1='$ ' bash --norc --noprofile -i"  # a "$ " prompt (CI runs as root: "#")
for _ in 1 2 3 4 5 6 7 8 9 10; do
  tmux capture-pane -p -t "work:=AltTest" | grep -qE '❯|\$\s*$|%\s*$' && break; sleep 0.5
done
alt_output=$("$SCRIPT_DIR/tmux-agent-start" AltTest --timeout 3 2>&1) || true
sleep 1
alt_pane=$(tmux capture-pane -p -t "work:=AltTest" -S -50 2>/dev/null)
alt_ok=$(_pane_has AltTest 'FAKE-KIRO-CLI chat --agent NeptuneMemory' && _pane_has AltTest 'ALT-LAUNCH-MARKER-NeptuneMemory' && echo 1 || echo 0)
alt_pane=$(tmux capture-pane -p -t "work:=AltTest" -S -50 2>/dev/null)
check "start ran the entry's kiro-alt template" "$alt_ok"
[ "$alt_ok" = 1 ] || { echo "    start output: $alt_output"; echo "    pane:"; printf '%s\n' "$alt_pane" | tail -8; }
# A non-agent template is refused, and nothing is pasted.
tmux kill-window -t "work:=AltTest"
tmux new-window -d -t work -n AltTest -c "$ALT_DIR" "env PS1='$ ' bash --norc --noprofile -i"  # a "$ " prompt (CI runs as root: "#")
for _ in 1 2 3 4 5 6 7 8 9 10; do
  tmux capture-pane -p -t "work:=AltTest" | grep -qE '❯|\$\s*$|%\s*$' && break; sleep 0.5
done
_ws_edit '(.windows[] | select(.label == "AltTest") | .command) = "emacs"'
emacs_output=$("$SCRIPT_DIR/tmux-agent-start" AltTest --timeout 3 2>&1) && emacs_rc=0 || emacs_rc=$?
sleep 1
check "start refuses a non-agent .command" "$([ "$emacs_rc" != "0" ] && echo 1 || echo 0)"
check "refusal names the entry" "$(echo "$emacs_output" | grep -q 'not an agent entry' && echo 1 || echo 0)"
echo "$emacs_output" | grep -q 'not an agent entry' || echo "    start output: $emacs_output"
check "nothing pasted for a non-agent .command" \
  "$(tmux capture-pane -p -t "work:=AltTest" -S -50 | grep -q 'EMACS-MARKER' && echo 0 || echo 1)"
tmux kill-window -t "work:=AltTest"
_ws_edit 'del(.windows[] | select(.label == "AltTest"))'

# Resume (tmux-window-create --start on a parked entry) uses it too.
_ws_edit --arg d "$ALT_DIR" '.windows += [{"id": "W2c", "label": "AltResume", "directory": $d,
          "command": "kiro-alt", "group": "cold", "parked": true,
          "agent_iri": "actor/AG-0000beef", "session_id": "session/s-0123456789ac"}]'
res_output=$("$SCRIPT_DIR/tmux-window-resume" AltResume 2>&1) || true
sleep 2
res_pane=$(tmux capture-pane -p -t "work:=AltResume" -S -50 2>/dev/null)
res_ok=$(_pane_has AltResume 'FAKE-KIRO-CLI chat --agent NeptuneMemory' && echo 1 || echo 0)
res_pane=$(tmux capture-pane -p -t "work:=AltResume" -S -50 2>/dev/null)
check "resume ran the entry's kiro-alt template" "$res_ok"
[ "$res_ok" = 1 ] || { echo "    resume output: $res_output"; printf '%s\n' "$res_pane" | tail -8; }
tmux kill-window -t "work:=AltResume" 2>/dev/null
_ws_edit 'del(.windows[] | select(.label == "AltResume"))'

# Resume of a parked entry whose .command is not an agent launch fails (rc != 0).
_ws_edit --arg d "$ALT_DIR" '.windows += [{"id": "W2d", "label": "EmacsResume", "directory": $d,
          "command": "emacs", "group": "cold", "parked": true,
          "agent_iri": "actor/AG-0000bee2", "session_id": "session/s-0123456789ad"}]'
er_output=$("$SCRIPT_DIR/tmux-window-resume" EmacsResume 2>&1) && er_rc=0 || er_rc=$?
check "resume fails for a non-agent .command" "$([ "$er_rc" != "0" ] && echo 1 || echo 0)"
[ "$er_rc" != "0" ] || echo "    resume output: $er_output"
check "resume refusal names the entry" "$(echo "$er_output" | grep -q 'not an agent entry' && echo 1 || echo 0)"
tmux kill-window -t "work:=EmacsResume" 2>/dev/null
_ws_edit 'del(.windows[] | select(.label == "EmacsResume"))'

# Lock holder for the template-race tests.
# The holder takes the workspace.json flock and writes RACE_HELD; the test
# waits for that file before it starts the create. The holder swaps the
# template only once the create is blocked on the lock, seen as a `flock`
# process whose fd 9 is the lock file (/proc/<pid>/fd: Linux only; /proc/locks
# showed no lock inside a container). Each wait
# is bounded at 30 s; without /proc/self/fd both fall back to fixed sleeps.
RACE_HELD="$TMPDIR_TEST/race-held"
_create_blocked_on_lock() {
  local lf p; lf=$(readlink -f "${WORKSPACE}.lock")
  for p in /proc/[0-9]*; do
    [ "$(cat "$p/comm" 2>/dev/null)" = flock ] || continue
    [ "$(readlink "$p/fd/9" 2>/dev/null)" = "$lf" ] && return 0
  done
  return 1
}
_wait_holder_locked() {  # until the holder owns the lock (bounded: 30 s)
  local n=0
  until [ -e "$RACE_HELD" ]; do
    n=$((n + 1)); [ "$n" -gt 300 ] && { echo "    holder never took the lock"; return 0; }; sleep 0.1
  done
}
_race_holder() {
  exec 9>"${WORKSPACE}.lock"; flock 9
  touch "$RACE_HELD"
  if [ -e /proc/self/fd/9 ]; then
    local n=0
    until _create_blocked_on_lock; do
      n=$((n + 1)); [ "$n" -gt 300 ] && { echo "    create never blocked on the lock"; break; }; sleep 0.1
    done
  else
    sleep 3
  fi
  _ws_edit '.commands["kiro-race"] = "(echo SWAPPED && kiro-cli chat --agent ${AGENT})"'; chmod 600 "$WORKSPACE"
}

# ---------------------------------------------------------------------------
# Test 2c: the template changes between the parked
# create's pre-flight read and its flock -> refused, rolled back, nothing
# deployed. A holder takes the workspace.json lock first and edits .commands
# while the create waits for it.
# ---------------------------------------------------------------------------
echo ""
echo "=== Test 2c: template changed during a parked create ==="
RACE_DIR="$TMPDIR_TEST/race-project"; mkdir -p "$RACE_DIR"
RACE_SETUP="$TMPDIR_TEST/race-src/bin/setup"; mkdir -p "$(dirname "$RACE_SETUP")"
printf '#!/bin/bash\ntouch "%s/DEPLOYED-MARK"\n' "$RACE_DIR" > "$RACE_SETUP"; chmod +x "$RACE_SETUP"
_ws_edit --arg d "$RACE_DIR" --arg s "$RACE_SETUP" --arg fb "$FAKE_BIN" \
  '.commands["kiro-race"] = "(\($s) && PATH=\($fb):$PATH kiro-cli chat --agent ${AGENT})"
   | .windows += [{"id": "W2e", "label": "RaceTest", "directory": $d, "command": "kiro-race",
                   "group": "cold", "parked": true,
                   "agent_iri": "actor/AG-0000bee3"}]'
chmod 600 "$WORKSPACE"
race_before=$(jq -c '.windows[] | select(.label == "RaceTest")' "$WORKSPACE")
rm -f "$RACE_HELD"
( _race_holder ) &
RACE_HOLDER=$!
_wait_holder_locked
race_out=$("$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label RaceTest --dir "$RACE_DIR" --group cold --parked 2>&1) && race_rc=0 || race_rc=$?
wait "$RACE_HOLDER" 2>/dev/null
check "parked create refused when the template changed under it" "$([ "$race_rc" != "0" ] && echo 1 || echo 0)"
check "refusal says the template changed" "$(echo "$race_out" | grep -q 'launch template changed' && echo 1 || echo 0)"
check "nothing deployed (old template's setup never ran)" "$([ ! -e "$RACE_DIR/DEPLOYED-MARK" ] && echo 1 || echo 0)"
# The entry starts with no session_id; the create mints one under the flock,
# so only rollback_create restores the entry byte for byte.
check "entry rolled back to its parked state (minted session_id removed)" \
  "$([ "$(jq -c '.windows[] | select(.label == "RaceTest")' "$WORKSPACE")" = "$race_before" ] && echo 1 || echo 0)"
check "create reports the rollback" "$(echo "$race_out" | grep -q 'workspace.json rolled back' && echo 1 || echo 0)"
echo "$race_out" | grep -q 'workspace.json rolled back' || echo "    create output: $race_out"
[ "$race_rc" != "0" ] && [ ! -e "$RACE_DIR/DEPLOYED-MARK" ] || echo "    create output: $race_out"
_ws_edit 'del(.windows[] | select(.label == "RaceTest")) | del(.commands["kiro-race"])'

# Same race on an unparked create without --start: no
# window may be left behind either.
echo "=== Test 2d: template changed during an unparked create ==="
rm -f "$RACE_DIR/DEPLOYED-MARK"
_ws_edit --arg d "$RACE_DIR" --arg s "$RACE_SETUP" --arg fb "$FAKE_BIN" \
  '.commands["kiro-race"] = "(\($s) && PATH=\($fb):$PATH kiro-cli chat --agent ${AGENT})"
   | .windows += [{"id": "W2f", "label": "RaceWin", "directory": $d, "command": "kiro-race",
                   "group": "cold", "parked": true,
                   "agent_iri": "actor/AG-0000bee4"}]'
chmod 600 "$WORKSPACE"
race_before=$(jq -c '.windows[] | select(.label == "RaceWin")' "$WORKSPACE")
rm -f "$RACE_HELD"
( _race_holder ) &
RACE_HOLDER=$!
_wait_holder_locked
race_out=$("$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label RaceWin --dir "$RACE_DIR" --group cold 2>&1) && race_rc=0 || race_rc=$?
wait "$RACE_HOLDER" 2>/dev/null
check "unparked create refused when the template changed under it" "$([ "$race_rc" != "0" ] && echo 1 || echo 0)"
# The refusal exits before the window step, so this guards ordering, not rollback.
check "no window created (refusal precedes the window step)" "$(tmux list-windows -t work -F '#{window_name}' | grep -qx RaceWin && echo 0 || echo 1)"
check "nothing deployed" "$([ ! -e "$RACE_DIR/DEPLOYED-MARK" ] && echo 1 || echo 0)"
# The entry starts with no session_id; the create mints one under the flock,
# so only rollback_create restores the entry byte for byte.
check "entry rolled back to its parked state (minted session_id removed)" \
  "$([ "$(jq -c '.windows[] | select(.label == "RaceWin")' "$WORKSPACE")" = "$race_before" ] && echo 1 || echo 0)"
check "create reports the rollback" "$(echo "$race_out" | grep -q 'workspace.json rolled back' && echo 1 || echo 0)"
echo "$race_out" | grep -q 'workspace.json rolled back' || echo "    create output: $race_out"
[ "$race_rc" != "0" ] || echo "    create output: $race_out"
tmux kill-window -t "work:=RaceWin" 2>/dev/null
_ws_edit 'del(.windows[] | select(.label == "RaceWin")) | del(.commands["kiro-race"])'

# ---------------------------------------------------------------------------
# Test 3: Stop busy agent → should fail
# ---------------------------------------------------------------------------
echo ""
echo "=== Test 3: Stop busy agent ==="

# Create a window showing "Kiro is working"
BUSY_PROJ_DIR="$TMPDIR_TEST/busy-project"
mkdir -p "$BUSY_PROJ_DIR"
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label BusyTest --dir "$BUSY_PROJ_DIR" --group cold 2>&1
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
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label RedrawTest --dir "$REDRAW_DIR" --group cold 2>&1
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
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label BannerTest --dir "$BANNER_PROJ" --group cold 2>&1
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
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label LockTest --dir "$LOCK_PROJ_DIR" --group cold 2>&1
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
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label CkptTest --dir "$CKPT_PROJ" --group cold 2>&1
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
