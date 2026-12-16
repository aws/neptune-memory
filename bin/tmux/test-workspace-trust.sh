#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# test-workspace-trust.sh — kiro-cli V3 workspace trust at every launcher
# (features/v3-workspace-trust-tests.md TR-S00..S10; design
# features/v3-workspace-trust.md).
#
# Runs only via run-tests-safe.sh (private tmux socket). $HOME is a temp dir
# for the whole script, so no record or slot lands in the real
# ~/.kiro or ~/.local (TR-S10 checks the real ~/.kiro tree is unchanged).
# kiro is a fake script (the template / NEPTUNE_KIRO_CMD) that writes a
# "started" marker with its physical cwd and KIRO_HOME; the dialog fake also
# prints kiro's trust-dialog strings. The refusal trigger is a record kiro
# cannot use (exit 12): '/' or a foreign-owned dir cannot be made a run dir.
set -uo pipefail  # no -e: checks capture exit codes of commands expected to fail

[ "${_TMUX_TEST_ISOLATED:-}" = "1" ] || { echo "FATAL: must run via run-tests-safe.sh" >&2; exit 1; }

PASS=0 FAIL=0 SKIP=0
check() {
  local desc="$1" ok="$2"
  if [ "$ok" = "1" ]; then echo "  ✓ $desc"; ((PASS++))
  else echo "  ✗ $desc"; ((FAIL++)); fi
}
skip() { echo "  - SKIP $1"; ((SKIP++)); }
ok() { "$@" && echo 1 || echo 0; }

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
SESSION="${TMUX_BELL_SESSION:-work}"

# --- TR-S10 baseline: the real ~/.kiro (read only) ---
REAL_HOME="$HOME"
kiro_tree_hash() {  # $1 = home; path, type, size, mtime of every entry
  [ -d "$1/.kiro" ] || { echo none; return; }
  find "$1/.kiro" -printf '%p %y %s %T@\n' 2>/dev/null | sort | sha256sum | cut -c1-16
}
REAL_KIRO_BEFORE=$(kiro_tree_hash "$REAL_HOME")

T=$(mktemp -d)
trap 'tmux kill-session -t "${SESSION}-staging-0" 2>/dev/null; rm -rf "${T:?}"' EXIT
export HOME="$T/home"
mkdir -p "$HOME/.neptune-memory" && chmod 700 "$HOME"
unset KIRO_HOME
export NEPTUNE_MEMORY_WORKSPACE="$HOME/.neptune-memory/workspace.json"
WS="$NEPTUNE_MEMORY_WORKSPACE"
RUN=$$

hsh() { python3 -c 'import hashlib,os,sys;print(hashlib.sha256(os.path.realpath(sys.argv[1]).rstrip("/").encode()).hexdigest()[:16])' "$1"; }
recdir() { printf '%s/.kiro/workspace-roots/%s' "$HOME" "$(hsh "$1")"; }
trusted() { [ "$(cat "$(recdir "$1")/permissions.yaml" 2>/dev/null)" = "$(printf 'rules: []\nworkspaceTrusted: true')" ]; }
make_unusable() {  # a record kiro cannot use: every launcher must refuse (12)
  mkdir -p "$(recdir "$1")"; chmod 700 "$HOME/.kiro" "$HOME/.kiro/workspace-roots" "$(recdir "$1")"
  printf '{{{ corrupt\n' > "$(recdir "$1")/permissions.yaml"
}
make_locked() {  # kiro's seed + a fresh foreign kiro lock: --check 0, the write 1
  mkdir -p "$(recdir "$1")"; chmod 700 "$HOME/.kiro" "$HOME/.kiro/workspace-roots" "$(recdir "$1")"
  printf 'rules: []\n' > "$(recdir "$1")/permissions.yaml"
  rmdir "$(recdir "$1")/permissions.yaml.lock" 2>/dev/null; mkdir "$(recdir "$1")/permissions.yaml.lock"
}
locked_intact() {  # the lock dir is still there and the seed unchanged
  [ -d "$(recdir "$1")/permissions.yaml.lock" ] && [ "$(cat "$(recdir "$1")/permissions.yaml")" = "rules: []" ]
}
newdir() { local d="$T/$1"; mkdir -p "$d"; printf '%s' "$d"; }
wsum() { sha256sum "$WS" | cut -c1-64; }
has_window() { tmux list-windows -t "$SESSION" -F '#{window_name}' 2>/dev/null | grep -qxF "$1"; }
wait_file() { local i; for i in $(seq 1 "${2:-40}"); do [ -e "$1" ] && return 0; sleep 0.25; done; return 1; }

# Fakes. Marker: physical cwd and KIRO_HOME as kiro would see them.
FK="$T/fake-kiro"
cat > "$FK" <<'EOF'
#!/bin/bash
printf 'cwd=%s\nkiro_home=%s\n' "$(pwd -P)" "${KIRO_HOME-<unset>}" > started
printf 'NeptuneMemory · auto · ◔ 10%%\n›  ask a question or describe a task ↵\n'
while :; do sleep 60; done
EOF
FKD="$T/fake-kiro-dialog"
cat > "$FKD" <<'EOF'
#!/bin/bash
printf 'cwd=%s\n' "$(pwd -P)" > started
printf 'Trust this workspace?\n\n  > Trust, continue\n    Don'"'"'t trust\n\n (ask a question placeholder hidden)\n'
while :; do sleep 60; done
EOF
chmod +x "$FK" "$FKD"
# pane-has-agent matches /proc/PID/comm, which is the executed file's name
# (exec -a does not change it): run the fakes through a 'kiro-cli' link to bash.
mkdir -p "$T/bin" && ln -s "$(command -v bash)" "$T/bin/kiro-cli"
KC="$T/bin/kiro-cli"

