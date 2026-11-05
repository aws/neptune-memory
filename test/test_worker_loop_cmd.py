#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""worker-loop backend selection and command construction.

No mocks and no copies: the REAL functions are extracted by name from
bin/worker-loop (it imports the graph at module level, so it is not imported
whole) and run against real config.yaml files in a temp NEPTUNE_MEMORY_HOME,
each in a fresh interpreter so neptune_memory.config reads that home.

Covered: config worker_command values, a missing key,
an unknown, blank or malformed value (refused, never kiro), caching; env
overriding config, an empty env falling through, an unknown env value; the
strands / kiro / kiro-v2 / kiro-v3 command shapes incl. --agent-engine and
shlex-split cli_options; the NEPTUNE_WORKER_CMD override (precedence, a path
with spaces); the strands-worker path; and that worker-supervisor accepts
exactly worker-loop's backends. The end-to-end selection paths are in the
worker contract suite (test_worker_contract_*.py).
"""
import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
WORKER_LOOP = REPO / "bin" / "worker-loop"

_NAMES = ("_KIRO_ENGINE_FLAG", "_worker_command_config",
          "_effective_worker_cmd_override",
          "_worker_backend", "_build_worker_cmd", "_STRANDS_WORKER")


def _extract(path: Path, names) -> str:
    """Source of the named top-level defs/assignments, verbatim."""
    src = path.read_text()
    tree = ast.parse(src)
    keep = []
    for n in tree.body:
        if isinstance(n, ast.FunctionDef) and n.name in names:
            keep.append(n)
        elif isinstance(n, ast.Assign) and any(getattr(t, "id", "") in names for t in n.targets):
            keep.append(n)
    found = {getattr(n, "name", None) or n.targets[0].id for n in keep}
    assert found == set(names), f"missing from {path.name}: {set(names) - found}"
    return "\n\n".join(ast.get_source_segment(src, n) for n in keep)


# Runs in a fresh interpreter: real worker-loop functions + real config module.
_HARNESS = """
import json, os, sys
from pathlib import Path
sys.path.insert(0, {repo!r})
_KIRO_CLI = "kiro-cli"   # worker-loop resolves the binary at startup; the name is what matters
__file__ = {wl!r}         # the real _STRANDS_WORKER assignment is relative to worker-loop
from neptune_memory.config import WORKER_BACKENDS   # as worker-loop imports it
{code}
req = json.loads(sys.argv[1])
out = {{}}
try:
    out["backend"] = _worker_backend()
    out["again"] = _worker_backend()   # cached config read
except ValueError as e:
    out["error"] = str(e)
if req.get("override_check"):
    out["override"] = _effective_worker_cmd_override()
if "cmd" in req:
    out["cmd"] = _build_worker_cmd(*req["cmd"]["args"], **req["cmd"].get("kw", {{}}))
