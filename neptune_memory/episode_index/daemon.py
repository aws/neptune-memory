# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Episode index daemon — Starlette HTTP server for BM25 episode search.

Durability contract:
    This daemon index is a DERIVED CACHE, not the source of truth.
    JSONL episode files are the authoritative durable record.
    POST /index is best-effort — the daemon may be down and callers must
    tolerate failures gracefully.  On index corruption, discard and
    re-index from the JSONL files.

Write atomicity (O_APPEND):
    JSONL appends use O_APPEND. Writes under PIPE_BUF (4096 bytes on Linux)
    are atomic and require no additional locking. For writes exceeding
    PIPE_BUF, flock() must be held to prevent interleaving.

Endpoints:
    POST /index  — Validate and index an episode document (idempotent).
    GET  /search — BM25 + date range + exact-match filters.
    GET  /health — Returns {status: ok, doc_count: N}.
"""
import fcntl
import gzip
import zlib
import json
import logging
import os
import re
import socket
import stat
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import tantivy
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from neptune_memory.episode_index.schema import build_schema

def _prepare_socket_path(path: str) -> str:
    """Validate and prepare a UDS socket path securely.

    Checks:
    - Rejects symlinks at socket path.
    - Removes stale socket files.
    - Verifies parent directory is owned by current user.
    - Sets umask to 0o177 so socket is created with 0o600 (no permission window).

    Returns the validated path string.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        st = None

    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"socket path is a symlink: {path}")
        if stat.S_ISSOCK(st.st_mode):
            os.unlink(path)

    parent = os.path.dirname(os.path.abspath(path))
    parent_st = os.stat(parent)
    if parent_st.st_uid != os.getuid():
        raise ValueError(
            f"parent directory not owned by current user (owner uid={parent_st.st_uid}): {parent}"
        )

    # Caller MUST set os.umask(0o177) before binding to ensure 0o600 permissions
    return path


# ---------------------------------------------------------------------------
# Lifecycle management
# ---------------------------------------------------------------------------


def _acquire_lock(lock_path: str) -> int:
    """Acquire exclusive flock on lockfile, write PID. Returns fd.

    Raises SystemExit if lock is already held by another process.
    """
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        # Exit 0, not 1: another instance already serves, which is the
        # singleton guard SUCCEEDING. launchd's KeepAlive={SuccessfulExit:
        # false} restarts a non-zero exit every ThrottleInterval, so exit 1
        # here made a second start (LaunchAgent racing a prior-session daemon)
        # respawn forever, logging a line every 5s. systemd's Restart=always
        # is bounded by StartLimit* either way.
        print(f"daemon already running (lock held): {lock_path}", file=sys.stderr)
        sys.exit(0)
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, str(os.getpid()).encode())
    return fd


def _pid_is_daemon(pid: int, proc_root: str = "/proc", ps_run=None) -> bool:
    """Does *pid* belong to an episode-index daemon? /proc where it exists,
    ``ps -o command= -p`` (POSIX; same on BSD ps) where it does not — macOS.
    Without the fallback this always said False there, so a healthy daemon
    was never recognised as ours."""
    if os.path.isdir(proc_root):
        try:
            with open(os.path.join(proc_root, str(pid), "cmdline"), "rb") as f:
                cmdline = f.read().decode(errors="replace")
        except (OSError, ValueError):
            return False
    else:
        import subprocess

        run = ps_run or (lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=5))
        try:
            # -ww disables ps's column-width truncation. Under capture_output
            # stdout is not a TTY, so ps defaults to ~80 cols and would cut a
            # long interpreter path (e.g. a deep .venv/bin/python) off before
            # "neptune_memory.episode_index" — making a healthy daemon go
            # unrecognised on exactly the platform this fallback targets.
            r = run(["ps", "-ww", "-o", "command=", "-p", str(int(pid))])
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
        cmdline = r.stdout if getattr(r, "returncode", 1) == 0 else ""
    return "episode" in cmdline and "index" in cmdline


