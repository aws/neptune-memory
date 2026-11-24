#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Showcase UI (integrations/showcase/): the app imports and serves on this package.

In-process only (FastAPI TestClient: no socket, no graph). The graph query
helper is replaced, so every endpoint runs against canned rows.
"""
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
    id; brazil-build runs the suites with none set, so this fixture sets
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
def client(showcase_app, monkeypatch):
    from fastapi.testclient import TestClient
    from neptune_memory import graph
    monkeypatch.setattr(graph, "_endpoint", "https://g-test.example")
    calls = []

    def fake_raw(cypher, params=None):
        calls.append((cypher, params))
        return []

    monkeypatch.setattr(showcase_app, "_raw_query", fake_raw)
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
                    "neptune_memory.turn_usage",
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

@pytest.mark.parametrize("path", ["/", "/v2", "/graph", "/wiki"])
def test_pages_are_served(client, path):
    r = client.get(path)
    assert r.status_code == 200 and "<html" in r.text.lower()


@pytest.mark.parametrize("path", [
    "/healthz", "/api/cards", "/api/moments", "/api/effort", "/api/crosspollination",
    "/api/scopes", "/api/wiki/index", "/api/task-types", "/api/cost",
    "/api/scope-runs", "/api/scopes/S-0000abcd/runs",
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

    monkeypatch.setattr(showcase_app, "_raw_query", fake_raw)
    r = client.get("/api/graph?scope=S-0000abcd")
    assert r.status_code == 200, r.text
    hubs = [n for n in r.json()["nodes"] if n.get("kind") == "Scope"]
    assert [h["ref"] for h in hubs] == ["scope/S-0000abcd"]
    assert hubs[0]["label"] == "S-0000abcd"  # no name in the graph: the scope id


@pytest.mark.parametrize("path", [
    "/api/scopes/not-an-id/runs",
    "/api/task-types?scope_id=not-an-id",
    "/api/graph?scope=not-an-id",
])
def test_a_malformed_scope_id_is_a_400(client, path):
    # _resolve_id raises GraphError for an id it cannot resolve; the route
    # answers 400 with no graph details instead of an unhandled 500.
    r = client.get(path)
    assert r.status_code == 400, r.text
    assert r.json() == {"error": "graph query failed"}
    assert client.calls == []


@pytest.mark.parametrize("path", [
    "/api/moments", "/api/effort", "/api/crosspollination", "/api/scopes",
    "/api/provenance/decision/D-0000abcd", "/api/node/decision/D-0000abcd",
    "/api/annotations/decision/D-0000abcd",
])
def test_a_graph_error_in_any_route_is_a_400(client, showcase_app, monkeypatch, path):
    # Routes without their own handler: the app-wide one answers, with no
    # graph details in the body.
    from neptune_memory.graph import GraphError

    def fail(cypher, params=None):
        raise GraphError("secret detail")

    monkeypatch.setattr(showcase_app, "_raw_query", fail)
    r = client.get(path)
    assert r.status_code == 400, r.text
    assert r.json() == {"error": "graph query failed"}


def test_wiki_edit_takes_no_note(showcase_app):
    # ProcedureUpdate and ConstraintUpdate cannot store a note, so the edit
    # contract does not offer one (it was accepted and then dropped).
    import inspect
    from integrations.showcase import wiki
    for fn in (wiki.edit_procedure, wiki.enhance_constraint):
        assert "note" not in inspect.signature(fn).parameters
    assert "wpEditNote" not in (SHOWCASE / "static" / "index-v2.html").read_text()


def test_a_wiki_error_is_a_json_500(client, monkeypatch):
    # FastAPI has no app.logger: the handler must log with a module logger.
    from integrations.showcase import wiki

    def boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(wiki, "wiki_index", boom)
    r = client.get("/api/wiki/index")
    assert r.status_code == 500
    assert r.json() == {"error": "Internal server error"}


def test_unknown_origin_is_not_cross_pollination(client, showcase_app, monkeypatch):
    # A node with no origin Project has not travelled anywhere we can tell.
    def fake_raw(cypher, params=None):
        if "retrievedInto" in cypher:
            return [{"cid": "https://g-test.example/constraint/CN-0000aaaa",
                     "labels": [], "origin": None, "into_name": "alpha", "count": 3},
                    {"cid": "https://g-test.example/constraint/CN-0000bbbb",
                     "labels": [], "origin": "beta", "into_name": "alpha", "count": 2},
                    {"cid": "https://g-test.example/constraint/CN-0000cccc",
                     "labels": [], "origin": "alpha", "into_name": "alpha", "count": 1}]
        return []

    monkeypatch.setattr(showcase_app, "_raw_query", fake_raw)
    d = client.get("/api/crosspollination").json()
    assert [e["is_cross_pollination"] for e in d["edges"]] == [False, True, False]
    assert d["cross_count"] == 1


@pytest.mark.parametrize("page", ["graph.html", "index-v2.html"])
def test_graph_explorer_reports_a_failed_load(page):
    # A 400 from /api/graph (or a network error) must show on the status line,
    # not leave the page on "loading…" with d.nodes undefined.
    src = (SHOWCASE / "static" / page).read_text()
    body = src[src.index("async function load("):]
    body = body[:body.index("d.nodes.map")]
    assert "!res.ok || d.error" in body and "could not load the graph" in body


@pytest.mark.parametrize("page", ["graph.html", "index-v2.html"])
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
    assert c.post("/api/rate/constraint/CN-0000abcd", json={"rating": 5}).status_code == 403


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
# the request comes from loopback and carries a loopback Host header, so
# _loopback_only alone admits it. A text/plain POST is a CORS simple request
# and is sent without a preflight.

_EDIT = "/api/wiki/page/constraint/CN-0000abcd/edit"
_ATTACK = json.dumps({"body": "attacker text", "expected_version": 2})


@pytest.mark.parametrize("headers", [
    {"Origin": "https://evil.example"},
    {"Origin": "null"},                      # sandboxed frame, file:// page
    {"Origin": "http://127.0.0.1:3000"},     # another server on this machine
    {"Origin": "http://localhost:8900.evil.example"},
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},         # another port on localhost
])
def test_cross_origin_text_plain_edit_is_refused(wiki_env, headers):
    client, updates, _ = wiki_env
    r = client.post(_EDIT, content=_ATTACK,
                    headers={"Content-Type": "text/plain", **headers})
    assert r.status_code == 403, r.text
    assert updates == []


def test_cross_origin_json_writes_are_refused(wiki_env):
    client, updates, _ = wiki_env
    evil = {"Origin": "https://evil.example"}
    assert client.post(_EDIT, content=_ATTACK, headers={
        "Content-Type": "application/json", **evil}).status_code == 403
    assert client.post("/api/rate/constraint/CN-0000abcd", json={"rating": 1},
                       headers=evil).status_code == 403
    assert updates == []


def test_edit_requires_a_json_content_type(wiki_env):
    # Without an Origin header (curl, an old browser) the content type still
    # stops a form or text/plain POST: application/json forces a preflight,
    # which the app never answers.
    client, updates, _ = wiki_env
    for ctype in ("text/plain", "application/x-www-form-urlencoded",
                  "multipart/form-data; boundary=x"):
        r = client.post(_EDIT, content=_ATTACK, headers={"Content-Type": ctype})
        assert r.status_code == 415, (ctype, r.text)
    r = client.post(_EDIT, content=_ATTACK)  # no Content-Type at all
    assert r.status_code == 415, r.text
    assert updates == []


@pytest.mark.parametrize("headers", [
    {},                                                   # curl
    {"Origin": "http://127.0.0.1:8900", "Sec-Fetch-Site": "same-origin"},
    {"Sec-Fetch-Site": "none"},                           # typed by the user
])
def test_same_origin_edit_is_served(wiki_env, headers):
    client, updates, node = wiki_env
    r = client.post(_EDIT, content=_ATTACK, headers={
        "Content-Type": "application/json; charset=utf-8", **headers})
    assert r.status_code == 200, r.text
    assert updates == [(node, 2, "attacker text")]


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


def _ep(session, n, minute, scopes, engine="kiro-v3"):
    return {"session": session, "episode": f"{G}/episode/E-0000{n:04x}",
            "created": f"2026-11-02T10:{minute:02d}:00Z", "engine": engine,
            "scopes": scopes, "room_posts": 0}


def test_segment_splits_on_scope_change_only():
    from integrations.showcase.scope_runs import segment
    rows = [  # given out of order: the session is ordered by created
        _ep(S1, 3, 20, [SC_B]), _ep(S1, 1, 0, [SC_A]), _ep(S1, 2, 10, [SC_A]),
        _ep(S1, 4, 50, [SC_A], engine="claude-code"),  # long gap: no split for it
        _ep(S1, 5, 55, [SC_A]),
    ]
    runs = segment(rows)
    assert [(r["scope"], r["turns"]) for r in runs] == [(SC_A, 2), (SC_B, 1), (SC_A, 2)]
    assert [r["position"] for r in runs] == [1, 2, 3]
    assert all(r["runs_in_session"] == 3 for r in runs)
    first, _, last = runs
    assert (first["start"], first["end"]) == ("2026-11-02T10:00:00Z", "2026-11-02T10:10:00Z")
    assert first["span_s"] == 600.0 and runs[1]["span_s"] == 0.0
    assert last["engines"] == ["claude-code", "kiro-v3"]  # engine change: same run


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


def test_segment_without_engine_records_none():
    from integrations.showcase.scope_runs import segment
    (run,) = segment([_ep(S1, 1, 0, [SC_A], engine=None)])
    assert run["engines"] == []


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
    monkeypatch.setattr(showcase_app, "_raw_query", fake_raw)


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
                            "scopes": 2, "agents": 1, "engines": ["kiro-v3"]}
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
    monkeypatch.setattr(showcase_app, "_raw_query", fake_raw)
    d = client.get("/api/task-types").json()
    assert (d["total_tasks"], d["classified_tasks"]) == (3, 2)
    assert d["totals"] == {"bug-fixing": 2, "(unclassified)": 1, "review": 1}
    assert d["by_scope"] == {"alpha": {"bug-fixing": 1, "(unclassified)": 1}}


# ── cost: a placeholder with an extension point ─────────────────────────

def test_cost_is_not_available_without_a_source(client):
    d = client.get("/api/cost").json()
    assert d["available"] is False and "not available" in d["note"]
    assert d["rows"] == [] and d["dimensions"] == [] and d["metrics"] == []
    assert client.calls == []  # nothing is read from the graph for it


def test_cost_shows_what_a_registered_source_returns(client):
    from integrations.showcase import cost
    seen = {}

    def source(window, scope_id):
        seen.update(window=window, scope_id=scope_id)
        return {"source": "test", "dimensions": [{"key": "scope", "label": "Scope"}],
                "metrics": [{"key": "usd", "label": "Cost", "unit": "USD"}],
                "rows": [{"dimensions": {"scope": "alpha", "extra": "dropped"},
                          "metrics": {"usd": 1.5, "other": 2, "bad": "x"}}],
                "unexpected": "dropped"}

    cost.register_provider(source)
    try:
        d = client.get("/api/cost?window=7d&scope_id=S-0000abcd").json()
    finally:
        cost.register_provider(None)
    assert seen == {"window": "7d", "scope_id": "S-0000abcd"}
    assert d["available"] is True and d["source"] == "test" and "unexpected" not in d
    assert d["rows"] == [{"dimensions": {"scope": "alpha"}, "metrics": {"usd": 1.5}}]
    assert d["metrics"] == [{"key": "usd", "label": "Cost", "unit": "USD"}]


def test_a_failing_cost_source_does_not_break_the_page(client):
    from integrations.showcase import cost

    def source(window, scope_id):
        raise RuntimeError("secret detail")

    cost.register_provider(source)
    try:
        r = client.get("/api/cost")
    finally:
        cost.register_provider(None)
    assert r.status_code == 200 and r.json()["available"] is False
    assert "secret detail" not in r.text


def test_a_failing_cost_source_is_logged(client, caplog):
    from integrations.showcase import cost

    def source(window, scope_id):
        raise RuntimeError("secret detail")

    cost.register_provider(source)
    try:
        with caplog.at_level("ERROR", logger=cost.__name__):
            client.get("/api/cost")
    finally:
        cost.register_provider(None)
    assert any(rec.exc_info and "secret detail" in str(rec.exc_info[1])
               for rec in caplog.records)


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


# ── wiki edits: versioned, compare-and-swap ─────────────────────────────

@pytest.fixture
def wiki_env(client, monkeypatch):
    from integrations.showcase import wiki
    from neptune_memory import server
    node = "https://g-test.example/constraint/CN-0000abcd"
    monkeypatch.setattr(wiki, "_resolve", lambda kind, local: (node, [wiki.CONSTRAINT], {}))
    updates = []

    def fake_update(cid, expected_version, text=None, echo=False, **kw):
        updates.append((cid, expected_version, text))
        return json.dumps({"id": cid, "current_version": expected_version + 1})

    monkeypatch.setattr(server, "ConstraintUpdate", fake_update)
    return client, updates, node


def test_constraint_edit_is_a_new_version(wiki_env):
    client, updates, node = wiki_env
    r = client.post("/api/wiki/page/constraint/CN-0000abcd/edit",
                    json={"body": "new text", "expected_version": 2})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert r.json()["ref"] == "constraint/CN-0000abcd"  # same constraint, not a new one
    assert updates == [(node, 2, "new text")]


@pytest.mark.parametrize("payload", [{"body": "x"}, {"body": "x", "expected_version": "2"},
                                     {"body": "x", "expected_version": True},
                                     {"body": "x", "expected_version": -1}])
def test_edit_requires_expected_version(wiki_env, payload):
    client, updates, _ = wiki_env
    r = client.post("/api/wiki/page/constraint/CN-0000abcd/edit", json=payload)
    assert r.status_code == 400 and "expected_version" in r.json()["error"]
    assert updates == []


@pytest.mark.parametrize("content", [b"", b"{not json", b"[1, 2]", b'"text"', b"\xff\xfe"])
def test_edit_with_a_malformed_body_is_a_400(wiki_env, content):
    client, updates, _ = wiki_env
    r = client.post("/api/wiki/page/constraint/CN-0000abcd/edit", content=content,
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 400, r.text
    assert r.json() == {"error": "the request body must be a JSON object"}
    assert updates == []


@pytest.mark.parametrize("method,path", [
    ("get", "/api/cards"),
    ("get", "/api/inspect/decision/D-0000abcd"),
    ("post", "/api/rate/decision/D-0000abcd"),
])
def test_an_unexpected_error_is_logged(client, showcase_app, monkeypatch, caplog,
                                       method, path):
    # A catch-all 500 must leave a traceback in the server log, and show
    # nothing of the error to the page.
    from neptune_memory import server

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(showcase_app, "_raw_query", boom)    # cards, inspect
    monkeypatch.setattr(server, "AnnotationCreate", boom)    # rate
    monkeypatch.setitem(showcase_app._cards_cache, "data", None)
    with caplog.at_level("ERROR", logger=showcase_app.__name__):
        r = getattr(client, method)(path, **({"json": {"rating": 5}} if method == "post" else {}))
    assert r.status_code == 500, r.text
    assert "boom" not in r.text
    assert any(rec.exc_info and "boom" in str(rec.exc_info[1]) for rec in caplog.records)


@pytest.mark.parametrize("body", [123, ["a"], {"a": 1}, True, None, "   "])
def test_edit_with_a_non_string_body_field_is_a_400(wiki_env, body):
    client, updates, _ = wiki_env
    r = client.post("/api/wiki/page/constraint/CN-0000abcd/edit",
                    json={"body": body, "expected_version": 1})
    assert r.status_code == 400, r.text
    assert r.json() == {"error": "body is required"}
    assert updates == []


@pytest.mark.parametrize("method,path,target", [
    ("get", "/api/wiki/index", "wiki_index"),
    ("get", "/api/wiki/page/constraint/CN-0000abcd", "wiki_page"),
    ("post", "/api/wiki/page/constraint/CN-0000abcd/edit", "enhance_constraint"),
])
def test_a_graph_error_in_a_wiki_route_is_a_400(client, monkeypatch, method, path, target):
    # The wiki routes' catch-all must not turn a GraphError into a 500.
    from integrations.showcase import wiki
    from neptune_memory.graph import GraphError

    def fail(*a, **k):
        raise GraphError("secret detail")

    monkeypatch.setattr(wiki, target, fail)
    kw = {"json": {"body": "x", "expected_version": 1}} if method == "post" else {}
    r = getattr(client, method)(path, **kw)
    assert r.status_code == 400, r.text
    assert r.json() == {"error": "graph query failed"}


@pytest.mark.parametrize("method,path", [
    ("get", "/api/cards"),
    ("get", "/api/inspect/decision/D-0000abcd"),
    ("get", "/api/scope-runs"),
    ("get", "/api/scopes/S-0000abcd/runs"),
    ("get", "/api/task-types"),
    ("get", "/api/graph?scope=S-0000abcd"),
    ("post", "/api/rate/decision/D-0000abcd"),
])
def test_every_route_gives_the_same_graph_error_answer(client, showcase_app, monkeypatch,
                                                       caplog, method, path):
    # One answer for a GraphError, from the app-level handler, which also logs it.
    from neptune_memory import server
    from neptune_memory.graph import GraphError

    def fail(*a, **k):
        raise GraphError("secret detail")

    monkeypatch.setattr(showcase_app, "_raw_query", fail)
    monkeypatch.setattr(server, "AnnotationCreate", fail)
    monkeypatch.setitem(showcase_app._cards_cache, "data", None)
    with caplog.at_level("WARNING", logger=showcase_app.__name__):
        r = getattr(client, method)(path, **({"json": {"rating": 5}} if method == "post" else {}))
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


@pytest.mark.parametrize("page", ["index-v2.html", "wiki.html", "graph.html"])
def test_inline_handlers_pass_values_as_json(page):
    # esc() output inside a quoted JS string in an onclick attribute is not
    # safe: the HTML parser decodes &#39; back to ' before the handler runs.
    # Values go in through jsArg() (a JSON literal) instead.
    import re
    src = _page_source(page)
    assert not re.search(r"""on[a-z]+="[^"]*'\$\{""", src)


