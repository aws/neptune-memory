# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Build-fleet test selection, derived from test_all.py.

The package build runs on a fleet with no Neptune container, kiro-cli,
tmux or network, so only the suites test_all.py marks "PYTEST" (graph-free)
can run there. Rather than hand-maintain a second list in setup.cfg, this
conftest reads that classification at collection time and ignores every test
file NOT marked PYTEST. A new graph-free suite added to test_all.py therefore
runs on the fleet automatically; a graph/integration suite is never collected
(its module-level harness import would otherwise hard-exit the run).

This selection is a build-fleet concern ONLY. `make ci` / `make ci-fargate`
drive test_all.py, which runs each suite via `pytest <path>` naming the file
explicitly. pytest's collect_ignore filters DIRECTORY collection only (the
`testpaths = test` path the package build uses) and never suppresses an explicitly
named file, so every Fargate suite still runs. Fargate also does not go
through the package build at all. A registry test of the internal edition
locks in both facts.

This file also holds the shared fixtures for the pytest files in test/.
"""
import ast
import atexit
import os
import signal
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _cron_guard  # noqa: E402

# Every pytest run (package build, test_all.py, Fargate) gets the crontab shim before
# any test or subprocess starts — see _cron_guard for why HOME is not enough.
_cron_guard.install()
import _path_guard  # noqa: E402
_path_guard.install()  # tests never write production logs/telemetry
import _hang_watchdog  # noqa: E402
_hang_watchdog.install()  # a hung test dumps every stack and fails the run
import _s3_emulator  # noqa: E402
_s3_emulator.install()  # NM_TEST_S3_EMULATOR=1: loopback S3 for every child


def _usable_login_shell() -> None:
    """tmux runs a bare session's first window in $SHELL, and with SHELL
    unset, in the passwd login shell. A CI test user's login shell is
    /usr/sbin/nologin, which exits at once and takes the tmux server with
    it. Give the run (and every child) a real shell in that case only."""
    def usable(sh):
        return bool(sh) and os.path.basename(sh) not in ("nologin", "false") \
            and os.access(sh, os.X_OK)
    shell = os.environ.get("SHELL", "")
    if not shell:
        try:
            import pwd
            shell = pwd.getpwuid(os.getuid()).pw_shell
        except (ImportError, KeyError):
            shell = ""
    os.environ["SHELL"] = shell if usable(shell) else "/bin/sh"


_usable_login_shell()

_TEST_DIR = Path(__file__).resolve().parent

# Suites test_all.py tags "PYTEST" but that still cannot run on the build
# fleet, because they reach the local graph container or Bedrock despite the
# tag (test_all.py always has a container, so the mis-tag is invisible there).
# Each needs a reason. A registry test of the internal edition asserts this
# set stays a subset of the PYTEST set and that each entry still exists.
FLEET_UNSAFE_PYTEST = {
    "test_display_name.py": "Episode display tests query the graph",
    "test_stitch_episode_chain.py": "TestStitchGraph queries the graph",
    "test_storage_mode_matrix.py": "TestGraphSearchDaemonGating calls Bedrock",
    "test_graphsearch_empty_query.py": "GraphSearch against the local graph",
    "test_kirocrew_shim_real_server.py": "Starts the real MCP server, which needs the mcp SDK the package build env lacks",
    "test_bf2_g_scope_fixture.py": "backfill v2 G tier: local_graph/disposable_scope on the local graph",
    "test_bf2_fault_proxy.py": "backfill v2 G tier: the fault proxy on the local graph",
    "test_bf2_g_body.py": "backfill v2 G tier: DECOMPOSE body on the local graph",
    "test_bf2_g_submit.py": "backfill v2 G tier: Submit surfaced on the local graph",
    "test_bf2_g_cancel_await.py": "backfill v2 G tier: cascade guard + run await on the local graph",
    "test_bf2_g_resources.py": "backfill v2 G tier: explicit-@id MERGE guard on the local graph",
    "test_bf2_g_backfill_cli.py": "backfill v2 G tier: backfill CLI scope read on the local graph",
    "test_bf2_g_redaction.py": "backfill v2 G tier: redaction on the local graph",
    "test_bf2_g_planner.py": "backfill v2 G tier: code planner and write_task_dag_atomic on the local graph",
    "test_bf2_g_construal.py": "backfill v2 G tier: construal on the local graph, no writes",
    "test_bf2_g_watermark_cas.py": "backfill v2 G tier: watermark CAS on the local graph",
    "test_bf2_g_registry.py": "backfill v2 G tier: registry reader and shape 2 on the local graph",
    "test_bf2_g_tags.py": "backfill v2 G tier: tag identity on the local graph",
    "test_bf2_g_status.py": "backfill v2 G tier: status and record-answers on the local graph",
    "test_bf2_g_pin.py": "backfill v2 G tier: pin on the local graph",
    "test_bf2_g_preflight.py": "backfill v2 G tier: preflight v2 modes on the local graph",
    "test_bf2_c_idempotency.py": "backfill v2 C tier: writer crash points and replay on the local graph",
    "test_bf2_g_exec.py": "backfill v2 G tier: the executor end to end on the local graph",
    "test_bf2_g_multisource.py": "backfill v2 G tier: two sources in one project on the local graph",
    "test_bf2_e2e_operator.py": "backfill v2 E tier: the operator end to end on the local graph",
}


def _fleet_safe_suites() -> set[str]:
    """Suite filenames marked PYTEST (graph-free) in test_all.py, minus the
    few mis-tagged ones that actually need the graph/Bedrock.

    Parsed statically (ast) so importing test_all.py — which pulls in the
    graph harness — is never required just to decide what to collect.
    """
    tree = ast.parse((_TEST_DIR / "test_all.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "SUITES" for t in node.targets
        ):
            suites = ast.literal_eval(node.value)
            pytest_set = {script for script, _desc, env in suites if env == "PYTEST"}
            return pytest_set - set(FLEET_UNSAFE_PYTEST)
    raise RuntimeError("SUITES not found in test/test_all.py")


# conftest.py itself is always collectable. An edition may name more files
# the fleet always collects, pure static-analysis tests (no graph) that must
# run there: edition/test_fleet.toml ``always``, read by tests/registry_gen.py
# too. The public tree has no such file.
_FLEET_EDITION_FILE = _TEST_DIR.parent / "edition" / "test_fleet.toml"


def _edition_always() -> set[str]:
    if not _FLEET_EDITION_FILE.is_file():
        return set()
    import tomllib
    always = tomllib.loads(_FLEET_EDITION_FILE.read_text("utf-8")).get("always", [])
    if not isinstance(always, list) or not all(
            isinstance(n, str) and n and "/" not in n for n in always):
        raise RuntimeError(f"{_FLEET_EDITION_FILE}: always must be a list of file names")
    return set(always)


_ALWAYS = {"conftest.py"} | _edition_always()


def _ignored_test_files() -> list[str]:
    """Every test_*.py under test/ that is NOT fleet-safe.

    pytest reads collect_ignore / collect_ignore_glob as module-level
    attributes (lists), evaluated once at conftest import — not as hooks.
    """
    fleet = _fleet_safe_suites() | _ALWAYS
    return [p.name for p in _TEST_DIR.glob("test_*.py") if p.name not in fleet]


# Module-level list consumed by pytest at collection time.
collect_ignore = _ignored_test_files()


# Host-capture env vars that make the kiro-cli hooks stand down. They are set
# for every process a KiroCrew chat spawns, so a test run launched from inside
# KiroCrew inherits them and the hooks under test silently skip capture.
# Tests that exercise the stand-down set them explicitly via monkeypatch.
_HOST_CAPTURE_ENV = ("NM_KIROCREW_DATA_DIR", "NM_KIROCREW_GATEWAY_PID",
                     "NEPTUNE_MEMORY_HOST_CAPTURE")


@pytest.fixture(autouse=True)
def _isolate_host_capture_env(monkeypatch):
    for name in _HOST_CAPTURE_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _no_real_tmux_server(tmp_path_factory, monkeypatch):
    """No test reaches the developer's tmux server. A run from a tmux pane
    inherits TMUX and TMUX_PANE, and with TMUX unset the hooks still find the
    pane by the PID walk on the default socket. A hook under test would then
    read that pane's turn owner (the live engine of a Claude Code or kiro-cli
    pane, so the Stop stands down) or take it over. TMUX_TMPDIR must name a
    folder that exists: tmux ignores a missing one and uses the default
    socket. Tests that need a server start their own under this folder or
    set their own TMUX_TMPDIR."""
    for name in ("TMUX", "TMUX_PANE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path_factory.mktemp("tmux")))


# ── Host isolation guard ──────────────────────────────────────────────
#
# A test once ran the real install() path, which ran bin/worker-install and
# rewrote the developer's real crontab (2026-10-06). Defense in depth:
#   1. every test sees fake crontab/launchctl/systemctl first on PATH; they
#      fail loudly, so an unmocked keepalive install cannot touch the host;
#   2. the session snapshots the real crontab and the real supervisor's
#      identity (supervisor.meta pid per graph) and fails if either changed,
#      i.e. a test killed, signaled-to-death or replaced the user's supervisor.
# Tests that need these binaries put their OWN fakes first on PATH (they
# already do: test_bin_setup_daemon's sandboxed worker-install runs).
import os as _os
import shutil as _shutil
import subprocess as _subprocess

import pytest as _pytest

# _cron_guard.install() already put its shim first on PATH; resolve the REAL
# binary without it, or the snapshot below would compare the shim to itself.
_REAL_CRONTAB = _shutil.which("crontab", path=_os.pathsep.join(
    p for p in _os.environ.get("PATH", "").split(_os.pathsep)
    if p and p != _os.environ.get("NM_TEST_CRON_GUARD_DIR")))


def _read_real_crontab():
    if not _REAL_CRONTAB:
        return None
    r = _subprocess.run([_REAL_CRONTAB, "-l"], capture_output=True, text=True,
                        env={**_os.environ, "LC_ALL": "C"})
    return r.stdout if r.returncode == 0 else f"<rc={r.returncode}>"


# Real-HOME paths captured once, before any fixture fakes HOME. Tests that run
# REAL kiro-cli need its login data from the real XDG data dir; they read it
# from this variable instead of expanduser("~").
_REAL_HOME = _os.path.expanduser("~")
_os.environ.setdefault("NM_TEST_REAL_XDG_DATA_HOME",
                       _os.environ.get("XDG_DATA_HOME") or _os.path.join(_REAL_HOME, ".local", "share"))


def _register_test_home(home) -> None:
    """Append ``home`` to NM_TEST_HOME_REGISTRY (set by the Fargate shard) so
    the shard uploads its worker run dirs. One O_APPEND write per line, so
    concurrent writers never interleave. Best-effort: never fails a test."""
    reg = _os.environ.get("NM_TEST_HOME_REGISTRY")
    if not reg:
        return
    try:
        fd = _os.open(reg, _os.O_WRONLY | _os.O_APPEND | _os.O_NOFOLLOW)
        try:
            _os.write(fd, (_os.path.abspath(str(home)) + "\n").encode())
        finally:
            _os.close(fd)
    except OSError:
        pass


@_pytest.fixture(autouse=True)
def _isolated_home(tmp_path_factory, monkeypatch):
    """Every test runs with a throwaway HOME, so dispatch roots, supervisor
    logs/locks, ~/.neptune-memory and ~/.kiro all resolve away from the
    developer's real ones. Tests needing a specific HOME set their own."""
    import sys as _sys
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    _register_test_home(home)
    # NOT NEPTUNE_MEMORY_HOME: the launchers read it as the INSTALL root
    # (bin/neptune-memory-*), config.py as the config dir. Config follows HOME.
    monkeypatch.delenv("NEPTUNE_MEMORY_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    # bin/setup run from this checkout must not change its git config (an
    # internal tree's install sets core.hooksPath otherwise).
    monkeypatch.setenv("NEPTUNE_MEMORY_SETUP_GIT_CONFIG", "off")
    cfg = _sys.modules.get("neptune_memory.config")
    if cfg is not None:  # module-level paths were computed from the real HOME
        monkeypatch.setattr(cfg, "CONFIG_DIR", home / ".neptune-memory")
        monkeypatch.setattr(cfg, "CONFIG_PATH", home / ".neptune-memory" / "config.yaml")


@_pytest.fixture
def pin_module_home(request, _isolated_home, monkeypatch):
    """Opt-in: put HOME back on the module's own TMP_HOME for this test.

    _isolated_home gives every test a fresh HOME. A module whose graph_env
    fixture set one HOME for the whole file (TMP_HOME) and passes it to
    subprocesses or reads files under it needs that HOME back, or the tool
    writes under one HOME while the test and its subprocesses look under
    another (the supervisor then sees an empty dispatch queue). Use with
    ``pytestmark = pytest.mark.usefixtures("pin_module_home")``.
    """
    import sys as _sys
    from pathlib import Path
    home = getattr(request.module, "TMP_HOME", None)
    if not home:
        raise RuntimeError(f"{request.module.__name__} uses pin_module_home but has no TMP_HOME")
    monkeypatch.setenv("HOME", home)
    cfg = _sys.modules.get("neptune_memory.config")
    if cfg is not None:  # module-level paths were computed from another HOME
        monkeypatch.setattr(cfg, "CONFIG_DIR", Path(home) / ".neptune-memory")
        monkeypatch.setattr(cfg, "CONFIG_PATH", Path(home) / ".neptune-memory" / "config.yaml")


@_pytest.fixture(autouse=True)
def _no_host_keepalive_tools(tmp_path_factory, monkeypatch):
    fakebin = tmp_path_factory.mktemp("host-guard-bin")
    # crontab is covered by _cron_guard (first on PATH, logs refused writes);
    # a second fake here would shadow it and hide violations.
    for name in ("launchctl", "systemctl"):
        p = fakebin / name
        p.write_text(f"#!/bin/sh\necho 'test host guard: real {name} blocked: '\"$*\" >&2\nexit 97\n")
        p.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fakebin}{_os.pathsep}{_os.environ.get('PATH', '')}")


