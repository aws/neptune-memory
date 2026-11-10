#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Phase 7 prepare tests (batch 3): 7.2, 7.5, 7.6, 7.7, 7.8, 7.9, 7.10."""
import gzip, importlib.util, json, os, sys, tempfile
from io import StringIO
from pathlib import Path

import pytest

_dir = os.path.dirname(os.path.abspath(__file__))
_project = os.path.dirname(_dir)
sys.path.insert(0, _project)

# Load replay-audit.py as a module
_spec = importlib.util.spec_from_file_location(
    "replay_audit", os.path.join(_project, "bin", "replay-audit.py"))
_replay_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_replay_mod)


# Each @test case is registered here and runs as one pytest case
# (test_case at the end of the file), in definition order. A script run goes
# through pytest.main, so every lane runs and counts the same cases.
_CASES = []


def test(name):
    def decorator(fn):
        _CASES.append((name, fn))
    return decorator


test.__test__ = False  # the registering decorator, not a case


print("\n── Phase 7: Prepare (batch 3) ──")


@test("7.2 Mixed .jsonl + .jsonl.gz both included")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        d = Path(tmpdir) / "input"
        d.mkdir()
        e1 = {"$v": 1, "ts": "2026-05-01T10:00:00Z", "seq": 1, "op": "TaskCreate",
              "graph": "g-test", "req": {"title": "from-gz"}, "res": {"id": "task/T-1"}}
        e2 = {"$v": 1, "ts": "2026-05-01T11:00:00Z", "seq": 2, "op": "ScopeCreate",
              "graph": "g-test", "req": {"name": "s", "kind": "project"}, "res": {"id": "scope/S-1"}}
        with gzip.open(d / "a.jsonl.gz", "wt") as f:
            f.write(json.dumps(e1) + "\n")
        with open(d / "b.jsonl", "w") as f:
            f.write(json.dumps(e2) + "\n")
        out = Path(tmpdir) / "merged.jsonl"
        _replay_mod.prepare(str(d), str(out))
        lines = out.read_text().strip().splitlines()
        assert len(lines) == 2
        ops = [json.loads(l)["op"] for l in lines]
        assert "TaskCreate" in ops
        assert "ScopeCreate" in ops


@test("7.5 Depth-3 dependency: Argument→Position→Issue reordered correctly")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        d = Path(tmpdir) / "input"
        d.mkdir()
        # All have early timestamps but depend on each other: arg→pos→issue
        arg = {"$v": 1, "ts": "2026-05-01T08:00:00Z", "seq": 1, "op": "IBISAddArgument",
               "graph": "g-test", "req": {"claim": "c", "supports": "position/P-1"},
               "res": {"id": "argument/A-1"}}
        pos = {"$v": 1, "ts": "2026-05-01T09:00:00Z", "seq": 2, "op": "IBISAddPosition",
               "graph": "g-test", "req": {"text": "p", "addresses": "issue/I-1"},
               "res": {"id": "position/P-1"}}
        issue = {"$v": 1, "ts": "2026-05-01T10:00:00Z", "seq": 3, "op": "IBISCreateIssue",
                 "graph": "g-test", "req": {"text": "q?"},
                 "res": {"id": "issue/I-1"}}
        with open(d / "a.jsonl", "w") as f:
            f.write(json.dumps(arg) + "\n")
            f.write(json.dumps(pos) + "\n")
            f.write(json.dumps(issue) + "\n")
        out = Path(tmpdir) / "merged.jsonl"
        _replay_mod.prepare(str(d), str(out))
        lines = out.read_text().strip().splitlines()
        ops = [json.loads(l)["op"] for l in lines]
        assert ops.index("IBISCreateIssue") < ops.index("IBISAddPosition")
        assert ops.index("IBISAddPosition") < ops.index("IBISAddArgument")


