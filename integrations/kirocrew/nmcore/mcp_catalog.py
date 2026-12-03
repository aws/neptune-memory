# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The optional-MCP catalog: which servers a project may be wired to.

No side effects on import. The records come from the edition of the tree this
app runs from (``EditionContext.tool_catalog()``, edition hooks v4 H1); the
public edition has none, so the interview there offers what the host already
declares and what the user adds by command. It answers the questions the
interview has to ask about a server the user names:

* **is it here?** — resolved beyond ``$PATH``, because some installers put
  servers into directories that are typically not on it (each record names
  its own ``resolve_paths``);
* **can it authenticate?** — never by attempting auth, and never by reading a
  sign-in cookie or token file. A record's sign-in steps (``auth.human_steps``)
  are irreducibly human, so they are reported as steps for the user and never
  run;
* **does it start, and what does it advertise?** — :func:`probe_command`, which
  spawns the process and speaks MCP to it. Starting is not signing in; see that
  function for the blind spot it shares with KiroCrew's own probe;
* **what may be auto-approved?** — reads only. A write tool stays invocable and
  keeps prompting.

There is no adapter → server table here: which server reads a source family
is the project's own recorded decision. :func:`detected` covers the server this
host has and the catalog does not — reported, never installed, nothing about it
auto-approved.

Grew out of ``bin/setup``'s ``_OPTIONAL_MCPS`` 3-tuple, which gated a server on
``shutil.which`` and pruned it when the command stopped resolving. Same rules,
widened to a record so the interview can explain a server rather than just
declare it.

Pure stdlib, like the rest of ``nmcore``.

@module nmcore.mcp_catalog
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time

from . import kirocrew_config_dir, log, read_json
from . import wiring

#: Closed enum. The interview groups the catalog by these, so a new value is a
#: UI change, not a data change.
CATEGORIES = ("comms", "calendar", "docs", "code", "builder")

#: NeptuneMemory's own agent roles, as ``bin/setup`` materializes them. Used for
#: per-role visibility: a server the researcher needs is not one the reviewer
#: needs, and a closed list is what keeps ``roles`` honest.
ROLES = (
    "primary",
    "orchestrator",
    "reviewer",
    "implementer",
    "researcher",
    "explorer",
    "builder",
    "librarian",
    "writer",
)

#: This app's own servers, by name and by ``<name>:<sub>`` prefix. Filtered out
#: of :func:`detected` — the plumbing doing the attaching is not a project data
#: source, and offering it back invites a user to attach it to an adapter.
_OURS = "neptune-memory"

_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,48}$")

#: Value shape for an env pass-through. Never a secret: these are aliases and
#: flags, and a value that fails this is dropped rather than written.
_ENV_PASSTHROUGH_RE = re.compile(r"^[A-Za-z0-9._@:+=,/-]{1,256}$")

# Where the records come from. Read per call through :func:`_context`, never at
# import: the edition is a property of the tree the gateway runs this app from
# (``nmcore.edition.tree_context``), and a test swaps in a fixture context.
#
# The records are the edition's ``tool_catalog()`` answer, already validated by
# the core when the edition loaded (``plugins.validate_tool_catalog``). Their
# read tools are cribbed from the agents that own those servers and from each
# server's own advertised inventory, never invented, because an auto-approved
# tool that turns out to write is the one mistake a later config pass cannot
# undo. The public edition answers ``{}``: the interview then offers only what
# the host already declares (:func:`detected`) and what the user adds by
# command, and auto-approves none of it.
#
# ``env_keys`` maps an env name to a pinned value, or to ``None`` for "pass the
# ambient value through if it is set and safe". No record holds a secret.

#: Edition load errors already logged, so a broken install is said once per
#: process and per reason rather than on every read.
_reported: set = set()


def _context():
    """The EditionContext of this app's tree (see ``nmcore.edition``)."""
    from . import edition  # noqa: PLC0415 — stdlib-only, imported on first use

    return edition.tree_context()


def _edition_answer(method: str) -> dict:
    """One dict-valued EditionContext answer, or ``{}`` when it cannot be had.

    Fails closed: an internal tree whose companion does not load offers no
    catalog server at all (and so auto-approves nothing) instead of falling
    back to another table. The reason is logged once; reads never raise,
    because the GET route renders the detected tier even then.
    """
    try:
        value = getattr(_context(), method)()
    except Exception as exc:  # noqa: BLE001 — EditionUnavailable or a bad hook
        reason = f"{type(exc).__name__}: {exc}"
        if reason not in _reported:
            _reported.add(reason)
            log(f"mcp-catalog: edition {method}() unavailable, no catalog "
                f"server is offered: {reason}")
        return {}
    return value if isinstance(value, dict) else {}


