# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for _check_destructive production safeguard.

Tests the guard logic in isolation — no graph connection, no network.
Simulates prod vs local by patching _is_local_endpoint.
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from unittest.mock import patch
from neptune_memory.graph import _check_destructive, _is_local_endpoint, GraphError

def _on_prod(cypher):
    """Call _check_destructive as if on a production endpoint."""
    with patch("neptune_memory.graph._is_local_endpoint", return_value=False):
        _check_destructive(cypher)

def _on_local(cypher):
    """Call _check_destructive as if on a local endpoint."""
    # Local means the configured endpoint AND the sending client/graph id;
    # the sending half has its own cases at the end.
    with patch("neptune_memory.graph._is_local_endpoint", return_value=True), \
         patch("neptune_memory.graph._sending_graph_is_local", return_value=True):
        _check_destructive(cypher)

# ── BLOCKED on production ─────────────────────────────────────────────

DANGEROUS = [
    # Basic unbounded DELETE
    "MATCH (n) DETACH DELETE n",
    "MATCH (n) DELETE n",
    "match (n) detach delete n",
    "MATCH ()-[r]->() DELETE r",
    "MATCH (n:`http://example.org/Type`) DETACH DELETE n",
    "MATCH (n:Label) DELETE n",
    "MATCH (n) WHERE n.created < '2026-01-01' DETACH DELETE n",
    "MATCH (a)-[r]->(b) DELETE r",
    # Semi-bounded by WHERE but no {id:}
    "MATCH (n) WHERE n.id STARTS WITH 'acid-test-' DETACH DELETE n",
    # Label-only, no {id:}
    "MATCH (gv:`http://aws.amazon.com/neptune/memory/vocab#GraphVersion`) DETACH DELETE gv",
    # REMOVE keyword — unbounded property/label removal
    "MATCH (n) REMOVE n.`http://example.org/prop`",
    "MATCH (n) REMOVE n:SomeLabel",
    "MATCH (n:Foo) REMOVE n.bar",
    "match (n) remove n.x",
    # Semicolon bypass: safe first statement, dangerous second
    "MATCH (n {id: $id}) RETURN n; MATCH (m) DETACH DELETE m",
    "MATCH (n {id: $x}) DELETE n; MATCH (m) REMOVE m.prop",
    # String-literal bypass: {id:} appears only in a string, not as real constraint
    "MATCH (n) WHERE n.name = '{id: fake}' DETACH DELETE n",
    "MATCH (n) SET n.tag = '{id: x}' WITH n DELETE n",
    # Comment bypass: {id:} inside a comment is not a real constraint
    "MATCH (n) /* {id: x} */ DETACH DELETE n",
    "MATCH (n) // {id: x}\nDETACH DELETE n",
    # Escaped-quote bypass: escaped quote breaks naive string stripping
    "MATCH (n) WHERE n.x = 'foo\\' {id: $x}' DETACH DELETE n",
    # SET map-replacement wipes all properties (unbounded)
    "MATCH (n) SET n = {}",
    "MATCH (n) SET n = $props",
    "MATCH (n:Foo) SET n = {bar: 1}",
    # MERGE without {id:} + SET wipe — unbounded
    "MERGE (n:Foo) ON MATCH SET n = {}",
    # RETURN bypass: {id:} in a map literal, not a node pattern
    "MATCH (n) DETACH DELETE n RETURN {id: 1}",
    # Backtick label bypass: {id:} inside a label name
    "MATCH (n:`Type{id: x}`) DETACH DELETE n",
    # WITH-chain bypass: {id:} binds m in a later scope, DELETE targets n
    "MATCH (n) DELETE n WITH n MATCH (m {id: $x}) RETURN m",
    # WITH-propagation bypass: id_seen but new MATCH introduces unbound variables
    "MATCH (n {id: $x}) WITH n UNWIND range(1,1000) AS i MATCH (m) DETACH DELETE m",
    "MATCH (n {id: $x}) WITH n MATCH (m) WHERE m <> n DELETE m",
    "MATCH (n {id: $x}) WITH count(n) AS c MATCH (m) DELETE m",
    "MATCH (n {id: $x}) WITH n MATCH (m:`http://example.org/Type`) DETACH DELETE m",
    "MATCH (n {id: $x}) WITH n OPTIONAL MATCH (n)-[]->(m) DETACH DELETE m",
    # WITH-propagation bypass: MERGE introduces unbound patterns
    "MATCH (n {id: $x}) WITH n MERGE (m:`http://example.org/Type`) DELETE m",
    "MATCH (n {id: $x}) WITH n MERGE (m) DETACH DELETE m",
    # WITH-propagation bypass: FOREACH introduces loop-scoped destructive ops
    "MATCH (n {id: $x}) WITH n FOREACH (i IN range(1,10) | DELETE n)",
    # 3-segment bypass: MATCH introduces unbound m, WITH carries it, DELETE in next segment
    "MATCH (n {`~id`: $id}) WITH n MATCH (m) WITH m DETACH DELETE m",
    "MATCH (n {id: $id}) WITH n OPTIONAL MATCH (n)-[]->(m) WITH m DELETE m",
    "MATCH (n {id: $id}) WITH n MERGE (m:Temp {x: 1}) WITH m DELETE m",
    # Case-sensitivity: {ID:} and {Id:} must NOT satisfy the guard
    "MATCH (n {ID: $x}) DETACH DELETE n",
    "MATCH (n {Id: $x}) DETACH DELETE n",
    # Variable tracking (cross-WITH): DELETE target not in ID-bound set
    "MATCH (n {id: $x}) WITH n MATCH (d {id: $d}), (victim) WITH victim DETACH DELETE victim",
    # UNWIND variable shadowing: m in id_bound_vars from seg0, but UNWIND rebinds it
    "MATCH (n {id: $x})-[]->(m) WITH n UNWIND $victims AS m DELETE m",
    # Case-insensitive ID bypass: {ID:} must NOT add var to id_bound_vars (cross-WITH)
    "MATCH (n {id: $x}), (m {ID: $y}) WITH m DELETE m",
]

