# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""AgentAssume / AgentRelease / SetModel with a fake graph.

NEPTUNE_GRAPH_ID=local; no container, no network.
"""
import json
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
os.environ.setdefault("NEPTUNE_GRAPH_ID", "local")

from neptune_memory import agent_runs as ar  # noqa: E402
from neptune_memory import graph  # noqa: E402
from neptune_memory import server  # noqa: E402

SID = "session/s-abc123def456"
AGENT = "https://g.example/actor/AG-aaaaaaaa"
SCOPE = "https://g.example/scope/S-0123456789ab"


class FakeServerGraph:
    def __init__(self):
        self.writes = []
        self.runs = {}          # id -> {"ended": bool}
        self.fail_close = False
        self.agents = {"builder": AGENT}
        self.minted = []
        self.sessions = set()   # Session nodes that exist; a run MATCHes on its session

    # reads
    def read(self, cy, params=None):
        params = params or {}
        if "SoftwareAgent" in cy and "toLower" in cy:
            n = params["n"]
            return [{"id": i, "name": nm} for nm, i in self.agents.items() if nm.lower() == n]
        if "SoftwareAgent" in cy and "{id: $id}" in cy:
            return [{"id": AGENT, "name": "builder"}] if params["id"] == AGENT else []
        if "toLower" in cy:  # scope by name
            return [{"id": SCOPE, "name": "Polintel"}] if params["n"] == "polintel" else []
        if "any(l IN labels(s)" in cy and "{id: $id}" in cy:
            return [{"id": SCOPE, "name": "Polintel"}] if params["id"] == SCOPE else []
        if "max(i." in cy:  # open runs in scope
            return [{"id": r, "fp": v["fp"], "sid": SID, "started": "2026-12-05T10:00:00Z",
                     "last": None} for r, v in self.runs.items() if not v["ended"]]
        if "-[:`http://purl.org/dc/terms/isPartOf`]->(s:" in cy and "RETURN r.id" in cy:
            rid = params["rid"]
            return [{"id": rid}] if rid in self.runs and not self.runs[rid]["ended"] else []
        return []

    # writes
    def write(self, cy, params=None, **kw):
        params = params or {}
        if "max(i." in cy:  # start_agent_run reads the open runs through the same callable
            return self.read(cy, params)
        if "RETURN r.id AS id" in cy and "$fp" in cy and "CREATE" not in cy:  # open runs of a pane
            return [{"id": r} for r, v in self.runs.items()
                    if not v["ended"] and v["fp"] == params["fp"]]
        self.writes.append((cy, params))
        if "MERGE (s:" in cy and "vocab#Session" in cy:
            self.sessions.add(params["sid"])
            return []
        if "CREATE (r:" in cy:
            if params["sid"] not in self.sessions:   # MATCH (se {id: $sid}) finds nothing
                return []
            for old in params.get("close_ids", []):
                if old in self.runs:
                    self.runs[old]["ended"] = True
            self.runs[params["rid"]] = {"ended": False, "fp": params["fp"]}
            return [{"id": params["rid"]}]
        if "SET r." in cy and "endedAtTime" in cy and "RETURN r.id AS id, r." in cy:
            rid = params["rid"]
            if self.fail_close or rid not in self.runs:
                return []
            self.runs[rid]["ended"] = True
            return [{"id": rid, "ended": "2026-12-05T12:00:00Z"}]
        return []


@pytest.fixture
def env(monkeypatch, tmp_path):
    for v in ar.SURFACE_ENV_VARS:
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("NEPTUNE_MEMORY_SURFACE_ID", "pane-A")
    monkeypatch.setenv("NEPTUNE_MEMORY_AGENT_RUN_DIR", str(tmp_path / "ptr"))
    monkeypatch.setenv("NEPTUNE_MEMORY_PANE_DIR", str(tmp_path / "panes"))
    monkeypatch.setenv("NEPTUNE_MEMORY_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("NEPTUNE_MEMORY_CLIENT", "claude-code")
    fg = FakeServerGraph()
    monkeypatch.setattr(graph, "_graph_endpoint", lambda: "https://g.example")
    monkeypatch.setattr(graph, "_get_session_id", lambda: SID)
    monkeypatch.setattr(graph, "_ensure_person_node", lambda: "actor/U-1")
    monkeypatch.setattr(graph, "_query_read", fg.read)
    monkeypatch.setattr(graph, "_query_write", fg.write)
    monkeypatch.setattr(server, "_query_read", fg.read)
    monkeypatch.setattr(server, "_current_scope_iri", lambda: None)

    def mint(doc, validate=True):
        fg.minted.append(doc["name"])
        return {"id": "https://g.example/actor/AG-bbbbbbbb"}
    monkeypatch.setattr(server, "_store_jsonld", mint)
    return fg


def _call(fn, *a, **k):
    return json.loads(fn(*a, **k))


def _data(r):
    return r.get("result", r) if isinstance(r, dict) else r


def test_assume_opens_run_and_binds_pane(env):
    r = _call(server.AgentAssume, "builder", scope="Polintel", model="m1")
    assert "error" not in r, r
    assert r["name"] == "builder" and r["scope_name"] == "Polintel" and r["stuck"] is True
    rid = r["agent_run_id"]
    assert ar.read_binding("agent") and ar.read_binding("scope") and ar.read_binding("model") == "m1"
    assert ar.active_run_id(session=SID).endswith(rid.split("/")[-1])


def test_assume_creates_session_node_before_the_run(env):
    """A fresh server has no Session node yet (it is made by the first Interaction);
    the run MATCHes it, so AgentAssume must MERGE it first (found against the real graph)."""
    assert SID not in env.sessions
    r = _call(server.AgentAssume, "builder", scope="Polintel")
    assert "error" not in r, r
    assert SID in env.sessions


def test_bindings_are_short_ids_that_rooms_and_hooks_accept(env):
    """Against the real graph the agent/scope IRIs are full URLs; bindings must still
    hold the short form that rooms (actor/AG-xxxxxxxx) and run_scope (scope/S-..) parse."""
    from neptune_memory import rooms, run_scope
    r = _call(server.AgentAssume, "builder", scope="Polintel")
    assert "error" not in r, r
    assert ar.read_binding("agent") == "actor/AG-aaaaaaaa"
    assert ar.read_binding("scope") == "scope/S-0123456789ab"
    assert rooms.current_agent_iri("/nonexistent") == "actor/AG-aaaaaaaa"
    assert run_scope.parse_scope_id(ar.read_binding("scope")) == "scope/S-0123456789ab"
    assert not r["agent_id"].startswith("http") and not r["agent_run_id"].startswith("http")


def test_release_after_harness_restart_finds_run_by_pane(env, monkeypatch):
    """A restarted harness has a new session id, so the old pointer no longer matches;
    AgentRelease must still close the pane's run (found by fingerprint) and clear bindings."""
    r = _call(server.AgentAssume, "builder", scope="Polintel")
    rid = r["agent_run_id"]
    monkeypatch.setattr(graph, "_get_session_id", lambda: "session/s-after-restart")
    out = _call(server.AgentRelease)
    assert out["released"] is True and out["agent_run_id"] is not None
    assert all(v["ended"] for v in env.runs.values())
    assert ar.read_binding("agent") is None and ar.read_binding("scope") is None


