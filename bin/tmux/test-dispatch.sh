#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-dispatch.sh — Test tmux-dispatch-task prompt detection, arg parsing, dispatch
# Note: no -e — tests check exit codes via rc_of which needs non-zero to not abort
set -uo pipefail

[ "${_TMUX_TEST_ISOLATED:-}" = "1" ] || { echo "FATAL: must run via run-tests-safe.sh" >&2; exit 1; }

PASS=0 FAIL=0
check() {
  local desc="$1" ok="$2"
  if ((ok)); then echo "  ✓ $desc"; ((PASS++))
  else echo "  ✗ $desc"; ((FAIL++)); fi
}

# Capture exit code without set -e interference
rc_of() { "$@" >/dev/null 2>&1; echo "$?"; }

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DISPATCH="$SCRIPT_DIR/tmux-dispatch-task"
SESSION="work"  # isolated test server uses 'work'

# ===========================================================================
# Argument parsing
# ===========================================================================
echo "Argument parsing:"

rc=$(rc_of "$DISPATCH" --help)
check "ARG01: --help exits 0" "$(( rc == 0 ? 1 : 0 ))"

rc=$(rc_of "$DISPATCH")
check "ARG02: missing --label exits 1" "$(( rc == 1 ? 1 : 0 ))"

rc=$(rc_of "$DISPATCH" --label foo)
check "ARG03: missing --task exits 1" "$(( rc == 1 ? 1 : 0 ))"

rc=$(rc_of "$DISPATCH" --label foo --task "INVALID")
check "ARG04: invalid task ID exits 1" "$(( rc == 1 ? 1 : 0 ))"

rc=$(rc_of "$DISPATCH" --label foo --task "T-00008015" --session "evil;rm -rf")
check "ARG05: invalid session name exits 1" "$(( rc == 1 ? 1 : 0 ))"

rc=$(rc_of "$DISPATCH" --label foo --task "T-00008015" --bogus)
check "ARG06: unknown option exits 1" "$(( rc == 1 ? 1 : 0 ))"

# Full task IRI should extract short ID, then fail on window not found
rc=$(rc_of "$DISPATCH" --label nonexistent --task "https://example.com/task/T-00008015" --session "$SESSION")
check "ARG07: full IRI accepted, exits 3 (not found)" "$(( rc == 3 ? 1 : 0 ))"

# ===========================================================================
# Window not found
# ===========================================================================
echo ""
echo "Window resolution:"

rc=$(rc_of "$DISPATCH" --label nonexistent-agent --task T-00008015 --session "$SESSION")
check "WIN01: nonexistent window exits 3" "$(( rc == 3 ? 1 : 0 ))"

# ===========================================================================
# Staging session — break-pane, placeholder, dispatch
# ===========================================================================
echo ""
echo "Staging session:"

# Clean any stale staging state from prior test runs
# Pool: staging sessions are ${SESSION}-staging-{N}
tmux kill-session -t "${SESSION}-staging-0" 2>/dev/null || true
rm -rf "${HOME:?}/.local/share/neptune-memory/dispatch"/*/staging/slot-* 2>/dev/null || true
rm -rf /tmp/tmux-dispatch-mirror-??????/ 2>/dev/null || true

# Create a test window with a process named kiro-cli (passes agent-ready check)
tmux new-window -t "$SESSION" -n "dispatch-test" "exec -a kiro-cli python3 ${SCRIPT_DIR}/../../test/fake-kiro.py"
sleep 2

# Dispatch should break-pane to staging, paste in staging
# Capture stdout (staging info) and stderr separately
DISPATCH_OUT=$(mktemp)
DISPATCH_ERR=$(mktemp)
"$DISPATCH" --label dispatch-test --task T-00008015 --session "$SESSION" \
  >"$DISPATCH_OUT" 2>"$DISPATCH_ERR" || true
OUTPUT=$(cat "$DISPATCH_OUT")
ERROUT=$(cat "$DISPATCH_ERR")
rm -f "$DISPATCH_OUT" "$DISPATCH_ERR"

# Check dispatch output contains staging info
HAS_STAGING=$(echo "$OUTPUT" | grep -c 'STAGING_PANE_ID' || true)
check "STG01: dispatch outputs staging pane ID" "$(( HAS_STAGING > 0 ? 1 : 0 ))"

HAS_WIN=$(echo "$OUTPUT" | grep -c 'LABEL=' || true)
check "STG02: dispatch outputs label" "$(( HAS_WIN > 0 ? 1 : 0 ))"

HAS_FIFO=$(echo "$OUTPUT" | grep -c 'MIRROR_FIFO' || true)
check "STG03: dispatch outputs mirror FIFO path" "$(( HAS_FIFO > 0 ? 1 : 0 ))"

HAS_SLOT=$(echo "$OUTPUT" | grep -c 'STAGING_SLOT' || true)
check "STG03b: dispatch outputs staging slot" "$(( HAS_SLOT > 0 ? 1 : 0 ))"

# After dispatch, a staging session should exist
STAGING_EXISTS=$(tmux has-session -t "${SESSION}-staging-0" 2>/dev/null && echo 1 || echo 0)
check "STG04: staging session exists after dispatch" "$(( STAGING_EXISTS == 1 ? 1 : 0 ))"

# Clean up — kill staging session and any placeholder
tmux kill-session -t "${SESSION}-staging-0" 2>/dev/null || true
tmux kill-window -t "${SESSION}:=dispatch-test" 2>/dev/null || true
rm -rf "${HOME:?}/.local/share/neptune-memory/dispatch"/*/staging/slot-* 2>/dev/null || true
rm -rf /tmp/tmux-dispatch-mirror-??????/ 2>/dev/null || true

# ===========================================================================
# Temp file cleanup
# ===========================================================================
echo ""
echo "Temp file handling:"

BEFORE=$(find /tmp -maxdepth 1 -name 'tmux-dispatch-*' 2>/dev/null | wc -l)
rc_of "$DISPATCH" --label nonexistent --task T-00008015 --session "$SESSION" >/dev/null
AFTER=$(find /tmp -maxdepth 1 -name 'tmux-dispatch-*' 2>/dev/null | wc -l)
check "TMP01: temp files cleaned up after failed dispatch" "$(( AFTER <= BEFORE ? 1 : 0 ))"

# ===========================================================================
# Input sanitization — regex metacharacters in label
# ===========================================================================
echo ""
echo "Input sanitization:"

tmux new-window -t "$SESSION" -n "test-agent" 2>/dev/null
tmux new-window -t "$SESSION" -n "test-agent-2" 2>/dev/null
sleep 0.2

# "test-.*" should NOT match "test-agent" via regex — grep -F prevents this
rc=$(rc_of "$DISPATCH" --label "test-.*" --task T-00008015 --session "$SESSION")
check "SAN01: regex metachar in label exits 1 (invalid label)" "$(( rc == 1 ? 1 : 0 ))"

# Clean up
tmux kill-window -t "${SESSION}:test-agent" 2>/dev/null || true
tmux kill-window -t "${SESSION}:test-agent-2" 2>/dev/null || true

# ===========================================================================
# Summary
# ===========================================================================
echo ""
echo "=== Results: $PASS passed, $FAIL failed ==="
[ "$FAIL" -eq 0 ] || exit 1
