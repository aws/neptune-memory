#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-staging-dispatch.sh — Test staging session dispatch (v2)
#
# Tests the staging session model:
# - tmux-dispatch-task: break-pane to staging, paste, return
# - tmux-dispatch-placeholder: mirror output, forward ESC/Ctrl-C
#
# These tests run in an isolated tmux server (via run-tests-safe.sh).
# Note: no -e — tests check exit codes via rc_of which needs non-zero to not abort
set -uo pipefail

[ "${_TMUX_TEST_ISOLATED:-}" = "1" ] || { echo "FATAL: must run via run-tests-safe.sh" >&2; exit 1; }

PASS=0 FAIL=0
check() {
  local desc="$1" ok="$2"
  if ((ok)); then echo "  ✓ $desc"; ((PASS++))
  else echo "  ✗ $desc"; ((FAIL++)); fi
}

rc_of() { "$@" >/dev/null 2>&1; echo "$?"; }

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DISPATCH="$SCRIPT_DIR/tmux-dispatch-task"
PLACEHOLDER="$SCRIPT_DIR/tmux-dispatch-placeholder"
SESSION="work"

# ===========================================================================
# STG01-04: Arg parsing (same as v1 but with new --staging-session arg)
# ===========================================================================
echo "Staging dispatch arg parsing:"

rc=$(rc_of "$DISPATCH" --help)
check "STG01: --help exits 0" "$(( rc == 0 ? 1 : 0 ))"

rc=$(rc_of "$DISPATCH")
check "STG02: missing --label exits 1" "$(( rc == 1 ? 1 : 0 ))"

rc=$(rc_of "$DISPATCH" --label foo)
check "STG03: missing --task exits 1" "$(( rc == 1 ? 1 : 0 ))"

rc=$(rc_of "$DISPATCH" --label foo --task "INVALID")
check "STG04: invalid task ID exits 1" "$(( rc == 1 ? 1 : 0 ))"

# ===========================================================================
# STG05: Window not found → exit 3
# ===========================================================================
echo ""
echo "Window lookup:"
rc=$(rc_of "$DISPATCH" --label "nonexistent-window-xyz" --task "T-00008025")
check "STG05: nonexistent window exits 3" "$(( rc == 3 ? 1 : 0 ))"

# ===========================================================================
# STG06-08: Staging session lifecycle
# ===========================================================================
echo ""
echo "Staging session lifecycle:"

# Clean any stale staging state from prior tests in this suite
# Pool: staging sessions are ${SESSION}-staging-{N}
# Tests use a single-slot pool, so only slot 0 exists
tmux kill-session -t "${SESSION}-staging-0" 2>/dev/null || true
rm -rf "${HOME:?}/.local/share/neptune-memory/dispatch"/*/staging/slot-* 2>/dev/null || true
rm -rf /tmp/tmux-dispatch-mirror-??????/ 2>/dev/null || true

# Create a test agent window with a shell (simulates kiro idle prompt)
AGENT_WIN="stg-test-agent"
tmux new-window -t "${SESSION}" -n "$AGENT_WIN" "exec -a kiro-cli python3 ${SCRIPT_DIR}/../../test/fake-kiro.py"
sleep 0.3

# Simulate kiro idle prompt by printing the prompt marker
tmux send-keys -t "${SESSION}:=${AGENT_WIN}" "printf '\\u203a ask a question or describe a task '" Enter
sleep 0.3

# STG06: Dispatch should break-pane to staging, paste in staging
# For now just verify the window exists and can be targeted
rc=$(rc_of "$DISPATCH" --label "$AGENT_WIN" --task "T-00008015" --session "$SESSION")
# The dispatch may fail because the staging break-pane changes things,
# but we care about exit code semantics:
# - 0 = dispatched (break-pane + paste succeeded)
# - 2 = prompt busy
# - 3 = window not found
check "STG06: dispatch to test agent exits 0 or processes correctly" "$(( rc != 1 ? 1 : 0 ))"

# STG07: After dispatch, agent pane should be in staging session (not work)
# Pool: check all staging-N sessions for panes
STAGING_PANES=0
for _ss in $(tmux list-sessions -F '#{session_name}' 2>/dev/null | grep "^${SESSION}-staging-" || true); do
  _sp=$(tmux list-panes -t "$_ss" -F '#{pane_id}' 2>/dev/null | wc -l)
  STAGING_PANES=$((STAGING_PANES + _sp))
done
check "STG07: staging session has pane(s) after dispatch" "$(( STAGING_PANES > 0 ? 1 : 0 ))"

# STG08: the agent is idle and the pool has a free slot, so the dispatch
# succeeds, and the work session then shows the placeholder window. Both are
# asserted on every run: a failed dispatch fails both.
check "STG08: dispatch to the idle test agent exits 0 (rc=$rc)" "$(( rc == 0 ? 1 : 0 ))"
WORK_OUTPUT=$(tmux capture-pane -t "${SESSION}:=${AGENT_WIN}" -p 2>/dev/null || true)
HAS_PLACEHOLDER=$(echo "$WORK_OUTPUT" | grep -c '\[dispatch\]\|ESC to cancel\|executing task\|running task' || true)
check "STG08: placeholder visible in work session" "$(( HAS_PLACEHOLDER > 0 ? 1 : 0 ))"

# ===========================================================================
# Cleanup staging artifacts, then verify no leftovers
# ===========================================================================
tmux kill-window -t "${SESSION}:=${AGENT_WIN}" 2>/dev/null || true
tmux kill-session -t "${SESSION}-staging-0" 2>/dev/null || true
rm -rf "${HOME:?}/.local/share/neptune-memory/dispatch"/*/staging/slot-* 2>/dev/null || true
rm -rf /tmp/tmux-dispatch-mirror-??????/ 2>/dev/null || true

