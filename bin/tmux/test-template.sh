#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-template.sh — Test --template and --param flags for tmux-window-create
#
# Uses a test fixture template in a temp directory. Requires tmux session "work".
# YAGNI — template only writes AGENTS.md.
set -uo pipefail
# Note: -e is intentionally omitted — tests check non-zero exit codes from
# intentional failures (TM02, TM08). The check() function tracks pass/fail.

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

TMPDIR_TEST=$(mktemp -d)
trap 'rm -rf "${TMPDIR_TEST:?}"' EXIT

WORKSPACE="$TMPDIR_TEST/workspace.json"
cat > "$WORKSPACE" <<'EOF'
{
  "$schema": "neptune-memory-workspace-v2",
  "session": "work",
  "commands": {"kiro": "echo kiro"},
  "bell": {"enabled": false},
  "windows": []
}
EOF

export NEPTUNE_MEMORY_WORKSPACE="$WORKSPACE"
export XDG_STATE_HOME="$TMPDIR_TEST"
export TMUX_BELL_SESSION="work"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# --- Create test fixture template ---
TMPL_DIR="$TMPDIR_TEST/test-template"
mkdir -p "$TMPL_DIR"

cat > "$TMPL_DIR/template.json" << 'TJSON'
{
  "name": "test-fixture",
  "description": "Test template",
  "parameters": {
    "SCOPE_NAME":  {"required": true,  "description": "Scope name"},
    "BRANCH":      {"required": true,  "description": "Feature branch"},
    "COLOR":       {"required": false, "description": "A color", "default": "blue"},
    "SANDBOX":     {"required": true,  "description": "Temp sandbox dir"}
  },
  "directory": "${SANDBOX}/tm-test-${LABEL}"
}
TJSON

cat > "$TMPL_DIR/AGENTS.md.tmpl" << 'ATPL'
# AGENTS — ${LABEL}

## Scope
- Name: ${SCOPE_NAME}
- Branch: ${BRANCH}
- Color: ${COLOR}
ATPL


echo "=== TM01: --template with all required params writes AGENTS.md ==="
"$SCRIPT_DIR/tmux-window-create" --label TM01 --parked \
  --template "$TMPL_DIR" \
  --param SCOPE_NAME=test-scope \
  --param BRANCH=feature/test \
  --param SANDBOX="$TMPDIR_TEST" 2>&1
AGENT_DIR="$TMPDIR_TEST/tm-test-TM01"
check "AGENTS.md exists" "$([ -f "$AGENT_DIR/AGENTS.md" ] && echo 1 || echo 0)"
if [ -f "$AGENT_DIR/AGENTS.md" ]; then
  check "SCOPE_NAME substituted" "$(grep -q 'test-scope' "$AGENT_DIR/AGENTS.md" && echo 1 || echo 0)"
  check "BRANCH substituted" "$(grep -q 'feature/test' "$AGENT_DIR/AGENTS.md" && echo 1 || echo 0)"
  check "LABEL substituted" "$(grep -q 'TM01' "$AGENT_DIR/AGENTS.md" && echo 1 || echo 0)"
fi

echo ""
echo "=== TM02: --template with missing required param fails ==="
tm02_out=$("$SCRIPT_DIR/tmux-window-create" --label TM02 --parked \
  --template "$TMPL_DIR" \
  --param BRANCH=feature/x \
  --param SANDBOX="$TMPDIR_TEST" 2>&1) && tm02_rc=0 || tm02_rc=$?
check "exit non-zero" "$([ "$tm02_rc" != "0" ] && echo 1 || echo 0)"
tm02_entry=$(jq -r '.windows[] | select(.label == "TM02") | .label' "$WORKSPACE" 2>/dev/null)
check "no ws.json entry" "$([ -z "$tm02_entry" ] && echo 1 || echo 0)"

echo ""
echo "=== TM03: --template with default param uses default ==="
# Both checks run every time (the static floor counts both).
check "AGENTS.md written" "$([ -f "$AGENT_DIR/AGENTS.md" ] && echo 1 || echo 0)"
check "default COLOR=blue substituted" "$([ -f "$AGENT_DIR/AGENTS.md" ] && grep -q 'blue' "$AGENT_DIR/AGENTS.md" && echo 1 || echo 0)"

echo ""
echo "=== TM04: --template derives --dir from template directory field ==="
tm04_dir=$(jq -r '.windows[] | select(.label == "TM01") | .directory' "$WORKSPACE")
check "dir derived from template" "$([ "$tm04_dir" = "$TMPDIR_TEST/tm-test-TM01" ] && echo 1 || echo 0)"

echo ""
echo "=== TM05: No .tmp files left (atomic write) ==="
tmp_files=$(find "$AGENT_DIR" -name '*.tmp' 2>/dev/null | wc -l)
check "no leftover temp files" "$((tmp_files == 0))"

echo ""
echo "=== TM06: Unresolved \${KEY} in template content fails ==="
# Template with NO required params but AGENTS.md.tmpl references an undeclared key
TMPL_UNRESOLVED="$TMPDIR_TEST/test-template-unresolved"
mkdir -p "$TMPL_UNRESOLVED"
cat > "$TMPL_UNRESOLVED/template.json" << 'TJSON'
{"name":"unresolved","parameters":{}}
TJSON
cat > "$TMPL_UNRESOLVED/AGENTS.md.tmpl" << 'ATPL'
value=${UNDECLARED_KEY}
ATPL
tm06_out=$("$SCRIPT_DIR/tmux-window-create" --label TM06 --parked \
  --dir "$TMPDIR_TEST/tm06-dir" \
  --template "$TMPL_UNRESOLVED" 2>&1) && tm06_rc=0 || tm06_rc=$?
check "exit non-zero on unresolved key in template" "$([ "$tm06_rc" != "0" ] && echo 1 || echo 0)"

# Cleanup
rm -rf "${TMPDIR_TEST:?}/tm-test-TM01" "${TMPDIR_TEST:?}/tm06-dir" 2>/dev/null

echo ""
echo "=== Results: $PASS passed, $FAIL failed ==="
((FAIL == 0)) && exit 0 || exit 1
