# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``neptune-memory mcp catalog|list|add|remove`` — extra MCP servers on the NM agents.

Adds a server (a KiroCrew-app catalog entry such as ``slack-mcp``, or a custom
``--name/--command``) to the kiro-cli agent configs that run NeptuneMemory
work — by default ``~/.kiro/agents/NeptuneMemory*.json`` — and auto-approves
only the READ tools the user names (or the catalog vouches for) and the
server's own probe actually advertises.

The rules, because every one of them guards a real hazard:

* **Validated with our own ``fullmatch`` regexes** — a value with a trailing
  newline passes ``re.match(...$)`` and ends up in a JSON file a shell or
  kiro-cli parses; ``fullmatch`` refuses it.
* **Env keys that change how a process loads code** (``LD_*``, ``DYLD_*``,
  ``PYTHON*``, ``NODE_OPTIONS``, ``BASH_ENV``, ``ENV``), redirect AWS
  (``AWS_ENDPOINT_URL*``) or reach into NeptuneMemory's own configuration
  (``NEPTUNE_*``) are refused outright.
* **Unattended workers.** ``bin/worker-loop`` runs kiro-cli with
  ``supervisor.worker_options`` (default ``--trust-all-tools``): EVERY tool of
  a server on a NeptuneMemory* agent then runs without a prompt in an
  unattended worker. That needs ``--allow-unattended`` and the tool list is
  printed as a warning.
* **Never** the ``neptune-memory`` server, never a same-named entry we did not
  write (refused, not merged), never the bare ``@name`` in ``allowedTools``
  (that would approve every tool, writes included).
* **Writes** are a locked read-merge-write that also takes the KiroCrew app's
  own ``.wiring.lock`` over ``~/.kiro/agents``, back the file up
  once, and are recorded in control.json ``services.mcp.<name>`` so ``remove``
  reverses exactly what ``add`` did — and only while the entry is still
  byte-identical to what we wrote.

