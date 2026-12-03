# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run one ``nmcore`` function (the KiroCrew app's library) in a subprocess.

The control center reuses the KiroCrew app's MCP catalog, its MCP probe and its
doctor instead of copying them — but never imports ``nmcore`` into its own
process:

* ``nmcore`` reads ``NM_KIROCREW_DATA_DIR`` / ``KIROCREW_HOME`` at call time and
  writes its log (and lock files) under that data dir. In-process, a stray
  call would write under the real ``~/.kiro/crew``; in a child we choose the
  data dir explicitly, defaulting to a private dir under ``state_dir``.
* ``nmcore.doctor`` calls back into the control center's doctor (its
  ``control_center`` row). Running it in a child with ``control_center=False``
  is what keeps the two doctors from recursing.
* A hung probe or a broken ``nmcore`` costs one bounded child, never this CLI.

The child is ``python -I -c <code>`` (isolated: no ``PYTHON*`` env, no user
site, no cwd on ``sys.path``) started in a private EMPTY temp dir, and the code
puts ``<checkout>/integrations/kirocrew`` on ``sys.path`` explicitly — so
nothing in the caller's cwd or environment can shadow the module that runs.

Every public function is time-boxed and never raises: a failure is
``{"ok": False, "error": "..."}``.

@module neptune_memory.control.nmbridge
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from . import fsutil, paths

#: Marker that frames the child's JSON answer on stdout, so a stray print from
#: an imported module (or a server banner) can never be mistaken for it.
_MARK = "@@NMBRIDGE@@"

#: Per-call budgets (seconds). The probe has its own 8 s handshake bound inside
#: ``mcp_catalog``; doctor walks dispatch dirs and the hook store.
TIMEOUTS = {"catalog": 20.0, "resolve": 20.0, "probe_command": 30.0, "app_doctor": 60.0}

#: Placeholder in the child template for the marker literal. The template uses
#: ``%``-formatting and braces at runtime, so the marker goes in by a single
#: ``str.replace`` of this token, not by ``%``/f-string formatting.
_MARK_SLOT = "__NMBRIDGE_MARK__"

#: Child program template. Reads ``{"path", "func", "args"}`` from stdin, writes
#: ``_MARK + json`` to stdout. stdout is redirected to stderr while ``nmcore``
#: runs so only the framed answer reaches the parent. Rendered by
#: :func:`_child_source` so ``_MARK`` is the one source of truth.
_CHILD_TEMPLATE = r"""
import contextlib, json, signal, sys
def _stop(signum, frame):
    # SIGTERM from the parent's budget: unwind, so nmcore's finally blocks run
    # (the probe reaps the server it started) before this process exits.
    raise SystemExit("stopped: the caller's time budget ran out")
signal.signal(signal.SIGTERM, _stop)
req = json.loads(sys.stdin.read())
sys.path.insert(0, req["path"])
out = {"ok": False, "error": "no result"}
try:
    with contextlib.redirect_stdout(sys.stderr):
        import nmcore
        from nmcore import mcp_catalog
        func, a = req["func"], req.get("args") or {}
        if func == "catalog":
            cat = mcp_catalog.catalog()
            if a.get("with_resolved"):
                for key, rec in cat.items():
                    rec["resolved"] = mcp_catalog.resolve(key)
            out = {"ok": True, "result": cat}
        elif func == "resolve":
            out = {"ok": True, "result": mcp_catalog.resolve(a.get("key", ""))}
        elif func == "probe_command":
            out = {"ok": True, "result": mcp_catalog.probe_command(a.get("command", ""), a.get("args") or [])}
        elif func == "app_doctor":
            cfg = nmcore.load_config()
            try:
                doc = nmcore.doctor(cfg, control_center=False)
            except TypeError:
                # An nmcore older than the control_center row: nothing to recurse into.
                doc = nmcore.doctor(cfg)
            out = {"ok": True, "result": doc}
        else:
            out = {"ok": False, "error": "unknown function %r" % (func,)}
except BaseException as exc:  # the parent turns this into {ok: false}
    out = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
sys.stdout.write(__NMBRIDGE_MARK__ + json.dumps(out, default=str) + "\n")
sys.stdout.flush()
"""


