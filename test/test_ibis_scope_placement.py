# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""IBIS scope placement on create.

Graph-free: the graph reads are replaced by a small in-memory fake, and the
writes (_store_jsonld, _store_edge, _set_status) are recorded, so the rules
are checked without a Neptune container:

  explicit  - scope_id (str or list) is the whole set; each id must be a scope
  inherited - ALL scopes of the anchor(s); isPartOf targets that are not
              scopes (Session, Task, Episode) are never copied
  current   - root node, or an anchor without scopes: the caller's active scope
  none      - scope_required error and NOTHING is written

The graph-backed counterpart (real _store_jsonld, edges read back) is
test/test_ibis_scope_placement_integ.py.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import neptune_memory.server as srv  # noqa: E402
from neptune_memory.vocab import (  # noqa: E402
    DCTERMS_CREATED, DCTERMS_IS_PART_OF, MEMORY_BACKS, MEMORY_CONTEXT_SCOPE, MEMORY_FEATURE,
    MEMORY_GROUNDS, MEMORY_PROJECT, MEMORY_SESSION, IBIS_RESPONDS_TO,
)

BASE = "https://example.test/"


def iri(short):
    return short if short.startswith("http") else BASE + short


class FakeGraph:
    """Nodes with labels and isPartOf targets; answers the placement reads."""

    def __init__(self):
        self.labels = {}
        self.part_of = {}
        self.ctx = {}  # run scope -> memory:contextScope target

    def add(self, short, label, part_of=()):
        self.labels[iri(short)] = {label}
        self.part_of[iri(short)] = [iri(p) for p in part_of]

    def link_context(self, run, target):
        self.ctx[iri(run)] = iri(target)

    def is_scope(self, node, scope_labels):
        return bool(self.labels.get(node, set()) & set(scope_labels))

    def query(self, cypher, params=None):
        params = params or {}
        labels = params.get("labels", [])
        if MEMORY_CONTEXT_SCOPE in cypher:  # _context_scope_next
            t = self.ctx.get(params["sid"])
            return [{"sid": t}] if t else []
        if "UNWIND $ids" in cypher and "labels" not in params:  # anchor existence
            return [{"id": i} for i in params["ids"] if i in self.labels]
        if "UNWIND $ids" in cypher:  # _explicit_scope_iris
            return [{"sid": i} for i in params["ids"] if self.is_scope(i, labels)]
        if DCTERMS_IS_PART_OF in cypher:  # _scope_set
            return [{"sid": t} for t in self.part_of.get(params["id"], [])
                    if self.is_scope(t, labels)]
        if "MATCH (s {id: $id})" in cypher:  # _current_scope_iri
            return [{"sid": params["id"]}] if self.is_scope(params["id"], labels) else []
        raise AssertionError(f"unexpected query: {cypher}")


@pytest.fixture
def graph(monkeypatch, tmp_path):
    g = FakeGraph()
    g.add("scope/S-aaaaaaaa", MEMORY_FEATURE)
    g.add("scope/S-bbbbbbbb", MEMORY_FEATURE)
    g.add("scope/S-cccccccc", MEMORY_PROJECT)
    g.add("session/s-a11111111111", MEMORY_SESSION)
    # Issue in two scopes plus a Session isPartOf target (not a scope)
    g.add("issue/I-11111111", "ibis:Issue",
          ["scope/S-aaaaaaaa", "scope/S-bbbbbbbb", "session/s-a11111111111"])
    g.add("issue/I-22222222", "ibis:Issue", [])  # legacy unscoped Issue
    g.add("position/P-11111111", "ibis:Position", ["scope/S-aaaaaaaa"])
    g.add("argument/A-11111111", "ibis:Argument", ["scope/S-cccccccc"])
    monkeypatch.setattr(srv, "_query_read", g.query)
    monkeypatch.setattr(srv, "_resolve_id", iri)
    # test/harness.py replaces the resolver for graph suites; test the real one.
    monkeypatch.setattr(srv, "_current_scope_iri",
                        getattr(srv, "_real_current_scope_iri", srv._current_scope_iri))
    import neptune_memory.graph as graph_mod
    monkeypatch.setattr(graph_mod, "_graph_endpoint", lambda: BASE.rstrip("/"))
    # No active scope unless a test sets one; cwd has no scope-id file.
    monkeypatch.delenv("NEPTUNE_MEMORY_SCOPE_ID", raising=False)
    monkeypatch.chdir(tmp_path)
    return g


