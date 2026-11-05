#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Phase 6 integration tests (batch 2): 6.4 ScopeAddMember, 6.5 error, 6.6 DecisionCreate, 6.7 ProcedureCreate."""
import json, os, sys, tempfile
from pathlib import Path
from unittest.mock import patch

_dir = os.path.dirname(os.path.abspath(__file__))
_project = os.path.dirname(_dir)
sys.path.insert(0, _project)

# ── Helpers (same as test_091_audit.py) ───────────────────────────────────

_counts = {"pass": 0, "fail": 0}


def test(name):
    def decorator(fn):
        try:
            fn()
            print(f"  ✓ {name}")
            _counts["pass"] += 1
        except Exception as e:
            import traceback
            print(f"  ✗ {name}: {e}")
            traceback.print_exc()
            _counts["fail"] += 1
    return decorator


def _fresh_audit_env(tmpdir):
    return {
        "NEPTUNE_MEMORY_AUDIT": "1",
        "NEPTUNE_MEMORY_AUDIT_DIR": str(tmpdir), "NEPTUNE_MEMORY_EPISODE_DIR": str(tmpdir),
        "NEPTUNE_GRAPH_ID": os.environ.get("NEPTUNE_GRAPH_ID", "test-graph"),
        "NEPTUNE_MEMORY_AGENT_NAME": "test-agent",
        "NEPTUNE_ANALYTICS_ENDPOINT_URL": os.environ.get(
            "NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:9876"),
    }


def _reset_audit_module():
    import neptune_memory.audit as aud
    import neptune_memory.graph as _graph
    with aud._audit_lock:
        if aud._audit_file:
            try:
                aud._audit_file.close()
            except Exception:
                pass
        aud._audit_file = None
        aud._audit_path_active = None
        aud._audit_seq = 0
    _graph._session_id_cached = _graph._SESSION_UNRESOLVED
    # USI v10.1: no session env var; pin the in-process session.
    _graph.pin_session_id("s-test1234")
    _graph._client = None
    _graph._endpoint = None


def _read_audit_lines(tmpdir):
    import gzip
    lines = []
    d = Path(tmpdir)
    for f in sorted(d.rglob("*.jsonl")):
        lines.extend(f.read_text().strip().splitlines())
    for f in sorted(d.rglob("*.jsonl.gz")):
        with gzip.open(f, "rt") as gz:
            lines.extend(gz.read().strip().splitlines())
    return lines


# ══════════════════════════════════════════════════════════════════════════
# PHASE 6 (batch 2): Decorator Integration — requires graph on port 9876
# ══════════════════════════════════════════════════════════════════════════

_has_graph = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "").startswith("http://localhost")

if _has_graph:
    print("\n── Phase 6 (batch 2): Decorator Integration ──")

    from test.harness import _preamble
    import neptune_memory.server as _server

    @test("6.4 ScopeAddMember: op='ScopeAddMember', req has scope+entity")
    def _():
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _fresh_audit_env(tmpdir)
            with patch.dict(os.environ, env, clear=False):
                _reset_audit_module()
                _preamble()
                # Create a scope and a task to add as member
                scope_r = json.loads(_server.ScopeCreate(
                    name="member-scope", kind="project", echo=False, validate=True))
                scope_id = scope_r["id"]
                task_r = json.loads(_server.TaskCreate(
                    title="member-task", echo=False, validate=True,
                    scope_id=scope_id))
                task_id = task_r["id"]
                # Reset audit to isolate ScopeAddMember entry
                _reset_audit_module()
                _server.ScopeAddMember(
                    scope=scope_id, entity=task_id, echo=False, validate=True)
                lines = _read_audit_lines(
                    Path(tmpdir) / os.environ["NEPTUNE_GRAPH_ID"])
                assert len(lines) >= 1, f"Expected audit lines, got {len(lines)}"
                entry = json.loads(lines[-1])
                assert entry["op"] == "ScopeAddMember"
                assert entry["req"]["scope"] == scope_id
                assert entry["req"]["entity"] == task_id

    @test("6.5 TaskCreate error: GraphError captured in audit (res.error, no err)")
    def _():
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _fresh_audit_env(tmpdir)
            with patch.dict(os.environ, env, clear=False):
                _reset_audit_module()
                _preamble()
                # Trigger GraphError: assign to non-existent entity
                _err_scope = json.loads(_server.ScopeCreate(
                    name="test-scope-batch2-err", kind="project", echo=False, validate=True))
                _server.TaskCreate(
                    title="will-fail", assigned_to="nonexistent/DOES-NOT-EXIST-999",
                    echo=False, validate=True, scope_id=_err_scope["id"])
                lines = _read_audit_lines(
                    Path(tmpdir) / os.environ["NEPTUNE_GRAPH_ID"])
                assert len(lines) >= 1
                entry = json.loads(lines[-1])
                assert entry["op"] == "TaskCreate"
                # GraphError is caught by _handle_graph_errors → returned as JSON
                # so _audited sees a successful return with res containing "error"
                assert "error" in entry.get("res", {}), \
                    f"Expected res.error, got res={entry.get('res')}"
                assert "err" not in entry, \
                    "err field should not be present (GraphError caught by _handle_graph_errors)"

    @test("6.6 DecisionCreate with rationale_issue: req includes rationale_issue")
    def _():
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _fresh_audit_env(tmpdir)
            with patch.dict(os.environ, env, clear=False):
                _reset_audit_module()
                _preamble()
                # Create an issue to use as rationale
                issue_r = json.loads(_server.IBISCreateIssue(
                    text="why this?", echo=False, validate=True))
                issue_id = issue_r["id"]
                # Reset audit to isolate DecisionCreate
                _reset_audit_module()
                _server.DecisionCreate(
                    question="what to do?", answer="this",
                    rationale_issue=issue_id, echo=False, validate=True)
                lines = _read_audit_lines(
                    Path(tmpdir) / os.environ["NEPTUNE_GRAPH_ID"])
                assert len(lines) >= 1
                entry = json.loads(lines[-1])
                assert entry["op"] == "DecisionCreate"
                assert entry["req"]["rationale_issue"] == issue_id

    @test("6.7 ProcedureCreate with body: req has body (redacted if secrets)")
    def _():
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _fresh_audit_env(tmpdir)
            with patch.dict(os.environ, env, clear=False):
                _reset_audit_module()
                _preamble()
                secret_body = "export AWS_SECRET=AKIAIOSFODNN7EXAMPLE_plus_extra_chars"
                _server.ProcedureCreate(
                    title="secret-proc", body=secret_body,
                    echo=False, validate=True)
                lines = _read_audit_lines(
                    Path(tmpdir) / os.environ["NEPTUNE_GRAPH_ID"])
                assert len(lines) >= 1
                entry = json.loads(lines[-1])
                assert entry["op"] == "ProcedureCreate"
                assert "body" in entry["req"]
                # Secret should be redacted
                assert "AKIAIOSFODNN7EXAMPLE" not in entry["req"]["body"]

else:
    print("\n── Phase 6 (batch 2): SKIPPED (no local graph) ──")

# ══════════════════════════════════════════════════════════════════════════
print(f"\n{'═' * 60}")
print(f"  Results: {_counts['pass']} passed, {_counts['fail']} failed")
print(f"{'═' * 60}")
if _counts["fail"]:
    sys.exit(1)
