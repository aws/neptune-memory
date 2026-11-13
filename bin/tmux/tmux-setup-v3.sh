#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# Recreate consolidated tmux session after restart (v3)
#
# Improvements over v2:
#   - Skips parked agents (parked: true in workspace.json)
#   - Uses --resume-id when workspace.json has a resume_id
#   - Sets @nm_id on windows via tmux-window-create conventions
#   - Preserves agent_iri in workspace.json
#
# Deploy: symlink ~/.tmux-setup.sh -> this file
# Then: ~/.tmux-setup.sh && tmux attach -t work
#
# Prerequisites:
#   - tmux (>= 3.2) at /usr/local/bin/tmux or on PATH
#   - kiro-cli, and any tool the workspace.json commands run, on PATH or in
#     a dir listed in NEPTUNE_MEMORY_EXTRA_PATH (see below)
#   - jq installed
#   - workspace.json at ~/.neptune-memory/workspace.json ($schema: neptune-memory-workspace-v2)
#   - ~/bin/tmux-bell, tmux-bell-age, tmux-bell-color, tmux-bell-toggle
#
# Usage:
#   ~/.tmux-setup.sh              # create session
#   ~/.tmux-setup.sh --install    # create session + install crontab
#   ~/.tmux-setup.sh --dry-run    # show what would happen
#
# NEPTUNE_MEMORY_EXTRA_PATH: extra install dirs, colon-separated, searched
# after /usr/local/bin and ~/.local/bin and before the inherited PATH. Set it
# when kiro-cli or a tool the commands run lives in a dir a minimal PATH lacks.
# Cron passes no environment, so --install writes the value it sees into the
# @reboot line.

# Ensure jq/tmux/crontab are reachable under @reboot cron (minimal PATH).
export PATH="/usr/local/bin:$HOME/.local/bin${NEPTUNE_MEMORY_EXTRA_PATH:+:$NEPTUNE_MEMORY_EXTRA_PATH}:$PATH"

set -euo pipefail

