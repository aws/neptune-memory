#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# lib-launch-command.sh: shared launch-command builder for tmux fleet paths.
# SOURCED LIBRARY — do not execute directly. Caller MUST set -euo pipefail.
# No set flags here (they would leak into the caller). Sourced by
# tmux-window-create, tmux-agent-start, tmux-setup-v3.sh and
# tmux-dispatch-task, all set -euo pipefail (test_launch_command.py checks).
# shellcheck -s bash -S warning: clean.
#
# USI design (Layer 1/2a): the .commands.kiro substitution
# (${AGENT}, --resume-id, --model) and the run-dir state every launch writes
# (session-id, agent-iri) exist in one place. Every tmux launch path that
# starts kiro calls write_launch_state then build_launch_command, so a path
# cannot silently miss the session file. The launch command carries NO
# session: {cwd}/neptune-memory-state/session-id is the one copy.
#
# Usage (in a launch script):
#   source "$(dirname "${BASH_SOURCE[0]}")/lib-launch-command.sh"
#
#   # Ensure the entry has a session_id (mints under flock if absent)
#   ensure_entry_session_id "$WORKSPACE" "$LOCKFILE" "$LABEL"
#
#   # Read the entry's session_id
#   SESSION_ID=$(read_entry_session_id "$WORKSPACE" "$LABEL")
#
#   # Write the run-dir state; refuse to launch without a session file
#   write_launch_state "$DIR" "$WORKSPACE" "$LABEL" || exit 1
#
#   # Build the launch command
#   CMD=$(build_launch_command "$CMD_TEMPLATE" "$AGENT" "$RESUME_ID" "$MODEL")
#
# Functions:
#   build_launch_command TEMPLATE AGENT RESUME_ID MODEL
#     Substitutes ${AGENT}, appends --resume-id/--model. RESUME_ID/MODEL may
#     be empty.
#
#   write_launch_state DIR WORKSPACE LABEL
#     nm-run-state session-id (non-zero: returns 1, the caller must not
#     launch) then nm-run-state agent-iri (failure warns, never blocks),
#     scope-id, and workspace-trust (failure returns 1; $HOME sets
#     LAUNCH_TRUST_HOME=1, see answer_home_trust_dialog).
#
#   check_launch_trust DIR [LABEL]
#     nm-run-state workspace-trust --check: call before any side effect.
#
#   answer_home_trust_dialog PANE [TIMEOUT]
#     After a launch in $HOME (LAUNCH_TRUST_HOME=1): answer kiro's trust
#     dialog once for this session. No-op otherwise.
#
#   ensure_entry_session_id WORKSPACE LOCKFILE LABEL
#     Under the workspace.json flock, mints session_id into the entry if absent.
#     Uses atomic tmp+mv write. Idempotent.
#
#   read_entry_session_id WORKSPACE LABEL
#     Reads the session_id from workspace.json for the given label. Prints it.
#
#   deploy_command_from_template TEMPLATE
#     The template's deploy step (through bin/setup), without the launch.
#     Empty when the template has no bin/setup step.

# --- build_launch_command ---
# Substitutes ${AGENT}, appends --resume-id and --model.
#
# Arguments:
#   $1 - CMD_TEMPLATE: the .commands.kiro template string
#   $2 - AGENT: agent name (e.g., NeptuneMemory)
#   $3 - RESUME_ID: kiro resume id (empty = no --resume-id)
#   $4 - MODEL: foundation model (empty = no --model)
#
# Output: the built command string on stdout
# --- valid_agent_name ---
# The one agent-name rule for every launch path: a kiro-cli agent config
# name, never a path ('/' and '..' refused). Launchers call this BEFORE any
# side effect (window, workspace.json entry); build_launch_command re-checks.
# Tightened from mainline's ^[a-zA-Z0-9/_.-]+$ on purpose: a
# '/' name made kiro-cli resolve a path. No migration is needed: checked
# 2026-10-18, no workspace.json entry's agent contains '/'. An entry that
# did would fail to launch loudly with this rule's message, never silently.
valid_agent_name() {
  [[ "$1" =~ ^[a-zA-Z0-9_.][a-zA-Z0-9_.-]*$ ]] && [[ "$1" != *..* ]]
}

