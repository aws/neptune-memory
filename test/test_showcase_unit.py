#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Showcase UI (integrations/showcase/): the app imports and serves on this package.

In-process only (FastAPI TestClient: no socket, no graph). The graph query
helper is replaced, so every endpoint runs against canned rows.
"""
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys

import pytest

PROJECT_DIR = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR))
SHOWCASE = PROJECT_DIR / "integrations" / "showcase"


@pytest.fixture(scope="module")
def showcase_app():
    """The showcase app module, imported once. The app exits at import without a graph
    id; the package build runs the suites with none set, so this fixture sets
    "local" (no graph is reached: every query is replaced) and restores the
    environment afterwards."""
    keys = ("NEPTUNE_GRAPH_ID", "AWS_DEFAULT_REGION")
    saved = {k: os.environ.get(k) for k in keys}
    os.environ.setdefault("NEPTUNE_GRAPH_ID", "local")
    endpoint = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL")
    from integrations.showcase import app as app_module
    # Importing must not drop a local endpoint (other tests rely on it).
    assert os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL") == endpoint
    yield app_module
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@pytest.fixture
def client(showcase_app, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from neptune_memory import graph
    monkeypatch.setattr(graph, "_endpoint", "https://g-test.example")
    calls = []

    def fake_raw(cypher, params=None):
        calls.append((cypher, params))
        return []

    monkeypatch.setattr(showcase_app, "read_query", fake_raw)
    # The Cost tab reads telemetry files: never this user's real ones.
    monkeypatch.setenv("NEPTUNE_MEMORY_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    # The app serves loopback only: connect as this machine, to a loopback name.
    c = TestClient(showcase_app.app, base_url="http://127.0.0.1:8900",
                   client=("127.0.0.1", 50000))
    c.calls = calls
    return c


# ── import surface ──────────────────────────────────────────────────────

def _imports(path):
    import ast
    names = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_no_old_branch_dependencies_remain():
    for path in list(SHOWCASE.glob("*.py")):
        imported = _imports(path)
        for mod in ("neptune_memory.scope_runs", "neptune_memory.hosts",
                    # cost and run modules that are not part of this build
                    "neptune_memory.runs", "neptune_memory.pricing",
                    "neptune_memory.seeding", "neptune_memory.seed_sources",
                    # absolute (old location or new) and relative (level-1) forms
                    "showcase.backfill_titles", "showcase.onboarding",
                    "integrations.showcase.backfill_titles",
                    "integrations.showcase.onboarding",
                    "backfill_titles", "onboarding"):
            assert not any(i == mod or i.startswith(mod + ".") for i in imported), \
                f"{path.name} imports {mod}"
        src = path.read_text()
        for label in ("`{V}ScopeRun`", "PerfRollup`", "CostObservation`",
                      "ModelUsageObservation`", "SHOWCASE_AUTO_TITLE",
                      "runId", "turnDurationMs", "inputTokens", "RunClose"):
            assert label not in src, f"{path.name} still reads {label}"
    assert not (SHOWCASE / "experiments").exists()
    assert not (SHOWCASE / "backfill_titles.py").exists()


def test_no_background_writer(showcase_app):
    # Nothing starts on server startup (the old title backfill wrote to the graph).
    assert not showcase_app.app.router.on_startup


def test_wiki_does_not_pass_removed_scope_param():
    src = (SHOWCASE / "wiki.py").read_text()
    assert "ConstraintAdd" not in src and "scope=" not in src


# ── pages and read endpoints ────────────────────────────────────────────

@pytest.mark.parametrize("path", ["/", "/graph", "/wiki"])
def test_pages_are_served(client, path):
    r = client.get(path)
    assert r.status_code == 200 and "<html" in r.text.lower()


def test_v2_redirects_to_the_page(client):
    # / and /v2 served the same file; the old address now redirects.
    r = client.get("/v2", follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == "/"
    assert not (SHOWCASE / "static" / "index-v2.html").exists()


@pytest.mark.parametrize("path", [
    "/healthz", "/api/cards", "/api/moments", "/api/effort",
    "/api/scopes", "/api/wiki/index", "/api/task-types", "/api/cost",
    "/api/scope-runs", "/api/scopes/S-0000abcd/runs", "/api/backfill/projects",
])
def test_read_endpoints_answer_on_an_empty_graph(client, path):
    r = client.get(path)
    assert r.status_code == 200, r.text
    assert "error" not in r.json()


def test_graph_explorer_needs_a_scope(client):
    r = client.get("/api/graph")
    assert r.json()["nodes"] == [] and client.calls == []


def test_graph_explorer_returns_the_scope_hub(client, showcase_app, monkeypatch):
    # One seed node in the scope: the response adds the scope's own hub node.
    def fake_raw(cypher, params=None):
        if "seed" in cypher:
            return [{"id": "https://g-test.example/decision/D-0000abcd",
                     "kind": "Decision", "title": "t", "created": None}]
        return []

    monkeypatch.setattr(showcase_app, "read_query", fake_raw)
    r = client.get("/api/graph?scope=S-0000abcd")
    assert r.status_code == 200, r.text
    hubs = [n for n in r.json()["nodes"] if n.get("kind") == "Scope"]
    assert [h["ref"] for h in hubs] == ["scope/S-0000abcd"]
    assert hubs[0]["label"] == "S-0000abcd"  # no name in the graph: the scope id


@pytest.mark.parametrize("path", [
    "/api/scopes/not-an-id/runs",
    "/api/task-types?scope_id=not-an-id",
    "/api/graph?scope=not-an-id",
    "/api/backfill/projects/not-an-id",
])
def test_a_malformed_scope_id_is_a_400(client, path):
    # resolve_id raises GraphError for an id it cannot resolve; the route
    # answers 400 with no graph details instead of an unhandled 500.
    r = client.get(path)
    assert r.status_code == 400, r.text
    assert r.json() == {"error": "graph query failed"}
    assert client.calls == []


@pytest.mark.parametrize("path", [
    "/api/moments", "/api/effort", "/api/scopes",
    "/api/provenance/decision/D-0000abcd", "/api/node/decision/D-0000abcd",
    "/api/annotations/decision/D-0000abcd",
    "/api/backfill/projects", "/api/backfill/projects/S-0000abcd",
])
def test_a_graph_error_in_any_route_is_a_400(client, showcase_app, monkeypatch, path):
    # Routes without their own handler: the app-wide one answers, with no
    # graph details in the body.
    from neptune_memory.graph import GraphError

    def fail(cypher, params=None):
        raise GraphError("secret detail")

    monkeypatch.setattr(showcase_app, "read_query", fail)
    r = client.get(path)
    assert r.status_code == 400, r.text
    assert r.json() == {"error": "graph query failed"}


# The onboarding placeholders answer 501 to any method; they write nothing.
_PLACEHOLDER_POSTS = {"/api/onboarding/impact", "/api/onboarding/seed-preview",
                      "/api/onboarding/seed-apply"}


def test_the_showcase_is_read_only(showcase_app):
    # No route writes: every route is GET or HEAD except the onboarding
    # placeholders, and no write tool is imported.
    from fastapi.routing import APIRoute
    writes = {(r.path, m) for r in showcase_app.app.routes if isinstance(r, APIRoute)
              for m in r.methods if m not in ("GET", "HEAD")}
    assert writes == {(path, "POST") for path in _PLACEHOLDER_POSTS}
    for name in _SHOWCASE_PY:
        src = (SHOWCASE / name).read_text()
        for call in ("AnnotationCreate(", "ProcedureUpdate(", "ConstraintUpdate(",
                     "_current_login", "_annotate_current_version",
                     "NEPTUNE_MEMORY_AGENT_NAME"):
            assert call not in src, f"{name} uses {call}"


_READ_ROUTES = [
    "/api/cards", "/api/provenance/constraint/CN-0000abcd", "/api/node/constraint/CN-0000abcd",
    "/api/inspect/constraint/CN-0000abcd", "/api/annotations/constraint/CN-0000abcd",
    "/api/moments", "/api/effort", "/api/scope-runs?window=all", "/api/scopes/S-0000abcd/runs",
    "/api/task-types", "/api/scopes", "/api/graph?scope=S-0000abcd", "/api/wiki/index",
    "/api/wiki/page/constraint/CN-0000abcd", "/api/cost", "/healthz",
    "/api/backfill/projects", "/api/backfill/projects/S-0000abcd",
]


def test_no_route_sends_a_write_query(client, showcase_app, monkeypatch):
    # Rows that make each route run all of its queries, not stop at "not found".
    node = "https://g-test.example/constraint/CN-0000abcd"
    rows = [{"id": node, "labels": [showcase_app.CONSTRAINT], "props": {},
             "session_id": "https://g-test.example/session/s-1"}]
    monkeypatch.setattr(showcase_app, "read_query",
                        lambda c, p=None: client.calls.append((c, p)) or rows)
    monkeypatch.setitem(showcase_app._cards_cache, "data", None)
    for path in _READ_ROUTES:
        client.get(path)
    assert len(client.calls) > 20
    for cypher, _p in client.calls:
        assert not re.search(r"\b(CREATE|MERGE|SET|DELETE|REMOVE|DROP|LOAD|FOREACH)\b",
                             cypher), cypher


@pytest.mark.parametrize("page", ["index.html", "wiki.html", "graph.html"])
def test_the_pages_offer_no_edit_or_rating(page):
    src = _page_source(page)
    for gone in ("/api/rate", "/edit", "rateGap", "wikiSaveEdit", "expected_version",
                 "editBtn", "wpEditText"):
        assert gone not in src, f"{page}: {gone}"
    # The only POST a page sends is to an onboarding placeholder.
    for m in re.finditer(r'method:\s*"POST"', src):
        assert "/api/onboarding/" in src[max(0, m.start() - 200):m.start()]


def test_a_wiki_error_is_a_json_500(client, monkeypatch):
    # FastAPI has no app.logger: the handler must log with a module logger.
    from integrations.showcase import wiki

    def boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(wiki, "wiki_index", boom)
    r = client.get("/api/wiki/index")
    assert r.status_code == 500
    assert r.json() == {"error": "Internal server error"}


def test_cross_pollination_is_gone(client):
    # memory:retrievedInto is never written by the core, so the panel was
    # always empty; the route, the Travel section and the moments fields went.
    assert client.get("/api/crosspollination").status_code == 404
    for name in ("app.py", "wiki.py"):
        assert "retrievedInto" not in (SHOWCASE / name).read_text()
    page = _page_source("index.html")
    for gone in ("crosspollination", 'data-section="travel"', "into_scopes",
                 "cross_pollinated", "section-travel"):
        assert gone not in page, gone


@pytest.mark.parametrize("page", ["graph.html", "index.html"])
def test_graph_explorer_reports_a_failed_load(page):
    # A 400 from /api/graph (or a network error) must show on the status line,
    # not leave the page on "loading…" with d.nodes undefined.
    src = (SHOWCASE / "static" / page).read_text()
    body = src[src.index("async function load("):]
    body = body[:body.index("d.nodes.map")]
    assert "!res.ok || d.error" in body and "could not load the graph" in body


@pytest.mark.parametrize("page", ["graph.html", "index.html"])
def test_graph_explorer_escapes_graph_values(page):
    # Titles, labels and ids come from the graph, which many agents write:
    # none may reach innerHTML unescaped. d3 .text() sets textContent, so
    # those lines are safe and skipped.
    src = "\n".join(line for line in
                    (SHOWCASE / "static" / page).read_text().splitlines()
                    if ".text(" not in line)
    for raw in ("${s.id}", "${s.name}", "${d.kind}", "${d.label}", "${d.ref}",
                "${l.rel}", "${other.kind}", "${(other.label||other.ref)",
                "</span>${k} "):
        assert raw not in src, f"{page}: unescaped {raw}"


# ── loopback only ───────────────────────────────────────────────────────

def test_requests_from_another_machine_are_refused(showcase_app):
    from fastapi.testclient import TestClient
    c = TestClient(showcase_app.app, base_url="http://127.0.0.1:8900",
                   client=("10.0.0.5", 50000))
    assert c.get("/healthz").status_code == 403
    assert c.post("/api/onboarding/seed-apply", json={}).status_code == 403


@pytest.mark.parametrize("host", ["evil.example", "10.0.0.5", "testserver"])
def test_non_loopback_host_header_is_refused(showcase_app, host):
    """DNS rebinding: a page on another site that resolves its name to
    127.0.0.1 still sends its own name in the Host header."""
    from fastapi.testclient import TestClient
    c = TestClient(showcase_app.app, base_url=f"http://{host}:8900",
                   client=("127.0.0.1", 50000))
    assert c.get("/healthz").status_code == 403


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "[::1]"])
def test_loopback_host_names_are_served(showcase_app, host):
    from fastapi.testclient import TestClient
    c = TestClient(showcase_app.app, base_url=f"http://{host}:8900",
                   client=("127.0.0.1", 50000))
    assert c.get("/healthz").status_code == 200


# ── cross-site request forgery ──────────────────────────────────────────
# A page on another site can POST to the showcase from the user's browser:
# the request comes from loopback and carries a loopback Host header, so the
# loopback check alone admits it. A text/plain POST is a CORS simple request
# and is sent without a preflight. The showcase has no write route now; the
# middleware still refuses such requests, so a route added later is covered.
# The onboarding placeholders answer 501 when a request reaches them.

_POST = "/api/onboarding/seed-apply"
_ATTACK = json.dumps({"roots": ["~"]})


@pytest.mark.parametrize("headers", [
    {"Origin": "https://evil.example"},
    {"Origin": "null"},                      # sandboxed frame, file:// page
    {"Origin": "http://127.0.0.1:3000"},     # another server on this machine
    {"Origin": "http://localhost:8900.evil.example"},
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},         # another port on localhost
])
@pytest.mark.parametrize("ctype", ["text/plain", "application/json"])
def test_a_cross_origin_post_is_refused(client, headers, ctype):
    r = client.post(_POST, content=_ATTACK, headers={"Content-Type": ctype, **headers})
    assert r.status_code == 403, r.text
    assert r.json() == {"error": "cross-origin requests are refused"}


@pytest.mark.parametrize("headers", [
    {},                                                   # curl
    {"Origin": "http://127.0.0.1:8900", "Sec-Fetch-Site": "same-origin"},
    {"Sec-Fetch-Site": "none"},                           # typed by the user
])
def test_a_same_origin_post_reaches_the_route(client, headers):
    r = client.post(_POST, content=_ATTACK, headers={
        "Content-Type": "application/json", **headers})
    assert r.status_code == 501, r.text


def test_cross_site_navigation_is_served(client):
    # A link to the showcase from another page is a cross-site GET; reads
    # are not refused (and no CORS headers are sent, so a script cannot read
    # the response).
    r = client.get("/healthz", headers={"Sec-Fetch-Site": "cross-site",
                                        "Origin": "https://evil.example"})
    assert r.status_code == 200
    assert "access-control-allow-origin" not in r.headers


# ── scope runs: computed from Episodes ──────────────────────────────────

G = "https://g-test.example"
S1, S2 = f"{G}/session/s-0000000000a1", f"{G}/session/s-0000000000a2"
SC_A, SC_B = f"{G}/scope/S-0000000a", f"{G}/scope/S-0000000b"


def _ep(session, n, minute, scopes):
    return {"session": session, "episode": f"{G}/episode/E-0000{n:04x}",
            "created": f"2026-11-02T10:{minute:02d}:00Z",
            "scopes": scopes, "room_posts": 0}


def test_segment_splits_on_scope_change_only():
    from integrations.showcase.scope_runs import segment
    rows = [  # given out of order: the session is ordered by created
        _ep(S1, 3, 20, [SC_B]), _ep(S1, 1, 0, [SC_A]), _ep(S1, 2, 10, [SC_A]),
        _ep(S1, 4, 50, [SC_A]),  # long gap: no split for it
        _ep(S1, 5, 55, [SC_A]),
    ]
    runs = segment(rows)
    assert [(r["scope"], r["turns"]) for r in runs] == [(SC_A, 2), (SC_B, 1), (SC_A, 2)]
    assert [r["position"] for r in runs] == [1, 2, 3]
    assert all(r["runs_in_session"] == 3 for r in runs)
    first, _, last = runs
    assert (first["start"], first["end"]) == ("2026-11-02T10:00:00Z", "2026-11-02T10:10:00Z")
    assert first["span_s"] == 600.0 and runs[1]["span_s"] == 0.0
    assert (last["start"], last["end"]) == ("2026-11-02T10:50:00Z", "2026-11-02T10:55:00Z")


def test_segment_keeps_sessions_apart_and_unscoped_turns_split():
    from integrations.showcase.scope_runs import segment
    runs = segment([_ep(S1, 1, 0, [SC_A]), _ep(S1, 2, 5, []), _ep(S1, 3, 9, [SC_A]),
                    _ep(S2, 4, 1, [SC_A])])
    by_session = {}
    for r in runs:
        by_session.setdefault(r["session"], []).append(r["scope"])
    assert by_session == {S1: [SC_A, None, SC_A], S2: [SC_A]}


def test_segment_flags_an_episode_in_two_scopes():
    from integrations.showcase.scope_runs import segment
    (run,) = segment([_ep(S1, 1, 0, [SC_B, SC_A])])
    assert run["scope"] == SC_A and run["ambiguous_scope"] is True


def _fake_graph(showcase_app, monkeypatch, client, episodes):
    def fake_raw(cypher, params=None):
        client.calls.append((cypher, params))
        if "AS room_posts" in cypher:
            return episodes
        if "AS task_types" in cypher:
            return [{"session": S1, "agent_id": f"{G}/actor/AG-0000abcd",
                     "agent": "victor-agent", "person": "tester", "task_id": None,
                     "task": None, "task_types": []}]
        if "AS name" in cypher:
            return [{"id": SC_A, "name": "alpha"}, {"id": SC_B, "name": "beta"}]
        return []
    monkeypatch.setattr(showcase_app, "read_query", fake_raw)


def test_scope_runs_endpoint(client, showcase_app, monkeypatch):
    room_post = {**_ep(S1, 9, 30, [SC_A]), "room_posts": 1}
    _fake_graph(showcase_app, monkeypatch, client,
                [_ep(S1, 1, 0, [SC_A]), _ep(S1, 2, 10, [SC_B]), room_post])
    d = client.get("/api/scope-runs?window=all").json()
    assert [(r["scope"], r["position"]) for r in d["runs"]] == [("beta", 2), ("alpha", 1)]
    run = d["runs"][0]
    assert run["agent"] == "victor-agent" and run["person"] == "tester"
    assert run["scope_id"] == "scope/S-0000000b" and run["session"] == "session/s-0000000000a1"
    assert d["summary"] == {"runs": 2, "turns": 2, "sessions": 1, "multi_scope_sessions": 1,
                            "scopes": 2, "agents": 1}
    assert "NEPTUNE_MEMORY_EPISODE_STORAGE" in d["note"]
    # Read-only, and every query reads Episodes, Sessions or names: no run nodes.
    for cypher, _ in client.calls:
        assert not any(w in cypher for w in ("CREATE", "MERGE", "SET ", "DELETE"))
        assert "ScopeRun" not in cypher and "runId" not in cypher


def test_scope_runs_window(client, showcase_app, monkeypatch):
    _fake_graph(showcase_app, monkeypatch, client, [])
    client.get("/api/scope-runs")  # default 30d
    (params,) = [p for c, p in client.calls if "AS room_posts" in c]
    assert params["since"].endswith("T00:00:00Z")
    client.get("/api/scope-runs?window=all")
    assert [p for c, p in client.calls if "AS room_posts" in c][-1] is None
    client.get("/api/scope-runs?window=bogus")  # falls back to 30d
    assert "since" in [p for c, p in client.calls if "AS room_posts" in c][-1]


def test_scope_runs_in_one_scope_keep_their_session_position(client, showcase_app, monkeypatch):
    _fake_graph(showcase_app, monkeypatch, client,
                [_ep(S1, 1, 0, [SC_A]), _ep(S1, 2, 10, [SC_B]), _ep(S1, 3, 20, [SC_A])])
    d = client.get("/api/scopes/S-0000000b/runs").json()
    assert [(r["scope_id"], r["position"], r["runs_in_session"]) for r in d["runs"]] == \
        [("scope/S-0000000b", 2, 3)]
    (params,) = [p for c, p in client.calls if "AS room_posts" in c]
    assert params["scope"].endswith("/scope/S-0000000b")


# ── task types: from Task tags ──────────────────────────────────────────

def test_task_types_count_tasks_by_tag(client, showcase_app, monkeypatch):
    def fake_raw(cypher, params=None):
        return [{"task": "t1", "types": ["bug-fixing"], "scopes": ["alpha"]},
                {"task": "t2", "types": [], "scopes": ["alpha"]},
                {"task": "t3", "types": ["bug-fixing", "review"], "scopes": []}]
    monkeypatch.setattr(showcase_app, "read_query", fake_raw)
    d = client.get("/api/task-types").json()
    assert (d["total_tasks"], d["classified_tasks"]) == (3, 2)
    assert d["totals"] == {"bug-fixing": 2, "(unclassified)": 1, "review": 1}
    assert d["by_scope"] == {"alpha": {"bug-fixing": 1, "(unclassified)": 1}}


# ── cost: the extension point ───────────────────────────────────────────

@pytest.fixture
def cost_source(showcase_app):
    """cost.py's registry, restored to the app's own source afterwards."""
    from integrations.showcase import cost
    yield cost
    cost.register_provider(showcase_app._usage_source)


def test_the_app_registers_the_telemetry_usage_source(client, showcase_app):
    from integrations.showcase import cost
    assert cost._provider is showcase_app._usage_source
    d = client.get("/api/cost").json()
    assert d["available"] is True and d["source"].startswith("TurnUsage")


def test_cost_is_not_available_without_a_source(client, cost_source):
    cost_source.register_provider(None)
    d = client.get("/api/cost").json()
    assert d["available"] is False and "not available" in d["note"]
    assert d["rows"] == [] and d["dimensions"] == [] and d["metrics"] == []
    assert client.calls == []  # nothing is read from the graph for it


def test_cost_shows_what_a_registered_source_returns(client, cost_source):
    seen = {}

    def source(window, scope_id):
        seen.update(window=window, scope_id=scope_id)
        return {"source": "test", "dimensions": [{"key": "scope", "label": "Scope"}],
                "metrics": [{"key": "usd", "label": "Cost", "unit": "USD"}],
                "rows": [{"dimensions": {"scope": "alpha", "extra": "dropped"},
                          "metrics": {"usd": 1.5, "other": 2, "bad": "x"}}],
                "unexpected": "dropped"}

    cost_source.register_provider(source)
    d = client.get("/api/cost?window=7d&scope_id=S-0000abcd").json()
    assert seen == {"window": "7d", "scope_id": "S-0000abcd"}
    assert d["available"] is True and d["source"] == "test" and "unexpected" not in d
    assert d["rows"] == [{"dimensions": {"scope": "alpha"}, "metrics": {"usd": 1.5}}]
    assert d["metrics"] == [{"key": "usd", "label": "Cost", "unit": "USD"}]


def test_a_failing_cost_source_does_not_break_the_page(client, cost_source):
    def source(window, scope_id):
        raise RuntimeError("secret detail")

    cost_source.register_provider(source)
    r = client.get("/api/cost")
    assert r.status_code == 200 and r.json()["available"] is False
    assert "secret detail" not in r.text


def test_a_failing_cost_source_is_logged(client, cost_source, caplog):
    def source(window, scope_id):
        raise RuntimeError("secret detail")

    cost_source.register_provider(source)
    with caplog.at_level("ERROR", logger=cost_source.__name__):
        client.get("/api/cost")
    assert any(rec.exc_info and "secret detail" in str(rec.exc_info[1])
               for rec in caplog.records)


# ── cost: agent usage from telemetry (usage.py) ─────────────────────────

_GRAPH = "g-example001"
_SCOPE = "S-0000abcd"
_OTHER = "S-0000beef"


def _rec(tool, ts, component="hooks", duration=0, **props):
    return {"_aws": {"Timestamp": ts}, "Component": component, "Tool": tool,
            "Status": "success", "Duration": duration, **props}


def _write(root, ts, name, records):
    import datetime
    day = datetime.datetime.fromtimestamp(ts / 1000, datetime.timezone.utc).strftime("%Y-%m-%d")
    d = root / _GRAPH / "someone" / "host-1" / day / "ab"
    d.mkdir(parents=True, exist_ok=True)
    path = d / name
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return path


@pytest.fixture
def telemetry(monkeypatch, tmp_path):
    root = tmp_path / "telemetry"
    root.mkdir()
    monkeypatch.setenv("NEPTUNE_MEMORY_TELEMETRY_DIR", str(root))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", _GRAPH)
    return root


def _now_ms():
    import time
    return int(time.time() * 1000)


def _rows(d):
    return {(r["dimensions"]["scope"], r["dimensions"]["engine"], r["dimensions"]["model"]):
            r["metrics"] for r in d["rows"]}


def test_usage_totals_turns_tokens_credits_and_server_calls(client, showcase_app,
                                                            telemetry, monkeypatch):
    now = _now_ms()
    _write(telemetry, now, "s1.jsonl", [
        # A Claude Code turn with two models: tokens by slot, the turn to its main model.
        _rec("TurnUsage", now - 5000, duration=120000, scope_id=_SCOPE, engine="claude-code",
             model="model-a", input_tokens=110, output_tokens=22, cached_input_tokens=5,
             cache_creation_input_tokens=1, model_count=2,
             model_1="model-a", model_1_input_tokens=100, model_1_output_tokens=20,
             model_1_cached_input_tokens=5, model_1_cache_creation_input_tokens=1,
             model_2="model-b", model_2_input_tokens=10, model_2_output_tokens=2,
             model_2_cached_input_tokens=0, model_2_cache_creation_input_tokens=0),
        # More models than slots: the rest stays with the main model.
        _rec("TurnUsage", now - 4000, duration=60000, scope_id=_SCOPE, engine="claude-code",
             model="model-a", input_tokens=50, output_tokens=0, model_count=4,
             model_slots_partial=True, model_1="model-a", model_1_input_tokens=40),
        # A kiro turn: no tokens; its credits arrive twice, with the next Stop.
        _rec("TurnUsage", now - 3000, duration=30000, scope_id=_OTHER, engine="kiro-v3",
             model="model-k", kiro_turn_id="turn-0001"),
        _rec("TurnCredits", now - 2000, kiro_turn_id="turn-0001", credits=0.25,
             scope_id=_SCOPE, engine="kiro-v3"),
        _rec("TurnCredits", now - 1000, kiro_turn_id="turn-0001", credits=0.5,
             scope_id=_SCOPE, engine="kiro-v3"),
        # Credits whose turn record is not on this machine.
        _rec("TurnCredits", now - 1000, kiro_turn_id="turn-0002", credits=1,
             scope_id=_SCOPE, engine="kiro-v3"),
        # A turn with no scope and no model (kiro-v2).
        _rec("TurnUsage", now - 900, duration=6000, scope_id="", engine="kiro-v2"),
        # The server's own Bedrock calls.
        _rec("GraphSearch", now - 800, component="server", bedrock_embed_model="embed-1",
             bedrock_embed_input_tokens=7),
        _rec("EpisodeCreate", now - 700, component="server", bedrock_embed_model="embed-1",
             bedrock_embed_input_tokens=3, bedrock_summary_model="sum-1",
             bedrock_summary_input_tokens=30, bedrock_summary_output_tokens=4),
        _rec("GraphSearch", now - 600, component="server"),  # no Bedrock call
        _rec("HookExecution", now - 500),                    # not usage
    ])

    def fake(cypher, params=None):
        if "coalesce(n." in cypher:
            return [{"id": i, "name": "alpha" if i.endswith(_SCOPE) else "beta"}
                    for i in params["ids"]]
        return []

    monkeypatch.setattr(showcase_app, "read_query", fake)
    # 7d, not today: records a few seconds old could fall on the previous
    # UTC day just after midnight. The windows have their own test.
    d = client.get("/api/cost?window=7d").json()
    assert d["available"] is True and d["window"] == "7d"
    rows = _rows(d)
    a = rows[("alpha", "claude-code", "model-a")]
    assert (a["turns"], a["minutes"]) == (2, 3.0)
    assert (a["input_tokens"], a["output_tokens"]) == (100 + 40 + 10, 20)
    assert (a["cached_input_tokens"], a["cache_creation_input_tokens"]) == (5, 1)
    b = rows[("alpha", "claude-code", "model-b")]
    assert (b["turns"], b["input_tokens"], b["output_tokens"]) == (None, 10, 2)
    assert a["credits"] is None  # not recorded, which is not zero
    k = rows[("beta", "kiro-v3", "model-k")]  # credits follow the turn's scope
    assert (k["turns"], k["credits"], k["input_tokens"]) == (1, 0.5, None)
    assert rows[("alpha", "kiro-v3", "(not recorded)")]["credits"] == 1
    v2 = rows[("(no scope)", "kiro-v2", "(not recorded)")]
    assert (v2["turns"], v2["minutes"]) == (1, 0.1)
    e = rows[("(server)", "server embed", "embed-1")]
    assert (e["input_tokens"], e["turns"], e["credits"]) == (10, None, None)
    assert e["cached_input_tokens"] is None
    s = rows[("(server)", "server summary", "sum-1")]
    assert (s["input_tokens"], s["output_tokens"]) == (30, 4)
    assert len(rows) == 7
    assert [m["key"] for m in d["metrics"]] == [
        "turns", "minutes", "input_tokens", "output_tokens", "cached_input_tokens",
        "cache_creation_input_tokens", "credits"]
    assert "not priced" in d["note"]


def test_usage_windows_and_the_scope_filter(client, telemetry):
    now = _now_ms()
    old = now - 40 * 86400 * 1000
    _write(telemetry, old, "old.jsonl", [
        _rec("TurnUsage", old, scope_id=_SCOPE, engine="claude-code", model="m",
             input_tokens=1000)])
    _write(telemetry, now, "new.jsonl", [
        _rec("TurnUsage", now - 1000, scope_id=_SCOPE, engine="claude-code", model="m",
             input_tokens=1),
        _rec("TurnUsage", now - 1000, scope_id=_OTHER, engine="claude-code", model="m",
             input_tokens=2),
        _rec("GraphSearch", now - 1000, component="server", bedrock_embed_model="e",
             bedrock_embed_input_tokens=3)])

    def total(url):
        return sum(r["metrics"]["input_tokens"] or 0 for r in client.get(url).json()["rows"])

    assert total("/api/cost?window=all") == 1006
    assert total("/api/cost?window=30d") == 6
    assert total("/api/cost?window=bogus") == 1006  # an unknown window is "all"
    # A scope filter (bare id or IRI) keeps that scope's turns, not the server's calls.
    assert total(f"/api/cost?window=30d&scope_id={_SCOPE}") == 1
    assert total(f"/api/cost?window=all&scope_id=https://g-test.example/scope/{_SCOPE}") == 1001


def test_usage_credits_count_in_their_turns_window(telemetry):
    # A kiro turn's credits come with the next turn, possibly the next day:
    # the credits count where the turn is, and the day before the window is
    # read to find it.
    # One fixed "now" for the window start and both reports, so the test
    # cannot straddle UTC midnight.
    from integrations.showcase import usage
    midnight = usage.since_ms("today")
    now_s = midnight / 1000 + 3600  # one hour into today
    turn_ts = midnight - 60000      # yesterday, a minute before midnight
    _write(telemetry, turn_ts, "t.jsonl", [
        _rec("TurnUsage", turn_ts, scope_id=_SCOPE, engine="kiro-v3", model="m",
             kiro_turn_id="turn-0003")])
    _write(telemetry, midnight + 60000, "c.jsonl", [
        _rec("TurnCredits", midnight + 60000, kiro_turn_id="turn-0003", credits=2,
             scope_id=_SCOPE, engine="kiro-v3")])
    assert usage.report("today", now=now_s)["rows"] == []
    (row,) = usage.report("7d", now=now_s)["rows"]
    assert row["metrics"]["credits"] == 2 and row["dimensions"]["model"] == "m"


def test_usage_with_no_records_still_shows_the_tab(client, telemetry):
    d = client.get("/api/cost").json()
    assert d["available"] is True and d["rows"] == []
    assert "No usage is recorded" in d["note"]


def test_usage_reads_no_symlinked_or_foreign_files(telemetry, tmp_path):
    from integrations.showcase import usage
    now = _now_ms()
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "x.jsonl"
    target.write_text(json.dumps(_rec("TurnUsage", now - 1000, scope_id=_SCOPE,
                                      engine="claude-code", model="m",
                                      input_tokens=9)) + "\n")
    real = _write(telemetry, now, "real.jsonl", [
        _rec("TurnUsage", now - 1000, scope_id=_SCOPE, engine="claude-code", model="m",
             input_tokens=1)])
    (real.parent / "link.jsonl").symlink_to(target)  # a symlinked file
    (real.parent.parent / "cd").symlink_to(outside, target_is_directory=True)  # a symlinked dir
    # Another graph's telemetry is not this graph's.
    other = telemetry / "g-example002" / "someone" / "host-1" / "2026-01-01" / "ab"
    other.mkdir(parents=True)
    (other / "y.jsonl").write_text(target.read_text())
    (row,) = usage.report("all")["rows"]
    assert row["metrics"]["input_tokens"] == 1


def test_usage_skips_bad_lines_and_values(telemetry):
    from integrations.showcase import usage
    now = _now_ms()
    path = _write(telemetry, now, "s.jsonl", [
        _rec("TurnUsage", now - 1000, scope_id=_SCOPE, engine="claude-code",
             model="m\u2028\x07" + "x" * 500, input_tokens=-5, output_tokens="7",
             cached_input_tokens=True),
        _rec("TurnCredits", now - 1000, kiro_turn_id="turn-0004", credits="1"),
        _rec("TurnCredits", now - 1000, credits=1),
        {"Tool": "TurnUsage", "Component": "hooks"},  # no timestamp
    ])
    with path.open("a") as f:
        f.write('{"Tool": "TurnUsage", "trunc')  # a line still being written
    (row,) = usage.report("all")["rows"]
    m = row["metrics"]
    assert (m["turns"], m["input_tokens"], m["output_tokens"], m["cached_input_tokens"],
            m["credits"]) == (1, 0, None, None, None)
    model = row["dimensions"]["model"]
    assert len(model) == usage.MAX_TEXT and model.isprintable() and model.isascii()


def test_usage_needs_a_graph_id_that_is_one_path_component(monkeypatch, tmp_path):
    from integrations.showcase import usage
    monkeypatch.setenv("NEPTUNE_MEMORY_TELEMETRY_DIR", str(tmp_path))
    for bad in ("", "../x", "a/b", ".."):
        assert usage.telemetry_root(bad) is None
    assert usage.telemetry_root("g-example001") == tmp_path / "g-example001"


def test_usage_keeps_scope_ids_when_the_name_lookup_fails(client, showcase_app,
                                                         telemetry, monkeypatch):
    now = _now_ms()
    _write(telemetry, now, "s.jsonl", [
        _rec("TurnUsage", now - 1000, scope_id=_SCOPE, engine="claude-code", model="m")])

    def fail(cypher, params=None):
        raise showcase_app.GraphError("down")

    monkeypatch.setattr(showcase_app, "read_query", fail)
    d = client.get("/api/cost").json()
    assert d["available"] is True
    assert [r["dimensions"]["scope"] for r in d["rows"]] == [_SCOPE]


def test_usage_looks_up_names_for_scope_ids_only(client, showcase_app, telemetry,
                                                monkeypatch):
    now = _now_ms()
    _write(telemetry, now, "s.jsonl", [
        _rec("TurnUsage", now - 1000, scope_id=_SCOPE, engine="claude-code", model="m"),
        _rec("TurnUsage", now - 1000, scope_id="memory:Scope", engine="claude-code",
             model="m")])
    asked = []
    monkeypatch.setattr(showcase_app, "read_query",
                        lambda c, p=None: asked.append(p) or [])
    d = client.get("/api/cost").json()
    assert asked == [{"ids": [f"https://g-test.example/scope/{_SCOPE}"]}]
    assert sorted(r["dimensions"]["scope"] for r in d["rows"]) == [_SCOPE, "memory:Scope"]


def test_usage_rereads_a_file_only_when_it_changes(telemetry, monkeypatch):
    from integrations.showcase import usage
    now = _now_ms()
    path = _write(telemetry, now, "s.jsonl", [
        _rec("TurnUsage", now - 1000, scope_id=_SCOPE, engine="claude-code", model="m",
             input_tokens=1)])
    parsed = []
    real = usage._extract
    monkeypatch.setattr(usage, "_extract", lambda r: parsed.append(1) or real(r))
    usage.report("all")
    usage.report("all")
    assert len(parsed) == 1
    with path.open("a") as f:
        f.write(json.dumps(_rec("TurnUsage", now - 500, scope_id=_SCOPE,
                                engine="claude-code", model="m", input_tokens=2)) + "\n")
    (row,) = usage.report("all")["rows"]
    assert row["metrics"]["input_tokens"] == 3 and len(parsed) == 3


def test_the_cost_table_has_totals_and_an_empty_message():
    src = _page_source("index.html")
    body = src[src.index("async function loadCost("):]
    body = body[:body.index("\n}\n")]
    assert "<tfoot>" in body and "Nothing recorded in this window." in body
    assert "esc(" in body  # every value from the source is escaped


# ── onboarding: not available in this build ─────────────────────────────

@pytest.mark.parametrize("method,path", [
    ("get", "/onboarding"), ("get", "/api/onboarding/health"),
    ("get", "/api/onboarding/harnesses"), ("get", "/api/onboarding/check-path?path=/tmp"),
    ("post", "/api/onboarding/impact"), ("post", "/api/onboarding/seed-preview"),
    ("post", "/api/onboarding/seed-apply"),
])
def test_onboarding_says_not_available(client, method, path):
    r = getattr(client, method)(path)
    assert r.status_code == 501
    assert "not available in this build" in r.text


def test_onboarding_health_keeps_the_panel_shape(client):
    d = client.get("/api/onboarding/health").json()
    assert d["overall"] == "unknown" and d["counts"]["unknown"] == 1
    (group,) = d["groups"]
    assert group["checks"][0]["status"] == "unknown"


@pytest.mark.parametrize("path", ["/api/cards", "/api/inspect/decision/D-0000abcd"])
def test_an_unexpected_error_is_logged(client, showcase_app, monkeypatch, caplog, path):
    # A catch-all 500 must leave a traceback in the server log, and show
    # nothing of the error to the page.
    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(showcase_app, "read_query", boom)
    monkeypatch.setitem(showcase_app._cards_cache, "data", None)
    with caplog.at_level("ERROR", logger=showcase_app.__name__):
        r = client.get(path)
    assert r.status_code == 500, r.text
    assert "boom" not in r.text
    assert any(rec.exc_info and "boom" in str(rec.exc_info[1]) for rec in caplog.records)


@pytest.mark.parametrize("path,target", [
    ("/api/wiki/index", "wiki_index"),
    ("/api/wiki/page/constraint/CN-0000abcd", "wiki_page"),
])
def test_a_graph_error_in_a_wiki_route_is_a_400(client, monkeypatch, path, target):
    # The wiki routes' catch-all must not turn a GraphError into a 500.
    from integrations.showcase import wiki
    from neptune_memory.graph import GraphError

    def fail(*a, **k):
        raise GraphError("secret detail")

    monkeypatch.setattr(wiki, target, fail)
    r = client.get(path)
    assert r.status_code == 400, r.text
    assert r.json() == {"error": "graph query failed"}


@pytest.mark.parametrize("path", [
    "/api/cards", "/api/inspect/decision/D-0000abcd", "/api/scope-runs",
    "/api/scopes/S-0000abcd/runs", "/api/task-types", "/api/graph?scope=S-0000abcd",
    "/api/wiki/page/constraint/CN-0000abcd",
])
def test_every_route_gives_the_same_graph_error_answer(client, showcase_app, monkeypatch,
                                                       caplog, path):
    # One answer for a GraphError, from the app-level handler, which also logs it.
    from neptune_memory.graph import GraphError

    def fail(*a, **k):
        raise GraphError("secret detail")

    monkeypatch.setattr(showcase_app, "read_query", fail)
    monkeypatch.setitem(showcase_app._cards_cache, "data", None)
    with caplog.at_level("WARNING", logger=showcase_app.__name__):
        r = client.get(path)
    assert r.status_code == 400, r.text
    assert r.json() == {"error": "graph query failed"}
    assert any("secret detail" in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize("asked,sent", [("100000", 1000), ("-5", 1), ("0", 1), ("40", 40)])
def test_graph_limit_is_bounded(client, asked, sent):
    client.get(f"/api/graph?scope=S-0000abcd&limit={asked}")
    limits = [p["limit"] for _c, p in client.calls if p and "limit" in p]
    assert limits == [sent]


def test_a_failed_procedure_body_is_logged(showcase_app, monkeypatch, caplog):
    # The page falls back to the abstract, and the failure is in the log.
    from integrations.showcase import wiki
    from neptune_memory import server

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(server, "ProcedureGet", boom)
    with caplog.at_level("ERROR", logger=wiki.__name__):
        assert wiki._procedure_body("https://g-test.example/procedure/PR-0000abcd") is None
    assert any(rec.exc_info and "boom" in str(rec.exc_info[1]) for rec in caplog.records)

    monkeypatch.setattr(server, "ProcedureGet", lambda *a, **k: json.dumps({"error": "gone"}))
    caplog.clear()
    with caplog.at_level("WARNING", logger=wiki.__name__):
        assert wiki._procedure_body("https://g-test.example/procedure/PR-0000abcd") is None
    assert any("gone" in rec.getMessage() for rec in caplog.records)


def _page_source(page):
    return (SHOWCASE / "static" / page).read_text()


@pytest.mark.parametrize("page", ["index.html", "wiki.html", "graph.html"])
def test_inline_handlers_pass_values_as_json(page):
    # esc() output inside a quoted JS string in an onclick attribute is not
    # safe: the HTML parser decodes &#39; back to ' before the handler runs.
    # Values go in through jsArg() (a JSON literal) instead.
    import re
    src = _page_source(page)
    assert not re.search(r"""on[a-z]+="[^"]*'\$\{""", src)


