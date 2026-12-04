# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The v2 writer and its coverage reads, over an in-memory store (U tier).

Covers deterministic ids, construal record first, parent-first claims,
resolve CAS as the Decision token, id-keyed resume, the unit concept never
body-updated, pass body as v/1, a code commit's body that cannot change,
coverage (stamp + construal record + complete chain), and redaction.

The store is ``test/_bf2/mem_store.MemStore``: it answers the coverage
module's query constants by identity, so writer and reads run end to end.
The real Cypher runs on the sidecar (``test_bf2_g_resources``,
``test_bf2_c_idempotency``).
"""
import copy
import sys
import threading
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(TEST_DIR))

import neptune_memory.graph as graph  # noqa: E402
from _bf2.mem_store import BASE, MemStore  # noqa: E402
from neptune_memory.backfill import (  # noqa: E402
    _stub_construer, construal, coverage, nm_lines, records as R, writer as W,
)
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402
from neptune_memory.backfill.units import Unit, UnitRef  # noqa: E402
from neptune_memory.vocab import STATUS_RESOLVED, STATUS_SUPERSEDED  # noqa: E402

# Lower than the tree this was ported from: attribution cases for source families this repository
# does not ship (Slack, document folders, code reviews) are gone; GitHub cases replace some of
# them.
MIN_COLLECTED = 180

RULES = construal.RULE_NO_CHOICE + "\n" + construal.RULE_ONE_DECISION
TAGS = {t: f"{BASE}concept/CT-{t}" for t in (
    R.TAG_UNIT, R.TAG_PASS, R.TAG_CONSTRUAL, R.TAG_CONSTRUED, R.TAG_DERIVED, R.TAG_MANIFEST)}


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    # The stub construer and the fault seam are honoured on a local endpoint
    # only; nothing here reaches a graph (the store is in memory).
    monkeypatch.setattr(graph, "_endpoint", None)
    monkeypatch.setattr(graph, "_client", None)
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:1")
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    for name in ("_query", "_query_write"):
        monkeypatch.setattr(graph, name, lambda *a, **k: pytest.fail("the writer touched the graph"))


def _store():
    s = MemStore()
    proj = s.add_scope("scope/S-proj")
    s.add_scope("scope/S-harv", proj)
    s.plant("entity/X-reg", "SourceRegistration")
    for iri in TAGS.values():
        s.plant(iri, "Concept")
    return s


def _ctx(s, g=0):
    return R.Context(project=s.resolve("scope/S-proj"), harvested=s.resolve("scope/S-harv"),
                     registration=s.resolve("entity/X-reg"), source_key="code:pkg", tags=TAGS, g=g)


def _unit(n, text, rev=None):
    sha = (f"{n:02d}" * 20)[:40]
    return Unit(ref=UnitRef(adapter="code", root_id="pkg", unit_id=sha, rev=rev or sha),
                canonical_url=f"https://code.example/pkg/commit/{sha}", title=f"pkg: change {n}",
                body=text, complete=True)


DEC = "c1 body\nDECISION: Use X? => Yes\n"
ISS = "c2 body\nQUESTION: Keep Y?\n"


def _writer(s, mode="fixed", **kw):
    return W.Writer(s, _ctx(s, kw.pop("g", 0)), construer=_stub_construer.StubConstruer(mode),
                    rules=RULES, **kw)


def _creates(s, type_=None):
    return [c[1] for c in s.calls if c[0] == "CreateEntity"
            and (type_ is None or c[1]["@type"] == type_)]


def _drop_stamps(s):
    """Delete every construed stamp, so the next run replays the claims."""
    for nid in [n for n, v in s.nodes.items() if v["type"] == "Resource"
                and v["edges"].get("dcterms:subject") == [TAGS[R.TAG_CONSTRUED]]]:
        del s.nodes[nid]


# ── record sequence ─────────────────────────────────────────────────────────

def test_write_order_unit_pass_body_record_claims_stamp():
    s = _store()
    res = _writer(s).run([_unit(1, DEC)])[0]
    assert res.blocked is None and res.construed
    seq = [(c[0], c[1].get("@type")) for c in s.calls]
    assert seq == [("CreateEntity", "memory:Resource"),       # unit concept
                   ("CreateEntity", "memory:Resource"),       # pass record
                   ("ResourceUpdate", None),                  # pass body, v/1
                   ("S3Put", None),                           # construal JSON
                   ("CreateEntity", "memory:Resource"),       # construal record
                   ("CreateEntity", "ibis:Issue"), ("CreateEntity", "ibis:Position"),
                   ("CreateEntity", "ibis:Argument"), ("CreateEntity", "memory:Evidence"),
                   ("IBISResolveIssue", None), ("DecisionCreate", None),
                   ("CreateEntity", "memory:Resource")]      # construed stamp, last
    unit_doc, pass_doc = _creates(s)[0], _creates(s)[1]
    assert unit_doc["dcterms:source"].startswith("https://")
    assert "dcterms:source" not in pass_doc
    assert pass_doc["prov:wasDerivedFrom"] == res.unit_iri


def test_ids_are_deterministic_and_scope_keyed():
    s = _store()
    res = _writer(s).run([_unit(1, DEC)])[0]
    ctx = _ctx(s)
    assert res.unit_iri == s.resolve(R.unit_id(ctx.project, "code:pkg", _unit(1, DEC).ref.key))
    other = R.unit_id(s.resolve("scope/S-other"), "code:pkg", _unit(1, DEC).ref.key)
    assert s.resolve(other) != res.unit_iri
    body = s.objects[s.versions[res.pass_iri]].decode()
    assert res.pass_iri == s.resolve(R.pass_id(res.unit_iri, _unit(1, DEC).ref.rev,
                                               R.sha256_text(body)))


def test_claims_in_harvested_scope_with_derived_tag_and_no_marker():
    s = _store()
    w = _writer(s)
    res = w.run([_unit(1, DEC), _unit(2, ISS)])
    rec_ids = {s.resolve(R.construal_id(r.pass_iri)) for r in res}
    for t in ("ibis:Issue", "ibis:Position", "ibis:Argument", "memory:Evidence"):
        docs = _creates(s, t)
        assert docs
        for d in docs:
            assert d["dcterms:isPartOf"] == w.ctx.harvested
            assert d["dcterms:subject"] == TAGS[R.TAG_DERIVED]
            assert d["prov:wasDerivedFrom"] in rec_ids
            assert nm_lines.match_marker("claim_marker", d["dcterms:description"]) is None
    dec = [n for n in s.of_type("Decision").values()]
    assert len(dec) == 1 and dec[0]["edges"]["dcterms:isPartOf"] == [w.ctx.harvested]
    ev = _creates(s, "memory:Evidence")
    assert {e["memory:uri"] for e in ev} == {_unit(1, DEC).canonical_url, _unit(2, ISS).canonical_url}


def test_open_issue_not_resolved_and_no_decision():
    s = _store()
    _writer(s).run([_unit(2, ISS)])
    assert "IBISResolveIssue" not in s.tool_names() and "DecisionCreate" not in s.tool_names()


def test_pass_and_unit_lines_parse_against_registry():
    s = _store()
    res = _writer(s).run([_unit(1, DEC)])[0]
    unit_line = nm_lines.parse(s.nodes[res.unit_iri]["props"]["dcterms:description"])
    pass_line = nm_lines.parse(s.nodes[res.pass_iri]["props"]["dcterms:description"])
    assert unit_line and unit_line.kind == "nm-unit"
    assert pass_line and pass_line.kind == "nm-pass"
    body = s.objects[s.versions[res.pass_iri]].decode()
    assert pass_line.fields["sha256"] == R.sha256_text(body)
    assert pass_line.fields["unit"] == res.unit_iri


def test_long_sentence_keeps_the_line_last():
    """A description over 1 KB is cut in its sentence, and the sentence is a
    single line before and after the cut, so the nm- line stays last."""
    from neptune_memory.backfill import records as RR
    line = nm_lines.render("nm-unit", {"source_key": "code:pkg", "unit_key": "code:pkg:x"})
    text = RR._describe("A title\nwith a break " + "y" * 2000, line)
    assert len(text.encode()) <= 1024 and text.count("\n") == 1 and text.endswith(line)
    assert nm_lines.parse(text)


def test_human_titles_machine_line_last():
    s = _store()
    res = _writer(s).run([_unit(1, DEC)])[0]
    for nid in (res.unit_iri, res.pass_iri):
        desc = s.nodes[nid]["props"]["dcterms:description"]
        assert desc.splitlines()[-1].startswith("nm-")
        assert not desc.splitlines()[0].startswith("nm-")
    assert s.nodes[res.unit_iri]["props"]["dcterms:title"] == "pkg: change 1"
    assert s.nodes[res.pass_iri]["props"]["dcterms:title"].startswith("pkg: change 1 (copy of ")


# ── replay and resume ───────────────────────────────────────────────────────

@pytest.mark.parametrize("shape", ["dict", "raise"])
def test_duplicate_create_is_present_in_both_reply_shapes(shape):
    """server.CreateEntity answers a duplicate @id with an error payload
    (``{"error": "Entity already exists: ..."}``, @_handle_graph_errors); a
    direct graph call raises GraphError. The writer treats both as present
    (a double that only raised would miss the first)."""
    s = _store()
    s.duplicate_shape = shape
    _writer(s).run([_unit(1, DEC)])
    stamp = next(n for n, v in s.nodes.items() if v["type"] == "Resource"
                 and v["edges"].get("dcterms:subject") == [TAGS[R.TAG_CONSTRUED]])
    del s.nodes[stamp]                       # force the claim path to run again
    w = _writer(s)
    st = w.stage([_unit(1, DEC)])
    # Create every claim node again: each must read as already present.
    rec = s.record(s.resolve(R.construal_id(st[0].pass_iri)))
    uc = R.load_construal(s.load_json(rec["source"]).decode(), _unit(1, DEC).ref.key)
    w._claims(st[0], uc, created_record=True)   # skips the resume read on purpose
    assert st[0].result.blocked is None
    assert len(s.of_type("Issue")) == 1 and len(s.of_type("Decision")) == 1


@pytest.mark.parametrize("how", ["payload", "raise"])
def test_create_failure_blocks_only_its_unit(how):
    """A create that fails for another reason than a duplicate blocks only
    its own unit [transient]; the batch's other units are written."""
    s = _store()
    real = s.create

    def create(doc):
        if doc["@type"] == "ibis:Issue" and "Keep Y" in doc["dcterms:description"]:
            if how == "raise":
                raise RuntimeError("connection reset by the graph")
            return {"error": "reference_target_missing: a target is gone"}
        return real(doc)
    s.create = create
    res = _writer(s).run([_unit(1, DEC), _unit(2, ISS)])
    assert res[0].blocked is None and res[0].construed
    assert res[1].blocked and res[1].blocked.cause == "write-failed"
    assert res[1].blocked.verdict_class == "transient" and owner_text_ok(res[1].blocked.owner_line)


@pytest.mark.parametrize("call", ["update_body", "resolve_issue", "decisions_for",
                                  "decision_create", "issue_state"])
def test_store_exception_blocks_only_its_unit(call):
    """A store call that raises (a graph or network error) blocks only the
    unit it was for [transient]; the batch's other units are written."""
    s = _store()
    real = getattr(s, call)
    victim = _unit(1, DEC)
    if call in ("decisions_for", "issue_state"):
        # A first write creates the Issue and so sends neither
        # read; a replay of a written unit (its stamp gone) still does.
        _writer(s).run([victim])
        _drop_stamps(s)

    def boom(*a, **k):
        target = a[0] if a else ""
        if call == "update_body" and "change 1" not in s.nodes[target]["props"]["dcterms:title"]:
            return real(*a, **k)
        raise RuntimeError("connection reset by the graph")
    setattr(s, call, boom)
    res = _writer(s).run([victim, _unit(3, "c3\nDECISION: Use Z? => No\n")]
                         if call == "update_body" else [victim, _unit(2, ISS)])
    assert res[0].blocked and res[0].blocked.cause == "write-failed", res[0].blocked
    assert res[0].blocked.verdict_class == "transient"
    assert res[1].blocked is None and res[1].construed


def test_unit_missing_from_the_construal_blocks_only_that_unit(monkeypatch):
    s = _store()
    w = _writer(s)
    real = w._construe
    monkeypatch.setattr(w, "_construe", lambda todo: {
        k: v for k, v in real(todo).items() if not k.endswith(_unit(2, ISS).ref.unit_id)})
    res = w.run([_unit(1, DEC), _unit(2, ISS)])
    assert res[0].blocked is None
    assert res[1].blocked and res[1].blocked.cause == "construal-missing"


def test_replay_creates_nothing_and_never_calls_the_model(tmp_path, monkeypatch):
    log = tmp_path / "c.jsonl"
    monkeypatch.setenv("NM_CONSTRUER_LOG", str(log))
    s = _store()
    _writer(s).run([_unit(1, DEC), _unit(2, ISS)])
    n_nodes, n_calls = len(s.nodes), len(log.read_text().splitlines())
    s.calls.clear()
    w2 = _writer(s, "drift")
    res = w2.run([_unit(1, DEC), _unit(2, ISS)])
    assert all(r.blocked is None for r in res)
    assert len(s.nodes) == n_nodes
    assert not [c for c in s.calls if c[0] in ("ResourceUpdate", "S3Put", "IBISResolveIssue",
                                                "DecisionCreate")]
    assert len(log.read_text().splitlines()) == n_calls and w2.construer_calls == 0


@pytest.mark.parametrize("point", ["after_issue", "after_position", "after_argument",
                                   "after_evidence", "after_resolve", "after_decision"])
def test_crash_mid_chain_resumes_from_stored_record(point, monkeypatch, tmp_path):
    """Crash at claim 1 (``NM_FAULT_MODE=exit``), rerun with a drifting stub:
    0 model calls, 1 node per id, the chain equals the stored record."""
    log = tmp_path / "c.jsonl"
    monkeypatch.setenv("NM_CONSTRUER_LOG", str(log))
    s = _store()
    monkeypatch.setenv("NM_FAULT_AT", f"{point}:1")
    monkeypatch.setenv("NM_FAULT_MODE", "exit")
    from neptune_memory.backfill import faults
    monkeypatch.setattr(faults, "_fired", False)
    with pytest.raises(SystemExit):
        _writer(s).run([_unit(1, DEC)])
    monkeypatch.delenv("NM_FAULT_AT")
    calls_before = len(log.read_text().splitlines())
    w2 = _writer(s, "drift", token_requeued=(point == "after_resolve"))
    res = w2.run([_unit(1, DEC)])[0]
    assert res.blocked is None, res.blocked
    assert len(log.read_text().splitlines()) == calls_before and w2.construer_calls == 0
    for t in ("Issue", "Position", "Argument", "Evidence", "Decision"):
        assert len(s.of_type(t)) == 1, t
    dec = next(iter(s.of_type("Decision").values()))
    assert dec["props"]["memory:answer"] == "Yes"        # the stored answer, not the drift
    ev = coverage.source_evidence(s.read, s.load_json, s.resolve, _ctx(s).project,
                                  {"_iri": _ctx(s).registration, "source_key": "code:pkg"})
    assert ev.manifest is None  # no manifest here; chain checked below
    rec = s.record(s.resolve(R.construal_id(res.pass_iri)))
    uc = R.load_construal(s.load_json(rec["source"]).decode(), _unit(1, DEC).ref.key)
    assert coverage.chain_complete(s.read, R.plan_claims(res.pass_iri, 0, uc, s.resolve), {})


def test_construal_record_loser_discards_own_batch():
    """Another writer created the construal record first with other
    output; this writer writes the claims of the stored record only."""
    s = _store()
    w = _writer(s)
    staged = w.stage([_unit(1, DEC)])
    st = staged[0]
    other = R.redacted_construal(construal.UnitConstrual(
        unit=st.unit.ref.key, decisions=[construal.Decision(
            question="Use Z?", answer="No", argument=construal.Argument(
                claim="No", warrant="w", citations=[construal.Citation(quote="c1 body")]))]),
        lambda x: x)
    data = R.construal_json(other)
    rid = s.resolve(R.construal_id(st.pass_iri))
    uri = s.upload_json(rid, "x.json", data.encode())
    s.create(R.construal_doc(w.ctx, rid, st.pass_iri, uri, R.sha256_text(data), 1, {}))
    # This writer's model call happened before it lost (the record existed
    # only after its _stored() check): simulate by forcing the fresh path.
    monkey_stored = w._stored
    w._stored = lambda st_: None
    res = w.write(staged)[0]
    w._stored = monkey_stored
    assert res.blocked is None
    qs = [n["props"]["memory:question"] for n in s.of_type("Decision").values()]
    assert qs == ["Use Z?"]


def test_construal_record_sha_mismatch_blocks_unit():
    s = _store()
    w = _writer(s)
    res = w.run([_unit(1, DEC)])[0]
    rec = s.record(s.resolve(R.construal_id(res.pass_iri)))
    s.objects[rec["source"]] = b'{"schema_version":1,"units":[]}'
    stamp = s.resolve(R.stamp_id(res.pass_iri))
    del s.nodes[stamp]
    again = _writer(s).run([_unit(1, DEC)])[0]
    assert again.blocked and again.blocked.cause == "construal-unreadable"
    assert owner_text_ok(again.blocked.owner_line)


def test_torn_claim_node_blocks_and_is_not_covered():
    s = _store()
    res = _writer(s).run([_unit(1, DEC)])[0]
    issue = next(iter(s.of_type("Issue")))
    s.torn.add(issue)
    del s.nodes[s.resolve(R.stamp_id(res.pass_iri))]
    again = _writer(s).run([_unit(1, DEC)])[0]
    assert again.blocked and again.blocked.cause == "torn"
    assert again.blocked.verdict_class == "config"


# ── the resolve CAS is the Decision token ───────────────────────────────────

def _resolved_without_decision():
    s = _store()
    w = _writer(s)
    w.run([_unit(1, DEC)])
    for d in list(s.of_type("Decision")):
        del s.nodes[d]
    stamp = next(n for n, v in s.nodes.items() if v["type"] == "Resource"
                 and v["edges"].get("dcterms:subject") == [TAGS[R.TAG_CONSTRUED]])
    del s.nodes[stamp]
    s.calls.clear()
    return s


def test_resolved_by_other_attempt_waits_one_requeue():
    s = _resolved_without_decision()
    res = _writer(s).run([_unit(1, DEC)])[0]
    assert isinstance(res.blocked, W.TokenLost)
    assert "DecisionCreate" not in s.tool_names() and "IBISResolveIssue" not in s.tool_names()
    assert owner_text_ok(res.blocked.owner_line)


def test_requeued_attempt_creates_the_missing_decision():
    s = _resolved_without_decision()
    res = _writer(s, token_requeued=True).run([_unit(1, DEC)])[0]
    assert res.blocked is None
    assert s.tool_names().count("DecisionCreate") == 1 and len(s.of_type("Decision")) == 1


def test_requeued_attempt_writes_the_stamp_after_the_missing_decision():
    """The requeued replay goes on past the
    Decision to the construed stamp, so the unit's chain is complete; the
    first attempt's wait wrote no stamp."""
    s = _resolved_without_decision()
    first = _writer(s).run([_unit(1, DEC)])[0]
    assert isinstance(first.blocked, W.TokenLost)
    assert s.resolve(R.stamp_id(first.pass_iri)) not in s.nodes
    res = _writer(s, token_requeued=True).run([_unit(1, DEC)])[0]
    assert res.blocked is None
    assert s.resolve(R.stamp_id(res.pass_iri)) in s.nodes
    rec = s.record(s.resolve(R.construal_id(res.pass_iri)))
    uc = R.load_construal(s.load_json(rec["source"]).decode(), _unit(1, DEC).ref.key)
    assert coverage.chain_complete(s.read, R.plan_claims(res.pass_iri, 0, uc, s.resolve), {})


def test_decision_found_by_preread_is_not_recreated():
    s = _store()
    _writer(s).run([_unit(1, DEC)])
    stamp = next(n for n, v in s.nodes.items() if v["type"] == "Resource"
                 and v["edges"].get("dcterms:subject") == [TAGS[R.TAG_CONSTRUED]])
    del s.nodes[stamp]
    s.calls.clear()
    res = _writer(s).run([_unit(1, DEC)])[0]
    assert res.blocked is None and "DecisionCreate" not in s.tool_names()


# ── body ─────────────────────────────────────────────────────────

def test_unit_never_versioned_and_resync_adds_pass_only():
    s = _store()
    w = _writer(s)
    first = w.run([_unit(1, DEC)])[0]
    unit_props = dict(s.nodes[first.unit_iri]["props"])
    # A unit whose content changes under the same key: here a code unit with
    # a new rev (the same key, a later revision).
    later = _unit(1, DEC + "more\n", rev="ff" * 20)
    second = _writer(s).run([later])[0]
    assert second.unit_iri == first.unit_iri and second.pass_iri != first.pass_iri
    assert first.unit_iri not in s.versions
    assert s.nodes[first.unit_iri]["props"] == unit_props
    assert s.nodes[second.pass_iri]["edges"]["memory:precededBy"] == [first.pass_iri]
    assert coverage.newest_passes(s.read, [first.unit_iri])[first.unit_iri]["id"] == second.pass_iri


def test_code_same_sha_new_hash_refused():
    s = _store()
    _writer(s).run([_unit(1, DEC)])
    before = len(s.of_type("Resource"))
    changed = _unit(1, DEC + "tampered\n")
    res = _writer(s).run([changed])[0]
    assert res.blocked and res.blocked.cause == "body-changed"
    assert res.blocked.verdict_class == "config" and owner_text_ok(res.blocked.owner_line)
    assert len(s.of_type("Resource")) == before          # no second pass


def test_pass_body_replay_same_sha_is_already_written():
    s = _store()
    w = _writer(s)
    staged = w.stage([_unit(1, DEC)])
    puts = s.tool_names().count("ResourceUpdate")
    w._write_body(staged[0].unit.ref.key, staged[0].pass_iri, staged[0].body, staged[0].sha)
    assert s.tool_names().count("ResourceUpdate") == puts