def _health_check(sock_path: str) -> bool:
    """HTTP health-check via UDS. Returns True if daemon responds OK."""
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(2)
        s.connect(sock_path)
        s.sendall(b"GET /health HTTP/1.0\r\nHost: localhost\r\n\r\n")
        resp = s.recv(4096)
        s.close()
        return b"200" in resp
    except (OSError, ConnectionRefusedError):
        return False


def _check_existing_daemon(lock_path: str, sock_path: str) -> bool:
    """Check if a daemon is already running. Returns True if healthy daemon exists."""
    try:
        with open(lock_path) as f:
            pid = int(f.read().strip())
    except (FileNotFoundError, ValueError):
        return False
    # Check if process exists
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    # Verify it's actually our daemon
    if not _pid_is_daemon(pid):
        return False
    # Health-check via socket
    return _health_check(sock_path)


def _shutdown(index, fd: int, lock_path: str, writer=None) -> None:
    """Clean shutdown: commit writer, close index, release lock, remove lockfile."""
    if writer:
        try:
            writer.commit()
        except Exception:
            pass
    try:
        index.close()
    except Exception:
        pass
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    except OSError:
        pass
    try:
        os.unlink(lock_path)
    except OSError:
        pass


_EPISODE_ID_RE = re.compile(r"^episode/E-[a-f0-9]{8}$")
_BARE_SCOPE_RE = re.compile(r"^S-[a-f0-9]{8}$")
_BARE_ORG_RE = re.compile(r"^ORG-[a-f0-9]{8}$")
from neptune_memory.episode_index.schema import HIT_TEXT_LEN as _HIT_TEXT_LEN, TEXT_FIELDS as _TEXT_FIELDS


def _text_fields(**texts) -> dict:
    """Indexed (full, to _INDEX_TEXT_LEN) and stored (_HIT_TEXT_LEN) text fields."""
    out = {}
    for name in _TEXT_FIELDS:
        text = texts.get(name) or ""
        out[name] = text[:_INDEX_TEXT_LEN]
        out[name + "_hit"] = text[:_HIT_TEXT_LEN].encode("utf-8", "replace")
    return out


def _hit_text(doc, name: str) -> str:
    vals = doc[name + "_hit"] or [b""]
    v = vals[0]
    return v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else str(v)


# Per-field text indexed; single source in the (tantivy-free) client module.
from neptune_memory.episode_index.client import INDEX_TEXT_LEN as _INDEX_TEXT_LEN

def _home_base() -> str:
    """Real (symlink-resolved) home directory.

    Amazon dev desktops commonly symlink ``/home/<user>`` → ``/local/home/<user>``.
    Deriving storage paths from a symlinked ``$HOME`` makes ``_open_index``'s
    symlink guard trip on that benign ancestor and the daemon never starts, so
    canonicalize the base here. Callers that set the ``*_PATH``/``*_DIR`` env
    overrides bypass this entirely.
    """
    return os.path.realpath(os.path.expanduser("~"))


# Tantivy query-syntax metacharacters. A raw user prompt routinely contains
# these ("error: connection refused", "list[dict] type hints"), and
# index.parse_query raises ValueError on them — 813 of 1,383 real stored prompts
# (58.8%) did. Stripping them degrades to a plain term search, which is what a
# memory search wants, instead of losing the lexical arm entirely.
#
# '/' is deliberately absent: it parses fine, and stripping it splits the
# raw-tokenized scope_id/session_id terms so they stop matching. The backtick is
# present because it does raise, and agent prompts quote code inline constantly.
_QUERY_METACHARS = ':[]{}()<>"*?^~\\+\'`'


