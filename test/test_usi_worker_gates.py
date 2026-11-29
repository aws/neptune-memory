#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""USI worker gates on a real kiro-cli V2 anonymous worker (Fargate only).

features/unified-session-identity-tests.md, Phase 2 merge gates:
  T-SESS-01  the task's linked Sessions == the session files of its run dirs
             (one worker process: exactly one; retry: one per process)
  T-SESS-02  that Session has Episodes and Interactions (real tool calls)
  T-SESS-03  tooltrap JSONL is keyed by the Session's s-{hex} (file name and
             every entry), with pre+post entries
  T-SESS-04  every server EMF record carrying a session names that Session
  T-SESS-07  the session file existed before the first tool call
  T-SESS-10  ToolActions (>= 2) hang off an Episode on that Session

No mocks: the Fargate Neptune sidecar, the real bin/worker-loop, kiro-cli V2
(``kiro-v2`` backend passes --agent-engine v2) and the real hooks. Pass
criteria are side effects only (files, graph nodes), never the reply
(Engine Dimension rule 3). conftest gives each test a throwaway HOME; the
worker inherits it, so run dirs, telemetry and tool-events land there.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import worker_contract as wc  # noqa: E402  (refuses a non-local graph)

from neptune_memory.vocab import (  # noqa: E402
    DCTERMS_CREATED, DCTERMS_DESC, DCTERMS_IS_PART_OF, DCTERMS_TITLE,
    MEMORY_EPISODE, MEMORY_INTERACTION, MEMORY_SEQ, MEMORY_SESSION,
    MEMORY_TOOL_ACTION)

BACKEND = "kiro-v2"   # USI merge gates run on V2
_HEX = re.compile(r"^s-[0-9a-f]{12}$")


def _q(cypher, params=None):
    return wc._q(cypher, params)


def _nm_share(home: Path) -> Path:
    return home / ".local" / "share" / "neptune-memory"


#: The end the stop hook gives a tool-event file it claims before it reads it:
#: <stem>.claimed-<pid>-<ns>.jsonl (hooks/tooltrap_stage._claim).
_CLAIMED = re.compile(r"\.claimed-\d+-\d+(?=\.jsonl)")
#: Where the stop hook moves the files of a turn it failed to stage
#: (hooks/tooltrap_stage.quarantine_tooltrap_files), renamed with a time and
#: pid suffix.
_QUARANTINE = ".failed"


def _trap_key(name: str) -> str:
    """A tool-event file's name as tooltrap.py wrote it: without the claim
    suffix, or anything after .jsonl."""
    return _CLAIMED.sub("", name).split(".jsonl", 1)[0] + ".jsonl"


class _TooltrapSnapshot:
    """Copy tool-events JSONL while the worker runs: the stop hook deletes
    each file once it has staged it into ToolActions (consume_tooltrap_files),
    so the files only exist during the turn."""

    def __init__(self, root: Path):
        self.root = root
        self.files: dict[str, str] = {}
        self.first_seen: dict[str, float] = {}
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self._stop.is_set():
            if self.root.is_dir():
                # *.jsonl* also catches the stop hook's claimed file.
                for p in self.root.rglob("*.jsonl*"):
                    if _QUARANTINE in p.parts:
                        continue  # a failed staging's copy, checked on its own
                    try:
                        data = p.read_text(errors="replace")
                    except OSError:
                        continue
                    key = _trap_key(p.name)
                    self.first_seen.setdefault(key, time.time())
                    if len(data) >= len(self.files.get(key, "")):
                        self.files[key] = data
            self._stop.wait(0.05)

    def __enter__(self):
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._t.join(timeout=5)


def _task(marker: str, fail: bool = False) -> str:
    from neptune_memory.server import ScopeCreate, TaskCreate
    scope = json.loads(ScopeCreate(name=f"usi-gates-{marker}", kind="feature"))
    final = (f'2. Call TaskGet on this task. If its outcome contains "first attempt", '
             f'call TaskUpdate on this task with status "done" and outcome '
             f'"usi {marker}". Otherwise call TaskUpdate on this task with status '
             f'"failed" and outcome "usi {marker} first attempt".' if fail else
             f'2. Call TaskUpdate on this task with status "done" and outcome '
             f'"usi {marker}".')
    desc = (f"USI gate check {marker}. Do exactly these steps and nothing else:\n"
            f'1. Call the GraphSearch tool once with query "{marker}".\n'
            f"{final}\nThen reply with the single word DONE.")
    t = json.loads(TaskCreate(title=f"usi gates {marker}", description=desc,
                              scope_id=scope["id"].split("/")[-1]))
    return t["id"]


