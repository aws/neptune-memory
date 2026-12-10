# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The MCP shim satisfies the USI launcher contract without a shared session.

On USI mainline the server refuses to start unless
``{cwd}/neptune-memory-state/session-id`` exists (SessionContractViolation),
and every KiroCrew session runs its MCP server in the same gateway workspace.
The shim therefore gives each session its own run dir under the app data dir,
writes the session file there through the one writer, and execs the server in
that dir. The id comes from the KiroCrew session key when KiroCrew's identity
ladder names one, so it matches the id the capture hook derives. These tests
run the real ``session_identity`` and ``nm-run-state`` from this checkout; the
KiroCrew ladder is replaced by a fake ``kiro_crew`` package.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = APP_ROOT.parent.parent
SHIM = APP_ROOT / "bin" / "nm-kirocrew-mcp-shim"
VECTORS = REPO_ROOT / "test" / "fixtures" / "session-derivation-vectors.json"
KEYED = [v for v in json.loads(VECTORS.read_text()) if v["session_key"]]

FAKE_LADDER = '''
import os
from dataclasses import dataclass

@dataclass(frozen=True)
class OwnIdentity:
    session_key: str = ""
    source: str = "env"
    failed: bool = False

def resolve_own_identity(**_kw):
    mode = os.environ.get("FAKE_LADDER", "")
    if mode == "raise":
        raise RuntimeError("boom")
    if mode == "refuse":
        return OwnIdentity(source="pidfile", failed=True)
    return OwnIdentity(session_key=os.environ.get("FAKE_KEY", ""), source="pidfile")
'''


@pytest.fixture()
def shim():
    loader = importlib.machinery.SourceFileLoader("nm_kirocrew_mcp_shim", str(SHIM))
    spec = importlib.util.spec_from_loader("nm_kirocrew_mcp_shim", loader, origin=str(SHIM))
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = str(SHIM)
    loader.exec_module(mod)
    return mod


@pytest.fixture()
def nm_home(monkeypatch):
    """Point the shim at this checkout's session_identity and nm-run-state."""
    monkeypatch.setenv("NEPTUNE_MEMORY_HOME", str(REPO_ROOT))
    return REPO_ROOT


@pytest.fixture()
def fake_kiro_crew(tmp_path):
    pkg = tmp_path / "fakekc" / "kiro_crew"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "mcp_caller.py").write_text(FAKE_LADDER)
    return pkg.parent


def _sid(run_dir: Path) -> str:
    return (run_dir / "neptune-memory-state" / "session-id").read_text().strip()


def _pids(run_dir: Path) -> set[int]:
    return {int(p.name) for p in (run_dir / "pids").iterdir()}


# ── session key resolution ───────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _no_inherited_label(monkeypatch):
    """A label in the runner's own env would answer every key test."""
    monkeypatch.delenv("KIROCREW_SESSION_LABEL", raising=False)


def _with_ladder(monkeypatch, fake_kiro_crew, **env):
    monkeypatch.syspath_prepend(str(fake_kiro_crew))
    for name in ("kiro_crew", "kiro_crew.mcp_caller"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)


def test_key_comes_from_kirocrews_ladder(shim, monkeypatch, fake_kiro_crew):
    """The live case: KiroCrew does not put the key in our env, only in its
    pid mapping, which its own ladder reads."""
    monkeypatch.delenv("KIROCREW_SESSION_KEY", raising=False)
    _with_ladder(monkeypatch, fake_kiro_crew, FAKE_KEY="dashboard:chat-1-2")
    assert shim.resolve_session_key() == ("dashboard:chat-1-2", "pidfile")


@pytest.mark.parametrize("mode,reason", [("refuse", "refused:pidfile"),
                                         ("raise", "ladder-error")])
def test_a_refusing_or_broken_ladder_names_no_key(shim, monkeypatch, fake_kiro_crew,
                                                   mode, reason):
    """A refusal (several sessions on one process) must not fall back to the
    env var: that would name a co-tenant."""
    monkeypatch.setenv("KIROCREW_SESSION_KEY", "dashboard:stale")
    _with_ladder(monkeypatch, fake_kiro_crew, FAKE_LADDER=mode)
    assert shim.resolve_session_key() == ("", reason)


