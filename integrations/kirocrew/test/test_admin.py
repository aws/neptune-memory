# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the maintenance pipeline.

Every case here runs with the PUBLIC host tooling (``public_tooling``: the
edition supplies nothing), or with a neutral fixture edition
(``fixture_tooling``) that proves the app calls each ``host_tooling`` hook in
order and honours its answers. The cases that pin the internal companion's
tooling are tested with it, in the internal edition's own suite.

@module test_admin
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_ROOT))

import json  # noqa: E402
import nmcore  # noqa: E402
from nmcore import admin  # noqa: E402


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    d = Path(os.path.realpath(tmp_path)) / "data"
    d.mkdir(parents=True)
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(d))
    admin._reset_for_test()
    yield d
    admin._reset_for_test()


#: The real host probes, captured before any fixture replaces them. ``getattr``
#: so this file still imports against an admin.py that predates them — the
#: new tests are run against the old code to prove they catch the bug.
REAL_PROBE = getattr(admin, "_probe_python", None)
REAL_PREFLIGHT = getattr(admin, "preflight", None)
REAL_TOOLING = admin._tooling
REAL_HOST_TOOLING = nmcore.host_tooling
#: A real interpreter that can build a venv: the one running the suite.
REAL_BASE = sys.executable
HEALTHY = {"version": (3, 12), "ensurepip": True, "pip": True}
#: The real home, read at import (collection), before conftest moves HOME.
_REAL_HOME = os.path.realpath(os.path.expanduser("~"))


def _refuse_real_home(path: Path) -> None:
    """Tripwire for tests that write under ``~``: a sign-in session file or a
    tool manager's binary there is real. conftest pins HOME for every test,
    but its write guard covers only ~/.kiro and ~/.aws, so these writes would
    go unnoticed if the pin were ever lost."""
    target = os.path.realpath(str(path))
    assert not (target == _REAL_HOME or target.startswith(_REAL_HOME + os.sep)), (
        f"refusing to write {path}: HOME is not isolated for this test")


@pytest.fixture(autouse=True)
def stub_host_probes(monkeypatch):
    """Most tests here drive one pipeline step with a faked ``_run`` and a
    placeholder file at ``.venv/bin/python3``. They predate interpreter
    probing and assume that file is a healthy venv and that the host has
    every prerequisite. This fixture makes that assumption explicit. The
    tests for probing and preflight put the real functions back."""
    monkeypatch.setattr(admin, "_probe_python",
                        lambda py: dict(HEALTHY) if os.path.isfile(py) else {}, raising=False)
    monkeypatch.setattr(admin, "preflight",
                        lambda mode, cfg, tooling=None: {"ok": True, "checks": []}, raising=False)


#: The host tooling the public tree answers: nothing.
PUBLIC_TOOLING: dict = {}


@pytest.fixture(autouse=True)
def public_tooling(monkeypatch):
    """The public edition's host tooling for every case here.

    The suite also runs in an internal tree, whose own companion
    ``nmcore.edition.tree_context()`` would load; this pins the public answer.
    A case that needs an edition uses ``fixture_tooling``.
    """
    monkeypatch.setattr(admin, "_tooling", lambda: dict(PUBLIC_TOOLING))
    monkeypatch.setattr(nmcore, "host_tooling", lambda: dict(PUBLIC_TOOLING))


@pytest.fixture
def fixture_tooling(monkeypatch):
    """A neutral edition: one provider, a workspace marker, a package layout,
    and recording hooks. ``record["calls"]`` lists each hook call in order;
    set ``record["rows"]``, ``record["creds"]`` or ``record["checkout"]`` to
    change what the hooks answer."""
    record = {"calls": [], "rows": [], "creds": True, "checkout": True}

    def preflight(mode, cfg):
        record["calls"].append(("preflight", mode, dict(cfg.get("_host") or {})))
        return [dict(r) for r in record["rows"]]

    def ensure_credentials(cfg, io):
        record["calls"].append(("ensure_credentials", sorted(io)))
        io["say"]("example-idp credentials ready")
        return record["creds"]

    def create_checkout(cfg, ws, io):
        record["calls"].append(("create_checkout", ws, sorted(io)))
        return record["checkout"]

    tooling = {
        "bin_dirs": ["~/.example-tools/bin"],
        "providers": [{"value": "example-idp", "label": "Example IdP", "help": "the one choice"}],
        "default_provider": "example-idp",
        "checkout_layouts": [os.path.join("pkgs", "NeptuneMemory")],
        "text": {"workspace_marker": "example.workspace"},
        "preflight": preflight,
        "ensure_credentials": ensure_credentials,
        "create_checkout": create_checkout,
    }
    monkeypatch.setattr(admin, "_tooling", lambda: tooling)
    monkeypatch.setattr(nmcore, "host_tooling", lambda: tooling)
    record["tooling"] = tooling
    return record


GOOD = {
    "aws_profile": "neptune-memory",
    "account_id": "123456789012",
    "iam_role": "Admin",
    "install_path": "",
}


class TestValidate:
    def test_accepts_a_complete_config(self):
        assert admin.validate(GOOD) == ""

    @pytest.mark.parametrize(
        "patch,fragment",
        [
            ({"account_id": "12345"}, "12 digits"),
            ({"account_id": "12345678901x"}, "12 digits"),
            ({"aws_profile": ""}, "profile"),
            ({"aws_profile": "bad;profile"}, "profile"),
            ({"iam_role": "  "}, "role"),
            ({"iam_role": "role$(whoami)"}, "role"),
            ({"install_path": "relative/path"}, "absolute"),
            ({"install_path": "/a/../../etc"}, '".."'),
            ({"aws_provider": "example-idp"}, "no AWS provider setting"),
            ({"aws_provider": "x;rm"}, "no AWS provider setting"),
        ],
    )
    def test_rejects_bad_values_before_they_reach_a_subprocess(self, patch, fragment):
        assert fragment in admin.validate({**GOOD, **patch})

    def test_blank_install_path_is_allowed(self):
        """Blank means "use the default", not "invalid"."""
        assert admin.validate({**GOOD, "install_path": ""}) == ""

    def test_update_mode_needs_only_the_checkout(self):
        """update runs git pull + bin/setup + launcher install — none of which
        touch the account or role. Demanding them blocked "Update code" on
        hosts with a working checkout that never configured the account fields."""
        bare = {"aws_profile": "", "account_id": "", "iam_role": "",
                "install_path": ""}
        assert admin.validate(bare, "update") == ""
        # The path checks still apply to update — that IS what it uses.
        assert "absolute" in admin.validate(
            {**bare, "install_path": "relative/path"}, "update")


class TestWhich:
    def test_refuses_a_binary_outside_the_allowlist(self):
        assert admin._which("curl") == ""
        assert admin._which("rm") == ""

    def test_resolves_an_allowlisted_binary_when_present(self, monkeypatch):
        monkeypatch.setattr(admin.shutil, "which", lambda n, path=None: "/usr/bin/git")
        monkeypatch.setattr(os.path, "isfile", lambda p: False)
        assert admin._which("git") == "/usr/bin/git"


class TestFreshInstallSetsUpCredentialsAfterTheCheckout:
    """The helper ships in the checkout and runs on its venv, and bin/setup
    (inside Update code) is the first step that needs AWS."""

    def test_checkout_then_credentials_then_update(self, monkeypatch):
        seen = []
        monkeypatch.setattr(admin, "_ensure_checkout", lambda cfg, *a, **k: seen.append("checkout") or True)
        monkeypatch.setattr(admin, "_ensure_credentials", lambda cfg, *a, **k: seen.append("creds") or True)
        monkeypatch.setattr(admin, "_update_code", lambda cfg, *a, **k: seen.append("update") or True)
        admin._reset_for_test()
        assert admin.start("fresh", GOOD)["ok"] is True
        import time
        for _ in range(100):
            if admin.current() and admin.current()["status"] != "running":
                break
            time.sleep(0.02)
        assert seen == ["checkout", "creds", "update"]
        admin._reset_for_test()


class TestSingleJobGuard:
    def test_second_start_is_refused_not_queued(self, monkeypatch):
        """Two pipelines against one checkout and one crontab is the bug."""
        monkeypatch.setattr(admin.threading, "Thread", lambda **kw: type(
            "T", (), {"start": lambda self: None}
        )())
        assert admin.start("update", GOOD)["ok"] is True
        second = admin.start("update", GOOD)
        assert second["ok"] is False
        assert "already running" in second["error"]

    def test_unknown_mode_is_refused(self):
        res = admin.start("rm-rf", GOOD)
        assert res["ok"] is False
        assert "unknown mode" in res["error"]

    def test_invalid_config_is_refused_before_any_thread_starts(self, monkeypatch):
        def no_threads(**kw):
            pytest.fail("must not spawn a worker for an invalid config")

        monkeypatch.setattr(admin.threading, "Thread", no_threads)
        res = admin.start("credentials", {**GOOD, "account_id": "nope"})
        assert res["ok"] is False

    def test_cancel_does_not_release_the_job_slot(self, monkeypatch):
        """Clearing the slot while a pipeline winds down lets a second one in —
        the exact ordering bug found in the KiRoom equivalent's destroy()."""
        monkeypatch.setattr(admin.threading, "Thread", lambda **kw: type(
            "T", (), {"start": lambda self: None}
        )())
        admin.start("update", GOOD)
        assert admin.cancel() is True
        assert admin.running() is True
        assert admin.start("update", GOOD)["ok"] is False

    def test_cancel_with_no_job_is_false(self):
        assert admin.cancel() is False


class TestCheckoutResolution:
    def test_requires_a_bin_setup_marker(self, tmp_path):
        """Without the marker, a stray path could become ``git -C <root> pull``."""
        root = tmp_path / "notacheckout"
        root.mkdir()
        assert admin._resolve_root({"install_path": str(root)}) == ""

    def test_accepts_a_real_checkout(self, tmp_path):
        root = tmp_path / "checkout"
        (root / "bin").mkdir(parents=True)
        (root / "bin" / "setup").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        assert admin._resolve_root({"install_path": str(root)}) == str(root)

    def test_doctor_reports_the_checkout(self, tmp_path, monkeypatch):
        root = tmp_path / "checkout"
        (root / "bin").mkdir(parents=True)
        (root / "bin" / "setup").write_text("x", encoding="utf-8")
        report = nmcore.doctor({**nmcore.DEFAULT_CONFIG, "install_path": str(root)})
        names = {c["name"]: c for c in report["checks"]}
        assert names["checkout"]["ok"] is True


class TestUpdateCodeBootstrapsTheVenv:
    """``bin/setup`` refuses to run without the package installed ("Missing
    dependencies: mcp, detect-secrets"). A FRESH checkout has no venv, so the
    update path must create one and ``pip install .`` before calling setup —
    the README's own sequence. This was the failure right after the workspace
    fix landed the checkout correctly."""

    def _checkout(self, tmp_path):
        root = tmp_path / "ws" / "src" / "NeptuneMemory"
        (root / "bin").mkdir(parents=True)
        (root / "bin" / "setup").write_text("x", encoding="utf-8")
        return root

    def _capture(self, monkeypatch, root, venv_appears_on_create=True):
        calls = []
        venv_py = root / ".venv" / "bin" / "python3"

        def fake_run(argv, cwd=None, env_extra=None, **kw):
            calls.append((list(argv), cwd))
            if argv[1:3] == ["-m", "venv"] and venv_appears_on_create:
                venv_py.parent.mkdir(parents=True, exist_ok=True)
                venv_py.write_text("", encoding="utf-8")
            return 0, ""

        monkeypatch.setattr(admin, "_run", fake_run)
        monkeypatch.setattr(admin, "_which", lambda n: f"/usr/bin/{n}")
        monkeypatch.setattr(admin, "_resolve_bin", lambda n: f"/usr/bin/{n}")
        monkeypatch.setattr(admin, "_step", lambda label: True)
        monkeypatch.setattr(admin, "_say", lambda *a, **k: None)
        return calls, venv_py

    def test_fresh_checkout_gets_a_venv_and_pip_install_before_setup(self, tmp_path, monkeypatch):
        root = self._checkout(tmp_path)
        calls, venv_py = self._capture(monkeypatch, root)
        assert admin._update_code({"install_path": str(root), "graph_id": "g-1"}) is True
        argvs = [c[0] for c in calls]
        i_venv = next(i for i, a in enumerate(argvs) if a[1:3] == ["-m", "venv"])
        i_pip = next(i for i, a in enumerate(argvs) if a[1:4] == ["-m", "pip", "install"])
        i_setup = next(i for i, a in enumerate(argvs) if a[1].endswith("bin/setup"))
        assert i_venv < i_pip < i_setup
        # episode-index deps (tantivy, starlette, uvicorn) are now core —
        # only web extra needed.
        assert argvs[i_pip][-1] == ".[web]"
        assert argvs[i_pip][0] == str(venv_py)
        assert argvs[i_setup][0] == str(venv_py), "setup must run under the venv python"

    def test_existing_venv_is_reused(self, tmp_path, monkeypatch):
        root = self._checkout(tmp_path)
        calls, venv_py = self._capture(monkeypatch, root)
        venv_py.parent.mkdir(parents=True)
        venv_py.write_text("", encoding="utf-8")
        assert admin._update_code({"install_path": str(root)}) is True
        assert not any(c[0][1:3] == ["-m", "venv"] for c in calls)
        assert any(c[0][1:4] == ["-m", "pip", "install"] and c[0][0] == str(venv_py) for c in calls)

    def test_venv_creation_failure_stops_before_setup(self, tmp_path, monkeypatch):
        root = self._checkout(tmp_path)
        calls, _ = self._capture(monkeypatch, root, venv_appears_on_create=False)
        assert admin._update_code({"install_path": str(root)}) is False
        assert not any(c[0][1].endswith("bin/setup") for c in calls if len(c[0]) > 1)


class TestUpdateCodeRestoresSkillLinks:
    def test_update_code_calls_install_skills(self, tmp_path, monkeypatch):
        root = tmp_path / "ws" / "src" / "NeptuneMemory"
        (root / "bin").mkdir(parents=True)
        (root / "bin" / "setup").write_text("x", encoding="utf-8")
        venv_py = root / ".venv" / "bin" / "python3"
        venv_py.parent.mkdir(parents=True)
        venv_py.write_text("", encoding="utf-8")
        monkeypatch.setattr(admin, "_run", lambda argv, cwd=None, env_extra=None, **kw: (0, ""))
        monkeypatch.setattr(admin, "_which", lambda n: f"/usr/bin/{n}")
        monkeypatch.setattr(admin, "_resolve_bin", lambda n: f"/usr/bin/{n}")
        monkeypatch.setattr(admin, "_step", lambda label: True)
        monkeypatch.setattr(admin, "_say", lambda *a, **k: None)
        from nmcore import wiring
        called = {}
        def fake_install(app_root, crew_dir=None):
            called["root"] = app_root
            return {"linked": ["neptune-memory-bootstrap"], "skipped": []}

        monkeypatch.setattr(wiring, "install_skills", fake_install)
        assert admin._update_code({"install_path": str(root)}) is True
        assert "root" in called