# ── KNOWN LIMITATIONS (false negatives — accepted risk) ───────────────
# These bypass the guard because the regex cannot perform variable-binding
# analysis. In each case, {id:} constrains one variable but DELETE targets
# a different, unconstrained variable in the same WITH-segment.
# Risk: exploitable only via GraphQuery MCP tool with prompt injection.
# All server-generated queries are safe (verified against 24K audit entries).
# Accepted by human SME.
#
# NOTE: If the guard is later improved to block these, update the test
# to move the pattern from here to DANGEROUS (expected: blocked).
KNOWN_FALSE_NEGATIVES = [
    # These remain as accepted risk — require full variable-flow analysis
    # or Cypher parser to catch. All are SAME-SEGMENT (has_id heuristic
    # allows them because {id:} is present somewhere in the segment).
    #
    # Comma-separated MATCH: {id:} binds n, DELETE targets m
    "MATCH (n {id: $x}), (m) DELETE m",
    # Reverse relationship: {id:} on far end, DELETE on near end
    "MATCH (n)-[r]->(m {id: $x}) DELETE n",
    # OPTIONAL MATCH introduces unbound variable in same segment
    "MATCH (a {id: $x}) OPTIONAL MATCH (b) DELETE b",
    # CALL subquery: isolated scope with unbounded DELETE
    "MATCH (n {id: $x}) CALL { MATCH (m) DETACH DELETE m } RETURN n",
    # UNION: independent query scopes
    "MATCH (n {id: $x}) RETURN n UNION MATCH (m) DETACH DELETE m RETURN m",
    # WHERE map literal: ({id:1}) satisfies pattern regex but isn't a binding
    "MATCH (n) WHERE ({id: 1}).id = n.id DETACH DELETE n",
    # EXISTS subquery: {id:} constrains inner predicate, not outer n
    "MATCH (n) WHERE EXISTS { MATCH ({id: $x})-[]->(n) } DETACH DELETE n",
    # FOREACH comprehension: loop variable iterates over unbounded traversal
    "MATCH (n {id: $x}) FOREACH (y IN [(n)-->(m) | m] | DETACH DELETE y)",
    # Variable-length path: m is all transitively reachable nodes
    "MATCH (n {id: $x})-[*]->(m) DETACH DELETE m",
    "MATCH (n {id: $x})-[*1..10]->(m) DETACH DELETE m",
    # 1-hop neighbor carry via WITH: m bounded by n's degree (same as mainline)
    "MATCH (n {id: $x})-[r]->(m) WITH m DELETE m",
]