@pytest.mark.parametrize("body", [
    "raise RuntimeError('broken ladder')\n",
    "import kirocrew_missing_transitive_dependency\n",  # ModuleNotFoundError
], ids=["runtime-error", "missing-dependency"])
def test_a_kiro_crew_that_fails_to_import_names_no_key(shim, monkeypatch, tmp_path, body):
    """KiroCrew is installed but its ladder module fails to import: that is a
    broken ladder, not 'no KiroCrew', so the env var must not be used. A
    missing transitive dependency raises an ImportError subclass, so 'not
    installed' cannot be read off the import's exception type."""
    pkg = tmp_path / "brokenkc" / "kiro_crew"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "mcp_caller.py").write_text(body)
    _with_ladder(monkeypatch, pkg.parent)
    monkeypatch.setenv("KIROCREW_SESSION_KEY", "dashboard:stale")
    assert shim.resolve_session_key() == ("", "ladder-error")


def test_without_kirocrew_the_env_var_is_used(shim, monkeypatch):
    for name in ("kiro_crew", "kiro_crew.mcp_caller"):
        monkeypatch.setitem(sys.modules, name, None)  # import -> ImportError
    monkeypatch.setenv("KIROCREW_SESSION_KEY", "dashboard:chat-9-9")
    assert shim.resolve_session_key() == ("dashboard:chat-9-9", "env")
    monkeypatch.delenv("KIROCREW_SESSION_KEY")
    assert shim.resolve_session_key() == ("", "no-kirocrew")


def test_a_label_wins_over_the_ladder(shim, monkeypatch, fake_kiro_crew):
    """KiroCrew#24002: the label names the session this launch was for; the
    pid mapping names whichever session last published it."""
    _with_ladder(monkeypatch, fake_kiro_crew, FAKE_KEY="dashboard:chat-1-2",
                 KIROCREW_SESSION_LABEL="dashboard:chat-7-8")
    assert shim.resolve_session_key() == ("dashboard:chat-7-8", "label")


def test_a_label_is_used_without_kirocrews_ladder(shim, monkeypatch):
    for name in ("kiro_crew", "kiro_crew.mcp_caller"):
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setenv("KIROCREW_SESSION_LABEL", "dashboard:chat-3-4")
    assert shim.resolve_session_key() == ("dashboard:chat-3-4", "label")


@pytest.mark.parametrize("label", ["subagent:abc123", "  subagent:abc123  "])
def test_a_subagents_label_is_ignored_for_the_ladder(shim, monkeypatch, fake_kiro_crew,
                                                     label):
    """A sub-agent's turns are captured under its parent (the hook prefers
    parent_session_key), so its server must not join the sub-agent's own key."""
    _with_ladder(monkeypatch, fake_kiro_crew, FAKE_KEY="dashboard:chat-1-2",
                 KIROCREW_SESSION_LABEL=label)
    assert shim.resolve_session_key() == ("dashboard:chat-1-2", "pidfile")


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_label_falls_through_to_the_ladder(shim, monkeypatch, fake_kiro_crew, blank):
    _with_ladder(monkeypatch, fake_kiro_crew, FAKE_KEY="dashboard:chat-1-2",
                 KIROCREW_SESSION_LABEL=blank)
    assert shim.resolve_session_key() == ("dashboard:chat-1-2", "pidfile")


# ── run dir preparation ──────────────────────────────────────────────────


@pytest.mark.parametrize("vec", KEYED, ids=[v["session_key"] for v in KEYED])
def test_a_session_key_uses_the_shared_derivation(shim, nm_home, tmp_path, vec):
    """Same id as the capture hook derives, so tool calls and turns join."""
    run_dir, sid = shim.prepare_run_dir("/unused", tmp_path / "data", vec["session_key"])
    assert sid == vec["expected"]
    assert run_dir.name == vec["expected"].rsplit("/", 1)[1]
    assert _sid(run_dir) == vec["expected"]


