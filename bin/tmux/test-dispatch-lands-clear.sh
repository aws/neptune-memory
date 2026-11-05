#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-dispatch-lands-clear.sh — a live dispatch must not leave the window
# belled (unacked) when the task came from another agent, or the next
# dispatch to the same agent is refused with EBUSY (rc=6).
#
# Sequence (what really happens on a live named-worker Submit):
#   1. agent window idle, bell state acked=1 (human has read its output)
#   2. tmux-dispatch-task breaks the pane out to staging, placeholder =LABEL
#   3. the agent finishes the task: hooks/stop _ring_bell(pane) runs
#   4. tmux-swap-back joins the pane back into =LABEL
#   5. a second tmux-dispatch-task to the same agent
#   6. the dispatched turn's stop hook fires AFTER swap-back (live_dispatch
#      swaps back once the task is terminal), then a third dispatch
#   7. a prompt that is not human (send-keys) keeps origin=dispatch; F12
#      restores origin=human and normal bells
# Must run via run-tests-safe.sh (isolated tmux server).
# -e omitted: checks capture exit codes of commands expected to fail.
# Setup steps that must not fail go through need(), so a broken setup
# aborts instead of producing misleading PASS/FAIL lines.
set -uo pipefail
[ "${_TMUX_TEST_ISOLATED:-}" = "1" ] || { echo "FATAL: must run via run-tests-safe.sh" >&2; exit 1; }
# shellcheck source=test-graph-guard.sh
source "$(cd "$(dirname "$0")" && pwd)/test-graph-guard.sh"
nm_refuse_hosted_graph

PASS=0 FAIL=0
check() {
  local desc="$1" ok="$2"
  if ((ok)); then echo "  ✓ $desc"; PASS=$((PASS + 1))
  else echo "  ✗ $desc"; FAIL=$((FAIL + 1)); fi
}

need() { "$@" || { echo "FATAL: setup failed: $*" >&2; exit 2; }; }

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
DISPATCH="$SCRIPT_DIR/tmux-dispatch-task"
SWAPBACK="$SCRIPT_DIR/tmux-swap-back"
SESSION="work"
SANDBOX="$(mktemp -d)"
trap 'rm -rf -- "${SANDBOX:?}"' EXIT
export XDG_STATE_HOME="$SANDBOX/state"
export NEPTUNE_STAGING_BASE="$SANDBOX/staging"
export NEPTUNE_MEMORY_BELL="$SCRIPT_DIR/tmux-bell"
need mkdir -p "$XDG_STATE_HOME/tmux-bell" "$NEPTUNE_STAGING_BASE"
need chmod 700 "$XDG_STATE_HOME/tmux-bell"
BELL_DIR="$XDG_STATE_HOME/tmux-bell"

ring_like_stop_hook() {  # $1 = agent pane id: exactly hooks/stop _ring_bell(pane)
  python3 - "$REPO_ROOT" "$1" <<'PY'
import importlib.machinery, importlib.util, sys
sys.path.insert(0, sys.argv[1])
loader = importlib.machinery.SourceFileLoader("nm_stop_hook", sys.argv[1] + "/hooks/stop")
spec = importlib.util.spec_from_loader("nm_stop_hook", loader)
mod = importlib.util.module_from_spec(spec)
loader.exec_module(mod)
mod._ring_bell(sys.argv[2])
PY
}

acked_of() {  # $1 = state key -> acked value, or "none"
  local f="$BELL_DIR/win-$1"
  [ -f "$f" ] && { grep '^acked=' "$f" | cut -d= -f2; } || echo none
}

AGENT="dlc-agent"
NMID="W977"
tmux kill-session -t "${SESSION}-staging-0" 2>/dev/null || true
# Agent harness: a real process tree for the prompt hook's pane-ownership
# check (owned_pane: pane process is an agent session, comm kiro-cli-chat,
# subcommand chat). On the input line RUNHOOK it runs hooks/userPromptSubmit
# as its child, exactly where kiro-cli runs it.
HARNESS="$SANDBOX/kiro-cli-chat"
cat >"$HARNESS" <<'HARN'
import ctypes, json, subprocess, sys
try:
    ctypes.CDLL("libc.so.6").prctl(15, b"kiro-cli-chat", 0, 0, 0)
except Exception:
    pass