def test_pass_body_replay_sha_mismatch_blocks():
    s = _store()
    w = _writer(s)
    st = w.stage([_unit(1, DEC)])[0]
    with pytest.raises(W.WriteBlocked) as exc:
        w._write_body(st.unit.ref.key, st.pass_iri, st.body + "x", R.sha256_text(st.body + "x"))
    assert exc.value.cause == "body-changed"


# ── git's shortened blob ids ───────────────────────────────────────────────
# A re-read of one commit must not block "body-changed" when the mirror grew
# and git shortened its blob ids to 9 characters where the pass had 8.

_BLOB_A = "b11459b26d8a4f2e9c0e1f3a5b7c9d0e2f4a6b8c"
_BLOB_B = "0123456789abcdef0123456789abcdef01234567"
_BLOB_C = "fedcba9876543210fedcba9876543210fedcba98"


def _diff(n, m=None, change="+new"):
    """DEC plus a two-file diff whose blob ids git shortened to ``n``
    characters (``m`` for the last id: git lengthens an id that would be
    ambiguous); ``change`` is the first file's added line."""
    m = m or n
    return (DEC + "\ndiff --git a/x.c b/x.c\n"
            f"index {_BLOB_A[:n]}..{_BLOB_B[:n]} 100644\n"
            "--- a/x.c\n+++ b/x.c\n@@ -1 +1 @@\n-old\n" + change + "\n"
            "diff --git a/y.c b/y.c\nnew file mode 100644\n"
            f"index {'0' * n}..{_BLOB_C[:m]}\n"
            "--- /dev/null\n+++ b/y.c\n@@ -0,0 +1 @@\n+y\n")


def test_normalise_code_body_cuts_only_index_line_ids():
    body = (f"commit {_BLOB_A}\nAuthor: a <a@x>\n\n    index {_BLOB_A}..{_BLOB_B} 100644\n"
            f"index {_BLOB_A}..{_BLOB_B} 100644\nindex {_BLOB_A},{_BLOB_C}..{_BLOB_B}\n"
            f"index {_BLOB_A[:9]}..{_BLOB_B[:9]}\n+index {_BLOB_A}..{_BLOB_B}\n"
            f" index {_BLOB_A}..{_BLOB_B}\n")
    out = R.normalise_code_body(body)
    assert out.split("\n") == [
        f"commit {_BLOB_A}", "Author: a <a@x>", "",
        f"    index {_BLOB_A}..{_BLOB_B} 100644",      # the message: indented, kept
        f"index {_BLOB_A[:7]}..{_BLOB_B[:7]} 100644",
        f"index {_BLOB_A[:7]},{_BLOB_C[:7]}..{_BLOB_B[:7]}",
        f"index {_BLOB_A[:7]}..{_BLOB_B[:7]}",
        f"+index {_BLOB_A}..{_BLOB_B}",                 # diff content: kept
        f" index {_BLOB_A}..{_BLOB_B}", ""]
    assert R.CANON_ABBREV == 7
    for n in (7, 8, 9, 12, 40):
        assert R.normalise_code_body(_diff(n)) == R.normalise_code_body(_diff(8)), n
    assert R.normalise_code_body(_diff(9, change="+other")) != R.normalise_code_body(_diff(8))


def test_same_code_body_finds_the_exact_shorter_copy():
    for stored in (7, 8, 9, 40):
        for again in (stored, 9, 40):
            if again < stored:
                continue
            got = R.same_code_body(_diff(again), R.sha256_text(_diff(stored)))
            assert got == _diff(stored), (stored, again)
    # A real change, a longer stored copy, or one id lengthened: no match.
    assert R.same_code_body(_diff(40, change="+other"), R.sha256_text(_diff(8))) is None
    assert R.same_code_body(_diff(8), R.sha256_text(_diff(9))) is None
    assert R.same_code_body(_diff(40), R.sha256_text(_diff(8, 9))) is None


@pytest.mark.parametrize("first,again", [(8, 9), (8, 40), (9, 8), (40, 40), (8, 8)])
def test_code_same_commit_other_id_length_is_the_same_body(first, again):
    """A versioned pass is left as it is: no block, no second pass, no
    second version, and its stored text is the first read's."""
    s = _store()
    one = _writer(s).run([_unit(1, _diff(first))])[0]
    assert one.blocked is None
    resources, updates = len(s.of_type("Resource")), s.tool_names().count("ResourceUpdate")
    _drop_stamps(s)                                    # so the second run re-reads it
    two = _writer(s).run([_unit(1, _diff(again))])[0]
    assert two.blocked is None, two.blocked
    assert two.pass_iri == one.pass_iri and two.unit_iri == one.unit_iri
    assert len(s.of_type("Resource")) == resources     # the stamp again, no second pass
    assert s.tool_names().count("ResourceUpdate") == updates
    assert s.body_text(one.pass_iri) == _diff(first)


def test_code_same_commit_one_lengthened_id_uses_the_stored_copy():
    """git lengthens an id that would be ambiguous, so no single cut length
    gives the stored hash; the stored copy, normalised, decides."""
    s = _store()
    one = _writer(s).run([_unit(1, _diff(8, 9))])[0]
    _drop_stamps(s)
    two = _writer(s).run([_unit(1, _diff(40))])[0]
    assert two.blocked is None, two.blocked
    assert two.pass_iri == one.pass_iri and s.body_text(one.pass_iri) == _diff(8, 9)


def test_code_same_commit_real_change_is_still_body_changed():
    s = _store()
    _writer(s).run([_unit(1, _diff(8))])
    _drop_stamps(s)
    before = len(s.of_type("Resource"))
    res = _writer(s).run([_unit(1, _diff(9, change="+other"))])[0]
    assert res.blocked and res.blocked.cause == "body-changed"
    assert "line 10 differs" in str(res.blocked) and res.blocked.owner_line == W.BODY_CHANGED_CODE
    assert len(s.of_type("Resource")) == before


def test_code_change_outside_ids_reads_no_stored_copy():
    """A changed text whose length no id lengths can explain
    (lines added or cut, or no index line at all) is refused without an S3
    read."""
    s = _store()
    _writer(s).run([_unit(1, _diff(8)), _unit(2, DEC)])
    _drop_stamps(s)
    gets = s.s3_gets
    w = _writer(s)
    staged = w.stage([_unit(1, _diff(9) + "added line\n" * 20), _unit(2, DEC + "more\n")])
    assert staged == [] and [b.blocked.cause for b in w.blocked] == ["body-changed"] * 2
    assert s.s3_gets == gets
    assert all("length differs" in str(b.blocked) for b in w.blocked)
    assert R.ids_could_explain(_diff(40), len(_diff(8)))
    assert not R.ids_could_explain(DEC, len(DEC))


def test_body_changed_owner_line_promises_no_retry():
    """The 11-29 owner line said "The next run reads it again"; a re-read of
    the same version gives the same text, so it would stop again."""
    for line in (W.BODY_CHANGED, W.BODY_CHANGED_CODE):
        assert owner_text_ok(line)
        assert "next run" not in line.lower() and "compare the two" in line
        # executor.first_held names the first sentence; both keep it.
        assert line.split(". ")[0] == W.BODY_CHANGED.split(". ")[0]
    # Git is named on a code re-read only (any adapter can meet BODY_CHANGED).
    assert "git" not in W.BODY_CHANGED.lower() and "shortened ids" in W.BODY_CHANGED_CODE


def _pass_without_version(s, monkeypatch, text):
    """A pass created and stopped before its body (7fa49391 on 11-25)."""
    from neptune_memory.backfill import faults
    monkeypatch.setenv("NM_FAULT_AT", "after_pass_create")
    monkeypatch.setenv("NM_FAULT_MODE", "exit")
    monkeypatch.setattr(faults, "_fired", False)
    with pytest.raises(SystemExit):
        _writer(s).run([_unit(1, text)])
    monkeypatch.delenv("NM_FAULT_AT")
    (pass_iri,) = [n for n, v in s.nodes.items() if "nm-pass" in str(
        v["props"].get("dcterms:description"))]
    assert pass_iri not in s.versions
    return pass_iri


def test_unversioned_pass_gets_its_first_version_under_the_same_pass(monkeypatch):
    s = _store()
    pass_iri = _pass_without_version(s, monkeypatch, _diff(8))
    passes = len([n for n in s.nodes if "nm-pass" in str(s.nodes[n]["props"].get(
        "dcterms:description"))])
    res = _writer(s).run([_unit(1, _diff(9))])[0]
    assert res.blocked is None, res.blocked
    assert res.pass_iri == pass_iri and res.construed
    # The exact text the pass line's hash names, not the 9-character read.
    assert s.body_text(pass_iri) == _diff(8)
    line = nm_lines.parse(s.nodes[pass_iri]["props"]["dcterms:description"])
    assert line.fields["sha256"] == s.body_sha(pass_iri) == R.sha256_text(_diff(8))
    assert len([n for n in s.nodes if "nm-pass" in str(s.nodes[n]["props"].get(
        "dcterms:description"))]) == passes
    assert s.resolve(R.stamp_id(pass_iri)) in s.nodes


def test_unversioned_pass_with_a_real_change_is_body_changed(monkeypatch):
    s = _store()
    pass_iri = _pass_without_version(s, monkeypatch, _diff(8))
    res = _writer(s).run([_unit(1, _diff(9, change="+other"))])[0]
    assert res.blocked and res.blocked.cause == "body-changed"
    assert "no saved copy" in str(res.blocked) and res.blocked.owner_line == W.BODY_CHANGED_CODE
    assert pass_iri not in s.versions


def test_construed_pass_without_stamp_finishes_on_a_reread_with_other_ids(monkeypatch, tmp_path):
    """ca1c1825 on 11-25: v/1 and its construal record written, the run
    stopped before the claims' stamp, so coverage read it again; that read
    now finishes the stored claims under the same pass, with no model call."""
    log = tmp_path / "c.jsonl"
    monkeypatch.setenv("NM_CONSTRUER_LOG", str(log))
    from neptune_memory.backfill import faults
    s = _store()
    monkeypatch.setenv("NM_FAULT_AT", "after_issue:1")
    monkeypatch.setenv("NM_FAULT_MODE", "exit")
    monkeypatch.setattr(faults, "_fired", False)
    with pytest.raises(SystemExit):
        _writer(s).run([_unit(1, _diff(8))])
    monkeypatch.delenv("NM_FAULT_AT")
    calls = len(log.read_text().splitlines())
    w2 = _writer(s, "drift")
    res = w2.run([_unit(1, _diff(9))])[0]
    assert res.blocked is None, res.blocked
    assert w2.construer_calls == 0 and len(log.read_text().splitlines()) == calls
    assert s.resolve(R.stamp_id(res.pass_iri)) in s.nodes
    assert s.body_text(res.pass_iri) == _diff(8)
    rec = s.record(s.resolve(R.construal_id(res.pass_iri)))
    uc = R.load_construal(s.load_json(rec["source"]).decode(), _unit(1, DEC).ref.key)
    assert coverage.chain_complete(s.read, R.plan_claims(res.pass_iri, 0, uc, s.resolve), {})


def test_adopts_existing_concept_by_url():
    s = _store()
    u = _unit(1, DEC)
    existing = s.plant("resource/R-legacy0000001", "Resource",
                       {"dcterms:source": u.canonical_url},
                       {"dcterms:isPartOf": [s.resolve("scope/S-proj")]})
    res = _writer(s).run([u])[0]
    assert res.adopted and res.unit_iri == existing
    assert not [d for d in _creates(s) if d.get("dcterms:source") == u.canonical_url]


def test_embedding_failure_is_recorded_per_node():
    s = _store()
    w = _writer(s)
    st = w.stage([_unit(1, DEC)])[0]
    issue = s.resolve(R.plan_claims(st.pass_iri, 0, construal.UnitConstrual(
        unit=st.unit.ref.key, decisions=[construal.Decision(
            question="Use X?", answer="Yes", argument=construal.Argument(
                claim="Yes", warrant="w", citations=[construal.Citation(quote="x")]))]))[0].issue)
    s.fail_embed.add(s.resolve(issue))
    res = w.write([st])[0]
    assert issue in res.unembedded


# ── manifest and coverage ───────────────────────────────────────────────────

def _manifested(s, units, *, run="scope/S-run1"):
    w = _writer(s)
    res = w.run(units)
    run_iri = s.add_scope(run)
    s.context[run_iri] = s.resolve("scope/S-proj")
    entries = [{"key": u.ref.key, "cursor": u.ref.unit_id, "lookback": False,
                "unit": r.unit_iri, "rev": u.ref.rev} for u, r in zip(units, res)]
    w.write_manifest(run_iri, entries, {"origin": "code", "until": units[-1].ref.unit_id,
                                        "contiguous": True, "exhausted": True})
    return res


def _reg(s, watermark=None):
    return {"_iri": s.resolve("entity/X-reg"), "source_key": "code:pkg", "enabled": True,
            "watermark": watermark, "watermark_kind": "git-sha"}


def _ev(s, reg=None):
    return coverage.source_evidence(s.read, s.load_json, s.resolve, s.resolve("scope/S-proj"),
                                    reg or _reg(s))


def test_manifest_written_once_and_read_back():
    s = _store()
    units = [_unit(1, DEC), _unit(2, ISS)]
    _manifested(s, units)
    mans = [d for d in _creates(s) if d["dcterms:subject"] == TAGS[R.TAG_MANIFEST]]
    assert len(mans) == 1
    line = nm_lines.parse(mans[0]["dcterms:description"])
    assert line.kind == "nm-manifest" and line.fields["units"] == 2
    ev = _ev(s)
    assert [u.key for u in ev.manifest.units] == [u.ref.key for u in units]
    assert ev.covered == frozenset(u.ref.key for u in units)
    assert ev.counters.get("uncovered") == 0 and ev.fetched == 2


def test_a_construal_fetch_that_fails_is_repeated_or_raised_never_silently_malformed():
    """A construal object whose fetch fails transiently (S3
    throttling, a dropped connection, expired keys; likelier with 12
    concurrent fetches) is fetched again; if the repeat fails the same way the
    check raises (coverage.FetchFailed) instead of counting the object
    malformed. An object that cannot be read at all stays malformed."""
    from botocore.exceptions import ClientError, EndpointConnectionError
    s = _store()
    units = [_unit(1, DEC), _unit(2, ISS)]
    _manifested(s, units)
    keys = frozenset(u.ref.key for u in units)
    orig = s.load_json

    def failing(times, exc):
        left = {"n": times}

        def lj(uri):
            if "construal-" in uri and left["n"] > 0:
                left["n"] -= 1
                raise exc
            return orig(uri)
        return lj
    slow = ClientError({"Error": {"Code": "SlowDown", "Message": "slow down"},
                        "ResponseMetadata": {"HTTPStatusCode": 503}}, "GetObject")
    s.load_json = failing(1, slow)
    ev = _ev(s)
    assert ev.covered == keys and not ev.counters.get("malformed")
    s.load_json = failing(1, EndpointConnectionError(endpoint_url="https://s3"))
    assert _ev(s).covered == keys
    s.load_json = failing(4, slow)
    with pytest.raises(coverage.FetchFailed):
        _ev(s)
    missing = ClientError({"Error": {"Code": "NoSuchKey", "Message": "gone"},
                           "ResponseMetadata": {"HTTPStatusCode": 404}}, "GetObject")
    s.load_json = failing(1, missing)
    ev = _ev(s)
    assert len(ev.covered) == 1 and ev.counters["malformed"] == 1
    s.load_json = failing(1, ValueError("Content exceeds 5242880 byte limit"))
    assert _ev(s).counters["malformed"] == 1
    assert coverage.transient(RuntimeError("An error occurred (ExpiredToken)"))
    assert not coverage.transient(ValueError("sha mismatch"))


def test_missing_stamp_is_not_covered():
    s = _store()
    res = _manifested(s, [_unit(1, DEC), _unit(2, ISS)])
    del s.nodes[s.resolve(R.stamp_id(res[1].pass_iri))]
    ev = _ev(s)
    assert ev.covered == frozenset({_unit(1, DEC).ref.key})
    assert ev.counters["uncovered"] == 1


def test_resolved_issue_without_decision_is_not_covered():
    s = _store()
    _manifested(s, [_unit(1, DEC)])
    for d in list(s.of_type("Decision")):
        del s.nodes[d]
    assert _ev(s).covered == frozenset()


def test_two_live_decisions_count_duplicate_ids():
    s = _store()
    _manifested(s, [_unit(1, DEC)])
    did, dec = next(iter(s.of_type("Decision").items()))
    s.nodes[did + "-twin"] = {**dec, "seq": 10_000}
    ev = _ev(s)
    assert ev.counters.get("duplicate_ids") == 1 and ev.covered == frozenset()
    s.nodes[did + "-twin"]["edges"] = dict(dec["edges"], **{"memory:status": [STATUS_SUPERSEDED]})
    assert _ev(s).covered == frozenset({_unit(1, DEC).ref.key})


def test_pass_fork_counted_and_tag_not_used():
    s = _store()
    res = _manifested(s, [_unit(1, DEC)])
    p = s.nodes[res[0].pass_iri]
    s.nodes[res[0].pass_iri + "-fork"] = {**p, "edges": dict(p["edges"], **{"memory:precededBy": []}),
                                           "seq": 10_000}
    ev = _ev(s)
    assert ev.counters.get("duplicate_ids") == 1 and ev.covered == frozenset()
    del s.nodes[res[0].pass_iri + "-fork"]
    s.nodes[res[0].pass_iri]["edges"]["dcterms:subject"] = []   # removing the tag changes nothing
    assert _ev(s).covered == frozenset({_unit(1, DEC).ref.key})


def test_overwritten_pass_line_is_malformed():
    s = _store()
    res = _manifested(s, [_unit(1, DEC)])
    s.nodes[res[0].pass_iri]["props"]["dcterms:description"] = "hello\nnm-pass v2 | unit=x"
    ev = _ev(s)
    assert ev.counters.get("malformed") == 1 and ev.covered == frozenset()


def test_summary_overwrite_without_line_is_malformed():
    """A chat ResourceUpdate(summary=...) replaces the description with
    no nm- line at all: still a pass of the unit, counted malformed."""
    s = _store()
    res = _manifested(s, [_unit(1, DEC)])
    s.nodes[res[0].pass_iri]["props"]["dcterms:description"] = "hello"
    ev = _ev(s)
    assert ev.counters.get("malformed") == 1 and ev.covered == frozenset()


def test_tag_without_chain_is_not_covered():
    """A pass tagged construed by hand, with no construal record or stamp."""
    s = _store()
    w = _writer(s)
    w.stage([_unit(1, DEC)])
    run = s.add_scope("scope/S-run1")
    s.context[run] = s.resolve("scope/S-proj")
    st_unit = s.resolve(R.unit_id(s.resolve("scope/S-proj"), "code:pkg", _unit(1, DEC).ref.key))
    w.write_manifest(run, [{"key": _unit(1, DEC).ref.key, "cursor": _unit(1, DEC).ref.unit_id,
                            "unit": st_unit, "rev": _unit(1, DEC).ref.rev}],
                     {"origin": "code", "until": _unit(1, DEC).ref.unit_id, "contiguous": True,
                      "exhausted": True})
    pas = coverage.newest_passes(s.read, [st_unit])[st_unit]["id"]
    s.nodes[pas]["edges"]["dcterms:subject"].append(TAGS[R.TAG_CONSTRUED])
    assert _ev(s).covered == frozenset()


def test_manifest_sha_mismatch_is_malformed():
    s = _store()
    _manifested(s, [_unit(1, DEC)])
    m = next(d for d in _creates(s) if d["dcterms:subject"] == TAGS[R.TAG_MANIFEST])
    s.objects[m["dcterms:source"]] = b'{"schema_version":1,"units":[]}'
    ev = _ev(s)
    assert ev.manifest is None and ev.counters.get("malformed") == 1


def test_watermark_origin_seed_vs_gate():
    s = _store()
    assert coverage.watermark_origin(s.read, _reg(s)) is None
    assert coverage.watermark_origin(s.read, _reg(s, "ab" * 20)) == "seed"
    s.influenced[s.resolve("entity/X-reg")] = ["backfill registration code:pkg"]
    assert coverage.watermark_origin(s.read, _reg(s, "ab" * 20)) == "seed"
    s.influenced[s.resolve("entity/X-reg")].append(coverage.GATE_SUMMARY + "code:pkg")
    assert coverage.watermark_origin(s.read, _reg(s, "ab" * 20)) == "gate"


def test_prior_claims_for_a_url():
    s = _store()
    u = _unit(1, DEC)
    _writer(s).run([u])
    prior = coverage.prior_claims(s.read, [s.resolve("scope/S-harv"), s.resolve("scope/S-proj")],
                                  u.canonical_url)
    assert len(prior) == 1 and prior[0].startswith("'DECISION: Use X? => Yes' in pkg: change 1")
    assert not prior[0].startswith("[pass ")


def test_pass_read_truncated_fails_closed(monkeypatch):
    """A PASSES read that reaches its bound may have dropped the newest pass:
    it is never trusted: coverage counts it
    malformed and covers nothing; the writer refuses the unit."""
    monkeypatch.setattr(coverage, "READ_LIMIT", 1)
    s = _store()
    res = _manifested(s, [_unit(1, DEC)])
    later = _unit(1, DEC + "more\n", rev="ee" * 20)
    _writer(s).run([later])                       # two passes of one unit
    monkeypatch.setattr(coverage, "READ_LIMIT", 1)
    with pytest.raises(coverage.ReadTruncated):
        coverage.newest_passes(s.read, [res[0].unit_iri])
    ev = _ev(s)
    assert ev.counters.get("malformed", 0) >= 1 and ev.covered == frozenset()
    again = _writer(s).run([_unit(1, DEC + "third\n", rev="dd" * 20)])[0]
    assert again.blocked and again.blocked.cause == "read-truncated"