write_ws() {  # $1 = kiro template, $2 = windows JSON
  cat > "$WS" <<EOF
{"\$schema": "neptune-memory-workspace-v2", "session": "$SESSION",
 "commands": {"kiro": "$1"},
 "windows": [$2]}
EOF
}
entry() {  # label dir [extra json]
  printf '{"id": "W-%s", "label": "%s", "directory": "%s", "command": "kiro", "group": "cold", "session_id": "session/s-0123456789ab"%s}' \
    "$1" "$1" "$2" "${3:+, $3}"
}
shell_window() {  # label dir: a window at a shell prompt (agent-start precondition)
  # PS1 ends in '$' even as root (Fargate): tmux-agent-start's prompt check.
  tmux new-window -d -t "$SESSION:" -n "$1" -c "$2" "env PS1='\$ ' bash --norc --noprofile"
  sleep 0.6
}

# ---------------------------------------------------------------------------
echo "=== TR-S00: every test-*.sh is in run-tests-safe.sh all ==="
ALL_BLOCK=$(awk '/^    all\)/{f=1} f&&/^        ;;/{exit} f' "$SCRIPT_DIR/run-tests-safe.sh")
for f in "$SCRIPT_DIR"/test-*.sh; do
  b=$(basename "$f")
  case "$b" in
    test-graph-guard.sh) continue ;;  # sourced library, not a suite
    test-workspace-trust-live.sh) continue ;;  # host-only: real HOME + real kiro
  esac
  check "S00: $b in all" "$(grep -qF "/$b\"" <<<"$ALL_BLOCK" && echo 1 || echo 0)"
done