WORKSPACE_JSON="$HOME/.neptune-memory/workspace.json"
# ~/.tmux-setup.sh is a symlink to this script: follow it to find siblings
# (portable loop, as in tmux-window-create; BSD readlink has no -f).
_NM_SRC="${BASH_SOURCE[0]}"
while [ -L "$_NM_SRC" ]; do
  _NM_D="$(cd "$(dirname "$_NM_SRC")" && pwd)"
  _NM_SRC="$(readlink "$_NM_SRC")"
  case "$_NM_SRC" in /*) ;; *) _NM_SRC="$_NM_D/$_NM_SRC" ;; esac
done
_NM_TMUX_DIR="$(cd "$(dirname "$_NM_SRC")" && pwd)"

# --- Load config: workspace.json (v2) ---

if [ ! -f "$WORKSPACE_JSON" ]; then
  echo "ERROR: $WORKSPACE_JSON not found." >&2
  exit 1
fi

if ! command -v jq &>/dev/null; then
  echo "ERROR: jq not available." >&2
  exit 1
fi

# --- Source shared launch-command builder (USI Layer 2a) ---
# Beside the resolved script (a ~/.tmux-setup.sh symlink resolves into the
# install), else the installed copy (a regular-file ~/.tmux-setup.sh).
_NM_LAUNCH_LIB="$_NM_TMUX_DIR/lib-launch-command.sh"
[ -f "$_NM_LAUNCH_LIB" ] || _NM_LAUNCH_LIB="$HOME/.neptune-memory/bin/lib-launch-command.sh"
if [ ! -f "$_NM_LAUNCH_LIB" ]; then
  echo "ERROR: lib-launch-command.sh not found beside $_NM_TMUX_DIR or in ~/.neptune-memory/bin (run bin/tmux/install)" >&2
  exit 1
fi
source "$_NM_LAUNCH_LIB"
# Its .commands are pasted into panes: read workspace.json ONCE, from the
# descriptor that passed the owner/mode check;
# every value below comes from this content, never from a second open.
WS_CONTENT=$(read_trusted_workspace "$WORKSPACE_JSON") || {
  echo "ERROR: no windows launched; fix the ownership or mode above" >&2
  exit 1
}

_schema=$(jq -r '.["$schema"] // empty' <<<"$WS_CONTENT")
if [ "$_schema" != "neptune-memory-workspace-v2" ]; then
  echo "ERROR: workspace.json: \$schema must be 'neptune-memory-workspace-v2', got '$_schema'" >&2
  exit 1
fi

SESSION=$(jq -r '.session' <<<"$WS_CONTENT")
DELAY="${KIRO_DELAY:-5}"
BELL_ENABLED=$(jq -r '.bell.enabled // true' <<<"$WS_CONTENT")
BELL_INTERVAL=$(jq -r '.bell.age_interval_minutes // 15' <<<"$WS_CONTENT")
[[ "$BELL_INTERVAL" =~ ^[1-9][0-9]*$ ]] || BELL_INTERVAL=15
DRY_RUN=0

# Commands object: named command templates
declare -A COMMANDS
while IFS=$'\t' read -r key val; do
  COMMANDS["$key"]="$val"
done < <(jq -r '.commands | to_entries[] | "\(.key)\t\(.value)"' <<<"$WS_CONTENT")

# Windows array: full JSON per window
WINDOW_COUNT=$(jq '.windows | length' <<<"$WS_CONTENT")

# Dashboard config
DASHBOARD_WINDOW=$(jq -r '(.windows[] | select(.splits) | .label) // empty' <<<"$WS_CONTENT")
CONDUCTOR_LINES=$(jq -r '(.windows[] | select(.splits) | .splits[0] | capture("-l (?<n>[0-9]+)") | .n) // "36"' <<<"$WS_CONTENT")

echo "Using workspace config: $WORKSPACE_JSON ($WINDOW_COUNT windows)"

_SETUP_LOCKFILE="${WORKSPACE_JSON}.lock"

# --- Resolve a command name to its shell string ---
_resolve_cmd() {
  local key="$1"
  if [ "$key" = "shell" ] || [ "$key" = "null" ]; then
    return 1
  fi
  printf '%s' "${COMMANDS[$key]:-}"
}

# --- Inject --resume-id into a kiro-cli command ---
_inject_resume_id() {
  local cmd="$1"
  local resume_id="$2"
  # Replace 'kiro-cli chat' with 'kiro-cli chat --resume-id UUID'
  echo "${cmd/kiro-cli chat/kiro-cli chat --resume-id $resume_id}"
}

# --- Functions ---

install_cron() {
  if [ "$BELL_ENABLED" != "true" ]; then
    echo "Bell disabled in config — skipping cron install."
    return
  fi
  local tmp bin_dir="$HOME/.neptune-memory/bin" extra=""
  # The @reboot line carries NEPTUNE_MEMORY_EXTRA_PATH (cron passes no
  # environment). Only a list of absolute dirs made of plain characters is
  # written: a quote, a space or a shell character could change the cron
  # command, and an empty or relative entry would put a working directory
  # on PATH. Any other value is left out with a warning.
  if [ -n "${NEPTUNE_MEMORY_EXTRA_PATH:-}" ]; then
    if [[ "$NEPTUNE_MEMORY_EXTRA_PATH" =~ ^/[A-Za-z0-9_./@+-]+(:/[A-Za-z0-9_./@+-]+)*$ ]]; then
      extra="NEPTUNE_MEMORY_EXTRA_PATH=$NEPTUNE_MEMORY_EXTRA_PATH "
    else
      echo "WARNING: NEPTUNE_MEMORY_EXTRA_PATH is not a colon-separated list of absolute dirs (letters, digits, ._/@+-): not written to the @reboot line." >&2
    fi
  fi
  tmp=$(mktemp)
  {
    # Preserve existing cron entries, filtering out old bell/reboot lines
    { crontab -l 2>/dev/null || true; } | { grep -v 'neptune-memory/bin/tmux-bell\|# tmux-bell:\|# tmux-reboot:\|@reboot.*tmux-setup' || true; }
    echo "# tmux-bell: advance bell age every ${BELL_INTERVAL} min"
    echo "*/$BELL_INTERVAL * * * * $bin_dir/tmux-bell-age"
    echo "# tmux-bell: fire pending bells when idle (every minute)"
    echo "* * * * * $bin_dir/tmux-bell-check"
    echo "# tmux-reboot: recreate tmux session after host restart"
    echo "@reboot sleep 10 && [ -x \"$HOME/.tmux-setup.sh\" ] && ${extra}\"$HOME/.tmux-setup.sh\" >> \"$HOME/.neptune-memory/tmux-reboot.log\" 2>&1"
  } > "$tmp" && crontab "$tmp"
  rm -f "$tmp"
  echo "Crontab installed (bell-age every ${BELL_INTERVAL}min, bell-check every 1min)."
}

