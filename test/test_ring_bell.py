# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for _ring_bell() in hooks/stop — bell notification on agent completion.

Covers:
- Bell fires on early-return path (empty prompt / empty response)
- Happy path: bell script invoked with correct window index
- Fallback to /dev/tty when bell script not executable
- Exception safety (subprocess failures don't crash hook)
- Pane ownership: no bell for a pane this session does not own
- Empty window index guard
"""
import importlib.util, io, json, os, sys
from unittest.mock import patch, MagicMock, mock_open, call
import pytest


@pytest.fixture(autouse=True)
def _tool_events_in_tmp(tmp_path, monkeypatch):
    """main() ends with the tool-event clean-up: keep it out of the real home."""
    monkeypatch.setenv("NEPTUNE_MEMORY_TOOL_EVENTS_DIR", str(tmp_path / "tool-events"))

# Load hooks/stop as a module
HOOK_PATH = os.path.join(os.path.dirname(__file__), "..", "hooks", "stop")


def _load_hook():
    loader = importlib.machinery.SourceFileLoader("stop_hook", HOOK_PATH)
    spec = importlib.util.spec_from_loader("stop_hook", loader, origin=HOOK_PATH)
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = HOOK_PATH
    spec.loader.exec_module(mod)
    return mod


_PROMPT = "What is the weather?"
_RESPONSE = "It is sunny."


def _stdin_payload(response=_RESPONSE):
    return json.dumps({
        "hook_event_name": "stop",
        "cwd": "/tmp/test-nm",
        "assistant_response": response,
    })


# ── Early-return bell tests ────────────────────────────────────────────


class TestBellOnEarlyReturn:
    """Bell fires even when episode capture cannot proceed."""

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_BELL": "/usr/bin/true",
                             "TMUX_PANE": "%1"})
    def test_bell_fires_when_prompt_empty(self):
        """No last-prompt.json → prompt is empty → bell still fires."""
        hook = _load_hook()
        with patch.object(hook, "_ring_bell") as mock_bell:
            with patch("sys.stdin", io.StringIO(_stdin_payload())):
                with patch.object(hook, "_safe_read", return_value=None):
                    hook.main()
        mock_bell.assert_called_once()

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_BELL": "/usr/bin/true",
                             "TMUX_PANE": "%1"})
    def test_bell_fires_when_response_empty(self):
        """assistant_response is empty → bell still fires."""
        hook = _load_hook()
        with patch.object(hook, "_ring_bell") as mock_bell:
            with patch("sys.stdin", io.StringIO(_stdin_payload(response=""))):
                with patch.object(hook, "_safe_read",
                                  return_value=json.dumps({"prompt": _PROMPT})):
                    with patch("os.unlink"):
                        hook.main()
        mock_bell.assert_called_once()

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_BELL": "/usr/bin/true",
                             "TMUX_PANE": "%1"})
    def test_no_episode_on_early_return(self):
        """Early return skips episode capture entirely."""
        hook = _load_hook()
        with patch.object(hook, "_ring_bell"):
            with patch("sys.stdin", io.StringIO(_stdin_payload())):
                with patch.object(hook, "_safe_read", return_value=None):
                    with patch.object(hook, "_safe_write") as mock_write:
                        hook.main()
        # _safe_write is used for session-id persistence — but should NOT
        # be called with episode content on the early-return path.
        # Verify no call wrote an episode document (contains @type Episode).
        for call_args in mock_write.call_args_list:
            content = call_args[0][1] if len(call_args[0]) > 1 else ""
            assert "Episode" not in content, \
                f"Episode data written on early-return path: {content[:100]}"


# ── _ring_bell() unit tests ────────────────────────────────────────────


class TestRingBellHappyPath:
    """Bell script invoked with correct arguments."""

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_BELL": "/home/user/bin/tmux-bell",
                             "TMUX_PANE": "%5"})
    @patch("os.path.isfile", return_value=True)
    @patch("os.access", return_value=True)
    def test_bell_script_called_with_window_index(self, _access, _isfile):
        hook = _load_hook()
        mock_result = MagicMock()
        mock_result.returncode = 0
        mock_result.stdout = "  12  \n"
        with patch("subprocess.run", return_value=mock_result) as mock_run:
            import subprocess
            with patch.dict(sys.modules, {"subprocess": subprocess}):
                hook._ring_bell("%5")
        # First call: tmux display-message to get window name
        assert mock_run.call_count == 2
        first_call = mock_run.call_args_list[0]
        assert "-p" in first_call[0][0]
        assert "#{window_name}" in first_call[0][0]
        # Second call: bell script with stripped window name
        second_call = mock_run.call_args_list[1]
        assert second_call[0][0] == ["/home/user/bin/tmux-bell", "--now", "12"]

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_BELL": "/home/user/bin/tmux-bell",
                             "TMUX_PANE": "%5"})
    @patch("os.path.isfile", return_value=True)
    @patch("os.access", return_value=True)
    def test_empty_window_index_falls_through_to_tty(self, _access, _isfile):
        """tmux returns rc=0 but empty stdout → fallback to /dev/tty."""
        hook = _load_hook()
        mock_result = MagicMock()
        mock_result.returncode = 0
        mock_result.stdout = "  \n"  # empty after strip
        with patch("subprocess.run", return_value=mock_result) as mock_run:
            import subprocess
            with patch.dict(sys.modules, {"subprocess": subprocess}):
                with patch("builtins.open", mock_open()) as m_open:
                    hook._ring_bell("%5")
        # Only one subprocess call (tmux display-message) — no bell script
        assert mock_run.call_count == 1
        # Fell through to /dev/tty write
        m_open.assert_called_with("/dev/tty", "w")
        m_open().write.assert_called_with("\a")


class TestRingBellFallback:
    """Fallback behavior when bell script is not available."""

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_BELL": "1"})
    @patch("os.path.isfile", return_value=False)
    def test_truthy_non_path_writes_bel_to_tty(self, _isfile):
        """BELL=1 (not a file) → write \\a to /dev/tty."""
        hook = _load_hook()
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        with patch.dict(os.environ, env, clear=True):
            with patch("builtins.open", mock_open()) as m_open:
                hook._ring_bell("")
        m_open.assert_called_with("/dev/tty", "w")
        m_open().write.assert_called_with("\a")

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_BELL": ""})
    def test_empty_bell_env_does_nothing(self):
        """BELL="" → no bell, no exception."""
        hook = _load_hook()
        with patch("builtins.open", mock_open()) as m_open:
            hook._ring_bell()
        m_open.assert_not_called()

    @patch.dict(os.environ, {}, clear=False)
    def test_missing_bell_env_does_nothing(self):
        """BELL not set → no bell, no exception."""
        hook = _load_hook()
        env = os.environ.copy()
        env.pop("NEPTUNE_MEMORY_BELL", None)
        with patch.dict(os.environ, env, clear=True):
            with patch("builtins.open", mock_open()) as m_open:
                hook._ring_bell()
        m_open.assert_not_called()


class TestRingBellExceptionSafety:
    """_ring_bell() never raises — exceptions are caught."""

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_BELL": "/bin/bell",
                             "TMUX_PANE": "%0"})
    @patch("os.path.isfile", return_value=True)
    @patch("os.access", return_value=True)
    def test_subprocess_timeout_caught(self, _access, _isfile):
        """subprocess.TimeoutExpired → caught, fallback to /dev/tty."""
        hook = _load_hook()
        import subprocess
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("tmux", 5)):
            with patch("builtins.open", mock_open()) as m_open:
                hook._ring_bell("%0")  # must not raise
        m_open.assert_called_with("/dev/tty", "w")

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_BELL": "/bin/bell",
                             "TMUX_PANE": "%0"})
    @patch("os.path.isfile", return_value=True)
    @patch("os.access", return_value=True)
    def test_oserror_on_tty_caught(self, _access, _isfile):
        """OSError opening /dev/tty → caught silently."""
        hook = _load_hook()
        import subprocess
        with patch("subprocess.run", side_effect=OSError("no tmux")):
            with patch("builtins.open", side_effect=OSError("no tty")):
                hook._ring_bell("%0")  # must not raise

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_BELL": "/bin/bell",
                             "TMUX_PANE": "%9"})
    @patch("os.path.isfile", return_value=True)
    @patch("os.access", return_value=True)
    def test_unowned_pane_in_tmux_rings_nothing(self, _access, _isfile):
        """In tmux but owned_pane() is "" (pool worker with an inherited
        TMUX_PANE, or a headless run nested in an agent's shell): no tmux
        call, no bell script, no /dev/tty bell. The old code ran
        `tmux display-message` without -t here, which resolves to the window
        the human is currently looking at."""
        hook = _load_hook()
        with patch("neptune_memory.tmux_pane.owned_pane", return_value=""):
            with patch("subprocess.run") as mock_run:
                with patch("builtins.open", mock_open()) as m_open:
                    hook._ring_bell()
        mock_run.assert_not_called()
        m_open.assert_not_called()

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_BELL": "/bin/bell",
                             "TMUX_PANE": "%9"})
    @patch("os.path.isfile", return_value=True)
    @patch("os.access", return_value=True)
    def test_owned_pane_targets_that_pane(self, _access, _isfile):
        """The window name is read with -t <owned pane>, never the current window."""
        hook = _load_hook()
        mock_result = MagicMock(returncode=0, stdout="dogwood\n")
        with patch("neptune_memory.tmux_pane.owned_pane", return_value="%9"):
            with patch("subprocess.run", return_value=mock_result) as mock_run:
                import subprocess
                with patch.dict(sys.modules, {"subprocess": subprocess}):
                    hook._ring_bell()
        first = mock_run.call_args_list[0][0][0]
        assert first[:4] == ["tmux", "display-message", "-t", "%9"]
        assert mock_run.call_args_list[1][0][0] == ["/bin/bell", "--now", "dogwood"]

    @patch("os.path.isfile", return_value=True)
    @patch("os.access", return_value=True)
    def test_outside_tmux_still_rings_tty(self, _access, _isfile):
        """Not in tmux at all → /dev/tty bell, as before."""
        hook = _load_hook()
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        env["NEPTUNE_MEMORY_BELL"] = "/bin/bell"
        with patch.dict(os.environ, env, clear=True):
            with patch("neptune_memory.tmux_pane.owned_pane", return_value=""):
                with patch("subprocess.run") as mock_run:
                    with patch("builtins.open", mock_open()) as m_open:
                        hook._ring_bell()
        mock_run.assert_not_called()
        m_open.assert_called_with("/dev/tty", "w")