repo = sys.argv[2]
print("\u203a  ask a question or describe a task", flush=True)
while True:
    try:
        line = input()
    except (EOFError, KeyboardInterrupt):
        break
    if line.strip() == "RUNHOOK":
        r = subprocess.run([sys.executable, repo + "/hooks/userPromptSubmit"],
                           input=json.dumps({"prompt": "hi", "cwd": sys.argv[3]}),
                           text=True, capture_output=True, cwd=repo)
        print(f"[harness] hook rc={r.returncode}", flush=True)
        open(sys.argv[3] + "/hook.err", "a").write(r.stderr + r.stdout)
    elif line.strip():
        print(f"[harness] received: {line[:80]}", flush=True)
HARN
need mkdir -p "$SANDBOX/cwd" "$SANDBOX/home"
need tmux new-window -t "$SESSION" -n "$AGENT" -e "XDG_STATE_HOME=$XDG_STATE_HOME" -e "HOME=$SANDBOX/home" \
  -e "NEPTUNE_TMUX_SESSION=$SESSION" -e "NEPTUNE_MEMORY_BELL=$NEPTUNE_MEMORY_BELL" \
  "exec python3 $HARNESS chat $REPO_ROOT $SANDBOX/cwd"
need tmux set-option -w -t "${SESSION}:=${AGENT}" @nm_id "$NMID"
sleep 0.3
sleep 0.3
printf 'bell_epoch=%d\nacked=1\nactive_mins=0\n' "$(( $(date +%s) - 600 ))" > "$BELL_DIR/win-$NMID" || { echo "FATAL: cannot seed bell state" >&2; exit 2; }

echo "=== DLC01: live dispatch from another agent lands clear ==="
PANE=$(tmux display-message -t "${SESSION}:=${AGENT}" -p '#{pane_id}')
[[ "$PANE" =~ ^%[0-9]+$ ]] || { echo "FATAL: agent pane not found" >&2; exit 2; }
"$DISPATCH" --label "$AGENT" --task "T-00008015" --session "$SESSION" >"$SANDBOX/d1.log" 2>&1
rc1=$?
check "first dispatch exits 0 (rc=$rc1)" "$((rc1 == 0))"
STG_SESSION=$(tmux display-message -t "$PANE" -p '#{session_name}' 2>/dev/null)
STG_NAME=$(tmux display-message -t "$PANE" -p '#{window_name}' 2>/dev/null)
echo "  (agent pane $PANE in $STG_SESSION, staging window name '$STG_NAME')"

ring_like_stop_hook "$PANE"
echo "  (after stop-hook bell: state files: $(ls "$BELL_DIR" | tr '\n' ' '))"

"$SWAPBACK" --pane-id "$PANE" --label "$AGENT" --session "$SESSION" \
  --staging-session "$STG_SESSION" --slot 0 >"$SANDBOX/sb.log" 2>&1
rcs=$?
check "swap-back exits 0 (rc=$rcs: $(tail -1 "$SANDBOX/sb.log"))" "$((rcs == 0))"
LANDED_NMID=$(tmux show-option -wqv -t "${SESSION}:=${AGENT}" @nm_id 2>/dev/null)
LANDED_IDX=$(tmux display-message -t "${SESSION}:=${AGENT}" -p '#{window_index}' 2>/dev/null)
echo "  (landed window idx=$LANDED_IDX @nm_id='$LANDED_NMID'; acked[nm]=$(acked_of "$NMID") acked[idx]=$(acked_of "$LANDED_IDX"))"
KEY="${LANDED_NMID:-$LANDED_IDX}"
a=$(acked_of "$KEY")
check "landed window acked=1 (acked[$KEY]=$a)" "$([ "$a" = 1 ] && echo 1 || echo 0)"

tmux send-keys -t "$PANE" "printf '\\u203a ask a question or describe a task '" Enter
sleep 0.3
"$DISPATCH" --label "$AGENT" --task "T-00008016" --session "$SESSION" >"$SANDBOX/d2.log" 2>&1
rc2=$?
check "second dispatch accepted, not EBUSY (rc=$rc2: $(tail -1 "$SANDBOX/d2.log"))" "$((rc2 == 0))"

echo "=== DLC03: the landed window keeps @nm_id ==="
check "landed @nm_id is $NMID (got '$LANDED_NMID')" "$([ "$LANDED_NMID" = "$NMID" ] && echo 1 || echo 0)"
check "no index-keyed bell state created (win-$LANDED_IDX absent)" "$([ ! -e "$BELL_DIR/win-$LANDED_IDX" ] && echo 1 || echo 0)"

swap_back_from_log() {  # $1 = dispatch log: swap back using its slot/session
  local slot stg
  slot=$(sed -n 's/^STAGING_SLOT=//p' "$1" | tail -1)
  stg=$(sed -n 's/^STAGING_SESSION=//p' "$1" | tail -1)
  "$SWAPBACK" --pane-id "$PANE" --label "$AGENT" --session "$SESSION" \
    --staging-session "$stg" --slot "$slot" >"$SANDBOX/sb2.log" 2>&1
}
origin_of() { grep '^origin=' "$BELL_DIR/win-$1" 2>/dev/null | cut -d= -f2; }

