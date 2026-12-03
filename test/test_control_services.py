# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Control center: supervisor / index / telemetry / dispatch service wrappers.

Every test runs against a temp HOME (``_control_env.cc_env``). Live processes
are only throwaway helpers this file starts (``sleep``-style pythons, a flock
holder) and kills in teardown — never a real supervisor or daemon. The
crontab is never read: ``services.read_crontab`` is monkeypatched.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from _control_env import cc_env  # noqa: F401  (pytest fixture)

from neptune_memory.control import registry, services


@pytest.fixture(autouse=True)
def _no_crontab(monkeypatch):
    monkeypatch.setattr(services, "read_crontab", lambda: "")


@pytest.fixture
def procs():
    started = []
    yield started
    for p in started:
        if p.poll() is None:
            p.kill()
        p.wait(timeout=10)


def _spawn(procs, *extra_argv, code="import time; time.sleep(60)"):
    p = subprocess.Popen([sys.executable, "-c", code, *extra_argv])
    procs.append(p)
    return p


def _add_local(alias="loc", port=1):
    registry.add_graph(alias, {"graph_id": "local", "endpoint_url": f"http://localhost:{port}"})


def _meta(part: Path, pid: int, started: float | None = None):
    part.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started or time.time()))
    (part / "supervisor.meta").write_text(json.dumps({"pid": pid, "graph_id": "local", "started": ts}))


# ------------------------------------------------------------------ partition


@pytest.mark.parametrize("graph_id,endpoint", [
    ("g-abc123", ""),
    ("local", "http://localhost:32769"),
    ("local", "http://127.0.0.1"),
    ("g-x.y_z", ""),
])
def test_partition_matches_dispatch_root(cc_env, monkeypatch, graph_id, endpoint):
    from neptune_memory import dispatch

    monkeypatch.setenv("NEPTUNE_GRAPH_ID", graph_id)
    if endpoint:
        monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", endpoint)
    else:
        monkeypatch.delenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", raising=False)
    assert services.partition({"graph_id": graph_id, "endpoint_url": endpoint}) == dispatch._dispatch_root()
    assert str(services.partition({"graph_id": graph_id})).startswith(str(cc_env.home))



@pytest.mark.parametrize("entry", [
    {"graph_id": "local"},  # envbuild supplies the local sidecar endpoint
    {"graph_id": "local", "endpoint_url": "http://localhost:32769"},
    {"graph_id": "g-abc123", "aws_region": "us-east-1"},
    {"graph_id": "g-abc123", "endpoint_url": "http://127.0.0.1:9000"},
])
def test_partition_matches_the_supervisors_own_env(cc_env, monkeypatch, entry):
    """Partition names the directory dispatch._dispatch_root
    computes INSIDE the supervisor, i.e. from the env it is launched with
    (supervisor_env -> envbuild.build), not from the raw registry entry."""
    from neptune_memory import dispatch

    env = services.supervisor_env(entry)
    for var in ("NEPTUNE_GRAPH_ID", "NEPTUNE_ANALYTICS_ENDPOINT_URL"):
        if var in env:
            monkeypatch.setenv(var, env[var])
        else:
            monkeypatch.delenv(var, raising=False)
    assert services.partition(entry) == dispatch._dispatch_root()

@pytest.mark.parametrize("bad", ["a/b", "a\\b", "x..y"])
def test_partition_guard_matches_dispatch_root(cc_env, monkeypatch, bad):
    from neptune_memory import dispatch

    monkeypatch.setenv("NEPTUNE_GRAPH_ID", bad)
    monkeypatch.delenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", raising=False)
    with pytest.raises(RuntimeError):
        dispatch._dispatch_root()
    with pytest.raises(ValueError):
        services.partition({"graph_id": bad})


# --------------------------------------------------------- ensure / stop


def test_ensure_supervisor_argv_env_and_flag(cc_env, monkeypatch):
    _add_local()
    monkeypatch.setenv("SOME_SECRET_TOKEN", "do-not-leak")
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:9")  # leftover: must not win
    registry.mutate(lambda d: d["services"].setdefault("supervisors", {}).update(
        {"loc": {"stopped_by_user": True}}))
    calls = []

    class FakePopen:
        def __init__(self, argv, **kw):
            calls.append((argv, kw))

    monkeypatch.setattr(services.subprocess, "Popen", FakePopen)
    res = services.ensure_supervisor("loc")
    assert res["ok"], res
    (argv, kw), = calls
    assert argv[1].endswith("bin/worker-supervisor") and argv[2:] == ["--ensure-running"]
    for flag in ("--max-workers", "--worker-agent", "--worker-options"):
        assert not any(a.startswith(flag) for a in argv)
    assert kw["start_new_session"] is True
    env = kw["env"]
    assert env["NEPTUNE_GRAPH_ID"] == "local"
    assert env["NEPTUNE_ANALYTICS_ENDPOINT_URL"] == "http://localhost:1"
    assert "SOME_SECRET_TOKEN" not in env
    assert env["HOME"] == str(cc_env.home)
    assert (Path(res["partition"]) / "launch.log").exists()
    assert "stopped_by_user" not in cc_env.control_json()["services"]["supervisors"]["loc"]


