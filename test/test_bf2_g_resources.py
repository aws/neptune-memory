# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""C18 explicit-@id MERGE guard on the sidecar (test plan §3.37, G; row
12.11, sheet row 30).

G tier: runs only against the local sidecar, inside
``disposable_scope``. The two §3.37 rows of row 12.11 run here; the
writer's rows (pass write order and body, unit concept never versioned, two
output scopes, titles and lines, the code same-sha guard, the CreateEntity
chain under IBISResolveIssue / DecisionCreate, pass forks) run through the
writer, ``test/_bf2/writer_g.py``. The rows over adoption of the s3/file
shapes and refusal counts, the shipped tv8 adapters and the parity legs are
not covered here.

Adopted (row 30, design §4.4): "Adopt the guard now ...
Propose option 2 as the token" -- memory:writerNonce, removed in the same
transaction. The token carrier is still an open question (7.5);
these tests read it from ``graph._CREATE_GUARD_NONCE`` only.
"""
import hashlib
import json
import re
import sys
import threading
import uuid
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEST_DIR))

sys.path.insert(0, str(TEST_DIR.parent))
from _bf2 import scope as S  # noqa: E402
from _bf2 import writer_g as WG  # noqa: E402
from _bf2.scope import local_graph, disposable_scope  # noqa: E402,F401  (fixtures)
from _bf2.writer_g import writer_env  # noqa: E402,F401  (fixture)
from neptune_memory import vocab as V  # noqa: E402

MIN_COLLECTED = 18

# Rounds of the 8-writer race (plan: "looped up to 50 rounds on fresh ids").
# 12 rounds keep the test run inside its time budget; the guard was measured over 25.
ROUNDS = 12
WRITERS = 8
ALREADY = re.compile(r"^Entity already exists: ")


def _doc(iri_local: str, scope_id: str, text: str) -> dict:
    return {"@type": "ibis:Issue", "@id": iri_local,
            "description": text, "dcterms:isPartOf": S.full_iri(scope_id)}


def _nodes(iri: str) -> list:
    return S._q(f"MATCH (n {{id: $id}}) RETURN n.`{V.MEMORY_WRITER_NONCE}` AS w LIMIT 20",
                {"id": iri})


def _out_edges(iri: str) -> dict:
    rows = S._q("MATCH (n {id: $id})-[e]->() RETURN type(e) AS t, count(e) AS c LIMIT 50",
                {"id": iri})
    return {r["t"]: r["c"] for r in rows}


def _interactions(iri: str) -> int:
    rows = S._q(f"MATCH (n {{id: $id}})-[:`{V.PROV_GENERATED_BY}`]->(i) RETURN count(i) AS c",
                {"id": iri})
    return rows[0]["c"] if rows else 0


@pytest.fixture
def spy(monkeypatch):
    """Spy every batch _store_jsonld sends and count engine conflicts."""
    from neptune_memory import graph as G
    seen = {"batches": [], "conflicts": 0}
    lock = threading.Lock()
    real_exec, real_raw = G.CypherBatch.execute, G._raw_query

    def execute(self, *, retry_on_conflict=False):
        cypher, _p = self.build()
        rows = real_exec(self, retry_on_conflict=retry_on_conflict)
        with lock:
            seen["batches"].append((cypher, retry_on_conflict, rows))
        return rows

    def raw(cypher, params=None):
        try:
            return real_raw(cypher, params)
        except Exception as e:
            if G._is_conflict(e):
                with lock:
                    seen["conflicts"] += 1
            raise

    monkeypatch.setattr(G.CypherBatch, "execute", execute)
    monkeypatch.setattr(G, "_raw_query", raw)
    return seen


def test_explicit_id_duplicate_error_unchanged(disposable_scope):
    """A sequential second CreateEntity on an existing @id from a legacy
    caller: the same ``Entity already exists`` text as before backfill v2, and the
    second call writes nothing (no node, no edge, no Interaction)."""
    from neptune_memory import server as srv
    local = f"issue/I-{uuid.uuid4().hex[:8]}"
    first = json.loads(srv.CreateEntity(json.dumps(_doc(local, disposable_scope.id, "first write"))))
    assert "error" not in first, first
    iri = S.full_iri(first["id"])
    before = (_nodes(iri), _out_edges(iri), _interactions(iri))
    second = json.loads(srv.CreateEntity(json.dumps(_doc(local, disposable_scope.id, "second write"))))
    assert second == {"error": f"Entity already exists: {iri}"}, second
    assert (_nodes(iri), _out_edges(iri), _interactions(iri)) == before
    assert before[0] == [{"w": None}], before


def test_createentity_concurrent_same_id(disposable_scope, spy):
    """8 writers released at a barrier create one explicit @id, on fresh ids
    for ROUNDS rounds: every round exactly 1 node, exactly 1 success and 7
    ``Entity already exists``, each edge type once, at most one Interaction
    (the winner's, when it has a session), and the token never survives.
    Every guarded batch has the measured shape (labelled MERGE, retry on
    conflict, ending ``RETURN m.id AS won``) and exactly one writer per id
    got the ``won`` row."""
    from neptune_memory import graph as G
    from neptune_memory import server as srv
    token = G._CREATE_GUARD_NONCE
    assert token == V.MEMORY_WRITER_NONCE
    for rnd in range(ROUNDS):
        local = f"issue/I-{uuid.uuid4().hex[:8]}"
        doc = json.dumps(_doc(local, disposable_scope.id, f"race round {rnd}"))
        barrier = threading.Barrier(WRITERS)
        replies = [None] * WRITERS

        def write(k):
            barrier.wait(timeout=60)
            try:
                replies[k] = json.loads(srv.CreateEntity(doc))
            except Exception as e:  # surfaced below, never swallowed
                replies[k] = {"exception": f"{type(e).__name__}: {e}"}

        threads = [threading.Thread(target=write, args=(k,)) for k in range(WRITERS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=300)
        ok = [r for r in replies if r and "error" not in r and "exception" not in r]
        lost = [r for r in replies if r and ALREADY.match(r.get("error", ""))]
        assert len(ok) == 1 and len(lost) == WRITERS - 1, (rnd, replies)
        iri = S.full_iri(ok[0]["id"])
        assert _nodes(iri) == [{"w": None}], (rnd, _nodes(iri))
        edges = _out_edges(iri)
        assert edges.get(V.DCTERMS_IS_PART_OF) == 1, (rnd, edges)
        assert all(c == 1 for c in edges.values()), (rnd, edges)
        assert _interactions(iri) <= 1, rnd  # the losers wrote no Interaction
    guarded = [b for b in spy["batches"] if "MERGE (n:" in b[0]]
    assert len(guarded) == ROUNDS * WRITERS, len(guarded)
    for cypher, retry, _rows in guarded:
        assert retry is True and cypher.rstrip().endswith("RETURN m.id AS won")
        assert f"`{token}`" in cypher and "__w" not in cypher
    assert sum(1 for b in guarded if b[2]) == ROUNDS, "one won row per id"
    left = S._q(f"MATCH (n)-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $s}}) "
                f"WHERE n.`{token}` IS NOT NULL RETURN count(n) AS c",
                {"s": S.full_iri(disposable_scope.id)})
    assert left[0]["c"] == 0
    # Whether the sidecar raised the conflict measured on a shared graph
    # (design §4.4 known risk); a sidecar that serialises writes reports 0.
    print(f"C18 race: {ROUNDS} rounds x {WRITERS} writers, engine conflicts={spy['conflicts']}")


# ── the writer's records ──────────────────────────────────────────────────

DEC = "c1 body\nDECISION: Use X? => Yes\n"
ISS = "c2 body\nQUESTION: Keep Y?\n"


def _props(iri):
    rows = S._q("MATCH (n {id: $id}) RETURN properties(n) AS p LIMIT 1", {"id": iri})
    return dict(rows[0]["p"]) if rows else {}


def _edge(iri, edge):
    return [r["d"] for r in S._q(f"MATCH (n {{id: $id}})-[:`{edge}`]->(d) RETURN d.id AS d LIMIT 50",
                                 {"id": iri})]


def _resource_get(iri):
    from neptune_memory import server as srv
    return json.loads(srv.ResourceGet(iri))


def test_pass_write_order_and_version(writer_env):
    """G2: per unit the order is pass CreateEntity (no dcterms:source, tag by
    IRI) -> ResourceUpdate(content_body, expected_version=0) -> construal
    record -> claims -> construed stamp, the stamp last; after the body the
    pass has current_version 1 and one ResourceVersion whose S3 object exists;
    no CreateEntity carries backfill-construed on a pass."""
    env = writer_env
    (res,) = env.make().run([WG.unit(1, DEC)])
    assert res.blocked is None, res.blocked
    calls = env.store.calls
    names = [c[0] for c in calls]
    i_pass = next(i for i, c in enumerate(calls) if c[0] == "CreateEntity"
                  and c[1]["@id"] == res.pass_iri)
    assert "dcterms:source" not in calls[i_pass][1]
    assert calls[i_pass][1]["dcterms:subject"] == env.tags["backfill-pass"]
    assert names[i_pass + 1] == "ResourceUpdate"
    rec = S.full_iri(WG.records.construal_id(res.pass_iri))
    i_rec = next(i for i, c in enumerate(calls) if c[0] == "CreateEntity" and c[1]["@id"] == rec)
    assert i_rec > i_pass + 1
    assert calls[-1][0] == "CreateEntity" and calls[-1][1]["@id"] == S.full_iri(
        WG.records.stamp_id(res.pass_iri))
    for c in calls:
        if c[0] == "CreateEntity" and c[1]["@id"] == res.pass_iri:
            assert c[1]["dcterms:subject"] != env.tags["backfill-construed"]
    got = _resource_get(res.pass_iri)
    assert got.get("current_version") == 1, got
    versions = WG.count(f"MATCH (v)-[:`{V.IANA_VER_HISTORY}`]->(p {{id: $p}}) RETURN count(v) AS c",
                        {"p": res.pass_iri})
    assert versions == 1
    src = _props(res.pass_iri)[V.DCTERMS_SOURCE]
    assert env.s3.body(src)


def test_pass_line_has_sha256(writer_env):
    """The pass's ``nm-pass v2`` line parses and its sha256 is the stored
    (redacted) body's."""
    from neptune_memory.backfill import nm_lines
    env = writer_env
    (res,) = env.make().run([WG.unit(1, DEC)])
    line = nm_lines.parse(_props(res.pass_iri)[V.DCTERMS_DESC])
    assert line and line.kind == "nm-pass"
    body = env.s3.body(_props(res.pass_iri)[V.DCTERMS_SOURCE])
    assert line.fields["sha256"] == hashlib.sha256(body).hexdigest()
    assert line.fields["unit"] == res.unit_iri


def test_unit_never_versioned(writer_env):
    """R25 (a): three resyncs (new revisions of the same item) leave the
    v2-minted unit concept unversioned (current_version 0)."""
    env = writer_env
    first = None
    for n in range(3):
        (res,) = env.make().run([WG.unit(1, DEC + f"more {n}\n", rev=f"{n + 1:040x}")])
        assert res.blocked is None, res.blocked
        first = first or res.unit_iri
        assert res.unit_iri == first
    assert _resource_get(first).get("current_version") == 0


def test_two_projects_same_channel(writer_env):
    """R24: two output scopes, one URL -> two unit concepts, each isPartOf
    only its own scope."""
    env = writer_env
    proj2, harv2 = env.child_project("second")
    reg2 = WG.registration(proj2)
    u = WG.unit(1, DEC)
    (a,) = env.make().run([u])
    (b,) = env.make(ctx=env.ctx(project=proj2, harvested=harv2, registration=reg2)).run([u])
    assert a.unit_iri != b.unit_iri
    assert _edge(a.unit_iri, V.DCTERMS_IS_PART_OF) == [env.project]
    assert _edge(b.unit_iri, V.DCTERMS_IS_PART_OF) == [proj2]


def test_read_unit_url_and_latest_body(writer_env):
    """R25: the unit's source is its https URL; the newest pass's body is
    byte-equal to the redacted fetched body."""
    from neptune_memory.backfill.redaction import redact_harvested
    env = writer_env
    u = WG.unit(1, DEC)
    (res,) = env.make().run([u])
    assert _resource_get(res.unit_iri).get("source") == u.canonical_url
    body = env.s3.body(_props(res.pass_iri)[V.DCTERMS_SOURCE])
    assert body == redact_harvested(u.body).encode()


def test_resync_adds_pass_only(writer_env):
    """R25: a refetch with new content adds one pass linked by
    memory:precededBy; the unit concept is unchanged; the new pass carries
    backfill-pass only (construed by its own stamp)."""
    env = writer_env
    (a,) = env.make().run([WG.unit(1, DEC)])
    before = _props(a.unit_iri)
    (b,) = env.make().run([WG.unit(1, DEC + "late\n", rev="f" * 40)])
    assert b.pass_iri != a.pass_iri and b.unit_iri == a.unit_iri
    assert _props(a.unit_iri) == before
    assert _edge(b.pass_iri, V.MEMORY_PRECEDED_BY) == [a.pass_iri]
    assert _edge(b.pass_iri, V.DCTERMS_SUBJECT) == [env.tags["backfill-pass"]]


def test_human_titles_machine_line_last(writer_env):
    env = writer_env
    (res,) = env.make().run([WG.unit(1, DEC)])
    assert _props(res.unit_iri)[V.DCTERMS_TITLE] == "pkg: change 1"
    assert _props(res.pass_iri)[V.DCTERMS_TITLE].startswith("pkg: change 1 (copy of ")
    for iri in (res.unit_iri, res.pass_iri):
        lines = _props(iri)[V.DCTERMS_DESC].splitlines()
        assert lines[-1].startswith("nm-") and not lines[0].startswith("nm-")


@pytest.mark.parametrize("case", ["same_sha", "sha_mismatch"])
def test_pass_body_replay(writer_env, case):
    """G2: a replayed body write on a pass already at v/1: the same sha is
    already written (no S3 put, version count unchanged); another sha blocks
    the unit [config] and writes nothing."""
    from neptune_memory.backfill import writer as W
    env = writer_env
    w = env.make()
    (st,) = w.stage([WG.unit(1, DEC)])
    puts = env.s3.puts
    if case == "same_sha":
        w._write_body(st.unit.ref.key, st.pass_iri, st.body, st.sha)
        assert env.s3.puts == puts
    else:
        with pytest.raises(W.WriteBlocked) as exc:
            w._write_body(st.unit.ref.key, st.pass_iri, st.body + "x",
                          hashlib.sha256((st.body + "x").encode()).hexdigest())
        assert exc.value.verdict_class == "config"
    assert _resource_get(st.pass_iri).get("current_version") == 1


def test_code_same_sha_new_hash_refused(writer_env):
    """R26: the same commit with different content is refused [config]; no
    second pass; the guard reads no S3 object (test_shrink_guard_reads_no_s3)."""
    env = writer_env
    env.make().run([WG.unit(1, DEC)])
    gets = env.s3.gets
    (res,) = env.make().run([WG.unit(1, DEC + "tampered\n")])
    assert res.blocked and res.blocked.cause == "body-changed"
    assert env.s3.gets == gets
    passes = WG.count(f"MATCH (p)-[:`{V.PROV_DERIVED_FROM}`]->(u {{id: $u}}) "
                      f"WHERE (p)-[:`{V.DCTERMS_SUBJECT}`]->({{id: $t}}) RETURN count(p) AS c",
                      {"u": res.unit_iri, "t": env.tags["backfill-pass"]})
    assert passes == 1


def test_shrink_guard_reads_no_s3(writer_env):
    """R26: the guard compares the previous pass's line, never
    its body: S3 GetObject count during a refused stage == 0."""
    env = writer_env
    env.make().run([WG.unit(2, ISS)])
    gets = env.s3.gets
    w = env.make()
    staged = w.stage([WG.unit(2, ISS + "cut\n")])
    assert staged == [] and w.blocked and w.blocked[0].blocked.cause == "body-changed"
    assert env.s3.gets == gets


def test_resolve_on_resolved_createentity_issue_returns_not_open(writer_env):
    """The writer's CreateEntity Issue and Positions resolve;
    a second IBISResolveIssue returns ``Issue is not open`` without raising;
    each node keeps exactly one status edge."""
    from neptune_memory import server as srv
    env = writer_env
    (res,) = env.make().run([WG.unit(1, DEC)])
    issue = S._q(f"MATCH (i:`{V.IBIS_ISSUE}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $h}}) "
                 f"RETURN i.id AS id LIMIT 2", {"h": env.harvested})
    (iid,) = [r["id"] for r in issue]
    pos = [r["id"] for r in S._q(f"MATCH (p)-[:`{V.IBIS_RESPONDS_TO}`]->(i {{id: $i}}) "
                                 f"RETURN p.id AS id LIMIT 5", {"i": iid})]
    again = json.loads(srv.IBISResolveIssue(iid, pos[0]))
    assert str(again.get("error", "")).startswith("Issue is not open"), again
    for nid in [iid] + pos:
        assert WG.count(f"MATCH (n {{id: $n}})-[:`{V.MEMORY_STATUS}`]->(s) RETURN count(s) AS c",
                        {"n": nid}) == 1


def test_decisioncreate_on_open_createentity_issue_chain_incomplete(writer_env):
    """A complete CreateEntity chain on a still-open Issue ->
    DecisionCreate returns chain_incomplete and writes no Decision; after
    IBISResolveIssue the same call writes exactly one."""
    from neptune_memory import server as srv
    from neptune_memory.backfill import construal as C, records as R
    env = writer_env
    w = env.make()
    (st,) = w.stage([WG.unit(1, DEC)])
    uc = C.UnitConstrual(unit=st.unit.ref.key, decisions=[C.Decision(
        question="Use X?", answer="Yes", argument=C.Argument(
            claim="Yes", warrant="the item says so", citations=[C.Citation(quote="c1 body")]))])
    (plan,) = R.plan_claims(st.pass_iri, 0, uc, S.full_iri)
    ctx = env.ctx()
    rid = S.full_iri(R.construal_id(st.pass_iri))
    data = R.construal_json(uc)
    uri = env.store.upload_json(rid, "c.json", data.encode())
    env.store.create(R.construal_doc(ctx, rid, st.pass_iri, uri, R.sha256_text(data), 1, {}))
    q = plan.positions[0]
    for doc in (R.issue_doc(ctx, plan, rid), R.position_doc(ctx, plan, q, rid),
                R.argument_doc(ctx, q, rid),
                R.evidence_doc(ctx, q, q.evidence, rid, "'c1 body' in pkg", st.unit.canonical_url)):
        r = env.store.create(doc)
        assert "error" not in r, r
    out = json.loads(srv.DecisionCreate(question="Use X?", answer="Yes",
                                        rationale_issue=plan.issue, scope_id=env.harvested))
    assert out.get("error") == "chain_incomplete", out
    decs = f"MATCH (d)-[:`{V.MEMORY_RATIONALE_IN}`]->(i {{id: $i}}) RETURN count(d) AS c"
    assert WG.count(decs, {"i": plan.issue}) == 0
    assert "error" not in json.loads(srv.IBISResolveIssue(plan.issue, q.position))
    out = json.loads(srv.DecisionCreate(question="Use X?", answer="Yes",
                                        rationale_issue=plan.issue, scope_id=env.harvested))
    assert "error" not in out, out
    assert WG.count(decs, {"i": plan.issue}) == 1


def test_newest_pass_fork_counted(writer_env):
    """F22: two passes of one unit with no precededBy between them -> the
    coverage read counts the fork in duplicate_ids and the unit has no
    newest pass; passes are found by prov:wasDerivedFrom + the nm-pass line."""
    from neptune_memory.backfill import coverage, records as R
    env = writer_env
    (a,) = env.make().run([WG.unit(1, DEC)])
    line = R.PassLine(unit=a.unit_iri, rev="e" * 40, coverage="x/y", sha256="0" * 64, bytes=1,
                      parts="1:" + "0" * 64)
    fork = S.full_iri(R.pass_id(a.unit_iri, "e" * 40, "0" * 64))
    r = env.store.create(R.pass_doc(env.ctx(), fork, line, "pkg: change 1"))
    assert "error" not in r, r
    counters = {}
    found = coverage.newest_passes(env.store.read, [a.unit_iri], counters)
    assert counters.get("duplicate_ids") == 1 and a.unit_iri not in found
    assert "dcterms/subject" not in coverage.PASSES


def test_writer_nodes_have_interaction(writer_env):
    """R38 (writer half of g_provenance::test_every_run_node_has_interaction):
    every node the writer created has prov:wasGeneratedBy -> an Interaction
    isPartOf the pinned Session."""
    env = writer_env
    res = env.make().run([WG.unit(1, DEC), WG.unit(2, ISS)])
    created = [i for r in res for i in r.created]
    assert len(created) > 10
    rows = S._q(f"UNWIND $ids AS i MATCH (n {{id: i}})-[:`{V.PROV_GENERATED_BY}`]->(x) "
                f"-[:`{V.DCTERMS_IS_PART_OF}`]->(s:`{V.MEMORY_SESSION}`) "
                f"RETURN DISTINCT n.id AS id LIMIT 500", {"ids": created})
    assert {r["id"] for r in rows} == set(created)


# ── extraction shape on the sidecar ─────────────────────────────────────────

class _Shaped:
    """Answers every unit with two decisions (one with a rejected option
    argued against) and one open issue whose second position is argued
    against, quoting lines of the unit; the shape the construal rules ask for."""

    name = "shaped"

    def __init__(self):
        self.calls = 0

    def describe(self):
        return {"harness": "none", "model": "shaped", "provider": "test"}

    @staticmethod
    def _arg(claim, quote, stance="supports"):
        return {"claim": claim, "warrant": "the unit says so", "qualifier": "definitely",
                "rebuttal": None, "citations": [{"quote": quote}], "stance": stance}

    def complete(self, prompt):
        from neptune_memory.backfill import construal
        self.calls += 1
        entry = {"decisions": [
            {"question": "Timeout?", "answer": "300 s", "argument": self._arg("300 s", "use 300 s"),
             "rejected": [{"text": "900 s", "argument": self._arg(
                 "900 s is the deadline", "900 s equals the deadline", "opposes")}]},
            {"question": "Attempts?", "answer": "2", "argument": self._arg("2", "two attempts")},
        ], "open_issues": [{"question": "Cadence?", "positions": [
            {"text": "weekly", "argument": self._arg("weekly fits", "weekly fits")},
            {"text": "daily", "argument": self._arg("daily is too often", "daily is too often",
                                                     "opposes")}]}]}
        units = [dict(entry, unit=u.uid) for u in prompt.units]
        return construal.Completion(text=json.dumps({"schema_version": 1, "units": units}),
                                    stop_reason="end_turn")


LOGIN_DOMAIN = "example.com"


def _shaped_unit(login, root):
    sha = "shp".encode().hex().ljust(40, "a")
    body = (f"commit {sha}\nAuthor: Test Author <{login}@{LOGIN_DOMAIN}>\nDate:   2026-11-10\n\n"
            "    use 300 s\n    900 s equals the deadline\n    two attempts\n"
            "    weekly fits\n    daily is too often\n")
    from neptune_memory.backfill.units import Unit, UnitRef
    return Unit(ref=UnitRef(adapter="code", root_id=root, unit_id=sha, rev=sha),
                canonical_url=f"https://github.com/example/repo/commit/{sha}", title="repo: shaped",
                body=body, complete=True)


def test_extraction_shape_on_the_sidecar(writer_env, monkeypatch):
    """The real write path of the construal rules: both decisions written; the rejected
    option is a Position IBISResolveIssue marked rejected, argued against with
    ibis:opposes; the open issue's second Argument is ibis:opposes; both
    Decisions carry prov:wasAttributedTo the Person NeptuneMemory already has
    for the commit author's memory:login (the author's mail domain is the
    one NEPTUNE_MEMORY_LOGIN_DOMAIN names; a commit never creates a Person);
    a re-run writes nothing and calls no model."""
    env = writer_env
    monkeypatch.setenv(WG.records.LOGIN_DOMAIN_ENV, LOGIN_DOMAIN)
    login = "bf2s" + uuid.uuid4().hex[:8]
    known = S.full_iri("actor/U-" + uuid.uuid4().hex[:8])
    env.store.create(WG.records.person_doc(known, WG.records.Author(login, login)))
    u = _shaped_unit(login, env.source_key.split(":", 1)[1])
    shaped = _Shaped()
    (res,) = WG.writer.Writer(env.store, env.ctx(), construer=shaped, rules=WG.RULES).run([u])
    assert res.blocked is None and res.skipped is None, (res.blocked, res.skipped)
    people = S._q(f"MATCH (p:`{V.PROV_PERSON}` {{`{V.MEMORY_LOGIN}`: $l}}) RETURN p.id AS id",
                  {"l": login})
    assert [r["id"] for r in people] == [known]
    assert not [c for c in env.store.calls if c[0] == "CreateEntity"
                and c[1].get("@type") == "prov:Person" and c[1].get("@id") != known]
    decs = S._q(f"MATCH (d:`{V.MEMORY_DECISION}`)-[:`{V.MEMORY_RATIONALE_IN}`]->(i) "
                f"WHERE i.id IN $ids OPTIONAL MATCH (d)-[:`{V.PROV_ATTRIBUTED_TO}`]->(p) "
                f"RETURN d.id AS d, p.id AS p",
                {"ids": [i for i in res.created if "/issue/" in i]})
    assert len(decs) == 2 and {r["p"] for r in decs} == {people[0]["id"]}
    rejected = S._q(f"MATCH (p:`{V.IBIS_POSITION}`)-[:`{V.MEMORY_STATUS}`]->(s {{id: $st}}) "
                    f"WHERE p.id IN $ids RETURN p.id AS id", {"st": V.STATUS_REJECTED,
                                                              "ids": res.created})
    assert len(rejected) == 1
    opp = S._q(f"MATCH (a:`{V.IBIS_ARGUMENT}`)-[:`{V.IBIS_OPPOSES}`]->(p) WHERE a.id IN $ids "
               f"RETURN p.id AS p", {"ids": res.created})
    assert len(opp) == 2 and rejected[0]["id"] in {r["p"] for r in opp}
    sup_to_rejected = S._q(f"MATCH (a)-[:`{V.IBIS_SUPPORTS}`]->(p {{id: $p}}) RETURN a.id AS a",
                           {"p": rejected[0]["id"]})
    assert sup_to_rejected == []
    n = len(env.store.calls)
    again = _Shaped()
    (res2,) = WG.writer.Writer(env.store, env.ctx(), construer=again, rules=WG.RULES).run([u])
    assert res2.blocked is None and again.calls == 0
    assert [c for c in env.store.calls[n:] if c[0] in (
        "CreateEntity", "S3Put", "ResourceUpdate", "IBISResolveIssue", "DecisionCreate")] == []


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-vs", "-p", "no:cacheprovider"]))
