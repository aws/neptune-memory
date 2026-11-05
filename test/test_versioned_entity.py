#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the shared VersionedEntity engine (neptune_memory.versioned_entity).

Spec: features/versioned-entity-engine.md §Test Plan (VE-S01..VE-X02).
Decision: atomic provenance, mandatory expected_version.

Tests call engine functions directly (_read_versioned_state, _version_swap,
_metadata_update), not the typed MCP tools (ProcedureUpdate, ResourceUpdate).

Categories:
  VE-S01..S05  Safety invariants (INV-1..5)
  VE-C01..C08  CAS version swap
  VE-M01..M05  Metadata CAS
  VE-P01..P03  Provenance atomicity
  VE-I01..I04  Chain integrity
  VE-E01..E02  Mandatory expected_version enforcement

Requires a local Neptune Analytics container (enforced by harness).
"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

from neptune_memory.versioned_entity import (
    _read_versioned_state,
    _version_swap,
    _metadata_update,
    _append_embedding,
    VersionConflict,
    VersionedEntityError,
    VersionInfo,
    VersionSwapRequest,
    MetadataUpdateRequest,
)
from neptune_memory.graph import (
    CypherBatch,
    _iri,
    _id,
    _now,
    _next_interaction, _new_interaction_id,
    _query_read,
)
from neptune_memory.vocab import (
    DCTERMS_CREATED,
    DCTERMS_FORMAT,
    DCTERMS_MODIFIED,
    DCTERMS_SOURCE,
    DCTERMS_SUBJECT,
    DCTERMS_TITLE,
    IANA_LATEST_VER,
    IANA_PRED_VER,
    IANA_VER_HISTORY,
    MEMORY_BODY,
    MEMORY_EPISODE,
    MEMORY_PROCEDURE,
    MEMORY_PROC_VER,
    MEMORY_RESOURCE,
    MEMORY_RESOURCE_VER,
    MEMORY_SEQ,
    MEMORY_STATUS,
    MEMORY_VALID_FROM,
    MEMORY_VALID_UNTIL,
    PROV_GENERATED_BY,
    PROV_INFLUENCED_BY,
    PROV_DERIVED_FROM,
    SKOS_CONCEPT,
    SKOS_PREF_LABEL,
    STATUS_ACTIVE,
    STATUS_DEPRECATED,
)


# ── Fixture helpers ────────────────────────────────────────────────────

def _create_procedure(title="Test Proc", body="body v1"):
    """Create a Procedure concept node with active status and v/1 (eager mode)."""
    eid = _iri("procedure", _id("PR-"))
    vid = f"{eid}/v/1"
    ts = _now()
    _raw_query(
        f"CREATE (p:`{MEMORY_PROCEDURE}` {{id: $eid, `{DCTERMS_TITLE}`: $title, "
        f"  `{DCTERMS_CREATED}`: datetime($ts), `{DCTERMS_MODIFIED}`: datetime($ts)}}) "
        f"WITH p "
        f"MERGE (s:`{SKOS_CONCEPT}` {{id: $status}}) "
        f"  ON CREATE SET s.`{SKOS_PREF_LABEL}` = 'active' "
        f"CREATE (p)-[:`{MEMORY_STATUS}`]->(s) "
        f"WITH p "
        f"CREATE (v:`{MEMORY_PROC_VER}` {{id: $vid, "
        f"  `{MEMORY_BODY}`: $body, `{MEMORY_SEQ}`: 1, "
        f"  `{MEMORY_VALID_FROM}`: datetime($ts), "
        f"  `{DCTERMS_CREATED}`: datetime($ts)}}) "
        f"CREATE (p)-[:`{IANA_LATEST_VER}`]->(v) "
        f"CREATE (v)-[:`{IANA_VER_HISTORY}`]->(p) ",
        {"eid": eid, "title": title, "body": body, "vid": vid,
         "status": STATUS_ACTIVE, "ts": ts},
    )
    return eid, vid


def _create_resource_unversioned(title="Test Resource"):
    """Create a Resource concept node with active status but NO version (lazy mode, v0)."""
    eid = _iri("resource", _id("R-"))
    ts = _now()
    _raw_query(
        f"CREATE (r:`{MEMORY_RESOURCE}` {{id: $eid, `{DCTERMS_TITLE}`: $title, "
        f"  `{DCTERMS_CREATED}`: datetime($ts), `{DCTERMS_MODIFIED}`: datetime($ts)}}) "
        f"WITH r "
        f"MERGE (s:`{SKOS_CONCEPT}` {{id: $status}}) "
        f"  ON CREATE SET s.`{SKOS_PREF_LABEL}` = 'active' "
        f"CREATE (r)-[:`{MEMORY_STATUS}`]->(s) ",
        {"eid": eid, "title": title, "status": STATUS_ACTIVE, "ts": ts},
    )
    return eid


def _create_resource_versioned(title="Test Resource", source="s3://bucket/v1"):
    """Create a Resource with active status and v/1 (already promoted)."""
    eid = _iri("resource", _id("R-"))
    vid = f"{eid}/v/1"
    ts = _now()
    _raw_query(
        f"CREATE (r:`{MEMORY_RESOURCE}` {{id: $eid, `{DCTERMS_TITLE}`: $title, "
        f"  `{DCTERMS_CREATED}`: datetime($ts), `{DCTERMS_MODIFIED}`: datetime($ts)}}) "
        f"WITH r "
        f"MERGE (s:`{SKOS_CONCEPT}` {{id: $status}}) "
        f"  ON CREATE SET s.`{SKOS_PREF_LABEL}` = 'active' "
        f"CREATE (r)-[:`{MEMORY_STATUS}`]->(s) "
        f"WITH r "
        f"CREATE (v:`{MEMORY_RESOURCE_VER}` {{id: $vid, "
        f"  `{DCTERMS_SOURCE}`: $src, `{MEMORY_SEQ}`: 1, "
        f"  `{MEMORY_VALID_FROM}`: datetime($ts), "
        f"  `{DCTERMS_CREATED}`: datetime($ts)}}) "
        f"CREATE (r)-[:`{IANA_LATEST_VER}`]->(v) "
        f"CREATE (v)-[:`{IANA_VER_HISTORY}`]->(r) ",
        {"eid": eid, "title": title, "vid": vid,
         "status": STATUS_ACTIVE, "src": source, "ts": ts},
    )
    return eid, vid


def _deprecate(eid):
    """Switch entity status from active to deprecated."""
    _raw_query(
        f"MATCH (p {{id: $eid}})-[old:`{MEMORY_STATUS}`]->() "
        f"DELETE old "
        f"WITH DISTINCT p "
        f"MERGE (s:`{SKOS_CONCEPT}` {{id: $status}}) "
        f"  ON CREATE SET s.`{SKOS_PREF_LABEL}` = 'deprecated' "
        f"CREATE (p)-[:`{MEMORY_STATUS}`]->(s) ",
        {"eid": eid, "status": STATUS_DEPRECATED},
    )


def _iact_exists(iid):
    """Atomic Interaction: does this call's Interaction node exist?"""
    return bool(_query_read("MATCH (i {id: $i}) RETURN i.id AS id", {"i": iid}))


def _make_swap_request(eid, vid, expected_version, new_seq,
                       version_label=MEMORY_PROC_VER,
                       properties=None, interaction_id=None,
                       concept_properties=None, source_episode=None,
                       embedding=None):
    """Build a VersionSwapRequest with sensible defaults."""
    if interaction_id is None:
        interaction_id = _new_interaction_id()
    new_vid = f"{eid}/v/{new_seq}"
    if properties is None:
        properties = {
            MEMORY_BODY: f"body v{new_seq}",
            MEMORY_SEQ: new_seq,
            MEMORY_VALID_FROM: _now(),
            DCTERMS_CREATED: _now(),
        }
    return VersionSwapRequest(
        entity_id=eid,
        expected_version=expected_version,
        version_node_id=vid,
        new_version_id=new_vid,
        new_seq=new_seq,
        version_label=version_label,
        properties=properties,
        concept_properties=concept_properties,
        interaction_id=interaction_id,
        source_episode=source_episode,
        embedding=embedding,
    )


