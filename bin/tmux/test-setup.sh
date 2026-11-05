#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-setup.sh — Tests for tmux-setup (session launcher from workspace.json)
set -uo pipefail

[ "${_TMUX_TEST_ISOLATED:-}" = "1" ] || { echo "FATAL: must run via run-tests-safe.sh" >&2; exit 1; }

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
TMPDIR_TEST=$(mktemp -d)
trap 'rm -rf "$TMPDIR_TEST"' EXIT

PASS=0 FAIL=0
check() {
  local desc="$1" ok="$2"
  if [ "$ok" = "1" ]; then echo "  ✓ $desc"; ((PASS++))
  else echo "  ✗ $desc"; ((FAIL++)); fi
}

# Kill the existing test session so tmux-setup can create fresh
tmux kill-session -t work 2>/dev/null || true

# --- Test 1: Creates session from workspace.json ---
echo "=== Test: creates session from workspace.json ==="
cat > "$TMPDIR_TEST/workspace.json" <<'EOF'
{
  "$schema": "neptune-memory-workspace-v2",
  "session": "work",
  "commands": {
    "kiro": "echo agent-${AGENT}",
    "editor": "cat"
  },
  "bell": {"enabled": false},
  "windows": [
    {"id": "W0", "index": 0, "label": "ed", "directory": "/tmp", "command": "editor"},
    {"id": "W1", "index": 1, "label": "proj1", "directory": "/tmp", "command": "kiro", "agent": "TestAgent"},
    {"id": "W2", "index": 2, "label": "sh", "directory": "/tmp", "command": null}
  ]
}
EOF

# Patch the setup script to use our test config
SETUP="$SCRIPT_DIR/tmux-setup"
if [ ! -f "$SETUP" ]; then
  echo "  ✗ FATAL: bin/tmux/tmux-setup not found"
  exit 1
fi

# Run setup with our workspace (the script reads WORKSPACE_JSON env var)
export WORKSPACE_JSON="$TMPDIR_TEST/workspace.json"
bash "$SETUP" 2>/dev/null

sleep 1
win_count=$(tmux list-windows -t work 2>/dev/null | wc -l)
check "3 windows created" "$([[ "$win_count" = "3" ]] && echo 1 || echo 0)"

# --- Test 2: Window names correct ---
echo ""
echo "=== Test: window names ==="
names=$(tmux list-windows -t work -F '#{window_name}' 2>/dev/null | sort | tr '\n' ',')
check "window 'ed' exists" "$(echo "$names" | grep -q "ed" && echo 1 || echo 0)"
check "window 'proj1' exists" "$(echo "$names" | grep -q "proj1" && echo 1 || echo 0)"
check "window 'sh' exists" "$(echo "$names" | grep -q "sh" && echo 1 || echo 0)"

# --- Test 3: AGENT substitution ---
echo ""
echo "=== Test: AGENT substitution ==="
# The kiro command for proj1 should have expanded ${AGENT} to TestAgent
pane_content=$(tmux capture-pane -t work:1 -p 2>/dev/null)
check "AGENT expanded to TestAgent" "$(echo "$pane_content" | grep -q "agent-TestAgent" && echo 1 || echo 0)"

# --- Test 4: Session already exists ---
echo ""
echo "=== Test: idempotent (existing session) ==="
output=$(bash "$SETUP" 2>&1 || true)
check "detects existing session" "$(echo "$output" | grep -qi "already exists\|exists" && echo 1 || echo 0)"

# --- Test 5: Bad schema rejected ---
echo ""
echo "=== Test: bad schema rejected ==="
tmux kill-session -t work 2>/dev/null || true
echo '{"$schema":"wrong","session":"work","windows":[]}' > "$TMPDIR_TEST/workspace.json"
output=$(bash "$SETUP" 2>&1 || true)
check "rejects wrong schema" "$(echo "$output" | grep -qi "ERROR\|error\|unsupported" && echo 1 || echo 0)"

# Recreate work session for any subsequent tests
tmux new-session -d -s work -n dashboard 2>/dev/null || true

# --- Cleanup ---
echo ""
echo "=== Results: $PASS passed, $FAIL failed ==="
exit $((FAIL > 0 ? 1 : 0))