def test_issue_read_truncated_is_not_complete(monkeypatch):
    s = _store()
    res = _writer(s).run([_unit(1, DEC)])[0]
    rec = s.record(s.resolve(R.construal_id(res.pass_iri)))
    uc = R.load_construal(s.load_json(rec["source"]).decode(), _unit(1, DEC).ref.key)
    plans = R.plan_claims(res.pass_iri, 0, uc, s.resolve)
    assert coverage.chain_complete(s.read, plans, {})
    monkeypatch.setattr(coverage, "READ_LIMIT", 0)
    counters = {}
    assert not coverage.chain_complete(s.read, plans, counters)
    assert counters.get("malformed") == 1


def test_adoption_read_truncated_fails_closed(monkeypatch):
    monkeypatch.setattr(coverage, "ADOPTION_LIMIT", 1)
    rows = [{"id": "a", "source": "https://x/1", "uri": None},
            {"id": "b", "source": "https://x/2", "uri": None}]
    with pytest.raises(coverage.AdoptionTruncated):
        coverage.adoption_map(lambda q, p: rows, "p", ["https://x/1", "https://x/2"])


# ── delta construal prompt ──────────────────────────────────────────────────

def test_prior_claims_reach_prompt_read_only_and_are_not_grounded():
    u = construal.BatchUnit(key="code:pkg:1", text="DECISION: Use X? => Yes\n")
    p = construal.build_prompt([u], rules=RULES, prior={"code:pkg:1": ["We chose W earlier."]})
    assert "We chose W earlier." in p.text
    assert construal.PRIOR_HEADER.format(uid="u1") in p.text
    # Grounding checks the unit text only: a quote of a prior claim fails.
    assert not construal.grounded("We chose W earlier.", p.units[0].sent)


# ── static: one writer thread, no direct ResourceCreate/TaskCreate ──────────

def test_redaction_runs_on_the_writer_thread_only(tmp_path, monkeypatch):
    """detect-secrets keeps process-global settings and is not thread-safe
    (a concurrent scan raised 'dictionary changed size during iteration',
    reported as ScannerUnavailable): with k=4 every prompt is still built,
    and so redacted, on the writer's own thread."""
    from neptune_memory.backfill import redaction
    seen, real = set(), redaction.redact_harvested

    def spy(text, **kw):
        seen.add(threading.get_ident())
        return real(text, **kw)
    monkeypatch.setattr(redaction, "redact_harvested", spy)
    s = _store()
    w = _writer(s, "slow:0.05", concurrency=4, pool=construal.HostPool(tmp_path / "slots"),
                redact=spy)
    res = w.run([_unit(n, f"c{n}\nDECISION: Use {n}? => Yes\n") for n in range(1, 40)])
    assert all(r.blocked is None for r in res) and w.construer_calls == 4
    assert seen == {threading.get_ident()}


def test_graph_writes_from_one_thread_with_k4(tmp_path):
    s = _store()
    pool = construal.HostPool(tmp_path / "slots")
    w = _writer(s, "slow:0.05", concurrency=4, pool=pool)
    units = [_unit(n, f"c{n}\nDECISION: Use {n}? => Yes\n") for n in range(1, 30)]
    res = w.run(units)
    assert all(r.blocked is None for r in res)
    assert w.writer_threads == {threading.get_ident()}
    assert w.construer_calls == 3                    # 29 units in batches of <= 12


# ── status reads the writer's records (Deps.evidence) ──────────────────────

def _registry(s, watermark=None):
    from neptune_memory.backfill import registry
    reg = registry.Registry()
    reg.sources.append(dict(_reg(s, watermark), disabled="none", contract=2))
    return reg


def test_status_done_only_when_watermark_at_covered_prefix():
    from neptune_memory.backfill import status
    s = _store()
    units = [_unit(1, DEC), _unit(2, ISS)]
    _manifested(s, units)
    tip = units[-1].ref.unit_id
    s.influenced[s.resolve("entity/X-reg")] = [coverage.GATE_SUMMARY + "code:pkg"]

    def verdict(wm):
        reg = _registry(s, wm)
        ev = {k: status.from_coverage(v) for k, v in coverage.read_evidence(
            s.resolve("scope/S-proj"), reg, read=s.read, load_json=s.load_json,
            resolve=s.resolve).items()}
        return status.evaluate(reg, ev)
    assert verdict(None).verdict == "incomplete"
    rep = verdict(tip)
    assert rep.verdict == "done" and rep.exit_code == 0, rep.as_json()
    s.influenced.clear()                       # the same value, set by hand: a seed
    assert verdict(tip).verdict == "incomplete"


def test_status_names_the_one_missing_unit():
    from neptune_memory.backfill import status
    s = _store()
    units = [_unit(n, f"c{n}\nDECISION: Use {n}? => Yes\n") for n in range(1, 13)]
    res = _manifested(s, units)
    del s.nodes[s.resolve(R.stamp_id(res[6].pass_iri))]
    reg = _registry(s, units[-1].ref.unit_id)
    ev = {k: status.from_coverage(v) for k, v in coverage.read_evidence(
        s.resolve("scope/S-proj"), reg, read=s.read, load_json=s.load_json,
        resolve=s.resolve).items()}
    rep = status.evaluate(reg, ev)
    (src,) = [x for x in rep.sources if x["source_key"] == "code:pkg"]
    assert rep.verdict == "incomplete" and src["missing"] == [units[6].ref.key]
    assert src["enumerated"] == 12 and src["covered"] == 11


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-vs", "-p", "no:cacheprovider"]))


# ── halving, skipped units, call and token counts ─────────────────────────

class _CutsOff:
    """The fixed stub, but any batch holding a unit in ``bad`` is cut off
    (so that unit is cut off even alone); every answer reports 100 input and
    20 output tokens."""

    name = "cuts-off"

    def __init__(self, bad):
        self.bad = set(bad)
        self.inner = _stub_construer.StubConstruer("fixed")
        self.batches = []

    def describe(self):
        return self.inner.describe()

    def complete(self, prompt):
        keys = {u.key for u in prompt.units}
        self.batches.append(len(keys))
        usage = {"input_tokens": 100, "output_tokens": 20}
        if keys & self.bad:
            return construal.Completion(text="{", stop_reason="max_tokens", usage=usage)
        got = self.inner.complete(prompt)
        return construal.Completion(text=got.text, stop_reason=got.stop_reason, usage=usage)


def test_unit_cut_off_alone_is_skipped_and_the_rest_written():
    """The writer halves the cut-off batch; the one
    unit cut off alone is skipped (not blocked, nothing written for it) and
    the other units are construed and written."""
    s = _store()
    units = [_unit(1, DEC), _unit(2, ISS), _unit(3, DEC), _unit(4, "no decision\n")]
    bad = units[2].ref.key
    w = W.Writer(s, _ctx(s), construer=_CutsOff({bad}), rules=RULES)
    res = w.run(units)
    assert [r.unit_key for r in res] == [u.ref.key for u in units]
    assert res[2].skipped == construal.ItemFailure(bad, "construer-truncated",
                                                   construal.ITEM_TRUNCATED)
    assert res[2].blocked is None and not res[2].construed
    assert all(r.construed and r.blocked is None and r.skipped is None
               for i, r in enumerate(res) if i != 2)
    records = [d for d in _creates(s) if "nm-construal" in (d.get("dcterms:description") or "")]
    assert len(records) == 3  # none for the skipped unit
    assert w.construal_failed == {bad: res[2].skipped}


def test_construal_records_carry_each_batch_calls_and_tokens_once():
    """The batch's calls and tokens (the cut-off calls included)
    are on one construal record line, so summing the lines counts each call
    once and matches what the writer spent."""
    s = _store()
    units = [_unit(1, DEC), _unit(2, ISS), _unit(3, DEC), _unit(4, "no decision\n")]
    w = W.Writer(s, _ctx(s), construer=_CutsOff({units[3].ref.key}), rules=RULES)
    w.run(units)
    lines = [nm_lines.parse(d["dcterms:description"]) for d in _creates(s)
             if "nm-construal" in (d.get("dcterms:description") or "")]
    calls = sum(int(ln.fields.get("calls") or 0) for ln in lines)
    tokens = sum(int(ln.fields.get("tokens") or 0) for ln in lines)
    assert w.construer_calls > 1 and calls == w.construer_calls
    assert tokens == w.input_tokens + w.output_tokens == 120 * w.construer_calls
    assert sum(1 for ln in lines if "calls" in ln.fields) == 1


def test_calls_of_a_fully_skipped_batch_go_on_the_next_record():
    """A batch whose every unit was skipped makes
    no record; its calls and tokens ride on the next batch's first record,
    so the records still add up to what the writer spent."""
    s = _store()
    first = [_unit(1, DEC)]
    w = W.Writer(s, _ctx(s), construer=_CutsOff({first[0].ref.key}), rules=RULES)
    assert w.run(first)[0].skipped is not None
    assert w.construer_calls == 1  # cut off once, too short to split
    w.run([_unit(2, ISS)])
    lines = [nm_lines.parse(d["dcterms:description"]) for d in _creates(s)
             if "nm-construal" in (d.get("dcterms:description") or "")]
    assert len(lines) == 1 and lines[0].fields["calls"] == w.construer_calls == 2
    assert lines[0].fields["tokens"] == w.input_tokens + w.output_tokens == 240


def test_a_revoked_runs_manifest_is_not_the_sources_list():
    """A run stopped by hand may have listed the source (for example, an
    unbounded first read of many commits). Its manifest is passed over, so status reads the
    older run's list, or "not started" when there is none, never the stopped
    run's."""
    s = _store()
    _manifested(s, [_unit(1, DEC)], run="scope/S-run1")
    _manifested(s, [_unit(1, DEC), _unit(2, ISS)], run="scope/S-run2")
    proj = s.resolve("scope/S-proj")
    assert len(_ev(s).manifest.units) == 2
    ev = coverage.source_evidence(s.read, s.load_json, s.resolve, proj, _reg(s),
                                  skip_runs={s.resolve("scope/S-run2")})
    assert len(ev.manifest.units) == 1
    ev = coverage.source_evidence(s.read, s.load_json, s.resolve, proj, _reg(s),
                                  skip_runs={s.resolve("scope/S-run1"),
                                             s.resolve("scope/S-run2")})
    assert ev.manifest is None
    from types import SimpleNamespace
    got = coverage.read_evidence(proj, SimpleNamespace(sources=[_reg(s)]), read=s.read,
                                 load_json=s.load_json, resolve=s.resolve,
                                 skip_runs={s.resolve("scope/S-run2")})
    assert len(got["code:pkg"].manifest.units) == 1


# ── a write the attempt fence refused stops the writer ────────────────

def _lease_lost_at(s, method, when):
    """Make ``s.<method>`` raise ``graph.LeaseLost`` on the first call
    ``when(args)`` accepts; returns the number of store calls made before it."""
    real = getattr(s, method)
    seen = {}

    def fenced(*args, **kw):
        if "at" not in seen and when(args):
            seen["at"] = len(s.calls)
            raise graph.LeaseLost("the task's lease was lost; this write was not made")
        return real(*args, **kw)
    setattr(s, method, fenced)
    return seen


@pytest.mark.parametrize("method,when", [
    ("create", lambda a: a[0]["@type"] == "memory:Resource"),   # unit concept (stage)
    ("update_body", lambda a: True),                            # pass body (stage)
    ("record", lambda a: True),                                 # construal record read (write)
    ("create", lambda a: a[0]["@type"] == "ibis:Issue"),        # first claim (write)
    ("create", lambda a: a[0]["@type"] == "ibis:Evidence"
     or a[0]["@type"] == "memory:Evidence"),                    # a later claim (write)
], ids=["unit", "body", "record-read", "issue", "evidence"])
def test_lease_lost_goes_through_the_writer_unblocked(method, when):
    """The fence's LeaseLost is never one unit's [transient] block: it leaves
    writer.run at once, and nothing more of the batch is written."""
    s = _store()
    if method == "record":
        # A pass this call creates has no record to read; the
        # read is made for a pass written before (a replay, stamp gone).
        _writer(s).run([_unit(1, DEC)])
        _drop_stamps(s)
    seen = _lease_lost_at(s, method, when)
    with pytest.raises(graph.LeaseLost):
        _writer(s).run([_unit(1, DEC), _unit(2, DEC)])
    assert "at" in seen and len(s.calls) == seen["at"]  # no store call after it


# ── every byte reaches the construer; every citation is Evidence ──────────
# Rules: a unit is never cut at UNIT_CAP before the model (it is sent in
# parts), every citation becomes Evidence (not only the first), and a claim
# description carries no "[pass ... claim k node x]" marker.

def _doc_unit(body, n=1):
    did = f"issues/{n}"
    return Unit(ref=UnitRef(adapter="github", root_id="github.com/example/repo", unit_id=did,
                            rev=1_700_000_000 + n),
                canonical_url=f"https://github.com/example/repo/{did}", title=f"Issue {n}",
                body=body, complete=True)


def _long_doc():
    """A ~65 KB markdown document (a design issue of open decisions): 36
    heading sections of ~1.7 KB, each ending in one decision, plus one 20 KB
    section with no sub-heading (window fallback) whose decision is its last
    line."""
    filler = ("This paragraph explains the background of the choice in plain words, "
              "with enough detail that the section is about as long as a real one.\n")
    parts = ['GitHub document "Example service: open design decisions" in repository '
             'example/repo (https://github.com/example/repo/issues/1)\n'
             'Last edited by someone at 2026-11-01.\n\n',
             "# Example service: open design decisions\n\n"]
    for k in range(1, 37):
        parts.append(f"## 4.{k} Topic {k}\n\n" + filler * 12
                     + f"DECISION: Topic {k}, which option? => Option {k}\n\n")
    parts.append("## 5.1 One long section\n\n" + filler * 130
                 + "DECISION: The long section, which option? => The last line\n")
    return "".join(parts)


def _stored_construal(s, pass_iri):
    """The stored construal JSON of a pass, as a dict (no unit-key check)."""
    import json
    rec = s.record(s.resolve(R.construal_id(pass_iri)))
    return json.loads(s.load_json(rec["source"]))["units"][0]


def test_long_doc_decisions_past_the_cap_reach_the_construer():
    """Every byte of a 65 KB document reaches the construer: the parts it is
    sent in, joined in order, are the stored body, none longer than the cap,
    and every decision past character 16,000 is recorded."""
    body = _long_doc()
    assert len(body) > 65_000
    decisions = [ln for ln in body.splitlines() if ln.startswith("DECISION:")]
    assert len(decisions) == 37
    past_cap = [d for d in decisions if body.index(d) > construal.UNIT_CAP]
    assert len(past_cap) >= 25   # 28 of 37 start past char 16,000
    s = _store()
    w = _writer(s)
    res = w.run([_doc_unit(body)])[0]
    assert res.blocked is None and res.skipped is None and res.construed
    sent = sorted((u for p in w.construer.prompts for u in p.units),
                  key=lambda u: construal.part_index(u.key))
    assert len(sent) > 1
    assert all(len(u.sent) <= construal.UNIT_CAP for u in sent)
    stored_body = s.objects[s.versions[res.pass_iri]].decode()
    # Later parts start with the document's frame.
    assert construal.join_parts([u.sent for u in sent],
                                construal.frame_of(stored_body)) == stored_body
    assert len({u.key for u in sent}) == len(sent)
    uc = _stored_construal(s, res.pass_iri)
    assert uc["unit"] == _doc_unit(body).ref.key
    questions = [d["question"] for d in uc["decisions"]]
    assert len(questions) == 37
    issues = {d["dcterms:description"] for d in _creates(s, "ibis:Issue")}
    for d in past_cap:
        q = d.split("DECISION:", 1)[1].split("=>")[0].strip()
        assert q in questions and q in issues


def test_long_doc_rerun_calls_nothing_and_writes_nothing():
    """A second run over the same document makes no model call and no write
    (the one construal record per pass holds every part's claims)."""
    s = _store()
    _writer(s).run([_doc_unit(_long_doc())])
    n = len(s.calls)
    w2 = _writer(s)
    res = w2.run([_doc_unit(_long_doc())])[0]
    assert res.blocked is None
    assert w2.construer.calls == 0
    assert [c for c in s.calls[n:] if c[0] in ("CreateEntity", "S3Put", "ResourceUpdate",
                                               "IBISResolveIssue", "DecisionCreate")] == []


def test_long_doc_record_counts_every_part_call():
    """The unit's one construal record carries the calls of all its parts."""
    s = _store()
    w = _writer(s)
    res = w.run([_doc_unit(_long_doc())])[0]
    rec = s.record(s.resolve(R.construal_id(res.pass_iri)))
    line = nm_lines.parse(rec["description"])
    assert line.fields["calls"] == w.construer_calls == w.construer.calls >= 1
    assert line.fields["claims"] == 37


def test_part_keys_are_stable_and_split_is_lossless():
    body = _long_doc()
    a = construal.split_text(body, adapter="github")
    b = construal.split_text(body, adapter="github")
    frame = construal.frame_of(body)
    assert a == b and construal.join_parts(a, frame) == body and len(a) > 1
    assert all(len(p) <= construal.UNIT_CAP for p in a)
    # Docs split at headings: every part after the first starts at one,
    # after the document's frame.
    assert all(p[len(frame):].startswith("#") for p in a[1:-1])
    key = "github:github.com/example/repo:issues/1"
    keys = [construal.part_key(key, i, len(a)) for i in range(1, len(a) + 1)]
    assert [construal.part_index(k) for k in keys] == list(range(1, len(a) + 1))
    assert all(construal.part_unit(k) == key for k in keys)
    assert construal.split_text("short", adapter="github") == ["short"]


def test_code_unit_sends_its_whole_message_and_the_diff_up_to_the_cap():
    """A commit over the cap: every character of its message reaches the
    construer (here a decision past char 16,000 of a 20 KB message), the diff
    only up to the cap; a commit whose message fits is sent in one part."""
    msg = ("commit abc\n\n    feat: a long message\n\nDECISION: Head? => Yes\n"
           + "    a line of the commit message that explains the reasons at length\n" * 300
           + "DECISION: Keep the tail of the message? => Yes\n\n")
    diff = "diff --git a/x b/x\n" + "+x line of the first file\n" * 2000 \
        + " DECISION: Read the diff tail? => No\n"
    body = msg + diff
    assert len(msg) > construal.UNIT_CAP + 2_000
    assert msg.index("DECISION: Keep the tail") > construal.UNIT_CAP
    parts = construal.split_text(body, adapter="code")
    assert len(parts) == 2 and all(len(p) <= construal.UNIT_CAP for p in parts)
    assert "".join(parts).startswith(msg) and body.startswith("".join(parts))
    s = _store()
    res = _writer(s).run([_unit(1, body)])[0]
    uc = _stored_construal(s, res.pass_iri)
    assert {d["question"] for d in uc["decisions"]} == {"Head?", "Keep the tail of the message?"}
    # A short message: one part, the body's first UNIT_CAP characters.
    short = "commit def\n\n    fix: short\n\n" + diff
    assert construal.split_text(short, adapter="code") == [short[:construal.UNIT_CAP]]


def test_one_line_longer_than_the_cap_is_cut_into_windows():
    body = "x" * (construal.UNIT_CAP * 2 + 5)
    parts = construal.split_text(body, adapter="github")
    assert "".join(parts) == body and [len(p) for p in parts] == [
        construal.UNIT_CAP, construal.UNIT_CAP, 5]


class _FailPart(_stub_construer.StubConstruer):
    """Rejects every answer for a part holding ``FAILME`` (alone it is an
    item failure); answers the rest like ``fixed``."""

    def complete(self, prompt):
        if any("FAILME" in u.sent for u in prompt.units):
            self.prompts.append(prompt)
            self.calls += 1
            return construal.Completion(text="no json here", stop_reason="end_turn")
        return super().complete(prompt)


def test_one_failed_part_keeps_the_other_parts_and_a_rerun_reads_only_it():
    """One part that cannot be construed does not drop the whole document.
    The other parts' claims are written, the construal record names the
    failed part (``gaps``), there is no stamp (the unit stays uncovered) and
    the unit is reported skipped. A re-run sends that part only; once it is
    answered its claims go in a fill record and the stamp is written, giving
    the claims one clean run gives."""
    body = _long_doc().replace("Option 30", "Option 30 FAILME")
    unit = _doc_unit(body)
    s = _store()
    w = W.Writer(s, _ctx(s), construer=_FailPart("fixed"), rules=RULES)
    res = w.run([unit, _unit(2, DEC)])
    assert res[0].skipped is not None and res[0].skipped.reason == construal.ITEM_PARTLY
    assert res[0].skipped.unit_key == unit.ref.key and owner_text_ok(construal.ITEM_PARTLY)
    assert res[1].construed and res[1].skipped is None
    rec = s.record(s.resolve(R.construal_id(res[0].pass_iri)))
    gaps = construal.gap_keys(unit.ref.key, nm_lines.parse(rec["description"]).fields["gaps"])
    assert len(gaps) == 1 and construal.part_unit(gaps[0]) == unit.ref.key
    stamp = s.resolve(R.stamp_id(res[0].pass_iri))
    assert stamp not in s.nodes
    kept = {d["dcterms:description"] for d in _creates(s, "ibis:Issue")}
    assert len(kept) > 2 and not any("FAILME" in q for q in kept)
    # Re-run, still failing: only the failed part is sent; nothing is written.
    again = _FailPart("fixed")
    n = len(s.calls)
    res2 = W.Writer(s, _ctx(s), construer=again, rules=RULES).run([unit])
    assert {u.key for p in again.prompts for u in p.units} == set(gaps)
    assert res2[0].skipped.reason == construal.ITEM_PARTLY
    assert [c for c in s.calls[n:] if c[0] == "CreateEntity"] == []
    # Re-run, answered: only that part is sent; a fill record, then the stamp.
    ok = _stub_construer.StubConstruer("fixed")
    res3 = W.Writer(s, _ctx(s), construer=ok, rules=RULES).run([unit])
    assert {u.key for p in ok.prompts for u in p.units} == set(gaps)
    assert res3[0].skipped is None and res3[0].blocked is None and stamp in s.nodes
    fill = nm_lines.parse(s.record(s.resolve(R.fill_id(res3[0].pass_iri, 0, 1)))["description"])
    assert fill.fields["fill"] == 1 and "gaps" not in fill.fields
    clean = _store()
    W.Writer(clean, _ctx(clean), construer=_stub_construer.StubConstruer("fixed"),
             rules=RULES).run([unit, _unit(2, DEC)])
    assert sorted(d["dcterms:description"] for d in _creates(s, "ibis:Issue")) \
        == sorted(d["dcterms:description"] for d in _creates(clean, "ibis:Issue"))
    # Idempotent: a last re-run asks nothing and writes nothing.
    last = _stub_construer.StubConstruer("fixed")
    n = len(s.calls)
    W.Writer(s, _ctx(s), construer=last, rules=RULES).run([unit])
    assert last.prompts == [] and [c for c in s.calls[n:] if c[0] == "CreateEntity"] == []