def test_the_provenance_drawer_marks_its_links_as_html():
    # A graph value that happens to start with "<a" must still be escaped.
    src = _page_source("index.html")
    assert 'v.startsWith("<a")' not in src and "v.html ? v.html : esc(v)" in src
    assert 'id="prov-${esc(idSuffix)}"' in src


def test_api_calls_check_the_response():
    # Every awaited API GET goes through getJSON (a non-2xx or {error} answer
    # is an exception), and no failure is swallowed without a trace.
    src = _page_source("index.html")
    assert ".then(r => r.json())" not in src.replace('fetch("/healthz").then(r => r.json())', "")
    assert ".then(x => x.json())" not in src
    assert "/* silent */" not in src and ".catch(()=>{})" not in src


def test_wiki_index_failure_is_shown():
    src = _page_source("wiki.html")
    body = src[src.index("async function loadIndex("):]
    body = body[:body.index("renderToc();")]
    assert "!r.ok" in body and "Could not load the wiki" in body


def test_wiki_page_reads_status_and_scope_from_edges(client, showcase_app, monkeypatch):
    # memory:status and the scope are edges; properties(n) has neither.
    node = "https://g-test.example/constraint/CN-0000abcd"
    V = "http://aws.amazon.com/neptune/memory/vocab#"

    def fake_raw(cypher, params=None):
        if "labels(n) AS labels, properties(n) AS props" in cypher:
            return [{"id": node, "labels": [V + "Constraint"],
                     "props": {"http://purl.org/dc/terms/description": "a rule"}}]
        if "AS statuses" in cypher:
            assert params == {"id": node}
            return [{"statuses": [V + "status-active"], "scopes": ["beta", "alpha"]}]
        return []

    monkeypatch.setattr(showcase_app, "read_query", fake_raw)
    p = client.get("/api/wiki/page/constraint/CN-0000abcd").json()
    assert p["status"] == "active" and p["scope"] == "alpha, beta"
    assert "editable" not in p and "version" not in p