def test_stop_sets_stopped_by_user_and_persists(cc_env):
    _add_local()
    res = services.stop_supervisor("loc")
    assert res["ok"] and not res["stopped"]
    assert cc_env.control_json()["services"]["supervisors"]["loc"]["stopped_by_user"] is True
    # A fresh read (new process view) still sees it.
    assert services.supervisor_status("loc")["stopped_by_user"] is True


def test_stop_refuses_non_supervisor_pid(cc_env, procs):
    _add_local()
    victim = _spawn(procs)
    part = services.partition({"graph_id": "local", "endpoint_url": "http://localhost:1"})
    _meta(part, victim.pid)
    res = services.stop_supervisor("loc", timeout_s=0.5)
    assert res.get("refused") and not res["stopped"]
    time.sleep(0.2)
    assert victim.poll() is None, "an innocent process was signalled"


def test_stop_refuses_recycled_supervisor_pid(cc_env, procs):
    _add_local()
    p = _spawn(procs, "worker-supervisor")
    part = services.partition({"graph_id": "local", "endpoint_url": "http://localhost:1"})
    _meta(part, p.pid, started=time.time() - 3600)  # metadata older than the process
    res = services.stop_supervisor("loc", timeout_s=0.5)
    assert res.get("refused"), res
    assert p.poll() is None


def test_stop_signals_verified_supervisor(cc_env, procs):
    _add_local()
    p = _spawn(procs, "worker-supervisor")
    time.sleep(0.3)
    part = services.partition({"graph_id": "local", "endpoint_url": "http://localhost:1"})
    _meta(part, p.pid)
    res = services.stop_supervisor("loc", timeout_s=5)
    assert res["stopped"] and res["exited"], res
    assert p.wait(timeout=5) is not None


_USR1_CHILD = ("import signal, sys, time\n"
               "signal.signal(signal.SIGUSR1, lambda *a: (print('usr1', flush=True), sys.exit(7)))\n"
               "print('ready', flush=True)\n"
               "time.sleep(60)\n")


def _meta_reexec(part: Path, pid: int, reexec):
    _meta(part, pid)
    doc = json.loads((part / "supervisor.meta").read_text())
    if reexec is not None:
        doc["reexec"] = reexec
    (part / "supervisor.meta").write_text(json.dumps(doc))


def test_reexec_signals_only_a_verified_supervisor_that_advertises_it(cc_env, procs):
    """update apply asks the supervisor to restart in place
    (SIGUSR1) instead of stopping it and assuming a keepalive. Only one whose
    metadata says ``reexec: 1`` gets it (an older one would die of the
    default action), after stop's recycled-pid checks; never marked stopped."""
    _add_local()
    p = subprocess.Popen([sys.executable, "-c", _USR1_CHILD, "worker-supervisor"],
                         stdout=subprocess.PIPE, text=True)
    procs.append(p)
    assert p.stdout.readline().strip() == "ready"
    part = services.partition({"graph_id": "local", "endpoint_url": "http://localhost:1"})
    for reexec in (None, 0, "1"):
        _meta_reexec(part, p.pid, reexec)
        res = services.reexec_supervisor("loc")
        assert res["unsupported"] and not res["signalled"], res
    _meta(part, p.pid, started=time.time() - 3600)   # recycled pid: metadata older than it
    doc = json.loads((part / "supervisor.meta").read_text())
    (part / "supervisor.meta").write_text(json.dumps({**doc, "reexec": 1}))
    res = services.reexec_supervisor("loc")
    assert res["refused"] and not res["signalled"], res
    assert p.poll() is None
    _meta_reexec(part, p.pid, 1)
    res = services.reexec_supervisor("loc")
    assert res["ok"] and res["signalled"], res
    assert p.wait(timeout=5) == 7 and p.stdout.readline().strip() == "usr1"
    assert "supervisors" not in (cc_env.control_json().get("services") or {})


def test_reexec_refuses_a_non_supervisor_pid(cc_env, procs):
    _add_local()
    victim = _spawn(procs)
    part = services.partition({"graph_id": "local", "endpoint_url": "http://localhost:1"})
    _meta_reexec(part, victim.pid, 1)
    res = services.reexec_supervisor("loc")
    assert res["refused"] and not res["signalled"]
    time.sleep(0.2)
    assert victim.poll() is None, "an innocent process was signalled"