class TestUpdateCodeRestartsTheSupervisor:
    """An app Update code pulled new code but left the worker supervisor on
    the modules it imported (its version string did not change), so only a
    disable/enable replaced it (2026-12-03). When the pull moves HEAD and the
    pipeline succeeds, the job restarts it, after releasing the update lock."""

    A, B = "a" * 40, "b" * 40

    def _world(self, tmp_path, monkeypatch, heads, ok=True, restart=None):
        events, said = [], []
        heads = iter(heads)
        monkeypatch.setattr(admin, "_resolve_root", lambda cfg: str(tmp_path))
        monkeypatch.setattr(admin, "_acquire_update_lock", lambda root: (-1, ""))
        monkeypatch.setattr(admin, "_release_update_lock", lambda fd: events.append("released"))
        monkeypatch.setattr(admin, "checkout_head", lambda root: next(heads))
        monkeypatch.setattr(admin, "_update_code_locked",
                            lambda cfg, root: events.append("pipeline") or ok)
        monkeypatch.setattr(admin, "_stamp_installed_head", lambda root: events.append("stamp"))
        monkeypatch.setattr(admin, "_say", said.append)

        def fake_restart(cfg, force=False, **kw):
            events.append(("restart", force))
            return restart or {"ok": True, "action": "relaunch", "requested": True,
                               "detail": "relaunch requested"}

        monkeypatch.setattr(nmcore, "restart_supervisor_if_older", fake_restart)
        return events, said

    def test_a_moved_head_restarts_it_after_the_lock_is_released(self, tmp_path, monkeypatch):
        events, said = self._world(tmp_path, monkeypatch, [self.A, self.B])
        assert admin._update_code({"graph_id": "g-1"}) is True
        assert events == ["pipeline", "stamp", "released", ("restart", True)]
        assert any("restart requested" in s for s in said), said
        assert not any("restarted" in s for s in said), said

    def test_the_job_log_says_what_the_restart_did(self, tmp_path, monkeypatch):
        """The log said "✓ restarted" for a relaunch that was only requested,
        and for one whose stop the running worker refused. A start of a stopped worker is a start; a refused stop
        says the worker keeps the old code."""
        _, said = self._world(tmp_path, monkeypatch, [self.A, self.B],
                              restart={"ok": True, "action": "relaunch", "requested": True, "detail": "x"})
        admin._update_code({"graph_id": "g-1"})
        assert any("restart requested" in s for s in said), said
        _, said = self._world(tmp_path, monkeypatch, [self.A, self.B],
                              restart={"ok": True, "action": "relaunch", "detail": "started"})   # it was not running
        admin._update_code({"graph_id": "g-1"})
        assert any("started on the new code" in s for s in said), said
        _, said = self._world(tmp_path, monkeypatch, [self.A, self.B],
                              restart={"ok": False, "action": "none", "refused": True,
                                       "detail": "could not signal pid 7: EPERM"})
        admin._update_code({"graph_id": "g-1"})
        assert any("could not signal the running background worker (could not signal pid 7: EPERM)" in s
                   and "keeps the old code" in s for s in said), said

    def test_an_unmoved_head_leaves_it_alone(self, tmp_path, monkeypatch):
        events, _ = self._world(tmp_path, monkeypatch, [self.A, self.A])
        assert admin._update_code({"graph_id": "g-1"}) is True
        assert events == ["pipeline", "stamp", "released"]

    @pytest.mark.parametrize("heads", (["", "b" * 40], ["a" * 40, ""]))
    def test_an_unreadable_head_leaves_it_alone(self, tmp_path, monkeypatch, heads):
        events, _ = self._world(tmp_path, monkeypatch, heads)
        assert admin._update_code({"graph_id": "g-1"}) is True
        assert ("restart", True) not in events

    def test_a_failed_update_does_not_restart_it(self, tmp_path, monkeypatch):
        events, said = self._world(tmp_path, monkeypatch, [self.A, self.B], ok=False)
        assert admin._update_code({"graph_id": "g-1"}) is False
        assert events == ["pipeline", "released"]
        assert any("was not restarted" in s for s in said), said

    def test_no_graph_no_restart(self, tmp_path, monkeypatch):
        events, _ = self._world(tmp_path, monkeypatch, [self.A, self.B])
        assert admin._update_code({}) is True
        assert ("restart", True) not in events

    def test_a_failed_restart_is_reported_and_the_update_still_succeeds(self, tmp_path, monkeypatch):
        events, said = self._world(tmp_path, monkeypatch, [self.A, self.B],
                                   restart={"ok": False, "action": "none", "detail": "OSError"})
        assert admin._update_code({"graph_id": "g-1"}) is True
        assert any("restart failed (OSError)" in s for s in said), said

    def test_checkout_head_reads_a_real_repo_and_nothing_else(self, tmp_path, monkeypatch):
        import shutil
        git = shutil.which("git")
        if not git:
            pytest.skip("git is not installed")
        monkeypatch.setattr(admin, "_which", lambda n: shutil.which(n))
        repo = tmp_path / "repo"
        repo.mkdir()
        run = lambda *a: subprocess.run([git, "-C", str(repo), "-c", "user.name=t",  # noqa: E731
                                         "-c", "user.email=t@x", "-c", "commit.gpgsign=false",
                                         *a], check=True, capture_output=True, text=True)
        run("init", "-q")
        (repo / "f").write_text("a")
        run("add", "f")
        run("commit", "-qm", "A")
        want = run("rev-parse", "HEAD").stdout.strip()
        monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))   # stripped, not followed
        assert admin.checkout_head(str(repo)) == want
        assert admin.checkout_head(str(tmp_path / "missing")) == ""
        assert admin.checkout_head("") == ""
        (repo / ".venv").mkdir()
        admin._stamp_installed_head(str(repo))   # what the supervisor re-execs onto
        assert (repo / ".venv" / admin.INSTALLED_HEAD_STAMP).read_text() == want + "\n"
        assert [p.name for p in (repo / ".venv").iterdir()] == [admin.INSTALLED_HEAD_STAMP]


class TestUpdateCodeRefreshesAppCopy:
    """The gateway kept running the installed app COPY."""

    def _world(self, tmp_path, monkeypatch, perms=("/api/apps/neptune-memory",)):
        base = Path(os.path.realpath(tmp_path))
        root, app = base / "co", base / "apps" / "neptune-memory"
        for d, api in ((root / "integrations" / "kirocrew", list(perms)), (app, ["/api/apps/neptune-memory"])):
            (d / "backend").mkdir(parents=True)
            (d / "app.json").write_text(json.dumps({"name": "neptune-memory", "permissions": {"api": api}}))
            (d / "backend" / "hooks.py").write_text("new" if d != app else "old")
        for f in (root / "bin" / "setup", root / ".venv" / "bin" / "python3", app / "data" / "config.json"):
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("{}")
        for keep in ("installed.json", ".app_secret", "approved-grants.json"):
            (app / keep).write_text("{}")
        lines = []
        monkeypatch.setattr(admin, "_run", lambda argv, cwd=None, env_extra=None, **kw: (0, ""))
        monkeypatch.setattr(admin, "_which", lambda n: f"/usr/bin/{n}")
        monkeypatch.setattr(admin, "_step", lambda label: lines.append(f"▶ {label}") or True)
        monkeypatch.setattr(admin, "_say", lines.append)
        monkeypatch.setattr(admin, "_installed_app_root", lambda: app)
        from nmcore import wiring
        monkeypatch.setattr(wiring, "install_skills", lambda r, crew_dir=None: {"linked": [], "skipped": []})
        return root, app, lines

    def test_update_code_syncs_the_app_copy_and_keeps_gateway_files(self, tmp_path, monkeypatch):
        root, app, lines = self._world(tmp_path, monkeypatch)
        assert admin._update_code({"install_path": str(root)}) is True
        assert "▶ refresh installed app copy" in lines
        assert (app / "backend" / "hooks.py").read_text() == "new"
        for keep in ("installed.json", ".app_secret", "approved-grants.json", "data/config.json"):
            assert (app / keep).read_text() == "{}", keep
        assert any(line.startswith("✓ app copy") and "refreshed" in line for line in lines), lines

    def test_widened_permissions_are_left_to_the_owner(self, tmp_path, monkeypatch):
        root, app, lines = self._world(tmp_path, monkeypatch, perms=("/api/apps/neptune-memory", "/api/x"))
        assert admin._update_code({"install_path": str(root)}) is True
        assert (app / "backend" / "hooks.py").read_text() == "old"
        assert any(line.startswith("⚠ app copy") and "not refreshed: app.json changes permissions" in line
                   and "kirocrew app update" in line for line in lines), lines

    def test_a_failed_sync_fails_the_job(self, tmp_path, monkeypatch):
        root, _app, lines = self._world(tmp_path, monkeypatch)
        from nmcore import app_refresh
        monkeypatch.setattr(app_refresh, "refresh", lambda s, d: (_ for _ in ()).throw(OSError("disk full")))
        assert admin._update_code({"install_path": str(root)}) is False
        assert any("stopped part way" in line for line in lines), lines


class TestUpdateCodeRewiresAgentMcp:
    """bin/setup --global-agents overwrites the app's shim entry in every
    NeptuneMemory* config with its own direct mcp-server form. Only on_startup
    used to put the shim back, and a Maintenance job no longer ends in a gateway
    restart — so after Fresh install every sandboxed agent had AWS_PROFILE (which
    the sandbox cannot read) and no credentials (observed 2026-10-07). The
    per-turn repair cannot cover: the kiro-cli sandbox denies ~/.kiro/agents
    writes. The job runs in the gateway, so it must re-wire itself."""

    def _setup_world(self, tmp_path, monkeypatch, *, setup_code=0):
        home = Path(os.path.realpath(tmp_path)) / "home"
        agents = home / ".kiro" / "agents"
        agents.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        root = Path(os.path.realpath(tmp_path)) / "co"
        (root / "bin").mkdir(parents=True)
        (root / "bin" / "setup").write_text("", encoding="utf-8")
        server = root / "neptune-memory" / "bin" / "mcp-server"
        server.parent.mkdir(parents=True)
        server.write_text("", encoding="utf-8")
        venv_py = root / ".venv" / "bin" / "python3"
        venv_py.parent.mkdir(parents=True)
        venv_py.write_text("", encoding="utf-8")
        cfg = {**nmcore.load_config(), "install_path": str(root), "graph_id": "g-x"}
        nmcore.save_config(cfg)
        setup_form = {
            "command": str(venv_py),
            "args": [str(server)],
            "env": {"NEPTUNE_GRAPH_ID": "g-x", "AWS_PROFILE": "neptune-memory"},
        }

        def fake_run(argv, cwd=None, env_extra=None, **kw):
            # What bin/setup --global-agents does to the agent dir.
            if len(argv) > 1 and argv[1].endswith("bin/setup"):
                (agents / "NeptuneMemory.json").write_text(
                    json.dumps({"name": "NeptuneMemory",
                                "mcpServers": {"neptune-memory": setup_form}}),
                    encoding="utf-8",
                )
                return setup_code, ""
            return 0, ""

        said = []
        monkeypatch.setattr(admin, "_run", fake_run)
        monkeypatch.setattr(admin, "_which", lambda n: f"/usr/bin/{n}")
        monkeypatch.setattr(admin, "_resolve_bin", lambda n: f"/usr/bin/{n}")
        monkeypatch.setattr(admin, "_step", lambda label: True)
        monkeypatch.setattr(admin, "_say", lambda line, *a, **k: said.append(line))
        from nmcore import wiring
        monkeypatch.setattr(wiring, "install_skills", lambda app_root, crew_dir=None: {"linked": [], "skipped": []})
        monkeypatch.setattr(wiring, "core_server_spec", lambda: None)
        monkeypatch.setattr(wiring, "cron_server_spec", lambda: None)
        return cfg, agents, setup_form, said

    def test_setup_form_is_replaced_by_the_shim(self, tmp_path, monkeypatch):
        cfg, agents, setup_form, said = self._setup_world(tmp_path, monkeypatch)
        assert admin._update_code(cfg) is True
        entry = json.loads((agents / "NeptuneMemory.json").read_text(encoding="utf-8"))["mcpServers"]["neptune-memory"]
        assert entry != setup_form
        assert any(a.endswith("nm-kirocrew-mcp-shim") for a in entry["args"])
        assert "AWS_PROFILE" not in entry["env"]
        assert entry["env"]["AWS_SHARED_CREDENTIALS_FILE"] == "${AWS_SHARED_CREDENTIALS_FILE}"
        assert any("agent MCP entries" in line for line in said)

    def test_failed_setup_does_not_rewire(self, tmp_path, monkeypatch):
        cfg, agents, setup_form, _ = self._setup_world(tmp_path, monkeypatch, setup_code=1)
        assert admin._update_code(cfg) is False
        entry = json.loads((agents / "NeptuneMemory.json").read_text(encoding="utf-8"))["mcpServers"]["neptune-memory"]
        assert entry == setup_form

    def test_rewire_failure_is_reported_not_raised(self, tmp_path, monkeypatch):
        cfg, _, _, said = self._setup_world(tmp_path, monkeypatch)
        from nmcore import wiring

        def boom(*a, **k):
            raise OSError("denied")

        monkeypatch.setattr(wiring, "rewire_agent_configs", boom)
        assert admin._update_code(cfg) is True
        assert any("re-wire failed" in line for line in said)


class TestJobSnapshot:
    def test_no_job_yields_none(self):
        assert admin.current() is None

    def test_log_is_bounded(self, monkeypatch):
        admin._job = admin.Job("update")
        for i in range(2500):
            admin._say(f"line {i}")
        snap = admin.current()
        assert len(snap["lines"]) <= 400  # snapshot cap
        assert len(admin._job.lines) <= 2000  # in-memory cap