echo "=== DLC04: late stop hook (after swap-back) does not bell ==="
check "dispatch marked the turn origin=dispatch (got '$(origin_of "$NMID")')" "$([ "$(origin_of "$NMID")" = dispatch ] && echo 1 || echo 0)"
if [ "$rc2" -eq 0 ]; then
  swap_back_from_log "$SANDBOX/d2.log"; rcb=$?
  check "second swap-back exits 0 (rc=$rcb: $(tail -1 "$SANDBOX/sb2.log"))" "$((rcb == 0))"
fi
check "no @dispatch after landing" "$([ -z "$(tmux show-option -wqv -t "${SESSION}:=${AGENT}" @dispatch 2>/dev/null)" ] && echo 1 || echo 0)"
ring_like_stop_hook "$PANE"   # the dispatched turn's stop hook, late
a=$(acked_of "$NMID")
check "late stop-hook bell leaves acked=1 (got $a)" "$([ "$a" = 1 ] && echo 1 || echo 0)"
tmux send-keys -t "$PANE" "printf '\\u203a ask a question or describe a task '" Enter
sleep 0.3
"$DISPATCH" --label "$AGENT" --task "T-00008017" --session "$SESSION" >"$SANDBOX/d3.log" 2>&1
rc3=$?
check "dispatch after a late stop hook accepted, not EBUSY (rc=$rc3: $(tail -1 "$SANDBOX/d3.log"))" "$((rc3 == 0))"
[ "$rc3" -eq 0 ] && swap_back_from_log "$SANDBOX/d3.log"

run_prompt_hook() {  # prompt submitted by send-keys: no client input (not human)
  local n0 n1
  n0=$(tmux capture-pane -p -t "$PANE" -S -200 | grep -c 'hook rc=')
  tmux send-keys -t "$PANE" "RUNHOOK" Enter
  for _ in $(seq 1 50); do
    n1=$(tmux capture-pane -p -t "$PANE" -S -200 | grep -c 'hook rc=')
    [ "$n1" -gt "$n0" ] && return 0; sleep 0.1
  done
  echo "FATAL: prompt hook did not run" >&2; exit 2
}

echo "=== DLC05: a prompt without focused client input keeps origin=dispatch ==="
# No client is attached to the isolated server and send-keys never updates
# client_activity, so the hook's human check fails, as for Slack !!label.
run_prompt_hook
check "non-human prompt kept acked=1 (got $(acked_of "$NMID"))" "$([ "$(acked_of "$NMID")" = 1 ] && echo 1 || echo 0)"
check "non-human prompt kept origin=dispatch (got '$(origin_of "$NMID")')" "$([ "$(origin_of "$NMID")" = dispatch ] && echo 1 || echo 0)"
st=$(tmux show-option -wqv -t "${SESSION}:=${AGENT}" @agent_state 2>/dev/null)
check "non-human prompt still sets the busy marker @agent_state=human-active (got '$st')" "$([ "$st" = human-active ] && echo 1 || echo 0)"
tmux send-keys -t "$PANE" "printf '\\u203a ask a question or describe a task '" Enter; sleep 0.3
"$DISPATCH" --label "$AGENT" --task "T-00008018" --session "$SESSION" >"$SANDBOX/d4.log" 2>&1
rc4=$?
check "dispatch during that turn is EBUSY (rc=$rc4)" "$((rc4 == 6))"
ring_like_stop_hook "$PANE"   # the Slack-style turn ends
tmux set-option -w -u -t "${SESSION}:=${AGENT}" @agent_state 2>/dev/null  # stop hook clears it (hooks/stop)
check "its stop hook does not bell a dispatched window (acked=$(acked_of "$NMID"))" "$([ "$(acked_of "$NMID")" = 1 ] && echo 1 || echo 0)"