def test_without_a_key_each_launch_gets_its_own_session(shim, nm_home, tmp_path):
    a, sa = shim.prepare_run_dir("/unused", tmp_path / "data", "")
    b, sb = shim.prepare_run_dir("/unused", tmp_path / "data", "")
    assert sa != sb and a != b
    assert _sid(a) == sa and _sid(b) == sb
    assert oct(os.stat(a).st_mode & 0o777) == "0o700"


def test_two_launches_for_one_session_share_the_dir_and_both_register(
        shim, nm_home, tmp_path, monkeypatch):
    me = os.getpid()
    first, s1 = shim.prepare_run_dir("/unused", tmp_path / "data", "dashboard:x")
    monkeypatch.setattr(shim.os, "getpid", lambda: 4_000_000)
    second, s2 = shim.prepare_run_dir("/unused", tmp_path / "data", "dashboard:x")
    assert (first, s1) == (second, s2)
    assert _pids(first) == {me, 4_000_000}


def test_a_missing_data_dir_parent_is_created(shim, nm_home, tmp_path):
    run_dir, _ = shim.prepare_run_dir("/unused", tmp_path / "a" / "b" / "data", "")
    assert run_dir.is_dir()


def test_a_group_writable_data_dir_is_accepted(shim, nm_home, tmp_path):
    """The data dir's mode is KiroCrew's; refusing it would cost every session
    its tools. Only our own run root is held to the private-dir rule."""
    data = tmp_path / "data"
    data.mkdir()
    data.chmod(0o775)
    run_dir, _ = shim.prepare_run_dir("/unused", data, "")
    assert run_dir.is_dir()


def test_a_symlinked_run_root_is_refused(shim, nm_home, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "elsewhere").mkdir()
    (data / "mcp-run").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(OSError):
        shim.prepare_run_dir("/unused", data, "")
    assert list((tmp_path / "elsewhere").iterdir()) == []


def test_install_root_defaults_to_the_servers_checkout(shim, monkeypatch, tmp_path):
    """Without NEPTUNE_MEMORY_HOME the root is resolved from the launcher's
    real path, as bin/neptune-memory-mcp does."""
    monkeypatch.delenv("NEPTUNE_MEMORY_HOME", raising=False)
    link = tmp_path / "neptune-memory-mcp"
    link.symlink_to(REPO_ROOT / "bin" / "neptune-memory-mcp")
    mod = shim._load_session_identity(str(link))
    assert Path(mod.__file__) == REPO_ROOT / "neptune_memory" / "session_identity.py"


# ── pruning ──────────────────────────────────────────────────────────────


def _dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def _run_dir(root: Path, name: str, pids, age_s: float, with_pids_dir: bool = True) -> Path:
    d = root / name
    (d / "neptune-memory-state").mkdir(parents=True)
    if with_pids_dir:
        (d / "pids").mkdir()
        for pid in pids:
            (d / "pids" / str(pid)).touch()
    t = time.time() - age_s
    for p in (d / "neptune-memory-state", d / "pids", d):
        if p.exists():
            os.utime(p, (t, t))
    return d


def test_prune_removes_only_idle_dirs_with_no_live_server(shim, tmp_path):
    root = tmp_path / "mcp-run"
    day = shim.RUN_DIR_MAX_AGE_S
    dead = _dead_pid()
    old_dead = _run_dir(root, "s-old-dead", [dead], day + 60)
    no_pids = _run_dir(root, "s-no-pids", [], day + 60, with_pids_dir=False)
    young_dead = _run_dir(root, "s-young-dead", [dead], 60)
    keep = _run_dir(root, "s-keep", [dead], day + 60)
    target = tmp_path / "not-ours"
    target.mkdir()
    (root / "s-link").symlink_to(target)

    assert sorted(shim.prune_run_dirs(root, keep=keep)) == ["s-no-pids", "s-old-dead"]
    assert not old_dead.exists() and not no_pids.exists()
    assert young_dead.exists() and keep.exists()
    assert (root / "s-link").is_symlink() and target.exists()


