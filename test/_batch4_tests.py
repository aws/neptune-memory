#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Batch 4: Missing Phase 8 replay filtering tests (8.2, 8.3, 8.5, 8.7–8.13)."""
import importlib.util, io, json, os, sys, tempfile
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import patch, MagicMock

_dir = os.path.dirname(os.path.abspath(__file__))
_project = os.path.dirname(_dir)
sys.path.insert(0, _project)

# Import replay module
_replay_spec = importlib.util.spec_from_file_location(
    "replay_audit", os.path.join(_project, "bin", "replay-audit.py"))
_replay_mod = importlib.util.module_from_spec(_replay_spec)
_replay_spec.loader.exec_module(_replay_mod)

# ── Helpers ───────────────────────────────────────────────────────────────

_counts = {"pass": 0, "fail": 0}


def test(name):
    def decorator(fn):
        try:
            fn()
            print(f"  ✓ {name}")
            _counts["pass"] += 1
        except Exception as e:
            import traceback
            print(f"  ✗ {name}: {e}")
            traceback.print_exc()
            _counts["fail"] += 1
    return decorator


def _make_entry(ts, op="TaskCreate", graph="g-test", title="t", eid="task/T-1", **extra):
    e = {"$v": 1, "ts": ts, "seq": 1, "op": op,
         "graph": graph, "req": {"title": title}, "res": {"id": eid}}
    e.update(extra)
    return e


# ══════════════════════════════════════════════════════════════════════════
# PHASE 8: Replay Filtering (continued)
# ══════════════════════════════════════════════════════════════════════════
print("\n── Phase 8: Replay Filtering (batch 4) ──")


@test("8.2 --before skips entries after timestamp (upper bound exclusive)")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        f = Path(tmpdir) / "test.jsonl"
        e1 = _make_entry("2026-05-01T10:00:00+00:00", eid="task/T-1", title="before")
        e2 = _make_entry("2026-05-10T10:00:00+00:00", eid="task/T-2", title="after")
        f.write_text(json.dumps(e1) + "\n" + json.dumps(e2) + "\n")
        buf = io.StringIO()
        with redirect_stdout(buf):
            _replay_mod.replay(str(f), dry_run=True, before="2026-05-05T00:00:00+00:00")
        output = buf.getvalue()
        assert "T-1" in output
        assert "T-2" not in output


@test("8.3 Entry at exactly --before timestamp → included (> not >=)")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        f = Path(tmpdir) / "test.jsonl"
        e1 = _make_entry("2026-05-05T00:00:00+00:00", eid="task/T-exact", title="exact")
        f.write_text(json.dumps(e1) + "\n")
        buf = io.StringIO()
        with redirect_stdout(buf):
            _replay_mod.replay(str(f), dry_run=True, before="2026-05-05T00:00:00+00:00")
        output = buf.getvalue()
        assert "T-exact" in output


@test("8.5 --graph mismatch with NEPTUNE_GRAPH_ID → confirmation prompt (mock input)")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        f = Path(tmpdir) / "test.jsonl"
        e1 = _make_entry("2026-05-01T10:00:00+00:00", graph="g-source", eid="task/T-1")
        f.write_text(json.dumps(e1) + "\n")
        env = {"NEPTUNE_GRAPH_ID": "g-target", "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:9876"}
        with patch.dict(os.environ, env, clear=False):
            # User declines
            with patch("builtins.input", return_value="NO"):
                err_buf = io.StringIO()
                with redirect_stderr(err_buf):
                    _replay_mod.replay(str(f), dry_run=False, graph="g-source")
                assert "Aborted" in err_buf.getvalue()


@test("8.7 Checkpoint file: replay 10 entries, kill at 5, restart → resumes at 6")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        f = Path(tmpdir) / "test.jsonl"
        entries = [_make_entry(f"2026-05-01T{i:02d}:00:00+00:00",
                               eid=f"task/T-{i}", title=f"t{i}") for i in range(1, 11)]
        f.write_text("\n".join(json.dumps(e) for e in entries) + "\n")

        # Simulate crash at entry 5: write checkpoint manually
        checkpoint = Path(str(f) + ".checkpoint")
        checkpoint.write_text("5")

        buf = io.StringIO()
        with redirect_stdout(buf):
            _replay_mod.replay(str(f), dry_run=True)
        lines = [l for l in buf.getvalue().splitlines() if "DRY-RUN" in l]
        # Entries 1-5 skipped, 6-10 replayed = 5 lines
        assert len(lines) == 5, f"Expected 5 replayed, got {len(lines)}: {lines}"
        joined = "\n".join(lines)
        for i in range(6, 11):
            assert f"T-{i}" in joined
        # Checkpoint cleaned after successful completion
        assert not checkpoint.exists()


