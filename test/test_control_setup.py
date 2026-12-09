# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for ``neptune-memory setup`` and ``neptune-memory uninstall``.

External effects (venv creation, bin/setup, the daemon unit, real harness
adapters) are stubbed; the registry, bindings, launcher link and auto-bind
state are real, under a temp HOME.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _control_env import REPO, cc_env  # noqa: E402,F401

from neptune_memory.control import (  # noqa: E402
    adapters, autobind, paths, registry, setup_cmd, uninstall,
)


def _setup_args(**over):
    base = dict(graph_id="", alias="", region="", profile="", account="", role="", provider="",
                replace=False, no_verify=True, no_bootstrap=True, harness=None, all_harnesses=False,
                skip_harness=None, no_auto_bind=False, no_harness=True, harness_graph="",
                bind_cwd="", daemon=False, no_daemon=True, yes=True)
    base.update(over)
    return argparse.Namespace(**base)


@pytest.fixture
def stubbed(cc_env, monkeypatch):
    """setup with the venv/launcher step and the doctor stubbed out."""
    calls = {"install": 0}

    def fake_install(root, *, yes):
        calls["install"] += 1
        return True

    monkeypatch.setattr(setup_cmd, "step_install", fake_install)
    monkeypatch.setattr(setup_cmd, "step_launchers", lambda root, **k: None)
    from neptune_memory.control import doctor

    monkeypatch.setattr(doctor, "collect", lambda opts: [{"name": "x", "status": "ok", "ok": True}])
    return calls


# --------------------------------------------------------------------- setup


def test_setup_registers_graph_and_prints_next_steps(stubbed, capsys):
    rc = setup_cmd.cmd_setup(_setup_args(graph_id="local", alias="loc", region="us-east-1"))
    out = capsys.readouterr().out
    assert rc == 0 and stubbed["install"] == 1
    data = registry.load()
    assert data["current_graph"] == "loc" and data["graphs"]["loc"]["graph_id"] == "local"
    assert "Next:" in out and "neptune-memory harness sync" in out


@pytest.mark.parametrize("created", ["neptune-memory", ""])
def test_setup_next_lines_name_the_kiro_agent_to_start(stubbed, monkeypatch, capsys, created):
    """kiro-cli's built-in agent is not a file in ~/.kiro/agents, so a plain
    `kiro-cli chat` gets no memory: the next steps name the agent to use."""
    monkeypatch.setattr(setup_cmd, "step_harnesses", lambda args, alias: ["kiro-cli"])
    monkeypatch.setattr(setup_cmd, "_created_kiro_agent", lambda: created)
    assert setup_cmd.cmd_setup(_setup_args(graph_id="local", alias="loc")) == 0
    out = capsys.readouterr().out.split("Next:")[1]
    assert f"kiro-cli chat --agent {created or '<agent>'}" in out
    assert "built-in agent" in out


def test_created_kiro_agent_reads_the_adapters_record(stubbed, cc_env):
    agents = cc_env.home / ".kiro" / "agents"
    agents.mkdir(parents=True)
    assert setup_cmd._created_kiro_agent() == ""
    f = agents / "neptune-memory.json"
    f.write_text("{}")
    registry.update_harness("kiro-cli", lambda rec: {
        **rec, "targets": {str(agents): {"created_agent": {"file": str(f)}}}})
    assert setup_cmd._created_kiro_agent() == "neptune-memory"
    f.unlink()
    assert setup_cmd._created_kiro_agent() == ""


def test_setup_fails_when_doctor_reports_errors(stubbed, monkeypatch):
    from neptune_memory.control import doctor

    monkeypatch.setattr(doctor, "collect", lambda opts: [{"name": "x", "status": "error", "ok": False}])
    assert setup_cmd.cmd_setup(_setup_args(graph_id="local", alias="loc")) == 1


def test_setup_without_a_graph_is_not_configured(stubbed, monkeypatch, capsys):
    monkeypatch.setattr(setup_cmd.sys.stdin, "isatty", lambda: False, raising=False)
    assert setup_cmd.cmd_setup(_setup_args()) == 78
    assert "no graph configured" in capsys.readouterr().err


def test_setup_imports_the_graph_this_host_uses(stubbed, monkeypatch):
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-example014")
    monkeypatch.setenv("NEPTUNE_GRAPH_REGION", "us-west-2")
    assert setup_cmd.cmd_setup(_setup_args()) == 0
    data = registry.load()
    entry = data["graphs"][data["current_graph"]]
    assert entry["graph_id"] == "g-example014" and entry["aws_region"] == "us-west-2"


def test_setup_keeps_an_existing_current_graph(stubbed):
    registry.add_graph("mine", {"graph_id": "g-example011", "aws_region": "eu-west-1"}, make_current=True)
    assert setup_cmd.cmd_setup(_setup_args()) == 0
    assert registry.load()["current_graph"] == "mine"


@pytest.mark.parametrize("alias", ["", "work"])
def test_setup_refuses_a_graph_id_that_differs_from_the_registered_alias(stubbed, capsys, tmp_path, monkeypatch, alias):
    """``--graph-id G`` for an alias registered to ANOTHER graph
    said "already registered" and set up against the old graph."""
    name = alias or "default"
    registry.add_graph(name, {"graph_id": "g-example011", "aws_region": "us-west-2"}, make_current=True)
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.chdir(proj)
    before = registry.load()
    rc = setup_cmd.cmd_setup(_setup_args(graph_id="g-example012", alias=alias, bind_cwd="S-00000abc"))
    err = capsys.readouterr().err
    assert rc != 0
    assert "g-example011" in err and "g-example012" in err
    assert "--replace" in err and "--alias" in err
    assert registry.load() == before  # nothing registered or bound
    assert not (proj / "neptune-memory-state").exists()


def test_setup_same_graph_id_for_a_registered_alias_is_a_no_op(stubbed):
    registry.add_graph("default", {"graph_id": "g-example011", "aws_region": "us-west-2"}, make_current=True)
    before = registry.load()
    assert setup_cmd.cmd_setup(_setup_args(graph_id="g-example011")) == 0
    assert registry.load()["graphs"] == before["graphs"]