def test_a_failed_part_is_one_skipped_event_for_its_unit():
    """Skip telemetry names the unit once, never a part key."""
    body = _long_doc().replace("Option 30", "Option 30 FAILME")
    s = _store()
    seen = []
    w = W.Writer(s, _ctx(s), construer=_FailPart("fixed"), rules=RULES,
                 events=lambda name, **kw: seen.append((name, kw)))
    w.run([_doc_unit(body)])
    skipped = [kw["unit"] for name, kw in seen if name == "skipped"]
    assert skipped == [_doc_unit(body).ref.key]


class _ThreeQuotes(_stub_construer.StubConstruer):
    """``fixed``, but every argument cites the whole of its unit's first
    three lines, each as its own quote."""

    def _entry(self, uid, text):
        e = super()._entry(uid, text)
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()][:3]
        for d in e["decisions"]:
            d["argument"]["citations"] = [{"quote": q} for q in lines]
        return e


def test_every_citation_becomes_evidence_grounding_its_argument():
    body = "first line of the commit\nsecond line with the reason\nDECISION: Use X? => Yes\n"
    s = _store()
    w = W.Writer(s, _ctx(s), construer=_ThreeQuotes("fixed"), rules=RULES)
    res = w.run([_unit(1, body)])[0]
    ev = _creates(s, "memory:Evidence")
    assert len(ev) == 3
    args = _creates(s, "ibis:Argument")
    assert len(args) == 1 and {e["memory:grounds"] for e in ev} == {args[0]["@id"]}
    texts = " ".join(e["dcterms:description"] for e in ev)
    for q in ("first line of the commit", "second line with the reason",
              "DECISION: Use X? => Yes"):
        assert q in texts
    # The first citation keeps the id it always had (old passes resume onto it).
    plan = R.plan_claims(res.pass_iri, 0, construal.UnitConstrual(
        unit="k", decisions=[construal.Decision(question="q", answer="a", argument=construal.Argument(
            claim="c", warrant="w", citations=[construal.Citation(quote="q1"),
                                               construal.Citation(quote="q2")]))]), s.resolve)
    from neptune_memory.bootstrap_engine import local_id
    first = s.resolve("evidence/" + local_id("EV-", res.pass_iri, "0", "1", "1", "ev"))
    assert plan[0].positions[0].evidence == first
    assert plan[0].positions[0].evidences[0] == first
    assert len(set(plan[0].positions[0].evidences)) == 2
    assert set(plan[0].node_ids()) >= set(plan[0].positions[0].evidences)
    # A rerun writes nothing more.
    n = len(s.calls)
    W.Writer(s, _ctx(s), construer=_ThreeQuotes("fixed"), rules=RULES).run([_unit(1, body)])
    assert [c for c in s.calls[n:] if c[0] == "CreateEntity"] == []


def test_claim_descriptions_are_clean_text_provenance_on_edges():
    """No claim description carries the "[pass ... claim k node x]" marker;
    each claim is still tied to its construal record (which names the pass
    and generation) by prov:wasDerivedFrom, and its id stays deterministic."""
    s = _store()
    w = _writer(s)
    res = w.run([_unit(1, DEC), _unit(2, ISS)])
    rid = {s.resolve(R.construal_id(r.pass_iri)) for r in res}
    by_type = {t: _creates(s, t) for t in ("ibis:Issue", "ibis:Position", "ibis:Argument",
                                           "memory:Evidence")}
    for docs in by_type.values():
        for d in docs:
            assert not d["dcterms:description"].startswith("[pass ")
            assert nm_lines.match_marker("claim_marker", d["dcterms:description"]) is None
            assert d["prov:wasDerivedFrom"] in rid
    assert {d["dcterms:description"] for d in by_type["ibis:Issue"]} == {"Use X?", "Keep Y?"}
    plans = R.plan_claims(res[0].pass_iri, 0, _stored_uc(s, res[0]), s.resolve)
    assert {p.issue for p in plans} <= {d["@id"] for d in by_type["ibis:Issue"]}


def _stored_uc(s, res):
    rec = s.record(s.resolve(R.construal_id(res.pass_iri)))
    return R.load_construal(s.load_json(rec["source"]).decode("utf-8"), res.unit_key)


def test_prior_claims_still_strip_a_legacy_marker():
    """Claims written by an earlier writer carry the marker; prior_claims drops it."""
    s = _store()
    u = _unit(1, DEC)
    _writer(s).run([u])
    for node in s.of_type("Evidence").values():
        node["props"]["dcterms:description"] = (
                "[pass 0123abcd g0 claim 1 node evidence] " + node["props"]["dcterms:description"])
    prior = coverage.prior_claims(s.read, [s.resolve("scope/S-harv"), s.resolve("scope/S-proj")],
                                  u.canonical_url)
    assert len(prior) == 1 and not prior[0].startswith("[pass ")


def test_a_merged_unit_may_hold_more_claims_than_one_answer():
    """One answer stays bounded (20 decisions per item), but a document of
    many parts may store more (the 65 KB fixture stores 37)."""
    arg = construal.Argument(claim="c", warrant="w", citations=[construal.Citation(quote="q")])
    many = [construal.Decision(question=f"q{i}", answer="a", argument=arg) for i in range(37)]
    uc = construal.UnitConstrual(unit="k", decisions=many)
    assert len(R.load_construal(R.construal_json(uc), "k").decisions) == 37
    assert construal.ANSWER_MAX_CLAIMS == 20


# ── extraction shape ───────────────────────────────────────────────────────
#
# The fixtures are invented: a commit with five decisions, one of them weighing
# an option it did not take; a commit with three decisions that cites a
# decision id; and a GitHub issue whose table argues against one option. The
# construer here is scripted: it answers each unit the way the rules ask, with
# quotes copied from the unit, so these tests check what the writer makes of
# such an answer, not what a model would say.

from neptune_memory.vocab import STATUS_ADOPTED, STATUS_OPEN, STATUS_REJECTED  # noqa: E402

#: The mail domain whose local part is a login, for the attribution tests.
LOGIN_DOMAIN = "example.com"

SHA_FIVE = "0000b0f39705" + "a" * 28
SHA_THREE = "0000c0252198" + "b" * 28
COMMIT_FIVE = (
    f"commit {SHA_FIVE}\n"
    "Author: Ann Example <ann@example.com>\n"
    "Date:   2026-01-05T11:42:56Z\n\n"
    "    fix(backfill-v2): Keep code work alive through slow fetches\n\n"
    "    Each `git show` now has a 300 s timeout (a retried GitError), so a hung\n"
    "    fetch no longer stalls the batch.\n"
    "    Bedrock defaults to 2 attempts: 2 x (300 + 10) s fits\n"
    "    inside the 900 s idle deadline, where 3 x 300 s equalled it.\n\n"
    "    register accepts --lookback-days N and --max-units N for a\n"
    "    first read of a code source.\n"
    "    bin/worker-supervisor re-execs into <checkout>/.venv as\n"
    "    the backfill launcher does.\n"
    '    status says "some need a repair" only for a gating\n'
    "    counter other than uncovered.\n")
COMMIT_THREE = (
    f"commit {SHA_THREE}\n"
    "Author: Ann Example <ann@example.com>\n"
    "Date:   2026-01-06T09:10:00Z\n\n"
    "    feat(backfill-v2): Add the pull request reader\n\n"
    "    Decision D-0000beef: a reader on the gh CLI beside the code reader.\n"
    "    A private repository is refused unless its owner allows it.\n"
    "    A listing is trusted only on hasNextPage == false.\n")
DOC_TABLE = (
    'GitHub document "Proposal: automate the release version" in repository example/repo '
    "(https://github.com/example/repo/issues/27)\n"
    "Last edited by ann at 2026-01-20T13:39:21.000000Z.\n\n"
    "# Proposal: automate the release version\n\n"
    "**Ask:** approve the policy change: changes stop editing the version by hand.\n\n"
    "<table>\n"
    "<tr><td>Move the version once per release cut, from the tag</td>"
    "<td>Good, same model</td></tr>\n"
    "<tr><td>Take the version from git tags (setuptools_scm)</td>"
    "<td>No: the container image and deployed copies have no <code>.git</code></td></tr>\n"
    "<tr><td>Assemble changelog fragments at release (towncrier)</td>"
    "<td>Good, removes CHANGELOG conflicts</td></tr>\n"
    "</table>\n")


def _arg(claim, warrant, *quotes, stance="supports"):
    return {"claim": claim, "warrant": warrant, "qualifier": "definitely", "rebuttal": None,
            "citations": [{"quote": q} for q in quotes], "stance": stance}


class _Scripted:
    """Answers each unit from ``script`` (unit key -> entry without ``unit``)."""

    name = "scripted"

    def __init__(self, script):
        self.script = script
        self.calls = 0

    def describe(self):
        return {"harness": "none", "model": "scripted", "provider": "test"}

    def complete(self, prompt):
        import json
        self.calls += 1
        units = [dict(self.script.get(u.key, {"decisions": [], "open_issues": []}), unit=u.uid)
                 for u in prompt.units]
        return construal.Completion(text=json.dumps({"schema_version": 1, "units": units}),
                                    stop_reason="end_turn")


def _commit(sha, text):
    return Unit(ref=UnitRef(adapter="code", root_id="pkg", unit_id=sha, rev=sha),
                canonical_url=f"https://code.example/pkg/commit/{sha}", title=f"pkg: {sha[:8]}",
                body=text, complete=True)


U5 = _commit(SHA_FIVE, COMMIT_FIVE)
U3 = _commit(SHA_THREE, COMMIT_THREE)

#: The five-decision commit's decisions, each argued from its message; the
#: Bedrock one names the option it did not take.
SCRIPT_5 = {"decisions": [
    {"question": "How long may one git show take?", "answer": "300 s, then a retried GitError",
     "argument": _arg("A hung fetch no longer stalls the batch.", "the idle deadline killed it",
                      "Each `git show` now has a 300 s timeout (a retried GitError)")},
    {"question": "How many attempts does Bedrock make by default?", "answer": "2",
     "argument": _arg("Two attempts fit inside the idle deadline.", "2 x 310 s < 900 s",
                      "Bedrock defaults to 2 attempts: 2 x (300 + 10) s fits"),
     "rejected": [{"text": "3 attempts",
                   "argument": _arg("Three attempts reach the idle deadline.",
                                    "3 x 300 s is the 900 s deadline",
                                    "3 x 300 s equalled it", stance="opposes")}]},
    {"question": "Which limits may a first read of a code source take?",
     "answer": "--lookback-days N and --max-units N",
     "argument": _arg("A first read can be bounded.", "the message says so",
                      "register accepts --lookback-days N and --max-units N for a")},
    {"question": "Which interpreter does the supervisor run under?",
     "answer": "the checkout's .venv",
     "argument": _arg("It re-execs as the backfill launcher does.", "the message says so",
                      "bin/worker-supervisor re-execs into <checkout>/.venv as")},
    {"question": "When does status say some units need a repair?",
     "answer": "only for a gating counter other than uncovered",
     "argument": _arg("Uncovered units are not a repair.", "the message says so",
                      'status says "some need a repair" only for a gating')},
], "open_issues": []}

#: The three-decision commit's decisions.
SCRIPT_3 = {"decisions": [
    {"question": "How does v2 read pull requests?",
     "answer": "a reader on the gh CLI beside the code reader",
     "argument": _arg("A separate reader keeps the code reader unchanged.", "decision D-0000beef",
                      "Decision D-0000beef: a reader on the gh CLI")},
    {"question": "Is a private repository read?", "answer": "only when its owner allows it",
     "argument": _arg("Privacy is opt-in per repository.", "the message says so",
                      "A private repository is refused unless")},
    {"question": "When is a listing trusted?", "answer": "only on hasNextPage == false",
     "argument": _arg("A partial listing is never trusted.", "the message says so",
                      "only on hasNextPage == false")},
], "open_issues": []}


def _edges_to(s, type_, edge, target):
    return [n for n in s.of_type(type_).values() if target in n["edges"].get(edge, [])]


def test_every_decision_and_its_rejected_option_are_written():
    """All five decisions of the commit are written (not only one), and the
    option the message weighed and did not take is a rejected
    Position on its decision's Issue, argued against with ibis:opposes."""
    s = _store()
    w = W.Writer(s, _ctx(s), construer=_Scripted({U5.ref.key: SCRIPT_5}), rules=RULES)
    res = w.run([U5])[0]
    assert res.blocked is None and res.skipped is None and res.construed
    assert len(s.of_type("Decision")) == 5
    issues = s.of_type("Issue")
    assert len(issues) == 5 and all(n["edges"]["memory:status"] == [STATUS_RESOLVED]
                                    for n in issues.values())
    positions = s.of_type("Position")
    assert len(positions) == 6
    rejected = [p for p in positions.values() if p["edges"]["memory:status"] == [STATUS_REJECTED]]
    assert [p["props"]["dcterms:description"] for p in rejected] == ["3 attempts"]
    adopted = [p for p in positions.values() if p["edges"]["memory:status"] == [STATUS_ADOPTED]]
    assert len(adopted) == 5
    rid = next(pid for pid, p in positions.items() if p in rejected)
    assert [a["props"]["memory:claim"] for a in _edges_to(s, "Argument", "ibis:opposes", rid)] \
        == ["Three attempts reach the idle deadline."]
    assert _edges_to(s, "Argument", "ibis:supports", rid) == []


def test_a_commit_author_with_no_person_is_not_attributed(monkeypatch):
    """A git ``Author:`` is self-asserted, so a commit whose author's login
    has no Person yet writes its Decisions unattributed and creates no
    Person (never one named from the commit's author name)."""
    monkeypatch.setenv(R.LOGIN_DOMAIN_ENV, LOGIN_DOMAIN)
    s = _store()
    W.Writer(s, _ctx(s), construer=_Scripted({U5.ref.key: SCRIPT_5}), rules=RULES).run([U5])
    assert s.of_type("Person") == {} and _creates(s, "prov:Person") == []
    decisions = s.of_type("Decision").values()
    assert len(decisions) == 5
    assert all("prov:wasAttributedTo" not in d["edges"] for d in decisions)


def test_a_forged_commit_author_never_names_a_person(monkeypatch):
    """``Mallory <victim@example.com>`` creates no Person, so no later
    session can attach to a node named "Mallory"."""
    monkeypatch.setenv(R.LOGIN_DOMAIN_ENV, LOGIN_DOMAIN)
    sha = "cd" * 20
    text = (f"commit {sha}\nAuthor: Mallory <victim@example.com>\nDate:   x\n\n"
            "    DECISION: Use X? => Yes\n")
    s = _store()
    u = _commit(sha, text)
    script = {"decisions": [{"question": "Use X?", "answer": "Yes",
                             "argument": _arg("Yes.", "w", "DECISION: Use X? => Yes")}],
              "open_issues": []}
    W.Writer(s, _ctx(s), construer=_Scripted({u.ref.key: script}), rules=RULES).run([u])
    (dec,) = s.of_type("Decision").values()
    assert "prov:wasAttributedTo" not in dec["edges"]
    assert s.of_type("Person") == {}
    assert not [c for c in _creates(s, "prov:Person")]
    assert "Mallory" not in json.dumps(s.nodes)


def test_a_created_person_is_named_by_its_login():
    """A Person the backfill creates (an authenticated service's login)
    is named by the login, as graph._ensure_person_node names one."""
    assert R.person_doc("x", R.Author("bob", "Bob From Text"))["schema:name"] == "bob"


def test_rerun_of_a_commit_writes_nothing_new():
    """Idempotency: a second run over the same commit makes no model call,
    no write and no Person read (the Decisions exist)."""
    s = _store()
    W.Writer(s, _ctx(s), construer=_Scripted({U5.ref.key: SCRIPT_5}), rules=RULES).run([U5])
    n, reads = len(s.calls), len(s.reads)
    again = _Scripted({U5.ref.key: SCRIPT_5})
    res = W.Writer(s, _ctx(s), construer=again, rules=RULES).run([U5])[0]
    assert res.blocked is None and again.calls == 0
    assert s.calls[n:] == []
    from neptune_memory.backfill import coverage as CV
    assert CV.PERSON not in s.reads[reads:]


def test_every_decision_is_written_and_cited_ids_are_not_minted(monkeypatch):
    """The commit's three decisions are written; the D-0000beef its message
    cites is not created as a stub."""
    monkeypatch.setenv(R.LOGIN_DOMAIN_ENV, LOGIN_DOMAIN)
    s = _store()
    W.Writer(s, _ctx(s), construer=_Scripted({U3.ref.key: SCRIPT_3}), rules=RULES).run([U3])
    assert len(s.of_type("Decision")) == 3
    assert not [nid for nid in s.nodes if "0000beef" in nid]
    # No Person exists for the commit's login, so none is minted.
    assert s.of_type("Person") == {}
    assert all("prov:wasAttributedTo" not in d["edges"] for d in s.of_type("Decision").values())


def _doc(body, adapter="github"):
    return Unit(ref=UnitRef(adapter=adapter, root_id="github.com/example/repo",
                            unit_id="issues/27", rev=1_760_967_561_639_000),
                canonical_url="https://github.com/example/repo/issues/27",
                title="example/repo: issue #27 Proposal: automate the release version",
                body=body, complete=True)


#: The issue's open question with one position per row; the setuptools_scm
#: row's verdict is an argument against it.
SCRIPT_TABLE = {"decisions": [], "open_issues": [{
    "question": "How should the project set its version?",
    "positions": [
        {"text": "Move the version once per release cut, from the tag",
         "argument": _arg("It is the same model.", "the table says so", "Good, same model")},
        {"text": "Take the version from git tags (setuptools_scm)",
         "argument": _arg("Deployed copies cannot read a tag.", "the table says so",
                          "No: the container image and deployed copies have no <code>.git</code>",
                          stance="opposes")},
        {"text": "Assemble changelog fragments at release (towncrier)",
         "argument": _arg("It removes CHANGELOG conflicts.", "the table says so",
                          "Good, removes CHANGELOG conflicts")},
    ]}]}


def test_an_argument_against_its_option_is_ibis_opposes():
    """The setuptools_scm verdict ("No: ...") argues against its option,
    so its Argument is ibis:opposes, never ibis:supports; the other two
    support theirs. The issue stays open (the doc asks for a decision)."""
    s = _store()
    u = _doc(DOC_TABLE)
    W.Writer(s, _ctx(s), construer=_Scripted({u.ref.key: SCRIPT_TABLE}), rules=RULES).run([u])
    args = _creates(s, "ibis:Argument")
    assert len(args) == 3
    against = [a for a in args if "ibis:opposes" in a]
    assert [a["memory:claim"] for a in against] == ["Deployed copies cannot read a tag."]
    assert all("ibis:supports" not in a for a in against)
    assert sum("ibis:supports" in a for a in args) == 2
    (issue,) = s.of_type("Issue").values()
    assert issue["edges"]["memory:status"] == [STATUS_OPEN]
    assert s.of_type("Decision") == {} and s.of_type("Person") == {}


def test_a_github_document_decision_is_not_attributed(monkeypatch):
    """A pull request or issue names no login the backfill trusts (its
    "Last edited by" line is the fetcher's, but GitHub's author is not a
    NeptuneMemory login), so its decisions are written unattributed and no
    Person is created, with or without the login domain set."""
    monkeypatch.setenv(R.LOGIN_DOMAIN_ENV, LOGIN_DOMAIN)
    s = _store()
    u = _doc(DOC_TABLE)
    script = {"decisions": [{"question": "What does the proposal ask?",
                             "answer": "approve the policy change",
                             "argument": _arg("The issue asks for it.", "its ask line",
                                              "approve the policy change")}],
              "open_issues": []}
    W.Writer(s, _ctx(s), construer=_Scripted({u.ref.key: script}), rules=RULES).run([u])
    assert s.of_type("Person") == {} and _creates(s, "prov:Person") == []
    (dec,) = s.of_type("Decision").values()
    assert "prov:wasAttributedTo" not in dec["edges"]


def test_an_existing_person_for_the_login_is_used_not_minted(monkeypatch):
    """With the login domain set, a commit whose author's login has a Person
    is attributed to that Person; none is created."""
    monkeypatch.setenv(R.LOGIN_DOMAIN_ENV, LOGIN_DOMAIN)
    s = _store()
    old = s.plant("actor/U-0000beef", "Person", {"schema:name": "ann", "memory:login": "ann"})
    W.Writer(s, _ctx(s), construer=_Scripted({U5.ref.key: SCRIPT_5}), rules=RULES).run([U5])
    assert _creates(s, "prov:Person") == []
    decisions = s.of_type("Decision").values()
    assert len(decisions) == 5
    assert all(d["edges"]["prov:wasAttributedTo"] == [old] for d in decisions)


@pytest.mark.parametrize("head", [
    "commit {sha}\nAuthor: Someone <someone@other.example>\nDate:   x\n\n",  # another domain
    "commit {sha}\nAuthor: Bad <Not A Login@example.com>\nDate:   x\n\n",  # not a login
    "no header at all\n",
])
def test_no_login_no_attribution(head, monkeypatch):
    """A unit whose fetcher header names no login gets no Person and no
    prov:wasAttributedTo; its decisions are still written."""
    monkeypatch.setenv(R.LOGIN_DOMAIN_ENV, LOGIN_DOMAIN)
    sha = "ab" * 20
    text = head.format(sha=sha) + "    DECISION: Use X? => Yes\n"
    s = _store()
    u = _commit(sha, text)
    script = {"decisions": [{"question": "Use X?", "answer": "Yes",
                             "argument": _arg("Yes.", "w", "DECISION: Use X? => Yes")}],
              "open_issues": []}
    W.Writer(s, _ctx(s), construer=_Scripted({u.ref.key: script}), rules=RULES).run([u])
    (dec,) = s.of_type("Decision").values()
    assert "prov:wasAttributedTo" not in dec["edges"] and s.of_type("Person") == {}