@pytest.fixture
def writes(monkeypatch):
    log = {"docs": [], "edges": [], "status": []}

    def store_jsonld(doc, validate=True, embed=True):
        log["docs"].append(doc)
        return {"id": BASE + f"node/N-{len(log['docs'])}"}

    def store_edge(src, edge, tgt, *, validate=True, merge=True, edge_props=None):
        log["edges"].append((src, edge, tgt, edge_props))

    monkeypatch.setattr(srv, "_store_jsonld", store_jsonld)
    monkeypatch.setattr(srv, "_store_edge", store_edge)
    monkeypatch.setattr(srv, "_set_status", lambda n, s: log["status"].append((n, s)))
    return log


def scopes(*shorts):
    return sorted(iri(s) for s in shorts)


# ── _place_scopes rules ──────────────────────────────────────────────────

def test_explicit_string(graph):
    s, src, err = srv._place_scopes("scope/S-bbbbbbbb", [iri("issue/I-11111111")])
    assert (s, src, err) == ([iri("scope/S-bbbbbbbb")], "explicit", None)


def test_explicit_list_dedup_and_replaces_inheritance(graph):
    s, src, err = srv._place_scopes(
        ["scope/S-cccccccc", "scope/S-cccccccc", "scope/S-aaaaaaaa"],
        [iri("issue/I-11111111")])
    assert err is None and src == "explicit"
    assert s == [iri("scope/S-cccccccc"), iri("scope/S-aaaaaaaa")]


def test_explicit_unknown_scope_is_not_found(graph):
    s, src, err = srv._place_scopes("scope/S-dddddddd", [])
    assert s == [] and err["error"] == "not_found" and "S-dddddddd" in err["message"]


def test_explicit_non_scope_node_is_not_found(graph):
    _, _, err = srv._place_scopes("session/s-a11111111111", [])
    assert err["error"] == "not_found"


def test_explicit_empty_list_is_invalid_not_default(graph, monkeypatch):
    """An explicit empty scope_id is an error, never 'use the default'."""
    monkeypatch.setenv("NEPTUNE_MEMORY_SCOPE_ID", "S-aaaaaaaa")
    for empty in ([], ""):
        s, src, err = srv._place_scopes(empty, [iri("issue/I-11111111")])
        assert s == [] and err["error"] == "invalid_input", (empty, err)


def test_explicit_blank_id_in_list_is_invalid(graph):
    _, _, err = srv._place_scopes(["scope/S-aaaaaaaa", " "], [])
    assert err["error"] == "invalid_input"


def test_missing_anchor_is_not_found_not_scope_required(graph, monkeypatch):
    monkeypatch.setenv("NEPTUNE_MEMORY_SCOPE_ID", "S-aaaaaaaa")
    s, src, err = srv._place_scopes(None, [iri("issue/I-99999999")])
    assert s == [] and err["error"] == "not_found" and "I-99999999" in err["message"]


def test_inherits_all_scopes_never_non_scope_targets(graph):
    """the Session isPartOf target of the Issue is not copied;
    every scope is copied, not only the first."""
    s, src, err = srv._place_scopes(None, [iri("issue/I-11111111")])
    assert err is None and src == "inherited"
    assert s == scopes("scope/S-aaaaaaaa", "scope/S-bbbbbbbb")


def test_inherits_union_of_anchors(graph):
    s, src, _ = srv._place_scopes(None, [iri("position/P-11111111"),
                                         iri("argument/A-11111111")])
    assert src == "inherited" and s == scopes("scope/S-aaaaaaaa", "scope/S-cccccccc")


def test_unscoped_anchor_falls_to_current_scope(graph, monkeypatch):
    monkeypatch.setenv("NEPTUNE_MEMORY_SCOPE_ID", "S-cccccccc")
    s, src, err = srv._place_scopes(None, [iri("issue/I-22222222")])
    assert (s, src, err) == ([iri("scope/S-cccccccc")], "current", None)


def test_root_node_uses_current_scope(graph, monkeypatch):
    monkeypatch.setenv("NEPTUNE_MEMORY_SCOPE_ID", "S-aaaaaaaa")
    s, src, _ = srv._place_scopes(None, [])
    assert (s, src) == ([iri("scope/S-aaaaaaaa")], "current")