def test_wiki_page_without_status_or_scope(client, showcase_app, monkeypatch):
    node = "https://g-test.example/constraint/CN-0000abcd"

    def fake_raw(cypher, params=None):
        if "labels(n) AS labels, properties(n) AS props" in cypher:
            return [{"id": node, "labels": [], "props": {}}]
        if "AS statuses" in cypher:
            return [{"statuses": [], "scopes": []}]
        return []

    monkeypatch.setattr(showcase_app, "read_query", fake_raw)
    p = client.get("/api/wiki/page/constraint/CN-0000abcd").json()
    assert p["status"] is None and p["scope"] is None


def test_wiki_open_page_reports_a_failed_load():
    # A network failure or a non-404 error is shown; only a 404 is "not found".
    src = (SHOWCASE / "static" / "wiki.html").read_text()
    body = src[src.index("async function openPage("):]
    body = body[:body.index("renderPage(p);")]
    assert "catch(e)" in body and "r.status === 404" in body and "!r.ok || p.error" in body


def test_cards_do_not_read_the_removed_scope_property():
    # memory:scope was removed (ARCHITECTURE.md): scope is the isPartOf edge.
    src = (SHOWCASE / "app.py").read_text()
    assert "c.`{V}scope`" not in src and '"scope": r.get("scope")' not in src
    assert "c.scope" not in (SHOWCASE / "static" / "index.html").read_text()


