# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# @steered SNARE-1 2026-09-23
"""NeptuneMemory graph infrastructure — Neptune client, JSON-LD core,
content safety, S3 tiering, embeddings, provenance.

Shared by server.py (MCP tools) and hooks. No MCP dependency.

Environment:
    NEPTUNE_ANALYTICS_ENDPOINT_URL  e.g. http://localhost:9100
    NEPTUNE_GRAPH_ID                e.g. g-example010
    NEPTUNE_MEMORY_S3_BUCKET        Override bucket (default: neptune-memory-{graph-id})
    NEPTUNE_MEMORY_AWS_PROFILE      Named AWS profile for credential isolation
    NEPTUNE_GRAPH_REGION            Graph's region (wins over AWS_DEFAULT_REGION)
    AWS_DEFAULT_REGION              e.g. us-east-1 (default when neither is set)

Credentials come from the boto3 default chain. The edition's credential
provider (neptune_memory.plugins.EditionContext: credential_hint,
refresh_credentials) supplies the fix hint for credential errors and any
in-process refresh; the public build uses the chain alone.
"""

import contextvars as _contextvars, json, os, random as _random, re as _re, threading, uuid, time
from datetime import datetime, timezone
from typing import Optional
from neptune_memory.vocab import *  # noqa: F403 — namespace constants

# ---------------------------------------------------------------------------
# Per-tool-call timing accumulator (thread-local, drained by _telemetry)
# ---------------------------------------------------------------------------
# FastMCP dispatches each tool call on a thread-pool thread. We accumulate
# sub-durations (Neptune, Bedrock, S3, episode-index) and Bedrock token
# counts in a threading.local(). The _telemetry decorator in server.py
# calls _drain_timing() after each tool call to harvest + reset.
_timing = threading.local()

def _reset_timing():
    """Save current accumulators to a stack and reset for a new tool call.

    Nested tool calls (e.g., ProcedureRun → ScopeCreate) push the outer
    call's accumulators onto a stack.  _drain_timing() pops and restores
    the outer accumulators so the outer call's own sub-durations survive.
    """
    stack = getattr(_timing, "_stack", None)
    if stack is None:
        _timing._stack = []
        stack = _timing._stack
    # Save current values (may be 0 for top-level call)
    saved = {}
    for key in _TIMING_KEYS:
        saved[key] = getattr(_timing, key, 0) or 0
    stack.append(saved)
    # Reset for the new (possibly nested) tool call
    for key in _TIMING_KEYS:
        setattr(_timing, key, 0)

def _drain_timing() -> dict:
    """Harvest accumulated sub-durations, reset, and restore outer frame."""
    result = {}
    for key in _TIMING_KEYS:
        val = getattr(_timing, key, 0) or 0
        if val:
            result[key] = val
    # Restore outer frame from stack (if any)
    stack = getattr(_timing, "_stack", None)
    if stack:
        saved = stack.pop()
        for key, val in saved.items():
            setattr(_timing, key, val)
    else:
        # Top-level — just zero out
        for key in _TIMING_KEYS:
            setattr(_timing, key, 0)
    return result


# Bedrock calls the server makes, by purpose. One tool call can make several
# (a tiered write embeds and summarises), each on its own model, so the
# tokens are kept per purpose with that purpose's model id, besides the
# bedrock_* totals: bedrock_{purpose}_model, _input_tokens, _output_tokens.
# Within one tool call a purpose is expected to use one model (the graph's
# embedding model, the summary model, NEPTUNE_MEMORY_PDF_MODEL). If a second
# model is seen for the same purpose, the model is recorded as
# BEDROCK_MIXED_MODELS: the counts are still summed but cannot be priced by
# one model, and the reader can tell rather than misprice them.
BEDROCK_PURPOSES = ("embed", "summary", "pdf")
BEDROCK_MIXED_MODELS = "mixed"
_TIMING_KEYS = (
    "neptune_ms", "neptune_count", "bedrock_ms",
    "bedrock_input_tokens", "bedrock_output_tokens",
    *(f"bedrock_{p}_{k}" for p in BEDROCK_PURPOSES
      for k in ("model", "input_tokens", "output_tokens")),
    "s3_ms", "index_ms",
)


