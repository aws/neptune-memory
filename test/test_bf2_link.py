# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 ``link``: the cross-source links of units already written.

Over the in-memory store (``test/_bf2/mem_store.MemStore``), which answers
``link.UNITS`` and the coverage reads by identity: units are written by the
real writer without links (as before links existed), then ``link`` recomputes them
from the stored copies, a dry run writes nothing, ``--apply`` adds them, and a
second run adds nothing.
"""
import io
import json
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(TEST_DIR))

import neptune_memory.graph as graph  # noqa: E402
from _bf2.mem_store import BASE, MemStore  # noqa: E402
from neptune_memory.backfill import (  # noqa: E402
    _stub_construer, cli, construal, link as L, records as R, writer as W,
)
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402
from neptune_memory.backfill.units import Unit, UnitRef  # noqa: E402

MIN_COLLECTED = 45

RULES = construal.RULE_NO_CHOICE + "\n" + construal.RULE_ONE_DECISION
TAGS = {t: f"{BASE}concept/CT-{t}" for t in (
    R.TAG_UNIT, R.TAG_PASS, R.TAG_CONSTRUAL, R.TAG_CONSTRUED, R.TAG_DERIVED, R.TAG_MANIFEST)}
GH_ROOT = "github.com/o/r"
CODE_KEY, GH_KEY = f"code:{GH_ROOT}", f"github:{GH_ROOT}"
SHA_A, SHA_B = "a1" * 20, "b2" * 20


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.setattr(graph, "_endpoint", None)
    monkeypatch.setattr(graph, "_client", None)
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:1")
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    for name in ("_query", "_query_write"):
        monkeypatch.setattr(graph, name, lambda *a, **k: pytest.fail("link touched the graph"))


def _store():
    s = MemStore()
    proj = s.add_scope("scope/S-proj")
    s.add_scope("scope/S-harv", proj)
    s.plant("entity/X-reg", "SourceRegistration")
    for iri in TAGS.values():
        s.plant(iri, "Concept")
    return s


def _writer(s, key):
    ctx = R.Context(project=s.resolve("scope/S-proj"), harvested=s.resolve("scope/S-harv"),
                    registration=s.resolve("entity/X-reg"), source_key=key, tags=TAGS)
    return W.Writer(s, ctx, construer=_stub_construer.StubConstruer("fixed"), rules=RULES)


def _commit(sha, subject, extra=""):
    body = (f"commit {sha}\nAuthor: a <a@example.com>\nDate:   2026-01-01T00:00:00Z\n\n"
            f"    {subject}\n{extra}\ndiff --git a/f b/f\n+    see (#77)\n")
    return Unit(ref=UnitRef(adapter="code", root_id=GH_ROOT, unit_id=sha, rev=sha),
                canonical_url=f"https://github.com/o/r/commit/{sha}", title=f"{GH_ROOT}: {subject}",
                body=body, complete=True)


def _item(kind, n, description):
    body = (f'GitHub review "t" in repository o/r (https://github.com/o/r/{kind}/{n})\n\n'
            f"Pull request #{n} by alice, merged.\n\n# Description\n\n{description}\n"
            "# Comments on this document\n\n## Comment thread (open) on the pull request\n\n"
            "Comment by bob at x:\nfixes #8\n")
    return Unit(ref=UnitRef(adapter="github", root_id=GH_ROOT, unit_id=f"{kind}/{n}", rev=1),
                canonical_url=f"https://github.com/o/r/{kind}/{n}", title=f"o/r: #{n}",
                body=body, complete=True)


def _project():
    """Commits A ("(#5)") and B (no reference), pull request 5 ("Fixes #9",
    and "fixes #8" only in a comment), issue 9; issue 8 and pull request 77
    have no unit. Written without links, as before links existed."""
    s = _store()
    a = _writer(s, CODE_KEY).run([_commit(SHA_A, "Use X (#5)"), _commit(SHA_B, "Tidy")])
    g = _writer(s, GH_KEY).run([_item("pull", 5, "Fixes #9 and closes other/repo#3."),
                                _item("issues", 9, "Crash")])
    ids = {"A": a[0].unit_iri, "B": a[1].unit_iri, "PR": g[0].unit_iri, "I9": g[1].unit_iri}
    assert all(r.blocked is None for r in a + g)
    return s, ids


def _refs(s, iri):
    return s.nodes[iri]["edges"].get("dcterms:references", [])


def _ctx(s, *extra):
    return cli.Context(verb="link", args=None, scope_iri=s.resolve("scope/S-proj"), environ={},
                       extra=list(extra), out=io.StringIO())


class _Deps(L.Deps):
    def __init__(self, s, session="s-0000456789ab"):
        self.s, self.sid = s, session

    def session(self):
        return self.sid

    def store(self):
        return self.s


def test_plan_recomputes_links_from_stored_copies():
    s, ids = _project()
    p = L.plan(s, s.resolve("scope/S-proj"), err=io.StringIO())
    assert p.units == 4 and p.unread == 0
    assert p.edges == {ids["A"]: [ids["PR"]], ids["PR"]: [ids["I9"]]}
    assert p.kinds == {"commit to pull request": 1, "pull request to issue": 1}
    # The diff's "(#77)" is not read; other/repo#3 is another repository; the
    # comment's "fixes #8" is not the description.
    assert p.no_target == 0


def test_the_writer_links_the_second_written_unit_and_link_adds_the_late_edge():
    """The writer links a unit when it first writes it, so
    the unit written second links at once and a replay of the one written
    first writes nothing at all (``test_bf2_g_multisource``); ``link`` then
    adds the first one's edge from its stored copy, and runs again adding
    nothing. Both orders end with both edges."""
    import copy
    for order in ("commit_first", "pull_first"):
        s = _store()
        url_a, url_pr = f"https://github.com/o/r/commit/{SHA_A}", "https://github.com/o/r/pull/5"
        commit = _commit(SHA_A, "Use X (#5)").model_copy(update={"linked_urls": [url_pr]})
        pull = _item("pull", 5, "Use X.").model_copy(update={"linked_urls": [url_a]})
        first, second = ((CODE_KEY, commit), (GH_KEY, pull))[::1 if order == "commit_first"
                                                             else -1]
        r1 = _writer(s, first[0]).run([first[1]])[0]
        r2 = _writer(s, second[0]).run([second[1]])[0]
        assert r1.blocked is None and r2.blocked is None, order
        assert _refs(s, r1.unit_iri) == [] and _refs(s, r2.unit_iri) == [r1.unit_iri], order
        calls, nodes = len(s.calls), copy.deepcopy(s.nodes)
        _writer(s, first[0]).run([first[1]])
        assert s.calls[calls:] == [] and s.nodes == nodes, order  # a replay writes nothing
        ctx = _ctx(s, "--apply")
        assert L.handler(ctx, deps=_Deps(s)) == cli.OK, ctx.out.getvalue()
        if order == "commit_first":
            # The commit's "(#5)" is in its stored copy: link adds its edge.
            assert _refs(s, r1.unit_iri) == [r2.unit_iri], order
        else:
            # A pull request's merge commit is not in its stored copy (module
            # docstring of ``backfill.link``); the commit's edge links the pair.
            assert _refs(s, r1.unit_iri) == [], order
        assert _refs(s, r2.unit_iri) == [r1.unit_iri], order  # never doubled
        calls = len(s.calls)
        ctx = _ctx(s, "--apply")
        assert L.handler(ctx, deps=_Deps(s)) == cli.OK
        assert ctx.out.getvalue().strip() == L.NONE_NEW and len(s.calls) == calls, order


def test_dry_run_writes_nothing_and_says_so():
    s, ids = _project()
    before = list(s.calls)
    ctx = _ctx(s)
    assert L.handler(ctx, deps=_Deps(s)) == cli.OK
    out = ctx.out.getvalue()
    assert out.strip() == L.PLANNED.format(
        n=2, kinds="commit to pull request: 1, pull request to issue: 1", units=2)
    assert s.calls == before and _refs(s, ids["A"]) == [] and _refs(s, ids["PR"]) == []


def test_apply_adds_the_links_and_a_second_run_adds_nothing():
    s, ids = _project()
    ctx = _ctx(s, "--apply")
    assert L.handler(ctx, deps=_Deps(s)) == cli.OK
    assert ctx.out.getvalue().strip() == L.ADDED.format(
        n=2, kinds="commit to pull request: 1, pull request to issue: 1")
    assert _refs(s, ids["A"]) == [ids["PR"]] and _refs(s, ids["PR"]) == [ids["I9"]]
    assert _refs(s, ids["B"]) == [] and _refs(s, ids["I9"]) == []
    calls = len(s.calls)
    ctx = _ctx(s, "--apply")
    assert L.handler(ctx, deps=_Deps(s)) == cli.OK
    assert ctx.out.getvalue().strip() == L.NONE_NEW and len(s.calls) == calls


def test_apply_needs_a_session_and_writes_nothing_without_one():
    s, ids = _project()
    before = list(s.calls)
    ctx = _ctx(s, "--apply")
    from neptune_memory.backfill import answers
    assert L.handler(ctx, deps=_Deps(s, session=None)) == cli.ERROR
    assert ctx.out.getvalue().strip() == answers.NO_SESSION and s.calls == before


def test_apply_failure_is_reported_and_rerun_finishes():
    s, ids = _project()
    real = s.add_references

    def flaky(src, tgts):
        if src == ids["A"]:
            raise RuntimeError("graph refused")
        return real(src, tgts)
    s.add_references = flaky
    ctx = _ctx(s, "--apply")
    assert L.handler(ctx, deps=_Deps(s)) == cli.ERROR
    assert ctx.out.getvalue().strip() == L.PARTLY.format(n=1)
    assert _refs(s, ids["PR"]) == [ids["I9"]]
    s.add_references = real
    ctx = _ctx(s, "--apply")
    assert L.handler(ctx, deps=_Deps(s)) == cli.OK
    assert ctx.out.getvalue().strip() == L.ADDED.format(n=1, kinds="commit to pull request: 1")


def test_unit_without_a_saved_copy_is_counted_unread():
    s, ids = _project()
    pas = s.newest_pass(ids["A"])["id"]
    del s.versions[pas]
    p = L.plan(s, s.resolve("scope/S-proj"), err=io.StringIO())
    assert p.unread == 1 and ids["A"] not in p.edges
    ctx = _ctx(s)
    L.handler(ctx, deps=_Deps(s))
    assert L.UNREAD.format(n=1) in ctx.out.getvalue()


def test_missing_targets_are_counted_not_linked():
    s = _store()
    _writer(s, CODE_KEY).run([_commit(SHA_A, "Use X (#404)")])
    p = L.plan(s, s.resolve("scope/S-proj"), err=io.StringIO())
    assert p.edges == {} and p.no_target == 1
    ctx = _ctx(s)
    assert L.handler(ctx, deps=_Deps(s)) == cli.OK
    assert ctx.out.getvalue().splitlines() == [L.NO_TARGET.format(n=1), L.NONE_NEW]


def test_units_are_paged(monkeypatch):
    s, ids = _project()
    monkeypatch.setattr(L, "PAGE", 1)
    # MemStore pages by the module's PAGE too (it reads L.PAGE at call time).
    assert {u["id"] for u in L.list_units(s.read, s.resolve("scope/S-proj"))} == set(ids.values())


@pytest.mark.parametrize("line", [
    L.PLANNED.format(n=3, kinds="commit to pull request: 2, pull request to issue: 1", units=2),
    L.ADDED.format(n=1, kinds="commit to pull request: 1"), L.NONE_NEW,
    L.UNREAD.format(n=2), L.NO_TARGET.format(n=2), L.PARTLY.format(n=2),
    L.ADDED_SOME.format(n=1, left=1)])
def test_owner_lines_are_plain(line):
    assert owner_text_ok(line)


def test_link_is_a_verb_with_its_options():
    from neptune_memory.backfill import verbs
    assert "link" in cli.VERBS and verbs.HANDLERS["link"] is L.handler
    assert verbs.OPTIONS["link"] is L.add_options


# ── references edges and replays ────────────────────────────────────────────

def test_apply_limit_adds_one_units_links_then_the_rest():
    """``--limit 1`` (a first live run of one unit): the edges of the first
    unit in id order only, and the line says how many are left; a run
    without it adds the rest."""
    s, ids = _project()
    first = min(ids["A"], ids["PR"])
    ctx = _ctx(s, "--apply", "--limit", "1")
    assert L.handler(ctx, deps=_Deps(s)) == cli.OK
    assert ctx.out.getvalue().strip() == L.ADDED_SOME.format(n=1, left=1)
    assert [c for c in s.calls if c[0] == "ResourceUpdate"
            and c[1].get("references") is not None] == [
        ("ResourceUpdate", {"id": first,
                            "references": [ids["PR"] if first == ids["A"] else ids["I9"]]})]
    ctx = _ctx(s, "--apply")
    assert L.handler(ctx, deps=_Deps(s)) == cli.OK
    assert ctx.out.getvalue().strip() == L.ADDED.format(
        n=1, kinds=("pull request to issue: 1" if first == ids["A"]
                    else "commit to pull request: 1"))
    assert _refs(s, ids["A"]) == [ids["PR"]] and _refs(s, ids["PR"]) == [ids["I9"]]


@pytest.mark.parametrize("bad", ["0", "-1", "x"])
def test_apply_limit_must_be_a_positive_number(bad):
    s, ids = _project()
    ctx = _ctx(s, "--apply", "--limit", bad)
    assert L.handler(ctx, deps=_Deps(s)) == cli.ERROR
    assert _refs(s, ids["A"]) == []


def test_writer_reports_a_links_event_only_when_the_write_landed(capsys):
    """``Writer._link``: when ``add_references`` wrote nothing (no target at
    write time), no ``references`` event is recorded."""
    s, ids = _project()
    events = []
    ctx = R.Context(project=s.resolve("scope/S-proj"), harvested=s.resolve("scope/S-harv"),
                    registration=s.resolve("entity/X-reg"), source_key=CODE_KEY, tags=TAGS)
    w = W.Writer(s, ctx, construer=_stub_construer.StubConstruer("fixed"), rules=RULES,
                 events=lambda name, **kw: events.append((name, kw)))
    s.add_references = lambda src, tgts: False
    sha = "c3" * 20
    unit = Unit(ref=UnitRef(adapter="code", root_id=GH_ROOT, unit_id=sha, rev=sha),
                canonical_url=f"https://github.com/o/r/commit/{sha}", title="c",
                body=_commit(sha, "Use Y (#5)").body, complete=True,
                linked_urls=["https://github.com/o/r/pull/5"])
    (res,) = w.run([unit])
    assert res.blocked is None
    assert not [e for e in events if e[0] == "references"]
    assert "no target was found" in capsys.readouterr().err


def test_references_edge_schema_admits_the_live_edges():
    """The graph already holds dcterms:references from Resources and Tasks to
    Resources, Decisions and Issues (the edges an existing graph holds): the
    schema admits those sources and any target."""
    from neptune_memory import ia_schema as S
    from neptune_memory import vocab as V
    domain, range_ = S.EDGE_SCHEMA[V.DCTERMS_REFERENCES]
    assert {V.MEMORY_RESOURCE, V.MEMORY_TASK, V.MEMORY_BUG} <= domain and range_ is None


def test_a_copy_that_cannot_be_parsed_is_counted_unread(monkeypatch):
    s, ids = _project()
    real = L.unit_links

    def boom(key, url, text):
        if key.startswith("code:") and SHA_A in text:
            raise ValueError("bad copy")
        return real(key, url, text)
    monkeypatch.setattr(L, "unit_links", boom)
    p = L.plan(s, s.resolve("scope/S-proj"), err=io.StringIO())
    assert p.unread == 1 and ids["A"] not in p.edges and ids["PR"] in p.edges


# ── the link write: ResourceUpdate references ───────────────────────────────

RU_BASE = "https://local.example/"


class _Graph:
    """The reads ``ResourceUpdate`` sends, answered from a dict of nodes and
    edges; ``_metadata_update`` captured (the engine is tested apart)."""

    def __init__(self, nodes=("resource/R-a", "resource/R-b", "resource/R-c"), edges=(),
                 latest=None, labels=None):
        from neptune_memory import vocab as V
        self.nodes = {RU_BASE + n for n in nodes}
        self.labels = {RU_BASE + n: ls for n, ls in (labels or {}).items()}
        self.labels_default = [V.MEMORY_RESOURCE]
        self.edges = {(RU_BASE + a, RU_BASE + b) for a, b in edges}
        self.latest, self.requests = latest, []

    def read(self, cypher, params):
        from neptune_memory import vocab as V
        if cypher.startswith("UNWIND $ids AS i MATCH (n {id: i})"):
            assert "labels(n) AS labels" in cypher
            return [{"id": i, "labels": self.labels.get(i, self.labels_default)}
                    for i in params["ids"] if i in self.nodes]
        if f"`{V.DCTERMS_REFERENCES}`]->(t) WHERE t.id IN $ids" in cypher:
            return [{"id": t} for (a, t) in self.edges if a == params["rid"] and t in params["ids"]]
        if cypher.startswith(f"MATCH (r:`{V.MEMORY_RESOURCE}` {{id: $rid}})"):
            if params["rid"] not in self.nodes:
                return []
            return [{"id": params["rid"], "status_iri": None,
                     "latest_vid": self.latest and params["rid"] + f"/v/{self.latest}",
                     "latest_seq": self.latest}]
        raise AssertionError(f"unexpected read: {cypher[:80]}")

    def metadata_update(self, req):
        self.requests.append(req)
        for t in req.references or ():
            self.edges.add((req.entity_id, t))


@pytest.fixture
def ru(monkeypatch):
    import inspect
    from neptune_memory import server

    def make(**kw):
        g = _Graph(**kw)
        monkeypatch.setattr(server, "_query_read", g.read)
        monkeypatch.setattr(server, "_metadata_update", g.metadata_update)
        monkeypatch.setattr(server, "_new_interaction_id", lambda: RU_BASE + "interaction/int-x")
        monkeypatch.setattr(server, "_resolve_id", lambda i: i if i.startswith("http") else RU_BASE + i)
        return g, inspect.unwrap(server.ResourceUpdate)
    return make


def test_resource_update_references_is_a_metadata_write_with_no_new_version(ru):
    g, update = ru()
    out = json.loads(update("resource/R-a", expected_version=0,
                            references=["resource/R-b", "resource/R-c", "resource/R-b"]))
    (req,) = g.requests
    assert req.references == [RU_BASE + "resource/R-b", RU_BASE + "resource/R-c"]
    assert req.expected_version == 0 and req.version_node_id is None
    assert req.interaction_id == RU_BASE + "interaction/int-x"
    assert "version_id" not in out and out["current_version"] == 0
    assert "modified" in out  # it wrote
    assert out["references_added"] == [RU_BASE + "resource/R-b", RU_BASE + "resource/R-c"]


def test_resource_update_references_on_a_versioned_unit_pins_its_version(ru):
    g, update = ru(latest=3)
    update("resource/R-a", expected_version=3, references=["resource/R-b"])
    (req,) = g.requests
    assert req.expected_version == 3 and req.version_node_id == RU_BASE + "resource/R-a/v/3"
    from neptune_memory.graph import GraphError
    with pytest.raises(GraphError, match="version_conflict"):
        update("resource/R-a", expected_version=2, references=["resource/R-c"])
    assert len(g.requests) == 1


def test_resource_update_references_rerun_writes_nothing(ru):
    """Every target already linked: no engine write, no Interaction."""
    g, update = ru(edges=[("resource/R-a", "resource/R-b")])
    out = json.loads(update("resource/R-a", expected_version=0, references=["resource/R-b"]))
    assert g.requests == [] and out["references_added"] == []
    # Nothing written: no fresh modified time.
    assert "modified" not in out and out["current_version"] == 0


@pytest.mark.parametrize("kw,why", [
    ({"references": ["resource/R-zz"]}, "Reference target not found"),
    ({"references": ["resource/R-a"]}, "cannot reference itself"),
    ({"references": "resource/R-b"}, "must be a list"),
    ({"references": [""]}, "must be a list"),
    ({"references": ["resource/R-b"], "content_body": "x"}, "without content"),
    ({"references": [f"resource/R-{i}" for i in range(51)]}, "at most 50"),
    # Tags zero-row their phase when a tag concept is gone, which would skip
    # the references silently: one call never carries both.
    ({"references": ["resource/R-b"], "tags": ["x"]}, "without tags"),
    ({"references": ["resource/R-b"], "tags": []}, "without tags"),
])
def test_resource_update_references_refusals_write_nothing(ru, kw, why):
    from neptune_memory.graph import GraphError
    g, update = ru(nodes=["resource/R-a", "resource/R-b"] + [f"resource/R-{i}" for i in range(51)])
    with pytest.raises(GraphError, match=why):
        update("resource/R-a", expected_version=0, **kw)
    assert g.requests == []


def test_the_engine_merges_references_guarded_and_never_deletes():
    """``_append_references``: guard-chained to the expected version (or to no
    version), MERGE only, self links skipped."""
    from neptune_memory.graph import CypherBatch
    from neptune_memory import versioned_entity as VE, vocab as V
    b = CypherBatch()
    VE._append_references(b, "e", ["t1", "t2"], guard_version_id="e/v/2")
    VE._append_references(b, "e", ["t1"])
    versioned, unversioned = b._stmts
    assert f"-[:`{V.IANA_LATEST_VER}`]->(gv {{id: $gvid_0}})" in versioned
    assert f"WHERE NOT (e)-[:`{V.IANA_LATEST_VER}`]->()" in unversioned
    for stmt in (versioned, unversioned):
        assert f"MERGE (e)-[:`{V.DCTERMS_REFERENCES}`]->(t)" in stmt
        assert "t.id <> e.id" in stmt and "DELETE" not in stmt and "CREATE" not in stmt


@pytest.mark.parametrize("target,label", [
    ("interaction/int-1", "Interaction"),
    ("session/s-1", "Session"),
    ("resource/R-t", "ToolAction"),
    ("resource/R-b/v/1", "ResourceVersion"),
    ("procedure/PR-1/v/2", "ProcedureVersion"),
    ("constraint/CN-1/v/1", "ConstraintVersion"),
    ("decision/D-1/v/1", "DecisionVersion"),
])
def test_resource_update_references_refuse_engine_internal_targets(ru, target, label):
    """The tool never removes a references edge, so it never makes one to
    engine bookkeeping: an Interaction, Session,
    ToolAction or version node is refused before any write, alone or with an
    ordinary target."""
    from neptune_memory import vocab as V
    from neptune_memory.graph import GraphError
    g, update = ru(nodes=["resource/R-a", "resource/R-b", target],
                   labels={target: [V.MEMORY + label] + (
                       [V.MEMORY_RESOURCE] if label == "ToolAction" else [])})
    with pytest.raises(GraphError, match="engine-internal"):
        update("resource/R-a", expected_version=0, references=["resource/R-b", target])
    assert g.requests == []


def test_resource_update_references_report_an_unknown_resource_first(ru):
    """The existence read runs before the references checks: an unknown
    resource_id is reported as such, not as a self or target error."""
    from neptune_memory.graph import GraphError
    g, update = ru()
    for refs in (["resource/R-zz"], ["resource/R-yy"]):
        with pytest.raises(GraphError, match="Resource not found"):
            update("resource/R-zz", expected_version=0, references=refs)
    assert g.requests == []


def test_the_engine_refuses_tags_with_references_before_any_read(monkeypatch):
    """A zero-row tag phase would skip the references phase after it, so
    ``_metadata_update`` refuses the two together on entry."""
    from neptune_memory import versioned_entity as VE

    def no_read(*a, **k):
        raise AssertionError("read before the refusal")
    monkeypatch.setattr(VE, "_query_read", no_read)
    req = VE.MetadataUpdateRequest(entity_id="e", expected_version=0, version_node_id=None,
                                   tags=["t"],
                                   references=["x"], interaction_id="int-1")
    with pytest.raises(VE.VersionedEntityError, match="references and tags"):
        VE._metadata_update(req)
