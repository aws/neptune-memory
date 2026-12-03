# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for tests/hosted_lanes.py, the hosted lane drivers (T56, T165).

Each ci.yml / changelog.yml job runs one test function of
``tests/hosted_lanes.py`` by node id; the logic those functions use (the
diff range of each event, the per-file executed counts, the via-harness
attribution, the install-smoke verdict) is tested here with synthetic
inputs. ``test/ci/test_workflow_policy.py`` checks that the jobs name those
functions.
"""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import count_gate, registry_lib  # noqa: E402
from tests import hosted_lanes as hl  # noqa: E402
from tests.fleet_env import child_pythonpath  # noqa: E402

SHA_A = "a" * 40
SHA_B = "b" * 40


# --- the diff range of each event ---------------------------------------------


@pytest.mark.parametrize("name, event, want", [
    ("pull_request", {"pull_request": {"base": {"sha": SHA_A}}}, SHA_A),
    ("merge_group", {"merge_group": {"base_sha": SHA_B}}, SHA_B),
    ("push", {"before": SHA_A}, SHA_A),
    ("workflow_dispatch", {}, "HEAD^"),
])
def test_diff_base_per_event(name, event, want):
    assert hl.diff_base(name, event) == want


@pytest.mark.parametrize("name, event", [
    ("pull_request", {}),
    ("pull_request", {"pull_request": {"base": {"sha": "main"}}}),
    ("merge_group", {"merge_group": {}}),
    ("push", {"before": "0" * 40}),
    ("push", {}),
    ("schedule", {}),
    ("pull_request_target", {"pull_request": {"base": {"sha": SHA_A}}}),
    ("", {}),
])
def test_diff_base_fails_closed(name, event):
    with pytest.raises(hl.LaneError):
        hl.diff_base(name, event)


def test_event_is_read_from_github_event_path(tmp_path, monkeypatch):
    path = tmp_path / "event.json"
    path.write_text(json.dumps({"before": SHA_A}))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(path))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    assert hl.event() == ("push", {"before": SHA_A})
    monkeypatch.delenv("GITHUB_EVENT_PATH")
    with pytest.raises(hl.LaneError):
        hl.event()
    path.write_text("[1]")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(path))
    with pytest.raises(hl.LaneError):
        hl.event()


# --- per-file executed counts --------------------------------------------------


@pytest.mark.parametrize("output, rc, want", [
    ("....\n4 passed in 0.1s\n", 0, 4),
    ("== 3 passed, 2 skipped, 1 warning in 2.0s ==\n", 0, 3),
    ("F..\n= 1 failed, 2 passed in 1s =\n", 1, 3),
    ("= 2 passed, 1 error in 1s =\n", 1, 3),
    ("= 1 passed, 3 errors in 1s =\n", 1, 4),
    ("= 2 skipped, 1 xfailed, 1 xpassed in 1s =\n", 0, 0),
    # pytest 9's builtin subtests: passed subtests have their own summary
    # word and are not cases; a failed subtest is counted under "failed".
    ("........\n11 passed, 1 skipped, 13 subtests passed in 2.37s\n", 0, 11),
    ("= 9 passed, 3 subtests passed in 5.57s =\n", 0, 9),
    ("= 2 failed, 1 passed, 4 subtests passed in 1s =\n", 1, 3),
    ("= no tests ran in 0.01s =\n", 5, 0),
    # A collection error interrupts the run: the file failed to collect.
    ("= 1 error in 0.1s =\nInterrupted: 1 error during collection\n", 2, None),
    ("internal error\n", 3, None),
    ("", 0, None),
    # Only the last summary counts (a child pytest's output may hold another).
    ("= 9 passed in 1s =\nouter\n= 2 passed in 1s =\n", 0, 2),
])
def test_pytest_executed(output, rc, want):
    assert hl.pytest_executed(output, rc) == want


_TMUX_OUT = """\
Running tmux shell tests via /x/bin/tmux/run-tests-safe.sh
=== Isolation verification ===
  ✓ shim intercepts bare tmux (sees mock 'work')
=== Running heat test ===
  ✓ one
  ✓ two
  ✗ three
=== Running staging dispatch test ===
  ✓ s1
