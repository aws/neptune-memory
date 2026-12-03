# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The executor <-> fetcher process contract (design R39, C2, C3).

A source's stored ``memory:fetch_command`` is a committed fetcher's canonical
argv, ``neptune-memory-fetch <family> <options> -- <root>``. The executor runs
it like this:

* **argv[0] is mapped to this checkout**: the bare name ``neptune-memory-fetch``
  becomes ``<own root>/bin/neptune-memory-fetch`` (the self-relocation root,
  as ``bin/neptune-memory-project`` finds it), never a PATH lookup
  ("fetchers run from the package checkout"). Every other
  argument is the stored command's, byte for byte, after the family's own
  grammar accepted it (:func:`argv_for`); no shell is involved.
* **The window never rides in argv**, which must stay byte-equal to the
  stored command. It goes on stdin, as JSON lines, one request per line; the
  fetcher answers on stdout, one JSON object per line:

  ======================================  ==========================================
  request                                 answer lines
  ======================================  ==========================================
  ``{"op": "list", "watermark", "window"}``  ``{"k": "ref", "ref", "cursor", "lookback", "url"}``
                                          per unit, then ``{"k": "listed", "head"}``
                                          (plus ``"skipped"`` for a docs source);
                                          ``{"k": "progress"}`` lines may come
                                          first, one per call a docs or review
                                          listing makes
  ``{"op": "fetch", "refs": [...]}``       ``{"k": "unit", "unit"}`` or
                                          ``{"k": "skip", "key", "class", "detail"}``
                                          per ref, then ``{"k": "fetched"}``;
                                          ``{"k": "progress"}`` lines may come
                                          between them while a read waits
  ``{"op": "close"}``                     none; the fetcher exits 0
  ======================================  ==========================================

  Any failure is one ``{"k": "error", "class", "credential", "detail", "line"}``
  line, after which the fetcher exits (4 sign-in, 3 the source needs a
  person, 2 the stored command was refused, 1 anything else). A failure while
  reading a unit also carries that unit's ``"key"`` (for the worker log).

  The GitHub fetcher counts the items its listing left out by reason
  (``fetcher.skipped``); the ``listed`` line carries those counts as
  ``"skipped"``, a map of reason to a count >= 0. The executor writes
  :func:`skip_line` to the worker log and keeps the counts in the manifest, so
  ``status`` shows them. They used to be printed to the fetcher's stderr,
  which the executor keeps only for a failure, so no live run showed them
 .

  ``bin/neptune-memory-fetch`` writes each ``fetch`` answer line as soon as
  that unit is read (:meth:`Session.serve`), so the executor sees every unit
  arrive and keeps worker-loop's idle deadline fed inside a batch (a 12-unit
  batch would otherwise answer only after its slowest unit). For a code source the ``list`` window carries the executor's frozen
  ``until``; a ``--lookback-days`` bound is measured from it.
* **The child's process group** is the executor's: worker-loop stops a
  stuck attempt by signalling the executor's group, and a fetch child in its
  own session would outlive that kill.
* **The child's environment** carries none of the executor's fence variables
  (``NM_BF2_FENCE``, ``NEPTUNE_TASK_ID``, ``NEPTUNE_DISPATCH_GEN``,
: "child programs get the variables scrubbed") and no graph
  binding: a fetcher reads its source, never the graph. It is an allowlist (:func:`child_env`: ``PATH``, ``HOME``, the
  locale, the sign-in variables and :data:`FETCH_ENV`, which names where gh's
  login lives, :data:`GH_LOGIN_ENV`), so no ``AWS_*`` or
  other credential of the worker reaches the fetcher or the MCP servers it
  starts.