def test_the_provenance_drawer_marks_its_links_as_html():
    # A graph value that happens to start with "<a" must still be escaped.
    src = _page_source("index-v2.html")
    assert 'v.startsWith("<a")' not in src and "v.html ? v.html : esc(v)" in src
    assert 'id="prov-${esc(idSuffix)}"' in src


def test_api_calls_check_the_response():
    # Every awaited API GET goes through getJSON (a non-2xx or {error} answer
    # is an exception), and no failure is swallowed without a trace.
    src = _page_source("index-v2.html")
    assert ".then(r => r.json())" not in src.replace('fetch("/healthz").then(r => r.json())', "")
    assert ".then(x => x.json())" not in src
    assert "/* silent */" not in src and ".catch(()=>{})" not in src


def test_rate_gap_posts_to_the_rating_route():
    # rateGap posted to /api/rate, which does not exist, and then reported
    # "Rated" whatever the answer was.
    src = _page_source("index-v2.html")
    body = src[src.index("function rateGap("):]
    body = body[:body.index("\n}\n")]
    assert "fetch(`/api/rate/${ref}`" in body and "!r.ok || d.error" in body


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

    monkeypatch.setattr(showcase_app, "_raw_query", fake_raw)
    from integrations.showcase import wiki
    monkeypatch.setattr(wiki, "_current_version", lambda node_id: 1)
    p = client.get("/api/wiki/page/constraint/CN-0000abcd").json()
    assert p["status"] == "active" and p["scope"] == "alpha, beta"


