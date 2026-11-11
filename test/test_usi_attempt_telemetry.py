#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""T-PROV-07: every attempt is in telemetry (USI v10 design 3c, 'Attempt' row).

Stubbed graph, captured EMF stream (the real telemetry.emit writes to stderr;
the JSONL sink is disabled). Forces one launched run plus each claim abort
(AgentBusy, NoSlot, LockLost) and a launch failure, and checks: exactly one
TaskAttempt event per attempt carrying the task id and the outcome, no task
content, and no run Session written by the aborted attempts.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import neptune_memory.telemetry as _telemetry  # noqa: E402
import neptune_memory.live_dispatch as _ld  # noqa: E402
from _supervisor_stubs import _sup  # noqa: E402  (stub-loaded supervisor)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    for k in ("NEPTUNE_GRAPH_ID", "AWS_PROFILE", "AWS_ACCESS_KEY_ID",
              "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEPTUNE_MEMORY_TELEMETRY_DIR", str(tmp_path / "telem"))
    monkeypatch.setattr(_telemetry, "_write_jsonl", lambda line: None)


def _attempts(capsys):
    out = []
    for line in capsys.readouterr().err.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("Tool") == "TaskAttempt":
            out.append(rec)
    return out


def _assert_event(rec, task_short, kind, outcome):
    assert rec["Component"] == "supervisor"
    assert rec["task_id"] == task_short
    assert rec["attempt_kind"] == kind
    assert rec["attempt_outcome"] == outcome
    for forbidden in ("description", "title", "outcome", "task_text"):
        assert forbidden not in rec, f"content field {forbidden} leaked"


# ── Supervisor: anonymous launch and launch failure ──────────────────

def _dispatch_one(task_iri, launch):
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        for d in ("pending", "active", "pid"):
            (root / d).mkdir()
        (root / "pending" / task_iri.replace("/", "_")).touch()
        link = mock.MagicMock()
        with (
            mock.patch.object(_sup, "_dispatch_root", return_value=root),
            mock.patch.object(_sup, "decode_task_iri",
                              side_effect=lambda f: f.replace("_", "/")),
            mock.patch.object(_sup, "split_entry",  # 2.39.11 entry names
                              side_effect=lambda f: (f.replace("_", "/"), 0)),
            mock.patch.object(_sup, "_get_task_assignment", return_value=None),
            mock.patch.object(_sup, "Claim", return_value=json.dumps(
                {"status": "claimed", "session_id": "s-run000000001"})),
            mock.patch.object(_sup, "_get_task_status",
                              return_value=_sup.STATUS_ACTIVE),
            mock.patch.object(_sup, "_get_task_state", return_value=(_sup.STATUS_ACTIVE, 0)),
            mock.patch.object(_sup, "accept", return_value=True),
            mock.patch.object(_sup, "_launch_worker", side_effect=launch),
            mock.patch.object(_sup, "create_pid"),
            mock.patch.object(_sup, "_log"),
            mock.patch("time.sleep"),
        ):
            _sup.phase_dispatch(max_workers=4, worker_agent="NeptuneMemory",
                                worker_options="", worker_mode="kiro")
        return link


def test_prov07_supervisor_launched(capsys):
    _dispatch_one("task/T-0000800c", lambda *a, **k: 4242)
    ev = _attempts(capsys)
    assert len(ev) == 1, ev
    _assert_event(ev[0], "T-0000800c", "anonymous", "launched")
    assert ev[0]["run_session_id"] == "s-run000000001"
    assert ev[0]["Status"] == "success"


def test_prov07_supervisor_launch_failure(capsys):
    def _boom(*a, **k):
        raise OSError("exec failed")
    _dispatch_one("task/T-0000800d", _boom)
    ev = _attempts(capsys)
    assert len(ev) == 1, ev
    _assert_event(ev[0], "T-0000800d", "anonymous", "launch_failed")


# ── Named dispatch arm: launched / AgentBusy / NoSlot ───────────────