echo ""
echo "Cleanup:"
LEFTOVER_TMP=$(find /tmp -maxdepth 1 -name 'tmux-dispatch-*' -mmin -1 2>/dev/null | wc -l)
LEFTOVER_FIFO=$(find /tmp -maxdepth 1 -name 'tmux-dispatch-mirror-??????' -mmin -1 2>/dev/null | wc -l)
LEFTOVER_MARKER=$(find "${HOME:?}/.local/share/neptune-memory/dispatch" -path '*/staging/slot-*' -mmin -1 2>/dev/null | wc -l)
TOTAL_LEFTOVER=$((LEFTOVER_TMP + LEFTOVER_FIFO + LEFTOVER_MARKER))
check "STG09: no leftover dispatch temp/fifo/marker files after cleanup" "$(( TOTAL_LEFTOVER == 0 ? 1 : 0 ))"

# ===========================================================================
# STG10: Input sanitization — regex metachar in label
# ===========================================================================
echo ""
echo "Input sanitization:"
rc=$(rc_of "$DISPATCH" --label "test-.*" --task "T-00008015")
check "STG10: regex metachar in label exits 1 (invalid label)" "$(( rc == 1 ? 1 : 0 ))"

# ===========================================================================
# STG11: ESC forwarding — placeholder forwards Escape to agent pane
# ===========================================================================
echo ""
echo "ESC forwarding:"

# Clean state
tmux kill-session -t "${SESSION}-staging-0" 2>/dev/null || true
rm -rf "${HOME:?}/.local/share/neptune-memory/dispatch"/*/staging/slot-* 2>/dev/null || true

# Create agent window + dispatch to staging
tmux new-window -t "$SESSION" -n "esc-test" "exec -a kiro-cli python3 ${SCRIPT_DIR}/../../test/fake-kiro.py"
sleep 0.5

ESC_OUT=$("$DISPATCH" --label esc-test --task T-00008015 --session "$SESSION" 2>/dev/null) && ESC_RC=0 || ESC_RC=$?

# Each step of the ESC path is asserted on every run; a failed step fails
# its own check and every later one (empty pane ids match nothing).
check "STG11a: dispatch to the idle ESC agent exits 0 (rc=$ESC_RC)" "$(( ESC_RC == 0 ? 1 : 0 ))"
ESC_STAGING_PANE=$(echo "$ESC_OUT" | grep 'STAGING_PANE_ID=' | cut -d= -f2 || true)
check "STG11b: dispatch reports the staging pane id" "$([[ "$ESC_STAGING_PANE" =~ ^%[0-9]+$ ]] && echo 1 || echo 0)"
# The placeholder (which forwards ESC to the staging pane) holds the window.
PLACEHOLDER_PANE=$(tmux list-windows -t "$SESSION" -F '#{window_name} #{pane_id}' \
  | grep 'esc-test' | awk '{print $2}' | head -1 || true)
check "STG11c: placeholder pane holds the esc-test window" "$([[ "$PLACEHOLDER_PANE" =~ ^%[0-9]+$ ]] && echo 1 || echo 0)"
HAS_ESC=0
if [ -n "$PLACEHOLDER_PANE" ]; then
  tmux send-keys -t "$PLACEHOLDER_PANE" Escape
  sleep 2
  # Check that the placeholder echoed the cancellation message
  PH_OUTPUT=$(tmux capture-pane -t "$PLACEHOLDER_PANE" -p 2>/dev/null || true)
  HAS_ESC=$(echo "$PH_OUTPUT" | grep -c 'Cancelling task' || true)
fi
check "STG11: ESC triggers task cancellation" "$(( HAS_ESC > 0 ? 1 : 0 ))"

# Cleanup ESC test
tmux kill-session -t "${SESSION}-staging-0" 2>/dev/null || true
tmux kill-window -t "${SESSION}:=esc-test" 2>/dev/null || true
rm -rf "${HOME:?}/.local/share/neptune-memory/dispatch"/*/staging/slot-* 2>/dev/null || true
rm -rf /tmp/tmux-dispatch-mirror-??????/ 2>/dev/null || true

