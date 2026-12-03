# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""MCP stdio client for committed fetchers (design C4; R4, R11, R38, R40).

Built on an earlier ``Stdio`` client: a minimal JSON-RPC over stdio client,
because the python ``mcp`` client can hang on some servers. What it keeps
from that client:

* a reader thread owns stdout, so several messages arriving in one OS read are
  never stranded in a buffer;
* the child is killed when ``initialize`` fails;
* a server's ``RATE_LIMIT_EXCEEDED`` is retried after its "Retry after Ns".

What v2 changes:

* **stderr** goes to a bounded ring buffer (default 64 KiB), each line passed
  through ``neptune_memory.redact.redact_text`` before it is kept (R38, AUTH
  X5); that client sent it to ``/dev/null``. ``stderr_tail()`` is what an
  error report may show.
* **Sign-in failures** in a tool result raise :class:`McpAuthError`, which the
  fetcher turns into ``AuthExpired`` (R40). The patterns are inferred from common
  sign-in errors (no server's own text is on disk); an
  unmatched sign-in failure surfaces as a plain tool error, never as data.
* **Reader identity** (design §4.10):
  :func:`reader_digest` is the sha256 of a host MCP entry's ``command``,
  ``args`` and ``env`` (keys and values) and a sha256 of the program
  ``command`` resolves to (:func:`program_sha256`: the
  file, plus its ``package.json`` when it is a script launcher). The entry is
  spawned by that absolute path. :func:`verify_reader` refuses to spawn a
  reader whose host entry does not match the digest in the vetted
  ``fetch_command`` argv; a rotated token in ``env`` or an upgraded program
  is a mismatch too, so the source is set up again. No parser reads the
  reader Decision's prose.
* **Environment**: a reader starts from
  :func:`allowed_env` (``PATH``, ``HOME``, the locale, ``TMPDIR``, ``USER``,
  and the sign-in variables :data:`SIGN_IN_ENV`), then the entry's own
  ``env``. Nothing else of ours reaches it: no ``AWS_*``, no tokens.

Imports only the standard library and ``neptune_memory.redact`` (itself
standard-library only).

@module neptune_memory.backfill.mcp_client
"""

from __future__ import annotations

import collections
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

from neptune_memory.redact import redact_text

#: Default bound of the redacted stderr ring (test plan ``fslack::test_mcp_stderr_ring_bounded_redacted``).
RING_BYTES = 65_536

#: Where kiro-cli keeps the host's MCP server entries: the first file of
#: :func:`config_chain` under the importing process's home (kept for callers
#: that name it; the chain itself reads ``$HOME`` per call).
DEFAULT_MCP_CONFIG = Path.home() / ".kiro" / "settings" / "mcp.json"

#: Sign-in failures in a tool result (R40). Inferred, not read from a server.
_AUTH = re.compile(r"not[_ ]authed|invalid_auth|token[_ ]expired|"
                   r"authentication (?:expired|required|failed)|sign[- ]?in (?:again|required|expired)|"
                   r"\bunauthori[sz]ed\b|\b401\b", re.IGNORECASE)
_RATE = re.compile(r"Retry after (\d+)s")
#: Upper bound of one rate-limit wait; the server's "Retry after Ns" is not trusted beyond it.
MAX_BACKOFF_S = 300
_SHA256 = re.compile(r"[0-9a-f]{64}")

#: The variables of ours a reader (and a fetch child) may see: the program
#: search path, the home its sign-in files live in (sign-in cookies, npm
#: config), the temp dir and the user name.
BASE_ENV = ("PATH", "HOME", "TMPDIR", "USER", "LOGNAME", "TZ", "LANG", "LANGUAGE")
#: Locale variables (``LC_ALL``, ``LC_CTYPE`` ...) are kept as well.
LOCALE_PREFIX = "LC_"
#: A reader's sign-in that lives in the environment rather than in HOME:
#: Kerberos' ticket cache and the ssh agent (git over ssh).
SIGN_IN_ENV = ("KRB5CCNAME", "SSH_AUTH_SOCK")
#: Longest program file hashed whole; a larger one is refused (a reader is a
#: launcher or a single binary, never this big).
MAX_PROGRAM_BYTES = 1 << 30
#: How far up from a script launcher a ``package.json`` is looked for.
MANIFEST_DEPTH = 8
#: Longest ``package.json`` hashed; a larger one is refused.
MAX_MANIFEST_BYTES = 1 << 20

#: Owner line when the host has no matching reader (passes owner_text_ok).
#: Family-neutral: it names no source family.
READER_MISSING = ("The connection on this computer that reads this source is not the one it "
                  "was set up with, so it was not read. Set the source up again.")


#: Owner line when the reader's program or settings changed (A2).
READER_CHANGED = ("The connection on this computer that reads this source has changed since "
                  "it was set up (its program, settings or environment), so it was not read. "
                  "Check the change, then set the source up again.")


def allowed_env(environ: Optional[Mapping[str, str]] = None,
                extra: Sequence[str] = ()) -> dict:
    """The variables of ``environ`` (default: ours) a child may see: :data:`BASE_ENV`,
    ``LC_*``, :data:`SIGN_IN_ENV` and ``extra`` names. Never ``AWS_*`` or any
    other credential."""
    src = os.environ if environ is None else environ
    keep = set(BASE_ENV) | set(SIGN_IN_ENV) | set(extra)
    return {k: v for k, v in src.items()
            if (k in keep or k.startswith(LOCALE_PREFIX)) and not k.startswith("AWS_")}


class McpAuthError(RuntimeError):
    """A tool said its sign-in is missing or expired."""


class ReaderIdentityMismatch(Exception):
    """The host's MCP entry for the vetted reader is missing or has another digest.

    ``cause`` is the status cause (``reader-missing``); ``owner_line`` the
    plain sentence for the owner.
    """

    cause = "reader-missing"

    def __init__(self, detail: str, owner_line: Optional[str] = None, *,
                 settings: Optional[Path] = None):
        # Every raise site gets a plain owner line.
        self.owner_line = owner_line or READER_MISSING
        #: The MCP settings file that was read: named
        #: first, so the 200-character worker-log cut keeps it.
        self.settings = str(settings) if settings is not None else None
        where = f"MCP settings {self.settings}: " if self.settings else ""
        super().__init__(f"{where}{detail}. {self.owner_line}" if where
                         else f"{self.owner_line} ({detail})")
        self.detail = f"{where}{detail}"


class Stdio:
    """A JSON-RPC client over a child's stdin/stdout.

    @param cmd The child's argv (never a shell string)
    @param env The child's environment (default: ours)
    @param ring_bytes Bound of the redacted stderr tail
    @param sleep Called with seconds between rate-limit retries (tests inject one)
    """

    def __init__(self, cmd: Sequence[str], env: Optional[Mapping[str, str]] = None, *,
                 ring_bytes: int = RING_BYTES, sleep: Callable[[float], None] = time.sleep):
        # ``env is None`` only: an empty mapping is an empty environment.
        self.p = subprocess.Popen(list(cmd), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE,
                                  env=dict(os.environ if env is None else env),
                                  text=True, bufsize=1, errors="replace")
        self.n = 0
        self._sleep = sleep
        self._ring_bytes = ring_bytes
        self._ring: collections.deque = collections.deque()
        self._ring_size = 0
        self._seen = 0
        self._ring_lock = threading.Lock()
        # A reader thread owns stdout: every line goes to a queue, so several
        # messages arriving in one OS read are never stranded in the buffer
        # (select() on the fd cannot see Python-buffered lines).
        self.lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()
        try:
            self.rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                    "clientInfo": {"name": "neptune-memory-fetch", "version": "2"}})
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except BaseException:
            # the caller never gets an object to close: do not leak the child
            self.p.kill()
            self.p.wait()
            raise

    # stderr ring ------------------------------------------------------------

    def _read_stderr(self) -> None:
        for line in self.p.stderr:
            self._seen += len(line)
            kept = redact_text(line)
            raw = kept.encode("utf-8", "replace")
            if len(raw) > self._ring_bytes:
                # One line longer than the ring (a long traceback): keep its
                # tail rather than evicting it whole. Redaction ran on the whole
                # line first, so the cut cannot expose part of a token.
                kept = raw[-self._ring_bytes:].decode("utf-8", "ignore")
            size = len(kept.encode("utf-8", "replace"))
            with self._ring_lock:
                self._ring.append(kept)
                self._ring_size += size
                while self._ring and self._ring_size > self._ring_bytes:
                    old = self._ring.popleft()
                    self._ring_size -= len(old.encode("utf-8", "replace"))

    def stderr_tail(self) -> str:
        """The redacted tail of the child's stderr, at most ``ring_bytes`` bytes."""
        with self._ring_lock:
            return "".join(self._ring)

    def stderr_bytes_seen(self) -> int:
        """How many characters of stderr the child wrote so far (kept or not)."""
        return self._seen

    # JSON-RPC ---------------------------------------------------------------

    def _send(self, m: dict) -> None:
        self.p.stdin.write(json.dumps(m) + "\n")
        self.p.stdin.flush()

    def _read(self) -> None:
        for line in self.p.stdout:
            self.lines.put(line)
        self.lines.put(None)  # EOF

    def rpc(self, method: str, params: dict, timeout: float = 180) -> dict:
        self.n += 1
        i = self.n
        self._send({"jsonrpc": "2.0", "id": i, "method": method, "params": params})
        end = time.time() + timeout
        while True:
            left = end - time.time()
            if left <= 0:
                raise TimeoutError(method)
            try:
                line = self.lines.get(timeout=left)
            except queue.Empty:
                raise TimeoutError(method)
            if line is None:
                raise RuntimeError(f"{method}: server exited")
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if m.get("id") == i:
                if "error" in m:
                    raise RuntimeError(f"{method}: {redact_text(str(m['error']))[:500]}")
                return m["result"]

    def tool(self, name: str, args: dict, timeout: float = 180, retries: int = 8) -> str:
        """The text of a tool result.

        @raises McpAuthError when the result says sign-in is needed;
            RuntimeError for any other tool error (redacted, bounded)
        """
        for attempt in range(retries):
            res = self.rpc("tools/call", {"name": name, "arguments": args}, timeout)
            txt = "".join(c.get("text", "") for c in res.get("content", []))
            if res.get("isError") and "RATE_LIMIT_EXCEEDED" in txt:
                if attempt == retries - 1:
                    break  # no attempt left: do not wait for nothing
                m = _RATE.search(txt)
                hook = getattr(self, "on_wait", None)
                if hook is not None:
                    # Each wait (at most MAX_BACKOFF_S + 2 s) starts with a
                    # progress touch: seven waits in
                    # a row no longer outlast the 900 s idle deadline.
                    try:
                        hook()
                    except Exception:  # noqa: BLE001 — progress never fails a call
                        pass
                self._sleep(min(int(m.group(1)) if m else 30, MAX_BACKOFF_S) + 2)
                continue
            if res.get("isError"):
                shown = redact_text(txt)[:500]
                if _AUTH.search(txt):
                    raise McpAuthError(f"{name}: {shown}")
                raise RuntimeError(f"{name}: {shown}")
            return txt
        raise RuntimeError(f"{name}: still rate-limited after {retries} retries")

    def close(self) -> None:
        try:
            self.p.stdin.close()
            self.p.wait(timeout=5)
        except Exception:
            # Killed AND reaped, as on an init failure (no zombie child).
            self.p.kill()
            try:
                self.p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


# ── reader identity (§4.10) ─────────────────────────────────────────────

def _entry_parts(entry: Mapping):
    command = entry.get("command")
    args = entry.get("args") or []
    env = entry.get("env") or {}
    if not isinstance(command, str) or not command or not isinstance(args, list) \
            or not all(isinstance(a, str) for a in args):
        raise ReaderIdentityMismatch("the host entry has no command")
    if not isinstance(env, Mapping) or not all(isinstance(k, str) for k in env):
        raise ReaderIdentityMismatch("the host entry's env is not a map of names")
    return command, list(args), {k: str(v) for k, v in env.items()}


def child_env(entry: Mapping, environ: Optional[Mapping[str, str]] = None) -> dict:
    """The environment a host entry is started with: :func:`allowed_env` of
    ours, then the entry's own ``env`` over it."""
    _, _, env = _entry_parts(entry)
    out = allowed_env(environ)
    out.update(env)
    return out


def resolve_program(entry: Mapping, environ: Optional[Mapping[str, str]] = None) -> str:
    """The absolute path the entry's ``command`` runs, on the ``PATH`` it is
    started with (:func:`child_env`), never resolved again at spawn.

    @raises ReaderIdentityMismatch when no such program is installed
    """
    command, _, _ = _entry_parts(entry)
    path = child_env(entry, environ).get("PATH", "")
    found = shutil.which(command, path=path) if os.sep not in command else (
        command if os.path.isfile(command) and os.access(command, os.X_OK) else None)
    if not found:
        raise ReaderIdentityMismatch(f"the connection's program {command!r} is not installed")
    return os.path.abspath(found)


def _manifest_of(real: str) -> Optional[str]:
    d = os.path.dirname(real)
    for _ in range(MANIFEST_DEPTH):
        cand = os.path.join(d, "package.json")
        if os.path.isfile(cand):
            return cand
        up = os.path.dirname(d)
        if up == d:
            return None
        d = up
    return None


def program_sha256(program: str) -> str:
    """sha256 of what runs: the program file (symlinks followed), and, when it
    is a script launcher (``#!``), the nearest ``package.json`` above it too,
    so an npm or toolbox upgrade under the same name changes it (A2).

    @raises ReaderIdentityMismatch when it cannot be read
    """
    real = os.path.realpath(program)
    h = hashlib.sha256()
    try:
        if os.path.getsize(real) > MAX_PROGRAM_BYTES:
            raise ReaderIdentityMismatch("the connection's program is too large to check")
        with open(real, "rb") as fh:
            head = fh.read(2)
            h.update(head)
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        if head == b"#!":
            manifest = _manifest_of(real)
            if manifest:
                if os.path.getsize(manifest) > MAX_MANIFEST_BYTES:
                    raise ReaderIdentityMismatch(
                        "the connection's package manifest is too large to check")
                h.update(b"\0package.json\0")
                with open(manifest, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 16), b""):
                        h.update(chunk)
    except OSError:
        raise ReaderIdentityMismatch("the connection's program cannot be read") from None
    return h.hexdigest()


