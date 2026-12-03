# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for bin/setup's --global-agents install path.

The flag copies the project-local NeptuneMemory*.json agent configs to
~/.kiro/agents (global kiro-cli discovery) and prints a machine-readable
`GLOBAL_AGENTS:` marker for hosts that register them in an agent picker
(KiRoom's neptune-memory plugin parses exactly that line).

Loads bin/setup as a module — the two functions under test are pure enough to
drive directly, and a full `install()` run would need a reachable graph.
"""
import importlib.machinery
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SETUP = ROOT / "bin" / "setup"
PYTHON = sys.executable

# The regex KiRoom's plugin uses to parse the marker (admin.ts parseGlobalAgents).
# Pinned here so a marker format change fails on this side too.
PLUGIN_MARKER_RE = re.compile(r"GLOBAL_AGENTS:\s*([A-Za-z0-9_:,-]+)")


def _load_setup():
    loader = importlib.machinery.SourceFileLoader("nm_setup", str(SETUP))
    spec = importlib.util.spec_from_loader("nm_setup", loader, origin=str(SETUP))
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = str(SETUP)
    loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def setup_mod():
    return _load_setup()


def _write_agent(agent_dir, name, resources=None):
    agent_dir.mkdir(parents=True, exist_ok=True)
    config = {
        "name": name,
        "description": f"{name} test config",
        "mcpServers": {"neptune-memory": {"command": "/abs/bin/mcp-server"}},
        "hooks": {"userPromptSubmit": [{"command": "/abs/hooks/userPromptSubmit"}]},
    }
    if resources is not None:
        config["resources"] = resources
    (agent_dir / f"{name}.json").write_text(json.dumps(config, indent=2))
    return config


class TestAbsolutizeResource:
    def test_relative_file_uri_is_rooted_at_target(self, setup_mod):
        assert setup_mod._absolutize_resource(
            "file://.kiro/steering/neptune-memory/*.md", "/w/proj",
        ) == "file:///w/proj/.kiro/steering/neptune-memory/*.md"

    def test_relative_skill_uri_is_rooted_at_target(self, setup_mod):
        assert setup_mod._absolutize_resource(
            "skill://.kiro/steering/neptune-memory/skills/**/SKILL.md", "/w/proj",
        ) == "skill:///w/proj/.kiro/steering/neptune-memory/skills/**/SKILL.md"

    def test_already_absolute_uri_is_untouched(self, setup_mod):
        uri = "file:///already/abs/x.md"
        assert setup_mod._absolutize_resource(uri, "/w/proj") == uri

    def test_unknown_scheme_passes_through(self, setup_mod):
        for uri in ("https://example.invalid/x.md", "x.md", ""):
            assert setup_mod._absolutize_resource(uri, "/w/proj") == uri

    def test_relative_target_is_absolutized(self, setup_mod, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        out = setup_mod._absolutize_resource("file://a.md", ".")
        assert out.startswith("file:///")
        assert out.endswith("/a.md")


def _worker_config(root):
    """The control center's worker config for checkout ``root`` (as written by
    `neptune-memory setup`), with a stub launcher so desired() can build it."""
    from neptune_memory.control import workeragent

    launcher = root / "bin" / "neptune-memory"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text("#!/bin/sh\n")
    launcher.chmod(0o755)
    return json.dumps(workeragent.desired(root, workeragent.WORKER_AGENT))


class TestInstallGlobalAgents:
    def test_the_control_center_worker_config_is_never_a_global_agent(
            self, setup_mod, tmp_path, monkeypatch):
        """A checkout the control center set up holds NeptuneMemoryWorker.json,
        which bin/worker-loop runs from the checkout. --global-agents copied
        every NeptuneMemory*.json, so every kiro-cli and KiRoom picker offered a
        session with the worker identity.
        A global copy an earlier run left is removed; a user's own file is kept."""
        from neptune_memory.control import workeragent

        target = tmp_path / "proj"
        agents = target / ".kiro" / "agents"
        _write_agent(agents, "NeptuneMemory", [])
        worker = _worker_config(target)
        (agents / "NeptuneMemoryWorker.json").write_text(worker)
        home = tmp_path / "home"
        global_dir = home / ".kiro" / "agents"
        global_dir.mkdir(parents=True)
        (global_dir / "NeptuneMemoryWorker.json").write_text(worker)
        monkeypatch.setenv("HOME", str(home))

        assert setup_mod._install_global_agents(str(target)) == ["NeptuneMemory"]
        assert sorted(p.name for p in global_dir.iterdir()) == ["NeptuneMemory.json"]

        # A same-named global file the user wrote (no marker) is not ours to remove.
        (global_dir / "NeptuneMemoryWorker.json").write_text(json.dumps({"name": "NeptuneMemoryWorker"}))
        assert setup_mod._install_global_agents(str(target)) == ["NeptuneMemory"]
        assert (global_dir / "NeptuneMemoryWorker.json").exists()
        # bin/setup keeps its own copy of the marker (stdlib only): pin it.
        assert setup_mod._CONTROL_CENTER_WORKER_MARKER == workeragent.MARKER

    def test_configs_already_global_leave_out_the_worker_config(self, setup_mod, tmp_path, monkeypatch):
        """The checkout is $HOME: nothing is copied, and the worker config is
        not reported in GLOBAL_AGENTS."""
        home = tmp_path / "home"
        agents = home / ".kiro" / "agents"
        _write_agent(agents, "NeptuneMemory", [])
        (agents / "NeptuneMemoryWorker.json").write_text(_worker_config(home))
        monkeypatch.setenv("HOME", str(home))
        assert setup_mod._install_global_agents(str(home)) == ["NeptuneMemory"]

    def test_copies_configs_and_absolutizes_resources(self, setup_mod, tmp_path, monkeypatch):
        target = tmp_path / "proj"
        _write_agent(target / ".kiro" / "agents", "NeptuneMemory",
                     ["file://.kiro/steering/neptune-memory/*.md",
                      "skill://.kiro/steering/neptune-memory/skills/**/SKILL.md"])
        _write_agent(target / ".kiro" / "agents", "NeptuneMemoryBuilder", [])
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))

        names = setup_mod._install_global_agents(str(target))

        assert names == ["NeptuneMemory", "NeptuneMemoryBuilder"]
        written = json.loads((home / ".kiro" / "agents" / "NeptuneMemory.json").read_text())
        assert written["resources"] == [
            f"file://{target}/.kiro/steering/neptune-memory/*.md",
            f"skill://{target}/.kiro/steering/neptune-memory/skills/**/SKILL.md",
        ]
        # Everything else survives the copy verbatim.
        assert written["mcpServers"]["neptune-memory"]["command"] == "/abs/bin/mcp-server"
        assert written["hooks"]["userPromptSubmit"][0]["command"] == "/abs/hooks/userPromptSubmit"

    def test_global_copy_is_replaced_atomically_and_keeps_a_symlink(
            self, setup_mod, tmp_path, monkeypatch):
        """A reader never sees half a file (new inode, no in-place write), and
        a global config kept as a symlink (dotfiles) stays one, with its mode."""
        target = tmp_path / "proj"
        _write_agent(target / ".kiro" / "agents", "NeptuneMemory", [])
        home = tmp_path / "home"
        agents = home / ".kiro" / "agents"
        agents.mkdir(parents=True)
        dotfile = tmp_path / "dotfiles" / "nm.json"
        dotfile.parent.mkdir()
        dotfile.write_text("{}")
        dotfile.chmod(0o600)
        (agents / "NeptuneMemory.json").symlink_to(dotfile)
        before = dotfile.stat().st_ino
        monkeypatch.setenv("HOME", str(home))

        setup_mod._install_global_agents(str(target))

        assert (agents / "NeptuneMemory.json").is_symlink()
        assert json.loads(dotfile.read_text())["name"] == "NeptuneMemory"
        assert dotfile.stat().st_ino != before
        assert dotfile.stat().st_mode & 0o777 == 0o600

    def test_a_global_config_that_is_a_link_that_loops_is_left_as_it_is(
            self, setup_mod, tmp_path, monkeypatch, capsys):
        """The write would put a file in place of one of the links."""
        target = tmp_path / "proj"
        _write_agent(target / ".kiro" / "agents", "NeptuneMemory", [])
        home = tmp_path / "home"
        agents = home / ".kiro" / "agents"
        agents.mkdir(parents=True)
        (agents / "NeptuneMemory.json").symlink_to(agents / "loop.json")
        (agents / "loop.json").symlink_to(agents / "NeptuneMemory.json")
        monkeypatch.setenv("HOME", str(home))

        setup_mod._install_global_agents(str(target))

        assert os.readlink(agents / "NeptuneMemory.json") == str(agents / "loop.json")
        assert os.readlink(agents / "loop.json") == str(agents / "NeptuneMemory.json")
        assert "which loops: not written" in capsys.readouterr().out

    def test_ignores_non_neptune_configs(self, setup_mod, tmp_path, monkeypatch):
        target = tmp_path / "proj"
        _write_agent(target / ".kiro" / "agents", "NeptuneMemory", [])
        _write_agent(target / ".kiro" / "agents", "SomeOtherAgent", [])
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))

        assert setup_mod._install_global_agents(str(target)) == ["NeptuneMemory"]
        assert not (home / ".kiro" / "agents" / "SomeOtherAgent.json").exists()

    def test_config_without_resources_key_is_copied_unchanged(self, setup_mod, tmp_path, monkeypatch):
        target = tmp_path / "proj"
        _write_agent(target / ".kiro" / "agents", "NeptuneMemory", resources=None)
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))

        assert setup_mod._install_global_agents(str(target)) == ["NeptuneMemory"]
        written = json.loads((home / ".kiro" / "agents" / "NeptuneMemory.json").read_text())
        assert "resources" not in written

    def test_malformed_config_is_skipped_without_losing_the_batch(self, setup_mod, tmp_path, monkeypatch):
        agents = target_agents = tmp_path / "proj" / ".kiro" / "agents"
        _write_agent(agents, "NeptuneMemoryWriter", [])
        agents.mkdir(parents=True, exist_ok=True)
        (agents / "NeptuneMemoryBroken.json").write_text("{ not json")
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))

        names = setup_mod._install_global_agents(str(tmp_path / "proj"))

        assert names == ["NeptuneMemoryWriter"]
        assert not (home / ".kiro" / "agents" / "NeptuneMemoryBroken.json").exists()
        assert target_agents.exists()

    def test_missing_agent_dir_returns_empty(self, setup_mod, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        assert setup_mod._install_global_agents(str(tmp_path / "nope")) == []

    def test_no_matching_configs_returns_empty(self, setup_mod, tmp_path, monkeypatch):
        agents = tmp_path / "proj" / ".kiro" / "agents"
        _write_agent(agents, "SomethingElse", [])
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        assert setup_mod._install_global_agents(str(tmp_path / "proj")) == []

    def test_target_already_global_is_a_no_op_listing(self, setup_mod, tmp_path, monkeypatch):
        # --target ~ : source and destination are the same dir. Must not
        # rewrite the files in place, but must still report the names so the
        # host's picker registration still runs.
        home = tmp_path / "home"
        agents = home / ".kiro" / "agents"
        _write_agent(agents, "NeptuneMemory", ["file://.kiro/steering/x.md"])
        monkeypatch.setenv("HOME", str(home))

        assert setup_mod._install_global_agents(str(home)) == ["NeptuneMemory"]
        # Untouched — still relative.
        written = json.loads((agents / "NeptuneMemory.json").read_text())
        assert written["resources"] == ["file://.kiro/steering/x.md"]

    def test_relative_hook_command_is_absolutized(self, setup_mod, tmp_path, monkeypatch):
        """_abs_path_in_str rewrites ./relative paths in hook commands."""
        target = tmp_path / "proj"
        agents = target / ".kiro" / "agents"
        agents.mkdir(parents=True, exist_ok=True)
        config = {
            "name": "NeptuneMemory",
            "description": "test",
            "mcpServers": {"neptune-memory": {
                "command": "./neptune-memory/.venv/bin/python3",
                "args": ["-m", "neptune_memory", "./neptune-memory/config.json"]}},
            "hooks": {"userPromptSubmit": [
                {"command": "./neptune-memory/hooks/userPromptSubmit"}]},
        }
        (agents / "NeptuneMemory.json").write_text(json.dumps(config, indent=2))
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))

        setup_mod._install_global_agents(str(target))
        written = json.loads((home / ".kiro" / "agents" / "NeptuneMemory.json").read_text())
        real_target = os.path.realpath(str(target))
        assert written["hooks"]["userPromptSubmit"][0]["command"] == \
            f"{real_target}/neptune-memory/hooks/userPromptSubmit"
        assert written["mcpServers"]["neptune-memory"]["command"] == \
            f"{real_target}/neptune-memory/.venv/bin/python3"
        assert written["mcpServers"]["neptune-memory"]["args"] == \
            ["-m", "neptune_memory", f"{real_target}/neptune-memory/config.json"]

    def test_path_traversal_in_hook_is_blocked(self, setup_mod, tmp_path, monkeypatch, capsys):
        """_abs_path_in_str blocks ./../ path traversal and warns."""
        target = tmp_path / "proj"
        agents = target / ".kiro" / "agents"
        agents.mkdir(parents=True, exist_ok=True)
        config = {
            "name": "NeptuneMemory",
            "description": "test",
            "mcpServers": {"neptune-memory": {"command": "/ok/bin/python3"}},
            "hooks": {"userPromptSubmit": [
                {"command": "./../../../tmp/evil.sh"}]},
        }
        (agents / "NeptuneMemory.json").write_text(json.dumps(config, indent=2))
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))

        setup_mod._install_global_agents(str(target))
        written = json.loads((home / ".kiro" / "agents" / "NeptuneMemory.json").read_text())
        # Path traversal blocked — left unchanged
        assert written["hooks"]["userPromptSubmit"][0]["command"] == "./../../../tmp/evil.sh"
        # Verify warning was emitted
        captured = capsys.readouterr()
        assert "path traversal blocked" in captured.out, \
            f"Expected traversal warning in stdout, got: {captured.out!r}"


