# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fault injection self-tests: the fault proxy and the ``NM_FAULT_AT`` /
``NM_FAULT_MODE`` seam.

Two halves, one module:

* **G** — six cases through the real graph client against the local sidecar.
  They request ``local_graph`` (the conftest collection guard refuses the
  whole file unless the endpoint is local and the graph id is ``local``).
* **Fixture self-tests** — the proxy against ``_Sidecar`` (a 127.0.0.1
  HTTP double) through a real botocore ``neptune-graph`` client, and the
  fault seam in-process or in a child process. No sidecar is needed, so these
  also run on a dev host with a local endpoint exported.
"""
import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
import uuid
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parent
sys.path.insert(0, str(TEST_DIR))

from _bf2.fault_proxy import FaultProxy, ProxyRefused  # noqa: E402
from _bf2.scope import local_graph, disposable_scope  # noqa: E402,F401  (fixtures)
from neptune_memory import graph as G  # noqa: E402
from neptune_memory.backfill import faults  # noqa: E402

MIN_COLLECTED = 81

_LOCAL_EP = "http://localhost:8192"
_TEAM_EP = "https://g-x.us-east-1.neptune-graph.amazonaws.com"


def _client(url: str, read_timeout: float | None = 10):
    """A neptune-graph client as graph._get_client builds it (one attempt,
    no SDK retries), with throwaway credentials: nothing here signs for AWS."""
    import boto3
    from botocore.config import Config
    return boto3.Session(region_name="us-east-1", aws_access_key_id="test",
                         aws_secret_access_key="test").client(
        "neptune-graph", endpoint_url=url,
        config=Config(retries={"total_max_attempts": 1, "mode": "standard"},
                      read_timeout=read_timeout, connect_timeout=2))


def _run(client, cypher: str = "RETURN 1 AS x", graph_id: str = "local") -> list:
    r = client.execute_query(graphIdentifier=graph_id, queryString=cypher,
                             language="OPEN_CYPHER")
    return json.loads(r["payload"].read()).get("results", [])


def _run_p(client, cypher: str, params: dict, graph_id: str = "local") -> list:
    r = client.execute_query(graphIdentifier=graph_id, queryString=cypher,
                             language="OPEN_CYPHER", parameters=params)
    return json.loads(r["payload"].read()).get("results", [])


@pytest.fixture
def local_env(monkeypatch):
    """The process's configured endpoint is local (the proxy's second guard)."""
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", _LOCAL_EP)
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    monkeypatch.setattr(G, "_endpoint", None)
    monkeypatch.setattr(G, "_client", None)


@pytest.fixture
def fake_proxy(local_env):
    with _Sidecar() as up:
        with FaultProxy(up.url) as proxy:
            yield up, proxy


class _Upstream:
    """A 127.0.0.1 upstream double for the proxy that, unlike _Sidecar
    (HTTP/1.0, query string only), speaks HTTP/1.1 keep-alive when
    ``http11``, drops an idle kept-alive socket after ``idle_timeout``
    seconds (as the sidecar does), hands ``answer`` the WHOLE request body
    (``query`` and ``parameters``), and records each request's arrival time
    and the number of TCP connections it accepted."""

    def __init__(self, answer=None, http11: bool = True, idle_timeout: float | None = None):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.queries: list[dict] = []
        self.arrivals: list[float] = []
        self.connections = 0
        self._answer = answer or (lambda req: [])
        self._lock = threading.Lock()
        outer = self

        class _H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1" if http11 else "HTTP/1.0"
            timeout = idle_timeout

            def log_message(self, *a):
                pass

            def setup(self):
                super().setup()
                with outer._lock:
                    outer.connections += 1

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(n) or b"{}")
                with outer._lock:
                    outer.arrivals.append(time.monotonic())
                    outer.queries.append(req)
                body = json.dumps({"results": outer._answer(req)}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self._srv.daemon_threads = True
        self.port = self._srv.server_address[1]
        self.url = f"http://localhost:{self.port}"
        self._t = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def __enter__(self):
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._srv.shutdown()
        self._srv.server_close()



class _Sidecar(_Upstream):
    """A 127.0.0.1 HTTP/1.0 double of the sidecar: every ``POST`` answers
    ``{"results": answer(query)}``, with ``answer`` given the query string
    only, and each request body is kept in ``queries``."""

    def __init__(self, answer=None):
        ans = answer or (lambda q: [])
        super().__init__(answer=lambda req: ans(req.get("query") or req.get("queryString") or ""),
                         http11=False)

# ── the hold-write case, shared by the G case and its U double ─────
def _scope_iri(scope) -> str:
    """The scope's node id as the graph stores it: a full IRI (``graph._iri``),
    since a raw ``MATCH (s {id: $s})`` on the compact ``scope/S-…`` form finds
    nothing. ``DisposableScope.id`` is already full and ``_resolve_id`` is
    idempotent on a full IRI, so this is a no-op for it and still resolves a
    compact id from elsewhere. Call it BEFORE a
    proxy repoints the endpoint: ``_resolve_id`` builds on ``graph._endpoint``."""
    return G._resolve_id(scope.id)


def _hold_write_case(proxy, scope_iri: str, base: str, read, hold_s: float, timeout_s: float):
    """Hold a CREATE past the client's read timeout; return (node id, the
    read-back rows of ``node -isPartOf-> scope``). ``read(cypher, params)``."""
    from neptune_memory import vocab as V
    from botocore.exceptions import ReadTimeoutError
    nid = f"{base}/resource/R-{uuid.uuid4().hex[:8]}"
    marker = f"bf2-hold-{uuid.uuid4().hex[:8]}"
    proxy.hold_write(marker, seconds=hold_s)
    c = _client(proxy.url, read_timeout=timeout_s)    # built before any timing
    with pytest.raises(ReadTimeoutError):
        c.execute_query(graphIdentifier="local", language="OPEN_CYPHER", queryString=(
            f"MATCH (s {{id: $s}}) CREATE (n:`{V.MEMORY_RESOURCE}` {{id: $id}}) "
            f"SET n.`{V.DCTERMS_TITLE}` = $t CREATE (n)-[:`{V.DCTERMS_IS_PART_OF}`]->(s)"),
            parameters={"s": scope_iri, "id": nid, "t": marker})
    rows = read(f"MATCH (n {{id: $id}})-[:`{V.DCTERMS_IS_PART_OF}`]->(s) "
                "RETURN n.id AS id, s.id AS scope LIMIT 1", {"id": nid})
    return nid, rows


class _IriGraph:
    """Answers the hold-write case's two statements as the graph does: node
    ids are full IRIs, so the CREATE zero-rows unless ``$s`` is one."""

    def __init__(self, scope_iri: str):
        self.part_of = {scope_iri: None}

    def __call__(self, req):
        q, p = req.get("query", ""), req.get("parameters") or {}
        if "CREATE (n" in q:
            if p.get("s") in self.part_of:
                self.part_of[p["id"]] = p["s"]
            return []
        if "RETURN n.id AS id, s.id AS scope" in q:
            s = self.part_of.get(p.get("id"))
            return [{"id": p["id"], "scope": s}] if s else []
        return [{"x": 1}]


def test_hold_write_case_resolves_compact_scope_id(local_env, monkeypatch):
    """U double of the G case: with a graph that stores full IRIs, the
    write lands only when the compact ``scope/S-…`` id is resolved, and the
    read-back proves the node AND its isPartOf edge (not just the timeout)."""
    from types import SimpleNamespace
    monkeypatch.setattr(G, "_endpoint", _LOCAL_EP)
    scope = SimpleNamespace(id="scope/S-0000abcd")            # ScopeCreate's compact form
    stored = G._iri("scope", "S-0000abcd")                    # how the graph keys it
    with _Upstream(answer=_IriGraph(stored)) as up:
        with FaultProxy(up.url) as proxy:
            c = _client(proxy.url)
            nid, rows = _hold_write_case(
                proxy, _scope_iri(scope), _LOCAL_EP,
                lambda q, p: _run_p(c, q, p), hold_s=1.0, timeout_s=0.3)
    assert rows == [{"id": nid, "scope": stored}]


# ═══ Fault proxy: fixture self-tests (_Sidecar upstream) ═════════════

@pytest.mark.parametrize("upstream", [
    _TEAM_EP,
    "http://0.0.0.0:8182",
    "http://10.0.0.7:8182",
    "http://localhost.example.com:8182",
    "not a url",
])
def test_proxy_refuses_nonlocal_upstream_variants(local_env, upstream):
    """The upstream must be the local sidecar, by the same
    host rule as graph._is_local_endpoint (0.0.0.0 is not local)."""
    p = FaultProxy(upstream)
    with pytest.raises(ProxyRefused, match="non-local upstream"):
        p.start()
    assert p.url is None


@pytest.mark.parametrize("url", [
    "http://localhost:8182", "http://127.0.0.1:8182", "http://[::1]:8182",
    "http://0.0.0.0:8182", _TEAM_EP, "http://10.0.0.7:8182", "http://localhost.example.com",
])
def test_proxy_upstream_rule_matches_graph_predicate(monkeypatch, url):
    """The upstream host rule is graph._is_local_endpoint's, evaluated on the
    same URL (the proxy also calls the predicate itself for the process)."""
    from _bf2 import fault_proxy as FP
    monkeypatch.setattr(G, "_endpoint", None)
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", url)
    assert FP._url_is_local(url) == G._is_local_endpoint()


def test_proxy_refuses_when_process_endpoint_nonlocal(monkeypatch):
    """Second guard: even a loopback upstream is refused while the process's
    own configured endpoint (graph._is_local_endpoint) is not local."""
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", _TEAM_EP)
    monkeypatch.setattr(G, "_endpoint", None)
    monkeypatch.setattr(G, "_client", None)
    with _Sidecar() as up:
        with pytest.raises(ProxyRefused, match="configured endpoint is not local"):
            FaultProxy(up.url).start()


def test_proxy_uses_shared_local_predicate(local_env, monkeypatch):
    """The process-endpoint guard is graph._is_local_endpoint itself, not a
    private copy (design R28: one shared predicate)."""
    calls = []
    monkeypatch.setattr(G, "_is_local_endpoint", lambda: calls.append(1) or False)
    with _Sidecar() as up:
        with pytest.raises(ProxyRefused):
            FaultProxy(up.url).start()
    assert calls


def test_proxy_binds_loopback_and_forwards(fake_proxy):
    up, proxy = fake_proxy
    assert proxy.listen_host == "127.0.0.1"
    assert proxy.url.startswith("http://localhost:")
    assert _run(_client(proxy.url)) == []
    assert up.queries[-1]["query"] == "RETURN 1 AS x"


def test_proxy_counters(local_env):
    with _Sidecar(answer=lambda q: [{"x": 1}, {"x": 2}]) as up:
        with FaultProxy(up.url) as proxy:
            c = _client(proxy.url)
            for _ in range(3):
                assert len(_run(c)) == 2
            assert proxy.requests_total == 3
            assert proxy.requests_by_path == {"/queries": 3}
            assert proxy.rows_returned == [2, 2, 2]
            assert proxy.bytes_total > 0
            assert len(up.queries) == 3


def test_proxy_upstream_idle_close_is_not_a_fault(local_env):
    """The sidecar drops an idle kept-alive socket; with NO fault armed,
    the next request through the same (kept-alive) client must still succeed
    and nothing is reported as injected."""
    with _Upstream(answer=lambda req: [{"x": 1}], idle_timeout=0.3) as up:
        with FaultProxy(up.url) as proxy:
            c = _client(proxy.url)
            assert _run(c) == [{"x": 1}]
            time.sleep(0.8)                        # past the upstream's idle timeout
            assert _run(c) == [{"x": 1}]
            assert proxy.injected == []
            assert len(up.queries) == 2


def test_proxy_expired_token_reaches_credential_classifier(fake_proxy):
    """SDK half: a proxy-answered 403
    ExpiredTokenException is parsed by botocore into an error that
    graph._is_credential_error classifies as a credential error. The G case
    below repeats it through graph's own client against the sidecar."""
    up, proxy = fake_proxy
    proxy.http_error(403, {"__type": "ExpiredTokenException",
                           "message": "The security token included in the request is expired"})
    c = _client(proxy.url)
    with pytest.raises(Exception) as ei:
        _run(c)
    assert type(ei.value).__name__ == "ExpiredTokenException" or "ExpiredToken" in str(ei.value)
    assert G._is_credential_error(ei.value) is True
    assert up.queries == []                       # answered by the proxy itself
    assert _run(c) == []                          # count=1 consumed: passes through again
    assert proxy.injected == [{"kind": "http_error", "status": 403, "path": "/queries"}]


