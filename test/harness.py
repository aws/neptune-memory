# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared test harness for NeptuneMemory.

Provides: server import, clear/preamble, test decorator, namespace constants.
"""
import contextlib, json, os, sys
import atexit
import logging; logging.getLogger("botocore").setLevel(logging.WARNING)

if not os.environ.get("NEPTUNE_GRAPH_ID"):
    print("ERROR: Set NEPTUNE_GRAPH_ID to your test graph. See test/README.md")
    sys.exit(1)

# ── Safety guard: tests MUST run against a local endpoint ─────────────
_project_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _project_dir)
from neptune_memory.graph import _is_local_endpoint
if not _is_local_endpoint():
    _ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    print("FATAL: Tests MUST run against a local Neptune Analytics container.")
    print(f"  NEPTUNE_ANALYTICS_ENDPOINT_URL={_ep!r}")
    print("  Set it to http://localhost:9876 (or similar) before running tests.")
    sys.exit(1)

# Import server and graph modules
import neptune_memory.bootstrap as _bs
from neptune_memory.vocab import *  # noqa: F403 — namespace constants
import neptune_memory.graph as _graph
import neptune_memory.server as _server

# Pull all server names into this module's namespace
for _n in dir(_server):
    if not _n.startswith('__'):
        globals()[_n] = getattr(_server, _n)

# Re-export bootstrap
bs = _bs

# Convenience alias for mutable graph globals (e.g. _gv_cache)
_server_module = _graph

# Graph-specific base IRI (CN-033: discovered from SDK, never reconstructed)
IRI_BASE = _graph._graph_endpoint()
MEMORY_VOCAB = MEMORY  # alias for backward compat

_counts = {"pass": 0, "fail": 0}

def _exit_on_failure():
    if _counts["fail"]:
        print(f"\n  Results: {_counts['pass']} passed, {_counts['fail']} failed")
        sys.stdout.flush()
        sys.stderr.flush()
        # os._exit bypasses atexit handlers and finally blocks to avoid
        # hanging on MCP server threads/connections that don't clean up.
        # sys.exit() raises SystemExit which can be caught, and the MCP
        # subprocess stdin/stdout pipes keep the process alive.
        os._exit(1)

atexit.register(_exit_on_failure)

def _clear():
    """Wipe the entire graph."""
    _server._raw_query("MATCH (n) DETACH DELETE n")

def _clear_dispatch_queue():
    """Clear the local dispatch queue for this test container."""
    from neptune_memory.dispatch import list_pending, unlink_pending, list_active, unlink_active, find_pid, unlink_pid
    for t in list_pending():
        unlink_pending(t)
    for t in list_active():
        unlink_active(t)
        p = find_pid(t)
        if p:
            unlink_pid(t)

def _preamble():
    """Test preamble: clear graph + dispatch queue, re-bootstrap infrastructure."""
    import os, time
    # Ensure a user identity is available for Person attribution tests
    # (Fargate containers may not have USER set)
    if not (os.environ.get("NEPTUNE_MEMORY_USER_LOGIN")
            or os.environ.get("NEPTUNE_MEMORY_USER")
            or os.environ.get("USER")):
        os.environ["NEPTUNE_MEMORY_USER_LOGIN"] = "testuser"
    _clear_dispatch_queue()
    for attempt in range(3):
        try:
            _clear()
            # Reset cached IDs — nodes were deleted by _clear()
            _graph._session_id_cached = _graph._SESSION_UNRESOLVED
            _graph.pin_session_id(None)  # USI v10.1: drop a previous test's pin
            _graph._agent_node_id_cached = None
            _graph._person_node_id_cached = None
            _graph._interaction_seq = 0
            _bs.bootstrap(_server._raw_query)
            return
        except Exception as e:
            # ConflictException is a transient race in the local container
            # during rapid MERGE queries. Retry with backoff.
            is_conflict = (
                "ConflictException" in type(e).__name__
                or "ConflictException" in str(e)
            )
            if is_conflict and attempt < 2:
                time.sleep(1 + attempt)
            else:
                raise

def test(name, preamble=True):
    def decorator(fn):
        try:
            if preamble:
                _preamble()
            fn()
            print(f"  ✓ {name}")
            _counts["pass"] += 1
        except Exception as e:
            print(f"  ✗ {name}: {e}")
            _counts["fail"] += 1
    return decorator

def _assert_ia(entity_id, expect_created=True, expect_provenance=True):
    """Assert IA invariants: full-IRI keys, full-IRI labels, dcterms:created, provenance edge."""
    rows = _server._raw_query("MATCH (n {id: $id}) RETURN keys(n) AS k, labels(n) AS l", {"id": entity_id})
    assert rows, f"Entity {entity_id} not found"
    for k in rows[0]["k"]:
        assert k == "id" or "://" in k, f"Bare property key on {entity_id}: {k}"
    for lbl in rows[0]["l"]:
        assert "://" in lbl, f"Bare node label on {entity_id}: {lbl}"
    if expect_created:
        rows2 = _server._raw_query(f"MATCH (n {{id: $id}}) RETURN n.`{DCTERMS}created` AS c", {"id": entity_id})
        assert rows2[0]["c"] is not None, f"Missing dcterms:created on {entity_id}"
    if expect_provenance:
        edges = _server._raw_query(f"MATCH (n {{id: $id}})-[:`{PROV}wasGeneratedBy`]->(i) RETURN i.id AS iid", {"id": entity_id})
        assert edges, f"Missing prov:wasGeneratedBy on {entity_id}"


def _quick_decision(question="Test constraint source?", answer="Yes"):
    """Create a minimal DecisionRecord and return its ID. For tests needing a Decision."""
    r = json.loads(_server.DecisionRecord(
        question=question, answer=answer,
        human_statement=f"Test decision: {answer}"))
    return r["id"]


# ── Active scope for in-process tool calls ──
# Root IBIS nodes and Decisions go into the caller's active scope; with none,
# the tools return scope_required and write nothing. An agent has its active
# scope in its run directory; a test process has none, so in-process calls get
# this test scope instead. It is MERGEd on first use (after each wipe), so a
# suite that never creates a root node sees no extra scope. Subprocess servers
# and hooks are not affected. test_ibis_scope_placement*.py restore the real
# resolver when they test it.
TEST_ACTIVE_SCOPE = _graph._iri("scope", "S-7e57ac7e0000")
# harness may be imported twice (as harness and as test.harness); keep the
# server's own resolver once, for the tests that exercise it.
if not hasattr(_server, "_real_current_scope_iri"):
    _server._real_current_scope_iri = _server._current_scope_iri


def _test_current_scope_iri():
    _server._raw_query(
        f"MERGE (s:`{MEMORY_WORKSPACE}` {{id: $id}}) "
        f"ON CREATE SET s.`{RDFS}label` = 'test active scope', "
        f"s.`{DCTERMS}created` = datetime($ts)",
        {"id": TEST_ACTIVE_SCOPE, "ts": _graph._now()})
    return TEST_ACTIVE_SCOPE


_server._current_scope_iri = _test_current_scope_iri

# __all__ — export everything including underscore names
def cv(entity_id):
    """Current version of an entity as the public read tools report it
    (ProcedureGet/ResourceGet/ConstraintList/IBISGetIssue ``current_version``).
    Tests that are not ABOUT version tracking read-then-write with this, the
    same way a well-behaved agent does (expected_version is
    mandatory). 0 for an unversioned or nonexistent entity."""
    try:
        rid = _graph._resolve_id(entity_id)
    except Exception:
        return 0
    row = [{"id": rid}]
    _server._annotate_current_version(row)
    return row[0].get("current_version", 0)


@contextlib.contextmanager
def _graph_episodes():
    """Write episodes to the graph for a test that reads them back from it.

    The default NEPTUNE_MEMORY_EPISODE_STORAGE is local (JSONL only), so a
    test that queries the graph for an episode must not depend on the
    caller's environment."""
    saved = os.environ.get("NEPTUNE_MEMORY_EPISODE_STORAGE")
    os.environ["NEPTUNE_MEMORY_EPISODE_STORAGE"] = "graph"
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop("NEPTUNE_MEMORY_EPISODE_STORAGE", None)
        else:
            os.environ["NEPTUNE_MEMORY_EPISODE_STORAGE"] = saved


__all__ = [n for n in list(globals().keys()) if not n.startswith('__')]
