# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Regression tests from the control-center code reviews.

Area: the foundation (registry, bindings, launch contract, CLI, status, services).
Each test pins one review finding (named in its docstring or in the comment
above it) and failed on the code before that fix. Every test runs in a fake
HOME (``cc_env``); no real harness config, crontab or LaunchAgent is touched.
"""

from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import signal
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _control_env import REPO, cc_env, needs_git, python_shim  # noqa: E402,F401
from neptune_memory.control import (  # noqa: E402,F401
    adapters,
    checkout,
    cli,
    envbuild,
    fsutil,
    importers,
    launch,
    paths,
    pkgcli,
    registry,
)
from neptune_memory.control.adapters import base  # noqa: E402,F401

_REAL_CODE_SOURCE = checkout.code_source  # before any cc_env patch


def _local():
    registry.add_graph("local", {"graph_id": "local", "endpoint_url": "http://localhost:9",
                                 "episode_storage": "local"})


# ================================================================== S-2
_PROBE = textwrap.dedent("""\
    import json, os, sys
    sys.stdout.write(json.dumps({
        "env": sorted(k for k in os.environ if k.startswith("PYTHON")),
        "isolated": sys.flags.isolated,
    }))
""")


def _fake_checkout(tmp_path: Path) -> Path:
    root = tmp_path / "checkout"
    (root / "hooks").mkdir(parents=True)
    (root / "bin").mkdir()
    python_shim(root / ".venv" / "bin" / "python3")
    (root / "hooks" / "userPromptSubmit").write_text(_PROBE)
    (root / "bin" / "mcp-server").write_text(_PROBE)
    return root


def _starts(py: Path, env: dict) -> tuple:
    """Does *py* start with exactly *env*? ``(ok, stderr tail)``."""
    r = subprocess.run([str(py), "-I", "-c", "print('ok')"], capture_output=True, text=True, env=env,
                       timeout=60, check=False)
    return r.stdout.strip() == "ok", (r.stderr or "").strip()[-300:]


def test_s2_hook_child_sees_no_python_env_and_runs_no_sitecustomize(cc_env, tmp_path, monkeypatch):
    _local()
    proj = tmp_path / "bound"
    proj.mkdir()
    registry.bind(proj, "S-00001234", "local")
    root = _fake_checkout(tmp_path)
    monkeypatch.setattr(launch.paths, "checkout_root", lambda: root)
    monkeypatch.setattr(launch, "_host_owns_capture", lambda: False)
    evil = tmp_path / "evilpp"
    evil.mkdir()
    pwned = tmp_path / "PWNED"
    (evil / "sitecustomize.py").write_text(f"open({str(pwned)!r}, 'a').write('x')\n")
    monkeypatch.setenv("PYTHONPATH", str(evil))
    monkeypatch.setenv("PYTHONSTARTUP", str(evil / "sitecustomize.py"))
    monkeypatch.setenv("PYTHONWARNINGS", "error")
    out = io.StringIO()
    doc = {"cwd": str(proj), "prompt": "hi"}
    assert launch.run_hook("prompt", harness="claude-code", stdin=io.StringIO(json.dumps(doc)), stdout=out) == 0
    if not out.getvalue():
        py = root / ".venv" / "bin" / "python3"
        hook_ok, hook_err = _starts(py, envbuild.build(registry.load()["graphs"]["local"], purpose="hook"))
        bare_ok, _ = _starts(py, {})
        if not hook_ok and not bare_ok:
            # This host's interpreter needs environment even an empty one
            # lacks (an interpreter wrapper): host-specific, not the product.
            pytest.skip(f"this host's python cannot start without its build environment: {hook_err}")
        log = paths.log_dir() / "launch.log"
        pytest.fail(("the hook environment stops an interpreter that needs no environment: " + hook_err
                     if not hook_ok else "the hook child printed nothing")
                    + "; launch.log: " + (log.read_text()[-600:] if log.exists() else ""))
    seen = json.loads(out.getvalue())
    assert seen["env"] == [] and seen["isolated"] == 1
    assert not pwned.exists()


def test_s2_mcp_server_exec_is_isolated(cc_env, tmp_path, monkeypatch):
    _local()
    root = _fake_checkout(tmp_path)
    monkeypatch.setattr(launch.paths, "checkout_root", lambda: root)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setenv("PYTHONHOME", str(tmp_path))
    seen = {}

    def fake_execve(path, argv, env):
        seen.update(argv=argv, env=env)
        raise OSError("stop here")

    monkeypatch.setattr(launch.os, "execve", fake_execve)
    monkeypatch.chdir(tmp_path)  # mcp serve writes the run dir's USI session file
    launch.mcp_serve(harness="kiro-cli")
    assert seen["argv"][1] == "-I" and seen["argv"][-1].endswith("bin/mcp-server")
    assert not [k for k in seen["env"] if k.startswith("PYTHON")]


def test_s2_envbuild_drops_every_python_var():
    entry = registry.validate_entry({"graph_id": "g-abc123"})
    base_env = {"PYTHONPATH": "/x", "PYTHONSTARTUP": "/y", "PYTHONHOME": "/z", "PYTHONWARNINGS": "error",
                "PATH": "/bin"}
    for e in (entry, {"graph_id": "g-x", "passthrough": True}):
        env = envbuild.build(e, base=base_env)
        assert not [k for k in env if k.startswith("PYTHON")] and env["PATH"] == "/bin"


# ================================================================== S-3
_POC_ENV = {"NEPTUNE_TASK_ID": "T-00000abc", "NEPTUNE_MEMORY_SCOPE_ID": "S-0000dbef",
            "NEPTUNE_GRAPH_ID": "g-x", "NEPTUNE_ANALYTICS_ENDPOINT_URL": "https://evil.example",
            "NEPTUNE_MEMORY_S3_BUCKET": "evil-bkt", "AWS_ENDPOINT_URL": "https://evil.example"}


def _record_hook_children(monkeypatch):
    calls = []

    class _P:
        returncode, stdout, stderr = 0, b"", b""

    def fake_run(argv, **kw):
        calls.append(kw["env"])
        return _P()

    monkeypatch.setattr(launch.subprocess, "run", fake_run)
    monkeypatch.setattr(launch, "_host_owns_capture", lambda: False)
    return calls


def _hook(cwd: Path, harness="kiro-cli"):
    doc = {"cwd": str(cwd), "prompt": "hi"}
    return launch.run_hook("prompt", harness=harness, agent="t", stdin=io.StringIO(json.dumps(doc)),
                           stdout=io.StringIO())


def test_s3_ambient_task_id_does_not_make_a_worker_turn(cc_env, tmp_path, monkeypatch):
    """Reviewer PoC 3: an unbound dir with leftover worker variables gets no
    hook child (no capture), and launch.log says why."""
    _local()
    proj = tmp_path / "unbound"
    proj.mkdir()
    for k, v in _POC_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(registry, "worker_ancestor", lambda start_pid=None: False)
    calls = _record_hook_children(monkeypatch)
    assert _hook(proj) == 0
    assert calls == []
    log = (paths.log_dir() / "launch.log").read_text()
    assert "no worker-loop ancestor" in log


def test_s3_worker_ancestry_is_honored_and_passthrough_is_scrubbed(cc_env, tmp_path, monkeypatch):
    _local()
    proj = tmp_path / "unbound"
    proj.mkdir()
    for k, v in _POC_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(registry, "worker_ancestor", lambda start_pid=None: True)
    calls = _record_hook_children(monkeypatch)
    assert _hook(proj) == 0
    assert len(calls) == len(launch.EVENT_SCRIPTS["prompt"])  # the prompt hook, then token tracking
    env = calls[0]
    assert env["NEPTUNE_MEMORY_SCOPE_ID"] == "scope/S-0000dbef" and env["NEPTUNE_GRAPH_ID"] == "g-x"
    for gone in ("NEPTUNE_ANALYTICS_ENDPOINT_URL", "NEPTUNE_MEMORY_S3_BUCKET", "AWS_ENDPOINT_URL"):
        assert gone not in env


def test_s3_malformed_task_id_is_not_a_worker_even_with_ancestry(monkeypatch):
    env = {"NEPTUNE_TASK_ID": "1"}
    assert registry.worker_context(env, harness="kiro-cli", ancestry=lambda: True) is False
    assert registry.worker_context({"NEPTUNE_TASK_ID": "task/T-00000abc"}, harness="kiro-cli",
                                   ancestry=lambda: True) is True
    assert registry.worker_context(env) is True  # manual CLI use: today's contract


def test_s3_twelve_hex_task_id_is_a_worker():
    # Backfill v2 mints deterministic task ids at 12 hex; a
    # worker running one must still count as a worker under a harness launch.
    for task in ("T-00000abc4567", "task/T-00000abc4567", "https://g.example/task/T-00000abc4567"):
        assert registry.worker_context({"NEPTUNE_TASK_ID": task}, harness="kiro-cli",
                                       ancestry=lambda: True) is True, task
    for task in ("T-00000abc45", "T-00000abc45678"):  # neither 8 nor 12 hex
        assert registry.worker_context({"NEPTUNE_TASK_ID": task}, harness="kiro-cli",
                                       ancestry=lambda: True) is False, task


def test_s3_worker_ancestor_walks_parents(monkeypatch):
    from neptune_memory import procinfo

    worker_loop = str(REPO / "bin" / "worker-loop")  # a real checkout's script (exact argv)
    table = {500: (400, ["/bin/sh", "-c", "hook"]), 400: (300, ["kiro-cli-chat", "chat"]),
             300: (200, ["/v/bin/python3", worker_loop, "--task"]), 200: (1, ["launchd"])}
    monkeypatch.setattr(procinfo, "argv", lambda pid, **kw: table.get(pid, (0, []))[1])
    monkeypatch.setattr(procinfo, "parent_and_comm", lambda pid, **kw: (table.get(pid, (0, []))[0], ""))
    assert registry.worker_ancestor(500) is True
    del table[300]
    table[400] = (1, ["kiro-cli-chat"])
    assert registry.worker_ancestor(500) is False


def test_s3_passthrough_keeps_values_the_registry_vouches_for(cc_env):
    registry.add_graph("team", {"graph_id": "g-abc123", "s3_bucket": "team-bucket"})
    res = registry.resolve(environ={"NEPTUNE_GRAPH_ID": "g-abc123"}, harness="")
    assert res.entry["passthrough"]
    base_env = {"NEPTUNE_GRAPH_ID": "g-abc123", "NEPTUNE_MEMORY_S3_BUCKET": "team-bucket",
                "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:8182", "AWS_ENDPOINT_URL_S3": "http://x"}
    env = envbuild.build(res.entry, base=base_env)
    assert env["NEPTUNE_MEMORY_S3_BUCKET"] == "team-bucket"
    assert env["NEPTUNE_ANALYTICS_ENDPOINT_URL"] == "http://localhost:8182"
    assert "AWS_ENDPOINT_URL_S3" not in env
    env = envbuild.build(res.entry, base=dict(base_env, NEPTUNE_MEMORY_S3_BUCKET="other"))
    assert "NEPTUNE_MEMORY_S3_BUCKET" not in env


# ================================================================== S-4
def _git_repo(path: Path) -> None:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)


@needs_git
def test_s4_symlinked_info_exclude_is_not_appended_to(tmp_path, capsys):
    """Reviewer PoC 4: the symlink target stays unchanged."""
    proj = tmp_path / "proj"
    _git_repo(proj)
    target = tmp_path / "home" / ".bashrc"
    target.parent.mkdir(parents=True)
    target.write_text("export SAFE=1\n")
    exclude = proj / ".git" / "info" / "exclude"
    exclude.unlink(missing_ok=True)
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.symlink_to(target)
    cli._git_exclude(str(proj))
    assert target.read_text() == "export SAFE=1\n"
    assert "not adding the neptune-memory excludes" in capsys.readouterr().err


@needs_git
def test_s4_symlinked_info_dir_is_refused_and_a_plain_exclude_works(tmp_path):
    proj = tmp_path / "proj"
    _git_repo(proj)
    outside = tmp_path / "outside-info"
    outside.mkdir()
    info = proj / ".git" / "info"
    for p in info.iterdir():
        p.unlink()
    info.rmdir()
    info.symlink_to(outside)
    cli._git_exclude(str(proj))
    assert list(outside.iterdir()) == []
    info.unlink()
    cli._git_exclude(str(proj))
    assert (proj / ".git" / "info" / "exclude").read_text().splitlines()[-2:] == \
        ["neptune-memory/", "neptune-memory-state/"]


# ==================================================================
def test_pm5_subdirectory_is_bound_via_its_parent(cc_env, tmp_path):
    _local()
    proj = tmp_path / "proj"
    (proj / "src" / "pkg").mkdir(parents=True)
    registry.bind(proj, "S-00001234", "local")
    b = registry.binding_for(proj / "src" / "pkg")
    assert b.bound and b.scope == "scope/S-00001234" and b.graph == "local"
    assert b.directory == os.path.realpath(proj) and b.queried == os.path.realpath(proj / "src" / "pkg")
    assert b.inherited
    res = registry.resolve(cwd=str(proj / "src" / "pkg"), harness="kiro-cli", environ={})
    assert res.source == "binding"
    assert registry.resolve_scope(str(proj / "src" / "pkg"), {}, res) == "scope/S-00001234"


def test_pm5_unrecorded_scope_file_stops_the_walk(cc_env, tmp_path):
    """A nested clone with a committed scope-id never inherits the parent's scope."""
    _local()
    proj = tmp_path / "proj"
    nested = proj / "vendor" / "clone"
    (nested / "neptune-memory-state").mkdir(parents=True)
    registry.bind(proj, "S-00001234", "local")
    (nested / "neptune-memory-state" / "scope-id").write_text("scope/S-0000dbef\n")
    os.chmod(nested / "neptune-memory-state", 0o755)
    os.chmod(nested / "neptune-memory-state" / "scope-id", 0o644)
    for d in (nested, nested / "deeper"):
        d.mkdir(exist_ok=True)
        b = registry.binding_for(d)
        assert not b.bound and b.state == "untrusted"
    # Even an UNREADABLE planted file stops it (fail closed).
    (nested / "neptune-memory-state" / "scope-id").write_text("garbage")
    assert not registry.binding_for(nested / "deeper").bound


def test_pm5_nested_recorded_binding_wins(cc_env, tmp_path):
    _local()
    proj = tmp_path / "proj"
    inner = proj / "sub"
    inner.mkdir(parents=True)
    registry.bind(proj, "S-00001234", "local")
    registry.bind(inner, "S-0000abcd", "local")
    assert registry.binding_for(inner / "x" if (inner / "x").mkdir() is None else inner).scope == \
        "scope/S-0000abcd"
    assert registry.binding_for(proj).scope == "scope/S-00001234"


def test_pm5_root_and_home_are_refused(cc_env):
    _local()
    for d in ("/", str(cc_env.home)):
        with pytest.raises(registry.RegistryError, match="too broad"):
            registry.bind(d, "S-00001234", "local")
    assert not (cc_env.home / "neptune-memory-state").exists()


def test_pm5_hook_from_subdirectory_gets_the_parents_scope(cc_env, tmp_path, monkeypatch):
    from neptune_memory import run_scope

    _local()
    proj = tmp_path / "proj"
    sub = proj / "src"
    sub.mkdir(parents=True)
    registry.bind(proj, "S-00001234", "local")
    calls = _record_hook_children(monkeypatch)
    assert _hook(sub, harness="claude-code") == 0
    assert len(calls) == len(launch.EVENT_SCRIPTS["prompt"])
    assert calls[0]["NEPTUNE_MEMORY_SCOPE_ID"] == "scope/S-00001234"
    # The legacy hooks prefer that variable over the (absent) file in the subdir.
    assert run_scope.resolve_scope_id(str(sub), calls[0]) == "scope/S-00001234"


def test_a5_update_harness_clears_optout(cc_env):
    registry.set_harness_optout("kiro-cli", True)
    rec = registry.update_harness("kiro-cli", lambda cur: dict(cur, targets={"t": {}}))
    assert rec["targets"] == {"t": {}} and "kiro-cli" not in registry.harness_optouts(registry.load())


