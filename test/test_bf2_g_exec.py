# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The v2 executor end to end on the sidecar (G/C tier).

A tiny registered code source (FX-REPO-LOCAL, 12 first-parent commits, one
with a decision) is planned by the real code planner (``ProcedureRun`` on a v2
pin), claimed as the supervisor claims, and run by the real executor
in-process: listing and fetching through the fetcher contract, the manifest,
the writer (stub construer: no Bedrock in CI), the coverage reads, the gate's
watermark CAS (write shape 1), the fenced terminal update (row 24) and settle's
status record. Every case runs inside ``disposable_scope`` and its teardown
must find nothing.

Rows: the end-to-end pass criteria (done by the mechanical
predicate; a second run creates no unit records and makes no model call; a
crash before the terminal update resumes with no model call) and settle's
status record (shape, ``reported=`` the run key, a version on every write,
nothing sent when nothing changed), and ``step``'s run key over the record
settle writes (a settled run is followed by ``inc-<today>-<n>``), and
``revoke-run`` over a run that will not finish (its open tasks are
superseded, the next run has a new key and reads the source again). The
gate's CAS crash points and the retry rows are in
``test_bf2_c_idempotency``.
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
from _bf2.exec_g import exec_env  # noqa: E402,F401  (fixture)
from _bf2.scope import local_graph, disposable_scope  # noqa: E402,F401  (fixtures)
from _bf2.writer_g import writer_env  # noqa: E402,F401  (fixture)
from neptune_memory import vocab as V  # noqa: E402
from neptune_memory.backfill import (  # noqa: E402
    coverage, faults, nm_lines, registry, settle as ST, status,
)

MIN_COLLECTED = 6


def _count(label, scope):
    return WG.count(f"MATCH (n:`{label}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $s}}) "
                    f"RETURN count(n) AS c", {"s": scope})


def _units_and_passes(env):
    """(unit concepts, pass records) of the code source in the project scope."""
    rows = S._q(f"MATCH (n:`{V.MEMORY_RESOURCE}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(p {{id: $p}}) "
                f"RETURN n.`{V.DCTERMS_DESC}` AS d LIMIT 500", {"p": env.w.project})
    kinds = [(nm_lines.parse(r["d"]) or None) for r in rows]
    return (sum(1 for k in kinds if k and k.kind == "nm-unit"),
            sum(1 for k in kinds if k and k.kind == "nm-pass"))


def _status(env):
    reg = registry.read(env.w.project)
    ev = {k: status.from_coverage(v) for k, v in
          coverage.read_evidence(env.w.project, reg).items()}
    return status.evaluate(reg, ev)


def _record(env):
    rid = S.full_iri(ST.record_id(env.w.project))
    rows = S._q(f"MATCH (r {{id: $r}}) RETURN r.`{V.DCTERMS_DESC}` AS d LIMIT 1", {"r": rid})
    return rid, (nm_lines.parse(rows[0]["d"]) if rows else None)


def _work_then_gate(env, run, tmp_path):
    env.claim(run["work"])
    w = env.run(run["work"], tmp_path)
    assert (w.status, w.code) == ("done", 0), w
    env.claim(run["gate"])
    g = env.run(run["gate"], tmp_path)
    assert (g.status, g.code) == ("done", 0), g
    return w, g


def test_full_pipeline_code_source_reaches_done(exec_env, tmp_path):
    env = exec_env
    run = env.plan("initial")
    w, g = _work_then_gate(env, run, tmp_path)
    assert w.reason == "read 12 of 12 items"
    assert env.task(run["work"])["status"] == V.STATUS_DONE
    assert env.task(run["gate"])["status"] == V.STATUS_DONE
    # Done by the mechanical predicate (status.evaluate over coverage), R9.
    rep = _status(env)
    assert rep.verdict == "done", rep.lines
    assert registry.read(env.w.project).sources[0]["watermark"] == env.repo.head
    assert _units_and_passes(env) == (12, 12)
    assert _count(V.MEMORY_DECISION, env.w.harvested) == 1
    # The status record: settle wrote it and reported this run (R20).
    _rid, line = _record(env)
    assert line.kind == "nm-status" and line.fields["reported"] == "initial"
    assert line.fields["run"] == run["run"]


def test_second_run_creates_no_unit_records_and_no_model_calls(exec_env, tmp_path):
    env = exec_env
    _work_then_gate(env, env.plan("initial"), tmp_path)
    calls, before = env.construer_calls(), _units_and_passes(env)
    decisions = _count(V.MEMORY_DECISION, env.w.harvested)
    run2 = env.plan("inc-2026-11-02-1")
    w, g = _work_then_gate(env, run2, tmp_path)
    assert w.reason == "read 0 of 0 items"
    assert env.construer_calls() == calls
    assert _units_and_passes(env) == before
    assert _count(V.MEMORY_DECISION, env.w.harvested) == decisions
    assert _status(env).verdict == "done"