@module neptune_memory.control.mcpmgmt
"""

from __future__ import annotations

import fnmatch
import json
import math
import os
import re
import shlex
import sys
from pathlib import Path

from . import fsutil, output, paths, registry

EX_OK, EX_FAIL, EX_USAGE = 0, 1, 2

SERVER_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
ENV_KEY_RE = re.compile(r"[A-Z_][A-Z0-9_]{0,63}")
READ_TOOL_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}")
#: A pass-through value copied from the ambient environment for a catalog
#: ``env_keys`` entry: flags and aliases only, never anything secret-shaped.
_PASSTHROUGH_VALUE_RE = re.compile(r"[A-Za-z0-9._@:+=,/-]{1,256}")
MAX_ENV_VALUE = 1024

RESERVED_NAME = "neptune-memory"

#: Exact env keys and prefixes we never write into a server entry: anything
#: that changes which code a server or its children load or run. PATH picks
#: the binaries a server's own children run and IFS changes shell word
#: splitting. The values are stored in the agent file and used
#: on every real launch, not only the probe, so the list also covers module
#: search paths of the common MCP runtimes (Node, Perl, Ruby, Java), glibc's
#: loadable gconv/locale data, resolver and terminfo lookups, and git's own
#: GIT_* knobs (GIT_SSH_COMMAND, GIT_EXEC_PATH, ...).
ENV_DENY_EXACT = frozenset({
    "NODE_OPTIONS", "NODE_PATH", "BASH_ENV", "ENV", "PATH", "IFS", "PROMPT_COMMAND",
    "GCONV_PATH", "LOCPATH", "HOSTALIASES", "RES_OPTIONS", "LOCALDOMAIN", "TERMINFO", "TERMINFO_DIRS",
    "PERL5LIB", "PERL5OPT", "PERLLIB", "RUBYLIB", "RUBYOPT",
    "CLASSPATH", "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS",
    # glibc tunables, OpenSSL config/providers, npm's node options.
    "GLIBC_TUNABLES", "OPENSSL_CONF", "OPENSSL_MODULES", "NPM_CONFIG_NODE_OPTIONS",
    # Siblings in the same classes. Code loading (OpenSSL engines, Ruby
    # gems, the Java runtime); AWS config and
    # credential files and container-credential URIs (a config file can set
    # endpoint_url or credential_process, so it bypasses AWS_ENDPOINT_URL*);
    # TLS trust and proxies, which together turn a fetch into attacker code;
    # and the dotfile roots every child reads. AWS_PROFILE and AWS_REGION stay
    # allowed: picking a profile from the user's own ~/.aws/config is the
    # documented credential isolation for MCP servers (docs/DEPLOYMENT_TARGETS.md).
    "OPENSSL_ENGINES", "GEM_PATH", "GEM_HOME", "BUNDLE_GEMFILE", "JAVA_HOME",
    "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE", "AWS_CA_BUNDLE",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI", "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN", "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "NODE_TLS_REJECT_UNAUTHORIZED",
    "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
    "HOME", "ZDOTDIR", "XDG_CONFIG_HOME",
})
#: npm reads every npm_config_* key (registry, userconfig, script-shell, ...)
#: case-insensitively, and uv/pip/pipx index and config knobs pick what an
#: uvx/pipx launch fetches and runs.
ENV_DENY_PREFIXES = ("LD_", "DYLD_", "PYTHON", "AWS_ENDPOINT_URL", "NEPTUNE_", "GIT_",
                     "NPM_CONFIG_", "UV_", "PIP_", "PIPX_")

DEFAULT_AGENT_GLOB = "NeptuneMemory*.json"
TRUST_ALL = "--trust-all-tools"
#: config.py's default for supervisor.worker_options.
DEFAULT_WORKER_OPTIONS = TRUST_ALL


class McpError(RuntimeError):
    """A refusal with a user-facing reason (exit 1 unless ``usage``)."""

    def __init__(self, msg: str, *, usage: bool = False, remedy: str = ""):
        super().__init__(msg)
        self.usage = usage
        self.remedy = remedy


# ----------------------------------------------------------------- validation


def _no_c0(value: str) -> bool:
    """No C0 control character (0x00-0x1f, tab included) and no DEL (0x7f).

    Used for `command`/`args` and env values: they land in agent JSON a
    harness may hand to a shell and are echoed verbatim in plan/warning
    output, so ESC/BEL/BS there are terminal-escape injection, not data
    (env values).
    """
    return not any(ord(c) < 0x20 or ord(c) == 0x7F for c in value)


def validate_name(name: object) -> str:
    if not isinstance(name, str) or not SERVER_NAME_RE.fullmatch(name):
        raise McpError(f"invalid server name {name!r}: 1-64 chars of letters, digits, '_', '.', '-', "
                       "starting with a letter or digit", usage=True)
    if name == RESERVED_NAME:
        raise McpError("the neptune-memory server is managed by `neptune-memory harness`, not `mcp add`",
                       usage=True)
    return name


def validate_command(command: object) -> str:
    if not isinstance(command, str) or not command or not _no_c0(command):
        raise McpError(f"invalid command {command!r}", usage=True)
    if not os.path.isabs(command):
        raise McpError(f"--command must be an absolute path (got {command!r}): a bare name resolves "
                       "against whatever PATH the harness happens to hold", usage=True)
    if not (os.path.isfile(command) and os.access(command, os.X_OK)):
        raise McpError(f"{command} is not an executable file")
    return command


def validate_arg(arg: object) -> str:
    if not isinstance(arg, str) or not _no_c0(arg):
        raise McpError(f"invalid argument {arg!r}: no control characters (NUL, newline, tab, ESC, DEL, ...)",
                       usage=True)
    return arg


def env_key_denied(key: str) -> bool:
    # Case-insensitive: npm and the proxy conventions read lower-case keys too
    # (ENV_KEY_RE already refuses them; this keeps the rule true on its own).
    k = key.upper()
    return k in ENV_DENY_EXACT or any(k.startswith(p) for p in ENV_DENY_PREFIXES)


def validate_env(key: object, value: object) -> tuple:
    if not isinstance(key, str) or not ENV_KEY_RE.fullmatch(key):
        raise McpError(f"invalid env key {key!r}: uppercase letters, digits and '_'", usage=True)
    if env_key_denied(key):
        raise McpError(f"env key {key} is not allowed in a server entry (it changes how processes load "
                       "code or what it runs, redirects AWS, or reaches NeptuneMemory's own configuration)", usage=True)
    if not isinstance(value, str) or not _no_c0(value) or len(value) > MAX_ENV_VALUE:
        raise McpError(f"invalid value for {key}: no control characters (NUL, newline, tab, ESC, DEL, ...), "
                       f"at most {MAX_ENV_VALUE} chars", usage=True)
    return key, value


def validate_read_tool(tool: object) -> str:
    if not isinstance(tool, str) or not READ_TOOL_RE.fullmatch(tool):
        raise McpError(f"invalid read tool {tool!r}", usage=True)
    return tool


#: Words in an env KEY that mark its value as a likely secret.
_SECRET_KEY_WORDS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL")
#: Value shapes of well-known credentials: AWS access key ids, Slack tokens,
#: GitHub personal access tokens.
_SECRET_VALUE_RES = (
    re.compile(r"(?:AKIA|ASIA)[A-Z0-9]{12,}"),
    re.compile(r"xox[abpr]-[A-Za-z0-9-]+"),
    re.compile(r"(?:ghp_|github_pat_)[A-Za-z0-9_]+"),
)
#: A long token-alphabet string; it is secret-shaped only when it also looks
#: random (see :func:`env_looks_secret`), so a long path or alias is not.
_LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9+/=_-]{32,}")


def _entropy(value: str) -> float:
    """Shannon entropy of *value* in bits per character."""
    n = len(value)
    counts: dict = {}
    for c in value:
        counts[c] = counts.get(c, 0) + 1
    return -sum(k / n * math.log2(k / n) for k in counts.values())


def env_looks_secret(key: str, value: str) -> bool:
    """Does ``KEY=value`` look like a credential? A heuristic for a WARNING,
    never a refusal: the key names a secret, or the value has a credential's
    shape (an AWS access key id, a Slack or GitHub token, a long random string)."""
    if any(w in key.upper() for w in _SECRET_KEY_WORDS):
        return True
    # Substring shapes: a credential anywhere in the value counts.
    if any(r.search(value) for r in _SECRET_VALUE_RES):
        return True
    return bool(_LONG_TOKEN_RE.fullmatch(value) and any(c.isdigit() for c in value)
                and any(c.isalpha() for c in value) and _entropy(value) >= 3.5)


#: ``scheme://user:password@host``: a URL that carries its own login.
_URL_USERINFO_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^/@\s:]+:[^/@\s]+@")
#: The placeholder shown in place of a masked argument.
MASKED_ARG = "***"


#: Words that make an option NAME a credential, matched as whole ``_``/``-``
#: separated words so ``--monkey`` or ``--keyword`` do not count.
_CREDENTIAL_FLAG_WORDS = frozenset({"KEY", "APIKEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "PASS",
                                    "CREDENTIAL", "CREDENTIALS", "AUTH"})


def _flag_names_credential(flag: str) -> bool:
    """``--api-key`` / ``-token``: an option whose NAME has a credential word."""
    if not flag.startswith("-"):
        return False
    words = flag.lstrip("-").replace("-", "_").upper().split("_")
    return any(w in _CREDENTIAL_FLAG_WORDS for w in words)


def _value_has_credential_shape(value: str) -> bool:
    """The value checks of :func:`env_looks_secret`, without a key, plus a URL
    with an embedded login."""
    return env_looks_secret("", value) or bool(_URL_USERINFO_RE.search(value))


def masked_args(args) -> tuple[list, list]:
    """``(shown, positions)``: *args* with every credential-looking argument
    replaced by :data:`MASKED_ARG`, and the 1-based positions replaced. An
    argument is masked when its value has a credential's shape, when it is
    ``--flag=value`` with a credential-word flag, or when it follows such a
    bare ``--flag``. Only what is SHOWN is masked; the entry stored in the agent
    file keeps the real argument (the server needs it)."""
    shown, positions = [], []
    after_flag = False
    for i, raw in enumerate(args, 1):
        a = str(raw)
        flag, eq, val = a.partition("=")
        hide = (after_flag
                or (eq and _flag_names_credential(flag) and bool(val))
                or _value_has_credential_shape(val if eq and flag.startswith("-") else a))
        if hide:
            shown.append(f"{flag}={MASKED_ARG}" if eq and flag.startswith("-") else MASKED_ARG)
            positions.append(i)
        else:
            shown.append(a)
        after_flag = not eq and _flag_names_credential(a)
    return shown, positions


def plaintext_arg_warning(positions, from_catalog: bool = False) -> str:
    """The warning for credential-looking arguments stored in plaintext: it
    names their POSITIONS only, never a value (see :func:`plaintext_env_warning`)."""
    where = "the catalog entry's" if from_catalog else "--arg"
    nums = ", ".join(str(p) for p in positions)
    return (f"{where} argument(s) {nums} look like credentials (shown as {MASKED_ARG}): they are stored in "
            "plaintext in the agent file, which may be world-readable or committed to a dotfiles repo; "
            "pass them through the environment the harness runs in instead")


def plaintext_env_warning(key: str, from_catalog: bool = False) -> str:
    """The warning for a secret-looking env value stored in plaintext: it
    names the KEY only — the value is never echoed. Named for what it reports
    (a plaintext-stored key), not "secret": CodeQL treats data from a
    secret-named call or field as a secret and flags printing it, and a key
    NAME is not one (``env keys:`` already lists every key). ``from_catalog``: the value came from the
    catalog entry (pinned, or copied from this shell), not from ``--env``."""
    what = f"env {key} (from the catalog entry or your shell)" if from_catalog else f"--env {key}"
    return (f"{what} looks like a secret: its value is stored in plaintext in the agent file, which may "
            "be world-readable or committed to a dotfiles repo; set it in the environment the harness runs "
            "in instead")


def parse_env_pairs(pairs) -> dict:
    out = {}
    for pair in pairs or ():
        if not isinstance(pair, str) or "=" not in pair:
            raise McpError(f"--env expects KEY=VALUE (got {pair!r})", usage=True)
        k, v = pair.split("=", 1)
        k, v = validate_env(k, v)
        out[k] = v
    return out


# ---------------------------------------------------------------- environment


def agents_dir() -> Path:
    return paths.home() / ".kiro" / "agents"


def target_files(agents_glob: str = "") -> list:
    """Agent config files a command applies to (regular ``*.json`` files)."""
    pattern = agents_glob or DEFAULT_AGENT_GLOB
    if "/" in pattern:
        p = Path(os.path.expanduser(pattern))
        directory, name_glob = p.parent, p.name
    else:
        directory, name_glob = agents_dir(), pattern
    if not name_glob.endswith(".json"):
        name_glob += ".json"
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    out = []
    for n in names:
        f = directory / n
        if fnmatch.fnmatchcase(n, name_glob) and f.is_file() and not n.startswith("."):
            out.append(f)
    return out


def _is_nm_agent(path: Path) -> bool:
    return fnmatch.fnmatchcase(path.name, DEFAULT_AGENT_GLOB)


#: config.py's default for supervisor.worker_agent.
DEFAULT_WORKER_AGENT = "NeptuneMemory"
#: First characters of a YAML value the tiny reader cannot interpret (block
#: scalar, flow collection, anchor, alias, tag, reserved): it then fails closed.
_YAML_INDICATORS = tuple(">|[{&*!%@`")
_UNKNOWN = object()


def _supervisor_setting(key: str, cfg_path: Path | None = None):
    """``supervisor.<key>`` from config.yaml: the string value, ``None`` when
    absent, or ``_UNKNOWN`` when it cannot be read with certainty.

    PyYAML (a package dependency) is used when importable; the CLI must also
    run without the venv, so a tiny line reader is the fallback. That reader
    understands only a plain or quoted one-line scalar: anything else — a
    block scalar (``>-`` on one line, the value on the next), a flow
    collection, an anchor or alias, a bare ``key:`` continued below — is
    ``_UNKNOWN``, never the raw token after the colon.
    """
    p = cfg_path or paths.config_yaml()
    text, err = fsutil.read_text_file(p)
    if err or text is None:
        return None
    try:
        import yaml  # noqa: PLC0415 — optional: absent outside the venv
    except ImportError:
        yaml = None
    if yaml is not None:
        try:
            doc = yaml.safe_load(text)
        except yaml.YAMLError:
            return _UNKNOWN
        sup = doc.get("supervisor") if isinstance(doc, dict) else None
        if sup is None or (isinstance(sup, dict) and key not in sup):
            return None
        val = sup.get(key) if isinstance(sup, dict) else _UNKNOWN
        return val if isinstance(val, str) else _UNKNOWN
    in_sup = False
    child_indent = None  # indentation of supervisor's direct children
    for raw in text.splitlines():
        line = _strip_comment(raw).rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            in_sup = line.split(":", 1)[0].strip() == "supervisor"
            child_indent = None
            continue
        if in_sup:
            # Only a direct child of `supervisor:` is the setting, as PyYAML's
            # sup.get(key) reads it: the first indented line fixes that level,
            # and a key nested deeper is never matched.
            indent = len(line) - len(line.lstrip())
            if child_indent is None:
                child_indent = indent
            if indent != child_indent:
                continue
            k, sep, val = line.strip().partition(":")
            if sep and k.strip() == key:
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
                    return val[1:-1]
                if not val or val.startswith(_YAML_INDICATORS):
                    return _UNKNOWN
                return val
    return None


def _strip_comment(raw: str) -> str:
    """``raw`` without a trailing `` #`` comment, recognised only OUTSIDE
    quotes: a quoted value containing `` #`` is kept whole."""
    quote, i = "", 0
    while i < len(raw):
        ch = raw[i]
        if quote:
            if ch == quote:
                if quote == "'" and raw[i + 1:i + 2] == "'":
                    i += 1  # YAML's '' escape inside a single-quoted scalar
                else:
                    quote = ""
        elif ch in "'\"" and (i == 0 or raw[i - 1].isspace() or raw[i - 1] == ":"):
            quote = ch  # a quote opens a scalar only at a token start (not "don't")
        elif ch == "#" and i > 0 and raw[i - 1].isspace():
            return raw[:i]
        i += 1
    return raw