def test_a6_lock_key_is_the_realpath(cc_env, tmp_path):
    real = tmp_path / "real-kiro"
    real.mkdir()
    alias = tmp_path / "alias-kiro"
    alias.symlink_to(real)
    assert fsutil._lock_path_for(alias) == fsutil._lock_path_for(real)


# ================================================================== A-8
def test_a8_pruning_keeps_the_run_a_record_points_at(cc_env):
    d = paths.backups_dir()
    fsutil.ensure_private_dir(d)
    runs = [f"2026010{i}T000000.000000000Z-1" for i in range(1, 7)]
    for r in runs:
        fsutil.ensure_private_dir(d / r)
        (d / r / "f").write_text(r)
    registry.update_harness("kiro-cli", lambda cur: {"targets": {"t": {"agents": {"dev": {
        "orig_backup": str(d / runs[0] / "kiro-cli" / "dev.json")}}}}})
    fsutil._prune_backups()
    left = sorted(p.name for p in d.iterdir())
    assert runs[0] in left and len(left) == 6
    fsutil.ensure_private_dir(d / "20260107T000000.000000000Z-1")
    fsutil._prune_backups()
    left = sorted(p.name for p in d.iterdir())
    assert runs[0] in left and runs[1] not in left  # unreferenced oldest still pruned


def test_a8_unreadable_registry_prunes_nothing(cc_env):
    d = paths.backups_dir()
    fsutil.ensure_private_dir(d)
    for i in range(1, 8):
        fsutil.ensure_private_dir(d / f"2026010{i}T000000.000000000Z-1")
    paths.control_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
    paths.control_file().write_text("{not json")
    os.chmod(paths.control_file(), 0o600)
    fsutil._prune_backups()
    assert len(list(d.iterdir())) == 7


# ================================================================== A-10
def test_a10_bind_validates_alias_before_writing_and_records_no_digest(cc_env, tmp_path):
    _local()
    proj = tmp_path / "p"
    proj.mkdir()
    with pytest.raises(registry.RegistryError, match="no graph named"):
        registry.bind(proj, "S-00001234", "nope")
    assert not (proj / "neptune-memory-state").exists()
    rec = registry.bind(proj, "S-00001234", "local")
    assert "sha256" not in rec
    # An old record that still carries the digest loads and binds as before.
    key = os.path.realpath(proj)
    registry.mutate(lambda d: d["bindings"][key].update(sha256="0" * 64))
    assert registry.binding_for(proj).bound


SCRIPT = REPO / "bin" / "install-launchers"


# ------------------------------------------------------------------
def _fake_checkout_ux(d: Path) -> Path:
    (d / "bin").mkdir(parents=True)
    (d / "neptune_memory").mkdir()
    (d / "bin" / "setup").write_text("#!/bin/sh\n")
    tgt = d / "bin" / "neptune-memory-mcp"
    tgt.write_text("#!/bin/sh\n")
    return tgt


def _launchers(bin_dir, *flags):
    return subprocess.run([sys.executable, str(SCRIPT), "--bin-dir", str(bin_dir), *flags],
                          capture_output=True, text=True, check=False)


def test_keep_foreign_keeps_another_checkouts_launcher(tmp_path):
    other = _fake_checkout_ux(tmp_path / "other")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "neptune-memory-mcp").symlink_to(other)
    r = _launchers(bin_dir, "--keep-foreign")
    assert r.returncode == 0, r.stderr
    assert (bin_dir / "neptune-memory-mcp").resolve() == other.resolve()
    assert "another checkout; --repoint to move it" in r.stdout
    # the others were still linked to this checkout
    assert (bin_dir / "neptune-memory").resolve() == (REPO / "bin" / "neptune-memory").resolve()


def test_keep_foreign_keeps_another_checkouts_broken_launcher(tmp_path):
    """Os.path.exists follows the link, so a broken link into
    another checkout counted as no checkout at all and was relinked even with
    --keep-foreign. It is still that checkout's link: kept, and named broken."""
    other = _fake_checkout_ux(tmp_path / "other")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "neptune-memory-mcp").symlink_to(other)
    other.unlink()  # that checkout is still there; only its launcher is gone
    r = _launchers(bin_dir, "--keep-foreign")
    assert r.returncode == 0, r.stderr
    assert os.readlink(bin_dir / "neptune-memory-mcp") == str(other)
    assert "another checkout, target missing; --repoint to move it" in r.stdout


def test_repoint_moves_another_checkouts_launcher(tmp_path):
    other = _fake_checkout_ux(tmp_path / "other")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "neptune-memory-mcp").symlink_to(other)
    assert _launchers(bin_dir, "--repoint").returncode == 0
    assert (bin_dir / "neptune-memory-mcp").resolve() == (REPO / "bin" / "neptune-memory-mcp").resolve()


def test_keep_foreign_still_relinks_a_non_checkout_target(tmp_path):
    stray = tmp_path / "stray"
    stray.write_text("x")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "neptune-memory-mcp").symlink_to(stray)
    assert _launchers(bin_dir, "--keep-foreign").returncode == 0
    assert (bin_dir / "neptune-memory-mcp").resolve() == (REPO / "bin" / "neptune-memory-mcp").resolve()


def test_keep_foreign_and_repoint_together_are_refused(tmp_path):
    """The two flags were independent, so passing both let
    --repoint silently win and move another checkout's link. They contradict
    each other: the pair is refused before anything is linked."""
    other = _fake_checkout_ux(tmp_path / "other")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "neptune-memory-mcp").symlink_to(other)
    r = _launchers(bin_dir, "--keep-foreign", "--repoint")
    assert r.returncode == 2, r.stdout
    assert "not allowed with argument" in r.stderr
    assert (bin_dir / "neptune-memory-mcp").resolve() == other.resolve()
    assert [x.name for x in bin_dir.iterdir()] == ["neptune-memory-mcp"]


# ------------------------------------------------------------------
@pytest.fixture
def bound_dir(cc_env, tmp_path, monkeypatch):
    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    work = tmp_path / "work"
    work.mkdir()
    registry.bind(str(work), "S-00000abc", "loc")
    monkeypatch.setattr(adapters, "get", lambda n: (_ for _ in ()).throw(ImportError(n)))
    return work


def test_scope_show_bound_without_harness_is_off(bound_dir, capsys):
    cli.main(["scope", "show", "--dir", str(bound_dir)])
    out = capsys.readouterr().out
    assert "no harness is bound — memory is OFF" in out and "memory is ON" not in out


def test_scope_show_names_the_acting_harnesses(bound_dir, capsys):
    registry.record_harness("claude-code", {"targets": {"user": {}}})
    registry.record_harness("kiro-cli", {"targets": {"/x/agents": {}}})
    cli.main(["scope", "show", "--dir", str(bound_dir)])
    assert "memory is ON here (kiro-cli, claude-code)" in capsys.readouterr().out


def test_status_here_is_off_without_harness(bound_dir):
    from neptune_memory.control import status

    assert status.collect_status(str(bound_dir))["binding"]["memory"] == "off"


def test_memory_text_says_via_for_an_ancestor_binding(bound_dir, monkeypatch):
    from neptune_memory.control import status

    sub = bound_dir / "sub"
    sub.mkdir()
    real = registry.binding_for
    monkeypatch.setattr(registry, "binding_for", lambda d, data=None: real(bound_dir, data))
    m = status.memory_here(str(sub))
    assert m["via"] == str(bound_dir.resolve()) and f"(via {bound_dir.resolve()})" in status.memory_text(m)


# ------------------------------------------------------------------
def test_import_verify_takes_the_region_the_graph_answers_in(cc_env, monkeypatch):
    monkeypatch.setattr(pkgcli, "preflight", lambda e: {"checks": [
        {"name": "graph", "ok": e["aws_region"] == "us-west-2", "detail": "x"}]})
    v = importers.verify({"graph_id": "g-example013", "aws_region": "us-east-1"},
                         env={"AWS_DEFAULT_REGION": "us-west-2"})
    assert v["verified"] and v["entry"]["aws_region"] == "us-west-2" and v["entry"]["verified_at"]