def reader_digest(entry: Mapping, environ: Optional[Mapping[str, str]] = None) -> str:
    """sha256 of a host MCP entry's ``command``, ``args`` and ``env`` and the
    :func:`program_sha256` of the program it resolves to (auth review
    A2: a changed ``env``, or another program first on ``PATH``, is a
    different reader; the same program at another path is not).

    @param entry ``{"command": str, "args": [str, ...], "env": {...}}``
    @param environ The environment the program is resolved under (default: ours)
    """
    command, args, env = _entry_parts(entry)
    program = resolve_program(entry, environ)
    # The resolved path is not hashed for a bare command: register (the
    # operator's shell) and the fetch (the worker's PATH) may find the same
    # program at two paths (a venv shim, a wrapper dir). Its content is
    # hashed, so another program first on PATH is still a change. An absolute command is its own path.
    canon = json.dumps({"command": command, "args": args, "env": env,
                        "program_sha256": program_sha256(program)},
                       sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def config_chain(config_path: Optional[Path] = None) -> tuple:
    """The MCP settings files a connection name is looked up in, in order.

    ``config_path`` (``NM_MCP_CONFIG``) alone when given. Else, under
    ``$HOME`` (read per call: register's shell and the fetch child both get
    ``HOME``, so both resolve the same file and the same digest): kiro-cli's
    ``~/.kiro/settings/mcp.json`` first, so an older registration keeps its
    digest; then the KiroCrew app's ``~/.kiro/crew/mcp.json``
    and its primary agent ``~/.kiro/agents/kirocrew.json`` (the
    app installs its connections there). The order copies
    ``nmcore.mcp_catalog._detect_sources``'s files, which core cannot import.
    """
    if config_path:
        return (Path(config_path),)
    home = Path(os.environ.get("HOME") or Path.home()) / ".kiro"
    return (home / "settings" / "mcp.json", home / "crew" / "mcp.json",
            home / "agents" / "kirocrew.json")


def _servers(path: Path) -> dict:
    """``mcpServers`` of one settings file; {} when it is missing or unreadable."""
    try:
        cfg = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    servers = cfg.get("mcpServers") if isinstance(cfg, dict) else None
    return servers if isinstance(servers, dict) else {}


def find_entry(name: str, config_path: Optional[Path] = None) -> tuple:
    """``(entry, file)`` for ``name``: the first file of :func:`config_chain`
    with an entry of that name wins.

    @raises ReaderIdentityMismatch naming every file read, when none has it
    """
    chain = config_chain(config_path)
    for path in chain:
        entry = _servers(path).get(name)
        if isinstance(entry, dict):
            return entry, path
    # The first file in full, the others relative to its ``.kiro`` (both
    # app files sit beside it), so the 200-character worker-log cut keeps all.
    where = str(chain[0]) if len(chain) == 1 else (
        f"{chain[0]} (then " + ", ".join(str(p.relative_to(chain[0].parent.parent))
                                         for p in chain[1:]) + ")")
    if not any(p.is_file() for p in chain):
        raise ReaderIdentityMismatch("no MCP settings on this computer", settings=where)
    raise ReaderIdentityMismatch(f"no connection named {name!r}", settings=where)


def host_entry(name: str, config_path: Optional[Path] = None) -> dict:
    """The host's MCP entry for ``name`` (:func:`find_entry`).

    @raises ReaderIdentityMismatch when no file of the chain has the entry
    """
    return find_entry(name, config_path)[0]


def visible_connections(config_path: Optional[Path] = None) -> list:
    """Every connection name :func:`host_entry` can resolve, sorted."""
    names = set()
    for path in config_chain(config_path):
        names.update(n for n, e in _servers(path).items() if isinstance(n, str)
                     and isinstance(e, dict))
    return sorted(names)


def settings_path(config_path: Optional[Path] = None) -> Path:
    """The first MCP settings file read: ``config_path`` (``NM_MCP_CONFIG``),
    else kiro-cli's ``~/.kiro/settings/mcp.json`` (:func:`config_chain`)."""
    return config_chain(config_path)[0]


def verify_reader(name: str, digest: str, config_path: Optional[Path] = None) -> dict:
    """The host entry for ``name`` when its digest equals the vetted ``digest``.

    @param digest The ``--reader-digest`` of the vetted fetch command
    @raises ReaderIdentityMismatch otherwise; nothing is spawned
    """
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        raise ReaderIdentityMismatch("the vetted command has no reader digest")
    entry, path = find_entry(name, config_path)
    try:
        got = reader_digest(entry)
    except ReaderIdentityMismatch as exc:
        raise ReaderIdentityMismatch(exc.detail, exc.owner_line, settings=path) from None
    if got != digest:
        raise ReaderIdentityMismatch(
            f"connection {name!r} changed since it was approved: its command, arguments, "
            f"environment or program ({resolve_program(entry)}) is not the one approved",
            owner_line=READER_CHANGED, settings=path)
    # Spawned by the absolute path the digest pinned, never looked up again.
    return dict(entry, program=resolve_program(entry))


def spawn(entry: Mapping, **kw) -> Stdio:
    """Start a verified host entry as a :class:`Stdio` client.

    It runs the absolute program :func:`verify_reader` pinned (or resolves
    it now for an unverified entry) with :func:`child_env`: our allowlisted
    variables and the entry's own ``env``, nothing else (A3).
    """
    program = entry.get("program") or resolve_program(entry)
    return Stdio([program, *(entry.get("args") or [])], child_env(entry), **kw)
