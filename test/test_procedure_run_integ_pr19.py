# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""PR19: Decision inheritance through memory:contextScope.

One test, one Fargate shard. Requires supervisor.
Split from test_procedure_run_integ_inherit.py for parallelism.
"""

import sys, os, json, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from test.harness import _preamble, test, _exit_on_failure

from neptune_memory.server import (
    ProcedureRun, ProcedureCreate, ScopeCreate,
    TaskGet, _decompose,
    IBISCreateIssue, IBISAddPosition, IBISAddEvidence,
    IBISAddArgument, IBISResolveIssue, DecisionCreate,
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


@test("PR19: Decision inheritance through memory:contextScope")
def _():
    feature = json.loads(ScopeCreate(name=f'NM-test-pr19-{time.time_ns()}', kind='feature'))
    feature_id = feature['id'].split('/')[-1]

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

    proc_id = _make_procedure(feature_id, title=f"NM-test-pr19-{time.time_ns()}")
    result = json.loads(ProcedureRun(
        procedure_id=proc_id, scope_id=feature_id,
        inputs={'cwd': '/tmp/test'}))
    run_scope_id = result.get('run_scope_id')
    assert run_scope_id, f"No run_scope_id: {result}"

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


if __name__ == "__main__":
    _exit_on_failure()
