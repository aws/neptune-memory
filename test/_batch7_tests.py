#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Phase 11: Replay — Idempotency and Error Recovery tests."""
import importlib.util, json, os, sys, tempfile
from pathlib import Path
from unittest.mock import patch

_dir = os.path.dirname(os.path.abspath(__file__))
_project = os.path.dirname(_dir)
sys.path.insert(0, _project)
sys.path.insert(0, os.path.join(_project, "bin"))

from test.harness import _preamble, _clear, _counts, test
import neptune_memory.graph as _graph
import neptune_memory.server as _server

# Import replay module
_replay_spec = importlib.util.spec_from_file_location(
    "replay_audit", os.path.join(_project, "bin", "replay-audit.py"))
_replay_mod = importlib.util.module_from_spec(_replay_spec)
_replay_spec.loader.exec_module(_replay_mod)

# ── Helpers ───────────────────────────────────────────────────────────────

def _make_entry(op, req, res, ts="2026-05-01T10:00:00+00:00", seq=1, graph="local"):
    return {"$v": 1, "ts": ts, "seq": seq, "op": op, "graph": graph, "req": req, "res": res}


def _write_jsonl(entries, path):
    with open(path, "w") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")


def _count_nodes_with_id(entity_id):
    rows = _graph._raw_query("MATCH (n {id: $id}) RETURN count(n) AS c", {"id": entity_id})
    return rows[0]["c"] if rows else 0


def _count_all_user_nodes():
    """Count non-infrastructure nodes (those with id containing /task/ or /scope/ etc)."""
    rows = _graph._raw_query(
        "MATCH (n) WHERE n.id CONTAINS '/task/' OR n.id CONTAINS '/scope/' "
        "OR n.id CONTAINS '/issue/' RETURN count(n) AS c")
    return rows[0]["c"] if rows else 0


# ══════════════════════════════════════════════════════════════════════════
# PHASE 11: Idempotency and Error Recovery
# ══════════════════════════════════════════════════════════════════════════
print("\n── Phase 11: Idempotency and Error Recovery ──")


@test("11.1 Entity already exists → skipped_exists")
def _():
    # Create entity directly
    from neptune_memory.graph import _store_jsonld, _resolve_id
    oid = "task/T-idem11001"
    full_id = _resolve_id(oid)
    _store_jsonld({"@type": "memory:Task", "@id": oid, "title": "pre-existing"}, validate=True)

    # Replay entry with same ID
    with tempfile.TemporaryDirectory() as tmpdir:
        f = Path(tmpdir) / "test.jsonl"
        _write_jsonl([_make_entry("TaskCreate",
                                  {"title": "pre-existing"},
                                  {"id": oid})], f)
        import io
        from contextlib import redirect_stderr
        buf = io.StringIO()
        with redirect_stderr(buf):
            _replay_mod.replay(str(f), dry_run=False)

    # Not duplicated
    assert _count_nodes_with_id(full_id) == 1
    # Stats printed to stderr should show skipped_exists
    assert "skipped_exists" in buf.getvalue()


@test("11.2 Edge already exists → MERGE is no-op")
def _():
    from neptune_memory.graph import _store_jsonld, _store_edge, _resolve_id, _raw_query
    from neptune_memory.vocab import DCTERMS_IS_PART_OF

    scope_id = "scope/S-idem11002"
    task_id = "task/T-idem11002"
    _store_jsonld({"@type": "memory:Project", "@id": scope_id, "label": "s"}, validate=True)
    _store_jsonld({"@type": "memory:Task", "@id": task_id, "title": "t"}, validate=True)
    _store_edge(_resolve_id(task_id), DCTERMS_IS_PART_OF, _resolve_id(scope_id),
                validate=False, merge=True)

    # Replay edge op
    with tempfile.TemporaryDirectory() as tmpdir:
        f = Path(tmpdir) / "test.jsonl"
        _write_jsonl([_make_entry("ScopeAddMember",
                                  {"entity": task_id, "scope": scope_id},
                                  {})], f)
        _replay_mod.replay(str(f), dry_run=False)

    # Only one edge
    rows = _raw_query(
        f"MATCH (a {{id: $src}})-[r:`{DCTERMS_IS_PART_OF}`]->(b {{id: $tgt}}) RETURN count(r) AS c",
        {"src": _resolve_id(task_id), "tgt": _resolve_id(scope_id)})
    assert rows[0]["c"] == 1


@test("11.3 Full replay twice → no duplicates")
def _():
    entries = [
        _make_entry("ScopeCreate", {"name": f"s{i}", "kind": "project"},
                    {"id": f"scope/S-idem1103{i}"}, seq=i)
        for i in range(5)
    ]
    with tempfile.TemporaryDirectory() as tmpdir:
        f = Path(tmpdir) / "test.jsonl"
        _write_jsonl(entries, f)

        _replay_mod.replay(str(f), dry_run=False)
        count1 = _graph._raw_query("MATCH (n) RETURN count(n) AS c")[0]["c"]

        _replay_mod.replay(str(f), dry_run=False)
        count2 = _graph._raw_query("MATCH (n) RETURN count(n) AS c")[0]["c"]

    assert count1 == count2