class TestSetupIsDeferredWithoutAGraph:
    """A store user enables the app before they have a graph. The checkout,
    venv and launchers need no AWS; bin/setup does (it refuses without
    NEPTUNE_GRAPH_ID), so it waits for the id instead of failing the job."""

    def test_no_graph_skips_bin_setup_but_still_installs_launchers(self, tmp_path, monkeypatch):
        root = tmp_path / "co"
        (root / "bin").mkdir(parents=True)
        (root / "bin" / "setup").write_text("", encoding="utf-8")
        (root / "bin" / "install-launchers").write_text("", encoding="utf-8")
        calls = []

        def fake_run(argv, cwd=None, env_extra=None, **kw):
            calls.append(list(argv))
            if argv[1:3] == ["-m", "venv"]:
                (root / ".venv" / "bin").mkdir(parents=True, exist_ok=True)
                (root / ".venv" / "bin" / "python3").write_text("", encoding="utf-8")
            return 0, ""

        said = []
        monkeypatch.setattr(admin, "_run", fake_run)
        monkeypatch.setattr(admin, "_which", lambda n: f"/usr/bin/{n}")
        monkeypatch.setattr(admin, "_resolve_bin", lambda n: f"/usr/bin/{n}")
        monkeypatch.setattr(admin, "_step", lambda label: True)
        monkeypatch.setattr(admin, "_say", lambda line, *a, **k: said.append(line))
        monkeypatch.setattr(admin.wiring if hasattr(admin, "wiring") else __import__("nmcore.wiring", fromlist=["x"]), "install_skills", lambda app_root: {"linked": [], "skipped": []})
        assert admin._update_code({"install_path": str(root)}) is True
        assert not any(a[1].endswith("bin/setup") for a in calls), "bin/setup must not run without a graph"
        assert any(a[1].endswith("install-launchers") for a in calls)
        # Never move another checkout's launchers onto the store clone.
        assert all("--keep-foreign" in a for a in calls if a[1].endswith("install-launchers"))
        assert any("deferred" in line for line in said)


class TestCheckoutComesFromTheStoreClone:
    """A registry install leaves the whole repo under <crew>/app-sources/
    neptune-memory. Fresh install copies THAT (local git clone, origin re-pointed
    at the real remote) instead of requiring a build tool and re-fetching."""

    def _wire(self, monkeypatch, store, remote="ssh://git.example.com/pkg/NeptuneMemory"):
        calls = []

        def fake_run(argv, cwd=None, env_extra=None, **kw):
            calls.append(list(argv))
            if argv[1:4] == ["-C", store, "remote"]:
                return 0, remote + "\n"
            if argv[-2:] == ["--abbrev-ref", "HEAD"]:
                return 0, "mainline\n"
            return 0, ""

        monkeypatch.setattr(admin, "_run", fake_run)
        monkeypatch.setattr(admin, "_which", lambda n: f"/usr/bin/{n}")
        monkeypatch.setattr(admin, "_resolve_bin", lambda n: f"/usr/bin/{n}")
        monkeypatch.setattr(admin, "_update_code", lambda cfg, *a, **k: True)
        monkeypatch.setattr(admin, "_step", lambda label: True)
        monkeypatch.setattr(admin, "_say", lambda *a, **k: None)
        monkeypatch.setattr(admin, "store_source_clone", lambda: store)
        return calls

    def test_store_clone_needs_only_git_and_origin_is_repointed(self, tmp_path, monkeypatch):
        store = str(tmp_path / "crew" / "app-sources" / "neptune-memory")
        calls = self._wire(monkeypatch, store)
        dest = tmp_path / "NeptuneMemory"
        assert admin._fresh_install({"install_path": str(dest)}) is True
        assert {os.path.basename(a[0]) for a in calls} == {"git"}, calls
        clone = next(a for a in calls if a[1] == "clone")
        assert clone[-2:] == [store, str(dest)]
        seturl = next(a for a in calls if a[1:3] == ["-C", str(dest)] and "set-url" in a)
        assert seturl[-1] == "ssh://git.example.com/pkg/NeptuneMemory"
        refspec = next(a for a in calls if "remote.origin.fetch" in a)
        assert refspec[-1] == "+refs/heads/mainline:refs/remotes/origin/mainline"

    def test_non_empty_foreign_dir_is_refused(self, tmp_path, monkeypatch):
        calls = self._wire(monkeypatch, str(tmp_path / "store"))
        dest = tmp_path / "docs"
        dest.mkdir()
        (dest / "notes.txt").write_text("mine", encoding="utf-8")
        assert admin._fresh_install({"install_path": str(dest)}) is False
        assert calls == []


class TestCheckoutModeNeedsNoCredentials:
    def test_validate_accepts_checkout_without_account_fields(self):
        assert admin.validate({}, "checkout") == ""
        assert admin.validate({}, "fresh") != ""

    def test_checkout_mode_runs_fresh_install_without_vending(self, monkeypatch):
        seen = []
        monkeypatch.setattr(admin, "_ensure_credentials", lambda cfg, *a, **k: seen.append("creds") or True)
        monkeypatch.setattr(admin, "_fresh_install", lambda cfg, *a, **k: seen.append("fresh") or True)
        admin._reset_for_test()
        res = admin.start("checkout", {"install_path": "/tmp/x"})
        assert res["ok"] is True
        import time
        for _ in range(50):
            if admin.current() and admin.current()["status"] != "running":
                break
            time.sleep(0.02)
        assert seen == ["fresh"]
        admin._reset_for_test()


class TestDefaultPathAcceptsAGitCloneAtTheRoot:
    """The store path clones INTO ~/KiroCrew_NeptuneMemory (bin/setup at the root). With a
    blank install_path the candidates used to be only <ws>/src/NeptuneMemory —
    the build-tool workspace shape — so the clone never resolved and every enable re-kicked a
    checkout job that then refused the "non-empty" directory."""

    def test_blank_install_path_resolves_a_root_clone(self, tmp_path, monkeypatch):
        monkeypatch.setattr(nmcore, "DEFAULT_WORKSPACE", str(tmp_path / "NeptuneMemory"))
        co = tmp_path / "NeptuneMemory" / "bin"
        co.mkdir(parents=True)
        (co / "setup").write_text("", encoding="utf-8")
        assert nmcore.checkout_root({}) == str(tmp_path / "NeptuneMemory")


class TestVenvBaseInterpreterIsAtLeast310:
    """Amazon Linux 2's bare python3 is 3.7; a venv built on it cannot install
    mcp (>=3.10) and the checkout job died at `pip install`. Prefer the newest
    qualifying pythonX.Y on PATH; fall back to the gateway's own interpreter."""

    def test_skips_an_old_python3_for_a_newer_versioned_one(self, monkeypatch):
        paths = {"python3": "/usr/bin/python3", "python3.12": "/opt/bin/python3.12"}
        monkeypatch.setattr(admin, "_which", lambda n: paths.get(n, ""))
        monkeypatch.setattr(admin, "_resolve_bin", lambda n: paths.get(n, ""))
        monkeypatch.setattr(admin, "_probe_python", lambda py: {**HEALTHY, "version": (3, 7)}
                            if py.endswith("/python3") else dict(HEALTHY))
        assert admin._find_python() == "/opt/bin/python3.12"

    def test_falls_back_to_the_gateway_interpreter(self, monkeypatch):
        monkeypatch.setattr(admin, "_which", lambda n: "/usr/bin/python3" if n == "python3" else "")
        monkeypatch.setattr(admin, "_resolve_bin", lambda n: "/usr/bin/python3" if n == "python3" else "")
        monkeypatch.setattr(admin, "_probe_python", lambda py: {**HEALTHY, "version": (3, 7)}
                            if py == "/usr/bin/python3" else dict(HEALTHY))
        monkeypatch.setattr(admin.sys, "executable", "/opt/kirocrew/bin/python3.12")
        assert admin._find_python() == "/opt/kirocrew/bin/python3.12"

    def test_stops_probing_at_the_first_qualifying_interpreter(self, monkeypatch):
        """every candidate was probed (a subprocess with a
        20 s timeout each) even when the first one qualified, and _venv_base
        probed the winner a second time."""
        paths = {"python3.13": "/opt/bin/python3.13", "python3.12": "/opt/bin/python3.12",
                 "python3": "/opt/bin/python3"}
        monkeypatch.setattr(admin, "_which", lambda n: paths.get(n, ""))
        monkeypatch.setattr(admin, "_resolve_bin", lambda n: paths.get(n, ""))
        monkeypatch.setattr(admin.sys, "executable", "")
        probed = []
        monkeypatch.setattr(admin, "_probe_python", lambda py: probed.append(py) or dict(HEALTHY))
        assert admin._find_python() == "/opt/bin/python3.13"
        assert probed == ["/opt/bin/python3.13"]
        probed.clear()
        kind, py, probe = admin._venv_base()
        assert (kind, py, probe) == ("python", "/opt/bin/python3.13", HEALTHY)
        assert probed == ["/opt/bin/python3.13"]

    def test_venv_creation_uses_the_found_interpreter(self, tmp_path, monkeypatch):
        root = tmp_path / "co"
        root.mkdir()
        calls = []

        def fake_run(argv, cwd=None, env_extra=None, **kw):
            calls.append(list(argv))
            if argv[1:3] == ["-m", "venv"]:
                (root / ".venv" / "bin").mkdir(parents=True)
                (root / ".venv" / "bin" / "python3").write_text("", encoding="utf-8")
            return 0, ""

        monkeypatch.setattr(admin, "_run", fake_run)
        monkeypatch.setattr(admin, "_find_python", lambda: "/opt/bin/python3.12")
        monkeypatch.setattr(admin, "_step", lambda label: True)
        monkeypatch.setattr(admin, "_say", lambda *a, **k: None)
        assert admin._ensure_venv(str(root)) == str(root / ".venv" / "bin" / "python3")
        assert calls[0][:3] == ["/opt/bin/python3.12", "-m", "venv"]