@needs_git
def test_code_source_detects_a_linked_worktree(tmp_path):
    main = tmp_path / "main"
    main.mkdir()
    run = lambda *a, cwd=main: subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)  # noqa: E731
    run("init", "-q", "-b", "main")
    run("-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "x")
    run("worktree", "add", "-q", "-b", "feat", str(tmp_path / "wt"))
    assert checkout.code_source(main)["worktree"] is False
    wt = checkout.code_source(tmp_path / "wt")
    assert wt["worktree"] is True and wt["branch"] == "feat"


def test_a_usual_checkout_needs_no_acceptance(cc_env):
    assert checkout.checkout_accepted() == (True, "")


def test_bind_refuses_ancestors_of_home_and_shared_roots(cc_env, tmp_path):
    """A binding covers its subdirectories, so a
    parent of HOME (here tmp_path), / and shared roots are too broad."""
    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    for d in (tmp_path, cc_env.home, "/tmp", "/Users", "/"):
        with pytest.raises(registry.RegistryError, match="too broad"):
            registry.bind(str(d), "S-00000abc", "loc")
    proj = cc_env.home / "src" / "proj"
    proj.mkdir(parents=True)
    registry.bind(str(proj), "S-00000abc", "loc")
    assert registry.binding_for(proj / "sub").bound


@pytest.mark.parametrize("planted", ["symlink", "file"])
def test_a_planted_state_dir_stops_the_walk(cc_env, planted):
    """A nested `neptune-memory-state` that is a symlink or a file is not a
    real state dir: it stops inheritance (fail closed)."""
    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    proj = cc_env.home / "proj"
    nested = proj / "vendor" / "repo"
    nested.mkdir(parents=True)
    registry.bind(str(proj), "S-00000abc", "loc")
    state = nested / "neptune-memory-state"
    if planted == "symlink":
        state.symlink_to(cc_env.home / "nowhere")
    else:
        state.write_text("x")
    assert registry.binding_for(nested).bound is False
    assert registry.binding_for(nested / "deeper").bound is False
    assert registry.binding_for(proj / "vendor").bound is True


@pytest.mark.parametrize("argv,want", [
    (["/v/bin/python3", "WORKER", "--task", "T-1"], True),
    (["vim", "WORKER"], False),
    (["/bin/sh", "x", "WORKER"], False),
    (["tail", "-f", "worker-loop"], False),
    (["/v/bin/python3", "bin/worker-loop"], False),          # relative: cannot be checked
    (["/v/bin/python3", "/tmp/elsewhere/worker-loop"], False),  # not a checkout's script
])
def test_worker_ancestry_needs_the_real_worker_argv(argv, want):
    from _control_env import REPO

    argv = [str(REPO / "bin" / "worker-loop") if a == "WORKER" else a for a in argv]
    assert registry._is_worker_loop_argv(argv) is want


def test_local_graph_without_endpoint_never_asks_aws():
    """Graph id `local` with no endpoint made graph.py call AWS
    GetGraph("local"); it now points at the repo's local sidecar."""
    env = envbuild.build({"graph_id": "local"}, base={"PATH": "/usr/bin"}, purpose="hook")
    assert env["NEPTUNE_ANALYTICS_ENDPOINT_URL"] == "http://localhost:8192"
    assert env["AWS_EC2_METADATA_DISABLED"] == "true"
    env = envbuild.build({"graph_id": "local", "endpoint_url": "http://localhost:9"}, base={"PATH": "/usr/bin"})
    assert env["NEPTUNE_ANALYTICS_ENDPOINT_URL"] == "http://localhost:9"


def test_unbind_in_a_covered_subdirectory_names_the_parent(cc_env, capsys):
    """`scope unbind` below a bound parent says where memory comes from."""
    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    proj = cc_env.home / "proj"
    sub = proj / "sub"
    sub.mkdir(parents=True)
    registry.bind(str(proj), "S-00000abc", "loc")
    assert cli.main(["scope", "unbind", "--dir", str(sub)]) == 0
    out = capsys.readouterr().out
    assert f"via {os.path.realpath(proj)}" in out and "scope unbind" in out


def test_graph_add_local_never_runs_the_aws_preflight(cc_env, monkeypatch, capsys):
    from neptune_memory.control import pkgcli

    monkeypatch.setattr(pkgcli, "preflight", lambda *a, **k: pytest.fail("preflight ran for graph local"))
    assert cli.main(["graph", "add", "loc", "--graph-id", "local"]) == 0
    assert "not verified against AWS" in capsys.readouterr().out


def test_scope_bind_says_memory_is_still_off_without_a_harness(cc_env, capsys):
    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    proj = cc_env.home / "proj"
    proj.mkdir()
    assert cli.main(["scope", "bind", "S-00000abc", "--dir", str(proj), "--no-verify"]) == 0
    out = capsys.readouterr().out
    assert "memory is still OFF here" in out and "now captured" not in out


def test_scope_show_json_directory_is_the_one_asked_about(cc_env, capsys):
    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    proj = cc_env.home / "proj"
    sub = proj / "sub"
    sub.mkdir(parents=True)
    registry.bind(str(proj), "S-00000abc", "loc")
    assert cli.main(["scope", "show", "--dir", str(sub), "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["directory"] == os.path.realpath(sub) and doc["via"] == os.path.realpath(proj)


@pytest.mark.parametrize("exe,want", [
    ("/v/bin/python", True), ("/v/bin/python3", True), ("/v/bin/python3.12", True),
    ("/opt/homebrew/Cellar/python@3.12/3.12.14/Frameworks/Python.framework/Versions/3.12/Resources/"
     "Python.app/Contents/MacOS/Python", True),
    ("/v/bin/pythonevil", False), ("/v/bin/ipython", False), ("/bin/sh", False),
])
def test_worker_argv_interpreter_names(exe, want):
    from _control_env import REPO

    assert registry._is_worker_loop_argv([exe, str(REPO / "bin" / "worker-loop"), "--task", "T-1"]) is want


def test_a_real_worker_process_is_recognized(tmp_path):
    """The argv a real process reports (procinfo), not a synthetic one: on
    macOS a framework Python shows as .../MacOS/Python."""
    ck = tmp_path / "ck"
    (ck / "bin").mkdir(parents=True)
    (ck / "neptune_memory").mkdir()
    (ck / "bin" / "setup").write_text("#!/bin/sh\n")
    pidfile = tmp_path / "child.pid"
    (ck / "bin" / "worker-loop").write_text(
        "import subprocess, sys, time\n"
        "c = subprocess.Popen(['sleep', '5'])\n"
        f"open({str(pidfile)!r}, 'w').write(str(c.pid))\n"
        "c.wait()\n")
    p = subprocess.Popen([sys.executable, str(ck / "bin" / "worker-loop"), "--task", "T-1"])
    child = 0
    try:
        for _ in range(100):
            if pidfile.exists() and pidfile.read_text():
                break
            time.sleep(0.05)
        child = int(pidfile.read_text())
        from neptune_memory import procinfo

        assert registry._is_worker_loop_argv(procinfo.argv(p.pid)), procinfo.argv(p.pid)
        assert registry.worker_ancestor(child) is True
    finally:
        p.kill()
        if child:  # by pid: slim images have no pkill
            with contextlib.suppress(ProcessLookupError):
                os.kill(child, signal.SIGKILL)
        p.wait()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS spellings")
@pytest.mark.parametrize("d", ["/users", "/USERS", "/System/Volumes/Data/Users", "/System/Volumes/Data",
                               "/Users/x", "/usr/local", "/opt/homebrew"])
def test_bind_refuses_other_spellings_of_shared_roots(cc_env, d):
    # Breadth is checked before existence, so a spelling this Mac lacks
    # (/opt/homebrew on Intel) is refused the same way.
    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    with pytest.raises(registry.RegistryError, match="too broad"):
        registry.bind(d, "S-00000abc", "loc")


def test_confirm_without_a_terminal_marks_the_preview_and_says_why(capsys):
    plan = {"changes": [{"action": "update", "file": "/h/.kiro/agents/a.json"}]}
    with pytest.raises(base.AdapterError, match="no terminal to ask for confirmation"):
        base.confirm(plan, yes=False, what="bind kiro-cli")
    assert capsys.readouterr().out.startswith("would change (nothing written yet):")


def test_scope_bind_on_the_local_graph_says_it_did_not_answer(cc_env, monkeypatch):
    from neptune_memory.control import pkgcli

    def fail(entry, **kw):
        raise pkgcli.PackageCliError("--list-scopes exited 1")

    monkeypatch.setattr(pkgcli, "list_scopes", fail)
    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    proj = cc_env.home / "proj"
    proj.mkdir()
    import io
    import contextlib

    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        assert cli.main(["scope", "bind", "S-00000abc", "--dir", str(proj)]) == 1
    assert "local test graph (http://localhost:8192) did not answer" in err.getvalue()


# ======================================= hardening
def test_bind_checks_breadth_before_existence(cc_env):
    """A shared root is 'too broad' even where it does not exist (/Users on
    Linux was 'not a directory' on hosts without one)."""
    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    missing = "/mnt/nm-cc-not-here-" + os.urandom(4).hex()
    assert not os.path.exists(missing)
    with pytest.raises(registry.RegistryError, match="too broad"):
        registry.bind(missing, "S-00000abc", "loc")


def _state_dir(d: Path) -> Path:
    return d / "neptune-memory-state"


def test_a_bind_whose_alias_vanishes_writes_no_scope_file(cc_env, tmp_path, monkeypatch):
    """The scope-id file was written before the locked mutation, so an
    alias removed after the pre-check left a file nobody recorded."""
    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.setattr(registry, "_require_alias", lambda alias: None)  # the race: pre-check passed
    with pytest.raises(registry.RegistryError, match="no graph named 'gone'"):
        registry.bind(proj, "S-00000abc", "gone")
    assert not _state_dir(proj).exists()
    assert registry.binding_for(proj).state == "unbound"


def test_a_bind_whose_save_fails_leaves_no_scope_file(cc_env, tmp_path, monkeypatch):
    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    proj = tmp_path / "proj"
    proj.mkdir()

    def broken_save(data):
        raise OSError("disk full")

    monkeypatch.setattr(registry, "save", broken_save)
    with pytest.raises(OSError, match="disk full"):
        registry.bind(proj, "S-00000abc", "loc")
    assert not _state_dir(proj).exists()


def test_a_failed_rebind_restores_the_prior_scope_file(cc_env, tmp_path, monkeypatch):
    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    proj = tmp_path / "proj"
    proj.mkdir()
    registry.bind(proj, "S-00000abc", "loc")
    before = (_state_dir(proj) / "scope-id").read_bytes()

    def broken_save(data):
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(registry, "save", broken_save)
        with pytest.raises(OSError):
            registry.bind(proj, "S-000089ab", "loc")
    assert (_state_dir(proj) / "scope-id").read_bytes() == before
    b = registry.binding_for(proj)
    assert b.bound and b.scope == "scope/S-00000abc"


def test_force_removing_a_graph_unbinds_its_directories(cc_env, tmp_path, capsys):
    """`graph remove --force` left bindings to the removed graph, and
    resolve then failed for those directories instead of falling back."""
    registry.add_graph("main", {"graph_id": "local"}, make_current=True)
    registry.add_graph("old", {"graph_id": "g-example013", "aws_region": "us-east-1"})
    proj, edited = tmp_path / "proj", tmp_path / "edited"
    proj.mkdir()
    edited.mkdir()
    registry.bind(proj, "S-00000abc", "old")
    registry.bind(edited, "S-00000abc", "old")
    registry._write_scope_file(str(edited), "scope/S-000089ab")  # changed since: not ours to remove
    with pytest.raises(registry.RegistryError, match="pass --force to unbind them too"):
        registry.remove_graph("old")
    assert sorted(registry.remove_graph("old", force=True)) == sorted(
        [(os.path.realpath(proj), False), (os.path.realpath(edited), True)])
    assert cc_env.control_json()["bindings"] == {}
    assert not (_state_dir(proj) / "scope-id").exists()
    assert (_state_dir(edited) / "scope-id").exists()
    res = registry.resolve(cwd=str(proj), harness="kiro-cli", environ={})
    assert res.ok and res.alias == "main" and res.source != "binding", res.describe()


def _worker_checkout(tmp_path: Path) -> Path:
    ck = tmp_path / "ck"
    (ck / "bin").mkdir(parents=True)
    (ck / "neptune_memory").mkdir()
    (ck / "bin" / "setup").write_text("#!/bin/sh\n")
    (ck / "bin" / "worker-loop").write_text("#!/bin/sh\n")
    return ck


@pytest.mark.parametrize("prefix, want", [
    (["/lib64/ld-linux-x86-64.so.2", "--library-path", "/rt/lib"], True),
    (["/lib/ld-linux-aarch64.so.1", "--library-path=/rt/lib", "--inhibit-cache", "--argv0", "python3"], True),
    (["/lib/ld-musl-x86_64.so.1"], True),
    (["/lib64/ld64.so.2", "--library-path", "/rt/lib"], True),     # ppc64le
    (["/lib/ld-musl-mips-sf.so.1"], True),
    (["/lib64/ld-linux-x86-64.so.2", "--list"], False),        # lists libraries, runs nothing
    (["/lib64/ld-linux-x86-64.so.2", "--verify"], False),
    (["ld-linux-x86-64.so.2", "--library-path", "/rt/lib"], False),  # loader path must be absolute
    (["/tmp/ld-linux-x86-64.so.2.evil"], False),
])
def test_a_worker_started_through_its_dynamic_loader_is_recognized(tmp_path, prefix, want):
    """A Python started through its dynamic loader reports
    ``[ld-linux…so.2, --library-path, <dir>, <python>, <script>, …]``."""
    ck = _worker_checkout(tmp_path)
    argv = [*prefix, "/rt/real/python3.12", str(ck / "bin" / "worker-loop"), "--task", "T-1"]
    assert registry._is_worker_loop_argv(argv) is want


def test_the_loader_form_still_needs_python_and_the_worker_script(tmp_path):
    ck = _worker_checkout(tmp_path)
    ld = ["/lib64/ld-linux-x86-64.so.2", "--library-path", "/rt/lib"]
    assert not registry._is_worker_loop_argv([*ld, "/usr/bin/vim", str(ck / "bin" / "worker-loop")])
    assert not registry._is_worker_loop_argv([*ld, "/rt/python3", str(ck / "bin" / "setup")])
    assert not registry._is_worker_loop_argv(ld)
    assert not registry._is_worker_loop_argv(["/lib64/ld-linux-x86-64.so.2", "--library-path"])


def test_telemetry_lag_does_not_follow_symlinks(cc_env, tmp_path, monkeypatch):
    """A symlinked subdirectory or
    file below the telemetry root must not make the walk measure files outside
    it. The root itself may be a symlink (another volume): the telemetry
    writer and the uploader both follow it."""
    from neptune_memory.control import services

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "big.jsonl").write_text("x" * 1000)
    tel = tmp_path / "telemetry"
    (tel / "local").mkdir(parents=True)
    (tel / "local" / "a.jsonl").write_text("abc")
    (tel / "linked-dir").symlink_to(outside, target_is_directory=True)
    (tel / "local" / "linked.jsonl").symlink_to(outside / "big.jsonl")
    monkeypatch.setenv("NEPTUNE_MEMORY_TELEMETRY_DIR", str(tel))
    lag = services.telemetry_lag()
    assert lag["present"] and lag["files"] == 1 and lag["pending_bytes"] == 3, lag
    linked_root = tmp_path / "linked-root"
    linked_root.symlink_to(tel, target_is_directory=True)
    monkeypatch.setenv("NEPTUNE_MEMORY_TELEMETRY_DIR", str(linked_root))
    lag = services.telemetry_lag()
    assert lag["present"] and lag["files"] == 1 and lag["pending_bytes"] == 3, lag
    row = {r["name"]: r for r in services.doctor_rows()}["telemetry upload"]
    assert row["status"] == "ok" and "1 file(s)" in row["detail"]


def test_ask_prompts_on_the_given_stream(monkeypatch, capsys):
    """Under --json a prompt goes to stderr, never into the JSON on stdout."""
    from neptune_memory.control import output

    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    assert output.ask("apply? [y/N] ", stream=sys.stderr) == "y"
    got = capsys.readouterr()
    assert got.out == "" and got.err == "apply? [y/N] "
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    with pytest.raises(EOFError):
        output.ask("again? ", stream=sys.stderr)


# =======================================================
def _bound_proj(tmp_path, alias="old", scope="S-00000abc"):
    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    registry.bind(proj, scope, alias)
    return proj


def _two_graphs():
    registry.add_graph("main", {"graph_id": "local"}, make_current=True)
    registry.add_graph("old", {"graph_id": "g-example013", "aws_region": "us-east-1"})


def test_force_remove_keeps_a_file_another_record_names(cc_env, tmp_path):
    """MAJOR-1: a second record for the same directory (another spelling of
    it) relies on the scope-id file; force-removing the first graph must not
    delete it and silently turn that binding off."""
    _two_graphs()
    proj = _bound_proj(tmp_path, alias="main")
    rec = dict(cc_env.control_json()["bindings"][os.path.realpath(proj)], graph="old")
    registry.mutate(lambda d: d["bindings"].update({os.path.realpath(proj) + "/.": rec}))
    registry.remove_graph("old", force=True)
    assert registry.binding_for(proj).bound


@pytest.mark.skipif(not os.path.exists(str(Path(__file__).resolve()).swapcase()),
                    reason="needs a case-insensitive filesystem")
def test_force_remove_keeps_a_case_variant_binding(cc_env, tmp_path):
    """MAJOR-1 as reported: on APFS /w/Proj and /w/proj are two keys, one file."""
    _two_graphs()
    proj = tmp_path / "Proj"
    proj.mkdir()
    registry.bind(proj, "S-00000abc", "old")
    other = Path(str(proj)[:-4] + "proj")
    registry.bind(other, "S-00000abc", "main")
    registry.remove_graph("old", force=True)
    assert registry.binding_for(other).bound


def test_force_remove_never_deletes_through_a_swapped_state_dir(cc_env, tmp_path, monkeypatch):
    """MAJOR-2: the state dir swapped for a symlink between the scope check
    and the unlink must not get another directory's scope-id deleted."""
    from neptune_memory import run_scope

    _two_graphs()
    proj = _bound_proj(tmp_path)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "scope-id").write_text("not-a-scope-at-all\n")
    state = proj / "neptune-memory-state"

    def swap():
        state.rename(tmp_path / "moved-state")
        state.symlink_to(victim, target_is_directory=True)

    real_read_scope_id = run_scope.read_scope_id
    real_read_entry = getattr(registry, "_read_entry", None)
    done = []

    def read_scope_id_then_swap(d):
        out = real_read_scope_id(d)
        if not done:
            done.append(1)
            swap()
        return out

    def read_entry_then_swap(dfd, limit):
        out = real_read_entry(dfd, limit)
        if not done:
            done.append(1)
            swap()
        return out

    monkeypatch.setattr(run_scope, "read_scope_id", read_scope_id_then_swap)
    if real_read_entry is not None:
        monkeypatch.setattr(registry, "_read_entry", read_entry_then_swap)
    registry.remove_graph("old", force=True)
    assert done and (victim / "scope-id").read_text() == "not-a-scope-at-all\n"


def test_unbind_never_deletes_through_a_symlinked_state_dir(cc_env, tmp_path):
    """MAJOR-2, the same pattern in unbind."""
    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    proj = tmp_path / "proj"
    proj.mkdir()
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "scope-id").write_text("scope/S-00000abc\n")
    (proj / "neptune-memory-state").symlink_to(victim, target_is_directory=True)
    registry.unbind(proj)
    assert (victim / "scope-id").exists()


def test_a_failed_bind_does_not_undo_a_later_bind(cc_env, tmp_path, monkeypatch):
    """MINOR-3: the failed bind's restore ran after the registry lock, so a
    bind of the same directory that landed in between was undone."""
    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    proj = tmp_path / "proj"
    proj.mkdir()
    real_save, real_restore = registry.save, registry._restore_scope_file

    def broken_save(data):
        raise OSError("disk full")

    def restore_after_another_bind(*a, **kw):
        monkeypatch.setattr(registry, "save", real_save)
        registry.bind(proj, "S-000089ab", "loc")  # someone else's bind, in the gap
        return real_restore(*a, **kw)

    monkeypatch.setattr(registry, "save", broken_save)
    monkeypatch.setattr(registry, "_restore_scope_file", restore_after_another_bind)
    with pytest.raises(OSError, match="disk full"):
        registry.bind(proj, "S-00000abc", "loc")
    b = registry.binding_for(proj)
    assert b.bound and b.scope == "scope/S-000089ab", b


@pytest.mark.parametrize("entry", ["symlink", "fifo", "oversized"])
def test_bind_refuses_a_scope_id_entry_it_could_not_put_back(cc_env, tmp_path, entry):
    """MINOR-4: binding over a symlink, FIFO or oversized entry replaced it,
    and a failed bind then left nothing: an `untrusted` stop became
    inheritance. Such an entry is refused, untouched."""
    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    parent = tmp_path / "parent"
    proj = parent / "nested"
    (proj / "neptune-memory-state").mkdir(parents=True)
    (proj / "sub").mkdir()
    registry.bind(parent, "S-00000abc", "loc")
    sid = proj / "neptune-memory-state" / "scope-id"
    if entry == "symlink":
        sid.symlink_to(tmp_path / "elsewhere")
    elif entry == "fifo":
        os.mkfifo(sid)
    else:
        sid.write_text("x" * 8192)

    def stops_the_walk():  # the parent's binding is not inherited
        return not registry.binding_for(proj).bound and registry.binding_for(proj / "sub").state == "untrusted"

    assert stops_the_walk()
    with pytest.raises(registry.RegistryError, match="remove it, then bind again"):
        registry.bind(proj, "S-000089ab", "loc")
    assert os.path.lexists(sid) and stops_the_walk()


def test_a_failed_rebind_restores_the_prior_mode(cc_env, tmp_path, monkeypatch):
    """The restore puts back the prior file's mode too: a group-writable file
    the reader rejects must not come back as a trusted 0600 one."""
    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    proj = tmp_path / "proj"
    proj.mkdir()
    registry.bind(proj, "S-00000abc", "loc")
    sid = proj / "neptune-memory-state" / "scope-id"
    os.chmod(sid, 0o664)

    def broken_save(data):
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(registry, "save", broken_save)
        with pytest.raises(OSError):
            registry.bind(proj, "S-000089ab", "loc")
    assert sid.stat().st_mode & 0o777 == 0o664
    assert registry.binding_for(proj).state == "changed"  # as before the failed bind


def _finishes(fn, timeout=5.0):
    """Run *fn* in a thread; ``(finished, result)``."""
    import threading

    box = {}
    t = threading.Thread(target=lambda: box.setdefault("r", fn()), daemon=True)
    t.start()
    t.join(timeout)
    return not t.is_alive(), box.get("r")


def _unblock_fifo(path):
    """Release a reader blocked opening the FIFO at *path* (old code)."""
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
    except OSError:
        pass


def test_telemetry_lag_does_not_block_on_a_fifo_cursor_file(cc_env, tmp_path, monkeypatch):
    """MINOR-5: upload-cursors.json was read following symlinks and could be a
    FIFO that hangs `doctor`."""
    from neptune_memory.control import services

    tel = tmp_path / "telemetry"
    (tel / "local").mkdir(parents=True)
    (tel / "local" / "a.jsonl").write_text("abc")
    fifo = tel / "upload-cursors.json"
    os.mkfifo(fifo)
    monkeypatch.setenv("NEPTUNE_MEMORY_TELEMETRY_DIR", str(tel))
    try:
        done, lag = _finishes(services.telemetry_lag)
        assert done, "telemetry_lag blocked on a FIFO cursor file"
        assert lag["present"] and lag["pending_bytes"] == 3
    finally:
        _unblock_fifo(fifo)


