# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for ``neptune-memory daemon`` (neptune_memory/control/daemon.py).

Every unit operation runs render-only (``NEPTUNE_MEMORY_NO_LAUNCHD=1`` /
``NEPTUNE_MEMORY_NO_SYSTEMD=1`` from ``cc_env``) against a temp HOME: no real
LaunchAgent or systemd unit is ever written or loaded. The background-process
test spawns the real launcher with every state path redirected and kills it in
teardown.

Run: ``.venv/bin/python -m pytest -q test/test_control_daemon.py``
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import plistlib
import shutil
import signal
import stat
import subprocess
import sys
import time
import types

import pytest

from _control_env import LAUNCHER, cc_env  # noqa: F401  (pytest fixture)
from neptune_memory.control import daemon, registry

NS = argparse.Namespace(yes=True, json=False)


def _no_subprocess(monkeypatch):
    def boom(*a, **k):
        raise AssertionError(f"launchctl/systemctl must not run under NO_LAUNCHD/NO_SYSTEMD: {a}")

    monkeypatch.setattr(daemon, "_run", boom)
    monkeypatch.setattr(subprocess, "run", boom)


# --------------------------------------------------------------- rendering


def test_plist_rendering(cc_env):
    doc = plistlib.loads(daemon.render_plist("/opt/nm/bin/neptune-memory").encode())
    assert doc["Label"] == "com.amazon.neptune-memory.control"
    assert doc["ProgramArguments"] == ["/opt/nm/bin/neptune-memory", "daemon", "run", "--managed"]
    assert doc["RunAtLoad"] is True
    assert doc["KeepAlive"] == {"SuccessfulExit": False}
    assert doc["ThrottleInterval"] == 30 and doc["ProcessType"] == "Background"
    env = doc["EnvironmentVariables"]
    assert env["NM_DAEMON_MANAGED"] == "1"
    assert f"{cc_env.home}/.local/bin" in env["PATH"] and "/opt/homebrew/bin" in env["PATH"]
    assert env["NEPTUNE_MEMORY_CONTROL_DIR"] == str(cc_env.control_dir)
    log = str(cc_env.home / "Library" / "Logs" / "neptune-memory" / "control.log")
    assert doc["StandardOutPath"] == log and doc["StandardErrorPath"] == log


def test_plist_omits_default_control_dir(cc_env, monkeypatch):
    monkeypatch.delenv("NEPTUNE_MEMORY_CONTROL_DIR")
    doc = plistlib.loads(daemon.render_plist("/x/neptune-memory").encode())
    assert "NEPTUNE_MEMORY_CONTROL_DIR" not in doc["EnvironmentVariables"]


def test_systemd_rendering(cc_env):
    text = daemon.render_systemd("/opt/nm/bin/neptune-memory")
    assert 'ExecStart="/opt/nm/bin/neptune-memory" daemon run --managed' in text
    assert "Restart=on-failure" in text and "RestartSec=30" in text
    assert 'Environment="NM_DAEMON_MANAGED=1"' in text
    assert f'Environment="NEPTUNE_MEMORY_CONTROL_DIR={cc_env.control_dir}"' in text
    assert "WantedBy=default.target" in text
    # WantedBy already orders default.target after the unit: After= on it
    # would be an ordering cycle systemd breaks by dropping a job.
    assert "After=default.target" not in text


def test_systemd_refuses_injection(cc_env):
    with pytest.raises(ValueError):
        daemon.render_systemd("/x\nExecStartPre=/bin/evil")


def test_systemd_escapes_specifiers_and_dollars(cc_env, monkeypatch):
    """systemd expands %-specifiers in every value and $ in ExecStart=; a literal
    one must be doubled or the unit runs another path/value."""
    monkeypatch.setenv("NEPTUNE_MEMORY_HOME", "/opt/50%h/$USER/nmhome")
    text = daemon.render_systemd("/opt/50%n/$HOME/bin/neptune-memory")
    assert 'ExecStart="/opt/50%%n/$$HOME/bin/neptune-memory" daemon run --managed' in text
    # Environment= expands specifiers but not $: only % is doubled there.
    assert 'Environment="NEPTUNE_MEMORY_HOME=/opt/50%%h/$USER/nmhome"' in text


def test_systemd_escaped_env_round_trips(cc_env, monkeypatch):
    monkeypatch.setattr(daemon, "_platform", lambda: "linux")
    monkeypatch.setenv("NEPTUNE_MEMORY_HOME", "/opt/50%h/$USER/nmhome")
    _no_subprocess(monkeypatch)
    assert daemon.install(NS) == 0
    assert daemon.installed_unit_env()["NEPTUNE_MEMORY_HOME"] == "/opt/50%h/$USER/nmhome"
    assert daemon.unit_env_drift() == []


# ------------------------------------------------------- install / uninstall


def test_install_render_only_never_calls_launchctl(cc_env, monkeypatch):
    monkeypatch.setattr(daemon, "_platform", lambda: "darwin")
    _no_subprocess(monkeypatch)
    assert daemon.install(NS) == 0
    p = cc_env.home / "Library" / "LaunchAgents" / "com.amazon.neptune-memory.control.plist"
    assert p.is_file() and stat.S_IMODE(p.stat().st_mode) == 0o600
    assert plistlib.loads(p.read_bytes())["ProgramArguments"][1:] == ["daemon", "run", "--managed"]
    assert daemon.install(NS) == 0  # idempotent
    assert daemon.uninstall(NS) == 0
    assert not p.exists()
    assert daemon.uninstall(NS) == 0  # nothing to remove is fine


def test_install_systemd_render_only(cc_env, monkeypatch):
    monkeypatch.setattr(daemon, "_platform", lambda: "linux")
    _no_subprocess(monkeypatch)
    assert daemon.install(NS) == 0
    p = cc_env.home / ".config" / "systemd" / "user" / "neptune-memory-control.service"
    assert p.is_file() and "daemon run --managed" in p.read_text()
    assert daemon.uninstall(NS) == 0 and not p.exists()


def test_install_cli_json(cc_env):
    r = cc_env.run_cli(["daemon", "install", "--json"])
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    assert doc["schema"] == 1 and doc["daemon"]["loaded"] is False
    assert "render-only" in doc["daemon"]["note"]
    assert cc_env.run_cli(["daemon", "uninstall"]).returncode == 0


def test_install_loads_with_bootstrap_when_live(cc_env, monkeypatch):
    """With launchd allowed, install swaps like bin/setup (bootout, then bootstrap)."""
    monkeypatch.setattr(daemon, "_platform", lambda: "darwin")
    monkeypatch.delenv("NEPTUNE_MEMORY_NO_LAUNCHD")
    calls = []

    def fake(argv, timeout=30):
        calls.append(argv)
        rc = 0 if argv[1] != "print" else 0  # already loaded
        return subprocess.CompletedProcess(argv, rc, "", "")

    monkeypatch.setattr(daemon, "_run", fake)
    assert daemon.install(NS) == 0
    verbs = [c[1] for c in calls]
    assert verbs == ["print", "bootout", "bootstrap"]
    assert calls[-1][2] == f"gui/{os.getuid()}"


# ------------------------------------------------------------ single instance