def test_prune_keeps_a_long_running_server_whose_sibling_exited(shim, tmp_path):
    """The review's MAJOR: one server of a shared dir exits; the other has run
    for more than a day. Its dir must survive, and only the dead pid goes."""
    root = tmp_path / "mcp-run"
    dead = _dead_pid()
    d = _run_dir(root, "s-shared", [os.getpid(), dead], shim.RUN_DIR_MAX_AGE_S + 3600)
    assert shim.prune_run_dirs(root, keep=root / "other") == []
    assert d.exists() and _pids(d) == {os.getpid()}


# ── the shim as a process ────────────────────────────────────────────────


def _stub_server(tmp_path: Path) -> Path:
    stub = tmp_path / "fake-mcp"
    stub.write_text(
        "#!/bin/sh\npwd -P\ncat neptune-memory-state/session-id 2>/dev/null\nexit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return stub


def _run_shim(tmp_path: Path, nm_home: str, workspace: Path, fakekc: Path | None = None,
              **extra) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "NM_KIROCREW_DATA_DIR": str(tmp_path / "data"),
        "NM_NEPTUNE_MEMORY_MCP": str(_stub_server(tmp_path)),
        "NEPTUNE_MEMORY_HOME": nm_home,
        **extra,
    }
    env.pop("KIROCREW_SESSION_KEY", None)
    if "KIROCREW_SESSION_LABEL" not in extra:
        env.pop("KIROCREW_SESSION_LABEL", None)
    if fakekc is not None:
        env["PYTHONPATH"] = str(fakekc)
    return subprocess.run(
        [sys.executable, str(SHIM)], cwd=workspace, env=env,
        capture_output=True, text=True, timeout=60,
    )


def test_the_server_gets_the_sessions_derived_id(tmp_path, fake_kiro_crew):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    vec = KEYED[0]
    r = _run_shim(tmp_path, str(REPO_ROOT), workspace, fake_kiro_crew,
                  FAKE_KEY=vec["session_key"])
    assert r.returncode == 0, r.stderr
    cwd, sid = r.stdout.split()
    assert sid == vec["expected"]
    assert Path(cwd) == (tmp_path / "data" / "mcp-run").resolve() / sid.rsplit("/", 1)[1]
    assert not (workspace / "neptune-memory-state").exists()


def test_a_labelled_launch_gets_the_labels_derived_id(tmp_path, fake_kiro_crew):
    """End to end: the label, not the ladder's key, decides the session file."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    vec, other = KEYED[0], KEYED[1]
    r = _run_shim(tmp_path, str(REPO_ROOT), workspace, fake_kiro_crew,
                  FAKE_KEY=other["session_key"],
                  KIROCREW_SESSION_LABEL=vec["session_key"])
    assert r.returncode == 0, r.stderr
    cwd, sid = r.stdout.split()
    assert sid == vec["expected"]  # the ladder's key derives other["expected"]
    assert vec["expected"] != other["expected"]


def test_unkeyed_servers_get_distinct_dirs_and_the_workspace_is_untouched(tmp_path,
                                                                           fake_kiro_crew):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    a = _run_shim(tmp_path, str(REPO_ROOT), workspace, fake_kiro_crew)
    b = _run_shim(tmp_path, str(REPO_ROOT), workspace, fake_kiro_crew)
    assert a.returncode == 0 and b.returncode == 0, a.stderr + b.stderr
    cwd_a, sid_a = a.stdout.split()
    cwd_b, sid_b = b.stdout.split()
    assert sid_a != sid_b and cwd_a != cwd_b
    assert not (workspace / "neptune-memory-state").exists()


def test_a_failed_preparation_exits_1_and_never_uses_the_workspace(tmp_path):
    """Starting in the shared workspace would put every session on any session
    file left there; fail visibly instead."""
    workspace = tmp_path / "workspace"
    (workspace / "neptune-memory-state").mkdir(parents=True)
    (workspace / "neptune-memory-state" / "session-id").write_text("session/s-0123456789ab\n")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "mcp-run").write_text("not a dir")
    r = _run_shim(tmp_path, str(REPO_ROOT), workspace)
    assert r.returncode == 1
    assert r.stdout == ""  # the server never ran
    assert "mcp-shim: session file not prepared" in r.stderr
    assert "mcp-shim: session file not prepared" in (
        tmp_path / "data" / "nm-kirocrew.log").read_text()


# ── second review ────────────────────────────────────────────────────────


LOUD_LADDER = '''
import logging, sys
from dataclasses import dataclass

@dataclass(frozen=True)
class OwnIdentity:
    session_key: str = ""
    source: str = "pidfile"
    failed: bool = False

def resolve_own_identity(**_kw):
    logging.getLogger("kiro_crew.mcp_caller").warning("co-tenancy: refusing")
    return OwnIdentity(source="pidfile", failed=True)
'''


def test_nothing_reaches_stdout_before_exec_even_when_the_ladder_warns(tmp_path):
    """stdout becomes the server's JSON-RPC stream; one stray byte breaks it."""
    pkg = tmp_path / "loudkc" / "kiro_crew"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "mcp_caller.py").write_text(LOUD_LADDER)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    r = _run_shim(tmp_path, str(REPO_ROOT), workspace, pkg.parent)
    assert r.returncode == 0, r.stderr
    cwd, sid = r.stdout.split("\n")[:2]  # exactly the stub's two lines first
    assert Path(cwd).parent == (tmp_path / "data" / "mcp-run").resolve()
    assert sid.startswith("session/s-")
    assert r.stdout == f"{cwd}\n{sid}\n"
    assert "co-tenancy" in r.stderr