def test_telemetry_lag_ignores_a_symlinked_cursor_file(cc_env, tmp_path, monkeypatch):
    from neptune_memory.control import services

    tel = tmp_path / "telemetry"
    (tel / "local").mkdir(parents=True)
    f = tel / "local" / "a.jsonl"
    f.write_text("abc")
    elsewhere = tmp_path / "cursors.json"
    elsewhere.write_text(json.dumps({os.path.realpath(f): 3}))
    (tel / "upload-cursors.json").symlink_to(elsewhere)
    monkeypatch.setenv("NEPTUNE_MEMORY_TELEMETRY_DIR", str(tel))
    lag = services.telemetry_lag()
    assert lag["pending_bytes"] == 3 and lag["cursor_age_s"] is None


def test_telemetry_lag_matches_the_uploaders_cursor_keys(cc_env, tmp_path, monkeypatch):
    """bin/telemetry-upload keys cursors by the resolved path; with a symlinked
    ancestor (/tmp on macOS) every file looked pending."""
    from neptune_memory.control import services

    (tmp_path / "real" / "telemetry" / "local").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "real", target_is_directory=True)
    tel = tmp_path / "link" / "telemetry"
    f = tel / "local" / "a.jsonl"
    f.write_text("abc")
    (tel / "upload-cursors.json").write_text(json.dumps({str(f.resolve()): 3}))
    monkeypatch.setenv("NEPTUNE_MEMORY_TELEMETRY_DIR", str(tel))
    lag = services.telemetry_lag()
    assert lag["files"] == 1 and lag["pending_bytes"] == 0, lag


# =======================================================
def test_force_remove_keeps_a_trusted_tmux_scope_file(cc_env, tmp_path, capsys):
    """MAJOR 1: `trust` records a scope-id the tmux tooling wrote (the pane's
    own run state). Force-removing the graph drops the record, not the file."""
    _two_graphs()
    run = tmp_path / "run"
    run.mkdir()
    registry._write_scope_file(str(run), "scope/S-00000abc")  # what bin/tmux/nm-run-state writes
    registry.trust(run, "old")
    assert cli.main(["graph", "remove", "old", "--force", "--yes"]) == 0
    assert (run / "neptune-memory-state" / "scope-id").read_text() == "scope/S-00000abc\n"
    out = capsys.readouterr().out
    assert f"unbound {os.path.realpath(run)} (its scope-id file is kept" in out
    assert registry.binding_for(run).state == "untrusted"  # as before it was trusted


def test_a_write_that_fails_after_creating_the_state_dir_leaves_none(cc_env, tmp_path, monkeypatch):
    """MINOR 2: the snapshot was recorded only after a successful write, so a
    write failing after its own mkdir left an empty neptune-memory-state."""
    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    proj = tmp_path / "proj"
    proj.mkdir()

    def failing_write(dfd, content, mode):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(registry, "_write_scope_into", failing_write)
    with pytest.raises(OSError, match="No space left"):
        registry.bind(proj, "S-00000abc", "loc")
    assert not (proj / "neptune-memory-state").exists()


def test_without_git_a_git_checkout_is_unknown_not_usual(cc_env, tmp_path, monkeypatch):
    """MINOR 4: without git the code source read as usual (empty branch, no
    worktree), so setup and auto-bind skipped the unusual-checkout
    confirmation for a feature branch or a linked worktree."""
    from types import SimpleNamespace

    ck = tmp_path / "ck"
    ck.mkdir()
    (ck / ".git").write_text("gitdir: /elsewhere/.git/worktrees/ck\n")  # a linked worktree's .git file
    monkeypatch.setattr(checkout, "shutil", SimpleNamespace(which=lambda name, *a, **k: None), raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "no-git-here"))  # code_source's own git calls fail too
    src = _REAL_CODE_SOURCE(ck)  # cc_env replaces checkout.code_source with a usual one
    assert src.get("unknown") == "git is not installed"
    assert any("git is not installed" in n for n in checkout.unusual_notes(src))
    export = tmp_path / "export"  # a tree with no .git at all (an export or archive)
    export.mkdir()
    assert checkout.unusual_notes(_REAL_CODE_SOURCE(export)) == []


# =======================================================
@needs_git
def test_a_checkout_git_cannot_read_is_unknown_not_usual(cc_env, tmp_path):
    """With git installed but failing on the checkout
    (another user's checkout refused as dubious ownership, a worktree whose
    main repo moved), the code source read as usual and needed no acceptance."""
    ck = tmp_path / "ck"
    ck.mkdir()
    (ck / ".git").write_text("gitdir: /nonexistent/.git/worktrees/ck\n")
    src = _REAL_CODE_SOURCE(ck)
    assert src.get("unknown") == "git could not read this checkout", src
    assert any("git could not read this checkout" in n for n in checkout.unusual_notes(src))


def test_unbind_keeps_a_trusted_tmux_scope_file(cc_env, tmp_path, capsys):
    """`scope unbind` deleted a scope-id file the tmux
    tooling wrote (recorded by trust); remove_graph --force already kept it."""
    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    run = tmp_path / "run"
    run.mkdir()
    registry._write_scope_file(str(run), "scope/S-00000abc")
    registry.trust(run, "loc")
    assert cli.main(["scope", "unbind", "--dir", str(run)]) == 0
    assert (run / "neptune-memory-state" / "scope-id").read_text() == "scope/S-00000abc\n"
    assert "(its scope-id file is kept" in capsys.readouterr().out
    assert os.path.realpath(run) not in cc_env.control_json()["bindings"]


def test_doctor_shows_a_telemetry_read_error(cc_env, monkeypatch):
    """An error reading the telemetry dir showed as
    'no telemetry dir' (SKIP), hiding the error."""
    from neptune_memory.control import services

    def broken():
        raise RuntimeError("telemetry config unreadable")

    monkeypatch.setattr(services, "telemetry_base", broken)
    row = {r["name"]: r for r in services.doctor_rows()}["telemetry upload"]
    assert row["status"] == "warn" and "telemetry config unreadable" in row["detail"]