def test_proxy_access_denied_is_not_expired(fake_proxy):
    """The proxy delivers AccessDeniedException as such (it is classified
    as [config] elsewhere; the transport must not rewrite it into an expired
    token)."""
    _up, proxy = fake_proxy
    proxy.http_error(403, {"__type": "AccessDeniedException", "message": "nope"})
    with pytest.raises(Exception) as ei:
        _run(_client(proxy.url))
    assert "AccessDenied" in str(ei.value) and "ExpiredToken" not in str(ei.value)


def test_proxy_conflict_injection(fake_proxy):
    _up, proxy = fake_proxy
    proxy.http_error(409, {"__type": "ConflictException", "message": "concurrent"}, count=1)
    c = _client(proxy.url)
    with pytest.raises(Exception) as ei:
        _run(c)
    assert G._is_conflict(ei.value) is True
    assert _run(c) == []


def test_proxy_http_error_count(fake_proxy):
    up, proxy = fake_proxy
    proxy.http_error(429, {"__type": "ThrottlingException", "message": "slow down"}, count=2)
    c = _client(proxy.url)
    for _ in range(2):
        with pytest.raises(Exception, match="Throttling"):
            _run(c)
    assert _run(c) == []
    assert len(up.queries) == 1


def test_proxy_pause_is_outage(fake_proxy):
    up, proxy = fake_proxy
    c = _client(proxy.url)
    assert _run(c) == []
    port = proxy.port
    proxy.pause(1.5)
    from botocore.exceptions import EndpointConnectionError, ConnectionClosedError
    with pytest.raises((EndpointConnectionError, ConnectionClosedError)):
        _run(_client(proxy.url))
    assert proxy.wait_resumed(timeout=5)
    assert proxy.port == port                      # same URL after the outage
    assert _run(_client(proxy.url)) == []
    assert len(up.queries) == 2


