# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for bin/setup _ensure_supervisor_cron()."""
import importlib.machinery
import importlib.util
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

# Import bin/setup as a module (it has no .py extension)
_setup_path = os.path.join(os.path.dirname(__file__), "..", "bin", "setup")
_loader = importlib.machinery.SourceFileLoader("bin_setup_cron", _setup_path)
_spec = importlib.util.spec_from_loader("bin_setup_cron", _loader)
_mod = importlib.util.module_from_spec(_spec)
sys.modules["bin_setup_cron"] = _mod
_spec.loader.exec_module(_mod)

# Marker that worker-install uses in the cron line
MARKER = "# neptune-memory-supervisor"


def _cron_line(python_path="/repo/.venv/bin/python", supervisor="/repo/bin/worker-supervisor"):
    """Build a synthetic cron line matching worker-install's format."""
    return (
        f"* * * * * PATH=/usr/bin NEPTUNE_GRAPH_ID=g-test "
        f"{python_path} {supervisor} --ensure-running "
        f"--max-workers 4 {MARKER}"
    )


class TestEnsureSupervisorCron:
    """Tests for _ensure_supervisor_cron().

    Uses patch.object(_mod, ...) to avoid sys.modules collision with
    other test files that also load bin/setup (same pattern as
    test_bin_setup_daemon.py).
    """

    @patch("subprocess.run")
    @patch("os.path.isfile")
    def test_skip_when_worker_install_missing(self, mock_isfile, mock_run):
        """Returns False when bin/worker-install doesn't exist."""
        mock_isfile.return_value = False
        result = _mod._ensure_supervisor_cron(graph_id="g-test")
        assert result is False
        mock_run.assert_not_called()

    @patch("subprocess.run")
    @patch("os.path.isfile")
    def test_skip_when_crontab_not_found(self, mock_isfile, mock_run):
        """Returns None (skip) when crontab binary doesn't exist."""
        mock_isfile.return_value = True  # worker-install exists
        mock_run.side_effect = FileNotFoundError("crontab")
        result = _mod._ensure_supervisor_cron(graph_id="g-test")
        assert result is None

    @patch("subprocess.run")
    @patch("os.access")
    @patch("os.path.isfile")
    def test_skip_when_venv_python_in_cron(self, mock_isfile, mock_access, mock_run):
        """Skip (return True) when cron already uses the venv python."""
        venv_python = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(_setup_path))),
            ".venv", "bin", "python"
        )
        cron_with_venv = _cron_line(python_path=venv_python)

        # worker-install exists, extracted python exists on disk
        mock_isfile.return_value = True
        # venv python is executable (matches worker-install's [ -x ] check)
        mock_access.return_value = True
        mock_run.return_value = MagicMock(returncode=0, stdout=cron_with_venv)

        result = _mod._ensure_supervisor_cron(graph_id="g-test")
        assert result is True
        # Should only call crontab -l, NOT bash worker-install install
        assert mock_run.call_count == 1
        assert mock_run.call_args[0][0] == ["crontab", "-l"]

    @patch("subprocess.run")
    @patch("os.access")
    @patch("os.path.isfile")
    def test_replace_bare_python3_with_venv(self, mock_isfile, mock_access, mock_run):
        """Replace cron when it uses bare python3 but executable venv exists."""
        venv_python = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(_setup_path))),
            ".venv", "bin", "python"
        )
        cron_with_bare = _cron_line(python_path="/usr/bin/python3")

        def isfile_side(path):
            if path.endswith("worker-install"):
                return True
            if path == "/usr/bin/python3":
                return True  # bare python3 exists on disk
            return False

        mock_isfile.side_effect = isfile_side
        # venv python is executable (matches worker-install's [ -x ] check)
        mock_access.return_value = True

        # First call: crontab -l returns cron with bare python3
        # Second call: bash worker-install install succeeds
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout=cron_with_bare),
            MagicMock(returncode=0, stdout="", stderr=""),
        ]

        result = _mod._ensure_supervisor_cron(graph_id="g-test")
        assert result is True
        # Second call should be bash worker-install install
        assert mock_run.call_count == 2
        install_call = mock_run.call_args_list[1]
        assert "worker-install" in install_call[0][0][1]
        assert install_call[0][0][2] == "install"

    @patch("subprocess.run")
    @patch("os.path.isfile")
    def test_replace_stale_venv_path(self, mock_isfile, mock_run):
        """Replace cron when the python path no longer exists on disk."""
        dead_venv = "/old/deleted/.venv/bin/python"
        cron_with_dead = _cron_line(python_path=dead_venv)

        venv_python = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(_setup_path))),
            ".venv", "bin", "python"
        )

        def isfile_side(path):
            if path.endswith("worker-install"):
                return True
            if path == dead_venv:
                return False  # stale — doesn't exist
            if path == venv_python:
                return True
            return False

        mock_isfile.side_effect = isfile_side

        mock_run.side_effect = [
            MagicMock(returncode=0, stdout=cron_with_dead),
            MagicMock(returncode=0, stdout="", stderr=""),
        ]

        result = _mod._ensure_supervisor_cron(graph_id="g-test")
        assert result is True
        assert mock_run.call_count == 2

    @patch("subprocess.run")
    @patch("os.path.isfile")
    def test_install_when_no_cron_line(self, mock_isfile, mock_run):
        """Install cron when no marker line exists."""
        mock_isfile.return_value = True  # worker-install and venv exist

        mock_run.side_effect = [
            MagicMock(returncode=0, stdout="# some other cron\n"),  # no marker
            MagicMock(returncode=0, stdout="", stderr=""),  # install succeeds
        ]

        result = _mod._ensure_supervisor_cron(graph_id="g-test")
        assert result is True
        assert mock_run.call_count == 2

    @patch("subprocess.run")
    @patch("os.path.isfile")
    def test_fail_when_no_graph_id(self, mock_isfile, mock_run):
        """Returns False when NEPTUNE_GRAPH_ID is not available."""
        mock_isfile.return_value = True
        mock_run.return_value = MagicMock(returncode=0, stdout="")  # no cron lines

        with patch.dict(os.environ, {}, clear=False):
            env = os.environ.copy()
            env.pop("NEPTUNE_GRAPH_ID", None)
            with patch.dict(os.environ, env, clear=True):
                result = _mod._ensure_supervisor_cron(graph_id="")
                assert result is False

    @patch("subprocess.run")
    @patch("os.path.isfile")
    def test_worker_install_failure_returns_false(self, mock_isfile, mock_run):
        """Returns False when bin/worker-install exits non-zero."""
        mock_isfile.return_value = True

        mock_run.side_effect = [
            MagicMock(returncode=0, stdout=""),  # crontab -l: no marker
            MagicMock(returncode=1, stdout="", stderr="NEPTUNE_GRAPH_ID not set"),
        ]

        result = _mod._ensure_supervisor_cron(graph_id="g-test")
        assert result is False

    @patch("subprocess.run")
    @patch("os.path.isfile")
    def test_graph_id_set_in_env_for_worker_install(self, mock_isfile, mock_run):
        """Verify NEPTUNE_GRAPH_ID is set in the subprocess env."""
        mock_isfile.return_value = True

        mock_run.side_effect = [
            MagicMock(returncode=0, stdout=""),  # crontab -l: empty
            MagicMock(returncode=0, stdout="", stderr=""),  # install ok
        ]

        _mod._ensure_supervisor_cron(graph_id="g-mytest123")

        # The install call should have env with NEPTUNE_GRAPH_ID
        install_call = mock_run.call_args_list[1]
        env_passed = install_call[1].get("env", {})
        assert env_passed.get("NEPTUNE_GRAPH_ID") == "g-mytest123"

    @patch("subprocess.run")
    @patch("os.access")
    @patch("os.path.isfile")
    def test_bare_python3_not_treated_as_stale(self, mock_isfile, mock_access, mock_run):
        """Bare 'python3' (relative) in cron must NOT be flagged as stale.

        Regression test for AutoSDE r2p2: os.path.isfile('python3') resolves
        relative to cwd which is almost always False, so without the
        os.path.isabs() guard, every bin/setup run would needlessly rewrite
        the crontab.
        """
        # Cron line uses bare 'python3' (no absolute path)
        cron_with_bare_relative = _cron_line(python_path="python3")

        def isfile_side(path):
            if path.endswith("worker-install"):
                return True
            return False

        mock_isfile.side_effect = isfile_side
        # venv python is NOT executable — no reason to upgrade
        mock_access.return_value = False

        mock_run.return_value = MagicMock(returncode=0, stdout=cron_with_bare_relative)

        result = _mod._ensure_supervisor_cron(graph_id="g-test")
        assert result is True  # "already installed" — left alone
        # Should only call crontab -l, NOT bash worker-install install
        assert mock_run.call_count == 1

    @patch("subprocess.run")
    @patch("os.path.isfile")
    def test_crontab_transient_error_skips(self, mock_isfile, mock_run):
        """Real crontab -l error (not 'no crontab') must skip, not reinstall.

        Regression test for AutoSDE r2p5: transient permission failures
        should not trigger a needless cron reinstall.
        """
        mock_isfile.return_value = True  # worker-install exists

        # crontab -l fails with a real error (not "no crontab")
        mock_run.return_value = MagicMock(
            returncode=1,
            stdout="",
            stderr="crontab: error reading crontab: Permission denied"
        )

        result = _mod._ensure_supervisor_cron(graph_id="g-test")
        assert result is False
        # Should only call crontab -l, NOT bash worker-install install
        assert mock_run.call_count == 1

    @patch("subprocess.run")
    @patch("os.path.isfile")
    def test_crontab_called_with_lc_all_c(self, mock_isfile, mock_run):
        """crontab -l must be called with LC_ALL=C to avoid locale issues.

        Regression test for AutoSDE r2p9: without LC_ALL=C, the
        'no crontab for user' message may be translated and the
        substring match would miss on non-English locales.
        """
        mock_isfile.return_value = True
        mock_run.return_value = MagicMock(returncode=0, stdout="")

        _mod._ensure_supervisor_cron(graph_id="g-test")

        # First call is crontab -l — verify LC_ALL=C in env
        crontab_call = mock_run.call_args_list[0]
        env_passed = crontab_call[1].get("env", {})
        assert env_passed.get("LC_ALL") == "C"

    @patch("subprocess.run")
    @patch("os.path.isfile")
    def test_no_crontab_for_user_installs(self, mock_isfile, mock_run):
        """'no crontab for user' stderr with non-zero exit installs cron.

        This is the normal case on a fresh system — crontab -l fails
        with 'no crontab for user' and the function should proceed
        to install, not skip.
        """
        mock_isfile.return_value = True

        mock_run.side_effect = [
            MagicMock(returncode=1, stdout="",
                      stderr="no crontab for user"),  # no crontab yet
            MagicMock(returncode=0, stdout="", stderr=""),  # install ok
        ]

        result = _mod._ensure_supervisor_cron(graph_id="g-test")
        assert result is True
        assert mock_run.call_count == 2  # crontab -l + worker-install
