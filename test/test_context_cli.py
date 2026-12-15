# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for bin/neptune-memory-context — stateless context block CLI.

Validation paths run the CLI as a subprocess (its real interface).
Query paths load the CLI as a module and mock the graph layer, following
the test_stop_hook_storage_mode.py loader pattern.
"""
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "bin" / "neptune-memory-context"
PYTHON = sys.executable


def _load_cli():
    loader = importlib.machinery.SourceFileLoader("context_cli", str(CLI))
    spec = importlib.util.spec_from_loader("context_cli", loader, origin=str(CLI))
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = str(CLI)
    loader.exec_module(mod)
    return mod


def _run_subprocess(payload, extra_env=None, raw_stdin=None, args=None):
    env = os.environ.copy()
    env.pop("NEPTUNE_GRAPH_ID", None)
    if extra_env:
        env.update(extra_env)
    stdin = raw_stdin if raw_stdin is not None else json.dumps(payload)
    return subprocess.run(
        [PYTHON, str(CLI)] + (args or []), input=stdin, capture_output=True,
        text=True, env=env, cwd=str(ROOT), timeout=60)


class TestValidation:
    def test_missing_scope_exit_2(self):
        p = _run_subprocess({"contract_version": 1},
                            extra_env={"NEPTUNE_GRAPH_ID": "g-test"})
        assert p.returncode == 2
        assert "scope_id" in p.stderr

    def test_missing_graph_id_exit_2(self):
        p = _run_subprocess({"scope_id": "scope/S-abc"})
        assert p.returncode == 2
        assert "NEPTUNE_GRAPH_ID" in p.stderr

    def test_bad_json_exit_2(self):
        p = _run_subprocess(None, raw_stdin="{nope",
                            extra_env={"NEPTUNE_GRAPH_ID": "g-test"})
        assert p.returncode == 2

    def test_bad_max_constraints_exit_2(self):
        p = _run_subprocess({"scope_id": "scope/S-abc", "max_constraints": "lots"},
                            extra_env={"NEPTUNE_GRAPH_ID": "g-test"})
        assert p.returncode == 2
        assert "max_constraints" in p.stderr


class TestBlockRendering:
    def _run_main(self, payload, query_rows):
        """Load CLI module and run main() with graph layer mocked."""
        mod = _load_cli()
        out = io.StringIO()
        with patch.dict(os.environ, {"NEPTUNE_GRAPH_ID": "g-test"}):
            with patch("sys.stdin", io.StringIO(json.dumps(payload))):
                with patch("neptune_memory.graph._query",
                           return_value=query_rows) as q:
                    with patch("neptune_memory.graph._resolve_id",
                               side_effect=lambda s: s):
                        with patch("sys.stdout", out):
                            mod.main()
        return out.getvalue()

    def test_constraints_block(self):
        rows = [
            {"id": "constraint/CN-001", "text": "Never delete tests"},
            {"id": "constraint/CN-002", "text": "Redact secrets"},
        ]
        out = self._run_main({"scope_id": "scope/S-abc"}, rows)
        assert "Active constraints for scope scope/S-abc" in out
        assert "- CN-001: Never delete tests" in out
        assert "- CN-002: Redact secrets" in out

    def test_constraint_query_excludes_deprecated_status(self):
        """The constraint query leaves out a deprecated constraint before the
        LIMIT (so it takes no slot) and keeps one with no status edge."""
        from neptune_memory.vocab import MEMORY_STATUS, STATUS_DEPRECATED
        mod = _load_cli()
        captured = []

        def fake_query(q, *args, **kwargs):
            captured.append(q)
            return []

        with patch.dict(os.environ, {"NEPTUNE_GRAPH_ID": "g-test"}):
            with patch("sys.stdin", io.StringIO(json.dumps({"scope_id": "scope/S-abc"}))):
                with patch("neptune_memory.graph._query", side_effect=fake_query):
                    with patch("neptune_memory.graph._resolve_id",
                               side_effect=lambda s: s):
                        with patch("sys.stdout", io.StringIO()):
                            mod.main()
        q = captured[0]
        pred = f"WHERE NOT (c)-[:`{MEMORY_STATUS}`]->({{id: '{STATUS_DEPRECATED}'}})"
        assert pred in q
        assert q.index(pred) < q.index("LIMIT")
        assert q.index(pred) < q.index("RETURN")

    def test_empty_scope_prints_nothing(self):
        out = self._run_main({"scope_id": "scope/S-abc"}, [])
        assert out == ""

    def test_overflow_header(self):
        rows = [{"id": f"constraint/CN-{i:03d}", "text": f"c{i}"}
                for i in range(4)]
        out = self._run_main({"scope_id": "scope/S-abc",
                              "max_constraints": 3}, rows)
        assert "(3 of 4+" in out
        assert "CN-003" not in out  # truncated to max

    def test_query_failure_exit_1(self):
        mod = _load_cli()
        with patch.dict(os.environ, {"NEPTUNE_GRAPH_ID": "g-test"}):
            with patch("sys.stdin", io.StringIO(json.dumps({"scope_id": "scope/S-abc"}))):
                with patch("neptune_memory.graph._query",
                           side_effect=RuntimeError("boom")):
                    with patch("neptune_memory.graph._resolve_id",
                               side_effect=lambda s: s):
                        with pytest.raises(SystemExit) as exc:
                            mod.main()
        assert exc.value.code == 1


class TestListScopes:
    BASE = "https://g-test.us-east-1.neptune-graph.amazonaws.com"

    def _run_list(self, query_rows):
        """Load CLI module and run list_scopes() with graph layer mocked."""
        mod = _load_cli()
        out = io.StringIO()
        with patch.dict(os.environ, {"NEPTUNE_GRAPH_ID": "g-test"}):
            with patch("neptune_memory.graph._query",
                       return_value=query_rows):
                with patch("sys.stdout", out):
                    mod.list_scopes()
        return json.loads(out.getvalue())

    def test_missing_graph_id_exit_2(self):
        p = _run_subprocess(None, raw_stdin="", args=["--list-scopes"])
        assert p.returncode == 2
        assert "NEPTUNE_GRAPH_ID" in p.stderr

    def test_ignores_stdin(self):
        # List mode must not require or consume a stdin payload.
        p = _run_subprocess(None, raw_stdin="{nope", args=["--list-scopes"])
        assert p.returncode == 2  # fails on GRAPH_ID, not on stdin JSON
        assert "NEPTUNE_GRAPH_ID" in p.stderr

    def test_tree_output(self):
        rows = [
            {"id": f"{self.BASE}/scope/S-00008001", "label": "ElastiCache Team",
             "kind": "workspace", "parent": None},
            {"id": f"{self.BASE}/scope/S-00008002", "label": "VersionCurrency",
             "kind": "project", "parent": f"{self.BASE}/scope/S-00008001"},
        ]
        doc = self._run_list(rows)
        assert doc["contract_version"] == 1
        assert doc["scopes"] == [
            {"id": "scope/S-00008001", "label": "ElastiCache Team",
             "kind": "workspace", "parent": None},
            {"id": "scope/S-00008002", "label": "VersionCurrency",
             "kind": "project", "parent": "scope/S-00008001"},
        ]

    def test_multi_parent_dedupe_lexically_smallest_wins(self):
        rows = [
            {"id": f"{self.BASE}/scope/S-aaa", "label": "Shared",
             "kind": "component", "parent": f"{self.BASE}/scope/S-p2"},
            {"id": f"{self.BASE}/scope/S-aaa", "label": "Shared",
             "kind": "component", "parent": f"{self.BASE}/scope/S-p1"},
        ]
        doc = self._run_list(rows)
        assert len(doc["scopes"]) == 1
        # Deterministic regardless of row arrival order (UNION order is
        # unspecified): lexically smallest parent wins.
        assert doc["scopes"][0]["parent"] == "scope/S-p1"

    def test_multi_label_dedupe_kind_rank_wins(self):
        # A scope carrying two type labels yields one row per kind; the
        # winner is the lowest-ranked kind in SCOPE_KIND_LABELS order
        # (workspace < ... < epic), not whichever row arrived first.
        rows = [
            {"id": f"{self.BASE}/scope/S-aaa", "label": "X",
             "kind": "epic", "parent": None},
            {"id": f"{self.BASE}/scope/S-aaa", "label": "X",
             "kind": "project", "parent": None},
        ]
        doc = self._run_list(rows)
        assert len(doc["scopes"]) == 1
        assert doc["scopes"][0]["kind"] == "project"

    def test_query_covers_all_scope_kinds(self):
        # Pin the scope query to the canonical vocab table so a new kind
        # cannot silently vanish from the picker: single MATCH, every kind
        # in the WHERE disjunction and the CASE, CASE in table order.
        from neptune_memory.vocab import SCOPE_KIND_LABELS, SKOS_NARROWER
        mod = _load_cli()
        captured = {}

        def fake_query(q, *args, **kwargs):
            captured["q"] = q
            return []

        with patch.dict(os.environ, {"NEPTUNE_GRAPH_ID": "g-test"}):
            with patch("neptune_memory.graph._query", side_effect=fake_query):
                with patch("sys.stdout", io.StringIO()):
                    mod.list_scopes()
        q = captured["q"]
        # Single MATCH — not the old UNION-of-N shape.
        assert " UNION " not in q
        assert q.count("MATCH (s)") == 1
        # Every kind is present in both the WHERE disjunction and the CASE.
        for kind, iri in SCOPE_KIND_LABELS.items():
            assert f"s:`{iri}`" in q
            assert f"THEN '{kind}'" in q
        # CASE order must match SCOPE_KIND_LABELS order — the dedupe
        # tie-break relies on it.
        positions = [q.index(f"THEN '{k}'") for k in SCOPE_KIND_LABELS]
        assert positions == sorted(positions)
        # Parent traversal and the full alias contract survive.
        assert f"OPTIONAL MATCH (p)-[:`{SKOS_NARROWER}`]->(s)" in q
        for alias in ("AS id", "AS label", "AS kind", "AS parent"):
            assert alias in q

    def test_sorted_by_label_case_insensitive(self):
        rows = [
            {"id": f"{self.BASE}/scope/S-b", "label": "beta",
             "kind": "project", "parent": None},
            {"id": f"{self.BASE}/scope/S-a", "label": "Alpha",
             "kind": "project", "parent": None},
        ]
        doc = self._run_list(rows)
        assert [s["label"] for s in doc["scopes"]] == ["Alpha", "beta"]

    def test_missing_label_falls_back_to_id(self):
        rows = [{"id": f"{self.BASE}/scope/S-x", "label": None,
                 "kind": "focus", "parent": None}]
        doc = self._run_list(rows)
        assert doc["scopes"][0]["label"] == "scope/S-x"

    def test_query_failure_exit_1(self):
        mod = _load_cli()
        with patch.dict(os.environ, {"NEPTUNE_GRAPH_ID": "g-test"}):
            with patch("neptune_memory.graph._query",
                       side_effect=RuntimeError("boom")):
                with pytest.raises(SystemExit) as exc:
                    mod.list_scopes()
        assert exc.value.code == 1


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))


class TestFocusSection:
    """FocusGet is an MCP tool: declared `-> str`, every return path
    serialises. The block used to call .get("members") straight on that
    string, which raised an AttributeError the except swallowed as "focus
    lookup failed" — so include_focus could never render. The member key is
    also "items", not "members"."""

    def _run(self, focus_return, constraint_rows=None):
        mod = _load_cli()
        out, err = io.StringIO(), io.StringIO()
        payload = {"contract_version": 1, "scope_id": "scope/S-abc",
                   "include_focus": True}
        env = {"NEPTUNE_GRAPH_ID": "g-test", "USER": "someone"}
        with patch.dict(os.environ, env):
            with patch("sys.stdin", io.StringIO(json.dumps(payload))):
                with patch("neptune_memory.graph._query",
                           return_value=constraint_rows or []):
                    with patch("neptune_memory.graph._resolve_id",
                               side_effect=lambda s: s):
                        with patch("neptune_memory.server.FocusGet",
                                   return_value=focus_return):
                            with patch("sys.stdout", out), patch("sys.stderr", err):
                                mod.main()
        return out.getvalue(), err.getvalue()

    def test_renders_items_from_a_json_string(self):
        payload = json.dumps({
            "id": "focus/F-1", "owner": "person/P-1", "scope": "scope/S-abc",
            "items": [{"id": "task/T-1", "label": "Ship the CLI"},
                      {"id": "task/T-2", "name": "Fix the parser"}],
            "count": 2,
        })
        stdout, stderr = self._run(payload)
        assert "Focus items for scope scope/S-abc" in stdout
        assert "- task/T-1: Ship the CLI" in stdout
        assert "- task/T-2: Fix the parser" in stdout
        assert "focus lookup failed" not in stderr

    def test_no_focus_error_payload_is_quiet_and_renders_nothing(self):
        # FocusGet's "no focus for user X in scope Y" is the normal empty
        # answer, not a failure — it must not log or render a header.
        payload = json.dumps({"error": "No focus for user 'someone' in scope 'scope/S-abc'."})
        stdout, stderr = self._run(payload)
        assert "Focus items" not in stdout
        assert "focus lookup failed" not in stderr

    def test_empty_items_renders_no_header(self):
        payload = json.dumps({"id": "focus/F-1", "items": [], "count": 0})
        stdout, _ = self._run(payload)
        assert "Focus items" not in stdout

    def test_members_key_alone_is_not_read(self):
        # Guards against reverting to the wrong key: a payload carrying only
        # "members" must render nothing, because FocusGet emits "items".
        payload = json.dumps({"id": "focus/F-1",
                              "members": [{"id": "task/T-9", "label": "nope"}]})
        stdout, _ = self._run(payload)
        assert "task/T-9" not in stdout

    def test_long_label_is_truncated(self):
        payload = json.dumps({"items": [{"id": "task/T-1", "label": "x" * 200}]})
        stdout, _ = self._run(payload)
        assert "..." in stdout
        assert "x" * 200 not in stdout

    def test_non_dict_entries_are_skipped(self):
        payload = json.dumps({"items": ["junk", {"id": "task/T-1", "label": "ok"}]})
        stdout, _ = self._run(payload)
        assert "- task/T-1: ok" in stdout

    def test_dict_return_still_works(self):
        # Defensive: if FocusGet ever stops serialising, the dict path holds.
        stdout, _ = self._run({"items": [{"id": "task/T-3", "title": "direct"}]})
        assert "- task/T-3: direct" in stdout



class TestVenvReExecGuard:
    """Regression for the launcher re-exec guard (the boto3-missing / 0-scopes
    bug), against the REAL launcher.

    A venv's ``python3`` is a symlink to its base interpreter, so
    ``realpath(sys.executable) == realpath(.venv/bin/python3)`` whenever the
    caller runs the same base python (e.g. Homebrew python first on PATH). The
    old guard compared those realpaths, concluded "already in the venv", and
    SKIPPED the re-exec — running the body under the base interpreter with no
    venv site-packages. The guard must instead compare ``sys.prefix``.

    Harness: a fake install root whose ``.venv/bin/python3`` is a symlink to
    THIS interpreter's real binary (the exact realpath-collision), optionally
    made a real venv with a one-line ``pyvenv.cfg`` (that file alone is what
    makes Python report the venv as ``sys.prefix``). Every interpreter start is
    recorded by a ``sitecustomize`` on PYTHONPATH — so the test observes the
    actual ``os.execv``, not a re-typed copy of the guard expression. The body
    is expected to fail afterwards (no package under the fake root); only the
    start log matters.
    """

    # The internal edition's third launcher (neptune-memory-bootstrap) has the
    # same cases in edition/test/test_bootstrap_launcher.py (E6).
    LAUNCHERS = ("neptune-memory-context", "neptune-memory-capture",
                 "neptune-memory-backfill", "neptune-memory-fetch",
                 "neptune-memory-embeddings")

    def _root(self, tmp_path, *, real_venv):
        base = os.path.realpath(sys.executable)
        root = tmp_path / "root"
        (root / ".venv" / "bin").mkdir(parents=True)
        os.symlink(base, root / ".venv" / "bin" / "python3")
        if real_venv:
            (root / ".venv" / "pyvenv.cfg").write_text(f"home = {os.path.dirname(base)}\n")
        site = tmp_path / "site"
        site.mkdir()
        log = tmp_path / "starts.log"
        (site / "sitecustomize.py").write_text(
            "import os, sys\n"
            f"with open({str(log)!r}, 'a') as fh:\n"
            "    fh.write(f\"{sys.executable}\\t{sys.prefix}\\t{os.environ.get('_NEPTUNE_MEMORY_REEXEC', '')}\\n\")\n")
        return root, site, log, base

    def _starts(self, log):
        if not log.exists():
            return []
        return [line.split("\t") for line in log.read_text().splitlines()]

    def _launch(self, interpreter, launcher, root, site):
        env = {**os.environ, "NEPTUNE_MEMORY_HOME": str(root), "PYTHONPATH": str(site)}
        env.pop("_NEPTUNE_MEMORY_REEXEC", None)
        subprocess.run([interpreter, str(ROOT / "bin" / launcher)], input="{}", env=env,
                       capture_output=True, text=True, timeout=60)

    @pytest.mark.parametrize("launcher", LAUNCHERS)
    def test_reexecs_when_base_python_realpath_matches_venv(self, tmp_path, launcher):
        """The exact failing condition: the caller is the base interpreter whose
        realpath EQUALS the venv python's. The old guard did nothing here; the
        launcher must exec once and land with sys.prefix == the venv."""
        root, site, log, base = self._root(tmp_path, real_venv=True)
        self._launch(base, launcher, root, site)
        starts = self._starts(log)
        assert len(starts) == 2, f"expected base start + one re-exec, got {starts}"
        assert starts[0][2] == "" and os.path.realpath(starts[0][1]) != os.path.realpath(root / ".venv")
        assert os.path.realpath(starts[1][0]) == base
        assert starts[1][0] == str(root / ".venv" / "bin" / "python3"), "exec'd the venv python"
        assert os.path.realpath(starts[1][1]) == os.path.realpath(root / ".venv"), "now in the venv"
        assert starts[1][2] == "1", "loop-breaker sentinel set for the exec'd interpreter"

    def test_does_not_reexec_when_already_in_the_venv(self, tmp_path):
        """Invoked via the venv's own python (sys.prefix IS the venv): one
        start, no exec — otherwise every launcher would exec forever."""
        root, site, log, _ = self._root(tmp_path, real_venv=True)
        self._launch(str(root / ".venv" / "bin" / "python3"), "neptune-memory-context", root, site)
        starts = self._starts(log)
        assert len(starts) == 1, starts
        assert starts[0][2] == ""

    def test_damaged_venv_execs_at_most_once(self, tmp_path):
        """No pyvenv.cfg → .venv/bin/python3 reports the BASE prefix, so the
        comparison would fire again after the exec. The _NEPTUNE_MEMORY_REEXEC
        sentinel bounds it to one exec; the body then runs in place."""
        root, site, log, base = self._root(tmp_path, real_venv=False)
        self._launch(base, "neptune-memory-context", root, site)
        starts = self._starts(log)
        assert len(starts) == 2, f"must exec exactly once, not loop: {starts}"
        assert starts[1][2] == "1"
        assert os.path.realpath(starts[1][1]) != os.path.realpath(root / ".venv"), "still not in the venv — and stopped"

    def test_no_reexec_when_venv_absent(self, tmp_path):
        """No venv on disk → run in place (best effort)."""
        root, site, log, base = self._root(tmp_path, real_venv=False)
        os.unlink(root / ".venv" / "bin" / "python3")
        self._launch(base, "neptune-memory-context", root, site)
        assert len(self._starts(log)) == 1

    def test_launcher_source_uses_sys_prefix_not_executable_realpath(self):
        """Guard against regressing to the realpath(sys.executable) comparison.
        Every python launcher must compare sys.prefix and carry the loop
        breaker."""
        for name in self.LAUNCHERS:
            src = (ROOT / "bin" / name).read_text(encoding="utf-8")
            assert "os.path.realpath(sys.prefix)" in src, f"{name} lost the sys.prefix guard"
            assert "realpath(sys.executable) != os.path.realpath(_VENV_PY)" not in src, \
                f"{name} regressed to the broken realpath(sys.executable) guard"
            assert 'os.environ.get("_NEPTUNE_MEMORY_REEXEC")' in src, f"{name} lost the re-exec loop breaker"