def test_wiki_page_without_status_or_scope(client, showcase_app, monkeypatch):
    node = "https://g-test.example/constraint/CN-0000abcd"

    def fake_raw(cypher, params=None):
        if "labels(n) AS labels, properties(n) AS props" in cypher:
            return [{"id": node, "labels": [], "props": {}}]
        if "AS statuses" in cypher:
            return [{"statuses": [], "scopes": []}]
        return []

    monkeypatch.setattr(showcase_app, "_raw_query", fake_raw)
    from integrations.showcase import wiki
    monkeypatch.setattr(wiki, "_current_version", lambda node_id: 1)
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
    assert "c.scope" not in (SHOWCASE / "static" / "index-v2.html").read_text()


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


@pytest.mark.parametrize("marker,key,base", [
    ("MATCH (c:`http://aws.amazon.com/neptune/memory/vocab#Constraint`) ", "learning",
     {"learning": "a rule"}),
    ("MATCH (d:`http://aws.amazon.com/neptune/memory/vocab#Decision`) ", "question",
     {"question": "why?"}),
    ("MATCH (p:`http://aws.amazon.com/neptune/memory/vocab#Procedure`) "
     "OPTIONAL MATCH (p)-[:`http://www.iana.org/assignments/relation/version-history`]", "title",
     {"title": "a playbook"}),
])
def test_a_node_in_two_projects_is_one_card(client, showcase_app, monkeypatch, marker, key, base):
    rows = [{"id": "https://g-test.example/x/X-1", **base, "origin_project": p,
             "origin_scope_id": f"https://g-test.example/scope/S-{p}"} for p in ("beta", "alpha")]
    monkeypatch.setattr(showcase_app, "_raw_query", _rows_for(marker, rows))
    monkeypatch.setitem(showcase_app._cards_cache, "data", None)
    cards = [c for c in client.get("/api/cards").json()["cards"]
             if c["id"] == "https://g-test.example/x/X-1"]
    assert len(cards) == 1
    assert cards[0]["origin_project"] == "alpha"


