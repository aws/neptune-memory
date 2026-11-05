#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""VE signature / absent-status silent promotion.

Covers the previously-UNTESTED surface: versioning a node whose memory:status
EDGE is absent (a bare node — e.g. one created via generic CreateEntity, which
writes no status edge, or a concept whose status edge was never set). The
decision (model-proven in VersionedEntity.tla + VersionedEntitySplit.tla):

  - versioned-ness is the iana:latest-version edge; status is a SEPARATE
    lifecycle facet (always an EDGE to a SKOS concept; a bare `status`
    PROPERTY is not a status and is ignored).
  - first-version creation: ABSENT status edge  -> silently promote to active;
                            explicit non-active   -> reject with a clear reason.
  - normal swap (v>0): same — absent status edge promoted to active.

All existing versioning tests create via typed tools, which always set an
active status edge, so this file is the only coverage of the absent-edge path.

Uses moto to mock S3 (ResourceUpdate content tiering) — no real AWS.
Requires a local Neptune Analytics container (enforced by harness).
"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

from moto import mock_aws
import boto3

_BUCKET = f"neptune-memory-{os.environ.get('NEPTUNE_GRAPH_ID', 'local')}"
os.environ["NEPTUNE_MEMORY_S3_BUCKET"] = _BUCKET

_mock = mock_aws()
_mock.start()

import unittest.mock as _um
# _embed / _generate_abstract are imported INTO server's namespace
# (from neptune_memory.graph import _embed, _generate_abstract), so patch BOTH
# the source (graph) and the re-exported binding (server) — otherwise callers
# like DecisionRecord use server._embed and hit moto-intercepted Bedrock
# (KeyError 'embedding'). moto's mock_aws intercepts ALL AWS incl. Bedrock, so
# these mocks must fully stand in for real embedding/abstract calls.
_patches = [
    _um.patch("neptune_memory.graph._embed", return_value=[0.1] * 1024),
    _um.patch("neptune_memory.server._embed", return_value=[0.1] * 1024),
    _um.patch("neptune_memory.graph._generate_abstract", return_value="abstract"),
    _um.patch("neptune_memory.server._generate_abstract", return_value="abstract"),
]
for _p in _patches:
    _p.start()

_s3 = boto3.client("s3", region_name="us-east-1")
try:
    _s3.create_bucket(Bucket=_BUCKET)
except Exception:
    pass

import neptune_memory.graph as _g
_g._s3 = None  # reset cached client so it picks up the moto mock

from neptune_memory.server import (
    ResourceCreate, ResourceUpdate, ResourceGet,
    ProcedureUpdate, ProcedureGet,
    ConstraintAdd, ConstraintUpdate,
    DecisionRecord, DecisionUpdate,
    CreateEntity, ProcedureCreate,
)
from neptune_memory.graph import _query_read, _resolve_id
from neptune_memory.vocab import (
    MEMORY_STATUS, STATUS_ACTIVE, STATUS_DEPRECATED, STATUS_UPHELD,
    SKOS_CONCEPT, SKOS_PREF_LABEL, RDFS_LABEL, MEMORY_DECISION,
    MEMORY_SEQ, DCTERMS_SOURCE,
)


# ── Helpers ────────────────────────────────────────────────────────────

def _status_edge(entity_id):
    """Return the status concept id the entity's memory:status edge points at,
    or None if there is no status edge. Resolves the id so it matches the
    stored full-IRI node regardless of input form (bare / path / full)."""
    rows = _query_read(
        f"MATCH (n {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS sid",
        {"id": _resolve_id(entity_id)})
    return rows[0]["sid"] if rows else None


def _strip_status_edge(entity_id):
    """Delete the entity's memory:status edge (simulate a bare / no-status
    node). Localhost test endpoint is exempt from the destructive guard; the
    match is id-constrained regardless."""
    _raw_query(  # noqa: F405 — from harness
        f"MATCH (n {{id: $id}})-[r:`{MEMORY_STATUS}`]->() DELETE r",
        {"id": _resolve_id(entity_id)})


def _set_status_edge(entity_id, status_iri, label):
    """Attach an explicit status edge (MERGE concept + edge)."""
    _raw_query(  # noqa: F405
        f"MATCH (n {{id: $id}}) "
        f"MERGE (s:`{SKOS_CONCEPT}` {{id: $sid}}) "
        f"ON CREATE SET s.`{RDFS_LABEL}` = $lbl, s.`{SKOS_PREF_LABEL}` = $lbl "
        f"MERGE (n)-[:`{MEMORY_STATUS}`]->(s)",
        {"id": _resolve_id(entity_id), "sid": status_iri, "lbl": label})


# ══════════════════════════════════════════════════════════════════════
#  ABSENT STATUS EDGE  →  silent promotion to active on first version
# ══════════════════════════════════════════════════════════════════════

@test("Resource: no status edge -> first ResourceUpdate promotes to active + v/1")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/sig-res-promote"))
    rid = r["id"]
    _strip_status_edge(rid)
    assert _status_edge(rid) is None, "precondition: status edge removed"
    out = json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="v1 body"))
    assert "error" not in out, f"bare-node update must succeed: {out}"
    assert "/v/1" in out.get("version_id", ""), f"expected v/1: {out}"
    assert _status_edge(rid) == STATUS_ACTIVE, \
        f"status edge must be promoted to active: {_status_edge(rid)}"


@test("Constraint: no status edge -> first ConstraintUpdate promotes to active + v/1")
def _():
    dr = json.loads(DecisionRecord(question="c?", answer="y",
                                   human_statement="human approved for test"))
    cid = json.loads(ConstraintAdd(text="bare constraint",
                                   source_decision=dr["id"]))["id"]
    _strip_status_edge(cid)
    assert _status_edge(cid) is None, "precondition: status edge removed"
    out = json.loads(ConstraintUpdate(constraint_id=cid, text="promoted text",
                                      expected_version=0))
    assert "error" not in out, f"bare-node update must succeed: {out}"
    assert "version_id" in out, f"expected version creation: {out}"
    assert _status_edge(cid) == STATUS_ACTIVE, \
        f"status edge must be promoted to active: {_status_edge(cid)}"