def _rows_for(marker, rows):
    def fake_raw(cypher, params=None):
        return rows if marker in cypher else []
    return fake_raw


def test_one_row_per_prefers_values_and_is_order_free(showcase_app):
    one = showcase_app._one_row_per
    a = {"id": "x", "session_id": None, "origin_project": "beta"}
    b = {"id": "x", "session_id": "s-1", "origin_project": "beta"}
    c = {"id": "x", "session_id": "s-1", "origin_project": "alpha"}
    d = {"id": "y", "session_id": None, "origin_project": None}
    prefer = ("session_id", "origin_project")
    assert one([a, b, c, d], "id", prefer) == [c, d]
    assert one([d, c, b, a], "id", prefer) == [d, c]


_PROJECTS_QUERY = "length(path) AS hops"
_P = "https://g-test.example/scope/S-"


def _proj(nid, pid, label, hops, workspace=False):
    return {"id": nid, "pid": _P + pid, "plabel": label, "hops": hops,
            "rank": 1 if workspace else 0}


@pytest.mark.parametrize("order", [1, -1])
def test_the_nearest_project_is_chosen_the_same_way_every_time(showcase_app, monkeypatch,
                                                               order):
    # A Feature two levels under a Project, and the same item directly in
    # another Project: the nearest wins; ties go to the smaller label, then
    # id; a Workspace counts only when there is no Project. Row order does
    # not matter.
    rows = [_proj("x", "0000000a", "far", 2), _proj("x", "0000000b", "beta", 1),
            _proj("x", "0000000c", "alpha", 1),
            _proj("y", "0000000d", "ws", 0, workspace=True), _proj("y", "0000000e", "p", 3),
            _proj("z", "0000000f", "only-ws", 0, workspace=True)][::order]
    monkeypatch.setattr(showcase_app, "read_query", _rows_for(_PROJECTS_QUERY, rows))
    got = showcase_app._origin_projects(showcase_app.CONSTRAINT)
    assert got == {"x": (_P + "0000000c", "alpha"), "y": (_P + "0000000e", "p"),
                   "z": (_P + "0000000f", "only-ws")}


