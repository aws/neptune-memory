#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-bell-check.sh — Tests for tmux-bell-check (cron: fire pending bells when idle)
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

# --- Test 1: Fires bell when pane is idle ---
echo "=== Test: fires bell when pane is idle ==="
date +%s > "$BELL_STATE/pending-1.tmp" && mv "$BELL_STATE/pending-1.tmp" "$BELL_STATE/pending-1"
# NM window (index 1) already has "ask a question" content from harness
# Wait for pane content (same pattern as harness)
_found=0
for _i in $(seq 1 10); do
  tmux capture-pane -t "work:1.0" -p 2>/dev/null | grep -qE '^›  ask a question' && { _found=1; break; }
  sleep 0.2
done
[ "$_found" = 0 ] && echo "  WARN: pane content not ready after 2s" >&2
bash "$SCRIPT_DIR/tmux-bell-check" >/dev/null 2>&1 || true
check "pending-1 removed after idle detection" "$([[ ! -f "$BELL_STATE/pending-1" ]] && echo 1 || echo 0)"

# --- Test 2: Skips when pane is busy ---
echo ""
echo "=== Test: skips when pane is busy ==="
# Window 0 (dashboard) has no idle pattern
date +%s > "$BELL_STATE/pending-0.tmp" && mv "$BELL_STATE/pending-0.tmp" "$BELL_STATE/pending-0"
bash "$SCRIPT_DIR/tmux-bell-check"
check "pending-0 still exists (pane busy)" "$([[ -f "$BELL_STATE/pending-0" ]] && echo 1 || echo 0)"
rm -f "$BELL_STATE/pending-0"

# --- Test 3: Cleans up stale pending for gone window ---
echo ""
echo "=== Test: cleans stale pending for gone window ==="
date +%s > "$BELL_STATE/pending-99.tmp" && mv "$BELL_STATE/pending-99.tmp" "$BELL_STATE/pending-99"
bash "$SCRIPT_DIR/tmux-bell-check"
check "pending-99 removed (window gone)" "$([[ ! -f "$BELL_STATE/pending-99" ]] && echo 1 || echo 0)"

# --- Test 4: Validates index (rejects non-numeric) ---
echo ""
echo "=== Test: rejects non-numeric pending files ==="
echo "x" > "$BELL_STATE/pending-abc"
bash "$SCRIPT_DIR/tmux-bell-check"
check "pending-abc removed (invalid index)" "$([[ ! -f "$BELL_STATE/pending-abc" ]] && echo 1 || echo 0)"

# --- Test 5: Bails when session is down ---
echo ""
echo "=== Test: bails when session is down ==="
date +%s > "$BELL_STATE/pending-1.tmp" && mv "$BELL_STATE/pending-1.tmp" "$BELL_STATE/pending-1"
TMUX_BELL_SESSION=nonexistent-session bash "$SCRIPT_DIR/tmux-bell-check"
check "pending-1 preserved when session down" "$([[ -f "$BELL_STATE/pending-1" ]] && echo 1 || echo 0)"
rm -f "$BELL_STATE/pending-1"

# ═══════════════════════════════════════════════════════════════════════
# Phase 2 tests: working→idle transition detection
# ═══════════════════════════════════════════════════════════════════════

# --- Test 6: Transition detected — working marker + idle + acked → bell ---
echo ""
echo "=== Test: Phase 2 — transition fires bell ==="
# Set up: window 1 is idle (has "ask a question" from harness)
# Create working marker with recent timestamp
date +%s > "$BELL_STATE/working-1"
# Set bell state to acked
printf 'bell_epoch=%d\nacked=1\nactive_mins=0\n' "$(date +%s)" > "$BELL_STATE/win-1"
bash "$SCRIPT_DIR/tmux-bell-check"
# After: marker removed, bell fired (acked=0 in state)
check "working-1 marker removed" "$([[ ! -f "$BELL_STATE/working-1" ]] && echo 1 || echo 0)"
_acked=$(grep '^acked=' "$BELL_STATE/win-1" 2>/dev/null | cut -d= -f2)
check "bell fired (acked=0)" "$([ "$_acked" = "0" ] && echo 1 || echo 0)"

