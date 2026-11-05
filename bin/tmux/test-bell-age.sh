#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-bell-age.sh — Tests for tmux-bell-age (cron: advance heat counters)
set -uo pipefail

[ "${_TMUX_TEST_ISOLATED:-}" = "1" ] || { echo "FATAL: must run via run-tests-safe.sh" >&2; exit 1; }

export TMUX_BELL_SESSION="test-bell-$$-nonexistent"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
STATE_DIR=$(mktemp -d)
TMPDIR_TEST=$(mktemp -d)
export XDG_STATE_HOME="$STATE_DIR"
BELL_STATE="$STATE_DIR/tmux-bell"
mkdir -p "$BELL_STATE"

# Create a minimal workspace.json for interval reading
WS_DIR=$(mktemp -d)
echo '{"bell":{"age_interval_minutes":15}}' > "$WS_DIR/workspace.json"
export NEPTUNE_MEMORY_WORKSPACE="$WS_DIR/workspace.json"

PASS=0 FAIL=0
check() {
  local desc="$1" ok="$2"
  if [ "$ok" = "1" ]; then echo "  ✓ $desc"; ((PASS++))
  else echo "  ✗ $desc"; ((FAIL++)); fi
}

# --- Test 1: Increments active_mins for unacked window ---
echo "=== Test: increments active_mins ==="
printf 'bell_epoch=%d\nacked=0\nactive_mins=30\n' "$(date +%s)" > "$BELL_STATE/win-1.tmp" && mv "$BELL_STATE/win-1.tmp" "$BELL_STATE/win-1"
# bell-age checks client_activity via list-clients. We can't attach in non-interactive
# context, so we override the idle check by setting last_input to now via a wrapper.
# Simpler: just test the idle path and the logic path separately by patching the script.
# Actually: use tmux set-option to fake client activity won't work either.
# Best approach: extract the core logic test by pre-setting the idle threshold check.
# The script exits if (now - last_input) >= 300. If no client, last_input is empty → exits.
# We'll test the idle exit (Test 3) and test the logic by directly calling with a mock.

# Create a patched copy that skips the idle check and in-loop prune
cp "$SCRIPT_DIR/tmux-bell-age" "$TMPDIR_TEST/bell-age-no-idle"
cp "$SCRIPT_DIR/tmux-bell-color" "$TMPDIR_TEST/tmux-bell-color"
sed -i -e '/\[\[ "\$last_input" =~ /s/.*/: # skip idle check/' \
    -e 's/if \[ \$((now - last_input)) -ge 300 \]/if false/' \
    -e '/list-windows.*grep -qx.*rm -f/s/.*/  : # skip prune/' "$TMPDIR_TEST/bell-age-no-idle"
chmod +x "$TMPDIR_TEST/bell-age-no-idle"

"$TMPDIR_TEST/bell-age-no-idle"
mins=$(grep 'active_mins=' "$BELL_STATE/win-1" | cut -d= -f2)
check "active_mins incremented to 45" "$([[ "$mins" = "45" ]] && echo 1 || echo 0)"

# --- Test 2: Skips acked windows ---
echo ""
echo "=== Test: skips acked windows ==="
printf 'bell_epoch=%d\nacked=1\nactive_mins=30\n' "$(date +%s)" > "$BELL_STATE/win-2.tmp" && mv "$BELL_STATE/win-2.tmp" "$BELL_STATE/win-2"
bash "$TMPDIR_TEST/bell-age-no-idle" "$SCRIPT_DIR/tmux-bell-age"
mins=$(grep 'active_mins=' "$BELL_STATE/win-2" | cut -d= -f2)
check "active_mins unchanged at 30 (acked)" "$([[ "$mins" = "30" ]] && echo 1 || echo 0)"