def _tokens(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return 0
    return int(value)


def _record_bedrock_usage(purpose: str, model_id: str, input_tokens=0,
                          output_tokens=0, elapsed_ms: int = 0) -> None:
    """Add one Bedrock call to this tool call's telemetry. Never raises."""
    try:
        i, o = _tokens(input_tokens), _tokens(output_tokens)
        _timing.bedrock_input_tokens = (getattr(_timing, "bedrock_input_tokens", 0) or 0) + i
        _timing.bedrock_output_tokens = (getattr(_timing, "bedrock_output_tokens", 0) or 0) + o
        _timing.bedrock_ms = (getattr(_timing, "bedrock_ms", 0) or 0) + max(0, int(elapsed_ms))
        if purpose in BEDROCK_PURPOSES:
            pre = f"bedrock_{purpose}_"
            if model_id:
                model = str(model_id)[:128]
                seen = getattr(_timing, pre + "model", 0) or ""
                if seen and seen != model:
                    model = BEDROCK_MIXED_MODELS
                setattr(_timing, pre + "model", model)
            setattr(_timing, pre + "input_tokens", (getattr(_timing, pre + "input_tokens", 0) or 0) + i)
            setattr(_timing, pre + "output_tokens", (getattr(_timing, pre + "output_tokens", 0) or 0) + o)
    except Exception:
        pass

import contextlib as _contextlib


@_contextlib.contextmanager
def _timed_s3():
    """Accumulate elapsed wall time of an S3 call into ``_timing.s3_ms`` (F4).

    Wrap the client call AND any streamed ``Body.read()`` so the
    measured time covers the full transfer.  Exceptions from the body
    propagate unchanged; the accounting itself never raises.
    """
    t0 = time.monotonic()
    try:
        yield
    finally:
        try:
            _timing.s3_ms = (getattr(_timing, "s3_ms", 0) or 0) + \
                int(round((time.monotonic() - t0) * 1000))
        except Exception:
            pass


SERVER_VERSION = "2026.03.28T2259Z"


class GraphError(Exception):
    """Raised by graph write operations on validation or execution failure."""

# GraphVersion — schema evolution tracking
GV_ACTIVE   = "active"
GV_EXPAND   = "expand"
GV_CONTRACT = "contract"
GV_EOL      = "eol"

REQUIRED_GRAPH_VERSION = MEMORY_GRAPH_VERSION_ID  # from vocab.py (B8)
#: Version markers this server understands beside REQUIRED_GRAPH_VERSION.
#: They make older servers refuse the graph; this one ignores them here.
KNOWN_GRAPH_VERSION_MARKERS = frozenset({MEMORY_GRAPH_VERSION_EMBEDDINGS_ID})

# ---------------------------------------------------------------------------
# Configuration constants
# ---------------------------------------------------------------------------
S3_THRESHOLD = 4096          # bytes — content above this tiers to S3
from neptune_memory.vocab import EMBED_INPUT_MAX_CHARS  # noqa: E402  (one bound)
S3V_EMBED_LENGTH = EMBED_INPUT_MAX_CHARS  # S3Vectors embedding input
DEFAULT_SEARCH_LIMIT = 100   # default limit for GraphSearch when not specified

#: F1: a single wall-clock budget for the startup credential check. A
#: credential_process profile resolves credentials lazily, and the command
#: it runs can take minutes (the internal edition's helper waits up to 150 s
#: for a lock and its token tool) before the STS probe even runs. The server
#: must not block that
#: long before serving, so the whole probe runs under this one budget: on
#: timeout we log and serve (the per-call path still surfaces a real auth
#: failure). Override with NEPTUNE_STARTUP_CRED_BUDGET_SECS; 0 disables the
#: bound.
STARTUP_CREDENTIAL_BUDGET = 45.0

# ---------------------------------------------------------------------------
# SKOS facet and status lookups (constants from vocab.py)
# ---------------------------------------------------------------------------

_STATUS_MAP = {
    "open": STATUS_OPEN, "resolved": STATUS_RESOLVED, "superseded": STATUS_SUPERSEDED,
    "exploring": STATUS_EXPLORING, "adopted": STATUS_ADOPTED, "rejected": STATUS_REJECTED,
    "active": STATUS_ACTIVE, "upheld": STATUS_UPHELD, "revised": STATUS_REVISED,
    "deprecated": STATUS_DEPRECATED,
    "backlog": STATUS_BACKLOG, "ready": STATUS_READY,
    "blocked": STATUS_BLOCKED, "done": STATUS_DONE,
    "failed": STATUS_FAILED,
}

ISSUE_STATES    = {STATUS_OPEN, STATUS_RESOLVED, STATUS_SUPERSEDED}
POSITION_STATES = {STATUS_EXPLORING, STATUS_ADOPTED, STATUS_REJECTED}
TASK_STATES     = {STATUS_BACKLOG, STATUS_READY, STATUS_ACTIVE, STATUS_BLOCKED, STATUS_DONE, STATUS_SUPERSEDED,
                   STATUS_FAILED}
# Per-entity status domains for the versioned-entity tools. The engine's
# status edge is a controlled vocabulary (CN-022); without these a caller
# could write a Task/Position status Concept onto a Constraint/Decision.
# Mirror each tool's documented status set.
CONSTRAINT_STATES = {STATUS_ACTIVE, STATUS_DEPRECATED}
DECISION_STATES   = {STATUS_ACTIVE, STATUS_UPHELD, STATUS_REVISED, STATUS_SUPERSEDED}
PROCEDURE_STATES  = {STATUS_ACTIVE, STATUS_DEPRECATED}
RESOURCE_STATES   = {STATUS_ACTIVE, STATUS_DEPRECATED}

# ---------------------------------------------------------------------------
# JSON-LD context — included in every API response
# ---------------------------------------------------------------------------
_JSONLD_CONTEXT = {
    "id":          "@id",
    "type":        "@type",
    "memory":      MEMORY,
    "ibis":        IBIS,
    "skos":        SKOS,
    "prov":        PROV,
    "oa":          OA,
    "dcterms":     DCTERMS,
    "iana":        IANA,
    "rdfs":        RDFS,
    "xsd":         XSD,
    "schema":      SCHEMA,
    "org":         ORG,
    "as":          AS,
    # Dublin Core
    "description": DCTERMS_DESC,
    "label":       RDFS_LABEL,
    "title":       DCTERMS_TITLE,
    "abstract":    DCTERMS_ABSTRACT,
    "created":     {"@id": DCTERMS_CREATED, "@type": "xsd:dateTime"},
    "modified":    {"@id": DCTERMS_MODIFIED, "@type": "xsd:dateTime"},
    "source":      {"@id": DCTERMS_SOURCE, "@type": "@id"},
    "format":      DCTERMS_FORMAT,
    "creator":     DCTERMS_CREATOR,
    # Schema.org / Web Annotation
    "rating":      {"@id": SCHEMA_RATING, "@type": "xsd:integer"},
    "bestRating":  {"@id": SCHEMA_BEST_RATING, "@type": "xsd:integer"},
    "comment":     OA_BODY_VALUE,
    # SKOS
    "prefLabel":   SKOS_PREF_LABEL,
    "altLabel":    SKOS_ALT_LABEL,
    # Provenance
    # agent_id and humanId removed — post-migration, these are edges not properties (CN-009)
    # assigned_to removed — TaskCreate/TaskUpdate use explicit _store_edge calls
    # Memory domain
    "claim":       MEMORY_CLAIM,
    "warrant":     MEMORY_WARRANT,
    "qualifier":   MEMORY_QUALIFIER,
    "rebuttal":    MEMORY_REBUTTAL,
    "question":    MEMORY_QUESTION,
    "answer":      MEMORY_ANSWER,
    "outcome":     MEMORY_OUTCOME,
    "priority":    MEMORY_PRIORITY,
    "name":        SCHEMA_NAME,
    "login":       MEMORY_LOGIN,
    "agentResponse": MEMORY_AGENT_RESP,
    "agentResponseUri": {"@id": MEMORY_AGENT_RESP_URI, "@type": "@id"},
    "executable":  MEMORY_EXECUTABLE,
    "verifiable":  MEMORY_VERIFIABLE,
    "body":        MEMORY_BODY,
    # "scope" in responses (ResourceGet, FocusCreate, ...) is the containing
    # scope IRI, i.e. the dcterms:isPartOf edge — NOT the removed memory:scope
    # literal property.
    "scope":       {"@id": DCTERMS_IS_PART_OF, "@type": "@id"},
    "uri":         {"@id": MEMORY_URI, "@type": "@id"},
    "tools_used":  MEMORY_TOOLS_USED,
    "files_modified": MEMORY_FILES_MOD,
    "session_id":  MEMORY_SESSION_ID,
    "seq":         MEMORY_SEQ,
    "approvedBy":  MEMORY_APPROVED_BY,
    "validFrom":   {"@id": MEMORY_VALID_FROM, "@type": "xsd:dateTime"},
    "validUntil":  {"@id": MEMORY_VALID_UNTIL, "@type": "xsd:dateTime"},
    "relevance":   MEMORY_RELEVANCE,
    "storage":     MEMORY_STORAGE,
    "stance":      {"@id": MEMORY_STANCE, "@type": "@id"},
    "context":     MEMORY_CONTEXT,
    "verification_method": MEMORY_VERIF_METH,
    # Engine-internal: creating writer's interaction id on v/1
    "writerNonce": MEMORY_WRITER_NONCE,
    # ── Edge types (@type: @id marks values as entity references) ───────
    "ibis:responds-to":    {"@id": IBIS_RESPONDS_TO,    "@type": "@id"},
    "ibis:supports":    {"@id": IBIS_SUPPORTS,    "@type": "@id"},
    "ibis:opposes":     {"@id": IBIS_OPPOSES,     "@type": "@id"},
    "ibis:specializes": {"@id": IBIS_SPECIALIZES, "@type": "@id"},
    "prov:wasGeneratedBy":  {"@id": PROV_GENERATED_BY,  "@type": "@id"},
    "prov:wasInfluencedBy": {"@id": PROV_INFLUENCED_BY, "@type": "@id"},
    "prov:wasDerivedFrom":  {"@id": PROV_DERIVED_FROM,  "@type": "@id"},
    "prov:used":            {"@id": PROV_USED,          "@type": "@id"},
    "memory:grounds":       {"@id": MEMORY_GROUNDS,     "@type": "@id"},
    "dcterms:isPartOf":     {"@id": DCTERMS_IS_PART_OF, "@type": "@id"},
    "dcterms:requires":     {"@id": DCTERMS_REQUIRES,   "@type": "@id"},
    "dcterms:references":   {"@id": DCTERMS_REFERENCES, "@type": "@id"},
    # Short alias — TaskList brief mode returns "requires" key; both entries
    # needed: prefixed form carries @type coercion via prefix, bare form
    # provides compact output key per JSON-LD §4.2.2 (shortest term wins).
    "requires":             {"@id": DCTERMS_REQUIRES,   "@type": "@id"},
    "memory:implements":    {"@id": MEMORY_IMPLEMENTS,   "@type": "@id"},
    "dcterms:subject":      {"@id": DCTERMS_SUBJECT,    "@type": "@id"},
    "oa:hasTarget":         {"@id": OA_HAS_TARGET,      "@type": "@id"},
    "iana:latest-version":  {"@id": IANA_LATEST_VER,    "@type": "@id"},
    "iana:predecessor-version": {"@id": IANA_PRED_VER,  "@type": "@id"},
    "iana:version-history": {"@id": IANA_VER_HISTORY,   "@type": "@id"},
    "skos:narrower":        {"@id": SKOS_NARROWER,      "@type": "@id"},
    "skos:inScheme":        {"@id": SKOS_IN_SCHEME,     "@type": "@id"},
    "memory:precededBy":    {"@id": MEMORY_PRECEDED_BY,  "@type": "@id"},
    "memory:chainHead":     {"@id": MEMORY_CHAIN_HEAD,   "@type": "@id"},
    "memory:rationaleIn":   {"@id": MEMORY_RATIONALE_IN, "@type": "@id"},
    "memory:overrides":     {"@id": MEMORY_OVERRIDES,    "@type": "@id"},
    "memory:backs":         {"@id": MEMORY_BACKS,        "@type": "@id"},
    "memory:status":        {"@id": MEMORY_STATUS,       "@type": "@id"},
    "prov:wasAttributedTo": {"@id": PROV_ATTRIBUTED_TO,  "@type": "@id"},
    "prov:actedOnBehalfOf": {"@id": PROV_ACTED_ON_BEHALF, "@type": "@id"},
    "org:hasMember":        {"@id": ORG_HAS_MEMBER,      "@type": "@id"},
    "org:subOrganizationOf": {"@id": ORG_SUB_ORG_OF,     "@type": "@id"},
    "as:audience":          {"@id": AS_AUDIENCE,         "@type": "@id"},
    "memory:assigned_to":   {"@id": MEMORY_ASSIGNED_TO,  "@type": "@id"},
    "memory:dispatchedBy":  {"@id": MEMORY_DISPATCHED_BY, "@type": "@id"},
    "memory:contextScope":  {"@id": MEMORY_CONTEXT_SCOPE, "@type": "@id"},
    # ── Response-only keys (not stored as properties) ───────────────────
    "interaction":  {"@id": MEMORY_INTERACTION_REF, "@type": "@id"},
    "version_id":   {"@id": MEMORY_VERSION_ID,  "@type": "@id"},
    "prev_version_id": {"@id": MEMORY_PREV_VERSION_ID, "@type": "@id"},
    "current_version": {"@id": MEMORY_CURRENT_VERSION, "@type": "xsd:integer"},
    "scaffold_issue":    {"@id": MEMORY_SCAFFOLD_ISSUE,    "@type": "@id"},
    "scaffold_position": {"@id": MEMORY_SCAFFOLD_POSITION, "@type": "@id"},
    "scaffold_argument": {"@id": MEMORY_SCAFFOLD_ARGUMENT, "@type": "@id"},
    "scaffold_evidence": {"@id": MEMORY_SCAFFOLD_EVIDENCE, "@type": "@id"},
    # ── Async worker properties ──────────────────────────────────────────
    "claimed_at":       {"@id": MEMORY_CLAIMED_AT, "@type": "xsd:dateTime"},
    "dispatch_gen":     {"@id": MEMORY_DISPATCH_GEN, "@type": "xsd:integer"},
    "claimed_gen":      {"@id": MEMORY_CLAIMED_GEN, "@type": "xsd:integer"},
    # ── CX Relevance counter properties (kept in sync with the IA schema) ──────────────
    "injectionCount":   {"@id": MEMORY_INJECTION_COUNT, "@type": "xsd:integer"},
    "lastInjectedAt":   {"@id": MEMORY_LAST_INJECTED_AT, "@type": "xsd:dateTime"},
    "enforcementCount": {"@id": MEMORY_ENFORCEMENT_COUNT, "@type": "xsd:integer"},
    "lastEnforcedAt":   {"@id": MEMORY_LAST_ENFORCED_AT, "@type": "xsd:dateTime"},
    "executionCount":   {"@id": MEMORY_EXECUTION_COUNT, "@type": "xsd:integer"},
    "fetchCount":       {"@id": MEMORY_FETCH_COUNT, "@type": "xsd:integer"},
}

# Keys with @type:@id that are NOT edges — exclude from edge detection in _store_jsonld.
# Response-only: returned in responses but never in input docs.
# URI properties: stored as string properties despite being IRIs (not edges to other nodes).
_NON_EDGE_REF_KEYS = frozenset({
    "interaction", "version_id", "prev_version_id",  # response-only
    "scaffold_issue", "scaffold_position", "scaffold_argument", "scaffold_evidence",  # response-only
    "source",                                         # URI property (dcterms:source)
    "stance",                                         # URI property (memory:stance)
    "uri",                                            # URI property (memory:uri)
    "agentResponseUri",                               # URI property (memory:agentResponseUri)
})

# Expanded-IRI counterpart: catches prefixed forms like "dcterms:source" in CreateEntity
_NON_EDGE_REF_IRIS = frozenset({
    DCTERMS_SOURCE, MEMORY_STANCE, MEMORY_URI, MEMORY_AGENT_RESP_URI,
    MEMORY_INTERACTION_REF, MEMORY_VERSION_ID, MEMORY_PREV_VERSION_ID,
    MEMORY_SCAFFOLD_ISSUE, MEMORY_SCAFFOLD_POSITION, MEMORY_SCAFFOLD_ARGUMENT, MEMORY_SCAFFOLD_EVIDENCE,
})

def _jsonld(data: dict, echo: bool, extra_context: dict | None = None) -> str:
    """Wrap a response dict with JSON-LD @context and serialize."""
    _attach_echo(data, not echo)
    if not data:
        return json.dumps({})
    used = _used_context_keys(data)
    ctx = {"@base": f"{_graph_endpoint()}/"}
    if extra_context:
        ctx.update(extra_context)
    if used:
        ctx.update({k: _JSONLD_CONTEXT[k] for k in used})
    return json.dumps({"@context": ctx, **data})


def _used_context_keys(data: dict, _keys: set | None = None) -> set:
    """Collect @context keys referenced by data (recursive).

    Scans both dict keys and string values.  String values are checked
    for ``prefix:localname`` patterns (e.g. ``"ibis:Issue"`` in a type
    field) so the prefix gets included in @context.
    """
    if _keys is None:
        _keys = set()
    for k, v in data.items():
        if k.startswith("@"):
            continue
        if k in _JSONLD_CONTEXT:
            _keys.add(k)
            mapped = _JSONLD_CONTEXT[k]
            if isinstance(mapped, dict):
                for val in mapped.values():
                    if isinstance(val, str) and ":" in val and not val.startswith("http"):
                        pfx = val.split(":")[0]
                        if pfx in _JSONLD_CONTEXT:
                            _keys.add(pfx)
        _scan_values(v, _keys)
    return _keys


def _scan_values(v, _keys: set):
    """Scan a value for prefixed IRIs and recurse into containers."""
    if isinstance(v, str):
        if ":" in v and not v.startswith(("http", "/", "{", "@")):
            pfx = v.split(":")[0]
            if pfx in _JSONLD_CONTEXT:
                _keys.add(pfx)
    elif isinstance(v, dict):
        _used_context_keys(v, _keys)
    elif isinstance(v, list):
        for item in v:
            if isinstance(item, dict):
                _used_context_keys(item, _keys)
            elif isinstance(item, str):
                _scan_values(item, _keys)
    return _keys

# ---------------------------------------------------------------------------
# Canonical display-name COALESCE for node summaries
# ---------------------------------------------------------------------------
# Used by GraphSearch and CBD.  Order: title > claim > question >
# description > label > name > abstract.  Domain-specific content
# (claim, question) before generic fallbacks (description, label).
_DISPLAY_NAME_COLS = (
    f"`{DCTERMS_TITLE}`", f"`{MEMORY_CLAIM}`", f"`{MEMORY_QUESTION}`",
    f"`{DCTERMS_DESC}`", f"`{RDFS_LABEL}`", f"`{SCHEMA_NAME}`",
    f"`{DCTERMS_ABSTRACT}`",
)

# Episodes invert the generic order.  An episode stores the human prompt in
# dcterms:description and the substance of the turn in memory:agentResponse,
# so the generic order labels every episode with the prompt that produced it
# rather than with what happened.  Episodes carry no title/claim/question, so
# those columns are omitted here.
#
# dcterms:abstract deliberately does NOT lead.  On an episode the abstract is
# derived from `human_input or agent_response` (neptune-memory-capture), so on
# a prompted turn it summarises the PROMPT, not the answer; ranking it first
# would re-label the episode with the prompt in different words.  It stays as
# a fallback because on a promptless turn that same expression falls through
# to the response, and because EpisodeCreate callers may set it directly.
# memory:agentResponse is the only column guaranteed to describe the turn:
# capture rejects an empty assistant_response outright.
_EPISODE_DISPLAY_COLS = (
    f"`{MEMORY_AGENT_RESP}`", f"`{DCTERMS_ABSTRACT}`", f"`{DCTERMS_DESC}`",
)

def _display_name_col(var: str, col: str) -> str:
    """One display-name candidate: NULL unless it holds a non-empty string.

    A promptless episode stores dcterms:description as "" rather than leaving
    it absent, and COALESCE treats "" as a value, so without this the name
    resolves to the empty string instead of falling through to the next
    candidate.  Applies to every label: an empty string is never a better
    display name than the candidate behind it.
    """
    expr = f"{var}.{col}"
    return f"CASE WHEN {expr} <> '' THEN {expr} END"

def _display_name_coalesce(var: str = "n") -> str:
    """COALESCE expression for picking a display name from a node variable.

    Episodes use _EPISODE_DISPLAY_COLS; every other label keeps the generic
    _DISPLAY_NAME_COLS order.  Selection is per-label rather than a
    reordering of the shared list so that no other label moves: the generic
    order is preserved verbatim, so a non-episode display name can only
    change if a leading column holds an empty string.  Note that Issue and
    Position resolve on description, NOT on claim or question -- they carry
    neither -- so reordering the shared list would have moved them.

    This picks WHICH property to display and returns it in full.  How much of
    it to show is each call site's own budget (GraphSearch max_text_length,
    web UI _trunc, CBD _CBD_EPISODE_EDGE_NAME_MAX); a length cap here would
    encode knowledge of the current callers and truncate silently for any
    caller whose own budget is larger.
    """
    def _coalesce(cols):
        return "COALESCE({})".format(
            ", ".join(_display_name_col(var, c) for c in cols))
    return (f"CASE WHEN '{MEMORY_EPISODE}' IN labels({var}) "
            f"THEN {_coalesce(_EPISODE_DISPLAY_COLS)} "
            f"ELSE {_coalesce(_DISPLAY_NAME_COLS)} END")


# ---------------------------------------------------------------------------
# Concise Bounded Description (CBD)
# ---------------------------------------------------------------------------

# Display budget for the name of an EPISODE edge neighbour in a CBD.  An
# episode's display name is its agentResponse (a whole turn, ~1.2K chars on
# average and up to the 4K inline limit), and CBD has no max_text_length of
# its own, so without this every episode edge would carry the full response.
# Applied in Python at the call site, not in _display_name_coalesce, so the
# resolver stays a pure "which property" choice.
_CBD_EPISODE_EDGE_NAME_MAX = 300

# Reverse map: full IRI → short key from _JSONLD_CONTEXT.  Built lazily.
_COMPACT_PROPS: dict[str, str] = {}   # full IRI → short key
_COMPACT_NS: list[tuple[str, str]] = []  # (namespace IRI, prefix) longest-first

# Input/alias terms that share an IRI with a canonical term. Never used for
# compaction, so IRI -> term does not depend on context ordering
# ("scope" and "dcterms:isPartOf" both map to isPartOf).
_COMPACT_ALIAS_TERMS = frozenset({"scope"})


def _build_compact_maps():
    if _COMPACT_PROPS:
        return
    ns = []
    for k, v in _JSONLD_CONTEXT.items():
        if isinstance(v, str) and (v.endswith("#") or v.endswith("/")):
            ns.append((v, k))
    ns.sort(key=lambda x: -len(x[0]))
    _COMPACT_NS.extend(ns)
    for k, v in _JSONLD_CONTEXT.items():
        if k in _COMPACT_ALIAS_TERMS:
            continue
        iri = v["@id"] if isinstance(v, dict) else v
        if isinstance(iri, str) and iri.startswith("http") \
                and not iri.endswith("#") and not iri.endswith("/"):
            _COMPACT_PROPS[iri] = k


def _compact_iri(iri: str) -> str:
    """Compact a full IRI to a short name via _JSONLD_CONTEXT.

    Exact property match first, then prefix:localName, then passthrough.
    """
    _build_compact_maps()
    short = _COMPACT_PROPS.get(iri)
    if short:
        return short
    for ns, pfx in _COMPACT_NS:
        if iri.startswith(ns):
            return f"{pfx}:{iri[len(ns):]}"
    return iri


# Edge types excluded from CBD — infrastructure or already captured as status/tags
_CBD_SKIP_EDGES = frozenset({
    PROV_GENERATED_BY, PROV_INFLUENCED_BY, PROV_ATTRIBUTED_TO, PROV_ACTED_ON_BEHALF,
    MEMORY_STATUS, DCTERMS_SUBJECT,
    SKOS_IN_SCHEME, RDFS_SUB_CLASS_OF,
})


def _describe(node_id: str, edge_limit: int = 5) -> dict | None:
    """Concise Bounded Description of a single node.  Delegates to _describe_batch."""
    return _describe_batch([node_id], edge_limit).get(node_id)


def _describe_batch(node_ids: list[str], edge_limit: int = 5) -> dict[str, dict]:
    """Concise Bounded Description of multiple nodes in 3 queries.

    Returns {node_id: description} for each found node.  Each description:
      - All properties (keys compacted via _JSONLD_CONTEXT)
      - type: compacted label(s)
      - status: short label (via memory:status edge)
      - tags: list of tag prefLabels (via dcterms:subject)
      - edges: {compacted_type: [targets], "^compacted_type": [sources]}
               Capped at edge_limit per type.  ^ = inbound.
               Excluded: see _CBD_SKIP_EDGES.
    """
    if not node_ids:
        return {}
    node_ids = [_resolve_id(nid) for nid in node_ids]
    skip = list(_CBD_SKIP_EDGES)

    # Q1: Properties + labels + status + tags
    rows = _query_read(
        "MATCH (n) WHERE n.id IN $ids "
        f"OPTIONAL MATCH (n)-[:`{MEMORY_STATUS}`]->(st) "
        f"OPTIONAL MATCH (n)-[:`{DCTERMS_SUBJECT}`]->(tag:`{SKOS_CONCEPT}`) "
        "RETURN n.id AS nid, properties(n) AS props, labels(n) AS labels, "
        f"st.`{RDFS_LABEL}` AS status, collect(DISTINCT tag.`{SKOS_PREF_LABEL}`) AS tags",
        {"ids": node_ids})

    results: dict[str, dict] = {}
    for row in rows:
        if not row["props"]:
            continue
        r = {}
        for k, v in row["props"].items():
            if k == "id":
                r["id"] = v
            elif not k.startswith("~"):
                r[_compact_iri(k)] = v
        r["type"] = [_compact_iri(l) for l in row["labels"]] if row["labels"] else []
        if row["status"]:
            r["status"] = row["status"]
        tags = [t for t in (row["tags"] or []) if t]
        if tags:
            r["tags"] = tags
        results[row["nid"]] = r

    if not results:
        return results

    def _add_edges(query_rows, inbound=False):
        id_key = "sid" if inbound else "tid"
        type_key = "stypes" if inbound else "ttypes"
        for e in query_rows:
            r = results.get(e["nid"])
            if not r:
                continue
            edges = r.setdefault("edges", {})
            key = _compact_iri(e["edge"])
            if inbound:
                key = f"^{key}"
            bucket = edges.setdefault(key, [])
            if len(bucket) < edge_limit:
                types = e[type_key] or []
                entry = {"id": e[id_key],
                         "type": [_compact_iri(l) for l in types]}
                name = e["name"]
                if name:
                    # CBD owns its own display budget for episode edge names:
                    # an episode resolves on agentResponse, a whole turn, and
                    # CBD puts the name straight into its output.  Other labels
                    # stay uncapped, as they always have been here.
                    if MEMORY_EPISODE in types and isinstance(name, str):
                        name = name[:_CBD_EPISODE_EDGE_NAME_MAX]
                    entry["name"] = name
                bucket.append(entry)

    # Q2/Q3: Edge queries use _display_name_coalesce for consistent name picking
    _add_edges(_query_read(
        "MATCH (n)-[r]->(x) WHERE n.id IN $ids AND NOT type(r) IN $skip "
        f"RETURN n.id AS nid, type(r) AS edge, x.id AS tid, "
        f"{_display_name_coalesce('x')} AS name, labels(x) AS ttypes",
        {"ids": node_ids, "skip": skip}))

    _add_edges(_query_read(
        "MATCH (x)-[r]->(n) WHERE n.id IN $ids AND NOT type(r) IN $skip "
        f"RETURN n.id AS nid, type(r) AS edge, x.id AS sid, "
        f"{_display_name_coalesce('x')} AS name, labels(x) AS stypes",
        {"ids": node_ids, "skip": skip}), inbound=True)

    return results


# Graph ops echo — agents see what queries were executed
# ContextVar ensures each request gets its own list (thread-safe under uvicorn).
_echo_ops_var: _contextvars.ContextVar[list[str] | None] = _contextvars.ContextVar('_echo_ops', default=None)

def _get_echo_ops() -> list[str]:
    """Return the echo list for the current context, creating if needed."""
    ops = _echo_ops_var.get(None)
    if ops is None:
        ops = []
        _echo_ops_var.set(ops)
    return ops

# Legacy alias — server.py imports this name; now returns per-request list.
class _EchoOpsProxy:
    """List-like proxy that delegates to the ContextVar."""
    def append(self, v):   _get_echo_ops().append(v)
    def clear(self):       _get_echo_ops().clear()
    def __iter__(self):    return iter(_get_echo_ops())
    def __len__(self):     return len(_get_echo_ops())
    def __bool__(self):    return bool(_get_echo_ops())

_echo_ops = _EchoOpsProxy()

def _attach_echo(data: dict, suppress: bool = False):
    """Drain accumulated echo into a response dict."""
    ops = list(_get_echo_ops())
    _get_echo_ops().clear()
    if ops and not suppress:
        data["echo"] = ops

# ---------------------------------------------------------------------------
# Neptune Analytics client
# ---------------------------------------------------------------------------

import logging as _logging
_log = _logging.getLogger(__name__)

#: Set once _credential_session_in_use has logged a broken edition: it runs
#: for every boto3 session the process builds (_get_profile).
_session_check_error_logged = False


def _credential_session_in_use() -> bool:
    """Whether AWS_SHARED_CREDENTIALS_FILE is the edition's credential
    session file (plugins.EditionContext.credential_session): a per-session
    file a process outside this one fills after start. The public build has
    none. While it is in use the core takes its default profile, serves when
    the startup check fails, and asks the edition for credentials when the
    file is empty and before a retry.

    False when the edition cannot be loaded: the callers run in credential
    paths, and the startup check (plugins.startup_check) is what refuses to
    serve. The error is logged once per process.
    """
    global _session_check_error_logged
    try:
        from neptune_memory import plugins
        return plugins.session_file_in_use(
            os.environ, plugins.credential_session(_edition()))
    except Exception as exc:  # noqa: BLE001 - credential paths must not raise
        if not _session_check_error_logged:
            _session_check_error_logged = True
            _log.error("Credential session check unavailable: %s: %s",
                       type(exc).__name__, exc)
        return False


# Task description passed to the edition's refresh_credentials. Names the
# actions NeptuneMemory needs, so a provider that asks a broker for scoped
# credentials can scope them honestly.
_CREDENTIAL_TASK = ("NeptuneMemory graph access: neptune-graph read and write, "
                    "bedrock:InvokeModel for embeddings, and s3 for content tiering")


def _session_credentials_present() -> bool:
    """True if the shared credentials file already holds credentials.

    Lets a warm refresh be skipped when the agent (or a prior refresh)
    already filled the session file.
    """
    path = os.environ.get("AWS_SHARED_CREDENTIALS_FILE", "")
    if not path:
        return False
    try:
        with open(os.path.expanduser(path)) as fh:
            return "aws_access_key_id" in fh.read()
    except OSError:
        return False


def _edition():
    """This process's EditionContext (neptune_memory.plugins.edition_context).

    The internal edition fails closed here: without exactly one companion
    the first credential call raises EditionLoadError instead of falling back
    to the public defaults.
    """
    from neptune_memory import plugins

    return plugins.edition_context()


def _refresh_edition_credentials(task_description: str = _CREDENTIAL_TASK) -> bool:
    """Ask the edition's credential provider for fresh credentials.

    Best-effort and never raises (``refresh_credentials`` contract). The
    public build returns False without any call: boto3's default chain
    resolves credentials on its own. Callers invoke it while the edition's
    credential session file is in use only; on False they fall back to the
    credential hint.

    A broken edition (EditionLoadError: the internal edition without its
    companion) or a companion that raises returns False and logs: the
    callers run in credential error paths, whose own error must win. The
    startup check (plugins.startup_check) is what refuses to serve.
    """
    try:
        return bool(_edition().refresh_credentials(task_description))
    except Exception as exc:  # noqa: BLE001 - never raises (contract)
        _log.error("Credential refresh unavailable: %s: %s",
                   type(exc).__name__, exc)
        return False


#: Shape of an AWS region name (us-east-1, us-gov-west-1, us-isob-east-1).
#: The same pattern bin/setup and the KiroCrew app check against, so a value
#: one of them rejects is never used by another.
AWS_REGION_RE = _re.compile(r"^(?:[a-z]{2}|eusc-[a-z]{2})(-gov)?(-iso[a-z]?)?-[a-z]+-\d\Z")


def _aws_region() -> str:
    """Region for every AWS client this module builds.

    NEPTUNE_GRAPH_REGION first: it names the graph's region and is what
    bin/setup writes into the agent config. Then AWS_DEFAULT_REGION, then
    us-east-1. AWS_REGION is deliberately NOT read: older KiroCrew app
    configs exported it from a shipped us-west-2 default, so honoring it
    would move never-configured installs off us-east-1.

    A blank value counts as unset. A value that is not a region name is
    skipped with a warning, so a typo falls through to the next source
    instead of failing later with an unresolvable endpoint.
    """
    for name in ("NEPTUNE_GRAPH_REGION", "AWS_DEFAULT_REGION"):
        val = (os.environ.get(name) or "").strip()
        if not val:
            continue
        if AWS_REGION_RE.match(val):
            return val
        _log.warning("Ignoring %s=%r: not an AWS region name", name, val)
    return "us-east-1"


def _get_profile() -> Optional[str]:
    """Return AWS profile name for boto3 Sessions. All Session creation MUST use this."""
    profile = os.environ.get("NEPTUNE_MEMORY_AWS_PROFILE") or None
    if profile and _credential_session_in_use():
        # The session file's credentials are written to its [default]
        # profile; a pinned profile name would miss them.
        _log.info(
            "Credential session file in use — ignoring NEPTUNE_MEMORY_AWS_PROFILE"
            "='%s' (its credentials are in the default profile).", profile)
        return None
    if profile and os.environ.get("AWS_ACCESS_KEY_ID"):
        _log.warning(
            "AWS_ACCESS_KEY_ID is set and will bypass profile '%s'. "
            "Unset it or remove NEPTUNE_MEMORY_AWS_PROFILE.", profile)
    return profile

def _is_credential_error(e: Exception) -> bool:
    """True for errors fixed by refreshing credentials (retry after invalidate).

    Covers expired/denied tokens and complete credential absence — the latter
    is the normal first-call state while an edition's credential session
    file is in use, which stays empty until credentials are written into
    it. NoCredentialsError is not a botocore ClientError, so callers must
    catch broad Exception for this classifier to see it.
    """
    s = str(e)
    return ("ExpiredToken" in s or "AccessDenied" in s
            or "NoCredentials" in type(e).__name__
            or "Unable to locate credentials" in s
            or _is_credential_process_failure(e))


def _is_credential_process_failure(e: Exception) -> bool:
    """True when a profile's ``credential_process`` could not answer.

    botocore raises CredentialRetrievalError carrying the command's stderr
    (an expired login of the tool the command wraps, say). A retry after
    that login is renewed succeeds at once: resolving credentials runs the
    command again.

    This holds even when the command's message says AccessDenied (the role
    cannot be assumed). That is a failure to obtain credentials, not the
    missing IAM permission on a call that _is_credential_retry_exhausted
    excludes a bare AccessDenied for, and the hint shows the command's
    message, which names the fix.
    """
    return ("CredentialRetrievalError" in type(e).__name__
            or "Error when retrieving credentials from custom-process" in str(e))


def _is_credential_retry_exhausted(e: Exception) -> bool:
    """True when *e* is the terminal error of the credential refresh/retry
    path (refresh + one retry already attempted) or a raw expired/missing
    credential error. Callers that must not fail a committed write use this
    to surface the refresh hint instead of a generic warning.

    A bare AccessDenied is NOT included: it usually means a missing IAM
    permission, which no credential refresh can fix (round-3 review)."""
    s = str(e)
    if s.startswith("Credential retry failed"):
        # A wrapped credential_process failure (the command could not obtain
        # credentials, even when its message says AccessDenied) is a
        # credential error, not a missing IAM permission — classify it the
        # same as the unwrapped CredentialRetrievalError form, so the
        # credential hint is surfaced instead of the generic warning.
        if _is_credential_process_failure(e) or "custom-process" in s:
            return True
        return "AccessDenied" not in s or "ExpiredToken" in s
    return ("ExpiredToken" in s or "NoCredentials" in type(e).__name__
            or "Unable to locate credentials" in s
            or _is_credential_process_failure(e))


#: Neptune Analytics refuses keys it does not accept (unknown or wrong keys)
#: with AccessDeniedException and this message; a missing IAM permission says
#: "... is not authorized to perform ..." instead.
AUTHENTICATION_FAILED = "Authentication Failed"


def _is_rejected_keys(text: str) -> bool:
    """True when one line of *text* says the service refused the keys:
    AccessDenied with the message "Authentication Failed".

    The backfill's sign-in classifiers (the worker supervisor's marker, the
    executor's ``[auth]``, the CLI's owner line) share this one test (7p). A line, not the whole text: callers join an exception
    chain with newlines, and an AccessDenied in one link with "Authentication
    Failed" in another (a git error, say) is not refused keys.

    Deliberately NOT part of :func:`_is_credential_retry_exhausted`: that
    function decides the graph layer's own refresh hint for every caller, and
    widening it is a separate decision."""
    return any("AccessDenied" in line and AUTHENTICATION_FAILED in line
               for line in str(text).splitlines())


def _is_conflict(e: Exception) -> bool:
    """True if *e* is a Neptune Analytics ConflictException (MVCC rollback).

    Neptune raises this when two transactions touch the same graph region
    concurrently.  The losing transaction is **guaranteed rolled back** —
    its writes did not persist — so the caller can safely retry the same
    query provided the query is self-contained (idempotent or guarded by
    a precondition MATCH).
    """
    if hasattr(e, 'response'):
        code = e.response.get('Error', {}).get('Code', '')
        if code == 'ConflictException':
            return True
    err_str = str(e)
    return (type(e).__name__ == 'ConflictException'
            or 'CONCURRENT_MODIFICATION' in err_str
            or 'Operation failed due to conflicting concurrent operations' in err_str)


class ConflictRetryExhausted(GraphError):
    """All retry attempts failed due to ConflictException."""
    pass


def _validate_credentials():
    """Startup validation: verify credentials work. Hard failure if expired.

    While the edition's credential session file is in use this never
    hard-fails: empty credentials at server spawn are the NORMAL state there
    (they are written into the session file mid-session), so exiting would
    make the tools permanently unavailable. We log the credential hint and serve; per-call errors carry
    the same hint.
    """
    import boto3
    profile = _get_profile()
    graph_id = os.environ.get("NEPTUNE_GRAPH_ID")
    if not graph_id or graph_id == "local":
        return
    # Check file permissions
    cred_file = os.path.expanduser("~/.aws/credentials")
    if os.path.exists(cred_file):
        mode = oct(os.stat(cred_file).st_mode & 0o777)
        if mode != "0o600":
            _log.warning("~/.aws/credentials has permissions %s (should be 600)", mode)
    region = _aws_region()

    def _probe_identity():
        # Session and client are created HERE, inside the budget. botocore
        # resolves credentials eagerly in Session.create_client, so for a
        # credential_process profile the command runs while the STS client is
        # being created; a budget that starts after session.client("sts")
        # bounds only the STS round trip. (AL2 run of rev 10: with a
        # credential_process that never answered, startup took 60.7 s under
        # the 45 s budget.)
        session = boto3.Session(profile_name=profile, region_name=region)
        session.client("sts").get_caller_identity()

    try:
        # F1: bound the whole probe with one wall-clock budget. The probe is
        # what drives a credential_process profile's lazy resolve, which can
        # otherwise block for minutes. Run it in a worker thread and give up
        # after the budget: on timeout we log and serve rather than hanging
        # startup. A still-running credential_process child is bounded by its
        # own timeouts, so nothing leaks unbounded.
        try:
            budget = float(os.environ.get("NEPTUNE_STARTUP_CRED_BUDGET_SECS",
                                          STARTUP_CREDENTIAL_BUDGET))
        except (TypeError, ValueError):
            budget = STARTUP_CREDENTIAL_BUDGET
        if budget <= 0:
            _probe_identity()
        else:
            _probe: dict = {}

            def _run_probe():
                try:
                    _probe_identity()
                    _probe["ok"] = True
                except BaseException as exc:  # noqa: BLE001 — re-raised below
                    _probe["err"] = exc

            t = threading.Thread(target=_run_probe, name="startup-cred-probe",
                                 daemon=True)
            t.start()
            t.join(budget)
            if t.is_alive():
                _log.warning(
                    "Credential check did not finish within %.0fs — serving "
                    "anyway; the first real call will surface any auth error.",
                    budget)
                return
            if "err" in _probe:
                raise _probe["err"]
    except (OSError, Exception) as e:
        err_str = str(e)
        if any(k in type(e).__name__ for k in ("Connection", "Timeout", "DNS", "Endpoint")):
            raise RuntimeError(
                f"Network error during credential check: {_sanitize_error(err_str)}\n"
                f"Verify network connectivity and endpoint configuration.") from e
        if _credential_session_in_use():
            _log.warning(
                "Credential check failed at startup (%s) — serving anyway: "
                "%s", type(e).__name__, _credential_hint())
            return
        raise RuntimeError(
            f"Credential validation failed: {_sanitize_error(err_str)}\nRun:\n  {_credential_hint()}") from e

def _credential_hint() -> str:
    """Return a human-readable credential refresh command.

    The edition's credential provider writes it (EditionContext.
    credential_hint) for the profile this process uses. The public build
    names ``aws sts get-caller-identity``, which prints the boto3 chain's own
    error for that profile.
    """
    try:
        return _edition().credential_hint(_get_profile())
    except Exception as exc:  # noqa: BLE001 - shown inside error handlers
        # Called while building another error's text: a broken edition
        # (EditionLoadError) must not replace that error. Fail closed with a
        # hint that names the real problem.
        _log.error("Credential hint unavailable: %s: %s",
                   type(exc).__name__, exc)
        return (f"fix this install's edition first ({type(exc).__name__}: "
                f"{exc}), then retry")

def _sanitize_error(msg: str) -> str:
    """Strip AWS access key IDs, ARNs, and Neptune endpoint URLs from error messages."""
    msg = _re.sub(r'(ASIA|AKIA|AIDA|AROA)[A-Z0-9]{12,}', '[REDACTED_KEY]', msg)
    msg = _re.sub(r'arn:aws[a-z-]*:[^:\s]*:[\w-]*:\d{12}:[^\s,\'"]+', '[REDACTED_ARN]', msg)
    msg = _re.sub(r'https?://g-[a-z0-9]+\.[a-z0-9-]+\.neptune-graph\.amazonaws\.com', '[REDACTED_ENDPOINT]', msg)
    return msg

_client = None
_graph_id = None
_endpoint = None

#: Held while the S3, S3 Vectors and Bedrock clients are made and while
#: clients are dropped and the credentials are refreshed, so a thread never
#: caches a client made from the keys being replaced (the coverage check
#: fetches from up to 12 threads). Re-entrant: the refresh
#: drops the clients under it.
_client_lock = threading.RLock()
#: Serialises :func:`_refresh_credentials_shared`; with
#: ``_credential_generation`` one refresh serves every thread that failed on
#: the same keys.
_refresh_lock = threading.Lock()
_credential_generation = 0

def _invalidate_clients():
    """Reset cached boto3 clients so next call picks up fresh credentials.

    Does NOT clear _graph_id or _endpoint — these are infrastructure metadata
    (env var and get_graph() result) that don't change on credential refresh.
    """
    global _client, _s3, _s3v_client, _bedrock
    with _client_lock:
        _client = _s3 = _s3v_client = _bedrock = None

def _refresh_credentials_for_retry():
    """Drop cached clients and, while the edition's credential session file
    is in use, ask the edition for credentials before a retry.

    The operation-level credential-retry paths call this instead of a bare
    _invalidate_clients() so an expired session credential is refreshed in
    process — the mid-session analogue of the warm refresh, so a ~1h token
    expiry never surfaces to the agent. Otherwise it is exactly
    _invalidate_clients(); in the public build there is no session file.
    """
    _invalidate_clients()
    if _credential_session_in_use():
        _refresh_edition_credentials()

def credential_generation() -> int:
    """How many shared refreshes have run (:func:`_refresh_credentials_shared`)."""
    return _credential_generation

def _refresh_credentials_shared(seen: int) -> None:
    """:func:`_refresh_credentials_for_retry` once for every thread that
    failed on the keys of generation ``seen`` (read with
    :func:`credential_generation` before the failed call): the first thread
    refreshes; one that arrives after it reuses the new keys, with no second
    vend. The S3 client is not made again until the vend has finished."""
    global _credential_generation
    with _refresh_lock:
        if _credential_generation != seen:
            return
        with _client_lock:
            _refresh_credentials_for_retry()
            _credential_generation += 1

# ── Endpoint discovery cache (cross-process) ─────────────────────────
# A process that runs one query and exits pays the whole warm-up. Measured
# against a real graph, cold: boto3 import + client build + get_graph =
# 475ms, first query (absorbs connection setup) = 279ms, steady state =
# 78ms. The MCP server amortises that over a session. The per-turn CLIs
# (neptune-memory-context, neptune-memory-capture) never do — they are a
# fresh process every turn, so they pay ~845ms to run a 78ms query.
#
# get_graph is ~294ms of that and is the only part cacheable across
# processes: boto3 import, client construction and connection setup are
# irreducible per process.
#
# CN-033 IS PRESERVED. The endpoint is still DISCOVERED from get_graph and
# never reconstructed from graph id and region. What is stored is the value
# the SDK returned. Because the pattern is a service implementation detail
# that may change, the entry is TTL-bounded and dropped on any client
# rebuild, so a stale endpoint self-heals instead of persisting. The value
# is an infrastructure secret (see _sanitize_error), so the file is 0600 in
# a 0700 directory, the filename is a digest rather than the graph id, and
# nothing here is logged.

_STATE_DIR_ENV = "NM_STATE_DIR"
_ENDPOINT_TTL_ENV = "NM_ENDPOINT_CACHE_TTL_S"
_ENDPOINT_TTL_DEFAULT = 86400  # 24h
_ENDPOINT_PRUNE_GRACE = 2  # delete only past this multiple of the TTL


def _state_dir():
    """0700 dir for cross-process caches, or None when unusable.

    Never raises: a cache is an optimisation, so a read-only or absent HOME
    must degrade to the uncached path rather than fail a query.

    The base must be ABSOLUTE. ``os.path.expanduser("~")`` returns the literal
    "~" when HOME is unset and the uid has no passwd entry — a container run
    with an unmapped uid — which would make the base relative and have mkdir
    create a directory actually named "~" in the current working directory. The
    per-turn CLIs run from inside the user's project, so that litters the repo
    instead of degrading as this docstring promises. The same guard rejects a
    relative NM_STATE_DIR, where the cache would otherwise follow the caller's
    cwd and silently miss.
    """
    from pathlib import Path
    try:
        base = os.environ.get(_STATE_DIR_ENV) or os.path.join(
            os.path.expanduser("~"), ".neptune-memory")
        if not os.path.isabs(base):
            return None
        p = Path(base)
        p.mkdir(parents=True, exist_ok=True)
        os.chmod(str(p), 0o700)
        return p
    except OSError:
        return None


def _endpoint_cache_path():
    """Path for this graph's cached endpoint, or None when uncacheable.

    Keyed on graph id, region AND profile. The graph id alone would almost
    always be enough — Neptune Analytics ids are random, so two accounts
    holding the same one is not a realistic collision. Region and profile are
    in the key because including them is free and makes the entry's identity
    match the identity of the client it was discovered through, rather than
    resting on that assumption. Hashed so the filename does not carry the
    graph id.
    """
    d = _state_dir()
    if d is None:
        return None
    import hashlib
    gid = _graph_id or os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid:
        return None
    raw = "\x1f".join((gid,
                       _aws_region(),
                       _get_profile() or ""))
    return d / f"endpoint-{hashlib.sha256(raw.encode()).hexdigest()[:16]}.json"


def _endpoint_ttl() -> int:
    """Configured endpoint TTL in seconds, falling back on a bad value."""
    try:
        return int(os.environ.get(_ENDPOINT_TTL_ENV) or _ENDPOINT_TTL_DEFAULT)
    except ValueError:
        return _ENDPOINT_TTL_DEFAULT


def _prune_endpoint_cache(keep=None) -> None:
    """Delete endpoint entries long past their TTL. Best-effort, never raises.

    The cache has no natural eviction: every distinct (graph, region, profile)
    triple leaves an entry, so a caller cycling through ephemeral graphs — CI
    creating one per run — would accumulate one file per graph forever. Expired
    entries are already ignored on read, so this reclaims rather than corrects.
    It exists because CN-033 treats the endpoint as an infrastructure secret,
    and retaining expired copies of one without any bound on count is weaker
    than deleting them.

    Deletes past _ENDPOINT_PRUNE_GRACE * TTL rather than at TTL: raising
    NM_ENDPOINT_CACHE_TTL_S should be able to bring a recently-expired entry
    back into use, which a prune at exactly TTL would have already destroyed.

    Runs from the write path, where the directory is already being touched and
    which fires at most once per TTL per graph. Only this cache's own filenames
    are considered, so a future cache sharing the directory is untouched.

    Aged ``*.tmp`` files are reclaimed too. The temp name is unique per writer
    (see _cached_endpoint_write), which is what makes concurrent writes safe but
    also means a writer killed between create and rename leaves a stray behind
    rather than having the next write truncate it. Pruned on age like everything
    else, so a temp belonging to a write in flight is never taken.

    @param keep Path that must survive regardless of age (the entry just written)
    """
    d = _state_dir()
    if d is None:
        return
    cutoff = time.time() - (_endpoint_ttl() * _ENDPOINT_PRUNE_GRACE)
    try:
        entries = list(d.glob("endpoint-*.json")) + list(d.glob("endpoint-*.tmp"))
    except OSError:
        return
    for p in entries:
        if keep is not None and p == keep:
            continue
        try:
            ts = float(json.loads(p.read_text(encoding="utf-8")).get("ts", 0))
        except (OSError, ValueError, TypeError, AttributeError):
            # Unreadable or malformed: it can never be used, so it is exactly
            # what this pass is for. Age it out by mtime instead of trusting it.
            try:
                ts = p.stat().st_mtime
            except OSError:
                continue
        if ts < cutoff:
            try:
                p.unlink()
            except OSError:
                pass


def _cached_endpoint_read() -> str:
    """Return a fresh cached endpoint, or "" to force re-discovery."""
    path = _endpoint_cache_path()
    if path is None:
        return ""
    ttl = _endpoint_ttl()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        ep = doc.get("endpoint")
        fresh = (time.time() - float(doc.get("ts", 0))) < ttl
    except (OSError, ValueError, TypeError, AttributeError):
        return ""
    # Validate shape as well as age: a truncated or hand-edited file must not
    # be handed to the query path as an endpoint.
    if isinstance(ep, str) and ep.startswith("https://") and fresh:
        return ep
    return ""


def _cached_endpoint_write(endpoint: str) -> None:
    """Persist a freshly discovered endpoint. Best-effort, never raises.

    The temp file is UNIQUE per call. A name derived from the target — even one
    suffixed with the pid — is shared by every writer of the same entry, and
    both the per-turn CLIs (context at prompt, capture at Stop) resolve the same
    (graph, region, profile) key, so two of them running at once would open one
    inode with O_CREAT|O_TRUNC, interleave their writes, and each promote the
    result. os.replace is atomic, but only over a source nobody else is writing.
    A pid suffix is not enough either: the MCP server is one long-lived process
    and a threaded caller shares it — the same reasoning nmcore.write_json
    records for the gateway.
    """
    path = _endpoint_cache_path()
    if path is None or not endpoint:
        return
    import tempfile
    tmp = None
    try:
        # mkstemp: O_CREAT|O_EXCL and 0600, so it can neither collide with
        # another writer nor follow a planted symlink.
        fd, tmp = tempfile.mkstemp(dir=str(path.parent),
                                   prefix=path.name + ".", suffix=".tmp")
        with os.fdopen(fd, "w") as fh:
            json.dump({"endpoint": endpoint, "ts": time.time()}, fh)
        os.replace(tmp, str(path))  # atomic: a torn file is never read
    except OSError:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return
    _prune_endpoint_cache(keep=path)


def _cached_endpoint_drop() -> None:
    """Forget the cached endpoint so the next call re-discovers it."""
    path = _endpoint_cache_path()
    if path is None:
        return
    try:
        path.unlink()
    except OSError:
        pass


def _get_client(_vend_retry: bool = True):
    global _client, _graph_id, _endpoint
    if _client is None:
        import boto3
        from botocore.config import Config
        # Warm the session credentials before the first AWS call so the
        # graph client resolves on its own instead of failing and waiting
        # for the agent. No-op without a credential session file or when its
        # credentials are already present; best-effort (a failed refresh
        # falls through to the on-miss retry below and then the hint).
        if (_vend_retry and _credential_session_in_use()
                and not _session_credentials_present()):
            _refresh_edition_credentials()
        ckw = {}
        ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL")
        if ep:
            ckw["endpoint_url"] = ep
        _client = boto3.Session(
            profile_name=_get_profile(),
            region_name=_aws_region()
        ).client("neptune-graph",
                 config=Config(
                     user_agent_extra="neptune-memory/1.0",
                     retries={"total_max_attempts": 1, "mode": "standard"},
                     read_timeout=None,
                 ), **ckw)
        if not _graph_id:
            _graph_id = os.environ.get("NEPTUNE_GRAPH_ID")
        if not _graph_id:
            raise RuntimeError("NEPTUNE_GRAPH_ID environment variable is required")
        if not _endpoint:
            if ep:
                # Local-container override (CN-033). Correct for localhost,
                # where there is no host prefix. NOT usable for a managed
                # graph: ExecuteQuery declares hostPrefix "{graphIdentifier}."
                # so botocore prepends the id, and a qualified endpoint passed
                # here comes back doubled.
                _endpoint = ep.rstrip("/")
            else:
                _endpoint = _cached_endpoint_read()
            if not _endpoint:
                try:
                    _endpoint = "https://" + _client.get_graph(graphIdentifier=_graph_id)["endpoint"]
                    _cached_endpoint_write(_endpoint)
                except Exception as e:
                    # Never cache a client whose endpoint wasn't resolved —
                    # otherwise the next call short-circuits on the cached
                    # client and _endpoint stays None permanently. Drop the
                    # persisted entry on the same path: if discovery is
                    # failing, a stale cached value must not keep a broken
                    # graph looking healthy on the next process.
                    _client = None
                    _cached_endpoint_drop()
                    if _is_credential_error(e):
                        # Present-but-rejected creds (e.g. expired): the warm
                        # refresh was skipped because the file was non-empty.
                        # Refresh once and retry before handing the agent a
                        # hint. The _vend_retry=False guard bounds this to a
                        # single retry.
                        if (_vend_retry and _credential_session_in_use()
                                and _refresh_edition_credentials()):
                            return _get_client(_vend_retry=False)
                        # After credentials are written into the session
                        # file, the next call must re-read it.
                        raise RuntimeError(
                            f"Credential error while resolving graph endpoint: "
                            f"{_sanitize_error(str(e))}\nRun:\n  {_credential_hint()}") from e
                    raise
    return _client, _graph_id

def _graph_endpoint() -> str:
    """Return the graph endpoint base URL (CN-033: discovered from SDK, never reconstructed)."""
    if _endpoint is None:
        _get_client()
    return _endpoint

def _is_local_endpoint() -> bool:
    """True if the configured endpoint is a local container (safe for destructive ops)."""
    from urllib.parse import urlparse
    ep = _endpoint or os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep:
        return False
    try:
        hostname = urlparse(ep).hostname
    except Exception:
        return False
    return hostname in ("localhost", "127.0.0.1", "::1")


def _sending_graph_is_local() -> bool:
    """True if the query would actually be SENT to a local graph.

    ``_is_local_endpoint`` reads the configured endpoint (``_endpoint`` or
    the env), which can be repointed after a client was built. The query is
    sent by the cached ``_client`` with the cached ``_graph_id``, so both
    must be local too:

    - a built client must have a local ``meta.endpoint_url``;
    - the graph id the query carries (``_graph_id``, else the env) must be
      ``local``. With no client and no graph id at all, ``_get_client``
      raises before any send, so there is nothing to refuse here.
    """
    from urllib.parse import urlparse
    client = _client
    if client is not None:
        url = getattr(getattr(client, "meta", None), "endpoint_url", None)
        try:
            host = urlparse(url).hostname if url else None
        except Exception:
            host = None
        if host not in ("localhost", "127.0.0.1", "::1"):
            return False
    gid = _graph_id or os.environ.get("NEPTUNE_GRAPH_ID", "")
    if client is not None and gid != "local":
        return False
    if client is None and gid and gid != "local":
        return False
    return True


# ── Production safeguard ──────────────────────────────────────────────
# Block bulk-destructive queries on non-local endpoints.
# Heuristic: any statement containing DELETE or REMOVE that lacks a
# property constraint ({id: ...} or {`~id`: ...}) binding the target
# is unbounded and therefore dangerous.
# All legitimate production deletes target specific nodes by ID.

_RE_DESTRUCTIVE = _re.compile(r'\b(DELETE|REMOVE)\b', _re.IGNORECASE)
_RE_SET_WIPE = _re.compile(r'\bSET\s+\w+\s*=\s*([{$])', _re.IGNORECASE)
# ID constraint must appear inside (...) — a node/relationship pattern context.
# This prevents bypass via RETURN {id: 1} or map literals in non-binding positions.
# The key is searched inside one (...) group at a time (_paren_group_has):
# a single regex `\([^)]*<key>[^)]*\)` backtracks polynomially on input
# such as many '(' with no ')'.
_RE_ID_KEY = _re.compile(r'[{,]\s*(?:id|`id`)\s*:')
_RE_TID_KEY = _re.compile(r'[{,]\s*`~id`\s*:')
_RE_BACKTICK_CONTENT = _re.compile(r'`([^`]*)`')
_RE_COMPOUND_WITH = _re.compile(r'\b(STARTS|ENDS)\s+WITH\b', _re.IGNORECASE)
_RE_WITH_BOUNDARY = _re.compile(r'\bWITH\b', _re.IGNORECASE)
# Detects new MATCH/OPTIONAL MATCH/MERGE/FOREACH in a WITH-segment — introduces unbound variables
_RE_NEW_MATCH = _re.compile(r'\b(?:OPTIONAL\s+)?MATCH\b|\bMERGE\b|\bFOREACH\b|\bCALL\b|\bUNWIND\b', _re.IGNORECASE)
# Variable tracking: extract variable names bound to ID-constrained patterns
# Matches: (varname {id: ...}), (varname {`~id`: ...}), (varname {prop, id: ...})
# The old single regex `\(\s*(\w+)\s*[^)]*[{,]\s*(?:id|`id`|`~id`)\s*:`
# backtracked polynomially; _id_bound_var_names gives the same names in
# linear time.
_RE_ANY_ID_KEY = _re.compile(r'[{,]\s*(?:id|`id`|`~id`)\s*:')
_RE_PAREN_VAR = _re.compile(r'\s*(\w+)')
# Node variable extraction: (\s*varname...) — captures variable name from node patterns
_RE_NODE_VAR = _re.compile(r'\(\s*(\w+)')
# Relationship variable extraction: [\s*varname...] — captures variable name from rel patterns
_RE_REL_VAR = _re.compile(r'\[\s*(\w+)')
# Variable-length relationship detection: any [..*..]  (catches [*], [r*], [:TYPE*1..5])
# (_has_varlen: '[' then '*' before the next ']', in linear time; the
# regex `\[[^\]]*\*` backtracked polynomially on many '[' with no '*'.)
# REMOVE target extraction: REMOVE var.prop or REMOVE var:Label
_RE_REMOVE_TARGET = _re.compile(r'\bREMOVE\s+(\w+)\s*[.:]', _re.IGNORECASE)
# Extract DELETE/DETACH DELETE target variable(s) — comma-separated
_RE_DELETE_TARGETS = _re.compile(
    r'\b(?:DETACH\s+)?DELETE\s+([\w]+(?:\s*,\s*\w+)*)', _re.IGNORECASE)
# Extract SET wipe target variable: SET varname = { or SET varname = $
_RE_SET_WIPE_TARGET = _re.compile(
    r'\bSET\s+(\w+)\s*=\s*[{$]', _re.IGNORECASE)
# Tokenizer: matches strings, backtick-quoted identifiers, and comments.
# Backtick-quoted identifiers are preserved (they contain property names like `~id`).
# Strings and comments are replaced with empty string to prevent bypass.
# _strip_non_code scans by hand. The equivalent regex (a `...`
# identifier kept; '...' and "..." strings with backslash escapes, /* */
# and // comments removed; an unterminated token is left as it is)
# backtracked polynomially on many unterminated quotes or block comments.


def _quoted_end(s: str, i: int) -> int:
    """End (exclusive) of the quoted string opening at s[i], or -1 when it
    is not closed. A backslash escapes the next character."""
    q, j, n = s[i], i + 1, len(s)
    while j < n:
        c = s[j]
        if c == '\\':
            j += 2
        elif c == q:
            return j + 1
        else:
            j += 1
    return -1


def _strip_non_code(cypher: str) -> str:
    """Remove string literals and comments, preserving backtick-quoted identifiers.

    Linear time: once a quote or block comment is found unterminated, every
    later one of the same kind is too, so each kind is given up at its first
    failure."""
    s, n = cypher, len(cypher)
    out, i, start = [], 0, 0
    open_quote = {"'": True, '"': True}
    open_block = True
    while i < n:
        c = s[i]
        end = -1
        keep = False
        if c == '`':
            j = s.find('`', i + 1)
            if j >= 0:
                end, keep = j + 1, True
        elif c in open_quote and open_quote[c]:
            end = _quoted_end(s, i)
            if end < 0:
                open_quote[c] = False
        elif c == '/' and i + 1 < n and s[i + 1] == '*' and open_block:
            j = s.find('*/', i + 2)
            if j >= 0:
                end = j + 2
            else:
                open_block = False
        elif c == '/' and i + 1 < n and s[i + 1] == '/':
            j = s.find('\n', i + 2)
            end = n if j < 0 else j
        if end < 0:
            i += 1
            continue
        out.append(s[start:i])
        if keep:
            out.append(s[i:end])
        i = start = end
    out.append(s[start:])
    return ''.join(out)


def _neutralize_backticks(s: str) -> str:
    """Replace backtick-quoted content with placeholder, except `~id` and `id`."""
    return _RE_BACKTICK_CONTENT.sub(
        lambda m: m.group(0) if m.group(1) in ('~id', 'id') else '``', s)


def _paren_group_has(s: str, key) -> bool:
    """True when ``key`` matches between a '(' and the next ')' of ``s``.

    Each ')'-delimited piece is searched once, from its first '(' (every
    later '(' of the piece reaches the same ')'), so the cost is linear."""
    pieces = s.split(')')
    for piece in pieces[:-1]:  # the last piece has no closing ')'
        p = piece.find('(')
        if p >= 0 and key.search(piece, p + 1):
            return True
    return False


def _id_bound_var_names(s: str) -> set:
    """Lowercased names v of ``(v ... {id:`` / ``{`~id`:`` patterns: a '('
    with a variable name, then an id key before the next ')' (or the end).

    Per ')'-delimited piece only the first '(' that has a name can match:
    a later '(' of the piece sees a suffix of the same text."""
    names = set()
    for piece in s.split(')'):
        p = piece.find('(')
        while p >= 0:
            m = _RE_PAREN_VAR.match(piece, p + 1)
            if m:
                if _RE_ANY_ID_KEY.search(piece, m.end()):
                    names.add(m.group(1).lower())
                break
            p = piece.find('(', p + 1)
    return names


def _has_varlen(s: str) -> bool:
    """True when a '[' is followed by '*' before the next ']' (a
    variable-length relationship: [*], [r*], [:TYPE*1..5])."""
    for piece in s.split(']'):
        p = piece.find('[')
        if p >= 0 and piece.find('*', p + 1) >= 0:
            return True
    return False


def _segment_has_id(segment: str) -> bool:
    """Check if a WITH-segment has an ID constraint in a node/rel pattern."""
    n = _neutralize_backticks(segment)
    return _paren_group_has(n, _RE_ID_KEY) or _paren_group_has(n, _RE_TID_KEY)


def _extract_id_bound_vars(segment: str) -> set:
    """Extract variable names that are safely bounded in a segment.

    A variable is "bounded" if it appears in a path expression that
    contains at least one ID-constrained node. This includes:
    - The ID-constrained node itself: (n {id: $x})
    - Relationship vars in the same path: (n {id:$x})-[r]->()
    - Adjacent node vars in the same path: (n {id:$x})-[r]->(m)

    Exclusions (NOT bounded even if in same path):
    - Variables reachable only via variable-length paths: -[*]->
    - Variables in comma-separated independent patterns: (n {id:}), (m)

    This is conservative: we only consider variables bounded if they
    are in the SAME continuous path pattern as an ID-constrained node
    with fixed-length connections.
    """
    n = _neutralize_backticks(segment)
    bound = set()
    # Strategy: find each path pattern containing {id:} or {`~id`:}
    # and extract ALL variable names from it (excluding var-length).
    #
    # Step 1: Find direct ID-bound vars
    direct = _id_bound_var_names(n)
    bound |= direct
    # Step 2: Split into individual MATCH/MERGE sub-clauses
    pattern_parts = _re.split(r'\b(?:OPTIONAL\s+)?MATCH\b|\bMERGE\b', n, flags=_re.IGNORECASE)
    for part in pattern_parts:
        # Split on commas that separate independent patterns.
        # A comma between )...( without -[]- is an independent pattern separator.
        # Simple heuristic: split on ), and check each sub-path independently.
        sub_paths = _re.split(r'\)\s*,\s*\(', part)
        for i, sp in enumerate(sub_paths):
            # Restore parens eaten by split (except first/last)
            if i > 0:
                sp = '(' + sp
            if i < len(sub_paths) - 1:
                sp = sp + ')'
            # Check if this sub-path contains any already-bounded variable.
            # Use the full `bound` set (not just `direct`) so that vars
            # established as bounded in earlier MATCH clauses propagate to
            # later clauses in the same segment (e.g., TaskCancel cascade).
            sp_node_vars = {m.group(1).lower() for m in _RE_NODE_VAR.finditer(sp)}
            if not (sp_node_vars & bound):
                continue  # no bounded node in this sub-path
            # This sub-path has a bounded node.
            # Check for variable-length relationships — if present,
            # only the already-bounded vars are safe, NOT the far-end node.
            if _has_varlen(sp):
                # Only keep vars already in bound set
                bound |= sp_node_vars & bound
            else:
                # Fixed-length path — all vars are bounded
                bound |= sp_node_vars
                bound |= {m.group(1).lower() for m in _RE_REL_VAR.finditer(sp)}
    return bound


def _extract_destructive_targets(segment: str) -> set | None:
    """Extract variable names targeted by DELETE/REMOVE/SET-wipe in a segment.

    Returns:
        set of target variable names (may be empty if ops don't target vars,
            e.g., REMOVE on a property of a known var: REMOVE n.prop → {'n'})
        None if destructive ops are present but targets cannot be determined
            (fail-closed: caller must block)
    """
    targets = set()
    has_destructive = bool(_RE_DESTRUCTIVE.search(segment) or _RE_SET_WIPE.search(segment))
    for m in _RE_DELETE_TARGETS.finditer(segment):
        for var in m.group(1).split(','):
            var = var.strip()
            if var:
                targets.add(var.lower())
    for m in _RE_SET_WIPE_TARGET.finditer(segment):
        targets.add(m.group(1).lower())
    # REMOVE targets: REMOVE var.prop or REMOVE var:Label
    for m in _RE_REMOVE_TARGET.finditer(segment):
        targets.add(m.group(1).lower())
    # Fail-closed: if segment has destructive ops but we found no targets,
    # return None to signal "cannot determine safety"
    if has_destructive and not targets:
        return None
    return targets


def _check_destructive(cypher: str) -> None:
    """Raise GraphError if cypher is a bulk-destructive operation on a prod graph.

    Safe to call unconditionally — no-ops on local endpoints or non-destructive queries.

    Validation strategy:
    1. Strip strings and comments (preserve backtick identifiers)
    2. Split on semicolons (statement boundaries)
    3. Split each statement on WITH (variable-scope boundaries)
    4. For each WITH-segment containing DELETE/REMOVE/SET-wipe, require
       an ID constraint inside a node pattern (...{id:}...) in that segment
       OR in any prior segment PROVIDED the current segment does not
       introduce a new MATCH/OPTIONAL MATCH (which creates unbound variables
       that the prior ID does not constrain).
    5. Backtick content (except `~id`) is neutralized before ID check
    """
    if _is_local_endpoint():
        return
    # Strip string literals and comments to prevent bypass
    stripped = _strip_non_code(cypher)
    # Split on semicolons (statement boundaries)
    for stmt in stripped.split(';'):
        stmt = stmt.strip()
        if not stmt:
            continue
        # Split on WITH (variable-scope boundaries)
        # First neutralize STARTS WITH / ENDS WITH (compound operators, not scope boundaries)
        stmt_clean = _RE_COMPOUND_WITH.sub(r'\1_WITH', stmt)
        segments = _RE_WITH_BOUNDARY.split(stmt_clean)
        # Track whether any segment has an ID constraint — WITH propagates
        # variable identity, so an ID-bound MATCH in an earlier segment
        # means variables carried through WITH are still identity-constrained,
        # BUT ONLY IF the current segment doesn't introduce new unbound
        # patterns via MATCH/OPTIONAL MATCH.
        id_seen = False
        id_bound_vars = set()  # variable names known to be ID-constrained
        for seg in segments:
            seg_neutralized = _neutralize_backticks(seg)
            has_id = _segment_has_id(seg)
            match_count = len(_RE_NEW_MATCH.findall(seg_neutralized))
            # Collect ID-bound variable names from this segment
            seg_id_vars = _extract_id_bound_vars(seg)
            id_bound_vars |= seg_id_vars
            # Propagation logic: id_seen carries forward ONLY from segments
            # where ALL patterns are ID-constrained. A segment with {id:} and
            # exactly 1 MATCH/MERGE is the ID-binding pattern itself — safe
            # to propagate. A segment with {id:} but 2+ MATCH keywords has
            # additional patterns (OPTIONAL MATCH, comma-MATCH) that may
            # introduce unbound variables — safe for its own ops but not
            # safe to propagate.
            if has_id and match_count <= 1:
                id_seen = True  # pure ID-binding segment — safe to propagate
            elif match_count > 0 and not has_id:
                id_seen = False  # new unbound patterns invalidate prior IDs
            elif has_id and match_count > 1:
                id_seen = False  # mixed: has ID but also extra patterns
            # (segments with no MATCH and no ID leave id_seen unchanged)
            if not _RE_DESTRUCTIVE.search(seg_neutralized) and not _RE_SET_WIPE.search(seg_neutralized):
                continue
            # Segment has DELETE, REMOVE, or SET wipe — check safety
            if has_id:
                continue  # has its own ID constraint — safe for same-segment ops
            # No local ID. Check if prior segment had ID AND this segment
            # does not introduce new unbound variables via MATCH.
            if id_seen and match_count == 0:
                # Heuristic says safe (propagated from earlier ID-bound segment).
                # Apply variable tracking as additional check: verify that
                # the destructive targets are actually in the ID-bound set.
                targets = _extract_destructive_targets(seg)
                if targets is None:
                    raise GraphError(
                        "BLOCKED: Cannot determine destructive operation targets. "
                        "Only local endpoints (localhost/127.0.0.1/[::1]) permit bulk operations."
                    )
                if targets and not targets <= id_bound_vars:
                    raise GraphError(
                        "BLOCKED: DELETE/SET target variable not ID-constrained. "
                        f"Targets {targets - id_bound_vars} not in ID-bound set "
                        f"{id_bound_vars}. "
                        "Only local endpoints (localhost/127.0.0.1/[::1]) permit bulk operations."
                    )
                continue  # all targets verified ID-bound
            raise GraphError(
                "BLOCKED: Unbounded DELETE/REMOVE/SET forbidden on production graphs. "
                "All destructive operations must constrain target nodes by identity "
                "({id: $param} or {`~id`: $param}). "
                "Only local endpoints (localhost/127.0.0.1/[::1]) permit bulk operations."
            )


# ---------------------------------------------------------------------------
# ConflictException retry — opt-in per-query retry for MVCC conflicts
# ---------------------------------------------------------------------------
_CONFLICT_MAX_RETRIES = 3       # up to 3 retries (4 total attempts)
_CONFLICT_BASE_DELAY  = 0.100   # 100 ms base; backoff: base * 2^attempt + jitter

# ---------------------------------------------------------------------------
# Backfill v2 attempt fence (an env-armed fence hook) and request budget
# ---------------------------------------------------------------------------
# Both are off unless a backfill v2 executor turns them on in its own process
# (``neptune_memory.backfill.executor``): without NM_BF2_FENCE=1 the query is
# sent byte-unchanged, and with no budget installed nothing waits.

class LeaseLost(Exception):
    """The backfill v2 attempt this process runs has lost its lease: its task
    is no longer ``active`` or its generation moved past the one the attempt
    claimed (reaped, requeued, finished elsewhere).

    Not a :class:`GraphError`, so the tools' error wrapper
    (``server._handle_graph_errors``) lets it through to the executor, which
    writes nothing more and exits.
    """


#: Turns the fence on; set only by the v2 executor.
FENCE_ENV = "NM_BF2_FENCE"
#: The task and the generation the fence guards (the task id and
#: its ``memory:dispatch_gen``).
FENCE_TASK_ENV = "NEPTUNE_TASK_ID"
FENCE_GEN_ENV = "NEPTUNE_DISPATCH_GEN"

# Write classification: the same pattern as the GraphQuery audit's
# ``server._RE_CYPHER_MAY_WRITE`` (over-inclusive: a read it guards costs
# nothing on a live lease). ``test_bf2_exec`` pins the two equal.
_RE_FENCE_MAY_WRITE = _re.compile(
    r'\b(CREATE|MERGE|SET|DELETE|REMOVE|DROP|LOAD|CALL|FOREACH)\b', _re.IGNORECASE)
_RE_FENCE_UNION = _re.compile(r'\bUNION\b', _re.IGNORECASE)
#: The phase-1 guard prefixed to a fenced write (env fence hook): zero rows
#: when the lease is gone, so nothing after it runs. The task must be
#: ``active`` with both generations equal to the attempt's, the same CAS as
#: ``server._task_update_fenced``.
_FENCE_GUARD = (
    f"MATCH (nmFenceT {{id: $nmFenceTid}})-[:`{MEMORY_STATUS}`]->({{id: $nmFenceActive}}) "
    f"WHERE coalesce(nmFenceT.`{MEMORY_DISPATCH_GEN}`, 0) = $nmFenceGen "
    f"AND coalesce(nmFenceT.`{MEMORY_CLAIMED_GEN}`, 0) = $nmFenceGen "
    f"WITH 1 AS nmFence\n")
#: The one bounded task read after a fenced write returned zero
#: rows (zero rows alone is ambiguous).
_FENCE_READ = (
    f"MATCH (t {{id: $nmFenceTid}}) OPTIONAL MATCH (t)-[:`{MEMORY_STATUS}`]->(s) "
    f"RETURN coalesce(t.`{MEMORY_DISPATCH_GEN}`, 0) AS g, "
    f"coalesce(t.`{MEMORY_CLAIMED_GEN}`, 0) AS c, s.id AS s LIMIT 1")
_FENCE_PARAMS = ("nmFenceTid", "nmFenceGen", "nmFenceActive")

_fence_local = threading.local()
_fence_lock = threading.Lock()
#: (task, gen) once a fenced write found the lease lost: every later fenced
#: write of that attempt is refused without a round trip.
_fence_lost: Optional[tuple] = None

#: Called once before every graph request this process sends (each
#: ``execute_query``, retries included); it may wait. None = no budget.
_request_budget = None


def _set_request_budget(take) -> object:
    """Install ``take()`` as this process's graph request budget (None
    removes it); returns the one it replaces."""
    global _request_budget
    prev, _request_budget = _request_budget, take
    return prev


def _fence_arm(task_iri: str, gen: int) -> dict:
    """Turn the attempt fence on in this process for ``task_iri`` at ``gen``;
    returns what :func:`_fence_disarm` restores."""
    global _fence_lost
    if isinstance(gen, bool) or not isinstance(gen, int) or gen < 1 or not task_iri:
        raise GraphError("the attempt fence needs the task and its claimed generation")
    saved = {k: os.environ.get(k) for k in (FENCE_ENV, FENCE_TASK_ENV, FENCE_GEN_ENV)}
    with _fence_lock:
        _fence_lost = None
    os.environ[FENCE_TASK_ENV] = task_iri
    os.environ[FENCE_GEN_ENV] = str(gen)
    os.environ[FENCE_ENV] = "1"
    return saved


def _fence_disarm(saved: Optional[dict]) -> None:
    """Restore the environment :func:`_fence_arm` changed (idempotent)."""
    if not saved:
        return
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


class _fence_exempt:
    """Writes on this thread inside the block are not fenced: for a write
    that carries its own lease CAS (``server._task_update_fenced``), whose
    zero rows already mean "lease lost"."""

    def __enter__(self):
        _fence_local.exempt = getattr(_fence_local, "exempt", 0) + 1
        return self

    def __exit__(self, *exc):
        _fence_local.exempt -= 1
        return False


def _fence_target(cypher) -> Optional[tuple]:
    """(task, gen) when this query must pass the attempt fence, else None."""
    if os.environ.get(FENCE_ENV) != "1" or getattr(_fence_local, "exempt", 0):
        return None
    if isinstance(cypher, str) and not _RE_FENCE_MAY_WRITE.search(cypher):
        return None
    tid, raw = os.environ.get(FENCE_TASK_ENV), os.environ.get(FENCE_GEN_ENV)
    try:
        gen = int(raw or "")
    except ValueError:
        gen = 0
    if not tid or gen < 1:
        # Armed without its task: fail closed, nothing is written.
        raise LeaseLost("the attempt fence is on without its task and generation")
    return _resolve_id(tid), gen


def _fence_holds(tid: str, gen: int) -> bool:
    rows = _send_query(_FENCE_READ, {"nmFenceTid": tid})
    if not rows:
        return False
    r = rows[0]
    return r.get("s") == STATUS_ACTIVE and r.get("g") == gen and r.get("c") == gen


def _fence_lose(tid: str, gen: int) -> None:
    global _fence_lost
    with _fence_lock:
        _fence_lost = (tid, gen)
    raise LeaseLost("the task's lease was lost; this write was not made")


def _fenced_query(cypher: str, params: Optional[dict], tid: str, gen: int) -> list[dict]:
    """A write of a fenced attempt (env fence hook): the guard is
    prefixed, so a stale attempt's batch writes nothing. Zero rows -> one
    bounded task read; :class:`LeaseLost` only if the guard no longer holds,
    else the zero rows are the query's own result (a CAS miss)."""
    with _fence_lock:
        lost = _fence_lost == (tid, gen)
    if lost:
        raise LeaseLost("the task's lease was lost; this write was not made")
    if params and any(k in params for k in _FENCE_PARAMS):
        raise GraphError("query parameters collide with the attempt fence")
    if _RE_FENCE_UNION.search(_strip_non_code(cypher)):
        # A prefix would guard the first branch only. Checked first instead:
        # the same one-batch window as the guard's own snapshot.
        if not _fence_holds(tid, gen):
            _fence_lose(tid, gen)
        return _send_query(cypher, params)
    p = dict(params or {})
    p.update(nmFenceTid=tid, nmFenceGen=gen, nmFenceActive=STATUS_ACTIVE)
    rows = _send_query(_FENCE_GUARD + cypher, p)
    if rows or _fence_holds(tid, gen):
        return rows
    _fence_lose(tid, gen)


def _raw_query(cypher: str, params: Optional[dict] = None) -> list[dict]:
    """Execute query without ETag check (for internal use)."""
    _check_destructive(cypher)
    fence = _fence_target(cypher)
    if fence is not None:
        return _fenced_query(cypher, params, *fence)
    return _send_query(cypher, params)


def _send_query(cypher: str, params: Optional[dict] = None) -> list[dict]:
    """Send one query (``_raw_query``'s body; every request passes the
    request budget, when one is installed, just before it is sent)."""
    _echo_ops.append(_re.sub(r'\[[-\d.,e+ ]{100,}\]', '[...]', cypher))
    client, graph_id = _get_client()
    kw = {"graphIdentifier": graph_id, "queryString": cypher, "language": "OPEN_CYPHER",
          "planCache": "DISABLED"}  # FIXME: remove when NA query plan cache bug is fixed (#46)
    if params: kw["parameters"] = params
    if _request_budget is not None:
        _request_budget()  # before the timer: a wait is not graph time
    _t0 = time.time()
    try:
        try:
            result = json.loads(client.execute_query(**kw)["payload"].read()).get("results", [])
            return result
        except client.exceptions.AccessDeniedException:
            pass  # fall through to retry
        except Exception as e:
            if _is_credential_error(e):
                pass  # fall through to retry
            else:
                raise
        _refresh_credentials_for_retry()
        client, graph_id = _get_client()
        kw["graphIdentifier"] = graph_id
        try:
            if _request_budget is not None:
                _request_budget()  # the retry is a second request
            result = json.loads(client.execute_query(**kw)["payload"].read()).get("results", [])
        except Exception as e:
            raise RuntimeError(
                f"Credential retry failed: {_sanitize_error(str(e))}\nRun:\n  {_credential_hint()}") from e
        return result
    finally:
        _elapsed = int((time.time() - _t0) * 1000)
        try:
            _timing.neptune_ms = (getattr(_timing, 'neptune_ms', 0) or 0) + _elapsed
            _timing.neptune_count = (getattr(_timing, 'neptune_count', 0) or 0) + 1
        except Exception:
            pass

def _query(cypher: str, params: Optional[dict] = None, *,
           retry_on_conflict: bool = False) -> list[dict]:
    """Execute query with ETag compatibility check.

    retry_on_conflict: If True, retry on Neptune ConflictException with
    exponential backoff (up to 3 retries).  Only enable when the query is:
      (a) idempotent (MERGE-based), OR
      (b) a single atomic transaction with a precondition MATCH that
          will fail cleanly if a prior attempt already committed.
    Do NOT enable for blind CREATEs in multi-statement sequences where
    the caller has non-rollback side effects between queries.

    Callers should use _query_read() or _query_write() instead of
    calling _query() directly.  This function is the shared engine.
    """
    _check_graph_versions()
    if not retry_on_conflict:
        return _raw_query(cypher, params)
    last_exc: Exception | None = None
    for attempt in range(_CONFLICT_MAX_RETRIES + 1):
        try:
            return _raw_query(cypher, params)
        except Exception as e:
            if not _is_conflict(e):
                raise
            last_exc = e
            if attempt < _CONFLICT_MAX_RETRIES:
                delay = _CONFLICT_BASE_DELAY * (2 ** attempt) + _random.uniform(0, _CONFLICT_BASE_DELAY)
                _log.warning("ConflictException (attempt %d/%d), retrying in %.3fs",
                             attempt + 1, _CONFLICT_MAX_RETRIES + 1, delay)
                time.sleep(delay)
    raise ConflictRetryExhausted(
        f"ConflictException after {_CONFLICT_MAX_RETRIES} retries: "
        f"{_sanitize_error(str(last_exc))}")


def _query_read(cypher: str, params: Optional[dict] = None) -> list[dict]:
    """Execute a read-only query with automatic conflict retry.

    Reads are idempotent — always safe to retry on ConflictException.
    Use for all MATCH/RETURN queries with no side effects.
    """
    return _query(cypher, params, retry_on_conflict=True)


def _is_vlp_planner_crash(e: Exception) -> bool:
    """True if *e* is the P8 VERTEX_LOOKUP planner bug.

    The P8 query planner nondeterministically selects VERTEX_LOOKUP for
    VLP expansion when CSS statistics are stale (high churn rate).  The
    iterator doesn't support this access method and the server returns:

        InternalServerException: Operation terminated (internal error)

    This is a transient planner mis-selection, not a data error — the
    next attempt will likely use a different plan.  Filed as a P8 engine
    bug; this detection exists solely to enable targeted retry and MUST
    be removed when the engine fix ships.
    """
    if hasattr(e, 'response'):
        code = e.response.get('Error', {}).get('Code', '')
        if code != 'InternalServerException':
            return False
        msg = e.response.get('Error', {}).get('Message', '')
        return 'Operation terminated' in msg
    return (type(e).__name__ == 'InternalServerException'
            and 'Operation terminated' in str(e))


def _vlp_query_read(cypher: str, params: Optional[dict] = None) -> list[dict]:
    """Execute a VLP (variable-length path) read query with targeted retry.

    Retries on BOTH ConflictException (MVCC contention, via _query_read)
    AND the P8 VERTEX_LOOKUP planner bug (InternalServerException with
    "Operation terminated").  Up to 4 attempts with exponential backoff
    (2s, 4s, 8s — total span ~14s) to outlast the CSS recompute window,
    which can exceed 5s on local containers under test load.

    WORKAROUND — must be removed when P8 fixes the VERTEX_LOOKUP planner
    bug.  Only use at VLP call sites, never for general reads.
    """
    last_exc = None
    for attempt in range(4):
        try:
            return _query_read(cypher, params)
        except Exception as e:
            if _is_vlp_planner_crash(e):
                import logging
                logging.getLogger(__name__).warning(
                    "VLP planner crash, attempt %d/4: %s",
                    attempt + 1, _sanitize_error(str(e)))
                last_exc = e
                if attempt < 3:  # don't sleep after last attempt
                    import time
                    time.sleep(2 * (2 ** attempt))  # exponential: 2s, 4s, 8s
                continue
            raise
    raise last_exc  # type: ignore[misc]


def _query_write(cypher: str, params: Optional[dict] = None, *,
                 retry_on_conflict: bool = False) -> list[dict]:
    """Execute a write query (CREATE/MERGE/SET/DELETE).

    Default: no retry (blind CREATEs are not idempotent).
    Pass retry_on_conflict=True for idempotent writes (MERGE-based)
    or CAS-guarded patterns where a failed MATCH prevents duplicates.
    """
    return _query(cypher, params, retry_on_conflict=retry_on_conflict)


# ---------------------------------------------------------------------------
# Task-type closure — VLP for rdfs:subClassOf hierarchy
# ---------------------------------------------------------------------------
_task_type_labels: list | None = None

def _get_task_type_labels() -> list[str]:
    """VLP: all types that are Task or rdfs:subClassOf* Task."""
    global _task_type_labels
    if _task_type_labels is None:
        # Use WITH DISTINCT ... collect() instead of collect(DISTINCT) —
        # Neptune best practice: avoids VERTEX_LOOKUP planner crash
        query = (
            f"MATCH (sub)-[:`{RDFS_SUB_CLASS_OF}`*0..]->(root {{id: $root}}) "
            f"WITH DISTINCT sub.id AS sid "
            f"RETURN collect(sid) AS labels"
        )
        try:
            rows = _vlp_query_read(query, {"root": MEMORY_TASK})
        except RuntimeError as exc:
            # Fallback only for un-bootstrapped graph; re-raise schema mismatch/credentials
            if "no schema version" not in str(exc).lower():
                raise
            rows = _raw_query(query, {"root": MEMORY_TASK})
        _task_type_labels = rows[0]["labels"] if rows and rows[0].get("labels") else [MEMORY_TASK]
    return _task_type_labels

def _task_label_match(var: str = "t") -> str:
    """Cypher WHERE fragment: label check via backtick-quoted OR.

    Returns e.g. ``(t:`<MEMORY>Task` OR t:`<MEMORY>Bug`)`` (full vocabulary
    IRIs, never prefixed short names) for use in WHERE clauses. Neptune
    Analytics supports node:`IRI` as boolean.
    """
    labels = _get_task_type_labels()
    if len(labels) == 1:
        return f"{var}:`{labels[0]}`"
    return "(" + " OR ".join(f"{var}:`{lbl}`" for lbl in labels) + ")"

# ---------------------------------------------------------------------------
# CypherBatch — atomic multi-statement accumulator
# ---------------------------------------------------------------------------

def _validate_embedding(emb: list) -> None:
    """Raise if embedding contains non-numeric values (defense-in-depth)."""
    if not all(isinstance(x, (int, float)) for x in emb):
        raise GraphError("Invalid embedding vector: non-numeric values")


def _validate_iri_for_cypher(iri: str) -> None:
    """Raise if IRI contains characters that could break Cypher backtick quoting."""
    if '`' in iri or '\n' in iri or '\r' in iri or '\x00' in iri:
        raise GraphError(f"Invalid IRI for Cypher interpolation: {iri!r}")


class CypherBatch:
    """Accumulate Cypher statements, execute as one atomic transaction.

    Each add() call appends a (cypher, params) fragment.  Parameters are
    auto-namespaced ($x → $x_0, $x_1, ...) to avoid collisions across
    fragments.  build() joins fragments with WITH 1 AS _ and returns
    (combined_cypher, combined_params).  execute() sends one request.
    """

    def __init__(self):
        self._stmts: list[str] = []
        self._params: dict = {}
        self._seq = 0
        self._last_is_with = False  # embed_deferred sets True; add() resets

    def add(self, cypher: str, params: dict | None = None) -> "CypherBatch":
        _check_destructive(cypher)
        self._last_is_with = False  # non-embed statement resets the flag
        if params:
            ns = self._seq
            self._seq += 1
            stmt = cypher
            new = {}
            # Sort longest-first to prevent substring collision ($s vs $src)
            for k in sorted(params, key=len, reverse=True):
                nk = f"{k}_{ns}"
                stmt = _re.sub(rf'\${_re.escape(k)}(?![a-zA-Z0-9_])', f'${nk}', stmt)
                new[nk] = params[k]
            self._stmts.append(stmt)
            self._params.update(new)
        else:
            self._stmts.append(cypher)
        return self

    def embed(self, node_id: str, text: str) -> "CypherBatch":
        """Embed text and append vector upsert as last batch statement.

        WARNING: The YIELD/RETURN in this statement means it MUST be the
        last statement in the batch. Use embed_deferred() for mid-batch embeds.
        """
        emb = _embed(text)
        _validate_embedding(emb)
        emb_str = "[" + ",".join(str(x) for x in emb) + "]"
        self.add(
            f"MATCH (n {{id: $nid}}) WITH n "
            f"CALL neptune.algo.vectors.upsert(n, {emb_str}) YIELD success RETURN success",
            {"nid": node_id})
        return self

    def embed_deferred(self, node_id: str, text: str) -> "CypherBatch":
        """Embed text as a mid-batch statement (no RETURN — safe to chain).

        Ends with WITH (not RETURN) so subsequent statements can follow.
        build() appends a terminal RETURN if this is the last statement.
        """
        emb = _embed(text)
        _validate_embedding(emb)
        emb_str = "[" + ",".join(str(x) for x in emb) + "]"
        self.add(
            f"MATCH (n {{id: $nid}}) WITH n "
            f"CALL neptune.algo.vectors.upsert(n, {emb_str}) YIELD success "
            f"WITH success AS _embed_ok",
            {"nid": node_id})
        self._last_is_with = True
        return self

    def build(self) -> tuple[str, dict]:
        """Return (combined_cypher, combined_params) without executing."""
        if not self._stmts:
            return ("", {})
        joined = "\nWITH 1 AS _\n".join(self._stmts)
        # Neptune requires the query to end with RETURN or an update clause.
        # embed_deferred ends with WITH for chaining — if it's the last
        # statement, append a terminal RETURN so Neptune accepts the query.
        if self._last_is_with:
            joined += "\nRETURN 1 AS _batch_ok"
        return (joined, dict(self._params))

    def execute(self, *, retry_on_conflict: bool = False) -> list[dict]:
        """Execute all accumulated statements as one atomic request.

        retry_on_conflict: If True, retry the entire batch on Neptune
        ConflictException.  Safe because the batch is atomic — either
        all statements committed or none did (MVCC rollback guarantee).
        """
        cypher, params = self.build()
        if not cypher:
            return []
        return _query(cypher, params if params else None,
                      retry_on_conflict=retry_on_conflict)

    def __len__(self):
        return len(self._stmts)

# ---------------------------------------------------------------------------
# Identity helpers
# ---------------------------------------------------------------------------

def _now():
    dt = datetime.now(timezone.utc)
    return dt.strftime('%Y-%m-%dT%H:%M:%S.') + dt.strftime('%f')[:3] + 'Z'
def _id(prefix): return f"{prefix}{uuid.uuid4().hex[:8]}"

def _iri(type_prefix, local_name):
    """Build a full IRI using graph endpoint as @base per ARCHITECTURE.md."""
    return f"{_graph_endpoint()}/{type_prefix}/{local_name}"

# Resolve IDs: accept localName (I-00008000), prefix:name, or full IRI
_LOCAL_PREFIX_MAP = {
    "I-": "issue", "P-": "position", "A-": "argument", "EV-": "evidence",
    "E-": "episode", "D-": "decision", "PR-": "procedure", "R-": "resource",
    "AN-": "annotation", "CT-": "concept", "CN-": "constraint",
    "S-": "scope", "T-": "task", "s-": "session", "int-": "interaction",
    "U-": "actor", "AG-": "actor", "ORG-": "actor",
    "AR-": "agent-run",
    # CreateEntity mints ids under entity/X-{hex8} when the document supplies
    # no @id — without this row those nodes are only addressable by full IRI
    # (ScopeAddMember(entity="X-...") failed on live SourceRegistration nodes).
    "X-": "entity",
}

def _resolve_id(id_str):
    """Resolve any entity reference to a full IRI.

    Accepted forms (using a Task as example):
        T-00008011                          bare local name
        task/T-00008011                     path form (type + local name)
        https://{endpoint}/task/T-00008011  full IRI
        memory:Task                         prefix:name (vocabulary term)
    """
    if not id_str:
        return id_str
    if id_str.startswith("https://") or id_str.startswith("urn:") or id_str.startswith("http://"):
        return id_str
    if ":" in id_str and not any(id_str.startswith(p) for p in _LOCAL_PREFIX_MAP):
        prefix, local = id_str.split(":", 1)
        base = _JSONLD_CONTEXT.get(prefix)
        if base and isinstance(base, str):
            return f"{base}{local}"
    for prefix, type_path in _LOCAL_PREFIX_MAP.items():
        if id_str.startswith(f"{type_path}/{prefix}"):
            return _iri(type_path, id_str[len(type_path) + 1:])
    for prefix, type_path in _LOCAL_PREFIX_MAP.items():
        if id_str.startswith(prefix):
            return _iri(type_path, id_str)
    raise GraphError(
        f"Cannot resolve ID '{id_str}'. Expected: bare ID (e.g. T-xxx), "
        f"path form (e.g. task/T-xxx), full IRI, or prefix:name. "
        f"Valid prefixes: {', '.join(sorted(_LOCAL_PREFIX_MAP.keys()))}")


# ---------------------------------------------------------------------------
# Public read API — for integrations (e.g. a UI) that read the graph directly
# ---------------------------------------------------------------------------

# Clauses that change the graph. CALL is refused too: some Neptune Analytics
# procedures write (the .mutate algorithm variants, neptune.algo.vectors.upsert,
# neptune.load). A word is a clause only when it is not part of a name, a
# property (n.created) or a parameter ($set).
_RE_WRITE_CLAUSE = _re.compile(
    r'(?<![\w.$])(CREATE|MERGE|SET|DELETE|REMOVE|CALL)(?!\w)', _re.IGNORECASE)


def read_query(cypher: str, params: Optional[dict] = None) -> list[dict]:
    """Run one read-only openCypher query and return its rows as plain dicts.

    It refuses mutating clauses (CREATE, MERGE, SET, DELETE, REMOVE) and
    procedure calls (CALL), raising GraphError before anything is sent, so it
    is safe to use from integrations. Text inside string literals, comments
    and backtick-quoted names is not checked. Like the core's own reads, it
    requires the graph's schema version and retries a ConflictException.

    What it does not do:
    - It is a low-level read path, not a framed JSON-LD API response: rows
      come back as Neptune returns them (full IRIs as keys and values), with
      no @context, compaction or echo.
    - Reads do not appear in per-tool telemetry (only MCP tool calls do).
    - The information architecture's reader rules stay with the caller: a
      missing status edge means active, and scope queries follow
      skos:narrower.
    """
    code = _RE_BACKTICK_CONTENT.sub("``", _strip_non_code(cypher))
    found = _RE_WRITE_CLAUSE.search(code)
    if found:
        raise GraphError(f"read_query refuses {found.group(1).upper()}: "
                         "it runs read-only queries")
    return _query_read(cypher, params)


def resolve_id(ref: str) -> str:
    """Turn an entity reference into this graph's full IRI.

    Accepts the path form (kind/local, e.g. task/T-00008011), a bare id
    (T-00008011) or a prefix:name vocabulary term; a full IRI is returned
    unchanged. Raises GraphError for a reference it cannot resolve. The
    public form of _resolve_id.
    """
    return _resolve_id(ref)

# Entity ID generators — return full IRIs (subjects), not bare local names
def _issue_id():      return _iri("issue",      _id("I-"))
def _position_id():   return _iri("position",   _id("P-"))
def _argument_id():   return _iri("argument",   _id("A-"))
def _evidence_id():   return _iri("evidence",   _id("EV-"))
def _episode_id():    return _iri("episode",    _id("E-"))
def _decision_id():   return _iri("decision",   _id("D-"))
def _procedure_id():  return _iri("procedure",  _id("PR-"))
def _resource_id():   return _iri("resource",   _id("R-"))
def _annotation_id(): return _iri("annotation", _id("AN-"))
def _concept_id():    return _iri("concept",    _id("CT-"))
def _deterministic_concept_id(norm_label: str, scheme_iri: str) -> str:
    """Deterministic concept ID from (label, scheme) — MERGE-safe.

    Two callers with the same normalized label and scheme produce the
    same ID, eliminating the TOCTOU window in TagCreate.  Uses SHA-256
    truncated to 16 hex chars (64 bits) — birthday-bound collision at
    ~4 billion concepts, far beyond expected scale.
    """
    import hashlib
    h = hashlib.sha256(f"{norm_label}\0{scheme_iri}".encode()).hexdigest()[:16]
    return _iri("concept", f"CT-{h}")
def _constraint_id(): return _iri("constraint", _id("CN-"))
def _scope_id():      return _iri("scope",      _id("S-"))
def _task_id():       return _iri("task",       _id("T-"))
def _person_id():     return _iri("actor",      _id("U-"))
def _agent_node_id(): return _iri("actor",      _id("AG-"))
def _org_id():        return _iri("actor",      _id("ORG-"))

# ---------------------------------------------------------------------------
# GraphVersion ETag check (cached)
# ---------------------------------------------------------------------------

_gv_cache = None
_gv_cache_ts = 0.0
_GV_TTL = 60  # seconds
#: (rows, monotonic time) of the required GraphVersion's embedding identity:
#: [{"model", "state"}]. Filled by _check_graph_versions and by the first
#: _embed in a process, trusted for _GV_TTL, dropped on any EmbeddingError.
_embedding_identity = None

def _check_graph_versions():
    """Check that graph has a compatible schema version. Cached with TTL.

    Also revalidates agent and person node caches on TTL expiry — if
    either node was deleted (e.g., via GraphQuery), the cache is reset
    so _ensure_agent_node / _ensure_person_node will recreate on next call.
    """
    global _gv_cache, _gv_cache_ts, _agent_node_id_cached, _person_node_id_cached, _session_id_cached
    global _embedding_identity
    t = time.time()
    if _gv_cache is not None and (t - _gv_cache_ts) < _GV_TTL:
        return
    rows = _raw_query(
        f"MATCH (gv:`{MEMORY_GRAPH_VERSION}`) "
        f"WHERE gv.status IN [$gv_active, $gv_expand] "
        f"RETURN gv.id AS id, gv.`{MEMORY_EMBEDDING_MODEL}` AS emb_model, gv.status AS status, "
        f"gv.`{MEMORY_EMBEDDING_STATE}` AS emb_state",
        {"gv_active": GV_ACTIVE, "gv_expand": GV_EXPAND})
    versions = {r["id"] for r in rows} - KNOWN_GRAPH_VERSION_MARKERS
    # Revalidate agent node cache (before caching versions — if validation
    # fails and caller catches, we don't want a stale cache)
    if _agent_node_id_cached:
        a_rows = _raw_query(f"MATCH (a {{id: $id}}) RETURN a.id AS id",
                            {"id": _agent_node_id_cached})
        if not a_rows:
            _agent_node_id_cached = None
            # Preserve "" warn-once sentinel — only reset real Person IRI
            if _person_node_id_cached and _person_node_id_cached != "":
                _person_node_id_cached = None
            _session_id_cached = _SESSION_UNRESOLVED
    if _person_node_id_cached:
        p_rows = _raw_query(f"MATCH (p {{id: $id}}) RETURN p.id AS id",
                            {"id": _person_node_id_cached})
        if not p_rows:
            _person_node_id_cached = None
    if not versions:
        raise RuntimeError(
            f"Graph has no schema version. This server requires: {REQUIRED_GRAPH_VERSION}.\n"
            f"Run bin/setup to bootstrap the graph before starting the server:\n"
            f"  NEPTUNE_GRAPH_ID=$NEPTUNE_GRAPH_ID python3 bin/setup")
    if REQUIRED_GRAPH_VERSION not in versions:
        raise RuntimeError(
            f"Graph schema mismatch. Graph has: {versions}. "
            f"This server requires: {REQUIRED_GRAPH_VERSION} (server {SERVER_VERSION}).\n"
            f"The graph needs migration. See bin/migrations/README.md for instructions:\n"
            f"  python3 bin/migrations/001_v1_to_v2.py migrate --dry-run --source-url <endpoint>\n"
            f"  python3 bin/migrations/001_v1_to_v2.py migrate --i-have-a-backup")
    if len(versions) > 1:
        # Allow expand/contract: exactly 2 versions where the non-required has expand status
        has_expand = any(r["status"] == GV_EXPAND for r in rows if r["id"] != REQUIRED_GRAPH_VERSION)
        if not (len(versions) == 2 and REQUIRED_GRAPH_VERSION in versions and has_expand):
            raise RuntimeError(
                f"Multiple active graph versions: {versions}. "
                f"This server requires exactly {REQUIRED_GRAPH_VERSION}.\n"
                f"Resolve to a single version before restarting.")
    # Cache only after all validation passes (prevents cache poisoning if
    # caller catches RuntimeError — next call would skip checks)
    _gv_cache = versions
    _gv_cache_ts = t
    # The same read gives the embedding identity: _embed then needs no query.
    _embedding_identity = ([{"model": r.get("emb_model"), "state": r.get("emb_state")}
                            for r in rows if r["id"] == REQUIRED_GRAPH_VERSION],
                           time.monotonic())

# ---------------------------------------------------------------------------
# RDF type and predicate IRIs
# ---------------------------------------------------------------------------
_TYPE_ID_GEN = None
def _get_type_id_gen():
    global _TYPE_ID_GEN
    if _TYPE_ID_GEN is None:
        def _version_reject():
            raise GraphError("Version nodes are created by the versioned *Update tools, not CreateEntity")
        _TYPE_ID_GEN = {
            IBIS_ISSUE: _issue_id, IBIS_POSITION: _position_id, IBIS_ARGUMENT: _argument_id,
            MEMORY_EVIDENCE: _evidence_id, MEMORY_EPISODE: _episode_id, MEMORY_DECISION: _decision_id,
            MEMORY_PROCEDURE: _procedure_id, MEMORY_RESOURCE: _resource_id, MEMORY_CONSTRAINT: _constraint_id,
            MEMORY_TASK: _task_id,
            MEMORY_PROC_VER: _version_reject, MEMORY_RESOURCE_VER: _version_reject,
            MEMORY_CONSTRAINT_VER: _version_reject, MEMORY_DECISION_VER: _version_reject,
            MEMORY_WORKSPACE: _scope_id, MEMORY_PROJECT: _scope_id,
            MEMORY_FEATURE: _scope_id, MEMORY_COMPONENT: _scope_id,
            MEMORY_FOCUS: _scope_id,
            MEMORY_INITIATIVE: _scope_id, MEMORY_EPIC: _scope_id,
            MEMORY_SPRINT: _scope_id, MEMORY_MILESTONE: _scope_id,
            PROV_PERSON: _person_id, PROV_SOFTWARE_AGENT: _agent_node_id,
            ORG_ORGANIZATION: _org_id,
            MEMORY_ROOM: _org_id,
        }
    return _TYPE_ID_GEN

# ---------------------------------------------------------------------------
# JSON-LD core — open-world entity storage
# ---------------------------------------------------------------------------

def _expand_term(term, ctx=None):
    """Expand a term using a JSON-LD context."""
    if not term:
        return term
    if term.startswith("http") or term.startswith("urn:"):
        return term
    ctx = ctx or _JSONLD_CONTEXT
    if term in ctx:
        v = ctx[term]
        if isinstance(v, str) and not v.startswith("@"):
            return v
        if isinstance(v, dict) and "@id" in v:
            return v["@id"]
    if ":" in term:
        prefix, local = term.split(":", 1)
        base = ctx.get(prefix)
        if base and isinstance(base, str):
            return f"{base}{local}"
    return term

def _is_ref_prop(key: str, ctx: dict) -> bool:
    """Return True if the context declares this key as @type: @id (a reference/edge)."""
    entry = ctx.get(key)
    if isinstance(entry, dict) and entry.get("@type") == "@id":
        return True
    for v in ctx.values():
        if isinstance(v, dict) and v.get("@type") == "@id" and v.get("@id") == key:
            return True
    return False


def _validate_edge(source_id: str, edge_iri: str, target_id: str) -> list[str]:
    """Validate an edge against EDGE_SCHEMA by checking source/target node types.

    Internal to _store_edge. Returns list of error strings (empty = valid).
    Existence checks are UNCONDITIONAL — even (None, None) edges verify nodes exist.
    """
    import neptune_memory.ia_schema as S
    if edge_iri not in S.KNOWN_EDGES:
        return [f"Unknown edge type: {edge_iri}"]
    domain, range_ = S.EDGE_SCHEMA[edge_iri]
    errors = []
    # Source existence (unconditional)
    src_rows = _query_read("MATCH (n {id: $id}) RETURN labels(n) AS labels", {"id": source_id})
    if not src_rows:
        return [f"Source node not found: {source_id}"]
    # Target existence (unconditional)
    tgt_rows = _query_read("MATCH (n {id: $id}) RETURN labels(n) AS labels", {"id": target_id})
    if not tgt_rows:
        return [f"Target node not found: {target_id}"]
    # Domain check (when constrained)
    if domain is not None:
        src_labels = set(src_rows[0]["labels"])
        if not src_labels & domain:
            errors.append(f"Source {source_id} has labels {src_labels}, edge {edge_iri} requires {domain}")
    # Range check (when constrained)
    if range_ is not None:
        tgt_labels = set(tgt_rows[0]["labels"])
        if not tgt_labels & range_:
            errors.append(f"Target {target_id} has labels {tgt_labels}, edge {edge_iri} requires {range_}")
    return errors


def _store_edge(source_id: str, edge_iri: str, target_id: str, *,
                validate: bool = True, merge: bool = True,
                edge_props: dict | None = None) -> None:
    """Create or merge an edge between two existing nodes.

    Args:
        source_id: Full IRI of source node
        edge_iri: Full IRI of edge type (from vocab.py)
        target_id: Full IRI of target node
        validate: Check node existence + domain/range against EDGE_SCHEMA
        merge: If True, MERGE (idempotent). If False, CREATE.
        edge_props: Optional properties to set on edge via ON CREATE SET

    Raises:
        GraphError: validation failure or node not found
    """
    if validate:
        import neptune_memory.ia_schema as S
        if edge_iri not in S.KNOWN_EDGES:
            raise GraphError(f"Unknown edge type: {edge_iri}")
        domain, range_ = S.EDGE_SCHEMA[edge_iri]
        # Atomic: check existence + labels + create edge in one query
        rows = _query_read(
            "MATCH (a {id: $src}), (b {id: $tgt}) "
            "RETURN labels(a) AS src_labels, labels(b) AS tgt_labels",
            {"src": source_id, "tgt": target_id})
        if not rows:
            # Determine which node is missing
            src_rows = _query_read("MATCH (n {id: $id}) RETURN n.id", {"id": source_id})
            if not src_rows:
                raise GraphError(f"Source node not found: {source_id}")
            raise GraphError(f"Target node not found: {target_id}")
        src_labels = set(rows[0]["src_labels"])
        tgt_labels = set(rows[0]["tgt_labels"])
        if domain is not None and not src_labels & domain:
            raise GraphError(f"Source {source_id} has labels {src_labels}, edge {edge_iri} requires {domain}")
        if range_ is not None and not tgt_labels & range_:
            raise GraphError(f"Target {target_id} has labels {tgt_labels}, edge {edge_iri} requires {range_}")
    verb = "MERGE" if merge else "CREATE"
    if edge_props:
        if not merge:
            raise GraphError("edge_props requires merge=True (ON CREATE SET is invalid with CREATE)")
        params = {"src": source_id, "tgt": target_id}
        clauses = []
        for i, (k, v) in enumerate(edge_props.items()):
            pname = f"ep{i}"
            clauses.append(f"r.`{k}` = datetime(${pname})")
            params[pname] = v
        prop_clauses = ", ".join(clauses)
        _query_write(f"MATCH (a {{id: $src}}), (b {{id: $tgt}}) "
               f"{verb} (a)-[r:`{edge_iri}`]->(b) ON CREATE SET {prop_clauses}",
               params, retry_on_conflict=merge)
    else:
        _query_write(f"MATCH (a {{id: $src}}), (b {{id: $tgt}}) "
               f"{verb} (a)-[r:`{edge_iri}`]->(b)",
               {"src": source_id, "tgt": target_id},
               retry_on_conflict=merge)


def _remove_edge(source_id: str, edge_iri: str, target_id: str) -> None:
    """Remove an edge between two nodes. Idempotent — no-op if edge absent.

    No domain/range validation — always allow cleanup of bad data.

    Raises:
        GraphError: only on Neptune execution failure
    """
    import neptune_memory.ia_schema as S
    if edge_iri not in S.KNOWN_EDGES:
        raise GraphError(f"Unknown edge type: {edge_iri}")
    _query_write(f"MATCH (a {{id: $src}})-[r:`{edge_iri}`]->(b {{id: $tgt}}) DELETE r",
           {"src": source_id, "tgt": target_id},
           retry_on_conflict=True)


# Fixed error code for a memory:Room missing schema:name or dcterms:description
# (rooms-design §3.3).  Returned verbatim as {"error": ROOM_NAME_DESC_REQUIRED}.
ROOM_NAME_DESC_REQUIRED = "room_name_and_description_required"


def _validate_jsonld_doc(doc: dict, ctx: dict) -> list[str]:
    """Closed-world validation. Returns list of error strings (empty = valid).

    Checks:
    1. Properties are allowed on the declared types.
    2. Edge types are known in EDGE_SCHEMA.
    3. Every reference target exists in the graph and its labels satisfy
       EDGE_SCHEMA domain/range constraints (§3.3, §3.6 item 2).
    """
    import neptune_memory.ia_schema as S
    errors = []
    # "type" is an alias for "@type" per @context, so the or-chain is correct:
    # prefer @type, fall back to type.  An empty-string @type is falsy and
    # falls through, but that's fine — the alias carries the same semantics,
    # and empty strings are rejected downstream regardless.  (B7: false positive,
    # confirmed by IA expert review 2026-04-05.)
    types_raw = doc.get("@type") or doc.get("type") or []
    if isinstance(types_raw, str):
        types_raw = [types_raw]
    type_iris = [_expand_term(t, ctx) for t in types_raw]

    # Property validation: if the primary type has a known property set,
    # enforce it. Unknown types are open-world — no property constraints.
    allowed = set()
    has_constraints = False
    for t in type_iris:
        props = S.allowed_properties(t)
        if props is not None:
            allowed |= props
            has_constraints = True
    if not has_constraints:
        return errors  # open-world type — no property validation

    user_ctx = doc.get("@context", {})
    user_ctx_keys = set(user_ctx.keys())

    def _from_user_ctx(key):
        if key in user_ctx_keys:
            return True
        if ":" in key:
            prefix = key.split(":", 1)[0]
            if prefix in user_ctx_keys:
                return True
        return False

    # Collect forward and reverse reference edges for target validation.
    # Each entry: (expanded_edge_iri, target_id, is_reverse).
    ref_edges: list[tuple[str, str, bool]] = []

    skip = {"@type", "@id", "@context", "@reverse", "status", "type"} | _NON_EDGE_REF_KEYS
    for key in doc:
        if key in skip or _from_user_ctx(key):
            continue
        if key == "id":
            continue
        expanded = _expand_term(key, ctx)
        # A URI-valued property written in prefixed form ("dcterms:source")
        # expands to an IRI that _is_ref_prop reports as a REFERENCE, because
        # the context's compact term ("source") declares @type:@id pointing at
        # it. Both exclusion sets exist for exactly this, and the storage path
        # (_store_jsonld) consults BOTH — but this validator consulted only the
        # compact-key set, so the identical property stored fine as "source"
        # and was rejected as "Unknown edge: dcterms:source" in the prefixed
        # spelling the IA documents. A SourceRegistration cannot be written in
        # one CreateEntity call without this, though ia_schema allows the
        # property on the type (f-BUG-1). Falling through to the `allowed`
        # check below is deliberate: on a type that does NOT permit the
        # property, this still errors — as a disallowed property, which is
        # what it is, rather than as an unknown edge, which it never was.
        if expanded in _NON_EDGE_REF_IRIS:
            if expanded not in allowed:
                errors.append(f"Property '{key}' ({expanded}) not allowed on {[t.rsplit('#',1)[-1] for t in type_iris]}")
        elif _is_ref_prop(key, ctx) or _is_ref_prop(expanded, ctx):
            if expanded not in S.KNOWN_EDGES:
                errors.append(f"Unknown edge: {key} ({expanded})")
            else:
                # Collect targets for existence + domain/range check
                targets = doc[key] if isinstance(doc[key], list) else [doc[key]]
                for t in targets:
                    ref_edges.append((expanded, _resolve_id(t), False))
        elif expanded not in allowed:
            errors.append(f"Property '{key}' ({expanded}) not allowed on {[t.rsplit('#',1)[-1] for t in type_iris]}")

    for key in doc.get("@reverse", {}):
        if _from_user_ctx(key):
            continue
        expanded = _expand_term(key, ctx)
        if expanded not in S.KNOWN_EDGES:
            errors.append(f"Unknown reverse edge: {key} ({expanded})")
        else:
            rv = doc["@reverse"][key]
            targets = rv if isinstance(rv, list) else [rv]
            for t in targets:
                ref_edges.append((expanded, _resolve_id(t), True))

    # If we already have errors (unknown edges, bad properties), return early.
    if errors:
        return errors

    # Validate reference targets: existence + EDGE_SCHEMA domain/range.
    # Batch-fetch all targets in one query to minimize round-trips.
    if ref_edges:
        source_labels = set(type_iris)
        target_ids = list({tid for _, tid, _ in ref_edges})
        if target_ids:
            rows = _query_read(
                "UNWIND $ids AS tid "
                "OPTIONAL MATCH (n {id: tid}) "
                "RETURN tid, labels(n) AS labels",
                {"ids": target_ids})
            target_labels_map: dict[str, set | None] = {}
            for row in rows:
                if row["labels"] is None:
                    target_labels_map[row["tid"]] = None  # node not found
                else:
                    target_labels_map[row["tid"]] = set(row["labels"])

            for edge_iri, target_id, is_reverse in ref_edges:
                tgt_labels = target_labels_map.get(target_id)
                if tgt_labels is None:
                    errors.append(f"Reference target not found: {target_id}")
                    continue
                domain, range_ = S.EDGE_SCHEMA[edge_iri]
                if is_reverse:
                    # Reverse edge: target is the SOURCE of the edge, doc node is the TARGET.
                    # Check target has labels matching domain.
                    if domain is not None and not tgt_labels & domain:
                        errors.append(
                            f"Reverse edge source {target_id} has labels "
                            f"{tgt_labels}, edge {edge_iri} requires domain {domain}")
                    # Doc node (being created) is the target — check range against source_labels.
                    if range_ is not None and not source_labels & range_:
                        errors.append(
                            f"This entity's types {source_labels} do not satisfy "
                            f"range {range_} for reverse edge {edge_iri}")
                else:
                    # Forward edge: doc node is the SOURCE, target is the TARGET.
                    # Check source (doc) labels satisfy domain.
                    if domain is not None and not source_labels & domain:
                        errors.append(
                            f"This entity's types {source_labels} do not satisfy "
                            f"domain {domain} for edge {edge_iri}")
                    # Check target labels satisfy range.
                    if range_ is not None and not tgt_labels & range_:
                        errors.append(
                            f"Target {target_id} has labels {tgt_labels}, "
                            f"edge {edge_iri} requires range {range_}")

    # ── Room-specific validation (before any write, no orphan) ──
    if MEMORY_ROOM in type_iris:
        # Room creation requires both schema:name and dcterms:description.
        # Accept every valid key form: short ("name"), prefixed ("schema:name"),
        # and full IRI (SCHEMA_NAME).  Expand via _JSONLD_CONTEXT the same way
        # _store_jsonld does, so both validation and storage agree on what's valid.
        def _resolve_room_field(doc: dict, *keys: str) -> str | None:
            for k in keys:
                v = doc.get(k)
                if v and isinstance(v, str) and v.strip():
                    return v
            return None

        room_name = _resolve_room_field(doc, "name", "schema:name", SCHEMA_NAME)
        room_desc = _resolve_room_field(doc, "description", "dcterms:description", DCTERMS_DESC)
        if not room_name or not room_desc:
            errors.append(ROOM_NAME_DESC_REQUIRED)

    return errors


# Explicit-@id create guard. The one-time writer token the guarded MERGE sets
# ON CREATE and removes in the same transaction: the existing
# memory:writerNonce, which the versioned-entity engine already uses for the
# same first-create race. The carrier is still an open point (open question
# 7.5), so it lives in this one constant. On a non-Version node it never
# survives a committed write (test/_bf2/scope.py flags one that does).
_CREATE_GUARD_NONCE = MEMORY_WRITER_NONCE


def _store_jsonld(doc: dict, validate: bool, embed: bool = True) -> dict:
    """Store a JSON-LD document as a graph node with edges."""
    ctx = {**_JSONLD_CONTEXT, **doc.get("@context", {})}
    if "@base" not in ctx:
        ctx["@base"] = f"{_graph_endpoint()}/"

    if validate:
        errs = _validate_jsonld_doc(doc, ctx)
        if ROOM_NAME_DESC_REQUIRED in errs:
            # Fixed contract code (rooms-design §3.3), not wrapped in a message.
            raise GraphError(ROOM_NAME_DESC_REQUIRED)
        if errs:
            raise GraphError(f"Validation failed: {'; '.join(errs)}")

    raw_type = doc.get("@type") or doc.get("type")
    if not raw_type:
        raise GraphError("JSON-LD document must include @type")
    if isinstance(raw_type, list):
        type_iris = [_expand_term(t, ctx) for t in raw_type]
    else:
        type_iris = [_expand_term(raw_type, ctx)]
    label = type_iris[0]  # primary type — used for ID generation

    raw_id = doc.get("@id") or doc.get("id")
    explicit_id = bool(raw_id)
    if raw_id:
        node_id = _resolve_id(raw_id)
    else:
        gen = _get_type_id_gen().get(label)
        node_id = gen() if gen else _iri("entity", _id("X-"))

    # Reject duplicate @id — only when caller provided explicit ID
    # (auto-generated UUIDs have no collision risk)
    if explicit_id:
        dup = _raw_query(f"MATCH (n {{id: $id}}) RETURN n.id AS id LIMIT 1", {"id": node_id})
        if dup:
            raise GraphError(f"Entity already exists: {node_id}")

    tool_hint = raw_type if isinstance(raw_type, str) else label.rsplit("#", 1)[-1]

    # ── Room structural check (before any write, no orphan) ──
    # When validate=False, _validate_jsonld_doc was skipped, but room
    # creation still requires name + description for the genesis head.
    # Check here BEFORE creating the Interaction node so a failure
    # doesn't leave an orphaned Interaction.
    if not validate and MEMORY_ROOM in type_iris:
        room_name = None
        room_desc = None
        for name_key in ("name", "schema:name", SCHEMA_NAME):
            v = doc.get(name_key)
            if v and isinstance(v, str) and v.strip():
                room_name = v
                break
        for desc_key in ("description", "dcterms:description", DCTERMS_DESC):
            v = doc.get(desc_key)
            if v and isinstance(v, str) and v.strip():
                room_desc = v
                break
        if not room_name or not room_desc:
            raise GraphError(ROOM_NAME_DESC_REQUIRED)

    # Session MERGE + id/seq allocation only. The Interaction itself is
    # created INSIDE the guarded batch below, gated on the entity CREATE,
    # so a failed create leaves no orphan Interaction (W25).
    _iprep = _prepare_interaction(f"store:{tool_hint}")
    iid = _iprep["iid"] if _iprep is not None else None

    props = {"id": node_id}
    edges = []
    reverse_edges = []
    embed_parts = []

    for k, v in doc.items():
        # "id" MUST be skipped here — it is already resolved to a full IRI
        # above (raw_id → _resolve_id → node_id → props["id"]).  If "id"
        # falls through, _expand_term("id", ctx) returns "id" (not "@id"),
        # so props["id"] gets overwritten with the raw local name, destroying
        # the node's identity.  (B6)
        if k in ("@context", "@type", "@id", "type", "id"):
            continue

        if k == "@reverse":
            if not isinstance(v, dict):
                raise ValueError("@reverse must be a dict mapping edge types to target IDs")
            for rk, rv in v.items():
                expanded_rk = _expand_term(rk, ctx)
                targets = rv if isinstance(rv, list) else [rv]
                for t in targets:
                    reverse_edges.append((expanded_rk, _resolve_id(t)))
            continue

        expanded_key = _expand_term(k, ctx)

        if k not in _NON_EDGE_REF_KEYS and expanded_key not in _NON_EDGE_REF_IRIS and (_is_ref_prop(k, ctx) or _is_ref_prop(expanded_key, ctx)):
            targets = v if isinstance(v, list) else [v]
            for t in targets:
                edges.append((expanded_key, _resolve_id(t)))
            continue

        if isinstance(v, str):
            expanded_v = _expand_term(v, ctx)
            if expanded_v != v and (":" in expanded_v or expanded_v.startswith("http")):
                props[expanded_key] = expanded_v
            else:
                props[expanded_key] = v
            if isinstance(v, str) and len(v) > 3:
                embed_parts.append(v)
        else:
            props[expanded_key] = v

    # Guarded first phase: MATCH all reference targets AND CREATE the node
    # in the same statement. If any target is missing, the MATCH yields
    # zero rows and the CREATE never executes — nothing is written (§3.3, §3.5).
    # This is a general fix for every CreateEntity caller.
    ts = _now()
    batch = CypherBatch()
    for t in type_iris:
        _validate_iri_for_cypher(t)
    label_clause = "".join(f":`{t}`" for t in type_iris)

    # Collect all unique reference target IDs (forward + reverse edges)
    all_ref_targets: dict[str, str] = {}  # target_id → param_name
    for _, target_id in edges:
        if target_id not in all_ref_targets:
            all_ref_targets[target_id] = f"ref{len(all_ref_targets)}"
    for _, source_id in reverse_edges:
        if source_id not in all_ref_targets:
            all_ref_targets[source_id] = f"ref{len(all_ref_targets)}"

    nonce = uuid.uuid4().hex if explicit_id else None
    if explicit_id:
        # MERGE guard. The dedup pre-read above and a blind CREATE run in
        # separate transactions, so two writers racing one explicit @id both
        # CREATE(2 -> 16 nodes per id, ~24k duplicate edges in one round).
        # Instead: one labelled MERGE on the id, reference targets matched in
        # the same statement, and the writer token set ON CREATE. The next
        # statement keeps only the row whose node carries OUR token, so a
        # loser's MERGE (which matched the winner's node) writes nothing
        # after it: zero-row propagation stops every later statement. The
        # engine raising a conflict on the losing concurrent MERGE is what
        # makes it exactly-once; the batch retries on conflict and the retry
        # matches (1 node per id over 200 ids).
        merge_params = {"nid": node_id, "props": props, "ts": ts, "nonce": nonce}
        match_clause = ""
        if all_ref_targets:
            match_parts = []
            for tid, pname in all_ref_targets.items():
                match_parts.append(f"(t{pname} {{id: ${pname}}})")
                merge_params[pname] = tid
            match_clause = "MATCH " + ", ".join(match_parts) + " "
        batch.add(
            f"{match_clause}"
            f"MERGE (n{label_clause} {{id: $nid}}) "
            f"ON CREATE SET n += $props, n.`{DCTERMS_CREATED}` = datetime($ts), "
            f"n.`{_CREATE_GUARD_NONCE}` = $nonce",
            merge_params)
        batch.add(
            f"MATCH (w {{id: $nid}}) WHERE w.`{_CREATE_GUARD_NONCE}` = $nonce",
            {"nid": node_id, "nonce": nonce})
    elif all_ref_targets:
        # Build MATCH clause for all reference targets + CREATE in one statement.
        # Each target gets its own MATCH variable (tref0, tref1, …) so that
        # ALL must exist for the CREATE to fire.
        match_parts = []
        create_params = {"nid": node_id, "props": props, "ts": ts}
        for tid, pname in all_ref_targets.items():
            var = f"t{pname}"
            match_parts.append(f"({var} {{id: ${pname}}})")
            create_params[pname] = tid
        match_clause = "MATCH " + ", ".join(match_parts)
        batch.add(
            f"{match_clause} "
            f"CREATE (n{label_clause} {{id: $nid}}) "
            f"SET n += $props, n.`{DCTERMS_CREATED}` = datetime($ts)",
            create_params)
    else:
        # No reference targets — plain CREATE (existing behavior)
        batch.add(
            f"CREATE (n{label_clause} {{id: $nid}}) "
            f"SET n += $props, n.`{DCTERMS_CREATED}` = datetime($ts)",
            {"nid": node_id, "props": props, "ts": ts})
    # Interaction + isPartOf/wasAttributedTo + wasGeneratedBy, gated on the
    # node: if the guarded first phase wrote nothing, MATCH(g) is empty and
    # no Interaction is created.
    if _iprep is not None:  # non-agent process: no Interaction
        batch.add(*_interaction_create_stmt(_iprep, gate_id=node_id))
        if _iprep.get("run") and MEMORY_EPISODE in type_iris:
            # A graph Episode written during a run is part of it.
            batch.add(
                f"MATCH (e {{id: $eid}}), (ru {{id: $run}}) "
                f"CREATE (e)-[:`{DCTERMS_IS_PART_OF}`]->(ru)",
                {"eid": node_id, "run": _iprep["run"]})
    for edge_type, target_id in edges:
        _validate_iri_for_cypher(edge_type)
        batch.add(
            f"MATCH (a {{id: $src}}), (b {{id: $dst}}) CREATE (a)-[:`{edge_type}`]->(b)",
            {"src": node_id, "dst": target_id})
    for edge_type, source_id in reverse_edges:
        _validate_iri_for_cypher(edge_type)
        batch.add(
            f"MATCH (a {{id: $src}}), (b {{id: $dst}}) CREATE (a)-[:`{edge_type}`]->(b)",
            {"src": source_id, "dst": node_id})
    # ── Room genesis head: when creating a memory:Room, the
    # same CypherBatch creates an opening Episode and the room's chainHead
    # edge, so no post ever appends to an empty chain.  The opening episode
    # is the structural chain terminus (no outgoing precededBy).
    opening_episode_id = None
    if MEMORY_ROOM in type_iris:
        room_name = props.get(SCHEMA_NAME)
        room_desc = props.get(DCTERMS_DESC)
        # Primary validation moved before _next_interaction (prevents orphan
        # Interaction nodes).  This is a defensive fallback — props are
        # expanded-key based so the check pattern differs slightly.
        if not room_name or not isinstance(room_name, str) or not room_name.strip():
            raise GraphError(ROOM_NAME_DESC_REQUIRED)
        if not room_desc or not isinstance(room_desc, str) or not room_desc.strip():
            raise GraphError(ROOM_NAME_DESC_REQUIRED)
        opening_episode_id = _episode_id()
        if room_desc.strip():
            ep_text = f'Room "{room_name.strip()}" opened. Purpose: {room_desc.strip()}'
        else:
            ep_text = f'Room "{room_name.strip()}" opened.'
        ep_ts = ts
        # Create the opening Episode in the same batch
        batch.add(
            f"CREATE (ep:`{MEMORY_EPISODE}` {{id: $epid}}) "
            f"SET ep.`{DCTERMS_DESC}` = $ep_text, "
            f"    ep.`{DCTERMS_CREATED}` = datetime($ep_ts)",
            {"epid": opening_episode_id, "ep_text": ep_text, "ep_ts": ep_ts})
        # Link episode → room via as:audience, like posts (ARCHITECTURE.md:
        # rooms are actors, not scopes; a post's audience is the Room).
        batch.add(
            f"MATCH (ep {{id: $epid}}), (r {{id: $rid}}) "
            f"CREATE (ep)-[:`{AS_AUDIENCE}`]->(r)",
            {"epid": opening_episode_id, "rid": node_id})
        # Link episode → creating agent via prov:wasAttributedTo
        agent_id = _ensure_agent_node()
        batch.add(
            f"MATCH (ep {{id: $epid}}), (ag {{id: $agid}}) "
            f"CREATE (ep)-[:`{PROV_ATTRIBUTED_TO}`]->(ag)",
            {"epid": opening_episode_id, "agid": agent_id})
        # Create chainHead: room → opening episode
        batch.add(
            f"MATCH (r {{id: $rid}}), (ep {{id: $epid}}) "
            f"CREATE (r)-[:`{MEMORY_CHAIN_HEAD}`]->(ep)",
            {"rid": node_id, "epid": opening_episode_id})

    if explicit_id:
        # Guard tail: the embedding is the mid-batch form (CypherBatch.embed
        # must be last), then the creator removes its token, re-anchored on
        # the id (a REMOVE chained off the ref-matching MERGE through WITH is
        # refused by on non-local graphs), and the batch ends
        # with the one row that says this writer created the node.
        # First stage the writer's mark. It
        # runs only if the Interaction, edge and room genesis statements
        # above all ran, so a staged mark left on the node by a zero-row
        # embedding means a complete write, and a raw one a write with parts
        # missing (``_create_guard_zero_row``).
        staged = _staged_token(nonce)
        batch.add(
            f"MATCH (m {{id: $nid}}) WHERE m.`{_CREATE_GUARD_NONCE}` = $nonce "
            f"SET m.`{_CREATE_GUARD_NONCE}` = $staged",
            {"nid": node_id, "nonce": nonce, "staged": staged})
        if embed and embed_parts:
            batch.embed_deferred(node_id, " ".join(embed_parts)[:S3V_EMBED_LENGTH])
        batch.add(
            f"MATCH (m {{id: $nid}}) WHERE m.`{_CREATE_GUARD_NONCE}` = $staged "
            f"REMOVE m.`{_CREATE_GUARD_NONCE}` RETURN m.id AS won",
            {"nid": node_id, "staged": staged})
        rows = batch.execute(retry_on_conflict=True)
        warning = None
        if not any(r.get("won") == node_id for r in rows or []):
            warning = _create_guard_zero_row(node_id, nonce, bool(all_ref_targets))
        result = {"id": node_id, "type": label, "interaction": iid}
        if opening_episode_id:
            result["opening_episode"] = opening_episode_id
        if warning:
            result["warning"] = warning
        return result

    if embed and embed_parts:
        batch.embed(node_id, " ".join(embed_parts)[:S3V_EMBED_LENGTH])

    batch.execute()

    # ── Verify guarded CREATE actually created the node (§3.3 / T1) ───
    # When the guarded first phase MATCHes reference targets and none match
    # (e.g. a deleted member/room/agent), the MATCH yields zero rows and the
    # CREATE is skipped.  batch.execute() succeeds (zero-row propagation is
    # not an error in openCypher), but the node doesn't exist.  Detect this
    # and raise GraphError so callers don't get a bogus success response.
    if all_ref_targets:
        check = _query_read(
            "MATCH (n {id: $nid}) RETURN count(n) AS cnt",
            {"nid": node_id})
        if not check or check[0].get("cnt", 0) == 0:
            raise GraphError(
                f"reference_target_missing: {node_id} — one or more "
                f"reference targets do not exist"
            )

    result = {"id": node_id, "type": label, "interaction": iid}
    if opening_episode_id:
        result["opening_episode"] = opening_episode_id
    return result


def _create_guard_zero_row(node_id: str, nonce: str, has_refs: bool) -> str:
    """Decide a guarded explicit-id write that returned no ``won`` row.

    One bounded read by id:

    * no node: a reference target is missing (the MATCH stopped the MERGE);
    * a node carrying THIS writer's STAGED token: our write committed in full
      but its tail (the mid-batch embedding) zero-rowed, so the REMOVE never
      ran. Remove our own token (re-anchored, idempotent) and report the
      write with ``embedding_failed``, the warning the versioned updates use;
    * a node carrying THIS writer's raw token: the node was written but a
      gated statement after the MERGE (the Interaction's session or agent,
      an edge, the room's opening episode and chain head) matched nothing,
      so the stage statement never ran. ``create_incomplete``, never success;
      the token stays, so a later create of
      the id reads it as "in flight or torn";
    * a node carrying ANOTHER writer's token: that create is in flight or
      torn. Still an ``Entity already exists: <id>`` error, so a caller
      that tests the text's prefix treats it as the duplicate it is;
    * otherwise another writer created it: ``Entity already exists``, the
      text legacy callers already handle.
    """
    found = _query_read(
        f"MATCH (n {{id: $nid}}) RETURN n.`{_CREATE_GUARD_NONCE}` AS w LIMIT 2",
        {"nid": node_id})
    if not found:
        if has_refs:
            raise GraphError(
                f"reference_target_missing: {node_id} — one or more "
                f"reference targets do not exist")
        raise GraphError(f"guarded create wrote nothing: {node_id}")
    tokens = {r.get("w") for r in found}
    staged = _staged_token(nonce)
    if staged in tokens:
        _query_write(
            f"MATCH (m {{id: $nid}}) WHERE m.`{_CREATE_GUARD_NONCE}` = $nonce "
            f"REMOVE m.`{_CREATE_GUARD_NONCE}`",
            {"nid": node_id, "nonce": staged}, retry_on_conflict=True)
        return "embedding_failed"
    if nonce in tokens:
        raise GraphError(
            f"create_incomplete: {node_id} — the node was written but a statement "
            f"after it found no target (its Interaction's session or agent, an "
            f"edge, or the room's opening episode); it keeps this writer's token")
    if tokens - {None}:
        raise GraphError(
            f"Entity already exists: {node_id} (writer token present: another "
            f"create of this id is in flight or torn)")
    raise GraphError(f"Entity already exists: {node_id}")


# ---------------------------------------------------------------------------
# Deferred batch API — accumulate into external CypherBatch without executing
# ---------------------------------------------------------------------------

def _store_jsonld_deferred(doc: dict, batch: CypherBatch, *,
                           node_id: str, interaction_id: str,
                           validate: bool = False,
                           _embed_cache: list | None = None) -> dict:
    """Append node creation to an external CypherBatch. Does NOT execute.

    Caller is responsible for pre-generating node_id and interaction_id,
    pre-validating targets, and calling batch.execute().

    If _embed_cache is provided (pre-computed vector), it is used directly
    without calling Bedrock. This avoids redundant API calls on retry.
    """
    ctx = {**_JSONLD_CONTEXT, **doc.get("@context", {})}
    if "@base" not in ctx:
        ctx["@base"] = f"{_graph_endpoint()}/"

    if validate:
        errs = _validate_jsonld_doc(doc, ctx)
        if ROOM_NAME_DESC_REQUIRED in errs:
            # Fixed contract code (rooms-design §3.3), not wrapped in a message.
            raise GraphError(ROOM_NAME_DESC_REQUIRED)
        if errs:
            raise GraphError(f"Validation failed: {'; '.join(errs)}")

    raw_type = doc.get("@type") or doc.get("type")
    if not raw_type:
        raise GraphError("JSON-LD document must include @type")
    if isinstance(raw_type, list):
        type_iris = [_expand_term(t, ctx) for t in raw_type]
    else:
        type_iris = [_expand_term(raw_type, ctx)]
    label = type_iris[0]

    props = {"id": node_id}
    edges = []
    reverse_edges = []
    embed_parts = []

    for k, v in doc.items():
        if k in ("@context", "@type", "@id", "type", "id"):
            continue
        if k == "@reverse":
            if not isinstance(v, dict):
                raise ValueError("@reverse must be a dict")
            for rk, rv in v.items():
                expanded_rk = _expand_term(rk, ctx)
                targets = rv if isinstance(rv, list) else [rv]
                for t in targets:
                    reverse_edges.append((expanded_rk, _resolve_id(t)))
            continue

        expanded_key = _expand_term(k, ctx)

        if k not in _NON_EDGE_REF_KEYS and expanded_key not in _NON_EDGE_REF_IRIS and (_is_ref_prop(k, ctx) or _is_ref_prop(expanded_key, ctx)):
            targets = v if isinstance(v, list) else [v]
            for t in targets:
                edges.append((expanded_key, _resolve_id(t)))
            continue

        if isinstance(v, str):
            expanded_v = _expand_term(v, ctx)
            if expanded_v != v and (":" in expanded_v or expanded_v.startswith("http")):
                props[expanded_key] = expanded_v
            else:
                props[expanded_key] = v
            if len(v) > 3:
                embed_parts.append(v)
        else:
            props[expanded_key] = v

    ts = _now()
    for t in type_iris:
        _validate_iri_for_cypher(t)
    label_clause = "".join(f":`{t}`" for t in type_iris)
    batch.add(
        f"CREATE (n{label_clause} {{id: $nid}}) SET n += $props, n.`{DCTERMS_CREATED}` = datetime($ts)",
        {"nid": node_id, "props": props, "ts": ts})
    if interaction_id is not None:
        batch.add(
            f"MATCH (n {{id: $nid}}), (i {{id: $iid}}) CREATE (n)-[:`{PROV_GENERATED_BY}`]->(i)",
            {"nid": node_id, "iid": interaction_id})
    for edge_type, target_id in edges:
        _validate_iri_for_cypher(edge_type)
        batch.add(
            f"MATCH (a {{id: $src}}), (b {{id: $dst}}) CREATE (a)-[:`{edge_type}`]->(b)",
            {"src": node_id, "dst": target_id})
    for edge_type, source_id in reverse_edges:
        _validate_iri_for_cypher(edge_type)
        batch.add(
            f"MATCH (a {{id: $src}}), (b {{id: $dst}}) CREATE (a)-[:`{edge_type}`]->(b)",
            {"src": source_id, "dst": node_id})
    if _embed_cache is not None:
        # Use pre-computed vector — no Bedrock call
        _validate_embedding(_embed_cache)
        emb_str = "[" + ",".join(str(x) for x in _embed_cache) + "]"
        batch.add(
            f"MATCH (n {{id: $nid}}) WITH n "
            f"CALL neptune.algo.vectors.upsert(n, {emb_str}) YIELD success "
            f"WITH success AS _embed_ok",
            {"nid": node_id})
        batch._last_is_with = True
    elif embed_parts:
        batch.embed_deferred(node_id, " ".join(embed_parts)[:S3V_EMBED_LENGTH])

    return {"id": node_id, "type": label}


def _store_edge_deferred(batch: CypherBatch, source_id: str,
                         edge_iri: str, target_id: str) -> None:
    """Append a MERGE edge to an external CypherBatch. No validation."""
    _validate_iri_for_cypher(edge_iri)
    batch.add(
        f"MATCH (a {{id: $src}}), (b {{id: $tgt}}) MERGE (a)-[:`{edge_iri}`]->(b)",
        {"src": source_id, "tgt": target_id})


# ── Temporal chain helpers (precededBy + chainHead) ──────────────

def chain_link_deferred(batch: CypherBatch, curr_id: str, prev_id: str,
                        node_label: str) -> None:
    """Append a precededBy edge (curr→prev) to a batch.

    Both endpoints are label-constrained to prevent cross-type linkage. MERGE,
    so a batch run again (retry_on_conflict, a re-staged turn) adds no second
    edge. If prev doesn't exist, MATCH yields zero rows and the MERGE is
    a no-op — and, because a zero-row statement leaves zero rows for every
    later `WITH 1 AS _` phase (ARCHITECTURE.md "Zero-row propagation"),
    every LATER statement in the batch is skipped too. Place it last or
    pre-check prev.
    """
    batch.add(
        f"MATCH (curr:`{node_label}` {{id: $curr}}), "
        f"(prev:`{node_label}` {{id: $prev}}) "
        f"MERGE (curr)-[:`{MEMORY_PRECEDED_BY}`]->(prev)",
        {"curr": curr_id, "prev": prev_id})


def chain_head_swap_deferred(batch: CypherBatch, owner_id: str,
                             new_head_id: str, owner_label: str,
                             target_label: str) -> None:
    """Append a chainHead swap (delete old + create new) to a batch.

    Atomically replaces the owner's chainHead edge to the target type.
    MATCHes both owner and new head first — if the new head doesn't exist,
    the entire statement produces zero rows (old chainHead preserved).
    Uses OPTIONAL MATCH + DELETE + WITH DISTINCT + CREATE to avoid
    cardinality explosion from multiple old edges.
    """
    batch.add(
        f"MATCH (owner:`{owner_label}` {{id: $oid}}), "
        f"(head:`{target_label}` {{id: $hid}}) "
        f"OPTIONAL MATCH (owner)-[old:`{MEMORY_CHAIN_HEAD}`]->(:`{target_label}`) DELETE old "
        f"WITH DISTINCT owner, head "
        f"CREATE (owner)-[:`{MEMORY_CHAIN_HEAD}`]->(head)",
        {"oid": owner_id, "hid": new_head_id})


def chain_read_head(owner_id: str, owner_label: str,
                    target_label: str) -> Optional[str]:
    """Read the current chainHead target ID from the graph. Returns None if absent."""
    rows = _query_read(
        f"MATCH (owner:`{owner_label}` {{id: $oid}})-[:`{MEMORY_CHAIN_HEAD}`]->"
        f"(h:`{target_label}`) RETURN h.id AS hid",
        {"oid": owner_id})
    return rows[0]["hid"] if rows else None


def chain_append_episode(owner_id: str, episode_id: str,
                         attempts: int = 3,
                         owner_label: str = MEMORY_SESSION) -> Optional[str]:
    """Append an Episode to a chain owner's chain; return the previous head.

    The chain owner is identified by *owner_id* and matched with
    *owner_label* (a full IRI, e.g. MEMORY_SESSION or MEMORY_ROOM).
    Existing session callers pass the session id and leave owner_label
    at the default; RoomPost passes a room id with
    ``owner_label=MEMORY_ROOM``.

    One CAS statement per attempt: it re-points the owner's chainHead from
    the head read just before, to the new Episode, and links
    (new)-[:precededBy]->(old). With no head yet it requires there still be
    none. If another writer moved the head in between, the statement matches
    zero rows and writes nothing; the head is re-read and the append retried
    with exponential backoff (100 ms × 2^attempt plus jitter). Calling it
    again for the Episode that is already the head is a no-op.

    Both ids must be full IRIs and both nodes must exist. Raises GraphError
    when every attempt lost the race or a node is missing.
    """
    owner = (f"(s:`{owner_label}` {{id: $sid}})")
    ep = (f"(e:`{MEMORY_EPISODE}` {{id: $eid}})")
    params = {"sid": owner_id, "eid": episode_id}
    max_attempts = max(1, attempts)
    for attempt in range(max_attempts):
        # Backoff between attempts (not before the first)
        if attempt > 0:
            delay = 0.100 * (2 ** attempt) + _random.uniform(0, 0.100)
            time.sleep(delay)
        rows = _query_read(
            f"MATCH {owner}-[:`{MEMORY_CHAIN_HEAD}`]->(h:`{MEMORY_EPISODE}`) "
            f"RETURN h.id AS hid", params)
        prev = rows[0]["hid"] if rows else None
        if prev == episode_id:
            return None  # already appended (a retried capture)
        if prev:
            # Both branches SET a property on the owner node so two
            # concurrent appends write the same item and MVCC reports a
            # write-write conflict (the no-head branch would otherwise only
            # create disjoint edges and the chain could fork).
            cypher = (
                f"MATCH {owner}-[old:`{MEMORY_CHAIN_HEAD}`]->"
                f"(p:`{MEMORY_EPISODE}` {{id: $prev}}), {ep} "
                f"DELETE old "
                f"CREATE (s)-[:`{MEMORY_CHAIN_HEAD}`]->(e) "
                f"MERGE (e)-[:`{MEMORY_PRECEDED_BY}`]->(p) "
                f"SET s.`{DCTERMS_MODIFIED}` = datetime($ts) "
                f"RETURN count(*) AS n")
            out = _query_write(cypher, {**params, "prev": prev, "ts": _now()},
                         retry_on_conflict=True)
        else:
            cypher = (
                f"MATCH {owner}, {ep} "
                f"WHERE NOT (s)-[:`{MEMORY_CHAIN_HEAD}`]->(:`{MEMORY_EPISODE}`) "
                f"CREATE (s)-[:`{MEMORY_CHAIN_HEAD}`]->(e) "
                f"SET s.`{DCTERMS_MODIFIED}` = datetime($ts) "
                f"RETURN count(*) AS n")
            out = _query_write(cypher, {**params, "ts": _now()},
                               retry_on_conflict=True)
        if out and out[0].get("n"):
            return prev
    raise GraphError(
        f"episode chain append for {episode_id} did not apply after "
        f"{max_attempts} attempts (head kept moving, or a node is missing)")


def _set_status_deferred(batch: CypherBatch, entity_id: str,
                         status_short: str) -> None:
    """Append status edge creation to batch. New nodes only (no old edge to delete)."""
    status_iri = _resolve_status(status_short)
    lbl = status_short if status_short in _STATUS_MAP else status_iri.rsplit("#", 1)[-1]
    batch.add(
        f"MERGE (s:`{SKOS_CONCEPT}` {{id: $sid}}) "
        f"ON CREATE SET s.`{RDFS_LABEL}` = $lbl, s.`{SKOS_PREF_LABEL}` = $lbl "
        f"WITH s "
        f"MATCH (n {{id: $nid}}) "
        f"CREATE (n)-[:`{MEMORY_STATUS}`]->(s)",
        {"sid": status_iri, "lbl": lbl, "nid": entity_id})


def _new_interaction_id() -> str:
    """Mint an Interaction id WITHOUT creating the node. The node is created
    later, inside the write transaction that uses it (Atomic Interaction,
    features/versioned-entity-engine.md), via _create_interaction_deferred."""
    return _iri("interaction", _id("int-"))


def _create_interaction_deferred(batch: CypherBatch, summary: str = "",
                                 seq: int | None = None,
                                 iid: str | None = None) -> str | None:
    """Append Interaction + Session creation to batch. Returns pre-generated IID.

    ``iid``: use this pre-minted id (from _new_interaction_id) instead of
    generating one — lets a caller key S3 objects and nonces on the id
    before the transaction that creates the node.

    Returns None when _get_session_id() is None (non-agent process).
    No Session or Interaction statements are added to the batch.

    Precondition: _ensure_agent_node(), _ensure_person_node(), and
    _get_session_id() must have been called before this function to
    populate caches. Otherwise they will make live graph queries during
    the build phase.

    Args:
        seq: If provided, use this sequence number. If None, auto-increment
             the global counter (use None only when NOT inside a retry loop).
    """
    sid = _get_session_id()
    if sid is None:
        return None  # non-agent process: no session, no interaction
    global _interaction_seq
    if seq is None:
        with _interaction_seq_lock:
            _interaction_seq += 1
            seq = _interaction_seq
    aid = _ensure_agent_node()
    pid = _ensure_person_node()
    iid = iid or _iri("interaction", _id("int-"))
    ts = _now()
    batch.add(
        f"MERGE (s:`{MEMORY_SESSION}` {{id: $sid}}) "
        f"ON CREATE SET s.`{DCTERMS_CREATED}` = datetime($ts) "
        f"WITH s MATCH (a {{id: $aid}}) MERGE (s)-[:`{PROV_ATTRIBUTED_TO}`]->(a)",
        {"sid": sid, "aid": aid, "ts": ts})
    # Session → Person (skip if no user identity; no Agent→Person — see _next_interaction comment)
    if pid:
        batch.add(
            f"MATCH (s:`{MEMORY_SESSION}` {{id: $sid}}), (p {{id: $pid}}) "
            f"MERGE (s)-[:`{PROV_ATTRIBUTED_TO}`]->(p)",
            {"sid": sid, "pid": pid})
    _run = _open_run_for_session(sid)
    if _run:
        batch.add(
            f"MATCH (s {{id: $sid}}), (a {{id: $aid}}), (ru {{id: $run}}) "
            f"CREATE (n:`{MEMORY_INTERACTION}` {{id: $iid, `{MEMORY_SESSION_ID}`: $sid, "
            f"  `{MEMORY_SEQ}`: $seq, `{DCTERMS_DESC}`: $summary, `{DCTERMS_CREATED}`: datetime($ts)}}) "
            f"CREATE (n)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
            f"CREATE (n)-[:`{PROV_ATTRIBUTED_TO}`]->(a) "
            f"CREATE (n)-[:`{DCTERMS_IS_PART_OF}`]->(ru)",
            {"sid": sid, "aid": aid, "iid": iid, "run": _run,
             "seq": seq, "summary": summary, "ts": ts})
        return iid
    batch.add(
        f"MATCH (s {{id: $sid}}), (a {{id: $aid}}) "
        f"CREATE (n:`{MEMORY_INTERACTION}` {{id: $iid, `{MEMORY_SESSION_ID}`: $sid, "
        f"  `{MEMORY_SEQ}`: $seq, `{DCTERMS_DESC}`: $summary, `{DCTERMS_CREATED}`: datetime($ts)}}) "
        f"CREATE (n)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
        f"CREATE (n)-[:`{PROV_ATTRIBUTED_TO}`]->(a)",
        {"sid": sid, "aid": aid, "iid": iid,
         "seq": seq, "summary": summary, "ts": ts})
    return iid


def _create_task_deferred(batch: CypherBatch, *, node_id: str,
                          interaction_id: str, title: str,
                          description: str | None = None,
                          scope_id: str | None = None,
                          priority: str = 'medium',
                          depends_on: list[str] | None = None,
                          parent_task: str | None = None,
                          assigned_to: str | None = None,
                          implements: str | None = None,
                          types: list[str] | None = None,
                          _embed_cache: list | None = None) -> str:
    """Append full task creation to batch. Returns node_id.

    Note: embedding (via _store_jsonld_deferred) calls Bedrock for vector
    generation unless _embed_cache is provided (pre-computed vector).
    """
    type_list = [MEMORY_TASK] + [_expand_term(t, _JSONLD_CONTEXT) for t in (types or [])]
    doc = {"@type": type_list, "title": title, "priority": priority}
    if description:
        doc["description"] = description
    if scope_id:
        doc["dcterms:isPartOf"] = scope_id
        doc["memory:scope_id"] = scope_id  # denormalized for direct read-back
    if implements:
        doc["memory:implements"] = implements

    _store_jsonld_deferred(doc, batch, node_id=node_id,
                           interaction_id=interaction_id,
                           _embed_cache=_embed_cache)

    if assigned_to:
        _store_edge_deferred(batch, node_id, MEMORY_ASSIGNED_TO, _resolve_id(assigned_to))
    for dep in (depends_on or []):
        _store_edge_deferred(batch, node_id, DCTERMS_REQUIRES, _resolve_id(dep))
    if parent_task:
        _store_edge_deferred(batch, node_id, DCTERMS_IS_PART_OF, _resolve_id(parent_task))

    _set_status_deferred(batch, node_id, "backlog")
    return node_id


#: Statuses a planned task may be created with. ``done`` is the v2 planner's
#: bookkeeping task; every other task is backlog.
_DAG_STATUSES = ("backlog", "done")

#: The suffix a guarded writer adds to its token once every structural
#: statement of its batch ran. The batch is one query whose statements are chained, so a
#: gated statement that matches nothing (a deleted edge target, the
#: Interaction's session or agent node) stops every later one while the
#: MERGEs before it stay committed. The token alone then cannot tell "the
#: structure is complete and only the embedding failed" from "edges and
#: status are missing"; the staged token can. Only the embeddings and the
#: token REMOVE run after the stage statement.
_STAGED = ":staged"


def _staged_token(nonce: str) -> str:
    return f"{nonce}{_STAGED}"


def _token_complete(w) -> bool:
    """A node's writer token says its write is complete: no token (removed,
    or never set) or a staged one. A raw token on a committed node means the
    batch stopped before its stage statement."""
    return w is None or (isinstance(w, str) and w.endswith(_STAGED))


def _dag_edge_gated(batch: CypherBatch, src: str, edge_iri: str, dst: str,
                    nonce: str) -> None:
    """Append an edge CREATE gated on the source carrying this writer's token
    (the creation witness): a node this batch did not create
    gets no edge from it."""
    _validate_iri_for_cypher(edge_iri)
    batch.add(
        f"MATCH (a {{id: $src}}), (b {{id: $dst}}) WHERE a.`{_CREATE_GUARD_NONCE}` = $nonce "
        f"CREATE (a)-[:`{edge_iri}`]->(b)",
        {"src": src, "dst": dst, "nonce": nonce})


def write_task_dag_atomic(tasks: list[dict], scope_id: str,
                          max_retries: int = 3) -> tuple[str, int]:
    """Create a task DAG atomically in one CypherBatch. Returns (root_id, count).

    Pre-validates targets, pre-generates IDs, retries on collision.

    Rules (all callers):

    * Caller ids: a task dict may carry ``id``; then every task must, the
      batch writes exactly those ids, and a retry reuses them. Without ids
      (legacy callers) fresh random ids are minted per attempt, as before.
    * MERGE on create only: each task is ``MERGE``d on its id with its
      properties and the writer token (``memory:writerNonce``, the 12.11
      carrier, ``_CREATE_GUARD_NONCE``) set ``ON CREATE``. One witness
      statement then requires every task to carry THIS writer's token, and
      every edge, status and embedding statement is gated on it, so a MERGE
      that matched an existing node writes no edge and resets no status. The
      token is removed in the same transaction.
    * Scope by ``dcterms:isPartOf`` edge only: no ``memory:scope_id``.
    * ``status`` per task: ``backlog`` (default) or ``done``.

    With caller ids, ids that all exist already are a replay: nothing is
    written and the same (root_id, count) is returned. Some existing and
    some not is refused (``GraphError``), never adopted.

    The scope is matched before the MERGEs, so
    a scope deleted mid-call writes nothing ("Scope not found"). After the
    edge and status statements one statement stages this writer's token
    (``_staged_token``); the embeddings and the REMOVE gate on the staged
    value. A won row short of the count is read back: a staged token is a
    complete write whose embedding failed (``embedding_failed``, as before);
    a raw token is a write whose edges or status are missing, which raises
    ``GraphError("dag_write_incomplete: ...")`` and is never adopted by a
    caller-id replay either.
    """
    from collections import defaultdict

    if not tasks:
        raise GraphError("write_task_dag_atomic: empty task list")

    # Validate all depends_on/parent refs exist in the task list
    all_refs = set(t['ref'] for t in tasks)
    for t in tasks:
        for dep in t.get('depends_on', []):
            if dep not in all_refs:
                raise GraphError(
                    f"Task '{t['ref']}' depends on '{dep}' which is not in the task list")
        if t.get('parent') and t['parent'] not in all_refs:
            raise GraphError(
                f"Task '{t['ref']}' has parent '{t['parent']}' which is not in the task list")
        st = t.get('status', 'backlog')
        if st not in _DAG_STATUSES:
            raise GraphError(
                f"write_task_dag_atomic: task '{t['ref']}' has status {st!r}; "
                f"expected one of {', '.join(_DAG_STATUSES)}")

    with_ids = [bool(t.get('id')) for t in tasks]
    caller_ids = None
    if any(with_ids):
        if not all(with_ids):
            raise GraphError("write_task_dag_atomic: caller ids must be given for "
                             "every task or for none")
        caller_ids = {t['ref']: _resolve_id(t['id']) for t in tasks}
        if len(set(caller_ids.values())) != len(caller_ids):
            raise GraphError("write_task_dag_atomic: duplicate caller ids")

    # Topological sort
    in_degree = defaultdict(int)
    adj = defaultdict(list)
    for t in tasks:
        if t['ref'] not in in_degree:
            in_degree[t['ref']] = 0
        for dep in t.get('depends_on', []):
            in_degree[t['ref']] += 1
            adj[dep].append(t['ref'])

    queue = [r for r, d in in_degree.items() if d == 0]
    order = []
    while queue:
        node = queue.pop(0)
        order.append(node)
        for neighbor in adj[node]:
            in_degree[neighbor] -= 1
            if in_degree[neighbor] == 0:
                queue.append(neighbor)

    if len(order) != len(tasks):
        missing = set(t['ref'] for t in tasks) - set(order)
        raise GraphError(f"Cycle detected in task DAG — unreachable refs: {sorted(missing)}")

    task_map = {t['ref']: t for t in tasks}
    scope_iri = _resolve_id(scope_id) if scope_id else None

    # Replay check for caller ids (one id-keyed read): all present = replay,
    # none = write, some = refuse (an id this run did not create is never
    # adopted).
    if caller_ids is not None:
        want = [caller_ids[r] for r in order]
        rows = _query_read(
            f"UNWIND $ids AS i MATCH (n {{id: i}}) "
            f"RETURN n.id AS id, n.`{_CREATE_GUARD_NONCE}` AS w", {"ids": want})
        found = {r["id"] for r in rows}
        if found and found == set(want):
            torn = sorted(r["id"] for r in rows if not _token_complete(r.get("w")))
            if torn:
                # A plan whose batch stopped before its stage statement (its
                # edges or status are missing): never adopted as a replay.
                raise GraphError(
                    f"dag_write_incomplete: {len(torn)} of {len(want)} planned tasks "
                    f"were left incomplete by an earlier write (a writer token is "
                    f"still on them); refusing to adopt them (e.g. {torn[:3]})")
            return want[0], len(order)
        if found:
            raise GraphError(
                f"write_task_dag_atomic: {len(found)} of {len(want)} caller ids exist "
                f"already; refusing a partial plan (e.g. {sorted(found)[:3]})")

    # Pre-warm caches that require graph reads (after local validation)
    _ensure_agent_node()
    _ensure_person_node()
    _get_session_id()

    # Pre-validate: scope exists
    if scope_iri:
        rows = _query_read("MATCH (n {id: $id}) RETURN n.id AS id", {"id": scope_iri})
        if not rows:
            raise GraphError(f"Scope not found: {scope_iri}")

    # Pre-allocate interaction seq (once, outside retry loop)
    global _interaction_seq
    with _interaction_seq_lock:
        _interaction_seq += 1
        interaction_seq = _interaction_seq

    # Pre-compute embeddings (Bedrock calls) — avoid recomputing on retry
    embed_cache = {}  # ref -> embedding vector (list[float])
    for ref in order:
        t = task_map[ref]
        # Mirror _store_jsonld_deferred's embed logic: strings > 3 chars
        parts = []
        for v in [t['title'], t.get('priority', 'medium')]:
            if v and len(v) > 3:
                parts.append(v)
        if t.get('description') and len(t['description']) > 3:
            parts.append(t['description'])
        if parts:
            text = " ".join(parts)[:S3V_EMBED_LENGTH]
            embed_cache[ref] = _embed(text)

    label_clause = f":`{MEMORY_TASK}`"

    def build():
        task_ids = dict(caller_ids) if caller_ids is not None else \
            {ref: _task_id() for ref in order}
        ids = [task_ids[r] for r in order]
        nonce = uuid.uuid4().hex
        ts = _now()
        batch = CypherBatch()
        # (1) Nothing to adopt: every id is absent in this snapshot. A
        # concurrent creator of one of them conflicts on our MERGE instead.
        batch.add("UNWIND $ids AS i OPTIONAL MATCH (x {id: i}) "
                  "WITH count(x) AS c WHERE c = 0", {"ids": ids})
        # (1b) The scope still exists in this snapshot: a scope
        # deleted since the pre-read stops the batch here, before any MERGE,
        # instead of at its isPartOf edge after the tasks are written.
        if scope_iri:
            batch.add("MATCH (sg {id: $scope}) WITH count(sg) AS c WHERE c = 1",
                      {"scope": scope_iri})
        # (2) MERGE on create only, token set ON CREATE.
        for ref in order:
            t = task_map[ref]
            props = {"id": task_ids[ref], DCTERMS_TITLE: t['title'],
                     MEMORY_PRIORITY: t.get('priority', 'medium')}
            if t.get('description'):
                props[DCTERMS_DESC] = t['description']
            batch.add(
                f"MERGE (n{label_clause} {{id: $nid}}) "
                f"ON CREATE SET n += $props, n.`{DCTERMS_CREATED}` = datetime($ts), "
                f"n.`{_CREATE_GUARD_NONCE}` = $nonce",
                {"nid": task_ids[ref], "props": props, "ts": ts, "nonce": nonce})
        # (3) The creation witness: every task carries THIS writer's token.
        # Zero rows here stop every later statement (CypherBatch zero-row
        # propagation), so nothing below runs for a node we did not create.
        batch.add(
            f"UNWIND $ids AS i MATCH (w {{id: i}}) WHERE w.`{_CREATE_GUARD_NONCE}` = $nonce "
            f"WITH count(w) AS c WHERE c = $n",
            {"ids": ids, "nonce": nonce, "n": len(ids)})
        iid = _create_interaction_deferred(batch, "write_task_dag_atomic",
                                           seq=interaction_seq)
        root_id = None
        for ref in order:
            t = task_map[ref]
            nid = task_ids[ref]
            deps = [task_ids[d] for d in t.get('depends_on', []) if d in task_ids]
            parent_id = task_ids.get(t.get('parent'))
            # Remove parent from deps (scheduling deadlock)
            effective_deps = [d for d in deps if d != parent_id] if parent_id else deps
            if iid is not None:  # no session: no Interaction
                _dag_edge_gated(batch, nid, PROV_GENERATED_BY, iid, nonce)
            if scope_iri:
                _dag_edge_gated(batch, nid, DCTERMS_IS_PART_OF, scope_iri, nonce)
            for dep in effective_deps:
                _dag_edge_gated(batch, nid, DCTERMS_REQUIRES, dep, nonce)
            if parent_id:
                _dag_edge_gated(batch, nid, DCTERMS_IS_PART_OF, parent_id, nonce)
            st = t.get('status', 'backlog')
            batch.add(
                f"MERGE (s:`{SKOS_CONCEPT}` {{id: $sid}}) "
                f"ON CREATE SET s.`{RDFS_LABEL}` = $lbl, s.`{SKOS_PREF_LABEL}` = $lbl "
                f"WITH s MATCH (n {{id: $nid}}) WHERE n.`{_CREATE_GUARD_NONCE}` = $nonce "
                f"CREATE (n)-[:`{MEMORY_STATUS}`]->(s)",
                {"sid": _resolve_status(st), "lbl": st, "nid": nid, "nonce": nonce})
            if root_id is None:
                root_id = nid
        # (4) Stage the token: this runs only if every edge and
        # status statement above ran, so a staged token on a committed node
        # says its structure is complete.
        staged = _staged_token(nonce)
        batch.add(
            f"UNWIND $ids AS i MATCH (m {{id: i}}) WHERE m.`{_CREATE_GUARD_NONCE}` = $nonce "
            f"SET m.`{_CREATE_GUARD_NONCE}` = $staged WITH count(m) AS c WHERE c = $n",
            {"ids": ids, "nonce": nonce, "staged": staged, "n": len(ids)})
        # Embeddings last, so a zero-row upsert leaves the structure complete.
        for ref in order:
            vec = embed_cache.get(ref)
            if vec is None:
                continue
            _validate_embedding(vec)
            emb_str = "[" + ",".join(str(x) for x in vec) + "]"
            batch.add(
                f"MATCH (n {{id: $nid}}) WHERE n.`{_CREATE_GUARD_NONCE}` = $staged WITH n "
                f"CALL neptune.algo.vectors.upsert(n, {emb_str}) YIELD success "
                f"WITH success AS _embed_ok",
                {"nid": task_ids[ref], "staged": staged})
        # The token goes in the same transaction; the count says we won.
        batch.add(
            f"UNWIND $ids AS i MATCH (m {{id: i}}) WHERE m.`{_CREATE_GUARD_NONCE}` = $staged "
            f"REMOVE m.`{_CREATE_GUARD_NONCE}` WITH count(m) AS won RETURN won",
            {"ids": ids, "staged": staged})
        all_ids = ids + ([iid] if iid is not None else [])
        return batch, all_ids, ids, root_id, nonce

    for attempt in range(max_retries):
        batch, all_ids, ids, root_id, nonce = build()
        if caller_ids is None:
            # Pre-commit collision check (random ids only)
            existing = _query_read("UNWIND $ids AS i MATCH (n {id: i}) RETURN n.id AS id",
                                   {"ids": all_ids})
            if existing:
                continue
        try:
            # No inner retry layer: this loop owns conflict retries, because
            # it decides whether a retry reuses the ids (caller ids) or mints
            # fresh ones (legacy callers).
            rows = batch.execute()
        except Exception as e:
            if _is_conflict(e) and attempt < max_retries - 1:
                delay = _CONFLICT_BASE_DELAY * (2 ** attempt) + _random.uniform(0, _CONFLICT_BASE_DELAY)
                _log.warning("write_task_dag_atomic: ConflictException on attempt %d, "
                             "rebuilding in %.3fs", attempt + 1, delay)
                time.sleep(delay)
                continue  # rebuild: caller ids are reused, random ids are fresh
            if _is_conflict(e):
                raise ConflictRetryExhausted(
                    f"write_task_dag_atomic: ConflictException after "
                    f"{max_retries} attempts: {_sanitize_error(str(e))}") from e
            raise

        won = (rows[0].get("won") if rows else 0) or 0
        if won == len(ids):
            return root_id, len(order)

        # No won row: read back who holds the ids (one id-keyed read).
        back = _query_read(
            f"UNWIND $ids AS i MATCH (n {{id: i}}) "
            f"RETURN n.id AS id, n.`{_CREATE_GUARD_NONCE}` AS w", {"ids": ids})
        present = {r["id"] for r in back}
        staged = _staged_token(nonce)
        torn = sorted(r["id"] for r in back if r.get("w") == nonce)
        ours = [r["id"] for r in back if r.get("w") == staged]
        if torn:
            # Our MERGEs committed but a gated statement after them matched
            # nothing (an edge target or the Interaction's session or agent
            # node is gone), so the stage statement never ran: these tasks
            # have no status edge (Submit cannot see them) or miss edges.
            # Never success; the raw token
            # stays on them, so a caller-id replay refuses them too.
            raise GraphError(
                f"dag_write_incomplete: {len(torn)} of {len(ids)} tasks were written "
                f"without their edges or status (a gated statement found no target); "
                f"they keep this writer's token and are not adopted (e.g. {torn[:3]})")
        if present == set(ids) and ours:
            # Our write committed; its tail (an embedding) zero-rowed before
            # the REMOVE. Remove our own token (id-keyed, idempotent).
            _query_write(
                f"UNWIND $ids AS i MATCH (m {{id: i}}) WHERE m.`{_CREATE_GUARD_NONCE}` = $staged "
                f"REMOVE m.`{_CREATE_GUARD_NONCE}`", {"ids": ours, "staged": staged},
                retry_on_conflict=True)
            _log.warning("write_task_dag_atomic: embedding_failed for %d task(s)", len(ours))
            return root_id, len(order)
        if not present and scope_iri and not _query_read(
                "MATCH (n {id: $id}) RETURN n.id AS id", {"id": scope_iri}):
            # The scope guard stopped the batch: nothing was written.
            raise GraphError(f"Scope not found: {scope_iri}")
        if caller_ids is not None:
            if present == set(ids) and all(_token_complete(r.get("w")) for r in back):
                return root_id, len(order)  # another writer planned the same ids
            raise GraphError(
                f"write_task_dag_atomic: the plan was not written ({len(present)} of "
                f"{len(ids)} ids present, {len(ours)} with this writer's token)")
        # Random ids collided between the check and the batch: rebuild.

    raise GraphError("ID collision after max retries (write_task_dag_atomic)")


# ---------------------------------------------------------------------------
# Session management
# ---------------------------------------------------------------------------

def _link_session_to_task(session_id: str, task_id: str) -> bool:
    """Link a worker session to the task it's executing. Returns True when the
    edge exists afterwards. The task is matched first, so a missing Task/Bug
    writes nothing (no orphan Session) and returns False. Raises on graph
    errors; callers that must not launch an unlinked run check both (USI M2)."""
    rows = _query_write(
        f"MATCH (t {{id: $tid}}) WHERE (t:`{MEMORY_TASK}` OR t:`{MEMORY_BUG}`) "
        f"MERGE (s:`{MEMORY_SESSION}` {{id: $sid}}) "
        f"ON CREATE SET s.`{DCTERMS_CREATED}` = datetime($ts) "
        f"MERGE (s)-[:`{DCTERMS_IS_PART_OF}`]->(t) "
        f"RETURN count(t) AS n",
        {"sid": session_id, "tid": task_id, "ts": _now()},
        retry_on_conflict=True)
    return bool(rows) and int((rows[0] or {}).get("n") or 0) > 0


_SESSION_UNRESOLVED = object()  # sentinel: read_session_id not yet called
_session_id_cached = _SESSION_UNRESOLVED  # type: ignore[assignment]
_session_pinned: str | None = None  # short id pinned by a hook/capture caller


def pin_session_id(sid: str | None) -> None:
    """Use this session for the process instead of the cwd's state file.

    For callers whose run directory is not the process cwd (the stop hook's
    payload cwd, capture's payload session, a KiRoom-attached server). The
    value comes from session_identity (the file) or a host's own key, never
    from a session-id env var. The one host key read from env is
    KiRoom's thread (neptune_memory.kiroom: an entry-only label, or the
    room/thread pair scoped by the plugin's host marker), pending a recorded
    amendment to the session-file rule. Resets the cache so the next _get_session_id
    uses it."""
    global _session_pinned, _session_id_cached
    from neptune_memory import session_identity as _si
    _session_pinned = _si.short_id(sid) if sid else None  # None clears the pin
    _si.pin_session_id(sid)  # episodes (local storage) read the same pin
    _session_id_cached = _SESSION_UNRESOLVED
_agent_node_id_cached = None
_person_node_id_cached = None
_interaction_seq = 0
_interaction_seq_lock = threading.Lock()


def _current_login() -> str | None:
    """Return the current user login from env, or None if unavailable.

    Checks (in order): NEPTUNE_MEMORY_USER_LOGIN, NEPTUNE_MEMORY_USER, USER.
    Returns None when no identity is available — callers must handle None
    (skip person attribution rather than minting a shared 'unknown' Person).
    """
    return (os.environ.get("NEPTUNE_MEMORY_USER_LOGIN")
            or os.environ.get("NEPTUNE_MEMORY_USER")
            or os.environ.get("USER")
            or None)

def _get_session_id() -> str | None:
    """Resolve session id: pinned (pin_session_id), else the state file, else None.

    Returns the full IRI (``session/s-{hex}``) or None for non-agent processes.
    Cached per process: only the first call reads the file.

    Design (USI v10 Layer 4b): the MCP server validates session presence at
    startup via ``require_session_id``; ``_get_session_id`` returns None for
    non-agent callers (supervisor, worker-loop) so their graph writes carry
    no session attribution. A session id is **never generated** here.
    """
    global _session_id_cached
    if _session_id_cached is not _SESSION_UNRESOLVED:
        return _session_id_cached  # type: ignore[return-value]
    from neptune_memory.session_identity import read_session_id, to_iri
    sid = _session_pinned or read_session_id()
    if sid is not None:
        _session_id_cached = _iri("session", sid)  # full IRI form
        # Link session to task if running as a worker (NEPTUNE_TASK_ID env var)
        _task_id_env = os.environ.get("NEPTUNE_TASK_ID")
        if _task_id_env:
            _tid = _resolve_id(_task_id_env)
            try:
                if not _link_session_to_task(_session_id_cached, _tid):
                    _log.warning("session %s not linked: task %s not found",
                                 _session_id_cached, _tid)
            except Exception:
                pass  # Non-fatal — don't block worker on linkage failure
    else:
        _session_id_cached = None
    return _session_id_cached

def _ensure_agent_node():
    """Find-or-create SoftwareAgent for current agent. Cached after first call.

    Uses MERGE to avoid duplicate nodes when multiple processes start
    simultaneously with the same agent name.
    """
    global _agent_node_id_cached
    # A pane bound by AgentAssume writes as that agent. The binding was
    # verified when it was made; it is read fresh (never cached) so a later
    # AgentAssume or AgentRelease takes effect on the next write.
    try:
        from neptune_memory import agent_runs as _ar
        _bound = _ar.read_binding("agent")
        if _bound:
            return _resolve_id(_bound)
    except Exception:  # noqa: BLE001 - fall back to the named agent
        pass
    if _agent_node_id_cached:
        return _agent_node_id_cached
    agent_name = os.environ.get("NEPTUNE_MEMORY_AGENT_NAME", "kiro-cli")
    aid = _agent_node_id()
    rows = _query_write(
        f"MERGE (a:`{PROV_SOFTWARE_AGENT}` {{`{SCHEMA_NAME}`: $name}}) "
        f"ON CREATE SET a.id = $id, a.`{DCTERMS_CREATED}` = datetime($ts) "
        f"RETURN a.id AS id",
        {"name": agent_name, "id": aid, "ts": _now()},
        retry_on_conflict=True)
    _agent_node_id_cached = rows[0]["id"]
    return _agent_node_id_cached


def _ensure_person_node() -> str | None:
    """Find-or-create Person for the current user. Cached after first call.

    Returns None when no user identity is available (no login env var set).
    An absent Person is recoverable; a shared 'unknown' Person that
    collects unrelated agents behind a single actedOnBehalfOf is not.

    Cache values: None (unchecked), "" (no identity — sentinel, warn once),
    or a Person IRI string.

    Uses MERGE on memory:login to avoid duplicate Person nodes when
    multiple processes run under the same login.  Parallels
    _ensure_agent_node().
    """
    global _person_node_id_cached
    if _person_node_id_cached is not None:
        return _person_node_id_cached if _person_node_id_cached else None
    login = _current_login()
    if login is None:
        _log.warning("No user identity available (NEPTUNE_MEMORY_USER_LOGIN, "
                     "NEPTUNE_MEMORY_USER, USER all unset) — skipping Person attribution")
        _person_node_id_cached = ""  # sentinel: warn once, skip on subsequent calls
        return None
    pid = _person_id()
    rows = _query_write(
        f"MERGE (p:`{PROV_PERSON}` {{`{MEMORY_LOGIN}`: $login}}) "
        f"ON CREATE SET p.id = $id, p.`{SCHEMA_NAME}` = $login, "
        f"p.`{DCTERMS_CREATED}` = datetime($ts) "
        f"RETURN p.id AS id",
        {"login": login, "id": pid, "ts": _now()},
        retry_on_conflict=True)
    _person_node_id_cached = rows[0]["id"]
    return _person_node_id_cached

def _ensure_session_node() -> str | None:
    """MERGE the current Session node (no edges) and return its id.

    For callers that reference the session from a document passed to
    _store_jsonld: validation checks reference targets exist before
    _prepare_interaction MERGEs the session.  Idempotent.
    """
    sid = _get_session_id()
    if sid is None:
        return None  # non-agent process: no session
    _query_write(
        f"MERGE (s:`{MEMORY_SESSION}` {{id: $sid}}) "
        f"ON CREATE SET s.`{DCTERMS_CREATED}` = datetime($ts)",
        {"sid": sid, "ts": _now()},
        retry_on_conflict=True)
    return sid


_agent_run_pinned: str | None = None


def pin_agent_run(run_id: str | None) -> None:
    """Use this run (not the pane's pointer) for the process. For the stop
    hook, which files a turn under the run its prompt record named. The run
    is still checked to be open and part of the session before any write
    links to it. ``None`` clears the pin."""
    global _agent_run_pinned
    _agent_run_pinned = run_id or None


def _open_run_for_session(sid: str | None) -> str | None:
    """This pane's open AgentRun for ``sid``, or None. READ-ONLY.

    Only reads the pane's pointer file and, when one exists, confirms in the
    graph that the run is in THIS graph, still open, and part of the same
    Session. Never starts, rotates or closes a run (AgentAssume / SetModel /
    AgentRelease do that). Any failure means "no run": the write goes ahead
    exactly as it does without runs.
    """
    if not sid:
        return None
    try:
        from neptune_memory import agent_runs
        rid = _agent_run_pinned or agent_runs.active_run_id(session=sid)
        if not rid:
            return None
        rows = _query_read(
            f"MATCH (r:`{MEMORY_AGENT_RUN}` {{id: $rid}})"
            f"-[:`{DCTERMS_IS_PART_OF}`]->(s:`{MEMORY_SESSION}` {{id: $sid}}) "
            f"WHERE r.`{PROV_ENDED_AT}` IS NULL RETURN r.id AS id",
            {"rid": rid, "sid": sid})
        return rid if rows else None
    except Exception:
        return None


def _prepare_interaction(summary: str = "") -> dict | None:
    """Session/agent prep + Interaction id/seq allocation (no Interaction write).

    MERGEs the Session node and its attribution edges (idempotent, safe to
    commit even if the caller's later write fails), allocates the next seq
    and a fresh Interaction id, and returns everything needed to build the
    Interaction CREATE statement via _interaction_create_stmt().

    MAINTENANCE NOTE: edges are created outside _store_edge due to the
    recursion constraint (_store_jsonld → _next_interaction → _store_jsonld
    would be infinite). Edge types created here and in
    _interaction_create_stmt:
      - prov:wasAttributedTo (Session→Agent, Session→Person, Interaction→Agent)
      - dcterms:isPartOf (Interaction→Session)
    Agent→Person actedOnBehalfOf is deliberately omitted — the agent node is
    graph-wide (one per name), so on multi-user graphs it would accumulate
    edges to every human. Session→Person is session-scoped and sufficient.
    If _store_edge validation rules change, verify these edges still comply.
    """
    sid = _get_session_id()
    if sid is None:
        return None  # non-agent process: no session, no interaction
    global _interaction_seq
    with _interaction_seq_lock:
        _interaction_seq += 1
        seq = _interaction_seq
    aid = _ensure_agent_node()
    pid = _ensure_person_node()
    iid = _iri("interaction", _id("int-"))
    ts = _now()
    # Session: MERGE + attribution edges to agent (and person if available).
    if pid:
        _query_write(
            f"MERGE (s:`{MEMORY_SESSION}` {{id: $sid}}) "
            f"ON CREATE SET s.`{DCTERMS_CREATED}` = datetime($ts) "
            f"WITH s "
            f"MATCH (a {{id: $aid}}), (p {{id: $pid}}) "
            f"MERGE (s)-[:`{PROV_ATTRIBUTED_TO}`]->(a) "
            f"MERGE (s)-[:`{PROV_ATTRIBUTED_TO}`]->(p)",
            {"sid": sid, "aid": aid, "pid": pid, "ts": ts},
            retry_on_conflict=True)
    else:
        _query_write(
            f"MERGE (s:`{MEMORY_SESSION}` {{id: $sid}}) "
            f"ON CREATE SET s.`{DCTERMS_CREATED}` = datetime($ts) "
            f"WITH s "
            f"MATCH (a {{id: $aid}}) "
            f"MERGE (s)-[:`{PROV_ATTRIBUTED_TO}`]->(a)",
            {"sid": sid, "aid": aid, "ts": ts},
            retry_on_conflict=True)
    return {"sid": sid, "aid": aid, "iid": iid, "seq": seq,
            "summary": summary, "ts": ts,
            "run": _open_run_for_session(sid)}


def _interaction_create_stmt(prep: dict, gate_id: str | None = None) -> tuple[str, dict]:
    """Return (cypher, params) that CREATE the Interaction + its edges.

    If gate_id is given, the statement first MATCHes the node with that id
    and also creates (gate)-[prov:wasGeneratedBy]->(Interaction); a zero-row
    MATCH (gate node absent, e.g. a guarded CREATE that wrote nothing)
    writes no Interaction at all.
    """
    params = {"sid": prep["sid"], "aid": prep["aid"], "iid": prep["iid"],
              "seq": prep["seq"], "summary": prep["summary"], "ts": prep["ts"]}
    if gate_id is not None:
        match = "MATCH (g {id: $gid}), (s {id: $sid}), (a {id: $aid})"
        params["gid"] = gate_id
    else:
        match = "MATCH (s {id: $sid}), (a {id: $aid})"
    run_id = prep.get("run")
    if run_id:
        match += ", (ru {id: $run})"
        params["run"] = run_id
    match += " "
    cypher = (
        f"{match}"
        f"CREATE (n:`{MEMORY_INTERACTION}` {{id: $iid, `{MEMORY_SESSION_ID}`: $sid, "
        f"  `{MEMORY_SEQ}`: $seq, `{DCTERMS_DESC}`: $summary, `{DCTERMS_CREATED}`: datetime($ts)}}) "
        f"CREATE (n)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
        f"CREATE (n)-[:`{PROV_ATTRIBUTED_TO}`]->(a)")
    if run_id:
        cypher += f" CREATE (n)-[:`{DCTERMS_IS_PART_OF}`]->(ru)"
    if gate_id is not None:
        cypher += f" CREATE (g)-[:`{PROV_GENERATED_BY}`]->(n)"
    return cypher, params


def _next_interaction(summary: str = "") -> str | None:
    """Create an Interaction node for the current tool call, return its id.

    Thin wrapper: _prepare_interaction (Session MERGE + id/seq) then the
    Interaction CREATE as its own query. Callers that need the Interaction
    to commit atomically with (and only with) their write use the two
    halves directly — see _store_jsonld.
    """
    prep = _prepare_interaction(summary)
    if prep is None:
        return None  # non-agent process: no session, no interaction
    cypher, params = _interaction_create_stmt(prep)
    # retry_on_conflict=True is safe: on ConflictException the entire
    # transaction is rolled back and the fresh interaction ID is unique.
    _query_write(cypher, params, retry_on_conflict=True)
    return prep["iid"]

# ---------------------------------------------------------------------------
# Embedding providers (the default is the graph's original Bedrock model)
# ---------------------------------------------------------------------------

_bedrock = None

def _get_bedrock():
    global _bedrock
    client = _bedrock
    if client is None:
        with _client_lock:
            # Made once, under the lock a credential refresh holds, as
            # _s3_client() is.
            if _bedrock is None:
                import boto3
                from botocore.config import Config
                _bedrock = boto3.Session(
                    profile_name=_get_profile(),
                    region_name=_aws_region()
                ).client("bedrock-runtime",
                         config=Config(read_timeout=5, connect_timeout=2))
            client = _bedrock
    return client

# Transient Bedrock InvokeModel error codes (botocore ``Error.Code``) that the
# embedding call retries. ModelErrorException is Bedrock's "unexpected error
# during processing. Try your request again." (1 of 8 writers in a
# CreateEntity race test got it). Validation, access and credential errors
# are never in this set; credential errors keep their own refresh path below.
_EMBED_TRANSIENT_CODES = frozenset({
    "ModelErrorException", "ModelNotReadyException", "ModelTimeoutException",
    "ThrottlingException", "TooManyRequestsException",
    "ServiceUnavailableException", "InternalServerException",
})
_EMBED_MAX_RETRIES = 3       # retries after the first try
_EMBED_BASE_DELAY = 0.25     # s; sleeps 0.25, 0.5, 1.0 plus up to 0.25 jitter each (<= 2.5 s)


def _is_transient_bedrock_error(e: Exception) -> bool:
    resp = getattr(e, "response", None)
    if not isinstance(resp, dict):
        return False
    return resp.get("Error", {}).get("Code", "") in _EMBED_TRANSIENT_CODES


def _invoke_embedding(bedrock, kw: dict):
    """``bedrock.invoke_model(**kw)`` with bounded backoff on transient errors.

    Any other error, or the last transient one, is raised unchanged, so the
    caller's credential handling and failure behaviour stay as they were.
    """
    for attempt in range(_EMBED_MAX_RETRIES + 1):
        try:
            return bedrock.invoke_model(**kw)
        except Exception as e:
            if attempt >= _EMBED_MAX_RETRIES or not _is_transient_bedrock_error(e):
                raise
            code = e.response["Error"]["Code"]
            delay = _EMBED_BASE_DELAY * (2 ** attempt) + _random.uniform(0, _EMBED_BASE_DELAY)
            _log.warning("embedding InvokeModel %s; retry %d/%d in %.2fs",
                         code, attempt + 1, _EMBED_MAX_RETRIES, delay)
            time.sleep(delay)

def _is_model_access_error(e: Exception) -> bool:
    """True when Bedrock refused the model itself: model access not enabled,
    IAM denying bedrock:InvokeModel, or a model this Region does not offer.
    A credential refresh fixes none of these."""
    resp = getattr(e, "response", None)
    if not isinstance(resp, dict) or not isinstance(resp.get("Error"), dict):
        return False
    code = str(resp["Error"].get("Code", ""))
    message = str(resp["Error"].get("Message", ""))
    if code == "AccessDeniedException":
        return "model" in message.lower() or "bedrock:InvokeModel" in message
    if code in ("ValidationException", "ResourceNotFoundException"):
        low = message.lower()
        return "model identifier" in low or "model id" in low or "on-demand throughput" in low \
            or "not supported in this region" in low or "model is not" in low
    return False


def _invoke_embedding_model(model_id: str, payload: dict) -> dict:
    """Host-owned Bedrock invocation: preserve refresh and usage accounting."""
    kw = dict(modelId=model_id,
              contentType="application/json", accept="application/json",
              body=json.dumps(payload))
    bedrock = _get_bedrock()
    _t0 = time.time()
    try:
        resp = _invoke_embedding(bedrock, kw)
    except Exception as e:
        if _is_model_access_error(e):
            # Not a credential problem: refreshing would not help, and the
            # credential hint would send the user to the wrong fix.
            from neptune_memory.embedding_providers import EmbeddingError
            raise EmbeddingError(f"Bedrock refused embedding model {model_id}: {_sanitize_error(str(e))}. "
                                 "Run `neptune-memory doctor` for the fix") from e
        if _is_credential_error(e):
            _refresh_credentials_for_retry()
            try:
                resp = _invoke_embedding(_get_bedrock(), kw)
            except Exception as e2:
                raise RuntimeError(
                    f"Credential retry failed: {_sanitize_error(str(e2))}\nRun:\n  {_credential_hint()}") from e2
        else:
            raise
    stream = resp["body"]
    try:
        body = json.loads(stream.read())
    finally:
        stream.close()
    # Some Bedrock embedding models report tokens in the body; others only in
    # the response's input token header.
    headers = (resp.get("ResponseMetadata") or {}).get("HTTPHeaders") or {}
    tokens = body.get("inputTextTokenCount")
    if tokens is None:
        try:
            tokens = int(headers.get("x-amzn-bedrock-input-token-count") or 0)
        except (TypeError, ValueError):
            tokens = 0
    _record_bedrock_usage("embed", model_id, input_tokens=tokens,
                          elapsed_ms=int((time.time() - _t0) * 1000))
    return body


_EMBED_CONTEXT = None


def _embedding_context():
    """One context per process, so the provider cache key is stable."""
    global _EMBED_CONTEXT
    if _EMBED_CONTEXT is None:
        from neptune_memory.embedding_providers import ProviderContext
        # Looked up per call, so the host function can be replaced (tests).
        _EMBED_CONTEXT = ProviderContext(
            invoke_bedrock=lambda model_id, payload: _invoke_embedding_model(model_id, payload))
    return _EMBED_CONTEXT


def _reset_embedding_identity():
    """Forget the cached GraphVersion embedding identity (re-read next time)."""
    global _embedding_identity
    _embedding_identity = None


def _graph_embedding_identity() -> list:
    """[{"model", "state"}] of the required GraphVersion, cached for _GV_TTL."""
    global _embedding_identity
    cached = _embedding_identity
    if cached is not None and time.monotonic() - cached[1] < _GV_TTL:
        return cached[0]
    rows = _raw_query(
        f"MATCH (gv:`{MEMORY_GRAPH_VERSION}` {{id: $id}}) "
        f"RETURN gv.`{MEMORY_EMBEDDING_MODEL}` AS model, "
        f"gv.`{MEMORY_EMBEDDING_STATE}` AS state",
        {"id": REQUIRED_GRAPH_VERSION})
    rows = [{"model": r.get("model"), "state": r.get("state")} for r in rows]
    _embedding_identity = (rows, time.monotonic())
    return rows


def _embed(text: str, *, purpose: str = "document") -> list[float]:
    """Embed with the selected provider, refusing a vector space the graph does
    not record. The graph's identity is read at most once per _GV_TTL; a
    mismatch re-reads it once (another harness may have changed it) before
    failing, and an identity or configuration failure drops the cache."""
    from neptune_memory.embedding_providers import (
        EmbeddingError, configured_provider, embed, require_graph_identity)
    for attempt in (0, 1):
        rows = _graph_embedding_identity()
        legacy = rows[0].get("model") if len(rows) == 1 else None
        try:
            provider = configured_provider(_embedding_context(), legacy_model=legacy)
            require_graph_identity(provider, rows)
            break
        except EmbeddingError:
            # Identity or configuration: the graph may have changed. An input
            # or inference error below keeps the cached identity.
            _reset_embedding_identity()
            if attempt:
                raise
    return embed(provider, text, purpose=purpose)


def _embed_query(text: str) -> list[float]:
    """Embed a search query (providers may encode queries differently)."""
    return _embed(text, purpose="query")

def _embed_node(node_id: str, text: str):
    """Embed text and upsert vector for a node."""
    emb = _embed(text)
    _validate_embedding(emb)
    emb_str = "[" + ",".join(str(x) for x in emb) + "]"
    _query_write(
        f"MATCH (n {{id: $id}}) CALL neptune.algo.vectors.upsert(n, {emb_str}) YIELD success RETURN success",
        {"id": node_id})


def _embed_resource(node_id: str, text: str, s3_uri: str, summary: str):
    """Single embedding call → graph vector + S3Vectors. Used by ResourceCreate."""
    emb = _embed(text[:S3V_EMBED_LENGTH])
    # Graph vector
    emb_str = "[" + ",".join(str(x) for x in emb) + "]"
    _query_write(
        f"MATCH (n {{id: $id}}) CALL neptune.algo.vectors.upsert(n, {emb_str}) YIELD success RETURN success",
        {"id": node_id})
    # S3Vectors cold-tier
    name = _s3v_bucket_name()
    if name:
        kw = dict(vectorBucketName=name, indexName="overflow",
                  vectors=[{"key": node_id,
                            "data": {"float32": emb},
                            "metadata": {"field": "content", "s3_uri": s3_uri or "", "summary": summary or ""}}])
        _s3v_put_vectors(**kw)


def _s3v_put_vectors(**kw):
    """put_vectors with the same credential refresh/retry path as _embed and
    _query. Every S3Vectors put MUST go through here."""
    try:
        with _timed_s3():
            _get_s3v().put_vectors(**kw)
    except Exception as e:
        if not _is_credential_error(e):
            raise
        _refresh_credentials_for_retry()
        try:
            with _timed_s3():
                _get_s3v().put_vectors(**kw)
        except Exception as e2:
            raise RuntimeError(
                f"Credential retry failed: {_sanitize_error(str(e2))}\nRun:\n  {_credential_hint()}") from e2

# ---------------------------------------------------------------------------
# Abstract generation (Bedrock) — replaces dumb truncation for S3-tiered content
# ---------------------------------------------------------------------------

_ABSTRACT_MAX = 200  # chars — target length for generated abstracts

#: Bedrock model for generated abstracts (NEPTUNE_MEMORY_SUMMARY_MODEL).
DEFAULT_SUMMARY_MODEL = "amazon.nova-micro-v1:0"
#: The NEPTUNE_MEMORY_SUMMARY_MODEL value that turns generated abstracts off.
SUMMARY_MODEL_OFF = "off"


def _summary_model() -> str | None:
    """The summary model id, or None when NEPTUNE_MEMORY_SUMMARY_MODEL is
    ``off``: abstracts are then the content cut to length, with no Bedrock
    call. Unset or empty means DEFAULT_SUMMARY_MODEL. Read per call."""
    value = os.environ.get("NEPTUNE_MEMORY_SUMMARY_MODEL", "").strip()
    if not value:
        return DEFAULT_SUMMARY_MODEL
    if value.lower() == SUMMARY_MODEL_OFF:
        return None
    return value


def _truncated_abstract(content: str, max_length: int) -> str:
    return content[:max_length].strip() + "..."


def _generate_abstract(content: str, content_type: str = "text/plain",
                       max_length: int = _ABSTRACT_MAX) -> str:
    """Generate a concise abstract via Bedrock, with truncation fallback.

    max_length is the target character count. Bedrock is prompted to respect
    it; output is capped at 2x max_length as a safety net against verbose
    model responses. With NEPTUNE_MEMORY_SUMMARY_MODEL=off no model is
    called and the abstract is the content cut to max_length.
    """
    if len(content) <= max_length:
        return content
    model_id = _summary_model()
    if model_id is None:
        return _truncated_abstract(content, max_length)
    # Content-type-aware prompt
    if content_type and content_type.startswith(("text/x-python", "text/x-sh",
                                                  "application/javascript")):
        task = "Summarize what this code does"
    elif content_type in ("application/json", "application/yaml"):
        task = "Summarize this configuration or data"
    else:
        task = "Summarize this content"
    prompt = (f"{task} in at most {max_length} characters. "
              f"Return ONLY the summary, no preamble.\n\n{content[:8000]}")
    try:
        kw = dict(modelId=model_id,
                  contentType="application/json", accept="application/json",
                  body=json.dumps({"inferenceConfig": {"max_new_tokens": max_length // 4},
                                   "messages": [{"role": "user",
                                                  "content": [{"text": prompt}]}]}))
        bedrock = _get_bedrock()
        _t0 = time.time()
        try:
            resp = bedrock.invoke_model(**kw)
        except Exception as e:
            if _is_credential_error(e):
                _refresh_credentials_for_retry()
                try:
                    resp = _get_bedrock().invoke_model(**kw)
                except Exception as e2:
                    raise RuntimeError(
                        f"Credential retry failed: {_sanitize_error(str(e2))}\nRun:\n  {_credential_hint()}") from e2
            else:
                raise
        result = json.loads(resp["body"].read())
        usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
        _record_bedrock_usage("summary", kw["modelId"],
                              input_tokens=usage.get("inputTokens", 0),
                              output_tokens=usage.get("outputTokens", 0),
                              elapsed_ms=int((time.time() - _t0) * 1000))
        text = result["output"]["message"]["content"][0]["text"].strip()
        # Cap at 2x target to prevent graph pollution from verbose output
        return text[:max_length * 2]
    except RuntimeError:
        raise  # credential errors must propagate
    except Exception:
        # Fallback to truncation if Bedrock fails (non-credential errors only)
        return _truncated_abstract(content, max_length)

# ---------------------------------------------------------------------------
# Status helpers
# ---------------------------------------------------------------------------

def _validate_status(s):
    """Check if status value is a near-match to known vocabulary. Returns warnings list."""
    if not s or s in _STATUS_MAP or s.startswith("http"):
        return []
    lower = s.lower().replace("_", "-")
    for known in _STATUS_MAP:
        if lower == known:
            return [f"Warning: '{s}' looks like '{known}' — did you mean '{known}'? Pass validate=False to override."]
    return []

def _resolve_status(s):
    """Accept short name or vocab IRI -> return vocab IRI."""
    if not s: return s
    if s in _STATUS_MAP: return _STATUS_MAP[s]
    if s.startswith("http"): return s
    raise GraphError(f"Unknown status: '{s}'. Valid: {', '.join(sorted(_STATUS_MAP))}")

def _set_status(entity_id, status_short):
    """Create/update status edge from entity to SKOS Concept node.

    Atomic: MERGE concept + DELETE old edge + CREATE new edge in one query.
    retry_on_conflict=True is safe here because retry produces the same
    end state (same status value).  Do NOT use _set_status in a sequence
    where different status values are set — a spurious retry of the first
    call after the second committed would overwrite the second value.
    """
    status_iri = _resolve_status(status_short)
    lbl = status_short if status_short in _STATUS_MAP else status_iri.rsplit("#", 1)[-1]
    _query_write(
        f"MERGE (s:`{SKOS_CONCEPT}` {{id: $sid}}) "
        f"ON CREATE SET s.`{RDFS_LABEL}` = $lbl, s.`{SKOS_PREF_LABEL}` = $lbl "
        f"WITH s "
        f"MATCH (n {{id: $nid}}) "
        f"OPTIONAL MATCH (n)-[old:`{MEMORY_STATUS}`]->() DELETE old "
        f"WITH DISTINCT n, s "
        f"CREATE (n)-[:`{MEMORY_STATUS}`]->(s)",
        {"sid": status_iri, "lbl": lbl, "nid": entity_id},
        retry_on_conflict=True)

# ---------------------------------------------------------------------------
# Secrets redaction guard (detect-secrets)
# ---------------------------------------------------------------------------

_secrets_scanner = None

def _get_secrets_scanner():
    global _secrets_scanner
    if _secrets_scanner is None:
        try:
            from detect_secrets.settings import default_settings
            from detect_secrets.core.scan import scan_line
            _secrets_scanner = scan_line
        except ImportError:
            _secrets_scanner = False
    return _secrets_scanner

# Kiro API keys (ksk_ + alphanumerics; issued keys are 32 after the prefix).
# detect-secrets has no plugin for them, and Fargate CI shards run kiro-cli --
# including --trust-all-tools workers -- with KIRO_API_KEY in their
# environment, so an `env` dump in a tool response or episode must not carry
# it into the graph. Applied even when detect-secrets is not installed.
_KIRO_API_KEY_RE = _re.compile(r"ksk_[A-Za-z0-9]{8,}")


#: detect-secrets detectors whose secret types _redact_secrets redacts.
_KEPT_SECRET_DETECTORS = ("AWSKeyDetector", "PrivateKeyDetector", "BasicAuthDetector",
                          "SlackDetector", "TwilioKeyDetector")
_KEPT_SECRET_TYPES = ("AWS Access Key", "Private Key", "Basic Auth Credentials",
                      "Slack Token", "Twilio API Key")


#: Self-identifying tokens detect-secrets' kept detectors miss: GitHub tokens, JSON Web Tokens and Slack tokens
#: including app-level ``xapp-`` tokens (SlackDetector finds only ``xox?-``).
#: Applied for every caller, with or without detect-secrets, after it runs, so
#: a token the scanner already reports keeps its existing warning line.
#: The GitHub rule matches stateless installation tokens (ghs_<APPID>_<JWT>)
#: whole, as in neptune_memory.redact.
_EXTRA_TOKEN_RES = (
    ("GitHub Token", _re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_-]{20,}(?:\.[A-Za-z0-9_-]+)*|github_pat_[A-Za-z0-9_]{20,})")),
    ("JSON Web Token", _re.compile(
        r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")),
    ("Slack Token", _re.compile(r"\b(?:xox[a-z]-[A-Za-z0-9-]{10,}|xapp-[A-Za-z0-9-]{10,})")),
)

#: Telemetry name of the once-per-process "detect-secrets is missing" record.
SCANNER_MISSING_TELEMETRY = "SecretScannerMissing"
#: Modes ("legacy", "harvested") already reported in this process.
_scanner_missing_reported: set = set()


class ScannerUnavailable(Exception):
    """The fail-closed redaction could not scan (``_redact_secrets(fail_closed=True)``).

    ``missing`` is True when detect-secrets is not installed, False when it is
    installed but a detector could not be loaded or raised.
    """

    def __init__(self, missing: bool):
        super().__init__("secret scanner missing" if missing else "secret scanner failed")
        self.missing = missing


def _report_scanner_missing(mode: str) -> None:
    """One warning and one telemetry record per process and mode when
    detect-secrets is missing. Never logged in a hook process: a hook's stderr
    reaches the model's context, and telemetry keeps hook records off stderr
    itself."""
    if mode in _scanner_missing_reported:
        return
    _scanner_missing_reported.add(mode)
    try:
        from neptune_memory import telemetry as _tm
        if not _tm._HOOK_PROCESS:
            _log.warning("detect-secrets is not installed: only the built-in patterns "
                         "redact graph writes on this host")
        _tm.emit(SCANNER_MISSING_TELEMETRY, 0, "error", error_type="other",
                 properties={"mode": mode})
    except Exception:
        pass  # reporting must never break a write


def _redact_extra_tokens(text: str, warnings: list[str]) -> str:
    for label, rx in _EXTRA_TOKEN_RES:
        text, n = rx.subn(f"[REDACTED:{label}]", text)
        if n:
            warnings.append(f"redacted {n} {label}")
    return text


def _redact_secrets(text: str, *, fail_closed: bool = False) -> tuple[str, list[str]]:
    """Scan text for secrets, redact them, return (clean_text, warnings).

    Row 31: without detect-secrets a legacy caller still
    gets the regex patterns and its text is written (one warning and one
    telemetry record per process). ``fail_closed=True`` is for v2 harvested
    text only (``neptune_memory.backfill.redaction``): a missing scanner, or one
    that cannot load a detector or raises, raises ScannerUnavailable instead
    of returning partly scanned text. test_bf2_redaction pins which caller
    uses which mode.
    """
    if not text:
        return text, []
    warnings = []
    text, n = _KIRO_API_KEY_RE.subn("[REDACTED:Kiro API Key]", text)
    if n:
        warnings.append(f"redacted {n} Kiro API Key")
    scanner = _get_secrets_scanner()
    if not scanner:
        _report_scanner_missing("harvested" if fail_closed else "legacy")
        if fail_closed:
            raise ScannerUnavailable(missing=True)
        return _redact_extra_tokens(text, warnings), warnings
    from detect_secrets.settings import transient_settings
    from detect_secrets.core import scan as _ds_scan
    lines = text.split("\n")
    clean = []
    try:
        # Only the detectors of the kept types run: every other detector's hits
        # were dropped anyway, and running all of them cost seconds per MB of tool
        # output in the Stop hook (tooltrap_stage redacts every tool event).
        with transient_settings({"plugins_used": [{"name": n} for n in _KEPT_SECRET_DETECTORS]}):
            for i, line in enumerate(lines):
                secrets = [s for s in _ds_scan.scan_line(line) if s.type in _KEPT_SECRET_TYPES]
                if secrets:
                    for s in secrets:
                        warnings.append(f"Line {i+1}: redacted {s.type}")
                        line = line.replace(s.secret_value, f"[REDACTED:{s.type}]")
                clean.append(line)
    except Exception as exc:
        if fail_closed:
            raise ScannerUnavailable(missing=False) from exc
        raise  # legacy callers keep the scanner's own error, as before
    return _redact_extra_tokens("\n".join(clean), warnings), warnings

# ---------------------------------------------------------------------------
# S3 tiering — large content to S3, summary inline
# ---------------------------------------------------------------------------

_s3 = None
def _s3_client():
    global _s3
    client = _s3
    if client is None:
        with _client_lock:
            # Made once, under the lock a credential refresh holds.
            if _s3 is None:
                import boto3
                _s3 = boto3.Session(profile_name=_get_profile(), region_name=_aws_region()).client("s3")
            client = _s3
    return client

_s3v_client = None
def _get_s3v():
    global _s3v_client
    client = _s3v_client
    if client is None:
        with _client_lock:
            # Made once, under the lock a credential refresh holds, as
            # _s3_client() is.
            if _s3v_client is None:
                import boto3
                _s3v_client = boto3.Session(
                    profile_name=_get_profile(),
                    region_name=_aws_region()
                ).client("s3vectors")
            client = _s3v_client
    return client

def _s3v_bucket_name():
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    return f"neptune-memory-{gid}" if gid else None

def _s3v_ensure_index():
    """Ensure S3 vector bucket and overflow index exist (idempotent)."""
    name = _s3v_bucket_name()
    if not name: return False
    c = _get_s3v()
    try:
        c.create_vector_bucket(vectorBucketName=name)
    except c.exceptions.ConflictException:
        pass
    try:
        c.create_index(vectorBucketName=name, indexName="overflow",
                        dataType="float32", dimension=1024, distanceMetric="cosine")
    except c.exceptions.ConflictException:
        pass
    return True

def _s3v_put(entity_id: str, text: str, metadata: dict):
    """Embed text and store vector in S3Vectors overflow index."""
    name = _s3v_bucket_name()
    if not name: return
    emb = _embed(text)
    _s3v_put_vectors(
        vectorBucketName=name, indexName="overflow",
        vectors=[{"key": entity_id,
                  "data": {"float32": emb},
                  "metadata": {k: v for k, v in metadata.items() if v}}])

def _s3v_search(query_text: str, top_k: int = 10) -> list[dict]:
    """Search S3Vectors overflow index. Returns [{key, distance, metadata}]."""
    name = _s3v_bucket_name()
    if not name: return []
    emb = _embed(query_text, purpose="query")
    with _timed_s3():
        resp = _get_s3v().query_vectors(
            vectorBucketName=name, indexName="overflow",
            topK=top_k, queryVector={"float32": emb},
            returnMetadata=True, returnDistance=True)
    return [{"id": v["key"], "distance": v.get("distance", 0),
             "metadata": v.get("metadata", {})} for v in resp.get("vectors", [])]

def _tier_to_s3(content: str, entity_id: str, field: str,
                content_type: str = "text/plain") -> tuple[str, str]:
    """If content > S3_THRESHOLD, write to S3 and return (abstract, s3_uri).

    Generates a real abstract via Bedrock instead of dumb truncation.
    Also stores embedding in S3Vectors for cold-tier search."""
    if len(content) <= S3_THRESHOLD:
        return content, ""
    bucket = os.environ.get("NEPTUNE_MEMORY_S3_BUCKET")
    if not bucket:
        gid = os.environ.get("NEPTUNE_GRAPH_ID")
        if gid:
            bucket = f"neptune-memory-{gid}"
        else:
            raise RuntimeError("NEPTUNE_GRAPH_ID or NEPTUNE_MEMORY_S3_BUCKET required for content >4KB")
    safe_id = entity_id.replace("/", "_").replace(":", "_")
    key = f"overflow/{safe_id}_{field}.txt"
    with _timed_s3():
        _s3_client().put_object(Bucket=bucket, Key=key, Body=content.encode("utf-8"),
                                ContentType=content_type)
    abstract = _generate_abstract(content, content_type)
    s3_uri = f"s3://{bucket}/{key}"
    _s3v_put(entity_id, content[:S3V_EMBED_LENGTH], {"field": field, "s3_uri": s3_uri, "summary": abstract})
    return abstract, s3_uri


# ── Resource content helpers ────────────────────────────────────────────

_FETCH_TOTAL_TIMEOUT = 120  # seconds — total wall-clock deadline for network fetches
_FETCH_CHUNK_SIZE = 65536  # 64 KB read chunks
_MAX_FETCH_BYTES = 512 * 1024 * 1024  # 512 MB — cap on https:// download into memory
_MAX_CONTENT_BODY_BYTES = 10 * 1024 * 1024  # 10 MB — cap on inline content_body text
#: Most dcterms:references targets one ResourceUpdate call adds.
_MAX_REFERENCES = 50
_EMBED_PREFIX_BYTES = 4096  # bytes to read for vector embedding


def _resource_s3_bucket() -> str:
    """Resolve the S3 bucket for resource content."""
    bucket = os.environ.get("NEPTUNE_MEMORY_S3_BUCKET")
    if not bucket:
        gid = os.environ.get("NEPTUNE_GRAPH_ID")
        if gid:
            bucket = f"neptune-memory-{gid}"
        else:
            raise RuntimeError("NEPTUNE_GRAPH_ID or NEPTUNE_MEMORY_S3_BUCKET required for content upload")
    return bucket


def _resource_s3_key(resource_id: str, filename: str = None,
                     writer: str = None) -> str:
    """Build the S3 key for a resource upload.

    ``writer`` (the caller's interaction id) makes the key unique per
    writer.  ResourceUpdate uploads BEFORE its version-swap CAS, and the
    version id it targets (``R-x/v/N``) is the same for every racing
    writer; without a writer component a CAS loser would overwrite the
    winner's bytes after the winner committed (rev-9 review, must-fix 1).
    """
    safe_id = resource_id.replace("/", "_").replace(":", "_")
    suffix = os.path.basename(filename or "content").replace("..", "_")[:128]
    if writer:
        w = writer.rsplit("/", 1)[-1].replace(":", "_").replace("..", "_")[:64]
        return f"resources/{safe_id}/{w}/{suffix}"
    return f"resources/{safe_id}/{suffix}"


def _upload_resource_from_file(local_path: str, resource_id: str,
                               content_type: str = "application/octet-stream",
                               filename: str = None, writer: str = None) -> str:
    """Upload a local file to S3 via streaming (no memory accumulation). Returns s3:// URI."""
    bucket = _resource_s3_bucket()
    key = _resource_s3_key(resource_id, filename, writer)
    with _timed_s3():
        _s3_client().upload_file(local_path, bucket, key,
                                 ExtraArgs={"ContentType": content_type})
    return f"s3://{bucket}/{key}"


def _upload_resource_from_s3(source_bucket: str, source_key: str, resource_id: str,
                             content_type: str = "application/octet-stream",
                             filename: str = None, writer: str = None) -> str:
    """Server-side S3 copy (zero memory). Returns s3:// URI."""
    bucket = _resource_s3_bucket()
    key = _resource_s3_key(resource_id, filename, writer)
    with _timed_s3():
        _s3_client().copy_object(
            CopySource={"Bucket": source_bucket, "Key": source_key},
            Bucket=bucket, Key=key,
            ContentType=content_type, MetadataDirective="REPLACE")
    return f"s3://{bucket}/{key}"


def _upload_resource_to_s3(content: bytes, resource_id: str,
                           content_type: str = "application/octet-stream",
                           filename: str = None, writer: str = None) -> str:
    """Upload in-memory content to S3. Returns s3:// URI."""
    bucket = _resource_s3_bucket()
    key = _resource_s3_key(resource_id, filename, writer)
    with _timed_s3():
        _s3_client().put_object(Bucket=bucket, Key=key, Body=content,
                                ContentType=content_type)
    return f"s3://{bucket}/{key}"


def _fetch_content(uri: str) -> bytes:
    """Fetch content from a file://, https://, or s3:// URI. Returns raw bytes.

    Security: http:// rejected (use https://). Chunked 64 KB reads.
    HTTPS: 30s socket timeout + 120s total-time deadline.
    """
    if uri.startswith("file://"):
        import urllib.parse
        path = os.path.realpath(urllib.parse.unquote(urllib.parse.urlparse(uri).path))
        if not os.path.isfile(path):
            raise ValueError("Not a regular file")
        chunks = []
        total = 0
        with open(path, "rb") as f:
            while True:
                chunk = f.read(_FETCH_CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_FETCH_BYTES:
                    raise ValueError(f"Content exceeds {_MAX_FETCH_BYTES} byte limit")
                chunks.append(chunk)
        return b"".join(chunks)
    elif uri.startswith("https://"):
        import time, urllib.request, urllib.error
        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                raise ValueError("Redirect not allowed")
        opener = urllib.request.build_opener(_NoRedirect)
        deadline = time.monotonic() + _FETCH_TOTAL_TIMEOUT
        with opener.open(uri, timeout=30) as resp:
            chunks = []
            total = 0
            while True:
                if time.monotonic() > deadline:
                    raise ValueError(f"Fetch exceeded {_FETCH_TOTAL_TIMEOUT}s total-time deadline")
                chunk = resp.read(_FETCH_CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_FETCH_BYTES:
                    raise ValueError(f"Content exceeds {_MAX_FETCH_BYTES} byte limit")
                chunks.append(chunk)
        return b"".join(chunks)
    elif uri.startswith("http://"):
        raise ValueError("http:// not supported — use https://")
    elif uri.startswith("s3://"):
        parts = uri[5:].split("/", 1)
        if len(parts) < 2 or not parts[1]:
            raise ValueError("s3:// URI must include a key path")
        bucket, key = parts[0], parts[1]
        with _timed_s3():
            resp = _s3_client().get_object(Bucket=bucket, Key=key)
            try:
                chunks = []
                total = 0
                while True:
                    chunk = resp["Body"].read(_FETCH_CHUNK_SIZE)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _MAX_FETCH_BYTES:
                        raise ValueError(f"Content exceeds {_MAX_FETCH_BYTES} byte limit")
                    chunks.append(chunk)
            finally:
                resp["Body"].close()
        return b"".join(chunks)
    else:
        raise ValueError(f"Unsupported URI scheme (allowed: file://, https://, s3://): {uri}")


def _read_prefix(uri: str, nbytes: int = _EMBED_PREFIX_BYTES) -> bytes:
    """Read the first nbytes of a URI for embedding. Lightweight."""
    if uri.startswith("file://"):
        import urllib.parse
        path = os.path.realpath(urllib.parse.unquote(urllib.parse.urlparse(uri).path))
        with open(path, "rb") as f:
            return f.read(nbytes)
    elif uri.startswith("s3://"):
        parts = uri[5:].split("/", 1)
        bucket, key = parts[0], parts[1]
        with _timed_s3():
            resp = _s3_client().get_object(Bucket=bucket, Key=key, Range=f"bytes=0-{nbytes - 1}")
            try:
                return resp["Body"].read(nbytes)
            finally:
                resp["Body"].close()
    return b""


_MAX_PDF_BYTES = 10 * 1024 * 1024  # 10 MB cap for PDF extraction
_PDF_EXTRACTION_MODEL = os.environ.get(
    "NEPTUNE_MEMORY_PDF_MODEL", "anthropic.claude-sonnet-4-20250514"
)


def _extract_pdf_text(s3_uri: str, max_chars: int = S3V_EMBED_LENGTH) -> str:
    """Extract text from a PDF in S3 for embedding via Bedrock.

    Uses Claude to extract readable text from PDF bytes. No local PDF
    parsing library — eliminates deserialization attack surface.

    Security: bucket-validated (only reads from our S3 bucket), 10MB cap,
    credential retry on expiry, logged failures.

    Returns empty string on any failure (best-effort extraction).
    """
    import base64
    import logging
    log = logging.getLogger(__name__)

    # Validate bucket belongs to us
    expected_prefix = f"s3://{_resource_s3_bucket()}/"
    if not s3_uri.startswith(expected_prefix):
        return ""

    parts = s3_uri[5:].split("/", 1)
    bucket, key = parts[0], parts[1]
    with _timed_s3():
        s3_resp = _s3_client().get_object(Bucket=bucket, Key=key)
        try:
            pdf_bytes = s3_resp["Body"].read(_MAX_PDF_BYTES)
        finally:
            s3_resp["Body"].close()

    if not pdf_bytes:
        return ""

    kw = dict(
        modelId=_PDF_EXTRACTION_MODEL,
        contentType="application/json",
        accept="application/json",
        body=json.dumps({
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": 4096,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "document",
                     "source": {"type": "base64",
                                "media_type": "application/pdf",
                                "data": base64.b64encode(pdf_bytes).decode()}},
                    {"type": "text",
                     "text": "Extract all readable text from this document. Return only the extracted text, no commentary."}
                ]
            }]
        })
    )

    bedrock = _get_bedrock()
    _t0 = time.time()
    try:
        br_resp = bedrock.invoke_model(**kw)
    except Exception as e:
        if _is_credential_error(e):
            _refresh_credentials_for_retry()
            try:
                br_resp = _get_bedrock().invoke_model(**kw)
            except Exception as e2:
                log.warning("PDF extraction credential retry failed for %s: %s",
                            key, type(e2).__name__)
                return ""
        else:
            log.warning("PDF extraction failed for %s: %s", key, type(e).__name__)
            return ""

    try:
        result = json.loads(br_resp["body"].read())
    finally:
        br_resp["body"].close()

    usage = result.get("usage") if isinstance(result, dict) else None
    if isinstance(usage, dict):
        _record_bedrock_usage("pdf", _PDF_EXTRACTION_MODEL,
                              input_tokens=usage.get("input_tokens", 0),
                              output_tokens=usage.get("output_tokens", 0),
                              elapsed_ms=int((time.time() - _t0) * 1000))

    content = result.get("content") or []
    text = content[0].get("text", "") if content else ""

    if not text or not text.strip():
        return ""
    return text.strip()[:max_chars]


# ── Scope walk utilities (reused by steering.py and server.py) ────────

_MAX_SCOPE_DEPTH = 10


def _resolve_scope_ancestors(scope_id: str) -> set:
    """Return set of scope IDs reachable by walking UP from scope_id.

    Includes scope_id itself (0-hop). Uses skos:narrower in reverse
    (parent→child edge traversed child→parent).
    """
    from neptune_memory.vocab import SKOS_NARROWER
    resolved = _resolve_id(scope_id)
    rows = _vlp_query_read(
        f"MATCH (anc)-[:`{SKOS_NARROWER}`*0..{_MAX_SCOPE_DEPTH}]->(s {{id: $sid}}) "
        f"RETURN DISTINCT anc.id AS sid",
        {"sid": resolved})
    return {r["sid"] for r in rows}
