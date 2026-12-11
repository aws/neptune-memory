# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The environment a spawned MCP server or hook runs with.

One function, :func:`build`, applies every rule the existing launch paths
learned the hard way, so a harness binding never has to:

* **Sandbox pass-through.** ``AWS_SHARED_CREDENTIALS_FILE`` and
  ``AWS_CONFIG_FILE``, plus the edition's ``credential_session["child_env"]``
  (:func:`passthrough_env`; the public edition adds none), reach MCP children
  as ``${VAR}`` self-references. Outside a sandbox those expand to
  ``""`` or stay literal, and an empty ``AWS_SHARED_CREDENTIALS_FILE`` hides
  ``~/.aws/credentials`` from botocore — so they are dropped first
  (same rule as ``nmcore.drop_unexpanded_sandbox_env``).
* **Profile.** ``graph.py`` reads ``NEPTUNE_MEMORY_AWS_PROFILE``
  (``_get_profile``); other boto3 users (preflight) read ``AWS_PROFILE``. Both
  are set from the registry entry — but never inside the credential sandbox,
  where ``~/.aws`` is hidden and a named profile turns a recoverable
  "no credentials, call get_aws_creds" into ``ProfileNotFound``. An entry
  without a profile means ambient credentials (``graph list`` shows
  "(ambient credentials)"; ``graph import`` records the ``AWS_PROFILE`` it
  sees): the harness's own ``AWS_PROFILE`` is kept, as for any AWS tool the
  user runs, while a leftover ``NEPTUNE_MEMORY_AWS_PROFILE`` — NeptuneMemory's
  own pin, which ``graph.py`` prefers — is removed, so it cannot pin this
  graph to another graph's profile. ``AWS_DEFAULT_PROFILE``, which botocore
  reads before ``AWS_PROFILE``, follows ``AWS_PROFILE``: removed when the
  entry pins a profile or the sandbox strips it, kept for ambient credentials.
* **IMDS.** A pinned profile means the instance role is never the right
  identity: ``AWS_EC2_METADATA_DISABLED=true``.
  Without a profile, MCP children keep what the harness set and hooks get the
  empty value ``bin/setup`` gives them (re-enables IMDS on instance-role-only
  hosts).
