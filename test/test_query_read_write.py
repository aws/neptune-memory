# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for _query_read / _query_write separation.

Verifies that:
1. _query_read retries on ConflictException by default
2. _query_write does NOT retry by default
3. Call sites in graph.py and server.py use _query_read/_query_write
   (not _query directly). Scripts under bin/ are not scanned.
4. No _query() calls remain in graph.py or server.py outside the wrappers
5. _vlp_query_read retries on P8 VERTEX_LOOKUP planner crash
"""

import ast
import os
import sys
import unittest
import unittest.mock
from unittest.mock import patch, MagicMock

import pytest

# Ensure neptune_memory is importable
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TestQueryReadWriteSeparation(unittest.TestCase):
    """Verify _query_read/_query_write exist and have correct defaults."""

    def test_query_read_exists(self):
        """_query_read must be a callable in graph.py."""
        from neptune_memory import graph
        self.assertTrue(callable(getattr(graph, '_query_read', None)),
                        "_query_read not found in graph.py")

    def test_query_write_exists(self):
        """_query_write must be a callable in graph.py."""
        from neptune_memory import graph
        self.assertTrue(callable(getattr(graph, '_query_write', None)),
                        "_query_write not found in graph.py")

    def test_query_read_retries_by_default(self):
        """_query_read must forward cypher+params and set retry_on_conflict=True."""
        from neptune_memory import graph
        with patch.object(graph, '_query') as mock_q:
            mock_q.return_value = [{"id": "test"}]
            graph._query_read("MATCH (n {id: $id}) RETURN n", {"id": "x"})
            mock_q.assert_called_once()
            args, kwargs = mock_q.call_args
            self.assertEqual(args, ("MATCH (n {id: $id}) RETURN n", {"id": "x"}))
            self.assertIn('retry_on_conflict', kwargs)
            self.assertTrue(kwargs['retry_on_conflict'],
                            "_query_read must set retry_on_conflict=True")

    def test_query_write_no_retry_by_default(self):
        """_query_write must forward cypher+params and set retry_on_conflict=False."""
        from neptune_memory import graph
        with patch.object(graph, '_query') as mock_q:
            mock_q.return_value = [{"id": "test"}]
            graph._query_write("MERGE (n {id: $id}) RETURN n", {"id": "y"})
            mock_q.assert_called_once()
            args, kwargs = mock_q.call_args
            self.assertEqual(args, ("MERGE (n {id: $id}) RETURN n", {"id": "y"}))
            self.assertIn('retry_on_conflict', kwargs)
            self.assertFalse(kwargs['retry_on_conflict'],
                             "_query_write must not set retry_on_conflict=True")

    def test_query_write_allows_explicit_retry(self):
        """_query_write must allow retry_on_conflict=True for CAS patterns."""
        from neptune_memory import graph
        with patch.object(graph, '_query') as mock_q:
            mock_q.return_value = [{"id": "test"}]
            graph._query_write("MATCH (n)-[old]->() DELETE old CREATE ...",
                               retry_on_conflict=True)
            _, kwargs = mock_q.call_args
            self.assertTrue(kwargs.get('retry_on_conflict'),
                            "_query_write must forward retry_on_conflict=True")


class TestNoDirectQueryCalls(unittest.TestCase):
    """AST check: no caller outside the wrappers should call _query() directly."""

    def _get_direct_query_calls(self, filepath):
        """Find _query() calls that aren't inside _query_read/_query_write/_raw_query."""
        with open(filepath) as f:
            tree = ast.parse(f.read())

        violations = []
        wrapper_funcs = {'_query_read', '_query_write', '_vlp_query_read',
                         '_query', '_raw_query', 'execute'}

        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                func_name = node.name
                if func_name in wrapper_funcs:
                    continue  # Skip the wrappers themselves
                # Check for _query() calls inside this function
                for child in ast.walk(node):
                    if isinstance(child, ast.Call):
                        callee = child.func
                        if isinstance(callee, ast.Name) and callee.id == '_query':
                            violations.append(
                                f"{func_name}() calls _query() directly "
                                f"(line {child.lineno})")
                        elif isinstance(callee, ast.Attribute) and callee.attr == '_query':
                            violations.append(
                                f"{func_name}() calls _query() directly "
                                f"(line {child.lineno})")
        return violations

    def test_graph_py_no_direct_query(self):
        """graph.py: no function outside wrappers should call _query() directly."""
        graph_py = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "neptune_memory", "graph.py")
        violations = self._get_direct_query_calls(graph_py)
        self.assertEqual(violations, [],
                         f"Direct _query() calls found in graph.py:\n" +
                         "\n".join(f"  - {v}" for v in violations))

    def test_server_py_no_direct_query(self):
        """server.py: no function outside wrappers should call _query() directly."""
        server_py = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "neptune_memory", "server.py")
        violations = self._get_direct_query_calls(server_py)
        self.assertEqual(violations, [],
                         f"Direct _query() calls found in server.py:\n" +
                         "\n".join(f"  - {v}" for v in violations))


