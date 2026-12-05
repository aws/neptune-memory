# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""NeptuneMemory vocabulary constants — IRIs for all prefixes, labels, edges, and properties.

Single source of truth. Imported by server.py, bootstrap.py, harness.py, and tests.
Names are grouped by vocabulary prefix: {VOCAB}_{LOCALNAME}.
"""

# ── Namespace prefixes ──────────────────────────────────────────────────

MEMORY  = "http://aws.amazon.com/neptune/memory/vocab#"
DCTERMS = "http://purl.org/dc/terms/"
RDFS    = "http://www.w3.org/2000/01/rdf-schema#"
SKOS    = "http://www.w3.org/2004/02/skos/core#"
SCHEMA  = "https://schema.org/"
OA      = "http://www.w3.org/ns/oa#"
PROV    = "http://www.w3.org/ns/prov#"
IBIS    = "https://vocab.methodandstructure.com/ibis#"
IANA    = "http://www.iana.org/assignments/relation/"
ORG     = "http://www.w3.org/ns/org#"
AS      = "https://www.w3.org/ns/activitystreams#"
XSD     = "http://www.w3.org/2001/XMLSchema#"

# ── IBIS ────────────────────────────────────────────────────────────────

IBIS_ISSUE        = f"{IBIS}Issue"
IBIS_POSITION     = f"{IBIS}Position"
IBIS_ARGUMENT     = f"{IBIS}Argument"
IBIS_RESPONDS_TO  = f"{IBIS}responds-to"
IBIS_SUPPORTS     = f"{IBIS}supports"
IBIS_OPPOSES      = f"{IBIS}opposes"
IBIS_SPECIALIZES  = f"{IBIS}specializes"

# ── SKOS ────────────────────────────────────────────────────────────────

SKOS_CONCEPT       = f"{SKOS}Concept"
SKOS_CONCEPT_SCHEME = f"{SKOS}ConceptScheme"
SKOS_NARROWER      = f"{SKOS}narrower"
SKOS_IN_SCHEME     = f"{SKOS}inScheme"
SKOS_PREF_LABEL    = f"{SKOS}prefLabel"
SKOS_ALT_LABEL     = f"{SKOS}altLabel"

# ── Dublin Core ─────────────────────────────────────────────────────────

DCTERMS_DESC       = f"{DCTERMS}description"
DCTERMS_TITLE      = f"{DCTERMS}title"
DCTERMS_CREATED    = f"{DCTERMS}created"
DCTERMS_MODIFIED   = f"{DCTERMS}modified"
DCTERMS_SOURCE     = f"{DCTERMS}source"
DCTERMS_FORMAT     = f"{DCTERMS}format"
DCTERMS_ABSTRACT   = f"{DCTERMS}abstract"
DCTERMS_CREATOR    = f"{DCTERMS}creator"
DCTERMS_IS_PART_OF = f"{DCTERMS}isPartOf"
DCTERMS_REQUIRES   = f"{DCTERMS}requires"
#: The subject cites or points to the object (DCMI): e.g. a Slack message
#: Resource -> the ticket it names, a Task -> the Resource it needs, and
#: Backfill v2's cross-source links between units (a pull request -> its merge
#: commit, a commit -> its pull request, a pull request -> the issues it closes).
DCTERMS_REFERENCES = f"{DCTERMS}references"
DCTERMS_SUBJECT    = f"{DCTERMS}subject"

# ── RDFS ────────────────────────────────────────────────────────────────

RDFS_LABEL         = f"{RDFS}label"

# ── PROV-O ──────────────────────────────────────────────────────────────

PROV_GENERATED_BY  = f"{PROV}wasGeneratedBy"
PROV_DERIVED_FROM  = f"{PROV}wasDerivedFrom"
PROV_INFLUENCED_BY = f"{PROV}wasInfluencedBy"
PROV_ATTRIBUTED_TO = f"{PROV}wasAttributedTo"
PROV_ACTED_ON_BEHALF = f"{PROV}actedOnBehalfOf"
PROV_USED          = f"{PROV}used"  # Episode → injected steering entity; AgentRun → versions/snapshot
PROV_WAS_ASSOCIATED_WITH = f"{PROV}wasAssociatedWith"  # AgentRun → SoftwareAgent / Person
PROV_WAS_INFORMED_BY     = f"{PROV}wasInformedBy"      # AgentRun → the run it replaced
PROV_STARTED_AT    = f"{PROV}startedAtTime"
PROV_ENDED_AT      = f"{PROV}endedAtTime"             # absent while a run is open

# PROV-O node types
PROV_PERSON         = f"{PROV}Person"
PROV_SOFTWARE_AGENT = f"{PROV}SoftwareAgent"
PROV_ACTIVITY       = f"{PROV}Activity"
PROV_ENTITY         = f"{PROV}Entity"

# ── Schema.org ──────────────────────────────────────────────────────────

SCHEMA_RATING      = f"{SCHEMA}ratingValue"
SCHEMA_BEST_RATING = f"{SCHEMA}bestRating"
SCHEMA_NAME        = f"{SCHEMA}name"

# ── Web Annotation (OA) ────────────────────────────────────────────────

OA_ANNOTATION      = f"{OA}Annotation"
OA_HAS_TARGET      = f"{OA}hasTarget"
OA_BODY_VALUE      = f"{OA}bodyValue"

# ── W3C Organization Ontology ───────────────────────────────────────────

ORG_ORGANIZATION    = f"{ORG}Organization"
ORG_HAS_MEMBER      = f"{ORG}hasMember"        # Organization → Agent; inverse org:memberOf never asserted (like skos:broader)
ORG_SUB_ORG_OF      = f"{ORG}subOrganizationOf" # child Organization → parent Organization

# ── W3C ActivityStreams ──────────────────────────────────────────────────

AS_AUDIENCE         = f"{AS}audience"

# ── IANA Link Relations ─────────────────────────────────────────────────

IANA_LATEST_VER    = f"{IANA}latest-version"
IANA_PRED_VER      = f"{IANA}predecessor-version"
IANA_VER_HISTORY   = f"{IANA}version-history"

# ── NeptuneMemory domain vocabulary ─────────────────────────────────────

# Node labels
MEMORY_GRAPH_VERSION  = f"{MEMORY}GraphVersion"
MEMORY_SESSION        = f"{MEMORY}Session"
MEMORY_INTERACTION    = f"{MEMORY}Interaction"
MEMORY_EVIDENCE       = f"{MEMORY}Evidence"
MEMORY_CONSTRAINT     = f"{MEMORY}Constraint"
MEMORY_CONSTRAINT_VER = f"{MEMORY}ConstraintVersion"
MEMORY_EPISODE        = f"{MEMORY}Episode"
MEMORY_DECISION       = f"{MEMORY}Decision"
MEMORY_DECISION_VER   = f"{MEMORY}DecisionVersion"
MEMORY_PROCEDURE      = f"{MEMORY}Procedure"
MEMORY_PROC_VER       = f"{MEMORY}ProcedureVersion"
MEMORY_RESOURCE       = f"{MEMORY}Resource"
MEMORY_RESOURCE_VER   = f"{MEMORY}ResourceVersion"
MEMORY_TOOL_ACTION    = f"{MEMORY}ToolAction"
MEMORY_TASK           = f"{MEMORY}Task"
MEMORY_BUG            = f"{MEMORY}Bug"
MEMORY_PROJECT        = f"{MEMORY}Project"
MEMORY_WORKSPACE      = f"{MEMORY}Workspace"
MEMORY_FEATURE        = f"{MEMORY}Feature"
MEMORY_COMPONENT      = f"{MEMORY}Component"
MEMORY_FOCUS          = f"{MEMORY}Focus"
MEMORY_SCOPE_TYPE     = f"{MEMORY}Scope"       # abstract root for scope hierarchy
MEMORY_INITIATIVE     = f"{MEMORY}Initiative"
MEMORY_EPIC           = f"{MEMORY}Epic"
MEMORY_SPRINT         = f"{MEMORY}Sprint"
MEMORY_MILESTONE      = f"{MEMORY}Milestone"
MEMORY_ROOM           = f"{MEMORY}Room"

# Agent runs: one stretch of work by one agent in one scope (AgentAssume /
# SetModel open them, AgentRelease closes them). AgentRun is a prov:Activity;
# the version/snapshot nodes are prov:Entity records of what the run used.
MEMORY_AGENT_RUN      = f"{MEMORY}AgentRun"
MEMORY_HARNESS_VERSION = f"{MEMORY}HarnessVersion"
MEMORY_MODEL_VERSION  = f"{MEMORY}ModelVersion"
MEMORY_SCOPE_CONTEXT_SNAPSHOT = f"{MEMORY}ScopeContextSnapshot"
MEMORY_PARENT_RUN     = f"{MEMORY}parentRun"          # subagent run → parent run
MEMORY_SURFACE_FINGERPRINT = f"{MEMORY}surfaceFingerprint"
MEMORY_VERSION        = f"{MEMORY}version"
MEMORY_CONTEXT_FINGERPRINT = f"{MEMORY}contextFingerprint"
#: Source registry entry — one node per ingestible stream. rdfs:subClassOf
#: memory:Resource in the type hierarchy (bootstrapped at setup). Subclass in
#: the hierarchy only: GraphSearch type filtering is exact-label with no
#: subclass closure, so query registry nodes by THIS label, never via
#: memory:Resource. Canonical creation is CreateEntity with the single
#: memory:SourceRegistration label; the subtype label keeps the registry
#: read label-scoped and its property set closed.
MEMORY_SOURCE_REGISTRATION = f"{MEMORY}SourceRegistration"

# Canonical scope kind → type IRI table. Single source of truth shared by
# the server tools (ScopeCreate/ScopeList) and CLIs (--list-scopes) — add
# new scope kinds HERE so every consumer picks them up.
SCOPE_KIND_LABELS = {
    "workspace": MEMORY_WORKSPACE, "project": MEMORY_PROJECT,
    "feature": MEMORY_FEATURE, "component": MEMORY_COMPONENT,
    "focus": MEMORY_FOCUS, "initiative": MEMORY_INITIATIVE,
    "epic": MEMORY_EPIC, "sprint": MEMORY_SPRINT,
    "milestone": MEMORY_MILESTONE,
}

# Edge types
MEMORY_GROUNDS        = f"{MEMORY}grounds"
MEMORY_BACKS          = f"{MEMORY}backs"
MEMORY_STATUS         = f"{MEMORY}status"
MEMORY_IMPLEMENTS     = f"{MEMORY}implements"
MEMORY_PRECEDED_BY    = f"{MEMORY}precededBy"
MEMORY_CHAIN_HEAD     = f"{MEMORY}chainHead"
MEMORY_RATIONALE_IN   = f"{MEMORY}rationaleIn"
MEMORY_OVERRIDES      = f"{MEMORY}overrides"
RDFS_SUB_CLASS_OF     = f"{RDFS}subClassOf"

# Schema version — single source of truth for bootstrap and runtime check
# Naming: GV-{NNN}-{description} where NNN matches migration file prefix
MEMORY_GRAPH_VERSION_ID = f"{MEMORY}GV-001-v1-to-v2"
#: Active alongside GV-001 on a graph whose vectors are not the default model's.
#: Servers without embedding providers require exactly GV-001, so they refuse
#: such a graph with a version error instead of embedding with the wrong model.
MEMORY_GRAPH_VERSION_EMBEDDINGS_ID = f"{MEMORY}GV-002-embedding-providers"

# Embedding model — stored on GraphVersion node at bootstrap, read at runtime
MEMORY_EMBEDDING_MODEL = f"{MEMORY}embeddingModel"
MEMORY_EMBEDDING_STATE = f"{MEMORY}embeddingState"    # "ready" once the vector space is set
MEMORY_EMBEDDING_CONFIG = f"{MEMORY}embeddingConfig"  # the provider configuration JSON
DEFAULT_EMBEDDING_MODEL = "amazon.titan-embed-text-v2:0"

# Properties
MEMORY_CLAIM          = f"{MEMORY}claim"
MEMORY_WARRANT        = f"{MEMORY}warrant"
MEMORY_REBUTTAL       = f"{MEMORY}rebuttal"
MEMORY_QUESTION       = f"{MEMORY}question"
MEMORY_ANSWER         = f"{MEMORY}answer"
MEMORY_OUTCOME        = f"{MEMORY}outcome"

MEMORY_PRIORITY       = f"{MEMORY}priority"
MEMORY_MODEL          = f"{MEMORY}model"  # Task: kiro-cli model ID for the worker (optional)
MEMORY_AGENT_RESP     = f"{MEMORY}agentResponse"
MEMORY_AGENT_RESP_URI = f"{MEMORY}agentResponseUri"
MEMORY_SESSION_ID     = f"{MEMORY}session_id"
MEMORY_CWD_SLUG       = f"{MEMORY}cwd_slug"
MEMORY_SCOPE_ID       = f"{MEMORY}scope_id"  # denormalized for local JSONL (canonical: dcterms:isPartOf edge)
MEMORY_SEQ            = f"{MEMORY}seq"
MEMORY_BODY           = f"{MEMORY}body"
MEMORY_EXECUTABLE     = f"{MEMORY}executable"
MEMORY_VERIFIABLE     = f"{MEMORY}verifiable"
MEMORY_SCOPE          = f"{MEMORY}scope"

MEMORY_URI            = f"{MEMORY}uri"
MEMORY_ASSIGNED_TO    = f"{MEMORY}assigned_to"
MEMORY_CONTEXT_SCOPE  = f"{MEMORY}contextScope"
MEMORY_LOGIN          = f"{MEMORY}login"
MEMORY_APPROVED_BY    = f"{MEMORY}approvedBy"
MEMORY_TOOLS_USED     = f"{MEMORY}tools_used"
MEMORY_FILES_MOD      = f"{MEMORY}files_modified"
MEMORY_CONTEXT        = f"{MEMORY}context"
MEMORY_RELEVANCE      = f"{MEMORY}relevance"
MEMORY_STORAGE        = f"{MEMORY}storage"
MEMORY_STANCE         = f"{MEMORY}stance"
MEMORY_VERIF_METH     = f"{MEMORY}verification_method"
MEMORY_WRITER_NONCE   = f"{MEMORY}writerNonce"
MEMORY_QUALIFIER      = f"{MEMORY}qualifier"
MEMORY_VALID_FROM     = f"{MEMORY}validFrom"
MEMORY_VALID_UNTIL    = f"{MEMORY}validUntil"

# ── Response-only properties (not stored, used in JSON-LD @context) ─────

MEMORY_INTERACTION_REF = f"{MEMORY}interaction"     # lowercase — distinct from MEMORY_INTERACTION (node type)
MEMORY_VERSION_ID      = f"{MEMORY}version_id"
MEMORY_PREV_VERSION_ID = f"{MEMORY}prev_version_id"
# Response-only: integer version a caller passes back as expected_version.
# 0 = not yet versioned.
MEMORY_CURRENT_VERSION = f"{MEMORY}current_version"
MEMORY_SCAFFOLD_ISSUE     = f"{MEMORY}scaffold_issue"
MEMORY_SCAFFOLD_POSITION  = f"{MEMORY}scaffold_position"
MEMORY_SCAFFOLD_ARGUMENT  = f"{MEMORY}scaffold_argument"
MEMORY_SCAFFOLD_EVIDENCE  = f"{MEMORY}scaffold_evidence"

# ── Source registry (memory:SourceRegistration) ────────────────────────
#
# One node per ingestible stream: what to fetch, whether it is enabled, and
# where the last run stopped. The type is rdfs:subClassOf memory:Resource.
# Live since June (as agent-written registry nodes), formalized here.

MEMORY_SOURCE_KEY     = f"{MEMORY}source_key"      # '<adapter>:<root_id>', the dedupe identity
MEMORY_WATERMARK      = f"{MEMORY}watermark"       # absent means "bootstrap me"
MEMORY_WATERMARK_KIND = f"{MEMORY}watermark_kind"
MEMORY_CHECKED_AT     = f"{MEMORY}checked_at"      # moves even when a source is quiet
MEMORY_ADAPTER        = f"{MEMORY}adapter"
MEMORY_ROOT_ID        = f"{MEMORY}root_id"
MEMORY_ENABLED        = f"{MEMORY}enabled"         # boolean; a string here is malformed
#: "builtin" marks a source the RUN AGENT fetches with its own builtin tools,
#: running MEMORY_FETCH_COMMAND verbatim under the daily-sync SOP's constraints.
#: The engine only enumerates such nodes; it never runs the command.
MEMORY_FETCH          = f"{MEMORY}fetch"
MEMORY_FETCH_COMMAND  = f"{MEMORY}fetch_command"   # one interview-vetted line, stored verbatim
#: sha256 (hex) of fetch_command at registration. Character-class checks
#: cannot detect a tampered command that stays within the class (a changed
#: repo name, an added ``| sh`` — pipes are legitimate shell the human
#: wrote); the hash detects ANY change since the human vetted it.
MEMORY_FETCH_CMD_SHA  = f"{MEMORY}fetch_command_sha256"
#: Source removal is additive: a retired source is disabled and tombstoned, never
#: deleted, so the knowledge already ingested from it keeps an owner. Also carried
#: by a Resource whose canonical URL moved, for the same reason.
MEMORY_FORMER_SOURCE  = f"{MEMORY}formerSource"
#: A document service may serve one document under several URLs, so the
#: Resource dedup key
#: is this id, not dcterms:source.
MEMORY_DESIGN_ID      = f"{MEMORY}designId"

# ── Procedure pinning (no pin node) ─────────────────────────────────────
#
# A generated project runs its OWN procedure, rendered from a committed
# template. There is no pin node: the Procedure carries memory:project_key
# and dcterms:isPartOf → the project scope; the ProcedureVersion carries the
# template digest/version, so drift is detectable; the act of pinning is a
# DecisionRecord. Re-pinning is a deliberate human act.

MEMORY_PROJECT_KEY   = f"{MEMORY}project_key"      # on the Procedure node
MEMORY_TEMPLATE      = f"{MEMORY}template"
MEMORY_TEMPLATE_DIG  = f"{MEMORY}template_digest"
MEMORY_TEMPLATE_VER  = f"{MEMORY}template_version"

# ── SKOS facet scheme IRIs ──────────────────────────────────────────────

FACET_DOMAIN    = f"{MEMORY}facet-domain"
FACET_TASK_TYPE = f"{MEMORY}facet-task-type"
FACET_LIFECYCLE = f"{MEMORY}facet-lifecycle"

# ── Status concept IRIs (SKOS controlled vocabulary) ────────────────────

STATUS_OPEN       = f"{MEMORY}status-open"
STATUS_RESOLVED   = f"{MEMORY}status-resolved"
STATUS_SUPERSEDED = f"{MEMORY}status-superseded"

STATUS_EXPLORING  = f"{MEMORY}status-exploring"
STATUS_ADOPTED    = f"{MEMORY}status-adopted"
STATUS_REJECTED   = f"{MEMORY}status-rejected"

STATUS_ACTIVE     = f"{MEMORY}status-active"
STATUS_UPHELD     = f"{MEMORY}status-upheld"
STATUS_REVISED    = f"{MEMORY}status-revised"
STATUS_DEPRECATED = f"{MEMORY}status-deprecated"

STATUS_BACKLOG    = f"{MEMORY}status-backlog"
STATUS_READY      = f"{MEMORY}status-ready"
STATUS_BLOCKED    = f"{MEMORY}status-blocked"
STATUS_DONE       = f"{MEMORY}status-done"
STATUS_FAILED     = f"{MEMORY}status-failed"

# Async worker properties
MEMORY_CLAIMED_AT       = f"{MEMORY}claimed_at"
MEMORY_COMPLETED_AT     = f"{MEMORY}completed_at"
MEMORY_SUBMITTED_AT     = f"{MEMORY}submitted_at"
MEMORY_DISPATCH_GEN     = f"{MEMORY}dispatch_gen"     # Submit generation (int); names pending/<iri>.g<n>
MEMORY_CLAIMED_GEN      = f"{MEMORY}claimed_gen"      # generation the last Claim consumed (int; absent = never)
MEMORY_DISPATCHED_BY    = f"{MEMORY}dispatchedBy"     # Task → Session dispatch provenance
MEMORY_SIGNAL           = f"{MEMORY}signal"           # SteeringFeedback signal (response-only)

# CX Relevance counters (graph-native, per-entity)
MEMORY_INJECTION_COUNT    = f"{MEMORY}injectionCount"
MEMORY_LAST_INJECTED_AT   = f"{MEMORY}lastInjectedAt"
MEMORY_ENFORCEMENT_COUNT  = f"{MEMORY}enforcementCount"
MEMORY_LAST_ENFORCED_AT   = f"{MEMORY}lastEnforcedAt"
MEMORY_EXECUTION_COUNT    = f"{MEMORY}executionCount"
MEMORY_FETCH_COUNT        = f"{MEMORY}fetchCount"

# Max characters of text sent to the embedding model per call (Titan V2).
# graph._embed and hook-side steering queries share this one bound.
EMBED_INPUT_MAX_CHARS = 8000

# ── MeaCulpa (agent self-reported faults) ──

MEMORY_MEACULPA           = f"{MEMORY}MeaCulpa"           # rdfs:subClassOf oa:Annotation
MEMORY_REPORTED_SEVERITY  = f"{MEMORY}reportedSeverity"   # MeaCulpa → severity concept (caller's rating)
MEMORY_ASSESSED_SEVERITY  = f"{MEMORY}assessedSeverity"   # RCA Issue → severity concept (rubric rating)
MEMORY_CITED_EPISODES     = f"{MEMORY}citedEpisodes"      # MeaCulpa: JSON [{id, summary, stored}]; local ids are literals
MEMORY_PRIOR_EPISODE      = f"{MEMORY}priorEpisode"       # MeaCulpa: caller session's latest local episode id (literal)
MEMORY_FILED_ON_HOST      = f"{MEMORY}filedOnHost"        # MeaCulpa: host the filing was made on (RCA host pin)
FACET_MEACULPA_SEVERITY     = f"{MEMORY}facet-meaculpa-severity"
FACET_MEACULPA_FAILURE_MODE = f"{MEMORY}facet-meaculpa-failure-mode"
FACET_MEACULPA_CONDITIONS   = f"{MEMORY}facet-meaculpa-conditions"
FACET_MEACULPA_OUTCOME      = f"{MEMORY}facet-meaculpa-outcome"

# Scheme → ordered concept labels. Concept IRIs are vocabulary terms:
# {MEMORY}{scheme local name minus "facet-"}-{slug(label)}. S1 is the most
# severe; the order is documented, not stored.
MEACULPA_SCHEMES = {
    FACET_MEACULPA_SEVERITY: (
        "S1 Critical", "S2 High", "S3 Medium", "S4 Low", "S5 Informational"),
    FACET_MEACULPA_FAILURE_MODE: (
        "execution slip", "lapse", "wrong model or frame", "violation",
        "metacognitive failure", "fabrication", "sycophancy", "shortcutting", "loop"),
    FACET_MEACULPA_CONDITIONS: (
        "context loss", "steering gap", "conflicting or ambiguous instructions",
        "misleading tool output", "coordination", "environment fault"),
    FACET_MEACULPA_OUTCOME: (
        "drift", "scope creep", "wrong artifact", "unverified claim shipped",
        "repeat of a corrected mistake"),
}


def meaculpa_concept_iri(scheme_iri, label):
    """Vocabulary IRI of a MeaCulpa taxonomy concept (merge-safe)."""
    stem = scheme_iri[len(MEMORY):].replace("facet-", "", 1)
    slug = "-".join(label.lower().split())
    if scheme_iri == FACET_MEACULPA_SEVERITY:
        slug = label.split()[0].lower()          # s1 .. s5
    return f"{MEMORY}{stem}-{slug}"


# The /__MCA system scope: a workspace scope with the deterministic id that
# ScopeCreate(ensure=True) derives from (kind, name).
MCA_SCOPE_NAME = "__MCA"
MCA_SCOPE_KIND = "workspace"


def mca_scope_local():
    import hashlib
    return "S-" + hashlib.md5(
        f"{MCA_SCOPE_KIND}\x1f{MCA_SCOPE_NAME}".encode()).hexdigest()[:12]