def _claim(task_iri: str) -> str:
    """Claim as the supervisor does; return the run session it linked."""
    from neptune_memory.server import Claim
    from neptune_memory import session_identity as si
    res = json.loads(Claim(task_id=task_iri))
    assert not res.get("error") and res.get("session_id"), f"Claim: {res}"
    return si.to_iri(si.short_id(res["session_id"]))


#: Each worker run of the retry test: it makes two runs, and both must end
#: inside the hang watchdog's 900 s (NM_TEST_HANG_TIMEOUT) so a stalled run
#: fails its own assertion with the worker's output (wc.run_bounded) instead
#: of the watchdog killing the process with no report. A normal run takes
#: 15-60 s.
RETRY_RUN_TIMEOUT = min(wc.RUN_TIMEOUT, 400)


def _run(task_iri: str, session: str, timeout: int = wc.RUN_TIMEOUT) -> subprocess.CompletedProcess:
    env = {**os.environ, "NM_WORKER_COMMAND": BACKEND,
           "NEPTUNE_MEMORY_EPISODE_STORAGE": "both",
           "PYTHONPATH": str(wc.PROJECT_DIR)}
    env.pop("NEPTUNE_MEMORY_AGENT_NAME", None)
    env.pop("NEPTUNE_MEMORY_TOOL_EVENTS_DIR", None)   # default: under HOME
    env.pop("NEPTUNE_MEMORY_TELEMETRY_DIR", None)
    env.setdefault("XDG_DATA_HOME", os.environ.get(
        "NM_TEST_REAL_XDG_DATA_HOME", os.path.expanduser("~/.local/share")))
    cmd = [sys.executable, str(wc.PROJECT_DIR / "bin" / "worker-loop"),
           "--task", task_iri, "--session", session,
           "--cli-options=--trust-all-tools"]
    return wc.run_bounded(cmd, env=env, timeout=timeout, cwd=str(wc.PROJECT_DIR))


def _tail(proc, task_iri):
    out = f"\n--- stdout ---\n{proc.stdout[-3000:]}\n--- stderr ---\n{proc.stderr[-3000:]}"
    for d in wc._run_dirs_for(task_iri):
        try:
            out += f"\n--- {d.name}/output.log ---\n" + \
                (d / "output.log").read_text(errors="replace")[-4000:]
        except OSError:
            pass
    return out


def _linked_sessions(task_iri: str) -> set[str]:
    rows = _q(f"MATCH (s:`{MEMORY_SESSION}`)-[:`{DCTERMS_IS_PART_OF}`]->(t {{id: $t}}) "
              f"RETURN s.id AS id", {"t": task_iri})
    return {r["id"].rsplit("/", 1)[-1] for r in rows}


def _run_dir_sessions(task_iri: str) -> dict[str, Path]:
    """{short session id: run dir} from every live and archived run dir."""
    from neptune_memory import session_identity as si
    out = {}
    for d in wc._run_dirs_for(task_iri):
        sid = si.read_session_id(d)
        assert sid, f"run dir {d} has no valid session file"
        out[sid] = d
    return out


