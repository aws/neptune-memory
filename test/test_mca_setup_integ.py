#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""MCA procedures through the REAL bin/setup and the REAL stop hook
(container integration test).

  SU-INT-01  bin/setup deploys every resources/procedures/mca/*.md into
             <target>/neptune-memory, byte-identical, and creates no
             $HOME/.neptune-memory/procedures
  SU-INT-02  a file already in $HOME/.neptune-memory/procedures (older
             setup) is left byte-identical
  SU-INT-03  two concurrent bin/setup runs: each target's copy complete,
             no host procedures
  SU-INT-04  an edited deployed copy is replaced by the shipped one
  SU-INT-05  the install creates no Session node (T-SESS-09)
  SU-INT-06  the DEPLOYED stop hook submits a critic task naming a pinned
             copy in the agent's state folder (sha256 in the task), with
             the shipped bytes, never the host path

Requires: NEPTUNE_GRAPH_ID, NEPTUNE_ANALYTICS_ENDPOINT_URL, AWS_DEFAULT_REGION

A pytest file: collecting it needs no graph. The module fixture fails every
case (never skips) when the endpoint or graph id is not a local test graph,
then imports the harness and binds its names here.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from neptune_memory import global_procedures as gp
from neptune_memory.mca import stage_episode

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GRAPH_ID = os.environ.get("NEPTUNE_GRAPH_ID", "local")
SESSION = "http://aws.amazon.com/neptune/memory/vocab#Session"
_LOCAL_HOSTS = ("://localhost", "://127.0.0.1", "://[::1]")


# The harness names the cases use, bound by graph_env (the old star
# import bound them at import). Declared here so ruff's F821 check sees them.
_HARNESS_NAMES = ("ScopeCreate", "TaskGet", "_preamble", "_server")
(ScopeCreate, TaskGet, _preamble, _server) = (None,) * len(_HARNESS_NAMES)


@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """Check the target is a local test graph, import the harness and bind
    its names in this module (as the old star import did). os.environ is
    restored afterwards: another file may share the pytest process."""
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep or not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"test_mca_setup_integ.py requires a local endpoint; got {ep!r}",
                    pytrace=False)
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid or gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)
    saved = os.environ.copy()
    import harness
    g = globals()
    for n in _HARNESS_NAMES:
        g[n] = getattr(harness, n)
    try:
        yield
    finally:
        for n in _HARNESS_NAMES:
            g[n] = None
        os.environ.clear()
        os.environ.update(saved)


def _env(home):
    env = os.environ.copy()
    env["HOME"] = home
    env["NEPTUNE_GRAPH_ID"] = GRAPH_ID
    for k in ("NEPTUNE_TASK_ID", "TMUX", "TMUX_PANE", "NEPTUNE_MEMORY_BELL",
              "NEPTUNE_MEMORY_SCOPE_ID"):
        env.pop(k, None)
    return env


def _setup(target, home):
    return subprocess.run(
        [sys.executable, os.path.join(PROJECT, "bin", "setup"), "--target", target,
         "--graph-id", GRAPH_ID, "--no-supervisor"],
        capture_output=True, text=True, env=_env(home), timeout=600)


def _shipped():
    out = {}
    d = os.path.join(PROJECT, gp.PROCEDURES_SRC_DIR, gp.MCA_GROUP)
    for n in sorted(os.listdir(d)):
        if n.endswith(".md"):
            out[os.path.join(gp.MCA_GROUP, n)] = open(os.path.join(d, n), "rb").read()
    assert out, "no shipped procedures"
    return out


def _host(home):
    return os.path.join(home, ".neptune-memory", "procedures")


def _deployed(target):
    return os.path.join(target, "neptune-memory", gp.PROCEDURES_SRC_DIR)


def _sessions():
    return {r["id"] for r in _server._raw_query(
        f"MATCH (s:`{SESSION}`) RETURN s.id AS id", {})}


class _Sandbox:
    def __enter__(self):
        self.home = tempfile.mkdtemp(prefix="su-int-home-")
        self.target = tempfile.mkdtemp(prefix="su-int-target-")
        return self

    def __exit__(self, *a):
        shutil.rmtree(self.home, ignore_errors=True)
        shutil.rmtree(self.target, ignore_errors=True)


def _assert_deployed(target):
    root = _deployed(target)
    for rel, data in _shipped().items():
        p = os.path.join(root, rel)
        assert open(p, "rb").read() == data, f"{rel} differs from the shipped file"


def test_SU_INT_01_deployed_with_the_package_no_host_copy():
    _preamble()
    with _Sandbox() as sb:
        r = _setup(sb.target, sb.home)
        assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
        _assert_deployed(sb.target)
        assert not os.path.exists(_host(sb.home)), \
            "bin/setup created $HOME/.neptune-memory/procedures"


def test_SU_INT_02_existing_host_file_left_alone():
    _preamble()
    with _Sandbox() as sb:
        old = os.path.join(_host(sb.home), gp.MCA_GROUP, "MCACriticProc.md")
        os.makedirs(os.path.dirname(old))
        with open(old, "wb") as f:
            f.write(b"<!-- kit-version: 9 -->\nolder setup\n")
        r = _setup(sb.target, sb.home)
        assert r.returncode == 0, r.stderr[-2000:]
        assert open(old, "rb").read() == b"<!-- kit-version: 9 -->\nolder setup\n"
        assert os.listdir(os.path.dirname(old)) == ["MCACriticProc.md"]


def test_SU_INT_03_concurrent_setups():
    _preamble()
    with _Sandbox() as sb:
        t2 = tempfile.mkdtemp(prefix="su-int-target2-")
        try:
            res = []
            ths = [threading.Thread(target=lambda t=t: res.append(_setup(t, sb.home)))
                   for t in (sb.target, t2)]
            for th in ths:
                th.start()
            for th in ths:
                th.join()
            assert [x.returncode for x in res] == [0, 0], \
                [x.stdout[-1500:] for x in res]
            _assert_deployed(sb.target)
            _assert_deployed(t2)
            assert not os.path.exists(_host(sb.home))
        finally:
            shutil.rmtree(t2, ignore_errors=True)


def test_SU_INT_04_edited_file_is_replaced():
    _preamble()
    with _Sandbox() as sb:
        assert _setup(sb.target, sb.home).returncode == 0
        rel = next(iter(_shipped()))
        with open(os.path.join(_deployed(sb.target), rel), "w") as f:
            f.write("hand edit\n")
        r = _setup(sb.target, sb.home)
        assert r.returncode == 0, r.stderr[-2000:]
        _assert_deployed(sb.target)


def test_SU_INT_05_install_creates_no_session():
    _preamble()
    with _Sandbox() as sb:
        before = _sessions()
        r = _setup(sb.target, sb.home)
        assert r.returncode == 0, r.stderr[-2000:]
        new = _sessions() - before
        assert not new, f"bin/setup created Session node(s): {new}"


def _run_deployed_stop_hook(sb, config_yaml, turns=2):
    """bin/setup, then `turns` stop-hook turns with config_yaml (default 2:
    the default MCA cadence submits on the 2nd turn); returns the agent's
    mca-state.json."""
    r = _setup(sb.target, sb.home)
    assert r.returncode == 0, r.stderr[-2000:]
    os.makedirs(os.path.join(sb.home, ".neptune-memory"), exist_ok=True)
    with open(os.path.join(sb.home, ".neptune-memory", "config.yaml"), "w") as f:
        f.write(config_yaml)
    scope = json.loads(ScopeCreate(name="su-int", kind="project"))["id"]
    with open(os.path.join(sb.target, "neptune-memory-state", "scope-id"), "w") as f:
        f.write(scope)
    agent_dir = os.path.join(sb.target, "neptune-memory-state", "su-int")
    os.makedirs(agent_dir, exist_ok=True)
    for i in range(2):
        stage_episode(os.path.join(agent_dir, "mca-recent"), f"E-su{i:06d}",
                      f"prior prompt {i}", f"prior response {i}", scope)
    env = _env(sb.home)
    env["NEPTUNE_MEMORY_AGENT"] = "su-int"
    env["NEPTUNE_MEMORY_EPISODE_STORAGE"] = "graph"
    hook = os.path.join(sb.target, "neptune-memory", "hooks", "stop")
    assert os.path.isfile(hook), "bin/setup did not deploy hooks/stop"
    for _ in range(turns):
        # The hook consumes the saved prompt, as the prompt hook writes one
        # per real turn.
        with open(os.path.join(agent_dir, "last-prompt.json"), "w") as f:
            json.dump({"prompt": "fix the caching bug"}, f)
        h = subprocess.run(
            [sys.executable, hook],
            input=json.dumps({"hook_event_name": "stop", "cwd": sb.target,
                              "assistant_response": "I fixed the caching bug."}),
            capture_output=True, text=True, env=env, cwd=sb.target, timeout=120)
        assert h.returncode == 0, h.stderr[-2000:]
    return json.load(open(os.path.join(agent_dir, "mca-state.json")))


def _assert_task_names(sb, st, name, critics_line):
    pid = gp.procedure_id(name)
    assert pid in st.get("mca_pending", {}), f"no {name} task submitted: {st}"
    tid = st["mca_pending"][pid]["task_id"].rsplit("/", 1)[-1]
    full = json.dumps(json.loads(TaskGet(task_id=tid)))
    import hashlib
    shipped = _shipped()[os.path.join(gp.MCA_GROUP, name)]
    sha = hashlib.sha256(shipped).hexdigest()
    agent_dir = os.path.join(sb.target, "neptune-memory-state", "su-int")
    pinned = os.path.join(agent_dir, gp.PINNED_DIR_NAME, f"{pid}.{sha[:12]}.md")
    assert pinned in full, f"task does not name the pinned copy {pinned}"
    assert f"sha256 {sha}" in full, "task lacks the procedure's sha256"
    assert open(pinned, "rb").read() == shipped, "pinned copy differs from shipped"
    assert _host(sb.home) not in full, "task names the host-global file"
    assert critics_line in full, f"task lacks {critics_line!r}"


def test_SU_INT_06_deployed_stop_hook_submits_critic_task():
    _preamble()
    with _Sandbox() as sb:
        st = _run_deployed_stop_hook(sb, "mca:\n  enabled: true\n")
        _assert_task_names(sb, st, "MCACriticProc.md",
                           "Critics: domain_expert, formal_spec, ibis_connections.")
        assert len(st["mca_pending"]) == 1, st


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