def test_unit_author_reads_only_the_fetchers_header(monkeypatch):
    # No login domain set: no commit author is attributed.
    monkeypatch.delenv(R.LOGIN_DOMAIN_ENV, raising=False)
    assert R.unit_author("code", COMMIT_FIVE) is None
    # With it, a commit's author is unverified and named by its login.
    monkeypatch.setenv(R.LOGIN_DOMAIN_ENV, LOGIN_DOMAIN)
    assert R.unit_author("code", COMMIT_FIVE) == R.Author("ann", "ann", verified=False)
    monkeypatch.setenv(R.LOGIN_DOMAIN_ENV, "other.example")
    assert R.unit_author("code", COMMIT_FIVE) is None
    monkeypatch.setenv(R.LOGIN_DOMAIN_ENV, LOGIN_DOMAIN)
    # A message line can never pass for the header (git show indents it).
    forged = ("commit " + "0" * 40 + "\nAuthor: X <x@other.example>\n\n"
              "    Author: Y <y@example.com>\n")
    assert R.unit_author("code", forged) is None
    # A pull request or issue names nobody; another family's text neither.
    assert R.unit_author("github", DOC_TABLE) is None
    assert R.unit_author("other", COMMIT_FIVE) is None


def test_a_construal_stored_without_stances_replays_with_the_same_ids():
    """A stored construal has no stance and no rejected: it loads, every
    argument is ibis:supports, and its claims keep their ids (j = 1)."""
    import json
    old = {"schema_version": 1, "units": [{"unit": U5.ref.key, "open_issues": [], "decisions": [
        {"question": "q", "answer": "a", "argument": {
            "claim": "c", "warrant": "w", "qualifier": "definitely", "rebuttal": None,
            "citations": [{"quote": "Each `git show` now has a 300 s timeout"}]}}]}]}
    uc = R.load_construal(json.dumps(old), U5.ref.key)
    assert uc.decisions[0].argument.stance == "supports" and uc.decisions[0].rejected == []
    from neptune_memory.bootstrap_engine import local_id
    plans = R.plan_claims("https://x/resource/R-p", 0, uc)
    assert [q.j for q in plans[0].positions] == [1]
    assert plans[0].positions[0].position == "position/" + local_id(
        "P-", "https://x/resource/R-p", "0", "1", "1", "pos")
    ctx = R.Context(project="p", harvested="h", registration="r", source_key="k",
                    tags={R.TAG_DERIVED: "t"})
    assert "ibis:supports" in R.argument_doc(ctx, plans[0].positions[0], "rid")


def test_a_rejected_option_without_a_reason_is_a_position_alone():
    s = _store()
    script = {"decisions": [dict(SCRIPT_5["decisions"][1],
                                 rejected=[{"text": "3 attempts"}])], "open_issues": []}
    W.Writer(s, _ctx(s), construer=_Scripted({U5.ref.key: script}), rules=RULES).run([U5])
    assert len(s.of_type("Position")) == 2 and len(s.of_type("Argument")) == 1
    assert len(s.of_type("Decision")) == 1


# ── rejected options keep their stance ─────────────────────────────────────

import json  # noqa: E402

#: A rejected option's argument keeps the stance the model gave it. "B was
#: faster, but we chose A for cost": the reason about B argues for B, so it
#: supports B; the reason against C opposes C. Forcing opposes on both would
#: be wrong for B.
PRO_TEXT = ("Use A for the cache.\nB was faster, but we chose A for cost.\n"
            "C was ruled out: it has no TTL support.\n")
PRO_SCRIPT = {"decisions": [{
    "question": "Which cache should the service use?", "answer": "A",
    "argument": _arg("A costs less.", "the unit chose A for cost", "we chose A for cost"),
    "rejected": [
        {"text": "B", "argument": _arg("B was faster.", "the unit says B was faster",
                                       "B was faster", stance="supports")},
        {"text": "C", "argument": _arg("C has no TTL support.", "the unit rules C out for it",
                                       "it has no TTL support", stance="opposes")}]}],
    "open_issues": []}


def test_rejected_option_true_pro_reason_is_kept_as_written():
    """The pro reason for rejected option B is ibis:supports onto B's
    rejected Position, the con reason for C ibis:opposes onto C's; the
    adopted answer's own argument supports it (validate still requires it)."""
    unit = _unit(1, PRO_TEXT)
    s = _store()
    res = W.Writer(s, _ctx(s), construer=_Scripted({unit.ref.key: PRO_SCRIPT}),
                   rules=RULES).run([unit])[0]
    assert res.blocked is None and res.skipped is None
    positions = s.of_type("Position")
    by_text = {p["props"]["dcterms:description"]: pid for pid, p in positions.items()}
    assert positions[by_text["B"]]["edges"]["memory:status"] == [STATUS_REJECTED]
    assert [a["props"]["memory:claim"] for a in _edges_to(s, "Argument", "ibis:supports",
                                                          by_text["B"])] == ["B was faster."]
    assert _edges_to(s, "Argument", "ibis:opposes", by_text["B"]) == []
    assert [a["props"]["memory:claim"] for a in _edges_to(s, "Argument", "ibis:opposes",
                                                          by_text["C"])] == ["C has no TTL support."]
    assert len(_edges_to(s, "Argument", "ibis:supports", by_text["A"])) == 1
    plans = R.plan_claims("https://x/resource/R-p", 0, R.load_construal(
        json.dumps({"schema_version": 1, "units": [dict(PRO_SCRIPT, unit=unit.ref.key)]}),
        unit.ref.key))
    assert [p.stance for p in plans[0].positions] == ["supports", "supports", "opposes"]


def test_a_decisions_own_argument_must_still_support_it():
    """The one stance check stays: a decision's own argument that
    opposes it is refused by validation with feedback (DecisionCreate needs
    a supporting argument)."""
    bad = json.loads(json.dumps(PRO_SCRIPT))
    bad["decisions"][0]["argument"]["stance"] = "opposes"
    p = construal.build_prompt([construal.BatchUnit(key="k", text=PRO_TEXT)], rules=RULES)
    answer = json.dumps({"schema_version": 1, "units": [dict(bad, unit="u1")]})
    with pytest.raises(construal._Invalid, match="must support"):
        construal.validate(answer, p)


def test_later_doc_parts_name_their_document():
    """Every part of a long document after the first starts
    with its framing lines (title, place, link; last editor) and the
    continued line; no part passes the cap; the split is still lossless."""
    body = _long_doc()
    parts = construal.split_text(body, adapter="github")
    frame = construal.frame_of(body)
    head = body.split("\n\n", 1)[0] + "\n"
    assert frame == head + construal.CONTINUED + "\n\n"
    assert len(parts) > 2 and not parts[0].startswith(head + construal.CONTINUED)
    assert all(p.startswith(frame) for p in parts[1:])
    assert all(len(p) <= construal.UNIT_CAP for p in parts)
    assert construal.join_parts(parts, frame) == body
    # A text without the framing lines has no frame; nothing is added to its parts.
    assert construal.frame_of("x" * 10) == ""


@pytest.mark.parametrize("type_", ["Person", "SoftwareAgent", "Organization"])
def test_store_double_takes_every_actor_type_the_server_does(type_):
    """The double's DecisionCreate accepts the actor types server.DecisionCreate
    does (Person, SoftwareAgent, Organization)."""
    s = _store()
    W.Writer(s, _ctx(s), construer=_Scripted({U5.ref.key: SCRIPT_5}), rules=RULES).run([U5])
    actor = s.plant("actor/X-1", type_)
    issue = next(iter(s.of_type("Issue")))
    reply = s.decision_create("q", "a", issue, s.resolve("scope/S-harv"), attributed_to=actor)
    assert "error" not in reply, reply


def test_the_first_doc_part_keeps_the_whole_cap():
    """Only later parts carry the frame, so the first part is packed to the
    full cap: a document whose first sections fit the cap is not split into
    an extra part."""
    head = ('GitHub document "D" in repository example/repo '
            "(https://github.com/example/repo/issues/1)\n"
            "Last edited by someone at 2026-11-01.\n\n")
    cap = construal.UNIT_CAP
    sec_a = "# A\n\n" + "a" * (cap - 11 - len(head) - len("# A\n\n")) + "\n"
    body = head + sec_a + "# B\n\n" + "b" * 500 + "\n"
    parts = construal.split_text(body, adapter="github")
    assert len(parts) == 2 and len(parts[0]) == cap - 10
    assert parts[1].startswith(construal.frame_of(body))
    assert construal.join_parts(parts, construal.frame_of(body)) == body


# ── repeats across items, low-yield counts ─────────────────────────────────

#: Two wordings of one open question, asked by two items of one source.
_WS_Q24 = ("TR3 (bulk import, T8–T12) and TR5 (operations, T20–T23) have not moved "
           "since 9/23. Should they get new dates or move to Phase 2?")
_WS_Q25 = ("TR3 (bulk import) and TR5 (operations) have not moved since 9/23. Give them "
           "new dates or move them to Phase 2?")
_WS_TEXT = "TR3 and TR5 have not moved since 9/23.\n"


def _ws_issue(question, *options):
    return {"question": question, "positions": [
        {"text": o, "argument": {"claim": o, "warrant": "the plan asks it",
                                 "citations": [{"quote": "TR3 and TR5 have not moved"}]}}
        for o in options]}


def _ws_units():
    u24 = _unit(24, "plan\n" + _WS_TEXT)
    u25 = _unit(25, "status\n" + _WS_TEXT + "QUESTION: Keep Y?\n")
    other = {"question": "Keep Y?", "positions": [{"text": "Yes", "argument": {
        "claim": "Yes", "warrant": "w", "citations": [{"quote": "QUESTION: Keep Y?"}]}}]}
    script = {u24.ref.key: {"decisions": [], "open_issues": [
                  _ws_issue(_WS_Q24, "Move TR3 and TR5 to Phase 2.",
                            "Give TR3 and TR5 new dates.")]},
              u25.ref.key: {"decisions": [], "open_issues": [
                  _ws_issue(_WS_Q25, "Give TR3 and TR5 new dates.",
                            "Move TR3 and TR5 to Phase 2."), other]}}
    return u24, u25, script


def _stored_bytes(s, res):
    rec = s.record(s.resolve(R.construal_id(res.pass_iri)))
    return s.objects[rec["source"]]


def _ws_graph(s):
    """(sorted Issue questions, {Issue question: Evidence count reaching it})."""
    issues = s.of_type("Issue")
    count = {}
    for iid, n in issues.items():
        pos = {p for p, m in s.of_type("Position").items()
               if iid in m["edges"].get("ibis:responds-to", [])}
        args = {a for a, m in s.of_type("Argument").items()
                if set(m["edges"].get("ibis:supports", []) + m["edges"].get("ibis:opposes", []))
                & pos}
        count[n["props"]["dcterms:description"]] = sum(
            1 for m in s.of_type("Evidence").values() if set(m["edges"]["memory:grounds"]) & args)
    return sorted(n["props"]["dcterms:description"] for n in issues.values()), count


def test_a_repeated_open_issue_is_written_once_and_keeps_both_quotes():
    """Two items of a source ask one open question. Each unit's construal
    record is its own answer; when
    the claims are written, an open issue that is the same question as one
    another unit of the source has in the graph, with no new option, is
    written onto that Issue: its Arguments and Evidence go on the matching
    Positions, and no second Issue is made. A re-run writes nothing new."""
    s = _store()
    u24, u25, script = _ws_units()
    w = W.Writer(s, _ctx(s), construer=_Scripted(script), rules=RULES)
    res = w.run([u24, u25])
    assert all(r.construed and r.blocked is None and r.skipped is None for r in res)
    questions, evidence = _ws_graph(s)
    assert questions == sorted([_WS_Q24, "Keep Y?"])
    # The first item's two quotes and the second's two, all on the one Issue.
    assert evidence[_WS_Q24] == 4
    lines = [nm_lines.parse(d["dcterms:description"]) for d in _creates(s)
             if "nm-construal" in (d.get("dcterms:description") or "")]
    assert [ln.fields["claims"] for ln in lines] == [1, 2]
    # Covered: the repeat's claim chain is complete although its Issue is another's.
    for r in res:
        rec = s.record(s.resolve(R.construal_id(r.pass_iri)))
        uc = R.load_construal(s.objects[rec["source"]].decode(), r.unit_key)
        assert coverage.chain_complete(s.read, R.plan_claims(r.pass_iri, 0, uc, s.resolve), {})
    # Replay: nothing new.
    n = len(s.calls)
    w2 = W.Writer(s, _ctx(s), construer=_Scripted(script), rules=RULES)
    w2.run([u24, u25])
    assert w2.construer.calls == 0
    assert [c for c in s.calls[n:] if c[0] == "CreateEntity"] == []


def test_repeat_drop_is_the_same_under_any_task_split():
    """The stored records are the same bytes whether the two items are
    written by one writer, by two writers (two work tasks), or in the other
    order, and the graph holds the one TR3/TR5 Issue with all four quotes
    each time."""
    u24, u25, script = _ws_units()
    one = _store()
    r1 = W.Writer(one, _ctx(one), construer=_Scripted(script), rules=RULES).run([u24, u25])
    two = _store()
    a = W.Writer(two, _ctx(two), construer=_Scripted(script), rules=RULES).run([u24])
    b = W.Writer(two, _ctx(two), construer=_Scripted(script), rules=RULES).run([u25])
    rev = _store()
    c = W.Writer(rev, _ctx(rev), construer=_Scripted(script), rules=RULES).run([u25])
    d = W.Writer(rev, _ctx(rev), construer=_Scripted(script), rules=RULES).run([u24])
    assert _stored_bytes(one, r1[1]) == _stored_bytes(two, b[0]) == _stored_bytes(rev, c[0])
    assert _stored_bytes(one, r1[0]) == _stored_bytes(two, a[0]) == _stored_bytes(rev, d[0])
    for s in (one, two, rev):
        questions, evidence = _ws_graph(s)
        assert len(questions) == 2 and "Keep Y?" in questions
        (ws,) = [q for q in questions if q != "Keep Y?"]
        assert evidence[ws] == 4


def test_a_repeat_that_adds_an_option_is_kept():
    s = _store()
    u24, u25 = _unit(24, "plan\n" + _WS_TEXT), _unit(25, "status\n" + _WS_TEXT)
    script = {u24.ref.key: {"decisions": [], "open_issues": [
                  _ws_issue(_WS_Q24, "Give TR3 and TR5 new dates.")]},
              u25.ref.key: {"decisions": [], "open_issues": [
                  _ws_issue(_WS_Q25, "Give TR3 and TR5 new dates.", "Cancel TR5.")]}}
    W.Writer(s, _ctx(s), construer=_Scripted(script), rules=RULES).run([u24, u25])
    assert len(s.of_type("Issue")) == 2


_LOW = ("We chose the single session instead of subagent writes.\n"
        "Options. (1) One chat. (2) Subagents write.\n")


def test_low_yield_retry_counts_reach_the_record_coverage_and_status():
    """An item with decision markers that stays empty after its one
    retry is counted on its construal record (``retried``, ``low_yield``);
    coverage sums them and status shows a plain line and the counts. A
    re-run makes no call and the counts do not grow."""
    from neptune_memory.backfill import status
    s = _store()
    units = [_unit(1, _LOW), _unit(2, DEC), _unit(3, "no decision\n")]
    w = W.Writer(s, _ctx(s), construer=_stub_construer.StubConstruer("empty"), rules=RULES)
    res = w.run(units)
    assert all(r.construed for r in res)
    lines = {ln.fields["pass"]: ln for ln in (
        nm_lines.parse(d["dcterms:description"]) for d in _creates(s)
        if "nm-construal" in (d.get("dcterms:description") or ""))}
    low = lines[res[0].pass_iri]
    assert (low.fields.get("retried"), low.fields.get("low_yield")) == (1, 1)
    assert "retried" not in lines[res[2].pass_iri].fields  # no markers: not asked again
    # DEC (one "DECISION:" line) has a single marker kind: not asked again.
    assert "retried" not in lines[res[1].pass_iri].fields
    run_iri = s.add_scope("scope/S-run1")
    s.context[run_iri] = s.resolve("scope/S-proj")
    entries = [{"key": u.ref.key, "cursor": u.ref.unit_id, "lookback": False,
                "unit": r.unit_iri, "rev": u.ref.rev} for u, r in zip(units, res)]
    w.write_manifest(run_iri, entries, {"origin": "code", "until": units[-1].ref.unit_id,
                                        "contiguous": True, "exhausted": True})
    ev = _ev(s)
    assert (ev.retried, ev.low_yield) == (1, 1)
    reg = _registry(s)
    rep = status.evaluate(reg, {"code:pkg": status.from_coverage(ev)})
    (src,) = rep.sources
    assert src["low_yield"] == {"retried": 1, "empty": 1}
    (line,) = [ln for ln in rep.lines if "read again" in ln]
    assert line.startswith("  1 item ") and owner_text_ok(line)  # indented
    # Idempotent: the stored records are read back, nothing is asked again.
    stub = _stub_construer.StubConstruer("empty")
    W.Writer(s, _ctx(s), construer=stub, rules=RULES).run(units)
    assert stub.prompts == [] and (_ev(s).retried, _ev(s).low_yield) == (1, 1)


def test_an_open_option_without_a_stated_reason_is_a_position_alone():
    """Rule 13 (template 12): an option the unit names without a reason has
    no argument; the writer writes its Position only."""
    s = _store()
    u = _unit(1, _WS_TEXT)
    script = {u.ref.key: {"decisions": [], "open_issues": [{"question": _WS_Q24, "positions": [
        {"text": "Give TR3 and TR5 new dates."},
        {"text": "Move TR3 and TR5 to Phase 2.", "argument": {
            "claim": "c", "warrant": "w", "citations": [{"quote": "have not moved"}]}}]}]}}
    res = W.Writer(s, _ctx(s), construer=_Scripted(script), rules=RULES).run([u])
    assert res[0].construed and res[0].blocked is None
    assert len(s.of_type("Position")) == 2 and len(s.of_type("Argument")) == 1
    assert len(s.of_type("Evidence")) == 1


# ── who said it: GitHub comments are not attributed per citation ──────────

def _commented_issue():
    """A GitHub issue with one comment thread, in the fetcher's text shape
    (``docs_core.with_comments``)."""
    from neptune_memory.backfill.fetchers import docs_core
    thread = docs_core.thread_text("open", "the conversation", [docs_core.comment_block(
        docs_core.COMMENT, "carol", "2026-01-21T08:00:00.000000Z",
        "We decided to use brew instead, because toolbox is not on the build hosts.")])
    body = docs_core.with_comments("We decided to install with toolbox.\n", [thread])
    text = docs_core.document_text(
        family_label="GitHub", title="How do we install it?", where="repository example/repo",
        url="https://github.com/example/repo/issues/27", editor="bob",
        edited="2026-01-20T13:39:21.000000Z", body=body)
    return _doc(text)


def test_a_github_comment_citation_is_attributed_to_nobody(monkeypatch):
    """No family's comment threads are read for attribution
    (``records.COMMENT_ADAPTERS`` is empty): a decision quoted from a
    GitHub comment names neither the commenter nor the issue's editor."""
    monkeypatch.setenv(R.LOGIN_DOMAIN_ENV, LOGIN_DOMAIN)
    assert R.COMMENT_ADAPTERS == ()
    u = _commented_issue()
    quote = "We decided to use brew instead"
    assert R.citation_author("github", u.body, [quote]) is None
    assert R.comment_quote("github", u.body, [quote]) is False
    s = _store()
    script = {"decisions": [{"question": "How do we install it?", "answer": "brew",
                             "argument": _arg("The thread says so.", "its words", quote)}],
              "open_issues": []}
    W.Writer(s, _ctx(s), construer=_Scripted({u.ref.key: script}), rules=RULES).run([u])
    (dec,) = s.of_type("Decision").values()
    assert "prov:wasAttributedTo" not in dec["edges"]
    (arg,) = s.of_type("Argument").values()
    assert "prov:wasAttributedTo" not in arg["edges"]
    assert s.of_type("Person") == {}


# ── open issues without quotes, linked prior claims, skip counts ──────────────────────────

def test_a_stored_open_issue_with_no_quote_is_not_written(monkeypatch):
    """An open issue none of whose options has an argument quotes nothing.
    validate refuses one; a record stored by an earlier writer may still
    hold one, and the writer does not write it (no Issue, no Position), yet
    the pass is stamped and its chain complete."""
    u = _unit(1, ISS)
    legacy = construal.ConstrualBatch(units=[construal.UnitConstrual(
        unit=u.ref.key, open_issues=[construal.OpenIssue(
            question="Keep Y?", positions=[construal.Position(text="Yes")])])])
    monkeypatch.setattr(construal, "validate", lambda text, prompt: legacy)
    s = _store()
    res = _writer(s).run([u])[0]
    assert res.construed and res.blocked is None and res.skipped is None
    assert s.of_type("Issue") == {} and s.of_type("Position") == {}
    assert s.resolve(R.stamp_id(res.pass_iri)) in s.nodes
    rec = s.record(s.resolve(R.construal_id(res.pass_iri)))
    uc = R.load_construal(s.objects[rec["source"]].decode(), u.ref.key)
    assert coverage.chain_complete(s.read, R.plan_claims(res.pass_iri, 0, uc, s.resolve), {})


class _SeesPrior(_Scripted):
    def __init__(self, script):
        super().__init__(script)
        self.prior = {}

    def complete(self, prompt):
        for u in prompt.units:
            self.prior[u.key] = list(u.prior)
        return super().complete(prompt)


