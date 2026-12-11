# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Supervisor lifecycle management — the app-owned half of the worker plane.

Covers the reviewer findings on the supervisor management surface:

* ``bin/worker-supervisor``'s local-endpoint refusal (exit 2) and its
  ``--allow-local`` carve-out, as a real subprocess;
* ``nmcore._supervisor_env`` — the explicit launch environment: ONLY
  ``AWS_REGION`` (never ``AWS_DEFAULT_REGION``, the measured 2026-08-23
  incident), plus what workers need per ``graph_env``;
* ``nmcore.supervisor_status`` — heartbeat-first liveness that never grabs
  the flock while a fresh heartbeat proves a ticking supervisor;
* ``nmcore._supervisor_check`` — the wedged detector (lock held, heartbeat
  stale), the sibling-partition mis-binding detector, and the launch.log tail;
* ``nmcore.stop_supervisor`` — pid verification against /proc (injectable
  root) and SIGTERM delivery.

Every test runs against a tmpdir partition (the suite's autouse
``isolate_home`` pins HOME), never a real graph or a real supervisor.

@module test.test_supervisor_mgmt
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import nmcore

REPO_ROOT = Path(__file__).resolve().parents[3]
SUPERVISOR = REPO_ROOT / "bin" / "worker-supervisor"


def _cfg(**overrides) -> dict:
    cfg = dict(nmcore.DEFAULT_CONFIG)
    cfg.update(overrides)
    return cfg


def _partition(graph_id: str, endpoint: str = "") -> Path:
    part = nmcore._dispatch_partition(graph_id, endpoint)
    part.mkdir(parents=True, exist_ok=True)
    return part


def _write_lock(part: Path, **meta) -> Path:
    lock = part / "supervisor.lock"
    lock.write_text(json.dumps(meta), encoding="utf-8")
    return lock


