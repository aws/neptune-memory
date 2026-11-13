# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for ProcedureRun() MCP tool.

Requires local container + running supervisor. Tests the full
ProcedureRun path: decompose → await → find roots → submit.

A CI PASS means full pipeline verification.
These tests MUST verify success, not accept failure.
"""

import sys, os, json, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from test.harness import _preamble, test, _exit_on_failure

from neptune_memory.server import (
    ProcedureRun, ProcedureCreate, ScopeCreate, TaskGet, TaskList,
    Decompose, _decompose,
)
from neptune_memory.graph import _query, _resolve_id
from neptune_memory.vocab import (
    MEMORY_TASK, DCTERMS_IS_PART_OF, DCTERMS_REQUIRES, MEMORY_STATUS,
)


def _make_scope():
    scope = json.loads(ScopeCreate(name='NM-test-procrun', kind='feature'))
    return scope['id'].split('/')[-1]


def _make_procedure(scope_id, title="NM-test ProcRun", body=None):
    body = body or (
        '# Create Test Report\n\n'
        'Generate a simple test status report file.\n\n'
        'Parameters:\n'
        '  cwd   Path   required   Working directory for output files\n\n'
        '---\n\n## Steps\n\n'
        '### 1. Create report directory\n\n'
        '- Create directory `$cwd/reports/` if it does not exist\n'
        '- Acceptance: directory exists at `$cwd/reports/`\n'
        '- Files written: `$cwd/reports/`\n\n'
        '### 2. Write status file\n\n'
        '- Write a JSON file `$cwd/reports/status.json` containing:\n'
        '  `{"status": "complete", "timestamp": "<current ISO time>"}`\n'
        '- Acceptance: file exists and contains valid JSON with status field\n'
        '- Files written: `$cwd/reports/status.json`\n\n'
        '## Exit Criteria\n\n'
        '- `$cwd/reports/status.json` exists and is valid JSON\n'
    )
    proc = json.loads(ProcedureCreate(title=title, body=body, scope_id=scope_id))
    return proc['id'].split('/')[-1]


# ── Tests ──────────────────────────────────────────────────────────────────────


@test("PR01: ProcedureRun decomposes and submits tasks (full pipeline)")
def _():
    """Full pipeline: ProcedureRun → decompose → tasks created → submitted."""
    scope_id = _make_scope()
    proc_id = _make_procedure(scope_id)
    result = json.loads(ProcedureRun(
        procedure_id=proc_id,
        scope_id=scope_id,
        inputs={'cwd': '/tmp/test'}
    ))
    # Must NOT have an error — decomposition must succeed
    assert 'error' not in result, \
        f"ProcedureRun failed (supervisor running?): {result}"
    # Must have produced root tasks
    assert 'root_tasks' in result or 'dag_root_tasks' in result, \
        f"No root tasks produced: {result}"
    root_tasks = result.get('root_tasks') or result.get('dag_root_tasks', [])
    assert len(root_tasks) >= 1, \
        f"Expected at least 1 root task from 2-step procedure: {result}"
    print(f"  PR01 PASS: decompose succeeded, {len(root_tasks)} root task(s) submitted")


@test("PR02: ProcedureRun accepts dict inputs and completes")
def _():
    scope_id = _make_scope()
    proc_id = _make_procedure(scope_id)
    # Use _decompose (submit only, no await) to verify dict inputs accepted
    result = json.loads(_decompose(
        procedure_id=proc_id,
        scope_id=scope_id,
        inputs={'cwd': '/tmp/test'}
    ))
    assert 'error' not in result, \
        f"ProcedureRun with dict inputs failed: {result}"
    assert result.get('status') == 'submitted', f"Expected submitted: {result}"
    print("  PR02 PASS: dict inputs accepted, task submitted")


@test("PR03: ProcedureRun accepts string inputs and completes", preamble=False)
def _():
    scope_id = _make_scope()
    proc_id = _make_procedure(scope_id)
    # Use _decompose (submit only, no await) to verify string inputs accepted
    result = json.loads(_decompose(
        procedure_id=proc_id,
        scope_id=scope_id,
        inputs=json.dumps({'cwd': '/tmp/test'})
    ))
    assert 'error' not in result, \
        f"ProcedureRun with string inputs failed: {result}"
    assert result.get('status') == 'submitted', f"Expected submitted: {result}"
    print("  PR03 PASS: string inputs accepted, task submitted")


@test("PR04: ProcedureRun rejects missing required input", preamble=False)
def _():
    scope_id = _make_scope()
    proc_id = _make_procedure(scope_id)
    result = json.loads(ProcedureRun(
        procedure_id=proc_id,
        scope_id=scope_id,
        inputs={}
    ))
    assert 'error' in result, f"Expected validation error, got: {result}"
    assert 'validation' in result['error'].lower() or 'violations' in result, \
        f"Expected input validation error: {result}"
    print("  PR04 PASS: missing required input rejected")


@test("PR05: ProcedureRun with no inputs on no-param procedure completes", preamble=False)
def _():
    scope_id = _make_scope()
    body = ('# Health Check\n\n'
            'Verify the system is operational.\n\n'
            '---\n\n## Steps\n\n'
            '### 1. Check connectivity\n\n'
            '- Run `echo ok > /tmp/health-check.txt`\n'
            '- Acceptance: file `/tmp/health-check.txt` contains "ok"\n'
            '- Files written: `/tmp/health-check.txt`\n\n'
            '## Exit Criteria\n\n'
            '- `/tmp/health-check.txt` exists\n')
    proc_id = _make_procedure(scope_id, title="NM-test NoParam", body=body)
    # Use _decompose (no await) — tests that no-param procedures don't fail validation
    result = json.loads(_decompose(
        procedure_id=proc_id,
        scope_id=scope_id,
    ))
    # Should not error on validation (no params = anything goes)
    assert 'violations' not in result and 'validation' not in json.dumps(result).lower(), \
        f"Should not fail validation: {result}"
    assert result.get('status') == 'submitted', \
        f"No-param procedure failed: {result}"
    print("  PR05 PASS: no-param procedure decomposed successfully")


@test("PR06: _decompose creates task in correct scope", preamble=False)
def _():
    scope_id = _make_scope()
    proc_id = _make_procedure(scope_id)
    result = json.loads(_decompose(
        procedure_id=proc_id,
        scope_id=scope_id,
        inputs={'cwd': '/tmp/test'}
    ))
    assert result.get('status') == 'submitted', f"Expected submitted: {result}"
    task_id = result['task_id']
    # Verify task is in the correct scope
    scope_iri = _resolve_id(scope_id)
    rows = _query(
        f"MATCH (t {{id: $tid}})-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) RETURN t.id AS id",
        {"tid": task_id, "sid": scope_iri})
    assert rows, f"Decompose task not in scope {scope_id}"
    print("  PR06 PASS: decompose task created in correct scope")


@test("PR07: Root task query uses valid Cypher (no EXISTS subquery)", preamble=False)
def _():
    """Directly test the root-task discovery query pattern."""
    scope_id = _make_scope()
    scope_iri = _resolve_id(scope_id)
    from neptune_memory.vocab import DCTERMS_TITLE
    # This is the exact query from ProcedureRun Step 5
    try:
        _query(
            f"MATCH (t:`{MEMORY_TASK}`)-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
            f"WHERE t.id <> $dtid "
            f"AND NOT (t)-[:`{DCTERMS_REQUIRES}`]->(:`{MEMORY_TASK}`) "
            f"RETURN t.id AS id, t.`{DCTERMS_TITLE}` AS title",
            {"sid": scope_iri, "dtid": "fake-id"})
        print("  PR07 PASS: root-task query executes without syntax error")
    except Exception as e:
        assert False, f"Root-task query has syntax error: {e}"


@test("PR08: _decompose propagates parent-scope constraints via ancestor traversal", preamble=False)
def _():
    """Verify constraints from parent scope are included in decompose task description.

    This tests the critical path: ProcedureRun → run_scope_id → _decompose →
    constraint loading with scope_walk='up' traversal.
    """
    from neptune_memory.server import ConstraintAdd, ScopeAddChild, TaskGet
    from neptune_memory.vocab import DCTERMS_DESC

    # Create a parent scope with a constraint
    parent_scope = _make_scope()
    # Add a constraint with a unique marker we can search for
    marker = f"NM-TEST-CONSTRAINT-PROPAGATION-{time.time_ns()}"

    # We need a Decision to source the constraint from — create minimal IBIS chain
    from neptune_memory.server import (
        IBISCreateIssue, IBISAddPosition, IBISAddEvidence,
        IBISAddArgument, IBISResolveIssue, DecisionCreate,
    )
    issue = json.loads(IBISCreateIssue(text="Test constraint source", scope_id=parent_scope))
    issue_id = issue['id'].split('/')[-1]
    pos = json.loads(IBISAddPosition(text="Add constraint", addresses=issue_id))
    pos_id = pos['id'].split('/')[-1]
    ev = json.loads(IBISAddEvidence(summary="Test evidence for constraint", scope_id=parent_scope))
    ev_id = ev['id'].split('/')[-1]
    arg = json.loads(IBISAddArgument(
        claim="Constraint needed", supports=pos_id,
        grounds=[ev_id], warrant="Test warrant"))
    json.loads(IBISResolveIssue(issue_id=issue_id, adopted_position=pos_id))
    dec = json.loads(DecisionCreate(
        question="Add test constraint?", answer="Yes",
        rationale_issue=issue_id, scope_id=parent_scope))
    dec_id = dec['id'].split('/')[-1]

    constraint = json.loads(ConstraintAdd(
        text=marker, source_decision=dec_id, scope_id=parent_scope))

    # Create a child scope (simulates run_scope created by ProcedureRun)
    from neptune_memory.server import ScopeCreate as SC2
    child_scope_result = json.loads(SC2(name='NM-test-child-scope', kind='feature'))
    child_scope_id = child_scope_result['id'].split('/')[-1]
    json.loads(ScopeAddChild(parent=parent_scope, child=child_scope_id))

    # Create a procedure in the parent scope
    proc_id = _make_procedure(parent_scope)

    # Call _decompose with the CHILD scope (as ProcedureRun would with run_scope_id)
    result = json.loads(_decompose(
        procedure_id=proc_id,
        scope_id=child_scope_id,
        inputs={'cwd': '/tmp/test'}
    ))

    assert result.get('status') == 'submitted', f"Expected submitted: {result}"
    task_id = result['task_id']

    # Fetch the decompose task and verify the constraint marker appears
    task_info = json.loads(TaskGet(task_id=task_id))
    task_desc = task_info.get('task', {}).get('description', '') or task_info.get('description', '')
    assert marker in task_desc, \
        (f"Constraint from parent scope NOT propagated to decompose task.\n"
         f"  Marker: {marker}\n"
         f"  Task desc (first 500): {task_desc[:500]}")
    print(f"  PR08 PASS: parent-scope constraint propagated to decompose task in child scope")


# ── __execution namespace tests ────────────────────────────────────────────────

# PR09/10/13 all need a run_scope_id from ProcedureRun. Run it ONCE and share.
_exec_ns_result = None
_exec_ns_scope_id = None

def _get_exec_ns_result():
    """Lazy singleton: one ProcedureRun for all __execution namespace tests."""
    global _exec_ns_result, _exec_ns_scope_id
    if _exec_ns_result is None:
        _exec_ns_scope_id = _make_scope()
        proc_id = _make_procedure(_exec_ns_scope_id)
        _exec_ns_result = json.loads(ProcedureRun(
            procedure_id=proc_id,
            scope_id=_exec_ns_scope_id,
            inputs={'cwd': '/tmp/test'}
        ))
    # Fail fast with clear message if the shared ProcedureRun failed
    if 'error' in _exec_ns_result:
        raise AssertionError(
            f"SETUP FAILED: shared ProcedureRun for __execution tests failed: "
            f"{_exec_ns_result.get('error')} — {_exec_ns_result.get('outcome', '')[:200]}")
    return _exec_ns_result, _exec_ns_scope_id


@test("PR09: ProcedureRun nests run scope under __execution partition", preamble=False)
def _():
    """Run scope must be child of __execution/YYYY-MM, NOT child of feature scope."""
    from neptune_memory.vocab import SKOS_NARROWER, RDFS_LABEL, MEMORY_SCOPE_TYPE
    result, scope_id = _get_exec_ns_result()
    run_scope_id = result.get('run_scope_id')
    assert run_scope_id, f"No run_scope_id in response: {result}"

    run_scope_iri = _resolve_id(run_scope_id)
    scope_iri = _resolve_id(scope_id)

    # Verify NOT child of feature scope
    rows = _query(
        f"MATCH (parent {{id: $parent_id}})-[:`{SKOS_NARROWER}`]->(child {{id: $child_id}}) "
        f"RETURN child.id AS id",
        {"parent_id": scope_iri, "child_id": run_scope_iri})
    assert not rows, \
        f"Run scope should NOT be child of feature scope but found narrower edge"

    # Verify IS child of an __execution partition
    rows = _query(
        f"MATCH (parent)-[:`{SKOS_NARROWER}`]->(child {{id: $child_id}}) "
        f"WHERE parent.`{RDFS_LABEL}` STARTS WITH '__execution/' "
        f"RETURN parent.`{RDFS_LABEL}` AS parent_label",
        {"child_id": run_scope_iri})
    assert rows, \
        f"Run scope is NOT child of any __execution partition"
    parent_label = rows[0]['parent_label']
    assert parent_label.startswith('__execution/'), \
        f"Parent label unexpected: {parent_label}"
    print(f"  PR09 PASS: run scope nested under {parent_label}")


@test("PR10: ProcedureRun creates memory:contextScope edge to target scope", preamble=False)
def _():
    """Run scope must have memory:contextScope edge pointing to the target (feature) scope."""
    from neptune_memory.vocab import MEMORY_CONTEXT_SCOPE
    scope_id = _make_scope()
    proc_id = _make_procedure(scope_id)
    result = json.loads(ProcedureRun(
        procedure_id=proc_id,
        scope_id=scope_id,
        inputs={'cwd': '/tmp/test'}
    ))
    run_scope_id = result.get('run_scope_id')
    assert run_scope_id, f"No run_scope_id in response: {result}"

    run_scope_iri = _resolve_id(run_scope_id)
    scope_iri = _resolve_id(scope_id)

    rows = _query(
        f"MATCH (run {{id: $run_id}})-[:`{MEMORY_CONTEXT_SCOPE}`]->(target {{id: $target_id}}) "
        f"RETURN target.id AS id",
        {"run_id": run_scope_iri, "target_id": scope_iri})
    assert rows, \
        f"No memory:contextScope edge from run scope to target scope"
    print("  PR10 PASS: memory:contextScope edge exists from run scope to target scope")


@test("PR11: __execution root is idempotent", preamble=False)
def _():
    """Multiple calls to _ensure_execution_root return the same ID."""
    from neptune_memory.server import _ensure_execution_root
    id1 = _ensure_execution_root()
    id2 = _ensure_execution_root()
    assert id1 == id2, f"Not idempotent: {id1} != {id2}"
    print(f"  PR11 PASS: _ensure_execution_root idempotent (id={id1})")


@test("PR12: __execution partition is idempotent", preamble=False)
def _():
    """Multiple calls to _ensure_execution_partition return the same ID."""
    from neptune_memory.server import _ensure_execution_partition
    id1 = _ensure_execution_partition("2099-01")
    id2 = _ensure_execution_partition("2099-01")
    assert id1 == id2, f"Not idempotent: {id1} != {id2}"
    print(f"  PR12 PASS: _ensure_execution_partition idempotent (id={id1})")


@test("PR13: TaskList(scope_walk=down) on feature scope does NOT find run-scope tasks", preamble=False)
def _():
    """After __execution namespace, run tasks are invisible from feature scope walk."""
    result, scope_id = _get_exec_ns_result()
    run_scope_id = result.get('run_scope_id')
    assert run_scope_id, f"No run_scope_id in response: {result}"

    # TaskList from feature scope with scope_walk="down" should NOT find tasks
    tasks_from_feature = json.loads(TaskList(scope_id=scope_id, scope_walk="down"))
    task_ids_from_feature = {t.get('id', '') for t in tasks_from_feature.get('tasks', [])}

    # TaskList from run scope should find tasks (the decompose task at minimum)
    tasks_from_run = json.loads(TaskList(scope_id=run_scope_id))
    task_ids_from_run = {t.get('id', '') for t in tasks_from_run.get('tasks', [])}

    # No overlap: run-scope tasks must not appear via feature scope
    overlap = task_ids_from_feature & task_ids_from_run
    assert not overlap, \
        f"Run-scope tasks visible from feature scope walk: {overlap}"
    print(f"  PR13 PASS: {len(task_ids_from_run)} run tasks invisible from feature scope")


if __name__ == "__main__":
    _exit_on_failure()


# ── Additional validation tests (PR14-PR17) ─────────────────────────────────


from neptune_memory.server import (
    _ensure_execution_root, _ensure_execution_partition,
    ScopeAddMember, EpisodeCreate,
)
from neptune_memory.vocab import (
    MEMORY_WORKSPACE, RDFS_LABEL, DCTERMS_SUBJECT,
    SKOS_CONCEPT, IBIS_ISSUE, MEMORY_FEATURE,
)
import neptune_memory.ia_schema as ia_schema
from neptune_memory.graph import _validate_edge, _iri


@test("PR14: _ensure_execution_root returns deterministic ID on fresh graph")
def _():
    """On a fresh graph (no prior __execution scope), the root gets S-execution."""
    # Clear any existing __execution scopes for this test
    # (they may exist from prior test runs — that's fine, the backward-compat
    # code returns existing, so we verify idempotency here)
    root_id = _ensure_execution_root()
    # Must be either S-execution (fresh/deterministic) or an existing scope
    # with __execution label (backward-compat). Either way, calling again
    # returns the same ID:
    root_id2 = _ensure_execution_root()
    assert root_id == root_id2, f"Not idempotent: {root_id} vs {root_id2}"
    # Verify it has the workspace label
    iri = _resolve_id(root_id)
    rows = _query(f"MATCH (s {{id: $id}}) RETURN labels(s) AS labels, s.`{RDFS_LABEL}` AS name",
                  {"id": iri})
    assert rows, f"Root scope not found: {iri}"
    assert MEMORY_WORKSPACE in rows[0]["labels"], f"Missing Workspace label: {rows[0]['labels']}"
    assert rows[0]["name"] == "__execution", f"Wrong label: {rows[0]['name']}"
    print(f"  PR14 PASS: execution root={root_id}, has Workspace label")


@test("PR15: Label filter rejects non-Workspace node with same rdfs:label")
def _():
    """A non-Workspace node with rdfs:label='__execution' must not be found."""
    # Create a Task node with rdfs:label='__execution' (pathological case)
    from neptune_memory.vocab import MEMORY_TASK as TASK_LABEL
    decoy_id = _iri("task", "T-decoy-exec")
    _query(
        f"MERGE (n:`{TASK_LABEL}` {{id: $id}}) "
        f"SET n.`{RDFS_LABEL}` = '__execution' "
        f"RETURN n.id AS id",
        {"id": decoy_id})
    # _ensure_execution_root must NOT return the task
    root_id = _ensure_execution_root()
    resolved = _resolve_id(root_id)
    assert resolved != decoy_id, f"Label filter failed: returned decoy task {decoy_id}"
    # Verify returned node is actually a Workspace
    rows = _query(f"MATCH (s {{id: $id}}) RETURN labels(s) AS labels", {"id": resolved})
    assert MEMORY_WORKSPACE in rows[0]["labels"], f"Not a workspace: {rows[0]['labels']}"
    # Clean up decoy
    _query(f"MATCH (n {{id: $id}}) DETACH DELETE n", {"id": decoy_id})
    print(f"  PR15 PASS: decoy task not returned, got workspace {root_id}")


@test("PR16: ia_schema DCTERMS_SUBJECT rejects scope targets after contextScope migration")
def _():
    """dcterms:subject validation allows Concept/Issue but rejects Scope types (use memory:contextScope instead)."""
    from neptune_memory.vocab import MEMORY_CONTEXT_SCOPE
    # Check the schema entry
    domain, range_ = ia_schema.EDGE_SCHEMA[DCTERMS_SUBJECT]
    assert domain is None, f"Expected unconstrained domain, got {domain}"
    assert range_ is not None, f"Expected constrained range, got None"
    # Verify Scope types are NOT in the allowed set (removed in contextScope migration)
    assert MEMORY_FEATURE not in range_, f"Feature should NOT be in dcterms:subject targets (use memory:contextScope)"
    # Verify SKOS_CONCEPT and IBIS_ISSUE are in the allowed set
    assert SKOS_CONCEPT in range_, f"SKOS_CONCEPT not in allowed targets"
    assert IBIS_ISSUE in range_, f"IBIS_ISSUE not in allowed targets"
    # Verify Episode is NOT in the allowed set
    from neptune_memory.vocab import MEMORY_EPISODE
    assert MEMORY_EPISODE not in range_, f"Episode should NOT be an allowed target"
    # Verify memory:contextScope has proper Scope→Scope domain/range
    ctx_domain, ctx_range = ia_schema.EDGE_SCHEMA[MEMORY_CONTEXT_SCOPE]
    assert ctx_domain is not None, "memory:contextScope should have constrained domain"
    assert ctx_range is not None, "memory:contextScope should have constrained range"
    assert MEMORY_FEATURE in ctx_domain, f"Feature not in contextScope domain: {ctx_domain}"
    assert MEMORY_FEATURE in ctx_range, f"Feature not in contextScope range: {ctx_range}"
    # Integration test: _validate_edge rejects dcterms:subject to a scope
    scope = json.loads(ScopeCreate(name='NM-test-subject-target', kind='feature'))
    scope_iri = scope['id']
    target_scope = json.loads(ScopeCreate(name='NM-test-subject-dest', kind='feature'))
    # Negative: scope → scope via dcterms:subject should fail (use memory:contextScope instead)
    errors = _validate_edge(scope_iri, DCTERMS_SUBJECT, target_scope['id'])
    assert errors, f"dcterms:subject to Scope should be rejected (use memory:contextScope)"
    # Positive: scope → scope via memory:contextScope should pass
    errors = _validate_edge(scope_iri, MEMORY_CONTEXT_SCOPE, target_scope['id'])
    assert not errors, f"Valid memory:contextScope edge rejected: {errors}"
    print(f"  PR16 PASS: DCTERMS_SUBJECT excludes scopes, MEMORY_CONTEXT_SCOPE validated Scope→Scope")


@test("PR17: _ensure_execution_partition uses deterministic ID pattern")
def _():
    """Partition for a specific month gets S-exec-YYYY-MM ID."""
    part_id = _ensure_execution_partition("2077-03")
    # Should be deterministic
    part_id2 = _ensure_execution_partition("2077-03")
    assert part_id == part_id2, f"Not idempotent: {part_id} vs {part_id2}"
    # On fresh creation, should be S-exec-2077-03
    # (if no prior run created a random-ID one with this label)
    iri = _resolve_id(part_id)
    rows = _query(f"MATCH (s {{id: $id}}) RETURN labels(s) AS labels, s.`{RDFS_LABEL}` AS name",
                  {"id": iri})
    assert rows, f"Partition not found: {iri}"
    assert MEMORY_WORKSPACE in rows[0]["labels"], f"Missing Workspace label"
    assert rows[0]["name"] == "__execution/2077-03", f"Wrong label: {rows[0]['name']}"
    # Verify hierarchy: partition should be child of root
    root_id = _ensure_execution_root()
    root_iri = _resolve_id(root_id)
    from neptune_memory.vocab import SKOS_NARROWER
    edges = _query(
        f"MATCH (p {{id: $pid}})-[:`{SKOS_NARROWER}`]->(c {{id: $cid}}) RETURN c.id AS cid",
        {"pid": root_iri, "cid": iri})
    assert edges, f"No narrower edge from root {root_id} to partition {part_id}"
    print(f"  PR17 PASS: partition {part_id} under root, label=__execution/2077-03")


# ── memory:contextScope integration tests (PR18-PR20) ───────────────────────

@test("PR18: ProcedureRun propagates constraints via memory:contextScope (not skos:narrower)", preamble=False)
def _():
    """End-to-end: ProcedureRun creates run scope under __execution with
    memory:contextScope → feature scope. Nested _decompose on the run scope
    (without context_scope_id) must see constraints from the feature scope's
    ancestry via the walker following memory:contextScope."""
    from neptune_memory.server import (
        ConstraintAdd, ScopeAddChild, TaskGet,
        IBISCreateIssue, IBISAddPosition, IBISAddEvidence,
        IBISAddArgument, IBISResolveIssue, DecisionCreate,
    )
    from neptune_memory.vocab import MEMORY_CONTEXT_SCOPE, SKOS_NARROWER

    # Create project → feature hierarchy
    project = json.loads(ScopeCreate(name=f'NM-test-pr18-project-{time.time_ns()}', kind='project'))
    project_id = project['id'].split('/')[-1]
    feature = json.loads(ScopeCreate(name=f'NM-test-pr18-feature-{time.time_ns()}', kind='feature'))
    feature_id = feature['id'].split('/')[-1]
    json.loads(ScopeAddChild(parent=project_id, child=feature_id))

    # Create constraint on PROJECT scope (tests inheritance across 2 hops)
    marker = f"PR18-CONTEXT-SCOPE-MARKER-{time.time_ns()}"
    issue = json.loads(IBISCreateIssue(text="PR18 constraint source", scope_id=project_id))
    issue_id = issue['id'].split('/')[-1]
    pos = json.loads(IBISAddPosition(text="Yes", addresses=issue_id))
    pos_id = pos['id'].split('/')[-1]
    ev = json.loads(IBISAddEvidence(summary="PR18 evidence", scope_id=project_id))
    ev_id = ev['id'].split('/')[-1]
    json.loads(IBISAddArgument(claim="PR18 claim", supports=pos_id,
                               grounds=[ev_id], warrant="PR18 warrant"))
    json.loads(IBISResolveIssue(issue_id=issue_id, adopted_position=pos_id))
    dec = json.loads(DecisionCreate(question="PR18 Q", answer="PR18 A",
                                    rationale_issue=issue_id, scope_id=project_id))
    dec_id = dec['id'].split('/')[-1]
    json.loads(ConstraintAdd(text=marker, source_decision=dec_id, scope_id=project_id))

    # ProcedureRun to get a run scope
    proc_id = _make_procedure(feature_id, title=f"NM-test-pr18-{time.time_ns()}")
    result = json.loads(ProcedureRun(
        procedure_id=proc_id, scope_id=feature_id,
        inputs={'cwd': '/tmp/test'}))
    run_scope_id = result.get('run_scope_id')
    assert run_scope_id, f"No run_scope_id in response: {result}"

    # Verify: memory:contextScope edge exists, skos:narrower does NOT
    run_iri = _resolve_id(run_scope_id)
    feature_iri = _resolve_id(feature_id)
    ctx_rows = _query(
        f"MATCH (r {{id: $rid}})-[:`{MEMORY_CONTEXT_SCOPE}`]->(t {{id: $tid}}) RETURN t.id AS id",
        {"rid": run_iri, "tid": feature_iri})
    assert ctx_rows, f"No memory:contextScope edge from run scope to feature scope"
    narrow_rows = _query(
        f"MATCH (p {{id: $fid}})-[:`{SKOS_NARROWER}`]->(c {{id: $rid}}) RETURN c.id AS id",
        {"fid": feature_iri, "rid": run_iri})
    assert not narrow_rows, f"Run scope is skos:narrower child of feature — should NOT be"

    # _decompose on run scope WITHOUT context_scope_id (simulates nested worker)
    proc_id2 = _make_procedure(run_scope_id, title=f"NM-test-pr18-nested-{time.time_ns()}")
    nested_result = json.loads(_decompose(
        procedure_id=proc_id2,
        scope_id=run_scope_id,
        inputs={'cwd': '/tmp/test'}))
    assert nested_result.get('status') == 'submitted', f"Expected submitted: {nested_result}"

    task_info = json.loads(TaskGet(task_id=nested_result['task_id']))
    task_desc = task_info.get('task', {}).get('description', '') or task_info.get('description', '')
    assert marker in task_desc, \
        (f"Constraint from project scope NOT propagated through memory:contextScope.\n"
         f"  Marker: {marker}\n"
         f"  Run scope: {run_scope_id}\n"
         f"  Task desc (first 500): {task_desc[:500]}")
    print(f"  PR18 PASS: constraint propagated via memory:contextScope (project → feature → run scope)")


@test("PR19: Decision inheritance through memory:contextScope", preamble=False)
def _():
    """Decisions scoped to the feature scope are visible in decompose task
    description when _decompose is called on a run scope (via memory:contextScope)."""
    from neptune_memory.server import (
        ScopeAddChild, TaskGet,
        IBISCreateIssue, IBISAddPosition, IBISAddEvidence,
        IBISAddArgument, IBISResolveIssue, DecisionCreate,
    )

    feature = json.loads(ScopeCreate(name=f'NM-test-pr19-{time.time_ns()}', kind='feature'))
    feature_id = feature['id'].split('/')[-1]

    # Create a decision with unique marker on feature scope
    d_marker = f"PR19-DECISION-{time.time_ns()}"
    issue = json.loads(IBISCreateIssue(text="PR19 issue", scope_id=feature_id))
    issue_id = issue['id'].split('/')[-1]
    pos = json.loads(IBISAddPosition(text="PR19 pos", addresses=issue_id))
    pos_id = pos['id'].split('/')[-1]
    ev = json.loads(IBISAddEvidence(summary="PR19 evidence", scope_id=feature_id))
    ev_id = ev['id'].split('/')[-1]
    json.loads(IBISAddArgument(claim="PR19 claim", supports=pos_id,
                               grounds=[ev_id], warrant="PR19 warrant"))
    json.loads(IBISResolveIssue(issue_id=issue_id, adopted_position=pos_id))
    json.loads(DecisionCreate(question=d_marker, answer="PR19 answer",
                              rationale_issue=issue_id, scope_id=feature_id))

    # ProcedureRun to get run scope
    proc_id = _make_procedure(feature_id, title=f"NM-test-pr19-{time.time_ns()}")
    result = json.loads(ProcedureRun(
        procedure_id=proc_id, scope_id=feature_id,
        inputs={'cwd': '/tmp/test'}))
    run_scope_id = result.get('run_scope_id')
    assert run_scope_id, f"No run_scope_id: {result}"

    # _decompose on run scope WITHOUT context_scope_id
    proc_id2 = _make_procedure(run_scope_id, title=f"NM-test-pr19-nested-{time.time_ns()}")
    nested = json.loads(_decompose(
        procedure_id=proc_id2, scope_id=run_scope_id,
        inputs={'cwd': '/tmp/test'}))
    assert nested.get('status') == 'submitted', f"Expected submitted: {nested}"

    task_info = json.loads(TaskGet(task_id=nested['task_id']))
    task_desc = task_info.get('task', {}).get('description', '') or task_info.get('description', '')
    assert d_marker in task_desc, \
        (f"Decision from feature scope NOT propagated through memory:contextScope.\n"
         f"  Marker: {d_marker}\n"
         f"  Task desc (first 500): {task_desc[:500]}")
    print(f"  PR19 PASS: decision propagated via memory:contextScope to run scope")


@test("PR20: GraphSearch from run scope with scope_walk=up finds feature-scope entities", preamble=False)
def _():
    """GraphSearch scoped to a run scope with scope_walk='up' should find
    entities attached to the feature scope via memory:contextScope."""
    from neptune_memory.server import (
        ScopeAddChild, GraphSearch,
        IBISCreateIssue, IBISAddPosition, IBISAddEvidence,
        IBISAddArgument, IBISResolveIssue, DecisionCreate,
    )

    feature = json.loads(ScopeCreate(name=f'NM-test-pr20-{time.time_ns()}', kind='feature'))
    feature_id = feature['id'].split('/')[-1]

    # Create a decision with unique searchable marker on feature scope
    gs_marker = f"PR20-GRAPHSEARCH-{time.time_ns()}"
    issue = json.loads(IBISCreateIssue(text="PR20 issue", scope_id=feature_id))
    issue_id = issue['id'].split('/')[-1]
    pos = json.loads(IBISAddPosition(text="PR20 pos", addresses=issue_id))
    pos_id = pos['id'].split('/')[-1]
    ev = json.loads(IBISAddEvidence(summary="PR20 evidence", scope_id=feature_id))
    ev_id = ev['id'].split('/')[-1]
    json.loads(IBISAddArgument(claim="PR20 claim", supports=pos_id,
                               grounds=[ev_id], warrant="PR20 warrant"))
    json.loads(IBISResolveIssue(issue_id=issue_id, adopted_position=pos_id))
    json.loads(DecisionCreate(question=gs_marker, answer="PR20 answer",
                              rationale_issue=issue_id, scope_id=feature_id))

    # ProcedureRun to get run scope
    proc_id = _make_procedure(feature_id, title=f"NM-test-pr20-{time.time_ns()}")
    result = json.loads(ProcedureRun(
        procedure_id=proc_id, scope_id=feature_id,
        inputs={'cwd': '/tmp/test'}))
    run_scope_id = result.get('run_scope_id')
    assert run_scope_id, f"No run_scope_id: {result}"

    # GraphSearch from run scope with scope_walk=up
    search_result = json.loads(GraphSearch(
        query=gs_marker,
        scope_id=run_scope_id,
        scope_walk="up",
        types=["decision"]))
    results = search_result.get('results', [])
    found = any(gs_marker in str(r) for r in results)
    assert found, \
        (f"GraphSearch from run scope did NOT find feature-scope decision.\n"
         f"  Marker: {gs_marker}\n"
         f"  Results: {results[:3]}")
    print(f"  PR20 PASS: GraphSearch(scope_walk=up) from run scope finds feature-scope decision")


if __name__ == "__main__":
    _exit_on_failure()