# ---------------------------------------------------------------------------
echo "=== TR-S01: tmux-window-create --start ==="
D1=$(newdir s01-refused); make_unusable "$D1"
write_ws "$FK" ""
before=$(wsum)
out=$("$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "S01r$RUN" --dir "$D1" --start 2>&1); rc=$?
check "S01: refused dir exits non-zero (rc=$rc)" "$((rc != 0))"
check "S01: refusal names workspace trust" "$(grep -q 'trust' <<<"$out" && echo 1 || echo 0)"
check "S01: refused by the pre-check's own message (no shell error first)" \
  "$(grep -q "'S01r$RUN' not created (workspace trust)" <<<"$out" && ! grep -q 'unbound variable' <<<"$out" && echo 1 || echo 0)"
check "S01: no window" "$(has_window "S01r$RUN" && echo 0 || echo 1)"
check "S01: workspace.json unchanged" "$([ "$(wsum)" = "$before" ] && echo 1 || echo 0)"
sleep 1
check "S01: kiro not started" "$([ ! -e "$D1/started" ] && echo 1 || echo 0)"
# a --dir that does not exist yet is pre-checked too. Its
# parent is group-writable (an unsafe ancestor), so trust is refused before
# graph registration, the window or the entry; the components created for
# the check are removed again.
D1p=$(newdir s01-gw-parent); chmod 0775 "$D1p"
D1m="$D1p/new/agent"
before=$(wsum)
out=$("$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "S01m$RUN" --dir "$D1m" --start 2>&1); rc=$?
check "S01m: missing dir under unsafe parent exits non-zero (rc=$rc)" "$((rc != 0))"
check "S01m: refused by the trust pre-check (not a later step)" \
  "$(grep -q "'S01m$RUN' not created (workspace trust)" <<<"$out" && echo 1 || echo 0)"
check "S01m: no window" "$(has_window "S01m$RUN" && echo 0 || echo 1)"
check "S01m: workspace.json unchanged" "$([ "$(wsum)" = "$before" ] && echo 1 || echo 0)"
check "S01m: created components removed, parent kept" \
  "$([ ! -e "$D1p/new" ] && [ -d "$D1p" ] && echo 1 || echo 0)"
if [ "${_TMUX_TEST_GRAPH:-0}" = "1" ]; then
  D1n=$(newdir s01-ok)
  "$SCRIPT_DIR/tmux-window-create" ${NM_TEST_PARENT_SCOPE:+--parent-scope "$NM_TEST_PARENT_SCOPE"} --label "S01n$RUN" --dir "$D1n" --start >/dev/null 2>&1; rc=$?
  check "S01: normal dir exits 0 (rc=$rc)" "$((rc == 0))"
  check "S01: normal dir record written" "$(ok trusted "$D1n")"
  check "S01: normal dir kiro started" "$(ok wait_file "$D1n/started")"
  tmux kill-window -t "$SESSION:=S01n$RUN" 2>/dev/null
else
  skip "S01 normal start: tmux-window-create registers in the graph; no local test graph"
fi

# ---------------------------------------------------------------------------
echo "=== TR-S02: tmux-window-resume ==="
D2=$(newdir s02-refused); make_unusable "$D2"
write_ws "$FK" "$(entry "S02$RUN" "$D2" '"parked": true, "resume_id": "abc-123", "agent_iri": "actor/AG-0123abcd"')"
before=$(wsum)
"$SCRIPT_DIR/tmux-window-resume" "S02$RUN" >/dev/null 2>&1; rc=$?
check "S02: refused dir exits non-zero (rc=$rc)" "$((rc != 0))"
check "S02: no window" "$(has_window "S02$RUN" && echo 0 || echo 1)"
check "S02: workspace.json unchanged (parked kept)" "$([ "$(wsum)" = "$before" ] && [ "$(jq -r '.windows[0].parked' "$WS")" = true ] && echo 1 || echo 0)"
check "S02: kiro not started" "$([ ! -e "$D2/started" ] && echo 1 || echo 0)"

# ---------------------------------------------------------------------------
echo "=== TR-S03: tmux-agent-start; tmux-rolling-restart ==="
D3r=$(newdir s03-refused); make_unusable "$D3r"
write_ws "$FK" "$(entry "S03r$RUN" "$D3r")"
shell_window "S03r$RUN" "$T"
before=$(wsum)
"$SCRIPT_DIR/tmux-agent-start" "S03r$RUN" --timeout 10 >/dev/null 2>&1; rc=$?
check "S03: refused dir exits non-zero (rc=$rc)" "$((rc != 0))"
check "S03: refused: workspace.json unchanged" "$([ "$(wsum)" = "$before" ] && echo 1 || echo 0)"
sleep 1
check "S03: refused: kiro not started" "$([ ! -e "$D3r/started" ] && echo 1 || echo 0)"
tmux kill-window -t "$SESSION:=S03r$RUN" 2>/dev/null

D3=$(newdir s03-ok)
write_ws "$FK" "$(entry "S03$RUN" "$D3")"
shell_window "S03$RUN" "$T"
out=$("$SCRIPT_DIR/tmux-agent-start" "S03$RUN" --timeout 15 2>&1); rc=$?
((rc == 0)) || printf '    agent-start output: %s\n' "$(tail -5 <<<"$out")"
check "S03: normal dir exits 0 (rc=$rc)" "$((rc == 0))"
check "S03: normal dir record written" "$(ok trusted "$D3")"
check "S03: normal dir kiro started" "$(ok wait_file "$D3/started")"
tmux kill-window -t "$SESSION:=S03$RUN" 2>/dev/null

# Rolling restart must write the record before checkpoint and tmux-agent-stop
# (design 6.2). Behaviour: a copy of the script beside stub lifecycle scripts
# that record their calls; a refused dir, a dir-less entry, a normal one, and
# a held-lock dir whose write fails although --check passes.
RRB="$T/rrbin"; mkdir -p "$RRB"
cp "$SCRIPT_DIR/tmux-rolling-restart" "$SCRIPT_DIR/lib-staging-check.sh" \
   "$SCRIPT_DIR/lib-pane-idle.sh" "$SCRIPT_DIR/nm-run-state" "$RRB/"
for s in tmux-agent-checkpoint tmux-agent-stop tmux-agent-start tmux-agent-restore; do
  printf '#!/bin/bash\necho "%s $*" >> "%s/rr-calls"\n' "$s" "$T" > "$RRB/$s"; chmod +x "$RRB/$s"
done
mkdir -p "$HOME/.config/git"
printf 'checkpoint-*.json\ntmux-scrape-*.txt\nprompt-text-*.txt\n' > "$HOME/.config/git/ignore"
D3rr=$(newdir s03-rr-refused); make_unusable "$D3rr"
D3ro=$(newdir s03-rr-ok)
D3rl=$(newdir s03-rr-locked)  # --check passes, the write fails (held kiro lock)
write_ws "$FK" "$(entry "RRr$RUN" "$D3rr"), $(entry "RRo$RUN" "$D3ro"), $(entry "RRe$RUN" ""), $(entry "RRl$RUN" "$D3rl")"
D3re=$(newdir s03-rr-nodir)  # the dir-less entry's window cwd
for w in "RRr$RUN:$D3rr" "RRo$RUN:$D3ro" "RRe$RUN:$D3re" "RRl$RUN:$D3rl"; do
  tmux new-window -d -t "$SESSION:" -n "${w%%:*}" -c "${w#*:}" "exec $KC $FK"
done
sleep 1.5
make_locked "$D3rl"  # fresh lock (kiro breaks one older than 10 s)
out=$(XDG_CONFIG_HOME= "$RRB/tmux-rolling-restart" --yes --stagger 0 2>&1); rc=$?
calls=$(cat "$T/rr-calls" 2>/dev/null)
check "S03: rolling-restart: refused agent never checkpointed or stopped" \
  "$(grep -qE "^tmux-agent-(checkpoint|stop) RRr$RUN( |\$)" <<<"$calls" && echo 0 || echo 1)"
check "S03: rolling-restart: refusal reported (SKIPPED: workspace trust)" \
  "$(grep -q 'SKIPPED: workspace trust cannot be granted' <<<"$out" && echo 1 || echo 0)"
check "S03: rolling-restart: dir-less entry skipped, never stopped" \
  "$(grep -qE "^tmux-agent-(checkpoint|stop) RRe$RUN( |\$)" <<<"$calls" && echo 0 || echo 1)"
check "S03: rolling-restart: normal agent checkpointed, stopped, started (control)" \
  "$(grep -qE "^tmux-agent-stop RRo$RUN" <<<"$calls" && grep -qE "^tmux-agent-start RRo$RUN" <<<"$calls" && echo 1 || echo 0)"
check "S03: rolling-restart: grant fails after --check would pass (held lock): never checkpointed or stopped" \
  "$(grep -qE "^tmux-agent-(checkpoint|stop) RRl$RUN( |\$)" <<<"$calls" && echo 0 || echo 1)"
check "S03: rolling-restart: held-lock failure reported" \
  "$(grep -q 'SKIPPED: workspace trust record not written' <<<"$out" && echo 1 || echo 0)"
check "S03: rolling-restart: record written for the normal agent before its stop" "$(ok trusted "$D3ro")"
for w in RRr RRo RRe RRl; do tmux kill-window -t "$SESSION:=$w$RUN" 2>/dev/null; done

# ---------------------------------------------------------------------------
echo "=== TR-S04: tmux-setup-v3.sh ==="
# tmux-setup-v3.sh prepends /usr/local/bin to PATH, so it bypasses the
# run-tests-safe.sh shim and talks to the DEFAULT socket under $TMUX_TMPDIR.
# The harness points TMUX_TMPDIR at its private dir, so that server is
# private too; query it the same way. Refuse to run if that is not so.
SETUP_TMUX() { env PATH="/usr/local/bin:$HOME/.local/bin${NEPTUNE_MEMORY_EXTRA_PATH:+:$NEPTUNE_MEMORY_EXTRA_PATH}:$PATH" bash -c 'exec tmux "$@"' _ "$@"; }
case "${TMUX_TMPDIR:-}" in
  ""|/tmp|/tmp/) skip "S04: TMUX_TMPDIR is not private; tmux-setup-v3.sh would reach the real server" ;;
  *)