# --- Test 7: No spurious bell — idle without marker → no bell ---
echo ""
echo "=== Test: Phase 2 — no marker, no bell (already idle) ==="
rm -f "$BELL_STATE/working-1"
printf 'bell_epoch=%d\nacked=1\nactive_mins=0\n' "$(date +%s)" > "$BELL_STATE/win-1"
bash "$SCRIPT_DIR/tmux-bell-check"
_acked=$(grep '^acked=' "$BELL_STATE/win-1" 2>/dev/null | cut -d= -f2)
check "bell NOT fired (still acked=1)" "$([ "$_acked" = "1" ] && echo 1 || echo 0)"

# --- Test 8: Unacked debounce — working marker + unacked → no double bell ---
echo ""
echo "=== Test: Phase 2 — unacked state prevents double bell ==="
date +%s > "$BELL_STATE/working-1"
printf 'bell_epoch=%d\nacked=0\nactive_mins=0\n' "$(( $(date +%s) - 60 ))" > "$BELL_STATE/win-1"
_epoch_before=$(grep '^bell_epoch=' "$BELL_STATE/win-1" | cut -d= -f2)
bash "$SCRIPT_DIR/tmux-bell-check"
check "working-1 marker removed (consumed)" "$([[ ! -f "$BELL_STATE/working-1" ]] && echo 1 || echo 0)"
_epoch_after=$(grep '^bell_epoch=' "$BELL_STATE/win-1" | cut -d= -f2)
check "bell_epoch unchanged (no re-bell)" "$([ "$_epoch_before" = "$_epoch_after" ] && echo 1 || echo 0)"
_acked=$(grep '^acked=' "$BELL_STATE/win-1" | cut -d= -f2)
check "acked stays 0 (no re-bell)" "$([ "$_acked" = "0" ] && echo 1 || echo 0)"

# --- Test 9: Stale marker ignored (>5min old) ---
echo ""
echo "=== Test: Phase 2 — stale marker (>5min) ignored ==="
# Write marker with timestamp from 10 minutes ago
echo $(( $(date +%s) - 600 )) > "$BELL_STATE/working-1"
printf 'bell_epoch=%d\nacked=1\nactive_mins=0\n' "$(date +%s)" > "$BELL_STATE/win-1"
bash "$SCRIPT_DIR/tmux-bell-check"
check "stale marker removed" "$([[ ! -f "$BELL_STATE/working-1" ]] && echo 1 || echo 0)"
_acked=$(grep '^acked=' "$BELL_STATE/win-1" 2>/dev/null | cut -d= -f2)
check "bell NOT fired (stale marker)" "$([ "$_acked" = "1" ] && echo 1 || echo 0)"

# --- Test 10: EXCLUDE skips window in Phase 2 ---
echo ""
echo "=== Test: Phase 2 — EXCLUDE prevents bell ==="
date +%s > "$BELL_STATE/working-1"
printf 'bell_epoch=%d\nacked=1\nactive_mins=0\n' "$(date +%s)" > "$BELL_STATE/win-1"
TMUX_BELL_EXCLUDE=1 bash "$SCRIPT_DIR/tmux-bell-check"
_acked=$(grep '^acked=' "$BELL_STATE/win-1" 2>/dev/null | cut -d= -f2)
check "excluded window not belled (acked=1)" "$([ "$_acked" = "1" ] && echo 1 || echo 0)"
check "working-1 marker preserved (excluded before consume)" "$([[ -f "$BELL_STATE/working-1" ]] && echo 1 || echo 0)"
rm -f "$BELL_STATE/working-1"

# --- Test 11: Working marker created for busy window ---
echo ""
echo "=== Test: Phase 2 — working marker created for busy window ==="
rm -f "$BELL_STATE/working-0"
bash "$SCRIPT_DIR/tmux-bell-check"
check "working-0 created for busy window" "$([[ -f "$BELL_STATE/working-0" ]] && echo 1 || echo 0)"
rm -f "$BELL_STATE/working-0"

