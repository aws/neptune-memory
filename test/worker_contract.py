# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Anonymous-worker backend contract — one suite, run once per backend.

Every anonymous worker backend (kiro-cli V2 engine, kiro-cli V3 engine,
Strands, and later Claude) must leave the SAME evidence in the graph when
bin/worker-loop runs a task. This module states that contract once; each
backend gets a thin test_worker_contract_<backend>.py that calls
``run_contract(backend)`` and its own Fargate shard, so a failure names the
backend.

No mocks: a real graph (the Fargate Neptune sidecar, or a live graph via
NEPTUNE_GRAPH_ID + NEPTUNE_MEMORY_AWS_PROFILE), the real bin/worker-loop,
the real backend process, the real model and the real hook scripts.

The contract (graph postconditions after one worker-loop run):
  C1  worker-loop exits 0 and the task ends ``done``.
  C2  the agent did the work: the task outcome carries the run's marker.
  C3  exactly one memory:Session is dcterms:isPartOf the Task, with an id of
      the form session/s-{hex12} (the worker-minted id, USI v8 Layer 3a).
  C4  an Episode is dcterms:isPartOf that Session, and its human input is
      the worker-loop prompt for this task (it names the task id).
  C5  one ToolAction per tool call is dcterms:isPartOf that Episode, and the
      tools the task demanded (GraphSearch, TaskUpdate) are among them.
  C6  the run directory is KEPT (USI v10.2 3a, decision row 27): created
      once under <YYYY-MM-DD>/<HH>/<task>.<session-hex>/ (named by the run
      session) and never moved or removed; once worker-loop has exited its
      .alive flock is released.
  C7  backend identity: every ToolAction in the session carries the
      backend's dcterms:creator — "strands-anonymous-worker" for Strands
      (stamped by strands-worker's hook env), "worker" for kiro-cli (from
      worker-loop). A kiro-cli run cannot produce the Strands stamp, so a
      silent fallback from strands to kiro fails here.

Backend selection is exercised three ways: the
NM_WORKER_COMMAND env var (run_contract), the supervisor's --worker-mode
flag, and config.yaml supervisor.worker_command with no flag
(run_contract_via_supervisor(select=...)).
"""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Safety guard: the contract writes tasks, sessions
# and episodes, so it must never run against a real graph.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from neptune_memory.graph import _is_local_endpoint  # noqa: E402
if not _is_local_endpoint():
    raise SystemExit("FATAL: worker_contract needs a local Neptune Analytics "
                     "endpoint (NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:...)")

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from neptune_memory.vocab import (  # noqa: E402 — one source for IRIs
    MEMORY, DCTERMS as DCT, MEMORY_SESSION as SESSION_LABEL,
    MEMORY_EPISODE as EPISODE_LABEL, MEMORY_TOOL_ACTION as TOOL_ACTION_LABEL,
    DCTERMS_IS_PART_OF as IS_PART_OF)

# kiro-cli cold start on Fargate is 50-60s; a real model then makes several
# tool calls. Generous, but bounded so a hung backend fails the shard.
from _run_session import session_args  # noqa: E402  (USI 3a: claim's session)
# Below the hang watchdog's 900 s (NM_TEST_HANG_TIMEOUT), so a hung worker
# fails its own assertion with the worker's output (run_bounded) instead of
# the watchdog killing the whole test process with no report.
RUN_TIMEOUT = int(os.environ.get("NM_CONTRACT_TIMEOUT", "600"))
#: The returncode run_bounded reports for a worker it stopped at its timeout.
TIMEOUT_RC = 124


def run_bounded(cmd, *, timeout: int, **kw) -> subprocess.CompletedProcess:
    """subprocess.run(capture_output=True, text=True) that returns, rather
    than raises, when ``timeout`` passes: returncode TIMEOUT_RC and the
    output captured so far, so the caller's assertion shows it."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
    except subprocess.TimeoutExpired as e:
        def text(b):
            return b.decode(errors="replace") if isinstance(b, bytes) else (b or "")
        return subprocess.CompletedProcess(
            cmd, TIMEOUT_RC, text(e.stdout),
            text(e.stderr) + f"\n[worker_contract] stopped after {timeout}s (NM_CONTRACT_TIMEOUT)")
