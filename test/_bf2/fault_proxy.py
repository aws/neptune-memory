# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fault proxy between the test process and the local Neptune sidecar.

A pure-Python asyncio proxy (the CI image has no proxy binary). It replaces
"stop the container", which a test cannot do when the sidecar runs outside
its own process tree. A test starts it on the sidecar's URL and points the code under
test at the proxy instead::

    with FaultProxy(os.environ["NEPTUNE_ANALYTICS_ENDPOINT_URL"]) as proxy:
        monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", proxy.url)
        proxy.http_error(403, {"__type": "ExpiredTokenException"})
        ...

It speaks just enough HTTP/1.1 to see request and response boundaries (the
sidecar runs with ``SERVER_SSL_ENABLED=false``; the graph client sends one
``Content-Length`` request at a time per connection), so it can answer a
request itself, hold a response back, or drop a connection between requests.
Each forwarded request gets its own upstream connection. Not supported:
``Expect: 100-continue`` (the proxy waits for the body and never sends
``100 Continue``, so such a client hangs; botocore does not send it for
neptune-graph).

**Local only.** ``start()`` refuses (``ProxyRefused``) unless
BOTH the upstream URL is a loopback HTTP URL by the host rule of
``graph._is_local_endpoint`` (``localhost``/``127.0.0.1``/``::1``; ``0.0.0.0``
is not local) AND the process's own configured endpoint passes
``graph._is_local_endpoint()`` itself. The listener binds ``127.0.0.1`` only.

**Controls** (thread-safe; each takes effect from the next request):

* ``pause(seconds)`` — an outage: closes the listener and resets every live
  connection, then listens again on the SAME port after ``seconds``
  (``resume()`` ends it early; ``wait_resumed()`` blocks until listening).
* ``latency(ms)`` — delays every request before it is forwarded.
* ``reset_after(n, count=1)`` — forwards ``n`` more requests, then resets the
  connection of the next ``count`` requests WITHOUT forwarding them (nothing
  reaches the sidecar), then forwards again. Only FORWARDED requests count
  toward ``n``: one answered by ``http_error`` does not, and an armed ``http_error`` answers before a due reset.
* ``http_error(status, body, count=1)`` — answers the next ``count`` requests
  itself with ``status`` and the JSON ``body`` (its ``__type`` is also sent as
  ``x-amzn-ErrorType``, which botocore reads), without forwarding them.
