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
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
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
# a setup step prints them before any case runs (T137).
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
    returncode, out, err = _stream_child_parts(cmd, env, cwd, timeout)
    return returncode, out + err


def _stream_child_parts(cmd, env, cwd, timeout):
    """``_stream_child``, with the kept stdout and stderr apart:
    (returncode, stdout, stderr)."""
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
    out, err = ((bytes(h) + bytes(t)).decode("utf-8", errors="replace")
                for h, t in (kept[1], kept[2]))
    return rc, out, err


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


# ---------------------------------------------------------------------------
# Script shim (T177): harness script files counted under pytest
# ---------------------------------------------------------------------------
#
# A trusted shard counts only what pytest's final stats line covers (the T72
# scanner contract), so a script-mode file needs pytest items of its own. The
# one exact case count a script file has is the shared harness's counter
# (test/harness.py ``_counts``: one ``@test`` case = one pass or fail). A file
# whose cases are harness ``@test`` cases is run once, as a script, under a
# small bootstrap that records the counter when the script ends; the shim
# then gives pytest one passed item per passed case and one failed item per
# failed case. No count is read from the script's printed output. A file
# with no such counter (its own counters, unittest, a subprocess summary) is
# not shimmed: the entrypoint still counts it as a loss.
#
# Loaded as a pytest plugin (``-p``) only by the trusted shard entrypoint,
# from its own copy of this file outside the tree under test (and refuses
# to run from any other directory, SHIM_DIR_ENV); every other
# lane imports this module for its R12 checks alone. pytest is imported only
# inside the hooks, so the module stays standard library at import time.
# The entrypoint runs the shim twice: first alone, in an isolated pytest
# process that runs each script once (shard_entrypoint.shim_run_argv), then
# in the shard's final pytest run, where it replays those outcomes
# (SHIM_REPLAY_ENV) so that run's stats line covers every file.

#: The script files the shim collects, os.pathsep-separated. Absolute paths
#: (what the shard entrypoint passes); a relative one is taken against the
#: directory pytest was started in (the tree), never against pytest's
#: rootdir, which an ini file can move. Set by the
#: shard entrypoint, never read from the tree.
SHIM_FILES_ENV = "NM_SCRIPT_SHIM_FILES"
#: The directory the shim must have been loaded from: the entrypoint's own
#: copy, outside the tree. A shim loaded from anywhere else, or with this
#: unset, refuses to run.
SHIM_DIR_ENV = "NM_SCRIPT_SHIM_DIR"
#: junit property every case the shim yields carries. The entrypoint counts
#: a shim file only when every one of its cases carries it, so a plugin that
#: answered for the file in the shim's place is not counted.
SHIM_MARKER = "nm-exec-proof-shim"
#: Set only for the entrypoint's second pytest run: a JSON file, written by
#: the entrypoint from the isolated shim run's report, that gives each shim
#: file's outcome. In that run the shim replays the outcome instead of
#: running the script again.
SHIM_REPLAY_ENV = "NM_SCRIPT_SHIM_REPLAY"
#: The shard's wall-clock deadline, seconds since the epoch, set by the
#: entrypoint. Each script the shim runs is killed when it is reached, and
#: the file is a loss. Unset: no limit.
SHIM_DEADLINE_ENV = "NM_SCRIPT_SHIM_DEADLINE"
_MAX_REPLAY_BYTES = 1024 * 1024
#: Where the bootstrap writes the harness counter of one run.
_COUNT_FILE_ENV = "NM_SCRIPT_COUNT_FILE"
_MAX_COUNT_FILE_BYTES = 4096
_HARNESS_IMPORT_RE = re.compile(
    r"^\s*(?:from\s+(?:test\.)?harness\s+import\b|import\s+(?:test\.)?harness\b)", re.MULTILINE)
_HARNESS_CASE_RE = re.compile(r"^\s*@(?:harness\.)?test\(", re.MULTILINE)