def test_a_pre_usi_install_starts_in_place_as_before(tmp_path):
    """No session_identity.py: the server needs no session file, so the
    launch must not fail where it used to work."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    old_install = tmp_path / "old-install"
    old_install.mkdir()
    r = _run_shim(tmp_path, str(old_install), workspace)
    assert r.returncode == 0, r.stderr
    assert Path(r.stdout.splitlines()[0]) == workspace.resolve()
    assert "starting without a session file" in r.stderr
    assert not (tmp_path / "data" / "mcp-run").exists()


def test_a_symlinked_data_dir_is_followed(shim, nm_home, tmp_path):
    real = tmp_path / "real-data"
    real.mkdir()
    (tmp_path / "data").symlink_to(real)
    run_dir, _ = shim.prepare_run_dir("/unused", tmp_path / "data", "")
    assert (real / "mcp-run" / run_dir.name).is_dir()


def test_the_pid_is_registered_before_the_session_file_is_written(shim, nm_home,
                                                                   tmp_path, monkeypatch):
    """A concurrent prune skips a dir with a live registration; registering
    first leaves it nothing to delete while the file is being written."""
    seen = {}
    real_load = shim._load_session_identity

    def load(server):
        si = real_load(server)
        real_write = si.write_session_file

        def write(run_dir, sid):
            seen["pids"] = sorted(p.name for p in (Path(run_dir) / "pids").iterdir())
            return real_write(run_dir, sid)

        si.write_session_file = write
        return si

    monkeypatch.setattr(shim, "_load_session_identity", load)
    shim.prepare_run_dir("/unused", tmp_path / "data", "")
    assert seen["pids"] == [str(os.getpid())]


def test_a_dir_pruned_mid_start_is_recreated(shim, nm_home, tmp_path, monkeypatch):
    real_prepare = shim.prepare_run_dir
    calls = []

    def prepare(*a):
        run_dir, sid = real_prepare(*a)
        calls.append(run_dir)
        if len(calls) == 1:  # a concurrent prune removes it before chdir
            import shutil
            shutil.rmtree(run_dir)
        return run_dir, sid

    monkeypatch.setattr(shim, "prepare_run_dir", prepare)
    monkeypatch.chdir(tmp_path)
    run_dir, _ = shim.enter_run_dir("/unused", tmp_path / "data", "dashboard:k")
    assert len(calls) == 2
    assert Path.cwd() == run_dir.resolve() and _sid(run_dir)


def test_a_dir_pruned_during_preparation_is_retried(shim, nm_home, tmp_path, monkeypatch):
    """A prune that removes a reused dir before its pids/ entry exists makes
    preparation itself hit a missing parent; that is the same race and must
    be retried, not fail the launch."""
    real_register = shim._register_pid
    calls = []

    def register(run_dir, pid):
        calls.append(run_dir)
        if len(calls) == 1:  # the concurrent prune lands between mkdir and here
            import shutil
            shutil.rmtree(run_dir)
        return real_register(run_dir, pid)

    monkeypatch.setattr(shim, "_register_pid", register)
    monkeypatch.chdir(tmp_path)
    run_dir, _ = shim.enter_run_dir("/unused", tmp_path / "data", "dashboard:k")
    assert len(calls) == 2
    assert Path.cwd() == run_dir.resolve() and _sid(run_dir)


def test_a_dir_pruned_twice_fails_with_the_reason(shim, nm_home, tmp_path, monkeypatch):
    def register(run_dir, pid):
        import shutil
        shutil.rmtree(run_dir)
        return shim._private_dir(run_dir / shim.PIDS_DIR)

    monkeypatch.setattr(shim, "_register_pid", register)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(OSError, match="removed while starting"):
        shim.enter_run_dir("/unused", tmp_path / "data", "dashboard:k")


# ── run-root lock ────────────────────────────────────────────────────────


def _hold_lock(root: Path):
    """A separate process holding the run-root lock until killed."""
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    code = (
        "import fcntl, os, sys, time\n"
        "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "print('held', flush=True)\n"
        "time.sleep(60)\n"
    )
    p = subprocess.Popen([sys.executable, "-c", code, str(root / ".lock")],
                         stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "held"
    return p


def test_preparation_waits_for_another_shims_lock(shim, nm_home, tmp_path, monkeypatch):
    """While another shim holds the run-root lock (it may be pruning), this
    one must not prepare or prune; it waits, then proceeds once released."""
    root = tmp_path / "data" / "mcp-run"
    holder = _hold_lock(root)
    seen = []
    real_prepare = shim.prepare_run_dir
    monkeypatch.setattr(shim, "prepare_run_dir",
                        lambda *a: (seen.append(time.monotonic()), real_prepare(*a))[1])
    monkeypatch.chdir(tmp_path)
    import threading
    started = time.monotonic()
    threading.Timer(0.6, holder.kill).start()
    try:
        run_dir, _ = shim.enter_run_dir("/unused", tmp_path / "data", "dashboard:k")
    finally:
        holder.kill()
        holder.wait()
    assert seen and seen[0] - started >= 0.5, "prepared while the lock was held"
    assert _sid(run_dir)


def test_a_lock_that_cannot_be_had_does_not_block_the_launch(shim, nm_home, tmp_path,
                                                             monkeypatch):
    root = tmp_path / "data" / "mcp-run"
    holder = _hold_lock(root)
    monkeypatch.setattr(shim, "RUN_LOCK_WAIT_S", 0.2)
    monkeypatch.chdir(tmp_path)
    try:
        run_dir, _ = shim.enter_run_dir("/unused", tmp_path / "data", "dashboard:k")
    finally:
        holder.kill()
        holder.wait()
    assert _sid(run_dir)


def test_the_lock_fd_is_not_inherited_by_the_server(shim, nm_home, tmp_path):
    root = tmp_path / "data" / "mcp-run"
    root.mkdir(parents=True, mode=0o700)
    with shim._run_root_lock(root) as held:
        assert held
        fds = [int(n) for n in os.listdir("/dev/fd")] if os.path.isdir("/dev/fd") else []
        lock_fds = [fd for fd in fds
                    if _fd_path(fd) == str((root / ".lock").resolve())]
        assert lock_fds and all(not os.get_inheritable(fd) for fd in lock_fds)


def _fd_path(fd: int) -> str:
    try:
        if sys.platform == "darwin":
            import fcntl as _f
            buf = _f.fcntl(fd, 50, b"\0" * 1024)  # F_GETPATH
            return os.path.realpath(buf.split(b"\0", 1)[0].decode())
        return os.path.realpath(os.readlink(f"/proc/self/fd/{fd}"))
    except OSError:
        return ""


# ── install-root resolution ──────────────────────────────────────────────


def test_a_wrapper_launcher_falls_back_to_the_managed_checkout(shim, monkeypatch, tmp_path):
    """A launcher that is a wrapper script, not a symlink into an install,
    resolves to its own dir; the app's managed checkout is tried next."""
    monkeypatch.delenv("NEPTUNE_MEMORY_HOME", raising=False)
    wrapper_dir = tmp_path / "wrappers" / "bin"
    wrapper_dir.mkdir(parents=True)
    wrapper = wrapper_dir / "neptune-memory-mcp"
    wrapper.write_text("#!/bin/sh\nexit 0\n")
    wrapper.chmod(0o755)
    monkeypatch.setattr(shim.nmcore, "checkout_root", lambda cfg: str(REPO_ROOT))
    mod = shim._load_session_identity(str(wrapper))
    assert Path(mod.__file__) == REPO_ROOT / "neptune_memory" / "session_identity.py"