@test("Decision: no status edge -> first DecisionUpdate promotes to active + v/1")
def _():
    did = json.loads(DecisionRecord(question="d?", answer="y",
                                    human_statement="human approved for test"))["id"]
    _strip_status_edge(did)
    assert _status_edge(did) is None, "precondition: status edge removed"
    out = json.loads(DecisionUpdate(decision_id=did, answer="promoted answer",
                                    expected_version=0))
    assert "error" not in out, f"bare-node update must succeed: {out}"
    assert "version_id" in out, f"expected version creation: {out}"
    assert _status_edge(did) == STATUS_ACTIVE, \
        f"status edge must be promoted to active: {_status_edge(did)}"


@test("Procedure (CreateEntity bare concept, no v/1, no status) -> ProcedureUpdate promotes")
def _():
    # A Procedure made via generic CreateEntity has no version chain and no
    # status edge — the eager ProcedureCreate path is bypassed. First
    # ProcedureUpdate(body) must hit first-version creation and promote.
    pid = "procedure/PR-sig0bare1"
    r = json.loads(CreateEntity(json.dumps(
        {"@type": "memory:Procedure", "@id": pid, "title": "bare proc"})))
    assert "error" not in r, f"CreateEntity failed: {r}"
    assert _status_edge(pid) is None, "precondition: CreateEntity writes no status edge"
    out = json.loads(ProcedureUpdate(pid, expected_version=cv(pid), body="first body"))
    assert "error" not in out, f"bare-node update must succeed: {out}"
    assert "/v/1" in out.get("version_id", ""), f"expected v/1: {out}"
    assert _status_edge(pid) == STATUS_ACTIVE, \
        f"status edge must be promoted to active: {_status_edge(pid)}"


# ══════════════════════════════════════════════════════════════════════
#  CreateEntity end-to-end + junk status PROPERTY is ignored
# ══════════════════════════════════════════════════════════════════════

@test("Resource via CreateEntity (no status edge) -> ResourceUpdate promotes to active")
def _():
    rid = "resource/R-sig0ce01"
    r = json.loads(CreateEntity(json.dumps(
        {"@type": "memory:Resource", "@id": rid, "title": "bare res"})))
    assert "error" not in r, f"CreateEntity failed: {r}"
    assert _status_edge(rid) is None, "precondition: no status edge"
    out = json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="body"))
    assert "error" not in out, f"must promote + version: {out}"
    assert _status_edge(rid) == STATUS_ACTIVE


@test("CreateEntity junk status PROPERTY (no edge) is ignored -> promoted to active")
def _():
    # CreateEntity stores `status` as a bare property, NOT an edge. A property
    # is not a lifecycle status; the engine ignores it. A node with a
    # status='deprecated' PROPERTY but no status EDGE is still "absent" and is
    # promoted to active. (Documents the one-status-is-the-edge rule.)
    rid = "resource/R-sig0junk1"
    r = json.loads(CreateEntity(json.dumps(
        {"@type": "memory:Resource", "@id": rid, "title": "junk",
         "status": "deprecated"})))
    assert "error" not in r, f"CreateEntity failed: {r}"
    assert _status_edge(rid) is None, "precondition: property is not an edge"
    out = json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="body"))
    assert "error" not in out, \
        f"junk status property must be ignored (promote to active): {out}"
    assert _status_edge(rid) == STATUS_ACTIVE, \
        "a status PROPERTY must not block promotion; edge becomes active"


# ══════════════════════════════════════════════════════════════════════
#  Explicit NON-ACTIVE status edge  →  reject with a CLEAR reason
#  (no spurious version_conflict / "unknown reason" — AutoSDE :1021)
# ══════════════════════════════════════════════════════════════════════

@test("Resource with explicit deprecated EDGE -> first update rejected with clear reason")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/sig-res-dep"))
    rid = r["id"]
    _strip_status_edge(rid)
    _set_status_edge(rid, STATUS_DEPRECATED, "deprecated")
    out = json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="should fail"))
    assert "error" in out, f"deprecated entity must not be versioned: {out}"
    err = out["error"].lower()
    assert "deprecat" in err, f"error must name the deprecated cause: {out['error']}"
    assert "unknown reason" not in err, \
        f"must NOT be the old misleading error: {out['error']}"


@test("Decision with explicit upheld EDGE (non-active) -> rejected, names 'not active'")
def _():
    did = json.loads(DecisionRecord(question="d2?", answer="y",
                                    human_statement="human approved for test"))["id"]
    _strip_status_edge(did)
    _set_status_edge(did, STATUS_UPHELD, "upheld")
    out = json.loads(DecisionUpdate(decision_id=did, answer="should fail",
                                    expected_version=0))
    assert "error" in out, f"upheld (non-active) decision must not be versioned: {out}"
    err = out["error"].lower()
    assert "active" in err, f"error must mention active requirement: {out['error']}"
    assert "unknown reason" not in err, \
        f"must NOT be the old misleading error: {out['error']}"


# ══════════════════════════════════════════════════════════════════════
#  Promoted node then versions normally (regression on the normal-swap path)
# ══════════════════════════════════════════════════════════════════════

@test("Promoted bare node versions normally afterward (v/1 -> v/2)")
def _():
    r = json.loads(ResourceCreate(source="https://example.com/sig-res-after"))
    rid = r["id"]
    _strip_status_edge(rid)
    v1 = json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="v1"))   # promote + v/1
    assert "/v/1" in v1.get("version_id", ""), f"expected v/1: {v1}"
    v2 = json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="v2"))   # normal swap
    assert "/v/2" in v2.get("version_id", ""), f"expected v/2: {v2}"
    assert _status_edge(rid) == STATUS_ACTIVE


# ══════════════════════════════════════════════════════════════════════
#  Status domain per versioned type + uniform embed warning
# ══════════════════════════════════════════════════════════════════════

@test("ProcedureUpdate / ResourceUpdate reject statuses outside {active, deprecated}")
def _():
    pid = "procedure/PR-sig0dom01"
    json.loads(CreateEntity(json.dumps(
        {"@type": "memory:Procedure", "@id": pid, "title": "dom proc"})))
    rid = json.loads(ResourceCreate(source="https://example.com/sig-dom"))["id"]
    # include a raw non-vocabulary IRI (must not ride the
    # _resolve_status http passthrough) and a full vocab IRI outside the domain.
    from neptune_memory.vocab import STATUS_SUPERSEDED
    for bad in ("done", "superseded", "open",
                "http://example.com/not-a-status", STATUS_SUPERSEDED):
        po = json.loads(ProcedureUpdate(pid, expected_version=cv(pid), status=bad))
        assert "error" in po and "invalid procedure status" in po["error"].lower(), \
            f"ProcedureUpdate {bad}: expected domain rejection, got {po}"
        ro = json.loads(ResourceUpdate(rid, expected_version=cv(rid), status=bad))
        assert "error" in ro and "invalid resource status" in ro["error"].lower(), \
            f"ResourceUpdate {bad}: expected domain rejection, got {ro}"
    assert _status_edge(pid) is None, "rejected status must not land"
    assert _status_edge(rid) == STATUS_ACTIVE, "rejected status must not land"
    # A full vocab IRI inside the domain is accepted (IRI-form callers).
    assert "error" not in json.loads(ResourceUpdate(rid, expected_version=cv(rid), status=STATUS_DEPRECATED))
    assert _status_edge(rid) == STATUS_DEPRECATED