REQUIRED_TOOLS = ("GraphSearch", "TaskUpdate")
EXPECTED_CREATOR = {"strands": "strands-anonymous-worker",
                    "kiro": "worker", "kiro-v2": "worker", "kiro-v3": "worker"}


def _worker_root(home: Path | None = None) -> Path:
    """Anonymous run-dir root (dispatch.run_root()) under ``home`` (default
    HOME). Run dirs are <YYYY-MM-DD>/<HH>/<task>.<session-hex>/."""
    base = Path(home) if home else Path.home()
    return base / ".local" / "share" / "neptune-memory" / "runs" / "workers"


def _run_dirs(root: Path) -> list[Path]:
    """Every run dir under root's date/hour buckets (never deleted)."""
    from neptune_memory.dispatch import iter_run_dirs
    return list(iter_run_dirs(root))



def _assert_run_dirs_dead(task_iri: str, home: Path | None = None) -> None:
    """USI 3a: a refused run keeps its run dir, but nothing holds .alive
    (worker-loop exited)."""
    import fcntl
    for d in _run_dirs_for(task_iri, home):
        fd = os.open(str(d / ".alive"), os.O_RDWR | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)   # raises if still held
        finally:
            os.close(fd)

def _q(cypher: str, params: dict | None = None) -> list[dict]:
    from neptune_memory.graph import _query_read
    return _query_read(cypher, params or {})


def _short(iri: str) -> str:
    return iri.rsplit("/", 2)[-2] + "/" + iri.rsplit("/", 1)[-1]


def _make_task(marker: str, claim: bool = True) -> str:
    from neptune_memory.server import ScopeCreate, TaskCreate, Claim
    scope = json.loads(ScopeCreate(name=f"worker-contract-{marker}", kind="feature"))
    scope_id = scope["id"].split("/")[-1]
    desc = (
        f"Worker contract check {marker}. Do exactly these steps and nothing else:\n"
        f"1. Call the GraphSearch tool once with query \"{marker}\".\n"
        f"2. Call TaskUpdate on this task with status \"done\" and outcome "
        f"\"contract {marker}\".\n"
        f"Then reply with the single word DONE."
    )
    task = json.loads(TaskCreate(title=f"worker contract {marker}",
                                 description=desc, scope_id=scope_id))
    task_iri = task["id"]
    if claim:
        res = json.loads(Claim(task_id=task_iri))
        assert not res.get("error"), f"Claim failed: {res}"
    return task_iri


def _run_dirs_for(task_iri: str, home: Path | None = None) -> list[Path]:
    """This task's run dirs under ``home`` (default HOME)."""
    hits = []
    for d in _run_dirs(_worker_root(home)):
        f = d / "task"
        try:
            if f.is_file() and f.read_text().strip() == task_iri:
                hits.append(d)
        except OSError:
            continue
    return hits


def run_worker(backend: str, task_iri: str, extra_env: dict | None = None,
               timeout: int = RUN_TIMEOUT) -> subprocess.CompletedProcess:
    env = {**os.environ,
           "NM_WORKER_COMMAND": backend,
           "NEPTUNE_MEMORY_EPISODE_STORAGE": "both",
           "PYTHONPATH": str(PROJECT_DIR)}
    env.pop("NEPTUNE_MEMORY_AGENT_NAME", None)  # identity comes from the backend (C7)
    if backend.startswith("kiro"):
        # conftest gives every test a throwaway HOME; kiro-cli's login lives in
        # the REAL XDG data dir (on Fargate run-shard installs it under /root).
        env.setdefault("XDG_DATA_HOME", os.environ.get(
            "NM_TEST_REAL_XDG_DATA_HOME", os.path.expanduser("~/.local/share")))
    env.update(extra_env or {})
    cmd = [sys.executable, str(PROJECT_DIR / "bin" / "worker-loop"), "--task", task_iri,
           *session_args(task_iri)]
    if backend.startswith("kiro"):
        cmd.append("--cli-options=--trust-all-tools")
    return run_bounded(cmd, env=env, timeout=timeout, cwd=str(PROJECT_DIR))