# ===========================================================================
# Cleanup test windows
# ===========================================================================
tmux kill-window -t "${SESSION}:=${AGENT_WIN}" 2>/dev/null || true
tmux kill-session -t "${SESSION}-staging-0" 2>/dev/null || true

# ===========================================================================
# STG12-14: Safety invariants (game day 2026-09-13 findings)
# ===========================================================================
echo ""
echo "Safety invariants:"

# STG12: Duplicate window name → exit 1
# Create two windows with the same name (one is a stale placeholder)
STG12_WIN="stg12-dup"
tmux new-window -d -t "${SESSION}:" -n "$STG12_WIN" "sleep 60"
tmux new-window -d -t "${SESSION}:" -n "$STG12_WIN" "sleep 60"
DUP_COUNT=$(tmux list-windows -t "$SESSION" -F '#{window_name}' | grep -Fxc "$STG12_WIN" || echo 0)
rc=$(rc_of "$DISPATCH" --label "$STG12_WIN" --task T-00001200 --session "$SESSION")
# Clean up
tmux list-windows -t "$SESSION" -F '#{window_index} #{window_name}' \
  | grep "$STG12_WIN" | awk '{print $1}' \
  | while read idx; do tmux kill-window -t "${SESSION}:$idx" 2>/dev/null; done
check "STG12: duplicate window name rejects dispatch (exit 1, had $DUP_COUNT)" "$(( rc == 1 ? 1 : 0 ))"

# STG13: Agent not ready (pane running sleep, not kiro) → exit 4
STG13_WIN="stg13-notready"
tmux new-window -d -t "${SESSION}:" -n "$STG13_WIN" "sleep 3600"
sleep 2
rc=$(rc_of "$DISPATCH" --label "$STG13_WIN" --task T-00001300 --session "$SESSION")
tmux kill-window -t "${SESSION}:=${STG13_WIN}" 2>/dev/null
check "STG13: agent not ready (sleep not kiro) exits 4 (got $rc)" "$(( rc == 4 ? 1 : 0 ))"

# STG14: Exactly one window with label → dispatch proceeds (no reject)
STG14_WIN="stg14-unique"
# Clean any stale windows from STG12 duplicate test
tmux list-windows -t "$SESSION" -F '#{window_index} #{window_name}' 2>/dev/null \
  | awk '{print $1, $2}' \
  | while read idx name; do
      case "$name" in stg12-*) tmux kill-window -t "${SESSION}:$idx" 2>/dev/null ;; esac
    done
tmux new-window -d -t "${SESSION}:" -n "$STG14_WIN" "exec -a kiro-cli python3 ${SCRIPT_DIR}/../../test/fake-kiro.py"
sleep 2
UNI_COUNT=$(tmux list-windows -t "$SESSION" -F '#{window_name}' | grep -Fxc "$STG14_WIN" 2>/dev/null) || UNI_COUNT=0
# This will fail at slot acquisition (no staging root) but should NOT fail at uniqueness
rc=$(rc_of "$DISPATCH" --label "$STG14_WIN" --task T-00001400 --session "$SESSION")
tmux kill-window -t "${SESSION}:=${STG14_WIN}" 2>/dev/null
# rc should NOT be 1 (duplicate) — may be 4 (not ready) or other, but not 1
check "STG14: unique window name does not reject (rc=$rc, count=$UNI_COUNT)" "$(( rc != 1 ? 1 : 0 ))"

# STG15: --parked requires --agent-dir
rc=$(rc_of "$DISPATCH" --label test-parked --task T-00001500 --session "$SESSION" --parked)
check "STG15: --parked without --agent-dir exits 1 (got $rc)" "$(( rc == 1 ? 1 : 0 ))"