def _create_concept(label: str) -> str:
    """Create a SKOS concept node and return its IRI."""
    cid = _iri("concept", _id("CT-"))
    from neptune_memory.graph import _query_write
    _query_write(
        f"CREATE (c:`{SKOS_CONCEPT}` {{id: $cid, `{SKOS_PREF_LABEL}`: $lbl}})",
        {"cid": cid, "lbl": label})
    return cid


def _create_episode():
    """Create a minimal Episode node, return its IRI."""
    ep_id = _iri("episode", _id("E-"))
    ts = _now()
    _raw_query(
        f"CREATE (:`{MEMORY_EPISODE}` "
        f"  {{id: $eid, `{DCTERMS_CREATED}`: datetime($ts)}})",
        {"eid": ep_id, "ts": ts},
    )
    return ep_id


def _count_latest_version_edges(eid):
    """Count iana:latest-version edges from entity."""
    rows = _query_read(
        f"MATCH (p {{id: $eid}})-[r:`{IANA_LATEST_VER}`]->() RETURN count(r) AS cnt",
        {"eid": eid},
    )
    return rows[0]["cnt"] if rows else 0


# ══════════════════════════════════════════════════════════════════════
#  SAFETY INVARIANTS (VE-S01..VE-S05)
# ══════════════════════════════════════════════════════════════════════

print("\n─── VE-S: Safety invariants ───")


@test("VE-S01: Version never decreases — swap v1→v2 then read")
def _():
    eid, vid = _create_procedure()
    info = _read_versioned_state(eid)
    assert info.version == 1, f"Expected version 1, got {info.version}"
    # Swap v1→v2
    req = _make_swap_request(eid, vid, 1, 2)
    result = _version_swap(req)
    assert result.new_seq == 2
    info2 = _read_versioned_state(eid)
    assert info2.version == 2, f"Expected version 2, got {info2.version}"
    assert info2.version >= info.version, "Version decreased!"


@test("VE-S02: Single latest-version edge after swap")
def _():
    eid, vid = _create_procedure()
    assert _count_latest_version_edges(eid) == 1
    req = _make_swap_request(eid, vid, 1, 2)
    _version_swap(req)
    cnt = _count_latest_version_edges(eid)
    assert cnt == 1, f"Expected 1 latest-version edge, got {cnt}"


@test("VE-S03: DeprecatedStable — swap rejected on deprecated entity")
def _():
    eid, vid = _create_procedure()
    _deprecate(eid)
    req = _make_swap_request(eid, vid, 1, 2)
    try:
        _version_swap(req)
        assert False, "Expected VersionedEntityError or VersionConflict"
    except (VersionedEntityError, VersionConflict):
        pass  # expected


@test("VE-S04: PromotionPermanent — once versioned, stays versioned after metadata update")
def _():
    eid = _create_resource_unversioned()
    info0 = _read_versioned_state(eid)
    assert info0.version == 0, "Should start unversioned"
    # Promote to v/1
    iid = _new_interaction_id()
    new_vid = f"{eid}/v/1"
    req = VersionSwapRequest(
        entity_id=eid,
        expected_version=0,
        version_node_id=None,
        new_version_id=new_vid,
        new_seq=1,
        version_label=MEMORY_RESOURCE_VER,
        properties={DCTERMS_SOURCE: "s3://bucket/v1", MEMORY_SEQ: 1,
                    MEMORY_VALID_FROM: _now(), DCTERMS_CREATED: _now()},
        interaction_id=iid,
    )
    _version_swap(req)
    info1 = _read_versioned_state(eid)
    assert info1.version == 1, f"Expected version 1, got {info1.version}"
    # Metadata update should NOT remove version
    meta_req = MetadataUpdateRequest(
        interaction_id=_new_interaction_id(),
        entity_id=eid,
        expected_version=1,
        version_node_id=new_vid,
        concept_properties={DCTERMS_TITLE: "Updated Title"},
    )
    _metadata_update(meta_req)
    info2 = _read_versioned_state(eid)
    # Exactly v/1: a metadata update must neither demote nor create a version
    # (`>= 1` would also pass a spurious v/2).
    assert info2.version == 1, f"Version should remain 1 after metadata update, got {info2.version}"


@test("VE-S05: EagerAlwaysVersioned — Procedure reads with version ≥ 1")
def _():
    eid, _vid = _create_procedure()
    info = _read_versioned_state(eid)
    assert info.creation_mode == "eager", f"Expected eager, got {info.creation_mode}"
    assert info.version >= 1, f"Eager entity should have version ≥ 1, got {info.version}"


# ══════════════════════════════════════════════════════════════════════
#  CAS VERSION SWAP (VE-C01..VE-C08)
# ══════════════════════════════════════════════════════════════════════

print("\n─── VE-C: CAS version swap ───")


@test("VE-C01: Swap with correct expected_version succeeds")
def _():
    eid, vid = _create_procedure()
    req = _make_swap_request(eid, vid, 1, 2)
    result = _version_swap(req)
    assert result.new_seq == 2
    assert result.entity_id == eid
    assert result.previous_version_id == vid


@test("VE-C02: Swap with wrong expected_version raises VersionConflict")
def _():
    eid, vid = _create_procedure()
    # Use a version_node_id that doesn't exist — the CAS guard matches on
    # the version node IRI, not the version number. A wrong number but
    # correct IRI would pass the CAS.
    fake_vid = f"{eid}/v/5"  # doesn't exist — CAS will fail
    req = _make_swap_request(eid, fake_vid, 5, 6)
    try:
        _version_swap(req)
        assert False, "Expected VersionConflict"
    except VersionConflict as e:
        assert e.expected == 5
        # actual should be 1 (re-read finds v/1)
        assert e.actual == 1, f"Expected actual=1, got {e.actual}"


@test("VE-C03: Concurrent swap simulation — second writer gets VersionConflict")
def _():
    eid, vid = _create_procedure()
    # Writer 1 succeeds
    req1 = _make_swap_request(eid, vid, 1, 2)
    result1 = _version_swap(req1)
    assert result1.new_seq == 2
    # Writer 2 with stale expected_version=1 should fail
    req2 = _make_swap_request(eid, vid, 1, 2)
    try:
        _version_swap(req2)
        assert False, "Expected VersionConflict from stale writer"
    except VersionConflict as e:
        assert e.expected == 1
        assert e.actual == 2
    # TLA WriteCASFail: a failed CAS changes nothing — in particular the
    # stale writer must NOT attach its provenance to the winner's
    # identically-named node {eid}/v/2 (owner UNCHANGED).
    rows = _query_read(
        f"MATCH (v {{id: $nvid}})-[:`{PROV_GENERATED_BY}`]->(i) RETURN i.id AS iid",
        {"nvid": req1.new_version_id})
    assert [r["iid"] for r in rows] == [req1.interaction_id], rows


@test("VE-C04: First-version swap (v0→v1) on lazy entity succeeds")
def _():
    eid = _create_resource_unversioned()
    iid = _new_interaction_id()
    new_vid = f"{eid}/v/1"
    req = VersionSwapRequest(
        entity_id=eid,
        expected_version=0,
        version_node_id=None,
        new_version_id=new_vid,
        new_seq=1,
        version_label=MEMORY_RESOURCE_VER,
        properties={DCTERMS_SOURCE: "s3://bucket/v1", MEMORY_SEQ: 1,
                    MEMORY_VALID_FROM: _now(), DCTERMS_CREATED: _now()},
        interaction_id=iid,
    )
    result = _version_swap(req)
    assert result.new_seq == 1
    assert result.creation_mode_used == "first_version"
    info = _read_versioned_state(eid)
    assert info.version == 1