def worker_options(cfg_path: Path | None = None) -> str:
    """``supervisor.worker_options`` from config.yaml; config.py's default when
    absent, and ``--trust-all-tools`` (fail closed) when unreadable."""
    val = _supervisor_setting("worker_options", cfg_path)
    if val is None or val is _UNKNOWN:
        return DEFAULT_WORKER_OPTIONS
    return val


def worker_agent(cfg_path: Path | None = None) -> str:
    """``supervisor.worker_agent`` (the agent unattended workers run as).

    When the value cannot be read (``worker_agent_unknown``) this still
    returns the default name; callers gating on it must check
    ``worker_agent_unknown`` and fail safe."""
    val = _supervisor_setting("worker_agent", cfg_path)
    return val.strip() if isinstance(val, str) and val.strip() else DEFAULT_WORKER_AGENT


def worker_agent_unknown(cfg_path: Path | None = None) -> bool:
    """Is ``supervisor.worker_agent`` set but unreadable with certainty (e.g. a
    block scalar the no-PyYAML line reader cannot parse)? Then any agent may be
    the one workers run as (fail safe, like worker_options)."""
    return _supervisor_setting("worker_agent", cfg_path) is _UNKNOWN


def _runs_unattended(path: Path, agent: str | None) -> bool:
    """Is *path* an agent unattended workers can run as? The NeptuneMemory*
    agents, and whatever ``supervisor.worker_agent`` names; every agent when
    that name could not be read (*agent* ``None``)."""
    return agent is None or _is_nm_agent(path) or path.stem == agent


