# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""R22 TaskCancel cascade guard and R23 TaskAwait(mode="run") (test plan
§3.36, G, MIN 7; rows 12.7 and 12.8).

G tier: runs only against the local sidecar. Task states are
set with the server's own status writer; no worker runs.
"""
import json
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEST_DIR))

from _bf2 import scope as S  # noqa: E402
from _bf2.scope import local_graph, disposable_scope  # noqa: E402,F401  (fixtures)
from neptune_memory import vocab as V  # noqa: E402

MIN_COLLECTED = 9

DEP_OF_DONE = "dependent of a done root is "


def _task(srv, scope_id, title, status="backlog", requires=()):
    tid = json.loads(srv.TaskCreate(title, scope_id=scope_id,
                                    depends_on=list(requires) or None))["id"]
    if status != "backlog":
        srv._set_status(S.full_iri(tid), status)
    return S.full_iri(tid)


def _body(reply: str) -> dict:
    """A tool reply without its JSON-LD envelope keys."""
    return {k: v for k, v in json.loads(reply).items() if not k.startswith("@")}


def _status(tid):
    rows = S._q(f"MATCH (t {{id: $t}})-[:`{V.MEMORY_STATUS}`]->(s) "
                f"RETURN s.id AS s, t.`{V.MEMORY_OUTCOME}` AS o", {"t": tid})
    assert len(rows) == 1, rows
    return rows[0]["s"].split("status-")[-1], rows[0]["o"]


@pytest.mark.repro(mode="assert", observe="dependent of a done root is failed")
def test_cascade_on_done_root_keeps_active(disposable_scope):
    from neptune_memory import server as srv
    root = _task(srv, disposable_scope.id, "R", "done")
    dep = _task(srv, disposable_scope.id, "D", "active", requires=[root])
    srv.TaskCancel(root, cascade=True)
    st, _ = _status(dep)
    assert st == "active", DEP_OF_DONE + st


def test_cascade_reply_lists_untouched(disposable_scope):
    from neptune_memory import server as srv
    root = _task(srv, disposable_scope.id, "R", "done")
    dep = _task(srv, disposable_scope.id, "D", "active", requires=[root])
    r = json.loads(srv.TaskCancel(root, cascade=True))
    assert r.get("left_running") == [dep], r
    assert dep not in r.get("cancelled_ids", []), r


@pytest.mark.parametrize("root_status", ["done", "superseded"])
def test_cascade_downstream_of_running_kept(disposable_scope, root_status):
    """The guard
    protects the whole path, for a done or superseded root. A <- X active
    <- Y backlog leaves Y backlog; a sibling Z backlog with an active-free
    path is still cascaded, and only X is listed in left_running."""
    from neptune_memory import server as srv
    root = _task(srv, disposable_scope.id, "R", root_status)
    x = _task(srv, disposable_scope.id, "X", "active", requires=[root])
    y = _task(srv, disposable_scope.id, "Y", requires=[x])
    z = _task(srv, disposable_scope.id, "Z", requires=[root])
    r = json.loads(srv.TaskCancel(root, cascade=True))
    assert _status(x)[0] == "active", DEP_OF_DONE + _status(x)[0]
    assert _status(y)[0] == "backlog", "downstream of a running task is " + _status(y)[0]
    assert _status(z) == ("failed", f"dependency cancelled: {root}")
    assert r.get("left_running") == [x], r
    assert set(r.get("cancelled_ids", [])) == {z}, r


def test_run_mode_a_blocked_with_backlog_deps(disposable_scope):
    from neptune_memory import server as srv
    a = _task(srv, disposable_scope.id, "A", "blocked")
    b = _task(srv, disposable_scope.id, "B", requires=[a])
    _task(srv, disposable_scope.id, "C", requires=[b])
    r = json.loads(srv.TaskAwait(a, mode="run", timeout=30))
    assert r["status"] == "blocked" and a in r["blocked"], r
    assert r["task_status"] == "blocked", r
    assert r["polls"] <= 2, r


def test_run_mode_b_done_then_blocked(disposable_scope):
    from neptune_memory import server as srv
    a = _task(srv, disposable_scope.id, "A", "done")
    b = _task(srv, disposable_scope.id, "B", "blocked", requires=[a])
    r = json.loads(srv.TaskAwait(a, mode="run", timeout=30))
    assert r["status"] != "done" and r["status"] == "blocked", r
    assert r["blocked"] == [b], r
    assert r["task_status"] == "done", r


def test_run_mode_c_blocked_no_deps(disposable_scope):
    from neptune_memory import server as srv
    a = _task(srv, disposable_scope.id, "A", "blocked")
    r = json.loads(srv.TaskAwait(a, mode="run", timeout=30))
    assert r["status"] == "blocked" and r["blocked"] == [a], r


def test_legacy_cascade_on_active_root_unchanged(disposable_scope):
    """Row 12.7: an active root cascades exactly as before backfill v2."""
    from neptune_memory import server as srv
    root = _task(srv, disposable_scope.id, "R", "active")
    dep = _task(srv, disposable_scope.id, "D", requires=[root])
    r = json.loads(srv.TaskCancel(root, cascade=True))
    assert r["cancelled"] is True and set(r["cancelled_ids"]) == {root, dep}, r
    assert "left_running" not in r, r
    assert _status(root) == ("failed", "cancelled")
    assert _status(dep) == ("failed", f"dependency cancelled: {root}")


def test_mode_all_unchanged(disposable_scope):
    """Row 12.8: mode=all and mode=self keep their earlier reply shape and
    verdicts; mode=run is the only schema delta."""
    from neptune_memory import server as srv
    a = _task(srv, disposable_scope.id, "A", "done")
    _task(srv, disposable_scope.id, "B", "done", requires=[a])
    lone = _task(srv, disposable_scope.id, "L", "done")
    assert _body(srv.TaskAwait(a, mode="all", timeout=5)) == {
        "task_id": a, "status": "done", "total": 1,
        "done": 1, "failed": 0, "blocked": 0, "superseded": 0}
    # The earlier zero-dependents answer (the misreport mode=run fixes)
    # is kept as is for mode=all.
    z = json.loads(srv.TaskAwait(lone, mode="all", timeout=5))
    assert z["status"] == "done" and z["total"] == 0 and \
        z["message"] == "No transitive dependents found", z
    s = _body(srv.TaskAwait(a, mode="self", timeout=5))
    assert set(s) == {"task_id", "status", "outcome", "title"} and s["status"] == "done", s
