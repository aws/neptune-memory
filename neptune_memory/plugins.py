# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Edition seam: the ``neptune_memory.plugins`` entry-point group.

Edition-specific behaviour (credential source, the bootstrap preflight's
identity checks, extra MCP servers, the KiroCrew interview's tool catalog,
host install tooling, edition notes for agent instructions and KiroCrew app
extensions) goes through one :class:`EditionContext`. The public build always
uses :class:`DefaultEditionContext` and loads no plugin code. The internal
edition (``edition.EDITION == "amazon"``) loads its companion from the
``neptune_memory.plugins`` entry-point group and fails closed: it refuses to
start unless exactly one companion loads, it subclasses
:class:`EditionContext`, and the ``contract_version`` it declares itself
(not one inherited from a core class) equals :data:`CONTRACT_VERSION`.

Companions implement behaviour by overriding methods; they must not set
attributes on ``neptune_memory.*`` modules (no monkey-patching).

The data methods added in contract 4 (:meth:`EditionContext.tool_catalog`,
:meth:`~EditionContext.host_tooling`, :meth:`~EditionContext.agent_instructions`,
:meth:`~EditionContext.app_extensions`) are validated when a companion loads
(:func:`context_problems`), so a companion with a bad shape fails closed at
startup like a version mismatch instead of inside a later job.
:meth:`EditionContext.host_session` (contract 5) depends on the process
environment, so the server validates each answer where it asks
(:func:`validate_host_session`) instead.

