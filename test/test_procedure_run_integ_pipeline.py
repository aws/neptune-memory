# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for ProcedureRun() — core pipeline & input validation.

PR01-PR05: decompose, dict/string inputs, validation rejection, no-param.
Requires a local container. PR01 needs a worker to claim its decompose
task: it starts a supervisor for its own run when none holds this graph's
dispatch lock (the internal Fargate lane starts one for supervisor shards; the
trusted lane does not), and stops the one it started.
Split from test_procedure_run_integ.py for Fargate parallelism.
"""

import sys, os, json, time
import contextlib
import fcntl
import signal
import subprocess
import tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from test.harness import _preamble, test, _exit_on_failure

from neptune_memory.server import (
    ProcedureRun, ProcedureCreate, ScopeCreate, _decompose,
)


def _make_scope():
    scope = json.loads(ScopeCreate(name='NM-test-procrun', kind='feature'))
    return scope['id'].split('/')[-1]


def _make_procedure(scope_id, title="NM-test ProcRun", body=None):
    body = body or (
        '# Create Test Report\n\n'
        'Generate a simple test status report file.\n\n'
        'Parameters:\n'
        '  cwd   Path   required   Working directory for output files\n\n'
        '---\n\n## Steps\n\n'
        '### 1. Create report directory\n\n'
        '- Create directory `$cwd/reports/` if it does not exist\n'
        '- Acceptance: directory exists at `$cwd/reports/`\n'
        '- Files written: `$cwd/reports/`\n\n'
        '### 2. Write status file\n\n'
        '- Write a JSON file `$cwd/reports/status.json` containing:\n'
        '  `{"status": "complete", "timestamp": "<current ISO time>"}`\n'
        '- Acceptance: file exists and contains valid JSON with status field\n'
        '- Files written: `$cwd/reports/status.json`\n\n'
        '## Exit Criteria\n\n'
        '- `$cwd/reports/status.json` exists and is valid JSON\n'
    )
    proc = json.loads(ProcedureCreate(title=title, body=body, scope_id=scope_id))
    return proc['id'].split('/')[-1]


#: Seconds a started supervisor may take to take its lock.
_SUPERVISOR_START_TIMEOUT = 30


def _supervisor_lock_held(lock_path):
    """True when a process holds the supervisor's exclusive lock."""
    if not os.path.exists(lock_path):
        return False
    with open(lock_path) as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fh, fcntl.LOCK_UN)
    return False


@contextlib.contextmanager
def _worker_supervisor():
    """A worker supervisor for this graph's dispatch partition while the block
    runs: the one already running, or one started here and stopped after.

    Started as the internal lane starts it (ci/fargate/run-shard.py): two
    workers, the NeptuneMemory agent, --trust-all-tools, and --allow-local
    for the local container this file requires."""
    from neptune_memory.dispatch import _dispatch_root
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    lock_path = os.path.join(str(_dispatch_root()), "supervisor.lock")
    if _supervisor_lock_held(lock_path):
        print("  supervisor: already running for this partition")
        yield
        return
    log = tempfile.NamedTemporaryFile(prefix="pr01-supervisor-", suffix=".log", delete=False)
    env = {**os.environ, "PYTHONPATH": repo + os.pathsep + os.environ.get("PYTHONPATH", "")}
    proc = subprocess.Popen(
        [sys.executable, "-u", os.path.join(repo, "bin", "worker-supervisor"),
         "--max-workers", "2", "--worker-agent", "NeptuneMemory",
         "--worker-options=--trust-all-tools", "--allow-local"],
        cwd=repo, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        deadline = time.time() + _SUPERVISOR_START_TIMEOUT
        while time.time() < deadline and proc.poll() is None and not _supervisor_lock_held(lock_path):
            time.sleep(0.5)
        if proc.poll() is not None or not _supervisor_lock_held(lock_path):
            log.flush()
            with open(log.name, errors="replace") as fh:
                out = fh.read()[-3000:]
            raise AssertionError(f"supervisor did not start (rc={proc.poll()}): {out}")
        print(f"  supervisor: started (pid {proc.pid})")
        yield
    finally:
        if proc.poll() is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=10)
        log.close()
        with open(log.name, errors="replace") as fh:
            print(f"--- supervisor log (last 3000 chars) ---\n{fh.read()[-3000:]}")
        os.unlink(log.name)