@test("11.4 Partial replay then full replay → correct final state")
def _():
    from neptune_memory.graph import _resolve_id
    entries = [
        _make_entry("ScopeCreate", {"name": f"p{i}", "kind": "project"},
                    {"id": f"scope/S-idem1104{i}"}, seq=i)
        for i in range(10)
    ]
    with tempfile.TemporaryDirectory() as tmpdir:
        f = Path(tmpdir) / "test.jsonl"
        _write_jsonl(entries, f)

        # Write checkpoint at line 5 (first 5 already processed)
        cp = Path(str(f) + ".checkpoint")
        cp.write_text("5")

        _replay_mod.replay(str(f), dry_run=False)

    # All 10 should exist (first 5 were "already done" via checkpoint,
    # lines 6-10 replayed; but lines 1-5 entities don't exist in graph
    # since we only checkpointed, not actually replayed them).
    # The test intent: partial + full = correct state.
    # Re-run full (no checkpoint now since replay cleans it up)
    with tempfile.TemporaryDirectory() as tmpdir:
        f = Path(tmpdir) / "test.jsonl"
        _write_jsonl(entries, f)
        _replay_mod.replay(str(f), dry_run=False)

    for i in range(10):
        full_id = _resolve_id(f"scope/S-idem1104{i}")
        assert _count_nodes_with_id(full_id) == 1, f"Missing scope S-idem1104{i}"


@test("11.5 _store_jsonld raises on 3rd → checkpoint=2, restart resumes at 3")
def _():
    entries = [
        _make_entry("ScopeCreate", {"name": f"c{i}", "kind": "project"},
                    {"id": f"scope/S-idem1105{i}"}, seq=i)
        for i in range(5)
    ]
    call_count = {"n": 0}
    _orig_store = _graph._store_jsonld

    def _bomb(*args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 3:
            raise KeyboardInterrupt("simulated crash")
        return _orig_store(*args, **kwargs)

    with tempfile.TemporaryDirectory() as tmpdir:
        f = Path(tmpdir) / "test.jsonl"
        _write_jsonl(entries, f)
        cp = Path(str(f) + ".checkpoint")

        with patch.object(_graph, "_store_jsonld", side_effect=_bomb):
            try:
                _replay_mod.replay(str(f), dry_run=False)
            except KeyboardInterrupt:
                pass

        # Checkpoint should contain "2" (last successful line)
        assert cp.exists(), "Checkpoint file not created"
        assert cp.read_text().strip() == "2"

        # Restart: resumes at line 3
        call_count["n"] = 0
        _replay_mod.replay(str(f), dry_run=False)

    # All 5 should exist now
    from neptune_memory.graph import _resolve_id
    for i in range(5):
        assert _count_nodes_with_id(_resolve_id(f"scope/S-idem1105{i}")) == 1


@test("11.6 _set_status raises → entity exists without status edge")
def _():
    from neptune_memory.graph import _resolve_id
    from neptune_memory.vocab import MEMORY_STATUS

    entries = [_make_entry("TaskCreate", {"title": "no-status"}, {"id": "task/T-idem11060"})]
    _orig_set_status = _graph._set_status

    def _fail_status(*args, **kwargs):
        raise RuntimeError("simulated status failure")

    with tempfile.TemporaryDirectory() as tmpdir:
        f = Path(tmpdir) / "test.jsonl"
        _write_jsonl(entries, f)

        with patch("neptune_memory.graph._set_status", side_effect=_fail_status):
            import io
            from contextlib import redirect_stderr
            buf = io.StringIO()
            with redirect_stderr(buf):
                _replay_mod.replay(str(f), dry_run=False)

    # Entity node exists (store_jsonld succeeded before _set_status)
    full_id = _resolve_id("task/T-idem11060")
    assert _count_nodes_with_id(full_id) == 1

    # No status edge (known gap)
    rows = _graph._raw_query(
        f"MATCH (n {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) RETURN count(s) AS c",
        {"id": full_id})
    assert rows[0]["c"] == 0


@test("11.7 Unknown op → skipped_error")
def _():
    entries = [_make_entry("UnknownTool", {"foo": "bar"}, {"id": "task/T-idem11070"})]
    with tempfile.TemporaryDirectory() as tmpdir:
        f = Path(tmpdir) / "test.jsonl"
        _write_jsonl(entries, f)

        import io
        from contextlib import redirect_stderr
        buf = io.StringIO()
        with redirect_stderr(buf):
            _replay_mod.replay(str(f), dry_run=False)

    output = buf.getvalue()
    assert "no handler" in output
    assert "skipped_error" in output


# ══════════════════════════════════════════════════════════════════════════
# Summary
# ══════════════════════════════════════════════════════════════════════════
print(f"\n{'═' * 60}")
print(f"  Phase 11 Results: {_counts['pass']} passed, {_counts['fail']} failed")
print(f"{'═' * 60}")
if _counts["fail"]:
    sys.exit(1)