def test_a_retrieval_edge_is_counted_once(client, showcase_app, monkeypatch):
    rows = [{"cid": "https://g-test.example/constraint/CN-1", "labels": [], "origin": o,
             "into_name": "gamma", "into_id": "https://g-test.example/scope/S-g", "count": 4}
            for o in ("beta", "alpha")]
    monkeypatch.setattr(showcase_app, "_raw_query", _rows_for("retrievedInto", rows))
    d = client.get("/api/crosspollination").json()
    assert len(d["edges"]) == 1 and d["edges"][0]["origin_project"] == "alpha"
    assert d["cross_count"] == 1


@pytest.mark.parametrize("page", ["graph.html", "index-v2.html"])
def test_graph_reload_stops_the_old_simulation(page):
    src = (SHOWCASE / "static" / page).read_text()
    i = src.index("sim = d3.forceSimulation(NODES)")
    assert "if (sim) sim.stop();" in src[i - 120:i]


def test_an_issue_in_two_projects_is_one_deliberation_card(client, showcase_app, monkeypatch):
    rows = [{"id": "https://g-test.example/issue/I-1", "title": "t", "question": "q?",
             "origin_project": p, "origin_scope_id": f"https://g-test.example/scope/S-{p}",
             "positions_raw": [], "args_raw": []} for p in ("beta", "alpha")]
    marker = "MATCH (i:`https://vocab.methodandstructure.com/ibis#Issue`) OPTIONAL MATCH (p:"
    monkeypatch.setattr(showcase_app, "_raw_query", _rows_for(marker, rows))
    monkeypatch.setitem(showcase_app._cards_cache, "data", None)
    d = client.get("/api/cards").json()
    cards = [c for c in d["cards"] if c["id"] == "https://g-test.example/issue/I-1"]
    assert len(cards) == 1 and cards[0]["origin_project"] == "alpha"
    assert d["counts"]["deliberation"] == 1


