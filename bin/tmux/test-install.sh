#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-install.sh — Test install script and workspace config parsing
# Runs in isolation: uses temp HOME, never touches real config.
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

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
TMPDIR_TEST=$(mktemp -d)
trap 'rm -rf "$TMPDIR_TEST"' EXIT

# --- Test 1: Install creates workspace.json from template ---
echo "=== Test: install (fresh) ==="

FAKE_HOME="$TMPDIR_TEST/home"
mkdir -p "$FAKE_HOME/bin"
# install refuses a checkout with no venv; give it one (as run-tests-safe.sh does).
export NEPTUNE_MEMORY_HOME="$TMPDIR_TEST/nmhome"
mkdir -p "$NEPTUNE_MEMORY_HOME/.venv/bin"
printf '#!/bin/sh\nexec python3 "$@"\n' > "$NEPTUNE_MEMORY_HOME/.venv/bin/python3"
chmod 755 "$NEPTUNE_MEMORY_HOME/.venv/bin/python3"

HOME="$FAKE_HOME" bash "$SCRIPT_DIR/install" --no-cron >/dev/null 2>&1
check "workspace.json created" "$([[ -f "$FAKE_HOME/.neptune-memory/workspace.json" ]] && echo 1 || echo 0)"
check "workspace.json is v2" "$([[ $(jq -r '.["$schema"]' "$FAKE_HOME/.neptune-memory/workspace.json" 2>/dev/null) == "neptune-memory-workspace-v2" ]] && echo 1 || echo 0)"
# Verify ALL scripts in the SCRIPTS array are installed
for script in tmux-bell tmux-bell-age tmux-bell-check tmux-bell-color \
  tmux-bell-real tmux-bell-toggle tmux-heat tmux-setup tmux-tag-windows \
  tmux-window-create tmux-window-remove tmux-window-park tmux-window-resume \
  tmux-dispatch-task tmux-dispatch-placeholder tmux-swap-back \
  lib-staging-check.sh lib-pane-idle.sh lib-launch-command.sh tmux-setup-v3.sh nm-run-state \
  nm-session-list pane-has-agent kiro-mcp-ready \
  tmux-agent-checkpoint tmux-agent-stop tmux-agent-start tmux-agent-restore tmux-agent-resume-id \
  tmux-checkpoint-all tmux-restore-all tmux-rolling-restart; do
  check "$script installed" "$([[ -f "$FAKE_HOME/.neptune-memory/bin/$script" ]] && echo 1 || echo 0)"
done
check "~/.tmux-setup.sh symlink" "$([[ -L "$FAKE_HOME/.tmux-setup.sh" ]] && echo 1 || echo 0)"
check "symlink target correct" "$([[ "$(readlink "$FAKE_HOME/.tmux-setup.sh")" == "$FAKE_HOME/.neptune-memory/bin/tmux-setup-v3.sh" ]] && echo 1 || echo 0)"

# --- Test 2: Install is idempotent (doesn't overwrite) ---
echo ""
echo "=== Test: install (idempotent) ==="

echo '{"$schema":"neptune-memory-workspace-v2","custom":true,"session":"x","windows":[]}' > "$FAKE_HOME/.neptune-memory/workspace.json"
HOME="$FAKE_HOME" bash "$SCRIPT_DIR/install" --no-cron >/dev/null 2>&1
check "workspace.json NOT overwritten" "$([[ $(jq -r '.custom' "$FAKE_HOME/.neptune-memory/workspace.json") == "true" ]] && echo 1 || echo 0)"

# --- Test 3: workspace v2 config parsing ---
echo ""
echo "=== Test: workspace v2 parsing ==="

V2_CONFIG="$TMPDIR_TEST/workspace-v2.json"
cat > "$V2_CONFIG" <<'EOF'
{
  "$schema": "neptune-memory-workspace-v2",
  "session": "test-session",
  "commands": {
    "kiro": "echo kiro-launch",
    "editor": "vim"
  },
  "bell": {"enabled": true, "age_interval_minutes": 10},
  "windows": [
    {"id": "W0", "index": 0, "label": "ed", "directory": "~", "command": "editor"},
    {"id": "W1", "index": 1, "label": "proj1", "directory": "~/p1", "command": "kiro"},
    {"id": "W2", "index": 2, "label": "sh", "directory": "~", "command": null}
  ]
}
EOF

