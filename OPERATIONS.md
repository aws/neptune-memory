# NeptuneMemory - Operational Know-How

Hard-won operational knowledge for *working* the graph day to day - how the write
path and openCypher behave in practice, and the failure modes that bulk and
concurrent writes surface. This is operational (verbs - how to write safely),
distinct from the architecture skill's reference material (nouns - schema, types,
JSON-LD). It complements the design Guidelines in the architecture skill and the
MCP API guide.

## Writing to the Graph

- **`ResourceCreate` is not idempotent — every call creates a new node.**
  It does no `dcterms:source` lookup; it mints a fresh ID and blind-`CREATE`s.
  The same holds for the other create tools — there is no *race-free*
  idempotent create variant (`ActorCreate`/`TagCreate` return existing matches
  but are check-then-create; `write_task_dag_atomic` is *atomic*, and
  idempotent only when the caller passes its own task ids) — so dedup is
  always the caller's job, and search-then-create
  (GraphSearch → ResourceCreate) has a TOCTOU window — two workers can both
  miss and create. For a URI that belongs to several scopes — e.g. a single
  code review in several Component scopes — create the Resource once, then
  attach scopes with `ScopeAddMember`, or serialize writes. Consolidate any
  duplicates and re-point edges.

- **The server blocks destructive mutations not matched on an inline key**
  (enforced on non-local endpoints; local containers are exempt for bulk
  cleanup). Deletes and edge-removals must match on `` {`~id`: …} `` or
  `{id: …}` — the guard accepts *only* those keys; `WHERE id(n) = …` and
  matches keyed on other properties are rejected (see "Destructive-Mutation
  Guard" in the MCP API guide).
  Property-keyed `SET` and `MERGE … ON CREATE SET` are permitted. Use an
  identity-constrained match so deletes don't over-reach.

- **Chunk raw multi-property `UNWIND … MERGE` — it can OOM at low row counts.**
  A `MERGE` matching on two+ properties per row (e.g. edges keyed by both
  endpoints) can exhaust memory after only a handful of rows — the limit is
  instance- and payload-dependent, not fixed. Prefer one statement per row (as
  the batch write path does) or chunk conservatively. For task DAGs prefer the
  atomic `write_task_dag_atomic(tasks, scope_id)` over many parallel
  `TaskCreate`s.

- **A derived entity that shares `dcterms:source` with its origin binds both on
  a source-keyed MERGE/MATCH.** A Decision or Constraint extracted from a
  source (e.g. a chat thread or comment) often carries the *same* permalink as
  the source Resource. A `MERGE`/`MATCH` keyed only on that permalink will bind
  both nodes and can create stray edges. Scope the match by label
  (e.g. `` (:memory:<SourceType> {`dcterms:source`: $url}) `` ) to disambiguate.

- **Never persist machine-local paths (portability principle).** Do not store
  `local_path` or any host-specific path on a node. Use a canonical remote URL
  as `dcterms:source`, and tier large bodies into the graph's own S3 bucket
  (`ResourceCreate(copy_to_s3=…)` / `content_body`, or explicit upload +
  `memory:uri`). The graph then travels self-contained with its S3 — any
  consumer needs only the graph + bucket, plus the live source link.
  (Operationalizes the `memory:Resource` design in the architecture skill.)

- **Normalize identifiers before upsert; reconcile sources with unstable IDs.**
  Idempotency depends on a stable key. Canonical permalinks — e.g. a
  code-review or pull-request URL stripped of revision paths and `#fragments` —
  make reliable keys. Some systems do **not**: one logical document may be
  reachable via several IDs (a primary ID plus shared-link IDs), so by-URL
  matching alone creates logical duplicates. Reconcile by title/date/content
  before creating stubs.

- **If your runtime uses role-scoped workers, run graph mutations at the
  orchestrator.** Some setups give sub-agents deliberately partial toolsets (a
  read-only research role may lack `GraphQuery`/`ScopeAddMember`; an extractor
  role may lack `ResourceCreate`). Where that applies, fan out read/fetch work to
  workers but perform writes — especially `MERGE`-based upserts and edge
  cleanup — at the orchestrator (or any agent holding the full toolset).
  Single-agent runs are unaffected.