@contextlib.contextmanager
def _hold_flock(lock_path: Path):
    """Hold the partition lock the way a running supervisor does.

    flock locks belong to the open file description, so a second ``os.open``
    in this same process conflicts with this one — which is exactly what the
    probe under test must observe.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)  # closing releases the flock


def _age_file(path: Path, seconds: float) -> None:
    past = time.time() - seconds
    os.utime(path, (past, past))


# ============================================================================
# _supervisor_env — the explicit launch environment (reviewer finding 2)
# ============================================================================


class TestSupervisorEnv:
    def test_region_is_aws_region_never_aws_default_region(self):
        """The module's own graph_env rule (measured incident 2026-08-23):
        AWS_DEFAULT_REGION pins botocore ahead of the graph client's regional
        endpoint resolution — a us-west-2 config default plus a us-east-1
        graph kills the supervisor at startup."""
        env = nmcore._supervisor_env("g-abc12345", "", _cfg(aws_region="us-east-1"))
        assert env["AWS_REGION"] == "us-east-1"
        assert "AWS_DEFAULT_REGION" not in env

    def test_worker_vars_ride_along_from_graph_env(self):
        env = nmcore._supervisor_env(
            "g-abc12345", "",
            _cfg(episode_storage="local", account_id="123456789012", iam_role="Admin"),
        )
        assert env["NEPTUNE_MEMORY_EPISODE_STORAGE"] == "local"
        assert env["NEPTUNE_MEMORY_AWS_ACCOUNT_ID"] == "123456789012"
        assert env["NEPTUNE_MEMORY_AWS_ROLE"] == "Admin"

    def test_profile_uses_the_package_isolation_var(self):
        """The supervisor imports neptune_memory.graph, which reads
        NEPTUNE_MEMORY_AWS_PROFILE — not AWS_PROFILE."""
        env = nmcore._supervisor_env("g-abc12345", "", _cfg(aws_profile="nm-prof"))
        assert env["NEPTUNE_MEMORY_AWS_PROFILE"] == "nm-prof"
        assert "AWS_PROFILE" not in env

    def test_explicit_graph_and_endpoint_win_over_config(self):
        env = nmcore._supervisor_env(
            "g-arg00000", "http://localhost:1", _cfg(graph_id="g-cfg00000"))
        assert env["NEPTUNE_GRAPH_ID"] == "g-arg00000"
        assert env["NEPTUNE_ANALYTICS_ENDPOINT_URL"] == "http://localhost:1"

    def test_custom_bucket_honored_when_config_carries_one(self):
        """load_config preserves unknown keys from a hand-edited file, so a
        custom bucket must reach the workers when present."""
        env = nmcore._supervisor_env("g-abc12345", "", _cfg(s3_bucket="my-bucket"))
        assert env["NEPTUNE_MEMORY_S3_BUCKET"] == "my-bucket"
        assert "NEPTUNE_MEMORY_S3_BUCKET" not in nmcore._supervisor_env(
            "g-abc12345", "", _cfg())


# ============================================================================
# supervisor_status — heartbeat-first liveness (reviewer finding 4)
# ============================================================================


class TestSupervisorStatus:
    def test_fresh_heartbeat_means_running_without_ever_touching_the_lock(self):
        """The lock file does not even exist here: running is decided by the
        heartbeat alone, so the probe cannot steal a starting supervisor's
        single-shot flock acquire."""
        part = _partition("g-hb000001")
        (part / "heartbeat").touch()
        st = nmcore.supervisor_status("g-hb000001")
        assert st["running"] is True
        assert st["heartbeat_age_s"] < nmcore.SUPERVISOR_HEARTBEAT_FRESH_S

    def test_stale_heartbeat_falls_back_to_flock_probe_no_holder(self):
        part = _partition("g-hb000002")
        hb = part / "heartbeat"
        hb.touch()
        _age_file(hb, 60)
        _write_lock(part, pid=1234)  # file exists, nothing holds it
        st = nmcore.supervisor_status("g-hb000002")
        assert st["running"] is False
        assert st["heartbeat_age_s"] > nmcore.SUPERVISOR_HEARTBEAT_FRESH_S

    def test_lock_held_reads_running_when_heartbeat_absent(self):
        part = _partition("g-lk000001")
        lock = _write_lock(part, pid=os.getpid(), graph_id="g-lk000001")
        with _hold_flock(lock):
            st = nmcore.supervisor_status("g-lk000001")
        assert st["running"] is True

    def test_lock_json_is_parsed(self):
        part = _partition("g-lk000002")
        _write_lock(part, pid=4242, graph_id="g-lk000002",
                    endpoint="", started="2026-09-23T00:00:00Z")
        st = nmcore.supervisor_status("g-lk000002")
        assert st["lock"]["pid"] == 4242
        assert st["lock"]["graph_id"] == "g-lk000002"

    def test_unreadable_lock_json_degrades_to_empty(self):
        part = _partition("g-lk000003")
        (part / "supervisor.lock").write_text("not json", encoding="utf-8")
        st = nmcore.supervisor_status("g-lk000003")
        assert st["lock"] == {}


# ============================================================================
# _supervisor_check — wedged, mis-bound, and launch-log reporting
# (reviewer findings 5, 6, 7)
# ============================================================================


class TestSupervisorCheck:
    def test_no_graph_configured_is_ok(self):
        row = nmcore._supervisor_check(_cfg(graph_id=""))
        assert row["ok"] is True
        assert "arms when a graph is configured" in row["detail"]

    def test_running_with_fresh_heartbeat_is_ok(self):
        part = _partition("g-ck000001")
        (part / "heartbeat").touch()
        _write_lock(part, pid=os.getpid())
        row = nmcore._supervisor_check(_cfg(graph_id="g-ck000001"))
        assert row["ok"] is True
        assert "running" in row["detail"]

    def test_lock_held_but_stale_heartbeat_is_wedged(self):
        """Finding 7: ok must not ignore the heartbeat — a held lock whose
        loop stopped ticking is a wedged supervisor, not a healthy one."""
        part = _partition("g-ck000002")
        hb = part / "heartbeat"
        hb.touch()
        _age_file(hb, nmcore.SUPERVISOR_HEARTBEAT_WEDGED_S + 60)
        lock = _write_lock(part, pid=os.getpid())
        with _hold_flock(lock):
            row = nmcore._supervisor_check(_cfg(graph_id="g-ck000002"))
        assert row["ok"] is False
        assert "wedged" in row["detail"]
        assert "heartbeat stale" in row["detail"]

    def test_foreign_partition_supervisor_is_detected(self):
        """Finding 5: the configured graph's partition shows nothing, but a
        live supervisor holds a SIBLING partition — the incident class the
        old (unreachable) same-partition mismatch branch pretended to catch."""
        _partition("g-ck000003")  # configured partition: empty, not running
        foreign = _partition("", "http://localhost:32769")
        _write_lock(foreign, pid=987654, graph_id="local",
                    endpoint="http://localhost:32769")
        (foreign / "heartbeat").touch()  # fresh — a live foreign holder
        row = nmcore._supervisor_check(_cfg(graph_id="g-ck000003"))
        assert row["ok"] is False
        assert "bound elsewhere" in row["detail"]
        assert "localhost_32769" in row["detail"]
        assert "http://localhost:32769" in row["detail"]

    def test_dead_foreign_partition_is_not_reported(self):
        """A sibling partition whose holder is gone (stale heartbeat, dead
        pid) is history, not a mis-binding."""
        _partition("g-ck000004")
        foreign = _partition("", "http://localhost:40001")
        _write_lock(foreign, pid=999999999, endpoint="http://localhost:40001")
        hb = foreign / "heartbeat"
        hb.touch()
        _age_file(hb, 3600)
        row = nmcore._supervisor_check(_cfg(graph_id="g-ck000004"))
        assert row["ok"] is False
        assert "bound elsewhere" not in row["detail"]
        assert "not running" in row["detail"]

    def test_launch_log_tail_is_surfaced_when_not_running(self):
        """Finding 6: a child that died at startup must leave a visible trace."""
        part = _partition("g-ck000005")
        (part / "launch.log").write_text(
            "some earlier line\nModuleNotFoundError: No module named 'boto3'\n",
            encoding="utf-8")
        row = nmcore._supervisor_check(_cfg(graph_id="g-ck000005"))
        assert row["ok"] is False
        assert "No module named 'boto3'" in row["detail"]


# ============================================================================
# stop_supervisor — verified SIGTERM (reviewer finding 3)
# ============================================================================


class TestRestartSupervisorIfOlder:
    """``restart_supervisor_if_older``: what the app's Update code calls when
    the pull moved HEAD. It stops the running supervisor and starts a new one
    from the checkout only after the old one let go of the partition lock and
    its running workers finished (up to the lease); it never kills a worker."""

    @staticmethod
    def _world(monkeypatch, *, version="1.2.3"):
        calls = []
        monkeypatch.setattr(nmcore, "checkout_version", lambda cfg: version)
        monkeypatch.setattr(nmcore, "stop_supervisor",
                            lambda g, e="", timeout_s=3.0, **kw: calls.append(("stop", g)) or {})
        monkeypatch.setattr(nmcore, "start_supervisor",
                            lambda g, e="", cfg=None: calls.append(("start", g)) or {"ok": True})
        return calls

    def test_no_graph_id_does_nothing(self, monkeypatch):
        calls = self._world(monkeypatch)
        res = nmcore.restart_supervisor_if_older({}, force=True)
        assert res["ok"] is False and res["action"] == "none"
        assert calls == []

    def test_a_current_supervisor_is_left_alone_unless_forced(self, monkeypatch):
        calls = self._world(monkeypatch)
        part = _partition("g-rs000001")
        lock = part / "supervisor.lock"
        (part / "supervisor.meta").write_text(json.dumps({"pid": 1, "version": "1.2.3"}))
        with _hold_flock(lock):
            res = nmcore.restart_supervisor_if_older(_cfg(graph_id="g-rs000001"))
        assert res["action"] == "current" and calls == []

    def test_forced_restart_stops_then_relaunches_on_the_spawned_thread(self, monkeypatch):
        calls = self._world(monkeypatch)
        part = _partition("g-rs000002")
        (part / "supervisor.meta").write_text(json.dumps(
            {"pid": 1, "graph_id": "g-rs000002", "version": "1.2.3", "started": "2000-01-01T00:00:00Z",
             "heartbeat": "x"}))
        spawned = []
        with _hold_flock(part / "supervisor.lock"):
            res = nmcore.restart_supervisor_if_older(_cfg(graph_id="g-rs000002"), force=True,
                                                     lease_s=5.0, spawn=spawned.append)
        assert res["ok"] is True and res["action"] == "relaunch"
        assert calls == [("stop", "g-rs000002")]
        meta = json.loads((part / "supervisor.meta").read_text())
        assert set(meta) == {"pid", "graph_id", "version", "started"}   # start shape only
        assert meta["started"] != "2000-01-01T00:00:00Z"
        assert len(spawned) == 1
        spawned[0]()                     # the lock is free now: the relaunch starts at once
        assert calls == [("stop", "g-rs000002"), ("start", "g-rs000002")]

    def test_another_version_is_restarted_without_force(self, monkeypatch):
        calls = self._world(monkeypatch, version="1.2.4")
        part = _partition("g-rs000003")
        (part / "supervisor.meta").write_text(json.dumps({"pid": 1, "version": "1.2.3"}))
        spawned = []
        with _hold_flock(part / "supervisor.lock"):
            res = nmcore.restart_supervisor_if_older(_cfg(graph_id="g-rs000003"), spawn=spawned.append)
        assert res["action"] == "relaunch" and calls == [("stop", "g-rs000003")]

    def test_a_supervisor_on_another_commit_is_restarted_without_force(self, monkeypatch):
        """Two commits of one release carry the same version, so a supervisor
        left on old code after a pull read as current. The meta's ``head``
        against the checkout HEAD catches it (when an update installed that
        HEAD), and the start shape keeps ``head``. No ``head`` (an older
        supervisor), the same commit, or an unreadable checkout HEAD: current."""
        A, B = "a" * 40, "b" * 40
        part = _partition("g-rs000007")
        lock = part / "supervisor.lock"

        def run(meta_head, checkout):
            calls = self._world(monkeypatch)
            monkeypatch.setattr(nmcore, "checkout_head_of", lambda cfg: checkout)
            monkeypatch.setattr(nmcore, "installed_head_of", lambda cfg: checkout)  # an update installed it
            meta = {"pid": 1, "graph_id": "g-rs000007", "version": "1.2.3"}
            if meta_head is not None:
                meta["head"] = meta_head
            (part / "supervisor.meta").write_text(json.dumps(meta))
            with _hold_flock(lock):
                res = nmcore.restart_supervisor_if_older(_cfg(graph_id="g-rs000007"),
                                                         spawn=lambda fn: None)
            return res["action"], calls

        assert run(A, B) == ("relaunch", [("stop", "g-rs000007")])
        assert json.loads((part / "supervisor.meta").read_text())["head"] == A
        assert "head" in nmcore._META_START_KEYS
        for meta_head, checkout in ((B, B), (None, B), (A, "")):
            assert run(meta_head, checkout) == ("current", []), (meta_head, checkout)

    def test_a_developer_commit_in_the_checkout_is_not_skew(self, monkeypatch, tmp_path):
        """Every commit, checkout or rebase in a developer's checkout moved
        HEAD, so a head check alone restarted the supervisor each time (a
        drain of up to 10 minutes without a dispatcher). Skew needs the HEAD
        to be the one an update installed: the stamp in the checkout's venv,
        the gate bin/worker-supervisor applies."""
        from nmcore import admin as AD

        A, B = "a" * 40, "b" * 40
        root = tmp_path / "ck"
        (root / ".venv").mkdir(parents=True)
        monkeypatch.setattr(nmcore, "checkout_root", lambda cfg: str(root))
        monkeypatch.setattr(nmcore, "checkout_head_of", lambda cfg: B)
        part = _partition("g-rs000008")
        lock = part / "supervisor.lock"

        def run():
            calls = self._world(monkeypatch)
            (part / "supervisor.meta").write_text(json.dumps(
                {"pid": 1, "graph_id": "g-rs000008", "version": "1.2.3", "head": A}))
            with _hold_flock(lock):
                res = nmcore.restart_supervisor_if_older(_cfg(graph_id="g-rs000008"),
                                                         spawn=lambda fn: None)
            return res["action"], calls

        for stamp in (None, A):   # no update ever installed / a dev commit after the update of A
            if stamp:
                (root / ".venv" / AD.INSTALLED_HEAD_STAMP).write_text(stamp + "\n")
            assert run() == ("current", []), stamp
        (root / ".venv" / AD.INSTALLED_HEAD_STAMP).write_text(B + "\n")   # an update installed B
        assert nmcore.installed_head_of({}) == B
        assert run()[0] == "relaunch"

    def test_a_healthy_supervisor_check_does_not_read_the_checkout_head(self, monkeypatch):
        """The app polls the skew check, and reading the checkout HEAD forks
        git. The installed-head stamp is read first: with no stamp, or one
        equal to the supervisor's own ``head``, the checkout HEAD is never read."""
        A, B = "a" * 40, "b" * 40
        reads = []
        monkeypatch.setattr(nmcore, "checkout_head_of", lambda cfg: reads.append(1) or B)
        for stamp in ("", A):
            monkeypatch.setattr(nmcore, "installed_head_of", lambda cfg, s=stamp: s)
            assert nmcore._head_skew({}, {"head": A}) is False
        assert reads == []
        monkeypatch.setattr(nmcore, "installed_head_of", lambda cfg: B)
        assert nmcore._head_skew({}, {"head": A}) is True and reads == [1]

    def test_the_start_shape_keeps_what_the_running_supervisor_advertises(self):
        """The meta rewrite dropped ``reexec`` (and ``backfill_v2``), so during
        the app's drain `update apply` read an unsupported supervisor and
        stopped and relaunched it, fighting the app's restart. Both survive;
        anything else that is not part of the start shape still goes."""
        part = _partition("g-rs000009")
        meta = {"pid": 1, "graph_id": "g-rs000009", "version": "1.2.3", "started": "x",
                "heartbeat": "y", "reexec": 1, "backfill_v2": 1, "stale_extra": "x"}
        (part / "supervisor.meta").write_text(json.dumps(meta))
        assert nmcore._rewrite_meta_at_start(part, meta)
        got = json.loads((part / "supervisor.meta").read_text())
        assert got["reexec"] == 1 and got["backfill_v2"] == 1
        assert "stale_extra" not in got and "heartbeat" not in got

    def test_a_refused_stop_is_reported_and_starts_nothing(self, monkeypatch):
        """A stop the running supervisor refused (it could not be signalled)
        still returned "relaunch requested", and the relaunch waited out the
        lease for a lock it never got. It reports the refusal, spawns nothing
        and puts back the meta the probe reads, byte for byte; with no
        supervisor.meta (the lock's legacy mirror only) none is left behind."""
        calls = self._world(monkeypatch, version="1.2.4")
        monkeypatch.setattr(nmcore, "stop_supervisor", lambda g, e="", timeout_s=3.0, **kw: (
            calls.append(("stop", g)) or {"ok": False, "stopped": False,
                                          "detail": "could not signal pid 7: EPERM"}))
        part = _partition("g-rs000010")
        lock = part / "supervisor.lock"
        before = json.dumps({"pid": 7, "graph_id": "g-rs000010", "version": "1.2.3",
                             "heartbeat": "kept too"}) + "\n"
        (part / "supervisor.meta").write_text(before)
        spawned = []
        with _hold_flock(lock):
            res = nmcore.restart_supervisor_if_older(_cfg(graph_id="g-rs000010"), spawn=spawned.append)
        assert res["ok"] is False and res["refused"] and "EPERM" in res["detail"], res
        assert spawned == [] and calls == [("stop", "g-rs000010")]
        assert (part / "supervisor.meta").read_text() == before
        (part / "supervisor.meta").unlink()
        with _hold_flock(lock):
            assert nmcore.restart_supervisor_if_older(_cfg(graph_id="g-rs000010"), force=True,
                                                      spawn=spawned.append)["refused"]
        assert not (part / "supervisor.meta").exists()
        assert not list(part.glob("supervisor.meta.*")) and spawned == []

    def test_no_running_supervisor_is_started_directly(self, monkeypatch):
        calls = self._world(monkeypatch)
        _partition("g-rs000004")
        res = nmcore.restart_supervisor_if_older(_cfg(graph_id="g-rs000004"), force=True,
                                                 spawn=lambda fn: pytest.fail("no thread needed"))
        assert res["ok"] is True and res["action"] == "relaunch"
        assert calls == [("start", "g-rs000004")]

    def test_the_relaunch_waits_for_the_lock_and_running_workers(self, monkeypatch):
        calls = self._world(monkeypatch)
        part = _partition("g-rs000005")
        (part / "active").mkdir()
        worker = part / "active" / "task"
        worker.write_text("1")
        lock = part / "supervisor.lock"
        released = threading.Event()

        def old_supervisor():
            with _hold_flock(lock):
                released.wait(0.6)
            time.sleep(0.4)
            worker.unlink()             # its last worker finishes

        t = threading.Thread(target=old_supervisor)
        t.start()
        time.sleep(0.1)
        start = time.monotonic()
        res = nmcore._relaunch_after_stop("g-rs000005", _cfg(graph_id="g-rs000005"), part, 10.0)
        waited = time.monotonic() - start
        t.join()
        assert res == {"ok": True}
        assert calls == [("start", "g-rs000005")]
        assert waited >= 0.8, waited    # past the lock hold and the worker's finish

    def test_the_relaunch_gives_up_waiting_at_the_lease(self, monkeypatch):
        calls = self._world(monkeypatch)
        part = _partition("g-rs000006")
        (part / "active").mkdir()
        (part / "active" / "stuck").write_text("1")
        start = time.monotonic()
        nmcore._relaunch_after_stop("g-rs000006", _cfg(graph_id="g-rs000006"), part, 0.3)
        assert time.monotonic() - start < 5
        assert calls == [("start", "g-rs000006")]


