#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""USI M2: the already_claimed relaunch fails closed.

Crash recovery (Claim committed, supervisor died before the rename) relaunches
an anonymous task with a NEW run session (row 18). The relaunch
must not start a worker whose Session isPartOf Task edge was not written
(TaskDAGProv_v2 RunDiscoverable): on a link error or a zero-row link, no
launch, a launch_failed attempt event, and the pending file is kept so the
next tick retries. A successful link launches with that same session.

Stubbed graph and dispatch dir; no network, no real HOME.
"""
import json
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import neptune_memory.graph as _graph  # noqa: E402
import neptune_memory.telemetry as _telemetry  # noqa: E402
from _supervisor_stubs import _sup  # noqa: E402

TASK = "task/T-00008021"


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    for k in ("NEPTUNE_GRAPH_ID", "AWS_PROFILE", "AWS_ACCESS_KEY_ID",
              "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEPTUNE_MEMORY_TELEMETRY_DIR", str(tmp_path / "telem"))
    monkeypatch.setattr(_telemetry, "_write_jsonl", lambda line: None)


def _relaunch(link):
    """Run one dispatch tick on an already_claimed task; return
    (launch mock, unlink_pending mock, link mock, pending file exists)."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        for d in ("pending", "active", "pid"):
            (root / d).mkdir()
        pending = root / "pending" / TASK.replace("/", "_")
        pending.touch()
        launch = mock.MagicMock(return_value=4242)
        unlink = mock.MagicMock()
        with (
            mock.patch.object(_sup, "_dispatch_root", return_value=root),
            mock.patch.object(_sup, "split_entry",
                              side_effect=lambda f: (f.replace("_", "/"), 0)),
            mock.patch.object(_sup, "find_pid", return_value=None),
            mock.patch.object(_sup, "_get_task_assignment", return_value=None),
            mock.patch.object(_sup, "Claim", return_value=json.dumps(
                {"error": "already_claimed"})),
            mock.patch.object(_sup, "_get_task_state",
                              return_value=(_sup.STATUS_ACTIVE, 0)),
            mock.patch.object(_sup, "accept", return_value=True),
            mock.patch.object(_sup, "_launch_worker", launch),
            mock.patch.object(_sup, "unlink_pending", unlink),
            mock.patch.object(_sup, "create_pid"),
            mock.patch.object(_sup, "_log"),
            mock.patch.object(_graph, "_link_session_to_task", link),
            mock.patch("time.sleep"),
        ):
            _sup.phase_dispatch(max_workers=4, worker_agent="NeptuneMemory",
                                worker_options="", worker_mode="kiro")
        return launch, unlink, link, pending.exists()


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


@pytest.mark.parametrize("make_link", [
    lambda: mock.MagicMock(side_effect=RuntimeError("ConflictException")),
    lambda: mock.MagicMock(return_value=False),          # zero-row link (no edge)
], ids=["link-raises", "link-zero-rows"])
def test_relaunch_not_launched_when_link_fails(capsys, make_link):
    launch, unlink, link, kept = _relaunch(make_link())
    assert link.call_count == 1
    assert not launch.called, "worker launched without its run session link"
    assert not unlink.called and kept, "pending file must stay for the next tick"
    ev = _attempts(capsys)
    assert [e["attempt_outcome"] for e in ev] == ["launch_failed"], ev


def test_relaunch_launches_with_the_linked_session(capsys):
    launch, unlink, link, _ = _relaunch(mock.MagicMock(return_value=True))
    assert launch.call_count == 1
    sid_linked = link.call_args.args[0]
    sid_launched = launch.call_args.kwargs["session_id"]
    assert sid_linked.endswith("/" + sid_launched.rsplit("/", 1)[-1])
    ev = _attempts(capsys)
    assert [e["attempt_outcome"] for e in ev] == ["launched"], ev


def test_link_returns_edge_presence():
    """_link_session_to_task reports whether the edge exists afterwards."""
    with mock.patch.object(_graph, "_query_write", return_value=[{"n": 1}]):
        assert _graph._link_session_to_task("session/s-0123456789ab", TASK) is True
    with mock.patch.object(_graph, "_query_write", return_value=[{"n": 0}]):
        assert _graph._link_session_to_task("session/s-0123456789ab", TASK) is False
    with mock.patch.object(_graph, "_query_write", return_value=[]):
        assert _graph._link_session_to_task("session/s-0123456789ab", TASK) is False


def test_named_dispatch_fails_closed_when_link_writes_nothing():
    """M2 (AutoSDE r10): the named-dispatch arm of worker-loop treats a False
    _link_session_to_task (no Task matched, no edge) like an exception: it
    blocks the task instead of dispatching unlinked. Static check of the
    _dispatch_named_worker body (it has no unit harness)."""
    import re
    src = (Path(__file__).resolve().parent.parent / "bin" / "worker-loop").read_text()
    m = re.search(r"def _dispatch_named_worker\(.*?\n(.*?)(?=\ndef [a-zA-Z]|\Z)", src, re.DOTALL)
    assert m, "_dispatch_named_worker not found"
    body = m.group(1)
    link = re.search(r"if not _link_session_to_task\(.*?\):\s*\n\s*raise ", body, re.DOTALL)
    assert link, "named arm must raise (and so block) when the link returns False"
    after = body[link.end():]
    handler = after[:after.index("sys.exit(0)")]
    assert 'status="blocked"' in handler, "the link failure must block the task"