def test_a_code_pass_after_its_pull_request_sees_the_pull_requests_claims():
    """A pull request's unit links its commits, and a commit links the pull
    request its subject names (``fetchers.code.commit_links``), so whichever
    family is written second is shown the other's claims as prior. Here the
    pull request is written first."""
    from neptune_memory.backfill.fetchers import code as code_fetcher
    pr_url = "https://github.com/example/repo/pull/7"
    pull = Unit(ref=UnitRef(adapter="github", root_id="github.com/example/repo",
                            unit_id="pull/7", rev=1),
                canonical_url=pr_url, title="example/repo: PR #7 Use X",
                body="pull request\nDECISION: Use X? => Yes\n", complete=True)
    sha = "ab" * 20
    body = (f"commit {sha}\nAuthor: a <a@example.com>\nDate: d\n\n    Use X (#7)\n\n"
            "    More words.\n\ndiff --git a/f b/f\n+    Use Y (#9)\n")
    links = code_fetcher.commit_links(body, "github.com/example/repo")
    assert links == [pr_url]  # the diff's number is not read
    commit = Unit(ref=UnitRef(adapter="code", root_id="github.com/example/repo", unit_id=sha,
                              rev=sha),
                  canonical_url=f"https://github.com/example/repo/commit/{sha}",
                  title="example/repo: Use X", body=body, complete=True, linked_urls=links)
    s = _store()
    _writer(s).run([pull])
    seer = _SeesPrior({})
    W.Writer(s, _ctx(s), construer=seer, rules=RULES).run([commit])
    assert seer.prior[commit.ref.key] and any("DECISION: Use X? => Yes" in c
                                              for c in seer.prior[commit.ref.key])


def test_github_skip_counts_reach_status():
    """A GitHub listing's skip counts reach status. ``nm-manifest`` is at
    the registry's 16-field limit, so every count the listing gives is kept
    in the manifest JSON, and coverage reads it back; status shows the
    fetcher's own words."""
    from neptune_memory.backfill import status
    key = "github:github.com/example/repo"
    s = _store()
    ctx = R.Context(project=s.resolve("scope/S-proj"), harvested=s.resolve("scope/S-harv"),
                    registration=s.resolve("entity/X-reg"), source_key=key, tags=TAGS)
    w = W.Writer(s, ctx, construer=_stub_construer.StubConstruer("fixed"), rules=RULES)
    run_iri = s.add_scope("scope/S-run1")
    s.context[run_iri] = s.resolve("scope/S-proj")
    skipped = {"unreadable": 1, "unanswered": 0, "private": 3}
    w.write_manifest(run_iri, [], dict({"origin": "code", "until": "1", "contiguous": True,
                                        "exhausted": True}, **R.manifest_skip_fields(skipped)),
                     skipped=skipped)
    reg = dict(_reg(s), source_key=key, watermark_kind="iso-utc-us")
    ev = _ev(s, reg)
    assert ev.skipped["unreadable"] == 1 and ev.skipped["private"] == 3
    from neptune_memory.backfill import registry
    rr = registry.Registry()
    rr.sources.append(dict(reg, disabled="none", contract=2))
    rep = status.evaluate(rr, {key: status.from_coverage(ev)})
    (src,) = rep.sources
    assert src["skipped"]["private"] == 3
    assert any("3 private" in ln for ln in rep.lines)


# ── skip the reads the writer's own create answers; k; one batch ahead ────
# A read whose answer this call's own create already fixed is not sent; the
# writer prefetches one batch ahead; k > 1 shares one bound.

#: The store reads a writer would send for a fresh unit whose answer its own
#: create in the same unit already fixed.
_SKIPPED_READS = ("newest_pass", "body_sha", "present", "record", "issue_state",
                  "decisions_for")


class _Ops:
    """A store that logs every Store method called on it, in order."""

    def __init__(self, inner):
        self.inner = inner
        self.ops: list = []

    def __getattr__(self, name):
        attr = getattr(self.inner, name)
        if not callable(attr) or name.startswith("_") or name == "resolve":
            return attr  # id resolution is local, not a store round trip

        def call(*a, **k):
            self.ops.append(name)
            return attr(*a, **k)
        return call


def _all_reads_sent(monkeypatch):
    """The send-every-read pattern: the writer acts as if no unit, pass or
    Issue create of this call made the node, so every guarded read is sent
    (the nodes are still created)."""
    real = W.Writer._create

    def create(self, doc, result=None):
        made = real(self, doc, result)
        line = str(doc.get("dcterms:description") or "")
        if doc["@type"] == "ibis:Issue" or "nm-unit" in line or "nm-pass" in line:
            return False
        return made
    monkeypatch.setattr(W.Writer, "_create", create)


def _state(s):
    return {n: (v["type"], v["props"], v["edges"]) for n, v in s.nodes.items()}


_UNITS7 = lambda: [_unit(1, DEC), _unit(2, ISS),  # noqa: E731
                   _unit(3, "c3\nDECISION: Use Z? => No\nQUESTION: Keep W?\n")]


def test_a_fresh_unit_sends_none_of_the_reads_its_creates_answer():
    s = _Ops(_store())
    res = _writer(s).run([_unit(1, DEC)])[0]
    assert res.blocked is None and res.construed
    # The prior read of the unit's own URL:
    # another source of the project may have recorded claims for it.
    assert s.ops == ["by_url", "create", "create", "update_body", "prior_claims", "upload_json",
                     "create", "create", "create", "create", "create", "resolve_issue",
                     "decision_create", "create"]
    assert not set(_SKIPPED_READS) & set(s.ops)


def test_written_graph_and_writes_identical_to_sending_every_read(monkeypatch):
    """The recorded units, written twice: once skipping the reads, once
    sending every read. The graph ends the same, the writes are the same
    in the same order, and the only difference is the skipped reads."""
    new = _Ops(_store())
    _writer(new).run(_UNITS7())
    with monkeypatch.context() as m:
        _all_reads_sent(m)
        old = _Ops(_store())
        _writer(old).run(_UNITS7())
    assert _state(new.inner) == _state(old.inner)
    assert new.inner.calls == old.inner.calls          # every write, same order, same body
    dropped = [op for op in old.ops if op in _SKIPPED_READS]
    assert sorted(set(dropped)) == sorted(_SKIPPED_READS)
    assert [op for op in old.ops if op not in _SKIPPED_READS] == \
        [op for op in new.ops if op not in _SKIPPED_READS]
    assert not set(_SKIPPED_READS) & set(new.ops)
    # 3 units: newest_pass, body_sha and record each, the batch's present,
    # and issue_state and decisions_for per Decision (2).
    assert len(dropped) == 3 * 3 + 1 + 2 * 2


def test_a_replay_still_sends_every_guard_read():
    """A unit written before (its stamp gone: the claims replay) sends every
    read: the nodes were not made by this call."""
    s = _store()
    _writer(s).run([_unit(1, DEC)])
    _drop_stamps(s)
    s2 = _Ops(s)
    res = _writer(s2).run([_unit(1, DEC)])[0]
    assert res.blocked is None and res.construed
    for op in _SKIPPED_READS:
        assert op in s2.ops, op
    assert "update_body" not in s2.ops and "decision_create" not in s2.ops


def test_a_prior_partial_run_is_read_not_assumed():
    """An attempt that stopped after the body (a crash before the model):
    the unit and pass exist, so the next attempt reads the newest pass, the
    body and the record, and writes neither again."""
    s = _store()
    w = _writer(s)
    w.stage([_unit(1, DEC)])
    s2 = _Ops(s)
    res = _writer(s2).run([_unit(1, DEC)])[0]
    assert res.blocked is None and res.construed
    assert {"newest_pass", "body_sha", "present", "record"} <= set(s2.ops)
    assert s2.ops.count("update_body") == 0
    assert len([c for c in s.calls if c[0] == "CreateEntity"
                and c[1]["@type"] == "memory:Resource"
                and "nm-pass" in c[1].get("dcterms:description", "")]) == 1  # found, not made again


def test_an_adopted_unit_still_reads_its_newest_pass():
    s = _store()
    s.plant("resource/R-old", "Resource",
            {"dcterms:source": _unit(1, DEC).canonical_url},
            {"dcterms:isPartOf": [s.resolve("scope/S-proj")]})
    s2 = _Ops(s)
    res = _writer(s2).run([_unit(1, DEC)])[0]
    assert res.adopted and res.blocked is None
    assert "newest_pass" in s2.ops


def test_a_resolve_that_does_not_move_a_new_issue_still_reads_it():
    """The resolve CAS still decides: if this call's own Issue did not move
    (another writer resolved it in between), the state is read and the
    Decision token rule applies (TokenLost, as before)."""
    s = _Ops(_store())
    real = s.inner.resolve_issue

    def resolved_elsewhere(issue, pos):
        real(issue, pos)
        return {"error": "Issue is not open"}
    s.inner.resolve_issue = resolved_elsewhere
    res = _writer(s).run([_unit(1, DEC)])[0]
    assert "issue_state" in s.ops and "decisions_for" in s.ops
    assert isinstance(res.blocked, W.TokenLost)


class _Counting:
    """A stub construer that records how many of its calls overlap."""

    def __init__(self, mode="fixed", pause=0.05, fail=None):
        self.inner = _stub_construer.StubConstruer(mode)
        self.name = self.inner.name if hasattr(self.inner, "name") else "stub"
        self.pause, self.fail = pause, fail
        self.now = self.peak = self.calls = 0
        self.lock = threading.Lock()

    def describe(self):
        return self.inner.describe()

    def complete(self, prompt):
        import time
        with self.lock:
            self.now += 1
            self.calls += 1
            self.peak = max(self.peak, self.now)
            n = self.calls
        try:
            time.sleep(self.pause)
            if self.fail is not None and n in self.fail:
                raise self.fail[n]
            return self.inner.complete(prompt)
        finally:
            with self.lock:
                self.now -= 1


def _one_per_prompt(monkeypatch):
    real = construal.pack
    monkeypatch.setattr(W.C, "pack", lambda entries, **kw: real(entries, **dict(kw, max_units=1)))


def test_concurrency_1_serialises_and_4_overlaps(monkeypatch):
    _one_per_prompt(monkeypatch)
    units = [_unit(n, f"c{n}\nDECISION: Use {n}? => Yes\n") for n in range(1, 9)]
    for k, peak in ((1, 1), (4, 4)):
        c = _Counting()
        res = W.Writer(_store(), _ctx(_store()), construer=c, rules=RULES,
                       concurrency=k).run(units)
        assert all(r.blocked is None and r.construed for r in res)
        assert (c.calls, c.peak) == (8, peak), k
    with pytest.raises(ValueError):
        W.Writer(_store(), _ctx(_store()), concurrency=5)


def test_k_bounds_this_and_the_next_batch_together():
    """The prefetch shares the writer's k slots. A prefetch
    held inside its model call and a second ask on the writer at the same
    time: with k = 1 the second waits for the first (peak 1), with k = 2
    they overlap (peak 2)."""
    for k, peak in ((1, 1), (2, 2)):
        c = _Counting(pause=0.3)
        s = _store()
        w = W.Writer(s, _ctx(s), construer=c, rules=RULES, concurrency=k)
        spec = w.prefetch([_unit(1, DEC)])
        other = threading.Thread(target=w._ask, args=(spec.plan,))
        other.start()
        other.join(5)
        spec.wait()
        assert c.calls == 2 and c.peak == peak, k


def test_a_closed_prefetch_stops_inside_one_prompt():
    """A 12-unit batch is one prompt by default. Closing its
    prefetch stops it before its next model call, retries and halving
    included (here: the validation retry of an invalid answer)."""
    gate = threading.Event()

    class Held(_Counting):
        def complete(self, prompt):
            if self.calls == 0:
                gate.wait(5)
            return super().complete(prompt)

    c = Held(mode="invalid", pause=0)
    s = _store()
    w = W.Writer(s, _ctx(s), construer=c, rules=RULES)
    spec = w.prefetch([_unit(n, f"c{n}\nDECISION: Use {n}? => Yes\n") for n in range(1, 13)])
    assert len(spec.plan["prompts"]) == 1
    spec.close()
    gate.set()
    spec.wait()
    assert c.calls <= 1 and isinstance(spec.error, W._Stopped) and not s.calls


def test_a_model_error_at_k4_is_raised_after_the_answers_before_it():
    """A failing call at k > 1 raises from run (the batch writes nothing),
    as the thread pool's map did; the calls before it are counted."""
    boom = RuntimeError("model down")
    c = _Counting(fail={1: boom})
    s = _store()
    w = W.Writer(s, _ctx(s), construer=c, rules=RULES, concurrency=4)
    with pytest.raises(RuntimeError, match="model down"):
        w.run([_unit(1, DEC)])
    assert not s.of_type("Issue")


def test_prefetched_answers_are_used_when_they_fit():
    c = _Counting(pause=0)
    s = _store()
    w = W.Writer(s, _ctx(s), construer=c, rules=RULES)
    units = _UNITS7()
    spec = w.prefetch(units)
    spec.wait()
    assert c.calls == 1 and spec.thread.name == "bf2-prefetch" and spec.thread.daemon
    res = w.run(units, spec=spec)
    assert all(r.blocked is None and r.construed for r in res)
    assert c.calls == 1 and w.construer_calls == 1   # nothing asked again
    plain = _store()
    W.Writer(plain, _ctx(plain), construer=_stub_construer.StubConstruer("fixed"),
             rules=RULES).run(units)
    assert _state(s) == _state(plain)


def test_prefetched_answers_of_a_unit_no_longer_asked_are_dropped_not_reasked():
    """A unit of the batch is blocked when staged. The others
    use the prefetched answers (nothing is asked again); the blocked unit's
    answer is dropped and its share of the call stays counted once."""
    c = _Counting(pause=0)
    s = _store()
    units = _UNITS7()
    real = s.update_body

    def body(pass_iri, text):
        if "c2 body" in text:
            raise RuntimeError("connection reset by the graph")
        return real(pass_iri, text)
    s.update_body = body
    w = W.Writer(s, _ctx(s), construer=c, rules=RULES)
    spec = w.prefetch(units)
    res = w.run(units, spec=spec)
    assert res[1].blocked and res[0].construed and res[2].construed
    assert c.calls == 1 and w.construer_calls == 1
    lines = [nm_lines.parse(n["props"].get("dcterms:description"))
             for n in s.of_type("Resource").values()]
    recs = [ln.fields for ln in lines if ln and ln.kind == "nm-construal"]
    assert len(recs) == 2 and sum(int(f.get("calls", 0)) for f in recs) == 1
    assert not s.of_type("Issue") or all(
        "Keep Y" not in str(n["props"].get("dcterms:description"))
        for n in s.of_type("Issue").values())


def test_prefetched_answers_for_other_text_are_stopped_and_discarded(monkeypatch):
    """Answers asked for a different text do not fit: the
    prefetch is stopped at once (no further call), its calls are counted on
    the next record, and the batch is asked again as before."""
    _one_per_prompt(monkeypatch)
    gate = threading.Event()

    class Held(_Counting):
        def complete(self, prompt):
            if self.calls == 0:
                gate.wait(5)
            return super().complete(prompt)

    c = Held(pause=0)
    s = _store()
    w = W.Writer(s, _ctx(s), construer=c, rules=RULES)
    old = [_unit(n, f"c{n}\nDECISION: Use {n}? => Yes\n") for n in range(1, 4)]
    new = [_unit(n, f"c{n}\nDECISION: Use {n}? => No\n") for n in range(1, 4)]
    spec = w.prefetch(old)
    threading.Timer(0.2, gate.set).start()
    res = w.run(new, spec=spec)
    assert all(r.construed and r.blocked is None for r in res)
    assert c.calls == 1 + 3                       # 1 stopped prefetch call, then 3 again
    answers = {n["props"]["dcterms:description"] for n in s.of_type("Position").values()}
    assert any("No" in a for a in answers) and not any(a.endswith("Yes") for a in answers)
    lines = [nm_lines.parse(n["props"].get("dcterms:description"))
             for n in s.of_type("Resource").values()]
    recs = [ln.fields for ln in lines if ln and ln.kind == "nm-construal"]
    assert sum(int(f.get("calls", 0)) for f in recs) == 4


def test_a_closed_prefetch_asks_nothing_more_and_folds_nothing(monkeypatch):
    """Abort: the prefetch stops after the call in flight; nothing of it is
    written, and the next attempt asks again."""
    _one_per_prompt(monkeypatch)
    gate = threading.Event()

    class Slow(_Counting):
        def complete(self, prompt):
            gate.wait(5)
            return super().complete(prompt)

    c = Slow(pause=0)
    s = _store()
    w = W.Writer(s, _ctx(s), construer=c, rules=RULES)
    spec = w.prefetch([_unit(n, f"c{n}\nDECISION: Use {n}? => Yes\n") for n in range(1, 4)])
    spec.close()
    gate.set()
    spec.wait()
    assert c.calls <= 1 and not s.calls          # 3 prompts; at most the one in flight
    assert spec.thread.daemon


# ── two sources of one project read one URL ────────────────────────────────
#
# Two sources of one project can list the same canonical URL (here two
# GitHub sources whose listings both hold one pull request), each with its
# own text, so the bodies differ. If the second source adopted the first
# one's v2 unit concept by URL and wrote its pass on top of the first one's
# pass, the first source would read the second's pass as its newest:
# malformed, uncovered, and the second source's model calls and tokens on its
# row. ("Shared-pass" records below are that shape, planted by hand.)

#: The two sources' keys.
KA = "github:github.com/example/a"
KB = "github:github.com/example/b"

REVIEW_URL = "https://github.com/example/shared/pull/7"


class _Tokens:
    """The fixed stub; every answer reports ``tin`` input and ``tout`` output
    tokens, so two sources' numbers differ."""

    name = "tokens"

    def __init__(self, tin, tout):
        self.inner = _stub_construer.StubConstruer("fixed")
        self.usage = {"input_tokens": tin, "output_tokens": tout}
        self.calls = 0

    def describe(self):
        return self.inner.describe()

    def complete(self, prompt):
        self.calls += 1
        got = self.inner.complete(prompt)
        return construal.Completion(text=got.text, stop_reason=got.stop_reason, usage=self.usage)


#: source key -> (registration node, tokens per answer)
_SOURCES = {KA: ("entity/X-regA", (70, 50)), KB: ("entity/X-regB", (30, 20))}


def _two_store():
    s = _store()
    for reg, _ in _SOURCES.values():
        s.plant(reg, "SourceRegistration")
    return s


def _sctx(s, key):
    return R.Context(project=s.resolve("scope/S-proj"), harvested=s.resolve("scope/S-harv"),
                     registration=s.resolve(_SOURCES[key][0]), source_key=key, tags=TAGS, g=0)


def _review(key, n=7, rev=1794311016000000, text=None, url=REVIEW_URL):
    pkg = key.split(":", 1)[1]
    body = text or (f"pull request #{n}, repository {pkg}\nDECISION: Batch in {pkg}? => Yes\n")
    return Unit(ref=UnitRef(adapter="github", root_id=pkg, unit_id=f"pull/{n}", rev=rev),
                canonical_url=url, title=f"{pkg}: PR #{n} batching", body=body, complete=True)


def _other(key, n):
    """A review only this source reads."""
    pkg = key.split(":", 1)[1]
    return _review(key, n=n, url=f"https://github.com/example/shared/pull/{n}",
                   text=f"pull request #{n}\nQUESTION: Keep {pkg} {n}?\n")


def _read_source(s, key, units, run, *, adopt=None):
    """One source's run as the executor writes it: unit IRIs for the manifest
    (``Writer.unit_iri``), the units, then the manifest. ``adopt``: url ->
    concept the adoption read answers (to plant shared-pass records)."""
    tin, tout = _SOURCES[key][1]
    c = _Tokens(tin, tout)
    w = W.Writer(s, _sctx(s, key), construer=c, rules=RULES)
    if adopt is not None:
        w._url_map = dict(adopt)
    urls = [u.canonical_url for u in units]
    iris = [w.unit_iri(u.canonical_url, u.ref.key, urls) for u in units]
    res = w.run(units)
    assert all(r.blocked is None for r in res), [r.blocked for r in res]
    assert [r.unit_iri for r in res] == iris
    run_iri = s.add_scope(run)
    s.context[run_iri] = s.resolve("scope/S-proj")
    entries = [{"key": u.ref.key, "cursor": u.ref.rev, "lookback": False,
                "unit": i, "rev": u.ref.rev} for u, i in zip(units, iris)]
    w.write_manifest(run_iri, entries, {"origin": "code", "until": str(units[-1].ref.rev),
                                        "contiguous": True, "exhausted": True})
    return w, res


def _sev(s, key):
    reg = {"_iri": s.resolve(_SOURCES[key][0]), "source_key": key, "enabled": True,
           "watermark": None, "watermark_kind": "iso-utc-us"}
    return coverage.source_evidence(s.read, s.load_json, s.resolve, s.resolve("scope/S-proj"), reg)


def _numbers(ev):
    return (sorted(ev.covered), {k: v for k, v in ev.counters.items() if v},
            ev.construer_calls, ev.tokens, ev.fetched)


def _passes_of(s, unit_iri):
    out = []
    for nid, v in s.nodes.items():
        line = nm_lines.parse(v["props"].get("dcterms:description"))
        if v["type"] == "Resource" and unit_iri in v["edges"].get("prov:wasDerivedFrom", []) \
                and line is not None and line.kind == "nm-pass":
            out.append(nid)
    return out


@pytest.mark.parametrize("first,second", [(KA, KB), (KB, KA)])
def test_a_review_two_sources_read_keeps_the_first_source_done(first, second):
    """Both orders: the first source stays covered with its own model calls
    and tokens after the second reads the same review, and the second
    carries its own numbers; each source writes under its own unit concept
    and model calls are counted once per source."""
    s = _two_store()
    w1, r1 = _read_source(s, first, [_review(first), _other(first, 8)], "scope/S-run1")
    before = _numbers(_sev(s, first))
    assert before[0] == sorted([_review(first).ref.key, _other(first, 8).ref.key])
    assert before[1] == {} and before[2] == w1.construer_calls == 1
    assert before[3] == sum(_SOURCES[first][1])
    w2, r2 = _read_source(s, second, [_review(second)], "scope/S-run2")
    assert r2[0].unit_iri != r1[0].unit_iri and not r2[0].adopted
    assert r2[0].unit_iri == s.resolve(R.unit_id(s.resolve("scope/S-proj"), second,
                                                 _review(second).ref.key))
    assert w2.construer_calls == 1               # the second source's own part, once
    assert _numbers(_sev(s, first)) == before
    after2 = _numbers(_sev(s, second))
    assert after2 == ([_review(second).ref.key], {}, 1, sum(_SOURCES[second][1]), 1)
    # one pass per source's concept; no chain across sources
    assert len(_passes_of(s, r1[0].unit_iri)) == 1 and len(_passes_of(s, r2[0].unit_iri)) == 1