def test_the_project_walk_goes_up_skos_narrower(showcase_app, monkeypatch):
    seen = []
    monkeypatch.setattr(showcase_app, "read_query",
                        lambda c, p=None: seen.append(c) or [])
    showcase_app._origin_projects(showcase_app.CONSTRAINT)
    (cypher,) = seen
    from neptune_memory.server import MAX_SCOPE_DEPTH
    assert (f"-[:`http://www.w3.org/2004/02/skos/core#narrower`*0..{MAX_SCOPE_DEPTH}]->(s)"
            in cypher)
    assert "http://aws.amazon.com/neptune/memory/vocab#Project" in cypher
    # A Focus scope is a working set, not where an item comes from.
    assert "WHERE NOT s:`http://aws.amazon.com/neptune/memory/vocab#Focus`" in cypher


@pytest.mark.parametrize("marker,key,base", [
    ("MATCH (c:`http://aws.amazon.com/neptune/memory/vocab#Constraint`) ", "learning",
     {"learning": "a rule"}),
    ("MATCH (d:`http://aws.amazon.com/neptune/memory/vocab#Decision`) ", "question",
     {"question": "why?"}),
    ("MATCH (p:`http://aws.amazon.com/neptune/memory/vocab#Procedure`) ", "title",
     {"title": "a playbook"}),
    ("MATCH (i:`https://vocab.methodandstructure.com/ibis#Issue`) ", "question",
     {"question": "which?", "positions_raw": [], "args_raw": []}),
])
def test_a_card_shows_its_nearest_project(client, showcase_app, monkeypatch, marker, key, base):
    nid = "https://g-test.example/x/X-1"
    card_rows = [{"id": nid, **base}]
    proj_rows = [_proj(nid, "0000000b", "beta", 1), _proj(nid, "0000000a", "alpha", 0)]

    def fake_raw(cypher, params=None):
        if _PROJECTS_QUERY in cypher:
            return proj_rows
        return card_rows if cypher.startswith(marker) else []

    monkeypatch.setattr(showcase_app, "read_query", fake_raw)
    monkeypatch.setitem(showcase_app._cards_cache, "data", None)
    cards = [c for c in client.get("/api/cards").json()["cards"] if c["id"] == nid]
    assert len(cards) == 1
    assert cards[0]["origin_project"] == "alpha" and cards[0]["origin_scope_id"] == "S-0000000a"


