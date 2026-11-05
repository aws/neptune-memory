#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-bell-real.sh — Tests for tmux-bell-real (send bell + write state)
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

# --- Test 1: Creates state file with correct fields ---
echo "=== Test: creates state file ==="
# Resolve the state_key bell-real will use for window 1
nm_id_1=$(tmux show-option -wqv -t work:1 @nm_id 2>/dev/null || true)
key_1="${nm_id_1:-1}"
bash "$SCRIPT_DIR/tmux-bell-real" 1
check "win-$key_1 created" "$([[ -f "$BELL_STATE/win-$key_1" ]] && echo 1 || echo 0)"
check "has bell_epoch" "$(grep -q '^bell_epoch=[0-9]' "$BELL_STATE/win-$key_1" && echo 1 || echo 0)"
check "has acked=0" "$(grep -q '^acked=0' "$BELL_STATE/win-$key_1" && echo 1 || echo 0)"
check "has active_mins" "$(grep -q '^active_mins=' "$BELL_STATE/win-$key_1" && echo 1 || echo 0)"

# --- Test 2: Debounce within 30s ---
echo ""
echo "=== Test: debounce within 30s ==="
epoch_before=$(grep 'bell_epoch=' "$BELL_STATE/win-$key_1" | cut -d= -f2)
bash "$SCRIPT_DIR/tmux-bell-real" 1
epoch_after=$(grep 'bell_epoch=' "$BELL_STATE/win-$key_1" | cut -d= -f2)
check "bell_epoch unchanged (debounced)" "$([[ "$epoch_before" = "$epoch_after" ]] && echo 1 || echo 0)"

# --- Test 3: Resets active_mins on new bell ---
echo ""
echo "=== Test: resets active_mins on new bell ==="
nm_id_2=$(tmux show-option -wqv -t work:2 @nm_id 2>/dev/null || true)
key_2="${nm_id_2:-2}"
printf 'bell_epoch=1000000000\nacked=1\nactive_mins=45\n' > "$BELL_STATE/win-$key_2.tmp" && mv "$BELL_STATE/win-$key_2.tmp" "$BELL_STATE/win-$key_2"
bash "$SCRIPT_DIR/tmux-bell-real" 2
mins=$(grep 'active_mins=' "$BELL_STATE/win-$key_2" | cut -d= -f2)
check "active_mins reset to 0" "$([[ "$mins" = "0" ]] && echo 1 || echo 0)"

# --- Test 4: Name resolution ---
echo ""
echo "=== Test: name resolution ==="
rm -f "$BELL_STATE/win-$key_1"
bash "$SCRIPT_DIR/tmux-bell-real" NM
check "win-$key_1 created via name 'NM'" "$([[ -f "$BELL_STATE/win-$key_1" ]] && echo 1 || echo 0)"

# --- Test 5: Invalid window ---
echo ""
echo "=== Test: invalid window ==="
output=$(bash "$SCRIPT_DIR/tmux-bell-real" "nonexistent-xyz" 2>&1)
check "error on invalid window" "$(echo "$output" | grep -q "No window" && echo 1 || echo 0)"

# --- Test 6: @nm_id keyed state path ---
echo ""
echo "=== Test: @nm_id keyed state ==="
# Set @nm_id on window 1 to exercise the nm_id path (not fallback to idx)
tmux set-option -w -t work:1 @nm_id "TEST-NM-ID" 2>/dev/null
rm -f "$BELL_STATE/win-TEST-NM-ID" "$BELL_STATE/win-1"
bash "$SCRIPT_DIR/tmux-bell-real" 1
check "state keyed by @nm_id (win-TEST-NM-ID exists)" "$([[ -f "$BELL_STATE/win-TEST-NM-ID" ]] && echo 1 || echo 0)"
check "state NOT keyed by idx (win-1 absent)" "$([[ ! -f "$BELL_STATE/win-1" ]] && echo 1 || echo 0)"

