# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""R7: the full procedure body reaches the DECOMPOSE worker (test plan §3.28,
G + FX-S3, MIN 4; row 12.1).

G tier: runs only against the local sidecar; every case
requests ``local_graph`` through ``disposable_scope``. FX-S3 here is an
in-process S3 double: the server under test runs in this process, so the
double replaces the S3 client the tiering and the fetch both use, and the
bytes the test compares against are the stored object itself. Bedrock is
not reached: the abstract is a fixed truncation (as in test_100_s3.py), and
the S3-vector side write is a no-op.

No worker supervisor runs; each ProcedureRun answers in-progress after a
short await, and the DECOMPOSE task's description is read from the graph.
"""
import io
import json
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEST_DIR))

from _bf2 import scope as S  # noqa: E402
from _bf2.scope import local_graph, disposable_scope  # noqa: E402,F401  (fixtures)

MIN_COLLECTED = 4

SENTINEL = "SENTINEL-BODY-TAIL-7f3a"
LACKS = "DECOMPOSE description lacks " + SENTINEL
BUCKET = "neptune-memory-local"


class _FakeS3:
    """put_object/get_object over a dict, keyed (bucket, key)."""

    def __init__(self):
        self.objects = {}

    def put_object(self, Bucket, Key, Body, ContentType=None, **_):
        self.objects[(Bucket, Key)] = Body if isinstance(Body, bytes) else Body.encode()
        return {}

    def get_object(self, Bucket, Key, **_):
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}


@pytest.fixture
def fx_s3(monkeypatch):
    from neptune_memory import graph as g
    from neptune_memory import server as srv
    s3 = _FakeS3()
    monkeypatch.setenv("NEPTUNE_MEMORY_S3_BUCKET", BUCKET)
    monkeypatch.setenv("NEPTUNE_MEMORY_DECOMPOSE_AWAIT_TIMEOUT", "1")
    for mod in (g, srv):
        monkeypatch.setattr(mod, "_s3_client", lambda: s3, raising=False)
    monkeypatch.setattr(g, "_s3v_put", lambda *a, **k: None)
    monkeypatch.setattr(g, "_generate_abstract",
                        lambda content, *a, **k: content[:200] + "...")
    return s3


@pytest.fixture(autouse=True)
def _release_run_dispatch(disposable_scope):
    """Every case runs ProcedureRun, whose Submit queues the DECOMPOSE task
    (pending/<iri>.g1) and no supervisor consumes it here. Release this
    scope's entries before disposable_scope's leftover check (this fixture
    depends on it, so it tears down first)."""
    yield
    disposable_scope.release_dispatch()


def _big_body(tail_param: bool = False) -> str:
    head = "Parameters:\n  p_head  String  optional  head parameter\n"
    filler = "".join("  filler\n" for _ in range(700))  # ~6 KB, one token per line
    tail = "  p_tail  String  required  tail parameter\n" if tail_param else ""
    return head + filler + tail + "\nOutputs:\n  none\n\n## Steps\n1. step one\n" + SENTINEL + "\n"


def _description(task_id: str) -> str:
    rows = S._q("MATCH (t {id: $id}) RETURN t.`http://purl.org/dc/terms/description` AS d",
                {"id": S.full_iri(task_id)})
    assert rows, f"no task {task_id}"
    return rows[0]["d"] or ""


def _run(srv, pid, scope_id, **kw):
    r = json.loads(srv.ProcedureRun(pid, scope_id, **kw))
    assert r.get("decompose_task_id"), r
    return r["decompose_task_id"]


def _stored_body(s3, pid_version_hint: str) -> bytes:
    bodies = [v for (b, k), v in s3.objects.items() if b == BUCKET and pid_version_hint in k]
    assert len(bodies) == 1, list(s3.objects)
    return bodies[0]


@pytest.mark.repro(mode="assert", observe="lacks SENTINEL-BODY-TAIL-7f3a")
def test_create_path_sentinel(disposable_scope, fx_s3):
    from neptune_memory import server as srv
    body = _big_body()
    pid = json.loads(srv.ProcedureCreate("body create", body, scope_id=disposable_scope.id))["id"]
    desc = _description(_run(srv, pid, disposable_scope.id, run_key="body-create"))
    obj = _stored_body(fx_s3, pid.rsplit("/", 1)[-1] + "_v_1").decode()
    assert obj == body
    assert SENTINEL in desc, LACKS
    assert obj in desc, "DECOMPOSE body part is not byte-equal to the S3 object"


@pytest.mark.repro(mode="assert", observe="lacks SENTINEL-BODY-TAIL-7f3a")
def test_update_path_sentinel(disposable_scope, fx_s3):
    from neptune_memory import server as srv
    pid = json.loads(srv.ProcedureCreate("body update", "short v1 body",
                                         scope_id=disposable_scope.id))["id"]
    body = _big_body()
    u = json.loads(srv.ProcedureUpdate(pid, expected_version=1, body=body))
    assert "error" not in u, u
    desc = _description(_run(srv, pid, disposable_scope.id, run_key="body-update"))
    obj = _stored_body(fx_s3, pid.rsplit("/", 1)[-1] + "_v_2").decode()
    assert SENTINEL in desc, LACKS
    assert obj in desc, "DECOMPOSE body part is not byte-equal to the S3 object"


@pytest.mark.repro(mode="assert", observe=r"Unknown parameter 'p_tail'")
def test_signature_reads_full_body(disposable_scope, fx_s3):
    from neptune_memory import server as srv
    pid = json.loads(srv.ProcedureCreate("signature tail", _big_body(tail_param=True),
                                         scope_id=disposable_scope.id))["id"]
    r = json.loads(srv.ProcedureRun(pid, disposable_scope.id, inputs={"p_tail": "x"},
                                    run_key="sig-tail"))
    assert "error" not in r, r


@pytest.mark.repro(mode="assert", observe="lacks SENTINEL-BODY-TAIL-7f3a")
def test_legacy_decompose_sees_full_body(disposable_scope, fx_s3):
    """Row 12.1: a non-backfill Procedure (no template_version), keyless
    ProcedureRun — the all-callers change pinned on a legacy caller."""
    from neptune_memory import server as srv
    body = _big_body()
    pid = json.loads(srv.ProcedureCreate("legacy proc", body, scope_id=disposable_scope.id))["id"]
    tv = S._q("MATCH (p {id: $p})-[:`http://www.iana.org/assignments/relation/latest-version`]->(v) "
              "RETURN v.`http://aws.amazon.com/neptune/memory/vocab#template_version` AS tv",
              {"p": S.full_iri(pid)})
    assert tv and tv[0]["tv"] is None, tv
    desc = _description(_run(srv, pid, disposable_scope.id))
    assert SENTINEL in desc, LACKS
    assert body in desc, "DECOMPOSE body part is not byte-equal to the S3 object"
