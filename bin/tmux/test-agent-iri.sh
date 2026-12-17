#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-agent-iri.sh — every tmux-window-create registers the agent.
#
# Real graph only: runs against the local Neptune test container that
# run-tests-safe.sh admits (test-graph-guard.sh nm_local_test_graph). Failure cases use real
# failure conditions (no graph configured, unreachable endpoint), not doubles.
set -uo pipefail  # no -e: checks capture exit codes of commands expected to fail (as in the other test-*.sh)

[ "${_TMUX_TEST_ISOLATED:-}" = "1" ] || { echo "FATAL: must run via run-tests-safe.sh" >&2; exit 1; }
# shellcheck source=test-graph-guard.sh
source "$(cd "$(dirname "$0")" && pwd)/test-graph-guard.sh"
nm_local_test_graph || { echo "FATAL: test-agent-iri.sh needs the local test graph (NEPTUNE_GRAPH_ID=local, endpoint http://localhost:PORT)" >&2; exit 1; }

PASS=0 FAIL=0
check() {
  local desc="$1" ok="$2"
  if ((ok)); then echo "  ✓ $desc"; ((PASS++))
  else echo "  ✗ $desc"; ((FAIL++)); fi
}
yes_no() { "$@" && echo 1 || echo 0; }

TMPDIR_TEST=$(mktemp -d)
trap 'rm -rf "${TMPDIR_TEST:?}"' EXIT
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
RUN=$(python3 -c "import uuid; print(uuid.uuid4().hex[:12])")  # graph outlives the test; PIDs recycle

export NEPTUNE_MEMORY_WORKSPACE="$TMPDIR_TEST/workspace.json"
WORKSPACE="$NEPTUNE_MEMORY_WORKSPACE"
write_ws() {  # $1 = extra windows JSON (may be empty)
  cat > "$WORKSPACE" <<EOF
{
  "\$schema": "neptune-memory-workspace-v2",
  "session": "work",
  "commands": {"kiro": "echo kiro"},
  "windows": [
    {"id": "W0", "label": "dashboard", "title": "Dashboard", "directory": "$TMPDIR_TEST/d0", "command": "kiro", "group": "util"}${1:+,$1}
  ]
}
EOF
}
ws_field() { jq -r --arg l "$1" --arg f "$2" '.windows[] | select(.label == $l) | .[$f] // empty' "$WORKSPACE"; }
is_agent_iri() { [[ "$1" =~ ^actor/AG-[0-9a-f]{8}$ ]]; }

# Graph lookups through the real server code path.
# Registered agent name: the label (identity is the minted actor/AG- id).
qn() { printf '%s' "$1"; }

graph_agent_name() {  # $1 = actor/AG-x -> schema:name of that SoftwareAgent
  python3 - "$REPO_ROOT" "$1" <<'PY'
import sys; sys.path.insert(0, sys.argv[1])
from neptune_memory.graph import _raw_query, _resolve_id
from neptune_memory.vocab import PROV_SOFTWARE_AGENT, SCHEMA_NAME
rows = _raw_query(f"MATCH (a:`{PROV_SOFTWARE_AGENT}` {{id: $id}}) RETURN a.`{SCHEMA_NAME}` AS n",
                  {"id": _resolve_id(sys.argv[2])})
print(rows[0]["n"] if rows else "")
PY
}
graph_agent_count() {  # $1 = name -> number of SoftwareAgents with that schema:name
  python3 - "$REPO_ROOT" "$1" <<'PY'
import sys; sys.path.insert(0, sys.argv[1])
from neptune_memory.graph import _raw_query
from neptune_memory.vocab import PROV_SOFTWARE_AGENT, SCHEMA_NAME
rows = _raw_query(f"MATCH (a:`{PROV_SOFTWARE_AGENT}`) WHERE a.`{SCHEMA_NAME}` = $n RETURN count(a) AS c",
                  {"n": sys.argv[2]})
print(rows[0]["c"])
PY
}

# ---------------------------------------------------------------------------
echo "=== AI01: create without --template writes agent_iri ==="
write_ws ""
L1="AiPlain$RUN"
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "$L1" --dir "$TMPDIR_TEST/p1" >/dev/null 2>&1
rc=$?
iri=$(ws_field "$L1" agent_iri)
check "exit 0" "$((rc == 0))"
check "agent_iri is actor/AG-* ($iri)" "$(yes_no is_agent_iri "$iri")"
check "graph SoftwareAgent named $L1" "$([ "$(graph_agent_name "$iri")" = "$(qn "$L1")" ] && echo 1 || echo 0)"
check "scope_id from --parent-scope ($(ws_field "$L1" scope_id))" "$([[ "$(ws_field "$L1" scope_id)" =~ ^scope/S-[0-9a-f]+$ ]] && echo 1 || echo 0)"
tmux kill-window -t "work:=$L1" 2>/dev/null

echo "=== AI01b: a same-named agent already in the graph is not reused ==="
write_ws ""
L1b="AiSame$RUN"
pre=$(python3 - "$REPO_ROOT" "$L1b" <<'PY2'
import sys; sys.path.insert(0, sys.argv[1])
from neptune_memory.server import _store_jsonld
from neptune_memory.vocab import PROV_SOFTWARE_AGENT
r = _store_jsonld({"@type": PROV_SOFTWARE_AGENT, "name": sys.argv[2]}, validate=True)
print("/".join(r["id"].rsplit("/", 2)[-2:]))
PY2
)
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "$L1b" --dir "$TMPDIR_TEST/p1b" >/dev/null 2>&1
iri1b=$(ws_field "$L1b" agent_iri)
check "new agent minted, not the existing $pre ($iri1b)" "$(is_agent_iri "$iri1b" && [ "$iri1b" != "$pre" ] && echo 1 || echo 0)"
check "two agents now share the name $L1b" "$([ "$(graph_agent_count "$L1b")" = 2 ] && echo 1 || echo 0)"
tmux kill-window -t "work:=$L1b" 2>/dev/null