def _fake_proc(tmp_path: Path, pid: int, cmdline: bytes) -> str:
    root = tmp_path / "proc"
    d = root / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "cmdline").write_bytes(cmdline)
    return str(root)


class TestStopSupervisor:
    def test_nothing_to_stop_is_a_success(self):
        res = nmcore.stop_supervisor("g-st000001")
        assert res["ok"] is True
        assert res["stopped"] is False
        assert "nothing to stop" in res["detail"]

    def test_dead_pid_is_nothing_to_stop(self, tmp_path):
        part = _partition("g-st000002")
        _write_lock(part, pid=999999999)
        res = nmcore.stop_supervisor(
            "g-st000002", proc_root=str(tmp_path / "empty-proc"))
        assert res["ok"] is True
        assert res["stopped"] is False
        assert "not a live worker-supervisor" in res["detail"]

    def test_refuses_a_pid_that_is_not_a_supervisor(self, tmp_path):
        """PID-recycling defense: the lock names a pid that is alive but is
        NOT a worker-supervisor — SIGTERMing it would kill an innocent
        process, so nothing is signalled."""
        proc = subprocess.Popen(["sleep", "60"])
        try:
            part = _partition("g-st000003")
            _write_lock(part, pid=proc.pid)
            res = nmcore.stop_supervisor("g-st000003")  # real /proc: cmdline=sleep
            assert res["stopped"] is False
            assert "not a live worker-supervisor" in res["detail"]
            assert proc.poll() is None, "the innocent process must survive"
        finally:
            proc.kill()
            proc.wait()

    def test_sigterms_a_verified_supervisor_and_reports_death(self, tmp_path):
        """A live process whose (injected) /proc cmdline names
        worker-supervisor is signalled and observed dead."""
        proc = subprocess.Popen(["sleep", "60"])
        # Reap concurrently so the child does not linger as a zombie that
        # os.kill(pid, 0) still reaches.
        reaper = threading.Thread(target=proc.wait, daemon=True)
        reaper.start()
        try:
            part = _partition("g-st000004")
            _write_lock(part, pid=proc.pid)
            proc_root = _fake_proc(
                tmp_path, proc.pid,
                b"python3\x00" + str(REPO_ROOT / "bin" / "worker-supervisor").encode() + b"\x00")
            res = nmcore.stop_supervisor("g-st000004", timeout_s=5.0,
                                         proc_root=proc_root)
            assert res["ok"] is True
            assert res["stopped"] is True
            assert res.get("exited") is True, "observed dead, so a restart may relaunch"
            reaper.join(timeout=5)
            assert proc.poll() == -15, "SIGTERM must have been delivered"
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


# ============================================================================
# bin/worker-supervisor local-endpoint guard (reviewer findings 1, 11a)
# ============================================================================

_REFUSAL = "refusing to start"


def _supervisor_python() -> str:
    """An interpreter that can import the supervisor's dependencies.

    The supervisor imports ``neptune_memory.server`` (which needs ``mcp``),
    so a bare system python cannot exercise even the guard. Prefer the repo
    venv the way ``nmcore.start_supervisor`` itself does; fall back to the
    running interpreter; report "" when neither can import ``mcp``.
    """
    for cand in (str(REPO_ROOT / ".venv" / "bin" / "python3"), sys.executable):
        if not os.path.isfile(cand):
            continue
        probe = subprocess.run([cand, "-c", "import mcp"],
                               capture_output=True, timeout=60)
        if probe.returncode == 0:
            return cand
    return ""


def _guard_env(home: Path) -> dict:
    """A minimal, explicit subprocess env pointing at the isolated HOME."""
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "USER": os.environ.get("USER", ""),
        "NEPTUNE_GRAPH_ID": "local",
        "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:1",
        "PYTHONPATH": str(REPO_ROOT),
    }


class TestLocalEndpointGuard:
    def test_refuses_local_endpoint_without_allow_local(self, isolate_home):
        """No graph is contacted: the refusal fires before any tick."""
        py = _supervisor_python()
        if not py:
            pytest.skip("no interpreter with the supervisor's deps (mcp)")
        proc = subprocess.run(
            [py, str(SUPERVISOR), "--run-once"],
            env=_guard_env(isolate_home), capture_output=True, text=True,
            timeout=120)
        assert proc.returncode == 2, proc.stderr
        assert _REFUSAL in proc.stderr
        assert "--allow-local" in proc.stderr  # the remedy is named

    def test_allow_local_proceeds_past_the_guard(self, isolate_home):
        """With the flag, the guard is silent. The partition lock is held by
        the test, so --ensure-running observes a peer and exits 0 without
        forking anything — proving the process got PAST the refusal."""
        py = _supervisor_python()
        if not py:
            pytest.skip("no interpreter with the supervisor's deps (mcp)")
        part = nmcore._dispatch_partition("local", "http://localhost:1")
        part.mkdir(parents=True, exist_ok=True)
        with _hold_flock(part / "supervisor.lock"):
            proc = subprocess.run(
                [py, str(SUPERVISOR), "--ensure-running",
                 "--allow-local"],
                env=_guard_env(isolate_home), capture_output=True, text=True,
                timeout=120)
        assert _REFUSAL not in proc.stderr
        assert proc.returncode == 0, proc.stderr