def test_setup_same_graph_id_for_a_registered_alias_makes_it_current(stubbed, capsys):
    """``--graph-id G --alias X`` with X already registered to G
    said "already registered" and left ANOTHER graph current, so every later
    launch resolved to the wrong graph."""
    registry.add_graph("work", {"graph_id": "g-example011", "aws_region": "us-west-2"}, make_current=False)
    registry.add_graph("personal", {"graph_id": "g-example012", "aws_region": "us-west-2"}, make_current=True)
    before = registry.load()["graphs"]
    assert setup_cmd.cmd_setup(_setup_args(graph_id="g-example011", alias="work")) == 0
    data = registry.load()
    assert data["current_graph"] == "work"
    assert data["graphs"] == before  # nothing re-registered
    out = capsys.readouterr().out
    assert "work" in out and "personal" in out  # says it switched, and from what


def test_setup_same_graph_id_for_the_current_alias_says_nothing_changed(stubbed, capsys):
    registry.add_graph("work", {"graph_id": "g-example011", "aws_region": "us-west-2"}, make_current=True)
    assert setup_cmd.cmd_setup(_setup_args(graph_id="g-example011", alias="work")) == 0
    assert registry.load()["current_graph"] == "work"
    assert "now the current graph" not in capsys.readouterr().out


def test_setup_refuses_outside_a_checkout(cc_env, monkeypatch, capsys):
    monkeypatch.setattr(paths, "checkout_root", lambda: None)
    assert setup_cmd.cmd_setup(_setup_args()) == 1
    assert "checkout" in capsys.readouterr().err


def test_bootstrap_runs_bin_setup_bootstrap_only(cc_env, monkeypatch):
    registry.add_graph("prod", {"graph_id": "g-example014", "aws_region": "us-west-2"}, make_current=True)
    seen = {}

    class R:
        returncode, stdout, stderr = 0, "graph ok\nbucket ok\n", ""

    def fake_run(argv, **kw):
        seen["argv"], seen["env"] = argv, kw.get("env") or {}
        return R()

    monkeypatch.setattr(setup_cmd.subprocess, "run", fake_run)
    monkeypatch.setenv("NEPTUNE_MEMORY_HOME", "/somewhere/else")
    assert setup_cmd.step_bootstrap(REPO, "prod", yes=True) is True
    argv = seen["argv"]
    assert argv[1].endswith("bin/setup") and "--bootstrap-only" in argv
    assert argv[argv.index("--graph-id") + 1] == "g-example014"
    assert argv[argv.index("--region") + 1] == "us-west-2"
    assert "NEPTUNE_MEMORY_HOME" not in seen["env"]
    assert seen["env"]["NEPTUNE_GRAPH_ID"] == "g-example014"


def test_bootstrap_skips_the_local_test_graph(cc_env, monkeypatch):
    registry.add_graph("loc", {"graph_id": "local", "aws_region": "us-east-1"}, make_current=True)
    monkeypatch.setattr(setup_cmd.subprocess, "run", lambda *a, **k: pytest.fail("must not run bin/setup"))
    assert setup_cmd.step_bootstrap(REPO, "loc", yes=True) is True


def test_bootstrap_failure_is_reported(cc_env, monkeypatch):
    registry.add_graph("prod", {"graph_id": "g-example014", "aws_region": "us-east-1"}, make_current=True)

    class R:
        returncode, stdout, stderr = 1, "AccessDenied\n", ""

    monkeypatch.setattr(setup_cmd.subprocess, "run", lambda *a, **k: R())
    assert setup_cmd.step_bootstrap(REPO, "prod", yes=True) is False


def test_daemon_is_installed_by_default(stubbed, monkeypatch):
    from neptune_memory.control import daemon

    got = []
    monkeypatch.setattr(daemon, "install", lambda args: got.append(args.yes) or 0)
    assert setup_cmd.cmd_setup(_setup_args(graph_id="local", alias="loc", no_daemon=False)) == 0
    assert got == [True]
    got.clear()
    setup_cmd.cmd_setup(_setup_args(graph_id="local", alias="loc", replace=True, no_daemon=True))
    assert got == []


def test_bind_cwd_records_a_trusted_binding(stubbed, tmp_path, monkeypatch):
    proj = tmp_path / "proj"  # tmp_path is HOME's parent here: too broad to bind
    proj.mkdir()
    monkeypatch.chdir(proj)
    assert setup_cmd.cmd_setup(_setup_args(graph_id="local", alias="loc", bind_cwd="S-00000abc")) == 0
    b = registry.binding_for(proj)
    assert b.state == "bound" and b.scope.endswith("S-00000abc") and b.graph == "loc"


def test_r18_malformed_bind_cwd_is_reported_and_fails_setup(stubbed, tmp_path, monkeypatch, capsys):
    """``setup --bind-cwd notascope`` ended in a RegistryError traceback."""
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.chdir(proj)
    rc = setup_cmd.cmd_setup(_setup_args(graph_id="local", alias="loc", bind_cwd="notascope"))
    err = capsys.readouterr().err
    assert rc == setup_cmd.EX_FAIL
    assert "invalid scope" in err and "notascope" in err
    assert registry.binding_for(proj).state != "bound"


def test_r18_too_broad_bind_cwd_is_reported_and_fails_setup(stubbed, tmp_path, monkeypatch, capsys):
    """Registry.bind's RegistryError (too broad a cwd) was not caught."""
    monkeypatch.chdir(tmp_path)  # HOME's parent: too broad to bind
    rc = setup_cmd.cmd_setup(_setup_args(graph_id="local", alias="loc", bind_cwd="S-00000abc"))
    err = capsys.readouterr().err
    assert rc == setup_cmd.EX_FAIL
    assert "too broad" in err


# ----------------------------------------------------------------- uninstall


class FakeAdapter:
    def __init__(self, name):
        self.name, self.calls = name, []

    def uninstall(self, opts):
        self.calls.append(opts.yes)
        registry.forget_harness(self.name)
        return {"ok": True, "changes": ["removed"]}


@pytest.fixture
def recorded(cc_env, monkeypatch):
    table = {n: FakeAdapter(n) for n in ("kiro-cli", "claude-code")}
    monkeypatch.setattr(adapters, "get", lambda n: table[n])
    for n in table:
        registry.record_harness(n, {"effects": ["x"]})
    from neptune_memory.control import daemon

    monkeypatch.setattr(daemon, "uninstall", lambda args: table.setdefault("_daemon", []).append(1) or 0)
    monkeypatch.delenv(autobind.ENV_OFF, raising=False)
    return table


def _un_args(**over):
    base = dict(all=False, harness=None, keep_daemon=False, purge_registry=False, yes=True)
    base.update(over)
    return argparse.Namespace(**base)


def test_uninstall_needs_a_selection(recorded, capsys):
    assert uninstall.cmd_uninstall(_un_args(yes=True)) == 1
    assert "claude-code, kiro-cli" in capsys.readouterr().err