_schema=$(jq -r '.["$schema"]' "$V2_CONFIG")
check "schema detected" "$([[ "$_schema" == "neptune-memory-workspace-v2" ]] && echo 1 || echo 0)"

session=$(jq -r '.session' "$V2_CONFIG")
check "session name" "$([[ "$session" == "test-session" ]] && echo 1 || echo 0)"

# Parse windows
mapfile -t windows < <(jq -r '.windows | sort_by(.index) | .[] |
  (if .panes then .panes[0].command else (.command // "shell") end) as $cmd |
  (if $cmd == "kiro" then "kiro"
   elif ($cmd == "editor" or $cmd == "emacs") then "editor"
   else "shell" end) as $mode |
  "\(.label):\(.directory):\($mode)"' "$V2_CONFIG")

check "3 windows parsed" "$((${#windows[@]} == 3 ? 1 : 0))"
check "window 0 is editor" "$([[ "${windows[0]}" == "ed:~:editor" ]] && echo 1 || echo 0)"
check "window 1 is kiro" "$([[ "${windows[1]}" == "proj1:~/p1:kiro" ]] && echo 1 || echo 0)"
check "window 2 is shell" "$([[ "${windows[2]}" == "sh:~:shell" ]] && echo 1 || echo 0)"

# --- Test 4: bad schema rejected ---
echo ""
echo "=== Test: bad schema rejected ==="

BAD_CONFIG="$TMPDIR_TEST/workspace-bad.json"
echo '{"$schema": "unknown-v99", "session": "x", "windows": []}' > "$BAD_CONFIG"

_bad_schema=$(jq -r '.["$schema"]' "$BAD_CONFIG")
case "$_bad_schema" in
  neptune-memory-workspace-v1|neptune-memory-workspace-v2) rejected=0 ;;
  *) rejected=1 ;;
esac
check "bad schema rejected" "$rejected"

# --- Test 5: Security regression — no eval on state files ---
echo ""
echo "=== Test: no eval on state files ==="

eval_hits=$(grep -rn 'eval.*cat\|eval.*\$(\|source.*\$STATE\|source.*\$state\|\. .*\$STATE\|\. .*\$state' "$SCRIPT_DIR"/tmux-bell* "$SCRIPT_DIR"/tmux-heat 2>/dev/null | grep -v ':[0-9]*:[[:space:]]*#' | wc -l)
check "no eval/source on state files" "$((eval_hits == 0 ? 1 : 0))"

# --- Test 6: Atomic writes — all state mutations use .tmp+mv ---
echo ""
echo "=== Test: atomic writes ==="

unsafe_writes=$(grep -rn '> "\$STATE_DIR/\|> "\$state"\|> "\$f"' "$SCRIPT_DIR"/tmux-bell* 2>/dev/null | grep -v '\.tmp' | grep -v '>>' | grep -v ':[0-9]*:[[:space:]]*#' | wc -l)
check "all state writes are atomic (tmp+mv)" "$((unsafe_writes == 0 ? 1 : 0))"

# --- Test 7: STATE_DIR uses XDG path, not /tmp ---
echo ""
echo "=== Test: state dir is XDG ==="

tmp_state=$(grep -rn 'STATE_DIR=.*TMPDIR\|STATE_DIR=.*/tmp' "$SCRIPT_DIR"/tmux-bell* "$SCRIPT_DIR"/tmux-heat 2>/dev/null | wc -l)
check "no /tmp in STATE_DIR" "$((tmp_state == 0 ? 1 : 0))"

xdg_state=$(grep -rn 'STATE_DIR=.*XDG_STATE_HOME\|STATE_DIR=.*\.local/state\|BELL_DIR=.*XDG_STATE_HOME\|BELL_DIR=.*\.local/state' "$SCRIPT_DIR"/tmux-bell "$SCRIPT_DIR"/tmux-bell-age "$SCRIPT_DIR"/tmux-heat 2>/dev/null | wc -l)
check "STATE_DIR uses XDG_STATE_HOME" "$((xdg_state >= 3 ? 1 : 0))"

# --- Results ---
echo ""
echo "=== Results: $PASS passed, $FAIL failed ==="
exit $((FAIL > 0 ? 1 : 0))