class TestWorkerShaping:
    """start_supervisor must shape workers — a --no-interactive worker with
    no trust flag gets every MCP tool auto-rejected and cannot even mark
    itself blocked (observed 2026-09-23: 6 identical ~10s worker deaths)."""

    def _argv(self, monkeypatch, tmp_path, cfg_extra=None):
        import subprocess as sp
        captured = {}

        def fake_popen(argv, **kw):
            captured["argv"] = argv
            class _P:  # noqa: D401 — minimal handle
                pid = 12345
            return _P()

        repo = tmp_path / "repo"
        (repo / ".venv" / "bin").mkdir(parents=True)
        (repo / ".venv" / "bin" / "python3").write_text("")
        (repo / "bin").mkdir()
        (repo / "bin" / "worker-supervisor").write_text("")
        cfg = {"checkout_path": str(repo), "graph_id": "g-test1234",
               "aws_profile": "", "aws_region": "us-east-1"}
        cfg.update(cfg_extra or {})
        monkeypatch.setattr(nmcore.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(nmcore, "checkout_root", lambda c: str(repo))
        out = nmcore.start_supervisor("g-test1234", cfg=cfg)
        assert out["ok"], out
        return captured["argv"]

    def test_default_launch_is_allowlist_posture_no_trust_flag(self, monkeypatch, tmp_path):
        """Default: no trust flag — workers run on the agent config's
        allowedTools grants (preserved across app rewires), which keeps
        Floor 5 (ProcedureUpdate withheld) enforceable for workers."""
        argv = self._argv(monkeypatch, tmp_path)
        assert "--worker-agent" in argv
        assert argv[argv.index("--worker-agent") + 1] == "NeptuneMemory"
        assert not any(a.startswith("--worker-options") for a in argv)

    def test_config_can_opt_into_trust_all(self, monkeypatch, tmp_path):
        argv = self._argv(monkeypatch, tmp_path,
                          {"supervisor_worker_options": "--trust-all-tools"})
        assert "--worker-options=--trust-all-tools" in argv

    def test_config_can_override_worker_agent(self, monkeypatch, tmp_path):
        argv = self._argv(monkeypatch, tmp_path,
                          {"supervisor_worker_agent": "NeptuneMemoryBuilder"})
        assert argv[argv.index("--worker-agent") + 1] == "NeptuneMemoryBuilder"


class TestRecentOutcomes:
    """The queue dirs drain on failure, so pending/active alone hide a morning
    of dead workers. The event-log tally is what says '2 blocked'."""

    def _log_lines(self, entries):
        import time as _t
        now = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime())
        out = []
        for e in entries:
            e.setdefault("ts", now)
            out.append(json.dumps(e))
        return "\n".join(out) + "\n"

    def _partition(self, tmp_path, log_entries):
        base = tmp_path / "share" / "neptune-memory"
        part = base / "dispatch" / "g-test1234"
        part.mkdir(parents=True)
        (base / "supervisor.jsonl").write_text(self._log_lines(log_entries))
        return part

    def test_blocked_workers_are_counted(self, tmp_path):
        part = self._partition(tmp_path, [
            {"event": "launch", "task_id": "T-1"},
            {"event": "launch", "task_id": "T-2"},
            {"event": "evict_blocked", "task_id": "T-1"},
            {"event": "reconcile_stale", "task_id": "T-2",
             "graph_status": "http://aws.amazon.com/neptune/memory/vocab#status-blocked"},
        ])
        oc = nmcore._recent_outcomes(part)
        assert oc["blocked"] == 2 and oc["launched"] == 2 and oc["done"] == 0

    def test_old_entries_fall_out_of_the_window(self, tmp_path):
        part = self._partition(tmp_path, [
            {"event": "evict_blocked", "task_id": "T-9", "ts": "2020-01-01T00:00:00Z"},
            {"event": "reconcile_done", "task_id": "T-1"},
        ])
        oc = nmcore._recent_outcomes(part)
        assert oc["blocked"] == 0 and oc["done"] == 1

    def test_foreign_partition_entries_are_filtered(self, tmp_path):
        part = self._partition(tmp_path, [
            {"event": "reconcile_done", "task_id": "T-1", "partition": "localhost_32769"},
            {"event": "reconcile_done", "task_id": "T-2", "partition": "g-test1234"},
            {"event": "reconcile_done", "task_id": "T-3"},  # legacy, no field: counted
        ])
        oc = nmcore._recent_outcomes(part)
        assert oc["done"] == 2

    def test_missing_log_is_zeroes(self, tmp_path):
        part = tmp_path / "share" / "neptune-memory" / "dispatch" / "g-test1234"
        part.mkdir(parents=True)
        assert nmcore._recent_outcomes(part) == {
            "done": 0, "blocked": 0, "failed": 0, "crashed": 0, "launched": 0}

    def test_all_failures_no_success_reads_red(self, tmp_path, monkeypatch):
        """The exact morning signature: supervisor alive and green-looking,
        every worker dead. The check must go ok:false and say so."""
        part = self._partition(tmp_path, [
            {"event": "launch", "task_id": "T-1"},
            {"event": "evict_blocked", "task_id": "T-1"},
        ])
        st = {"partition": str(part), "running": True, "lock": {"pid": 42},
              "pending": 0, "active": 0, "heartbeat_age_s": 1.0,
              "outcomes_24h": nmcore._recent_outcomes(part)}
        monkeypatch.setattr(nmcore, "supervisor_status", lambda gid, endpoint="": st)
        check = nmcore._supervisor_check({"graph_id": "g-test1234"})
        assert check["ok"] is False
        assert "every recent worker failed" in check["detail"]
        assert "1 blocked" in check["detail"]

    def test_mixed_outcomes_stay_green_but_visible(self, tmp_path, monkeypatch):
        part = self._partition(tmp_path, [
            {"event": "reconcile_done", "task_id": "T-1"},
            {"event": "evict_blocked", "task_id": "T-2"},
        ])
        st = {"partition": str(part), "running": True, "lock": {"pid": 42},
              "pending": 0, "active": 0, "heartbeat_age_s": 1.0,
              "outcomes_24h": nmcore._recent_outcomes(part)}
        monkeypatch.setattr(nmcore, "supervisor_status", lambda gid, endpoint="": st)
        check = nmcore._supervisor_check({"graph_id": "g-test1234"})
        assert check["ok"] is True
        assert "1 done, 1 blocked" in check["detail"]


import importlib as _il  # noqa: E402
import types as _types  # noqa: E402

hooks = _il.import_module("backend.hooks")


def _load_routes():
    """backend.routes needs aiohttp.web, which ships only in the gateway's
    venv; stub the three names the handlers touch (as test_kirocrew_app does)
    so this module collects on any interpreter and in any order."""
    try:  # pragma: no cover
        import aiohttp.web  # noqa: F401
    except ImportError:  # pragma: no cover
        stub = _types.ModuleType("aiohttp.web")

        class _StubResponse:
            def __init__(self, *, text: str = "", status: int = 200) -> None:
                self.text, self.status, self.content_type = text, status, "application/json"

        stub.Response = _StubResponse
        stub.Request = object
        stub.json_response = lambda payload, status=200: _StubResponse(text=json.dumps(payload), status=status)
        pkg = _types.ModuleType("aiohttp")
        pkg.web = stub
        sys.modules["aiohttp"] = pkg
        sys.modules["aiohttp.web"] = stub
    return _il.import_module("backend.routes")


routes = _load_routes()


class TestEnableLandsTheCheckoutAutomatically:
    """A store install lands only the app. Enable kicks the credential-free
    ``checkout`` job when no NeptuneMemory checkout resolves — and does nothing
    on a host that already has one."""

    def test_no_checkout_starts_the_checkout_job(self, monkeypatch):
        from nmcore import admin

        started = []
        monkeypatch.setattr(nmcore, "install_gap", lambda cfg: ("checkout", "no checkout"))
        monkeypatch.setattr(admin, "running", lambda: False)
        monkeypatch.setattr(admin, "start", lambda mode, cfg: started.append(mode) or {"ok": True})
        assert hooks._kick_checkout_job({"install_path": "/nope"}).startswith("checkout started")
        assert started == ["checkout"]

    def test_half_finished_install_starts_update_not_checkout(self, monkeypatch):
        """A job that failed AFTER cloning leaves bin/setup but no venv or
        launchers; the next enable must finish it rather than ignore it."""
        from nmcore import admin

        started = []
        monkeypatch.setattr(nmcore, "install_gap", lambda cfg: ("update", "the checkout has no .venv"))
        monkeypatch.setattr(admin, "running", lambda: False)
        monkeypatch.setattr(admin, "start", lambda mode, cfg: started.append(mode) or {"ok": True})
        assert hooks._kick_checkout_job({}) == "update started: the checkout has no .venv"
        assert started == ["update"]

    def test_complete_install_is_a_no_op(self, monkeypatch):
        from nmcore import admin

        monkeypatch.setattr(nmcore, "install_gap", lambda cfg: ("", ""))
        monkeypatch.setattr(admin, "start", lambda mode, cfg: (_ for _ in ()).throw(AssertionError("must not start")))
        assert hooks._kick_checkout_job({}) == ""

    def test_never_over_a_running_job(self, monkeypatch):
        from nmcore import admin

        monkeypatch.setattr(nmcore, "install_gap", lambda cfg: ("checkout", "x"))
        monkeypatch.setattr(admin, "running", lambda: True)
        monkeypatch.setattr(admin, "start", lambda mode, cfg: (_ for _ in ()).throw(AssertionError("must not start")))
        assert "already running" in hooks._kick_checkout_job({})

    def test_a_refusal_is_reported_not_raised(self, monkeypatch):
        from nmcore import admin

        monkeypatch.setattr(nmcore, "install_gap", lambda cfg: ("checkout", "x"))
        monkeypatch.setattr(admin, "running", lambda: False)
        monkeypatch.setattr(admin, "start", lambda mode, cfg: {"ok": False, "error": "Installation path must be absolute"})
        assert "must be absolute" in hooks._kick_checkout_job({})


class TestFirstGraphIdFinishesTheInstall:
    def _routes(self):
        return routes

    def test_empty_to_set_edge_with_a_checkout_starts_update(self, monkeypatch):
        from nmcore import admin

        routes = self._routes()
        started = []
        monkeypatch.setattr(nmcore, "checkout_root", lambda cfg: "/co")
        monkeypatch.setattr(admin, "running", lambda: False)
        monkeypatch.setattr(admin, "start", lambda mode, cfg: started.append(mode) or {"ok": True})
        assert routes._kick_first_graph_update("", "g-1", {"graph_id": "g-1"}) == "update"
        assert started == ["update"]

    def test_graph_change_or_no_checkout_or_busy_does_nothing(self, monkeypatch):
        from nmcore import admin

        routes = self._routes()
        monkeypatch.setattr(admin, "start", lambda mode, cfg: (_ for _ in ()).throw(AssertionError("must not start")))
        monkeypatch.setattr(nmcore, "checkout_root", lambda cfg: "/co")
        monkeypatch.setattr(admin, "running", lambda: False)
        assert routes._kick_first_graph_update("g-0", "g-1", {}) == "", "a CHANGE is not the first id"
        assert routes._kick_first_graph_update("", "", {}) == ""
        monkeypatch.setattr(nmcore, "checkout_root", lambda cfg: "")
        assert routes._kick_first_graph_update("", "g-1", {}) == "", "nothing to set up yet"
        monkeypatch.setattr(nmcore, "checkout_root", lambda cfg: "/co")
        monkeypatch.setattr(admin, "running", lambda: True)
        assert routes._kick_first_graph_update("", "g-1", {}) == "", "never over a running job"



class TestIdentityCheckWorksWithoutProcfs:
    """macOS/BSD have no /proc. Every identity check returned False there, so
    stop_supervisor never stopped anything and the process leaked."""

    def test_uses_ps_when_proc_root_is_absent(self, tmp_path):
        calls = []

        def fake_ps(pid):
            calls.append(pid)
            return "python3 /x/bin/worker-supervisor --max-workers 4"

        assert nmcore._cmdline_is_supervisor(4242, proc_root=str(tmp_path / "no-proc"), ps_command=fake_ps) is True
        assert calls == [4242]

    def test_ps_says_something_else_is_not_a_supervisor(self, tmp_path):
        assert nmcore._cmdline_is_supervisor(4242, proc_root=str(tmp_path / "no-proc"), ps_command=lambda pid: "bash") is False

    def test_ps_empty_means_gone(self, tmp_path):
        assert nmcore._cmdline_is_supervisor(4242, proc_root=str(tmp_path / "no-proc"), ps_command=lambda pid: "") is False

    def test_proc_still_wins_where_it_exists(self, tmp_path):
        proc_root = _fake_proc(tmp_path, 77, b"python3\x00bin/worker-supervisor\x00")
        boom = lambda pid: (_ for _ in ()).throw(AssertionError("ps must not be consulted"))  # noqa: E731
        assert nmcore._cmdline_is_supervisor(77, proc_root=proc_root, ps_command=boom) is True

    def test_real_ps_fallback_sees_this_process(self):
        """The POSIX ``ps -o command= -p`` form is what BSD ps accepts too."""
        assert "python" in nmcore._ps_command(os.getpid()).lower()


