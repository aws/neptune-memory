# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Context level captured at park/stop.

tmux-window-park and tmux-agent-stop type /context into the idle agent before
/quit, store the level in per-agent state under XDG_STATE_HOME (never in
workspace.json), then park or stop as before: the existing idle check runs
again before /quit. A real tmux server on a private socket; fake kiros print
the real kiro-cli screens (fixtures measured on kiro-cli 2.37.1, 3.0.0, 3.1.0).
"""
import json
import os
import shutil
import stat
import subprocess
import time

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "bin", "tmux")
TOOL = os.path.join(BIN, "nm-agent-context")
FIX = os.path.join(REPO, "test", "fixtures", "kiro-context")
SESSION = "ctxtest"
RID = "12345678-abcd-ef01-2345-6789abcdef01"
VERSIONS = ("2.37.1", "3.0.0", "3.1.0")
# What each fixture's /context panel shows (total %, agent files %, tools %).
MEASURED = {"2.37.1": (6, 5.2, 1.1), "3.0.0": (6, 5.2, 1.1), "3.1.0": (10, 8.4, 1.1)}

needs_tmux = pytest.mark.skipif(not (shutil.which("tmux") and shutil.which("jq")),
                                reason="needs tmux and jq")

IDLE = "›  ask a question or describe a task ↵"
STATUS = "NeptuneMemory · claude-opus-5.5 · low · ◑ 33%"

# Real kiro: /context draws the panel, Escape closes it back to the idle line
# (a canonical-mode tty: the Escape byte is then erased by park's C-u).
GOOD = f"""#!/bin/bash
stty -echo  # kiro's TUI never echoes keys (an echoed ^[ would sit under the prompt)
log="$1"
echo "{STATUS}"
echo "{IDLE}"
while IFS= read -r line; do
  echo "$line" >> "$log"
  case "$line" in
    *"/quit"*) break ;;
    *"/context"*)
      clear
      echo " Current context window:"
      echo " ████████████████ 41% context used"
      echo "  Agent files 3.9%   Tools 2.2%   Kiro responses 33.6%   Your prompts 0.5%"
      echo " esc to close"
      sleep 1
      clear
      echo "{STATUS}"
      echo "{IDLE}" ;;
    *) echo "{IDLE}" ;;
  esac
done
echo "Resume with: kiro-cli --resume-id {RID}"
exec bash --norc --noprofile
"""

# The panel never closes: the input line is gone, Escape does nothing.
STUCK = f"""#!/bin/bash
stty -echo
log="$1"
echo "{STATUS}"
echo "{IDLE}"
IFS= read -r line; echo "$line" >> "$log"
echo " Current context window:"
echo " ████ 41% context used"
echo " esc to close"
while IFS= read -r line; do echo "$line" >> "$log"; done
"""

# A kiro without /context: the command changes nothing on screen.
NOCMD = f"""#!/bin/bash
stty -echo
log="$1"
echo "{STATUS}"
echo "{IDLE}"
while IFS= read -r line; do
  echo "$line" >> "$log"
  case "$line" in *"/quit"*) break ;; esac
  echo "{IDLE}"
