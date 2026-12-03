# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The kirocrew, tmux and kiroom harness adapters.

* kirocrew: status/doctor against a fake ``KIROCREW_HOME`` (``installed.json``,
  app config, inventory) and fake agents carrying the shim; install/uninstall
  call ``kirocrew`` with the exact argv through a monkeypatched runner — and
  never when not confirmed. Nothing here can reach the real KiroCrew CLI.
* tmux: a REAL integration on a private server (``tmux -L nmcc-<rand> -f
  /dev/null``, always ``kill-server``-ed): inside a pane bound to a registry
  graph ``local`` with ``local`` storage, the launcher's ``hook prompt`` exits 0
  and writes the agent's per-turn state, and ``harness status tmux --json``
  run in the pane reports tmux present.
* kiroom: launcher checks against a fake ``PATH``.
"""

from __future__ import annotations

import json
import os
import secrets
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from _control_env import LAUNCHER, REPO, cc_env  # noqa: F401  (pytest fixture)
from neptune_memory.control import nmbridge, registry
from neptune_memory.control.adapters import base
from neptune_memory.control.adapters import kirocrew as kc_mod
from neptune_memory.control.adapters import kiroom as kr_mod
from neptune_memory.control.adapters import tmux as tm_mod

APP_DIR = REPO / "integrations" / "kirocrew"


def _opts(**kw):
    defaults = {"yes": False, "dry_run": False, "graph": "", "takeover": False, "no_cron": False,
                "repoint_only": False}
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _local_graph(alias="local"):
    registry.add_graph(alias, {"graph_id": "local", "episode_storage": "local", "supervisor": False},
                       make_current=True)


# ------------------------------------------------------------------ kirocrew


def _install_app(env, *, enabled=True, source=None, graph_id="g-app"):
    app = env.kirocrew_home / "apps" / "neptune-memory"
    (app / "data").mkdir(parents=True, exist_ok=True)
    (app / "installed.json").write_text(json.dumps({"enabled": enabled, "source": str(source or APP_DIR)}))
    (app / "data" / "config.json").write_text(json.dumps({"graph_id": graph_id}))
    return app


def _agents_with_shim(env, n=2):
    d = env.home / ".kiro" / "agents"
    d.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        (d / f"Agent{i}.json").write_text(json.dumps({"mcpServers": {"neptune-memory": {
            "command": "/py", "args": ["/crew/apps/neptune-memory/bin/nm-kirocrew-mcp-shim"]}}}))
    (d / "Plain.json").write_text(json.dumps({"mcpServers": {}}))


class FakeRunner:
    def __init__(self, rc=0):
        self.calls = []
        self.rc = rc

    def __call__(self, argv, timeout=None, **kw):
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(argv, self.rc, stdout="kirocrew 0.9.0.4\n", stderr="")


@pytest.fixture
def kc(cc_env, monkeypatch):
    runner = FakeRunner()
    monkeypatch.setattr(kc_mod, "_run", runner)
    monkeypatch.setattr(kc_mod, "_kirocrew_bin", lambda: "/fake/bin/kirocrew")
    return SimpleNamespace(env=cc_env, runner=runner, adapter=kc_mod.ADAPTER)


class TestKiroCrewAdapter:
    def test_detect_reads_the_version_through_the_runner(self, kc):
        det = kc.adapter.detect()
        assert det["installed"] and det["version"] == "0.9.0.4"
        assert kc.runner.calls == [["/fake/bin/kirocrew", "--version"]]

    def test_status_counts_shim_agents_and_flags_graph_mismatch(self, kc):
        _install_app(kc.env, graph_id="g-app")
        _agents_with_shim(kc.env, n=2)
        registry.add_graph("team", {"graph_id": "g-registry"}, make_current=True)
        st = kc.adapter.status()
        assert st["installed"] and st["enabled"] and st["bound"]
        assert st["source_is_this_checkout"] is True
        assert st["shim_agents"] == 2
        assert st["graph_mismatch"] is True and "g-app != registry graph g-registry" in st["summary"]

    def test_status_no_mismatch_when_ids_agree(self, kc):
        _install_app(kc.env, graph_id="g-same")
        registry.add_graph("team", {"graph_id": "g-same"}, make_current=True)
        assert kc.adapter.status()["graph_mismatch"] is False

    def test_status_survives_a_null_graphs_key(self, kc, monkeypatch):
        """A present-but-null "graphs" made `.get(alias)` raise
        AttributeError, which status/doctor do not catch."""
        _install_app(kc.env, graph_id="g-app")
        monkeypatch.setattr(registry, "load", lambda: {"current_graph": "team", "graphs": None})
        assert kc_mod._registry_graph_id() == ("team", "")
        assert kc.adapter.status()["installed"]

    def test_doctor_rows_fold_the_app_doctor_without_recursing(self, kc, monkeypatch):
        _install_app(kc.env, source="/elsewhere/kirocrew", graph_id="g-app")
        registry.add_graph("team", {"graph_id": "g-registry"}, make_current=True)
        calls = []

        def fake_app_doctor(data_dir=None):
            calls.append(data_dir)
            return {"ok": True, "result": {"ok": False, "checks": [
                {"name": "graph_id", "ok": True, "detail": "g-app"},
                {"name": "worker supervisor", "ok": False, "detail": "not running"},
                {"name": "control_center", "ok": True, "detail": "would recurse"}]}}

        monkeypatch.setattr(nmbridge, "app_doctor", fake_app_doctor)
        rows = {r["name"]: r for r in kc.adapter.doctor()}
        assert all(r["section"] == "harness:kirocrew" for r in rows.values())
        assert rows["app enabled"]["status"] == "ok"
        assert rows["app source"]["status"] == "warn"
        assert rows["app graph"]["status"] == "warn"
        assert rows["app:graph_id"]["status"] == "ok"
        assert rows["app:worker supervisor"]["status"] == "error"
        assert "app:control_center" not in rows
        assert len(calls) == 1

    def test_app_doctor_for_real_runs_without_the_control_center_row(self, kc):
        _install_app(kc.env, graph_id="")
        res = nmbridge.app_doctor()
        assert res["ok"], res
        names = [c["name"] for c in res["result"]["checks"]]
        assert "graph_id" in names and "control_center" not in names

    def test_doctor_not_installed_is_a_skip(self, kc):
        rows = kc.adapter.doctor()
        assert [r["status"] for r in rows] == ["skip"]

    def test_install_runs_the_exact_argv_after_confirmation(self, kc):
        _local_graph()
        res = kc.adapter.install(_opts(yes=True))
        assert res["ok"], res
        assert kc.runner.calls == [["/fake/bin/kirocrew", "app", "install", str(APP_DIR)],
                                   ["/fake/bin/kirocrew", "app", "enable", "neptune-memory"]]
        rec = registry.harness_record("kirocrew")
        assert rec["installed_by_us"] and rec["enabled_by_us"]
        assert not any("restart" in a or "gateway" in a for c in kc.runner.calls for a in c)

    def test_install_without_confirmation_runs_nothing(self, kc, monkeypatch):
        _local_graph()
        with pytest.raises(base.AdapterError):  # no TTY, no --yes
            kc.adapter.install(_opts())
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
        monkeypatch.setattr("builtins.input", lambda prompt="": "n")
        res = kc.adapter.install(_opts())
        assert res["ok"] is False
        assert kc.runner.calls == []

    def test_install_refuses_without_a_graph(self, kc):
        with pytest.raises(base.AdapterError):
            kc.adapter.install(_opts(yes=True))
        assert kc.runner.calls == []

    def test_install_refuses_another_source_unless_takeover(self, kc):
        _local_graph()
        _install_app(kc.env, source="/elsewhere/kirocrew")
        res = kc.adapter.install(_opts(yes=True))
        assert res["ok"] is False and "--takeover" in res["error"]
        assert kc.runner.calls == []
        res = kc.adapter.install(_opts(yes=True, takeover=True))
        assert res["ok"]
        assert kc.runner.calls[0] == ["/fake/bin/kirocrew", "app", "install", str(APP_DIR)]

    def test_already_installed_and_enabled_here_changes_nothing(self, kc):
        _local_graph()
        _install_app(kc.env)
        res = kc.adapter.install(_opts(yes=True))
        assert res["ok"] and res["changes"] == [] and kc.runner.calls == []

    def test_uninstall_exact_argv_and_only_when_confirmed(self, kc, monkeypatch):
        _local_graph()
        assert kc.adapter.install(_opts(yes=True))["ok"]
        _install_app(kc.env)  # what kirocrew would have written
        kc.runner.calls.clear()
        with pytest.raises(base.AdapterError):
            kc.adapter.uninstall(_opts())
        assert kc.runner.calls == []
        res = kc.adapter.uninstall(_opts(yes=True))
        assert res["ok"], res
        assert kc.runner.calls == [["/fake/bin/kirocrew", "app", "uninstall", "neptune-memory"]]
        assert registry.harness_record("kirocrew") in (None, {})

    def test_uninstall_refuses_an_app_we_did_not_install(self, kc):
        _install_app(kc.env)
        res = kc.adapter.uninstall(_opts(yes=True))
        assert res["ok"] is False and kc.runner.calls == []

    def test_install_reports_a_hung_kirocrew_and_records_what_ran(self, kc, monkeypatch):
        """A kirocrew that hangs or cannot start escaped
        as an uncaught TimeoutExpired/OSError."""
        _local_graph()

        def runner(argv, timeout=None, **kw):
            kc.runner.calls.append(list(argv))
            if argv[2] == "enable":
                raise subprocess.TimeoutExpired(argv, 120)
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(kc_mod, "_run", runner)
        res = kc.adapter.install(_opts(yes=True))
        assert res["ok"] is False and "did not run: timed out after 120s" in res["error"], res
        assert [c["action"] for c in res["changes"]] == ["install"]
        rec = registry.harness_record("kirocrew")
        assert rec["installed_by_us"] and not rec["enabled_by_us"]

    def test_uninstall_reports_a_kirocrew_that_cannot_start(self, kc, monkeypatch):
        _local_graph()
        assert kc.adapter.install(_opts(yes=True))["ok"]
        _install_app(kc.env)

        def missing(argv, timeout=None, **kw):
            raise FileNotFoundError(2, "No such file or directory")

        monkeypatch.setattr(kc_mod, "_run", missing)
        res = kc.adapter.uninstall(_opts(yes=True))
        assert res["ok"] is False and "did not run: No such file or directory" in res["error"], res
        assert registry.harness_record("kirocrew")  # nothing was uninstalled: still recorded

    @pytest.mark.parametrize("missing", ["kirocrew", "app"])
    def test_install_that_cannot_run_is_not_a_success(self, kc, monkeypatch, missing):
        """No kirocrew on PATH / no integrations/kirocrew app
        planned no changes and only a warning, and install returned ok."""
        _local_graph()
        if missing == "kirocrew":
            monkeypatch.setattr(kc_mod, "_kirocrew_bin", lambda: None)
            want = "kirocrew is not on PATH"
        else:
            monkeypatch.setattr(kc_mod, "_app_dir", lambda: None)
            want = "no integrations/kirocrew app"
        res = kc.adapter.install(_opts(yes=True))
        assert res["ok"] is False and want in res["error"], res
        assert res["changes"] == [] and kc.runner.calls == []
        assert registry.harness_record("kirocrew") in (None, {})

    @pytest.mark.parametrize("missing", ["kirocrew", "app"])
    def test_dry_run_that_cannot_run_is_not_a_success(self, kc, monkeypatch, capsys, missing):
        """The --dry-run branch returned ok before the blocked
        check, so a dry run reported success where the real install fails."""
        from neptune_memory.control import cli

        _local_graph()
        if missing == "kirocrew":
            monkeypatch.setattr(kc_mod, "_kirocrew_bin", lambda: None)
            want = "kirocrew is not on PATH"
        else:
            monkeypatch.setattr(kc_mod, "_app_dir", lambda: None)
            want = "no integrations/kirocrew app"
        before = json.dumps(kc.env.control_json(), sort_keys=True)
        res = kc.adapter.install(_opts(dry_run=True))
        assert res["ok"] is False and want in res.get("error", ""), res
        assert res["dry_run"] is True and res["changes"] == []
        rc = cli.main(["harness", "install", "kirocrew", "--dry-run"])
        out = capsys.readouterr().out
        assert rc != 0, out
        assert want in out and "dry run — nothing written" in out, out
        assert kc.runner.calls == []
        assert json.dumps(kc.env.control_json(), sort_keys=True) == before  # nothing written
        assert not (kc.env.kirocrew_home / "apps").exists()

    def test_refresh_is_a_noop_with_a_note(self, kc):
        res = kc.adapter.refresh(_opts())
        assert res["ok"] and res["changes"] == [] and "Re-wire" in res["warnings"][0]
        assert kc.runner.calls == []


# ---------------------------------------------------------------------- kiroom


def paths_local_bin(env) -> Path:
    return env.home / ".local" / "bin"


def _fake_path(tmp_path, targets: dict) -> str:
    d = tmp_path / "fakebin"
    d.mkdir(exist_ok=True)
    for name, target in targets.items():
        (d / name).symlink_to(target)
    return str(d)


class TestKiRoomAdapter:
    def test_not_installed_is_a_skip(self, cc_env):
        assert [r["status"] for r in kr_mod.ADAPTER.doctor()] == ["skip"]

    def test_launchers_into_this_checkout_and_plugin(self, cc_env, tmp_path, monkeypatch):
        mf = cc_env.home / ".kiroom" / "plugins" / "neptune-memory" / "manifest.json"
        mf.parent.mkdir(parents=True)
        mf.write_text(json.dumps({"id": "neptune-memory", "version": "0.1.0"}))
        monkeypatch.setenv("PATH", _fake_path(tmp_path, {n: REPO / "bin" / n for n in kr_mod.LAUNCHERS}))
        st = kr_mod.ADAPTER.status()
        assert st["bound"] is True
        assert all(r["ours"] for r in st["launchers"].values())
        rows = kr_mod.ADAPTER.doctor()
        assert {r["status"] for r in rows} == {"ok"}
        assert kr_mod.ADAPTER.detect()["plugin_version"] == "0.1.0"

    def test_a_broken_launcher_link_is_not_a_launcher(self, cc_env, tmp_path, monkeypatch):
        """Os.path.lexists is true for a dangling link, so a
        broken ~/.local/bin link into this checkout counted as our launcher:
        status said bound, doctor said OK, and install had nothing to do,
        though KiRoom could not run it."""
        from neptune_memory.control import paths

        mf = cc_env.home / ".kiroom" / "plugins" / "neptune-memory" / "manifest.json"
        mf.parent.mkdir(parents=True)
        mf.write_text(json.dumps({"id": "neptune-memory", "version": "0.1.0"}))
        monkeypatch.setenv("PATH", _fake_path(tmp_path, {n: REPO / "bin" / n for n in kr_mod.LAUNCHERS}))
        broken = kr_mod.LAUNCHERS[0]
        paths.local_bin().mkdir(parents=True, exist_ok=True)
        (paths.local_bin() / broken).symlink_to(REPO / "bin" / "no-such-launcher")
        rep = kr_mod.launcher_report()
        assert rep[broken]["ours"] is False and rep[broken]["broken"] is True, rep[broken]
        assert all(rep[n]["ours"] for n in kr_mod.LAUNCHERS if n != broken)
        assert kr_mod.ADAPTER.status()["bound"] is False
        rows = {r["name"]: r for r in kr_mod.ADAPTER.doctor()}
        assert rows[broken]["status"] == "warn" and "broken link" in rows[broken]["detail"], rows[broken]
        assert kr_mod.ADAPTER.plan(SimpleNamespace())["changes"], "install must repair the broken link"

    def test_foreign_and_missing_launchers(self, cc_env, tmp_path, monkeypatch):
        (cc_env.home / ".kiroom").mkdir()
        other = tmp_path / "other-checkout" / "neptune-memory-mcp"
        other.parent.mkdir()
        other.write_text("#!/bin/sh\n")
        other.chmod(0o755)
        monkeypatch.setenv("PATH", _fake_path(tmp_path, {
            "neptune-memory-mcp": other, "neptune-memory-context": REPO / "bin" / "neptune-memory-context"}))
        rows = {r["name"]: r for r in kr_mod.ADAPTER.doctor()}
        assert rows["neptune-memory-mcp"]["status"] == "warn"
        assert rows["neptune-memory-context"]["status"] == "ok"
        assert rows["neptune-memory-capture"]["status"] == "warn"  # B-7: a setup step, as in install rows
        assert rows["plugin"]["status"] == "warn"
        assert kr_mod.ADAPTER.status()["bound"] is False

    def test_launchers_in_local_bin_count_even_off_path(self, cc_env, tmp_path, monkeypatch):
        """B-7: KiRoom spawns launchers with its own PATH, so the doctor looks
        where install-launchers puts them, not only on the doctor's PATH."""
        (cc_env.home / ".kiroom").mkdir()
        local = cc_env.home / ".local" / "bin"
        local.mkdir(parents=True, exist_ok=True)
        for n in kr_mod.LAUNCHERS:
            (local / n).symlink_to(REPO / "bin" / n)
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
        rows = {r["name"]: r for r in kr_mod.ADAPTER.doctor()}
        assert all(rows[n]["status"] == "ok" for n in kr_mod.LAUNCHERS), rows
        assert not any(r["status"] == "error" for r in rows.values())

    def test_install_runs_install_launchers_and_uninstall_keeps_them(self, cc_env, tmp_path, monkeypatch):
        from neptune_memory.control import paths

        _local_graph()
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
        calls = []

        def run(argv, timeout=None):
            # As bin/install-launchers: link every launcher (r17 #2 checks they exist).
            calls.append(argv)
            paths.local_bin().mkdir(parents=True, exist_ok=True)
            for n in kr_mod.LAUNCHERS:
                (paths.local_bin() / n).symlink_to(REPO / "bin" / n)
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(kr_mod, "_run", run)
        res = kr_mod.ADAPTER.install(_opts(yes=True))
        assert res["ok"], res
        assert len(calls) == 1 and calls[0][-2:] == [str(REPO / "bin" / "install-launchers"), "--keep-foreign"]
        assert res["steps"]
        calls.clear()
        res = kr_mod.ADAPTER.uninstall(_opts(yes=True))
        assert res["ok"] and calls == [] and res["changes"] == []

    def test_uninstall_without_a_record_records_no_optout(self, cc_env, capsys):
        """Uninstall forgot the harness unconditionally, and
        forgetting records the auto-bind opt-out, so `harness uninstall kiroom`
        on a never-bound KiRoom silently blocked auto-bind for good. Like the
        kiro-cli and Claude Code adapters, nothing recorded means nothing to do."""
        _local_graph()
        before = cc_env.control_json()
        assert not registry.harness_record("kiroom")
        res = kr_mod.ADAPTER.uninstall(_opts(yes=True))
        assert "kiroom" not in registry.harness_optouts(registry.load())
        assert cc_env.control_json() == before
        assert res["ok"] is True and res["changes"] == [], res
        assert any("kiroom is not bound" in w for w in res["warnings"]), res
        assert "manual:" not in capsys.readouterr().out
        # A recorded KiRoom is still forgotten, with the opt-out.
        registry.record_harness("kiroom", {"launchers": list(kr_mod.LAUNCHERS)})
        assert kr_mod.ADAPTER.uninstall(_opts(yes=True))["ok"]
        assert not registry.harness_record("kiroom")
        assert "kiroom" in registry.harness_optouts(registry.load())

    def test_install_not_confirmed_runs_nothing(self, cc_env, tmp_path, monkeypatch):
        _local_graph()
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
        calls = []
        monkeypatch.setattr(kr_mod, "_run", lambda argv, timeout=None: calls.append(argv))
        with pytest.raises(base.AdapterError):
            kr_mod.ADAPTER.install(_opts())
        assert calls == []

    @pytest.mark.parametrize("exc, expect", [
        (subprocess.TimeoutExpired(["install-launchers"], 120), "did not run: timed out after 120s"),
        (PermissionError(13, "Permission denied"), "did not run: Permission denied"),
    ])
    def test_install_reports_a_hung_or_unstartable_install_launchers(self, cc_env, tmp_path, monkeypatch,
                                                                     exc, expect):
        """A TimeoutExpired/OSError from bin/install-launchers
        escaped install as an uncaught traceback; it is a structured error, and
        nothing is recorded."""
        _local_graph()
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))

        def boom(argv, timeout=None):
            raise exc

        monkeypatch.setattr(kr_mod, "_run", boom)
        res = kr_mod.ADAPTER.install(_opts(yes=True))
        assert res["ok"] is False and expect in res["error"], res
        assert res["changes"] == []
        assert registry.harness_record("kiroom") in (None, {})

    def test_install_with_a_launcher_still_foreign_is_not_a_success(self, cc_env, tmp_path, monkeypatch):
        """Install-launchers runs --keep-foreign, so it exits 0
        and leaves another checkout's launcher in place; install recorded the
        harness and reported ok while status said bound: False."""
        _local_graph()
        (cc_env.home / ".kiroom").mkdir()
        other = tmp_path / "other-checkout" / "neptune-memory-mcp"
        other.parent.mkdir()
        other.write_text("#!/bin/sh\n")
        other.chmod(0o755)
        monkeypatch.setenv("PATH", _fake_path(tmp_path, {"neptune-memory-mcp": other}))
        calls = []
        monkeypatch.setattr(kr_mod, "_run", lambda argv, timeout=None: calls.append(argv)
                            or subprocess.CompletedProcess(argv, 0, "", ""))
        res = kr_mod.ADAPTER.install(_opts(yes=True))
        assert len(calls) == 1
        assert res["ok"] is False, res
        assert "neptune-memory-mcp" in res["error"] and "other-checkout" in res["error"], res
        assert registry.harness_record("kiroom") in (None, {})

    def test_install_with_a_broken_launcher_left_names_it_broken_not_foreign(self, cc_env, tmp_path, monkeypatch):
        """A dangling link into this checkout left after
        install-launchers was reported as resolving "outside this checkout",
        with the --keep-foreign remedy. It is a broken link, and says so."""
        from neptune_memory.control import paths

        _local_graph()
        (cc_env.home / ".kiroom").mkdir()
        monkeypatch.setenv("PATH", _fake_path(tmp_path, {n: REPO / "bin" / n for n in kr_mod.LAUNCHERS}))
        broken = kr_mod.LAUNCHERS[0]
        paths.local_bin().mkdir(parents=True, exist_ok=True)
        (paths.local_bin() / broken).symlink_to(REPO / "bin" / "no-such-launcher")
        monkeypatch.setattr(kr_mod, "_run", lambda argv, timeout=None: subprocess.CompletedProcess(argv, 0, "", ""))
        res = kr_mod.ADAPTER.install(_opts(yes=True))
        assert res["ok"] is False, res
        assert broken in res["error"] and "broken link" in res["error"], res
        assert "outside this checkout" not in res["error"] and "--keep-foreign" not in res["error"], res
        assert registry.harness_record("kiroom") in (None, {})

    def test_r17_install_with_a_launcher_still_missing_is_not_a_success(self, cc_env, tmp_path, monkeypatch):
        """A launcher bin/install-launchers failed to create at
        all (not in ~/.local/bin, not on PATH) was neither broken, foreign nor
        ours, so install reported ok and recorded the harness while
        status["bound"] was False. Install fails and names it."""
        from neptune_memory.control import paths

        _local_graph()
        (cc_env.home / ".kiroom").mkdir()
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
        missing = kr_mod.LAUNCHERS[-1]

        def run(argv, timeout=None):
            paths.local_bin().mkdir(parents=True, exist_ok=True)
            for n in kr_mod.LAUNCHERS:
                if n != missing:
                    (paths.local_bin() / n).symlink_to(REPO / "bin" / n)
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(kr_mod, "_run", run)
        res = kr_mod.ADAPTER.install(_opts(yes=True))
        assert res["ok"] is False, res
        assert missing in res["error"] and "missing" in res["error"], res
        assert not any(n in res["error"] for n in kr_mod.LAUNCHERS if n != missing), res
        assert registry.harness_record("kiroom") in (None, {})
        assert kr_mod.ADAPTER.status()["bound"] is False
        # The dry run still plans the install (the launcher is missing), as status says.
        dry = kr_mod.ADAPTER.install(_opts(yes=True, dry_run=True))
        assert dry["ok"] is True and dry["changes"], dry

    def test_dry_run_without_install_launchers_is_not_a_success(self, cc_env, tmp_path, monkeypatch, capsys):
        """With no bin/install-launchers a real install fails
        (no changes, only a warning) but the dry run returned ok first."""
        from neptune_memory.control import cli

        _local_graph()
        bare = tmp_path / "bare-checkout"
        bare.mkdir()
        monkeypatch.setattr(kr_mod.paths, "checkout_root", lambda *a, **k: bare)
        calls = []
        monkeypatch.setattr(kr_mod, "_run", lambda argv, timeout=None: calls.append(argv))
        before = json.dumps(cc_env.control_json(), sort_keys=True)
        real = kr_mod.ADAPTER.install(_opts(yes=True))
        assert real["ok"] is False and "no bin/install-launchers" in real["error"], real
        res = kr_mod.ADAPTER.install(_opts(dry_run=True))
        assert res["ok"] is False and res["error"] == real["error"], res
        assert res["dry_run"] is True and res["changes"] == []
        capsys.readouterr()
        rc = cli.main(["harness", "install", "kiroom", "--dry-run"])
        out = capsys.readouterr().out
        assert rc != 0, out
        assert "no bin/install-launchers" in out and "dry run — nothing written" in out, out
        assert calls == []
        assert json.dumps(cc_env.control_json(), sort_keys=True) == before  # nothing written
        assert not paths_local_bin(cc_env).exists()


