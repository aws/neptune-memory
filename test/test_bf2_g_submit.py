# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""R8: a Submit failure is surfaced, never reported as submitted (test plan
§3.29, G, no supervisor, MIN 6; row 12.2).

G tier: runs only against the local sidecar. No worker
supervisor runs, so a queued task stays queued and its dispatch file can be
inspected. Where a case needs the decomposition to have FINISHED (the
DAG-submit step), the DECOMPOSE await is replaced in-process by a stub
decomposer that writes two backlog tasks into the run scope and marks the
DECOMPOSE task done, exactly the graph state a real decomposer leaves.
"""
import json
import re
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEST_DIR))

from _bf2 import scope as S  # noqa: E402
from _bf2.scope import local_graph, disposable_scope  # noqa: E402,F401  (fixtures)
from neptune_memory import vocab as V  # noqa: E402

MIN_COLLECTED = 6

QUEUE_FULL_RE = re.compile(r"(?i)queue (is )?full|could not (be )?queued")
NO_SUPERVISOR_RE = re.compile(r"(?i)no worker supervisor")
NO_ERROR = "reply carries no Submit error"
NO_WARNING = "reply carries no no-supervisor warning"
OVERCOUNT = "reply counts more tasks as submitted than have a dispatch file"
NO_FILE = "re-call left the decomposition task without a dispatch file"


@pytest.fixture
def no_supervisor(monkeypatch):
    from neptune_memory.dispatch import supervisor_running
    assert not supervisor_running(), "a worker supervisor holds this graph's dispatch partition"
    monkeypatch.setenv("NEPTUNE_MEMORY_DECOMPOSE_AWAIT_TIMEOUT", "1")



@pytest.fixture(autouse=True)
def _release_run_dispatch(disposable_scope):
    """Every case runs ProcedureRun; with no supervisor its queued dispatch
    files (DECOMPOSE and DAG tasks) are never consumed. Release this scope's
    pending/ entries before disposable_scope's leftover check (this fixture
    depends on it, so it tears down first; same as test_bf2_g_body.py)."""
    yield
    disposable_scope.release_dispatch()

def _proc(srv, scope_id, title="r8 proc", template_version=None):
    pid = json.loads(srv.ProcedureCreate(title, "Short body.\n", scope_id=scope_id))["id"]
    if template_version is not None:
        S._q(f"MATCH (p {{id: $p}})-[:`{V.IANA_LATEST_VER}`]->(v) "
             f"SET v.`{V.MEMORY_TEMPLATE_VER}` = $tv",
             {"p": S.full_iri(pid), "tv": template_version})
    return pid


def _gen(task_iri):
    rows = S._q(f"MATCH (t {{id: $id}}) RETURN t.`{V.MEMORY_DISPATCH_GEN}` AS g", {"id": task_iri})
    return int((rows[0]["g"] if rows else 0) or 0)


def _has_file(task_iri, *, bare_ok=False):
    from neptune_memory.dispatch import _entries, list_active_entries
    gens = {g for _i, g, _n in _entries("pending", task_iri)}
    gens |= {g for _i, g, _n in list_active_entries(task_iri)}
    # Same rule as server._dispatch_file_present: this generation's file or a
    # NEWER one counts (a re-call may have queued g+1); an older one never.
    g = _gen(task_iri)
    if g and any(x and x >= g for x in gens):
        return True
    return bare_ok and 0 in gens


def _stub_decomposer(monkeypatch, srv, n_tasks=2):
    """Replace the DECOMPOSE await: write n backlog tasks, mark DECOMPOSE done."""
    real = srv.TaskAwait
    made = []

    def fake(task_id, mode="self", timeout=300, **kw):
        if mode != "self":
            return real(task_id=task_id, mode=mode, timeout=timeout, **kw)
        dt = S.full_iri(task_id)
        run_scope = S._q(f"MATCH (t {{id: $t}})-[:`{V.DCTERMS_IS_PART_OF}`]->(s) RETURN s.id AS s",
                         {"t": dt})[0]["s"]
        for i in range(n_tasks):
            made.append(json.loads(srv.TaskCreate(f"work {i}", scope_id=run_scope))["id"])
        srv._set_status(dt, "done")
        return json.dumps({"task_id": dt, "status": "done", "outcome": "stub"})

    monkeypatch.setattr(srv, "TaskAwait", fake)
    return made


@pytest.mark.repro(mode="assert", observe="decompose_in_progress")
def test_queue_full_is_error(disposable_scope, no_supervisor, monkeypatch):
    from neptune_memory import server as srv
    pid = _proc(srv, disposable_scope.id)
    monkeypatch.setenv("NEPTUNE_DISPATCH_MAX_PENDING", "0")
    r = json.loads(srv.ProcedureRun(pid, disposable_scope.id, run_key="r8-full"))
    assert QUEUE_FULL_RE.search(str(r.get("error", ""))), f"{NO_ERROR}: {r}"
    assert r.get("status") != "submitted", r
    assert not _has_file(S.full_iri(r["decompose_task_id"]), bare_ok=True)


@pytest.mark.parametrize("supervisor", ["gen_aware", "legacy_bare"])
@pytest.mark.repro(mode="assert", observe="counts more tasks as submitted than have a dispatch file")
def test_submitted_implies_dispatch_file(disposable_scope, no_supervisor, monkeypatch, supervisor):
    from neptune_memory import dispatch as d
    from neptune_memory import server as srv
    monkeypatch.setattr(d, "supervisor_reads_gen", lambda: supervisor == "gen_aware")
    pid = _proc(srv, disposable_scope.id)
    made = _stub_decomposer(monkeypatch, srv)
    # One slot: the DECOMPOSE task's own file fills it, so both DAG Submits
    # hit a full queue.
    monkeypatch.setenv("NEPTUNE_DISPATCH_MAX_PENDING", "1")
    r = json.loads(srv.ProcedureRun(pid, disposable_scope.id, run_key=f"r8-file-{supervisor}"))
    assert r.get("dag_tasks") == len(made), r
    with_file = sum(_has_file(S.full_iri(t), bare_ok=supervisor == "legacy_bare") for t in made)
    assert r["submitted"] <= with_file, f"{OVERCOUNT}: {r['submitted']} > {with_file}; {r}"
    assert QUEUE_FULL_RE.search(str(r.get("error", ""))), f"{NO_ERROR}: {r}"
    # Cap restored: the satisfied frontier is re-submitted and every task
    # reported as queued has its file.
    monkeypatch.setenv("NEPTUNE_DISPATCH_MAX_PENDING", "1000")
    r2 = json.loads(srv.ProcedureRun(pid, disposable_scope.id, run_key=f"r8-file-{supervisor}"))
    with_file = sum(_has_file(S.full_iri(t), bare_ok=supervisor == "legacy_bare") for t in made)
    assert r2.get("resubmitted") == len(made) == with_file, r2


@pytest.mark.repro(mode="assert", observe="re-call left the decomposition task without a dispatch file")
def test_recovery_same_run_key(disposable_scope, no_supervisor, monkeypatch):
    from neptune_memory import server as srv
    pid = _proc(srv, disposable_scope.id)
    monkeypatch.setenv("NEPTUNE_DISPATCH_MAX_PENDING", "0")
    first = json.loads(srv.ProcedureRun(pid, disposable_scope.id, run_key="r8-recover"))
    dtid = first.get("decompose_task_id")
    assert dtid, first
    monkeypatch.setenv("NEPTUNE_DISPATCH_MAX_PENDING", "1000")
    again = json.loads(srv.ProcedureRun(pid, disposable_scope.id, run_key="r8-recover"))
    assert again.get("decompose_task_id") == dtid, again
    # No supervisor has started on the sidecar, so Submit names the file by
    # supervisor_reads_gen(): bare when False (the same rule ProcedureRun's
    # _dispatch_file_present applies).
    from neptune_memory.dispatch import supervisor_reads_gen
    assert _has_file(S.full_iri(dtid), bare_ok=not supervisor_reads_gen()), f"{NO_FILE}: {again}"
    assert "error" not in again, again


@pytest.mark.repro(mode="assert", observe="carries no no-supervisor warning")
def test_no_supervisor_warning_reaches_caller(disposable_scope, no_supervisor):
    from neptune_memory import server as srv
    pid = _proc(srv, disposable_scope.id)
    r = json.loads(srv.ProcedureRun(pid, disposable_scope.id, run_key="r8-warn"))
    assert NO_SUPERVISOR_RE.search(str(r.get("warning", ""))), f"{NO_WARNING}: {r}"


@pytest.mark.repro(mode="assert", observe="reply carries no Submit error")
def test_legacy_reply_carries_error(disposable_scope, no_supervisor, monkeypatch):
    """Row 12.2: a legacy pin (string template_version) gets the error
    too, and keeps the reply keys a legacy caller reads."""
    from neptune_memory import server as srv
    pid = _proc(srv, disposable_scope.id, title="legacy pin", template_version="8")
    monkeypatch.setenv("NEPTUNE_DISPATCH_MAX_PENDING", "0")
    r = json.loads(srv.ProcedureRun(pid, disposable_scope.id, run_key="r8-legacy"))
    assert QUEUE_FULL_RE.search(str(r.get("error", ""))), f"{NO_ERROR}: {r}"
    assert {"decompose_task_id", "run_scope_id"} <= set(r), r
