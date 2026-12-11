# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Operational telemetry for NeptuneMemory — EMF formatting + local JSONL writer.

Emits CloudWatch Embedded Metric Format (EMF) JSON to two sinks:
  1. stderr  (all components, but never from a hook — see mark_hook_process();
     a host may capture it, e.g. into its own logs; skipped when
     NEPTUNE_MEMORY_TELEMETRY_QUIET=1, QUIET_STDERR_ENV)
  2. Local JSONL file (what the cron uploader bin/telemetry-upload reads) at:
     ~/.local/share/neptune-memory/telemetry/{graph}/{user}/{host}/{YYYY-MM-DD}/{bucket}/{session}.jsonl
     ({bucket} = first two hex chars of the session id, or ``xx`` —)

Design doc:  features/telemetry-design.md §"Module: neptune_memory/telemetry.py"
Constraints: stderr not stdout, no background threads,
             JSONL path, dimension cardinality,
             soft-failure, flat namespace,
             structural=dimensions, content=properties,
             content fields are properties only,
             no EMF library,
             no CloudWatch client in this module

This module is self-contained — no dependency on MCP server internals.
"""

from __future__ import annotations

import json
import os
import platform
import re
import stat as stat_mod
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ── Constants ─────────────────────────────────────────────────────────────

# EMF namespace — flat,
# Components distinguished by Component dimension, not separate namespaces.
_NAMESPACE = "NeptuneMemory"

# Bounded dimension values
# F1: not_ready = Claim deps_unsatisfied;
# timeout = TaskAwait / Submit-await elapsed.  Neither is an error.
_VALID_STATUSES = frozenset({"success", "error", "not_ready", "timeout"})

# F7: the one graph-id rule (server, supervisor, worker-loop and telemetry
# all use it). Use with fullmatch: `$` in re.match accepts a trailing "\n".
# "." and any ".." are rejected (same as dispatch.py and the path-component
# checks): "." would put a graph's dispatch queue in the directory shared by
# every graph, ".." escapes it.
GRAPH_ID_RE = re.compile(r"(?!\.$)(?!.*\.\.)[A-Za-z0-9._-]+")
_GRAPH_ID_RE = GRAPH_ID_RE
GRAPH_ID_RULE = "letters, digits, '.', '_', '-' (not '.', no '..')"


def _graph_id_for_telemetry() -> str:
    """NEPTUNE_GRAPH_ID, or "unknown" if unset, or "invalid" if malformed (F7)."""
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "unknown")
    if not gid:
        return "unknown"
    # fullmatch: `$` in re.match accepts a trailing "\n".
    return gid if _GRAPH_ID_RE.fullmatch(gid) else "invalid"

_VALID_ERROR_CATEGORIES = frozenset({
    "graph_error",
    "validation_error",
    "auth_error",
    "timeout_error",
    "conflict_error",
    "other",
    "none",
})

_VALID_COMPONENTS = frozenset({
    "server",
    "supervisor",
    "worker",
    "hooks",
})

# File rotation threshold (same as audit.py)
_ROTATION_THRESHOLD = 1_048_576  # 1 MB — matches PutLogEvents batch limit

# Property value truncation limit
_MAX_PROPERTY_LEN = 256
_MAX_LIST_ITEMS = 50   # string-list properties kept as arrays (≤ 50 × 256 chars)

_HOST = platform.node().split(".")[0]

# ── Secret redaction ─────────────────────────────────────────────────────

# Lightweight regex patterns for high-signal secrets (AWS keys, bearer tokens).
# Narrowed to avoid false positives on git SHAs, base64 IDs, and IRIs.
# NOTE: Must be defined BEFORE _detect_instance_id() which calls
# _redact_telemetry_str at module load time.
_SECRET_PATTERNS = [
    re.compile(r'(?:AKIA|ASIA)[A-Z0-9]{16}'),           # AWS access key IDs (always 20 chars starting with AKIA/ASIA)
    re.compile(r'(?i)(?:aws_secret_access_key|secret_?key|aws_secret)\s*[=:]\s*[A-Za-z0-9/+=]{40}'),  # AWS secret keys with context
    re.compile(r'(?i)bearer\s+[A-Za-z0-9\-._~+/]+=*'),   # Bearer tokens
    re.compile(r'ksk_[A-Za-z0-9]{8,}'),                   # Kiro API keys
    re.compile(r'(?i)(?:password|secret|token|api_?key|private_?key)\s*[=:]\s*\S+'),  # key=value secrets with context keywords
]


def _redact_telemetry_str(value: str) -> str:
    """Best-effort redaction of secrets from telemetry string properties."""
    for pat in _SECRET_PATTERNS:
        value = pat.sub("[REDACTED]", value)
    return value


# ── OTel Resource Identity (the custom scheme was superseded by OTel semconv) ────────
#
# Follows OpenTelemetry Resource Semantic Conventions for compute identity.
# All fields are EMF properties (never dimensions — unbounded cardinality).
# Computed once at module load — no per-emit overhead.

# Max length for env-var-sourced identity values (ARNs max ~2048, hostnames 255)
_MAX_IDENTITY_LEN = 2048

# ARN pattern for NM_ACR_RUNTIME_ARN validation
_ARN_PATTERN = re.compile(r'^arn:aws[a-z-]*:')

_SERVICE_NAME = "NeptuneMemory"


def _detect_instance_id() -> str:
    """Resolve service.instance.id from platform-specific signals.

    OTel Resource SDK permits hostname as default service.instance.id.
    Detection chain: explicit override → ACR runtime ARN → ECS presence →
    Lambda → hostname fallback. No HTTP calls — env vars only.
    """
    # 1. Explicit override (any platform)
    override = os.environ.get("NEPTUNE_MEMORY_INSTANCE_ID", "").strip()
    if override:
        return _redact_telemetry_str(override)[:_MAX_IDENTITY_LEN]

    # 2. Bedrock AgentCore Runtime — runtime ARN is the durable identity
    acr_arn = os.environ.get("NM_ACR_RUNTIME_ARN", "").strip()
    if acr_arn and _ARN_PATTERN.match(acr_arn):
        return acr_arn[:_MAX_IDENTITY_LEN]

    # 3. ECS Fargate — env var presence proves ECS; use hostname (container ID).
    #    No HTTP call to metadata endpoint (blocks import, SSRF risk).
    if os.environ.get("ECS_CONTAINER_METADATA_URI_V4"):
        return platform.node() or "unknown"

    # 4. Lambda — function name + execution environment
    lambda_fn = os.environ.get("AWS_LAMBDA_FUNCTION_NAME", "").strip()
    if lambda_fn:
        stream = os.environ.get("AWS_LAMBDA_LOG_STREAM_NAME", "").strip()
        return f"{lambda_fn}/{stream}" if stream else lambda_fn

    # 5. Dev desktop fallback — hostname is stable and meaningful
    return platform.node().split(".")[0] or "unknown"


def _detect_cloud_platform() -> str | None:
    """Detect cloud platform from environment signals.

    NOTE: 'aws_bedrock_agentcore' is a custom extension value following
    OTel {provider}_{service} naming convention. It is NOT in the current
    OTel cloud.platform enumeration (semconv v1.27.0). Update if an
    official value is adopted. See features/telemetry-identity-design.md.
    """
    if os.environ.get("NM_ACR_RUNTIME_ARN"):
        return "aws_bedrock_agentcore"
    if os.environ.get("ECS_CONTAINER_METADATA_URI_V4"):
        return "aws_ecs"
    if os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
        return "aws_lambda"
    return None


def _detect_cloud_region() -> str | None:
    """OTel ``cloud.region``: the region this PROCESS runs in, from the
    standard SDK variables (``AWS_DEFAULT_REGION``, then ``AWS_REGION``,
    which Lambda and ECS set). No API calls.

    This is deliberately NOT the graph's region (``graph._aws_region()``,
    which reads ``NEPTUNE_GRAPH_REGION`` first and never ``AWS_REGION``):
    a host in one region may use a graph in another, and the tag describes
    the host, as features/telemetry-identity-design.md specifies.
    """
    return (os.environ.get("AWS_DEFAULT_REGION")
            or os.environ.get("AWS_REGION")
            or None)


# Compute identity once at module load (thread-safe: immutable after init)
_INSTANCE_ID = _detect_instance_id()
_HOST_NAME = platform.node().split(".")[0] or "unknown"
_CLOUD_PLATFORM = _detect_cloud_platform()
_CLOUD_REGION = _detect_cloud_region()
_USER = os.environ.get(
    "NEPTUNE_MEMORY_USER_LOGIN", os.environ.get("USER", "unknown")
) or "unknown"

# Server version — cached at module load (same pattern as server.py)
# An installed package (wheel, non-editable) has no pyproject.toml of its
# own beside it, so the installed metadata answers; a pyproject.toml of
# another project there is ignored. The reader is shared with server.py.
from neptune_memory._identity import package_version as _package_version
_SERVICE_VERSION = _package_version()

# ── Reserved keys (module-level frozenset) ───────────────────────────────
#
# Protects structural record integrity — callers cannot override these
# via the properties dict. Includes dimensions, metrics, EMF metadata,
# session identity, and OTel resource identity fields.
_RESERVED_KEYS = frozenset({
    # EMF dimensions
    "Status", "Component", "Tool", "ErrorCategory",
    # EMF metrics
    "Duration", "Count",
    # EMF metadata + NM session identity
    "_aws", "graph_id", "session_id", "agent_iri",
    # OTel semantic conventions
    "gen_ai.tool.name", "mcp.method.name",
    "service.name", "service.version", "service.namespace",
    "service.instance.id",
    "host.name", "cloud.platform", "cloud.region",
    "neptune_memory.user", "process.pid",
    # Removed fields — always dropped
    "query_text",
})



# Module-level file descriptor for JSONL writer (long-lived server process)
_jsonl_fd: int | None = None
_jsonl_path_active: Path | None = None
_jsonl_lock = __import__("threading").Lock()  # FastMCP dispatches on thread pool
_rotation_counter: int = 0
_jsonl_warn_ts: float = 0.0  # rate-limit JSONL failure warnings (1/min)

# Set by mark_hook_process() at the top of each kiro hook. A hook's stderr is
# injected into the agent's model context, so in a hook process NOTHING emit()
# produces goes to stderr — including server-component records from server
# tools the hook calls in-process (steering, MCA).
_HOOK_PROCESS: bool = False
_symlink_escape_warned: bool = False

#: Set to "1" to keep the EMF line itself off stderr: the record still goes to
#: the JSONL sink (what the uploader reads), and the failure warnings still go
#: to stderr. Unset (the default) changes nothing. The backfill command sets it
#: (bin/neptune-memory-backfill), so an operator's terminal is not filled with
#: JSON records. Read on every emit, so a caller may set it late.
QUIET_STDERR_ENV = "NEPTUNE_MEMORY_TELEMETRY_QUIET"


def mark_hook_process() -> None:
    """Mark this process as a kiro hook: telemetry stays off stderr.

    Call once, from the hook script's __main__ entrypoint only (before any
    server tool runs) — never at import, or a test importing the hook would
    silence the whole test process. Process-wide and one-way by design.
    """
    global _HOOK_PROCESS
    _HOOK_PROCESS = True


# ── Error categorization ─────────────────────────────────────────────────

def categorize_error(exc: BaseException | None) -> str:
    """Map a Python exception to a bounded ErrorCategory enum value.

    Returns one of: graph_error, validation_error, auth_error,
    timeout_error, conflict_error, other, none.

 these are the ONLY values that appear in the
    ErrorCategory dimension. Raw exception class names go to the
    ErrorType property (high-cardinality, never a dimension).
    """
    if exc is None:
        return "none"

    cls_name = type(exc).__name__
    # Check module path for more precise matching
    mod = type(exc).__module__ or ""

    # Conflict — Neptune MVCC conflict
    if cls_name == "ConflictException":
        return "conflict_error"

    # botocore ClientError and subclasses — inspect error code.
    # Gate on response being a dict rather than checking cls_name,
    # so service-specific subclasses (e.g., ParamValidationError,
    # EndpointConnectionError with response) are also caught.
    _response = getattr(exc, "response", None)
    if isinstance(_response, dict):
        try:
            code = _response.get("Error", {}).get("Code", "")
            if code in (
                "ExpiredTokenException",
                "ExpiredToken",
                "InvalidIdentityToken",
                "AccessDeniedException",
                "UnrecognizedClientException",
            ):
                return "auth_error"
            if code == "ConflictException" or code == "ConcurrentModificationException":
                return "conflict_error"
            if code in ("ThrottlingException", "TooManyRequestsException"):
                return "timeout_error"
        except Exception:
            pass
        # unmatched ClientError codes default to "other", not
        # "graph_error". The decorator wraps entire tool calls which may
        # include S3, Bedrock, or STS calls — only Neptune-specific error
        # codes (already matched above) should be graph_error.
        return "other"

    # Auth errors
    if cls_name in (
        "NoCredentialsError",
        "PartialCredentialsError",
        "CredentialRetrievalError",
        "UnauthorizedSSOTokenError",
        "SSOTokenLoadError",
    ):
        return "auth_error"

    # Timeout errors — check TimeoutError BEFORE ConnectionError since
    # ConnectionError subtypes (ConnectionRefusedError, ConnectionResetError,
    # BrokenPipeError) are NOT timeouts and should be classified separately.
    if isinstance(exc, TimeoutError):
        return "timeout_error"
    if cls_name in ("ConnectTimeoutError", "ReadTimeoutError", "EndpointConnectionError"):
        return "timeout_error"

    # Connection errors — distinct from timeouts (refused, reset, broken pipe)
    if isinstance(exc, ConnectionError):
        return "other"

    # Socket-level timeouts
    try:
        import socket
        if isinstance(exc, socket.timeout):
            return "timeout_error"
    except ImportError:
        pass

    # Validation errors
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return "validation_error"

    # Graph errors (Neptune-specific non-client-error exceptions)
    if "neptune" in mod.lower() or "graph" in cls_name.lower():
        return "graph_error"

    return "other"


# ── EMF JSON formatting ──────────────────────────────────────────────────

def _build_emf_record(
    name: str,
    duration_ms: int,
    status: str,
    error_type: str | None = None,
    component: str = "server",
    dimensions: dict[str, str] | None = None,
    properties: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a CloudWatch EMF JSON record (~20 lines, hand-rolled).

    Structural fields → dimensions (auto-extracted to CloudWatch Metrics).
    Content fields → top-level properties (Logs Insights only).
    Metrics: Duration (Milliseconds), Count (Count)
    """
    now_ms = int(time.time() * 1000)

    # Clamp status to bounded vocabulary
    if status not in _VALID_STATUSES:
        status = "error"

    # Determine ErrorCategory from error_type or default to "none"
    error_category = "none"
    if status == "error" and error_type:
        # error_type at this point is already a category if coming from categorize_error
        # "none" is invalid when status=error — that's contradictory.
        if error_type in _VALID_ERROR_CATEGORIES and error_type != "none":
            error_category = error_type
        else:
            error_category = "other"
    elif status == "error":
        error_category = "other"

    # Clamp component
    if component not in _VALID_COMPONENTS:
        component = "server"

    # Build the dimension name list and values
    dim_names = ["Component", "Tool", "Status", "ErrorCategory"]

    record: dict[str, Any] = {
        # EMF metadata block
        "_aws": {
            "Timestamp": now_ms,
            "CloudWatchMetrics": [
                {
                    "Namespace": _NAMESPACE,
                    "Dimensions": [dim_names],
                    "Metrics": [
                        {"Name": "Duration", "Unit": "Milliseconds"},
                        {"Name": "Count", "Unit": "Count"},
                    ],
                }
            ],
        },
        # Dimension values (structural)
        "Component": component,
        "Tool": name,
        "Status": status,
        "ErrorCategory": error_category,
        # Metric values
        "Duration": duration_ms,
        "Count": 1,
    }

    # ── NM session identity ──────────────────────────────────────────
    record["graph_id"] = _graph_id_for_telemetry()

    # Session ID — lazy import to avoid circular dependency
    record["session_id"] = _current_session_id(hook=component == "hooks")

    record["agent_iri"] = os.environ.get("NEPTUNE_MEMORY_AGENT_IRI", "")

    # OTel convention properties
    record["gen_ai.tool.name"] = name
    record["mcp.method.name"] = "tools/call"

    # ── OTel Resource Identity (computed once at module load) ─────
    record["service.name"] = _SERVICE_NAME
    record["service.version"] = _SERVICE_VERSION
    record["service.namespace"] = record["graph_id"]  # graph_id IS the namespace
    record["service.instance.id"] = _INSTANCE_ID
    record["host.name"] = _HOST_NAME
    record["neptune_memory.user"] = _USER
    record["process.pid"] = os.getpid()
    if _CLOUD_PLATFORM:
        record["cloud.platform"] = _CLOUD_PLATFORM
    if _CLOUD_REGION:
        record["cloud.region"] = _CLOUD_REGION

    # Merge caller-supplied properties (content fields)
    # protect all structural keys — dimensions, metrics, EMF metadata,
    # and identity properties that the record builder sets.
    # _RESERVED_KEYS is a module-level frozenset (not re-allocated per call).
    if properties:
        for k, v in properties.items():
            if k in _RESERVED_KEYS:
                continue  # protect structural record integrity
            # Redact secrets FIRST, then truncate — a secret straddling the
            # truncation boundary would be split and leak a partial credential.
            if isinstance(v, str) and k == "error_message":
                v = _redact_telemetry_str(v)
            # Truncate string properties to _MAX_PROPERTY_LEN
            if isinstance(v, str) and len(v) > _MAX_PROPERTY_LEN:
                v = v[:_MAX_PROPERTY_LEN]
            # A short list of strings (e.g. injected ids as full IRIs) stays a
            # JSON array so it can be joined on; each item is length-bounded.
            elif (isinstance(v, list) and len(v) <= _MAX_LIST_ITEMS
                    and all(isinstance(x, str) for x in v)):
                v = [x[:_MAX_PROPERTY_LEN] for x in v]
            # bound non-string values — convert large dicts/lists
            # to truncated string repr to prevent exceeding CW 256KB event limit
            elif not isinstance(v, (str, int, float, bool, type(None))):
                v = str(v)[:_MAX_PROPERTY_LEN]
            record[k] = v

    # Merge caller-supplied dimensions (override only known dimension keys)
    #: validate overrides against bounded vocabularies
    if dimensions:
        for k, v in dimensions.items():
            if k == "Component" and v in _VALID_COMPONENTS:
                record[k] = v
            elif k == "Tool":
                record[k] = v  # Tool has ~52 values, not clamped
            elif k == "Status" and v in _VALID_STATUSES:
                record[k] = v
            elif k == "ErrorCategory" and v in _VALID_ERROR_CATEGORIES:
                record[k] = v
            # Invalid dimension values are silently dropped (soft-failure)

    return record