class TestTeardownStopsAnUnsupervisedDaemon:
    """No systemd (macOS): bin/setup's Popen daemon has no unit to disable.
    Teardown reads the pid from <socket>.lock and stops it by identity."""

    def test_stops_a_verified_daemon(self, tmp_path):
        """The real daemon is never the caller's child (its parent, bin/setup,
        is long gone), so it is reaped by init and os.kill(pid, 0) fails once
        it exits. Spawn it the same way — detached through an exiting
        intermediate — or the test's own unreaped zombie keeps answering."""
        import subprocess, sys, time
        pidfile = tmp_path / "pid"
        subprocess.run(
            [sys.executable, "-c",
             f"import subprocess,sys; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'], start_new_session=True); open({str(pidfile)!r},'w').write(str(p.pid))"],
            check=True, timeout=20)
        pid = int(pidfile.read_text())
        try:
            lock = tmp_path / "episode-index.sock.lock"
            lock.write_text(str(pid), encoding="utf-8")
            res = nmcore.stop_episode_index_daemon(
                lock_path=str(lock), proc_root=str(tmp_path / "no-proc"),
                ps_command=lambda p: "python -m neptune_memory.episode_index")
            assert res["stopped"] is True and res["ok"] is True, res
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
        finally:
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass

    def test_refuses_a_recycled_pid(self, tmp_path):
        import subprocess, sys
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            lock = tmp_path / "episode-index.sock.lock"
            lock.write_text(str(proc.pid), encoding="utf-8")
            res = nmcore.stop_episode_index_daemon(
                lock_path=str(lock), proc_root=str(tmp_path / "no-proc"), ps_command=lambda pid: "someone-elses-job")
            assert res["stopped"] is False and "not a live episode-index" in res["detail"]
            assert proc.poll() is None, "an unverified pid must never be signalled"
        finally:
            proc.kill()

    def test_no_lock_is_nothing_to_stop(self, tmp_path):
        res = nmcore.stop_episode_index_daemon(lock_path=str(tmp_path / "absent.lock"))
        assert res == {"ok": True, "stopped": False, "lock": str(tmp_path / "absent.lock"),
                       "detail": "no daemon lock file — nothing to stop"}

    def test_lock_path_mirrors_the_client_resolution(self, monkeypatch):
        monkeypatch.delenv("NEPTUNE_MEMORY_EPISODE_INDEX_SOCK", raising=False)
        monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1")
        assert nmcore.episode_index_lock_path() == "/run/user/1/neptune-memory/episode-index.sock.lock"
        monkeypatch.delenv("XDG_RUNTIME_DIR")
        assert nmcore.episode_index_lock_path().endswith("/.local/share/neptune-memory/episode-index.sock.lock")
        monkeypatch.setenv("NEPTUNE_MEMORY_EPISODE_INDEX_SOCK", "/tmp/e.sock")
        assert nmcore.episode_index_lock_path() == "/tmp/e.sock.lock"

    def test_teardown_reports_the_daemon_plane(self, tmp_path, monkeypatch):
        monkeypatch.setattr(nmcore, "stop_supervisor", lambda gid: {"ok": True, "stopped": False, "detail": "x"})
        monkeypatch.setattr(nmcore, "stop_episode_index_daemon", lambda: {"ok": True, "stopped": True, "detail": "d"})

        class R:
            returncode = 1

        res = nmcore.teardown_host_sidecars({"graph_id": "g-1"}, launchers_dir=str(tmp_path), systemd_user_dir=str(tmp_path), run=lambda argv: R())
        assert res["daemon"]["stopped"] is True and res["ok"] is True


# ============================================================================
# Config changes reach the worker plane (2026-10-11 incident)
# ============================================================================
#
# The Maintenance card writes graph_id, account_id, iam_role, aws_provider,
# aws_profile and aws_region. Every one of them is an input to something that
# runs later, and each consumer has to see the NEW value:
#
#   * the worker supervisor and every worker it forks — env baked at launch, so
#     put_config must restart it, and the ``--ensure-running`` fork must not
#     drop what the launcher set;
#   * the MCP shim and the turn hooks — they rebuild their env from
#     ``load_config()`` on every launch / call, so the saved file is what
#     they read.
#
# Measured failure this pins: the app set NEPTUNE_MEMORY_AWS_ACCOUNT_ID/ROLE,
# the fork dropped them, and every sandboxed worker reported "no AWS
# credentials" — so ProcedureRun could not decompose a single run.

_ACCT_A, _ACCT_B = "111111111111", "222222222222"
_GRAPH_A, _GRAPH_B = "g-exampleaa1", "g-examplebb2"


@pytest.fixture
def cfg_dir(tmp_path, monkeypatch):
    d = Path(os.path.realpath(tmp_path)) / "data"
    d.mkdir(parents=True)
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(d))
    return d


def _seed(**overrides) -> dict:
    cfg = _cfg(graph_id=_GRAPH_A, account_id=_ACCT_A, iam_role="Admin",
               aws_profile="neptune-memory", aws_region="us-east-1")
    cfg.update(overrides)
    assert nmcore.save_config(cfg)
    return nmcore.load_config()


def _put(body: dict) -> tuple[int, dict]:
    import asyncio

    class _Req:
        async def json(self):
            return body

    class _Ctx:
        name = "neptune-memory"

    resp = asyncio.run(routes.put_config(_Req(), _Ctx()))
    return resp.status, json.loads(resp.text)


@pytest.fixture
def lifecycle(monkeypatch):
    """Record supervisor stop/start calls instead of touching processes.

    Each ``start`` records the env the supervisor WOULD be launched with,
    computed from the cfg put_config passes — which is what the real
    start_supervisor hands to Popen.
    """
    calls: list[tuple] = []
    monkeypatch.setattr(nmcore, "stop_supervisor",
                        lambda gid, *a, **k: calls.append(("stop", gid))
                        or {"ok": True, "stopped": True, "exited": True, "detail": "x"})
    monkeypatch.setattr(nmcore, "start_supervisor",
                        lambda gid, endpoint="", cfg=None: calls.append(
                            ("start", gid, nmcore._supervisor_env(gid, endpoint, cfg)))
                        or {"ok": True, "detail": "x"})
    monkeypatch.setattr(routes, "_kick_first_graph_update", lambda *a: "")
    monkeypatch.setattr(routes, "_refuse_when_stopped", lambda: None)
    # A supervisor is up unless a test says otherwise, so an unchanged save
    # is a no-op (the not-running relaunch has its own test).
    monkeypatch.setattr(routes, "_supervisor_running", lambda gid: True)
    # The provider setting is valid only when the edition offers it
    # (host_tooling()["providers"]); a neutral edition offers one, so these
    # cases do not depend on which edition the tree under test carries.
    monkeypatch.setattr(nmcore, "host_tooling", lambda: {
        "providers": [{"value": "example-idp", "label": "Example IdP", "help": ""}]})
    return calls