SETUP_SESSION="trustsetup$RUN"
D4r=$(newdir s04-refused); make_unusable "$D4r"
D4=$(newdir s04-ok)
cat > "$WS" <<EOF
{"\$schema": "neptune-memory-workspace-v2", "session": "$SETUP_SESSION",
 "commands": {"kiro": "$FK"}, "bell": {"enabled": false},
 "windows": [$(entry "S04r$RUN" "$D4r"), $(entry "S04$RUN" "$D4")]}
EOF
# A holder session first, so setup's new panes run a plain bash (a login
# shell under a temp HOME may start a first-run wizard that eats the paste).
SETUP_TMUX new-session -d -s "hold$RUN" "sleep 600"
SETUP_TMUX set-option -g default-command "bash --norc --noprofile"
out=$(KIRO_DELAY=0 bash "$SCRIPT_DIR/tmux-setup-v3.sh" 2>&1); rc=$?
check "S04: setup ran (rc=$rc)" "$((rc == 0))"
check "S04: session created on the (private) server setup uses" "$(SETUP_TMUX has-session -t "=$SETUP_SESSION" 2>/dev/null && echo 1 || echo 0)"
check "S04: normal window started" "$(ok wait_file "$D4/started")"
check "S04: normal window record written" "$(ok trusted "$D4")"
check "S04: refused window: kiro not started" "$([ ! -e "$D4r/started" ] && echo 1 || echo 0)"
check "S04: refused window reported" "$(grep -q "S04r$RUN" <<<"$out" && grep -q 'trust' <<<"$out" && echo 1 || echo 0)"
SETUP_TMUX kill-session -t "=$SETUP_SESSION" 2>/dev/null
SETUP_TMUX kill-session -t "=hold$RUN" 2>/dev/null
  ;;
esac
if grep -qE '^[^#]*exec .*tmux-setup-v3' "$SCRIPT_DIR/tmux-setup"; then
  check "S04: legacy tmux-setup execs tmux-setup-v3.sh" 1
else
  skip "S04 legacy tmux-setup -> exec tmux-setup-v3.sh: not done (design decision 3, open: owner question)"
fi

# NEPTUNE_MEMORY_EXTRA_PATH (edition hooks v4, E5): the generic setting that
# replaces a hard-coded install dir. Pure text: the script's own PATH line
# and install_cron run with a crontab function, so no tmux and no real cron.
_S04_PATH_LINE=$(grep -m1 '^export PATH=' "$SCRIPT_DIR/tmux-setup-v3.sh")
s04_env() {  # $1 = NEPTUNE_MEMORY_EXTRA_PATH or empty; one argv word per variable
  S04_ENV=(HOME=/h PATH=/usr/bin:/bin)
  [ -n "$1" ] && S04_ENV+=("NEPTUNE_MEMORY_EXTRA_PATH=$1")
  return 0
}
s04_path() { s04_env "${1:-}"; S04_ENV[1]=PATH=/usr/bin
  env -i "${S04_ENV[@]}" "$BASH" -c "$_S04_PATH_LINE"'; printf %s "$PATH"'; }
check "S04x: no extra dirs without the setting" \
  "$([ "$(s04_path)" = "/usr/local/bin:/h/.local/bin:/usr/bin" ] && echo 1 || echo 0)"
