# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Episode index daemon client — UDS HTTP over Unix domain socket.

Configuration:
    NEPTUNE_MEMORY_EPISODE_INDEX_SOCK — explicit socket path (preferred)
    XDG_RUNTIME_DIR — used to derive default socket path
    Fallback: ~/.local/share/neptune-memory/episode-index.sock

The daemon index is a derived cache. JSONL is the source of truth.
daemon_index() is best-effort; failure means the daemon catches up on restart.
"""
import http.client
import json
import os
import re
import socket
import sys
import time
import urllib.parse

from neptune_memory.vocab import MEMORY_EPISODE

# Duplicated from daemon.py, which imports the optional tantivy extra.
_BARE_SCOPE_RE = re.compile(r"^S-[a-f0-9]{8}$")
_BARE_ORG_RE = re.compile(r"^ORG-[a-f0-9]{8}$")

# Bound the response so a malfunctioning or hostile daemon cannot exhaust this
# process (the socket path is overridable via NEPTUNE_MEMORY_EPISODE_INDEX_SOCK).
# The bound is well above any legitimate reply: the daemon clamps limit to 500
# hits of up to 3 x 10_000 chars = ~14.3 MiB worst case. The original defect was
# not the cap but that exceeding it produced truncated, invalid JSON which
# json.loads turned into an exception that was swallowed to [] — silently losing
# the whole lexical arm. Exceeding this bound is now reported, not hidden.
_MAX_RESPONSE_BYTES = 32 * 1024 * 1024

# Per-field text sent for indexing (storage keeps all of it). The daemon
# imports this and derives its /index body bound from it: one source.
INDEX_TEXT_LEN = 1_000_000
_INDEX_TEXT_LEN = INDEX_TEXT_LEN


def _read_bounded(resp, what: str) -> bytes | None:
    """Read a response body under a hard bound. None means over-limit."""
    body = resp.read(_MAX_RESPONSE_BYTES + 1)
    if len(body) > _MAX_RESPONSE_BYTES:
        print(f"[neptune-memory] episode-index {what} response exceeded "
              f"{_MAX_RESPONSE_BYTES} bytes and was discarded; the lexical arm "
              f"is degraded for this call", file=sys.stderr)
        return None
    return body

_TIMEOUT = 0.5
# POST /index timeout. The daemon serializes commits (~55 ms each), so under
# concurrent posters a request can queue behind many commits; 0.5 s produced
# spurious index_failed. Turns take 20-30 s, so 5 s is well
# inside budget. Search keeps _TIMEOUT.
_INDEX_TIMEOUT = 5.0
_RETRY_BACKOFF = 0.1


def _sock_path() -> str:
    """Resolve daemon socket path from explicit config or convention.

    Priority:
        1. NEPTUNE_MEMORY_EPISODE_INDEX_SOCK env var (explicit)
        2. $XDG_RUNTIME_DIR/neptune-memory/episode-index.sock
        3. ~/.local/share/neptune-memory/episode-index.sock
    """
    explicit = os.environ.get("NEPTUNE_MEMORY_EPISODE_INDEX_SOCK")
    if explicit:
        return explicit
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        return os.path.join(runtime, "neptune-memory", "episode-index.sock")
    return os.path.join(
        os.path.expanduser("~"), ".local", "share", "neptune-memory", "episode-index.sock"
    )


# ── Adapter: JSON-LD → daemon flat schema ────────────────────────────


def _normalize_audience(value: str) -> str:
    """Normalize audience to canonical short form ``actor/ORG-xxxxxxxx``.

    Accepted inputs (§3.4):
      - Full IRI:  ``https://…/actor/ORG-xxxxxxxx`` → ``actor/ORG-xxxxxxxx``
      - Short path: ``actor/ORG-xxxxxxxx``          → unchanged
      - Bare id:    ``ORG-xxxxxxxx``                 → ``actor/ORG-xxxxxxxx``

    Returns empty string for non-matching or empty values.
    """
    if not value:
        return ""
    if "/actor/" in value:
        tail = value.split("/actor/")[-1]
        return "actor/" + tail if _BARE_ORG_RE.match(tail) else ""
    if _BARE_ORG_RE.match(value):
        return "actor/" + value
    if value.startswith("actor/ORG-"):
        tail = value.split("actor/", 1)[-1]
        return value if _BARE_ORG_RE.match(tail) else ""
    return ""


def jsonld_to_index_doc(doc: dict) -> dict:
    """Translate a JSON-LD episode (JSONL format) to daemon index format.

    Handles both prefixed keys (from stop hook JSONL) and compacted keys
    (from EpisodeCreate @context resolution).

    Input (from stop hook / episode_write):
        {"@id": "episode/E-xxx", "dcterms:created": "...", "dcterms:description": "...",
         "dcterms:abstract": "...", "memory:session_id": "...", "memory:scope_id": "...",
         "as:audience": "actor/ORG-xxx"}

    Output (daemon POST /index):
        {"episode_id": "episode/E-xxx", "created": "...", "description": "...",
         "abstract": "...", "session_id": "...", "scope_id": "...", "cwd": "...",
         "audience": "actor/ORG-xxx"}
    """
    def _get(prefixed, compacted):
        return doc.get(prefixed, "") or doc.get(compacted, "")

    # Normalize @id to short form (episode/E-xxx) — JSONL stores full IRIs
    raw_id = doc.get("@id", "") or doc.get("id", "")
    if "/episode/" in raw_id:
        episode_id = "episode/" + raw_id.split("/episode/")[-1]
    else:
        episode_id = raw_id

    # Normalize scope_id to the path form GraphSearch queries. EpisodeCreate
    # writes its argument verbatim, so all three accepted forms arrive here.
    raw_scope = _get("memory:scope_id", "scope_id") or doc.get("dcterms:isPartOf", "")
    if "/scope/" in raw_scope:
        scope_id = "scope/" + raw_scope.split("/scope/")[-1]
    elif _BARE_SCOPE_RE.match(raw_scope):
        scope_id = "scope/" + raw_scope
    else:
        scope_id = raw_scope

    return {
        "episode_id": episode_id,
        "created": _get("dcterms:created", "created"),
        "description": _get("dcterms:description", "description")[:_INDEX_TEXT_LEN],
        "abstract": _get("dcterms:abstract", "abstract")[:_INDEX_TEXT_LEN],
        "agent_response": _get("memory:agentResponse", "agentResponse")[:_INDEX_TEXT_LEN],
        "session_id": _get("memory:session_id", "session_id"),
        "scope_id": scope_id,
        "cwd": _get("memory:cwd_slug", "cwd"),
        "audience": _normalize_audience(_get("as:audience", "audience")),
    }


# ── UDS HTTP transport ───────────────────────────────────────────────

class _UDSConnection(http.client.HTTPConnection):
    """HTTPConnection subclass that connects over a Unix domain socket."""

    def __init__(self, sock_path: str, timeout: float = _TIMEOUT):
        super().__init__("localhost", timeout=timeout)
        self._sock_path = sock_path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._sock_path)
        self.sock = sock


# ── Public API ───────────────────────────────────────────────────────

def daemon_search(query="", since=None, until=None, scope_id=None, session_id=None, cwd=None, audience=None, limit=20) -> list[dict]:
    """Query the episode index daemon. Returns [] on connection failure."""
    params = {"q": query, "limit": str(limit)}
    if since:
        params["since"] = since
    if until:
        params["until"] = until
    # scope_id may be a single id or an iterable of walk-expanded ids. Repeated
    # query params keep the daemon's pushdown authoritative, so its `limit`
    # applies to in-scope docs rather than being filled by out-of-scope ones.
    scope_list = []
    if scope_id:
        scope_list = [scope_id] if isinstance(scope_id, str) else [s for s in scope_id if s]
    if session_id:
        params["session_id"] = session_id
    if cwd:
        params["cwd"] = cwd
    if audience:
        norm = _normalize_audience(audience)
        if norm:
            params["audience"] = norm
        else:
            # Invalid non-empty audience: return empty to prevent cross-room leak
            return []
    pairs = list(params.items()) + [("scope_id", sid) for sid in scope_list]
    path = "/search?" + urllib.parse.urlencode(pairs)

    conn = _UDSConnection(_sock_path())
    try:
        for attempt in range(2):
            try:
                conn.request("GET", path)
                resp = conn.getresponse()
                body = _read_bounded(resp, "search")
                if body is None:
                    return []
                if resp.status != 200:
                    # 4xx/5xx bodies are JSON error objects or plain text. Both
                    # used to reach json.loads and raise out of GraphSearch;
                    # fail open to [] like every other daemon failure.
                    return []
                data = json.loads(body)
                return data if isinstance(data, list) else []
            except ConnectionRefusedError:
                if attempt == 0:
                    time.sleep(_RETRY_BACKOFF)
                    conn.close()
                    conn = _UDSConnection(_sock_path())
                    continue
                return []
            except (OSError, http.client.HTTPException, json.JSONDecodeError, ValueError):
                return []
    finally:
        conn.close()
    return []


def _record_413(episode_id: str, size: int) -> None:
    """Count an index refusal (old daemon, 64KB bound) in an owner-only log.

    Never stderr: hook stderr reaches the model context.
    Best-effort; never raises.
    """
    fds = []
    try:
        from datetime import datetime, timezone
        # Walk ~/.local/share/neptune-memory one component at a time, each
        # opened O_DIRECTORY|O_NOFOLLOW relative to its parent (as
        # episode_get does): a symlinked parent is never followed.
        fds.append(os.open(os.path.expanduser("~"), os.O_RDONLY | os.O_DIRECTORY))
        for comp in (".local", "share", "neptune-memory"):
            try:
                os.mkdir(comp, 0o700, dir_fd=fds[-1])
            except FileExistsError:
                pass
            fds.append(os.open(comp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                               dir_fd=fds[-1]))
        fd = os.open("episode-index-413.log",
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600,
                     dir_fd=fds[-1])
        try:
            line = "{}\t{}\t{}\n".format(
                datetime.now(timezone.utc).isoformat(), episode_id, size)
            os.write(fd, line.encode())
        finally:
            os.close(fd)
    except Exception:
        pass
    finally:
        for d in fds:
            os.close(d)


def daemon_index(doc: dict) -> bool:
    """Index an episode document. Accepts JSON-LD format (auto-adapts).

    Returns False on connection failure. Best-effort — daemon catches up
    on restart via bootstrap from JSONL source of truth.
    """
    # Adapt JSON-LD to daemon flat schema if needed
    if "@id" in doc or "dcterms:created" in doc:
        doc = jsonld_to_index_doc(doc)

    # ensure_ascii=False keeps the body near 4 bytes/char (\uXXXX escapes cost
    # up to 12) so 3 x _INDEX_TEXT_LEN fits the daemon bound; a lone surrogate
    # is replaced rather than raising.
    body = json.dumps(doc, ensure_ascii=False).encode("utf-8", "replace")
    conn = _UDSConnection(_sock_path(), timeout=_INDEX_TIMEOUT)
    try:
        for attempt in range(2):
            try:
                conn.request("POST", "/index", body=body,
                             headers={"Content-Type": "application/json"})
                resp = conn.getresponse()
                # Mirror daemon_search: a non-200 body may be plain text, and
                # json.loads would raise straight out of a function documented
                # as best-effort ("Returns False on connection failure").
                if resp.status != 200:
                    if resp.status == 413:
                        _record_413(doc.get("episode_id", ""), len(body))
                    return False
                body = _read_bounded(resp, "index")
                if body is None:
                    return False
                data = json.loads(body)
                return data.get("ok", False) if isinstance(data, dict) else False
            except ConnectionRefusedError:
                if attempt == 0:
                    time.sleep(_RETRY_BACKOFF)
                    conn.close()
                    conn = _UDSConnection(_sock_path(), timeout=_INDEX_TIMEOUT)
                    continue
                return False
            except (OSError, http.client.HTTPException,
                    json.JSONDecodeError, ValueError):
                return False
    finally:
        conn.close()
    return False


def normalize_daemon_results(results: list[dict]) -> list[dict]:
    """Normalize daemon search results to JSON-LD shape for merge with graph."""
    normalized = []
    for r in results:
        doc = dict(r)
        if "@type" not in doc:
            doc["@type"] = MEMORY_EPISODE
        if "@id" in doc and "id" not in doc:
            doc["id"] = doc["@id"]
        normalized.append(doc)
    return normalized
