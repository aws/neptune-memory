# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for Decompose() MCP tool.

Requires local container. Tests task creation, submission,
input validation, and prompt content.
"""

import sys, os, json
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from test.harness import _preamble, test, _exit_on_failure

from neptune_memory.server import ProcedureCreate, Decompose, TaskGet, ScopeCreate
from neptune_memory.graph import _query, _resolve_id
from neptune_memory.vocab import DCTERMS_ABSTRACT


def _make_scope():
    scope = json.loads(ScopeCreate(name='NM-test-decompose', kind='feature'))
    return scope['id'].split('/')[-1]


def _make_procedure(scope_id, title="NM-test Procedure", body=None, abstract=None):
    body = body or '# Test\n\nDo something.\n\n## Work\n\n### 1. Step one\n\n- Action A\n\n### 2. Step two\n\n- Action B\n'
    proc = json.loads(ProcedureCreate(title=title, body=body, scope_id=scope_id))
    proc_id = proc['id'].split('/')[-1]
    if abstract:
        proc_iri = _resolve_id(proc_id)
        _query(f'MATCH (p {{id: $pid}}) SET p.`{DCTERMS_ABSTRACT}` = $abs',
               {'pid': proc_iri, 'abs': abstract})
    return proc_id


# ─── Tests ───────────────────────────────────────────────────────────────

@test("DC01: Decompose creates task and submits it")
def _():
    scope_id = _make_scope()
    proc_id = _make_procedure(scope_id)
    result = json.loads(Decompose(procedure_id=proc_id, scope_id=scope_id))
    assert result.get('status') == 'submitted', f"Expected submitted, got {result}"
    assert 'task_id' in result
    task_id = result['task_id'].split('/')[-1]
    task = json.loads(TaskGet(task_id=task_id, mode='brief'))
    t = task.get('task', {})
    assert 'DECOMPOSE' in t.get('title', ''), f"Title: {t.get('title')}"


@test("DC02: Decompose task description contains procedure body")
def _():
    scope_id = _make_scope()
    body = '# MyProc\n\nSpecial body.\n\n## Work\n\n### 1. Create widget\n\n### 2. Test widget\n'
    proc_id = _make_procedure(scope_id, body=body)
    result = json.loads(Decompose(procedure_id=proc_id, scope_id=scope_id))
    task_id = result['task_id'].split('/')[-1]
    task = json.loads(TaskGet(task_id=task_id, mode='full'))
    desc = task.get('task', {}).get('description', '')
    assert 'Create widget' in desc, "Body content missing from description"
    assert 'Test widget' in desc


@test("DC03: Decompose task description contains scope and rules")
def _():
    scope_id = _make_scope()
    proc_id = _make_procedure(scope_id)
    result = json.loads(Decompose(procedure_id=proc_id, scope_id=scope_id))
    task_id = result['task_id'].split('/')[-1]
    task = json.loads(TaskGet(task_id=task_id, mode='full'))
    desc = task.get('task', {}).get('description', '')
    assert scope_id in desc, f"Scope {scope_id} not in description"
    assert 'GATE task' in desc
    assert 'Non-compliance is FAIL' in desc
    assert 'SPIRAL-BACK' in desc


@test("DC04: Decompose rejects missing required parameter")
def _():
    scope_id = _make_scope()
    abstract = 'Do it.\n\nParameters:\n  design_doc    Resource    required    Design\n'
    proc_id = _make_procedure(scope_id, abstract=abstract)
    result = json.loads(Decompose(procedure_id=proc_id, scope_id=scope_id, inputs=json.dumps({})))
    assert 'error' in result, f"Expected error, got {result}"
    assert 'design_doc' in str(result.get('violations', []))


@test("DC05: Decompose rejects unknown parameter")
def _():
    scope_id = _make_scope()
    abstract = 'Do it.\n\nParameters:\n  design_doc    Resource    required    Design\n'
    proc_id = _make_procedure(scope_id, abstract=abstract)
    result = json.loads(Decompose(
        procedure_id=proc_id, scope_id=scope_id,
        inputs=json.dumps({'design_doc': 'R-x', 'bogus': 'bad'})))
    assert 'error' in result
    assert 'bogus' in str(result.get('violations', []))


@test("DC06: Decompose accepts valid required + optional params")
def _():
    scope_id = _make_scope()
    abstract = 'Do it.\n\nParameters:\n  design_doc    Resource    required    Design\n  mode    string    optional    Mode\n'
    proc_id = _make_procedure(scope_id, abstract=abstract)
    result = json.loads(Decompose(
        procedure_id=proc_id, scope_id=scope_id,
        inputs=json.dumps({'design_doc': 'R-v', 'mode': 'fast'})))
    assert result.get('status') == 'submitted', f"Got {result}"


@test("DC07: Decompose accepts required-only (optional omitted)")
def _():
    scope_id = _make_scope()
    abstract = 'Do it.\n\nParameters:\n  design_doc    Resource    required    Design\n  mode    string    optional    Mode\n'
    proc_id = _make_procedure(scope_id, abstract=abstract)
    result = json.loads(Decompose(
        procedure_id=proc_id, scope_id=scope_id,
        inputs=json.dumps({'design_doc': 'R-v'})))
    assert result.get('status') == 'submitted'


@test("DC08: Decompose with inputs shows them in task description")
def _():
    scope_id = _make_scope()
    abstract = 'Do it.\n\nParameters:\n  design_doc    Resource    required    Design\n'
    proc_id = _make_procedure(scope_id, abstract=abstract)
    result = json.loads(Decompose(
        procedure_id=proc_id, scope_id=scope_id,
        inputs=json.dumps({'design_doc': 'R-mydesign99'})))
    task_id = result['task_id'].split('/')[-1]
    task = json.loads(TaskGet(task_id=task_id, mode='full'))
    desc = task.get('task', {}).get('description', '')
    assert 'R-mydesign99' in desc, "Inputs not in description"


@test("DC09: Decompose on non-existent procedure returns error")
def _():
    scope_id = _make_scope()
    result = json.loads(Decompose(procedure_id='PR-nonexistent00', scope_id=scope_id))
    assert 'error' in result or 'not found' in str(result).lower(), f"Got {result}"


@test("DC10: Decompose no-params procedure accepts any inputs (best-effort)")
def _():
    scope_id = _make_scope()
    proc_id = _make_procedure(scope_id)  # no abstract with Parameters section
    result = json.loads(Decompose(
        procedure_id=proc_id, scope_id=scope_id,
        inputs=json.dumps({'anything': 'goes'})))
    assert result.get('status') == 'submitted'


_exit_on_failure()