def _kirocrew_inventory() -> set:
    from . import importers

    p = importers.kirocrew_data_dir() / "mcp-servers.json"
    data, _err = fsutil.read_json(p)
    servers = data.get("servers") if isinstance(data, dict) else None
    return set(servers) if isinstance(servers, dict) else set()


def _wiring_lock() -> Path:
    from .adapters import base

    return base.kirocrew_wiring_lock()


def _agents_dirs(files) -> list:
    """The agents dir(s) holding *files* — the lock key every writer of that
    dir takes (the kiro-cli adapter locks its agents dir). The
    file's own path is used, not its realpath: a dotfiles-symlinked agent
    still lives in this agents dir."""
    return sorted({Path(f).parent for f in files}, key=str)


def _records() -> dict:
    try:
        data = registry.load()
    except registry.RegistryError:
        return {}
    mcp = (data.get("services") or {}).get("mcp")
    return mcp if isinstance(mcp, dict) else {}


def _canon(entry: object) -> str:
    return json.dumps(entry, sort_keys=True, separators=(",", ":"))


# ------------------------------------------------------------- build an entry


def build_spec(args) -> dict:
    """Validate the CLI input into ``{name, entry, read_tools, from_catalog}``.

    Never starts the server: ``read_tools`` are the CANDIDATE approvals, and
    :func:`probe_spec` narrows them to what the server's own tools/list
    advertises — called only for a real run, after the user confirmed. A dry run and ``--no-probe`` never start it.
    """
    from . import nmbridge

    if args.key and (args.command or args.arg):
        raise McpError("give a catalog key OR --name/--command/--arg, not both", usage=True)
    read_tools = [validate_read_tool(t) for t in (args.read_tool or [])]
    if args.no_probe and read_tools:
        raise McpError("--read-tool needs the probe (its names must be in the server's tools/list); "
                       "drop --no-probe", usage=True)
    env = parse_env_pairs(args.env)
    # Keys of secret-looking values that will be stored in plaintext (names only).
    plaintext_env_keys = [k for k, v in env.items() if env_looks_secret(k, v)]
    catalog_reads: list = []
    if args.key:
        cat = nmbridge.catalog()
        if not cat.get("ok"):
            raise McpError(f"cannot read the MCP catalog: {cat.get('error')}")
        rec = (cat.get("result") or {}).get(args.key)
        if not isinstance(rec, dict):
            raise McpError(f"{args.key!r} is not in the catalog (see `neptune-memory mcp catalog`)", usage=True)
        res = nmbridge.resolve(args.key)
        command = res.get("result") if res.get("ok") else ""
        if not command:
            raise McpError(f"{args.key} is not installed on this host ({rec.get('command')} not found)",
                           remedy="install it, then retry")
        name = validate_name(args.name or args.key)
        command = validate_command(command)
        # The record comes from another program: check its container shapes
        # before using them, so a malformed one is a catalog error, never a
        # traceback or a string iterated one character at a time.
        env_keys = rec.get("env_keys") or {}
        if not isinstance(env_keys, dict):
            raise McpError(f"catalog error: {args.key} env_keys must be an object "
                           f"(got {type(env_keys).__name__})")
        for field in ("args", "read_tools"):
            if not isinstance(rec.get(field) or [], list):
                raise McpError(f"catalog error: {args.key} {field} must be a list "
                               f"(got {type(rec.get(field)).__name__})")
        cargs = [validate_arg(a) for a in (rec.get("args") or [])]
        for k, pinned in env_keys.items():
            if k in env:
                continue
            # A pinned value is a string; None means pass-through. Anything
            # else is a malformed catalog — refuse it rather than treat it as
            # a pass-through that skips the secret-shape check.
            if pinned is not None and not isinstance(pinned, str):
                raise McpError(f"catalog error: {args.key} env_keys.{k} must be a string or null "
                               f"(got {type(pinned).__name__})")
            val = pinned if isinstance(pinned, str) else os.environ.get(k, "")
            if pinned is None and not (val and _PASSTHROUGH_VALUE_RE.fullmatch(val)):
                continue  # pass-through only when set and plainly not a secret
            ek, ev = validate_env(k, val)
            env[ek] = ev
            # A pinned value, or one copied from this shell, lands in the agent
            # file in plaintext just like an --env pair.
            if env_looks_secret(ek, ev):
                plaintext_env_keys.append(ek)
        catalog_reads = [validate_read_tool(t) for t in (rec.get("read_tools") or [])]
    else:
        if not args.name or not args.command:
            raise McpError("give a catalog key, or both --name and --command", usage=True)
        name = validate_name(args.name)
        command = validate_command(args.command)
        cargs = [validate_arg(a) for a in (args.arg or [])]
    entry: dict = {"command": command, "args": cargs}
    if env:
        entry["env"] = env

    unprobed_reads: list = []
    if args.no_probe:
        # Approvals need the server's own tools/list (design D10): without the
        # probe nothing is pre-approved, the catalog's read tools included —
        # each call then asks.
        unprobed_reads, catalog_reads = catalog_reads, []
    approved = list(dict.fromkeys(catalog_reads + read_tools))
    return {"name": name, "entry": entry, "read_tools": approved, "tools": None,
            "requested_reads": read_tools, "probe": not args.no_probe, "probed": False,
            "from_catalog": args.key or "", "unprobed_reads": unprobed_reads,
            "plaintext_env_keys": plaintext_env_keys}


