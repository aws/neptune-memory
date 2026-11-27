# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""bin/setup checks the graph before it writes anything (T41, R7).

A bad graph id used to fail in step 3 of install(), after the deploy, the
agent configs and the steering were already written into the target. These
tests run the real ``bin/setup`` in a subprocess against a local stub of the
neptune-graph data plane and check that:

* a graph id the service does not know fails before any file is written, and
  the request the stub recorded names that id;
* unusable AWS credentials are reported as a credential problem, in words
  that differ from a bad graph id;
* ``--check-only`` runs the same checks and never writes a file, whether
  the graph answers or not.

Every run gets its own HOME and target folder, made empty. The stub listens
on 127.0.0.1 only. botocore's host prefix (``<graph id>.``) is turned off
with ``AWS_DISABLE_HOST_PREFIX_INJECTION``, so the request reaches the stub
by address and the graph id travels in the ``graphIdentifier`` header.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SETUP = ROOT / "bin" / "setup"
#: Synthetic graph ids (public-lint reserves the g-example form).
BAD_ID = "g-example0bd"
GOOD_ID = "g-example0ok"


class _Stub:
    """A neptune-graph stub: ExecuteQuery answers per graph id.

    ``answers`` maps a graph id to (status, error type or None, body). An id
    not in the map gets ResourceNotFoundException, as the service does.
    """

    def __init__(self, answers):
        self.answers = answers
        self.requests = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - http.server API
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode("utf-8", "replace")
                gid = self.headers.get("graphIdentifier", "")
                stub.requests.append({"path": self.path, "graph": gid,
                                      "body": body})
                status, etype, payload = stub.answers.get(
                    gid, (404, "ResourceNotFoundException",
                          {"message": f"Graph {gid} not found"}))
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                if etype:
                    self.send_header("x-amzn-ErrorType", etype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):  # keep pytest output clean
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def _files(*roots):
    """Every file and link under ``roots`` (folders do not count: a run
    that made an empty folder wrote no file, but it is still listed by
    _entries)."""
    out = []
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            for name in filenames:
                out.append(os.path.join(dirpath, name))
    return sorted(out)


def _entries(*roots):
    """Every entry (folders included) under ``roots``."""
    out = []
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            out += [os.path.join(dirpath, n) for n in dirnames + filenames]
    return sorted(out)