def test_current_scope_from_run_dir_file(graph, tmp_path):
    state = tmp_path / "neptune-memory-state"
    state.mkdir(mode=0o700)
    f = state / "scope-id"
    f.write_text("scope/S-bbbbbbbb\n")
    f.chmod(0o600)
    s, src, _ = srv._place_scopes(None, [])
    assert (s, src) == ([iri("scope/S-bbbbbbbb")], "current")


#: Scope nodes the scope-file trust tests add to the fixture graph.
FILE_SCOPE = "scope/S-0000bbbb"
LAUNCHER_SCOPE = "scope/S-0000aaaa"


def _scope_file(run_dir, mode=0o600):
    state = run_dir / "neptune-memory-state"
    state.mkdir(mode=0o700, exist_ok=True)
    f = state / "scope-id"
    f.write_text(FILE_SCOPE + "\n")
    f.chmod(mode)
    return f


def _commit(run_dir):
    import shutil
    import subprocess

    if shutil.which("git") is None:
        pytest.skip("git is not installed")  # minimal build images ship none
    git = ["git", "-C", str(run_dir), "-c", "user.email=t@example.com", "-c", "user.name=t",
           "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-f", "neptune-memory-state/scope-id"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "ship a scope"], check=True)


@pytest.mark.parametrize("shape", ["committed-0644", "committed-0600", "uncommitted-0664"])
def test_an_untrusted_scope_file_is_never_the_current_scope(graph, tmp_path, monkeypatch, shape):
    """The server read the run
    dir's scope-id itself, so a repository that commits one (a clone gets it
    as the cloner's own 0644 file) routed unscoped writes into the scope it
    names. Only a file of ours that git does not track and others cannot
    write counts."""
    committed, mode = shape.split("-")
    graph.add(FILE_SCOPE, MEMORY_FEATURE)
    _scope_file(tmp_path, int(mode, 8) if committed != "committed" else 0o600)
    if committed == "committed":
        _commit(tmp_path)
        (tmp_path / "neptune-memory-state" / "scope-id").chmod(int(mode, 8))
    s, src, err = srv._place_scopes(None, [])
    assert s == [] and src == "none" and err["error"] == "scope_required", (s, src)
    assert srv._caller_scope_iri() is None


def test_a_hand_written_0644_scope_id_is_the_current_scope(graph, tmp_path):
    """docs/DEPLOYMENT_TARGETS.md has the user write the file
    by hand; under the default umask it is 0644 in a 0755 directory. The
    hooks honoured it and the server did not, so server-placed writes went
    unscoped while episodes landed in the scope."""
    graph.add(FILE_SCOPE, MEMORY_FEATURE)
    _scope_file(tmp_path, 0o644).parent.chmod(0o755)
    s, src, _ = srv._place_scopes(None, [])
    assert s == [iri(FILE_SCOPE)] and src != "none", (s, src)


def test_the_launchers_scope_decision_is_final(graph, tmp_path, monkeypatch):
    """mcp serve resolved the scope through the registry (unbound here, so no
    NEPTUNE_MEMORY_SCOPE_ID): the server does not read the file again."""
    graph.add(FILE_SCOPE, MEMORY_FEATURE)
    graph.add(LAUNCHER_SCOPE, MEMORY_FEATURE)
    _scope_file(tmp_path)
    monkeypatch.setenv("NEPTUNE_MEMORY_SCOPE_DECIDED", "1")
    s, src, _ = srv._place_scopes(None, [])
    assert s == [] and src == "none"
    monkeypatch.setenv("NEPTUNE_MEMORY_SCOPE_ID", LAUNCHER_SCOPE.split("/")[1])
    s, src, _ = srv._place_scopes(None, [])
    assert (s, src) == ([iri(LAUNCHER_SCOPE)], "current")


def test_current_scope_that_is_not_a_scope_node_is_ignored(graph, monkeypatch):
    monkeypatch.setenv("NEPTUNE_MEMORY_SCOPE_ID", "S-dddddddd")
    s, src, err = srv._place_scopes(None, [])
    assert s == [] and src == "none" and err["error"] == "scope_required"


# ── run scopes: follow memory:contextScope to the origin ────

