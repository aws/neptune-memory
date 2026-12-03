# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The app's two seams into the control center.

* ``nmcore.doctor`` gains ONE ``control_center`` row: the checkout's
  ``bin/neptune-memory doctor --json --offline --no-kirocrew``, bounded (20 s),
  cached in-process (60 s), never raising, and skipped when the control center
  folds this doctor into its own (``control_center=False``).
* ``admin._update_code`` takes the shared checkout update lock
  (``<git common dir>/neptune-memory-update.lock``, non-blocking) so an app
  "Update code" job and ``neptune-memory update apply`` never interleave.

@module test.test_control_center_delegation
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import nmcore  # noqa: E402
from nmcore import admin  # noqa: E402


def _checkout(tmp_path: Path, launcher_body: str | None = None) -> Path:
    root = tmp_path / "checkout"
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "setup").write_text("#!/bin/sh\n", encoding="utf-8")
    if launcher_body is not None:
        p = root / "bin" / "neptune-memory"
        p.write_text(launcher_body, encoding="utf-8")
        p.chmod(0o755)
    return root


def _report_launcher(rows: list, *, sleep: float = 0, counter: Path | None = None) -> str:
    doc = json.dumps({"schema": 1, "checks": rows})
    count = (f"open({str(counter)!r}, 'a').write('x')\n" if counter else "")
    return (f"#!{sys.executable}\nimport sys, time\n"
            f"assert sys.argv[1:] == ['doctor', '--json', '--offline', '--no-kirocrew'], sys.argv\n"
            f"{count}time.sleep({sleep})\nprint({doc!r})\n")


@pytest.fixture(autouse=True)
def _fresh_cache():
    nmcore._CONTROL_CENTER_CACHE.clear()
    yield
    nmcore._CONTROL_CENTER_CACHE.clear()


def _cfg(root: Path) -> dict:
    return {**nmcore.DEFAULT_CONFIG, "install_path": str(root)}


