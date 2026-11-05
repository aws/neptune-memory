#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-heat.sh — Test heat tracking in isolation (no tmux needed)
set -uo pipefail

[ "${_TMUX_TEST_ISOLATED:-}" = "1" ] || { echo "FATAL: must run via run-tests-safe.sh" >&2; exit 1; }

# Refuse to run against production graph
# shellcheck source=test-graph-guard.sh
source "$(cd "$(dirname "$0")" && pwd)/test-graph-guard.sh"
nm_refuse_hosted_graph

PASS=0 FAIL=0
check() {
  local desc="$1" ok="$2"
  if ((ok)); then echo "  ✓ $desc"; ((PASS++))
  else echo "  ✗ $desc"; ((FAIL++)); fi
}

# Setup isolated environment
TMPDIR_TEST=$(mktemp -d)
trap 'rm -rf "$TMPDIR_TEST"' EXIT

STATE_DIR="$TMPDIR_TEST/bell-state"
mkdir -p "$STATE_DIR"

WORKSPACE="$TMPDIR_TEST/workspace.json"
cat > "$WORKSPACE" <<'EOF'
{
  "$schema": "neptune-memory-workspace-v2",
  "session": "test",
  "commands": {"kiro": "echo kiro"},
  "bell": {"enabled": true, "age_interval_minutes": 15},
  "windows": [
    {"id": "ID0001", "index": 0, "label": "alpha", "title": "Alpha", "directory": "~", "command": "kiro"},
    {"id": "ID0002", "index": 1, "label": "beta",  "title": "Beta",  "directory": "~", "command": "kiro"},
    {"id": "ID0003", "index": 2, "label": "gamma", "title": "Gamma", "directory": "~", "command": "kiro"}
  ]
}
EOF

HEAT_LOG="$STATE_DIR/heat.log"
HEAT_DAILY="$STATE_DIR/heat-daily.log"

echo "=== Test 1: Heat log write ==="
now=$(date +%s)
# Simulate bell fires
echo "$((now - 60)) ID0001" >> "$HEAT_LOG"
echo "$((now - 120)) ID0001" >> "$HEAT_LOG"
echo "$((now - 180)) ID0002" >> "$HEAT_LOG"
echo "$((now - 7200)) ID0001" >> "$HEAT_LOG"   # 2h ago (outside 1h)
echo "$((now - 90000)) ID0003" >> "$HEAT_LOG"  # 25h ago (outside 24h, should be truncated)

check "heat.log has 5 entries" "$(( $(wc -l < "$HEAT_LOG") == 5 ))"

echo ""
echo "=== Test 2: Heat query (1h/4h/24h) ==="
# Count manually
h1_id1=$(awk -v c=$((now - 3600)) '$1>c && $2=="ID0001"' "$HEAT_LOG" | wc -l)
h4_id1=$(awk -v c=$((now - 14400)) '$1>c && $2=="ID0001"' "$HEAT_LOG" | wc -l)
h24_id1=$(awk -v c=$((now - 86400)) '$1>c && $2=="ID0001"' "$HEAT_LOG" | wc -l)

check "ID0001 1h count = 2" "$(( h1_id1 == 2 ))"
check "ID0001 4h count = 3 (includes 2h-ago event)" "$(( h4_id1 == 3 ))"
check "ID0001 24h count = 3 (25h-ago excluded)" "$(( h24_id1 == 3 ))"

h1_id2=$(awk -v c=$((now - 3600)) '$1>c && $2=="ID0002"' "$HEAT_LOG" | wc -l)
check "ID0002 1h count = 1" "$(( h1_id2 == 1 ))"

echo ""
echo "=== Test 3: Truncation (24h cutoff) ==="
cutoff=$((now - 86400))
awk -v c="$cutoff" '$1 > c' "$HEAT_LOG" > "$HEAT_LOG.tmp" && mv "$HEAT_LOG.tmp" "$HEAT_LOG"
check "after truncation, 4 entries remain (25h-ago removed)" "$(( $(wc -l < "$HEAT_LOG") == 4 ))"

echo ""
echo "=== Test 4: Daily rollup format ==="
# Simulate hourly rollup — entries must be older than 24h to count in 7d
old_hour=$(date -d "-48 hours" +%Y-%m-%dT%H 2>/dev/null || date -v-48H +%Y-%m-%dT%H 2>/dev/null)
echo "$old_hour ID0001 5" >> "$HEAT_DAILY"
echo "$old_hour ID0002 2" >> "$HEAT_DAILY"
check "heat-daily.log has 2 entries" "$(( $(wc -l < "$HEAT_DAILY") == 2 ))"

# Query 7d total for ID0001: 3 (from heat.log within 24h) + 5 (from daily older than 24h) = 8
h24_from_log=$(awk '$2=="ID0001"' "$HEAT_LOG" | wc -l)
h7d_from_daily=$(awk '$2=="ID0001" {s+=$3} END {print s+0}' "$HEAT_DAILY")
total=$((h24_from_log + h7d_from_daily))
check "ID0001 7d total = 8 (3 recent + 5 daily)" "$(( total == 8 ))"

echo ""
echo "=== Test 5: ID resolution from workspace ==="
resolved=$(jq -r --argjson i 1 '.windows[] | select(.index == $i) | .id' "$WORKSPACE")
check "index 1 resolves to ID0002" "$([ "$resolved" = "ID0002" ] && echo 1 || echo 0)"

echo ""
echo "=== Test 6: tmux-heat script output ==="
# Run tmux-heat with our test workspace and state dir
export NEPTUNE_MEMORY_WORKSPACE="$WORKSPACE"
export XDG_STATE_HOME="$TMPDIR_TEST"
# tmux-heat expects state at $XDG_STATE_HOME/tmux-bell/
mkdir -p "$TMPDIR_TEST/tmux-bell"
cp "$HEAT_LOG" "$TMPDIR_TEST/tmux-bell/heat.log"
cp "$HEAT_DAILY" "$TMPDIR_TEST/tmux-bell/heat-daily.log"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
heat_rc=0
output=$("$SCRIPT_DIR/tmux-heat" 2>/dev/null) || heat_rc=$?
check "tmux-heat exits cleanly" "$((heat_rc == 0))"
check "tmux-heat produces output" "$([ -n "$output" ] && echo 1 || echo 0)"
# Verify computed values: ID0001 should have 1h=2, 24h=3, 7d=8 (3 from log + 5 from daily)
id1_7d=$(echo "$output" | awk '/ID0001/ {print $6}')
check "ID0001 7d heat = 8" "$([ "$id1_7d" = "8" ] && echo 1 || echo 0)"
id2_1h=$(echo "$output" | awk '/ID0002/ {print $3}')
check "ID0002 1h heat = 1" "$([ "$id2_1h" = "1" ] && echo 1 || echo 0)"
if [ -n "$output" ]; then
  echo "  Output:"
  echo "$output" | sed 's/^/    /'
fi

echo ""
echo "=== Results: $PASS passed, $FAIL failed ==="
((FAIL == 0)) && exit 0 || exit 1
