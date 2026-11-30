# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""R12: the shared execution-proof checks fail a test file that ran nothing.

An exit code of 0 used to be enough for a file to PASS, so three kinds of
file passed with zero cases executed:

- a pytest file whose cases are all skipped at collection (0 collected);
- a file of pytest-style ``test_*`` functions with no ``import pytest`` and no
  ``__main__`` block, which a plain script run only defines;
- a script that prints ``SKIP:`` for a precondition the lane is supposed to
  provide (the lane declares those in NM_LANE_PROVIDES) and exits 0.

The checks live in tests/exec_proof.py, which every lane's runner imports
(the Fargate shard runner and test/test_all.py), so these tests drive
``exec_proof.run_file`` itself on the fixtures in fixtures/exec_proof/. The
module has no import-time side effects and nothing here opens an internal
path, so the file runs the same in the public export (T140). The Fargate
lane's own cases (its NM_LANE_PROVIDES values and run_test on its shard)
are in edition/test/test_execution_proof_fargate.py.
"""
import ast
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "exec_proof"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests import exec_proof  # noqa: E402
from tests.fleet_env import child_pythonpath  # noqa: E402


def _held(fn, *args, **kwargs):
    """fn(*args) with fd 1 and 2 held in a file, re-printed as "child| ..." lines.

    nm-shard-14 runs this file with pytest -s under the R12 check, which reads
    a SKIP: at the start of an output line. A fixture child's own "SKIP: tmux
    not available" must not read as this file skipping (T137); pytest -s does
    not capture it. The prefix keeps every child line, so a case can still
    assert on the text.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    saved = (os.dup(1), os.dup(2))
    with tempfile.TemporaryFile() as held:
        os.dup2(held.fileno(), 1)
        os.dup2(held.fileno(), 2)
        try:
            return fn(*args, **kwargs)
        finally:
            sys.stdout.flush()
            sys.stderr.flush()
            os.dup2(saved[0], 1)
            os.dup2(saved[1], 2)
            os.close(saved[0])
            os.close(saved[1])
            held.seek(0)
            for line in held.read().decode("utf-8", errors="replace").splitlines():
                print("child| " + line)


@pytest.fixture
def run_fixture(monkeypatch):
    """Run one file through exec_proof.run_file; return whether it PASSED.

    The verdict is printed (``R12: ...``) so a case can assert on the reason.
    """
    monkeypatch.delenv(exec_proof.LANE_PROVIDES_ENV, raising=False)

    def _run(name, test_dir=FIXTURES):
        res = _held(exec_proof.run_file, test_dir / name, cwd=str(ROOT),
                    pythonpath=child_pythonpath(str(ROOT)), timeout=300,
                    provides=os.environ.get(exec_proof.LANE_PROVIDES_ENV, ""))
        if res.why:
            print(f"R12: {name}: {res.why}")
        return res.passed
    return _run


# ── R2: the checks are reachable from the public tree ───────────────────────

# The shared module, the public lane that runs it (test_all.py) and both
# execution-proof test files.
_PUBLIC_PROOF_FILES = (ROOT / "tests" / "exec_proof.py",
                       ROOT / "test" / "test_all.py",
                       Path(__file__).resolve(),
                       Path(__file__).resolve().parent / "test_execution_proof_test_all.py")


def _internal_path_uses(path: Path) -> list:
    """Imports of ``ci`` and string constants naming a path under ``ci/``.

    This scanner is left out: it has to name what it forbids.
    """
    tree = ast.parse(path.read_text())
    skip = {id(n) for f in ast.walk(tree)
            if isinstance(f, ast.FunctionDef) and f.name == "_internal_path_uses"
            for n in ast.walk(f)}
    hits = []
    for n in ast.walk(tree):
        if id(n) in skip:
            continue
        if isinstance(n, ast.Import):
            hits += [a.name for a in n.names if a.name.split(".")[0] in ("ci", "fargate_ci")]
        elif isinstance(n, ast.ImportFrom) and (n.module or "").split(".")[0] in ("ci", "fargate_ci"):
            hits.append(f"from {n.module}")
        elif (isinstance(n, ast.Constant) and isinstance(n.value, str)
              and (n.value == "ci" or n.value.startswith("ci/"))):
            hits.append(repr(n.value))
    return hits


def test_r12_checks_import_from_no_internal_path():
    # ci/** is internal (edition/PATHS): a public check that opens it fails
    # in the export, and test_all.py's R12 checks used to read ci/fargate.
    for path in _PUBLIC_PROOF_FILES:
        assert path.is_file(), path
        assert _internal_path_uses(path) == [], path
    # The checks are importable from tests/ alone.
    for name in ("_execution_failure", "_script_unrun_tests", "_junit_counts",
                 "_skip_on_provided", "_stream_child", "run_file"):
        assert callable(getattr(exec_proof, name)), name
    for name in ("LANE_PROVIDES_ENV", "LANE_TOKENS", "SUMMARY_RE", "SKIP_LINE_RE"):
        assert hasattr(exec_proof, name), name


def test_internal_path_scan_catches_a_planted_reference(tmp_path):
    # Control for the check above: each forbidden shape is reported.
    planted = tmp_path / "planted.py"
    planted.write_text('import fargate_ci\nfrom ci import repo_identity\n'
                       'P = ROOT / "ci" / "fargate"\nQ = "ci/fargate/run-shard.py"\n'
                       'R = "test/ci/test_x.py"\n')
    assert sorted(_internal_path_uses(planted)) == sorted([
        "fargate_ci", "from ci", "'ci'", "'ci/fargate/run-shard.py'"])


