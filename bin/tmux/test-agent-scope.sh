#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-agent-scope.sh — tmux-agent-scope and tmux-window-create --scope.
# An agent's scope lives in three records that must agree: the graph
# membership (agent -isPartOf-> scope), the workspace.json scope_id, and the
# run dir's neptune-memory-state/scope-id. Real graph only: the local Neptune
# test container that run-tests-safe.sh admits.
set -euo pipefail

[ "${_TMUX_TEST_ISOLATED:-}" = "1" ] || { echo "FATAL: must run via run-tests-safe.sh" >&2; exit 1; }
# shellcheck source=test-graph-guard.sh
source "$(cd "$(dirname "$0")" && pwd)/test-graph-guard.sh"
nm_local_test_graph || { echo "FATAL: test-agent-scope.sh needs the local test graph" >&2; exit 1; }

PASS=0 FAIL=0
check() {
  local desc="$1" ok="$2"
  if ((ok)); then echo "  ✓ $desc"; PASS=$((PASS + 1))
  else echo "  ✗ $desc"; FAIL=$((FAIL + 1)); fi
}

TMPDIR_TEST=$(mktemp -d)
trap 'rm -rf "${TMPDIR_TEST:?}"' EXIT
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
RUN=$(python3 -c "import uuid; print(uuid.uuid4().hex[:12])")  # the graph outlives the test

export NEPTUNE_MEMORY_WORKSPACE="$TMPDIR_TEST/workspace.json"
WORKSPACE="$NEPTUNE_MEMORY_WORKSPACE"
cat > "$WORKSPACE" <<'EOF'
{"$schema": "neptune-memory-workspace-v2", "session": "work",
 "commands": {"kiro": "echo kiro"}, "windows": []}
EOF
ws_field() { jq -r --arg l "$1" --arg f "$2" '.windows[] | select(.label == $l) | .[$f] // empty' "$WORKSPACE"; }
file_scope() { tr -d '[:space:]' < "$1/neptune-memory-state/scope-id" 2>/dev/null; }

new_scope() {  # $1 = name -> S-xxxxxxxx (a real Feature scope)
  python3 - "$REPO_ROOT" "$1" <<'PY'
import json, sys; sys.path.insert(0, sys.argv[1])
from neptune_memory.server import ScopeCreate
r = json.loads(ScopeCreate(name=sys.argv[2], kind="feature", echo=False))
print(r["id"].rsplit("/", 1)[-1])
PY
}
members() {  # $1 = actor/AG-x -> its isPartOf scopes (S-ids), sorted
  python3 - "$REPO_ROOT" "$1" <<'PY'
import sys; sys.path.insert(0, sys.argv[1])
from neptune_memory.graph import _raw_query, _resolve_id
from neptune_memory.vocab import DCTERMS_IS_PART_OF
rows = _raw_query(f"MATCH (a {{id: $a}})-[:`{DCTERMS_IS_PART_OF}`]->(s) RETURN s.id AS s",
                  {"a": _resolve_id(sys.argv[2])})
print(" ".join(sorted(r["s"].rsplit("/", 1)[-1] for r in rows)))
PY
}

SA=$(new_scope "ScopeA$RUN"); SB=$(new_scope "ScopeB$RUN")
[[ "$SA" =~ ^S-[0-9a-f]+$ && "$SB" =~ ^S-[0-9a-f]+$ ]] || { echo "FATAL: could not create test scopes ($SA, $SB)" >&2; exit 1; }

echo "=== AS01: tmux-agent-scope sets all three records ==="
L1="AsPlain$RUN"; D1="$TMPDIR_TEST/p1"
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "$L1" --dir "$D1" --parked >/dev/null 2>&1
A1=$(ws_field "$L1" agent_iri)
out=$("$SCRIPT_DIR/tmux-agent-scope" "$L1" --scope "$SA" 2>&1) && rc=0 || rc=$?
check "exit 0" "$((rc == 0))"
check "workspace.json scope_id = scope/$SA" "$([ "$(ws_field "$L1" scope_id)" = "scope/$SA" ] && echo 1 || echo 0)"
check "run-dir scope-id file = scope/$SA" "$([ "$(file_scope "$D1")" = "scope/$SA" ] && echo 1 || echo 0)"
check "graph: $A1 is a member of $SA" "$([ "$(members "$A1")" = "$SA" ] && echo 1 || echo 0)"
[ "$rc" = 0 ] || echo "$out" | sed 's/^/    /'

