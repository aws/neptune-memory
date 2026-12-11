# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The worker agent config a control-center install gives supervisor workers.

``bin/worker-loop`` runs an anonymous kiro worker with
``<checkout>/.kiro/agents/<worker_agent>.json`` only and fails the task when
that file is missing or unusable. ``neptune-memory setup`` wrote none, so on a
control-center-only install every task failed. These tests drive the REAL
``_stage_agent_config`` / ``_stop_hook_agent`` of bin/worker-loop against the
config ``workeragent`` writes, and the three places that write it.

Run: ``.venv/bin/python -m pytest -q test/test_control_workeragent.py``
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from _control_env import cc_env  # noqa: F401  (pytest fixture)
from neptune_memory.control import launch, output, registry, services, setup_cmd, update, workeragent
from test_control_setup import _setup_args, stubbed  # noqa: F401  (pytest fixture)
from test_control_update import advance, repo  # noqa: F401  (pytest fixture)

REPO = Path(__file__).resolve().parents[1]
WORKER_LOOP = REPO / "bin" / "worker-loop"


@pytest.fixture(scope="module")
def wl():
    loader = importlib.machinery.SourceFileLoader("worker_loop_wa", str(WORKER_LOOP))
    spec = importlib.util.spec_from_loader("worker_loop_wa", loader, origin=str(WORKER_LOOP))
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = str(WORKER_LOOP)
    sys.modules["worker_loop_wa"] = mod
    loader.exec_module(mod)
    return mod


def _checkout(tmp_path: Path, name: str = "ck") -> Path:
    """A fake checkout with an executable launcher (all desired() needs) and
    the checkout marker, so its launcher counts as one (adapters.base)."""
    root = tmp_path / name
    (root / "bin").mkdir(parents=True)
    (root / "neptune_memory").mkdir()
    (root / "bin" / "setup").write_text("#!/bin/sh\n")
    launcher = root / "bin" / "neptune-memory"
    launcher.write_text("#!/bin/sh\nexit 0\n")
    launcher.chmod(0o755)
    return root


def _cfg(root: Path, agent: str = "NeptuneMemory") -> Path:
    return root / ".kiro" / "agents" / f"{agent}.json"


# ------------------------------------------------- worker-loop accepts it


def test_worker_loop_stages_the_written_config(cc_env, tmp_path, monkeypatch, wl):
    """The config ensure() writes passes worker-loop's staging, and the staged
    copy carries the supervisor's graph identity: kiro-cli V3 gives the MCP
    server only the env block, so without it the server would resolve
    current_graph instead of this supervisor's graph."""
    root = _checkout(tmp_path)
    res = workeragent.ensure(root, agent="NeptuneMemory")
    assert res["ok"] and res["action"] == "written", res
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-example018")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
    monkeypatch.setenv("NEPTUNE_MEMORY_AWS_PROFILE", "nm")
    run = tmp_path / "run"
    run.mkdir()
    staged = json.loads(wl._stage_agent_config("NeptuneMemory", run, install_dir=root,
                                               mcp_env={"NEPTUNE_TASK_ID": "t"}).read_text())
    server = staged["mcpServers"]["neptune-memory"]
    assert server["command"] == str(root / "bin" / "neptune-memory")
    assert server["args"] == ["mcp", "serve", "--harness", "kiro-cli", "--agent", "worker"]
    env = server["env"]
    assert env["NEPTUNE_GRAPH_ID"] == "g-example018"
    assert env["AWS_DEFAULT_REGION"] == "eu-west-1" and env["NEPTUNE_MEMORY_AWS_PROFILE"] == "nm"
    assert env["NEPTUNE_TASK_ID"] == "t"
    # The install's own file keeps no graph: it is resolved per supervisor.
    assert "NEPTUNE_GRAPH_ID" not in json.loads(_cfg(root).read_text())["mcpServers"]["neptune-memory"]["env"]