class TestVLPQueryRead(unittest.TestCase):
    """Tests for _vlp_query_read — targeted retry on VERTEX_LOOKUP planner crash."""

    def test_vlp_query_read_exists(self):
        """_vlp_query_read must be a callable in graph.py."""
        from neptune_memory import graph
        self.assertTrue(callable(getattr(graph, '_vlp_query_read', None)),
                        "_vlp_query_read not found in graph.py")

    def test_is_vlp_planner_crash_detects_internal_server_error(self):
        """_is_vlp_planner_crash matches InternalServerException + 'Operation terminated'."""
        from neptune_memory.graph import _is_vlp_planner_crash

        # Simulate botocore InternalServerException
        class FakeException(Exception):
            def __init__(self):
                self.response = {
                    'Error': {
                        'Code': 'InternalServerException',
                        'Message': 'Operation terminated (internal error)'
                    }
                }
                super().__init__("Operation terminated (internal error)")

        self.assertTrue(_is_vlp_planner_crash(FakeException()))

    def test_is_vlp_planner_crash_rejects_conflict(self):
        """_is_vlp_planner_crash does NOT match ConflictException."""
        from neptune_memory.graph import _is_vlp_planner_crash

        class FakeConflict(Exception):
            def __init__(self):
                self.response = {
                    'Error': {
                        'Code': 'ConflictException',
                        'Message': 'Operation failed due to conflicting concurrent operations'
                    }
                }
                super().__init__("conflict")

        self.assertFalse(_is_vlp_planner_crash(FakeConflict()))

    def test_is_vlp_planner_crash_rejects_other_internal_error(self):
        """_is_vlp_planner_crash does NOT match InternalServerException with different message."""
        from neptune_memory.graph import _is_vlp_planner_crash

        class FakeOtherInternal(Exception):
            def __init__(self):
                self.response = {
                    'Error': {
                        'Code': 'InternalServerException',
                        'Message': 'Out of memory'
                    }
                }
                super().__init__("Out of memory")

        self.assertFalse(_is_vlp_planner_crash(FakeOtherInternal()))

    @unittest.mock.patch('neptune_memory.graph._query')
    @unittest.mock.patch('time.sleep')
    def test_vlp_query_read_retries_on_planner_crash(self, mock_sleep, mock_query):
        """_vlp_query_read retries up to 4 times on VERTEX_LOOKUP planner crash."""
        from neptune_memory.graph import _vlp_query_read

        # First three calls: planner crash. Fourth call: success.
        crash = Exception("Operation terminated (internal error)")
        crash.response = {
            'Error': {
                'Code': 'InternalServerException',
                'Message': 'Operation terminated (internal error)'
            }
        }
        mock_query.side_effect = [crash, crash, crash, [{"sid": "scope/S-123"}]]

        result = _vlp_query_read("MATCH (n)-[*0..10]->(s) RETURN n", {})
        self.assertEqual(result, [{"sid": "scope/S-123"}])
        # _query called 4 times: crash, crash, crash, success
        self.assertEqual(mock_query.call_count, 4)
        # sleep called three times (before each retry) with exponential backoff
        self.assertEqual(mock_sleep.call_count, 3)
        mock_sleep.assert_has_calls([
            unittest.mock.call(2),   # attempt 0: 2 * 2^0 = 2s
            unittest.mock.call(4),   # attempt 1: 2 * 2^1 = 4s
            unittest.mock.call(8),   # attempt 2: 2 * 2^2 = 8s
        ])

    @unittest.mock.patch('neptune_memory.graph._query')
    @unittest.mock.patch('time.sleep')
    def test_vlp_query_read_exhaustion_reraises(self, mock_sleep, mock_query):
        """_vlp_query_read re-raises after 4 failed attempts."""
        from neptune_memory.graph import _vlp_query_read

        crash = Exception("Operation terminated (internal error)")
        crash.response = {
            'Error': {
                'Code': 'InternalServerException',
                'Message': 'Operation terminated (internal error)'
            }
        }
        mock_query.side_effect = [crash, crash, crash, crash]

        with self.assertRaises(Exception) as ctx:
            _vlp_query_read("MATCH (n)-[*0..10]->(s) RETURN n", {})
        self.assertIn("Operation terminated", str(ctx.exception))
        self.assertEqual(mock_query.call_count, 4)
        self.assertEqual(mock_sleep.call_count, 3)  # no sleep after final attempt
        mock_sleep.assert_has_calls([
            unittest.mock.call(2),   # attempt 0: 2 * 2^0 = 2s
            unittest.mock.call(4),   # attempt 1: 2 * 2^1 = 4s
            unittest.mock.call(8),   # attempt 2: 2 * 2^2 = 8s
        ])

    def test_is_vlp_planner_crash_fallback_no_response(self):
        """_is_vlp_planner_crash fallback: class name + string match."""
        from neptune_memory.graph import _is_vlp_planner_crash

        # No .response attribute — uses class name + string fallback
        class InternalServerException(Exception):
            pass

        e = InternalServerException("Operation terminated (internal error)")
        self.assertTrue(_is_vlp_planner_crash(e))

        # Wrong class name
        e2 = Exception("Operation terminated (internal error)")
        self.assertFalse(_is_vlp_planner_crash(e2))

        # Right class name, wrong message
        e3 = InternalServerException("Out of memory")
        self.assertFalse(_is_vlp_planner_crash(e3))

    @unittest.mock.patch('neptune_memory.graph._query')
    def test_vlp_query_read_does_not_retry_oom(self, mock_query):
        """_vlp_query_read does NOT retry on non-VLP InternalServerException."""
        from neptune_memory.graph import _vlp_query_read

        oom = Exception("Out of memory")
        oom.response = {
            'Error': {
                'Code': 'InternalServerException',
                'Message': 'Out of memory'
            }
        }
        mock_query.side_effect = oom

        with self.assertRaises(Exception) as ctx:
            _vlp_query_read("MATCH (n)-[*0..10]->(s) RETURN n", {})
        self.assertIn("Out of memory", str(ctx.exception))
        self.assertEqual(mock_query.call_count, 1)


