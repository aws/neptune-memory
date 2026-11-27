#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""CE-L1: a real supervisor + worker + kiro-cli run a ConsultExpert task to done;
the expert's answer is the task outcome.

A pytest file: collecting it needs no graph and no kiro-cli. The module
fixture fails the case (never skips) when the endpoint or graph id is not a
local test graph, or when kiro-cli is missing on a kiro_auth shard; with no
kiro-cli elsewhere it skips it.
"""

import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(HERE)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from neptune_memory.vocab import MEMORY  # noqa: E402 — constants only, no graph

_LOCAL_HOSTS = ("://localhost", "://127.0.0.1", "://[::1]")
#: How long the case waits for the consult to end. It must end before the
#: hang watchdog (test/_hang_watchdog.py, NM_TEST_HANG_TIMEOUT, default
#: 900 s from the case's start), or a consult that never ends kills the
#: whole run with no report instead of failing this case.
TIMEOUT = int(os.environ.get("NM_CONSULT_TIMEOUT", "600"))

# Bound by graph_env: the temp HOME, the real XDG data dir (kiro-cli's login
# lives there) and the neptune_memory modules.
TMP_HOME = REAL_XDG = None
G = S = None


def _runs(argv):
    try:
        return subprocess.run(argv, capture_output=True).returncode == 0
    except OSError:
        return False


def _require_local_graph():
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep or not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"test_consult_expert_live.py requires a local endpoint; got {ep!r}",
                    pytrace=False)
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid or gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)


def _require_kiro_cli():
    if _runs(["kiro-cli", "--version"]):
        return
    if os.environ.get("NM_SHARD_KIRO_AUTH") == "1":
        pytest.fail("kiro-cli not available on a kiro_auth shard (broken image)", pytrace=False)
    pytest.skip("kiro-cli not available")


pytestmark = pytest.mark.usefixtures("pin_module_home")


@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """Check the target and kiro-cli, point HOME at a temp dir, import the harness.

    The environment is restored and the temp HOME removed afterwards:
    another file may share the pytest process.
    """
    global TMP_HOME, REAL_XDG, G, S
    _require_local_graph()
    _require_kiro_cli()
    saved = os.environ.copy()
    real_home = os.path.expanduser("~")
    REAL_XDG = (os.environ.get("NM_TEST_REAL_XDG_DATA_HOME") or os.environ.get("XDG_DATA_HOME")
                or os.path.join(real_home, ".local", "share"))   # kiro-cli login lives here
    for k, f in (("AWS_SHARED_CREDENTIALS_FILE", "credentials"), ("AWS_CONFIG_FILE", "config")):
        p = os.path.join(real_home, ".aws", f)
        if k not in os.environ and os.path.isfile(p):
            os.environ[k] = p
    TMP_HOME = tempfile.mkdtemp(prefix="consult-live-home-")
    os.environ["HOME"] = TMP_HOME
    os.environ.pop("NEPTUNE_MEMORY_EPISODE_DIR", None)
    for k in ("NEPTUNE_MEMORY_SCOPE_ID", "NEPTUNE_MEMORY_SESSION_ID", "NEPTUNE_TASK_ID",
              "NEPTUNE_MEMORY_TASK_ID", "NEPTUNE_TASK_TITLE", "NEPTUNE_WORKER_MODE",
              "NM_WORKER_COMMAND", "NEPTUNE_MEMORY_HOME", "NEPTUNE_MEMORY_AGENT_NAME"):
        os.environ.pop(k, None)
    os.environ["NEPTUNE_MEMORY_EPISODE_STORAGE"] = "both"
    os.environ.setdefault("NEPTUNE_MEMORY_USER_LOGIN", os.environ.get("USER") or "testuser")
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import harness  # noqa: F401 — re-guards the endpoint; the test uses its preamble
    import neptune_memory.graph as G
    import neptune_memory.server as S
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)
        shutil.rmtree(TMP_HOME, ignore_errors=True)


@pytest.fixture
def fresh_graph():
    """The harness preamble: clear the graph and re-bootstrap."""
    import harness
    harness._preamble()


# ── Helpers ───────────────────────────────────────────────────────────

def q(cypher, params=None):
    return S._raw_query(cypher, params or {})


def _status(tid):
    return (json.loads(S.TaskGet(task_id=tid, mode="status")).get("task") or {})


def _run_logs():
    out = ""
    root = os.path.join(TMP_HOME, ".local", "share", "neptune-memory", "runs", "workers")
    for dp, _dn, fn in os.walk(root):
        if "output.log" in fn:
            try:
                with open(os.path.join(dp, "output.log"), errors="replace") as f:
                    out += f"\n--- {dp}/output.log ---\n" + f.read()[-8000:]
            except OSError:
                pass
    return out


def test_cel1_real_consult_runs_to_done(fresh_graph):
    """CE-L1: real supervisor + worker + kiro-cli run the consult to done; the outcome is the answer."""
    G.pin_session_id("session/s-" + secrets.token_hex(6))
    scope = json.loads(S.ScopeCreate(name=f"cel1-{secrets.token_hex(4)}", kind="project"))["id"]
    os.environ["NEPTUNE_MEMORY_SCOPE_ID"] = scope
    r = json.loads(S.ConsultExpert(
        problem="A service retries failed HTTP calls immediately in a tight loop. Under an "
                "outage this multiplies load. Which retry policy should it use?",
        expertise="distributed systems reliability",
        options=["fixed delay", "exponential backoff with jitter"]))
    os.environ.pop("NEPTUNE_MEMORY_SCOPE_ID", None)
    assert r.get("status") == "submitted", r
    tid = G._resolve_id(r["task_id"])
    env = {**os.environ, "HOME": TMP_HOME, "XDG_DATA_HOME": REAL_XDG, "PYTHONPATH": PROJECT_DIR}
    cmd = [sys.executable, os.path.join(PROJECT_DIR, "bin", "worker-supervisor"), "--run-once",
           "--max-workers", "1", "--worker-agent", "NeptuneMemory", "--worker-mode=kiro-v2",
           "--worker-options=--trust-all-tools", "--allow-local"]
    sup = subprocess.run(cmd, env=env, cwd=PROJECT_DIR, capture_output=True, text=True, timeout=300)
    diag = f"\n--- supervisor rc={sup.returncode} ---\n{sup.stdout[-3000:]}\n{sup.stderr[-3000:]}"
    assert sup.returncode == 0, diag
    m = re.search(r"launched worker pid=(\d+)", sup.stdout + sup.stderr)
    assert m, f"supervisor launched no worker{diag}"
    wpid = int(m.group(1))
    deadline = time.time() + TIMEOUT
    while time.time() < deadline:
        st = _status(tid).get("status")
        if st in ("done", "failed", "blocked", "superseded") and not os.path.exists(f"/proc/{wpid}"):
            break
        time.sleep(5)
    else:
        # The consult did not end in time: stop the worker so it does not
        # outlive the case, then fail it with what the task shows.
        try:
            os.kill(wpid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    t = _status(tid)
    diag += f"\n--- task ---\n{t}" + _run_logs()
    assert t.get("status") == "done", f"consult {tid} ended {t.get('status')!r}{diag}"
    out = q(f"MATCH (t {{id: $id}}) RETURN t.`{MEMORY}outcome` AS o", {"id": tid})[0]["o"] or ""
    assert len(out) > 200, f"outcome too short to be an answer: {out!r}{diag}"
    assert "backoff" in out.lower() or "jitter" in out.lower(), f"answer ignores the options: {out!r}"
    print(f"  consult {tid} done; answer {len(out)} chars")


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