# ── JSONL file writer ─────────────────────────────────────────────────────

def _safe_component(value: str) -> str:
    """Sanitize a value for use as a single path component."""
    if not value or "/" in value or "\\" in value or ".." in value or value in (".", ".."):
        return "unknown"
    return value


# Cached telemetry dir (invalidated on date rollover)
_cached_telemetry_dir: Path | None = None
_cached_telemetry_date: str | None = None


def _telemetry_dir() -> Path:
    """Resolve telemetry directory: {base}/{graph}/{user}/{host}/{YYYY-MM-DD}/

    Cached per date to avoid redundant mkdir+chmod on every emit call.
    """
    global _cached_telemetry_dir, _cached_telemetry_date
    date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if _cached_telemetry_dir is not None and _cached_telemetry_date == date:
        # Re-run symlink containment check on every call, not just
        # cache misses. A parent dir symlinked mid-day would otherwise bypass
        # the guard until the next date rollover (TOCTOU window).
        try:
            _resolved = _cached_telemetry_dir.resolve(strict=True)
            _base = Path(os.environ.get(
                "NEPTUNE_MEMORY_TELEMETRY_DIR",
                str(Path.home() / ".local" / "share" / "neptune-memory" / "telemetry"),
            )).resolve(strict=True)
            _pfx = str(_base) + os.sep
            if not str(_resolved).startswith(_pfx) and _resolved != _base:
                _cached_telemetry_dir = None  # invalidate cache
                raise OSError("telemetry dir escapes allowed root (mid-day symlink swap)")
        except OSError as _oe:
            _cached_telemetry_dir = None
            # FileNotFoundError (dir deleted) should fall through
            # to recompute+mkdir, not re-raise and drop the telemetry record.
            if not isinstance(_oe, FileNotFoundError):
                raise
            # fall through to recompute path below
        except (ValueError, RuntimeError):
            pass  # resolve edge cases; trust the cache
        if _cached_telemetry_dir is not None:
            return _cached_telemetry_dir
        # else: cache was invalidated (FileNotFoundError) — fall through
        # to recompute + mkdir below

    base = Path(os.environ.get(
        "NEPTUNE_MEMORY_TELEMETRY_DIR",
        str(Path.home() / ".local" / "share" / "neptune-memory" / "telemetry"),
    ))
    graph = _safe_component(_graph_id_for_telemetry())
    user = _safe_component(
        os.environ.get("NEPTUNE_MEMORY_USER_LOGIN", os.environ.get("USER", "unknown"))
    )
    host = _safe_component(_HOST)
    d = base / graph / user / host / date

    # check base path for symlinks BEFORE mkdir to avoid creating
    # directories at attacker-controlled locations. The full resolved-path check
    # after mkdir catches the leaf, but mkdir(parents=True) follows symlinks in
    # intermediate components we create (graph/user/host/date subdirs).
    # Only check components between base and d — NOT ancestors of base itself,
    # which may legitimately be symlinks (e.g. /home on dev desktops).
    # The post-mkdir resolved-path containment check below is the actual
    # security gate for the full path.
    try:
        if base.exists():
            _check = d
            _base_str = str(base)
            while str(_check) != _base_str and _check != _check.parent:
                if _check.exists() and _check.is_symlink():
                    raise OSError(f"telemetry subdir is a symlink: {_check}")
                _check = _check.parent
    except OSError:
        raise
    except (ValueError, RuntimeError):
        pass

    d.mkdir(parents=True, exist_ok=True)

    # Guard against symlinked parent directories. O_NOFOLLOW on
    # the leaf file is insufficient — a symlinked parent redirects all writes.
    # Verify resolved path is still under the allowed root after mkdir.
    # On escape: raise OSError (caught by emit()'s soft-failure handler at
    # line ~505) so no data is written to the escaped path.
    try:
        resolved = d.resolve(strict=True)
        allowed_root = base.resolve(strict=True)
        _root_prefix = str(allowed_root) + os.sep
        if not str(resolved).startswith(_root_prefix) and resolved != allowed_root:
            # Fixed text, no paths: the symlink target is attacker-chosen and a
            # hook's stderr reaches the model context. Once per process: the
            # failure is not cached, so every emit() would re-detect it.
            global _symlink_escape_warned
            if not _symlink_escape_warned:
                _symlink_escape_warned = True
                sys.stderr.write("[telemetry] SECURITY: telemetry dir symlink "
                                 "escape detected, JSONL writes disabled\n")
            raise OSError("telemetry dir escapes allowed root")
    except OSError:
        raise  # re-raise our own OSError or resolve failures
    except (ValueError, RuntimeError):
        pass  # resolve edge cases; fall through to best-effort

    # Secure directories (0o700)
    for p in [base, base / graph, base / graph / user, base / graph / user / host, d]:
        try:
            os.chmod(str(p), 0o700)
        except OSError:
            pass
    _cached_telemetry_dir = d
    _cached_telemetry_date = date
    return d


