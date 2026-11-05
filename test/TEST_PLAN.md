# Test Plan — Scenario: Building an Authentication Service

A team of two agents (Agent A and Agent B) builds an authentication service.
The project spans multiple sessions and involves architectural decisions,
implementation, debugging, operational readiness, and knowledge handoff.

This scenario exercises 28 MCP tools through 8 phases.

## Phase 1: Project Setup

Agent A starts a new project and sets up the workspace.

    Step  Tool             Call                                                     Validates
    ────  ────             ────                                                     ─────────
    1.1   ScopeCreate      name="AuthService", kind="project"                       Scope creation
    1.2   ScopeCreate      name="API Design", kind="feature"                      Create feature
    1.2b  ScopeAddChild    parent=S1, child=S2                                      Nest under project
    1.3   ScopeList        kind="project"                                           Lists scopes
    1.4   ConstraintAdd    text="All endpoints must use TLS",      Constraint with
                           verifiable=True, verification_method="curl --insecure"    verification
    1.5   ConstraintAdd    text="Latency p99 < 200ms",             Second constraint
    1.6   ConstraintList                                           Lists constraints
    1.7   TaskCreate       title="Design auth API", priority="high", scope_id=S1    Task creation
    1.8   TaskList         scope_id=S1                                              Lists tasks

## Phase 2: Architectural Decision

Agent A decides between JWT and session cookies using IBIS deliberation.

    Step  Tool              Call                                                    Validates
    ────  ────              ────                                                    ─────────
    2.1   IBISCreateIssue   text="JWT or session cookies for auth?"                 Issue creation
    2.2   ScopeAddMember    scope=S1, entity=I1                                     Scope membership
    2.3   IBISAddPosition   text="JWT — stateless, scalable", addresses=I1          Position
    2.4   IBISAddPosition   text="Session cookies — simpler", addresses=I1          Second position
    2.5   IBISAddArgument   claim="JWT eliminates session store", supports=P1,      Argument + warrant
                            warrant="Stateless = no Redis needed"
    2.6   IBISAddArgument   claim="Cookies vulnerable to CSRF", opposes=P2          Opposing argument
    2.7   IBISAddEvidence   summary="OWASP JWT cheat sheet",                        Evidence with URI
                            uri="https://cheatsheetseries.owasp.org/..."
    2.8   IBISAddArgument   claim="JWT is industry standard", supports=P1,          Argument + grounds
                            grounds=[E1]
    2.9   IBISGetIssue      issue_id=I1                                             Full issue detail
    2.10  IBISResolveIssue  issue_id=I1, adopted_position=P1                        Resolution
    2.11  DecisionCreate    question="JWT or cookies?", answer="JWT",               Decision → IBIS
                            rationale_issue=I1, scope_id=S1
    2.12  TaskUpdate        task_id=T1, status="done"                               Task completion
    2.13  IBISListIssues    scope_id=S1                                             Scoped issue list
    2.14  IBISTraceIssues   issue_ids=[I1]                                          Graph trace

## Phase 3: Implementation

Agent A implements the JWT module, capturing episodes and procedures.

    Step  Tool              Call                                                    Validates
    ────  ────              ────                                                    ─────────
    3.1   EpisodeCreate     human_input="Implement JWT signing",                    Episode + metadata
                            agent_response="Created jwt_utils.py...",
                            tools_used="fs_write,execute_bash",
                            files_modified="src/jwt_utils.py", scope_id=S1
    3.2   EpisodeCreate     human_input="Add token refresh",                        Episode → issue
                            agent_response="Added refresh_token()...",
                            scope_id=S1, related_issues=[I1]
    3.3   TagCreate         label="authentication", facet="domain"                  Tag creation
    3.4   TagCreate         label="jwt", facet="domain", broader="authentication"   Hierarchical tag
    3.5   ProcedureCreate   title="JWT RS256 signing",                              Procedure + code
                            body="import jwt\ndef sign(...)...",
                            format="text/x-python", executable=True,
                            tags=["jwt","authentication"], scope_id=S1
    3.6   ResourceCreate    uri="file://src/jwt_utils.py",                          Resource + tags
                            title="JWT utilities", tags=["jwt"], scope_id=S1

## Phase 4: Debugging & Versioning

Agent A hits a bug, debugs it, updates the procedure.

    Step  Tool              Call                                                    Validates
    ────  ────              ────                                                    ─────────
    4.1   EpisodeCreate     human_input="Token verification fails...",              Debug episode
                            agent_response="Public key was PEM-encoded...",
                            tools_used="execute_bash,grep"
    4.2   ProcedureUpdate   procedure_id=PROC1, body="...fixed key loading..."     Version 2 created
    4.3   AnnotationCreate  target_id=PROC1, rating=3,                              Annotation
                            comment="Works but key loading is fragile",
                            context="local dev"