def test_uninstall_purge_registry_alone_explains_why_it_refuses(recorded, tmp_path, capsys):
    """``--purge-registry`` alone said only "nothing selected".
    It stays an addition to --all / --harness (purging under bound harnesses
    leaves them starting an MCP server with no graph), but now says so."""
    registry.add_graph("loc", {"graph_id": "local", "aws_region": "us-east-1"}, make_current=True)
    proj = tmp_path / "proj"
    proj.mkdir()
    registry.bind(proj, "S-00000abc", "loc")
    before = registry.load()
    assert uninstall.cmd_uninstall(_un_args(purge_registry=True)) == 1
    err = capsys.readouterr().err
    assert "--purge-registry" in err and "--all" in err and "--harness NAME" in err
    assert "graph remove" in err and "scope unbind" in err
    assert registry.load() == before
    assert recorded["kiro-cli"].calls == [] and recorded["claude-code"].calls == []
    assert "_daemon" not in recorded and (proj / "neptune-memory-state" / "scope-id").exists()


def test_uninstall_purge_registry_help_says_it_is_an_addition(cc_env, capsys):
    import argparse as _ap

    parser = _ap.ArgumentParser(prog="neptune-memory")
    uninstall.register(parser.add_subparsers(), None)
    with pytest.raises(SystemExit):
        parser.parse_args(["uninstall", "--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "with --all or --harness NAME" in out
    assert "graph remove" in out and "scope unbind" in out


def test_uninstall_all_reverses_everything_recorded(recorded, cc_env):
    link = paths.local_bin() / "neptune-memory"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(REPO / "bin" / "neptune-memory")
    assert uninstall.cmd_uninstall(_un_args(all=True)) == 0
    assert recorded["kiro-cli"].calls == [True] and recorded["claude-code"].calls == [True]
    assert recorded["_daemon"] == [1]
    assert not link.exists() and not link.is_symlink()
    data = registry.load()
    assert data["harnesses"] == {}
    assert autobind.enabled(data) is False  # nothing is re-added
    assert set(registry.harness_optouts(data)) == {"kiro-cli", "claude-code"}


def test_uninstall_all_fails_when_the_launcher_link_cannot_be_removed(recorded, monkeypatch, capsys):
    """A failed unlink of our
    ~/.local/bin/neptune-memory only warned, and uninstall still exited 0."""
    link = paths.local_bin() / "neptune-memory"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(REPO / "bin" / "neptune-memory")
    real_unlink = os.unlink

    def unlink(p, *a, **kw):
        if str(p) == str(link):
            raise PermissionError(13, "Permission denied")
        return real_unlink(p, *a, **kw)

    monkeypatch.setattr(uninstall.os, "unlink", unlink)
    assert uninstall.cmd_uninstall(_un_args(all=True, keep_daemon=True)) == 1
    assert link.is_symlink()
    out = capsys.readouterr().out
    assert f"could not remove {link}" in out
    # What next, and the summary names it.
    assert "re-run `neptune-memory uninstall --all`" in out
    assert f"(and {link}, which could not be removed)" in out


def test_uninstall_keeps_a_launcher_link_that_is_not_ours(recorded, tmp_path):
    other = tmp_path / "other-neptune-memory"
    other.write_text("#!/bin/sh\n")
    link = paths.local_bin() / "neptune-memory"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(other)
    uninstall.cmd_uninstall(_un_args(all=True, keep_daemon=True))
    assert link.is_symlink() and "_daemon" not in recorded


def test_uninstall_one_harness_only(recorded):
    assert uninstall.cmd_uninstall(_un_args(harness=["claude-code"])) == 0
    assert recorded["claude-code"].calls == [True] and recorded["kiro-cli"].calls == []
    assert autobind.enabled() is True and "_daemon" not in recorded


def test_uninstall_all_with_harness_is_a_usage_error(recorded, capsys):
    """--all --harness NAME tore down the daemon/link while
    leaving the other recorded bindings; the combination is refused."""
    assert uninstall.cmd_uninstall(_un_args(all=True, harness=["kiro-cli"])) == 2
    assert recorded["kiro-cli"].calls == [] and recorded["claude-code"].calls == []
    assert "_daemon" not in recorded
    assert "--all" in capsys.readouterr().err


def test_uninstall_purge_registry_forgets_graphs_and_bindings(recorded, tmp_path):
    registry.add_graph("loc", {"graph_id": "local", "aws_region": "us-east-1"}, make_current=True)
    proj = tmp_path / "proj"
    proj.mkdir()
    registry.bind(proj, "S-00000abc", "loc")
    scope_file = proj / "neptune-memory-state" / "scope-id"
    assert scope_file.exists()
    assert uninstall.cmd_uninstall(_un_args(all=True, purge_registry=True)) == 0
    data = registry.load()
    assert data["graphs"] == {} and data["bindings"] == {} and data["current_graph"] == ""
    assert not scope_file.exists()


def test_uninstall_refuses_without_confirmation_off_a_terminal(recorded, monkeypatch, capsys):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    assert uninstall.cmd_uninstall(_un_args(all=True, yes=False)) == 2
    assert recorded["kiro-cli"].calls == []
    assert "--yes" in capsys.readouterr().err


def test_setup_and_uninstall_are_registered_commands(cc_env):
    from neptune_memory.control import cli

    parser = cli.build_parser()
    args = parser.parse_args(["setup", "--graph-id", "local", "--no-daemon", "--yes"])
    assert args.func is setup_cmd.cmd_setup and args.no_daemon is True
    args = parser.parse_args(["uninstall", "--all", "--yes"])
    assert args.func is uninstall.cmd_uninstall
    assert os.path.basename(str(paths.launcher(paths.checkout_root()))) == "neptune-memory"


# ------------------------------------------------- bin/setup --bootstrap-only


def _run_bin_setup_main(monkeypatch, argv, **stubs):
    """Run bin/setup's ``__main__`` block in-process with module-level stubs
    (each stub is a factory called with the loaded module).

    bin/setup has no main: load it as a module (defs only), patch its
    globals, then exec just the ``if __name__ == "__main__":`` block in the
    same namespace, so fail's counter and the branch read one dict. Steps
    that write outside a test's temp dirs (the global git excludes, the
    global procedures, CloudWatch, the episode-index unit) are stubbed unless
    a test passes its own.
    """
    import importlib.machinery
    import importlib.util

    path = str(REPO / "bin" / "setup")
    loader = importlib.machinery.SourceFileLoader("bin_setup_c2_19", path)
    spec = importlib.util.spec_from_loader("bin_setup_c2_19", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    noop = lambda m: lambda *a, **k: None  # noqa: E731
    for name in ("_ensure_state_gitignore", "_install_global_procedures", "_ensure_cloudwatch_logs",
                 "_ensure_daemon", "_embedding_preflight", "_ensure_embedding_gitignore"):
        stubs.setdefault(name, noop)
    for name, fn in stubs.items():
        if fn is not None:
            setattr(mod, name, fn(mod))
    src = Path(path).read_text()
    head, sep, tail = src.partition('\nif __name__ == "__main__":')
    code = compile("\n" * head.count("\n") + sep.lstrip("\n") + tail, path, "exec")
    ns = mod.__dict__
    monkeypatch.setitem(ns, "__name__", "__main__")
    monkeypatch.setattr(sys, "argv", [path] + argv)
    with pytest.raises(SystemExit) as exc:
        exec(code, ns)
        raise SystemExit(0)
    return exc.value.code or 0, mod


_NO_LOCAL = dict(_ensure_local_dirs=lambda m: lambda *a, **k: None,
                 _ensure_config=lambda m: lambda: None)


def test_bin_setup_bootstrap_only_exits_nonzero_after_a_bootstrap_failure(monkeypatch, capsys):
    """Fail only prints, so --bootstrap-only reported a failed
    graph bootstrap as "ready" with exit 0. It runs the bootstrap in strict
    mode, where failures are counted instead of warned or exited."""
    calls = []
    rc, _ = _run_bin_setup_main(
        monkeypatch, ["--bootstrap-only", "--graph-id", "g-example014", "--region", "us-west-2"],
        _bootstrap_graph_and_s3=lambda m: lambda gid, region, strict=False, embedding_config="unset": (
            calls.append((gid, strict, embedding_config)), m.fail("S3 bucket setup failed: boom")),
        **_NO_LOCAL)
    out = capsys.readouterr()
    # No selection and no saved file: bootstrap gets None, so it uses the
    # launcher's per-graph pin from the environment.
    assert calls == [("g-example014", True, None)]
    assert rc == 1, out.out
    assert "S3 bucket setup failed: boom" in out.out and "ready" not in out.out


def test_bin_setup_bootstrap_only_passes_the_selection_to_bootstrap(monkeypatch, tmp_path):
    """The provider chosen on the command line is the one bootstrap checks."""
    import json

    target = tmp_path / "target"
    calls = []
    rc, _ = _run_bin_setup_main(
        monkeypatch, ["--bootstrap-only", "--graph-id", "g-example014", "--target", str(target),
                      "--embedding-provider", "titan"],
        _bootstrap_graph_and_s3=lambda m: lambda gid, region, strict=False, embedding_config="unset": (
            calls.append(embedding_config)),
        **_NO_LOCAL)
    assert rc == 0
    saved = target / ".neptune-memory-embedding.json"
    assert calls == [saved]
    assert json.loads(saved.read_text())["provider"] == "titan"


def test_bin_setup_bootstrap_only_still_exits_zero_on_success(monkeypatch, capsys):
    rc, _ = _run_bin_setup_main(
        monkeypatch, ["--bootstrap-only", "--graph-id", "g-example014"],
        _bootstrap_graph_and_s3=lambda m: lambda *a, **k: None, **_NO_LOCAL)
    assert rc == 0
    assert "Graph g-example014 ready" in capsys.readouterr().out


@pytest.mark.parametrize("daemon_ok", [True, False])
def test_bin_setup_bootstrap_only_installs_the_episode_index_daemon(monkeypatch, capsys, daemon_ok):
    """`neptune-memory setup` runs
    `bin/setup --bootstrap-only`, which never started the episode-index
    daemon, so GraphSearch lost its keyword half on every control-center
    install. It runs _ensure_daemon (the supervised unit a full install
    writes) after the local dirs; a daemon failure only warns, as there."""
    ran = []
    rc, _ = _run_bin_setup_main(
        monkeypatch, ["--bootstrap-only", "--graph-id", "g-example016"],
        _bootstrap_graph_and_s3=lambda m: lambda *a, **k: None,
        _ensure_local_dirs=lambda m: lambda *a, **k: ran.append("local_dirs"),
        _ensure_daemon=lambda m: lambda: ran.append("daemon") or daemon_ok,
        _ensure_config=lambda m: lambda: ran.append("config"))
    assert ran == ["local_dirs", "daemon", "config"]
    assert rc == 0 and "Graph g-example016 ready" in capsys.readouterr().out


class _DeniedSession:
    """boto3.Session stand-in whose schema bootstrap is denied."""

    def __init__(self, *a, **k):
        raise PermissionError("AccessDenied: not authorized to ExecuteQuery")


def _patch_session(monkeypatch, cls):
    import boto3

    real = type("_S", (cls, boto3.Session), {})  # a real type: other importers annotate with it
    monkeypatch.setattr(boto3, "Session", real)


def test_bin_setup_bootstrap_only_counts_a_schema_bootstrap_exception(monkeypatch, capsys):
    """A non-RuntimeError from the schema bootstrap (e.g. a
    botocore AccessDenied) was only warned, so --bootstrap-only said ready."""
    _patch_session(monkeypatch, _DeniedSession)
    noop = lambda m: lambda *a, **k: None  # noqa: E731
    rc, _ = _run_bin_setup_main(
        monkeypatch, ["--bootstrap-only", "--graph-id", "g-example014", "--region", "us-west-2"],
        _check_graph=lambda m: lambda *a, **k: True, _ensure_bucket=noop, _ensure_s3v_index=noop,
        **_NO_LOCAL)
    out = capsys.readouterr().out
    assert "Bootstrap failed: AccessDenied" in out
    assert rc == 1, out
    assert "ready" not in out


#: The full install checks the graph once before any write; a test whose
#: graph answers stubs that check.
_GRAPH_OK = lambda m: lambda *a, **k: True  # noqa: E731


def _run_full_install(monkeypatch, tmp_path, ran=None, **stubs):
    """Run bin/setup's full install path with every side-effecting step stubbed
    except the agent-config writes, which land under a temp target and HOME.
    *ran* records the later local steps, the supervisor included."""
    home = tmp_path / "home"
    target = tmp_path / "proj"
    home.mkdir()
    target.mkdir()
    monkeypatch.setenv("HOME", str(home))
    ran = [] if ran is None else ran
    noop = lambda m: lambda *a, **k: None  # noqa: E731
    rec = lambda step: lambda m: lambda *a, **k: ran.append(step)  # noqa: E731
    base = dict(
        _deploy_package=noop, _ensure_state_gitignore=noop,
        _warn_stale_host_scope=noop, _write_role_configs=noop, _deploy_skill=noop,
        _seed_steering_resources=lambda m: lambda resources, *a, **k: resources,
        _ensure_local_dirs=noop, _ensure_daemon=rec("daemon"), _ensure_config=noop,
        _ensure_kiro_memory_disabled=noop, _ensure_supervisor_cron=noop,
        _ensure_supervisor=rec("supervisor"))
    base.update(stubs)
    return _run_bin_setup_main(
        monkeypatch, ["--target", str(target), "--graph-id", "g-example014", "--region", "us-west-2",
                      "--no-slack-bridge"], **base)


def test_bin_setup_install_keeps_warning_on_a_failed_schema_bootstrap(monkeypatch, capsys, tmp_path):
    """Agents are often launched with
    `bin/setup && kiro-cli chat`, so a full install must keep mainline's
    behaviour: a failed schema bootstrap (a throttle, a hiccup) is a warning
    and setup exits 0. Only --bootstrap-only counts it."""
    _patch_session(monkeypatch, _DeniedSession)
    noop = lambda m: lambda *a, **k: None  # noqa: E731
    ran = []
    rc, _ = _run_full_install(monkeypatch, tmp_path, ran, _check_graph=lambda m: lambda *a, **k: True,
                              _ensure_bucket=noop, _ensure_s3v_index=noop)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "⚠ Bootstrap failed: AccessDenied" in out
    assert "Launch: NEPTUNE_GRAPH_ID=g-example014" in out
    assert ran == ["daemon", "supervisor"]


def test_bin_setup_install_stops_on_an_unreachable_graph_before_the_supervisor(monkeypatch, capsys,
                                                                              tmp_path):
    """An unreachable graph on the full
    install path exits before anything later runs, as on mainline, so no
    supervisor is started for a graph that does not answer."""
    _patch_session(monkeypatch, _UnreachableSession)
    ran = []
    rc, _ = _run_full_install(monkeypatch, tmp_path, ran)
    out = capsys.readouterr()
    assert rc == 1, out
    assert "Graph not reachable: Could not connect" in out.out + out.err
    assert "supervisor" not in ran and "Launch:" not in out.out


def test_bin_setup_install_still_exits_zero_after_a_clean_bootstrap(monkeypatch, capsys, tmp_path):
    # A warning is not a failure: it must not stop the install.
    rc, _ = _run_full_install(
        monkeypatch, tmp_path, _check_graph=_GRAPH_OK,
        _bootstrap_graph_and_s3=lambda m: lambda *a, **k: m.warn("CloudWatch log group exists"))
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "Launch: NEPTUNE_GRAPH_ID=g-example014" in out


def _s3vectors_session(code):
    """A boto3.Session whose s3vectors calls fail with the ClientError *code*,
    as a CI role with no s3vectors permissions gets them."""
    import boto3
    from botocore.exceptions import ClientError

    class _Exceptions:
        class ConflictException(Exception):
            pass

    class _Client:
        exceptions = _Exceptions

        def _denied(self, op):
            raise ClientError({"Error": {"Code": code, "Message": "not authorized"}}, op)

        def create_vector_bucket(self, **kw):
            self._denied("CreateVectorBucket")

        def create_index(self, **kw):
            self._denied("CreateIndex")

    class _Session(boto3.Session):  # a real type: other importers annotate with it
        def __init__(self, *a, **k):
            pass

        def client(self, name, *a, **k):
            assert name == "s3vectors", name
            return _Client()

    return _Session


def _only_the_s3vectors_step(m):
    return lambda gid, region, strict=False, check=True, embedding_config=None: m._ensure_s3v_index(
        f"neptune-memory-{gid}", region=region)


def test_bin_setup_bootstrap_only_warns_when_s3vectors_is_denied(monkeypatch, capsys):
    """A CI role with no s3vectors permissions made --bootstrap-only exit 1,
    because a counted failure fails it. S3Vectors is the cold tier: a denied
    permission is a warning, as it is for CloudWatch Logs, and setup finishes."""
    import boto3

    monkeypatch.setattr(boto3, "Session", _s3vectors_session("AccessDeniedException"))
    rc, _ = _run_bin_setup_main(
        monkeypatch, ["--bootstrap-only", "--graph-id", "g-example014", "--region", "us-west-2"],
        _bootstrap_graph_and_s3=_only_the_s3vectors_step, **_NO_LOCAL)
    out = capsys.readouterr()
    assert rc == 0, out
    assert "⚠ S3Vectors" in out.out and "AccessDeniedException" in out.out
    assert "✗" not in out.out and "Graph g-example014 ready" in out.out


def test_bin_setup_install_finishes_when_s3vectors_is_denied(monkeypatch, capsys, tmp_path):
    """The same denied S3Vectors permission on the full install path, as the
    CI shards run bin/setup."""
    import boto3

    monkeypatch.setattr(boto3, "Session", _s3vectors_session("AccessDeniedException"))
    rc, _ = _run_full_install(monkeypatch, tmp_path, _check_graph=_GRAPH_OK,
                              _bootstrap_graph_and_s3=_only_the_s3vectors_step)
    out = capsys.readouterr()
    assert rc == 0, out
    assert "⚠ S3Vectors" in out.out and "Launch: NEPTUNE_GRAPH_ID=g-example014" in out.out


def test_bin_setup_still_counts_other_s3vectors_errors(monkeypatch, capsys):
    """Only a denied permission is a warning: any other S3Vectors error is a
    failed setup step, as before."""
    import boto3

    monkeypatch.setattr(boto3, "Session", _s3vectors_session("ThrottlingException"))
    rc, _ = _run_bin_setup_main(
        monkeypatch, ["--bootstrap-only", "--graph-id", "g-example014", "--region", "us-west-2"],
        _bootstrap_graph_and_s3=_only_the_s3vectors_step, **_NO_LOCAL)
    out = capsys.readouterr()
    assert rc == 1, out
    assert "✗ S3Vectors setup failed" in out.out and "ThrottlingException" in out.out
    assert "ready" not in out.out


def _s3vectors_unavailable_session(where):
    """A boto3.Session with no reachable S3Vectors: *where* is "endpoint" (a
    region with no S3Vectors endpoint) or "service" (a botocore that does not
    know s3vectors)."""
    import boto3
    from botocore.exceptions import EndpointConnectionError, UnknownServiceError

    class _Client:
        class exceptions:
            class ConflictException(Exception):
                pass

        def create_vector_bucket(self, **kw):
            raise EndpointConnectionError(endpoint_url="https://s3vectors.ap-south-2.api.aws/")

        create_index = create_vector_bucket

    class _Session(boto3.Session):  # a real type: other importers annotate with it
        def __init__(self, *a, **k):
            pass

        def client(self, name, *a, **k):
            if where == "service":
                raise UnknownServiceError(service_name=name, known_service_names="s3")
            return _Client()

    return _Session


@pytest.mark.parametrize("where", ["endpoint", "service"])
def test_bin_setup_warns_when_s3vectors_is_unavailable(monkeypatch, capsys, where):
    """Only a denied S3Vectors permission was a warning. In a
    region with no S3Vectors endpoint, or with a botocore that does not know
    the service, the error was counted and setup failed, though the cold tier
    is optional. Both are warnings now, and setup finishes."""
    import boto3

    monkeypatch.setattr(boto3, "Session", _s3vectors_unavailable_session(where))
    rc, _ = _run_bin_setup_main(
        monkeypatch, ["--bootstrap-only", "--graph-id", "g-example014", "--region", "ap-south-2"],
        _bootstrap_graph_and_s3=_only_the_s3vectors_step, **_NO_LOCAL)
    out = capsys.readouterr()
    assert rc == 0, out
    assert "⚠ S3Vectors" in out.out and "not reachable in ap-south-2" in out.out
    assert "✗" not in out.out and "Graph g-example014 ready" in out.out


class _UnreachableSession:
    """boto3.Session stand-in for an unreachable graph endpoint."""

    def __init__(self, *a, **k):
        raise ConnectionError("Could not connect to the endpoint URL")


def test_bin_setup_bootstrap_only_counts_an_unreachable_graph(monkeypatch, capsys):
    """An unreachable graph exited --bootstrap-only through
    fatal, on stderr, which the control center's setup does not show, and
    before its local dirs and config.yaml. In strict mode it is a counted
    failure: the rest of the graph setup is skipped, the local steps still
    run, and the exit code is 1."""
    _patch_session(monkeypatch, _UnreachableSession)
    ran = []
    rec = lambda step: lambda m: lambda *a, **k: ran.append(step)  # noqa: E731
    rc, _ = _run_bin_setup_main(
        monkeypatch, ["--bootstrap-only", "--graph-id", "g-example014", "--region", "us-west-2"],
        _ensure_bucket=rec("bucket"), _ensure_s3v_index=rec("s3v"),
        _ensure_local_dirs=rec("dirs"), _ensure_config=rec("config"))
    out = capsys.readouterr()
    assert rc == 1, out
    assert "Graph not reachable: Could not connect" in out.out
    assert ran == ["dirs", "config"]
    assert "ready" not in out.out and "bootstrap failed (1 error(s) above)" in out.out


def test_bin_setup_bootstrap_only_names_the_partition_after_the_graph(monkeypatch, capsys, tmp_path):
    """_ensure_local_dirs named the dispatch partition after
    NEPTUNE_GRAPH_ID, which only a successful graph bootstrap exports. So with
    --graph-id, no NEPTUNE_GRAPH_ID and an unreachable graph, --bootstrap-only
    created dispatch/unknown, a partition doctor flags as polluted."""
    _patch_session(monkeypatch, _UnreachableSession)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("NEPTUNE_GRAPH_ID", raising=False)
    monkeypatch.delenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", raising=False)
    noop = lambda m: lambda *a, **k: None  # noqa: E731
    rc, _ = _run_bin_setup_main(
        monkeypatch, ["--bootstrap-only", "--graph-id", "g-example014", "--region", "us-west-2"],
        _ensure_bucket=noop, _ensure_s3v_index=noop, _ensure_config=noop)
    assert rc == 1, capsys.readouterr()
    dispatch = tmp_path / ".local" / "share" / "neptune-memory" / "dispatch"
    assert sorted(p.name for p in dispatch.iterdir()) == ["g-example014"]


def test_bin_setup_bootstrap_only_keeps_the_state_dir_out_of_git(monkeypatch, capsys, tmp_path):
    """USI: the control-center launcher writes neptune-memory-state/session-id
    wherever a server starts, and `neptune-memory setup` runs only
    --bootstrap-only, which did not add the pattern a full install adds."""
    _patch_session(monkeypatch, _UnreachableSession)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-gitconfig"))
    monkeypatch.delenv("NEPTUNE_GRAPH_ID", raising=False)
    noop = lambda m: lambda *a, **k: None  # noqa: E731
    _run_bin_setup_main(
        monkeypatch, ["--bootstrap-only", "--graph-id", "g-example014", "--region", "us-west-2"],
        _ensure_bucket=noop, _ensure_s3v_index=noop, _ensure_config=noop,
        _ensure_state_gitignore=None)
    ignore = tmp_path / ".config" / "git" / "ignore"
    assert "neptune-memory-state/" in ignore.read_text().splitlines(), capsys.readouterr()


def test_uninstall_all_fails_when_the_daemon_removal_returns_nonzero(recorded, monkeypatch):
    # daemon.uninstall reports a left-behind unit by its return code, not an
    # exception: uninstall must fail, not report success.
    from neptune_memory.control import daemon

    monkeypatch.setattr(daemon, "uninstall", lambda args: 1)
    assert uninstall.cmd_uninstall(_un_args(all=True)) == 1


def test_uninstall_purge_registry_refuses_while_another_harness_stays_bound(recorded, tmp_path, capsys):
    """``--harness kiro-cli --purge-registry`` cleared every graph
    and binding while claude-code stayed bound with no graph to start on."""
    registry.add_graph("loc", {"graph_id": "local", "aws_region": "us-east-1"}, make_current=True)
    proj = tmp_path / "proj"
    proj.mkdir()
    registry.bind(proj, "S-00000abc", "loc")
    before = registry.load()
    assert uninstall.cmd_uninstall(_un_args(harness=["kiro-cli"], purge_registry=True)) == 1
    err = capsys.readouterr().err
    assert "claude-code" in err and "--all" in err and "--purge-registry" in err
    assert registry.load() == before  # nothing unbound, nothing forgotten
    assert recorded["kiro-cli"].calls == [] and recorded["claude-code"].calls == []
    assert "kiro-cli" in registry.load()["harnesses"]
    # --harness repeated to name every recorded harness proceeds.
    assert uninstall.cmd_uninstall(_un_args(harness=["kiro-cli", "claude-code"], purge_registry=True)) == 0
    data = registry.load()
    assert data["graphs"] == {} and data["bindings"] == {} and data["harnesses"] == {}


def test_bin_setup_drops_the_control_centers_array_form_hooks():
    """The kiro-cli adapter's array-form hooks have no
    description, so this kept them as foreign hooks beside its own pair and
    every turn was captured twice. A user's own list hook still survives."""
    hooks = [
        {"name": "neptune-memory-prompt", "trigger": "userPromptSubmit",
         "action": {"type": "command",
                    "command": "/w/nm/bin/neptune-memory hook prompt --harness kiro-cli --agent a"}, "timeout": 15},
        {"name": "neptune-memory-stop", "trigger": "stop",
         "action": {"type": "command", "command": "'/w/nm/bin/neptune-memory' hook stop --harness kiro-cli"},
         "timeout": 15},
        {"trigger": "stop", "action": {"type": "command", "command": "/home/u/my-own-hook.sh"}},
    ]
    import importlib.machinery
    import importlib.util

    path = str(REPO / "bin" / "setup")
    loader = importlib.machinery.SourceFileLoader("bin_setup_array_hooks", path)
    spec = importlib.util.spec_from_loader("bin_setup_array_hooks", loader)
    setup_mod = importlib.util.module_from_spec(spec)
    loader.exec_module(setup_mod)
    merged = setup_mod._hooks_by_event(hooks, "/x/neptune-memory/hooks")
    assert merged == {"stop": [{"command": "/home/u/my-own-hook.sh"}]}


def _bad_config(m):
    from neptune_memory.config import ConfigError

    def _raise():
        raise ConfigError("config.yaml: supervisor.max_workers must be an int")
    return _raise


def test_r18_bootstrap_only_reports_a_config_error_on_stdout_with_the_summary(monkeypatch, capsys):
    """Under --bootstrap-only an invalid config.yaml went through
    fatal (stderr), which the control center's step_bootstrap does not show:
    it prints only the stdout tail. It is now a counted failure on stdout."""
    rc, _ = _run_bin_setup_main(
        monkeypatch, ["--bootstrap-only", "--graph-id", "g-example014", "--region", "us-west-2"],
        _bootstrap_graph_and_s3=lambda m: lambda *a, **k: None,
        _ensure_local_dirs=lambda m: lambda *a, **k: None, _ensure_config=_bad_config)
    out = capsys.readouterr()
    assert rc == 1, out
    assert "supervisor.max_workers must be an int" in out.out
    assert "Fix that file and re-run setup" in out.out
    assert "bootstrap failed (1 error(s) above)" in out.out and "ready" not in out.out
    assert out.err == ""


def test_r18_full_install_keeps_a_config_error_fatal(monkeypatch, capsys, tmp_path):
    """The full install path keeps mainline's behaviour: fatal on stderr,
    exit 1, nothing after the config step (the supervisor) runs."""
    ran = []
    rc, _ = _run_full_install(monkeypatch, tmp_path, ran, _check_graph=_GRAPH_OK,
                              _bootstrap_graph_and_s3=lambda m: lambda *a, **k: None,
                              _ensure_config=_bad_config)
    out = capsys.readouterr()
    assert rc == 1, out
    assert "supervisor.max_workers must be an int" in out.err
    assert "supervisor" not in ran and "Launch:" not in out.out


# ------------------------------------------------- opt-out flags


def test_r20_no_harness_still_applies_no_auto_bind(stubbed, monkeypatch):
    """``setup --no-harness --no-auto-bind`` returned before applying
    --no-auto-bind, leaving auto-bind on for the daemon to act on."""
    monkeypatch.delenv(autobind.ENV_OFF, raising=False)
    assert autobind.enabled()
    assert setup_cmd.cmd_setup(_setup_args(graph_id="local", alias="loc", no_auto_bind=True)) == 0
    assert autobind.enabled() is False


def test_r20_no_harness_still_records_skip_harness(stubbed, monkeypatch):
    """--skip-harness is an opt-out too: it must be recorded with --no-harness."""
    monkeypatch.delenv(autobind.ENV_OFF, raising=False)
    assert setup_cmd.cmd_setup(_setup_args(graph_id="local", alias="loc", skip_harness=["kiro-cli"])) == 0
    assert "kiro-cli" in registry.harness_optouts(registry.load())


def test_r20_refused_checkout_still_applies_opt_outs(cc_env, monkeypatch):
    """A refused checkout returned before --no-auto-bind / --skip-harness."""
    monkeypatch.delenv(autobind.ENV_OFF, raising=False)
    monkeypatch.setattr(setup_cmd, "code_source_ok", lambda args: False)
    args = _setup_args(no_harness=False, no_auto_bind=True, skip_harness=["claude-code"])
    assert setup_cmd.step_harnesses(args, "loc") == []
    assert autobind.enabled() is False
    assert "claude-code" in registry.harness_optouts(registry.load())


def test_r17_setup_import_keeps_an_explicit_default_region(stubbed, monkeypatch, tmp_path):
    """Setup's import, like `graph import`,
    keeps a region the source set explicitly (us-east-1 here) when the graph
    cannot be verified, instead of taking the shell's AWS_DEFAULT_REGION."""
    from neptune_memory.control import pkgcli

    for k in ("NEPTUNE_GRAPH_REGION", "AWS_REGION", "KIROCREW_HOME"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(tmp_path / "no-kc"))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-example014")
    monkeypatch.setenv("NEPTUNE_GRAPH_REGION", registry.DEFAULT_REGION)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    monkeypatch.setattr(pkgcli, "preflight", lambda e: {"error": "no credentials", "checks": []})
    assert setup_cmd.cmd_setup(_setup_args(no_verify=False)) == 0
    data = registry.load()
    entry = data["graphs"][data["current_graph"]]
    assert entry["graph_id"] == "g-example014"
    assert entry["aws_region"] == registry.DEFAULT_REGION


def test_r19_setup_import_names_a_config_it_skipped(stubbed, monkeypatch, tmp_path, capsys):
    """Setup's import, like `graph import`,
    names a graph config it found but could not use, instead of moving on to
    the graph-id prompt without saying why."""
    import json as _json

    for k in ("NEPTUNE_GRAPH_ID", "KIROCREW_HOME"):
        monkeypatch.delenv(k, raising=False)
    kc = tmp_path / "kc"
    kc.mkdir()
    (kc / "config.json").write_text(_json.dumps({"graph_id": "bad id!"}))
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(kc))
    monkeypatch.setattr(setup_cmd.sys.stdin, "isatty", lambda: False, raising=False)
    setup_cmd.cmd_setup(_setup_args())
    out = capsys.readouterr()
    assert str(kc / "config.json") in out.out + out.err


def test_yes_at_a_terminal_says_it_records_standing_acceptance(cc_env, monkeypatch, tmp_path, capsys):
    """At a terminal, `setup --yes`
    records the checkout as accepted with no prompt, which is standing consent
    the daemon and harness sync act on later. Setup must say so."""
    from neptune_memory.control import checkout, paths

    monkeypatch.setattr(paths, "checkout_root", lambda: tmp_path)
    monkeypatch.setattr(checkout, "code_source",
                        lambda root: {"root": str(root), "branch": "feature", "sha": "abc1234"})
    monkeypatch.setattr(checkout, "unusual_notes", lambda src: ["branch feature is not the update channel"])
    monkeypatch.setattr(setup_cmd, "_interactive", lambda: True)
    accepted = []
    monkeypatch.setattr(checkout, "accept_checkout", accepted.append)
    assert setup_cmd.code_source_ok(_setup_args(yes=True)) is True
    assert accepted == [tmp_path]
    out = capsys.readouterr().out
    assert "--yes recorded this checkout as accepted" in out and "daemon" in out


def test_a_y_at_the_prompt_says_the_same_and_a_rerun_does_not_ask_again(cc_env, monkeypatch, tmp_path, capsys):
    """A "y" records the same standing acceptance as --yes but said nothing;
    the question did not say it is remembered; and a re-run asked again and
    said "recorded" again."""
    from neptune_memory.control import checkout, paths

    monkeypatch.setattr(paths, "checkout_root", lambda: tmp_path)
    monkeypatch.setattr(checkout, "code_source",
                        lambda root: {"root": str(root), "branch": "feature", "sha": "abc1234"})
    monkeypatch.setattr(checkout, "unusual_notes", lambda src: ["branch feature is not the update channel"])
    monkeypatch.setattr(setup_cmd, "_interactive", lambda: True)
    asked = []
    monkeypatch.setattr("builtins.input", lambda q: asked.append(q) or "y")
    assert setup_cmd.code_source_ok(_setup_args(yes=False)) is True
    out = capsys.readouterr().out
    assert len(asked) == 1 and "remembered" in asked[0]
    assert "recorded this checkout as accepted" in out and "--yes recorded" not in out
    assert setup_cmd.code_source_ok(_setup_args(yes=False)) is True   # re-run
    out = capsys.readouterr().out
    assert len(asked) == 1 and "accepted earlier" in out and "recorded this checkout" not in out


def test_r23_an_unrecorded_acceptance_installs_no_daemon(cc_env, monkeypatch, tmp_path):
    """When accept_checkout failed, code_source_ok returned True
    with neither flag set, so step_daemon installed a daemon whose own
    checkout_accepted gate then refuses to bind from that checkout."""
    from neptune_memory.control import checkout, paths

    monkeypatch.setattr(paths, "checkout_root", lambda: tmp_path)
    monkeypatch.setattr(checkout, "code_source",
                        lambda root: {"root": str(root), "branch": "feature", "sha": "abc1234"})
    monkeypatch.setattr(checkout, "unusual_notes", lambda src: ["branch feature is not the update channel"])
    monkeypatch.setattr(setup_cmd, "_interactive", lambda: True)

    def fail(root):
        raise registry.RegistryError("control.json is not writable")

    monkeypatch.setattr(checkout, "accept_checkout", fail)
    args = _setup_args(yes=True)
    assert setup_cmd.code_source_ok(args) is True
    assert getattr(args, "code_source_unrecorded", False) is True


def test_r28_setup_yes_honours_no_auto_bind_env(cc_env, monkeypatch, capsys):
    """`setup --yes` called autobind.sync(explicit=True)
    without checking NEPTUNE_MEMORY_NO_AUTO_BIND, so on a fleet host that set
    it, setup bound every detected harness anyway. It now binds nothing and
    says how to bind one; `--no-auto-bind` (bind now, nothing later) is
    unchanged."""
    calls = []
    monkeypatch.setattr(setup_cmd, "code_source_ok", lambda args: True)
    monkeypatch.setattr(autobind, "plan", lambda data=None: [
        {"name": "kiro-cli", "action": "install", "detected": True, "optout": False, "reason": "found"}])
    monkeypatch.setattr(autobind, "sync", lambda **kw: calls.append(kw) or {"results": []})
    monkeypatch.setenv(autobind.ENV_OFF, "1")
    assert setup_cmd.step_harnesses(_setup_args(no_harness=False, yes=True), "loc") == []
    assert calls == []
    assert "NEPTUNE_MEMORY_NO_AUTO_BIND is set" in capsys.readouterr().out
    monkeypatch.delenv(autobind.ENV_OFF)
    setup_cmd.step_harnesses(_setup_args(no_harness=False, yes=True, no_auto_bind=True), "loc")
    assert len(calls) == 1


@pytest.mark.parametrize("running,unit,keepalive,status,remedy", [
    (True, {"kind": "systemd", "label": "u", "path": "/p"}, True, "ok", ""),
    (True, {}, True, "warn", "neptune-memory setup"),        # unsupervised: gone at reboot
    (True, {}, False, "ok", ""),                             # nothing can keep it alive here
    (False, {}, True, "warn", "neptune-memory setup"),       # setup installs the unit
    (False, {"kind": "systemd", "label": "u", "path": "/p"}, True, "warn", "neptune-memory index start"),
])
def test_doctor_reports_whether_the_episode_index_is_kept_alive(cc_env, monkeypatch, running, unit, keepalive,
                                                               status, remedy):
    """Doctor said "ok" for
    an index started by hand with no unit (it stops at the next reboot) and
    sent a down index to `index start`, which also installs no unit."""
    from neptune_memory.control import services

    monkeypatch.setattr(services, "index_status", lambda: {"running": running, "socket": "/s", "pid": None,
                                                           "unit": unit, "error": ""})
    monkeypatch.setattr(services, "_index_keepalive_possible", lambda: keepalive)
    row = {r["name"]: r for r in services.doctor_rows()}["episode index"]
    assert (row["status"], row.get("remedy") or "") == (status, remedy), row
