# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""GraphQuery mutation auditing.

Unit tests — no graph required. _raw_query is patched so the tests exercise
only the audit wiring in server.GraphQuery.
"""
import gzip, json, os, sys, tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import neptune_memory.audit as aud  # noqa: E402
import neptune_memory.graph as _graph  # noqa: E402
import neptune_memory.server as srv  # noqa: E402


def _reset():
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


def _lines(d):
    out = []
    for f in sorted(Path(d).rglob("*.jsonl")):
        out += [json.loads(x) for x in f.read_text().splitlines() if x.strip()]
    for f in sorted(Path(d).rglob("*.jsonl.gz")):
        with gzip.open(f, "rt") as g:
            out += [json.loads(x) for x in g.read().splitlines() if x.strip()]
    return [e for e in out if e.get("op") == "GraphQuery"]


@pytest.fixture(autouse=True)
def _no_real_graph():
    """PRODUCTION SAFETY: these tests must never reach any Neptune graph.
    Any client creation fails the test unless a test installs a fake
    client explicitly (remote_graph). The endpoint is forced to an
    unreachable loopback port and NEPTUNE_TASK_ID is removed so session
    lookup cannot attempt a session→task link write."""
    def _forbidden(*a, **k):
        raise AssertionError("test attempted to create a real graph client")
    saved_task = os.environ.pop("NEPTUNE_TASK_ID", None)
    with patch.dict(os.environ, {
            "NEPTUNE_GRAPH_ID": "test-graph",
            "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://127.0.0.1:9"}), \
         patch.object(_graph, "_get_client", side_effect=_forbidden), \
         patch.object(_graph, "_endpoint", "http://127.0.0.1:9"):
        # _endpoint is pinned so _jsonld's @base does not trigger client
        # discovery; without it these tests only passed when an earlier
        # test in the same process had already cached the endpoint.
        _graph._client = None
        yield
    if saved_task is not None:
        os.environ["NEPTUNE_TASK_ID"] = saved_task


@pytest.fixture
def audit_dir():
    with tempfile.TemporaryDirectory() as d:
        env = {"NEPTUNE_MEMORY_AUDIT": "1", "NEPTUNE_MEMORY_AUDIT_DIR": d,
               "NEPTUNE_GRAPH_ID": "test-graph",
               "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://127.0.0.1:9",
               "NEPTUNE_MEMORY_AGENT_NAME": "test-agent",
               "NEPTUNE_MEMORY_AGENT_IRI": "actor/AG-test0001"}
        with patch.dict(os.environ, env):
            _reset()
            # USI v10.1: no session env var; pin it in-process.
            _graph.pin_session_id("session/s-9a0d1700")
            yield d
            _graph.pin_session_id(None)
            _reset()


def _flush():
    with aud._audit_lock:
        if aud._audit_file:
            aud._audit_file.flush()


def test_write_query_is_audited(audit_dir):
    cy = "MATCH (t {id: $id}) SET t.`x` = $v RETURN t.id AS id"
    with patch.object(srv, "_raw_query", return_value=[{"id": "task/T-1"}]):
        srv.GraphQuery(cypher=cy, params={"id": "task/T-1", "v": 1})
    _flush()
    entries = _lines(audit_dir)
    assert len(entries) == 1
    e = entries[0]
    assert e["req"]["cypher"] == cy
    assert e["req"]["params"] == {"id": "task/T-1", "v": 1}
    assert e["res"]["count"] == 1
    assert e["session"].endswith("session/s-9a0d1700")
    assert e["agent_iri"] == "actor/AG-test0001"
    assert e["caller"] == "test-agent"
    assert e["cwd"]


def test_read_only_query_not_audited(audit_dir):
    with patch.object(srv, "_raw_query", return_value=[{"n": 1}]):
        srv.GraphQuery(cypher="MATCH (n) RETURN count(n) AS n")
    _flush()
    assert _lines(audit_dir) == []


def test_failed_write_is_audited_with_error(audit_dir):
    with patch.object(srv, "_raw_query",
                      side_effect=srv.GraphError("guard rejected")):
        out = srv.GraphQuery(cypher="MATCH (n) DETACH DELETE n")
    assert "error" in json.loads(out)
    _flush()
    entries = _lines(audit_dir)
    assert len(entries) == 1
    assert "guard rejected" in entries[0]["err"]
    assert "res" not in entries[0]


def test_kill_switch_disables_audit(audit_dir):
    with patch.dict(os.environ, {"NEPTUNE_MEMORY_AUDIT": "0"}), \
         patch.object(srv, "_raw_query", return_value=[]):
        srv.GraphQuery(cypher="CREATE (n:`http://example.org/X`) RETURN n")
    _flush()
    assert _lines(audit_dir) == []


def test_large_result_truncated(audit_dir):
    rows = [{"i": i} for i in range(srv._GRAPHQUERY_AUDIT_MAX_ROWS + 10)]
    with patch.object(srv, "_raw_query", return_value=rows):
        out = json.loads(srv.GraphQuery(cypher="MERGE (n {id: 'x'}) RETURN n"))
    assert out["count"] == len(rows)  # caller still gets everything
    _flush()
    e = _lines(audit_dir)[0]
    assert e["res"]["rows_truncated"] is True
    assert len(e["res"]["results"]) == srv._GRAPHQUERY_AUDIT_MAX_ROWS


@pytest.mark.parametrize("cy,expect", [
    ("MATCH (n) RETURN n", False),
    ("match (n) where n.created > $t return n.id", False),
    ("MATCH (n) SET n.a = 1", True),
    ("merge (n {id:$i})", True),
    ("MATCH (n {id:$i}) DETACH DELETE n", True),
    ("MATCH (n {id:$i}) REMOVE n:Foo", True),
    ("CALL neptune.algo.foo()", True),
    ("UNWIND $r AS r CREATE (n {id: r})", True),
    (None, True),
])
def test_mutation_detection(cy, expect):
    assert srv._cypher_may_write(cy) is expect


# ── Real guard path: only the network client is faked ──────

class _FakePayload:
    def __init__(self, rows):
        self._b = json.dumps({"results": rows}).encode()

    def read(self):
        return self._b


class _FakeClient:
    """Stands in for the boto3 neptune-graph client; records calls."""
    class exceptions:
        class AccessDeniedException(Exception):
            pass

    def __init__(self, rows=None):
        self.calls = []
        self._rows = rows or []

    def execute_query(self, **kw):
        self.calls.append(kw)
        return {"payload": _FakePayload(self._rows)}


@pytest.fixture
def remote_graph():
    """Make _raw_query behave as against a non-local endpoint so the real
    destructive-mutation guard runs, without any network access."""
    client = _FakeClient(rows=[{"id": "task/T-1"}])
    with patch.object(_graph, "_is_local_endpoint", return_value=False), \
         patch.object(_graph, "_get_client", return_value=(client, "test-graph")):
        yield client


def test_real_guard_rejection_is_audited_and_never_sent(audit_dir, remote_graph):
    out = json.loads(srv.GraphQuery(cypher="MATCH (n) DETACH DELETE n"))
    assert "error" in out, out
    assert remote_graph.calls == [], "guard must run before the query is sent"
    _flush()
    entries = _lines(audit_dir)
    assert len(entries) == 1
    assert entries[0]["err"], entries[0]
    assert entries[0]["req"]["cypher"] == "MATCH (n) DETACH DELETE n"


def test_real_keyed_write_passes_guard_and_is_audited(audit_dir, remote_graph):
    cy = "MATCH (t {id: $id}) SET t.`http://example.org/p` = 1 RETURN t.id AS id"
    out = json.loads(srv.GraphQuery(cypher=cy, params={"id": "task/T-1"}))
    assert out["count"] == 1
    assert len(remote_graph.calls) == 1
    _flush()
    e = _lines(audit_dir)[0]
    assert e["res"]["count"] == 1 and "err" not in e


# ── Redaction, robustness, size cap ──────────────────────────────────────

_SECRET = "AKIA" + "QWERTYEXAMPLE000"  # matches the AWS access-key detector


def test_params_secrets_are_redacted(audit_dir):
    with patch.object(srv, "_raw_query", return_value=[]):
        srv.GraphQuery(cypher="MATCH (n {id: $id}) SET n.k = $k",
                       params={"id": "x", "k": _SECRET, "nested": {"v": [_SECRET]}})
    _flush()
    raw = json.dumps(_lines(audit_dir)[0])
    assert _SECRET not in raw
    assert "REDACTED" in raw


def test_redaction_failure_fails_closed(audit_dir):
    with patch.object(aud, "_redact_req", side_effect=RuntimeError("boom")), \
         patch.object(srv, "_raw_query", return_value=[]):
        srv.GraphQuery(cypher="CREATE (n) RETURN n", params={"k": _SECRET})
    _flush()
    e = _lines(audit_dir)[0]
    assert e["req"]["_redaction_failed"] is True
    assert _SECRET not in json.dumps(e)


def test_audit_failure_does_not_break_successful_write(audit_dir):
    with patch.object(srv, "audit_write", side_effect=RuntimeError("disk")), \
         patch.object(srv, "_raw_query", return_value=[{"id": "a"}]):
        out = json.loads(srv.GraphQuery(cypher="CREATE (n {id:'a'}) RETURN n.id AS id"))
    assert out["count"] == 1 and "error" not in out


def test_audit_failure_preserves_original_graph_error(audit_dir):
    with patch.object(srv, "audit_write", side_effect=RuntimeError("disk")), \
         patch.object(srv, "_raw_query", side_effect=srv.GraphError("guard rejected")):
        out = json.loads(srv.GraphQuery(cypher="MATCH (n) DELETE n"))
    assert "guard rejected" in out["error"]


def test_oversized_fields_are_capped(audit_dir):
    big = "x" * (srv._GRAPHQUERY_AUDIT_MAX_BYTES + 1000)
    rows = [{"blob": big}]
    with patch.object(srv, "_raw_query", return_value=rows):
        srv.GraphQuery(cypher=f"CREATE (n {{b: '{big}'}}) RETURN n",
                       params={"b": big})
    _flush()
    e = _lines(audit_dir)[0]
    for field in (e["req"]["cypher"], e["req"]["params"], e["res"]["results"]):
        assert isinstance(field, dict) and field["truncated"] is True
        assert len(field["head"]) == srv._GRAPHQUERY_AUDIT_MAX_BYTES
    line_len = len(json.dumps(e))
    assert line_len < 4 * srv._GRAPHQUERY_AUDIT_MAX_BYTES, line_len


# ── Review-finding regressions ──────────────────────────

def test_short_top_level_secret_is_redacted(audit_dir):
    # The AWS access-key fixture is exactly 20 chars — the old `> 20` gate
    # let it through as a top-level string.
    assert len(_SECRET) <= 20
    aud.audit_write("TestOp", {"token": _SECRET}, None)
    _flush()
    raw = "".join(f.read_text() for f in Path(audit_dir).rglob("*.jsonl"))
    assert _SECRET not in raw
    assert "REDACTED" in raw


def test_audit_context_never_calls_get_session_id(tmp_path, monkeypatch):
    """The audit context helper must not itself trigger _get_session_id()
    (which writes a session→task link for workers). Note: the _telemetry
    decorator and audit file naming already resolve the session for every
    tool call, so this guards only the helper added in this change.
    Uncached, it reads the cwd's state file, never the env."""
    from neptune_memory.session_identity import write_session_file
    write_session_file(tmp_path, "session/s-c7c70001")
    monkeypatch.chdir(tmp_path)
    with patch.dict(os.environ, {"NEPTUNE_TASK_ID": "task/T-x",
                                 # stray legacy env var: must be ignored
                                 "NEPTUNE_MEMORY_SESSION_ID": "session/s-e0e00005"}), \
         patch.object(_graph, "_session_id_cached", None), \
         patch.object(_graph, "_get_session_id",
                      side_effect=AssertionError("context triggered _get_session_id")):
        ctx = srv._graphquery_audit_context()
    assert ctx["session"] == "s-c7c70001"
    with patch.object(_graph, "_session_id_cached", "https://x/session/s-cached"), \
         patch.object(_graph, "_get_session_id",
                      side_effect=AssertionError("context triggered _get_session_id")):
        assert srv._graphquery_audit_context()["session"].endswith("s-cached")


def test_audit_disabled_skips_context_gathering(audit_dir):
    with patch.dict(os.environ, {"NEPTUNE_MEMORY_AUDIT": "0"}), \
         patch.object(srv, "_graphquery_audit_context",
                      side_effect=AssertionError("context gathered while disabled")), \
         patch.object(srv, "_raw_query", return_value=[]):
        out = json.loads(srv.GraphQuery(cypher="CREATE (n) RETURN n"))
    assert "error" not in out


def test_context_gathered_after_guard(audit_dir, remote_graph):
    order = []
    real_check = _graph._check_destructive

    def check(c):
        order.append("guard")
        return real_check(c)

    def ctx():
        order.append("context")
        return {}

    with patch.object(_graph, "_check_destructive", side_effect=check), \
         patch.object(srv, "_graphquery_audit_context", side_effect=ctx):
        srv.GraphQuery(cypher="MATCH (n) DETACH DELETE n")
    assert order == ["guard", "context"], order