def _file_session_or_unknown(cwd: str | None = None) -> str:
    """The state file's short id (never env), else 'unknown'."""
    try:
        from neptune_memory.session_identity import read_session_id
        return read_session_id(cwd) or "unknown"
    except Exception:  # noqa: BLE001 — telemetry never breaks the caller
        return "unknown"


def _hook_session_id() -> str:
    """The session for a hook's records, without having graph resolve one:
    graph's lookup builds a graph client, and the tool-call hooks run on
    every tool call. The session the hook pinned (session_identity), else the
    one graph already resolved in this process, else the run directory's
    state file: the project folder Claude Code's hook command passes
    (NEPTUNE_MEMORY_PROJECT_DIR; its process cwd follows a `cd` the agent
    ran), else the process cwd."""
    try:
        from neptune_memory import session_identity as _si
        sid = _si.pinned_session_id()
    except Exception:  # noqa: BLE001 — telemetry never breaks the caller
        return "unknown"
    if not sid:
        graph = sys.modules.get("neptune_memory.graph")
        cached = getattr(graph, "_session_id_cached", None) if graph else None
        sid = cached if isinstance(cached, str) else None
    if sid:
        return sid.rsplit("/", 1)[-1]
    return _file_session_or_unknown(os.environ.get("NEPTUNE_MEMORY_PROJECT_DIR") or None)