def _fake_proc(root: Path, pid: int, *, state: str = "S", ticks: int = 0, btime: int = 1_700_000_000,
               cmdline: bytes = b"") -> None:
    (root / str(pid)).mkdir(parents=True, exist_ok=True)
    (root / "stat").write_text(f"cpu  1 2 3 4\nbtime {btime}\nprocesses 9\n")
    # comm may hold spaces and parentheses; 19 fields after the state, then starttime.
    rest = " ".join(["1"] * 18)
    (root / str(pid) / "stat").write_text(f"{pid} (we ird) (x) {state} {rest} {ticks} 0 0\n")
    (root / str(pid) / "cmdline").write_bytes(cmdline)


def test_linux_start_time_and_zombie_state_come_from_proc(monkeypatch, tmp_path):
    """Fargate CI (python:3.12-slim) has no ps: start time and the zombie check
    read /proc, so the recycled-pid refusal and stop's exit wait still work."""
    root, pid = tmp_path / "proc", os.getpid()
    hz = os.sysconf("SC_CLK_TCK")
    _fake_proc(root, pid, state="Z", ticks=12_345 * hz)
    monkeypatch.setattr(services, "_PROC", str(root), raising=False)
    assert services.process_start_epoch(pid) == pytest.approx(1_700_000_000 + 12_345)
    assert services._pid_alive(pid) is False  # a zombie is not alive
    _fake_proc(root, pid, state="S", ticks=12_345 * hz)
    assert services._pid_alive(pid) is True
    (root / str(pid) / "stat").write_text("garbage")
    assert services.process_start_epoch(pid) is None


def test_stop_refuses_a_recycled_pid_from_proc_start_time(cc_env, procs, monkeypatch, tmp_path):
    """The refusal end to end on a /proc layout: the pid's start time is an
    hour after the lock metadata, so the pid was recycled; never signalled."""
    _add_local()
    p = _spawn(procs, "worker-supervisor")
    root, hz = tmp_path / "proc", os.sysconf("SC_CLK_TCK")
    now = time.time()
    _fake_proc(root, p.pid, ticks=int(3600 * hz), btime=int(now - 1800),
               cmdline=b"python3\0-c\0...\0worker-supervisor\0")
    monkeypatch.setattr(services, "_PROC", str(root), raising=False)
    part = services.partition({"graph_id": "local", "endpoint_url": "http://localhost:1"})
    _meta(part, p.pid, started=now - 3600)
    res = services.stop_supervisor("loc", timeout_s=0.5)
    assert res.get("refused") and "recycled" in res["detail"], res
    assert p.poll() is None


def test_stop_refuses_when_the_start_time_is_unknown(cc_env, procs, monkeypatch, tmp_path):
    """The command line matches but
    the pid's start time cannot be read, so the recycled-pid check cannot run:
    refused, never signalled on the command line alone."""
    _add_local()
    p = _spawn(procs, "worker-supervisor")
    root = tmp_path / "proc"
    _fake_proc(root, p.pid, cmdline=b"python3\0-c\0...\0worker-supervisor\0")
    (root / str(p.pid) / "stat").write_text("unreadable")
    monkeypatch.setattr(services, "_PROC", str(root), raising=False)
    part = services.partition({"graph_id": "local", "endpoint_url": "http://localhost:1"})
    _meta(part, p.pid)
    res = services.stop_supervisor("loc", timeout_s=0.5)
    assert res.get("refused") and "start time unknown" in res["detail"], res
    time.sleep(0.2)
    assert p.poll() is None, "an unverified pid was signalled"



@pytest.mark.parametrize("started", [None, "not-a-time", 1700000000])
def test_stop_refuses_meta_without_a_parsable_started(cc_env, procs, started):
    """Every supervisor writes `started` to supervisor.meta, so
    metadata without a parsable one cannot rule out a recycled pid: refused,
    never signalled on the worker-supervisor command line alone."""
    _add_local()
    p = _spawn(procs, "worker-supervisor")
    time.sleep(0.3)
    part = services.partition({"graph_id": "local", "endpoint_url": "http://localhost:1"})
    part.mkdir(parents=True, exist_ok=True)
    meta = {"pid": p.pid, "graph_id": "local"}
    if started is not None:
        meta["started"] = started
    (part / "supervisor.meta").write_text(json.dumps(meta))
    res = services.stop_supervisor("loc", timeout_s=0.5)
    assert res.get("refused") and not res["stopped"], res
    assert "started" in res["detail"] and f"kill {p.pid}" in res["detail"], res
    time.sleep(0.2)
    assert p.poll() is None, "a pid was signalled without the recycled-pid check"