# --- Test 7: Migration-gap fallback ---
echo ""
echo "=== Test: migration-gap fallback ==="
# nm_id is set but win-TEST-NM-ID doesn't exist — legacy win-1 does
rm -f "$BELL_STATE/win-TEST-NM-ID" "$BELL_STATE/win-TEST-NM-ID.lock"
printf 'bell_epoch=%d\nacked=1\nactive_mins=5\n' "$(date +%s)" > "$BELL_STATE/win-1.tmp" && mv "$BELL_STATE/win-1.tmp" "$BELL_STATE/win-1"
# bell-real should find win-1 via fallback and update it
sleep 1  # ensure 1s passes for debounce check
bash "$SCRIPT_DIR/tmux-bell-real" 1
# The fallback reads win-1; since acked=1, it creates a new bell there
fb_acked=$(grep 'acked=' "$BELL_STATE/win-1" | cut -d= -f2)
check "fallback wrote to legacy win-1 (acked=0 after new bell)" "$([[ "$fb_acked" = "0" ]] && echo 1 || echo 0)"
check "win-TEST-NM-ID NOT created (fallback uses legacy)" "$([[ ! -f "$BELL_STATE/win-TEST-NM-ID" ]] && echo 1 || echo 0)"

# --- Test 8: Lock on canonical key during fallback ---
echo ""
echo "=== Test: lock on canonical key ==="
# Self-contained: clean state, run bell-real, check lock file created on canonical key
rm -f "$BELL_STATE/win-TEST-NM-ID" "$BELL_STATE/win-TEST-NM-ID.lock" "$BELL_STATE/win-1" "$BELL_STATE/win-1.lock"
printf 'bell_epoch=%d\nacked=1\nactive_mins=5\n' "$(date +%s)" > "$BELL_STATE/win-1.tmp" && mv "$BELL_STATE/win-1.tmp" "$BELL_STATE/win-1"
sleep 1
bash "$SCRIPT_DIR/tmux-bell-real" 1
check "lock on nm_id key (win-TEST-NM-ID.lock exists)" "$([[ -f "$BELL_STATE/win-TEST-NM-ID.lock" ]] && echo 1 || echo 0)"
check "lock NOT on idx key (win-1.lock absent)" "$([[ ! -f "$BELL_STATE/win-1.lock" ]] && echo 1 || echo 0)"

# Clean up — unset @nm_id to not pollute later tests
tmux set-option -w -u -t work:1 @nm_id 2>/dev/null
rm -f "$BELL_STATE/win-TEST-NM-ID" "$BELL_STATE/win-TEST-NM-ID.lock"

# --- Test 9: Post-migration write correctness (BellMigration TLA+ model) ---
echo ""
echo "=== Test: post-migration write targets canonical file ==="
# The TLA+ model (BellMigration_v2) proves the interleaving is safe.
# This test verifies the sequential post-condition: after migration completes,
# bell-real writes to win-{nm_id}, not win-{idx}. No sleep/parallelism needed.
tmux set-option -w -t work:1 @nm_id "SEQ-TEST" 2>/dev/null
rm -f "$BELL_STATE/win-SEQ-TEST" "$BELL_STATE/win-SEQ-TEST.lock" "$BELL_STATE/win-1" "$BELL_STATE/win-1.lock"
# Step 1: Create legacy state
printf 'bell_epoch=%d\nacked=1\nactive_mins=10\n' "$(date +%s)" > "$BELL_STATE/win-1.tmp" && mv "$BELL_STATE/win-1.tmp" "$BELL_STATE/win-1"
# Step 2: Run migration (renames win-1 → win-SEQ-TEST)
TMUX_BELL_SESSION=work "$SCRIPT_DIR/tmux-bell-age"
check "migration moved win-1 to win-SEQ-TEST" "$([[ -f "$BELL_STATE/win-SEQ-TEST" ]] && echo 1 || echo 0)"
check "legacy win-1 gone after migration" "$([[ ! -f "$BELL_STATE/win-1" ]] && echo 1 || echo 0)"
# Step 3: bell-real fires — must write to win-SEQ-TEST (canonical), not win-1
sleep 1  # debounce window
bash "$SCRIPT_DIR/tmux-bell-real" 1
_seq_acked=$(grep 'acked=' "$BELL_STATE/win-SEQ-TEST" 2>/dev/null | cut -d= -f2)
check "bell-real wrote to canonical win-SEQ-TEST (acked=0)" "$([ "$_seq_acked" = "0" ] && echo 1 || echo 0)"
check "no resurrection of win-1" "$([[ ! -f "$BELL_STATE/win-1" ]] && echo 1 || echo 0)"
tmux set-option -wu -t work:1 @nm_id 2>/dev/null
rm -f "$BELL_STATE/win-SEQ-TEST" "$BELL_STATE/win-SEQ-TEST.lock" "$BELL_STATE/win-1" "$BELL_STATE/win-1.lock"