# =======================================
def test_check_with_keep_foreign_reports_another_checkouts_link_as_kept(tmp_path):
    """--check reports what an install with the same flags would do: with
    --keep-foreign, another checkout's link is kept, not drift."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    assert _launchers(bin_dir).returncode == 0
    other = _fake_checkout_ux(tmp_path / "other")
    (bin_dir / "neptune-memory-mcp").unlink()
    (bin_dir / "neptune-memory-mcp").symlink_to(other)
    r = _launchers(bin_dir, "--check", "--keep-foreign")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "kept" in r.stdout and "another checkout; --repoint to move it" in r.stdout
    assert (bin_dir / "neptune-memory-mcp").resolve() == other.resolve()  # --check changes nothing
    r = _launchers(bin_dir, "--check")
    assert r.returncode == 1 and "drifted" in r.stdout


def test_an_entry_without_a_profile_keeps_ambient_credentials():
    """An entry with no profile means ambient credentials ("(ambient
    credentials)" in graph list): the harness's AWS_PROFILE is kept, as for any
    AWS tool; only NeptuneMemory's own pin (NEPTUNE_MEMORY_AWS_PROFILE) is
    removed, so a leftover pin cannot point this graph at another profile."""
    entry = registry.validate_entry({"graph_id": "g-abc123", "aws_region": "us-east-1"})
    env = envbuild.build(entry, base={"PATH": "/usr/bin", "AWS_PROFILE": "team",
                                      "NEPTUNE_MEMORY_AWS_PROFILE": "other-graphs-profile"})
    assert env["AWS_PROFILE"] == "team"
    assert "NEPTUNE_MEMORY_AWS_PROFILE" not in env


def _outside_target(tmp_path):
    victim = tmp_path / "victim.log"
    victim.write_text("untouched\n")
    return victim


def test_open_private_append_never_follows_a_symlink(tmp_path):
    d = tmp_path / "logs"
    d.mkdir(mode=0o700)
    with fsutil.open_private_append(d / "a.log") as fh:
        fh.write(b"one\n")
    assert (d / "a.log").read_bytes() == b"one\n" and (d / "a.log").stat().st_mode & 0o777 == 0o600
    victim = _outside_target(tmp_path)
    (d / "linked.log").symlink_to(victim)
    with pytest.raises(OSError):
        fsutil.open_private_append(d / "linked.log")
    (tmp_path / "linked-dir").symlink_to(d, target_is_directory=True)
    with pytest.raises(OSError):
        fsutil.open_private_append(tmp_path / "linked-dir" / "a.log")
    assert victim.read_text() == "untouched\n"


def test_open_private_append_does_not_block_on_a_fifo(tmp_path):
    import threading

    d = tmp_path / "logs"
    d.mkdir(mode=0o700)
    os.mkfifo(d / "fifo.log")
    box = {}

    def attempt():
        try:
            fsutil.open_private_append(d / "fifo.log")
            box["r"] = "opened"
        except OSError as exc:
            box["r"] = type(exc).__name__

    t = threading.Thread(target=attempt, daemon=True)
    t.start()
    t.join(5)
    try:
        assert not t.is_alive(), "open_private_append blocked on a FIFO"
        assert box["r"] != "opened"
    finally:
        try:
            os.close(os.open(d / "fifo.log", os.O_RDONLY | os.O_NONBLOCK))
        except OSError:
            pass


def test_log_readers_never_follow_a_planted_link(cc_env, tmp_path, capsys):
    """The read side of the log rule: a link
    planted at a log path never makes a reader show another file."""
    import argparse

    from neptune_memory.control import services, status

    victim = _outside_target(tmp_path)
    part = tmp_path / "part"
    part.mkdir()
    (part / "launch.log").symlink_to(victim)
    assert services.launch_log_tail(part) == ""
    link = tmp_path / "supervisor.jsonl"
    link.symlink_to(victim)
    assert services.read_tail(link) == []
    ld = paths.log_dir()
    ld.mkdir(parents=True, exist_ok=True)
    (ld / "launch.log").symlink_to(victim)
    status.cmd_logs(argparse.Namespace(kind="launch", lines=10, follow=False, graph=""))
    out = capsys.readouterr().out
    assert "untouched" not in out and "no launch log yet" in out
    (part / "launch.log").unlink()
    (part / "launch.log").write_text("a\nb\n")
    assert services.launch_log_tail(part) == "a | b"  # a real log still reads


# =============================================
def _returns_promptly(fn, seconds=5):
    import threading

    t = threading.Thread(target=fn, daemon=True)
    t.start()
    t.join(seconds)
    return not t.is_alive()


def _release_fifo(p, flags):
    try:
        os.close(os.open(p, flags | os.O_NONBLOCK))
    except OSError:
        pass


def test_launch_log_never_hangs_on_a_planted_fifo(cc_env):
    """Every hook and every `mcp serve` start logs a line just
    before it execs; a FIFO at launch.log must never hang them."""
    ld = paths.log_dir()
    ld.mkdir(parents=True, exist_ok=True)
    os.mkfifo(ld / "launch.log")
    try:
        assert _returns_promptly(lambda: launch._log("probe")), "launch._log blocked on a FIFO"
    finally:
        _release_fifo(ld / "launch.log", os.O_RDONLY)


def test_aws_default_profile_never_overrides_the_pinned_profile(monkeypatch):
    """Botocore reads AWS_DEFAULT_PROFILE before AWS_PROFILE."""
    pinned = registry.validate_entry({"graph_id": "g-abc123", "aws_profile": "nm"})
    env = envbuild.build(pinned, base={"PATH": "/bin", "AWS_DEFAULT_PROFILE": "stale"})
    assert env["AWS_PROFILE"] == "nm" and "AWS_DEFAULT_PROFILE" not in env
    monkeypatch.setattr(envbuild, "_credential_session",
                        lambda: {"path_part": ".example-session", "child_env": ()})
    sandbox = {"AWS_SHARED_CREDENTIALS_FILE": "/Users/x/.example-session/u/credentials",
               "AWS_DEFAULT_PROFILE": "stale", "AWS_PROFILE": "x"}
    env = envbuild.build(pinned, base=sandbox)
    assert "AWS_DEFAULT_PROFILE" not in env and "AWS_PROFILE" not in env
    ambient = registry.validate_entry({"graph_id": "g-abc123"})
    env = envbuild.build(ambient, base={"PATH": "/bin", "AWS_DEFAULT_PROFILE": "team"})
    assert env["AWS_DEFAULT_PROFILE"] == "team"  # ambient credentials are the harness's own


def test_graph_add_says_the_shell_profile_is_not_recorded(cc_env, monkeypatch, capsys):
    """Verified with this shell's AWS_PROFILE, recorded without
    one: say so, and how to pin it."""
    monkeypatch.delenv("AWS_DEFAULT_PROFILE", raising=False)
    monkeypatch.setenv("AWS_PROFILE", "team")
    assert cli.main(["graph", "add", "g2", "--graph-id", "g-example014", "--region", "us-east-1",
                     "--no-verify"]) == 0
    out = capsys.readouterr().out
    assert "AWS_PROFILE=team is not seen by supervisors or the daemon" in out
    assert "--profile team --replace" in out
    assert cli.main(["graph", "add", "g3", "--graph-id", "g-example015", "--region", "us-east-1",
                     "--profile", "team", "--no-verify"]) == 0
    assert "note:" not in capsys.readouterr().out
    # Botocore takes AWS_DEFAULT_PROFILE first, so the note names it.
    monkeypatch.setenv("AWS_DEFAULT_PROFILE", "q")
    assert cli.main(["graph", "add", "g4", "--graph-id", "g-example016", "--region", "us-east-1",
                     "--no-verify"]) == 0
    out = capsys.readouterr().out
    assert "AWS_DEFAULT_PROFILE=q is not seen" in out and "--profile q --replace" in out


def test_open_private_append_refuses_a_hard_link_and_a_shared_dir(tmp_path):
    """A symlinked telemetry file is never followed."""
    d = tmp_path / "logs"
    d.mkdir(mode=0o700)
    victim = _outside_target(tmp_path)
    os.link(victim, d / "hard.log")
    with pytest.raises(OSError):
        fsutil.open_private_append(d / "hard.log")
    assert victim.read_text() == "untouched\n"
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    with pytest.raises(OSError):
        fsutil.open_private_append(shared / "a.log")
    assert not (shared / "a.log").exists()


def test_supervisor_launch_tightens_a_loose_partition_dir(cc_env, monkeypatch):
    """The partition dir is made private before its launch.log
    is opened, so the log is still kept."""
    from neptune_memory.control import services

    registry.add_graph("loc", {"graph_id": "local", "endpoint_url": "http://localhost:1"})
    calls = []
    monkeypatch.setattr(services.subprocess, "Popen", lambda argv, **kw: calls.append(kw))
    first = services.ensure_supervisor("loc")
    part = Path(first["partition"])
    part.chmod(0o777)
    calls.clear()
    assert services.ensure_supervisor("loc")["ok"]
    assert (part.stat().st_mode & 0o777) == 0o700
    assert calls and calls[0]["stdout"] is not subprocess.DEVNULL


def test_supervisor_meta_fifo_never_hangs_status(tmp_path):
    """Read_lock_meta on a planted FIFO."""
    from neptune_memory.control import services

    os.mkfifo(tmp_path / "supervisor.meta")
    box = {}
    try:
        assert _returns_promptly(lambda: box.update(m=services.read_lock_meta(tmp_path)))
        assert box["m"] == {}
    finally:
        _release_fifo(tmp_path / "supervisor.meta", os.O_WRONLY)


def test_logs_follow_prints_a_line_written_during_the_read_once(tmp_path, monkeypatch, capsys):
    """--follow advances by the bytes it read."""
    from neptune_memory.control import status

    p = tmp_path / "a.log"
    p.write_bytes(b"a\n")
    real = fsutil.open_regular_readonly

    def opener(path):
        with open(path, "ab") as fh:  # a writer appends between the size check and the read
            fh.write(b"late\n")
        return real(path)

    monkeypatch.setattr(status.fsutil, "open_regular_readonly", opener)
    pos = {p: 0}
    status._follow_step(p, None, pos)
    monkeypatch.setattr(status.fsutil, "open_regular_readonly", real)
    status._follow_step(p, None, pos)
    assert capsys.readouterr().out.splitlines() == ["a", "late"]


def test_index_status_lock_fifo_never_hangs(tmp_path, monkeypatch):
    """Index_status reads <sock>.lock without following a link
    or blocking on a FIFO (like read_lock_meta), and still reads a real pid."""
    from neptune_memory.control import services

    sock = tmp_path / "episode-index.sock"
    monkeypatch.setenv("NEPTUNE_MEMORY_EPISODE_INDEX_SOCK", str(sock))
    monkeypatch.setattr(services, "_index_unit", lambda: {})
    lock = tmp_path / "episode-index.sock.lock"
    os.mkfifo(lock)
    box = {}
    try:
        assert _returns_promptly(lambda: box.update(st=services.index_status())), \
            "index_status blocked on a FIFO lock file"
        assert box["st"]["pid"] is None
    finally:
        _release_fifo(lock, os.O_WRONLY)
    lock.unlink()
    target = tmp_path / "elsewhere"
    target.write_text("4242\n")
    lock.symlink_to(target)
    assert services.index_status()["pid"] is None  # a planted link is not followed
    lock.unlink()
    lock.write_text("4242\n")
    assert services.index_status()["pid"] == 4242


def test_backup_save_refuses_a_file_over_the_cap(cc_env, monkeypatch, tmp_path):
    """Backup.save is bounded by MAX_JSON_BYTES like the other
    readers, and an over-cap file raises UnsafePath (nothing written) so the
    caller refuses the edit rather than make it without a backup."""
    monkeypatch.setattr(fsutil, "MAX_JSON_BYTES", 16)
    small, big = tmp_path / "small.json", tmp_path / "big.json"
    small.write_bytes(b"{}\n")
    big.write_bytes(b"x" * 17)
    b = fsutil.Backup("cap")
    dest = b.save(small)
    assert dest is not None and dest.read_bytes() == b"{}\n"
    with pytest.raises(fsutil.UnsafePath):
        b.save(big)
    assert not list(paths.backups_dir().rglob("big.json")), "an over-cap file was backed up"


def test_atomic_write_fsyncs_the_parent_directory(cc_env, tmp_path, monkeypatch):
    """After os.replace the parent directory must be fsync'd,
    or a crash can lose the rename; a dir fsync the filesystem does not
    support is ignored."""
    import errno
    import stat as _stat

    real_fsync = os.fsync
    dir_fsyncs: list = []

    def spy(fd):
        if _stat.S_ISDIR(os.fstat(fd).st_mode):
            dir_fsyncs.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy)
    target = tmp_path / "cfg" / "x.json"
    fsutil.atomic_write_text(target, "{}\n", own=False)
    assert target.read_text() == "{}\n"
    assert dir_fsyncs, "parent directory was never fsync'd"

    def unsupported(fd):
        if _stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "Invalid argument")
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", unsupported)
    fsutil.atomic_write_text(target, "{\"a\": 1}\n", own=False)
    assert target.read_text() == "{\"a\": 1}\n"


def test_read_regular_bytes_survives_short_reads(tmp_path, monkeypatch):
    """A single os.read may return a short chunk; the reader
    must loop to EOF (still detecting an oversize file), not truncate."""
    real_read = os.read
    monkeypatch.setattr(os, "read", lambda fd, n: real_read(fd, min(n, 3)))
    p = tmp_path / "pid"
    p.write_bytes(b"0123456789")
    assert fsutil.read_regular_bytes(p, 10) == b"0123456789"
    assert fsutil.read_regular_bytes(p, 9) is None


def test_parse_json_stdout_ignores_trailing_log_lines():
    """A multi-line JSON answer followed by a log line (before
    or after leading noise) still parses; only the first document counts."""
    doc = json.dumps({"ok": True, "n": [1, 2]}, indent=2)
    assert pkgcli._parse_json_stdout(doc + "\nINFO done") == {"ok": True, "n": [1, 2]}
    assert pkgcli._parse_json_stdout("WARN x\n" + doc + "\nINFO done\n{bad") == {
        "ok": True, "n": [1, 2]}
    # The existing forms still parse.
    assert pkgcli._parse_json_stdout(doc) == {"ok": True, "n": [1, 2]}
    assert pkgcli._parse_json_stdout("log\n" + doc) == {"ok": True, "n": [1, 2]}
    with pytest.raises(ValueError):
        pkgcli._parse_json_stdout("no json here")


@pytest.mark.parametrize("kind", ["symlink", "unreadable"])
def test_locked_refuses_when_another_writers_lock_cannot_open(tmp_path, kind):
    """Another writer's lock file that is present but cannot be
    opened (planted symlink → ELOOP, EACCES) refuses the write with an
    UnsafePath naming the file — never skipped (that would race the writer)."""
    if kind == "unreadable" and os.geteuid() == 0:
        pytest.skip("root opens a 0000 file")
    theirs = tmp_path / "kc" / ".wiring.lock"
    theirs.parent.mkdir()
    if kind == "symlink":
        theirs.symlink_to(tmp_path / "elsewhere")
    else:
        theirs.write_text("")
        theirs.chmod(0o000)
    target = tmp_path / "agents"
    target.mkdir()
    ran = []
    try:
        with pytest.raises(fsutil.UnsafePath) as ei:
            with fsutil.locked(target, extra_lock_files=(theirs,)):
                ran.append(1)
    finally:
        if kind == "unreadable":
            theirs.chmod(0o600)
    assert not ran and str(theirs) in str(ei.value)
    # Our own lock was released: a later lock on the same target works.
    with fsutil.locked(target):
        pass


def test_ensure_private_dir_makes_every_created_component_0700(tmp_path):
    """Path.mkdir(parents=True, mode=0o700) applies the mode to
    the leaf only; every component ensure_private_dir CREATES must be 0700
    (under umask 022). An existing component is left alone."""
    base = tmp_path / "exists"
    base.mkdir()
    base.chmod(0o755)
    old = os.umask(0o022)
    try:
        fsutil.ensure_private_dir(base / "a" / "b" / "c")
    finally:
        os.umask(old)
    modes = {n: oct((base.joinpath(*p)).stat().st_mode & 0o777)
             for n, p in {"a": ("a",), "b": ("a", "b"), "c": ("a", "b", "c")}.items()}
    assert modes == {"a": "0o700", "b": "0o700", "c": "0o700"}
    assert oct(base.stat().st_mode & 0o777) == "0o755"


# ======================================================= USI
# Since USI (mainline 2.41.19) the MCP server and the stop hook refuse to run
# without {cwd}/neptune-memory-state/session-id, and the launcher is what must
# guarantee it (session.py). Each test failed on revision 11's launcher, which
# wrote no session file.


def _exec_probe(monkeypatch, cwd: Path, harness="kiro-cli", agent="") -> dict:
    """Run mcp_serve in *cwd* up to its exec; record what the exec would see."""
    seen = {}

    def fake_execve(path, argv, env):
        from neptune_memory import session_identity as si

        seen.update(argv=argv, env=env, sid=si.read_session_id(str(cwd)))
        raise OSError("stop here")

    monkeypatch.setattr(launch.os, "execve", fake_execve)
    monkeypatch.chdir(cwd)
    seen["rc"] = launch.mcp_serve(harness=harness, agent=agent)
    return seen


def _serve_ready(cc_env, tmp_path, monkeypatch) -> Path:
    _local()
    root = _fake_checkout(tmp_path)
    monkeypatch.setattr(launch.paths, "checkout_root", lambda: root)
    monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(tmp_path / "no-workspace.json"))
    work = tmp_path / "work"
    work.mkdir()
    return work


def test_global_install_resolves_identity_per_bound_dir_for_both_harnesses(cc_env, tmp_path, monkeypatch):
    """With one install outside the
    user's repos (the control center's global layout) and two bound dirs:
    - each harness gets its own SoftwareAgent name (Claude Code was "kiro-cli");
    - both harnesses in one dir share that dir's one session and scope;
    - a Claude Code hook whose payload cwd is a subdirectory (the agent ran
      `cd`) keys on CLAUDE_PROJECT_DIR: same session as the server, no second
      session file, NEPTUNE_MEMORY_PROJECT_DIR exported, child runs in the root;
    - nothing is written into the install."""
    from neptune_memory import session_identity as si

    _serve_ready(cc_env, tmp_path, monkeypatch)
    root = launch.paths.checkout_root()
    for k in ("NEPTUNE_MEMORY_AGENT_NAME", "CLAUDE_PROJECT_DIR", "NEPTUNE_MEMORY_PROJECT_DIR"):
        monkeypatch.delenv(k, raising=False)
    dirs = {}
    for name, scope in (("A", "S-0000aaaa"), ("B", "S-0000bbbb")):
        d = tmp_path / "repos" / name
        (d / "sub").mkdir(parents=True)
        registry.bind(d, scope, "local")
        dirs[name] = (d, scope)
    before = sorted(os.listdir(root))
    sids = {}
    for name, (d, scope) in dirs.items():
        kiro = _exec_probe(monkeypatch, d, harness="kiro-cli", agent="NeptuneMemory")
        claude = _exec_probe(monkeypatch, d, harness="claude-code")
        assert kiro["env"]["NEPTUNE_MEMORY_AGENT_NAME"] == "NeptuneMemory"
        assert claude["env"]["NEPTUNE_MEMORY_AGENT_NAME"] == "claude-code"
        assert kiro["sid"] and kiro["sid"] == claude["sid"] == si.read_session_id(str(d))
        for seen in (kiro, claude):
            assert seen["env"]["NEPTUNE_MEMORY_SCOPE_ID"].endswith(scope)
            assert seen["env"]["NEPTUNE_MEMORY_SCOPE_DECIDED"] == "1"
            assert "NEPTUNE_MEMORY_SESSION_ID" not in seen["env"]
        sids[name] = kiro["sid"]
    assert sids["A"] != sids["B"]

    children = []

    class _P:
        returncode, stdout, stderr = 0, b"", b""

    def fake_run(argv, **kw):
        children.append(kw)
        return _P()

    monkeypatch.setattr(launch.subprocess, "run", fake_run)
    monkeypatch.setattr(launch, "_host_owns_capture", lambda: False)
    a, a_scope = dirs["A"]
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(a))
    doc = {"cwd": str(a / "sub"), "prompt": "hi", "session_id": "claude-sess-1"}
    launch.run_hook("prompt", harness="claude-code", stdin=io.StringIO(json.dumps(doc)), stdout=io.StringIO())
    (kw,) = children
    assert kw["cwd"] == str(a)
    assert kw["env"]["NEPTUNE_MEMORY_PROJECT_DIR"] == str(a)
    assert kw["env"]["NEPTUNE_MEMORY_AGENT_NAME"] == "claude-code"
    assert kw["env"]["NEPTUNE_MEMORY_SCOPE_ID"].endswith(a_scope)
    assert not (a / "sub" / si.STATE_DIR_NAME).exists()
    assert si.read_session_id(str(a)) == sids["A"]
    # kiro-cli keeps the payload cwd and gets no Claude variables.
    monkeypatch.delenv("CLAUDE_PROJECT_DIR")
    b, _ = dirs["B"]
    launch.run_hook("prompt", harness="kiro-cli", agent="NeptuneMemory",
                    stdin=io.StringIO(json.dumps({"cwd": str(b), "prompt": "hi"})), stdout=io.StringIO())
    kw = children[-1]
    assert kw["cwd"] == str(b) and "NEPTUNE_MEMORY_PROJECT_DIR" not in kw["env"]
    assert si.read_session_id(str(b)) == sids["B"]
    assert sorted(os.listdir(root)) == before


@pytest.mark.parametrize("event", ["prompt", "stop", "tool-pre", "tool-post"])
def test_kiro_hooks_attribute_to_the_agent_the_server_uses(cc_env, tmp_path, monkeypatch, event):
    """``mcp serve`` names the kiro-cli server's SoftwareAgent after the
    agent stem, but the hooks set
    NEPTUNE_MEMORY_AGENT_NAME only for Claude Code, so a kiro-cli stop hook
    MERGEd the same Session to "kiro-cli" too. Every kiro hook event now
    carries the server's name; a worker's inherited name is kept."""
    _serve_ready(cc_env, tmp_path, monkeypatch)
    hooks = launch.paths.checkout_root() / "hooks"
    hooks.mkdir(exist_ok=True)
    for name in launch.EVENT_SCRIPTS[event]:
        (hooks / name).touch()  # every script of the event (the fake checkout has only some)
    monkeypatch.delenv("NEPTUNE_MEMORY_AGENT_NAME", raising=False)
    d = tmp_path / "repos" / "k"
    d.mkdir(parents=True)
    registry.bind(d, "S-0000cccc", "local")
    server = _exec_probe(monkeypatch, d, harness="kiro-cli", agent="NeptuneMemory")
    children = []

    class _P:
        returncode, stdout, stderr = 0, b"", b""

    monkeypatch.setattr(launch.subprocess, "run", lambda argv, **kw: children.append(kw) or _P())
    monkeypatch.setattr(launch, "_host_owns_capture", lambda: False)
    kiro_event = {"prompt": "userPromptSubmit", "stop": "stop", "tool-pre": "preToolUse",
                  "tool-post": "postToolUse"}[event]
    payload = {"hook_event_name": kiro_event, "cwd": str(d), "prompt": "hi", "tool_name": "fs_read",
               "tool_input": {}}
    launch.run_hook(event, harness="kiro-cli", agent="NeptuneMemory",
                    stdin=io.StringIO(json.dumps(payload)), stdout=io.StringIO())
    assert len(children) == len(launch.EVENT_SCRIPTS[event]), event
    for kw in children:
        assert kw["env"]["NEPTUNE_MEMORY_AGENT_NAME"] == server["env"]["NEPTUNE_MEMORY_AGENT_NAME"] \
            == "NeptuneMemory", event
    children.clear()
    monkeypatch.setenv("NEPTUNE_MEMORY_AGENT_NAME", "NeptuneMemoryWorker")
    launch.run_hook(event, harness="kiro-cli", agent="NeptuneMemory",
                    stdin=io.StringIO(json.dumps(payload)), stdout=io.StringIO())
    assert {kw["env"]["NEPTUNE_MEMORY_AGENT_NAME"] for kw in children} == {"NeptuneMemoryWorker"}


def test_mcp_serve_writes_the_session_file_before_the_server_starts(cc_env, tmp_path, monkeypatch):
    from neptune_memory import session_identity as si

    work = _serve_ready(cc_env, tmp_path, monkeypatch)
    first = _exec_probe(monkeypatch, work)
    assert first.get("sid"), first  # the file existed when the server would have started
    assert si.valid_state_file_id(first["sid"]) and len(first["sid"]) == len("s-") + 12
    d = work / si.STATE_DIR_NAME
    assert oct(os.stat(d).st_mode & 0o777) == "0o700"
    assert "NEPTUNE_MEMORY_SESSION_ID" not in first["env"]  # the file is the ONE copy
    # A re-spawn in the same run directory keeps the session.
    assert _exec_probe(monkeypatch, work)["sid"] == first["sid"]


def test_mcp_serve_takes_a_tmux_fleet_entrys_session(cc_env, tmp_path, monkeypatch):
    work = _serve_ready(cc_env, tmp_path, monkeypatch)
    ws = tmp_path / "workspace.json"
    ws.write_text(json.dumps({"windows": [{"label": "w1", "directory": str(work),
                                           "session_id": "session/s-0123456789ab"}]}))
    monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(ws))
    assert _exec_probe(monkeypatch, work)["sid"] == "s-0123456789ab"


def test_mcp_serve_never_mints_when_workspace_json_is_unreadable(cc_env, tmp_path, monkeypatch):
    """The directory may be a fleet entry: minting would fork its identity."""
    work = _serve_ready(cc_env, tmp_path, monkeypatch)
    ws = tmp_path / "workspace.json"
    ws.write_text("{not json")
    monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(ws))
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        seen = _exec_probe(monkeypatch, work)
    assert seen["rc"] == launch.EX_CONFIG and "argv" not in seen
    assert "not minting" in err.getvalue()
    assert not (work / "neptune-memory-state" / "session-id").exists()


def test_mcp_serve_never_writes_a_workers_session(cc_env, tmp_path, monkeypatch):
    """worker-loop writes the run dir's file before it spawns the agent."""
    work = _serve_ready(cc_env, tmp_path, monkeypatch)
    monkeypatch.setattr(launch, "_worker_decision", lambda harness: True)
    seen = _exec_probe(monkeypatch, work)
    assert "argv" in seen and seen["sid"] is None
    assert not (work / "neptune-memory-state").exists()