# ── the three holes (fail-first: each is PASSED by today's run_test) ────────

def test_zero_collected_file_fails(run_fixture, capfd):
    assert run_fixture("zero_collect_test.py") is False
    out = capfd.readouterr().out
    assert "0 executed" in out, out


def test_plain_script_mode_without_pytest_fails(run_fixture, capfd):
    assert run_fixture("script_mode_test.py") is False
    out = capfd.readouterr().out
    assert "0 executed" in out, out
    assert "test_one" in out and "test_two" in out, out


def test_skip_on_lane_precondition_fails(run_fixture, monkeypatch, capfd):
    monkeypatch.setenv("NM_LANE_PROVIDES", "kiro-cli,tmux")
    assert run_fixture("precondition_skip_test.py") is False
    out = capfd.readouterr().out
    assert "lane provides" in out and "tmux" in out, out


# ── controls: the checks do not fail files that really ran ──────────────────

def test_skip_on_precondition_the_lane_does_not_provide_still_passes(run_fixture):
    # Hosted lanes have no tmux: there the skip is legitimate.
    assert run_fixture("precondition_skip_test.py") is True


def test_skip_precondition_match_is_by_word(run_fixture, monkeypatch):
    # "tm" is not "tmux": a provided token must match a whole word.
    monkeypatch.setenv("NM_LANE_PROVIDES", "tm")
    assert run_fixture("precondition_skip_test.py") is True


def test_pytest_file_that_executes_cases_passes(run_fixture, tmp_path):
    (tmp_path / "ok_test.py").write_text(
        "import pytest\n\n\ndef test_a():\n    assert True\n\n\n"
        "@pytest.mark.skip(reason='one skipped case is fine')\n"
        "def test_b():\n    pass\n")
    assert run_fixture("ok_test.py", tmp_path) is True


def test_failing_pytest_file_still_fails(run_fixture, tmp_path):
    (tmp_path / "bad_test.py").write_text(
        "import pytest\n\n\ndef test_a():\n    assert False\n")
    assert run_fixture("bad_test.py", tmp_path) is False


def test_file_that_collects_no_items_still_fails(run_fixture, tmp_path):
    # pytest exits 5 for a module-level skip (0 items); that already failed.
    (tmp_path / "none_test.py").write_text(
        "import pytest\npytest.skip('synthetic', allow_module_level=True)\n")
    assert run_fixture("none_test.py", tmp_path) is False


def test_script_with_main_block_runs_as_before(run_fixture, tmp_path):
    (tmp_path / "main_test.py").write_text(
        "import sys\n\n\ndef test_a():\n    return True\n\n\n"
        "if __name__ == '__main__':\n"
        "    ok = test_a()\n"
        "    print('  Results: 1 passed, 0 failed')\n"
        "    sys.exit(0 if ok else 1)\n")
    assert run_fixture("main_test.py", tmp_path) is True


def test_script_whose_tests_are_called_at_module_level_passes(run_fixture, tmp_path):
    # Older suites call their test_* functions at module level, no __main__.
    (tmp_path / "flat_test.py").write_text(
        "def test_a():\n    assert True\n\n\ntest_a()\nprint('1 passed, 0 failed')\n")
    assert run_fixture("flat_test.py", tmp_path) is True


def test_harness_summary_reporting_zero_cases_fails(run_fixture, tmp_path, capfd):
    (tmp_path / "empty_test.py").write_text(
        "import sys\n\nif __name__ == '__main__':\n"
        "    print('\\n  Results: 0 passed, 0 failed')\n    sys.exit(0)\n")
    assert run_fixture("empty_test.py", tmp_path) is False
    assert "0 executed" in capfd.readouterr().out


def test_output_is_still_streamed(run_fixture, tmp_path, capfd):
    # The child's stdout must still reach the shard's stdout (CloudWatch).
    (tmp_path / "loud_test.py").write_text(
        "import sys\nif __name__ == '__main__':\n"
        "    print('marker-line-for-streaming')\n"
        "    print('  Results: 3 passed, 0 failed')\n")
    assert run_fixture("loud_test.py", tmp_path) is True
    assert "marker-line-for-streaming" in capfd.readouterr().out



# ── script mode needs positive evidence it ran something ────────────────────
# Exit 0 from a script is not evidence. A __main__ block that runs nothing, or
# runs cases without printing any summary, must fail as 0 executed.

def test_script_main_block_that_prints_no_summary_fails(run_fixture, tmp_path, capfd):
    (tmp_path / "silent_test.py").write_text(
        "import sys\n\n\ndef test_a():\n    return True\n\n\n"
        "if __name__ == '__main__':\n"
        "    sys.exit(0 if test_a() else 1)\n")
    assert run_fixture("silent_test.py", tmp_path) is False
    assert "0 executed" in capfd.readouterr().out


def test_script_empty_main_block_fails(run_fixture, tmp_path, capfd):
    (tmp_path / "noop_test.py").write_text(
        "def test_a():\n    assert True\n\n\nif __name__ == '__main__':\n    pass\n")
    assert run_fixture("noop_test.py", tmp_path) is False
    assert "0 executed" in capfd.readouterr().out