# ----------------------------------------------------------------- status


def test_status_running_via_held_flock_and_wedged(cc_env, procs):
    _add_local()
    part = services.partition({"graph_id": "local", "endpoint_url": "http://localhost:1"})
    part.mkdir(parents=True)
    lock = part / "supervisor.lock"
    lock.touch()
    holder = _spawn(procs, str(lock), code=(
        "import fcntl, os, sys, time\n"
        "fd = os.open(sys.argv[1], os.O_RDWR)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "print('held', flush=True)\n"
        "time.sleep(60)\n"))
    deadline = time.time() + 10
    while time.time() < deadline and not services._flock_held(lock):
        time.sleep(0.1)
    assert holder.poll() is None
    st = services.supervisor_status("loc")
    assert st["running"] and not st["wedged"]
    hb = part / "heartbeat"
    hb.touch()
    old = time.time() - 600
    os.utime(hb, (old, old))
    st = services.supervisor_status("loc")
    assert st["running"] and st["wedged"]
    assert set(st) >= {"running", "pid", "heartbeat_age_s", "wedged", "active_workers", "pending",
                       "partition", "foreign_binding", "launch_log_tail"}


def test_status_reports_foreign_binding(cc_env):
    _add_local()
    other = services.paths.dispatch_base() / "localhost_32769"
    other.mkdir(parents=True)
    (other / "supervisor.meta").write_text(json.dumps({"pid": 999999, "graph_id": "local",
                                                       "endpoint": "http://localhost:32769"}))
    (other / "heartbeat").touch()
    st = services.supervisor_status("loc")
    assert not st["running"]
    assert st["foreign_binding"]["partition"] == str(other)
    rows = [r for r in services.doctor_rows() if r["name"] == "supervisor loc"]
    assert rows[0]["status"] == "error" and "bound elsewhere" in rows[0]["detail"]


def test_foreign_supervisor_recycled_pid_not_reported(cc_env, procs):
    # With a stale heartbeat, a live worker-supervisor command
    # line at the recorded pid is only the ORIGINAL supervisor if it did not
    # start after the metadata was written (same guard as stop_supervisor).
    own = services.paths.dispatch_base() / "own"
    other = services.paths.dispatch_base() / "localhost_32769"
    p = _spawn(procs, "worker-supervisor")
    deadline = time.time() + 10
    while time.time() < deadline and "worker-supervisor" not in services.process_cmdline(p.pid):
        time.sleep(0.05)
    # Positive control: metadata stamped when this process started => live foreign.
    _meta(other, p.pid)
    assert services.foreign_supervisor(own).get("pid") == p.pid
    # Metadata written an hour before the process started => recycled pid.
    _meta(other, p.pid, started=time.time() - 3600)
    assert services.foreign_supervisor(own) == {}
    # No parsable `started` => cannot rule out recycling => not reported.
    (other / "supervisor.meta").write_text(json.dumps({"pid": p.pid, "graph_id": "local"}))
    assert services.foreign_supervisor(own) == {}


def test_recent_outcomes_ignores_partition_less_lines(cc_env, monkeypatch, tmp_path):
    # Supervisor.jsonl is shared; a line with no partition
    # cannot be attributed and must not count toward every graph's tally.
    log = tmp_path / "supervisor.jsonl"
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    lines = [{"ts": now, "event": "reap_crashed"},
             {"ts": now, "event": "reap_crashed", "partition": ""},
             {"ts": now, "event": "reap_crashed", "partition": "other"},
             {"ts": now, "event": "reap_crashed", "partition": "mine"},
             {"ts": now, "event": "launch", "partition": "mine"}]
    log.write_text("".join(json.dumps(e) + "\n" for e in lines))
    monkeypatch.setenv("NEPTUNE_MEMORY_SUPERVISOR_LOG", str(log))
    counts = services.recent_outcomes(tmp_path / "mine")
    assert counts["crashed"] == 1 and counts["launched"] == 1


def test_status_never_raises_on_bad_alias(cc_env):
    st = services.supervisor_status("nope")
    assert st["error"] and st["running"] is False


# -------------------------------------------------------------- keep-alives