=== Running agent-iri test ===
"""


def test_tmux_sections_attribute_checks_to_scripts():
    got = hl.tmux_sections(_TMUX_OUT)
    assert got == {"bin/tmux/test-heat.sh": 3, "bin/tmux/test-staging-dispatch.sh": 1,
                   "bin/tmux/test-agent-iri.sh": 0}


def test_tmux_sections_sum_a_script_run_twice():
    out = "=== Running heat test ===\n  ✓ a\n=== Running heat test ===\n  ✓ b\n  ✓ c\n"
    assert hl.tmux_sections(out) == {"bin/tmux/test-heat.sh": 3}


def test_tmux_sections_count_a_coloured_mark():
    # test-bell.sh, test-bell-color.sh and test-human-active.sh colour the mark.
    out = "=== Running bell test ===\n  \x1b[32m✓\x1b[0m a\n  \x1b[31m✗\x1b[0m b\n"
    assert hl.tmux_sections(out) == {"bin/tmux/test-bell.sh": 2}


def test_tmux_sections_refuse_a_header_with_path_characters():
    with pytest.raises(hl.LaneError):
        hl.tmux_sections("=== Running ../evil test ===\n  ✓ a\n")


def _registry(entries):
    """A registry the count gate validates: each entry's path, floor and via
    on an otherwise plain hosted (H) file."""
    flags = {"lane": "H", "harness": "none", "kiro_auth": False, "supervisor": False,
             "needs_claude": False, "needs_kirocrew": False, "needs_neptune": False,
             "baseline": "new"}
    files = [{**flags, "path": e["path"], "min_executed": e["min_executed"],
              **({"via": e["via"]} if "via" in e else {})} for e in entries]
    return {"schema_version": registry_lib.SCHEMA_VERSION, "baseline_run": "run-1",
            "file": files}


class _Runner:
    """Records child runs and answers from a table: path -> (output, rc)."""

    def __init__(self, table):
        self.table, self.calls = table, []

    def __call__(self, kind, path, args=()):
        self.calls.append((kind, path, tuple(args)))
        return self.table[path]


def test_entry_counts_run_each_pytest_file_and_each_via_harness_once():
    entries = [
        {"path": "test/test_a.py", "min_executed": 2},
        {"path": "integrations/kirocrew/test/test_b.py", "min_executed": 1,
         "via": "test/test_kirocrew_suite.py"},
        {"path": "bin/tmux/test-heat.sh", "min_executed": 3, "via": "test/test_tmux_shell.py"},
        {"path": "bin/tmux/test-park.sh", "min_executed": 1, "via": "test/test_tmux_shell.py"},
    ]
    run = _Runner({
        "test/test_a.py": ("= 2 passed in 1s =\n", 0),
        "integrations/kirocrew/test/test_b.py": ("= 1 passed in 1s =\n", 0),
        "test/test_tmux_shell.py": (
            "=== Running heat test ===\n  ✓ a\n  ✓ b\n  ✓ c\n=== Running park test ===\n  ✓ p\n", 0),
    })
    counts, failures = hl.entry_counts(entries, run)
    assert counts == {"test/test_a.py": 2, "integrations/kirocrew/test/test_b.py": 1,
                      "bin/tmux/test-heat.sh": 3, "bin/tmux/test-park.sh": 1}
    assert failures == []
    # A pytest file runs itself even when the registry names a via harness;
    # the tmux harness runs once for both scripts, given only those suites.
    assert run.calls == [("pytest", "test/test_a.py", ()),
                         ("pytest", "integrations/kirocrew/test/test_b.py", ()),
                         ("script", "test/test_tmux_shell.py", ("heat", "park"))]


def test_entry_counts_report_failures_and_missing_attribution():
    entries = [
        {"path": "test/test_a.py", "min_executed": 2},
        {"path": "bin/tmux/test-heat.sh", "min_executed": 3, "via": "test/test_tmux_shell.py"},
        {"path": "bin/x.sh", "min_executed": 1, "via": "test/test_other.py"},
    ]
    run = _Runner({
        "test/test_a.py": ("= 1 failed, 1 passed in 1s =\n", 1),
        "test/test_tmux_shell.py": ("SKIP: tmux not installed\n", 0),
    })
    counts, failures = hl.entry_counts(entries, run)
    # Nothing attributed to the scripts: no count, which the gate reads as a loss.
    assert counts == {"test/test_a.py": 2}
    assert any("test/test_a.py: exit 1" in f for f in failures), failures
    assert any("test/test_tmux_shell.py" in f and "SKIP" in f for f in failures), failures
    assert any("bin/x.sh" in f and "no per-file attribution" in f for f in failures), failures
    assert not any(c[1] == "test/test_other.py" for c in run.calls)


def test_entry_counts_report_each_child_once_without_changing_the_counts():
    entries = [
        {"path": "test/test_a.py", "min_executed": 2},
        {"path": "test/test_c.py", "min_executed": 1},
        {"path": "bin/tmux/test-heat.sh", "min_executed": 2, "via": "test/test_tmux_shell.py"},
        {"path": "bin/tmux/test-park.sh", "min_executed": 1, "via": "test/test_tmux_shell.py"},
    ]
    table = {
        "test/test_a.py": ("= 1 failed, 1 passed in 1s =\n", 1),
        "test/test_c.py": ("ImportError\n", 2),
        "test/test_tmux_shell.py": (
            "=== Running heat test ===\n  ✓ a\n  ✓ b\n=== Running park test ===\n  ✓ p\n", 0),
    }
    reports = []
    counts, failures = hl.entry_counts(entries, _Runner(table),
                                       report=lambda *a: reports.append(a))
    assert (counts, failures) == hl.entry_counts(entries, _Runner(table))
    # One report per child, in run order: a file with no count reports None,
    # a via harness reports once with the checks it attributed.
    assert [r[:3] for r in reports] == [("test/test_a.py", 1, 2), ("test/test_c.py", 2, None),
                                        ("test/test_tmux_shell.py", 0, 3)]
    assert all(isinstance(r[3], float) and r[3] >= 0 for r in reports)
    assert hl.child_line("test/test_c.py", 2, None, 0.31) == (
        "unit-h: test/test_c.py: exit 2, executed no count, 0.3s")

    # The problems are the count gate's own, so a change in its wording that
    # breaks the table's path parsing fails here.
    registry = _registry(entries + [{"path": "test/test_tmux_shell.py", "min_executed": 3}])
    result = count_gate.gate(registry, counts, files={e["path"] for e in entries}, hosted=True)
    assert not result.ok and any(p.startswith("test/test_c.py: ") for p in result.problems)
    rows = hl.gate_table(entries, counts, failures, result.problems, registry)
    # test_a failed its child, test_c has no count, the tmux suites share a
    # harness that passed.
    assert rows == [("test/test_a.py", "2", "2", "FAIL"), ("test/test_c.py", "-", "1", "FAIL"),
                    ("bin/tmux/test-heat.sh", "2", "2", "OK"),
                    ("bin/tmux/test-park.sh", "1", "1", "OK")]
    text = hl.table_text(rows).splitlines()
    assert text[0].split(" | ")[0].strip() == "path" and len(text) == 5
    assert not any(line.startswith("::") for line in text)
    md = hl.table_markdown("test", [("a|b`c", "1", "1", "OK")])
    assert md.splitlines()[0] == "### unit-h test"
    assert md.splitlines()[-1] == "| a\\|b\\`c | 1 | 1 | OK |"


def test_entry_counts_report_a_harness_whose_output_does_not_parse():
    """C1: the harness line is printed before a malformed header raises, with
    no count, so the log names the child that broke the job."""
    entries = [{"path": "bin/tmux/test-heat.sh", "min_executed": 1,
                "via": "test/test_tmux_shell.py"}]
    table = {"test/test_tmux_shell.py": ("=== Running Bad!Name test ===\n  ✓ a\n", 0)}
    reports = []
    with pytest.raises(hl.LaneError, match="not a script name"):
        hl.entry_counts(entries, _Runner(table), report=lambda *a: reports.append(a))
    assert [r[:3] for r in reports] == [("test/test_tmux_shell.py", 0, None)]


def test_entry_counts_report_no_count_for_a_harness_that_printed_no_section():
    """C2: a harness that crashes before its first suite reports no count
    (None), not 0, and still fails the group."""
    entries = [{"path": "bin/tmux/test-heat.sh", "min_executed": 1,
                "via": "test/test_tmux_shell.py"}]
    reports = []
    counts, failures = hl.entry_counts(
        entries, _Runner({"test/test_tmux_shell.py": ("Segmentation fault\n", 139)}),
        report=lambda *a: reports.append(a))
    assert [r[:3] for r in reports] == [("test/test_tmux_shell.py", 139, None)]
    assert counts == {} and failures and failures[0].startswith("test/test_tmux_shell.py: exit 139")
    assert hl.child_line(*reports[0]).endswith("exit 139, executed no count, " +
                                               f"{reports[0][3]:.1f}s")


def test_gate_table_marks_a_via_failure_only_on_the_files_that_ran_through_it():
    """C3: a .py file with a via runs on its own under pytest, so its harness
    failing does not mark it; a suite that ran through the harness is FAIL."""
    entries = [{"path": "integrations/kirocrew/test/test_b.py", "min_executed": 1,
                "via": "test/test_kirocrew_suite.py"},
               {"path": "bin/tmux/test-heat.sh", "min_executed": 1,
                "via": "test/test_kirocrew_suite.py"}]
    counts = {"integrations/kirocrew/test/test_b.py": 1, "bin/tmux/test-heat.sh": 1}
    failures = ["test/test_kirocrew_suite.py: exit 1, SKIP:/FAIL: lines count as a failure\n"]
    registry = _registry(entries + [{"path": "test/test_kirocrew_suite.py", "min_executed": 1}])
    assert hl.gate_table(entries, counts, failures, [], registry) == [
        ("integrations/kirocrew/test/test_b.py", "1", "1", "OK"),
        ("bin/tmux/test-heat.sh", "1", "1", "FAIL")]


def test_gate_table_skips_registry_entries_too_incomplete_for_a_floor():
    """S1: the gate returns early on a schema problem, so the table must not
    index fields a malformed entry lacks."""
    entries = [{"path": "test/test_a.py"}, {"path": "test/test_b.py"}]
    registry = {"file": [{"path": "test/test_a.py", "lane": "H"},
                         {"path": "test/test_b.py", "lane": "H", "min_executed": 3}, "junk"]}
    assert hl.gate_table(entries, {"test/test_b.py": 3}, [], [], registry) == [
        ("test/test_a.py", "-", "-", "OK"), ("test/test_b.py", "3", "3", "OK")]


def test_unit_h_paths_must_match_the_registry_schema():
    """S2: unit_h_matrix reads the registry without its schema, so the lane
    checks each path (and via) before any child runs or any line prints."""
    for entries in hl.unit_h_matrix()["groups"].values():
        hl.check_entry_paths(entries)
    for bad in ("::error::pwned.py", "test/test_a.py\n::add-mask::x", "test/test_a.py\n",
                "test/test_\u00e4.py", "test/../test_a.py ", "", None, 7):
        with pytest.raises(hl.LaneError, match="path pattern"):
            hl.check_entry_paths([{"path": bad}])
    with pytest.raises(hl.LaneError, match="via"):
        hl.check_entry_paths([{"path": "bin/tmux/test-heat.sh", "via": "x\n::error::y"}])
    with pytest.raises(hl.LaneError, match="not a table"):
        hl.check_entry_paths(["test/test_a.py"])


def test_report_output_cannot_carry_a_workflow_command_or_a_new_line():
    """S2/S3: whatever reaches a value, the log lines and the step summary
    rows stay one line each and none starts with ``::``."""
    line = hl.child_line("x\r\n::add-mask::secret", 0, 1, 0.0)
    assert "\n" not in line and "\r" not in line and line.startswith("unit-h: ")
    assert hl.log_safe(" \t::error::x") == "\\ \t::error::x"
    rows = [("::error::pwned.py", "-", "-", "FAIL"), ("a\n::warning::b", "1", "1", "OK")]
    text = hl.table_text(rows).splitlines()
    assert len(text) == 3 and not any(t.lstrip().startswith("::") for t in text)
    md = hl.table_markdown("g\n# h", [("a\n# injected | x", "1", "1\r", "OK")]).splitlines()
    assert md[0] == "### unit-h g\\n# h" and len(md) == 5
    assert md[-1] == "| a\\n# injected \\| x | 1 | 1\\r | OK |"


def _lane_outcome(monkeypatch, entries, counts, failures, registry, summary=None):
    """``("pass", None)`` or ``("fail", message)`` of test_unit_h_group on a
    synthetic group, with no child run."""
    monkeypatch.setenv("NM_UNIT_H_GROUP", "test")
    if summary is None:
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    else:
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(hl, "unit_h_matrix", lambda: {"matrix": {"group": ["test"]},
                                                      "groups": {"test": entries}})
    monkeypatch.setattr(hl, "entry_counts", lambda e, report=None: (dict(counts), list(failures)))
    monkeypatch.setattr(registry_lib, "load", lambda: registry)
    try:
        hl.test_unit_h_group()
    except AssertionError as exc:
        return "fail", str(exc)
    return "pass", None


def _boom(*a, **k):
    raise RuntimeError("table broke")


@pytest.mark.parametrize("case", ["pass", "child-failed", "below-floor", "bad-registry"])
def test_unit_h_group_verdict_does_not_depend_on_the_report(monkeypatch, capsys, tmp_path,
                                                            case):
    """S1: the gate decides the job; a report that raises (table, text or
    summary) prints one line and leaves the verdict and its message as they
    are without it."""
    entries = [{"path": "test/test_a.py"}, {"path": "test/test_b.py"}]
    floors = [{"path": "test/test_a.py", "min_executed": 2},
              {"path": "test/test_b.py", "min_executed": 1}]
    counts, failures, registry = {"test/test_a.py": 2, "test/test_b.py": 1}, [], _registry(floors)
    if case == "child-failed":
        failures = ["test/test_b.py: exit 1\nE boom"]
    elif case == "below-floor":
        counts["test/test_a.py"] = 1
    elif case == "bad-registry":
        del registry["file"][0]["min_executed"]
    args = (monkeypatch, entries, counts, failures, registry)
    summary = tmp_path / "summary.md"
    want = _lane_outcome(*args, summary=summary)
    assert "| test/test_a.py |" in summary.read_text(encoding="utf-8")
    assert want[0] == ("pass" if case == "pass" else "fail")
    if case == "bad-registry":
        assert "min_executed" in want[1]
    for name in ("gate_table", "table_text", "table_markdown"):
        with monkeypatch.context() as m:
            m.setattr(hl, name, _boom)
            capsys.readouterr()
            assert _lane_outcome(*args, summary=tmp_path / f"{name}.md") == want, name
            out = capsys.readouterr().out
            assert out.count("unit-h: cannot print the floor table: RuntimeError: table broke") == 1


def test_print_child_never_raises(capsys):
    """S1: a child line that cannot be formatted prints one line instead of
    failing the run of the remaining children."""
    hl.print_child("test/test_a.py", 0, 1, "not-seconds")
    assert capsys.readouterr().out == "unit-h: cannot print a child line: ValueError\n"


def test_via_args_name_the_group_tmux_suites_only():
    assert hl.via_args("tmux", ["bin/tmux/test-heat.sh", "bin/tmux/test-bell-age.sh"]) == [
        "heat", "bell-age"]
    # An unparsed harness gets no argv; a path that is not a suite fails closed.
    assert hl.via_args(None, ["bin/x.sh"]) == []
    for bad in ("bin/tmux/run-tests-safe.sh", "bin/tmux/test-../x.sh", "bin/tmux/test-a.sh;x"):
        with pytest.raises(hl.LaneError):
            hl.via_args("tmux", [bad])


def test_hosted_tmux_group_runs_no_graph_suite():
    """The hosted bin/tmux group lists no suite that needs the graph: those
    suites are lane T (the hosted runner has no engine; test-lane-map.md)."""
    from tests import registry_lib

    matrix = hl.unit_h_matrix()
    hosted = {e["path"] for e in matrix["groups"].get("bin/tmux", [])}
    by_path = {e["path"]: e for e in registry_lib.entries(registry_lib.load())}
    graph_suites = {f"bin/tmux/test-{n}.sh" for n in (
        "agent-iri", "agent-scope", "lifecycle", "park", "template", "window")}
    assert hosted and not hosted & graph_suites, sorted(hosted & graph_suites)
    assert {by_path[p]["lane"] for p in graph_suites} == {"T"}


def test_unit_h_matrix_is_generated_from_the_registry():
    from tests import registry_gen, registry_lib

    assert hl.unit_h_matrix() == registry_gen.unit_h_matrix(registry_lib.load(floors=False))


def test_group_entries_reads_the_generated_matrix():
    matrix = {"matrix": {"group": ["test/ci"]}, "groups": {"test/ci": [{"path": "p"}]}}
    assert hl.group_entries("test/ci", matrix) == [{"path": "p"}]
    for bad in ("", "test", "../x"):
        with pytest.raises(hl.LaneError):
            hl.group_entries(bad, matrix)


def test_child_runs_pytest_under_dash_p_from_the_root(tmp_path):
    (tmp_path / "test_x.py").write_text("def test_one():\n    pass\n")
    out, rc = hl.child_run("pytest", "test_x.py", root=tmp_path, timeout=120)
    assert rc == 0 and hl.pytest_executed(out, rc) == 1, out


# --- install smoke -------------------------------------------------------------


def test_smoke_problems(tmp_path):
    root = tmp_path / "checkout"
    (root / "neptune_memory").mkdir(parents=True)
    guide = "# NeptuneMemory\n\nThe guide.\n"
    (root / "neptune_memory" / "MCP_API_GUIDE.md").write_text(guide, encoding="utf-8")
    ok = {"module": "/venv/site-packages/neptune_memory/__init__.py", "tools": 40,
          "instructions": len(guide), "graph_id": "local",
          "instructions_sha256": hashlib.sha256(guide.encode()).hexdigest()}
    assert hl.smoke_problems(ok, root) == []
    # Instructions that are not the packaged guide (another text, a stale or
    # truncated copy) are refused, not just empty ones.
    other = hashlib.sha256(b"something else").hexdigest()
    assert any("MCP_API_GUIDE.md" in p
               for p in hl.smoke_problems(dict(ok, instructions_sha256=other), root))
    assert hl.smoke_problems({k: v for k, v in ok.items() if k != "instructions_sha256"},
                             root)
    assert hl.smoke_problems(dict(ok, module=str(root / "neptune_memory" / "__init__.py")), root)
    assert hl.smoke_problems(dict(ok, tools=0), root)
    assert hl.smoke_problems(dict(ok, instructions=0), root)
    assert hl.smoke_problems({k: v for k, v in ok.items() if k != "instructions"}, root)
    assert hl.smoke_problems(dict(ok, graph_id="g-x"), root)
    assert hl.smoke_problems({}, root)


def test_smoke_env_has_no_aws_identity(tmp_path):
    env = hl.smoke_env(tmp_path, {"AWS_PROFILE": "p", "AWS_ACCESS_KEY_ID": "k", "PATH": "/bin",
                                  "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://x"})
    assert env["NEPTUNE_GRAPH_ID"] == "local"
    assert env["HOME"] == str(tmp_path)
    assert not [k for k in env if k.startswith("AWS_") or k.startswith("NEPTUNE_ANALYTICS")]


def test_smoke_script_runs_and_reports_json(tmp_path):
    """The child script reports what the verdict reads (here against the
    checkout, so smoke_problems would refuse its module path)."""
    env = hl.smoke_env(tmp_path, os.environ)
    # The checkout first, then the inherited dependency path: where the
    # interpreter finds mcp only there, the child needs it (tests/fleet_env.py).
    env["PYTHONPATH"] = child_pythonpath(str(ROOT))
    proc = subprocess.run([sys.executable, "-c", hl.SMOKE_SCRIPT], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stderr[-2000:]
    report = json.loads(proc.stdout.strip().splitlines()[-1])
    assert report["graph_id"] == "local" and report["tools"] > 0
    assert report["instructions"] > 0
    guide = (ROOT / "neptune_memory" / "MCP_API_GUIDE.md").read_text(encoding="utf-8")
    assert report["instructions_sha256"] == hashlib.sha256(guide.encode()).hexdigest()
    assert hl.smoke_problems(report, ROOT), "the checkout copy must be refused"


# --- the lane functions are what the jobs name ----------------------------------


def test_lane_functions_exist():
    for name in ("test_lint", "test_reserved_paths", "test_generated_up_to_date",
                 "test_unit_h_group", "test_install_smoke", "test_kirocrew_install_path",
                 "test_changelog_field"):
        assert callable(getattr(hl, name)), name


def test_lint_checks_undefined_names_on_the_whole_tree():
    """T174/T185: the F82 run covers the whole tree, not only the CI code, so
    an undefined name anywhere in the product fails the lint job."""
    syntax, undefined = hl.ruff_runs("ruff")
    assert "F82" in undefined[undefined.index("--select") + 1].split(",")
    assert undefined[-1] == "." and hl.RUFF_CI_PATHS == (".",), undefined
    assert undefined[:3] == ["ruff", "check", "--isolated"]
    assert syntax[-1] == "."
    # Running these argv lists needs the pinned ruff binary, which only the
    # lint job installs (by checksum). A case here would skip in the unit-h
    # jobs and break their count floor, so test_lint is the live check.


def test_lanes_fail_closed_without_their_inputs(monkeypatch):
    for var in ("GITHUB_EVENT_PATH", "GITHUB_EVENT_NAME", "NM_UNIT_H_GROUP"):
        monkeypatch.delenv(var, raising=False)
    for lane in (hl.test_reserved_paths, hl.test_unit_h_group, hl.test_changelog_field):
        with pytest.raises(hl.LaneError):
            lane()


# --- script-mode files (run as the trusted lane runs them) ---------------------


@pytest.mark.parametrize("output, want", [
    ("=== x ===\n  33 passed, 0 failed\n", 33),
    ("Results: 1 passed, 0 failed\n", 1),
    ("nested: 9 passed, 9 failed\n  2 passed, 1 failed\n", 3),     # the last line wins
    ("....s\n----\nRan 55 tests in 1.9s\n\nOK (skipped=2)\n", 53),
    ("Ran 4 tests in 0.1s\n\nFAILED (failures=1)\n", 4),
    ("\nAll 4 episode-index symlink tests passed.\n", 4),
    ("== 60 passed, 12 skipped in 3.10s ==\n", 60),
    ("SKIP: tmux not available\n", None),
    ("PASS: 70 tools in server.py\n", None),
])
def test_script_executed(output, want):
    assert hl.script_executed(output) == want


def test_entry_counts_run_script_mode_files_as_scripts(tmp_path):
    (tmp_path / "test").mkdir()
    (tmp_path / "test" / "test_s.py").write_text(
        "def test_a():\n    pass\n\nif __name__ == '__main__':\n    test_a()\n"
        "    print('1 passed, 0 failed')\n")
    (tmp_path / "test" / "test_p.py").write_text("import pytest\n\ndef test_a():\n    pass\n")
    entries = [{"path": "test/test_s.py", "min_executed": 1},
               {"path": "test/test_p.py", "min_executed": 1}]
    run = _Runner({"test/test_s.py": ("1 passed, 0 failed\n", 0),
                   "test/test_p.py": ("= 1 passed in 1s =\n", 0)})
    counts, failures = hl.entry_counts(entries, run, root=tmp_path)
    assert counts == {"test/test_s.py": 1, "test/test_p.py": 1} and failures == []
    assert run.calls == [("pyscript", "test/test_s.py", ()), ("pytest", "test/test_p.py", ())]


def test_child_runs_a_script_mode_file_with_the_tree_first_on_the_path(tmp_path):
    # The tree's test package, not the standard library's, is the one imported.
    (tmp_path / "test").mkdir()
    (tmp_path / "test" / "__init__.py").write_text("MARK = 'tree'\n")
    (tmp_path / "test" / "test_s.py").write_text(
        "import test\nprint(f'{test.MARK} 1 passed, 0 failed')\n")
    out, rc = hl.child_run("pyscript", "test/test_s.py", root=tmp_path, timeout=120)
    assert rc == 0 and "tree 1 passed, 0 failed" in out, out
    assert hl.script_executed(out) == 1
