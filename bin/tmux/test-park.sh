#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-park.sh — Test tmux-window-park, tmux-window-resume, and named worker lifecycle
set -uo pipefail

[ "${_TMUX_TEST_ISOLATED:-}" = "1" ] || { echo "FATAL: must run via run-tests-safe.sh" >&2; exit 1; }

# shellcheck source=test-graph-guard.sh
source "$(cd "$(dirname "$0")" && pwd)/test-graph-guard.sh"
nm_refuse_hosted_graph

# Poll (up to 15s) until window $1 shows the fake-kiro idle prompt.
# A fixed sleep raced on a loaded host (park saw no prompt -> "busy").
wait_fake_prompt() {
  local i
  for i in $(seq 1 75); do
    tmux capture-pane -t "work:=$1" -p 2>/dev/null | grep -q '^›  ask a question or describe a task ↵' && return 0
    sleep 0.2
  done
  echo "  (fake-kiro prompt not seen in $1 after 15s)" >&2
  return 1
}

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

# Create workspace.json with test entries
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

# ---------------------------------------------------------------------------
# Fake kiro — prints a resume-id line on exit (simulates /quit behavior)
# ---------------------------------------------------------------------------
FAKE_KIRO="$TMPDIR_TEST/fake-kiro"
cat > "$FAKE_KIRO" <<'SCRIPT'
#!/bin/bash
# Fake kiro-cli: shows idle prompt, waits for /quit, prints resume-id
stty -echo 2>/dev/null  # like kiro's TUI: keys are not echoed
echo ""
echo "›  ask a question or describe a task ↵"
# /context (sent by park before /quit) leaves kiro idle;
# /quit exits.
while IFS= read -r _input 2>/dev/null; do
  case "$_input" in *"/quit"*) break ;; esac
  echo "›  ask a question or describe a task ↵"
done
RESUME_ID="12345678-abcd-ef01-2345-678901234567"
echo ""
[ -n "${FAKE_NO_RESUME:-}" ] || echo "Resume with: kiro-cli --resume-id $RESUME_ID"
exit 0
SCRIPT
chmod +x "$FAKE_KIRO"

# ---------------------------------------------------------------------------
# Test 1: Create a window, park it, verify workspace.json
# ---------------------------------------------------------------------------
echo "=== Test 1: Park a window ==="

# Create a window running fake-kiro
PROJ_DIR="$TMPDIR_TEST/test-project"
mkdir -p "$PROJ_DIR"
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label ParkTest --dir "$PROJ_DIR" --group cold 2>&1

# Verify window exists
win_exists=$(tmux list-windows -t work -F '#{window_name}' | grep -cx 'ParkTest')
check "window created" "$((win_exists == 1))"

# Send the fake-kiro command to the window pane
PARK_WIN_IDX=$(tmux list-windows -t work -F '#{window_index} #{window_name}' \
  | awk '$2 == "ParkTest" {print $1}')
tmux send-keys -t "work:$PARK_WIN_IDX" "$FAKE_KIRO" Enter
wait_fake_prompt ParkTest || check "fake-kiro prompt rendered before park" 0

# Park it
"$SCRIPT_DIR/tmux-window-park" ParkTest 2>&1 || true

# Verify parked in workspace.json
parked=$(jq -r '.windows[] | select(.label == "ParkTest") | .parked' "$WORKSPACE")
check "parked is true" "$([ "$parked" = "true" ] && echo 1 || echo 0)"

# Verify resume_id captured
resume_id=$(jq -r '.windows[] | select(.label == "ParkTest") | .resume_id' "$WORKSPACE")
check "resume_id captured" "$([ "$resume_id" = "12345678-abcd-ef01-2345-678901234567" ] && echo 1 || echo 0)"

# Verify window is killed
win_exists=$(tmux list-windows -t work -F '#{window_name}' | grep -cx 'ParkTest')
check "window killed after park" "$((win_exists == 0))"