def test_release_with_nothing_open_is_a_noop(env):
    assert _call(server.AgentRelease)["released"] is False


def test_short_iri_forms():
    assert ar.short_iri("https://x.example/actor/AG-09e862ba") == "actor/AG-09e862ba"
    assert ar.short_iri("actor/AG-09e862ba") == "actor/AG-09e862ba"
    assert ar.short_iri("https://x/scope/S-1eccd7a995d8") == "scope/S-1eccd7a995d8"
    assert ar.short_iri("garbage") == "garbage" and ar.short_iri(None) is None


def test_binding_written_only_after_graph_confirms(env, monkeypatch):
    monkeypatch.setattr(graph, "_query_write", lambda cy, params=None, **k: [])
    r = _call(server.AgentAssume, "builder", scope="Polintel")
    assert "error" in r or ar.read_binding("agent") is None
    assert ar.read_binding("agent") is None and ar.active_run_id(session=SID) is None


def test_binding_failure_closes_new_run_and_restores(env, monkeypatch):
    _call(server.AgentAssume, "builder", scope="Polintel", model="m1")
    before = ar.snapshot_bindings()
    prior = ar.active_run_id(session=SID)
    real = ar.write_binding

    failed = []

    def boom(kind, value, **k):
        if kind == "scope" and not failed:
            failed.append(1)
            raise OSError("disk full")
        return real(kind, value, **k)
    monkeypatch.setattr(ar, "write_binding", boom)
    r = _call(server.AgentAssume, "builder", scope="Polintel", model="m2")
    assert r["error"] == "binding_failed"
    monkeypatch.setattr(ar, "write_binding", real)
    assert ar.snapshot_bindings() == before
    assert ar.active_run_id(session=SID) == prior
    # The new run was closed again. The previous run was already replaced
    # (closed) by the new run's mutation, as the spec orders it: the graph
    # goes first, bindings after. Nothing is left open or half-bound.
    assert all(v["ended"] for v in env.runs.values())


