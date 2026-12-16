#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-pane-idle.sh — lib-pane-idle.sh: when is an agent pane idle?
# Fixtures are the screen shapes recorded live on kiro-cli 2.27.1–2.31.0 TUIs
# (bellfire live-fire). Pure text tests: no tmux needed.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib-pane-idle.sh
source "$SCRIPT_DIR/lib-pane-idle.sh"

PASS=0 FAIL=0
check() {
  local desc="$1" ok="$2"
  if [ "$ok" = "1" ]; then echo "  ✓ $desc"; PASS=$((PASS + 1))
  else echo "  ✗ $desc"; FAIL=$((FAIL + 1)); fi
}
idle()     { _pane_text_is_idle "$1" && echo 1 || echo 0; }
not_idle() { _pane_text_is_idle "$1" && echo 0 || echo 1; }

STATUS=' Trust All Tools active, confirmations are off · /quit to exit
──────────────────────────────────────────────────────────────────────
NeptuneMemory · claude-opus-5.5 · low · ◑ 33% · SSO: 16h 46m'

echo "=== Test: idle TUI prompt ==="
check "placeholder on the input line is idle" "$(idle "• Done.
$STATUS
›  ask a question or describe a task ↵

                                                       /sessions to resume")"

echo ""
echo "=== Test: working TUI ==="
check "'Kiro is working' input line is not idle" "$(not_idle "• Shell sleep 150
$STATUS
›  Kiro is working · 2m 3s · Type to steer · Ctrl+S to queue")"

echo ""
echo "=== Test: working pane whose OUTPUT contains the idle text (S12) ==="
check "polling command grepping for the placeholder is not idle" "$(not_idle "• Shell for i in \$(seq 1 50); do echo \"\$st\" | grep -q 'ask a question' && break; sleep 60; done
    ╰ output: tooltrap: ask a question or describe a task
$STATUS
›  Kiro is working · 44s · Type to steer · Ctrl+S to queue")"
check "placeholder text far above the bottom is ignored" "$(not_idle "›  ask a question or describe a task ↵
line 1
line 2
line 3
line 4
line 5
line 6
line 7
$STATUS
›  Kiro is working · 1s · Type to steer · Ctrl+S to queue")"

# Captures use -J, so a wrapped input line arrives joined; unjoined it is not idle.
check "placeholder wrapped by a narrow pane (-J joined) is idle" "$(idle "$STATUS
›  ask a question or describe a task ↵")"
check "unjoined wrapped placeholder is not idle (needs -J)" "$(not_idle "$STATUS
›  ask a
question or describe a task ↵")"
check "echoed idle prompt above a y/n approval is not idle" "$(not_idle "• Shell tmux capture-pane -p
›  ask a question or describe a task ↵
Allow this action? [y/n]")"
check "echoed idle prompt above tool output is not idle" "$(not_idle "$STATUS
›  ask a question or describe a task ↵
still working output")"
check "echoed idle prompt above '/tmp is full' is not idle" "$(not_idle "$STATUS
›  ask a question or describe a task ↵
/tmp is full")"
check "echoed idle prompt above a bare '/tmp' is not idle" "$(not_idle "$STATUS
›  ask a question or describe a task ↵
/tmp")"
check "echoed idle prompt above a path line is not idle" "$(not_idle "$STATUS
›  ask a question or describe a task ↵
/home/user/tmux/NeptuneMemory/hooks/stop")"
check "popup below the idle input line is still idle" "$(idle "$STATUS
›  ask a question or describe a task ↵
  /compact   Compact the conversation
  /context   Show context usage
  /sessions  Resume a session")"

check "idle pane whose output repeats the input line above it is idle" "$(idle "• Shell tmux capture-pane -t work:NGA -p | tail -1
    ╰ output:
›  ask a question or describe a task ↵
$STATUS
›  ask a question or describe a task ↵")"

check "idle-looking input line beyond the bottom 15 lines is ignored" "$(not_idle "›  ask a question or describe a task ↵
$(seq 1 20 | sed 's/^/tool output line /')")"