check "S04x: extra dirs go after ~/.local/bin, before the inherited PATH" \
  "$([ "$(s04_path /opt/a:/opt/b)" = "/usr/local/bin:/h/.local/bin:/opt/a:/opt/b:/usr/bin" ] && echo 1 || echo 0)"
check "S04x: the script names no install dir of its own" \
  "$(grep -v '^#' "$SCRIPT_DIR/tmux-setup-v3.sh" | grep -qE '\$HOME/\.[a-z]+/bin:\$PATH|/\.[a-z]+box/' && echo 0 || echo 1)"
_S04_CRON_FN=$(sed -n '/^install_cron() {$/,/^}$/p' "$SCRIPT_DIR/tmux-setup-v3.sh")
s04_cron() {  # $1 = NEPTUNE_MEMORY_EXTRA_PATH or empty; prints the @reboot line
  local out="$T/s04-cron.$RANDOM"
  s04_env "${1:-}"
  env -i "${S04_ENV[@]}" OUT="$out" "$BASH" -c '
    BELL_ENABLED=true BELL_INTERVAL=15
    crontab() { if [ "$1" = "-l" ]; then return 1; fi; cp "$1" "$OUT"; }
    '"$_S04_CRON_FN"'
    install_cron >/dev/null 2>"$OUT.err"' && grep '^@reboot' "$out"
}
check "S04x: @reboot line carries a valid setting" \
  "$(s04_cron /opt/a:/opt/b | grep -qF '&& NEPTUNE_MEMORY_EXTRA_PATH=/opt/a:/opt/b "/h/.tmux-setup.sh"' && echo 1 || echo 0)"
check "S04x: @reboot line has no setting when unset" \
  "$(s04_cron '' | grep -q 'NEPTUNE_MEMORY_EXTRA_PATH' && echo 0 || echo 1)"
for _bad in '/opt/a;id' '/opt/a b' '/opt/a::/opt/b' 'rel/dir' '~/x' '/opt/$(id)'; do
  check "S04x: @reboot line refuses '$_bad'" \
    "$(s04_cron "$_bad" | grep -q 'NEPTUNE_MEMORY_EXTRA_PATH' && echo 0 || echo 1)"
done
# bin/tmux/install writes its own @reboot line; it must carry the setting the
# same way install_cron does. Pure text: its Step 3 block runs with a crontab
# function and stub info/warn, so no real cron.
_S04_INSTALL_CRON=$(sed -n '/^# --- Step 3: Cron jobs/,/^# --- Tag existing windows/p' "$SCRIPT_DIR/install")
s04_install_cron() {  # $1 = NEPTUNE_MEMORY_EXTRA_PATH or empty; prints the @reboot line
  local out="$T/s04-install-cron.$RANDOM"
  s04_env "${1:-}"
  env -i "${S04_ENV[@]}" OUT="$out" CONFIG_DIR="$T" "$BASH" -c '
    DO_CRON=1 BIN_DIR=/h/.neptune-memory/bin WORKSPACE_JSON=/nonexistent
    info() { :; }; warn() { printf "%s\n" "$1" >&2; }
    crontab() { if [ "$1" = "-l" ]; then return 1; fi; cp "$1" "$OUT"; }
    '"$_S04_INSTALL_CRON"'
    ' >/dev/null 2>"$out.err" && grep '^@reboot' "$out"
  [ -z "${S04_SHOW_ERR:-}" ] || cat "$out.err"
}
check "S04x: install's @reboot line carries a valid setting" \
  "$(s04_install_cron /opt/a:/opt/b | grep -qF '&& NEPTUNE_MEMORY_EXTRA_PATH=/opt/a:/opt/b "/h/.tmux-setup.sh"' && echo 1 || echo 0)"
check "S04x: install's @reboot line has no setting when unset" \
  "$(s04_install_cron '' | grep -q '^@reboot.*tmux-setup.sh' && ! s04_install_cron '' | grep -q 'NEPTUNE_MEMORY_EXTRA_PATH' && echo 1 || echo 0)"
for _bad in '/opt/a;id' '/opt/a b' '/opt/a::/opt/b' 'rel/dir' '~/x' '/opt/$(id)'; do
  check "S04x: install's @reboot line refuses '$_bad'" \
    "$(s04_install_cron "$_bad" | grep -q '^@reboot.*tmux-setup.sh' && ! s04_install_cron "$_bad" | grep -q 'NEPTUNE_MEMORY_EXTRA_PATH' && echo 1 || echo 0)"
done
check "S04x: install warns when it leaves the setting out" \
  "$(S04_SHOW_ERR=1 s04_install_cron 'rel/dir' | grep -q 'NEPTUNE_MEMORY_EXTRA_PATH is not a colon-separated list' && echo 1 || echo 0)"