build_launch_command() {
  local template="$1"
  local agent="$2"
  local resume_id="${3:-}"
  local model="${4:-}"

  # Every caller's values reach a shell (tmux send-keys), so validate here,
  # not only in some callers (tmux-setup-v3 reads them from workspace.json).
  # Intentionally stricter than some callers' checks: an agent name is a
  # kiro-cli agent config name, never a path, so '/' is refused here and a
  # bad name aborts the launch (no agent to fall back to). MODEL may hold '/'.
  if [ -n "$agent" ] && ! valid_agent_name "$agent"; then
    echo "Error: invalid agent name '$agent'" >&2
    return 1
  fi
  if [ -n "$model" ] && ! [[ "$model" =~ ^[a-zA-Z0-9_.][a-zA-Z0-9/_.-]*$ ]]; then
    echo "Warning: invalid model '$model' — launching without --model" >&2
    model=""
  fi

  local cmd="${template//\$\{AGENT\}/$agent}"

  # Append --resume-id if available (not bare --resume)
  if [ -n "$resume_id" ]; then
    # Validate: reject shell metacharacters, leading dash
    if [[ "$resume_id" =~ ^[a-zA-Z0-9_.][a-zA-Z0-9_.-]*$ ]]; then
      if [[ "$cmd" == *")" ]]; then
        cmd="${cmd%)} --resume-id $resume_id)"
      else
        cmd="$cmd --resume-id $resume_id"
      fi
    else
      echo "Warning: invalid resume-id format '$resume_id' — starting fresh" >&2
    fi
  fi

  # Append --model if specified
  if [ -n "$model" ]; then
    if [[ "$cmd" == *")" ]]; then
      cmd="${cmd%)} --model $model)"
    else
      cmd="$cmd --model $model"
    fi
  fi

  printf '%s' "$cmd"
}

