# NeptuneMemory — Information Architecture

## Design Approach

NeptuneMemory uses an open information architecture built on W3C, ISO
and other formal and community standards as well as domain specific
extensions. The data are stored in a One Graph (1G) data model by
Neptune Analytics which seemlessly blends the LPG and RDF data models.
Data are queried today using the Neptune Analytics openCypher over RDF
extension.  JSON-LD is used as an interchange syntax.

Multiple vocabularies coexist and you can and should bring your own
ontology and data to model your domain(s) of interest.  New concepts
may be introduced without schema change or server modification.
Further, you can combine data from different graphs freely without
inappropriate collisions since IRIs are generated based on the source
of authority.

Node labels and edge types are full IRIs from established ontologies (RDFS, SKOS,
Dublin Core, PROV-O, Web Annotation, IANA Link Relations, IBIS). Project-specific
vocabulary uses the `http://aws.amazon.com/neptune/memory/vocab#` namespace.

Entity IRIs (instance data) use the Neptune Analytics graph endpoint
as `@base`, making them dereferenceable, collision-free across graphs,
and safe to merge. Each graph instance mints entities in its own URI
space (source of authority) — two graphs can never produce conflicting
identifiers, and merged data retains full provenance by IRI
inspection.

    @base: https://{graph-endpoint}/

    Entity:  https://{graph-endpoint}/issue/I-0000f005
    Vocab:   http://aws.amazon.com/neptune/memory/vocab#Episode

API responses use JSON-LD framing:

    {
      "@context": {
        "@base":       "https://{graph-endpoint}/",
        "id":          "@id",
        "type":        "@type",
        "description": "http://purl.org/dc/terms/description",
        "label":       "http://www.w3.org/2000/01/rdf-schema#label",
        "title":       "http://purl.org/dc/terms/title",
        "created":     {"@id": "http://purl.org/dc/terms/created", "@type": "xsd:dateTime"},
        "modified":    {"@id": "http://purl.org/dc/terms/modified", "@type": "xsd:dateTime"},
        "abstract":    "http://purl.org/dc/terms/abstract",
        "rating":      {"@id": "https://schema.org/ratingValue", "@type": "xsd:integer"},
        "memory":      "http://aws.amazon.com/neptune/memory/vocab#",
        "ibis":        "https://vocab.methodandstructure.com/ibis#",
        "skos":        "http://www.w3.org/2004/02/skos/core#",
        "prov":        "http://www.w3.org/ns/prov#",
        "oa":          "http://www.w3.org/ns/oa#",
        "xsd":         "http://www.w3.org/2001/XMLSchema#"
      },
      "@type": "ibis:Issue",
      "id": "issue/I-0000f005",
      "description": "How should auth tokens be managed?",
      "created": "2026-03-27T21:00:00Z"
    }

The JSON-LD `@context` maps each property name to a full IRI, making
the data interoperable without requiring full IRIs as property graph
keys.

## Namespace Prefixes

These prefixes define the core of the information architecture, not its limits.
Additional standard vocabularies may be used as needed.

    Prefix     Namespace IRI                                          Standard
    ──────     ─────────────                                          ────────
    rdf:       http://www.w3.org/1999/02/22-rdf-syntax-ns#            W3C RDF
    rdfs:      http://www.w3.org/2000/01/rdf-schema#                  W3C RDFS
    xsd:       http://www.w3.org/2001/XMLSchema#                      W3C XML Schema
    ibis:      https://vocab.methodandstructure.com/ibis#              IBIS
    skos:      http://www.w3.org/2004/02/skos/core#                   SKOS
    dcterms:   http://purl.org/dc/terms/                              Dublin Core
    prov:      http://www.w3.org/ns/prov#                             PROV-O
    oa:        http://www.w3.org/ns/oa#                               Web Annotation
    iana:      http://www.iana.org/assignments/relation/              IANA Link Relations
    schema:    https://schema.org/                                    Schema.org
    org:       http://www.w3.org/ns/org#                               W3C Organization Ontology
    as:        https://www.w3.org/ns/activitystreams#                  W3C Activity Streams 2.0
    memory:    http://aws.amazon.com/neptune/memory/vocab#            NeptuneMemory

Entity base IRI: `https://{graph-endpoint}/` — derived from NEPTUNE_GRAPH_ID at setup.
Vocabulary IRI:  `http://aws.amazon.com/neptune/memory/vocab#` — shared across all graphs.

## Node Types

### Long-Term Memory

    Node Type         Label                   ID Pattern                  Purpose
    ─────────         ─────                   ──────────                  ───────
    Episode           memory:Episode          episode/E-{hex8}            One human+agent exchange
    Procedure         memory:Procedure        procedure/PR-{hex8}         Stable concept — code, runbook, SOP
    ProcedureVersion  memory:ProcedureVersion procedure/PR-{hex8}/v/{n}   Versioned body content
    Resource          memory:Resource         resource/R-{hex8}           Registered file, doc, or URL
    ResourceVersion   memory:ResourceVersion  resource/R-{hex8}/v/{n}     Versioned resource content
    Constraint        memory:Constraint       constraint/CN-{hex8}        Invariant the solution must satisfy
    ConstraintVersion memory:ConstraintVersion constraint/CN-{hex8}/v/{n} Versioned constraint content
    Decision          memory:Decision         decision/D-{hex8}           Recorded decision with IBIS rationale chain
    DecisionVersion   memory:DecisionVersion  decision/D-{hex8}/v/{n}     Versioned decision content
    ToolAction        memory:ToolAction       resource/R-{hex8}           Tool call I/O record (rdfs:subClassOf Resource)
    Annotation        oa:Annotation           annotation/AN-{hex8}        Rating/comment on any entity, or steering
                                                                          feedback signal (via SKOS tags, no rating)
    MeaCulpa          memory:MeaCulpa         annotation/AN-{hex8}        Agent's report of a fault in its own behaviour
                                                                          (one label; graph only, not versioned,
                                                                          written only by the filer)

