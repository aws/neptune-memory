# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""ProcedureRun schema & graph validation tests — NO Bedrock, NO supervisor.

PR06-PR07, PR11-PR12, PR14-PR17: scope correctness, Cypher syntax, idempotency,
label filtering, ia_schema validation, deterministic IDs. These run against a
local Neptune container only — no supervisor, no Bedrock decomposition.
Split from test_procedure_run_integ.py for Fargate parallelism.
"""

import sys, os, json, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from test.harness import _preamble, test, _exit_on_failure

from neptune_memory.server import (
    ProcedureCreate, ScopeCreate, TaskList, _decompose,
    _ensure_execution_root, _ensure_execution_partition,
    ScopeAddMember, EpisodeCreate,
)
from neptune_memory.graph import _query, _resolve_id, _validate_edge, _iri
from neptune_memory.vocab import (
    MEMORY_TASK, DCTERMS_IS_PART_OF, DCTERMS_REQUIRES, MEMORY_STATUS,
    MEMORY_WORKSPACE, RDFS_LABEL, DCTERMS_SUBJECT,
    SKOS_CONCEPT, IBIS_ISSUE, MEMORY_FEATURE, DCTERMS_TITLE,
    SKOS_NARROWER,
)
import neptune_memory.ia_schema as ia_schema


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


@test("PR06: _decompose creates task in correct scope")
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


@test("PR11: __execution root is idempotent")
def _():
    """Multiple calls to _ensure_execution_root return the same ID."""
    id1 = _ensure_execution_root()
    id2 = _ensure_execution_root()
    assert id1 == id2, f"Not idempotent: {id1} != {id2}"
    print(f"  PR11 PASS: _ensure_execution_root idempotent (id={id1})")


@test("PR12: __execution partition is idempotent", preamble=False)
def _():
    """Multiple calls to _ensure_execution_partition return the same ID."""
    id1 = _ensure_execution_partition("2099-01")
    id2 = _ensure_execution_partition("2099-01")
    assert id1 == id2, f"Not idempotent: {id1} != {id2}"
    print(f"  PR12 PASS: _ensure_execution_partition idempotent (id={id1})")


@test("PR14: _ensure_execution_root returns deterministic ID on fresh graph")
def _():
    """On a fresh graph, the root gets a deterministic ID and Workspace label."""
    root_id = _ensure_execution_root()
    root_id2 = _ensure_execution_root()
    assert root_id == root_id2, f"Not idempotent: {root_id} vs {root_id2}"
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
    from neptune_memory.vocab import MEMORY_TASK as TASK_LABEL
    decoy_id = _iri("task", "T-decoy-exec")
    _query(
        f"MERGE (n:`{TASK_LABEL}` {{id: $id}}) "
        f"SET n.`{RDFS_LABEL}` = '__execution' "
        f"RETURN n.id AS id",
        {"id": decoy_id})
    root_id = _ensure_execution_root()
    resolved = _resolve_id(root_id)
    assert resolved != decoy_id, f"Label filter failed: returned decoy task {decoy_id}"
    rows = _query(f"MATCH (s {{id: $id}}) RETURN labels(s) AS labels", {"id": resolved})
    assert MEMORY_WORKSPACE in rows[0]["labels"], f"Not a workspace: {rows[0]['labels']}"
    _query(f"MATCH (n {{id: $id}}) DETACH DELETE n", {"id": decoy_id})
    print(f"  PR15 PASS: decoy task not returned, got workspace {root_id}")


@test("PR16: ia_schema DCTERMS_SUBJECT rejects scope targets after contextScope migration")
def _():
    """dcterms:subject validation allows Concept/Issue but rejects Scope types."""
    from neptune_memory.vocab import MEMORY_CONTEXT_SCOPE, MEMORY_EPISODE

    domain, range_ = ia_schema.EDGE_SCHEMA[DCTERMS_SUBJECT]
    assert domain is None, f"Expected unconstrained domain, got {domain}"
    assert range_ is not None, f"Expected constrained range, got None"
    assert MEMORY_FEATURE not in range_, f"Feature should NOT be in dcterms:subject targets"
    assert SKOS_CONCEPT in range_, f"SKOS_CONCEPT not in allowed targets"
    assert IBIS_ISSUE in range_, f"IBIS_ISSUE not in allowed targets"
    assert MEMORY_EPISODE not in range_, f"Episode should NOT be an allowed target"

    ctx_domain, ctx_range = ia_schema.EDGE_SCHEMA[MEMORY_CONTEXT_SCOPE]
    assert ctx_domain is not None, "memory:contextScope should have constrained domain"
    assert ctx_range is not None, "memory:contextScope should have constrained range"
    assert MEMORY_FEATURE in ctx_domain, f"Feature not in contextScope domain: {ctx_domain}"
    assert MEMORY_FEATURE in ctx_range, f"Feature not in contextScope range: {ctx_range}"

    scope = json.loads(ScopeCreate(name='NM-test-subject-target', kind='feature'))
    scope_iri = scope['id']
    target_scope = json.loads(ScopeCreate(name='NM-test-subject-dest', kind='feature'))
    errors = _validate_edge(scope_iri, DCTERMS_SUBJECT, target_scope['id'])
    assert errors, f"dcterms:subject to Scope should be rejected"
    errors = _validate_edge(scope_iri, MEMORY_CONTEXT_SCOPE, target_scope['id'])
    assert not errors, f"Valid memory:contextScope edge rejected: {errors}"
    print(f"  PR16 PASS: DCTERMS_SUBJECT excludes scopes, MEMORY_CONTEXT_SCOPE validated Scope→Scope")


@test("PR17: _ensure_execution_partition uses deterministic ID pattern")
def _():
    """Partition for a specific month gets deterministic ID."""
    part_id = _ensure_execution_partition("2077-03")
    part_id2 = _ensure_execution_partition("2077-03")
    assert part_id == part_id2, f"Not idempotent: {part_id} vs {part_id2}"
    iri = _resolve_id(part_id)
    rows = _query(f"MATCH (s {{id: $id}}) RETURN labels(s) AS labels, s.`{RDFS_LABEL}` AS name",
                  {"id": iri})
    assert rows, f"Partition not found: {iri}"
    assert MEMORY_WORKSPACE in rows[0]["labels"], f"Missing Workspace label"
    assert rows[0]["name"] == "__execution/2077-03", f"Wrong label: {rows[0]['name']}"
    root_id = _ensure_execution_root()
    root_iri = _resolve_id(root_id)
    edges = _query(
        f"MATCH (p {{id: $pid}})-[:`{SKOS_NARROWER}`]->(c {{id: $cid}}) RETURN c.id AS cid",
        {"pid": root_iri, "cid": iri})
    assert edges, f"No narrower edge from root {root_id} to partition {part_id}"
    print(f"  PR17 PASS: partition {part_id} under root, label=__execution/2077-03")


if __name__ == "__main__":
    _exit_on_failure()