def _current_session_id(hook: bool = False) -> str:
    """The process's session as graph.py resolved it (pin, else the state
    file). A process graph.py says has no session (supervisor, worker-loop:
    T-UNIT-18) is 'unknown' -- never a state file it happens to sit next to
    (REVIEW minor: no AttributeError-as-control-flow). The file is read
    directly only when graph.py itself cannot be used. hook: a hook's record
    (component "hooks"), see _hook_session_id."""
    if hook:
        return _hook_session_id()
    try:
        from neptune_memory.graph import _get_session_id
    except Exception:  # noqa: BLE001 — telemetry never breaks the caller
        return _file_session_or_unknown()
    try:
        sid = _get_session_id()
    except Exception:  # noqa: BLE001
        return "unknown"
    return sid.rsplit("/", 1)[-1] if sid else "unknown"


def _session_filename(sid: str) -> str:
    """Filename: {session}.jsonl (or {session}.{n}.jsonl after rotation)."""
    if _rotation_counter > 0:
        return f"{sid}.{_rotation_counter}.jsonl"
    return f"{sid}.jsonl"


_HEX2_RE = re.compile(r"^[0-9a-f]{2}")
# (date dir, session id) -> validated bucket dir.  The cache is used only
# while a file is open (the per-write path check); every open of a new file
# (first write, rotation, session/date change, or reopen after the open file
# was deleted — st_nlink == 0) re-validates.
_bucket_cache_key: tuple | None = None
_bucket_cache_dir: Path | None = None