def _iso(ts) -> float:
    s = str(ts).replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def test_usi_worker_gates_single_run():
    home = Path.home()
    marker = f"usi-{secrets.token_hex(4)}"
    task_iri = _task(marker)
    session = _claim(task_iri)
    sid = session.rsplit("/", 1)[-1]
    t0 = time.time()
    with _TooltrapSnapshot(_nm_share(home) / "tool-events") as trap:
        proc = _run(task_iri, session)
    tail = _tail(proc, task_iri)
    print(f"[usi-gates] worker-loop rc={proc.returncode} in {time.time() - t0:.0f}s")
    assert proc.returncode == 0, f"worker-loop rc={proc.returncode}{tail}"
    from neptune_memory.server import TaskGet
    task = json.loads(TaskGet(task_id=task_iri)).get("task") or {}
    assert task.get("status") == "done", f"task status {task.get('status')!r}{tail}"

    # T-SESS-01: linked sessions == run-dir session files (one process).
    linked = _linked_sessions(task_iri)
    runs = _run_dir_sessions(task_iri)
    assert len(runs) == 1, f"T-SESS-01 expected one run dir, got {runs}"
    assert linked == set(runs) == {sid}, \
        f"T-SESS-01 linked {linked} != run dirs {set(runs)} (claimed {sid}){tail}"
    assert _HEX.match(sid), f"T-SESS-01 session id {sid}"
    sess_iri = next(r["id"] for r in _q(
        f"MATCH (s:`{MEMORY_SESSION}`)-[:`{DCTERMS_IS_PART_OF}`]->(t {{id: $t}}) "
        f"RETURN s.id AS id", {"t": task_iri}))

    # T-SESS-02: Episodes and Interactions on that Session, with content.
    eps = _q(f"MATCH (e:`{MEMORY_EPISODE}`)-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $s}}) "
             f"RETURN e.`{DCTERMS_DESC}` AS d", {"s": sess_iri})
    ints = _q(f"MATCH (i:`{MEMORY_INTERACTION}`)-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $s}}) "
              f"RETURN i.`{MEMORY_SEQ}` AS seq, i.`{DCTERMS_CREATED}` AS created",
              {"s": sess_iri})
    assert eps and ints, f"T-SESS-02 episodes={len(eps)} interactions={len(ints)}{tail}"
    task_short = task_iri.rsplit("/", 1)[-1]
    assert any(task_short in (e.get("d") or "") for e in eps), \
        f"T-SESS-02 no Episode carries the task prompt: {[(e.get('d') or '')[:80] for e in eps]}"
    assert any(int(i.get("seq") or 0) > 0 for i in ints), f"T-SESS-02 no seq>0: {ints}"

    # T-SESS-03: tooltrap keyed by the Session (file name and every entry).
    # The stop hook consumes each file once staged, so polling can miss it
    # (race-free form, as T-SESS-11): staged ToolActions (checked under
    # T-SESS-10) prove files keyed *_{sid}.jsonl existed, since staging globs
    # that name (4d); a file keyed by any other id is never consumed by this
    # session's hook, so none may remain; every name and entry seen must
    # carry sid.
    share = _nm_share(home) / "tool-events"
    found = list(share.rglob("*.jsonl*")) if share.is_dir() else []
    quarantined = [p.name for p in found if _QUARANTINE in p.parts]
    assert not quarantined, (f"T-SESS-03 the stop hook failed to stage this turn's tool "
                             f"events and quarantined them: {quarantined}{tail}")
    left = [p.name for p in found if _QUARANTINE not in p.parts]
    assert all(_trap_key(n).endswith(f"_{sid}.jsonl") for n in left), \
        f"T-SESS-03 tooltrap files keyed by another session remain: {left}"
    for name in trap.files:
        assert name.endswith(f"_{sid}.jsonl"), f"T-SESS-03 tooltrap file {name} not keyed by {sid}"
    entries = [json.loads(line) for data in trap.files.values()
               for line in data.splitlines() if line.strip()]
    for e in entries:
        assert e.get("tool") and e.get("event") and e.get("session") == sid, \
            f"T-SESS-03 entry {e}"
    if len(entries) >= 2:
        events = {str(e["event"]).lower() for e in entries}
        assert events >= {"pretooluse", "posttooluse"}, f"T-SESS-03 events {sorted(events)}"
    print(f"[usi-gates] T-SESS-03: {len(trap.files)} tooltrap file(s) seen, "
          f"{len(entries)} entries, {len(left)} left on disk")

    # T-SESS-04: every server EMF record that names a session names this one.
    recs = []
    for p in (_nm_share(home) / "telemetry").rglob("*.jsonl"):
        for line in p.read_text(errors="replace").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if (r.get("Component") == "server" and r.get("Tool")
                    and (r.get("_aws") or {}).get("Timestamp", 0) / 1000 >= t0 - 1):
                recs.append(r)
    # This test process calls server tools in-process (TaskGet above). It
    # runs in a dir bin/setup may have given a session (the repo root on
    # Fargate), so its own records carry that id; they are not the worker's.
    from neptune_memory.graph import _get_session_id
    own = (_get_session_id() or "").rsplit("/", 1)[-1]
    assert own != sid, f"T-SESS-04 the test process shares the worker's session {sid}"
    named = [r for r in recs if r.get("session_id") not in (None, "", "unknown", own)]
    worker_recs = [r for r in named if r.get("Tool") in ("GraphSearch", "TaskUpdate")]
    assert worker_recs, f"T-SESS-04 no server EMF for the worker's tool calls: " \
        f"{sorted({(r.get('Tool'), r.get('session_id')) for r in recs})}"
    bad = sorted({(r["Tool"], r["session_id"]) for r in named if r["session_id"] != sid})
    assert not bad, f"T-SESS-04 EMF session ids other than {sid}: {bad}"

    # T-SESS-07: the session file existed before the first tool call.
    run_dir = runs[sid]
    f = run_dir / "neptune-memory-state" / "session-id"
    mtime = f.stat().st_mtime
    first_int = min(_iso(i["created"]) for i in ints if i.get("created"))
    assert mtime <= first_int, \
        f"T-SESS-07 session file mtime {mtime} after first Interaction {first_int}"
    trap_ts = [int(e["ts"]) / 1000 for e in entries if isinstance(e.get("ts"), (int, float))]
    if trap_ts:
        assert mtime <= min(trap_ts), \
            f"T-SESS-07 session file mtime {mtime} after the first tooltrap event {min(trap_ts)}"

    # T-SESS-10: ToolAction round trip onto the canonical Session.
    tas = _q(f"MATCH (a:`{MEMORY_TOOL_ACTION}`)-[:`{DCTERMS_IS_PART_OF}`]->"
             f"(e:`{MEMORY_EPISODE}`)-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $s}}) "
             f"RETURN a.`{DCTERMS_TITLE}` AS t", {"s": sess_iri})
    names = [r.get("t") or "" for r in tas]
    assert len(tas) >= 2, f"T-SESS-10 ToolActions {names}{tail}"
    for want in ("GraphSearch", "TaskUpdate"):
        assert any(want in n for n in names), f"T-SESS-10 no {want} ToolAction: {names}"


