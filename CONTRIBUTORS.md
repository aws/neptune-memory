# Agent pre-push review checklist

The review process the project's agents run before they push. How to
contribute is in [CONTRIBUTING.md](CONTRIBUTING.md).

## Pre-Push Adversarial Review

Before pushing any commit to the remote, run this review process.  The
goal is to catch bugs, vacuous tests, IA violations, and design gaps
before they reach the shared branch.  Each claim made by a subagent
should be annotated with the role of the subagent so we can understand
whether they are speaking from their expertise or not in making a
claim.  Keep track of which recommendations are made by which agents
since they will differ in their expertise.  Make sure to look at the
documentation, main code, test suites, validation and migration code -
it all matters.

DO ALL STEPS IN PARALLEL - YOU ARE NOT LIMITED TO 4 SUBAGENTS - PEOPLE
HAVE REPORTED USING UP TO 40 SUBAGENTS AT A TIME

### Expert persona fan-out

Each review step below MUST use a separate subagent with a distinct
expert persona.  Do NOT combine multiple perspectives into a single
subagent prompt — persona priming dilution, output planning
interference, and polite synthesis bias degrade review quality when
experts are merged.

For high-stakes reviews (schema changes, response shape changes,
multi-phase work), fan out to 4 groups of 4 subagents (16 total):

    Group A (steps 1-3):   Diff bugs, IA compliance, Toulmin/IBIS
    Group B (steps 4-6):   Vocabulary, constants, data consistency
    Group C (steps 7-9):   Test matrix, security, data migration
    Group D (steps 10-11): Documentation, fix forward

Within each group, each subagent gets ONE step and ONE expert persona:

    "You are a [domain] expert. There ARE bugs — find them.
     Your scope is [specific files/lines]. Review for [specific concerns]."

Example personas:
- JSON-LD specification expert (IA compliance)
- Toulmin argumentation and IBIS deliberation expert
- W3C vocabulary standards expert (SKOS, PROV-O, Dublin Core)
- Python correctness and API design expert
- Distributed systems and database engineering expert
- Test engineering and regression testing expert
- Security auditor
- Data migration and schema evolution expert
- openCypher and Neptune Analytics query expert (transaction semantics)
- Database transaction and MVCC concurrency expert

Single combined prompts are acceptable ONLY for quick sanity checks
on trivial changes (typo fixes, comment updates).  For anything that
touches graph.py, server.py, vocab.py, or test files — fan out.

### Steps

1. **IA compliance.** Spawn a subagent as a JSON-LD and information
   architecture expert to review:
   - `@context` entries match what the server actually writes to the graph
   - Property IRIs in Cypher queries match `neptune_memory/vocab.py` constants
   - Edge directions match ARCHITECTURE.md and source vocabulary specs
   - No bare IRI strings outside `_JSONLD_CONTEXT`, docstrings, and hooks
   - `_is_ref_prop` is consistent with `@context` and `EDGE_SCHEMA`

2. **Toulmin & IBIS**. Spawn a subagent as an expert for structured
   argumentation and the Toulmin model to look for gaps,
   inconsistencies, etc. across the main code, test scenarios, tests,
   MCP tooling guidance, and documentation.

3. **Vocabulary correctness.** Verify against source standards:
   - IBIS edge directions (domain/range from the IBIS spec)
   - SKOS usage (narrower only, no broader written)
   - Dublin Core, PROV-O, IANA link relations used per their specs
   - Status values are SKOS Concepts in vocabulary namespace

4. **Cross-reference constants.** Verify `neptune_memory/vocab.py` is the single
   source of truth:
   - No duplicate constant definitions in server.py, bootstrap.py, tests
   - All Cypher queries use constants, not inline IRI strings
   - `_JSONLD_CONTEXT` entries use vocab.py constants

5. **Data consistency.** Verify that graph data structures remain
   coherent and that operations are ACID whenever appropriate and
   justify when non-ACID is acceptable. The server is NOT single
   threaded and there can be multiple concurrent clients.