def _session_bucket(sid: str) -> str:
    """F6 bucket: hex[:2] of the session id after the ``s-`` prefix, else ``xx``."""
    tail = sid[2:] if sid.startswith("s-") else sid
    m = _HEX2_RE.match(tail.lower())
    return m.group(0) if m else "xx"


def _session_path(sid: str | None = None) -> Path:
    """Full JSONL path: {date_dir}/{bucket}/{session file} (F6).

    The bucket dir is created 0o700 and must not be a symlink and must
    resolve inside the date dir (same containment rule as _telemetry_dir).
    Validated (and recreated if missing) whenever no file is open, i.e.
    before every new open; writes to an already-open file reuse the cache.
    """
    global _bucket_cache_key, _bucket_cache_dir
    d = _telemetry_dir()
    if sid is None:
        sid = _current_session_id()
    key = (d, sid)
    if (_jsonl_fd is not None and key == _bucket_cache_key
            and _bucket_cache_dir is not None):
        return _bucket_cache_dir / _session_filename(sid)
    b = d / _session_bucket(sid)
    if b.is_symlink():
        raise OSError(f"telemetry bucket dir is a symlink: {b}")
    b.mkdir(mode=0o700, exist_ok=True)
    if b.resolve(strict=True).parent != d.resolve(strict=True):
        raise OSError("telemetry bucket dir escapes date dir")
    try:
        os.chmod(str(b), 0o700)  # mkdir mode is masked by umask
    except OSError:
        pass
    _bucket_cache_key, _bucket_cache_dir = key, b
    return b / _session_filename(sid)