def test_the_staged_config_carries_the_graph_region(cc_env, tmp_path, monkeypatch, wl):
    """ graph.py reads NEPTUNE_GRAPH_REGION first, and bin/setup's
    cron line carries only that variable for a graph outside us-east-1. The
    staged env block is the server's only channel on V3, so without the
    variable the worker's server would fall back to us-east-1. Every region
    variable envbuild exports is passed on."""
    from neptune_memory.control import envbuild

    root = _checkout(tmp_path)
    assert workeragent.ensure(root, agent="NeptuneMemory")["ok"]
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-example007")
    monkeypatch.setenv("NEPTUNE_GRAPH_REGION", "eu-west-1")
    for var in ("AWS_DEFAULT_REGION", "AWS_REGION"):
        monkeypatch.delenv(var, raising=False)
    run = tmp_path / "run"
    run.mkdir()
    staged = json.loads(wl._stage_agent_config("NeptuneMemory", run, install_dir=root,
                                               mcp_env={"NEPTUNE_TASK_ID": "t"}).read_text())
    env = staged["mcpServers"]["neptune-memory"]["env"]
    assert env["NEPTUNE_GRAPH_REGION"] == "eu-west-1"
    assert "AWS_DEFAULT_REGION" not in env and "AWS_REGION" not in env
    for var in ("NEPTUNE_GRAPH_REGION", "AWS_DEFAULT_REGION", "AWS_REGION"):
        assert var in envbuild._IDENTITY_VARS and var in wl._LAUNCHER_GRAPH_ENV, var


def test_the_prompt_is_saved_where_the_launcher_stop_hook_reads_it(cc_env, tmp_path, wl):
    """worker-loop saves the prompt in the state folder of the agent's stop
    hook; the launcher's hooks key that folder by their --agent."""
    root = _checkout(tmp_path)
    workeragent.ensure(root, agent="NeptuneMemory")
    folder = wl._stop_hook_agent("NeptuneMemory", root)
    assert folder == launch.hook_agent("NeptuneMemory", "kiro-cli", {}) == "NeptuneMemory"


def test_launcher_form_without_a_launcher_file_is_refused(cc_env, tmp_path, wl):
    root = _checkout(tmp_path)
    workeragent.ensure(root, agent="NeptuneMemory")
    (root / "bin" / "neptune-memory").unlink()
    run = tmp_path / "run"
    run.mkdir()
    with pytest.raises(wl.AgentConfigError):
        wl._stage_agent_config("NeptuneMemory", run, install_dir=root)


def test_graph_identity_is_not_added_to_a_bin_setup_config(cc_env, tmp_path, monkeypatch, wl):
    """bin/setup bakes its own graph env; worker-loop leaves that form as it was."""
    root = tmp_path / "inst"
    server = root / "neptune-memory" / "bin" / "mcp-server"
    server.parent.mkdir(parents=True)
    server.write_text("#!/bin/sh\n")
    _cfg(root).parent.mkdir(parents=True)
    _cfg(root).write_text(json.dumps({"mcpServers": {"neptune-memory": {
        "command": "python3", "args": [str(server)], "env": {"AWS_PROFILE": "baked"}}}}))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-example018")
    monkeypatch.setenv("AWS_PROFILE", "supervisor")
    run = tmp_path / "run"
    run.mkdir()
    env = json.loads(wl._stage_agent_config("NeptuneMemory", run, install_dir=root).read_text()
                     )["mcpServers"]["neptune-memory"]["env"]
    assert env == {"AWS_PROFILE": "baked"}


# ------------------------------------------------------------- ownership


def test_a_bin_setup_config_is_kept(cc_env, tmp_path):
    root = _checkout(tmp_path)
    p = _cfg(root)
    p.parent.mkdir(parents=True)
    text = json.dumps({"mcpServers": {"neptune-memory": {"command": "python3",
                                                         "args": ["/x/neptune-memory/bin/mcp-server"]}}})
    p.write_text(text)
    res = workeragent.ensure(root, agent="NeptuneMemory")
    assert res["ok"] and res["action"] == "kept", res
    assert p.read_text() == text


@pytest.mark.parametrize("content", ["{not json", json.dumps({"mcpServers": {}})])
def test_an_unreadable_or_foreign_config_is_left_alone(cc_env, tmp_path, content):
    root = _checkout(tmp_path)
    p = _cfg(root)
    p.parent.mkdir(parents=True)
    p.write_text(content)
    res = workeragent.ensure(root, agent="NeptuneMemory")
    assert not res["ok"], res
    assert p.read_text() == content