def check_contract(backend: str, task_iri: str, marker: str,
                   proc: subprocess.CompletedProcess, home: Path | None = None) -> None:
    """``home``: the HOME the worker ran with (its run dirs live there)."""
    from neptune_memory.server import TaskGet
    tail = f"\n--- stdout ---\n{proc.stdout[-3000:]}\n--- stderr ---\n{proc.stderr[-3000:]}"
    # The backend's own output goes to {run_dir}/output.log; a crashed run is
    # kept (live/ or done/). Surface it, or a CI failure is undiagnosable.
    task_short = task_iri.rsplit("/", 1)[-1]
    for d in _run_dirs(_worker_root(home)):
        try:
            if (d / "task").read_text().strip().endswith(task_short):
                tail += f"\n--- {d.name}/output.log ---\n" + \
                    (d / "output.log").read_text(errors="replace")[-6000:]
        except OSError:
            continue

    # C1
    assert proc.returncode == 0, f"[{backend}] C1 worker-loop rc={proc.returncode}{tail}"
    task = (json.loads(TaskGet(task_id=task_iri)).get("task") or {})
    assert task.get("status") == "done", \
        f"[{backend}] C1 task status={task.get('status')!r}{tail}"

    # C2
    assert marker in (task.get("outcome") or ""), \
        f"[{backend}] C2 outcome {task.get('outcome')!r} lacks marker{tail}"

    # C3
    sessions = _q(
        f"MATCH (s:`{SESSION_LABEL}`)-[:`{IS_PART_OF}`]->(t {{id: $t}}) RETURN s.id AS id",
        {"t": task_iri})
    assert len(sessions) == 1, f"[{backend}] C3 sessions linked to task: {sessions}{tail}"
    sid = sessions[0]["id"]
    assert re.search(r"/session/s-[0-9a-f]{12}$", sid), f"[{backend}] C3 session id {sid}"

    # C4
    eps = _q(
        f"MATCH (e:`{EPISODE_LABEL}`)-[:`{IS_PART_OF}`]->(s {{id: $s}}) "
        f"RETURN e.id AS id, e.`{DCT}description` AS human",
        {"s": sid})
    assert eps, f"[{backend}] C4 no Episode in {_short(sid)}{tail}"
    task_short = task_iri.rsplit("/", 1)[-1]
    captured = [e for e in eps if task_short in (e.get("human") or "")]
    assert captured, (f"[{backend}] C4 no Episode in {_short(sid)} captured the prompt; "
                      f"human inputs: {[(e.get('human') or '')[:120] for e in eps]}")

    # C5
    tools = _q(
        f"MATCH (a:`{TOOL_ACTION_LABEL}`)-[:`{IS_PART_OF}`]->(e:`{EPISODE_LABEL}`)"
        f"-[:`{IS_PART_OF}`]->(s {{id: $s}}) "
        f"RETURN a.`{DCT}title` AS tool, a.`{DCT}creator` AS creator",
        {"s": sid})
    names = [t.get("tool") or "" for t in tools]
    for want in REQUIRED_TOOLS:
        assert any(want in n for n in names), \
            f"[{backend}] C5 no ToolAction for {want}; captured tools: {names}{tail}"

    # C7
    kind = backend.split(" ")[0]  # "strands via supervisor" -> "strands"
    want = EXPECTED_CREATOR[kind]
    creators = sorted({t.get("creator") for t in tools})
    assert creators == [want], \
        f"[{backend}] C7 ToolAction creators {creators}, expected only {want!r}{tail}"

    # C6 (USI v10.2 3a): kept, session-named under its date/hour bucket, and
    # dead (flock released) once worker-loop has exited.
    runs = _run_dirs_for(task_iri, home)
    assert runs, f"[{backend}] C6 no run dir kept for the task{tail}"
    want = sid.rsplit("/s-", 1)[-1]
    for d in runs:
        assert d.parent.parent.parent == _worker_root(home), \
            f"[{backend}] C6 run dir not under a date/hour bucket: {d}"
    assert any(d.name.split(".", 1)[1] == want for d in runs), \
        f"[{backend}] C6 no run dir named by run session {sid}: {[d.name for d in runs]}"
    _assert_run_dirs_dead(task_iri, home)


def run_contract(backend: str, extra_env: dict | None = None) -> None:
    """Run one real task through ``backend`` and assert C1-C7.

    ``extra_env`` is applied after the contract's own clean-up, to prove the
    backend ignores a hostile inherited value (e.g. another backend's
    NEPTUNE_MEMORY_AGENT_NAME)."""
    marker = f"wc-{backend}-{secrets.token_hex(4)}"
    task_iri = _make_task(marker)
    t0 = time.time()
    proc = run_worker(backend, task_iri, extra_env=extra_env)
    print(f"[{backend}] worker-loop rc={proc.returncode} in {time.time() - t0:.0f}s")
    check_contract(backend, task_iri, marker, proc)