@test("8.8 --replay on empty file → stats all zero, clean exit")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        f = Path(tmpdir) / "test.jsonl"
        f.write_text("")
        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            _replay_mod.replay(str(f), dry_run=True)
        output = err_buf.getvalue()
        assert "replayed: 0" in output


@test("8.9 --replay on single-entry file → 1 replayed, checkpoint cleaned")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        f = Path(tmpdir) / "test.jsonl"
        e1 = _make_entry("2026-05-01T10:00:00+00:00", eid="task/T-solo", title="solo")
        f.write_text(json.dumps(e1) + "\n")
        checkpoint = Path(str(f) + ".checkpoint")

        buf = io.StringIO()
        err_buf = io.StringIO()
        with redirect_stdout(buf), redirect_stderr(err_buf):
            _replay_mod.replay(str(f), dry_run=True)
        assert "T-solo" in buf.getvalue()
        assert "replayed: 1" in err_buf.getvalue()
        assert not checkpoint.exists()


@test("8.10 Entry with Unicode in title (emoji, CJK) → preserved through replay")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        f = Path(tmpdir) / "test.jsonl"
        title = "🚀 任务 テスト"
        e1 = _make_entry("2026-05-01T10:00:00+00:00", eid="task/T-uni", title=title)
        f.write_text(json.dumps(e1, ensure_ascii=False) + "\n")
        buf = io.StringIO()
        with redirect_stdout(buf):
            _replay_mod.replay(str(f), dry_run=True)
        assert "T-uni" in buf.getvalue()
        # Verify the file can be re-read and title preserved
        parsed = json.loads(f.read_text().strip())
        assert parsed["req"]["title"] == title


@test("8.11 --dry-run with graph mismatch → no prompt, dry-run output shown")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        f = Path(tmpdir) / "test.jsonl"
        e1 = _make_entry("2026-05-01T10:00:00+00:00", graph="g-source", eid="task/T-1")
        f.write_text(json.dumps(e1) + "\n")
        env = {"NEPTUNE_GRAPH_ID": "g-target", "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:9876"}
        with patch.dict(os.environ, env, clear=False):
            # input should NOT be called in dry-run mode
            with patch("builtins.input", side_effect=AssertionError("input should not be called")):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    _replay_mod.replay(str(f), dry_run=True, graph="g-source")
                assert "DRY-RUN" in buf.getvalue()


@test("8.12 Entries with graph='g-abc' and graph='g-xyz', --graph g-abc → only g-abc replayed")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        f = Path(tmpdir) / "test.jsonl"
        e1 = _make_entry("2026-05-01T10:00:00+00:00", graph="g-abc", eid="task/T-abc", title="abc")
        e2 = _make_entry("2026-05-01T11:00:00+00:00", graph="g-xyz", eid="task/T-xyz", title="xyz")
        f.write_text(json.dumps(e1) + "\n" + json.dumps(e2) + "\n")
        buf = io.StringIO()
        err_buf = io.StringIO()
        with redirect_stdout(buf), redirect_stderr(err_buf):
            _replay_mod.replay(str(f), dry_run=True, graph="g-abc")
        output = buf.getvalue()
        assert "T-abc" in output
        assert "T-xyz" not in output
        assert "skipped_graph: 1" in err_buf.getvalue()


@test("8.13 Entry with no 'graph' field, --graph specified → skipped (no match)")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        f = Path(tmpdir) / "test.jsonl"
        e1 = {"$v": 1, "ts": "2026-05-01T10:00:00+00:00", "seq": 1, "op": "TaskCreate",
              "req": {"title": "no-graph"}, "res": {"id": "task/T-ng"}}
        # No "graph" field at all
        f.write_text(json.dumps(e1) + "\n")
        buf = io.StringIO()
        err_buf = io.StringIO()
        with redirect_stdout(buf), redirect_stderr(err_buf):
            _replay_mod.replay(str(f), dry_run=True, graph="g-abc")
        assert "T-ng" not in buf.getvalue()
        assert "skipped_graph: 1" in err_buf.getvalue()


# ══════════════════════════════════════════════════════════════════════════
# Summary
# ══════════════════════════════════════════════════════════════════════════
print(f"\n{'═' * 60}")
print(f"  Batch 4 Results: {_counts['pass']} passed, {_counts['fail']} failed")
print(f"{'═' * 60}")
if _counts["fail"]:
    sys.exit(1)