# ------------------------------------------------------------------------ tmux


class TestTmuxUnit:
    def test_install_reports_a_hung_install_script(self, cc_env, monkeypatch):
        """Bin/tmux/install timing out escaped as an
        uncaught TimeoutExpired."""
        _local_graph()
        monkeypatch.setattr(tm_mod, "_tmux_bin", lambda: "/fake/tmux")

        def hung(argv, timeout=None, env=None):
            raise subprocess.TimeoutExpired(argv, 120)

        monkeypatch.setattr(tm_mod, "_run", hung)
        res = tm_mod.ADAPTER.install(_opts(yes=True, no_cron=True))
        assert res["ok"] is False and "bin/tmux/install did not run: timed out after 120s" in res["error"]
        assert not registry.harness_record("tmux")

    def test_install_argv_and_no_cron(self, cc_env, monkeypatch):
        _local_graph()
        monkeypatch.setattr(tm_mod, "_tmux_bin", lambda: "/fake/tmux")
        calls = []
        monkeypatch.setattr(tm_mod, "_run", lambda argv, timeout=None, env=None: calls.append(argv)
                            or subprocess.CompletedProcess(argv, 0, "", ""))
        assert tm_mod.ADAPTER.install(_opts(yes=True, no_cron=True))["ok"]
        assert calls == [["bash", str(REPO / "bin" / "tmux" / "install"), "--no-cron"]]
        calls.clear()
        with pytest.raises(base.AdapterError):
            tm_mod.ADAPTER.install(_opts())
        assert calls == []

    def test_refresh_keeps_an_install_without_cron(self, cc_env, monkeypatch):
        """B-5: `harness refresh tmux` has no --no-cron flag; the recorded
        choice decides, so a cron-free install stays cron-free."""
        _local_graph()
        monkeypatch.setattr(tm_mod, "_tmux_bin", lambda: "/fake/tmux")
        calls = []
        monkeypatch.setattr(tm_mod, "_run", lambda argv, timeout=None, env=None: calls.append(argv)
                            or subprocess.CompletedProcess(argv, 0, "", ""))
        assert tm_mod.ADAPTER.install(_opts(yes=True, no_cron=True))["ok"]
        calls.clear()
        assert tm_mod.ADAPTER.refresh(_opts(yes=True))["ok"]
        assert calls == [["bash", str(REPO / "bin" / "tmux" / "install"), "--no-cron"]]
        assert tm_mod.ADAPTER.install(_opts(yes=True))["ok"]  # an explicit install with cron
        calls.clear()
        assert tm_mod.ADAPTER.refresh(_opts(yes=True))["ok"]
        assert calls == [["bash", str(REPO / "bin" / "tmux" / "install")]]

    def test_uninstall_removes_only_what_install_put_there(self, cc_env):
        bdir = cc_env.home / ".neptune-memory" / "bin"
        bdir.mkdir(parents=True)
        src = REPO / "bin" / "tmux"
        shutil.copy(src / "tmux-bell", bdir / "tmux-bell")          # identical copy → ours
        (bdir / "tmux-heat").write_text("# user edited\n")         # differs → kept
        (bdir / "tmux-window-create").symlink_to(src / "tmux-window-create")  # link into checkout → ours
        (bdir / "my-own-script").write_text("x")                   # not installed by us → kept
        (cc_env.home / ".tmux-setup.sh").symlink_to(bdir / "tmux-setup-v3.sh")
        registry.record_harness("tmux", {"cron": False})  # uninstall acts on a recorded install only
        res = tm_mod.ADAPTER.uninstall(_opts(yes=True))
        assert res["ok"], res
        assert not (bdir / "tmux-bell").exists()
        assert not (bdir / "tmux-window-create").is_symlink()
        assert not (cc_env.home / ".tmux-setup.sh").is_symlink()
        assert (bdir / "tmux-heat").read_text() == "# user edited\n"
        assert (bdir / "my-own-script").exists()
        assert any("crontab" in w for w in res["warnings"])

    def test_uninstall_plan_says_identical_scripts_go_whoever_installed_them(self, cc_env, capsys):
        """Uninstall removes every script in
        ~/.neptune-memory/bin that matches this checkout's copy, including ones
        a fleet bin/tmux/install put there before the control center recorded
        anything. The plan must say so before the user confirms."""
        bdir = cc_env.home / ".neptune-memory" / "bin"
        bdir.mkdir(parents=True)
        shutil.copy(REPO / "bin" / "tmux" / "tmux-bell", bdir / "tmux-bell")
        registry.record_harness("tmux", {"cron": False, "scripts": ["tmux-bell"]})
        res = tm_mod.ADAPTER.uninstall(_opts(dry_run=True))
        assert res["ok"] and res["dry_run"], res
        change = next(c for c in res["changes"] if c["file"] == str(bdir / "tmux-bell"))
        assert "matches this checkout's copy" in change["detail"]
        assert any("even if another bin/tmux/install" in w for w in res["warnings"]), res["warnings"]
        assert (bdir / "tmux-bell").exists()

    def test_install_records_the_script_names(self, cc_env, monkeypatch):
        """Install recorded only bin_dir and cron, so uninstall had
        to re-parse the current checkout to know what to remove."""
        _local_graph()
        monkeypatch.setattr(tm_mod, "_tmux_bin", lambda: "/fake/tmux")
        monkeypatch.setattr(tm_mod, "_run", lambda argv, timeout=None, env=None:
                            subprocess.CompletedProcess(argv, 0, "", ""))
        assert tm_mod.ADAPTER.install(_opts(yes=True, no_cron=True))["ok"]
        names = registry.harness_record("tmux").get("scripts")
        assert names and names == tm_mod._installed_scripts() and "tmux-bell" in names

    @pytest.mark.parametrize("record", [{"cron": False, "scripts": ["tmux-bell"]}, {"cron": False}])
    def test_uninstall_without_a_checkout_keeps_the_record(self, cc_env, monkeypatch, record):
        """With no checkout (or a bin/tmux/install it could not
        parse) uninstall named no script to remove, still said ok and forgot
        the harness, stranding the scripts and the cron entries that run them
        with no record to finish from. One it cannot verify, or cannot name,
        keeps the record now and says so."""
        bdir = cc_env.home / ".neptune-memory" / "bin"
        bdir.mkdir(parents=True)
        shutil.copy(REPO / "bin" / "tmux" / "tmux-bell", bdir / "tmux-bell")
        registry.record_harness("tmux", record)
        monkeypatch.setattr(tm_mod.paths, "checkout_root", lambda: None)
        res = tm_mod.ADAPTER.uninstall(_opts(yes=True))
        assert res["ok"] is False and str(bdir) in res["error"], res
        assert (bdir / "tmux-bell").exists()
        assert registry.harness_record("tmux")

    def test_uninstall_without_a_record_changes_nothing(self, cc_env):
        """Uninstall ran forget_harness with no record check, so
        uninstalling a tmux the control center never bound recorded an
        auto-bind opt-out, and removed scripts a manual bin/tmux/install had
        put there. With no record: nothing removed, no opt-out, and it says so."""
        bdir = cc_env.home / ".neptune-memory" / "bin"
        bdir.mkdir(parents=True)
        src = REPO / "bin" / "tmux"
        shutil.copy(src / "tmux-bell", bdir / "tmux-bell")  # a manual bin/tmux/install's copy
        (bdir / "tmux-window-create").symlink_to(src / "tmux-window-create")
        assert not registry.harness_record("tmux")
        res = tm_mod.ADAPTER.uninstall(_opts(yes=True))
        assert res["ok"] is True and res["changes"] == [], res
        assert "tmux was not installed by the control center" in res["warnings"]
        assert (bdir / "tmux-bell").exists() and (bdir / "tmux-window-create").is_symlink()
        assert "tmux" not in registry.harness_optouts(registry.load())

    def test_uninstall_with_a_failed_removal_is_not_a_clean_uninstall(self, cc_env, monkeypatch):
        """An unlink failure was only a warning; uninstall still
        forgot the harness and returned ok, so a re-run could not finish it."""
        bdir = cc_env.home / ".neptune-memory" / "bin"
        bdir.mkdir(parents=True)
        src = REPO / "bin" / "tmux"
        shutil.copy(src / "tmux-bell", bdir / "tmux-bell")
        (bdir / "tmux-window-create").symlink_to(src / "tmux-window-create")
        registry.record_harness("tmux", {"cron": False})
        real_unlink = Path.unlink

        def unlink(self, *a, **kw):
            if self.name == "tmux-bell":
                raise PermissionError(13, "Permission denied")
            return real_unlink(self, *a, **kw)

        monkeypatch.setattr(Path, "unlink", unlink)
        res = tm_mod.ADAPTER.uninstall(_opts(yes=True))
        assert res["ok"] is False, res
        assert str(bdir / "tmux-bell") in res["error"] and "Permission denied" in res["error"]
        assert registry.harness_record("tmux")  # still recorded: a re-run finishes it
        assert not (bdir / "tmux-window-create").is_symlink()  # what could go, went
        assert [c["file"] for c in res["changes"]] == [str(bdir / "tmux-window-create")]

    def test_an_unreadable_setup_link_is_left_in_place_not_a_crash(self, cc_env, monkeypatch):
        """The ~/.tmux-setup.sh readlink sat outside the
        try/except OSError, so a link replaced mid-uninstall crashed it."""
        bdir = cc_env.home / ".neptune-memory" / "bin"
        bdir.mkdir(parents=True)
        link = cc_env.home / ".tmux-setup.sh"
        link.symlink_to(bdir / "tmux-setup-v3.sh")
        real_readlink = os.readlink

        def readlink(p, *a, **kw):
            if Path(p) == link:
                raise FileNotFoundError(2, "No such file or directory", str(p))
            return real_readlink(p, *a, **kw)

        monkeypatch.setattr(tm_mod.os, "readlink", readlink)
        removable, manual = tm_mod.ADAPTER._removable()
        assert link not in removable
        assert f"{link} unreadable — left in place" in manual
        assert link.is_symlink()

    def test_doctor_rows(self, cc_env, monkeypatch):
        monkeypatch.setattr(tm_mod, "_tmux_bin", lambda: "/fake/tmux")
        monkeypatch.setattr(tm_mod, "_run", lambda argv, timeout=None, env=None:
                            subprocess.CompletedProcess(argv, 0, "tmux 3.8\n", ""))
        monkeypatch.setattr(tm_mod, "_bound_harnesses", lambda: [])
        rows = {r["name"]: r for r in tm_mod.ADAPTER.doctor()}
        assert rows["tmux"]["status"] == "ok" and "3.8" in rows["tmux"]["detail"]
        assert rows["bell scripts"]["status"] == "warn"
        assert rows["pane agents"]["status"] == "warn"
        assert "kiro-cli or claude-code" in rows["pane agents"]["detail"]