def test_ours_is_rewritten_only_when_it_changed(cc_env, tmp_path):
    root = _checkout(tmp_path)
    assert workeragent.ensure(root, agent="NeptuneMemory")["action"] == "written"
    p = _cfg(root)
    # kiro-cli re-renders hooks into the array form: still current.
    doc = json.loads(p.read_text())
    doc["hooks"] = [{"trigger": ev, "action": {"type": "command", "command": items[0]["command"]}}
                    for ev, items in doc["hooks"].items()]
    p.write_text(json.dumps(doc))
    before = p.read_text()
    assert workeragent.ensure(root, agent="NeptuneMemory")["action"] == "current"
    assert p.read_text() == before
    # A stale launcher path (the checkout moved): rewritten.
    doc["mcpServers"]["neptune-memory"]["command"] = "/old/bin/neptune-memory"
    p.write_text(json.dumps(doc))
    assert workeragent.ensure(root, agent="NeptuneMemory")["action"] == "written"
    assert json.loads(p.read_text())["mcpServers"]["neptune-memory"]["command"] == str(root / "bin" / "neptune-memory")


def test_a_symlinked_config_or_agents_dir_is_not_written_through(cc_env, tmp_path):
    root = _checkout(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / ".kiro").mkdir()
    (root / ".kiro" / "agents").symlink_to(outside)
    res = workeragent.ensure(root, agent="NeptuneMemory")
    assert not res["ok"] and "outside the checkout" in res["detail"], res
    assert not list(outside.iterdir())


def test_the_agent_name_comes_from_config_yaml(cc_env, tmp_path, monkeypatch):
    home = tmp_path / "nmhome"
    home.mkdir()
    (home / "config.yaml").write_text("supervisor:\n  worker_agent: MyWorker\n")
    monkeypatch.setenv("NEPTUNE_MEMORY_HOME", str(home))
    import neptune_memory.config as cfgmod

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", home / "config.yaml", raising=False)
    monkeypatch.setattr(cfgmod, "CONFIG_DIR", home, raising=False)
    assert workeragent.agent_name() == "MyWorker"
    root = _checkout(tmp_path)
    assert workeragent.ensure(root)["path"] == str(_cfg(root, "MyWorker"))


# ------------------------------------------------------- who writes it


def test_setup_writes_the_worker_config(stubbed, monkeypatch):
    seen = []
    monkeypatch.setattr(workeragent, "ensure", lambda root=None, **kw: seen.append(root) or
                        {"ok": True, "action": "written", "path": "p", "detail": "written"})
    assert setup_cmd.cmd_setup(_setup_args(graph_id="local", alias="loc", region="us-east-1")) == 0
    assert seen == [REPO], seen


def test_an_applied_update_refreshes_the_worker_config(cc_env, tmp_path):
    root = _checkout(tmp_path)
    assert update._refresh_checkout_services(root) == []
    assert _owner_of(root) == "ours"


def _owner_of(root: Path) -> str:
    return workeragent._owner(json.loads(_cfg(root, workeragent.WORKER_AGENT).read_text()))


def test_apply_runs_the_checkout_refresh_after_verify(repo, tmp_path, monkeypatch):
    """A real apply calls _refresh_checkout_services with the checkout, after
    verify and the harness refresh, before the daemon reload."""
    origin, work = repo
    advance(origin, tmp_path, {"README": "x\n"})
    events = []
    monkeypatch.setattr(update, "_verify", lambda root: events.append("verify") or (True, "ok"))
    monkeypatch.setattr(update, "_refresh_harnesses", lambda: events.append("harnesses") or [])
    monkeypatch.setattr(update, "_refresh_checkout_services",
                        lambda root, changed=None: events.append(("services", Path(root))) or [])
    monkeypatch.setattr(update, "_signal_daemon", lambda: events.append("signal") or "signalled")
    assert update.apply(work, {"interactive": True})["result"] == "applied"
    assert events == ["verify", "harnesses", ("services", Path(work)), "signal"], events