def test_proxy_pause_resets_live_connection(fake_proxy):
    """pause() also resets connections already open, so a kept-alive client
    cannot slip through the outage. A raw socket holds the connection open
    (_Sidecar is HTTP/1.0, so a botocore client would not keep it)."""
    import socket as _s
    _up, proxy = fake_proxy
    sock = _s.create_connection(("127.0.0.1", proxy.port), timeout=2)
    try:
        time.sleep(0.2)                            # accepted, idle, waiting for a request
        proxy.pause(1.5)
        with pytest.raises((ConnectionResetError, ConnectionAbortedError, BrokenPipeError)) as ei:
            if sock.recv(1) == b"":                # EOF is not a reset: fail below
                raise AssertionError("connection closed cleanly, not reset")
        assert ei.value is not None
    finally:
        sock.close()
    assert proxy.wait_resumed(timeout=5)
    assert _run(_client(proxy.url)) == []


def test_proxy_latency(fake_proxy):
    _up, proxy = fake_proxy
    c = _client(proxy.url)
    proxy.latency(400)
    t0 = time.monotonic()
    _run(c)
    assert time.monotonic() - t0 >= 0.4
    proxy.clear()
    t0 = time.monotonic()
    _run(c)
    assert time.monotonic() - t0 < 0.4


def test_proxy_reset_after(fake_proxy):
    up, proxy = fake_proxy
    c = _client(proxy.url)
    proxy.reset_after(1)
    assert _run(c) == []
    from botocore.exceptions import ConnectionClosedError, EndpointConnectionError
    with pytest.raises((ConnectionClosedError, EndpointConnectionError)):
        _run(c)
    assert len(up.queries) == 1                    # the reset request never reached upstream
    assert _run(_client(proxy.url)) == []          # one-shot (count=1)


def test_proxy_hold_write_forwards_then_withholds(fake_proxy):
    """The held write reaches the upstream BEFORE the client's timeout fires
    (the write commits while the client times out; holding before
    forwarding is caught by the no-wait check), then a non-matching request is
    forwarded unheld."""
    up, proxy = fake_proxy
    proxy.hold_write("CREATE (n", seconds=2.0)
    from botocore.exceptions import ReadTimeoutError
    c = _client(proxy.url, read_timeout=0.5)       # built before t0
    c2 = _client(proxy.url, read_timeout=0.5)
    assert _run(c2) == []                          # warm c2: connect + sign off the clock
    t0 = time.monotonic()
    with pytest.raises(ReadTimeoutError):
        _run(c, "CREATE (n {id: 'x'})")
    assert time.monotonic() - t0 < 1.9
    # No waiting: when the client gave up, the upstream already had it.
    assert up.queries and up.queries[-1]["query"].startswith("CREATE (n")
    t0 = time.monotonic()
    assert _run(c2, "RETURN 2 AS y") == []         # non-matching: unheld
    assert time.monotonic() - t0 < 0.5


def test_proxy_hold_write_count(fake_proxy):
    """hold_write(count=2) holds exactly the next two matches; the third is
    forwarded unheld (a proxy that ignores the count fails this)."""
    _up, proxy = fake_proxy
    proxy.hold_write("bf2-c", seconds=1.5, count=2)
    from botocore.exceptions import ReadTimeoutError
    cs = [_client(proxy.url, read_timeout=0.4) for _ in range(3)]
    assert _run(cs[2]) == []                       # warm the timed client off the clock
    for c in cs[:2]:
        with pytest.raises(ReadTimeoutError):
            _run(c, "CREATE (n {t: 'bf2-c'})")
    t0 = time.monotonic()
    assert _run(cs[2], "CREATE (n {t: 'bf2-c'})") == []
    assert time.monotonic() - t0 < 0.4
    assert [i["kind"] for i in proxy.injected] == ["hold", "hold"]