def probe_spec(spec: dict) -> dict:
    """Start the server (its probe) and narrow *spec*'s approvals to the tools
    its tools/list advertises. Starts an untrusted binary, so only a real,
    confirmed run calls it. Returns a new spec (``tools`` = advertised names)."""
    from . import nmbridge

    name, entry = spec["name"], spec["entry"]
    pr = nmbridge.probe_command(entry["command"], entry["args"], env=entry.get("env") or {})
    result = pr.get("result") if pr.get("ok") else None
    if not isinstance(result, dict) or not result.get("started") or result.get("error"):
        why = (result or {}).get("error") if isinstance(result, dict) else pr.get("error")
        raise McpError(f"{name} did not answer an MCP handshake: {why or 'no answer'}",
                       remedy="check the command and args (or pass --no-probe to add it unverified)")
    tools = [t for t in (result.get("tools") or []) if isinstance(t, str)]
    missing = [t for t in spec["requested_reads"] if t not in tools]
    if missing:
        raise McpError(f"--read-tool {', '.join(missing)} not advertised by {name} "
                       f"(it lists: {', '.join(tools[:40]) or 'nothing'})", usage=True)
    # A catalog read tool the server no longer advertises is dropped, not approved.
    out = dict(spec)
    out["read_tools"] = [t for t in spec["read_tools"] if t in tools]
    out["tools"] = tools
    out["probed"] = True
    return out


# --------------------------------------------------------------------- plans


def _file_changes(doc: dict, name: str, entry: dict, read_tools: list) -> dict:
    """What adding *name* to one agent doc changes: ``{add_entry, tools_ref, allowed}``.

    An ``mcpServers`` that is present but not an object is not ours to replace:
    ``{"unusable": reason}``, as the kiro-cli and Claude Code adapters leave it
    alone."""
    servers = doc.get("mcpServers")
    if servers is not None and not isinstance(servers, dict):
        return {"add_entry": False, "tools_ref": False, "allowed": [],
                "unusable": "mcpServers is not an object — left alone"}
    cur = servers.get(name) if isinstance(servers, dict) else None
    out = {"add_entry": cur is None, "tools_ref": False, "allowed": []}
    if cur is not None and _canon(cur) != _canon(entry):
        out["foreign"] = True
        return out
    ref = f"@{name}"
    tools = doc.get("tools")
    if isinstance(tools, list) and "*" not in tools and ref not in tools:
        out["tools_ref"] = True
    allowed = doc.get("allowedTools")
    if isinstance(allowed, list):
        out["allowed"] = [f"@{name}/{t}" for t in read_tools if f"@{name}/{t}" not in allowed]
    return out


def plan_add(spec: dict, files: list) -> dict:
    plan = {"changes": [], "skipped": [], "warnings": [], "per_file": {}, "foreign": []}
    for f in files:
        doc, err = fsutil.read_json(f)
        if err or not isinstance(doc, dict):
            plan["skipped"].append({"file": str(f), "reason": err or "not a JSON object"})
            continue
        ch = _file_changes(doc, spec["name"], spec["entry"], spec["read_tools"])
        if ch.get("unusable"):
            plan["skipped"].append({"file": str(f), "reason": ch["unusable"]})
            continue
        if ch.get("foreign"):
            plan["foreign"].append(str(f))
            continue
        if not (ch["add_entry"] or ch["tools_ref"] or ch["allowed"]):
            plan["skipped"].append({"file": str(f), "reason": "already present"})
            continue
        bits = []
        if ch["add_entry"]:
            bits.append(f"mcpServers.{spec['name']}")
        if ch["tools_ref"]:
            bits.append(f"tools += @{spec['name']}")
        if ch["allowed"]:
            bits.append(f"allowedTools += {len(ch['allowed'])} read tool(s)")
        plan["changes"].append({"file": str(f), "action": "add", "detail": ", ".join(bits)})
        plan["per_file"][str(f)] = ch
    return plan



def _write_agent(path: Path, doc: dict, original: str) -> None:
    """Write an agent file atomically in its own style — indent, final newline,
    literal non-ASCII — via the kiro-cli adapter's ``_dump``, with
    ``atomic_write_text``'s ownership/mode guarantees (a 2-space,
    ASCII-escaped rewrite of the user's file was not ours to make)."""
    from .adapters.kiro_cli import _dump

    fsutil.atomic_write_text(path, _dump(doc, original), own=False)


def _apply_add(spec: dict, files: list, backup) -> dict:
    """Locked re-read → merge → write per file. Returns the record delta."""
    name, entry = spec["name"], spec["entry"]
    done = {"agents": [], "tools_ref_added": [], "allowed_added": {}}
    # Lock the agents DIR (the key the kiro-cli adapter takes), not each file:
    # two writers of one agents dir must share one lock.
    with fsutil.locked(*_agents_dirs(files), extra_lock_files=(_wiring_lock(),)):
        for f in files:
            doc, original, err = fsutil.read_json_text(f)
            if err or not isinstance(doc, dict):
                continue
            ch = _file_changes(doc, name, entry, spec["read_tools"])
            if ch.get("unusable"):
                continue  # changed between plan and lock: still never ours to replace
            if ch.get("foreign"):
                # Someone wrote a different same-named entry between plan and
                # lock: never ours to touch. Skip it; the rest stays consistent.
                done.setdefault("raced", []).append(str(f))
                continue
            if not (ch["add_entry"] or ch["tools_ref"] or ch["allowed"]):
                continue
            if ch["add_entry"]:
                servers = doc.get("mcpServers")
                if servers is None:  # absent: ours to create (a non-object is "unusable" above)
                    servers = {}
                    doc["mcpServers"] = servers
                servers[name] = json.loads(json.dumps(entry))
            if ch["tools_ref"]:
                doc["tools"].append(f"@{name}")
            if ch["allowed"]:
                doc["allowedTools"].extend(ch["allowed"])
            try:
                backup.save(f)
                _write_agent(f, doc, original)
            except OSError as exc:
                # A write failing part-way must not leave the files written so
                # far unrecorded (`mcp remove` could never reverse them), so a
                # failed file is a per-file failure, not an escape, and only
                # what was actually written goes into the delta.
                why = getattr(exc, "strerror", None) or str(exc) or type(exc).__name__
                done.setdefault("failed", []).append({"file": str(f), "error": why})
                continue
            if ch["add_entry"]:
                done["agents"].append(str(f))
            if ch["tools_ref"]:
                done["tools_ref_added"].append(str(f))
            if ch["allowed"]:
                done["allowed_added"][str(f)] = list(ch["allowed"])
    return done