def _hold_lock():
    from neptune_memory.control import fsutil, paths

    fsutil.ensure_private_dir(paths.state_dir())
    fd = os.open(str(daemon.lock_path()), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def test_foreground_run_refuses_when_lock_held(cc_env, capsys):
    fd = _hold_lock()
    try:
        assert daemon.run(once=True, managed=False) == 1
        assert "another daemon is running" in capsys.readouterr().err
        assert daemon.lock_held() is True
    finally:
        os.close(fd)
    assert daemon.lock_held() is False


def test_managed_run_waits_for_lock(cc_env, monkeypatch):
    fd = _hold_lock()
    sleeps = []

    def fake_sleep(secs):
        if secs != daemon.LOCK_RETRY_S:
            # Not the lock wait: subprocess.run(timeout=...) in _git_head polls
            # with tiny sleeps when the child has not exited yet (this made the
            # test flaky), as in the sibling below.
            return
        sleeps.append(secs)
        if len(sleeps) == 1:
            os.close(fd)  # the other instance goes away during the wait

    monkeypatch.setattr(daemon.time, "sleep", fake_sleep)
    monkeypatch.setattr(daemon, "_import_services", lambda: None)
    monkeypatch.setattr(daemon, "_import_update", lambda: None)
    assert daemon.run(once=True, managed=True) == 0
    # daemon.time is the time module itself, so a child's wait() polling
    # (subprocess sleeps a millisecond or so between polls) lands here too:
    # only the lock wait is the daemon's own sleep.
    assert [s for s in sleeps if s >= 1] == [30], sleeps
    assert daemon.read_snapshot()["schema"] == 1


def test_managed_lock_wait_sleeps_after_a_reload(cc_env, monkeypatch):
    """A SIGHUP while waiting for the lock sets state.reload;
    the wait loop must still sleep LOCK_RETRY_S per attempt, not spin."""
    fd = _hold_lock()
    state = daemon._State()
    state.reload = True  # SIGHUP landed before/while waiting
    sleeps, tries = [], []
    real_try = daemon._try_lock

    def counting_try(lock_fd):
        tries.append(1)
        if len(tries) > 4:  # hard stop so a regression fails instead of hanging
            state.stop = True
        return real_try(lock_fd)

    def fake_sleep(secs):
        if secs != daemon.LOCK_RETRY_S:
            # Not the lock wait: e.g. Popen.wait(timeout=...) polls with tiny
            # sleeps while a job's subprocess runs (that made this test flaky).
            return
        sleeps.append(secs)
        if len(sleeps) == 3:
            os.close(fd)  # the other instance goes away during the wait

    monkeypatch.setattr(daemon, "_try_lock", counting_try)
    monkeypatch.setattr(daemon.time, "sleep", fake_sleep)
    monkeypatch.setattr(daemon, "_import_services", lambda: None)
    monkeypatch.setattr(daemon, "_import_update", lambda: None)
    assert daemon._run_locked(state, once=True, managed=True) == 0
    assert sleeps == [30, 30, 30]
    assert len(tries) == 4


# ----------------------------------------------------------------- jobs


class FakeServices(types.SimpleNamespace):
    pass


def _fake_services(legacy=None):
    calls = []
    svc = FakeServices(calls=calls, ensure_supervisor=lambda alias: calls.append(alias),
                       legacy_keepalives=lambda: legacy or {"supervisor": [], "telemetry": []})
    return svc


def _fake_update(policy="check", result="up-to-date"):
    seen = {"check": 0, "apply": 0}

    def check(root, **kw):
        seen["check"] += 1
        return {"result": result, "applicable": result == "available"}

    def apply(root, opts):
        seen["apply"] += 1
        return {"result": "up-to-date", "detail": ""}

    return types.SimpleNamespace(effective_policy=lambda data=None: policy, check=check, apply=apply,
                                 seen=seen)


def _graphs():
    registry.add_graph("alpha", {"graph_id": "g-alpha", "endpoint_url": "http://localhost:1"})
    registry.add_graph("beta", {"graph_id": "g-beta", "endpoint_url": "http://localhost:1"})
    registry.add_graph("gamma", {"graph_id": "g-gamma", "endpoint_url": "http://localhost:1"})
    registry.add_graph("nosup", {"graph_id": "g-nosup", "supervisor": False})


def test_run_once_executes_due_jobs(cc_env, monkeypatch):
    _graphs()
    svc, upd = _fake_services(), _fake_update()
    monkeypatch.setattr(daemon, "_import_services", lambda: svc)
    monkeypatch.setattr(daemon, "_import_update", lambda: upd)
    assert daemon.run(once=True) == 0
    assert svc.calls == ["alpha", "beta", "gamma"]
    assert upd.seen == {"check": 1, "apply": 0}
    snap = daemon.read_snapshot()
    assert set(snap["jobs"]) == {"supervisors", "autobind", "telemetry", "update-check"}
    assert snap["jobs"]["telemetry"]["last_result"] == "skipped: upload off"
    assert snap["jobs"]["update-check"]["last_result"] == "check: up-to-date"
    assert daemon.lock_held() is False and not daemon.pid_path().exists()


def test_stopped_by_user_is_honored(cc_env, monkeypatch):
    _graphs()
    registry.mutate(lambda d: d["services"].__setitem__("supervisors", {"beta": {"stopped_by_user": True}}))
    svc = _fake_services()
    monkeypatch.setattr(daemon, "_import_services", lambda: svc)
    monkeypatch.setattr(daemon, "_import_update", lambda: _fake_update(policy="off"))
    daemon.run(once=True)
    assert svc.calls == ["alpha", "gamma"]
    assert "beta(stopped)" in daemon.read_snapshot()["jobs"]["supervisors"]["last_result"]


def test_legacy_keepalive_graph_is_skipped(cc_env, monkeypatch, tmp_path):
    _graphs()
    plist = tmp_path / "com.amazon.neptune-memory.worker-supervisor.plist"
    plist.write_text("<key>NEPTUNE_GRAPH_ID</key><string>g-gamma</string>")
    svc = _fake_services({"supervisor": [str(plist)], "telemetry": []})
    monkeypatch.setattr(daemon, "_import_services", lambda: svc)
    monkeypatch.setattr(daemon, "_import_update", lambda: _fake_update(policy="off"))
    daemon.run(once=True)
    assert svc.calls == ["alpha", "beta"]


def test_legacy_graph_ids_from_services(cc_env, monkeypatch):
    _graphs()
    svc = _fake_services({"supervisor": ["/gone/plist-mentions-g-beta"], "supervisor_graph_ids": ["g-alpha"]})
    monkeypatch.setattr(daemon, "_import_services", lambda: svc)
    monkeypatch.setattr(daemon, "_import_update", lambda: _fake_update(policy="off"))
    daemon.run(once=True)
    assert svc.calls == ["gamma"]


def _setup_cron_line(tmp_path, checkout, graph_id: str) -> str:
    """The crontab bin/setup's ``_ensure_supervisor_cron`` installs: it runs
    ``bash <checkout>/bin/worker-install install``, which writes the line. Run
    that real script against a fake ``crontab`` so the line is byte-exact."""
    fake = tmp_path / "fakebin"
    fake.mkdir(exist_ok=True)
    tab = tmp_path / f"crontab-{len(list(tmp_path.glob('crontab-*')))}"
    (fake / "crontab").write_text('#!/bin/sh\nif [ "$1" = "-l" ]; then echo "no crontab for t" >&2; exit 1; fi\n'
                                  'cat > "$CRONTAB_FILE"\n')
    (fake / "crontab").chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{fake}:/usr/bin:/bin", "CRONTAB_FILE": str(tab),
           "XDG_RUNTIME_DIR": str(tmp_path / "rt"), "XDG_DATA_HOME": str(tmp_path / "data"),
           "NEPTUNE_MEMORY_NO_LAUNCHD": "1", "NEPTUNE_GRAPH_ID": graph_id, "AWS_PROFILE": "my profile"}
    (tmp_path / "rt").mkdir(exist_ok=True)
    r = subprocess.run(["bash", str(checkout / "bin" / "worker-install"), "install"], env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return tab.read_text()


@pytest.mark.parametrize("where", ["this checkout", "another checkout"])
def test_setup_supervisor_cron_line_is_legacy_owned(cc_env, monkeypatch, tmp_path, where):
    """The daemon must never start a supervisor for a
    graph bin/setup's cron already keeps alive, whichever checkout the cron
    runs from (paths with spaces are single-quoted by worker-install)."""
    from neptune_memory.control import services
    from _control_env import REPO, python_shim

    if where == "this checkout":
        checkout = REPO
    else:
        checkout = tmp_path / "other checkout"
        (checkout / "bin").mkdir(parents=True)
        shutil.copy2(REPO / "bin" / "worker-install", checkout / "bin" / "worker-install")
        python_shim(checkout / ".venv" / "bin" / "python")
    tab = _setup_cron_line(tmp_path, checkout, "g-gamma")
    assert f"'{checkout}/bin/worker-supervisor' --ensure-running # neptune-memory-supervisor" in tab, tab
    _graphs()
    monkeypatch.setattr(services, "read_crontab", lambda: tab)
    lk = services.legacy_keepalives()
    assert "g-gamma" in lk["supervisor_graph_ids"], lk
    assert "gamma" in daemon.legacy_owned_aliases(registry.load(), lk["supervisor"], lk["supervisor_graph_ids"])
    calls = []
    svc = types.SimpleNamespace(ensure_supervisor=calls.append, legacy_keepalives=services.legacy_keepalives)
    monkeypatch.setattr(daemon, "_import_services", lambda: svc)
    monkeypatch.setattr(daemon, "_import_update", lambda: _fake_update(policy="off"))
    daemon.run(once=True)
    assert "gamma" not in calls, calls
    assert "gamma(legacy)" in daemon.read_snapshot()["jobs"]["supervisors"]["last_result"]


def test_ensure_supervisor_not_ok_is_reported(cc_env, monkeypatch):
    registry.add_graph("alpha", {"graph_id": "g-alpha"})
    svc = types.SimpleNamespace(ensure_supervisor=lambda a: {"ok": False, "detail": "no venv"},
                                legacy_keepalives=lambda: {})
    monkeypatch.setattr(daemon, "_import_services", lambda: svc)
    monkeypatch.setattr(daemon, "_import_update", lambda: _fake_update(policy="off"))
    daemon.run(once=True)
    assert "failed alpha: no venv" in daemon.read_snapshot()["jobs"]["supervisors"]["last_result"]


def test_unattributable_legacy_keepalive_skips_all(cc_env, monkeypatch):
    _graphs()
    svc = _fake_services({"supervisor": ["crontab: worker-supervisor --ensure-running"]})
    monkeypatch.setattr(daemon, "_import_services", lambda: svc)
    monkeypatch.setattr(daemon, "_import_update", lambda: _fake_update(policy="off"))
    daemon.run(once=True)
    assert svc.calls == []


def test_missing_services_module_degrades(cc_env, monkeypatch):
    _graphs()
    monkeypatch.setattr(daemon, "_import_services", lambda: None)
    monkeypatch.setattr(daemon, "_import_update", lambda: _fake_update(policy="off"))
    assert daemon.run(once=True) == 0
    jobs = daemon.read_snapshot()["jobs"]
    assert jobs["supervisors"]["last_result"].startswith("skipped")
    assert jobs["update-check"]["last_result"] == "skipped: policy off"


def test_telemetry_skipped_with_legacy_keepalive(cc_env, monkeypatch):
    registry.mutate(lambda d: d["settings"].__setitem__("telemetry", {"upload": True}))
    svc = _fake_services({"supervisor": [], "telemetry": ["/x/telemetry.plist"]})
    monkeypatch.setattr(daemon, "_import_services", lambda: svc)
    monkeypatch.setattr(daemon, "_import_update", lambda: _fake_update(policy="off"))
    daemon.run(once=True)
    assert "legacy" in daemon.read_snapshot()["jobs"]["telemetry"]["last_result"]


def test_update_apply_needs_policy_and_consent(cc_env, monkeypatch):
    monkeypatch.setattr(daemon, "_import_services", lambda: None)
    upd = _fake_update(policy="apply", result="available")
    monkeypatch.setattr(daemon, "_import_update", lambda: upd)
    daemon.run(once=True)
    assert upd.seen == {"check": 1, "apply": 0}  # no consent recorded
    registry.mutate(lambda d: d["settings"].__setitem__("update", {"consent_at": "2026-10-18T00:00:00Z"}))
    daemon.run(once=True)
    assert upd.seen["apply"] == 1


def test_one_failing_job_does_not_stop_the_tick(cc_env, monkeypatch):
    _graphs()

    def boom(alias):
        raise RuntimeError("x")

    svc = types.SimpleNamespace(ensure_supervisor=boom, legacy_keepalives=lambda: {})
    monkeypatch.setattr(daemon, "_import_services", lambda: svc)
    monkeypatch.setattr(daemon, "_import_update", lambda: _fake_update(policy="off"))
    assert daemon.run(once=True) == 0
    assert "failed" in daemon.read_snapshot()["jobs"]["supervisors"]["last_result"]


def test_snapshot_is_private_and_versioned(cc_env, monkeypatch):
    monkeypatch.setattr(daemon, "_import_services", lambda: None)
    monkeypatch.setattr(daemon, "_import_update", lambda: None)
    daemon.run(once=True)
    p = daemon.snapshot_path()
    assert p == cc_env.state_dir / "neptune-memory" / "control" / "status.json"
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    snap = json.loads(p.read_text())
    assert snap["schema"] == 1 and snap["pid"] == os.getpid()
    assert {"started_at", "last_tick", "jobs"} <= set(snap)


def test_status_and_doctor_rows(cc_env, monkeypatch):
    monkeypatch.setattr(daemon, "_platform", lambda: "darwin")
    rows = daemon.doctor_rows()
    assert rows[0]["status"] == "skip" and rows[0]["remedy"] == "neptune-memory daemon install"
    daemon.install(NS)
    rows = daemon.doctor_rows()
    assert rows[0]["status"] == daemon.output.WARN and rows[0]["section"] == "services"
    st = daemon.status()
    assert st["installed"] is True and st["loaded"] is None and st["running"] is False


def test_signal_reload_ignores_unverified_pid(cc_env, monkeypatch):
    from neptune_memory.control import fsutil

    fsutil.atomic_write_json(daemon.pid_path(), {"pid": os.getpid()}, own=True)
    killed = []
    monkeypatch.setattr(os, "kill", lambda *a: killed.append(a))
    assert daemon.signal_reload() is False  # lock not held
    fd = _hold_lock()
    try:
        monkeypatch.setattr(daemon, "_ps_args", lambda pid: "python3 something-else")
        assert daemon.signal_reload() is False  # argv does not match
        monkeypatch.setattr(daemon, "_ps_args", lambda pid: "python3 -I nm-control daemon run")
        assert daemon.signal_reload() is True
    finally:
        os.close(fd)
    assert killed == [(os.getpid(), signal.SIGHUP)]


def test_ps_args_asks_ps_for_the_whole_command_line(cc_env, monkeypatch, tmp_path):
    """BSD ps cuts the args column to a default
    width without -ww, so a long `<checkout>/bin/neptune-memory daemon run
    --managed` lost its "daemon run" and live_holder returned 0 for a running
    daemon on macOS. update._ps_processes already asked for -ww."""
    monkeypatch.setattr(daemon, "_PROC", str(tmp_path / "no-proc"), raising=False)
    full = f"{tmp_path}/{'deep/' * 30}bin/python3 -I {tmp_path}/{'x' * 80}/bin/nm-control daemon run --managed"

    def fake_run(argv, timeout=None):
        assert argv[0] == "ps"
        line = full if "-ww" in argv else full[:80]  # BSD ps's cut, roughly
        return subprocess.CompletedProcess(argv, 0, f"{os.getuid()} {line}\n", "")

    monkeypatch.setattr(daemon, "_run", fake_run)
    assert "daemon run" in daemon._ps_args(os.getpid())


def test_live_holder_reads_the_command_line_from_proc(cc_env, monkeypatch, tmp_path):
    """Slim Linux images have no ps: the holder's command
    line comes from /proc/<pid>/cmdline, so a running daemon is found."""
    from neptune_memory.control import fsutil

    root = tmp_path / "proc"
    (root / str(os.getpid())).mkdir(parents=True)
    (root / str(os.getpid()) / "cmdline").write_bytes(b"/usr/bin/python3\0-I\0/app/bin/nm-control\0daemon\0run\0")
    monkeypatch.setattr(daemon, "_PROC", str(root), raising=False)
    assert daemon._ps_args(os.getpid()) == "/usr/bin/python3 -I /app/bin/nm-control daemon run"
    assert daemon._ps_args(os.getpid() + 1_000_000) == ""  # no such pid
    fsutil.atomic_write_json(daemon.pid_path(), {"pid": os.getpid()}, own=True)
    fd = _hold_lock()
    try:
        assert daemon.live_holder() == os.getpid()
    finally:
        os.close(fd)


# ------------------------------------------------------- real process + SIGTERM


@pytest.fixture
def spawned():
    procs = []
    yield procs
    for p in procs:
        if p.poll() is None:
            p.kill()
            p.wait()


def _wait_for(pred, secs=30.0):
    end = time.time() + secs
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.2)
    return False


