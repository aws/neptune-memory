#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-window.sh — Test tmux-window-create, tmux-window-remove, and @nm_id heat tracking
set -uo pipefail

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

# Setup isolated environment
TMPDIR_TEST=$(mktemp -d)
trap 'rm -rf "$TMPDIR_TEST"' EXIT

STATE_DIR="$TMPDIR_TEST/bell-state"
mkdir -p "$STATE_DIR"

WORKSPACE="$TMPDIR_TEST/workspace.json"
cat > "$WORKSPACE" <<'EOF'
{
  "$schema": "neptune-memory-workspace-v2",
  "session": "work",
  "commands": {"kiro": "echo kiro"},
  "bell": {"enabled": true, "age_interval_minutes": 15},
  "windows": [
    {"id": "W0", "index": 0, "label": "dashboard", "title": "Dashboard", "directory": "~", "command": "kiro", "group": "util"},
    {"id": "W1", "index": 1, "label": "NM", "title": "NM", "directory": "~", "command": "kiro", "group": "util"},
    {"id": "W2", "index": 2, "label": "trident", "title": "Trident", "directory": "~", "command": "kiro", "group": "util"},
    {"id": "W3", "index": 3, "label": "PI", "title": "PI", "directory": "~", "command": "kiro", "group": "util"},
    {"id": "W4", "index": 4, "label": "vss", "title": "VSS", "directory": "~", "command": "kiro", "group": "util"}
  ]
}
EOF

export NEPTUNE_MEMORY_WORKSPACE="$WORKSPACE"
export XDG_STATE_HOME="$TMPDIR_TEST"
export TMUX_BELL_SESSION="work"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# Ensure expected windows exist (earlier tests in 'all' may have altered them)
for win in dashboard NM trident PI vss; do
  if ! tmux list-windows -t work -F '#{window_name}' | grep -qx "$win"; then
    tmux new-window -t work -n "$win"
  fi
done

NM_TEST_ROOT="${NEPTUNE_MEMORY_HOME:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
NM_TEST_PY="$NM_TEST_ROOT/.venv/bin/python3"

echo "=== Test 1: tmux-window-create basic ==="
TESTDIR="$TMPDIR_TEST/newproj"
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label TestWin --dir "$TESTDIR" --group cold 2>&1
check "directory created" "$([ -d "$TESTDIR" ] && echo 1 || echo 0)"
# Verify window exists in tmux
win_exists=$(tmux list-windows -t work -F '#{window_name}' | grep -cx 'TestWin')
check "tmux window exists" "$((win_exists == 1))"
# Verify @nm_id set
nm_id=$(tmux show-option -w -t "work:TestWin" @nm_id 2>/dev/null | awk '{print $2}')
check "@nm_id is set" "$([ -n "$nm_id" ] && echo 1 || echo 0)"
# Verify workspace.json updated
ws_entry=$(jq -r --arg id "$nm_id" '.windows[] | select(.id == $id) | .label' "$WORKSPACE")
check "workspace.json entry exists" "$([ "$ws_entry" = "TestWin" ] && echo 1 || echo 0)"

echo ""
echo "=== Test 2: tmux-window-create --after ==="
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label AfterPI --dir "$TMPDIR_TEST/afterpi" --after PI 2>&1
# PI is at index 3; AfterPI should be at 4
afterpi_idx=$(tmux list-windows -t work -F '#{window_index} #{window_name}' \
  | awk '$2 == "AfterPI" {print $1}')
pi_idx=$(tmux list-windows -t work -F '#{window_index} #{window_name}' \
  | awk '$2 == "PI" {print $1}')
check "AfterPI is at PI+1" "$((afterpi_idx == pi_idx + 1))"

echo ""
echo "=== Test 3: @nm_id survives swap ==="
# Get AfterPI's ID
afterpi_id=$(tmux show-option -w -t "work:AfterPI" @nm_id 2>/dev/null | awk '{print $2}')
# Swap AfterPI with PI
tmux swap-window -s "work:$afterpi_idx" -t "work:$pi_idx"
# Now AfterPI is at pi_idx
id_after_swap=$(tmux show-option -w -t "work:$pi_idx" @nm_id 2>/dev/null | awk '{print $2}')
check "@nm_id follows window after swap" "$([ "$id_after_swap" = "$afterpi_id" ] && echo 1 || echo 0)"
# Swap back
tmux swap-window -s "work:$afterpi_idx" -t "work:$pi_idx"