:func:`load_tree_context` answers "the EditionContext of the tree at this
path" for callers that run outside the tree's own interpreter setup:
``bin/setup`` for a deploy copy and the KiroCrew app (``nmcore``) for its own
store clone.
"""
from __future__ import annotations

import abc
import glob
import inspect
import os
import re
import sys
import threading
from typing import Any, Callable, Iterable, Optional

from neptune_memory import edition as _edition

#: Entry-point group a companion registers under.
ENTRY_POINT_GROUP = "neptune_memory.plugins"

#: Version of the EditionContext contract this core implements. Bump it on
#: any change to the EditionContext method set or signatures.
#: 2: credential_hint and refresh_credentials (credential seam, T34).
#: 3: identity_preflight takes credentials_ok and returns the bootstrap
#:    preflight's checks and human steps (identity preflight seam, T35).
#: 4: tool_catalog, host_tooling, agent_instructions and app_extensions
#:    (edition hooks v4, E1), validated at load.
#: 5: host_session, the host thread a server serves when its launcher wrote
#:    no session file (the core used to import an edition-only host module
#:    for it, so the public server could not start).
#: 6: the credential_session attribute, the host's credential session file
#:    (T148), validated at load. It has a default (None), so a contract-5
#:    companion would still load and silently lose session-file detection;
#:    the bump makes that mixed deploy refuse to start instead.
CONTRACT_VERSION = 6


class EditionLoadError(RuntimeError):
    """The edition context cannot be built; the server must not start."""


class EditionContext(abc.ABC):
    """Contract between the core and an edition companion."""

    #: Contract version the implementation was written against.
    contract_version: int = CONTRACT_VERSION

    #: The edition's credential session file, or None (T148). Some hosts run
    #: an agent with AWS_SHARED_CREDENTIALS_FILE pointing at a per-session
    #: file that a process outside NeptuneMemory fills, after start, in its
    #: default profile. An edition that supports such a host names it here,
    #: as a dict with exactly the keys of :data:`CREDENTIAL_SESSION_KEYS`:
    #: ``path_part`` (a directory name: the file is in use when it is a
    #: directory component of AWS_SHARED_CREDENTIALS_FILE), ``child_env``
    #: (variables a child process needs for refresh_credentials to work in
    #: it) and ``refresh_needs`` (one line naming what a refresh needs, for
    #: the error when none works). While the file is in use the core takes
    #: the default profile (NEPTUNE_MEMORY_AWS_PROFILE is ignored), serves
    #: when its startup credential check fails, and calls
    #: refresh_credentials before its first graph call while the file holds
    #: no keys and before a credential retry (:func:`session_file_in_use`).
    #: Data with a default, not a method: the public default and a companion
    #: for a host without such a file inherit None. Added in contract 6
    #: (contract 5 added :meth:`host_session`). Validated at load
    #: (:func:`validate_credential_session`).
    credential_session: Optional[dict[str, Any]] = None

    @abc.abstractmethod
    def credential_source(self) -> str:
        """Name of the AWS credential source the server should use."""

    @abc.abstractmethod
    def credential_hint(self, profile: Optional[str] = None) -> str:
        """Command (or short instruction) that fixes a credential error.

        The core shows it after "Run:" in credential error messages and logs.
        ``profile`` is the AWS profile the core resolved (``None`` when it
        uses the boto3 default chain without a named profile).
        """

    @abc.abstractmethod
    def refresh_credentials(self, task_description: Optional[str] = None
                            ) -> bool:
        """Try to obtain fresh AWS credentials in-process. Never raises.

        The core calls it before the first graph call and before a retry
        when its credentials are missing or expired. ``task_description``
        says what the credentials are for. Returns True only when new
        credentials were obtained; False means the caller relies on what the
        boto3 credential chain resolves on its own.
        """

    @abc.abstractmethod
    def identity_preflight(self, credentials_ok: bool = True
                           ) -> dict[str, list[dict[str, Any]]]:
        """Identity checks the bootstrap preflight reports, and their fixes.

        ``neptune_memory.bootstrap_engine.preflight`` probes the AWS profile,
        the graph and the bucket itself, then calls this once and appends
        the result to its reply. ``credentials_ok`` is the core's verdict:
        True when its AWS profile resolved and the graph answered.

        Returns ``{"checks": [...], "human_steps": [...]}`` and nothing else:
        each check is ``{"name": str, "ok": bool, "detail": str}`` (one line;
        a name never reuses a core check's), each step
        ``{"tool": str, "command": str, "why": str}``, a fix only a person
        can run. Reports; never runs a fix. The core turns an exception or
        an answer of any other shape into one failed ``identity`` row.
        """

    @abc.abstractmethod
    def extra_mcp_servers(self) -> dict[str, Any]:
        """Additional MCP server definitions, keyed by server name."""

    @abc.abstractmethod
    def tool_catalog(self) -> dict[str, dict[str, Any]]:
        """MCP servers the KiroCrew interview offers, keyed by server key.

        Each record has exactly the keys of :data:`TOOL_RECORD_KEYS`, the
        shape ``nmcore.mcp_catalog`` documents: ``key`` (equal to the dict
        key), ``display_name``, ``category`` (one of
        :data:`TOOL_CATEGORIES`), ``command``, ``args``, ``env_keys`` (env
        name to a pinned value or ``None`` for pass-through; never a
        secret), ``read_tools`` (the tools that may be auto-approved; never
        inferred), ``resolve_paths`` (install dirs searched after ``PATH``),
        ``auth`` (``{kind, probe, human_steps}``) and ``roles`` (a subset of
        :data:`TOOL_ROLES`). :func:`validate_tool_catalog` checks it at load.

        The public default is empty: the interview still lists the servers
        the host already declares and wires any server the user names.
        """

    @abc.abstractmethod
    def host_tooling(self) -> dict[str, Any]:
        """Host-side install and credential tooling for the KiroCrew app.

        Every key is optional; an absent key means the public behaviour.
        Keys (:data:`HOST_TOOLING_KEYS`): ``bin_dirs`` [str] searched after
        ``PATH``; ``providers`` [{value, label, help}] and
        ``default_provider`` (one of the providers' values);
        ``checkout_layouts`` [relative path] where a checkout's package dir
        may sit inside a workspace; ``credential_helper`` [relative path]
        the checkout's on-demand credential helper, a Python file whose
        ``status(profile)`` the app's doctor reads (absent: the row is not
        checked); ``text`` {key: str}; and the callables
        ``discover_profile() -> str``, ``preflight(mode, cfg) -> list[dict]``
        (rows ``{name, ok, blocking, detail, fix}``),
        ``ensure_credentials(cfg, io) -> bool`` and
        ``create_checkout(cfg, ws, io) -> bool``. ``io`` carries the app's
        say/run/step functions so a companion never imports the app. An
        unknown key is an error (:func:`validate_host_tooling`).
        """

    @abc.abstractmethod
    def agent_instructions(self) -> dict[str, str]:
        """Edition notes for agent instructions, keyed ``<doc>#<section>``.

        Delivered verbatim. ``bin/setup`` applies a note whose ``<doc>`` is
        a role prompt (``resources/prompts/<doc>.md``): it replaces the
        prompt's ``## `` section whose heading slug is ``<section>``, so a
        note carries its own heading. Markdown, no secrets, at most
        :data:`MAX_NOTE_BYTES` bytes each. The public default has none.
        """

    @abc.abstractmethod
    def app_extensions(self) -> dict[str, list[Any]]:
        """KiroCrew app commands, skills and routes the edition adds.

        Keys (all optional): ``commands`` [app.json command records],
        ``skills`` [skill dir, relative to the app], ``routes``
        [{method, path, handler}]. Declared in contract 4; the app does not
        read it yet (task E6). The public default adds nothing.
        """

    @abc.abstractmethod
    def host_session(self) -> Optional[dict[str, str]]:
        """The host thread this process serves, when its launcher wrote no
        session file; None when there is none. Reads only; never raises.

        ``server._startup_session_check`` asks only when the run directory
        has no session file at all (a file that is present but rejected
        still fails with "run bin/setup"). The answer is ``{"key": str,
        "source": str}`` plus an optional ``"warning"``: ``key`` is the
        host's stable thread key, from which the core derives the session
        (``session_identity.derive_session_id``) and pins it, writing no
        file; ``source`` says how the thread was named (logged); a
        ``warning`` is logged as a warning, for a transitional way of
        naming it. An answer of any other shape is ignored.

        The public default is None: the server needs the run directory's
        session file, which every launcher and ``bin/setup`` write.
        """


#: Keys a host_session answer may carry; key and source are required.
HOST_SESSION_KEYS = ("key", "source", "warning")


def validate_host_session(value: Any) -> list[str]:
    """Problems with a :meth:`EditionContext.host_session` answer (None is
    valid: no host thread)."""
    if value is None:
        return []
    if not isinstance(value, dict):
        return [f"host_session: not a dict or None ({type(value).__name__})"]
    problems = [f"host_session: unknown key {k!r}"
                for k in sorted(set(value) - set(HOST_SESSION_KEYS), key=str)]
    for k in ("key", "source"):
        if not _nonempty_str(value.get(k)) or "\n" in value.get(k, ""):
            problems.append(f"host_session.{k}: must be a one-line string")
    if "warning" in value and not _nonempty_str(value["warning"]):
        problems.append("host_session.warning: must be a non-empty string")
    return problems


class DefaultEditionContext(EditionContext):
    """Public implementation: boto3 default chain, no preflight, no extras."""

    contract_version = CONTRACT_VERSION

    def credential_source(self) -> str:
        return "boto3-default-chain"

    def credential_hint(self, profile: Optional[str] = None) -> str:
        # The boto3 default chain (environment, AWS_PROFILE, SSO, the
        # container or instance role) resolves credentials; showing the
        # caller identity prints the chain's own error for the profile.
        hint = "aws sts get-caller-identity"
        return f"{hint} --profile {profile}" if profile else hint

    def refresh_credentials(self, task_description: Optional[str] = None
                            ) -> bool:
        # Nothing to obtain: boto3 resolves credentials itself.
        return False

    #: Why the public credential step is a step: the boto3 chain's own
    #: error names the setting to fix, and only the user can change it.
    CREDENTIAL_STEP_WHY = ("Shows the AWS credential chain's own error for "
                           "this profile; fix the setting it names.")

    def identity_preflight(self, credentials_ok: bool = True
                           ) -> dict[str, list[dict[str, Any]]]:
        # No identity check of its own: the public build reads no host
        # session file and spawns nothing. When the core's credential probes
        # failed, the one step is the boto3 chain check credential_hint
        # shows, on the profile the graph client uses.
        steps: list[dict[str, Any]] = []
        if not credentials_ok:
            command = self.credential_hint(_graph_profile())
            steps.append({"tool": command.split()[0], "command": command,
                          "why": self.CREDENTIAL_STEP_WHY})
        return {"checks": [], "human_steps": steps}

    def extra_mcp_servers(self) -> dict[str, Any]:
        return {}

    def tool_catalog(self) -> dict[str, dict[str, Any]]:
        # No catalog: the interview offers detected and user-named servers.
        return {}

    def host_tooling(self) -> dict[str, Any]:
        # Every key absent: the app's public install and credential path.
        return {}

    def agent_instructions(self) -> dict[str, str]:
        return {}

    def app_extensions(self) -> dict[str, list[Any]]:
        return {}

    def host_session(self) -> Optional[dict[str, str]]:
        # No host thread lookup: the run directory's session file names the
        # session (every launcher and bin/setup write it).
        return None


# ---------------------------------------------------------------------------
# Contract 4 shape validators. Each returns a list of problems (empty when the
# value is valid); the loader refuses a companion with any problem. They are
# public so the conformance suite and a companion's own tests can call them.
# ---------------------------------------------------------------------------

#: Catalog categories. Kept equal to ``nmcore.mcp_catalog.CATEGORIES`` (a
#: test pins it): the interview groups the catalog by these.
TOOL_CATEGORIES = ("comms", "calendar", "docs", "code", "builder")
#: NeptuneMemory agent roles. Kept equal to ``nmcore.mcp_catalog.ROLES``.
TOOL_ROLES = ("primary", "orchestrator", "reviewer", "implementer",
              "researcher", "explorer", "builder", "librarian", "writer")
#: Readiness checks a catalog record may ask for (``auth.probe``).
TOOL_PROBES = ("resolves", "not-quarantined")
#: Keys every catalog record has, and only these.
TOOL_RECORD_KEYS = ("key", "display_name", "category", "command", "args",
                    "env_keys", "read_tools", "resolve_paths", "auth",
                    "roles")
_TOOL_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,48}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
#: Same shape as nmcore.mcp_catalog's env pass-through rule: aliases and
#: flags, never a secret.
_ENV_VALUE_RE = re.compile(r"^[A-Za-z0-9._@:+=,/-]{1,256}$")
_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_STEP_KEYS = ("tool", "command", "why")

#: host_tooling data keys and their element type checks.
HOST_TOOLING_DATA_KEYS = ("bin_dirs", "providers", "default_provider",
                          "checkout_layouts", "credential_helper", "text")
#: host_tooling callables and the positional parameters each is called with.
HOST_TOOLING_CALLABLES = {
    "discover_profile": (),
    "preflight": ("mode", "cfg"),
    "ensure_credentials": ("cfg", "io"),
    "create_checkout": ("cfg", "ws", "io"),
}
HOST_TOOLING_KEYS = HOST_TOOLING_DATA_KEYS + tuple(HOST_TOOLING_CALLABLES)
_PROVIDER_KEYS = ("value", "label", "help")
_PROVIDER_VALUE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_TEXT_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

#: Largest edition note, in UTF-8 bytes.
MAX_NOTE_BYTES = 4096
_NOTE_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]*#[a-z0-9][a-z0-9-]*$")

#: app_extensions keys.
APP_EXTENSION_KEYS = ("commands", "skills", "routes")
_COMMAND_KEYS = ("id", "title", "subtitle", "icon", "keywords", "argument",
                 "prompt")
_ROUTE_KEYS = ("method", "path", "handler")
_ROUTE_METHODS = ("GET", "PUT", "POST", "DELETE")
_ROUTE_PATH_RE = re.compile(r"^/[A-Za-z0-9/_-]*$")


def _is_seq(value: Any) -> bool:
    return isinstance(value, (list, tuple))


def _str_seq(value: Any) -> bool:
    return _is_seq(value) and all(isinstance(v, str) for v in value)


def _nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _relative_path(value: Any) -> bool:
    if not _nonempty_str(value) or os.path.isabs(value):
        return False
    return ".." not in value.replace("\\", "/").split("/")


def validate_tool_catalog(value: Any) -> list[str]:
    """Problems with a :meth:`EditionContext.tool_catalog` answer."""
    if not isinstance(value, dict):
        return [f"tool_catalog: not a dict ({type(value).__name__})"]
    problems: list[str] = []
    for key, rec in value.items():
        where = f"tool_catalog[{key!r}]"
        if not (isinstance(key, str) and _TOOL_KEY_RE.match(key)):
            problems.append(f"{where}: bad server key")
            continue
        if not isinstance(rec, dict):
            problems.append(f"{where}: not a dict")
            continue
        got = set(rec)
        missing = [k for k in TOOL_RECORD_KEYS if k not in got]
        extra = sorted(got - set(TOOL_RECORD_KEYS), key=str)
        if missing or extra:
            problems.append(f"{where}: missing keys {missing}, "
                            f"unknown keys {extra}")
            continue
        if rec["key"] != key:
            problems.append(f"{where}: key field {rec['key']!r} differs")
        for field in ("display_name", "command"):
            if not _nonempty_str(rec[field]) or "\n" in rec[field]:
                problems.append(f"{where}: {field} must be a one-line string")
        if rec["category"] not in TOOL_CATEGORIES:
            problems.append(f"{where}: category {rec['category']!r} not in "
                            f"{TOOL_CATEGORIES}")
        if not _str_seq(rec["args"]):
            problems.append(f"{where}: args must be a list of strings")
        env = rec["env_keys"]
        if not isinstance(env, dict) or not all(
                isinstance(k, str) and _ENV_NAME_RE.match(k)
                and (v is None or (isinstance(v, str)
                                   and _ENV_VALUE_RE.match(v)))
                for k, v in env.items()):
            problems.append(f"{where}: env_keys must map env names to a "
                            f"plain value or None")
        tools = rec["read_tools"]
        if not (_str_seq(tools) and all(_TOOL_NAME_RE.match(t) for t in tools)
                and len(set(tools)) == len(tools)):
            problems.append(f"{where}: read_tools must be distinct tool names")
        if not (_str_seq(rec["resolve_paths"])
                and all(rec["resolve_paths"])):
            problems.append(f"{where}: resolve_paths must be a list of paths")
        problems += _auth_problems(where, rec["auth"])
        roles = rec["roles"]
        if not (_str_seq(roles) and set(roles) <= set(TOOL_ROLES)):
            problems.append(f"{where}: roles must be a subset of {TOOL_ROLES}")
    return problems


def _auth_problems(where: str, auth: Any) -> list[str]:
    if not (isinstance(auth, dict)
            and set(auth) == {"kind", "probe", "human_steps"}):
        return [f"{where}: auth must have exactly kind, probe, human_steps"]
    problems = []
    if not _nonempty_str(auth["kind"]):
        problems.append(f"{where}: auth.kind must be a string")
    if not (_str_seq(auth["probe"]) and set(auth["probe"]) <= set(TOOL_PROBES)):
        problems.append(f"{where}: auth.probe must be a subset of "
                        f"{TOOL_PROBES}")
    steps = auth["human_steps"]
    if not (_is_seq(steps) and all(
            isinstance(s, dict) and set(s) == set(_STEP_KEYS)
            and all(_nonempty_str(s[k]) for k in _STEP_KEYS) for s in steps)):
        problems.append(f"{where}: auth.human_steps must be "
                        f"{{tool, command, why}} records")
    return problems


def _takes_positional(fn: Callable, params: tuple) -> bool:
    """Whether ``fn`` accepts exactly ``len(params)`` positional arguments."""
    try:
        inspect.signature(fn).bind(*[None] * len(params))
    except (TypeError, ValueError):
        return False
    return True


def validate_host_tooling(value: Any) -> list[str]:
    """Problems with a :meth:`EditionContext.host_tooling` answer."""
    if not isinstance(value, dict):
        return [f"host_tooling: not a dict ({type(value).__name__})"]
    problems = [f"host_tooling: unknown key {k!r}"
                for k in sorted(set(value) - set(HOST_TOOLING_KEYS), key=str)]
    if "bin_dirs" in value and not (_str_seq(value["bin_dirs"])
                                    and all(value["bin_dirs"])):
        problems.append("host_tooling.bin_dirs: must be a list of paths")
    providers = value.get("providers", [])
    if not (_is_seq(providers) and all(
            isinstance(p, dict) and set(p) == set(_PROVIDER_KEYS)
            and isinstance(p["value"], str)
            and _PROVIDER_VALUE_RE.match(p["value"])
            and _nonempty_str(p["label"]) and isinstance(p["help"], str)
            for p in providers)):
        problems.append("host_tooling.providers: must be "
                        "{value, label, help} records")
        providers = []
    if "default_provider" in value:
        values = [p["value"] for p in providers]
        if value["default_provider"] not in values:
            problems.append("host_tooling.default_provider: not one of the "
                            f"providers {values}")
    if "checkout_layouts" in value and not (
            _is_seq(value["checkout_layouts"])
            and all(_relative_path(p) for p in value["checkout_layouts"])):
        problems.append("host_tooling.checkout_layouts: must be relative "
                        "paths")
    if "credential_helper" in value and not (
            isinstance(value["credential_helper"], str)
            and _relative_path(value["credential_helper"])):
        problems.append("host_tooling.credential_helper: must be a relative "
                        "path")
    if "text" in value and not (
            isinstance(value["text"], dict)
            and all(isinstance(k, str) and _TEXT_KEY_RE.match(k)
                    and isinstance(v, str) for k, v in value["text"].items())):
        problems.append("host_tooling.text: must map lower_case keys to "
                        "strings")
    for name, params in HOST_TOOLING_CALLABLES.items():
        if name not in value:
            continue
        fn = value[name]
        if not callable(fn) or not _takes_positional(fn, params):
            problems.append(f"host_tooling.{name}: must be callable as "
                            f"{name}({', '.join(params)})")
    return problems


def validate_agent_instructions(value: Any) -> list[str]:
    """Problems with an :meth:`EditionContext.agent_instructions` answer."""
    if not isinstance(value, dict):
        return [f"agent_instructions: not a dict ({type(value).__name__})"]
    problems = []
    for key, note in value.items():
        if not (isinstance(key, str) and _NOTE_KEY_RE.match(key)):
            problems.append(f"agent_instructions: key {key!r} is not "
                            f"'<doc>#<section>'")
        elif not _nonempty_str(note):
            problems.append(f"agent_instructions[{key!r}]: empty or not text")
        elif len(note.encode("utf-8")) > MAX_NOTE_BYTES:
            problems.append(f"agent_instructions[{key!r}]: over "
                            f"{MAX_NOTE_BYTES} bytes")
    return problems


def validate_app_extensions(value: Any) -> list[str]:
    """Problems with an :meth:`EditionContext.app_extensions` answer."""
    if not isinstance(value, dict):
        return [f"app_extensions: not a dict ({type(value).__name__})"]
    problems = [f"app_extensions: unknown key {k!r}"
                for k in sorted(set(value) - set(APP_EXTENSION_KEYS), key=str)]
    lists = {}
    for key in APP_EXTENSION_KEYS:
        if key in value and not _is_seq(value[key]):
            problems.append(f"app_extensions.{key}: must be a list")
        lists[key] = value[key] if _is_seq(value.get(key)) else ()
    for cmd in lists["commands"]:
        if not (isinstance(cmd, dict) and set(cmd) <= set(_COMMAND_KEYS)
                and isinstance(cmd.get("id"), str)
                and _TOOL_KEY_RE.match(cmd["id"])
                and _nonempty_str(cmd.get("title"))):
            problems.append(f"app_extensions.commands: bad record {cmd!r:.80}")
    for skill in lists["skills"]:
        if not _relative_path(skill):
            problems.append(f"app_extensions.skills: {skill!r} is not a "
                            f"relative path")
    for route in lists["routes"]:
        if not (isinstance(route, dict) and set(route) == set(_ROUTE_KEYS)
                and route["method"] in _ROUTE_METHODS
                and isinstance(route["path"], str)
                and _ROUTE_PATH_RE.match(route["path"])
                and callable(route["handler"])):
            problems.append(f"app_extensions.routes: bad record {route!r:.80}")
    return problems


#: Keys of EditionContext.credential_session, and only these.
CREDENTIAL_SESSION_KEYS = ("path_part", "child_env", "refresh_needs")
_PATH_PART_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def validate_credential_session(value: Any) -> list[str]:
    """Problems with an :attr:`EditionContext.credential_session` value."""
    if value is None:
        return []
    if not isinstance(value, dict):
        return [f"credential_session: not a dict ({type(value).__name__})"]
    got = set(value)
    if got != set(CREDENTIAL_SESSION_KEYS):
        return [f"credential_session: keys must be exactly "
                f"{CREDENTIAL_SESSION_KEYS}, got {sorted(got, key=str)}"]
    problems = []
    part = value["path_part"]
    if not (isinstance(part, str) and _PATH_PART_RE.match(part)
            and part not in (".", "..")):
        problems.append("credential_session.path_part: must be one directory "
                        "name")
    env = value["child_env"]
    if not (_str_seq(env) and all(_ENV_NAME_RE.match(k) for k in env)):
        problems.append("credential_session.child_env: must be a list of "
                        "variable names")
    needs = value["refresh_needs"]
    if not (_nonempty_str(needs) and "\n" not in needs):
        problems.append("credential_session.refresh_needs: must be a "
                        "one-line string")
    return problems


def credential_session(ctx: EditionContext) -> dict[str, Any]:
    """``ctx``'s credential session file description, or ``{}`` for none."""
    value = getattr(ctx, "credential_session", None)
    return dict(value) if value else {}


def session_file_in_use(environ: Any, session: dict[str, Any]) -> bool:
    """Whether ``environ``'s AWS_SHARED_CREDENTIALS_FILE is the session file
    ``session`` describes: its ``path_part`` is a directory component of the
    path (not a substring, and not the file name)."""
    part = (session or {}).get("path_part")
    path = environ.get("AWS_SHARED_CREDENTIALS_FILE", "") if environ else ""
    if not (part and path):
        return False
    from pathlib import PurePosixPath
    return part in PurePosixPath(os.path.expanduser(path)).parts[:-1]


#: Contract-4 data methods and their validators, in call order.
VALIDATORS = {
    "tool_catalog": validate_tool_catalog,
    "host_tooling": validate_host_tooling,
    "agent_instructions": validate_agent_instructions,
    "app_extensions": validate_app_extensions,
}


def context_problems(ctx: EditionContext) -> list[str]:
    """Shape problems in ``ctx``'s contract-4 data methods and its
    ``credential_session``.

    Calls each method once; an exception counts as a problem, so a broken
    companion is refused at load instead of failing in a later job.
    """
    problems: list[str] = []
    for name, validate in VALIDATORS.items():
        try:
            value = getattr(ctx, name)()
        except Exception as exc:  # noqa: BLE001 - reported, then refused
            problems.append(f"{name}: raised {type(exc).__name__}: {exc}")
            continue
        problems += validate(value)
    problems += validate_credential_session(
        getattr(ctx, "credential_session", None))
    return problems


def _graph_profile() -> Optional[str]:
    """The AWS profile the graph client uses (``graph._get_profile``).

    Imported at call time: graph imports this module, and the bootstrap
    preflight is its only caller here. Falls back to the configured profile
    variable when graph cannot be imported.
    """
    try:
        from neptune_memory.graph import _get_profile
        return _get_profile()
    except Exception:  # noqa: BLE001 - a hint must never be the failure
        return os.environ.get("NEPTUNE_MEMORY_AWS_PROFILE") or None


#: EditionContext of this process, built on first use by edition_context().
_current: Optional[EditionContext] = None
#: Serialises the first build: a companion's __init__ may do I/O, and two
#: threads on first use must not both run the loader.
_current_lock = threading.Lock()


def edition_context() -> EditionContext:
    """The EditionContext of this build, loaded once per process.

    The public build always gets :class:`DefaultEditionContext`. The internal
    edition loads its companion and fails closed: the first caller gets
    :class:`EditionLoadError` (and so does every later one, because nothing
    is cached on failure).
    """
    global _current
    if _current is None:
        with _current_lock:
            if _current is None:
                _current = load_edition_context()
    return _current


def startup_check() -> EditionContext:
    """Build this process's EditionContext at startup, failing closed.

    The MCP server and the workers call it before they serve (design 5.4):
    the internal edition without exactly one valid companion stops here with
    a clear error, instead of failing later inside a credential error
    handler.

    Raises:
        EditionLoadError: the edition context cannot be built; the message
            starts with "Refusing to start".
    """
    try:
        return edition_context()
    except EditionLoadError as exc:
        raise EditionLoadError(
            f"Refusing to start: {exc}. Install the edition's "
            f"{ENTRY_POINT_GROUP} companion, or deploy the public edition "
            f"(NEPTUNE_MEMORY_BUILD_EDITION=oss).") from exc


def _discover_entry_points() -> list:
    from importlib.metadata import entry_points

    return list(entry_points(group=ENTRY_POINT_GROUP))


def load_edition_context(edition_name: Optional[str] = None,
                         entry_points: Optional[Iterable] = None
                         ) -> EditionContext:
    """Build the EditionContext for this build.

    Args:
        edition_name: Edition to load; defaults to the build constant
            ``edition.EDITION``. Tests pass it explicitly.
        entry_points: Entry points to consider; defaults to the installed
            ``neptune_memory.plugins`` group. Tests pass stubs.

    Raises:
        EditionLoadError: unknown edition, or (internal edition) not exactly
            one companion, a companion that is not an EditionContext, a
            contract_version mismatch, or a contract-4 method answer of the
            wrong shape (:func:`context_problems`).
    """
    name = _edition.EDITION if edition_name is None else edition_name
    if name not in _edition.EDITIONS:
        raise EditionLoadError(f"unknown edition {name!r}")
    if name == "oss":
        # The public build never loads plugin code.
        return DefaultEditionContext()

    eps = list(_discover_entry_points() if entry_points is None
               else entry_points)
    if len(eps) != 1:
        found = ", ".join(getattr(ep, "name", "?") for ep in eps) or "none"
        raise EditionLoadError(
            f"edition {name!r} requires exactly one {ENTRY_POINT_GROUP} "
            f"companion, found {len(eps)} ({found})")
    ep = eps[0]
    try:
        obj = ep.load()
    except Exception as exc:  # noqa: BLE001 - any load failure is fatal
        raise EditionLoadError(
            f"companion {ep.name!r} failed to load: {exc}") from exc
    if not (isinstance(obj, type) and issubclass(obj, EditionContext)):
        raise EditionLoadError(
            f"companion {ep.name!r} is not an EditionContext subclass")
    # The companion must pin the contract it was written against in its own
    # classes. A value inherited from a core class (EditionContext,
    # DefaultEditionContext) is the running core's, so it would always match
    # and a core that bumped the contract would load a stale companion.
    declaring = next((c for c in obj.__mro__
                      if "contract_version" in c.__dict__), None)
    if declaring in (EditionContext, DefaultEditionContext) or declaring is None:
        raise EditionLoadError(
            f"companion {ep.name!r} must declare its own contract_version "
            f"(core contract_version is {CONTRACT_VERSION})")
    version = declaring.__dict__["contract_version"]
    if version != CONTRACT_VERSION:
        # Say how to fix it, not only which versions differ. bin/setup
        # deploys the core and its companion from one checkout, so a
        # mismatch is a mixed deploy: re-running setup from a checkout
        # whose two halves agree fixes either direction.
        rerun = ("re-run bin/setup from a checkout whose core and companion "
                 "match; it deploys both together")
        if isinstance(version, int) and version > CONTRACT_VERSION:
            fix = (f"the companion is newer than this core: update the core "
                   f"to contract {version}, or update the companion to "
                   f"contract {CONTRACT_VERSION} ({rerun})")
        else:
            fix = f"update the companion to contract {CONTRACT_VERSION} ({rerun})"
        raise EditionLoadError(
            f"companion {ep.name!r} contract_version {version!r} != "
            f"core contract_version {CONTRACT_VERSION}: {fix}")
    try:
        ctx = obj()
    except TypeError as exc:  # abstract methods left unimplemented
        raise EditionLoadError(
            f"companion {ep.name!r} cannot be instantiated: {exc}") from exc
    problems = context_problems(ctx)
    if problems:
        raise EditionLoadError(
            f"companion {ep.name!r} returned invalid contract data: "
            + "; ".join(problems[:5])
            + (f" (+{len(problems) - 5} more)" if len(problems) > 5 else ""))
    return ctx


# ---------------------------------------------------------------------------
# The edition of a tree on disk (design edition-hooks-v4 3.0).
# ---------------------------------------------------------------------------

#: Deploy overlay an internal source tree carries (bin/setup reads the same
#: file). Absent from the public export.
_OVERLAY_FILE = os.path.join("edition", "deploy_overlay.py")
#: Companion sources in a source tree: <root>/edition/<package>/pyproject.toml,
#: importable with <root>/edition on sys.path.
_SOURCE_COMPANIONS = os.path.join("edition", "*", "pyproject.toml")
_EDITION_LINE = re.compile(r'^EDITION = "([a-z]+)"$', re.MULTILINE)


def tree_edition(root: str) -> str:
    """Edition of the tree at ``root``; ``"oss"`` when it names none.

    The tree's own ``neptune_memory/edition.py`` (parsed, not imported) wins
    when it names a non-oss edition: that is what the tree's server runs as.
    A source tree whose edition.py says oss but which carries a deploy
    overlay (an internal checkout) is the overlay's ``DEFAULT_EDITION``,
    the edition ``bin/setup`` deploys from it. A deploy copy has no overlay.
    """
    try:
        with open(os.path.join(root, "neptune_memory", "edition.py")) as f:
            found = _EDITION_LINE.findall(f.read())
    except OSError:
        found = []
    name = found[0] if len(found) == 1 else None
    if name not in (None, "oss"):
        return name
    overlay = os.path.join(root, _OVERLAY_FILE)
    if os.path.isfile(overlay):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            f"_nm_tree_overlay_{abs(hash(overlay))}", overlay)
        mod = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(mod)
        except Exception as exc:  # noqa: BLE001 - an internal tree must not
            raise EditionLoadError(  # silently fall back to oss
                f"cannot load the deploy overlay {overlay}: {exc}") from exc
        default = getattr(mod, "DEFAULT_EDITION", None)
        if default:
            return default
    return "oss"