class TestMaintenanceChangesRestartTheSupervisor:
    """put_config must restart the supervisor whenever its launch env changes —
    not only when the graph does."""

    def test_account_change_alone_restarts_with_the_new_account(self, cfg_dir, lifecycle):
        _seed()
        status, _ = _put({"account_id": _ACCT_B})
        assert status == 200
        assert [c[:2] for c in lifecycle] == [("stop", _GRAPH_A), ("start", _GRAPH_A)]
        env = lifecycle[-1][2]
        assert env["NEPTUNE_MEMORY_AWS_ACCOUNT_ID"] == _ACCT_B

    @pytest.mark.parametrize("field,value,env_key", [
        ("iam_role", "ReadOnly", "NEPTUNE_MEMORY_AWS_ROLE"),
        ("aws_provider", "example-idp", "NEPTUNE_MEMORY_AWS_PROVIDER"),
        ("aws_profile", "other-prof", "NEPTUNE_MEMORY_AWS_PROFILE"),
        ("aws_region", "us-west-2", "AWS_REGION"),
        ("episode_storage", "local", "NEPTUNE_MEMORY_EPISODE_STORAGE"),
    ])
    def test_every_env_input_restarts(self, cfg_dir, lifecycle, field, value, env_key,
                                      monkeypatch):
        # aws_profile is withheld from graph_env inside a credential sandbox;
        # the gateway that runs put_config is not sandboxed.
        monkeypatch.setattr(nmcore, "_in_credential_sandbox", lambda: False)
        _seed()
        status, _ = _put({field: value})
        assert status == 200
        assert [c[:2] for c in lifecycle] == [("stop", _GRAPH_A), ("start", _GRAPH_A)], field
        assert lifecycle[-1][2][env_key] == value

    def test_graph_and_account_change_together(self, cfg_dir, lifecycle):
        _seed()
        status, _ = _put({"graph_id": _GRAPH_B, "account_id": _ACCT_B})
        assert status == 200
        assert [c[:2] for c in lifecycle] == [("stop", _GRAPH_A), ("start", _GRAPH_B)]
        env = lifecycle[-1][2]
        assert env["NEPTUNE_GRAPH_ID"] == _GRAPH_B
        assert env["NEPTUNE_MEMORY_AWS_ACCOUNT_ID"] == _ACCT_B

    def test_unchanged_save_does_not_bounce_a_running_supervisor(self, cfg_dir, lifecycle):
        """Saving the panel as-is re-arms (ensure-running, a no-op when one
        runs) but never stops: a restart kills in-flight workers."""
        _seed()
        status, _ = _put({"graph_id": _GRAPH_A, "account_id": _ACCT_A})
        assert status == 200
        assert [c[0] for c in lifecycle] == ["start"]

    def test_unrelated_field_touches_nothing(self, cfg_dir, lifecycle):
        _seed()
        status, _ = _put({"inject_enabled": False})
        assert status == 200
        assert lifecycle == []

    def test_clearing_the_graph_stops_and_starts_nothing(self, cfg_dir, lifecycle):
        _seed()
        status, _ = _put({"graph_id": ""})
        assert status == 200
        assert lifecycle == [("stop", _GRAPH_A)]

    def test_same_partition_restart_waits_longer_than_the_default(self, cfg_dir, lifecycle,
                                                                  monkeypatch):
        seen = {}
        monkeypatch.setattr(nmcore, "stop_supervisor",
                            lambda gid, endpoint="", timeout_s=3.0, **k: seen.update(t=timeout_s)
                            or {"ok": True, "stopped": True, "exited": True, "detail": "x"})
        _seed()
        _put({"account_id": _ACCT_B})
        assert seen["t"] == routes._RESTART_STOP_TIMEOUT_S > 3.0

    def test_slow_shutdown_reports_instead_of_a_silent_noop_launch(self, cfg_dir, lifecycle,
                                                                   monkeypatch):
        """An ensure-running launched while the old
        supervisor still holds the lock is a no-op, leaving the OLD account
        live with nothing to say so. Report it and skip the launch."""
        monkeypatch.setattr(nmcore, "stop_supervisor",
                            lambda gid, *a, **k: lifecycle.append(("stop", gid))
                            or {"ok": True, "stopped": True, "detail": "still shutting down"})
        _seed()
        status, body = _put({"account_id": _ACCT_B})
        assert status == 200
        assert [c[0] for c in lifecycle] == ["stop"], "no launch against a held lock"
        assert "restart pending" in body["supervisor"]

    def test_failed_signal_reports_instead_of_a_noop_launch(self, cfg_dir, lifecycle,
                                                            monkeypatch):
        monkeypatch.setattr(nmcore, "stop_supervisor",
                            lambda gid, *a, **k: lifecycle.append(("stop", gid))
                            or {"ok": False, "stopped": False,
                                "detail": "could not signal pid 7: EPERM"})
        _seed()
        status, body = _put({"account_id": _ACCT_B})
        assert status == 200
        assert [c[0] for c in lifecycle] == ["stop"]
        assert "restart pending" in body["supervisor"] and "EPERM" in body["supervisor"]

    def test_stop_exception_reports_instead_of_a_noop_launch(self, cfg_dir, lifecycle,
                                                             monkeypatch):
        def boom(gid, *a, **k):
            lifecycle.append(("stop", gid))
            raise RuntimeError("lock unreadable")
        monkeypatch.setattr(nmcore, "stop_supervisor", boom)
        _seed()
        status, body = _put({"account_id": _ACCT_B})
        assert status == 200
        assert [c[0] for c in lifecycle] == ["stop"]
        assert "restart pending" in body["supervisor"]

    def test_resave_after_restart_pending_relaunches(self, cfg_dir, lifecycle, monkeypatch):
        """The 'save again' recovery: env already saved, old supervisor now
        gone — an unchanged save must start one."""
        _seed()
        monkeypatch.setattr(routes, "_supervisor_running", lambda gid: False)
        status, _ = _put({"account_id": _ACCT_A})
        assert status == 200
        assert [c[:2] for c in lifecycle] == [("start", _GRAPH_A)]

    def test_graph_change_keeps_the_short_stop(self, cfg_dir, lifecycle, monkeypatch):
        """Different partitions: the new graph's ensure-running is not blocked
        by the old lock, so the graph-change path is unchanged."""
        seen = {}
        monkeypatch.setattr(nmcore, "stop_supervisor",
                            lambda gid, *a, **k: seen.update(args=a)
                            or {"ok": True, "stopped": True, "detail": "still shutting down"})
        _seed()
        _put({"graph_id": _GRAPH_B})
        assert seen["args"] == ()
        assert [c[:2] for c in lifecycle] == [("start", _GRAPH_B)]


class TestReviewFixesOnTheSaveRoute:
    """the not-running probe must stay off
    the gateway loop, and a slow same-partition stop must still end with a
    supervisor serving the graph."""

    def test_not_running_probe_runs_off_the_event_loop(self, cfg_dir, lifecycle,
                                                       monkeypatch):
        main = threading.get_ident()
        seen = []
        monkeypatch.setattr(routes, "_supervisor_running",
                            lambda gid: seen.append(threading.get_ident()) or True)
        _seed()
        status, _ = _put({"inject_enabled": False})
        assert status == 200
        assert seen and all(t != main for t in seen), "probe ran on the loop thread"

    def test_slow_shutdown_schedules_a_relaunch(self, cfg_dir, lifecycle, monkeypatch):
        scheduled = []
        monkeypatch.setattr(routes, "_schedule_relaunch",
                            lambda gid, env: scheduled.append((gid, env)))
        monkeypatch.setattr(nmcore, "stop_supervisor",
                            lambda gid, *a, **k: lifecycle.append(("stop", gid))
                            or {"ok": True, "stopped": True, "detail": "still shutting down"})
        _seed()
        status, body = _put({"account_id": _ACCT_B})
        assert status == 200
        assert [c[0] for c in lifecycle] == ["stop"]
        assert scheduled and scheduled[0][0] == _GRAPH_A
        assert scheduled[0][1]["NEPTUNE_MEMORY_AWS_ACCOUNT_ID"] == _ACCT_B
        assert "relaunches automatically" in body["supervisor"]

    def _run_watcher(self, monkeypatch, env, running_seq):
        import asyncio
        monkeypatch.setattr(routes, "_RELAUNCH_POLL_S", 0)
        monkeypatch.setattr(routes, "_RELAUNCH_WAIT_S", 5)
        seq = iter(running_seq)
        monkeypatch.setattr(routes, "_supervisor_running", lambda gid: next(seq, False))
        return asyncio.run(routes._relaunch_when_released(_GRAPH_A, env))

    def test_watcher_relaunches_once_the_old_supervisor_exits(self, cfg_dir, lifecycle,
                                                             monkeypatch):
        cfg = _seed(account_id=_ACCT_B)
        env = nmcore._supervisor_env(_GRAPH_A, "", cfg)
        verdict = self._run_watcher(monkeypatch, env, [True, True, False])
        assert verdict.startswith("relaunched")
        assert [c[:2] for c in lifecycle] == [("start", _GRAPH_A)]
        assert lifecycle[0][2]["NEPTUNE_MEMORY_AWS_ACCOUNT_ID"] == _ACCT_B

    def test_watcher_yields_to_a_later_save(self, cfg_dir, lifecycle, monkeypatch):
        """Concurrent saves: a newer save owns the supervisor; launching the
        stale env would undo it."""
        cfg = _seed(account_id=_ACCT_A)
        stale = nmcore._supervisor_env(_GRAPH_A, "", dict(cfg, account_id=_ACCT_B))
        verdict = self._run_watcher(monkeypatch, stale, [False])
        assert verdict == "superseded by a later save"
        assert lifecycle == []

    def test_watcher_makes_a_final_ensure_running_at_its_deadline(
            self, cfg_dir, lifecycle, monkeypatch):
        """_supervisor_running fails closed to "running", so a persistently
        unreadable lock reads as running forever. Giving up then would leave
        the graph with no supervisor; ensure-running is idempotent, so one
        final attempt is a no-op if the old one really is alive."""
        import asyncio
        monkeypatch.setattr(routes, "_RELAUNCH_POLL_S", 0.01)
        monkeypatch.setattr(routes, "_RELAUNCH_WAIT_S", 0.05)
        monkeypatch.setattr(routes, "_supervisor_running", lambda gid: True)
        cfg = _seed()
        verdict = asyncio.run(routes._relaunch_when_released(
            _GRAPH_A, nmcore._supervisor_env(_GRAPH_A, "", cfg)))
        assert "final ensure-running" in verdict
        assert [c[:2] for c in lifecycle] == [("start", _GRAPH_A)]

    def test_the_final_attempt_still_yields_to_a_later_save(
            self, cfg_dir, lifecycle, monkeypatch):
        import asyncio
        monkeypatch.setattr(routes, "_RELAUNCH_POLL_S", 0.01)
        monkeypatch.setattr(routes, "_RELAUNCH_WAIT_S", 0.05)
        monkeypatch.setattr(routes, "_supervisor_running", lambda gid: True)
        cfg = _seed(account_id=_ACCT_A)
        stale = nmcore._supervisor_env(_GRAPH_A, "", dict(cfg, account_id=_ACCT_B))
        verdict = asyncio.run(routes._relaunch_when_released(_GRAPH_A, stale))
        assert verdict == "superseded by a later save"
        assert lifecycle == []

    def test_the_final_attempt_does_not_launch_while_the_app_stops(
            self, cfg_dir, lifecycle, monkeypatch):
        """The deadline path skipped the stop check the
        poll loop makes, so a shutdown that began during the final sleep
        still launched a detached supervisor during teardown."""
        import asyncio
        # A zero wait sends the watcher straight to its deadline path, with
        # the app already stopping: deterministic, no timing race.
        monkeypatch.setattr(routes, "_RELAUNCH_POLL_S", 0)
        monkeypatch.setattr(routes, "_RELAUNCH_WAIT_S", 0)
        cfg = _seed()
        env = nmcore._supervisor_env(_GRAPH_A, "", cfg)
        monkeypatch.setattr(routes, "_supervisor_running", lambda gid: True)
        monkeypatch.setattr(routes.lifecycle, "stop_requested", lambda: True)
        verdict = asyncio.run(routes._relaunch_when_released(_GRAPH_A, env))
        assert verdict == "app stopping"
        assert lifecycle == []

    @pytest.mark.parametrize("released", [True, False])
    def test_config_reads_run_off_the_event_loop(self, cfg_dir, lifecycle,
                                                 monkeypatch, released):
        """load_config and _supervisor_env read disk on
        the gateway loop in both the poll path and the deadline path."""
        import asyncio
        monkeypatch.setattr(routes, "_RELAUNCH_POLL_S", 0.01)
        monkeypatch.setattr(routes, "_RELAUNCH_WAIT_S", 0.05)
        monkeypatch.setattr(routes, "_supervisor_running",
                            lambda gid: not released)
        cfg = _seed()
        env = nmcore._supervisor_env(_GRAPH_A, "", cfg)
        seen = []
        real_load, real_env = nmcore.load_config, nmcore._supervisor_env
        monkeypatch.setattr(nmcore, "load_config",
                            lambda *a, **k: seen.append(threading.get_ident())
                            or real_load(*a, **k))
        monkeypatch.setattr(nmcore, "_supervisor_env",
                            lambda *a, **k: seen.append(threading.get_ident())
                            or real_env(*a, **k))

        async def _go():
            return threading.get_ident(), await routes._relaunch_when_released(
                _GRAPH_A, env)
        loop_thread, verdict = asyncio.run(_go())
        assert [c[:2] for c in lifecycle] == [("start", _GRAPH_A)], verdict
        assert len(seen) >= 2
        assert all(t != loop_thread for t in seen), "config read on the loop thread"


