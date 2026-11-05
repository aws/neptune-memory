#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# Test tmux-bell-color: verify color ramp thresholds and acked reset.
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

# Helper: write state, run color, capture tmux option
test_color() {
  local mins=$1 expected_bg=$2 label=$3
  printf 'bell_epoch=%s\nacked=0\nactive_mins=%s\n' "$(date +%s)" "$mins" > "$BELL_STATE/win-3"
  bash "$SCRIPT_DIR/tmux-bell-color" 3
  style=$(tmux show-options -t "$SESSION:3" window-status-style 2>/dev/null | grep -o 'bg=colour[0-9]*')
  check "$label" "$([[ "$style" == "bg=colour$expected_bg" ]] && echo 1 || echo 0)"
}

echo ""
echo "=== Test: color ramp thresholds ==="
test_color 0   226 "0 min → yellow (226)"
test_color 29  226 "29 min → yellow (226)"
test_color 30  220 "30 min → gold (220)"
test_color 89  220 "89 min → gold (220)"
test_color 90  214 "90 min → orange (214)"
test_color 239 214 "239 min → orange (214)"
test_color 240 208 "240 min → dark orange (208)"
test_color 479 208 "479 min → dark orange (208)"
test_color 480 202 "480 min → red-orange (202)"
test_color 959 202 "959 min → red-orange (202)"
test_color 960 196 "960 min → red (196)"

echo ""
echo "=== Test: acked clears style ==="
printf 'bell_epoch=%s\nacked=1\nactive_mins=100\n' "$(date +%s)" > "$BELL_STATE/win-3"
bash "$SCRIPT_DIR/tmux-bell-color" 3
style=$(tmux show-options -t "$SESSION:3" window-status-style 2>/dev/null)
check "acked window has no style" "$([[ -z "$style" ]] && echo 1 || echo 0)"

echo ""
echo "=== Test: missing state file ==="
rm -f "$BELL_STATE/win-3"
bash "$SCRIPT_DIR/tmux-bell-color" 3
rc=$?
check "exits 0 on missing state" "$([[ $rc -eq 0 ]] && echo 1 || echo 0)"

echo ""
echo "=== Test: non-numeric index rejected ==="
bash "$SCRIPT_DIR/tmux-bell-color" "abc"
rc=$?
check "exits 1 on non-numeric" "$([[ $rc -eq 1 ]] && echo 1 || echo 0)"

echo ""
echo "=== Test: custom color-bands file ==="
printf '# Custom bands\n60 201 white\n0 51 black\n' > "$BELL_STATE/color-bands"
test_color 0  51  "custom: 0 min → 51"
test_color 60 201 "custom: 60 min → 201"
rm -f "$BELL_STATE/color-bands"

# Cleanup
rm -f "$BELL_STATE/win-3"

echo ""
echo "=== Results: $PASS passed, $FAIL failed ==="
[ "$FAIL" -eq 0 ] || exit 1
