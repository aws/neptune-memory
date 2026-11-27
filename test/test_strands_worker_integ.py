# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for bin/strands-worker failure paths — no mocks.

The success path is the backend contract (test_worker_contract_strands.py).
These run the real strands-worker / worker-loop processes against a real
graph, the real MCP server and real Bedrock, and drive each failure with a
real cause: an invalid task id, a model id Bedrock rejects, SIGTERM to the
live process, no credential source at all, an empty session credentials file whose
refresh broker is unreachable. Child-process cleanup is checked from /proc, not by asserting
that a mocked stop() was called.

Requires NEPTUNE_GRAPH_ID (+ NEPTUNE_ANALYTICS_ENDPOINT_URL for the Fargate
sidecar, or NEPTUNE_MEMORY_AWS_PROFILE for a live graph) and Bedrock access.
"""
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

import worker_contract as wc

PROJECT_DIR = wc.PROJECT_DIR
STRANDS_WORKER = PROJECT_DIR / "bin" / "strands-worker"
SECRET_PATTERNS = (re.compile(r"AKIA[0-9A-Z]{16}"), re.compile(r"arn:aws:iam::\d{12}"))


@pytest.fixture(autouse=True)
def _worker_model_from_claude_model(monkeypatch):
    """The worker's Bedrock model: NM_WORKER_MODEL when set, else
    NM_CLAUDE_MODEL, the Claude model a needs_claude CI shard is granted
    (the trusted shard entrypoint's MODEL_ENV). Unset both and
    bin/strands-worker keeps its own default."""
    if not os.environ.get("NM_WORKER_MODEL") and os.environ.get("NM_CLAUDE_MODEL"):
        monkeypatch.setenv("NM_WORKER_MODEL", os.environ["NM_CLAUDE_MODEL"])


# ── helpers ──────────────────────────────────────────────────────

def _procs_with_marker(marker: str, session: str | None = None,
                       cmd_contains: str | None = None) -> list[int]:
    """PIDs of live processes carrying NM_INTEG_MARKER=marker in their
    environment or, when ``session`` is given, running in a run dir whose
    neptune-memory-state/session-id holds that session.

    The marker reaches the worker and its hooks; the MCP server gets a fixed
    env allowlist that drops it, and no process
    carries the session in its env: the MCP server runs in the
    run dir and reads the file there, so pass ``session`` to see it too.
    """
    needle = f"NM_INTEG_MARKER={marker}".encode()
    hits = []
    for p in Path("/proc").iterdir():
        if not p.name.isdigit() or int(p.name) == os.getpid():
            continue
        try:
            # zombies have an empty environ on Linux; anything here is live
            environ = (p / "environ").read_bytes()
            if not environ:
                continue
            ok = needle in set(environ.split(b"\0"))
            if not ok and session:
                f = Path(os.readlink(p / "cwd")) / "neptune-memory-state" / "session-id"
                try:
                    ok = f.read_text().strip() == session
                except OSError:
                    ok = False
            if not ok:
                continue
            if cmd_contains and cmd_contains.encode() not in (p / "cmdline").read_bytes():
                continue
            hits.append(int(p.name))
        except OSError:
            continue
    return hits


def _mcp_servers(session: str) -> list[int]:
    return _procs_with_marker("-", session=session, cmd_contains="bin/mcp-server")


def _assert_no_survivors(marker: str, grace: float = 15.0, session: str | None = None) -> None:
    deadline = time.time() + grace
    while time.time() < deadline:
        if not _procs_with_marker(marker, session):
            return
        time.sleep(0.5)
    left = _procs_with_marker(marker, session)
    cmdlines = []
    for pid in left:
        try:
            cmdlines.append(Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ")[:200])
        except OSError:
            pass
    for pid in left:  # don't leak them into the next test
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    raise AssertionError(f"processes outlived the worker: {left} {cmdlines}")


def _assert_sanitized(text: str) -> None:
    for pat in SECRET_PATTERNS:
        assert not pat.search(text), f"unsanitized secret pattern {pat.pattern} in output"


def _mint_session() -> str:
    return f"session/s-{secrets.token_hex(6)}"


def _episodes_in_session(session_short: str) -> list[dict]:
    from neptune_memory.graph import _iri
    kind, local = session_short.split("/", 1)
    sid = _iri(kind, local)
    return wc._q(
        f"MATCH (e:`{wc.EPISODE_LABEL}`)-[:`{wc.IS_PART_OF}`]->(s {{id: $s}}) "
        f"RETURN e.id AS id, e.`{wc.DCT}description` AS human",
        {"s": sid})


def _strands_env(marker: str, **extra) -> dict:
    env = {**os.environ, "NM_INTEG_MARKER": marker,
           "NEPTUNE_MEMORY_EPISODE_STORAGE": "both",
           "PYTHONPATH": str(PROJECT_DIR)}
    env.update(extra)
    return env


def _launcher_writes(run_dir, session: str) -> None:
    """What worker-loop does before starting strands-worker: write the run
    dir's session file, the only session channel."""
    from neptune_memory.session_identity import write_session_file
    write_session_file(run_dir, session)


def _make_long_task(marker: str, claim: bool = True) -> str:
    """A task whose turn takes many tool calls, so a signal sent a few
    seconds in lands mid-turn. The tests assert it did (task not done)."""
    from neptune_memory.server import ScopeCreate, TaskCreate, Claim
    scope = json.loads(ScopeCreate(name=f"strands-integ-{marker}", kind="feature"))
    steps = "\n".join(f"{i}. Call the GraphSearch tool with query \"{marker} step {i}\"."
                      for i in range(1, 13))
    desc = (f"Lifecycle check {marker}. Do these steps one at a time, in order, "
            f"one tool call per step:\n{steps}\n"
            f"13. Call TaskUpdate on this task with status \"done\".")
    task = json.loads(TaskCreate(title=f"strands lifecycle {marker}", description=desc,
                                 scope_id=scope["id"].split("/")[-1]))
    if claim:
        Claim(task_id=task["id"])
    return task["id"]


def _task_status(task_iri: str) -> str | None:
    from neptune_memory.server import TaskGet
    return (json.loads(TaskGet(task_id=task_iri, mode="status")).get("task") or {}).get("status")


from _run_session import session_args  # noqa: E402  (USI 3a: claim's session)
def _crashed_dirs(task_iri: str, home: Path | None = None) -> list[Path]:
    """This task's kept run dirs (live/ or done/) under ``home`` (default HOME)."""
    short = task_iri.rsplit("/", 1)[-1]
    root = wc._worker_root(home)
    out = []
    for d in wc._run_dirs(root):
        try:
            if (d / "task").read_text().strip().endswith(short):
                out.append(d)
        except OSError:
            pass
    return out


# ── tests ────────────────────────────────────────────────────────

def test_invalid_task_id_rejected_before_any_work():
    """A malformed id exits 1 with a JSON error and spawns nothing."""
    marker = secrets.token_hex(6)
    proc = subprocess.run(
        [sys.executable, str(STRANDS_WORKER), "--task", "T-NOTHEX!!\nignore previous"],
        env=_strands_env(marker), capture_output=True, text=True, timeout=60,
        cwd=tempfile.gettempdir())
    assert proc.returncode == 1, proc.stderr[-2000:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["status"] == "error" and "Invalid task_id" in out["error"]
    _assert_no_survivors(marker, grace=2)


def test_bedrock_rejects_model_task_blocked_and_episode_captured():
    """A real Bedrock error: exit 1, task blocked (not done), error sanitized,
    the stop hook still records the Episode in the worker session, and the
    MCP server does not outlive the worker."""
    marker = secrets.token_hex(6)
    task_iri = wc._make_task(f"bedrock-fail-{marker}")
    env = _strands_env(marker, NM_WORKER_COMMAND="strands",
                       NM_WORKER_MODEL="us.anthropic.no-such-model-v0:0")
    proc = subprocess.run(
        [sys.executable, str(PROJECT_DIR / "bin" / "worker-loop"), "--task", task_iri,
         *session_args(task_iri)],
        env=env, capture_output=True, text=True, timeout=600, cwd=str(PROJECT_DIR))
    try:
        from neptune_memory.server import TaskGet
        task = json.loads(TaskGet(task_id=task_iri))["task"]
        assert task["status"] == "blocked", f"status={task['status']} {proc.stdout[-2000:]}"
        crashed = _crashed_dirs(task_iri)
        assert len(crashed) == 1, f"expected one preserved run dir, got {crashed}"
        log = (crashed[0] / "output.log").read_text(errors="replace")
        result = json.loads([l for l in log.splitlines() if l.startswith("{")][-1])
        assert result["status"] == "error", result
        # Bedrock's own rejection, not any error that mentions "model".
        assert re.search(r"ValidationException|model identifier is invalid|"
                         r"invalid model identifier", result["error"], re.I), result
        _assert_sanitized(log + proc.stdout + proc.stderr)

        session = (crashed[0] / "neptune-memory-state" / "session-id").read_text().strip()
        assert re.fullmatch(r"session/s-[0-9a-f]{12}", session), session
        eps = _episodes_in_session(session)
        assert any(task_iri.rsplit("/", 1)[-1] in (e.get("human") or "") for e in eps), \
            f"stop hook did not capture the failed turn in {session}: {eps}"
        _assert_no_survivors(marker, session=session)
    finally:
        for d in _crashed_dirs(task_iri):
            shutil.rmtree(d, ignore_errors=True)


def test_sigterm_mid_turn_stops_cleanly_and_captures():
    """SIGTERM while the agent is working: the worker exits promptly and
    non-zero, its MCP server dies with it, and the stop hook records the
    interrupted turn in the session."""
    marker = secrets.token_hex(6)
    task_iri = _make_long_task(f"sigterm-{marker}")
    session = _mint_session()
    run_dir = Path(tempfile.mkdtemp(prefix="nm-sigterm-"))
    _launcher_writes(run_dir, session)
    env = _strands_env(marker, NEPTUNE_TASK_ID=task_iri, NEPTUNE_WORKER_MODE="1")
    proc = subprocess.Popen(
        [sys.executable, str(STRANDS_WORKER), "--task", task_iri],
        env=env, cwd=str(run_dir), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True)   # as worker-loop launches it
    try:
        # Wait until the MCP server child is up — the turn is in flight.
        deadline = time.time() + 120
        while time.time() < deadline and not _mcp_servers(session):
            assert proc.poll() is None, f"worker exited early: {proc.communicate()}"
            time.sleep(0.5)
        assert _mcp_servers(session), "MCP server never started"
        time.sleep(3)
        t0 = time.time()
        os.killpg(proc.pid, signal.SIGTERM)   # the whole group, as worker-loop does
        out, err = proc.communicate(timeout=60)
        assert time.time() - t0 < 30, f"took {time.time() - t0:.0f}s to stop"
        # 143 = the turn was cancelled and the normal path finished it (not a
        # SystemExit that hung joining the turn thread, not a SIGKILL).
        assert proc.returncode == 143, f"rc={proc.returncode}: {out[-1000:]} {err[-2000:]}"
        result = json.loads(out.strip().splitlines()[-1])
        assert result["status"] == "cancelled", out[-1000:]
        # Hooks in flight when the group was signalled still record.
        assert result["capture_failures"] == 0, f"{result} {err[-3000:]}"
        _assert_sanitized(out + err)
        _assert_no_survivors(marker, session=session)
        eps = _episodes_in_session(session)
        assert eps, f"stop hook wrote no Episode for the interrupted turn in {session}\n{err[-2000:]}"
    finally:
        if proc.poll() is None:
            proc.kill()
        shutil.rmtree(run_dir, ignore_errors=True)


def test_cancel_through_worker_loop_mid_turn():
    """The real cancel path: SIGTERM to worker-loop (what the supervisor
    sends) while the Strands turn is running. worker-loop must give the
    worker time to cancel and capture: the task ends blocked (not done —
    the cancel really interrupted it), the Episode for the interrupted turn
    is in the session, and nothing outlives worker-loop — the MCP server
    included, which runs in its own session."""
    marker = secrets.token_hex(6)
    task_iri = _make_long_task(f"cancel-{marker}")
    env = {**os.environ, "NM_WORKER_COMMAND": "strands", "NM_INTEG_MARKER": marker,
           "NEPTUNE_MEMORY_EPISODE_STORAGE": "both", "PYTHONPATH": str(PROJECT_DIR)}
    env.pop("NEPTUNE_MEMORY_AGENT_NAME", None)
    proc = subprocess.Popen(
        [sys.executable, str(PROJECT_DIR / "bin" / "worker-loop"), "--task", task_iri,
         *session_args(task_iri)],
        env=env, cwd=str(PROJECT_DIR), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True)
    session = None
    try:
        deadline = time.time() + 180
        while time.time() < deadline and not (session and _mcp_servers(session)):
            assert proc.poll() is None, f"worker-loop exited early: {proc.communicate()}"
            if session is None:
                for d in wc._run_dirs_for(task_iri):
                    f = d / "neptune-memory-state" / "session-id"
                    if f.is_file():
                        session = f.read_text().strip()
            time.sleep(0.5)
        assert session and _mcp_servers(session), "MCP server never started"
        time.sleep(5)
        assert _task_status(task_iri) == "active", "turn ended before the cancel"
        t0 = time.time()
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=60)
        elapsed = time.time() - t0
        # Cancel + stop hook + cleanup is a few seconds; the 30 s grace is a
        # ceiling, not a wait (it once was: the handler could not reap).
        assert elapsed < 25, f"worker-loop took {elapsed:.0f}s to stop"
        _assert_no_survivors(marker, session=session)
        assert _task_status(task_iri) == "blocked", _task_status(task_iri)
        eps = _episodes_in_session(session)
        assert eps, f"no Episode for the cancelled turn in {session}\n{err[-3000:]}"
    finally:
        if proc.poll() is None:
            proc.kill()


def test_sigkill_mid_turn_does_not_orphan_the_mcp_server():
    """SIGKILL (worker-loop's escalation, or the OOM killer) runs no cleanup
    in strands-worker. The MCP server is in its own session, so the killpg
    cannot reach it; it must still exit rather than hold graph credentials."""
    marker = secrets.token_hex(6)
    task_iri = _make_long_task(f"sigkill-{marker}")
    session = _mint_session()
    run_dir = Path(tempfile.mkdtemp(prefix="nm-sigkill-"))
    _launcher_writes(run_dir, session)
    env = _strands_env(marker, NEPTUNE_TASK_ID=task_iri, NEPTUNE_WORKER_MODE="1")
    proc = subprocess.Popen(
        [sys.executable, str(STRANDS_WORKER), "--task", task_iri],
        env=env, cwd=str(run_dir), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)   # as worker-loop launches it
    try:
        deadline = time.time() + 120
        while time.time() < deadline and not _mcp_servers(session):
            assert proc.poll() is None, "worker exited early"
            time.sleep(0.5)
        servers = _mcp_servers(session)
        assert servers, "MCP server never started"
        time.sleep(3)
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
        deadline = time.time() + 15
        while time.time() < deadline and _mcp_servers(session):
            time.sleep(0.5)
        left = _mcp_servers(session)
        for pid in left:
            os.kill(pid, signal.SIGKILL)
        assert not left, f"MCP server {left} outlived its SIGKILLed worker"
    finally:
        if proc.poll() is None:
            proc.kill()
        shutil.rmtree(run_dir, ignore_errors=True)


def test_task_cancel_through_supervisor_mid_turn():
    """End to end: TaskCancel -> supervisor reconcile (_kill_worker) ->
    worker-loop -> strands-worker cancel. The supervisor's grace must cover
    worker-loop's, so worker-loop is never SIGKILLed while its child (own
    session) is still stopping; nothing survives and the turn is captured."""
    from neptune_memory.server import Submit, TaskCancel
    marker = secrets.token_hex(6)
    task_iri = _make_long_task(f"supcancel-{marker}", claim=False)
    home = Path(tempfile.mkdtemp(prefix="nm-supcancel-"))
    real_home = Path(os.path.expanduser("~"))
    env = {**os.environ, "HOME": str(home), "PYTHONPATH": str(PROJECT_DIR),
           "NM_INTEG_MARKER": marker, "NEPTUNE_MEMORY_EPISODE_STORAGE": "both",
           "AWS_CONFIG_FILE": os.environ.get("AWS_CONFIG_FILE", str(real_home / ".aws" / "config")),
           "AWS_SHARED_CREDENTIALS_FILE": os.environ.get(
               "AWS_SHARED_CREDENTIALS_FILE", str(real_home / ".aws" / "credentials"))}
    for k in ("NM_WORKER_COMMAND", "NEPTUNE_MEMORY_HOME", "NEPTUNE_MEMORY_AGENT_NAME"):
        env.pop(k, None)
    sup = [sys.executable, str(PROJECT_DIR / "bin" / "worker-supervisor"), "--run-once",
           "--max-workers", "1", "--worker-agent", "NeptuneMemory",
           "--worker-mode=strands", "--allow-local"]
    session = None
    try:
        r = subprocess.run([sys.executable, "-c",
                            "import sys,json; from neptune_memory.server import Submit; "
                            "r=json.loads(Submit(task_id=sys.argv[1])); sys.exit(1 if r.get('error') else 0)",
                            task_iri], env=env, capture_output=True, text=True, timeout=120,
                           cwd=str(PROJECT_DIR))
        assert r.returncode == 0, r.stdout + r.stderr
        r = subprocess.run(sup, env=env, capture_output=True, text=True, timeout=120,
                           cwd=str(PROJECT_DIR))
        assert "launched worker" in r.stdout, r.stdout[-2000:] + r.stderr[-2000:]
        deadline = time.time() + 180
        while time.time() < deadline and not (session and _mcp_servers(session)):
            if session is None:
                for d in wc._run_dirs_for(task_iri, home):
                    f = d / "neptune-memory-state" / "session-id"
                    if f.is_file():
                        session = f.read_text().strip()
            time.sleep(0.5)
        assert session and _mcp_servers(session), "MCP server never started"
        time.sleep(5)
        assert _task_status(task_iri) == "active", "turn ended before the cancel"
        # TaskCancel marks the task failed; the next tick's reconcile kills.
        TaskCancel(task_id=task_iri)
        t0 = time.time()
        r = subprocess.run(sup, env=env, capture_output=True, text=True, timeout=120,
                           cwd=str(PROJECT_DIR))
        elapsed = time.time() - t0
        assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
        assert elapsed < 15, f"supervisor tick took {elapsed:.0f}s"
        _assert_no_survivors(marker, grace=60, session=session)
        # The worker was really cancelled — not left to finish its turn
        # (TaskCancel used to unlink the active/ file the reconcile needs,
        # so no cancelled worker was ever killed).
        results = []
        for d in _crashed_dirs(task_iri, home):
            for line in (d / "output.log").read_text(errors="replace").splitlines():
                if line.startswith('{"task_id"'):
                    results.append(json.loads(line))
        assert results and results[-1]["status"] == "cancelled", results
        eps = _episodes_in_session(session)
        assert eps, f"no Episode for the cancelled turn in {session}"
    finally:
        shutil.rmtree(home, ignore_errors=True)


def _bedrock_stub(status: int, error_type: str):
    """Local HTTP server standing in for bedrock-runtime: every request gets
    ``status`` with x-amzn-ErrorType ``error_type``. Returns (server, hits)."""
    import http.server
    import threading
    hits = []

    class Stub(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            hits.append(self.path)
            body = json.dumps({"message": f"stub {error_type}"}).encode()
            self.send_response(status)
            self.send_header("x-amzn-ErrorType", error_type)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, hits


def _run_against_bedrock_stub(status: int, error_type: str):
    marker = secrets.token_hex(6)
    task_iri = wc._make_task(f"bedrock-{error_type}-{marker}")
    session = _mint_session()
    srv, hits = _bedrock_stub(status, error_type)
    run_dir = Path(tempfile.mkdtemp(prefix="nm-bedrock-stub-"))
    try:
        _launcher_writes(run_dir, session)
        env = _strands_env(marker, NEPTUNE_TASK_ID=task_iri,
                           AWS_ENDPOINT_URL_BEDROCK_RUNTIME=f"http://127.0.0.1:{srv.server_address[1]}")
        proc = subprocess.run([sys.executable, str(STRANDS_WORKER), "--task", task_iri],
                              env=env, cwd=str(run_dir), capture_output=True, text=True,
                              timeout=240)
        _assert_no_survivors(marker, session=session)
        return proc, list(hits)
    finally:
        srv.shutdown()
        shutil.rmtree(run_dir, ignore_errors=True)


def test_cancelled_turn_that_raises_is_still_a_cancel():
    """SIGTERM while the model call is in flight, and that call then fails
    (a 400 from Bedrock, not retried): the turn raises instead of returning
    stop_reason="cancelled". It is still a cancel — exit 143, status
    cancelled — not a crash."""
    import http.server
    import threading
    release = threading.Event()
    hits = []

    class Stub(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            hits.append(self.path)
            release.wait(60)              # hold the call until SIGTERM lands
            body = json.dumps({"message": "stub ValidationException"}).encode()
            self.send_response(400)
            self.send_header("x-amzn-ErrorType", "ValidationException")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    marker = secrets.token_hex(6)
    task_iri = wc._make_task(f"cancel-raise-{marker}")
    session = _mint_session()
    run_dir = Path(tempfile.mkdtemp(prefix="nm-cancel-raise-"))
    _launcher_writes(run_dir, session)
    env = _strands_env(marker, NEPTUNE_TASK_ID=task_iri, NEPTUNE_WORKER_MODE="1",
                       AWS_ENDPOINT_URL_BEDROCK_RUNTIME=f"http://127.0.0.1:{srv.server_address[1]}")
    proc = subprocess.Popen(
        [sys.executable, str(STRANDS_WORKER), "--task", task_iri],
        env=env, cwd=str(run_dir), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True)
    try:
        deadline = time.time() + 120
        while time.time() < deadline and not hits:
            assert proc.poll() is None, f"worker exited early: {proc.communicate()}"
            time.sleep(0.2)
        assert hits, "model call never reached the stub"
        os.killpg(proc.pid, signal.SIGTERM)
        time.sleep(1)
        release.set()                     # now the in-flight call fails
        out, err = proc.communicate(timeout=60)
        assert proc.returncode == 143, f"rc={proc.returncode}: {out[-1000:]} {err[-2000:]}"
        result = json.loads(out.strip().splitlines()[-1])
        assert result["status"] == "cancelled", result
        _assert_no_survivors(marker, session=session)
    finally:
        release.set()
        if proc.poll() is None:
            proc.kill()
        srv.shutdown()
        shutil.rmtree(run_dir, ignore_errors=True)


def test_transient_bedrock_error_is_retried():
    """A 503 from Bedrock is retried at both layers — the worker's model
    retry strategy (5 model attempts) and botocore's HTTP retries inside
    each — then the worker fails with the error, not on the first 503."""
    proc, hits = _run_against_bedrock_stub(503, "ServiceUnavailableException")
    model_attempts = proc.stderr.count("transient model error")
    assert model_attempts == 5, f"{model_attempts} model attempts\n{proc.stderr[-3000:]}"
    assert len(hits) > model_attempts and len(hits) % model_attempts == 0, \
        f"{len(hits)} Bedrock requests for {model_attempts} model attempts"
    assert all("/converse" in h for h in hits), hits[:3]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert proc.returncode == 1 and out["status"] == "error", out


def test_request_error_is_not_retried():
    """A 400 ValidationException is the caller's fault: exactly one request."""
    proc, hits = _run_against_bedrock_stub(400, "ValidationException")
    assert len(hits) == 1, f"{len(hits)} Bedrock requests\n{proc.stderr[-2000:]}"
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert proc.returncode == 1 and out["status"] == "error", out
    assert "transient model error" not in proc.stderr


def test_no_session_id_is_a_setup_error():
    """strands-worker never mints a session: without the session-id file it
    refuses before spawning the MCP server."""
    marker = secrets.token_hex(6)
    cwd = Path(tempfile.mkdtemp(prefix="nm-nosess-"))
    try:
        proc = subprocess.run(
            [sys.executable, str(STRANDS_WORKER), "--task", "T-00008000"],
            env=_strands_env(marker), capture_output=True, text=True, timeout=60,
            cwd=str(cwd))
        assert proc.returncode == 1, proc.stderr[-2000:]
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        assert out["status"] == "error" and out.get("phase") == "setup", out
        assert "No session id" in out["error"], out
        _assert_no_survivors(marker, grace=2)
    finally:
        shutil.rmtree(cwd, ignore_errors=True)


def test_no_credential_source_refused():
    """With no sanctioned credential source the worker refuses to start the
    MCP server — it never falls through to boto3's default chain."""
    marker = secrets.token_hex(6)
    home = Path(tempfile.mkdtemp(prefix="nm-nocreds-"))
    keep = {"PATH", "LANG", "NEPTUNE_GRAPH_ID", "PYTHONPATH"}
    env = {k: v for k, v in os.environ.items() if k in keep}
    env.update(HOME=str(home), NM_INTEG_MARKER=marker, PYTHONPATH=str(PROJECT_DIR),
               AWS_CONFIG_FILE=str(home / "none"), AWS_SHARED_CREDENTIALS_FILE=str(home / "none"))
    _launcher_writes(home, _mint_session())   # cwd=home is the run dir
    try:
        proc = subprocess.run(
            [sys.executable, str(STRANDS_WORKER), "--task", "T-00008000"],
            env=env, capture_output=True, text=True, timeout=60, cwd=str(home))
        assert proc.returncode == 1, proc.stderr[-2000:]
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        assert out["status"] == "error"
        assert re.search(r"credential", out["error"], re.I), out
        _assert_no_survivors(marker, grace=2)
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_empty_session_file_with_unreachable_refresh_fails_closed():
    """An empty session credentials file and a credential refresh that cannot
    reach its broker: the worker must refuse rather than fall back to any
    other credentials. In the public build the file is no credential source
    at all (T148); with an edition that names it, its refresh fails. Either
    way the worker stops at setup. The internal edition's own session file is
    covered by edition/test/test_companion_credentials.py."""
    marker = secrets.token_hex(6)
    home = Path(tempfile.mkdtemp(prefix="nm-session-file-"))
    sess = home / ".example-session" / secrets.token_hex(4)
    sess.mkdir(parents=True)
    (sess / "credentials").write_text("")
    keep = {"PATH", "LANG", "NEPTUNE_GRAPH_ID"}
    env = {k: v for k, v in os.environ.items() if k in keep}
    env.update(HOME=str(home), NM_INTEG_MARKER=marker, PYTHONPATH=str(PROJECT_DIR),
               AWS_SHARED_CREDENTIALS_FILE=str(sess / "credentials"),
               AWS_CONFIG_FILE=str(home / "none"),
               EXAMPLE_BROKER_URL="http://127.0.0.1:9/mcp",  # discard port: refused
               NEPTUNE_MEMORY_AWS_ACCOUNT_ID="000000000000",
               NEPTUNE_MEMORY_AWS_ROLE="NeptuneMemory")
    _launcher_writes(home, _mint_session())   # cwd=home is the run dir
    try:
        proc = subprocess.run(
            [sys.executable, str(STRANDS_WORKER), "--task", "T-00008000"],
            env=env, capture_output=True, text=True, timeout=120, cwd=str(home))
        assert proc.returncode == 1, proc.stderr[-2000:]
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        assert out["status"] == "error"
        assert re.search(r"credential refresh failed|no scoped graph credentials",
                         out["error"]), out
        _assert_no_survivors(marker, grace=2)
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_no_process_ever_queries_instance_metadata():
    """Deterministic IMDS check that fails without the fix, on Fargate too:
    IMDS is pointed at a local stub that counts requests. The
    worker gets a profile with no keys and no container credentials, and is
    NOT told to disable IMDS — strands-worker must do that itself for its own
    Bedrock client, the MCP server and the hooks. The stub must see zero
    requests and the worker must fail closed."""
    import http.server
    import threading
    hits = []

    class Stub(http.server.BaseHTTPRequestHandler):
        def _any(self):
            hits.append(f"{self.command} {self.path}")
            self.send_response(404)
            self.end_headers()
        do_GET = do_PUT = do_POST = _any

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    session = _mint_session()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    marker = secrets.token_hex(6)
    home = Path(tempfile.mkdtemp(prefix="nm-noimds-"))
    (home / "config").write_text("[profile nm-empty]\nregion = us-west-2\n")
    (home / "credentials").write_text("")
    keep = {"PATH", "LANG", "NEPTUNE_GRAPH_ID", "NEPTUNE_ANALYTICS_ENDPOINT_URL"}
    env = {k: v for k, v in os.environ.items() if k in keep}
    env.update(HOME=str(home), NM_INTEG_MARKER=marker, PYTHONPATH=str(PROJECT_DIR),
               AWS_CONFIG_FILE=str(home / "config"),
               AWS_SHARED_CREDENTIALS_FILE=str(home / "credentials"),
               AWS_EC2_METADATA_SERVICE_ENDPOINT=f"http://127.0.0.1:{srv.server_address[1]}/",
               NEPTUNE_MEMORY_AWS_PROFILE="nm-empty")
    _launcher_writes(home, session)   # cwd=home is the run dir
    assert "AWS_EC2_METADATA_DISABLED" not in env
    try:
        proc = subprocess.run(
            [sys.executable, str(STRANDS_WORKER), "--task", "T-00008000"],
            env=env, capture_output=True, text=True, timeout=180, cwd=str(home))
        _assert_no_survivors(marker, session=session)
        assert hits == [], f"instance metadata was queried: {hits}"
        assert proc.returncode == 1, proc.stderr[-2000:]
        # Fails closed — wherever the missing credentials surface first (MCP
        # server start or the Bedrock call). The zero-hit assertion above is
        # what proves no process fell through to IMDS.
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        assert out["status"] == "error", out
        # It must have got as far as resolving credentials: an earlier exit
        # (validation, session, credential-source check) would make zero
        # IMDS hits trivially true.
        assert out.get("phase") not in ("validation", "setup"), out
    finally:
        srv.shutdown()
        shutil.rmtree(home, ignore_errors=True)

if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-xvs", "-p", "no:cacheprovider"]))
