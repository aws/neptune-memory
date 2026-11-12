# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""tmux-window-park and tmux-agent-stop use the fleet idle test (lib-pane-idle.sh).

both used to grep the last screen lines for
"Kiro is working", so an idle agent whose recent output contained that text
was refused as "busy (mid-turn)". Real tmux server on a private socket; a
fake kiro prints the real kiro-cli TUI input lines.
"""
import json
import os
import shutil
import subprocess
import time

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "bin", "tmux")
SESSION = "parktest"
RID = "12345678-abcd-ef01-2345-678901234567"

pytestmark = pytest.mark.skipif(not (shutil.which("tmux") and shutil.which("jq")),
                                reason="needs tmux and jq")

IDLE_STALE = f"""#!/bin/bash
stty -echo  # like kiro's TUI: keys are not echoed
echo "earlier output quoted the busy line:"
echo "  ›  Kiro is working · 12s · Type to steer · Ctrl+S to queue"
echo ""
echo "›  ask a question or describe a task ↵"
# park and stop send /context before /quit; it leaves kiro idle.
while IFS= read -r line; do
  case "$line" in *"/quit"*) break ;; esac
  echo "›  ask a question or describe a task ↵"
done
echo "Resume with: kiro-cli --resume-id {RID}"
exec bash --norc --noprofile
"""

WORKING = """#!/bin/bash
echo "›  Kiro is working · 12s · Type to steer · Ctrl+S to queue"
sleep 600
"""


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "home"
    (home / ".neptune-memory").mkdir(parents=True)
    (tmp_path / "tmux").mkdir(mode=0o700)
    ws = home / ".neptune-memory" / "workspace.json"
    e = {**os.environ, "HOME": str(home), "TMUX_TMPDIR": str(tmp_path / "tmux"),
         "TMUX_BELL_SESSION": SESSION, "NEPTUNE_MEMORY_WORKSPACE": str(ws)}
    e.pop("TMUX", None)
    subprocess.run(["tmux", "new-session", "-d", "-s", SESSION, "-x", "200", "-y", "50",
                    "-n", "boot", "bash --norc --noprofile"], env=e, check=True)
    yield e, ws, tmp_path
    subprocess.run(["tmux", "kill-server"], env=e)


def _agent(env, label, script):
    e, ws, tmp = env
    fake = tmp / f"fake-{label}"
    fake.write_text(script)
    fake.chmod(0o755)
    ws.write_text(json.dumps({"session": SESSION, "windows": [
        {"id": f"w-{label}", "label": label, "directory": str(tmp)}]}))
    subprocess.run(["tmux", "new-window", "-d", "-t", SESSION, "-n", label, str(fake)],
                   env=e, check=True)
    for _ in range(50):
        out = subprocess.run(["tmux", "capture-pane", "-p", "-t", f"{SESSION}:={label}"],
                             env=e, capture_output=True, text=True).stdout
        if "›" in out:
            return
        time.sleep(0.1)
    raise AssertionError(f"fake agent {label} did not render")


def _run(env, script, label):
    e, ws, _ = env
    return subprocess.run([os.path.join(BIN, script), label], env=e,
                          capture_output=True, text=True, timeout=60)


SCRIPTS = ["tmux-window-park", "tmux-agent-stop"]


@pytest.mark.parametrize("script", SCRIPTS)
def test_idle_agent_with_stale_busy_text_is_accepted(env, script):
    _agent(env, "Stale", IDLE_STALE)
    r = _run(env, script, "Stale")
    assert "busy" not in r.stderr, r.stderr
    assert r.returncode == 0, (r.stdout, r.stderr)
    w = json.loads(env[1].read_text())["windows"][0]
    assert w.get("resume_id") == RID, w
    # park parks; stop records the resume-id and leaves the window
    assert bool(w.get("parked")) == (script == "tmux-window-park"), w


@pytest.mark.parametrize("script", SCRIPTS)
def test_working_agent_is_refused(env, script):
    _agent(env, "Busy", WORKING)
    r = _run(env, script, "Busy")
    assert r.returncode != 0 and "busy" in r.stderr, (r.stdout, r.stderr)
    w = json.loads(env[1].read_text())["windows"][0]
    assert not w.get("parked") and not w.get("resume_id"), w