echo "=== DLC06: after F12 (human action) prompts and bells behave as before ==="
IDX=$(tmux display-message -t "${SESSION}:=${AGENT}" -p '#{window_index}')
"$SCRIPT_DIR/tmux-bell-toggle" "$IDX" >/dev/null 2>&1   # un-ack: human
"$SCRIPT_DIR/tmux-bell-toggle" "$IDX" >/dev/null 2>&1   # ack
check "F12 cleared origin (got '$(origin_of "$NMID")')" "$( { [ -z "$(origin_of "$NMID")" ] || [ "$(origin_of "$NMID")" = human ]; } && echo 1 || echo 0)"
check "F12 left acked=1 (got $(acked_of "$NMID"))" "$([ "$(acked_of "$NMID")" = 1 ] && echo 1 || echo 0)"
run_prompt_hook   # control: with origin=human the hook resets acked as before
check "prompt on a human window resets acked=0 (got $(acked_of "$NMID"))" "$([ "$(acked_of "$NMID")" = 0 ] && echo 1 || echo 0)"
"$SCRIPT_DIR/tmux-bell-toggle" "$IDX" >/dev/null 2>&1   # ack again
ring_like_stop_hook "$PANE"
tmux set-option -w -u -t "${SESSION}:=${AGENT}" @agent_state 2>/dev/null  # stop hook clears it (hooks/stop)
a=$(acked_of "$NMID")
check "human-turn stop-hook bell leaves acked=0 (got $a)" "$([ "$a" = 0 ] && echo 1 || echo 0)"

echo "=== DLC07: a dispatch that fails after the bell gate drops origin=dispatch ==="
"$SCRIPT_DIR/tmux-bell-toggle" "$IDX" >/dev/null 2>&1   # ack so the gate passes
# Every slot path taken by a regular file: the slot mkdir fails, even as root
# (Fargate runs tests as root, which ignores directory permissions).
need mkdir -p "$SANDBOX/ro-staging"
for i in $(seq 0 63); do : > "$SANDBOX/ro-staging/slot-$i"; done
NEPTUNE_STAGING_POOL_SIZE=4 NEPTUNE_STAGING_BASE="$SANDBOX/ro-staging" "$DISPATCH" --label "$AGENT" --task "T-0000801a" --session "$SESSION" >"$SANDBOX/d5.log" 2>&1
rc5=$?
check "dispatch fails at the staging slot, after the bell gate (rc=$rc5: $(tail -1 "$SANDBOX/d5.log"))" "$( [ "$rc5" -ne 0 ] && grep -q 'staging slots busy' "$SANDBOX/d5.log" && echo 1 || echo 0)"
check "failed dispatch left no origin=dispatch (got '$(origin_of "$NMID")')" "$([ "$(origin_of "$NMID")" != dispatch ] && echo 1 || echo 0)"
check "failed dispatch kept acked=1 (got $(acked_of "$NMID"))" "$([ "$(acked_of "$NMID")" = 1 ] && echo 1 || echo 0)"

cp "$BELL_DIR/win-$NMID" "$SANDBOX/win.saved"; rm -f "$BELL_DIR/win-$NMID"
NEPTUNE_STAGING_POOL_SIZE=4 NEPTUNE_STAGING_BASE="$SANDBOX/ro-staging" "$DISPATCH" --label "$AGENT" --task "T-0000801b" --session "$SESSION" >"$SANDBOX/d6.log" 2>&1
rc6=$?; check "failed dispatch on a window with no bell history fails at staging (rc=$rc6)" "$( [ "$rc6" -ne 0 ] && grep -q 'staging slots busy' "$SANDBOX/d6.log" && echo 1 || echo 0)"
check "... and leaves no state file (gate-created stub removed)" "$([ ! -e "$BELL_DIR/win-$NMID" ] && echo 1 || echo 0)"
cp "$SANDBOX/win.saved" "$BELL_DIR/win-$NMID"
check "gate and rollback left no temp files in the state dir" "$([ -z "$(ls -A "$BELL_DIR" | grep '^\.tmp\.')" ] && echo 1 || echo 0)"

# The gate's state write fails (mktemp in the state dir fails): EBUSY, nothing written.
need mkdir -p "$SANDBOX/mkt-stub"
printf '#!/bin/bash\ncase "$*" in *tmux-bell/.tmp.*) exit 1 ;; esac\nexec %s "$@"\n' "$(command -v mktemp)" > "$SANDBOX/mkt-stub/mktemp"
chmod +x "$SANDBOX/mkt-stub/mktemp"
cp "$BELL_DIR/win-$NMID" "$SANDBOX/win.before"
PATH="$SANDBOX/mkt-stub:$PATH" "$DISPATCH" --label "$AGENT" --task "T-0000801c" --session "$SESSION" >"$SANDBOX/d7.log" 2>&1; rc7=$?
check "state write failure: dispatch EBUSY (rc=$rc7: $(tail -1 "$SANDBOX/d7.log"))" "$((rc7 == 6))"
check "state write failure: bell state unchanged" "$(cmp -s "$SANDBOX/win.before" "$BELL_DIR/win-$NMID" && echo 1 || echo 0)"