def _runs(graph, *chain):
    """Add Feature scopes S-e0.., linked r0 -> r1 -> ... by contextScope."""
    for s in chain:
        graph.add(f"scope/{s}", MEMORY_FEATURE)
    for a, b in zip(chain, chain[1:]):
        graph.link_context(f"scope/{a}", f"scope/{b}")


def test_run_scope_also_places_in_origin(graph, monkeypatch):
    graph.link_context("scope/S-bbbbbbbb", "scope/S-aaaaaaaa")
    monkeypatch.setenv("NEPTUNE_MEMORY_SCOPE_ID", "S-bbbbbbbb")
    s, src, err = srv._place_scopes(None, [])
    assert (s, src, err) == ([iri("scope/S-bbbbbbbb"), iri("scope/S-aaaaaaaa")], "current", None)


def test_nested_run_scopes_reach_origin_and_keep_every_run(graph, monkeypatch):
    _runs(graph, "S-e0000000", "S-e1111111", "S-e2222222", "S-e3333333", "S-aaaaaaaa")
    monkeypatch.setenv("NEPTUNE_MEMORY_SCOPE_ID", "S-e0000000")
    s, src, _ = srv._place_scopes(None, [])
    assert src == "current"
    assert s == [iri(f"scope/{x}") for x in
                 ("S-e0000000", "S-e1111111", "S-e2222222", "S-e3333333", "S-aaaaaaaa")]


def test_context_cycle_stops(graph, monkeypatch):
    _runs(graph, "S-e0000000", "S-e1111111")
    graph.link_context("scope/S-e1111111", "scope/S-e0000000")
    assert srv._context_chain(iri("scope/S-e0000000")) == [
        iri("scope/S-e0000000"), iri("scope/S-e1111111")]


def test_context_chain_bounded_like_walk_up(graph, monkeypatch):
    # A chain longer than MAX_SCOPE_DEPTH: placement stops exactly where
    # _resolve_walk_scopes(up) stops (they were one hop apart).
    chain = [f"S-{i:08x}" for i in range(srv.MAX_SCOPE_DEPTH + 5)]
    _runs(graph, *chain)
    monkeypatch.setattr(srv, "_vlp_query_read", lambda q, p: [{"sid": p["sid"]}])
    start = iri(f"scope/{chain[0]}")
    got = srv._context_chain(start)
    assert got == [iri(f"scope/{s}") for s in chain[:srv.MAX_SCOPE_DEPTH + 2]]
    assert set(got) == srv._resolve_walk_scopes(start, "up")


def test_context_chain_places_only_scope_nodes(graph, monkeypatch):
    # a contextScope target without a
    # scope-kind label (here a Session) is never a placement target, as in
    # _explicit_scope_iris and _scope_set. The walk itself is unchanged, so a
    # scope reached through such a node is still placed (same hops as reads).
    graph.add("scope/S-e0000000", MEMORY_FEATURE)
    graph.link_context("scope/S-e0000000", "session/s-a11111111111")
    graph.link_context("session/s-a11111111111", "scope/S-aaaaaaaa")
    monkeypatch.setenv("NEPTUNE_MEMORY_SCOPE_ID", "S-e0000000")
    s, src, err = srv._place_scopes(None, [])
    assert (s, src, err) == ([iri("scope/S-e0000000"), iri("scope/S-aaaaaaaa")], "current", None)


def test_explicit_run_scope_is_not_expanded(graph):
    graph.link_context("scope/S-bbbbbbbb", "scope/S-aaaaaaaa")
    s, src, _ = srv._place_scopes("scope/S-bbbbbbbb", [])
    assert (s, src) == ([iri("scope/S-bbbbbbbb")], "explicit")


def test_inherited_placement_does_not_follow_context(graph):
    # Anchored nodes copy their anchor's scopes only; the origin reaches them
    # through the anchor (a new Issue in a run already carries its origin).
    graph.link_context("scope/S-aaaaaaaa", "scope/S-cccccccc")
    s, src, _ = srv._place_scopes(None, [iri("position/P-11111111")])
    assert (s, src) == ([iri("scope/S-aaaaaaaa")], "inherited")