@test("ProcedureUpdate surfaces warning=embedding_failed like the other *Update tools")
def _():
    # uniform machine-readable flag across the four versioned
    # update tools; ProcedureUpdate keeps its human-readable `warnings` too.
    import neptune_memory.server as _srv
    pid = "procedure/PR-sig0emb01"
    json.loads(CreateEntity(json.dumps(
        {"@type": "memory:Procedure", "@id": pid, "title": "emb proc"})))
    orig = _srv._embed_node
    _srv._embed_node = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    try:
        out = json.loads(ProcedureUpdate(pid, expected_version=cv(pid), body="body"))
    finally:
        _srv._embed_node = orig
    assert "/v/1" in out.get("version_id", ""), f"version must still be created: {out}"
    assert out.get("warning") == "embedding_failed", f"expected flag: {out}"
    assert out.get("warnings"), f"human-readable detail retained: {out}"


@test("ResourceUpdate metadata-only re-embed failure surfaces warning")
def _():
    import neptune_memory.server as _srv
    rid = json.loads(ResourceCreate(source="https://example.com/sig-meta-emb"))["id"]
    orig = _srv._embed_node
    _srv._embed_node = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    try:
        out = json.loads(ResourceUpdate(rid, expected_version=cv(rid), title="new title"))
    finally:
        _srv._embed_node = orig
    assert "version_id" not in out and out.get("modified"), f"metadata-only: {out}"
    assert out.get("warning") == "embedding_failed", f"expected flag: {out}"


@test("ResourceUpdate deprecated pre-check fires by IRI, before S3")
def _():
    # The server pre-check (not the engine fallback) must reject: its message
    # is specific, and it runs before the S3 upload so no orphan object.
    rid = json.loads(ResourceCreate(source="https://example.com/sig-dep-iri"))["id"]
    _strip_status_edge(rid)
    _set_status_edge(rid, STATUS_DEPRECATED, "deprecated")
    # Relabel the canonical concept: identity is the IRI, not the label.
    _raw_query(  # noqa: F405
        f"MATCH (s {{id: $sid}}) SET s.`{SKOS_PREF_LABEL}` = 'renamed', "
        f"s.`{RDFS_LABEL}` = 'renamed'", {"sid": STATUS_DEPRECATED})
    before = {o["Key"] for o in _s3.list_objects_v2(Bucket=_BUCKET).get("Contents", [])}
    out = json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="should fail"))
    after = {o["Key"] for o in _s3.list_objects_v2(Bucket=_BUCKET).get("Contents", [])}
    assert "error" in out and "cannot add content to a deprecated resource" in out["error"].lower(), \
        f"expected the server pre-check message: {out}"
    assert after == before, f"no S3 object may be written on rejection: {after - before}"


@test("ResourceUpdate: status edge to a NON-vocabulary concept is not active")
def _():
    rid = json.loads(ResourceCreate(source="https://example.com/sig-nonvocab"))["id"]
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="v1"))  # versioned + active
    fake = "https://example.com/concept/CT-fake-active"
    _strip_status_edge(rid)
    _set_status_edge(rid, fake, "active")  # label says active, IRI does not
    out = json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="v2"))
    assert "error" in out, f"non-vocabulary status must not unlock versioning: {out}"


@test("ProcedureUpdate: legacy entity/X- version id versions to v/2")
def _():
    # Legacy ProcedureVersions minted with a generic entity/X-… id (seq=1)
    # used to read as v0 → first-version path → permanent spurious conflict.
    pid = "procedure/PR-sig0legacy"
    vid = "entity/X-sig0legacyv1"
    json.loads(CreateEntity(json.dumps(
        {"@type": "memory:Procedure", "@id": pid, "title": "legacy"})))
    _set_status_edge(pid, STATUS_ACTIVE, "active")
    from neptune_memory.vocab import (MEMORY_PROC_VER, MEMORY_SEQ, MEMORY_BODY,
                                      IANA_LATEST_VER, IANA_VER_HISTORY)
    _raw_query(  # noqa: F405
        f"MATCH (p {{id: $pid}}) "
        f"CREATE (v:`{MEMORY_PROC_VER}` {{id: $vid, `{MEMORY_SEQ}`: 1, `{MEMORY_BODY}`: 'old'}}) "
        f"CREATE (p)-[:`{IANA_LATEST_VER}`]->(v) CREATE (v)-[:`{IANA_VER_HISTORY}`]->(p)",
        {"pid": _resolve_id(pid), "vid": _resolve_id(vid)})
    out = json.loads(ProcedureUpdate(pid, expected_version=cv(pid), body="new"))
    assert "/v/2" in out.get("version_id", ""), f"expected v/2: {out}"
    meta = json.loads(ProcedureUpdate(pid, expected_version=cv(pid), title="renamed legacy"))
    assert "error" not in meta and meta.get("id"), f"metadata path: {meta}"
    rows = _query_read("MATCH (p {id: $pid}) RETURN p.`http://purl.org/dc/terms/title` AS t",
                       {"pid": _resolve_id(pid)})
    assert rows[0]["t"] == "renamed legacy", f"title must land, not be silently dropped: {rows}"


