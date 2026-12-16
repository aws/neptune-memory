#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# run-tests-safe.sh — Run tmux tests on an isolated server.
# Guarantees the real "work" session is unreachable.
#
# Isolation layers:
#   1. TMUX_TMPDIR points to a private temp dir (different socket directory)
#   2. PATH shim intercepts all tmux calls, strips -L/-S, forces our socket
#   3. TMUX/TMUX_PANE unset (no env-based bypass)
#
# Usage: ./run-tests-safe.sh [SUITE...]   (default: all)
#   SUITE is all or a suite name (heat, install, workspace-trust, ...); several
#   names run in order on one isolated server. The hosted unit-h lane passes
#   the hosted suites its registry group lists (tests/hosted_lanes.py); the
#   trusted lane and make run all. Exit status: the number of failed suites.
set -eu
# Launchers refuse a group/other-writable workspace.json (workspace_file_trusted):
# keep test fixtures independent of the caller's umask (e.g. 002).
umask 022

# Refuse an unknown suite before any server starts.
for suite in "${@:-all}"; do
    if [ "$suite" != all ] && { ! [[ "$suite" =~ ^[a-z][a-z-]*$ ]] \
            || [ ! -f "$(dirname "$0")/test-$suite.sh" ]; }; then
        echo "FATAL: unknown suite '$suite' (no bin/tmux/test-$suite.sh)" >&2
        exit 1
    fi
done

REAL_TMUX="$(command -v tmux)"
SOCK="nm-test-$$"
TMPDIR_SAFE="$(mktemp -d)"
SHIM_DIR="$TMPDIR_SAFE/shim"
TEST_DIR="$(cd "$(dirname "$0")" && pwd)"