# Runs the script as ``python <path>`` would (``__main__``, its directory first
# on sys.path), then records every loaded harness module's counter, also when
# the script ends with sys.exit. A script that leaves through os._exit (as
# test_rooms_post_concurrent.py and test_rooms_post_graph.py do, so lingering
# MCP threads cannot hang the exit) skips the ``finally``, so os._exit is
# wrapped to record the counter first. Only the script's own process records:
# a forked child inherits the wrapper and the ``finally`` and must not
# overwrite the parent's count, so both are pid-guarded. A script killed by a signal or os.abort records nothing, and the shim
# fails the file. The harness's own atexit hook (exit 1 on a failed case) runs
# after this, at interpreter exit.
_COUNTED_RUN = r"""
import json, os, runpy, sys
path = sys.argv[1]
out = os.environ.pop("NM_SCRIPT_COUNT_FILE")
sys.argv = [path]
sys.path.insert(0, os.path.dirname(os.path.abspath(path)))

def _record():
    passed = failed = 0
    found = False
    for name in ("harness", "test.harness"):
        counts = getattr(sys.modules.get(name), "_counts", None)
        if isinstance(counts, dict):
            found = True
            passed += int(counts.get("pass", 0))
            failed += int(counts.get("fail", 0))
    with open(out, "w") as f:
        json.dump({"harness": found, "passed": passed, "failed": failed}, f)

_pid = os.getpid()
_real_exit = os._exit

def _exit_recording(code):
    if os.getpid() == _pid:
        try:
            _record()
        except Exception as e:
            # Exit anyway: no count file means the shim fails the file.
            print(f"exec_proof: could not record the harness count: {e}",
                  file=sys.stderr, flush=True)
    _real_exit(code)

os._exit = _exit_recording

try:
    runpy.run_path(path, run_name="__main__")
finally:
    # A forked child that leaves by sys.exit or an exception unwinds into
    # this finally too; it must not overwrite the parent's count.
    if os.getpid() == _pid:
        _record()
"""


#: Module-level names that mean a file counts its cases itself.
_OWN_COUNTER_NAMES = frozenset({"test", "_counts"})


def _defines_own_counter(content: str) -> bool:
    """True when the module binds ``test`` or ``_counts`` at module level
    (a def, a class or an assignment): its ``@test`` cases then go to its own
    counter, which the harness counter never sees.
    Unparsable source counts as defining one, so it is not shimmed."""
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return True
    defs = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    for node in tree.body:
        if isinstance(node, defs) and node.name in _OWN_COUNTER_NAMES:
            return True
        targets = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        for t in targets:
            if any(isinstance(n, ast.Name) and n.id in _OWN_COUNTER_NAMES
                   for n in ast.walk(t)):
                return True
    return False


def harness_counted(content: str) -> bool:
    """True for a script-mode file whose cases are the shared harness's
    ``@test`` cases, so its counter is an exact case count (T177). A file
    that imports helpers from the harness but defines its own ``test`` or
    ``_counts`` is not one."""
    return (not uses_pytest_runner(content)
            and bool(_HARNESS_IMPORT_RE.search(content))
            and bool(_HARNESS_CASE_RE.search(content))
            and not _defines_own_counter(content))


class ScriptCount(NamedTuple):
    """Outcome of ``run_counted``. ``why`` is "" only when the run is a
    clean, counted run; ``passed`` and ``failed`` are the harness counter.
    ``output`` is the kept stdout then the kept stderr; ``stdout`` and
    ``stderr`` are the same two apart."""
    returncode: int | None
    why: str
    passed: int
    failed: int
    output: str
    stdout: str = ""
    stderr: str = ""


def _read_count_file(path):
    try:
        with open(path, "rb") as f:
            data = f.read(_MAX_COUNT_FILE_BYTES + 1)
    except OSError:
        return None
    if not data or len(data) > _MAX_COUNT_FILE_BYTES:
        return None
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("harness") is not True:
        return None
    passed, failed = doc.get("passed"), doc.get("failed")
    for n in (passed, failed):
        if not isinstance(n, int) or isinstance(n, bool) or n < 0:
            return None
    return passed, failed


