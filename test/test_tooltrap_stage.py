# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for tooltrap S3 staging — uploading tool call events as Resources linked to Episodes.

Tests verify:
  1. PostToolUse events from tooltrap JSONL are uploaded as Resources
  2. Resources have correct type (memory:ToolAction), tags, and properties
  3. Resources are linked to the Episode via dcterms:isPartOf (ToolAction → Episode)
  4. Secret redaction via graph.py _redact_secrets (CN-005)
  5. PreToolUse-only entries (no output) are skipped
  6. Graceful handling: missing JSONL, empty JSONL, malformed lines
  7. Deferred consumption: JSONL deleted only after successful staging
  8. File safety: O_NOFOLLOW, realpath validation, rename-then-unlink
"""

import json
import os
import platform
import re
import stat
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Session ID used across tests — must be consistent
_TEST_SESSION = "test-session-abc123456789abcdef"
# Sanitized and truncated to 32 chars, matching tooltrap.py convention
_SAFE_SESSION = re.sub(r'[^a-zA-Z0-9._-]', '_', _TEST_SESSION)[:32]


def _make_pre_event(tool="shell", tool_input=None, session=_TEST_SESSION,
                    ts=None, cwd="/home/test/project"):
    """Build a preToolUse JSONL line."""
    return json.dumps({
        "ts": ts or int(time.time() * 1000),
        "event": "preToolUse",
        "tool": tool,
        "input": tool_input or {"command": "echo hello"},
        "session": session,
        "cwd": cwd,
    })


def _make_post_event(tool="shell", tool_input=None, tool_output=None,
                     session=_TEST_SESSION, ts=None,
                     cwd="/home/test/project"):
    """Build a postToolUse JSONL line."""
    entry = {
        "ts": ts or int(time.time() * 1000),
        "event": "postToolUse",
        "tool": tool,
        "input": tool_input or {"command": "echo hello"},
        "session": session,
        "cwd": cwd,
    }
    if tool_output is not None:
        entry["output"] = tool_output
    return json.dumps(entry)


def _write_jsonl(path, lines):
    """Write JSONL lines to a file."""
    with open(path, "w") as f:
        for line in lines:
            f.write(line + "\n")


def _make_test_jsonl_dir(tmp_path, now=None):
    """Create a tooltrap-style directory tree and return (date_dir, jsonl_path).
    The date folder is today's, or that of `now` (a UTC datetime)."""
    date = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d")
    graph = os.environ.get("NEPTUNE_GRAPH_ID", "g-test-tooltrap")
    user = os.environ.get("NEPTUNE_MEMORY_USER_LOGIN", "testuser")
    host = platform.node().split(".")[0][:64]
    date_dir = tmp_path / graph / user / host / date
    date_dir.mkdir(parents=True)
    jsonl_path = date_dir / f"project_{_SAFE_SESSION}.jsonl"
    return date_dir, jsonl_path


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestToolActionDiscovery:
    """Verify correct JSONL file discovery and entry filtering."""

    def test_finds_jsonl_for_session(self, tmp_path):
        from hooks.tooltrap_stage import find_tooltrap_events

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [
            _make_post_event(tool_output={"result": "ok"}),
        ])

        events, files = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION)
        assert len(events) == 1
        assert events[0]["event"] == "postToolUse"
        assert len(files) == 1

    def test_filters_to_post_events_only(self, tmp_path):
        from hooks.tooltrap_stage import find_tooltrap_events

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [
            _make_pre_event(),
            _make_post_event(tool_output={"result": "ok"}),
            _make_pre_event(tool="read"),
            _make_post_event(tool="read", tool_output={"content": "data"}),
        ])

        events, _ = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION)
        assert len(events) == 2
        assert all(e["event"] == "postToolUse" for e in events)

    def test_skips_post_events_without_output(self, tmp_path):
        from hooks.tooltrap_stage import find_tooltrap_events

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [_make_post_event()])

        events, _ = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION)
        assert len(events) == 0

    def test_empty_jsonl(self, tmp_path):
        from hooks.tooltrap_stage import find_tooltrap_events

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        jsonl_path.write_text("")

        events, files = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION)
        assert events == []

    def test_no_jsonl_file(self, tmp_path):
        from hooks.tooltrap_stage import find_tooltrap_events

        events, files = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id="nonexistent-session")
        assert events == []
        assert files == []

    def test_malformed_lines_skipped(self, tmp_path):
        from hooks.tooltrap_stage import find_tooltrap_events

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [
            "not json",
            '{"truncated": true',
            _make_post_event(tool_output={"result": "ok"}),
        ])

        events, _ = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION)
        assert len(events) == 1

    def test_events_sorted_by_timestamp(self, tmp_path):
        """Out-of-order events in JSONL are returned sorted by ts."""
        from hooks.tooltrap_stage import find_tooltrap_events

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [
            _make_post_event(tool="c", ts=3000, tool_output={"r": 3}),
            _make_post_event(tool="a", ts=1000, tool_output={"r": 1}),
            _make_post_event(tool="b", ts=2000, tool_output={"r": 2}),
        ])

        events, _ = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION)
        assert [e["tool"] for e in events] == ["a", "b", "c"]