# --- Test 3: Exits when idle (no client activity) ---
echo ""
echo "=== Test: exits when idle ==="
printf 'bell_epoch=%d\nacked=0\nactive_mins=10\n' "$(date +%s)" > "$BELL_STATE/win-3.tmp" && mv "$BELL_STATE/win-3.tmp" "$BELL_STATE/win-3"
# No client attached — should exit early
bash "$SCRIPT_DIR/tmux-bell-age"
mins=$(grep 'active_mins=' "$BELL_STATE/win-3" | cut -d= -f2)
check "active_mins unchanged at 10 (idle)" "$([[ "$mins" = "10" ]] && echo 1 || echo 0)"

# --- Test 4: Respects interval from config ---
echo ""
echo "=== Test: respects interval from config ==="
echo '{"bell":{"age_interval_minutes":5}}' > "$WS_DIR/workspace.json"
printf 'bell_epoch=%d\nacked=0\nactive_mins=10\n' "$(date +%s)" > "$BELL_STATE/win-4.tmp" && mv "$BELL_STATE/win-4.tmp" "$BELL_STATE/win-4"
bash "$TMPDIR_TEST/bell-age-no-idle" "$SCRIPT_DIR/tmux-bell-age"
mins=$(grep 'active_mins=' "$BELL_STATE/win-4" | cut -d= -f2)
check "active_mins incremented by 5 (to 15)" "$([[ "$mins" = "15" ]] && echo 1 || echo 0)"

# --- Test 5: Heat log truncation ---
echo ""
echo "=== Test: heat log truncation ==="
now=$(date +%s)
old=$((now - 100000))
echo "$old ID0001" > "$BELL_STATE/heat.log"
echo "$now ID0002" >> "$BELL_STATE/heat.log"
bash "$TMPDIR_TEST/bell-age-no-idle" "$SCRIPT_DIR/tmux-bell-age"
lines=$(wc -l < "$BELL_STATE/heat.log")
check "old entry truncated (1 line remains)" "$([[ "$lines" = "1" ]] && echo 1 || echo 0)"

# --- Test 6: @nm_id migration renames win-{idx} to win-{nm_id}  ---
echo ""
echo "=== Test: @nm_id migration ==="
# Set @nm_id on window 1 in the test tmux
tmux set-option -w -t work:1 @nm_id "MIG-TEST" 2>/dev/null
# Create a legacy idx-keyed state file for window 1
printf 'bell_epoch=%d\nacked=0\nactive_mins=20\n' "$(date +%s)" > "$BELL_STATE/win-1.tmp" && mv "$BELL_STATE/win-1.tmp" "$BELL_STATE/win-1"
# Override the session for the patched script
TMUX_BELL_SESSION=work bash "$TMPDIR_TEST/bell-age-no-idle"
check "win-1 migrated to win-MIG-TEST" "$([[ -f "$BELL_STATE/win-MIG-TEST" ]] && echo 1 || echo 0)"
check "legacy win-1 removed after migration" "$([[ ! -f "$BELL_STATE/win-1" ]] && echo 1 || echo 0)"
mig_mins=$(grep 'active_mins=' "$BELL_STATE/win-MIG-TEST" 2>/dev/null | cut -d= -f2)
check "migrated file preserves data (active_mins present)" "$([[ -n "$mig_mins" ]] && echo 1 || echo 0)"
# Clean up
tmux set-option -wu -t work:1 @nm_id 2>/dev/null
rm -f "$BELL_STATE/win-MIG-TEST" "$BELL_STATE/win-MIG-TEST.lock"

# --- Test 7: Migration skips when nm_id==idx ---
echo ""
echo "=== Test: migration skip when nm_id==idx ==="
tmux set-option -w -t work:1 @nm_id "1" 2>/dev/null
printf 'bell_epoch=%d\nacked=0\nactive_mins=5\n' "$(date +%s)" > "$BELL_STATE/win-1.tmp" && mv "$BELL_STATE/win-1.tmp" "$BELL_STATE/win-1"
TMUX_BELL_SESSION=work bash "$TMPDIR_TEST/bell-age-no-idle"
check "win-1 still exists (no rename needed)" "$([[ -f "$BELL_STATE/win-1" ]] && echo 1 || echo 0)"
tmux set-option -wu -t work:1 @nm_id 2>/dev/null