@test("ProcedureUpdate refuses non-Procedure ids and empty calls")
def _():
    rid = json.loads(ResourceCreate(source="https://example.com/sig-notproc"))["id"]
    out = json.loads(ProcedureUpdate(rid, expected_version=cv(rid), body="wrong type"))
    assert "error" in out and "procedure not found" in out["error"].lower(), \
        f"expected not-found for a Resource id: {out}"
    rows = _query_read(
        "MATCH (r {id: $rid})-[:`http://www.iana.org/assignments/relation/latest-version`]->(v) "
        "RETURN labels(v) AS l", {"rid": _resolve_id(rid)})
    assert not any("ProcedureVersion" in "".join(r["l"]) for r in rows), \
        f"no ProcedureVersion may attach to a Resource: {rows}"
    pid = "procedure/PR-sig0empty"
    json.loads(CreateEntity(json.dumps(
        {"@type": "memory:Procedure", "@id": pid, "title": "e"})))
    empty = json.loads(ProcedureUpdate(pid, expected_version=cv(pid)))
    assert "error" in empty, f"empty call must not report success: {empty}"
    fmt_only = json.loads(ProcedureUpdate(pid, expected_version=cv(pid), format="text/plain"))
    assert "error" in fmt_only, f"format without body must not report success: {fmt_only}"


@test("CreateEntity refuses all four version types, with or without @id")
def _():
    for t, iid in (("memory:ProcedureVersion", "procedure/PR-ce/v/1"),
                   ("memory:ResourceVersion", "resource/R-ce/v/1"),
                   ("memory:ConstraintVersion", "constraint/CN-ce/v/1"),
                   ("memory:DecisionVersion", "decision/D-ce/v/1")):
        for doc in ({"@type": t}, {"@type": t, "@id": iid}):
            out = json.loads(CreateEntity(json.dumps(doc)))
            assert "error" in out and "version nodes" in out["error"].lower(), \
                f"{doc}: expected refusal, got {out}"


@test("CreateEntity refuses a version-node @id under any type (rev-9 review item 9)")
def _():
    from neptune_memory.graph import _iri
    for iid in ("procedure/PR-ci/v/1", "resource/R-ci/v/3",
                "constraint/CN-ci/v/2", "decision/D-ci/v/1", _iri("procedure", "PR-ci2") + "/v/1"):
        for doc in ({"@id": iid, "title": "x"},
                    {"@type": "memory:Procedure", "@id": iid, "title": "x"},
                    {"@type": "skos:Concept", "id": iid}):
            out = json.loads(CreateEntity(json.dumps(doc)))
            assert "error" in out and "version-node id" in out["error"], \
                f"{doc}: expected refusal, got {out}"
            assert not _query_read("MATCH (n {id: $id}) RETURN n.id AS i",
                                   {"id": _resolve_id(iid)}), f"{iid} was written"
    # Non-version ids still work.
    out = json.loads(CreateEntity(json.dumps({"@type": "memory:Procedure",
                                              "@id": "procedure/PR-civ1x", "title": "ok"})))
    assert "error" not in out, out

# ══════════════════════════════════════════════════════════════════════
#  Readers: absent status = active; uniform short-name format
#  "scope" JSON-LD term is the isPartOf reference
# ══════════════════════════════════════════════════════════════════════

@test("ProcedureGet/ResourceGet report absent status as 'active', short name")
def _():
    pid = "procedure/PR-sig0get01"
    rid = "resource/R-sig0get01"
    assert "error" not in json.loads(CreateEntity(json.dumps(
        {"@type": "memory:Procedure", "@id": pid, "title": "bare get"})))
    assert "error" not in json.loads(CreateEntity(json.dumps(
        {"@type": "memory:Resource", "@id": rid, "title": "bare get r"})))
    assert _status_edge(pid) is None and _status_edge(rid) is None
    pg = json.loads(ProcedureGet(pid))
    rg = json.loads(ResourceGet(rid))
    assert pg.get("status") == "active", f"ProcedureGet: {pg}"
    assert rg.get("status") == "active", f"ResourceGet: {rg}"
    # Explicit status: both return the same short name (not IRI vs label)
    json.loads(ProcedureUpdate(pid, expected_version=cv(pid), status="deprecated"))
    json.loads(ResourceUpdate(rid, expected_version=cv(rid), status="deprecated"))
    assert json.loads(ProcedureGet(pid)).get("status") == "deprecated"
    assert json.loads(ResourceGet(rid)).get("status") == "deprecated"


@test("JSON-LD 'scope' term maps to dcterms:isPartOf as an IRI reference")
def _():
    from neptune_memory.graph import _JSONLD_CONTEXT, _compact_iri
    from neptune_memory.vocab import DCTERMS_IS_PART_OF
    t = _JSONLD_CONTEXT["scope"]
    assert t == {"@id": DCTERMS_IS_PART_OF, "@type": "@id"}, t
    # Reverse compaction of the edge IRI keeps the canonical prefixed name.
    assert _compact_iri(DCTERMS_IS_PART_OF) == "dcterms:isPartOf"
    # ...independent of context ordering: move the
    # "scope" alias to the END (where last-wins would pick it) and rebuild.
    import neptune_memory.graph as g
    saved = (dict(g._JSONLD_CONTEXT), dict(g._COMPACT_PROPS), list(g._COMPACT_NS))
    try:
        v = g._JSONLD_CONTEXT.pop("scope"); g._JSONLD_CONTEXT["scope"] = v
        g._COMPACT_PROPS.clear(); g._COMPACT_NS.clear()
        assert g._compact_iri(DCTERMS_IS_PART_OF) == "dcterms:isPartOf"
    finally:
        g._JSONLD_CONTEXT.clear(); g._JSONLD_CONTEXT.update(saved[0])
        g._COMPACT_PROPS.clear(); g._COMPACT_PROPS.update(saved[1])
        g._COMPACT_NS[:] = saved[2]


# ══════════════════════════════════════════════════════════════════════
#  Round-2 leftovers: regression guards
# ══════════════════════════════════════════════════════════════════════

@test("ResourceUpdate: legacy version node without memory:seq versions to v/2")
def _():
    from neptune_memory.graph import _query_write
    from neptune_memory.vocab import MEMORY_SEQ, IANA_PRED_VER
    rid = json.loads(ResourceCreate(source="https://example.com/legacy-seq"))["id"]
    v1 = json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="v1"))["version_id"]
    _query_write(f"MATCH (v {{id: $v}}) REMOVE v.`{MEMORY_SEQ}`", {"v": v1})
    # explicit 1, then the value the read tool reports for a seq-less legacy
    # node (must also be 2 — current_version uses the engine's reader rule)
    for ev in (1, "read"):
        if ev == "read":
            ev = json.loads(ResourceGet(rid))["current_version"]
            assert ev == 2, f"current_version on legacy chain: {ev}"
        out = json.loads(ResourceUpdate(rid, expected_version=ev, content_body=f"next-{ev}"))
        assert "error" not in out, f"legacy-seq update failed ({ev}): {out}"
        assert out["version_id"].endswith("/v/2" if ev == 1 else "/v/3"), out
        if ev == 1:
            assert _query_read(
                f"MATCH (a {{id: $a}})-[:`{IANA_PRED_VER}`]->(b {{id: $b}}) RETURN b.id AS b",
                {"a": out["version_id"], "b": v1}), "v/2 must point to legacy v/1"