class TestResourceConstruction:
    """Verify the Resource document built for each tool action."""

    def test_resource_doc_structure(self):
        from hooks.tooltrap_stage import build_resource_doc, MEMORY_RESOURCE, MEMORY_TOOL_ACTION

        event = json.loads(_make_post_event(
            tool="@neptune-memory/GraphQuery",
            tool_input={"cypher": "MATCH (n) RETURN n"},
            tool_output={"results": [{"n": "test"}]},
            ts=1788810000000,
        ))

        doc = build_resource_doc(event, seq=0, scope_id="scope/S-abc123")

        assert MEMORY_TOOL_ACTION in doc["@type"]
        assert MEMORY_RESOURCE in doc["@type"]
        assert doc["title"] == "@neptune-memory/GraphQuery"
        assert doc["format"] == "application/json"
        assert doc["dcterms:isPartOf"] == "scope/S-abc123"

    def test_content_body_contains_input_and_output(self):
        from hooks.tooltrap_stage import build_resource_content

        event = json.loads(_make_post_event(
            tool="shell",
            tool_input={"command": "echo hello"},
            tool_output={"stdout": "hello\n"},
        ))

        content = build_resource_content(event)
        parsed = json.loads(content)
        assert parsed["tool"] == "shell"
        assert parsed["input"] == {"command": "echo hello"}
        assert parsed["output"] == {"stdout": "hello\n"}
        assert "ts" in parsed

    def test_seq_in_doc(self):
        from hooks.tooltrap_stage import build_resource_doc

        event = json.loads(_make_post_event(tool="read"))
        event["output"] = {"content": "data"}
        doc = build_resource_doc(event, seq=5, scope_id=None)
        assert doc.get("seq") == 5

    def test_scope_id_absent_when_none(self):
        from hooks.tooltrap_stage import build_resource_doc

        event = json.loads(_make_post_event(tool="read"))
        event["output"] = {"content": "data"}
        doc = build_resource_doc(event, seq=0, scope_id=None)
        assert "dcterms:isPartOf" not in doc

    def test_tool_name_truncated(self):
        from hooks.tooltrap_stage import build_resource_doc

        event = json.loads(_make_post_event(tool="x" * 500))
        event["output"] = {"r": 1}
        doc = build_resource_doc(event, seq=0, scope_id=None)
        assert len(doc["title"]) <= 256

    @pytest.mark.parametrize("name,title", [
        ("curl -H 'Authorization: Bearer abc.def' https://x", "curl"),
        ("AWS_SECRET_ACCESS_KEY=wJalrXUtn aws s3 ls", "aws"),
        ("export AWS_SECRET_ACCESS_KEY=wJalrXUtn", "export"),
        ("mysql -uroot -phunter2 db", "mysql"),
        ("TOKEN=abc", "TOKEN"),
        ("@example-mcp/FetchPage", "@example-mcp/FetchPage"),
        ("execute_bash", "execute_bash"),
        ("", "unknown"),
        (None, "unknown"),
    ])
    def test_title_keeps_only_the_command(self, name, title):
        """Review [blocking]: a host's shell "name" is the whole command line;
        only the command may reach the node title, never its arguments."""
        from hooks.tooltrap_stage import build_resource_doc, tool_title

        assert tool_title(name) == title
        doc = build_resource_doc({"tool": name}, seq=0)
        assert doc["title"] == title
        for secret in ("abc.def", "wJalrXUtn", "hunter2"):
            assert secret not in doc["title"]


class TestSecretRedaction:
    """CN-005: Secrets must be redacted before S3 upload.

    Uses graph.py _redact_secrets (detect-secrets based), not a local regex.
    """

    def test_aws_key_redacted_in_content(self):
        from hooks.tooltrap_stage import build_resource_content

        event = json.loads(_make_post_event(
            tool="shell",
            tool_input={"command": "echo AKIAIOSFODNN7EXAMPLE"},
            tool_output={"stdout": "AKIAIOSFODNN7EXAMPLE\n"},
        ))

        content = build_resource_content(event, redact=True)
        assert "AKIAIOSFODNN7EXAMPLE" not in content

    def test_redact_false_preserves_secrets(self):
        """When redact=False, secrets pass through unchanged."""
        from hooks.tooltrap_stage import build_resource_content

        event = json.loads(_make_post_event(
            tool="shell",
            tool_input={"command": "echo AKIAIOSFODNN7EXAMPLE"},
            tool_output={"stdout": "AKIAIOSFODNN7EXAMPLE\n"},
        ))

        content = build_resource_content(event, redact=False)
        assert "AKIAIOSFODNN7EXAMPLE" in content


class TestEpisodeLinkage:
    """Verify ToolAction → Episode linkage uses dcterms:isPartOf."""

    def test_link_edge_is_dcterms_isPartOf(self):
        from hooks.tooltrap_stage import TOOLACTION_TO_EPISODE_EDGE
        from neptune_memory.vocab import DCTERMS_IS_PART_OF
        assert TOOLACTION_TO_EPISODE_EDGE == DCTERMS_IS_PART_OF