def _execute_live(task_id, rc):
    dr = subprocess.CompletedProcess(args=[], returncode=rc,
                                     stdout="", stderr="x")
    graph_query = mock.MagicMock(return_value='{"results": []}')
    with (
        mock.patch.object(_ld, "_run_dispatch_script", return_value=dr),
        mock.patch.object(_ld, "_build_dispatch_env", return_value={}),
        mock.patch.object(_ld, "TaskUpdate", mock.MagicMock()),
        mock.patch.object(_ld, "TaskGet", mock.MagicMock()),
        mock.patch.object(_ld, "GraphQuery", graph_query),
        # rc=0 path: stop right after the attempt is recorded
        mock.patch.object(_ld, "_parse_staging_info",
                          side_effect=StopIteration("engaged")),
    ):
        try:
            _ld._execute_live(task_id, "agent-x", "/nonexistent", "/tmp",
                              run_session_id="s-agent0000001")
        except StopIteration:
            pass
    return graph_query


@pytest.mark.parametrize("rc,outcome", [
    (0, "launched"),
    (4, "agent_busy"), (5, "agent_busy"), (6, "agent_busy"),
    (2, "no_slot"),
    (1, "launch_failed"),
])
def test_prov07_named_outcomes(capsys, rc, outcome):
    gq = _execute_live("task/T-0000801e", rc)
    ev = _attempts(capsys)
    assert len(ev) == 1, ev
    _assert_event(ev[0], "T-0000801e", "named", outcome)
    assert ev[0]["run_session_id"] == "s-agent0000001"
    if outcome != "launched":
        gq.assert_not_called()  # aborts write nothing beyond the blocked status