@test("VE-C05: First-version race — second v0→v1 writer gets VersionConflict")
def _():
    eid = _create_resource_unversioned()
    iid1 = _new_interaction_id()
    new_vid = f"{eid}/v/1"
    req1 = VersionSwapRequest(
        entity_id=eid, expected_version=0, version_node_id=None,
        new_version_id=new_vid, new_seq=1,
        version_label=MEMORY_RESOURCE_VER,
        properties={DCTERMS_SOURCE: "s3://a", MEMORY_SEQ: 1,
                    MEMORY_VALID_FROM: _now(), DCTERMS_CREATED: _now()},
        interaction_id=iid1,
    )
    _version_swap(req1)
    # Second writer tries the same v0→v1
    iid2 = _new_interaction_id()
    req2 = VersionSwapRequest(
        entity_id=eid, expected_version=0, version_node_id=None,
        new_version_id=new_vid, new_seq=1,
        version_label=MEMORY_RESOURCE_VER,
        properties={DCTERMS_SOURCE: "s3://b", MEMORY_SEQ: 1,
                    MEMORY_VALID_FROM: _now(), DCTERMS_CREATED: _now()},
        interaction_id=iid2,
    )
    try:
        _version_swap(req2)
        # MERGE may succeed idempotently but the WHERE NOT guard should fail
        # Either VersionConflict or silent no-op (check actual version)
        info = _read_versioned_state(eid)
        assert info.version == 1, "Should remain at v/1"
    except VersionConflict as e:
        assert e.expected == 0

    # Bug 4 fix: verify first writer's content is preserved regardless of outcome
    info = _read_versioned_state(eid)
    assert info.version == 1, "Should be at v/1"
    # Atomic Interaction: the winner's Interaction exists, the loser's does not.
    assert _iact_exists(iid1), "winner's Interaction must exist"
    assert not _iact_exists(iid2), "losing writer must leave no Interaction"
    v1_rows = _query_read(
        f"MATCH (v {{id: $vid}}) RETURN v.`{DCTERMS_SOURCE}` AS src",
        {"vid": new_vid})
    assert v1_rows and v1_rows[0]["src"] == "s3://a", \
        f"First writer's content (s3://a) must be preserved, got: {v1_rows}"


@test("VE-C06: CAS failure leaves old version intact (deferred rollback)")
def _():
    eid, vid = _create_procedure()
    # Read the body of v/1 and current title
    rows = _query_read(
        f"MATCH (p {{id: $eid}})-[:`{IANA_LATEST_VER}`]->(v {{id: $vid}}) "
        f"RETURN v.`{MEMORY_BODY}` AS body, p.`{DCTERMS_TITLE}` AS title",
        {"eid": eid, "vid": vid},
    )
    orig_body = rows[0]["body"]
    orig_title = rows[0]["title"]
    # Attempt swap with wrong version_node_id AND a title that should NOT persist
    fake_vid = f"{eid}/v/999"
    req = _make_swap_request(eid, fake_vid, 999, 1000,
                             concept_properties={DCTERMS_TITLE: "SHOULD NOT PERSIST"})
    try:
        _version_swap(req)
    except (VersionConflict, VersionedEntityError):
        pass
    # Verify old version body unchanged
    rows2 = _query_read(
        f"MATCH (p {{id: $eid}})-[:`{IANA_LATEST_VER}`]->(v {{id: $vid}}) "
        f"RETURN v.`{MEMORY_BODY}` AS body, p.`{DCTERMS_TITLE}` AS title",
        {"eid": eid, "vid": vid},
    )
    assert rows2[0]["body"] == orig_body, "Old version body should be unchanged"
    assert rows2[0]["title"] == orig_title, \
        f"Title should be unchanged (got '{rows2[0]['title']}', expected '{orig_title}')"
    info = _read_versioned_state(eid)
    assert info.version == 1, "Version should still be 1"


@test("VE-C07: Swap on non-existent entity raises VersionedEntityError")
def _():
    fake_eid = _iri("procedure", "PR-nonexist")
    req = _make_swap_request(fake_eid, f"{fake_eid}/v/1", 1, 2)
    try:
        _version_swap(req)
        assert False, "Expected error on non-existent entity"
    except (VersionedEntityError, VersionConflict):
        pass  # expected


@test("VE-C08: Atomic multi-field swap — body + title in one transaction")
def _():
    eid, vid = _create_procedure(title="Original Title")
    req = _make_swap_request(
        eid, vid, 1, 2,
        concept_properties={DCTERMS_TITLE: "New Title"},
    )
    result = _version_swap(req)
    assert result.new_seq == 2
    # Verify title was updated atomically
    rows = _query_read(
        f"MATCH (p {{id: $eid}}) RETURN p.`{DCTERMS_TITLE}` AS title",
        {"eid": eid},
    )
    assert rows[0]["title"] == "New Title", f"Expected 'New Title', got {rows[0]['title']}"
    # Verify new version exists
    info = _read_versioned_state(eid)
    assert info.version == 2


@test("VE-C09: Writer-nonce guard — foreign pre-existing v/1 is never overwritten")
def _():
    # Fault injection for the first-version MERGE race when MVCC does NOT
    # raise: another writer's v/1 node already exists (with ITS
    # nonce) but our WHERE-NOT-latest-version guard still passed. Our MERGE
    # binds the foreign node; every post-MERGE phase is nonce-guarded, so we
    # must get VersionConflict and the foreign content/nonce must be intact,
    # with no provenance edge from our interaction and no tags/embedding.
    from neptune_memory.vocab import MEMORY_WRITER_NONCE
    eid = _create_resource_unversioned()
    new_vid = f"{eid}/v/1"
    _raw_query(
        f"CREATE (:`{MEMORY_RESOURCE_VER}` {{id: $vid, `{DCTERMS_SOURCE}`: 's3://foreign', "
        f"  `{MEMORY_SEQ}`: 1, `{MEMORY_WRITER_NONCE}`: 'foreign-nonce'}})",
        {"vid": new_vid},
    )
    tag = _create_concept("ve-c09-tag")
    iid = _new_interaction_id()
    req = VersionSwapRequest(
        entity_id=eid, expected_version=0, version_node_id=None,
        new_version_id=new_vid, new_seq=1,
        version_label=MEMORY_RESOURCE_VER,
        properties={DCTERMS_SOURCE: "s3://ours", MEMORY_SEQ: 1,
                    MEMORY_VALID_FROM: _now(), DCTERMS_CREATED: _now()},
        concept_properties={DCTERMS_TITLE: "loser title"},
        interaction_id=iid,
        tags=[tag],
    )
    try:
        _version_swap(req)
        assert False, "Expected VersionConflict for MERGE-race loser"
    except VersionConflict:
        pass
    rows = _query_read(
        f"MATCH (v {{id: $vid}}) RETURN v.`{DCTERMS_SOURCE}` AS src, "
        f"v.`{MEMORY_WRITER_NONCE}` AS nonce",
        {"vid": new_vid})
    assert rows[0]["src"] == "s3://foreign", f"Foreign content overwritten: {rows}"
    assert rows[0]["nonce"] == "foreign-nonce", f"Foreign nonce overwritten: {rows}"
    prov = _query_read(
        f"MATCH (v {{id: $vid}})-[:`{PROV_GENERATED_BY}`]->(i {{id: $iid}}) RETURN i.id AS i",
        {"vid": new_vid, "iid": iid})
    assert not prov, "Loser must not attach provenance to the foreign version"
    assert not _iact_exists(iid), "MERGE-race loser must leave no Interaction (Atomic Interaction)"
    concept = _query_read(
        f"MATCH (p {{id: $eid}}) OPTIONAL MATCH (p)-[:`{DCTERMS_SUBJECT}`]->(t {{id: $tag}}) "
        f"RETURN p.`{DCTERMS_TITLE}` AS title, t.id AS tag",
        {"eid": eid, "tag": tag})
    assert concept[0]["title"] != "loser title", "Loser concept metadata must not land"
    assert concept[0]["tag"] is None, "Loser tags must not land"


@test("VE-S06: Status identity is the concept IRI, not its label")
def _():
    # A status edge to a NON-vocabulary concept that merely carries the label
    # 'active' must not be read as active — otherwise a mislabeled tag would
    # unlock versioning. The read reports the raw IRI instead.
    eid = _iri("resource", _id("R-"))
    fake = _iri("concept", _id("CT-"))
    _raw_query(
        f"CREATE (r:`{MEMORY_RESOURCE}` {{id: $eid}}) "
        f"CREATE (s:`{SKOS_CONCEPT}` {{id: $fake, `{SKOS_PREF_LABEL}`: 'active'}}) "
        f"CREATE (r)-[:`{MEMORY_STATUS}`]->(s)",
        {"eid": eid, "fake": fake},
    )
    info = _read_versioned_state(eid)
    assert info.status == fake, f"Expected raw IRI status, got {info.status!r}"
    # And the canonical active concept still reads as 'active'.
    eid2 = _create_resource_unversioned()
    assert _read_versioned_state(eid2).status == "active"