echo "=== AS02: set again is idempotent (one membership edge) ==="
"$SCRIPT_DIR/tmux-agent-scope" "$L1" --scope "$SA" >/dev/null 2>&1 && rc=0 || rc=$?
check "exit 0" "$((rc == 0))"
check "still exactly one membership" "$([ "$(members "$A1")" = "$SA" ] && echo 1 || echo 0)"

echo "=== AS03: change scope moves all three ==="
"$SCRIPT_DIR/tmux-agent-scope" "$L1" --scope "$SB" >/dev/null 2>&1 && rc=0 || rc=$?
check "exit 0" "$((rc == 0))"
check "workspace.json scope_id = scope/$SB" "$([ "$(ws_field "$L1" scope_id)" = "scope/$SB" ] && echo 1 || echo 0)"
check "file = scope/$SB" "$([ "$(file_scope "$D1")" = "scope/$SB" ] && echo 1 || echo 0)"
check "graph: member of $SB only (old membership removed)" "$([ "$(members "$A1")" = "$SB" ] && echo 1 || echo 0)"

echo "=== AS04: a missing scope or a non-scope changes nothing ==="
before=$(jq -c . "$WORKSPACE")
out=$("$SCRIPT_DIR/tmux-agent-scope" "$L1" --scope S-00000000 2>&1) && rc=0 || rc=$?
check "missing scope refused" "$([ "$rc" != 0 ] && echo "$out" | grep -q 'not found' && echo 1 || echo 0)"
check "workspace.json unchanged" "$([ "$(jq -c . "$WORKSPACE")" = "$before" ] && echo 1 || echo 0)"
check "file unchanged" "$([ "$(file_scope "$D1")" = "scope/$SB" ] && echo 1 || echo 0)"
check "graph unchanged" "$([ "$(members "$A1")" = "$SB" ] && echo 1 || echo 0)"

echo "=== AS05: bad input and unknown label ==="
"$SCRIPT_DIR/tmux-agent-scope" "$L1" --scope bogus >/dev/null 2>&1 && rc=0 || rc=$?; check "malformed scope refused" "$(( rc != 0 ))"
"$SCRIPT_DIR/tmux-agent-scope" "NoSuch$RUN" --scope "$SA" >/dev/null 2>&1 && rc=0 || rc=$?; check "unknown label refused" "$(( rc != 0 ))"

echo "=== AS06: a failed file write undoes the graph and workspace.json ==="
L6="AsRo$RUN"; D6="$TMPDIR_TEST/p6"
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "$L6" --dir "$D6" --parked >/dev/null 2>&1
A6=$(ws_field "$L6" agent_iri)
S6=$(ws_field "$L6" scope_id); M6=$(members "$A6")  # its own scope, from --parent-scope
# A regular file where the state dir goes: the write fails even as root (CI).
rm -rf -- "${D6:?}/neptune-memory-state"; echo x > "$D6/neptune-memory-state"
out=$("$SCRIPT_DIR/tmux-agent-scope" "$L6" --scope "$SA" 2>&1) && rc=0 || rc=$?
check "refused" "$([ "$rc" != 0 ] && echo 1 || echo 0)"
check "workspace.json scope_id unchanged ($S6)" "$([ -n "$S6" ] && [ "$(ws_field "$L6" scope_id)" = "$S6" ] && echo 1 || echo 0)"
check "graph membership undone (still only ${M6:-?})" "$([ -n "$M6" ] && [ "$(members "$A6")" = "$M6" ] && echo 1 || echo 0)"