def run_capture_failures_surfaced(backend: str = "strands") -> None:
    """Capture failures must reach the supervisor log and the metrics, not
    only output.log. Real failure: the tool-events dir cannot be created, so
    every tooltrap call drops its record (strict mode exits 1). The task
    itself still completes — capture never fails a task."""
    marker = f"wc-capfail-{secrets.token_hex(4)}"
    task_iri = _make_task(marker)
    proc = run_worker(backend, task_iri,
                      extra_env={"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": "/dev/null/no-such-dir"})
    tail = f"\n{proc.stdout[-3000:]}\n{proc.stderr[-2000:]}"
    from neptune_memory.server import TaskGet
    task = (json.loads(TaskGet(task_id=task_iri)).get("task") or {})
    assert proc.returncode == 0, f"rc={proc.returncode}{tail}"
    assert task.get("status") == "done", f"status={task.get('status')}{tail}"
    m = re.search(r"WARNING: (\d+) capture failure\(s\) for \S*" + re.escape(task_iri.rsplit("/", 1)[-1]),
                  proc.stdout)
    assert m and int(m.group(1)) >= 2, f"capture failures not surfaced{tail}"


def _procs_with(needles: set[bytes], cwds: set[str] = frozenset()) -> list[int]:
    """Live processes whose environ holds any of ``needles``, or whose cwd is
    one of ``cwds`` (a run dir: the session reaches a run's processes only
    through its state file, never their env)."""
    hits = []
    for p in Path("/proc").iterdir():
        if not p.name.isdigit() or int(p.name) == os.getpid():
            continue
        try:
            if needles & set((p / "environ").read_bytes().split(b"\0")):
                hits.append(int(p.name))
                continue
        except OSError:
            pass
        try:
            if cwds and os.path.realpath(os.readlink(p / "cwd")) in cwds:
                hits.append(int(p.name))
        except OSError:
            continue
    return hits


def run_cancel_mid_run(backend: str) -> None:
    """SIGTERM to worker-loop (what the supervisor sends on TaskCancel) while
    the backend is running: worker-loop stops within the supervisor's grace,
    the task ends blocked, and no process of the run survives — for every
    backend, since the grace and the output pump changed for all of them."""
    import signal
    marker = f"wc-cancel-{backend}-{secrets.token_hex(4)}"
    task_iri = _make_task(marker)
    env = {**os.environ, "NM_WORKER_COMMAND": backend, "NM_INTEG_MARKER": marker,
           "NEPTUNE_MEMORY_EPISODE_STORAGE": "both", "PYTHONPATH": str(PROJECT_DIR)}
    env.pop("NEPTUNE_MEMORY_AGENT_NAME", None)
    cmd = [sys.executable, str(PROJECT_DIR / "bin" / "worker-loop"), "--task", task_iri,
           *session_args(task_iri)]
    if backend.startswith("kiro"):
        cmd.append("--cli-options=--trust-all-tools")
    proc = subprocess.Popen(cmd, env=env, cwd=str(PROJECT_DIR),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    needles = {f"NM_INTEG_MARKER={marker}".encode()}
    run_cwds: set[str] = set()
    try:
        deadline = time.time() + 120
        while time.time() < deadline and not run_cwds:
            assert proc.poll() is None, f"worker-loop exited early: {proc.communicate()}"
            for d in _run_dirs_for(task_iri):
                f = d / "neptune-memory-state" / "session-id"
                if f.is_file():
                    run_cwds.add(os.path.realpath(d))
            time.sleep(0.5)
        assert run_cwds, "worker-loop never wrote the run's session file"
        time.sleep(10)   # backend started and working
        t0 = time.time()
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=120)
        elapsed = time.time() - t0
        sup = (PROJECT_DIR / "bin" / "worker-supervisor").read_text()
        grace = int(re.search(r"^WORKER_TERM_GRACE_S = (\d+)", sup, re.M).group(1))
        tail = f"\n{out[-2000:]}\n{err[-2000:]}"
        assert elapsed < grace, f"[{backend}] worker-loop took {elapsed:.0f}s (grace {grace}s){tail}"
        from neptune_memory.server import TaskGet
        status = (json.loads(TaskGet(task_id=task_iri, mode="status")).get("task") or {}).get("status")
        assert status in ("blocked", "done"), f"[{backend}] task {status}{tail}"
        left = []
        for _ in range(30):
            left = _procs_with(needles, run_cwds)
            if not left:
                break
            time.sleep(0.5)
        for pid in left:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        assert not left, f"[{backend}] processes outlived worker-loop: {left}"
        print(f"[{backend}] cancel: worker-loop stopped {elapsed:.1f}s after SIGTERM, task {status}")
    finally:
        if proc.poll() is None:
            proc.kill()