class TestConfigReadersSeeTheNewValues:
    """The MCP shim (nm-kirocrew-mcp-shim) and the turn hook
    (nm-kirocrew-hook) read ``load_config()`` on every launch / call, so the
    saved file is the propagation path for them. Pin that the saved file
    carries every Maintenance field into that env."""

    def test_saved_account_graph_and_role_reach_graph_env(self, cfg_dir, lifecycle):
        _seed()
        status, _ = _put({"graph_id": _GRAPH_B, "account_id": _ACCT_B,
                          "iam_role": "ReadOnly", "aws_provider": "example-idp",
                          "aws_region": "eu-west-1"})
        assert status == 200
        env = nmcore.graph_env(nmcore.load_config())
        assert env["NEPTUNE_GRAPH_ID"] == _GRAPH_B
        assert env["NEPTUNE_MEMORY_AWS_ACCOUNT_ID"] == _ACCT_B
        assert env["NEPTUNE_MEMORY_AWS_ROLE"] == "ReadOnly"
        assert env["NEPTUNE_MEMORY_AWS_PROVIDER"] == "example-idp"
        assert env["AWS_REGION"] == "eu-west-1"

    def test_shim_and_hooks_read_config_per_launch(self):
        """Source pin: a cached cfg in either would freeze the old account
        until a gateway restart."""
        app = Path(nmcore.__file__).resolve().parent.parent
        shim = (app / "bin" / "nm-kirocrew-mcp-shim").read_text(encoding="utf-8")
        assert "nmcore.load_config()" in shim and "nmcore.graph_env(cfg)" in shim
        hook = (app / "bin" / "nm-kirocrew-hook").read_text(encoding="utf-8")
        assert "cfg = nmcore.load_config()" in hook


#: Captures the env of the supervisor ``--ensure-running`` forks, without
#: running it: ``Popen`` of anything but the ensure-running parent is
#: intercepted and its env written to $NM_FORK_CAPTURE.
_SITECUSTOMIZE = '''
import json, os, subprocess
class _Popen(subprocess.Popen):
    # A subclass, not a function: importers subscript subprocess.Popen[bytes].
    def __init__(self, argv, *a, **kw):
        if any("worker-supervisor" in str(x) for x in argv) and "--ensure-running" not in argv:
            with open(os.environ["NM_FORK_CAPTURE"], "w") as fh:
                json.dump(kw.get("env") or {}, fh)
            argv = ["true"]
            kw = {k: v for k, v in kw.items() if k != "env"}
        super().__init__(argv, *a, **kw)
subprocess.Popen = _Popen
'''


class TestEnsureRunningForkKeepsTheLauncherEnv:
    """The real ``bin/worker-supervisor --ensure-running`` code path, as a
    subprocess: every key the app's launcher (nmcore._supervisor_env) can set
    must survive the fork into the long-lived supervisor."""

    def _fork_env(self, isolate_home, tmp_path, launch_env: dict) -> dict:
        py = _supervisor_python()
        if not py:
            pytest.skip("no interpreter with the supervisor's deps (mcp)")
        site = tmp_path / "site"
        site.mkdir()
        (site / "sitecustomize.py").write_text(_SITECUSTOMIZE, encoding="utf-8")
        capture = tmp_path / "fork-env.json"
        env = dict(launch_env)
        env.update({
            "HOME": str(isolate_home),
            "PYTHONPATH": f"{site}{os.pathsep}{REPO_ROOT}",
            "NM_FORK_CAPTURE": str(capture),
            # Secrets the allowlist exists to keep out of a long-lived process.
            "AWS_SECRET_ACCESS_KEY": "must-not-leak",
            "AWS_SESSION_TOKEN": "must-not-leak",
        })
        proc = subprocess.run([py, str(SUPERVISOR), "--ensure-running"],
                              env=env, capture_output=True, text=True, timeout=120)
        assert proc.returncode == 0, proc.stderr
        assert capture.exists(), f"no supervisor was forked: {proc.stderr}"
        return json.loads(capture.read_text(encoding="utf-8"))

    def test_every_launcher_key_survives(self, isolate_home, tmp_path, monkeypatch):
        monkeypatch.setattr(nmcore, "_in_credential_sandbox", lambda: False)
        cfg = _cfg(graph_id=_GRAPH_A, account_id=_ACCT_B, iam_role="Admin",
                   aws_provider="example-idp", aws_profile="neptune-memory",
                   aws_region="us-east-1", episode_storage="both",
                   s3_bucket="my-bucket")
        launch = nmcore._supervisor_env(_GRAPH_A, "", cfg)
        forked = self._fork_env(isolate_home, tmp_path, launch)
        # HOME is the test's isolated one; an EMPTY launcher value is dropped
        # by design (USER is empty in a Fargate container).
        dropped = {k: v for k, v in launch.items() if v and forked.get(k) != v
                   and k not in ("HOME",)}
        assert not dropped, f"--ensure-running dropped launcher vars: {sorted(dropped)}"
        assert forked["NEPTUNE_MEMORY_AWS_ACCOUNT_ID"] == _ACCT_B
        assert forked["NEPTUNE_MEMORY_AWS_ROLE"] == "Admin"
        assert forked["NEPTUNE_GRAPH_ID"] == _GRAPH_A

    def test_secrets_never_ride_into_the_fork(self, isolate_home, tmp_path):
        forked = self._fork_env(isolate_home, tmp_path,
                                nmcore._supervisor_env(_GRAPH_A, "", _cfg()))
        assert "AWS_SECRET_ACCESS_KEY" not in forked
        assert "AWS_SESSION_TOKEN" not in forked


class TestForkEnvRegionPrecedence:
    """AWS_REGION wins in the fork; AWS_DEFAULT_REGION alone is kept."""

    def _fork_env_fn(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("_nm_ws_fork", str(SUPERVISOR))
        spec = importlib.util.spec_from_loader("_nm_ws_fork", loader)
        mod = importlib.util.module_from_spec(spec)
        try:
            loader.exec_module(mod)
        except ImportError as exc:  # the supervisor imports mcp at top level
            pytest.skip(f"supervisor deps unavailable: {exc}")
        return mod._fork_env

    def test_both_set_keeps_only_aws_region(self):
        env = self._fork_env_fn()({"AWS_REGION": "us-east-1", "AWS_DEFAULT_REGION": "us-west-2",
                                   "NEPTUNE_GRAPH_ID": _GRAPH_A})
        assert env["AWS_REGION"] == "us-east-1" and "AWS_DEFAULT_REGION" not in env

    def test_default_region_alone_is_kept(self):
        env = self._fork_env_fn()({"AWS_DEFAULT_REGION": "us-west-2"})
        assert env == {"AWS_DEFAULT_REGION": "us-west-2"}


# ============================================================================
# on_shutdown stops the supervisor on a switch-off, not on a restart
# ============================================================================


class TestASwitchOffStopsTheSupervisor:
    """The gateway runs ``on_shutdown`` on disable, trust revocation, a
    cross-process disable, a gateway restart and an update's reload. The first
    three switch the app off and must stop the configured graph's supervisor
    (the official registry's "disabling the app stops all background work");
    the last two must leave it running, or every restart takes the async plane
    down until something re-arms it."""

    @pytest.fixture
    def stops(self, cfg_dir, monkeypatch):
        calls: list[tuple] = []
        monkeypatch.setattr(hooks, "unwire",
                            lambda **k: {"ok": True, "hooks_removed": 2, "mcp_removed": True})
        monkeypatch.setattr(nmcore, "stop_supervisor",
                            lambda gid, *a, **k: calls.append((gid, k))
                            or {"ok": True, "stopped": True, "detail": "stopped"})
        # raising=False: the same tests run against code without the helper,
        # and fail there on the assertions rather than in this fixture.
        monkeypatch.setattr(hooks, "_app_still_enabled", lambda: True, raising=False)
        _seed()
        hooks.clear_stop()
        return calls

    def test_a_disable_stops_the_configured_graphs_supervisor(self, stops):
        hooks.signal_stop("app neptune-memory disabled")
        assert hooks.on_shutdown(object()) is True
        assert stops == [(_GRAPH_A, {"timeout_s": hooks._DISABLE_STOP_WAIT_S})]

    def test_a_disable_from_another_process_stops_it_too(self, stops, monkeypatch):
        """`kirocrew app disable` writes the metadata only; the reconciler then
        runs on_shutdown with no stop signal, and the app reads as disabled."""
        monkeypatch.setattr(hooks, "_app_still_enabled", lambda: False)
        assert hooks.on_shutdown(object()) is True
        assert [gid for gid, _ in stops] == [_GRAPH_A]

    def test_a_gateway_restart_or_an_update_reload_keeps_it(self, stops):
        assert hooks.on_shutdown(object()) is True
        assert stops == []

    def test_an_unknown_enabled_state_without_a_signal_keeps_it(self, stops, monkeypatch):
        monkeypatch.setattr(hooks, "_app_still_enabled", lambda: None)
        assert hooks.on_shutdown(object()) is True
        assert stops == []

    def test_no_graph_means_nothing_to_stop(self, stops):
        assert nmcore.save_config(_cfg(graph_id=""))
        hooks.signal_stop("app neptune-memory disabled")
        assert hooks.on_shutdown(object()) is True
        assert stops == []

    def test_a_failing_stop_never_fails_the_hook(self, stops, monkeypatch):
        def boom(*a, **k):
            raise OSError("signal refused")

        monkeypatch.setattr(nmcore, "stop_supervisor", boom)
        hooks.signal_stop("app neptune-memory disabled")
        assert hooks.on_shutdown(object()) is True
        assert hooks._stop_app_supervisor("x")["ok"] is False

    def test_the_hook_logs_what_happened_to_the_supervisor(self, stops):
        lines: list[str] = []

        class _Log:
            def info(self, fmt, *args):
                lines.append(fmt % args)

        class _Ctx:
            logger = _Log()

        hooks.signal_stop("app neptune-memory disabled")
        hooks.on_shutdown(_Ctx())
        assert lines == ["neptune-memory: unwired 2 hooks, mcp=True, supervisor=stopped"]

    def test_the_enabled_state_is_kirocrews_own_record(self, monkeypatch):
        seen: list[str] = []
        manager = _types.ModuleType("kiro_crew.apps.manager")
        manager.is_app_enabled = lambda name: seen.append(name) or False
        monkeypatch.setitem(sys.modules, "kiro_crew", _types.ModuleType("kiro_crew"))
        monkeypatch.setitem(sys.modules, "kiro_crew.apps", _types.ModuleType("kiro_crew.apps"))
        monkeypatch.setitem(sys.modules, "kiro_crew.apps.manager", manager)
        assert hooks._app_still_enabled() is False
        assert seen == [nmcore.APP_NAME]

    def test_without_kirocrew_the_enabled_state_is_unknown(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "kiro_crew.apps.manager", None)
        assert hooks._app_still_enabled() is None

    def test_a_disable_sigterms_the_real_supervisor_process(self, cfg_dir, monkeypatch):
        """End to end through the real stop_supervisor: a live process whose
        command line names worker-supervisor (read from /proc on Linux, ps on
        macOS) is signalled and observed dead."""
        monkeypatch.setattr(hooks, "unwire", lambda **k: {"ok": True})
        monkeypatch.setattr(hooks, "_app_still_enabled", lambda: True, raising=False)
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)",
                                 "worker-supervisor"])
        reaper = threading.Thread(target=proc.wait, daemon=True)  # no zombie for kill(pid, 0)
        reaper.start()
        try:
            _seed()
            _write_lock(_partition(_GRAPH_A), pid=proc.pid)
            hooks.signal_stop("app neptune-memory disabled")
            assert hooks.on_shutdown(object()) is True
            reaper.join(timeout=5)
            assert proc.poll() == -15, "SIGTERM must have been delivered"
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            hooks.clear_stop()