@pytest.mark.parametrize("summary", [
    "  Results: 2 passed, 0 failed",               # test/harness.py
    "│ Integration kiro-cli: 3 passed, 0 failed │",  # boxed suite summaries
    "4/4 passed",                                  # test_supervisor_rollup.py
    "=== All 7 tests passed ===",                  # a counted "All N" line
    "========= 7 passed, 1 skipped in 3.21s =========",  # a pytest run it drives
])
def test_script_with_a_recognised_summary_passes(run_fixture, tmp_path, summary):
    (tmp_path / "sum_test.py").write_text(
        f"if __name__ == '__main__':\n    print({summary!r})\n")
    assert run_fixture("sum_test.py", tmp_path) is True


def test_unittest_main_script_passes_on_its_stderr_summary(run_fixture, tmp_path):
    # unittest.main() reports "Ran N tests" on stderr, not stdout.
    (tmp_path / "ut_test.py").write_text(
        "import unittest\n\n\nclass T(unittest.TestCase):\n"
        "    def test_a(self):\n        self.assertTrue(True)\n\n\n"
        "if __name__ == '__main__':\n    unittest.main()\n")
    assert run_fixture("ut_test.py", tmp_path) is True


def test_unittest_main_that_runs_zero_tests_fails(run_fixture, tmp_path):
    # Python 3.12 unittest exits 5 on "NO TESTS RAN"; "Ran 0 tests" is no
    # evidence either way, so the file fails on the exit code or on R12.
    (tmp_path / "ut0_test.py").write_text(
        "import unittest\n\nif __name__ == '__main__':\n    unittest.main()\n")
    assert run_fixture("ut0_test.py", tmp_path) is False


def test_skip_printed_on_stderr_is_checked_too(run_fixture, tmp_path, monkeypatch):
    monkeypatch.setenv("NM_LANE_PROVIDES", "tmux")
    (tmp_path / "errskip_test.py").write_text(
        "import sys\nif __name__ == '__main__':\n"
        "    print('SKIP: tmux not available', file=sys.stderr)\n"
        "    print('  Results: 1 passed, 0 failed')\n")
    assert run_fixture("errskip_test.py", tmp_path) is False


# The Fargate-lane cases (every lane sets NM_LANE_PROVIDES, the real dispatch
# lane makes the skip check fire) are in edition/test/test_execution_proof_fargate.py.


# ── T177: the shim's harness count survives os._exit ────────────────────────
# test_rooms_post_concurrent.py and test_rooms_post_graph.py end with
# os._exit (so lingering MCP threads cannot hang the exit), which skips the
# counted run's ``finally``. A stub harness stands in for test/harness.py
# (which needs a graph): the recorder reads only its module-level _counts.

_STUB_HARNESS = (
    "_counts = {'pass': 0, 'fail': 0}\n\n\n"
    "def test(name):\n"
    "    def deco(fn):\n"
    "        try:\n"
    "            fn()\n"
    "            _counts['pass'] += 1\n"
    "        except Exception:\n"
    "            _counts['fail'] += 1\n"
    "    return deco\n")


def _counted(tmp_path, body):
    (tmp_path / "harness.py").write_text(_STUB_HARNESS)
    script = tmp_path / "os_exit_test.py"
    # Split so this file's source never holds the import text: the shim's
    # uses_pytest_runner() would read this pytest file as a harness script.
    script.write_text("import os\nfrom " "harness import test, _counts\n\n\n" + body)
    return _held(exec_proof.run_counted, script, cwd=str(tmp_path), timeout=120)


def test_counted_run_records_the_count_when_the_script_os_exits(tmp_path):
    res = _counted(tmp_path,
                   "@test('a')\ndef case_a():\n    pass\n\n\n"
                   "@test('b')\ndef case_b():\n    pass\n\n\n"
                   "os._exit(1 if _counts['fail'] else 0)\n")
    assert (res.returncode, res.why, res.passed, res.failed) == (0, "", 2, 0)


def test_counted_run_records_a_failed_case_before_os_exit(tmp_path):
    res = _counted(tmp_path,
                   "@test('a')\ndef case_a():\n    pass\n\n\n"
                   "@test('b')\ndef case_b():\n    raise AssertionError('no')\n\n\n"
                   "os._exit(1 if _counts['fail'] else 0)\n")
    assert (res.returncode, res.passed, res.failed) == (1, 1, 1)


def test_counted_run_ignores_os_exit_in_a_forked_child(tmp_path):
    # The child inherits the os._exit wrapper; it must not write its counter.
    # The parent then dies by SIGKILL, so it records nothing either: the file
    # is a loss, never the child's 99.
    res = _counted(tmp_path,
                   "import signal\n\n\n"
                   "@test('a')\ndef case_a():\n    pass\n\n\n"
                   "pid = os.fork()\n"
                   "if pid == 0:\n"
                   "    _counts['pass'] = 99\n"
                   "    os._exit(0)\n"
                   "os.waitpid(pid, 0)\n"
                   "os.kill(os.getpid(), signal.SIGKILL)\n")
    assert res.why.startswith("no harness count was recorded"), res.why
    assert res.passed == 0


