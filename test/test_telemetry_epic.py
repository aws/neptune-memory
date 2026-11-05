#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the telemetry epic: F1, F2, F4, F6, F7.

Pure unit tests — no graph container, no AWS.  All telemetry output goes to
a temp dir.  Runnable directly (`python test/test_telemetry_epic.py`) or
under pytest.
"""
import io
import json
import os
import sys
import tempfile
import time
from pathlib import Path

# Telemetry/audit/supervisor/worker-metrics paths come from test/_path_guard.py
# (conftest under pytest; installed below when run as a script).  The two
# vars set here are saved and restored after import so nothing leaks into
# other test modules collected in the same pytest process.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _path_guard  # noqa: E402
_path_guard.install()  # no-op under pytest (conftest already did it)

_SAVED_ENV = {k: os.environ.get(k) for k in (
    "NEPTUNE_GRAPH_ID", "NEPTUNE_ANALYTICS_ENDPOINT_URL")}
os.environ.setdefault("NEPTUNE_GRAPH_ID", "local")
# Unreachable local endpoint: nothing here may talk to a graph.
os.environ.setdefault("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:1")

import neptune_memory.telemetry as telemetry  # noqa: E402
import neptune_memory.graph as graph  # noqa: E402
import neptune_memory.server as server  # noqa: E402
try:
    import neptune_memory.web as web  # noqa: E402
except ImportError:  # fastapi is an optional extra
    web = None

for _k, _v in _SAVED_ENV.items():
    if _v is None:
        os.environ.pop(_k, None)
    else:
        os.environ[_k] = _v

try:
    import pytest  # noqa: E402
except ImportError:
    pytest = None


class _Skip(Exception):
    """Raised by tests to signal SKIP in the script runner."""


# ── helpers ──────────────────────────────────────────────────────────────

class _Env:
    """Temporarily set/unset env vars."""
    def __init__(self, **kv):
        self.kv, self.saved = kv, {}

    def __enter__(self):
        for k, v in self.kv.items():
            self.saved[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def __exit__(self, *a):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _capture_emits():
    """Patch telemetry.emit; return the list of captured calls and a restore fn."""
    calls = []
    orig = telemetry.emit

    def fake(name, duration_ms, status, error_type=None, **kw):
        calls.append({"name": name, "status": status, "error_type": error_type,
                      "props": dict(kw.get("properties") or {})})
    telemetry.emit = fake
    return calls, lambda: setattr(telemetry, "emit", orig)


def _wrap(name, response, sig="task_id"):
    """Build a tool fn named `name` returning `response`, wrapped by _telemetry."""
    if sig == "task_id":
        def f(task_id: str = "", echo: bool = False):
            return response
    else:
        def f(title: str = "", echo: bool = False):
            return response
    f.__name__ = name
    f.__qualname__ = name
    return server._telemetry(f)


def _run(name, response, *args, **kwargs):
    calls, restore = _capture_emits()
    try:
        _wrap(name, response if isinstance(response, str) else json.dumps(response))(*args, **kwargs)
    finally:
        restore()
    assert len(calls) == 1, calls
    return calls[0]


# ── F1: classifier, one case per shape ───────────────────────────────────

def test_f1_claim_deps_unsatisfied_is_not_ready():
    c = _run("Claim", {"error": "deps_unsatisfied", "message": "x"}, "T-00000001")
    assert c["status"] == "not_ready"
    assert c["error_type"] is None
    rec = telemetry._build_emf_record("Claim", 1, c["status"], c["error_type"])
    assert rec["Status"] == "not_ready" and rec["ErrorCategory"] == "none"


def test_f1_claim_already_claimed_is_success():
    c = _run("Claim", {"error": "already_claimed", "message": "x"}, "T-00000001")
    assert c["status"] == "success"
    assert c["props"]["outcome"] == "already_claimed"
    assert "error_type" not in c["props"]


def test_f1_claim_not_ready_is_error_task_not_backlog():
    c = _run("Claim", {"error": "not_ready", "message": "Task status is x"}, "T-00000001")
    assert c["status"] == "error"
    assert c["props"]["error_type"] == "task_not_backlog"


def test_f1_taskawait_timeout():
    c = _run("TaskAwait", {"task_id": "T-1", "status": "timeout", "message": "m"}, "T-00000001")
    assert c["status"] == "timeout"
    rec = telemetry._build_emf_record("TaskAwait", 1, "timeout", None)
    assert rec["Status"] == "timeout" and rec["ErrorCategory"] == "none"


def test_f1_submit_await_timeout():
    c = _run("Submit", {"task_id": "T-1", "status": "timeout"}, "T-00000001")
    assert c["status"] == "timeout"


def test_f1_timeout_only_for_await_tools():
    c = _run("TaskGet", {"status": "timeout"}, "T-00000001")
    assert c["status"] == "success"


def test_f1_submit_not_ready_is_task_not_backlog():
    c = _run("Submit", {"error": "not_ready", "message": "Task status is 'blocked'"},
             "T-00000001")
    assert c["status"] == "error" and c["props"]["error_type"] == "task_not_backlog"
    c = _run("Submit", {"error": "not_ready: status blocked"}, "T-00000001")
    assert c["props"]["error_type"] == "task_not_backlog"
    # other tools keep the raw code
    c = _run("TaskUpdate", {"error": "not_ready"}, "T-00000001")
    assert c["props"]["error_type"] == "not_ready"


def test_f1_generic_error_leading_code():
    # single lowercase word = whole message
    c = _run("TaskUpdate", {"error": "terminal", "message": "x"}, "T-00000001")
    assert c["status"] == "error" and c["props"]["error_type"] == "terminal"
    # snake_case code: the whole message, or followed by ':'
    for msg in ("version_conflict", "version_conflict: v3"):
        c = _run("TaskUpdate", {"error": msg}, "T-00000001")
        assert c["props"]["error_type"] == "version_conflict", msg
    # a parameter name opening a sentence is not a code
    for msg in ("max_text_length must be a non-negative integer",
                "scope_walk must be one of: exact, up, down, both",
                "edge_type requires argument_id"):
        c = _run("GraphSearch", {"error": msg})
        assert c["props"]["error_type"] == "structured_error", msg


def test_f1_generic_error_structured_fallback():
    for msg in ("Task not found", "invalid status x", "terminal: x",
                "foo_bar-baz", "foo_bar.x", "foo_", "_foo_bar", "Foo_bar",
                "foo_bar1", "terminal\n", ""):
        c = _run("TaskGet", {"error": msg}, "T-00000001")
        assert c["props"]["error_type"] == "structured_error", msg


def test_f1_generic_error_structured_dict():
    c = _run("TaskGet", {"error": {"code": 1}}, "T-00000001")
    assert c["props"]["error_type"] == "structured_error"
    assert c["props"].get("error_type") != "DictError"


def test_f1_success_and_non_json():
    assert _run("TaskGet", {"id": "x"}, "T-00000001")["status"] == "success"
    assert _run("TaskGet", "plain text", "T-00000001")["status"] == "success"


def test_f1_invalid_status_still_clamped():
    rec = telemetry._build_emf_record("X", 1, "bogus", None)
    assert rec["Status"] == "error" and rec["ErrorCategory"] == "other"


# ── F2: task_id extraction ───────────────────────────────────────────────

def test_f2_positional_and_keyword():
    assert _run("TaskGet", {}, "T-00008019")["props"]["task_id"] == "T-00008019"
    assert _run("TaskAwait", {}, task_id="T-00008019")["props"]["task_id"] == "T-00008019"


def test_f2_prefixed_ids():
    for v in ("task/T-00008019", "https://g-test.example/task/T-00008019"):
        assert _run("Claim", {}, v)["props"]["task_id"] == "T-00008019", v


def test_f2_taskcreate_uses_response_id():
    calls, restore = _capture_emits()
    try:
        resp = json.dumps({"id": "https://g-test.example/task/T-00008001", "title": "t"})
        _wrap("TaskCreate", resp, sig="title")(title="t")
    finally:
        restore()
    assert calls[0]["props"]["task_id"] == "T-00008001"


def test_f2_independent_of_endpoint_state():
    """Extraction is syntactic: unaffected by graph._endpoint (earlier tests
    leave it None; that broke the package-build dry run)."""
    saved = graph._endpoint
    try:
        for ep in (None, "https://other.example"):
            graph._endpoint = ep
            for v in ("T-00008019", "task/T-00008019",
                      "https://g.example/task/T-00008019"):
                assert server._bare_task_id(v) == "T-00008019", (ep, v)
            assert _run("Claim", {}, "task/T-00008019")["props"]["task_id"] == "T-00008019"
    finally:
        graph._endpoint = saved
    for bad in ("decision/T-00008019", "https://g.example/decision/T-00008019",
                "task/T-00008019/", "foo/task/T-00008019", "/task/T-00008019",
                "None/task/T-00008019", "memory:T-00008019"):
        assert server._bare_task_id(bad) is None, bad


def test_f2_non_task_iri_has_no_task_id():
    for v in ("scope/S-0000800a", "T-ABCDEF12", "T-abcdef123", "task/T-abc",
              "decision/D-00008000", "T-00008019/extra"):
        assert "task_id" not in _run("TaskGet", {}, v)["props"], v


def test_f2_non_task_tool_has_no_task_id():
    assert "task_id" not in _run("GraphSearch", {}, "T-00008019")["props"]


def test_f2_error_path_has_task_id():
    def TaskCancel(task_id: str = ""):
        raise ValueError("boom")
    w = server._telemetry(TaskCancel)
    calls, restore = _capture_emits()
    try:
        try:
            w("T-00008019")
        except ValueError:
            pass
    finally:
        restore()
    assert calls[0]["status"] == "error"
    assert calls[0]["props"]["task_id"] == "T-00008019"


# ── F4: s3_ms ────────────────────────────────────────────────────────────

class _SlowBody(io.BytesIO):
    def read(self, *a):
        time.sleep(0.01)
        return super().read(*a)


class _StubS3:
    def get_object(self, **kw):
        time.sleep(0.005)
        return {"Body": _SlowBody(b"hello")}

    def put_object(self, **kw):
        time.sleep(0.005)

    def delete_object(self, **kw):
        time.sleep(0.005)


def _with_stub(mod, fn):
    orig = mod._s3_client
    mod._s3_client = lambda: _StubS3()
    graph._reset_timing()
    try:
        fn()
    finally:
        mod._s3_client = orig
    return graph._drain_timing()


def test_f4_graph_fetch_content():
    t = _with_stub(graph, lambda: graph._fetch_content("s3://b/k"))
    assert t.get("s3_ms", 0) > 0, t


def test_f4_graph_read_prefix_and_upload():
    t = _with_stub(graph, lambda: graph._read_prefix("s3://b/k"))
    assert t.get("s3_ms", 0) > 0, t
    with _Env(NEPTUNE_MEMORY_S3_BUCKET="b"):
        t = _with_stub(graph, lambda: graph._upload_resource_to_s3(b"x", "R-1"))
    assert t.get("s3_ms", 0) > 0, t


def test_f4_server_fetch_version_body():
    out = {}
    with _Env(NEPTUNE_MEMORY_S3_BUCKET="b"):
        t = _with_stub(server, lambda: server._fetch_version_body("s3://b/k", out))
    assert out.get("body") == "hello", out
    assert t.get("s3_ms", 0) >= 15, t  # covers the streamed Body.read()


def test_f4_web_fetch_s3_body():
    if pytest is not None:
        pytest.importorskip("fastapi")
    if web is None:
        raise _Skip("fastapi not installed")
    t = _with_stub(web, lambda: web._fetch_s3_body("s3://b/k"))
    assert t.get("s3_ms", 0) > 0, t


def test_f4_timed_s3_records_on_exception():
    graph._reset_timing()
    try:
        with graph._timed_s3():
            time.sleep(0.005)
            raise RuntimeError("x")
    except RuntimeError:
        pass
    assert graph._drain_timing().get("s3_ms", 0) > 0


# ── F6: bucket layout ────────────────────────────────────────────────────

def _reset_tel():
    with telemetry._jsonl_lock:
        telemetry._close_jsonl()
        telemetry._cached_telemetry_dir = None
        telemetry._cached_telemetry_date = None
        telemetry._bucket_cache_key = None
        telemetry._bucket_cache_dir = None


def test_f6_bucket_function():
    assert telemetry._session_bucket("s-ab12cd34") == "ab"
    assert telemetry._session_bucket("s-AB12cd34") == "ab"
    assert telemetry._session_bucket("s-zz12") == "xx"
    assert telemetry._session_bucket("unknown") == "xx"
    assert telemetry._session_bucket("") == "xx"
    assert telemetry._session_bucket("s-a") == "xx"


def test_f6_layout_on_disk():
    with tempfile.TemporaryDirectory() as d:
        orig = graph._get_session_id
        graph._get_session_id = lambda: "session/s-3f00beef"
        _reset_tel()
        try:
            with _Env(NEPTUNE_MEMORY_TELEMETRY_DIR=d, NEPTUNE_GRAPH_ID="g-test",
                      NEPTUNE_MEMORY_USER_LOGIN="tuser"):
                telemetry.emit("GraphSearch", 1, "success")
                files = list(Path(d).rglob("*.jsonl"))
                assert len(files) == 1, files
                parts = files[0].relative_to(d).parts
                # graph / user / host / date / bucket / session.jsonl
                assert len(parts) == 6, parts
                assert parts[0] == "g-test" and parts[1] == "tuser"
                assert parts[4] == "3f" and parts[5] == "s-3f00beef.jsonl"
                bucket_dir = files[0].parent
                assert (bucket_dir.stat().st_mode & 0o777) == 0o700
        finally:
            graph._get_session_id = orig
            _reset_tel()


def test_f6_bucket_symlink_refused():
    with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as evil:
        orig = graph._get_session_id
        graph._get_session_id = lambda: "session/s-aa000000"
        _reset_tel()
        try:
            with _Env(NEPTUNE_MEMORY_TELEMETRY_DIR=d, NEPTUNE_GRAPH_ID="g-test"):
                date_dir = telemetry._telemetry_dir()
                os.symlink(evil, date_dir / "aa")
                telemetry.emit("GraphSearch", 1, "success")  # must not raise
                assert not list(Path(evil).rglob("*.jsonl"))
        finally:
            graph._get_session_id = orig
            _reset_tel()


# ── F7: invalid graph id ─────────────────────────────────────────────────

_BAD_GID = "g-example001 NEPTUNE_MEMORY_AWS_PROFILE=neptune-memory "


def test_f7_telemetry_maps_invalid_graph_id():
    with _Env(NEPTUNE_GRAPH_ID=_BAD_GID):
        assert telemetry._graph_id_for_telemetry() == "invalid"
        rec = telemetry._build_emf_record("X", 1, "success", None)
        assert rec["graph_id"] == "invalid"
        assert rec["service.namespace"] == "invalid"
    with _Env(NEPTUNE_GRAPH_ID="g-example001"):
        assert telemetry._graph_id_for_telemetry() == "g-example001"
    with _Env(NEPTUNE_GRAPH_ID=None):
        assert telemetry._graph_id_for_telemetry() == "unknown"


def test_f7_trailing_newline_is_invalid():
    for bad in ("g-example001\n", "local\n", "g-x\r\n", ".", "..", "a..b", "..."):
        with _Env(NEPTUNE_GRAPH_ID=bad):
            assert telemetry._graph_id_for_telemetry() == "invalid", repr(bad)


def test_f6_bucket_cached_after_first_write():
    """After the bucket dir is cached, later writes do no is_symlink/is_dir stats."""
    with tempfile.TemporaryDirectory() as d:
        orig = graph._get_session_id
        graph._get_session_id = lambda: "session/s-cd000000"
        _reset_tel()
        try:
            with _Env(NEPTUNE_MEMORY_TELEMETRY_DIR=d, NEPTUNE_GRAPH_ID="g-test"):
                telemetry.emit("GraphSearch", 1, "success")  # opens the file
                first = telemetry._session_path()
                calls = []
                o_sym, o_dir = Path.is_symlink, Path.is_dir
                Path.is_symlink = lambda self: calls.append(self) or o_sym(self)
                Path.is_dir = lambda self: calls.append(self) or o_dir(self)
                try:
                    again = telemetry._session_path()
                finally:
                    Path.is_symlink, Path.is_dir = o_sym, o_dir
                assert again == first
                assert not [c for c in calls if c.parent == first.parent.parent], calls
                # session change re-validates
                graph._get_session_id = lambda: "session/s-ef000000"
                other = telemetry._session_path()
                assert other.parent.name == "ef" and other.parent.is_dir()
        finally:
            graph._get_session_id = orig
            _reset_tel()


def test_f6_bucket_dir_removed_recovers():
    """Bucket dir deleted while no file is open: next write recreates it."""
    import shutil
    with tempfile.TemporaryDirectory() as d:
        orig = graph._get_session_id
        graph._get_session_id = lambda: "session/s-b0000000"
        _reset_tel()
        try:
            with _Env(NEPTUNE_MEMORY_TELEMETRY_DIR=d, NEPTUNE_GRAPH_ID="g-test"):
                telemetry.emit("GraphSearch", 1, "success")
                bucket = telemetry._session_path().parent
                with telemetry._jsonl_lock:
                    telemetry._close_jsonl()
                shutil.rmtree(bucket)
                telemetry.emit("GraphSearch", 2, "success")
                files = list(bucket.glob("*.jsonl"))
                assert len(files) == 1, files
                assert files[0].read_text().count("\n") == 1
        finally:
            graph._get_session_id = orig
            _reset_tel()


def test_f6_bucket_dir_removed_while_open_recovers():
    """Bucket dir deleted while the file is open: the next write reopens."""
    import shutil
    with tempfile.TemporaryDirectory() as d:
        orig = graph._get_session_id
        graph._get_session_id = lambda: "session/s-b1000000"
        _reset_tel()
        try:
            with _Env(NEPTUNE_MEMORY_TELEMETRY_DIR=d, NEPTUNE_GRAPH_ID="g-test"):
                telemetry.emit("GraphSearch", 1, "success")
                bucket = telemetry._session_path().parent
                assert telemetry._jsonl_fd is not None
                shutil.rmtree(bucket)
                telemetry.emit("GraphSearch", 2, "success")
                files = list(bucket.glob("*.jsonl"))
                assert len(files) == 1, files
                assert '"Duration":2' in files[0].read_text().replace(" ", "")
        finally:
            graph._get_session_id = orig
            _reset_tel()


def test_f6_xx_bucket_on_disk():
    with tempfile.TemporaryDirectory() as d:
        orig = graph._get_session_id
        graph._get_session_id = lambda: "session/unknown"
        _reset_tel()
        try:
            with _Env(NEPTUNE_MEMORY_TELEMETRY_DIR=d, NEPTUNE_GRAPH_ID="g-test"):
                telemetry.emit("GraphSearch", 1, "success")
                files = list(Path(d).rglob("*.jsonl"))
                assert len(files) == 1 and files[0].parent.name == "xx", files
        finally:
            graph._get_session_id = orig
            _reset_tel()


def test_f6_rotation_revalidates_bucket():
    """A bucket swapped for a symlink before rotation is refused on reopen."""
    with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as evil:
        orig = graph._get_session_id
        orig_thr = telemetry._ROTATION_THRESHOLD
        graph._get_session_id = lambda: "session/s-c0000000"
        _reset_tel()
        try:
            with _Env(NEPTUNE_MEMORY_TELEMETRY_DIR=d, NEPTUNE_GRAPH_ID="g-test"):
                telemetry.emit("GraphSearch", 1, "success")
                bucket = telemetry._session_path().parent
                moved = bucket.with_name("moved")
                bucket.rename(moved)
                os.symlink(evil, bucket)
                telemetry._ROTATION_THRESHOLD = 1   # force rotation on next write
                telemetry.emit("GraphSearch", 2, "success")
                assert not list(Path(evil).rglob("*.jsonl"))
        finally:
            telemetry._ROTATION_THRESHOLD = orig_thr
            graph._get_session_id = orig
            _reset_tel()


def test_f7_telemetry_dir_uses_invalid():
    with tempfile.TemporaryDirectory() as d:
        _reset_tel()
        try:
            with _Env(NEPTUNE_MEMORY_TELEMETRY_DIR=d, NEPTUNE_GRAPH_ID=_BAD_GID):
                p = telemetry._telemetry_dir()
                assert p.relative_to(d).parts[0] == "invalid", p
        finally:
            _reset_tel()


def test_f7_server_startup_refuses_bad_graph_id():
    for bad in (_BAD_GID, "g-abc ", "a/b", "x;rm", ".", ".."):
        with _Env(NEPTUNE_GRAPH_ID=bad):
            try:
                server._startup_credential_check()
            except RuntimeError as e:
                msg = str(e)
                assert "NEPTUNE_GRAPH_ID" in msg and repr(bad) in msg, msg
            else:
                raise AssertionError(f"accepted {bad!r}")


def test_f7_worker_loop_refuses_dot_graph_id():
    import subprocess, sys as _sys
    wl = Path(__file__).resolve().parent.parent / "bin" / "worker-loop"
    for bad in (".", ".."):
        env = dict(os.environ, NEPTUNE_GRAPH_ID=bad)
        r = subprocess.run([_sys.executable, str(wl), "--help"], env=env,
                           capture_output=True, text=True, timeout=60)
        assert r.returncode != 0 and "refusing to start" in r.stderr, (bad, r.stderr)


def test_f7_server_startup_accepts_local():
    with _Env(NEPTUNE_GRAPH_ID="local"):
        server._startup_credential_check()  # local skips credential check


def test_f7_mcp_server_launcher_exits_nonzero():
    import subprocess
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, NEPTUNE_GRAPH_ID=_BAD_GID)
    r = subprocess.run([sys.executable, os.path.join(root, "bin", "mcp-server")],
                       env=env, capture_output=True, text=True, timeout=60,
                       stdin=subprocess.DEVNULL)
    assert r.returncode == 1, (r.returncode, r.stderr[-500:])
    assert "NEPTUNE_GRAPH_ID" in r.stderr and "NEPTUNE_MEMORY_AWS_PROFILE" in r.stderr


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failed = skipped = 0
    _skip_types = (_Skip,) + ((pytest.skip.Exception,) if pytest else ())
    for n, f in tests:
        try:
            f()
            print(f"PASS {n}")
        except _skip_types as e:
            skipped += 1
            print(f"SKIP {n}: {e}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"FAIL {n}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed - skipped}/{len(tests)} passed, {skipped} skipped")
    sys.exit(1 if failed else 0)
