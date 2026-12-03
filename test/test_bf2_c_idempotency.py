# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Crash points and replay of the v2 writer on the sidecar (test plan §3.48, C + FX-S3;
design R24, F2, G1, G2).

C tier, local sidecar only, inside ``disposable_scope``. The writer runs
in-process with the stub construer; a crash point is armed with
``NM_FAULT_AT=<point>[:k]`` and ``NM_FAULT_MODE=exit`` (the seam raises
``SystemExit(137)`` at the point; nothing after it runs), then the same units
are written again with a construer whose answers drift (``stub:drift``).

What every point must leave after the rerun: one unit concept per URL with
its https ``dcterms:source``, one pass per (unit, rev, sha), one chain per
claim ordinal equal to the stored construal record, and, for every point
after the construal record, zero construer calls on the rerun.

Executor rows (``test/_bf2/exec_g.py``): the gate's
``before_cas``/``after_cas`` points of the matrix, and the retries (a
killed work attempt requeued, a killed planner re-called, a human's
``TaskUpdate(backlog)`` + ``Submit``) run the real executor in-process on a
run planned by the real code planner. The executor runs in-process with
``NM_FAULT_MODE=exit``, not as a killed ``exec --task`` child: the child kill
through worker-loop is the C-tier ``c_executor`` row (with the
supervisor). The late-reply delta needs a prior-pass read for late replies;
the zero-row winner's repair form needs a fourth raw write shape
(stop-on-blocker). Those are not covered here.
"""
import json
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEST_DIR))
sys.path.insert(0, str(TEST_DIR.parent))

from _bf2 import scope as S  # noqa: E402
from _bf2 import writer_g as WG  # noqa: E402
from _bf2.scope import local_graph, disposable_scope  # noqa: E402,F401  (fixtures)
from _bf2.writer_g import writer_env  # noqa: E402,F401  (fixture)
from _bf2.exec_g import exec_env  # noqa: E402,F401  (fixture)
from neptune_memory import vocab as V  # noqa: E402
from neptune_memory.backfill import faults, pin as P, records as R  # noqa: E402

MIN_COLLECTED = 14

DEC = "c1 body\nDECISION: Use X? => Yes\nQUESTION: Keep Y?\n"

#: Points the writer owns (test plan §2.6); after the construal record the
#: rerun must not call the model.
POINTS = [("after_unit_create", False), ("after_pass_create", False),
          ("after_pass_body", False), ("after_evidence:1", True), ("after_argument:1", True),
          ("after_decision:1", True), ("before_construed_stamp", True), ("after_manifest", False),
          # The gate's points: the executor's watermark CAS.
          ("before_cas", None), ("after_cas", None)]


def _arm(monkeypatch, point):
    monkeypatch.setattr(faults, "_fired", False)
    monkeypatch.setenv("NM_FAULT_AT", point)
    monkeypatch.setenv("NM_FAULT_MODE", "exit")


def _count(label, scope):
    return WG.count(f"MATCH (n:`{label}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $s}}) "
                    f"RETURN count(n) AS c", {"s": scope})


@pytest.mark.parametrize("point,after_record", POINTS, ids=[p for p, _ in POINTS])
def test_fault_point_matrix(writer_env, monkeypatch, request, tmp_path, point, after_record):
    if point in ("before_cas", "after_cas"):
        return _gate_fault_point(request.getfixturevalue("exec_env"), monkeypatch, tmp_path,
                                 point)
    env = writer_env
    u = WG.unit(1, DEC)
    _arm(monkeypatch, point)
    with pytest.raises(SystemExit):
        if point == "after_manifest":
            env.make("fixed").run_listed(env.run_scope(), [], dict(WG.FIELDS, until=u.ref.unit_id),
                                         [u])
        else:
            env.make("fixed").run([u])
    monkeypatch.delenv("NM_FAULT_AT")
    calls = env.construer_calls()
    w = env.make("drift")
    (res,) = w.run([u])
    assert res.blocked is None, res.blocked
    if after_record:
        assert w.construer_calls == 0 and env.construer_calls() == calls
    units = WG.count(f"MATCH (n:`{V.MEMORY_RESOURCE}`) WHERE n.`{V.DCTERMS_SOURCE}` = $u "
                     f"RETURN count(n) AS c", {"u": u.canonical_url})
    assert units == 1
    assert S._q(f"MATCH (n {{id: $id}}) RETURN n.`{V.DCTERMS_SOURCE}` AS s LIMIT 1",
                {"id": res.unit_iri})[0]["s"].startswith("https://")
    passes = WG.count(f"MATCH (p)-[:`{V.PROV_DERIVED_FROM}`]->(x {{id: $u}}) "
                      f"WHERE (p)-[:`{V.DCTERMS_SUBJECT}`]->({{id: $t}}) RETURN count(p) AS c",
                      {"u": res.unit_iri, "t": env.tags["backfill-pass"]})
    assert passes == 1
    # One chain per ordinal: 2 Issues (decision + open question), one
    # Position/Argument/Evidence each, one Decision, all from the stored record.
    for label in (V.IBIS_ISSUE, V.IBIS_POSITION, V.IBIS_ARGUMENT, V.MEMORY_EVIDENCE):
        assert _count(label, env.harvested) == 2, label
    assert _count(V.MEMORY_DECISION, env.harvested) == 1
    rec = S._q(f"MATCH (n {{id: $id}}) RETURN n.`{V.DCTERMS_SOURCE}` AS s LIMIT 1",
               {"id": S.full_iri(R.construal_id(res.pass_iri))})
    stored = R.load_construal(env.s3.body(rec[0]["s"]).decode(), u.ref.key)
    answers = [r["a"] for r in S._q(
        f"MATCH (d:`{V.MEMORY_DECISION}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $h}}) "
        f"RETURN d.`{V.MEMORY_ANSWER}` AS a LIMIT 5", {"h": env.harvested})]
    assert answers == [stored.decisions[0].answer]
    if after_record:
        assert "[v" not in answers[0]     # the first attempt's answer, not the drift
    ungrounded = WG.count(
        f"MATCH (e:`{V.MEMORY_EVIDENCE}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $h}}) "
        f"WHERE NOT (e)-[:`{V.MEMORY_GROUNDS}`]->() RETURN count(e) AS c", {"h": env.harvested})
    assert ungrounded == 0


def test_evidence_commits_first(writer_env, monkeypatch):
    """F2 (parent-first): a crash after claim 1's Evidence leaves its Issue,
    Position, Argument and Evidence, each reachable from the Issue, and no
    resolve or Decision; the rerun completes it without re-creating any."""
    env = writer_env
    u = WG.unit(1, DEC)
    _arm(monkeypatch, "after_evidence:1")
    with pytest.raises(SystemExit):
        env.make("fixed").run([u])
    monkeypatch.delenv("NM_FAULT_AT")
    iss = S._q(f"MATCH (i:`{V.IBIS_ISSUE}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $h}}) "
               f"RETURN i.id AS id LIMIT 3", {"h": env.harvested})
    (iid,) = [r["id"] for r in iss]
    chain = S._q(f"MATCH (e:`{V.MEMORY_EVIDENCE}`)-[:`{V.MEMORY_GROUNDS}`]->(a)"
                 f"-[:`{V.IBIS_SUPPORTS}`]->(p)-[:`{V.IBIS_RESPONDS_TO}`]->(i {{id: $i}}) "
                 f"RETURN e.id AS e, a.id AS a, p.id AS p LIMIT 3", {"i": iid})
    assert len(chain) == 1
    status = S._q(f"MATCH (i {{id: $i}})-[:`{V.MEMORY_STATUS}`]->(s) RETURN s.id AS s LIMIT 2",
                  {"i": iid})
    assert [r["s"] for r in status] == [V.STATUS_OPEN]
    assert _count(V.MEMORY_DECISION, env.harvested) == 0
    before = set(chain[0].values()) | {iid}
    w = env.make("drift")
    (res,) = w.run([u])
    assert res.blocked is None and not (before & set(res.created))
    assert _count(V.MEMORY_DECISION, env.harvested) == 1



# ── executor rows ────────────────────────────────────────────────────────

def _work_then_gate(env, run, tmp_path):
    env.claim(run["work"])
    w = env.run(run["work"], tmp_path)
    assert (w.status, w.code) == ("done", 0), w
    env.claim(run["gate"])
    g = env.run(run["gate"], tmp_path)
    assert (g.status, g.code) == ("done", 0), g


def _records(env):
    """(unit concepts, passes, Decisions) of the run: one per unit, one Decision."""
    from neptune_memory.backfill import nm_lines
    rows = S._q(f"MATCH (n:`{V.MEMORY_RESOURCE}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(p {{id: $p}}) "
                f"RETURN n.`{V.DCTERMS_DESC}` AS d LIMIT 500", {"p": env.w.project})
    kinds = [nm_lines.parse(r["d"]) for r in rows]
    return (sum(1 for k in kinds if k and k.kind == "nm-unit"),
            sum(1 for k in kinds if k and k.kind == "nm-pass"),
            _count(V.MEMORY_DECISION, env.w.harvested))


def _watermark(env):
    from neptune_memory.backfill import registry
    return registry.read(env.w.project).sources[0]["watermark"]


def _gate_fault_point(env, monkeypatch, tmp_path, point):
    """The gate killed just before or just after its watermark CAS; the
    requeued gate converges on the same watermark with one CAS trace."""
    from neptune_memory.backfill import coverage
    run = env.plan("initial")
    env.claim(run["work"])
    assert env.run(run["work"], tmp_path).status == "done"
    env.claim(run["gate"])
    _arm(monkeypatch, point)
    with pytest.raises(SystemExit):
        env.run(run["gate"], tmp_path)
    monkeypatch.delenv("NM_FAULT_AT")
    assert _watermark(env) == (env.repo.head if point == "after_cas" else None)
    env.requeue(run["gate"])
    env.claim(run["gate"])
    assert env.run(run["gate"], tmp_path).status == "done"
    assert _watermark(env) == env.repo.head
    stamps = WG.count(f"MATCH (w {{id: $w}})-[:`{V.PROV_INFLUENCED_BY}`]->(i) "
                      f"WHERE i.`{V.DCTERMS_DESC}` STARTS WITH $s RETURN count(i) AS c",
                      {"w": env.w.registration, "s": coverage.GATE_SUMMARY})
    assert stamps == 1


def test_retry_does_not_duplicate_resources(exec_env, monkeypatch, tmp_path):
    """A work attempt killed after a pass body; the requeued attempt
    (TaskUpdate blocked -> backlog, Submit, Claim) writes one record per unit."""
    env = exec_env
    run = env.plan("initial")
    env.claim(run["work"])
    _arm(monkeypatch, "after_pass_body")
    with pytest.raises(SystemExit):
        env.run(run["work"], tmp_path)
    monkeypatch.delenv("NM_FAULT_AT")
    calls = env.construer_calls()
    env.requeue(run["work"])
    _work_then_gate(env, run, tmp_path)
    assert _records(env) == (12, 12, 1)
    assert env.construer_calls() > calls  # the units after the crash were construed now


def test_retry_does_not_duplicate_tasks(exec_env, monkeypatch, tmp_path):
    """The planner killed before its batch writes no task; the re-called
    ProcedureRun plans one work and one gate task, which run to done."""
    from neptune_memory import server
    env = exec_env

    class _Crash(Exception):
        pass

    real = server._bf2_fault_point

    def crash(point, k=None):
        if point == "planner_before_batch":
            raise _Crash()
        return real(point, k) if k is not None else real(point)

    monkeypatch.setattr(server, "_bf2_fault_point", crash)
    with pytest.raises(_Crash):
        env.plan("initial")
    monkeypatch.setattr(server, "_bf2_fault_point", real)
    # The killed winner's decompose claim is fresh: a re-call now plans
    # nothing (decompose_in_progress), so nothing can be planned twice.
    import json as _json
    from neptune_memory.backfill import runs
    r = _json.loads(server.ProcedureRun(procedure_id=env.procedure, scope_id=env.w.scope.id,
                                        run_key="initial",
                                        inputs={"engine_key": P.engine_key(env.w.scope.id, "")}))
    assert r.get("decompose_in_progress") is True, r
    run_iri = S.full_iri("scope/S-" + runs.run_scope_hex(env.procedure, env.w.project, "initial"))
    assert WG.count(f"MATCH (t:`{V.MEMORY_TASK}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(r {{id: $r}}) "
                    f"RETURN count(t) AS c", {"r": run_iri}) == 0
    # Past the claim's 10-minute life (server: "stale claim"), the re-call
    # rescues the run and plans it once. The test ages the claim directly.
    S._q(f"MATCH (s {{id: $s}}) SET s.`{V.MEMORY}run_claimed` = $ts",
         {"s": run_iri, "ts": "2026-01-01T00:00:00.000Z#00000000"})
    run = env.plan("initial")
    titles = S._q(f"MATCH (t:`{V.MEMORY_TASK}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(r {{id: $r}}) "
                  f"WHERE t.`{V.DCTERMS_TITLE}` STARTS WITH 'backfill-v2 ' "
                  f"RETURN t.`{V.DCTERMS_TITLE}` AS t LIMIT 10", {"r": run["run"]})
    assert sorted(r["t"] for r in titles) == ["backfill-v2 gate: code:pkg",
                                             "backfill-v2 work: code:pkg"]
    _work_then_gate(env, run, tmp_path)
    assert _records(env) == (12, 12, 1)


def test_human_replay(exec_env, tmp_path):
    """A work task that blocked [transient] (one unit could not be
    saved) is set back to backlog and Submitted by a person; the replay
    writes only what was missing and the source reaches done."""
    env = exec_env
    run = env.plan("initial")
    env.claim(run["work"])
    store = env.w.store
    real = store.create

    def flaky(doc):
        if "c03" in str(doc.get("dcterms:title")) and doc["@type"] == "memory:Resource":
            raise RuntimeError("throttled")
        return real(doc)

    store.create = flaky
    res = env.run(run["work"], tmp_path)
    assert (res.status, res.cls) == ("blocked", "transient"), res
    store.create = real
    before = _records(env)
    assert before[0] == 11
    import json as _json
    from neptune_memory import server
    assert "error" not in _json.loads(server.TaskUpdate(run["work"], status="backlog"))
    assert "error" not in _json.loads(server.Submit(run["work"]))
    _work_then_gate(env, run, tmp_path)
    assert _records(env) == (12, 12, 1)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-vs", "-p", "no:cacheprovider"]))