def test_legacy_keepalives_detection_and_duplicates(cc_env, monkeypatch):
    import plistlib

    la = cc_env.home / "Library" / "LaunchAgents"
    la.mkdir(parents=True)
    with open(la / f"{services.SUPERVISOR_LABEL}.plist", "wb") as fh:
        plistlib.dump({"Label": services.SUPERVISOR_LABEL,
                       "EnvironmentVariables": {"NEPTUNE_GRAPH_ID": "g-plist"}}, fh)
    (la / f"{services.INDEX_LABEL}.plist").write_text("<plist/>")
    tab = ("MAILTO=''\n"
           "* * * * * NEPTUNE_GRAPH_ID='g-cron' '/x/python' '/x/worker-supervisor' --ensure-running "
           "# neptune-memory-supervisor\n"
           "*/5 * * * * PATH='/bin' python3 \"/x/telemetry-upload\" # neptune-memory-telemetry-upload\n"
           "# * * * * * old # neptune-memory-supervisor\n")
    monkeypatch.setattr(services, "read_crontab", lambda: tab)
    keep = services.legacy_keepalives()
    assert len(keep["supervisor"]) == 2  # plist + cron line (the commented line is ignored)
    assert keep["telemetry"] == [f"crontab:{services.TELEMETRY_CRON_MARKER}"]
    assert keep["episode_index"] == [str(la / f"{services.INDEX_LABEL}.plist")]
    assert sorted(keep["supervisor_graph_ids"]) == ["g-cron", "g-plist"]
    rows = {r["name"]: r for r in services.doctor_rows()}
    assert rows["supervisor keep-alive"]["status"] == "warn"
    assert "duplicate" in rows["supervisor keep-alive"]["detail"]


def test_read_crontab_is_the_only_crontab_path(cc_env, monkeypatch):
    seen = []
    monkeypatch.setattr(services, "read_crontab", lambda: seen.append(1) or "")
    services.legacy_keepalives()
    assert seen == [1]


# ------------------------------------------------------------ index / dispatch


@pytest.mark.skipif(sys.platform != "darwin", reason="launchd unit path is macOS-only")
def test_index_start_with_unit_is_render_only_under_no_launchd(cc_env):
    la = cc_env.home / "Library" / "LaunchAgents"
    la.mkdir(parents=True)
    (la / f"{services.INDEX_LABEL}.plist").write_text("<plist/>")
    res = services.index_start()
    assert res["ok"] and res["skipped"]
    assert res["commands"][0][:3] == ["launchctl", "kickstart", "-k"]
    res = services.index_stop()
    assert res["skipped"] and res["commands"][0][1] == "bootout"


def test_index_status_not_running(cc_env):
    st = services.index_status()
    assert st["running"] is False and st["socket"].startswith(str(cc_env.home))