# ---------------------------------------------------------------------------
echo "=== TR-S05 / S07: parked dispatch ==="
export NEPTUNE_GRAPH_ID="${NEPTUNE_GRAPH_ID:-local}" NEPTUNE_DISPATCH_ENGINE=v2
export NEPTUNE_DISPATCH_SESSION_ID="session/s-0123456789ab"
slots() { find "$HOME/.local/share/neptune-memory/dispatch" -path '*staging/slot-*' 2>/dev/null | wc -l; }
D5=$(newdir s05-refused); make_unusable "$D5"
mkdir -p "$D5/.kiro/agents"
printf '{"mcpServers": {"neptune-memory": {"env": {}}}}\n' > "$D5/.kiro/agents/NeptuneMemory.json"
cfg_before=$(sha256sum "$D5/.kiro/agents/NeptuneMemory.json")
write_ws "$FK" "$(entry "S05$RUN" "$D5" '"parked": true')"
err=$(NEPTUNE_KIRO_CMD="exec -a kiro-cli $FK" timeout 60 "$SCRIPT_DIR/tmux-dispatch-task" --label "S05$RUN" \
  --task T-0000a005 --session "$SESSION" --parked --agent-dir "$D5" 2>&1 >/dev/null); rc=$?
check "S05: refused parked dispatch exits 7 (rc=$rc)" "$((rc == 7))"
check "S05: first Error: line names workspace trust" "$(grep -m1 '^Error: ' <<<"$err" | grep -q 'workspace trust' && echo 1 || echo 0)"
check "S05: agent config not rewritten" "$([ "$(sha256sum "$D5/.kiro/agents/NeptuneMemory.json")" = "$cfg_before" ] && echo 1 || echo 0)"
check "S05: no staging slot left" "$([ "$(slots)" = 0 ] && echo 1 || echo 0)"
check "S05: no session file written" "$([ ! -e "$D5/neptune-memory-state/session-id" ] && echo 1 || echo 0)"
check "S05: kiro not started" "$([ ! -e "$D5/started" ] && echo 1 || echo 0)"
tmux kill-session -t "${SESSION}-staging-0" 2>/dev/null

D7=$(newdir s07-dialog)
write_ws "$FK" "$(entry "S07$RUN" "$D7" '"parked": true')"
start=$(date +%s)
err=$(NEPTUNE_KIRO_CMD="exec -a kiro-cli $FKD" timeout 90 "$SCRIPT_DIR/tmux-dispatch-task" --label "S07$RUN" \
  --task T-0000a007 --session "$SESSION" --parked --agent-dir "$D7" 2>&1 >/dev/null); rc=$?
check "S07: parked dispatch at dialog exits 7 (rc=$rc, $(( $(date +%s) - start ))s)" "$((rc == 7))"
check "S07: record was written before launch" "$(ok trusted "$D7")"
check "S07: report says the format may have changed" "$(grep -q 'format may have changed' <<<"$err" && echo 1 || echo 0)"
check "S07: staging pane cleaned up" "$(tmux list-windows -t "${SESSION}-staging-0" -F '#{window_name}' 2>/dev/null | grep -q "parked-S07$RUN" && echo 0 || echo 1)"
check "S07: no staging slot left" "$([ "$(slots)" = 0 ] && echo 1 || echo 0)"
tmux kill-session -t "${SESSION}-staging-0" 2>/dev/null

echo "=== TR-S07: tmux-agent-start at the dialog ==="
D7a=$(newdir s07-start)
write_ws "$FKD" "$(entry "S07a$RUN" "$D7a")"
shell_window "S07a$RUN" "$T"
"$SCRIPT_DIR/tmux-agent-start" "S07a$RUN" --timeout 15 >/dev/null 2>&1; rc=$?
check "S07: agent-start at dialog exits 7 (rc=$rc)" "$((rc == 7))"
tmux kill-window -t "$SESSION:=S07a$RUN" 2>/dev/null

echo "=== c3 H3: --check passes but the grant fails (held kiro lock) ==="
DL=$(newdir h3-start); make_locked "$DL"
check "H3: fixture: --check 0" "$("$SCRIPT_DIR/nm-run-state" workspace-trust --dir "$DL" --check >/dev/null 2>&1 && echo 1 || echo 0)"
write_ws "$FK" "$(entry "H3a$RUN" "$DL")"
shell_window "H3a$RUN" "$T"
out=$("$SCRIPT_DIR/tmux-agent-start" "H3a$RUN" --timeout 10 2>&1); rc=$?
check "H3: agent-start with failing grant exits non-zero (rc=$rc)" "$((rc != 0))"
check "H3: agent-start reports the grant failure" "$(grep -q 'workspace trust not granted' <<<"$out" && echo 1 || echo 0)"
sleep 1
check "H3: agent-start: kiro not started" "$([ ! -e "$DL/started" ] && echo 1 || echo 0)"
check "H3: agent-start: foreign lock kept, record unchanged" "$(ok locked_intact "$DL")"
tmux kill-window -t "$SESSION:=H3a$RUN" 2>/dev/null

DLp=$(newdir h3-parked); make_locked "$DLp"
write_ws "$FK" "$(entry "H3p$RUN" "$DLp" '"parked": true')"
err=$(NEPTUNE_KIRO_CMD="exec $KC $FK" timeout 60 "$SCRIPT_DIR/tmux-dispatch-task" --label "H3p$RUN" \
  --task T-0000a0b3 --session "$SESSION" --parked --agent-dir "$DLp" 2>&1 >/dev/null); rc=$?
