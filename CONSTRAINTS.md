# NeptuneMemory — Design Constraints

Extracted from project design history, architecture docs, and implementation decisions.
These are invariants that must hold across all changes to the codebase.

## Information Architecture

CN-001: All API responses MUST include a JSON-LD `@context` mapping short property
        names to their full IRIs, with type coercion for typed literals (xsd:dateTime,
        xsd:integer, @id references). Error responses are plain JSON (no @context).

CN-002: All graph modeling MUST ADHERE to the open-world information architecture
        defined in ARCHITECTURE.md. This means:
        (a) Use controlled vocabularies from established standards (W3C, IANA, ISO)
            where applicable.
        (b) Project-specific vocabulary uses the `http://aws.amazon.com/neptune/memory/vocab#`
            namespace (prefix `memory:`).
        (c) The architecture is open-world — new types and predicates can be introduced
            without schema changes. Absence of a statement is not negation.
        (d) No closed-world assumptions about completeness.
		(e) After ARCHITECTURE.md changes, re-run bin/setup to regenerate the deployed steering skill.

CN-003: The `types` parameter in GraphSearch MUST accept short names ("resource"),
        prefixed names ("memory:Resource"), and full IRIs. Prefix expansion uses the
        JSON-LD @context. Unknown prefixes and IRIs pass through unchanged.

CN-004: Entity IRIs use the graph endpoint as `@base`:
        `https://{graph-endpoint}/{type-path}/{prefix}-{hex8}`.
        The @base is derived from NEPTUNE_GRAPH_ID at setup time. Entity IRIs are
        dereferenceable, collision-free across graphs, and safe to merge.

CN-022: Status values MUST be modeled as edges (`memory:status`) to SKOS Concept
        nodes in the vocabulary namespace (`memory:status-open`, etc.) — not as
        string properties. The ConceptScheme (`memory:StatusScheme`) and its
        Concepts are materialized at setup time. APIs accept short names; the
        server resolves to vocabulary IRIs.

CN-023: SKOS hierarchy MUST use `skos:narrower` (parent → child) as the sole
        assertion direction. `skos:broader` is never written; it is inferred by
        traversing `skos:narrower` in reverse.

CN-024: Property names MUST map to standard IRIs via the JSON-LD @context:
        `dcterms:description` for content, `rdfs:label` for names,
        `dcterms:title` for titles, `dcterms:created`/`dcterms:modified` for
        timestamps. Domain-specific properties use the `memory:` namespace.

CN-025: Agents MUST review proposed changes to ARCHITECTURE.md or CONSTRAINTS.md
        using ConsultExpert or equivalent domain expertise before applying them.
        Architectural and constraint changes require critical review against
        linked data best practices, open-world modeling principles, and
        consistency with the existing information architecture.

## Content Safety

CN-005: All content written to the graph MUST be scanned by detect-secrets at write
        time. AWS keys, private keys, and auth credentials are redacted with a warning.

CN-006: Content exceeding 4KB (S3_THRESHOLD) MUST be tiered to S3 with a
        Bedrock-generated abstract (dcterms:abstract) inline in the graph.
        The graph must never silently truncate content.

CN-007: S3 bucket is derived from graph-id as `neptune-memory-{graph-id}`. No
        hardcoded bucket names.

## Schema & Migration

CN-008: Schema versions are tracked via GraphVersion nodes with status from the
        `facet/status` SKOS scheme. The server checks compatibility at startup
        and refuses to operate against unsupported schema versions.

CN-009: Schema migrations are applied at import time (in migration scripts), not in
        the MCP server. The server code uses only the current schema — no legacy
        compatibility code. Migration scripts and validators (bin/migrations/) MUST
        NOT import from neptune_memory/ — they are self-contained with inline constants and
        stdlib-only imports. This ensures older migrations continue to work when
        neptune_memory/ evolves for future schema versions.

CN-010: The NEPTUNE_GRAPH_ID is baked into the agent config by `bin/setup`. It is
        NOT inherited from the shell environment at kiro-cli launch time.

## Provenance

CN-011: Every graph mutation records provenance via an Interaction node linked to a
        Session. Interactions link to the SoftwareAgent via prov:wasAttributedTo
        edge, and track session_id, tool name, and timestamp.