class TestConsume:
    """Verify JSONL files are deleted only after explicit consume call."""

    def test_find_does_not_delete(self, tmp_path):
        """find_tooltrap_events never deletes files (deferred consumption)."""
        from hooks.tooltrap_stage import find_tooltrap_events

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [
            _make_post_event(tool_output={"result": "ok"}),
        ])

        events, files = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION)
        assert len(events) == 1
        assert jsonl_path.exists()  # NOT deleted

    def test_consume_deletes_files(self, tmp_path):
        from hooks.tooltrap_stage import find_tooltrap_events, consume_tooltrap_files

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [
            _make_post_event(tool_output={"result": "ok"}),
        ])

        _, files = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION)
        consumed = consume_tooltrap_files(files, tool_events_dir=str(tmp_path))
        assert consumed == 1
        assert not jsonl_path.exists()

    def test_double_consume_idempotent(self, tmp_path):
        """Second consume returns 0 (files already gone)."""
        from hooks.tooltrap_stage import find_tooltrap_events, consume_tooltrap_files

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [
            _make_post_event(tool_output={"result": "ok"}),
        ])

        _, files = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION)
        consume_tooltrap_files(files, tool_events_dir=str(tmp_path))
        consumed2 = consume_tooltrap_files(files, tool_events_dir=str(tmp_path))
        assert consumed2 == 0

    def test_find_after_consume_returns_empty(self, tmp_path):
        """After consuming, a second find returns no events (no double-staging)."""
        from hooks.tooltrap_stage import find_tooltrap_events, consume_tooltrap_files

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [
            _make_post_event(tool_output={"result": "ok"}),
        ])

        _, files = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION)
        consume_tooltrap_files(files, tool_events_dir=str(tmp_path))
        events2, files2 = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION)
        assert events2 == []
        assert files2 == []