def test_unknown_name_mints_agent(env):
    r = _call(server.AgentAssume, "reviewer", scope="Polintel")
    assert "error" not in r and r["agent_created"] is True and env.minted == ["reviewer"]


def test_unknown_scope_is_error_and_writes_nothing(env):
    r = _call(server.AgentAssume, "builder", scope="nope")
    assert r["error"] == "not_found" and not env.writes


def test_missing_scope_without_current_is_error(env):
    r = _call(server.AgentAssume, "builder")
    assert r["error"] == "scope_required"


def test_release_closes_and_clears(env):
    _call(server.AgentAssume, "builder", scope="Polintel", model="m1")
    r = _call(server.AgentRelease)
    assert r["released"] is True
    assert ar.snapshot_bindings() == {k: None for k in ar.BINDING_KINDS}
    assert ar.active_run_id(session=SID) is None


def test_release_keeps_state_when_unconfirmed(env):
    _call(server.AgentAssume, "builder", scope="Polintel", model="m1")
    env.fail_close = True
    r = _call(server.AgentRelease)
    assert r["error"] == "not_confirmed"
    assert ar.read_binding("agent") and ar.active_run_id(session=SID)
    env.fail_close = False
    assert _call(server.AgentRelease)["released"] is True


def test_set_model_makes_successor(env):
    a = _call(server.AgentAssume, "builder", scope="Polintel", model="m1")
    b = _call(server.SetModel, "m2")
    assert "error" not in b, b
    assert b["agent_run_id"] != a["agent_run_id"] and b["model"] == "m2"
    assert b["previous_agent_run_id"].endswith(a["agent_run_id"].split("/")[-1])
    ended = [k for k, v in env.runs.items() if v["ended"]]
    assert len(ended) == 1 and len(env.runs) == 2
    assert any("wasInformedBy" in cy for cy, _ in env.writes)


def test_set_model_needs_agent(env):
    assert _call(server.SetModel, "m2")["error"] == "no_agent_bound"


def test_no_surface_is_not_stuck_but_works(env, monkeypatch):
    monkeypatch.delenv("NEPTUNE_MEMORY_SURFACE_ID")
    r = _call(server.AgentAssume, "builder", scope="Polintel")
    assert "error" not in r and r["stuck"] is False
    assert ar.read_binding("agent") is None


def test_only_the_three_tools_start_or_close_runs(env):
    """Ordinary writes never create/close runs: only these tools issue the SET/CREATE on AgentRun."""
    import re
    src = Path(REPO / "neptune_memory").glob("*.py")
    hits = []
    for f in src:
        if f.name in ("agent_runs.py", "vocab.py", "ia_schema.py", "bootstrap.py"):
            continue
        t = f.read_text()
        if re.search(r"MEMORY_AGENT_RUN\}`\s*\{\{id", t) and "CREATE (r:" in t:
            hits.append(f.name)
    assert hits == []
