# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A window label with a dot is refused by every agent lifecycle script.

tmux reads the dot in `=a.b.0` as a pane separator, so keys meant for the
window "a.b" could reach another pane. Park and stop refused such
a label; checkpoint, restore and start do too, and
tmux-dispatch-task refuses before it takes a staging slot. Each script must
refuse before it sends a key. A real tmux server on a private socket.
"""
import json
import os
import shutil
import subprocess
import time

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "bin", "tmux")
SESSION = "dottest"
LABEL = "a.b"
SCRIPTS = ("tmux-window-park", "tmux-agent-stop", "tmux-agent-checkpoint",
           "tmux-agent-restore", "tmux-agent-start")

pytestmark = pytest.mark.skipif(not (shutil.which("tmux") and shutil.which("jq")),
                                reason="needs tmux and jq")


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "home"
    (home / ".neptune-memory").mkdir(parents=True)
    (tmp_path / "tmux").mkdir(mode=0o700)
    ws = home / ".neptune-memory" / "workspace.json"
    ws.write_text(json.dumps({"session": SESSION, "windows": [
        {"id": "W-dot", "label": LABEL, "directory": str(tmp_path),
         "resume_id": "12345678-abcd-ef01-2345-6789abcdef01"}]}))
    e = {**os.environ, "HOME": str(home), "TMUX_TMPDIR": str(tmp_path / "tmux"),
         "XDG_STATE_HOME": str(tmp_path / "state"),
         "TMUX_BELL_SESSION": SESSION, "NEPTUNE_MEMORY_WORKSPACE": str(ws)}
    e.pop("TMUX", None)
    log = tmp_path / "keys.log"
    # The pane records every key it receives; stty -echo keeps input off screen.
    subprocess.run(["tmux", "new-session", "-d", "-s", SESSION, "-x", "200", "-y", "50",
                    "-n", LABEL, f"bash --norc --noprofile -c 'stty -echo; cat > {log}'"],
                   env=e, check=True)
    for _ in range(50):
        names = subprocess.run(["tmux", "list-windows", "-t", SESSION, "-F", "#{window_name}"],
                               env=e, capture_output=True, text=True).stdout.split()
        if LABEL in names:
            break
        time.sleep(0.1)
    yield e, log
    subprocess.run(["tmux", "kill-server"], env=e)


@pytest.mark.parametrize("script", SCRIPTS)
def test_a_dotted_label_is_refused_before_any_key_is_sent(env, script):
    e, log = env
    r = subprocess.run([os.path.join(BIN, script), LABEL], env=e,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert "contains a dot" in r.stderr, r.stderr
    time.sleep(0.3)
    assert log.read_text() == "", f"{script} sent keys: {log.read_text()!r}"


def test_dispatch_refuses_a_dotted_label_before_any_side_effect(env):
    e, log = env
    r = subprocess.run([os.path.join(BIN, "tmux-dispatch-task"), "--label", LABEL,
                        "--task", "T-00000000", "--session", SESSION], env=e,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert "contains a dot" in r.stderr, r.stderr
    time.sleep(0.3)
    assert log.read_text() == ""
    staging = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}"],
                             env=e, capture_output=True, text=True).stdout.split()
    assert staging == [SESSION], staging  # no staging session was created