def test_counted_run_ignores_sys_exit_in_a_forked_child(tmp_path):
    # The child leaves by sys.exit after the parent's os._exit, so it unwinds
    # into the counted run's ``finally``; it must not overwrite the parent's
    # recorded count with its 99.
    res = _counted(tmp_path,
                   "import sys, time\n\n\n"
                   "@test('a')\ndef case_a():\n    pass\n\n\n"
                   "pid = os.fork()\n"
                   "if pid == 0:\n"
                   "    _counts['pass'] = 99\n"
                   "    time.sleep(0.05)\n"
                   "    sys.exit(0)\n"
                   "os._exit(0)\n")
    assert (res.returncode, res.why, res.passed, res.failed) == (0, "", 1, 0)


def test_counted_run_still_records_a_script_that_returns(tmp_path):
    res = _counted(tmp_path, "@test('a')\ndef case_a():\n    pass\n")
    assert (res.returncode, res.why, res.passed, res.failed) == (0, "", 1, 0)


# ── R12d: the hole files are real pytest files with their full case count ──
# Static (collect-only) count per file. 29 cases across the 6 Fargate-silent
# files; test_120_web + test_slack_bridge_kiro_integration were 45 when the
# research map was taken and are 42 + 5 = 47 at this tip; test_kiro_live_dispatch
# is the KLD happy-path and ESC-cancel cases. The executed count on a lane that
# provides the preconditions is T01's per-lane check, not this one.
#
# Three of the 6 Fargate-silent files (5 cases each) are internal-edition files that
# moved out of test/; their static count is checked with the internal
# inventory, so the public tree's share is 29 - 15.
#
# test_slack_bridge_kiro_integration.py (5 cases) stays in test/ but is
# governed by open decision OD-9, so whether it is exported follows the
# committed answer. Its static count is checked from
# edition/test/test_internal_inventory.py, which carries it under every
# answer; the public share of the 47 above is 42. Keep it out of this list
# whatever OD-9's answer (edition/test/test_od_registry.py).
HOLE_FILE_CASES = {
    "test_episode_index_normalize.py": 5,
    "test_setup_retired_roles.py": 4,
    "test_setup_tool_grants.py": 5,
    "test_120_web.py": 42,
    "test_kiro_live_dispatch.py": 2,
}


def _collected_per_file(paths) -> dict:
    # Collection needs a local endpoint for the module-level harness guards;
    # --collect-only runs no fixture, so nothing connects to it.
    env = dict(os.environ, NEPTUNE_GRAPH_ID="local",
               NEPTUNE_ANALYTICS_ENDPOINT_URL="http://localhost:1")
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
         *map(str, paths)],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=300).stdout
    counts = {}
    for line in out.splitlines():
        if "::" in line:
            name = Path(line.split("::", 1)[0]).name
            counts[name] = counts.get(name, 0) + 1
    return counts


def test_hole_files_collect_static_count():
    paths = [ROOT / "test" / n for n in HOLE_FILE_CASES]
    counts = _collected_per_file(paths)
    assert {n: counts.get(n, 0) for n in HOLE_FILE_CASES} == HOLE_FILE_CASES
    assert sum(HOLE_FILE_CASES.values()) == (29 - 15) + (47 - 5) + 2


def test_hole_file_list_names_no_open_decision_file():
    # _collected_per_file collects every path in one pytest
    # call, so a file the public export lacks zeroes every count there. A
    # file an open decision keeps internal (an ``od`` entry of the internal
    # registry) is checked from edition/test instead.
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from tests import registry_lib

    listed = {f"test/{n}" for n in HOLE_FILE_CASES}
    assert sorted(listed & registry_lib.od_entry_paths(ROOT)) == []


# ── F3 SKIP: with no lane token, F4 summed summaries, F5 a
# stray PASS word (each was PASSED with 0 cases run) ───────────────────────

ALL_TOKENS = "tmux,kiro-cli,NEPTUNE_ANALYTICS_ENDPOINT_URL"


def test_skip_naming_no_lane_precondition_fails_on_a_lane_that_promises_some(
        run_fixture, tmp_path, monkeypatch, capfd):
    # test_context_scope.py's old wording: the skipped precondition is the
    # lane's endpoint, but no token says so, so the lane check never fired.
    monkeypatch.setenv("NM_LANE_PROVIDES", ALL_TOKENS)
    (tmp_path / "vague_test.py").write_text(
        "if __name__ == '__main__':\n"
        "    print('SKIP: test requires local endpoint')\n")
    assert run_fixture("vague_test.py", tmp_path) is False
    assert "names no lane precondition" in capfd.readouterr().out


def test_skip_naming_no_lane_precondition_still_passes_where_the_lane_promises_nothing(
        run_fixture, tmp_path):
    # NM_LANE_PROVIDES unset (a dev run): every SKIP: stands, as before.
    (tmp_path / "vague_test.py").write_text(
        "if __name__ == '__main__':\n"
        "    print('SKIP: test requires local endpoint')\n")
    assert run_fixture("vague_test.py", tmp_path) is True


def test_skip_naming_an_unprovided_lane_precondition_still_passes(
        run_fixture, tmp_path, monkeypatch):
    # A non-Neptune shard skipping on the endpoint is a legitimate skip.
    monkeypatch.setenv("NM_LANE_PROVIDES", "tmux,kiro-cli")
    (tmp_path / "ep_test.py").write_text(
        "if __name__ == '__main__':\n"
        "    print('SKIP: needs NEPTUNE_ANALYTICS_ENDPOINT_URL')\n")
    assert run_fixture("ep_test.py", tmp_path) is True