# ---------------------------------------------------------------------------
# Test 1r: no id on screen: park records the id the prompt hook recorded
# ---------------------------------------------------------------------------
echo ""
echo "=== Test 1r: Park falls back to the recorded harness session ==="
PREC_DIR="$TMPDIR_TEST/park-rec"
mkdir -p "$PREC_DIR/neptune-memory-state"
printf '{"harness":"kiro-cli","session_id":"sess_park-rec-1","updated":"2026-12-13T00:00:00Z"}\n' \
  > "$PREC_DIR/neptune-memory-state/harness-session"
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label ParkRec --dir "$PREC_DIR" --group cold 2>&1
PREC_IDX=$(tmux list-windows -t work -F '#{window_index} #{window_name}' | awk '$2 == "ParkRec" {print $1}')
tmux send-keys -t "work:$PREC_IDX" "FAKE_NO_RESUME=1 $FAKE_KIRO" Enter
wait_fake_prompt ParkRec || check "fake-kiro prompt rendered before park (ParkRec)" 0
"$SCRIPT_DIR/tmux-window-park" ParkRec 2>&1 || true
prec_id=$(jq -r '.windows[] | select(.label == "ParkRec") | .resume_id' "$WORKSPACE")
check "park records the hook's id when the screen has none" "$([ "$prec_id" = "sess_park-rec-1" ] && echo 1 || echo 0)"
check "ParkRec parked" "$(jq -r '.windows[] | select(.label == "ParkRec") | .parked' "$WORKSPACE" | grep -qx true && echo 1 || echo 0)"
# A headless run while parked started a new session: resume picks it up
printf '{"harness":"kiro-cli","session_id":"sess_park-later-2","updated":"2026-12-13T01:00:00Z"}\n' \
  > "$PREC_DIR/neptune-memory-state/harness-session"
"$SCRIPT_DIR/tmux-window-resume" ParkRec >/dev/null 2>&1 || true
prec_id=$(jq -r '.windows[] | select(.label == "ParkRec") | .resume_id' "$WORKSPACE")
check "resume copies the newer record into resume_id" "$([ "$prec_id" = "sess_park-later-2" ] && echo 1 || echo 0)"

# ---------------------------------------------------------------------------
# Test 2: Resume the parked window
# ---------------------------------------------------------------------------
echo ""
echo "=== Test 2: Resume a parked window ==="

"$SCRIPT_DIR/tmux-window-resume" ParkTest 2>&1 || true

# Verify window exists again
win_exists=$(tmux list-windows -t work -F '#{window_name}' | grep -cx 'ParkTest')
check "window restored after resume" "$((win_exists == 1))"

# Verify parked cleared
parked=$(jq -r '.windows[] | select(.label == "ParkTest") | .parked' "$WORKSPACE")
check "parked cleared after resume" "$([ "$parked" = "null" ] || [ "$parked" = "false" ] && echo 1 || echo 0)"

# Verify resume_id preserved (breadcrumb)
resume_id=$(jq -r '.windows[] | select(.label == "ParkTest") | .resume_id' "$WORKSPACE")
check "resume_id preserved as breadcrumb" "$([ -n "$resume_id" ] && [ "$resume_id" != "null" ] && echo 1 || echo 0)"

# ---------------------------------------------------------------------------
# Test 3: Park already-parked → should fail
# ---------------------------------------------------------------------------
echo ""
echo "=== Test 3: Park already-parked window ==="

# First park it again
tmux send-keys -t "work:ParkTest" "$FAKE_KIRO" Enter
wait_fake_prompt ParkTest || check "fake-kiro prompt rendered before park" 0
"$SCRIPT_DIR/tmux-window-park" ParkTest 2>&1 || true

# Try to park again — should fail with "already parked"
park_output=$("$SCRIPT_DIR/tmux-window-park" ParkTest 2>&1; true)
check "double-park fails with 'already parked'" "$(echo "$park_output" | grep -qi 'already parked' && echo 1 || echo 0)"