def run_unknown_backend_refused() -> None:
    """A misspelled backend must fail the task, not silently run kiro."""
    marker = f"wc-bad-{secrets.token_hex(4)}"
    task_iri = _make_task(marker)
    proc = run_worker("kiro-v9", task_iri, timeout=120)
    from neptune_memory.server import TaskGet
    task = (json.loads(TaskGet(task_id=task_iri)).get("task") or {})
    assert proc.returncode == 2, f"rc={proc.returncode} {proc.stderr[-1000:]}"
    assert task.get("status") == "failed", f"status={task.get('status')}"
    assert "kiro-v9" in (task.get("outcome") or "")
    _assert_run_dirs_dead(task_iri)


def run_contract_via_supervisor(backend: str, select: str = "flag",
                                timeout: int = RUN_TIMEOUT) -> None:
    """Submit -> real worker-supervisor (--run-once --worker-mode backend) ->
    worker-loop -> backend, then C1-C5 on the graph (no CompletedProcess for
    the worker: the supervisor launches it). Proves the supervisor hands the
    backend to worker-loop. HOME is isolated so the dispatch queue and
    config.yaml are the test's own; AWS config is pinned to the real files so
    profile credentials still resolve on a dev desktop.
    """
    import shutil
    from neptune_memory.server import TaskGet
    marker = f"wc-sup-{backend}-{secrets.token_hex(4)}"
    task_iri = _make_task(marker, claim=False)
    home = Path(tempfile.mkdtemp(prefix="nm-sup-contract-"))
    real_home = Path(os.path.expanduser("~"))
    env = {**os.environ, "HOME": str(home), "PYTHONPATH": str(PROJECT_DIR),
           "NEPTUNE_MEMORY_EPISODE_STORAGE": "both",
           "AWS_CONFIG_FILE": os.environ.get("AWS_CONFIG_FILE", str(real_home / ".aws" / "config")),
           "AWS_SHARED_CREDENTIALS_FILE": os.environ.get(
               "AWS_SHARED_CREDENTIALS_FILE", str(real_home / ".aws" / "credentials"))}
    env.pop("NM_WORKER_COMMAND", None)  # the supervisor must supply it
    env.pop("NEPTUNE_MEMORY_HOME", None)  # config.yaml comes from the test HOME
    env.pop("NEPTUNE_MEMORY_AGENT_NAME", None)  # identity comes from the backend (C7)
    try:
        sub = subprocess.run(
            [sys.executable, "-c",
             "import sys,json; from neptune_memory.server import Submit; "
             "r=json.loads(Submit(task_id=sys.argv[1])); print(json.dumps(r)); "
             "sys.exit(1 if r.get('error') else 0)", task_iri],
            env=env, capture_output=True, text=True, timeout=120, cwd=str(PROJECT_DIR))
        assert sub.returncode == 0, f"Submit failed: {sub.stdout[-1000:]} {sub.stderr[-1000:]}"
        cmd = [sys.executable, str(PROJECT_DIR / "bin" / "worker-supervisor"), "--run-once",
               "--max-workers", "1", "--worker-agent", "NeptuneMemory"]
        if select == "flag":
            cmd.append(f"--worker-mode={backend}")
        elif select == "config":
            cfg = home / ".neptune-memory" / "config.yaml"
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text(f"supervisor:\n  worker_command: {backend}\n  max_workers: 1\n")
        else:
            raise ValueError(select)
        if os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL"):
            cmd.append("--allow-local")
        sup = subprocess.run(cmd, env=env, capture_output=True, text=True,
                             timeout=300, cwd=str(PROJECT_DIR))
        diag = f"\n--- supervisor ---\n{sup.stdout[-2000:]}\n{sup.stderr[-2000:]}"
        deadline = time.time() + timeout
        # The task can reach done (the agent's TaskUpdate) before the stop
        # hook has written the Episode: wait for the launched worker to exit.
        import re as _re
        m = _re.search(r"launched worker pid=(\d+)", sup.stdout)
        assert m, f"supervisor launched no worker{diag}"
        wpid = int(m.group(1))

        def _stat(pid):
            """(state, starttime) from /proc/pid/stat, or None once gone.
            Fields after the ')' of comm: state is [0], starttime [19]."""
            try:
                rest = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
                return rest[0], rest[19]
            except (OSError, IndexError):
                return None

        first = _stat(wpid)
        # Launch-time starttime from the supervisor's own pid file, so even a
        # reuse before our first read is detected.
        for pf in home.glob(f".local/share/neptune-memory/dispatch/*/pids/*.{wpid}"):
            try:
                launched = pf.read_text().strip()
            except OSError:
                continue
            if first and launched and launched != first[1]:
                first = None   # the pid already names another process
            break
        # PID reuse: a different starttime means our worker is
        # gone and the number now names another process.
        while first and time.time() < deadline:
            cur = _stat(wpid)
            if cur is None or cur[1] != first[1] or cur[0] == "Z":
                break
            time.sleep(2)
        status = None
        while time.time() < deadline:
            status = (json.loads(TaskGet(task_id=task_iri, mode="status")).get("task") or {}).get("status")
            if status in ("done", "failed", "blocked", "superseded"):
                break
            time.sleep(5)
        # The worker runs detached from the supervisor, so its exit code is
        # not observable here. C1's rc is the SUPERVISOR's (it must exit 0);
        # task status is checked on its own.
        assert sup.returncode == 0, f"supervisor rc={sup.returncode}{diag}"
        fake = subprocess.CompletedProcess(cmd, sup.returncode,
                                           stdout=diag, stderr="")
        assert f"worker_mode={backend}" in sup.stdout + sup.stderr, f"supervisor mode{diag}"
        check_contract(f"{backend} via supervisor ({select})", task_iri, marker, fake, home=home)
    finally:
        shutil.rmtree(home, ignore_errors=True)