_REAL_DISPATCH = _os.path.join(_os.path.expanduser("~"), ".local", "share",
                               "neptune-memory", "dispatch")


def _real_supervisors():
    """{graph partition: supervisor.meta pid} under the REAL home."""
    out = {}
    try:
        parts = _os.listdir(_REAL_DISPATCH)
    except OSError:
        return out
    for part in parts:
        try:
            with open(_os.path.join(_REAL_DISPATCH, part, "supervisor.meta")) as f:
                out[part] = f.read().split('"pid":')[1].split(",")[0].strip()
        except (OSError, IndexError):
            pass
    return out


def _checkout_git_hooks():
    """This checkout's core.hooksPath ("" when unset).

    None when there is no git binary or the tree is not a git checkout (an
    archive or export of the source, or a host without git): there is no
    checkout config to protect, so the session check is skipped."""
    root = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    if _shutil.which("git") is None or not _os.path.exists(_os.path.join(root, ".git")):
        return None
    r = _subprocess.run(["git", "-C", root, "config", "--get", "core.hooksPath"],
        capture_output=True, text=True)
    return r.stdout.strip() if r.returncode in (0, 1) else f"<rc={r.returncode}>"


#: The real XDG config dir, captured before any fixture clears it: git reads
#: $XDG_CONFIG_HOME/git/config (default ~/.config/git/config) as global too.
_REAL_XDG_CONFIG_HOME = _os.environ.get("XDG_CONFIG_HOME") or ""


