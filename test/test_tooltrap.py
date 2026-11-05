# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for hooks/tooltrap.py — tool call capture hook.

The hook reads JSON from STDIN, writes JSONL to a local file, and MUST
always exit 0. A non-zero exit blocks the agent's tool call — a
fleet-wide outage if deployed broken.

Tests verify:
  1. Normal operation (pre/post tool events logged correctly)
  2. The exit-0 contract under every failure mode
  3. File security properties (permissions, no symlink following)
  4. Edge cases (empty stdin, malformed JSON, missing fields)
  5. Kill switch
"""

import json
import os
import platform
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

TOOLTRAP = str(Path(__file__).resolve().parent.parent / "hooks" / "tooltrap.py")


_RUN_DIRS: dict = {}


def _run_dir_for(kiro_sid: str) -> str:
    """A run dir (outside the tests' tmp_path) whose state file holds the NM
    session for this hook-JSON session name, as a launcher would write it."""
    import hashlib
    from neptune_memory.session_identity import write_session_file
    if kiro_sid not in _RUN_DIRS:
        d = tempfile.mkdtemp(prefix="nm-tooltrap-run-")
        write_session_file(d, "session/s-" + hashlib.sha256(kiro_sid.encode()).hexdigest()[:12])
        _RUN_DIRS[kiro_sid] = d
    return _RUN_DIRS[kiro_sid]


@pytest.fixture(scope="module", autouse=True)
def _cleanup_run_dirs():
    yield
    import shutil
    for d in _RUN_DIRS.values():
        shutil.rmtree(d, ignore_errors=True)
    _RUN_DIRS.clear()


def _run(stdin_data: str, env_extra: dict | None = None, cwd: str | None = None) -> tuple[int, str, str]:
    """Run tooltrap.py with given STDIN, return (exit_code, stdout, stderr)."""
    env = os.environ.copy()
    env["NEPTUNE_MEMORY_TOOLTRAP"] = "1"  # ensure not killed
    env.setdefault("NEPTUNE_GRAPH_ID", "g-test-tooltrap")
    env.setdefault("NEPTUNE_MEMORY_USER_LOGIN", "testuser")
    # USI 4a: tooltrap keys files by the NeptuneMemory session (the cwd's
    # state file), never kiro's hook-JSON id. These tests name a
    # session per event, so run in a launcher-style run dir whose file holds
    # the NM session derived from it (one run dir per name: same cwd slug).
    if cwd is None:
        try:
            kiro_sid = json.loads(stdin_data).get("session_id") or ""
        except (ValueError, AttributeError):
            kiro_sid = ""
        if kiro_sid:
            cwd = _run_dir_for(str(kiro_sid))
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, TOOLTRAP],
        input=stdin_data,
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
        cwd=cwd,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _make_event(hook_event="preToolUse", tool="shell", tool_input=None,
                tool_response=None, session_id="test-session"):
    """Build a hook event JSON string."""
    event = {
        "hook_event_name": hook_event,
        "session_id": session_id,
        "tool_name": tool,
        "tool_input": tool_input or {},
    }
    if tool_response is not None:
        event["tool_response"] = tool_response
    return json.dumps(event)


class TestExitZeroContract:
    """The hook MUST exit 0 under ALL conditions. Non-zero blocks tool calls."""

    def test_normal_pre_tool(self, tmp_path):
        rc, _, _ = _run(_make_event(), {"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(tmp_path)})
        assert rc == 0

    def test_normal_post_tool(self, tmp_path):
        rc, _, _ = _run(
            _make_event("postToolUse", tool_response={"result": "ok"}),
            {"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(tmp_path)},
        )
        assert rc == 0

    def test_empty_stdin(self):
        rc, _, _ = _run("")
        assert rc == 0

    def test_malformed_json(self):
        rc, _, _ = _run("not json at all {{{")
        assert rc == 0

    def test_partial_json(self):
        rc, _, _ = _run('{"hook_event_name": "preToolUse", "tool_na')
        assert rc == 0

    def test_missing_all_fields(self, tmp_path):
        rc, _, _ = _run("{}", {"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(tmp_path)})
        assert rc == 0

    def test_null_bytes_in_input(self, tmp_path):
        """Null bytes in the event payload must not crash."""
        rc, _, _ = _run(
            _make_event(tool_input={"command": "echo \x00 done"}),
            {"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(tmp_path)},
        )
        assert rc == 0

    def test_unwritable_directory(self, tmp_path):
        """Log dir not writable → exit 0, event lost (not blocked)."""
        ro_dir = tmp_path / "readonly"
        ro_dir.mkdir()
        ro_dir.chmod(0o444)
        try:
            rc, _, _ = _run(
                _make_event(),
                {"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(ro_dir)},
            )
            assert rc == 0
        finally:
            ro_dir.chmod(0o755)

    def test_deleted_cwd(self, tmp_path):
        """Agent cwd deleted mid-session → exit 0, cwd logged as 'unknown'."""
        cwd_dir = tmp_path / "will_delete"
        cwd_dir.mkdir()
        # We can't pass a deleted dir as subprocess cwd, so instead
        # test the _cwd_slug fallback by importing and calling directly
        # after deleting the cwd from under us.
        import importlib.util
        spec = importlib.util.spec_from_file_location("tooltrap", TOOLTRAP)
        mod = importlib.util.module_from_spec(spec)
        old_cwd = os.getcwd()
        os.chdir(str(cwd_dir))
        cwd_dir.rmdir()
        try:
            spec.loader.exec_module(mod)
            assert mod._cwd_slug() == "unknown"
        finally:
            os.chdir(old_cwd)

    def test_very_large_stdin(self, tmp_path):
        """STDIN > 2MB → truncated, invalid JSON, exit 0."""
        big = '{"hook_event_name":"preToolUse","tool_input":{"data":"' + "x" * 3_000_000 + '"}}'
        rc, _, _ = _run(big, {"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(tmp_path)})
        assert rc == 0


class TestKillSwitch:
    """NEPTUNE_MEMORY_TOOLTRAP=0/false/no/off disables the hook."""

    @pytest.mark.parametrize("value", ["0", "false", "no", "off"])
    def test_kill_switch_values(self, tmp_path, value):
        rc, _, _ = _run(
            _make_event(),
            {"NEPTUNE_MEMORY_TOOLTRAP": value,
             "NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(tmp_path)},
        )
        assert rc == 0
        # No files should be written
        assert list(tmp_path.rglob("*.jsonl")) == []

    def test_enabled_by_default(self, tmp_path):
        """Without the kill switch, events are logged."""
        rc, _, _ = _run(
            _make_event(),
            {"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(tmp_path)},
        )
        assert rc == 0
        assert len(list(tmp_path.rglob("*.jsonl"))) > 0


class TestEventLogging:
    """Verify events are logged correctly."""

    def test_pre_tool_event_fields(self, tmp_path):
        rc, _, _ = _run(
            _make_event("preToolUse", tool="shell",
                        tool_input={"command": "git status"}),
            {"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(tmp_path)},
        )
        assert rc == 0
        files = list(tmp_path.rglob("*.jsonl"))
        assert len(files) == 1
        entry = json.loads(files[0].read_text().strip())
        assert entry["event"] == "preToolUse"
        assert entry["tool"] == "shell"
        assert entry["input"] == {"command": "git status"}
        assert "output" not in entry  # preToolUse has no output
        assert "ts" in entry
        assert "session" in entry
        assert "cwd" in entry

    def test_post_tool_captures_output(self, tmp_path):
        rc, _, _ = _run(
            _make_event("postToolUse", tool="@neptune-memory/GraphQuery",
                        tool_input={"cypher": "MATCH (n) RETURN n"},
                        tool_response={"results": [{"n": "test"}]}),
            {"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(tmp_path)},
        )
        assert rc == 0
        files = list(tmp_path.rglob("*.jsonl"))
        entry = json.loads(files[0].read_text().strip())
        assert entry["event"] == "postToolUse"
        assert entry["output"] == {"results": [{"n": "test"}]}

    def test_timestamp_is_millis(self, tmp_path):
        before = int(time.time() * 1000)
        _run(_make_event(), {"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(tmp_path)})
        after = int(time.time() * 1000)
        files = list(tmp_path.rglob("*.jsonl"))
        entry = json.loads(files[0].read_text().strip())
        assert before <= entry["ts"] <= after

    def test_multiple_events_append(self, tmp_path):
        env = {"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(tmp_path)}
        _run(_make_event("preToolUse"), env)
        _run(_make_event("postToolUse"), env)
        _run(_make_event("preToolUse", tool="read"), env)
        files = list(tmp_path.rglob("*.jsonl"))
        assert len(files) == 1  # same session → same file
        lines = files[0].read_text().strip().split("\n")
        assert len(lines) == 3

    def test_different_sessions_separate_files(self, tmp_path):
        env = {"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(tmp_path)}
        _run(_make_event(session_id="session-aaa"), env)
        _run(_make_event(session_id="session-bbb"), env)
        files = list(tmp_path.rglob("*.jsonl"))
        assert len(files) == 2


class TestFilePermissions:
    """Verify security properties of the log files."""

    def test_log_file_owner_only(self, tmp_path):
        _run(_make_event(), {"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(tmp_path)})
        files = list(tmp_path.rglob("*.jsonl"))
        assert len(files) == 1
        mode = files[0].stat().st_mode
        assert mode & 0o077 == 0, f"File is group/world accessible: {oct(mode)}"

    def test_log_dir_owner_only(self, tmp_path):
        _run(_make_event(), {"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(tmp_path)})
        # Check the date directory (deepest created dir)
        dirs = [d for d in tmp_path.rglob("*") if d.is_dir()]
        for d in dirs:
            mode = d.stat().st_mode
            assert mode & 0o077 == 0, f"Dir {d} is group/world accessible: {oct(mode)}"

    @pytest.mark.skipif(os.getuid() == 0, reason="root ignores O_NOFOLLOW")
    def test_symlink_rejected(self, tmp_path):
        """Symlink log file target → OSError, event lost, exit 0."""
        env = {"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(tmp_path)}
        # First call creates the file normally
        _run(_make_event(session_id="sym-test"), env)
        files = list(tmp_path.rglob("*.jsonl"))
        assert len(files) == 1
        real_path = files[0]
        # Replace with symlink
        target = tmp_path / "evil-target"
        target.write_text("evil\n")
        real_path.unlink()
        real_path.symlink_to(target)
        # Second call should fail to write (O_NOFOLLOW) but still exit 0
        rc, _, _ = _run(_make_event(session_id="sym-test"), env)
        assert rc == 0
        # evil-target should NOT have JSONL appended
        assert "evil" in target.read_text()
        assert "preToolUse" not in target.read_text()


class TestDirectoryStructure:
    """Verify the log directory follows the audit.py convention."""

    def test_directory_structure(self, tmp_path):
        _run(
            _make_event(),
            {"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(tmp_path),
             "NEPTUNE_GRAPH_ID": "g-mytest",
             "NEPTUNE_MEMORY_USER_LOGIN": "alice"},
        )
        # Should be: tmp_path/g-mytest/alice/{hostname}/{date}/*.jsonl
        files = list(tmp_path.rglob("*.jsonl"))
        assert len(files) == 1
        parts = files[0].relative_to(tmp_path).parts
        assert parts[0] == "g-mytest"
        assert parts[1] == "alice"
        assert parts[2] == platform.node().split(".")[0][:64]
        assert re.match(r"\d{4}-\d{2}-\d{2}", parts[3])


class TestNeptuneMemorySession:
    """USI 4a / HookPipeline H1: the file is keyed by the NM session only."""

    def test_kiro_session_id_is_ignored(self, tmp_path):
        from neptune_memory.session_identity import write_session_file
        run = tmp_path / "run"
        run.mkdir()
        write_session_file(run, "session/s-5e5510123456")
        ev = tmp_path / "ev"
        env = {"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(ev)}
        _run(_make_event(session_id="kiro-uuid-1"), env, cwd=str(run))
        _run(_make_event(session_id="kiro-uuid-2"), env, cwd=str(run))
        files = list(ev.rglob("*.jsonl"))
        assert len(files) == 1 and files[0].name.endswith("_s-5e5510123456.jsonl")
        for line in files[0].read_text().splitlines():
            assert json.loads(line)["session"] == "s-5e5510123456"

    def test_stray_env_var_is_ignored(self, tmp_path):
        """a legacy NEPTUNE_MEMORY_SESSION_ID never supplies a
        session; with no state file in cwd nothing is written."""
        ev = tmp_path / "ev"
        rc, _, err = _run(json.dumps({"hook_event_name": "preToolUse", "tool_name": "x"}),
                          {"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(ev),
                           "NEPTUNE_MEMORY_SESSION_ID": "session/s-e0e000000004"},
                          cwd=str(tmp_path))
        assert rc == 0 and not list(ev.rglob("*.jsonl")), err

    def test_state_file_fallback(self, tmp_path):
        run = tmp_path / "run"
        (run / "neptune-memory-state").mkdir(parents=True)
        (run / "neptune-memory-state" / "session-id").write_text("session/s-d15c0001")
        ev = tmp_path / "ev"
        _run(json.dumps({"hook_event_name": "preToolUse", "tool_name": "x"}),
             {"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(ev)}, cwd=str(run))
        files = list(ev.rglob("*.jsonl"))
        assert len(files) == 1 and files[0].name.endswith("_s-d15c0001.jsonl")

    def test_no_nm_session_writes_nothing(self, tmp_path):
        ev = tmp_path / "ev"
        rc, _, err = _run(json.dumps({"hook_event_name": "preToolUse", "session_id": "",
                                      "tool_name": "x"}),
                          {"NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(ev)}, cwd=str(tmp_path))
        assert rc == 0 and not list(ev.rglob("*.jsonl"))
        # Silent: tooltrap runs on every tool call and its stderr reaches the
        # model; the stop hook reports the missing session once per turn.
        assert err == "", err