## Phase 5: Agent Handoff & Search

Agent B takes over. Searches for context from Agent A's work.

    Step  Tool              Call                                                    Validates
    ────  ────              ────                                                    ─────────
    5.1   GraphSearch       query="authentication JWT",                             Type-filtered search
                            types=["decision","procedure"]
    5.2   GraphSearch       query="token verification bug", types=["episode"]       Episode search
    5.3   TagSearch         query="auth", facet="domain"                            Tag search
    5.4   GraphSearch       query="auth", scope_id=S1,                              Scoped + temporal
                            since="2026-01-01T00:00:00Z"
    5.5   IBISListIssues    scope_id=S1, status="open"                              Scoped issues
    5.6   ScopeGetIssues    scope_id=S1                                             All issues in scope

## Phase 6: Operational Readiness

Agent B prepares for production. An ORR decision overrides a constraint.

    Step  Tool              Call                                                    Validates
    ────  ────              ────                                                    ─────────
    6.1   IBISCreateIssue   text="Is AuthService ready for production?",            Sub-issue
                            parent_issue=I1
    6.2   DecisionCreate    question="Ship with p99 at 250ms?",                     Override + approval
                            answer="Yes — approved exception",
                            approved_by="tech-lead", overrides=C2, scope_id=S1
    6.3   DecisionUpdate    decision_id=D2,                                         Outcome tracking
                            outcome="Shipped, p99 dropped to 180ms",
                            status="upheld"
    6.4   DecisionCreate    question="Add rate limiting?",                           Precedent chain
                            answer="Yes, 100 req/s per user", precedent=D1

## Phase 7: Metacognitive Analysis

Agent B runs analysis to check for problems.

    Step  Tool              Call                                                    Validates
    ────  ────              ────                                                    ─────────
    7.1   MCACritique       ()                                                      Critique checks
    7.2   ConsultExpert     problem="Add OAuth2 or keep simple JWT?"                Expert consultation

## Phase 8: Automatic Episode Capture (Integration)

The hooks are tested end-to-end through a real kiro-cli invocation, not
by calling hook scripts directly. This is the only way to prove the
deployed agent config, hook commands, and episode capture pipeline work.

    Step  Component         Action                                                  Validates
    ────  ─────────         ──────                                                  ─────────
    8.1   bin/setup         Deploy agent config with hooks to sandbox                Config correct
    8.2   kiro-cli          --no-interactive turn with known prompt                  Hooks fire in order
    8.3   Graph query       Episode exists with prompt + non-empty response          Full capture pipeline

Edge cases (empty prompt, missing prompt file, missing response) are
tested separately as subprocess calls to hook scripts — see
test_080_hooks_kiro_cli.py.

## Coverage

    Tool                Phase   Steps
    ────                ─────   ─────
    EpisodeCreate       3, 4    3.1, 3.2, 4.1
    DecisionCreate      2, 6    2.11, 6.2, 6.4
    DecisionUpdate      6       6.3
    ProcedureCreate     3       3.5
    ProcedureUpdate     4       4.2
    ResourceCreate      3       3.6
    AnnotationCreate    4       4.3
    TagCreate           3       3.3, 3.4
    TagSearch           5       5.3
    GraphSearch         5       5.1, 5.2, 5.4
    ScopeCreate         1       1.1, 1.2
    ScopeAddMember      2       2.2
    ScopeList           1       1.3
    ScopeGetIssues      5       5.6
    TaskCreate          1       1.7
    TaskUpdate          2       2.12
    TaskList            1       1.8
    ConstraintAdd       1       1.4, 1.5
    ConstraintList      1       1.6
    IBISCreateIssue     2, 6    2.1, 6.1
    IBISAddPosition     2       2.3, 2.4
    IBISAddArgument     2       2.5, 2.6, 2.8
    IBISAddEvidence     2       2.7
    IBISResolveIssue    2       2.10
    IBISGetIssue        2       2.9
    IBISListIssues      2, 5    2.13, 5.5
    IBISTraceIssues     2       2.14
    MCACritique         7       7.1
    ConsultExpert       7       7.2
    hooks/pre           8       8.1-8.2 (integration: bin/setup + kiro-cli turn)
    hooks/post          8       8.2-8.3 (integration: episode captured in graph)

    42 steps, 8 phases.