@test("Version nodes carry only ia_schema-allowed properties, all 4 types")
def _():
    from neptune_memory.ia_schema import allowed_properties, EDGE_SCHEMA
    from neptune_memory.vocab import (
        MEMORY_PROC_VER, MEMORY_RESOURCE_VER, MEMORY_CONSTRAINT_VER,
        MEMORY_DECISION_VER, MEMORY_PROCEDURE, MEMORY_RESOURCE,
        MEMORY_CONSTRAINT, IANA_LATEST_VER, IANA_PRED_VER, IANA_VER_HISTORY)
    pid = "procedure/PR-sig0ia01"
    json.loads(CreateEntity(json.dumps(
        {"@type": "memory:Procedure", "@id": pid, "title": "ia proc"})))
    p = json.loads(ProcedureUpdate(pid, expected_version=cv(pid), body="b1"))["version_id"]
    rid = json.loads(ResourceCreate(source="https://example.com/ia-pin"))["id"]
    r = json.loads(ResourceUpdate(rid, expected_version=cv(rid), content_body="c1"))["version_id"]
    dr = json.loads(DecisionRecord(question="ia?", answer="a",
                                   human_statement="human approved for test"))
    d = json.loads(DecisionUpdate(decision_id=dr["id"], expected_version=cv(dr["id"]), answer="a2"))["version_id"]
    cid = json.loads(ConstraintAdd(text="ia c", source_decision=dr["id"]))["id"]
    c = json.loads(ConstraintUpdate(constraint_id=cid, expected_version=cv(cid), text="ia c2"))["version_id"]
    # Decision/Constraint: check both the v0 snapshot (v/1) and the update (v/2)
    vids = [(p, MEMORY_PROC_VER), (r, MEMORY_RESOURCE_VER),
            (d, MEMORY_DECISION_VER), (d.rsplit("/", 1)[0] + "/1", MEMORY_DECISION_VER),
            (c, MEMORY_CONSTRAINT_VER), (c.rsplit("/", 1)[0] + "/1", MEMORY_CONSTRAINT_VER)]
    for vid, label in vids:
        keys = _query_read("MATCH (v {id: $v}) RETURN keys(v) AS k", {"v": vid})[0]["k"]
        extra = set(keys) - set(allowed_properties(label)) - {"id", "~id"}
        assert not extra, f"{label} {vid}: properties outside ia_schema: {extra}"
    concepts = {MEMORY_PROCEDURE, MEMORY_RESOURCE, MEMORY_CONSTRAINT, MEMORY_DECISION}
    versions = {MEMORY_PROC_VER, MEMORY_RESOURCE_VER, MEMORY_CONSTRAINT_VER, MEMORY_DECISION_VER}
    assert concepts <= EDGE_SCHEMA[IANA_LATEST_VER][0] and versions <= EDGE_SCHEMA[IANA_LATEST_VER][1]
    assert versions <= EDGE_SCHEMA[IANA_PRED_VER][0] and versions <= EDGE_SCHEMA[IANA_PRED_VER][1]
    assert versions <= EDGE_SCHEMA[IANA_VER_HISTORY][0] and concepts <= EDGE_SCHEMA[IANA_VER_HISTORY][1]


@test("graph_snapshot skips embedding all four version types")
def _():
    import importlib.util, pathlib
    path = pathlib.Path(__file__).resolve().parent.parent / "bin" / "migrations" / "graph_snapshot.py"
    spec = importlib.util.spec_from_file_location("graph_snapshot_t", path)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    assert {"ProcedureVersion", "ResourceVersion", "ConstraintVersion",
            "DecisionVersion"} <= mod._SKIP_EMBED_TYPES, mod._SKIP_EMBED_TYPES


@test("DecisionUpdate caps question/answer at 50_000 like DecisionRecord")
def _():
    dr = json.loads(DecisionRecord(question="cap?", answer="a",
                                   human_statement="human approved for test"))
    out = json.loads(DecisionUpdate(decision_id=dr["id"], expected_version=cv(dr["id"]), answer="x" * 50_001))
    assert "error" in out, f"over-limit answer must be rejected: {out}"


@test("ProcedureUpdate(format=..., title=...) without body updates the version format")
def _():
    from neptune_memory.vocab import DCTERMS_FORMAT
    pid = "procedure/PR-sig0fmt01"
    json.loads(CreateEntity(json.dumps(
        {"@type": "memory:Procedure", "@id": pid, "title": "fmt"})))
    vid = json.loads(ProcedureUpdate(pid, expected_version=cv(pid), body="b"))["version_id"]
    out = json.loads(ProcedureUpdate(pid, expected_version=cv(pid), title="fmt2", format="text/x-python"))
    assert "error" not in out and out.get("id"), out
    fmt = _query_read(f"MATCH (v {{id: $v}}) RETURN v.`{DCTERMS_FORMAT}` AS f", {"v": vid})
    assert fmt[0]["f"] == "text/x-python", fmt
    err = json.loads(ProcedureUpdate(pid, expected_version=cv(pid), format="text/plain"))
    assert "error" in err, f"format alone must be rejected: {err}"


@test("Embed failure classification: expired creds -> hint; AccessDenied -> plain (round-3)")
def _():
    from neptune_memory.server import _embed_failure_fields
    f = _embed_failure_fields(RuntimeError(
        "Credential retry failed: ExpiredTokenException\nRun:\n  get_aws_creds(...)"))
    assert f == {"warning": "embedding_failed: credentials",
                 "credential_hint": "get_aws_creds(...)"}, f
    f = _embed_failure_fields(RuntimeError(
        "Credential retry failed: AccessDeniedException: not authorized\nRun:\n  x"))
    assert f == {"warning": "embedding_failed"}, f
    assert _embed_failure_fields(RuntimeError("boom")) == {"warning": "embedding_failed"}