* ``hold_write(match, seconds, count=1)`` — the next ``count`` requests whose
  body contains ``match`` are forwarded at once, but their responses are
  withheld for ``seconds``: the write commits while the client times out
  (design R19 v3.3 "verify after timeout"). ``seconds=None`` withholds until
  ``release()`` ("hold until event", e.g. the r35_off c_fence rows' "until
  the second writer's request has been sent"); ``count=None`` holds every
  match until ``clear()``. The default is ``count=1``, like ``http_error``
  and ``reset_after``, so a later by-id verify read
  that happens to contain ``match`` is not held too.
* ``release()`` — delivers every response currently withheld by
  ``hold_write`` now (timed or not), including one whose request was matched
  but is still waiting on the upstream. It does not
  disarm a hold: the next match is held until the next ``release()``;
  ``clear()`` disarms.
* ``clear()`` — removes every fault above (a running pause is not ended;
  use ``resume()``).

**Reporting.** ``requests_total``, ``requests_by_path``, ``bytes_total``
(request + response bytes through the proxy), ``rows_returned`` (one entry
per forwarded response: ``len(results)``, ``None`` when the body is not a
JSON ``results`` list) and ``injected`` (one dict per fault applied, in
order: ``{"kind": "http_error"|"reset"|"hold", ...}``).
"""
from __future__ import annotations

import asyncio
import json
import socket
import struct
import threading
from urllib.parse import urlparse

# graph._is_local_endpoint's host rule. Pinned against the predicate itself by
# test_bf2_fault_proxy::test_proxy_upstream_rule_matches_graph_predicate.
_LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")
_LISTEN_HOST = "127.0.0.1"


class ProxyRefused(RuntimeError):
    """The proxy would reach, or run beside, a non-local graph."""


def _url_is_local(url: str) -> bool:
    try:
        u = urlparse(url)
        return u.scheme == "http" and u.hostname in _LOOPBACK_HOSTS
    except Exception:
        return False


def _abort(writer: asyncio.StreamWriter) -> None:
    """Close with RST (SO_LINGER 0): the peer sees a reset, not a clean EOF."""
    try:
        sock = writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    except OSError:
        pass
    writer.transport.abort()


def _headers(head: bytes) -> tuple[str, dict]:
    lines = head.decode("latin-1").split("\r\n")
    hdrs = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            hdrs[k.strip().lower()] = v.strip()
    return lines[0], hdrs


async def _read_body(reader: asyncio.StreamReader, hdrs: dict, status: int | None = None):
    """Return (raw bytes as sent, decoded body, keep_alive)."""
    if status is not None and (100 <= status < 200 or status in (204, 304)):
        return b"", b"", True
    if "chunked" in hdrs.get("transfer-encoding", "").lower():
        raw, data = bytearray(), bytearray()
        while True:
            line = await reader.readuntil(b"\r\n")
            raw += line
            size = int(line.split(b";")[0].strip() or b"0", 16)
            if size == 0:
                while True:                       # trailers, then the blank line
                    t = await reader.readuntil(b"\r\n")
                    raw += t
                    if t == b"\r\n":
                        break
                return bytes(raw), bytes(data), True
            chunk = await reader.readexactly(size + 2)
            raw += chunk
            data += chunk[:-2]
    if "content-length" in hdrs:
        body = await reader.readexactly(int(hdrs["content-length"]))
        return body, body, True
    if status is None:                            # a request with no body
        return b"", b"", True
    body = await reader.read()                    # response delimited by EOF
    return body, body, False


def _rows(body: bytes):
    try:
        res = json.loads(body).get("results")
    except (ValueError, AttributeError):
        return None
    return len(res) if isinstance(res, list) else None


class FaultProxy:
    def __init__(self, upstream_url: str):
        self.upstream_url = upstream_url
        self.url: str | None = None
        self.port: int | None = None
        self.listen_host = _LISTEN_HOST
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._server: asyncio.base_events.Server | None = None
        self._live: set = set()
        self._tasks: set = set()                  # running _handle tasks
        self._listening = threading.Event()
        self._resume_handle = None
        self._release_evt: asyncio.Event | None = None   # created on the loop
        # Bumped by release() under _lock. A held request records the
        # generation when it is MATCHED (_decide, at arrival); if a release
        # lands before its response is back from the upstream, the
        # generation has moved and it is delivered at once instead of
        # waiting on the fresh event.
        self._release_gen = 0
        self._reset_counters()
        self._clear_faults()

    # ── lifecycle ─────────────────────────────────────────────────────
    def start(self) -> str:
        if not _url_is_local(self.upstream_url):
            raise ProxyRefused(f"fault proxy refused: non-local upstream {self.upstream_url!r} "
                               "(tests run only against the local sidecar)")
        from neptune_memory import graph as _graph
        if not _graph._is_local_endpoint():
            raise ProxyRefused("fault proxy refused: the configured endpoint is not local "
                               "(graph._is_local_endpoint() is False)")
        u = urlparse(self.upstream_url)
        self._up_host, self._up_port = u.hostname, u.port or 80
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="bf2-fault-proxy",
                                        daemon=True)
        self._thread.start()
        self._call(self._listen(0))
        self.url = f"http://localhost:{self.port}"
        return self.url

    def stop(self) -> None:
        if self._loop is None:
            return
        self._call(self._shutdown())
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)
        self._loop.close()
        self._loop = None

    def __enter__(self) -> "FaultProxy":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    def _call(self, coro, timeout: float = 10):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)

    async def _listen(self, port: int) -> None:
        self._server = await asyncio.start_server(self._handle, self.listen_host, port,
                                                  reuse_address=True)
        self.port = self._server.sockets[0].getsockname()[1]
        self._listening.set()

    async def _shutdown(self) -> None:
        """Close everything, then cancel and reap every handler task, so
        closing the loop leaves none pending."""
        await self._close_all()
        tasks = [t for t in self._tasks if not t.done()]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    async def _close_all(self) -> None:
        self._listening.clear()
        if self._resume_handle is not None:
            self._resume_handle.cancel()
            self._resume_handle = None
        if self._server is not None:
            self._server.close()
            self._server = None
        for w in list(self._live):
            _abort(w)
        self._live.clear()

    # ── controls ──────────────────────────────────────────────────────
    def pause(self, seconds: float) -> None:
        def _spawn_listen() -> None:
            # Tracked in _tasks so _shutdown() cancels and reaps a re-listen
            # still in flight when stop() runs (otherwise asyncio warns
            # 'Task was destroyed but it is pending').
            self._resume_handle = None
            t = self._loop.create_task(self._listen(self.port))
            self._tasks.add(t)
            t.add_done_callback(self._tasks.discard)

        async def _pause():
            await self._close_all()
            self._resume_handle = self._loop.call_later(seconds, _spawn_listen)
        self._call(_pause())

    def resume(self) -> None:
        async def _resume():
            if self._resume_handle is not None:
                self._resume_handle.cancel()
                self._resume_handle = None
            if self._server is None:
                await self._listen(self.port)
        self._call(_resume())

    def wait_resumed(self, timeout: float | None = None) -> bool:
        return self._listening.wait(timeout)

    def latency(self, ms: float) -> None:
        with self._lock:
            self._latency_s = max(0.0, ms / 1000.0)

    def reset_after(self, n: int, count: int = 1) -> None:
        with self._lock:
            self._reset = [int(n), int(count)]

    def http_error(self, status: int, body, count: int = 1) -> None:
        if not isinstance(body, (bytes, str)):
            body = json.dumps(body)
        raw = body.encode() if isinstance(body, str) else body
        try:
            etype = json.loads(raw).get("__type")
        except (ValueError, AttributeError):
            etype = None
        with self._lock:
            self._error = [int(status), raw, etype, int(count)]

    def hold_write(self, match: str, seconds: float | None, count: int | None = 1) -> None:
        with self._lock:
            self._hold = [match.encode() if isinstance(match, str) else match,
                          None if seconds is None else float(seconds), count]

    def release(self) -> None:
        with self._lock:
            self._release_gen += 1                # releases holds matched so far, even upstream

        async def _release():
            if self._release_evt is not None:
                self._release_evt.set()           # wakes every response held so far
            self._release_evt = asyncio.Event()   # later holds wait on a fresh one
        self._call(_release())

    async def _withhold(self, seconds: float | None, gen: int) -> None:
        # Runs on the loop, as _release does, so the check and the wait
        # cannot interleave with the event swap: a gen still current here
        # means _release has not run yet and will set the event awaited.
        with self._lock:
            if self._release_gen != gen:
                return                            # released while upstream-bound
        if self._release_evt is None:
            self._release_evt = asyncio.Event()
        try:
            await asyncio.wait_for(self._release_evt.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    def clear(self) -> None:
        with self._lock:
            self._clear_faults()

    def _clear_faults(self) -> None:
        self._latency_s = 0.0
        self._reset = None
        self._error = None
        self._hold = None

    def _reset_counters(self) -> None:
        self.requests_total = 0
        self.requests_by_path: dict[str, int] = {}
        self.bytes_total = 0
        self.rows_returned: list = []
        self.injected: list[dict] = []

    # ── the per-connection loop ───────────────────────────────────────
    def _decide(self, path: str, body: bytes, nbytes: int):
        """Count the request and pick its fault, atomically."""
        with self._lock:
            self.requests_total += 1
            self.requests_by_path[path] = self.requests_by_path.get(path, 0) + 1
            self.bytes_total += nbytes
            if self._error is not None:
                status, raw, etype, _n = self._error
                self._error[3] -= 1
                if self._error[3] <= 0:
                    self._error = None
                self.injected.append({"kind": "http_error", "status": status, "path": path})
                return ("error", status, raw, etype)
            if self._reset is not None:               # only forwarded requests count
                if self._reset[0] > 0:
                    self._reset[0] -= 1
                else:
                    self._reset[1] -= 1
                    if self._reset[1] <= 0:
                        self._reset = None
                    self.injected.append({"kind": "reset", "path": path})
                    return ("reset",)
            held, hold = False, None
            if self._hold is not None and self._hold[0] in body:
                held, hold = True, (self._hold[1], self._release_gen)
                if self._hold[2] is not None:
                    self._hold[2] -= 1
                    if self._hold[2] <= 0:
                        self._hold = None
                self.injected.append({"kind": "hold", "seconds": hold[0], "path": path})
            return ("forward", self._latency_s, held, hold)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._live.add(writer)
        self._tasks.add(asyncio.current_task())
        up_r = up_w = None
        try:
            while True:
                try:
                    head = await reader.readuntil(b"\r\n\r\n")
                except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
                    return
                reqline, hdrs = _headers(head)
                raw, body, keep = await _read_body(reader, hdrs)
                conn = hdrs.get("connection", "").lower()
                keep = keep and not (conn == "close" or (reqline.endswith("HTTP/1.0")
                                                         and conn != "keep-alive"))
                parts = reqline.split(" ")
                path = (parts[1] if len(parts) > 1 else "/").split("?")[0]
                act = self._decide(path, body, len(head) + len(raw))
                if act[0] == "reset":
                    _abort(writer)
                    return
                if act[0] == "error":
                    _s, status, eraw, etype = act
                    extra = f"x-amzn-ErrorType: {etype}\r\n" if etype else ""
                    resp = (f"HTTP/1.1 {status} Injected\r\nContent-Type: application/json\r\n"
                            f"{extra}Content-Length: {len(eraw)}\r\n\r\n").encode() + eraw
                    with self._lock:
                        self.bytes_total += len(resp)
                    writer.write(resp)
                    await writer.drain()
                    if not keep:
                        return
                    continue
                _f, delay, held, hold = act
                if delay:
                    await asyncio.sleep(delay)
                # A fresh upstream connection per request:
                # reusing one across a kept-alive client connection turns the
                # sidecar's idle-socket close into a ConnectionClosedError
                # nobody injected. It is loopback, so the cost is negligible.
                up_r, up_w = await asyncio.open_connection(self._up_host, self._up_port)
                up_w.write(head + raw)
                await up_w.drain()
                rhead = await up_r.readuntil(b"\r\n\r\n")
                status_line, rhdrs = _headers(rhead)
                try:
                    status = int(status_line.split(" ")[1])
                except (IndexError, ValueError):
                    status = None
                rraw, rbody, rkeep = await _read_body(up_r, rhdrs, status)
                conn = rhdrs.get("connection", "").lower()
                if conn == "close" or (status_line.startswith("HTTP/1.0") and conn != "keep-alive"):
                    rkeep = False                     # the client was told this connection ends
                up_w.close()
                up_r = up_w = None
                with self._lock:
                    self.bytes_total += len(rhead) + len(rraw)
                    self.rows_returned.append(_rows(rbody))
                if held:
                    await self._withhold(*hold)
                writer.write(rhead + rraw)
                await writer.drain()
                if not (keep and rkeep):
                    return
        except (ConnectionError, asyncio.IncompleteReadError, OSError):
            return
        finally:
            self._live.discard(writer)
            self._tasks.discard(asyncio.current_task())
            for w in (writer, up_w):
                if w is not None:
                    try:
                        w.close()
                    except Exception:
                        pass