class TestCypherBatchBuild(unittest.TestCase):
    """Unit tests for CypherBatch.build() — no graph connection needed."""

    def test_build_empty(self):
        """Empty batch returns empty query."""
        from neptune_memory.graph import CypherBatch
        batch = CypherBatch()
        cypher, params = batch.build()
        self.assertEqual(cypher, "")
        self.assertEqual(params, {})

    def test_build_single_statement(self):
        """Single statement — no WITH joiner."""
        from neptune_memory.graph import CypherBatch
        batch = CypherBatch()
        batch.add("CREATE (n {id: $id})", {"id": "test"})
        cypher, params = batch.build()
        self.assertIn("CREATE", cypher)
        self.assertNotIn("WITH 1 AS _", cypher)

    def test_build_multiple_statements(self):
        """Multiple statements joined with WITH 1 AS _."""
        from neptune_memory.graph import CypherBatch
        batch = CypherBatch()
        batch.add("CREATE (a {id: $id})", {"id": "a"})
        batch.add("CREATE (b {id: $id})", {"id": "b"})
        cypher, _ = batch.build()
        self.assertIn("WITH 1 AS _", cypher)

    def test_build_trailing_with_gets_terminal_return(self):
        """When _last_is_with is True, build() appends RETURN 1 AS _batch_ok.

        Root cause of silent Episode creation failure: embed_deferred
        ends with 'WITH success AS _embed_ok'. Neptune rejects queries
        ending with WITH. build() must append a terminal RETURN.
        """
        from neptune_memory.graph import CypherBatch
        batch = CypherBatch()
        batch.add("CREATE (n {id: $id})", {"id": "test"})
        # Simulate what embed_deferred does
        batch.add("MATCH (n {id: $nid}) WITH n RETURN 1", {"nid": "test"})
        batch._last_is_with = True  # embed_deferred sets this
        cypher, _ = batch.build()
        self.assertTrue(cypher.rstrip().endswith("RETURN 1 AS _batch_ok"),
                        f"Expected terminal RETURN, got: ...{cypher[-60:]}")

    def test_build_no_terminal_return_when_not_needed(self):
        """Normal statements (no trailing WITH) don't get extra RETURN."""
        from neptune_memory.graph import CypherBatch
        batch = CypherBatch()
        batch.add("CREATE (n {id: $id})", {"id": "test"})
        cypher, _ = batch.build()
        self.assertNotIn("_batch_ok", cypher)

    def test_add_resets_last_is_with(self):
        """add() after embed_deferred resets _last_is_with — no spurious RETURN."""
        from neptune_memory.graph import CypherBatch
        batch = CypherBatch()
        batch._last_is_with = True  # as if embed_deferred ran
        batch.add("CREATE (n {id: $id})", {"id": "test"})  # resets flag
        cypher, _ = batch.build()
        self.assertNotIn("_batch_ok", cypher)