@test("S3Vectors put_vectors follows the credential refresh+retry path")
def _():
    import neptune_memory.graph as g
    calls = {"put": 0, "refresh": 0}

    class _S3V:
        def __init__(self, fail_times): self.fail = fail_times
        def put_vectors(self, **kw):
            calls["put"] += 1
            if calls["put"] <= self.fail:
                raise RuntimeError("ExpiredTokenException: token expired")

    saved = (g._get_s3v, g._refresh_credentials_for_retry, g._s3v_bucket_name,
             g._embed, g._query_write)
    try:
        g._s3v_bucket_name = lambda: "bucket"
        g._embed = lambda text: [0.0] * 1024
        g._query_write = lambda *a, **k: []
        g._refresh_credentials_for_retry = lambda: calls.__setitem__("refresh", calls["refresh"] + 1)
        s3v = _S3V(1); g._get_s3v = lambda: s3v
        g._embed_resource("resource/R-x", "t", "s3://b/k", "s")
        assert calls == {"put": 2, "refresh": 1}, calls
        calls.update(put=0, refresh=0)
        s3v = _S3V(2); g._get_s3v = lambda: s3v
        try:
            g._embed_resource("resource/R-x", "t", "s3://b/k", "s")
            assert False, "second failure must raise"
        except RuntimeError as e:
            assert str(e).startswith("Credential retry failed"), e
        # _s3v_put (tiering path) shares the same helper (AutoSDE fc54478f).
        calls.update(put=0, refresh=0)
        s3v = _S3V(1); g._get_s3v = lambda: s3v
        g._s3v_put("resource/R-y", "t", {"field": "content"})
        assert calls == {"put": 2, "refresh": 1}, calls
    finally:
        (g._get_s3v, g._refresh_credentials_for_retry, g._s3v_bucket_name,
         g._embed, g._query_write) = saved


@test("Constraint first content update is atomic and stale expected_version is rejected")
def _():
    dr = json.loads(DecisionRecord(question="snap?", answer="a",
                                   human_statement="human approved for test"))
    cid = json.loads(ConstraintAdd(text="orig", source_decision=dr["id"]))["id"]
    json.loads(ConstraintUpdate(constraint_id=cid, expected_version=cv(cid), status="deprecated"))
    bad = json.loads(ConstraintUpdate(constraint_id=cid, expected_version=cv(cid), text="new"))
    assert "error" in bad, bad
    assert not _query_read("MATCH (v) WHERE v.id STARTS WITH $p RETURN v.id AS v",
                           {"p": _resolve_id(cid) + "/v/"}), "partial snapshot written"
    json.loads(ConstraintUpdate(constraint_id=cid, expected_version=cv(cid), status="active"))
    ok = json.loads(ConstraintUpdate(constraint_id=cid, expected_version=cv(cid), text="new"))
    assert ok["version_id"].endswith("/v/2"), ok
    stale = json.loads(ConstraintUpdate(constraint_id=cid, text="newer", expected_version=1))
    assert "version_conflict" in stale.get("error", ""), stale


# ══════════════════════════════════════════════════════════════════════
#  mandatory expected_version — real concurrency + callers
# ══════════════════════════════════════════════════════════════════════

def _n_iact(tool):
    from neptune_memory.vocab import MEMORY_INTERACTION, DCTERMS_DESC as _D
    return _query_read(
        f"MATCH (i:`{MEMORY_INTERACTION}`) WHERE i.`{_D}` = $t RETURN count(i) AS n",
        {"t": tool})[0]["n"]


def _race(n, fn):
    """Start n threads on a barrier so their calls overlap in Neptune; return
    the parsed results. Exceptions are captured as {"error": repr}."""
    import threading
    bar = threading.Barrier(n)
    out = [None] * n
    def run(i):
        bar.wait()
        try:
            out[i] = json.loads(fn(i))
        except Exception as e:  # noqa: BLE001 — recorded, asserted below
            out[i] = {"error": repr(e)}
    ts = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in ts: t.start()
    for t in ts: t.join(120)
    return out


def _assert_one_winner(results, start, eid, kind):
    ok = [r for r in results if "error" not in r]
    bad = [r for r in results if "error" in r]
    assert len(ok) == 1, f"{kind}: exactly one writer must win, got {len(ok)}: {results}"
    assert ok[0]["current_version"] == start + 1, (kind, ok[0])
    for r in bad:
        assert "version_conflict" in r["error"] or "conflict" in r["error"].lower(), \
            f"{kind}: loser must get a conflict, got {r}"
    assert cv(eid) == start + 1, f"{kind}: chain advanced by more than one: {cv(eid)}"
    n_versions = _query_read(
        f"MATCH (v)-[:`{IANA_VER_HISTORY}`]->(p {{id: $id}}) RETURN count(v) AS n",
        {"id": _resolve_id(eid)})[0]["n"]
    assert n_versions == start + 1, f"{kind}: version nodes {n_versions} != {start + 1}"


def _s3_body(uri):
    b, k = uri[5:].split("/", 1)
    return _s3.get_object(Bucket=b, Key=k)["Body"].read().decode()


def _assert_s3_bytes_are_winners(rid, res, start):
    """Rev-9 must-fix 1: losers upload before their CAS fails. Their bytes must
    not land under the winner's key — every version's S3 object must hold the
    content that version's writer sent, and no two versions may share a key."""
    win = next(i for i, r in enumerate(res) if "error" not in r)
    rows = _query_read(
        f"MATCH (v)-[:`{IANA_VER_HISTORY}`]->(p {{id: $id}}) "
        f"RETURN v.`{MEMORY_SEQ}` AS seq, v.`{DCTERMS_SOURCE}` AS src",
        {"id": _resolve_id(rid)})
    by_seq = {r["seq"]: r["src"] for r in rows}
    assert len(set(by_seq.values())) == len(by_seq), f"versions share an S3 key: {by_seq}"
    latest = by_seq[start + 1]
    assert _s3_body(latest) == f"w{win}", (
        f"winner w{win}'s S3 bytes were overwritten: {_s3_body(latest)!r} at {latest}")
    concept_src = _query_read(f"MATCH (p {{id: $id}}) RETURN p.`{DCTERMS_SOURCE}` AS s",
                              {"id": _resolve_id(rid)})[0]["s"]
    assert concept_src == latest, (concept_src, latest)


@test("Concurrent ResourceUpdate, same expected_version: exactly one wins")
def _():
    rid = json.loads(ResourceCreate(source="https://example.com/race-res"))["id"]
    assert "error" not in json.loads(ResourceUpdate(rid, expected_version=0, content_body="v1"))
    n_before = _n_iact("ResourceUpdate")
    res = _race(6, lambda i: ResourceUpdate(rid, expected_version=1, content_body=f"w{i}"))
    assert _n_iact("ResourceUpdate") == n_before + 1, (
        f"Atomic Interaction: 6 racing ResourceUpdate calls must leave exactly the winner's "
        f"Interaction, got {_n_iact('ResourceUpdate') - n_before}")
    _assert_one_winner(res, 1, rid, "ResourceUpdate")
    _assert_s3_bytes_are_winners(rid, res, start=1)