def test_ensure_supervisor_writes_the_worker_config_first(cc_env, monkeypatch):
    registry.add_graph("loc", {"graph_id": "local", "aws_region": "us-east-1"}, make_current=True)
    order = []
    monkeypatch.setattr(workeragent, "ensure", lambda root=None, **kw: order.append(("ensure", root)) or
                        {"ok": True, "action": "current", "path": "p", "detail": "current"})

    class FakePopen:
        def __init__(self, argv, **kw):
            order.append(("popen", argv[1]))

    monkeypatch.setattr(services.subprocess, "Popen", FakePopen)
    res = services.ensure_supervisor("loc")
    assert res["ok"], res
    assert [o[0] for o in order] == ["ensure", "popen"] and order[0][1] == REPO


def test_doctor_reports_a_missing_worker_config(cc_env, tmp_path):
    root = _checkout(tmp_path)
    row = workeragent.doctor_row(root)
    assert row["status"] == output.WARN and "missing" in row["detail"]
    workeragent.ensure(root, agent=workeragent.agent_name(root))
    assert workeragent.doctor_row(root)["status"] == output.OK


def test_the_config_does_not_depend_on_the_callers_environment(cc_env, tmp_path, monkeypatch):
    """A config written with NEPTUNE_MEMORY_CONTROL_DIR exported must
    not look stale to a caller without it (or the reverse)."""
    root = _checkout(tmp_path)
    agent = workeragent.agent_name()
    monkeypatch.setenv("NEPTUNE_MEMORY_CONTROL_DIR", str(tmp_path / "other-control"))
    assert workeragent.ensure(root, agent=agent)["action"] == "written"
    monkeypatch.delenv("NEPTUNE_MEMORY_CONTROL_DIR")
    assert workeragent.ensure(root, agent=agent)["action"] == "current"
    assert workeragent.doctor_row(root)["status"] == output.OK


def test_the_supervisors_control_dir_reaches_the_worker_server(cc_env, tmp_path, monkeypatch, wl):
    """The supervisor passes its control dir on; worker-loop copies it into a
    launcher-form worker's env block, so the server reads the same registry."""
    entry = {"graph_id": "local", "aws_region": "us-east-1"}
    env = services.supervisor_env(entry, environ={"PATH": "/usr/bin", "NEPTUNE_MEMORY_CONTROL_DIR": "/cc"})
    assert env["NEPTUNE_MEMORY_CONTROL_DIR"] == "/cc"
    root = _checkout(tmp_path)
    workeragent.ensure(root, agent="NeptuneMemory")
    monkeypatch.setenv("NEPTUNE_MEMORY_CONTROL_DIR", "/cc")
    run = tmp_path / "run"
    run.mkdir()
    staged = json.loads(wl._stage_agent_config("NeptuneMemory", run, install_dir=root).read_text())
    assert staged["mcpServers"]["neptune-memory"]["env"]["NEPTUNE_MEMORY_CONTROL_DIR"] == "/cc"


@pytest.mark.parametrize("server,ours", [
    ({"command": "LAUNCHER", "args": ["mcp", "serve", "--harness", "kiro-cli"]}, True),
    ({"command": "LAUNCHER", "args": ["hook", "stop"]}, False),
    ({"command": "LAUNCHER", "args": ["/x/nm-kirocrew-mcp-shim"]}, False),
    ({"command": "python3", "args": ["/x/neptune-memory/bin/mcp-server"]}, False),
])
def test_worker_loop_uses_the_control_centers_ownership_rule(cc_env, tmp_path, wl, server, ours):
    """worker-loop's launcher check is the shared mcp_entry_owner rule
    plus 'the launcher is executable', so the two cannot drift."""
    from neptune_memory.control.adapters import base

    launcher = str(_checkout(tmp_path) / "bin" / "neptune-memory")
    server = {**server, "command": launcher if server["command"] == "LAUNCHER" else server["command"]}
    assert wl._is_launcher_entry(server) is ours
    assert (base.mcp_entry_owner(server) == "launcher") is ours