def test_usi_worker_gates_retry_two_processes():
    """T-SESS-01 retry case: a failed first run, reset to backlog, second run
    completes. The linked sessions equal the two run dirs' session ids."""
    from neptune_memory.server import TaskUpdate, TaskGet
    marker = f"usi-r-{secrets.token_hex(4)}"
    task_iri = _task(marker, fail=True)
    s1 = _claim(task_iri)
    p1 = _run(task_iri, s1, timeout=RETRY_RUN_TIMEOUT)
    st = (json.loads(TaskGet(task_id=task_iri)).get("task") or {}).get("status")
    assert st == "failed", f"first run left status {st!r}{_tail(p1, task_iri)}"
    # Retry (failed -> backlog), then a second Claim mints a new run session.
    r = json.loads(TaskUpdate(task_id=task_iri, status="backlog",
                              outcome=f"usi {marker} first attempt"))
    assert not r.get("error"), f"reset to backlog: {r}"
    s2 = _claim(task_iri)
    p2 = _run(task_iri, s2, timeout=RETRY_RUN_TIMEOUT)
    st = (json.loads(TaskGet(task_id=task_iri)).get("task") or {}).get("status")
    assert st == "done", f"second run left status {st!r}{_tail(p2, task_iri)}"
    linked = _linked_sessions(task_iri)
    runs = set(_run_dir_sessions(task_iri))
    want = {s1.rsplit("/", 1)[-1], s2.rsplit("/", 1)[-1]}
    assert len(runs) == 2 and runs == want, f"run dir sessions {runs}, claimed {want}"
    assert linked == runs, f"T-SESS-01 retry: linked {linked} != run dirs {runs}"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-xvs", "-p", "no:cacheprovider"]))