class TestPutConfigLegacyRegion:
    """The page shows an undecided legacy us-west-2 as empty and sends the
    whole form back, so a save must not decide the region by accident."""

    def _legacy(self, cfg_dir):
        nmcore.write_json(cfg_dir / "config.json",
                          {"graph_id": _GRAPH_A, "aws_profile": "neptune-memory",
                           "aws_region": "us-west-2"})

    def test_an_untouched_field_leaves_it_pending(self, cfg_dir, lifecycle):
        self._legacy(cfg_dir)
        status, body = _put({"aws_region": "", "graph_id": _GRAPH_A})
        assert status == 200
        assert body["config"]["aws_region"] == ""
        assert nmcore.legacy_region_pending(nmcore.load_config())

    @pytest.mark.parametrize("typed", ["eu-west-1", "us-west-2"])
    def test_typing_a_region_decides_it(self, cfg_dir, lifecycle, typed):
        """us-west-2 too: a user whose graph really is
        there must be able to say so when the probe cannot decide."""
        self._legacy(cfg_dir)
        status, body = _put({"aws_region": typed})
        assert status == 200
        cfg = nmcore.load_config()
        assert cfg["aws_region"] == typed
        assert cfg["config_schema"] == nmcore.CONFIG_SCHEMA
        assert not nmcore.legacy_region_pending(cfg)
        assert body["config"]["aws_region"] == typed
        assert nmcore.configured_region(cfg) == typed

    @pytest.mark.parametrize("schema", [1, nmcore.CONFIG_SCHEMA])
    def test_a_typed_region_does_not_pin_the_backfill_model(self, cfg_dir, lifecycle, schema):
        """ only the migration copies the old US region into
        construer_region (nmcore._keep_construer_region). A region changed in
        Settings is the user's own change: with construer_region empty the
        backfill model follows the graph's region, as the Settings help says."""
        from neptune_memory.backfill import construer_select

        nmcore.write_json(cfg_dir / "config.json",
                          {"graph_id": _GRAPH_A, "aws_profile": "neptune-memory",
                           "aws_region": "us-west-2", "config_schema": schema,
                           "construer_model_id": "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
                           "construer_account": "123456789012"})
        status, _ = _put({"aws_region": "us-east-1"})
        assert status == 200
        raw = json.loads((cfg_dir / "config.json").read_text(encoding="utf-8"))
        assert raw["aws_region"] == "us-east-1"
        assert not raw.get("construer_region")
        assert construer_select.construer_region(raw) == "us-east-1"


class TestRegionMismatchWarning:
    """ with no region chosen the app's sessions use
    us-east-1, while a checkout set up with ``bin/setup --region eu-west-1``
    keeps eu-west-1 for CLI use. The Settings page says so under the region
    field; the sentence comes from ``nmcore.region_mismatch`` via /status."""

    def _agent_config(self, root, graph_id, env):
        agents = root / ".kiro" / "agents"
        agents.mkdir(parents=True, exist_ok=True)
        (agents / "NeptuneMemory.json").write_text(json.dumps(
            {"mcpServers": {"neptune-memory": {"env": {"NEPTUNE_GRAPH_ID": graph_id, **env}}}}),
            encoding="utf-8")

    @pytest.fixture
    def checkout(self, tmp_path, monkeypatch):
        root = tmp_path / "checkout"
        monkeypatch.setattr(nmcore, "checkout_candidates", lambda cfg: (str(root),))
        monkeypatch.setenv("HOME", str(tmp_path / "home"))  # no real ~/.kiro/agents
        return root

    def test_no_region_chosen_and_a_checkout_in_another_region(self, checkout):
        self._agent_config(checkout, _GRAPH_A, {"NEPTUNE_GRAPH_REGION": "eu-west-1"})
        got = nmcore.region_mismatch({"graph_id": _GRAPH_A, "aws_region": "", "config_schema": 2})
        assert (got["app_region"], got["chosen"], got["agent_regions"]) == (
            "us-east-1", False, ["eu-west-1"])
        assert "no region is chosen here" in got["message"]
        assert "eu-west-1" in got["message"] and "us-east-1" in got["message"]

    def test_a_chosen_region_that_differs_names_update_code(self, checkout):
        self._agent_config(checkout, _GRAPH_A, {"NEPTUNE_GRAPH_REGION": "eu-west-1"})
        got = nmcore.region_mismatch({"graph_id": _GRAPH_A, "aws_region": "us-west-2",
                                      "config_schema": 2})
        assert (got["app_region"], got["chosen"], got["agent_regions"]) == (
            "us-west-2", True, ["eu-west-1"])
        assert "Update code" in got["message"] and "us-west-2" in got["message"]

    def test_an_undecided_legacy_region_counts_as_none_chosen(self, checkout):
        """The app does not use a schema-1 region until the migration settles it."""
        self._agent_config(checkout, _GRAPH_A, {"NEPTUNE_GRAPH_REGION": "eu-west-1"})
        got = nmcore.region_mismatch({"graph_id": _GRAPH_A, "aws_region": "us-west-2",
                                      "config_schema": 1})
        assert (got["app_region"], got["chosen"]) == ("us-east-1", False)

    @pytest.mark.parametrize("cfg, env, graph", [
        ({"aws_region": "eu-west-1", "config_schema": 2}, {"NEPTUNE_GRAPH_REGION": "eu-west-1"}, _GRAPH_A),
        ({"aws_region": "", "config_schema": 2}, {"NEPTUNE_GRAPH_REGION": "us-east-1"}, _GRAPH_A),
        ({"aws_region": "", "config_schema": 2}, {}, _GRAPH_A),                  # names no region
        ({"aws_region": "", "config_schema": 2}, {"AWS_REGION": "eu-west-1"}, _GRAPH_A),   # never read
        ({"aws_region": "", "config_schema": 2}, {"NEPTUNE_GRAPH_REGION": "eu-west-1"}, _GRAPH_B),
    ])
    def test_no_warning_when_they_agree_or_nothing_is_named(self, checkout, cfg, env, graph):
        """The last case: a config for another graph says nothing about this one."""
        self._agent_config(checkout, graph, env)
        assert nmcore.region_mismatch({"graph_id": _GRAPH_A, **cfg}) == {}

    def test_no_graph_no_warning(self, checkout):
        self._agent_config(checkout, _GRAPH_A, {"NEPTUNE_GRAPH_REGION": "eu-west-1"})
        assert nmcore.region_mismatch({"graph_id": "", "aws_region": ""}) == {}

    def test_a_broken_lookup_never_fails_the_poll(self, monkeypatch):
        def boom(cfg):
            raise RuntimeError("x")

        monkeypatch.setattr(nmcore, "_agent_config_regions", boom)
        monkeypatch.setattr(nmcore, "log", lambda msg: None)
        assert nmcore.region_mismatch({"graph_id": _GRAPH_A, "aws_region": ""}) == {}

    @pytest.mark.parametrize("agent_region, want", [("eu-west-1", True), ("us-east-1", False)])
    def test_the_status_route_carries_it(self, cfg_dir, checkout, monkeypatch, agent_region, want):
        import asyncio
        import types

        _seed(aws_region="")
        self._agent_config(checkout, _GRAPH_A, {"NEPTUNE_GRAPH_REGION": agent_region})
        monkeypatch.setattr(routes.backfill_notify, "ensure", lambda *a, **k: True)
        monkeypatch.setattr(routes.backfill_notify, "state_of", lambda app: None)
        monkeypatch.setattr(nmcore, "doctor", lambda cfg: {"ok": True, "checks": []})
        monkeypatch.setattr(nmcore, "checkout_freshness", lambda *a, **k: None)
        req = types.SimpleNamespace(query={}, app=None)
        body = json.loads(asyncio.run(routes.get_status(req, None)).text)
        assert bool(body["region_mismatch"]) is want
        if want:
            assert body["region_mismatch"]["agent_regions"] == ["eu-west-1"]
            assert body["region_mismatch"]["message"]