# --- Test 12: @nm_id keyed state ---
echo ""
echo "=== Test: @nm_id keyed state ==="
tmux set-option -w -t work:1 @nm_id "CHK-TEST" 2>/dev/null
rm -f "$BELL_STATE/win-CHK-TEST" "$BELL_STATE/win-1" "$BELL_STATE/working-CHK-TEST" "$BELL_STATE/working-1"
printf 'bell_epoch=%d\nacked=1\nactive_mins=30\n' "$(date +%s)" > "$BELL_STATE/win-CHK-TEST.tmp" && mv "$BELL_STATE/win-CHK-TEST.tmp" "$BELL_STATE/win-CHK-TEST"
touch "$BELL_STATE/working-CHK-TEST"
bash "$SCRIPT_DIR/tmux-bell-check"
check "working-CHK-TEST consumed (nm_id keyed)" "$([[ ! -f "$BELL_STATE/working-CHK-TEST" ]] && echo 1 || echo 0)"
_acked=$(grep '^acked=' "$BELL_STATE/win-CHK-TEST" 2>/dev/null | cut -d= -f2)
check "bell fired on nm_id state (acked changed 1→0)" "$([ "$_acked" = "0" ] && echo 1 || echo 0)"
rm -f "$BELL_STATE/win-CHK-TEST" "$BELL_STATE/win-CHK-TEST.lock"

# --- Test 13: Migration-gap fallback for state file ---
echo ""
echo "=== Test: migration-gap fallback (state) ==="
# nm_id set but only idx-keyed file exists
rm -f "$BELL_STATE/win-CHK-TEST"
printf 'bell_epoch=%d\nacked=0\nactive_mins=15\n' "$(date +%s)" > "$BELL_STATE/win-1.tmp" && mv "$BELL_STATE/win-1.tmp" "$BELL_STATE/win-1"
touch "$BELL_STATE/working-1"
bash "$SCRIPT_DIR/tmux-bell-check"
check "fallback: working-1 consumed via idx fallback" "$([[ ! -f "$BELL_STATE/working-1" ]] && echo 1 || echo 0)"
rm -f "$BELL_STATE/win-1" "$BELL_STATE/win-1.lock"

# --- Test 14: Migration-gap fallback for working marker ---
echo ""
echo "=== Test: migration-gap fallback (working marker) ==="
# nm_id-keyed state exists, but working marker is idx-keyed
printf 'bell_epoch=%d\nacked=0\nactive_mins=15\n' "$(date +%s)" > "$BELL_STATE/win-CHK-TEST.tmp" && mv "$BELL_STATE/win-CHK-TEST.tmp" "$BELL_STATE/win-CHK-TEST"
rm -f "$BELL_STATE/working-CHK-TEST"
touch "$BELL_STATE/working-1"
bash "$SCRIPT_DIR/tmux-bell-check"
check "fallback: working-1 consumed via idx working fallback" "$([[ ! -f "$BELL_STATE/working-1" ]] && echo 1 || echo 0)"
rm -f "$BELL_STATE/win-CHK-TEST" "$BELL_STATE/win-CHK-TEST.lock" "$BELL_STATE/working-1"

tmux set-option -wu -t work:1 @nm_id 2>/dev/null