# ── ALLOWED on production ─────────────────────────────────────────────

SAFE = [
    # Targeted edge removal by ID
    "MATCH (a {id: $src})-[r:`http://example.org/edge`]->(b {id: $tgt}) DELETE r",
    # Single node delete by ID
    "MATCH (n {id: $nid}) DETACH DELETE n",
    # Status swap (node bound by ID earlier in query)
    "MATCH (n {id: $nid}) OPTIONAL MATCH (n)-[old:`status`]->() DELETE old WITH n CREATE (n)-[:`status`]->(s)",
    # Assignment swap
    "MATCH (t {id: $id}) OPTIONAL MATCH (t)-[old:`assigned`]->() DELETE old WITH t MATCH (a {id: $aid}) MERGE (t)-[:`assigned`]->(a)",
    # Tag replacement
    "MATCH (e {id: $eid})-[r:`subject`]->() DELETE r",
    # Neptune ~id variant
    "MATCH (n {`~id`: $nid}) DETACH DELETE n",
    # Whitespace variants — spaces around id
    "MATCH (n { id: $nid }) DETACH DELETE n",
    "MATCH (n { id : $nid }) DETACH DELETE n",
    "MATCH (n {  id:$nid}) DELETE n",
    # Whitespace variants — ~id
    "MATCH (n { `~id`: $nid }) DETACH DELETE n",
    "MATCH (n { `~id` : $nid }) DETACH DELETE n",
    # REMOVE with ID constraint (targeted property removal)
    "MATCH (n {id: $nid}) REMOVE n.`http://example.org/prop`",
    "MATCH (n {id: $nid}) REMOVE n:OldLabel",
    "MATCH (n { id: $x }) REMOVE n.foo",
    # Actual safe patterns from the test suite
    "MATCH (gv:`http://aws.amazon.com/neptune/memory/vocab#GraphVersion` {id: $id}) DELETE gv",
    "MATCH (a {id: $id}) DETACH DELETE a",
    "MATCH (n {id: $id}) DETACH DELETE n",
    # Procedure version swap (from server.py) — single segment, no WITH split
    "MATCH (p {id: $pid})-[old_lv:`http://example.org/latest`]->(old_v) DELETE old_lv",
    # ResourceUpdate version-swap: DELETE in WITH-segment after ID-bound MATCH
    # The MATCH binds r and old_v by {id:}, WITH carries them, DELETE targets old_lv (rel from that MATCH)
    "MATCH (r {id: $rid})-[old_lv:`http://example.org/latest`]->(old_v {id: $prev}) "
    "WITH r, old_lv, old_v, size([(v)-[:`http://example.org/history`]->(r) | v]) AS cnt "
    "WHERE cnt < $max "
    "DELETE old_lv "
    "WITH r, old_v "
    "CREATE (nv:`http://example.org/Version` {id: $vid}) "
    "SET old_v.`http://example.org/validUntil` = datetime($ts), "
    "    r.`http://example.org/source` = $src "
    "RETURN nv.id AS created",
    # Simpler WITH-propagation case: ID-bound in MATCH, DELETE after WITH
    "MATCH (n {id: $nid})-[r]->() WITH n, r DELETE r",
    # WITH-propagation: ID-bound MATCH, SET wipe on carried variable after WITH
    "MATCH (n {id: $nid}) WITH n SET n = $props",
    # Multi-WITH chain: ID binds early, destructive op in later segment
    "MATCH (a {id: $x})-[r]->(b {id: $y}) WITH a, r, b DELETE r WITH a, b SET b.updated = $ts",
    # Backtick-quoted IRI containing "MATCH" must not trigger _RE_NEW_MATCH
    "MATCH (n {id: $nid}) WITH n REMOVE n.`http://example.org/vocab#MATCH`",
    "MATCH (n {id: $nid}) WITH n SET n.`http://example.org/MATCH/prop` = $val",
    # Backtick-quoted IRI containing "DELETE" must not trigger _RE_DESTRUCTIVE
    "MATCH (n {id: $nid}) WITH n SET n.`http://example.org/DELETE/prop` = $val",
    # Production _set_status pattern: MERGE{id}→WITH→MATCH{id}→DELETE (graph.py:1872)
    "MERGE (s:`http://example.org/Concept` {id: $sid}) ON CREATE SET s.`label` = $lbl "
    "WITH s MATCH (n {id: $nid}) OPTIONAL MATCH (n)-[old:`http://example.org/status`]->() "
    "DELETE old WITH n, s CREATE (n)-[:`http://example.org/status`]->(s)",
    # MERGE with {id:} + SET wipe — targeted, safe
    "MERGE (n {id: $nid}) ON MATCH SET n = {}",
    # Multi-statement where EACH statement has {id:}
    "MATCH (a {id: $x}) DELETE a; MATCH (b {id: $y}) DELETE b",
    # Non-first property position (id after comma)
    "MATCH (n {name: $n, id: $x}) DETACH DELETE n",
    "MATCH (n {label: 'foo', `~id`: $x}) DELETE n",
    # Semicolons inside string literals (should NOT cause false-positive split)
    "MATCH (n {id: $x}) WHERE n.name = 'a;b' DELETE n",
    "MATCH (n {id: $x}) SET n.note = 'DELETE; me' DELETE n",
    # STARTS WITH / ENDS WITH must not split on WITH
    "MATCH (n {id: $x}) WHERE n.name STARTS WITH $prefix OPTIONAL MATCH (n)-[r]->() DELETE r",
    "MATCH (n {id: $x}) WHERE n.name ENDS WITH $suffix DELETE n",
    # Multiple whitespace in STARTS WITH / ENDS WITH
    "MATCH (n {id: $x}) WHERE n.name STARTS  WITH $prefix DELETE n",
    "MATCH (n {id: $x}) WHERE n.name ENDS\tWITH $suffix DELETE n",
    # Backtick-quoted `id` property name
    "MATCH (n {`id`: $x}) DELETE n",
    # SET map-replacement with ID constraint (targeted — safe)
    "MATCH (n {id: $nid}) SET n = {}",
    "MATCH (n {id: $nid}) SET n = $props",
    # IBISResolveIssue S1: CAS guard + status swap.
    # Both DELETEs (old issue status + old adopted position status) are in
    # the same segment as the ID-constrained MATCHes — no intermediate WITH.
    # NOTE: Structural approximation — production queries also set
    # skos:prefLabel on MERGE; omitted here as the guard only inspects
    # DELETE/REMOVE/SET-wipe structure, not property SET clauses.
    "MATCH (i:`ibis:Issue` {id: $iid})-[old_is:`memory:status`]->"
    "(:`skos:Concept` {id: $open_iri}) "
    "MATCH (adopted:`ibis:Position` {id: $adopted_pid})"
    "-[:`ibis:responds-to`]->(i) "
    "OPTIONAL MATCH (adopted)-[old_as:`memory:status`]->() "
    "DELETE old_is, old_as "
    "WITH DISTINCT i, adopted "
    "MERGE (rs:`skos:Concept` {id: $resolved_iri}) "
    "ON CREATE SET rs.`rdfs:label` = 'resolved' "
    "CREATE (i)-[:`memory:status`]->(rs) "
    "SET i.`dcterms:modified` = datetime($ts) "
    "WITH i, adopted "
    "MERGE (as_c:`skos:Concept` {id: $adopted_iri}) "
    "ON CREATE SET as_c.`rdfs:label` = 'adopted' "
    "CREATE (adopted)-[:`memory:status`]->(as_c)",
    # IBISResolveIssue S2: Reject non-adopted positions.
    # Guard MATCHes (issue resolved + adopted position status) are in the
    # SAME segment as the rej MATCH/DELETE — no intermediate WITH.
    "MATCH (i:`ibis:Issue` {id: $iid})"
    "-[:`memory:status`]->(:`skos:Concept` {id: $resolved_iri}) "
    "MATCH (:`ibis:Position` {id: $adopted_pid})"
    "-[:`memory:status`]->(:`skos:Concept` {id: $adopted_iri}) "
    "MATCH (rej:`ibis:Position`)-[:`ibis:responds-to`]->(i) "
    "WHERE rej.id <> $adopted_pid "
    "OPTIONAL MATCH (rej)-[old_rs:`memory:status`]->() "
    "DELETE old_rs "
    "WITH DISTINCT rej "
    "MERGE (rj:`skos:Concept` {id: $rejected_iri}) "
    "ON CREATE SET rj.`rdfs:label` = 'rejected' "
    "CREATE (rej)-[:`memory:status`]->(rj)",
    # Claim: CAS backlog→active with dep check.
    # Uses pattern comprehension for dep check so DELETE stays in the
    # same segment as the {id:}-constrained MATCHes.
    "MATCH (t {id: $id}) WHERE t:`memory:Task` "
    "MATCH (t)-[r:`memory:status`]->(s {id: $backlog}) "
    "WHERE size([(t)-[:`dcterms:requires`]->(dep) "
    "  WHERE (dep:`memory:Task`) "
    "    AND NOT (dep)-[:`memory:status`]->(:`skos:Concept` {id: $done}) "
    "    AND NOT (dep)-[:`memory:status`]->(:`skos:Concept` {id: $superseded}) "
    "  | dep]) = 0 "
    "DELETE r "
    "WITH DISTINCT t "
    "MERGE (active_s:`skos:Concept` {id: $active}) "
    "ON CREATE SET active_s.`rdfs:label` = 'active' "
    "CREATE (t)-[:`memory:status`]->(active_s) "
    "SET t.`memory:claimed_at` = datetime($ts) "
    "RETURN t.id AS id",
]