def test_a_null_env_block_is_staged_not_crashed_on(cc_env, tmp_path, monkeypatch, wl):
    """``"env": null`` in a launcher-form config raised TypeError in
    staging (not AgentConfigError), which the task loop does not handle."""
    root = _checkout(tmp_path)
    workeragent.ensure(root, agent="NeptuneMemory")
    doc = json.loads(_cfg(root).read_text())
    doc["mcpServers"]["neptune-memory"]["env"] = None
    _cfg(root).write_text(json.dumps(doc))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-example018")
    run = tmp_path / "run"
    run.mkdir()
    env = json.loads(wl._stage_agent_config("NeptuneMemory", run, install_dir=root,
                                            mcp_env={"NEPTUNE_TASK_ID": "t"}).read_text()
                     )["mcpServers"]["neptune-memory"]["env"]
    assert env["NEPTUNE_GRAPH_ID"] == "g-example018" and env["NEPTUNE_TASK_ID"] == "t"


# ------------------------------------------- a dedicated worker agent name

_INTERACTIVE = {"name": "NeptuneMemory", "description": "my own agent",
                "mcpServers": {"my-tools": {"command": "my-tools-mcp"}},
                "resources": ["file://~/.kiro/steering/**/*.md"]}


def _bin_setup_config(root: Path) -> dict:
    return {"name": "NeptuneMemory", "mcpServers": {"neptune-memory": {
        "command": str(root / ".venv" / "bin" / "python3"), "args": [str(root / "bin" / "mcp-server")]}}}


def test_the_default_worker_config_does_not_shadow_an_interactive_agent(cc_env, tmp_path):
    """A worker config named NeptuneMemory in the checkout is what `kiro-cli
    --agent NeptuneMemory` started there loads instead of the user's global
    agent (none of its other MCP servers, no steering). With no worker_agent of their own,
    the control center writes NeptuneMemoryWorker and never touches a
    NeptuneMemory.json that is not its own."""
    root = _checkout(tmp_path)
    mine = _cfg(root)
    mine.parent.mkdir(parents=True)
    mine.write_text(json.dumps(_INTERACTIVE))
    before = mine.read_bytes()
    assert workeragent.resolve(root, "NeptuneMemory") == workeragent.WORKER_AGENT
    assert workeragent.resolve(root, "") == workeragent.WORKER_AGENT
    res = workeragent.ensure(root, agent=workeragent.resolve(root, "NeptuneMemory"))
    assert res["ok"] and res["path"] == str(_cfg(root, "NeptuneMemoryWorker")), res
    assert mine.read_bytes() == before
    assert _owner_of(root) == "ours"


def test_the_old_name_written_by_this_module_is_retired(cc_env, tmp_path):
    root = _checkout(tmp_path)
    assert workeragent.ensure(root, agent="NeptuneMemory")["action"] == "written"   # the name it wrote before
    assert workeragent.resolve(root, "NeptuneMemory") == workeragent.WORKER_AGENT
    res = workeragent.ensure(root, agent=workeragent.WORKER_AGENT)
    assert "removed" in res["detail"] and not _cfg(root).exists(), res
    assert _cfg(root, workeragent.WORKER_AGENT).is_file()


def test_the_old_name_is_retired_beside_a_current_worker_config(cc_env, tmp_path):
    """The old NeptuneMemory.json of ours was
    retired only when the worker config was written, so one left beside an
    already current NeptuneMemoryWorker.json shadowed the user's global agent
    forever."""
    root = _checkout(tmp_path)
    assert workeragent.ensure(root, agent=workeragent.WORKER_AGENT)["action"] == "written"
    worker = _cfg(root, workeragent.WORKER_AGENT).read_text()
    assert workeragent.ensure(root, agent="NeptuneMemory")["action"] == "written"   # the older name
    # Both of ours side by side, the worker one current (as an older module
    # that retired neither left them).
    _cfg(root, workeragent.WORKER_AGENT).write_text(worker)
    assert _cfg(root).is_file()
    res = workeragent.ensure(root, agent=workeragent.WORKER_AGENT)
    assert res["action"] == "current" and "removed" in res["detail"], res
    assert not _cfg(root).exists() and _cfg(root, workeragent.WORKER_AGENT).is_file()


def test_a_bin_setup_config_or_a_configured_name_keeps_its_name(cc_env, tmp_path):
    """Compatibility: a NeptuneMemory.json bin/setup wrote is what its workers
    run, and a worker_agent the user set is used as set."""
    root = _checkout(tmp_path)
    _cfg(root).parent.mkdir(parents=True)
    _cfg(root).write_text(json.dumps(_bin_setup_config(root)))
    assert workeragent.resolve(root, "NeptuneMemory") == "NeptuneMemory"
    assert workeragent.resolve(root, "MyWorker") == "MyWorker"
    assert workeragent.ensure(root, agent=workeragent.resolve(root, "NeptuneMemory"))["action"] == "kept"
    assert not _cfg(root, workeragent.WORKER_AGENT).exists()