@pytest.fixture
def run_setup(tmp_path):
    """run(args, endpoint=None, credentials=True) -> CompletedProcess.

    HOME and the target are empty folders in tmp_path. The environment is
    built from scratch (no inherited AWS settings), so the only credential
    source is the one the test names.
    """
    home = tmp_path / "home"
    target = tmp_path / "target"
    home.mkdir()
    target.mkdir()

    def run(args, endpoint=None, credentials=True):
        env = {
            "HOME": str(home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "AWS_CONFIG_FILE": os.devnull,
            "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
            "AWS_EC2_METADATA_DISABLED": "true",
            "AWS_DISABLE_HOST_PREFIX_INJECTION": "true",
            "AWS_DEFAULT_REGION": "us-east-1",
            # The public edition: the overlay of an internal tree must not
            # make this test depend on the companion.
            "NEPTUNE_MEMORY_BUILD_EDITION": "oss",
        }
        if os.environ.get("TMPDIR"):
            env["TMPDIR"] = os.environ["TMPDIR"]
        if credentials:
            # Synthetic keys (the EXAMPLE form public-lint accepts).
            env["AWS_ACCESS_KEY_ID"] = "AKIAIOSFODNN7EXAMPLE"
            env["AWS_SECRET_ACCESS_KEY"] = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
        if endpoint:
            env["NEPTUNE_ANALYTICS_ENDPOINT_URL"] = endpoint
        return subprocess.run(
            [sys.executable, str(SETUP), "--target", str(target),
             "--no-supervisor", *args],
            capture_output=True, text=True, env=env, timeout=120)

    run.home = home
    run.target = target
    return run


def test_bad_graph_id_fails_before_any_config_write(run_setup):
    """The service says the graph does not exist: setup stops with a
    message naming the id, and writes no file in the target or HOME."""
    with _Stub({}) as stub:
        r = run_setup(["--graph-id", BAD_ID], endpoint=stub.url)
    out = r.stdout + r.stderr
    assert r.returncode == 1, out[-2000:]
    assert stub.requests, f"setup sent no graph request:\n{out[-2000:]}"
    assert stub.requests[0]["graph"] == BAD_ID
    assert stub.requests[0]["path"].startswith("/queries")
    assert "not found" in out and BAD_ID in out, out[-2000:]
    assert _files(run_setup.home, run_setup.target) == []
    # Not even the agent folder: the check comes before install() starts.
    assert _entries(run_setup.target) == []


def test_unreachable_credentials_reported_distinctly_from_bad_id(run_setup):
    """No usable credentials: no graph request is possible, setup says the
    credentials are the problem (and how to see why), not the graph id, and
    writes nothing. An expired token the service rejects is a credential
    problem too."""
    with _Stub({}) as stub:
        r = run_setup(["--graph-id", BAD_ID], endpoint=stub.url,
                      credentials=False)
    out = r.stdout + r.stderr
    assert r.returncode == 1, out[-2000:]
    assert stub.requests == []
    assert "credentials" in out.lower(), out[-2000:]
    assert "not found" not in out, out[-2000:]
    assert "aws sts get-caller-identity" in out, out[-2000:]
    assert _files(run_setup.home, run_setup.target) == []

    expired = {BAD_ID: (403, "ExpiredTokenException",
                        {"message": "The security token included in the "
                                    "request is expired"})}
    with _Stub(expired) as stub:
        r2 = run_setup(["--graph-id", BAD_ID], endpoint=stub.url)
    out2 = r2.stdout + r2.stderr
    assert r2.returncode == 1, out2[-2000:]
    assert stub.requests and stub.requests[0]["graph"] == BAD_ID
    assert "credentials" in out2.lower() and "not found" not in out2, out2[-2000:]
    assert _files(run_setup.home, run_setup.target) == []

    with _Stub({}) as stub:
        bad = run_setup(["--graph-id", BAD_ID], endpoint=stub.url)
    # A bad id and a credential problem do not print the same reason.
    assert _reason(bad) not in {_reason(r), _reason(r2)}


def test_local_container_credential_message_names_no_sts(run_setup):
    """with NEPTUNE_GRAPH_ID=local and a loopback endpoint
    (the local container recipe in docs/DEPLOYMENT_TARGETS.md), STS is
    irrelevant. With no credentials setup says the local endpoint still
    needs signed requests and that any values work, and gives no
    `aws sts` advice. A real graph id behind a loopback endpoint (a stub
    or a tunnel to the service) keeps the STS hint: see the test above."""
    with _Stub({}) as stub:
        r = run_setup(["--graph-id", "local"], endpoint=stub.url,
                      credentials=False)
    out = r.stdout + r.stderr
    assert r.returncode == 1, out[-2000:]
    assert stub.requests == []
    reason = _reason(r)
    assert "aws sts" not in out, out[-2000:]
    assert "local" in reason and "any" in reason.lower(), reason
    assert "AWS_ACCESS_KEY_ID" in reason, reason
    assert _files(run_setup.home, run_setup.target) == []


def test_local_container_detection_needs_both_local_id_and_loopback():
    """The local-container wording is for graph id `local` behind a
    loopback endpoint only (localhost, 127.0.0.0/8, ::1)."""
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("bin_setup_n8", str(SETUP))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    setup = importlib.util.module_from_spec(spec)
    loader.exec_module(setup)
    from botocore.exceptions import NoCredentialsError
    exc = NoCredentialsError()
    for ep in ("http://localhost:9878", "http://127.0.0.1:1", "http://[::1]:9878"):
        msg = setup._graph_check_failure("local", "us-east-1", exc, endpoint=ep)
        assert "aws sts" not in msg and "any" in msg.lower(), (ep, msg)
    for gid, ep in (("local", "https://example.com"), ("local", None),
                    ("g-example0bd", "http://localhost:9878")):
        msg = setup._graph_check_failure(gid, "us-east-1", exc, endpoint=ep)
        assert "aws sts get-caller-identity" in msg, (gid, ep, msg)


def _reason(proc):
    """The ✗ line setup failed with."""
    lines = [ln for ln in (proc.stdout + proc.stderr).splitlines() if "✗" in ln]
    assert lines, proc.stdout + proc.stderr
    return lines[-1]


def test_check_only_writes_no_file(run_setup):
    """--check-only answers whether setup would get past its checks, and
    writes nothing either way: 0 for a graph that answers, 1 for one that
    does not."""
    ok = {GOOD_ID: (200, None, {"results": [{"x": 1}]})}
    with _Stub(ok) as stub:
        good = run_setup(["--check-only", "--graph-id", GOOD_ID],
                         endpoint=stub.url)
        bad = run_setup(["--check-only", "--graph-id", BAD_ID],
                        endpoint=stub.url)
    assert good.returncode == 0, (good.stdout + good.stderr)[-2000:]
    assert f"Graph reachable ({GOOD_ID})" in good.stdout
    assert bad.returncode == 1, (bad.stdout + bad.stderr)[-2000:]
    assert [q["graph"] for q in stub.requests] == [GOOD_ID, BAD_ID]
    assert _entries(run_setup.home, run_setup.target) == []
    # Nothing to check against: no graph id is an error, not a pass.
    none = run_setup(["--check-only"])
    assert none.returncode == 1
    assert "NEPTUNE_GRAPH_ID" in none.stdout + none.stderr
    assert _entries(run_setup.home, run_setup.target) == []


def test_agent_config_only_writes_only_the_target(run_setup):
    """--agent-config-only (CI shards): the agent config, its deployed MCP
    server and the session file in the target; no file in HOME, and no graph
    request after the reachability check (no bootstrap)."""
    ok = {GOOD_ID: (200, None, {"results": [{"x": 1}]})}
    with _Stub(ok) as stub:
        r = run_setup(["--agent-config-only", "--graph-id", GOOD_ID], endpoint=stub.url)
    out = r.stdout + r.stderr
    assert r.returncode == 0, out[-3000:]
    assert "--agent-config-only" in out, out[-2000:]
    assert _files(run_setup.home) == [], _files(run_setup.home)
    assert len(stub.requests) == 1, stub.requests          # the check, no bootstrap
    cfg_path = run_setup.target / ".kiro" / "agents" / "NeptuneMemory.json"
    cfg = json.loads(cfg_path.read_text())
    server = cfg["mcpServers"]["neptune-memory"]["args"][0]
    assert os.path.isfile(server), server
    assert server.startswith(str(run_setup.target)), server
    assert (run_setup.target / "neptune-memory-state" / "session-id").is_file()


@pytest.mark.parametrize("extra", [["--global-agents"], ["--target-type", "claude"],
                                   ["--check-only"], ["--slack-bridge"]])
def test_agent_config_only_refuses_options_that_write_elsewhere(run_setup, extra):
    with _Stub({GOOD_ID: (200, None, {"results": [{"x": 1}]})}) as stub:
        r = run_setup(["--agent-config-only", "--graph-id", GOOD_ID, *extra],
                      endpoint=stub.url)
    out = r.stdout + r.stderr
    assert r.returncode == 2, out[-2000:]
    assert stub.requests == []
    assert _files(run_setup.home, run_setup.target) == []