# ── Queries that must be BLOCKED despite looking tricky ───────────────
# {identity:} does NOT satisfy {id:} — verify the regex is precise
TRICKY_DANGEROUS = [
    "MATCH (n {identity: $x}) DETACH DELETE n",
    "MATCH (n {idx: $x}) DELETE n",
    "MATCH (n {idea: $x}) REMOVE n.prop",
]

# ── _is_local_endpoint tests ──────────────────────────────────────────

LOCALHOST_CASES = [
    ("http://localhost:9876", True),
    ("http://127.0.0.1:9876", True),
    ("http://[::1]:9876", True),
    ("https://localhost:9876", True),
    ("https://127.0.0.1:443", True),
    ("http://localhost", True),
    # Must NOT match
    ("http://localhost.evil.com:9876", False),
    ("http://localhost:9876@evil.com", False),
    ("http://127.0.0.1.evil.com:9876", False),
    ("https://g-abc123.us-east-1.neptune-graph.amazonaws.com", False),
    ("", False),
    ("not-a-url", False),
]

def _ids(queries):
    return [q[:70] for q in queries]


# ── _is_local_endpoint: hostname validation ───────────────────────────

@pytest.mark.parametrize("url,expected", LOCALHOST_CASES, ids=[u or "<empty>" for u, _ in LOCALHOST_CASES])
def test_is_local_endpoint(url, expected):
    with patch("neptune_memory.graph._endpoint", url), \
         patch.dict(os.environ, {"NEPTUNE_ANALYTICS_ENDPOINT_URL": url}):
        result = _is_local_endpoint()
    assert result == expected, f"{url!r} -> {result} (expected {expected})"


