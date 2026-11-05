#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# shellcheck shell=bash
# lib-pane-idle.sh: shared "is this agent pane idle?" test for the bell scripts.
# SOURCED LIBRARY — do not execute directly. It sets no shell options in the
# caller: each function runs in a subshell under `set -euo pipefail`.
#
# Usage:
#   source "$(dirname "${BASH_SOURCE[0]}")/lib-pane-idle.sh"
#   _pane_is_idle "$SESSION:$idx.0"      # 0 = idle prompt, 1 = not idle / unknown
#   _pane_text_is_idle "$captured_text"  # same test on text already captured
#
# Why not grep the capture: the visible pane is mostly the agent's own output,
# and that output routinely contains the idle placeholder text — an agent
# polling another window with `grep 'ask a question'`, a pasted message, a test
# fixture. A whole-pane grep then reads a WORKING agent as idle, and
# tmux-bell-check clears its human-active green and rings it mid-turn.
#
# What the kiro-cli TUI actually shows on its input line (the last line that
# starts with "›", U+203A):
#   idle:     "›  ask a question or describe a task ↵"
#   working:  "›  Kiro is working · 12s · Type to steer · Ctrl+S to queue"
#   typing:   "›  <whatever the human has typed>"
# so the pane is idle iff that line shows exactly the placeholder. The input
# line is the LOWEST "›" line, searched for in the bottom lines only. Below it
# the TUI shows at most a hint row ("/sessions to resume · /copy to
# clipboard", observed fleet-wide as the only trailer) or slash-command popup
# rows, so idle also requires every line below the input line to be a
# "/command"-led row. Anything else below (tool output, a y/n approval, an echoed copy of
# the idle prompt above live output) is not idle. Captures use -J so a narrow
# pane's wrapped input line reads as one line.
# Classic (non-TUI) mode is idle iff the last non-empty line is its "!>" prompt.

_PANE_IDLE_TAIL=${_PANE_IDLE_TAIL:-15}  # non-empty bottom lines to consider
_PANE_IDLE_PLACEHOLDER="ask a question or describe a task ↵"

_pane_text_is_idle() (
  set -euo pipefail
  text="${1:-}"
  tail_lines=$(printf '%s\n' "$text" | { grep -v '^[[:space:]]*$' || true; } | tail -n "$_PANE_IDLE_TAIL")
  [ -n "$tail_lines" ] || exit 1
  # Classic mode: the prompt is the very last non-empty line. Checked
  # first: earlier output may contain lines starting with › (the TUI never
  # ends on a bare !> line).
  last_line=$(printf '%s\n' "$tail_lines" | tail -n 1)
  # The whole line is the prompt: "!>", optionally after the classic
  # "[agent]" and "NN%" context tokens. Output that merely ends in "!>" is not.
  _classic_re='^[[:space:]]*(\[[^]]*\][[:space:]]*)?([0-9]+%[[:space:]]*)?![[:space:]]*>[[:space:]]*$'
  [[ "$last_line" =~ $_classic_re ]] && exit 0
  # Last TUI input line (leading whitespace allowed before the › glyph).
  input_line=$(printf '%s\n' "$tail_lines" | { grep -E '^[[:space:]]*›' || true; } | tail -n 1)
  if [ -n "$input_line" ]; then
    body=$(printf '%s' "${input_line#*›}" | tr -s '[:space:]' ' ')
    body="${body# }"; body="${body% }"
    # Exactly the placeholder, or the placeholder then the hint some agent
    # modes append on the same line (kiro tui.js: planner "↵  · ctrl+c…",
    # tangent "↵ · /tangent to go back…"). Typed text never contains "↵".
    case "$body" in
      "$_PANE_IDLE_PLACEHOLDER"|"$_PANE_IDLE_PLACEHOLDER "*) ;;
      *) exit 1 ;;                                       # working, typing, unknown
    esac
    # Lines below the LAST occurrence of the input line (grep -n: no awk -v
    # escape processing of the line text).
    n=$(printf '%s\n' "$tail_lines" | grep -nFx -- "$input_line" | tail -n 1 | cut -d: -f1)
    [ -n "$n" ] || exit 1
    below=$(printf '%s\n' "$tail_lines" | tail -n "+$((n + 1))")
    [ -z "$below" ] && exit 0
    # Every line below must be a slash-command hint/popup row: "/word" then
    # " to …" (the hint) or two+ spaces and a description (a popup row).
    # Paths (/home/x, a bare /tmp) and prose ("/tmp is full") do not qualify.
    grep -qvE '^[[:space:]]*/[a-z][a-z-]*( to [^[:space:]].*|[[:space:]]{2,}[^[:space:]].*)[[:space:]]*$' <<<"$below" && exit 1
    exit 0
  fi
  exit 1
)

_pane_is_idle() (
  set -euo pipefail
  text=$(timeout 5 tmux capture-pane -J -t "$1" -p 2>/dev/null) || exit 1
  _pane_text_is_idle "$text"
)

# _pane_wait_idle TARGET [SECS]: 0 as soon as the pane reads idle, 1 if it
# does not within SECS (default $TMUX_IDLE_WAIT, else 10). The lifecycle
# scripts (stop, park, checkpoint) gate on this: a pane redraws for a moment
# after a turn ends, and a single capture then refused an idle agent as busy.
_pane_wait_idle() (
  set -euo pipefail
  wait_s="${2:-${TMUX_IDLE_WAIT:-10}}"
  [[ "$wait_s" =~ ^[0-9]+$ ]] || wait_s=10
  deadline=$(( $(date +%s) + wait_s ))
  while :; do
    _pane_is_idle "$1" && exit 0
    [ "$(date +%s)" -ge "$deadline" ] && exit 1
    sleep 1
  done
)

# --- kiro-cli V3 workspace-trust dialog (features/v3-workspace-trust.md 6.4) ---
# The dialog title, or both of its items, on the visible screen. Enter there
# selects "Trust, continue", so a script that would send keys to a kiro pane
# checks this first and refuses; only a launcher answering for a launch in
# $HOME (answer_home_trust_dialog, lib-launch-command.sh) may answer it.
_pane_text_at_trust_dialog() (
  set -euo pipefail
  text="${1:-}"
  printf '%s\n' "$text" | grep -qF 'Trust this workspace?' && exit 0
  printf '%s\n' "$text" | grep -qF 'Trust, continue' \
    && printf '%s\n' "$text" | grep -qF "Don't trust"
)

# Exit 0 = dialog shown, 1 = not shown, 2 = pane unreadable. A guard that
# would send keys refuses on anything but 1 (fail closed); a wait loop
# treats 2 as "not yet" and polls again.
pane_at_trust_dialog() (
  set -euo pipefail
  text=$(timeout 5 tmux capture-pane -p -J -t "$1" 2>/dev/null) || exit 2
  _pane_text_at_trust_dialog "$text"
)