class TestWhichCoversHomebrewAndUserLocalBins:
    """A launchd-started gateway on macOS has PATH=/usr/bin:/bin:..., where
    python3 is Apple's 3.9. The user's python3.12 is in Homebrew's prefix."""

    def test_homebrew_python_is_found_when_not_on_path(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PATH", "/usr/bin:/bin")
        brew = tmp_path / "opt" / "homebrew" / "bin"
        brew.mkdir(parents=True)
        py = brew / "python3.12"
        py.write_text("#!/bin/sh\n", encoding="utf-8")
        py.chmod(0o755)
        monkeypatch.setattr(admin, "_EXTRA_BIN_DIRS", (str(brew),))
        monkeypatch.setattr(admin.os.path, "expanduser", lambda p: p)
        assert admin._which("python3.12") == str(py)

    def test_search_path_appends_extras_after_path_without_duplicates(self, monkeypatch):
        monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin")
        monkeypatch.setattr(admin, "_EXTRA_BIN_DIRS", ("/opt/homebrew/bin", "/usr/local/bin"))
        assert admin._search_path() == "/usr/local/bin:/usr/bin:/opt/homebrew/bin"


class TestDefaultWorkspaceIsAppOwned:
    """Blank install_path → ~/KiroCrew_NeptuneMemory: named for what it is, the
    checkout THIS app manages, so it never reads as (or collides with) a
    developer's own ~/NeptuneMemory workspace."""

    def test_blank_path_means_the_app_owned_default(self, monkeypatch, tmp_path):
        monkeypatch.setattr(nmcore, "DEFAULT_WORKSPACE", str(tmp_path / "KiroCrew_NeptuneMemory"))
        assert nmcore.workspace_root({}) == str(tmp_path / "KiroCrew_NeptuneMemory")
        assert nmcore.checkout_root({}) == ""


class TestInstallGapNamesTheMissingHalf:
    def _co(self, tmp_path, venv=True):
        root = tmp_path / "co"
        (root / "bin").mkdir(parents=True)
        (root / "bin" / "setup").write_text("", encoding="utf-8")
        if venv:
            (root / ".venv" / "bin").mkdir(parents=True)
            (root / ".venv" / "bin" / "python3").write_text("", encoding="utf-8")
        return root

    def test_no_checkout_is_a_checkout_gap(self, tmp_path):
        assert nmcore.install_gap({"install_path": str(tmp_path / "nothing")})[0] == "checkout"

    def test_missing_venv_is_an_update_gap(self, tmp_path, monkeypatch):
        root = self._co(tmp_path, venv=False)
        monkeypatch.setattr(nmcore, "which_cli", lambda n: f"/bin/{n}")
        assert nmcore.install_gap({"install_path": str(root)}) == ("update", "the checkout has no .venv")

    def test_missing_launcher_is_an_update_gap(self, tmp_path, monkeypatch):
        root = self._co(tmp_path)
        monkeypatch.setattr(nmcore, "which_cli", lambda n: "" if n == "neptune-memory-mcp" else f"/bin/{n}")
        mode, reason = nmcore.install_gap({"install_path": str(root)})
        assert mode == "update" and "neptune-memory-mcp" in reason

    def test_complete_install_has_no_gap(self, tmp_path, monkeypatch):
        root = self._co(tmp_path)
        monkeypatch.setattr(nmcore, "which_cli", lambda n: f"/bin/{n}")
        assert nmcore.install_gap({"install_path": str(root)}) == ("", "")


class TestLastJobSurvivesTheProcess:
    """The Maintenance card asks GET /job; with the job only in memory, a
    failure before a gateway restart (or with the page closed) vanished."""

    def test_finished_job_is_persisted_and_read_back(self, tmp_path, monkeypatch):
        monkeypatch.setattr(admin, "_last_job_path", lambda: tmp_path / "last-job.json")
        admin._reset_for_test()
        j = admin.Job("checkout")
        j.status, j.lines = "failed", ["[10:00:00] ✗ pip install . failed"]
        admin._persist(j)
        assert admin.current() is not None
        got = admin.current()
        assert got["mode"] == "checkout" and got["status"] == "failed" and got["persisted"] is True
        assert "pip install" in got["lines"][0]

    def test_in_memory_job_wins_over_the_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr(admin, "_last_job_path", lambda: tmp_path / "last-job.json")
        admin._persist(admin.Job("update"))
        admin._reset_for_test()
        with admin._lock:
            admin._job = admin.Job("fresh")
        try:
            assert admin.current()["mode"] == "fresh" and "persisted" not in admin.current()
        finally:
            admin._reset_for_test()

    def test_a_running_record_from_a_dead_process_is_not_replayed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(admin, "_last_job_path", lambda: tmp_path / "last-job.json")
        admin._reset_for_test()
        (tmp_path / "last-job.json").write_text(json.dumps({"mode": "fresh", "status": "running", "lines": []}), encoding="utf-8")
        assert admin.current() is None

    def test_worker_persists_on_completion(self, tmp_path, monkeypatch):
        monkeypatch.setattr(admin, "_last_job_path", lambda: tmp_path / "last-job.json")
        monkeypatch.setattr(admin, "_update_code", lambda cfg, *a, **k: False)
        admin._reset_for_test()
        assert admin.start("update", {"install_path": "/tmp/x"})["ok"] is True
        import time
        for _ in range(200):  # the status flips under the lock; the file lands just after
            if (tmp_path / "last-job.json").exists():
                break
            time.sleep(0.02)
        admin._reset_for_test()
        assert json.loads((tmp_path / "last-job.json").read_text(encoding="utf-8"))["status"] == "failed"


class TestDoctorNamesTheRemedy:
    def test_launcher_detail_says_update_code_when_a_checkout_exists(self, tmp_path, monkeypatch):
        root = tmp_path / "co" / "bin"
        root.mkdir(parents=True)
        (root / "setup").write_text("", encoding="utf-8")
        monkeypatch.setattr(nmcore, "which_cli", lambda n: "")
        checks = {c["name"]: c for c in nmcore.doctor({"install_path": str(tmp_path / "co"), "graph_id": "g-1"})["checks"]}
        assert "run Update code" in checks["neptune-memory-mcp"]["detail"]

    def test_launcher_detail_says_fresh_install_without_a_checkout(self, tmp_path, monkeypatch):
        monkeypatch.setattr(nmcore, "which_cli", lambda n: "")
        checks = {c["name"]: c for c in nmcore.doctor({"install_path": str(tmp_path / "none")})["checks"]}
        assert "run Fresh install" in checks["neptune-memory-mcp"]["detail"]
        assert "run Fresh install" in checks["checkout"]["detail"]


class TestDoctorCredentialsRow:
    """The aws_credentials row is the edition's answer (host_tooling
    ``credentials_check(cfg, root) -> {ok, detail}``, T272). The public app
    loads no helper file and holds no helper state names; how an edition
    checks its helper is the edition's (its own tests cover that)."""

    def _row(self, tmp_path, monkeypatch, check, cfg=None):
        co = tmp_path / "co"
        (co / "bin").mkdir(parents=True, exist_ok=True)
        (co / "bin" / "setup").write_text("", encoding="utf-8")
        monkeypatch.setattr(nmcore, "_in_credential_sandbox", lambda: False)
        monkeypatch.setattr(nmcore, "_tooling_or_public", lambda: {"credentials_check": check})
        cfg = {"install_path": str(co), "aws_profile": "neptune-memory"} if cfg is None else cfg
        return nmcore._credentials_check(cfg)

    @pytest.mark.parametrize("ok", [True, False, None])
    def test_the_row_is_the_editions_answer(self, tmp_path, monkeypatch, ok):
        row = self._row(tmp_path, monkeypatch, lambda cfg, root: {"ok": ok, "detail": "edition says"})
        assert row == {"name": "aws_credentials", "ok": ok, "detail": "edition says"}

    def test_the_check_gets_the_config_and_the_checkout_root(self, tmp_path, monkeypatch):
        seen = []

        def check(cfg, root):
            seen.append((dict(cfg), root))
            return {"ok": True, "detail": "d"}

        self._row(tmp_path, monkeypatch, check)
        assert seen == [({"install_path": str(tmp_path / "co"), "aws_profile": "neptune-memory"},
                         str(tmp_path / "co"))]

    def test_without_a_checkout_the_root_is_empty(self, tmp_path, monkeypatch):
        seen = []

        def check(cfg, root):
            seen.append(root)
            return {"ok": None, "detail": "no checkout"}

        row = self._row(tmp_path, monkeypatch, check,
                        cfg={"install_path": str(tmp_path / "none"), "aws_profile": "p"})
        assert seen == [""] and row["ok"] is None

    def test_the_check_cannot_change_the_apps_config(self, tmp_path, monkeypatch):
        cfg = {"install_path": str(tmp_path / "co"), "aws_profile": "neptune-memory"}

        def check(c, root):
            c["aws_profile"] = "changed"
            return {"ok": True, "detail": "d"}

        self._row(tmp_path, monkeypatch, check, cfg=cfg)
        assert cfg["aws_profile"] == "neptune-memory"

    def test_a_raising_check_is_neutral_and_never_raises(self, tmp_path, monkeypatch):
        def check(cfg, root):
            raise RuntimeError("helper broke")

        row = self._row(tmp_path, monkeypatch, check)
        assert row == {"name": "aws_credentials", "ok": None,
                       "detail": "not checked (RuntimeError: helper broke)"}

    @pytest.mark.parametrize("answer", [None, "ok", ["ok"], {}, {"detail": "no ok"}, {"ok": "yes", "detail": "d"},
                                        {"ok": 1, "detail": "d"}, {"ok": True, "detail": 3},
                                        {"ok": True, "detail": "d", "state": "ok"}])
    def test_a_bad_answer_is_neutral(self, tmp_path, monkeypatch, answer):
        """An answer outside ``{ok: True|False|None, detail: str}`` checked
        nothing the app can show: neutral, never raises, never green."""
        row = self._row(tmp_path, monkeypatch, lambda cfg, root: answer)
        assert row["ok"] is None and row["detail"].startswith("not checked (bad answer")

    def test_a_long_detail_is_cut(self, tmp_path, monkeypatch):
        row = self._row(tmp_path, monkeypatch, lambda cfg, root: {"ok": False, "detail": "x" * 5000})
        assert row["ok"] is False and len(row["detail"]) <= nmcore.CREDENTIALS_DETAIL_MAX

    def test_an_edition_without_a_check_is_not_checked(self, tmp_path, monkeypatch):
        """The public edition has no credentials_check, so the row is
        neutral without reading the checkout."""
        monkeypatch.setattr(nmcore, "_in_credential_sandbox", lambda: False)
        monkeypatch.setattr(nmcore, "_tooling_or_public", lambda: {})
        row = nmcore._credentials_check({"install_path": str(tmp_path), "aws_profile": "neptune-memory"})
        assert row == {"name": "aws_credentials", "ok": None,
                       "detail": "not checked (this edition has no credentials check)"}

    def test_a_non_callable_check_is_not_checked(self, tmp_path, monkeypatch):
        row = self._row(tmp_path, monkeypatch, "bin/some-helper")
        assert row["ok"] is None and row["detail"] == "not checked (this edition has no credentials check)"

    def test_without_a_profile_the_check_is_not_called(self, tmp_path, monkeypatch):
        def check(cfg, root):
            raise AssertionError("called without a profile")

        row = self._row(tmp_path, monkeypatch, check, cfg={"install_path": str(tmp_path / "co")})
        assert row == {"name": "aws_credentials", "ok": None,
                       "detail": "not checked (no AWS profile configured)"}

    def test_the_public_app_loads_no_helper_file(self):
        """T272: the helper's state names and its in-process loader are the
        edition's; the public app keeps neither."""
        src = (Path(nmcore.__file__)).read_text(encoding="utf-8")
        assert "SourceFileLoader" not in src
        # Checked by allowlist, not by naming the edition's internals: the
        # only credential names the public app keeps are its own doctor row,
        # its sandbox probe and the row's detail cap. Any other "cred" name
        # (a state table, a loader, a cached helper module) is a leak back.
        assert self._cred_names(nmcore) == self.PUBLIC_CRED_NAMES

    #: The public app's own credential names (the doctor row and its seam use).
    PUBLIC_CRED_NAMES = frozenset({"CREDENTIALS_DETAIL_MAX", "_credentials_check", "_in_credential_sandbox"})

    @staticmethod
    def _cred_names(module):
        return frozenset(n for n in dir(module) if "cred" in n.lower())

    def test_the_cred_name_check_catches_a_reintroduced_internal(self, monkeypatch):
        """The allowlist check above fails when any extra credential name
        comes back, whatever it is called."""
        for name in ("_CRED_STATES_X", "_load_cred_x", "_cred_x", "credential_x"):
            with monkeypatch.context() as m:
                m.setattr(nmcore, name, object(), raising=False)
                assert self._cred_names(nmcore) != self.PUBLIC_CRED_NAMES, name
        assert self._cred_names(nmcore) == self.PUBLIC_CRED_NAMES

    def test_inside_the_sandbox_the_row_is_neutral_not_green(self, tmp_path, monkeypatch):
        """"not checked inside the credential sandbox" read as
        healthy. A not-checked row is ok=None: neither green nor a failure."""
        monkeypatch.setattr(nmcore, "_in_credential_sandbox", lambda: True)
        row = nmcore._credentials_check({"install_path": str(tmp_path), "aws_profile": "neptune-memory"})
        assert row["ok"] is None and "sandbox" in row["detail"]

    def test_a_neutral_row_neither_fails_the_doctor_nor_reads_as_missing(self, tmp_path, monkeypatch):
        monkeypatch.setattr(nmcore, "_credentials_check",
                            lambda cfg: {"name": "aws_credentials", "ok": None, "detail": "not checked"})
        monkeypatch.setattr(nmcore, "which_cli", lambda n: f"/bin/{n}")
        root = tmp_path / "co"
        (root / "bin").mkdir(parents=True)
        (root / "bin" / "setup").write_text("", encoding="utf-8")
        report = nmcore.doctor({"install_path": str(root), "graph_id": "g-1", "aws_profile": "p"})
        assert {c["name"]: c["ok"] for c in report["checks"]}["aws_credentials"] is None
        assert "aws_credentials" not in nmcore.doctor_failures(report)
        failing = [c["name"] for c in report["checks"] if c["ok"] is False]
        assert report["ok"] is (not failing)

    def test_the_status_panel_shows_a_neutral_dot(self):
        page = (Path(__file__).resolve().parents[1] / "ui" / "dist" / "page.mjs").read_text(encoding="utf-8")
        assert "c.ok == null" in page and "text-muted text-[11px]" in page


class TestLauncherSetsAreDistinct:
    """A second module-level LAUNCHER_NAMES shadowed the first, so the
    doctor silently started requiring neptune-memory-bootstrap. The teardown
    set (4, everything install-launchers writes) and the runtime set (3, what
    the hooks and MCP wiring need) are different things with different names."""

    def test_one_definition_each(self):
        import inspect

        src = inspect.getsource(nmcore)
        assert src.count("\nLAUNCHER_NAMES = (") == 1
        assert src.count("\nRUNTIME_LAUNCHERS = (") == 1

    def test_runtime_is_the_teardown_set_minus_bootstrap(self):
        # Backfill v2: neptune-memory-project (only an interactive SOP runs it)
        # and neptune-memory-fetch (run from its own checkout) are launchers
        # but not runtime commands, so they are excluded as well.
        assert set(nmcore.RUNTIME_LAUNCHERS) == \
            set(nmcore.LAUNCHER_NAMES) - {"neptune-memory-bootstrap", "neptune-memory-project",
                                          "neptune-memory-fetch"}

    def test_doctor_and_install_gap_do_not_require_bootstrap(self, tmp_path, monkeypatch):
        root = tmp_path / "co"
        (root / "bin").mkdir(parents=True)
        (root / "bin" / "setup").write_text("", encoding="utf-8")
        (root / ".venv" / "bin").mkdir(parents=True)
        (root / ".venv" / "bin" / "python3").write_text("", encoding="utf-8")
        monkeypatch.setattr(nmcore, "which_cli", lambda n: "" if n == "neptune-memory-bootstrap" else f"/bin/{n}")
        assert nmcore.install_gap({"install_path": str(root)}) == ("", "")
        names = [c["name"] for c in nmcore.doctor({"install_path": str(root), "graph_id": "g-1"})["checks"]]
        assert "neptune-memory-bootstrap" not in names


#: The two backfill v2 launchers. Every v2 prompt and the step
#: directive call ``~/.local/bin/neptune-memory-backfill``.
BF2_LAUNCHERS = ("neptune-memory-backfill", "neptune-memory-fetch")
REPO_ROOT = APP_ROOT.parents[1]


def _install_launchers_tuple() -> tuple:
    """``LAUNCHERS`` as bin/install-launchers computes it (the required
    launchers, then every other ``neptune-memory-*`` file in bin/)."""
    import importlib.machinery
    import importlib.util

    loader = importlib.machinery.SourceFileLoader(
        "nm_install_launchers", str(REPO_ROOT / "bin" / "install-launchers"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return tuple(mod.launchers(str(REPO_ROOT / "bin")))


class TestBackfillV2Launchers:
    """Backfill v2: the v2 commands are on PATH the way the other launchers
    are, and torn down with them."""

    def test_new_launchers_installed_and_torn_down(self, tmp_path, monkeypatch):
        """bin/install-launchers --bin-dir links both; teardown removes both."""
        bindir = tmp_path / "bin"
        r = subprocess.run([sys.executable, str(REPO_ROOT / "bin" / "install-launchers"),
                            "--bin-dir", str(bindir)], capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stdout + r.stderr
        for name in BF2_LAUNCHERS:
            link = bindir / name
            assert link.is_symlink(), f"{name} not linked: {r.stdout}"
            assert os.path.realpath(link) == os.path.realpath(REPO_ROOT / "bin" / name)
            assert name in nmcore.LAUNCHER_NAMES
        monkeypatch.setattr(nmcore, "stop_supervisor", lambda gid: {"ok": True, "stopped": False, "detail": "x"})
        monkeypatch.setattr(nmcore, "stop_episode_index_daemon", lambda: {"ok": True, "stopped": False, "detail": "x"})

        class R:
            returncode = 1

        res = nmcore.teardown_host_sidecars({}, launchers_dir=str(bindir),
                                            systemd_user_dir=str(tmp_path / "units"), run=lambda argv: R())
        for name in BF2_LAUNCHERS:
            assert name in res["launchers_removed"]
            assert not os.path.lexists(bindir / name)

    def test_app_commands_subset_of_launchers(self):
        """Every declared command is a launcher bin/install-launchers writes and
        one the doctor requires, except the installed-but-not-runtime ones
        (project: only an interactive SOP uses it; fetch: the executor runs
        it from its own checkout, never through PATH)."""
        declared = _declared_commands()
        launchers = set(_install_launchers_tuple())
        not_runtime = {"neptune-memory-bootstrap", "neptune-memory-project", "neptune-memory-fetch"}
        assert set(BF2_LAUNCHERS) <= declared
        for name in declared:
            assert name in launchers, f"{name} is declared but bin/install-launchers does not link it"
            assert (REPO_ROOT / "bin" / name).is_file(), f"{name} has no bin/ script"
            if name not in not_runtime:
                assert name in nmcore.RUNTIME_LAUNCHERS, f"the doctor does not require {name}"
        # Teardown also removes neptune-memory-bootstrap, which this repository
        # does not ship.
        assert set(nmcore.LAUNCHER_NAMES) - {"neptune-memory-bootstrap"} <= launchers, \
            "teardown removes a link install never makes"

    def test_fetch_launcher_not_runtime(self, tmp_path, monkeypatch):
        """neptune-memory-fetch is a launcher (torn down) but never a missing
        runtime dependency: its absence is not an install gap or a doctor row."""
        assert "neptune-memory-fetch" in nmcore.LAUNCHER_NAMES
        assert "neptune-memory-fetch" not in nmcore.RUNTIME_LAUNCHERS
        assert "neptune-memory-backfill" in nmcore.RUNTIME_LAUNCHERS
        root = tmp_path / "co"
        (root / "bin").mkdir(parents=True)
        (root / "bin" / "setup").write_text("", encoding="utf-8")
        (root / ".venv" / "bin").mkdir(parents=True)
        (root / ".venv" / "bin" / "python3").write_text("", encoding="utf-8")
        monkeypatch.setattr(nmcore, "which_cli", lambda n: "" if n == "neptune-memory-fetch" else f"/bin/{n}")
        assert nmcore.install_gap({"install_path": str(root)}) == ("", "")
        names = [c["name"] for c in nmcore.doctor({"install_path": str(root), "graph_id": "g-1"})["checks"]]
        assert "neptune-memory-fetch" not in names

    def test_missing_backfill_launcher_is_an_update_gap(self, tmp_path, monkeypatch):
        """A host updated to this code but not yet relinked: Update code (which
        runs bin/install-launchers) is the remedy."""
        root = tmp_path / "co"
        (root / "bin").mkdir(parents=True)
        (root / "bin" / "setup").write_text("", encoding="utf-8")
        (root / ".venv" / "bin").mkdir(parents=True)
        (root / ".venv" / "bin" / "python3").write_text("", encoding="utf-8")
        monkeypatch.setattr(nmcore, "which_cli", lambda n: "" if n == "neptune-memory-backfill" else f"/bin/{n}")
        mode, reason = nmcore.install_gap({"install_path": str(root)})
        assert mode == "update" and "neptune-memory-backfill" in reason

    def test_app_json_dependencies_commands_no_agents(self):
        """The dependencies.commands half of the lint row:
        both launchers declared, the app ships no agent, one skill."""
        manifest = json.loads((APP_ROOT / "app.json").read_text(encoding="utf-8"))
        assert set(BF2_LAUNCHERS) <= set(manifest["dependencies"]["commands"])
        assert "agents" not in manifest
        assert manifest["skills"] == ["skills/neptune-memory-bootstrap"]


def _declared_commands() -> set:
    manifest = json.loads((APP_ROOT / "app.json").read_text(encoding="utf-8"))
    return set(manifest["dependencies"]["commands"])


# ============================================================================
# Fresh install on hosts without Python 3.12 or without a credential helper
# ============================================================================
#
# Most of these run REAL subprocesses: fake interpreters are shell scripts the
# real probe executes, and venvs are built by a real ``python -m venv``. Only
# the network step (``pip install .[web]``) is stubbed. That way each test
# measures the effect (which interpreter was chosen, whether the returned
# venv's python can install anything) and fails against the pre-fix code,
# rather than asserting that some argument was passed.


def _fake_python(path: Path, major: int, minor: int, ensurepip: bool = True, pip: bool = True) -> Path:
    """A shell script that answers the probes the way a real interpreter of
    that shape would: the current four-field probe, the old version-only one
    (so the same test runs against the pre-fix code), and the tests' own
    ``import pip`` check. Anything else (``-m pip``, ``-m ensurepip``) fails,
    as it would without those modules."""
    pip_answer = f'echo "PIPOK {major} {minor}"' if pip else "exit 1"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        f"  *PIPOK*) {pip_answer} ;;\n"
        f'  *ensurepip*) echo "{major} {minor} {int(ensurepip)} {int(pip)}" ;;\n'
        f'  *version_info*) echo "{major} {minor}" ;;\n'
        "  *) exit 1 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _installable(venv_py: str) -> tuple:
    """``(major, minor)`` when *venv_py* runs and can import pip, else ``()``.
    Independent of admin's own probe, so it also judges the pre-fix code."""
    r = subprocess.run(
        [venv_py, "-I", "-c", "import pip, sys; print('PIPOK', sys.version_info[0], sys.version_info[1])"],
        capture_output=True, text=True, check=False,
    )
    fields = r.stdout.split()
    if r.returncode != 0 or len(fields) != 3 or fields[0] != "PIPOK":
        return ()
    return (int(fields[1]), int(fields[2]))


def _only_these_on_path(monkeypatch, bindir: Path, gateway: str = "") -> None:
    """Resolve interpreters from *bindir* alone: no Homebrew/~/.local extras,
    and *gateway* (or nothing) as the gateway's own interpreter."""
    bindir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.setattr(admin, "_EXTRA_BIN_DIRS", ())
    monkeypatch.setattr(admin.sys, "executable", gateway)
    monkeypatch.setattr(admin, "_probe_python", REAL_PROBE, raising=False)


class TestPythonRangeMatchesPyproject:
    """The range the installer accepts is the package's ``requires-python``.
    If they drift, the installer picks an interpreter pip then refuses."""

    def test_both_ends_match_pyproject(self):
        import re

        text = (APP_ROOT.parent.parent / "pyproject.toml").read_text(encoding="utf-8")
        spec = re.search(r'^requires-python\s*=\s*"([^"]+)"', text, re.M).group(1)
        floor = re.search(r">=\s*(\d+)\.(\d+)", spec)
        ceiling = re.search(r"<\s*(\d+)\.(\d+)", spec)
        assert admin._MIN_PYTHON == (int(floor.group(1)), int(floor.group(2)))
        assert admin._MAX_PYTHON == (int(ceiling.group(1)), int(ceiling.group(2)))

    def test_every_supported_minor_has_a_candidate_name(self):
        for minor in range(admin._MIN_PYTHON[1], admin._MAX_PYTHON[1]):
            assert f"python3.{minor}" in admin._PYTHON_CANDIDATES
            assert f"python3.{minor}" in admin._ALLOWED


class TestFindPythonNeedsRangeAndEnsurepip:
    def test_a_python_above_the_ceiling_is_not_used(self, tmp_path, monkeypatch):
        """Homebrew's python3 is 3.15: a venv on it installs nothing
        ("requires a different Python ... not in '<3.14,>=3.10'")."""
        _only_these_on_path(monkeypatch, tmp_path / "bin")
        _fake_python(tmp_path / "bin" / "python3", 3, 15)
        assert admin._find_python() == ""

    def test_an_interpreter_without_ensurepip_is_not_used(self, tmp_path, monkeypatch):
        """Debian's python3.12 without python3.12-venv, or KiroCrew's bundled
        python on macOS: venv fails at the pip bootstrap and leaves a pip-less
        .venv. On PATH, so the ensurepip check is what decides (as the gateway it never reached that check)."""
        _only_these_on_path(monkeypatch, tmp_path / "bin")
        _fake_python(tmp_path / "bin" / "python3.12", 3, 12, ensurepip=False, pip=False)
        assert admin._find_python() == ""

    def test_a_supported_versioned_python_wins_over_a_newer_python3(self, tmp_path, monkeypatch):
        _only_these_on_path(monkeypatch, tmp_path / "bin")
        _fake_python(tmp_path / "bin" / "python3", 3, 15)
        good = _fake_python(tmp_path / "bin" / "python3.12", 3, 12)
        assert admin._find_python() == str(good)

    def test_the_gateway_interpreter_is_used_when_it_can_build_a_venv(self, tmp_path, monkeypatch):
        """A pip-installed KiroCrew runs on an ordinary interpreter."""
        gateway = _fake_python(tmp_path / "kirocrew" / "python3.12", 3, 12)
        _only_these_on_path(monkeypatch, tmp_path / "bin", gateway=str(gateway))
        assert admin._find_python() == str(gateway)
        assert admin._venv_base()[:2] == ("python", str(gateway))


class TestNoBaseThatAnUpdateDeletes:
    """A venv keeps pointing at its base interpreter. One built on a python
    that a KiroCrew or tool-installer update deletes dangles after that update."""

    @staticmethod
    def _bundle(tmp_path: Path) -> Path:
        # The macOS bundle shape (<name>.app/Contents/Resources/backend-dist);
        # the guard keys on the backend-dist component only, so the bundle
        # directory's own name does not matter here.
        return tmp_path / "KiroCrew-desktop" / "Contents" / "Resources" / "backend-dist" / "bin"

    def test_the_desktop_bundle_interpreter_is_never_a_base(self, tmp_path, monkeypatch):
        """Even one that could build a venv."""
        gateway = _fake_python(self._bundle(tmp_path) / "python3.12", 3, 12)
        _only_these_on_path(monkeypatch, tmp_path / "bin", gateway=str(gateway))
        monkeypatch.setattr(admin, "_uv", lambda: "")
        assert admin._find_python() == ""
        assert admin._venv_base()[0] == ""

    def test_the_bundle_python_reached_through_path_is_never_a_base(self, tmp_path, monkeypatch):
        """The bundle's bin is on PATH in agent shells (measured), so its
        python3.12 is also a PATH candidate. A by-name gateway check missed
        it."""
        gateway = _fake_python(self._bundle(tmp_path) / "python3.12", 3, 12)
        _only_these_on_path(monkeypatch, tmp_path / "bin", gateway=str(gateway))
        os.symlink(gateway, tmp_path / "bin" / "python3.12")
        assert admin._find_python() == ""


class TestVenvBaseWithoutAPythonOnPath:
    """With no Python that can carry the venv, it is built on KiroCrew's own
    uv: a uv-managed CPython 3.12, how KiroCrew provisions its own runtimes."""

    def test_kirocrews_own_uv_is_used_when_nothing_else_can(self, tmp_path, monkeypatch):
        bundle = tmp_path / "KiroCrew-desktop" / "Contents" / "Resources" / "backend-dist" / "bin"
        gateway = _fake_python(bundle / "python3.12", 3, 12, ensurepip=False)
        uv = bundle / "uv"
        uv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        uv.chmod(0o755)
        _only_these_on_path(monkeypatch, tmp_path / "bin", gateway=str(gateway))
        assert admin._venv_base()[:2] == ("uv", str(uv))

    def test_a_python_on_path_wins_over_uv(self, tmp_path, monkeypatch):
        _only_these_on_path(monkeypatch, tmp_path / "bin")
        good = _fake_python(tmp_path / "bin" / "python3.12", 3, 12)
        monkeypatch.setattr(admin, "_uv", lambda: "/x/uv")
        assert admin._venv_base()[:2] == ("python", str(good))

    def test_nothing_usable_is_reported_as_no_base(self, tmp_path, monkeypatch):
        _only_these_on_path(monkeypatch, tmp_path / "bin")
        monkeypatch.setattr(admin, "_uv", lambda: "")
        assert admin._venv_base()[0] == ""

    def test_the_uv_build_requires_a_managed_python_and_seeds_pip(self, monkeypatch):
        """--managed-python keeps uv off the bundle's python3.12 on PATH;
        --seed gives the venv the pip that pip install and Update code use."""
        calls = []
        monkeypatch.setattr(admin, "_run", lambda argv, **kw: calls.append(list(argv)) or (0, ""))
        admin._build_venv(("uv", "/x/uv", {}), "/co/.venv", True, "/co")
        assert calls == [["/x/uv", "venv", "--quiet", "--managed-python", "--python", "3.12",
                          "--seed", "--clear", "/co/.venv"]]


class TestEnsureVenvRepairsWhatAFailedRunLeftBehind:
    """Before the fix, any ``.venv/bin/python3`` that existed was reused, so
    one failed attempt failed every later Update code the same way, even after
    the right python was installed. Real ``python -m venv`` runs here."""

    @pytest.fixture
    def pip_installs(self, monkeypatch):
        """Real _run for venv/ensurepip, a stub for the networked pip install."""
        real_run = admin._run
        calls = []

        def run(argv, cwd="", env_extra=None, quiet=False):
            if list(argv[1:4]) == ["-m", "pip", "install"]:
                calls.append(list(argv))
                return 0, ""
            return real_run(argv, cwd=cwd, env_extra=env_extra, quiet=quiet)

        monkeypatch.setattr(admin, "_run", run)
        monkeypatch.setattr(admin, "_probe_python", REAL_PROBE, raising=False)
        monkeypatch.setattr(admin, "_find_python", lambda: REAL_BASE)
        return calls

    @staticmethod
    def _assert_installable(venv_py: str) -> None:
        version = _installable(venv_py)
        assert version, f"{venv_py} cannot import pip, so pip install would fail"
        assert admin._MIN_PYTHON <= version < (3, 14), f"{venv_py} is {version}"

    def test_a_venv_whose_interpreter_dangles_is_rebuilt(self, tmp_path, pip_installs):
        """The shape a deleted or upgraded base interpreter leaves behind.
        Re-running venv over it without --clear fails with [Errno 2]."""
        venv = tmp_path / "co" / ".venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text("home = /nonexistent/bin\n", encoding="utf-8")
        os.symlink("/nonexistent/bin/python3.12", venv / "bin" / "python3.12")
        os.symlink("python3.12", venv / "bin" / "python3")
        os.symlink("python3.12", venv / "bin" / "python")
        venv_py = admin._ensure_venv(str(tmp_path / "co"))
        assert venv_py == str(venv / "bin" / "python3")
        self._assert_installable(venv_py)
        assert pip_installs, "pip install never ran"

    def test_a_venv_on_an_unsupported_python_is_rebuilt(self, tmp_path, pip_installs):
        venv = tmp_path / "co" / ".venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text("version = 3.15.0\n", encoding="utf-8")
        _fake_python(venv / "bin" / "python3", 3, 15)
        venv_py = admin._ensure_venv(str(tmp_path / "co"))
        assert venv_py
        self._assert_installable(venv_py)

    def test_a_venv_left_without_pip_is_rebuilt_on_a_base_that_has_it(self, tmp_path, pip_installs):
        """What a venv on KiroCrew's bundled python leaves: no pip, and no
        ensurepip to add it with."""
        venv = tmp_path / "co" / ".venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text("version = 3.12.13\n", encoding="utf-8")
        _fake_python(venv / "bin" / "python3", 3, 12, ensurepip=False, pip=False)
        venv_py = admin._ensure_venv(str(tmp_path / "co"))
        assert venv_py
        self._assert_installable(venv_py)

    def test_pip_is_added_in_place_when_the_venv_carries_ensurepip(self, tmp_path, pip_installs):
        """A uv-made venv has no pip but its python has ensurepip: repair it
        in place rather than wiping a developer's environment."""
        root = tmp_path / "co"
        root.mkdir()
        subprocess.run([REAL_BASE, "-m", "venv", "--without-pip", str(root / ".venv")], check=True)
        marker = root / ".venv" / "kept-by-in-place-repair"
        marker.write_text("", encoding="utf-8")
        venv_py = admin._ensure_venv(str(root))
        assert venv_py
        self._assert_installable(venv_py)
        assert marker.exists(), "the venv was rebuilt instead of repaired in place"

    def test_a_failed_in_place_repair_never_wipes_the_venv(self, tmp_path, pip_installs):
        """Its python is valid and carries ensurepip, so a rebuild would not fix
        what failed, and --clear would wipe a working (uv) environment.
        The fake's ``-m ensurepip`` really exits 1:
        the shared fake's probe branch matched it and exited 0, so the test
        only covered a repair that left no pip."""
        venv = tmp_path / "co" / ".venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text("uv = 0.12.23\n", encoding="utf-8")
        py = venv / "bin" / "python3"
        py.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "-m" ] && [ "$2" = "ensurepip" ]; then exit 1; fi\n'   # the repair fails
            'case "$*" in *find_spec*) echo "3 12 1 0" ;; *) exit 1 ;; esac\n',  # the probe: ensurepip, no pip
            encoding="utf-8")
        py.chmod(0o755)
        marker = venv / "kept"
        marker.write_text("", encoding="utf-8")
        assert admin._ensure_venv(str(tmp_path / "co")) == ""
        assert marker.exists(), "a failed in-place repair fell through to venv --clear"
        assert not pip_installs

    def test_a_repair_whose_exit_code_fails_is_not_trusted(self, tmp_path, monkeypatch, pip_installs):
        """Even when the re-probe happens to report pip, a failed ensurepip is
        a failed repair: the code != 0 half of the guard."""
        venv = tmp_path / "co" / ".venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text("uv = 0.12.23\n", encoding="utf-8")
        (venv / "bin" / "python3").write_text("", encoding="utf-8")
        probes = iter([{**HEALTHY, "pip": False}, dict(HEALTHY)])
        monkeypatch.setattr(admin, "_probe_python", lambda py: next(probes))
        monkeypatch.setattr(admin, "_run", lambda argv, **kw: (1, "") if "ensurepip" in argv else (0, ""))
        assert admin._ensure_venv(str(tmp_path / "co")) == ""

    def test_a_symlinked_venv_is_never_wiped(self, tmp_path, pip_installs):
        """venv --clear through a symlink would empty somebody else's dir."""
        elsewhere = tmp_path / "shared-venv"
        (elsewhere / "bin").mkdir(parents=True)
        (elsewhere / "pyvenv.cfg").write_text("home = /nonexistent/bin\n", encoding="utf-8")
        (elsewhere / "keep.txt").write_text("mine", encoding="utf-8")
        os.symlink("/nonexistent/bin/python3", elsewhere / "bin" / "python3")
        before = sorted(p.name for p in elsewhere.iterdir())
        root = tmp_path / "co"
        root.mkdir()
        os.symlink(elsewhere, root / ".venv")
        assert admin._ensure_venv(str(root)) == ""
        assert sorted(p.name for p in elsewhere.iterdir()) == before
        assert not pip_installs

    def test_a_symlinked_venv_is_never_repaired_in_place(self, tmp_path, pip_installs):
        """its python has ensurepip but no pip, so the
        in-place repair used to run ensurepip into somebody else's venv."""
        elsewhere = tmp_path / "shared-venv"
        (elsewhere / "bin").mkdir(parents=True)
        (elsewhere / "pyvenv.cfg").write_text("uv = 0.12.23\n", encoding="utf-8")
        calls = elsewhere / "calls.log"
        py = elsewhere / "bin" / "python3"
        py.write_text(
            "#!/bin/sh\n"
            'case "$*" in\n'
            '  *find_spec*) echo "3 12 1 0" ;;\n'           # the probe: ensurepip, no pip
            f'  *) echo "$*" >> "{calls}"; exit 1 ;;\n'      # anything else is a write attempt
            "esac\n", encoding="utf-8")
        py.chmod(0o755)
        root = tmp_path / "co"
        root.mkdir()
        os.symlink(elsewhere, root / ".venv")
        assert admin._ensure_venv(str(root)) == ""
        assert not calls.exists(), f"ran inside the symlinked venv: {calls.read_text(encoding='utf-8')}"
        assert not pip_installs

    def test_a_dir_that_is_not_a_venv_is_never_repaired_in_place(self, tmp_path, pip_installs):
        """No pyvenv.cfg, so its python is
        some other interpreter, and ensurepip would install pip into that
        interpreter's own environment."""
        venv = tmp_path / "co" / ".venv"
        (venv / "bin").mkdir(parents=True)
        calls = tmp_path / "calls.log"
        py = venv / "bin" / "python3"
        py.write_text(
            "#!/bin/sh\n"
            'case "$*" in\n'
            '  *find_spec*) echo "3 12 1 0" ;;\n'
            f'  *) echo "$*" >> "{calls}"; exit 1 ;;\n'
            "esac\n", encoding="utf-8")
        py.chmod(0o755)
        assert admin._ensure_venv(str(tmp_path / "co")) == ""
        assert not calls.exists(), f"ran inside a non-venv .venv: {calls.read_text(encoding='utf-8')}"

    def test_a_dir_that_is_not_a_venv_is_never_wiped(self, tmp_path, pip_installs):
        root = tmp_path / "co"
        (root / ".venv").mkdir(parents=True)
        (root / ".venv" / "notes.txt").write_text("mine", encoding="utf-8")
        assert admin._ensure_venv(str(root)) == ""
        assert (root / ".venv" / "notes.txt").read_text(encoding="utf-8") == "mine"




class TestHostOs:
    @pytest.mark.parametrize("release,expected", [
        ('NAME="Amazon Linux"\nID="amzn"\nVERSION_ID="2"\n', "amzn2"),
        ('ID="amzn"\nVERSION_ID="2023"\n', "amzn2023"),
        ('ID="amzn"\nVERSION_ID="2027"\n', "linux"),
        ("ID=ubuntu\nVERSION_ID=\"24.04\"\n", "debian"),
        ('ID=linuxmint\nID_LIKE="ubuntu debian"\n', "debian"),
        ("ID=fedora\n", "linux"),
    ])
    def test_os_release(self, tmp_path, monkeypatch, release, expected):
        monkeypatch.setattr(admin.sys, "platform", "linux")
        (tmp_path / "os-release").write_text(release, encoding="utf-8")
        assert admin._host_os(str(tmp_path / "os-release")) == expected

    def test_macos(self, monkeypatch):
        monkeypatch.setattr(admin.sys, "platform", "darwin")
        assert admin._host_os("/nonexistent") == "macos"


def _checkout_cfg(tmp_path):
    """An Installation path holding a NeptuneMemory checkout (the marker
    files checkout_root looks for), for jobs that run on an existing one."""
    root = tmp_path / "co"
    (root / "bin").mkdir(parents=True, exist_ok=True)
    (root / "bin" / "setup").write_text("", encoding="utf-8")
    (root / ".git").mkdir(exist_ok=True)
    return {"install_path": str(root)}


class TestPreflight:
    """Every prerequisite a mode needs, all reported before anything runs."""

    @pytest.fixture
    def host(self, tmp_path, monkeypatch):
        """A host with nothing on it; each test adds what it needs."""
        monkeypatch.setattr(admin, "preflight", REAL_PREFLIGHT, raising=False)
        monkeypatch.setattr(admin, "_host_os", lambda *a: "macos")
        state = {"bins": {}, "pythons": []}
        monkeypatch.setattr(admin, "_which", lambda n: state["bins"].get(n, ""))
        monkeypatch.setattr(admin, "_resolve_bin", lambda n: state["bins"].get(n, ""))
        monkeypatch.setattr(admin, "_scan_pythons", lambda: list(state["pythons"]))
        monkeypatch.setattr(admin, "_uv", lambda: state["bins"].get("uv", ""), raising=False)
        monkeypatch.setattr(nmcore, "store_source_clone", lambda: "")
        monkeypatch.setattr(admin, "store_source_clone", lambda: "", raising=False)
        monkeypatch.setattr(nmcore, "DEFAULT_WORKSPACE", str(tmp_path / "no-checkout"))
        return state

    @staticmethod
    def _rows(report):
        return {c["name"]: c for c in report["checks"]}

    def test_a_store_clone_needs_only_git(self, host, monkeypatch):
        monkeypatch.setattr(admin, "store_source_clone", lambda: "/store/clone")
        host["pythons"] = [("/p/python3.12", dict(HEALTHY))]
        rows = self._rows(admin.preflight("checkout", {}))
        assert rows["git"]["blocking"]
        assert rows["git"]["fix"] == "xcode-select --install"

    def test_a_ready_venv_needs_no_base_interpreter(self, host, tmp_path, monkeypatch):
        root = tmp_path / "co"
        (root / "bin").mkdir(parents=True)
        (root / "bin" / "setup").write_text("", encoding="utf-8")
        (root / ".git").mkdir()
        (root / ".venv" / "bin").mkdir(parents=True)
        (root / ".venv" / "bin" / "python3").write_text("", encoding="utf-8")
        host["bins"] = {"git": "/usr/bin/git"}
        rows = self._rows(admin.preflight("update", {"install_path": str(root)}))
        assert rows["python"]["ok"] is True and rows["checkout"]["ok"] is True

    def test_update_without_a_checkout_says_fresh_install(self, host):
        rows = self._rows(admin.preflight("update", {}))
        assert rows["checkout"]["blocking"] and "Fresh install" in rows["checkout"]["fix"]

    def test_a_non_empty_foreign_install_path_blocks_the_preflight(self, host, tmp_path):
        """_ensure_checkout refuses this target, so the
        preflight must too, or the job passes it and then fails."""
        target = tmp_path / "mine"
        target.mkdir()
        (target / "notes.txt").write_text("x", encoding="utf-8")
        host["pythons"] = [("/p/python3.12", dict(HEALTHY))]
        rows = self._rows(admin.preflight("checkout", {"install_path": str(target)}))
        assert rows["install_path"]["blocking"]
        assert "not empty" in rows["install_path"]["detail"]

    def test_an_empty_or_new_install_path_passes(self, host, tmp_path):
        (tmp_path / "empty").mkdir()
        host["pythons"] = [("/p/python3.12", dict(HEALTHY))]
        for target in (tmp_path / "empty", tmp_path / "new"):
            assert "install_path" not in self._rows(admin.preflight("checkout", {"install_path": str(target)}))

    def _checkout(self, tmp_path) -> Path:
        root = tmp_path / "co"
        (root / "bin").mkdir(parents=True)
        (root / "bin" / "setup").write_text("", encoding="utf-8")
        (root / ".git").mkdir()
        return root

    def test_a_venv_the_job_will_refuse_to_wipe_blocks_the_preflight(self, host, tmp_path, monkeypatch):
        """a broken .venv the job will not wipe (no
        pyvenv.cfg here) passed the preflight on a usable base interpreter,
        then the job refused it."""
        root = self._checkout(tmp_path)
        (root / ".venv" / "bin").mkdir(parents=True)
        os.symlink("/nonexistent/python3.12", root / ".venv" / "bin" / "python3")
        host["bins"] = {"git": "/usr/bin/git"}
        host["pythons"] = [("/opt/homebrew/bin/python3.12", dict(HEALTHY))]
        rows = self._rows(admin.preflight("update", {"install_path": str(root)}))
        assert rows["python"]["blocking"], rows["python"]
        assert f"remove {root / '.venv'}" in rows["python"]["fix"]

    def test_a_symlinked_venv_is_never_repaired_in_place(self, host, tmp_path, monkeypatch):
        """ensurepip into a symlinked .venv writes to
        somebody else's environment. Plan it as refused, not repaired."""
        root = self._checkout(tmp_path)
        elsewhere = tmp_path / "shared-venv"
        (elsewhere / "bin").mkdir(parents=True)
        (elsewhere / "pyvenv.cfg").write_text("uv = 0.12\n", encoding="utf-8")
        (elsewhere / "bin" / "python3").write_text("", encoding="utf-8")
        os.symlink(elsewhere, root / ".venv")
        monkeypatch.setattr(admin, "_probe_python", lambda py: {**HEALTHY, "pip": False})
        assert admin._venv_plan(str(root))[0] == "refuse"
        assert self._rows(admin.preflight("update", {"install_path": str(root)}))["python"]["blocking"]

    def test_no_python_on_path_but_uv_passes_and_says_it_downloads(self, host):
        host["bins"] = {"uv": "/x/uv"}
        rows = self._rows(admin.preflight("checkout", {}))
        assert rows["python"]["ok"] is True
        assert "uv-managed CPython 3.12" in rows["python"]["detail"]
        assert "70 MB" in rows["python"]["detail"]

    @pytest.mark.parametrize("os_id,pythons,fix", [
        ("macos", [], "brew install python@3.12"),
        ("amzn2023", [], "sudo dnf install python3.12"),
        ("debian", [], "sudo apt install python3.12 python3.12-venv"),
        ("debian", [("/usr/bin/python3.11", {**HEALTHY, "version": (3, 11), "ensurepip": False})],
         "sudo apt install python3.11-venv"),
    ])
    def test_python_fix_names_the_command_for_this_os(self, host, monkeypatch, os_id, pythons, fix):
        monkeypatch.setattr(admin, "_host_os", lambda *a: os_id)
        host["pythons"] = pythons
        assert self._rows(admin.preflight("checkout", {}))["python"]["fix"] == fix


class TestJobsStartWithThePreflight:
    """A Fresh install on a bare host used to stop at the first missing tool
    (the credential helper), so the next one turned
    up only after that was fixed and the job retried."""

    def _wait(self):
        for _ in range(250):
            job = admin.current()
            if job and job["status"] != "running":
                return job
            time.sleep(0.02)
        raise AssertionError("job did not finish")

    def test_a_passing_preflight_hands_over_to_the_pipeline(self, monkeypatch):
        seen = []
        monkeypatch.setattr(admin, "preflight",
                            lambda mode, cfg, tooling=None: seen.append(f"preflight:{mode}") or {"ok": True, "checks": []})
        monkeypatch.setattr(admin, "_update_code", lambda cfg, *a, **k: seen.append("pipeline") or True)
        admin._reset_for_test()
        assert admin.start("update", {"install_path": "/tmp/x"})["ok"] is True
        assert self._wait()["status"] == "done"
        assert seen == ["preflight:update", "pipeline"]


class TestSetupGetsTheConfiguredRegion:
    """bin/setup only learns the graph's region from ``--region`` (or
    NEPTUNE_GRAPH_REGION / AWS_DEFAULT_REGION). ``_run`` strips
    AWS_DEFAULT_REGION, so without the flag setup checked the graph in
    us-east-1 and failed for a graph anywhere else."""

    def _setup_argvs(self, tmp_path, monkeypatch, cfg_extra, fail_first=False):
        root = tmp_path / "ws" / "src" / "NeptuneMemory"
        (root / "bin").mkdir(parents=True)
        (root / "bin" / "setup").write_text("x", encoding="utf-8")
        venv_py = root / ".venv" / "bin" / "python3"
        venv_py.parent.mkdir(parents=True)
        venv_py.write_text("", encoding="utf-8")
        setups = []

        def fake_run(argv, cwd=None, env_extra=None, **kw):
            if len(argv) > 1 and str(argv[1]).endswith("bin/setup"):
                setups.append((list(argv[2:]), dict(env_extra or {})))
                if fail_first and len(setups) == 1:
                    return 1, ""
            return 0, ""

        monkeypatch.setattr(admin, "_run", fake_run)
        monkeypatch.setattr(admin, "_which", lambda n: f"/usr/bin/{n}")
        monkeypatch.setattr(admin, "_step", lambda label: True)
        monkeypatch.setattr(admin, "_say", lambda *a, **k: None)
        cfg = {"install_path": str(root), "graph_id": "g-1", **cfg_extra}
        assert admin._update_code(cfg) is True
        return setups

    def test_a_configured_region_is_passed_to_both_setup_attempts(self, tmp_path, monkeypatch):
        setups = self._setup_argvs(tmp_path, monkeypatch, {"aws_region": "eu-west-1"}, fail_first=True)
        assert [a for a, _ in setups] == [
            ["--global-agents", "--region", "eu-west-1"],
            ["--region", "eu-west-1"],
        ]
        assert all(env.get("NEPTUNE_GRAPH_REGION") == "eu-west-1" for _, env in setups)

    def test_an_unset_region_is_not_passed(self, tmp_path, monkeypatch):
        """ "" is no choice (a fresh install, an empty Settings field),
        so bin/setup keeps the region the checkout was set up with, as
        `bin/setup --region eu-west-1` left it."""
        assert nmcore.DEFAULT_CONFIG["aws_region"] == ""
        setups = self._setup_argvs(tmp_path, monkeypatch, {"aws_region": "", "config_schema": 2})
        assert setups[0][0] == ["--global-agents"]
        assert "NEPTUNE_GRAPH_REGION" not in setups[0][1]

    def test_a_chosen_us_east_1_is_passed(self, tmp_path, monkeypatch):
        """ a move back to us-east-1 is a choice, stored as written, and
        reaches the agent configs."""
        setups = self._setup_argvs(tmp_path, monkeypatch,
                                   {"aws_region": "us-east-1", "config_schema": 2})
        assert setups[0][0] == ["--global-agents", "--region", "us-east-1"]
        assert setups[0][1]["NEPTUNE_GRAPH_REGION"] == "us-east-1"

    def test_an_undecided_legacy_region_is_not_passed(self, tmp_path, monkeypatch):
        """A schema-1 region is not confirmed yet: setup keeps what the agent
        configs hold until migrate_legacy_region() decides."""
        setups = self._setup_argvs(tmp_path, monkeypatch,
                                   {"aws_region": "us-west-2", "config_schema": 1})
        assert setups[0][0] == ["--global-agents"]
        assert "NEPTUNE_GRAPH_REGION" not in setups[0][1]

    def test_us_west_2_is_a_region_like_any_other(self, tmp_path, monkeypatch):
        """It used to be the shipped default and was silently dropped, so a
        graph really in us-west-2 was looked up in us-east-1."""
        setups = self._setup_argvs(tmp_path, monkeypatch, {"aws_region": "us-west-2"})
        assert setups[0][0] == ["--global-agents", "--region", "us-west-2"]
        assert setups[0][1]["NEPTUNE_GRAPH_REGION"] == "us-west-2"

    @pytest.mark.parametrize("bad", ["--help", "x.example.com/#", "eu west 1"])
    def test_a_malformed_region_never_reaches_argv(self, tmp_path, monkeypatch, bad):
        """config.json is hand-editable; argv values are validated here too.
        A malformed region is no region."""
        setups = self._setup_argvs(tmp_path, monkeypatch, {"aws_region": bad})
        assert setups[0][0] == ["--global-agents"]
        assert "NEPTUNE_GRAPH_REGION" not in setups[0][1]
        assert "AWS_REGION" not in setups[0][1]


class TestGraphEnvRegion:
    def test_configured_region_emits_both_region_variables(self):
        env = nmcore.graph_env({"graph_id": "g-1", "aws_region": "eu-west-1"})
        assert env["AWS_REGION"] == "eu-west-1"
        assert env["NEPTUNE_GRAPH_REGION"] == "eu-west-1"
        assert "AWS_DEFAULT_REGION" not in env

    @pytest.mark.parametrize("region", ["", " ", "not-a-region", "us-east-1.example.com"])
    def test_both_region_variables_or_neither(self, region):
        env = nmcore.graph_env({"graph_id": "g-1", "aws_region": region})
        assert "NEPTUNE_GRAPH_REGION" not in env
        assert "AWS_REGION" not in env

    def test_surrounding_whitespace_is_stripped_for_both(self):
        env = nmcore.graph_env({"graph_id": "g-1", "aws_region": " eu-west-1 "})
        assert env["AWS_REGION"] == env["NEPTUNE_GRAPH_REGION"] == "eu-west-1"

    def test_one_region_pattern_for_app_and_package(self):
        from neptune_memory import graph
        assert nmcore.REGION_RE.pattern == graph.AWS_REGION_RE.pattern

class TestRegionConfigMigration:
    """Schema 1 stored the shipped us-west-2 default as if it were a choice.
    Existing users must not have to do anything: migrate_legacy_region()
    works out the real region, and until it does the old value behaves as
    it always did (unset, us-east-1)."""

    LEGACY = {"graph_id": "g-abcd1234", "aws_region": "us-west-2"}

    @pytest.fixture
    def data(self, tmp_path, monkeypatch):
        d = tmp_path / "region-data"
        d.mkdir()
        monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(d))
        # No real checkout or agent configs unless a test makes them.
        monkeypatch.setattr(nmcore, "checkout_candidates", lambda cfg: ())
        return d

    def _probe(self, monkeypatch, answers):
        """Stub the AWS check; answers maps region -> True/False/None."""
        asked = []

        def probe(cfg, region, timeout_s=None):
            asked.append(region)
            return answers.get(region)

        monkeypatch.setattr(nmcore, "_probe_graph_region", probe)
        return asked

    def test_all_probes_share_one_time_budget(self, data, tmp_path, monkeypatch):
        """ with many disagreeing agent configs and no
        AWS answer, startup pays the shared budget, not (N + 2) * 12 s.
        A probe left out counts as inconclusive, so a later startup retries."""
        roots = []
        for i, r in enumerate(["ap-south-1", "eu-west-1", "eu-west-2", "sa-east-1"]):
            root = tmp_path / f"c{i}"
            self._agent_config(root, {"NEPTUNE_GRAPH_REGION": r})
            roots.append(str(root))
        monkeypatch.setattr(nmcore, "checkout_candidates", lambda cfg: tuple(roots))
        clock = [0.0]
        monkeypatch.setattr(nmcore.time, "monotonic", lambda: clock[0])
        timeouts = []

        def slow(cfg, region, timeout_s=None):
            timeouts.append(timeout_s)
            clock[0] += timeout_s  # every probe runs into its timeout
            return None

        monkeypatch.setattr(nmcore, "_probe_graph_region", slow)
        nmcore.write_json(data / "config.json", dict(self.LEGACY))
        note = nmcore.migrate_legacy_region(now=1000.0)
        assert "undecided" in note
        assert sum(timeouts) <= nmcore._REGION_PROBE_BUDGET_S
        assert all(t <= nmcore._REGION_PROBE_TIMEOUT_S for t in timeouts)
        assert len(timeouts) < 6, "the budget must cut the probe list short"
        assert nmcore.legacy_region_pending(nmcore.load_config())

    def test_each_region_is_asked_once(self, data, tmp_path, monkeypatch):
        a, b = tmp_path / "a", tmp_path / "b"
        self._agent_config(a, {"NEPTUNE_GRAPH_REGION": "us-west-2"})
        self._agent_config(b, {"NEPTUNE_GRAPH_REGION": "us-east-1"})
        monkeypatch.setattr(nmcore, "checkout_candidates", lambda cfg: (str(a), str(b)))
        asked = self._probe(monkeypatch, {})
        nmcore.write_json(data / "config.json", dict(self.LEGACY))
        nmcore.migrate_legacy_region(now=1000.0)
        assert asked == ["us-east-1", "us-west-2"]

    # -- before the migration has decided --------------------------------

    def test_an_undecided_legacy_region_behaves_as_unset(self, data):
        nmcore.write_json(data / "config.json", dict(self.LEGACY))
        cfg = nmcore.load_config()
        assert nmcore.legacy_region_pending(cfg)
        assert nmcore.configured_region(cfg) == ""
        assert "NEPTUNE_GRAPH_REGION" not in nmcore.graph_env(cfg)
        assert nmcore.config_for_display(cfg)["aws_region"] == ""

    def test_saving_does_not_decide_it(self, data):
        nmcore.write_json(data / "config.json", dict(self.LEGACY))
        nmcore.save_config(nmcore.load_config())
        assert nmcore.legacy_region_pending(nmcore.load_config())

    def test_any_schema_1_region_is_pending(self, data):
        """ before schema 2 the graph client never read aws_region, so
        a schema-1 eu-west-1 had no effect either. Turned on unchecked it
        could move a working us-east-1 graph's client away."""
        nmcore.write_json(data / "config.json", {"graph_id": "g-1", "aws_region": "eu-west-1"})
        cfg = nmcore.load_config()
        assert nmcore.legacy_region_pending(cfg)
        assert nmcore.configured_region(cfg) == ""
        assert "NEPTUNE_GRAPH_REGION" not in nmcore.graph_env(cfg)

    def test_a_schema_2_choice_is_never_pending(self, data):
        nmcore.write_json(data / "config.json", {"graph_id": "g-1", "aws_region": "eu-west-1",
                                                 "config_schema": 2})
        cfg = nmcore.load_config()
        assert not nmcore.legacy_region_pending(cfg)
        assert nmcore.configured_region(cfg) == "eu-west-1"

    def test_an_empty_schema_1_region_is_not_pending(self, data):
        nmcore.write_json(data / "config.json", {"graph_id": "g-1", "aws_region": ""})
        assert not nmcore.legacy_region_pending(nmcore.load_config())

    def test_a_fresh_install_is_schema_2_and_us_west_2_sticks(self, data):
        cfg = nmcore.load_config()
        assert cfg["config_schema"] == nmcore.CONFIG_SCHEMA
        cfg["aws_region"] = "us-west-2"
        nmcore.save_config(cfg)
        assert nmcore.configured_region(nmcore.load_config()) == "us-west-2"

    # -- the migration -----------------------------------------------------

    def _agent_config(self, root, env, name="NeptuneMemory.json"):
        """An agent config bin/setup would write: its MCP env names the
        graph id (the app's own, unless the test says otherwise)."""
        agents = root / ".kiro" / "agents"
        agents.mkdir(parents=True, exist_ok=True)
        env = {"NEPTUNE_GRAPH_ID": self.LEGACY["graph_id"], **env}
        (agents / name).write_text(json.dumps(
            {"mcpServers": {"neptune-memory": {"env": env}}}))

    def test_a_region_in_the_agent_config_wins_without_asking_aws(self, data, tmp_path, monkeypatch):
        root = tmp_path / "checkout"
        self._agent_config(root, {"AWS_DEFAULT_REGION": "eu-west-1"})
        monkeypatch.setattr(nmcore, "checkout_candidates", lambda cfg: (str(root),))
        asked = self._probe(monkeypatch, {})
        nmcore.write_json(data / "config.json", dict(self.LEGACY))
        assert "eu-west-1" in nmcore.migrate_legacy_region()
        cfg = nmcore.load_config()
        assert cfg["aws_region"] == "eu-west-1" and not nmcore.legacy_region_pending(cfg)
        assert asked == []

    def test_aws_region_in_an_agent_config_is_not_evidence(self, data, tmp_path, monkeypatch):
        """Older app versions wrote AWS_REGION from the legacy default."""
        root = tmp_path / "checkout"
        self._agent_config(root, {"AWS_REGION": "us-west-2"})
        monkeypatch.setattr(nmcore, "checkout_candidates", lambda cfg: (str(root),))
        asked = self._probe(monkeypatch, {"us-west-2": False, "us-east-1": False})
        nmcore.write_json(data / "config.json", dict(self.LEGACY))
        nmcore.migrate_legacy_region()
        assert asked == ["us-west-2", "us-east-1"]
        assert nmcore.load_config()["aws_region"] == ""

    def test_graph_found_in_us_west_2_keeps_it(self, data, monkeypatch):
        self._probe(monkeypatch, {"us-west-2": True})
        nmcore.write_json(data / "config.json", dict(self.LEGACY))
        nmcore.migrate_legacy_region()
        cfg = nmcore.load_config()
        assert nmcore.configured_region(cfg) == "us-west-2"
        assert nmcore.graph_env(cfg)["NEPTUNE_GRAPH_REGION"] == "us-west-2"

    def test_graph_not_in_us_west_2_clears_it(self, data, monkeypatch):
        self._probe(monkeypatch, {"us-west-2": False, "us-east-1": False})
        nmcore.write_json(data / "config.json", dict(self.LEGACY))
        nmcore.migrate_legacy_region()
        cfg = nmcore.load_config()
        assert cfg["aws_region"] == "" and cfg["config_schema"] == nmcore.CONFIG_SCHEMA

    def test_graph_found_in_us_east_1_stores_it(self, data, monkeypatch):
        """Measured: GetGraph in a region the role is not scoped to answers
        AccessDenied (no answer), so the us-east-1 hit is what settles the
        common case. A confirmed us-east-1 is a choice and is stored as
        written: "" is reserved for no choice."""
        asked = self._probe(monkeypatch, {"us-west-2": None, "us-east-1": True})
        nmcore.write_json(data / "config.json", dict(self.LEGACY))
        nmcore.migrate_legacy_region()
        cfg = nmcore.load_config()
        assert asked == ["us-west-2", "us-east-1"]
        assert cfg["aws_region"] == "us-east-1" and not nmcore.legacy_region_pending(cfg)
        assert nmcore.graph_env(cfg)["NEPTUNE_GRAPH_REGION"] == "us-east-1"

    def test_no_graph_spends_no_attempt(self, data, monkeypatch):
        """ with no graph configured there is nothing to ask about, and
        the daily cap must still be whole once a graph is set."""
        asked = self._probe(monkeypatch, {})
        nmcore.write_json(data / "config.json", {"graph_id": "", "aws_region": "us-west-2"})
        day = 25 * 3600
        for i in range(nmcore._REGION_PROBE_MAX_ATTEMPTS + 2):
            note = nmcore.migrate_legacy_region(now=1000.0 + i * day)
            assert "no graph" in note
        assert asked == []
        assert not (data / nmcore._REGION_PROBE_STATE).exists()
        cfg = nmcore.load_config()
        cfg["graph_id"] = "g-abcd1234"
        nmcore.save_config(cfg)
        asked = self._probe(monkeypatch, {"us-west-2": True})
        nmcore.migrate_legacy_region(now=1000.0 + 20 * day)
        assert asked == ["us-west-2"]
        assert nmcore.configured_region(nmcore.load_config()) == "us-west-2"

    def test_conflicting_agent_configs_are_each_checked(self, data, tmp_path, monkeypatch):
        a, b = tmp_path / "a", tmp_path / "b"
        self._agent_config(a, {"NEPTUNE_GRAPH_REGION": "eu-west-1"})
        self._agent_config(b, {"NEPTUNE_GRAPH_REGION": "ap-south-1"})
        monkeypatch.setattr(nmcore, "checkout_candidates", lambda cfg: (str(a), str(b)))
        asked = self._probe(monkeypatch, {"ap-south-1": False, "eu-west-1": True})
        nmcore.write_json(data / "config.json", dict(self.LEGACY))
        nmcore.migrate_legacy_region()
        assert asked == ["ap-south-1", "eu-west-1"]
        assert nmcore.load_config()["aws_region"] == "eu-west-1"

    def test_no_answer_stays_pending_and_retries_daily(self, data, monkeypatch):
        asked = self._probe(monkeypatch, {})
        nmcore.write_json(data / "config.json", dict(self.LEGACY))
        assert "undecided" in nmcore.migrate_legacy_region(now=1000.0)
        assert nmcore.legacy_region_pending(nmcore.load_config())
        nmcore.migrate_legacy_region(now=1000.0 + 3600)
        assert asked == ["us-west-2", "us-east-1"], "must not re-probe within a day"
        asked_later = self._probe(monkeypatch, {"us-west-2": True})
        nmcore.migrate_legacy_region(now=1000.0 + 25 * 3600)
        assert asked_later == ["us-west-2"]
        assert nmcore.configured_region(nmcore.load_config()) == "us-west-2"

    def test_the_probe_gives_up_after_the_attempt_cap(self, data, monkeypatch):
        asked = self._probe(monkeypatch, {})
        nmcore.write_json(data / "config.json", dict(self.LEGACY))
        day = 25 * 3600
        for i in range(nmcore._REGION_PROBE_MAX_ATTEMPTS + 3):
            nmcore.migrate_legacy_region(now=1000.0 + i * day)
        assert len(asked) == 2 * nmcore._REGION_PROBE_MAX_ATTEMPTS
        cfg = nmcore.load_config()
        assert nmcore.legacy_region_pending(cfg) and nmcore.configured_region(cfg) == ""

    def test_nothing_to_do_once_decided(self, data, monkeypatch):
        asked = self._probe(monkeypatch, {})
        nmcore.write_json(data / "config.json", {"graph_id": "g-1", "aws_region": "eu-west-1",
                                                 "config_schema": 2})
        assert nmcore.migrate_legacy_region() == ""
        assert asked == []

    def test_a_stored_schema_1_region_is_asked_first(self, data, monkeypatch):
        """ a schema-1 region other than us-west-2 is probed too, ahead
        of the defaults, and kept when the graph is there."""
        asked = self._probe(monkeypatch, {"eu-west-1": True})
        nmcore.write_json(data / "config.json", {"graph_id": "g-abcd1234",
                                                 "aws_region": "eu-west-1"})
        nmcore.migrate_legacy_region()
        cfg = nmcore.load_config()
        assert asked == ["eu-west-1"]
        assert nmcore.configured_region(cfg) == "eu-west-1"
        assert not nmcore.legacy_region_pending(cfg)

    def test_a_stored_schema_1_region_without_the_graph_is_cleared(self, data, monkeypatch):
        """The case: AWS_REGION=eu-west-1 seeded into the file, graph in
        us-east-1. It settles as unset, where the graph is."""
        asked = self._probe(monkeypatch, {"eu-west-1": None, "us-west-2": None,
                                          "us-east-1": True})
        nmcore.write_json(data / "config.json", {"graph_id": "g-abcd1234",
                                                 "aws_region": "eu-west-1"})
        nmcore.migrate_legacy_region()
        cfg = nmcore.load_config()
        assert asked == ["eu-west-1", "us-west-2", "us-east-1"]
        assert cfg["aws_region"] == "us-east-1" and not nmcore.legacy_region_pending(cfg)

    def test_a_malformed_stored_region_is_not_probed(self, data, monkeypatch):
        asked = self._probe(monkeypatch, {"us-east-1": True})
        nmcore.write_json(data / "config.json", {"graph_id": "g-abcd1234",
                                                 "aws_region": "x.example.com"})
        nmcore.migrate_legacy_region()
        assert asked == ["us-west-2", "us-east-1"]

    # --: the backfill model keeps its region ------------------------

    CONSTRUER = {"construer_model_id": "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
                 "construer_account": "123456789012"}

    def test_the_construer_keeps_us_west_2_when_the_graph_is_in_us_east_1(self, data, monkeypatch):
        """construer_select falls back to a US aws_region: moving it under a
        set-up model with no region of its own would move the backfill to
        us-east-1, where the account's model access may differ."""
        self._probe(monkeypatch, {"us-west-2": False, "us-east-1": True})
        nmcore.write_json(data / "config.json", {**self.LEGACY, **self.CONSTRUER})
        nmcore.migrate_legacy_region()
        raw = json.loads((data / "config.json").read_text())
        assert raw["aws_region"] == "us-east-1" and raw["construer_region"] == "us-west-2"

    def test_the_construer_keeps_its_region_when_the_graph_moves(self, data, monkeypatch):
        self._probe(monkeypatch, {"eu-west-1": True})
        nmcore.write_json(data / "config.json", {"graph_id": "g-abcd1234",
                                                 "aws_region": "eu-west-1", **self.CONSTRUER})
        nmcore.migrate_legacy_region()
        raw = json.loads((data / "config.json").read_text())
        # eu-west-1 is kept as the graph region; the backfill model's region
        # did not change, so nothing is copied (and eu-* is no US region).
        assert raw["aws_region"] == "eu-west-1" and not raw.get("construer_region")

    @pytest.mark.parametrize("cfg", [
        {"construer_region": "us-east-2"},              # its own region wins
        {"construer_model_id": ""},                     # no model set up
        {"construer_account": ""},                      # no account set up
    ])
    def test_the_construer_region_is_left_alone(self, cfg):
        c = {**self.LEGACY, **self.CONSTRUER, **cfg}
        before = c.get("construer_region")
        nmcore._keep_construer_region(c, "")
        assert c.get("construer_region") == before

    def test_a_non_us_region_is_not_copied(self):
        c = {"aws_region": "eu-west-1", **self.CONSTRUER}
        nmcore._keep_construer_region(c, "")
        assert "construer_region" not in c

    def test_a_failure_never_raises(self, data, monkeypatch):
        def boom(cfg, region):
            raise RuntimeError("x")

        monkeypatch.setattr(nmcore, "_probe_graph_region", boom)
        nmcore.write_json(data / "config.json", dict(self.LEGACY))
        assert "failed" in nmcore.migrate_legacy_region()

    def test_the_probe_does_not_run_without_a_checkout(self, data):
        assert nmcore._probe_graph_region({"graph_id": "g-abcd1234"}, "us-west-2") is None

    def test_the_probe_refuses_a_malformed_region(self, data):
        assert nmcore._probe_graph_region({"graph_id": "g-abcd1234"}, "x.example.com") is None

    # -- review findings on -----------------------------------

    def test_an_agent_config_for_another_graph_is_not_evidence(self, data, tmp_path, monkeypatch):
        """ a config for a different graph on the same host names
        a region that says nothing about this one, so AWS is asked instead."""
        root = tmp_path / "checkout"
        self._agent_config(root, {"NEPTUNE_GRAPH_ID": "g-other999", "NEPTUNE_GRAPH_REGION": "eu-west-1"})
        monkeypatch.setattr(nmcore, "checkout_candidates", lambda cfg: (str(root),))
        asked = self._probe(monkeypatch, {"us-east-1": True})
        nmcore.write_json(data / "config.json", dict(self.LEGACY))
        nmcore.migrate_legacy_region(now=1000.0)
        assert asked == ["us-west-2", "us-east-1"]
        cfg = nmcore.load_config()
        assert cfg["aws_region"] == "us-east-1" and not nmcore.legacy_region_pending(cfg)

    def test_a_config_without_a_graph_id_is_not_evidence(self, data, tmp_path, monkeypatch):
        root = tmp_path / "checkout"
        self._agent_config(root, {"NEPTUNE_GRAPH_ID": "", "NEPTUNE_GRAPH_REGION": "eu-west-1"})
        monkeypatch.setattr(nmcore, "checkout_candidates", lambda cfg: (str(root),))
        assert nmcore._agent_config_regions(dict(self.LEGACY)) == set()
        assert nmcore._agent_config_regions({"graph_id": ""}) == set()

    def test_a_lone_us_east_1_agent_config_is_stored_as_written(self, data, tmp_path, monkeypatch):
        """ a confirmed us-east-1 is stored one way, as
        written, whichever branch decided it; "" is only ever "no choice"."""
        root = tmp_path / "checkout"
        self._agent_config(root, {"NEPTUNE_GRAPH_REGION": "us-east-1"})
        monkeypatch.setattr(nmcore, "checkout_candidates", lambda cfg: (str(root),))
        asked = self._probe(monkeypatch, {})
        nmcore.write_json(data / "config.json", dict(self.LEGACY))
        nmcore.migrate_legacy_region()
        cfg = nmcore.load_config()
        assert asked == []
        assert cfg["aws_region"] == "us-east-1" and cfg["config_schema"] == nmcore.CONFIG_SCHEMA

    def test_a_settings_save_during_the_probe_is_kept(self, data, monkeypatch):
        """ the migration re-reads the config after probing and
        writes only the region and the schema."""
        def probe(cfg, region, timeout_s=None):
            if region == "us-west-2":
                saved = nmcore.load_config()
                saved["aws_profile"] = "chosen-while-probing"
                saved["account_id"] = "123456789012"
                nmcore.save_config(saved)  # a Settings save lands mid-probe
                return True
            return None

        monkeypatch.setattr(nmcore, "_probe_graph_region", probe)
        nmcore.write_json(data / "config.json", dict(self.LEGACY))
        assert "us-west-2" in nmcore.migrate_legacy_region()
        cfg = nmcore.load_config()
        assert cfg["graph_id"] == self.LEGACY["graph_id"]
        assert cfg["aws_profile"] == "chosen-while-probing"
        assert cfg["account_id"] == "123456789012"
        assert cfg["aws_region"] == "us-west-2" and not nmcore.legacy_region_pending(cfg)

    def test_a_graph_switched_during_the_probe_stays_undecided(self, data, monkeypatch):
        """ the region was found for the probed graph, so
        it must not be stamped onto a graph a Settings save switched to."""
        def probe(cfg, region, timeout_s=None):
            saved = nmcore.load_config()
            saved["graph_id"] = "g-newgraph1"  # aws_region left at us-west-2
            nmcore.save_config(saved)
            return True

        monkeypatch.setattr(nmcore, "_probe_graph_region", probe)
        nmcore.write_json(data / "config.json", dict(self.LEGACY))
        assert "graph changed" in nmcore.migrate_legacy_region()
        cfg = nmcore.load_config()
        assert cfg["graph_id"] == "g-newgraph1"
        assert nmcore.legacy_region_pending(cfg), "the new graph's region is still to be found"

    def test_a_region_typed_during_the_probe_wins(self, data, monkeypatch):
        def probe(cfg, region, timeout_s=None):
            saved = nmcore.load_config()
            saved["aws_region"] = "ap-south-1"
            saved["config_schema"] = nmcore.CONFIG_SCHEMA
            nmcore.save_config(saved)
            return True

        monkeypatch.setattr(nmcore, "_probe_graph_region", probe)
        nmcore.write_json(data / "config.json", dict(self.LEGACY))
        assert "meanwhile" in nmcore.migrate_legacy_region()
        assert nmcore.load_config()["aws_region"] == "ap-south-1"

    # -- the real probe, with the subprocess stubbed ----------

    def _probe_env(self, tmp_path, monkeypatch, stdout=None, exc=None):
        """A checkout with a venv python, and subprocess.run answering
        ``stdout`` (or raising ``exc``). Returns the recorded calls."""
        root = tmp_path / "co"
        (root / ".venv" / "bin").mkdir(parents=True)
        (root / ".venv" / "bin" / "python3").write_text("", encoding="utf-8")
        monkeypatch.setattr(nmcore, "checkout_root", lambda cfg: str(root))
        monkeypatch.delenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", raising=False)
        monkeypatch.setenv("AWS_REGION", "us-west-2")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
        monkeypatch.setenv("NEPTUNE_GRAPH_REGION", "us-west-2")
        calls = []

        def run(argv, **kw):
            calls.append((argv, kw))
            if exc is not None:
                raise exc
            return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

        monkeypatch.setattr(nmcore.subprocess, "run", run)
        return calls

    @pytest.mark.parametrize("stdout, want", [
        ("found\n", True),
        ("absent\n", False),
        ("error:AccessDeniedException\n", None),
        ("", None),
        ("noise\nfound\n", True),
    ])
    def test_the_probe_reads_the_last_line_as_its_verdict(self, data, tmp_path, monkeypatch, stdout, want):
        calls = self._probe_env(tmp_path, monkeypatch, stdout=stdout)
        assert nmcore._probe_graph_region({"graph_id": "g-abcd1234"}, "eu-west-1", timeout_s=3.5) is want
        (argv, kw), = calls
        assert argv[-2:] == ["g-abcd1234", "eu-west-1"]
        assert kw["timeout"] == 3.5
        # The region under test is the argv one: no inherited region var may
        # steer the client the probe builds.
        for name in ("AWS_REGION", "AWS_DEFAULT_REGION", "NEPTUNE_GRAPH_REGION"):
            assert name not in kw["env"], name

    def test_a_probe_timeout_is_no_answer(self, data, tmp_path, monkeypatch):
        self._probe_env(tmp_path, monkeypatch, exc=subprocess.TimeoutExpired(["py"], 1))
        assert nmcore._probe_graph_region({"graph_id": "g-abcd1234"}, "eu-west-1") is None

    def test_a_private_endpoint_is_never_probed(self, data, tmp_path, monkeypatch):
        calls = self._probe_env(tmp_path, monkeypatch, stdout="found\n")
        monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:8192")
        assert nmcore._probe_graph_region({"graph_id": "g-abcd1234"}, "eu-west-1") is None
        assert calls == []