TMUX = shutil.which("tmux")


def _tmux_version(exe) -> tuple:
    """(major, minor) from `tmux -V` ("tmux 3.4", "tmux next-3.5", "tmux 1.8"),
    () when it cannot be read."""
    try:
        out = subprocess.run([exe, "-V"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ()
    m = re.search(r"(\d+)\.(\d+)", out)
    return (int(m.group(1)), int(m.group(2))) if m else ()


# `new-session -c` needs tmux 1.9; an older tmux fails the test for the host's
# reason, not ours.
TMUX_OK = bool(TMUX) and _tmux_version(TMUX) >= (1, 9)


@pytest.mark.skipif(not TMUX_OK, reason="needs tmux 1.9 or later")
class TestTmuxIntegration:
    def _tmux(self, sock, *args, check=True):
        return subprocess.run([TMUX, "-L", sock, "-f", "/dev/null", *args], capture_output=True, text=True,
                              timeout=20, check=check)

    def test_hook_in_a_bound_pane_and_status_from_inside(self, cc_env, tmp_path):
        if not (REPO / ".venv" / "bin" / "python3").exists():
            pytest.skip("no checkout venv (bin/neptune-memory hook needs it)")
        _local_graph()
        work = tmp_path / "work"
        work.mkdir()
        registry.bind(str(work), "S-00000abc", "local")
        payload = tmp_path / "payload.json"
        payload.write_text(json.dumps({"prompt": "hello from the pane", "cwd": str(work)}))
        rc_file, status_file = tmp_path / "hook.rc", tmp_path / "status.json"
        script = tmp_path / "in-pane.sh"
        script.write_text(
            "#!/bin/bash\n"
            f"'{LAUNCHER}' hook prompt --harness kiro-cli --agent t < '{payload}' > '{tmp_path}/hook.out' 2>&1\n"
            f"echo $? > '{rc_file}.tmp' && mv '{rc_file}.tmp' '{rc_file}'\n"
            f"'{LAUNCHER}' harness status tmux --json > '{status_file}.tmp' 2>'{tmp_path}/status.err'\n"
            f"mv '{status_file}.tmp' '{status_file}'\n")
        script.chmod(0o755)
        sock = f"nmcc-{secrets.token_hex(4)}"
        sock_path = ""
        try:
            # The server inherits this process's (isolated) environment.
            self._tmux(sock, "new-session", "-d", "-s", "t", "-c", str(work), "-x", "120", "-y", "30")
            sock_path = self._tmux(sock, "display-message", "-p", "#{socket_path}").stdout.strip()
            self._tmux(sock, "send-keys", "-t", "t", f"'{script}'", "Enter")
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline and not status_file.exists():
                time.sleep(0.5)
            assert rc_file.exists(), (tmp_path / "hook.out").read_text() if (tmp_path / "hook.out").exists() else ""
            assert rc_file.read_text().strip() == "0"
            # The prompt hook saves last-prompt-<session>.json (mainline 2.44's
            # per-session prompt file; earlier, one folder-wide last-prompt.json).
            saved_files = sorted((work / "neptune-memory-state" / "t").glob("last-prompt*.json"))
            assert len(saved_files) == 1, sorted(str(p) for p in work.rglob("*"))
            saved = json.loads(saved_files[0].read_text())
            assert saved["prompt"] == "hello from the pane" and saved["scope_id"] == "scope/S-00000abc"
            assert status_file.exists(), (tmp_path / "status.err").read_text()
            st = json.loads(status_file.read_text())["harnesses"]["tmux"]
            assert st["available"] and st["tmux_present"] is True
            assert st["in_tmux"] is True  # ran inside the pane
        finally:
            self._tmux(sock, "kill-server", check=False)
            # tmux can leave the socket file behind after kill-server.
            if sock_path and os.path.basename(sock_path) == sock:
                try:
                    os.unlink(sock_path)
                except OSError:
                    pass
            assert self._tmux(sock, "ls", check=False).returncode != 0  # server gone


def test_tmux_uninstall_crontab_guidance_names_the_schedule_lines(cc_env):
    """The guidance named only the `# tmux-bell:` comment lines,
    so a literal reader kept the schedule lines that run the removed scripts."""
    _removable, manual = tm_mod.ADAPTER._removable()
    cron = [m for m in manual if "crontab -e" in m]
    assert len(cron) == 1, manual
    for needle in ("tmux-bell-age", "tmux-bell-check", "@reboot", "tmux-setup", "# tmux-bell:", "# tmux-reboot:"):
        assert needle in cron[0], cron[0]


def test_app_doctor_never_raises_when_the_data_dir_cannot_be_resolved(cc_env, monkeypatch):
    """The default data dir was resolved outside any guard, so a
    failure there escaped `app_doctor` despite the module's never-raises contract."""
    from neptune_memory.control import importers

    def boom():
        raise RuntimeError("no KiroCrew home")

    monkeypatch.setattr(importers, "kirocrew_data_dir", boom)
    res = nmbridge.app_doctor()
    assert res["ok"] is False and "no KiroCrew home" in res["error"], res


# ------------------------------------------------------- r17 #3: declined = refusal

def _r17_decline(monkeypatch):
    monkeypatch.setattr(base, "confirm", lambda plan, **kw: False)


def test_r17_declined_kirocrew_uninstall_is_cancelled(kc, monkeypatch):
    """A declined confirmation is a refusal (`harness` exits 2
    on {"cancelled": True}); the kirocrew adapter returned a plain failure, so
    the CLI exited 1. It is marked cancelled, and nothing ran."""
    _local_graph()
    assert kc.adapter.install(_opts(yes=True))["ok"]
    _install_app(kc.env)
    kc.runner.calls.clear()
    _r17_decline(monkeypatch)
    res = kc.adapter.uninstall(_opts())
    assert res["ok"] is False and res.get("cancelled") is True, res
    assert kc.runner.calls == []


def test_r17_declined_kirocrew_install_is_cancelled(kc, monkeypatch):
    _local_graph()
    _r17_decline(monkeypatch)
    res = kc.adapter.install(_opts())
    assert res["ok"] is False and res.get("cancelled") is True, res
    assert kc.runner.calls == []


def test_r17_declined_tmux_install_and_uninstall_are_cancelled(cc_env, monkeypatch):
    _local_graph()
    monkeypatch.setattr(tm_mod, "_tmux_bin", lambda: "/fake/tmux")
    calls = []
    monkeypatch.setattr(tm_mod, "_run", lambda argv, timeout=None, env=None: calls.append(argv)
                        or subprocess.CompletedProcess(argv, 0, "", ""))
    _r17_decline(monkeypatch)
    res = tm_mod.ADAPTER.install(_opts(no_cron=True))
    assert res["ok"] is False and res.get("cancelled") is True, res
    bdir = cc_env.home / ".neptune-memory" / "bin"
    bdir.mkdir(parents=True)
    shutil.copy(REPO / "bin" / "tmux" / "tmux-bell", bdir / "tmux-bell")
    registry.record_harness("tmux", {"cron": False})
    res = tm_mod.ADAPTER.uninstall(_opts())
    assert res["ok"] is False and res.get("cancelled") is True, res
    assert calls == [] and (bdir / "tmux-bell").exists()


def test_r17_declined_kiroom_install_is_cancelled(cc_env, tmp_path, monkeypatch):
    _local_graph()
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    calls = []
    monkeypatch.setattr(kr_mod, "_run", lambda argv, timeout=None: calls.append(argv))
    _r17_decline(monkeypatch)
    res = kr_mod.ADAPTER.install(_opts())
    assert res["ok"] is False and res.get("cancelled") is True, res
    assert calls == []


# ------------------------- a changes-only result is not "nothing changed"


def _r19_printed(res, verb, capsys) -> str:
    from neptune_memory.control import harness

    capsys.readouterr()
    harness._print_result(res, verb)
    return capsys.readouterr().out


def test_r19_tmux_install_reports_its_changes_not_nothing_changed(cc_env, monkeypatch, capsys):
    """Tmux reports what it did through ``changes`` only (no
    ``written``); a successful install printed "installed: nothing changed"."""
    _local_graph()
    monkeypatch.setattr(tm_mod, "_tmux_bin", lambda: "/fake/tmux")
    monkeypatch.setattr(tm_mod, "_run", lambda argv, timeout=None, env=None:
                        subprocess.CompletedProcess(argv, 0, "", ""))
    res = tm_mod.ADAPTER.install(_opts(yes=True, no_cron=True))
    assert res["ok"] and res["changes"] and not res.get("written"), res
    out = _r19_printed(res, "installed", capsys)
    assert "nothing changed" not in out, out
    assert "installed: 1 change(s) made" in out, out
    assert str(tm_mod._bin_dir()) in out, out


def test_r19_kirocrew_install_reports_its_changes_not_nothing_changed(kc, capsys):
    _local_graph()
    res = kc.adapter.install(_opts(yes=True))
    assert res["ok"] and res["changes"] and not res.get("written"), res
    out = _r19_printed(res, "installed", capsys)
    assert "nothing changed" not in out, out
    assert f"installed: {len(res['changes'])} change(s) made" in out, out


def test_r19_failed_partial_result_names_what_already_ran(capsys):
    res = {"ok": False, "error": "boom", "changes": [{"file": "kirocrew app", "action": "install", "detail": "x"}]}
    out = _r19_printed(res, "installed", capsys)
    assert "installed: failed — 1 change(s) made" in out and "install kirocrew app" in out, out


def test_r19_file_count_still_counts_files_and_empty_is_nothing_changed(capsys):
    res = {"written": ["/a", "/b"], "changes": [{"file": "/a", "action": "set"}, {"file": "/a", "action": "create"},
                                                {"file": "/b", "action": "set"}]}
    out = _r19_printed(res, "refreshed", capsys)
    assert "refreshed: 2 file(s) changed" in out and "change(s) made" not in out, out
    assert "refreshed: nothing changed" in _r19_printed({"changes": [], "written": []}, "refreshed", capsys)