echo "=== AS07: tmux-window-create --scope sets the scope for a new agent ==="
L7="AsCreate$RUN"; D7="$TMPDIR_TEST/p7"
"$SCRIPT_DIR/tmux-window-create" --label "$L7" --dir "$D7" --parked --scope "$SA" >/dev/null 2>&1 && rc=0 || rc=$?
A7=$(ws_field "$L7" agent_iri)
check "exit 0" "$((rc == 0))"
check "workspace.json scope_id" "$([ "$(ws_field "$L7" scope_id)" = "scope/$SA" ] && echo 1 || echo 0)"
check "file" "$([ "$(file_scope "$D7")" = "scope/$SA" ] && echo 1 || echo 0)"
check "graph membership" "$([ "$(members "$A7")" = "$SA" ] && echo 1 || echo 0)"
check "session_id minted" "$([[ "$(ws_field "$L7" session_id)" =~ ^session/s-[0-9a-f]{12}$ ]] && echo 1 || echo 0)"

echo "=== AS08: --scope that is not a scope creates nothing ==="
out=$("$SCRIPT_DIR/tmux-window-create" --label "AsBad$RUN" --dir "$TMPDIR_TEST/p8" --parked --scope S-00000000 2>&1) && rc=0 || rc=$?
check "refused for the right reason" "$([ "$rc" != 0 ] && echo "$out" | grep -q 'S-00000000 not found in the graph' && echo 1 || echo 0)"
check "no entry" "$([ -z "$(ws_field "AsBad$RUN" label)" ] && echo 1 || echo 0)"

