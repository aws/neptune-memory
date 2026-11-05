#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# lib-staging-check.sh: shared helper for fleet lifecycle scripts.
# SOURCED LIBRARY — do not execute directly. Caller MUST set -euo pipefail.
#
# Sources into other scripts to check if an agent is currently in a
# staging dispatch. Implements the TLA+ precondition:
#   agent_locked[a] = NULL  (not mid-dispatch)
#
# Usage (in a lifecycle script):
#   source "$(dirname "${BASH_SOURCE[0]}")/lib-staging-check.sh"
#   if _is_in_staging "$LABEL"; then
#     echo "Error: agent in staging dispatch (task $STAGING_TASK)" >&2
#     exit 1
#   fi

# Check if agent LABEL is currently in staging dispatch.
# Scans staging slot info files for a matching LABEL.
# Sets STAGING_TASK on match.
# Returns 0 if in staging, 1 if not.
#
# Usage: _is_in_staging LABEL [DISPATCH_DIR]
#   DISPATCH_DIR: optional — scope scan to a specific graph's dispatch dir
#                 (e.g., ~/.local/share/neptune-memory/dispatch/host_port).
#                 If omitted, scans all graph dirs. This is intentional for
#                 fleet lifecycle scripts that don't have graph context —
#                 cross-graph false positives are safe (block operation
#                 rather than allow it during staging dispatch).
_is_in_staging() {
    local label="$1"
    local dispatch_dir="${2:-}"
    STAGING_TASK=""
    local base="${HOME}/.local/share/neptune-memory/dispatch"
    [ -d "$base" ] || return 1
    # Use bash array + nullglob to handle spaces in paths safely.
    # Glob must be unquoted for expansion but prefix must be quoted.
    local -a info_files
    local _old_nullglob
    shopt -q nullglob && _old_nullglob=1 || _old_nullglob=0
    shopt -s nullglob
    if [ -n "$dispatch_dir" ] && [ -d "$dispatch_dir/staging" ]; then
        info_files=( "$dispatch_dir"/staging/slot-*/info )
    else
        info_files=( "$base"/*/staging/slot-*/info )
    fi
    [ "$_old_nullglob" -eq 0 ] && shopt -u nullglob
    local info
    for info in ${info_files[@]+"${info_files[@]}"}; do
        [ -f "$info" ] || continue
        local slot_label=""
        local slot_task=""
        while IFS='=' read -r key val; do
            case "$key" in
                LABEL) slot_label="$val" ;;
                TASK_ID) slot_task="$val" ;;
            esac
        done < "$info"
        if [ "$slot_label" = "$label" ]; then
            STAGING_TASK="$slot_task"
            return 0
        fi
    done
    return 1
}
