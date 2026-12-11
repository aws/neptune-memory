# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""bin/setup's handling of the graph's AWS region.

A graph outside us-east-1 needs its region in three places: setup's own AWS
calls, every agent config's MCP env (NEPTUNE_GRAPH_REGION), and the supervisor
cron line the worker fleet starts from. These tests pin all three, plus the
rule that a plain re-run keeps a region an earlier run wrote.
"""
import importlib.machinery
import importlib.util
import json
import os
import types
import subprocess

import pytest

from neptune_memory import graph

_SETUP = os.path.join(os.path.dirname(__file__), "..", "bin", "setup")
# A private module name: other suites load bin/setup as "bin_setup", and
# sharing that sys.modules slot makes patches land on the wrong object.
_loader = importlib.machinery.SourceFileLoader("bin_setup_region", _SETUP)
_spec = importlib.util.spec_from_loader("bin_setup_region", _loader)
_mod = importlib.util.module_from_spec(_spec)
_loader.exec_module(_mod)


@pytest.fixture
def clean_region_env(monkeypatch):
    for name in ("NEPTUNE_GRAPH_REGION", "AWS_DEFAULT_REGION", "AWS_REGION"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.fixture
def offline(setup_offline):
    """setup_offline for this module's bin/setup copy: every host step
    (graph/S3 bootstrap, CloudWatch log groups, daemon, supervisor) is
    stubbed, and any AWS call fails the test."""
    return lambda: setup_offline(_mod)


def _install(offline, target, region, sibling=False, graph_id="g-test123"):
    """Run install() offline (the setup_offline host steps stubbed).

    Returns the stubs for _bootstrap_graph_and_s3 (the region setup's own
    AWS calls use) and _ensure_supervisor_cron (the worker cron's region).
    """
    agent_dir = target / ".kiro" / "agents"
    if sibling:
        agent_dir.mkdir(parents=True, exist_ok=True)
        (agent_dir / "NeptuneMemoryCustom.json").write_text(json.dumps(
            {"name": "NeptuneMemoryCustom",
             "mcpServers": {"neptune-memory": {"command": "python3", "args": ["/old"],
                                               "env": {}}}}))
    stubs = offline()
    _mod.install(str(target), graph_id=graph_id, region=region)
    return stubs["_bootstrap_graph_and_s3"], stubs["_ensure_supervisor_cron"]


def _region_in(path):
    cfg = json.loads(path.read_text())
    return cfg["mcpServers"]["neptune-memory"].get("env", {}).get("NEPTUNE_GRAPH_REGION")


class TestRegionPattern:
    def test_setup_and_graph_share_one_pattern(self):
        """Setup cannot import the package early, so it keeps a copy."""
        assert _mod._AWS_REGION_RE.pattern == graph.AWS_REGION_RE.pattern


class TestResolveRegion:
    def test_explicit_region_wins(self, clean_region_env):
        clean_region_env.setenv("NEPTUNE_GRAPH_REGION", "us-west-2")
        assert _mod._resolve_region(" eu-west-1 ") == "eu-west-1"

    def test_explicit_malformed_region_is_a_hard_error(self, clean_region_env):
        with pytest.raises(SystemExit) as exc:
            _mod._resolve_region("x.example.com/#")
        assert exc.value.code == 2

    def test_graph_region_beats_aws_default_region(self, clean_region_env):
        clean_region_env.setenv("AWS_DEFAULT_REGION", "us-west-2")
        clean_region_env.setenv("NEPTUNE_GRAPH_REGION", "eu-west-1")
        assert _mod._resolve_region() == "eu-west-1"

    def test_blank_and_malformed_env_fall_through(self, clean_region_env):
        clean_region_env.setenv("NEPTUNE_GRAPH_REGION", "  ")
        clean_region_env.setenv("AWS_DEFAULT_REGION", "not a region")
        assert _mod._resolve_region() is None

    def test_aws_region_is_not_read(self, clean_region_env):
        clean_region_env.setenv("AWS_REGION", "eu-west-1")
        assert _mod._resolve_region() is None


class TestInstallWritesRegion:
    def test_region_lands_in_every_agent_config(self, tmp_path, clean_region_env, offline):
        check_graph, _ = _install(offline, tmp_path, "eu-west-1", sibling=True)
        configs = sorted((tmp_path / ".kiro" / "agents").glob("NeptuneMemory*.json"))
        assert len(configs) >= 2, configs
        for path in configs:
            assert _region_in(path) == "eu-west-1", path.name
        assert check_graph.call_args.kwargs["region"] == "eu-west-1"

    def test_no_region_writes_none(self, tmp_path, clean_region_env, offline):
        check_graph, _ = _install(offline, tmp_path, None)
        assert _region_in(tmp_path / ".kiro" / "agents" / "NeptuneMemory.json") is None
        assert check_graph.call_args.kwargs["region"] == "us-east-1"

    def test_the_launch_hint_names_the_region(self, tmp_path, clean_region_env, offline, capsys):
        """ only the MCP env is baked on the kiro target. The hooks read
        the region from the launching shell, as they read the graph id."""
        _install(offline, tmp_path, "eu-west-1")
        assert ("Launch: NEPTUNE_GRAPH_ID=g-test123 NEPTUNE_GRAPH_REGION=eu-west-1 kiro-cli chat"
                in capsys.readouterr().out)

    def test_the_launch_hint_names_no_region_without_one(self, tmp_path, clean_region_env,
                                                         offline, capsys):
        _install(offline, tmp_path, None)
        assert "Launch: NEPTUNE_GRAPH_ID=g-test123 kiro-cli chat" in capsys.readouterr().out

    def test_setups_own_aws_calls_run_in_the_graphs_region(self, tmp_path, clean_region_env,
                                                           offline):
        """Every AWS step of install() (both embedding preflight calls, the
        graph and S3 bootstrap, the CloudWatch log group) and the supervisor
        it starts get the region install() resolved for the graph: the one
        given, else the one an earlier run stored for the same graph, else
        us-east-1 for setup's own calls. Never None."""
        from neptune_memory import embedding_setup

        def selecting(target, provider, config, interactive=False, verify=None):
            # A selection made in this run: install_config checks it through
            # `verify` before it writes anything.
            verify("selected-provider", adopting=True)
            return None

        clean_region_env.setattr(embedding_setup, "install_config", selecting)

        def regions(region, graph_id="g-test123"):
            stubs = offline()
            _mod.install(str(tmp_path), graph_id=graph_id, region=region)
            preflights = stubs["_embedding_preflight"].call_args_list
            assert [c.args[2] for c in preflights] == ["selected-provider", None]
            return ({c.args[1] for c in preflights}
                    | {stubs["_bootstrap_graph_and_s3"].call_args.kwargs["region"],
                       stubs["_ensure_cloudwatch_logs"].call_args.kwargs["region"]},
                    stubs["_ensure_supervisor"].call_args.kwargs["region"])

        assert regions("eu-west-1") == ({"eu-west-1"}, "eu-west-1")
        assert regions(None) == ({"eu-west-1"}, "eu-west-1")
        assert regions(None, graph_id="g-other456") == ({"us-east-1"}, "")

    def test_rerun_without_region_keeps_the_earlier_one(self, tmp_path, clean_region_env, offline):
        """The env block is rebuilt from scratch each run; the region must
        survive that, and setup's own calls must use it too."""
        _install(offline, tmp_path, "eu-west-1", sibling=True)
        check_graph, cron = _install(offline, tmp_path, None)
        for path in (tmp_path / ".kiro" / "agents").glob("NeptuneMemory*.json"):
            assert _region_in(path) == "eu-west-1", path.name
        assert check_graph.call_args.kwargs["region"] == "eu-west-1"
        assert cron.call_args.kwargs["region"] == "eu-west-1"

    def test_a_new_region_replaces_the_earlier_one(self, tmp_path, clean_region_env, offline):
        _install(offline, tmp_path, "eu-west-1")
        _install(offline, tmp_path, "ap-south-1")
        assert _region_in(tmp_path / ".kiro" / "agents" / "NeptuneMemory.json") == "ap-south-1"

    def _check(self, target, region, monkeypatch, graph_id=None):
        """Run check() with the graph probe recorded and the rest stubbed."""
        seen = []
        # A context of its own: setup_offline's teardown checks that
        # NEPTUNE_GRAPH_ID is back as it was, before monkeypatch unwinds.
        with monkeypatch.context() as m:
            m.setattr(_mod, "_check_graph",
                      lambda gid, region="us-east-1", endpoint=None: seen.append(region) or True)
            m.setattr(_mod, "_check_daemon_health", lambda: True)
            m.setattr(_mod, "_check_kiro_memory", lambda: None)
            m.setenv("NEPTUNE_GRAPH_ID", "g-test123")
            _mod.check(str(target), region=region, graph_id=graph_id)
        return seen

    def test_check_of_another_graph_does_not_use_the_stored_region(self, tmp_path,
                                                                    clean_region_env, offline):
        """ the stored region belongs to the graph the config names."""
        _install(offline, tmp_path, "eu-west-1")
        assert self._check(tmp_path, None, clean_region_env, graph_id="g-other456") == ["us-east-1"]
        assert self._check(tmp_path, None, clean_region_env, graph_id="g-test123") == ["eu-west-1"]

    def test_check_uses_the_region_install_wrote(self, tmp_path, clean_region_env, offline):
        """ after a cross-region install, `--check` with no
        region exported must probe the graph where install put it."""
        _install(offline, tmp_path, "eu-west-1")
        assert self._check(tmp_path, None, clean_region_env) == ["eu-west-1"]

    def test_check_prefers_a_given_region(self, tmp_path, clean_region_env, offline):
        _install(offline, tmp_path, "eu-west-1")
        assert self._check(tmp_path, "ap-south-1", clean_region_env) == ["ap-south-1"]

    def test_check_defaults_to_us_east_1(self, tmp_path, clean_region_env, offline):
        _install(offline, tmp_path, None)
        assert self._check(tmp_path, None, clean_region_env) == ["us-east-1"]

    def test_another_graphs_region_is_not_reused(self, tmp_path, clean_region_env, offline):
        """ a region belongs to its graph. Switching graphs without
        --region must not pair the new graph with the old one's region."""
        _install(offline, tmp_path, "eu-west-1")
        check_graph, cron = _install(offline, tmp_path, None, graph_id="g-other456")
        assert _region_in(tmp_path / ".kiro" / "agents" / "NeptuneMemory.json") is None
        assert check_graph.call_args.kwargs["region"] == "us-east-1"
        assert cron.call_args.kwargs["region"] == ""

    def test_a_sibling_config_drops_the_old_graphs_region(self, tmp_path, clean_region_env,
                                                           offline):
        """ a custom sibling config gets the new graph id; the region it
        held belonged to the old graph, and the app's migration would read
        the pair as evidence for the new one."""
        _install(offline, tmp_path, "eu-west-1", sibling=True)
        _install(offline, tmp_path, None, graph_id="g-other456")
        sibling = tmp_path / ".kiro" / "agents" / "NeptuneMemoryCustom.json"
        env = json.loads(sibling.read_text())["mcpServers"]["neptune-memory"]["env"]
        assert env["NEPTUNE_GRAPH_ID"] == "g-other456"
        assert "NEPTUNE_GRAPH_REGION" not in env

    def test_a_sibling_config_keeps_its_region_for_the_same_graph(self, tmp_path,
                                                                   clean_region_env, offline):
        """An existing value may be user-owned: with the same graph it stays."""
        _install(offline, tmp_path, "eu-west-1", sibling=True)
        _install(offline, tmp_path, None)
        sibling = tmp_path / ".kiro" / "agents" / "NeptuneMemoryCustom.json"
        assert _region_in(sibling) == "eu-west-1"

    def test_a_sibling_config_takes_a_new_graphs_given_region(self, tmp_path,
                                                               clean_region_env, offline):
        _install(offline, tmp_path, "eu-west-1", sibling=True)
        _install(offline, tmp_path, "ap-south-1", graph_id="g-other456")
        sibling = tmp_path / ".kiro" / "agents" / "NeptuneMemoryCustom.json"
        assert _region_in(sibling) == "ap-south-1"

    def test_prior_region_needs_the_same_graph(self, tmp_path):
        agent = tmp_path / "NeptuneMemory.json"
        agent.write_text(json.dumps({"mcpServers": {"neptune-memory": {
            "env": {"NEPTUNE_GRAPH_ID": "g-a", "NEPTUNE_GRAPH_REGION": "eu-west-1"}}}}))
        assert _mod._prior_graph_region(str(agent), "g-a") == "eu-west-1"
        assert _mod._prior_graph_region(str(agent), "g-b") is None
        assert _mod._prior_graph_region(str(agent), "") is None
        # check() passes no graph: it checks the graph the config names.
        assert _mod._prior_graph_region(str(agent)) == "eu-west-1"

    def _claude_region(self, offline, target, region, graph_id="g-test123"):
        """Run install() then install_claude() offline, as the CLI does for
        --target-type claude; return the region baked into the MCP env."""
        stubs = offline()
        _mod.install(str(target), graph_id=graph_id, region=region, print_launch=False)
        assert _mod.install_claude(str(target), graph_id=graph_id, region=region)
        config = stubs["_register_claude_mcp"].call_args.args[0]
        return config["env"].get("NEPTUNE_GRAPH_REGION")

    def test_claude_rerun_keeps_the_baked_region(self, tmp_path, clean_region_env, offline):
        """ a plain re-run with --target-type claude keeps the region the
        first run baked, as the kiro target does."""
        assert self._claude_region(offline, tmp_path, "eu-west-1") == "eu-west-1"
        assert self._claude_region(offline, tmp_path, None) == "eu-west-1"

    def test_claude_takes_no_region_from_another_graph(self, tmp_path, clean_region_env,
                                                       offline):
        assert self._claude_region(offline, tmp_path, "eu-west-1") == "eu-west-1"
        assert self._claude_region(offline, tmp_path, None, graph_id="g-other456") is None

    def test_a_damaged_stored_region_is_ignored(self, tmp_path, clean_region_env, offline):
        agent = tmp_path / "NeptuneMemory.json"
        agent.write_text(json.dumps({"mcpServers": {"neptune-memory": {
            "env": {"NEPTUNE_GRAPH_REGION": "evil.example.com"}}}}))
        assert _mod._prior_graph_region(str(agent)) is None


class TestSupervisorCronRegion:
    """The worker fleet starts from the cron line, not from the agent config."""

    def _run(self, monkeypatch, crontab, region, graph_id="g-test123"):
        calls = []

        def fake_run(argv, *a, **kw):
            calls.append((argv, kw.get("env") or {}))
            if argv[:2] == ["crontab", "-l"]:
                return subprocess.CompletedProcess(argv, 0, crontab, "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(_mod.sys, "platform", "linux")
        monkeypatch.setattr(_mod.subprocess, "run", fake_run)
        monkeypatch.setattr(_mod.os, "access", lambda *_a, **_k: True)
        monkeypatch.setattr(_mod.os.path, "isfile", lambda *_a, **_k: True)
        _mod._ensure_supervisor_cron(graph_id=graph_id, region=region)
        return [c for c in calls if c[0][:1] == ["bash"]]

    def test_fresh_install_passes_the_region(self, monkeypatch):
        installs = self._run(monkeypatch, "", "eu-west-1")
        assert len(installs) == 1
        assert installs[0][1]["NEPTUNE_GRAPH_REGION"] == "eu-west-1"

    def test_a_line_without_the_region_is_reinstalled(self, monkeypatch):
        venv_python = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(_SETUP))),
                                   ".venv", "bin", "python3")
        line = (f"* * * * * PATH='/bin' NEPTUNE_GRAPH_ID='g-test123' {venv_python} "
                "/x/bin/worker-supervisor # neptune-memory-supervisor\n")
        assert len(self._run(monkeypatch, line, "eu-west-1")) == 1

    def test_a_line_with_the_region_is_left_alone(self, monkeypatch):
        # Exactly the interpreter path _ensure_supervisor_cron looks for
        # (".venv/bin/python"), not a longer name that merely contains it.
        venv_python = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(_SETUP))),
                                   ".venv", "bin", "python")
        line = (f"* * * * * PATH='/bin' NEPTUNE_GRAPH_ID='g-test123' "
                f"NEPTUNE_GRAPH_REGION='eu-west-1' {venv_python} "
                "/x/bin/worker-supervisor # neptune-memory-supervisor\n")
        assert self._run(monkeypatch, line, "eu-west-1") == []

    _VENV_PYTHON = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(_SETUP))),
                                ".venv", "bin", "python")

    def _line(self, graph, region=None, python=_VENV_PYTHON, graph_part=None):
        """A cron line in bin/worker-install's own form: every value and both
        command paths single-quoted, then --ensure-running and the marker.
        By default on the venv python _ensure_supervisor_cron looks for."""
        graph_part = f"NEPTUNE_GRAPH_ID='{graph}' " if graph_part is None else graph_part
        region_part = f"NEPTUNE_GRAPH_REGION='{region}' " if region else ""
        return (f"* * * * * PATH='/bin' {graph_part}{region_part}'{python}' "
                "'/x/bin/worker-supervisor' --ensure-running # neptune-memory-supervisor\n")

    @pytest.mark.parametrize("line_region, resolved, want", [
        ("eu-west-1", "", None),                    # the old graph's region is not kept
        (None, "", None),                           # no region anywhere: the line still moves
        ("eu-west-1", "eu-west-1", "eu-west-1"),    # the same region text is not "up to date"
        ("eu-west-1", "ap-south-1", "ap-south-1"),
    ])
    def test_another_graphs_line_is_rewritten_for_this_graph(self, clean_region_env,
                                                             line_region, resolved, want):
        """ the line is one graph's. When setup installs another graph it
        is rewritten for that graph, with the region resolved for it or none,
        as a sibling agent config whose graph changed is."""
        (install,) = self._run(clean_region_env, self._line("g-old9999", line_region), resolved)
        env = install[1]
        assert env["NEPTUNE_GRAPH_ID"] == "g-test123"
        assert env.get("NEPTUNE_GRAPH_REGION") == want

    def test_this_graphs_line_is_left_alone_without_a_new_region(self, clean_region_env):
        """Its region may be user-owned: nothing is rewritten."""
        assert self._run(clean_region_env, self._line("g-test123", "eu-west-1"), "") == []

    def test_this_graphs_region_survives_a_rewrite_for_the_interpreter(self, clean_region_env):
        """No region resolved, and the line (this graph's) was written from
        another checkout's venv: the rewrite keeps the region it carries."""
        line = self._line("g-test123", "eu-west-1", python="/other/checkout/.venv/bin/python")
        (install,) = self._run(clean_region_env, line, "")
        assert install[1]["NEPTUNE_GRAPH_REGION"] == "eu-west-1"

    def test_a_malformed_line_region_is_not_carried_over(self, clean_region_env):
        line = self._line("g-test123", "not-a-region", python="/other/checkout/.venv/bin/python")
        (install,) = self._run(clean_region_env, line, "")
        assert "NEPTUNE_GRAPH_REGION" not in install[1]

    def test_a_line_without_a_readable_graph_is_not_judged_by_it(self, clean_region_env):
        """Nothing says it is another graph's, so it is left alone, region and all."""
        line = self._line("", "eu-west-1", graph_part="")
        assert self._run(clean_region_env, line, "") == []

    def test_a_double_quoted_graph_id_is_this_graph(self, clean_region_env):
        """A hand-written line for this graph is not taken for another's."""
        line = self._line("", "eu-west-1", graph_part='NEPTUNE_GRAPH_ID="g-test123" ')
        assert self._run(clean_region_env, line, "") == []

    def test_the_graph_id_may_come_from_the_environment(self, clean_region_env):
        """--graph-id is optional: NEPTUNE_GRAPH_ID names the graph then."""
        clean_region_env.setenv("NEPTUNE_GRAPH_ID", "g-fromenv1")
        (install,) = self._run(clean_region_env, self._line("g-old9999", "eu-west-1"), "", graph_id="")
        assert install[1]["NEPTUNE_GRAPH_ID"] == "g-fromenv1"
        assert "NEPTUNE_GRAPH_REGION" not in install[1]
        assert self._run(clean_region_env, self._line("g-fromenv1", "eu-west-1"), "", graph_id="") == []

    def test_a_malformed_exported_region_is_not_baked(self, clean_region_env):
        """With no region resolved, a NEPTUNE_GRAPH_REGION the shell still
        exports is blank or malformed (_resolve_region skipped it)."""
        clean_region_env.setenv("NEPTUNE_GRAPH_REGION", "not a region")
        installs = self._run(clean_region_env, "", "")
        assert len(installs) == 1
        assert "NEPTUNE_GRAPH_REGION" not in installs[0][1]

    @pytest.mark.parametrize("line, want", [
        ("* * * * * PATH='/bin' NEPTUNE_GRAPH_ID='g-abc' py sup", "g-abc"),
        ('* * * * * NEPTUNE_GRAPH_ID="g-abc" py sup', "g-abc"),
        ("* * * * * NEPTUNE_GRAPH_ID=g-abc NEPTUNE_GRAPH_REGION=eu-west-1 py sup", "g-abc"),
        ("* * * * * NEPTUNE_GRAPH_ID=g-abc; py sup", "g-abc"),
        ("* * * * * PATH='/bin' py sup", None),
        ("* * * * * OTHER_NEPTUNE_GRAPH_ID='g-abc' py sup", None),
        ("* * * * * NEPTUNE_GRAPH_ID='' py sup", None),
    ])
    def test_a_lines_value_is_read_in_every_quoting(self, line, want):
        assert _mod._cron_line_value(line, "NEPTUNE_GRAPH_ID") == want

    def test_worker_install_bakes_the_region_into_the_line(self):
        src = open(os.path.join(os.path.dirname(_SETUP), "worker-install"), encoding="utf-8").read()
        keep = src.split("KEEPALIVE_ENV_VARS=")[1].split("\n")[0]
        assert "NEPTUNE_GRAPH_REGION" in keep.strip('"').split()