# --- Test 15: working pane whose output contains the idle text ---
# Live-fire S12: an agent's own output ("grep 'ask a question'", a pasted
# message) used to read as an idle prompt. Every minute the cron then cleared
# the agent's human-active green, and with a working marker present rang it
# — mid-turn. Window 2 plays a working agent.
echo ""
echo "=== Test: working pane with idle text in its output ==="
tmux send-keys -t "work:2" "clear; printf '%s\n' \"echo 'tooltrap: ask a question or describe a task'\" 'NeptuneMemory · auto · ◔ 10%' '›  Kiro is working · 44s · Type to steer · Ctrl+S to queue'" Enter
for _i in $(seq 1 25); do tmux capture-pane -t "work:2.0" -p | grep -q '^›  Kiro is working' && break; sleep 0.2; done
tmux set-option -w -t work:2 @agent_state human-active
tmux set-option -t work:2 window-status-style "fg=colour231,bg=colour28"
date +%s > "$BELL_STATE/working-2"
printf 'bell_epoch=%d\nacked=1\nactive_mins=0\n' "$(date +%s)" > "$BELL_STATE/win-2"
date +%s > "$BELL_STATE/pending-2.tmp" && mv "$BELL_STATE/pending-2.tmp" "$BELL_STATE/pending-2"
bash "$SCRIPT_DIR/tmux-bell-check"
check "working: human-active green kept" "$([ "$(tmux show-options -wqv -t work:2 @agent_state)" = human-active ] && echo 1 || echo 0)"
check "working: no bell (still acked)" "$(grep -qx 'acked=1' "$BELL_STATE/win-2" && echo 1 || echo 0)"
check "working: pending bell still waiting" "$([[ -f "$BELL_STATE/pending-2" ]] && echo 1 || echo 0)"
check "working: marker refreshed, not consumed" "$([[ -f "$BELL_STATE/working-2" ]] && echo 1 || echo 0)"

# --- Test 16: same window goes idle → green cleared and the transition bells ---
echo ""
echo "=== Test: then the input line shows the placeholder → idle ==="
tmux send-keys -t "work:2" "clear; printf '%s\n' 'NeptuneMemory · auto · ◔ 10%' '›  ask a question or describe a task ↵'" Enter
for _i in $(seq 1 25); do tmux capture-pane -t "work:2.0" -p | grep -q '^›  ask a question or describe a task ↵' && break; sleep 0.2; done
bash "$SCRIPT_DIR/tmux-bell-check"
check "idle: human-active cleared (backstop)" "$([ -z "$(tmux show-options -wqv -t work:2 @agent_state)" ] && echo 1 || echo 0)"
check "idle: pending bell fired" "$([[ ! -f "$BELL_STATE/pending-2" ]] && echo 1 || echo 0)"
check "idle: bell rang (acked=0)" "$(grep -qx 'acked=0' "$BELL_STATE/win-2" && echo 1 || echo 0)"
tmux set-option -u -t work:2 window-status-style 2>/dev/null
rm -f "$BELL_STATE/win-2" "$BELL_STATE/win-2.lock" "$BELL_STATE/working-2" "$BELL_STATE/pending-2"

# --- Test 17: a human typing into an idle agent's input is not "idle" ---
echo ""
echo "=== Test: typed text on the input line → not idle ==="
tmux send-keys -t "work:2" "clear; printf '%s\n' 'NeptuneMemory · auto · ◔ 10%' '› pull up and rebase'" Enter
for _i in $(seq 1 25); do tmux capture-pane -t "work:2.0" -p | grep -q '^› pull up and rebase' && break; sleep 0.2; done
date +%s > "$BELL_STATE/pending-2.tmp" && mv "$BELL_STATE/pending-2.tmp" "$BELL_STATE/pending-2"
bash "$SCRIPT_DIR/tmux-bell-check"
check "typing: pending bell held" "$([[ -f "$BELL_STATE/pending-2" ]] && echo 1 || echo 0)"
rm -f "$BELL_STATE/pending-2" "$BELL_STATE/working-2" "$BELL_STATE/win-2" "$BELL_STATE/win-2.lock"
# --- Test 18: missing lib-pane-idle.sh fails loudly (partial deploy) ---
echo ""
echo "=== Test: missing idle library → non-zero exit, not silent ==="
_lonely=$(mktemp -d)
cp "$SCRIPT_DIR/tmux-bell-check" "$_lonely/"
date +%s > "$BELL_STATE/pending-1.tmp" && mv "$BELL_STATE/pending-1.tmp" "$BELL_STATE/pending-1"
# No-op logger stub: the script logs the missing lib to syslog, which a test
# must not do (it reads like a production outage). The script only appends to
# PATH, so the stub wins; stderr is still asserted below.
_nolog=$(mktemp -d); printf '#!/bin/sh\nexit 0\n' > "$_nolog/logger"; chmod +x "$_nolog/logger"
_err=$(PATH="$_nolog:$PATH" bash "$_lonely/tmux-bell-check" 2>&1 >/dev/null) && _rc=0 || _rc=$?
rm -rf -- "${_nolog:?}"
check "missing lib: exits non-zero" "$([ "$_rc" != 0 ] && echo 1 || echo 0)"
check "missing lib: says what is missing" "$(printf '%s' "$_err" | grep -q 'lib-pane-idle.sh' && echo 1 || echo 0)"
check "missing lib: pending bell left for a fixed install" "$([[ -f "$BELL_STATE/pending-1" ]] && echo 1 || echo 0)"
rm -rf -- "${_lonely:?}" "$BELL_STATE/pending-1"

