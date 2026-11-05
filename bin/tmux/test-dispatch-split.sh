#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-dispatch-split.sh — live dispatch and swap-back never destroy a
# user's pane.
#
#   SPL01  dispatch to a split agent window: EBUSY (6), panes untouched,
#          no slot, no bell-state write
#   SPL02  swap-back with a user pane split into the placeholder window
#          (slot info records the placeholder): user pane survives
#   SPL03  same with legacy slot info (no record): placeholder found by its
#          command, user pane survives
#   SPL04  rollback shape: the window break-pane left behind is the user's
#          (no placeholder): swap-back joins the agent, kills nothing
#   SPL05  agent pane gone (crash reap): placeholder killed, user pane kept
#   SPL06  a user pane whose command names the placeholder script, and a
#          recorded id that is stale (server restart): both survive
#   SPL07  a split opened after the first check: EBUSY before break-pane
#
# Runs in an isolated tmux server (run-tests-safe.sh).
# No -e: checks capture exit codes of commands expected to fail.
set -uo pipefail
[ "${_TMUX_TEST_ISOLATED:-}" = "1" ] || { echo "FATAL: must run via run-tests-safe.sh" >&2; exit 1; }

PASS=0 FAIL=0
check() {
  local desc="$1" ok="$2"
  if ((ok)); then echo "  ✓ $desc"; PASS=$((PASS + 1))
  else echo "  ✗ $desc"; FAIL=$((FAIL + 1)); fi
}
need() { "$@" || { echo "FATAL: setup failed: $*" >&2; exit 2; }; }
yes_no() { "$@" && echo 1 || echo 0; }
alive() { [ -n "$(tmux display-message -t "$1" -p '#{pane_id}' 2>/dev/null)" ]; }
in_win() { tmux list-panes -t "${SESSION}:=$2" -F '#{pane_id}' 2>/dev/null | grep -qx -- "$1"; }

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DISPATCH="$SCRIPT_DIR/tmux-dispatch-task"
SWAPBACK="$SCRIPT_DIR/tmux-swap-back"
SESSION="work"
SANDBOX="$(mktemp -d)"
trap 'rm -rf -- "${SANDBOX:?}"' EXIT
export XDG_STATE_HOME="$SANDBOX/state"
# swap-back only accepts a --slot-dir under */neptune-memory/dispatch/*/staging/
export NEPTUNE_STAGING_BASE="$SANDBOX/neptune-memory/dispatch/g-test/staging"
need mkdir -p "$XDG_STATE_HOME/tmux-bell" "$NEPTUNE_STAGING_BASE"
need chmod 700 "$XDG_STATE_HOME/tmux-bell"
BELL_DIR="$XDG_STATE_HOME/tmux-bell"

# Minimal agent: comm kiro-cli-chat (pane-has-agent), idle prompt line.
HARNESS="$SANDBOX/kiro-cli-chat"
cat >"$HARNESS" <<'HARN'
import ctypes, sys
try:
    ctypes.CDLL("libc.so.6").prctl(15, b"kiro-cli-chat", 0, 0, 0)
except Exception:
    pass
print("\u203a  ask a question or describe a task", flush=True)
while True:
    try:
        line = input()
    except (EOFError, KeyboardInterrupt):
        break
    if line.strip():
        print(f"[harness] received: {line[:60]}", flush=True)
        print("\u203a  ask a question or describe a task", flush=True)
HARN

new_agent() {  # $1 label, $2 nm_id -> prints the agent pane id
  need tmux new-window -d -t "$SESSION:" -n "$1" -e "XDG_STATE_HOME=$XDG_STATE_HOME" "exec python3 $HARNESS chat"
  need tmux set-option -w -t "${SESSION}:=$1" @nm_id "$2"
  printf 'bell_epoch=%d\nacked=1\nactive_mins=0\n' "$(( $(date +%s) - 600 ))" > "$BELL_DIR/win-$2"
  sleep 0.5
  tmux display-message -t "${SESSION}:=$1" -p '#{pane_id}'
}
slot_of() { sed -n 's/^STAGING_SLOT=//p' "$1" | tail -1; }
stg_of() { sed -n 's/^STAGING_SESSION=//p' "$1" | tail -1; }
user_split() {  # $1 target window -> prints the user's new pane id
  tmux split-window -d -P -F '#{pane_id}' -t "${SESSION}:=$1" "exec sleep 600"
}