class TestSupervisorStartRegion:
    """The supervisor setup starts itself holds the lock, so the cron line's
    region would not apply until it exits: it gets the resolved region too."""

    def _start_env(self, monkeypatch, tmp_path, region):
        from neptune_memory import config as nm_config
        from neptune_memory import dispatch

        started = []
        monkeypatch.setattr(dispatch, "_dispatch_root", lambda: tmp_path)
        monkeypatch.setattr(nm_config, "get_supervisor_config", lambda: {})
        # A child that exits at once (poll() answers): the start returns
        # without waiting for a lock this test never takes.
        exited = types.SimpleNamespace(poll=lambda: 1)
        monkeypatch.setattr(_mod.subprocess, "Popen",
                            lambda cmd, **kw: started.append(kw) or exited)
        monkeypatch.setattr(_mod.time, "sleep", lambda _s: None)
        monkeypatch.setattr(_mod.os.path, "isfile", lambda *_a, **_k: True)
        _mod._ensure_supervisor(region=region)
        (kw,) = started
        return kw["env"]

    def test_the_resolved_region_reaches_the_supervisor(self, clean_region_env, tmp_path):
        """--region never lands in os.environ, and one the shell exports for
        another graph must not reach the supervisor instead."""
        clean_region_env.setenv("NEPTUNE_GRAPH_REGION", "us-west-2")
        env = self._start_env(clean_region_env, tmp_path, "eu-west-1")
        assert env["NEPTUNE_GRAPH_REGION"] == "eu-west-1"

    def test_no_region_hands_on_no_leftover(self, clean_region_env, tmp_path):
        clean_region_env.setenv("NEPTUNE_GRAPH_REGION", "not a region")
        clean_region_env.setenv("PATH", os.environ.get("PATH", "/bin"))
        env = self._start_env(clean_region_env, tmp_path, "")
        assert "NEPTUNE_GRAPH_REGION" not in env and env["PATH"]