def test_adoption_skips_another_sources_unit_and_keeps_legacy_and_own():
    """Adoption is for concepts that are not v2 units ("adopted concepts
    keep their description, no nm-unit"): another
    source's v2 unit concept is not adopted; a v1 Resource and the source's
    own unit concept still are."""
    s = _two_store()
    _, ra = _read_source(s, KA, [_review(KA)], "scope/S-run1")
    legacy = s.plant("resource/R-0legacy", "Resource",
                     {"dcterms:source": "https://github.com/example/shared/pull/9",
                      "dcterms:description": "Pull request #9 by someone"},
                     {"dcterms:isPartOf": [s.resolve("scope/S-proj")]})
    urls = [REVIEW_URL, "https://github.com/example/shared/pull/9"]
    proj = s.resolve("scope/S-proj")
    assert coverage.adoption_map(s.read, proj, urls, KB) == {
        "https://github.com/example/shared/pull/9": legacy}
    assert coverage.adoption_map(s.read, proj, urls, KA) == {
        REVIEW_URL: ra[0].unit_iri, "https://github.com/example/shared/pull/9": legacy}


def _legacy(s):
    return s.plant("resource/R-0legacy", "Resource",
                   {"dcterms:source": REVIEW_URL, "dcterms:description": "Pull request #7"},
                   {"dcterms:isPartOf": [s.resolve("scope/S-proj")]})


@pytest.mark.parametrize("first,second", [(KA, KB), (KB, KA)])
def test_a_v1_resource_one_source_wrote_on_is_not_adopted_by_another(first, second):
    """A v1 Resource for the review (no nm-unit) is adopted by
    the first source; once that source has written its pass on it, the
    second source mints its own concept, so the two never share a chain.
    The first source reading it again still adopts it (its own record) and
    calls no model."""
    s = _two_store()
    legacy = _legacy(s)
    _, r1 = _read_source(s, first, [_review(first)], "scope/S-run1")
    assert r1[0].unit_iri == legacy and r1[0].adopted
    before = _numbers(_sev(s, first))
    assert before[0] == [_review(first).ref.key] and before[1] == {}
    w2, r2 = _read_source(s, second, [_review(second)], "scope/S-run2")
    assert r2[0].unit_iri != legacy and not r2[0].adopted and w2.construer_calls == 1
    assert len(_passes_of(s, legacy)) == 1 and len(_passes_of(s, r2[0].unit_iri)) == 1
    assert _numbers(_sev(s, first)) == before
    assert _numbers(_sev(s, second)) == ([_review(second).ref.key], {}, 1,
                                         sum(_SOURCES[second][1]), 1)
    w3, r3 = _read_source(s, first, [_review(first)], "scope/S-run3")
    assert r3[0].unit_iri == legacy and w3.construer_calls == 0
    assert _numbers(_sev(s, first))[:2] == before[:2]


@pytest.mark.parametrize("first,second", [(KA, KB), (KB, KA)])
def test_a_v1_resource_both_sources_adopted_keeps_each_sources_own_pass(first, second):
    """The shape two sources reading at the same time can still leave (each
    adoption read ran before the other wrote): both passes on one v1
    Resource, the second after the first. Each source reads its own pass
    (the one whose construal record is its item's), so both stay covered
    with their own numbers."""
    s = _two_store()
    legacy = _legacy(s)
    _read_source(s, first, [_review(first)], "scope/S-run1")
    before = _numbers(_sev(s, first))
    _, r2 = _read_source(s, second, [_review(second)], "scope/S-run2", adopt={REVIEW_URL: legacy})
    assert r2[0].unit_iri == legacy and len(_passes_of(s, legacy)) == 2
    assert _numbers(_sev(s, first)) == before
    assert _numbers(_sev(s, second)) == ([_review(second).ref.key], {}, 1,
                                         sum(_SOURCES[second][1]), 1)
    # Either source read again still adopts the shared concept
    # (its own pass is behind or at the newest) and calls no model
    for key, run in ((first, "scope/S-run3"), (second, "scope/S-run4")):
        w, r = _read_source(s, key, [_review(key)], run)
        assert r[0].unit_iri == legacy and w.construer_calls == 0, key
    assert len(_passes_of(s, legacy)) == 2
    assert _numbers(_sev(s, first))[:2] == before[:2]


def test_one_source_several_revisions_reads_an_unreadable_empty_record_as_before():
    """One source, two revisions of one review; the newest
    record has no claims and its stored object is gone. Nothing of another
    source is on the concept, so the item reads covered (a record with no
    claims is never loaded)."""
    s = _two_store()
    _read_source(s, KA, [_review(KA, rev=1)], "scope/S-run1")
    _, r = _read_source(s, KA, [_review(KA, rev=2, text="nothing here\n")],
                        "scope/S-run2")
    rec = s.record(s.resolve(R.construal_id(r[0].pass_iri)))
    assert nm_lines.parse(rec["description"]).fields["claims"] == 0
    del s.objects[rec["source"]]
    ev = _sev(s, KA)
    assert ev.covered == frozenset({_review(KA).ref.key})
    assert not ev.counters.get("malformed")


def test_shared_pass_records_read_correctly_and_replay_without_the_model():
    """Shared-pass records (PkgB's pass written on PkgA's
    unit concept, after PkgA's) read as both sources covered with their own
    numbers, with no migration; reading PkgA again calls no model and
    changes nothing, and reading PkgB again writes under its own concept."""
    s = _two_store()
    _, ra = _read_source(s, KA, [_review(KA), _other(KA, 8)],
                         "scope/S-run1")
    a_before = _numbers(_sev(s, KA))
    _, rb = _read_source(s, KB, [_review(KB)], "scope/S-run2",
                         adopt={REVIEW_URL: ra[0].unit_iri})
    assert rb[0].unit_iri == ra[0].unit_iri       # the shared-pass shape: one concept, two passes
    assert len(_passes_of(s, ra[0].unit_iri)) == 2
    assert _numbers(_sev(s, KA)) == a_before
    b_numbers = ([_review(KB).ref.key], {}, 1, sum(_SOURCES[KB][1]), 1)
    assert _numbers(_sev(s, KB)) == b_numbers
    # PkgA read again (the owner's repair): no model call, no new pass
    n_nodes = len(s.nodes)
    wa, _ = _read_source(s, KA, [_review(KA), _other(KA, 8)],
                         "scope/S-run3")
    assert wa.construer_calls == 0
    assert len(_passes_of(s, ra[0].unit_iri)) == 2
    assert len(s.nodes) == n_nodes + 2            # the new run scope and its manifest only
    assert _numbers(_sev(s, KA))[:2] == a_before[:2]
    assert _numbers(_sev(s, KB)) == b_numbers
    # PkgB read again: it no longer adopts PkgA's concept, so it writes its own
    wb, rb2 = _read_source(s, KB, [_review(KB)], "scope/S-run4")
    assert rb2[0].unit_iri != ra[0].unit_iri and wb.construer_calls == 1
    assert _numbers(_sev(s, KB)) == b_numbers
    assert _numbers(_sev(s, KA))[:2] == a_before[:2]


def test_a_foreign_pass_not_yet_construed_is_not_counted_as_damage():
    """While the second source's pass on a shared v1 concept has no construal
    record yet, the first source is not reported malformed nor uncovered: the
    unknown pass has its own pass's rev, so it is not its newer revision."""
    s = _two_store()
    legacy = _legacy(s)
    _read_source(s, KA, [_review(KA)], "scope/S-run1")
    a_done = _numbers(_sev(s, KA))
    wb = W.Writer(s, _sctx(s, KB), construer=_Tokens(1, 1), rules=RULES)
    wb._url_map = {REVIEW_URL: legacy}            # its adoption read ran before PkgA wrote
    staged = wb.stage([_review(KB)])     # pass and body only, no model yet
    # PkgB's pass is not PkgA's newer revision (same rev): PkgA stays done
    # with its own numbers (reviews 1 and 5), before and after PkgB construes
    assert _numbers(_sev(s, KA)) == a_done
    wb.write(staged)
    assert _numbers(_sev(s, KA)) == a_done


def test_an_unreadable_record_of_another_source_never_counts_for_this_one():
    """PkgB's pass on a shared v1 concept has
    a record whose stored object is gone, and no claims. It is not PkgA's
    newer revision (same rev as PkgA's own pass), so PkgA reads its own pass:
    covered with its own numbers; PkgB's model calls and tokens are never on
    PkgA's row."""
    s = _two_store()
    legacy = _legacy(s)
    _read_source(s, KA, [_review(KA)], "scope/S-run1")
    _, rb = _read_source(s, KB, [_review(KB, text="nothing decided here\n")],
                         "scope/S-run2", adopt={REVIEW_URL: legacy})
    assert rb[0].unit_iri == legacy
    rec = s.record(s.resolve(R.construal_id(rb[0].pass_iri)))
    assert nm_lines.parse(rec["description"]).fields["claims"] == 0
    a_numbers = ([_review(KA).ref.key], {}, 1, sum(_SOURCES[KA][1]), 1)
    del s.objects[rec["source"]]
    assert _numbers(_sev(s, KA)) == a_numbers


def test_one_source_with_several_revisions_reads_no_more_of_the_graph():
    """The item's own newest pass on a concept with several
    passes costs no graph read beyond the ones status made before (its record
    row is the batch read's; the stored object is loaded once)."""
    s = _two_store()
    _read_source(s, KA, [_review(KA, rev=1)], "scope/S-run1")
    _read_source(s, KA, [_review(KA, rev=2,
                                          text="v2\nDECISION: Batch more? => Yes\n")],
                 "scope/S-run2")
    s.reads.clear()
    gets = s.s3_gets
    ev = _sev(s, KA)
    assert ev.covered == frozenset({_review(KA).ref.key}) and not ev.counters.get("malformed")
    assert coverage.RECORD not in s.reads
    assert s.s3_gets - gets == 2                  # the manifest and the one record object


@pytest.mark.parametrize("shape", ["shared-pass", "v1"])
def test_a_newer_revision_of_one_source_not_yet_construed_is_not_the_others(shape):
    """PkgA, PkgB's pass after it on one concept (the shared-pass
    shape on PkgA's unit concept, or a v1 Resource both adopted); then PkgA
    reads a new revision and stops before its model call. PkgB still reads
    its own pass (covered, its own numbers); PkgA reads its new pass (not
    covered yet, nothing counted malformed)."""
    s = _two_store()
    legacy = _legacy(s) if shape == "v1" else None
    _, ra = _read_source(s, KA, [_review(KA)], "scope/S-run1")
    concept = ra[0].unit_iri
    _read_source(s, KB, [_review(KB)], "scope/S-run2",
                 adopt={REVIEW_URL: concept})
    b_numbers = _numbers(_sev(s, KB))
    assert b_numbers[0] == [_review(KB).ref.key] and b_numbers[1] == {}
    newer = _review(KA, rev=1794311016000001, text="r2\nDECISION: Batch more? => Yes\n")
    wa = W.Writer(s, _sctx(s, KA), construer=_Tokens(1, 1), rules=RULES)
    if legacy:
        assert wa.unit_iri(REVIEW_URL, newer.ref.key, [REVIEW_URL]) == legacy
    wa.stage([newer])                             # pass and body, no record yet
    assert len(_passes_of(s, concept)) == 3
    run_iri = s.add_scope("scope/S-run3")
    s.context[run_iri] = s.resolve("scope/S-proj")
    wa.write_manifest(run_iri, [{"key": newer.ref.key, "cursor": newer.ref.rev, "lookback": False,
                                 "unit": concept, "rev": newer.ref.rev}],
                      {"origin": "code", "until": str(newer.ref.rev), "contiguous": True,
                       "exhausted": True})
    assert _numbers(_sev(s, KB)) == b_numbers
    ev = _sev(s, KA)
    assert ev.covered == frozenset() and not ev.counters.get("malformed")
    assert ev.counters.get("uncovered") == 1 and ev.construer_calls == 0


def test_one_source_same_revision_new_body_reads_an_unreadable_empty_record_as_before():
    """One source, two passes of one item at the same rev with
    different bodies (a review whose text changed at the same update time);
    the newest record has no claims and its stored object is gone. The
    concept is the source's own unit, so the item reads covered as before."""
    s = _two_store()
    _read_source(s, KA, [_review(KA)], "scope/S-run1")
    _, r = _read_source(s, KA, [_review(KA, text="edited, nothing here\n")],
                        "scope/S-run2")
    assert len(_passes_of(s, r[0].unit_iri)) == 2
    rec = s.record(s.resolve(R.construal_id(r[0].pass_iri)))
    assert nm_lines.parse(rec["description"]).fields["claims"] == 0
    del s.objects[rec["source"]]
    ev = _sev(s, KA)
    assert ev.covered == frozenset({_review(KA).ref.key})
    assert not ev.counters.get("malformed")


@pytest.mark.parametrize("damage", ["no record", "record object gone"])
def test_shared_pass_with_the_guest_pass_unconstrued_keeps_the_home_source_done(damage):
    """An earlier writer let PkgB write its pass on PkgA's
    unit concept, then PkgB stopped before its record (or the record's
    stored object is gone). PkgB's re-read now writes its own concept, so
    that pass never gets a record. PkgA still reads its own pass, done with
    its own numbers, and reading PkgA again calls no model."""
    s = _two_store()
    _, ra = _read_source(s, KA, [_review(KA), _other(KA, 8)],
                         "scope/S-run1")
    a_before = _numbers(_sev(s, KA))
    wb = W.Writer(s, _sctx(s, KB), construer=_Tokens(30, 20), rules=RULES)
    wb._url_map = {REVIEW_URL: ra[0].unit_iri}
    if damage == "no record":
        wb.stage([_review(KB)])
    else:
        rb = wb.run([_review(KB, text="nothing decided here\n")])
        rec = s.record(s.resolve(R.construal_id(rb[0].pass_iri)))
        del s.objects[rec["source"]]
    assert len(_passes_of(s, ra[0].unit_iri)) == 2
    assert _numbers(_sev(s, KA)) == a_before
    wa, _ = _read_source(s, KA, [_review(KA), _other(KA, 8)],
                         "scope/S-run2")
    assert wa.construer_calls == 0
    assert _numbers(_sev(s, KA))[:2] == a_before[:2]


def test_one_source_newer_revision_in_flight_reads_no_older_records():
    """One source, three revisions of one review, the newest
    staged but not construed. Status reads the newest pass
    (not covered yet) and does not read the records of the older revisions:
    one record read for revision 2 (the batch read asked only for the
    newest pass's) and one of the unit concept; no record nor stored object
    of the first revision."""
    s = _two_store()
    _, r1 = _read_source(s, KA, [_review(KA, rev=1)], "scope/S-run1")
    _read_source(s, KA, [_review(KA, rev=2, text="v2\nQUESTION: Keep?\n")],
                 "scope/S-run2")
    wa = W.Writer(s, _sctx(s, KA), construer=_Tokens(1, 1), rules=RULES)
    wa.stage([_review(KA, rev=3, text="v3\nQUESTION: Keep more?\n")])
    assert len(_passes_of(s, r1[0].unit_iri)) == 3
    first_rec = s.record(s.resolve(R.construal_id(r1[0].pass_iri)))
    s.reads.clear()
    gets = s.s3_gets
    ev = _sev(s, KA)
    assert ev.covered == frozenset() and not ev.counters.get("malformed")
    assert s.reads.count(coverage.RECORD) == 2        # revision 2's record, the unit concept
    assert s.s3_gets - gets == 2                       # the manifest and revision 2's record
    del s.objects[first_rec["source"]]                 # revision 1's record is never needed
    assert _sev(s, KA).covered == frozenset()


# ── prior claims of the unit's own URL, open issues by project ────────────

#: The description both sources' copies of the pull request hold.
_SHARED = "DECISION: Split the tests by package? => Yes"


def _shared_review(key):
    pkg = key.split(":", 1)[1]
    return _review(key, text=f"pull request #7 in repository {pkg}\n{_SHARED}\n"
                             f"DECISION: Keep the {pkg} runner? => Yes\n")


def _decisions(s, question):
    return [n for n, v in s.nodes.items() if v["type"] == "Decision"
            and v["props"].get("memory:question") == question]


def _issues(s, question):
    return [n for n, v in s.nodes.items() if v["type"] == "Issue"
            and v["props"].get("dcterms:description") == question]


def _sent_prior(w):
    """unit key -> the prior claims the writer's construer was shown (items
    shown none are left out)."""
    return {u.key: list(u.prior) for p in w.construer.inner.prompts for u in p.units if u.prior}


@pytest.mark.parametrize("first,second", [(KA, KB), (KB, KA)])
def test_the_second_source_of_one_url_is_shown_the_firsts_claims(first, second):
    """The second source of one pull request is shown, as prior, the claims
    the first recorded for its URL (not only a unit's linked URLs are
    asked), so a construer that follows the prompt
    records the shared decision once in the project. Each source still has
    its own concept, pass and numbers; nothing is adopted."""
    s = _two_store()
    w1, r1 = _read_source(s, first, [_shared_review(first)], "scope/S-run1")
    assert _sent_prior(w1) == {}
    before = _numbers(_sev(s, first))
    w2, r2 = _read_source(s, second, [_shared_review(second)], "scope/S-run2")
    shown = _sent_prior(w2)[_shared_review(second).ref.key]
    assert shown and any(_SHARED in c for c in shown), shown
    assert len(_decisions(s, "Split the tests by package?")) == 1
    pkg2 = second.split(":", 1)[1]
    assert len(_decisions(s, f"Keep the {pkg2} runner?")) == 1   # its own part is still read
    assert r2[0].unit_iri != r1[0].unit_iri and not r2[0].adopted
    assert _numbers(_sev(s, first)) == before
    assert _numbers(_sev(s, second))[:3] == ([_shared_review(second).ref.key], {}, 1)


def test_a_unit_is_not_shown_its_own_concepts_earlier_claims():
    """The own-URL read leaves out the unit's own concept's claims
    (``coverage.PRIOR_OTHERS``): a new revision of one review is construed
    whole, and records its decision again on its new pass."""
    s = _two_store()
    _read_source(s, KA, [_shared_review(KA)], "scope/S-run1")
    again = _review(KA, rev=1794311016000001,
                    text=f"pull request #7 in package PkgA, revision 2\n{_SHARED}\n")
    w2, r2 = _read_source(s, KA, [again], "scope/S-run2")
    assert _sent_prior(w2) == {} and w2.construer_calls == 1
    assert len(_passes_of(s, r2[0].unit_iri)) == 2


def test_prior_claims_of_a_url_leave_out_only_the_named_concept():
    """``coverage.prior_claims(exclude_unit=)`` reads every Evidence of the
    URL in the scopes but the named concept's; without it, all of them."""
    s = _two_store()
    _, ra = _read_source(s, KA, [_shared_review(KA)], "scope/S-run1")
    _, rb = _read_source(s, KB, [_review(KB,
                                                  text="#7 PkgB\nDECISION: B only? => Yes\n")],
                         "scope/S-run2")
    scopes = [s.resolve("scope/S-harv"), s.resolve("scope/S-proj")]
    every = coverage.prior_claims(s.read, scopes, REVIEW_URL)
    not_a = coverage.prior_claims(s.read, scopes, REVIEW_URL, exclude_unit=ra[0].unit_iri)
    not_b = coverage.prior_claims(s.read, scopes, REVIEW_URL, exclude_unit=rb[0].unit_iri)
    assert len(every) == 3 and set(not_a) | set(not_b) == set(every)
    assert [c for c in not_a if "B only" in c] == not_a and len(not_a) == 1
    assert all("B only" not in c for c in not_b) and len(not_b) == 2


def test_a_prefetched_batch_is_shown_the_other_sources_claims_and_not_its_own():
    """``Writer.prefetch`` builds the next batch's prompts before staging
    (no unit IRI yet): the own-URL read still leaves out the concept the
    batch will be written under, and shows another source's claims."""
    s = _two_store()
    _, ra = _read_source(s, KA, [_shared_review(KA), _other(KA, 8)],
                         "scope/S-run1")
    wa = W.Writer(s, _sctx(s, KA), construer=_Tokens(1, 1), rules=RULES)
    wa.unit_iri(REVIEW_URL, _shared_review(KA).ref.key, [REVIEW_URL])
    pf = wa.prefetch([_review(KA, rev=1794311016000001,
                              text=f"revision 2\n{_SHARED}\n")])
    assert pf is not None and pf.done.wait(10)
    assert [list(u.prior) for p in pf.plan["prompts"] for u in p.units] == [[]]
    wb = W.Writer(s, _sctx(s, KB), construer=_Tokens(1, 1), rules=RULES)
    wb.unit_iri(REVIEW_URL, _shared_review(KB).ref.key, [REVIEW_URL])
    pf = wb.prefetch([_shared_review(KB)])
    assert pf is not None and pf.done.wait(10)
    (shown,) = [list(u.prior) for p in pf.plan["prompts"] for u in p.units]
    assert any(_SHARED in c for c in shown), shown


#: An open question two items of the project ask, under two URLs.
_ASKED = "Ship both packages together?"


