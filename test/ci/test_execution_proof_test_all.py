# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""R12: test_all.py must fail a suite that ran nothing.

test_all.py used to mark a suite PASS whenever its child exited 0
(test_all.py's run loop, ``status = "PASS" if proc.returncode == 0``). So the
same holes T01 closed in ci/fargate/run-shard.py were open on the local and
``make ci`` path:

- a pytest suite whose cases all skip (pytest exits 0 with 0 executed);
- a script suite of ``test_*`` functions with no ``__main__`` block, which a
  plain ``python file.py`` only defines;
- a script suite that prints ``SKIP:`` for a precondition the lane provides.

test_all.py is a script whose module body needs a local graph container and
runs bin/setup, so it cannot be imported. Its top-level functions and
SUITE_PROVIDES are compiled out of its source and driven directly on the
fixtures in fixtures/exec_proof/. The R12 checks themselves are the public
tests/exec_proof.py, which test_all.py imports (T140); nothing here opens an
internal path, so the file runs the same in the public export.
"""
import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TEST_ALL = ROOT / "test" / "test_all.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "exec_proof"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests import exec_proof  # noqa: E402


def _test_all_defs() -> dict:
    """test_all.py's top-level defs and suite constants, without its body.

    Other upper-case module names (_GUARD_DIR, _PROD_LOGS, ...) are set by
    side effects (guards, production-path snapshots) and are left out. The
    module's ``from tests import exec_proof`` is bound to the same module.
    """
    consts = {"SUITE_PROVIDES", "SUITES"}
    tree = ast.parse(TEST_ALL.read_text())
    body = [n for n in tree.body
            if isinstance(n, ast.FunctionDef)
            or (isinstance(n, ast.Assign) and len(n.targets) == 1
                and isinstance(n.targets[0], ast.Name) and n.targets[0].id in consts)]
    ns = {"__file__": str(TEST_ALL), "os": os, "re": re, "sys": sys, "time": time,
          "shutil": shutil, "subprocess": subprocess, "exec_proof": exec_proof}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(TEST_ALL), "exec"), ns)
    return ns


def _held(fn, *args):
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
            return fn(*args)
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
def run_suite(monkeypatch):
    """Run one file the way test_all.py does; return (status, note)."""
    monkeypatch.delenv("NM_LANE_PROVIDES", raising=False)
    fn = _test_all_defs()["_run_suite"]

    def _run(name, requires_env=None, test_dir=FIXTURES):
        return _held(fn, str(test_dir / name), requires_env, dict(os.environ))
    return _run


# ── the holes (fail-first: test_all.py reported each of these PASS) ─────────

def test_zero_executed_file_fails_under_test_all(run_suite, capfd):
    status, note = run_suite("zero_collect_test.py", "PYTEST")
    assert status == "FAIL", (status, note)
    assert "0 executed" in note, note
    assert "0 executed" in capfd.readouterr().out


def test_script_suite_that_only_defines_tests_fails(run_suite):
    status, note = run_suite("script_mode_test.py")
    assert status == "FAIL", (status, note)
    assert "0 executed" in note and "test_one" in note, note


def test_skip_line_on_provided_precondition_fails(run_suite, monkeypatch, capfd):
    monkeypatch.setenv("NM_LANE_PROVIDES", "kiro-cli,tmux")
    status, note = run_suite("precondition_skip_test.py")
    assert status == "FAIL", (status, note)
    assert "lane provides" in note and "tmux" in note, note
    assert "lane provides" in capfd.readouterr().out


def test_kiro_cli_suite_provides_kiro_cli(run_suite, tmp_path):
    # test_all.py refuses to start a KIRO_CLI suite without kiro-cli on PATH,
    # so inside one, "SKIP: kiro-cli ..." means the suite is broken.
    (tmp_path / "kskip_test.py").write_text(
        "if __name__ == '__main__':\n    print('SKIP: kiro-cli not found')\n")
    status, note = run_suite("kskip_test.py", "KIRO_CLI", tmp_path)
    assert status == "FAIL", (status, note)
    assert "kiro-cli" in note, note


# ── controls: files that really ran keep passing ────────────────────────────

def test_skip_on_precondition_the_lane_does_not_provide_still_passes(run_suite):
    assert run_suite("precondition_skip_test.py")[0] == "PASS"


def test_pytest_suite_that_executes_cases_passes(run_suite, tmp_path):
    (tmp_path / "ok_test.py").write_text(
        "import pytest\n\n\ndef test_a():\n    assert True\n\n\n"
        "@pytest.mark.skip(reason='one skipped case is fine')\n"
        "def test_b():\n    pass\n")
    assert run_suite("ok_test.py", "PYTEST", tmp_path)[0] == "PASS"


def test_pytest_directory_suite_counts_every_file(run_suite, tmp_path):
    # test_all.py registers a whole directory (../integrations/kirocrew/test).
    d = tmp_path / "pkg"
    d.mkdir()
    (d / "test_x.py").write_text("def test_a():\n    assert True\n")
    (d / "test_y.py").write_text(
        "import pytest\npytestmark = pytest.mark.skip(reason='s')\n\n\n"
        "def test_b():\n    pass\n")
    status, note = run_suite("pkg", "PYTEST", tmp_path)
    assert status == "PASS", (status, note)


def test_failing_pytest_suite_still_fails(run_suite, tmp_path):
    (tmp_path / "bad_test.py").write_text("def test_a():\n    assert False\n")
    assert run_suite("bad_test.py", "PYTEST", tmp_path)[0] == "FAIL"


def test_script_suite_with_a_summary_passes(run_suite, tmp_path, capfd):
    (tmp_path / "main_test.py").write_text(
        "import sys\nif __name__ == '__main__':\n"
        "    print('marker-line-for-streaming')\n"
        "    print('  Results: 2 passed, 0 failed')\n    sys.exit(0)\n")
    status, note = run_suite("main_test.py", None, tmp_path)
    assert status == "PASS", (status, note)
    assert re.fullmatch(r"\d+\.\ds", note), note  # elapsed, as before
    # The child's output still reaches test_all.py's stdout.
    assert "marker-line-for-streaming" in capfd.readouterr().out


def test_script_suite_with_no_evidence_fails(run_suite, tmp_path):
    (tmp_path / "silent_test.py").write_text(
        "import sys\nif __name__ == '__main__':\n    sys.exit(0)\n")
    status, note = run_suite("silent_test.py", None, tmp_path)
    assert status == "FAIL" and "0 executed" in note, (status, note)


def test_nonzero_exit_still_fails_without_an_r12_note(run_suite, tmp_path):
    (tmp_path / "exit1_test.py").write_text(
        "import sys\nprint('  Results: 1 passed, 1 failed')\nsys.exit(1)\n")
    status, note = run_suite("exit1_test.py", None, tmp_path)
    assert status == "FAIL" and "R12" not in note, (status, note)


# ── one implementation: test_all.py uses the public checks ──────────────────

def test_test_all_reuses_the_public_checks():
    # test_all.py imports tests/exec_proof.py and runs every suite through its
    # run_file; it no longer compiles the checks out of run-shard.py (an
    # internal file, so the public lane could not run R12 at all).
    src = TEST_ALL.read_text()
    tree = ast.parse(src)
    assert any(isinstance(n, ast.ImportFrom) and n.module == "tests"
               and any(a.name == "exec_proof" for a in n.names) for n in tree.body), \
        "test_all.py does not import tests.exec_proof"
    assert "RUN_SHARD" not in src
    assert "ast.parse" not in src
    # That test_all.py names no path under ci/ is asserted with the other
    # public R12 files in test_execution_proof_shard.py.
    defined = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    defined |= {t.id for n in tree.body if isinstance(n, ast.Assign)
                for t in n.targets if isinstance(t, ast.Name)}
    for name in ("_execution_failure", "_script_unrun_tests", "_junit_counts",
                 "_stream_child", "_skip_on_provided", "LANE_PROVIDES_ENV", "SUMMARY_RE",
                 "SKIP_LINE_RE"):
        assert name not in defined, f"test_all.py defines its own {name}"
    run_suite = next(n for n in tree.body
                     if isinstance(n, ast.FunctionDef) and n.name == "_run_suite")
    calls = {ast.unparse(c.func) for c in ast.walk(run_suite) if isinstance(c, ast.Call)}
    assert "exec_proof.run_file" in calls, calls


def test_run_loop_uses_run_suite():
    # The SUITES loop must go through _run_suite, not its own returncode check.
    src = TEST_ALL.read_text()
    assert re.search(r"^\s+status, note = _run_suite\(", src, re.MULTILINE), \
        "the SUITES loop does not call _run_suite"
    assert 'status = "PASS" if proc.returncode == 0' not in src


# ── T137: the tightened evidence rules hold on the test_all.py lane too ─────

@pytest.mark.parametrize("lines,status", [
    (("  \u2713 setup",), "FAIL"),                                  # F5
    (("PASS: env ok",), "FAIL"),                                    # F5
    (("=== All tests passed ===",), "FAIL"),                        # N3
    (("Results: 0 passed, 0 failed", "Results: 1 passed, 0 failed"), "FAIL"),  # N2
    (("NOSKIP: x claude",), "FAIL"),                                # N1
    (("  \u2713 a", "Results: 1 passed, 0 failed"), "PASS"),
], ids=["mark", "pass-colon", "all-passed", "nested-summary", "noskip", "counted"])
def test_t137_evidence_rules_on_the_test_all_lane(run_suite, tmp_path, monkeypatch,
                                                  lines, status):
    monkeypatch.setenv("NM_LANE_PROVIDES", "tmux,kiro-cli,NEPTUNE_ANALYTICS_ENDPOINT_URL")
    body = "".join(f"    print({ln!r})\n" for ln in lines)
    (tmp_path / "t137_test.py").write_text(f"if __name__ == '__main__':\n{body}")
    got, note = run_suite("t137_test.py", None, tmp_path)
    assert got == status, note


def test_t137_pytest_id_line_skip_is_not_a_skip_on_the_test_all_lane(run_suite, tmp_path,
                                                                     monkeypatch):
    monkeypatch.setenv("NM_LANE_PROVIDES", "tmux")
    (tmp_path / "t137p_test.py").write_text(
        "import pytest\n\n\ndef test_a():\n    print('SKIP: tmux not available')\n")
    got, note = run_suite("t137p_test.py", "PYTEST", tmp_path)
    assert got == "PASS", note


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