check "H3: parked dispatch with a held kiro lock exits 1, not the trust refusal 7 (rc=$rc)" "$((rc == 1))"
check "H3: parked: first Error: line names workspace trust" "$(grep -m1 '^Error: ' <<<"$err" | grep -q 'workspace trust' && echo 1 || echo 0)"
sleep 1
check "H3: parked: kiro not started" "$([ ! -e "$DLp/started" ] && echo 1 || echo 0)"
check "H3: parked: foreign lock kept, record unchanged" "$(ok locked_intact "$DLp")"
check "H3: parked: no staging slot left" "$([ "$(slots)" = 0 ] && echo 1 || echo 0)"
tmux kill-session -t "${SESSION}-staging-0" 2>/dev/null

echo "=== c3 M3: launch in \$HOME answers the dialog exactly once ==="
# The fake shows the dialog until an Enter, then the ready prompt. It logs
# D for an Enter at the dialog, B for a bare Enter at the prompt (a second
# answer), T for an Enter after typed text (the dispatched task).
FKH="$T/fake-kiro-home"
# Logs go under $T (baked in): the pane's HOME is the tmux server's, not ours.
printf '#!/bin/bash\nlog=%q/home-enters.$1\n' "$T" > "$FKH"
cat >> "$FKH" <<'EOF'
: > "$log"
printf 'Trust this workspace?\n\n  > Trust, continue\n    Don'"'"'t trust\n'
st=dialog buf=""
while IFS= read -rsn1 k; do
  if [ -n "$k" ]; then buf="$buf$k"; continue; fi
  if [ "$st" = dialog ]; then echo D >> "$log"; st=prompt
    printf '\033[2J\033[HNeptuneMemory · auto · ◔ 10%%\n›  ask a question or describe a task ↵\n'
  elif [ -z "$buf" ]; then echo B >> "$log"
  else echo T >> "$log"; fi
  buf=""
done
EOF
chmod +x "$FKH"
write_ws "$KC $FKH start" "$(entry "M3a$RUN" "$HOME")"
shell_window "M3a$RUN" "$HOME"
out=$("$SCRIPT_DIR/tmux-agent-start" "M3a$RUN" --timeout 20 2>&1); rc=$?
check "M3: agent-start in \$HOME exits 0 (rc=$rc)" "$((rc == 0))"
check "M3: agent-start: exactly one Enter at the dialog, no second answer ($(tr -d '\n' < "$T/home-enters.start" 2>/dev/null))" \
  "$([ "$(tr -d '\n' < "$T/home-enters.start" 2>/dev/null)" = D ] && echo 1 || echo 0)"
check "M3: agent-start: no record for \$HOME" "$([ ! -e "$(recdir "$HOME")" ] && echo 1 || echo 0)"
tmux kill-window -t "$SESSION:=M3a$RUN" 2>/dev/null

write_ws "$FK" "$(entry "M3p$RUN" "$HOME" '"parked": true')"
err=$(NEPTUNE_KIRO_CMD="exec $KC $FKH parked" timeout 90 "$SCRIPT_DIR/tmux-dispatch-task" --label "M3p$RUN" \
  --task T-0000a0c3 --session "$SESSION" --parked --agent-dir "$HOME" 2>&1 >/dev/null); rc=$?
sleep 1
log=$(tr -d '\n' < "$T/home-enters.parked" 2>/dev/null)
check "M3: parked dispatch in \$HOME exits 0 (rc=$rc)" "$((rc == 0))"
check "M3: parked: exactly one Enter at the dialog, then only the task ($log)" "$([ "$log" = DT ] && echo 1 || echo 0)"
tmux kill-session -t "${SESSION}-staging-0" 2>/dev/null
tmux kill-window -t "$SESSION:=M3p$RUN" 2>/dev/null
rm -rf -- "${HOME:?}/.local/share/neptune-memory/dispatch"  # under the temp HOME: this test's slot

# ---------------------------------------------------------------------------
echo "=== TR-S06 / S07: live dispatch ==="
D6=$(newdir s06-live)
write_ws "$FK" "$(entry "S06$RUN" "$D6")"
tmux new-window -d -t "$SESSION:" -n "S06$RUN" -c "$D6" "exec $KC $FKD"
sleep 1.5
"$SCRIPT_DIR/tmux-dispatch-task" --label "S06$RUN" --task T-0000a006 --session "$SESSION" >/dev/null 2>&1; rc=$?
check "S07: live dispatch at dialog exits 7, not 5 (rc=$rc)" "$((rc == 7))"
check "S06: live dispatch writes no record" "$([ ! -e "$(recdir "$D6")" ] && echo 1 || echo 0)"
check "S06: no keys sent to the dialog pane" "$(tmux capture-pane -p -t "$SESSION:=S06$RUN" | grep -q 'T-0000a006' && echo 0 || echo 1)"
# c3 H4: live dispatch to a READY pane (past every readiness check) writes
# no record either.
D6r=$(newdir s06-ready)
write_ws "$FK" "$(entry "S06r$RUN" "$D6r")"
tmux new-window -d -t "$SESSION:" -n "S06r$RUN" -c "$D6r" "exec $KC $FK"
sleep 1.5
timeout 90 "$SCRIPT_DIR/tmux-dispatch-task" --label "S06r$RUN" --task T-0000a0d6 --session "$SESSION" >/dev/null 2>&1; rc=$?
check "H4: live dispatch to a ready pane ran (rc=$rc, 0 or 6)" "$( ((rc == 0 || rc == 6)) && echo 1 || echo 0)"
check "H4: live dispatch to a ready pane writes no record" "$([ ! -e "$(recdir "$D6r")" ] && echo 1 || echo 0)"
tmux kill-session -t "${SESSION}-staging-0" 2>/dev/null
tmux kill-window -t "$SESSION:=S06r$RUN" 2>/dev/null
rm -rf -- "${HOME:?}/.local/share/neptune-memory/dispatch"  # under the temp HOME: this test's slot
check "S06: headless worker (--no-interactive) never calls the writer" \
  "$(grep -lE 'workspace-trust' "$REPO_ROOT/bin/worker-loop" >/dev/null 2>&1 && echo 0 || echo 1)"

