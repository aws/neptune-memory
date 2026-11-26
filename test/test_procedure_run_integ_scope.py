# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for ProcedureRun() — execution namespace & scope isolation.

PR08-PR10, PR13: constraint propagation, __execution nesting, contextScope,
scope isolation. Requires local container + running supervisor.
Split from test_procedure_run_integ.py for Fargate parallelism.
"""

import sys, os, json, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from test.harness import _preamble, test, _exit_on_failure

from neptune_memory.server import (
    ProcedureRun, ProcedureCreate, ScopeCreate, TaskGet, TaskList,
    _decompose,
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


# ── Shared ProcedureRun for PR09/PR13 ─────────────────────────────────────────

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
    if 'error' in _exec_ns_result:
        raise AssertionError(
            f"SETUP FAILED: shared ProcedureRun for __execution tests failed: "
            f"{_exec_ns_result.get('error')} — {_exec_ns_result.get('outcome', '')[:200]}")
    return _exec_ns_result, _exec_ns_scope_id


# ── Tests ──────────────────────────────────────────────────────────────────────


@test("PR08: _decompose propagates parent-scope constraints via ancestor traversal")
def _():
    """Verify constraints from parent scope are included in decompose task description."""
    from neptune_memory.server import ConstraintAdd, ScopeAddChild, TaskGet
    from neptune_memory.server import (
        IBISCreateIssue, IBISAddPosition, IBISAddEvidence,
        IBISAddArgument, IBISResolveIssue, DecisionCreate,
    )
    from neptune_memory.vocab import DCTERMS_DESC

    parent_scope = _make_scope()
    marker = f"NM-TEST-CONSTRAINT-PROPAGATION-{time.time_ns()}"

    issue = json.loads(IBISCreateIssue(text="Test constraint source", scope_id=parent_scope))
    issue_id = issue['id'].split('/')[-1]
    pos = json.loads(IBISAddPosition(text="Add constraint", addresses=issue_id))
    pos_id = pos['id'].split('/')[-1]
    ev = json.loads(IBISAddEvidence(summary="Test evidence for constraint", scope_id=parent_scope))
    ev_id = ev['id'].split('/')[-1]
    json.loads(IBISAddArgument(
        claim="Constraint needed", supports=pos_id,
        grounds=[ev_id], warrant="Test warrant"))
    json.loads(IBISResolveIssue(issue_id=issue_id, adopted_position=pos_id))
    dec = json.loads(DecisionCreate(
        question="Add test constraint?", answer="Yes",
        rationale_issue=issue_id, scope_id=parent_scope))
    dec_id = dec['id'].split('/')[-1]

    json.loads(ConstraintAdd(text=marker, source_decision=dec_id, scope_id=parent_scope))

    from neptune_memory.server import ScopeCreate as SC2
    child_scope_result = json.loads(SC2(name='NM-test-child-scope', kind='feature'))
    child_scope_id = child_scope_result['id'].split('/')[-1]
    json.loads(ScopeAddChild(parent=parent_scope, child=child_scope_id))

    proc_id = _make_procedure(parent_scope)
    result = json.loads(_decompose(
        procedure_id=proc_id,
        scope_id=child_scope_id,
        inputs={'cwd': '/tmp/test'}
    ))

    assert result.get('status') == 'submitted', f"Expected submitted: {result}"
    task_id = result['task_id']

    task_info = json.loads(TaskGet(task_id=task_id))
    task_desc = task_info.get('task', {}).get('description', '') or task_info.get('description', '')
    assert marker in task_desc, \
        (f"Constraint from parent scope NOT propagated to decompose task.\n"
         f"  Marker: {marker}\n"
         f"  Task desc (first 500): {task_desc[:500]}")
    print(f"  PR08 PASS: parent-scope constraint propagated to decompose task in child scope")


@test("PR09: ProcedureRun nests run scope under __execution partition", preamble=False)
def _():
    """Run scope must be child of __execution/YYYY-MM, NOT child of feature scope."""
    from neptune_memory.vocab import SKOS_NARROWER, RDFS_LABEL, MEMORY_SCOPE_TYPE
    result, scope_id = _get_exec_ns_result()
    run_scope_id = result.get('run_scope_id')
    assert run_scope_id, f"No run_scope_id in response: {result}"

    run_scope_iri = _resolve_id(run_scope_id)
    scope_iri = _resolve_id(scope_id)

    rows = _query(
        f"MATCH (parent {{id: $parent_id}})-[:`{SKOS_NARROWER}`]->(child {{id: $child_id}}) "
        f"RETURN child.id AS id",
        {"parent_id": scope_iri, "child_id": run_scope_iri})
    assert not rows, \
        f"Run scope should NOT be child of feature scope but found narrower edge"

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


@test("PR13: TaskList(scope_walk=down) on feature scope does NOT find run-scope tasks", preamble=False)
def _():
    """After __execution namespace, run tasks are invisible from feature scope walk."""
    result, scope_id = _get_exec_ns_result()
    run_scope_id = result.get('run_scope_id')
    assert run_scope_id, f"No run_scope_id in response: {result}"

    tasks_from_feature = json.loads(TaskList(scope_id=scope_id, scope_walk="down"))
    task_ids_from_feature = {t.get('id', '') for t in tasks_from_feature.get('tasks', [])}

    tasks_from_run = json.loads(TaskList(scope_id=run_scope_id))
    task_ids_from_run = {t.get('id', '') for t in tasks_from_run.get('tasks', [])}

    overlap = task_ids_from_feature & task_ids_from_run
    assert not overlap, \
        f"Run-scope tasks visible from feature scope walk: {overlap}"
    print(f"  PR13 PASS: {len(task_ids_from_run)} run tasks invisible from feature scope")


if __name__ == "__main__":
    _exit_on_failure()