# ---------------------------------------------------------------------------
# Test 4: Resume non-parked → should fail
# ---------------------------------------------------------------------------
echo ""
echo "=== Test 4: Resume non-parked window ==="

# Resume to get a live window back
"$SCRIPT_DIR/tmux-window-resume" ParkTest 2>&1 || true

# Try resume again — should fail
resume_output=$("$SCRIPT_DIR/tmux-window-resume" ParkTest 2>&1) || true
check "resume non-parked fails gracefully" "$(echo "$resume_output" | grep -qi 'not parked\|already\|running' && echo 1 || echo 0)"

# ---------------------------------------------------------------------------
# Test 5: nm-session-list shows correct states
# ---------------------------------------------------------------------------
echo ""
echo "=== Test 5: nm-session-list ==="

# Park ParkTest again
tmux send-keys -t "work:ParkTest" "$FAKE_KIRO" Enter
wait_fake_prompt ParkTest || check "fake-kiro prompt rendered before park" 0
"$SCRIPT_DIR/tmux-window-park" ParkTest 2>&1 || true

session_output=$("$SCRIPT_DIR/nm-session-list" 2>&1) || true
check "nm-session-list shows parked" "$(echo "$session_output" | grep -q 'parked' && echo 1 || echo 0)"

# ---------------------------------------------------------------------------
# Tests 6-14: a create that does not launch deploys the run dir.
# commands.kiro carries a fake bin/setup step. Like the real one it runs in
# the run dir, takes the workspace.json lock (so a deploy under create's
# flock would deadlock here, not only in production), and writes
# neptune-memory/, the agent config and the session file from the entry.
# kiro-cli on PATH would mark a launch.
# ---------------------------------------------------------------------------
echo ""
echo "=== Test 6: --parked without --template deploys the run dir ==="
FAKE_SRC="$TMPDIR_TEST/src"; mkdir -p "$FAKE_SRC/bin" "$TMPDIR_TEST/fbin"
cat > "$FAKE_SRC/bin/setup" <<'SEOF'
#!/usr/bin/env python3
import fcntl, json, os, sys, time
cwd = os.getcwd()
ws_path = os.environ["NEPTUNE_MEMORY_WORKSPACE"]
lk = open(ws_path + ".lock", "a")
for _ in range(50):  # the real setup's session_id fill-in takes this lock
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB); break
    except BlockingIOError:
        time.sleep(0.1)
else:
    sys.exit("fake setup: workspace.json lock held by the caller (deadlock)")
fcntl.flock(lk, fcntl.LOCK_UN)
if os.environ.get("FAKE_SETUP_SLEEP"):
    time.sleep(int(os.environ["FAKE_SETUP_SLEEP"]))
if os.environ.get("FAKE_SETUP_FAIL"):
    sys.exit("✗ fake setup: forced failure")
if os.environ.get("FAKE_SETUP_NOOP"):
    sys.exit(0)
with open(ws_path) as f:
    ws = json.load(f)
entry = next(w for w in ws["windows"]
             if os.path.realpath(os.path.expanduser(w["directory"])) == os.path.realpath(cwd))
os.makedirs(".kiro/agents", exist_ok=True)
json.dump({"name": os.environ.get("FAKE_AGENT_ARG", "")}, open(".kiro/agents/NeptuneMemory.json", "w"))
os.makedirs("neptune-memory.staging/bin", exist_ok=True)
if os.path.isdir("neptune-memory"):
    os.rename("neptune-memory", "neptune-memory.old")
os.rename("neptune-memory.staging", "neptune-memory")
if os.path.isdir("neptune-memory.old"):
    import shutil; shutil.rmtree("neptune-memory.old")
