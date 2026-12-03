# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for harness discovery and automatic binding (autobind)."""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _control_env import cc_env  # noqa: E402,F401

from neptune_memory.control import adapters, autobind, fsutil, registry  # noqa: E402


class FakeAdapter:
    """Records calls; install/uninstall go through the real registry records."""

    def __init__(self, name: str, installed: bool = True, fail: bool = False):
        self.name, self.installed, self.fail = name, installed, fail
        self.calls = []
        self.plans = []  # previews are not side effects; kept apart from calls

    def detect(self):
        return {"installed": self.installed, "version": "1.0", "detail": ""}

    def install(self, opts):
        self.calls.append(("install", opts.yes, opts.auto))
        if self.fail:
            raise RuntimeError("boom")
        registry.record_harness(self.name, {"effects": ["x"]})
        return {"ok": True, "changes": ["added"], "warnings": []}

    def plan(self, opts):
        # The dry-run preview path: without this the preview
        # raised AttributeError and only "cannot preview" was ever exercised.
        self.plans.append((opts.yes, opts.auto))
        return {"changes": [{"action": "write", "file": f"/fake/{self.name}.json", "detail": "add hook"}],
                "warnings": [f"{self.name} preview warning"],
                "skipped": [{"file": f"/fake/{self.name}.link", "reason": "symlink"}]}

    def refresh(self, opts):
        self.calls.append(("refresh", opts.yes, opts.auto))
        return {"ok": True, "changes": [], "warnings": []}

    def uninstall(self, opts):
        self.calls.append(("uninstall", opts.yes, opts.auto))
        registry.forget_harness(self.name)
        return {"ok": True, "changes": ["removed"]}


@pytest.fixture
def fakes(cc_env, monkeypatch):
    table = {
        "kiro-cli": FakeAdapter("kiro-cli"),
        "claude-code": FakeAdapter("claude-code"),
        "kirocrew": FakeAdapter("kirocrew"),
        "tmux": FakeAdapter("tmux"),
        "kiroom": FakeAdapter("kiroom", installed=False),
    }
    monkeypatch.setattr(adapters, "names", lambda: list(table))
    monkeypatch.setattr(adapters, "get", lambda name: table[name])
    monkeypatch.delenv(autobind.ENV_OFF, raising=False)
    return table


def _actions(rows):
    return {r["name"]: r["action"] for r in rows}


def test_enabled_by_default_and_switches(fakes, monkeypatch):
    assert autobind.enabled() is True
    autobind.set_auto(False)
    assert autobind.enabled() is False
    autobind.set_auto(True)
    monkeypatch.setenv(autobind.ENV_OFF, "1")
    assert autobind.enabled() is False
    monkeypatch.setenv(autobind.ENV_OFF, "0")
    assert autobind.enabled() is True


def test_plan_binds_only_auto_harnesses_found(fakes):
    acts = _actions(autobind.plan())
    assert acts == {"kiro-cli": "install", "claude-code": "install", "kirocrew": "none",
                    "tmux": "none", "kiroom": "none"}
    reasons = {r["name"]: r["reason"] for r in autobind.plan()}
    assert "harness install tmux" in reasons["tmux"]
    # self-managed harnesses are never asked (doctor --no-kirocrew must not reach KiroCrew)
    assert fakes["kirocrew"].calls == [] and reasons["kiroom"] == "not installed"
    (Path(os.environ["KIROCREW_HOME"])).mkdir(parents=True, exist_ok=True)
    assert "KiroCrew app" in {r["name"]: r["reason"] for r in autobind.plan()}["kirocrew"]


def test_plan_reports_missing_harness_and_bound_ones(fakes):
    fakes["claude-code"].installed = False
    registry.record_harness("kiro-cli", {"effects": []})
    acts = _actions(autobind.plan())
    assert acts["kiro-cli"] == "refresh"
    assert acts["claude-code"] == "none"


def test_sync_installs_then_refreshes_with_yes_and_auto(fakes):
    first = autobind.sync()
    assert [(r["name"], r["action"], r["ok"]) for r in first["results"]] == [
        ("kiro-cli", "install", True), ("claude-code", "install", True)]
    assert fakes["kiro-cli"].calls == [("install", True, True)]
    second = autobind.sync()
    assert [r["action"] for r in second["results"]] == ["refresh", "refresh"]
    assert fakes["kiro-cli"].calls[-1] == ("refresh", True, True)
    assert fakes["tmux"].calls == [] and fakes["kirocrew"].calls == []


def test_sync_persists_summary_privately(fakes):
    autobind.sync()
    path = autobind.state_file()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert autobind.last_sync()["results"][0]["name"] == "kiro-cli"