# STG16: --parked with --agent-dir and shell metachar resume_id
# Verify printf %q prevents injection
# Use explicit export so env vars propagate to the dispatch child process.
# NEPTUNE_KIRO_CMD: fast fake kiro that prints prompt and exits (no 60s wait)
_FAKE_KIRO="/tmp/fake-kiro-$$.sh"
cat > "$_FAKE_KIRO" <<'FAKEKIRO'
#!/bin/bash
echo "›  ask a question"
read -r _
FAKEKIRO
chmod +x "$_FAKE_KIRO"
# Own agent dir: --parked dispatch writes {agent-dir}/neptune-memory-state/ (never /tmp itself).
_STG_AGENT_DIR=$(mktemp -d)
# Parked launches write a kiro trust record under HOME
# (v3-workspace-trust.md): give them a private HOME, never the real ~/.kiro.
_STG_HOME=$(mktemp -d)
# Two substitution forms, one dispatch each; neither may run. The markers are
# removed first, so a leftover from an earlier run cannot decide the result.
rm -f /tmp/stg16-pwned /tmp/stg16-pwned-bt
export NEPTUNE_DISPATCH_AGENT="NeptuneMemory"
export NEPTUNE_KIRO_CMD="exec -a kiro-cli $_FAKE_KIRO"
for _evil in '$(echo pwned > /tmp/stg16-pwned)' '`echo pwned > /tmp/stg16-pwned-bt`'; do
  export NEPTUNE_DISPATCH_RESUME_ID="$_evil"
  rc=$(rc_of env HOME="$_STG_HOME" "$DISPATCH" --label test-parked --task T-00001600 --session "$SESSION" --parked --agent-dir "$_STG_AGENT_DIR")
  tmux kill-window -t "${SESSION}:=test-parked" 2>/dev/null || true
  tmux kill-session -t "${SESSION}-staging-0" 2>/dev/null || true
  find "$_STG_HOME/.local/share/neptune-memory/dispatch" -path '*/staging/slot-*' -type d -exec rm -rf {} + 2>/dev/null || true
done
unset NEPTUNE_DISPATCH_RESUME_ID NEPTUNE_DISPATCH_AGENT NEPTUNE_KIRO_CMD
check "STG16: \$(...) injection via resume_id blocked" "$([ ! -e /tmp/stg16-pwned ] && echo 1 || echo 0)"
check "STG16: backtick injection via resume_id blocked" "$([ ! -e /tmp/stg16-pwned-bt ] && echo 1 || echo 0)"
rm -f /tmp/stg16-pwned /tmp/stg16-pwned-bt

# STG17: --parked passes NEPTUNE_GRAPH_ID to kiro command
# Verify --parked + --agent-dir is accepted (doesn't exit 1 for bad args)
# Clean up stale window AND staging slots from STG16 first
tmux kill-window -t "${SESSION}:=test-parked" 2>/dev/null || true
tmux kill-session -t "${SESSION}-staging-0" 2>/dev/null || true
# Clean stale staging slot dirs (info file from STG16 lingers after session kill)
_STG_CLEAN="$_STG_HOME/.local/share/neptune-memory/dispatch"  # STG16/17 run with HOME=$_STG_HOME
find "$_STG_CLEAN" -path '*/staging/slot-*' -type d -exec rm -rf {} + 2>/dev/null || true
export NEPTUNE_KIRO_CMD="exec -a kiro-cli $_FAKE_KIRO"
export NEPTUNE_GRAPH_ID="${NEPTUNE_GRAPH_ID:-local}"
# STG17b (design G8): without an explicit engine the parked path refuses.
rc=$(env -u NEPTUNE_DISPATCH_ENGINE HOME="$_STG_HOME" "$DISPATCH" --label test-parked --task T-00001701 --session "$SESSION" --parked --agent-dir "$_STG_AGENT_DIR" >/dev/null 2>&1; echo $?)
check "STG17b: --parked without NEPTUNE_DISPATCH_ENGINE refused (rc=$rc)" "$(( rc == 1 ? 1 : 0 ))"
export NEPTUNE_DISPATCH_ENGINE=v2
# STG17c (USI Layer 1): no session for the session file -> refused, no launch.
rc=$(env -u NEPTUNE_DISPATCH_SESSION_ID HOME="$_STG_HOME" "$DISPATCH" --label test-parked --task T-00001702 --session "$SESSION" --parked --agent-dir "$_STG_AGENT_DIR" >/dev/null 2>&1; echo $?)
check "STG17c: --parked without NEPTUNE_DISPATCH_SESSION_ID refused (rc=$rc)" "$(( rc == 1 ? 1 : 0 ))"
tmux kill-session -t "${SESSION}-staging-0" 2>/dev/null || true
find "$_STG_CLEAN" -path '*/staging/slot-*' -type d -exec rm -rf {} + 2>/dev/null || true
export NEPTUNE_DISPATCH_SESSION_ID="session/s-0123456789ab"
rc=$(rc_of env HOME="$_STG_HOME" "$DISPATCH" --label test-parked --task T-00001700 --session "$SESSION" --parked --agent-dir "$_STG_AGENT_DIR")
check "STG17: session file written for the parked agent" "$([ "$(cat "$_STG_AGENT_DIR/neptune-memory-state/session-id" 2>/dev/null)" = "session/s-0123456789ab" ] && echo 1 || echo 0)"
unset NEPTUNE_KIRO_CMD NEPTUNE_DISPATCH_ENGINE NEPTUNE_DISPATCH_SESSION_ID
check "STG17: --parked with --agent-dir accepted (rc=$rc, not 1)" "$(( rc != 1 ? 1 : 0 ))"