# --- ensure_entry_session_id ---
# Under the workspace.json flock, mint session_id into the entry if absent.
# Uses the atomic flock+tmp+mv pattern.
# Takes its own exclusive lock on fd 8; the caller must NOT already hold the
# workspace lock (a second open file description would self-deadlock).
#
# Arguments:
#   $1 - WORKSPACE: path to workspace.json
#   $2 - LOCKFILE: path to the workspace.json lock file
#   $3 - LABEL: the workspace entry label
ensure_entry_session_id() {
  local workspace="$1"
  local lockfile="$2"
  local label="$3"

  # Acquire exclusive lock on fd 8. The caller must NOT already hold the
  # workspace lock (a second open file description would self-deadlock).
  if ! { exec 8>"$lockfile"; } 2>/dev/null; then
    echo "warning: cannot open lock $lockfile; session_id not minted for '$label'" >&2
    return 0
  fi
  # Bounded: a hung lifecycle op holding the lock must not stall every
  # launch (best effort; write_launch_state stays the gate).
  if ! flock -w 10 8; then
    echo "warning: workspace lock busy; session_id not minted for '$label'" >&2
    exec 8>&-
    return 0
  fi

  # A failure here (workspace.json missing or corrupt, write error) must not
  # abort the sourcing script under set -e: it is reported, the lock is
  # released, and write_launch_state stays the single launch gate (it
  # refuses an entry with no session_id).
  local _rc=0
  python3 -c "
import json, os, sys, tempfile, secrets

ws_path = sys.argv[1]
label = sys.argv[2]

with open(ws_path) as f:
    ws = json.load(f)

changed = False
for w in ws.get('windows', []):
    if w.get('label') == label:
        if not w.get('session_id'):
            w['session_id'] = 'session/s-' + secrets.token_hex(6)
            changed = True
        break

if changed:
    d = os.path.dirname(ws_path) or '.'
    fd, tmp = tempfile.mkstemp(dir=d, suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(ws, f, indent=2)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.rename(tmp, ws_path)
    except Exception:
        os.unlink(tmp)
        raise
" "$workspace" "$label" || _rc=$?
  if [ "$_rc" -ne 0 ]; then
    echo "warning: session_id not minted for '$label' in $workspace (rc=$_rc)" >&2
  fi

  flock -u 8
  exec 8>&-
  return 0
}

# --- deploy_command_from_template ---
# The run-dir deploy a launch performs: the .commands.kiro template up to and
# including its bin/setup step, without the kiro-cli launch after it.
# A create that does not launch runs this in the run dir, so a parked agent
# gets the same neptune-memory/ copy and .kiro agent config a launch writes.
# The template is local config, run exactly as a launch pastes it.
#
# Arguments:
#   $1 - CMD_TEMPLATE: the .commands.kiro template string
#
# Output: the deploy command on stdout; nothing (status 0) when the template
# has no bin/setup step, i.e. a launch deploys nothing either. Non-zero, with
# the reason on stderr, when the step cannot be cut out safely.
# ${AGENT} is NOT substituted here: pass the result through build_launch_command.
deploy_command_from_template() {
  python3 -c '
import re, shlex, sys
t = sys.argv[1]
# The setup step: a bin/setup path token (not bin/setup-x or bin/setup.py).
m = re.search(r"\bbin/setup(?=[\s);&|<>]|$)", t)
if not m:
    sys.exit(0)
# It ends at the next command separator: && || ; | & or a newline, but not
# the & of a redirection (2>&1, >&2, &>file).
end = re.compile(r"&&|\|\||;|\||(?<![<>])&(?!>)|\n").search(t, m.end())
# A pipe would cut the setup step out of its pipeline: refuse, do not truncate.
if end and end.group(0) == "|":
    sys.exit("cannot cut the bin/setup step out of commands.kiro (it is piped)")
cmd = (t[:end.start()] if end else t).rstrip().rstrip(")").rstrip()
# Refuse what cannot be cut safely: a separator inside quotes (the cut
# leaves an open quote), the launch before or inside the cut.
try:
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    toks = list(lex)
except ValueError as e:
    sys.exit(f"cannot cut the bin/setup step out of commands.kiro ({e})")
# A subshell template "( ... && setup && kiro-cli ...)": keep it a subshell.
# Counted on tokens, so a quoted "(" is not a subshell.
opened = toks.count("(") - toks.count(")")
cmd += ")" * max(opened, 0)
# A brace group the cut left open ("{ a && bin/setup; } && ...") would only
# fail when run: refuse it here.
if toks.count("{") != toks.count("}"):
    sys.exit("cannot cut the bin/setup step out of commands.kiro (unbalanced { } group)")
# The match must be a real bin/setup word, not a quoted mention earlier in
# the template (that cut would silently drop the real step).
if not any(tok == "bin/setup" or tok.endswith("/bin/setup") for tok in toks):
    sys.exit("cannot cut the bin/setup step out of commands.kiro (bin/setup is quoted before the step)")
# kiro-cli as a word (a command or exec/env argument), not a value such as
# NEPTUNE_MEMORY_AGENT_NAME=kiro-cli/alice.
if any(tok.rsplit("/", 1)[-1] == "kiro-cli" and "=" not in tok for tok in toks):
    sys.exit("commands.kiro runs the agent before or inside its bin/setup step")
print(cmd)
' "$1"
}

# --- read_entry_session_id ---
# Read the session_id from workspace.json for the given label.
# Prints the session_id or empty string if not found.
#
# Arguments:
#   $1 - WORKSPACE: path to workspace.json
#   $2 - LABEL: the workspace entry label
read_entry_session_id() {
  local workspace="$1"
  local label="$2"
  jq -r --arg l "$label" '.windows[] | select(.label == $l) | .session_id // empty' "$workspace" 2>/dev/null
}

# --- nm_run_state_path ---
# The one writer: beside this library, else the installed copy.
nm_run_state_path() {
  local here
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/nm-run-state"
  if [ -x "$here" ]; then printf '%s' "$here"; return 0; fi
  if [ -x "$HOME/.neptune-memory/bin/nm-run-state" ]; then
    printf '%s' "$HOME/.neptune-memory/bin/nm-run-state"; return 0
  fi
  return 1
}

# --- write_launch_state ---
# Every launch rewrites the run dir's state from the entry (USI Layer 1;
# Rooms agent-iri, rooms-design.md 6.1).
#
# Arguments:
#   $1 - DIR: the agent's run directory (its cwd)
#   $2 - WORKSPACE: path to workspace.json
#   $3 - LABEL: the workspace entry label
#
# Returns 1 (caller must not launch) if the session file was not written.
write_launch_state() {
  local dir="$1" workspace="$2" label="$3" rs
  if ! rs=$(nm_run_state_path); then
    echo "error: nm-run-state not found; not launching '$label' (run bin/tmux/install)" >&2
    return 1
  fi
  if ! "$rs" session-id --dir "$dir" --label "$label" --workspace "$workspace"; then
    echo "error: no session file for '$label'; not launching" >&2
    return 1
  fi
  "$rs" agent-iri --dir "$dir" --label "$label" --workspace "$workspace" || true
  # Agent scope: the hooks read it from the run dir every turn.
  "$rs" scope-id --dir "$dir" --label "$label" --workspace "$workspace" || true
  # Workspace trust (features/v3-workspace-trust.md): the launch implies trust
  # in its run directory. 13 = $HOME (no record possible): the caller answers
  # the dialog for this session (answer_home_trust_dialog).
  LAUNCH_TRUST_HOME=0
  local trc=0
  "$rs" workspace-trust --dir "$dir" || trc=$?
  case "$trc" in
    0) ;;
    13) LAUNCH_TRUST_HOME=1 ;;
    *) echo "error: kiro-cli workspace trust not granted for '$label' in $dir; not launching" >&2
       return 1 ;;
  esac
  return 0
}