def test_procedure_cards_count_runs_from_execution_count(client, showcase_app, monkeypatch):
    from neptune_memory.vocab import MEMORY_EXECUTION_COUNT
    marker = "MATCH (p:`http://aws.amazon.com/neptune/memory/vocab#Procedure`) "
    nid = "https://g-test.example/procedure/PR-0000abcd"
    seen = []

    def fake_raw(cypher, params=None):
        if cypher.startswith(marker):
            seen.append(cypher)
            return [{"id": nid, "title": "a playbook", "run_count": 7}]
        return []

    monkeypatch.setattr(showcase_app, "read_query", fake_raw)
    monkeypatch.setitem(showcase_app._cards_cache, "data", None)
    (card,) = [c for c in client.get("/api/cards").json()["cards"] if c["id"] == nid]
    assert card["run_count"] == 7 and card["injection_count"] == 0
    (cypher,) = seen
    assert f"p.`{MEMORY_EXECUTION_COUNT}` AS run_count" in cypher


def test_the_page_reads_only_counts_the_api_sends():
    # retrieval_count was read by the page but never sent; runs come from run_count.
    src = _page_source("index.html")
    assert "retrieval_count" not in src and "reuseGapFindings" not in src
    app_src = (SHOWCASE / "app.py").read_text()
    for field in set(re.findall(r"\bc\.(\w+_count)\b|\bp\.(\w+_count)\b", src)):
        name = next(f for f in field if f)
        assert f'"{name}"' in app_src, name


def test_the_card_queries_have_no_project_columns(client, showcase_app, monkeypatch):
    # The project comes from _origin_projects, so the card queries no longer
    # join Projects (which made a row per Project).
    monkeypatch.setitem(showcase_app._cards_cache, "data", None)
    client.get("/api/cards")
    from neptune_memory.vocab import MEMORY_PROJECT, MEMORY_WORKSPACE
    for cypher, _p in client.calls:
        if _PROJECTS_QUERY not in cypher:
            assert MEMORY_PROJECT not in cypher and MEMORY_WORKSPACE not in cypher, cypher


@pytest.mark.parametrize("label,statuses", [
    ("Constraint", ["status-deprecated"]),
    ("Procedure", ["status-deprecated"]),
    ("Decision", ["status-deprecated", "status-superseded"]),
])
def test_retired_items_are_not_cards(client, showcase_app, monkeypatch, label, statuses):
    # Filter on "is retired", never on "has a status": a missing status edge
    # means active (ARCHITECTURE.md).
    monkeypatch.setitem(showcase_app._cards_cache, "data", None)
    client.get("/api/cards")
    V = "http://aws.amazon.com/neptune/memory/vocab#"
    (cypher,) = [c for c, _p in client.calls
                 if re.match(rf"MATCH \(\w+:`{re.escape(V + label)}`\) WHERE", c)]
    for st in statuses:
        assert f"-[:`{V}status`]->({{id: '{V}{st}'}})" in cypher
        assert "NOT (" in cypher
    assert "IS NULL" not in cypher.split("OPTIONAL MATCH")[0]


def test_issues_are_cards_whatever_their_status(client, showcase_app, monkeypatch):
    monkeypatch.setitem(showcase_app._cards_cache, "data", None)
    client.get("/api/cards")
    (cypher,) = [c for c, _p in client.calls
                 if c.startswith("MATCH (i:`https://vocab.methodandstructure.com/ibis#Issue`)")]
    assert "status-deprecated" not in cypher


def test_procedure_versions_are_counted_on_the_version_edge(client, showcase_app, monkeypatch):
    # iana:version-history points from a ProcedureVersion to its Procedure.
    monkeypatch.setitem(showcase_app._cards_cache, "data", None)
    client.get("/api/cards")
    (cypher,) = [c for c, _p in client.calls if "version-history" in c]
    assert ("OPTIONAL MATCH (v)-[:`http://www.iana.org/assignments/relation/version-history`]"
            "->(p)") in cypher


@pytest.mark.parametrize("page", ["graph.html", "index.html"])
def test_graph_reload_stops_the_old_simulation(page):
    src = (SHOWCASE / "static" / page).read_text()
    i = src.index("sim = d3.forceSimulation(NODES)")
    assert "if (sim) sim.stop();" in src[i - 120:i]


def test_moments_are_one_row_per_memory(client, showcase_app, monkeypatch):
    # The query groups by the node alone (LIMIT 15 counts memories, not rows),
    # and a memory with two authors or Issues reads the same every time: the
    # smallest of each. Its project is the nearest one (_origin_projects).
    seen = []
    nid = "https://g-test.example/constraint/CN-1"

    def fake_raw(cypher, params=None):
        if _PROJECTS_QUERY in cypher:
            return [_proj(nid, "0000000b", "beta", 1), _proj(nid, "0000000a", "alpha", 1)]
        if "AS authors" in cypher and "Constraint" in cypher and not seen:
            seen.append(cypher)
            return [{"id": nid, "title": "t", "uses": 3,
                     "authors": ["bob", None, "amy"],
                     "issues": [[None, None, ""],
                                ["https://g-test.example/issue/I-b", "B", ""],
                                ["https://g-test.example/issue/I-a", "A", ""]]}]
        return []

    monkeypatch.setattr(showcase_app, "read_query", fake_raw)
    m = client.get("/api/moments").json()["moments"]
    assert len(m) == 1
    assert m[0]["author"] == "amy" and m[0]["origin_project"] == "alpha"
    assert m[0]["derived_from"] == {"ref": "issue/I-a", "title": "A"}
    assert "into_scopes" not in m[0] and "cross_pollinated" not in m[0]
    ret = seen[0][seen[0].rindex("RETURN"):]
    plain = re.sub(r"collect\(DISTINCT (?:[^()]|\([^()]*\))*\)", "", ret)
    assert not re.search(r"\b(ag|iss|proj|sc|i)\.", plain), plain
    assert "ORDER BY uses DESC, id LIMIT 15" in ret


def test_a_moment_without_optional_values(client, showcase_app, monkeypatch):
    def fake_raw(cypher, params=None):
        if "AS authors" in cypher and "Constraint" in cypher:
            return [{"id": "https://g-test.example/constraint/CN-1", "title": "t", "uses": 1,
                     "authors": [], "issues": [[None, None, ""]]}]
        return []

    monkeypatch.setattr(showcase_app, "read_query", fake_raw)
    m = client.get("/api/moments").json()["moments"][0]
    assert m["author"] is None and m["origin_project"] is None
    assert m["derived_from"] is None


# ── scopes by label, nodes by exact id, IRIs from vocab.py ──────────────

_SHOWCASE_PY = ("app.py", "wiki.py", "scope_runs.py", "cost.py", "usage.py", "backfill.py")


def test_the_showcase_uses_only_public_core_names():
    # Graph reads go through graph.read_query and graph.resolve_id; no
    # showcase module imports or calls a private (_-prefixed) core name.
    import ast
    for name in _SHOWCASE_PY:
        tree = ast.parse((SHOWCASE / name).read_text())
        core_aliases = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("neptune_memory"):
                for a in node.names:
                    assert not a.name.startswith("_"), (name, node.module, a.name)
                    if node.module == "neptune_memory":
                        core_aliases.add(a.asname or a.name)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                    and node.value.id in core_aliases):
                assert not node.attr.startswith("_"), (name, node.value.id, node.attr)