# ══════════════════════════════════════════════════════════════════════
#  METADATA CAS (VE-M01..VE-M05)
# ══════════════════════════════════════════════════════════════════════

print("\n─── VE-M: Metadata CAS ───")


@test("VE-M01: Metadata-only update with correct expected_version succeeds")
def _():
    eid, vid = _create_procedure(title="Old Title")
    req = MetadataUpdateRequest(
        interaction_id=_new_interaction_id(),
        entity_id=eid,
        expected_version=1,
        version_node_id=vid,
        concept_properties={DCTERMS_TITLE: "Updated Title"},
    )
    result = _metadata_update(req)
    assert result.entity_id == eid
    assert result.version_checked == 1
    # Verify title changed
    rows = _query_read(
        f"MATCH (p {{id: $eid}}) RETURN p.`{DCTERMS_TITLE}` AS title",
        {"eid": eid},
    )
    assert rows[0]["title"] == "Updated Title"
    # Verify version did NOT change (no new version created)
    info = _read_versioned_state(eid)
    assert info.version == 1, "Metadata update should not bump version"


@test("VE-M02: Metadata update with wrong expected_version raises VersionConflict")
def _():
    eid, vid = _create_procedure()
    # Use a fake version_node_id — the CAS guard matches on node IRI
    fake_vid = f"{eid}/v/99"
    req = MetadataUpdateRequest(
        interaction_id=_new_interaction_id(),
        entity_id=eid,
        expected_version=99,
        version_node_id=fake_vid,
        concept_properties={DCTERMS_TITLE: "Should Fail"},
    )
    try:
        _metadata_update(req)
        assert False, "Expected VersionConflict"
    except VersionConflict as e:
        assert e.expected == 99
        assert e.actual == 1


@test("VE-M03: Metadata update with status change")
def _():
    eid, vid = _create_procedure()
    req = MetadataUpdateRequest(
        interaction_id=_new_interaction_id(),
        entity_id=eid,
        expected_version=1,
        version_node_id=vid,
        new_status="deprecated",
    )
    result = _metadata_update(req)
    assert result.version_checked == 1
    # Verify status changed
    info = _read_versioned_state(eid)
    assert info.status == "deprecated", f"Expected deprecated, got {info.status}"


@test("VE-M04: Metadata CAS detects concurrent body update")
def _():
    eid, vid = _create_procedure()
    # Writer 1: body swap v1→v2
    req_swap = _make_swap_request(eid, vid, 1, 2)
    _version_swap(req_swap)
    # Writer 2: metadata with stale expected_version=1
    req_meta = MetadataUpdateRequest(
        interaction_id=_new_interaction_id(),
        entity_id=eid,
        expected_version=1,
        version_node_id=vid,  # stale vid
        concept_properties={DCTERMS_TITLE: "Stale Meta"},
    )
    try:
        _metadata_update(req_meta)
        assert False, "Expected VersionConflict from stale metadata writer"
    except VersionConflict as e:
        assert e.expected == 1
        assert e.actual == 2


def _swap_between_meta_write_and_readback(run_swap, call):
    """Run `call` with a one-shot hook: right after the metadata batch's
    txn 1 commits, `run_swap()` executes (a concurrent body swap), BEFORE the
    separate read-back. This is the TLA counterexample of
    VersionedEntitySplit_meta_buggy.cfg."""
    orig = CypherBatch.execute
    fired = []

    def hooked(self, *a, **k):
        out = orig(self, *a, **k)
        if not fired:
            fired.append(1)
            CypherBatch.execute = orig
            run_swap()
        return out

    CypherBatch.execute = hooked
    try:
        out = call()
    finally:
        CypherBatch.execute = orig
    assert fired, "hook never fired"   # after try: never masks the real error
    return out


@test("VE-M07: committed metadata write + later body swap reports ok, not conflict")
def _():
    eid, vid = _create_procedure()
    req_meta = MetadataUpdateRequest(
        interaction_id=_new_interaction_id(),
        entity_id=eid, expected_version=1, version_node_id=vid,
        concept_properties={DCTERMS_TITLE: "Meta Landed"},
    )
    result = _swap_between_meta_write_and_readback(
        lambda: _version_swap(_make_swap_request(eid, vid, 1, 2)),
        lambda: _metadata_update(req_meta),
    )
    assert result.version_checked == 1
    rows = _query_read(
        f"MATCH (p {{id: $eid}}) RETURN p.`{DCTERMS_TITLE}` AS t", {"eid": eid})
    # The interleaved swap sets no concept properties, so our committed title
    # must be what is stored (no lost write behind an ok).
    assert rows and rows[0]["t"] == "Meta Landed", rows
    stamp = _query_read(
        f"MATCH (p {{id: $eid}})-[:`{PROV_INFLUENCED_BY}`]->(i {{id: $iid}}) "
        f"RETURN i.id AS i", {"eid": eid, "iid": req_meta.interaction_id})
    assert stamp, "metadata write reported ok but has no provenance stamp"
    assert rows


@test("VE-M07b: unversioned metadata write + concurrent first-version reports ok")
def _():
    eid = _create_resource_unversioned(title="Orig")
    req_meta = MetadataUpdateRequest(
        interaction_id=_new_interaction_id(),
        entity_id=eid, expected_version=0, version_node_id=None,
        concept_properties={DCTERMS_TITLE: "Meta v0"},
    )
    result = _swap_between_meta_write_and_readback(
        lambda: _version_swap(_make_swap_request(eid, None, 0, 1)),
        lambda: _metadata_update(req_meta),
    )
    assert result.version_checked == 0
    assert _query_read(
        f"MATCH (p {{id: $eid}})-[:`{PROV_INFLUENCED_BY}`]->(i {{id: $iid}}) "
        f"RETURN i.id AS i", {"eid": eid, "iid": req_meta.interaction_id})


@test("VE-M08: metadata_update requires interaction_id")
def _():
    eid, vid = _create_procedure()
    try:
        _metadata_update(MetadataUpdateRequest(
            entity_id=eid, expected_version=1, version_node_id=vid,
            concept_properties={DCTERMS_TITLE: "x"}))
        assert False, "expected VersionedEntityError"
    except VersionedEntityError as e:
        assert "interaction_id" in str(e)


@test("VE-M05: Metadata update on unversioned entity (v0) with correct guard")
def _():
    eid = _create_resource_unversioned(title="Original")
    info = _read_versioned_state(eid)
    assert info.version == 0
    req = MetadataUpdateRequest(
        interaction_id=_new_interaction_id(),
        entity_id=eid,
        expected_version=0,
        version_node_id=None,
        concept_properties={DCTERMS_TITLE: "Updated v0"},
    )
    result = _metadata_update(req)
    assert result.version_checked == 0
    rows = _query_read(
        f"MATCH (p {{id: $eid}}) RETURN p.`{DCTERMS_TITLE}` AS title",
        {"eid": eid},
    )
    assert rows[0]["title"] == "Updated v0"


@test("VE-M05b: Metadata update on unversioned entity (v0) with status change")
def _():
    eid = _create_resource_unversioned(title="StatusTest")
    info = _read_versioned_state(eid)
    assert info.version == 0
    assert info.status == "active"
    req = MetadataUpdateRequest(
        interaction_id=_new_interaction_id(),
        entity_id=eid,
        expected_version=0,
        version_node_id=None,
        new_status="deprecated",
    )
    result = _metadata_update(req)
    assert result.version_checked == 0
    info2 = _read_versioned_state(eid)
    assert info2.status == "deprecated", f"Expected deprecated, got {info2.status}"
    assert info2.version == 0, "Should still be unversioned"