def _child_source() -> str:
    """The child program with ``_MARK`` substituted (as a Python literal) once.

    Built per call, so the marker the child writes is always the one the parent
    parses for — they cannot drift apart.
    """
    if _CHILD_TEMPLATE.count(_MARK_SLOT) != 1:  # a ValueError: `_call` turns it into {ok: false}
        raise ValueError("nmbridge child template must hold the marker slot exactly once")
    return _CHILD_TEMPLATE.replace(_MARK_SLOT, repr(_MARK), 1)


def app_root() -> Path | None:
    """``<checkout>/integrations/kirocrew``, or None when this is not a checkout."""
    root = paths.checkout_root()
    if root is None:
        return None
    cand = root / "integrations" / "kirocrew"
    return cand if (cand / "nmcore" / "__init__.py").is_file() else None


def default_data_dir() -> Path:
    """Private nmcore data dir for catalog/probe calls — never ``~/.kiro/crew``."""
    return paths.state_dir() / "nmcore"


def _python() -> str:
    py = paths.venv_python(paths.checkout_root())
    return str(py) if py is not None else sys.executable


#: The ambient variables a probed server is given: what a process needs to
#: find binaries, its home and its locale — never credentials.
_PROBE_ENV_KEYS = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TERM")


def _probe_env(entry_env: dict | None) -> dict:
    """The environment for a ``probe_command`` child.

    nmcore's probe starts the server as a plain child of the bridge, so the
    server inherits the bridge child's environment: they are one boundary.
    The probed server is untrusted (we are probing it to decide what to
    approve), so the boundary gets a minimal env — the keys above when set,
    plus the entry's own ``env``. The bridge child needs nothing
    more: it runs ``python -I`` (no ``PYTHON*``) on an absolute interpreter,
    puts the nmcore path on ``sys.path`` itself, and the parent adds
    ``NM_KIROCREW_DATA_DIR`` after this, so an entry cannot redirect it.
    """
    env = {k: os.environ[k] for k in _PROBE_ENV_KEYS if os.environ.get(k)}
    for k, v in (entry_env or {}).items():
        if isinstance(k, str) and isinstance(v, str) and not k.startswith("PYTHON"):
            env[k] = v
    return env


def _call(func: str, args: dict | None = None, *, data_dir: Path | None = None,
          timeout: float | None = None, env: dict | None = None) -> dict:
    """Run *func* in the child. Never raises.

    *env* is the child's whole environment (``NM_KIROCREW_DATA_DIR`` is added);
    ``None`` means this process's, minus ``PYTHON*``."""
    root = app_root()
    if root is None:
        return {"ok": False, "error": "no integrations/kirocrew/nmcore in this checkout"}
    try:
        if data_dir is None:
            data_dir = fsutil.ensure_private_dir(default_data_dir())
        if env is None:
            env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
        else:
            env = {k: v for k, v in env.items() if not k.startswith("PYTHON")}
        env["NM_KIROCREW_DATA_DIR"] = str(data_dir)
        req = json.dumps({"path": str(root), "func": func, "args": args or {}})
        budget = TIMEOUTS.get(func, 30.0) if timeout is None else timeout
        # An empty private cwd: nothing beside the child can shadow a module.
        with tempfile.TemporaryDirectory(prefix="nmbridge-") as cwd:
            # Its own session, so a budget overrun can stop the whole tree:
            # SIGTERM first, which unwinds nmcore's own cleanup (the probe reaps
            # the server it started, in that server's own session), then SIGKILL
            # for the child's group. subprocess.run's timeout SIGKILLed the
            # direct child only, so that cleanup never ran and the probed server
            # was left running.
            with subprocess.Popen(  # noqa: S603 — argv list, no shell
                    [_python(), "-I", "-c", _child_source()], stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=cwd, env=env,
                    start_new_session=True) as proc:
                try:
                    stdout, stderr = proc.communicate(input=req, timeout=budget)
                except subprocess.TimeoutExpired:
                    _stop_child(proc)
                    return {"ok": False, "error": f"nmcore {func} timed out after {budget:.0f}s"}
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": f"cannot run nmcore {func}: {exc}"}
    for line in reversed((stdout or "").splitlines()):
        if line.startswith(_MARK):
            try:
                doc = json.loads(line[len(_MARK):])
            except ValueError:
                break
            return doc if isinstance(doc, dict) else {"ok": False, "error": "malformed answer"}
    tail = (stderr or "").strip().splitlines()[-1:] or [""]
    return {"ok": False, "error": f"nmcore {func} gave no answer (exit {proc.returncode}) {tail[0][:300]}".strip()}