# --- Stale server reaper (from prior SIGKILL) ---
ISOLATION_DIR="${XDG_RUNTIME_DIR:-/tmp}/tmux-test-isolation-$(id -u)"
[ -L "$ISOLATION_DIR" ] && { echo "FATAL: $ISOLATION_DIR is a symlink" >&2; exit 1; }
mkdir -p "$ISOLATION_DIR"
chmod 700 "$ISOLATION_DIR"
for f in "$ISOLATION_DIR"/*; do
    [ -f "$f" ] || continue
    old_sock=$(cat "$f")
    "$REAL_TMUX" -L "$old_sock" kill-server 2>/dev/null || true
    rm -f "$f"
done

# --- Cleanup trap (covers EXIT, INT, TERM) ---
cleanup() {
    # Mock windows that died or were closed during the run (hooks set below):
    # the bell suites need work:1-4, and a lost one fails them all at once.
    if [ -s "${WINDOW_EVENTS:-}" ]; then
        echo "=== mock window events ==="
        tail -n 200 "$WINDOW_EVENTS"
    fi
    "$REAL_TMUX" -L "$SOCK" kill-server 2>/dev/null || true
    rm -rf "$TMPDIR_SAFE"
    rm -f "$ISOLATION_DIR/$$"
}
trap cleanup EXIT INT TERM

# --- Record socket name for stale reaper ---
echo "$SOCK" > "$ISOLATION_DIR/$$"

# --- Create PATH shim ---
mkdir -p "$SHIM_DIR"
cat > "$SHIM_DIR/tmux" <<SHIM_EOF
#!/bin/bash
# Shim: strip -L/-S flags, force isolated socket
filtered=()
skip_next=0
for arg in "\$@"; do
    if [ "\$skip_next" = 1 ]; then
        skip_next=0
        continue
    fi
    case "\$arg" in
        -L|-S) skip_next=1 ;;
        -L*|-S*) ;;
        *) filtered+=("\$arg") ;;
    esac
done
exec "$REAL_TMUX" -L "$SOCK" "\${filtered[@]}"
SHIM_EOF
chmod +x "$SHIM_DIR/tmux"

# --- Environment isolation ---
unset TMUX TMUX_PANE TMUX_PLUGIN_MANAGER_PATH
export TMUX_TMPDIR="$TMPDIR_SAFE"
export TMUX_BELL_SESSION=work
export PATH="$SHIM_DIR:$PATH"
# Graph: only a LOCAL test container is allowed (tmux-window-create must
# register agents in a graph). Anything else is unset so a test
# can never reach a hosted graph.
# shellcheck source=test-graph-guard.sh
source "$(cd "$(dirname "$0")" && pwd)/test-graph-guard.sh"
if nm_local_test_graph; then
  export _TMUX_TEST_GRAPH=1
else
  unset NEPTUNE_GRAPH_ID NEPTUNE_ANALYTICS_ENDPOINT_URL
  export _TMUX_TEST_GRAPH=0
  echo "WARNING: no local test graph (NEPTUNE_GRAPH_ID=local + localhost endpoint);" >&2
  echo "  tmux-window-create registers every agent, so create/resume tests will fail." >&2
fi
export _TMUX_TEST_ISOLATED=1  # signal to test files that isolation is active

# tmux-window-create runs graph calls under $NEPTUNE_MEMORY_HOME/.venv/bin/python3
# (default: the checkout's .venv). CI images and the build fleet install deps
# into the system python3 and have no .venv, so give the scripts a root whose
# .venv/bin/python3 runs that python3 (same approach as the python3 shim in
# test/test_worker_install_cron.py).
_REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
if [ -z "${NEPTUNE_MEMORY_HOME:-}" ] && [ ! -x "$_REPO_ROOT/.venv/bin/python3" ]; then
  _NMHOME="$TMPDIR_SAFE/nm-home"
  mkdir -p "$_NMHOME/.venv/bin"
  ln -s "$_REPO_ROOT/neptune_memory" "$_NMHOME/neptune_memory"
  ln -s "$_REPO_ROOT/resources" "$_NMHOME/resources"  # server.py reads ../resources
  printf '#!/bin/sh\nexec %s "$@"\n' "$(command -v python3)" > "$_NMHOME/.venv/bin/python3"
  chmod 755 "$_NMHOME/.venv/bin/python3"
  export NEPTUNE_MEMORY_HOME="$_NMHOME"
fi

# A new agent always gets a scope (with none, tmux-window-create falls back to
# the user's /Users/{login}). Tests create agents with --parent-scope
# "$NM_TEST_PARENT_SCOPE": one Project scope per run, made here in the local
# test graph.
NM_TEST_PARENT_SCOPE=""
if [ "$_TMUX_TEST_GRAPH" = 1 ]; then
  _NMR="${NEPTUNE_MEMORY_HOME:-$_REPO_ROOT}"
  NM_TEST_PARENT_SCOPE=$("$_NMR/.venv/bin/python3" - "$_NMR" <<'PY_EOF' || true
import json, re, sys, uuid
sys.path.insert(0, sys.argv[1])
from neptune_memory.server import ScopeCreate
r = json.loads(ScopeCreate(name="tmux-tests-" + uuid.uuid4().hex[:12], kind="project", echo=False))
m = re.search(r"S-[0-9a-f]+$", r.get("id", ""))
print(m.group(0) if m else "")
PY_EOF
)
  [ -n "$NM_TEST_PARENT_SCOPE" ] || { echo "ERROR: could not create the tests' parent scope in the local test graph; without it every create would fall back to /Users/{login} and the --parent-scope tests would pass for the wrong reason" >&2; exit 1; }
fi
export NM_TEST_PARENT_SCOPE

# --- Start isolated server with mock "work" session ---
# Panes run a plain bash (no rc files): user prompt frameworks would redraw a
# prompt under the fixture's TUI input line (lib-pane-idle.sh: not idle).
"$REAL_TMUX" -L "$SOCK" new-session -d -s work -n dashboard -x 284 -y 48 "bash --norc --noprofile"
"$REAL_TMUX" -L "$SOCK" set-option -g default-command "bash --norc --noprofile"
"$REAL_TMUX" -L "$SOCK" new-window -t work -n NM
"$REAL_TMUX" -L "$SOCK" new-window -t work -n trident
"$REAL_TMUX" -L "$SOCK" new-window -t work -n PI
"$REAL_TMUX" -L "$SOCK" new-window -t work -n vss
# Each time a window closes, record the windows still open (cleanup prints
# the record): the bell suites need work:1-4, and losing one fails them all.
# A hook's own format fields name the current window, not the closed one, so
# the record is the surviving list.
WINDOW_EVENTS="$TMPDIR_SAFE/mock-window-events.log"
: > "$WINDOW_EVENTS"
_WINDOW_SNAP="$TMPDIR_SAFE/window-snapshot.sh"
printf '#!/bin/sh\nprintf "%%s window closed; open: %%s\\n" "$(date +%%T)" "$("%s" -L "%s" list-windows -a -F "#{session_name}:#{window_index}:#{window_name}" | tr "\\n" " ")" >> "%s"\n' \
    "$REAL_TMUX" "$SOCK" "$WINDOW_EVENTS" > "$_WINDOW_SNAP"
chmod 700 "$_WINDOW_SNAP"
"$REAL_TMUX" -L "$SOCK" set-hook -g window-unlinked "run-shell '$_WINDOW_SNAP'"

# Populate panes with content the conductor expects to see. PS1='' so the
# TUI input line is the bottom line, as in kiro (lib-pane-idle.sh treats any
# non-hint line below it, e.g. a shell prompt, as not idle).
for win in NM trident PI vss; do
    "$REAL_TMUX" -L "$SOCK" send-keys -t "work:$win" \
        "PS1='' PROMPT='' RPS1='' RPROMPT=''; clear; printf 'NeptuneMemory · auto · ◔ 10%%\n›  ask a question or describe a task ↵\n'" Enter
done
# Wait for pane content to render
attempts=0
while [ $attempts -lt 10 ]; do
    # Wait for the RENDERED input line ("›" at line start), not the typed
    # printf command, which contains the same words.
    if "$REAL_TMUX" -L "$SOCK" capture-pane -t work:NM -p | grep -q "^›  ask a question"; then
        break
    fi
    sleep 0.2
    attempts=$((attempts + 1))
done
if [ $attempts -ge 10 ]; then
    echo "  ✗ FATAL: pane content did not render within 2s" >&2
    exit 1
fi

# --- Verify isolation ---
echo "=== Isolation verification ==="
bare_sessions=$(tmux list-sessions -F '#{session_name}' 2>/dev/null || echo "NONE")
if echo "$bare_sessions" | grep -q "^work$"; then
    echo "  ✓ shim intercepts bare tmux (sees mock 'work')"
else
    echo "  ✗ FATAL: shim not working — bare tmux does not see mock 'work'"
    echo "    got: $bare_sessions"
    exit 1
fi
# Confirm real server is unreachable
if "$REAL_TMUX" list-sessions -F '#{session_name}' 2>/dev/null | grep -q "^work$"; then
    echo "  ✓ real 'work' session exists on default server (untouched)"
else
    echo "  ⚠ real 'work' session not found on default server (may be expected)"
fi
echo ""

# --- Run tests ---
rc=0
# One case per suite name. The case body keeps its indentation: TR-S00 in
# test-workspace-trust.sh reads the "    all)" block by it.
for suite in "${@:-all}"; do
case "$suite" in
    heat)
        echo "=== Running heat test ==="
        bash "$TEST_DIR/test-heat.sh" || ((rc+=1))
        ;;
    install)
        echo "=== Running install test ==="
        bash "$TEST_DIR/test-install.sh" || ((rc+=1))
        ;;
    pane-idle)
        echo "=== Running pane-idle test ==="
        bash "$TEST_DIR/test-pane-idle.sh" || ((rc+=1))
        ;;
    bell-check)
        echo "=== Running bell-check test ==="
        bash "$TEST_DIR/test-bell-check.sh" || ((rc+=1))
        ;;
    bell)
        echo "=== Running bell test ==="
        bash "$TEST_DIR/test-bell.sh" || ((rc+=1))
        ;;
    bell-real)
        echo "=== Running bell-real test ==="
        bash "$TEST_DIR/test-bell-real.sh" || ((rc+=1))
        ;;
    bell-toggle)
        echo "=== Running bell-toggle test ==="
        bash "$TEST_DIR/test-bell-toggle.sh" || ((rc+=1))
        ;;
    bell-color)
        echo "=== Running bell-color test ==="
        bash "$TEST_DIR/test-bell-color.sh" || ((rc+=1))
        ;;
    bell-age)
        echo "=== Running bell-age test ==="
        bash "$TEST_DIR/test-bell-age.sh" || ((rc+=1))
        ;;
    window)
        echo "=== Running window test ==="
        bash "$TEST_DIR/test-window.sh" || ((rc+=1))
        ;;
    setup)
        echo "=== Running setup test ==="
        bash "$TEST_DIR/test-setup.sh" || ((rc+=1))
        ;;
    all)
        echo "=== Running heat test ==="
        bash "$TEST_DIR/test-heat.sh" || ((rc+=1))
        echo ""
        echo "=== Running install test ==="
        bash "$TEST_DIR/test-install.sh" || ((rc+=1))
        echo ""
        echo "=== Running bell test ==="
        bash "$TEST_DIR/test-bell.sh" || ((rc+=1))
        echo ""
        echo "=== Running bell-real test ==="
        bash "$TEST_DIR/test-bell-real.sh" || ((rc+=1))
        echo ""
        echo "=== Running bell-toggle test ==="
        bash "$TEST_DIR/test-bell-toggle.sh" || ((rc+=1))
        echo ""
        echo "=== Running bell-color test ==="
        bash "$TEST_DIR/test-bell-color.sh" || ((rc+=1))
        echo ""
        echo "=== Running pane-idle test ==="
        bash "$TEST_DIR/test-pane-idle.sh" || ((rc+=1))
        echo ""
        echo "=== Running bell-check test ==="
        bash "$TEST_DIR/test-bell-check.sh" || ((rc+=1))
        echo ""
        echo "=== Running bell-age test ==="
        bash "$TEST_DIR/test-bell-age.sh" || ((rc+=1))
        echo ""
        echo ""
        echo ""
        echo "=== Running setup test ==="
        bash "$TEST_DIR/test-setup.sh" || ((rc+=1))
        echo ""
        echo "=== Running window test ==="
        bash "$TEST_DIR/test-window.sh" || ((rc+=1))

        echo "=== Running park test ==="
        bash "$TEST_DIR/test-park.sh" || ((rc+=1))

        echo ""
        echo "=== Running lifecycle test ==="
        bash "$TEST_DIR/test-lifecycle.sh" || ((rc+=1))

        echo ""
        echo "=== Running resume-id test ==="
        bash "$TEST_DIR/test-resume-id.sh" || ((rc+=1))

        echo ""
        echo "=== Running template test ==="
        bash "$TEST_DIR/test-template.sh" || ((rc+=1))
        echo "=== Running agent-iri test ==="
        bash "$TEST_DIR/test-agent-iri.sh" || ((rc+=1))
        echo "=== Running agent-scope test ==="
        bash "$TEST_DIR/test-agent-scope.sh" || ((rc+=1))
        echo "=== Running dispatch test ==="
        bash "$TEST_DIR/test-dispatch.sh" || ((rc+=1))
        echo "=== Running staging dispatch test ==="
        bash "$TEST_DIR/test-staging-dispatch.sh" || ((rc+=1))
        echo "=== Running human-active test ==="
        bash "$TEST_DIR/test-human-active.sh" || ((rc+=1))
        echo "=== Running dispatch-lands-clear test ==="
        bash "$TEST_DIR/test-dispatch-lands-clear.sh" || ((rc+=1))
        echo "=== Running dispatch-split test ==="
        bash "$TEST_DIR/test-dispatch-split.sh" || ((rc+=1))
        echo "=== Running workspace-trust test ==="
        bash "$TEST_DIR/test-workspace-trust.sh" || ((rc+=1))
        ;;
    agent-iri)
        echo "=== Running agent-iri test ==="
        bash "$TEST_DIR/test-agent-iri.sh" || ((rc+=1))
        ;;
    agent-scope)
        echo "=== Running agent-scope test ==="
        bash "$TEST_DIR/test-agent-scope.sh" || ((rc+=1))
        ;;
    park)
        echo "=== Running park test ==="
        bash "$TEST_DIR/test-park.sh" || ((rc+=1))
        ;;
    template)
        echo "=== Running template test ==="
        bash "$TEST_DIR/test-template.sh" || ((rc+=1))
        ;;
    resume-id)
        echo "=== Running resume-id test ==="
        bash "$TEST_DIR/test-resume-id.sh" || rc=$?
        ;;
    lifecycle)
        echo "=== Running lifecycle test ==="
        bash "$TEST_DIR/test-lifecycle.sh" || ((rc+=1))
        ;;
    dispatch)
        echo "=== Running dispatch test ==="
        bash "$TEST_DIR/test-dispatch.sh" || ((rc+=1))
        ;;
    staging-dispatch)
        echo "=== Running staging dispatch test ==="
        bash "$TEST_DIR/test-staging-dispatch.sh" || ((rc+=1))
        ;;
    dispatch-lands-clear)
        echo "=== Running dispatch-lands-clear test ==="
        bash "$TEST_DIR/test-dispatch-lands-clear.sh" || ((rc+=1))
        ;;
    dispatch-split)
        echo "=== Running dispatch-split test ==="
        bash "$TEST_DIR/test-dispatch-split.sh" || ((rc+=1))
        ;;
    human-active)
        echo "=== Running human-active test ==="
        bash "$TEST_DIR/test-human-active.sh" || ((rc+=1))
        ;;
    workspace-trust)
        echo "=== Running workspace-trust test ==="
        bash "$TEST_DIR/test-workspace-trust.sh" || ((rc+=1))
        ;;
    *)
        echo "FATAL: run-tests-safe.sh has no case for suite '$suite'" >&2
        exit 1
        ;;
esac
done

echo ""
echo "=== Test run complete (rc=$rc) ==="
exit $rc