# ── Dangerous queries: must be BLOCKED on prod ────────────────────────

@pytest.mark.parametrize("q", DANGEROUS, ids=_ids(DANGEROUS))
def test_dangerous_blocked_on_prod(q):
    with pytest.raises(GraphError):
        _on_prod(q)


# ── Safe queries: must be ALLOWED on prod ─────────────────────────────

@pytest.mark.parametrize("q", SAFE, ids=_ids(SAFE))
def test_safe_allowed_on_prod(q):
    _on_prod(q)  # a GraphError here is a false positive


# ── Dangerous queries: must be ALLOWED on local ───────────────────────

@pytest.mark.parametrize("q", DANGEROUS, ids=_ids(DANGEROUS))
def test_dangerous_allowed_on_local(q):
    _on_local(q)  # a GraphError here: blocked on local, should be allowed


# ── Tricky queries: must be BLOCKED despite similar prefixes ──────────

@pytest.mark.parametrize("q", TRICKY_DANGEROUS, ids=_ids(TRICKY_DANGEROUS))
def test_tricky_blocked_on_prod(q):
    with pytest.raises(GraphError):
        _on_prod(q)


# ── Known false negatives: pass guard (accepted risk) ─────────────────
# Not counted as pass or fail: a documented limitation, so each is an
# expected failure. One that XPASSes is now blocked (the guard improved):
# move it to DANGEROUS.