echo "=== SPL01: dispatch to a split agent window is EBUSY and touches nothing ==="
A1=$(new_agent spl-a1 W901)
U1=$(user_split spl-a1)
before=$(cat "$BELL_DIR/win-W901")
"$DISPATCH" --label spl-a1 --task T-00008004 --session "$SESSION" >"$SANDBOX/d1.log" 2>&1; rc=$?
check "split window: dispatch exits 6 (rc=$rc: $(tail -1 "$SANDBOX/d1.log"))" "$( [ "$rc" -eq 6 ] && grep -q 'has a split open' "$SANDBOX/d1.log" && echo 1 || echo 0)"
check "agent pane still in its window" "$(yes_no in_win "$A1" spl-a1)"
check "user pane still in its window" "$(yes_no in_win "$U1" spl-a1)"
check "no staging slot taken" "$([ -z "$(ls -A "$NEPTUNE_STAGING_BASE")" ] && echo 1 || echo 0)"
check "bell state unchanged (no origin written)" "$([ "$(cat "$BELL_DIR/win-W901")" = "$before" ] && echo 1 || echo 0)"
tmux kill-window -t "${SESSION}:=spl-a1" 2>/dev/null

dispatch_ok() {  # $1 label $2 task $3 log
  "$DISPATCH" --label "$1" --task "$2" --session "$SESSION" >"$3" 2>&1
}
placeholder_of() {  # $1 label -> placeholder pane id (the window's only pane)
  tmux list-panes -t "${SESSION}:=$1" -F '#{pane_id}' 2>/dev/null | head -1
}

echo "=== SPL02: swap-back spares a user pane split into the placeholder ==="
A2=$(new_agent spl-a2 W902)
dispatch_ok spl-a2 T-00008005 "$SANDBOX/d2.log"; rc=$?
check "dispatch accepted (rc=$rc: $(tail -1 "$SANDBOX/d2.log"))" "$((rc == 0))"
S2=$(slot_of "$SANDBOX/d2.log")
P2=$(placeholder_of spl-a2)
check "slot info records the placeholder pane ($P2)" "$(grep -qx "PLACEHOLDER_PANE_ID=$P2" "$NEPTUNE_STAGING_BASE/slot-$S2/info" 2>/dev/null && echo 1 || echo 0)"
U2=$(user_split spl-a2)
"$SWAPBACK" --pane-id "$A2" --label spl-a2 --session "$SESSION" --staging-session "$(stg_of "$SANDBOX/d2.log")" \
  --slot "$S2" --slot-dir "$NEPTUNE_STAGING_BASE/slot-$S2" >"$SANDBOX/s2.log" 2>&1; rc=$?
check "swap-back exits 0 (rc=$rc: $(tail -1 "$SANDBOX/s2.log"))" "$((rc == 0))"
check "agent back in work:=spl-a2" "$(yes_no in_win "$A2" spl-a2)"
check "user pane survived, still in the window" "$(yes_no in_win "$U2" spl-a2)"
check "placeholder pane killed" "$(alive "$P2" && echo 0 || echo 1)"
tmux kill-window -t "${SESSION}:=spl-a2" 2>/dev/null

echo "=== SPL03: legacy slot info (no record): placeholder found by command ==="
A3=$(new_agent spl-a3 W903)
dispatch_ok spl-a3 T-00008006 "$SANDBOX/d3.log"; rc=$?
check "dispatch accepted (rc=$rc)" "$((rc == 0))"
S3=$(slot_of "$SANDBOX/d3.log")
P3=$(placeholder_of spl-a3)
sed -i '/^PLACEHOLDER_PANE_ID=/d' "$NEPTUNE_STAGING_BASE/slot-$S3/info"
U3=$(user_split spl-a3)
"$SWAPBACK" --pane-id "$A3" --label spl-a3 --session "$SESSION" --staging-session "$(stg_of "$SANDBOX/d3.log")" \
  --slot "$S3" --slot-dir "$NEPTUNE_STAGING_BASE/slot-$S3" >"$SANDBOX/s3.log" 2>&1; rc=$?