* **Region.** ``graph.py`` builds its client with ``NEPTUNE_GRAPH_REGION``,
  then ``AWS_DEFAULT_REGION`` (default us-east-1), so a graph outside
  us-east-1 is only reachable when one of them names the graph's own region.
  The registry's region is the graph's region (``graph add`` verifies it), so
  it is exported as ``NEPTUNE_GRAPH_REGION``, ``AWS_DEFAULT_REGION`` and
  ``AWS_REGION`` — the strands-worker precedent for cross-region graphs.
  What must never happen is exporting an UNVERIFIED host default region
  (KiroCrew's us-west-2 default pinned a us-east-1 graph to the wrong region); an inherited value of any of the three is therefore always
  replaced, never passed through, in registry mode.
* **Identity hygiene.** In registry mode the entry is authoritative for every
  graph-identity variable: an inherited ``NEPTUNE_ANALYTICS_ENDPOINT_URL``
  (a leftover test container once re-partitioned a supervisor), S3 bucket or
  ``NEPTUNE_MEMORY_AWS_PROFILE`` is removed unless the entry sets it.
* **Explicit user choices win.** An inherited ``NEPTUNE_MEMORY_EPISODE_STORAGE``
  (the documented privacy switch) is kept over the entry's default.

* **No interpreter steering.** Every ``PYTHON*`` variable is dropped
  (``PYTHONPATH``, ``PYTHONSTARTUP``, ``PYTHONHOME``, ...): the launcher also
  starts its children with ``-I``, and nothing it spawns further down may pick
  another tree's code from a leftover dev-shell variable.
* **No session from the environment.** ``NEPTUNE_MEMORY_SESSION_ID`` is
  dropped in both modes (``SESSION_ENV``): the session file is the one copy
  (USI).

``passthrough`` mode (``NEPTUNE_GRAPH_ID`` already exported, a worker turn):
the caller's environment is today's contract, except that an inherited
``NEPTUNE_ANALYTICS_ENDPOINT_URL`` must be loopback and an inherited
``NEPTUNE_MEMORY_S3_BUCKET`` / ``AWS_ENDPOINT_URL*`` must match the registry
entry for that graph id — otherwise they are dropped.

@module neptune_memory.control.envbuild
"""

from __future__ import annotations

import os
import re

#: The credential sandbox's AWS file variables (``nmcore.SANDBOX_PASSTHROUGH_ENV``).
#: A sandbox broker's own variables are the edition's data, added by
#: :func:`passthrough_env`.
SANDBOX_PASSTHROUGH_ENV = ("AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE")

#: Graph-identity variables owned by the registry entry in registry mode.
_IDENTITY_VARS = (
    "NEPTUNE_GRAPH_ID", "NEPTUNE_ANALYTICS_ENDPOINT_URL", "NEPTUNE_MEMORY_S3_BUCKET",
    "NEPTUNE_MEMORY_AWS_PROFILE", "NEPTUNE_MEMORY_AWS_ACCOUNT_ID", "NEPTUNE_MEMORY_AWS_ROLE",
    "NEPTUNE_MEMORY_AWS_PROVIDER", "AWS_DEFAULT_REGION", "AWS_REGION",
    # graph.py reads this one FIRST: a leftover value would outrank the
    # verified region below.
    "NEPTUNE_GRAPH_REGION",
)

#: Session variables no child may inherit, in either mode: the session file
#: is the ONE copy and the server never takes a session from the environment
#: (Unified Session Identity). ``session_identity`` names only
#: this one; a leftover export (an older bin/setup wrote it into agent configs)
#: is removed rather than passed on.
SESSION_ENV = ("NEPTUNE_MEMORY_SESSION_ID",)



def _embedding_vars(config_path=None) -> tuple:
    """The embedding settings a launch may carry: the configuration path, the
    legacy model id, the built-in providers' runtime keys and those of the
    provider the graph's configuration selects. No other plugin is loaded."""
    from neptune_memory.embedding_providers import LEGACY_MODEL_ENV, persisted_env_keys
    return (*persisted_env_keys(config_path), LEGACY_MODEL_ENV)

_AGENT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _credential_session() -> dict:
    """This build's credential session description
    (``plugins.credential_session(plugins.edition_context())``), or ``{}``.

    ``neptune_memory.plugins`` is stdlib-only, so the control core's import
    contract holds. Never raises: an edition that cannot load describes no
    session (the server's own startup check is what refuses to serve).
    """
    try:
        from neptune_memory import plugins  # noqa: PLC0415

        return plugins.credential_session(plugins.edition_context()) or {}
    except Exception:  # noqa: BLE001 - an env build must never fail
        return {}


def passthrough_env() -> tuple:
    """:data:`SANDBOX_PASSTHROUGH_ENV` plus the edition's
    ``credential_session["child_env"]``, in that order, without duplicates
    (same rule as ``nmcore.passthrough_env``)."""
    keys = list(SANDBOX_PASSTHROUGH_ENV)
    for key in _credential_session().get("child_env") or ():
        if isinstance(key, str) and key not in keys:
            keys.append(key)
    return tuple(keys)


def drop_unexpanded_sandbox_env(env: dict) -> list:
    """Remove pass-through vars that carry no real value, in place."""
    dropped = []
    for key in passthrough_env():
        val = env.get(key)
        if val is not None and (not val.strip() or "${" in val):
            del env[key]
            dropped.append(key)
    return dropped


def in_credential_sandbox(env: dict) -> bool:
    """Whether *env* points at the edition's credential session file (same
    probe as ``graph._credential_session_in_use``, through
    ``plugins.session_file_in_use``). False for the public edition and when
    the edition cannot load."""
    try:
        from neptune_memory import plugins  # noqa: PLC0415

        return bool(plugins.session_file_in_use(env, _credential_session()))
    except Exception:  # noqa: BLE001 - an env build must never fail
        return False


def _passthrough_hygiene(env: dict, reg_entry: dict) -> None:
    """Drop passthrough identity values nothing vouches for, in place."""
    from .registry import is_local_endpoint

    ep = env.get("NEPTUNE_ANALYTICS_ENDPOINT_URL")
    if ep is not None and not is_local_endpoint(ep):
        del env["NEPTUNE_ANALYTICS_ENDPOINT_URL"]
    bucket = env.get("NEPTUNE_MEMORY_S3_BUCKET")
    if bucket is not None and bucket != (reg_entry.get("s3_bucket") or None):
        del env["NEPTUNE_MEMORY_S3_BUCKET"]
    # The registry has no AWS_ENDPOINT_URL field: only the entry's own
    # (loopback) endpoint_url can vouch for one.
    for key in [k for k in env if k.startswith("AWS_ENDPOINT_URL")]:
        if env[key] != (reg_entry.get("endpoint_url") or None):
            del env[key]


#: Where graph id ``local`` lives when its registry entry names no endpoint.
LOCAL_GRAPH_ENDPOINT = "http://localhost:8192"


def build(entry: dict, *, base: dict | None = None, purpose: str = "mcp",
          agent: str = "", scope_id: str = "") -> dict:
    """The full environment for a child process.

    @param entry A validated registry entry, or ``{"graph_id": ..., "passthrough": True}``
    @param base The inherited environment (default ``os.environ``)
    @param purpose ``"mcp"`` or ``"hook"`` (they differ only in the IMDS default)
    @param agent The agent label (``NEPTUNE_MEMORY_AGENT`` for hooks,
        ``NEPTUNE_MEMORY_AGENT_NAME`` for the server) — only set when valid and
        not already inherited
    @param scope_id A ``scope/S-...`` reference to export, or ``""``
    """
    env = dict(os.environ if base is None else base)
    for key in [k for k in env if k.startswith("PYTHON")]:
        del env[key]
    for key in SESSION_ENV:
        env.pop(key, None)
    drop_unexpanded_sandbox_env(env)
    sandbox = in_credential_sandbox(env)

    if entry.get("passthrough"):
        _passthrough_hygiene(env, entry.get("registry_entry") or {})

    # Graph selection must also select its vector space. An unconfigured
    # registry graph uses the legacy default, never another graph's shell pin.
    # Worker passthrough keeps an explicit caller pin; otherwise it inherits
    # the registered graph's settings as a normal launcher does.
    registered = (entry.get("registry_entry") or {}) if entry.get("passthrough") else entry
    from neptune_memory.embedding_providers import CONFIG_ENV
    if not entry.get("passthrough") or not env.get(CONFIG_ENV):
        from .registry import validate_embedding_env

        settings = validate_embedding_env(registered.get("embedding_env", {}))
        if not entry.get("passthrough") or settings:
            for key in _embedding_vars(settings.get(CONFIG_ENV)):
                env.pop(key, None)
            env.update(settings)

    if not entry.get("passthrough"):
        for key in _IDENTITY_VARS:
            env.pop(key, None)
        # botocore honors AWS_ENDPOINT_URL / AWS_ENDPOINT_URL_<SERVICE>: a
        # leftover one would send graph, S3 or STS traffic elsewhere.
        for key in [k for k in env if k.startswith("AWS_ENDPOINT_URL")]:
            env.pop(key, None)
        env["NEPTUNE_GRAPH_ID"] = str(entry["graph_id"])
        region = entry.get("aws_region") or ""
        if region:
            env["NEPTUNE_GRAPH_REGION"] = region
            env["AWS_DEFAULT_REGION"] = region
            env["AWS_REGION"] = region
        profile = entry.get("aws_profile") or ""
        if profile and not sandbox:
            env["NEPTUNE_MEMORY_AWS_PROFILE"] = profile
            env["AWS_PROFILE"] = profile
            # botocore reads AWS_DEFAULT_PROFILE before AWS_PROFILE: a leftover
            # one would override the pin.
            env.pop("AWS_DEFAULT_PROFILE", None)
        elif sandbox:
            # Inside the sandbox ~/.aws is hidden; an inherited profile would
            # raise ProfileNotFound before the sandbox file is consulted.
            env.pop("AWS_PROFILE", None)
            env.pop("AWS_DEFAULT_PROFILE", None)
        for key, var in (("account_id", "NEPTUNE_MEMORY_AWS_ACCOUNT_ID"),
                         ("iam_role", "NEPTUNE_MEMORY_AWS_ROLE"),
                         ("aws_provider", "NEPTUNE_MEMORY_AWS_PROVIDER"),
                         ("s3_bucket", "NEPTUNE_MEMORY_S3_BUCKET"),
                         ("endpoint_url", "NEPTUNE_ANALYTICS_ENDPOINT_URL")):
            if entry.get(key):
                env[var] = str(entry[key])
        if not env.get("NEPTUNE_MEMORY_EPISODE_STORAGE"):
            env["NEPTUNE_MEMORY_EPISODE_STORAGE"] = str(entry.get("episode_storage") or "both")
        if (profile and not sandbox) or sandbox:
            env["AWS_EC2_METADATA_DISABLED"] = "true"
        elif purpose == "hook":
            env["AWS_EC2_METADATA_DISABLED"] = ""
        if str(entry.get("graph_id") or "") == "local" and not entry.get("endpoint_url"):
            # The `local` test graph is the CI Neptune sidecar at
            # http://localhost:8192. Without an endpoint graph.py would ask AWS
            # GetGraph("local") with the ambient credentials.
            env["NEPTUNE_ANALYTICS_ENDPOINT_URL"] = LOCAL_GRAPH_ENDPOINT
            env["AWS_EC2_METADATA_DISABLED"] = "true"

    # fullmatch: `$` alone would let a trailing newline through.
    if agent and _AGENT_RE.fullmatch(agent):
        if purpose == "hook":
            env.setdefault("NEPTUNE_MEMORY_AGENT", agent)
        else:
            env.setdefault("NEPTUNE_MEMORY_AGENT_NAME", agent)
    if scope_id:
        env["NEPTUNE_MEMORY_SCOPE_ID"] = scope_id
    return env