class TestControlCenterRow:
    def test_clean_report_is_ok_with_counts(self, tmp_path):
        root = _checkout(tmp_path, _report_launcher([
            {"name": "a", "status": "ok"}, {"name": "b", "status": "ok"}, {"name": "c", "status": "warn"}]))
        row = nmcore._control_center_check(_cfg(root))
        assert row == {"name": "control_center", "ok": True, "detail": "2 ok, 1 warn"}

    def test_error_rows_fail_and_name_the_first_three(self, tmp_path):
        rows = [{"name": f"e{i}", "status": "error"} for i in range(5)] + [{"name": "fine", "status": "ok"}]
        root = _checkout(tmp_path, _report_launcher(rows))
        row = nmcore._control_center_check(_cfg(root))
        assert row["ok"] is False
        assert row["detail"] == "1 ok, 5 error — e0, e1, e2 …"

    def test_missing_launcher_is_ok_older_checkout(self, tmp_path):
        root = _checkout(tmp_path)
        row = nmcore._control_center_check(_cfg(root))
        assert row == {"name": "control_center", "ok": True,
                       "detail": "control center not in this checkout (older NeptuneMemory)"}

    def test_no_checkout_at_all_is_ok(self, tmp_path):
        row = nmcore._control_center_check({**nmcore.DEFAULT_CONFIG, "install_path": str(tmp_path / "none")})
        assert row["ok"] is True

    def test_timeout_is_a_row_not_a_hang(self, tmp_path, monkeypatch):
        monkeypatch.setattr(nmcore, "CONTROL_CENTER_TIMEOUT_S", 1)
        root = _checkout(tmp_path, _report_launcher([], sleep=10))
        row = nmcore._control_center_check(_cfg(root))
        assert row["ok"] is False and "timed out after 1s" in row["detail"]

    def test_non_json_output_is_a_row(self, tmp_path):
        root = _checkout(tmp_path, "#!/bin/sh\necho not json\nexit 3\n")
        row = nmcore._control_center_check(_cfg(root))
        assert row["ok"] is False and "exit 3" in row["detail"]

    def test_unrunnable_launcher_never_raises(self, tmp_path):
        root = _checkout(tmp_path, "garbage without a shebang")
        (root / "bin" / "neptune-memory").chmod(0o644)
        row = nmcore._control_center_check(_cfg(root))
        assert row["name"] == "control_center" and row["ok"] is False

    def test_result_is_cached_for_a_minute(self, tmp_path, monkeypatch):
        counter = tmp_path / "runs"
        root = _checkout(tmp_path, _report_launcher([{"name": "a", "status": "ok"}], counter=counter))
        first = nmcore._control_center_check(_cfg(root))
        second = nmcore._control_center_check(_cfg(root))
        assert first == second and counter.read_text() == "x"
        # Past the window it runs again.
        stamp, row = nmcore._CONTROL_CENTER_CACHE[str(root / "bin" / "neptune-memory")]
        nmcore._CONTROL_CENTER_CACHE[str(root / "bin" / "neptune-memory")] = (
            stamp - nmcore.CONTROL_CENTER_CACHE_S - 1, row)
        nmcore._control_center_check(_cfg(root))
        assert counter.read_text() == "xx"

    def test_failure_row_is_held_only_briefly(self, tmp_path, monkeypatch):
        """A failed run must not pin ok:False for the full success window."""
        launcher = str(_checkout(tmp_path, "#!/bin/sh\necho not json\nexit 3\n") / "bin" / "neptune-memory")
        root = Path(launcher).parent.parent
        assert nmcore._control_center_check(_cfg(root))["ok"] is False
        # The control center recovers; the failure was cached 10 s ago (< 60 s).
        Path(launcher).write_text(_report_launcher([{"name": "a", "status": "ok"}]), encoding="utf-8")
        stamp, row = nmcore._CONTROL_CENTER_CACHE[launcher]
        nmcore._CONTROL_CENTER_CACHE[launcher] = (stamp - 10, row)
        assert nmcore._control_center_check(_cfg(root)) == {
            "name": "control_center", "ok": True, "detail": "1 ok"}
        # A success 10 s old is still served from the cache.
        Path(launcher).write_text("#!/bin/sh\nexit 9\n", encoding="utf-8")
        stamp, row = nmcore._CONTROL_CENTER_CACHE[launcher]
        nmcore._CONTROL_CENTER_CACHE[launcher] = (stamp - 10, row)
        assert nmcore._control_center_check(_cfg(root))["ok"] is True

    def test_doctor_appends_the_row_and_can_skip_it(self, tmp_path):
        root = _checkout(tmp_path, _report_launcher([{"name": "a", "status": "error"}]))
        with_row = nmcore.doctor(_cfg(root))
        names = [c["name"] for c in with_row["checks"]]
        assert names.count("control_center") == 1 and names[-1] == "control_center"
        assert with_row["ok"] is False  # an error row in the checkout's doctor surfaces
        without = nmcore.doctor(_cfg(root), control_center=False)
        assert "control_center" not in [c["name"] for c in without["checks"]]

    def test_positional_cfg_still_works(self, tmp_path):
        root = _checkout(tmp_path)
        report = nmcore.doctor(_cfg(root))
        assert isinstance(report["checks"], list)