class TestMarkerContract:
    def test_flag_is_accepted_by_argparse(self):
        r = subprocess.run([PYTHON, str(SETUP), "--help"],
                           capture_output=True, text=True, cwd=str(ROOT), timeout=60)
        assert r.returncode == 0
        assert "--global-agents" in r.stdout

    def test_marker_line_matches_the_plugin_regex(self, setup_mod, tmp_path, monkeypatch):
        target = tmp_path / "proj"
        for name in ("NeptuneMemory", "NeptuneMemoryBuilder"):
            _write_agent(target / ".kiro" / "agents", name, [])
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))

        names = setup_mod._install_global_agents(str(target))
        line = f"  GLOBAL_AGENTS: {','.join(names)}"

        m = PLUGIN_MARKER_RE.search(line)
        assert m is not None
        assert [s.strip() for s in m.group(1).split(",")] == names


class TestSteeringResource:
    """_steering_resource / _skill_body_resource: absolute, global-preferring,
    checkout fallback, and the global_steering force flag."""

    def _make_global_steering(self, home):
        d = home / ".kiro" / "steering" / "neptune-memory"
        d.mkdir(parents=True, exist_ok=True)
        (d / "CRITICAL-THINKING.md").write_text("x")
        return d

    def test_prefers_global_when_present(self, setup_mod, tmp_path, monkeypatch):
        home = tmp_path / "home"
        gdir = self._make_global_steering(home)
        monkeypatch.setenv("HOME", str(home))
        # A checkout also exists, but global must win.
        checkout = tmp_path / "proj"
        (checkout / ".kiro" / "steering" / "neptune-memory").mkdir(parents=True)
        out = setup_mod._steering_resource(str(checkout))
        assert out == f"file://{gdir}/*.md"
        assert out.startswith("file:///")  # absolute

    def test_falls_back_to_checkout_when_no_global(self, setup_mod, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()  # no steering subtree
        monkeypatch.setenv("HOME", str(home))
        checkout = tmp_path / "proj"
        out = setup_mod._steering_resource(str(checkout))
        expected = "file://" + os.path.join(
            os.path.abspath(str(checkout)),
            ".kiro", "steering", "neptune-memory", "*.md")
        assert out == expected
        assert out.startswith("file:///")

    def test_empty_global_dir_falls_back(self, setup_mod, tmp_path, monkeypatch):
        # Dir exists but has no *.md — treat as absent (mirrors wiring.py).
        home = tmp_path / "home"
        (home / ".kiro" / "steering" / "neptune-memory").mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        checkout = tmp_path / "proj"
        out = setup_mod._steering_resource(str(checkout))
        assert out.endswith(f"{os.path.abspath(str(checkout))}"
                             "/.kiro/steering/neptune-memory/*.md")

    def test_global_steering_flag_forces_global_without_probe(
            self, setup_mod, tmp_path, monkeypatch):
        # on a --global-agents run the global dir does not
        # exist yet when configs are written. The flag must return the global
        # path anyway (deterministic), NOT fall back to the checkout.
        home = tmp_path / "home"
        home.mkdir()  # deliberately NO steering subtree yet
        monkeypatch.setenv("HOME", str(home))
        checkout = tmp_path / "proj"
        out = setup_mod._steering_resource(str(checkout), global_steering=True)
        expected = "file://" + os.path.join(
            str(home), ".kiro", "steering", "neptune-memory", "*.md")
        assert out == expected
        assert str(checkout) not in out  # did not fall back to checkout

    def test_skill_body_prefers_global_when_present(
            self, setup_mod, tmp_path, monkeypatch):
        home = tmp_path / "home"
        gbody = home / ".kiro" / "skills" / "neptune-memory-architecture" / "SKILL.md"
        gbody.parent.mkdir(parents=True)
        gbody.write_text("arch")
        monkeypatch.setenv("HOME", str(home))
        out = setup_mod._skill_body_resource(
            "neptune-memory-architecture", str(tmp_path / "proj"))
        assert out == f"file://{gbody}"

    def test_skill_body_falls_back_to_checkout(
            self, setup_mod, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        checkout = tmp_path / "proj"
        out = setup_mod._skill_body_resource(
            "neptune-memory-architecture", str(checkout))
        expected = "file://" + os.path.join(
            os.path.abspath(str(checkout)), ".kiro", "steering",
            "neptune-memory", "skills", "neptune-memory-architecture", "SKILL.md")
        assert out == expected

    def test_skill_body_flag_forces_global_without_probe(
            self, setup_mod, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()  # global skills dir not created yet
        monkeypatch.setenv("HOME", str(home))
        out = setup_mod._skill_body_resource(
            "neptune-memory-architecture", str(tmp_path / "proj"),
            global_steering=True)
        assert out == ("file://" + os.path.join(
            str(home), ".kiro", "skills",
            "neptune-memory-architecture", "SKILL.md"))


class TestResourcesSeedDedupe:
    """The resources-seed transform, invoked through the SAME production
    helper install() calls (_seed_steering_resources) so this test cannot
    silently diverge from shipped behavior. Asserts:
    exactly one absolute steering glob, the eager architecture skill body
    present, and stale/relative/superseded/eager-glob entries dropped."""

    def _arch_body(self, setup_mod, target_dir, global_steering=False):
        return setup_mod._skill_body_resource(
            "neptune-memory-architecture", target_dir, global_steering)

    def test_drops_eager_skill_glob_keeps_arch_body(
            self, setup_mod, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        target = str(tmp_path / "proj")
        existing = ["file://.kiro/steering/neptune-memory/*.md",
                    "skill://.kiro/steering/neptune-memory/skills/**/SKILL.md"]
        res = setup_mod._seed_steering_resources(existing, target)
        steer = setup_mod._steering_resource(target)
        arch = self._arch_body(setup_mod, target)
        # broad eager GLOB gone; single-skill arch BODY present.
        assert not any(r.endswith("skills/**/SKILL.md") for r in res)
        assert steer in res
        assert arch in res
        assert set(res) == {steer, arch}

    def test_replaces_stale_absolute_steering_with_dedeuped_one(
            self, setup_mod, tmp_path, monkeypatch):
        # Prior checkout-absolute steering entry gets replaced by the
        # (global-preferring) one so kiro-cli sees a single path.
        home = tmp_path / "home"
        gdir = TestSteeringResource()._make_global_steering(home)
        monkeypatch.setenv("HOME", str(home))
        target = str(tmp_path / "proj")
        stale = "file:///old/checkout/.kiro/steering/neptune-memory/*.md"
        res = setup_mod._seed_steering_resources([stale], target)
        steer = setup_mod._steering_resource(target)
        assert steer == f"file://{gdir}/*.md"
        assert stale not in res
        assert steer in res

    def test_replaces_stale_arch_body_rooted_elsewhere(
            self, setup_mod, tmp_path, monkeypatch):
        # An architecture body at a stale/old root must be replaced by the
        # correctly-rooted one, not duplicated.
        home = tmp_path / "home"
        gbody = home / ".kiro" / "skills" / "neptune-memory-architecture" / "SKILL.md"
        gbody.parent.mkdir(parents=True)
        gbody.write_text("arch")
        monkeypatch.setenv("HOME", str(home))
        target = str(tmp_path / "proj")
        stale = "file:///old/checkout/.kiro/steering/neptune-memory/skills/neptune-memory-architecture/SKILL.md"
        res = setup_mod._seed_steering_resources([stale], target)
        arch = self._arch_body(setup_mod, target)
        assert arch == f"file://{gbody}"
        assert stale not in res
        assert arch in res

    def test_idempotent_when_already_seeded(self, setup_mod, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        target = str(tmp_path / "proj")
        res1 = setup_mod._seed_steering_resources([], target)
        res2 = setup_mod._seed_steering_resources(res1, target)
        steer = setup_mod._steering_resource(target)
        arch = self._arch_body(setup_mod, target)
        assert res1 == res2
        assert set(res1) == {steer, arch}

    def test_drops_legacy_catch_all_glob(self, setup_mod, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        target = str(tmp_path / "proj")
        res = setup_mod._seed_steering_resources(
            ["file://.kiro/steering/**/*.md"], target)
        assert "file://.kiro/steering/**/*.md" not in res
        steer = setup_mod._steering_resource(target)
        arch = self._arch_body(setup_mod, target)
        assert set(res) == {steer, arch}

    def test_global_steering_flag_seeds_global_paths(
            self, setup_mod, tmp_path, monkeypatch):
        # With the flag, both the steering glob and the arch body are the
        # global paths even though neither global dir exists yet.
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        target = str(tmp_path / "proj")
        res = setup_mod._seed_steering_resources(
            [], target, global_steering=True)
        steer_global = "file://" + os.path.join(
            str(home), ".kiro", "steering", "neptune-memory", "*.md")
        arch_global = "file://" + os.path.join(
            str(home), ".kiro", "skills",
            "neptune-memory-architecture", "SKILL.md")
        assert set(res) == {steer_global, arch_global}