def test_dispatch_report_decodes_like_dispatch_status(cc_env, procs):
    iri = "https://g.example/task/T-00000abc"
    enc = base64.urlsafe_b64encode(iri.encode()).decode().rstrip("=")
    part = services.paths.dispatch_base() / "local"
    for sub in ("pending", "active", "pids"):
        (part / sub).mkdir(parents=True)
    (part / "pending" / f"{enc}.g3").touch()
    (part / "active" / enc).touch()
    alive = _spawn(procs)
    (part / "pids" / f"{enc}.{alive.pid}").touch()
    (part / "pids" / f"{enc}.999999").touch()
    (part / "pending" / "not base64!").touch()
    rep = services.dispatch_report(part)
    pending = {p["file"]: p for p in rep["pending"]}
    assert "error" in pending["not base64!"]
    assert pending[f"{enc}.g3"] == {"file": f"{enc}.g3", "iri": iri, "gen": "g3"}
    assert rep["active"][0]["iri"] == iri and rep["active"][0]["gen"] == "g0"
    pids = {p["pid"]: p["alive"] for p in rep["pids"]}
    assert pids == {alive.pid: True, 999999: False}
    # parity with bin/dispatch-status's decoder
    import importlib.machinery
    import importlib.util

    loader = importlib.machinery.SourceFileLoader("_ds", str(cc_env.root / "bin" / "dispatch-status"))
    spec = importlib.util.spec_from_loader("_ds", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    assert mod.decode_task_iri(f"{enc}.g3") == services.decode_task_iri(f"{enc}.g3")


def test_dispatch_cli_json(cc_env):
    _add_local()
    (services.paths.dispatch_base() / "localhost_1" / "pending").mkdir(parents=True)
    r = cc_env.run_cli(["dispatch", "status", "--json"])
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    assert doc["schema"] == 1 and doc["partitions"][0]["name"] == "localhost_1"


def test_supervisor_cli_status_json(cc_env):
    _add_local()
    r = cc_env.run_cli(["supervisor", "status", "--json"])
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    assert doc["supervisors"][0]["alias"] == "loc" and doc["supervisors"][0]["running"] is False


def test_telemetry_lag(cc_env, monkeypatch, tmp_path):
    # The path guard's telemetry dir is shared by every suite in the session:
    # use a private one so other suites' events never count here.
    monkeypatch.setenv("NEPTUNE_MEMORY_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    base = services.telemetry_base() / "local"
    base.mkdir(parents=True, exist_ok=True)
    f = base / "events.jsonl"
    f.write_text("x" * 100)
    old = time.time() - 7200
    os.utime(f, (old, old))
    # Keyed exactly as bin/telemetry-upload keys it: str(path.resolve)
    # (tmp_path is already resolved, so str(f) hid this).
    (base.parent / "upload-cursors.json").write_text(json.dumps({str(f.resolve()): 40}))
    lag = services.telemetry_lag()
    assert lag["pending_bytes"] == 60 and lag["oldest_pending_age_s"] >= 7000, lag
    rows = {r["name"]: r for r in services.doctor_rows()}
    assert rows["telemetry upload"]["status"] == "warn"


def test_telemetry_lag_through_a_symlinked_root(cc_env, monkeypatch, tmp_path):
    """The telemetry root may be a symlink (another volume).
    The uploader keys cursors by the resolved file path; the lag must match
    them through the link (60 pending, not 100)."""
    real = tmp_path / "real-telemetry"
    (real / "local").mkdir(parents=True)
    link = tmp_path / "telemetry-link"
    link.symlink_to(real, target_is_directory=True)
    monkeypatch.setenv("NEPTUNE_MEMORY_TELEMETRY_DIR", str(link))
    f = link / "local" / "events.jsonl"
    f.write_text("x" * 100)
    key = str(f.resolve())
    assert key.startswith(str(real.resolve()))  # the key names the real file, not the link
    (link / "upload-cursors.json").write_text(json.dumps({key: 40}))
    lag = services.telemetry_lag()
    assert lag["files"] == 1 and lag["pending_bytes"] == 60, lag


# ------------------------- log sinks
def test_supervisor_launch_log_is_never_written_through_a_symlink(cc_env, monkeypatch, tmp_path):
    """A symlink planted at <partition>/launch.log (-> another file, or
    /dev/null) must not redirect or discard the supervisor's output."""
    _add_local()
    calls = []

    class FakePopen:
        def __init__(self, argv, **kw):
            calls.append(kw)

    monkeypatch.setattr(services.subprocess, "Popen", FakePopen)
    res = services.ensure_supervisor("loc")
    assert res["ok"], res
    log = Path(res["partition"]) / "launch.log"
    assert log.is_file() and not log.is_symlink()
    victim = tmp_path / "victim.log"
    victim.write_text("untouched\n")
    log.unlink()
    log.symlink_to(victim)
    calls.clear()
    res = services.ensure_supervisor("loc")
    assert res["ok"] and calls, res
    assert calls[0]["stdout"] is subprocess.DEVNULL  # not the planted target
    assert victim.read_text() == "untouched\n"


def test_episode_index_log_is_never_written_through_a_symlink(cc_env, monkeypatch, tmp_path):
    from neptune_memory.control import paths

    monkeypatch.setattr(services, "_index_unit", lambda: None)
    monkeypatch.setattr(services, "index_status", lambda: {"running": False})
    calls = []

    class FakeProc:
        pid = 4242

    def fake_popen(argv, **kw):
        calls.append(kw)
        return FakeProc()

    monkeypatch.setattr(services.subprocess, "Popen", fake_popen)
    ld = paths.log_dir()
    ld.mkdir(mode=0o700, parents=True, exist_ok=True)
    victim = tmp_path / "victim.log"
    victim.write_text("untouched\n")
    (ld / "episode-index.log").symlink_to(victim)
    res = services.index_start()
    assert res["ok"] and calls, res
    assert calls[0]["stdout"] is subprocess.DEVNULL
    assert victim.read_text() == "untouched\n"


def test_episode_index_fallback_starts_an_isolated_python(cc_env, monkeypatch, tmp_path):
    """With no unit, the long-lived episode-index daemon got the
    shell's PYTHON* variables and no -I, so a stray PYTHONPATH or PYTHONSTARTUP
    could shadow the package. It starts like every other child now: -I and no
    PYTHON* variable, with this checkout put on sys.path explicitly (-I drops
    the cwd that used to supply it), as bin/mcp-server does."""
    from neptune_memory.control import paths

    monkeypatch.setattr(services, "_index_unit", lambda: None)
    monkeypatch.setattr(services, "index_status", lambda: {"running": False})
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "shadow"))
    monkeypatch.setenv("PYTHONSTARTUP", str(tmp_path / "shadow" / "startup.py"))
    calls = []

    class FakeProc:
        pid = 4242

    def fake_popen(argv, **kw):
        calls.append((argv, kw))
        return FakeProc()

    real_popen = subprocess.Popen
    monkeypatch.setattr(services.subprocess, "Popen", fake_popen)
    res = services.index_start()
    monkeypatch.setattr(services.subprocess, "Popen", real_popen)  # the same module: run below needs it
    assert res["ok"] and calls, res
    argv, kw = calls[0]
    assert argv[1:3] == ["-I", "-c"] and argv[-1] == str(paths.checkout_root()), argv
    assert "neptune_memory.episode_index" in " ".join(argv)  # index_stop's identity check
    assert not [k for k in kw["env"] if k.startswith("PYTHON")]
    # The command runs the given checkout's package from any cwd: a fake
    # checkout's __main__ records that it ran, with no extra arguments.
    fake = tmp_path / "fake-checkout" / "neptune_memory" / "episode_index"
    fake.mkdir(parents=True)
    (fake.parent / "__init__.py").write_text("")
    (fake / "__init__.py").write_text("")
    (fake / "__main__.py").write_text(
        "import pathlib, sys\npathlib.Path(__file__).with_name('ran').write_text(repr(sys.argv[1:]))\n")
    r = subprocess.run([sys.executable, *argv[1:-1], str(fake.parent.parent)], cwd=str(tmp_path),
                       capture_output=True, text=True, timeout=60, check=False,
                       env={k: v for k, v in os.environ.items() if not k.startswith("PYTHON")})
    assert r.returncode == 0, r.stderr
    assert (fake / "ran").read_text() == "[]"