done
echo "Resume with: kiro-cli --resume-id {RID}"
exec bash --norc --noprofile
"""


def _tool(env, *args, stdin=None):
    return subprocess.run([TOOL, *args], env=env, input=stdin, capture_output=True, text=True)


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "home"
    (home / ".neptune-memory").mkdir(parents=True)
    (tmp_path / "tmux").mkdir(mode=0o700)
    ws = home / ".neptune-memory" / "workspace.json"
    ws.write_text(json.dumps({"session": SESSION, "windows": []}))
    e = {**os.environ, "HOME": str(home), "TMUX_TMPDIR": str(tmp_path / "tmux"),
         "XDG_STATE_HOME": str(tmp_path / "state"),
         "TMUX_BELL_SESSION": SESSION, "NEPTUNE_MEMORY_WORKSPACE": str(ws)}
    e.pop("TMUX", None)
    yield e, ws, tmp_path


@pytest.fixture
def tmux_env(env):
    e, ws, tmp = env
    subprocess.run(["tmux", "new-session", "-d", "-s", SESSION, "-x", "200", "-y", "50",
                    "-n", "boot", "bash --norc --noprofile"], env=e, check=True)
    yield env
    subprocess.run(["tmux", "kill-server"], env=e)


def _agent(env, label, script):
    e, ws, tmp = env
    fake = tmp / f"fake-{label}"
    fake.write_text(script)
    fake.chmod(0o755)
    log = tmp / f"input-{label}.log"
    ws.write_text(json.dumps({"session": SESSION, "windows": [
        {"id": f"W-{label}", "label": label, "directory": str(tmp)}]}))
    subprocess.run(["tmux", "new-window", "-d", "-t", SESSION, "-n", label,
                    f"{fake} {log}"], env=e, check=True)
    for _ in range(50):
        out = subprocess.run(["tmux", "capture-pane", "-p", "-t", f"{SESSION}:={label}"],
                             env=e, capture_output=True, text=True).stdout
        if IDLE in out:
            return log
        time.sleep(0.1)
    raise AssertionError(f"fake agent {label} did not render")


def _record(env, wid):
    p = os.path.join(env[0]["XDG_STATE_HOME"], "nm-agent-context", f"{wid}.json")
    return json.load(open(p)) if os.path.exists(p) else None


# --- parse: the screens measured on each kiro-cli version in use ---

@pytest.mark.parametrize("ver", VERSIONS)
def test_parse_measured_panel(env, ver):
    r = _tool(env[0], "parse", "--pre", f"{FIX}/{ver}-idle.txt", "--panel", f"{FIX}/{ver}-panel.txt")
    assert r.returncode == 0, r.stderr
    rec = json.loads(r.stdout)
    total, files, tools = MEASURED[ver]
    assert rec == {"total_pct": total, "agent_files_pct": files, "tools_pct": tools,
                   "responses_pct": 0.0, "prompts_pct": 0.0, "method": "context_cmd"}


@pytest.mark.parametrize("ver", VERSIONS)
def test_parse_falls_back_to_the_status_bar(env, ver):
    rec = json.loads(_tool(env[0], "parse", "--pre", f"{FIX}/{ver}-idle.txt", "--panel", os.devnull).stdout)
    assert rec["method"] == "statusbar" and rec["total_pct"] == MEASURED[ver][0] and rec["tools_pct"] is None


def test_parse_none_when_nothing_is_readable(env, tmp_path):
    empty = tmp_path / "empty"; empty.write_text("no kiro here\n")
    rec = json.loads(_tool(env[0], "parse", "--pre", str(empty), "--panel", str(empty)).stdout)
    assert rec["method"] == "none" and rec["total_pct"] is None


def test_missing_breakdown_label_is_null_not_zero(env, tmp_path):
    panel = tmp_path / "panel"; panel.write_text(" 52% context used\n  Tools 2.0%\n")
    rec = json.loads(_tool(env[0], "parse", "--pre", os.devnull, "--panel", str(panel)).stdout)
    assert rec["total_pct"] == 52 and rec["tools_pct"] == 2.0 and rec["agent_files_pct"] is None


# --- the store: per agent, outside workspace.json, atomic ---

def _write(env, wid="W1", rid=RID, pct=41):
    rec = json.dumps({"total_pct": pct, "method": "context_cmd"})
    return _tool(env[0], "write", "--id", wid, "--label", "L1", "--resume-id", rid,
                 "--event", "park", "--kiro-version", "2.37.1", stdin=rec)


def test_write_is_private_and_atomic(env):
    r = _write(env)
    assert r.returncode == 0, r.stderr
    d = os.path.join(env[0]["XDG_STATE_HOME"], "nm-agent-context")
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(f"{d}/W1.json").st_mode) == 0o600
    assert os.listdir(d) == ["W1.json"]  # no temp file left
    rec = _record(env, "W1")
    assert rec["total_pct"] == 41 and rec["resume_id"] == RID and rec["stale"] is False
    assert rec["kiro_version"] == "2.37.1" and rec["event"] == "park" and rec["measured_at"]


@pytest.mark.parametrize("bad", ["../W1", "W 1", "", "a/b"])
def test_write_refuses_a_path_like_id(env, bad):
    assert _write(env, wid=bad).returncode != 0


def test_write_refuses_a_symlinked_state_dir(env, tmp_path):
    os.makedirs(env[0]["XDG_STATE_HOME"])
    os.symlink(tmp_path, os.path.join(env[0]["XDG_STATE_HOME"], "nm-agent-context"))
    assert _write(env).returncode == 2


def test_staleness_key_and_mark_stale(env):
    e, ws, _ = env
    ws.write_text(json.dumps({"windows": [
        {"id": "W1", "label": "L1", "parked": True, "resume_id": RID},
        {"id": "W2", "label": "L2", "parked": True, "resume_id": "other"}]}))
    _write(env, "W1"); _write(env, "W2", pct=70)
    rows = {r["id"]: r for r in json.loads(_tool(e, "list", "--json").stdout)}
    assert rows["W1"]["freshness"] == "fresh" and rows["W1"]["total_pct"] == 41
    assert rows["W2"]["freshness"] == "other-conversation" and rows["W2"]["total_pct"] is None
    assert _tool(e, "mark-stale", "--label", "L1", "--reason", "launch").returncode == 0
    assert _record(env, "W1")["stale"] is True
    rows = {r["id"]: r for r in json.loads(_tool(e, "list", "--json").stdout)}
    assert rows["W1"]["freshness"] == "stale"
    assert _tool(e, "list", "--min", "45").stdout == ""  # stale and other-conversation hide


@pytest.mark.parametrize("body", ["[1, 2]", "41", '"text"', "null"])
def test_a_non_object_record_is_unknown_and_does_not_break_list(env, body):
    # One corrupt record must not stop list (and tmux-heat --ctx) for every agent.
    e, ws, _ = env
    ws.write_text(json.dumps({"windows": [
        {"id": "W1", "label": "L1", "resume_id": RID, "parked": True},
        {"id": "W2", "label": "L2", "resume_id": RID, "parked": True}]}))
    assert _write(env, "W1").returncode == 0
    d = os.path.join(e["XDG_STATE_HOME"], "nm-agent-context")
    with open(os.path.join(d, "W2.json"), "w") as f:
        f.write(body)
    r = _tool(e, "list", "--json")
    assert r.returncode == 0, r.stderr
    rows = {row["id"]: row for row in json.loads(r.stdout)}
    assert rows["W1"]["total_pct"] == 41
    assert rows["W2"]["total_pct"] is None
    m = _tool(e, "mark-stale", "--id", "W2", "--reason", "test")
    assert m.returncode == 0, m.stderr


@pytest.mark.parametrize("ws_body", ["[]", "41", '{"windows": {}}', '{"windows": [1, "x"]}'])
def test_a_workspace_of_the_wrong_shape_lists_nothing(env, ws_body):
    e, ws, _ = env
    ws.write_text(ws_body)
    r = _tool(e, "list", "--json")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == []
    m = _tool(e, "mark-stale", "--label", "L1", "--reason", "test")
    assert m.returncode == 0, m.stderr


def _capture_with_trust_probe(env, td, tmp_path, path=None):
    # _capture_context with a fake tmux on PATH (no tmux server) and the
    # trust-dialog probe stubbed: the pane shows the 3.1.0 idle screen, and
    # send-keys is logged. ``path`` replaces the PATH the fake tmux is put
    # in front of.
    keys, fake = tmp_path / "keys", tmp_path / "fakebin"
    fake.mkdir()
    (fake / "tmux").write_text(f'''#!/bin/bash
case "$1" in
  capture-pane) cat "{FIX}/3.1.0-idle.txt" ;;
  send-keys) echo "$*" >> "{keys}" ;;
  *) exit 1 ;;
esac
''')
    (fake / "tmux").chmod(0o755)
    script = f'''
source "{BIN}/lib-pane-idle.sh"; source "{BIN}/lib-context-capture.sh"
pane_at_trust_dialog() {{ return {td}; }}
_capture_context "work:=X.0"; echo "rc=$?"; echo "$CTX_JSON"
'''
    e = {**env[0], "PATH": f"{fake}:{path if path is not None else env[0]['PATH']}"}
    r = subprocess.run(["bash", "-c", script], env=e, capture_output=True, text=True, timeout=60)
    out = r.stdout.splitlines()
    return out[0], json.loads(out[1]), (keys.read_text() if keys.exists() else "")


def _path_without(tmp_path, names):
    """A PATH holding links to every command on the current PATH except
    ``names`` (first match wins, as a shell lookup does)."""
    d = tmp_path / "path-without"
    d.mkdir()
    for p in os.environ.get("PATH", "").split(os.pathsep):
        if not p or not os.path.isdir(p):
            continue
        for n in os.listdir(p):
            src = os.path.join(p, n)
            if n in names or (d / n).exists() or not os.access(src, os.X_OK):
                continue
            if os.path.isfile(src):
                (d / n).symlink_to(src)
    return str(d)


def test_capture_reads_the_screen_without_timeout_on_path(env, tmp_path):
    # Stock macOS has no timeout(1) (GNU coreutils); Homebrew names it
    # gtimeout. With neither, the screen is still read, with no time limit.
    path = _path_without(tmp_path, {"timeout", "gtimeout"})
    rc, rec, keys = _capture_with_trust_probe(env, 2, tmp_path, path=path)
    assert rc == "rc=0"
    assert rec["method"] == "statusbar" and rec["total_pct"] == MEASURED["3.1.0"][0]
    assert keys == ""


def test_a_pane_with_no_kiro_process_is_safe_under_the_callers_strict_mode(env, tmp_path):
    # park and stop run `set -euo pipefail`. The version lookup walks the
    # pane's process tree; a pane with no children (a Claude Code pane, a
    # shell) leaves the walk with an empty array, which bash 4.2 treats as
    # unbound under set -u. Runs on the host's bash, the one the fleet uses.
    child = subprocess.Popen(["sleep", "60"])
    try:
        fake = tmp_path / "fakebin"
        fake.mkdir()
        (fake / "tmux").write_text(f'''#!/bin/bash
case "$1" in
  display-message) echo {child.pid} ;;
  capture-pane) cat "{FIX}/3.1.0-idle.txt" ;;
  *) exit 0 ;;
esac
''')
        (fake / "tmux").chmod(0o755)
        script = f'''set -euo pipefail
source "{BIN}/lib-pane-idle.sh"; source "{BIN}/lib-context-capture.sh"
pane_at_trust_dialog() {{ return 0; }}
_capture_context "work:=X.0"; echo "rc=$? version=[$CTX_KIRO_VERSION]"
'''
        e = {**env[0], "PATH": f"{fake}:{env[0]['PATH']}"}
        r = subprocess.run(["bash", "-c", script], env=e, capture_output=True, text=True, timeout=60)
    finally:
        child.kill()
        child.wait()
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "rc=0 version=[]", (r.stdout, r.stderr)


def test_a_pane_that_vanishes_mid_capture_does_not_abort_the_callers_strict_mode(env, tmp_path):
    # park and stop call _capture_context as a bare
    # statement under `set -euo pipefail`. If the pane goes away after the
    # idle check, send-keys fails; that must not abort the park or stop.
    fake = tmp_path / "fakebin"
    fake.mkdir()
    (fake / "tmux").write_text(f'''#!/bin/bash
case "$1" in
  capture-pane) cat "{FIX}/3.1.0-idle.txt" ;;
  send-keys) exit 1 ;;
  *) exit 1 ;;
esac
''')
    (fake / "tmux").chmod(0o755)
    script = f'''set -euo pipefail
source "{BIN}/lib-pane-idle.sh"; source "{BIN}/lib-context-capture.sh"
pane_at_trust_dialog() {{ return 1; }}
TMUX_CONTEXT_WAIT=1 _capture_context "work:=X.0"; echo "after rc=$?"; echo "$CTX_JSON"
'''
    e = {**env[0], "PATH": f"{fake}:{env[0]['PATH']}"}
    r = subprocess.run(["bash", "-c", script], env=e, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, (r.stdout, r.stderr)
    out = r.stdout.splitlines()
    assert out[0] == "after rc=0", (r.stdout, r.stderr)
    assert json.loads(out[1])["method"] == "statusbar"


def test_unreadable_pane_keeps_the_status_bar_and_types_nothing(env, tmp_path):
    rc, rec, keys = _capture_with_trust_probe(env, 2, tmp_path)
    assert rc == "rc=0"
    assert rec["method"] == "statusbar" and rec["total_pct"] == MEASURED["3.1.0"][0]
    assert keys == ""


def test_trust_dialog_records_nothing_and_types_nothing(env, tmp_path):
    rc, rec, keys = _capture_with_trust_probe(env, 0, tmp_path)
    assert rc == "rc=0" and rec["method"] == "none" and keys == ""


@pytest.mark.parametrize("pct", ['"41"', "true", "[41]"])
def test_a_non_numeric_level_is_unmeasured_and_does_not_break_list(env, pct):
    e, ws, _ = env
    ws.write_text(json.dumps({"windows": [
        {"id": "W1", "label": "L1", "resume_id": RID, "parked": True},
        {"id": "W2", "label": "L2", "resume_id": RID, "parked": True}]}))
    assert _write(env, "W1").returncode == 0
    assert _write(env, "W2").returncode == 0
    p = os.path.join(e["XDG_STATE_HOME"], "nm-agent-context", "W2.json")
    rec = json.load(open(p)); rec["total_pct"] = json.loads(pct)
    with open(p, "w") as f:
        json.dump(rec, f)
    for args in (["list", "--json"], ["list", "--min", "10"]):
        r = _tool(e, *args)
        assert r.returncode == 0, r.stderr
    rows = {row["id"]: row for row in json.loads(_tool(e, "list", "--json").stdout)}
    assert rows["W1"]["total_pct"] == 41
    assert rows["W2"]["total_pct"] is None and rows["W2"]["freshness"] == "unmeasured"


def test_mark_stale_by_label_with_a_non_string_id_is_a_no_op(env):
    # tmux-dispatch-task calls mark-stale --label on every parked dispatch;
    # a hand-edited numeric id must not make it fail.
    e, ws, _ = env
    ws.write_text(json.dumps({"windows": [{"id": 12345, "label": "L1", "resume_id": RID}]}))
    r = _tool(e, "mark-stale", "--label", "L1", "--reason", "test")
    assert r.returncode == 0, r.stderr


def test_mark_stale_of_an_unknown_label_is_a_no_op(env):
    assert _tool(env[0], "mark-stale", "--label", "nobody", "--reason", "launch").returncode == 0


def test_only_a_parked_dispatch_marks_stale():
    # a parked headless dispatch grows the conversation; a
    # resume or start does not mark the record stale.
    assert "mark-stale" in open(os.path.join(BIN, "tmux-dispatch-task")).read()
    assert "mark-stale" not in open(os.path.join(BIN, "lib-launch-command.sh")).read()


# --- park and stop with the capture ---

@needs_tmux
@pytest.mark.parametrize("script,event", [("tmux-window-park", "park"), ("tmux-agent-stop", "stop")])
def test_park_and_stop_store_the_context_panel(tmux_env, script, event):
    e, ws, _ = tmux_env
    log = _agent(tmux_env, "Ctx", GOOD)
    r = subprocess.run([os.path.join(BIN, script), "Ctx"], env=e, capture_output=True, text=True, timeout=90)
    assert r.returncode == 0, (r.stdout, r.stderr)
    w = json.loads(ws.read_text())["windows"][0]
    assert w["resume_id"] == RID
    assert "context" not in w  # configuration file, not dynamics
    rec = _record(tmux_env, "W-Ctx")
    assert rec["method"] == "context_cmd" and rec["total_pct"] == 41
    assert rec["responses_pct"] == 33.6 and rec["resume_id"] == RID and rec["event"] == event
    lines = [x for x in log.read_text().splitlines() if x.strip()]
    assert any("/context" in x for x in lines) and "/quit" in lines[-1]


@needs_tmux
@pytest.mark.parametrize("script", ["tmux-window-park", "tmux-agent-stop"])
def test_panel_that_does_not_close_is_refused_by_the_idle_check(tmux_env, script):
    # No refusal of its own: the existing idle check before /quit refuses,
    # with its usual "busy" message, exactly as for a busy agent.
    e, ws, _ = tmux_env
    log = _agent(tmux_env, "Stuck", STUCK)
    r = subprocess.run([os.path.join(BIN, script), "Stuck"], env=e, capture_output=True, text=True, timeout=90)
    assert r.returncode != 0 and "is busy" in r.stderr, (r.stdout, r.stderr)
    w = json.loads(ws.read_text())["windows"][0]
    assert not w.get("parked") and not w.get("resume_id")
    assert _record(tmux_env, "W-Stuck") is None
    assert "/quit" not in log.read_text()


@needs_tmux
def test_no_context_command_falls_back_to_the_status_bar(tmux_env):
    e, ws, _ = tmux_env
    _agent(tmux_env, "Old", NOCMD)
    r = subprocess.run([os.path.join(BIN, "tmux-window-park"), "Old"], env=e,
                       capture_output=True, text=True, timeout=90)
    assert r.returncode == 0, r.stderr
    rec = _record(tmux_env, "W-Old")
    assert rec["method"] == "statusbar" and rec["total_pct"] == 33


@needs_tmux
def test_opt_out_never_types_context(tmux_env):
    e, ws, _ = tmux_env
    log = _agent(tmux_env, "Opt", GOOD)
    r = subprocess.run([os.path.join(BIN, "tmux-window-park"), "Opt"], env={**e, "TMUX_CONTEXT_CAPTURE": "0"},
                       capture_output=True, text=True, timeout=90)
    assert r.returncode == 0, r.stderr
    assert "/context" not in log.read_text()
    assert _record(tmux_env, "W-Opt")["method"] == "statusbar"


@needs_tmux
def test_heat_shows_a_parked_agents_stored_level(tmux_env):
    e, ws, _ = tmux_env
    _agent(tmux_env, "Heat", GOOD)
    assert subprocess.run([os.path.join(BIN, "tmux-window-park"), "Heat"], env=e,
                          capture_output=True, text=True, timeout=90).returncode == 0
    out = subprocess.run([os.path.join(BIN, "tmux-heat"), "--ctx"], env=e,
                         capture_output=True, text=True).stdout
    row = [x for x in out.splitlines() if x.startswith("W-Heat")]
    assert row and row[0].split()[-1] == "41%p", out
    listed = _tool(e, "list").stdout
    assert listed.startswith("41% Heat parked measured"), listed