def _write_jsonl(line: str, sid: str) -> None:
    """Append one line to the local JSONL file of session sid.

    Uses O_NOFOLLOW + fstat to prevent symlink-based exfiltration
    (design doc §12). File permissions 0o600.
    Rotation at 1 MB
    Thread-safe via _jsonl_lock (FastMCP dispatches on thread pool).
    """
    global _jsonl_fd, _jsonl_path_active
    with _jsonl_lock:
        # Detect date/dir change BEFORE computing path — reset rotation
        # counter first to avoid computing a stale path.
        _date_now = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if _cached_telemetry_date is not None and _cached_telemetry_date != _date_now:
            _close_jsonl()  # resets _rotation_counter

        path = _session_path(sid)

        # If path changed for other reasons (session change), close old handle
        if _jsonl_path_active is not None and _jsonl_path_active != path:
            _close_jsonl()  # resets _rotation_counter
            path = _session_path(sid)  # recompute with reset counter

        if _jsonl_fd is None:
            fd = os.open(
                str(path),
                os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
                0o600,
            )
            st = os.fstat(fd)
            if not stat_mod.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                os.close(fd)
                return
            _jsonl_fd = fd
            _jsonl_path_active = path

        # Use raw os.write() for atomic O_APPEND — Python's buffered write+flush
        # is two syscalls that can interleave with other processes.
        data = line.encode("utf-8") if isinstance(line, str) else line

        # Check size BEFORE write to enforce 1 file ≤ 1MB = 1 batch.
        # Checking after write allows the file to exceed 1MB by
        # one record, breaking the "one file = one PutLogEvents batch" invariant
        # and causing the uploader to split into multiple batches per file.
        try:
            st_open = os.fstat(_jsonl_fd)
            if st_open.st_nlink == 0:
                # File (or its bucket dir) was deleted while open: writes
                # would vanish. Rotate to a new file name (so the uploader's
                # per-path cursor cannot skip records); _session_path then
                # re-validates and recreates the bucket dir.
                _rotate_jsonl()
                path = _session_path(sid)
                fd = os.open(
                    str(path),
                    os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
                    0o600,
                )
                st = os.fstat(fd)
                if not stat_mod.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                    os.close(fd)
                    return
                _jsonl_fd = fd
                _jsonl_path_active = path
                st_open = st
            size = st_open.st_size
            if size + len(data) > _ROTATION_THRESHOLD:
                _rotate_jsonl()
                # Re-open a new file for this write
                path = _session_path(sid)
                fd = os.open(
                    str(path),
                    os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
                    0o600,
                )
                st = os.fstat(fd)
                if not stat_mod.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                    os.close(fd)
                    return
                _jsonl_fd = fd
                _jsonl_path_active = path
        except Exception:
            # Best effort: if the fd is still open, the write below goes to
            # it; if a reopen was refused (e.g. symlinked bucket), the record
            # is dropped — telemetry must never raise.
            pass

        # guard against _jsonl_fd=None (rotation succeeded but
        # reopen failed, or initial open failed).
        if _jsonl_fd is not None:
            os.write(_jsonl_fd, data)