def _record_add(name: str, entry: dict, delta: dict) -> None:
    def _apply(data):
        mcp = data["services"].setdefault("mcp", {})
        if not isinstance(mcp, dict):
            mcp = data["services"]["mcp"] = {}
        rec = mcp.get(name) if isinstance(mcp.get(name), dict) else {}
        merged = {
            "entry": entry,
            "agents": sorted(set(rec.get("agents") or []) | set(delta["agents"])),
            "tools_ref_added": sorted(set(rec.get("tools_ref_added") or []) | set(delta["tools_ref_added"])),
            "allowed_added": dict(rec.get("allowed_added") or {}),
        }
        for f, refs in delta["allowed_added"].items():
            merged["allowed_added"][f] = list(dict.fromkeys(list(merged["allowed_added"].get(f) or []) + refs))
        mcp[name] = merged

    registry.mutate(_apply)


def _report_unrecorded(name: str, delta: dict, backup, exc: BaseException) -> None:
    """Tell the user which agent files hold *name* without a registry record."""
    why = getattr(exc, "strerror", None) or str(exc) or type(exc).__name__
    files = sorted(set(delta["agents"]) | set(delta["tools_ref_added"]) | set(delta["allowed_added"]))
    output.error(f"{name} was written to {len(files)} agent file(s) but could not be recorded: {why}",
                 f"`neptune-memory mcp remove {name}` cannot reverse it; to undo by hand remove the "
                 f"entry from each file below (the originals are backed up under {backup.run_dir})")
    for f in files:
        bits = []
        if f in delta["agents"]:
            bits.append(f"mcpServers.{name}")
        if f in delta["tools_ref_added"]:
            bits.append(f'"@{name}" in tools')
        if delta["allowed_added"].get(f):
            bits.append("allowedTools " + ", ".join(delta["allowed_added"][f]))
        print(f"  unrecorded: {f}: remove {'; '.join(bits)}")


# ------------------------------------------------------------------ commands


def _fail(exc: McpError) -> int:
    output.error(str(exc), exc.remedy)
    return EX_USAGE if exc.usage else EX_FAIL


def cmd_add(args) -> int:
    from .adapters import base

    try:
        spec = build_spec(args)
        rec = _records().get(spec["name"])
        if isinstance(rec, dict) and rec.get("entry") is not None and _canon(rec["entry"]) != _canon(spec["entry"]):
            raise McpError(f"{spec['name']} is already recorded with a different entry — "
                           f"`neptune-memory mcp remove {spec['name']}` first")
        files = target_files(args.agents)
        if not files:
            raise McpError(f"no agent configs match {args.agents or agents_dir() / DEFAULT_AGENT_GLOB}",
                           remedy="run `neptune-memory harness install kiro-cli` or bin/setup, or pass --agents")
        plan = plan_add(spec, files)
        # Show what will actually run before asking: the resolved
        # command and args (credential-looking ones masked), and the env key
        # NAMES (values may be secrets).
        ent = spec["entry"]
        shown_args, masked_at = masked_args(ent.get("args", []))
        # Information, not a warning: shown without the warning glyph.
        plan.setdefault("info", []).append("runs: " + " ".join(shlex.quote(str(p))
                                                               for p in [ent["command"], *shown_args]))
        if masked_at:
            plan["warnings"].append(plaintext_arg_warning(masked_at, from_catalog=bool(args.key)))
        if ent.get("env"):
            plan["info"].append("env keys: " + ", ".join(sorted(ent["env"])))
        given = set(parse_env_pairs(args.env))
        for name in spec.get("plaintext_env_keys") or ():
            plan["warnings"].append(plaintext_env_warning(name, from_catalog=name not in given))
        if spec["probe"] and spec["read_tools"]:
            # The server is not started for the plan: the approvals shown are
            # the candidates, and a real run keeps only the advertised ones.
            when = ("dry run: it is not started; a real run starts it after confirmation"
                    if args.dry_run else "it is started only after you confirm")
            plan["warnings"].append(f"read-tool approvals are subject to {spec['name']}'s own tools/list ({when}) "
                                    f"— only those of these it advertises are approved: "
                                    f"{', '.join(spec['read_tools'])}")
        if spec.get("unprobed_reads"):
            plan["warnings"].append(f"--no-probe: no tool is pre-approved (approvals need {spec['name']}'s own "
                                    f"tools/list); re-run without --no-probe to approve the catalog's read tools: "
                                    f"{', '.join(spec['unprobed_reads'])}")
        if plan["foreign"]:
            raise McpError(f"{spec['name']!r} already exists with a different entry in "
                           f"{', '.join(plan['foreign'])} — not ours to overwrite")
        # An unreadable supervisor.worker_agent fails safe, as worker_options
        # does: any target may be what workers run as.
        agent = None if worker_agent_unknown() else worker_agent()
        unattended = TRUST_ALL in worker_options().split() and any(_runs_unattended(f, agent) for f in files)
        who = (f"NeptuneMemory* or {agent}" if agent is not None else
               "any agent, since supervisor.worker_agent could not be read")
        if unattended:
            listing = ("unknown (--no-probe)" if not spec["probe"]
                       else "every tool it advertises (listed once it is started, after you confirm)")
            plan["warnings"].append(f"unattended workers run with {TRUST_ALL}: ALL of these {spec['name']} tools "
                                    f"will auto-run there without a prompt: {listing}")
            if agent is None:
                plan["warnings"].append("supervisor.worker_agent could not be read from config.yaml (install "
                                        "PyYAML or write it as a one-line scalar) — every target is treated as "
                                        "an agent unattended workers may run as")
        # A dry run and a no-op plan write nothing, so they print the plan
        # (warning included) and succeed; the unattended refusal below guards
        # a real write only.
        if args.dry_run:
            base.print_plan(plan)
            return EX_OK
        if not plan["changes"]:
            base.print_plan(plan)
            return EX_OK
        if unattended and not args.allow_unattended:
            base.print_plan(plan)
            raise McpError("refusing without --allow-unattended (supervisor.worker_options has "
                           f"{TRUST_ALL} and the targets include an agent unattended workers run "
                           f"as: {who})",
                           remedy="re-run with --allow-unattended, or set supervisor.worker_options "
                                  "in ~/.neptune-memory/config.yaml")
        try:
            if not base.confirm(plan, yes=args.yes, what=f"add {spec['name']}"):
                print("nothing changed")
                return EX_USAGE  # a declined confirmation is a refusal
        except base.AdapterError as exc:
            output.error(str(exc))
            return EX_USAGE
        if spec["probe"]:
            # Only now, with the user's yes (or --yes), is the server started.
            spec = probe_spec(spec)
            plan = plan_add(spec, files)
            if plan["foreign"]:
                raise McpError(f"{spec['name']!r} already exists with a different entry in "
                               f"{', '.join(plan['foreign'])} — not ours to overwrite")
            if unattended:
                print(f"  {output.glyph(output.WARN)} unattended workers run with {TRUST_ALL}: ALL of these "
                      f"{spec['name']} tools will auto-run there without a prompt: "
                      f"{', '.join(spec['tools']) or 'none advertised'}")
            if not plan["changes"]:
                base.print_plan(plan)
                return EX_OK
        backup = fsutil.Backup("mcp")
        delta = _apply_add(spec, files, backup)
        # Record only when something was actually written: an all-raced (or
        # all-failed) pass must not leave an empty services.mcp.<name> behind
        #.
        wrote = bool(delta["agents"] or delta["tools_ref_added"] or delta["allowed_added"])
        if wrote:
            try:
                _record_add(spec["name"], spec["entry"], delta)
            except McpError:
                raise
            except Exception as exc:  # noqa: BLE001 — the files are written; report, never a traceback
                # The entry is live in the agent files but not in
                # services.mcp.<name>, so `mcp remove` cannot reverse it:
                # name those files and how to undo them.
                _report_unrecorded(spec["name"], delta, backup, exc)
                return EX_FAIL
    except McpError as exc:
        return _fail(exc)
    for f in delta.get("raced") or []:
        # A same-named entry appeared there between the plan and the lock:
        # someone else's, so skipped — say so instead of dropping it silently.
        print(f"  {output.glyph(output.WARN)} skipped {f}: a different {spec['name']!r} entry appeared "
              "there since the plan — not ours to overwrite")
    if not wrote:
        for fl in delta.get("failed") or []:
            output.error(f"could not write {fl['file']}: {fl['error']}")
        output.error(f"{spec['name']} was not added to any agent — nothing written, nothing recorded")
        return EX_FAIL
    if delta.get("failed"):
        # What was written is recorded above; the rest is reported, exit 1.
        for fl in delta["failed"]:
            output.error(f"could not write {fl['file']}: {fl['error']}")
        print(f"added {spec['name']} to {len(delta['agents'])} agent(s) before the failure — recorded, so "
              f"`neptune-memory mcp remove {spec['name']}` reverses them; fix the error and re-run to finish")
        return EX_FAIL
    print(f"added {spec['name']} to {len(delta['agents'])} agent(s)"
          + (f"; {sum(len(v) for v in delta['allowed_added'].values())} read tool approval(s)"
             if delta["allowed_added"] else "")
          + " — new kiro-cli sessions pick it up")
    return EX_OK