# ══════════════════════════════════════════════════════════════════════
#  PROVENANCE (VE-P01..VE-P03)
# ══════════════════════════════════════════════════════════════════════

print("\n─── VE-P: Provenance atomicity ───")


@test("VE-P01: Version swap creates prov:wasGeneratedBy edge atomically")
def _():
    eid, vid = _create_procedure()
    iid = _new_interaction_id()
    req = _make_swap_request(eid, vid, 1, 2, interaction_id=iid)
    result = _version_swap(req)
    new_vid = result.new_version_id
    # Check provenance edge on the NEW version node
    rows = _query_read(
        f"MATCH (v {{id: $nvid}})-[:`{PROV_GENERATED_BY}`]->(i) RETURN i.id AS iid",
        {"nvid": new_vid},
    )
    assert rows, f"Missing prov:wasGeneratedBy on {new_vid}"
    assert rows[0]["iid"] == iid, f"Expected interaction {iid}, got {rows[0]['iid']}"


@test("VE-P02: Version swap with source_episode creates prov:wasDerivedFrom edge")
def _():
    eid, vid = _create_procedure()
    ep_id = _create_episode()
    iid = _new_interaction_id()
    req = _make_swap_request(eid, vid, 1, 2,
                             interaction_id=iid, source_episode=ep_id)
    result = _version_swap(req)
    new_vid = result.new_version_id
    # Check prov:wasDerivedFrom edge
    rows = _query_read(
        f"MATCH (v {{id: $nvid}})-[:`{PROV_DERIVED_FROM}`]->(ep) RETURN ep.id AS epid",
        {"nvid": new_vid},
    )
    assert rows, f"Missing prov:wasDerivedFrom on {new_vid}"
    assert rows[0]["epid"] == ep_id


@test("VE-P04: missing source_episode is rejected, not a silently truncated batch")
def _():
    # a zero-row `MATCH (ep)` would cut off every later phase
    # (concept metadata, status, tags, embedding) while the read-back still
    # reported success. The engine must refuse up front and write nothing.
    eid, vid = _create_procedure(title="Before")
    req = _make_swap_request(eid, vid, 1, 2,
                             concept_properties={DCTERMS_TITLE: "After"},
                             source_episode=_iri("episode", _id("E-")))
    try:
        _version_swap(req)
        assert False, "Expected VersionedEntityError for missing source_episode"
    except VersionedEntityError as e:
        assert "source_episode" in str(e), f"Error should name source_episode: {e}"
    info = _read_versioned_state(eid)
    assert info.version == 1, f"No version may be created, got v/{info.version}"
    rows = _query_read(
        f"MATCH (p {{id: $eid}}) RETURN p.`{DCTERMS_TITLE}` AS t", {"eid": eid})
    assert rows[0]["t"] == "Before", f"Concept must be untouched: {rows}"


@test("VE-P05: empty properties rejected before any write (AutoSDE)")
def _():
    eid, vid = _create_procedure(title="P05")
    for exp, cur in ((1, vid), (0, None)):
        req = _make_swap_request(eid, cur, exp, exp + 1)
        req.properties = {}
        try:
            _version_swap(req)
            assert False, "Expected VersionedEntityError for empty properties"
        except VersionedEntityError as e:
            assert "properties must be non-empty" in str(e), e
    assert _read_versioned_state(eid).version == 1


@test("VE-A01: metadata CAS failure leaves no Interaction; success creates exactly one, stamped")
def _():
    eid, vid = _create_procedure()
    _version_swap(_make_swap_request(eid, vid, 1, 2))    # v/1 is now stale
    bad = _new_interaction_id()
    try:
        _metadata_update(MetadataUpdateRequest(
            interaction_id=bad, interaction_summary="test", entity_id=eid,
            expected_version=1, version_node_id=vid,
            concept_properties={DCTERMS_TITLE: "stale"}))
        assert False, "stale metadata write must conflict"
    except (VersionConflict, VersionedEntityError):
        pass
    assert not _iact_exists(bad), "failed metadata CAS must leave no Interaction"
    good = _new_interaction_id()
    _metadata_update(MetadataUpdateRequest(
        interaction_id=good, interaction_summary="test", entity_id=eid,
        expected_version=2, version_node_id=f"{eid}/v/2",
        concept_properties={DCTERMS_TITLE: "fresh"}))
    stamp = _query_read(
        f"MATCH (p {{id: $e}})-[:`{PROV_INFLUENCED_BY}`]->(i {{id: $i}}) RETURN count(i) AS n",
        {"e": eid, "i": good})
    assert stamp[0]["n"] == 1, f"committed metadata write must stamp its Interaction once: {stamp}"


@test("VE-A02: Interaction precondition — a pre-existing Interaction id is rejected")
def _():
    eid, vid = _create_procedure()
    pre = _next_interaction("test-preexisting")          # already in the graph
    try:
        _version_swap(_make_swap_request(eid, vid, 1, 2, interaction_id=pre))
        assert False, "a pre-existing Interaction must be rejected"
    except VersionedEntityError as e:
        assert "interaction already exists" in str(e), e
    assert _read_versioned_state(eid).version == 1


@test("VE-P03: CAS failure leaves NO provenance edge (atomic rollback)")
def _():
    eid, vid = _create_procedure()
    iid = _new_interaction_id()
    # Use a fake version_node_id — the CAS guard matches on node IRI,
    # so we need a nonexistent IRI to trigger real CAS failure
    fake_vid = f"{eid}/v/999"
    bad_req = _make_swap_request(eid, fake_vid, 999, 1000, interaction_id=iid)
    new_vid = bad_req.new_version_id
    try:
        _version_swap(bad_req)
    except (VersionConflict, VersionedEntityError):
        pass
    # The new version node should NOT exist (CAS failed → no writes)
    rows = _query_read(
        f"MATCH (v {{id: $nvid}}) RETURN v.id AS vid",
        {"nvid": new_vid},
    )
    assert not rows, f"Version node {new_vid} should not exist after CAS failure"
    assert not _iact_exists(iid), "CAS failure must leave no Interaction (Atomic Interaction)"


# ══════════════════════════════════════════════════════════════════════
#  CHAIN INTEGRITY (VE-I01..VE-I04)
# ══════════════════════════════════════════════════════════════════════

print("\n─── VE-I: Chain integrity ───")


@test("VE-I01: Predecessor chain — v2 has predecessor-version edge to v1")
def _():
    eid, vid1 = _create_procedure()
    req = _make_swap_request(eid, vid1, 1, 2)
    result = _version_swap(req)
    vid2 = result.new_version_id
    # Check predecessor-version edge: v2 → v1
    rows = _query_read(
        f"MATCH (v2 {{id: $v2}})-[:`{IANA_PRED_VER}`]->(v1) RETURN v1.id AS prev",
        {"v2": vid2},
    )
    assert rows, f"Missing predecessor-version edge on {vid2}"
    assert rows[0]["prev"] == vid1


@test("VE-I02: Version-history back-link — all versions link to concept")
def _():
    eid, vid1 = _create_procedure()
    req = _make_swap_request(eid, vid1, 1, 2)
    result = _version_swap(req)
    vid2 = result.new_version_id
    # Both v1 and v2 should have version-history edge to concept
    for vid in [vid1, vid2]:
        rows = _query_read(
            f"MATCH (v {{id: $vid}})-[:`{IANA_VER_HISTORY}`]->(p) RETURN p.id AS pid",
            {"vid": vid},
        )
        assert rows, f"Missing version-history edge on {vid}"
        assert rows[0]["pid"] == eid


@test("VE-I03: validUntil set on old version after swap")
def _():
    eid, vid1 = _create_procedure()
    # Initially, v1 should NOT have validUntil
    rows_before = _query_read(
        f"MATCH (v {{id: $vid}}) RETURN v.`{MEMORY_VALID_UNTIL}` AS vu",
        {"vid": vid1},
    )
    assert rows_before[0]["vu"] is None, "v1 should not have validUntil before swap"
    # Swap v1→v2
    req = _make_swap_request(eid, vid1, 1, 2)
    _version_swap(req)
    # Now v1 should have validUntil
    rows_after = _query_read(
        f"MATCH (v {{id: $vid}}) RETURN v.`{MEMORY_VALID_UNTIL}` AS vu",
        {"vid": vid1},
    )
    assert rows_after[0]["vu"] is not None, "v1 should have validUntil after swap"