def test_partial_sync_keeps_other_harnesses_last_sync_record(fakes):
    """sync(only=[...]) merges into the recorded state rather than replacing
    it, so doctor/status still see the other harnesses' rows."""
    autobind.sync()
    before = {r["name"]: r for r in autobind.last_sync()["results"]}
    assert set(before) == {"kiro-cli", "claude-code"}
    out = autobind.sync(only=["kiro-cli"])
    # the returned summary describes only this run
    assert [r["name"] for r in out["results"]] == ["kiro-cli"]
    last = autobind.last_sync()
    by = {r["name"]: r for r in last["results"]}
    assert set(by) == {"kiro-cli", "claude-code"}
    assert by["claude-code"] == before["claude-code"]  # untouched
    assert before["kiro-cli"]["action"] == "install"
    assert by["kiro-cli"]["action"] == "refresh"  # this run's row replaced the old one
    assert last["at"] == out["at"] and last["dry_run"] is False


def test_dry_run_changes_nothing(fakes):
    out = autobind.sync(dry_run=True)
    assert {r["name"] for r in out["results"]} == {"kiro-cli", "claude-code"}
    assert fakes["kiro-cli"].calls == [] and not os.path.exists(autobind.state_file())
    assert registry.load()["harnesses"] == {}
    # the adapter's preview reaches the result
    by = {r["name"]: r for r in out["results"]}
    assert fakes["kiro-cli"].plans == [(True, True)]
    assert by["kiro-cli"]["changes"] == [{"action": "write", "file": "/fake/kiro-cli.json", "detail": "add hook"}]
    assert by["kiro-cli"]["warnings"] == ["kiro-cli preview warning"]
    assert by["kiro-cli"]["skipped"] == [{"file": "/fake/kiro-cli.link", "reason": "symlink"}]


def test_dry_run_preview_failure_is_a_warning_not_a_failure(fakes, monkeypatch):
    monkeypatch.setattr(fakes["kiro-cli"], "plan", lambda opts: (_ for _ in ()).throw(RuntimeError("no")))
    by = {r["name"]: r for r in autobind.sync(dry_run=True)["results"]}
    assert by["kiro-cli"]["ok"] is True and by["kiro-cli"]["warnings"] == ["cannot preview: RuntimeError: no"]
    assert by["claude-code"]["warnings"] == ["claude-code preview warning"]


def test_dry_run_cli_prints_the_preview(fakes, capsys):
    assert autobind.cmd_sync(argparse.Namespace(dry_run=True, json=False)) == 0
    out = capsys.readouterr().out
    assert "would change 1 file(s)" in out and "/fake/claude-code.json" in out
    assert "claude-code preview warning" in out and "/fake/claude-code.link" in out


def test_one_failing_adapter_does_not_block_the_rest(fakes):
    fakes["kiro-cli"].fail = True
    out = autobind.sync()
    by = {r["name"]: r for r in out["results"]}
    assert by["kiro-cli"]["ok"] is False and "boom" in by["kiro-cli"]["error"]
    assert by["claude-code"]["ok"] is True


def test_uninstall_is_an_optout_that_sync_honors(fakes):
    autobind.sync()
    fakes["claude-code"].uninstall(adapters_opts())
    assert "claude-code" in registry.harness_optouts(registry.load())
    acts = _actions(autobind.plan())
    assert acts["claude-code"] == "none"
    autobind.sync()
    assert [c[0] for c in fakes["claude-code"].calls] == ["install", "uninstall"]
    # an explicit install is consent again
    fakes["claude-code"].install(adapters_opts())
    assert "claude-code" not in registry.harness_optouts(registry.load())


def test_ignore_and_unignore(fakes):
    registry.set_harness_optout("kiro-cli", True)
    assert _actions(autobind.plan())["kiro-cli"] == "none"
    autobind.cmd_ignore(argparse.Namespace(name="kiro-cli", ignore=False))
    assert _actions(autobind.plan())["kiro-cli"] == "install"


def test_forget_without_optout(fakes):
    registry.record_harness("kiro-cli", {})
    registry.forget_harness("kiro-cli", optout=False)
    assert registry.harness_optouts(registry.load()) == []


