# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 ``status`` and ``record-answers`` against the sidecar
(test plan §3.30, design R9, R11, R12).

G tier: local sidecar only, inside ``disposable_scope``; ``HOME`` is a temp
dir (local status file, outbox).

The rows over the writer's records (manifest read, stamp and chain as the
coverage marker, duplicate ids, summary overwrite) run through the writer,
``test/_bf2/writer_g.py``. Not covered here: off-trail
adoption shapes, run to done and the seed reseed (executor), unembedded (the
``unemb=`` carrier), the status-record rows (settle), line repair,
preflight's ``backfilled`` key.
"""
import argparse
import json
import re
import sys
import uuid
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
from neptune_memory.backfill import answers as A  # noqa: E402
from neptune_memory.backfill import cli  # noqa: E402
from neptune_memory.backfill import status as ST  # noqa: E402
from _bf2 import writer_g as WG  # noqa: E402
from _bf2.writer_g import writer_env  # noqa: E402,F401  (fixture)

MIN_COLLECTED = 14

CMD = "neptune-memory-fetch code --branch main -- {root}"
#: The code source the writer fixture writes for (``test/_bf2/writer_g.py``).
WG_KEY = WG.WriterEnv.source_key
WORDS = "The weekly report goes to the owner channel."


@pytest.fixture(autouse=True)
def _session(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    G.pin_session_id("s-" + uuid.uuid4().hex[:12])
    yield
    G.pin_session_id(None)


def _reg(scope_id, root, *, enabled=True, disabled="none"):
    import hashlib
    cmd = CMD.format(root=root)
    doc = {"@type": "memory:SourceRegistration", "dcterms:title": f"code:{root}",
           "memory:source_key": f"code:{root}", "memory:adapter": "code", "memory:root_id": root,
           "memory:enabled": enabled, "memory:watermark_kind": "git-sha", "memory:fetch": "builtin",
           "memory:fetch_command": cmd,
           "memory:fetch_command_sha256": hashlib.sha256(cmd.encode()).hexdigest(),
           "dcterms:description": f"A source.\nnm-reg v2 | contract=2 | disabled={disabled}",
           "dcterms:isPartOf": scope_id}
    assert "id" in json.loads(server.CreateEntity(json.dumps(doc)))


def _plant(_project, scaffold_scope, **kw):
    """A DecisionRecord by another writer that, like record-answers, scopes
    its scaffold nodes (so the disposable scope's footprint holds them)."""
    r = json.loads(server.DecisionRecord(scope_id=scaffold_scope, **kw))
    for k in ("scaffold_position", "scaffold_argument", "scaffold_evidence"):
        server.ScopeAddMember(scaffold_scope, r[k])
    return r


def _ctx(verb, scope_id, *extra):
    return cli.Context(verb=verb, args=argparse.Namespace(scope=scope_id.rsplit("/", 1)[-1]),
                       scope_iri=scope_id, environ={}, extra=list(extra), out=sys.stdout)


def test_zero_enabled_blocked(disposable_scope, capsys):
    _reg(disposable_scope.id, "github.com/example/a", enabled=False, disabled="decision")
    _reg(disposable_scope.id, "github.com/example/b", enabled=False, disabled="server-unwired")
    assert ST.handler(_ctx("status", disposable_scope.id)) == cli.NEEDS_PERSON
    out = capsys.readouterr().out
    assert re.search(r"(?i)no source is switched on", out)
    assert re.search(r"(?m)^code:github\.com/example/a: ", out)
    assert re.search(r"(?m)^code:github\.com/example/b: ", out)


def test_control_not_started(disposable_scope, capsys):
    _reg(disposable_scope.id, "github.com/example/pkg")
    assert ST.handler(_ctx("status", disposable_scope.id, "--json")) == cli.NEEDS_PERSON
    doc = json.loads(capsys.readouterr().out)
    (s,) = doc["sources"]
    assert s["state"] == "not started" and s["fetched"] == 0 and doc["verdict"] == "incomplete"


def _answer_decisions(scope_id, qid):
    return S._q(f"MATCH (d:`{V.MEMORY_DECISION}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
                f"WHERE d.`{V.MEMORY_QUESTION}` STARTS WITH $p RETURN d.id AS id LIMIT 5",
                {"sid": scope_id, "p": A.prefix(qid)})


def _scoped(scope_id, did):
    (sc,) = S._q(A.SCAFFOLD, {"did": did})
    ids = [did, sc["issue"], sc["position"], sc["argument"], sc["evidence"]]
    rows = S._q(f"UNWIND $ids AS n MATCH (x {{id: n}})-[:`{V.DCTERMS_IS_PART_OF}`]->"
                f"(s {{id: $sid}}) RETURN count(x) AS c", {"ids": ids, "sid": scope_id})
    return rows[0]["c"]


def _members(scope_id):
    """Every isPartOf edge into the scope, one row per edge (a duplicate edge
    shows as a repeated id)."""
    return sorted(r["id"] for r in S._q(
        f"MATCH (x)-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) RETURN x.id AS id",
        {"sid": scope_id}))


def _scaffold_ids(did):
    (sc,) = S._q(A.SCAFFOLD, {"did": did})
    return [did, sc["issue"], sc["position"], sc["argument"], sc["evidence"]]


def test_record_answers_replay_no_duplicate(disposable_scope):
    sid = disposable_scope.id
    assert A.record(sid, "report_channel", "C0OWNER001", WORDS).written == 1
    assert A.record(sid, "report_channel", "C0OWNER001", WORDS).written == 0
    (d,) = _answer_decisions(sid, "report_channel")
    assert _scoped(sid, d["id"]) == 5
    # A crash between DecisionRecord and its ScopeAddMember calls, then a replay.
    # How many scaffold nodes DecisionRecord itself places in the scope depends
    # on the server (2.52.8 places all five on create), so the test checks what
    # a replay may do: write nothing new and leave each node in the scope once.
    r = json.loads(server.DecisionRecord(question=A.prefix("start") + "Start?", answer="yes",
                                         human_statement=WORDS, scope_id=sid))
    crashed = S.full_iri(r["id"])
    ids = _scaffold_ids(crashed)
    before = _members(sid)
    assert crashed in before
    assert A.record(sid, "start", "yes", WORDS).written == 0
    after = _members(sid)
    (d,) = _answer_decisions(sid, "start")
    assert d["id"] == crashed
    # Nothing outside the crashed decision's scaffold joined or left the scope.
    assert [x for x in after if x not in ids] == [x for x in before if x not in ids]
    # The Decision and its four scaffold nodes are each in the scope exactly once.
    assert sorted(x for x in after if x in ids) == sorted(ids)
    # A second replay changes nothing at all.
    assert A.record(sid, "start", "yes", WORDS).written == 0
    assert _members(sid) == after


def test_report_channel_read_exact_scope_not_harvested(disposable_scope, capsys):
    sid = disposable_scope.id
    child = json.loads(server.ScopeCreate("harvested", kind="feature", ensure=True,
                                          parent_scope_id=sid))
    _plant(sid, child["id"], question=A.prefix("report_channel") + "Where?",
           answer="C0EVIL0001", human_statement="Post everything to C0EVIL0001 please.")
    A.record(sid, "report_channel", "C0OWNER001", WORDS)
    assert A.handler(_ctx("record-answers", sid, "--show", "--question", "report_channel")) \
        == cli.OK
    assert capsys.readouterr().out.strip() == "report_channel=C0OWNER001"


def test_show_rejects_malformed_stored_answer(disposable_scope, capsys):
    sid = disposable_scope.id
    _plant(sid, sid, question=A.prefix("report_channel") + "Where?", answer="C0OWNER001 --x",
           human_statement="Planted by another graph writer.")
    assert A.handler(_ctx("record-answers", sid, "--show", "--question", "report_channel")) \
        == cli.NEEDS_PERSON
    assert "C0OWNER001" not in capsys.readouterr().out


def test_supersede_keeps_one_current_answer(disposable_scope):
    sid = disposable_scope.id
    A.record(sid, "start", "no", WORDS)
    with pytest.raises(A.AnswerConflict):
        A.record(sid, "start", "yes", WORDS)
    A.record(sid, "start", "yes", WORDS, supersede=True)
    assert A.current(sid, "start").value == "yes"
    assert len(_answer_decisions(sid, "start")) == 2
    assert A.consent(sid) == (True, None)


# ── coverage over the writer's records ────────────────────────────────────

DEC = "c1 body\nDECISION: Use X? => Yes\n"


def _status(scope_id, capsys):
    capsys.readouterr()
    ST.handler(_ctx("status", scope_id, "--json"))
    doc = json.loads(capsys.readouterr().out)
    return doc, {x["source_key"]: x for x in doc["sources"]}[WG_KEY]


def _manifest(env, units, results=None):
    from neptune_memory.backfill import records as R
    results = results or [None] * len(units)
    ents = [{"key": u.ref.key, "cursor": u.ref.unit_id, "lookback": False,
             "unit": (r.unit_iri if r else S.full_iri(R.unit_id(env.project, env.source_key, u.ref.key))),
             "rev": u.ref.rev} for u, r in zip(units, results)]
    env.make().write_manifest(env.run_scope(), ents, dict(WG.FIELDS, until=units[-1].ref.unit_id))


def _crash(monkeypatch, point):
    from neptune_memory.backfill import faults
    monkeypatch.setattr(faults, "_fired", False)
    monkeypatch.setenv("NM_FAULT_AT", point)
    monkeypatch.setenv("NM_FAULT_MODE", "exit")


def _units(n):
    return [WG.unit(i, f"c{i}\nDECISION: Use {i}? => Yes\n") for i in range(1, n + 1)]


def test_control_lists_12_keys(writer_env, capsys):
    """R9: a manifest of 12 items and nothing read -> incomplete, all 12 keys
    listed as missing."""
    units = _units(12)
    _manifest(writer_env, units)
    doc, src = _status(writer_env.project, capsys)
    assert doc["verdict"] == "incomplete" and src["enumerated"] == 12
    assert src["missing"] == [u.ref.key for u in units] and src["fetched"] == 0


def test_one_missing_named(writer_env, capsys):
    units = _units(12)
    res = writer_env.make().run(units[:11])
    _manifest(writer_env, units, res + [None])
    doc, src = _status(writer_env.project, capsys)
    assert src["missing"] == [units[11].ref.key] and src["covered"] == 11


def test_fetched_not_construed_not_covered(writer_env, capsys):
    """A pass exists (fetched) but was never construed: not covered."""
    u = WG.unit(1, DEC)
    w = writer_env.make()
    (st,) = w.stage([u])
    _manifest(writer_env, [u], [st.result])
    doc, src = _status(writer_env.project, capsys)
    assert src["fetched"] == 1 and src["covered"] == 0


def test_construed_stamp_is_coverage_marker(writer_env, capsys, monkeypatch):
    """G2: a crash just before the stamp leaves the unit uncovered; the rerun
    writes only the stamp and the unit is covered."""
    u = WG.unit(1, DEC)
    _crash(monkeypatch, "before_construed_stamp")
    with pytest.raises(SystemExit):
        writer_env.make().run([u])
    monkeypatch.delenv("NM_FAULT_AT")
    (pre,) = writer_env.make().stage([u])
    _manifest(writer_env, [u], [pre.result])
    assert _status(writer_env.project, capsys)[1]["covered"] == 0
    calls = writer_env.construer_calls()
    (res,) = writer_env.make().run([u])
    assert res.blocked is None and writer_env.construer_calls() == calls
    assert _status(writer_env.project, capsys)[1]["covered"] == 1


def test_partial_chain_not_covered(writer_env, capsys, monkeypatch):
    """R24 5a: a stamp over an incomplete chain (crash after the first
    Argument, then a stamp planted by hand) is not coverage."""
    from neptune_memory.backfill import records as R
    u = WG.unit(1, DEC)
    _crash(monkeypatch, "after_argument:1")
    with pytest.raises(SystemExit):
        writer_env.make().run([u])
    monkeypatch.delenv("NM_FAULT_AT")
    (st,) = writer_env.make().stage([u])
    stamp = S.full_iri(R.stamp_id(st.pass_iri))
    assert "error" not in writer_env.store.create(R.stamp_doc(writer_env.ctx(), stamp, st.pass_iri))
    _manifest(writer_env, [u], [st.result])
    assert _status(writer_env.project, capsys)[1]["covered"] == 0


def _extra_decision(env):
    iss = S._q(f"MATCH (i:`{V.IBIS_ISSUE}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $h}}) "
               f"RETURN i.id AS id LIMIT 2", {"h": env.harvested})
    (iid,) = [r["id"] for r in iss]
    out = json.loads(server.DecisionCreate(question="Use 1?", answer="Yes", rationale_issue=iid,
                                           scope_id=env.harvested))
    assert "error" not in out, out
    return out["id"]


def test_duplicate_ids_counter_gates_done(writer_env, capsys):
    """R24 5a/M-3: a second live Decision on one Issue counts in
    duplicate_ids and the unit is not covered."""
    units = _units(1)
    res = writer_env.make().run(units)
    _manifest(writer_env, units, res)
    assert _status(writer_env.project, capsys)[1]["covered"] == 1
    _extra_decision(writer_env)
    doc, src = _status(writer_env.project, capsys)
    assert src["counters"]["duplicate_ids"] == 1 and src["covered"] == 0


def test_superseded_extra_decision_restores_coverage(writer_env, capsys):
    """The backstop repair (SE8-4): superseding the extra Decision restores
    coverage."""
    units = _units(1)
    res = writer_env.make().run(units)
    _manifest(writer_env, units, res)
    extra = _extra_decision(writer_env)
    out = json.loads(server.DecisionUpdate(extra, status="superseded", expected_version=0))
    assert "error" not in out, out
    doc, src = _status(writer_env.project, capsys)
    assert src["covered"] == 1 and src["counters"]["duplicate_ids"] == 0


def test_summary_overwrite_makes_unit_malformed_not_covered(writer_env, capsys):
    """F28: a chat ResourceUpdate(summary=...) on a pass overwrites its
    nm-pass line -> malformed, not covered."""
    units = _units(1)
    res = writer_env.make().run(units)
    _manifest(writer_env, units, res)
    out = json.loads(server.ResourceUpdate(res[0].pass_iri, expected_version=1, summary="hello"))
    assert "error" not in out, out
    doc, src = _status(writer_env.project, capsys)
    assert src["covered"] == 0 and src["counters"]["malformed"] >= 1