#: How long a timed-out child gets after SIGTERM to run nmcore's cleanup: the
#: probe's teardown waits up to twice its 1 s bound before it kills its server.
_STOP_GRACE = 5.0


def _await_exit_unreaped(pid: int, timeout: float):
    """Wait up to *timeout* for child *pid* to exit, WITHOUT reaping it.

    ``"exited"`` (a zombie: its pid is still reserved), ``"running"`` (the
    timeout passed), or ``None`` when this platform offers neither
    ``os.waitid(..., WNOWAIT)`` (Linux) nor ``kqueue`` (macOS, whose Python
    has no ``os.waitid``). Never raises.
    """
    import time

    waitid = getattr(os, "waitid", None)
    nowait = getattr(os, "WNOWAIT", None)
    if waitid is not None and nowait is not None and hasattr(os, "P_PID"):
        deadline = time.monotonic() + timeout
        while True:
            try:
                if waitid(os.P_PID, pid, os.WEXITED | nowait | os.WNOHANG) is not None:
                    return "exited"
            except ChildProcessError:
                return None  # reaped elsewhere: nothing reserves the pid
            except OSError:
                return None
            if time.monotonic() >= deadline:
                return "running"
            time.sleep(0.05)
    import select

    if not hasattr(select, "kqueue"):
        return None
    try:
        kq = select.kqueue()
    except OSError:
        return None
    try:
        ev = select.kevent(pid, filter=select.KQ_FILTER_PROC,
                           flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT, fflags=select.KQ_NOTE_EXIT)
        try:
            # NOTE_EXIT fires on exit and leaves the zombie for our wait.
            return "exited" if kq.control([ev], 1, timeout) else "running"
        except ProcessLookupError:
            return "exited"  # already a zombie: kqueue no longer tracks it
        except OSError:
            return None
    finally:
        kq.close()


def _stop_child(proc) -> None:
    """SIGTERM *proc*, give it _STOP_GRACE to unwind, then SIGKILL its group.

    The child runs in its own session (pgid == pid), so the group kill also
    reaches anything it started without a session of its own. The child is
    reaped only AFTER the group kill: an unreaped zombie keeps its pid (the
    pgid) reserved, so killpg cannot hit a recycled, unrelated group. Where the exit cannot be awaited without reaping, the child is
    waited for (reaped) first, as before. Never raises.
    """
    try:
        proc.terminate()
    except OSError:
        pass
    state = _await_exit_unreaped(proc.pid, _STOP_GRACE) if proc.returncode is None else None
    if state is None:
        if proc.returncode is not None:
            return  # already reaped: its pid may be reused, so no group kill
        try:
            proc.wait(timeout=_STOP_GRACE)
        except (OSError, subprocess.TimeoutExpired):
            pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass  # the group is already empty, which is the good case
    try:
        proc.wait(timeout=_STOP_GRACE)
    except (OSError, subprocess.TimeoutExpired):
        pass


def catalog(*, with_resolved: bool = False) -> dict:
    """``{ok, result: {key: record}}`` — the KiroCrew app's MCP catalog.

    ``with_resolved`` adds each record's resolved absolute path (``""`` when the
    server is not installed here) from the same child, instead of one child per key.
    """
    return _call("catalog", {"with_resolved": bool(with_resolved)})


def resolve(key: str) -> dict:
    """``{ok, result: "/abs/path" | ""}`` for a catalog key."""
    return _call("resolve", {"key": str(key)})


def probe_command(command: str, args=(), *, env: dict | None = None) -> dict:
    """``{ok, result: {started, tools, error}}`` — spawn the server and list its tools.

    The server runs with a minimal environment plus *env* (the entry's own
    ``env``), never this process's credentials — see :func:`_probe_env`."""
    return _call("probe_command", {"command": str(command), "args": [str(a) for a in args]},
                 env=_probe_env(env))


def app_doctor(data_dir: Path | None = None) -> dict:
    """``{ok, result: {ok, checks}}`` — ``nmcore.doctor`` against the app's REAL data dir.

    Read-only diagnosis of the installed app; ``control_center=False`` so the
    app doctor does not call back into ours.
    """
    # Resolve the default inside a guard: this module's public functions never
    # raise, and a failing data-dir lookup is the result.
    try:
        if data_dir is None:
            from . import importers

            data_dir = importers.kirocrew_data_dir()
        data_dir = Path(data_dir)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"cannot resolve the app data dir: {type(exc).__name__}: {exc}"}
    return _call("app_doctor", data_dir=data_dir)