@pytest.mark.parametrize("case", ["no-started", "unknown-start"])
def test_stop_refusal_says_the_supervisor_is_left_running_and_marked(cc_env, procs, monkeypatch,
                                                                      tmp_path, case):
    """A refusal keeps `stopped_by_user` (the user's intent; after
    they stop the pid by hand the daemon must not relaunch it), so its detail
    must say the supervisor was left running AND marked stopped, and how to
    clear the mark."""
    _add_local()
    p = _spawn(procs, "worker-supervisor")
    part = services.partition({"graph_id": "local", "endpoint_url": "http://localhost:1"})
    if case == "no-started":
        time.sleep(0.3)
        part.mkdir(parents=True, exist_ok=True)
        (part / "supervisor.meta").write_text(json.dumps({"pid": p.pid, "graph_id": "local"}))
    else:
        root = tmp_path / "proc"
        _fake_proc(root, p.pid, cmdline=b"python3\0-c\0...\0worker-supervisor\0")
        (root / str(p.pid) / "stat").write_text("unreadable")
        monkeypatch.setattr(services, "_PROC", str(root), raising=False)
        _meta(part, p.pid)
    res = services.stop_supervisor("loc", timeout_s=0.5)
    assert res.get("refused") and not res["stopped"], res
    assert "left running and marked stopped" in res["detail"], res
    assert "the daemon will not relaunch it" in res["detail"], res
    assert "neptune-memory supervisor start" in res["detail"], res
    sup = registry.load()["services"]["supervisors"]["loc"]
    assert sup.get("stopped_by_user") is True  # the mark is kept
    assert p.poll() is None


def test_ensure_supervisor_never_raises_when_the_env_build_fails(cc_env, monkeypatch):
    """`ensure_supervisor` never raises; an envbuild failure that
    is not an OSError becomes the error result and nothing is launched."""
    _add_local()
    calls = []
    monkeypatch.setattr(services.subprocess, "Popen", lambda *a, **kw: calls.append(kw))

    def boom(*a, **kw):
        raise ValueError("bad region in the entry")

    monkeypatch.setattr(services.envbuild, "build", boom)
    res = services.ensure_supervisor("loc")
    assert res["ok"] is False and "bad region in the entry" in res["detail"], res
    assert not calls


def test_telemetry_command_returns_the_tools_own_exit_code(cc_env, monkeypatch, capsys):
    """A non-zero tool exit collapsed to 1, so 78 (not
    configured: no checkout venv) was reported as a generic failure."""
    from types import SimpleNamespace

    monkeypatch.setattr(services, "_entry_for", lambda g: ("loc", {"graph_id": "g-x"}, ""))
    for rc in (services.EX_CONFIG, 3, 0):
        monkeypatch.setattr(services, "_telemetry_run", lambda action, entry, rc=rc: (rc, "out"))
        args = SimpleNamespace(tel_action="install", graph="loc", json=True)
        assert services.cmd_telemetry(args) == rc
    capsys.readouterr()


