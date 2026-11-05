# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""R12 execution proof: the zero-case checks every test lane shares.

A file passes only when there is evidence it ran something. An exit code of
0 alone is not evidence: a pytest file whose cases all skip exits 0, a file
of test_* functions with no ``import pytest`` runs as a script that only
defines them, and a script that prints "SKIP:" for a missing precondition
exits 0 on purpose. The checks below fail each of those (design R12a).

One implementation for every lane: the Fargate shard runner and
``test/test_all.py`` both import this module, so the two cannot drift apart
(T140). It is public (``tests/*.py``), standard library only, and has no
import-time side effects, so a test can import it directly.
"""

import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile
from typing import NamedTuple

# Comma-separated preconditions this lane provides (e.g. "tmux,kiro-cli").
# A "SKIP:" naming one of them means the lane is broken, not that the test
# may skip. Unset means the lane promises nothing, and every SKIP: stands.
LANE_PROVIDES_ENV = "NM_LANE_PROVIDES"
# Every token a lane can provide (fargate_ci.lane_provides). On a lane that
# promises any of them, a "SKIP:" must name one: one that names none ("requires
# local endpoint") cannot be told apart from a lane that lost its endpoint, so
# it is no evidence the skip is legitimate.
LANE_TOKENS = ("tmux", "kiro-cli", "NEPTUNE_ANALYTICS_ENDPOINT_URL", "claude")
# Bytes of child stdout kept for the checks (head and tail each); the rest is
# streamed but not kept. A "SKIP:" prints early, a summary prints last.
OUTPUT_KEEP_BYTES = 1 << 20
# Harness-style summary ("Results: 2 passed, 0 failed", test/harness.py), and
# the other "N passed, M failed" shapes the suite prints ("Total: ...", boxed
# "│ X: 3 passed, 0 failed │", "12 passed, 0 failed, 3 skipped").
SUMMARY_RE = r"\b(\d+)\s+passed,\s*(\d+)\s+failed\b"
# A "SKIP:" line: the token at the start of its line, after only spaces and
# bullet punctuation ("SKIP:", "  - SKIP:", "  !!! SKIP:"). Inside a line
# ("NOSKIP:", "note: SKIP:", pytest -v's "path::test_x SKIP: ..." where a
# case's first print lands on its id line) it is not a skip (T137 N1).
SKIP_LINE_RE = r"^[^\w]*SKIP:"
# Positive evidence that a script ran at least one case: a line in one of the
# shapes the suite's script-mode files print, each carrying a case count of at
# least one. Exit 0 with none of these is 0 executed (R12): a __main__ block
# can run nothing, or run its cases and say nothing, and the two cannot be
# told apart. A per-check mark (a check mark, "PASS: ...", "PASS name") and
# count-free prose ("All tests passed", "1 passed through") are not evidence:
# a setup step prints them before any case runs (T137 F5, N3).
SCRIPT_EVIDENCE_RES = (
    # "3 passed, 0 failed", "0 passed, 2 failed", "Results: 1 passed, 0 failed, 2 skipped"
    r"\b(?:[1-9]\d*\s+passed,\s*\d+|\d+\s+passed,\s*[1-9]\d*)\s+failed\b",
    # pytest's own summary of a run the script drives: "7 passed, 1 skipped in 3.21s"
    r"\b[1-9]\d*\s+passed\b[^\n]*\bin\s+\d+(?:\.\d+)?s\b",
    r"\b\d+/[1-9]\d*\s+passed\b",            # "4/4 passed"
    r"^Ran [1-9]\d* tests?\b",                # unittest.main(), on stderr
    r"\bAll\s+[1-9]\d*\b[^\n]*\btests?\s+passed\b",  # "=== All 7 tests passed ==="
)


def _script_unrun_tests(content: str) -> list:
    """test_* functions a plain-script run of ``content`` never calls.

    Returns the names only when NONE of them can run: the module has no
    ``if __name__ ...`` block, nothing at module level (or in a helper it
    calls) names any of them, and it does not discover them via globals().
    A partly-called file executes something and is left to its own output.
    """
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return []
    funcs = (ast.FunctionDef, ast.AsyncFunctionDef)
    tests = [n.name for n in tree.body if isinstance(n, funcs) and n.name.startswith("test")]
    if not tests or "globals()" in content:
        return []
    if any(isinstance(n, ast.If) and "__name__" in ast.unparse(n.test) for n in tree.body):
        return []
    named = {sub.id for n in tree.body if not (isinstance(n, funcs) and n.name in tests)
             for sub in ast.walk(n) if isinstance(sub, ast.Name)}
    return [] if named.intersection(tests) else tests


def _junit_counts(path) -> tuple | None:
    """(collected, executed) from a pytest --junitxml report, or None."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.parse(str(path)).getroot()
    except (OSError, ET.ParseError):
        return None
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    collected = sum(int(s.get("tests", 0)) for s in suites)
    skipped = sum(int(s.get("skipped", 0)) for s in suites)
    return collected, collected - skipped


def _skip_blocks(output: str) -> list:
    """Each SKIP: line joined with the indented "- reason" lines under it."""
    lines = output.splitlines()
    blocks = []
    for i, line in enumerate(lines):
        if not re.match(SKIP_LINE_RE, line):
            continue
        text = [line.strip()]
        for nxt in lines[i + 1:]:
            if not re.match(r"\s+-\s", nxt):
                break
            text.append(nxt.strip())
        blocks.append(" ".join(text))
    return blocks


def _names_token(block: str, tok: str) -> bool:
    return bool(re.search(r"(?<![\w-])" + re.escape(tok) + r"(?![\w-])", block, re.IGNORECASE))


def _skip_on_provided(output: str, provides: str) -> list:
    """(provided precondition, SKIP text) pairs where output skipped on one.

    A SKIP: line counts together with the indented "- reason" lines under
    it (test_kiro_live_dispatch's "SKIP: preconditions not met:" shape).
    Tokens match case-insensitively as whole words.
    """
    tokens = [t.strip() for t in provides.split(",") if t.strip()]
    if not tokens:
        return []
    return [(tok, block) for block in _skip_blocks(output) for tok in tokens
            if _names_token(block, tok)]


def _execution_failure(uses_pytest: bool, output: str, junit: tuple | None,
                       provides: str) -> str:
    """Why a child that exited 0 still ran nothing, or "" if it did run."""
    if uses_pytest:
        if junit is None:
            return "no pytest report, so 0 executed cases can be shown"
        collected, executed = junit
        if executed <= 0:
            return f"{collected} collected, 0 executed (every case skipped)"
    else:
        # Any summary that reports 0 executed fails the file. Which summary is
        # the file's own cannot be told from its output: summing them let a
        # nested "1 passed" cover the file's "0 passed" (F4), and taking the
        # last let a nested one printed after the file's own win (T137 N2).
        sums = re.findall(SUMMARY_RE, output)
        if any(int(p) + int(f) == 0 for p, f in sums):
            return "its summary reports 0 executed"
    hits = _skip_on_provided(output, provides)
    if hits:
        tok, block = hits[0]
        return f"printed SKIP: on {tok!r}, a precondition this lane provides ({block})"
    # A script's only accepted outcomes are a result line or a SKIP: on a
    # precondition this lane does not provide (a hosted lane without tmux).
    # A lane that promises something accepts only a SKIP: naming a lane token.
    if not uses_pytest and not any(re.search(rx, output, re.MULTILINE)
                                   for rx in SCRIPT_EVIDENCE_RES):
        blocks = _skip_blocks(output)
        if not blocks:
            return ("it printed no test summary or result line, so 0 executed "
                    "cases can be shown")
        if provides.strip() and not any(_names_token(b, t) for b in blocks for t in LANE_TOKENS):
            return (f"its SKIP: names no lane precondition ({blocks[0]}), so 0 "
                    f"executed cases is not shown to be a legitimate skip; name "
                    f"one of {', '.join(LANE_TOKENS)}")
    return ""


def _write_all(fd: int, data: bytes) -> None:
    """os.write until every byte is out (a pipe can take a short write)."""
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]


def _stream_child(cmd, env, cwd, timeout):
    """Run ``cmd`` with stdout and stderr streamed to ours and kept for the checks.

    Each stream goes to the same fd it would have inherited (1 or 2, the
    shard's tee), and a head+tail copy of each is kept: a "SKIP:" or a
    unittest "Ran N tests" can arrive on stderr. Returns (returncode, output)
    with output = kept stdout, then kept stderr; raises
    subprocess.TimeoutExpired after killing the child, like subprocess.run.
    """
    import threading
    proc = subprocess.Popen(cmd, env=env, cwd=cwd,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    kept = {1: (bytearray(), bytearray()), 2: (bytearray(), bytearray())}

    def _pump(pipe, fd):
        head, tail = kept[fd]
        while True:
            chunk = pipe.read1(65536)
            if not chunk:
                break
            try:
                # fd 1/2 are the shard's tee (CloudWatch + log file).
                (sys.stdout if fd == 1 else sys.stderr).flush()
                _write_all(fd, chunk)
            except (OSError, ValueError):
                pass
            room = OUTPUT_KEEP_BYTES - len(head)
            if room > 0:
                head.extend(chunk[:room])
                chunk = chunk[room:]
            if chunk:
                tail.extend(chunk)
                del tail[:-OUTPUT_KEEP_BYTES]

    readers = [threading.Thread(target=_pump, args=(proc.stdout, 1), daemon=True),
               threading.Thread(target=_pump, args=(proc.stderr, 2), daemon=True)]
    for r in readers:
        r.start()
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise
    finally:
        # A grandchild still holding a pipe must not hang the shard.
        for r in readers:
            r.join(timeout=5)
    text = b"".join(bytes(h) + bytes(t) for h, t in (kept[1], kept[2]))
    return rc, text.decode("utf-8", errors="replace")


def uses_pytest_runner(content: str) -> bool:
    """True when a file's source says it runs under pytest, not as a script.

    pytest files import pytest and use the ``def test_*()`` convention.
    Everything else (harness-based, inline-decorator, custom __main__) runs
    as a script: those files manage their own execution and exit codes.
    """
    return ("import pytest" in content
            and "from harness" not in content
            and "from test.harness" not in content)


class FileRun(NamedTuple):
    """Outcome of ``run_file``.

    ``returncode`` is None when the child was never started (``unrun``
    non-empty: a script run would only define its test_* functions).
    ``why`` is "" when the file showed it executed something, otherwise the
    reason it did not (R12); it is set only for a child that exited 0 or was
    never started.
    """
    returncode: int | None
    why: str
    unrun: tuple
    uses_pytest: bool

    @property
    def passed(self) -> bool:
        return self.returncode == 0 and not self.why


def run_file(test_path, *, cwd=None, env=None, pythonpath=None, timeout=None,
             provides="", uses_pytest=None) -> FileRun:
    """Run one test file (or a pytest directory) and apply the R12 checks.

    ``uses_pytest`` None decides from the file's source (uses_pytest_runner);
    a lane that registers its runner (test_all.py's "PYTEST") passes it.
    ``env`` defaults to a copy of os.environ; ``pythonpath`` overrides its
    PYTHONPATH. ``provides`` is the comma-separated preconditions this lane
    provides. Output streams to fd 1 and 2. subprocess.TimeoutExpired
    propagates, after the child is killed.
    """
    path = str(test_path)
    content = None
    if os.path.isfile(path) and (uses_pytest is None or not uses_pytest):
        with open(path) as f:
            content = f.read()
    if uses_pytest is None:
        uses_pytest = uses_pytest_runner(content or "")
    if not uses_pytest and content is not None:
        unrun = _script_unrun_tests(content)
        if unrun:
            return FileRun(None, f"defines {', '.join(unrun)} but a script run executes "
                                 "none of them: 0 executed", tuple(unrun), False)
    env = dict(os.environ if env is None else env)
    if pythonpath is not None:
        env["PYTHONPATH"] = str(pythonpath)
    junit_dir = tempfile.mkdtemp(prefix="nm-junit-")
    junit_path = os.path.join(junit_dir, "report.xml")
    if uses_pytest:
        cmd = [sys.executable, "-m", "pytest", "-xvs", f"--junitxml={junit_path}", path]
    else:
        cmd = [sys.executable, "-u", path]
    try:
        # Output still flows to our stdout/stderr; a copy is kept for the checks.
        returncode, output = _stream_child(cmd, env=env, cwd=cwd, timeout=timeout)
        why = ""
        if returncode == 0:
            why = _execution_failure(uses_pytest, output,
                                     _junit_counts(junit_path) if uses_pytest else None,
                                     provides)
    finally:
        shutil.rmtree(junit_dir, ignore_errors=True)
    return FileRun(returncode, why, (), uses_pytest)