def run_counted(test_path, *, cwd=None, env=None, provides="", timeout=None) -> ScriptCount:
    """Run one harness script file as a script and return its harness
    counter, with the R12 checks that still apply (T177).

    Not a clean, counted run (``why`` set) when: the script would execute
    none of its test_* functions; no counter was recorded (the script was
    killed before its end, or no harness module was loaded; a script that
    leaves through os._exit is still counted); it exited non-zero
    with no failed case counted; it printed a SKIP: on a precondition
    this lane provides; or it ran past ``timeout`` seconds and was killed.
    A counter of 0 is returned as is: the count gate reports the loss
    against the file's floor."""
    path = str(test_path)
    with open(path) as f:
        content = f.read()
    unrun = _script_unrun_tests(content)
    if unrun:
        return ScriptCount(None, f"defines {', '.join(unrun)} but a script run executes "
                                 "none of them: 0 executed", 0, 0, "")
    env = dict(os.environ if env is None else env)
    # The shim's own settings are not the script's.
    for k in (SHIM_FILES_ENV, SHIM_DEADLINE_ENV, "PYTHONPATH"):
        env.pop(k, None)
    fd, count_path = tempfile.mkstemp(prefix="nm-script-count-")
    os.close(fd)
    env[_COUNT_FILE_ENV] = count_path
    try:
        try:
            returncode, stdout, stderr = _stream_child_parts(
                [sys.executable, "-u", "-c", _COUNTED_RUN, path],
                env=env, cwd=cwd, timeout=timeout)
            output = stdout + stderr
        except subprocess.TimeoutExpired:
            # _stream_child killed the script; a hung script is a loss, and
            # the shim run goes on to the next file (I1).
            return ScriptCount(None, f"it ran past the shard's wall-clock limit ({timeout:g} s "
                                     "left) and was killed", 0, 0, "")
        counted = _read_count_file(count_path)
    finally:
        try:
            os.unlink(count_path)
        except OSError:
            pass
    if counted is None:
        return ScriptCount(returncode, "no harness count was recorded (the script left "
                                       "before its end, or loaded no harness)", 0, 0, output,
                           stdout, stderr)
    passed, failed = counted
    why = ""
    if returncode != 0 and failed == 0:
        why = f"it exited {returncode} with no failed case counted"
    else:
        hits = _skip_on_provided(output, provides)
        if hits:
            tok, block = hits[0]
            why = f"printed SKIP: on {tok!r}, a precondition this lane provides ({block})"
    return ScriptCount(returncode, why, passed, failed, output, stdout, stderr)


def _shim_dir_problem(environ=None) -> str:
    """Why this copy of the module must not run as the shim, or "".

    The entrypoint names the directory of its own copy in SHIM_DIR_ENV. A
    module of the same name found first on sys.path (a file at the root of
    the tree under test, when the cwd is on the path) is another file and
    is refused, as is a load the entrypoint did not ask for."""
    environ = os.environ if environ is None else environ
    want = environ.get(SHIM_DIR_ENV, "")
    if not want:
        return f"{SHIM_DIR_ENV} is not set"
    here = os.path.realpath(os.path.dirname(os.path.abspath(__file__)))
    if here != os.path.realpath(want):
        return f"loaded from {here}, not from {SHIM_DIR_ENV}"
    return ""


def pytest_configure(config):
    """Refuse to run as the shim from anywhere but the entrypoint's copy."""
    problem = _shim_dir_problem()
    if problem:
        import pytest
        raise pytest.UsageError(f"script shim refused: {problem}")


def _shim_timeout(environ=None):
    """Seconds left before SHIM_DEADLINE_ENV (at least 1), or None when it
    is unset. A malformed value gives 1 second, not no limit, so a deadline
    the entrypoint meant to set is never silently dropped."""
    environ = os.environ if environ is None else environ
    raw = environ.get(SHIM_DEADLINE_ENV)
    if raw is None:
        return None
    try:
        left = float(raw) - time.time()
    except ValueError:
        return 1.0
    return max(1.0, left) if left == left else 1.0


def _shim_base(config) -> str:
    return str(config.invocation_params.dir)


def _shim_files(config) -> set:
    raw = os.environ.get(SHIM_FILES_ENV, "")
    base = _shim_base(config)
    return {os.path.normpath(os.path.join(base, p)) for p in raw.split(os.pathsep) if p}


def pytest_pycollect_makemodule(module_path, parent):
    """Collect a listed harness script file with the shim instead of
    importing it (an import would run its cases inside pytest)."""
    if os.path.normpath(str(module_path)) not in _shim_files(parent.config):
        return None
    return _shim_classes()[0].from_parent(parent, path=module_path)


def pytest_collect_file(file_path, parent):
    """Collect a listed file when pytest's python plugin is off.

    The entrypoint's isolated shim run passes ``-p no:python`` so that no
    module or package ``__init__.py`` of the tree is imported into it; the
    shim is then the only collector of its files. With the python plugin on,
    ``pytest_pycollect_makemodule`` above does the job instead, so a file is
    never collected twice."""
    if parent.config.pluginmanager.has_plugin("python"):
        return None
    if os.path.normpath(str(file_path)) not in _shim_files(parent.config):
        return None
    return _shim_classes()[0].from_parent(parent, path=file_path)