def _records() -> dict:
    """The edition's catalog records, keyed by server key, in its order."""
    return _edition_answer("tool_catalog")


def _search_dirs() -> tuple:
    """Install dirs for a command that is not on ``$PATH``, in search order.

    Every catalog record's own ``resolve_paths`` first, then the edition's
    ``host_tooling()["bin_dirs"]``; each dir once. Empty in the public edition,
    where a command must be on ``$PATH`` (or given as an absolute path).
    """
    out: list = []
    for rec in _records().values():
        for d in rec.get("resolve_paths") or ():
            if isinstance(d, str) and d and d not in out:
                out.append(d)
    for d in _edition_answer("host_tooling").get("bin_dirs") or ():
        if isinstance(d, str) and d and d not in out:
            out.append(d)
    return tuple(out)


def catalog() -> dict:
    """The whole table, as plain JSON-safe data.

    Copied out, so a caller that mutates a record cannot change what the next
    interview sees. Each record carries ``tier: "catalog"`` so one loop can
    render these and :func:`detected` together — the tier is derived, which is
    why it is stamped here rather than kept in the table.
    """
    out = {}
    for key, rec in _records().items():
        plain = _plain(rec)
        plain["tier"] = "catalog"
        out[key] = plain
    return out


def detected(known=None) -> list:
    """Servers this host already has that the catalog does not know — Tier 2.

    Read from the three places the host records a server, in the order
    ``GET /api/mcp`` merges them: the crew scope this app also writes, the kiro
    global the dashboard's own MCP settings write, and the primary agent config
    kiro-cli actually starts servers from. Deliberately NOT the other ~100 files
    in ``~/.kiro/agents``: an agent manager renders those role configs, and a server
    present in one of them is present because some other agent's owner put it
    there, not because this host offers it.

    The record is DESCRIPTIVE, not installable. ``args`` and ``env_keys`` come
    back empty even when the host's entry carries them, and a remote server's
    ``url`` is never echoed: an ``env`` map is where a credential lives, and a
    url can carry a token in its query. Nothing here is auto-approved either —
    ``read_tools`` is empty because the app cannot vouch that any tool of a
    server it has no record of is read-only, and an auto-approved write is the
    one mistake a later config pass cannot undo.

    ``auth`` is reported as ``kind: "unknown"`` with no steps. Inventing an auth
    model for a server we do not know would put a fabricated sign-in step in front
    of a user whose server needs something else entirely.

    Never raises: a missing or unparseable file contributes nothing.

    @param known Extra names to treat as already accounted for. The catalog's
        own keys and this app's servers are always excluded
    @returns Catalog-shaped records with ``tier: "detected"``, sorted by key
    """
    skip = set(_records())
    for name in known or ():
        if isinstance(name, str):
            skip.add(name)

    out: dict = {}
    for source, path in _detect_sources():
        servers = read_json(path, {}).get("mcpServers")
        if not isinstance(servers, dict):
            continue
        for name, entry in servers.items():
            # The name becomes an ``mcpServers`` key and an ``@<name>`` tool ref
            # downstream, so it is gated on the same regex ``wiring.mcp_spec``
            # uses rather than on ``_KEY_RE``, which has no colon and would
            # reject every ``<app>:<server>`` entry the host legitimately holds.
            if not isinstance(name, str) or not wiring.SERVER_NAME_RE.match(name):
                continue
            if name in skip or name in out:
                continue  # first source wins, which is the host's own priority
            if name == _OURS or name.startswith(_OURS + ":"):
                continue
            out[name] = _detected_record(name, entry, source)
    return [out[key] for key in sorted(out)]


def resolve(key: str) -> str:
    """Absolute path to the server's executable, or ``""``.

    ``$PATH`` first (``shutil.which``), then the record's own ``resolve_paths``:
    install directories, named by the edition, that are typically NOT on
    ``$PATH``. Without the fallback a working install goes undetected, and since
    :func:`prune_unresolvable` treats non-resolving as uninstalled, it would
    then be actively pruned.
    """
    return _resolve_record(_records().get(_clean_key(key)))


