#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# test-resume-id.sh — harness session record (neptune_memory/harness_session.py)
# and tmux-agent-resume-id (copy into workspace.json resume_id).
set -uo pipefail

[ "${_TMUX_TEST_ISOLATED:-}" = "1" ] || { echo "FATAL: must run via run-tests-safe.sh" >&2; exit 1; }

PASS=0 FAIL=0
check() {
  local desc="$1" ok="$2"
  if ((ok)); then echo "  ✓ $desc"; ((PASS++))
  else echo "  ✗ $desc"; ((FAIL++)); fi
}

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$SCRIPT_DIR/../.." && pwd)"
T=$(mktemp -d)
trap 'rm -rf "${T:?}"' EXIT
CLI="$SCRIPT_DIR/tmux-agent-resume-id"
export NEPTUNE_MEMORY_WORKSPACE="$T/workspace.json"

hs() { (cd "$REPO" && python3 -c "import sys; from neptune_memory import harness_session as h; $1" "${@:2}"); }

mkdir -p "$T/a" "$T/b"
cat > "$NEPTUNE_MEMORY_WORKSPACE" <<EOF
{"session":"work","windows":[
 {"label":"A","directory":"$T/a","resume_id":"old-id"},
 {"label":"B","directory":"$T/b"}]}
EOF
chmod 640 "$NEPTUNE_MEMORY_WORKSPACE"

echo "=== RI01: write records the id ==="
out=$(hs 'print(h.write(sys.argv[1], "kiro-cli", "sess_aaa-1"))' "$T/a")
check "first write returns True" "$([ "$out" = "True" ] && echo 1 || echo 0)"
check "record holds the id" "$(jq -r .session_id "$T/a/neptune-memory-state/harness-session" | grep -qx sess_aaa-1 && echo 1 || echo 0)"
check "record mode 0600" "$([ "$(stat -c %a "$T/a/neptune-memory-state/harness-session")" = 600 ] && echo 1 || echo 0)"

echo "=== RI02: an unchanged id is not rewritten ==="
out=$(hs 'print(h.write(sys.argv[1], "kiro-cli", "sess_aaa-1"))' "$T/a")
check "same id returns False" "$([ "$out" = "False" ] && echo 1 || echo 0)"

echo "=== RI03: an invalid id is refused, the record kept ==="
out=$(hs 'print(h.write(sys.argv[1], "kiro-cli", "bad id; rm -rf /"))' "$T/a")
check "invalid id returns False" "$([ "$out" = "False" ] && echo 1 || echo 0)"
check "record unchanged" "$(jq -r .session_id "$T/a/neptune-memory-state/harness-session" | grep -qx sess_aaa-1 && echo 1 || echo 0)"

echo "=== RI04: --print shows the recorded id, writes nothing ==="
out=$("$CLI" --print A)
check "--print prints recorded id" "$([ "$out" = "sess_aaa-1" ] && echo 1 || echo 0)"
check "--print leaves resume_id" "$(jq -r '.windows[0].resume_id' "$NEPTUNE_MEMORY_WORKSPACE" | grep -qx old-id && echo 1 || echo 0)"

echo "=== RI05: sync copies it into resume_id, keeps the file mode ==="
out=$("$CLI" A)
check "sync prints the new resume_id" "$([ "$out" = "sess_aaa-1" ] && echo 1 || echo 0)"
check "resume_id updated" "$(jq -r '.windows[0].resume_id' "$NEPTUNE_MEMORY_WORKSPACE" | grep -qx sess_aaa-1 && echo 1 || echo 0)"
check "other entry untouched" "$(jq -r '.windows[1].resume_id // "none"' "$NEPTUNE_MEMORY_WORKSPACE" | grep -qx none && echo 1 || echo 0)"
check "workspace.json mode kept" "$([ "$(stat -c %a "$NEPTUNE_MEMORY_WORKSPACE")" = 640 ] && echo 1 || echo 0)"

echo "=== RI06: nothing recorded: no write, prints the entry's id ==="
out=$("$CLI" B); rc=$?
check "no record exits 0" "$((rc == 0))"
check "no record prints empty" "$([ -z "$out" ] && echo 1 || echo 0)"

echo "=== RI07: malformed record is ignored ==="
mkdir -p "$T/b/neptune-memory-state"; echo '{"session_id":"x y"}' > "$T/b/neptune-memory-state/harness-session"
out=$("$CLI" B)
check "malformed record not copied" "$([ -z "$out" ] && echo 1 || echo 0)"

echo "=== RI07b: another harness's record is ignored ==="
echo '{"harness":"claude-code","session_id":"cc-uuid-9"}' > "$T/b/neptune-memory-state/harness-session"
out=$("$CLI" B)
check "claude-code record not copied into a kiro entry" "$([ -z "$out" ] && echo 1 || echo 0)"

