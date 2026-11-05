#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-bell-toggle.sh — Tests for tmux-bell-toggle (F-key ack/unack)
set -uo pipefail

[ "${_TMUX_TEST_ISOLATED:-}" = "1" ] || { echo "FATAL: must run via run-tests-safe.sh" >&2; exit 1; }

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
STATE_DIR=$(mktemp -d)
export XDG_STATE_HOME="$STATE_DIR"
BELL_STATE="$STATE_DIR/tmux-bell"
mkdir -p "$BELL_STATE"

PASS=0 FAIL=0
check() {
  local desc="$1" ok="$2"
  if [ "$ok" = "1" ]; then echo "  ✓ $desc"; ((PASS++))
  else echo "  ✗ $desc"; ((FAIL++)); fi
}

# --- Test 1: Ack (acked=0 → acked=1) ---
echo "=== Test: ack bell ==="
# Resolve state key for window 1
key_1=$(tmux show-option -wqv -t work:1 @nm_id 2>/dev/null || true)
key_1="${key_1:-1}"
printf 'bell_epoch=%d\nacked=0\nactive_mins=30\n' "$(date +%s)" > "$BELL_STATE/win-$key_1.tmp" && mv "$BELL_STATE/win-$key_1.tmp" "$BELL_STATE/win-$key_1"
bash "$SCRIPT_DIR/tmux-bell-toggle" 1
acked=$(grep 'acked=' "$BELL_STATE/win-$key_1" | cut -d= -f2)
check "acked becomes 1" "$([[ "$acked" = "1" ]] && echo 1 || echo 0)"

# --- Test 2: Un-ack (acked=1 → acked=0) ---
echo ""
echo "=== Test: un-ack bell ==="
bash "$SCRIPT_DIR/tmux-bell-toggle" 1
acked=$(grep 'acked=' "$BELL_STATE/win-$key_1" | cut -d= -f2)
check "acked becomes 0" "$([[ "$acked" = "0" ]] && echo 1 || echo 0)"

# --- Test 3: No state file — creates fresh bell ---
echo ""
echo "=== Test: no state file (creates fresh bell) ==="
# Window 99 doesn't exist in test tmux, so @nm_id lookup fails → key=99
bash "$SCRIPT_DIR/tmux-bell-toggle" 99 2>/dev/null
toggle_rc=$?
# bell-color may fail on non-existent window 99 (test env only), so check file not exit code
check "fresh bell file created on missing state" "$([[ -f "$BELL_STATE/win-99" ]] && echo 1 || echo 0)"
key_99=$(tmux show-option -wqv -t work:99 @nm_id 2>/dev/null || true)
key_99="${key_99:-99}"
check "win-$key_99 created (fresh bell)" "$([[ -f "$BELL_STATE/win-$key_99" ]] && echo 1 || echo 0)"
acked=$(grep 'acked=' "$BELL_STATE/win-$key_99" 2>/dev/null | cut -d= -f2)
check "fresh bell is unacked" "$([[ "$acked" = "0" ]] && echo 1 || echo 0)"

# --- Cleanup ---
rm -rf "$STATE_DIR"
echo ""
echo "=== Results: $PASS passed, $FAIL failed ==="
exit $((FAIL > 0 ? 1 : 0))