def _resolve_record(rec) -> str:
    """:func:`resolve` for a record already in hand (``None``: not in the catalog)."""
    if rec is None:
        return ""
    path = shutil.which(rec["command"])
    if path:
        return path
    for d in rec["resolve_paths"]:
        cand = os.path.join(os.path.expanduser(d), rec["command"])
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


def probe_auth(key: str) -> dict:
    """What is known about this server's readiness, without attempting auth.

    Runs only the checks the record's ``auth.probe`` names, all of them local
    and read-only. ``verified`` is False whenever the record carries human
    steps: an ambient sign-in can be confirmed only by using it, and this must
    never read a sign-in cookie or token file to guess.

    @returns ``{ok, key, display_name, kind, resolved, verified,
        checks:[{name, ok, detail}], human_steps:[{tool, command, why}]}``
    """
    clean = _clean_key(key)
    rec = _records().get(clean)
    if rec is None:
        return {
            "ok": False,
            "key": str(key)[:64],
            "display_name": "",
            "kind": "",
            "resolved": "",
            "verified": False,
            "checks": [{"name": "known", "ok": False, "detail": "not in the catalog"}],
            "human_steps": [],
        }

    resolved = _resolve_record(rec)
    where = ", ".join(rec["resolve_paths"])
    missing = f"{rec['command']} not on PATH or in {where}" if where else \
        f"{rec['command']} not on PATH"
    checks = []
    for name in rec["auth"]["probe"]:
        if name == "resolves":
            checks.append({
                "name": "resolves",
                "ok": bool(resolved),
                "detail": resolved or missing,
            })
        elif name == "not-quarantined":
            q = _quarantine_reason(clean)
            checks.append({"name": "not-quarantined", "ok": not q, "detail": q})
    steps = [dict(s) for s in rec["auth"]["human_steps"]]
    return {
        "ok": all(c["ok"] for c in checks),
        "key": clean,
        "display_name": rec["display_name"],
        "kind": rec["auth"]["kind"],
        "resolved": resolved,
        "verified": not steps,
        "checks": checks,
        "human_steps": steps,
    }


#: Handshake bounds. Short on purpose: an operator is waiting on this inside a
#: request, and a longer wait buys the same answer. KiroCrew's own probe allows
#: 15s per read (``dashboard.mcp_probe_timeout_secs``); a server that needs more
#: than this is one the host's probe will report on afterwards anyway.
PROBE_TIMEOUT_SECS = 8.0
#: Non-JSON lines tolerated before stdout is declared unusable. KiroCrew's reader
#: allows 50 of these, because plenty of servers print a banner first.
_PROBE_MAX_BANNER_LINES = 50
#: Bytes read from stdout in total. A server that streams without ever answering
#: must not be able to grow this process. One line may use the whole budget:
#: real servers answer tools/list on a single line (some with ~150 KB), and a
#: smaller per-line cap split that answer into chunks that never parsed, which
#: then read as a timeout.
_PROBE_MAX_BYTES = 512 * 1024
_PROBE_MAX_LINE = _PROBE_MAX_BYTES
_PROBE_MAX_TOOLS = 200
_PROBE_MAX_ERROR = 400
_PROBE_STDERR_BYTES = 4096
#: A server that is asked to stop by having its stdin closed either goes at once
#: or is not going to; the wait is a courtesy, not a budget, and it is paid twice
#: on the worst path.
_PROBE_TEARDOWN_SECS = 1.0
#: The version KiroCrew's probe declares. Matched deliberately: a server that
#: refuses this handshake is one the host would not have started either.
_PROBE_PROTOCOL = "2024-11-05"
_PROBE_CLIENT = {"name": "neptune-memory-probe", "version": "1.0.0"}

#: Stand-ins used to ask ``wiring.mcp_spec`` about one field at a time. Neither
#: is ever registered or run — see :func:`spec_field_error`.
_SPEC_OK_NAME = "probe"
_SPEC_OK_COMMAND = "/bin/true"