# ===========================================================================
# STG18: unacked-bell guard (fail closed), incl. lock timeout (AutoSDE run-5102a1cd)
# Isolated XDG_STATE_HOME per call — never touches the real bell state dir.
# Only blocking cases are exercised: each must exit 6 before any pane move.
# ===========================================================================
echo ""
echo "Unacked-bell guard:"
_BELL_XDG=$(mktemp -d); mkdir -p "$_BELL_XDG/tmux-bell"
BELL_WIN="stg-bell-agent"
tmux new-window -t "${SESSION}" -n "$BELL_WIN" "exec -a kiro-cli python3 ${SCRIPT_DIR}/../../test/fake-kiro.py"
sleep 0.3
tmux send-keys -t "${SESSION}:=${BELL_WIN}" "printf '\\u203a ask a question or describe a task '" Enter
sleep 0.3
tmux set-option -w -t "${SESSION}:=${BELL_WIN}" @nm_id "BELLT" 2>/dev/null
_bidx=$(tmux display-message -p -t "${SESSION}:=${BELL_WIN}" '#{window_index}')
_bell_run() { XDG_STATE_HOME="$_BELL_XDG" "$DISPATCH" --label "$BELL_WIN" --task "T-0000180$1" --session "$SESSION" 2>&1 >/dev/null; echo "rc=$?"; }
# 18a: canonical win-{nm_id} unacked → EBUSY
printf 'bell_epoch=1\nacked=0\nactive_mins=0\n' > "$_BELL_XDG/tmux-bell/win-BELLT"
out=$(_bell_run 1)
check "STG18a: unacked canonical bell → exit 6" "$(echo "$out" | grep -q 'rc=6' && echo "$out" | grep -q 'unacked bell' && echo 1 || echo 0)"
# 18b: only legacy win-{idx} exists (migration gap), unacked → EBUSY
rm -f "$_BELL_XDG/tmux-bell/win-BELLT"
printf 'bell_epoch=1\nacked=0\nactive_mins=0\n' > "$_BELL_XDG/tmux-bell/win-$_bidx"
out=$(_bell_run 2)
check "STG18b: unacked legacy bell (gap) → exit 6" "$(echo "$out" | grep -q 'rc=6' && echo "$out" | grep -q 'unacked bell' && echo 1 || echo 0)"
# 18c: lock held >2s → EBUSY (fail closed), not "no state → allow"
( flock 7; exec sleep 6 ) 7>"$_BELL_XDG/tmux-bell/win-BELLT.lock" &
_bh=$!; sleep 0.3
out=$(_bell_run 3)
kill "$_bh" 2>/dev/null; wait "$_bh" 2>/dev/null || true
check "STG18c: bell lock held → exit 6 (fail closed)" "$(echo "$out" | grep -q 'rc=6' && echo "$out" | grep -q 'bell state locked' && echo 1 || echo 0)"
tmux kill-window -t "${SESSION}:=${BELL_WIN}" 2>/dev/null || true
rm -rf -- "${_BELL_XDG:?}"

# ===========================================================================
# Cleanup test windows
# ===========================================================================
tmux kill-window -t "${SESSION}:=${AGENT_WIN}" 2>/dev/null || true
tmux kill-session -t "${SESSION}-staging-0" 2>/dev/null || true

echo ""
rm -f "${_FAKE_KIRO:-}" 2>/dev/null
rm -rf -- "${_STG_HOME:?}" "${_STG_AGENT_DIR:?}"
echo "=== Results: $PASS passed, $FAIL failed ==="
exit $((FAIL > 0 ? 1 : 0))