@test("7.6 Circular dependency: both emitted with warning")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        d = Path(tmpdir) / "input"
        d.mkdir()
        # A references B's id, B references A's id → circular
        a = {"$v": 1, "ts": "2026-05-01T10:00:00Z", "seq": 1, "op": "IBISAddPosition",
             "graph": "g-test", "req": {"text": "a", "addresses": "issue/B-1"},
             "res": {"id": "issue/A-1"}}
        b = {"$v": 1, "ts": "2026-05-01T10:01:00Z", "seq": 2, "op": "IBISCreateIssue",
             "graph": "g-test", "req": {"text": "b", "parent_issue": "issue/A-1"},
             "res": {"id": "issue/B-1"}}
        with open(d / "a.jsonl", "w") as f:
            f.write(json.dumps(a) + "\n")
            f.write(json.dumps(b) + "\n")
        out = Path(tmpdir) / "merged.jsonl"
        import io
        from contextlib import redirect_stderr
        stderr_buf = io.StringIO()
        with redirect_stderr(stderr_buf):
            _replay_mod.prepare(str(d), str(out))
        lines = out.read_text().strip().splitlines()
        # Both entries must be emitted (termination guarantee)
        assert len(lines) == 2
        # Warning about unresolvable dep
        assert "unresolvable" in stderr_buf.getvalue().lower() or "WARN" in stderr_buf.getvalue()


@test("7.7 Reference to ID not in log (pre-PITR) → not deferred")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        d = Path(tmpdir) / "input"
        d.mkdir()
        # Position references an issue ID that doesn't exist in the log
        pos = {"$v": 1, "ts": "2026-05-01T10:00:00Z", "seq": 1, "op": "IBISAddPosition",
               "graph": "g-test", "req": {"text": "p", "addresses": "issue/EXTERNAL-1"},
               "res": {"id": "position/P-1"}}
        with open(d / "a.jsonl", "w") as f:
            f.write(json.dumps(pos) + "\n")
        out = Path(tmpdir) / "merged.jsonl"
        _replay_mod.prepare(str(d), str(out))
        lines = out.read_text().strip().splitlines()
        # Entry should be emitted (not deferred forever) since EXTERNAL-1 is not in id_to_idx
        assert len(lines) == 1
        assert json.loads(lines[0])["op"] == "IBISAddPosition"


@test("7.8 Entry with $v: 2 (future schema) → passes through (or warning)")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        d = Path(tmpdir) / "input"
        d.mkdir()
        e = {"$v": 2, "ts": "2026-05-01T10:00:00Z", "seq": 1, "op": "TaskCreate",
             "graph": "g-test", "req": {"title": "future"}, "res": {"id": "task/T-F"}}
        with open(d / "a.jsonl", "w") as f:
            f.write(json.dumps(e) + "\n")
        out = Path(tmpdir) / "merged.jsonl"
        _replay_mod.prepare(str(d), str(out))
        lines = out.read_text().strip().splitlines()
        # Should still be included (prepare doesn't filter by $v)
        assert len(lines) == 1
        assert json.loads(lines[0])["$v"] == 2


@test("7.9 Trailing blank lines → skipped, no crash")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        d = Path(tmpdir) / "input"
        d.mkdir()
        e = {"$v": 1, "ts": "2026-05-01T10:00:00Z", "seq": 1, "op": "TaskCreate",
             "graph": "g-test", "req": {"title": "ok"}, "res": {"id": "task/T-1"}}
        with open(d / "a.jsonl", "w") as f:
            f.write(json.dumps(e) + "\n")
            f.write("\n\n\n")  # trailing blank lines
        out = Path(tmpdir) / "merged.jsonl"
        _replay_mod.prepare(str(d), str(out))
        lines = out.read_text().strip().splitlines()
        assert len(lines) == 1


@test("7.10 Entry with no op field → filtered out")
def _():
    with tempfile.TemporaryDirectory() as tmpdir:
        d = Path(tmpdir) / "input"
        d.mkdir()
        good = {"$v": 1, "ts": "2026-05-01T10:00:00Z", "seq": 1, "op": "TaskCreate",
                "graph": "g-test", "req": {"title": "ok"}, "res": {"id": "task/T-1"}}
        # No "op" field and no "res" field → filtered by `"res" in e` check
        bad = {"$v": 1, "ts": "2026-05-01T10:01:00Z", "seq": 2, "graph": "g-test",
               "req": {"title": "bad"}}
        with open(d / "a.jsonl", "w") as f:
            f.write(json.dumps(good) + "\n")
            f.write(json.dumps(bad) + "\n")
        out = Path(tmpdir) / "merged.jsonl"
        _replay_mod.prepare(str(d), str(out))
        lines = out.read_text().strip().splitlines()
        assert len(lines) == 1
        assert json.loads(lines[0])["op"] == "TaskCreate"


@pytest.mark.parametrize("fn", [fn for _, fn in _CASES], ids=[name for name, _ in _CASES])
def test_case(fn):
    fn()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