def test_tick_is_rate_limited_and_respects_off(fakes, monkeypatch):
    assert "results" in autobind.tick()
    assert autobind.tick().get("skipped") == "recent"
    assert "results" in autobind.tick(force=True)
    stale = autobind.last_sync()
    stale["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - autobind.INTERVAL_S - 5))
    fsutil.atomic_write_json(autobind.state_file(), stale, own=True)
    assert "results" in autobind.tick()
    autobind.set_auto(False)
    assert autobind.tick() == {"skipped": "auto-bind is off"}


def test_tick_never_raises(fakes, monkeypatch):
    monkeypatch.setattr(autobind, "sync", lambda **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert "error" in autobind.tick(force=True)


def test_doctor_rows_flag_unbound_and_failures(fakes):
    rows = autobind.doctor_rows()
    names = {r["name"]: r for r in rows}
    assert names["auto-bind"]["status"] == "ok"
    assert names["kiro-cli binding"]["remedy"] == "neptune-memory harness sync"
    fakes["kiro-cli"].fail = True
    autobind.sync()
    names = {r["name"]: r for r in autobind.doctor_rows()}
    assert names["kiro-cli auto-bind"]["status"] == "warn"


def test_cmd_sync_json(fakes, capsys):
    rc = autobind.cmd_sync(argparse.Namespace(dry_run=False, json=True))
    doc = json.loads(capsys.readouterr().out)
    assert rc == 0 and doc["schema"] == 1
    assert [r["name"] for r in doc["sync"]["results"]] == ["kiro-cli", "claude-code"]


@pytest.mark.parametrize("as_json", [False, True])
def test_cmd_sync_reports_a_planning_error_and_exits_1(fakes, capsys, monkeypatch, as_json):
    # A failure inside plan comes back as summary["error"] with no results:
    # it must surface and exit 1, never read as "nothing to bind".
    def broken(*a, **k):
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr(autobind, "plan", broken)
    rc = autobind.cmd_sync(argparse.Namespace(dry_run=False, json=as_json))
    cap = capsys.readouterr()
    assert rc == 1
    if as_json:
        assert "registry unreadable" in json.loads(cap.out)["sync"]["error"]
    else:
        assert "registry unreadable" in cap.out + cap.err
        assert "nothing to bind" not in cap.out


def test_setup_harness_step_binds_everything_found(fakes, capsys):
    from neptune_memory.control import setup_cmd

    args = _setup_args(yes=True)
    done = setup_cmd.step_harnesses(args, "loc")
    assert done == ["kiro-cli", "claude-code"]
    assert fakes["tmux"].calls == []
    assert "auto-bind is on" in capsys.readouterr().out


def test_setup_explicit_harness_opts_out_the_others(fakes):
    from neptune_memory.control import setup_cmd

    done = setup_cmd.step_harnesses(_setup_args(yes=True, harness=["kiro-cli"]), "loc")
    assert done == ["kiro-cli"]
    assert registry.harness_optouts(registry.load()) == ["claude-code"]


def test_setup_skip_and_no_auto_bind(fakes):
    from neptune_memory.control import setup_cmd

    done = setup_cmd.step_harnesses(_setup_args(yes=True, skip_harness=["claude-code"], no_auto_bind=True), "loc")
    assert done == ["kiro-cli"]
    assert autobind.enabled() is False


def test_setup_all_harnesses_adds_tmux_but_never_self_managed(fakes):
    from neptune_memory.control import setup_cmd

    done = setup_cmd.step_harnesses(_setup_args(yes=True, all_harnesses=True), "loc")
    assert done == ["kiro-cli", "claude-code", "tmux"]
    assert fakes["kirocrew"].calls == []


def test_harness_subcommands_attach_to_the_harness_parser(fakes):
    import argparse as ap

    from neptune_memory.control import cli

    root = ap.ArgumentParser()
    sub = root.add_subparsers(dest="command")
    h = sub.add_parser("harness")
    h.add_subparsers(dest="harness_cmd")
    autobind.attach(sub)
    autobind.attach(sub)  # idempotent
    args = root.parse_args(["harness", "auto", "off"])
    assert args.func is autobind.cmd_auto and args.state == "off"
    assert root.parse_args(["harness", "ignore", "tmux"]).ignore is True
    assert cli.build_parser() is not None


def adapters_opts():
    from neptune_memory.control.adapters.base import make_opts

    return make_opts(yes=True)


def _setup_args(**over):
    base = dict(no_harness=False, no_auto_bind=False, skip_harness=None, harness=None,
                all_harnesses=False, harness_graph="", yes=False)
    base.update(over)
    return argparse.Namespace(**base)


def test_make_opts_unknown_fields_read_none():
    opts = adapters_opts()
    assert opts.yes is True and opts.auto is False and opts.only == []
    assert opts.some_future_field is None


# ------------------------------------------------- daemon / status / doctor wiring


def test_daemon_job_binds_and_reports(fakes):
    from neptune_memory.control import daemon

    assert daemon.job_autobind() == "install kiro-cli; install claude-code"
    assert daemon.job_autobind() == "refresh kiro-cli; refresh claude-code"
    assert ("autobind", autobind.INTERVAL_S) in daemon.JOBS


def test_daemon_job_respects_off(fakes, monkeypatch):
    from neptune_memory.control import daemon

    monkeypatch.setenv(autobind.ENV_OFF, "1")
    assert daemon.job_autobind() == "skipped: auto-bind is off"
    assert fakes["kiro-cli"].calls == []


def test_unit_path_keeps_install_time_dirs_and_drops_temp(cc_env, monkeypatch):
    from neptune_memory.control import daemon

    monkeypatch.setattr(daemon.os.path, "isdir", lambda p: True)
    # Dir ownership is a host property (a sandbox can map /usr/bin to uid
    # 65534); this test is about PATH shaping.
    monkeypatch.setattr(daemon, "path_dir_is_safe", lambda d: True)
    monkeypatch.setattr(daemon, "default_dir_is_safe", lambda d: True)
    crew_bin = f"{cc_env.home}/.kiro/crew/scratch/bin"
    env = {"PATH": ":".join(["/fake/nvm/bin", "relative/bin", "/tmp/x/bin", "/fake/nvm/bin/",
                             "/private/var/folders/q/T/y", crew_bin, "/fake/q\"uote"]),
           "TMPDIR": "/private/var/folders/q/T/"}
    got = daemon.sane_path(env).split(":")
    assert got[0] == "/fake/nvm/bin" and got.count("/fake/nvm/bin") == 1
    for dropped in ("relative/bin", "/tmp/x/bin", "/private/var/folders/q/T/y", crew_bin, "/fake/q\"uote"):
        assert dropped not in got
    assert "/usr/bin" in got and f"{cc_env.home}/.local/bin" in got
    monkeypatch.setenv("PATH", "/fake/nvm/bin:/usr/bin")
    assert "/fake/nvm/bin" in daemon.render_plist() and "/fake/nvm/bin" in daemon.render_systemd()


def test_status_reports_auto_bind(fakes):
    from neptune_memory.control import status

    autobind.sync()
    ab = status.collect_status(cwd=str(Path.cwd()))["auto_bind"]
    assert ab["enabled"] is True and ab["last_sync"]
    assert [(r["name"], r["ok"]) for r in ab["results"]] == [("kiro-cli", True), ("claude-code", True)]


def test_doctor_fix_runs_sync(fakes):
    from neptune_memory.control import doctor

    fixes = doctor.plan_fixes(autobind.doctor_rows())
    assert [f["id"] for f in fixes if f["id"] == "autobind"] == ["autobind"]
    res = doctor.apply_fix({"id": "autobind"})
    assert res["ok"] is True and fakes["kiro-cli"].calls[0][0] == "install"


@pytest.mark.parametrize("exc", [OSError("disk gone"), ValueError("bad json")])
def test_sync_never_raises_from_its_preamble(fakes, monkeypatch, exc):
    # _load only absorbs RegistryError; anything else from the preamble must
    # come back as summary["error"], never propagate.
    def boom():
        raise exc

    monkeypatch.setattr(autobind, "_load", boom)
    out = autobind.sync()
    assert out["results"] == [] and str(exc) in out["error"]
    assert autobind.cmd_sync(argparse.Namespace(dry_run=False, json=True)) == 1


# One opt-out rule for NO_AUTO_BIND and NO_AUTO_UPDATE.
_OPTOUT_TABLE = [("", False), ("0", False), ("false", False), ("FALSE", False), (" no ", False),
                 ("off", False), ("Off", False), ("1", True), ("true", True), ("TRUE", True),
                 ("yes", True), (" on ", True), ("2", True), ("disable", True)]


@pytest.mark.parametrize("value,off", _OPTOUT_TABLE)
def test_auto_bind_opt_out_value_table(fakes, monkeypatch, value, off):
    monkeypatch.setenv(autobind.ENV_OFF, value)
    assert autobind.env_disabled() is off
    assert autobind.enabled() is (not off)


def test_auto_bind_opt_out_unset_is_on(fakes, monkeypatch):
    monkeypatch.delenv(autobind.ENV_OFF, raising=False)
    assert autobind.env_disabled() is False and autobind.enabled() is True


@pytest.mark.parametrize("tty,as_json,attended", [(True, False, True), (False, False, False), (True, True, False)])
def test_cmd_sync_at_a_terminal_is_attended_like_harness_install(fakes, monkeypatch, capsys, tty, as_json, attended):
    """Cmd_sync called sync without the terminal signal, so a
    person running `harness sync` at a terminal was treated as unattended and a
    symlinked config was skipped. At a terminal (and not --json) the options
    are now harness install's: attended, and asked (yes=False), so the
    symlinked config is offered and only an explicit yes records it. Without
    a terminal, or with --json, they are the unattended ones as before."""
    from neptune_memory.control import output
    from neptune_memory.control.adapters import kiro_cli

    monkeypatch.setattr(output, "attended", lambda: tty)
    seen = []
    for name in ("kiro-cli", "claude-code"):
        real = fakes[name].install

        def install(opts, _real=real):
            seen.append(opts)
            return _real(opts)

        monkeypatch.setattr(fakes[name], "install", install)
    autobind.cmd_sync(argparse.Namespace(dry_run=False, json=as_json))
    capsys.readouterr()
    assert len(seen) == 2
    for opts in seen:
        assert opts.auto is True  # sync semantics (hand removals honored) are unchanged
        assert bool(opts.attended) is attended and bool(opts.consented) is attended
        assert opts.yes is (not attended)  # at a terminal the person is asked
        # The write guard's view: a symlinked config is offered, not skipped as unattended.
        assert kiro_cli._guard_auto(opts) is (not attended)


def test_daemon_sync_stays_unattended(fakes, monkeypatch):
    """The daemon's tick never takes the terminal signal."""
    from neptune_memory.control import output

    monkeypatch.setattr(output, "attended", lambda: True)
    autobind.tick(force=True)
    assert fakes["kiro-cli"].calls == [("install", True, True)]


@pytest.mark.parametrize("how", ["env", "setting"])
def test_r28_doctor_fix_and_scripted_sync_respect_auto_bind_off(fakes, monkeypatch, how):
    """With auto-bind off (NEPTUNE_MEMORY_NO_AUTO_BIND=1,
    which the CHANGELOG tells fleet hosts to set, or `harness auto off`),
    doctor still emitted fix="autobind" rows and `doctor --fix` then called
    sync, which binds regardless: hooks and MCP entries written into every
    agent. Off now means no doctor fix and no unattended sync; a person at a
    terminal running `harness sync` still can."""
    from neptune_memory.control import doctor

    if how == "env":
        monkeypatch.setenv(autobind.ENV_OFF, "1")
    else:
        autobind.set_auto(False)
    rows = autobind.doctor_rows()
    assert not [r for r in rows if r.get("fix") == "autobind"], rows
    assert not [f for f in doctor.plan_fixes(rows) if f["id"] == "autobind"]
    res = doctor.apply_fix({"id": "autobind"})  # even if asked for directly
    assert res["ok"] is False and "auto-bind is off" in res["detail"]
    assert not any(a.calls for a in fakes.values())
    assert "auto-bind is off" in autobind.sync()["skipped"]
    assert not any(a.calls for a in fakes.values())
    autobind.sync(attended=True)  # an explicit `harness sync` at a terminal
    assert fakes["kiro-cli"].calls and fakes["kiro-cli"].calls[0][0] == "install"


def test_checkout_gate_fails_closed_on_an_unexpected_error(cc_env, monkeypatch):
    """Autobind._checkout_ok answered (True, "") when the
    acceptance check itself raised, so a broken check let automation bind an
    unaccepted checkout. It now refuses and says why."""
    from neptune_memory.control import autobind, checkout

    def boom(*a, **kw):
        raise RuntimeError("git exploded")

    monkeypatch.setattr(checkout, "checkout_accepted", boom)
    ok, reason = autobind._checkout_ok()
    assert ok is False
    assert "could not check" in reason and "RuntimeError" in reason


def test_a_broken_acceptance_check_is_named_in_doctor_and_sync_binds_nothing(fakes, monkeypatch):
    """With the check raising, doctor's rows said "never accepted" and sent the person to setup,
    which cannot fix a broken check; and only the helper was tested, not that
    sync() itself binds nothing."""
    from neptune_memory.control import checkout

    def boom(*a, **kw):
        raise RuntimeError("git exploded")

    monkeypatch.setattr(checkout, "checkout_accepted", boom)
    rows = autobind.doctor_rows()
    text = " ".join(f"{r['detail']} {r['remedy']}" for r in rows)
    assert "never accepted" not in text and "acceptance check failed" in text, rows
    assert "harness sync" in text and "RuntimeError" in text
    summary = autobind.sync()
    assert not any(f.calls for f in fakes.values())
    assert "could not check" in str(summary["skipped"]), summary
