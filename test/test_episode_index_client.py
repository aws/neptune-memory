# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for neptune_memory.episode_index.client UDS HTTP client."""
import http.client
import http.server
import json
import os
import socket
import tempfile
import threading
import time
from unittest.mock import patch, MagicMock

import pytest

from neptune_memory.episode_index import client


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _UDSHandler(http.server.BaseHTTPRequestHandler):
    """Minimal HTTP handler for mock UDS server."""

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps([{"id": "ep1", "score": 0.9}]).encode())

    def do_POST(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"ok": True}).encode())

    def log_message(self, format, *args):
        pass  # suppress logs


def _start_uds_server(sock_path: str):
    """Start a UDS HTTP server that responds immediately (no poll delay)."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(sock_path)
    sock.listen(5)
    _stop = threading.Event()

    def _serve():
        sock.settimeout(0.1)
        while not _stop.is_set():
            try:
                conn, _ = sock.accept()
            except socket.timeout:
                continue
            data = b""
            conn.settimeout(0.5)
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            # Drain the full request body before responding. The client writes
            # a POST body in a separate send() after the headers; if the server
            # responds and closes the socket while that write is still in
            # flight, the connection resets and the client's getresponse()
            # fails. This races only under load (e.g. the build fleet), so the
            # server must consume Content-Length bytes before replying.
            header_blob, _, rest = data.partition(b"\r\n\r\n")
            content_length = 0
            for line in header_blob.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    content_length = int(line.split(b":", 1)[1].strip())
                    break
            body_bytes = rest
            while len(body_bytes) < content_length:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                body_bytes += chunk
            if b"POST" in data:
                body = json.dumps({"ok": True}).encode()
            else:
                body = json.dumps([{"id": "ep1", "score": 0.9}]).encode()
            resp = (f"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\n\r\n").encode() + body
            conn.sendall(resp)
            conn.close()

    t = threading.Thread(target=_serve, daemon=True)
    t.start()

    class _FakeServer:
        def shutdown(self):
            _stop.set()
            t.join(timeout=1)
            sock.close()

    return _FakeServer(), t


# ---------------------------------------------------------------------------
# Tests: daemon down (no socket)
# ---------------------------------------------------------------------------

class TestDaemonDown:
    def test_search_returns_empty_list(self, tmp_path):
        fake_sock = str(tmp_path / "nonexistent.sock")
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_INDEX_SOCK": fake_sock}):
            assert client.daemon_search(query="hello") == []

    def test_index_returns_false(self, tmp_path):
        fake_sock = str(tmp_path / "nonexistent.sock")
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_INDEX_SOCK": fake_sock}):
            assert client.daemon_index({"text": "hi"}) is False


# ---------------------------------------------------------------------------
# Tests: daemon up (mock UDS server)
# ---------------------------------------------------------------------------

class TestDaemonUp:
    @pytest.fixture(autouse=True)
    def _server(self, tmp_path):
        sock_path = str(tmp_path / "episode-index.sock")
        self.server, self.thread = _start_uds_server(sock_path)
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_INDEX_SOCK": sock_path}):
            yield
        self.server.shutdown()

    def test_search_returns_results(self):
        results = client.daemon_search(query="test")
        assert results == [{"id": "ep1", "score": 0.9}]

    def test_index_returns_true(self):
        assert client.daemon_index({"text": "hello"}) is True


# ---------------------------------------------------------------------------
# Tests: retry on ECONNREFUSED
# ---------------------------------------------------------------------------

class TestRetry:
    def test_retry_once_on_connrefused(self, tmp_path):
        sock_path = str(tmp_path / "episode-index.sock")
        call_count = {"n": 0}

        original_init = client._UDSConnection.__init__

        def patched_connect(self_conn):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise ConnectionRefusedError("refused")
            # On retry, connect normally
            socket_obj = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            socket_obj.connect(sock_path)
            socket_obj.settimeout(self_conn.timeout)
            self_conn.sock = socket_obj

        server, thread = _start_uds_server(sock_path)
        try:
            with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_INDEX_SOCK": sock_path}), \
                 patch.object(client._UDSConnection, "connect", patched_connect):
                results = client.daemon_search(query="retry")
                assert results == [{"id": "ep1", "score": 0.9}]
                assert call_count["n"] == 2
        finally:
            server.shutdown()


# ---------------------------------------------------------------------------
# Tests: connection always closed
# ---------------------------------------------------------------------------

class TestConnectionClosed:
    def test_close_called_on_error(self, tmp_path):
        fake_sock = str(tmp_path / "nonexistent.sock")
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_INDEX_SOCK": fake_sock}), \
             patch.object(client._UDSConnection, "close") as mock_close:
            client.daemon_search(query="fail")
            assert mock_close.called

    def test_close_called_on_success(self, tmp_path):
        sock_path = str(tmp_path / "episode-index.sock")
        server, thread = _start_uds_server(sock_path)
        closed = {"called": False}
        orig_close = http.client.HTTPConnection.close

        def tracking_close(self_conn):
            closed["called"] = True
            orig_close(self_conn)

        try:
            with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_INDEX_SOCK": sock_path}), \
                 patch.object(client._UDSConnection, "close", tracking_close):
                client.daemon_search(query="ok")
                assert closed["called"]
        finally:
            server.shutdown()