# --- Test 9: userPromptSubmit reset — real hook against the isolated server ---
# Exercises the reset a human prompt performs: resolves @nm_id, falls back to
# legacy win-{idx} inside the lock, and (AutoSDE run-555ef6d4) creates no lock
# file when there is no bell state to reset.
echo ""
echo "=== Test: userPromptSubmit bell reset (hook) ==="
_REPO="$(cd "$SCRIPT_DIR/../.." && pwd)"
_PY="$_REPO/.venv/bin/python3"; [ -x "$_PY" ] || _PY=python3
_hook() {  # $1 = window index; runs the hook as kiro-cli would, in a temp cwd
  # The hook only touches a pane it owns (owned_pane): the pane's
  # process must be an ancestor with exactly one agent session in between. So
  # run it INSIDE the pane, under a bash copy named "claude" (comm == claude)
  # standing in for the agent session, and wait for a done marker.
  local cwd agent runner done_f i
  cwd=$(mktemp -d)
  agent="$cwd/claude"; cp "$(command -v bash)" "$agent"
  runner="$cwd/run.sh"; done_f="$cwd/done"
  printf '{"hook_event_name":"userPromptSubmit","cwd":"%s","prompt":"bell-reset-test"}' "$cwd" > "$cwd/in.json"
  cat > "$runner" <<EOF
XDG_STATE_HOME='$STATE_DIR' NEPTUNE_TMUX_SESSION=work NEPTUNE_MEMORY_EPISODE_STORAGE=local \\
  '$_PY' '$_REPO/hooks/userPromptSubmit' < '$cwd/in.json' >/dev/null 2>&1
touch '$done_f'
EOF
  tmux send-keys -t "work:$1" "'$agent' '$runner'" Enter
  for i in $(seq 1 200); do [ -e "$done_f" ] && break; sleep 0.1; done
  check "hook finished in pane work:$1" "$([[ -e "$done_f" ]] && echo 1 || echo 0)"
  rm -rf -- "${cwd:?}"
}
if "$_PY" -c 'import sys; sys.path.insert(0, "'"$_REPO"'"); import neptune_memory.tmux_pane' 2>/dev/null; then
  tmux set-option -w -t work:2 @nm_id "HOOK-T" 2>/dev/null
  rm -f "$BELL_STATE"/win-HOOK-T* "$BELL_STATE"/win-2 "$BELL_STATE"/win-2.lock
  # 9a: no state under either key → nothing written, no lock file created
  _hook 2
  check "no state: no win-HOOK-T created" "$([[ ! -e "$BELL_STATE/win-HOOK-T" ]] && echo 1 || echo 0)"
  check "no state: no win-HOOK-T.lock created" "$([[ ! -e "$BELL_STATE/win-HOOK-T.lock" ]] && echo 1 || echo 0)"
  # 9b: canonical state exists → reset to acked=0 active_mins=0, epoch kept
  printf 'bell_epoch=1234567890\nacked=1\nactive_mins=45\n' > "$BELL_STATE/win-HOOK-T"
  _hook 2
  check "canonical: active_mins reset to 0" "$(grep -qx 'active_mins=0' "$BELL_STATE/win-HOOK-T" && echo 1 || echo 0)"
  check "canonical: bell_epoch preserved" "$(grep -qx 'bell_epoch=1234567890' "$BELL_STATE/win-HOOK-T" && echo 1 || echo 0)"
  # 9c: only legacy win-{idx} exists (migration gap) → legacy reset, lock on canonical key
  rm -f "$BELL_STATE/win-HOOK-T" "$BELL_STATE/win-HOOK-T.lock"
  printf 'bell_epoch=1234567891\nacked=1\nactive_mins=30\n' > "$BELL_STATE/win-2"
  _hook 2
  check "gap: legacy win-2 reset (active_mins=0)" "$(grep -qx 'active_mins=0' "$BELL_STATE/win-2" && echo 1 || echo 0)"
  check "gap: no canonical file minted" "$([[ ! -e "$BELL_STATE/win-HOOK-T" ]] && echo 1 || echo 0)"
  check "gap: lock taken on canonical key" "$([[ -e "$BELL_STATE/win-HOOK-T.lock" && ! -e "$BELL_STATE/win-2.lock" ]] && echo 1 || echo 0)"
  tmux set-option -wu -t work:2 @nm_id 2>/dev/null
  rm -f "$BELL_STATE"/win-HOOK-T* "$BELL_STATE"/win-2 "$BELL_STATE"/win-2.lock

  # --- Test 10: which Stops end the turn ---
  # _run_hook HOOK SESSION_ID MODE — run a real hook in pane work:2 the way
  # a kiro-cli V3 engine does (stand-in "claude" launches it: MODE=agent), or
  # the way a tool subprocess does (an interpreter between, like a pytest of
  # hooks/stop run from the agent's shell: MODE=tool). V3 Stop payloads carry
  # no assistant_response; the main session has a V3 log under $HOME.
  # One long-lived stand-in engine for the whole sequence, like a real agent:
  # a turn's userPromptSubmit and Stop must share the engine as parent (the
  # turn-owner record). It sources each runner, so the hook is
  # its direct child.
  _HOOK_HOME=$(mktemp -d)
  _ENG_DIR=$(mktemp -d); _ENG_FIFO="$_ENG_DIR/q"; mkfifo "$_ENG_FIFO"
  cp "$(command -v bash)" "$_ENG_DIR/claude"
  printf 'echo $$ > %q; while :; do read -r f < %q || continue; [ "$f" = quit ] && exit 0; . "$f"; done\n' "$_ENG_DIR/pid" "$_ENG_FIFO" > "$_ENG_DIR/engine.sh"
  tmux send-keys -t "work:2" "'$_ENG_DIR/claude' '$_ENG_DIR/engine.sh'" Enter
  _eng_cleanup() {
    timeout 5 bash -c 'printf "quit\n" > "$1"' _ "$_ENG_FIFO" 2>/dev/null || true
    rm -rf -- "${_ENG_DIR:?}" "${_HOOK_HOME:?}"
    tmux set-option -pu -t work:2.0 @nm_turn_owner 2>/dev/null || true
  }
  trap _eng_cleanup EXIT INT TERM
  _ENG_PID=""
  for i in $(seq 1 50); do _ENG_PID=$(cat "$_ENG_DIR/pid" 2>/dev/null); [ -n "$_ENG_PID" ] && break; sleep 0.1; done
  check "stand-in engine running in pane" "$([ -n "$_ENG_PID" ] && echo 1 || echo 0)"
  _run_hook() {
    local hook="$1" sid="$2" mode="$3" cwd runner done_f launch i
    cwd=$(mktemp -d)
    runner="$cwd/run.sh"; done_f="$cwd/done"
    printf '{"hook_event_name":"%s","cwd":"%s","session_id":"%s","prompt":"turn-test"}' "$hook" "$cwd" "$sid" > "$cwd/in.json"
    # The launch as an argument list (quoted with %q into the runner); stdin
    # is in.json in every mode.
    local -a cmd=("$_PY" "$_REPO/hooks/$hook")
    # tool: a Python runner between engine and hook (a pytest of hooks/stop).
    [ "$mode" = tool ] && cmd=("$_PY" -c 'import subprocess,sys; subprocess.run(sys.argv[1:])' "$_PY" "$_REPO/hooks/$hook")
    # bashtool: a bash tool shell; "; true" stops bash exec'ing the hook.
    [ "$mode" = bashtool ] && cmd=(bash -c '"$@"; true' _ "$_PY" "$_REPO/hooks/$hook")
    launch=$(printf '%q ' "${cmd[@]}")
    if [ "$hook" = stop ] && [ "$sid" = sess_main ]; then
      local d; d="$_HOOK_HOME/.kiro/sessions/$(printf '%s' "$cwd" | sha256sum | cut -c1-16)/$sid"
      mkdir -p "$d"
      printf '%s\n' '{"payload":{"type":"turn_start"}}' '{"payload":{"type":"assistant","operationType":"Say","content":"done"}}' > "$d/messages.jsonl"
    fi
    cat > "$runner" <<EOF
# exec: the hook (or tool shell) replaces this subshell, so its parent is
# the engine itself -- as kiro's sh -c does for a single hook command.
( export HOME=$(printf %q "$_HOOK_HOME") XDG_STATE_HOME=$(printf %q "$STATE_DIR") NEPTUNE_TMUX_SESSION=work TMUX_BELL_SESSION=work NEPTUNE_MEMORY_EPISODE_STORAGE=local NEPTUNE_MEMORY_BELL=$(printf %q "$SCRIPT_DIR/tmux-bell")
exec $launch < $(printf %q "$cwd/in.json") >/dev/null 2>&1 )
echo \$? > $(printf %q "$done_f")
EOF
    timeout 5 bash -c 'printf "%s\n" "$1" > "$2"' _ "$runner" "$_ENG_FIFO" || check "engine accepted $hook" 0
    for i in $(seq 1 300); do [ -e "$done_f" ] && break; sleep 0.1; done
    check "$hook ($mode, $sid) finished in pane" "$([[ -e "$done_f" ]] && echo 1 || echo 0)"
    [ "$mode" = agent ] && check "$hook ($mode) exited 0" "$([ "$(cat "$done_f" 2>/dev/null)" = 0 ] && echo 1 || echo 0)"
    rm -rf -- "${cwd:?}"
  }
  _green() { [ "$(tmux show-options -wqv -t work:2 @agent_state)" = human-active ] && echo 1 || echo 0; }
  # A bell rewrites bell_epoch (userPromptSubmit only resets acked/active_mins).
  _epoch() { grep '^bell_epoch=' "$BELL_STATE/win-TURN-T" 2>/dev/null | cut -d= -f2; }
  _rang()  { [ "$(_epoch)" != "$_E0" ] && echo 1 || echo 0; }
  tmux set-option -w -t work:2 @nm_id "TURN-T" 2>/dev/null
  rm -f "$BELL_STATE"/win-TURN-T*
  printf 'bell_epoch=%d\nacked=1\nactive_mins=0\n' "$(( $(date +%s) - 120 ))" > "$BELL_STATE/win-TURN-T"

  _E0=$(_epoch)
  tmux set-option -pu -t work:2.0 @nm_turn_owner 2>/dev/null
  _run_hook userPromptSubmit sess_main agent
  check "prompt: window turned green" "$(_green)"
  _OWNER0=$(tmux show-options -pqv -t work:2.0 @nm_turn_owner)
  check "prompt: turn start stamped for the missed-bell backstop" "$([ -f "$BELL_STATE/turn-TURN-T" ] && echo 1 || echo 0)"
  check "prompt: recorded owner is the engine" "$([ -n "$_ENG_PID" ] && [ "${_OWNER0%%:*}" = "$_ENG_PID" ] && echo 1 || echo 0)"

  check "prompt: turn owner recorded" "$([ -n "$(tmux show-options -pqv -t work:2.0 @nm_turn_owner)" ] && echo 1 || echo 0)"

  _run_hook stop sess_main tool
  check "tool-subprocess Stop (python): green kept" "$(_green)"
  check "tool-subprocess Stop (python): no bell" "$([ "$(_rang)" = 0 ] && echo 1 || echo 0)"

  _run_hook stop sess_main bashtool
  check "tool-subprocess Stop (bash -c): green kept" "$(_green)"
  check "tool-subprocess Stop (bash -c): no bell" "$([ "$(_rang)" = 0 ] && echo 1 || echo 0)"

  rm -f "$BELL_STATE/turn-TURN-T"
  _run_hook userPromptSubmit sess_main bashtool
  check "tool-subprocess prompt: schedules no backstop bell" "$([ ! -f "$BELL_STATE/turn-TURN-T" ] && echo 1 || echo 0)"
  check "tool-subprocess prompt: owner unchanged" "$([ "$(tmux show-options -pqv -t work:2.0 @nm_turn_owner | cut -d: -f1)" != "" ] && [ "$(tmux show-options -pqv -t work:2.0 @nm_turn_owner)" = "$_OWNER0" ] && echo 1 || echo 0)"

  _run_hook stop sess_main agent
  check "main V3 Stop: green cleared" "$([ "$(_green)" = 0 ] && echo 1 || echo 0)"
  check "main V3 Stop: bell rang" "$(_rang)"

  _eng_cleanup; trap - EXIT INT TERM
  tmux set-option -wu -t work:2 @nm_id 2>/dev/null
  tmux set-option -wu -t work:2 @agent_state 2>/dev/null
  tmux set-option -u -t work:2 window-status-style 2>/dev/null
  tmux set-option -u -t work:2 window-status-current-format 2>/dev/null
  rm -f "$BELL_STATE"/win-TURN-T*
else
  echo "  - skipped: neptune_memory not importable by $_PY"
fi
rm -rf "$STATE_DIR"
echo ""
echo "=== Results: $PASS passed, $FAIL failed ==="
exit $((FAIL > 0 ? 1 : 0))