def spec_field_error(name: object, command: object, args=(), env_keys=()) -> tuple:
    """Which field ``wiring.mcp_spec`` would refuse, and a reason for a human.

    ``mcp_spec`` already owns the shape of every one of these — the server name,
    the ABSOLUTE command path, the args and the env NAMES — and returns ``None``
    for the lot without saying which. Rather than copy four regexes out of it and
    let the copies drift, this asks it one field at a time with known-good
    stand-ins for the others. Nothing built here is registered or run.

    @returns ``(field, reason)``, or ``("", "")`` when every field is acceptable
    """
    if wiring.mcp_spec(name, _SPEC_OK_COMMAND) is None:
        return (
            "name",
            "must be a lowercase server name of 2-63 characters: letters, digits, "
            "'-', '_' or ':'",
        )
    if wiring.mcp_spec(_SPEC_OK_NAME, command) is None:
        return (
            "command",
            "must be an ABSOLUTE path to the executable. A bare name would be "
            "resolved against whatever $PATH the gateway happens to hold, which is "
            "not the same program on two hosts",
        )
    if wiring.mcp_spec(_SPEC_OK_NAME, _SPEC_OK_COMMAND, args) is None:
        return "args", "every argument must be a non-empty single-line string"
    for key in env_keys or ():
        # A value is supplied here only so the NAME reaches the name check; no
        # value from a caller is ever written. See ``routes.post_bootstrap_custom``.
        if wiring.mcp_spec(_SPEC_OK_NAME, _SPEC_OK_COMMAND, env={key: "x"}) is None:
            return "env_keys", f"{str(key)[:64]!r} is not an environment variable name"
    return ("", "")


def probe_command(command: object, args=()) -> dict:
    """Start the server and ask it what it does. Never raises.

    Speaks MCP over stdio exactly as KiroCrew's own
    ``mcp_discovery.probe_server`` does, so a pass here predicts a pass there:
    newline-delimited JSON-RPC, protocol ``2024-11-05``, ``initialize`` then the
    ``notifications/initialized`` notification then ``tools/list``, non-JSON
    banner lines skipped, and a response recognised by carrying ``id``.

    **What this cannot determine.** Whether anyone is signed in. A stdio server
    spawns and answers both calls with an expired credential or none at all, and
    KiroCrew reports that server ``ok`` too — its ``needs_auth`` state exists
    only on the remote HTTP path. So ``started: true`` means "the process ran and
    its tool list parsed", and no caller may render it as authenticated. It also
    says nothing about whether those tools would succeed if called.

    **Weaker than the host's probe in one way.** KiroCrew wraps its spawn in
    ``sandboxed_spawn_argv`` with a credential-scrubbed environment; this is a
    plain child of the gateway and inherits its environment, which is also how the
    server will be started for real. The command is validated as an absolute path
    by ``wiring.mcp_spec`` first and is exec'd directly — never through a shell.

    Bounded everywhere: one short timeout per read, a cap on total stdout, on the
    length of one line, on banner lines and on the tool count. A timeout is
    ``started: false`` with the reason said out loud.

    @param command Absolute path to the executable
    @param args Argument list, as ``mcp_spec`` validates it
    @returns ``{started: bool, tools: [name], error: str}`` — ``error`` is empty
        only when both calls answered
    """
    field, reason = spec_field_error(_SPEC_OK_NAME, command, args)
    if field:
        return _probe_result(False, [], f"{field}: {reason}")
    argv = [str(command), *[str(a) for a in args]]
    if not (os.path.isfile(argv[0]) and os.access(argv[0], os.X_OK)):
        return _probe_result(False, [], f"{argv[0]} is not an executable file on this host")

    proc = None
    try:
        proc = subprocess.Popen(  # noqa: S603 — argv, no shell, absolute path checked above
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=(os.name == "posix"),
        )
        out = _LineReader(proc.stdout)
        err = _TailReader(proc.stderr)
        started, tools, error = _handshake(proc, out)
        # stderr is drained only on failure, and from a buffer a thread already
        # filled — a blocking read on a server that is still running would hang
        # the request this probe is answering.
        if error:
            tail = err.tail()
            if tail:
                error = f"{error}; stderr: {tail}"
        return _probe_result(started, tools, error)
    except Exception as exc:  # noqa: BLE001 — a probe reports, it never fails a turn
        return _probe_result(False, [], f"{type(exc).__name__}: {exc}")
    finally:
        _reap(proc)