def test_prov07_supervisor_named_launch_emits_nothing(capsys):
    """A named task's supervisor launch is not the attempt outcome (no double count)."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        for d in ("pending", "active", "pid"):
            (root / d).mkdir()
        (root / "pending" / "task_T-cccc0001").touch()
        with (
            mock.patch.object(_sup, "_dispatch_root", return_value=root),
            mock.patch.object(_sup, "decode_task_iri",
                              side_effect=lambda f: f.replace("_", "/")),
            mock.patch.object(_sup, "split_entry",  # 2.39.11 entry names
                              side_effect=lambda f: (f.replace("_", "/"), 0)),
            mock.patch.object(_sup, "_get_task_assignment", return_value="agent/A-1"),
            mock.patch.object(_sup, "_lookup_named_session",
                              return_value=("s-agent0000001", "")),
            mock.patch.object(_sup, "Claim", return_value=json.dumps(
                {"status": "claimed", "session_id": "s-agent0000001"})),
            mock.patch.object(_sup, "_get_task_status",
                              return_value=_sup.STATUS_ACTIVE),
            mock.patch.object(_sup, "_get_task_state", return_value=(_sup.STATUS_ACTIVE, 0)),
            mock.patch.object(_sup, "accept", return_value=True),
            mock.patch.object(_sup, "_launch_worker", return_value=77),
            mock.patch.object(_sup, "create_pid"),
            mock.patch.object(_sup, "_log"),
            mock.patch("time.sleep"),
        ):
            _sup.phase_dispatch(max_workers=4, worker_agent="NeptuneMemory",
                                worker_options="", worker_mode="kiro")
    assert _attempts(capsys) == []


# ── Supervisor: LockLost (worker died holding a slot, pre-engagement) ─

@pytest.mark.parametrize("phase,expect", [
    ("pre_break", 1), ("breaking", 1), ("pane_created", 1), ("active", 0),
])
def test_prov07_lock_lost(capsys, tmp_path, phase, expect):
    slot_dir = tmp_path / "slot-0"
    slot_dir.mkdir()
    (slot_dir / "info").write_text(
        f"WORKER_PID=999999\nLABEL=agent-x\nTASK_ID=T-00008022\n"
        f"PANE_ID=%1\nPHASE={phase}\n")
    import neptune_memory.dispatch as _disp
    link = mock.MagicMock()
    sb = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
    with (
        mock.patch.object(_disp, "staging_slot_dir", lambda s: slot_dir),
        mock.patch.object(_disp, "STAGING_POOL_SIZE", 1),
        mock.patch("os.kill", side_effect=ProcessLookupError),
        mock.patch.object(_sup, "TaskUpdate", mock.MagicMock()),
        mock.patch.object(_sup, "_get_task_status",
                          return_value=_sup.STATUS_ACTIVE),
        mock.patch.object(_sup, "_log"),
        mock.patch.object(_sup, "unlink_pid"),
        mock.patch.object(_sup, "unlink_active"),
        mock.patch("subprocess.run", return_value=sb),
        mock.patch("neptune_memory.graph._link_session_to_task", link),
    ):
        _sup.phase_reap_staging()
    ev = _attempts(capsys)
    assert len(ev) == expect, ev
    if expect:
        _assert_event(ev[0], "T-00008022", "named", "lock_lost")
        assert "run_session_id" not in ev[0]
    link.assert_not_called()  # an aborted attempt writes no run Session


# ── G10 fixes: one event per attempt on every claim exit ──────────────

import neptune_memory.attempt_telemetry as _at  # noqa: E402


def test_lock_lost_best_effort_when_swap_back_fails(capsys, tmp_path):
    """Swap-back rc=2 keeps the slot; best-effort (design v10.2): the next
    tick may emit again, and no marker file is written anywhere."""
    slot_dir = tmp_path / "slot-0"
    slot_dir.mkdir()
    (slot_dir / "info").write_text(
        "WORKER_PID=999999\nLABEL=agent-x\nTASK_ID=T-00008023\n"
        "PANE_ID=%1\nPHASE=breaking\n")
    import neptune_memory.dispatch as _disp
    sb = subprocess.CompletedProcess(args=[], returncode=2, stdout="", stderr="")
    with (
        mock.patch.object(_disp, "staging_slot_dir", lambda s: slot_dir),
        mock.patch.object(_disp, "STAGING_POOL_SIZE", 1),
        mock.patch("os.kill", side_effect=ProcessLookupError),
        mock.patch.object(_sup, "TaskUpdate", mock.MagicMock()),
        mock.patch.object(_sup, "_get_task_status", return_value=_sup.STATUS_ACTIVE),
        mock.patch.object(_sup, "_get_task_state", return_value=(_sup.STATUS_ACTIVE, 0)),
        mock.patch.object(_sup, "_log"),
        mock.patch.object(_sup, "unlink_pid"),
        mock.patch.object(_sup, "unlink_active"),
        mock.patch("subprocess.run", return_value=sb),
    ):
        _sup.phase_reap_staging()
        _sup.phase_reap_staging()
    assert slot_dir.exists()  # slot kept for retry
    assert sorted(p.name for p in slot_dir.iterdir()) == ["info"]  # no marker
    ev = _attempts(capsys)
    assert 1 <= len(ev) <= 2, ev
    for e in ev:
        _assert_event(e, "T-00008023", "named", "lock_lost")


def _dispatch_with(capsys, status=None, accept=True, status_exc=None, assigned=None):
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        for d in ("pending", "active", "pid"):
            (root / d).mkdir()
        (root / "pending" / "task_T-00008028").touch()
        launch = mock.MagicMock(return_value=5)
        unlink = mock.MagicMock()
        st = mock.MagicMock(side_effect=status_exc) if status_exc else \
            mock.MagicMock(return_value=status or _sup.STATUS_ACTIVE)
        with (
            mock.patch.object(_sup, "_dispatch_root", return_value=root),
            mock.patch.object(_sup, "decode_task_iri",
                              side_effect=lambda f: f.replace("_", "/")),
            mock.patch.object(_sup, "split_entry",  # 2.39.11 entry names
                              side_effect=lambda f: (f.replace("_", "/"), 0)),
            mock.patch.object(_sup, "_get_task_assignment", return_value=assigned),
            mock.patch.object(_sup, "_lookup_named_session", return_value=("s-agent0000001", "")),
            mock.patch.object(_sup, "Claim", return_value=json.dumps(
                {"status": "claimed", "session_id": "s-run000000009"})),
            mock.patch.object(_sup, "_get_task_status", st),
            mock.patch.object(_sup, "_get_task_state",  # 2.39.11: (status, gen)
                              side_effect=lambda *a: (st(*a), 0)),
            mock.patch.object(_sup, "accept", return_value=accept),
            mock.patch.object(_sup, "unlink_pending", unlink),
            mock.patch.object(_sup, "_launch_worker", launch),
            mock.patch.object(_sup, "create_pid"),
            mock.patch.object(_sup, "_log"),
            mock.patch.object(_sup, "_telem"),
            mock.patch("time.sleep"),
        ):
            _sup.phase_dispatch(max_workers=4, worker_agent="NeptuneMemory",
                                worker_options="", worker_mode="kiro")
        return launch


@pytest.mark.parametrize("kw", [
    {"status": "http://aws.amazon.com/neptune/memory/vocab#status-superseded"},  # cancel race
    {"accept": False},                                                         # accept fails
    {"status_exc": RuntimeError("graph down")},                                # exception after claim
])
def test_g10_m3_claim_aborts_emit_once(capsys, kw):
    launch = _dispatch_with(capsys, **kw)
    launch.assert_not_called()
    ev = _attempts(capsys)
    assert len(ev) == 1, ev
    _assert_event(ev[0], "T-00008028", "anonymous", "launch_failed")
    assert ev[0]["run_session_id"] == "s-run000000009"


def _reap_dead(capsys, assigned, tmp_path):
    """phase_reap of one dead worker; returns (events, unlink_pid, unlink_active)."""
    root = tmp_path / "dispatch"
    (root / "active").mkdir(parents=True)
    (root / "active" / "task_T-0000802a").touch()
    up, ua = mock.MagicMock(), mock.MagicMock()
    with (
        mock.patch.object(_sup, "_dispatch_root", return_value=root),
        mock.patch.object(_sup, "decode_task_iri",
                          side_effect=lambda f: f.replace("_", "/")),
        mock.patch.object(_sup, "split_entry",  # 2.39.11 entry names
                          side_effect=lambda f: (f.replace("_", "/"), 0)),
        mock.patch.object(_sup, "_get_task_status", return_value=_sup.STATUS_ACTIVE),
        mock.patch.object(_sup, "_get_task_state", return_value=(_sup.STATUS_ACTIVE, 0)),
        mock.patch.object(_sup, "find_pid", return_value=(4321, "/x")),
        mock.patch.object(_sup, "_try_waitpid", return_value=True),
        mock.patch.object(_sup, "_get_task_assignment", return_value=assigned),
        mock.patch.object(_sup, "TaskUpdate", mock.MagicMock()),
        mock.patch.object(_sup, "unlink_pid", up),
        mock.patch.object(_sup, "unlink_active", ua),
        mock.patch.object(_sup, "_log"),
        mock.patch.object(_sup, "_telem"),
    ):
        _sup.phase_reap()
    return _attempts(capsys), up, ua


@pytest.mark.parametrize("assigned", ["agent/A-1", None])
def test_reap_emits_no_attempt_and_cleans_mainline(capsys, tmp_path, assigned):
    """Best-effort telemetry: phase_reap emits no attempt (lock_lost is
    emitted only by phase_reap_staging, at the behaviour), and its cleanup
    is mainline's: this worker's pid, then this generation's active entry."""
    ev, up, ua = _reap_dead(capsys, assigned, tmp_path)
    assert ev == []
    up.assert_called_once_with("task/T-0000802a", 4321)
    ua.assert_called_once_with("task/T-0000802a", 0)


