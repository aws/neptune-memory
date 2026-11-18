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
