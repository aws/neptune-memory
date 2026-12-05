# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Closed-world IA schema for JSON-LD validation.

Types with entries in _PROPS have property constraints enforced when
validate=True.  Unknown types are accepted (open-world) — no property
validation is applied.  validate=False is the only escape hatch for
known types.
"""

from neptune_memory.vocab import *

# ── Properties allowed per type ─────────────────────────────────────────────
# Keys are full IRIs.  _COMMON is merged into every type.

_COMMON = frozenset({
    DCTERMS_CREATED, DCTERMS_MODIFIED, DCTERMS_DESC, RDFS_LABEL,
})

_PROPS = {
    IBIS_ISSUE:       frozenset(),
    IBIS_POSITION:    frozenset(),
    IBIS_ARGUMENT:    frozenset({
        MEMORY_CLAIM, MEMORY_WARRANT, MEMORY_QUALIFIER, MEMORY_REBUTTAL,
    }),
    MEMORY_EPISODE:   frozenset({
        DCTERMS_DESC, DCTERMS_ABSTRACT, DCTERMS_SOURCE,
        MEMORY_AGENT_RESP, MEMORY_AGENT_RESP_URI,
        MEMORY_TOOLS_USED, MEMORY_FILES_MOD,
        MEMORY_SESSION_ID, MEMORY_CWD_SLUG, MEMORY_SCOPE_ID,
    }),
    MEMORY_DECISION:  frozenset({
        MEMORY_QUESTION, MEMORY_ANSWER, MEMORY_OUTCOME,
        MEMORY_APPROVED_BY, MEMORY_CONTEXT,
    }),
    MEMORY_PROCEDURE: frozenset({
        DCTERMS_TITLE, DCTERMS_ABSTRACT,
        # A project's own sync procedure carries its project slug — the
        # pin without a pin node: procedure + isPartOf scope + this key.
        MEMORY_PROJECT_KEY,
    }),
    MEMORY_PROC_VER:  frozenset({
        DCTERMS_TITLE, DCTERMS_SOURCE, DCTERMS_FORMAT, DCTERMS_CREATOR,
        MEMORY_BODY, MEMORY_EXECUTABLE, MEMORY_SEQ,
        MEMORY_VALID_FROM, MEMORY_VALID_UNTIL,
        # A version rendered from a committed template records which template it
        # came from. Closed-world, so without these three a ProcedureUpdate that
        # carries them is rejected.
        MEMORY_TEMPLATE, MEMORY_TEMPLATE_DIG, MEMORY_TEMPLATE_VER,
        MEMORY_WRITER_NONCE,  # engine-written on v/1 (see below)
    }),
    MEMORY_RESOURCE:  frozenset({
        DCTERMS_TITLE, DCTERMS_DESC, DCTERMS_SOURCE, DCTERMS_CREATOR,
        DCTERMS_FORMAT, MEMORY_URI,
        # A sync dedups a document served under several URLs on designId, and preserves
        # a superseded URL instead of overwriting it. Both are writes the pinned
        # procedure instructs; closed-world, so unlisted means rejected.
        MEMORY_DESIGN_ID, MEMORY_FORMER_SOURCE,
    }),
    MEMORY_TOOL_ACTION:  frozenset({
        DCTERMS_TITLE, DCTERMS_SOURCE, DCTERMS_CREATOR,
        DCTERMS_FORMAT, MEMORY_SEQ,
    }),
    MEMORY_RESOURCE_VER:  frozenset({
        DCTERMS_SOURCE, DCTERMS_FORMAT, DCTERMS_CREATOR,
        MEMORY_BODY, MEMORY_SEQ,
        MEMORY_VALID_FROM, MEMORY_VALID_UNTIL,
        MEMORY_WRITER_NONCE,  # engine-written on v/1 (see below)
    }),
    # Constraint/Decision version nodes (lazy VE engine). Body
    # content lives on the version; the concept keeps a synced copy for search.
    # MEMORY_WRITER_NONCE is set by _first_version's ON CREATE SET on v/1 of
    # ALL four version types (MERGE-race detector). It is listed so the
    # schema describes what the engine actually writes (audits/exports);
    # agents cannot set it because CreateEntity refuses every version type.
    MEMORY_CONSTRAINT_VER:  frozenset({
        DCTERMS_DESC, MEMORY_VERIFIABLE, MEMORY_VERIF_METH, MEMORY_SEQ,
        DCTERMS_CREATED, MEMORY_VALID_FROM, MEMORY_VALID_UNTIL,
        MEMORY_WRITER_NONCE,
    }),
    MEMORY_DECISION_VER:  frozenset({
        MEMORY_QUESTION, MEMORY_ANSWER, MEMORY_SEQ,
        DCTERMS_CREATED, MEMORY_VALID_FROM, MEMORY_VALID_UNTIL,
        MEMORY_WRITER_NONCE,
    }),
    MEMORY_TASK:      frozenset({
        DCTERMS_TITLE, DCTERMS_DESC,
        MEMORY_PRIORITY, MEMORY_OUTCOME, MEMORY_MODEL,
        MEMORY_CLAIMED_AT, MEMORY_COMPLETED_AT, MEMORY_SUBMITTED_AT, MEMORY_DISPATCH_GEN,
        MEMORY_CLAIMED_GEN,
    }),
    MEMORY_BUG:       frozenset({
        DCTERMS_TITLE, DCTERMS_DESC,
        MEMORY_PRIORITY, MEMORY_OUTCOME, MEMORY_MODEL,
        MEMORY_CLAIMED_AT, MEMORY_COMPLETED_AT, MEMORY_SUBMITTED_AT, MEMORY_DISPATCH_GEN,
        MEMORY_CLAIMED_GEN,
    }),
    MEMORY_EVIDENCE:  frozenset({
        DCTERMS_DESC, DCTERMS_SOURCE,
        MEMORY_URI, MEMORY_RELEVANCE,
    }),
    MEMORY_CONSTRAINT: frozenset({
        DCTERMS_DESC, MEMORY_VERIFIABLE, MEMORY_VERIF_METH,
    }),
    OA_ANNOTATION:    frozenset({
        OA_BODY_VALUE, SCHEMA_RATING, SCHEMA_BEST_RATING, DCTERMS_CREATOR,
        MEMORY_CONTEXT,
    }),
    # Agent self-reported fault (rdfs:subClassOf oa:Annotation). Not
    # versioned; only the filer writes it.
    MEMORY_MEACULPA:  frozenset({OA_BODY_VALUE, MEMORY_CITED_EPISODES,
                                 MEMORY_PRIOR_EPISODE, MEMORY_FILED_ON_HOST}),
    # Source registry entry — rdfs:subClassOf memory:Resource. Carries every
    # plain-Resource property PLUS the per-stream registry fields, which are
    # allowlisted on the subtype ONLY so a cataloged document can never
    # silently carry a watermark. A node missing any required field is
    # MALFORMED to the registry read (a read-side rule, not a property
    # constraint). memory:fetch/"builtin" + memory:fetch_command mark a
    # builtin-fetched source: enumerated by registry-list, fetched by the run
    # agent itself.
    MEMORY_SOURCE_REGISTRATION: frozenset({
        DCTERMS_TITLE, DCTERMS_SOURCE, DCTERMS_CREATOR,
        DCTERMS_FORMAT, MEMORY_URI, MEMORY_DESIGN_ID,
        MEMORY_SOURCE_KEY, MEMORY_ADAPTER, MEMORY_ROOT_ID, MEMORY_ENABLED,
        MEMORY_WATERMARK, MEMORY_WATERMARK_KIND, MEMORY_CHECKED_AT,
        MEMORY_FETCH, MEMORY_FETCH_COMMAND, MEMORY_FETCH_CMD_SHA,
        MEMORY_FORMER_SOURCE,  # a retired source is tombstoned, never deleted
    }),
    MEMORY_AGENT_RUN: frozenset({
        PROV_STARTED_AT, PROV_ENDED_AT, MEMORY_SURFACE_FINGERPRINT,
    }),
    MEMORY_HARNESS_VERSION: frozenset({
        SCHEMA_NAME, MEMORY_VERSION, MEMORY_CONTEXT_FINGERPRINT,
    }),
    MEMORY_MODEL_VERSION: frozenset({SCHEMA_NAME, MEMORY_CONTEXT_FINGERPRINT}),
    MEMORY_SCOPE_CONTEXT_SNAPSHOT: frozenset({MEMORY_CONTEXT_FINGERPRINT}),
    MEMORY_SESSION:   frozenset(),  # Session props written by _next_interaction (bypasses validator)
    MEMORY_INTERACTION: frozenset({MEMORY_SESSION_ID, MEMORY_SEQ}),
    MEMORY_PROJECT:   frozenset({RDFS_LABEL}),
    MEMORY_WORKSPACE: frozenset({RDFS_LABEL}),
    MEMORY_FEATURE:   frozenset({RDFS_LABEL}),
    MEMORY_COMPONENT: frozenset({RDFS_LABEL}),
    MEMORY_FOCUS:     frozenset({RDFS_LABEL}),
    MEMORY_INITIATIVE: frozenset({RDFS_LABEL}),
    MEMORY_EPIC:      frozenset({RDFS_LABEL}),
    MEMORY_SPRINT:    frozenset({RDFS_LABEL}),
    MEMORY_MILESTONE: frozenset({RDFS_LABEL}),
    PROV_PERSON:      frozenset({SCHEMA_NAME, MEMORY_LOGIN}),
    PROV_SOFTWARE_AGENT: frozenset({SCHEMA_NAME}),
    ORG_ORGANIZATION: frozenset({SCHEMA_NAME}),
    MEMORY_ROOM:      frozenset({SCHEMA_NAME}),
    SKOS_CONCEPT:     frozenset({RDFS_LABEL, SKOS_PREF_LABEL, SKOS_ALT_LABEL}),
    SKOS_CONCEPT_SCHEME: frozenset({RDFS_LABEL, DCTERMS_TITLE}),
    MEMORY_GRAPH_VERSION: frozenset({"status"}),  # bare "status" by design — GraphVersion is infrastructure, not IA
}

def allowed_properties(type_iri):
    """Return frozenset of allowed property IRIs for a type, or None if unknown."""
    specific = _PROPS.get(type_iri)
    if specific is None:
        return None
    return _COMMON | specific

# ── Edge constraints (predicate → allowed domain/range) ─────────────────────
# domain/range are frozensets of type IRIs.  None means "any".

EDGE_SCHEMA = {
    IBIS_RESPONDS_TO:  (frozenset({IBIS_POSITION}), frozenset({IBIS_ISSUE})),
    IBIS_SUPPORTS:     (frozenset({IBIS_ARGUMENT}), frozenset({IBIS_POSITION, IBIS_ARGUMENT})),
    IBIS_OPPOSES:      (frozenset({IBIS_ARGUMENT}), frozenset({IBIS_POSITION, IBIS_ARGUMENT})),
    IBIS_SPECIALIZES:  (frozenset({IBIS_ISSUE}),    frozenset({IBIS_ISSUE})),
    MEMORY_GROUNDS:    (frozenset({MEMORY_EVIDENCE}), frozenset({IBIS_ARGUMENT})),
    MEMORY_BACKS:      (frozenset({MEMORY_EVIDENCE}), frozenset({IBIS_ARGUMENT})),
    PROV_GENERATED_BY: (None, frozenset({MEMORY_INTERACTION})),
    PROV_DERIVED_FROM: (None, None),
    # Metadata-update provenance stamp: concept --modified by--> Interaction.
    # Created atomically with the metadata SET in txn 1; the
    # read-back keys on it (immutable), never on latest-version.
    PROV_INFLUENCED_BY: (None, frozenset({MEMORY_INTERACTION})),
    # What the hooks injected into a turn (steering rules, constraints, MCA
    # reflections): Episode --used--> entity. Written by hooks/stop.
    PROV_USED: (frozenset({MEMORY_EPISODE, MEMORY_AGENT_RUN}),
                frozenset({MEMORY_RESOURCE, MEMORY_CONSTRAINT, IBIS_ISSUE, MEMORY_DECISION,
                           MEMORY_HARNESS_VERSION, MEMORY_MODEL_VERSION,
                           MEMORY_SCOPE_CONTEXT_SNAPSHOT})),
    PROV_WAS_ASSOCIATED_WITH: (frozenset({MEMORY_AGENT_RUN}),
                               frozenset({PROV_SOFTWARE_AGENT, PROV_PERSON})),
    PROV_WAS_INFORMED_BY: (frozenset({MEMORY_AGENT_RUN}), frozenset({MEMORY_AGENT_RUN})),
    MEMORY_PARENT_RUN: (frozenset({MEMORY_AGENT_RUN}), frozenset({MEMORY_AGENT_RUN})),
    DCTERMS_IS_PART_OF: (None, None),
    DCTERMS_REQUIRES:  (frozenset({MEMORY_TASK, MEMORY_BUG}), frozenset({MEMORY_TASK, MEMORY_BUG, MEMORY_RESOURCE, MEMORY_CONSTRAINT})),
    DCTERMS_SUBJECT:   (None, frozenset({SKOS_CONCEPT, IBIS_ISSUE})),
    # The subject cites or points to the object (DCMI "references"). Live
    # graphs already hold Resource -> Resource (Slack message -> ticket) and
    # Task -> Resource/Decision/Issue edges; Backfill v2's cross-source links
    # (ResourceUpdate references) are Resource -> Resource.
    DCTERMS_REFERENCES: (frozenset({MEMORY_RESOURCE, MEMORY_TASK, MEMORY_BUG}), None),
    OA_HAS_TARGET:     (frozenset({OA_ANNOTATION, MEMORY_MEACULPA}), None),
    # MeaCulpa severities: the filer's rating on the filing, the RCA's on its Issue.
    MEMORY_REPORTED_SEVERITY: (frozenset({MEMORY_MEACULPA}), frozenset({SKOS_CONCEPT})),
    MEMORY_ASSESSED_SEVERITY: (frozenset({IBIS_ISSUE}), frozenset({SKOS_CONCEPT})),
    IANA_LATEST_VER:   (frozenset({MEMORY_PROCEDURE, MEMORY_RESOURCE, MEMORY_CONSTRAINT, MEMORY_DECISION}), frozenset({MEMORY_PROC_VER, MEMORY_RESOURCE_VER, MEMORY_CONSTRAINT_VER, MEMORY_DECISION_VER})),
    IANA_PRED_VER:     (frozenset({MEMORY_PROC_VER, MEMORY_RESOURCE_VER, MEMORY_CONSTRAINT_VER, MEMORY_DECISION_VER}), frozenset({MEMORY_PROC_VER, MEMORY_RESOURCE_VER, MEMORY_CONSTRAINT_VER, MEMORY_DECISION_VER})),
    IANA_VER_HISTORY:  (frozenset({MEMORY_PROC_VER, MEMORY_RESOURCE_VER, MEMORY_CONSTRAINT_VER, MEMORY_DECISION_VER}), frozenset({MEMORY_PROCEDURE, MEMORY_RESOURCE, MEMORY_CONSTRAINT, MEMORY_DECISION})),
    SKOS_NARROWER:     (None, None),
    SKOS_IN_SCHEME:    (frozenset({SKOS_CONCEPT}), frozenset({SKOS_CONCEPT_SCHEME})),
    MEMORY_PRECEDED_BY:  (None, None),  # Temporal chain (newer → older), label-disambiguated
    MEMORY_CHAIN_HEAD:   (frozenset({MEMORY_SESSION, MEMORY_EPISODE, MEMORY_ROOM}), frozenset({MEMORY_EPISODE, MEMORY_TOOL_ACTION})),
    # NOTE: Intent is Session→Episode, Episode→ToolAction, or Room→Episode.
    # Set-intersection also admits Session→ToolAction — label-constrained
    # Cypher in the stop hook prevents this; _store_edge cannot distinguish.
    MEMORY_RATIONALE_IN: (frozenset({MEMORY_DECISION}), frozenset({IBIS_ISSUE})),
    MEMORY_OVERRIDES:    (frozenset({MEMORY_DECISION}), frozenset({MEMORY_CONSTRAINT})),
    MEMORY_IMPLEMENTS:   (frozenset({MEMORY_TASK, MEMORY_BUG}), frozenset({IBIS_ISSUE})),
    MEMORY_STATUS:       (None, frozenset({SKOS_CONCEPT})),
    PROV_ATTRIBUTED_TO:  (None, frozenset({PROV_PERSON, PROV_SOFTWARE_AGENT, ORG_ORGANIZATION})),
    AS_AUDIENCE:         (frozenset({MEMORY_EPISODE}), frozenset({MEMORY_ROOM})),
    PROV_ACTED_ON_BEHALF: (frozenset({PROV_PERSON, PROV_SOFTWARE_AGENT, ORG_ORGANIZATION}), frozenset({PROV_PERSON, ORG_ORGANIZATION})),
    ORG_HAS_MEMBER:      (frozenset({ORG_ORGANIZATION}), frozenset({PROV_PERSON, PROV_SOFTWARE_AGENT, ORG_ORGANIZATION})),
    ORG_SUB_ORG_OF:      (frozenset({ORG_ORGANIZATION}), frozenset({ORG_ORGANIZATION})),
    MEMORY_ASSIGNED_TO:  (frozenset({MEMORY_TASK, MEMORY_BUG}), frozenset({PROV_PERSON, PROV_SOFTWARE_AGENT})),
    MEMORY_DISPATCHED_BY: (frozenset({MEMORY_TASK, MEMORY_BUG}), frozenset({MEMORY_SESSION})),
    MEMORY_CONTEXT_SCOPE: (frozenset({MEMORY_PROJECT, MEMORY_WORKSPACE, MEMORY_FEATURE,
                                      MEMORY_COMPONENT, MEMORY_FOCUS, MEMORY_INITIATIVE,
                                      MEMORY_EPIC, MEMORY_SPRINT, MEMORY_MILESTONE}),
                           frozenset({MEMORY_PROJECT, MEMORY_WORKSPACE, MEMORY_FEATURE,
                                      MEMORY_COMPONENT, MEMORY_FOCUS, MEMORY_INITIATIVE,
                                      MEMORY_EPIC, MEMORY_SPRINT, MEMORY_MILESTONE})),
    RDFS_SUB_CLASS_OF:   (None, None),
}

KNOWN_EDGES = frozenset(EDGE_SCHEMA)