`memory:MeaCulpa rdfs:subClassOf oa:Annotation` is bootstrapped at setup.
Its literal properties: `oa:bodyValue` (what went wrong, redacted),
`memory:citedEpisodes` (JSON `[{id, summary, stored}]`: each cited episode's
id, the caller's redacted summary, `local` or `graph`), `memory:priorEpisode`
(the caller session's latest local episode id at filing time) and
`memory:filedOnHost` (the RCA runs only on that host). Local episode text is
never copied into the graph.

### Scopes (Projects & Work Structure)

All scope types are subclasses of `memory:Scope` (abstract root) via
`rdfs:subClassOf`. The hierarchy is bootstrapped at setup time.
Containment between scope instances uses `skos:narrower` (parent → child)
via `ScopeAddChild`.

Scope types follow standard agile project management terminology:

    Scope Type   Label                ID Pattern       Agile Equivalent
    ──────────   ─────                ──────────       ────────────────
    Scope        memory:Scope         (abstract root)  —
    Project      memory:Project       scope/S-{hex8}   Project
    Initiative   memory:Initiative    scope/S-{hex8}   Initiative (roadmap-level theme)
    Epic         memory:Epic          scope/S-{hex8}   Epic (large body of work)
    Feature      memory:Feature       scope/S-{hex8}   Feature (sub-epic scope)
    Sprint       memory:Sprint        scope/S-{hex8}   Sprint (time-boxed iteration)
    Milestone    memory:Milestone     scope/S-{hex8}   Release / fix version
    Component    memory:Component     scope/S-{hex8}   Component (cross-cutting module)
    Workspace    memory:Workspace     scope/S-{hex8}   — (multi-project container)
    Focus        memory:Focus         scope/S-{hex8}   — (personal working set)

Scope id width: 8 hex for randomly minted ids (plain `ScopeCreate`);
**12 hex** for deterministically derived ids — `ScopeCreate(ensure=True)`
and `ProcedureRun(run_key)` run scopes — which MERGE on the id and need
the wider space (48 bits) to keep the collision birthday bound out of
deployment range.

Typical containment (via `skos:narrower`, not type nesting):

    Workspace → Project → Initiative → Epic → Feature
                Project → Component
                Project → Sprint (time-box, cross-cuts the hierarchy)
                Project → Milestone

Focus scopes are orthogonal — a person's focus for a project is linked
via `ScopeAddChild(project, focus)` and tracks their current working set.

### Work Tracking & Provenance

    Node Type    Label                ID Pattern              Purpose
    ─────────    ─────                ──────────              ───────
    Task         memory:Task          task/T-{hex8}           Work item linked to issues;
                                                              deterministically derived ids (backfill v2 planner) are T-{hex12}
    Bug          memory:Bug           task/T-{hex8}           Bug (rdfs:subClassOf Task); same id forms as Task
    Session      memory:Session       session/s-{hex12}       Agent conversation context (spans turns + resumes, scoped to cwd);
                                                              readers also accept legacy 8-hex ids (pre-2.36.1)
    Interaction  memory:Interaction   interaction/int-{hex8}  One MCP tool call (provenance record with seq number)

### Source Registry (sync)

One node per ingestible stream — a sync's manifest and work queue.
Attached to its project scope via dcterms:isPartOf; a registry read walks
down from the project scope only. Declared `rdfs:subClassOf memory:Resource` (the
documented extension pattern, like ToolAction ⊂ Resource) — but the
subclass edge is vocabulary, not query behavior: GraphSearch's type
filter matches exact labels with no subclass closure, so
`types=["Resource"]` never returns these nodes. Query them by their own
`memory:SourceRegistration` label — the single label the canonical
CreateEntity registration gives them — or by a label-scoped GraphQuery
match. The registry properties below are allowlisted on the subtype
only, not on plain Resource, so a cataloged doc can never silently
carry a watermark.

    Node Type           Label                       ID Pattern         Purpose
    ─────────           ─────                       ──────────         ───────
    SourceRegistration  memory:SourceRegistration   (agent-minted)     What to fetch, whether enabled, where the last run stopped

Property spellings (the exact keys a run's own graph writes must use — a
misspelled property here is a silently wrong write no gate reports):

    Short key        Full IRI                     Semantics
    ─────────        ────────                     ─────────
    source_key       memory:source_key            '<adapter>:<root_id>' — the dedupe identity
    adapter          memory:adapter               Source family name (open set; lowercase slug)
    root_id          memory:root_id               The identity the fetcher dereferences
    enabled          memory:enabled               Boolean; a string here is malformed
    watermark        memory:watermark             Cursor of the last complete pass; absent = "bootstrap me"
    watermark_kind   memory:watermark_kind        What the cursor value means for this source
    checked_at       memory:checked_at            Last probe time — moves even when a source is quiet
    fetch            memory:fetch                 "builtin" = the run agent fetches with its own tools
    fetch_command    memory:fetch_command         One interview-vetted line, stored and executed verbatim
    fetch_command_sha256 memory:fetch_command_sha256  sha256 of the command at registration — the read verifies it; a mismatch is malformed (tamper), never fetched

A node missing source_key, adapter, root_id or enabled is MALFORMED —
reported by the registry read, never fetched, never assumed enabled.
As a Resource subtype, the node also carries Resource's own
dcterms:source (the stream's canonical URI) and memory:formerSource
(tombstoning a disabled or re-homed source).

### Actors (PROV-O / W3C Organization Ontology)

    Node Type       Label                  ID Pattern             Purpose
    ─────────       ─────                  ──────────             ───────
    Person          prov:Person            actor/U-{hex8}         Human participant
    SoftwareAgent   prov:SoftwareAgent     actor/AG-{hex8}        AI agent or automated tool
    Organization    org:Organization       actor/ORG-{hex8}       Team, group, or company
    Room            memory:Room            actor/ORG-{hex8}       Shared feed for a group of agents
                                                                   (rdfs:subClassOf org:Organization;
                                                                   carries both labels — see Guidelines)

### Classification (SKOS)

    Node Type      Label                ID Pattern                    Purpose
    ─────────      ─────                ──────────                    ───────
    ConceptScheme  skos:ConceptScheme   memory:facet-{name}               Facet (domain, task-type, lifecycle, status)
    Concept        skos:Concept         concept/CT-{hex8}                 Tag within a facet

### IBIS Deliberation

    Node Type    Label               ID Pattern              Purpose
    ─────────    ─────               ──────────              ───────
    Issue        ibis:Issue          issue/I-{hex8}          Question needing a decision
    Position     ibis:Position       position/P-{hex8}       Proposed answer to an issue
    Argument     ibis:Argument       argument/A-{hex8}       Toulmin argument
    Evidence     memory:Evidence     evidence/EV-{hex8}      Data, code, or observation
    Constraint   memory:Constraint   constraint/CN-{hex8}    Invariant the solution must satisfy

### Open-World Types

Evidence and Resource support open-world typing via the `types`
parameter on `IBISAddEvidence`, `ResourceCreate`, and `CreateEntity`.
Types are additional vertex labels — a node with
`@type: ["memory:Evidence", "memory:Observation"]` has both labels.
Types are resolved via `@context` (prefix:name or full IRIs). The
`rdfs:subClassOf` hierarchy is the caller's responsibility — create
edges via `CreateEntity` or `GraphQuery`. Any IRI-resolvable type is
accepted.

## Edge Types

    Edge                       From → To                          Purpose
    ────                       ─────────                          ───────
    ibis:responds-to           Position → Issue                   Position addresses issue
    ibis:supports              Argument → Position/Argument       Argument supports position or argument
    ibis:opposes               Argument → Position/Argument       Argument opposes position or argument
    ibis:specializes           Issue (child) → Issue (parent)     Sub-issue specializes parent
    memory:grounds             Evidence → Argument                Evidence grounds argument
    memory:backs               Evidence → Argument                Evidence backs warrant
    prov:wasGeneratedBy        (any) → Interaction                Provenance
    dcterms:isPartOf           (any) → Scope/Session              Membership (scoping, session)
    dcterms:isPartOf           Session → Task/Bug                 Run session ↔ task, many-to-many: one Session per
                                                                  worker process (retries add more), and a named
                                                                  agent's one Session joins every task it runs
    dcterms:isPartOf           Task/Bug → Task/Bug                Subtask (parent_task decomposition)
    dcterms:isPartOf           ToolAction → Episode               Tool call record belongs to episode
    dcterms:subject            (any) → Concept/Issue              Classification / aboutness
    oa:hasTarget               Annotation → (any)                 Annotation target
    oa:hasTarget               MeaCulpa → Episode/Session         Cited graph-stored episodes; the caller's Session when none
                                                                  (a local-only episode is never a target: its id is in
                                                                  memory:citedEpisodes)
    prov:wasAttributedTo       MeaCulpa → SoftwareAgent           The filing agent: the run directory's neptune-memory-state/agent-iri
                                                                  (as RoomPost); absent when the identity is unknown or not a
                                                                  prov:SoftwareAgent. The filer's Session is reached by the PROV path
                                                                  prov:wasGeneratedBy → Interaction → dcterms:isPartOf → Session;
                                                                  dcterms:isPartOf on a filing is its scope only
    memory:reportedSeverity    MeaCulpa → Concept                 Filer's rating (memory:facet-meaculpa-severity)
    memory:assessedSeverity    Issue → Concept                    RCA's rubric rating (same scheme), on the RCA Issue
    iana:latest-version        Procedure/Resource/Constraint/Decision → *Version  Current version pointer
    iana:predecessor-version   *Version → *Version                                 Version chain
    iana:version-history       *Version → Procedure/Resource/Constraint/Decision   Back-link to concept
    memory:precededBy          Decision → Decision               Precedent chain
    memory:precededBy          Episode → Episode                 Per-session temporal chain
    memory:precededBy          ToolAction → ToolAction            Per-episode call chain
    ── Reusable temporal ordering predicate — may be applied to new node types for future chain patterns.
    memory:chainHead           Session/Room → Episode, Episode → ToolAction   Head of temporal chain (O(1) access to latest)
    memory:rationaleIn         Decision → Issue                   Deep rationale in IBIS
    memory:overrides           Decision → Constraint              Exception/override
    dcterms:requires           Task/Bug → Task/Bug/Resource/Constraint    Dependency (ordering or information)
    dcterms:references         Resource/Task/Bug → (any)          Subject cites or points to the object (DCMI). Backfill v2
                                                                  writes unit → unit (PR → merge commit, commit → PR,
                                                                  PR → issue it closes; ResourceUpdate references); v1
                                                                  does not tell "closes" from "names"
    memory:implements          Task/Bug → Issue                   Work motivated by decision
    memory:status              (any) → Concept                    Lifecycle state (SKOS)
    skos:inScheme              Concept → ConceptScheme            Tag belongs to facet
    skos:narrower              Scope/Concept → Scope/Concept      Hierarchy (parent → child)
    prov:wasDerivedFrom        *Version → Episode                               Source episode
    prov:wasDerivedFrom        Constraint → Decision              Source decision (provenance)
    prov:wasInfluencedBy       Procedure/Resource/Constraint/Decision → Interaction   Metadata-update provenance stamp (read-back key)
    prov:wasInfluencedBy       Task/Bug → Interaction             Out-of-band done stamp (TaskUpdate backlog/blocked → done; read-back key)
    prov:wasAttributedTo       Session/Interaction/Episode/Decision → Person/Agent/Org  Provenance (edge, not property); see Guidelines
                                                                                  for Episode authorship distinction
    prov:used                  Episode → Resource/Constraint/Issue/Decision  What the hooks injected that turn
                                                                  (steering rule, constraint, MCA reflection)
    prov:actedOnBehalfOf       Person/Agent/Org → Person/Org          Delegation
    org:hasMember              Organization → Person/Agent/Org     Membership
    org:subOrganizationOf      Organization → Organization        Org hierarchy
    as:audience                Episode → Room                     Post addressed to room (room feed)
    memory:contextScope        Scope (run) → Scope (governance)   Context inheritance for __execution scopes
    memory:assigned_to         Task/Bug → Person/SoftwareAgent    Task assignment
    memory:dispatchedBy        Task/Bug → Session                 Dispatch provenance — who submitted for execution
    rdfs:subClassOf            Subtype → Parent type              Type hierarchy (bootstrapped)

### Edge Properties

Most edges in the IA carry no properties — they are pure structural links.
The following edges carry properties for audit or temporal annotation:

    Edge                    Property             Semantics
    ────                    ────────             ─────────
    memory:dispatchedBy     dcterms:created      When the submission occurred (UTC datetime).
                                                  Each Submit() of a backlog task CREATEs a new edge
                                                  (a new dispatch generation); re-submits of an
                                                  active task return before the write.
                                                  Multiple edges on one task form the dispatch
                                                  audit trail, ordered by this timestamp.

Edge properties are queried with relationship variable binding:
`MATCH (t)-[e:\`memory:dispatchedBy\`]->(s) RETURN e.\`dcterms:created\``.
Node properties on the target (Session) are distinct from edge properties —
do not confuse `s.dcterms:created` (when the session was created) with
`e.dcterms:created` (when this specific submission occurred).

## Node and Edge Properties

### Standard vocabulary properties

    Short key      Full IRI                  Semantics                    Used by
    ─────────      ────────                  ─────────                    ───────
    description    dcterms:description       Free-text content            Issue (question text),
                                                                          Position (proposed answer),
                                                                          Episode (human input),
                                                                          Evidence (summary),
                                                                          Constraint (invariant text),
                                                                          Resource (summary),
                                                                          Task (longer explanation)
    label          rdfs:label                Human-readable name          Scope, Concept, ConceptScheme
    title          dcterms:title             Title of a work              Procedure, ProcedureVersion,
                                                                          Resource, Task
    abstract       dcterms:abstract          Short summary for search     Episode
    created        dcterms:created           Creation timestamp (UTC)     All entities
    modified       dcterms:modified          Last modification (UTC)      All entities
    source         dcterms:source            URI of external resource     Resource, Episode (S3),
                                                                          ProcedureVersion (S3)
    format         dcterms:format            IANA media type              ProcedureVersion, Resource
    creator        dcterms:creator           Author                       ProcedureVersion, Resource, ToolAction
    name           schema:name               Display name                 Person, SoftwareAgent, Organization
    login          memory:login              Login / handle               Person
    rating         schema:ratingValue        Numeric rating (1-5)         Annotation
    bestRating     schema:bestRating         Rating scale ceiling (5)     Annotation
    comment        oa:bodyValue              Free-text comment            Annotation
    prefLabel      skos:prefLabel            Canonical tag name           Concept
    altLabel       skos:altLabel             Synonym / alternative name   Concept

### Domain-specific properties (memory: namespace)

    Short key            Full IRI                        Semantics                          Used by
    ─────────            ────────                        ─────────                          ───────
    claim                memory:claim                    Toulmin assertion                  Argument
    warrant              memory:warrant                  Why evidence supports claim        Argument
    qualifier            memory:qualifier                Confidence level                   Argument
    rebuttal             memory:rebuttal                 Conditions where arg fails         Argument
    question             memory:question                 Decision question                  Decision, DecisionVersion
    answer               memory:answer                   Decision answer                    Decision, DecisionVersion
    outcome              memory:outcome                  What actually happened              Decision, Task
    context              memory:context                  Situational qualifier              Decision, Annotation
    approved_by          memory:approvedBy               Who authorized this                Decision
    priority             memory:priority                 Task priority                      Task
    model                memory:model                    kiro-cli model ID for the worker   Task, Bug (optional; set by TaskCreate,
                                                         (kiro backends: --model;           no short JSON-LD key; strands ignores)
                                                          omit=default)
    executable           memory:executable               Can run directly?                  ProcedureVersion
    verifiable           memory:verifiable               Can be mechanically checked?       Constraint, ConstraintVersion
    verification_method  memory:verification_method      How to verify                      Constraint, ConstraintVersion
    body                 memory:body                     Procedure content                  ProcedureVersion
    project_key          memory:project_key              Project slug pinning a sync        Procedure (project pin — with the
                                                         procedure to its project           dcterms:isPartOf scope edge, IS the pin)
    seq                  memory:seq                      Sequence number                    ProcedureVersion, ResourceVersion,
                                                                                            ConstraintVersion, DecisionVersion,
                                                                                            Interaction, ToolAction
    writerNonce          memory:writerNonce              Creating writer's interaction id   First version node (v/1) of
                                                         (first-version MERGE-race guard)   Procedure/Resource/Constraint/
                                                                                            DecisionVersion (engine-internal)
    uri                  memory:uri                      External URI                       Resource, Evidence
    relevance            memory:relevance                high | medium | low                Evidence
    agentResponse        memory:agentResponse            Agent's response text              Episode
    agentResponseUri     memory:agentResponseUri         S3 URI for tiered agent response   Episode
    tools_used           memory:tools_used               Tools invoked                      Episode
    files_modified       memory:files_modified           Files changed                      Episode
    session_id           memory:session_id               Session reference                  Episode, Interaction
    cwd_slug             memory:cwd_slug                 File-family slug of a local        Episode (local JSONL only; the
                                                         episode file (pre-2.42.2 room      episode index reads it; room
                                                         posts: ORG-{hex8}, migration       posts carry it only in pre-2.42.2
                                                         input only)                        files, migration input only)
    executed             memory:executed                 Was procedure executed?             (removed from API — use comment)
    succeeded            memory:succeeded                Did execution succeed?              (removed from API — use comment)
    validFrom            memory:validFrom                Version start date                 Procedure/Resource/Constraint/
                                                                                            DecisionVersion
    validUntil           memory:validUntil               Version end date                   Procedure/Resource/Constraint/
                                                                                            DecisionVersion
    template_digest      memory:template_digest          sha256 of the committed template   ProcedureVersion (drift signal — set
                                                         this version was rendered from     by the pin flow's GraphQuery SET)
    template_version     memory:template_version         Template version rendered from     ProcedureVersion (drift signal — set
                                                         (the template header's number)     by the pin flow's GraphQuery SET)
    designId             memory:designId                 Canonical document identity for    Resource (dedupe key when one
                                                         alias-URL dedup                    document has many URLs)
    claimed_at           memory:claimed_at               When task was claimed (UTC)        Task/Bug (async worker)
    completed_at         memory:completed_at             When task completed (UTC)          Task/Bug (done/failed/blocked)
    submitted_at         memory:submitted_at             When task was first submitted      Task/Bug (Submit enqueue)
    dispatch_gen         memory:dispatch_gen             Submit generation (int, +1 per     Task/Bug (Submit CAS on backlog;
                                                         Submit); names pending/<iri>.g<n>  Claim(gen) requires equality)
    claimed_gen          memory:claimed_gen              Generation the last Claim consumed Task/Bug (Claim CAS: absent or
                                                         (int; absent = never claimed)      < gen, then SET = gen)
    scope_id             memory:scope_id                 Episode-only: scope for local      Episode (local JSONL only —
                                                         JSONL (no edges in local storage)  graph episodes use isPartOf edge)
    scaffold_issue       memory:scaffold_issue           Auto-created Issue IRI (response)  Decision (DecisionRecord response-only)
    scaffold_position    memory:scaffold_position        Auto-created Position IRI (resp)   Decision (DecisionRecord response-only)
    scaffold_argument    memory:scaffold_argument        Auto-created Argument IRI (resp)   Decision (DecisionRecord response-only)
    scaffold_evidence    memory:scaffold_evidence        Auto-created Evidence IRI (resp)   Decision (DecisionRecord response-only)
    injectionCount       memory:injectionCount           Times surfaced to agent             Constraint (CX Relevance)
    lastInjectedAt       memory:lastInjectedAt           Most recent injection (UTC)         Constraint (CX Relevance)
    enforcementCount     memory:enforcementCount         Times violation enforced             Constraint (future)
    lastEnforcedAt       memory:lastEnforcedAt           Most recent enforcement (UTC)       Constraint (future)
    executionCount       memory:executionCount           Times executed via ProcedureRun     Procedure (CX Relevance)
    fetchCount           memory:fetchCount               Times content fetched               Resource (CX Relevance)

## Guidelines

- **dcterms:description for content, rdfs:label for names.** An Issue's text is a
  question — that's content (description), not a name (label). A Scope's name IS
  its human-readable identifier (label). This distinction matters for interoperability:
  SPARQL queries using rdfs:label expect to find names, not paragraphs.

- **Status as SKOS controlled vocabulary.** Status values are `skos:Concept` nodes
  in the vocabulary namespace (`memory:status-open`, `memory:status-resolved`, etc.),
  governed by a `skos:ConceptScheme` (`memory:StatusScheme`). Status is modeled as
  an edge (`memory:status`) from entity to Concept node, not as a property.

  Status concepts are vocabulary, not instance data — "open" means the same thing
  across every NeptuneMemory graph. Their IRIs use the vocabulary namespace
  (`http://aws.amazon.com/neptune/memory/vocab#status-open`), not the graph-local
  `@base`. This makes them merge-safe: two graphs share the same status definitions.

  The ConceptScheme and its Concepts are materialized as nodes in the graph at
  setup time. APIs accept short names ("open"); the server resolves to the
  vocabulary IRI and creates the edge.

  **Absent status means active (Constraint, Procedure, Resource).** For these
  types a node with NO `memory:status` edge is semantically `active`. Legacy
  data relies on this (pre-2.34 constraints were created without a status edge,
  as are nodes made via raw `CreateEntity`). Every reader and filter MUST treat
  absent as active — e.g. a "non-operative" filter excludes `deprecated`, never
  "has no status". Writers make it explicit lazily: `ConstraintAdd` writes
  `active`, and first-version creation promotes absent → `active`;
  metadata-only updates leave an absent status absent. Constraint gains its
  status domain `{active, deprecated}` in 2.34; `superseded` is not a
  Constraint state (replacement is modeled by versioning).

      ConceptScheme: memory:StatusScheme
        └── memory:status-open          (Issue)
        └── memory:status-resolved      (Issue)
        └── memory:status-superseded    (Issue, Decision, Task)
        └── memory:status-exploring     (Position)
        └── memory:status-adopted       (Position)
        └── memory:status-rejected      (Position)
        └── memory:status-active        (Constraint, Decision, Procedure, Resource, Task)
        └── memory:status-upheld        (Decision)
        └── memory:status-revised       (Decision)
        └── memory:status-deprecated    (Constraint, Procedure, Resource)
        └── memory:status-backlog       (Task)
        └── memory:status-blocked       (Task)
        └── memory:status-done          (Task)
        └── memory:status-ready         (Task — deprecated, legacy drain only)
        └── memory:status-failed        (Task)

  **Steering feedback concepts** (lifecycle facet, bootstrapped at setup):

      ConceptScheme: memory:facet-lifecycle
        └── steering-feedback           (parent)
              └── steering-aha          (changed trajectory)
              └── steering-known        (relevant, already aware)
              └── steering-noise        (irrelevant)
              └── steering-wrong        (actively misleading)

  **Domain concepts** (domain facet, bootstrapped at setup):

      ConceptScheme: memory:facet-domain
        └── cross-scope-dependency      (cross-scope IBIS tag)

  **MeaCulpa schemes** (bootstrapped at setup; open-world; concept IRIs
  `memory:meaculpa-{facet}-{slug}`, severity `memory:meaculpa-severity-s1`..`s5`):

      memory:facet-meaculpa-severity      S1 Critical, S2 High, S3 Medium, S4 Low,
                                          S5 Informational (S1 most severe; order
                                          documented, not stored)
      memory:facet-meaculpa-failure-mode  execution slip, lapse, wrong model or frame,
                                          violation, metacognitive failure, fabrication,
                                          sycophancy, shortcutting, loop
      memory:facet-meaculpa-conditions    context loss, steering gap, conflicting or
                                          ambiguous instructions, misleading tool output,
                                          coordination, environment fault
      memory:facet-meaculpa-outcome       drift, scope creep, wrong artifact, unverified
                                          claim shipped, repeat of a corrected mistake

- **The `/__MCA` system scope.** One flat root workspace scope named `__MCA`
  with the deterministic 12-hex id `ScopeCreate(ensure=True)` derives;
  `bin/setup` creates it and `MeaCulpa` ensures it. Names starting with `__`
  are reserved for system scopes; `ScopeList` marks them (`system: true`).
  MeaCulpa RCA tasks run in `/__MCA` and write only there: an Issue with
  `prov:wasDerivedFrom` → the filing, `memory:assessedSeverity`, facet tags.
  A project's filings are found through their scope (`dcterms:isPartOf`);
  their RCAs through `prov:wasDerivedFrom`. The RCA writes no steering-tagged
  Resources, so its output never reaches injected context.

- **SKOS hierarchy: narrower only.** `skos:broader` and `skos:narrower` are inverse
  properties — asserting one implies the other. We write only `skos:narrower`
  (parent → child) as the canonical direction. `skos:broader` is never written;
  it can be inferred at query time by traversing `narrower` in reverse. This avoids
  redundant edges and the consistency hazard of maintaining both directions.

- **Toulmin properties cohesion.** Argumentation properties (claim, warrant, qualifier,
  rebuttal) are all in the `memory:` namespace. Using `dcterms:description` for claim but
  `memory:warrant` for warrant would break the structural parallel. They form a
  coherent Toulmin set and stay together.

- **Resource as cataloging label.** In RDF, every IRI is an `rdfs:Resource`. The
  `memory:Resource` label does not assert "this is a resource" — it asserts "an agent
  has explicitly registered this external IRI for discovery." The `ResourceCreate` API
  attaches metadata (title, summary, tags, resource_type) to an arbitrary URI. The
  label exists so GraphSearch can filter by type ("show me all registered resources").
  Without it, discovery would require querying by property existence, which is fragile.

- **Focus is a scope.** Workload management is scope membership and
  uses Focus scopes (`memory:Focus`). An agent or person
  creates a Focus scope, adds work items via `ScopeAddMember`, and
  queries items by scope. Completing a task and removing it from focus
  is `ScopeRemoveMember(scope, entity)`. Focus scopes
  participate in the normal scope hierarchy — a person's focus for a
  project is a Focus scope linked via `ScopeAddChild(project, focus)`.
  `FocusGet` returns a Concise Bounded Description (CBD) per member:
  all properties (compacted), type labels, status, tags, and an edge
  summary — so agents get actionable data without follow-up queries.

- **Versioned entity lifecycle (VersionedEntity.tla).** Procedures,
  Resources, Constraints and Decisions share a common versioned
  lifecycle formalized in `features/tlaplus/VersionedEntity.tla` and
  implemented by the shared versioned_entity engine. The concept node
  (PR-, R-, CN-, D-{hex8}) is the stable identity — it holds the title,
  tags, and embedding. Each body update creates an immutable version
  node ({concept}/v/{n}) linked via iana:version-history. The concept's
  iana:latest-version edge always points to the current version;
  previous versions form a chain via iana:predecessor-version. Versions
  carry validFrom/validUntil timestamps. The concept's own status
  (none | active | deprecated) controls whether it should be used at all,
  independent of which version is current.

  **Signature & status.** Versioned-ness IS the
  `iana:latest-version` edge; status is a *separate* lifecycle facet, always
  modeled as a `memory:status` EDGE (a bare `status` *property*, e.g. from a
  generic `CreateEntity` POST, is not a status and is ignored). On first-version
  creation, a node with an ABSENT status edge is silently promoted to `active`;
  an explicit non-active status (`deprecated`, or Decision `upheld`/`revised`/
  `superseded`) is rejected with an actionable error. Normal swaps (v>0) do
  the same: an absent edge is promoted to `active`. Status-edge erasure is a disclosed, unenforced boundary
  (treated as absent → active; demotions must re-point, never remove, the edge).

  **Embedding is post-swap and non-fatal.** All four versioned `*Update` tools
  re-embed the concept after the version commits, outside the engine batch
  (the engine's optional in-batch embedding phase has no caller); a failure
  leaves the new version in place and returns `warning: "embedding_failed"`
  (the entity is absent from vector search until re-embedded). Credential
  errors are refreshed and retried once by the graph layer; if that still
  fails the warning is `"embedding_failed: credentials"` plus a
  `credential_hint`.

  **Two creation modes:**

  - *Eager* (Procedure): version v/1 created at `ProcedureCreate` time.
    The concept node is always versioned (`version ≥ 1`). INV-5
    guarantees this.
  - *Lazy* (Resource, Constraint, Decision): concept node created
    unversioned (`version = 0`). Promoted on first content update — v/1 for
    Resource; for Constraint/Decision the original content is kept as v/1 and
    the update becomes v/2.
    INV-4 guarantees promotion is permanent — once versioned, stays
    versioned.

  **Verified invariants** (model-checked, 2 entities × 2 writers × 4 max
  versions, eager + lazy + mixed modes):

      INV-1  VersionNeverDecreases — version is monotonically increasing
      INV-2  SingleLatestVersion — at most one iana:latest-version edge
             (structural guarantee — CypherBatch atomicity, not TLC-checked)
      INV-3  DeprecatedStable — no new versions on deprecated entities
      INV-4  PromotionPermanent — once versioned (v ≥ 1), stays versioned
      INV-5  EagerAlwaysVersioned — eager entities always have version ≥ 1
      INV-6  NoSilentReactivationOfDeprecated — a version-creating write
             never moves deprecated→active (only none→active promotion);
             the sole legitimate deprecated→active is admin Reactivate,
             which changes no version
      LIV-1  WriterProgress — writers eventually return to idle
      LIV-2  EventualWriteOrAbort — compute phase terminates
      LIV-3  EventualMetaWriteOrAbort — metadata phase terminates
      ATM-1  NoOrphanInteraction — no call leaves an Interaction node that no
             committed write references
      ATM-2  InteractionIffCommitted — a writer's current Interaction exists
             iff its write committed (the engine creates it inside the write
             transaction, after the CAS phase; Atomic Interaction)

  Checked across both `VersionedEntity.tla` (clean single-tx) and
  `VersionedEntitySplit.tla` (shipped two-tx NIR workaround) — 15
  `VersionedEntity*.cfg` configs in total (the two `_snapshot` configs check
  the Constraint/Decision v0-snapshot first write). INV-6 is checked in the eight safety
  configs (`VersionedEntity{,_lazy,_mixed,_snapshot}.cfg`,
  `VersionedEntitySplit{,_lazy,_mixed,_snapshot}.cfg`); the `_liveness`/`_meta*` configs
  check liveness/metadata properties; ATM-1/ATM-2 are checked in every
  config that has invariants except the `_buggy` ones. THREE configs are
  EXPECTED to fail, each demonstrating an old defect:
  `VersionedEntitySplit_buggy.cfg` (`CommittedSwapEventuallyOk` violated —
  swap path read-back), `VersionedEntitySplit_meta_buggy.cfg`
  (`NoLostCommitOnConflict` violated — metadata path), and
  `VersionedEntitySplit_orphan_buggy.cfg` (`NoOrphanInteraction` violated —
  Interaction created before the write batch, `InteractionMint = "pre"`).

- **IRI-valued fields require `@type: @id` in the context.** JSON-LD
  has no heuristic IRI detection for string values. A string that
  happens to look like an IRI is treated as a plain literal unless the
  property's context mapping declares `@type: @id`. This applies to
  every field in every API response that holds an IRI value — entity
  references, type URIs, edge types, vocabulary IRIs. Without the
  declaration, JSON-LD processors cannot compact, expand, or
  round-trip the value as a linked data identifier.

- **Subtypes as labels, not properties.** Type discriminators are modeled
  as additional vertex labels, not string properties. A node's type is
  the union of its labels. Typed tools accept a `types` parameter — a
  list of @context-resolvable IRIs that become additional labels. The
  primary type is always set by the tool. The `rdfs:subClassOf` hierarchy
  is the caller's responsibility — create edges via CreateEntity or
  GraphQuery. Scope kind is similarly encoded in the label
  (`memory:Workspace`, `memory:Project`, etc.) — not stored as a property.
  This eliminates redundant information and ensures the label is the
  single source of truth for type identity.
  

- **scope_id: Episode-only, local JSONL.** `memory:scope_id` is a property
  on Episode nodes written to local JSONL files, where there are no edges.
  It is NOT written on Task or Constraint nodes — those use the
  `dcterms:isPartOf → Scope` edge exclusively. Pre-upgrade
  Task nodes may carry a vestigial `memory:scope_id` property; worker-loop
  reads the edge as the primary path and falls back to the property for
  backward compatibility. A future data migration will clean the vestige.
  Not to be confused with an agent's runtime scope, the file
  `{run_dir}/neptune-memory-state/scope-id` that the hooks read every turn
  (`neptune_memory/run_scope.py`); local episodes record that scope here in
  the normalised `scope/S-...` form.

- **Constraint scope: edge, not property.** Constraints express scope
  membership via `dcterms:isPartOf` edges like every other entity type.
  The `memory:scope` string property (global|project|session) is removed.
  `ConstraintList` uses `scope_id` with list-typed 3-way semantics:
  `None` (omitted) returns all constraints; `[]` (empty list) returns
  unscoped constraints (no `isPartOf` edge); `["S-xxx", ...]` returns
  constraints in those scopes (with `scope_walk` hierarchy traversal).
  String sugar: `scope_id="S-xxx"` is equivalent to `["S-xxx"]`.

- **Telemetry placement: graph counters vs CloudWatch.** Per-entity usage
  counters SHOULD go in the graph as properties when all three conditions hold:
  (1) the event happens outside the graph's write path (hooks, read operations),
  (2) the count is consumed alongside the entity at interactive latency (UI,
  entity detail view), and (3) it is not trivially derivable from existing graph
  structure (a one-hop query doesn't suffice). Counters failing any condition
  are better served by CloudWatch EMF metrics or Logs Insights aggregation.
  Current graph counters: Constraint `injectionCount` (surfaced to agent),
  Constraint `enforcementCount` (violation detected + enforced, future),
  Procedure `executionCount`, Resource `fetchCount`. New counters should
  be evaluated against all three criteria.
  
- **Authorship (`prov:wasAttributedTo`) on Episodes.** On a Session,
  `prov:wasAttributedTo` means who the session belongs to (the agent that
  runs it). On a room post (an Episode with an `as:audience` edge to a
  Room), `prov:wasAttributedTo` means who wrote the post — the posting
  agent's IRI. Conversation Episodes (regular turns) carry no
  `prov:wasAttributedTo` edge; their agent is reached indirectly through
  their Session (`dcterms:isPartOf` → Session → `prov:wasAttributedTo`).
  The display name for an author comes from the agent's `schema:name`.
  On a Decision, `prov:wasAttributedTo` means the committer or last editor
  of the source, not the decider named in the text
  (`DecisionCreate(attributed_to=...)`, an existing actor; the backfill
  attributes a harvested decision to its source's author). A harvested
  Decision or Argument quoted from a document comment is attributed
  to that comment's author instead (`records.citation_author`).
  On a MeaCulpa filing, `prov:wasAttributedTo` means the agent that filed
  it: the `prov:SoftwareAgent` named by the run directory's
  `neptune-memory-state/agent-iri`, as for a room post. This is the
  author to read. The filing's Interaction is also attributed to the
  graph-wide agent-by-name node (`_ensure_agent_node`), which names the
  agent program, not the run directory. The filer's Session is reached
  through the Interaction (`prov:wasGeneratedBy` → Interaction →
  `dcterms:isPartOf` → Session), never by a direct edge.

- **Room type: one materialized entailment.** NeptuneMemory infers
  subclass membership at query time and does not materialize entailments.
  Rooms are the one exception: every Room node carries both labels
  (`org:Organization` and `memory:Room`), so that every existing
  `org:Organization` query, edge-schema domain/range check, and property
  check sees rooms with no change. The feed and RoomPost match
  `memory:Room` directly. When general query-time subclass support exists,
  the extra `org:Organization` label becomes redundant and can be dropped
  with an id-keyed migration. Rooms appear in Organization listings and
  in `GraphSearch(types=["organization"])`, which is correct for a subtype.

- **Room chain.** A room is a chain of Episodes, in the same
  way a Session is. `memory:chainHead` points from the Room to its newest
  post; `memory:precededBy` links each post to its predecessor in the room.
  **Room genesis head:** a room's chain head is created when
  the room is created — the same transaction that creates the Room node also
  creates an opening Episode ("`Room "{name}" opened. Purpose: {description}`")
  with an `as:audience` edge to the Room (like a post, so a room search
  returns it) and the `memory:chainHead` edge. This means every room has a non-empty
  chain from birth, so no post ever appends to an empty chain. The opening
  episode is the structural chain terminus (no outgoing `memory:precededBy`).
  It is rendered in the feed like any post. `CreateEntity` for a
  `memory:Room` requires non-empty `schema:name` and `dcterms:description`.
  A post is told apart from a conversation-turn Episode by its
  `as:audience` edge to a Room and by being in a Room's chain — no extra
  type label is needed. Order comes from the chain (transaction commit
  order of a compare-and-set on the room's head in the graph; migrated
  local posts are spliced in by posting time, rooms-design §3.7), not
  from clocks. Room posts are not
  appended to the poster's session chain — one Episode in two chains would
  give it two `precededBy` edges with different meanings. Rooms are actors,
  not scopes: a post's scope is the poster's project scope
  (`dcterms:isPartOf`), while its audience is the Room (`as:audience`).

## Concurrency & Transaction Model

Neptune Analytics uses **MVCC (Multi-Version Concurrency Control)**
with single-query transaction scope.  Each `_query()` call or
`CypherBatch.execute()` executes as one atomic transaction.  There are
no multi-statement transactions — each openCypher request is its own
snapshot.

### ConflictException and retry

When two transactions touch the same graph region, the **loser is
guaranteed rolled back** — its writes did not persist.  Neptune raises
`ConflictException` (botocore error code or
`CONCURRENT_MODIFICATION`).

The `retry_on_conflict` parameter on `_query()` and
`CypherBatch.execute()` enables automatic retry with exponential
backoff (`100ms × 2^attempt + jitter`, up to 3 retries).  Only safe
when the query is:

- **Idempotent** (MERGE-based), OR
- **Precondition-guarded** (CAS pattern — a MATCH that will fail
  cleanly if a prior attempt already committed)

Blind CREATEs in multi-statement sequences must NOT opt in — the
caller's in-memory state may have advanced between queries.

### CAS (Compare-and-Swap) guard pattern

Racing write paths use a CAS MATCH as a precondition. Raw openCypher
does not expand prefixes, so every label, edge type and property key
must be a full backtick-quoted IRI (server code uses the constants in
``vocab.py``).
The VersionedEntity.tla model formalizes the
contracts for all versioned entities.  Non-versioned CAS sites
(IBISResolveIssue on status, _task_status_cas, Claim) follow the
same structural pattern with their own precondition predicates.

#### VersionedEntity pre/postcondition contracts

**Read** (`_read_versioned_state`):

    Precondition:  entity exists
    Postcondition: returns (version, version_node_id, status, creation_mode)
                   — an MVCC snapshot of the current state

**Write** (`_version_swap` — body update creating a new version):

    Precondition:  version[e] = expected_version        (CAS guard)
                   AND status[e] = active               (Path A; INV-3 DeprecatedStable)
                       Path B: status[e] ∈ {none, active} (absent edge allowed)
                   AND version[e] < MaxVersion
    Postcondition: version[e] = expected_version + 1    (INV-1 monotonic)
                   EXCEPT snapshot-first (Constraint/Decision, and an
                   S3-backed Resource, at expected_version = 0):
                   version[e] = 2 — v/1 preserves the v0 content, v/2 holds
                   the update, both in one transaction (TLA
                   CreationMode "snapshot")
                   Path B: status none → active unless a new status is
                           given (promotion; never deprecated → active, INV-6)
                   iana:latest-version swapped atomically (INV-2 single pointer)
                   iana:predecessor-version chain extended
                   prov:wasGeneratedBy bundled in same CypherBatch
                   old version validUntil set, new version validFrom set

  Path A (normal swap, `expected_version > 0`):
  CAS MATCH on `(entity)-[:`iana:latest-version`]->(old_v {id: $expected_vid})`.
  Uses CREATE for the new version node — the CAS MATCH already
  serializes concurrent writers (at most one sees the expected version).

  Path B (lazy promotion, `expected_version == 0`):
  Guard: `WHERE NOT (entity)-[:`iana:latest-version`]->()` AND the
  `memory:status` edge is absent or `active` (an explicit non-active status is
  rejected, not reactivated).
  Uses MERGE with deterministic ID (`{entity_id}/v/1`) — under MVCC
  snapshot isolation, two concurrent WHERE NOT checks can both pass;
  MERGE is idempotent while CREATE would produce duplicate v/1 nodes.
  Creation modes (`_derive_creation_mode`): **lazy**
  (Resource) — the first content update becomes v/1; **snapshot**
  (Constraint, Decision) — the same statement MERGEs v/1 from the concept's
  current properties and creates v/2 with the update, so the first
  update returns `current_version` 2. An S3-backed Resource (created with
  `content_body`) is promoted the same way, in the same single
  transaction: v/1 from the existing S3 object, v/2 with the update. Procedures are **eager** (v/1 at
  create) and always take Path A. Callers never compute the next number:
  pass the `current_version` read from the entity or the last response.

**CASFail** (Write precondition not met):

    Behavior:      Zero rows from Phase 1 MATCH → no state change in any phase.
                   Detected by a SEPARATE read-back of our version
                   node + our prov:wasGeneratedBy edge; if absent, the engine
                   re-reads to classify the failure:
                     entity not found → entity deleted (permanent)
                     status = deprecated → entity deprecated (permanent)
                     explicit non-active status (e.g. Decision upheld) →
                       "status is '<x>', not active" (permanent)
                     v/1 exists (Path B) → concurrent promotion (retryable)
                     actual_version ≠ expected → concurrent update (retryable)
                     otherwise → VersionConflict "CAS guard failed" (fallback)
    Recovery:      Writer retries from Read (fresh MVCC snapshot).

**MetaWrite** (`_metadata_update` — title/status/tags, no new version):

    Precondition:  version[e] = expected_version        (CAS guard)
                   — detects concurrent body updates since read
    Postcondition: concept node properties updated
                   NO new version node created
                   version[e] unchanged
    CASFail:       separate read-back keyed on latest-version; re-read reports
                   version mismatch (retryable) or not found — no status check

**expected_version CAS guard** (mandatory, no blind writes):

    expected_version is a REQUIRED parameter of all four *Update tools
    (Procedure, Resource, Constraint, Decision); a missing, negative or
    non-integer value is rejected and nothing is written.  The caller
    reads the current version first — `current_version` (int, 0 =
    unversioned) in ProcedureGet, ResourceGet, ConstraintList entries,
    IBISGetIssue decisions, and every *Update response — and passes it.
    The formal model's Write action requires version[e] = wr_read_ver[w];
    there is no blind-write action and no auto-read fallback.  (The
    auto-read added in 2.34.2 is removed.)

#### Status CAS (non-versioned entities)

Status transitions on non-versioned entities use the same CAS
structural pattern with a status-edge precondition:

    MATCH (entity {id: $id})
          -[old:`http://aws.amazon.com/neptune/memory/vocab#status`]->(expected {id: $expected})
    DELETE old ...
    CREATE (entity)-[:`http://aws.amazon.com/neptune/memory/vocab#status`]->(new_state)

If the expected state is absent, the MATCH returns zero rows and no
writes occur.  This is how `IBISResolveIssue` (CAS on issue
status=open), `_task_status_cas`, and `Claim` protect against
concurrent mutations.

### CypherBatch atomicity

`CypherBatch` joins multiple statements with `WITH 1 AS _` into one
openCypher request (one transaction).  Key properties:

- **Read-your-own-writes**: statement N sees writes from statement N-1
  within the same transaction.
- **Zero-row propagation**: phases are NOT independent. `WITH 1 AS _`
  projects one row per incoming row, so a statement whose MATCH yields zero
  rows leaves zero rows for EVERY later statement — none of them run, even
  ones that do not depend on it (likewise, N rows run later statements N
  times; see Cardinality safety). A Phase-1 miss makes the whole batch a
  no-op — the VE CAS relies on this (test VE-P03: a CAS failure writes no
  version node and no provenance). A miss in a LATER phase silently
  truncates the rest while earlier phases commit, so pre-check any MATCH
  that can legitimately miss (the VE `source_episode` precheck, test
  VE-P04) and avoid row-dropping constructs such as `UNWIND []` mid-batch.
- **Guard chaining**: still give every dependent statement its own MATCH
  guard (defense in depth — e.g., verify the version node or resolved
  status that statement 1 should have created).

### MVCC snapshot isolation limits

Under MVCC, a transaction sees a **snapshot** of the graph at its
start time.  Writes committed by other transactions after the snapshot
are invisible.  This means:

- `IBISResolveIssue` rejects all positions visible in its snapshot,
  but positions committed concurrently may remain in `exploring`
  status on a resolved issue (phantom reads — inherent to snapshot
  isolation).
- Versioned entity updates (the four `*Update` tools) use a
  CAS guard on the expected previous version.  Two agents can
  simultaneously read the same version and both attempt a swap — one
  wins, the other gets a CAS failure (zero rows) and must retry from
  Read.  `expected_version` is mandatory: every update is a
  CAS against the version the caller read.
  The formal model (VersionedEntity.tla) has no blind-write action; Write
  requires `version[e] = wr_read_ver[w]`.  Both body updates and
  metadata-only updates provide atomic conflict detection — the
  version predicate is folded into the write queries.

### Cardinality safety

Queries that DELETE multiple edges (e.g. an `OPTIONAL MATCH` on the
status edge followed by `DELETE old`) can produce multiple rows.  A
subsequent CREATE in the same query fires once per row, risking
duplicate edges.  Use `WITH DISTINCT` after the DELETE to collapse
rows before the CREATE.

Raw openCypher (GraphQuery) does **not** expand prefixes: a backtick
label such as `` `skos:Concept` `` creates a literal label named
`skos:Concept`, not `http://www.w3.org/2004/02/skos/core#Concept`.
Always write full IRIs in raw queries, and pass status concept IDs as
vocabulary IRIs (e.g. `http://aws.amazon.com/neptune/memory/vocab#status-done`):

    MATCH (n {id: $nid})
    MERGE (s:`http://www.w3.org/2004/02/skos/core#Concept` {id: $sid})
      ON CREATE SET s.`http://www.w3.org/2000/01/rdf-schema#label` = $lbl
    WITH n, s
    OPTIONAL MATCH (n {id: $nid})-[old:`http://aws.amazon.com/neptune/memory/vocab#status`]->() DELETE old
    WITH DISTINCT n, s
    CREATE (n)-[:`http://aws.amazon.com/neptune/memory/vocab#status`]->(s)

The inline `{id: $nid}` on the DELETE segment is required: the production
destructive-mutation guard checks each WITH-segment, and a
bound-but-unkeyed `(n)` in an OPTIONAL MATCH DELETE is rejected on every
non-localhost graph (test VE-G01).

Prefer the typed tools (e.g. `TaskUpdate`) for status changes; they
resolve status names to the canonical vocabulary IRIs.