def test_proxy_keeps_client_connection_alive(local_env):
    """Two HTTP/1.1 requests on ONE client connection are both answered when
    the upstream keeps alive (a proxy that closes after every response fails this)."""
    import socket as _s
    body = json.dumps({"query": "RETURN 1 AS x", "language": "OPEN_CYPHER"}).encode()
    req = (b"POST /queries HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
           b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)

    def read_response(f):
        status = f.readline()
        n = 0
        while True:
            ln = f.readline()
            if ln in (b"\r\n", b""):
                break
            if ln.lower().startswith(b"content-length:"):
                n = int(ln.split(b":")[1])
        return status, f.read(n)

    with _Upstream(answer=lambda r: [{"x": 1}]) as up:
        with FaultProxy(up.url) as proxy:
            sock = _s.create_connection(("127.0.0.1", proxy.port), timeout=3)
            try:
                f = sock.makefile("rb")
                for _ in range(2):
                    sock.sendall(req)
                    status, payload = read_response(f)
                    assert status.startswith(b"HTTP/1.1 200"), status
                    assert json.loads(payload) == {"results": [{"x": 1}]}
            finally:
                sock.close()
            assert proxy.requests_total == 2 and len(up.queries) == 2


def test_proxy_hold_write_default_holds_once(fake_proxy):
    """hold_write defaults to count=1, like http_error / reset_after: a
    later request containing the match (e.g. a by-id verify read) is not held."""
    _up, proxy = fake_proxy
    proxy.hold_write("bf2-mark", seconds=2.0)
    from botocore.exceptions import ReadTimeoutError
    c = _client(proxy.url, read_timeout=0.5)
    with pytest.raises(ReadTimeoutError):
        _run(c, "CREATE (n {t: 'bf2-mark'})")
    c2 = _client(proxy.url, read_timeout=0.5)
    assert _run(c2) == []                          # warm c2 off the clock
    t0 = time.monotonic()
    assert _run(c2, "MATCH (n {t: 'bf2-mark'}) RETURN n") == []
    assert time.monotonic() - t0 < 0.5
    assert [i["kind"] for i in proxy.injected] == ["hold"]


def test_proxy_hold_until_release(fake_proxy):
    """seconds=None withholds until release() ("hold until event"); the
    response then arrives at once, well inside the client's timeout."""
    up, proxy = fake_proxy
    proxy.hold_write("CREATE (n", seconds=None)
    c = _client(proxy.url, read_timeout=10)
    got = {}

    def call():
        got["rows"] = _run(c, "CREATE (n {id: 'y'})")
        got["t"] = time.monotonic()

    th = threading.Thread(target=call)
    th.start()
    deadline = time.monotonic() + 5
    while not up.queries and time.monotonic() < deadline:
        time.sleep(0.02)
    time.sleep(0.5)
    assert th.is_alive() and "rows" not in got      # still withheld
    t_rel = time.monotonic()
    proxy.release()
    th.join(timeout=5)
    assert got["rows"] == [] and got["t"] - t_rel < 1.0
    assert proxy.injected == [{"kind": "hold", "seconds": None, "path": "/queries"}]


def _held_call(c, cypher: str, got: dict) -> threading.Thread:
    """Run ``cypher`` on ``c`` in a thread; ``got`` gets rows/err and the time."""
    def call():
        try:
            got["rows"] = _run(c, cypher)
        except Exception as e:  # botocore ReadTimeoutError on a lost wakeup
            got["err"] = e
        got["t"] = time.monotonic()

    th = threading.Thread(target=call)
    th.start()
    return th


def test_proxy_release_while_held_response_is_upstream(fake_proxy):
    """A request is marked held when it ARRIVES, but waits for the
    release only once the upstream has answered. A release() in between (the
    r35_off c_fence rows release on "the second writer's request has been
    sent") must still deliver it, not leave it waiting on a fresh event."""
    up, proxy = fake_proxy
    proxy.latency(600)                             # keeps the request upstream-bound
    proxy.hold_write("CREATE (n", seconds=None)
    c = _client(proxy.url, read_timeout=4)
    got: dict = {}
    th = _held_call(c, "CREATE (n {id: 'w'})", got)
    deadline = time.monotonic() + 5
    while not proxy.injected and time.monotonic() < deadline:
        time.sleep(0.01)
    assert proxy.injected and not up.queries       # held, not yet forwarded
    t_rel = time.monotonic()
    proxy.release()
    th.join(timeout=6)
    assert "err" not in got, got.get("err")
    assert got["rows"] == [] and got["t"] - t_rel < 2.5, got


def test_proxy_hold_twice_across_one_release(fake_proxy):
    """release() delivers what is held so far and re-arms,
    so the NEXT match is held again until the next release() (it does not pass
    straight through an already-set event)."""
    up, proxy = fake_proxy
    proxy.hold_write("CREATE (n", seconds=None, count=2)
    for i in range(2):
        c = _client(proxy.url, read_timeout=10)
        got: dict = {}
        th = _held_call(c, f"CREATE (n {{id: 'h{i}'}})", got)
        deadline = time.monotonic() + 5
        while len(up.queries) <= i and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.5)
        assert th.is_alive() and "t" not in got, (i, got)   # still withheld
        t_rel = time.monotonic()
        proxy.release()
        th.join(timeout=5)
        assert got.get("rows") == [] and got["t"] - t_rel < 1.0, (i, got)
    assert [x["kind"] for x in proxy.injected] == ["hold", "hold"]


