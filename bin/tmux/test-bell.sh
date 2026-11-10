#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# Test tmux-bell: entry point for ringing bells.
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
  if [ "$2" = "1" ]; then printf '  \033[32m✓\033[0m %s\n' "$1"; ((PASS++)); else printf '  \033[31m✗\033[0m %s\n' "$1"; ((FAIL++)); fi
}

mkdir -p "$BELL_STATE"
rm -f "$BELL_STATE"/pending-* "$BELL_STATE"/win-*

# --- Test 1: Creates pending file for numeric window ---
echo ""
echo "=== Test: pending file creation ==="
bash "$SCRIPT_DIR/tmux-bell" 2
check "pending-2 created" "$([[ -f "$BELL_STATE/pending-2" ]] && echo 1 || echo 0)"
ts=$(cat "$BELL_STATE/pending-2")
check "pending-2 contains timestamp" "$([[ "$ts" =~ ^[0-9]+$ ]] && echo 1 || echo 0)"

# --- Test 2: --now fires immediately (calls bell-real) ---
echo ""
echo "=== Test: --now fires immediately ==="
rm -f "$BELL_STATE/pending-2" "$BELL_STATE/win-2"
bash "$SCRIPT_DIR/tmux-bell" --now 2
check "no pending file with --now" "$([[ ! -f "$BELL_STATE/pending-2" ]] && echo 1 || echo 0)"
check "win-2 state created (bell-real fired)" "$([[ -f "$BELL_STATE/win-2" ]] && echo 1 || echo 0)"

# --- Test 3: TMUX_BELL_EXCLUDE skips excluded windows ---
echo ""
echo "=== Test: exclude filter ==="
rm -f "$BELL_STATE/pending-5"
TMUX_BELL_EXCLUDE="5,7" bash "$SCRIPT_DIR/tmux-bell" 5
check "pending-5 NOT created (excluded)" "$([[ ! -f "$BELL_STATE/pending-5" ]] && echo 1 || echo 0)"

# Non-excluded window still works
rm -f "$BELL_STATE/pending-6"
TMUX_BELL_EXCLUDE="5,7" bash "$SCRIPT_DIR/tmux-bell" 6
check "pending-6 created (not excluded)" "$([[ -f "$BELL_STATE/pending-6" ]] && echo 1 || echo 0)"

# --- Test 4: Multiple windows in one call ---
echo ""
echo "=== Test: multiple windows ==="
rm -f "$BELL_STATE"/pending-*
bash "$SCRIPT_DIR/tmux-bell" 3 4
check "pending-3 created" "$([[ -f "$BELL_STATE/pending-3" ]] && echo 1 || echo 0)"
check "pending-4 created" "$([[ -f "$BELL_STATE/pending-4" ]] && echo 1 || echo 0)"

# --- Test 5: No args prints usage and exits 1 ---
echo ""
echo "=== Test: no args ==="
output=$(bash "$SCRIPT_DIR/tmux-bell" 2>&1)
rc=$?
check "exits 1 with no args" "$([[ $rc -eq 1 ]] && echo 1 || echo 0)"
check "prints usage" "$(echo "$output" | grep -q 'Usage' && echo 1 || echo 0)"

# --- Test 6: Heat log gets entry ---
echo ""
echo "=== Test: heat log ==="
rm -f "$BELL_STATE/heat.log"
# Need a workspace with .index field for heat logging
TMPWS=$(mktemp)
printf '{"$schema":"neptune-memory-workspace-v2","windows":[{"index":2,"id":"test-win","label":"test","directory":"/tmp"}]}\n' > "$TMPWS"
tmux set-option -w -t work:2 @nm_id "test-win"
NEPTUNE_MEMORY_WORKSPACE="$TMPWS" bash "$SCRIPT_DIR/tmux-bell" 2
# Two checks, each run once on every path: a missing log fails the first and
# leaves the second nothing to match.
check "heat.log written" "$([[ -f "$BELL_STATE/heat.log" ]] && echo 1 || echo 0)"
check "heat.log has entry" "$(grep -qs 'test-win' "$BELL_STATE/heat.log" && echo 1 || echo 0)"
rm -f "$TMPWS"

# Cleanup
rm -f "$BELL_STATE"/pending-* "$BELL_STATE/win-2" "$BELL_STATE/heat.log"

echo ""
echo "=== Results: $PASS passed, $FAIL failed ==="
[ "$FAIL" -eq 0 ] || exit 1
