#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for HUMAN-ACTIVE bell state heat reset.

Behavioral tests that load the real userPromptSubmit hook with mocked
tmux, verifying bell state file I/O:
- Bell state reset preserves existing bell_epoch
- No synthetic bell when no prior state exists
- Non-numeric bell_epoch rejected (sanitization)

Security patterns (chmod, flock, mkstemp, symlink guard) are verified
by AutoSDE on every CR. Integration tests (KLD-05..11 in
test-human-active.sh) cover coloration and F12 toggle with real tmux.
"""
import importlib
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import tempfile
from unittest.mock import MagicMock

import pytest

SELF_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SELF_DIR)
SUBMIT_HOOK = os.path.join(PROJECT_DIR, "hooks", "userPromptSubmit")


# ── Behavioral tests (load hook, mock tmux, verify file I/O) ─────────

def _load_submit_hook():
    """Load hooks/userPromptSubmit as a module."""
    loader = importlib.machinery.SourceFileLoader("submit_hook", SUBMIT_HOOK)
    spec = importlib.util.spec_from_loader("submit_hook", loader, origin=SUBMIT_HOOK)
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = SUBMIT_HOOK
    spec.loader.exec_module(mod)
    return mod


class TestBellStateWrite:
    """Behavioral: verify bell state file contents via the real hook."""

    def _run_hook(self, tmp_path, state_dir_content=None, widx="5"):
        """Run the real userPromptSubmit hook with mocked tmux.

        Returns the state file content after the hook runs.
        """
        state_dir = tmp_path / "tmux-bell"
        state_dir.mkdir(mode=0o700, exist_ok=True)
        sf = state_dir / f"win-{widx}"
        if state_dir_content is not None:
            sf.write_text(state_dir_content)

        # Load the real hook module
        mod = _load_submit_hook()

        # Mock stdin (hook reads JSON from stdin)
        import io, unittest.mock as _m
        fake_stdin = io.StringIO(json.dumps({
            "hook_event_name": "userPromptSubmit",
            "cwd": str(tmp_path),
            "prompt": "test prompt"
        }))

        # Mock subprocess — tmux calls return controlled values
        def fake_run(cmd, **kwargs):
            result = _m.MagicMock()
            result.returncode = 0
            result.stdout = ""
            result.stderr = ""
            if isinstance(cmd, list) and "display-message" in cmd:
                # Return pane ID, window name, window index, or dispatch state
                fmt = next((a for a in cmd if a.startswith("#{")), "")
                if "pane_id" in fmt:
                    result.stdout = "%99"
                elif "window_name" in fmt:
                    result.stdout = "TestWin"
                elif "window_index" in fmt:
                    result.stdout = widx
                elif "pane_pid" in fmt:
                    result.stdout = f"{os.getpid()} %99"
                else:
                    result.stdout = ""
            elif isinstance(cmd, list) and "show-option" in cmd:
                # No @dispatch set
                result.stdout = ""
            elif isinstance(cmd, list) and "list-panes" in cmd:
                result.stdout = f"{os.getpid()} %99"
            return result

        # A temp HOME, no graph id or scope, and no graph client: the hook
        # must not read the caller's scope, query or update the caller's
        # graph, or write audit and telemetry files under the caller's HOME.
        home = tmp_path / "home"
        home.mkdir()
        with _m.patch.object(mod, "sys") as mock_sys, \
             _m.patch.dict(os.environ, {
                 "HOME": str(home),
                 "XDG_STATE_HOME": str(tmp_path),
                 "TMUX_PANE": "%99",
                 "NEPTUNE_MEMORY_AGENT": "test",
             }), \
             _m.patch("neptune_memory.graph._get_client",
                      side_effect=RuntimeError("no graph client in this test")), \
             _m.patch("subprocess.run", side_effect=fake_run), \
             _m.patch("neptune_memory.tmux_pane.owned_pane", return_value="%99"):
            for k in ("NEPTUNE_GRAPH_ID", "NEPTUNE_MEMORY_SCOPE_ID",
                      "NEPTUNE_MEMORY_PROJECT_DIR", "KIRO_SESSION_ID"):
                os.environ.pop(k, None)  # patch.dict puts them back
            mock_sys.stdin = fake_stdin
            mock_sys.stderr = io.StringIO()
            mock_sys.stdout = io.StringIO()
            mock_sys.exit = _m.MagicMock(side_effect=SystemExit(0))
            mock_sys.path = sys.path
            try:
                mod.main()
            except (SystemExit, Exception):
                pass

        if sf.exists():
            return sf.read_text()
        return None

    def test_preserves_existing_bell_epoch(self, tmp_path):
        """When state file exists, bell_epoch must be preserved."""
        content = self._run_hook(tmp_path,
            state_dir_content="bell_epoch=1695400000\nacked=1\nactive_mins=45\n")
        assert content is not None, "State file should exist after hook"
        assert "bell_epoch=1695400000" in content, \
            f"bell_epoch must be preserved, got: {content}"
        assert "acked=0" in content
        assert "active_mins=0" in content

    def test_fallback_epoch_zero_when_no_file(self, tmp_path):
        """When no state file exists, hook must NOT create one."""
        content = self._run_hook(tmp_path, state_dir_content=None)
        assert content is None, \
            "Hook must skip write when no prior bell state exists — " \
            "creating one mints a synthetic unacked bell"
        # Positive signal: the hook went on past the bell-state block and
        # saved the prompt (input with no session id: the folder-wide name).
        assert (tmp_path / "neptune-memory-state" / "test" / "last-prompt.json").exists(), \
            "Hook must complete normally (write last-prompt.json) — " \
            "a crash before the bell-state block also yields None"

    def test_rejects_non_numeric_bell_epoch(self, tmp_path):
        """Malformed bell_epoch must not be preserved."""
        content = self._run_hook(tmp_path,
            state_dir_content="bell_epoch=INJECTED\nacked=0\nactive_mins=30\n")
        assert content is not None, "Hook must write state file"
        assert "bell_epoch=INJECTED" not in content, \
            f"Non-numeric bell_epoch must be rejected, got: {content}"
        assert "bell_epoch=0" in content, \
            f"Must fall back to 0, got: {content}"

    # Tautological behavioral tests removed:
    # test_widx_non_numeric_skips_write — tested Python isdigit(), not the hook
    # test_file_permissions — tested os.chmod, not the hook
    # test_symlink_state_dir_skipped — tested os.path.islink, not the hook
    # Structural tests (test_widx_validated_as_digit, test_chmod_on_tmp_file,
    # test_symlink_guard_in_source) verify the guards exist in hook source code.