echo "=== AS09: --template's scope gets the membership too ==="
TMPL="$TMPDIR_TEST/tmpl"; mkdir -p "$TMPL"
echo '{"name": "t", "parameters": {}, "directory": ""}' > "$TMPL/template.json"
echo '# ${LABEL} ${SCOPE_ID}' > "$TMPL/AGENTS.md.tmpl"
L9="AsTmpl$RUN"; D9="$TMPDIR_TEST/p9"
"$SCRIPT_DIR/tmux-window-create" --label "$L9" --dir "$D9" --parked --template "$TMPL" >/dev/null 2>&1 && rc=0 || rc=$?
A9=$(ws_field "$L9" agent_iri); S9=$(ws_field "$L9" scope_id)
check "exit 0" "$((rc == 0))"
check "file matches the entry ($S9)" "$([ -n "$S9" ] && [ "$(file_scope "$D9")" = "$S9" ] && echo 1 || echo 0)"
check "graph membership of the template scope" "$([ -n "$S9" ] && [ "$(members "$A9")" = "${S9#scope/}" ] && echo 1 || echo 0)"

echo ""
echo "=== AS10: legacy bare/upper-case old scope_id and a scope/-prefixed --scope ==="
L10="AsLegacy$RUN"; D10="$TMPDIR_TEST/p10"
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "$L10" --dir "$D10" --parked >/dev/null 2>&1
A10=$(ws_field "$L10" agent_iri)
"$SCRIPT_DIR/tmux-agent-scope" "$L10" --scope "$SA" >/dev/null 2>&1
# Most live entries carry the bare form (fixture edit, not the code under test).
UP="S-$(printf '%s' "${SA#S-}" | tr 'a-f' 'A-F')"
jq --arg l "$L10" --arg v "$UP" '(.windows[] | select(.label == $l) | .scope_id) = $v' "$WORKSPACE" > "$WORKSPACE.t" && mv "$WORKSPACE.t" "$WORKSPACE"
"$SCRIPT_DIR/tmux-agent-scope" "$L10" --scope "scope/$(printf '%s' "$SB" | tr 'a-f' 'A-F' | sed 's/^S-/S-/')" >/dev/null 2>&1 && rc=0 || rc=$?
check "exit 0" "$((rc == 0))"
check "entry normalised to scope/$SB" "$([ "$(ws_field "$L10" scope_id)" = "scope/$SB" ] && echo 1 || echo 0)"
check "old bare-form membership removed" "$([ "$(members "$A10")" = "$SB" ] && echo 1 || echo 0)"

echo "=== AS11: a failed file write when already a member keeps the membership ==="
rm -rf -- "${D10:?}/neptune-memory-state"; echo x > "$D10/neptune-memory-state"
"$SCRIPT_DIR/tmux-agent-scope" "$L10" --scope "$SB" >/dev/null 2>&1 && rc=0 || rc=$?
rm -f -- "${D10:?}/neptune-memory-state"
check "refused" "$([ "$rc" != 0 ] && echo 1 || echo 0)"
check "prior membership kept" "$([ "$(members "$A10")" = "$SB" ] && echo 1 || echo 0)"
check "entry unchanged" "$([ "$(ws_field "$L10" scope_id)" = "scope/$SB" ] && echo 1 || echo 0)"

echo "=== AS12: a create whose scope cannot be set is rolled back ==="
L12="AsCreateFail$RUN"; D12="$TMPDIR_TEST/p12"; mkdir -p "$D12"; echo x > "$D12/neptune-memory-state"
out=$("$SCRIPT_DIR/tmux-window-create" --label "$L12" --dir "$D12" --parked --scope "$SA" 2>&1) && rc=0 || rc=$?
check "create refused" "$([ "$rc" != 0 ] && echo 1 || echo 0)"
check "no entry left" "$([ -z "$(ws_field "$L12" label)" ] && echo 1 || echo 0)"
check "rollback reported" "$(echo "$out" | grep -q 'not created; workspace.json rolled back' && echo 1 || echo 0)"

echo "=== AS13: a failed scope-id backup is refused before anything changes ==="
L13="AsNoBackup$RUN"; D13="$TMPDIR_TEST/p13"
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "$L13" --dir "$D13" --parked >/dev/null 2>&1
A13=$(ws_field "$L13" agent_iri)
"$SCRIPT_DIR/tmux-agent-scope" "$L13" --scope "$SA" >/dev/null 2>&1
# A cp that fails only for the scope-id backup (ENOSPC, say); a shim
# because file modes do not stop root (CI).
SHIM="$TMPDIR_TEST/shim13"; mkdir -p "$SHIM"
REAL_CP=$(command -v cp)
cat > "$SHIM/cp" <<EOF
#!/bin/bash
for a in "\$@"; do case "\$a" in */neptune-memory-state/scope-id) echo "cp: No space left on device" >&2; exit 1;; esac; done
exec "$REAL_CP" "\$@"
EOF
chmod +x "$SHIM/cp"
ws_before=$(jq -c . "$WORKSPACE")
out=$(PATH="$SHIM:$PATH" "$SCRIPT_DIR/tmux-agent-scope" "$L13" --scope "$SB" 2>&1) && rc=0 || rc=$?
check "refused" "$([ "$rc" != 0 ] && echo 1 || echo 0)"
check "says the backup failed" "$(echo "$out" | grep -q 'could not back up' && echo 1 || echo 0)"
check "workspace.json unchanged" "$([ "$(jq -c . "$WORKSPACE")" = "$ws_before" ] && echo 1 || echo 0)"
check "file unchanged (scope/$SA)" "$([ "$(file_scope "$D13")" = "scope/$SA" ] && echo 1 || echo 0)"
check "graph unchanged (member of $SA only)" "$([ "$(members "$A13")" = "$SA" ] && echo 1 || echo 0)"
[ "$rc" != 0 ] || echo "$out" | sed 's/^/    /'

echo "=== AS14: a failed restore of the scope-id file is reported as a disagreement ==="
L14="AsNoRestore$RUN"; D14="$TMPDIR_TEST/p14"
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "$L14" --dir "$D14" --parked >/dev/null 2>&1
"$SCRIPT_DIR/tmux-agent-scope" "$L14" --scope "$SA" >/dev/null 2>&1
# A copy of the script whose nm-run-state writes the file and then fails
# (step 3 fails after changing the file), and a cp that fails only the
# restore of the saved copy (nm-scope-*.file).
FAKE="$TMPDIR_TEST/fake14/bin/tmux"; mkdir -p "$FAKE"
cp -p -- "$SCRIPT_DIR/tmux-agent-scope" "$FAKE/"
cat > "$FAKE/nm-run-state" <<'EOF'
#!/bin/bash
while [ $# -gt 0 ]; do [ "$1" = --dir ] && d="$2"; shift; done
mkdir -p "$d/neptune-memory-state" && echo "scope/S-0000800c" > "$d/neptune-memory-state/scope-id"
exit 1
EOF
chmod +x "$FAKE/nm-run-state"
SHIM14="$TMPDIR_TEST/shim14"; mkdir -p "$SHIM14"
cat > "$SHIM14/cp" <<EOF
#!/bin/bash
for a in "\$@"; do case "\$a" in */nm-scope-*.file) [ "\$a" = "\${@: -1}" ] || { echo "cp: Input/output error" >&2; exit 1; };; esac; done
exec "$REAL_CP" "\$@"
EOF
chmod +x "$SHIM14/cp"
out=$(PATH="$SHIM14:$PATH" NEPTUNE_MEMORY_HOME="${NEPTUNE_MEMORY_HOME:-$REPO_ROOT}" "$FAKE/tmux-agent-scope" "$L14" --scope "$SB" 2>&1) && rc=0 || rc=$?
check "refused" "$([ "$rc" != 0 ] && echo 1 || echo 0)"
check "entry rolled back to scope/$SA" "$([ "$(ws_field "$L14" scope_id)" = "scope/$SA" ] && echo 1 || echo 0)"
check "says the records disagree, naming the file" "$(echo "$out" | grep -q "records disagree.*$D14/neptune-memory-state/scope-id" && echo 1 || echo 0)"
check "does not claim the scope-id file was undone" "$(echo "$out" | grep -q 'scope-id not written; scope not set' && echo 0 || echo 1)"
echo "$out" | grep -q "records disagree" || echo "$out" | sed 's/^/    /'

echo "=== AS15: a failed restore of workspace.json is reported as a disagreement ==="
WS15="$TMPDIR_TEST/ws15.json"; jq '.windows = []' "$WORKSPACE" > "$WS15"
L15="AsNoWsRestore$RUN"; D15="$TMPDIR_TEST/p15"
NEPTUNE_MEMORY_WORKSPACE="$WS15" "$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "$L15" --dir "$D15" --parked >/dev/null 2>&1
FAKE15="$TMPDIR_TEST/fake15/bin/tmux"; mkdir -p "$FAKE15"
cp -p -- "$SCRIPT_DIR/tmux-agent-scope" "$FAKE15/"
# Step 3 fails after making workspace.json unreadable, so its restore fails.
cat > "$FAKE15/nm-run-state" <<'EOF'
#!/bin/bash
while [ $# -gt 0 ]; do [ "$1" = --workspace ] && w="$2"; shift; done
printf 'not json' > "$w"
exit 1
EOF
chmod +x "$FAKE15/nm-run-state"
out=$(NEPTUNE_MEMORY_WORKSPACE="$WS15" NEPTUNE_MEMORY_HOME="${NEPTUNE_MEMORY_HOME:-$REPO_ROOT}" "$FAKE15/tmux-agent-scope" "$L15" --scope "$SA" 2>&1) && rc=0 || rc=$?
check "refused" "$([ "$rc" != 0 ] && echo 1 || echo 0)"
check "says the records disagree, naming workspace.json" "$(echo "$out" | grep -q "records disagree.*workspace.json scope_id" && echo 1 || echo 0)"
check "does not claim the scope was cleanly not set" "$(echo "$out" | grep -q 'scope-id not written; scope not set' && echo 0 || echo 1)"
echo "$out" | grep -q "records disagree" || echo "$out" | sed 's/^/    /'

echo ""
echo "=== Results: $PASS passed, $FAIL failed ==="
((FAIL == 0)) && exit 0 || exit 1