def test_proxy_one_release_delivers_every_held_response(fake_proxy):
    """Two responses held at once are BOTH delivered by one release() (the
    r35_off c_fence rows hold both writers). If ``_withhold`` swapped in its
    own event, each held request would wait on its own event and one release
    would wake only the last."""
    up, proxy = fake_proxy
    proxy.hold_write("CREATE (n", seconds=None, count=2)
    gots, ths = [], []
    for i in range(2):
        c = _client(proxy.url, read_timeout=6)
        g: dict = {}
        ths.append(_held_call(c, f"CREATE (n {{id: 'c{i}'}})", g))
        gots.append(g)
    deadline = time.monotonic() + 5
    while len(up.queries) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    time.sleep(0.5)
    assert all("t" not in g for g in gots), gots
    t_rel = time.monotonic()
    proxy.release()
    for th in ths:
        th.join(timeout=8)
    for g in gots:
        assert "err" not in g, g.get("err")
        assert g["rows"] == [] and g["t"] - t_rel < 1.5, g


def test_proxy_hold_write_count_none_holds_until_clear(fake_proxy):
    """``hold_write(count=None)``
    holds EVERY match (three here, all released by one ``release()``) and
    stays armed until ``clear()``, after which a match is forwarded unheld.
    If ``count=None`` behaved as ``count=1``, the second and third
    matches are not held."""
    up, proxy = fake_proxy
    proxy.hold_write("CREATE (n", seconds=None, count=None)
    gots, ths = [], []
    for i in range(3):
        c = _client(proxy.url, read_timeout=6)
        g: dict = {}
        ths.append(_held_call(c, f"CREATE (n {{id: 'n{i}'}})", g))
        gots.append(g)
    deadline = time.monotonic() + 5
    while len(up.queries) < 3 and time.monotonic() < deadline:
        time.sleep(0.02)
    time.sleep(0.5)
    assert len(up.queries) == 3                    # all three forwarded ...
    assert all("t" not in g for g in gots), gots   # ... and all three withheld
    proxy.release()
    for th in ths:
        th.join(timeout=8)
    for g in gots:
        assert "err" not in g, g.get("err")
        assert g["rows"] == [], g
    assert [x["kind"] for x in proxy.injected] == ["hold"] * 3
    proxy.clear()                                  # disarms the open-ended hold
    t0 = time.monotonic()
    assert _run(_client(proxy.url, read_timeout=2), "CREATE (n {id: 'after'})") == []
    assert time.monotonic() - t0 < 1.0
    assert [x["kind"] for x in proxy.injected] == ["hold"] * 3


def test_proxy_clear(fake_proxy):
    _up, proxy = fake_proxy
    proxy.http_error(403, {"__type": "ExpiredTokenException"}, count=5)
    proxy.latency(1000)
    proxy.reset_after(0)
    proxy.hold_write("RETURN", seconds=5)
    proxy.clear()
    c = _client(proxy.url, read_timeout=1)         # built before t0
    t0 = time.monotonic()
    assert _run(c) == []
    assert time.monotonic() - t0 < 0.9


def test_proxy_reset_after_counts_forwarded_only(fake_proxy):
    """reset_after(1) means one more FORWARDED request; a request the
    proxy answers itself (http_error) does not consume it."""
    up, proxy = fake_proxy
    proxy.reset_after(1)
    proxy.http_error(429, {"__type": "ThrottlingException", "message": "slow"})
    from botocore.exceptions import ConnectionClosedError, EndpointConnectionError
    with pytest.raises(Exception, match="Throttling"):
        _run(_client(proxy.url))                   # answered: not counted
    assert _run(_client(proxy.url)) == []          # the one forwarded request
    with pytest.raises((ConnectionClosedError, EndpointConnectionError)):
        _run(_client(proxy.url))                   # then the reset
    assert len(up.queries) == 1
    assert [i["kind"] for i in proxy.injected] == ["http_error", "reset"]


def test_proxy_stop_leaves_no_pending_task(local_env):
    """stop() while a handler is withholding a response cancels and
    reaps that task: when the loop is closed no task is still pending (a
    pending one is later logged as 'Task was destroyed but it is pending')."""
    import asyncio
    from botocore.exceptions import ReadTimeoutError
    with _Sidecar() as up:
        proxy = FaultProxy(up.url)
        proxy.start()
        loop, seen = proxy._loop, {}
        real_close = loop.close

        def close():
            seen["pending"] = [t for t in asyncio.all_tasks(loop) if not t.done()]
            real_close()
        loop.close = close
        proxy.hold_write("CREATE (n", seconds=30)
        with pytest.raises(ReadTimeoutError):
            _run(_client(proxy.url, read_timeout=0.3), "CREATE (n {id: 'z'})")
        proxy.stop()                               # its handler is mid-hold
    assert seen["pending"] == []


def test_proxy_stop_reaps_an_in_flight_resume_listen(local_env):
    """pause()'s timer creates the re-listen task, which must be tracked in
    _tasks: otherwise stop() after the timer fired but before that listen
    finished leaves it pending at loop close (the class of the test above).
    The listen is held in flight here so the window is deterministic."""
    import asyncio
    import time
    with _Sidecar() as up:
        proxy = FaultProxy(up.url)
        proxy.start()
        loop, seen = proxy._loop, {}
        real_close = loop.close

        def close():
            seen["pending"] = [t for t in asyncio.all_tasks(loop) if not t.done()]
            real_close()
        loop.close = close

        async def listen_in_flight(port):
            await asyncio.Event().wait()           # never completes on its own
        proxy._listen = listen_in_flight
        proxy.pause(0.05)
        time.sleep(0.4)                            # the timer has fired; listen is in flight
        proxy.stop()
    assert seen["pending"] == []


def test_proxy_stop_frees_port(fake_proxy):
    _up, proxy = fake_proxy
    url = proxy.url
    proxy.stop()
    from botocore.exceptions import EndpointConnectionError
    with pytest.raises(EndpointConnectionError):
        _run(_client(url))


# ═══ NM_FAULT_AT / NM_FAULT_MODE seam ════════════════════════════════════

# The fault points the backfill arms, with the c_fence stale-attempt param
# (design R24).
_PLAN_POINTS = {
    "after_manifest", "after_unit_create", "after_pass_create", "after_pass_body",
    "after_construal_record", "before_construed_stamp", "before_cas", "after_cas",
    "before_terminal_update", "before_settle", "planner_before_batch", "pin_after_create",
    "after_model_before_upload",   # c_fence::test_stale_attempt_mid_unit param (TP v1.4 M-6)
}
_PLAN_INDEXED = {
    "after_write_before_embedding", "after_issue", "after_position", "after_argument",
    "after_evidence", "after_resolve", "after_resolve_before_decision",
    "after_decision_preread", "after_decision",
}
_STRUCK = {"after_pass_s3_put", "after_node_before_status", "before_construed_tag",
           "after_node_before_edges", "after_issue_node", "after_position_node"}