def test_the_worker_config_is_retired_when_bin_setup_takes_the_name_back(cc_env, tmp_path):
    """`neptune-memory setup` wrote NeptuneMemoryWorker.json, then bin/setup
    wrote its NeptuneMemory.json; the name resolves back to NeptuneMemory and
    the worker file stayed forever (and was published by --global-agents). ensure() removes it; a user's own file
    under that name is kept."""
    root = _checkout(tmp_path)
    assert workeragent.ensure(root)["action"] == "written"
    worker = _cfg(root, workeragent.WORKER_AGENT)
    assert worker.is_file()
    _cfg(root).write_text(json.dumps(_bin_setup_config(root)))
    agent = workeragent.resolve(root, "NeptuneMemory")
    assert agent == "NeptuneMemory"
    res = workeragent.ensure(root, agent=agent)
    assert res["ok"] and res["action"] == "kept" and "removed" in res["detail"], res
    assert not worker.exists()
    worker.write_text(json.dumps({"name": workeragent.WORKER_AGENT}))   # not ours
    assert "removed" not in workeragent.ensure(root, agent=agent)["detail"]
    assert worker.exists()


@pytest.fixture(scope="module")
def sup_mod():
    path = REPO / "bin" / "worker-supervisor"
    loader = importlib.machinery.SourceFileLoader("worker_supervisor_wa", str(path))
    spec = importlib.util.spec_from_loader("worker_supervisor_wa", loader, origin=str(path))
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = str(path)
    loader.exec_module(mod)
    return mod


def test_the_supervisor_launches_workers_under_the_config_name(cc_env, tmp_path, monkeypatch, sup_mod, wl):
    """The control center starts the supervisor with no --worker-agent: it
    must pick the name of the file setup/update wrote, or every task fails
    (worker-loop needs <checkout>/.kiro/agents/<name>.json)."""
    root = _checkout(tmp_path)
    monkeypatch.setattr(sup_mod, "_CODE_ROOT", str(root))
    # Not a git checkout (an installed package's copy): config.yaml's name.
    assert sup_mod._default_worker_agent("NeptuneMemory") == "NeptuneMemory"
    (root / ".git").mkdir()
    name = sup_mod._default_worker_agent("NeptuneMemory")
    assert name == workeragent.WORKER_AGENT
    workeragent.ensure(root, agent=workeragent.agent_name(root))
    run = tmp_path / "run"
    run.mkdir()
    assert wl._stage_agent_config(name, run, install_dir=root, mcp_env={}).is_file()
    assert sup_mod._default_worker_agent("MyWorker") == "MyWorker"
    _cfg(root).write_text(json.dumps(_bin_setup_config(root)))
    assert sup_mod._default_worker_agent("NeptuneMemory") == "NeptuneMemory"


@pytest.mark.parametrize("how", ["not-executable", "gone"])
def test_staging_names_the_launcher_when_it_cannot_run(cc_env, tmp_path, wl, how):
    """A launcher-form entry whose launcher is not
    executable (or gone, which the strict launcher check now reads as not
    ours) fell into the script check and said "MCP server script ['mcp'] not
    found". The error names the launcher instead."""
    root = _checkout(tmp_path)
    workeragent.ensure(root, agent="NeptuneMemory")
    launcher = root / "bin" / "neptune-memory"
    if how == "not-executable":
        launcher.chmod(0o644)
    else:
        doc = json.loads(_cfg(root).read_text())
        doc["mcpServers"]["neptune-memory"]["command"] = str(tmp_path / "moved" / "bin" / "neptune-memory")
        _cfg(root).write_text(json.dumps(doc))
    run = tmp_path / "run"
    run.mkdir()
    with pytest.raises(wl.AgentConfigError) as exc:
        wl._stage_agent_config("NeptuneMemory", run, install_dir=root)
    assert "MCP launcher" in str(exc.value) and "['mcp']" not in str(exc.value), exc.value