@test("Concurrent ResourceUpdate on S3-backed resource (promotion): winner's bytes survive")
def _():
    rid = json.loads(ResourceCreate(content_body="orig", format="text/plain",
                                    title="race-promo"))["id"]
    ev = cv(rid)
    assert ev == 0, ev
    n_before = _n_iact("ResourceUpdate")
    res = _race(6, lambda i: ResourceUpdate(rid, expected_version=ev, content_body=f"w{i}"))
    ok = [r for r in res if "error" not in r]
    assert len(ok) == 1, f"exactly one writer must win the promotion, got {len(ok)}: {res}"
    assert ok[0]["current_version"] == 2, ok[0]
    for r in res:
        if "error" in r:
            assert "version_conflict" in r["error"], r
    _assert_s3_bytes_are_winners(rid, res, start=1)
    # AutoSDE r16p2: promotion is ONE transaction — v/1 (the original) and v/2
    # exist exactly once, and a losing promotion committed nothing (no extra
    # version, no extra Interaction).
    rows = _query_read(
        f"MATCH (v)-[:`{IANA_VER_HISTORY}`]->(p {{id: $id}}) "
        f"RETURN v.`{MEMORY_SEQ}` AS seq, v.`{DCTERMS_SOURCE}` AS src",
        {"id": _resolve_id(rid)})
    assert sorted(r["seq"] for r in rows) == [1, 2], rows
    v1 = next(r["src"] for r in rows if r["seq"] == 1)
    assert _s3_body(v1) == "orig", "v/1 must be the original content"
    assert _n_iact("ResourceUpdate") == n_before + 1, (
        f"losing promotions left {_n_iact('ResourceUpdate') - n_before - 1} Interaction(s)")


@test("Concurrent ProcedureUpdate, same expected_version: exactly one wins")
def _():
    pid = "procedure/PR-race0001"
    json.loads(CreateEntity(json.dumps(
        {"@type": "memory:Procedure", "@id": pid, "title": "race"})))
    assert "error" not in json.loads(ProcedureUpdate(pid, expected_version=0, body="v1"))
    n_before = _n_iact("ProcedureUpdate")
    res = _race(6, lambda i: ProcedureUpdate(pid, expected_version=1, body=f"w{i}"))
    assert _n_iact("ProcedureUpdate") == n_before + 1, (
        f"Atomic Interaction: 6 racing ProcedureUpdate calls must leave exactly the winner's "
        f"Interaction, got {_n_iact('ProcedureUpdate') - n_before}")
    _assert_one_winner(res, 1, pid, "ProcedureUpdate")


@test("Concurrent ConstraintUpdate first content update: exactly one wins, v/1+v/2 once")
def _():
    dr = json.loads(DecisionRecord(question="race?", answer="a",
                                   human_statement="human approved for test"))
    cid = json.loads(ConstraintAdd(text="orig", source_decision=dr["id"]))["id"]
    n_before = _n_iact("ConstraintUpdate")
    res = _race(6, lambda i: ConstraintUpdate(constraint_id=cid, expected_version=0, text=f"w{i}"))
    assert _n_iact("ConstraintUpdate") == n_before + 1, (
        f"Atomic Interaction: 6 racing ConstraintUpdate calls must leave exactly the winner's "
        f"Interaction, got {_n_iact('ConstraintUpdate') - n_before}")
    ok = [r for r in res if "error" not in r]
    assert len(ok) == 1, f"exactly one writer must win, got {len(ok)}: {res}"
    assert ok[0]["current_version"] == 2, ok[0]  # snapshot v/1 + update v/2
    assert cv(cid) == 2, cv(cid)
    n = _query_read(f"MATCH (v)-[:`{IANA_VER_HISTORY}`]->(p {{id: $id}}) RETURN count(v) AS n",
                    {"id": _resolve_id(cid)})[0]["n"]
    assert n == 2, f"expected exactly v/1 and v/2, got {n} version nodes"


@test("publish-starter-kit _update_procedure: reads, CAS-updates, raises on error (real script code)")
def _():
    import importlib.machinery, importlib.util
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "bin", "publish-starter-kit")
    ldr = importlib.machinery.SourceFileLoader("_psk", path)
    spec = importlib.util.spec_from_loader("_psk", ldr)
    psk = importlib.util.module_from_spec(spec); ldr.exec_module(psk)
    pid = "procedure/PR-psk00001"
    json.loads(CreateEntity(json.dumps(
        {"@type": "memory:Procedure", "@id": pid, "title": "psk"})))
    assert psk._update_procedure(pid, body="one")["current_version"] == 1
    assert psk._update_procedure(pid, body="two")["current_version"] == 2
    json.loads(ProcedureUpdate(pid, expected_version=2, status="deprecated"))
    try:
        psk._update_procedure(pid, body="three")
        assert False, "an error response must raise, not be ignored"
    except RuntimeError as e:
        assert "deprecated" in str(e), e
    assert cv(pid) == 2
    # Version skew: an older installed server whose ProcedureGet lacks
    # current_version must fail loudly, not KeyError or guess a version.
    real_get = psk.ProcedureGet
    def old_get(**kw):
        d = json.loads(real_get(**kw)); d.pop("current_version", None); return json.dumps(d)
    psk.ProcedureGet = old_get
    try:
        psk._update_procedure(pid, body="skew")
        assert False, "missing current_version must raise"
    except RuntimeError as e:
        assert "predates mandatory expected_version" in str(e), e
    finally:
        psk.ProcedureGet = real_get

# ══════════════════════════════════════════════════════════════════════
#  Rev-9 review item 6: current_version on create and error responses
# ══════════════════════════════════════════════════════════════════════

