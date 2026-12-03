# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Control center: ``neptune-memory status`` and ``neptune-memory logs``.

Runs the real launcher against a temp HOME / control dir / state dir.
"""

from __future__ import annotations

import json
import os
import time

import pytest  # noqa: F401  (marks this file as a pytest file for tests/exec_proof)

from _control_env import cc_env  # noqa: F401  (pytest fixture)

from neptune_memory.control import paths, registry, status


def test_status_json_shape(cc_env):
    registry.add_graph("loc", {"graph_id": "local", "endpoint_url": "http://localhost:1"})
    r = cc_env.run_cli(["status", "--json"])
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    assert doc["schema"] == 1
    assert set(doc) >= {"version", "graph", "binding", "daemon", "supervisors", "harnesses", "update"}
    assert doc["graph"]["alias"] == "loc" and doc["graph"]["source"] == "current"
    assert doc["binding"]["memory"] == "off"
    assert doc["daemon"]["running"] is False
    assert doc["supervisors"][0]["alias"] == "loc" and doc["supervisors"][0]["running"] is False
    assert isinstance(doc["harnesses"], dict) and "kiro-cli" in doc["harnesses"]


def test_status_notes_env_resolving_differently(cc_env, monkeypatch):
    registry.add_graph("loc", {"graph_id": "local", "endpoint_url": "http://localhost:1"})
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-other")
    g = status.collect_status()["graph"]
    assert g["alias"] == "loc"  # harness launches ignore the env
    assert g["env_differs"] and g["env_view"]["graph_id"] == "g-other"


def test_status_reads_daemon_snapshot(cc_env):
    snap = paths.state_dir() / "status.json"
    snap.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(snap.parent, 0o700)
    snap.write_text(json.dumps({"schema": 1, "pid": 4242, "ticked_at": "now"}))
    os.chmod(snap, 0o600)
    d = status.collect_status()["daemon"]
    assert d["running"] is True and d["snapshot"]["pid"] == 4242
    old = time.time() - 3600
    os.utime(snap, (old, old))
    assert status.collect_status()["daemon"]["running"] is False


def test_status_human(cc_env):
    r = cc_env.run_cli(["status"])
    assert r.returncode == 0, r.stderr
    assert "graph:" in r.stdout and "memory OFF" in r.stdout and "daemon not running" in r.stdout


def test_status_degrades_when_graph_or_binding_raises(cc_env, monkeypatch, capsys):
    """A failure resolving the graph or the binding is an error
    string in that section; the rest of status still renders."""
    registry.add_graph("loc", {"graph_id": "local", "endpoint_url": "http://localhost:1"})

    def boom(*_a, **_k):
        raise registry.RegistryError("resolve exploded")

    monkeypatch.setattr(registry, "resolve", boom)
    monkeypatch.setattr(registry, "binding_for", boom)
    doc = status.collect_status()
    assert "resolve exploded" in doc["graph"]["error"]
    assert "resolve exploded" in doc["binding"]["error"] and doc["binding"]["memory"] == "off"
    assert isinstance(doc["supervisors"], list) and "daemon" in doc and "harnesses" in doc
    # The human screen renders the degraded sections too.
    monkeypatch.setattr(status, "collect_status", lambda cwd=None: doc)
    assert status.cmd_status(type("A", (), {"json": False})()) == 0
    out = capsys.readouterr().out
    assert "graph:    unavailable" in out and "memory OFF" in out


def _write_launch_log(lines):
    d = paths.log_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / "launch.log").write_text("".join(f"{ln}\n" for ln in lines))


def test_logs_launch_tail(cc_env):
    _write_launch_log([f"2026-10-18T00:00:0{i}Z mcp-serve line {i}" for i in range(5)])
    r = cc_env.run_cli(["logs", "launch", "-n", "2"])
    assert r.returncode == 0, r.stderr
    body = [ln for ln in r.stdout.splitlines() if not ln.startswith("==")]
    assert body == ["2026-10-18T00:00:03Z mcp-serve line 3", "2026-10-18T00:00:04Z mcp-serve line 4"]


def test_logs_hooks_filters_hook_lines(cc_env):
    _write_launch_log(["2026-10-18T00:00:00Z mcp-serve harness=kiro-cli graph=loc",
                       "2026-10-18T00:00:01Z hook prompt harness=kiro-cli: timed out",
                       "2026-10-18T00:00:02Z hook stop: no checkout venv (no-op)"])
    r = cc_env.run_cli(["logs", "hooks"])
    body = [ln for ln in r.stdout.splitlines() if not ln.startswith("==")]
    assert len(body) == 2 and all(" hook " in ln for ln in body)


def test_logs_supervisor_filters_by_partition(cc_env, monkeypatch, tmp_path):
    registry.add_graph("loc", {"graph_id": "local", "endpoint_url": "http://localhost:1"})
    log = tmp_path / "supervisor.jsonl"
    log.write_text("\n".join(json.dumps(e) for e in (
        {"ts": "t", "event": "started", "partition": "localhost_1"},
        {"ts": "t", "event": "other", "partition": "g-elsewhere"},
        {"ts": "t", "event": "legacy-no-partition"})) + "\n")
    part = paths.dispatch_base() / "localhost_1"
    part.mkdir(parents=True)
    (part / "launch.log").write_text("[supervisor] started pid=1\n")
    r = cc_env.run_cli(["logs", "supervisor"], env_extra={"NEPTUNE_MEMORY_SUPERVISOR_LOG": str(log)})
    assert r.returncode == 0, r.stderr
    assert "localhost_1" in r.stdout and "legacy-no-partition" in r.stdout
    assert "g-elsewhere" not in r.stdout
    assert "[supervisor] started pid=1" in r.stdout


def test_logs_missing_says_where_it_looked(cc_env):
    r = cc_env.run_cli(["logs", "daemon"])
    assert r.returncode == 0 and "no daemon log yet" in r.stdout


def test_logs_telemetry_without_checkout_says_why(cc_env, monkeypatch, capsys):
    """With no checkout root there is no telemetry log to
    locate; say so, with no bare header and no empty `looked in` list."""
    import argparse

    monkeypatch.setattr(paths, "checkout_root", lambda: None)
    status.cmd_logs(argparse.Namespace(kind="telemetry", lines=10, follow=False, graph=""))
    out = capsys.readouterr().out
    assert "looked in: )" not in out, out
    assert "== telemetry\n" not in out, out
    assert "no checkout found" in out, out


def test_off_remedy_names_unignore_when_harnesses_are_opted_out(cc_env):
    """After `uninstall --all` opted every harness out,
    `setup` binds nothing, so the OFF line must say how to re-enable them."""
    from neptune_memory.control import registry, status

    assert "setup binds your harnesses" in status.off_remedy()
    for n in ("kiro-cli", "claude-code"):
        registry.set_harness_optout(n, True)
    remedy = status.off_remedy()
    assert "harness unignore NAME" in remedy and "harness auto on" in remedy and "setup" not in remedy


def test_logs_never_follow_a_symlinked_component_below_the_root(cc_env, tmp_path, capsys):
    """The supervisor launch log is dispatch_base/<part>/launch.log;
    a `<part>` replaced by a symlink to a directory holding a launch.log is not
    followed (nor is any symlinked component below a known log root), while a
    relocated (symlinked) ROOT still shows its logs."""
    import argparse

    from neptune_memory.control import services

    registry.add_graph("loc", {"graph_id": "local", "endpoint_url": "http://localhost:1"})
    part = services.partition({"graph_id": "local", "endpoint_url": "http://localhost:1"})
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "launch.log").write_text("SECRET-from-elsewhere\n")
    part.parent.mkdir(parents=True, exist_ok=True)
    part.symlink_to(elsewhere, target_is_directory=True)
    status.cmd_logs(argparse.Namespace(kind="supervisor", lines=10, follow=False, graph="loc"))
    out = capsys.readouterr().out
    assert "SECRET-from-elsewhere" not in out, out
    pos = {}
    status._follow_step(part / "launch.log", None, pos)
    assert "SECRET-from-elsewhere" not in capsys.readouterr().out

    # A relocated root: log_dir itself is a symlink to a real directory.
    real = tmp_path / "relocated-logs"
    real.mkdir()
    (real / "launch.log").write_text("2026-10-18T00:00:00Z mcp-serve relocated ok\n")
    ld = paths.log_dir()
    if ld.exists():
        import shutil
        shutil.rmtree(ld)
    ld.parent.mkdir(parents=True, exist_ok=True)
    ld.symlink_to(real, target_is_directory=True)
    status.cmd_logs(argparse.Namespace(kind="launch", lines=10, follow=False, graph=""))
    assert "relocated ok" in capsys.readouterr().out


def test_r24_status_shows_the_policy_the_updater_applies(cc_env, monkeypatch, capsys):
    """`status` read settings.update.policy, the key `update
    policy` writes, but showed the raw value: with NEPTUNE_MEMORY_NO_AUTO_UPDATE
    set it still said `apply`, and an unknown value was shown as is, while
    the updater acts on `off` and `check`."""
    def set_policy(value):
        def mut(data):
            data.setdefault("settings", {})["update"] = {"policy": value}
        registry.mutate(mut)

    monkeypatch.delenv("NEPTUNE_MEMORY_NO_AUTO_UPDATE", raising=False)
    set_policy("apply")
    assert status.collect_status()["update"]["policy"]["policy"] == "apply"
    monkeypatch.setenv("NEPTUNE_MEMORY_NO_AUTO_UPDATE", "1")
    assert status.collect_status()["update"]["policy"]["policy"] == "off"
    status.cmd_status(type("A", (), {"json": False})())
    assert "update:   policy off" in capsys.readouterr().out
    monkeypatch.delenv("NEPTUNE_MEMORY_NO_AUTO_UPDATE")
    set_policy("sometimes")
    assert status.collect_status()["update"]["policy"]["policy"] == "check"


def test_status_renders_an_applied_stale_record_without_the_update_module(cc_env, monkeypatch, capsys):
    """The stale-process note imported ``update`` unconditionally, so an
    ``applied`` record with ``stale`` entries on a build without that module
    raised ImportError out of ``cmd_status``. It is optional there, as in
    ``_effective_update_policy``."""
    import sys

    import neptune_memory.control as control_pkg

    doc = status.collect_status()
    doc["update"]["last"] = {"result": "applied", "checked_at": "2026-12-03T00:00:00Z",
                             "stale": [{"pid": os.getpid(), "args": "python"}]}
    monkeypatch.setattr(status, "collect_status", lambda cwd=None: doc)
    # A ``None`` entry makes ``from . import update`` raise ImportError; the
    # package attribute is dropped so the import is not served from it.
    monkeypatch.setitem(sys.modules, "neptune_memory.control.update", None)
    monkeypatch.delattr(control_pkg, "update", raising=False)
    assert status.cmd_status(type("A", (), {"json": False})()) == 0
    assert "last check 2026-12-03T00:00:00Z" in capsys.readouterr().out