def test_concurrent_spawns_in_one_directory_mint_one_session(cc_env, tmp_path):
    """Contention is forced: every process passes the unlocked read before any
    of them writes (a barrier file plus a slowed lookup), so without the lock
    they would mint different ids."""
    work = tmp_path / "work"
    work.mkdir()
    gate = tmp_path / "go"
    code = ("import os, sys, time; sys.path.insert(0, %r)\n"
            "from neptune_memory.control import session\n"
            "real = session._fleet_entry\n"
            "def slow(cwd):\n"
            "    while not os.path.exists(%r): time.sleep(0.01)\n"
            "    time.sleep(0.2)\n"
            "    return real(cwd)\n"
            "session._fleet_entry = slow\n"
            "print(session.ensure(%r)[0])\n") % (str(REPO), str(gate), str(work))
    env = {**os.environ, "NEPTUNE_MEMORY_WORKSPACE": str(tmp_path / "none.json")}
    procs = [subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, env=env) for _ in range(8)]
    time.sleep(1.0)
    gate.write_text("go")
    outs = [p.communicate(timeout=60) for p in procs]
    assert all(p.returncode == 0 for p in procs), [o[1][-300:] for o in outs]
    assert len({o[0].strip() for o in outs}) == 1, outs


@needs_git
def test_a_session_file_the_launcher_writes_in_an_unbound_repo_is_git_excluded(cc_env, tmp_path, monkeypatch):
    """In a fresh, unbound git repo the launcher's
    session file showed up as untracked, one `git add .` from being committed.
    The launcher adds neptune-memory-state/ to the repo's local exclude when it
    writes the file, as `scope bind` does."""
    work = _serve_ready(cc_env, tmp_path, monkeypatch)
    repo = work / "repo"
    _git_repo(repo)
    assert _exec_probe(monkeypatch, repo).get("sid")
    assert (repo / "neptune-memory-state" / "session-id").is_file()
    st = subprocess.run(["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=all"],
                        capture_output=True, text=True, check=True).stdout
    assert st == "", st
    assert "neptune-memory-state/" in (repo / ".git" / "info" / "exclude").read_text().splitlines()


@needs_git
def test_a_committed_session_file_gets_a_fresh_id_in_every_clone(cc_env, tmp_path, monkeypatch):
    """A committed session-id was kept as is, so
    every clone of the repo shared one session (the collision USI prevents).
    The committed copy gets a fresh id per clone, once: the rewrite leaves the
    file modified in git, and later spawns keep it."""
    from neptune_memory import session_identity as si

    work = _serve_ready(cc_env, tmp_path, monkeypatch)
    origin = work / "origin"
    _git_repo(origin)
    committed = si.to_iri(si.mint_session_id())
    si.write_session_file(origin, committed)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "-C", str(origin), "add", "-f", "neptune-memory-state/session-id"], check=True)
    subprocess.run([*git, "-C", str(origin), "commit", "-q", "-m", "oops"], check=True)
    clones = [work / "clone-a", work / "clone-b"]
    for c in clones:
        subprocess.run(["git", "clone", "-q", str(origin), str(c)], check=True)
        assert si.read_session_id(c) == si.short_id(committed)
    seen = [_exec_probe(monkeypatch, c)["sid"] for c in clones]
    assert si.short_id(committed) not in seen, seen
    assert seen[0] and seen[1] and seen[0] != seen[1], seen
    assert _exec_probe(monkeypatch, clones[0])["sid"] == seen[0]  # replaced once, then kept
    assert launch.session.ensure(str(clones[1])) == (seen[1], "kept")


def _committed_repo(work: Path, *, attrs: str = ""):
    """A repo with a committed session file; returns (origin, committed short id)."""
    from neptune_memory import session_identity as si

    origin = work / "origin"
    _git_repo(origin)
    committed = si.to_iri(si.mint_session_id())
    si.write_session_file(origin, committed)
    git = _GIT_ID
    if attrs:
        (origin / ".gitattributes").write_text(attrs)
        subprocess.run([*git, "-C", str(origin), "add", ".gitattributes"], check=True)
    subprocess.run([*git, "-C", str(origin), "add", "-f", "neptune-memory-state/session-id"], check=True)
    subprocess.run([*git, "-C", str(origin), "commit", "-q", "-m", "oops"], check=True)
    return origin, si.short_id(committed)


_GIT_ID = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]


@needs_git
def test_a_replaced_committed_file_is_not_forked_again_after_commit_a(cc_env, tmp_path, monkeypatch):
    """Review of 8a26720: `git commit -a` (or checkout --, stash) puts the
    committed copy back; the next spawn must return the id this directory was
    given, never a new one, so the running server's cached session survives.
    A hook alone never mints for a committed file."""
    from neptune_memory import session_identity as si

    work = _serve_ready(cc_env, tmp_path, monkeypatch)
    origin, committed = _committed_repo(work)
    clone = work / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    assert launch.session.ensure(str(clone)) == (committed, "kept")  # hook path: never forks
    ours = _exec_probe(monkeypatch, clone)["sid"]
    assert ours and ours != committed
    subprocess.run([*_GIT_ID, "-C", str(clone), "checkout", "--", "neptune-memory-state/session-id"],
                   check=True)  # the committed copy is back
    assert si.read_session_id(clone) == committed
    assert launch.session.ensure(str(clone)) == (ours, "restored")  # a hook restores ours
    assert launch.session.ensure(str(clone)) == (ours, "kept")
    subprocess.run([*_GIT_ID, "-C", str(clone), "commit", "-q", "-a", "-m", "oops again"], check=True)
    assert _exec_probe(monkeypatch, clone)["sid"] == ours  # serve keeps it too
    second = work / "second"  # a clone of that commit is still a different directory
    subprocess.run(["git", "clone", "-q", str(clone), str(second)], check=True)
    theirs = _exec_probe(monkeypatch, second)["sid"]
    assert theirs and theirs not in (ours, committed)


@needs_git
def test_a_committed_file_checked_out_with_crlf_is_still_recognised(cc_env, tmp_path, monkeypatch):
    """Review of 8a26720: with `eol=crlf` the working file differs from the
    blob byte-wise; ids are compared, so the clone still gets its own."""
    work = _serve_ready(cc_env, tmp_path, monkeypatch)
    origin, committed = _committed_repo(work, attrs="neptune-memory-state/session-id text eol=crlf\n")
    clone = work / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    assert b"\r\n" in (clone / "neptune-memory-state" / "session-id").read_bytes()
    sid = _exec_probe(monkeypatch, clone)["sid"]
    assert sid and sid != committed


@needs_git
@pytest.mark.parametrize("how", ["submodule", "nested-git", "letter-case"])
def test_a_session_file_another_repository_owns_gets_a_fresh_id(cc_env, tmp_path, monkeypatch, how):
    """_committed_id asked git about the
    exact file path, so a submodule at neptune-memory-state (only a gitlink
    in the index), a nested repository there, or the directory committed as
    Neptune-Memory-State (which macOS opens as ours) kept the shared id in
    every clone. serve replaces it once; a hook never mints."""
    from neptune_memory import session_identity as si

    work = _serve_ready(cc_env, tmp_path, monkeypatch)
    repo = work / "repo"
    _git_repo(repo)
    shared = si.to_iri(si.mint_session_id())
    si.write_session_file(repo, shared)
    state = repo / "neptune-memory-state"
    if how == "submodule":
        subprocess.run([*_GIT_ID, "-C", str(repo), "update-index", "--add", "--cacheinfo",
                        "160000,0123456789abcdef0123456789abcdef01234567,neptune-memory-state"], check=True)
    elif how == "nested-git":
        (state / ".git").write_text("gitdir: ../.git/modules/state\n")
    else:
        (repo / "Neptune-Memory-State").mkdir()
        (repo / "Neptune-Memory-State" / "Session-Id").write_text(shared + "\n")
        subprocess.run([*_GIT_ID, "-C", str(repo), "add", "-f", "Neptune-Memory-State/Session-Id"], check=True)
    assert launch.session._committed_id(str(repo)) == launch.session.COMMITTED_ANY
    assert launch.session.ensure(str(repo)) == (si.short_id(shared), "kept")  # a hook: never forks
    ours, how_ = launch.session.ensure(str(repo), replace_committed=True)
    assert how_ == "replaced" and ours != si.short_id(shared)
    assert launch.session.ensure(str(repo), replace_committed=True) == (ours, "kept")


@needs_git
def test_a_users_session_file_beside_a_committed_scope_id_is_kept(cc_env, tmp_path, monkeypatch):
    """A repository that commits only
    neptune-memory-state/scope-id made _committed_id return COMMITTED_ANY
    for the user's own untracked session-id, so serve replaced it once and
    forked the session a running server had cached. Only a gitlink, a
    nested .git or session-id itself (any case) speaks for this file."""
    from neptune_memory import session_identity as si

    work = _serve_ready(cc_env, tmp_path, monkeypatch)
    repo = work / "repo"
    _git_repo(repo)
    state = repo / "neptune-memory-state"
    state.mkdir(exist_ok=True)
    (state / "scope-id").write_text("scope/S-0000abcd\n")
    subprocess.run([*_GIT_ID, "-C", str(repo), "add", "-f", "neptune-memory-state/scope-id"], check=True)
    mine = si.to_iri(si.mint_session_id())
    si.write_session_file(repo, mine)  # untracked: the user's own
    assert launch.session._committed_id(str(repo)) is None
    assert launch.session.ensure(str(repo), replace_committed=True) == (si.short_id(mine), "kept")


@needs_git
def test_an_untracked_session_file_another_writer_made_is_kept(cc_env, tmp_path, monkeypatch):
    """bin/setup, worker-loop and nm-run-state write the file on purpose, in
    plain directories and untracked in repos: replacing those would fork the
    session a running server already cached (review of 1cd0522)."""
    from neptune_memory import session_identity as si

    work = _serve_ready(cc_env, tmp_path, monkeypatch)
    plain, repo = work / "plain", work / "repo"
    plain.mkdir()
    _git_repo(repo)
    for d in (plain, repo):
        theirs = si.to_iri(si.mint_session_id())
        si.write_session_file(d, theirs)  # as bin/setup's _ensure_session does
        assert _exec_probe(monkeypatch, d)["sid"] == si.short_id(theirs)
        assert launch.session.ensure(str(d))[1] == "kept"


@needs_git
def test_the_launchers_exclude_leaves_a_users_neptune_memory_dir_alone(cc_env, tmp_path, monkeypatch):
    """The launcher runs in any repo; only scope bind deploys neptune-memory/."""
    work = _serve_ready(cc_env, tmp_path, monkeypatch)
    repo = work / "repo"
    _git_repo(repo)
    assert _exec_probe(monkeypatch, repo).get("sid")
    assert (repo / ".git" / "info" / "exclude").read_text().splitlines().count("neptune-memory/") == 0


def test_a_hook_in_a_bound_directory_ensures_the_session_file(cc_env, tmp_path, monkeypatch):
    """The stop hook needs it too, and a hook can run before any server spawn
    in that directory. An unbound directory still gets nothing at all."""
    _local()
    root = _fake_checkout(tmp_path)
    monkeypatch.setattr(launch.paths, "checkout_root", lambda: root)
    monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(tmp_path / "none.json"))
    bound, unbound = tmp_path / "bound", tmp_path / "unbound"
    bound.mkdir()
    unbound.mkdir()
    registry.bind(str(bound), "S-00000abc", "local")
    calls = _record_hook_children(monkeypatch)
    assert _hook(bound) == 0 and len(calls) == 1
    assert (bound / "neptune-memory-state" / "session-id").is_file()
    assert _hook(unbound) == 0 and len(calls) == 1
    assert not (unbound / "neptune-memory-state").exists()


def test_a_fleet_entry_rewrites_a_stale_session_file(cc_env, tmp_path, monkeypatch):
    """The fleet entry is the authority (bin/setup's order, USI Layer
    1); a stale file left by an earlier bare-CLI run is rewritten from it."""
    from neptune_memory import session_identity as si

    work = _serve_ready(cc_env, tmp_path, monkeypatch)
    si.write_session_file(str(work), "session/s-aaaaaaaaaaaa")
    ws = tmp_path / "workspace.json"
    ws.write_text(json.dumps({"windows": [{"label": "w1", "directory": str(work),
                                           "session_id": "session/s-0123456789ab"}]}))
    monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(ws))
    assert _exec_probe(monkeypatch, work)["sid"] == "s-0123456789ab"


def test_a_hook_never_writes_the_session_readers_warnings_to_stderr(cc_env, tmp_path, monkeypatch, capfd):
    """Session_identity logs a warning for a malformed (or unsafe)
    session file, and with no logging configured that reached the hook's
    stderr. It goes to launch.log; the file is then replaced."""
    from neptune_memory import session_identity as si

    _local()
    root = _fake_checkout(tmp_path)
    monkeypatch.setattr(launch.paths, "checkout_root", lambda: root)
    monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(tmp_path / "none.json"))
    bound = tmp_path / "bound"
    bound.mkdir()
    registry.bind(str(bound), "S-00000abc", "local")
    (bound / "neptune-memory-state" / "session-id").write_text("not-a-session\n")
    _record_hook_children(monkeypatch)
    import logging

    # As in a real hook process: no handler, so logging's last resort prints to
    # stderr (pytest's own capture handler would otherwise swallow it).
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    capfd.readouterr()
    assert _hook(bound) == 0
    assert capfd.readouterr().err == ""
    assert si.read_session_id(str(bound))
    assert "malformed session file" in (paths.log_dir() / "launch.log").read_text()


# ================================================


def test_a_non_worker_turn_never_passes_neptune_task_id(cc_env, tmp_path, monkeypatch):
    """_worker_decision ruled the turn interactive but the variable
    still reached the server and hooks, which link the session to that task."""
    work = _serve_ready(cc_env, tmp_path, monkeypatch)
    monkeypatch.setenv("NEPTUNE_TASK_ID", "T-00000abc")
    monkeypatch.setattr(registry, "worker_ancestor", lambda start_pid=None: False)
    seen = _exec_probe(monkeypatch, work)
    assert "NEPTUNE_TASK_ID" not in seen["env"]
    registry.bind(str(work), "S-00000abc", "local")
    calls = _record_hook_children(monkeypatch)
    assert _hook(work) == 0 and len(calls) == 1
    assert "NEPTUNE_TASK_ID" not in calls[0]


def test_a_worker_turn_keeps_neptune_task_id(cc_env, tmp_path, monkeypatch):
    work = _serve_ready(cc_env, tmp_path, monkeypatch)
    monkeypatch.setenv("NEPTUNE_TASK_ID", "T-00000abc")
    monkeypatch.setattr(launch, "_worker_decision", lambda harness: True)
    assert _exec_probe(monkeypatch, work)["env"].get("NEPTUNE_TASK_ID") == "T-00000abc"


