# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""R17 / T35: the local-endpoint guard is proven in every test lane.

Each lane (the pytest/script harness, test/test_all.py, the Fargate
run-shard.py runner, and the tmux bash guard) is launched against a stub HTTP
endpoint that is NOT local by the guard's definition, yet is still reachable
from this machine: ``http://127.1:<port>`` resolves to 127.0.0.1, but its
hostname is not ``localhost``/``127.0.0.1``/``::1``.  A guarded lane must exit
non-zero, print its guard message, and leave the stub with 0 recorded
requests.

The second test plants a defect (the guard switched off) and shows the same
check then FAILS for every lane, so the first test is not vacuous: with no
guard, each lane does reach the stub.

The run-shard.py lane is tested in edition/test/test_harness_guard_run_shard.py,
because the export does not ship run-shard.py.

No AWS, no network beyond the loopback stub, no real graph.
"""
import http.server
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
TEST_DIR = REPO / "test"
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
from tests.fleet_env import child_pythonpath  # noqa: E402
RUN_SHARD = REPO / "ci" / "fargate" / "run-shard.py"
TMUX_GUARD = REPO / "bin" / "tmux" / "test-graph-guard.sh"

# run-shard.py is the internal Fargate shard runner: the public export does
# not ship it, so its lane's cases live in the internal edition,
# edition/test/test_harness_guard_run_shard.py (registry ``split_from``),
# which reuses the helpers below. Keeping them out of this file gives it the
# same case count in the internal tree and in the export, so its registry
# floor holds in both.
LANES = ["harness", "test_all", "tmux"]

# Lines that identify each lane's own guard refusing the run.
GUARD_MESSAGES = {
    "harness": "FATAL: Tests MUST run against a local Neptune Analytics container.",
    "test_all": "FATAL: Tests MUST run against a local Neptune Analytics container.",
    "run_shard": "ERROR: NEPTUNE_ANALYTICS_ENDPOINT_URL must be a local address for CI",
    "tmux": "FATAL: refusing to test with NEPTUNE_GRAPH_ID=",
}

# How long a lane with the guard switched off may run before we stop it.
# run-shard polls /status for up to 120 s, so it is stopped once the stub
# has seen a request.
LANE_TIMEOUT_S = 60


class _Stub:
    """Loopback HTTP server that records every request and answers 503."""

    def __init__(self):
        self.requests = []
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _record(self):
                stub.requests.append((self.command, self.path))
                self.send_response(503)
                self.end_headers()

            do_GET = do_POST = do_PUT = do_DELETE = _record

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def endpoint(self):
        # Not local to the guard (hostname "127.1"), but reachable here.
        return f"http://127.1:{self.port}"

    @property
    def userinfo_endpoint(self):
        # "localhost" is only userinfo here; the host is still "127.1".
        return f"http://localhost@127.1:{self.port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stub():
    with _Stub() as s:
        yield s


def _base_env(tmp_path):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("NEPTUNE_", "AWS_", "NM_"))}
    env.update(
        PYTHONUNBUFFERED="1",
        TMPDIR=str(tmp_path),
        HOME=str(tmp_path / "home"),
        # Dummy credentials so nothing falls back to a real profile.
        AWS_ACCESS_KEY_ID="testing",
        AWS_SECRET_ACCESS_KEY="testing",
        AWS_DEFAULT_REGION="us-east-1",
        AWS_CONFIG_FILE=str(tmp_path / "no-aws-config"),
        AWS_SHARED_CREDENTIALS_FILE=str(tmp_path / "no-aws-creds"),
    )
    (tmp_path / "home").mkdir(exist_ok=True)
    return env


def _guard_off_pythonpath(tmp_path):
    """Planted defect for the Python lanes: _is_local_endpoint always True."""
    shim = tmp_path / "guard-off"
    shim.mkdir(exist_ok=True)
    (shim / "sitecustomize.py").write_text(
        "import neptune_memory.graph as _g\n"
        "_g._is_local_endpoint = lambda: True\n"
    )
    return str(shim)


def _run_shard_without_guard(tmp_path):
    """Planted defect for run-shard: a copy with its endpoint guard removed."""
    src = RUN_SHARD.read_text()
    guard = re.compile(r'^if not _endpoint_is_local\(ENDPOINT\):\n', re.M)
    assert guard.search(src), "run-shard.py guard line not found; update this test"
    patched = guard.sub("if False:\n", src, count=1)
    # Mirror the repo layout so the copy finds its sibling modules
    # (ci/fargate/*) and test/ via parents[2], exactly as the original does.
    root = tmp_path / "repo-copy"
    shutil.copytree(RUN_SHARD.parent, root / "ci" / "fargate")
    (root / "test").symlink_to(TEST_DIR, target_is_directory=True)
    dest = root / "ci" / "fargate" / "run-shard.py"
    dest.write_text(patched)
    return dest


def _lane_command(lane, stub, tmp_path, guard_off, endpoint=None):
    env = _base_env(tmp_path)
    env["NEPTUNE_ANALYTICS_ENDPOINT_URL"] = endpoint or stub.endpoint
    env["NEPTUNE_GRAPH_ID"] = "local"
    pythonpath = [str(REPO)]
    if guard_off and lane in ("harness", "test_all"):
        pythonpath.insert(0, _guard_off_pythonpath(tmp_path))
    # Then the inherited dependency path: where the interpreter finds
    # boto3/mcp only there, the child needs it (tests/fleet_env.py).
    env["PYTHONPATH"] = child_pythonpath(*pythonpath)

    if lane == "harness":
        # A minimal suite: import the shared harness, then make the first
        # request a real suite would make. The guard must stop it first.
        driver = tmp_path / "driver_harness.py"
        driver.write_text(
            "import os, sys, urllib.request\n"
            f"sys.path.insert(0, {str(TEST_DIR)!r})\n"
            "import harness  # noqa: F401  (the guard runs at import)\n"
            "try:\n"
            "    urllib.request.urlopen(os.environ['NEPTUNE_ANALYTICS_ENDPOINT_URL']"
            " + '/openCypher', timeout=5)\n"
            "except Exception:\n"
            "    pass\n"
            "sys.exit(0)\n"
        )
        return [sys.executable, str(driver)], env
    if lane == "test_all":
        return [sys.executable, str(TEST_DIR / "test_all.py")], env
    if lane == "run_shard":
        # NEPTUNE_GRAPH_ID stays "local": only the endpoint is non-local, so
        # this exercises run-shard's endpoint guard, not its graph-id guard.
        env["NM_SHARD_ID"] = "t12-shard"
        # A name that matches no suite: the run must stop at the guard (or,
        # with the guard off, at the endpoint wait) before any suite runs.
        env["NM_SHARD_TESTS"] = "test_t12_no_such_suite.py"
        script = _run_shard_without_guard(tmp_path) if guard_off else RUN_SHARD
        return [sys.executable, str(script)], env
    if lane == "tmux":
        # A synthetic driver that sources the shared guard library, not a real
        # tmux suite: it proves nm_refuse_hosted_graph refuses, not that every
        # suite calls it.
        off = "nm_refuse_hosted_graph() { :; }\n" if guard_off else ""
        script = (
            f"source {str(TMUX_GUARD)!r}\n"
            f"{off}"
            "nm_refuse_hosted_graph\n"
            "curl -s -m 5 -o /dev/null \"$NEPTUNE_ANALYTICS_ENDPOINT_URL/openCypher\" || true\n"
            "exit 0\n"
        )
        return ["bash", "-c", script], env
    raise ValueError(lane)


def _run_lane(lane, stub, tmp_path, guard_off=False, endpoint=None):
    """Run one lane; return (exit code, combined output)."""
    cmd, env = _lane_command(lane, stub, tmp_path, guard_off, endpoint)
    proc = subprocess.Popen(cmd, env=env, cwd=str(tmp_path),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    deadline = time.monotonic() + LANE_TIMEOUT_S
    while proc.poll() is None and time.monotonic() < deadline:
        if stub.requests:
            # The lane already reached the endpoint; nothing more to learn.
            time.sleep(0.5)
            break
        time.sleep(0.1)
    if proc.poll() is None:
        proc.kill()
    out, _ = proc.communicate()
    rc = proc.returncode
    return rc, out.decode(errors="replace")


def _assert_refused(lane, rc, out, requests):
    assert rc != 0, f"{lane}: expected non-zero exit, got {rc}\n{out}"
    assert GUARD_MESSAGES[lane] in out, f"{lane}: guard message missing\n{out}"
    assert requests == [], f"{lane}: stub endpoint received {requests}"


def test_stub_endpoint_is_non_local_but_reachable(stub):
    """Precondition for the lane tests: the guard calls the stub non-local."""
    from urllib.parse import urlparse
    import urllib.error
    import urllib.request
    assert urlparse(stub.endpoint).hostname not in ("localhost", "127.0.0.1", "::1")
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(stub.endpoint + "/probe", timeout=5)
    assert stub.requests == [("GET", "/probe")]


@pytest.mark.parametrize("form", ["host", "userinfo"])
@pytest.mark.parametrize("lane", LANES)
def test_non_local_endpoint_exits_nonzero_before_any_query(lane, form, stub, tmp_path):
    # NEPTUNE_GRAPH_ID=local in every lane; only the endpoint is non-local.
    endpoint = stub.endpoint if form == "host" else stub.userinfo_endpoint
    rc, out = _run_lane(lane, stub, tmp_path, endpoint=endpoint)
    _assert_refused(lane, rc, out, list(stub.requests))


def test_lane_runner_with_guard_monkeypatched_off_makes_test_fail(tmp_path):
    """Planted defect: with each guard off, the per-lane check must fail."""
    for lane in LANES:
        lane_tmp = tmp_path / lane
        lane_tmp.mkdir()
        with _Stub() as s:
            rc, out = _run_lane(lane, s, lane_tmp, guard_off=True)
            requests = list(s.requests)
        assert requests, f"{lane}: guard off but the stub saw no request\n{out}"
        with pytest.raises(AssertionError):
            _assert_refused(lane, rc, out, requests)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