print(json.dumps(out))
"""


def _run(tmp_path, config: str | None = None, env_cmd: str | None = None, cmd=None,
         extra_env: dict | None = None, override_check: bool = False):
    home = tmp_path / "nmhome"
    home.mkdir(exist_ok=True)
    if config is not None:
        (home / "config.yaml").write_text(config)
    env = {k: v for k, v in os.environ.items() if k != "NM_WORKER_COMMAND"}
    env["NEPTUNE_MEMORY_HOME"] = str(home)
    if env_cmd is not None:
        env["NM_WORKER_COMMAND"] = env_cmd
    code = _HARNESS.format(repo=str(REPO), wl=str(WORKER_LOOP), code=_extract(WORKER_LOOP, _NAMES))
    env.update(extra_env or {})
    req = {"cmd": cmd} if cmd else {}
    if override_check:
        req["override_check"] = True
    r = subprocess.run([sys.executable, "-c", code, json.dumps(req)], env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-2000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


# ── backend selection ────────────────────────────────────────────

@pytest.mark.parametrize("value", ["kiro", "kiro-v2", "kiro-v3", "strands"])
def test_config_value_selects_backend(tmp_path, value):
    out = _run(tmp_path, config=f"supervisor:\n  worker_command: {value}\n")
    assert out["backend"] == value and out["again"] == value


def test_missing_key_defaults_to_kiro(tmp_path):
    assert _run(tmp_path, config="supervisor:\n  max_workers: 2\n")["backend"] == "kiro"


def test_blank_key_is_an_error_not_kiro(tmp_path):
    # Present but blank: config policy says error, never a silent default.
    out = _run(tmp_path, config="supervisor:\n  worker_command:\n")
    assert "backend" not in out and "worker_command is blank" in out["error"]


def test_no_config_file_defaults_to_kiro(tmp_path):
    assert _run(tmp_path)["backend"] == "kiro"


def test_malformed_config_is_an_error_not_kiro(tmp_path):
    out = _run(tmp_path, config="supervisor: [unclosed\n")
    assert "backend" not in out and "not valid YAML" in out["error"]


def test_unknown_config_value_is_refused_not_kiro(tmp_path):
    out = _run(tmp_path, config="supervisor:\n  worker_command: strandz\n")
    assert "backend" not in out and "strandz" in out["error"]


def test_env_overrides_config(tmp_path):
    out = _run(tmp_path, config="supervisor:\n  worker_command: kiro\n", env_cmd="strands")
    assert out["backend"] == "strands"


def test_empty_env_falls_through_to_config(tmp_path):
    out = _run(tmp_path, config="supervisor:\n  worker_command: strands\n", env_cmd="")
    assert out["backend"] == "strands"


def test_unknown_env_value_is_refused(tmp_path):
    out = _run(tmp_path, env_cmd="kiro-v9")
    assert "kiro-v9" in out["error"]


# ── command construction ─────────────────────────────────────────

def _cmd(tmp_path, *args, **kw):
    return _run(tmp_path, cmd={"args": list(args), "kw": kw})["cmd"]


def test_strands_command_shape(tmp_path):
    cmd = _cmd(tmp_path, "strands", "task/T-00008000", "do it", "NeptuneMemory",
               "--trust-all-tools")
    assert cmd == [sys.executable, str(REPO / "bin" / "strands-worker"),
                   "--task", "task/T-00008000", "do it"]
    assert Path(cmd[1]).is_file()


def test_plain_kiro_passes_no_engine_flag(tmp_path):
    cmd = _cmd(tmp_path, "kiro", "task/T-00008000", "do it", "NeptuneMemory",
               "--trust-all-tools --model 'x y'")
    assert cmd == ["kiro-cli", "chat", "--no-interactive", "--agent", "NeptuneMemory",
                   "--trust-all-tools", "--model", "x y", "do it"]
    assert "--agent-engine" not in cmd and "--task" not in cmd


@pytest.mark.parametrize("backend,engine", [("kiro-v2", "v2"), ("kiro-v3", "v3")])
def test_pinned_kiro_engine(tmp_path, backend, engine):
    cmd = _cmd(tmp_path, backend, "task/T-00008000", "do it", "NeptuneMemory", "")
    assert cmd == ["kiro-cli", "chat", "--no-interactive", "--agent", "NeptuneMemory",
                   "--agent-engine", engine, "do it"]


@pytest.mark.parametrize("opts", ["--trust-all-tools --agent-engine v2",
                                  "--agent-engine=v2 --trust-all-tools"])
@pytest.mark.parametrize("backend,engine", [("kiro-v2", "v2"), ("kiro-v3", "v3")])
def test_backend_engine_replaces_one_in_worker_options(tmp_path, backend, engine, opts):
    """worker_options carrying its own --agent-engine (as a live config
    does) must not give kiro-cli the flag twice; the backend's wins."""
    cmd = _cmd(tmp_path, backend, "task/T-00008000", "do it", "NeptuneMemory", opts)
    assert cmd == ["kiro-cli", "chat", "--no-interactive", "--agent", "NeptuneMemory",
                   "--agent-engine", engine, "--trust-all-tools", "do it"]


def test_plain_kiro_keeps_engine_from_worker_options(tmp_path):
    cmd = _cmd(tmp_path, "kiro", "task/T-00008000", "do it", "NeptuneMemory",
               "--trust-all-tools --agent-engine v2")
    assert cmd[-4:] == ["--trust-all-tools", "--agent-engine", "v2", "do it"]


def test_override_takes_precedence_and_gets_prompt_last(tmp_path):
    cmd = _cmd(tmp_path, "strands", "task/T-00008000", "do it", "NeptuneMemory", "",
               override="'/opt/my tools/fake-agent' --flag")
    assert cmd == ["/opt/my tools/fake-agent", "--flag", "do it"]


def test_override_honored_only_on_local_endpoint(tmp_path):
    local = _run(tmp_path, override_check=True, extra_env={
        "NEPTUNE_WORKER_CMD": "fake-agent", "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:8192"})
    assert local["override"] == "fake-agent"
    remote = _run(tmp_path, override_check=True, extra_env={
        "NEPTUNE_WORKER_CMD": "fake-agent", "NEPTUNE_ANALYTICS_ENDPOINT_URL": ""})
    assert remote["override"] is None


def test_override_does_not_need_a_valid_backend(tmp_path):
    # AutoSDE: with the override active, backend selection is not consulted.
    cmd = _cmd(tmp_path, None, "task/T-00008000", "do it", "NeptuneMemory", "",
               override="fake-agent")
    assert cmd == ["fake-agent", "do it"]


# ── supervisor agrees with worker-loop ───────────────────────────

def test_supervisor_and_worker_loop_share_one_backend_list():
    """Both import WORKER_BACKENDS from neptune_memory.config; neither keeps
    its own copy that could drift."""
    for path in (REPO / "bin" / "worker-supervisor", WORKER_LOOP):
        tree = ast.parse(path.read_text())
        assert not any(isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "WORKER_BACKENDS"
                                                         for t in n.targets) for n in tree.body), path
        assert any(isinstance(n, ast.ImportFrom) and n.module == "neptune_memory.config"
                   and any(a.name == "WORKER_BACKENDS" for a in n.names) for n in tree.body), path
