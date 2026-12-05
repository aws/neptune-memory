# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""AgentRun lifecycle and per-pane bindings (neptune_memory.agent_runs).

No graph, no container: every function takes an injected ``query`` callable.
Run alone with ``NEPTUNE_GRAPH_ID=local``.
"""
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
os.environ.setdefault("NEPTUNE_GRAPH_ID", "local")

from neptune_memory import agent_runs as ar  # noqa: E402

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
KEY = b"k" * 32


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    for v in ar.SURFACE_ENV_VARS + ("NEPTUNE_MEMORY_RUN_STALE_HOURS",):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("NEPTUNE_MEMORY_AGENT_RUN_DIR", str(tmp_path / "ptr"))
    monkeypatch.setenv("NEPTUNE_MEMORY_HOME", str(tmp_path / "home"))


class FakeGraph:
    """Records every statement; returns canned rows for the open-runs read."""

    def __init__(self, open_runs=None, mutate_rows=True):
        self.open_runs = open_runs or []
        self.mutate_rows = mutate_rows
        self.calls = []

    def __call__(self, cypher, params=None):
        self.calls.append((cypher, params or {}))
        if "RETURN r.id AS id, r.`" in cypher and "max(" in cypher:
            return list(self.open_runs)
        if "RETURN r.id AS id" in cypher and "CREATE (r:" in cypher:
            return [{"id": params["rid"]}] if self.mutate_rows else []
        if "RETURN r.id AS id, r.`" in cypher:
            return [{"id": params["rid"], "ended": "2026-12-05T12:00:00Z"}]
        return []

    def mutations(self):
        return [c for c, _ in self.calls if "CREATE (r:" in c]


def _start(g, *, surface="pane-A", session="session/s-aaa", **kw):
    args = dict(scope_id="scope/S-1", session_id=session, agent="builder",
                agent_iri="actor/AG-1", person_id="actor/U-1",
                harness="claude-code", harness_version="1.0", model="m1",
                context_snapshot="fp1", query=g, run_id="agent-run/AR-1",
                now=NOW, surface=surface)
    args.update(kw)
    return ar.start_agent_run(**args)


def _open(id, fp, sid="session/s-aaa", hours_ago=1, last_hours_ago=None):
    started = NOW - timedelta(hours=hours_ago)
    last = NOW - timedelta(hours=last_hours_ago) if last_hours_ago is not None else None
    return {"id": id, "fp": ar.surface_fingerprint(fp, key=KEY) if fp else ar.UNKNOWN_SURFACE,
            "sid": sid, "started": started.isoformat(),
            "last": last.isoformat() if last else None}


@pytest.fixture(autouse=True)
def _fixed_key(monkeypatch):
    monkeypatch.setattr(ar, "_host_key", lambda: KEY)


# ── fingerprint and pointer ─────────────────────────────────────────────────

def test_fingerprint_stable_and_pseudonymous():
    a = ar.surface_fingerprint("TMUX-%3", key=KEY)
    assert a == ar.surface_fingerprint("TMUX-%3", key=KEY)
    assert a != ar.surface_fingerprint("TMUX-%4", key=KEY)
    assert "TMUX" not in a and len(a) == 32
    assert a != ar.surface_fingerprint("TMUX-%3", key=b"z" * 32)


def test_no_surface_records_unknown():
    assert ar.surface_fingerprint() == ar.UNKNOWN_SURFACE


def test_surface_env_order(monkeypatch):
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setenv("CMUX_SURFACE_ID", "cmux-9")
    assert ar.surface_id() == "cmux-9"
    monkeypatch.setenv("NEPTUNE_MEMORY_SURFACE_ID", "explicit")
    assert ar.surface_id() == "explicit"


def test_pointer_per_session_and_pane():
    ar.set_active_run_id("agent-run/AR-A", session="s1", surface="A")
    ar.set_active_run_id("agent-run/AR-B", session="s1", surface="B")
    assert ar.active_run_id(session="s1", surface="A") == "agent-run/AR-A"
    assert ar.active_run_id(session="s1", surface="B") == "agent-run/AR-B"
    assert ar.active_run_id(session="s2", surface="A") is None


def test_pointer_modes():
    ar.set_active_run_id("agent-run/AR-A", session="s1", surface="A")
    d = Path(os.environ["NEPTUNE_MEMORY_AGENT_RUN_DIR"])
    f = next(d.iterdir())
    assert oct(f.stat().st_mode & 0o777) == "0o600"
    assert oct(d.stat().st_mode & 0o777) == "0o700"


def test_old_session_only_pointer_still_read():
    ar.set_active_run_id("agent-run/AR-OLD", session="s1", surface=None)
    assert ar.active_run_id(session="s1", surface="A") == "agent-run/AR-OLD"
    # writing a surface pointer replaces it
    ar.set_active_run_id("agent-run/AR-NEW", session="s1", surface="A")
    assert ar.active_run_id(session="s1", surface="A") == "agent-run/AR-NEW"


def test_clear_pointer():
    ar.set_active_run_id("agent-run/AR-A", session="s1", surface="A")
    ar.set_active_run_id(None, session="s1", surface="A")
    assert ar.active_run_id(session="s1", surface="A") is None


# ── start: replacement rule ─────────────────────────────────────────────────

def test_first_run_has_no_informed_by():
    g = FakeGraph()
    r = _start(g)
    assert r == {"id": "agent-run/AR-1", "previous_id": None}
    assert all("wasInformedBy" not in c for c in g.mutations())
    assert all("SET old." not in c for c in g.mutations())


def test_same_pane_replaced_and_is_predecessor():
    g = FakeGraph([_open("agent-run/AR-0", "pane-A")])
    r = _start(g)
    assert r["previous_id"] == "agent-run/AR-0"
    m = g.mutations()[0]
    assert "wasInformedBy" in m and "old.id IN $close_ids" in m
    assert "endedAtTime` IS NULL" in m
    close_ids = [p for c, p in g.calls if "CREATE (r:" in c][0]["close_ids"]
    assert close_ids == ["agent-run/AR-0"]


def test_other_active_pane_kept():
    g = FakeGraph([_open("agent-run/AR-B", "pane-B", last_hours_ago=0.1)])
    r = _start(g)
    assert r["previous_id"] is None
    assert all("close_ids" not in p for _, p in g.calls)


def test_stale_run_from_any_pane_closed_but_not_predecessor():
    g = FakeGraph([_open("agent-run/AR-B", "pane-B", hours_ago=30, last_hours_ago=20)])
    r = _start(g)
    assert r["previous_id"] is None
    ids = [p for c, p in g.calls if "CREATE (r:" in c][0]["close_ids"]
    assert ids == ["agent-run/AR-B"]


def test_stale_window_configurable(monkeypatch):
    runs = [_open("agent-run/AR-B", "pane-B", hours_ago=5, last_hours_ago=3)]
    g = FakeGraph(runs)
    _start(g)
    assert all("close_ids" not in p for _, p in g.calls)
    monkeypatch.setenv("NEPTUNE_MEMORY_RUN_STALE_HOURS", "2")
    g2 = FakeGraph(runs)
    _start(g2)
    assert any(p.get("close_ids") == ["agent-run/AR-B"] for _, p in g2.calls)


def test_plain_terminal_same_session_replaced():
    g = FakeGraph([_open("agent-run/AR-0", None, sid="session/s-aaa", last_hours_ago=0.1)])
    r = _start(g, surface=None)
    assert r["previous_id"] == "agent-run/AR-0"


def test_plain_terminal_other_session_kept():
    g = FakeGraph([_open("agent-run/AR-0", None, sid="session/s-zzz", last_hours_ago=0.1)])
    r = _start(g, surface=None)
    assert r["previous_id"] is None


def test_last_activity_beats_start_for_staleness():
    # started long ago but active a minute ago: not stale
    g = FakeGraph([_open("agent-run/AR-B", "pane-B", hours_ago=40, last_hours_ago=0.01)])
    _start(g)
    assert all("close_ids" not in p for _, p in g.calls)


def test_closed_meanwhile_falls_back_to_plain_create():
    class G(FakeGraph):
        def __call__(self, cypher, params=None):
            if "SET old." in cypher:
                self.calls.append((cypher, params or {}))
                return []  # the close+create mutation matched nothing
            return super().__call__(cypher, params)
    g = G([_open("agent-run/AR-0", "pane-A")])
    r = _start(g)
    assert r["id"] == "agent-run/AR-1"
    assert any("SET old." not in c for c in g.mutations())


def test_children_excluded_by_parent_run_not_lineage():
    g = FakeGraph()
    _start(g)
    read = g.calls[0][0]
    assert "NOT (r)-[:`https://" in read or "parentRun" in read
    assert "wasInformedBy" not in read


def test_subagent_never_closes_parent():
    g = FakeGraph([_open("agent-run/AR-P", "pane-A")])
    _start(g, parent_run_id="agent-run/AR-P")
    assert all("close_ids" not in p for _, p in g.calls)
    assert any("parentRun" in c for c in g.mutations())


# ── destructive check ───────────────────────────────────────────────────────

def test_every_mutation_passes_check_destructive(monkeypatch):
    from neptune_memory import graph
    monkeypatch.setattr(graph, "_is_local_endpoint", lambda: False)
    g = FakeGraph([_open("agent-run/AR-0", "pane-A")])
    _start(g)
    ar.set_active_run_id("agent-run/AR-1", session="session/s-aaa", surface="pane-A")
    ar.close_agent_run(query=g, session="session/s-aaa", surface="pane-A", now=NOW)
    assert g.calls
    for cypher, _ in g.calls:
        graph._check_destructive(cypher)


# ── close ───────────────────────────────────────────────────────────────────

def test_close_confirmed_clears_pointer():
    g = FakeGraph()
    ar.set_active_run_id("agent-run/AR-1", session="s1", surface="A")
    assert ar.close_agent_run(query=g, session="s1", surface="A", now=NOW) is True
    assert ar.active_run_id(session="s1", surface="A") is None


def test_close_unconfirmed_keeps_pointer():
    ar.set_active_run_id("agent-run/AR-1", session="s1", surface="A")
    assert ar.close_agent_run(query=lambda c, p=None: [], session="s1", surface="A") is False
    assert ar.active_run_id(session="s1", surface="A") == "agent-run/AR-1"


def test_close_without_active_run_is_false():
    assert ar.close_agent_run(query=FakeGraph(), session="s1", surface="A") is False


# ── per-pane bindings ───────────────────────────────────────────────────────

@pytest.fixture
def pane(monkeypatch, tmp_path):
    monkeypatch.setenv("NEPTUNE_MEMORY_PANE_DIR", str(tmp_path / "panes"))
    monkeypatch.setenv("NEPTUNE_MEMORY_SURFACE_ID", "pane-A")


def test_binding_roundtrip_uses_fingerprint_not_raw_id(pane, tmp_path):
    assert ar.write_binding("agent", "actor/AG-1") is True
    assert ar.read_binding("agent") == "actor/AG-1"
    names = [p.name for p in (tmp_path / "panes" / "pane-agent").iterdir()]
    assert names == [ar.surface_fingerprint("pane-A", key=KEY)]
    assert "pane-A" not in names[0]


def test_bindings_are_per_pane(pane, monkeypatch):
    ar.write_binding("scope", "scope/S-1")
    monkeypatch.setenv("NEPTUNE_MEMORY_SURFACE_ID", "pane-B")
    assert ar.read_binding("scope") is None


def test_no_surface_pins_nothing(monkeypatch, tmp_path):
    monkeypatch.setenv("NEPTUNE_MEMORY_PANE_DIR", str(tmp_path / "panes"))
    assert ar.write_binding("agent", "actor/AG-1") is False
    assert ar.read_binding("agent") is None


def test_snapshot_and_restore(pane):
    ar.write_binding("agent", "actor/AG-1")
    snap = ar.snapshot_bindings()
    ar.write_binding("agent", "actor/AG-2")
    ar.write_binding("model", "m9")
    ar.restore_bindings(snap)
    assert ar.read_binding("agent") == "actor/AG-1"
    assert ar.read_binding("model") is None


def test_clear_bindings(pane):
    for k in ar.BINDING_KINDS:
        ar.write_binding(k, "x")
    ar.clear_bindings()
    assert ar.snapshot_bindings() == {k: None for k in ar.BINDING_KINDS}


def test_pointer_accepts_full_iri_or_short_session():
    ar.set_active_run_id("run-1", session="session/s-abc", surface="A")
    assert ar.active_run_id(session="s-abc", surface="A") == "run-1"


# ── consumers of the pane bindings ──────────────────────────────────────────

def test_scope_order_env_then_pane_then_folder(pane, tmp_path, monkeypatch):
    from neptune_memory import run_scope
    folder = tmp_path / "proj"
    (folder / "neptune-memory-state").mkdir(parents=True, mode=0o700)
    (folder / "neptune-memory-state" / "scope-id").write_text("S-aaaaaaaaaaaa\n")
    os.chmod(folder / "neptune-memory-state" / "scope-id", 0o600)
    monkeypatch.delenv("NEPTUNE_MEMORY_SCOPE_ID", raising=False)
    assert run_scope.resolve_scope_id(str(folder)) == "scope/S-aaaaaaaaaaaa"      # folder
    ar.write_binding("scope", "scope/S-bbbbbbbbbbbb")
    assert run_scope.resolve_scope_id(str(folder)) == "scope/S-bbbbbbbbbbbb"      # pane beats folder
    monkeypatch.setenv("NEPTUNE_MEMORY_SCOPE_ID", "S-cccccccccccc")
    assert run_scope.resolve_scope_id(str(folder)) == "scope/S-cccccccccccc"      # worker env beats pane
    # a caller passing its own environ never sees the pane step
    assert run_scope.resolve_scope_id(str(folder), environ={}) == "scope/S-aaaaaaaaaaaa"


def test_scope_without_surface_is_unchanged(tmp_path, monkeypatch):
    from neptune_memory import run_scope
    monkeypatch.setenv("NEPTUNE_MEMORY_PANE_DIR", str(tmp_path / "panes"))
    monkeypatch.delenv("NEPTUNE_MEMORY_SCOPE_ID", raising=False)
    assert run_scope.resolve_scope_id(str(tmp_path)) is None


def test_room_identity_prefers_pane_agent_then_file(pane, tmp_path):
    from neptune_memory import rooms
    assert rooms.current_agent_iri(str(tmp_path)) is None           # no file, no binding
    ar.write_binding("agent", "actor/AG-0a1b2c3d")
    assert rooms.current_agent_iri(str(tmp_path)) == "actor/AG-0a1b2c3d"
    ar.write_binding("agent", "not-an-agent")
    assert rooms.current_agent_iri(str(tmp_path)) is None           # invalid binding ignored


def test_attribution_uses_pane_agent(pane, monkeypatch):
    from neptune_memory import graph
    monkeypatch.setattr(graph, "_graph_endpoint", lambda: "https://g.example")
    monkeypatch.setattr(graph, "_agent_node_id_cached", None)
    ar.write_binding("agent", "actor/AG-0a1b2c3d")
    assert graph._ensure_agent_node() == "https://g.example/actor/AG-0a1b2c3d"
    ar.clear_binding("agent")
    monkeypatch.setattr(graph, "_query_write",
                        lambda cy, params=None, **k: [{"id": "https://g.example/actor/AG-ffffffff"}])
    assert graph._ensure_agent_node() == "https://g.example/actor/AG-ffffffff"