# --- Test 18b: run through a symlink, as cron and the F12 binding do ---
# (~/bin/tmux-bell-check -> ~/.neptune-memory/bin/tmux-bell-check; the lib is
# only beside the target.)
echo ""
echo "=== Test: scripts run via a symlink find the idle library ==="
_deploy=$(mktemp -d); _links=$(mktemp -d)
for _f in tmux-bell-check tmux-bell-toggle tmux-bell-real tmux-bell-color lib-pane-idle.sh; do cp "$SCRIPT_DIR/$_f" "$_deploy/"; done
ln -s "$_deploy/tmux-bell-check" "$_links/tmux-bell-check"
ln -s "$_deploy/tmux-bell-toggle" "$_links/tmux-bell-toggle"
_err=$(bash "$_links/tmux-bell-check" 2>&1 >/dev/null) && _rc=0 || _rc=$?
check "symlinked tmux-bell-check: exits 0" "$([ "$_rc" = 0 ] && echo 1 || echo 0)"
check "symlinked tmux-bell-check: no missing-lib error" "$(printf '%s' "$_err" | grep -q 'missing' && echo 0 || echo 1)"
tmux set-option -w -t work:1 @agent_state human-active 2>/dev/null
_err=$(bash "$_links/tmux-bell-toggle" 1 2>&1 >/dev/null) && _rc=0 || _rc=$?
check "symlinked tmux-bell-toggle: no missing-lib error" "$(printf '%s' "$_err" | grep -q 'missing' && echo 0 || echo 1)"
check "symlinked tmux-bell-toggle: idle pane's human-active cleared" "$([ -z "$(tmux show-option -wqv -t work:1 @agent_state 2>/dev/null)" ] && echo 1 || echo 0)"
tmux set-option -wu -t work:1 @agent_state 2>/dev/null
rm -rf -- "${_deploy:?}" "${_links:?}"

# --- Test 18c: an unresolvable own path fails closed, never sources $PWD ---
echo ""
echo "=== Test: unresolved own path exits 1 and does not source the cwd's lib ==="
_stub=$(mktemp -d); _cwd=$(mktemp -d)
printf '#!/bin/sh\nexit 1\n' > "$_stub/readlink"; cp "$_stub/readlink" "$_stub/python3"
chmod +x "$_stub/readlink" "$_stub/python3"
printf 'touch "%s/sourced"\n' "$_cwd" > "$_cwd/lib-pane-idle.sh"
for _s in tmux-bell-check tmux-bell-toggle; do
  rm -f "$_cwd/sourced"
  _err=$(cd "$_cwd" && PATH="$_stub:$PATH" bash "$SCRIPT_DIR/$_s" 1 2>&1 >/dev/null) && _rc=0 || _rc=$?
  check "$_s: unresolved path exits 1 (rc=$_rc)" "$([ "$_rc" = 1 ] && printf '%s' "$_err" | grep -q 'cannot resolve own path' && echo 1 || echo 0)"
  check "$_s: did not source \$PWD/lib-pane-idle.sh" "$([ ! -e "$_cwd/sourced" ] && echo 1 || echo 0)"
done
rm -rf -- "${_stub:?}" "${_cwd:?}"