# ---------------------------------------------------------------------------
echo "=== TR-S08: key senders refuse a dialog pane ==="
D8=$(newdir s08)
: > "$D8/checkpoint-20261021T000000Z.json"
FKR="$T/fake-kiro-restore"  # dialog plus the idle words restore waits for
printf '#!/bin/bash\nprintf "Trust this workspace?\\n  Trust, continue\\n  Don'"'"'t trust\\n›  ask a question or describe a task ↵\\n"\nexec sleep 600\n' > "$FKR"
chmod +x "$FKR"
tmux new-window -d -t "$SESSION:" -n "S08$RUN" -c "$D8" "exec $KC $FKR"
sleep 1
out=$(IDLE_TIMEOUT=10 "$SCRIPT_DIR/tmux-agent-restore" "S08$RUN" 2>&1); rc=$?
check "S08: restore refuses (rc=$rc)" "$( ((rc != 0)) && grep -q 'trust' <<<"$out" && echo 1 || echo 0)"
check "S08: restore sent no /chat load" "$(tmux capture-pane -p -t "$SESSION:=S08$RUN" | grep -q '/chat load' && echo 0 || echo 1)"
write_ws "$FK" "$(entry "S08$RUN" "$D8")"
out=$("$SCRIPT_DIR/tmux-agent-checkpoint" "S08$RUN" --datetime 2026-10-21T0000Z 2>&1); rc=$?
check "S08: checkpoint refuses the dialog pane (rc=$rc)" "$( ((rc != 0)) && grep -q 'trust' <<<"$out" && echo 1 || echo 0)"
check "S08: checkpoint sent no /chat save" "$(tmux capture-pane -p -t "$SESSION:=S08$RUN" | grep -q '/chat save' && echo 0 || echo 1)"
tmux kill-window -t "$SESSION:=S08$RUN" 2>/dev/null

# ---------------------------------------------------------------------------
echo "=== TR-S09: same directory, same policy home ==="
D9=$(newdir s09-real); ln -s "$D9" "$T/s09-link"
write_ws "$FK" "$(entry "S09$RUN" "$T/s09-link")"
shell_window "S09$RUN" "$T"
"$SCRIPT_DIR/tmux-agent-start" "S09$RUN" --timeout 15 >/dev/null 2>&1; rc=$?
check "S09: symlinked dir starts (rc=$rc)" "$((rc == 0))"
check "S09: record is for the realpath" "$(ok trusted "$D9")"
check "S09: kiro runs in the hashed realpath" "$(grep -qxF "cwd=$(realpath "$D9")" "$D9/started" 2>/dev/null && echo 1 || echo 0)"
tmux kill-window -t "$SESSION:=S09$RUN" 2>/dev/null


D9k=$(newdir s09-kh); mkdir -p "$T/kh-parent"; chmod 700 "$T/kh-parent"
write_ws "$FK" "$(entry "S09k$RUN" "$D9k")"
shell_window "S09k$RUN" "$T"
KIRO_HOME="$T/kh-parent/kh" "$SCRIPT_DIR/tmux-agent-start" "S09k$RUN" --timeout 15 >/dev/null 2>&1; rc=$?
check "S09: KIRO_HOME launch: record under that KIRO_HOME (rc=$rc)" "$([ -f "$T/kh-parent/kh/workspace-roots/$(hsh "$D9k")/permissions.yaml" ] && echo 1 || echo 0)"
# KIRO_HOME is not pinned in the pasted command (design 6.3): a pane whose
# KIRO_HOME differs from the launcher's is caught by the dialog check.
tmux kill-window -t "$SESSION:=S09k$RUN" 2>/dev/null

# ---------------------------------------------------------------------------
echo "=== TR-S10: real ~/.kiro unchanged ==="
# The real ~/.kiro is live (the user's agents write sessions there), so the
# hard check is that no record exists there for any directory this script
# trusted; a change anywhere else in the tree is reported, not failed.
leak=0
for d in "$T"/s*; do
  [ -d "$d" ] || continue
  [ -e "$REAL_HOME/.kiro/workspace-roots/$(hsh "$d")" ] && { echo "    leaked record for $d"; leak=1; }
done
check "S10: no record under the real ~/.kiro for any test dir" "$((leak == 0))"
[ "$(kiro_tree_hash "$REAL_HOME")" = "$REAL_KIRO_BEFORE" ] || echo "    note: real ~/.kiro changed during the run (live agents); no test record found there"

echo ""
echo "=== Results: $PASS passed, $FAIL failed, $SKIP skipped ==="
[ "$FAIL" -eq 0 ]