def run_unknown_config_backend_refused() -> None:
    """An unknown config.yaml worker_command fails the task (worker-loop) and
    stops the supervisor at startup — never a silent kiro fallback."""
    import shutil
    from neptune_memory.server import TaskGet
    home = Path(tempfile.mkdtemp(prefix="nm-badcfg-"))
    try:
        (home / ".neptune-memory").mkdir()
        (home / ".neptune-memory" / "config.yaml").write_text(
            "supervisor:\n  worker_command: strandz\n")
        real_home = Path(os.path.expanduser("~"))
        env = {**os.environ, "HOME": str(home), "PYTHONPATH": str(PROJECT_DIR),
               "AWS_CONFIG_FILE": os.environ.get("AWS_CONFIG_FILE", str(real_home / ".aws" / "config")),
               "AWS_SHARED_CREDENTIALS_FILE": os.environ.get(
                   "AWS_SHARED_CREDENTIALS_FILE", str(real_home / ".aws" / "credentials"))}
        for k in ("NM_WORKER_COMMAND", "NEPTUNE_MEMORY_HOME"):
            env.pop(k, None)
        sup = subprocess.run(
            [sys.executable, str(PROJECT_DIR / "bin" / "worker-supervisor"), "--run-once"],
            env=env, capture_output=True, text=True, timeout=120, cwd=str(PROJECT_DIR))
        assert sup.returncode == 2 and "strandz" in sup.stderr, (sup.returncode, sup.stderr[-1500:])

        task_iri = _make_task(f"wc-badcfg-{secrets.token_hex(4)}")
        proc = subprocess.run(
            [sys.executable, str(PROJECT_DIR / "bin" / "worker-loop"), "--task", task_iri,
             *session_args(task_iri)],
            env=env, capture_output=True, text=True, timeout=120, cwd=str(PROJECT_DIR))
        task = (json.loads(TaskGet(task_id=task_iri)).get("task") or {})
        assert proc.returncode == 2, f"rc={proc.returncode} {proc.stderr[-1000:]}"
        assert task.get("status") == "failed" and "strandz" in (task.get("outcome") or ""), task
        _assert_run_dirs_dead(task_iri, home)
    finally:
        shutil.rmtree(home, ignore_errors=True)