def test_index_status_json_exits_1_when_the_status_has_an_error(cc_env, monkeypatch, capsys):
    """Index_status has no `ok` key, so `--json` exited 0 even
    when the probe failed and `error` was set."""
    from types import SimpleNamespace

    bad = {"running": False, "socket": "", "pid": None, "unit": {}, "error": "OSError: boom"}
    monkeypatch.setattr(services, "index_status", lambda: dict(bad))
    args = SimpleNamespace(index_action="status", json=True)
    assert services.cmd_index(args) == services.EX_FAIL
    out = json.loads(capsys.readouterr().out)
    assert out["index"]["error"] == "OSError: boom"
    monkeypatch.setattr(services, "index_status", lambda: dict(bad, error=""))
    assert services.cmd_index(args) == services.EX_OK
    capsys.readouterr()


# -------------------------
@pytest.mark.parametrize("reader", ["launch_log_tail", "read_tail"])
def test_partition_log_is_never_read_through_a_symlinked_partition_dir(cc_env, tmp_path, reader):
    """<dispatch_base>/<part> swapped for a symlink to a dir
    holding a launch.log must not be read: every component below the dispatch
    root is opened O_NOFOLLOW|O_DIRECTORY, not just the leaf."""
    from neptune_memory.control import paths

    part = services.partition({"graph_id": "local", "endpoint_url": "http://localhost:1"})
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "launch.log").write_text("SECRET-FROM-ELSEWHERE\n")
    part.parent.mkdir(parents=True, exist_ok=True)
    part.symlink_to(elsewhere, target_is_directory=True)
    assert str(part).startswith(str(paths.dispatch_base()))
    if reader == "launch_log_tail":
        got = services.launch_log_tail(part)
    else:
        got = "\n".join(services.read_tail(part / "launch.log"))
    assert "SECRET" not in got, got
    # The real partition (a plain dir) still reads.
    part.unlink()
    part.mkdir()
    (part / "launch.log").write_text("ok line\n")
    assert "ok line" in (services.launch_log_tail(part) if reader == "launch_log_tail"
                         else "\n".join(services.read_tail(part / "launch.log")))


# -------------------------------------------------------------


def _sup_args(action):
    import argparse

    return argparse.Namespace(sup_action=action, graph="loc", json=False, all=False)


def test_r15_a_refused_stop_exits_non_zero(cc_env, procs, capsys):
    """Stop_supervisor returns ok=True with refused=True when it
    declines to signal an unverifiable pid, and `supervisor stop` exited 0
    though the supervisor was left running."""
    _add_local()
    p = _spawn(procs, "worker-supervisor")
    part = services.partition({"graph_id": "local", "endpoint_url": "http://localhost:1"})
    _meta(part, p.pid, started=time.time() - 3600)  # recycled-pid refusal
    assert services.cmd_supervisor(_sup_args("stop")) == services.EX_FAIL
    assert "not signalled" in capsys.readouterr().out
    assert p.poll() is None


def test_r15_a_stop_with_nothing_to_stop_still_exits_zero(cc_env, procs):
    """A stale lock (the recorded pid has exited) left nothing running: still 0."""
    _add_local()
    p = _spawn(procs, code="pass")
    p.wait(timeout=10)
    part = services.partition({"graph_id": "local", "endpoint_url": "http://localhost:1"})
    _meta(part, p.pid)
    assert services.cmd_supervisor(_sup_args("stop")) == services.EX_OK


# -------------------------------------------------------------


def _status_args(graph="", as_json=False):
    import argparse

    return argparse.Namespace(sup_action="status", graph=graph, json=as_json, all=False)


@pytest.mark.parametrize("as_json", [False, True])
def test_r19_supervisor_status_named_graph_that_fails_exits_config(cc_env, capsys, as_json):
    """`supervisor status --graph does-not-exist` printed the
    resolution error and exited 0. It now exits EX_CONFIG, as `dispatch
    --graph` and `telemetry` do when _entry_for reports an error."""
    _add_local()
    assert services.cmd_supervisor(_status_args("does-not-exist", as_json)) == services.EX_CONFIG
    assert "does-not-exist" in capsys.readouterr().out


def test_r19_supervisor_status_all_graphs_fails_when_one_errored(cc_env, monkeypatch, capsys):
    """With no --graph, every registered graph is still listed, but one that
    errored makes the command fail (EX_FAIL); all healthy stays EX_OK."""
    _add_local("loc", 1)
    _add_local("loc2", 2)
    real = services.supervisor_status

    def _status(alias_or_entry="", **kw):
        st = real(alias_or_entry, **kw)
        if alias_or_entry == "loc2":
            st["error"] = "boom"
        return st

    assert services.cmd_supervisor(_status_args()) == services.EX_OK
    capsys.readouterr()
    monkeypatch.setattr(services, "supervisor_status", _status)
    assert services.cmd_supervisor(_status_args()) == services.EX_FAIL
    out = capsys.readouterr().out
    assert "loc2: boom" in out and "loc: " in out
    assert services.cmd_supervisor(_status_args(as_json=True)) == services.EX_FAIL