check "planner/tangent hint after the placeholder on the input line is idle" "$(idle "$STATUS
›  ask a question or describe a task ↵  · ctrl+c to cancel")"

echo ""
echo "=== Test: background tool running behind the idle placeholder ==="
# kiro V3 shows the placeholder on the input line while a backgrounded tool
# still runs; the turn is not over. Live capture, pane %19, 2026-12-13 19:48Z.
RULE='────────────────'
BG_STATUS="$RULE
 Trust All Tools active, confirmations are off · /quit to exit
$RULE
NeptuneMemory · claude-opus-5.5 · low · ◑ 29% · Session: 14h 22m"
check "'⊙ 1 tool running' above the idle input line is not idle" "$(not_idle " ⊙ 1 tool running · ctrl+g to view
$BG_STATUS
›  ask a question or describe a task ↵")"
check "'⊙ 3 tools running' above the idle input line is not idle" "$(not_idle " ⊙ 3 tools running · ctrl+g to view
$BG_STATUS
›  ask a question or describe a task ↵")"
check "'⊙ 2 tools running' with no trailer is not idle" "$(not_idle "• Shell sleep 300
 ⊙ 2 tools running
$BG_STATUS
›  ask a question or describe a task ↵")"
check "old '⊙ 1 tool running' far up in scrollback is still idle" "$(idle " ⊙ 1 tool running · ctrl+g to view
$(seq 1 20 | sed 's/^/tool output line /')
$BG_STATUS
›  ask a question or describe a task ↵")"
check "same screen without the background line is idle" "$(idle "• Done.
$BG_STATUS
›  ask a question or describe a task ↵")"

echo ""
echo "=== Test: background-tool line only counts in the status block ==="
# Implementer tests. A '⊙ N tool running' line in agent output above the
# status block (quoted, or scrolled) must not make an idle pane busy, or
# park/stop/checkpoint refuse an idle agent.
QUOTED_SCREEN="• The pane showed this line while the tool ran:
 ⊙ 1 tool running · ctrl+g to view
  It is gone now.
• Done.
$BG_STATUS
›  ask a question or describe a task ↵"
check "quoted '⊙ 1 tool running' in agent output above the status block is idle" "$(idle "$QUOTED_SCREEN")"
check "'⊙ 1 tool running' as the last output line, not on a rule row, is idle" "$(idle "• Shell sleep 1
 ⊙ 1 tool running · ctrl+g to view
NeptuneMemory · claude-opus-5.5 · low · ◑ 29% · Session: 14h 22m
›  ask a question or describe a task ↵")"
check "live '⊙' row with only one rule and a status row is not idle" "$(not_idle " ⊙ 1 tool running · ctrl+g to view
$RULE
NeptuneMemory · claude-opus-5.5 · low · ◑ 29% · Session: 14h 22m
›  ask a question or describe a task ↵")"
check "'⊙ 1 agent running' (subagent) above the idle input line is not idle" "$(not_idle " ⊙ 1 agent running · ctrl+g to view
$BG_STATUS
›  ask a question or describe a task ↵")"
check "'⊙ 2 agents running' above the idle input line is not idle" "$(not_idle " ⊙ 2 agents running · ctrl+g to view
$BG_STATUS
›  ask a question or describe a task ↵")"
check "quoted '⊙ 1 agent running' in agent output above the status block is idle" "$(idle "• The subagent showed:
 ⊙ 1 agent running · ctrl+g to view
  It finished.