5b. **openCypher & transaction correctness.** Spawn a subagent as an
   openCypher query language and graph database transaction expert.
   Neptune Analytics uses MVCC with single-query transaction scope —
   each `_query()` or `CypherBatch.execute()` is one transaction.
   Review for:
   - CypherBatch `WITH 1 AS _` joins: verify that statement N can
     observe writes from statement N-1 within the same transaction
     (read-your-own-writes), and that every MATCH that can miss is either
     the intended CAS guard or pre-checked: phases are NOT independent — a
     zero-row statement leaves zero rows for every later statement, so a
     miss silently truncates the rest of the batch (ARCHITECTURE.md
     "CypherBatch atomicity"; tests VE-P03/VE-P04)
   - Cardinality explosions: OPTIONAL MATCH on multi-valued patterns
     can multiply rows; verify `WITH DISTINCT` is used correctly
     between phases to prevent duplicate edge creation
   - Neptune Analytics dialect quirks: FOREACH is NOT supported,
     `WITH DISTINCT` before `OPTIONAL MATCH` can null-out variables,
     `collect(DISTINCT x.id)` on null returns `[null]` not `[]` —
     use `[x IN list WHERE x IS NOT NULL]` to filter
   - CAS guard patterns: MATCH on expected state (e.g., status=open)
     as a precondition — verify the guard is in the same query as
     the mutation, not a separate pre-read
   - `retry_on_conflict` correctness: only safe on idempotent (MERGE)
     or precondition-guarded (CAS) queries — verify no blind CREATEs
     opt in

6. **Test matrix.** Look for gaps in the test matrix and the tests.

7. **Security.** Audit the platform for security risks.  Note that
   there are no controls at this point for FGAC so it is possible for
   a bad actor to modify the data of another user - this is an
   accepted risk at this point.

8. **Data Migration.** Audit the changes for anything which might
   require a data migration and audit the versioning of the project,
   the graph, and the data migration, export and import scripts using
   a data migration expert.

9. **Documentation.** Check ALL project documentation.

10. **Version & changelog.** Verify the diff includes:
   - A version bump in `pyproject.toml` (semver: patch for fixes,
     minor for new features, major for breaking changes)
   - A regenerated `uv.lock` if `pyproject.toml` dependencies changed
     (`uv lock` — ensures CI reproducibility)
   - A changelog line describing the change (the pull request's
     `CHANGELOG:` line). Internal release entries go in
     `edition/CHANGELOG-internal.md`, the internal release history, and
     never in `CHANGELOG.md`, which starts at the first public version
     and holds public releases only

11. **Test suite integration.** Verify that any new test file is
   registered in BOTH:
   - `test/test_all.py` SUITES list (with correct requires flag), for a
     graph suite
   - `tests/registry.toml` (lane, shard and count floor; then
     `python tests/registry_gen.py --write`)
   A test that exists but isn't in these targets won't run in CI or
   in the local full-suite runner — it gives false confidence.

12. **Fix forward.** Any findings become new commits on the branch.
   Re-run the full test suite after fixes. Do not push until green.

13. **Diff review.** Generate the full diff against the branch point.
   Review for:
   - Bugs: logic errors, wrong parameters, missing error handling
   - Vacuous tests: assertions that can never fail (e.g. `count >= 0`)
   - Unintended changes: files modified by accident, debug leftovers
   - Missing test coverage for new code paths
   - Secrets

### Subagent instructions

Use `agent_name="NeptuneMemory"` for all review subagents.  This
gives them access to the context graph — constraints, resolved
decisions, prior issues, architecture.  Subagents should:

- Read project constraints (`ConstraintList`) before reviewing
- Check for prior decisions on the topic (`GraphSearch`)
- File findings as tasks or issues directly into the graph
- Reference constraint and decision IDs in their findings

Tell subagents there ARE bugs and ask them to find them. This
combats the bias toward confirming correctness. Give each subagent
a bounded scope (e.g. "review server.py lines 1-600" or "review
all test files for vacuous assertions").

### When to skip

Never. Even "trivial" changes can introduce bare IRIs, break
context entries, or flip edge directions.
