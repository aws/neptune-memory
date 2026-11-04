# Test Coverage Matrix

## Facets per Tool

```
Tool                │ basic │ params │ error │ s3tier │ secrets │ scope │ prov │ jsonld │ iri  │ resolve
────────────────────┼───────┼────────┼───────┼────────┼─────────┼───────┼──────┼────────┼──────┼────────
IBISCreateIssue     │  ✓    │   ✓    │       │        │         │       │      │        │  ✓   │
IBISAddPosition     │  ✓    │        │       │        │         │       │      │        │  ✓   │
IBISAddArgument     │  ✓    │        │       │        │         │       │      │        │  ✓   │
IBISAddEvidence     │  ✓    │        │       │        │         │       │      │        │  ✓   │
IBISGetIssue        │  ✓    │        │       │        │         │       │      │        │      │
IBISListIssues      │  ✓    │        │       │        │         │       │      │        │      │
IBISResolveIssue    │  ✓    │        │       │        │         │       │      │        │      │
IBISTraceIssues     │  ✓*   │        │       │        │         │       │      │        │      │
ConstraintAdd       │  ✓    │        │       │        │         │       │      │        │  ✓   │
ConstraintList      │  ✓    │        │       │        │         │       │      │        │      │
GraphSearch         │  ✓    │   ✓    │       │        │         │       │      │        │      │
MCACritique         │  ✓    │        │       │        │         │       │      │        │      │
ConsultExpert       │  ✓    │        │       │        │         │       │      │        │      │
ScopeCreate         │  ✓    │        │       │        │         │       │      │        │  ✓   │
ScopeAddMember         │  ✓    │        │       │        │         │       │      │        │      │
ScopeList           │  ✓    │        │       │        │         │       │      │        │      │
ScopeGetIssues      │  ✓    │        │       │        │         │       │      │        │      │
TaskCreate          │  ✓    │        │       │        │         │       │      │        │  ✓   │
TaskUpdate          │  ✓    │        │       │        │         │       │      │        │      │
TaskList            │  ✓    │        │       │        │         │       │      │        │      │
EpisodeCreate       │  ✓    │   ✓    │       │   ✓    │    ✓    │   ✓   │  ✓   │        │  ✓   │
DecisionCreate      │  ✓    │   ✓    │       │        │         │       │      │        │  ✓   │
DecisionUpdate      │  ✓    │        │       │        │         │       │      │        │      │
ProcedureCreate     │  ✓    │   ✓    │       │   ✓    │    ✓    │       │      │        │  ✓   │
ProcedureUpdate     │  ✓    │   ✓    │       │        │         │       │      │        │      │
ResourceCreate      │  ✓    │   ✓    │       │        │         │       │      │        │  ✓   │
AnnotationCreate    │  ✓    │   ✓    │       │        │         │       │      │        │  ✓   │
TagCreate           │  ✓    │   ✓    │   ✓   │        │         │       │      │        │  ✓   │
TagSearch           │  ✓    │   ✓    │       │        │         │       │      │        │      │
```

✓* = known bug (IBISTraceIssues openCypher aggregation)

## Facet Definitions

- **basic**: tool called with minimal required params, returns expected shape
- **params**: all optional params exercised
- **error**: invalid inputs, missing required params, boundary conditions
- **s3tier**: content >4KB triggers S3 tiering
- **secrets**: detect-secrets redaction fires
- **scope**: scope edge created and queryable
- **prov**: provenance chain (Interaction → Session) verified
- **jsonld**: @context present, @id maps correctly
- **iri**: returned ID is a valid `@base`-relative IRI
- **resolve**: tool accepts localName and resolves to full IRI

## Gap Summary

- **error**: Only TagCreate has error case tests. All tools need invalid input tests.
- **s3tier**: Only EpisodeCreate and ProcedureCreate test tiering. DecisionCreate (answer field) should too.
- **secrets**: Only EpisodeCreate and ProcedureCreate test redaction. All text-accepting tools should.
- **scope**: Only EpisodeCreate tests scope edges. All scopeable tools should.
- **prov**: Only EpisodeCreate tests provenance chain. All mutation tools should.
- **jsonld**: No tool tests verify @context structure. Should be a cross-cutting test.
- **resolve**: No tool tests verify localName → IRI resolution. Should be added.

## Priority Gaps (next sprint)

1. Cross-cutting: jsonld response structure test (one test, all tools)
2. Cross-cutting: _resolve_id test (localName, prefix:name, full IRI)
3. Error cases for all Create tools (missing required params)
4. Provenance chain verification for all mutation tools
5. Scope edge tests for DecisionCreate, ProcedureCreate, TaskCreate