def cmd_remove(args) -> int:
    from .adapters import base

    try:
        name = validate_name(args.name)
    except McpError as exc:
        return _fail(exc)
    rec = _records().get(name)
    if not isinstance(rec, dict):
        output.error(f"{name} was not added by `neptune-memory mcp add` — nothing to reverse")
        return EX_FAIL
    entry = rec.get("entry")
    files = sorted(set(rec.get("agents") or []) | set(rec.get("tools_ref_added") or [])
                   | set((rec.get("allowed_added") or {}).keys()))
    plan = {"changes": [], "skipped": [], "warnings": []}
    for f in files:
        doc, err = fsutil.read_json(Path(f))
        if doc is None and not err and not os.path.lexists(f):
            # Gone: nothing of ours is left there to reverse, so it is dropped.
            plan["skipped"].append({"file": f, "reason": "missing", "keep": False})
            continue
        if doc is None and not err:
            # A symlink whose target is missing (an unmounted volume, a moved
            # dotfiles repo): our entry may come back with it.
            plan["skipped"].append({"file": f, "reason": "symlink target missing", "keep": True})
            continue
        if err or not isinstance(doc, dict):
            # Unreadable: our entry may still be in it, so it stays recorded
            # for a later `mcp remove`.
            plan["skipped"].append({"file": f, "reason": err or "not a JSON object", "keep": True})
            continue
        cur = (doc.get("mcpServers") or {}).get(name) if isinstance(doc.get("mcpServers"), dict) else None
        if cur is not None and _canon(cur) != _canon(entry):
            plan["skipped"].append({"file": f, "reason": "the entry changed since we wrote it — left in place",
                                    "keep": True})
            continue
        plan["changes"].append({"file": f, "action": "remove", "detail": f"mcpServers.{name} + our refs"})
    try:
        if not base.confirm(plan, yes=args.yes, what=f"remove {name}"):
            print("nothing changed")
            return EX_USAGE  # a declined confirmation is a refusal
    except base.AdapterError as exc:
        output.error(str(exc))
        return EX_USAGE
    changed = {c["file"] for c in plan["changes"]}
    left = {s["file"] for s in plan["skipped"] if s.get("keep")}
    backup = fsutil.Backup("mcp")
    removed = []
    failed = []
    paths_ = [Path(f) for f in changed]
    with fsutil.locked(*_agents_dirs(paths_), extra_lock_files=(_wiring_lock(),)):
        for f in sorted(changed):
            p = Path(f)
            doc, original, err = fsutil.read_json_text(p)
            if doc is None and not err and not os.path.lexists(p):
                continue  # removed meanwhile: nothing to reverse
            if doc is None or err or not isinstance(doc, dict):
                left.add(f)  # unreadable or a dangling link since the plan: keep it recorded
                continue
            servers = doc.get("mcpServers") if isinstance(doc.get("mcpServers"), dict) else {}
            if name in servers and _canon(servers[name]) != _canon(entry):
                left.add(f)
                continue
            new = dict(doc)
            dirty = False
            if f in (rec.get("agents") or []) and name in servers:
                new["mcpServers"] = {k: v for k, v in servers.items() if k != name}
                dirty = True
            if f in (rec.get("tools_ref_added") or []) and isinstance(doc.get("tools"), list) \
                    and f"@{name}" in doc["tools"]:
                new["tools"] = [t for t in doc["tools"] if t != f"@{name}"]
                dirty = True
            ours = set((rec.get("allowed_added") or {}).get(f) or [])
            if ours and isinstance(doc.get("allowedTools"), list):
                kept = [t for t in doc["allowedTools"] if t not in ours]
                if len(kept) != len(doc["allowedTools"]):
                    new["allowedTools"] = kept
                    dirty = True
            if dirty:
                try:
                    backup.save(p)
                    _write_agent(p, new, original)
                except OSError as exc:
                    # As in _apply_add: a failed file is a per-file failure
                    # that stays recorded (our entry is still in it), and the
                    # rest of the removal continues.
                    failed.append({"file": f, "error": getattr(exc, "strerror", None) or str(exc)
                                   or type(exc).__name__})
                    left.add(f)
                    continue
                # Only a file we wrote counts: one with nothing of ours left
                # drops from the record unchanged.
                removed.append(f)

    def _apply(data):
        mcp = data["services"].get("mcp")
        if not isinstance(mcp, dict) or name not in mcp:
            return
        if not left:
            del mcp[name]
            return
        r = mcp[name]
        r["agents"] = [f for f in r.get("agents") or [] if f in left]
        r["tools_ref_added"] = [f for f in r.get("tools_ref_added") or [] if f in left]
        r["allowed_added"] = {f: v for f, v in (r.get("allowed_added") or {}).items() if f in left}

    try:
        registry.mutate(_apply)
    except Exception as exc:  # noqa: BLE001 — the files are reverted; report, never a traceback
        # As cmd_add guards _record_add: the agent files no longer hold our
        # entry but services.mcp.<name> still says they do. Every reversal
        # step is idempotent, so a re-run finds nothing left in those files
        # and drops the record.
        why = getattr(exc, "strerror", None) or str(exc) or type(exc).__name__
        output.error(f"{name} was removed from {len(removed)} agent file(s) "
                     f"({', '.join(removed) or 'none'}) but the record could not be updated: {why}",
                     f"fix {paths.control_file()}, then run `neptune-memory mcp remove {name}` "
                     "again to drop the record")
        for fl in failed:
            output.error(f"could not write {fl['file']}: {fl['error']}")
        return EX_FAIL
    for fl in failed:
        output.error(f"could not write {fl['file']}: {fl['error']}")
    print(f"removed {name} from {len(removed)} agent(s)"
          + (f"; {len(left)} left in place and still recorded (changed since we wrote them, or unreadable — "
             f"fix them, then run `neptune-memory mcp remove {name}` again)" if left else ""))
    return EX_OK if not left else EX_FAIL