@test("VE-I04: seq property set correctly on version nodes")
def _():
    eid, vid1 = _create_procedure()
    # v1 should have seq=1
    rows1 = _query_read(
        f"MATCH (v {{id: $vid}}) RETURN v.`{MEMORY_SEQ}` AS seq",
        {"vid": vid1},
    )
    assert rows1[0]["seq"] == 1, f"Expected seq=1, got {rows1[0]['seq']}"
    # Swap to v2
    req = _make_swap_request(eid, vid1, 1, 2)
    result = _version_swap(req)
    vid2 = result.new_version_id
    rows2 = _query_read(
        f"MATCH (v {{id: $vid}}) RETURN v.`{MEMORY_SEQ}` AS seq",
        {"vid": vid2},
    )
    assert rows2[0]["seq"] == 2, f"Expected seq=2, got {rows2[0]['seq']}"
    # Swap to v3
    req3 = _make_swap_request(eid, vid2, 2, 3)
    result3 = _version_swap(req3)
    vid3 = result3.new_version_id
    rows3 = _query_read(
        f"MATCH (v {{id: $vid}}) RETURN v.`{MEMORY_SEQ}` AS seq",
        {"vid": vid3},
    )
    assert rows3[0]["seq"] == 3, f"Expected seq=3, got {rows3[0]['seq']}"


# ══════════════════════════════════════════════════════════════════════
#  MANDATORY expected_version ENFORCEMENT (VE-E01..VE-E02)
# ══════════════════════════════════════════════════════════════════════

print("\n─── VE-E: Mandatory expected_version ───")


@test("VE-E01: version_swap rejects None expected_version")
def _():
    eid, vid = _create_procedure()
    iid = _new_interaction_id()
    req = VersionSwapRequest(
        entity_id=eid,
        expected_version=None,
        version_node_id=vid,
        new_version_id=f"{eid}/v/2",
        new_seq=2,
        version_label=MEMORY_PROC_VER,
        properties={MEMORY_BODY: "body v2", MEMORY_SEQ: 2,
                    MEMORY_VALID_FROM: _now(), DCTERMS_CREATED: _now()},
        interaction_id=iid,
    )
    try:
        _version_swap(req)
        assert False, "Expected VersionedEntityError for None expected_version"
    except VersionedEntityError as e:
        assert "expected_version" in str(e).lower(), f"Error should mention expected_version: {e}"


@test("VE-E02: metadata_update rejects None expected_version")
def _():
    eid, vid = _create_procedure()
    req = MetadataUpdateRequest(
        interaction_id=_new_interaction_id(),
        entity_id=eid,
        expected_version=None,
        version_node_id=vid,
        concept_properties={DCTERMS_TITLE: "Should Fail"},
    )
    try:
        _metadata_update(req)
        assert False, "Expected VersionedEntityError for None expected_version"
    except VersionedEntityError as e:
        assert "expected_version" in str(e).lower(), f"Error should mention expected_version: {e}"


@test("VE-V01: _append_embedding rejects bool / inf / nan vectors")
def _():
    # Regression for AutoSDE INPUT_VALIDATION: vector values are interpolated
    # into Cypher, so bool (an int subclass) and non-finite floats would emit
    # invalid literals (True/False/inf/nan) and fail the whole batch at parse.
    for bad in ([1.0, True, 0.2], [0.1, float("inf")], [float("nan"), 0.3],
                [0.1, float("-inf")]):
        try:
            _append_embedding(CypherBatch(), "procedure/PR-vtest", bad,
                              "procedure/PR-vtest/v/1")
            assert False, f"Expected VersionedEntityError for {bad}"
        except VersionedEntityError as e:
            assert "non-finite" in str(e).lower() or "non-numeric" in str(e).lower(), \
                f"Error should flag invalid vector: {e}"


@test("VE-V02: _append_embedding accepts a finite numeric vector")
def _():
    # A legitimate finite int/float vector must still pass validation and
    # append a phase to the batch (no exception).
    b = CypherBatch()
    _append_embedding(b, "procedure/PR-vtest", [0.1, 2, -0.5, 3.0],
                      "procedure/PR-vtest/v/1")
    # Exactly one statement: the guarded upsert phase.
    assert len(b._stmts) == 1, \
        "Expected _append_embedding to add one batch phase for a valid vector"
    # Guard-chained through latest-version -> the new version node
    # A failed swap must not overwrite the vector.
    cy = b._stmts[0]
    assert "latest-version" in cy and "$nvid" in cy, \
        f"Embedding phase must be guard-chained to the new version: {cy}"
    assert "writerNonce" not in cy, "normal-swap embed must not require a nonce"
    # First-version path: guard additionally requires OUR writer nonce
    #  so a MERGE-race loser never overwrites the vector.
    b2 = CypherBatch()
    _append_embedding(b2, "procedure/PR-vtest", [0.1], "procedure/PR-vtest/v/1",
                      writer_nonce="int-xyz")
    cy2 = b2._stmts[0]
    assert "writerNonce" in cy2 and "$wnonce" in cy2, \
        f"First-version embed must be nonce-guarded: {cy2}"
    assert "OPTIONAL MATCH" not in cy and "OPTIONAL MATCH" not in cy2, \
        "guard must be a hard MATCH (OPTIONAL would not skip on a failed swap)"


@test("VE-V03: _append_embedding rejects an empty vector")
def _():
    # [] would emit a zero-length vector literal that the index rejects at
    # execute time, failing the whole swap batch.
    try:
        _append_embedding(CypherBatch(), "procedure/PR-vtest", [],
                          "procedure/PR-vtest/v/1")
        assert False, "Expected VersionedEntityError for empty vector"
    except VersionedEntityError as e:
        assert "empty" in str(e).lower(), f"Error should flag empty vector: {e}"


@test("VE-G01: every engine batch passes the production destructive guard")
def _():
    # the test endpoint is localhost, where _check_destructive
    # returns early — so a guard-violating DELETE ships green and then fails
    # every status write on a real graph. Force the production branch of the
    # guard and build EVERY engine batch shape (normal swap, first version,
    # metadata versioned/unversioned) with status + tags + concept props +
    # embedding. CypherBatch.add() runs the guard; execute is stubbed so no
    # write happens. Read-back failures are expected and ignored — only a
    # guard BLOCK fails this test.
    import neptune_memory.graph as _g
    from neptune_memory.graph import GraphError
    orig_local, orig_exec = _g._is_local_endpoint, CypherBatch.execute
    _g._is_local_endpoint = lambda: False
    CypherBatch.execute = lambda self, *a, **k: []
    E = "procedure/PR-guard"
    tag = "concept/CT-guard"
    reqs = [
        ("normal swap", lambda: _version_swap(_make_swap_request(
            E, f"{E}/v/1", 1, 2, concept_properties={DCTERMS_TITLE: "t"},
            embedding=[0.1, 0.2]))),
        ("first version", lambda: _version_swap(_make_swap_request(
            E, None, 0, 1, concept_properties={DCTERMS_TITLE: "t"},
            embedding=[0.1, 0.2]))),
        ("metadata versioned", lambda: _metadata_update(MetadataUpdateRequest(
            interaction_id=_new_interaction_id(),
            entity_id=E, expected_version=1, version_node_id=f"{E}/v/1",
            concept_properties={DCTERMS_TITLE: "t"}, new_status="deprecated",
            tags=[tag]))),
        ("metadata unversioned", lambda: _metadata_update(MetadataUpdateRequest(
            interaction_id=_new_interaction_id(),
            entity_id=E, expected_version=0, version_node_id=None,
            concept_properties={DCTERMS_TITLE: "t"}, new_status="deprecated",
            tags=[tag]))),
    ]
    try:
        for name, fn in reqs:
            try:
                fn()
            except GraphError as e:
                assert "BLOCKED" not in str(e), f"{name}: guard blocked: {e}"
            except VersionedEntityError:
                pass  # read-back on a stubbed execute — expected
        # Status-carrying swaps (the guard-regression path).
        for exp, vid, seq in ((1, f"{E}/v/1", 2), (0, None, 1)):
            req = _make_swap_request(E, vid, exp, seq)
            req.new_status = "deprecated"
            req.tags = [tag]
            try:
                _version_swap(req)
            except GraphError as e:
                assert "BLOCKED" not in str(e), f"swap+status v{exp}: guard blocked: {e}"
            except VersionedEntityError:
                pass
    finally:
        _g._is_local_endpoint, CypherBatch.execute = orig_local, orig_exec


