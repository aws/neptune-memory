# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for ProcedureRun() — core pipeline & input validation.

PR01-PR05: decompose, dict/string inputs, validation rejection, no-param.
Requires local container + running supervisor.
Split from test_procedure_run_integ.py for Fargate parallelism.
"""

import sys, os, json, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from test.harness import _preamble, test, _exit_on_failure

from neptune_memory.server import (
    ProcedureRun, ProcedureCreate, ScopeCreate, _decompose,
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
    assert 'error' not in result, \
        f"ProcedureRun failed (supervisor running?): {result}"
    root_tasks = result.get('root_tasks') or result.get('dag_root_tasks', [])
    assert len(root_tasks) >= 1, \
        f"Expected at least 1 root task from 2-step procedure: {result}"
    print(f"  PR01 PASS: decompose succeeded, {len(root_tasks)} root task(s) submitted")


@test("PR02: ProcedureRun accepts dict inputs and completes")
def _():
    scope_id = _make_scope()
    proc_id = _make_procedure(scope_id)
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
    result = json.loads(_decompose(
        procedure_id=proc_id,
        scope_id=scope_id,
    ))
    assert 'violations' not in result and 'validation' not in json.dumps(result).lower(), \
        f"Should not fail validation: {result}"
    assert result.get('status') == 'submitted', \
        f"No-param procedure failed: {result}"
    print("  PR05 PASS: no-param procedure decomposed successfully")


if __name__ == "__main__":
    _exit_on_failure()