create_session() {
  if [ "$DRY_RUN" != 1 ] && tmux has-session -t "$SESSION" 2>/dev/null; then
    echo "Session '$SESSION' already exists. Attach with: tmux attach -t $SESSION"
    return 0
  fi

  local first=1
  local deferred_names=()
  local deferred_cmds=()
  local deferred_dirs=()
  local deferred_keys=()
  local parked_count=0
  local resumed_count=0
  local fresh_count=0

  for idx in $(seq 0 $(( WINDOW_COUNT - 1 )) ); do
    local name dir cmd_key agent parked resume_id nm_id
    name=$(jq -r ".windows[$idx].label" <<<"$WS_CONTENT")
    dir=$(jq -r ".windows[$idx].directory // .windows[$idx].dir // \"$HOME\"" <<<"$WS_CONTENT")
    dir="${dir/#\~/$HOME}"
    cmd_key=$(jq -r ".windows[$idx].command // (.windows[$idx].panes[0].command // \"shell\")" <<<"$WS_CONTENT")
    agent=$(jq -r ".windows[$idx].agent // \"NeptuneMemory\"" <<<"$WS_CONTENT")
    parked=$(jq -r ".windows[$idx].parked // false" <<<"$WS_CONTENT")
    resume_id=$(jq -r ".windows[$idx].resume_id // empty" <<<"$WS_CONTENT")
    nm_id=$(jq -r ".windows[$idx].id // empty" <<<"$WS_CONTENT")

    # Skip parked agents — they have no tmux window
    if [ "$parked" = "true" ]; then
      if [ "$DRY_RUN" = 1 ]; then
        echo "  SKIP (parked): $name"
      fi
      parked_count=$((parked_count + 1))
      continue
    fi

    # Count resume vs fresh
    if [ -n "$resume_id" ]; then
      resumed_count=$((resumed_count + 1))
    else
      fresh_count=$((fresh_count + 1))
    fi

    if [ "$DRY_RUN" = 1 ]; then
      if [ -n "$resume_id" ]; then
        echo "  RESUME: $name (--resume-id ${resume_id:0:8}...)"
      else
        echo "  FRESH:  $name"
      fi
      continue
    fi

    # Create the tmux window
    if [ "$first" = 1 ]; then
      tmux new-session -d -s "$SESSION" -n "$name" -c "$dir"
      first=0
    else
      tmux new-window -t "$SESSION" -n "$name" -c "$dir"
    fi

    # Set @nm_id for durable identity
    if [ -n "$nm_id" ]; then
      tmux set-option -w -t "$SESSION:=$name" @nm_id "$nm_id" 2>/dev/null || true
    fi

    # Resolve the launch command
    local resolved
    if resolved=$(_resolve_cmd "$cmd_key"); then
      local launch_kind=other
      # An agent launch: the default kiro template, or any template the
      # entry names that runs kiro-cli chat (lib: is_agent_template).
      if [ "$cmd_key" = "kiro" ] || is_agent_template "$resolved"; then
        launch_kind=agent
      fi
      if [ "$launch_kind" = "agent" ]; then
        # USI Layer 2a: shared builder for kiro commands; the session file is
        # written just before the launch (write_launch_state below).
        local model
        model=$(jq -r ".windows[$idx].model // empty" <<<"$WS_CONTENT")
        ensure_entry_session_id "$WORKSPACE_JSON" "$_SETUP_LOCKFILE" "$name"
        if ! resolved=$(build_launch_command "$resolved" "$agent" "$resume_id" "$model"); then
          echo "  ✗ $name: invalid launch arguments; not launched" >&2
          continue
        fi
      else
        # Non-kiro commands: substitute ${AGENT} only (no session)
        resolved="${resolved//\$\{AGENT\}/$agent}"
      fi

      deferred_names+=("$name")
      deferred_cmds+=("$resolved")
      deferred_dirs+=("$dir")
      deferred_keys+=("$launch_kind")
    fi
  done

  if [ "$DRY_RUN" = 1 ]; then
    echo ""
    echo "Would create: $((WINDOW_COUNT - parked_count)) windows ($resumed_count resumed, $fresh_count fresh, $parked_count parked/skipped)"
    return
  fi

  # Stagger command launches to avoid MCP startup contention
  for i in "${!deferred_names[@]}"; do
    local name="${deferred_names[$i]}"
    local cmd="${deferred_cmds[$i]}"
    # USI Layer 1 + Rooms identity: kiro agents get their session-id
    # (required: no file, no launch) and agent-iri files. nm-run-state is
    # resolved beside the sourced lib, else the installed copy.
    if [ "${deferred_keys[$i]}" = "agent" ]; then
      if ! write_launch_state "${deferred_dirs[$i]}" "$WORKSPACE_JSON" "$name"; then
        echo "warning: '$name' window created, kiro not started" >&2
        continue
      fi
    fi
    # Clear first so no stale frame matches a later check (design 6.4).
    [ "${deferred_keys[$i]}" = "agent" ] && clear_pane_for_launch "$SESSION:=$name"
    printf '%s' "$cmd" | tmux load-buffer -b "launch-$i" -
    tmux paste-buffer -b "launch-$i" -t "$SESSION:=$name"
    tmux delete-buffer -b "launch-$i"
    tmux send-keys -t "$SESSION:=$name" Enter
    if [ "${deferred_keys[$i]}" = "agent" ]; then
      answer_home_trust_dialog "$SESSION:=$name" || \
        echo "warning: '$name' launched in \$HOME; its kiro-cli trust dialog was not answered" >&2
    fi
    sleep "$DELAY"
  done

  # Dashboard: split for conductor if configured
  if [ -n "$DASHBOARD_WINDOW" ] && [ -n "${COMMANDS[conductor]:-}" ]; then
    if tmux list-windows -t "$SESSION" -F '#{window_name}' | grep -qx "$DASHBOARD_WINDOW"; then
      tmux split-window -b -v -l "$CONDUCTOR_LINES" -t "$SESSION:=$DASHBOARD_WINDOW.0" "${COMMANDS[conductor]}"
    fi
  fi

  tmux select-window -t "$SESSION:1"

  local created=$((WINDOW_COUNT - parked_count))
  echo "Session '$SESSION' created: $created windows ($resumed_count resumed, $fresh_count fresh, $parked_count parked/skipped)."
  echo "Attach with: tmux attach -t $SESSION"
}

# --- Main ---

case "${1:-}" in
  --install)
    create_session
    install_cron
    ;;
  --dry-run)
    DRY_RUN=1
    echo "DRY RUN — no session will be created"
    echo ""
    create_session
    ;;
  "")
    create_session
    ;;
  *)
    echo "Usage: $0 [--install] [--dry-run]" >&2
    exit 1
    ;;
esac
