#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""FX-STUB: a scripted worker for chaos tests (backfill v2 test plan §2.7).

Run by ``bin/worker-loop`` through the local-only override::

    NEPTUNE_WORKER_CMD="python test/_bf2/stub_worker.py --mode <mode>"

worker-loop appends the prompt as the last argument and sets
``NEPTUNE_TASK_ID``. Honoured only on a local endpoint (the override itself
is, and this script refuses otherwise).

Modes:

=============================  ==============================================
``ok``                         TaskUpdate(done), exit 0
``hang``                       sleep until killed
``exit:<n>``                   exit n, no TaskUpdate
``block:<reason>``             TaskUpdate(blocked, outcome=reason), exit 0
``transient``                  print the host's TRANSIENT envelope, exit 1
``done-then-kill-parent``      TaskUpdate(done), then SIGKILL worker-loop
``leak-pump``                  fork a grandchild holding stdout, exit 1
``exit:0-once-then-hang``      attempt 1 exits 0 without an update; later hang
``progress:<every_s>:<units>`` ``[running] k/N`` every interval, then done
``progress-then-stall:<k>``    k progress lines, then hang
``write-then-transient:<spec>`` perform the write spec, then TRANSIENT exit 1
=============================  ==============================================

``write-then-transient`` replays the **identical** write spec on every
attempt: a runner that retries the attempt therefore duplicates the writes,
and the test catches it. ``<spec>`` is a path to, or
inline JSON of, ``[{"tool": "<server tool>", "args": {...}}, ...]``.

Every action is appended to ``$NM_STUB_LOG`` (JSON lines) when set; attempt
numbers come from a per-task counter in ``$NM_STUB_STATE_DIR`` (default: a
directory next to the log, else the system temp dir).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import sys
import tempfile
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# The line kiro-cli prints for a backend error it classifies TRANSIENT, in the
# JSON-RPC envelope worker-loop's _transient_verdict_in requires.
TRANSIENT_LINE = ('Error: backend request failed (code -32000): '
                  '{"errorType":"ClientNetworkError","retryErrorType":"TRANSIENT"}')


def _local() -> bool:
    # The same predicate as faults._local() and _stub_construer._local()
    # (design §7 R28): the configured endpoint AND the cached client that
    # would send must both be local, so a local env over a team-graph client
    # still refuses.
    from neptune_memory import graph as _graph
    return _graph._is_local_endpoint() and _graph._sending_graph_is_local()


def _log(event: dict) -> None:
    path = os.environ.get("NM_STUB_LOG")
    if not path:
        return
    event = {"t": time.time(), "task": os.environ.get("NEPTUNE_TASK_ID"), **event}
    with open(path, "a") as f:
        f.write(json.dumps(event, sort_keys=True) + "\n")


def _attempt() -> int:
    """1-based attempt number for this task, persisted across invocations."""
    base = os.environ.get("NM_STUB_STATE_DIR")
    if not base:
        log = os.environ.get("NM_STUB_LOG")
        base = str(Path(log).parent / "stub-state") if log else os.path.join(tempfile.gettempdir(), "nm-stub-state")
    d = Path(base)
    d.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256((os.environ.get("NEPTUNE_TASK_ID") or "none").encode()).hexdigest()[:16]
    f = d / key
    n = int(f.read_text() or 0) + 1 if f.exists() else 1
    f.write_text(str(n))
    return n


def _tools():
    """The server tool namespace. ``NM_STUB_TOOLS_MODULE`` (local only) lets a
    unit test substitute a recording module for neptune_memory.server."""
    import importlib
    name = os.environ.get("NM_STUB_TOOLS_MODULE") or "neptune_memory.server"
    return importlib.import_module(name)


def _task_update(status: str, outcome: str) -> None:
    tid = os.environ.get("NEPTUNE_TASK_ID")
    _log({"action": "TaskUpdate", "status": status, "outcome": outcome})
    if tid:
        _tools().TaskUpdate(task_id=tid, status=status, outcome=outcome)


def _hang() -> None:
    _log({"action": "hang"})
    while True:
        time.sleep(3600)


def _load_spec(spec: str) -> list:
    text = Path(spec).read_text() if os.path.exists(spec) else spec
    calls = json.loads(text)
    if not isinstance(calls, list) or not all(isinstance(c, dict) and "tool" in c for c in calls):
        raise SystemExit(f"stub_worker: bad write spec {spec!r}")
    return calls


def run(mode: str) -> int:
    attempt = _attempt()
    _log({"action": "start", "mode": mode, "attempt": attempt})
    kind, _, arg = mode.partition(":")
    if kind == "ok":
        _task_update("done", "stub worker: ok")
        return 0
    if kind == "hang":
        _hang()
    if kind == "exit" and arg == "0-once-then-hang":
        if attempt == 1:
            _log({"action": "exit", "code": 0})
            return 0
        _hang()
    if kind == "exit":
        _log({"action": "exit", "code": int(arg)})
        return int(arg)
    if kind == "block":
        _task_update("blocked", arg or "stub worker: blocked")
        return 0
    if kind == "transient":
        print(TRANSIENT_LINE, flush=True)
        _log({"action": "transient"})
        return 1
    if kind == "done-then-kill-parent":
        _task_update("done", "stub worker: done, then killed its parent")
        os.kill(os.getppid(), signal.SIGKILL)
        return 0
    if kind == "leak-pump":
        pid = os.fork()
        if pid == 0:  # grandchild: keep the inherited stdout open
            try:
                time.sleep(float(os.environ.get("NM_STUB_LEAK_S", "600")))
            finally:
                os._exit(0)
        _log({"action": "leak-pump", "grandchild": pid})
        return 1
    if kind == "progress-then-stall":
        k = int(arg)
        for i in range(1, k + 1):
            print(f"[running] {i}/{k + 1}", flush=True)
        _hang()
    if kind == "progress":
        every, _, units = arg.partition(":")
        every_s, n = float(every), int(units)
        for i in range(1, n + 1):
            print(f"[running] {i}/{n}", flush=True)
            _log({"action": "progress", "k": i, "n": n})
            if i < n:
                time.sleep(every_s)
        _task_update("done", f"stub worker: {n} units")
        return 0
    if kind == "write-then-transient":
        tools = _tools()
        for call in _load_spec(arg):
            _log({"action": "write", "tool": call["tool"], "args": call.get("args", {}),
                  "attempt": attempt})
            getattr(tools, call["tool"])(**call.get("args", {}))
        print(TRANSIENT_LINE, flush=True)
        _log({"action": "transient"})
        return 1
    raise SystemExit(f"stub_worker: unknown mode {mode!r}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--mode", required=True)
    ap.add_argument("prompt", nargs="?", default="")
    a = ap.parse_args(argv)
    if not _local():
        print("stub_worker refused: non-local endpoint", file=sys.stderr)
        return 2
    return run(a.mode)


if __name__ == "__main__":
    sys.exit(main())
