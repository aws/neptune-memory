#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""MeaCulpa bootstrap tests: MB-01..MB-04.

The harness preamble clears the graph and runs bootstrap before each test.
"""
import json
import os
import re
import secrets
import sys

_EP = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
if not _EP or not any(h in _EP for h in ("://localhost", "://127.0.0.1", "://[::1]")):
    print(f"FATAL: test_meaculpa_bootstrap.py requires a local endpoint; got {_EP!r}")
    sys.exit(1)
if not os.environ.get("NEPTUNE_GRAPH_ID") or os.environ["NEPTUNE_GRAPH_ID"].startswith("g-"):
    print("FATAL: NEPTUNE_GRAPH_ID must name a local test graph")
    sys.exit(1)
for _k in ("NEPTUNE_MEMORY_SCOPE_ID", "NEPTUNE_MEMORY_SESSION_ID", "NEPTUNE_TASK_ID"):
    os.environ.pop(_k, None)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: E402,F401,F403
import neptune_memory.graph as G  # noqa: E402
import neptune_memory.server as S  # noqa: E402

MEACULPA = f"{MEMORY}MeaCulpa"
MCA_NAME = "__MCA"
_HEX12 = re.compile(r"/scope/S-[0-9a-f]{12}$")

SCHEMES = {
    f"{MEMORY}facet-meaculpa-severity": [
        "S1 Critical", "S2 High", "S3 Medium", "S4 Low", "S5 Informational"],
    f"{MEMORY}facet-meaculpa-failure-mode": [
        "execution slip", "lapse", "wrong model or frame", "violation",
        "metacognitive failure", "fabrication", "sycophancy", "shortcutting", "loop"],
    f"{MEMORY}facet-meaculpa-conditions": [
        "context loss", "steering gap", "conflicting or ambiguous instructions",
        "misleading tool output", "coordination", "environment fault"],
    f"{MEMORY}facet-meaculpa-outcome": [
        "drift", "scope creep", "wrong artifact", "unverified claim shipped",
        "repeat of a corrected mistake"],
}


def q(cypher, params=None):
    return S._raw_query(cypher, params or {})


def _norm(s):
    return re.sub(r"[\s_\-]+", " ", (s or "").strip().lower())


def _scheme_terms(scheme):
    rows = q(f"MATCH (c:`{SKOS_CONCEPT}`)-[:`{SKOS_IN_SCHEME}`]->(s:`{SKOS_CONCEPT_SCHEME}` {{id: $s}}) "
             f"RETURN c.`{SKOS_PREF_LABEL}` AS l", {"s": scheme})
    return sorted(_norm(r["l"]) for r in rows)


def _system_mca():
    rows = q(f"MATCH (s) WHERE s.`{RDFS_LABEL}` = $n RETURN s.id AS id", {"n": MCA_NAME})
    ids = [r["id"] for r in rows if _HEX12.search(r["id"] or "")]
    assert len(ids) == 1, f"expected one 12-hex /__MCA scope after bootstrap, got {rows}"
    return ids[0]


def _snapshot():
    n = q("MATCH (n) RETURN n.id AS id, labels(n) AS l, properties(n) AS p")
    e = q("MATCH (a)-[e]->(b) RETURN a.id AS a, type(e) AS t, b.id AS b")
    nodes = sorted(json.dumps([r["id"], sorted(r["l"]), r["p"]], sort_keys=True, default=str)
                   for r in n)
    edges = sorted(json.dumps([r["a"], r["t"], r["b"]]) for r in e)
    return nodes, edges


@test("MB-01: bootstrap creates the four schemes with their concepts (the design terms)")
def _():
    for scheme, terms in SCHEMES.items():
        got = _scheme_terms(scheme)
        assert got == sorted(_norm(t) for t in terms), f"{scheme}: got {got}"


@test("MB-02: bootstrap creates memory:MeaCulpa rdfs:subClassOf oa:Annotation")
def _():
    rows = q(f"MATCH (c {{id: $c}})-[:`{RDFS_SUB_CLASS_OF}`]->(p {{id: $p}}) RETURN p.id AS p",
             {"c": MEACULPA, "p": OA_ANNOTATION})
    assert rows, "missing memory:MeaCulpa rdfs:subClassOf oa:Annotation"


@test("MB-03: bootstrap creates /__MCA with the same id the tool ensures")
def _():
    boot = _system_mca()
    G.pin_session_id("session/s-" + secrets.token_hex(6))
    fn = getattr(S, "MeaCulpa", None)
    assert fn is not None, "MeaCulpa tool missing from neptune_memory.server"
    r = json.loads(fn(severity="S5", what_went_wrong="MB-03 ensure after bootstrap"))
    assert "error" not in r, r
    assert _system_mca() == boot


@test("MB-04: running bootstrap twice changes nothing")
def _():
    _system_mca()                      # the MeaCulpa additions are present
    before = _snapshot()
    bs.bootstrap(S._raw_query)
    assert _snapshot() == before, "second bootstrap changed the graph"