@pytest.fixture
def armed(monkeypatch, local_env, tmp_path):
    log = tmp_path / "faults.jsonl"
    monkeypatch.setenv("NM_FAULT_LOG", str(log))
    monkeypatch.delenv("NM_FAULT_MODE", raising=False)
    monkeypatch.setattr(faults, "_fired", False)
    monkeypatch.setattr(faults, "_warned", False)

    def arm(spec, mode=None):
        monkeypatch.setenv("NM_FAULT_AT", spec)
        if mode:
            monkeypatch.setenv("NM_FAULT_MODE", mode)
        return log
    return arm


def test_fault_points_match_plan():
    assert set(faults.POINTS) == _PLAN_POINTS
    assert set(faults.INDEXED) == _PLAN_INDEXED
    assert not (_STRUCK & (set(faults.POINTS) | set(faults.INDEXED)))


@pytest.mark.parametrize("spec,want", [
    ("before_cas", ("before_cas", None)),
    ("after_evidence:2", ("after_evidence", 2)),
    ("after_evidence", ("after_evidence", None)),
    (" before_settle ", ("before_settle", None)),
])
def test_fault_spec_grammar(spec, want):
    s = faults.parse(spec)
    assert (s.point, s.ordinal) == want


@pytest.mark.parametrize("spec", [
    "nope", "before_cas:1", "after_evidence:0", "after_evidence:x",
    "after_evidence:1:2", "after_node_before_edges:1", "",
    "after_evidence:\u0663",                       # Arabic-Indic three
    "after_evidence:03", "after_evidence:+1",
])
def test_fault_spec_rejects_malformed(spec):
    with pytest.raises(ValueError):
        faults.parse(spec)


def test_fault_call_site_validated_even_unarmed(monkeypatch, local_env):
    monkeypatch.delenv("NM_FAULT_AT", raising=False)
    with pytest.raises(ValueError):
        faults.fault_point("before_cass")          # typo: unknown point
    with pytest.raises(ValueError):
        faults.fault_point("after_evidence")       # indexed point without k
    with pytest.raises(ValueError):
        faults.fault_point("before_cas", 1)        # un-indexed point with k
    # k must be a real int: bool is an int subclass (True == 1), so the
    # isinstance(k, bool) clause is what rejects it.
    for bad in (True, False, 1.0, "1"):
        with pytest.raises(ValueError, match="indexed point needs k >= 1"):
            faults.fault_point("after_evidence", bad)
    faults.fault_point("after_evidence", 3)        # well-formed, unarmed: no-op
    faults.fault_point("before_cas")


@pytest.mark.parametrize("arm", [None, "before_cas"])
def test_fault_call_site_never_raises_on_nonlocal(monkeypatch, capsys, arm):
    """A test-only seam must not abort a real run. Against the team graph
    a bad call site (k=0 from an enumerate() bug, a misspelt point) is a
    no-op, unarmed or armed."""
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", _TEAM_EP)
    monkeypatch.setattr(G, "_endpoint", None)
    monkeypatch.setattr(G, "_client", None)
    monkeypatch.setattr(faults, "_warned", False)
    if arm:
        monkeypatch.setenv("NM_FAULT_AT", arm)
    else:
        monkeypatch.delenv("NM_FAULT_AT", raising=False)
    faults.fault_point("after_evidence", 0)
    faults.fault_point("after_evidence")
    faults.fault_point("before_cass")
    assert ("ignored (non-local endpoint)" in capsys.readouterr().err) is bool(arm)


def test_fault_mode_exit_and_report(armed, capsys):
    log = armed("after_evidence:2", mode="exit")
    faults.fault_point("after_evidence", 1)        # other ordinal: not fired
    faults.fault_point("after_issue", 2)           # other point: not fired
    assert not log.exists()
    with pytest.raises(SystemExit) as ei:
        faults.fault_point("after_evidence", 2)
    assert ei.value.code == 137
    rec = [json.loads(x) for x in log.read_text().splitlines()]
    assert rec == [{"event": "fire", "point": "after_evidence", "ordinal": 2,
                    "spec": "after_evidence:2", "mode": "exit", "pid": os.getpid(),
                    "ts": rec[0]["ts"]}]
    assert "[nm-fault] fire after_evidence:2 mode=exit" in capsys.readouterr().err


def test_fault_after_model_before_upload_is_a_point(armed):
    """The c_fence stale-attempt param is armable, un-indexed."""
    armed("after_model_before_upload", mode="exit")
    with pytest.raises(SystemExit):
        faults.fault_point("after_model_before_upload")


def test_fault_bare_indexed_spec_matches_first_hit(armed):
    armed("after_position", mode="exit")
    with pytest.raises(SystemExit):
        faults.fault_point("after_position", 1)


def test_fault_ignored_on_nonlocal_endpoint(armed, monkeypatch, capsys):
    log = armed("before_cas", mode="exit")
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", _TEAM_EP)
    faults.fault_point("before_cas")               # not fired, never raises
    assert not log.exists()
    assert "NM_FAULT_AT ignored (non-local endpoint)" in capsys.readouterr().err


def test_fault_nonlocal_warns_once(armed, monkeypatch, capsys):
    """Three armed calls against a non-local endpoint print ONE line
    (not a warning on every call)."""
    armed("before_cas", mode="exit")
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", _TEAM_EP)
    for _ in range(3):
        faults.fault_point("before_cas")
    err = capsys.readouterr().err
    assert err.count("NM_FAULT_AT ignored (non-local endpoint)") == 1