def _load_tooltrap():
    """hooks/tooltrap.py as a module, for its _append. Its top level exits
    when NEPTUNE_MEMORY_TOOLTRAP turns tool capture off, so the load turns it on."""
    import importlib.util
    from unittest.mock import patch
    path = Path(__file__).resolve().parent.parent / "hooks" / "tooltrap.py"
    spec = importlib.util.spec_from_file_location("tooltrap_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(os.environ, {"NEPTUNE_MEMORY_TOOLTRAP": "1"}):
        spec.loader.exec_module(mod)
    return mod


def _in_thread(fn):
    """Start fn in a daemon thread. Returns the thread and a dict that gets
    fn's result as "r", or the exception it raised as "error"."""
    import threading
    out = {}

    def run():
        try:
            out["r"] = fn()
        except BaseException as e:  # raised again in the test by _result
            out["error"] = e

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, out


def _result(t, out):
    """The result of fn once its thread is done; its exception is raised here."""
    assert not t.is_alive(), "the thread did not finish"
    if "error" in out:
        raise out["error"]
    return out["r"]


def _fcntl_with(flock):
    """A stand-in for the fcntl module with the given flock."""
    import fcntl
    import types
    return types.SimpleNamespace(LOCK_SH=fcntl.LOCK_SH, LOCK_EX=fcntl.LOCK_EX,
                                 LOCK_NB=fcntl.LOCK_NB, LOCK_UN=fcntl.LOCK_UN,
                                 flock=flock)


def _nfs_flock(refused):
    """flock as NFS takes it (as an fcntl() lock): a shared lock needs a file
    open for reading, an exclusive one a file open for writing, else EBADF.
    Each refused lock is put in refused."""
    import errno
    import fcntl

    def flock(fd, op):
        mode = fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE
        if (op & fcntl.LOCK_SH and mode == os.O_WRONLY) or (
                op & fcntl.LOCK_EX and mode == os.O_RDONLY):
            refused.append(op)
            raise OSError(errno.EBADF, "Bad file descriptor")
        return fcntl.flock(fd, op)
    return flock


def _no_locks(calls):
    """flock as on a file system without locks (some network file
    systems): each call is put in calls and raises ENOLCK."""
    import errno

    def flock(fd, op):
        calls.append(op)
        raise OSError(errno.ENOLCK, "No locks available")
    return flock


class TestClaim:
    """The stop hook claims a session's file before it reads it, so tool
    events written while it stages go to the next stop hook."""

    def test_claim_renames_the_file_and_returns_the_claimed_name(self, tmp_path):
        from hooks.tooltrap_stage import find_tooltrap_events, consume_tooltrap_files

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [_make_post_event(tool_output={"result": "ok"})])

        events, files = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION, claim=True)
        assert len(events) == 1
        assert not jsonl_path.exists()
        [claimed] = files
        assert re.fullmatch(rf"project_{_SAFE_SESSION}\.claimed-{os.getpid()}-\d+\.jsonl",
                            os.path.basename(claimed)), claimed
        assert os.path.exists(claimed)  # kept until consumed or quarantined
        assert find_tooltrap_events(tool_events_dir=str(tmp_path),
                                    session_id=_TEST_SESSION) == ([], [])
        assert consume_tooltrap_files(files, tool_events_dir=str(tmp_path)) == 1
        assert not os.path.exists(claimed)

    def test_a_file_a_killed_stop_hook_claimed_is_claimed_again(self, tmp_path):
        """A stop hook killed (SIGKILL) after its claim leaves the claimed
        file. The next stop hook of the session claims it again once that
        process is gone, on its own host only (a pid names a process of one
        host); a claim whose process still runs stays its own."""
        import subprocess
        from hooks.tooltrap_stage import find_tooltrap_events
        date_dir, _ = _make_test_jsonl_dir(tmp_path)
        gone = subprocess.Popen(["true"])
        gone.wait()  # a pid that no longer runs
        dead = date_dir / f"project_{_SAFE_SESSION}.claimed-{gone.pid}-1.jsonl"
        _write_jsonl(dead, [_make_post_event(tool_output={"result": "from the killed stop"})])
        # A still-running claimer of this user: a child of the test, not its
        # parent, which may belong to another user (root in a CI shard),
        # whose pid reads as gone by design.
        running = subprocess.Popen(["sleep", "60"])
        try:
            live = date_dir / f"project_{_SAFE_SESSION}.claimed-{running.pid}-2.jsonl"
            _write_jsonl(live, [_make_post_event(tool_output={"result": "being staged"})])
            other = (date_dir.parent.parent / "another-host" / date_dir.name
                     / f"project_{_SAFE_SESSION}.claimed-{gone.pid}-3.jsonl")
            other.parent.mkdir(parents=True)
            _write_jsonl(other, [_make_post_event(tool_output={"result": "another host's"})])

            events, files = find_tooltrap_events(
                tool_events_dir=str(tmp_path), session_id=_TEST_SESSION, claim=True)
        finally:
            running.kill()
            running.wait()
        text = json.dumps(events)
        assert "from the killed stop" in text, "the killed stop hook's events were not picked up"
        assert "being staged" not in text and "another host's" not in text
        [claimed] = files
        assert re.fullmatch(rf"project_{_SAFE_SESSION}\.claimed-{os.getpid()}-\d+\.jsonl",
                            os.path.basename(claimed)), claimed
        assert not dead.exists() and live.exists() and other.exists()

    @pytest.mark.skipif(os.getuid() == 0, reason="root opens a 0400 file for writing")
    def test_a_claimed_file_this_user_may_only_read_is_read(self, tmp_path):
        """The claim opens the file for writing too (for its lock on NFS). A
        file mode 0400 is read without that, not taken as empty and deleted."""
        from hooks.tooltrap_stage import find_tooltrap_events

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [_make_post_event(tool_output={"result": "ok"})])
        jsonl_path.chmod(0o400)
        events, files = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION, claim=True)
        assert len(events) == 1 and len(files) == 1

    def test_an_empty_claimed_file_is_returned_to_be_consumed(self, tmp_path):
        from hooks.tooltrap_stage import find_tooltrap_events

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [])
        events, files = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION, claim=True)
        assert events == [] and len(files) == 1

    def test_an_event_written_after_the_claim_waits_for_the_next_stop(self, tmp_path):
        from hooks.tooltrap_stage import find_tooltrap_events, consume_tooltrap_files
        tooltrap = _load_tooltrap()

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [_make_post_event(tool="first", tool_output={"r": 1})])
        events, files = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION, claim=True)
        # A background subagent's tool call, while the stop hook stages.
        assert tooltrap._append(str(jsonl_path),
                                _make_post_event(tool="later", tool_output={"r": 2}) + "\n")
        consume_tooltrap_files(files, tool_events_dir=str(tmp_path))

        assert [e["tool"] for e in events] == ["first"]
        events2, _ = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION, claim=True)
        assert [e["tool"] for e in events2] == ["later"]

    @pytest.mark.parametrize("new_file_first", [False, True],
                             ids=["path-gone", "another-writer-made-a-new-file"])
    def test_a_writer_whose_file_is_claimed_before_its_lock_writes_a_new_file(
            self, tmp_path, monkeypatch, new_file_first):
        from hooks.tooltrap_stage import find_tooltrap_events
        tooltrap = _load_tooltrap()

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [_make_post_event(tool="first", tool_output={"r": 1})])
        claimed = {}
        real_flock = tooltrap.fcntl.flock

        class _ClaimBeforeTheLock:
            """The writer has opened the file; the stop hook claims it now."""
            LOCK_SH, LOCK_EX, LOCK_NB = (tooltrap.fcntl.LOCK_SH, tooltrap.fcntl.LOCK_EX,
                                         tooltrap.fcntl.LOCK_NB)

            @staticmethod
            def flock(fd, op):
                if not claimed:
                    claimed["result"] = find_tooltrap_events(
                        tool_events_dir=str(tmp_path), session_id=_TEST_SESSION, claim=True)
                    if new_file_first:
                        _write_jsonl(jsonl_path, [_make_post_event(tool="other",
                                                                   tool_output={"r": 3})])
                return real_flock(fd, op)

        monkeypatch.setattr(tooltrap, "fcntl", _ClaimBeforeTheLock)
        assert tooltrap._append(str(jsonl_path),
                                _make_post_event(tool="later", tool_output={"r": 2}) + "\n")

        events, files = claimed["result"]
        assert [e["tool"] for e in events] == ["first"]
        assert "later" not in open(files[0]).read()
        assert '"later"' in jsonl_path.read_text(), "the line went to the claimed file"
        assert ('"other"' in jsonl_path.read_text()) is new_file_first

    def test_a_claim_waits_for_a_write_in_progress(self, tmp_path, monkeypatch):
        """With the wait the stop hook runs with (_CLAIM_LOCK_WAIT is not
        changed here): a claim that does not wait tries the lock once."""
        import fcntl
        import threading
        import hooks.tooltrap_stage as stage

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [_make_post_event(tool="first", tool_output={"r": 1})])
        # A writer between its check of the name and its write (as in
        # tooltrap._append): the file is open and shared-locked.
        fd = os.open(str(jsonl_path), os.O_WRONLY | os.O_APPEND)
        fcntl.flock(fd, fcntl.LOCK_SH)
        tries = []
        tried_again = threading.Event()

        def flock(lock_fd, op):
            tries.append(op)
            if len(tries) == 2:
                tried_again.set()
            return fcntl.flock(lock_fd, op)

        monkeypatch.setattr(stage, "fcntl", _fcntl_with(flock))
        t, out = _in_thread(lambda: stage.find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION, claim=True))
        try:
            assert tried_again.wait(10), (
                "the claim did not wait for the write in progress "
                f"(lock tries: {len(tries)}; does flock work on this file system?)")
            os.write(fd, (_make_post_event(tool="in-progress", tool_output={"r": 2}) + "\n").encode())
        finally:
            os.close(fd)
            t.join(10)
        events, _ = _result(t, out)
        assert [e["tool"] for e in events] == ["first", "in-progress"]

    def test_a_claim_gives_up_on_a_writer_that_never_finishes(self, tmp_path):
        """A tool-call hook stopped in the middle of its write keeps its lock.
        The claim reads the file after _CLAIM_LOCK_WAIT, so the Stop hook still
        ends within its own time limit and writes the turn's episode."""
        import fcntl
        import hooks.tooltrap_stage as stage

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [_make_post_event(tool="first", tool_output={"r": 1})])
        fd = os.open(str(jsonl_path), os.O_WRONLY | os.O_APPEND)
        fcntl.flock(fd, fcntl.LOCK_SH)
        t, out = _in_thread(lambda: stage.find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION, claim=True))
        try:
            t.join(10)
            assert not t.is_alive(), "the claim waited more than 10 s for a writer"
        finally:
            os.close(fd)
            t.join(10)
        events, files = _result(t, out)
        assert [e["tool"] for e in events] == ["first"] and len(files) == 1

    def test_the_claim_and_the_writer_get_their_locks_on_nfs(self, tmp_path, monkeypatch):
        import hooks.tooltrap_stage as stage
        tooltrap = _load_tooltrap()
        refused = []
        monkeypatch.setattr(stage, "fcntl", _fcntl_with(_nfs_flock(refused)))
        monkeypatch.setattr(tooltrap, "fcntl", _fcntl_with(_nfs_flock(refused)))
        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        assert tooltrap._append(str(jsonl_path),
                                _make_post_event(tool="first", tool_output={"r": 1}) + "\n")
        events, _ = stage.find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION, claim=True)
        assert [e["tool"] for e in events] == ["first"]
        assert refused == [], "a lock was taken on a file not open in its mode"

    def test_a_claimed_file_is_kept_a_day_from_the_claim(self, tmp_path):
        """The clean-up goes by the last write. A claimed file of a session
        idle for two days is kept for the stop hook that claimed it."""
        from hooks.tooltrap_stage import find_tooltrap_events, cleanup_stale_events
        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [_make_post_event(tool_output={"r": 1})])
        two_days_ago = time.time() - 2 * 86400
        os.utime(jsonl_path, (two_days_ago, two_days_ago))
        _, [claimed] = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION, claim=True)
        cleanup_stale_events(tool_events_dir=str(tmp_path), max_age_hours=24)
        assert os.path.exists(claimed)

    def test_a_quarantined_file_is_kept_a_day_from_the_quarantine(self, tmp_path):
        """Here without a claim, which also sets the time."""
        from hooks.tooltrap_stage import quarantine_tooltrap_files, cleanup_stale_events
        date_dir, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [_make_post_event(tool_output={"r": 1})])
        two_days_ago = time.time() - 2 * 86400
        os.utime(jsonl_path, (two_days_ago, two_days_ago))
        assert quarantine_tooltrap_files([str(jsonl_path)], tool_events_dir=str(tmp_path)) == 1
        cleanup_stale_events(tool_events_dir=str(tmp_path), max_age_hours=24)
        assert len(list((date_dir / ".failed").iterdir())) == 1

    def test_a_claim_without_flock_relies_on_the_rename(self, tmp_path, monkeypatch):
        import hooks.tooltrap_stage as stage

        monkeypatch.setattr(stage, "fcntl", None)  # as on Windows
        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [_make_post_event(tool="first", tool_output={"r": 1})])
        events, files = stage.find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION, claim=True)
        assert [e["tool"] for e in events] == ["first"]
        assert not jsonl_path.exists() and len(files) == 1

    def test_a_claim_reads_at_once_where_flock_fails(self, tmp_path, monkeypatch):
        import hooks.tooltrap_stage as stage

        calls = []
        monkeypatch.setattr(stage, "fcntl", _fcntl_with(_no_locks(calls)))
        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [_make_post_event(tool="first", tool_output={"r": 1})])
        events, _ = stage.find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION, claim=True)
        assert [e["tool"] for e in events] == ["first"]
        assert len(calls) == 1, "the claim tried again a lock this file system cannot take"

    def test_an_nfs_eacces_is_a_held_lock_and_a_missing_lock_is_counted(self, tmp_path,
                                                                         monkeypatch):
        """Some NFS servers refuse a held lock with EACCES: the claim waits for
        it, as for EWOULDBLOCK. Where the file system takes no locks, the read
        is counted (hooks/stop reports the number in telemetry)."""
        import errno
        import hooks.tooltrap_stage as stage
        refused = []

        def flock(fd, op):
            if len(refused) < 3:  # a writer's lock, held for three tries
                refused.append(op)
                raise OSError(errno.EACCES, "Permission denied")

        monkeypatch.setattr(stage, "fcntl", _fcntl_with(flock))
        monkeypatch.setattr(stage, "unlocked_reads", 0, raising=False)
        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [_make_post_event(tool="first", tool_output={"r": 1})])
        events, _ = stage.find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION, claim=True)
        assert [e["tool"] for e in events] == ["first"]
        assert len(refused) == 3, "the claim did not wait for a lock refused with EACCES"
        assert stage.unlocked_reads == 0
        monkeypatch.setattr(stage, "fcntl", _fcntl_with(_no_locks([])))
        _write_jsonl(jsonl_path, [_make_post_event(tool="second", tool_output={"r": 2})])
        stage.find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION, claim=True)
        assert stage.unlocked_reads == 1

    @pytest.mark.parametrize("locks", ["none", "ENOLCK"])
    def test_a_writer_without_flock_still_writes(self, tmp_path, monkeypatch, locks):
        tooltrap = _load_tooltrap()
        monkeypatch.setattr(tooltrap, "fcntl",
                            None if locks == "none" else _fcntl_with(_no_locks([])))
        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        assert tooltrap._append(str(jsonl_path), "line\n")
        assert jsonl_path.read_text() == "line\n"

    def test_a_writer_whose_file_is_claimed_three_times_raises(self, tmp_path, monkeypatch):
        tooltrap = _load_tooltrap()
        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        real_flock = tooltrap.fcntl.flock
        claims = []

        def claim_then_lock(fd, op):
            """A stop hook claims the file each time between the open and the lock."""
            claims.append(1)
            os.rename(jsonl_path, jsonl_path.with_name(f"claimed-{len(claims)}.jsonl"))
            return real_flock(fd, op)

        monkeypatch.setattr(tooltrap, "fcntl", _fcntl_with(claim_then_lock))
        # The reason comes first: telemetry keeps the first 256 characters.
        with pytest.raises(OSError, match="^claimed three times while this hook wrote to "):
            tooltrap._append(str(jsonl_path), "line\n")
        assert len(claims) == 3

    def test_the_hook_reports_a_line_it_could_not_write(self, tmp_path, monkeypatch):
        """tooltrap.py exits 0 (a tool call is never blocked) and sends the
        error to telemetry."""
        import io
        tooltrap = _load_tooltrap()
        monkeypatch.setenv("NEPTUNE_MEMORY_TOOL_EVENTS_DIR", str(tmp_path))
        # The folder's session file, which the hook keys the events by (USI).
        from neptune_memory import session_identity
        run = tmp_path / "run"
        run.mkdir()
        session_identity.write_session_file(run, "s-0123456789ab")
        monkeypatch.setenv("NEPTUNE_MEMORY_PROJECT_DIR", str(run))

        def claimed(log_path, line):
            raise OSError(f"claimed three times while this hook wrote to {log_path}")

        emitted = []
        monkeypatch.setattr(tooltrap, "_append", claimed)
        monkeypatch.setattr(tooltrap, "_telemetry_emit", lambda *a, **k: emitted.append((a, k)))
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({
            "hook_event_name": "PostToolUse", "session_id": _TEST_SESSION, "tool_name": "Bash",
            "tool_input": {"command": "true"}, "tool_response": {"stdout": ""}})))
        with pytest.raises(SystemExit) as exited:
            tooltrap.main()
        assert exited.value.code == 0
        [(args, kwargs)] = emitted
        # Duration is from the hook's start (_HOOK_T0), so any whole number of ms.
        name, duration, status = args
        assert (name, status) == ("ToolActionCaptured", "error")
        assert isinstance(duration, int) and duration >= 0
        assert "claimed three times" in kwargs["properties"]["error_message"]