# --- Test 8: Migration does not overwrite existing dst ---
echo ""
echo "=== Test: migration no-clobber ==="
tmux set-option -w -t work:1 @nm_id "NOCLOBBER" 2>/dev/null
printf 'bell_epoch=111\nacked=0\nactive_mins=1\n' > "$BELL_STATE/win-1.tmp" && mv "$BELL_STATE/win-1.tmp" "$BELL_STATE/win-1"
printf 'bell_epoch=999\nacked=1\nactive_mins=99\n' > "$BELL_STATE/win-NOCLOBBER.tmp" && mv "$BELL_STATE/win-NOCLOBBER.tmp" "$BELL_STATE/win-NOCLOBBER"
# Make the ordering explicit: dst is newer than src → dst must be kept.
touch -d '-60 seconds' "$BELL_STATE/win-1"
TMUX_BELL_SESSION=work bash "$TMPDIR_TEST/bell-age-no-idle"
dst_epoch=$(grep 'bell_epoch=' "$BELL_STATE/win-NOCLOBBER" | cut -d= -f2)
check "existing dst preserved (epoch=999)" "$([[ "$dst_epoch" = "999" ]] && echo 1 || echo 0)"
check "older legacy src removed" "$([[ ! -f "$BELL_STATE/win-1" ]] && echo 1 || echo 0)"
tmux set-option -wu -t work:1 @nm_id 2>/dev/null
rm -f "$BELL_STATE/win-NOCLOBBER" "$BELL_STATE/win-NOCLOBBER.lock"

# --- Test 9: both exist, legacy src is NEWER → src wins (TLA+ LatestRetained) ---
# A writer that read @nm_id before tagging writes win-{idx} after migration
# already created win-{nm_id}; that write is the newest and must survive.
echo ""
echo "=== Test: migration keeps newer legacy write ==="
tmux set-option -w -t work:1 @nm_id "NEWERSRC" 2>/dev/null
printf 'bell_epoch=222\nacked=1\nactive_mins=7\n' > "$BELL_STATE/win-NEWERSRC.tmp" && mv "$BELL_STATE/win-NEWERSRC.tmp" "$BELL_STATE/win-NEWERSRC"
touch -d '-60 seconds' "$BELL_STATE/win-NEWERSRC"
printf 'bell_epoch=333\nacked=0\nactive_mins=0\n' > "$BELL_STATE/win-1.tmp" && mv "$BELL_STATE/win-1.tmp" "$BELL_STATE/win-1"
TMUX_BELL_SESSION=work bash "$TMPDIR_TEST/bell-age-no-idle"
new_epoch=$(grep 'bell_epoch=' "$BELL_STATE/win-NEWERSRC" 2>/dev/null | cut -d= -f2)
check "newer legacy content moved to nm_id file (epoch=333)" "$([[ "$new_epoch" = "333" ]] && echo 1 || echo 0)"
check "legacy src gone after move" "$([[ ! -f "$BELL_STATE/win-1" ]] && echo 1 || echo 0)"
tmux set-option -wu -t work:1 @nm_id 2>/dev/null
rm -f "$BELL_STATE/win-NEWERSRC" "$BELL_STATE/win-NEWERSRC.lock"