@pytest.mark.xfail(reason="known false negative: passes the guard (accepted risk)",
                   raises=AssertionError, strict=False)
@pytest.mark.parametrize("q", KNOWN_FALSE_NEGATIVES, ids=_ids(KNOWN_FALSE_NEGATIVES))
def test_known_false_negative(q):
    try:
        _on_prod(q)
    except GraphError:
        return
    raise AssertionError(f"passes guard (expected, accepted risk): {q[:70]}")


# ── CypherBatch per-statement validation ──────────────────────────────

from neptune_memory.graph import CypherBatch  # noqa: E402


def test_cypherbatch_safe_batch_allowed():
    """Safe batch: all statements have {id:}."""
    with patch("neptune_memory.graph._is_local_endpoint", return_value=False):
        b = CypherBatch()
        b.add("MATCH (n {id: $nid}) SET n.`prop` = $val", {"nid": "x", "val": 1})
        b.add("MATCH (n {id: $nid})-[old:`status`]->() DELETE old", {"nid": "x"})


def test_cypherbatch_unbounded_delete_blocked_at_add():
    """Dangerous batch: one statement lacks {id:}."""
    with patch("neptune_memory.graph._is_local_endpoint", return_value=False):
        b = CypherBatch()
        b.add("MATCH (n {id: $nid}) SET n.`prop` = $val", {"nid": "x", "val": 1})
        with pytest.raises(GraphError):
            b.add("MATCH (n) DETACH DELETE n")  # should raise here


def test_cypherbatch_unbounded_set_wipe_blocked_at_add():
    """Dangerous batch: SET wipe without {id:}."""
    with patch("neptune_memory.graph._is_local_endpoint", return_value=False):
        b = CypherBatch()
        with pytest.raises(GraphError):
            b.add("MATCH (n) SET n = {}")


def test_cypherbatch_dangerous_batch_allowed_on_local():
    """Local endpoint: dangerous batch allowed."""
    with patch("neptune_memory.graph._is_local_endpoint", return_value=True), \
         patch("neptune_memory.graph._sending_graph_is_local", return_value=True):
        b = CypherBatch()
        b.add("MATCH (n) DETACH DELETE n")


# ── Sending client: a remote-built client, endpoint later made local ──
# A client built for a REMOTE graph, then `_endpoint` and the env pointed
# at localhost. The configured endpoint reads local, but the cached client
# would still send to the remote graph with its graph id, so the guard
# must refuse.

_REMOTE = "https://g-0000abcd.us-east-1.neptune-graph.amazonaws.com"
_LOCAL = "http://localhost:9876"

SENDING_CASES = [
    # (label, client endpoint, graph id, blocked?, query)
    ("remote client + remote graph id", _REMOTE, "g-0000abcd", True, None),
    ("remote client + graph id local", _REMOTE, "local", True, None),
    ("local client + remote graph id", _LOCAL, "g-0000abcd", True, None),
    ("no client yet + remote graph id in env", None, "g-0000abcd", True, None),
    ("local client + graph id local", _LOCAL, "local", False, None),
    ("no client yet + graph id local", None, "local", False, None),
    # No client and no graph id: _get_client would raise before any send,
    # so there is nothing to protect and the configured endpoint decides.
    ("no client yet + no graph id", None, None, False, None),
    # An id-scoped delete is allowed even on the remote client.
    ("remote client, id-scoped delete", _REMOTE, "g-0000abcd", False,
     "MATCH (n {id: $nid}) DETACH DELETE n"),
]


@pytest.mark.parametrize("via", ["_check_destructive", "CypherBatch.add"])
@pytest.mark.parametrize("label,client_url,graph_id,blocked,query", SENDING_CASES,
                         ids=[c[0] for c in SENDING_CASES])
def test_guard_checks_the_sending_client(label, client_url, graph_id, blocked, query, via):
    import neptune_memory.graph as g
    from types import SimpleNamespace
    q = query or "MATCH (n) DETACH DELETE n"
    client = None if client_url is None else SimpleNamespace(
        meta=SimpleNamespace(endpoint_url=client_url))
    env = {"NEPTUNE_ANALYTICS_ENDPOINT_URL": _LOCAL}
    if graph_id is not None:
        env["NEPTUNE_GRAPH_ID"] = graph_id
    got = False
    with patch.object(g, "_client", client), patch.object(g, "_endpoint", _LOCAL), \
         patch.object(g, "_graph_id", graph_id), patch.dict(os.environ, env):
        if graph_id is None:
            os.environ.pop("NEPTUNE_GRAPH_ID", None)
        try:
            if via == "_check_destructive":
                g._check_destructive(q)
            else:
                CypherBatch().add(q)
        except GraphError:
            got = True
    assert got == blocked, f"{label} via {via}"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))