def test_sigterm_exits_zero_and_releases_lock(cc_env, spawned):
    env = cc_env.env(NEPTUNE_MEMORY_NO_AUTO_UPDATE="1")
    proc = subprocess.Popen([str(LAUNCHER), "daemon", "run"], env=env, cwd=str(cc_env.home),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    spawned.append(proc)
    assert _wait_for(lambda: daemon.snapshot_path().exists() or proc.poll() is not None), "no snapshot"
    assert proc.poll() is None, proc.communicate()
    assert daemon.lock_held() is True
    assert daemon.live_holder() == proc.pid  # pidfile + ps verification
    # A second foreground instance refuses while the first holds the lock.
    second = cc_env.run_cli(["daemon", "run", "--once"], env_extra={"NEPTUNE_MEMORY_NO_AUTO_UPDATE": "1"})
    assert second.returncode == 1 and "another daemon is running" in second.stderr
    stop = cc_env.run_cli(["daemon", "stop"])
    assert stop.returncode == 0 and f"pid {proc.pid}" in stop.stdout
    out, err = proc.communicate(timeout=30)
    assert proc.returncode == 0, err
    assert daemon.lock_held() is False
    assert not daemon.pid_path().exists()


def test_sighup_reloads(cc_env, spawned):
    env = cc_env.env(NEPTUNE_MEMORY_NO_AUTO_UPDATE="1")
    proc = subprocess.Popen([str(LAUNCHER), "daemon", "run"], env=env, cwd=str(cc_env.home),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    spawned.append(proc)
    assert _wait_for(lambda: daemon.snapshot_path().exists())
    proc.send_signal(signal.SIGHUP)
    assert _wait_for(lambda: "reloaded control.json" in (daemon.log_path().read_text()
                                                        if daemon.log_path().exists() else ""))
    assert proc.poll() is None
    proc.send_signal(signal.SIGTERM)
    proc.communicate(timeout=30)
    assert proc.returncode == 0


def test_logs_command(cc_env):
    daemon._log("hello from test")
    r = cc_env.run_cli(["daemon", "logs", "-n", "5"])
    assert r.returncode == 0 and "hello from test" in r.stdout


def test_start_stop_cli_json(cc_env):
    """`daemon start/stop --json` emit one JSON document on
    stdout, on the error path (start with no unit) and the success path."""
    r = cc_env.run_cli(["daemon", "start", "--json"])
    assert r.returncode == 1
    doc = json.loads(r.stdout)
    assert doc["schema"] == 1 and doc["daemon"]["action"] == "start" and doc["daemon"]["ok"] is False
    assert "not installed" in doc["daemon"]["detail"] and "daemon install" in doc["daemon"]["remedy"]
    r = cc_env.run_cli(["daemon", "stop", "--json"])
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    assert doc["daemon"] == {"action": "stop", "ok": True, "detail": "daemon is not running", "remedy": ""}
    assert cc_env.run_cli(["daemon", "stop"]).stdout.strip() == "daemon is not running"


def test_status_cli_json(cc_env):
    r = cc_env.run_cli(["daemon", "status", "--json"])
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    assert doc["schema"] == 1 and doc["daemon"]["running"] is False
    _ = sys  # keep import for parity with sibling suites


# ------------------------------------------- daemon environment, PATH and signals


def test_unit_carries_optouts_and_location_overrides(cc_env, monkeypatch):
    """what the CLI honors at call time must reach the managed daemon."""
    monkeypatch.setenv("NEPTUNE_MEMORY_NO_AUTO_UPDATE", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/opt/cfg")
    monkeypatch.setenv("NEPTUNE_MEMORY_HOME", "/opt/nmhome")
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    env = plistlib.loads(daemon.render_plist("/opt/nm/bin/neptune-memory").encode())["EnvironmentVariables"]
    assert env["NEPTUNE_MEMORY_NO_AUTO_UPDATE"] == "1"
    assert env["NEPTUNE_MEMORY_NO_AUTO_BIND"] == "1"  # cc_env sets it
    assert env["CLAUDE_CONFIG_DIR"] == os.environ["CLAUDE_CONFIG_DIR"]
    assert env["XDG_STATE_HOME"] == os.environ["XDG_STATE_HOME"]
    assert env["KIROCREW_HOME"] == os.environ["KIROCREW_HOME"]
    assert env["XDG_CONFIG_HOME"] == "/opt/cfg"
    assert env["NEPTUNE_MEMORY_HOME"] == "/opt/nmhome"  # a supervisor pass-through key
    assert env["NEPTUNE_MEMORY_EPISODE_DIR"] == os.environ["NEPTUNE_MEMORY_EPISODE_DIR"]
    assert env["LANG"] == "en_US.UTF-8"
    text = daemon.render_systemd("/opt/nm/bin/neptune-memory")
    assert 'Environment="NEPTUNE_MEMORY_NO_AUTO_UPDATE=1"' in text
    assert f'Environment="CLAUDE_CONFIG_DIR={os.environ["CLAUDE_CONFIG_DIR"]}"' in text


def test_unit_skips_unsafe_or_relative_values(cc_env, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/cfg")
    monkeypatch.setenv("KIROCREW_HOME", '/opt/x"; rm -rf ~; "')
    monkeypatch.setenv("NEPTUNE_MEMORY_NO_AUTO_UPDATE", "")
    env = daemon.unit_env()
    assert "XDG_CONFIG_HOME" not in env and "KIROCREW_HOME" not in env
    assert "NEPTUNE_MEMORY_NO_AUTO_UPDATE" not in env
    daemon.render_systemd("/opt/nm/bin/neptune-memory")  # no ValueError: skipped, not written


@pytest.mark.parametrize("platform", ["darwin", "linux"])
@pytest.mark.parametrize("bad", ["relative/control", "/opt/x\"y"])
def test_install_refuses_an_invalid_control_dir(cc_env, monkeypatch, capsys, platform, bad):
    """The control dir is checked like every carried location
    override; an invalid one makes install refuse instead of writing it."""
    monkeypatch.setattr(daemon, "_platform", lambda: platform)
    _no_subprocess(monkeypatch)
    monkeypatch.setenv("NEPTUNE_MEMORY_CONTROL_DIR", bad)
    assert daemon.install(NS) == 1
    err = capsys.readouterr().err
    assert "cannot render the daemon unit" in err and "NEPTUNE_MEMORY_CONTROL_DIR" in err
    assert not daemon.unit_path().exists()
    assert "NEPTUNE_MEMORY_CONTROL_DIR" not in daemon.unit_env()  # drift checks skip it


def test_doctor_reports_unit_env_drift(cc_env, monkeypatch):
    """A unit written before the user exported an opt-out is flagged, and
    re-installing from this shell clears it."""
    monkeypatch.setattr(daemon, "_platform", lambda: "darwin")
    _no_subprocess(monkeypatch)
    assert daemon.install(NS) == 0
    assert daemon.unit_env_drift() == []
    monkeypatch.setenv("NEPTUNE_MEMORY_NO_AUTO_UPDATE", "1")
    monkeypatch.delenv("NEPTUNE_MEMORY_NO_AUTO_BIND")
    drift = {k: (here, unit) for k, here, unit in daemon.unit_env_drift()}
    assert drift == {"NEPTUNE_MEMORY_NO_AUTO_UPDATE": ("1", ""), "NEPTUNE_MEMORY_NO_AUTO_BIND": ("", "1")}
    rows = daemon.doctor_rows()
    row = next(r for r in rows if r["name"] == "daemon environment")
    assert row["status"] == "warn" and "daemon install" in row["remedy"]
    assert "NEPTUNE_MEMORY_NO_AUTO_UPDATE: here 1, unit (unset)" in row["detail"]
    assert daemon.install(NS) == 0
    assert daemon.unit_env_drift() == []
    assert not any(r["name"] == "daemon environment" for r in daemon.doctor_rows())


def test_systemd_unit_env_round_trips(cc_env, monkeypatch):
    monkeypatch.setattr(daemon, "_platform", lambda: "linux")
    _no_subprocess(monkeypatch)
    assert daemon.install(NS) == 0
    recorded = daemon.installed_unit_env()
    assert recorded == daemon.unit_env()
    assert daemon.unit_env_drift() == []


def test_systemd_uninstall_fails_and_keeps_unit_when_disable_fails(cc_env, monkeypatch, capsys):
    """A failed `systemctl --user disable --now` is reported,
    uninstall exits EX_FAIL, and the unit file stays for a re-run."""
    monkeypatch.setattr(daemon, "_platform", lambda: "linux")
    _no_subprocess(monkeypatch)
    assert daemon.install(NS) == 0
    path = daemon.unit_path()
    assert path.is_file()
    monkeypatch.delenv("NEPTUNE_MEMORY_NO_SYSTEMD")
    calls = []

    def fake(argv, timeout=30):
        calls.append(argv)
        rc = 1 if argv[2] == "disable" else 0
        return subprocess.CompletedProcess(argv, rc, "", "Unit is masked.")

    monkeypatch.setattr(daemon, "_run", fake)
    capsys.readouterr()
    assert daemon.uninstall(NS) == 1
    out = capsys.readouterr().out
    assert "systemctl disable failed: Unit is masked." in out and "kept" in out
    assert path.is_file()
    assert [c[2] for c in calls] == ["disable"]


def test_systemd_uninstall_without_a_unit_is_a_noop(cc_env, monkeypatch, capsys):
    """with no unit file, systemd 219 answers
    `disable --now` with "No such file or directory" (rc 1). Uninstall must not
    call it at all: nothing is installed, so it reports that and exits 0."""
    monkeypatch.setattr(daemon, "_platform", lambda: "linux")
    monkeypatch.delenv("NEPTUNE_MEMORY_NO_SYSTEMD", raising=False)
    assert not daemon.unit_path().exists()
    calls = []

    def fake(argv, timeout=30):
        calls.append(argv)
        rc = 1 if argv[2] == "disable" else 0
        return subprocess.CompletedProcess(argv, rc, "", "Failed to execute operation: No such file or directory")

    monkeypatch.setattr(daemon, "_run", fake)
    assert daemon.uninstall(NS) == 0
    out = capsys.readouterr().out
    assert "was not installed" in out and "kept" not in out
    assert not any(c[2] == "disable" for c in calls)


def test_launchd_uninstall_fails_and_keeps_plist_when_bootout_fails(cc_env, monkeypatch, capsys):
    """A failed `launchctl bootout` of a loaded job leaves the
    plist in place (no loaded job without a backing file) and exits EX_FAIL."""
    monkeypatch.setattr(daemon, "_platform", lambda: "darwin")
    _no_subprocess(monkeypatch)
    assert daemon.install(NS) == 0
    path = daemon.unit_path()
    assert path.is_file()
    monkeypatch.delenv("NEPTUNE_MEMORY_NO_LAUNCHD")
    calls = []

    def fake(argv, timeout=30):
        calls.append(argv[1])
        rc = 1 if argv[1] == "bootout" else 0  # `print` succeeds: the job is loaded
        return subprocess.CompletedProcess(argv, rc, "", "Operation not permitted")

    monkeypatch.setattr(daemon, "_run", fake)
    capsys.readouterr()
    assert daemon.uninstall(NS) == 1
    out = capsys.readouterr().out
    assert "launchctl bootout failed: Operation not permitted" in out and "kept" in out
    assert path.is_file()
    assert calls == ["print", "bootout"]


def test_stable_dir_drops_versioned_dirs(tmp_path):
    """a unit outlives upgrades, so versioned PATH dirs are made stable."""
    home = str(tmp_path / "home")
    hb = tmp_path / "hb"
    (hb / "opt" / "node@24" / "bin").mkdir(parents=True)
    assert daemon._stable_dir(f"{hb}/Cellar/node@24/24.20.0/bin") == f"{hb}/opt/node@24/bin"
    assert daemon._stable_dir(f"{hb}/Cellar/python@3.12/3.12.14/libexec/bin") == ""  # no opt link
    assert daemon._stable_dir(f"{home}/.local/bin") == f"{home}/.local/bin"
    assert daemon._stable_dir("/usr/local/bin") == "/usr/local/bin"


def _trust_path_dirs(monkeypatch):
    """PATH shaping is a pure string function; who owns /, /usr/bin and /bin
    is a host property (a sandbox can map them to uid 65534) and the
    ownership checks have their own tests. Stub both so these tests pin the
    shaping alone."""
    monkeypatch.setattr(daemon, "path_dir_is_safe", lambda d: True)
    monkeypatch.setattr(daemon, "default_dir_is_safe", lambda d: True)


def test_sane_path_never_keeps_a_cellar_dir(cc_env, monkeypatch):
    _trust_path_dirs(monkeypatch)
    env = {"PATH": "/opt/homebrew/Cellar/node@24/24.20.0/bin:/usr/bin"}
    parts = daemon.sane_path(env).split(":")
    assert not any("/Cellar/" in p for p in parts)
    assert "/usr/bin" in parts


def test_signal_raises_at_most_one_wake_per_sleep():
    """a handler disarms before raising, so a second signal (in the except
    clause, or after the sleep returned) only sets its flag."""
    state = daemon._State()
    on_term, on_hup = daemon._signal_handlers(state)
    on_term(signal.SIGTERM, None)  # not sleeping: flag only
    assert state.stop is True and state.in_sleep is False
    state.in_sleep = True
    with pytest.raises(daemon._Wake):
        on_hup(signal.SIGHUP, None)
    assert state.reload is True and state.in_sleep is False
    on_term(signal.SIGTERM, None)  # the would-be escaping second wake
    on_hup(signal.SIGHUP, None)


def _fake_update_with_recover(policy, rec):
    upd = _fake_update(policy=policy, result="up-to-date")
    upd.seen["recover"] = 0

    def recover(root):
        upd.seen["recover"] += 1
        if isinstance(rec, BaseException):
            raise rec
        return rec

    upd.recover = recover
    return upd


def test_interrupted_update_recovery_needs_policy_and_consent(cc_env, monkeypatch):
    """an apply killed mid-way is finished by the daemon only when the user
    consented to unattended applies; otherwise check reports it."""
    monkeypatch.setattr(daemon, "_import_services", lambda: None)
    rec = {"result": "completed", "detail": "verifies", "steps": ["verified"]}
    upd = _fake_update_with_recover("check", rec)
    monkeypatch.setattr(daemon, "_import_update", lambda: upd)
    daemon.run(once=True)
    assert upd.seen == {"check": 1, "apply": 0, "recover": 0}
    upd = _fake_update_with_recover("apply", rec)
    monkeypatch.setattr(daemon, "_import_update", lambda: upd)
    daemon.run(once=True)
    assert upd.seen["recover"] == 0  # policy apply, but no consent yet
    registry.mutate(lambda d: d["settings"].__setitem__("update", {"consent_at": "2026-10-18T00:00:00Z"}))
    daemon.run(once=True)
    assert upd.seen["recover"] == 1 and upd.seen["apply"] == 0
    jobs = daemon.read_snapshot()["jobs"]
    assert jobs["update-check"]["last_result"] == "recover: completed"


def test_recovery_failure_falls_through_to_check(cc_env, monkeypatch):
    monkeypatch.setattr(daemon, "_import_services", lambda: None)
    registry.mutate(lambda d: d["settings"].__setitem__("update", {"consent_at": "2026-10-18T00:00:00Z"}))
    for rec in (None, RuntimeError("another NeptuneMemory update is running")):
        upd = _fake_update_with_recover("apply", rec)
        monkeypatch.setattr(daemon, "_import_update", lambda: upd)
        daemon.run(once=True)
        assert upd.seen["recover"] == 1 and upd.seen["check"] == 1


def test_drift_ignores_locale_only_differences(cc_env, monkeypatch):
    """The KiroCrew gateway and a shell often differ only
    in LANG; that is not a reason to warn."""
    monkeypatch.setattr(daemon, "_platform", lambda: "darwin")
    _no_subprocess(monkeypatch)
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    assert daemon.install(NS) == 0
    monkeypatch.setenv("LANG", "he_IL.UTF-8")
    assert daemon.unit_env_drift() == []


@pytest.mark.parametrize("managed", [True, False])
def test_reexec_keeps_the_current_managed_state(cc_env, monkeypatch, managed):
    """An update re-exec of a foreground `daemon run` comes
    back foreground (no --managed, no NM_DAEMON_MANAGED), a managed one managed."""
    seen = {}

    def fake_execve(path, argv, env):
        seen.update(argv=argv, env=env)
        raise OSError(8, "stop here")

    monkeypatch.setattr(daemon.os, "execve", fake_execve)
    if managed:
        monkeypatch.setenv("NM_DAEMON_MANAGED", "1")
    else:
        monkeypatch.delenv("NM_DAEMON_MANAGED", raising=False)
    state = daemon._State()
    state.reexec = True
    assert daemon._run_locked(state, once=False, managed=managed) == 1
    assert seen["argv"][1:] == (["daemon", "run", "--managed"] if managed else ["daemon", "run"])
    assert (seen["env"].get("NM_DAEMON_MANAGED") == "1") is managed


def test_stop_via_manager_also_signals_a_foreground_lock_holder(cc_env, monkeypatch, capsys):
    """The manager command exiting 0 said "daemon stopped"
    while a foreground `daemon run` kept the lock; it is now signalled too."""
    monkeypatch.setattr(daemon, "unit_path", lambda: cc_env.control_dir.parent / "exists")
    (cc_env.control_dir.parent).mkdir(parents=True, exist_ok=True)
    (cc_env.control_dir.parent / "exists").write_text("unit")
    monkeypatch.setattr(daemon, "_units_live", lambda: True)
    monkeypatch.setattr(daemon, "_run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(daemon, "live_holder", lambda: 424242)
    monkeypatch.setattr(daemon, "_STOP_SETTLE_S", 0.0, raising=False)
    sent = []
    monkeypatch.setattr(daemon.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    rc = daemon.cmd_stop(argparse.Namespace(json=False))
    assert rc == 0
    assert sent == [(424242, signal.SIGTERM)]
    assert "424242" in capsys.readouterr().out


def test_stop_via_manager_does_not_signal_when_the_lock_is_released(cc_env, monkeypatch, capsys):
    monkeypatch.setattr(daemon, "unit_path", lambda: cc_env.control_dir.parent / "exists")
    (cc_env.control_dir.parent).mkdir(parents=True, exist_ok=True)
    (cc_env.control_dir.parent / "exists").write_text("unit")
    monkeypatch.setattr(daemon, "_units_live", lambda: True)
    monkeypatch.setattr(daemon, "_run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(daemon, "live_holder", lambda: 0)
    sent = []
    monkeypatch.setattr(daemon.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    assert daemon.cmd_stop(argparse.Namespace(json=False)) == 0
    assert sent == [] and "daemon stopped" in capsys.readouterr().out


def test_sane_path_drops_empty_components_instead_of_searching_root(cc_env, monkeypatch):
    _trust_path_dirs(monkeypatch)
    # "::" / a leading or trailing ":" is an empty component, not "/".
    parts = daemon.sane_path({"PATH": ":/usr/bin::/bin:"}).split(":")
    assert "/" not in parts and "" not in parts
    assert "/usr/bin" in parts


def test_sane_path_drops_literal_root_entry(cc_env, monkeypatch):
    _trust_path_dirs(monkeypatch)
    # A literal "/" (or "//") in the install-time PATH would make the daemon
    # search the filesystem root for kiro-cli / claude.
    parts = daemon.sane_path({"PATH": "/:/usr/bin://:/bin"}).split(":")
    assert "/" not in parts
    assert "/usr/bin" in parts and "/bin" in parts


def test_sane_path_normalises_root_spellings_and_dot_dot(cc_env, monkeypatch):
    # "/.", "/..", "/usr/bin/../.." are the root too, and "/x/../tmp/y" must
    # not slip past the /tmp/ skip prefix. The dirs are synthetic (isdir is
    # stubbed): the test HOME and tmp_path may themselves sit under /tmp/.
    _trust_path_dirs(monkeypatch)
    monkeypatch.setattr(daemon.os.path, "isdir", lambda p: True)
    raw = "/.:/..:/usr/bin/../..:/./usr/bin:/usr/bin/.:/var/../tmp/x/bin:/opt/nm-test/a/../b"
    parts = daemon.sane_path({"PATH": raw}).split(":")
    assert not [p for p in parts if os.path.normpath(p) == "/" or p.startswith("//")]
    assert "/tmp/x/bin" not in parts
    assert not any("/.." in p or p.endswith("/.") for p in parts)
    assert parts.count("/usr/bin") == 1
    assert "/opt/nm-test/b" in parts


def test_sane_path_skips_dirs_under_a_non_canonical_tmpdir(cc_env, monkeypatch):
    """Candidates are normalised but the skip
    prefixes were not, so a TMPDIR spelled with "//", "/./" or ".." no longer
    matched the dirs under it and a temp dir stayed in the unit's PATH."""
    _trust_path_dirs(monkeypatch)
    monkeypatch.setattr(daemon.os.path, "isdir", lambda p: True)
    for tmpdir in ("/opt/nm-scratch//", "/opt/./nm-scratch", "/opt/x/../nm-scratch"):
        parts = daemon.sane_path({"PATH": "/opt/nm-scratch/bin:/opt/nm-keep/bin",
                                  "TMPDIR": tmpdir}).split(":")
        assert "/opt/nm-scratch/bin" not in parts, tmpdir
        assert "/opt/nm-keep/bin" in parts, tmpdir



def test_daemon_git_head_is_hardened(cc_env, tmp_path, monkeypatch):
    """Daemon._git_head ran plain `git -C root rev-parse HEAD`
    on every tick, bypassing the control center's git hardening."""
    bindir, log = tmp_path / "fakebin", tmp_path / "git.log"
    bindir.mkdir()
    fake = bindir / "git"
    fake.write_text("#!/bin/sh\n{ printf 'ARGV'; printf ' [%s]' \"$@\"; "
                    "printf ' PROMPT=%s\\n' \"$GIT_TERMINAL_PROMPT\"; } >> " + str(log) + "\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.delenv("GIT_TERMINAL_PROMPT", raising=False)
    root = tmp_path / "checkout"
    root.mkdir()
    assert daemon._git_head(root) == ""
    lines = log.read_text().splitlines()
    assert len(lines) == 1
    from neptune_memory.control import checkout

    want = " ".join(f"[{a}]" for a in checkout.GIT_HARDENING)
    assert "[core.fsmonitor=] [-c] [core.hooksPath=/dev/null] [-c] [protocol.file.allow=never]" in want
    assert f"[-C] [{root}] {want} [rev-parse] [HEAD]" in lines[0], lines[0]
    assert lines[0].endswith("PROMPT=0"), lines[0]


# ------------------------------------------- flock errors


def _flock_raising(errnos):
    """A fcntl.flock stand-in raising OSError(errno) for each entry of
    *errnos* in turn on LOCK_NB acquire attempts, then the real flock."""
    import errno as _errno

    real = fcntl.flock
    queue = list(errnos)
    calls = []

    def fake(fd, op):
        if op & fcntl.LOCK_NB and queue:
            calls.append(op)
            code = queue.pop(0)
            raise OSError(code, os.strerror(code))
        return real(fd, op)

    fake.calls = calls
    fake.errno = _errno
    return fake


def _make_lock_file():
    from neptune_memory.control import fsutil, paths

    fsutil.ensure_private_dir(paths.state_dir())
    os.close(os.open(str(daemon.lock_path()), os.O_CREAT | os.O_RDWR, 0o600))


def test_r20_status_reports_unknown_lock_on_enolck(cc_env, monkeypatch, capsys):
    import errno

    _make_lock_file()
    monkeypatch.setattr(daemon.fcntl, "flock", _flock_raising([errno.ENOLCK] * 50))
    assert daemon.lock_held() is None
    assert daemon.live_holder() == 0
    st = daemon.status()
    assert st["running"] is None and "lock" in st["lock_error"]
    rc = daemon.cmd_status(argparse.Namespace(json=False))
    out = capsys.readouterr().out
    assert rc == 0 and "running:  unknown" in out


def test_r20_run_exits_nonzero_on_lock_error_instead_of_spinning(cc_env, monkeypatch, capsys):
    import errno

    sleeps = []
    deadline = time.monotonic() + 5

    def fake_sleep(secs):
        sleeps.append(secs)
        if time.monotonic() > deadline or len(sleeps) > 3:
            raise AssertionError("the lock wait loop spun on an ENOLCK lock")

    monkeypatch.setattr(daemon.fcntl, "flock", _flock_raising([errno.ENOLCK] * 50))
    monkeypatch.setattr(daemon.time, "sleep", fake_sleep)
    monkeypatch.setattr(daemon, "_import_services", lambda: None)
    monkeypatch.setattr(daemon, "_import_update", lambda: None)
    assert daemon.run(once=True, managed=True) == daemon.EX_FAIL
    assert "cannot lock" in capsys.readouterr().err
    assert sleeps == []
    assert not daemon.pid_path().exists()


def test_r20_try_lock_retries_eintr(cc_env, monkeypatch):
    import errno

    _make_lock_file()
    fake = _flock_raising([errno.EINTR, errno.EINTR])
    monkeypatch.setattr(daemon.fcntl, "flock", fake)
    fd = os.open(str(daemon.lock_path()), os.O_RDWR)
    try:
        assert daemon._try_lock(fd) is True
        assert len(fake.calls) == 2
    finally:
        os.close(fd)


def test_r20_try_lock_contention_errnos_are_not_acquired(cc_env, monkeypatch):
    import errno

    _make_lock_file()
    for code in (errno.EAGAIN, errno.EACCES):
        monkeypatch.setattr(daemon.fcntl, "flock", _flock_raising([code]))
        fd = os.open(str(daemon.lock_path()), os.O_RDWR)
        try:
            assert daemon._try_lock(fd) is False
        finally:
            os.close(fd)


def test_r20_stop_doctor_and_reload_survive_enolck(cc_env, monkeypatch, capsys):
    import errno

    _make_lock_file()
    monkeypatch.setattr(daemon.fcntl, "flock", _flock_raising([errno.ENOLCK] * 50))
    assert daemon.signal_reload() is False
    rc = daemon.cmd_stop(argparse.Namespace(json=False))
    assert rc == daemon.EX_FAIL and "cannot tell whether the daemon is running" in capsys.readouterr().err
    rows = daemon.doctor_rows()
    assert rows[0]["status"] == daemon.output.WARN and "unknown" in rows[0]["detail"]


def test_r21_an_unopenable_lock_is_unknown_not_stopped(cc_env, tmp_path):
    """_lock_probe turned an _open_lock failure (a symlink planted
    at the lock path, EACCES) into "not held", so status said the daemon was
    not running. It is now the unknown state, like a failing flock."""
    from neptune_memory.control import fsutil, paths

    fsutil.ensure_private_dir(paths.state_dir())
    os.symlink(str(tmp_path / "elsewhere"), str(daemon.lock_path()))
    assert daemon.lock_held() is None
    assert daemon.lock_error()
    st = daemon.status()
    assert st["running"] is None and st["lock_error"]


# ----------------------------------------------------------


@pytest.mark.parametrize("value", ["true", "yes", "on", "TRUE"])
def test_r23_render_only_opt_outs_follow_the_shared_truthy_rule(monkeypatch, value):
    """NEPTUNE_MEMORY_NO_LAUNCHD/NO_SYSTEMD matched only "1", so
    =true still ran launchctl/systemctl against the user's live units. They
    now follow paths.opted_out, like every other opt-out."""
    monkeypatch.setenv("NEPTUNE_MEMORY_NO_LAUNCHD", value)
    monkeypatch.setenv("NEPTUNE_MEMORY_NO_SYSTEMD", value)
    assert daemon._no_launchd() and daemon._no_systemd()
    monkeypatch.setenv("NEPTUNE_MEMORY_NO_LAUNCHD", "0")
    monkeypatch.setenv("NEPTUNE_MEMORY_NO_SYSTEMD", "false")
    assert not daemon._no_launchd() and not daemon._no_systemd()


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_r23_an_unwritable_unit_dir_is_a_failed_install_not_a_traceback(cc_env, monkeypatch, capsys, platform):
    """_write_unit ran outside install's guard, so an OSError
    (an unwritable config dir) escaped as a traceback."""
    monkeypatch.setattr(daemon, "_platform", lambda: platform)
    _no_subprocess(monkeypatch)

    def denied(path, text):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(daemon, "_write_unit", denied)
    assert daemon.install(NS) == daemon.EX_FAIL
    assert "cannot write the daemon unit" in capsys.readouterr().err


def test_r23_an_unwritable_launchd_log_dir_is_a_failed_install(cc_env, monkeypatch, capsys):
    """The log dir's mkdir sat inside the guard, which did not catch OSError."""
    monkeypatch.setattr(daemon, "_platform", lambda: "darwin")
    _no_subprocess(monkeypatch)
    blocker = cc_env.home / "not-a-dir"
    blocker.write_text("x")
    monkeypatch.setattr(daemon, "launchd_log_path", lambda: blocker / "logs" / "control.log")
    assert daemon.install(NS) == daemon.EX_FAIL
    assert "cannot render the daemon unit" in capsys.readouterr().err


@pytest.mark.parametrize("plat", ["linux", "darwin"])
def test_r25_a_failed_manager_stop_is_reported_not_a_false_success(cc_env, monkeypatch, capsys, plat):
    """With the unit installed and live, a failing `launchctl
    kill` / `systemctl stop` was ignored and, with no verifiable lock holder,
    `daemon stop` reported "daemon is not running" and exited 0. It now reports
    the manager's error and exits 1. A launchd job that is not loaded (exit
    113) still goes on to the no-manager path."""
    monkeypatch.setattr(daemon, "unit_path", lambda: cc_env.control_dir.parent / "exists")
    (cc_env.control_dir.parent).mkdir(parents=True, exist_ok=True)
    (cc_env.control_dir.parent / "exists").write_text("unit")
    monkeypatch.setattr(daemon, "_units_live", lambda: True)
    monkeypatch.setattr(daemon, "_platform", lambda: plat)

    def fake(cmd, *a, **k):
        if cmd[:2] == ["launchctl", "print"]:
            return subprocess.CompletedProcess(cmd, 0, "loaded", "")
        return subprocess.CompletedProcess(cmd, 5, "", "Access denied")

    monkeypatch.setattr(daemon, "_run", fake)
    monkeypatch.setattr(daemon, "live_holder", lambda: 0)
    rc = daemon.cmd_stop(argparse.Namespace(json=False))
    out = capsys.readouterr()
    assert rc == 1 and "not running" not in out.out
    assert "stop failed" in out.err and "Access denied" in out.err


def test_r25_stop_of_an_unloaded_launchd_job_is_not_a_failure(cc_env, monkeypatch, capsys):
    monkeypatch.setattr(daemon, "unit_path", lambda: cc_env.control_dir.parent / "exists")
    (cc_env.control_dir.parent).mkdir(parents=True, exist_ok=True)
    (cc_env.control_dir.parent / "exists").write_text("unit")
    monkeypatch.setattr(daemon, "_units_live", lambda: True)
    monkeypatch.setattr(daemon, "_platform", lambda: "darwin")
    monkeypatch.setattr(daemon, "_run", lambda cmd, *a, **k: subprocess.CompletedProcess(
        cmd, 113, "", "Could not find service"))
    monkeypatch.setattr(daemon, "live_holder", lambda: 0)
    assert daemon.cmd_stop(argparse.Namespace(json=False)) == 0
    assert "daemon is not running" in capsys.readouterr().out


# ---------- the daemon runs new code


def _update_job(monkeypatch, tmp_path, *, rec=None, applied="applied"):
    upd = types.SimpleNamespace(
        effective_policy=lambda data=None: "apply",
        recover=lambda root: rec,
        check=lambda root, **kw: {"result": "available", "applicable": True},
        apply=lambda root, opts: {"result": applied, "detail": ""})
    monkeypatch.setattr(daemon, "_import_update", lambda: upd)
    monkeypatch.setattr(daemon.paths, "checkout_root", lambda: tmp_path)
    return {"settings": {"update": {"consent_at": "2026-01-01T00:00:00Z"}}}


@pytest.mark.parametrize("rec,applied,reexec", [
    (None, "applied", True),
    (None, "deferred", False),
    ({"result": "completed", "detail": ""}, "applied", True),
    ({"result": "rolled-back", "detail": ""}, "applied", True),
    ({"result": "deferred", "detail": ""}, "applied", False),
    ({"result": "failed", "detail": ""}, "applied", False),
])
def test_update_job_sets_reexec_only_when_new_code_is_on_disk(cc_env, monkeypatch, tmp_path, rec, applied, reexec):
    """The "daemon runs the new code after an apply" guarantee rested on glue
    no test drove: job_update_check must set state.reexec after an applied
    update or a completed / rolled-back recovery, and only then."""
    data = _update_job(monkeypatch, tmp_path, rec=rec, applied=applied)
    state = daemon._State()
    daemon.job_update_check(data, state)
    assert state.reexec is reexec