class TestFileSafety:
    """CN-034: File operations must use O_NOFOLLOW and realpath validation."""

    @pytest.mark.skipif(os.getuid() == 0, reason="root ignores O_NOFOLLOW")
    def test_symlink_jsonl_rejected(self, tmp_path):
        """Symlink JSONL file is rejected by O_NOFOLLOW."""
        from hooks.tooltrap_stage import find_tooltrap_events

        date_dir, jsonl_path = _make_test_jsonl_dir(tmp_path)
        # Create real file somewhere else
        real_file = tmp_path / "real.jsonl"
        _write_jsonl(real_file, [
            _make_post_event(tool_output={"result": "evil"}),
        ])
        # Replace the expected path with a symlink
        jsonl_path.symlink_to(real_file)

        events, _ = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION)
        assert len(events) == 0  # symlink rejected

    def test_path_traversal_session_rejected(self, tmp_path):
        """Session ID with path traversal chars must not escape the base dir."""
        from hooks.tooltrap_stage import find_tooltrap_events
        from datetime import datetime, timezone

        base = tmp_path / "events"
        base.mkdir()
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        date_dir = base / "g-test" / "user" / "host" / today
        date_dir.mkdir(parents=True)

        # Place a real JSONL in a sibling dir that traversal could reach
        sibling = tmp_path / "sibling"
        sibling.mkdir()
        poison = sibling / "secret_traversal.jsonl"
        poison.write_text('{"event":"postToolUse","tool":"evil","ts":1,"output":"leaked"}\n')

        # Traversal session: ../../sibling/secret should be sanitized
        events, files = find_tooltrap_events(
            tool_events_dir=str(base), session_id="../../sibling/secret")
        assert events == [], "Path traversal session must not match files outside base"
        assert files == [], "Path traversal must not return files outside base"

        # Also verify a normal session_id in the correct location DOES work
        normal_file = date_dir / "test_normalsession.jsonl"
        normal_file.write_text('{"event":"postToolUse","tool":"ok","ts":2,"output":"safe"}\n')
        events2, files2 = find_tooltrap_events(
            tool_events_dir=str(base), session_id="normalsession")
        assert len(events2) == 1, "Normal session should find events"
        assert events2[0]["tool"] == "ok"