# --- Test 10: legacy lock held by a writer → migration waits, then skips ---
echo ""
echo "=== Test: migration respects legacy win-{idx}.lock ==="
tmux set-option -w -t work:1 @nm_id "HELDSRC" 2>/dev/null
printf 'bell_epoch=444\nacked=0\nactive_mins=0\n' > "$BELL_STATE/win-1.tmp" && mv "$BELL_STATE/win-1.tmp" "$BELL_STATE/win-1"
( flock 7; exec sleep 5 ) 7>"$BELL_STATE/win-1.lock" &
_holder=$!
sleep 0.3
TMUX_BELL_SESSION=work bash "$TMPDIR_TEST/bell-age-no-idle"
check "src untouched while win-1.lock held" "$([[ -f "$BELL_STATE/win-1" ]] && echo 1 || echo 0)"
check "dst not created while win-1.lock held" "$([[ ! -f "$BELL_STATE/win-HELDSRC" ]] && echo 1 || echo 0)"
kill "$_holder" 2>/dev/null; wait "$_holder" 2>/dev/null || true
TMUX_BELL_SESSION=work bash "$TMPDIR_TEST/bell-age-no-idle"
check "next tick migrates after lock released" "$([[ -f "$BELL_STATE/win-HELDSRC" && ! -f "$BELL_STATE/win-1" ]] && echo 1 || echo 0)"
tmux set-option -wu -t work:1 @nm_id 2>/dev/null
rm -f "$BELL_STATE/win-HELDSRC" "$BELL_STATE/win-HELDSRC.lock" "$BELL_STATE/win-1.lock"

# --- Test 11: heat loop locks the canonical key for a legacy file ---
# Writers hold win-{nm_id}.lock while writing a legacy win-{idx} in the gap. With
# that lock held, migration times out and the legacy file survives into the heat
# loop; the loop must contend on the SAME lock (and skip), not win-{idx}.lock.
echo ""
echo "=== Test: heat loop uses canonical lock for legacy file ==="
tmux set-option -w -t work:1 @nm_id "CANON" 2>/dev/null
rm -f "$BELL_STATE/win-CANON" "$BELL_STATE/win-CANON.lock" "$BELL_STATE/win-1.lock"
printf 'bell_epoch=555\nacked=0\nactive_mins=10\n' > "$BELL_STATE/win-1.tmp" && mv "$BELL_STATE/win-1.tmp" "$BELL_STATE/win-1"
( flock 7; exec sleep 8 ) 7>"$BELL_STATE/win-CANON.lock" &
_holder=$!
sleep 0.3
TMUX_BELL_SESSION=work bash "$TMPDIR_TEST/bell-age-no-idle"
_m=$(grep '^active_mins=' "$BELL_STATE/win-1" 2>/dev/null | cut -d= -f2)
check "legacy file not migrated while canonical lock held" "$([[ -f "$BELL_STATE/win-1" && ! -f "$BELL_STATE/win-CANON" ]] && echo 1 || echo 0)"
check "heat loop did not write under win-1.lock (active_mins still 10)" "$([ "$_m" = "10" ] && echo 1 || echo 0)"
kill "$_holder" 2>/dev/null; wait "$_holder" 2>/dev/null || true
tmux set-option -wu -t work:1 @nm_id 2>/dev/null
rm -f "$BELL_STATE/win-CANON" "$BELL_STATE/win-CANON.lock" "$BELL_STATE/win-1" "$BELL_STATE/win-1.lock"

# --- Test: leaked dispatch temps are reaped after 10 min, fresh ones kept ---
echo "=== Test: reaps stale .tmp.* ==="
: > "$BELL_STATE/.tmp.OLD123"; touch -d '20 minutes ago' "$BELL_STATE/.tmp.OLD123"
: > "$BELL_STATE/.tmp.NEW456"
bash "$SCRIPT_DIR/tmux-bell-age"
check "stale .tmp.* reaped" "$([[ ! -e "$BELL_STATE/.tmp.OLD123" ]] && echo 1 || echo 0)"
check "fresh .tmp.* kept (may be mid-write)" "$([[ -e "$BELL_STATE/.tmp.NEW456" ]] && echo 1 || echo 0)"
rm -f "$BELL_STATE/.tmp.NEW456"

# --- Cleanup ---
rm -rf "$STATE_DIR" "$WS_DIR" "$TMPDIR_TEST"
echo ""
echo "=== Results: $PASS passed, $FAIL failed ==="
exit $((FAIL > 0 ? 1 : 0))