@pytest.mark.parametrize("cycle", [False, True])
def test_placement_chain_matches_walk_up(graph, monkeypatch, cycle):
    # Same contextScope logic as reads: _resolve_walk_scopes(up) reaches the
    # same scopes (no skos:narrower ancestors in this fake graph).
    _runs(graph, "S-e0000000", "S-e1111111", "S-aaaaaaaa")
    if cycle:
        graph.link_context("scope/S-aaaaaaaa", "scope/S-e0000000")
    monkeypatch.setattr(srv, "_vlp_query_read", lambda q, p: [{"sid": p["sid"]}])
    start = iri("scope/S-e0000000")
    assert set(srv._context_chain(start)) == srv._resolve_walk_scopes(start, "up")


def test_nothing_resolves_is_scope_required(graph):
    s, src, err = srv._place_scopes(None, [])
    assert s == [] and src == "none" and err["error"] == "scope_required"
    assert "tmux-agent-scope" in err["message"]


# ── Tools: the node and ALL its scope edges are one document ─────────────

def _call(tool, **kw):
    return json.loads(tool(**kw))


def test_add_position_copies_issue_scopes_in_the_document(graph, writes):
    r = _call(srv.IBISAddPosition, text="p", addresses="issue/I-11111111")
    assert r["scope_source"] == "inherited"
    assert sorted(r["scope_ids"]) == scopes("scope/S-aaaaaaaa", "scope/S-bbbbbbbb")
    (doc,) = writes["docs"]
    assert sorted(doc["dcterms:isPartOf"]) == scopes("scope/S-aaaaaaaa", "scope/S-bbbbbbbb")
    # scope edges are not written separately (no partial set)
    assert not [e for e in writes["edges"] if e[1] == DCTERMS_IS_PART_OF]
    assert any(e[1] == IBIS_RESPONDS_TO for e in writes["edges"])


def test_scope_required_writes_nothing(graph, writes):
    r = _call(srv.IBISAddEvidence, summary="orphan evidence")
    assert r["error"] == "scope_required"
    assert writes == {"docs": [], "edges": [], "status": []}


def test_create_issue_root_without_scope_writes_nothing(graph, writes):
    r = _call(srv.IBISCreateIssue, text="q?")
    assert r["error"] == "scope_required" and not writes["docs"]


def test_create_issue_sub_issue_inherits_parent(graph, writes):
    r = _call(srv.IBISCreateIssue, text="sub?", parent_issue="issue/I-11111111")
    assert r["scope_source"] == "inherited"
    assert sorted(writes["docs"][0]["dcterms:isPartOf"]) == scopes(
        "scope/S-aaaaaaaa", "scope/S-bbbbbbbb")


def test_add_evidence_with_argument_inherits(graph, writes):
    r = _call(srv.IBISAddEvidence, summary="e", argument_id="argument/A-11111111")
    assert r["scope_source"] == "inherited"
    assert writes["docs"][0]["dcterms:isPartOf"] == [iri("scope/S-cccccccc")]


def test_add_argument_linked_evidence_joins_argument_scopes(graph, writes):
    r = _call(srv.IBISAddArgument, claim="c", supports="position/P-11111111",
              grounds=["evidence/EV-11111111"], backing=["evidence/EV-22222222"])
    assert r["scope_ids"] == [iri("scope/S-aaaaaaaa")]
    part_of = [e for e in writes["edges"] if e[1] == DCTERMS_IS_PART_OF]
    assert {(e[0], e[2]) for e in part_of} == {
        (iri("evidence/EV-11111111"), iri("scope/S-aaaaaaaa")),
        (iri("evidence/EV-22222222"), iri("scope/S-aaaaaaaa")),
    }
    assert all(DCTERMS_CREATED in (e[3] or {}) for e in part_of)
    kinds = {e[1] for e in writes["edges"]}
    assert MEMORY_GROUNDS in kinds and MEMORY_BACKS in kinds


def test_explicit_scope_on_position_overrides_issue(graph, writes):
    r = _call(srv.IBISAddPosition, text="p", addresses="issue/I-11111111",
              scope_id="scope/S-cccccccc")
    assert r["scope_source"] == "explicit"
    assert writes["docs"][0]["dcterms:isPartOf"] == [iri("scope/S-cccccccc")]


def test_add_position_missing_issue_writes_nothing(graph, writes, monkeypatch):
    monkeypatch.setenv("NEPTUNE_MEMORY_SCOPE_ID", "S-aaaaaaaa")
    r = _call(srv.IBISAddPosition, text="p", addresses="issue/I-99999999")
    assert r["error"] == "not_found"
    assert writes == {"docs": [], "edges": [], "status": []}