def _sanitize_query(q: str) -> str:
    """Strip tantivy query-syntax characters so a raw prompt parses as terms."""
    if not q:
        return ""
    out = q
    for ch in _QUERY_METACHARS:
        out = out.replace(ch, " ")
    # A leading '-' is tantivy's NOT operator; only strip it token-initially so
    # hyphenated words (scope-walk, kiro-cli) survive intact.
    toks = [tok.lstrip("-") for tok in out.split()]
    # Bare AND/OR/NOT/IN are tantivy operators, not terms; a stripped query can
    # end up with a dangling one ("a AND" from "a AND(b)"), which fails to parse.
    _OPS = {"AND", "OR", "NOT", "IN"}
    toks = [t for t in toks if t and t not in _OPS]
    return " ".join(toks).strip()


def _short_scope_id(value: str) -> str:
    """Normalize any accepted scope form to "scope/S-xxxxxxxx".

    The field is tokenizer_name="raw" and GraphSearch always queries that one
    form, so any other form indexed here is unmatchable — permanently, since
    bootstrap re-derives it from immutable JSONL on every restart.
    """
    if not value:
        return ""
    if "/scope/" in value:
        return "scope/" + value.split("/scope/")[-1]
    if _BARE_SCOPE_RE.match(value):
        return "scope/" + value
    return value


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


def _index_path() -> str:
    """Resolve index storage path (env override for tests)."""
    return os.environ.get(
        "NEPTUNE_MEMORY_EPISODE_INDEX_PATH",
        os.path.join(_home_base(), ".local", "share", "neptune-memory", "episode-index"),
    )


def _episode_dir() -> str:
    """Resolve episode JSONL directory for bootstrap."""
    return os.environ.get(
        "NEPTUNE_MEMORY_EPISODE_DIR",
        os.path.join(_home_base(), ".local", "share", "neptune-memory", "episodes"),
    )


def _open_index(schema: tantivy.Schema, path: str) -> tantivy.Index:
    """Open or create a tantivy index at the given path.

    Refuses to follow symlinks (consistent with socket and episode reader).
    Callers derive the default path from ``_home_base()`` (a ``realpath`` of
    ``$HOME``), so a benign symlinked ``$HOME`` never reaches this guard — the
    path is already canonical. The strict "refuse any symlinked ancestor" check
    is therefore kept intact: a symlink at ANY component is still an error.
    """
    p = Path(path)
    for part in [p] + list(p.parents)[:-1]:
        if part.is_symlink():
            raise RuntimeError(f"Refusing to follow symlink in index path: {part}")
    p.mkdir(parents=True, exist_ok=True)
    try:
        return tantivy.Index(schema, path=path)
    except ValueError:
        # Schema mismatch (e.g., new field added) — delete stale index and recreate.
        # The index is a derived cache; bootstrap will re-index from JSONL source of truth.
        import shutil
        shutil.rmtree(path)
        p.mkdir(parents=True, exist_ok=True)
        return tantivy.Index(schema, path=path)


def _validate_doc(doc: dict) -> str | None:
    """Validate POST /index input. Returns error message or None."""
    episode_id = doc.get("episode_id")
    if not episode_id:
        return "episode_id is required"
    if not _EPISODE_ID_RE.match(episode_id):
        return "episode_id must match pattern episode/E-[a-f0-9]{8}"
    if not doc.get("created"):
        return "created is required"
    try:
        _parse_datetime(doc["created"])
    except (ValueError, AttributeError):
        return "created must be a valid ISO datetime"
    return None


# Open-ended date ranges use explicit sentinels: tantivy-py < 0.26 rejects a
# None bound ("Expected DateTime type ... got None"), and pyproject allows
# >=0.22. Both fit tantivy's i64-nanosecond DateTime range.
_DATE_MIN = datetime(1970, 1, 1)
_DATE_MAX = datetime(2200, 1, 1)