@pytest.mark.skipif(not shutil.which("git"), reason="git not on PATH")
class TestUpdateLock:
    def _git_checkout(self, tmp_path) -> Path:
        root = _checkout(tmp_path)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        return root

    def _capture(self, monkeypatch) -> list:
        said: list = []
        monkeypatch.setattr(admin, "_say", lambda line: said.append(line))
        return said

    def test_refuses_while_another_update_holds_the_lock(self, tmp_path, monkeypatch):
        root = self._git_checkout(tmp_path)
        said = self._capture(monkeypatch)
        ran = []
        monkeypatch.setattr(admin, "_update_code_locked", lambda cfg, r: ran.append(r) or True)
        lock = root / ".git" / admin.UPDATE_LOCK_NAME
        fd = os.open(str(lock), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            assert admin._update_code(_cfg(root)) is False
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        assert ran == []
        assert any("another NeptuneMemory update is running (neptune-memory update apply)" in s for s in said)

    def test_holds_the_lock_for_the_whole_pipeline_then_releases(self, tmp_path, monkeypatch):
        root = self._git_checkout(tmp_path)
        self._capture(monkeypatch)
        lock = root / ".git" / admin.UPDATE_LOCK_NAME
        seen = {}

        def pipeline(cfg, r):
            fd = os.open(str(lock), os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen["held"] = False
            except BlockingIOError:
                seen["held"] = True
            finally:
                os.close(fd)
            seen["mode"] = oct(os.stat(lock).st_mode & 0o777)
            return True

        monkeypatch.setattr(admin, "_update_code_locked", pipeline)
        assert admin._update_code(_cfg(root)) is True
        assert seen == {"held": True, "mode": "0o600"}
        fd = os.open(str(lock), os.O_RDWR)  # released afterwards
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)

    def test_a_worktree_shares_the_common_dir_lock(self, tmp_path, monkeypatch):
        main = self._git_checkout(tmp_path)
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@x"}
        subprocess.run(["git", "-C", str(main), "add", "bin/setup"], check=True, env=env)
        subprocess.run(["git", "-C", str(main), "commit", "-qm", "x"], check=True, env=env)
        wt = tmp_path / "wt"
        subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", str(wt)], check=True, env=env)
        assert os.path.realpath(admin._git_common_dir(str(wt))) == os.path.realpath(main / ".git")

    def test_stray_git_env_does_not_move_the_common_dir(self, tmp_path, monkeypatch):
        """``update apply`` drops GIT_DIR / GIT_WORK_TREE /
        GIT_INDEX_FILE / GIT_COMMON_DIR before every git call; the app side
        inherited them, so a stray one resolved another repo's common dir and
        the two updaters took different locks."""
        root = self._git_checkout(tmp_path)
        other = tmp_path / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        for key in ("GIT_DIR", "GIT_COMMON_DIR"):
            monkeypatch.setenv(key, str(other / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(other))
        monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))
        assert os.path.realpath(admin._git_common_dir(str(root))) == os.path.realpath(root / ".git")

    def test_symlinked_lock_is_refused(self, tmp_path, monkeypatch):
        root = self._git_checkout(tmp_path)
        said = self._capture(monkeypatch)
        monkeypatch.setattr(admin, "_update_code_locked", lambda cfg, r: True)
        target = tmp_path / "elsewhere"
        target.write_text("")
        (root / ".git" / admin.UPDATE_LOCK_NAME).symlink_to(target)
        assert admin._update_code(_cfg(root)) is False
        assert any("cannot open the update lock" in s for s in said)

    def test_non_git_checkout_runs_without_a_lock(self, tmp_path, monkeypatch):
        root = _checkout(tmp_path)
        monkeypatch.setattr(admin, "_git_common_dir", lambda r: "")
        self._capture(monkeypatch)
        monkeypatch.setattr(admin, "_update_code_locked", lambda cfg, r: True)
        assert admin._update_code(_cfg(root)) is True

    def _fake_git(self, tmp_path, monkeypatch, body: str) -> None:
        fake = tmp_path / "fakebin" / "git"
        fake.parent.mkdir()
        fake.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        fake.chmod(0o755)
        monkeypatch.setattr(admin, "_which", lambda name: str(fake) if name == "git" else "")

    @pytest.mark.parametrize("body", [
        "echo 'fatal: unable to read config' >&2; exit 128",   # git broke, tree is a repo
        "printf '.git\\n.git\\n'; exit 0",                     # unusable (multi-line) output
        "echo /nonexistent/common-dir; exit 0",                # common dir is not a directory
    ])
    def test_unresolvable_common_dir_refuses_the_update(self, tmp_path, monkeypatch, body):
        """A git failure that is not "not a git tree" must fail
        CLOSED, as ``update.checkout_lock`` does - never update without the lock."""
        root = self._git_checkout(tmp_path)
        said = self._capture(monkeypatch)
        ran = []
        monkeypatch.setattr(admin, "_update_code_locked", lambda cfg, r: ran.append(r) or True)
        self._fake_git(tmp_path, monkeypatch, body)
        assert admin._update_code(_cfg(root)) is False
        assert ran == []
        assert any("cannot resolve the git common dir" in s for s in said), said

    def test_git_missing_in_a_git_tree_refuses_the_update(self, tmp_path, monkeypatch):
        root = self._git_checkout(tmp_path)
        said = self._capture(monkeypatch)
        ran = []
        monkeypatch.setattr(admin, "_update_code_locked", lambda cfg, r: ran.append(r) or True)
        monkeypatch.setattr(admin, "_which", lambda name: "")
        assert admin._update_code(_cfg(root)) is False
        assert ran == [] and any("cannot resolve the git common dir" in s for s in said), said

    def test_not_a_git_repository_still_runs_without_a_lock(self, tmp_path, monkeypatch):
        root = _checkout(tmp_path)  # no .git
        self._capture(monkeypatch)
        ran = []
        monkeypatch.setattr(admin, "_update_code_locked", lambda cfg, r: ran.append(r) or True)
        self._fake_git(tmp_path, monkeypatch,
                       "echo 'fatal: not a git repository (or any of the parent directories): .git' >&2; exit 128")
        assert admin._update_code(_cfg(root)) is True and ran == [str(root)]

    def test_unrunnable_git_in_a_non_git_tree_still_runs_without_a_lock(self, tmp_path, monkeypatch):
        """A git that is found but cannot be started (the CI image: tests fake
        ``_which`` as /usr/bin/git, which does not exist there) is the same
        case as git missing: a tree with no .git updates without a lock. This
        once failed 7 test_admin.py tests in CI."""
        root = _checkout(tmp_path)  # no .git
        self._capture(monkeypatch)
        ran = []
        monkeypatch.setattr(admin, "_update_code_locked", lambda cfg, r: ran.append(r) or True)
        missing = tmp_path / "no-such-dir" / "git"
        monkeypatch.setattr(admin, "_which", lambda name: str(missing) if name == "git" else "")
        assert admin._update_code(_cfg(root)) is True and ran == [str(root)]

    def test_unrunnable_git_in_a_git_tree_refuses_the_update(self, tmp_path, monkeypatch):
        root = self._git_checkout(tmp_path)
        said = self._capture(monkeypatch)
        ran = []
        monkeypatch.setattr(admin, "_update_code_locked", lambda cfg, r: ran.append(r) or True)
        missing = tmp_path / "no-such-dir" / "git"
        monkeypatch.setattr(admin, "_which", lambda name: str(missing) if name == "git" else "")
        assert admin._update_code(_cfg(root)) is False
        assert ran == [] and any("cannot resolve the git common dir" in s for s in said), said