def select_for_project(keys, roles=()) -> list:
    """Turn the interview's picks into installable wiring specs.

    A key that does not resolve on this host contributes nothing: a declared
    server whose command is missing makes kiro-cli report a failed MCP at every
    startup and gets it quarantined after three tries, which is the whole
    reason the prior art gated on ``which`` in the first place. A server that is
    present but already quarantined is still declared — see the log line below
    for why — so call :func:`probe_auth` first if the answer matters.

    @param keys Catalog keys chosen for this project
    @param roles Restrict visibility to these NeptuneMemory roles; empty means
        every agent config on the host, which is what the imperative fan-out
        exists to reach
    @returns ``wiring.mcp_spec`` records, in catalog order
    """
    want_roles = {r for r in roles if r in ROLES}

    def _agents(rec) -> tuple | None:
        if not want_roles:
            return ()
        agents = tuple(_role_config(r) for r in rec["roles"] if r in want_roles)
        return agents or None  # None: serves none of the requested roles

    return _catalog_specs(keys, _agents)


def select_for_agents(keys, agents) -> list:
    """Catalog picks as specs pinned to an explicit agent-config set.

    The simplified global wiring: every selected server reaches the same,
    NAMED set of agent configs, rather than a per-role subset nobody can
    predict from the page. The pin is the safety property — an empty
    ``agents`` on a spec means every config in ``~/.kiro/agents``, and the
    per-turn repair would then keep a fan-out to ~105 foreign configs alive.

    @param keys Catalog keys selected
    @param agents Agent-config stems to pin every spec to (must be non-empty)
    @returns ``wiring.mcp_spec`` records, in catalog order
    """
    pinned = tuple(str(a) for a in agents if a)
    if not pinned:
        log("mcp-catalog: select_for_agents refused — an empty agent pin fans out everywhere")
        return []
    return _catalog_specs(keys, lambda rec: pinned)


def _catalog_specs(keys, agents_of) -> list:
    """Shared body of the two selectors: resolve, gate, and build each spec."""
    wanted = {_clean_key(k) for k in keys}
    wanted.discard("")
    out = []
    for key, rec in _records().items():
        if key not in wanted:
            continue
        path = _resolve_record(rec)
        if not path:
            log(f"mcp-catalog: {key} does not resolve on this host — not declared")
            continue
        quarantined = _quarantine_reason(key)
        if quarantined:
            # Declared anyway — the user asked for it, quarantine is clearable,
            # and refusing here would be a silent veto. Said out loud instead, so
            # a noisy config is a reported outcome rather than a surprise.
            log(f"mcp-catalog: {key} is {quarantined}; declaring it as requested")
        agents = agents_of(rec)
        if agents is None:
            continue
        spec = wiring.mcp_spec(
            key,
            path,
            list(rec["args"]),
            _entry_env(rec),
            list(rec["read_tools"]),
            agents=agents,
        )
        if spec is not None:
            out.append(spec)
    return out


def detected_spec(name: str, entry: object, agents) -> tuple:
    """Adopt a server the host already declares into an installable spec.

    The host's own entry — command, args, env — becomes the spec, because the
    same user already owns and runs that entry wherever it was detected;
    nothing here is invented. What IS ours to decide is bounded hard:

    * **the agent pin** — the caller's closed set, never every config;
    * **no auto-approval** — ``read_tools`` stays empty, because the app cannot
      vouch that any tool of a server it never described is read-only;
    * **no marker** — ownership falls to ``_is_our_entry``'s command-basename
      rule, so removal touches only entries launching the same program.

    A bare command name is resolved against ``$PATH`` and the edition's install
    dirs (:func:`_search_dirs`): ``wiring.mcp_spec`` requires an absolute path,
    and the host's files legitimately hold bare names.

    Every field still passes ``wiring.mcp_spec`` validation. An entry it
    refuses — an env VALUE outside the safe shape is the expected case — is
    reported, not repaired: silently dropping the env would register a server
    that starts unconfigured.

    @param name Server name as the host declares it
    @param entry The host's ``mcpServers`` value for that name
    @param agents Agent-config stems to pin the spec to (must be non-empty)
    @returns ``(spec, "")`` on success, ``(None, reason)`` when not adoptable
    """
    pinned = tuple(str(a) for a in agents if a)
    if not pinned:
        return None, "an empty agent pin would fan the server out to every config"
    if not isinstance(entry, dict):
        return None, "the host's entry is not an object"
    raw_cmd = str(entry.get("command") or "").strip()
    if not raw_cmd:
        return None, "the host's entry has no command (a remote/url server cannot be adopted)"
    command = raw_cmd
    if not command.startswith("/"):
        command = shutil.which(raw_cmd) or ""
        if not command:
            for d in _search_dirs():
                cand = os.path.join(os.path.expanduser(d), raw_cmd)
                if os.path.isfile(cand) and os.access(cand, os.X_OK):
                    command = cand
                    break
        if not command:
            return None, f"{raw_cmd!r} does not resolve on this host"
    args = [a for a in (entry.get("args") or []) if isinstance(a, str)]
    env = entry.get("env") if isinstance(entry.get("env"), dict) else {}
    spec = wiring.mcp_spec(name, command, args, env, read_tools=(), agents=pinned)
    if spec is None:
        return None, (
            "the host's entry could not be adopted as-is (a field failed validation "
            "— an env value outside the safe shape is the usual reason); manage this "
            "server in KiroCrew's MCP settings instead"
        )
    return spec, ""