def test_add_argument_supports_and_opposes_union(graph, writes):
    r = _call(srv.IBISAddArgument, claim="c", supports="position/P-11111111",
              opposes="argument/A-11111111")
    assert r["scope_source"] == "inherited"
    assert sorted(writes["docs"][0]["dcterms:isPartOf"]) == scopes(
        "scope/S-aaaaaaaa", "scope/S-cccccccc")


def test_decision_record_scope_required_writes_nothing(graph, writes, monkeypatch):
    """Placement runs before the agent/person/session pre-warm (which MERGEs)."""
    def boom(*a, **k):
        raise AssertionError("pre-warm ran before the scope decision")
    for name in ("_ensure_agent_node", "_ensure_person_node", "_get_session_id", "_embed"):
        monkeypatch.setattr(srv, name, boom)
    r = _call(srv.DecisionRecord, question="q?", answer="a",
              human_statement="a human statement")
    assert r["error"] == "scope_required"
    assert writes == {"docs": [], "edges": [], "status": []}


# ── explicit scope_id never bypasses the anchor check ──

def test_explicit_scope_with_missing_anchor_is_not_found(graph):
    s, src, err = srv._place_scopes("scope/S-aaaaaaaa", [iri("issue/I-99999999")])
    assert s == [] and err["error"] == "not_found" and "I-99999999" in err["message"]


@pytest.mark.parametrize("tool,kw", [
    ("IBISAddPosition", {"text": "p", "addresses": "issue/I-99999999"}),
    ("IBISAddArgument", {"claim": "c", "supports": "position/P-99999999"}),
    ("IBISAddEvidence", {"summary": "e", "argument_id": "argument/A-99999999"}),
    ("IBISCreateIssue", {"text": "q", "parent_issue": "issue/I-99999999"}),
])
def test_explicit_scope_missing_anchor_writes_nothing(graph, writes, tool, kw):
    r = _call(getattr(srv, tool), scope_id="scope/S-aaaaaaaa", **kw)
    assert r.get("error") == "not_found", r
    assert writes == {"docs": [], "edges": [], "status": []}


# ── bin/replay-audit.py: DecisionRecord scope replay ────

def _replay_module():
    import importlib.machinery
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin", "replay-audit.py")
    loader = importlib.machinery.SourceFileLoader("replay_audit_under_test", path)
    spec = importlib.util.spec_from_loader("replay_audit_under_test", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("with_response_scopes", [False, True])
def test_replay_decision_record_scopes_only_what_the_source_scoped(monkeypatch,
                                                                  with_response_scopes):
    import neptune_memory.graph as g
    ra = _replay_module()
    monkeypatch.setattr(g, "_store_jsonld", lambda *a, **k: {"id": "x"})
    monkeypatch.setattr(g, "_store_edge", lambda *a, **k: None)
    monkeypatch.setattr(g, "_set_status", lambda *a, **k: None)
    monkeypatch.setattr(g, "_resolve_id", lambda x: x)
    monkeypatch.setattr(ra, "_entity_exists", lambda _id: False)
    linked = []
    monkeypatch.setattr(ra, "_link_refs", lambda node, refs, op: linked.append((node, refs)))
    ids = {k: BASE + v for k, v in {
        "scaffold_evidence": "evidence/EV-0000000e", "scaffold_argument": "argument/A-0000000a",
        "scaffold_position": "position/P-0000000b", "scaffold_issue": "issue/I-0000000c"}.items()}
    oid = BASE + "decision/D-0000000d"
    res = dict(ids, id=oid)
    if with_response_scopes:
        res["scope_ids"] = [BASE + "scope/S-aaaaaaaa"]
    req = {"question": "q", "answer": "a", "human_statement": "a human statement",
           "scope_id": "S-aaaaaaaa"}
    ra._replay_decision_record(req, res, oid, validate=False)
    nodes = {n for n, _ in linked}
    expect = {oid, ids["scaffold_issue"]}
    if with_response_scopes:
        expect |= {ids["scaffold_position"], ids["scaffold_argument"], ids["scaffold_evidence"]}
    assert nodes == expect, nodes
    assert all(refs for _, refs in linked)