def test_fault_nonlocal_bad_spec_and_mode_are_silent(armed, monkeypatch, capsys):
    """A malformed spec and an unknown mode are never parsed off a local
    endpoint: no raise, just the one ignore line (the check comes before the parse)."""
    log = armed("no_such_point:x", mode="explode")
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", _TEAM_EP)
    faults.fault_point("before_cas")
    assert not log.exists()
    assert capsys.readouterr().err.count("ignored (non-local endpoint)") == 1


def test_fault_uses_shared_local_predicate(armed, monkeypatch):
    armed("before_cas", mode="exit")
    calls = []
    monkeypatch.setattr(G, "_is_local_endpoint", lambda: calls.append(1) or False)
    faults.fault_point("before_cas")
    assert calls


def test_fault_ignored_when_cached_client_is_nonlocal(armed, monkeypatch, capsys):
    """R28: env local and graph._endpoint unset, but the cached
    client that would send is on the team graph -> the seam does not fire."""
    from types import SimpleNamespace
    log = armed("before_cas", mode="exit")
    monkeypatch.setattr(G, "_endpoint", None)
    monkeypatch.setattr(G, "_client", SimpleNamespace(meta=SimpleNamespace(endpoint_url=_TEAM_EP)))
    assert G._is_local_endpoint() is True          # the env alone reads local
    faults.fault_point("before_cas")               # would SystemExit(137) if it fired
    assert not log.exists()
    assert "NM_FAULT_AT ignored (non-local endpoint)" in capsys.readouterr().err


def test_fault_unknown_mode_raises_when_armed(armed):
    armed("before_cas", mode="explode")
    with pytest.raises(ValueError, match="NM_FAULT_MODE"):
        faults.fault_point("before_cas")


def test_fault_malformed_spec_raises_when_armed(armed):
    armed("before_cas:3", mode="exit")
    with pytest.raises(ValueError, match="NM_FAULT_AT"):
        faults.fault_point("before_cas")