def _real_global_git_config():
    """The real HOME's global git config, as `git config --global --list`
    reads it (~/.gitconfig and the XDG file, or $GIT_CONFIG_GLOBAL).

    Every test runs with a temp HOME, so a --global write by code under
    test lands in that temp HOME and every `git config --get` read back
    looks fine. This catches a write that got past the
    temp HOME to the real one. "" when there is none."""
    env = {k: v for k, v in _os.environ.items()
           if k not in ("XDG_CONFIG_HOME", "GIT_DIR", "GIT_COMMON_DIR",
                        "GIT_WORK_TREE")}
    env["HOME"] = _REAL_HOME
    if _REAL_XDG_CONFIG_HOME:
        env["XDG_CONFIG_HOME"] = _REAL_XDG_CONFIG_HOME
    try:
        r = _subprocess.run(["git", "config", "--global", "--list", "--show-origin"],
                            capture_output=True, text=True, env=env, cwd=_REAL_HOME,
                            timeout=30)
    except (OSError, _subprocess.SubprocessError) as exc:
        return f"<error {exc}>"
    # rc 1 with no output: no global config file at all.
    return r.stdout if r.returncode in (0, 1) else f"<rc={r.returncode}>"


def pytest_configure(config):
    # Backfill v2 test markers.
    for line in (
        "oc(id): the owner complaint this test reproduces",
        "repro(mode, observe, observe_import_ok=True, why=''): a fail-first reproduction: on the "
        "code before its fix it fails BY ASSERTION with a message matching observe; an import "
        "error is not a reproduction (mode='import' nodes declare observe_import_ok=False with "
        "a why)",
        "stub_worker(reason): a C-tier test that runs FX-STUB instead of the real executor",
        "attested_team_graph(reason): attested on a team graph, not collected as a CI case",
    ):
        config.addinivalue_line("markers", line)