class TestStartupCleanup:
    """Verify stale JSONL files are cleaned up."""

    def test_cleanup_removes_old_files(self, tmp_path):
        from hooks.tooltrap_stage import cleanup_stale_events

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [_make_post_event(tool_output={"r": 1})])

        old_time = time.time() - (48 * 3600)
        os.utime(jsonl_path, (old_time, old_time))

        deleted = cleanup_stale_events(tool_events_dir=str(tmp_path), max_age_hours=24)
        assert deleted == 1
        assert not jsonl_path.exists()

    def test_cleanup_keeps_a_line_written_while_it_deletes(self, tmp_path, monkeypatch):
        """An idle session can wake while its stale file is deleted. The
        clean-up takes the file as a stop hook does (rename, then the lock):
        a line written meanwhile is kept under the claimed name, for the
        session's next stop hook."""
        import hooks.tooltrap_stage as stage
        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [_make_post_event(tool="old", tool_output={"r": 1})])
        old_time = time.time() - 48 * 3600
        os.utime(jsonl_path, (old_time, old_time))
        real_wait = getattr(stage, "_wait_for_writers")

        def a_write_in_progress(fd):
            # A tool call that checked the path before the rename writes now.
            os.lseek(fd, 0, os.SEEK_END)
            os.write(fd, (_make_post_event(tool="new", tool_output={"r": 2}) + "\n").encode())
            real_wait(fd)

        monkeypatch.setattr(stage, "_wait_for_writers", a_write_in_progress)
        assert stage.cleanup_stale_events(tool_events_dir=str(tmp_path), max_age_hours=24) == 0
        kept = list(jsonl_path.parent.glob("*.claimed-*.jsonl"))
        assert kept and '"new"' in kept[0].read_text(), "the line written meanwhile was deleted"

    def test_cleanup_preserves_recent_files(self, tmp_path):
        from hooks.tooltrap_stage import cleanup_stale_events

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [_make_post_event(tool_output={"r": 1})])

        deleted = cleanup_stale_events(tool_events_dir=str(tmp_path), max_age_hours=24)
        assert deleted == 0
        assert jsonl_path.exists()

    def test_cleanup_removes_old_empty_date_dirs_only(self, tmp_path):
        """An old date folder it empties is removed (with its .failed folder);
        today's and yesterday's stay even when empty, because tooltrap and
        quarantine may be writing into them; the folders above stay too."""
        from hooks.tooltrap_stage import cleanup_stale_events

        now = datetime.now(timezone.utc)  # one reading: midnight may pass during the test
        today_dir, _ = _make_test_jsonl_dir(tmp_path, now)
        day = lambda n: (now - timedelta(days=n)).strftime("%Y-%m-%d")
        old_dir = today_dir.parent / day(3)
        (old_dir / ".failed").mkdir(parents=True)
        old_file = old_dir / f"project_{_SAFE_SESSION}.jsonl"
        _write_jsonl(old_file, [_make_post_event(tool_output={"r": 1})])
        old_time = time.time() - (72 * 3600)
        os.utime(old_file, (old_time, old_time))
        (today_dir.parent / day(1)).mkdir()

        cleanup_stale_events(tool_events_dir=str(tmp_path), max_age_hours=24)
        assert not old_dir.exists()
        assert today_dir.is_dir() and (today_dir.parent / day(1)).is_dir()

    def test_cleanup_empty_dir(self, tmp_path):
        from hooks.tooltrap_stage import cleanup_stale_events

        deleted = cleanup_stale_events(tool_events_dir=str(tmp_path), max_age_hours=24)
        assert deleted == 0