def prune_unresolvable(keys) -> list:
    """Which of these keys no longer resolve, and must be unwired.

    A selection is otherwise purely additive: a server written into a config by
    an earlier run survives its package being uninstalled, and kiro-cli then
    tries to start a command that is gone.
    Feed the result to ``wiring.remove_agent_mcp_servers``.

    Unknown keys are returned too: a key that left the catalog is one nothing
    here can keep working either.

    @returns The subset of *keys* to remove, in the order given
    """
    records = _records()
    out = []
    for key in keys:
        clean = _clean_key(key)
        if not clean or not _resolve_record(records.get(clean)):
            out.append(clean or str(key)[:64])
    return out


# ============================================================================
# Helpers
# ============================================================================


class _LineReader:
    """stdout as a queue of decoded lines, filled by a daemon thread.

    A thread rather than ``selectors`` because the caller needs ONE deadline per
    read and a pipe read cannot be interrupted; daemon so a server that never
    closes its stdout cannot outlive the gateway. Bounded twice — a single
    absurdly long line and a stream that never stops are different failures and
    both have to be survivable.
    """

    def __init__(self, stream) -> None:
        self._q: queue.Queue = queue.Queue()
        self._stream = stream
        #: Set when stdout went past ``_PROBE_MAX_BYTES``: the end of input is
        #: then "too much output", not "the process stopped answering".
        self.overflow = False
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()

    def _pump(self) -> None:
        total = 0
        try:
            while True:
                raw = self._stream.readline(_PROBE_MAX_LINE + 1)
                if not raw:
                    break
                total += len(raw)
                if total > _PROBE_MAX_BYTES:
                    self.overflow = True
                    self._q.put(None)
                    return
                self._q.put(raw)
        except Exception:  # noqa: BLE001 — the pipe dying is the normal ending
            pass
        self._q.put(None)

    def line(self, deadline: float) -> str | None:
        """The next line, or ``None`` at EOF/limit. Raises ``TimeoutError``."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        try:
            raw = self._q.get(timeout=remaining)
        except queue.Empty:
            raise TimeoutError from None
        if raw is None:
            return None
        return raw.decode("utf-8", "replace").strip()


class _TailReader:
    """A bounded tail of stderr, filled by a daemon thread and read once."""

    def __init__(self, stream) -> None:
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._stream = stream
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        try:
            while True:
                chunk = self._stream.read(1024)
                if not chunk:
                    return
                with self._lock:
                    if len(self._buf) < _PROBE_STDERR_BYTES:
                        self._buf.extend(chunk[: _PROBE_STDERR_BYTES - len(self._buf)])
        except Exception:  # noqa: BLE001 — same as above
            pass

    def tail(self) -> str:
        with self._lock:
            raw = bytes(self._buf)
        return _clean_line(raw.decode("utf-8", "replace"))


def _rpc(proc, payload: dict) -> None:
    """Write one newline-delimited JSON-RPC message to the child's stdin."""
    proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
    proc.stdin.flush()


def _response(reader: _LineReader, deadline: float) -> dict | None:
    """The next JSON-RPC RESPONSE on stdout, or ``None``.

    Skips what KiroCrew's reader skips and for the same reasons: blank lines, a
    non-JSON banner (bounded, because plenty of servers print one), and
    notifications — a response is recognised by carrying ``id``.
    """
    banner = 0
    while True:
        line = reader.line(deadline)
        if line is None:
            return None
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            banner += 1
            if banner > _PROBE_MAX_BANNER_LINES:
                return None
            continue
        if isinstance(parsed, dict) and "id" in parsed:
            return parsed