os.makedirs("neptune-memory-state", exist_ok=True)
open("neptune-memory-state/session-id", "w").write(entry["session_id"] + "\n")
open("setup-ran", "w").write(os.environ.get("DEPLOY_MARK", "") + " " + " ".join(sys.argv[1:]) + "\n")
SEOF
chmod +x "$FAKE_SRC/bin/setup"
printf '#!/bin/sh\ntouch "$PWD/kiro-launched"\n' > "$TMPDIR_TEST/fbin/kiro-cli"; chmod +x "$TMPDIR_TEST/fbin/kiro-cli"
_SAVED_WS=$(cat "$WORKSPACE")
jq --arg c "(export DEPLOY_MARK=from-template FAKE_AGENT_ARG=\${AGENT} && python3 $FAKE_SRC/bin/setup --agent \${AGENT} && kiro-cli chat --agent \${AGENT})" \
  '.commands.kiro = $c' "$WORKSPACE" > "$WORKSPACE.tmp" && mv "$WORKSPACE.tmp" "$WORKSPACE"
mk() { PATH="$TMPDIR_TEST/fbin:$PATH" "$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} "$@" 2>&1; }
entry_of() { jq -c --arg l "$1" 'first(.windows[] | select(.label == $l)) // empty' "$WORKSPACE"; }
ws_ok() { jq -e '.windows | type == "array"' "$WORKSPACE" >/dev/null 2>&1; }

PD="$TMPDIR_TEST/parked-deploy"
out6=$(mk --label ParkDeploy --parked --dir "$PD"); rc6=$?
sid6=$(entry_of ParkDeploy | jq -r '.session_id // empty')
check "parked create succeeds" "$([ "$rc6" = 0 ] && echo 1 || echo 0)"
check "entry has a minted session_id" "$([[ "$sid6" =~ ^session/s-[0-9a-f]{12}$ ]] && echo 1 || echo 0)"
check "run dir has neptune-memory/" "$([ -d "$PD/neptune-memory" ] && echo 1 || echo 0)"
check "run dir has the .kiro agent config" "$([ -f "$PD/.kiro/agents/NeptuneMemory.json" ] && echo 1 || echo 0)"
check "session file matches the entry" "$([ -n "$sid6" ] && [ "$(tr -d '[:space:]' < "$PD/neptune-memory-state/session-id" 2>/dev/null)" = "$sid6" ] && echo 1 || echo 0)"
check "setup ran in the run dir with the template's env and \${AGENT}" "$([ "$(cat "$PD/setup-ran" 2>/dev/null)" = "from-template --agent NeptuneMemory" ] && echo 1 || echo 0)"
check "no kiro launched" "$([ -e "$PD/setup-ran" ] && [ ! -e "$PD/kiro-launched" ] && echo 1 || echo 0)"
_wins=$(tmux list-windows -t work -F '#{window_name}') && _wok=1 || _wok=0
check "no tmux window for the parked agent" "$([ "$_wok" = 1 ] && ! printf '%s\n' "$_wins" | grep -qx ParkDeploy && echo 1 || echo 0)"
[ "$rc6" = 0 ] || echo "$out6" | sed 's/^/    /'

echo ""
echo "=== Test 7: a failed deploy refuses and rolls back ==="
PF="$TMPDIR_TEST/parked-fail"
out7=$(FAKE_SETUP_FAIL=1 mk --label ParkFail --parked --dir "$PF"); rc7=$?
check "create fails" "$([ "$rc7" != 0 ] && echo 1 || echo 0)"
check "error says it was rolled back" "$(echo "$out7" | grep -q 'not created; workspace.json rolled back' && echo 1 || echo 0)"
check "setup's error line is shown" "$(echo "$out7" | grep -q 'forced failure' && echo 1 || echo 0)"
check "the deploy command is not printed" "$(echo "$out7" | grep -q 'DEPLOY_MARK' && echo 0 || echo 1)"
check "workspace.json still valid" "$(ws_ok && echo 1 || echo 0)"
check "entry rolled back" "$([ -z "$(entry_of ParkFail)" ] && echo 1 || echo 0)"
check "other entries kept" "$([ -n "$(entry_of ParkDeploy)" ] && [ -n "$(entry_of ParkTest)" ] && echo 1 || echo 0)"

echo ""
echo "=== Test 8: a window created without --start deploys too ==="
WD="$TMPDIR_TEST/window-deploy"
out8=$(mk --label WinDeploy --dir "$WD"); rc8=$?
sid8=$(entry_of WinDeploy | jq -r '.session_id // empty')
check "window create succeeds" "$([ "$rc8" = 0 ] && echo 1 || echo 0)"
check "window entry has a minted session_id" "$([[ "$sid8" =~ ^session/s-[0-9a-f]{12}$ ]] && echo 1 || echo 0)"
check "window run dir deployed with the entry's session" "$([ -d "$WD/neptune-memory" ] && [ "$(tr -d '[:space:]' < "$WD/neptune-memory-state/session-id" 2>/dev/null)" = "$sid8" ] && echo 1 || echo 0)"
check "no kiro launched in the window dir" "$([ -e "$WD/setup-ran" ] && [ ! -e "$WD/kiro-launched" ] && echo 1 || echo 0)"
[ "$rc8" = 0 ] || echo "$out8" | sed 's/^/    /'
tmux kill-window -t "work:=WinDeploy" 2>/dev/null || true

echo ""
echo "=== Test 9: a failed window deploy kills the window and the entry ==="
out9=$(FAKE_SETUP_FAIL=1 mk --label WinFail --dir "$TMPDIR_TEST/window-fail"); rc9=$?
check "window create fails" "$([ "$rc9" != 0 ] && echo 1 || echo 0)"
check "window entry rolled back" "$([ -z "$(entry_of WinFail)" ] && ws_ok && echo 1 || echo 0)"
_wins=$(tmux list-windows -t work -F '#{window_name}') && _wok=1 || _wok=0
check "window killed" "$([ "$_wok" = 1 ] && ! printf '%s\n' "$_wins" | grep -qx WinFail && echo 1 || echo 0)"

echo ""
echo "=== Test 10: a parked reuse keeps its session; a failed redeploy restores the entry ==="
before10=$(entry_of ParkDeploy)
out10=$(mk --label ParkDeploy --parked --dir "$PD"); rc10=$?
check "parked reuse succeeds" "$([ "$rc10" = 0 ] && echo 1 || echo 0)"
check "parked reuse keeps session_id" "$([ "$(entry_of ParkDeploy | jq -r .session_id)" = "$sid6" ] && echo 1 || echo 0)"
before10=$(entry_of ParkDeploy)
out10b=$(FAKE_SETUP_FAIL=1 mk --label ParkDeploy --parked --dir "$PD"); rc10b=$?
check "failed redeploy refused" "$([ "$rc10b" != 0 ] && echo 1 || echo 0)"
check "entry restored exactly" "$([ "$(entry_of ParkDeploy)" = "$before10" ] && echo 1 || echo 0)"
[ "$rc10" = 0 ] || echo "$out10" | sed 's/^/    /'

echo ""
echo "=== Test 11: a deploy that writes nothing is refused ==="
out11=$(FAKE_SETUP_NOOP=1 mk --label ParkNoop --parked --dir "$TMPDIR_TEST/parked-noop"); rc11=$?
check "no-op deploy refused" "$([ "$rc11" != 0 ] && echo "$out11" | grep -q 'did not write' && echo 1 || echo 0)"
check "no-op entry rolled back" "$([ -z "$(entry_of ParkNoop)" ] && echo 1 || echo 0)"
# A stale copy from before does not pass for a fresh deploy.
out11b=$(FAKE_SETUP_NOOP=1 mk --label ParkDeploy --parked --dir "$PD"); rc11b=$?
check "stale run dir does not pass a no-op redeploy" "$([ "$rc11b" != 0 ] && echo 1 || echo 0)"

echo ""
echo "=== Test 12: a hung deploy times out and rolls back ==="
out12=$(NM_DEPLOY_TIMEOUT=1 FAKE_SETUP_SLEEP=20 mk --label ParkSlow --parked --dir "$TMPDIR_TEST/parked-slow"); rc12=$?
check "timeout refused" "$([ "$rc12" != 0 ] && echo "$out12" | grep -q 'timed out' && echo 1 || echo 0)"
check "timeout entry rolled back" "$([ -z "$(entry_of ParkSlow)" ] && echo 1 || echo 0)"

echo ""
echo "=== Test 12b: SIGTERM during the deploy stops it and rolls back at once ==="
FAKE_SETUP_SLEEP=60 PATH="$TMPDIR_TEST/fbin:$PATH" "$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} \
  --label ParkKill --parked --dir "$TMPDIR_TEST/parked-kill" > "$TMPDIR_TEST/kill.out" 2>&1 &
_kp=$!
for _i in $(seq 1 50); do [ -n "$(entry_of ParkKill)" ] && break; sleep 0.2; done
sleep 1
_t0=$(date +%s)
kill -TERM "$_kp" 2>/dev/null
wait "$_kp" 2>/dev/null
_dt=$(( $(date +%s) - _t0 ))
_left=0  # the fake setup still running? (/proc: the CI image has no pgrep)
for _f in /proc/[0-9]*/cmdline; do
  tr '\0' ' ' 2>/dev/null < "$_f" | grep -q "^python3 $FAKE_SRC/bin/setup" && _left=1
done
check "interrupted create exits within 10s (not after the deploy)" "$([ "$_dt" -le 10 ] && echo 1 || echo 0)"
check "interrupted create rolled back" "$([ -z "$(entry_of ParkKill)" ] && ws_ok && echo 1 || echo 0)"
check "interrupt reported" "$(grep -q 'interrupted' "$TMPDIR_TEST/kill.out" && echo 1 || echo 0)"
check "no deploy left running, .worker-lock free" "$([ "$_left" = 0 ] && flock -n "$TMPDIR_TEST/parked-kill/.worker-lock" true && echo 1 || echo 0)"

echo ""
echo "=== Test 13: a running named worker blocks the create ==="
PL="$TMPDIR_TEST/parked-locked"; mkdir -p "$PL"
exec 6>"$PL/.worker-lock"; flock 6
out13=$(mk --label ParkLocked --parked --dir "$PL"); rc13=$?
flock -u 6; exec 6>&-
check "create refused while .worker-lock is held" "$([ "$rc13" != 0 ] && echo "$out13" | grep -q 'worker is running' && echo 1 || echo 0)"
check "nothing written for the locked dir" "$([ -z "$(entry_of ParkLocked)" ] && [ ! -e "$PL/setup-ran" ] && echo 1 || echo 0)"

echo ""
echo "=== Test 14: a template with no bin/setup step deploys nothing ==="
jq '.commands.kiro = "echo kiro"' "$WORKSPACE" > "$WORKSPACE.tmp" && mv "$WORKSPACE.tmp" "$WORKSPACE"
PN="$TMPDIR_TEST/parked-nosetup"
out14=$(mk --label ParkNoSetup --parked --dir "$PN"); rc14=$?
check "create succeeds with a note" "$([ "$rc14" = 0 ] && echo "$out14" | grep -q 'no bin/setup step' && echo 1 || echo 0)"
check "no-setup entry still gets a session_id" "$([[ "$(entry_of ParkNoSetup | jq -r '.session_id // empty')" =~ ^session/s-[0-9a-f]{12}$ ]] && echo 1 || echo 0)"
printf '%s\n' "$_SAVED_WS" > "$WORKSPACE"

# ---------------------------------------------------------------------------
# Cleanup: kill the test window if still there
# ---------------------------------------------------------------------------
tmux kill-window -t "work:ParkTest" 2>/dev/null || true

echo ""
echo "=== Results: $PASS passed, $FAIL failed ==="
((FAIL == 0)) && exit 0 || exit 1