def test_no_scope_lookup_counts_a_focus_scope(client, showcase_app, monkeypatch):
    # A Focus scope is a person's working set, not where an item or a turn
    # belongs: every scope_predicate call leaves it out.
    from neptune_memory.vocab import MEMORY_FOCUS, MEMORY_PROJECT
    for name in _SHOWCASE_PY:
        for call in re.findall(r"scope_predicate\(([^)]*)\)", (SHOWCASE / name).read_text()):
            if call.strip() != "var: str, exclude: Iterable[str] = (":
                assert "exclude=[MEMORY_FOCUS]" in call, (name, call)
    seen = []
    monkeypatch.setattr(showcase_app, "read_query", lambda c, p=None: seen.append(c) or [])
    client.get("/api/scope-runs?window=all")
    (cypher,) = [c for c in seen if "AS room_posts" in c]
    assert f"sc:`{MEMORY_PROJECT}`" in cypher and f"sc:`{MEMORY_FOCUS}`" not in cypher


def test_scopes_are_found_by_their_kind_labels(showcase_app):
    from integrations.showcase import scope_runs
    from neptune_memory.vocab import MEMORY_FOCUS, SCOPE_KIND_LABELS
    for name in _SHOWCASE_PY:
        src = (SHOWCASE / name).read_text()
        assert "'/scope/'" not in src and '"/scope/"' not in src, name
    pred = scope_runs.scope_predicate("sc")
    assert all(f"sc:`{iri}`" in pred for iri in SCOPE_KIND_LABELS.values())
    assert f"`{MEMORY_FOCUS}`" not in scope_runs.scope_predicate("n", exclude=[MEMORY_FOCUS])


def test_the_scope_picker_lists_scopes_by_label(client, showcase_app, monkeypatch):
    from neptune_memory.vocab import MEMORY_FOCUS, MEMORY_PROJECT
    seen = []

    def fake_raw(cypher, params=None):
        seen.append(cypher)
        return [{"id": "https://g-test.example/scope/S-0000000b", "name": "beta", "kind": "Project"},
                {"id": "https://g-test.example/scope/S-0000000a", "name": "alpha", "kind": "Feature"}]

    monkeypatch.setattr(showcase_app, "read_query", fake_raw)
    d = client.get("/api/scopes").json()
    assert [s["name"] for s in d["scopes"]] == ["alpha", "beta"]
    assert d["scopes"][0]["id"] == "https://g-test.example/scope/S-0000000a"
    (cypher,) = seen
    assert f"n:`{MEMORY_PROJECT}`" in cypher and f"n:`{MEMORY_FOCUS}`" not in cypher.split("RETURN")[0]


def test_nodes_are_looked_up_by_their_exact_id(client):
    for name in _SHOWCASE_PY:
        assert "ENDS WITH" not in (SHOWCASE / name).read_text(), name
    for path in ("/api/node/constraint/CN-0000abcd", "/api/provenance/constraint/CN-0000abcd",
                 "/api/inspect/constraint/CN-0000abcd", "/api/annotations/constraint/CN-0000abcd",
                 "/api/wiki/page/constraint/CN-0000abcd"):
        client.calls.clear()
        client.get(path)
        params = [p for _c, p in client.calls if p]
        assert params and params[0] == {"iri": "https://g-test.example/constraint/CN-0000abcd"}, path


def test_the_node_drawer_reads_relations_of_the_node_itself(client, showcase_app, monkeypatch):
    # The field loops must not rebind the node's IRI before the relations query.
    from neptune_memory.vocab import DCTERMS_TITLE, PROV_DERIVED_FROM
    node = "https://g-test.example/constraint/CN-0000abcd"
    source = "https://g-test.example/decision/D-0000abcd"

    def fake_raw(cypher, params=None):
        client.calls.append((cypher, params))
        if "properties(n)" in cypher:
            return [{"labels": [showcase_app.CONSTRAINT],
                     "props": {DCTERMS_TITLE: "t", "https://g-test.example/x": "y"}}]
        if params == {"iri": node}:
            return [{"edge": PROV_DERIVED_FROM, "target": source,
                     "tl": [showcase_app.DECISION]}]
        return []

    monkeypatch.setattr(showcase_app, "read_query", fake_raw)
    d = client.get("/api/node/constraint/CN-0000abcd").json()
    assert [p for _c, p in client.calls] == [{"iri": node}, {"iri": node}]
    assert d["relations"] == [{"rel": "derived from", "ref": "decision/D-0000abcd",
                               "target_type": "Decision"}]


@pytest.mark.parametrize("path", ["/api/node/nonsense/zzz", "/api/wiki/page/constraint/zzz"])
def test_a_ref_this_graph_cannot_resolve_is_a_400(client, path):
    r = client.get(path)
    assert r.status_code == 400 and r.json() == {"error": "graph query failed"}
    assert client.calls == []


def test_iris_come_from_vocab_py():
    # The queries use the vocab.py constants; no showcase module spells out
    # a vocabulary namespace or class IRI itself.
    for name in _SHOWCASE_PY:
        code = "\n".join(line for line in (SHOWCASE / name).read_text().splitlines()
                         if not line.lstrip().startswith("#"))
        assert not re.search(r"https?://(?!g-)", code), name


# ── third-party code: a pinned d3, no other site ───────────────────────

_D3 = SHOWCASE / "static" / "vendor" / "d3" / "d3-7.9.2.min.js"
_D3_SHA256 = "912111098ea99503a6f4967361d2bbdc9dbf58cf9c678c8e27e5b02d1a07f0c1"


def test_d3_is_the_pinned_build_with_its_license():
    import hashlib
    assert hashlib.sha256(_D3.read_bytes()).hexdigest() == _D3_SHA256
    assert _D3.read_text()[:60].startswith("// https://d3js.org v7.9.2")
    lic = (_D3.parent / "LICENSE").read_text()
    assert "Mike Bostock" in lic and "Permission to use, copy, modify" in lic


@pytest.mark.parametrize("page", ["index.html", "graph.html"])
def test_the_graph_explorer_loads_d3_from_static(client, page):
    src = _page_source(page)
    assert '<script src="/static/vendor/d3/d3-7.9.2.min.js"></script>' in src
    assert client.get("/static/vendor/d3/d3-7.9.2.min.js").status_code == 200


@pytest.mark.parametrize("page", ["index.html", "wiki.html", "graph.html"])
def test_no_page_loads_anything_from_another_site(page):
    src = _page_source(page)
    assert not re.search(r"""<(script|link|img|iframe)\b[^>]*\b(src|href)=["']?(https?:)?//""",
                         src, re.I), page
    assert "@import" not in src and "fonts.googleapis" not in src and "IBM Plex" not in src


# ── Cost and Setup: hidden while not available ─────────────────────────

def test_cost_and_setup_are_hidden_until_available():
    src = _page_source("index.html")
    for key in ("cost", "onboarding"):
        assert re.search(rf'<button data-section="{key}" hidden>', src), key
    body = src[src.index("async function showOptionalSections("):]
    body = body[:body.index("\n}\n")]
    # Cost shows only on an explicit available: true (an error answer is not
    # available); Setup is not probed on page load.
    assert 'getJSON("/api/cost")' in body and "d.available !== true" in body
    assert "btn.hidden = false" in body and "/api/onboarding" not in body
    # The hidden ones come last, so the visible numbers have no gap.
    nav = src[src.index('id="sectionNav"'):src.index("</nav>")]
    keys = re.findall(r'data-section="(\w+)"', nav)
    assert keys[-2:] == ["cost", "onboarding"]
    # A #section- link does not open a hidden section.
    assert "if (b && !b.hidden) b.click();" in src


# ── backfill section ────────────────────────────────────────────────────
# Made-up ids throughout: no real project, run or repository.

_BF_SCOPE = "https://g-test.example/scope/S-0000bf01"
_BF_SCOPE_2 = "https://g-test.example/scope/S-0000bf02"
_BF_RUN = "https://g-test.example/scope/S-0000ru01"
_BF_RUN_2 = "https://g-test.example/scope/S-0000ru02"
_BF_DONE = "http://aws.amazon.com/neptune/memory/vocab#status-done"
_BF_BLOCKED = "http://aws.amazon.com/neptune/memory/vocab#status-blocked"
_BF_REPO = "github.com/example-org/example-repo"
_BF_LINE = "nm-reg v2 | contract=2 | disabled=none"
# The stored read command and its integrity record, as register writes them.
_BF_CMD = f"neptune-memory-fetch code --branch main -- {_BF_REPO}"