* **The child's stderr** is drained all the time and its newest bytes kept;
  a :class:`FetchProblem` raised by :class:`ProcessFetch` carries the last
  ``STDERR_TAIL_BYTES`` of it, redacted first (:func:`redact_detail`), in its
  ``detail``, which the executor writes to the worker log (run
  3b's git error went to DEVNULL). It never reaches a task outcome.

:class:`Session` is the fetcher side and has no transport; ``bin/neptune-memory-fetch``
runs it over stdin/stdout and :class:`LocalFetch` runs it in-process (tests,
and the gate's ancestry checks, which need no network). :class:`ProcessFetch`
is the executor side over a real child process.

@module neptune_memory.backfill.fetch_proc
"""
from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable, Iterable, Iterator, List, Mapping, Optional, Sequence

from neptune_memory.backfill.units import AuthExpired, IncompleteUnit, Unit, UnitGone, UnitRef, Window

VERSION = 1
#: The bare entry name every stored fetch command starts with (R39).
ENTRY = "neptune-memory-fetch"
#: Exit codes of ``bin/neptune-memory-fetch``.
EXIT_OK, EXIT_ERROR, EXIT_REFUSED, EXIT_NEEDS_PERSON, EXIT_AUTH = 0, 1, 2, 3, 4
#: Environment the executor never passes to a fetcher (and the
#: graph binding: a fetcher has no business with the graph; the run session
#: never travels in the environment at all).
#: ``_NEPTUNE_MEMORY_REEXEC`` too: the fetcher must relocate into its own
#: checkout's venv even when the executor was started through a re-exec.
SCRUBBED = ("NM_BF2_FENCE", "NEPTUNE_TASK_ID", "NEPTUNE_DISPATCH_GEN", "NEPTUNE_GRAPH_ID",
            "NEPTUNE_ANALYTICS_ENDPOINT_URL", "_NEPTUNE_MEMORY_REEXEC")
#: The fetch child's own variables beyond ``mcp_client.allowed_env``: its install root, the MCP settings it reads, and the
#: interpreter's venv. The child gets nothing else of the executor's: no
#: ``AWS_*``, no graph binding, no tokens (a fetcher reads its source with
#: its own sign-in, never the worker's role).
#: Where gh keeps the github family's login, so the
#: fetch child's gh sees the login ``preflight`` and ``register`` checked:
#: gh's config directory (``GH_CONFIG_DIR``, else ``$XDG_CONFIG_HOME/gh``,
#: else ``~/.config/gh``) and the system keyring ``gh auth login`` stores
#: its token in when one is reachable (the D-Bus session bus,
#: ``DBUS_SESSION_BUS_ADDRESS``, else the one under ``XDG_RUNTIME_DIR``).
#: Paths and a socket address, no secret. ``GH_CONFIG_DIR`` chooses which
#: login gh reads: it is the owner's own setting, as ``HOME`` is.
GH_LOGIN_ENV = ("GH_CONFIG_DIR", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
FETCH_ENV = ("NEPTUNE_MEMORY_HOME", "NM_MCP_CONFIG", "VIRTUAL_ENV", "PYTHONPATH") + GH_LOGIN_ENV
#: Longest answer line the executor reads (a Unit can be large; a cut
#: line is a broken fetcher, never a short unit).
MAX_LINE = 64 * 1024 * 1024
#: How much of the fetcher's stderr a FetchProblem carries: its last 4 KB,
#: after redaction.
STDERR_TAIL_BYTES = 4096
#: Raw stderr kept before redaction: twice the tail, so a secret cut by the
#: capture bound falls in the half the final cut drops (redact first, then cut).
STDERR_KEEP_BYTES = 2 * STDERR_TAIL_BYTES
#: How long a failed request waits for the fetcher to exit and its stderr to
#: drain before the problem is raised (it exits right after its error line).
STDERR_WAIT_S = 5.0


def own_root() -> Path:
    """The checkout this module runs from (``<root>/neptune_memory/backfill/..``)."""
    return Path(__file__).resolve().parents[2]


# ── errors seen by the executor ──────────────────────────────────────────

class FetchProblem(Exception):
    """A fetch that did not deliver; ``cls`` says what the executor does.

    @property cls ``auth`` (exit 4, ``[auth]``), ``refused`` (the stored
        command was not accepted, ``[config]``), ``person`` (history rewritten,
        a private channel, an unknown answer shape: ``[config]``), ``transient``
        (a git or connection error: retried)
    @property line A plain owner line when the fetcher gave one
    """

    def __init__(self, cls: str, detail: str = "", *, credential: str = "", line: str = "",
                 unit: str = ""):
        super().__init__(f"{cls}: {detail}")
        self.cls = cls
        self.detail = detail
        self.credential = credential
        self.line = line
        #: The unit key the fetcher was reading when it failed, when it said.
        self.unit = unit


def redact_detail(text: str) -> str:
    """A fetch problem's detail as it may reach the worker log, through the
    backfill's one redaction path (``redaction.redact_harvested``: the shared
    graph redactor ``graph._redact_secrets`` fail-closed, then the worker-log
    redactor ``neptune_memory.redact``). Without a working scanner it falls back to the worker-log
    redactor alone, the redaction every other worker-log line gets (the
    redacting pump), so a missing scanner never hides the fetch error. Uncut:
    the caller cuts after this."""
    if not text:
        return ""
    from neptune_memory.backfill.redaction import RedactionUnavailable, redact_harvested
    try:
        return redact_harvested(text)
    except RedactionUnavailable:
        from neptune_memory.redact import redact_text
        return redact_text(text)


# ── argv (executor side) ─────────────────────────────────────────────────

def family_of_command(stored: str) -> str:
    try:
        argv = shlex.split(stored or "")
    except ValueError:
        return ""
    return argv[1] if len(argv) > 1 and argv[0] == ENTRY else ""


def parse(stored: str):
    """The family's typed args for a stored command (validates it, runs nothing).

    @raises FetchProblem(``refused``) for anything the family grammar refuses
    """
    fam = family_of_command(stored)
    try:
        if fam == "code":
            from neptune_memory.backfill.fetchers import code
            return code.parse_fetch_command(stored)
        if fam == "github":
            from neptune_memory.backfill.fetchers import github
            return github.parse_fetch_command(stored)
    except Exception as exc:  # noqa: BLE001 — ArgvRejected and kin
        raise FetchProblem("refused", str(exc)[:200]) from None
    raise FetchProblem("refused", "not a committed fetcher's command")


def argv_for(stored: str, root: Optional[Path] = None) -> List[str]:
    """The argv the executor runs for ``stored``: argv[0] mapped to this
    checkout's ``bin/neptune-memory-fetch``, every other argument the stored
    one (R39). Validated first; nothing runs here."""
    parse(stored)
    argv = shlex.split(stored)
    return [str((root or own_root()) / "bin" / ENTRY), *argv[1:]]


def child_env(environ: Optional[Mapping[str, str]] = None) -> dict:
    """The fetch child's environment: an allowlist,
    never the executor's whole one. :data:`SCRUBBED` names stay out even if
    a later allowlist names them."""
    from neptune_memory.backfill.mcp_client import allowed_env
    env = allowed_env(environ, extra=FETCH_ENV)
    for k in SCRUBBED:
        env.pop(k, None)
    return env


# ── the fetcher side ─────────────────────────────────────────────────────

#: The owner line of a source whose history was rewritten (or whose
#: registration is malformed). ``diagnose.cause_of`` matches its first
#: sentence to name ``history-rewritten``, so the panel offers no Retry
#: (review-2 M1): keep the two in step through this constant.
HISTORY_REWRITTEN = ("The history of this source was rewritten, so it was not read. Ask the "
                     "person who set it up to check it.")


def _error_line(exc: BaseException, source_key: str) -> dict:
    """One ``error`` answer for a fetcher exception (never raw text to the owner)."""
    from neptune_memory.backfill.redaction import RedactionUnavailable
    from neptune_memory.backfill.watermark_kinds import HistoryRewritten, MalformedRegistration
    from neptune_memory.backfill.core import ListingBlocked
    # Redact first, then cut: the detail now reaches the worker log,
    # and a cut through a key leaves a fragment no pattern matches. The 16 KB
    # prefix only bounds the scan of a pathological message.
    detail = f"{type(exc).__name__}: {redact_detail(str(exc)[:16384])[:200]}"
    if isinstance(exc, AuthExpired):
        return {"k": "error", "class": "auth", "credential": exc.credential, "detail": detail}
    if isinstance(exc, RedactionUnavailable):
        return {"k": "error", "class": "person", "detail": detail, "line": exc.owner_line}
    if isinstance(exc, (HistoryRewritten, MalformedRegistration)):
        return {"k": "error", "class": "person", "detail": detail, "line": HISTORY_REWRITTEN}
    from neptune_memory.backfill.mcp_client import ReaderIdentityMismatch
    if isinstance(exc, ReaderIdentityMismatch):
        # The reader is missing or changed since it was approved: a person checks it and sets the source up again.
        return {"k": "error", "class": "person", "detail": detail, "line": exc.owner_line}
    try:
        from neptune_memory.backfill.fetchers.github import GithubBlocked
    except Exception:  # noqa: BLE001 — the github fetcher is optional for other sources
        GithubBlocked = ()  # type: ignore[assignment]
    if GithubBlocked and isinstance(exc, GithubBlocked):
        return {"k": "error", "class": "person", "detail": detail, "line": exc.owner_line}
    if isinstance(exc, ListingBlocked):
        return {"k": "error", "class": "person", "detail": detail}
    from neptune_memory.backfill.fetchers.code import ArgvRejected, GitMissing
    if isinstance(exc, GitMissing):
        # Retrying cannot install git: a person must.
        return {"k": "error", "class": "person", "detail": detail, "line": exc.owner_line}
    if isinstance(exc, ArgvRejected):
        return {"k": "error", "class": "refused", "detail": detail}
    return {"k": "error", "class": "transient", "detail": detail}


def _exit_for(line: dict) -> int:
    return {"auth": EXIT_AUTH, "refused": EXIT_REFUSED, "person": EXIT_NEEDS_PERSON}.get(
        line.get("class"), EXIT_ERROR)


class Session:
    """The fetcher side of one invocation: answers requests for one source.

    @param fetcher A ``CodeFetcher`` or ``GithubFetcher`` (the fetcher contract)
    @param family ``code`` or ``github``; every family but code takes the
        run's time ``Window`` (a review source's lookback is 0)
    """

    def __init__(self, fetcher, family: str):
        self.fetcher = fetcher
        self.family = family
        self.source_key = getattr(fetcher, "source_key", "")
        self.window: Optional[Window] = None
        #: The unit key being read now (named on a failure's error line).
        self._reading: Optional[str] = None
        #: Called once per call a listing makes:
        #: :meth:`serve` sends a ``progress`` line, :class:`LocalFetch` calls
        #: its own hook. None: no progress is reported.
        self.progress: Optional[Callable[[], object]] = None

    def _error(self, exc: BaseException) -> dict:
        line = _error_line(exc, self.source_key)
        if self._reading:
            line["key"] = self._reading
        self._reading = None
        return line

    def _list(self, req: dict) -> List[dict]:
        if hasattr(self.fetcher, "on_progress"):
            self.fetcher.on_progress = self.progress
        try:
            return self._list_lines(req)
        finally:
            if hasattr(self.fetcher, "on_progress"):
                self.fetcher.on_progress = None

    def _list_lines(self, req: dict) -> List[dict]:
        wm = req.get("watermark")
        win = req.get("window")
        if self.family == "code":
            refs = self.fetcher.list_units(wm, horizon_us=self._code_horizon(wm, win))
            out = [{"k": "ref", "ref": r.model_dump(), "cursor": r.unit_id, "lookback": False,
                    "url": self.fetcher.canonical_url(r)} for r in refs]
            head = self.fetcher.newest_change()
        else:
            self.window = Window(**win)
            refs = self.fetcher.list_units(self.window)
            out = [{"k": "ref", "ref": r.model_dump(), "cursor": self.fetcher.cursor(r),
                    "lookback": self.fetcher.is_lookback(r, self.window),
                    "url": self.fetcher.canonical_url(r)} for r in refs]
            head = self.fetcher.newest_change()
        listed = {"k": "listed", "head": head, "exhausted": True}
        skipped = getattr(self.fetcher, "skipped", None)
        if isinstance(skipped, Mapping):
            listed["skipped"] = {str(k): int(v) for k, v in skipped.items()}
        out.append(listed)
        return out

    def _code_horizon(self, wm, win) -> Optional[int]:
        """The ``--lookback-days`` horizon (µs) of a code source's first read.

        Only without a watermark: after one, every later commit is listed.
        Measured from the window's frozen ``until`` (the
        executor's clock), else from now.
        """
        days = getattr(getattr(self.fetcher, "args", None), "lookback_days", None)
        if wm is not None or not days:
            return None
        until = (win or {}).get("until") if isinstance(win, dict) else None
        if not isinstance(until, int) or isinstance(until, bool):
            import time
            until = int(time.time() * 1_000_000)
        return until - int(days) * 86_400 * 1_000_000

    def _fetch(self, req: dict) -> List[dict]:
        return list(self._fetch_lines(req))

    def _fetch_lines(self, req: dict) -> Iterator[dict]:
        """One answer line per ref, as each is read, then ``fetched``.

        The fetcher's progress hook is set while it reads, as for a listing:
        a fetch that waits (a rate limit) sends ``progress`` lines, so the
        executor's idle deadline does not kill it mid-wait."""
        hooked = hasattr(self.fetcher, "on_progress")
        if hooked:
            self.fetcher.on_progress = self.progress
        try:
            yield from self._fetch_each(req)
        finally:
            if hooked:
                self.fetcher.on_progress = None

    def _fetch_each(self, req: dict) -> Iterator[dict]:
        for raw in req.get("refs") or []:
            ref = UnitRef(**raw)
            self._reading = ref.key
            try:
                u = self.fetcher.fetch_unit(ref)
            except UnitGone as exc:
                yield {"k": "skip", "key": ref.key, "class": "gone", "detail": exc.detail}
                continue
            except IncompleteUnit as exc:
                yield {"k": "skip", "key": ref.key, "class": "incomplete",
                       "detail": str(exc)[:200]}
                continue
            yield {"k": "unit", "unit": u.model_dump()}
        self._reading = None
        yield {"k": "fetched"}

    def handle(self, req: dict) -> tuple:
        """(answer lines, exit code or None to go on)."""
        if not isinstance(req, dict):
            return [{"k": "error", "class": "refused", "detail": "request is not an object"}], \
                EXIT_REFUSED
        op = req.get("op")
        if req.get("v", VERSION) != VERSION:
            return [{"k": "error", "class": "refused", "detail": "unknown protocol version"}], \
                EXIT_REFUSED
        try:
            if op == "list":
                return self._list(req), None
            if op == "fetch":
                return self._fetch(req), None
            if op == "close":
                return [], EXIT_OK
        except BaseException as exc:  # noqa: BLE001 — every failure is one error line
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            line = self._error(exc)
            return [line], _exit_for(line)
        return [{"k": "error", "class": "refused", "detail": f"unknown op {op!r}"}], EXIT_REFUSED

    def serve(self, raw: str, write: Callable[[str], object]) -> Optional[int]:
        """Answer one request line, writing each answer line as it is made.

        ``fetch`` is streamed: each unit's line is written before the next
        unit is read, and a failure part-way is one ``error`` line after the
        units already sent (the executor raises on it, as for any error line).
        Every other request answers through :meth:`handle`.

        @param raw One request line (JSON)
        @param write Called once per answer line (the line ends with a newline)
        @returns None to go on, else the exit code
        """
        def send(obj):
            write(json.dumps(obj, sort_keys=True) + "\n")

        try:
            req = json.loads(raw)
        except ValueError:
            send({"k": "error", "class": "refused", "detail": "request is not JSON"})
            return EXIT_REFUSED
        if isinstance(req, dict) and req.get("op") == "fetch" \
                and req.get("v", VERSION) == VERSION:
            # A fetch's progress lines go out as they happen, like a listing's.
            self.progress = lambda: send({"k": "progress"})
            try:
                for line in self._fetch_lines(req):
                    send(line)
            except BaseException as exc:  # noqa: BLE001 — every failure is one error line
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                line = self._error(exc)
                send(line)
                return _exit_for(line)
            finally:
                self.progress = None
            return None
        # A listing's progress lines go out as they happen.
        self.progress = lambda: send({"k": "progress"})
        try:
            lines, code = self.handle(req)
        finally:
            self.progress = None
        for line in lines:
            send(line)
        return code