# --- Test 20: missed-bell backstop ---
# A turn started (userPromptSubmit's turn-<nm_id> stamp) and its Stop never
# rang. Steady state is acked=0 (every prompt resets it), which the old
# working->idle backstop skipped: the agent then sat idle, unrung.
echo ""
echo "=== Test: missed-bell backstop rings an idle pane whose turn never rang ==="
tmux set-option -w -t work:1 @nm_id "TURN-CHK" 2>/dev/null
rm -f "$BELL_STATE"/win-TURN-CHK* "$BELL_STATE"/working-TURN-CHK "$BELL_STATE"/turn-*TURN-CHK
_now() { date +%s; }
_old=$(( $(_now) - 900 ))
_bell_ep() { grep '^bell_epoch=' "$BELL_STATE/win-TURN-CHK" 2>/dev/null | cut -d= -f2; }
_turn() { echo "$1" > "$BELL_STATE/turn-TURN-CHK"; }
_idle() { echo "$1 $2" > "$BELL_STATE/turn-idle-TURN-CHK"; }
_state() { printf 'bell_epoch=%d\nacked=0\nactive_mins=5\n' "$1" > "$BELL_STATE/win-TURN-CHK"; }
_tick() { bash "$SCRIPT_DIR/tmux-bell-check" >/dev/null 2>&1 || true; }
_rang() { [ "$(_bell_ep)" != "$_old" ] && echo 1 || echo 0; }
_not() { [ "$1" = 1 ] && echo 0 || echo 1; }

T=$(( $(_now) - 600 ))
_state "$_old"; _turn "$T"; rm -f "$BELL_STATE/turn-idle-TURN-CHK"; _tick
check "first idle sighting: no bell yet (the Stop's grace starts now)" "$(_not "$(_rang)")"
check "first idle sighting recorded for this turn" "$([ "$(cut -d' ' -f1 "$BELL_STATE/turn-idle-TURN-CHK" 2>/dev/null)" = "$T" ] && echo 1 || echo 0)"

_state "$_old"; _turn "$T"; _idle "$T" $(( $(_now) - 30 )); _tick
check "idle within grace: no bell" "$(_not "$(_rang)")"
check "idle within grace: markers kept" "$([ -f "$BELL_STATE/turn-TURN-CHK" ] && echo 1 || echo 0)"

_state "$_old"; _turn "$T"; _idle "$(( T - 1000 ))" $(( $(_now) - 500 )); _tick
check "idle sighting from an older turn is void: no bell, re-sighted" "$([ "$(_rang)" = 0 ] && [ "$(cut -d' ' -f1 "$BELL_STATE/turn-idle-TURN-CHK")" = "$T" ] && echo 1 || echo 0)"

_state "$_old"; _turn "$T"; _idle "$T" $(( $(_now) - 500 )); _tick
check "idle past grace, no bell since turn start: rang" "$(_rang)"
check "markers consumed after the ring" "$([ ! -f "$BELL_STATE/turn-TURN-CHK" ] && [ ! -f "$BELL_STATE/turn-idle-TURN-CHK" ] && echo 1 || echo 0)"

_state "$_old"; _tick
check "no turn marker: nothing rung (one bell per turn)" "$(_not "$(_rang)")"

_state "$(( T + 30 ))"; _turn "$T"; _idle "$T" $(( $(_now) - 500 )); _tick
check "Stop already rang this turn: no second bell" "$([ "$(_bell_ep)" = "$(( T + 30 ))" ] && echo 1 || echo 0)"
check "Stop already rang this turn: markers consumed" "$([ ! -f "$BELL_STATE/turn-TURN-CHK" ] && echo 1 || echo 0)"

_state "$T"; _turn "$T"; _idle "$T" $(( $(_now) - 500 )); _tick
check "bell in the same second the turn started is the previous turn's: rang" "$([ "$(_bell_ep)" != "$T" ] && echo 1 || echo 0)"

_state "$_old"; _turn "$T"; _idle "$T" $(( $(_now) - 500 ))
tmux set-option -w -t work:1 @dispatch live 2>/dev/null; _tick
tmux set-option -wu -t work:1 @dispatch 2>/dev/null
check "dispatched window: no backstop bell, marker kept" "$([ "$(_rang)" = 0 ] && [ -f "$BELL_STATE/turn-TURN-CHK" ] && echo 1 || echo 0)"