def _pyproject_entry_points(path: str) -> list[tuple[str, str]]:
    """(name, value) of the plugin entry points a pyproject.toml declares."""
    with open(path, "rb") as f:
        raw = f.read()
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10: the flat section form only
        text = raw.decode()
        head = f'[project.entry-points."{ENTRY_POINT_GROUP}"]'
        if head not in text:
            return []
        section = text.split(head, 1)[1].split("\n[", 1)[0]
        return re.findall(r'^([\w.-]+)\s*=\s*"([^"]+)"', section, re.M)
    data = tomllib.loads(raw.decode())
    eps = data.get("project", {}).get("entry-points", {}).get(
        ENTRY_POINT_GROUP, {})
    return [(str(k), str(v)) for k, v in eps.items()]


def tree_entry_points(root: str) -> tuple[list, list[str]]:
    """Plugin entry points found under ``root``, and the import dirs they need.

    A deploy copy registers its companion with a ``.dist-info`` in its root
    (edition/deploy_overlay.py); a source tree has the companion's
    ``pyproject.toml`` under ``edition/``. Both are read as metadata; nothing
    is imported.
    """
    from importlib import metadata

    eps: list = []
    seen: set = set()
    paths: list[str] = []
    for dist in metadata.distributions(path=[root]):
        for ep in dist.entry_points:
            if ep.group == ENTRY_POINT_GROUP and (ep.name, ep.value) not in seen:
                seen.add((ep.name, ep.value))
                eps.append(ep)
                if root not in paths:
                    paths.append(root)
    for pyproject in sorted(glob.glob(os.path.join(root, _SOURCE_COMPANIONS))):
        try:
            found = _pyproject_entry_points(pyproject)
        except (OSError, ValueError) as exc:
            raise EditionLoadError(f"cannot read {pyproject}: {exc}") from exc
        import_dir = os.path.dirname(os.path.dirname(pyproject))
        for name, value in found:
            if (name, value) in seen:
                continue
            seen.add((name, value))
            eps.append(metadata.EntryPoint(name, value, ENTRY_POINT_GROUP))
            if import_dir not in paths:
                paths.append(import_dir)
    return eps, paths