def test_tokenless_skip_beside_a_result_line_passes(run_fixture, tmp_path, monkeypatch):
    # test_token_tracking.py's sub-skip: the file ran cases and says so.
    monkeypatch.setenv("NM_LANE_PROVIDES", ALL_TOKENS)
    (tmp_path / "sub_test.py").write_text(
        "if __name__ == '__main__':\n"
        "    print('  - SKIP: no NeptuneMemory.json agent config')\n"
        "    print('  Results: 3 passed, 0 failed')\n")
    assert run_fixture("sub_test.py", tmp_path) is True


def test_context_scope_cannot_skip_on_its_lane(monkeypatch):
    # The real instance of F3: on its needs_neptune shard a skip must fail.
    # The script printed "SKIP: ... NEPTUNE_ANALYTICS_ENDPOINT_URL" and the
    # trusted lane had to catch it (exec_proof._skip_on_provided). The pytest
    # conversion fails instead of skipping when the endpoint is missing or
    # not local, so there is no skip left to catch: no printed SKIP: and no
    # pytest.skip, and its guard is a pytest.fail naming the endpoint.
    src = (ROOT / "test" / "test_context_scope.py").read_text()
    tree = ast.parse(src)
    skips = [n.value for n in ast.walk(tree)
             if isinstance(n, ast.Constant) and isinstance(n.value, str) and "SKIP:" in n.value]
    assert skips == [], skips
    calls = [ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)]
    assert "pytest.skip" not in calls
    fails = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and ast.unparse(n.func) == "pytest.fail"]
    assert any("endpoint" in ast.unparse(n.args[0]).lower() for n in fails if n.args), \
        "test_context_scope.py must fail (not skip) without a local endpoint"



def test_only_the_last_harness_summary_counts(run_fixture, tmp_path, capfd):
    # A nested run's "1 passed" must not cover the file's own empty summary.
    (tmp_path / "two_test.py").write_text(
        "if __name__ == '__main__':\n"
        "    print('  Results: 1 passed, 0 failed')\n"
        "    print('  Results: 0 passed, 0 failed')\n")
    assert run_fixture("two_test.py", tmp_path) is False
    assert "0 executed" in capfd.readouterr().out


@pytest.mark.parametrize("line", ["PASS-through mode", "PASSWORD prompt seen"])
def test_a_word_starting_with_pass_is_not_a_result_line(run_fixture, tmp_path, line):
    (tmp_path / "word_test.py").write_text(
        f"if __name__ == '__main__':\n    print({line!r})\n")
    assert run_fixture("word_test.py", tmp_path) is False


# ── T137 (review t104-t03-rr F5, N1-N3): result evidence needs a case count ──
# A per-check mark (a lone check mark, "PASS: ...", "PASS rate ...") and prose
# ("All tests passed", "1 passed through") carry no case count, so each was a
# PASSED with 0 cases shown. Every case below printed it and exited 0.

def _script(tmp_path, name, *lines):
    body = "".join(f"    print({ln!r})\n" for ln in lines)
    (tmp_path / name).write_text(f"if __name__ == '__main__':\n{body}")
    return name


@pytest.mark.parametrize("lines", [
    ("  \u2713 setup",),                                 # F5: one setup check mark
    ("\u2713",),                                         # F5: a bare check mark
    ("PASS: env ok",),                                   # F5
    ("PASS rate n/a",),                                  # F5
    ("PASS: 12 tools in server.py, all registered",),    # F5: a count of tools, not cases
    ("  \u2713 shim intercepts bare tmux", "  \u2713 real session untouched"),  # marks only
    ("PASS a", "PASS b"),                                # per-check PASS lines only
    ("=== All tests passed ===",),                       # N3: no count
    ("Ran 0 tests", "=== All tests passed ==="),         # N3
    ("cache warm: 1 passed through",),                   # N3: prose
    ("3 passed",),                                       # N3: bare "N passed"
], ids=["setup-mark", "bare-mark", "pass-colon", "pass-rate", "pass-tool-count",
        "marks-only", "pass-lines", "all-passed", "ran0-all-passed", "prose-passed",
        "bare-n-passed"])
def test_a_line_with_no_case_count_is_no_evidence(run_fixture, tmp_path, capfd, lines):
    assert run_fixture(_script(tmp_path, "nocount_test.py", *lines), tmp_path) is False
    assert "0 executed" in capfd.readouterr().out


@pytest.mark.parametrize("lines", [
    ("  \u2713 a", "  Results: 1 passed, 0 failed"),
    ("=== All 7 tests passed ===",),
    ("All 3 episode-index symlink tests passed.",),
    ("0 passed, 2 failed",),                    # cases ran (exit 0 is the file's call)
    ("12 passed, 0 failed, 3 skipped",),        # _sess_integration
    ("1000 passed, 3 skipped, 2 warnings in 120.31s",),   # pytest -q it drives
    ("Ran 4 tests in 0.010s",),
], ids=["marks-plus-summary", "all-n", "all-n-words", "failed-count", "skipped-tail",
        "pytest-q", "unittest"])
def test_a_counted_result_line_is_evidence(run_fixture, tmp_path, lines):
    assert run_fixture(_script(tmp_path, "count_test.py", *lines), tmp_path) is True


