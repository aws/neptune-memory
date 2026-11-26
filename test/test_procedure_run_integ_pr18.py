# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""PR18: Constraint propagation via memory:contextScope.

One test, one Fargate shard. Requires supervisor.
Split from test_procedure_run_integ_inherit.py for parallelism.
"""

import sys, os, json, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from test.harness import _preamble, test, _exit_on_failure

from neptune_memory.server import (
    ProcedureRun, ProcedureCreate, ScopeCreate, ScopeAddChild,
    TaskGet, _decompose,
    IBISCreateIssue, IBISAddPosition, IBISAddEvidence,
    IBISAddArgument, IBISResolveIssue, DecisionCreate,
    ConstraintAdd,
)
from neptune_memory.graph import _query, _resolve_id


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


@test("PR18: ProcedureRun propagates constraints via memory:contextScope (not skos:narrower)")
def _():
    from neptune_memory.vocab import MEMORY_CONTEXT_SCOPE, SKOS_NARROWER

    project = json.loads(ScopeCreate(name=f'NM-test-pr18-project-{time.time_ns()}', kind='project'))
    project_id = project['id'].split('/')[-1]
    feature = json.loads(ScopeCreate(name=f'NM-test-pr18-feature-{time.time_ns()}', kind='feature'))
    feature_id = feature['id'].split('/')[-1]
    json.loads(ScopeAddChild(parent=project_id, child=feature_id))

    marker = f"PR18-CONTEXT-SCOPE-MARKER-{time.time_ns()}"
    issue = json.loads(IBISCreateIssue(text="PR18 issue", scope_id=project_id))
    issue_id = issue['id'].split('/')[-1]
    pos = json.loads(IBISAddPosition(text="PR18 pos", addresses=issue_id))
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

    proc_id = _make_procedure(feature_id, title=f"NM-test-pr18-{time.time_ns()}")
    result = json.loads(ProcedureRun(
        procedure_id=proc_id, scope_id=feature_id,
        inputs={'cwd': '/tmp/test'}))
    run_scope_id = result.get('run_scope_id')
    assert run_scope_id, f"No run_scope_id in response: {result}"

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

    proc_id2 = _make_procedure(run_scope_id, title=f"NM-test-pr18-nested-{time.time_ns()}")
    nested_result = json.loads(_decompose(
        procedure_id=proc_id2, scope_id=run_scope_id,
        inputs={'cwd': '/tmp/test'}))
    assert nested_result.get('status') == 'submitted', f"Expected submitted: {nested_result}"

    task_info = json.loads(TaskGet(task_id=nested_result['task_id']))
    task_desc = task_info.get('task', {}).get('description', '') or task_info.get('description', '')
    assert marker in task_desc, \
        (f"Constraint from project scope NOT propagated through memory:contextScope.\n"
         f"  Marker: {marker}\n"
         f"  Task desc (first 500): {task_desc[:500]}")
    print(f"  PR18 PASS: constraint propagated via memory:contextScope (project → feature → run scope)")


if __name__ == "__main__":
    _exit_on_failure()