def _parse_datetime(s: str) -> datetime:
    """Parse ISO datetime string to UTC datetime."""
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _build_routes(schema, index, writer, writer_lock):
    """Build route handlers closed over schema, index, persistent writer, and lock."""

    # 3 fields x _INDEX_TEXT_LEN chars at worst 12 bytes/char (\uXXXX
    # surrogate pairs), plus 64KB for the other fields.
    _MAX_BODY = 3 * 12 * _INDEX_TEXT_LEN + 65536

    async def post_index(request: Request) -> JSONResponse:
        """Validate and index an episode document (idempotent)."""
        body = await request.body()
        if len(body) > _MAX_BODY:
            return JSONResponse({"ok": False, "error": "body exceeds the index body bound"}, status_code=413)
        try:
            doc = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
        error = _validate_doc(doc)
        if error:
            return JSONResponse({"ok": False, "error": error}, status_code=400)

        dt = _parse_datetime(doc["created"])
        tantivy_doc = tantivy.Document(
            episode_id=doc["episode_id"],
            # Also normalized here: an older client on the same socket sends
            # whichever form EpisodeCreate was handed.
            scope_id=_short_scope_id(doc.get("scope_id", "")),
            session_id=doc.get("session_id", ""),
            cwd_slug=doc.get("cwd", ""),
            audience=_normalize_audience(doc.get("audience", "")),
            **_text_fields(description=doc.get("description", ""),
                           abstract=doc.get("abstract", ""),
                           agent_response=doc.get("agent_response", "")),
        )
        tantivy_doc.add_date("created", dt)
        with writer_lock:
            writer.delete_documents_by_term("episode_id", doc["episode_id"])
            writer.add_document(tantivy_doc)
            writer.commit()
            index.reload()
        return JSONResponse({"ok": True})

    async def get_search(request: Request) -> JSONResponse:
        """BM25 search with date range and exact-match filters."""
        q = request.query_params.get("q", "")
        since = request.query_params.get("since")
        until = request.query_params.get("until")
        scope_ids = [v for v in request.query_params.getlist("scope_id") if v]
        session_id = request.query_params.get("session_id")
        cwd = request.query_params.get("cwd")
        audience = request.query_params.get("audience")
        # Normalize once.  A non-empty audience that normalizes to "" is
        # invalid: non-room episodes are indexed with audience="", so a term
        # query on "" would match all of them.  Return no hits (r17p4/r20p5).
        norm_audience = _normalize_audience(audience) if audience else ""
        if audience and not norm_audience:
            return JSONResponse([])
        try:
            limit = max(1, min(int(request.query_params.get("limit", "20")), 500))
        except ValueError:
            return JSONResponse({"error": "limit must be an integer"}, status_code=400)

        searcher = index.searcher()

        # Build compound query: text match + pushed-down filters
        must_clauses = []

        _FIELDS = ["description", "abstract", "agent_response", "cwd_slug", "scope_id", "session_id"]
        if q:
            try:
                parsed = index.parse_query(q, _FIELDS)
            except ValueError:
                # Raw prompts carry tantivy metacharacters. Retry as plain terms
                # rather than 500ing, which the client silently swallows to [].
                cleaned = _sanitize_query(q)
                if not cleaned:
                    # A punctuation-only query must not discard the caller's
                    # filters. Degrade to filter-only, mirroring the empty-q
                    # branch below; 400 only when there is nothing left to match.
                    if scope_ids or session_id or cwd or norm_audience or since or until:
                        parsed = tantivy.Query.all_query()
                    else:
                        return JSONResponse(
                            {"error": "query contains no searchable terms", "query": q},
                            status_code=400)
                else:
                    try:
                        parsed = index.parse_query(cleaned, _FIELDS)
                    except ValueError as exc:
                        # As above: the client fails open to [] on a 400, so
                        # 400ing with filters set drops every in-scope doc.
                        if scope_ids or session_id or cwd or norm_audience or since or until:
                            parsed = tantivy.Query.all_query()
                        else:
                            return JSONResponse(
                                {"error": f"unparseable query: {exc}", "query": q},
                                status_code=400)
            must_clauses.append((tantivy.Occur.Must, parsed))
        else:
            must_clauses.append((tantivy.Occur.Must, tantivy.Query.all_query()))

        if scope_ids:
            # A scope_walk of up/down/both expands to several scopes; match any of
            # them. A post-filter cannot recover hits the daemon never returned,
            # so the walk has to be honoured here.
            if len(scope_ids) == 1:
                must_clauses.append((tantivy.Occur.Must,
                                     tantivy.Query.term_query(schema, "scope_id", scope_ids[0])))
            else:
                must_clauses.append((tantivy.Occur.Must, tantivy.Query.boolean_query(
                    [(tantivy.Occur.Should, tantivy.Query.term_query(schema, "scope_id", sid))
                     for sid in scope_ids])))
        if session_id:
            must_clauses.append((tantivy.Occur.Must, tantivy.Query.term_query(schema, "session_id", session_id)))
        if cwd:
            must_clauses.append((tantivy.Occur.Must, tantivy.Query.term_query(schema, "cwd_slug", cwd)))
        if norm_audience:
            must_clauses.append((tantivy.Occur.Must, tantivy.Query.term_query(schema, "audience", norm_audience)))
        if since:
            try:
                since_dt = _parse_datetime(since).replace(tzinfo=None)
            except (ValueError, AttributeError):
                return JSONResponse({"error": "since must be a valid ISO datetime"}, status_code=400)
            must_clauses.append((tantivy.Occur.Must, tantivy.Query.range_query(
                schema, "created", tantivy.FieldType.Date,
                lower_bound=since_dt, upper_bound=_DATE_MAX, include_lower=True)))
        if until:
            try:
                until_dt = _parse_datetime(until).replace(tzinfo=None)
            except (ValueError, AttributeError):
                return JSONResponse({"error": "until must be a valid ISO datetime"}, status_code=400)
            must_clauses.append((tantivy.Occur.Must, tantivy.Query.range_query(
                schema, "created", tantivy.FieldType.Date,
                lower_bound=_DATE_MIN, upper_bound=until_dt,
                include_lower=True, include_upper=False)))

        query = tantivy.Query.boolean_query(must_clauses)
        results = searcher.search(query, limit=limit)
        hits = []
        for score, doc_addr in results.hits:
            doc = searcher.doc(doc_addr)
            episode_id = doc["episode_id"][0]
            suffix = episode_id.split("/")[-1] if "/" in episode_id else episode_id
            created_vals = doc["created"] or []
            hit = {
                "@id": f"episode/{suffix}",
                "episode_id": episode_id,
                # Only _HIT_TEXT_LEN chars per field are stored,
                # so a search never loads full turns; full text is read by id
                # (EpisodeGet).
                "description": _hit_text(doc, "description"),
                "abstract": _hit_text(doc, "abstract"),
                "agent_response": _hit_text(doc, "agent_response"),
                "score": score,
            }
            if created_vals:
                hit["created"] = created_vals[0].isoformat() + "Z" if hasattr(created_vals[0], 'isoformat') else str(created_vals[0])
            hits.append(hit)
        return JSONResponse(hits)

    async def get_health(request: Request) -> JSONResponse:
        """Return daemon health and document count."""
        searcher = index.searcher()
        fut = getattr(request.app.state, "bootstrap_future", None)
        if fut is None:
            bootstrap = "idle"
        elif not fut.done():
            bootstrap = "running"
        elif fut.exception():
            bootstrap = "failed"
        else:
            bootstrap = "complete"
        # Index size on disk
        try:
            idx_size = sum(f.stat().st_size for f in Path(_index_path()).rglob("*") if f.is_file())
        except OSError:
            idx_size = -1
        return JSONResponse({
            "status": "ok",
            "doc_count": searcher.num_docs,
            "num_segments": searcher.num_segments,
            "index_bytes": idx_size,
            "bootstrap": bootstrap,
        })

    return [
        Route("/index", post_index, methods=["POST"]),
        Route("/search", get_search, methods=["GET"]),
        Route("/health", get_health, methods=["GET"]),
    ]