check "swap-back exits 0 (rc=$rc)" "$((rc == 0))"
check "user pane survived" "$(yes_no in_win "$U3" spl-a3)"
check "placeholder pane killed" "$(alive "$P3" && echo 0 || echo 1)"
tmux kill-window -t "${SESSION}:=spl-a3" 2>/dev/null

echo "=== SPL04: rollback shape: the left-behind window is the user's ==="
A4=$(new_agent spl-a4 W904)
U4=$(user_split spl-a4)
need tmux new-session -d -s "${SESSION}-staging-9"
need tmux break-pane -d -s "$A4" -t "${SESSION}-staging-9:"   # what dispatch's break-pane does
"$SWAPBACK" --pane-id "$A4" --label spl-a4 --session "$SESSION" --staging-session "${SESSION}-staging-9" >"$SANDBOX/s4.log" 2>&1; rc=$?
check "swap-back exits 0 (rc=$rc: $(tail -1 "$SANDBOX/s4.log"))" "$((rc == 0))"
check "agent returned into work:=spl-a4" "$(yes_no in_win "$A4" spl-a4)"
check "user pane survived" "$(yes_no in_win "$U4" spl-a4)"
tmux kill-window -t "${SESSION}:=spl-a4" 2>/dev/null
tmux kill-session -t "${SESSION}-staging-9" 2>/dev/null

for i in $(seq 0 9); do tmux kill-session -t "${SESSION}-staging-$i" 2>/dev/null || true; done

echo "=== SPL05: agent pane gone (crash reap): placeholder killed, user pane kept ==="
A5=$(new_agent spl-a5 W905)
dispatch_ok spl-a5 T-00008007 "$SANDBOX/d5.log"; rc=$?
check "dispatch accepted (rc=$rc)" "$((rc == 0))"
S5=$(slot_of "$SANDBOX/d5.log"); P5=$(placeholder_of spl-a5)
U5=$(user_split spl-a5)
tmux kill-pane -t "$A5"
"$SWAPBACK" --pane-id "$A5" --label spl-a5 --session "$SESSION" --staging-session "$(stg_of "$SANDBOX/d5.log")" \
  --slot "$S5" --slot-dir "$NEPTUNE_STAGING_BASE/slot-$S5" >"$SANDBOX/s5.log" 2>&1; rc=$?
check "swap-back reports pane gone (rc=$rc)" "$((rc == 1))"
check "placeholder pane killed" "$(alive "$P5" && echo 0 || echo 1)"
check "user pane survived" "$(yes_no alive "$U5")"
tmux kill-window -t "${SESSION}:=spl-a5" 2>/dev/null

echo "=== SPL06: a user pane naming the placeholder script, and a stale recorded id ==="
A6=$(new_agent spl-a6 W906)
dispatch_ok spl-a6 T-00008008 "$SANDBOX/d6.log"; rc=$?
check "dispatch accepted (rc=$rc)" "$((rc == 0))"
S6=$(slot_of "$SANDBOX/d6.log"); P6=$(placeholder_of spl-a6)
U6=$(tmux split-window -d -P -F '#{pane_id}' -t "${SESSION}:=spl-a6" "sleep 600; : $SCRIPT_DIR/tmux-dispatch-placeholder --agent-pane")
U6b=$(user_split spl-a6)
# As after a tmux server restart: the recorded id now names a user pane.
# (Legacy shape for U6: no record, so only the command decides.)
sed -i "s/^PLACEHOLDER_PANE_ID=.*/PLACEHOLDER_PANE_ID=$U6b/" "$NEPTUNE_STAGING_BASE/slot-$S6/info"
"$SWAPBACK" --pane-id "$A6" --label spl-a6 --session "$SESSION" --staging-session "$(stg_of "$SANDBOX/d6.log")" \
  --slot "$S6" --slot-dir "$NEPTUNE_STAGING_BASE/slot-$S6" >"$SANDBOX/s6.log" 2>&1; rc=$?