echo "=== AI02: --parked create writes agent_iri ==="
L2="AiParked$RUN"
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "$L2" --dir "$TMPDIR_TEST/p2" --parked >/dev/null 2>&1
check "parked entry has agent_iri" "$(yes_no is_agent_iri "$(ws_field "$L2" agent_iri)")"

echo "=== AI03: create with --template writes agent_iri and scope_id ==="
TMPL="$TMPDIR_TEST/tmpl"; mkdir -p "$TMPL"
echo '{"name": "t", "parameters": {}, "directory": ""}' > "$TMPL/template.json"
echo '# ${LABEL} ${AGENT_IRI} ${SCOPE_ID}' > "$TMPL/AGENTS.md.tmpl"
L3="AiTmpl$RUN"
"$SCRIPT_DIR/tmux-window-create" --label "$L3" --dir "$TMPDIR_TEST/p3" --template "$TMPL" >/dev/null 2>&1
iri3=$(ws_field "$L3" agent_iri)
check "agent_iri is actor/AG-* ($iri3)" "$(yes_no is_agent_iri "$iri3")"
check "scope_id written" "$([[ "$(ws_field "$L3" scope_id)" =~ ^scope/S-[0-9a-f]+$ ]] && echo 1 || echo 0)"
check "AGENTS.md got the same agent_iri" "$([ -n "$iri3" ] && grep -qF "$iri3" "$TMPDIR_TEST/p3/AGENTS.md" && echo 1 || echo 0)"
tmux kill-window -t "work:=$L3" 2>/dev/null

echo "=== AI03b: --template --parent-scope re-create adopts the same scope ==="
PARENT=$(python3 - "$REPO_ROOT" "AiParent$RUN" <<'PY'
import sys, json; sys.path.insert(0, sys.argv[1])
from neptune_memory.server import ScopeCreate
print(json.loads(ScopeCreate(name=sys.argv[2], kind="project"))["id"].rsplit("/", 1)[-1])
PY
)
L9="AiAdopt$RUN"
for _ in 1 2; do
  rm -f "$TMPDIR_TEST/p9/AGENTS.md"  # the second create must re-render it with the kept scope_id
  "$SCRIPT_DIR/tmux-window-create" --label "$L9" --dir "$TMPDIR_TEST/p9" --parked \
    --template "$TMPL" --parent-scope "$PARENT" >/dev/null 2>&1
done
sc1=$(ws_field "$L9" scope_id)
nscopes=$(python3 - "$REPO_ROOT" "$L9" <<'PY'
import sys; sys.path.insert(0, sys.argv[1])
from neptune_memory.graph import _raw_query
from neptune_memory.vocab import RDFS_LABEL
print(_raw_query(f"MATCH (s) WHERE s.`{RDFS_LABEL}` = $n RETURN count(s) AS c", {"n": sys.argv[2]})[0]["c"])
PY
)
check "scope_id written ($sc1)" "$([[ "$sc1" =~ ^scope/S-[0-9a-f]+$ ]] && echo 1 || echo 0)"
check "exactly one scope named $L9 after two creates ($nscopes)" "$([ "$nscopes" = 1 ] && echo 1 || echo 0)"
check "resumed AGENTS.md keeps scope_id ($sc1)" "$([ -n "$sc1" ] && grep -qF "$sc1" "$TMPDIR_TEST/p9/AGENTS.md" && echo 1 || echo 0)"
nedge=$(python3 - "$REPO_ROOT" "$PARENT" "${sc1##*/}" <<'PY2'
import sys; sys.path.insert(0, sys.argv[1])
from neptune_memory.graph import _raw_query, _resolve_id
from neptune_memory.vocab import SKOS_NARROWER
rows = _raw_query(f"MATCH (p {{id: $p}})-[e:`{SKOS_NARROWER}`]->(c {{id: $c}}) RETURN count(e) AS n",
                  {"p": _resolve_id("scope/" + sys.argv[2]), "c": _resolve_id("scope/" + sys.argv[3])})
print(rows[0]["n"])
PY2
)
check "scope linked under --parent-scope exactly once ($nedge)" "$([ "$nedge" = 1 ] && echo 1 || echo 0)"

echo "=== AI03c: --template on a parked entry with agent_iri but no scope mints only the scope ==="
L9c="AiScopeOnly$RUN"
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "$L9c" --dir "$TMPDIR_TEST/p9c" --parked >/dev/null 2>&1
iri9c=$(ws_field "$L9c" agent_iri)
# Every create now gives a scope; make this a legacy parked entry without one,
# so the --template create below has to mint it.
jq --arg l "$L9c" '(.windows[] | select(.label==$l)) |= del(.scope_id)' "$WORKSPACE" > "$WORKSPACE.tmp" && mv "$WORKSPACE.tmp" "$WORKSPACE"
check "legacy entry has no scope_id before the --template create" "$([ -z "$(ws_field "$L9c" scope_id)" ] && echo 1 || echo 0)"
"$SCRIPT_DIR/tmux-window-create" --label "$L9c" --dir "$TMPDIR_TEST/p9c" --parked --template "$TMPL" >/dev/null 2>&1
check "agent_iri unchanged ($iri9c)" "$(is_agent_iri "$iri9c" && [ "$(ws_field "$L9c" agent_iri)" = "$iri9c" ] && echo 1 || echo 0)"
check "scope_id added" "$([[ "$(ws_field "$L9c" scope_id)" =~ ^scope/S-[0-9a-f]+$ ]] && echo 1 || echo 0)"
check "exactly one agent named $L9c (no orphan)" "$([ "$(graph_agent_count "$L9c")" = 1 ] && echo 1 || echo 0)"