printf 'bell_epoch=%d\nacked=0\nactive_mins=5\norigin=dispatch\n' "$_old" > "$BELL_STATE/win-TURN-CHK"
_turn "$T"; _idle "$T" $(( $(_now) - 500 )); _tick
check "dispatched turn (origin=dispatch) counts as closed: no bell, markers removed" "$([ "$(_rang)" = 0 ] && [ ! -f "$BELL_STATE/turn-TURN-CHK" ] && echo 1 || echo 0)"

# Visited and cleared (F12 ack) before the backstop's grace ran out: the
# human has seen the window, so it must not ring again.
_state "$_old"; _turn "$T"; _idle "$T" $(( $(_now) - 30 ))
bash "$SCRIPT_DIR/tmux-bell-toggle" 1 >/dev/null 2>&1 || true
check "ack (F12) closes the open turn" "$([ ! -f "$BELL_STATE/turn-TURN-CHK" ] && [ ! -f "$BELL_STATE/turn-idle-TURN-CHK" ] && echo 1 || echo 0)"
_tick
check "cleared window: backstop does not re-ring it" "$(_not "$(_rang)")"
# The old working->idle path must not re-ring a cleared window either.
_state "$_old"; date +%s > "$BELL_STATE/working-TURN-CHK"
bash "$SCRIPT_DIR/tmux-bell-toggle" 1 >/dev/null 2>&1 || true
_tick
check "cleared window: working->idle transition does not re-ring it" "$([ "$(_bell_ep)" = "$_old" ] && echo 1 || echo 0)"

# Working pane: window 2 shows the TUI working line.
tmux set-option -w -t work:2 @nm_id "TURN-WRK" 2>/dev/null
tmux send-keys -t "work:2" "clear; printf '%s\n' 'NeptuneMemory · auto · ◔ 10%' '›  Kiro is working · 3m · Type to steer · Ctrl+S to queue'" Enter
for _i in $(seq 1 25); do tmux capture-pane -t "work:2.0" -p | grep -q '^›  Kiro is working' && break; sleep 0.2; done
printf 'bell_epoch=%d\nacked=0\nactive_mins=5\n' "$_old" > "$BELL_STATE/win-TURN-WRK"
echo "$T" > "$BELL_STATE/turn-TURN-WRK"; echo "$T $(( $(_now) - 500 ))" > "$BELL_STATE/turn-idle-TURN-WRK"
_tick
check "working pane: no bell however old the turn" "$([ "$(grep '^bell_epoch=' "$BELL_STATE/win-TURN-WRK" | cut -d= -f2)" = "$_old" ] && echo 1 || echo 0)"
check "working pane: turn kept, stale idle sighting dropped" "$([ -f "$BELL_STATE/turn-TURN-WRK" ] && [ ! -f "$BELL_STATE/turn-idle-TURN-WRK" ] && echo 1 || echo 0)"

echo "$T" > "$BELL_STATE/turn-GONE-WIN"; echo "$T 1" > "$BELL_STATE/turn-idle-GONE-WIN"; _tick
check "markers of a window that no longer exists are swept" "$([ ! -e "$BELL_STATE/turn-GONE-WIN" ] && [ ! -e "$BELL_STATE/turn-idle-GONE-WIN" ] && echo 1 || echo 0)"

rm -f "$BELL_STATE/turn-TURN-CHK"; ln -s /etc/passwd "$BELL_STATE/turn-TURN-CHK"; _tick
check "symlinked marker removed, target untouched" "$([ ! -e "$BELL_STATE/turn-TURN-CHK" ] && [ ! -L "$BELL_STATE/turn-TURN-CHK" ] && echo 1 || echo 0)"
tmux set-option -wu -t work:1 @nm_id 2>/dev/null; tmux set-option -wu -t work:2 @nm_id 2>/dev/null
rm -f "$BELL_STATE"/win-TURN-* "$BELL_STATE"/turn-* "$BELL_STATE"/working-TURN-*

# --- Cleanup ---
rm -rf "$STATE_DIR"
echo ""
echo "=== Results: $PASS passed, $FAIL failed ==="
exit $((FAIL > 0 ? 1 : 0))