def test_dispatch_helpers_resolve_their_subprocess_annotations(tmp_path):
    """T174 part 1: ``_run_dispatch_script`` and ``_handle_dispatch_exit_code``
    annotate ``subprocess.CompletedProcess``, but live_dispatch imported the
    module only as ``_sp`` (ruff F821), so evaluating the annotations raised
    NameError. Resolve them, then run the launch path with a real script and
    check it returns what the annotation names."""
    import typing

    run_hints = typing.get_type_hints(_ld._run_dispatch_script)
    assert run_hints["return"] == (subprocess.CompletedProcess | None)
    handle_hints = typing.get_type_hints(_ld._handle_dispatch_exit_code)
    assert handle_hints["dr"] is subprocess.CompletedProcess

    script = tmp_path / "tmux-dispatch-task"
    script.write_text("#!/bin/sh\necho \"LABEL=$2\"\nexit 0\n")
    script.chmod(0o755)
    dr = _ld._run_dispatch_script(str(script), "agent-a", "task/T-0000174a",
                                  str(tmp_path), False, dict(os.environ))
    assert isinstance(dr, subprocess.CompletedProcess)
    assert dr.returncode == 0 and "LABEL=agent-a" in dr.stdout
    with mock.patch.object(_ld, "TaskUpdate") as tu:
        assert _ld._handle_dispatch_exit_code(dr, "task/T-0000174a", "agent-a") is True
    tu.assert_not_called()