echo "=== RI10: --record sets the folder's record; bad input refused ==="
"$CLI" --record sess_set-1 B; rc=$?
check "--record exits 0" "$((rc == 0))"
check "--record wrote a kiro-cli record" "$(jq -r '.harness+" "+.session_id' "$T/b/neptune-memory-state/harness-session" | grep -qx 'kiro-cli sess_set-1' && echo 1 || echo 0)"
check "--record leaves workspace.json" "$(jq -r '.windows[1].resume_id // "none"' "$NEPTUNE_MEMORY_WORKSPACE" | grep -qx none && echo 1 || echo 0)"
"$CLI" --record 'x y' B >/dev/null 2>&1; rc=$?
check "--record invalid id rc=2" "$((rc == 2))"
NEPTUNE_MEMORY_WORKSPACE="$T/missing.json" "$CLI" A >/dev/null 2>&1; rc=$?
check "missing workspace.json rc=3" "$((rc == 3))"

echo "=== RI11: the CLI's id grammar is the module's ==="
mod=$(cd "$REPO" && python3 -c 'from neptune_memory import harness_session as h; print(h.SESSION_ID_RE.pattern)')
cli=$(python3 -c 'import importlib.machinery as m,sys; l=m.SourceFileLoader("c",sys.argv[1]).load_module(); print(l.SESSION_ID_RE.pattern)' "$CLI")
check "same session-id regex" "$([ "$mod" = "$cli" ] && echo 1 || echo 0)"

echo "=== RI08: unknown label exits 1 ==="
"$CLI" Nope >/dev/null 2>&1; rc=$?
check "unknown label rc=1" "$((rc == 1))"

echo "=== RI09: the prompt hook records the input's session_id (kiro-cli, Claude Code) ==="
mkdir -p "$T/h1" "$T/h2"
printf '{"session_id":"sess_hook-1","hook_event_name":"UserPromptSubmit","cwd":"%s","prompt":"hi"}' "$T/h1" \
  | env -u NEPTUNE_GRAPH_ID -u NEPTUNE_MEMORY_CLIENT KIRO_SESSION_ID=sess_hook-1 timeout 60 python3 "$REPO/hooks/userPromptSubmit" probe >/dev/null 2>&1
check "kiro-cli turn recorded" "$(jq -r '.harness+" "+.session_id' "$T/h1/neptune-memory-state/harness-session" 2>/dev/null | grep -qx 'kiro-cli sess_hook-1' && echo 1 || echo 0)"
mkdir -p "$T/h3"
printf '{"session_id":"cc-hand-3","hook_event_name":"UserPromptSubmit","cwd":"%s","prompt":"hi"}' "$T/h3" \
  | env -u NEPTUNE_GRAPH_ID -u NEPTUNE_MEMORY_CLIENT -u KIRO_SESSION_ID timeout 60 python3 "$REPO/hooks/userPromptSubmit" probe >/dev/null 2>&1
check "no kiro id, no client: recorded as unknown, not kiro-cli" "$(jq -r '.harness+" "+.session_id' "$T/h3/neptune-memory-state/harness-session" 2>/dev/null | grep -qx 'unknown cc-hand-3' && echo 1 || echo 0)"
printf '{"session_id":"other-4","hook_event_name":"UserPromptSubmit","cwd":"%s","prompt":"hi"}' "$T/h3" \
  | env -u NEPTUNE_GRAPH_ID -u NEPTUNE_MEMORY_CLIENT KIRO_SESSION_ID=sess_not-this-one timeout 60 python3 "$REPO/hooks/userPromptSubmit" probe >/dev/null 2>&1
check "a KIRO_SESSION_ID for another session does not make it kiro-cli" "$(jq -r .harness "$T/h3/neptune-memory-state/harness-session" 2>/dev/null | grep -qx unknown && echo 1 || echo 0)"
mkdir -p "$T/u/neptune-memory-state"; echo '{"harness":"unknown","session_id":"cc-hand-3"}' > "$T/u/neptune-memory-state/harness-session"
printf '{"session_id":"cc-uuid-2","hook_event_name":"UserPromptSubmit","cwd":"%s","prompt":"hi"}' "$T/h2" \
  | env -u NEPTUNE_GRAPH_ID NEPTUNE_MEMORY_CLIENT=claude-code NEPTUNE_MEMORY_PROJECT_DIR="$T/h2" timeout 60 python3 "$REPO/hooks/userPromptSubmit" probe >/dev/null 2>&1
check "Claude Code turn recorded" "$(jq -r '.harness+" "+.session_id' "$T/h2/neptune-memory-state/harness-session" 2>/dev/null | grep -qx 'claude-code cc-uuid-2' && echo 1 || echo 0)"
printf '{"session_id":"cc-uuid-3","hook_event_name":"UserPromptSubmit","cwd":"%s","prompt":"<task-notification>x"}' "$T/h2" \
  | env -u NEPTUNE_GRAPH_ID NEPTUNE_MEMORY_CLIENT=claude-code NEPTUNE_MEMORY_PROJECT_DIR="$T/h2" timeout 60 python3 "$REPO/hooks/userPromptSubmit" probe >/dev/null 2>&1
check "Claude Code task notice not recorded" "$(jq -r .session_id "$T/h2/neptune-memory-state/harness-session" | grep -qx cc-uuid-2 && echo 1 || echo 0)"

echo ""
echo "Results: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
