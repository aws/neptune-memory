#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# Live-fire workspace trust (features/v3-workspace-trust.md).
#
# Real kiro-cli V3, real HOME (its real trust store), private tmux server.
# 1. Control: kiro --v3 in a fresh dir with no record must show the trust
#    dialog. If it does not, this kiro does not gate trust: SKIP (exit 0),
#    loudly, because nothing below would be proven.
# 2. The real tmux-window-create --start launches a NEW agent in a fresh run
#    dir: the trust record must be written for exactly that dir, the pane must
#    reach kiro's idle prompt, and the dialog must never appear.
#
# Mutation-checked: with the writer made a no-op, L2's record, idle and
# no-dialog checks fail (real kiro shows the dialog).
#
# Run on a host with an authenticated kiro-cli and NEPTUNE_GRAPH_ID set:
#   bash bin/tmux/test-workspace-trust-live.sh
# Not in run-tests-safe.sh `all` or Fargate: it needs the real HOME (kiro's
# auth and trust store), and Fargate's kiro shows no dialog. The agent entry
# is pre-seeded with a placeholder agent_iri, so nothing is written to the
# graph. Cleans up its dirs, their trust records and its tmux server.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
command -v kiro-cli >/dev/null || { echo "SKIP: kiro-cli not installed"; exit 0; }
command -v tmux >/dev/null || { echo "FAIL: tmux not installed"; exit 1; }

PASS=0 FAIL=0
check() { if [ "$2" = 1 ]; then echo "  ✓ $1"; PASS=$((PASS + 1)); else echo "  ✗ $1"; FAIL=$((FAIL + 1)); fi; }

T=$(mktemp -d)
RUN=$$
# Run dirs under $HOME: an ancestor chain the writer accepts (not /tmp).
CTL="$HOME/.nm-trust-live-ctl-$RUN"
AGT="$HOME/.nm-trust-live-agent-$RUN"
mkdir -p "$CTL" "$AGT"
export TMUX_TMPDIR="$T/tmux"; mkdir -p "$TMUX_TMPDIR"; unset TMUX TMUX_PANE
export TMUX_BELL_SESSION="nmtl$RUN"
export NEPTUNE_MEMORY_WORKSPACE="$T/workspace.json"
SESSION="$TMUX_BELL_SESSION"
LABEL="TrustLive$RUN"

rec_dir() {  # dir -> the writer's record dir (same code path as the writer)
  python3 - "$SCRIPT_DIR/nm-run-state" "$1" <<'EOF'
import importlib.machinery, importlib.util, sys
ld = importlib.machinery.SourceFileLoader("nmrs", sys.argv[1])
m = importlib.util.module_from_spec(importlib.util.spec_from_loader("nmrs", ld)); ld.exec_module(m)
print(m.trust_record_dir(m._realpath_dir(sys.argv[2])))
EOF
}
cleanup() {
  tmux kill-server 2>/dev/null
  for d in "$CTL" "$AGT"; do
    r=$(rec_dir "$d" 2>/dev/null) && [ -n "$r" ] && rm -rf -- "${r:?}"
    rm -rf -- "${d:?}"
  done
  rm -rf -- "${T:?}"
}
trap cleanup EXIT

source "$SCRIPT_DIR/lib-pane-idle.sh"
wait_for() {  # pane seconds predicate-fn -> 0 when predicate holds
  local i
  for ((i = 0; i < $2; i++)); do "$3" "$1" && return 0; sleep 1; done
  return 1
}
at_dialog() { local rc=0; pane_at_trust_dialog "$1" || rc=$?; [ "$rc" -eq 0 ]; }

tmux new-session -d -s "$SESSION" -x 200 -y 50 -c "$T"

echo "=== L1: control — no record, real kiro --v3 shows the dialog ==="
[ ! -e "$(rec_dir "$CTL")" ] || { echo "FAIL: control dir already has a record"; exit 1; }
tmux new-window -d -t "$SESSION:" -n ctl -c "$CTL" "exec env -u KIRO_HOME kiro-cli chat --v3"
if ! wait_for "$SESSION:=ctl" 90 at_dialog; then
  echo "  !!! SKIP: kiro-cli --v3 showed no trust dialog with no record; this kiro"
  echo "  !!! does not gate workspace trust, so nothing here can be verified"
  exit 0
fi
check "L1: dialog shown for a dir with no record" 1
tmux kill-window -t "$SESSION:=ctl" 2>/dev/null

echo "=== L2: tmux-window-create --start: new agent, record written, kiro ready ==="
cat > "$NEPTUNE_MEMORY_WORKSPACE" <<EOF
{"\$schema": "neptune-memory-workspace-v2", "session": "$SESSION",
 "commands": {"kiro": "exec env -u KIRO_HOME kiro-cli chat --v3"},
 "windows": [{"id": "W-$LABEL", "label": "$LABEL", "directory": "$AGT", "command": "kiro",
   "group": "cold", "parked": true, "agent_iri": "actor/AG-00000000"}]}
EOF
out=$("$SCRIPT_DIR/tmux-window-create" --label "$LABEL" --dir "$AGT" --group cold --start 2>&1); rc=$?
check "L2: tmux-window-create --start exits 0 (rc=$rc)" "$((rc == 0))"
[ "$rc" -eq 0 ] || printf '%s\n' "$out" | tail -15 | sed 's/^/    /'
R=$(rec_dir "$AGT")
check "L2: trust record written for exactly realpath(run dir)" \
  "$(grep -qs 'workspaceTrusted: true' "$R/permissions.yaml" && echo 1 || echo 0)"
seen=0 idle=0
for ((i = 0; i < 120; i++)); do
  at_dialog "$SESSION:=$LABEL" && seen=1
  _pane_is_idle "$SESSION:=$LABEL" && { idle=1; break; }
  sleep 1
done
check "L2: kiro reached its idle prompt" "$idle"
check "L2: trust dialog never shown" "$((seen == 0))"
[ "$idle" = 1 ] || tmux capture-pane -p -t "$SESSION:=$LABEL" 2>/dev/null | tail -15 | sed 's/^/    /'

echo "=== Results: $PASS passed, $FAIL failed ==="
exit $((FAIL > 0 ? 1 : 0))