@pytest.mark.parametrize("first,second", [(KA, KB), (KB, KA)])
def test_an_open_question_another_source_recorded_is_not_written_again(first, second):
    """Two sources of one project, two items with different URLs (no
    prior is shown), the same open question. The second source's Arguments
    go onto the first's Issue and Positions, as within one source (a read
    keyed by the registration would write a second Issue). Each source stays
    covered."""
    s = _two_store()
    _read_source(s, first, [_review(first, n=7, text=f"#7\nQUESTION: {_ASKED}\n")],
                 "scope/S-run1")
    _read_source(s, second, [_review(second, n=8, url="https://github.com/example/shared/pull/8",
                                     text=f"#8\nQUESTION: {_ASKED}\n")], "scope/S-run2")
    (issue,) = _issues(s, _ASKED)
    args = [n for n, v in s.nodes.items() if v["type"] == "Argument"]
    assert len(args) == 2
    positions = {p for a in args for p in s.nodes[a]["edges"].get("ibis:supports", [])}
    assert positions and all(issue in s.nodes[p]["edges"]["ibis:responds-to"] for p in positions)
    assert _sev(s, first).covered and _sev(s, second).covered


def test_an_open_question_on_an_adopted_v1_concept_is_found():
    """An item written on an adopted v1 Resource (no edge to the
    registration) asked a question; another item of the same source asks it
    again. A registration walk would not reach the adopted concept and
    would write the question twice."""
    s = _two_store()
    legacy = _legacy(s)
    _, r1 = _read_source(s, KA, [_review(KA, text=f"#7\nQUESTION: {_ASKED}\n")],
                         "scope/S-run1")
    assert r1[0].unit_iri == legacy
    _read_source(s, KA, [_review(KA, n=8, url="https://github.com/example/shared/pull/8",
                                          text=f"#8\nQUESTION: {_ASKED}\n")], "scope/S-run2")
    assert len(_issues(s, _ASKED)) == 1


def test_a_new_revision_of_one_item_writes_its_own_open_question_as_before():
    """Guard: the open-issues read leaves out the item's own concept, so a
    new revision that asks the same question writes its own Issue on its new
    pass."""
    s = _two_store()
    _read_source(s, KA, [_review(KA, text=f"#7\nQUESTION: {_ASKED}\n")],
                 "scope/S-run1")
    _read_source(s, KA, [_review(KA, rev=1794311016000001,
                                          text=f"#7 revision 2\nQUESTION: {_ASKED}\n")],
                 "scope/S-run2")
    assert len(_issues(s, _ASKED)) == 2


def test_the_stub_construer_leaves_out_a_claim_its_prior_quotes():
    """The stub follows the prompt's prior contract
    (``construal.PRIOR_HEADER``): a claim whose line a prior claim quotes is
    not in its answer; the others are."""
    u = construal.BatchUnit(key="code:pkg:1", text=f"x\n{_SHARED}\nQUESTION: {_ASKED}\n")
    p = construal.build_prompt([u], rules=RULES,
                               prior={u.key: [f"'{_SHARED}' in pkg: change 1"]})
    text = _stub_construer.StubConstruer("fixed").complete(p).text
    assert "Split the tests by package?" not in text and _ASKED in text
    bare = construal.build_prompt([u], rules=RULES)
    assert "Split the tests by package?" in _stub_construer.StubConstruer("fixed").complete(bare).text


def test_a_resumed_attempts_first_prefetch_leaves_out_its_adopted_concepts_claims():
    """A resumed attempt (manifest already written) prefetches
    its first batch before any adoption read. The own-URL read must still
    leave out the claims of the concept the item is adopted onto (a v1
    Resource with an earlier v2 pass), not the minted id's."""
    s = _two_store()
    legacy = _legacy(s)
    _, r1 = _read_source(s, KA, [_shared_review(KA)], "scope/S-run1")
    assert r1[0].unit_iri == legacy
    wa = W.Writer(s, _sctx(s, KA), construer=_Tokens(1, 1), rules=RULES)
    assert wa._url_map is None
    s.reads.clear()
    pf = wa.prefetch([_review(KA, rev=1794311016000001, text=f"revision 2\n{_SHARED}\n"),
                      _other(KA, 9)])
    assert pf is not None and pf.done.wait(10)
    assert s.reads.count(coverage.ADOPTION) == 1          # one read for the batch
    assert [list(u.prior) for p in pf.plan["prompts"] for u in p.units] == [[], []]
    assert wa._url_map is None and wa.prior == {}


# ── a resumed attempt's later batches ──────────────────────────────────────

URL8 = "https://github.com/example/shared/pull/8"


def _legacy8(s):
    """A v1 Resource for pull request #8 (no nm-unit), in the project."""
    return s.plant("resource/R-0legacy8", "Resource",
                   {"dcterms:source": URL8, "dcterms:description": "Pull request #8"},
                   {"dcterms:isPartOf": [s.resolve("scope/S-proj")]})


def _review8(key=KA):
    return _review(key, n=8, url=URL8, text="pull request #8\nQUESTION: Keep #8?\n")


def _units_made(s):
    """The nm-unit concepts in the store, by unit key."""
    out = {}
    for nid, v in s.nodes.items():
        line = nm_lines.parse(v["props"].get("dcterms:description"))
        if v["type"] == "Resource" and line is not None and line.kind == "nm-unit":
            out[line.fields.get("unit_key")] = nid
    return out


def test_a_later_batch_of_a_resumed_attempt_adopts_its_v1_resource():
    """A writer that made no adoption read before its first batch (a resumed
    attempt: the manifest exists, so no ``unit_iri`` over the whole list)
    still adopts the v1 Resource of a later batch's URL: keeping the map of
    the first ``stage`` for the run would mint the item a new concept and
    construe it again."""
    s = _two_store()
    legacy = _legacy8(s)
    w = W.Writer(s, _sctx(s, KA), construer=_Tokens(1, 1), rules=RULES)
    s.reads.clear()
    r1 = w.run([_other(KA, 7)])
    r2 = w.run([_review8()])
    assert all(r.blocked is None for r in r1 + r2)
    assert r2[0].unit_iri == legacy and r2[0].adopted
    assert KA + ":pull/8" not in _units_made(s)          # no duplicate concept
    assert _passes_of(s, legacy) == [r2[0].pass_iri]
    assert s.reads.count(coverage.ADOPTION) == 2           # one per batch with new URLs
    w.run([_review8(), _other(KA, 7)])            # asked URLs, hit or not, are
    assert s.reads.count(coverage.ADOPTION) == 2           # not asked again


def test_the_manifest_names_each_units_concept_on_a_resumed_attempt():
    """The manifest is the run's frozen list and ``status`` reads each
    item's passes on the concept its entry names: a resumed attempt seeded
    with it writes each unit there, with no adoption read, even when the
    graph would now answer otherwise (a v1 Resource planted after the
    listing does not move a unit the list minted)."""
    s = _two_store()
    legacy = _legacy8(s)
    units = [_other(KA, 7), _review8(), _other(KA, 9)]
    wa = W.Writer(s, _sctx(s, KA), construer=_Tokens(1, 1), rules=RULES)
    urls = [u.canonical_url for u in units]
    s.reads.clear()
    iris = [wa.unit_iri(u.canonical_url, u.ref.key, urls) for u in units]
    assert iris[1] == legacy and iris[2] != legacy
    assert s.reads.count(coverage.ADOPTION) == 1           # the listing: one read
    entries = [{"key": u.ref.key, "unit": i} for u, i in zip(units, iris)]
    wa.run(units[:1])                                      # the first attempt stops here
    s.plant("resource/R-0legacy9", "Resource",             # after the listing
            {"dcterms:source": units[2].canonical_url, "dcterms:description": "Pull request #9"},
            {"dcterms:isPartOf": [s.resolve("scope/S-proj")]})
    wb = W.Writer(s, _sctx(s, KA), construer=_Tokens(1, 1), rules=RULES)
    wb.use_manifest(entries)
    s.reads.clear()
    res = wb.run(units[1:2]) + wb.run(units[2:])
    assert all(r.blocked is None for r in res)
    assert [r.unit_iri for r in res] == iris[1:]
    assert res[0].adopted and not res[1].adopted
    assert s.reads.count(coverage.ADOPTION) == 0
    assert sorted(_units_made(s)) == [KA + ":pull/7", KA + ":pull/9"]
    assert wb.unit_iri(URL8, KA + ":pull/8") == legacy
    # The graph now answers legacy9 for #9; the manifest wins.
    assert wb.unit_iri(units[2].canonical_url, units[2].ref.key) == iris[2]
    assert s.reads.count(coverage.ADOPTION) == 0


def test_a_later_prefetch_leaves_out_its_adopted_concepts_claims():
    """The own-URL prior read of a later batch prefetched on a resumed
    attempt leaves out the claims of the concept the item will be written on
    (the v1 Resource it adopts), not the minted id's: the run's map holds
    only batch 1's URLs, so the batch's URLs are read (for every batch)."""
    s = _two_store()
    legacy = _legacy(s)
    _, r1 = _read_source(s, KA, [_shared_review(KA)], "scope/S-run1")
    assert r1[0].unit_iri == legacy
    wa = W.Writer(s, _sctx(s, KA), construer=_Tokens(1, 1), rules=RULES)
    wa.run([_other(KA, 9)])                       # batch 1 of the resumed attempt
    assert wa._url_map is not None and REVIEW_URL not in wa._url_map
    s.reads.clear()
    pf = wa.prefetch([_review(KA, rev=1794311016000001, text=f"revision 2\n{_SHARED}\n")])
    assert pf is not None and pf.done.wait(10)
    assert [list(u.prior) for p in pf.plan["prompts"] for u in p.units] == [[]]
    assert s.reads.count(coverage.ADOPTION) == 1
    assert REVIEW_URL not in wa._url_map                   # the prefetch read is not cached
    (res,) = wa.run([_review(KA, rev=1794311016000001, text=f"revision 2\n{_SHARED}\n")])
    assert res.unit_iri == legacy


def test_a_resumed_prefetch_takes_the_manifests_concept_with_no_adoption_read():
    """A resumed attempt seeded with its manifest prefetches its
    first batch; the own-URL prior read leaves out the claims of the concept
    the manifest names (a v1 Resource with an earlier v2 pass), with no
    adoption read, and the run's map stays unread."""
    s = _two_store()
    legacy = _legacy(s)
    _, r1 = _read_source(s, KA, [_shared_review(KA)], "scope/S-run1")
    assert r1[0].unit_iri == legacy
    u = _review(KA, rev=1794311016000001, text=f"revision 2\n{_SHARED}\n")
    wb = W.Writer(s, _sctx(s, KA), construer=_Tokens(1, 1), rules=RULES)
    wb.use_manifest([{"key": u.ref.key, "unit": legacy}])
    s.reads.clear()
    pf = wb.prefetch([u])
    assert pf is not None and pf.done.wait(10)
    assert [list(x.prior) for p in pf.plan["prompts"] for x in p.units] == [[]]
    assert s.reads.count(coverage.ADOPTION) == 0
    assert wb._url_map is None
    (res,) = wb.run([u])
    assert res.unit_iri == legacy and s.reads.count(coverage.ADOPTION) == 0


def test_a_prefetch_of_an_asked_url_outside_the_manifest_reads_nothing_again():
    """For a unit outside the manifest whose URL the run has
    asked already (the listing's ``unit_iri`` over every URL), the prefetch
    makes no adoption read, and its own-URL prior read leaves out the claims
    of the concept the run's map adopts (a v1 Resource with an earlier v2
    pass), not the minted id's."""
    s = _two_store()
    legacy = _legacy(s)
    _, r1 = _read_source(s, KA, [_shared_review(KA)], "scope/S-run1")
    assert r1[0].unit_iri == legacy
    nine = _other(KA, 9)
    wa = W.Writer(s, _sctx(s, KA), construer=_Tokens(1, 1), rules=RULES)
    urls = [nine.canonical_url, REVIEW_URL]
    assert wa.unit_iri(REVIEW_URL, KA + ":pull/7", urls) == legacy
    s.reads.clear()
    u = _review(KA, rev=1794311016000001, text=f"revision 2\n{_SHARED}\n")
    pf = wa.prefetch([u, nine])
    assert pf is not None and pf.done.wait(10)
    assert [list(x.prior) for p in pf.plan["prompts"] for x in p.units] == [[], []]
    assert s.reads.count(coverage.ADOPTION) == 0


def test_a_later_run_seeded_with_its_manifest_makes_no_create_for_its_own_unit():
    """A later run's listing finds this source's own unit
    concept by URL and its manifest names the minted id; seeded with that
    manifest, the writer makes no create call for the concept (the map says
    it exists)."""
    s = _two_store()
    u = _other(KA, 7)
    _, r1 = _read_source(s, KA, [u], "scope/S-run1")
    wa = W.Writer(s, _sctx(s, KA), construer=_Tokens(1, 1), rules=RULES)
    iri = wa.unit_iri(u.canonical_url, u.ref.key, [u.canonical_url])
    assert iri == r1[0].unit_iri
    wa.use_manifest([{"key": u.ref.key, "unit": iri}])
    s.calls.clear()
    (res,) = wa.run([u])
    assert res.blocked is None and res.unit_iri == iri and not res.adopted
    assert [c for c in s.calls if c[0] == "CreateEntity"
            and s.resolve(c[1]["@id"]) == iri] == []


def test_a_manifest_entry_without_a_unit_is_left_to_the_adoption_read():
    """``use_manifest`` skips an entry with no key or no unit
    (and anything not an entry); such a unit is adopted by the adoption
    read, as without a manifest."""
    s = _two_store()
    legacy = _legacy8(s)
    w = W.Writer(s, _sctx(s, KA), construer=_Tokens(1, 1), rules=RULES)
    w.use_manifest([{"key": KA + ":pull/8"}, "junk", {"unit": legacy}, None])
    assert w._manifest_units == {}
    s.reads.clear()
    (res,) = w.run([_review8()])
    assert res.unit_iri == legacy and res.adopted
    assert s.reads.count(coverage.ADOPTION) == 1


# ── cross-source links (dcterms:references; ResourceUpdate references) ─────

GH_KEY = "github:github.com/o/r"
LSHA = "cd" * 20
COMMIT_URL = f"https://github.com/o/r/commit/{LSHA}"
PR_URL = "https://github.com/o/r/pull/5"
ISSUE_URL = "https://github.com/o/r/issues/9"


def _gh_writer(s):
    ctx = R.Context(project=s.resolve("scope/S-proj"), harvested=s.resolve("scope/S-harv"),
                    registration=s.resolve("entity/X-reg"), source_key=GH_KEY, tags=TAGS)
    return W.Writer(s, ctx, construer=_stub_construer.StubConstruer("fixed"), rules=RULES)


def _pr(links=(COMMIT_URL, ISSUE_URL), body="pr body\n", rev=1):
    return Unit(ref=UnitRef(adapter="github", root_id="github.com/o/r", unit_id="pull/5", rev=rev),
                canonical_url=PR_URL, title="o/r: PR #5 Use X", body=body, complete=True,
                linked_urls=list(links) or None)


def _gh_commit(links=(PR_URL,)):
    return Unit(ref=UnitRef(adapter="code", root_id="github.com/o/r", unit_id=LSHA, rev=LSHA),
                canonical_url=COMMIT_URL, title="o/r: Use X (#5)", body="commit body\n",
                complete=True, linked_urls=list(links) or None)


def _refs(s, iri):
    return s.nodes[iri]["edges"].get("dcterms:references", [])


def _link_calls(s):
    return [c[1] for c in s.calls
            if c[0] == "ResourceUpdate" and c[1].get("references") is not None]


def test_link_to_another_sources_unit_both_orders_converge():
    """A commit written before its pull request links nothing (no target yet,
    not an error); the pull request then links its merge commit. A replay of
    either writes nothing at all: the links are written
    when a unit is first written, so the commit's replay does not add its
    late edge back (the ``link`` verb does, ``test_bf2_link``). The issue it
    names has no unit: no edge."""
    s = _store()
    c_res = _writer(s).run([_gh_commit()])[0]
    assert c_res.blocked is None and c_res.construed
    assert _refs(s, c_res.unit_iri) == [] and _link_calls(s) == []
    p_res = _gh_writer(s).run([_pr()])[0]
    assert p_res.blocked is None and p_res.construed
    assert _refs(s, p_res.unit_iri) == [c_res.unit_iri]
    assert s.influenced[p_res.unit_iri] == ["ResourceUpdate references 1"]
    for replay in (lambda: _gh_writer(s).run([_pr()]), lambda: _writer(s).run([_gh_commit()])):
        calls, nodes = len(s.calls), copy.deepcopy(s.nodes)
        influenced = copy.deepcopy(s.influenced)
        assert all(r.blocked is None for r in replay())
        # Idempotent: the store records every write (create, update, S3 put,
        # resolve) as a call; none, no node or edge changed, no Interaction.
        assert s.calls[calls:] == [] and s.nodes == nodes and s.influenced == influenced
    assert _refs(s, c_res.unit_iri) == []
    assert _refs(s, p_res.unit_iri) == [c_res.unit_iri]  # never doubled


def test_link_a_unit_read_again_with_changes_links_what_exists_now():
    """A pull request written before its merge commit links nothing; the
    commit then links it (written second: at once); the pull request read
    again unchanged writes nothing, and read again with changes (a new pass)
    adds its edge to the merge commit."""
    s = _store()
    p_res = _gh_writer(s).run([_pr()])[0]
    assert p_res.blocked is None and _refs(s, p_res.unit_iri) == []
    c_res = _writer(s).run([_gh_commit()])[0]
    assert c_res.blocked is None and _refs(s, c_res.unit_iri) == [p_res.unit_iri]
    before = len(_link_calls(s))
    _gh_writer(s).run([_pr()])
    assert len(_link_calls(s)) == before and _refs(s, p_res.unit_iri) == []
    again = _gh_writer(s).run([_pr(body="pr body, edited\n", rev=2)])[0]
    assert again.blocked is None and again.unit_iri == p_res.unit_iri
    assert _refs(s, p_res.unit_iri) == [c_res.unit_iri]
    assert len(_link_calls(s)) == before + 1


def test_link_missing_target_is_not_an_error():
    s = _store()
    res = _writer(s).run([_gh_commit(links=("https://github.com/o/r/pull/404",))])[0]
    assert res.blocked is None and res.construed and _link_calls(s) == []


def test_link_targets_only_units_in_the_project_tree():
    """A Resource with the url that is not a unit (no nm-unit line, no pass),
    or a unit outside the project's tree, is never a target; a v1 Resource a
    source writes its passes on is (``coverage.link_targets``)."""
    s = _store()
    other = s.add_scope("scope/S-other")
    s.plant("resource/R-plain", "Resource", {"dcterms:source": PR_URL, "memory:uri": PR_URL},
            {"dcterms:isPartOf": [s.resolve("scope/S-proj")]})
    s.plant("resource/R-far", "Resource", {
        "dcterms:source": PR_URL, "memory:uri": PR_URL,
        "dcterms:description": nm_lines.render("nm-unit", {"source_key": GH_KEY,
                                                           "unit_key": "github:x:pull/5"})},
        {"dcterms:isPartOf": [other]})
    res = _writer(s).run([_gh_commit()])[0]
    assert res.blocked is None and _refs(s, res.unit_iri) == []
    assert coverage.link_targets(s.read, s.resolve("scope/S-proj"), [PR_URL]) == {}
    # A v1 Resource a source adopted carries that source's pass.
    s.plant("resource/R-pass", "Resource", {"dcterms:description": R.PassLine(
        unit=s.resolve("resource/R-plain"), rev="1", coverage="1/1", sha256="0" * 64, bytes=1,
        parts="1:" + "0" * 64).line()},
        {"prov:wasDerivedFrom": [s.resolve("resource/R-plain")]})
    assert coverage.link_targets(s.read, s.resolve("scope/S-proj"), [PR_URL]) == {
        PR_URL: [s.resolve("resource/R-plain")]}


def test_link_write_failure_leaves_the_unit_covered_and_a_lost_lease_stops():
    s = _store()
    _gh_writer(s).run([_pr(links=())])

    def boom(src, tgts):
        raise RuntimeError("graph refused")
    s.add_references = boom
    res = _writer(s).run([_gh_commit()])[0]
    assert res.blocked is None and res.construed

    def lost(src, tgts):
        raise graph.LeaseLost("lost")
    s2 = _store()
    _gh_writer(s2).run([_pr(links=())])
    s2.add_references = lost
    with pytest.raises(graph.LeaseLost):
        _writer(s2).run([_gh_commit()])


def test_link_read_failure_leaves_the_unit_covered():
    s = _store()

    def boom(project, urls):
        raise coverage.AdoptionTruncated("malformed")
    s.link_targets = boom
    res = _writer(s).run([_gh_commit()])[0]
    assert res.blocked is None and res.construed and _link_calls(s) == []


def test_link_prior_claims_keep_their_order():
    """A commit is shown its linked units' claims in the order of its links:
    here the pull request its subject names (``fetchers.code.commit_links``,
    which reads the subject only) after an issue it was linked to first."""
    from neptune_memory.backfill.fetchers import code as code_fetcher
    body = (f"commit {LSHA}\nAuthor: a <a@example.com>\nDate: d\n\n    Use X (#5)\n\n"
            "    Fixes the cache.\n\ndiff --git a/f b/f\n+(#6)\n")
    assert code_fetcher.commit_links(body, "github.com/o/r") == [PR_URL]
    assert code_fetcher.commit_links(body, "pkg") == []  # not a GitHub root
    issue = Unit(ref=UnitRef(adapter="github", root_id="github.com/o/r", unit_id="issues/9",
                             rev=1),
                 canonical_url=ISSUE_URL, title="o/r: issue #9 Use X",
                 body="issue\nDECISION: Use X? => Yes\n", complete=True)
    s = _store()
    _gh_writer(s).run([issue])
    _gh_writer(s).run([_pr(links=(), body="pr\nDECISION: Keep Z? => Yes\n")])
    seer = _SeesPrior({})
    commit = _gh_commit(links=[ISSUE_URL] + code_fetcher.commit_links(body, "github.com/o/r"))
    W.Writer(s, _ctx(s), construer=seer, rules=RULES).run([commit])
    prior = seer.prior[commit.ref.key]
    first_issue = next(i for i, c in enumerate(prior) if "Use X" in c)
    first_pr = next(i for i, c in enumerate(prior) if "Keep Z" in c)
    assert first_issue < first_pr
