# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared versioning engine for Procedure, Resource (and future Constraint, Decision).

Implements the CAS version-swap pattern once, driven by the TLA+ formal
model (features/tlaplus/VersionedEntity.tla).  Every engine method
corresponds to a model action; every invariant maps to a test.

Architecture:

    ProcedureUpdate / ResourceUpdate   (typed MCP tools)
         │
         ▼
    versioned_entity.py                (this module — graph-atomic portion)
         │
         ▼
    CypherBatch.execute()              (single MVCC transaction)

The engine does NOT handle S3 uploads, abstract generation, embedding, or
secret redaction — those remain in the typed tool code.  The engine owns
only the graph-atomic portion of the version lifecycle.

Design: features/versioned-entity-engine.md
Decision: atomic provenance, mandatory expected_version
"""

from __future__ import annotations

import math
import re

from dataclasses import dataclass, field
from typing import Optional

from neptune_memory.graph import (
    CypherBatch,
    GraphError,
    _create_interaction_deferred,
    _now,
    _query_read,
    _resolve_status,
    _STATUS_MAP,
)
from neptune_memory.vocab import (
    DCTERMS_CREATED,
    DCTERMS_MODIFIED,
    DCTERMS_REFERENCES,
    DCTERMS_SUBJECT,
    DCTERMS_TITLE,
    IANA_LATEST_VER,
    IANA_PRED_VER,
    IANA_VER_HISTORY,
    MEMORY_EPISODE,
    MEMORY_PROCEDURE,
    MEMORY_SEQ,
    MEMORY_STATUS,
    MEMORY_VALID_FROM,
    MEMORY_VALID_UNTIL,
    MEMORY_WRITER_NONCE,
    PROV_GENERATED_BY, PROV_INFLUENCED_BY,
    PROV_DERIVED_FROM,
    RDFS_LABEL,
    SKOS_CONCEPT,
    SKOS_PREF_LABEL,
    STATUS_ACTIVE,
)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class VersionedEntityError(Exception):
    """Non-retryable error from the versioning engine.

    Raised for validation failures (missing expected_version, deprecated
    entity, entity not found).  The typed tool translates this to a
    ``{error: message}`` JSON response.
    """


class VersionConflict(VersionedEntityError):
    """CAS failure — the entity was concurrently modified.

    Attributes:
        entity_id:  Which entity
        expected:   Version the caller expected
        actual:     Version that is now current (or None if unknown)
    """

    def __init__(self, entity_id: str, expected: int,
                 actual: int | None = None, detail: str = ""):
        self.entity_id = entity_id
        self.expected = expected
        self.actual = actual
        self.detail = detail
        parts = [f"version_conflict on {entity_id}: expected v/{expected}"]
        if actual is not None:
            parts.append(f"actual v/{actual}")
        if detail:
            parts.append(detail)
        super().__init__(", ".join(parts))


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

# Maps entity-type labels to creation mode.
# "eager"  → Procedure: v/1 created at entity-create time.
# "lazy"   → Resource, Constraint, Decision: unversioned until first
#            content update promotes to v/1.
_CREATION_MODE_MAP: dict[str, str] = {
    MEMORY_PROCEDURE: "eager",
    # Everything else defaults to "lazy" — see _derive_creation_mode().
}


def _derive_creation_mode(entity_labels: list[str]) -> str:
    """Derive creation mode from entity labels."""
    for label in entity_labels:
        if label in _CREATION_MODE_MAP:
            return _CREATION_MODE_MAP[label]
    return "lazy"


@dataclass(frozen=True)
class VersionInfo:
    """Result of :func:`_read_versioned_state`."""
    entity_id: str
    version: int                     # 0 = unversioned (lazy), >0 = current
    version_node_id: str | None      # IRI of latest version node (None if unversioned)
    status: str                      # "none" (no edge) | status short name (_STATUS_MAP key) | raw IRI if non-vocabulary
    creation_mode: str               # "eager" | "lazy"


@dataclass
class VersionSwapRequest:
    """What the typed tool passes to :func:`_version_swap`.

    The caller (ProcedureUpdate, ResourceUpdate, …) is responsible for:
    - calling ``_read_versioned_state`` first
    - uploading content to S3 (if applicable)
    - generating abstracts and embeddings (if applicable)
    - building this request with the results

    All IRI-valued properties must already be fully expanded.
    """
    entity_id: str                   # Concept node IRI
    expected_version: int            # MANDATORY — version from read
    version_node_id: str | None      # Current version node IRI (from read)
    new_version_id: str              # IRI for the new version node
    new_seq: int                     # expected_version + 1
    version_label: str               # e.g. MEMORY_PROC_VER or MEMORY_RES_VER

    # Content properties written on the new version node
    properties: dict                 # {property_iri: value}

    # Property IRIs in `properties` whose values should be wrapped with
    # datetime() in Cypher (stored as Neptune datetime, not string).
    datetime_keys: set = field(default_factory=set)

    # Metadata properties written on the concept node (atomically)
    # None = don't touch concept properties, {} = no properties to set
    concept_properties: dict | None = None

    # Provenance — MANDATORY
    interaction_id: str = ""
    # Atomic Interaction (versioned-entity-engine.md): the engine CREATES the
    # Interaction node inside the write batch, so it exists iff the write
    # committed. interaction_id is pre-minted by the caller (_new_interaction_id)
    # and must not exist yet.
    interaction_summary: str = ""

    # Optional provenance
    source_episode: str | None = None

    # Optional embedding (caller pre-computed)
    embedding: list[float] | None = None

    # Optional status change (bundled atomically with the swap)
    new_status: str | None = None

    # Optional tag replacement (pre-resolved concept IRIs)
    # None = don't touch tags, [] = clear all, [iri, …] = replace with these
    tags: list[str] | None = None

    # Snapshot-first (TLA CreationMode "snapshot"): with
    # expected_version == 0, ALSO create v/1 holding these properties (the
    # entity's pre-versioning v0 content) in the SAME transaction as the
    # update, which becomes v/2 (new_seq must be 2). v/1 takes the concept's
    # dcterms:created as created/validFrom and the update's validFrom as its
    # validUntil, so history is monotonic.
    snapshot_properties: dict | None = None


@dataclass
class SwapResult:
    """What :func:`_version_swap` returns on success."""
    entity_id: str
    new_version_id: str
    new_seq: int
    previous_version_id: str | None
    creation_mode_used: str          # "swap" | "first_version"


@dataclass
class MetadataUpdateRequest:
    """What the typed tool passes to :func:`_metadata_update`."""
    entity_id: str
    expected_version: int            # MANDATORY — CAS guard
    version_node_id: str | None      # Current version node (from read)

    # At least one of these should be non-None / non-empty
    concept_properties: dict | None = None    # {iri: value} — title, summary, etc.
    new_status: str | None = None

    # Optional tag replacement (pre-resolved concept IRIs)
    # None = don't touch tags, [] = clear all, [iri, …] = replace with these
    tags: list[str] | None = None

    # Format update on version node (optional, copy-on-write)
    version_properties: dict | None = None

    # Optional reference edges to add (pre-resolved, existing target IRIs):
    # one ``dcterms:references`` MERGE per target, guard-chained like tags.
    # Additive only: existing edges are never removed.
    references: list[str] | None = None

    # MANDATORY: this call's Interaction id. Txn 1 stamps the concept with
    # (p)-[:prov:wasInfluencedBy]->(iact) atomically with the SET; the
    # read-back keys on that immutable stamp (TLA: metaStamp / MetaVerify,
    # NoLostCommitOnConflict).
    interaction_id: str = ""
    # Atomic Interaction (versioned-entity-engine.md): the engine CREATES the
    # Interaction node inside the write batch, so it exists iff the write
    # committed. interaction_id is pre-minted by the caller (_new_interaction_id)
    # and must not exist yet.
    interaction_summary: str = ""


@dataclass(frozen=True)
class MetadataResult:
    """What :func:`_metadata_update` returns on success."""
    entity_id: str
    version_checked: int


def _build_prop_assignments(
    properties: dict,
    datetime_keys: set,
    node_alias: str = "nv",
    param_prefix: str = "prop",
) -> tuple[str, dict]:
    """Build SET clause and params for version node properties.

    Properties whose IRI is in ``datetime_keys`` are wrapped with
    ``datetime()`` in the Cypher expression so Neptune stores a native
    datetime value rather than a plain string.

    Returns:
        (set_clause_fragment, param_dict)
    """
    parts = []
    params: dict = {}
    for i, (k, v) in enumerate(properties.items()):
        pname = f"{param_prefix}_{i}"
        if k in datetime_keys:
            parts.append(f"{node_alias}.`{k}` = datetime(${pname})")
        else:
            parts.append(f"{node_alias}.`{k}` = ${pname}")
        params[pname] = v
    return ", ".join(parts), params


# ---------------------------------------------------------------------------
# Engine methods
# ---------------------------------------------------------------------------

def _read_versioned_state(entity_id: str) -> VersionInfo:
    """Read the current versioned state of an entity (TLA+ action ``Read``).

    Single openCypher query — one MVCC snapshot.

    Returns:
        VersionInfo with version, version_node_id, status, and creation_mode.

    Raises:
        VersionedEntityError: if the entity does not exist.
    """
    rows = _query_read(
        f"MATCH (p {{id: $eid}}) "
        f"OPTIONAL MATCH (p)-[:`{IANA_LATEST_VER}`]->(v) "
        f"OPTIONAL MATCH (p)-[:`{MEMORY_STATUS}`]->(st) "
        f"RETURN p.id AS entity_id, "
        f"  COALESCE(v.`{MEMORY_SEQ}`, 0) AS version, "
        f"  v.id AS version_node_id, "
        f"  st.id AS status_iri, "
        f"  labels(p) AS entity_labels",
        {"eid": entity_id},
    )
    if not rows:
        raise VersionedEntityError(f"entity not found: {entity_id}")
    row = rows[0]
    vid = row.get("version_node_id")
    return VersionInfo(
        entity_id=entity_id,
        version=_version_number(vid, row.get("version")),
        version_node_id=row.get("version_node_id"),
        status=_status_short(row.get("status_iri")),
        creation_mode=_derive_creation_mode(row.get("entity_labels") or []),
    )


def _check_edge_cardinality(entity_id: str) -> None:
    """Precondition: at most one latest-version edge and one status edge.

    Neptune Analytics permits parallel same-type edges between a node pair.
    The swap/metadata guards are row-producing MATCHes, so k parallel edges
    make every CREATE fire k times (duplicate version nodes with one id,
    k-fold provenance) and make _read_versioned_state nondeterministic.
    Refuse to write to such an entity rather than amplify the
    corruption. Best-effort (separate read, not in the write transaction):
    it blocks writes to already-corrupt entities; it does not prevent a
    concurrent writer from creating a duplicate.
    """
    rows = _query_read(
        f"MATCH (p {{id: $eid}}) "
        f"OPTIONAL MATCH (p)-[lv:`{IANA_LATEST_VER}`]->() "
        f"WITH p, count(lv) AS nlv "
        f"OPTIONAL MATCH (p)-[st:`{MEMORY_STATUS}`]->() "
        f"RETURN nlv, count(st) AS nst",
        {"eid": entity_id},
    )
    if not rows:
        return  # not-found is reported by the caller's own guard/read-back
    nlv, nst = rows[0].get("nlv") or 0, rows[0].get("nst") or 0
    if nlv > 1 or nst > 1:
        raise VersionedEntityError(
            f"corrupt entity {entity_id}: {nlv} latest-version edges, "
            f"{nst} status edges (expected at most 1 each); refusing to "
            f"version it — repair the duplicate edges first")


def _version_number(version_node_id: str | None, seq) -> int:
    """Current version number from the latest-version node.

    Single source of truth for every reader (engine + typed tools):
    ``memory:seq`` when present; else the ``/v/{N}`` IRI suffix
    (legacy nodes without seq); else ``1`` when a latest-version
    node exists at all (legacy version nodes minted with a
    generic ``entity/X-...`` id). Only "no latest-version node" is 0 —
    anything else routed to the first-version path would hit a guard that
    can never match on a versioned entity (permanent spurious conflict).
    """
    if not version_node_id:
        return 0
    try:
        if seq and int(seq) > 0:
            return int(seq)
    except (TypeError, ValueError):
        pass
    m = re.search(r"/v/(\d+)$", version_node_id)
    if m and int(m.group(1)) > 0:
        return int(m.group(1))
    return 1


# Reverse of graph._STATUS_MAP: canonical status IRI -> short name.
_STATUS_SHORT = {iri: name for name, iri in _STATUS_MAP.items()}


def _status_short(status_iri: str | None) -> str:
    """Map a memory:status target IRI to its canonical short name.

    Status identity is the concept IRI, not its label: a
    relabeled or hand-made concept must not be mistaken for a lifecycle
    state. Absent edge -> ``"none"``. A non-vocabulary target (e.g. a tag
    concept wrongly used as a status) is returned as its raw IRI so it is
    reported honestly and never equals ``"active"``.
    """
    if not status_iri:
        return "none"
    return _STATUS_SHORT.get(status_iri, status_iri)


def _check_interaction_precondition(request) -> None:
    """Atomic Interaction: the engine creates the Interaction inside the write
    transaction, so it must not exist yet. A reused id would let a read-back
    keyed on it pass for a write that did not commit (NoFalseSuccess)."""
    if _query_read("MATCH (i {id: $iid}) RETURN i.id AS id",
                   {"iid": request.interaction_id}):
        raise VersionedEntityError(
            f"interaction already exists: {request.interaction_id} (Atomic "
            f"Interaction: the engine creates it inside the write transaction; "
            f"pass a fresh id from _new_interaction_id)")


def _append_interaction(batch: CypherBatch, request) -> None:
    """Create this call's Interaction in the write batch. MUST be appended
    AFTER the CAS phase: a zero-row CAS truncates every later phase, so the
    Interaction commits iff the write does (Atomic Interaction)."""
    _create_interaction_deferred(batch, request.interaction_summary,
                                 iid=request.interaction_id)


def _version_swap(request: VersionSwapRequest) -> SwapResult:
    """Execute an atomic version swap (TLA+ action ``Write``).

    Two code paths:
    - **Path A** (``expected_version > 0``): normal CAS swap.
    - **Path B** (``expected_version == 0``): first version / lazy
      promotion via :func:`_first_version`.

    The entire operation is one CypherBatch → one MVCC transaction:
    version swap + predecessor chain + provenance + concept metadata.

    Raises:
        VersionedEntityError: if precondition checks fail (missing
            expected_version, missing interaction_id, deprecated entity).
        VersionConflict: if the CAS guard fails (concurrent update).
    """
    # ── Precondition checks ──────────────────────────────────────────
    if request.expected_version is None:
        raise VersionedEntityError("expected_version is required")
    if not request.interaction_id:
        raise VersionedEntityError("interaction_id is required (atomic provenance)")
    if not request.properties:
        # Both paths interpolate _build_prop_assignments() into SET / ON CREATE
        # SET; empty properties would emit malformed openCypher.
        raise VersionedEntityError("properties must be non-empty (version node content)")
    _check_edge_cardinality(request.entity_id)
    if request.snapshot_properties is not None:
        if request.expected_version != 0 or request.new_seq != 2:
            raise VersionedEntityError(
                "snapshot_properties requires expected_version=0 and new_seq=2 "
                "(v/1 = preserved v0, v/2 = update)")
    elif request.new_seq != request.expected_version + 1:
        raise VersionedEntityError(
            f"new_seq ({request.new_seq}) must be expected_version + 1 "
            f"({request.expected_version + 1})")
    # Atomic Interaction: the engine creates the Interaction in the batch,
    # so a fresh id is required (it is created right after the CAS phase,
    # before Phase 2's MATCH needs it).
    _check_interaction_precondition(request)
    # Same for source_episode: Phase 2 ends with `MATCH (ep {id})`, and a
    # zero-row MATCH propagates through every later `WITH 1 AS _` phase, so a
    # missing episode would silently drop concept metadata, status, tags and
    # embedding while the read-back still reports success.
    if request.source_episode:
        ep_rows = _query_read(
            f"MATCH (e:`{MEMORY_EPISODE}` {{id: $eid}}) RETURN e.id AS id",
            {"eid": request.source_episode},
        )
        if not ep_rows:
            raise VersionedEntityError(
                f"source_episode not found: {request.source_episode}")

    # ── Route to the correct code path ───────────────────────────────
    if request.expected_version == 0:
        return _first_version(request)
    return _normal_swap(request)


def _normal_swap(request: VersionSwapRequest) -> SwapResult:
    """Path A: CAS swap when expected_version > 0.

    CypherBatch phases:
      1. CAS swap (status-guarded: absent|active, INV-3)
      2. Atomic provenance (prov:wasGeneratedBy, prov:wasDerivedFrom)
      3. Concept node metadata (optional)
      4. Embedding (optional)
    """
    ts = _now()
    expected_vid = request.version_node_id
    if not expected_vid:
        raise VersionedEntityError(
            f"version_node_id is required for swap with expected_version > 0 "
            f"(entity {request.entity_id})")

    batch = CypherBatch()

    # ── Phase 1: CAS swap ────────────────────────────────────────────
    # MATCH pins to the expected prev version. Status guard (INV-3 +
    # TLA Write/WriteCommit): ABSENT status edge or active may
    # proceed (absent = active) and absent is promoted in
    # Phase 4; any explicit non-active status fails. A WHERE predicate, not a
    # row-producing status MATCH, so parallel status edges cannot multiply
    # the CREATEs. On CAS failure → zero rows → batch is no-op.
    prop_assignments, prop_params = _build_prop_assignments(
        request.properties, request.datetime_keys)

    batch.add(
        f"MATCH (p {{id: $eid}})-[old_lv:`{IANA_LATEST_VER}`]->(old_v {{id: $expected_vid}}) "
        f"WHERE NOT (p)-[:`{MEMORY_STATUS}`]->() "
        f"   OR (p)-[:`{MEMORY_STATUS}`]->({{id: $status_active}}) "
        f"DELETE old_lv "
        f"SET old_v.`{MEMORY_VALID_UNTIL}` = datetime($ts) "
        f"WITH p, old_v "
        f"CREATE (nv:`{request.version_label}` {{id: $new_vid}}) "
        f"SET {prop_assignments} "
        f"CREATE (p)-[:`{IANA_LATEST_VER}`]->(nv) "
        f"CREATE (nv)-[:`{IANA_PRED_VER}`]->(old_v) "
        f"CREATE (nv)-[:`{IANA_VER_HISTORY}`]->(p) ",
        {
            "eid": request.entity_id,
            "status_active": STATUS_ACTIVE,
            "expected_vid": expected_vid,
            "new_vid": request.new_version_id,
            "ts": ts,
            **prop_params,
        },
    )

    # ── Phase 1b: this call's Interaction (Atomic Interaction) ────────
    # After the CAS: a CAS miss leaves zero rows, so it is never created.
    _append_interaction(batch, request)

    # ── Phase 2: Atomic provenance ───────────────────────────────────
    prov_cypher = (
        f"MATCH (nv {{id: $new_vid}}), (iact {{id: $iid}}) "
        f"CREATE (nv)-[:`{PROV_GENERATED_BY}`]->(iact) "
    )
    prov_params: dict = {
        "new_vid": request.new_version_id,
        "iid": request.interaction_id,
    }
    if request.source_episode:
        prov_cypher += (
            f"WITH nv "
            f"MATCH (ep {{id: $ep_id}}) "
            f"CREATE (nv)-[:`{PROV_DERIVED_FROM}`]->(ep) "
        )
        prov_params["ep_id"] = request.source_episode
    batch.add(prov_cypher, prov_params)

    # ── Phase 3: Concept node metadata (optional) ────────────────────
    _append_concept_metadata(batch, request.entity_id, request.new_version_id,
                             request.concept_properties, ts)

    # ── Phase 4: Status change / absent-status promotion (guard-chained) ─
    if request.new_status:
        _append_status_swap_guarded(batch, request.entity_id,
                                    request.new_version_id, request.new_status, ts)
    else:
        # none -> active (MERGE: no-op when already active).
        _append_status_promote_guarded(batch, request.entity_id,
                                       request.new_version_id, ts)

    # ── Phase 5: Embedding (optional, guard-chained to swap) ────────
    if request.embedding is not None:
        _append_embedding(batch, request.entity_id, request.embedding,
                          request.new_version_id)

    # ── Phase 6: Tag replacement (optional) ──────────────────────────
    if request.tags is not None:
        _append_tag_replacement(batch, request.entity_id, request.tags,
                                guard_version_id=request.new_version_id)

    # ── Execute (write-only batch — no RETURN) ───────────────────────
    # Phase 7 read-back removed: the local test container NIR planner
    # crashes when RETURN follows DELETE+CREATE in a multi-phase batch
    # (NIRPlanBuilder.preProcessPASTGraphForProjection expects 1
    # starting node). Verification is done as a separate read below.
    #
    # The local test container crashes on this shape; the live Neptune
    # Analytics service accepts it.
    #
    # TEMPORARY: recombine into single batch once a production-equivalent
    # test container is available. The single-batch recombine (with
    # in-transaction RETURN) lets us verify in the same MVCC snapshot as
    # the write.
    #
    # Correctness note: the read-back is a
    # SEPARATE transaction, so it must verify only that OUR write committed
    # — NOT that latest-version still points at our node. It keys on the
    # immutable version-node identity ($new_vid) plus OUR provenance edge
    # ($iid). A concurrent, legitimate successor swap (v/N+1 → v/N+2) reads
    # our version as its own precondition and moves latest-version forward;
    # that is normal serialized progress, not a failure of our write. Our
    # node and its provenance persist regardless, so this read-back returns
    # non-empty and we correctly report success. (An earlier version keyed
    # on the mutable latest-version edge and raised a spurious
    # VersionConflict in exactly this case → caller retry → duplicate
    # version. Fixed per human review: precondition writes serialize, so
    # "my write committed" is the right question, not "was mine the last".)
    batch.execute(retry_on_conflict=True)

    # ── Post-execute: read-back verification (separate transaction) ──
    # Verify OUR version node exists with OUR provenance edge (matching our
    # interaction_id). This proves our CAS swap committed. We deliberately
    # do NOT require latest-version to still point at nv — a concurrent
    # successor swap may have advanced it, which is fine (see note above).
    # The provenance-id match is what rejects a foreign writer's node
    # (VE-C03): only our own swap creates nv with our $iid.
    result = _query_read(
        f"MATCH (nv {{id: $new_vid}})-[:`{PROV_GENERATED_BY}`]->(iact {{id: $iid}}) "
        f"RETURN nv.id AS new_vid",
        {"new_vid": request.new_version_id,
         "iid": request.interaction_id},
    )

    if not result:
        # CAS failed or provenance missing — re-read to determine reason
        _raise_swap_failure(request)

    return SwapResult(
        entity_id=request.entity_id,
        new_version_id=request.new_version_id,
        new_seq=request.new_seq,
        previous_version_id=expected_vid,
        creation_mode_used="swap",
    )


def _first_version(request: VersionSwapRequest) -> SwapResult:
    """Path B: First version / lazy promotion (expected_version == 0).

    Uses MERGE with deterministic ID for MVCC safety:
    two concurrent first-version writers can both pass WHERE NOT
    latest-version; MERGE on ``{entity_id}/v/1`` is idempotent.

    CypherBatch phases:
      1. First-version guard (status-guarded, MERGE for MVCC safety)
      2. Atomic provenance
      3. Concept node metadata (optional)
      4. Embedding (optional)
    """
    ts = _now()
    batch = CypherBatch()

    # ── Phase 1: First-version MERGE ─────────────────────────────────
    # Signature/promotion semantics (proven in VersionedEntity.tla
    # + VersionedEntitySplit.tla): first-version creation fires when the
    # entity's memory:status edge is ABSENT (a bare node, e.g. one created via
    # generic CreateEntity which writes no status edge) OR points to "active".
    # An ABSENT status edge is SILENTLY PROMOTED to active (Phase 4b below).
    # Any EXPLICIT non-active status (deprecated, or Decision upheld/revised/
    # superseded) fails the guard → _raise_swap_failure reports it honestly.
    # (The formal model collapses all explicit-non-active states into its
    # single "deprecated" value; the code generalizes to "not active".)
    prop_assignments, prop_params = _build_prop_assignments(
        request.properties, request.datetime_keys)

    snap_vid = None
    snap_cypher = ""
    snap_params: dict = {}
    if request.snapshot_properties is not None:
        # v/1 = preserved v0 content, created in THIS statement
        # (one transaction with v/2 — TLA WriteCommit/SnapFirst). Same MERGE +
        # writer-nonce race discipline as the new version node.
        snap_vid = f"{request.entity_id}/v/1"
        sv_assign, snap_params = _build_prop_assignments(
            {**request.snapshot_properties, MEMORY_SEQ: 1}, set(),
            node_alias="sv", param_prefix="snap")
        snap_cypher = (
            f"MERGE (sv:`{request.version_label}` {{id: $snap_vid}}) "
            f"ON CREATE SET {sv_assign}, sv.`{MEMORY_WRITER_NONCE}` = $writer_nonce, "
            f"  sv.`{DCTERMS_CREATED}` = coalesce(p.`{DCTERMS_CREATED}`, datetime($ts)), "
            f"  sv.`{MEMORY_VALID_FROM}` = coalesce(p.`{DCTERMS_CREATED}`, datetime($ts)) "
            f"MERGE (sv)-[:`{IANA_VER_HISTORY}`]->(p) "
            f"WITH p, sv "
        )
        snap_params["snap_vid"] = snap_vid
    batch.add(
        f"MATCH (p {{id: $eid}}) "
        f"WHERE NOT (p)-[:`{IANA_LATEST_VER}`]->() "
        f"  AND (NOT (p)-[:`{MEMORY_STATUS}`]->() "
        f"       OR (p)-[:`{MEMORY_STATUS}`]->({{id: $status_active}})) "
        + snap_cypher +
        f"MERGE (nv:`{request.version_label}` {{id: $new_vid}}) "
        f"ON CREATE SET {prop_assignments}, nv.`{MEMORY_WRITER_NONCE}` = $writer_nonce "
        f"MERGE (p)-[:`{IANA_LATEST_VER}`]->(nv) "
        f"MERGE (nv)-[:`{IANA_VER_HISTORY}`]->(p) "
        + (f"MERGE (nv)-[:`{IANA_PRED_VER}`]->(sv) "
           f"SET sv.`{MEMORY_VALID_UNTIL}` = coalesce(nv.`{MEMORY_VALID_FROM}`, datetime($ts)) "
           if snap_vid else ""),
        {
            "eid": request.entity_id,
            "status_active": STATUS_ACTIVE,
            "new_vid": request.new_version_id,
            "writer_nonce": request.interaction_id,
            "ts": ts,
            **prop_params,
            **snap_params,
        },
    )

    # ── Phase 1b: this call's Interaction (Atomic Interaction) ────────
    # A MERGE-race loser's Phase 1 still yields a row (MERGE matched the
    # winner's node), so gate on OUR nonce first: for the loser this matches
    # zero rows and its Interaction is never created.
    batch.add(
        f"MATCH (nv {{id: $new_vid}}) WHERE nv.`{MEMORY_WRITER_NONCE}` = $writer_nonce",
        {"new_vid": request.new_version_id, "writer_nonce": request.interaction_id})
    _append_interaction(batch, request)

    # ── Phase 2: Atomic provenance ───────────────────────────────────
    # Use MERGE (not CREATE) for wasGeneratedBy because in a MERGE race
    # the loser's Phase 1 ON CREATE SET doesn't fire but the version
    # node exists — a CREATE would add a duplicate provenance edge from
    # the loser's interaction (Defect G fix).
    # Guard through writer nonce: only the winner's interaction_id matches
    # the nonce on the version node, so the loser's MATCH returns 0 rows
    # and no provenance edge is created.
    prov_cypher = (
        f"MATCH (nv {{id: $new_vid}}) "
        f"WHERE nv.`{MEMORY_WRITER_NONCE}` = $writer_nonce "
        f"MATCH (iact {{id: $iid}}) "
        f"MERGE (nv)-[:`{PROV_GENERATED_BY}`]->(iact) "
    )
    prov_params: dict = {
        "new_vid": request.new_version_id,
        "writer_nonce": request.interaction_id,
        "iid": request.interaction_id,
    }
    if request.source_episode:
        prov_cypher += (
            f"WITH nv "
            f"MATCH (ep {{id: $ep_id}}) "
            f"MERGE (nv)-[:`{PROV_DERIVED_FROM}`]->(ep) "
        )
        prov_params["ep_id"] = request.source_episode
    batch.add(prov_cypher, prov_params)
    if snap_vid:
        # v/1 was generated by this interaction too (it materialized the
        # snapshot); derived from the concept it preserves. Nonce-guarded.
        batch.add(
            f"MATCH (sv {{id: $snap_vid}})-[:`{IANA_VER_HISTORY}`]->(p) "
            f"WHERE sv.`{MEMORY_WRITER_NONCE}` = $writer_nonce "
            f"MATCH (iact {{id: $iid}}) "
            f"MERGE (sv)-[:`{PROV_GENERATED_BY}`]->(iact) "
            f"MERGE (sv)-[:`{PROV_DERIVED_FROM}`]->(p)",
            {"snap_vid": snap_vid, "writer_nonce": request.interaction_id,
             "iid": request.interaction_id})

    # ── Phase 3: Concept node metadata (optional) ────────────────────
    _append_concept_metadata(batch, request.entity_id, request.new_version_id,
                             request.concept_properties, ts,
                             writer_nonce=request.interaction_id)

    # ── Phase 4: Status (guard-chained to swap) ──────────────────────
    # If the caller gave an explicit new_status, that wins (swap to it).
    # Otherwise, PROMOTE: ensure an active status edge exists — creates it for
    # a bare (none) node, no-op if already active (none->active).
    # Deprecated/non-active entities never reach here (Phase-1 guard excludes
    # them). This is the engine analog of the model's first-version none->active.
    if request.new_status:
        _append_status_swap_guarded(batch, request.entity_id,
                                    request.new_version_id, request.new_status, ts,
                                    writer_nonce=request.interaction_id)
    else:
        _append_status_promote_guarded(batch, request.entity_id,
                                       request.new_version_id, ts,
                                       writer_nonce=request.interaction_id)

    # ── Phase 5: Embedding (optional, guard-chained + nonce) ────────
    if request.embedding is not None:
        _append_embedding(batch, request.entity_id, request.embedding,
                          request.new_version_id,
                          writer_nonce=request.interaction_id)

    # ── Phase 6: Tag replacement (optional) ──────────────────────────
    if request.tags is not None:
        _append_tag_replacement(batch, request.entity_id, request.tags,
                                guard_version_id=request.new_version_id,
                                writer_nonce=request.interaction_id)

    # ── Execute (write-only batch — no RETURN) ───────────────────────
    # Phase 7 read-back removed: see _normal_swap for full rationale.
    # TEMPORARY: recombine once production-equivalent container available.
    batch.execute(retry_on_conflict=True)

    # ── Post-execute: read-back verification (separate transaction) ──
    # Verify OUR version node exists with OUR provenance edge — proves our
    # write committed. We do NOT require latest-version to still point at
    # nv (a concurrent successor swap may have advanced it; that is normal
    # serialized progress). See _normal_swap for the full rationale.
    result = _query_read(
        f"MATCH (nv {{id: $new_vid}})-[:`{PROV_GENERATED_BY}`]->(iact {{id: $iid}}) "
        f"RETURN nv.id AS new_vid",
        {"new_vid": request.new_version_id,
         "iid": request.interaction_id},
    )

    if not result:
        _raise_swap_failure(request)

    # ── Post-execute: detect MERGE race (first-version losers) ───────
    # Primary race detection: WHERE NOT guard + MVCC ConflictException.
    # Belt-and-suspenders: verify our writer-unique nonce (interaction_id)
    # was persisted by ON CREATE SET. If another writer won the MERGE,
    # ON CREATE SET didn't fire and the nonce won't match — detecting
    # the loser even when MVCC didn't raise ConflictException.
    # (Defect B: seq-based check was ineffective since both writers
    #  write seq=1; interaction_id is writer-unique.)
    verify = _query_read(
        f"MATCH (v {{id: $vid}}) RETURN v.`{MEMORY_WRITER_NONCE}` AS nonce",
        {"vid": request.new_version_id},
    )
    if verify and verify[0].get("nonce") != request.interaction_id:
        raise VersionConflict(
            entity_id=request.entity_id,
            expected=0,
            actual=1,
            detail="concurrent first-version creation (MERGE race — content not persisted)",
        )

    return SwapResult(
        entity_id=request.entity_id,
        new_version_id=request.new_version_id,
        new_seq=request.new_seq,
        previous_version_id=snap_vid,
        creation_mode_used="first_version",
    )


def _metadata_update(request: MetadataUpdateRequest) -> MetadataResult:
    """Metadata-only update with CAS guard (TLA+ action ``MetaWrite``).

    No new version created.  CAS guard verifies the version hasn't changed
    since read (detects concurrent body update).

    Raises:
        VersionedEntityError: if expected_version is None, or tags and
            references are sent together.
        VersionConflict: if the CAS guard fails (concurrent update).
    """
    if request.expected_version is None:
        raise VersionedEntityError("expected_version is required")
    if request.tags is not None and request.references:
        # See Phase 4: a zero-row tag phase would skip Phase 5 silently.
        raise VersionedEntityError(
            "references and tags cannot be sent in one metadata update")
    if not request.interaction_id:
        raise VersionedEntityError(
            "interaction_id is required for metadata_update ("
            "provenance-keyed read-back)")
    _check_edge_cardinality(request.entity_id)
    # Atomic Interaction: created in the batch after the Phase-1 guard, so a
    # fresh id is required.
    _check_interaction_precondition(request)
    # The read-back proves "this call's write committed" only if no stamp
    # from this (entity, interaction) pair exists yet. A reused interaction
    # id would let a failed CAS read a previous call's stamp as success
    # (NoFalseSuccess; round-3 review). Interaction ids are minted per tool
    # call, so this only fires on engine misuse.
    if _query_read(
            f"MATCH (p {{id: $eid}})-[:`{PROV_INFLUENCED_BY}`]->(i {{id: $iid}}) "
            f"RETURN i.id AS id",
            {"eid": request.entity_id, "iid": request.interaction_id}):
        raise VersionedEntityError(
            f"interaction {request.interaction_id} already stamped "
            f"{request.entity_id}; each metadata update needs a fresh interaction")

    ts = _now()
    batch = CypherBatch()
    # ONE predicate selects the guard for every phase AND the read-back, so
    # write and verification can never disagree (an inconsistent
    # (expected_version=0, version_node_id=set) request used to write under
    # the unversioned guard — 0 rows — but verify under the versioned one,
    # reporting a false success).
    versioned = request.expected_version > 0
    guard_vid = request.version_node_id if versioned else None

    # ── Phase 1: CAS guard + concept properties ─────────────────────
    if versioned:
        if not request.version_node_id:
            raise VersionedEntityError(
                "version_node_id is required for metadata_update with "
                f"expected_version > 0 (entity {request.entity_id})")
        # Guard: pin to the expected version node
        guard_cypher = (
            f"MATCH (p {{id: $eid}})-[:`{IANA_LATEST_VER}`]->(v {{id: $expected_vid}}) "
        )
        guard_params: dict = {
            "eid": request.entity_id,
            "expected_vid": request.version_node_id,
        }
    else:
        # Guard: entity must still be unversioned
        guard_cypher = (
            f"MATCH (p {{id: $eid}}) "
            f"WHERE NOT (p)-[:`{IANA_LATEST_VER}`]->() "
        )
        guard_params = {"eid": request.entity_id}

    # Append property SETs to the guard query
    set_clauses = [f"p.`{DCTERMS_MODIFIED}` = datetime($ts)"]
    guard_params["ts"] = ts

    if request.concept_properties:
        for i, (prop_iri, value) in enumerate(request.concept_properties.items()):
            set_clauses.append(f"p.`{prop_iri}` = $cprop_{i}")
            guard_params[f"cprop_{i}"] = value

    guard_cypher += "SET " + ", ".join(set_clauses)
    # Don't add RETURN to the batch — see _normal_swap for full rationale.
    # TEMPORARY: recombine once production-equivalent container available.
    # Read-back verification is done as a separate query after execute.
    batch.add(guard_cypher, guard_params)

    # ── Phase 1b: Interaction + provenance stamp (Atomic Interaction) ──
    # After the guard: a guard miss zero-rows both, so they exist iff this
    # write committed. The stamp is never deleted (append-only) and is what
    # the read-back keys on.
    _append_interaction(batch, request)
    batch.add(
        f"MATCH (p {{id: $eid}}), (iact {{id: $iid}}) "
        f"CREATE (p)-[:`{PROV_INFLUENCED_BY}`]->(iact)",
        {"eid": request.entity_id, "iid": request.interaction_id})

    # ── Phase 2: Status change (optional) ────────────────────────────
    if request.new_status:
        if versioned:
            # Guard-chained: only fires if CAS guard in Phase 1 succeeded
            _append_status_swap_guarded(batch, request.entity_id,
                                        request.version_node_id,
                                        request.new_status, ts)
        else:
            # Unversioned (ev==0): use WHERE NOT guard to match Phase 1's
            # CAS condition — if concurrent promotion created a version,
            # the WHERE NOT clause produces 0 rows and the status swap
            # is safely skipped (Defect A: Trident R4).
            _append_status_swap_unversioned(batch, request.entity_id,
                                            request.new_status, ts)

    # ── Phase 3: Version-node properties (optional, copy-on-write) ───
    if request.version_properties and versioned:
        vp_sets = ", ".join(
            f"v.`{k}` = $vprop_{i}"
            for i, k in enumerate(request.version_properties)
        )
        vp_params: dict = {
            f"vprop_{i}": val
            for i, val in enumerate(request.version_properties.values())
        }
        vp_params["eid"] = request.entity_id
        vp_params["expected_vid"] = request.version_node_id
        # Guard-chain through latest-version to match CAS guard (Defect F fix):
        # if the CAS swap in Phase 1 failed, no version-node writes occur.
        batch.add(
            f"MATCH (p {{id: $eid}})-[:`{IANA_LATEST_VER}`]->(v {{id: $expected_vid}}) "
            f"SET {vp_sets}",
            vp_params,
        )

    # ── Phase 4: Tag replacement (optional) — last of the phases a request
    # may combine ─────────────────────────────────────────────
    # A zero-row UNWIND...MATCH here (tag concepts gone) propagates through
    # `WITH 1 AS _` and would silently skip any LATER phase, so no phase that
    # can share a request with tags follows it, as in _normal_swap/
    # _first_version. Phase 5 (references) does follow it, so a request may
    # not carry both: refused on entry, before anything is read or sent (and
    # by ResourceUpdate before that), so a vanished tag concept can never skip
    # references silently.
    if request.tags is not None:
        _append_tag_replacement(batch, request.entity_id, request.tags,
                                guard_version_id=guard_vid)

    # ── Phase 5: Reference edges (optional) — the final phase; never with
    # tags (Phase 4 above) ─────────────────────────────────────────────────
    # A target removed between the caller's existence read and this write
    # zero-rows the UNWIND...MATCH; nothing follows it, and the caller reads
    # the edges back (ResourceUpdate) and reports any that are missing.
    if request.references:
        _append_references(batch, request.entity_id, request.references,
                           guard_version_id=guard_vid)

    # ── Execute (write-only batch — no RETURN) ───────────────────────
    # See _normal_swap for full rationale.
    # TEMPORARY: recombine once production-equivalent container available.
    batch.execute(retry_on_conflict=True)

    # ── Post-execute: read-back verification (separate transaction) ──
    # Keyed on OUR immutable provenance stamp, exactly like the swap paths.
    # It exists iff txn 1's CAS matched and the write
    # committed. A body swap that lands AFTER our commit is serialized after
    # us — not a conflict (TLA NoLostCommitOnConflict; the old
    # latest-version keying reported a conflict for a write that persisted,
    # see VersionedEntitySplit_meta_buggy.cfg). A swap BEFORE our commit
    # still fails the txn-1 CAS -> no stamp -> VersionConflict (VE-M04).
    result = _query_read(
        f"MATCH (p {{id: $eid}})-[:`{PROV_INFLUENCED_BY}`]->(iact {{id: $iid}}) "
        f"RETURN p.id AS pid",
        {"eid": request.entity_id, "iid": request.interaction_id},
    )
    if not result:
        _raise_metadata_failure(request)

    return MetadataResult(
        entity_id=request.entity_id,
        version_checked=request.expected_version,
    )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _append_concept_metadata(
    batch: CypherBatch,
    entity_id: str,
    new_version_id: str,
    concept_properties: dict | None,
    ts: str,
    writer_nonce: str | None = None,
) -> None:
    """Append concept-node metadata SETs to the batch (Phase 3).

    Guard-chained to the version swap via MATCH on the new version node —
    if the CAS swap in Phase 1 failed, the new version node won't exist,
    so these writes are safely skipped.

    When ``writer_nonce`` is provided (first-version path), the MATCH
    also checks the nonce so the MERGE-race loser's writes are skipped.
    """
    if not concept_properties:
        return
    set_clauses = [f"p.`{DCTERMS_MODIFIED}` = datetime($ts)"]
    params: dict = {"eid": entity_id, "nvid": new_version_id, "ts": ts}

    for i, (prop_iri, value) in enumerate(concept_properties.items()):
        set_clauses.append(f"p.`{prop_iri}` = $cmeta_{i}")
        params[f"cmeta_{i}"] = value

    nonce_clause = ""
    if writer_nonce:
        nonce_clause = f"WHERE nv.`{MEMORY_WRITER_NONCE}` = $wnonce "
        params["wnonce"] = writer_nonce

    batch.add(
        f"MATCH (p {{id: $eid}})-[:`{IANA_LATEST_VER}`]->(nv {{id: $nvid}}) "
        f"{nonce_clause}"
        f"SET " + ", ".join(set_clauses),
        params,
    )


def _append_embedding(
    batch: CypherBatch,
    entity_id: str,
    embedding: list[float],
    new_version_id: str,
    writer_nonce: str | None = None,
) -> None:
    """Append vector upsert to the batch (Phase 5).

    CALL...YIELD is a separate batch phase (preceded by ``WITH 1 AS _``),
    so it works mid-batch without blocking subsequent phases (tags,
    read-back). No RETURN — YIELD alone is sufficient and avoids
    invalid openCypher in mid-batch (Defect D fix).

    Guard-chained like every other post-swap phase: the MATCH
    goes through ``latest-version -> new_version_id`` (plus the writer nonce
    on the first-version path), so a failed CAS swap or a MERGE-race loser
    never overwrites the entity's vector with content that was not persisted.
    """
    if not embedding:
        # [] would serialize to a zero-length vector literal, which the
        # vector index rejects at execute time — failing the whole batch
        # (version swap included). Reject up front.
        raise VersionedEntityError("Invalid embedding vector: empty")
    # Validate: embedding values are interpolated directly into the Cypher
    # string, so a non-finite or wrong-typed element produces malformed
    # openCypher that fails the WHOLE batch (version swap included) at parse
    # time.
    #   - bool is a subclass of int → True/False would serialize as
    #     `True`/`False` tokens, which are not valid numeric literals.
    #   - float('inf'|'-inf'|'nan') serialize to `inf`/`nan`, invalid literals.
    # Reject both; require every element to be a finite int/float.
    if not all(
        not isinstance(x, bool) and isinstance(x, (int, float)) and math.isfinite(x)
        for x in embedding
    ):
        raise VersionedEntityError(
            "Invalid embedding vector: non-numeric or non-finite values")
    emb_str = "[" + ",".join(str(x) for x in embedding) + "]"
    params: dict = {"nid": entity_id, "nvid": new_version_id}
    nonce_clause = ""
    if writer_nonce:
        nonce_clause = f"WHERE nv.`{MEMORY_WRITER_NONCE}` = $wnonce "
        params["wnonce"] = writer_nonce
    batch.add(
        f"MATCH (n {{id: $nid}})-[:`{IANA_LATEST_VER}`]->(nv {{id: $nvid}}) "
        f"{nonce_clause}"
        f"WITH n "
        f"CALL neptune.algo.vectors.upsert(n, {emb_str}) "
        f"YIELD success",
        params,
    )


def _append_status_promote_guarded(
    batch: CypherBatch,
    entity_id: str,
    new_version_id: str,
    ts: str,
    writer_nonce: str | None = None,
) -> None:
    """First-version promotion: ensure an ACTIVE status edge exists (none->active).

    Idempotent MERGE of the status edge to the active concept — CREATES it for
    a bare node that had no memory:status edge, and is a no-op if the entity is
    already active. Unlike :func:`_append_status_swap_guarded` it does NOT
    delete any existing edge: a first-version entity is, by the Phase-1 guard,
    either unversioned-and-none or unversioned-and-active, never deprecated, so
    there is no non-active edge to replace. Guard-chained to the new version
    node (+ writer nonce) so a MERGE-race loser's write is skipped.
    Implements the model's none->active promotion.
    """
    status_iri = _resolve_status("active")
    nonce_clause = ""
    nonce_params: dict = {}
    if writer_nonce:
        nonce_clause = f"WHERE nv.`{MEMORY_WRITER_NONCE}` = $wnonce "
        nonce_params["wnonce"] = writer_nonce
    batch.add(
        f"MATCH (n {{id: $nid}})-[:`{IANA_LATEST_VER}`]->(nv {{id: $nvid}}) "
        f"{nonce_clause}"
        f"WITH n "
        f"MERGE (s:`{SKOS_CONCEPT}` {{id: $sid}}) "
        f"ON CREATE SET s.`{RDFS_LABEL}` = $lbl, s.`{SKOS_PREF_LABEL}` = $lbl "
        f"MERGE (n)-[:`{MEMORY_STATUS}`]->(s) "
        f"SET n.`{DCTERMS_MODIFIED}` = datetime($ts)",
        {"nid": entity_id, "nvid": new_version_id,
         "sid": status_iri, "lbl": "active", "ts": ts, **nonce_params},
    )


def _append_status_swap(
    batch: CypherBatch,
    entity_id: str,
    new_status: str,
    ts: str,
) -> None:
    """Append status edge swap to the batch.

    Uses the standard pattern: MERGE concept node, delete old status edge
    (WITH DISTINCT for cardinality safety), CREATE new edge.
    """
    status_iri = _resolve_status(new_status)
    status_lbl = (new_status if new_status in _STATUS_MAP
                  else status_iri.rsplit("#", 1)[-1])
    batch.add(
        f"MATCH (n {{id: $nid}}) "
        f"MERGE (s:`{SKOS_CONCEPT}` {{id: $sid}}) "
        f"ON CREATE SET s.`{RDFS_LABEL}` = $lbl, s.`{SKOS_PREF_LABEL}` = $lbl "
        f"WITH n, s "
        f"OPTIONAL MATCH (n {{id: $nid}})-[old:`{MEMORY_STATUS}`]->() DELETE old "
        f"WITH DISTINCT n, s "
        f"CREATE (n)-[:`{MEMORY_STATUS}`]->(s) "
        f"SET n.`{DCTERMS_MODIFIED}` = datetime($ts)",
        {"nid": entity_id, "sid": status_iri, "lbl": status_lbl, "ts": ts},
    )


def _append_status_swap_guarded(
    batch: CypherBatch,
    entity_id: str,
    new_version_id: str,
    new_status: str,
    ts: str,
    writer_nonce: str | None = None,
) -> None:
    """Append status edge swap guard-chained to the new version node.

    Like :func:`_append_status_swap` but the MATCH requires the expected
    new version to exist — if the CAS swap in Phase 1 failed, these
    writes are safely skipped (CR22 guarantee).

    When ``writer_nonce`` is provided (first-version path), the MATCH
    also checks the nonce so the MERGE-race loser's writes are skipped.
    """
    status_iri = _resolve_status(new_status)
    status_lbl = (new_status if new_status in _STATUS_MAP
                  else status_iri.rsplit("#", 1)[-1])
    nonce_clause = ""
    nonce_params: dict = {}
    if writer_nonce:
        nonce_clause = f"WHERE nv.`{MEMORY_WRITER_NONCE}` = $wnonce "
        nonce_params["wnonce"] = writer_nonce
    batch.add(
        f"MATCH (n {{id: $nid}})-[:`{IANA_LATEST_VER}`]->(nv {{id: $nvid}}) "
        f"{nonce_clause}"
        f"WITH n "
        f"MERGE (s:`{SKOS_CONCEPT}` {{id: $sid}}) "
        f"ON CREATE SET s.`{RDFS_LABEL}` = $lbl, s.`{SKOS_PREF_LABEL}` = $lbl "
        f"WITH n, s "
        f"OPTIONAL MATCH (n {{id: $nid}})-[old:`{MEMORY_STATUS}`]->() DELETE old "
        f"WITH DISTINCT n, s "
        f"CREATE (n)-[:`{MEMORY_STATUS}`]->(s) "
        f"SET n.`{DCTERMS_MODIFIED}` = datetime($ts)",
        {"nid": entity_id, "nvid": new_version_id,
         "sid": status_iri, "lbl": status_lbl, "ts": ts,
         **nonce_params},
    )


def _append_status_swap_unversioned(
    batch: CypherBatch,
    entity_id: str,
    new_status: str,
    ts: str,
) -> None:
    """Append status edge swap for unversioned (ev==0) entities.

    Like :func:`_append_status_swap` but with a ``WHERE NOT latest-version``
    guard to match the Phase 1 CAS condition for unversioned entities.
    If a concurrent writer promoted the entity (created v/1) between
    Phase 1 and this phase, the WHERE NOT clause produces 0 rows and
    the status swap is safely skipped (Defect A fix).
    """
    status_iri = _resolve_status(new_status)
    status_lbl = (new_status if new_status in _STATUS_MAP
                  else status_iri.rsplit("#", 1)[-1])
    batch.add(
        f"MATCH (n {{id: $nid}}) "
        f"WHERE NOT (n)-[:`{IANA_LATEST_VER}`]->() "
        f"WITH n "
        f"MERGE (s:`{SKOS_CONCEPT}` {{id: $sid}}) "
        f"ON CREATE SET s.`{RDFS_LABEL}` = $lbl, s.`{SKOS_PREF_LABEL}` = $lbl "
        f"WITH n, s "
        f"OPTIONAL MATCH (n {{id: $nid}})-[old:`{MEMORY_STATUS}`]->() DELETE old "
        f"WITH DISTINCT n, s "
        f"CREATE (n)-[:`{MEMORY_STATUS}`]->(s) "
        f"SET n.`{DCTERMS_MODIFIED}` = datetime($ts)",
        {"nid": entity_id, "sid": status_iri, "lbl": status_lbl, "ts": ts},
    )


def _append_tag_replacement(
    batch: CypherBatch,
    entity_id: str,
    tag_concept_ids: list[str],
    guard_version_id: str | None = None,
    writer_nonce: str | None = None,
) -> None:
    """Append atomic tag replacement to the batch.

    Deletes all existing ``dcterms:subject`` edges from the entity, then
    creates one edge per concept ID via UNWIND.  Uses ``WITH DISTINCT``
    after the OPTIONAL MATCH DELETE to prevent row multiplication
    (cardinality safety per ARCHITECTURE.md).

    Guard-chaining: when ``guard_version_id`` is provided, the MATCH
    requires that version node to exist via ``iana:latest-version``.
    This ensures tags are NOT mutated if the CAS swap in Phase 1 failed.

    When ``writer_nonce`` is also provided (first-version path), the
    guard MATCH additionally checks the nonce, so the MERGE-race loser's
    tag writes are skipped.

    Args:
        batch: CypherBatch to append to
        entity_id: Entity whose tags to replace
        tag_concept_ids: Pre-resolved concept IRIs (from _resolve_tags)
        guard_version_id: Version node IRI for guard-chaining (optional).
        writer_nonce: Writer nonce for first-version race guard (optional).
    """
    nonce_clause = ""
    nonce_params: dict = {}
    if writer_nonce and guard_version_id:
        nonce_clause = f"WHERE gv.`{MEMORY_WRITER_NONCE}` = $wnonce "
        nonce_params["wnonce"] = writer_nonce

    if guard_version_id:
        if tag_concept_ids:
            # Replace: delete old + create new, guard-chained
            batch.add(
                f"MATCH (e {{id: $eid}})-[:`{IANA_LATEST_VER}`]->(gv {{id: $gvid}}) "
                f"{nonce_clause}"
                f"OPTIONAL MATCH (e)-[old:`{DCTERMS_SUBJECT}`]->() DELETE old "
                f"WITH DISTINCT e "
                f"UNWIND $tag_ids AS tid "
                f"MATCH (c {{id: tid}}) "
                f"CREATE (e)-[:`{DCTERMS_SUBJECT}`]->(c)",
                {"eid": entity_id, "gvid": guard_version_id,
                 "tag_ids": tag_concept_ids, **nonce_params},
            )
        else:
            # Clear all: delete only, no UNWIND (avoids 0-row propagation)
            batch.add(
                f"MATCH (e {{id: $eid}})-[:`{IANA_LATEST_VER}`]->(gv {{id: $gvid}}) "
                f"{nonce_clause}"
                f"OPTIONAL MATCH (e)-[old:`{DCTERMS_SUBJECT}`]->() DELETE old",
                {"eid": entity_id, "gvid": guard_version_id, **nonce_params},
            )
    else:
        # No guard — used in _metadata_update for unversioned entities (ev==0)
        if tag_concept_ids:
            batch.add(
                f"MATCH (e {{id: $eid}}) "
                f"WHERE NOT (e)-[:`{IANA_LATEST_VER}`]->() "
                f"OPTIONAL MATCH (e)-[old:`{DCTERMS_SUBJECT}`]->() DELETE old "
                f"WITH DISTINCT e "
                f"UNWIND $tag_ids AS tid "
                f"MATCH (c {{id: tid}}) "
                f"CREATE (e)-[:`{DCTERMS_SUBJECT}`]->(c)",
                {"eid": entity_id, "tag_ids": tag_concept_ids},
            )
        else:
            batch.add(
                f"MATCH (e {{id: $eid}}) "
                f"WHERE NOT (e)-[:`{IANA_LATEST_VER}`]->() "
                f"OPTIONAL MATCH (e)-[old:`{DCTERMS_SUBJECT}`]->() DELETE old",
                {"eid": entity_id},
            )


def _append_references(
    batch: CypherBatch,
    entity_id: str,
    target_ids: list[str],
    guard_version_id: str | None = None,
) -> None:
    """Append ``dcterms:references`` MERGEs from the entity to each target.

    Guard-chained as :func:`_append_tag_replacement` is: with
    ``guard_version_id`` the entity must still point at that version node;
    without it (an unversioned entity, expected_version 0) it must still
    have no latest version, so a CAS miss in Phase 1 writes no edge. MERGE
    makes a rerun add nothing; no edge is ever deleted. A self reference is
    skipped.
    """
    if guard_version_id:
        guard = (f"MATCH (e {{id: $eid}})-[:`{IANA_LATEST_VER}`]->(gv {{id: $gvid}}) ")
        params: dict = {"eid": entity_id, "gvid": guard_version_id, "ref_ids": target_ids}
    else:
        guard = (f"MATCH (e {{id: $eid}}) WHERE NOT (e)-[:`{IANA_LATEST_VER}`]->() ")
        params = {"eid": entity_id, "ref_ids": target_ids}
    batch.add(
        guard +
        f"WITH DISTINCT e "
        f"UNWIND $ref_ids AS rid "
        f"MATCH (t {{id: rid}}) WHERE t.id <> e.id "
        f"MERGE (e)-[:`{DCTERMS_REFERENCES}`]->(t)",
        params,
    )


def _raise_swap_failure(request: VersionSwapRequest) -> None:
    """Re-read the entity to determine the CAS failure reason and raise."""
    try:
        current = _read_versioned_state(request.entity_id)
    except VersionedEntityError:
        # Entity was deleted between read and swap
        raise VersionedEntityError(
            f"entity not found: {request.entity_id}")

    if current.status == "deprecated":
        raise VersionedEntityError(
            f"entity is deprecated: {request.entity_id}. "
            f"Set status='active' (with expected_version=<current_version>) before creating a new version.")

    # Explicit non-active, non-deprecated lifecycle state (e.g. a Decision
    # that is upheld/revised/superseded). The first-version guard admits only
    # absent-or-active status, so such an entity cannot be versioned until it
    # is reactivated. (Normal swaps admit absent-or-active too.)
    # Report the real reason, not a spurious version_conflict.
    if current.status not in ("active", "none"):
        raise VersionedEntityError(
            f"entity status is '{current.status}', not active: "
            f"{request.entity_id}. Set status='active' (with expected_version=<current_version>) before creating a "
            f"new version.")

    # First-version race: expected 0 but now v/1 exists (check before
    # general mismatch — the general check would also catch this but
    # with a less specific error message)
    if request.expected_version == 0 and current.version > 0:
        raise VersionConflict(
            entity_id=request.entity_id,
            expected=0,
            actual=current.version,
            detail="concurrent first-version creation",
        )

    if current.version != request.expected_version:
        raise VersionConflict(
            entity_id=request.entity_id,
            expected=request.expected_version,
            actual=current.version,
            detail="concurrent body update",
        )

    # Fallback: unknown reason. With status now reported honestly (absent =
    # "none", which both swap guards permit) and the version checks
    # above, reaching here means the graph state changed in a way we could not
    # classify — surface it rather than masking it as a plain conflict.
    raise VersionConflict(
        entity_id=request.entity_id,
        expected=request.expected_version,
        actual=current.version,
        detail=f"CAS guard failed (status={current.status}, "
               f"version={current.version})",
    )


def _raise_metadata_failure(request: MetadataUpdateRequest) -> None:
    """Re-read the entity to determine metadata CAS failure reason."""
    try:
        current = _read_versioned_state(request.entity_id)
    except VersionedEntityError:
        raise VersionedEntityError(
            f"entity not found: {request.entity_id}")

    if current.version != request.expected_version:
        # First check first-version race (more specific)
        if request.expected_version == 0 and current.version > 0:
            raise VersionConflict(
                entity_id=request.entity_id,
                expected=0,
                actual=current.version,
                detail="concurrent promotion during metadata write",
            )
        raise VersionConflict(
            entity_id=request.entity_id,
            expected=request.expected_version,
            actual=current.version,
            detail="concurrent body update during metadata write",
        )

    raise VersionConflict(
        entity_id=request.entity_id,
        expected=request.expected_version,
        actual=current.version,
        detail="CAS guard failed during metadata update (unknown reason)",
    )