def test_n1_noskip_is_not_a_skip_line(run_fixture, tmp_path, monkeypatch, capfd):
    # "NOSKIP:" holds "SKIP:" as a substring; it named "claude", a lane token
    # this lane does not provide, so it read as a legitimate skip.
    monkeypatch.setenv("NM_LANE_PROVIDES", ALL_TOKENS)
    assert run_fixture(_script(tmp_path, "noskip_test.py", "NOSKIP: x claude"),
                       tmp_path) is False
    assert "0 executed" in capfd.readouterr().out


@pytest.mark.parametrize("line", [
    "SKIP: tmux not available",
    "  SKIP: tmux not available",
    "  - SKIP: tmux not available",            # test_token_tracking's sub-skip shape
    "  !!! SKIP: tmux showed no dialog",       # bin/tmux/test-workspace-trust-live.sh
])
def test_n1_a_skip_token_at_line_start_still_counts(run_fixture, tmp_path, monkeypatch, line):
    monkeypatch.setenv("NM_LANE_PROVIDES", "tmux")
    assert run_fixture(_script(tmp_path, "sk_test.py", line,
                               "  Results: 1 passed, 0 failed"), tmp_path) is False


@pytest.mark.parametrize("line", [
    "NOSKIP: tmux",
    "note: SKIP: tmux",
    # pytest -v prints a case's first output on its own id line: the real
    # nm-shard-14 red of test_execution_proof_shard.py and _test_all.py.
    "test/ci/test_x.py::test_y SKIP: tmux not available",
])
def test_n1_skip_inside_a_line_is_not_a_skip(run_fixture, tmp_path, monkeypatch, line):
    monkeypatch.setenv("NM_LANE_PROVIDES", "tmux")
    assert run_fixture(_script(tmp_path, "mid_test.py", line,
                               "  Results: 1 passed, 0 failed"), tmp_path) is True


def test_n1_pytest_file_whose_case_prints_a_skip_mid_line_passes(run_fixture, tmp_path,
                                                                 monkeypatch):
    # The pytest -xvs run puts the first print on the case's id line.
    monkeypatch.setenv("NM_LANE_PROVIDES", "tmux")
    (tmp_path / "py_test.py").write_text(
        "import pytest\n\n\ndef test_a():\n    print('SKIP: tmux not available')\n")
    assert run_fixture("py_test.py", tmp_path) is True


@pytest.mark.parametrize("lines", [
    ("  Results: 0 passed, 0 failed", "  Results: 1 passed, 0 failed"),   # N2
    ("Total: 0 passed, 0 failed", "  Results: 4 passed, 0 failed"),      # N2, other shape
    ("  Results: 2 passed, 0 failed", "=== Results: 0 passed, 0 failed, 3 skipped ==="),
], ids=["nested-after-own", "total-shape", "zero-last"])
def test_n2_any_summary_reporting_zero_executed_fails(run_fixture, tmp_path, capfd, lines):
    assert run_fixture(_script(tmp_path, "nest_test.py", *lines), tmp_path) is False
    assert "0 executed" in capfd.readouterr().out


def test_n2_several_nonzero_summaries_pass(run_fixture, tmp_path):
    # test_tmux_shell.py runs ~20 shell suites, each with its own summary.
    assert run_fixture(_script(tmp_path, "many_test.py",
                               "=== Results: 3 passed, 0 failed ===",
                               "=== Results: 5 passed, 0 failed, 1 skipped ==="),
                       tmp_path) is True


# ── T177 script shim: case names and failure messages ──────────────────────
# Manual smoke 4: a failed shim case's message was the last 4000 characters
# of stdout followed by stderr, which on a real shard were stderr log lines
# only, and the cases were numbered with passes first, so neither said which
# case failed or why.

_OK, _BAD = "\u2713", "\u2717"


def test_shim_cases_are_named_from_the_scripts_result_lines():
    stdout = (f"setup\n  {_OK} creates a resource\n  {_BAD} reads it back: not found: R-1\n"
              f"  {_OK} lists it\n\n  Results: 2 passed, 1 failed\n")
    passes, fails = exec_proof._harness_cases(stdout, 2, 1)
    assert passes == ["harness:creates a resource", "harness:lists it"]
    assert fails == [("harness:reads it back", f"{_BAD} reads it back: not found: R-1")]


def test_shim_case_name_suffix_never_collides_with_a_real_name():
    stdout = f"  {_OK} same\n  {_OK} same\n  {_OK} same #2\n  {_OK} same\n"
    passes, fails = exec_proof._harness_cases(stdout, 4, 0)
    assert passes == ["harness:same", "harness:same #2", "harness:same #2 #2", "harness:same #3"]
    assert len(set(passes)) == len(passes) and fails == []


def test_shim_case_names_are_unique_and_safe_for_pytest():
    stdout = (f"  {_OK} same\n  {_OK} same\n  {_OK} a::b\x07\n  {_OK} c:::d\n"
              f"  {_BAD} {'x' * 300}: boom\n  {_BAD} empty error: \n")
    passes, fails = exec_proof._harness_cases(stdout, 4, 2)
    assert passes == ["harness:same", "harness:same #2", "harness:a:b", "harness:c:d"]
    assert len(fails[0][0]) == len("harness:") + exec_proof._MAX_CASE_NAME
    assert fails[0][0].endswith("...")
    assert fails[1] == ("harness:empty error", f"{_BAD} empty error: ")