• Done.
$BG_STATUS
›  ask a question or describe a task ↵")"
# The park/stop/checkpoint gate: _pane_wait_idle over a stub tmux.
STUB_DIR=$(mktemp -d); trap 'rm -rf -- "${STUB_DIR:?}"' EXIT
printf '%s\n' "$QUOTED_SCREEN" > "$STUB_DIR/screen"
cat > "$STUB_DIR/tmux" <<STUB
#!/bin/bash
[ "\$1" = capture-pane ] && cat "$STUB_DIR/screen"
STUB
chmod +x "$STUB_DIR/tmux"
wait_ok=0; PATH="$STUB_DIR:$PATH" _pane_wait_idle "%0" 1 && wait_ok=1
check "_pane_wait_idle (park/stop gate) accepts the quoted-line screen" "$wait_ok"
printf '%s\n' " ⊙ 1 tool running · ctrl+g to view" "$BG_STATUS" "›  ask a question or describe a task ↵" > "$STUB_DIR/screen"
wait_ok=1; PATH="$STUB_DIR:$PATH" _pane_wait_idle "%0" 1 && wait_ok=0
check "_pane_wait_idle (park/stop gate) refuses a live background tool" "$wait_ok"

echo ""
echo "=== Test: the same cases in a C/POSIX locale ==="
# Cron and some supervisors run with LC_ALL=C; multibyte glyphs (─, ⊙, ›)
# must still match. The child run is guarded so it does not recurse.
if [ -z "${_PANE_IDLE_C_CHILD:-}" ]; then
  c_ok=0
  _PANE_IDLE_C_CHILD=1 LC_ALL=C LANG=C bash "$0" >/dev/null 2>&1 && c_ok=1
  check "every case also passes under LC_ALL=C" "$c_ok"
fi

echo ""
echo "=== Test: placeholder pinned to the installed kiro-cli TUI ==="
# The idle test is an exact string match: if kiro rewords its prompt, bells
# stop firing silently. Fail here instead. With kiro-cli installed the pin is
# checked against its tui.js; without it, against the recorded stand-in
# (test/fake-kiro.py, the prompt every dispatch suite drives), so a reworded
# pin cannot pass without its fixture changing too.
_tui="${KIRO_TUI_JS:-$HOME/.local/share/kiro-cli/tui.js}"
_fake_kiro="$SCRIPT_DIR/../../test/fake-kiro.py"
_ph_text="${_PANE_IDLE_PLACEHOLDER% ↵}"
if [ -f "$_tui" ]; then
  _pin_src="installed kiro TUI ($_tui)"
  _pin_ok=$(grep -qF "\`$_ph_text \${" "$_tui" && echo 1 || echo 0)
else
  _pin_src="recorded stand-in test/fake-kiro.py (no kiro-cli tui.js)"
  _pin_ok=$(grep -qF "print(\"›  $_ph_text\"" "$_fake_kiro" && echo 1 || echo 0)
fi
check "$_pin_src still renders '$_ph_text'" "$_pin_ok"

echo ""
echo "=== Test: human typing into the input ==="
check "typed text on the input line is not idle" "$(not_idle "$STATUS
› steer: when the sleep finishes, also say the word banana.")"
check "typed text containing the placeholder words is not idle" "$(not_idle "$STATUS
› can you ask a question about the rebase")"
check "typed text that is a true prefix of the placeholder is not idle" "$(not_idle "$STATUS
› ask a question or describe")"
check "typed text that extends the full placeholder phrase is not idle" "$(not_idle "$STATUS
› ask a question or describe a task about the rebase")"
check "typed text starting with the placeholder words is not idle" "$(not_idle "$STATUS
› ask a question about X")"

echo ""
echo "=== Test: classic (non-TUI) mode ==="
check "trailing '!>' prompt is idle" "$(idle "some output
!> ")"
check "classic '[agent] 12% !>' prompt is idle" "$(idle "some output
[NeptuneMemory] 12% !> ")"
check "output line ending in '!>' is not idle" "$(not_idle "echo done !>")"
check "classic prompt is idle even with a › line in earlier output" "$(idle "›  Kiro is working · 1s · Type to steer · Ctrl+S to queue
pasted transcript above
!> ")"
check "'!>' inside output, not the last line, is not idle" "$(not_idle "echo '!>'
!>
running…")"

echo ""
echo "=== Test: empty / unknown ==="
check "empty capture is not idle" "$(not_idle "")"
check "plain shell prompt is not idle" "$(not_idle "dev-dsk % ")"

echo ""
echo "=== Results: $PASS passed, $FAIL failed ==="
exit $((FAIL > 0 ? 1 : 0))