def _read_replay(path):
    """``{abs path: {"passed": n, "failed": n, "error": bool}}`` from the
    entrypoint's replay file, or None when it is missing or malformed."""
    try:
        with open(path, "rb") as f:
            data = f.read(_MAX_REPLAY_BYTES + 1)
        if len(data) > _MAX_REPLAY_BYTES:
            return None
        doc = json.loads(data.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    for entry in doc.values():
        if not isinstance(entry, dict) or not isinstance(entry.get("error"), bool):
            return None
        for k in ("passed", "failed"):
            n = entry.get(k)
            if not isinstance(n, int) or isinstance(n, bool) or n < 0:
                return None
    return doc


_SHIM_CLASSES = None
#: Characters of a failed run's output shown in a failed case's report.
_SHIM_OUTPUT_TAIL = 4000
#: The harness's failure mark (test/harness.py prints "  ✗ <name>: <error>").
_HARNESS_FAIL_MARK = "\u2717"
#: The start of a telemetry record line (CloudWatch EMF JSON), which the
#: server writes to stderr after every tool call.
_TELEMETRY_PREFIX = '{"_aws":'
#: A harness case's result line as test/harness.py ``test`` prints it:
#: ``  ✓ <name>`` for a pass, ``  ✗ <name>: <error>`` for a failure. These
#: lines name the shim's cases and give a failed case its own line in its
#: report; they never count anything (the counts are the harness counter's).
_CASE_LINE_RE = re.compile("^  (\u2713|\u2717) (.*)$", re.MULTILINE)
#: Longest case name the shim gives pytest, and longest result line it
#: puts at the head of a failed case's report (the head's share of
#: :data:`_SHIM_OUTPUT_TAIL`).
_MAX_CASE_NAME = 200
_MAX_CASE_LINE = _SHIM_OUTPUT_TAIL // 2


def _failure_text(output: str, own_line: str | None = None) -> str:
    """A failed script run's report text: the harness's failure lines first,
    then the output's tail without telemetry records, within
    :data:`_SHIM_OUTPUT_TAIL` characters. Telemetry lines are dropped
    because they fill the tail and push the failure lines out of it.

    Given ``own_line`` (a failed case's own result line, from
    :func:`_harness_cases`), that line comes first instead of every failure
    line of the script. A head line the head shows whole is left out of the
    tail, so it is not printed twice; one the head cuts short stays in the
    tail."""
    lines = output.splitlines()
    if own_line is None:
        fail_idx = [i for i, ln in enumerate(lines) if ln.lstrip().startswith(_HARNESS_FAIL_MARK)]
        label = "the harness's failure lines"
        head = "\n".join(lines[i] for i in fail_idx)[: _SHIM_OUTPUT_TAIL // 2]
        # The failure lines that end inside the (possibly cut) head.
        shown, end = set(), 0
        for i in fail_idx:
            end += len(lines[i])
            if end > len(head):
                break
            shown.add(i)
            end += 1  # the newline that joins it to the next failure line
    else:
        label = "this case's failure line"
        head = own_line[: _SHIM_OUTPUT_TAIL // 2]
        # The output line the head shows whole (own_line is that line without
        # its indent, possibly cut to _MAX_CASE_LINE: a cut one stays).
        shown = {i for i, ln in enumerate(lines) if ln.lstrip() == head}
        shown = set(sorted(shown)[:1])
    rest = "\n".join(ln for i, ln in enumerate(lines)
                     if i not in shown and not ln.lstrip().startswith(_TELEMETRY_PREFIX))
    room = _SHIM_OUTPUT_TAIL - len(head)
    parts = []
    if head:
        parts.append(f"{label}:\n{head}")
    parts.append(f"the script's output (telemetry lines dropped) ends:\n{rest[-room:]}")
    return "\n".join(parts)


def _case_name(text: str) -> str:
    """A pytest item name for a harness case: ``harness:<name>``, without
    control characters or "::" (pytest's node id separator), capped."""
    text = re.sub(r":{2,}", ":", "".join(c for c in text if c.isprintable()).strip())
    if len(text) > _MAX_CASE_NAME:
        text = text[:_MAX_CASE_NAME - 3] + "..."
    return f"harness:{text}"


def _harness_cases(stdout: str, passed: int, failed: int):
    """``(pass names, [(fail name, result line)])`` for a counted run.

    The script's ``✓``/``✗`` lines name its cases when there are exactly
    ``passed`` and ``failed`` of them (a nested script's lines on the same
    stdout, or a case that printed its own mark, make the numbers differ).
    Otherwise the cases are numbered (``harness-case-N``, passes first), each
    failed case's result line is None (its report then lists every failure
    line, :func:`_failure_text`). A failure line's name is the text before its first ": " (a
    name that holds ": " itself is cut there; the report keeps the whole
    line).
    """
    marks = [(m.group(1), m.group(2)) for m in _CASE_LINE_RE.finditer(stdout)]
    oks = [text for mark, text in marks if mark == "\u2713"]
    bad = [text for mark, text in marks if mark == "\u2717"]
    if len(oks) != passed or len(bad) != failed:
        return ([f"harness-case-{i + 1}" for i in range(passed)],
                [(f"harness-case-{passed + i + 1}", None) for i in range(failed)])
    lines = [f"\u2717 {text}"[:_MAX_CASE_LINE] for text in bad]
    emitted = set()
    last_suffix = {}

    def unique(name):
        # Two cases of one file can share a name; their items must not. The
        # check is against every name already given out, so a suffixed name
        # cannot collide with a case whose own name is "<name> #<n>".
        candidate, n = name, last_suffix.get(name, 1)
        while candidate in emitted:
            n += 1
            candidate = f"{name} #{n}"
        last_suffix[name] = n
        emitted.add(candidate)
        return candidate

    pass_names = [unique(_case_name(text)) for text in oks]
    fails = [(unique(_case_name(text.partition(": ")[0].rstrip(":"))), line)
             for text, line in zip(bad, lines)]
    return pass_names, fails


def _shim_classes():
    """``(ScriptFile, ScriptCase)``, built on first use so that importing
    this module never imports pytest."""
    global _SHIM_CLASSES
    if _SHIM_CLASSES is not None:
        return _SHIM_CLASSES
    import pytest

    class ScriptCase(pytest.Item):
        def __init__(self, *, ok, detail="", **kw):
            super().__init__(**kw)
            self._ok = ok
            self._detail = detail
            # The entrypoint counts a shim file only if every case has this.
            self.user_properties.append((SHIM_MARKER, "harness-case"))

        def runtest(self):
            if not self._ok:
                raise AssertionError(self._detail)

        def repr_failure(self, excinfo):
            return str(excinfo.value)

        def reportinfo(self):
            return self.path, None, self.name

    class ScriptFile(pytest.File):
        def collect(self):
            replay = os.environ.get(SHIM_REPLAY_ENV)
            if replay:
                yield from self._replay(replay)
                return
            run = run_counted(self.path, cwd=_shim_base(self.config),
                              provides=os.environ.get(LANE_PROVIDES_ENV, ""),
                              timeout=_shim_timeout())
            if run.why:
                # A collection error: the file is a loss, never a pass.
                raise self.CollectError(f"{self.path.name}: {run.why}")
            # Names and the head of a failed case's report come from the
            # script's own result lines (stdout); how many cases pass or fail
            # is the harness counter's alone.
            pass_names, fails = _harness_cases(run.stdout, run.passed, run.failed)
            for name in pass_names:
                yield ScriptCase.from_parent(self, name=name, ok=True)
            for name, line in fails:
                if line is None:
                    detail = f"the harness counted a failed case; {_failure_text(run.output)}"
                else:
                    detail = ("the harness counted this case failed; "
                              f"{_failure_text(run.output, line)}")
                yield ScriptCase.from_parent(self, name=name, ok=False, detail=detail)

        def _replay(self, replay):
            # The outcome of the isolated shim run, as the entrypoint read it
            # from that run's report; the script is not run again. The cases
            # stay numbered with a fixed message here: this run's short
            # summary is what the scanner reads and the poster publishes, so
            # the script's case names and errors (shown in the isolated run)
            # do not enter it.
            doc = _read_replay(replay)
            entry = (doc or {}).get(os.path.normpath(str(self.path)))
            if entry is None:
                raise self.CollectError(f"{self.path.name}: no outcome in the script "
                                        "shim's replay file")
            if entry["error"]:
                raise self.CollectError(f"{self.path.name}: the isolated script shim run "
                                        "counted this file as a loss (see its output above)")
            for i in range(entry["passed"]):
                yield ScriptCase.from_parent(self, name=f"harness-case-{i + 1}", ok=True)
            for i in range(entry["failed"]):
                yield ScriptCase.from_parent(
                    self, name=f"harness-case-{entry['passed'] + i + 1}", ok=False,
                    detail=("the harness counted a failed case; the script's output is "
                            "in the isolated script shim run above"))

    _SHIM_CLASSES = (ScriptFile, ScriptCase)
    return _SHIM_CLASSES