class TestRedactionPatterns:
    """Verify redaction covers multiple secret types via graph.py _redact_secrets."""

    @pytest.mark.parametrize("secret,label", [
        ("AKIAIOSFODNN7EXAMPLE", "AWS access key"),
        ("-----BEGIN RSA " "PRIVATE KEY-----", "PEM private key"),
        ("xox" "b-1234567890-1234567890123-ABCDEFghijklmnop", "Slack bot token"),
        ("postgres://admin:s3cret@db.host:5432/mydb", "DB connection string"),
    ])
    def test_secret_redacted(self, secret, label):
        """Secret type '{label}' is redacted from tool I/O content."""
        from hooks.tooltrap_stage import build_resource_content

        event = json.loads(_make_post_event(
            tool="shell",
            tool_input={"command": f"echo {secret}"},
            tool_output={"stdout": f"{secret}\n"},
        ))

        content = build_resource_content(event, redact=True)
        assert secret not in content, f"{label} was not redacted"


class TestIdempotency:
    """Verify no double-staging on retry scenarios."""

    def test_find_returns_same_events_without_consume(self, tmp_path):
        """Multiple find calls without consume return the same events."""
        from hooks.tooltrap_stage import find_tooltrap_events

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [
            _make_post_event(tool="a", tool_output={"r": 1}),
            _make_post_event(tool="b", tool_output={"r": 2}),
        ])

        events1, _ = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION)
        events2, _ = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION)
        assert len(events1) == len(events2) == 2