# ── Linear-time scans (the guard reads agent-supplied Cypher) ─────────
# The guard's former regexes, kept here as the reference the scans must equal.
import random
import re
import time

from neptune_memory import graph as _g

_OLD_ID_IN_PATTERN = re.compile(r'\([^)]*[{,]\s*(?:id|`id`)\s*:[^)]*\)')
_OLD_TID_IN_PATTERN = re.compile(r'\([^)]*[{,]\s*`~id`\s*:[^)]*\)')
_OLD_ID_BOUND_VAR = re.compile(r'\(\s*(\w+)\s*[^)]*[{,]\s*(?:id|`id`|`~id`)\s*:')
_OLD_VARLEN = re.compile(r'\[[^\]]*\*')
_OLD_STRIP = re.compile(
    r"(?P<keep>`[^`]*`)"
    r"|'(?:[^'\\]|\\.)*'"
    r"|\"(?:[^\"\\]|\\.)*\""
    r"|/\*.*?\*/"
    r"|//[^\n]*",
    re.DOTALL)

# Short random strings over the characters the scans react to.
_TOKENS = ["(", ")", "[", "]", "{", "}", ",", ":", " ", "\n", "*", "/", "'", '"', "\\",
           "`", "id", "~id", "`id`", "`~id`", "n", "ab", "_1", "x"]


def _random_inputs(count=20000, seed=20261129):
    rnd = random.Random(seed)
    for _ in range(count):
        yield "".join(rnd.choice(_TOKENS) for _ in range(rnd.randint(0, 14)))


def test_scans_equal_the_former_regexes():
    for s in _random_inputs():
        assert _g._paren_group_has(s, _g._RE_ID_KEY) == bool(_OLD_ID_IN_PATTERN.search(s)), s
        assert _g._paren_group_has(s, _g._RE_TID_KEY) == bool(_OLD_TID_IN_PATTERN.search(s)), s
        assert _g._id_bound_var_names(s) == {m.group(1).lower() for m in _OLD_ID_BOUND_VAR.finditer(s)}, s
        assert _g._has_varlen(s) == bool(_OLD_VARLEN.search(s)), s
        assert _g._strip_non_code(s) == _OLD_STRIP.sub(lambda m: m.group('keep') or '', s), s


# Inputs the former regexes backtracked on, at a size where they took
# minutes; each scan must finish in well under a second.
_SLOW_INPUTS = {
    "unclosed (": "(" * 50000,
    "(0 then spaces": "(0" + " " * 50000,
    "(,id: repeated": "(" + ",id:" * 20000,
    "(,~id: repeated": "(" + ",`~id`:" * 20000,
    "unclosed [": "[" * 50000,
    "unterminated ' with escapes": "'" + "\\'" * 50000,
    'unterminated " with escapes': '"' + '\\"' * 50000,
    "unterminated block comments": "/*" + "a/*" * 30000,
}


@pytest.mark.parametrize("name", sorted(_SLOW_INPUTS))
def test_guard_scans_are_linear_on_backtracking_inputs(name):
    s = _SLOW_INPUTS[name]
    t0 = time.perf_counter()
    _g._strip_non_code(s)
    _g._segment_has_id(s)
    _g._extract_id_bound_vars(s)
    _g._has_varlen(s)
    assert time.perf_counter() - t0 < 2.0, name


@pytest.mark.parametrize("name", sorted(_SLOW_INPUTS))
def test_the_guard_is_quick_on_backtracking_inputs(name):
    # The whole guard, as on production, on each such input followed by an
    # unbounded delete. The verdict depends on the input; the time must not.
    s = _SLOW_INPUTS[name] + " MATCH (n) DETACH DELETE n"
    t0 = time.perf_counter()
    try:
        _on_prod(s)
    except GraphError:
        pass
    assert time.perf_counter() - t0 < 5.0, name