# ---------------------------------------------------------------------------
# Cold start bootstrap
# ---------------------------------------------------------------------------

_log = logging.getLogger(__name__)
_CHECKPOINT_INTERVAL = 1000


def _collect_episode_files(episode_dir: str) -> list[str]:
    """Walk directory tree and collect all .jsonl and .jsonl.gz paths.

    Does not follow symlinks (consistent with episode reader O_NOFOLLOW).
    """
    paths = []
    for root, _dirs, files in os.walk(episode_dir, followlinks=False):
        # Skip symlinked directories
        if os.path.islink(root):
            continue
        for f in files:
            full = os.path.join(root, f)
            if os.path.islink(full):
                continue
            if f.endswith(".jsonl") or f.endswith(".jsonl.gz"):
                paths.append(full)
    return paths


_MAX_FILE_CHARS = 256 * 1024 * 1024  # ~256M chars; full-text episodes (text mode; conservative for UTF-8)
_MAX_LINES_PER_FILE = 10000
_MAX_LINE_CHARS = 36 * 1024 * 1024  # one record; at least the /index body bound


def _read_jsonl(path: str) -> list[dict]:
    """Read a .jsonl or .jsonl.gz file, returning parsed dicts.

    Limits: ~256M chars (text mode), 10K lines per file. Protects against
    gzip bombs and corrupted files causing OOM.
    """
    opener = gzip.open if path.endswith(".gz") else open
    docs = []
    bytes_read = 0
    # errors="replace": bytes that are not UTF-8 (a write cut inside a
    # character) spoil only their own line, which is then skipped as not JSON.
    with opener(path, "rt", encoding="utf-8", errors="replace") as f:
        while True:
            # Bounded read: an oversized line is skipped in chunks, never held
            # whole; the rest of the file is still read, within the same
            # _MAX_FILE_CHARS budget (the skipped chunks count toward it).
            line = f.readline(_MAX_LINE_CHARS + 1)
            if not line:
                break
            bytes_read += len(line)
            oversized = len(line) > _MAX_LINE_CHARS and not line.endswith("\n")
            while oversized and bytes_read <= _MAX_FILE_CHARS:
                rest = f.readline(_MAX_LINE_CHARS)
                bytes_read += len(rest)
                if not rest or rest.endswith("\n"):
                    break
            if bytes_read > _MAX_FILE_CHARS:
                _log.warning("File exceeds 256M char limit, truncating: %s", path)
                break
            if len(docs) >= _MAX_LINES_PER_FILE:
                _log.warning("File exceeds 10K lines, truncating: %s", path)
                break
            if oversized:
                _log.warning("Skipping episode line over %d chars: %s", _MAX_LINE_CHARS, path)
                continue
            line = line.strip()
            if line:
                try:
                    doc = json.loads(line)
                except (json.JSONDecodeError, RecursionError):
                    continue
                if isinstance(doc, dict):
                    docs.append(doc)
    return docs