_TEST_ENDPOINT = "https://g-test.example"


class TestPublicReadAPI(unittest.TestCase):
    """read_query runs read-only queries; resolve_id is the public _resolve_id."""

    WRITES = [
        "CREATE (n {id: $id})",
        "MATCH (n {id: $id}) SET n.x = 1",
        "MERGE (n {id: $id}) RETURN n",
        "MATCH (n {id: $id}) DETACH DELETE n",
        "MATCH (n {id: $id}) REMOVE n.x",
        "match (n {id: $id}) set n.x = 1",
        "MATCH (n) WITH n LIMIT 1 SET n.x = 1 RETURN n",
        "CALL neptune.algo.vectors.upsert('x', [0.1])",
        "MATCH (n) RETURN n UNION MATCH (m) CREATE (k) RETURN k",
    ]
    READS = [
        "MATCH (n {id: $id}) RETURN n.`http://purl.org/dc/terms/created` AS created",
        "MATCH (n) WHERE n.title = 'CREATE SET DELETE' RETURN n",  # string literal
        "MATCH (n) // SET n.x = 1\nRETURN n",                         # line comment
        "MATCH (n) /* MERGE (m) */ RETURN n",                         # block comment
        "MATCH (n:`http://example.org/vocab#Set`) RETURN n",          # backticked name
        "MATCH (n) WHERE n.set = $create RETURN n.created AS settings",  # property / param
        "MATCH (n) RETURN count(n) AS created",
    ]

    def test_refuses_mutating_clauses_before_sending(self):
        from neptune_memory import graph
        for cypher in self.WRITES:
            with self.subTest(cypher=cypher), patch.object(graph, "_query_read") as q:
                with self.assertRaises(graph.GraphError) as ctx:
                    graph.read_query(cypher)
                self.assertIn("read_query refuses", str(ctx.exception))
                q.assert_not_called()

    def test_runs_reads_and_returns_plain_rows(self):
        from neptune_memory import graph
        for cypher in self.READS:
            with self.subTest(cypher=cypher), patch.object(graph, "_query_read") as q:
                q.return_value = [{"created": 1}]
                self.assertEqual(graph.read_query(cypher, {"id": "x"}), [{"created": 1}])
                q.assert_called_once_with(cypher, {"id": "x"})

    def test_read_query_goes_through_the_version_checked_read(self):
        # The schema-version check and conflict retry come from _query_read.
        from neptune_memory import graph
        with patch.object(graph, "_query", return_value=[]) as q:
            graph.read_query("MATCH (n) RETURN n")
            self.assertTrue(q.call_args.kwargs.get("retry_on_conflict"))

    def test_resolve_id_returns_this_graphs_iri(self):
        from neptune_memory import graph
        with patch.object(graph, "_graph_endpoint", return_value=_TEST_ENDPOINT):
            self.assertEqual(graph.resolve_id("task/T-0000abcd"),
                             f"{_TEST_ENDPOINT}/task/T-0000abcd")
            self.assertEqual(graph.resolve_id("CN-0000abcd"),
                             f"{_TEST_ENDPOINT}/constraint/CN-0000abcd")
            full = f"{_TEST_ENDPOINT}/decision/D-0000abcd"
            self.assertEqual(graph.resolve_id(full), full)
            with self.assertRaises(graph.GraphError):
                graph.resolve_id("nonsense/zzz")


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