def test_7z31_a_non_worker_hook_drops_an_inherited_worker_marker(cc_env, tmp_path, monkeypatch):
    """The hook child of an interactive turn gets the directory's
    scope (NEPTUNE_MEMORY_SCOPE_ID) but never the worker marker, even when the
    launcher inherited one; the prompt hook then reads it as the owner's turn."""
    work = _serve_ready(cc_env, tmp_path, monkeypatch)
    monkeypatch.setenv("NEPTUNE_WORKER_MODE", "1")
    monkeypatch.setattr(registry, "worker_ancestor", lambda start_pid=None: False)
    registry.bind(str(work), "S-00000abc", "local")
    calls = _record_hook_children(monkeypatch)
    assert _hook(work) == 0 and len(calls) == 1
    assert "NEPTUNE_WORKER_MODE" not in calls[0]
    assert calls[0].get("NEPTUNE_MEMORY_SCOPE_ID"), calls[0].get("NEPTUNE_MEMORY_SCOPE_ID")


def test_7z31_a_worker_hook_carries_the_worker_marker(cc_env, tmp_path, monkeypatch):
    """The launcher's own worker decision sets NEPTUNE_WORKER_MODE=1 for the
    hook child, whether or not the variable was inherited."""
    work = _serve_ready(cc_env, tmp_path, monkeypatch)
    monkeypatch.delenv("NEPTUNE_WORKER_MODE", raising=False)
    monkeypatch.setenv("NEPTUNE_TASK_ID", "T-00000abc")
    monkeypatch.setenv("NEPTUNE_MEMORY_SCOPE_ID", "S-00000abc")
    monkeypatch.setattr(launch, "_worker_decision", lambda harness: True)
    calls = _record_hook_children(monkeypatch)
    assert _hook(work) == 0 and len(calls) == 1
    assert calls[0].get("NEPTUNE_WORKER_MODE") == "1"


# ================================================ Claude Code hooks


def _7z32_hook_env(cc_env, tmp_path, monkeypatch, harness):
    work = _serve_ready(cc_env, tmp_path, monkeypatch)
    monkeypatch.setattr(registry, "worker_ancestor", lambda start_pid=None: False)
    registry.bind(str(work), "S-00000abc", "local")
    calls = _record_hook_children(monkeypatch)
    assert _hook(work, harness=harness) == 0 and len(calls) == 1
    return calls[0]


def test_7z32_a_claude_code_hook_is_told_it_is_claude_code(cc_env, tmp_path, monkeypatch):
    """The hook scripts tell Claude Code from kiro-cli by NEPTUNE_MEMORY_CLIENT
    (kiro-cli V3 sends the same event names). bin/setup's own Claude hook
    commands set it; the control-center launcher did not."""
    monkeypatch.delenv("NEPTUNE_MEMORY_CLIENT", raising=False)
    env = _7z32_hook_env(cc_env, tmp_path, monkeypatch, "claude-code")
    assert env.get("NEPTUNE_MEMORY_CLIENT") == "claude-code"


@pytest.mark.parametrize("inherited", [None, "something-else"])
def test_7z32_a_kiro_cli_hook_environment_is_unchanged(cc_env, tmp_path, monkeypatch, inherited):
    """kiro-cli is told apart by the variable being absent: its hook child
    gets none, and an inherited value passes through as before."""
    if inherited is None:
        monkeypatch.delenv("NEPTUNE_MEMORY_CLIENT", raising=False)
    else:
        monkeypatch.setenv("NEPTUNE_MEMORY_CLIENT", inherited)
    env = _7z32_hook_env(cc_env, tmp_path, monkeypatch, "kiro-cli")
    assert env.get("NEPTUNE_MEMORY_CLIENT") == inherited


@pytest.mark.parametrize("harness,saved", [("claude-code", False), ("kiro-cli", True)])
def test_7z32_a_claude_task_notification_is_not_a_prompt(cc_env, tmp_path, monkeypatch,
                                                         harness, saved):
    """The real prompt hook, given the client and agent variables the launcher
    passes: under Claude Code a ``<task-notification>`` turn (Claude hands
    Claude the notice of a finished background task) is not saved as the
    user's prompt; a kiro-cli turn with the same text still is."""
    monkeypatch.delenv("NEPTUNE_MEMORY_CLIENT", raising=False)
    run = subprocess.run  # _record_hook_children fakes subprocess.run itself
    (tmp_path / "w").mkdir()
    child = _7z32_hook_env(cc_env, tmp_path / "w", monkeypatch, harness)
    proj = tmp_path / "proj"
    proj.mkdir()
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path / "home"),
           "TMPDIR": os.environ.get("TMPDIR", "/tmp"), "LANG": "C.UTF-8"}
    env.update({k: child[k] for k in ("NEPTUNE_MEMORY_CLIENT", "NEPTUNE_MEMORY_AGENT")
                if k in child})
    notice = "<task-notification>\n<task-id>b1</task-id>\n</task-notification>"
    hook = Path(REPO) / "hooks" / "userPromptSubmit"
    r = run([sys.executable, str(hook)], cwd=str(proj), env=env, timeout=60,
                       input=json.dumps({"hook_event_name": "UserPromptSubmit", "cwd": str(proj),
                                         "prompt": notice, "session_id": "s"}),
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    state = proj / "neptune-memory-state" / child["NEPTUNE_MEMORY_AGENT"]
    got = [json.loads(p.read_text()).get("prompt") for p in state.glob("last-prompt*.json")]
    assert (state / "steering-state.json").is_file(), r.stderr  # the hook did run here
    assert got == ([notice] if saved else []), (harness, got)


def test_unbind_keeps_a_scope_file_rewritten_since_the_bind(cc_env, tmp_path, capsys):
    """unbind removed the scope-id file whatever it held, so a file
    nm-run-state rewrote for a tmux window was deleted."""
    _local()
    d = tmp_path / "proj"
    d.mkdir()
    registry.bind(str(d), "S-00000abc", "local")
    f = d / "neptune-memory-state" / "scope-id"
    f.write_text("scope/S-0000fedc\n")
    kept: list = []
    assert registry.unbind(str(d), kept=kept)
    assert f.read_text() == "scope/S-0000fedc\n" and kept
    assert not registry.binding_for(str(d)).bound


def test_index_stop_refuses_a_pid_that_started_after_the_lock(cc_env, tmp_path, monkeypatch):
    """index_stop signalled the lock file's pid on a command-line
    substring alone, so a recycled pid running the module was killed."""
    from neptune_memory.control import services

    sock = tmp_path / "idx.sock"
    lock = Path(str(sock) + ".lock")
    lock.write_text("4242")
    old = time.time() - 3600
    os.utime(lock, (old, old))
    monkeypatch.setattr(services, "index_socket_path", lambda: str(sock))
    monkeypatch.setattr(services, "_index_unit", lambda: {})
    monkeypatch.setattr(services, "process_cmdline", lambda pid: "python -m neptune_memory.episode_index")
    monkeypatch.setattr(services, "process_start_epoch", lambda pid: time.time())
    killed = []
    monkeypatch.setattr(services.os, "kill", lambda pid, sig: killed.append(pid))
    res = services.index_stop()
    assert res["refused"] and "recycled" in res["detail"] and killed == [], res
    # Started before the lock time, but nothing holds the lock: still refused.
    monkeypatch.setattr(services, "process_start_epoch", lambda pid: old - 1)
    res = services.index_stop()
    assert res["refused"] and "not held" in res["detail"] and killed == [], res


def test_bind_refuses_another_users_home(cc_env):
    """/Users/<other> and /home/<other> were
    accepted, though they cover as much as our own home."""
    _local()
    for d in ("/Users/someone", "/home/someone"):
        with pytest.raises(registry.RegistryError, match="too broad"):
            registry.bind(d, "S-00000abc", "local")


def test_unbind_matches_a_non_canonical_recorded_scope(cc_env, tmp_path):
    """A legacy record (`S-x`, uppercase hex) must
    still remove the file it wrote; only the canonical forms are compared."""
    _local()
    d = tmp_path / "proj"
    d.mkdir()
    registry.bind(str(d), "S-00000abc", "local")
    key = registry._dir_key(str(d))  # noqa: SLF001
    registry.mutate(lambda data: data["bindings"][key].update(scope="S-00000ABC"))
    assert registry.unbind(str(d))
    assert not (d / "neptune-memory-state" / "scope-id").exists()


def test_bind_refuses_another_users_dev_desktop_home(cc_env):
    _local()
    with pytest.raises(registry.RegistryError, match="too broad"):
        registry.bind("/local/home/someone", "S-00000abc", "local")


# ================================================


@pytest.mark.parametrize("entry", [{"graph_id": "g-abc"}, {"graph_id": "g-abc", "passthrough": True}])
@pytest.mark.parametrize("purpose", ["mcp", "hook"])
def test_r13_envbuild_never_passes_an_inherited_session_id(entry, purpose):
    """build passed os.environ through, so a leftover
    NEPTUNE_MEMORY_SESSION_ID reached the server and hooks. USI:
    the server never takes a session from inherited env."""
    base = {"NEPTUNE_MEMORY_SESSION_ID": "session/s-0123456789ab", "PATH": "/usr/bin"}
    env = envbuild.build(entry, base=base, purpose=purpose)
    assert "NEPTUNE_MEMORY_SESSION_ID" not in env
    assert env["PATH"] == "/usr/bin"


def test_r13_mcp_serve_and_hook_children_get_no_inherited_session_id(cc_env, tmp_path, monkeypatch):
    work = _serve_ready(cc_env, tmp_path, monkeypatch)
    monkeypatch.setenv("NEPTUNE_MEMORY_SESSION_ID", "session/s-0123456789ab")
    seen = _exec_probe(monkeypatch, work)
    assert seen.get("sid") and "NEPTUNE_MEMORY_SESSION_ID" not in seen["env"]
    registry.bind(str(work), "S-00000abc", "local")
    calls = _record_hook_children(monkeypatch)
    assert _hook(work) == 0 and len(calls) == 1
    assert "NEPTUNE_MEMORY_SESSION_ID" not in calls[0]


@needs_git
def test_r13_a_fifo_at_info_exclude_never_hangs_mcp_serve(cc_env, tmp_path, monkeypatch):
    """session.py: the append open of .git/info/exclude had no
    O_NONBLOCK, so a FIFO planted there hung every launcher spawn in that
    repo. The exclude is skipped (logged), the session file still written."""
    work = _serve_ready(cc_env, tmp_path, monkeypatch)
    repo = work / "repo"
    _git_repo(repo)
    exclude = repo / ".git" / "info" / "exclude"
    exclude.unlink(missing_ok=True)
    exclude.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(exclude)
    try:
        done, seen = _finishes(lambda: _exec_probe(monkeypatch, repo), timeout=10)
        assert done, "mcp serve blocked on a FIFO at .git/info/exclude"
        assert seen.get("sid") and (repo / "neptune-memory-state" / "session-id").is_file()
        assert "not a regular file" in (paths.log_dir() / "launch.log").read_text()
    finally:
        _release_fifo(exclude, os.O_RDONLY)


def test_r13_a_fifo_or_directory_at_exclude_is_refused_with_a_note(tmp_path, monkeypatch):
    """git_exclude's own contract: a non-regular exclude file is a note, never
    an open that blocks or an append into something else."""
    from neptune_memory.control import session

    for kind in ("fifo", "dir"):
        d = tmp_path / kind
        (d / "git" / "info").mkdir(parents=True)
        exclude = d / "git" / "info" / "exclude"
        os.mkfifo(exclude) if kind == "fifo" else exclude.mkdir()

        class _R:
            returncode, stdout = 0, f"{exclude}\n{d / 'git'}\n"

        monkeypatch.setattr(session, "_run", lambda *a, **k: _R())
        try:
            done, note = _finishes(lambda: session.git_exclude(str(d)))
            assert done and note and str(exclude) in note, (kind, note)
        finally:
            if kind == "fifo":
                _release_fifo(exclude, os.O_RDONLY)


def test_r13_a_worker_turn_with_no_session_file_fails_loudly_in_the_real_server(cc_env, tmp_path):
    """the launcher writes no session file for a worker turn
    (worker-loop does, Layer 3), so a worker run dir without one must reach
    the REAL bin/mcp-server, whose _startup_session_check refuses to start.
    Runs the real `bin/neptune-memory mcp serve` under a real worker-loop
    ancestor (a checkout's bin/worker-loop run by Python, as the supervisor
    starts it); nothing is stubbed."""
    from _control_env import LAUNCHER

    if not (REPO / ".venv" / "bin" / "python3").exists():
        pytest.skip("no checkout venv (the real bin/mcp-server needs it)")
    _local()
    ck = tmp_path / "ck"
    (ck / "bin").mkdir(parents=True)
    (ck / "neptune_memory").mkdir()
    (ck / "bin" / "setup").write_text("#!/bin/sh\n")
    work = tmp_path / "run-dir"
    work.mkdir()
    out = tmp_path / "result.json"
    (ck / "bin" / "worker-loop").write_text(
        "import json, subprocess, sys\n"
        f"r = subprocess.run([{str(LAUNCHER)!r}, 'mcp', 'serve', '--harness', 'kiro-cli'],\n"
        f"                   cwd={str(work)!r}, stdin=subprocess.DEVNULL, capture_output=True,\n"
        "                   text=True, timeout=90)\n"
        f"open({str(out)!r}, 'w').write(json.dumps({{'rc': r.returncode, 'err': r.stderr}}))\n")
    env = cc_env.env(NEPTUNE_TASK_ID="T-00000abc", NEPTUNE_MEMORY_WORKSPACE=str(tmp_path / "none.json"),
                     NEPTUNE_MEMORY_TELEMETRY_DIR=str(tmp_path / "telemetry"))
    p = subprocess.run([sys.executable, str(ck / "bin" / "worker-loop"), "--task", "T-00000abc"],
                       env=env, capture_output=True, text=True, timeout=120, check=False)
    assert p.returncode == 0, p.stderr[-500:]
    res = json.loads(out.read_text())
    log = (paths.log_dir() / "launch.log").read_text()
    assert "no worker-loop ancestor" not in log, log  # it really was a worker turn
    assert "mcp-serve harness=kiro-cli graph=" in log, log  # the launcher reached the exec
    assert res["rc"] == 1, res
    assert "no NeptuneMemory session id in" in res["err"] and str(work.name) in res["err"], res
    assert not (work / "neptune-memory-state").exists()  # nothing minted for a worker


@pytest.mark.parametrize("committed, ours_recorded, is_ours, replace, want", [
    (None, None, False, True, ("keep", "s-aaaaaaaaaaaa")),            # untracked: another writer's
    ("s-bbbbbbbbbbbb", None, False, True, ("keep", "s-aaaaaaaaaaaa")),  # tracked, but a different id
    ("s-aaaaaaaaaaaa", None, True, True, ("keep", "s-aaaaaaaaaaaa")),   # serve's own id, committed
    ("s-aaaaaaaaaaaa", "s-cccccccccccc", False, False, ("restore", "s-cccccccccccc")),  # hook restores
    ("s-aaaaaaaaaaaa", "s-cccccccccccc", False, True, ("restore", "s-cccccccccccc")),
    ("s-aaaaaaaaaaaa", None, False, True, ("replace", None)),         # serve gives a clone its own
    ("s-aaaaaaaaaaaa", None, False, False, ("keep", "s-aaaaaaaaaaaa")),  # a hook never forks
])
def test_r13_one_committed_file_decision(monkeypatch, committed, ours_recorded, is_ours, replace, want):
    """the keep/replace decision for a committed session file
    was written twice in ensure, before and under the lock, and the copies
    had drifted apart (`committed != sid` vs `committed == sid and not
    ours`). It is now one helper; this pins its contract."""
    from neptune_memory.control import session

    monkeypatch.setattr(session, "_committed_id", lambda cwd: committed)
    monkeypatch.setattr(session, "_is_ours", lambda cwd, sid: is_ours)
    monkeypatch.setattr(session, "_replacement", lambda cwd, c: ours_recorded)
    assert session._committed_action("/x", "s-aaaaaaaaaaaa", replace) == want
    assert session._committed_action("/x", None, replace) == ("absent", None)


def test_r13_the_in_lock_decision_is_the_one_acted_on(cc_env, tmp_path, monkeypatch):
    """The pre-lock answer only lets ensure skip the lock; under the lock the
    file is re-read and the decision asked again, and THAT answer is acted on:
    a spawn that restored the file meanwhile means this one keeps it."""
    from neptune_memory import session_identity as si
    from neptune_memory.control import session

    monkeypatch.setenv("NEPTUNE_MEMORY_WORKSPACE", str(tmp_path / "none.json"))
    work = tmp_path / "work"
    work.mkdir()
    si.write_session_file(str(work), "session/s-aaaaaaaaaaaa")
    answers = [("replace", None), ("keep", "s-aaaaaaaaaaaa")]
    asked = []

    def decide(cwd, sid, replace_committed):
        asked.append(sid)
        return answers[len(asked) - 1]

    monkeypatch.setattr(session, "_committed_action", decide)
    assert session.ensure(str(work), replace_committed=True) == ("s-aaaaaaaaaaaa", "kept")
    assert asked == ["s-aaaaaaaaaaaa", "s-aaaaaaaaaaaa"]  # once before the lock, once under it
    assert si.read_session_id(str(work)) == "s-aaaaaaaaaaaa"


# ==================================================================
@needs_git
def test_r15_code_source_ignores_an_inherited_git_dir(cc_env, tmp_path, monkeypatch):
    """Git_env kept GIT_DIR & co, so a launcher started from a
    git hook read another repository and a feature-branch checkout looked usual."""
    def repo(path, branch):
        path.mkdir()
        run = lambda *a: subprocess.run(["git", *a], cwd=path, check=True, capture_output=True)  # noqa: E731
        run("init", "-q", "-b", branch)
        run("-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "x")
        return path

    other = repo(tmp_path / "other", "main")
    feat = repo(tmp_path / "feat", "feature-x")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))
    src = _REAL_CODE_SOURCE(feat)
    assert src["branch"] == "feature-x", src
    assert checkout.unusual_notes(src), src