echo ""
echo "=== Test 4: tmux-bell heat logging with @nm_id ==="
mkdir -p "$STATE_DIR"
# Fire bell on PI (which has @nm_id W3 set by tag-windows or manually)
# First, set @nm_id on PI in the test session
tmux set-option -w -t "work:PI" @nm_id "W3"
# Run tmux-bell --now on PI
"$SCRIPT_DIR/tmux-bell" --now PI 2>/dev/null || true
sleep 0.5
HEAT_LOG="$TMPDIR_TEST/tmux-bell/heat.log"
# Both checks run every time (the static floor counts both).
check "heat.log exists" "$([ -f "$HEAT_LOG" ] && echo 1 || echo 0)"
logged_id=$([ -f "$HEAT_LOG" ] && tail -1 "$HEAT_LOG" | awk '{print $2}')
check "heat.log entry uses @nm_id (W3)" "$([ "$logged_id" = "W3" ] && echo 1 || echo 0)"

echo ""
echo "=== Test 5: tmux-bell fallback to label when @nm_id missing ==="
# Create a window without @nm_id
tmux new-window -t work -n "NoTag"
# Make sure NoTag is in workspace.json
python3 -c "
import json, sys
ws_path = '$WORKSPACE'
with open(ws_path) as f:
    ws = json.load(f)
ws['windows'].append({'id': 'WNT', 'label': 'NoTag', 'directory': '~', 'command': 'kiro', 'group': 'util'})
with open(ws_path, 'w') as f:
    json.dump(ws, f, indent=2)
    f.write('\n')
"
# Fire bell
"$SCRIPT_DIR/tmux-bell" --now NoTag 2>/dev/null || true
sleep 0.5
check "heat.log exists for fallback test" "$([ -f "$HEAT_LOG" ] && echo 1 || echo 0)"
last_id=$([ -f "$HEAT_LOG" ] && tail -1 "$HEAT_LOG" | awk '{print $2}')
check "fallback resolves label NoTag → WNT" "$([ "$last_id" = "WNT" ] && echo 1 || echo 0)"

echo ""
echo "=== Test 6: tmux-window-remove ==="
# Remove TestWin
"$SCRIPT_DIR/tmux-window-remove" TestWin --force 2>&1
win_gone=$(tmux list-windows -t work -F '#{window_name}' | grep -cx 'TestWin')
check "tmux window killed" "$((win_gone == 0))"
ws_gone=$(jq -r --arg id "$nm_id" '.windows[] | select(.id == $id) | .id' "$WORKSPACE")
check "workspace.json entry removed" "$([ -z "$ws_gone" ] && echo 1 || echo 0)"