echo "=== AI04: registration failure (no graph configured) exits non-zero, writes nothing ==="
write_ws ""
before=$(sha256sum "$WORKSPACE")
L4="AiNoGraph$RUN"
out=$(env -u NEPTUNE_GRAPH_ID "$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "$L4" --dir "$TMPDIR_TEST/p4" --start 2>&1)
rc=$?
check "exit non-zero" "$((rc != 0))"
check "error names graph registration" "$(yes_no grep -q 'graph registration failed' <<<"$out")"
check "workspace.json unchanged" "$([ "$(sha256sum "$WORKSPACE")" = "$before" ] && echo 1 || echo 0)"
check "no tmux window" "$([ "$(tmux list-windows -t work -F '#{window_name}' | grep -cxF "$L4")" = 0 ] && echo 1 || echo 0)"
check "directory not created" "$([ ! -e "$TMPDIR_TEST/p4" ] && echo 1 || echo 0)"

echo "=== AI05: registration failure (unreachable graph) exits non-zero, writes nothing ==="
L5="AiDown$RUN"
out=$(NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:9 AWS_MAX_ATTEMPTS=1 \
      timeout 120 "$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "$L5" --dir "$TMPDIR_TEST/p5" --parked 2>&1)
rc=$?
check "exit non-zero" "$((rc != 0))"
check "error names graph registration" "$(yes_no grep -q 'graph registration failed' <<<"$out")"
check "workspace.json unchanged" "$([ "$(sha256sum "$WORKSPACE")" = "$before" ] && echo 1 || echo 0)"
check "no entry for $L5" "$([ -z "$(ws_field "$L5" id)" ] && echo 1 || echo 0)"
check "directory not created" "$([ ! -e "$TMPDIR_TEST/p5" ] && echo 1 || echo 0)"

echo "=== AI05b: a create rejected by validation registers nothing ==="
write_ws "{\"id\": \"W5\", \"label\": \"Holder$RUN\", \"title\": \"h\", \"directory\": \"$TMPDIR_TEST/held\", \"command\": \"kiro\", \"group\": \"cold\"}"
L5b="AiRejected$RUN"
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "$L5b" --dir "$TMPDIR_TEST/held" --parked >/dev/null 2>&1
rc=$?
check "directory collision rejected" "$((rc != 0))"
check "no SoftwareAgent created for $L5b" "$([ "$(graph_agent_count "$(qn "$L5b")")" = 0 ] && echo 1 || echo 0)"
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "${L5b}nid" --id "WN$RUN" --dir "$TMPDIR_TEST/p5nid" --parked >/dev/null 2>&1
check "fresh --id accepted" "$([ $? -eq 0 ] && [ "$(jq -r --arg l "${L5b}nid" '.windows[] | select(.label == $l) | .id' "$WORKSPACE")" = "WN$RUN" ] && echo 1 || echo 0)"
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "${L5b}id" --id W0 --dir "$TMPDIR_TEST/p5id" --parked >/dev/null 2>&1
check "duplicate --id rejected, nothing registered" "$([ $? -ne 0 ] && [ "$(graph_agent_count "$(qn "${L5b}id")")" = 0 ] && echo 1 || echo 0)"
"$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "${L5b}x" --dir "$TMPDIR_TEST/p5b" --after "NoSuchWindow$RUN" --parked >/dev/null 2>&1
check "unknown --after rejected, nothing registered" "$([ $? -ne 0 ] && [ "$(graph_agent_count "$(qn "${L5b}x")")" = 0 ] && echo 1 || echo 0)"
out=$(NM_REGISTER_TIMEOUT=abc "$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "${L5b}t" --dir "$TMPDIR_TEST/p5t" --parked 2>&1)
check "non-integer NM_REGISTER_TIMEOUT rejected, nothing registered" "$([ $? -ne 0 ] && grep -q 'positive integer' <<<"$out" && [ "$(graph_agent_count "$(qn "${L5b}t")")" = 0 ] && echo 1 || echo 0)"

echo "=== AI06: resume fills in a missing agent_iri ==="
L6="AiResume$RUN"
write_ws "{\"id\": \"W6\", \"label\": \"$L6\", \"title\": \"$L6\", \"directory\": \"$TMPDIR_TEST/p6\", \"command\": \"kiro\", \"group\": \"cold\", \"parked\": true}"
mkdir -p "$TMPDIR_TEST/p6"
"$SCRIPT_DIR/tmux-window-resume" "$L6" >/dev/null 2>&1
rc=$?
iri6=$(ws_field "$L6" agent_iri)
check "resume exit 0" "$((rc == 0))"
check "agent_iri filled in ($iri6)" "$(yes_no is_agent_iri "$iri6")"
check "graph SoftwareAgent named $L6" "$([ "$(graph_agent_name "$iri6")" = "$(qn "$L6")" ] && echo 1 || echo 0)"
check "parked cleared" "$([ -z "$(ws_field "$L6" parked)" ] && echo 1 || echo 0)"
check "resume wrote run-dir agent-iri" "$([ "$(cat "$TMPDIR_TEST/p6/neptune-memory-state/agent-iri" 2>/dev/null)" = "$iri6" ] && echo 1 || echo 0)"
tmux kill-window -t "work:=$L6" 2>/dev/null
# Renumber, as tmux-window-remove does: resume inserted the window after
# dashboard, shifting the mock windows up; later suites address work:1-4.
tmux move-window -r -t work 2>/dev/null

echo "=== AI07: resume leaves an existing agent_iri untouched (no graph call) ==="
L7="AiKeep$RUN"
write_ws "{\"id\": \"W7\", \"label\": \"$L7\", \"title\": \"$L7\", \"directory\": \"$TMPDIR_TEST/p7\", \"command\": \"kiro\", \"group\": \"cold\", \"parked\": true, \"agent_iri\": \"actor/AG-0123abcd\"}"
mkdir -p "$TMPDIR_TEST/p7"
"$SCRIPT_DIR/tmux-window-resume" "$L7" >/dev/null 2>&1
check "agent_iri unchanged" "$([ "$(ws_field "$L7" agent_iri)" = "actor/AG-0123abcd" ] && echo 1 || echo 0)"
check "no SoftwareAgent created for $L7" "$([ "$(graph_agent_count "$(qn "$L7")")" = 0 ] && echo 1 || echo 0)"
STATE7="$TMPDIR_TEST/p7/neptune-memory-state/agent-iri"
check "resume wrote the kept agent_iri to the run dir" "$([ "$(cat "$STATE7" 2>/dev/null)" = "actor/AG-0123abcd" ] && echo 1 || echo 0)"

echo "=== AI09: tmux-agent-start (restart) repairs a wrong run-dir agent-iri ==="
printf 'actor/AG-deadbeef\n' > "$STATE7"
tmux send-keys -t "work:=$L7" "PS1='\$ '; clear" Enter; sleep 1  # agent-start requires a shell prompt
"$SCRIPT_DIR/tmux-agent-start" "$L7" --timeout 1 >/dev/null 2>&1
check "agent-start rewrote agent-iri" "$([ "$(cat "$STATE7")" = "actor/AG-0123abcd" ] && echo 1 || echo 0)"
check "agent-iri is 0600" "$([ "$(stat -c %a "$STATE7")" = 600 ] && echo 1 || echo 0)"
tmux kill-window -t "work:=$L7" 2>/dev/null
tmux move-window -r -t work 2>/dev/null  # renumber (see AI06)

echo "=== AI14: an unsafe state dir refuses the launch (no session file, USI Layer 1) ==="
L15="AiUnsafe$RUN"; mkdir -p "$TMPDIR_TEST/p15" "$TMPDIR_TEST/elsewhere15"
ln -s "$TMPDIR_TEST/elsewhere15" "$TMPDIR_TEST/p15/neptune-memory-state"
write_ws "{\"id\": \"W15\", \"label\": \"$L15\", \"directory\": \"$TMPDIR_TEST/p15\", \"command\": \"kiro\", \"parked\": true, \"agent_iri\": \"actor/AG-0123abcd\"}"
out=$("$SCRIPT_DIR/tmux-window-create" --label "$L15" --dir "$TMPDIR_TEST/p15" --start 2>&1); rc=$?
check "create --start refuses to start kiro (rc=$rc)" "$((rc == 1))"
check "window created (kiro not started)" "$([ "$(tmux list-windows -t work -F '#{window_name}' | grep -cxF "$L15")" = 1 ] && echo 1 || echo 0)"
check "launch named the unsafe state dir" "$(yes_no grep -q 'session-id not written' <<<"$out")"
check "symlink target untouched" "$([ -z "$(ls -A "$TMPDIR_TEST/elsewhere15")" ] && echo 1 || echo 0)"
tmux kill-window -t "work:=$L15" 2>/dev/null

echo "=== AI08: the INSTALLED tmux-window-create registers too (symlink to the checkout) ==="
FAKE_HOME="$TMPDIR_TEST/home"; mkdir -p "$FAKE_HOME"
# Point install at a session that does not exist: with the shared mock "work"
# session live, install runs tmux-tag-windows, which tags work:0 with
# @nm_id W0 from this suite's workspace.json (window "dashboard"). The tag
# outlives this suite, and tmux-bell-check then keys work:0's state by W0, so
# a later test-bell-check.sh (the trusted lane runs suites in sorted order)
# finds working-W0 where it expects working-0.
_ai08_before=$(tmux show-option -wqv -t work:0 @nm_id 2>/dev/null)
HOME="$FAKE_HOME" TMUX_BELL_SESSION="ai08-no-session-$RUN" bash "$SCRIPT_DIR/install" --no-cron >/dev/null 2>&1
check "installed create is a link into the runtime" "$([ -L "$FAKE_HOME/.neptune-memory/bin/tmux-window-create" ] && echo 1 || echo 0)"
check "install left the shared session's work:0 @nm_id as it was" "$([ "$(tmux show-option -wqv -t work:0 @nm_id 2>/dev/null)" = "$_ai08_before" ] && echo 1 || echo 0)"
write_ws ""
L8="AiInstalled$RUN"
"$FAKE_HOME/.neptune-memory/bin/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "$L8" --dir "$TMPDIR_TEST/p8" --parked >/dev/null 2>&1
iri8=$(ws_field "$L8" agent_iri)
check "agent_iri via installed copy ($iri8)" "$(yes_no is_agent_iri "$iri8")"
check "graph SoftwareAgent named $L8" "$([ "$(graph_agent_name "$iri8")" = "$(qn "$L8")" ] && echo 1 || echo 0)"
check "installed copy of nm-run-state" "$([ -x "$FAKE_HOME/.neptune-memory/bin/nm-run-state" ] && [ ! -L "$FAKE_HOME/.neptune-memory/bin/nm-run-state" ] && echo 1 || echo 0)"

echo "=== AI10: tmux-setup-v3.sh (reboot) writes agent-iri for kiro windows only ==="
S10="aiboot$RUN"; H10="$TMPDIR_TEST/h10"; mkdir -p "$H10/.neptune-memory" "$TMPDIR_TEST/p10" "$TMPDIR_TEST/p10e"
cat > "$H10/.neptune-memory/workspace.json" <<WSEOF
{"\$schema": "neptune-memory-workspace-v2", "session": "$S10",
 "commands": {"kiro": "echo kiro", "ed": "echo ed"},
 "windows": [
  {"id": "W10", "label": "boot$RUN", "directory": "$TMPDIR_TEST/p10", "command": "kiro", "agent_iri": "actor/AG-0123abcd", "scope_id": "S-0000ABCD"},
  {"id": "W11", "label": "ed$RUN", "directory": "$TMPDIR_TEST/p10e", "command": "ed"}]}
WSEOF
ln -s "$SCRIPT_DIR/tmux-setup-v3.sh" "$H10/.tmux-setup.sh"  # cron runs it through this link
HOME="$H10" KIRO_DELAY=0 bash "$H10/.tmux-setup.sh" >/dev/null 2>&1
check "reboot wrote agent-iri" "$([ "$(cat "$TMPDIR_TEST/p10/neptune-memory-state/agent-iri" 2>/dev/null)" = "actor/AG-0123abcd" ] && echo 1 || echo 0)"
check "reboot wrote scope-id (normalised)" "$([ "$(cat "$TMPDIR_TEST/p10/neptune-memory-state/scope-id" 2>/dev/null)" = "scope/S-0000abcd" ] && echo 1 || echo 0)"
check "non-kiro window gets no state dir" "$([ ! -e "$TMPDIR_TEST/p10e/neptune-memory-state" ] && echo 1 || echo 0)"
tmux kill-session -t "$S10" 2>/dev/null

echo "=== AI10b: reboot via a regular-file ~/.tmux-setup.sh uses the installed nm-run-state ==="
S10b="aibootb$RUN"; H10b="$TMPDIR_TEST/h10b"; mkdir -p "$H10b/.neptune-memory/bin" "$TMPDIR_TEST/p10b"
cat > "$H10b/.neptune-memory/workspace.json" <<WSEOF
{"\$schema": "neptune-memory-workspace-v2", "session": "$S10b",
 "commands": {"kiro": "echo kiro"},
 "windows": [{"id": "W10b", "label": "bootb$RUN", "directory": "$TMPDIR_TEST/p10b", "command": "kiro", "agent_iri": "actor/AG-0123abcd"}]}
WSEOF
cp "$SCRIPT_DIR/tmux-setup-v3.sh" "$H10b/.tmux-setup.sh"  # a copy, not a link: nothing beside it
cp "$SCRIPT_DIR/nm-run-state" "$H10b/.neptune-memory/bin/nm-run-state"; chmod 755 "$H10b/.neptune-memory/bin/nm-run-state"
cp "$SCRIPT_DIR/lib-launch-command.sh" "$H10b/.neptune-memory/bin/"  # install ships it (USI launch builder)
out=$(HOME="$H10b" KIRO_DELAY=0 bash "$H10b/.tmux-setup.sh" 2>&1)
check "regular-file setup wrote agent-iri via installed copy" "$([ "$(cat "$TMPDIR_TEST/p10b/neptune-memory-state/agent-iri" 2>/dev/null)" = "actor/AG-0123abcd" ] && echo 1 || echo 0)"
# setup-v3 resolves nm-run-state beside the sourced lib (nm_run_state_path):
# here only the installed lib + nm-run-state exist, so the session-id file
# (minted into the entry, then written by nm-run-state) proves which copy ran.
_sid10b=$(jq -r --arg l "bootb$RUN" '.windows[] | select(.label == $l) | .session_id // empty' "$H10b/.neptune-memory/workspace.json")
check "regular-file setup wrote session-id via installed copy" "$([ -n "$_sid10b" ] && [ "$(cat "$TMPDIR_TEST/p10b/neptune-memory-state/session-id" 2>/dev/null)" = "$_sid10b" ] && echo 1 || echo 0)"
HOME="$H10b" tmux kill-session -t "$S10b" 2>/dev/null  # setup ran under this HOME
rm -f "$H10b/.neptune-memory/bin/nm-run-state"; rm -rf "${TMPDIR_TEST:?}/p10b/neptune-memory-state"
S10b="aibootc$RUN"  # fresh session: setup refuses to rebuild an existing one
jq --arg s "$S10b" '.session = $s' "$H10b/.neptune-memory/workspace.json" > "$H10b/ws.tmp" && mv "$H10b/ws.tmp" "$H10b/.neptune-memory/workspace.json"
out=$(HOME="$H10b" KIRO_DELAY=0 bash "$H10b/.tmux-setup.sh" 2>&1)
check "no nm-run-state anywhere: refuses to launch, writes nothing" "$(grep -qF "error: nm-run-state not found; not launching 'bootb$RUN'" <<<"$out" && [ ! -e "$TMPDIR_TEST/p10b/neptune-memory-state" ] && echo 1 || echo 0)"
HOME="$H10b" tmux kill-session -t "$S10b" 2>/dev/null  # setup ran under this HOME

echo "=== AI12: resuming a parked entry with a different --dir is refused ==="
L12="AiDir$RUN"; mkdir -p "$TMPDIR_TEST/p12" "$TMPDIR_TEST/p12new"
write_ws "{\"id\": \"W13\", \"label\": \"$L12\", \"title\": \"$L12\", \"directory\": \"$TMPDIR_TEST/p12\", \"command\": \"kiro\", \"group\": \"cold\", \"parked\": true, \"agent_iri\": \"actor/AG-0123abcd\"}"
out=$("$SCRIPT_DIR/tmux-window-create" --label "$L12" --dir "$TMPDIR_TEST/p12new" --parked 2>&1); rc=$?
check "different --dir rejected" "$([ $rc -ne 0 ] && grep -q 'differs' <<<"$out" && echo 1 || echo 0)"
check "stored directory unchanged, still parked" "$([ "$(ws_field "$L12" directory)" = "$TMPDIR_TEST/p12" ] && [ "$(ws_field "$L12" parked)" = true ] && echo 1 || echo 0)"
check "nothing written in the new dir" "$([ ! -e "$TMPDIR_TEST/p12new/neptune-memory-state" ] && echo 1 || echo 0)"
"$SCRIPT_DIR/tmux-window-create" --label "$L12" --dir "$TMPDIR_TEST/p12/" --parked >/dev/null 2>&1
check "same dir (trailing slash) still accepted" "$(($? == 0))"

echo "=== AI11: tmux-dispatch-task --parked (named headless dispatch) writes agent-iri ==="
L11="AiDisp$RUN"; mkdir -p "$TMPDIR_TEST/p11"
write_ws "{\"id\": \"W12\", \"label\": \"$L11\", \"directory\": \"$TMPDIR_TEST/p11\", \"command\": \"kiro\", \"parked\": true, \"agent_iri\": \"actor/AG-0123abcd\"}"
FK="$TMPDIR_TEST/fake-kiro"; printf '#!/bin/bash\necho "›  ask a question"\nread -r _\n' > "$FK"; chmod +x "$FK"
H11="$TMPDIR_TEST/h11"; mkdir -p "$H11"  # dispatch slots go under $HOME: never the real one
# The parked path needs an explicit engine (USI design G8).
# The parked path requires the entry's session (worker-loop passes it as
# NEPTUNE_DISPATCH_SESSION_ID); without it dispatch refuses to launch.
HOME="$H11" NEPTUNE_DISPATCH_SESSION_ID="session/s-a11a11a11a11" NEPTUNE_KIRO_CMD="exec -a kiro-cli $FK" NEPTUNE_DISPATCH_ENGINE=v2 timeout 60 "$SCRIPT_DIR/tmux-dispatch-task" --label "$L11" --task T-0000aa11 \
  --session work --parked --agent-dir "$TMPDIR_TEST/p11" >/dev/null 2>&1
check "parked dispatch wrote agent-iri" "$([ "$(cat "$TMPDIR_TEST/p11/neptune-memory-state/agent-iri" 2>/dev/null)" = "actor/AG-0123abcd" ] && echo 1 || echo 0)"
check "parked dispatch wrote session-id" "$([ "$(cat "$TMPDIR_TEST/p11/neptune-memory-state/session-id" 2>/dev/null)" = "session/s-a11a11a11a11" ] && echo 1 || echo 0)"
tmux kill-session -t "work-staging-0" 2>/dev/null  # isolated tmux server; $H11 goes with TMPDIR_TEST

echo "=== AI15: V3 parked dispatch waits for the neptune-memory readiness marker ==="
# A fake V3 kiro: prompt at once (V3 draws it before MCP connects). After a
# delay (or never) a child "MCP server" (python, stays alive) writes the
# readiness marker with the real writer (neptune_memory/mcp_ready.py), owned
# by this kiro. Before that, the run dir already holds decoys that must never
# count: a marker of an exited server from an earlier launch (stale) and one
# naming a live pid with another start time (pid reuse), and one naming a
# live child of this kiro with its true start times but an earlier boot id.
REPO_ROOT=$(cd "$SCRIPT_DIR/../.." && pwd); PY=$(command -v python3)
for case13 in delayed never; do
  L13="AiV3$case13$RUN"; P13="$TMPDIR_TEST/p13$case13"; H13="$TMPDIR_TEST/h13$case13"; mkdir -p "$P13/neptune-memory-state" "$H13"
  write_ws "{\"id\": \"W14\", \"label\": \"$L13\", \"directory\": \"$P13\", \"command\": \"kiro\", \"parked\": true, \"agent_iri\": \"actor/AG-0123abcd\"}"
  # Stale: the owner was a real process that has exited.
  sleep 0 & old=$!; wait $old
  printf 'boot_id=%s\nserver_pid=%s\nserver_start=12345\nparent_pid=%s\nparent_start=12345\n' "$(tr -d '[:space:]' < /proc/sys/kernel/random/boot_id)" "$old" "$$" > "$P13/neptune-memory-state/mcp-ready.1"
  [ "$case13" = delayed ] && dly=4 || dly=never
  FK3="$TMPDIR_TEST/fake-kiro-v3-$case13"; KO="$TMPDIR_TEST/k13$case13"
  cat > "$FK3" <<FK3EOF
#!/bin/bash
cd "$P13"
printf 'boot_id=%s\\nserver_pid=%s\\nserver_start=1\\nparent_pid=%s\\nparent_start=1\\n' "\$(tr -d '[:space:]' < /proc/sys/kernel/random/boot_id)" "\$\$" "\$PPID" > neptune-memory-state/mcp-ready.2
# Earlier boot: a LIVE child of this kiro with its true start times, but
# another boot id. Without the boot check it would count at once.
sleep 60 & cp=\$!
"$PY" -c "import sys; sys.path.insert(0,'$REPO_ROOT'); from neptune_memory.mcp_ready import marker_text, start_time; k,c=int(sys.argv[1]),int(sys.argv[2]); open('neptune-memory-state/mcp-ready.3','w').write(marker_text(c, start_time(c), k, start_time(k), '00000000-0000-0000-0000-000000000000'))" "\$\$" "\$cp"
echo "›  ask a question"
if [ "$dly" != never ]; then
  "$PY" -c "import sys,time; time.sleep($dly); sys.path.insert(0,'$REPO_ROOT'); from neptune_memory.mcp_ready import write_marker; write_marker('$P13'); open('$KO.connect','w').write('%.6f' % time.time()); time.sleep(60)" &
fi
read -r _ && date +%s.%N > "$KO.prompt"
sleep 30
FK3EOF
  chmod +x "$FK3"
  t13=$SECONDS
  out13=$(HOME="$H13" NEPTUNE_DISPATCH_SESSION_ID="session/s-a13a13a13a13" \
    NEPTUNE_KIRO_CMD="exec -a kiro-cli $FK3" NEPTUNE_DISPATCH_ENGINE=v3 timeout 100 "$SCRIPT_DIR/tmux-dispatch-task" \
    --label "$L13" --task T-0000aa13 --session work --parked --agent-dir "$P13" 2>&1); rc13=$?
  check "V3 $case13: the stale marker was deleted" "$([ ! -e "$P13/neptune-memory-state/mcp-ready.1" ] && echo 1 || echo 0)"
  if [ "$case13" = delayed ]; then
    pr=$(cat "$TMPDIR_TEST/k13$case13.prompt" 2>/dev/null); cn=$(cat "$TMPDIR_TEST/k13$case13.connect" 2>/dev/null)
    check "V3: prompt sent only after this kiro's marker (prompt=$pr marker=$cn)" \
      "$([ -n "$pr" ] && [ -n "$cn" ] && python3 -c "import sys; sys.exit(0 if float('$pr') >= float('$cn') else 1)" && echo 1 || echo 0)"
    check "V3: dispatch logs the wait" "$(grep -qE 'neptune-memory MCP connected [0-9]+s after the prompt' <<<"$out13" && echo 1 || echo 0)"
    rl13=$(tail -1 "$H13/.local/share/neptune-memory/dispatch/readiness.jsonl" 2>/dev/null)
    check "V3: readiness.jsonl records the marker wait ($rl13)" "$(python3 -c "import json,sys; r=json.loads(sys.argv[1]); sys.exit(0 if r['rc']==0 and r['engine']=='v3' and r['mcp_s'] is not None and r['marker'].startswith('mcp-ready.') and r['marker']!='mcp-ready.3' and r['task']=='T-0000aa13' else 1)" "$rl13" && echo 1 || echo 0)"
  else
    check "V3 never connected (stale, pid-reuse and earlier-boot markers only): exit 5 (rc=$rc13)" "$([ "$rc13" -eq 5 ] && echo 1 || echo 0)"
    check "V3 never connected: no prompt sent" "$([ ! -e "$TMPDIR_TEST/k13$case13.prompt" ] && echo 1 || echo 0)"
    # Default budgets (60 s prompt + 30 s MCP) end inside the caller's 120 s kill.
    check "V3 never connected: dispatch ended in $((SECONDS - t13))s (< 110s)" "$([ $((SECONDS - t13)) -lt 110 ] && echo 1 || echo 0)"
    check "V3 never connected: says no marker is owned by the pane" "$(grep -q 'kiro-mcp-ready: no marker owned by pane' <<<"$out13" && echo 1 || echo 0)"
    check "V3 never connected: the earlier-boot marker was deleted" "$([ ! -e "$P13/neptune-memory-state/mcp-ready.3" ] && echo 1 || echo 0)"
    check "V3 never connected: the pid-reuse marker was deleted" "$([ ! -e "$P13/neptune-memory-state/mcp-ready.2" ] && echo 1 || echo 0)"
    cap13=$(ls "$H13/.local/share/neptune-memory/dispatch/captures/"T-0000aa13-*.txt 2>/dev/null | head -1)
    check "V3 never connected: staging pane saved to a file" "$([ -n "$cap13" ] && grep -q 'MCP not connected' "$cap13" && grep -q 'ask a question' "$cap13" && echo 1 || echo 0)"
    rl13=$(tail -1 "$H13/.local/share/neptune-memory/dispatch/readiness.jsonl" 2>/dev/null)
    check "V3 never connected: readiness.jsonl rc 5, prompt seen, no MCP ($rl13)" "$(python3 -c "import json,sys; r=json.loads(sys.argv[1]); sys.exit(0 if r['rc']==5 and r['prompt_s'] is not None and r['mcp_s'] is None else 1)" "$rl13" && echo 1 || echo 0)"
    check "V3 never connected: dispatch names the capture file" "$(grep -qF "staging pane saved to $cap13" <<<"$out13" && echo 1 || echo 0)"
  fi
  tmux kill-session -t "work-staging-0" 2>/dev/null
done

echo "=== AI17: the MCP wait has its own budget; a slow prompt does not use it up ==="
# Prompt after 7 s (a large --resume-id load), connect 6 s after the prompt.
# Budgets 10 s each: one shared 10 s budget would end at 10 s, before the
# connect at 13 s; separate budgets dispatch.
L17="AiV3slow$RUN"; P17="$TMPDIR_TEST/p17"; H17="$TMPDIR_TEST/h17"; mkdir -p "$P17" "$H17"
write_ws "{\"id\": \"W17\", \"label\": \"$L17\", \"directory\": \"$P17\", \"command\": \"kiro\", \"parked\": true, \"agent_iri\": \"actor/AG-0123abcd\"}"
FK17="$TMPDIR_TEST/fake-kiro-v3-slow"; KO17="$TMPDIR_TEST/k17"
cat > "$FK17" <<FK17EOF
#!/bin/bash
cd "$P17"
sleep 7
echo "›  ask a question"
"$PY" -c "import sys,time; time.sleep(6); sys.path.insert(0,'$REPO_ROOT'); from neptune_memory.mcp_ready import write_marker; write_marker('$P17'); open('$KO17.connect','w').write('%.6f' % time.time()); time.sleep(60)" &
read -r _ && date +%s.%N > "$KO17.prompt"
sleep 30
FK17EOF
chmod +x "$FK17"
out17=$(HOME="$H17" NEPTUNE_DISPATCH_SESSION_ID="session/s-a17a17a17a17" \
  NEPTUNE_DISPATCH_PROMPT_BUDGET=10 NEPTUNE_DISPATCH_MCP_BUDGET=10 \
  NEPTUNE_KIRO_CMD="exec -a kiro-cli $FK17" NEPTUNE_DISPATCH_ENGINE=v3 timeout 100 "$SCRIPT_DIR/tmux-dispatch-task" \
  --label "$L17" --task T-0000aa17 --session work --parked --agent-dir "$P17" 2>&1); rc17=$?
pr17=$(cat "$KO17.prompt" 2>/dev/null); cn17=$(cat "$KO17.connect" 2>/dev/null)
check "slow prompt + slow connect: dispatched (rc=$rc17)" "$([ "$rc17" -eq 0 ] && echo 1 || echo 0)"
check "slow prompt: prompt sent only after the connect (prompt=$pr17 connect=$cn17)" \
  "$([ -n "$pr17" ] && [ -n "$cn17" ] && python3 -c "import sys; sys.exit(0 if float('$pr17') >= float('$cn17') else 1)" && echo 1 || echo 0)"
check "slow prompt: MCP wait timed from the prompt" "$(grep -qE 'MCP connected [0-9]+s after the prompt' <<<"$out17" && echo 1 || echo 0)"
check "slow prompt: no capture file on success" "$([ -z "$(ls "$H17/.local/share/neptune-memory/dispatch/captures/" 2>/dev/null)" ] && echo 1 || echo 0)"
tmux kill-session -t "work-staging-0" 2>/dev/null

echo "=== AI18: a prompt-wait exit 5 saves the staging pane to a file ==="
L18="AiNoPrompt$RUN"; P18="$TMPDIR_TEST/p18"; H18="$TMPDIR_TEST/h18"; mkdir -p "$P18" "$H18"
write_ws "{\"id\": \"W18\", \"label\": \"$L18\", \"directory\": \"$P18\", \"command\": \"kiro\", \"parked\": true, \"agent_iri\": \"actor/AG-0123abcd\"}"
FK18="$TMPDIR_TEST/fake-kiro-noprompt"
printf '#!/bin/bash\necho "loading transcript marker-a18"\nsleep 60\n' > "$FK18"; chmod +x "$FK18"
out18=$(HOME="$H18" NEPTUNE_DISPATCH_SESSION_ID="session/s-a18a18a18a18" NEPTUNE_DISPATCH_PROMPT_BUDGET=3 \
  NEPTUNE_KIRO_CMD="exec -a kiro-cli $FK18" NEPTUNE_DISPATCH_ENGINE=v3 timeout 100 "$SCRIPT_DIR/tmux-dispatch-task" \
  --label "$L18" --task T-0000aa18 --session work --parked --agent-dir "$P18" 2>&1); rc18=$?
cap18=$(ls "$H18/.local/share/neptune-memory/dispatch/captures/"T-0000aa18-*.txt 2>/dev/null | head -1)
check "no prompt: exit 5 (rc=$rc18)" "$([ "$rc18" -eq 5 ] && echo 1 || echo 0)"
check "no prompt: budget named in the error" "$(grep -q 'not ready after 3s' <<<"$out18" && echo 1 || echo 0)"
check "no prompt: capture dir is 0700, file 0600" "$([ -n "$cap18" ] && [ "$(stat -c %a "$(dirname "$cap18")")" = 700 ] && [ "$(stat -c %a "$cap18")" = 600 ] && echo 1 || echo 0)"
check "no prompt: capture holds the pane text" "$([ -n "$cap18" ] && grep -q 'marker-a18' "$cap18" && grep -q 'no prompt within 3s' "$cap18" && echo 1 || echo 0)"
tmux kill-session -t "work-staging-0" 2>/dev/null

echo "=== AI16: kiro-mcp-ready accepts only a live server's marker owned by its pane's processes ==="
P16="$TMPDIR_TEST/p16"; SD16="$P16/neptune-memory-state"; mkdir -p "$SD16"
# The pane's process stands in for kiro; its two sleep children stand in for
# two neptune-memory servers.
tmux new-session -d -s "kmr$RUN" "bash -c 'sleep 300 & echo \$! > $P16/s1; sleep 300 & echo \$! > $P16/s2; wait'"
for i in $(seq 1 50); do [ -s "$P16/s2" ] && break; sleep 0.1; done
KP=$(tmux display-message -p -t "kmr$RUN" '#{pane_pid}'); S1=$(cat "$P16/s1"); S2=$(cat "$P16/s2")
kst() { local l; l=$(cat /proc/$1/stat); l="${l##*) }"; set -- $l; echo "${20}"; }
KS=$(kst "$KP")
BOOT16=$(tr -d '[:space:]' < /proc/sys/kernel/random/boot_id)
mk() { printf 'boot_id=%s\nserver_pid=%s\nserver_start=%s\nparent_pid=%s\nparent_start=%s\n' "$BOOT16" "$2" "$3" "$4" "$5" > "$SD16/mcp-ready.$1"; }
ready16() { "$SCRIPT_DIR/kiro-mcp-ready" "kmr$RUN" "$P16" >/dev/null; echo $?; }
check "usage error without a run dir" "$("$SCRIPT_DIR/kiro-mcp-ready" "kmr$RUN" 2>/dev/null; [ $? -eq 2 ] && echo 1 || echo 0)"
check "usage error without a pane" "$("$SCRIPT_DIR/kiro-mcp-ready" 2>/dev/null; [ $? -eq 2 ] && echo 1 || echo 0)"
check "no marker: not ready" "$([ "$(ready16)" = 1 ] && echo 1 || echo 0)"
sleep 0 & gone=$!; wait $gone
mk a "$gone" 777 "$KP" "$KS"
check "stale marker (server exited): not ready" "$([ "$(ready16)" = 1 ] && echo 1 || echo 0)"
check "stale marker deleted" "$([ ! -e "$SD16/mcp-ready.a" ] && echo 1 || echo 0)"
mk b "$S1" $(( $(kst "$S1") + 1 )) "$KP" "$KS"
check "server pid reuse (live pid, other start time): not ready, deleted" "$([ "$(ready16)" = 1 ] && [ ! -e "$SD16/mcp-ready.b" ] && echo 1 || echo 0)"
mk c "$S1" "$(kst "$S1")" "$KP" $((KS + 1))
check "parent pid reuse (pane pid, other start time): not ready" "$([ "$(ready16)" = 1 ] && echo 1 || echo 0)"
rm -f "$SD16/mcp-ready.c"
sleep 300 & other=$!
mk d "$other" "$(kst "$other")" "$$" "$(kst $$)"
check "live server of another process: not ready" "$([ "$(ready16)" = 1 ] && echo 1 || echo 0)"
check "another process's live marker is kept" "$([ -e "$SD16/mcp-ready.d" ] && echo 1 || echo 0)"
kill "$other" 2>/dev/null; wait "$other" 2>/dev/null
mk e "$S1" "$(kst "$S1")" "$KP" "$KS"; mk f "$S2" "$(kst "$S2")" "$KP" "$KS"
check "two neptune-memory servers of this kiro: ready" "$([ "$(ready16)" = 0 ] && echo 1 || echo 0)"
check "ready prints the matching marker" "$("$SCRIPT_DIR/kiro-mcp-ready" "kmr$RUN" "$P16" | grep -qx 'mcp-ready\.[ef]' && echo 1 || echo 0)"
kill "$S1"; for i in $(seq 1 30); do [ -d /proc/$S1 ] || break; sleep 0.1; done
check "one server exited, the other alive: still ready" "$([ "$(ready16)" = 0 ] && echo 1 || echo 0)"
check "the exited server's marker is gone after a not-ready scan" "$(rm -f "$SD16/mcp-ready.f"; [ "$(ready16)" = 1 ] && [ ! -e "$SD16/mcp-ready.e" ] && echo 1 || echo 0)"
rm -f "$SD16"/mcp-ready.*; ln -sfn /etc/hostname "$SD16/mcp-ready.g"
check "a symlinked marker is not read" "$([ "$(ready16)" = 1 ] && echo 1 || echo 0)"
tmux kill-session -t "kmr$RUN" 2>/dev/null

echo ""
echo "=== Results: $PASS passed, $FAIL failed ==="
[ "$FAIL" -eq 0 ]