# --- check_launch_trust ---
# Before any side effect: can a launch in DIR get workspace trust? Never
# writes. Returns 1 (with the writer's message) for a trust refusal (writer
# exit 11/12), 2 for anything else (install skew, I/O error).
check_launch_trust() {
  local dir="$1" label="${2:-}" rs trc=0
  if ! rs=$(nm_run_state_path); then
    echo "error: nm-run-state not found; not launching '$label' (run bin/tmux/install)" >&2
    return 2
  fi
  "$rs" workspace-trust --dir "$dir" --check || trc=$?
  case "$trc" in
    0|13) return 0 ;;
    11|12) return 1 ;;
    2) echo "error: installed nm-run-state has no workspace-trust; run bin/tmux/install" >&2; return 2 ;;
    *) return 2 ;;
  esac
}

# --- clear_pane_for_launch PANE ---
# Before every launcher paste (design 6.4): clear the visible screen and the
# history so no stale frame (an old kiro prompt or dialog) can match a
# readiness or trust-dialog check of the new launch. The pane is at a shell.
clear_pane_for_launch() {
  local pane="$1"
  tmux send-keys -t "$pane" clear Enter 2>/dev/null || true
  sleep 0.3
  tmux clear-history -t "$pane" 2>/dev/null || true
}

# --- _pane_runs_kiro PANE ---
# kiro-cli is the pane's process: pane-has-agent (process tree), else
# #{pane_current_command}.
_pane_runs_kiro() {
  local pane="$1" here cmd
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if [ -x "$here/pane-has-agent" ] && "$here/pane-has-agent" "$pane" 2>/dev/null; then
    return 0
  fi
  cmd=$(tmux display-message -p -t "$pane" '#{pane_current_command}' 2>/dev/null) || return 1
  case "$cmd" in kiro-cli*) return 0 ;; esac
  return 1
}

# --- answer_home_trust_dialog PANE [TIMEOUT] ---
# Only after write_launch_state set LAUNCH_TRUST_HOME=1 for this launch, and
# only by the launcher that started the process: kiro never saves trust for
# $HOME, so the launch's implied trust is given for this session by
# selecting "Trust, continue" (Enter) once.
# Steps: wait until kiro-cli is the pane's process; wait for the dialog (the
# pane was cleared before the paste, so the frame is the new process's); a
# ready prompt instead means no dialog will come (e.g. V2): return 0. Send
# Enter once, then wait up to 10 s for the dialog to go away.
# Returns 1 with an error if kiro never starts, the dialog never appears, or
# it does not go away.
answer_home_trust_dialog() {
  local pane="$1" timeout="${2:-30}" i seen=0
  [ "${LAUNCH_TRUST_HOME:-0}" = "1" ] || return 0
  # shellcheck source=lib-pane-idle.sh
  declare -F pane_at_trust_dialog >/dev/null || \
    source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-pane-idle.sh"
  for ((i = 0; i < timeout * 2; i++)); do
    _pane_runs_kiro "$pane" && { seen=1; break; }
    sleep 0.5
  done
  if [ "$seen" != 1 ]; then
    echo "error: kiro-cli did not start in pane $pane within ${timeout}s; workspace trust dialog not answered (launch in \$HOME)" >&2
    return 1
  fi
  seen=0
  for ((i = 0; i < timeout * 2; i++)); do
    if pane_at_trust_dialog "$pane"; then seen=1; break; fi
    # Already at the ready prompt (e.g. a V2 launch): no dialog will come.
    # Same ready markers as tmux-agent-start's readiness loop.
    tmux capture-pane -p -t "$pane" 2>/dev/null \
      | grep -qE '◔|Context:|Kiro is working|ask a question|Type to steer' && return 0
    sleep 0.5
  done
  if [ "$seen" != 1 ]; then
    echo "error: kiro-cli workspace trust dialog did not appear in pane $pane within ${timeout}s (launch in \$HOME)" >&2
    return 1
  fi
  tmux send-keys -t "$pane" Enter
  echo "[trust] answered kiro-cli workspace trust for this session (launch in \$HOME)" >&2
  for ((i = 0; i < 20; i++)); do
    sleep 0.5
    local _td=0; pane_at_trust_dialog "$pane" || _td=$?
    [ "$_td" -eq 1 ] && return 0
  done
  echo "error: kiro-cli workspace trust dialog in pane $pane still shown 10s after answering (launch in \$HOME)" >&2
  return 1
}