def _rpc_error(resp: dict) -> str:
    """The ``error.message`` a server answered with, bounded, or ``""``."""
    err = resp.get("error")
    if not isinstance(err, dict):
        return ""
    return _clean_line(str(err.get("message") or "an unnamed JSON-RPC error"))


def _handshake(proc, reader: _LineReader) -> tuple:
    """``initialize`` + ``tools/list``. ``(started, tools, error)``.

    ``started`` turns True the moment ``initialize`` is answered without an
    error: the process ran and speaks the protocol. A ``tools/list`` that then
    fails leaves ``started`` True with the reason attached, because "it starts but
    lists nothing" and "it does not start" are different problems for the reader.
    """
    try:
        _rpc(proc, {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": _PROBE_PROTOCOL,
                "capabilities": {},
                "clientInfo": dict(_PROBE_CLIENT),
            },
        })
        resp = _response(reader, time.monotonic() + PROBE_TIMEOUT_SECS)
    except TimeoutError:
        return False, [], f"no answer to initialize within {PROBE_TIMEOUT_SECS:g}s"
    except OSError as exc:
        return False, [], f"the process closed its input before answering initialize ({exc})"
    if resp is None:
        return False, [], "the process produced no JSON-RPC response and exited"
    failed = _rpc_error(resp)
    if failed:
        return False, [], f"initialize: {failed}"

    try:
        _rpc(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        _rpc(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        listed = _response(reader, time.monotonic() + PROBE_TIMEOUT_SECS)
    except TimeoutError:
        return True, [], f"started, but no answer to tools/list within {PROBE_TIMEOUT_SECS:g}s"
    except OSError as exc:
        return True, [], f"started, but the process closed before listing its tools ({exc})"
    if listed is None:
        if getattr(reader, "overflow", False):
            return True, [], (f"started, but its output exceeded the probe's "
                              f"{_PROBE_MAX_BYTES // 1024} KB limit before tools/list was answered")
        return True, [], "started, but produced no response to tools/list"
    failed = _rpc_error(listed)
    if failed:
        return True, [], f"tools/list: {failed}"
    result = listed.get("result")
    raw = result.get("tools") if isinstance(result, dict) else None
    if not isinstance(raw, list):
        return True, [], "tools/list: malformed response (no tools list)"
    return True, _tool_names(raw), ""


def _tool_names(raw: list) -> list:
    """Tool names only, deduped, bounded, and only where the name is a string.

    KiroCrew keeps any truthy ``name``; this keeps only strings, because these go
    into a JSON response a page renders. An empty list is a legitimate answer —
    a server may advertise resources and no tools.
    """
    out: list = []
    for item in raw[: _PROBE_MAX_TOOLS * 4]:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str):
            continue
        clean = _clean_line(name)[:64]
        if clean and clean not in out and len(out) < _PROBE_MAX_TOOLS:
            out.append(clean)
    return out


def _clean_line(text: str) -> str:
    """One printable line, bounded. Everything here reaches a page and a log."""
    flat = "".join(ch if ch >= " " and ch != "\x7f" else " " for ch in str(text))
    return " ".join(flat.split())[:_PROBE_MAX_ERROR]


def _probe_result(started: bool, tools: list, error: str) -> dict:
    return {"started": bool(started), "tools": list(tools), "error": _clean_line(error)}


def _reap(proc) -> None:
    """Close stdin, wait briefly, then kill — the process group on POSIX.

    The group, because the spawn used ``start_new_session``: a server that forks a
    helper and exits leaves the helper holding the pipe, and KiroCrew's own probe
    kills the group for exactly that reason.
    """
    if proc is None:
        return
    try:
        if proc.stdin is not None:
            proc.stdin.close()
    except Exception:  # noqa: BLE001
        pass
    try:
        proc.wait(timeout=_PROBE_TEARDOWN_SECS)
    except Exception:  # noqa: BLE001 — including TimeoutExpired
        try:
            proc.kill()
            proc.wait(timeout=_PROBE_TEARDOWN_SECS)
        except Exception:  # noqa: BLE001
            pass
    if os.name == "posix" and isinstance(proc.pid, int) and proc.pid > 1:
        try:
            os.killpg(proc.pid, 9)
        except (ProcessLookupError, PermissionError, OSError):
            pass  # the group is already empty, which is the good case
    for stream in (proc.stdout, proc.stderr):
        try:
            if stream is not None:
                stream.close()
        except Exception:  # noqa: BLE001
            pass


def _detect_sources() -> tuple:
    """``(label, path)`` for every place the host records an MCP server.

    Resolved per call, not at import: both roots come from the environment, and
    a module-level tuple would freeze whichever ``HOME`` loaded us — the exact
    shape of the leak that rewrote 17 real agent configs from a test tmpdir.
    """
    crew = kirocrew_config_dir()
    # One definition of "where HOME puts the agents dir", read from ``wiring``
    # rather than copied, so the two cannot drift.
    agents = wiring.kiro_agents_dir()
    return (
        ("crew", crew / "mcp.json"),
        ("kiro-global", agents.parent / "settings" / "mcp.json"),
        ("primary-agent", agents / "kirocrew.json"),
    )


def _detected_record(name: str, entry: object, source: str) -> dict:
    """One Tier-2 server, in the shape :func:`catalog` returns.

    ``display_name`` is the host's own key rather than prose: a friendlier name
    invented here would be the app claiming to know a server it does not.
    """
    command = ""
    if isinstance(entry, dict):
        raw = entry.get("command")
        if isinstance(raw, str):
            # Basename only, bounded. This file is writable by any agent's file
            # tools, and the value ends up in a report a human reads.
            command = os.path.basename(raw.strip())[:64]
    enabled = not (isinstance(entry, dict) and entry.get("disabled"))
    return {
        "key": name,
        "display_name": name,
        # Empty on purpose: what this server reads is exactly what the app does
        # not know. A guessed category would sort it under a source type nobody
        # verified.
        "category": "",
        "command": command,
        "args": [],
        "env_keys": {},
        "read_tools": [],
        "resolve_paths": [],
        "auth": {"kind": "unknown", "probe": [], "human_steps": []},
        "roles": [],
        "tier": "detected",
        "source": source,
        "enabled": bool(enabled),
    }


def _clean_key(key: object) -> str:
    """A catalog key, validated against the closed set before use."""
    if not isinstance(key, str) or not _KEY_RE.match(key):
        return ""
    return key


def _role_config(role: str) -> str:
    """The agent-config stem ``bin/setup`` writes for a role."""
    return "NeptuneMemory" if role == "primary" else "NeptuneMemory" + role.capitalize()


def _entry_env(rec: dict) -> dict:
    """The server's ``env``: pinned values, plus safe ambient pass-throughs.

    A pass-through whose ambient value fails ``_ENV_PASSTHROUGH_RE`` is dropped
    rather than written — the server keeps its own default, which is a better
    outcome than a config file carrying an unreviewable string.
    """
    env = {}
    for name, pinned in rec["env_keys"].items():
        if pinned is not None:
            env[name] = pinned
            continue
        val = os.environ.get(name, "").strip()
        if not val:
            continue
        if _ENV_PASSTHROUGH_RE.match(val):
            env[name] = val
        else:
            log(f"mcp-catalog: {rec['key']}: dropped unsafe ambient {name}")
    return env


def _quarantine_reason(key: str) -> str:
    """KiroCrew's own verdict on this server, or ``""``.

    Read because the quarantine is sticky: three consecutive probe failures
    marks a server and the entry is deliberately not unmounted, so wiring a
    broken server leaves a permanently noisy config. Reading it here is how the
    interview reports "installed, but this host cannot start it" instead of
    declaring success.
    """
    doc = read_json(kirocrew_config_dir() / "mcp-quarantine.json", {})
    servers = doc.get("servers")
    rec = servers.get(key) if isinstance(servers, dict) else None
    if not isinstance(rec, dict) or not rec.get("crossed_at"):
        return ""
    # Both values are bounded on the way out: this store is not fenced under
    # KiroCrew's own secret-leaf rules, so an agent's file tools or a hand-edit
    # can put anything in it, and this string ends up in a report a human reads.
    fails = str(rec.get("fails"))[:12]
    status = str(rec.get("last_status") or "error")[:40]
    return f"quarantined by KiroCrew after {fails} {status} probe(s)"


def _plain(value):
    """Tuples to lists, recursively — the table is JSON-serialized by callers."""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(v) for v in value]
    return value
