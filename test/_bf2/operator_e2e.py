# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The operator end-to-end harness (Backfill v2; sidecar, E tier).

``operator_env`` drives the backfill the way an operator's shell does, with
this tree's binaries as separate processes and nothing in-process but reads:

* ``bin/neptune-memory-backfill`` verbs (``record-answers``, ``register``,
  ``pin``, ``step``, ``status``, ``settle``) run as subprocesses from an
  operator run directory whose ``neptune-memory-state/session-id`` was written
  by ``session_identity.write_session_file(mint_session_id())`` -- the call
  ``bin/setup`` and the KiroCrew MCP shim make before an agent shell runs.
  The shard plays the launcher; the verbs read the file as they always do;
* this tree's ``bin/worker-supervisor`` (started in the foreground on the
  test's own HOME, so its lock and dispatch directory are private:
  ``dispatch._dispatch_root`` keys on ``$HOME`` and the endpoint), which claims,
  mints run sessions and launches ``bin/worker-loop``, whose executor branch
  runs ``neptune-memory-backfill exec --task`` and the
  ``bin/neptune-memory-fetch`` child;
* FX-REPO-LOCAL registered through ``register --adapter code --root
  github.com/<owner>/<repo> --remote ssh://git@github.com/<owner>/<repo>.git``:
  the shipped command for an ssh remote. A test has no GitHub sign-in and the
  fetcher refuses a ``file:`` remote (R39), so ``build`` puts a small ``ssh``
  stand-in (``SSH_SHIM``) first on PATH. It serves only ``git-upload-pack`` of
  that repository's path on ``github.com``, from the fixture's bare repo, and
  logs each call. The fetcher, its URL rules and its git environment are the
  shipped ones;
* the stub construer, selected by ``NM_CONSTRUER=stub:fixed`` (honoured on a
  local endpoint only), counted through ``NM_CONSTRUER_LOG``; or, on the
  opt-in leg, Bedrock from the app ``config.json`` under ``$HOME``;
