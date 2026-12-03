# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 code planner against the sidecar (test plan §3.27,
design R6, R42; rows 21 / 12.3 and 28 / 12.9).

G tier: runs only against the local sidecar, inside
``disposable_scope``, whose teardown fails the test on any write outside the
scope's footprint (and on a ``memory:writerNonce`` left on a Task). No worker
supervisor runs: ProcedureRun's queued dispatch files are released before the
leftover check.

Each case points ``server._TEMPLATE_LEDGER`` at a temporary ledger whose
first v2 number is 10, so it does not depend on the shipped ledger.
"""
import json
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEST_DIR))
sys.path.insert(0, str(TEST_DIR.parent))

from _bf2 import scope as S  # noqa: E402
from _bf2.scope import footprint, local_graph, disposable_scope  # noqa: E402,F401  (fixtures)
from neptune_memory import graph as G  # noqa: E402
from neptune_memory import server  # noqa: E402
from neptune_memory import vocab as V  # noqa: E402
from neptune_memory.backfill import pin as P  # noqa: E402
from neptune_memory.backfill import planner  # noqa: E402

# Plan §3.27 MIN 14(the rows tested
# elsewhere).
MIN_COLLECTED = 14

V2 = 10
PREFIX = "backfill-v2 "


@pytest.fixture(autouse=True)
def _v2_ledger(tmp_path, monkeypatch):
    p = tmp_path / "template-ledger.json"
    p.write_text(json.dumps({"8": {"engine": "llm"}, str(V2): {"engine": "backfill-v2"}}))
    monkeypatch.setattr(server, "_TEMPLATE_LEDGER", p)
    # No supervisor: a legacy DECOMPOSE await must not hold the test.
    monkeypatch.setenv("NEPTUNE_MEMORY_DECOMPOSE_AWAIT_TIMEOUT", "1")


@pytest.fixture(autouse=True)
def _release_run_dispatch(disposable_scope):
    """Release this scope's pending/ entries before disposable_scope's
    leftover check (this fixture depends on it, so it tears down first)."""
    yield
    disposable_scope.release_dispatch()


#: Each family's watermark kind, from the registry's own map.
from neptune_memory.backfill.register import KIND as _KIND  # noqa: E402


def _source(scope_id, key, enabled=True, tagged=True):
    """A registration; ``tagged`` gives it the contract-2 line the v2 planner
    requires (design R41)."""
    adapter = key.split(":", 1)[0]
    doc = {
        "@type": "memory:SourceRegistration",
        "dcterms:title": key,
        "memory:source_key": key,
        "memory:adapter": adapter,
        "memory:root_id": key.split(":", 1)[1],
        "memory:enabled": enabled,
        "memory:watermark_kind": _KIND[adapter],
        "dcterms:isPartOf": scope_id,
    }
    if tagged:
        doc["dcterms:description"] = "A source.\nnm-reg v2 | contract=2 | disabled=none"
    r = json.loads(server.CreateEntity(json.dumps(doc)))
    assert "id" in r, r
    return r["id"]


def _proc(scope_id, template_version, title="bf2 planner proc"):
    pid = json.loads(server.ProcedureCreate(title, "Short body.\n", scope_id=scope_id))["id"]
    S._q(f"MATCH (p {{id: $p}})-[:`{V.IANA_LATEST_VER}`]->(v) "
         f"SET v.`{V.MEMORY_TEMPLATE_VER}` = $tv",
         {"p": S.full_iri(pid), "tv": template_version})
    return pid


def _run_tasks(run_scope_id):
    rs = S.full_iri(run_scope_id)
    rows = S._q(
        f"MATCH (t:`{V.MEMORY_TASK}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
        f"OPTIONAL MATCH (t)-[:`{V.MEMORY_STATUS}`]->(st) "
        f"RETURN t.id AS id, t.`{V.DCTERMS_TITLE}` AS title, "
        f"t.`{V.DCTERMS_CREATED}` AS created, collect(st.id) AS statuses LIMIT 100",
        {"sid": rs})
    return {r["id"]: r for r in rows}


def _edges(ids):
    rows = S._q(
        f"MATCH (a)-[:`{V.DCTERMS_REQUIRES}`]->(b) WHERE a.id IN $ids "
        f"RETURN a.id AS a, b.id AS b LIMIT 200", {"ids": sorted(ids)})
    return {(r["a"], r["b"]) for r in rows}


def _role(title):
    return title[len(PREFIX):].split(":", 1)[0] if title.startswith(PREFIX) else None


def _signature(tasks):
    by = {i: t["title"] for i, t in tasks.items()}
    roles = sorted(by.values())
    edges = sorted((by[a], by[b]) for a, b in _edges(tasks))
    return roles, edges


def _key(scope_id, digest=""):
    """The inputs ``step`` passes for a pin with this digest (R42: the
    v2 planner refuses a run without them). ``_proc`` writes no digest."""
    return {"engine_key": P.engine_key(scope_id, digest)}


def _run(pid, scope_id, key):
    r = json.loads(server.ProcedureRun(procedure_id=pid, scope_id=scope_id, run_key=key,
                                       inputs=_key(scope_id)))
    assert "error" not in r, r
    return r


def test_two_sources_exact_shape(disposable_scope):
    sid = disposable_scope.id
    _source(sid, "code:github.com/example/pkg-a")
    _source(sid, "code:github.com/example/pkg-b")
    pid = _proc(sid, V2)
    r = _run(pid, sid, "r1")
    tasks = _run_tasks(r["run_scope_id"])
    titles = sorted(t["title"] for t in tasks.values())
    assert titles == ["DECOMPOSE: bf2 planner proc",
                      "backfill-v2 gate: code:github.com/example/pkg-a", "backfill-v2 gate: code:github.com/example/pkg-b",
                      "backfill-v2 work: code:github.com/example/pkg-a", "backfill-v2 work: code:github.com/example/pkg-b"], titles
    book = [i for i, t in tasks.items() if t["title"].startswith("DECOMPOSE: ")]
    assert len(book) == 1 and tasks[book[0]]["statuses"] == [V.STATUS_DONE]
    by_title = {t["title"]: i for i, t in tasks.items()}
    assert _edges(tasks) == {
        (by_title["backfill-v2 gate: code:github.com/example/pkg-a"], by_title["backfill-v2 work: code:github.com/example/pkg-a"]),
        (by_title["backfill-v2 gate: code:github.com/example/pkg-b"], by_title["backfill-v2 work: code:github.com/example/pkg-b"])}
    assert r["dag_tasks"] == 4 and r["decompose_task_id"] == book[0]


def test_ids_match_formula(disposable_scope):
    sid = disposable_scope.id
    _source(sid, "code:github.com/example/pkg-a")
    r = _run(_proc(sid, V2), sid, "r1")
    rs = S.full_iri(r["run_scope_id"])
    for tid, t in _run_tasks(r["run_scope_id"]).items():
        if t["title"].startswith("DECOMPOSE: "):
            assert tid == S.full_iri(planner.bookkeeping_id(rs))
            continue
        key = t["title"].split(": ", 1)[1]
        assert tid == S.full_iri(planner.task_id(rs, key, _role(t["title"])))


def test_five_run_keys_isomorphic(disposable_scope):
    sid = disposable_scope.id
    _source(sid, "code:github.com/example/pkg-a")
    _source(sid, "github:github.com/example/pkg-a")
    pid = _proc(sid, V2)
    sigs = {json.dumps(_signature(_run_tasks(_run(pid, sid, f"r{i}")["run_scope_id"])))
            for i in range(1, 6)}
    assert len(sigs) == 1, sigs


def test_same_run_key_twice(disposable_scope):
    sid = disposable_scope.id
    _source(sid, "code:github.com/example/pkg-a")
    pid = _proc(sid, V2)
    r1 = _run(pid, sid, "r1")
    first = _run_tasks(r1["run_scope_id"])
    r2 = json.loads(server.ProcedureRun(procedure_id=pid, scope_id=sid, run_key="r1",
                                        inputs=_key(sid)))
    assert "error" not in r2, r2
    second = _run_tasks(r1["run_scope_id"])
    assert set(second) == set(first)
    for tid, t in second.items():
        assert len(t["statuses"]) == 1, (tid, t["statuses"])
        assert t["statuses"] == first[tid]["statuses"]
        assert t["created"] == first[tid]["created"]


def test_replanning_the_same_run_scope_writes_nothing(disposable_scope):
    """Row 28: a retry with the same caller ids is a replay, not a second plan."""
    sid = disposable_scope.id
    _source(sid, "code:github.com/example/pkg-a")
    pid = _proc(sid, V2)
    r = _run(pid, sid, "r1")
    before = S.snapshot()
    again = json.loads(server._decompose(pid, r["run_scope_id"], inputs=_key(sid),
                                         context_scope_id=sid))
    assert "error" not in again, again
    after = S.snapshot()
    d = S.diff(before, after)
    task_ids = set(_run_tasks(r["run_scope_id"]))
    assert not (set(d["added"]) | set(d["changed"])) & task_ids, d
    assert not [e for e in d["edges_added"] if e[0] in task_ids], d["edges_added"]


def test_plan_atomic_with_bookkeeping(disposable_scope, monkeypatch):
    """A crash at planner_before_batch leaves no task and no bookkeeping task
    (the fault proxy's kill is replaced by an in-process raise)."""
    sid = disposable_scope.id
    _source(sid, "code:github.com/example/pkg-a")
    pid = _proc(sid, V2)

    class _Crash(Exception):
        pass

    def crash(point, k=None):
        if point == "planner_before_batch":
            raise _Crash()

    monkeypatch.setattr(server, "_bf2_fault_point", crash)
    with pytest.raises(_Crash):
        server.ProcedureRun(procedure_id=pid, scope_id=sid, run_key="r1", inputs=_key(sid))
    fp = footprint(sid)
    rows = S._q(f"MATCH (t:`{V.MEMORY_TASK}`) WHERE t.id IN $ids "
                f"RETURN t.`{V.DCTERMS_TITLE}` AS title LIMIT 50", {"ids": sorted(fp)})
    assert rows == [], rows
    monkeypatch.undo()
    _v2_ledger_again(monkeypatch)
    r = json.loads(server.ProcedureRun(procedure_id=pid, scope_id=sid, run_key="r1",
                                       inputs=_key(sid)))
    assert "No tasks created by decomposition" not in json.dumps(r), r


def _v2_ledger_again(monkeypatch):
    import tempfile
    d = Path(tempfile.mkdtemp())
    p = d / "template-ledger.json"
    p.write_text(json.dumps({str(V2): {"engine": "backfill-v2"}}))
    monkeypatch.setattr(server, "_TEMPLATE_LEDGER", p)
    monkeypatch.setenv("NEPTUNE_MEMORY_DECOMPOSE_AWAIT_TIMEOUT", "1")


def test_legacy_pin_stays_on_llm_path(disposable_scope):
    sid = disposable_scope.id
    _source(sid, "code:github.com/example/pkg-a")
    pid = _proc(sid, "8")
    r = json.loads(server.ProcedureRun(procedure_id=pid, scope_id=sid, run_key="r1"))
    tasks = _run_tasks(r["run_scope_id"])
    titles = [t["title"] for t in tasks.values()]
    assert any(t.startswith("DECOMPOSE: ") for t in titles), (r, titles)
    assert not any(t.startswith(PREFIX) for t in titles), titles
    dec = next(t for t in tasks.values() if t["title"].startswith("DECOMPOSE: "))
    assert dec["statuses"] == [V.STATUS_BACKLOG]


def test_repin_v2_routes_code_planner(disposable_scope):
    sid = disposable_scope.id
    _source(sid, "code:github.com/example/pkg-a")
    pid = _proc(sid, "8")
    json.loads(server.ProcedureRun(procedure_id=pid, scope_id=sid, run_key="legacy"))
    S._q(f"MATCH (p {{id: $p}})-[:`{V.IANA_LATEST_VER}`]->(v) "
         f"SET v.`{V.MEMORY_TEMPLATE_VER}` = $tv", {"p": S.full_iri(pid), "tv": V2})
    r = _run(pid, sid, "v2")
    tasks = _run_tasks(r["run_scope_id"])
    titles = [t["title"] for t in tasks.values()]
    assert sum(t.startswith(PREFIX) for t in titles) == 2, titles
    dec = [t for t in tasks.values() if t["title"].startswith("DECOMPOSE: ")]
    assert len(dec) == 1 and dec[0]["statuses"] == [V.STATUS_DONE]


def test_zero_enabled_reply(disposable_scope):
    sid = disposable_scope.id
    _source(sid, "code:github.com/example/off", enabled=False)
    pid = _proc(sid, V2)
    r = json.loads(server.ProcedureRun(procedure_id=pid, scope_id=sid, run_key="r1",
                                       inputs=_key(sid)))
    assert "no source is switched on" in json.dumps(r).lower(), r
    fp = footprint(sid)
    rows = S._q(f"MATCH (t:`{V.MEMORY_TASK}`) WHERE t.id IN $ids RETURN t.id AS id LIMIT 10",
                {"ids": sorted(fp)})
    assert rows == []


def test_dag_atomic_legacy_shape(disposable_scope):
    """Row 28 legacy pin: a caller without ids gets the earlier shape (task
    count, edges, one backlog status each) and no memory:scope_id."""
    sid = disposable_scope.id
    tasks = [{"ref": "a", "title": "legacy a", "depends_on": []},
             {"ref": "b", "title": "legacy b", "depends_on": ["a"]},
             {"ref": "c", "title": "legacy c", "depends_on": ["a", "b"]}]
    root, n = G.write_task_dag_atomic(tasks, sid)
    assert n == 3
    rows = S._q(
        f"MATCH (t:`{V.MEMORY_TASK}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
        f"OPTIONAL MATCH (t)-[:`{V.MEMORY_STATUS}`]->(st) "
        f"RETURN t.id AS id, t.`{V.DCTERMS_TITLE}` AS title, "
        f"t.`{V.MEMORY_SCOPE_ID}` AS sp, t.`{G._CREATE_GUARD_NONCE}` AS w, "
        f"collect(st.id) AS st LIMIT 10", {"sid": sid})
    assert len(rows) == 3
    by = {r["title"]: r["id"] for r in rows}
    assert root == by["legacy a"]
    for r in rows:
        assert r["st"] == [V.STATUS_BACKLOG] and r["sp"] is None and r["w"] is None, r
    assert _edges(set(by.values())) == {(by["legacy b"], by["legacy a"]),
                                        (by["legacy c"], by["legacy a"]),
                                        (by["legacy c"], by["legacy b"])}
    prov = S._q(f"UNWIND $ids AS i MATCH (t {{id: i}})-[:`{V.PROV_GENERATED_BY}`]->(x) "
                f"RETURN count(x) AS c", {"ids": sorted(by.values())})
    assert prov and prov[0]["c"] in (0, 3)  # 3 with a session, 0 without


def test_dag_partial_caller_ids_refused(disposable_scope):
    """Row 28 option 3 (covered by option 2): an id another writer created is
    never adopted; nothing of the plan is written."""
    sid = disposable_scope.id
    rs = S.full_iri(sid)
    w = G._resolve_id(planner.task_id(rs, "k", "work"))
    g = G._resolve_id(planner.task_id(rs, "k", "gate"))
    root, _ = G.write_task_dag_atomic(
        [{"ref": "squat", "id": w, "title": "squatter", "depends_on": []}], sid)
    assert root == w
    before = S.snapshot()
    res = None
    with pytest.raises(G.GraphError):
        res = G.write_task_dag_atomic(
            [{"ref": "w", "id": w, "title": "backfill-v2 work: k"},
             {"ref": "g", "id": g, "title": "backfill-v2 gate: k", "depends_on": ["w"]}], sid)
    assert res is None
    d = S.diff(before, S.snapshot())
    assert d["added"] == [] and d["edges_added"] == [], d


def test_v2_pin_with_untagged_registration_blocks(disposable_scope):
    """(v1.2, F15) a v2 pin whose enabled registrations
    include one without the contract=2 line: 0 work tasks planned and one plain
    blocked line; the cause is needs-migration. Nothing outside the run's own
    bookkeeping is written."""
    sid = disposable_scope.id
    _source(sid, "code:github.com/example/pkg-a")
    _source(sid, "code:github.com/example/legacy", tagged=False)
    pid = _proc(sid, V2)
    r = json.loads(server.ProcedureRun(procedure_id=pid, scope_id=sid, run_key="r1",
                                       inputs=_key(sid)))
    assert "needs to be moved to the new backfill first" in json.dumps(r), r
    fp = footprint(sid)
    rows = S._q(f"MATCH (t:`{V.MEMORY_TASK}`) WHERE t.id IN $ids RETURN t.id AS id LIMIT 10",
                {"ids": sorted(fp)})
    assert rows == []


def test_step_on_legacy_pin_exit2_needs_migration(disposable_scope, tmp_path, monkeypatch):
    """``step`` on a tv8 pin (template_version the string "8") exits 2,
    writes the local status file, notifies once and never calls ProcedureRun."""
    import os
    from neptune_memory.backfill import cli, local_status, verbs
    monkeypatch.setenv("HOME", str(tmp_path))
    sid = disposable_scope.id
    pid = _proc(sid, "8")
    S._q(f"MATCH (p {{id: $p}}) SET p.`{V.MEMORY_PROJECT_KEY}` = 'pkg'", {"p": S.full_iri(pid)})
    calls = []
    monkeypatch.setattr(server, "ProcedureRun", lambda **kw: calls.append(kw) or "{}")
    env = dict(os.environ)
    env.setdefault("NEPTUNE_GRAPH_ID", "local")
    code = verbs.main(["step", "--scope", sid.rsplit("/", 1)[-1]], environ=env)
    assert code == cli.REFUSED and calls == []
    assert local_status.read(sid)["last_sync_attempt"]["result"] == cli.REFUSED
    box = tmp_path / ".local/share/neptune-memory/backfill-notify"
    (outbox,) = list(box.rglob("*.jsonl"))
    assert len(outbox.read_text().splitlines()) == 1
    assert _run_tasks_in_scope_count(sid) == 0


def _run_tasks_in_scope_count(sid):
    rows = S._q(f"MATCH (r)-[:`{V.MEMORY_CONTEXT_SCOPE}`]->(p {{id: $sid}}) RETURN count(r) AS c",
                {"sid": sid})
    return rows[0]["c"] if rows else 0


def test_step_passes_engine_key_and_planner_accepts(disposable_scope, tmp_path, monkeypatch):
    """(v1.3, G9; design R42) The shipped v2 template pinned by ``pin``,
    then ``step``: ``step`` calls ProcedureRun with ``engine_key`` =
    sha256(scope id + template digest)[:16] (spy), and the v2 planner on this
    server checks it and plans one work and one gate task. A wrong
    ``engine_key``, or none (an old caller's ``inputs={}``), is refused with a
    plain line and 0 tasks. The template declares ``engine_key`` required with
    "set by neptune-memory-backfill; never fill it by hand". The model-access
    check runs the stub construer (``NM_CONSTRUER=stub:fixed``, no Bedrock);
    no supervisor runs on the sidecar, so ``supervisor_running`` is the one
    seam."""
    import argparse
    import hashlib
    import uuid
    from neptune_memory.backfill import answers, cli, runs, step
    from neptune_memory.backfill.owner_text import owner_text_ok
    from neptune_memory.decompose import _parse_signature_params

    # The shipped ledger and template, not the fixture's temporary ledger.
    monkeypatch.setattr(server, "_TEMPLATE_LEDGER", P.LEDGER)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NM_CONSTRUER", "stub:fixed")
    monkeypatch.delenv("NEPTUNE_TASK_ID", raising=False)
    G.pin_session_id("s-" + uuid.uuid4().hex[:12])
    try:
        sid = disposable_scope.id
        short = sid.rsplit("/", 1)[-1]
        _source(sid, "code:github.com/example/pkg-a")
        answers.record(sid, "start", "yes", "Yes, start the backfill for this project.")

        def ctx(verb, *extra):
            return cli.Context(verb=verb, args=argparse.Namespace(scope=short), scope_iri=sid,
                               environ={}, extra=list(extra), out=sys.stdout)

        assert P.handler(ctx("pin", "--project-key", "pkg")) == cli.OK
        st = P.state(sid)
        ledger = json.loads(P.LEDGER.read_text(encoding="utf-8"))
        # The newest v2 entry is the template pin uses.
        tv, entry = max(((int(k), e) for k, e in ledger.items() if e.get("engine") == P.ENGINE),
                        key=lambda te: te[0])
        assert st.v2 and st.template_version == tv
        assert st.template_digest == entry["sha256"] == hashlib.sha256(
            (P.PROCEDURES / entry["file"]).read_bytes()).hexdigest()
        body = json.loads(server.ProcedureGet(st.procedure_id))["body"]
        (ek,) = [p for p in _parse_signature_params(body) if p["name"] == "engine_key"]
        assert ek["required"] and ek["description"] == \
            "set by neptune-memory-backfill; never fill it by hand"

        calls = []

        class Deps(step.Deps):
            def supervisor_running(self):
                return True

            def supervisor_runs_backfill_v2(self):
                return True  # no supervisor on the sidecar either

            def procedure_run(self, **kw):
                calls.append(kw)
                return super().procedure_run(**kw)

        assert step.handler(ctx("step"), deps=Deps(), today="2026-11-02") == cli.OK
        (kw,) = calls
        want = hashlib.sha256(f"{short}{st.template_digest}".encode()).hexdigest()[:16]
        assert kw["inputs"] == {"engine_key": want} and kw["run_key"] == "initial"
        pid = S.full_iri(st.procedure_id if "/" in st.procedure_id
                         else f"procedure/{st.procedure_id}")

        def run_scope(key):
            return "scope/S-" + runs.run_scope_hex(pid, S.full_iri(sid), key)

        titles = sorted(t["title"] for t in _run_tasks(run_scope("initial")).values())
        assert titles == ["DECOMPOSE: Backfill pkg", "backfill-v2 gate: code:github.com/example/pkg-a",
                          "backfill-v2 work: code:github.com/example/pkg-a"], titles

        for key, inputs in (("bad", {"engine_key": "0" * 16}), ("old", {})):
            r = json.loads(server.ProcedureRun(procedure_id=pid, scope_id=sid, run_key=key,
                                               inputs=inputs))
            assert r.get("error") == server._V2_ENGINE_KEY_WORDS, r
            assert owner_text_ok(r["error"])
            assert _run_tasks(run_scope(key)) == {}
    finally:
        G.pin_session_id(None)