class TestBootstrapOnlyRegion:
    def _bootstrap_regions(self, monkeypatch, target, graph_id):
        """Run `bin/setup --bootstrap-only` in-process; the regions its AWS
        steps were given."""
        import sys
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from test_control_setup import _NO_LOCAL, _run_bin_setup_main

        seen = []
        rc, _ = _run_bin_setup_main(
            monkeypatch, ["--bootstrap-only", "--graph-id", graph_id, "--target", str(target)],
            _embedding_preflight=lambda m: lambda gid, region, *a, **k: seen.append(region),
            _bootstrap_graph_and_s3=lambda m: lambda *a, **k: seen.append(k["region"]),
            _ensure_cloudwatch_logs=lambda m: lambda *a, **k: seen.append(k["region"]),
            **_NO_LOCAL)
        assert rc == 0 and len(seen) == 3, seen
        return set(seen)

    def test_bootstrap_only_uses_the_stored_region(self, tmp_path, clean_region_env, offline):
        """With no region given, --bootstrap-only uses the one an earlier run
        stored for this graph, as install() and --check do, and not another
        graph's."""
        _install(offline, tmp_path, "eu-west-1")
        assert self._bootstrap_regions(clean_region_env, tmp_path, "g-test123") == {"eu-west-1"}
        assert self._bootstrap_regions(clean_region_env, tmp_path, "g-other456") == {"us-east-1"}
