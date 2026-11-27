#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Phase 6 integration tests (batch 2): 6.4 ScopeAddMember, 6.5 error, 6.6 DecisionCreate, 6.7 ProcedureCreate."""
import json, os, sys, tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

_dir = os.path.dirname(os.path.abspath(__file__))
_project = os.path.dirname(_dir)

# ── Helpers (same as test_091_audit.py) ───────────────────────────────────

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

_LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")
_GRAPH_ATTRS = ("_client", "_endpoint", "_graph_id", "_session_id_cached",
                "_session_pinned", "_agent_node_id_cached", "_person_node_id_cached",
                "_interaction_seq")
_AUDIT_ATTRS = ("_audit_file", "_audit_path_active", "_audit_seq")

_preamble = _server = None   # bound by graph_env


@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """Require a local graph, import the harness, restore shared state after.

    The script skipped Phase 6 without a local endpoint; a pytest case must
    not pass vacuously, so a non-local target fails. os.environ, sys.path and
    the graph/audit module caches the cases change are restored afterwards:
    another file may share the pytest process.
    """
    global _preamble, _server
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep.startswith("http://localhost"):
        pytest.fail(f"_batch2_tests.py requires a local endpoint; got {ep!r}", pytrace=False)
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid or gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)
    saved_env = os.environ.copy()
    saved_path = list(sys.path)
    if _project not in sys.path:
        sys.path.insert(0, _project)
    if _dir not in sys.path:
        sys.path.insert(0, _dir)
    import neptune_memory.graph as G
    import neptune_memory.audit as aud
    saved_g = {a: getattr(G, a) for a in _GRAPH_ATTRS if hasattr(G, a)}
    saved_aud = {a: getattr(aud, a) for a in _AUDIT_ATTRS}
    import harness
    import neptune_memory.server as server
    _preamble, _server = harness._preamble, server
    print("\n── Phase 6 (batch 2): Decorator Integration ──")
    try:
        yield
    finally:
        with aud._audit_lock:
            if aud._audit_file and aud._audit_file is not saved_aud["_audit_file"]:
                try:
                    aud._audit_file.close()
                except Exception:
                    pass
            for a, v in saved_aud.items():
                setattr(aud, a, v)
        G.pin_session_id(saved_g.get("_session_pinned"))
        for a, v in saved_g.items():
            setattr(G, a, v)
        os.environ.clear()
        os.environ.update(saved_env)
        sys.path[:] = saved_path


def test_6_4_scope_add_member_audit():
    """6.4 ScopeAddMember: op='ScopeAddMember', req has scope+entity"""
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


def test_6_5_task_create_graph_error_audit():
    """6.5 TaskCreate error: GraphError captured in audit (res.error, no err)"""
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


def test_6_6_decision_create_rationale_issue_audit():
    """6.6 DecisionCreate with rationale_issue: req includes rationale_issue"""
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


def test_6_7_procedure_create_body_redacted_audit():
    """6.7 ProcedureCreate with body: req has body (redacted if secrets)"""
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


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