def _resolve_session_scopes() -> dict[str, str]:
    """Batch-resolve session→scope mappings from the graph. Returns {} on failure.

    Graph structure: Episode -[:isPartOf]-> Session, Episode -[:isPartOf]-> Scope.
    We infer session→scope by finding which scope the session's episodes belong to.
    """
    try:
        from neptune_memory.graph import _query, DCTERMS_IS_PART_OF
        results = _query(
            f"MATCH (e)-[:`{DCTERMS_IS_PART_OF}`]->(s:`http://aws.amazon.com/neptune/memory/vocab#Session`), "
            f"(e)-[:`{DCTERMS_IS_PART_OF}`]->(sc) "
            f"WHERE s <> sc "
            f"RETURN DISTINCT s.id AS sid, sc.id AS scid")
        return {r["sid"]: r["scid"] for r in results}
    except Exception as e:
        _log.info("Bootstrap: graph unavailable for scope resolution: %s", e)
        return {}


def _bootstrap(index, writer, writer_lock, episode_dir: str) -> None:
    """Walk episode directory and index all JSONL/gz files.

    Uses upsert pattern (delete_by_term + add) — O(N) total, no per-doc
    search. Commits every _CHECKPOINT_INTERVAL docs for durability.
    Handles TOCTOU (files removed between passes).
    Resolves scope_id from graph (session→scope) when available.
    """
    session_scopes = _resolve_session_scopes()
    paths = _collect_episode_files(episode_dir)
    pending = 0

    for path in paths:
        try:
            docs = _read_jsonl(path)
        except FileNotFoundError:
            _log.debug("File disappeared (TOCTOU): %s", path)
            continue
        except (OSError, EOFError, zlib.error, UnicodeDecodeError) as e:
            _log.warning("Skipping unreadable file %s: %s", path, e)
            continue

        # Extract cwd_slug from filename: {cwd_slug}_{session}.jsonl[.gz]
        basename = os.path.basename(path).split(".jsonl")[0]
        # rsplit on last "_s-" to separate cwd_slug from session id
        if "_s-" in basename:
            file_cwd_slug = basename.rsplit("_s-", 1)[0]
        else:
            file_cwd_slug = ""

        for doc in docs:
            raw_id = doc.get("@id", "")
            if not raw_id:
                continue
            # Normalize to short form (episode/E-xxx)
            if "/episode/" in raw_id:
                episode_id = "episode/" + raw_id.split("/episode/")[-1]
            else:
                episode_id = raw_id
            if not _EPISODE_ID_RE.match(episode_id):
                continue
            created_str = doc.get("dcterms:created", "")
            if not created_str:
                continue
            try:
                dt = _parse_datetime(created_str)
            except (ValueError, AttributeError):
                continue
            tantivy_doc = tantivy.Document(
                episode_id=episode_id,
                scope_id=_short_scope_id(
                    doc.get("memory:scope_id", "")
                    or session_scopes.get(doc.get("memory:session_id", ""), "")),
                session_id=doc.get("memory:session_id", ""),
                cwd_slug=doc.get("memory:cwd_slug", "") or file_cwd_slug,
                audience=_normalize_audience(doc.get("as:audience", "")),
                **_text_fields(description=doc.get("dcterms:description", ""),
                               abstract=doc.get("dcterms:abstract", ""),
                               agent_response=doc.get("memory:agentResponse", "")),
            )
            tantivy_doc.add_date("created", dt)
            with writer_lock:
                writer.delete_documents_by_term("episode_id", episode_id)
                writer.add_document(tantivy_doc)
                pending += 1
                if pending >= _CHECKPOINT_INTERVAL:
                    writer.commit()
                    index.reload()
                    pending = 0

    with writer_lock:
        if pending > 0:
            writer.commit()
            index.reload()