# ══════════════════════════════════════════════════════════════════════
#  TAG ATOMICITY (VE-T01..VE-T04)
# ══════════════════════════════════════════════════════════════════════


def _get_tags(entity_id: str) -> list[str]:
    """Return sorted list of tag concept IRIs for an entity."""
    rows = _query_read(
        f"MATCH (e {{id: $eid}})-[:`{DCTERMS_SUBJECT}`]->(c) "
        f"RETURN c.id AS cid ORDER BY cid",
        {"eid": entity_id})
    return [r["cid"] for r in rows]


@test("VE-T01: version swap replaces tags atomically")
def _():
    eid, vid = _create_procedure()
    old_tag = _create_concept("old-tag")
    new_tag1 = _create_concept("new-tag-1")
    new_tag2 = _create_concept("new-tag-2")
    # Manually add an old tag edge
    from neptune_memory.graph import _query_write
    _query_write(
        f"MATCH (e {{id: $eid}}), (c {{id: $cid}}) "
        f"CREATE (e)-[:`{DCTERMS_SUBJECT}`]->(c)",
        {"eid": eid, "cid": old_tag})
    assert _get_tags(eid) == [old_tag], "Setup: old tag should be present"

    # Version swap with tags
    iid = _new_interaction_id()
    req = VersionSwapRequest(
        entity_id=eid,
        expected_version=1,
        version_node_id=vid,
        new_version_id=f"{eid}/v/2",
        new_seq=2,
        version_label=MEMORY_PROC_VER,
        properties={MEMORY_BODY: "v2", MEMORY_SEQ: 2,
                    MEMORY_VALID_FROM: _now(), DCTERMS_CREATED: _now()},
        interaction_id=iid,
        tags=[new_tag1, new_tag2],
    )
    result = _version_swap(req)
    assert result.new_seq == 2

    tags_after = _get_tags(eid)
    assert old_tag not in tags_after, "Old tag should be removed"
    assert sorted(tags_after) == sorted([new_tag1, new_tag2]), \
        f"New tags should be set: {tags_after}"


@test("VE-T02: version swap clears all tags with empty list")
def _():
    eid, vid = _create_procedure()
    old_tag = _create_concept("to-clear")
    from neptune_memory.graph import _query_write
    _query_write(
        f"MATCH (e {{id: $eid}}), (c {{id: $cid}}) "
        f"CREATE (e)-[:`{DCTERMS_SUBJECT}`]->(c)",
        {"eid": eid, "cid": old_tag})
    assert len(_get_tags(eid)) == 1, "Setup: should have 1 tag"

    iid = _new_interaction_id()
    req = VersionSwapRequest(
        entity_id=eid,
        expected_version=1,
        version_node_id=vid,
        new_version_id=f"{eid}/v/2",
        new_seq=2,
        version_label=MEMORY_PROC_VER,
        properties={MEMORY_BODY: "v2", MEMORY_SEQ: 2,
                    MEMORY_VALID_FROM: _now(), DCTERMS_CREATED: _now()},
        interaction_id=iid,
        tags=[],  # clear all
    )
    _version_swap(req)
    assert _get_tags(eid) == [], "Tags should be cleared"


@test("VE-T03: metadata update replaces tags atomically")
def _():
    eid, vid = _create_procedure()
    old_tag = _create_concept("meta-old")
    new_tag = _create_concept("meta-new")
    from neptune_memory.graph import _query_write
    _query_write(
        f"MATCH (e {{id: $eid}}), (c {{id: $cid}}) "
        f"CREATE (e)-[:`{DCTERMS_SUBJECT}`]->(c)",
        {"eid": eid, "cid": old_tag})

    req = MetadataUpdateRequest(
        interaction_id=_new_interaction_id(),
        entity_id=eid,
        expected_version=1,
        version_node_id=vid,
        tags=[new_tag],
    )
    _metadata_update(req)
    tags_after = _get_tags(eid)
    assert tags_after == [new_tag], f"Tags should be replaced: {tags_after}"


@test("VE-T04: tags=None leaves existing tags untouched")
def _():
    eid, vid = _create_procedure()
    existing_tag = _create_concept("keep-me")
    from neptune_memory.graph import _query_write
    _query_write(
        f"MATCH (e {{id: $eid}}), (c {{id: $cid}}) "
        f"CREATE (e)-[:`{DCTERMS_SUBJECT}`]->(c)",
        {"eid": eid, "cid": existing_tag})

    iid = _new_interaction_id()
    req = VersionSwapRequest(
        entity_id=eid,
        expected_version=1,
        version_node_id=vid,
        new_version_id=f"{eid}/v/2",
        new_seq=2,
        version_label=MEMORY_PROC_VER,
        properties={MEMORY_BODY: "v2", MEMORY_SEQ: 2,
                    MEMORY_VALID_FROM: _now(), DCTERMS_CREATED: _now()},
        interaction_id=iid,
        tags=None,  # don't touch
    )
    _version_swap(req)
    assert _get_tags(eid) == [existing_tag], "Existing tags should be preserved"


@test("VE-T05: tags NOT applied on CAS failure (guard-chain)")
def _():
    eid, vid = _create_procedure()
    old_tag = _create_concept("should-survive")
    new_tag = _create_concept("should-not-appear")
    from neptune_memory.graph import _query_write
    _query_write(
        f"MATCH (e {{id: $eid}}), (c {{id: $cid}}) "
        f"CREATE (e)-[:`{DCTERMS_SUBJECT}`]->(c)",
        {"eid": eid, "cid": old_tag})
    assert _get_tags(eid) == [old_tag], "Setup: old tag present"

    # Try a swap with a WRONG version_node_id to trigger CAS failure
    iid = _new_interaction_id()
    fake_vid = f"{eid}/v/NONEXISTENT"
    req = VersionSwapRequest(
        entity_id=eid,
        expected_version=1,
        version_node_id=fake_vid,  # CAS will fail
        new_version_id=f"{eid}/v/2",
        new_seq=2,
        version_label=MEMORY_PROC_VER,
        properties={MEMORY_BODY: "v2", MEMORY_SEQ: 2,
                    MEMORY_VALID_FROM: _now(), DCTERMS_CREATED: _now()},
        interaction_id=iid,
        tags=[new_tag],  # should NOT be applied
    )
    try:
        _version_swap(req)
        assert False, "Expected VersionConflict"
    except (VersionConflict, VersionedEntityError):
        pass  # expected

    # Old tag must still be there, new tag must NOT appear
    tags_after = _get_tags(eid)
    assert old_tag in tags_after, f"Old tag should survive CAS failure: {tags_after}"
    assert new_tag not in tags_after, f"New tag should NOT appear after CAS failure: {tags_after}"


# ══════════════════════════════════════════════════════════════════════
#  SUMMARY
# ══════════════════════════════════════════════════════════════════════

# ══════════════════════════════════════════════════════════════════════
#  Edge-cardinality precondition
# ══════════════════════════════════════════════════════════════════════

def _dup_edge(eid, edge_iri, target):
    from neptune_memory.graph import _query_write
    _query_write(
        f"MATCH (p {{id: $eid}}), (t {{id: $t}}) CREATE (p)-[:`{edge_iri}`]->(t)",
        {"eid": eid, "t": target})