@pytest.mark.parametrize("stdout", [
    f"  {_OK} a\n  {_BAD} b: e1\n  {_BAD} nested: e2\n",   # a nested script's line too
    f"  {_OK} a\n",                                         # a case that printed no mark
], ids=["extra-line", "missing-line"])
def test_shim_cases_are_numbered_when_the_lines_do_not_match_the_counter(stdout):
    # The counter decides how many cases pass and fail; lines that do not
    # match it one to one name nothing (the report then lists every failure
    # line: test_an_unmatched_failure_lists_the_scripts_failure_lines).
    passes, fails = exec_proof._harness_cases(stdout, 1, 1)
    assert passes == ["harness-case-1"]
    assert fails == [("harness-case-2", None)]


def test_a_failed_shim_cases_report_starts_with_its_own_line():
    # The case's own result line heads its report, not every failure line of
    # the script; the tail is still the output without telemetry lines.
    out = "\n".join([f"  {_OK} a", f"  {_BAD} b: e1", f"  {_BAD} c: e2"]
                    + ['{"_aws":{"Timestamp":1}}'] * 500 + ["last line"])
    text = exec_proof._failure_text(out, f"{_BAD} c: e2")
    head, tail = text.split("\nthe script's output (telemetry lines dropped) ends:\n")
    assert head == f"this case's failure line:\n{_BAD} c: e2"
    assert '{"_aws"' not in tail and tail.endswith("last line")
    assert len(text) <= exec_proof._SHIM_OUTPUT_TAIL + 200
    # A long line is cut to its share of the report.
    long = exec_proof._failure_text("x", _BAD + " " + "y" * 9000)
    assert len(long) <= exec_proof._SHIM_OUTPUT_TAIL + 200


def test_a_failed_shim_cases_own_line_is_printed_once():
    # The case's own line heads its report and is not repeated in the tail;
    # the script's other failure lines stay in the tail.
    out = "\n".join(["== suite ==", f"  {_OK} a", f"  {_BAD} b: e1", f"  {_BAD} c: e2", "last line"])
    text = exec_proof._failure_text(out, f"{_BAD} c: e2")
    assert text.count("c: e2") == 1
    tail = text.split("the script's output (telemetry lines dropped) ends:\n", 1)[1]
    assert tail == f"== suite ==\n  {_OK} a\n  {_BAD} b: e1\nlast line"


def test_a_cut_own_line_stays_in_the_tail():
    # An own line cut to its share of the report is not the output's line,
    # so the output's whole line stays in the tail.
    line = f"{_BAD} c: " + "y" * exec_proof._SHIM_OUTPUT_TAIL
    out = "\n".join([f"  {line}", "last line"])
    text = exec_proof._failure_text(out, line)
    tail = text.split("the script's output (telemetry lines dropped) ends:\n", 1)[1]
    assert tail.endswith("y" * 100 + "\nlast line")


def test_an_unmatched_failure_lists_the_scripts_failure_lines():
    # Numbered cases (the lines did not match the counter) get the report
    # without an own line: every failure line of the script, then the tail.
    out = "\n".join(f"  {_BAD} case {i}: e" for i in range(3))
    text = exec_proof._failure_text(out)
    assert text.startswith("the harness's failure lines:\n" + "\n".join(
        f"  {_BAD} case {i}: e" for i in range(3)))
    assert "this case's failure line" not in text
    _passes, fails = exec_proof._harness_cases(out, 0, 2)
    assert [line for _n, line in fails] == [None, None]


_FAKE_HARNESS = (
    "_counts = {'pass': 0, 'fail': 0}\n"
    "def test(name, preamble=True):\n"
    "    def decorator(fn):\n"
    "        try:\n"
    "            fn()\n"
    f"            print('  {_OK} ' + name)\n"
    "            _counts['pass'] += 1\n"
    "        except Exception as e:\n"
    f"            print(f'  {_BAD} {{name}}: {{e}}')\n"
    "            _counts['fail'] += 1\n"
    "    return decorator\n")


def _shim_junit(tmp_path, body):
    """Run a harness script through the shim plugin in its own pytest
    process, as the entrypoint's isolated shim run does (-p no:python), and
    return ``{case name: failure message or None}`` from its junit report."""
    import xml.etree.ElementTree as ET
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "nm_exec_proof.py").write_bytes((ROOT / "tests" / "exec_proof.py").read_bytes())
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "harness.py").write_text(_FAKE_HARNESS)
    # The import is split across two literals (see the test below).
    (tree / "test_s.py").write_text("import sys\nfrom " "harness import *\n\n" + body)
    junit = tmp_path / "junit.xml"
    env = {**os.environ, exec_proof.SHIM_DIR_ENV: str(shim),
           exec_proof.SHIM_FILES_ENV: str(tree / "test_s.py"),
           "PYTHONPATH": os.pathsep.join([str(shim), os.environ.get("PYTHONPATH", "")])}
    env.pop(exec_proof.SHIM_REPLAY_ENV, None)
    proc = subprocess.run([sys.executable, "-m", "pytest", "-p", "nm_exec_proof", "-p",
                           "no:python", "-p", "no:cacheprovider", "-q", f"--junitxml={junit}",
                           str(tree / "test_s.py")], cwd=tree, env=env,
                          capture_output=True, text=True, timeout=120)
    assert junit.exists(), proc.stdout[-2000:] + proc.stderr[-2000:]
    cases = {}
    for tc in ET.parse(junit).getroot().iter("testcase"):
        f = tc.find("failure")
        cases[tc.get("name")] = None if f is None else (f.get("message") or "") + (f.text or "")
    return cases