def create_app(bootstrap_dir: str | None = None) -> Starlette:
    """Create and return the Starlette ASGI application.

    Creates a persistent IndexWriter shared across all requests.
    If bootstrap_dir is provided, indexes existing JSONL files in a
    background thread after the server starts accepting connections
    (so health checks pass immediately).
    """
    import asyncio
    from contextlib import asynccontextmanager

    schema = build_schema()
    index = _open_index(schema, _index_path())
    writer = index.writer(heap_size=15_000_000)
    writer_lock = threading.Lock()
    routes = _build_routes(schema, index, writer, writer_lock)

    @asynccontextmanager
    async def lifespan(app):
        # Bootstrap in background thread (non-blocking)
        if bootstrap_dir and Path(bootstrap_dir).is_dir():
            loop = asyncio.get_event_loop()
            fut = loop.run_in_executor(None, _bootstrap, index, writer, writer_lock, bootstrap_dir)
            fut.add_done_callback(
                lambda f: _log.error("Bootstrap failed: %s", f.exception()) if f.exception() else _log.info("Bootstrap complete")
            )
            app.state.bootstrap_future = fut
        yield

    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.index = index
    app.state.writer = writer
    return app


# App created by __main__.py at startup (not at import time).
# This avoids writer lock conflicts in tests and prevents bootstrap
# from running on every import.