@test("VE-G10: swap refuses an entity with duplicate status edges")
def _():
    eid, vid = _create_procedure()
    _dup_edge(eid, MEMORY_STATUS, STATUS_ACTIVE)
    try:
        _version_swap(_make_swap_request(eid, vid, 1, 2))
        assert False, "expected VersionedEntityError"
    except VersionedEntityError as e:
        assert "corrupt entity" in str(e), e
    assert not _query_read("MATCH (v {id: $v}) RETURN v.id AS v",
                           {"v": f"{eid}/v/2"}), "no version may be created"


@test("VE-G11: metadata update refuses duplicate latest-version edges")
def _():
    eid, vid = _create_procedure()
    _dup_edge(eid, IANA_LATEST_VER, vid)
    try:
        _metadata_update(MetadataUpdateRequest(
            interaction_id=_new_interaction_id(),
            entity_id=eid, expected_version=1, version_node_id=vid,
            concept_properties={DCTERMS_TITLE: "nope"}))
        assert False, "expected VersionedEntityError"
    except VersionedEntityError as e:
        assert "corrupt entity" in str(e), e


# ══════════════════════════════════════════════════════════════════════
#  normal swap on a versioned entity with NO
#  status edge proceeds and promotes it to active.
# ══════════════════════════════════════════════════════════════════════

def _strip_status(eid):
    _raw_query(
        f"MATCH (p {{id: $eid}})-[r:`{MEMORY_STATUS}`]->() DELETE r", {"eid": eid})


def _status_targets(eid):
    return [r["s"] for r in _query_read(
        f"MATCH (p {{id: $eid}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS s",
        {"eid": eid})]


@test("VE-S10: normal swap on versioned entity with absent status promotes to active")
def _():
    eid, vid = _create_procedure()
    _strip_status(eid)
    assert _status_targets(eid) == []
    res = _version_swap(_make_swap_request(eid, vid, 1, 2))
    assert res.new_version_id == f"{eid}/v/2", res
    assert _status_targets(eid) == [STATUS_ACTIVE], _status_targets(eid)
    assert _read_versioned_state(eid).version == 2


@test("VE-S11: normal swap on already-active entity keeps exactly one status edge")
def _():
    eid, vid = _create_procedure()
    _version_swap(_make_swap_request(eid, vid, 1, 2))
    assert _status_targets(eid) == [STATUS_ACTIVE], _status_targets(eid)


@test("VE-S12: normal swap on deprecated entity is still refused (INV-3)")
def _():
    eid, vid = _create_procedure()
    _raw_query(
        f"MATCH (p {{id: $eid}})-[r:`{MEMORY_STATUS}`]->() DELETE r "
        f"WITH p MERGE (s:`{SKOS_CONCEPT}` {{id: $d}}) CREATE (p)-[:`{MEMORY_STATUS}`]->(s)",
        {"eid": eid, "d": STATUS_DEPRECATED})
    try:
        _version_swap(_make_swap_request(eid, vid, 1, 2))
        assert False, "expected refusal"
    except VersionedEntityError as e:
        assert "deprecated" in str(e), e
    assert _read_versioned_state(eid).version == 1


@test("VE-M09: metadata tag phase is last — dangling tag cannot skip version-node props")
def _():
    eid, vid = _create_procedure()
    _metadata_update(MetadataUpdateRequest(
        interaction_id=_new_interaction_id(),
        entity_id=eid, expected_version=1, version_node_id=vid,
        tags=["concept/CT-does-not-exist-0000"],
        version_properties={DCTERMS_FORMAT: "text/x-python"}))
    rows = _query_read(f"MATCH (v {{id: $v}}) RETURN v.`{DCTERMS_FORMAT}` AS f", {"v": vid})
    assert rows[0]["f"] == "text/x-python", f"version props skipped: {rows}"


@test("VE-M10: reused interaction id cannot turn a failed metadata CAS into success")
def _():
    eid, vid = _create_procedure()
    iid = _new_interaction_id()
    _metadata_update(MetadataUpdateRequest(
        interaction_id=iid, entity_id=eid, expected_version=1, version_node_id=vid,
        concept_properties={DCTERMS_TITLE: "first"}))
    _version_swap(_make_swap_request(eid, vid, 1, 2))   # make expected_version=1 stale
    try:
        _metadata_update(MetadataUpdateRequest(
            interaction_id=iid, entity_id=eid, expected_version=1, version_node_id=vid,
            concept_properties={DCTERMS_TITLE: "stale"}))
        assert False, "stale write with a reused interaction must not report success"
    except (VersionedEntityError, VersionConflict):
        pass
    t = _query_read(f"MATCH (p {{id: $e}}) RETURN p.`{DCTERMS_TITLE}` AS t", {"e": eid})
    assert t[0]["t"] == "first", t


@test("VE-S13: snapshot first-version creates v/1 (v0) + v/2 in one batch, monotonic validity")
def _():
    eid = _create_resource_unversioned(title="snap")
    created = _query_read(f"MATCH (p {{id: $e}}) RETURN toString(p.`{DCTERMS_CREATED}`) AS c",
                          {"e": eid})[0]["c"]
    req = _make_swap_request(eid, None, 0, 2)
    req.new_version_id = f"{eid}/v/2"
    req.snapshot_properties = {DCTERMS_TITLE: "v0 content"}
    req.datetime_keys = {MEMORY_VALID_FROM, DCTERMS_CREATED}
    res = _version_swap(req)
    assert res.new_version_id == f"{eid}/v/2" and res.previous_version_id == f"{eid}/v/1", res
    rows = _query_read(
        f"MATCH (p {{id: $e}})-[:`{IANA_LATEST_VER}`]->(v2)-[:`{IANA_PRED_VER}`]->(v1) "
        f"RETURN v1.`{DCTERMS_TITLE}` AS t1, v1.`{MEMORY_SEQ}` AS s1, v2.`{MEMORY_SEQ}` AS s2, "
        f"toString(v1.`{DCTERMS_CREATED}`) AS c1, "
        f"v1.`{MEMORY_VALID_UNTIL}` <= v2.`{MEMORY_VALID_FROM}` AS mono, "
        f"v1.`{MEMORY_VALID_FROM}` <= v1.`{MEMORY_VALID_UNTIL}` AS ordered",
        {"e": eid})
    assert rows, "v/2 -> v/1 chain missing"
    r0 = rows[0]
    assert r0["t1"] == "v0 content" and r0["s1"] == 1 and r0["s2"] == 2, r0
    assert r0["c1"] == created, f"v/1 must carry the concept's created: {r0} vs {created}"
    assert r0["mono"] and r0["ordered"], f"validity not monotonic: {r0}"
    assert _query_read(
        f"MATCH (v {{id: $v}})-[:`{PROV_GENERATED_BY}`]->() RETURN v.id AS v",
        {"v": f"{eid}/v/1"}), "v/1 needs provenance"


@test("VE-S14: snapshot first-version on a deprecated entity writes NOTHING (atomic)")
def _():
    eid = _create_resource_unversioned(title="snap-dep")
    _raw_query(
        f"MATCH (p {{id: $eid}})-[r:`{MEMORY_STATUS}`]->() DELETE r "
        f"WITH p MERGE (s:`{SKOS_CONCEPT}` {{id: $d}}) CREATE (p)-[:`{MEMORY_STATUS}`]->(s)",
        {"eid": eid, "d": STATUS_DEPRECATED})
    req = _make_swap_request(eid, None, 0, 2)
    req.new_version_id = f"{eid}/v/2"
    req.snapshot_properties = {DCTERMS_TITLE: "v0"}
    try:
        _version_swap(req)
        assert False, "expected refusal"
    except VersionedEntityError:
        pass
    assert not _query_read("MATCH (v) WHERE v.id IN [$a, $b] RETURN v.id AS v",
                           {"a": f"{eid}/v/1", "b": f"{eid}/v/2"}), "partial snapshot written"


@test("VE-S15: snapshot_properties requires expected_version=0 and new_seq=2")
def _():
    eid, vid = _create_procedure()
    req = _make_swap_request(eid, vid, 1, 2)
    req.snapshot_properties = {DCTERMS_TITLE: "x"}
    try:
        _version_swap(req)
        assert False
    except VersionedEntityError as e:
        assert "snapshot_properties" in str(e)


print(f"\n─── Results: {_counts['pass']} passed, {_counts['fail']} failed ───")