def pytest_sessionstart(session):
    session.config._real_crontab_before = _read_real_crontab()
    session.config._real_sup_before = _real_supervisors()
    session.config._git_hooks_before = _checkout_git_hooks()
    if session.config._git_hooks_before is None:
        print("NOTE: no git or no .git here; checkout core.hooksPath check skipped")
    session.config._real_gitconfig_before = _real_global_git_config()


def pytest_sessionfinish(session, exitstatus):
    # Mainline guard: any crontab write reached the shim.
    v = _cron_guard.violations()
    if v:
        sys.stderr.write("\nFAIL: crontab write attempted during tests "
                         ":\n" + v + "\n")
        session.exitstatus = 1
    before = getattr(session.config, "_real_crontab_before", None)
    after = _read_real_crontab()
    if before != after:
        session.exitstatus = 1
        print("\nFATAL: the real crontab changed during this test session.\n"
              f"before:\n{before}\nafter:\n{after}")
    hooks_before = getattr(session.config, "_git_hooks_before", None)
    hooks_after = _checkout_git_hooks()
    if hooks_before is not None and hooks_before != hooks_after:
        session.exitstatus = 1
        print("\nFATAL: this checkout's git core.hooksPath changed during this "
              f"test session: before={hooks_before!r} after={hooks_after!r}")
    gc_before = getattr(session.config, "_real_gitconfig_before", None)
    gc_after = _real_global_git_config()
    if gc_before is not None and gc_before != gc_after:
        session.exitstatus = 1
        print("\nFATAL: the real HOME's global git config changed during this "
              f"test session.\nbefore:\n{gc_before}\nafter:\n{gc_after}")
    sb = getattr(session.config, "_real_sup_before", {})
    sa = _real_supervisors()
    # A supervisor that was running and is now gone was killed (a test
    # touched the real HOME): fail. A pid that merely changed is a normal
    # restart by the host's keepalive or a rolling restart: warn only.
    gone = {g: p for g, p in sb.items() if g not in sa}
    if gone:
        session.exitstatus = 1
        print("\nFATAL: the real supervisor(s) stopped during this test session "
              f"(a test touched the real HOME): before={sb} after={sa}")
    elif sb != sa:
        print("\nWARNING: the real supervisor(s) restarted during this test "
              f"session (not attributed to tests): before={sb} after={sa}")