def load_tree_context(root: str, edition: Optional[str] = None,
                      same_tree: bool = True) -> EditionContext:
    """EditionContext of the source or deploy tree at ``root``.

    The edition comes from the tree itself (:func:`tree_edition`) unless
    ``edition`` is given. ``"oss"`` returns :class:`DefaultEditionContext`
    and loads no plugin code. Any other edition loads exactly one
    ``neptune_memory.plugins`` entry point found under ``root``
    (:func:`tree_entry_points`) through :func:`load_edition_context`, with
    the same version and shape checks, and fails closed.

    With ``same_tree`` (the default) the companion must come from ``root``:
    one already imported from another tree (a different checkout's copy) is
    refused, because the core and the companion of one tree are what the
    contract version was checked for. ``bin/setup`` passes False: it loads
    the core from the checkout it deploys and the companion from the fresh
    deploy copy of that same checkout, as it did before this loader existed.

    Raises:
        EditionLoadError: the tree's edition cannot be loaded.
    """
    root = os.path.realpath(root)
    name = tree_edition(root) if edition is None else edition
    if name == "oss":
        return load_edition_context("oss", [])
    eps, paths = tree_entry_points(root)
    added = [p for p in paths if p not in sys.path]
    sys.path[:0] = added
    try:
        ctx = load_edition_context(name, eps)
    finally:
        for p in added:
            if p in sys.path:
                sys.path.remove(p)
    origin = getattr(sys.modules.get(type(ctx).__module__), "__file__", "")
    if same_tree and not os.path.realpath(origin or "").startswith(
            root + os.sep):
        raise EditionLoadError(
            f"companion {type(ctx).__module__!r} was loaded from {origin!r}, "
            f"not from the tree at {root}")
    return ctx