* real S3 (``NEPTUNE_MEMORY_S3_BUCKET``, the shard role's bucket): no double.

Every subprocess's argv, exit code, wall time and output are kept for the
shard log (``E2E-STEP`` lines).
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from _bf2 import repo_fixture, scope as S
from neptune_memory import vocab as V

ROOT = Path(__file__).resolve().parents[2]
BIN = ROOT / "bin"
#: The fixture repository's invented GitHub name, its root id and ssh remote.
REPO = "bf2-example/bf2e2e"
ROOT_ID = f"github.com/{REPO}"
REMOTE = f"ssh://git@github.com/{REPO}.git"

#: The ``ssh`` stand-in for the code host. It plays GitHub's sshd and nothing
#: else: it serves exactly ``git-upload-pack '/<owner>/<repo>.git'`` for host
#: ``github.com`` from ``<root>/<owner>/<repo>.git`` and refuses anything else
#: with exit 255, the way ssh reports a refused connection. ``root`` and ``log``
#: come from ``ssh-git-host.json`` beside the PATH entry that invoked it
#: (argv[0], not its resolved target), never from the environment:
#: ``worker-supervisor --ensure-running`` forks with an env allowlist. Each call
#: is appended to ``log`` (JSON lines) so a test can show the remote was used.
SSH_SHIM = r'''
import json, os, re, shlex, sys

HOST = "github.com"
_PATH_RE = re.compile(r"/[A-Za-z0-9][A-Za-z0-9._-]{0,38}/[A-Za-z0-9._-]{1,100}\.git")
_WITH_VALUE = {"-o", "-p", "-l", "-i", "-F", "-J"}


def _config():
    here = os.path.dirname(os.path.abspath(sys.argv[0]))
    try:
        with open(os.path.join(here, "ssh-git-host.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _log(entry):
    path = _config().get("log")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, sort_keys=True) + "\n")


def _refuse(why, argv):
    _log({"ok": False, "why": why, "argv": argv})
    print(f"ssh-git-host: {why}", file=sys.stderr)
    sys.exit(255)


def main(argv):
    i = 0
    while i < len(argv) and argv[i].startswith("-"):
        i += 2 if argv[i] in _WITH_VALUE and i + 1 < len(argv) else 1
    if i >= len(argv):
        _refuse("no host", argv)
    host, rest = argv[i].split("@", 1)[-1], argv[i + 1:]
    if host != HOST:
        _refuse(f"unknown host {host!r}", argv)
    words = shlex.split(" ".join(rest))
    if len(words) != 2 or words[0] != "git-upload-pack":
        _refuse("only git-upload-pack is served", argv)
    path = words[1]
    if not path.startswith("/"):
        path = "/" + path
    if not _PATH_RE.fullmatch(path):
        _refuse(f"no such repository path {path!r}", argv)
    serve = _config().get("root")
    if not serve:
        _refuse("no ssh-git-host.json beside this PATH entry", argv)
    repo = os.path.join(serve, path.lstrip("/"))
    if not os.path.isdir(repo):
        _refuse(f"no repository for {path!r}", argv)
    _log({"ok": True, "host": host, "path": path,
          "protocol": os.environ.get("GIT_PROTOCOL", "")})
    os.execvp("git", ["git", "upload-pack", repo])


main(sys.argv[1:])
'''

#: The owner's words for the answers the operator records (structural; they
#: name no behaviour under test).
START = {"answer": "yes",
         "human_statement": "Yes, start the backfill of this project's repository."}
READER = {"answer": "yes",
          "human_statement": "Yes, read the repository the standard NeptuneMemory way."}


@dataclass
class Step:
    argv: List[str]
    code: int
    seconds: float
    out: str
    err: str


@dataclass
class OperatorEnv:
    scope: object
    tmp: Path
    repo: object
    run_dir: Path
    session: str
    env: dict
    project_key: str
    construer_log: Path
    ssh_log: Path
    steps: List[Step] = field(default_factory=list)
    supervisor: Optional[subprocess.Popen] = None
    supervisor_log: Optional[Path] = None

    # -- the operator's commands ---------------------------------------------

    @property
    def scope_short(self) -> str:
        return self.scope.id.rsplit("/", 1)[-1]

    def run(self, argv, timeout=300) -> Step:
        t0 = time.time()
        p = subprocess.run(argv, cwd=str(self.run_dir), env=self.env, capture_output=True,
                           text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        st = Step(list(argv), p.returncode, time.time() - t0, p.stdout, p.stderr)
        self.steps.append(st)
        shown = " ".join(a if "/" not in a else Path(a).name for a in argv[1:])
        print(f"E2E-STEP rc={st.code} s={st.seconds:.1f} {shown} :: {st.out.strip()[-300:]!r}",
              flush=True)
        return st

    def cli(self, verb, *args, timeout=300) -> Step:
        return self.run([sys.executable, str(BIN / "neptune-memory-backfill"), verb,
                         "--scope", self.scope_short, *args], timeout=timeout)

    def answer_file(self, name: str, doc: dict) -> str:
        path = self.tmp / f"{name}.json"
        path.write_text(json.dumps(doc))
        return str(path)

    def status_json(self) -> dict:
        st = self.cli("status", "--json")
        try:
            return dict(json.loads(st.out.strip().splitlines()[-1]), _exit=st.code)
        except (ValueError, IndexError):
            return {"_exit": st.code, "_raw": st.out}

    # -- the supervisor --------------------------------------------------------

    def start_supervisor(self, *, ensure_running=False) -> None:
        """This tree's supervisor on the test HOME. Foreground (the stub leg:
        the env reaches the workers) or ``--ensure-running`` (the opt-in leg:
        the forked supervisor gets only ``FORK_ENV_KEYS``, as from cron)."""
        from neptune_memory import dispatch
        argv = [sys.executable, "-u", str(BIN / "worker-supervisor"), "--allow-local",
                "--worker-mode", "strands", "--max-workers", "2"]
        self.supervisor_log = self.tmp / "supervisor.out"
        if ensure_running:
            self.run(argv + ["--ensure-running"], timeout=120)
        else:
            log = open(self.supervisor_log, "w")
            self.supervisor = subprocess.Popen(argv, cwd=str(self.run_dir), env=self.env,
                                               stdout=log, stderr=subprocess.STDOUT,
                                               stdin=subprocess.DEVNULL,
                                               start_new_session=True)
            self.scope.register_pgid(self.supervisor.pid)
        deadline = time.time() + 60
        while time.time() < deadline:
            if dispatch.supervisor_running():
                pid = self.supervisor_pid()
                if pid and ensure_running:
                    self.scope.register_pgid(pid)
                print(f"E2E-STEP supervisor up pid={pid}", flush=True)
                return
            if self.supervisor is not None and self.supervisor.poll() is not None:
                break
            time.sleep(0.5)
        raise AssertionError("the supervisor did not take its lock:\n" + self.supervisor_tail())

    def supervisor_pid(self) -> Optional[int]:
        from neptune_memory.dispatch import _dispatch_root
        try:
            return int(json.loads((_dispatch_root() / "supervisor.meta").read_text())["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def stop_supervisor(self) -> None:
        """SIGTERM, then SIGKILL of its process group after 30 s."""
        from neptune_memory import dispatch
        pid = self.supervisor.pid if self.supervisor is not None else self.supervisor_pid()
        if not pid:
            return
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return
        deadline = time.time() + 30
        while time.time() < deadline and dispatch.supervisor_running():
            time.sleep(0.5)
        if dispatch.supervisor_running():
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
        if self.supervisor is not None:
            try:
                self.supervisor.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        print(f"E2E-STEP supervisor stopped pid={pid}", flush=True)

    def supervisor_tail(self, n=60) -> str:
        if self.supervisor_log and self.supervisor_log.exists():
            return "\n".join(self.supervisor_log.read_text(errors="replace").splitlines()[-n:])
        return "(no supervisor output)"

    # -- reads -----------------------------------------------------------------

    def tasks(self) -> list:
        """(id, title, status) of every backfill-v2 task in a run of this project."""
        return S._q(
            f"MATCH (r)-[:`{V.MEMORY_CONTEXT_SCOPE}`]->(p {{id: $p}}) "
            f"MATCH (t:`{V.MEMORY_TASK}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(r) "
            f"WHERE t.`{V.DCTERMS_TITLE}` STARTS WITH 'backfill-v2 ' "
            f"OPTIONAL MATCH (t)-[:`{V.MEMORY_STATUS}`]->(s) "
            f"RETURN t.id AS id, t.`{V.DCTERMS_TITLE}` AS title, s.id AS status, "
            f"r.`{V.RDFS_LABEL}` AS run, t.`{V.MEMORY_OUTCOME}` AS outcome LIMIT 50",
            {"p": self.scope.id})

    def construer_units(self) -> list:
        """Unit keys the stub construer was asked to construe, one per unit per
        call (each log line's ``batch_units`` is the batch's key list)."""
        if not self.construer_log.exists():
            return []
        return [k for ln in self.construer_log.read_text().splitlines() if ln.strip()
                for k in (json.loads(ln).get("batch_units") or [])]

    def construer_calls(self) -> int:
        if not self.construer_log.exists():
            return 0
        return len([ln for ln in self.construer_log.read_text().splitlines() if ln.strip()])

    def ssh_calls(self) -> list:
        if not self.ssh_log.exists():
            return []
        return [json.loads(ln) for ln in self.ssh_log.read_text().splitlines() if ln.strip()]

    def worker_logs(self) -> str:
        """Tails of every worker run dir's output.log / crash.log (diagnostics)."""
        root = Path(self.env["HOME"]) / ".local" / "share" / "neptune-memory" / "runs"
        out = []
        for f in sorted(root.rglob("*.log")) if root.is_dir() else []:
            if f.name in ("output.log", "crash.log"):
                lines = f.read_text(errors="replace").splitlines()[-25:]
                out.append(f"== {f.relative_to(root)}\n" + "\n".join(lines))
        return "\n".join(out) or "(no worker run dirs)"

    def diagnostics(self) -> str:
        return (f"tasks: {json.dumps(self.tasks(), default=str)}\n--- supervisor\n"
                f"{self.supervisor_tail()}\n--- workers\n{self.worker_logs()}")

    def wait_done(self, run_label_suffix: str, timeout: float) -> float:
        """Poll until every task of the run whose label ends with the key is
        done; fail at once on a blocked or failed task. Returns seconds."""
        t0 = time.time()
        while time.time() - t0 < timeout:
            mine = [t for t in self.tasks() if str(t.get("run") or "").endswith(run_label_suffix)]
            bad = [t for t in mine if t.get("status") in (V.STATUS_BLOCKED, V.STATUS_FAILED)]
            if bad:
                raise AssertionError(f"a task stopped: {bad}\n{self.diagnostics()}")
            if mine and all(t.get("status") == V.STATUS_DONE for t in mine):
                return time.time() - t0
            time.sleep(3)
        raise AssertionError(f"run {run_label_suffix} not done in {timeout:.0f} s\n"
                             f"{self.diagnostics()}")


def build(scope, tmp: Path, *, construer: str = "stub") -> OperatorEnv:
    """Everything an operator's computer has before the first command."""
    from neptune_memory import session_identity as si
    repo = repo_fixture.build(tmp / "fx")
    serve = tmp / "git-host"
    (serve / REPO).parent.mkdir(parents=True)
    os.symlink(repo.bare, serve / f"{REPO}.git")
    shim = tmp / "path-bin"
    shim.mkdir()
    (shim / "ssh").write_text(f"#!{sys.executable}\n" + SSH_SHIM)
    (shim / "ssh").chmod(0o755)
    run_dir = tmp / "operator"
    run_dir.mkdir()
    session = si.to_iri(si.mint_session_id())
    si.write_session_file(run_dir, session)
    env = {k: v for k, v in os.environ.items()
           if k not in ("NEPTUNE_TASK_ID", "NEPTUNE_DISPATCH_GEN", "NM_CONSTRUER",
                        "NM_CONSTRUER_LOG", "KIROCREW_HOME", "NM_KIROCREW_DATA_DIR",
                        "NEPTUNE_MEMORY_SUPERVISOR_LOG", "_NEPTUNE_MEMORY_REEXEC")}
    construer_log = tmp / "construer.jsonl"
    ssh_log = tmp / "ssh.jsonl"
    (shim / "ssh-git-host.json").write_text(json.dumps({"root": str(serve), "log": str(ssh_log)}))
    env.update({"PATH": f"{shim}{os.pathsep}{env.get('PATH', '')}", "PYTHONUNBUFFERED": "1"})
    if construer == "stub":
        env.update({"NM_CONSTRUER": "stub:fixed", "NM_CONSTRUER_LOG": str(construer_log)})
    return OperatorEnv(scope=scope, tmp=tmp, repo=repo, run_dir=run_dir, session=session,
                       env=env, project_key=f"bf2-e2e-{uuid.uuid4().hex[:6]}",
                       construer_log=construer_log, ssh_log=ssh_log)


def s3_exists(uri: str) -> bool:
    """A real HEAD of an ``s3://`` object (disposable_scope's record check)."""
    from neptune_memory import graph as G
    bucket, key = uri[len("s3://"):].split("/", 1)
    try:
        G._s3_client().head_object(Bucket=bucket, Key=key)
        return True
    except Exception:  # noqa: BLE001 — any miss is a finding for the check
        return False