def _bf_reads(showcase_app, monkeypatch, client, *, tasks=None, registrations=None, pins=None):
    """Answer each backfill read by the query it is (the queries are the
    modules' own constants), and record every query."""
    from integrations.showcase import backfill as SB
    from neptune_memory.backfill import registry as R
    from neptune_memory.backfill import status as ST
    tasks = tasks if tasks is not None else {
        _BF_RUN: [{"run": _BF_RUN, "id": "https://g-test.example/task/T-0000aa01",
                   "title": f"backfill-v2 work: code:{_BF_REPO}", "status": _BF_DONE,
                   "outcome": "", "gen": 1}],
        _BF_RUN_2: [{"run": _BF_RUN_2, "id": "https://g-test.example/task/T-0000aa02",
                     "title": f"backfill-v2 work: github:{_BF_REPO}", "status": _BF_BLOCKED,
                     "outcome": "[auth] sign in to GitHub again", "gen": 2}]}

    def read(cypher, params=None):
        client.calls.append((cypher, params))
        if cypher == ST.PROJECT_RUNS:
            return [{"scope": _BF_SCOPE_2, "key": "proj-two", "run": _BF_RUN_2,
                     "label": "run:r-0002", "created": "2026-01-02T10:00:00Z", "tasks": 1},
                    {"scope": _BF_SCOPE, "key": "proj-one", "run": _BF_RUN,
                     "label": "run:r-0001", "created": "2026-01-01T10:00:00Z", "tasks": 1}]
        if cypher == ST.PROJECT_TASKS:
            return [t for rid in params["runs"] for t in tasks.get(rid, [])]
        if cypher == SB.SCOPE_NAMES:
            names = {_BF_SCOPE: "Project One", _BF_SCOPE_2: "Project <b>Two</b>"}
            return [{"id": i, "name": names[i]} for i in params["ids"] if i in names]
        if cypher == SB.PIN_KEYS:
            return pins if pins is not None else (
                [{"key": "proj-one"}] if params["sid"] == _BF_SCOPE else [])
        if cypher == SB.PROJECT_RUNS:
            if params["sid"] != _BF_SCOPE:
                return []
            return [{"run": "https://g-test.example/scope/S-0000ru09", "label": "run:repair-9",
                     "created": "2026-01-03T10:00:00Z", "tasks": 1},
                    {"run": _BF_RUN, "label": "run:r-0001",
                     "created": "2026-01-01T10:00:00Z", "tasks": 1}]
        if cypher == R.READ:
            return registrations if registrations is not None else [
                {"id": "https://g-test.example/entity/X-0000aa01",
                 "source_key": f"code:{_BF_REPO}", "adapter": "code", "root_id": _BF_REPO,
                 "enabled": True, "watermark": "0" * 40, "watermark_kind": "git-sha",
                 "checked_at": "2026-01-01T11:00:00Z", "fetch": "builtin",
                 "fetch_command": _BF_CMD,
                 "fetch_command_sha256": hashlib.sha256(_BF_CMD.encode()).hexdigest(),
                 "description": f"Code source.\n{_BF_LINE}"},
                {"id": "https://g-test.example/entity/X-0000aa02",
                 "source_key": f"github:{_BF_REPO}", "adapter": "github", "root_id": _BF_REPO,
                 "enabled": "yes", "watermark": None, "watermark_kind": "iso-utc-us",
                 "checked_at": None, "fetch": "builtin", "fetch_command": None,
                 "fetch_command_sha256": None, "description": f"GitHub source.\n{_BF_LINE}"}]
        return []

    monkeypatch.setattr(showcase_app, "read_query", read)


def test_backfill_projects_are_grouped_with_their_names(client, showcase_app, monkeypatch):
    _bf_reads(showcase_app, monkeypatch, client)
    r = client.get("/api/backfill/projects")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["groups"] == ["in progress", "needs attention", "completed"]
    assert d["counts"] == {"in progress": 0, "needs attention": 1, "completed": 1}
    assert [(p["scope_id"], p["group"]) for p in d["projects"]] == [
        ("S-0000bf02", "needs attention"), ("S-0000bf01", "completed")]
    two, one = d["projects"]
    assert two["name"] == "Project <b>Two</b>" and two["project_key"] == "proj-two"
    assert two["run_key"] == "r-0002" and two["reason"].startswith(f"github:{_BF_REPO} blocked")
    assert one["name"] == "Project One" and one["reason"] is None
    assert d["truncated"] is False


def test_backfill_project_page(client, showcase_app, monkeypatch):
    _bf_reads(showcase_app, monkeypatch, client)
    r = client.get("/api/backfill/projects/S-0000bf01")
    assert r.status_code == 200, r.text
    p = r.json()
    assert (p["scope_id"], p["name"], p["project_key"]) == ("S-0000bf01", "Project One", "proj-one")
    # The newest run that is not a repair run.
    assert p["run"] == {"key": "r-0001", "started": "2026-01-01T10:00:00Z",
                        "group": "completed", "reason": None}
    assert p["steps"] == [{"role": "work", "source": f"code:{_BF_REPO}", "state": "done",
                           "attempt": 1, "outcome_kind": None, "outcome": None}]
    (src,) = p["sources"]
    assert src["name"] == f"code:{_BF_REPO}" and src["family"] == "code"
    assert src["enabled"] is True and src["disabled"] is None
    assert src["watermark"] == "0" * 40 and src["watermark_kind"] == "git-sha"
    # A registration the backfill cannot use is listed with why, not dropped.
    (bad,) = p["unusable"]
    assert bad["name"] == f"github:{_BF_REPO}" and bad["problem"]
    assert p["needs_migration"] == 0 and p["error"] is None


def test_backfill_project_page_shows_a_stopped_step(client, showcase_app, monkeypatch):
    long = "x" * 400
    tasks = {_BF_RUN: [{"run": _BF_RUN, "id": "https://g-test.example/task/T-0000aa03",
                        "title": f"backfill-v2 work: code:{_BF_REPO}", "status": _BF_BLOCKED,
                        "outcome": f"[auth] {long}", "gen": 3}]}
    _bf_reads(showcase_app, monkeypatch, client, tasks=tasks)
    p = client.get("/api/backfill/projects/S-0000bf01").json()
    assert p["run"]["group"] == "needs attention"
    (step,) = p["steps"]
    assert step["state"] == "blocked" and step["attempt"] == 3 and step["outcome_kind"] == "auth"
    assert len(step["outcome"]) <= 304 and step["outcome"].endswith(" ...")


def test_a_scope_that_is_not_a_backfill_project_is_a_404(client, showcase_app, monkeypatch):
    _bf_reads(showcase_app, monkeypatch, client)
    r = client.get("/api/backfill/projects/S-0000bf02")  # no pin in this scope
    assert r.status_code == 404 and r.json() == {"error": "not a backfill project"}
    r = client.get("/api/backfill/projects/S-0000abcd")
    assert r.status_code == 404


def test_backfill_project_without_a_run(client, showcase_app, monkeypatch):
    from integrations.showcase import backfill as SB
    _bf_reads(showcase_app, monkeypatch, client, registrations=[])
    inner = showcase_app.read_query

    def no_runs(cypher, params=None):
        return [] if cypher == SB.PROJECT_RUNS else inner(cypher, params)

    monkeypatch.setattr(showcase_app, "read_query", no_runs)
    p = client.get("/api/backfill/projects/S-0000bf01").json()
    assert p["run"] is None and p["steps"] == [] and p["sources"] == []


def test_backfill_project_with_two_keys_says_so(client, showcase_app, monkeypatch):
    _bf_reads(showcase_app, monkeypatch, client, pins=[{"key": "b-key"}, {"key": "a-key"}])
    p = client.get("/api/backfill/projects/S-0000bf01").json()
    assert p["project_keys"] == ["a-key", "b-key"] and p["project_key"] == "a-key"


def test_backfill_reads_are_read_only(client, showcase_app, monkeypatch):
    _bf_reads(showcase_app, monkeypatch, client)
    client.get("/api/backfill/projects")
    client.get("/api/backfill/projects/S-0000bf01")
    assert len(client.calls) >= 7
    for cypher, _p in client.calls:
        assert not re.search(r"\b(CREATE|MERGE|SET|DELETE|REMOVE|DROP|LOAD|FOREACH|CALL)\b",
                             cypher), cypher


def _bf_script():
    src = _page_source("index.html")
    start = src.index("// BACKFILL — /api/backfill/projects")
    return src[start:src.index("// COST — /api/cost", start)]


def test_backfill_section_is_in_the_page():
    src = _page_source("index.html")
    nav = src[src.index('id="sectionNav"'):src.index("</nav>")]
    assert '<button data-section="backfill"><span class="n">09</span>Backfill</button>' in nav
    assert 'id="section-backfill"' in src and "— 09 — Backfill" in src
    assert "— 10 — Cost" in src and "— 11 — Setup" in src
    # Loaded when the section is first opened, not on every page load.
    assert 'if (key === "backfill" && !bfLoaded) loadBackfill();' in src
    script = _bf_script()
    assert 'getJSON("/api/backfill/projects")' in script
    assert 'getJSON("/api/backfill/projects/" + encodeURIComponent(scopeId))' in script


def test_backfill_section_sends_no_write():
    script = _bf_script()
    assert "method:" not in script and "POST" not in script
    # Its one button reloads the list.
    assert re.findall(r'id="bf\w+"', script) == []
    assert 'getElementById("bfRefresh").addEventListener("click", () => loadBackfill())' in script


def test_backfill_section_escapes_graph_values():
    # Names, keys, reasons, outcomes and watermarks come from the graph: every
    # one that reaches innerHTML goes through esc(), fmtInt() or bfTime().
    script = _bf_script()
    for m in re.finditer(r"\$\{([^{}]*(?:\{[^{}]*\}[^{}]*)*)\}", script):
        expr = m.group(1).strip()
        if re.search(r"\b(p|s|u|run|d)\.\w", expr) and not expr.startswith("`"):
            # A class name looked up in a constant map is not a graph value.
            assert re.match(r"(esc|fmtInt|bfTime)\(|BF_GROUP_CLASS\[", expr) or "? " in expr \
                or expr.startswith("(p.project_keys"), expr


# ── launcher: loopback only ─────────────────────────────────────────────

@pytest.mark.parametrize("host", ["0.0.0.0", "::", "10.0.0.5", "example.com"])
def test_run_sh_refuses_non_loopback(host):
    env = {**os.environ, "SHOWCASE_HOST": host, "PYTHON": "/nonexistent/python"}
    r = subprocess.run(["bash", str(SHOWCASE / "run.sh")], env=env,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 2 and "refusing SHOWCASE_HOST" in r.stderr


def test_run_sh_defaults_to_loopback():
    src = (SHOWCASE / "run.sh").read_text()
    assert re.search(r'HOST="\$\{SHOWCASE_HOST:-127\.0\.0\.1\}"', src)