echo ""
echo "=== Test 7: tmux-window-create --id rejects duplicates ==="
dup_output=$("$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label DupTest --dir "$TMPDIR_TEST/dup" --id W3 2>&1) || true
check "duplicate ID rejected" "$(echo "$dup_output" | grep -q "already exists" && echo 1 || echo 0)"

echo ""
echo "=== Test 8: tmux-window-create rejects duplicate directory ==="
# Create a window, then try creating another in the same directory
DUPDIR="$TMPDIR_TEST/dupdir-proj"
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label DirOwner --dir "$DUPDIR" --group cold >/dev/null 2>&1
dupdir_output=$("$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label DupDirTest --dir "$DUPDIR" 2>&1) && dupdir_rc=0 || dupdir_rc=$?
check "duplicate dir rejected" "$([ "$dupdir_rc" != "0" ] && echo 1 || echo 0)"
check "error mentions directory" "$(echo "$dupdir_output" | grep -q "already used" && echo 1 || echo 0)"
# Verify a DIFFERENT directory succeeds
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label DiffDirTest --dir "$TMPDIR_TEST/different-dir" >/dev/null 2>&1
diffdir_exists=$(tmux list-windows -t work -F '#{window_name}' | grep -cx 'DiffDirTest')
check "different dir succeeds" "$([ "$diffdir_exists" = "1" ] && echo 1 || echo 0)"

echo ""
echo "=== Test 9: tmux-tag-windows idempotency ==="
"$SCRIPT_DIR/tmux-tag-windows" >/dev/null 2>&1
# Run again — all should be skipped (already tagged from first run)
second_run=$("$SCRIPT_DIR/tmux-tag-windows" 2>&1)
check "re-run shows tagged=0 (all already tagged)" "$(echo "$second_run" | grep -q "tagged=0" && echo 1 || echo 0)"

echo ""
echo "=== Test 9b: tmux-tag-windows id generation + bounded lock ==="
# Seed one entry without an id, then generate under a free lock.
_ws_bak=$(mktemp); cp "$WORKSPACE" "$_ws_bak"
jq '.windows += [{"label":"NoIdEntry","directory":"/tmp/noid","group":"cold"}]' "$_ws_bak" > "$WORKSPACE"
gen_out=$("$SCRIPT_DIR/tmux-tag-windows" 2>&1)
gen_id=$(jq -r '.windows[] | select(.label=="NoIdEntry") | .id // ""' "$WORKSPACE")
check "missing id generated as W<N>" "$([[ "$gen_id" =~ ^W[0-9]+$ ]] && echo 1 || echo 0)"
check "output reports generated=1" "$(echo "$gen_out" | grep -q "generated=1" && echo 1 || echo 0)"
# Now hold the lock and confirm tag-windows does not hang: warns, skips, exits 0.
jq '.windows += [{"label":"NoIdEntry2","directory":"/tmp/noid2","group":"cold"}]' "$WORKSPACE" > "$WORKSPACE.t" && mv "$WORKSPACE.t" "$WORKSPACE"
( flock 7; exec sleep 6 ) 7>"$WORKSPACE.lock" &
_holder=$!
sleep 0.3
_t0=$(date +%s)
lock_out=$(timeout 10 "$SCRIPT_DIR/tmux-tag-windows" 2>&1) && lock_rc=0 || lock_rc=$?
_elapsed=$(( $(date +%s) - _t0 ))
kill "$_holder" 2>/dev/null; wait "$_holder" 2>/dev/null || true
check "held lock: exits 0 (not hung, not fatal)" "$([ "$lock_rc" = "0" ] && echo 1 || echo 0)"
check "held lock: returns within ~2s timeout" "$([ "$_elapsed" -le 4 ] && echo 1 || echo 0)"
check "held lock: warns about skipped id generation" "$(echo "$lock_out" | grep -q "skipped id generation" && echo 1 || echo 0)"
check "held lock: workspace.json not modified" "$([ -z "$(jq -r '.windows[] | select(.label=="NoIdEntry2") | .id // ""' "$WORKSPACE")" ] && echo 1 || echo 0)"
# jq failure during generation: no orphaned ${WORKSPACE}.XXXXXX temp file.
_jqshim=$(mktemp -d); _realjq=$(command -v jq)
cat > "$_jqshim/jq" <<JQEOF
#!/bin/bash
case "\$*" in *reduce*) exit 5 ;; esac
exec "$_realjq" "\$@"
JQEOF
chmod +x "$_jqshim/jq"
jqfail_out=$(PATH="$_jqshim:$PATH" "$SCRIPT_DIR/tmux-tag-windows" 2>&1) && jqfail_rc=0 || jqfail_rc=$?
check "jq failure: reports skipped generation" "$(echo "$jqfail_out" | grep -q "id generation failed" && echo 1 || echo 0)"
check "jq failure: no orphaned temp file" "$(ls "$WORKSPACE".?????? 2>/dev/null | grep -qv '\.lock$' && echo 0 || echo 1)"
check "jq failure: exits 0 (tagging continues)" "$([ "$jqfail_rc" = "0" ] && echo 1 || echo 0)"
rm -rf -- "${_jqshim:?}"
# Malformed workspace.json: no abort, no write, tagging still runs (exit 0).
cp "$WORKSPACE" "$WORKSPACE.good"
printf '{ "windows": [ {"label": ' > "$WORKSPACE"
bad_out=$("$SCRIPT_DIR/tmux-tag-windows" 2>&1) && bad_rc=0 || bad_rc=$?
check "malformed ws.json: exits 0" "$([ "$bad_rc" = "0" ] && echo 1 || echo 0)"
check "malformed ws.json: file left untouched" "$([ "$(cat "$WORKSPACE")" = '{ "windows": [ {"label": ' ] && echo 1 || echo 0)"
mv "$WORKSPACE.good" "$WORKSPACE"
# --dry-run with a missing id: reports, never writes.
jq '.windows += [{"label":"DryNoId","directory":"/tmp/dry","group":"cold"}]' "$WORKSPACE" > "$WORKSPACE.t" && mv "$WORKSPACE.t" "$WORKSPACE"
_sum_before=$(md5sum < "$WORKSPACE")
dry_out=$("$SCRIPT_DIR/tmux-tag-windows" --dry-run 2>&1)
check "dry-run: reports WOULD generate" "$(echo "$dry_out" | grep -q "WOULD generate id for" && echo 1 || echo 0)"
check "dry-run: workspace.json unchanged" "$([ "$(md5sum < "$WORKSPACE")" = "$_sum_before" ] && echo 1 || echo 0)"
cp "$_ws_bak" "$WORKSPACE"; rm -f "$_ws_bak"

echo ""
echo "=== Test 10: --parked creates ws.json entry without window (PK01, PK02) ==="
PARKED_DIR="$TMPDIR_TEST/parked-agent"
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label ParkedTest --dir "$PARKED_DIR" --parked --group cold 2>&1
pk_entry=$(jq -r '.windows[] | select(.label == "ParkedTest") | .parked' "$WORKSPACE")
check "PK01: ws.json entry has parked=true" "$([ "$pk_entry" = "true" ] && echo 1 || echo 0)"
pk_win=$(tmux list-windows -t work -F '#{window_name}' | grep -cx 'ParkedTest')
check "PK02: no tmux window created" "$((pk_win == 0))"

echo ""
echo "=== Test 11: --parked --start rejected (PK03) ==="
pk_start_out=$("$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label ParkedBad1 --dir "$TMPDIR_TEST/pk-bad1" --parked --start 2>&1) && pk_start_rc=0 || pk_start_rc=$?
check "PK03: --parked --start exits non-zero" "$([ "$pk_start_rc" != "0" ] && echo 1 || echo 0)"
check "PK03: error mentions mutually exclusive" "$(echo "$pk_start_out" | grep -qi "mutually exclusive\|Error" && echo 1 || echo 0)"

echo ""
echo "=== Test 12: --parked --resume rejected (PK04) ==="
pk_resume_out=$("$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label ParkedBad2 --dir "$TMPDIR_TEST/pk-bad2" --parked --resume 2>&1) && pk_resume_rc=0 || pk_resume_rc=$?
check "PK04: --parked --resume exits non-zero" "$([ "$pk_resume_rc" != "0" ] && echo 1 || echo 0)"

echo ""
echo "=== Test 13: --parked with --model writes model to ws.json (PK06) ==="
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label ParkedModel --dir "$TMPDIR_TEST/pk-model" --parked --model sonnet-4 --group cold 2>&1
pk_model=$(jq -r '.windows[] | select(.label == "ParkedModel") | .model' "$WORKSPACE")
check "PK06: model field in ws.json" "$([ "$pk_model" = "sonnet-4" ] && echo 1 || echo 0)"

echo ""
echo "=== Test 14: --model written to ws.json (MD01) ==="
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label ModelTest --dir "$TMPDIR_TEST/model-test" --model haiku-3 --group cold 2>&1
md_model=$(jq -r '.windows[] | select(.label == "ModelTest") | .model' "$WORKSPACE")
check "MD01: model field in ws.json" "$([ "$md_model" = "haiku-3" ] && echo 1 || echo 0)"

echo ""
echo "=== Test 15: --model with invalid chars rejected (MD02) ==="
md_bad_out=$("$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label ModelBad --dir "$TMPDIR_TEST/md-bad" --model 'foo;rm -rf /' 2>&1) && md_bad_rc=0 || md_bad_rc=$?
check "MD02: invalid model rejected" "$([ "$md_bad_rc" != "0" ] && echo 1 || echo 0)"
check "MD02: error mentions invalid" "$(echo "$md_bad_out" | grep -qi "invalid" && echo 1 || echo 0)"
# MD03 (tmux-agent-start --model CMD) removed: requires live kiro, not unit-testable

echo "=== SC01: a new agent with no scope gets the user's /Users/{login} ==="
SC_LOGIN=tmuxtest-sc01  # a synthetic login
sc_out=$(NEPTUNE_MEMORY_USER_LOGIN=$SC_LOGIN "$SCRIPT_DIR/tmux-window-create" --label NoScope --dir "$TMPDIR_TEST/noscope" --parked 2>&1) && sc_rc=0 || sc_rc=$?
us_scope=$(jq -r '.windows[] | select(.label=="NoScope") | .scope_id // ""' "$WORKSPACE")
check "SC01: create without --scope/--parent-scope/--template succeeds (rc=$sc_rc)" "$([ "$sc_rc" = "0" ] && echo 1 || echo 0)"
check "SC01: says it used the default scope" "$(echo "$sc_out" | grep -qF "using your default scope /Users/$SC_LOGIN" && echo 1 || echo 0)"
check "SC01: entry scope_id is a scope ($us_scope)" "$([[ "$us_scope" =~ ^scope/S-[0-9a-f]{12}$ ]] && echo 1 || echo 0)"
check "SC01: run dir scope-id file matches" "$([ "$(tr -d '[:space:]' < "$TMPDIR_TEST/noscope/neptune-memory-state/scope-id" 2>/dev/null)" = "$us_scope" ] && echo 1 || echo 0)"
us_want=$(NEPTUNE_MEMORY_USER_LOGIN=$SC_LOGIN "$NM_TEST_PY" -c 'import sys; sys.path.insert(0, sys.argv[1]); from neptune_memory.user_scope import ensure_user_scope; print(ensure_user_scope())' "$NM_TEST_ROOT" 2>/dev/null | tail -1)
check "SC01: it is the one ensured user scope ($us_want)" "$([ -n "$us_want" ] && [ "$us_want" = "$us_scope" ] && echo 1 || echo 0)"
sc_out=$(NEPTUNE_MEMORY_USER_LOGIN=$SC_LOGIN "$SCRIPT_DIR/tmux-window-create" --label NoScope2 --dir "$TMPDIR_TEST/noscope2" --parked 2>&1) && sc_rc=0 || sc_rc=$?
check "SC01: a second unscoped agent of that user shares the scope" "$([ "$(jq -r '.windows[] | select(.label=="NoScope2") | .scope_id // ""' "$WORKSPACE")" = "$us_scope" ] && echo 1 || echo 0)"
sc_out=$("$SCRIPT_DIR/tmux-window-create" --label BadParent --dir "$TMPDIR_TEST/badparent" --parked --parent-scope 'S-xyz' 2>&1) && sc_rc=0 || sc_rc=$?
check "SC02: malformed --parent-scope refused" "$( { [ "$sc_rc" != "0" ] && echo "$sc_out" | grep -q 'parent-scope must be'; } && echo 1 || echo 0)"
sc_out=$("$SCRIPT_DIR/tmux-window-create" --label BothScope --dir "$TMPDIR_TEST/both" --parked ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --scope "$NM_TEST_PARENT_SCOPE" 2>&1) && sc_rc=0 || sc_rc=$?
check "SC03: --scope with --parent-scope refused" "$( { [ "$sc_rc" != "0" ] && echo "$sc_out" | grep -q 'mutually exclusive'; } && echo 1 || echo 0)"
"$SCRIPT_DIR/tmux-window-create" --label ParentOnly --dir "$TMPDIR_TEST/parentonly" --parked ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} >/dev/null 2>&1 && sc_rc=0 || sc_rc=$?
po_scope=$(jq -r '.windows[] | select(.label=="ParentOnly") | .scope_id // ""' "$WORKSPACE")
check "SC04: --parent-scope alone creates the agent's scope (rc=$sc_rc, $po_scope)" "$([[ "$po_scope" =~ ^scope/S-[0-9a-f]+$ ]] && echo 1 || echo 0)"
check "SC04: run dir scope-id file matches" "$([ "$(tr -d '[:space:]' < "$TMPDIR_TEST/parentonly/neptune-memory-state/scope-id" 2>/dev/null)" = "$po_scope" ] && echo 1 || echo 0)"
# A legacy parked entry without scope_id is still resumed (not a new agent).
jq '(.windows[] | select(.label=="ParentOnly")) |= del(.scope_id)' "$WORKSPACE" > "$WORKSPACE.tmp" && mv "$WORKSPACE.tmp" "$WORKSPACE"
sc_out=$("$SCRIPT_DIR/tmux-window-create" --label ParentOnly --dir "$TMPDIR_TEST/parentonly" 2>&1) && sc_rc=0 || sc_rc=$?
check "SC05: resuming an unscoped parked entry works, with a warning (rc=$sc_rc)" "$( { [ "$sc_rc" = "0" ] && echo "$sc_out" | grep -q 'has no scope_id'; } && echo 1 || echo 0)"
check "SC05: a resume is not a create: no scope assigned" "$( { [ -z "$(jq -r '.windows[] | select(.label=="ParentOnly") | .scope_id // ""' "$WORKSPACE")" ] && ! echo "$sc_out" | grep -q 'default scope'; } && echo 1 || echo 0)"
for bad in 'bad login' 'a/b' unknown 'x`y'; do
  sc_out=$(NEPTUNE_MEMORY_USER_LOGIN="$bad" "$SCRIPT_DIR/tmux-window-create" --label BadLogin --dir "$TMPDIR_TEST/badlogin" --parked 2>&1) && sc_rc=0 || sc_rc=$?
  check "SC06: login '$bad' refused, nothing written (rc=$sc_rc)" "$( { [ "$sc_rc" != "0" ] && echo "$sc_out" | grep -q 'LoginRequired' \
    && [ -z "$(jq -r '.windows[] | select(.label=="BadLogin") | .label' "$WORKSPACE")" ] && [ ! -e "$TMPDIR_TEST/badlogin" ]; } && echo 1 || echo 0)"
done
# SC07: a scope named after a login, nested deeper under /Users, is not adopted
# as that user's /Users/{login} (ScopeCreate(ensure) walks the whole subtree).
sc07=$("$NM_TEST_PY" -c 'import json, sys; sys.path.insert(0, sys.argv[1]); from neptune_memory.server import ScopeCreate; r = json.loads(ScopeCreate(name="tmuxtest-sc07", kind="feature", ensure=True, parent_scope_id=sys.argv[2], echo=False)); print(r.get("id", ""))' "$NM_TEST_ROOT" "$us_scope" 2>/dev/null | tail -1)
sc_out=$(NEPTUNE_MEMORY_USER_LOGIN=tmuxtest-sc07 "$SCRIPT_DIR/tmux-window-create" --label Adopt --dir "$TMPDIR_TEST/adopt" --parked 2>&1) && sc_rc=0 || sc_rc=$?
check "SC07: nested same-named scope ($sc07) not adopted: refused, nothing written (rc=$sc_rc)" "$( { [ -n "$sc07" ] && [ "$sc_rc" != "0" ] && echo "$sc_out" | grep -q 'UserScopeConflict' \
  && [ -z "$(jq -r '.windows[] | select(.label=="Adopt") | .label' "$WORKSPACE")" ]; } && echo 1 || echo 0)"

echo ""
echo "=== Results: $PASS passed, $FAIL failed ==="
((FAIL == 0)) && exit 0 || exit 1