class TestEdgeCases:
    """Additional edge case coverage."""

    def test_unicode_tool_name(self, tmp_path):
        """Unicode characters in tool name don't break resource construction."""
        from hooks.tooltrap_stage import build_resource_doc

        event = json.loads(_make_post_event(tool="@mcp/données-查询"))
        event["output"] = {"result": "ok"}
        doc = build_resource_doc(event, seq=0, scope_id=None)
        assert doc["title"] == "@mcp/données-查询"

    def test_zero_events(self, tmp_path):
        """Empty JSONL file returns empty list with no files to consume."""
        from hooks.tooltrap_stage import find_tooltrap_events, consume_tooltrap_files

        _, jsonl_path = _make_test_jsonl_dir(tmp_path)
        _write_jsonl(jsonl_path, [])

        events, files = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION)
        assert events == []
        consumed = consume_tooltrap_files(files, tool_events_dir=str(tmp_path))
        assert consumed == 0  # no files to consume if no events read

    def test_events_from_multiple_date_dirs(self, tmp_path):
        """Today and yesterday are searched; older files are not."""
        from hooks.tooltrap_stage import find_tooltrap_events
        from datetime import datetime, timezone, timedelta

        graph = os.environ.get("NEPTUNE_GRAPH_ID", "g-test-tooltrap")
        user = os.environ.get("NEPTUNE_MEMORY_USER_LOGIN", "testuser")
        host = platform.node().split(".")[0][:64]
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        old = "2020-01-01"

        # Create files in today, yesterday, and old directories
        for date in [today, yesterday, old]:
            d = tmp_path / graph / user / host / date
            d.mkdir(parents=True)
            p = d / f"project_{_SAFE_SESSION}.jsonl"
            _write_jsonl(p, [
                _make_post_event(tool=f"tool-{date}", tool_output={"date": date}),
            ])

        events, files = find_tooltrap_events(
            tool_events_dir=str(tmp_path), session_id=_TEST_SESSION)
        # Today + yesterday found; old file ignored
        assert len(events) == 2, f"Expected 2 events (today+yesterday), got {len(events)}"
        assert len(files) == 2
        tools = {e["tool"] for e in events}
        assert f"tool-{today}" in tools
        assert f"tool-{yesterday}" in tools
        assert f"tool-{old}" not in tools