@test("Create tools return current_version equal to the read tools' value")
def _():
    dr = json.loads(DecisionRecord(question="cv?", answer="y",
                                   human_statement="human approved for test"))
    made = {
        "DecisionRecord": dr,
        "ConstraintAdd": json.loads(ConstraintAdd(text="cv c", source_decision=dr["id"])),
        "ProcedureCreate": json.loads(ProcedureCreate("cv proc", "echo cv")),
        "ResourceCreate": json.loads(ResourceCreate(source="https://example.com/cv-create")),
        "ResourceCreate(content)": json.loads(ResourceCreate(content_body="x", format="text/plain",
                                                             title="cv-content")),
    }
    for tool, r in made.items():
        assert "current_version" in r, f"{tool} response lacks current_version: {r}"
        assert r["current_version"] == cv(r["id"]), (tool, r["current_version"], cv(r["id"]))
    # The returned value must be usable as-is for the first update.
    rid = made["ResourceCreate"]["id"]
    up = json.loads(ResourceUpdate(rid, expected_version=made["ResourceCreate"]["current_version"],
                                   content_body="first"))
    assert "error" not in up, up
    cid = made["ConstraintAdd"]["id"]
    up = json.loads(ConstraintUpdate(constraint_id=cid,
                                     expected_version=made["ConstraintAdd"]["current_version"],
                                     text="first"))
    assert "error" not in up, up


@test("A failed current_version read after a create does not report the committed create as an error")
def _():
    import neptune_memory.server as _srv
    real = _srv._annotate_current_version
    def boom(rows):
        raise _srv.GraphError("simulated transient read failure")
    _srv._annotate_current_version = boom
    try:
        r = json.loads(ProcedureCreate("cv-fail proc", "echo ok"))
    finally:
        _srv._annotate_current_version = real
    assert "error" not in r, f"committed create reported as failed: {r}"
    assert "current_version" not in r, r
    assert cv(r["id"]) == 1, "the create must have committed"


@test("version_conflict responses carry the entity's current_version (all four tools)")
def _():
    dr = json.loads(DecisionRecord(question="cf?", answer="y",
                                   human_statement="human approved for test"))
    cid = json.loads(ConstraintAdd(text="cf c", source_decision=dr["id"]))["id"]
    rid = json.loads(ResourceCreate(source="https://example.com/cf"))["id"]
    pid = json.loads(ProcedureCreate("cf proc", "echo 1"))["id"]
    ResourceUpdate(rid, expected_version=0, content_body="a")
    calls = {
        "ResourceUpdate": (rid, lambda ev: ResourceUpdate(rid, expected_version=ev, content_body="z")),
        "ProcedureUpdate": (pid, lambda ev: ProcedureUpdate(pid, expected_version=ev, body="z")),
        "ConstraintUpdate": (cid, lambda ev: ConstraintUpdate(constraint_id=cid, expected_version=ev, text="z")),
        "DecisionUpdate": (dr["id"], lambda ev: DecisionUpdate(decision_id=dr["id"], expected_version=ev,
                                                               answer="z")),
    }
    for tool, (eid, call) in calls.items():
        r = json.loads(call(cv(eid) + 7))
        assert r.get("error", "").startswith("version_conflict: "), (tool, r)
        assert r.get("current_version") == cv(eid), f"{tool}: conflict lacks current_version: {r}"


@test("Missing expected_version error names the matching read tool")
def _():
    rid = json.loads(ResourceCreate(source="https://example.com/ev-msg"))["id"]
    r = json.loads(ResourceUpdate(rid, expected_version=None, content_body="x"))
    assert "ResourceGet" in r["error"] and "ResourceUpdate" in r["error"], r
    dr = json.loads(DecisionRecord(question="m?", answer="y",
                                   human_statement="human approved for test"))
    r = json.loads(DecisionUpdate(decision_id=dr["id"], expected_version=None, answer="x"))
    assert "no DecisionGet" in r["error"] and "IBISGetIssue" in r["error"], r


@test("Rejected *Update calls mint no Interaction node (AutoSDE r13p2/r14p1)")
def _():
    from neptune_memory.vocab import MEMORY_INTERACTION, DCTERMS_DESC as _D
    def n_inter(tool):
        return _query_read(
            f"MATCH (i:`{MEMORY_INTERACTION}`) WHERE i.`{_D}` = $t RETURN count(i) AS n",
            {"t": tool})[0]["n"]
    dr = json.loads(DecisionRecord(question="orph?", answer="y",
                                   human_statement="human approved for test"))
    cid = json.loads(ConstraintAdd(text="orph c", source_decision=dr["id"]))["id"]
    pid = json.loads(ProcedureCreate("orph proc", "echo 1"))["id"]
    rid = json.loads(ResourceCreate(source="https://example.com/orph"))["id"]
    rejected = {
        "ConstraintUpdate": [
            lambda: ConstraintUpdate(constraint_id=cid, expected_version=cv(cid) + 5, text="z"),
            lambda: ConstraintUpdate(constraint_id=cid, expected_version=cv(cid) + 5, status="deprecated"),
            lambda: ConstraintUpdate(constraint_id=cid, expected_version=None, text="z"),
            lambda: ConstraintUpdate(constraint_id=cid, expected_version=cv(cid), status="bogus"),
        ],
        "DecisionUpdate": [
            lambda: DecisionUpdate(decision_id=dr["id"], expected_version=cv(dr["id"]) + 5, answer="z"),
            lambda: DecisionUpdate(decision_id=dr["id"], expected_version=cv(dr["id"]) + 5, outcome="z"),
            lambda: DecisionUpdate(decision_id=dr["id"], expected_version=None, answer="z"),
        ],
        "ProcedureUpdate": [
            lambda: ProcedureUpdate(pid, expected_version=cv(pid) + 5, body="z"),
            lambda: ProcedureUpdate(pid, expected_version=cv(pid) + 5, title="z"),
            lambda: ProcedureUpdate(pid, expected_version=None, body="z"),
        ],
        "ResourceUpdate": [
            lambda: ResourceUpdate(rid, expected_version=cv(rid) + 5, content_body="z"),
            lambda: ResourceUpdate(rid, expected_version=None, content_body="z"),
        ],
    }
    for tool, calls in rejected.items():
        before = n_inter(tool)
        for c in calls:
            r = json.loads(c())
            assert "error" in r, (tool, r)
        assert n_inter(tool) == before, f"{tool}: rejected calls minted {n_inter(tool) - before} orphan Interaction(s)"
    # A successful call still mints exactly one (provenance not lost).
    before = n_inter("ConstraintUpdate")
    assert "error" not in json.loads(ConstraintUpdate(constraint_id=cid, expected_version=cv(cid), text="ok"))
    assert n_inter("ConstraintUpdate") == before + 1


print(f"\n─── Results: {_counts['pass']} passed, {_counts['fail']} failed ───")