# Package build hosts run pytest from a runtime whose interpreter is not on
# PATH as `python3`, while the scripts under test (bin/tmux/nm-run-state,
# hooks) use `#!/usr/bin/env python3`. Give subprocesses this interpreter
# under that name (Fargate and dev hosts already have one; harmless there).
import shutil as _shutil  # noqa: E402
import tempfile as _tempfile  # noqa: E402

if _shutil.which("python3") is None:
    _shim = _tempfile.mkdtemp(prefix="nm-py3-shim-")
    # An exec wrapper, not a symlink: the build's interpreter locates its own
    # libraries relative to its real path.
    _w = os.path.join(_shim, "python3")
    with open(_w, "w") as _f:
        _f.write("#!/bin/sh\nexec %s \"$@\"\n" % __import__("shlex").quote(sys.executable))
    os.chmod(_w, 0o755)
    os.environ["PATH"] = _shim + os.pathsep + os.environ.get("PATH", "")


import pytest as _pytest  # noqa: E402


@_pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    # Covers setup, call and teardown of one test (NM_TEST_HANG_TIMEOUT).
    with _hang_watchdog.arm(item):
        yield


@pytest.fixture(autouse=True, scope="session")
def _no_audit_exit_handlers():
    """neptune_memory.audit registers audit_close and episode_close to run at
    exit. In the pytest process they would run after the tests put the
    environment back, so on the caller's own audit and episode folders. The
    session takes them off when it ends."""
    yield
    audit = sys.modules.get("neptune_memory.audit")
    if audit is not None:
        atexit.unregister(audit.audit_close)
        atexit.unregister(audit.episode_close)


#: The SIGTERM handler pytest started with, before any test module was
#: collected.
_SIGTERM_AT_START = signal.getsignal(signal.SIGTERM)


def _put_back_the_sigterm_handler():
    if _SIGTERM_AT_START is not None and signal.getsignal(signal.SIGTERM) is not _SIGTERM_AT_START:
        signal.signal(signal.SIGTERM, _SIGTERM_AT_START)


def pytest_collection_finish(session):
    """Test modules that import neptune_memory.server or .audit when they
    are collected set audit's SIGTERM handler (see below) for the whole run:
    put back the one pytest started with."""
    _put_back_the_sigterm_handler()