echo "=== DLC08: a bell still owed to the human refuses the dispatch ==="
date +%s > "$BELL_DIR/pending-$IDX"
"$DISPATCH" --label "$AGENT" --task "T-00008012" --session "$SESSION" >"$SANDBOX/d8.log" 2>&1; rc8=$?
check "pending bell: dispatch EBUSY (rc=$rc8: $(tail -1 "$SANDBOX/d8.log"))" "$( [ "$rc8" -eq 6 ] && grep -q 'not yet delivered' "$SANDBOX/d8.log" && echo 1 || echo 0)"
rm -f "$BELL_DIR/pending-$IDX"
echo "$(( $(date +%s) + 5 ))" > "$BELL_DIR/turn-$NMID"   # open human turn, no bell since
"$DISPATCH" --label "$AGENT" --task "T-00008013" --session "$SESSION" >"$SANDBOX/d9.log" 2>&1; rc9=$?
check "open human turn: dispatch EBUSY (rc=$rc9: $(tail -1 "$SANDBOX/d9.log"))" "$( [ "$rc9" -eq 6 ] && grep -q 'not yet delivered' "$SANDBOX/d9.log" && echo 1 || echo 0)"
check "refused dispatch wrote no origin (got '$(origin_of "$NMID")')" "$([ "$(origin_of "$NMID")" != dispatch ] && echo 1 || echo 0)"
rm -f "$BELL_DIR/turn-$NMID" "$BELL_DIR/turn-idle-$NMID"

echo "=== DLC09: a prompt typed in an attached client is human and clears origin ==="
tmux send-keys -t "$PANE" "printf '\\u203a ask a question or describe a task '" Enter; sleep 0.3
"$DISPATCH" --label "$AGENT" --task "T-00008014" --session "$SESSION" >"$SANDBOX/d10.log" 2>&1; rc10=$?
check "dispatch accepted (rc=$rc10: $(tail -1 "$SANDBOX/d10.log"))" "$((rc10 == 0))"
[ "$rc10" -eq 0 ] && swap_back_from_log "$SANDBOX/d10.log"
check "landed with origin=dispatch (got '$(origin_of "$NMID")')" "$([ "$(origin_of "$NMID")" = dispatch ] && echo 1 || echo 0)"
# A real client: script(1) gives tmux attach a pty; bytes written to its
# stdin are client input, which is what updates #{client_activity}.
CL_IN="$SANDBOX/client.in"; mkfifo "$CL_IN"
( exec 3<>"$CL_IN"; TERM=xterm script -qfec "tmux attach -t '=$SESSION'" /dev/null <&3 >/dev/null 2>&1 ) &
CL_PID=$!
for _ in $(seq 1 50); do [ -n "$(tmux list-clients -F '#{client_tty}' 2>/dev/null)" ] && break; sleep 0.1; done
tmux select-window -t "${SESSION}:=${AGENT}"
n0=$(tmux capture-pane -p -t "$PANE" -S -200 | grep -c 'hook rc=')
printf 'RUNHOOK\r' > "$CL_IN"
for _ in $(seq 1 50); do
  [ "$(tmux capture-pane -p -t "$PANE" -S -200 | grep -c 'hook rc=')" -gt "$n0" ] && break; sleep 0.1
done
check "client attached and the prompt reached the agent" "$( [ "$(tmux capture-pane -p -t "$PANE" -S -200 | grep -c 'hook rc=')" -gt "$n0" ] && echo 1 || echo 0)"
check "human prompt cleared origin (got '$(origin_of "$NMID")')" "$([ "$(origin_of "$NMID")" != dispatch ] && echo 1 || echo 0)"
check "human prompt reset acked=0 (got $(acked_of "$NMID"))" "$([ "$(acked_of "$NMID")" = 0 ] && echo 1 || echo 0)"
tmux detach-client -a 2>/dev/null; tmux list-clients -F '#{client_tty}' 2>/dev/null | while read -r t; do tmux detach-client -t "$t" 2>/dev/null; done
kill "$CL_PID" 2>/dev/null; wait "$CL_PID" 2>/dev/null

[ "$FAIL" -eq 0 ] || grep -v "^{\"_aws" "$SANDBOX/cwd/hook.err" 2>/dev/null | tail -20; tmux kill-window -t "${SESSION}:=${AGENT}" 2>/dev/null || true
for i in 0 1 2 3; do tmux kill-session -t "${SESSION}-staging-$i" 2>/dev/null || true; done
echo "=== Results: $PASS passed, $FAIL failed ==="
[ "$FAIL" -eq 0 ]