def build_fetcher(stored: str, *, mcp_config=None):
    """The fetcher for a stored command, validated (the script's half)."""
    args = parse(stored)
    fam = family_of_command(stored)
    if fam == "code":
        from neptune_memory.backfill.fetchers.code import CodeFetcher
        return CodeFetcher.from_registration({"source_key": f"code:{args.root_id}",
                                              "fetch_command": stored}), fam
    from neptune_memory.backfill.fetchers.github import GithubFetcher
    return GithubFetcher.from_registration({"source_key": f"github:{args.root}",
                                            "fetch_command": stored}), fam


def main(argv: Optional[Sequence[str]] = None, *, stdin=None, stdout=None) -> int:
    """``bin/neptune-memory-fetch <family> <options> -- <root>``: serve one source."""
    argv = list(sys.argv[1:] if argv is None else argv)
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    stored = shlex.join([ENTRY, *argv])

    def send(obj):
        stdout.write(json.dumps(obj, sort_keys=True) + "\n")
        stdout.flush()

    def write(text):
        stdout.write(text)
        stdout.flush()

    try:
        fetcher, fam = build_fetcher(stored, mcp_config=os.environ.get("NM_MCP_CONFIG") or None)
    except FetchProblem as exc:
        send({"k": "error", "class": exc.cls, "detail": exc.detail})
        return EXIT_REFUSED
    except Exception as exc:  # noqa: BLE001 — a reader that cannot start
        line = _error_line(exc, "")
        if line["class"] == "transient":
            line["class"] = "person"  # a reader identity mismatch needs a person
        send(line)
        return _exit_for(line)
    sess = Session(fetcher, fam)
    try:
        for raw in stdin:
            raw = raw.strip()
            if not raw:
                continue
            code = sess.serve(raw, write)
            if code is not None:
                return code
        return EXIT_OK
    finally:
        close = getattr(fetcher, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001 — closing a reader never fails the run
                pass


# ── the executor side ────────────────────────────────────────────────────

def _raise_for(line: dict, source_key: str):
    cls = line.get("class") or "transient"
    if cls == "auth":
        raise AuthExpired(line.get("credential") or "unknown", source_key,
                          str(line.get("detail") or "")[:200])
    raise FetchProblem(cls, str(line.get("detail") or ""), line=line.get("line") or "",
                       unit=str(line.get("key") or ""))


class Listing:
    """What a ``list`` request answered.

    @property skipped Reason -> documents the listing left out (a docs
        source; ``{}`` for a source that does not count them)
    """

    def __init__(self, refs: List[UnitRef], cursors: dict, lookback: dict, head, urls: dict,
                 skipped: Optional[dict] = None):
        self.refs = refs
        self.cursors = cursors
        self.lookback = lookback
        self.head = head
        self.urls = urls
        self.skipped = dict(skipped or {})


def _skip_counts(raw) -> dict:
    """The ``listed`` line's ``skipped`` map, checked: names to counts >= 0.

    @raises FetchProblem(``transient``) for anything else (a broken reader,
        as an unreadable answer line is)
    """
    if raw is None:
        return {}
    ok = isinstance(raw, dict) and all(
        isinstance(k, str) and k and isinstance(v, int) and not isinstance(v, bool) and v >= 0
        for k, v in raw.items())
    if not ok:
        raise FetchProblem("transient", "the reader's count of skipped items is unreadable")
    return dict(raw)


def skip_line(source_key: str, skipped: Mapping[str, int]) -> Optional[str]:
    """The worker-log line for a listing's skipped documents, in the words of
    the source's own fetcher (``fetchers.<family>.skip_summary``), or None
    when nothing was skipped or the family does not count skips."""
    words = skip_words(source_key, skipped)
    return f"[bf2-fetch] {source_key}: {words}" if words else None


def skip_words(source_key: str, skipped: Mapping[str, int]) -> Optional[str]:
    """``skipped <counts by reason>`` for a GitHub source, else None."""
    fam = str(source_key).split(":", 1)[0]
    if not skipped or fam != "github":
        return None
    from neptune_memory.backfill.fetchers.github import skip_summary
    return skip_summary(skipped)


def _listing(lines: Iterable[dict], source_key: str,
             on_progress: Optional[Callable[[], object]] = None) -> Listing:
    """The listing in ``lines``; each ``progress`` line calls ``on_progress``
    (the executor's progress touch)."""
    refs, cursors, lookback, head, urls = [], {}, {}, None, {}
    for line in lines:
        k = line.get("k")
        if k == "error":
            _raise_for(line, source_key)
        if k == "progress":
            if on_progress is not None:
                on_progress()
            continue
        if k == "ref":
            r = UnitRef(**line["ref"])
            refs.append(r)
            cursors[r.key] = line["cursor"]
            lookback[r.key] = bool(line.get("lookback"))
            urls[r.key] = line.get("url") or ""
        elif k == "listed":
            head = line.get("head")
            return Listing(refs, cursors, lookback, head, urls,
                           _skip_counts(line.get("skipped")))
    raise FetchProblem("transient", "the reader stopped before the list was finished")


def _fetched(lines: Iterable[dict], source_key: str,
             on_progress: Optional[Callable[[], object]] = None) -> Iterator[object]:
    """Yields ``Unit`` or ``("skip", key, cls, detail)`` per ref; each
    ``progress`` line calls ``on_progress`` (a fetch that waits, as a listing)."""
    for line in lines:
        k = line.get("k")
        if k == "error":
            _raise_for(line, source_key)
        if k == "progress":
            if on_progress is not None:
                on_progress()
            continue
        if k == "unit":
            yield Unit(**line["unit"])
        elif k == "skip":
            yield ("skip", line.get("key"), line.get("class"), line.get("detail") or "")
        elif k == "fetched":
            return
    raise FetchProblem("transient", "the reader stopped before every item was read")


class LocalFetch:
    """The contract in-process: same requests and answers, no child process."""

    def __init__(self, session: Session):
        self.session = session
        self.source_key = session.source_key
        self.requests: list = []
        #: The executor's progress touch, called per listing call.
        self.on_progress: Optional[Callable[[], object]] = None

    def _ask(self, req: dict) -> List[dict]:
        self.requests.append(req)
        lines, _code = self.session.handle(dict(req, v=VERSION))
        return lines

    def list(self, watermark, window: Optional[dict]) -> Listing:
        self.session.progress = self.on_progress
        try:
            return _listing(self._ask({"op": "list", "watermark": watermark,
                                       "window": window}), self.source_key)
        finally:
            self.session.progress = None

    def fetch(self, refs: Sequence[UnitRef]) -> Iterator[object]:
        self.session.progress = self.on_progress
        try:
            lines = self._ask({"op": "fetch", "refs": [r.model_dump() for r in refs]})
        finally:
            self.session.progress = None
        return _fetched(lines, self.source_key)

    def close(self) -> None:
        self._ask({"op": "close"})


class ProcessFetch:
    """The contract over ``<own root>/bin/neptune-memory-fetch`` (no shell).

    @param stored The registration's stored command
    @param source_key The registration's key (for typed errors)
    @param popen Seam for tests (``subprocess.Popen``)
    """

    def __init__(self, stored: str, source_key: str, *, root: Optional[Path] = None,
                 popen: Callable = None, environ: Optional[Mapping[str, str]] = None):
        self.argv = argv_for(stored, root)
        self.source_key = source_key
        #: The executor's progress touch, called per ``progress`` line.
        self.on_progress: Optional[Callable[[], object]] = None
        popen = popen or subprocess.Popen
        # No new session: the child stays in the executor's process group, so
        # worker-loop's kill of a stuck attempt stops it too (a child in its
        # own session would keep fetching after the executor died).
        # stderr is captured, bounded, for the FetchProblem detail (with DEVNULL, a git error never reaches the worker log).
        self.proc = popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env=child_env(environ), text=True,
                          shell=False)
        self._stderr = bytearray()
        self._stderr_lock = threading.Lock()
        self._stderr_pump: Optional[threading.Thread] = None
        stream = getattr(self.proc, "stderr", None)
        if stream is not None:
            # Drained all the time, so a chatty fetcher never blocks on a full pipe.
            self._stderr_pump = threading.Thread(target=self._drain, args=(stream,),
                                                 name="bf2-fetch-stderr", daemon=True)
            self._stderr_pump.start()

    def _drain(self, stream) -> None:
        """Keep the newest ``STDERR_KEEP_BYTES`` of the fetcher's stderr."""
        def keep(chunk: bytes) -> None:
            with self._stderr_lock:
                self._stderr += chunk
                del self._stderr[:-STDERR_KEEP_BYTES]
        try:
            fd = stream.fileno()
        except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
            fd = None
        try:
            if fd is not None:
                # The raw fd, not the text wrapper: os.read returns what is
                # there now, so a grandchild that keeps the pipe open (an ssh
                # left behind) cannot hold back what was already written.
                while True:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        return
                    keep(chunk)
            for chunk in iter(lambda: stream.read(65536), ""):
                keep(chunk.encode("utf-8", "replace") if isinstance(chunk, str) else chunk)
        except (OSError, ValueError):
            pass  # the pipe was closed under us: what was kept stays
        finally:
            try:
                stream.close()
            except Exception:  # noqa: BLE001 — closing a drained pipe never fails the fetch
                pass

    def stderr_tail(self, *, wait: float = 0.0) -> str:
        """The fetcher's last ``STDERR_TAIL_BYTES`` of stderr, redacted first
        and cut after. ``wait`` bounds how long it waits for the fetcher to
        exit and the pump to drain (never a kill: :meth:`close` does that)."""
        if wait > 0:
            try:
                self.proc.wait(timeout=wait)
            except Exception:  # noqa: BLE001 — TimeoutExpired: still running; read what is there
                pass
            if self._stderr_pump is not None:
                self._stderr_pump.join(timeout=min(wait, 2.0))
        with self._stderr_lock:
            raw = bytes(self._stderr)
        text = redact_detail(raw.decode("utf-8", "replace")).strip()
        cut = text.encode("utf-8")[-STDERR_TAIL_BYTES:]
        return cut.decode("utf-8", "ignore")

    def _with_stderr(self, exc: FetchProblem) -> FetchProblem:
        """``exc`` with the fetcher's stderr tail appended to its detail."""
        tail = self.stderr_tail(wait=STDERR_WAIT_S)
        if tail:
            exc.detail = f"{exc.detail}; stderr: {tail}" if exc.detail else f"stderr: {tail}"
            exc.args = (f"{exc.cls}: {exc.detail}",)
        return exc

    def _ask(self, req: dict) -> Iterator[dict]:
        try:
            self.proc.stdin.write(json.dumps(dict(req, v=VERSION)) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass  # the child exited; its error line (if any) is read below
        while True:
            raw = self.proc.stdout.readline(MAX_LINE)
            if not raw:
                # EOF is not exit: bound the wait.
                try:
                    code = self.proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    code = self.proc.wait()
                if code == EXIT_AUTH:
                    raise AuthExpired("unknown", self.source_key, "the reader stopped on sign-in")
                raise FetchProblem("transient", f"the reader exited ({code})")
            if not raw.endswith("\n"):
                raise FetchProblem("transient", "an answer line from the reader was cut")
            try:
                yield json.loads(raw)
            except ValueError:
                raise FetchProblem("transient", "the reader answered with something unreadable") \
                    from None

    def list(self, watermark, window: Optional[dict]) -> Listing:
        try:
            return _listing(self._ask({"op": "list", "watermark": watermark, "window": window}),
                            self.source_key, self.on_progress)
        except FetchProblem as exc:
            raise self._with_stderr(exc)

    def fetch(self, refs: Sequence[UnitRef]) -> Iterator[object]:
        try:
            yield from _fetched(self._ask({"op": "fetch",
                                           "refs": [r.model_dump() for r in refs]}),
                                self.source_key, self.on_progress)
        except FetchProblem as exc:
            raise self._with_stderr(exc)

    def close(self) -> None:
        try:
            self.proc.stdin.write(json.dumps({"op": "close", "v": VERSION}) + "\n")
        except (BrokenPipeError, OSError, ValueError):
            pass
        # Closed on their own, so a child that already exited (the write above
        # broke its pipe) leaves no open file behind.
        _close_quietly(self.proc.stdin)
        try:
            self.proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        _close_quietly(getattr(self.proc, "stdout", None))


def _close_quietly(stream) -> None:
    """Close a child's pipe; a pipe that is already broken or closed is fine."""
    if stream is None:
        return
    try:
        stream.close()
    except (BrokenPipeError, OSError, ValueError):
        pass