def _supervisor_report():
    """What the dispatch queue and supervisor show, for a decompose that no
    worker claimed: the graph id and HOME this process uses, whether the
    supervisor holds its lock, the queue, and the supervisor and worker logs."""
    import fcntl
    graph = os.environ.get("NEPTUNE_GRAPH_ID", "")
    base = os.path.join(os.path.expanduser("~"), ".local", "share", "neptune-memory")
    lines = [f"NEPTUNE_GRAPH_ID={graph!r} HOME={os.path.expanduser('~')!r}"]
    dispatch = os.path.join(base, "dispatch")
    try:
        roots = sorted(os.listdir(dispatch))
    except OSError as e:
        roots = []
        lines.append(f"{dispatch}: {type(e).__name__}")
    for name in roots:
        root = os.path.join(dispatch, name)
        lock = os.path.join(root, "supervisor.lock")
        held = "absent"
        if os.path.exists(lock):
            try:
                with open(lock) as fh:
                    try:
                        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        held = "not held (no supervisor)"
                        fcntl.flock(fh, fcntl.LOCK_UN)
                    except OSError:
                        held = "held"
            except OSError as e:
                held = type(e).__name__
        lines.append(f"{root}: supervisor.lock {held}")
        for q in ("pending", "active"):
            try:
                lines.append(f"  {q}: {sorted(os.listdir(os.path.join(root, q)))}")
            except OSError:
                lines.append(f"  {q}: (none)")
    for log, var in (("supervisor.jsonl", "NEPTUNE_MEMORY_SUPERVISOR_LOG"),
                     ("worker-metrics.jsonl", "NEPTUNE_MEMORY_WORKER_METRICS")):
        path = os.environ.get(var) or os.path.join(base, log)
        try:
            with open(path, errors="replace") as fh:
                lines.append(f"--- {path} (tail) ---\n" + "".join(fh.readlines()[-20:]))
        except OSError as e:
            lines.append(f"{path}: {type(e).__name__}")
    return "\n".join(lines)


# ── Tests ──────────────────────────────────────────────────────────────────────


@test("PR01: ProcedureRun decomposes and submits tasks (full pipeline)")
def _():
    """Full pipeline: ProcedureRun → decompose → tasks created → submitted."""
    scope_id = _make_scope()
    proc_id = _make_procedure(scope_id)
    with _worker_supervisor():
        result = json.loads(ProcedureRun(
            procedure_id=proc_id,
            scope_id=scope_id,
            inputs={'cwd': '/tmp/test'}
        ))
        root_tasks = result.get('root_tasks') or result.get('dag_root_tasks', [])
        if not root_tasks and result.get('decompose_in_progress'):
            print(_supervisor_report())
    assert 'error' not in result, \
        f"ProcedureRun failed (supervisor running?): {result}"
    assert len(root_tasks) >= 1, \
        f"Expected at least 1 root task from 2-step procedure: {result}"
    print(f"  PR01 PASS: decompose succeeded, {len(root_tasks)} root task(s) submitted")


@test("PR02: ProcedureRun accepts dict inputs and completes")
def _():
    scope_id = _make_scope()
    proc_id = _make_procedure(scope_id)
    result = json.loads(_decompose(
        procedure_id=proc_id,
        scope_id=scope_id,
        inputs={'cwd': '/tmp/test'}
    ))
    assert 'error' not in result, \
        f"ProcedureRun with dict inputs failed: {result}"
    assert result.get('status') == 'submitted', f"Expected submitted: {result}"
    print("  PR02 PASS: dict inputs accepted, task submitted")


@test("PR03: ProcedureRun accepts string inputs and completes", preamble=False)
def _():
    scope_id = _make_scope()
    proc_id = _make_procedure(scope_id)
    result = json.loads(_decompose(
        procedure_id=proc_id,
        scope_id=scope_id,
        inputs=json.dumps({'cwd': '/tmp/test'})
    ))
    assert 'error' not in result, \
        f"ProcedureRun with string inputs failed: {result}"
    assert result.get('status') == 'submitted', f"Expected submitted: {result}"
    print("  PR03 PASS: string inputs accepted, task submitted")


@test("PR04: ProcedureRun rejects missing required input", preamble=False)
def _():
    scope_id = _make_scope()
    proc_id = _make_procedure(scope_id)
    result = json.loads(ProcedureRun(
        procedure_id=proc_id,
        scope_id=scope_id,
        inputs={}
    ))
    assert 'error' in result, f"Expected validation error, got: {result}"
    assert 'validation' in result['error'].lower() or 'violations' in result, \
        f"Expected input validation error: {result}"
    print("  PR04 PASS: missing required input rejected")


@test("PR05: ProcedureRun with no inputs on no-param procedure completes", preamble=False)
def _():
    scope_id = _make_scope()
    body = ('# Health Check\n\n'
            'Verify the system is operational.\n\n'
            '---\n\n## Steps\n\n'
            '### 1. Check connectivity\n\n'
            '- Run `echo ok > /tmp/health-check.txt`\n'
            '- Acceptance: file `/tmp/health-check.txt` contains "ok"\n'
            '- Files written: `/tmp/health-check.txt`\n\n'
            '## Exit Criteria\n\n'
            '- `/tmp/health-check.txt` exists\n')
    proc_id = _make_procedure(scope_id, title="NM-test NoParam", body=body)
    result = json.loads(_decompose(
        procedure_id=proc_id,
        scope_id=scope_id,
    ))
    assert 'violations' not in result and 'validation' not in json.dumps(result).lower(), \
        f"Should not fail validation: {result}"
    assert result.get('status') == 'submitted', \
        f"No-param procedure failed: {result}"
    print("  PR05 PASS: no-param procedure decomposed successfully")


if __name__ == "__main__":
    _exit_on_failure()