check "swap-back exits 0 (rc=$rc)" "$((rc == 0))"
check "user pane whose command names the script survived" "$(yes_no alive "$U6")"
check "user pane named by a stale recorded id survived" "$(yes_no alive "$U6b")"
check "agent back in work:=spl-a6" "$(yes_no in_win "$A6" spl-a6)"
tmux kill-window -t "${SESSION}:=spl-a6" 2>/dev/null
tmux kill-pane -t "$P6" 2>/dev/null   # not ours (stale record): left, by design

echo "=== SPL06b: legacy slot info, a user pane naming the placeholder script ==="
A8=$(new_agent spl-a8 W908)
dispatch_ok spl-a8 T-0000800a "$SANDBOX/d8.log"; rc=$?
check "dispatch accepted (rc=$rc)" "$((rc == 0))"
S8=$(slot_of "$SANDBOX/d8.log"); P8=$(placeholder_of spl-a8)
sed -i '/^PLACEHOLDER_PANE_ID=/d' "$NEPTUNE_STAGING_BASE/slot-$S8/info"
U8=$(tmux split-window -d -P -F '#{pane_id}' -t "${SESSION}:=spl-a8" "sleep 600; : $SCRIPT_DIR/tmux-dispatch-placeholder --agent-pane")
"$SWAPBACK" --pane-id "$A8" --label spl-a8 --session "$SESSION" --staging-session "$(stg_of "$SANDBOX/d8.log")" \
  --slot "$S8" --slot-dir "$NEPTUNE_STAGING_BASE/slot-$S8" >"$SANDBOX/s8.log" 2>&1; rc=$?
check "swap-back exits 0 (rc=$rc)" "$((rc == 0))"
check "user pane naming the script survived" "$(yes_no alive "$U8")"
check "real placeholder killed" "$(alive "$P8" && echo 0 || echo 1)"
tmux kill-window -t "${SESSION}:=spl-a8" 2>/dev/null

echo "=== SPL07: a split opened after the first check is refused before break-pane ==="
A7=$(new_agent spl-a7 W907)
# tmux shim: after the first #{window_panes} read (the first check) opens a
# user split, as a human would while the bell gate and slot acquire run.
REAL_TMUX=$(command -v tmux); need mkdir -p "$SANDBOX/shim"
cat > "$SANDBOX/shim/tmux" <<SHIM
#!/bin/bash
out=\$("$REAL_TMUX" "\$@"); rc=\$?
[ -n "\$out" ] && printf '%s\n' "\$out"
case "\$*" in *window_panes*)
  if [ ! -e "$SANDBOX/shim/split-done" ]; then
    : > "$SANDBOX/shim/split-done"
    "$REAL_TMUX" split-window -d -t "${SESSION}:=spl-a7" "exec sleep 600" >/dev/null 2>&1
  fi ;;
esac
exit \$rc
SHIM
chmod +x "$SANDBOX/shim/tmux"
PATH="$SANDBOX/shim:$PATH" "$DISPATCH" --label spl-a7 --task T-00008009 --session "$SESSION" >"$SANDBOX/d7.log" 2>&1; rc=$?
check "late split: dispatch exits 6 (rc=$rc: $(tail -1 "$SANDBOX/d7.log"))" "$( [ "$rc" -eq 6 ] && grep -q 'has a split open' "$SANDBOX/d7.log" && echo 1 || echo 0)"
check "late split: agent never left its window" "$(yes_no in_win "$A7" spl-a7)"
check "late split: both panes still there" "$([ "$(tmux display-message -t "${SESSION}:=spl-a7" -p '#{window_panes}')" = 2 ] && echo 1 || echo 0)"
check "late split: slot released" "$([ -z "$(ls -A "$NEPTUNE_STAGING_BASE")" ] && echo 1 || echo 0)"
tmux kill-window -t "${SESSION}:=spl-a7" 2>/dev/null

for i in $(seq 0 9); do tmux kill-session -t "${SESSION}-staging-$i" 2>/dev/null || true; done
echo "=== Results: $PASS passed, $FAIL failed ==="
[ "$FAIL" -eq 0 ]
