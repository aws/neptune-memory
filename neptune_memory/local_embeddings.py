# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Pinned local embeddings. No cloud fallback and no automatic model downloads.

Endpoint and CPU/GPU placement are machine-local. The canonical configuration
identity is shared in GraphVersion so different writers cannot mix spaces.
"""
from __future__ import annotations

import ipaddress
import json
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

from neptune_memory.embedding_providers import (
    DIMENSIONS, EmbeddingError, config_digest, require_fields, validate_vector,
)

DEFAULT_ENDPOINT = "http://127.0.0.1:11434"
#: Seconds to wait on the local runtime per request (urllib applies one
#: timeout to connect and to each read). Embedding runs inside agent hooks with
#: short budgets, so a stalled runtime must fail quickly.
READ_TIMEOUT_ENV = "NEPTUNE_MEMORY_OLLAMA_TIMEOUT"
DEFAULT_READ_TIMEOUT = 10.0
#: How long a verified runtime version is trusted. The model digest is
#: checked before every embedding request.
VERIFY_TTL = 60.0
#: Set to 1 to allow http://host.docker.internal:<port> (Ollama on the Docker
#: host, from inside a container). That name is not a loopback address, so it
#: is refused unless this is set and the name resolves to private addresses.
DOCKER_HOST_ENV = "NEPTUNE_MEMORY_OLLAMA_ALLOW_DOCKER_HOST"
_DOCKER_HOST = "host.docker.internal"
#: Where Docker Desktop's host address lives. ipaddress's is_private is wider
#: (it includes documentation and reserved ranges), so the networks are named.
_LAN_NETWORKS = tuple(ipaddress.ip_network(n) for n in
                      ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"))
_FIELDS = ("schema_version", "provider", "model", "model_digest", "dimensions", "context_length",
           "max_utf8_bytes", "query_instruction", "normalization", "ollama_version")


class LocalEmbeddingError(EmbeddingError):
    pass


def _fail(field, message):
    raise LocalEmbeddingError(f"ollama embedding configuration: {field} {message}")


def validate_local_config(config: dict) -> None:
    """Every field of a pinned local model configuration, each named on failure."""
    try:
        require_fields("ollama", config, _FIELDS)
    except EmbeddingError as exc:
        raise LocalEmbeddingError(str(exc)) from exc
    if config["provider"] != "ollama":
        _fail("provider", f"must be 'ollama', got {config['provider']!r}")
    if type(config["schema_version"]) is not int or config["schema_version"] not in (1, 2):
        _fail("schema_version", f"must be 1 or 2, got {config['schema_version']!r}")
    if type(config["dimensions"]) is not int or config["dimensions"] != DIMENSIONS:
        _fail("dimensions", f"must be {DIMENSIONS}, got {config['dimensions']!r}")
    if type(config["context_length"]) is not int or not 1 <= config["context_length"] <= 32768:
        _fail("context_length", f"must be an integer from 1 to 32768, got {config['context_length']!r}")
    if type(config["max_utf8_bytes"]) is not int or not 1 <= config["max_utf8_bytes"] <= 8000:
        _fail("max_utf8_bytes", f"must be an integer from 1 to 8000, got {config['max_utf8_bytes']!r}")
    if config["normalization"] != "l2":
        _fail("normalization", f"must be 'l2', got {config['normalization']!r}")
    if not isinstance(config["query_instruction"], str):
        _fail("query_instruction", "must be a string")
    if len(config["query_instruction"].encode("utf-8")) + 20 >= config["max_utf8_bytes"]:
        _fail("query_instruction", "leaves no room for the query within max_utf8_bytes")
    if config["schema_version"] == 1 and (config["context_length"] != 8192 or config["max_utf8_bytes"] != 8000):
        _fail("schema_version", "1 (the original Qwen contract) requires context_length 8192 and max_utf8_bytes 8000")
    for key in ("model", "ollama_version"):
        if not isinstance(config[key], str) or not config[key].strip():
            _fail(key, "must be pinned to a non-empty string")
    digest = config["model_digest"]
    if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        _fail("model_digest", "must be a complete lowercase SHA256")


def _addresses(host: str) -> list:
    """Every address ``host`` resolves to (an IP literal resolves to itself)."""
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    return [ipaddress.ip_address(info[4][0].split("%", 1)[0]) for info in infos]


def check_endpoint(url: str, allow_docker_host=None) -> str:
    """A local HTTP endpoint with a port and no credentials, path or query.

    The host must be loopback: an IP literal such as 127.0.0.1 or ::1, or a
    name (localhost) whose every address is loopback, so text never leaves
    the machine in clear text. host.docker.internal is accepted only with
    NEPTUNE_MEMORY_OLLAMA_ALLOW_DOCKER_HOST=1, and only while every address it
    resolves to is private or loopback. ``allow_docker_host`` None reads that
    setting from the environment."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        port, parts = None, None
    if (parts is None or parts.scheme != "http" or not parts.hostname
            or parts.username or parts.password or parts.path not in ("", "/")
            or parts.query or parts.fragment or port is None or not 1 <= port <= 65535):
        raise LocalEmbeddingError(f"Local embedding endpoint {url!r} must be http://<loopback address>:<port> "
                                  "(port 1 to 65535), with no credentials or path")
    host = parts.hostname
    addresses = _addresses(host)
    if allow_docker_host is None:
        allow_docker_host = os.environ.get(DOCKER_HOST_ENV) == "1"
    if host == _DOCKER_HOST and allow_docker_host:
        ok = bool(addresses) and all(a.is_loopback or any(a in net for net in _LAN_NETWORKS)
                                     for a in addresses)
        wanted = "private (RFC 1918 or fc00::/7) or loopback"
    else:
        ok = bool(addresses) and all(a.is_loopback for a in addresses)
        wanted = "loopback"
    if not ok:
        hint = (f" ({_DOCKER_HOST} needs {DOCKER_HOST_ENV}=1)" if host == _DOCKER_HOST
                and not allow_docker_host else "")
        raise LocalEmbeddingError(f"Local embedding endpoint {url!r}: {host} must resolve only to "
                                  f"{wanted} addresses, got {[str(a) for a in addresses] or 'none'}{hint}")
    return url.rstrip("/")