def _owner(name: str, entry: object, path: str, records: dict, inventory: set) -> str:
    rec = records.get(name)
    if isinstance(rec, dict) and path in (rec.get("agents") or []) and _canon(rec.get("entry")) == _canon(entry):
        return "ours"
    if name == RESERVED_NAME:
        from .adapters import base

        who = base.mcp_entry_owner(entry)
        return {"launcher": "ours", "kirocrew": "kirocrew"}.get(who, "other")
    if name in inventory:
        return "kirocrew"
    return "other"


def cmd_list(args) -> int:
    files = target_files(args.agents)
    records, inventory = _records(), _kirocrew_inventory()
    servers: dict = {}
    for f in files:
        doc, err = fsutil.read_json(f)
        if err or not isinstance(doc, dict) or not isinstance(doc.get("mcpServers"), dict):
            continue
        for name, entry in doc["mcpServers"].items():
            s = servers.setdefault(name, {"owners": set(), "agents": []})
            s["owners"].add(_owner(name, entry, str(f), records, inventory))
            s["agents"].append(f.name)
    rows = [{"name": n, "owner": "/".join(sorted(s["owners"])), "agents": len(s["agents"]),
             "agent_files": s["agents"]} for n, s in sorted(servers.items())]
    if args.json:
        output.emit_json({"agents_glob": args.agents or DEFAULT_AGENT_GLOB, "files": len(files), "servers": rows})
        return EX_OK
    if not rows:
        print(f"no MCP servers in {len(files)} agent config(s)")
        return EX_OK
    for r in rows:
        print(f"  {r['name']:<28} {r['owner']:<10} {r['agents']} agent(s)")
    return EX_OK


def cmd_catalog(args) -> int:
    from . import nmbridge

    cat = nmbridge.catalog(with_resolved=True)
    if not cat.get("ok"):
        output.error(f"cannot read the MCP catalog: {cat.get('error')}")
        return EX_FAIL
    recs = cat.get("result") or {}
    if args.json:
        output.emit_json({"catalog": recs})
        return EX_OK
    for key, rec in sorted(recs.items()):
        where = rec.get("resolved") or "not installed"
        print(f"  {key:<20} {rec.get('display_name', ''):<16} {rec.get('category', ''):<9} "
              f"{len(rec.get('read_tools') or [])} read tool(s)  {where}")
    return EX_OK


def register(sub, mcp_sub) -> None:
    def _json(p):
        p.add_argument("--json", action="store_true", help="machine-readable output")

    c = mcp_sub.add_parser("catalog", help="known MCP servers (the KiroCrew app's catalog)")
    _json(c)
    c.set_defaults(func=cmd_catalog)

    ls = mcp_sub.add_parser("list", help="MCP servers on the NeptuneMemory agents, with owner")
    ls.add_argument("--agents", default="", help=f"agent config glob (default ~/.kiro/agents/{DEFAULT_AGENT_GLOB})")
    _json(ls)
    ls.set_defaults(func=cmd_list)

    a = mcp_sub.add_parser("add", help="add an MCP server to the NeptuneMemory agents")
    a.add_argument("key", nargs="?", default="", help="catalog key (see `mcp catalog`)")
    a.add_argument("--name", default="")
    a.add_argument("--command", default="", help="absolute path to the server executable")
    a.add_argument("--arg", action="append", default=[], help="server argument (repeatable)")
    a.add_argument("--env", action="append", default=[], metavar="K=V", help="env for the server (repeatable)")
    a.add_argument("--read-tool", action="append", default=[], metavar="T",
                   help="auto-approve this READ tool (must be in the server's tools/list)")
    a.add_argument("--agents", default="", help=f"agent config glob (default ~/.kiro/agents/{DEFAULT_AGENT_GLOB})")
    a.add_argument("--no-probe", action="store_true", help="do not start the server to verify it")
    a.add_argument("--allow-unattended", action="store_true",
                   help="accept that unattended workers (--trust-all-tools) auto-run every tool")
    a.add_argument("--yes", action="store_true")
    a.add_argument("--dry-run", action="store_true")
    a.set_defaults(func=cmd_add)

    r = mcp_sub.add_parser("remove", help="remove a server `mcp add` added")
    r.add_argument("name")
    r.add_argument("--yes", action="store_true")
    r.set_defaults(func=cmd_remove)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(EX_USAGE)