def test_moments_are_one_row_per_memory(client, showcase_app, monkeypatch):
    # The query groups by the node alone (LIMIT 15 counts memories, not rows),
    # and a memory with two authors, Issues or Projects reads the same every
    # time: the smallest of each.
    import re
    seen = []

    def fake_raw(cypher, params=None):
        if "retrievedInto" in cypher and "Constraint" in cypher and not seen:
            seen.append(cypher)
            return [{"id": "https://g-test.example/constraint/CN-1", "title": "t", "uses": 3,
                     "authors": ["bob", None, "amy"],
                     "issues": [[None, None, ""],
                                ["https://g-test.example/issue/I-b", "B", ""],
                                ["https://g-test.example/issue/I-a", "A", ""]],
                     "origins": ["beta", "alpha"], "into_scopes": ["gamma"]}]
        return []

    monkeypatch.setattr(showcase_app, "_raw_query", fake_raw)
    m = client.get("/api/moments").json()["moments"]
    assert len(m) == 1
    assert m[0]["author"] == "amy" and m[0]["origin_project"] == "alpha"
    assert m[0]["derived_from"] == {"ref": "issue/I-a", "title": "A"}
    assert m[0]["cross_pollinated"] is True
    ret = seen[0][seen[0].rindex("RETURN"):]
    plain = re.sub(r"collect\(DISTINCT (?:[^()]|\([^()]*\))*\)", "", ret)
    assert not re.search(r"\b(ag|iss|proj|sc|i)\.", plain), plain
    assert "ORDER BY uses DESC, id LIMIT 15" in ret


def test_a_moment_without_optional_values(client, showcase_app, monkeypatch):
    def fake_raw(cypher, params=None):
        if "retrievedInto" in cypher and "Constraint" in cypher:
            return [{"id": "https://g-test.example/constraint/CN-1", "title": "t", "uses": 1,
                     "authors": [], "issues": [[None, None, ""]], "origins": [],
                     "into_scopes": []}]
        return []

    monkeypatch.setattr(showcase_app, "_raw_query", fake_raw)
    m = client.get("/api/moments").json()["moments"][0]
    assert m["author"] is None and m["origin_project"] is None
    assert m["derived_from"] is None and m["cross_pollinated"] is False


def test_issue_pages_are_not_editable(wiki_env):
    client, updates, _ = wiki_env
    r = client.post("/api/wiki/page/issue/I-0000abcd/edit",
                    json={"body": "x", "expected_version": 0})
    assert r.status_code == 400 and updates == []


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