def read_num_gpu(value):
    """NEPTUNE_MEMORY_OLLAMA_NUM_GPU as an int, or None when unset."""
    if value is None or value == "":
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    try:
        return int(value, 10)
    except (TypeError, ValueError):
        raise LocalEmbeddingError(f"NEPTUNE_MEMORY_OLLAMA_NUM_GPU must be an integer, got {value!r}") from None


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Whatever answers on the local port must not send a request elsewhere:
    the pinned digest and the embedded text stay with that endpoint."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise LocalEmbeddingError(f"Local Ollama redirected {urllib.parse.urlsplit(req.full_url).path} "
                                  f"(HTTP {code}); redirects are refused")


def read_timeout(value) -> float:
    if not value:
        return DEFAULT_READ_TIMEOUT
    try:
        seconds = float(value)
    except ValueError:
        seconds = 0.0
    if not 0 < seconds <= 600:
        raise LocalEmbeddingError(f"{READ_TIMEOUT_ENV} must be a number of seconds from 0 to 600, got {value!r}")
    return seconds


def identity_for(config: dict) -> str:
    # Schema 1 keeps the namespace of graphs created before schema 2 existed.
    namespace = "ollama:qwen3-embedding-0.6b:" if config["schema_version"] == 1 else "ollama:"
    return namespace + config_digest(config)