def test_crash_before_terminal_update_resumes(exec_env, tmp_path, monkeypatch):
    """A work attempt killed after its writes and before its fenced terminal
    update: the task is still active; the requeued attempt reads the manifest,
    finds every unit covered, fetches nothing and finishes."""
    env = exec_env
    run = env.plan("initial")
    env.claim(run["work"])
    monkeypatch.setattr(faults, "_fired", False)
    monkeypatch.setenv("NM_FAULT_AT", "before_terminal_update")
    monkeypatch.setenv("NM_FAULT_MODE", "exit")
    with pytest.raises(SystemExit):
        env.run(run["work"], tmp_path)
    monkeypatch.delenv("NM_FAULT_AT")
    assert env.task(run["work"])["status"] == V.STATUS_ACTIVE
    calls = env.construer_calls()
    env.requeue(run["work"])
    _work_then_gate(env, run, tmp_path)
    assert env.construer_calls() == calls
    assert _units_and_passes(env) == (12, 12)
    assert _status(env).verdict == "done"


def test_status_record_versions_on_every_settle(exec_env, tmp_path):
    env = exec_env
    _work_then_gate(env, env.plan("initial"), tmp_path)
    rid, _ = _record(env)
    v1 = json.loads(__import__("neptune_memory.server", fromlist=["x"]).ResourceGet(rid))
    out = ST.settle(env.w.project)
    assert out.won and out.version == int(v1["current_version"]) + 1
    assert out.events == []  # nothing changed: nothing sent


def test_step_mints_inc_key_after_settle_reports_the_run(exec_env, tmp_path):
    """``step``'s real runs read
    takes ``reported=`` from the status record settle wrote, so once a run is
    settled the next ``step`` starts an ``inc-`` run; an unsettled run is
    resumed. R15: n = 1 + runs settled today, and ``initial`` itself settled
    today here, so the keys are ``inc-<today>-2`` then ``inc-<today>-3`` (the
    earlier settled runs still count; no key is used twice)."""
    from datetime import datetime, timezone
    from neptune_memory.backfill import runs, step
    env = exec_env
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def next_key():
        return runs.next_run_key(step.Deps().runs(env.w.project), today=today)

    run = env.plan("initial")
    assert next_key() == "initial"            # planned, nothing settled: resume
    _work_then_gate(env, run, tmp_path)
    assert _record(env)[1].fields["reported"] == "initial"
    first = next_key()
    assert first == f"inc-{today}-2"
    run2 = env.plan(first)
    assert next_key() == first                # the new run is resumed until it settles
    _work_then_gate(env, run2, tmp_path)
    assert _record(env)[1].fields["reported"] == first
    assert next_key() == f"inc-{today}-3"


def test_revoke_run_abandons_an_unfinished_run_and_the_next_run_reads_again(exec_env, tmp_path):
    """The work task listed and read the
    source but the run did not finish (its gate never ran). ``revoke-run``
    supersedes the open task with who/when/why, settle reports the run with
    no run-end notice, status says the source was stopped by hand (the
    stopped run's list is not the source's), a second stop changes nothing,
    and ``step``'s next key is a new run that lists the source again and
    finishes with no model call (what the stopped run wrote is reused)."""
    from datetime import datetime, timezone
    from neptune_memory import server
    from neptune_memory.backfill import revoke, runs, step
    env = exec_env
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    run = env.plan("initial")
    env.claim(run["work"])
    w = env.run(run["work"], tmp_path)
    assert (w.status, w.code) == ("done", 0), w
    why = "the first read was too wide; read again with a bound"
    code, line = revoke.revoke(env.w.project, "initial", why)
    assert (code, line) == (0, revoke.STOPPED.format(run="initial"))
    gate = env.task(run["gate"])
    assert gate["status"] == V.STATUS_SUPERSEDED
    assert gate["outcome"].startswith(f"revoked: {why} (by ")
    assert env.task(run["work"])["status"] == V.STATUS_DONE  # finished steps stay
    rid, line = _record(env)
    assert line.fields["reported"] == "initial"
    rec = json.loads(server.ResourceGet(rid))
    version = rec["current_version"]
    # Status: stopped by hand, not reading the stopped run's list.
    d = status.Deps()
    newest = d.run(env.w.project)
    assert newest["key"] == "initial" and newest["revoked"] and newest["settled"]
    reg = registry.read(env.w.project)
    rep = status.evaluate(reg, d.evidence(env.w.project, reg), run=newest,
                          revoked=d.revoked(newest))
    (row,) = rep.sources
    assert row["state"] == "revoked" and row["revoked"]["why"] == why, rep.lines
    # A second stop writes nothing.
    assert revoke.revoke(env.w.project, "initial", why) == \
        (0, revoke.ALREADY.format(run="initial"))
    assert json.loads(server.ResourceGet(rid))["current_version"] == version
    # The next step plans a new run: R15, n = 1 + runs settled today.
    key = runs.next_run_key(step.Deps().runs(env.w.project), today=today)
    assert key == f"inc-{today}-2"
    calls = env.construer_calls()
    run2 = env.plan(key)
    w2, _g2 = _work_then_gate(env, run2, tmp_path)
    assert w2.reason == "read 12 of 12 items"   # listed again, not the frozen list
    assert env.construer_calls() == calls       # nothing construed twice
    assert _status(env).verdict == "done"
    assert _record(env)[1].fields["reported"] == key