def _child(code: str, env_extra: dict, tmp_path: Path) -> subprocess.Popen:
    env = {**os.environ, "NEPTUNE_ANALYTICS_ENDPOINT_URL": _LOCAL_EP, "NEPTUNE_GRAPH_ID": "local",
           "NM_FAULT_LOG": str(tmp_path / "faults.jsonl"),
           "PYTHONPATH": os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")]),
           **env_extra}
    if "NM_FAULT_MODE" not in env_extra:
        env.pop("NM_FAULT_MODE", None)              # default mode: kill
    return subprocess.Popen([sys.executable, "-c", textwrap.dedent(code)], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


_CHILD = """
    import sys
    from neptune_memory.backfill.faults import fault_point
    print("before", flush=True)
    fault_point("before_settle")
    print("middle", flush=True)
    fault_point("before_settle")   # fires at most once per process
    print("after", flush=True)
"""


def test_fault_mode_default_is_sigkill(tmp_path):
    p = _child(_CHILD, {"NM_FAULT_AT": "before_settle"}, tmp_path)
    out, err = p.communicate(timeout=60)
    assert p.returncode == -signal.SIGKILL, (p.returncode, err)
    assert out.split() == ["before"]
    assert json.loads((tmp_path / "faults.jsonl").read_text())["mode"] == "kill"


def _wait_stopped(pid: int, timeout: float):
    """waitpid(WUNTRACED) with a deadline: the wait status once the
    child stops or exits, or None if neither happens in ``timeout``."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        got, status = os.waitpid(pid, os.WUNTRACED | os.WNOHANG)
        if got:
            return status
        time.sleep(0.02)
    return None


def test_wait_stopped_has_a_deadline(tmp_path):
    """A child that never reaches the point does not hang the test."""
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        t0 = time.monotonic()
        assert _wait_stopped(p.pid, timeout=0.5) is None
        assert time.monotonic() - t0 < 5
    finally:
        p.kill()
        p.wait()


def test_fault_mode_stop_then_sigcont_resumes_once(tmp_path):
    """NM_FAULT_MODE=stop (design R35 F5): the process SIGSTOPs itself at the
    point; SIGCONT resumes it past the point, and it does not stop again."""
    p = _child(_CHILD, {"NM_FAULT_AT": "before_settle", "NM_FAULT_MODE": "stop"}, tmp_path)
    try:
        status = _wait_stopped(p.pid, timeout=60)
        assert status is not None, "child never stopped at the point"
        assert os.WIFSTOPPED(status) and os.WSTOPSIG(status) == signal.SIGSTOP
        time.sleep(0.2)                            # stays stopped
        assert p.poll() is None
        os.kill(p.pid, signal.SIGCONT)
        out, err = p.communicate(timeout=60)
    finally:
        if p.poll() is None:
            p.kill()
    assert p.returncode == 0, err
    assert out.split() == ["before", "middle", "after"]
    rec = [json.loads(x) for x in (tmp_path / "faults.jsonl").read_text().splitlines()]
    assert [r["event"] for r in rec] == ["fire", "resumed"]
    assert rec[0]["mode"] == "stop" and rec[0]["pid"] == p.pid


def test_fault_child_nonlocal_runs_through(tmp_path):
    p = _child(_CHILD, {"NM_FAULT_AT": "before_settle",
                        "NEPTUNE_ANALYTICS_ENDPOINT_URL": _TEAM_EP}, tmp_path)
    out, _err = p.communicate(timeout=60)
    assert p.returncode == 0 and out.split() == ["before", "middle", "after"]
    assert not (tmp_path / "faults.jsonl").exists()


def test_fault_fires_once_across_threads(armed, monkeypatch):
    """Eight threads hit the armed point together; exactly one fires.
    parse() is slowed so every thread is past the fast-path _fired check
    before any of them could set it."""
    log = armed("before_cas", mode="exit")
    real_parse = faults.parse
    monkeypatch.setattr(faults, "parse", lambda s: (time.sleep(0.1), real_parse(s))[1])
    gate = threading.Barrier(8)
    exits = []

    def hit():
        gate.wait()
        try:
            faults.fault_point("before_cas")
        except SystemExit as e:
            exits.append(e.code)

    ts = [threading.Thread(target=hit) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=10)
    assert exits == [137]
    assert [json.loads(x)["event"] for x in log.read_text().splitlines()] == ["fire"]


def test_fault_once_token_spans_processes(tmp_path):
    """With NM_FAULT_ONCE, the first process to reach the point fires and
    a later process with the same env (a replay attempt) runs through it."""
    env = {"NM_FAULT_AT": "before_settle", "NM_FAULT_MODE": "exit",
           "NM_FAULT_ONCE": str(tmp_path / "once")}
    first = _child(_CHILD, env, tmp_path)
    out1, err1 = first.communicate(timeout=60)
    assert first.returncode == 137, err1
    assert out1.split() == ["before"]
    second = _child(_CHILD, env, tmp_path)
    out2, err2 = second.communicate(timeout=60)
    assert second.returncode == 0, err2
    assert out2.split() == ["before", "middle", "after"]
    assert (tmp_path / "once").read_text() == str(first.pid)
    recs = [json.loads(x) for x in (tmp_path / "faults.jsonl").read_text().splitlines()]
    assert [(r["event"], r["pid"]) for r in recs] == [("fire", first.pid)]


# ═══ G tier: six cases through graph's client on the sidecar ═══════════

@pytest.fixture
def proxied_graph(local_graph, monkeypatch):
    """graph's own client, rebuilt to reach the sidecar through the proxy."""
    yield from _proxied(os.environ["NEPTUNE_ANALYTICS_ENDPOINT_URL"], monkeypatch)


def _proxied(upstream: str, monkeypatch):
    """proxied_graph's body. On exit the endpoint env is back on ``upstream``
    BEFORE the client is reset: monkeypatch is undone last (after
    disposable_scope's teardown), so leaving the env on the stopped proxy made
    the scope teardown rebuild its client against a dead port
    (test_hold_write_past_timeout: EndpointConnectionError)."""
    try:
        with FaultProxy(upstream) as proxy:
            monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", proxy.url)
            monkeypatch.setattr(G, "_client", None)
            monkeypatch.setattr(G, "_endpoint", None)
            yield proxy
    finally:
        monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", upstream)
        monkeypatch.setattr(G, "_client", None)       # never leave a client on the proxy port
        monkeypatch.setattr(G, "_endpoint", None)


def test_proxied_restores_endpoint_env_on_exit(local_env, monkeypatch):
    """The env var is the upstream again once the proxied body exits, so a
    later teardown (disposable_scope) reaches the graph, not the dead proxy."""
    with _Sidecar() as up:
        monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", up.url)
        gen = _proxied(up.url, monkeypatch)
        proxy = next(gen)
        assert os.environ["NEPTUNE_ANALYTICS_ENDPOINT_URL"] == proxy.url != up.url
        with pytest.raises(StopIteration):
            next(gen)
        assert os.environ["NEPTUNE_ANALYTICS_ENDPOINT_URL"] == up.url
        assert G._client is None and G._endpoint is None


def _direct(cypher: str, params: dict | None = None):
    client, gid = G._get_client()
    kw = {"graphIdentifier": gid, "queryString": cypher, "language": "OPEN_CYPHER"}
    if params:
        kw["parameters"] = params
    return json.loads(client.execute_query(**kw)["payload"].read()).get("results", [])


def test_refuses_nonlocal_upstream(local_graph):
    with pytest.raises(ProxyRefused):
        FaultProxy(_TEAM_EP).start()


def test_pause_is_outage(proxied_graph):
    assert G._raw_query("RETURN 1 AS x") == [{"x": 1}]
    proxied_graph.pause(5)
    with pytest.raises(Exception) as ei:
        _direct("RETURN 1 AS x")
    assert "connect" in str(ei.value).lower() or "closed" in str(ei.value).lower()
    assert proxied_graph.wait_resumed(timeout=10)
    assert _direct("RETURN 1 AS x") == [{"x": 1}]


def test_http_error_injection(proxied_graph):
    proxied_graph.http_error(409, {"__type": "ConflictException", "message": "Conflict"}, count=1)
    with pytest.raises(Exception) as ei:
        _direct("RETURN 1 AS x")
    assert type(ei.value).__name__ == "ConflictException" and G._is_conflict(ei.value)
    assert _direct("RETURN 1 AS x") == [{"x": 1}]


def test_injected_expired_token_is_credential_error(proxied_graph):
    """An injected expired token reaches graph's credential classifier
    through graph's own client; if it did not, the auth tests would have to
    use Stubber on the graph client."""
    proxied_graph.http_error(403, {"__type": "ExpiredTokenException",
                                   "message": "The security token included in the request is expired"})
    with pytest.raises(Exception) as ei:
        _direct("RETURN 1 AS x")
    assert G._is_credential_error(ei.value) is True


def test_request_counter(proxied_graph):
    before = proxied_graph.requests_total
    for _ in range(3):
        G._raw_query("RETURN 1 AS x")
    assert proxied_graph.requests_total - before == 3
    assert proxied_graph.rows_returned[-3:] == [1, 1, 1]


@pytest.fixture
def sidecar_scope(disposable_scope):
    """(scope IRI, IRI base) as the SIDECAR stores them. Requested before
    ``proxied_graph`` so it resolves while ``graph._endpoint`` is still the
    sidecar's (under the proxy, ``_iri`` would mint the proxy's base)."""
    return _scope_iri(disposable_scope), G._graph_endpoint()


def test_hold_write_past_timeout(sidecar_scope, proxied_graph):
    """The write commits while the client times out; a bounded id
    read afterwards finds the node AND its isPartOf edge to the disposable
    scope (the scope id is resolved to the full IRI, else the CREATE
    zero-rows); a non-matching request is forwarded unheld.
    (The v2 client's read timeout is 30 s; a 2 s client and a 6 s hold give
    the same shape in bounded time.)"""
    scope_iri, base = sidecar_scope
    nid, rows = _hold_write_case(proxied_graph, scope_iri, base,
                                 lambda q, p: G._raw_query(q, p), hold_s=6, timeout_s=2)
    assert rows == [{"id": nid, "scope": scope_iri}]
    t0 = time.monotonic()
    assert _direct("RETURN 1 AS x") == [{"x": 1}]  # unheld
    assert time.monotonic() - t0 < 2