def test_shim_junit_names_cases_and_heads_a_failure_with_its_line(tmp_path):
    cases = _shim_junit(tmp_path, (
        "@test('creates it')\ndef _a():\n    print('{\"_aws\":1}', file=sys.stderr)\n\n"
        "@test('reads it back')\ndef _b():\n    assert False, 'not found: R-1'\n"))
    assert set(cases) == {"harness:creates it", "harness:reads it back"}
    assert cases["harness:creates it"] is None
    msg = cases["harness:reads it back"]
    assert ("the harness counted this case failed; this case's failure line:\n"
            f"{_BAD} reads it back: not found: R-1") in msg
    assert '{"_aws"' not in msg


def test_shim_junit_numbers_cases_when_the_lines_do_not_match(tmp_path):
    # A failure mark the harness did not count (a nested script's line):
    # the cases are numbered and the failed one lists every failure line.
    cases = _shim_junit(tmp_path, (
        f"print('  {_BAD} nested: e')\n\n"
        "@test('fails')\ndef _b():\n    assert False, 'boom'\n"))
    assert set(cases) == {"harness-case-1"}
    assert (f"the harness counted a failed case; the harness's failure lines:\n"
            f"  {_BAD} nested: e\n  {_BAD} fails: boom") in cases["harness-case-1"]


def test_run_counted_keeps_stdout_and_stderr_apart(tmp_path):
    (tmp_path / "harness.py").write_text(
        "_counts = {'pass': 0, 'fail': 0}\n"
        "def test(name, preamble=True):\n"
        "    def decorator(fn):\n"
        "        try:\n"
        "            fn()\n"
        f"            print('  {_OK} ' + name)\n"
        "            _counts['pass'] += 1\n"
        "        except Exception as e:\n"
        f"            print(f'  {_BAD} {{name}}: {{e}}')\n"
        "            _counts['fail'] += 1\n"
        "    return decorator\n")
    script = tmp_path / "test_s.py"
    # The import is split across two literals: exec_proof.uses_pytest_runner
    # reads a source that spells the harness import in one piece as a harness
    # script, which would take this pytest file's count source away.
    script.write_text("import sys\nfrom " "harness import *\n\n"
                      "@test('passes')\ndef _p():\n    print('on stderr', file=sys.stderr)\n\n"
                      "@test('fails')\ndef _f():\n    assert False, 'boom'\n")
    run = _held(exec_proof.run_counted, script, cwd=str(tmp_path), timeout=60)
    assert (run.why, run.passed, run.failed) == ("", 1, 1)
    assert run.stdout == f"  {_OK} passes\n  {_BAD} fails: boom\n"
    assert run.stderr == "on stderr\n"
    assert run.output == run.stdout + run.stderr
    assert exec_proof._harness_cases(run.stdout, run.passed, run.failed) == (
        ["harness:passes"], [("harness:fails", f"{_BAD} fails: boom")])


# ── T137: the proof suites pass on their own Fargate lane (nm-shard-14) ────
# Driven through run-shard.run_test, so it is in
# edition/test/test_execution_proof_fargate.py.


def test_shim_failure_text_keeps_harness_failures_and_drops_telemetry():
    # A failed script's report: the server's telemetry records fill the
    # output's tail, so the harness's failure lines come first and the
    # telemetry lines are dropped from the tail.
    out = "\n".join(["== suite ==", "  \u2713 A-01 ok", "  \u2717 A-02: claim refused"]
                    + ['{"_aws":{"Timestamp":1}}'] * 500 + ["last line"])
    text = exec_proof._failure_text(out)
    assert text.startswith("the harness's failure lines:\n  \u2717 A-02: claim refused")
    assert '{"_aws"' not in text
    assert text.endswith("last line")
    assert len(text) <= exec_proof._SHIM_OUTPUT_TAIL + 200


def test_shim_failure_text_prints_each_failure_line_once():
    # A failure line shown in the head is not repeated in the tail, so the
    # tail's room goes to the rest of the script's output.
    out = "\n".join(["== suite ==", "  \u2713 A-01 ok", "  \u2717 A-02: claim refused",
                     "  \u2717 A-03: timed out", "last line"])
    text = exec_proof._failure_text(out)
    assert text.count("A-02: claim refused") == 1
    assert text.count("A-03: timed out") == 1
    tail = text.split("the script's output (telemetry lines dropped) ends:\n", 1)[1]
    assert tail == "== suite ==\n  \u2713 A-01 ok\nlast line"


def test_shim_failure_text_keeps_a_cut_failure_line_in_the_tail():
    # The head holds half the budget; a failure line it cuts short is still
    # printed whole in the tail.
    long_line = "  \u2717 A-09: " + "y" * exec_proof._SHIM_OUTPUT_TAIL
    out = "\n".join(["  \u2717 A-01: short", long_line, "last line"])
    text = exec_proof._failure_text(out)
    assert text.count("A-01: short") == 1
    tail = text.split("the script's output (telemetry lines dropped) ends:\n", 1)[1]
    assert tail.endswith("y" * 100 + "\nlast line")


def test_shim_failure_text_without_failure_lines_is_the_filtered_tail():
    text = exec_proof._failure_text("x" * 10000)
    assert "failure lines" not in text
    assert text.endswith("x" * 100) and len(text) <= exec_proof._SHIM_OUTPUT_TAIL + 200


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