class LocalEmbedder:
    def __init__(self, config, endpoint=None, num_gpu=None):
        validate_local_config(config)
        self.config = dict(config)
        self.identity = identity_for(self.config)
        self.endpoint = check_endpoint(endpoint or os.environ.get("NEPTUNE_MEMORY_OLLAMA_URL") or DEFAULT_ENDPOINT)
        self.num_gpu = read_num_gpu(num_gpu if num_gpu is not None
                                    else os.environ.get("NEPTUNE_MEMORY_OLLAMA_NUM_GPU"))
        self.read_timeout = read_timeout(os.environ.get(READ_TIMEOUT_ENV))
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirects())
        self._verified_at = None

    def _request(self, path, payload=None):
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.endpoint+path, data=data, headers={"Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=self.read_timeout) as response:
                raw = response.read(4*1024*1024+1)
            if len(raw) > 4*1024*1024:
                raise LocalEmbeddingError("Ollama response exceeded the size limit")
            result = json.loads(raw)
        except urllib.error.HTTPError as exc:
            # Do not echo the request text or arbitrary service response bodies.
            raise LocalEmbeddingError(f"Ollama returned HTTP {exc.code} for {path}; check the model and input limits") from exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise LocalEmbeddingError(f"Local Ollama at {self.endpoint} unavailable or returned invalid JSON "
                                      f"({type(exc).__name__}); start Ollama and check the configured model") from exc
        if not isinstance(result, dict) or result.get("error"):
            raise LocalEmbeddingError(f"Ollama returned an invalid response for {path}")
        return result

    def pull_command(self) -> str:
        """The command that installs the pinned model (check its digest after)."""
        return f"ollama pull {self.config['model']}"

    def _verify_version(self):
        version = self._request("/api/version").get("version")
        if version != self.config["ollama_version"]:
            raise LocalEmbeddingError(f"Ollama version mismatch: expected {self.config['ollama_version']}, got {version}; validate a coordinated runtime upgrade first")
        self._verified_at = time.monotonic()
        return version

    def _verify_digest(self):
        entries = self._request("/api/tags").get("models", [])
        if not isinstance(entries, list):
            entries = []
        model = next((m for m in entries if isinstance(m, dict) and m.get("name") == self.config["model"]), None)
        if model is None or model.get("digest") != self.config["model_digest"]:
            raise LocalEmbeddingError(f"Pinned model {self.config['model']} missing or digest mismatch "
                                      f"(expected {self.config['model_digest']}); run `{self.pull_command()}` "
                                      "and check that `ollama list` shows that digest before writing vectors")
        return model["digest"]

    def verify_model(self):
        version = self._verify_version()
        digest = self._verify_digest()
        return {"identity": self.identity, "model": self.config["model"], "digest": digest, "ollama_version": version}

    def _verify(self):
        """The runtime version once per VERIFY_TTL; the model digest every time,
        because requests pick the model by name and a re-pull changes the build."""
        if self._verified_at is None or time.monotonic() - self._verified_at > VERIFY_TTL:
            self._verify_version()
        self._verify_digest()

    def prepare(self, text, purpose="document"):
        if not isinstance(text, str) or not text.strip():
            raise LocalEmbeddingError("Embedding input must be non-empty text")
        if purpose not in {"document", "query"}:
            raise LocalEmbeddingError(f"Embedding purpose must be document or query, got {purpose!r}")
        instructed = self.config["schema_version"] == 1 or self.config["query_instruction"]
        prefix = f"Instruct: {self.config['query_instruction']}\nQuery: " if purpose == "query" and instructed else ""
        # Fixed byte bound avoids token overflow even for non-Latin text. UTF-8
        # is cut only at a complete code point. The prefix is inside the bound.
        return (prefix+text).encode("utf-8")[:self.config["max_utf8_bytes"]].decode("utf-8", errors="ignore")

    def embed(self, text, purpose="document"):
        return self.embed_many([text], purpose)[0]

    def embed_many(self, texts, purpose="document"):
        if not texts or len(texts) > 32:
            raise LocalEmbeddingError("Embedding batches must contain 1 to 32 inputs")
        prepared = [self.prepare(text, purpose) for text in texts]
        # The runtime version is re-verified once per VERIFY_TTL; the model
        # digest before every request (one local /api/tags call).
        self._verify()
        options = {"num_ctx": self.config["context_length"]}
        if self.num_gpu is not None:
            options["num_gpu"] = self.num_gpu
        try:
            result = self._request("/api/embed", {"model": self.config["model"], "input": prepared,
                "dimensions": self.config["dimensions"], "truncate": False, "keep_alive": "10m",
                "options": options})
        except LocalEmbeddingError:
            self._verified_at = None   # re-verify the runtime and model next time
            raise
        vectors = result.get("embeddings")
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise LocalEmbeddingError("Ollama returned the wrong number of embeddings")
        try:
            return [validate_vector(vector, self.config["dimensions"], normalize=True) for vector in vectors]
        except EmbeddingError as exc:
            raise LocalEmbeddingError(str(exc)) from exc
