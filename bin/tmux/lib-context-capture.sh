#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# shellcheck shell=bash
# lib-context-capture.sh: measure an idle kiro pane's context level before
# park/stop sends /quit.
# SOURCED LIBRARY. Needs lib-pane-idle.sh sourced first.
#
#   _capture_context PANE    always 0; CTX_JSON and CTX_KIRO_VERSION set
#                            (method "none" when nothing could be read).
#                            The caller then parks as mainline does: its own
#                            idle check runs again before /quit.
#   _store_context ID LABEL RESUME_ID EVENT   write the measurement; a
#                            failure only warns (parking never depends on it).
#
# Steps: read the status bar from the idle screen (the fallback), press
# Escape, clear the input line, type /context, wait up to $TMUX_CONTEXT_WAIT
# s (default 5) for "NN% context used", read the screen, press Escape.
# Measured on kiro-cli 2.37.1, 3.0.0 and 3.1.0: the panel is drawn on screen only (Escape removes it, nothing
# is added to scrollback or to the saved conversation), so the visible
# screen is what is parsed; no older panel can be matched.
# TMUX_CONTEXT_CAPTURE=0 skips /context (status bar only).

# timeout(1) is GNU coreutils: Linux has it, stock macOS does not (Homebrew's
# coreutils installs it as gtimeout). Without either the command runs with
# no time limit, rather than failing, which would leave every capture empty.
_ctx_timeout() {
  local secs="$1"; shift
  if command -v timeout >/dev/null 2>&1; then timeout "$secs" "$@"
  elif command -v gtimeout >/dev/null 2>&1; then gtimeout "$secs" "$@"
  else "$@"; fi
}

_ctx_tool() {
  local d
  d="$(dirname "${BASH_SOURCE[0]}")"
  if [ -x "$d/nm-agent-context" ]; then echo "$d/nm-agent-context"
  elif command -v nm-agent-context >/dev/null 2>&1; then command -v nm-agent-context
  else return 1; fi
}

# kiro-cli version of the binary the pane runs (not the host default):
# the first descendant whose exe is a kiro-cli binary, asked for --version.
_ctx_kiro_version() {
  local pane="$1" root pid exe v depth=0
  local -a queue next
  root=$(tmux display-message -t "$pane" -p '#{pane_pid}' 2>/dev/null) || return 0
  [[ "$root" =~ ^[0-9]+$ ]] || return 0
  queue=("$root")
  while [ "${#queue[@]}" -gt 0 ] && [ "$depth" -lt 6 ]; do
    next=()
    for pid in "${queue[@]}"; do
      exe=$(readlink "/proc/$pid/exe" 2>/dev/null || true)
      # An update can delete the old install while agents still run it.
      exe="${exe% (deleted)}"
      case "$exe" in
        */kiro-cli|*/kiro-cli-chat)
          # Some installs carry the version in the path
          # (…/kiro-cli/2.37.1-standalone-stable/kiro-cli); else ask the binary.
          v=$(printf '%s' "$exe" | grep -oE '/[0-9]+\.[0-9]+\.[0-9]+-' | tr -d '/-' | tail -1 || true)
          [ -n "$v" ] || v=$(_ctx_timeout 3 "$exe" --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1 || true)
          [ -n "$v" ] && { echo "$v"; return 0; }
          ;;
      esac
      mapfile -t -O "${#next[@]}" next < <(pgrep -P "$pid" 2>/dev/null || true)
    done
    # Empty-array-safe: bash 4.2 (the fleet host's) treats "${next[@]}" of
    # an empty array as unbound under the callers' set -u.
    queue=(${next[@]+"${next[@]}"})
    depth=$((depth + 1))
  done
  return 0
}

_capture_context() {
  local pane="$1" tool tmp wait_s deadline td=1
  CTX_JSON='{"total_pct": null, "method": "none"}'
  CTX_KIRO_VERSION=""
  tool=$(_ctx_tool) || { echo "Warning: nm-agent-context not found; context level not recorded" >&2; return 0; }
  tmp=$(mktemp -d) || return 0
  _ctx_timeout 5 tmux capture-pane -J -p -t "$pane" > "$tmp/pre" 2>/dev/null || true
  : > "$tmp/panel"
  CTX_KIRO_VERSION=$(_ctx_kiro_version "$pane")
  if [ "${TMUX_CONTEXT_CAPTURE:-1}" != "0" ]; then
    # Fail closed: type only when the dialog is known to be absent (1).
    # 0 = dialog shown: record nothing. 2 = pane unreadable: do not type
    # (an Enter there trusts it), but keep the status bar already read.
    td=0
    pane_at_trust_dialog "$pane" || td=$?
    if [ "$td" = "0" ]; then
      rm -rf -- "${tmp:?}"; return 0
    fi
  fi
  if [ "${TMUX_CONTEXT_CAPTURE:-1}" != "0" ] && [ "$td" = "1" ]; then
    wait_s="${TMUX_CONTEXT_WAIT:-5}"; [[ "$wait_s" =~ ^[0-9]+$ ]] || wait_s=5
    # The sequence: Escape, /context, read the screen, Escape. C-u
    # empties the input line so /context is not appended to typed text.
    # || true: a pane gone since the idle check must not abort the
    # caller's set -e; the idle check before /quit
    # then refuses.
    tmux send-keys -t "$pane" Escape || true
    sleep 0.2
    tmux send-keys -t "$pane" C-u || true
    sleep 0.1
    tmux send-keys -t "$pane" -l '/context' || true
    sleep 0.2
    tmux send-keys -t "$pane" Enter || true
    deadline=$(( $(date +%s) + wait_s ))
    while :; do
      sleep 0.5
      _ctx_timeout 5 tmux capture-pane -J -p -t "$pane" > "$tmp/panel" 2>/dev/null || true
      grep -qE '[0-9]+% context used' "$tmp/panel" && break
      [ "$(date +%s)" -ge "$deadline" ] && break
    done
    tmux send-keys -t "$pane" Escape || true
    sleep 0.3
  fi
  CTX_JSON=$("$tool" parse --pre "$tmp/pre" --panel "$tmp/panel" 2>/dev/null) \
    || CTX_JSON='{"total_pct": null, "method": "none"}'
  rm -rf -- "${tmp:?}"
  return 0
}

_store_context() {
  local id="$1" label="$2" rid="$3" event="$4" tool
  tool=$(_ctx_tool) || return 0
  printf '%s' "$CTX_JSON" | "$tool" write --id "$id" --label "$label" --resume-id "$rid" \
      --event "$event" --kiro-version "${CTX_KIRO_VERSION:-}" \
    || echo "Warning: context level for '$label' not recorded" >&2
}