def test_attempt_marker_api_removed():
    """Design v10.2: no on-disk attempt markers."""
    for name in ("mark_attempt_emitted", "attempt_emitted",
                 "clear_attempt_marker", "sweep_attempt_markers", "_marker_path"):
        assert not hasattr(_at, name), name
    assert not hasattr(_sup, "_release")
    assert not hasattr(_sup, "_sweep_attempt_markers")
    repo = Path(__file__).resolve().parent.parent
    for f in ("bin/worker-loop", "bin/worker-supervisor",
              "neptune_memory/live_dispatch.py"):
        src = (repo / f).read_text()
        for name in ("mark_attempt_emitted", "attempt_emitted", "attempt_marker"):
            assert name not in src, (f, name)


@pytest.mark.parametrize("outcome,status", [
    ("launched", "success"), ("agent_busy", "success"), ("no_slot", "success"),
    ("launch_failed", "error"), ("lock_lost", "error")])
def test_attempt_status_backpressure_is_not_error(outcome, status):
    """AutoSDE r11: agent_busy / no_slot are backpressure (success), matching
    WorkerEnd; only launch_failed and lock_lost are Status=error."""
    from neptune_memory import attempt_telemetry as at
    seen = []
    with mock.patch.object(_telemetry, "emit", lambda *a, **k: seen.append(a)):
        at.emit_attempt("task/T-00000001", "named", outcome)
    assert seen and seen[0][2] == status, seen


def test_supervisor_cleanup_never_moves_or_removes_run_dirs(capsys, tmp_path, monkeypatch):
    """USI v10.2 3a / decision row 27: a dead worker's session-named run dir
    under its date/hour bucket survives the supervisor's reap and reconcile
    cleanup unchanged (the supervisor neither moves nor reads run dirs)."""
    import neptune_memory.dispatch as _disp
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    d, fd = _disp.create_run_dir("task/T-0000802a", "s-0123456789ab")
    (d / "output.log").write_text("trace")
    (d / "outcome.json").write_text("{}")
    os.close(fd)                                   # worker-loop is dead
    before = sorted(p.name for p in d.iterdir())
    _reap_dead(capsys, None, tmp_path)             # phase_reap
    root = tmp_path / "dispatch2"
    (root / "active").mkdir(parents=True)
    (root / "active" / "task_T-0000802a").touch()
    with (
        mock.patch.object(_sup, "_dispatch_root", return_value=root),
        mock.patch.object(_sup, "decode_task_iri",
                          side_effect=lambda f: f.replace("_", "/")),
        mock.patch.object(_sup, "split_entry",
                          side_effect=lambda f: (f.replace("_", "/"), 0)),
        mock.patch.object(_sup, "_get_task_status", return_value=_sup.STATUS_DONE),
        mock.patch.object(_sup, "_get_task_state", return_value=(_sup.STATUS_DONE, 0)),
        mock.patch.object(_sup, "find_pid", return_value=None),
        mock.patch.object(_sup, "unlink_pid"),
        mock.patch.object(_sup, "unlink_active"),
        mock.patch.object(_sup, "_log"),
    ):
        _sup.phase_reconcile()
    assert d.is_dir()
    assert sorted(p.name for p in d.iterdir()) == before
    assert _disp.find_run_dirs("task/T-0000802a") == [d]