CN-012: Provenance edges use `prov:wasGeneratedBy` (W3C PROV-O standard). No custom
        provenance edge types.

## Deployment & Configuration

CN-013: `bin/setup` MUST be idempotent — safe to run before every launch. It creates
        the agent config, S3 bucket, S3Vectors index, and verifies graph reachability.

## Search & Retrieval

CN-016: GraphSearch limit is optional (default DEFAULT_SEARCH_LIMIT). Responses echo
        the effective limit and total_available count so agents know if results were
        truncated.

CN-018: S3Vectors provides cold-tier search for overflowed content. Neptune Analytics
        vectors provide hot-tier search for in-graph content. They are complementary.

## API Design

CN-019: Resource URIs for git-hosted content SHOULD use resolvable git URLs (e.g.,
        repository web URLs), not file:// paths. File paths are not visible
        to other team members.

## Testing

CN-021: ALL API tools MUST have unit tests. The test plan MUST include use-case-driven
        workloads (scenario tests) in addition to per-tool unit tests.

## Configuration Constants

These values are defined in `neptune_memory/server.py` and referenced throughout:

    S3_THRESHOLD        4096 bytes   Content above this tiers to S3
    S3V_EMBED_LENGTH    8000 chars   Max text sent to Titan V2 for S3Vectors embedding
    DEFAULT_SEARCH_LIMIT 100         Default limit for GraphSearch when not specified

## Vocabulary Governance

CN-026: Status concept IRIs MUST follow the pattern `memory:status-{name}` where
        {name} is lowercase hyphenated (e.g., `memory:status-active`). New
        status values SHOULD be added to the StatusScheme and _STATUS_MAP.

CN-027: Vocabulary IRIs (`http://aws.amazon.com/neptune/memory/vocab#`) are shared
        definitions — they mean the same thing across all graphs. Entity IRIs
        (`https://{graph-endpoint}/...`) are instance data — born in a specific
        graph. These namespaces MUST NOT be conflated.

## Development Process

CN-028: Tests MUST be written before implementation code. Tests should conform to
        the target architecture, not the current implementation. When changing
        behavior, update tests first to assert the new behavior, verify they fail,
        then update the implementation to make them pass.

CN-029: Design and code changes MUST be reviewed by a subagent prompted as a domain
        expert before committing. Use the subagent to critique the design, identify
        gaps, and challenge assumptions. This applies to architecture changes, new
        tool designs, docstring rewrites, and non-trivial code changes.

CN-030: Changes to the information architecture (node types, edge types, properties,
        status vocabularies, ID patterns) MUST be synchronized across: (1) neptune_memory/server.py
        tool docstrings, (2) ARCHITECTURE.md, (3) neptune_memory/MCP_API_GUIDE.md,
        (4) test assertions. A change to any one requires updating all four.

CN-031: Test output MUST NOT be filtered, truncated, or summarized (e.g., no
        `tail -20` or `grep` on test runner output). Test runs are not verbose
        and filtering leads to bad hypotheses about failures. Always show full
        test output.  Use test_all.py, not individual test runs.

CN-032: DO NOT assume that failures are pre-existing. Run the test suite before
        any commit.  New failures are new and need to be diagnosed and fixed.  Own
        that responsibility.

CN-033: Graph endpoint URLs MUST be discovered from the SDK (`get_graph` →
        `endpoint` field), never reconstructed from graph ID and region. The
        endpoint URL pattern is an implementation detail of the service and may
        change. For local containers, `NEPTUNE_ANALYTICS_ENDPOINT_URL` overrides.
        Hardcoded endpoint URLs (including the `{gid}.{region}.neptune-graph.
        amazonaws.com` pattern) are treated as infrastructure secrets and MUST
        NOT appear in code outside the single `_graph_endpoint()` helper.


CN-034: Tests MUST run against a local Neptune Analytics container only. All
        test files MUST import from `test/harness.py` which enforces
        `_is_local_endpoint()` at module load — aborting immediately if the
        configured endpoint is not localhost. Tests MUST NEVER execute against
        remote/production Neptune Analytics graphs.