@pytest.fixture(autouse=True)
def _keep_the_sigterm_handler():
    """neptune_memory.audit sets its own SIGTERM handler when it is first
    imported, which a hook run in the test process does. A SIGTERM would then
    end the running test with SystemExit and compress the episode files the
    test process wrote, so the handler pytest started with is put back after
    each test."""
    yield
    _put_back_the_sigterm_handler()

#: The steps of bin/setup's install() and install_claude() that act outside
#: the target folder:
#: - the graph check, schema bootstrap and MCA procedure lookup (the lookup
#:   also sets NEPTUNE_GRAPH_ID in os.environ when it is not set), the S3
#:   bucket and the S3 Vectors index;
#: - the CloudWatch Logs groups;
#: - the episode-index daemon (systemd unit, LaunchAgent, or a started process);
#: - ~/.neptune-memory/config.yaml (neptune_memory.config fixes the path when
#:   it is first imported, so a temp HOME set later does not move it);
#: - the supervisor's crontab entry and the worker supervisor;
#: - the `claude mcp add-json` registration;
#: - the deploy overlay's host setup (an internal tree's: its git hooks
#:   setting in the checkout, files under HOME).
#: - the embedding preflight (a GraphVersion read and one test embedding).
SETUP_HOST_STEPS = (
    "_embedding_preflight",
    "_bootstrap_graph_and_s3",
    "_ensure_cloudwatch_logs",
    "_ensure_daemon",
    "_ensure_config",
    "_ensure_supervisor_cron",
    "_ensure_supervisor",
    "_register_claude_mcp",
    "_edition_host_setup",
)


@pytest.fixture
def home_of_its_own(tmp_path, monkeypatch):
    """A HOME in tmp_path, for a test that runs hook or server code that
    writes under HOME: graph-health.json in ~/.local/state/neptune-memory,
    telemetry files in ~/.local/share/neptune-memory/telemetry. The telemetry
    folder is looked up again under it (neptune_memory.telemetry keeps the
    folder it found first)."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("NEPTUNE_MEMORY_TELEMETRY_DIR", raising=False)
    from neptune_memory import telemetry
    monkeypatch.setattr(telemetry, "_cached_telemetry_dir", None)
    return home


@pytest.fixture
def setup_offline(tmp_path, monkeypatch):
    """offline(mod, home=None) stubs SETUP_HOST_STEPS on a loaded bin/setup
    module and points HOME at a temp folder. It returns the stubs by name.

    The fixture also refuses every AWS API call, so a step that install()
    gets later, and that is not in SETUP_HOST_STEPS, fails the test with the
    call named. The credential lookups that make HTTP requests of their own
    (EC2 instance metadata, the container credentials endpoint) are turned
    off. A changed NEPTUNE_GRAPH_ID fails the test too.
    """
    import botocore.client

    aws_calls = []

    def no_aws(client, operation, params):
        aws_calls.append(f"{client.meta.service_model.service_name}.{operation}")
        raise RuntimeError("bin/setup tests make no AWS calls")

    monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", no_aws)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    for name in ("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_CONTAINER_CREDENTIALS_FULL_URI"):
        monkeypatch.delenv(name, raising=False)
    graph_id = os.environ.get("NEPTUNE_GRAPH_ID")

    def offline(mod, home=None):
        home = home or tmp_path / "home"
        home.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("HOME", str(home))
        stubs = {name: MagicMock(name=name, return_value=True) for name in SETUP_HOST_STEPS}
        for name, stub in stubs.items():
            monkeypatch.setattr(mod, name, stub)
        return stubs

    yield offline
    assert not aws_calls, f"bin/setup test made AWS calls: {aws_calls}"
    assert os.environ.get("NEPTUNE_GRAPH_ID") == graph_id, "bin/setup test changed NEPTUNE_GRAPH_ID"


@pytest.fixture(autouse=True)
def _reset_embedding_caches():
    """Embedding providers and the graph's embedding identity are cached per
    process; a test must not see another test's provider or graph identity.
    Only resets modules a test has already imported."""
    def reset():
        providers = sys.modules.get("neptune_memory.embedding_providers")
        if providers is not None:
            providers.clear_caches()
        graph = sys.modules.get("neptune_memory.graph")
        if graph is not None and hasattr(graph, "_reset_embedding_identity"):
            graph._reset_embedding_identity()
    reset()
    yield
    reset()