def test_an_explicit_home_is_not_overridden_by_the_managed_checkout(shim, monkeypatch,
                                                                    tmp_path):
    old = tmp_path / "old-install"
    old.mkdir()
    monkeypatch.setenv("NEPTUNE_MEMORY_HOME", str(old))
    monkeypatch.setattr(shim.nmcore, "checkout_root", lambda cfg: str(REPO_ROOT))
    with pytest.raises(shim.NoSessionModule):
        shim._load_session_identity("/unused")


def test_an_install_not_found_names_the_fix(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    old_install = tmp_path / "old-install"
    old_install.mkdir()
    r = _run_shim(tmp_path, str(old_install), workspace)
    assert r.returncode == 0, r.stderr
    assert "NEPTUNE_MEMORY_HOME" in r.stderr and str(old_install) in r.stderr


# ── the profile pin survives an inherited AWS_DEFAULT_PROFILE ───────────


def _env_stub(tmp_path: Path) -> Path:
    stub = tmp_path / "env-mcp"
    stub.write_text(
        "#!/bin/sh\n"
        'echo "AWS_PROFILE=${AWS_PROFILE-<unset>}"\n'
        'echo "AWS_DEFAULT_PROFILE=${AWS_DEFAULT_PROFILE-<unset>}"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return stub


def _run_env_shim(tmp_path: Path, cfg: dict, **extra) -> dict:
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    (data / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    env = {**os.environ, "NM_KIROCREW_DATA_DIR": str(data),
           "NM_NEPTUNE_MEMORY_MCP": str(_env_stub(tmp_path)),
           "NEPTUNE_MEMORY_HOME": str(REPO_ROOT), **extra}
    for key in ("KIROCREW_SESSION_KEY", "AWS_SHARED_CREDENTIALS_FILE"):
        env.pop(key, None)
    r = subprocess.run([sys.executable, str(SHIM)], cwd=workspace, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return dict(line.split("=", 1) for line in r.stdout.split())


def test_an_inherited_default_profile_does_not_override_the_pinned_one(tmp_path):
    """botocore reads AWS_DEFAULT_PROFILE before AWS_PROFILE. Inherited from the
    gateway (seen 2026-11-04 as ``default``), it made the server validate the
    expired [default] keys and exit, so the tools never mounted."""
    got = _run_env_shim(tmp_path, {"graph_id": "g-abc", "aws_profile": "neptune-memory"},
                        AWS_DEFAULT_PROFILE="default")
    assert got == {"AWS_PROFILE": "neptune-memory", "AWS_DEFAULT_PROFILE": "<unset>"}


def test_without_a_pinned_profile_the_inherited_default_profile_is_kept(tmp_path):
    """No pin, nothing to protect: the caller's own profile choice stands."""
    got = _run_env_shim(tmp_path, {"graph_id": "g-abc"},
                        AWS_PROFILE="mine", AWS_DEFAULT_PROFILE="mine")
    assert got == {"AWS_PROFILE": "mine", "AWS_DEFAULT_PROFILE": "mine"}