def _rotate_jsonl() -> None:
    """Close current JSONL file for rotation (start fresh on next write).

    Does NOT rename the file — renaming breaks the uploader's cursor
    (keyed by absolute path). Instead, bumps a rotation counter so the
    next _session_filename() call produces a new path. The old file
    keeps its path and cursor entry intact.
    """
    global _jsonl_fd, _jsonl_path_active, _rotation_counter
    if _jsonl_fd is not None:
        os.close(_jsonl_fd)
        _jsonl_fd = None
        _jsonl_path_active = None
    _rotation_counter += 1


def _close_jsonl() -> None:
    """Close the JSONL file descriptor."""
    global _jsonl_fd, _jsonl_path_active, _rotation_counter
    if _jsonl_fd is not None:
        try:
            os.close(_jsonl_fd)
        except Exception:
            pass
        _jsonl_fd = None
        _jsonl_path_active = None
    # Reset rotation counter on close — prevents stale counter from
    # leaking across sessions or date rollovers.
    _rotation_counter = 0


# ── Public API ────────────────────────────────────────────────────────────

def emit(
    name: str,
    duration_ms: int,
    status: str,
    error_type: str | None = None,
    component: str = "server",
    dimensions: dict[str, str] | None = None,
    properties: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Emit one telemetry record to stderr + local JSONL.

    Hooks write the JSONL only: kiro-cli injects a hook's stderr into the
    model context, so for component="hooks", and for any record emitted in a
    process that called mark_hook_process(), neither the EMF line nor the
    failure warnings below go to stderr (only a fixed-text telemetry-dir
    SECURITY warning still does). A failed hook JSONL write therefore
    loses that record.

    This is the sole entry point for all telemetry. Every call is wrapped
    in try/except — telemetry MUST NEVER break tool execution.

    Args:
        name:        MCP tool name (e.g. "GraphSearch", "TaskCreate")
        duration_ms: Wall-clock execution time in milliseconds
        status:      "success" | "error" | "not_ready" | "timeout" (_VALID_STATUSES)
        error_type:  ErrorCategory value (from categorize_error) when status="error"
        component:   "server" | "supervisor" | "worker" | "hooks"
        dimensions:  Additional/override dimension values (bounded vocabulary only)
        properties:  Content fields (high-cardinality, Logs Insights only)

    Returns:
        The EMF record dict on success (useful for testing), None on failure.
    """
    # Hook records, and every record emitted inside a hook process, stay off
    # stderr (computed once; used by all three stderr writes below).
    _to_stderr = component != "hooks" and not _HOOK_PROCESS
    try:
        record = _build_emf_record(
            name=name,
            duration_ms=duration_ms,
            status=status,
            error_type=error_type,
            component=component,
            dimensions=dimensions,
            properties=properties,
        )

        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"),
                          default=str) + "\n"

        # Sink 1: stderr ( — never stdout). Skipped for hooks:
        # kiro-cli injects a userPromptSubmit hook's stderr into the model's
        # context as an "Output:" block, so an EMF line there costs context
        # every turn. Hooks rely on the JSONL sink (which the upload reads).
        # Also skipped when QUIET_STDERR_ENV is "1" (the EMF line only).
        if _to_stderr and os.environ.get(QUIET_STDERR_ENV) != "1":
            try:
                sys.stderr.write(line)
                sys.stderr.flush()
            except Exception:
                pass  # stderr broken — still try JSONL

        # Sink 2: local JSONL file (always)
        try:
            _write_jsonl(line, record["session_id"])
        except Exception as file_err:
            # Warn on stderr about file write failure, but do not propagate
            # rate-limit to 1 warning per minute on persistent failure
            global _jsonl_warn_ts
            _now = time.time()
            if _to_stderr and _now - _jsonl_warn_ts >= 60:
                _jsonl_warn_ts = _now
                try:
                    sys.stderr.write(
                        f"[telemetry] JSONL write failed: {file_err!r}\n"
                    )
                except Exception:
                    pass

        return record

    except Exception as outer_err:
        # Soft-failure: swallow all errors Not for hooks:
        # their stderr lands in the model context.
        try:
            if _to_stderr:
                sys.stderr.write(
                    f"[telemetry] emit() failed silently: {outer_err!r}\n"
                )
        except Exception:
            pass
        return None


def close() -> None:
    """Flush and close the JSONL writer. Call on process shutdown."""
    try:
        with _jsonl_lock:  # prevent concurrent close + emit
            _close_jsonl()
    except Exception:
        pass