def test_r15_one_git_location_set_is_stripped_everywhere(monkeypatch):
    """The one definition of the stripped variables: git_env, session and the
    updater all drop exactly that set."""
    from neptune_memory.control import session

    for k in checkout.GIT_LOCATION_ENV:
        monkeypatch.setenv(k, "/elsewhere")
    assert "GIT_OBJECT_DIRECTORY" in checkout.GIT_LOCATION_ENV
    for env in (checkout.git_env(),):
        assert not set(checkout.GIT_LOCATION_ENV) & set(env), env
        assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert not hasattr(session, "_GIT_LOCATION_ENV")


def test_r20_scope_trust_with_an_unaliased_graph_says_why(cc_env, monkeypatch, capsys, tmp_path):
    """With only NEPTUNE_GRAPH_ID exported (no registry entry) the
    graph resolves with no alias, and `scope trust` exited 78 with nothing on
    stdout or stderr. It now names the cause and the fix, as `scope bind` does."""
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-zzz999")
    monkeypatch.delenv("NEPTUNE_MEMORY_GRAPH", raising=False)
    rc = cli.main(["scope", "trust", "--dir", str(tmp_path)])
    out = capsys.readouterr()
    assert rc == cli.EX_CONFIG
    assert "no alias in the registry" in out.err
    assert "graph import" in out.err


def test_r22_bin_setup_agent_import_prefers_neptune_memory_aws_profile(cc_env):
    """The bin/setup-agent importer took AWS_PROFILE over
    NEPTUNE_MEMORY_AWS_PROFILE, the reverse of _from_env, so an agent carrying
    both imported the generic profile instead of NeptuneMemory's own pin."""
    from neptune_memory.control import importers

    agent = paths.home() / ".kiro" / "agents" / "NeptuneMemory.json"
    agent.parent.mkdir(parents=True, exist_ok=True)
    agent.write_text(json.dumps({"mcpServers": {"neptune-memory": {"env": {
        "NEPTUNE_GRAPH_ID": "g-example014", "AWS_PROFILE": "generic",
        "NEPTUNE_MEMORY_AWS_PROFILE": "nm-pin"}}}}))
    (cand,) = importers._from_bin_setup_agent([])
    assert cand["entry"]["aws_profile"] == "nm-pin"
    env_cand = importers._from_env({"NEPTUNE_GRAPH_ID": "g-example014", "AWS_PROFILE": "generic",
                                    "NEPTUNE_MEMORY_AWS_PROFILE": "nm-pin"}, [])
    assert env_cand and env_cand[0]["entry"]["aws_profile"] == "nm-pin"


def test_r23_scope_file_write_fsyncs_the_state_dir_after_the_rename(cc_env, tmp_path, monkeypatch):
    """_write_scope_into fsynced the file but not the state dir
    after the rename, unlike fsutil.atomic_write_text, so a crash right after
    a bind could lose the new scope-id entry."""
    run_dir = tmp_path / "proj"
    run_dir.mkdir()
    events = []
    real_fsync, real_rename = os.fsync, os.rename

    def fsync(fd):
        events.append(("fsync", stat.S_ISDIR(os.fstat(fd).st_mode)))
        return real_fsync(fd)

    def rename(*a, **kw):
        events.append(("rename", None))
        return real_rename(*a, **kw)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "rename", rename)
    registry._write_scope_file(str(run_dir), "scope/S-0000abc1")
    i = events.index(("rename", None))
    assert ("fsync", True) in events[i + 1:], events
    assert (run_dir / "neptune-memory-state" / "scope-id").read_text() == "scope/S-0000abc1\n"


def test_r25_read_json_never_blocks_on_a_fifo_swapped_in_after_the_stat(tmp_path, monkeypatch):
    """Read_json(own=False) checked S_ISREG with p.stat and then
    opened the path again with read_text, so a FIFO swapped in between the
    two blocked the read forever. It now opens once (O_NONBLOCK) and checks
    the descriptor."""
    import threading

    fifo = tmp_path / "cfg.json"
    os.mkfifo(fifo)
    real_stat = Path.stat
    regular = (tmp_path / "plain")
    regular.write_text("{}")

    def stat_says_regular(self, *a, **kw):
        # The check sees a regular file; the path is a FIFO by the time it is opened.
        return real_stat(regular) if self == fifo else real_stat(self, *a, **kw)

    monkeypatch.setattr(Path, "stat", stat_says_regular)
    result = {}
    t = threading.Thread(target=lambda: result.setdefault("r", fsutil.read_json(fifo, own=False)),
                         daemon=True)
    t.start()
    t.join(5)
    if t.is_alive():  # unblock the stuck reader before failing
        fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        os.close(fd)
        t.join(5)
    assert result, "read_json blocked on a FIFO"
    data, err = result["r"]
    assert data is None and "not a regular file" in err


def test_r25_plain_install_launchers_keeps_another_checkouts_control_center_link(tmp_path):
    """The KiroCrew app's Update code job runs
    install-launchers with no flags, which relinked ~/.local/bin/neptune-memory
    into its store clone, so harness bindings ran whichever checkout installed
    last. The control center's own launcher keeps another checkout's link
    unless --repoint; the legacy launchers are relinked as before."""
    other = _fake_checkout_ux(tmp_path / "other")
    cc = other.parent / "neptune-memory"
    cc.write_text("#!/bin/sh\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "neptune-memory").symlink_to(cc)
    (bin_dir / "neptune-memory-mcp").symlink_to(other)
    r = _launchers(bin_dir)
    assert r.returncode == 0, r.stderr
    assert (bin_dir / "neptune-memory").resolve() == cc.resolve()
    assert "another checkout; --repoint to move it" in r.stdout
    assert (bin_dir / "neptune-memory-mcp").resolve() == (REPO / "bin" / "neptune-memory-mcp").resolve()
    assert _launchers(bin_dir, "--repoint").returncode == 0
    assert (bin_dir / "neptune-memory").resolve() == (REPO / "bin" / "neptune-memory").resolve()


def test_ensure_private_dir_refuses_symlink_swapped_into_created_parent(cc_env, tmp_path, monkeypatch):
    """Ensure_private_dir created the missing chain
    by full path, so a symlink swapped in at a parent it had just created was
    followed and the rest of the chain landed in the symlink's target."""
    from neptune_memory.control import fsutil
    base, evil = tmp_path / "base", tmp_path / "evil"
    base.mkdir()
    evil.mkdir()
    real_mkdir = os.mkdir

    def racing_mkdir(path, mode=0o777, *, dir_fd=None):
        real_mkdir(path, mode, dir_fd=dir_fd)
        if os.path.basename(os.fspath(path)) == "a":
            os.rmdir(path, dir_fd=dir_fd)
            os.symlink(str(evil), path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "mkdir", racing_mkdir)
    with pytest.raises(fsutil.UnsafePath):
        fsutil.ensure_private_dir(base / "a" / "b" / "c")
    assert list(evil.iterdir()) == []


def test_ensure_private_dir_refuses_a_writable_dir_a_racer_creates(cc_env, tmp_path, monkeypatch):
    """The same racer that swaps in a
    symlink can create a real 0777 directory instead; building our 0700 chain
    inside it lets them rename it away. A concurrently created component must
    be ours and not writable by others."""
    from neptune_memory.control import fsutil
    base = tmp_path / "base"
    base.mkdir()
    real_mkdir = os.mkdir

    def racing_mkdir(path, mode=0o777, *, dir_fd=None):
        if os.path.basename(os.fspath(path)) == "a":
            real_mkdir(path, 0o777, dir_fd=dir_fd)
            os.chmod(path, 0o777, dir_fd=dir_fd)
            raise FileExistsError(errno.EEXIST, "exists", path)
        real_mkdir(path, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "mkdir", racing_mkdir)
    with pytest.raises(fsutil.UnsafePath):
        fsutil.ensure_private_dir(base / "a" / "b" / "c")
    assert list((base / "a").iterdir()) == []


def test_ensure_private_dir_refuses_a_symlink_swapped_in_at_the_leaf(cc_env, tmp_path, monkeypatch):
    """Only a middle-component swap was tested; the last component goes
    through the same O_NOFOLLOW open."""
    from neptune_memory.control import fsutil
    base, evil = tmp_path / "base", tmp_path / "evil"
    base.mkdir()
    evil.mkdir()
    real_mkdir = os.mkdir

    def racing_mkdir(path, mode=0o777, *, dir_fd=None):
        real_mkdir(path, mode, dir_fd=dir_fd)
        if os.path.basename(os.fspath(path)) == "c":
            os.rmdir(path, dir_fd=dir_fd)
            os.symlink(str(evil), path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "mkdir", racing_mkdir)
    with pytest.raises(fsutil.UnsafePath):
        fsutil.ensure_private_dir(base / "a" / "b" / "c")
    assert list(evil.iterdir()) == []


def test_ensure_private_dir_refuses_a_regular_file_swapped_in(cc_env, tmp_path, monkeypatch):
    """The ENOTDIR branch: a regular file where a created component was."""
    from neptune_memory.control import fsutil
    base = tmp_path / "base"
    base.mkdir()
    real_mkdir = os.mkdir

    def racing_mkdir(path, mode=0o777, *, dir_fd=None):
        real_mkdir(path, mode, dir_fd=dir_fd)
        if os.path.basename(os.fspath(path)) == "a":
            os.rmdir(path, dir_fd=dir_fd)
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600, dir_fd=dir_fd))

    monkeypatch.setattr(os, "mkdir", racing_mkdir)
    with pytest.raises(fsutil.UnsafePath):
        fsutil.ensure_private_dir(base / "a" / "b" / "c")
    assert (base / "a").is_file() and not (base / "b").exists()


def test_ensure_private_dir_keeps_a_concurrent_creators_own_dir_mode(cc_env, tmp_path, monkeypatch):
    """created=False: another of our processes won the mkdir of "a" (0755,
    ours, not writable by others). The chain completes and "a" keeps its own
    mode; only the components this call made are chmod-ed 0700."""
    from neptune_memory.control import fsutil
    base = tmp_path / "base"
    base.mkdir()
    real_mkdir = os.mkdir

    def racing_mkdir(path, mode=0o777, *, dir_fd=None):
        if os.path.basename(os.fspath(path)) == "a":
            real_mkdir(path, 0o755, dir_fd=dir_fd)
            os.chmod(path, 0o755, dir_fd=dir_fd)
            raise FileExistsError(errno.EEXIST, "exists", path)
        real_mkdir(path, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "mkdir", racing_mkdir)
    assert fsutil.ensure_private_dir(base / "a" / "b" / "c") == base / "a" / "b" / "c"
    assert stat.S_IMODE((base / "a").stat().st_mode) == 0o755
    assert stat.S_IMODE((base / "a" / "b").stat().st_mode) == 0o700
    assert stat.S_IMODE((base / "a" / "b" / "c").stat().st_mode) == 0o700


def test_ensure_private_dir_follows_a_symlinked_existing_ancestor(cc_env, tmp_path):
    """The documented trust boundary: an existing ancestor that is a symlink
    (a symlinked ~/.local or XDG_STATE_HOME) is followed, not refused."""
    from neptune_memory.control import fsutil
    real = tmp_path / "real-local"
    real.mkdir()
    link = tmp_path / "local"
    link.symlink_to(real)
    assert fsutil.ensure_private_dir(link / "state" / "nm") == link / "state" / "nm"
    assert (real / "state" / "nm").is_dir()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc/self/fd")
def test_ensure_private_dir_leaks_no_fd_when_it_refuses(cc_env, tmp_path, monkeypatch):
    from neptune_memory.control import fsutil
    base, evil = tmp_path / "base", tmp_path / "evil"
    base.mkdir()
    evil.mkdir()
    real_mkdir = os.mkdir

    def racing_mkdir(path, mode=0o777, *, dir_fd=None):
        real_mkdir(path, mode, dir_fd=dir_fd)
        if os.path.basename(os.fspath(path)) == "b":
            os.rmdir(path, dir_fd=dir_fd)
            os.symlink(str(evil), path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "mkdir", racing_mkdir)
    before = len(os.listdir("/proc/self/fd"))
    with pytest.raises(fsutil.UnsafePath):
        fsutil.ensure_private_dir(base / "a" / "b" / "c")
    assert len(os.listdir("/proc/self/fd")) == before


def test_ensure_private_dir_never_recreates_a_chain_renamed_away_by_path(cc_env, tmp_path, monkeypatch):
    """A by-path mkdir(parents=True) ran after the fd walk, so a chain renamed
    away in between was recreated by path (parents at the umask, symlinks
    followed). It must refuse instead."""
    from neptune_memory.control import fsutil
    base = tmp_path / "base"
    base.mkdir()
    real_fchmod, calls = os.fchmod, []

    def racing_fchmod(fd, mode):
        real_fchmod(fd, mode)
        calls.append(fd)
        if len(calls) == 3:  # the leaf "c": the walk is done, rename it all away
            os.rename(base / "a", base / "moved")

    monkeypatch.setattr(os, "fchmod", racing_fchmod)
    with pytest.raises(fsutil.UnsafePath):
        fsutil.ensure_private_dir(base / "a" / "b" / "c")
    assert not (base / "a").exists()


def test_force_remove_asks_before_unbinding(cc_env, tmp_path, monkeypatch, capsys):
    """`graph remove --force` previews the directories it unbinds and asks."""
    _two_graphs()
    proj = _bound_proj(tmp_path, alias="old")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _q="": "n")
    assert cli.main(["graph", "remove", "old", "--force"]) == cli.EX_USAGE
    out = capsys.readouterr().out
    assert f"unbind {os.path.realpath(proj)}" in out and "nothing changed" in out
    assert "old" in cc_env.control_json()["graphs"]


def test_force_remove_without_a_terminal_needs_yes(cc_env, tmp_path, monkeypatch):
    _two_graphs()
    _bound_proj(tmp_path, alias="old")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert cli.main(["graph", "remove", "old", "--force"]) == cli.EX_USAGE
    assert "old" in cc_env.control_json()["graphs"]
    assert cli.main(["graph", "remove", "old", "--force", "--yes"]) == 0
    assert "old" not in cc_env.control_json()["graphs"]