def test_lock_contract_matches_update_py(monkeypatch):
    """Drift guard: the app mirrors ``update.LOCK_NAME`` and the
    env keys ``update._git_env`` drops (it must not import the code it is
    updating). If either drifts, the two updaters take different locks.
    The mirror is the FULL ``checkout.GIT_LOCATION_ENV`` set."""
    repo = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(repo))
    update = pytest.importorskip("neptune_memory.control.update")
    checkout = pytest.importorskip("neptune_memory.control.checkout")
    assert Path(update.__file__).resolve().is_relative_to(repo), update.__file__
    assert admin.UPDATE_LOCK_NAME == update.LOCK_NAME
    assert set(admin._GIT_REDIRECT_ENV) == set(checkout.GIT_LOCATION_ENV)
    probe = set(checkout.GIT_LOCATION_ENV) | {"GIT_CONFIG"}
    for key in probe:
        monkeypatch.setenv(key, "/x")
    dropped = {k for k in probe if k not in update._git_env()}
    assert dropped == set(admin._GIT_REDIRECT_ENV)


def test_r19_git_common_dir_ignores_inherited_ceiling_directories(tmp_path, monkeypatch):
    """An inherited GIT_CEILING_DIRECTORIES (dropped by ``update
    apply``) must not stop the app finding the clone's common dir, or the two
    updaters take different locks (the app then runs with no lock at all)."""
    if not shutil.which("git"):
        pytest.skip("git not on PATH")
    root = tmp_path / "clone"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    sub = root / "sub"
    sub.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(root.resolve()))
    assert admin._git_common_dir(str(sub)) == os.path.realpath(root / ".git")


#: Names the control center's supervisor-restart path defines in nmcore. A
#: second copy of any of them (another change adding its own block) would win
#: silently: Python keeps the last definition in the module.
SUPERVISOR_RESTART_NAMES = ("restart_supervisor_if_older", "_rewrite_meta_at_start",
                            "_relaunch_after_stop", "checkout_version", "_META_START_KEYS",
                            "SUPERVISOR_LEASE_S")


@pytest.mark.parametrize("name", SUPERVISOR_RESTART_NAMES)
def test_nmcore_defines_each_supervisor_restart_name_once(name):
    import ast

    src = (Path(nmcore.__file__).resolve()).read_text(encoding="utf-8")
    count = 0
    for node in ast.parse(src).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name:
            count += 1
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            count += sum(isinstance(t, ast.Name) and t.id == name for t in targets)
    assert count == 1, f"nmcore/__init__.py defines {name} {count} times"
