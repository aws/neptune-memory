# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Neptune Memory MCP Server — MCP tool definitions.

Infrastructure (Neptune client, JSON-LD, S3, embeddings, secrets) lives
in graph.py.  This module defines the FastMCP tools that agents call.
"""

import errno, hmac, json, logging, os, re, time, tempfile
from pathlib import Path
from typing import Literal, Optional, Union
import neptune_memory.telemetry as telemetry
from mcp.server.fastmcp import FastMCP
from neptune_memory.vocab import *  # noqa: F403 — namespace constants
from neptune_memory.episode_index.client import daemon_search as _daemon_search, normalize_daemon_results as _normalize_daemon, daemon_index
from neptune_memory.episodes import episode_write
from neptune_memory.graph import *  # noqa: F403 — graph infrastructure (public names)
# Explicit imports of underscore names used by tools and test harness
from neptune_memory.graph import (  # noqa: F401
    _JSONLD_CONTEXT, _echo_ops, _jsonld,
    _get_client, _raw_query, _query, _query_read, _query_write, _vlp_query_read,
    _now, _id, _iri, _resolve_id, _LOCAL_PREFIX_MAP,
    _issue_id, _position_id, _argument_id, _evidence_id,
    _episode_id, _decision_id, _procedure_id, _resource_id,
    _annotation_id, _concept_id, _deterministic_concept_id, _constraint_id, _scope_id, _task_id,
    _person_id, _agent_node_id, _org_id,
    _check_graph_versions, _gv_cache, _gv_cache_ts, _GV_TTL,
    _get_type_id_gen, _expand_term, _is_ref_prop,
    _validate_jsonld_doc, _store_jsonld, _validate_iri_for_cypher,
    _validate_edge, _store_edge, _remove_edge, GraphError, ConflictRetryExhausted,
    _sanitize_error, _credential_hint, _is_credential_retry_exhausted,
    _session_id_cached, _SESSION_UNRESOLVED, _agent_node_id_cached, _person_node_id_cached, _interaction_seq,
    _get_session_id, _ensure_session_node, _ensure_agent_node, _ensure_person_node, _next_interaction,
    _get_bedrock, _embed, _embed_node,
    _validate_status, _resolve_status, _set_status, _STATUS_MAP,
    _get_secrets_scanner, _redact_secrets,
    _task_label_match, _get_task_type_labels,
    _s3_client, _get_s3v, _s3v_bucket_name, _s3v_ensure_index,
    _s3v_put, _s3v_search, _tier_to_s3,
    _generate_abstract,
    _display_name_coalesce,
    _compact_iri, _describe, _describe_batch,
    _new_interaction_id,
    _fetch_content, _upload_resource_to_s3, _upload_resource_from_file,
    _upload_resource_from_s3, _read_prefix, _MAX_FETCH_BYTES,
    _MAX_CONTENT_BODY_BYTES, _MAX_REFERENCES, _embed_resource, _extract_pdf_text,
    CypherBatch,
    _store_jsonld_deferred, _store_edge_deferred,
    _set_status_deferred, _create_interaction_deferred,
    _create_task_deferred, write_task_dag_atomic,
    _timing,
)
# Backfill v2 test seam (fault points; a no-op unless NM_FAULT_AT
# names the point on a local graph): the v2 planner's crash before its batch.
from neptune_memory.backfill.faults import fault_point as _bf2_fault_point

# ---------------------------------------------------------------------------
# MCP Server
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)

def _load_instructions():
    """The MCP instructions: neptune_memory/MCP_API_GUIDE.md.

    The guide is package data (pyproject.toml [tool.setuptools.package-data]),
    so a wheel or non-editable install carries it. It is read through
    importlib.resources rather than a path beside the checkout, which an
    installed package does not have.
    """
    from importlib.resources import files
    return files("neptune_memory").joinpath("MCP_API_GUIDE.md").read_text(encoding="utf-8")

mcp = FastMCP("neptune-memory", instructions=_load_instructions())

# Scheduling policy constants
MAX_CASCADE_DEPTH = 25       # max transitive hops for TaskCancel cascade and TaskAwait traversal
                             # _expand_frontier uses 1-hop (direct dependents only) — unaffected
_AWAIT_BACKOFF = (2, 2, 5, 5, 10, 10, 30, 30, 60)  # poll backoff schedule (seconds), cap at 60s
MAX_SCOPE_DEPTH = 10         # max hierarchy depth for scope_walk / org traversal

# GraphSearch keyword path: per-(word, label) row cap.
# Higher = better recall at the cost of more Cypher queries and rows to rank.
# With 5 words × 13 search_targets = 65 queries, each returning up to this
# many rows. The scope/tag/time push-down ensures LIMIT applies to filtered results.
_KW_PER_QUERY_LIMIT = 20

def _validate_graph_id_env():
    """F7: refuse to start on a malformed NEPTUNE_GRAPH_ID.

    The raw (unstripped) value must fullmatch ``telemetry.GRAPH_ID_RE``
    (the single graph-id rule).  A value such as
    ``'g-x NEPTUNE_MEMORY_AWS_PROFILE=y '`` (seen 2026-10-05) makes every
    call fail, so fail fast with the offending value named.
    """
    from neptune_memory.telemetry import GRAPH_ID_RE, GRAPH_ID_RULE
    raw = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not GRAPH_ID_RE.fullmatch(raw):
        raise RuntimeError(
            f"Invalid NEPTUNE_GRAPH_ID {raw!r}: allowed {GRAPH_ID_RULE} "
            "(no spaces or KEY=VALUE text). Fix NEPTUNE_GRAPH_ID in the agent "
            "config env block or the cron line that launched this process."
        )


# Credential validation — called by startup hook, not at import time
def _startup_credential_check():
    """Validate credentials before serving tools. Call from __main__, not import."""
    from neptune_memory import plugins
    from neptune_memory.graph import _validate_credentials
    # Edition first (design 5.4): the internal edition without its companion
    # refuses to start here, with a clear error, rather than inside the first
    # credential error handler. EditionLoadError is a RuntimeError, which
    # bin/mcp-server prints before it exits 1.
    plugins.startup_check()
    graph_id = os.environ.get("NEPTUNE_GRAPH_ID", "").strip()
    if not graph_id:
        raise RuntimeError(
            "NEPTUNE_GRAPH_ID not set. kiro-cli >=2.26 requires this in the agent "
            "config env block — run bin/setup to configure. "
            "For local development: NEPTUNE_GRAPH_ID=local"
        )
    _validate_graph_id_env()
    if graph_id != "local":
        _validate_credentials()


def _no_state_file(sdir, sfile) -> bool:
    """True only when the run directory truly has no session file.

    A file that exists but is rejected (malformed, unsafe mode or owner, a
    symlinked state directory) must still fail closed with "run bin/setup":
    a host-derived session never papers over a tampered or broken state file.
    ``lexists`` so a dangling symlink counts as present.
    """
    if sdir is None or sfile is None:
        return False
    return not os.path.islink(sdir) and not os.path.lexists(sfile)


def _host_session():
    """The edition's host thread for this process, or None.

    A malformed answer or an exception is logged and treated as no host
    thread, so the server then fails with "run bin/setup" rather than
    pinning a session nobody named.
    """
    from neptune_memory import plugins
    log = logging.getLogger("neptune_memory")
    try:
        host = plugins.edition_context().host_session()
    except Exception as exc:  # noqa: BLE001 - never a startup crash here
        log.warning("host session lookup failed: %s: %s",
                    type(exc).__name__, exc)
        return None
    problems = plugins.validate_host_session(host)
    if problems:
        log.warning("ignoring host session answer: %s", "; ".join(problems))
        return None
    return host


def _startup_session_check():
    """Establish this process's session before serving tools (USI design 4b, 2c).

    1. The run directory's state file, which every launcher and bin/setup
       writes. A file that is present but rejected fails at 3,
       never falls through to 2.
    2. Else, for a server a host attached without writing a state file, the
       session derived from the host thread the edition names
       (:meth:`neptune_memory.plugins.EditionContext.host_session`; the
       public edition names none). The derived id is the one capture uses
       for the same thread. It is pinned (``graph.pin_session_id``, the
       channel capture and the stop hook already use), so the graph,
       episodes, telemetry and audit see it, and no file is written.
    3. Else the launcher contract was not met: fail loudly, as a missing
       NEPTUNE_GRAPH_ID does ("run bin/setup").
    """
    from neptune_memory.session_identity import (
        derive_session_id, read_session_id, require_session_id,
        session_file, state_dir, SessionContractViolation)
    if read_session_id() is None and _no_state_file(state_dir(), session_file()):
        host = _host_session()
        if host is not None:
            host_session = derive_session_id(host["key"])
            import neptune_memory.graph as _graph
            _graph.pin_session_id(host_session)
            log = logging.getLogger("neptune_memory")
            if host.get("warning"):
                log.warning("session %s derived from host thread %s (%s): %s",
                            host_session, host["key"], host["source"],
                            host["warning"])
            else:
                log.info("session %s derived from host thread %s (%s)",
                         host_session, host["key"], host["source"])
            return
    try:
        require_session_id(component="server")
    except SessionContractViolation as e:
        raise RuntimeError(str(e)) from None

import functools, sys, time as _time, traceback
from neptune_memory.audit import audit_write
from neptune_memory.versioned_entity import (
    VersionSwapRequest,
    MetadataUpdateRequest,
    VersionConflict,
    VersionedEntityError,
    _read_versioned_state,
    _status_short,
    _version_number,
    _version_swap,
    _metadata_update,
)

# Version-node ids the engine owns: {procedure|resource|constraint|decision}/<id>/v/<n>
# (relative or under any @base). CreateEntity refuses them (rev-9 review item 9).
import re as _vid_re  # noqa: E402
_VERSION_ID_RE = _vid_re.compile(r"(?:^|/)(?:procedure|resource|constraint|decision)/[^/]+/v/\d+$")


def _with_current_version(fn):
    """Create tools: add ``current_version`` to a successful response so the
    first *Update can pass it without a separate read (rev-9 review item 6)."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        out = fn(*args, **kwargs)
        try:
            d = json.loads(out)
        except (TypeError, ValueError):
            return out
        if not isinstance(d, dict) or "error" in d:
            return out
        eid = d.get("id") or d.get("@id")
        if not isinstance(eid, str):
            return out
        # The create has COMMITTED. A failed follow-up read must not turn it
        # into an error response (the caller would retry and duplicate it);
        # it only omits current_version, which the read tools also return.
        try:
            row = [{"id": _resolve_id(eid)}]
            _annotate_current_version(row)
        except Exception:  # noqa: BLE001 — never mask a committed create
            return out
        if "current_version" not in row[0]:
            return out
        d["current_version"] = row[0]["current_version"]
        ctx = d.get("@context")
        if isinstance(ctx, dict) and "current_version" not in ctx:
            ctx["current_version"] = _JSONLD_CONTEXT["current_version"]
        return json.dumps(d)
    return wrapper


def _conflict_current_version(fn, args, kwargs):
    """On a version_conflict, re-read the entity's current_version so the
    caller can re-read/merge and retry without a second round-trip (rev-9
    review item 6). The entity is the tool's first ``*_id`` parameter.
    Best-effort: any failure omits the field rather than masking the error."""
    try:
        import inspect
        bound = inspect.signature(fn).bind_partial(*args, **kwargs)
        name = next(iter(inspect.signature(fn).parameters))
        eid = bound.arguments.get(name) if name.endswith("_id") else None
        if not isinstance(eid, str) or not eid:
            return None
        row = [{"id": _resolve_id(eid)}]
        _annotate_current_version(row)
        return row[0].get("current_version")
    except Exception:  # noqa: BLE001 — never mask the original error
        return None


def _handle_graph_errors(fn):
    """Decorator: catch GraphError from graph write ops, return JSON error to MCP client."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except GraphError as e:
            traceback.print_exc(file=sys.stderr)
            echo = kwargs.get("echo", False)
            ops = list(_echo_ops)
            _echo_ops.clear()
            result = {"error": _sanitize_error(str(e))}
            if str(e).startswith("version_conflict: "):
                cv_now = _conflict_current_version(fn, args, kwargs)
                if cv_now is not None:
                    result["current_version"] = cv_now
            if echo and ops:
                result["committed_ops"] = ops[:-1]
                result["failed_op"] = ops[-1]
            return json.dumps(result)
        except Exception:
            _echo_ops.clear()
            raise
    wrapper._is_graph_tool = True  # marker for _telemetry error classification
    return wrapper


def _audited(fn):
    """Decorator: log mutating tool calls to local audit log."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        req = {k: v for k, v in kwargs.items() if k not in ("echo", "validate")}
        t0 = _time.time()
        try:
            result = fn(*args, **kwargs)
            dur_ms = int((_time.time() - t0) * 1000)
            try:
                res = json.loads(result) if isinstance(result, str) else result
            except (json.JSONDecodeError, TypeError):
                res = {"raw": str(result)[:500]}
            audit_write(fn.__name__, req, res, dur_ms=dur_ms)
            return result
        except Exception as e:
            dur_ms = int((_time.time() - t0) * 1000)
            audit_write(fn.__name__, req, None, err=str(e), dur_ms=dur_ms)
            raise
    return wrapper


# ── Telemetry decorator ──────────────────────────────────────────────────
# Design doc: features/telemetry-design.md §"Integration Point 1"
# Constraints: stderr, soft-failure,
#   structural dimensions, content properties,
#   no CloudWatch client, no EMF library

# Cached server version — resolved once at import, included in every EMF record.
# Call-site line numbers are meaningless without knowing the code version.
# _identity.package_version reads pyproject.toml only when it names this
# project, else the installed metadata (shared with telemetry.py).
from neptune_memory._identity import package_version as _package_version
_SERVER_VERSION = _package_version()
# MCP initialize sends the low-level server's version as serverInfo.version.
# FastMCP takes no version argument and leaves it None (checked 1.3.0 and
# 1.30.0), so the initialize reply would carry the mcp library's own version
# instead. lowlevel Server.version exists from mcp 1.2.0, and its
# create_initialization_options falls back to the mcp version when unset;
# recheck both on an mcp bump.
mcp._mcp_server.version = _SERVER_VERSION

# Map tool names → entity type for content property enrichment.
# Includes all tools that operate on a single well-known entity type

# Thread-local re-entrancy depth counter.
# Only the outermost @_telemetry-decorated tool in a call chain emits.
import threading as _threading
_telemetry_depth = _threading.local()

# Map tool names → entity type for content property enrichment.
# (e.g., EpisodeCreate → Episode, TaskCreate → Task).
# Excludes: meta tools without entity semantics (ServerVersion, ConsultExpert,
# MCACritique), tools with custom enrichment (GraphSearch has
# result_count), and flexible-entity tools that can target any type
# (CreateEntity, GraphQuery). When adding a new tool, add it here if it
# operates on a single well-known entity type.
_ENTITY_TOOLS = {
    "IBISCreateIssue": "Issue", "IBISAddPosition": "Position",
    "IBISAddArgument": "Argument", "IBISAddEvidence": "Evidence",
    "IBISResolveIssue": "Issue", "IBISGetIssue": "Issue",
    "IBISListIssues": "Issue", "IBISTraceIssues": "Issue",
    "ConstraintAdd": "Constraint", "ConstraintList": "Constraint",
    "ScopeCreate": "Scope", "ScopeAddChild": "Scope",
    "ScopeRemoveChild": "Scope", "ScopeAddMember": "Scope",
    "ScopeRemoveMember": "Scope", "ScopeList": "Scope",
    "ScopeGetIssues": "Scope",
    "ActorCreate": "Actor", "ActorAddMember": "Actor",
    "ActorRemoveMember": "Actor", "ActorAddChild": "Actor",
    "ActorRemoveChild": "Actor",
    "FocusGet": "Focus",
    "TaskCreate": "Task", "TaskUpdate": "Task",
    "TaskList": "Task", "TaskGet": "Task",
    "Submit": "Task", "Claim": "Task",
    "TaskAwait": "Task", "TaskCancel": "Task",
    "EpisodeCreate": "Episode",
    "DecisionRecord": "Decision", "DecisionCreate": "Decision",
    "DecisionUpdate": "Decision",
    "ProcedureCreate": "Procedure", "ProcedureGet": "Procedure",
    "ProcedureUpdate": "Procedure", "ProcedureRun": "Procedure",
    "ResourceCreate": "Resource", "ResourceUpdate": "Resource",
    "ResourceGet": "Resource",
    "SteeringRuleCreate": "Resource",
    "AnnotationCreate": "Annotation",
    "TagCreate": "Tag", "TagSearch": "Tag",
}


def _categorize_error(exc):
    """Map exception to bounded ErrorCategory using telemetry module."""
    return telemetry.categorize_error(exc)


def _count_results(result):
    """Extract result_count from a GraphSearch response string."""
    try:
        data = json.loads(result) if isinstance(result, str) else result
        if isinstance(data, dict):
            # GraphSearch returns results as a list, or total_available count
            if "total_available" in data:
                return data["total_available"]
            if "results" in data and isinstance(data["results"], list):
                return len(data["results"])
        if isinstance(data, list):
            return len(data)
    except (json.JSONDecodeError, TypeError, KeyError):
        pass
    return 0


def _infer_entity_type(name):
    """Return the entity type for a tool name, or empty string."""
    return _ENTITY_TOOLS.get(name, "")


# Module-level lazy cache for graph timing functions (avoids per-call import).
# Resolves once on first use; handles circular import by deferring until
# graph.py is fully loaded. Standard Python pattern per PEP 3104/LEGB.
_timing_fns: tuple | None = None

def _get_timing_fns():
    """Return (_reset_timing, _drain_timing) or (None, None) on import failure."""
    global _timing_fns
    if _timing_fns is None:
        try:
            from neptune_memory.graph import _reset_timing, _drain_timing
            _timing_fns = (_reset_timing, _drain_timing)
        except Exception:
            _timing_fns = (None, None)
    return _timing_fns


def _sanitize_error_for_telemetry(msg: str) -> str:
    """Strip engine content (openCypher statements, bound params, row values)
    from error messages before writing to telemetry.

    Rds-Log-Engine-Content: Neptune exceptions echo the failing
    query text and bound parameter values. These must not reach the host-side
    telemetry sink. Keep only the exception class name and first sentence/line.
    """
    # Take first line only (statement text is usually on subsequent lines)
    first_line = msg.split("\n")[0].strip()
    # Truncate at first occurrence of patterns that signal query text
    for marker in ("MATCH ", "MERGE ", "CREATE ", "DELETE ", "SET ", "RETURN ",
                   "WITH ", "UNWIND ", "OPTIONAL ", "{id:", "{`"):
        idx = first_line.find(marker)
        if idx > 0:
            first_line = first_line[:idx].rstrip(" :;-")
            break
    return first_line[:256]


# ── F1: status classification of tool responses ──
import inspect  # noqa: E402
import re as _tel_re  # noqa: E402
# F1: a code is snake_case with >=1 underscore, followed by end, ':' or
# whitespace; or the whole message is one lowercase word.
_ERROR_CODE_RE = _tel_re.compile(r"^([a-z]+(?:_[a-z]+)+)(?=$|:)")
_ERROR_WORD_RE = _tel_re.compile(r"[a-z]+")
_AWAIT_TOOLS = frozenset({"TaskAwait", "Submit"})


def _classify_tool_result(name, parsed):
    """Map a tool response to (Status, extra_props) per DESIGN F1.

    - Claim deps_unsatisfied → not_ready
    - Claim already_claimed  → success, outcome=already_claimed
    - Claim/Submit not_ready (task not backlog) → error, error_type=task_not_backlog
    - TaskAwait/Submit top-level status == "timeout" → timeout
    - any other {"error": ...} → error, error_type = leading snake_case code
      (``[a-z]+(_[a-z]+)+`` then end/':'/whitespace) or a message that is a
      single lowercase word; else "structured_error"
    """
    if not isinstance(parsed, dict):
        return "success", {}
    if "error" not in parsed:
        if name in _AWAIT_TOOLS and parsed.get("status") == "timeout":
            return "timeout", {}
        if name == "SteeringFeedback":
            # Fleet-level steering signal quality (Logs Insights). The graph
            # annotation stays the per-rule record; this is the aggregate.
            # signal is a 4-value vocabulary; target is a property, never a
            # dimension (unbounded cardinality).
            extra = {}
            if isinstance(parsed.get("signal"), str):
                extra["steering_signal"] = parsed["signal"]
            if isinstance(parsed.get("target"), str):
                # Full IRI: local names alias across merged graphs.
                extra["steering_target"] = parsed["target"]
            return "success", extra
        if name == "MeaCulpa":
            # The reported severity term only: no body text, ids or scope.
            if isinstance(parsed.get("severity"), str):
                return "success", {"meaculpa_severity": parsed["severity"]}
        return "success", {}
    code = parsed.get("error")
    code_s = code if isinstance(code, str) else ""
    if name == "Claim":
        if code_s == "deps_unsatisfied":
            return "not_ready", {"outcome": "deps_unsatisfied"}
        if code_s == "already_claimed":
            return "success", {"outcome": "already_claimed"}
    m = _ERROR_CODE_RE.match(code_s)
    if m:
        etype = m.group(1)
    elif _ERROR_WORD_RE.fullmatch(code_s):
        etype = code_s
    else:
        etype = "structured_error"
    if etype == "not_ready" and name in ("Claim", "Submit"):
        etype = "task_not_backlog"
    return "error", {"error_type": etype}


# ── F2: task_id on task tools ──
_TASK_ID_TOOLS = frozenset({"TaskAwait", "TaskGet", "Claim", "Submit",
                            "TaskUpdate", "TaskCancel", "TaskCreate"})


# 8 hex (random TaskCreate ids) or 12 hex (deterministic planner/run ids,
# backfill v2). Nothing in between: a 9-11
# hex tail is not a task id.
_BARE_TASK_ID_RE = _tel_re.compile(r"T-[0-9a-f]{8}(?:[0-9a-f]{4})?")


def _bare_task_id(value):
    """Bare T-xxxxxxxx[xxxx] tail of a task id/IRI; None for anything else."""
    # Syntactic only (no endpoint lookup, so test-order or config state
    # cannot change it): the forms _resolve_id accepts for a task — bare
    # "T-…", "task/T-…", or an http(s) IRI ending in "/task/T-…".
    if not isinstance(value, str) or not value:
        return None
    if _BARE_TASK_ID_RE.fullmatch(value):
        return value
    if value.startswith("task/") and _BARE_TASK_ID_RE.fullmatch(value[5:]):
        return value[5:]
    if value.startswith(("https://", "http://")):
        _head, sep, tail = value.rpartition("/task/")
        if sep and _BARE_TASK_ID_RE.fullmatch(tail):
            return tail
    return None


def _extract_task_id(fn, args, kwargs, name, parsed):
    """Bare T-xxxxxxxx[xxxx] for a task tool call, or None.

    TaskCreate: the created id from the response.  Others: the bound
    ``task_id`` argument (positional or keyword).
    """
    if name == "TaskCreate":
        if isinstance(parsed, dict):
            return _bare_task_id(parsed.get("id"))
        return None
    try:
        bound = inspect.signature(fn).bind_partial(*args, **kwargs)
    except (TypeError, ValueError):
        return None
    return _bare_task_id(bound.arguments.get("task_id"))


def _add_task_id(props, fn, args, kwargs, name, parsed):
    """Set props["task_id"] for task tools; never raises."""
    if name not in _TASK_ID_TOOLS:
        return
    try:
        tid = _extract_task_id(fn, args, kwargs, name, parsed)
        if tid:
            props["task_id"] = tid
    except Exception:
        pass


def _telemetry(fn):
    """Emit EMF telemetry for every MCP tool call (reads + writes).

    Wraps alongside _audited — placed between @mcp.tool() and @_audited.
    On success: emits status=success with optional enrichment properties.
    On error: emits status=error with error_category + error_message, then re-raises.
Telemetry failures NEVER propagate to the caller.

    Re-entrancy guard: only the outermost tool in a nested
    call chain emits. Inner calls (e.g., Claim→TaskGet, ProcedureRun→ScopeCreate)
    are suppressed to avoid inflating invocation counts and misattributing timing.
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        # Re-entrancy guard: track call depth per thread
        _depth = getattr(_telemetry_depth, 'value', 0)
        _telemetry_depth.value = _depth + 1
        _is_outermost = (_depth == 0)

        t0 = _time.time()
        name = fn.__name__
        # Get timing functions from module-level lazy cache
        _reset_timing, _drain_timing = _get_timing_fns()
        if _reset_timing and _is_outermost:
            try:
                _reset_timing()
            except Exception:
                _drain_timing = None  # push failed, don't pop
        try:
            result = fn(*args, **kwargs)
            if not _is_outermost:
                return result  # skip emit for nested calls
            dur_ms = int((_time.time() - t0) * 1000)
            # Build enrichment properties (content fields)
            props = {}
            # Sub-duration breakdown from graph.py
            if _drain_timing:
                try:
                    props.update(_drain_timing())
                except Exception:
                    pass
            # response_size: byte count (proxy for token burn, ~bytes/4)
            if isinstance(result, str):
                props["response_size"] = len(result.encode("utf-8"))
            if name == "GraphSearch":
                props["result_count"] = _count_results(result)
            elif name in _ENTITY_TOOLS:
                props["entity_type"] = _infer_entity_type(name)
            # Detect error responses (dict with "error" key) from _handle_graph_errors
            # and validation error paths. _handle_graph_errors wraps the function
            # with @functools.wraps, so we can detect it by checking __wrapped__.
            # Graph-error tools have decorator stack: _telemetry → _audited → _handle_graph_errors → fn
            # so fn.__wrapped__ (from _audited) exists, and fn.__wrapped__.__wrapped__ exists.
            status = "success"
            error_cat = None
            parsed = None
            try:
                parsed = json.loads(result) if isinstance(result, str) else result
                status, cls_props = _classify_tool_result(name, parsed)
                props.update(cls_props)
                if status == "error":
                    # Default first: a failure below must not leave an error
                    # record without a category.
                    error_cat = "validation_error"
                    # strip engine content (openCypher statements, bound
                    # params, row values) from error_message. Keep only the first
                    # sentence or first line — never the full exception string.
                    err_msg = str(parsed["error"])
                    props["error_message"] = _sanitize_error_for_telemetry(err_msg)
                    # _handle_graph_errors catches GraphError and
                    # returns {"error": ...}. Distinguish from validation errors
                    # by checking for graph-engine markers in the message.
                    # Validation errors use plain messages ("Unknown kind", etc.)
                    # while graph errors echo Neptune exceptions.
                    is_graph_tool = getattr(fn, "_is_graph_tool", False)
                    _graph_markers = ("GraphError", "ConflictException", "CONCURRENT_MODIFICATION",
                                      "neptune", "openCypher", "query execution")
                    _looks_like_graph = any(m in err_msg for m in _graph_markers)
                    error_cat = "graph_error" if (is_graph_tool and _looks_like_graph) else "validation_error"
            except (json.JSONDecodeError, TypeError):
                pass
            except Exception:
                pass  # classification must never break the tool
            # F2: task_id on task tools (bare T-xxxxxxxx form)
            _add_task_id(props, fn, args, kwargs, name, parsed)
            try:
                # Call-site attribution (0.6µs) + server version
                props["server_version"] = _SERVER_VERSION
                try:
                    _caller = sys._getframe(2)
                    props["caller_file"] = os.path.basename(_caller.f_code.co_filename)
                    props["caller_func"] = _caller.f_code.co_name
                    props["caller_line"] = _caller.f_lineno
                except (ValueError, AttributeError):
                    pass
                telemetry.emit(name, dur_ms, status, error_cat, properties=props)
            except Exception:
                pass  # never break tool execution
            return result
        except Exception as e:
            if not _is_outermost:
                raise  # skip emit for nested calls
            dur_ms = int((_time.time() - t0) * 1000)
            props = {"error_message": _sanitize_error_for_telemetry(str(e)),
                     "error_type": type(e).__name__}
            # Drain sub-duration timing on error path too
            if _drain_timing:
                try:
                    props.update(_drain_timing())
                except Exception:
                    pass
            if name in _ENTITY_TOOLS:
                props["entity_type"] = _infer_entity_type(name)
            _add_task_id(props, fn, args, kwargs, name, None)
            try:
                # Call-site attribution (0.6µs) + server version
                props["server_version"] = _SERVER_VERSION
                try:
                    _caller = sys._getframe(2)
                    props["caller_file"] = os.path.basename(_caller.f_code.co_filename)
                    props["caller_func"] = _caller.f_code.co_name
                    props["caller_line"] = _caller.f_lineno
                except (ValueError, AttributeError):
                    pass
                telemetry.emit(name, dur_ms, "error",
                               _categorize_error(e), properties=props)
            except Exception:
                pass  # never break tool execution
            raise
        finally:
            _telemetry_depth.value = getattr(_telemetry_depth, 'value', 1) - 1
    return wrapper



def _embed_failure_fields(e: Exception) -> dict:
    """Response fields for a post-commit embedding failure.

    The write already committed, so this is never raised. The graph layer
    has already refreshed credentials and retried once; if it still failed
    on credentials, surface the refresh hint so the agent follows the
    credential path (re-vend / re-auth) instead of seeing a generic warning.
    """
    if _is_credential_retry_exhausted(e):
        # The graph layer already computed the hint into its terminal error
        # ("...\nRun:\n  <hint>"); reuse it rather than re-running the
        # edition's hint probes (they may read host session files) a second
        # time.
        msg = str(e)
        hint = msg.split("\nRun:\n", 1)[1].strip() if "\nRun:\n" in msg else _credential_hint()
        return {"warning": "embedding_failed: credentials", "credential_hint": hint}
    return {"warning": "embedding_failed"}

_CODE_IDENTITY = None


def _code_identity() -> dict:
    """Source identity of this install, resolved once per process (see _identity)."""
    global _CODE_IDENTITY
    if _CODE_IDENTITY is None:
        from neptune_memory import _identity
        try:
            _CODE_IDENTITY = _identity.resolve()
        except Exception as e:  # never fail ServerVersion over identity
            _CODE_IDENTITY = {"source": "unknown", "commit": None,
                              "tree": None, "reason": type(e).__name__}
    return _CODE_IDENTITY


@mcp.tool()
@_telemetry
def ServerVersion() -> str:
    """Return the NeptuneMemory MCP server version and code identity.

    Reports the package version: from pyproject.toml when it sits beside the
    package and names neptune-memory (a checkout or export), else from the
    installed distribution metadata (a wheel install).
    Use to verify server compatibility before relying on specific features.
    No arguments, no graph interaction, no side effects.

    ``identity`` names the code this process runs: the commit SHA of a
    git checkout, else the build stamp of an export or wheel, else the git
    tree id of the installed package files, per the
    ``NEPTUNE_MEMORY_IDENTITY_SOURCE`` parameter (auto | sha | build-stamp |
    tree-hash). ``package_tree`` is always that installed-files tree id.
    ``source: "unknown"`` carries a reason. The internal edition adds
    ``upstream_commit``, its vendored core (null with ``upstream_reason``
    when missing). Computed once per process, so it describes the code
    loaded at start.
    """
    # Prefer pyproject.toml (always current in source tree and deployed
    # copies) when it names this project; else the installed metadata.
    v = _package_version()
    # session_id: this server's own session, ``s-`` plus hex, or null. The id
    # a host pinned at startup, else the run directory's session file (the one
    # the launcher or the KiroCrew shim wrote). A KiroCrew chat passes it to
    # ``neptune-memory-backfill <verb> --session``, because the chat's shell
    # does not run in the server's run directory. Read-only: the file read
    # never creates anything and no graph call is made.
    from neptune_memory import session_identity as _si
    try:
        sid = _si.pinned_session_id() or _si.read_session_id()
    except Exception:  # noqa: BLE001 — a version check never fails on the session read
        sid = None
    return json.dumps({"server": "neptune-memory", "version": v,
                       "identity": _code_identity(), "session_id": sid})


# ── IBIS scope placement ──
#
# Folder model: a node goes where it naturally lives; anything else is explicit.
#   explicit  - the caller's scope_id (str or list) is the whole scope set
#   inherited - a node hanging off an anchor (Position -> Issue, Argument ->
#               Position/Argument, Evidence -> Argument, sub-Issue -> parent,
#               Decision -> rationale Issue) takes ALL the anchor's scopes
#   current   - a root node, or an anchor that has no scope, goes into the
#               caller's active scope (run_scope.resolve_scope_id(cwd))
# With none of these the tool writes nothing and returns scope_required.
# Scopes are isPartOf targets carrying a scope-kind label: isPartOf also points
# at Sessions, parent Tasks and Episodes, which are never copied.

_SCOPE_REQUIRED_MSG = (
    "No scope for this node: pass scope_id (a scope id or a list), give it an "
    "anchor that is in a scope, or set the agent's active scope "
    "(tmux-agent-scope LABEL --scope S-...).")

_SCOPE_RESULT_CONTEXT = {
    "scope_ids": {"@id": DCTERMS_IS_PART_OF, "@type": "@id"},
    "scope_source": f"{MEMORY}scope_source",
}


def _scope_set(node_iri: str) -> list[str]:
    """Scopes of a node: isPartOf targets with a scope-kind label only."""
    rows = _query_read(
        f"MATCH (n {{id: $id}})-[:`{DCTERMS_IS_PART_OF}`]->(s) "
        f"WHERE any(l IN labels(s) WHERE l IN $labels) "
        f"RETURN DISTINCT s.id AS sid",
        {"id": node_iri, "labels": list(SCOPE_KIND_LABELS.values())}) or []
    return sorted(r["sid"] for r in rows if r.get("sid"))


def _scope_set_many(node_iris: list[str]) -> list[str]:
    """Union of the scopes of several anchors."""
    out: set[str] = set()
    for n in node_iris:
        out.update(_scope_set(n))
    return sorted(out)


def _explicit_scope_iris(scope_id) -> tuple[list[str], Optional[dict]]:
    """Resolve and check an explicit scope_id (str or list). Returns
    (iris, None) or ([], error_dict). Every id must name a scope node."""
    raw = [scope_id] if isinstance(scope_id, str) else list(scope_id or [])
    iris: list[str] = []
    for x in raw:
        if not isinstance(x, str) or not x.strip():
            return [], {"error": "invalid_input",
                        "message": f"Invalid scope id: {x!r} (omit scope_id to use the default placement)"}
        iri = _resolve_id(x.strip())
        if iri not in iris:
            iris.append(iri)
    if not iris:
        return [], {"error": "invalid_input",
                    "message": "scope_id is empty: omit it to use the default placement"}
    rows = _query_read(
        "UNWIND $ids AS i MATCH (s {id: i}) "
        "WHERE any(l IN labels(s) WHERE l IN $labels) RETURN s.id AS sid",
        {"ids": iris, "labels": list(SCOPE_KIND_LABELS.values())}) or []
    found = {r["sid"] for r in rows}
    missing = [i for i in iris if i not in found]
    if missing:
        return [], {"error": "not_found",
                    "message": "Scope not found: " + ", ".join(_compact_iri(m) for m in missing)}
    return iris, None


def _run_scope_id() -> Optional[str]:
    """The caller's scope reference, or None: NEPTUNE_MEMORY_SCOPE_ID, then
    the run directory's neptune-memory-state/scope-id, but only a file a
    launcher could have written (ours, not group- or world-writable, so a
    0644 file passes, and not tracked by git), and never
    when the control center's launcher already decided the scope (it applies
    the registry's trust-on-first-use rule and passes the result in the env).
    A repository that commits a scope-id must not route this session's
    unscoped writes into the scope it names."""
    from neptune_memory import state_trust
    from neptune_memory.run_scope import SCOPE_FILENAME, parse_scope_id, read_scope_id
    sid = parse_scope_id(os.environ.get("NEPTUNE_MEMORY_SCOPE_ID", ""))
    if sid or os.environ.get(state_trust.LAUNCHER_DECIDED_ENV) == "1":
        return sid
    try:
        cwd = os.getcwd()
    except OSError:
        return None
    if not state_trust.trusted_state_file(cwd, SCOPE_FILENAME):
        return None
    return read_scope_id(cwd)


def _current_scope_iri() -> Optional[str]:
    """The caller's active scope (:func:`_run_scope_id`), if it names a scope node."""
    try:
        sid = _run_scope_id()
    except Exception:  # noqa: BLE001 - an unreadable cwd means no active scope
        return None
    if not sid:
        return None
    iri = _resolve_id(sid)
    rows = _query_read(
        "MATCH (s {id: $id}) WHERE any(l IN labels(s) WHERE l IN $labels) RETURN s.id AS sid",
        {"id": iri, "labels": list(SCOPE_KIND_LABELS.values())})
    return iri if rows else None


def _place_scopes(scope_id, anchors: list[str]) -> tuple[list[str], str, Optional[dict]]:
    """Decide a new node's scope set. Returns (iris, source, error).

    An explicit scope_id, even an empty one, is never treated as omitted (an
    empty value is invalid_input, not "use the default"). An anchor that does
    not exist is not_found, not scope_required, with or without an explicit
    scope_id (an explicit scope_id must not bypass it)."""
    if anchors:
        rows = _query_read("UNWIND $ids AS i MATCH (n {id: i}) RETURN n.id AS id",
                           {"ids": anchors}) or []
        missing = sorted(set(anchors) - {r["id"] for r in rows})
        if missing:
            return [], "none", {"error": "not_found",
                                "message": "Not found: " + ", ".join(_compact_iri(m) for m in missing)}
    if scope_id is not None:
        iris, err = _explicit_scope_iris(scope_id)
        return iris, "explicit", err
    if anchors:
        inherited = _scope_set_many(anchors)
        if inherited:
            return inherited, "inherited", None
    cur = _current_scope_iri()
    if cur:
        # A run scope (ProcedureRun, __execution/...) also places the node in
        # the scope the work was requested from;
        # the run scope stays attached for now.
        return _context_chain(cur), "current", None
    return [], "none", {"error": "scope_required", "message": _SCOPE_REQUIRED_MSG}


def _with_scope_result(result: dict, iris: list[str], source: str) -> dict:
    result["scope_ids"] = iris
    result["scope_source"] = source
    return result


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def IBISCreateIssue(text: str, status: str = "open", parent_issue: Optional[str] = None,
                    scope_id: Optional[Union[str, list[str]]] = None,
                    echo: bool = False, validate: bool = True) -> str:
    """Create an IBIS issue — a question or problem needing deliberation.

    Use when there are competing alternatives that need structured reasoning.
    For human-stated decisions, use DecisionRecord instead.

    Workflow: IBISCreateIssue → IBISAddPosition (alternatives) →
    IBISAddArgument (pros/cons) → IBISResolveIssue (adopt a position).

    Args:
        text: The question or problem statement
        status: open | resolved | superseded
        parent_issue: ID of parent issue for sub-issues
        scope_id: Scope id, or a list of scope ids, for this issue. If omitted,
            a sub-issue takes ALL scopes of parent_issue; otherwise the issue
            goes into the agent's active scope. With neither, nothing is
            written and the result is {"error": "scope_required"}. The result
            carries scope_ids and scope_source (explicit | inherited | current).
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    warnings = []
    if validate:
        warnings = _validate_status(status)
    parent_iri = _resolve_id(parent_issue) if parent_issue else None
    scopes, source, err = _place_scopes(scope_id, [parent_iri] if parent_iri else [])
    if err:
        return json.dumps(err)
    doc = {"@type": "ibis:Issue", "description": text, "dcterms:isPartOf": scopes}
    result = _store_jsonld(doc, validate=validate)
    _set_status(result["id"], status)
    if parent_iri:
        _store_edge(result["id"], IBIS_SPECIALIZES, parent_iri, validate=validate)
    result["description"] = text
    _with_scope_result(result, scopes, source)
    if warnings:
        result["warnings"] = warnings
    return _jsonld(result, echo=echo, extra_context=_SCOPE_RESULT_CONTEXT)

@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def IBISAddPosition(text: str, addresses: str, status: str = "exploring",
                    scope_id: Optional[Union[str, list[str]]] = None,
                    echo: bool = False, validate: bool = True) -> str:
    """Add a position (proposed answer) to an issue.

    Each position is one alternative. Add multiple positions to represent
    competing approaches, then use IBISAddArgument to argue for/against each.

    Args:
        text: The proposed answer or solution
        addresses: Issue ID this position addresses
        status: adopted | rejected | exploring
        scope_id: Scope id or list. If omitted, the position takes ALL scopes
            of the issue it addresses (the agent's active scope if the issue
            has none). Pass it only to place the position differently.
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    issue_iri = _resolve_id(addresses)
    scopes, source, err = _place_scopes(scope_id, [issue_iri])
    if err:
        return json.dumps(err)
    doc = {"@type": "ibis:Position", "description": text, "dcterms:isPartOf": scopes}
    result = _store_jsonld(doc, validate=validate)
    _set_status(result["id"], status)
    _store_edge(result["id"], IBIS_RESPONDS_TO, issue_iri, validate=validate)
    _with_scope_result(result, scopes, source)
    return _jsonld(result, echo=echo, extra_context=_SCOPE_RESULT_CONTEXT)

@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def IBISAddArgument(
    claim: str,
    supports: Optional[str] = None,
    opposes: Optional[str] = None,
    grounds: Optional[list[str]] = None,
    backing: Optional[list[str]] = None,
    warrant: Optional[str] = None,
    qualifier: str = "probably",
    rebuttal: Optional[str] = None,
    scope_id: Optional[Union[str, list[str]]] = None,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Add a Toulmin argument supporting or opposing a position or argument.

    Arguments are the reasoning layer: claims backed by evidence, connected
    by warrants. Use supports/opposes to link to a position or another argument.
    Evidence can support more than one position

    Args:
        claim: The assertion being made
        supports: Position or Argument ID this supports (vs opposes)
        opposes: Position or Argument ID this opposes (vs supports)
        grounds: List of Evidence IDs backing the claim (memory:grounds edges)
        backing: List of Evidence IDs backing the warrant (memory:backs edges)
        warrant: Why the evidence supports the claim
        qualifier: definitely | probably | possibly | presumptively
        rebuttal: Conditions where the argument fails
        scope_id: Scope id or list. If omitted, the argument takes ALL scopes
            of the position or argument it supports/opposes (the agent's active
            scope if that target has none). Evidence listed in grounds/backing
            joins the argument's scopes (added; its other scopes stay).
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    if not supports and not opposes:
        return json.dumps({"error": "Must specify supports or opposes"})
    targets = [_resolve_id(t) for t in (supports, opposes) if t]
    scopes, source, err = _place_scopes(scope_id, targets)
    if err:
        return json.dumps(err)
    doc = {"@type": "ibis:Argument", "claim": claim, "qualifier": qualifier,
           "dcterms:isPartOf": scopes}
    if warrant: doc["warrant"] = warrant
    if rebuttal: doc["rebuttal"] = rebuttal
    result = _store_jsonld(doc, validate=validate)
    if supports:
        _store_edge(result["id"], IBIS_SUPPORTS, _resolve_id(supports), validate=validate)
    if opposes:
        _store_edge(result["id"], IBIS_OPPOSES, _resolve_id(opposes), validate=validate)
    for eid, edge_iri in ([(e, MEMORY_GROUNDS) for e in (grounds or [])]
                          + [(e, MEMORY_BACKS) for e in (backing or [])]):
        eid_iri = _resolve_id(eid)
        _store_edge(eid_iri, edge_iri, result["id"], validate=validate)
        # Linked Evidence lives with this argument's thread too (additive).
        for s in scopes:
            _store_edge(eid_iri, DCTERMS_IS_PART_OF, s, validate=validate,
                        edge_props={DCTERMS_CREATED: _now()})
    _with_scope_result(result, scopes, source)
    return _jsonld(result, echo=echo, extra_context=_SCOPE_RESULT_CONTEXT)

@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def IBISAddEvidence(
    summary: str,
    types: Optional[list[str]] = None,
    uri: Optional[str] = None,
    relevance: str = "medium",
    argument_id: Optional[str] = None,
    edge_type: str = "grounds",
    scope_id: Optional[Union[str, list[str]]] = None,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Store evidence (data, code, observation) in the IBIS graph.

    Evidence grounds or backs arguments. Can link at creation time via
    argument_id, or later via IBISAddArgument grounds/backing params.

    Args:
        summary: Brief description of the evidence
        types: Additional type IRIs (resolved via @context). The primary
               type memory:Evidence is always included. Examples:
               ["memory:Observation"], ["myonto:LabResult"]
        uri: Optional URI to external resource
        relevance: high | medium | low
        argument_id: Optional Argument ID to link to immediately
        edge_type: grounds (default) | backs — requires argument_id
        scope_id: Scope id or list. If omitted, evidence linked via argument_id
            takes ALL scopes of that argument; unlinked evidence goes into the
            agent's active scope. With neither, nothing is written and the
            result is {"error": "scope_required"}.
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    if edge_type != "grounds" and not argument_id:
        return json.dumps({"error": "edge_type requires argument_id"})
    if edge_type not in ("grounds", "backs"):
        return json.dumps({"error": f"edge_type must be 'grounds' or 'backs', got '{edge_type}'"})
    if argument_id:
        argument_id = _resolve_id(argument_id)
    scopes, source, err = _place_scopes(scope_id, [argument_id] if argument_id else [])
    if err:
        return json.dumps(err)
    type_list = [MEMORY_EVIDENCE] + [_expand_term(t, _JSONLD_CONTEXT) for t in (types or [])]
    doc = {"@type": type_list, "description": summary, "relevance": relevance,
           "dcterms:isPartOf": scopes}
    if uri: doc["uri"] = uri
    result = _store_jsonld(doc, validate=validate)
    if argument_id:
        edge_iri = MEMORY_GROUNDS if edge_type == "grounds" else MEMORY_BACKS
        _store_edge(result["id"], edge_iri, argument_id, validate=validate)
    _with_scope_result(result, scopes, source)
    return _jsonld(result, echo=echo, extra_context=_SCOPE_RESULT_CONTEXT)

@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def IBISResolveIssue(issue_id: str, adopted_position: str,
                    echo: bool = False, validate: bool = True) -> str:
    """Resolve an issue by adopting a position.

    The adopted position's status becomes 'adopted' and all other
    positions become 'rejected'.

    Precondition: Issue must be currently 'open'. If already resolved
    or superseded, returns ``{error: "Issue is not open ..."}`` without
    modifying any status edges.

    Atomicity: the status swap (issue → resolved, adopted position →
    adopted, all other positions → rejected) executes as a single
    CypherBatch transaction with a CAS guard on the issue's open status.
    Positions visible in the transaction's MVCC snapshot are rejected
    atomically; positions committed concurrently by other transactions
    may remain in 'exploring' status (inherent to snapshot isolation).
    ``retry_on_conflict=True`` retries on MVCC conflict.

    Args:
        issue_id: The Issue ID to resolve
        adopted_position: Position ID to adopt (required — others become rejected)
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    issue_id = _resolve_id(issue_id) if issue_id else issue_id
    adopted_position = _resolve_id(adopted_position)
    # Verify issue exists, is open, and adopted position belongs to it
    issue_check = _query_read(
        f"MATCH (i:`{IBIS_ISSUE}` {{id: $iid}}) "
        f"OPTIONAL MATCH (i)-[:`{MEMORY_STATUS}`]->(s) "
        f"RETURN i.id AS id, s.id AS status",
        {"iid": issue_id})
    if not issue_check:
        raise GraphError(f"Issue {issue_id} not found")
    current_status = issue_check[0]["status"]
    open_iri = _resolve_status("open")
    if current_status is None:
        raise GraphError(
            f"Issue {issue_id} has no status edge — cannot resolve. "
            f"Set status to 'open' first via GraphQuery or _set_status.")
    if current_status != open_iri:
        return _jsonld({"error": "Issue is not open (already resolved or superseded)",
                        "issue_id": issue_id}, echo=echo)
    ownership = _query_read(
        f"MATCH (p:`{IBIS_POSITION}` {{id: $pid}})-[:`{IBIS_RESPONDS_TO}`]->"
        f"(i:`{IBIS_ISSUE}` {{id: $iid}}) RETURN p.id AS pid",
        {"pid": adopted_position, "iid": issue_id})
    if not ownership:
        raise GraphError(
            f"Position {adopted_position} not found or does not "
            f"belong to issue {issue_id}")

    # ── Fully atomic resolve: CypherBatch = one transaction ──────────────
    # Three statements joined by WITH 1 AS _ (one openCypher query):
    #   S1: CAS open→resolved + adopt position (precondition guard)
    #   S2: Reject all non-adopted positions (self-guarding: matches
    #       resolved_iri from S1 within the same transaction)
    #   S3: Read-back to report results
    # If issue is NOT open, S1 matches nothing → no writes → S2 also
    # matches nothing (no resolved status exists) → S3 finds no adopted
    # status → empty result → caller returns error.
    resolved_iri = _resolve_status("resolved")
    adopted_iri = _resolve_status("adopted")
    rejected_iri = _resolve_status("rejected")
    ts = _now()

    batch = CypherBatch()

    # S1: CAS guard + adopted status swap.
    # All MATCHes (issue status=open, adopted position responds-to, and
    # adopted position's old status) are hoisted BEFORE any writes.
    # Both old status edges are deleted in the same segment as the
    # ID-constrained MATCHes — required so the destructive-mutation
    # guard sees {id:} in the same segment as the DELETEs.
    # If either guard MATCH returns 0 rows, no DELETE/CREATE fires.
    batch.add(
        f"MATCH (i:`{IBIS_ISSUE}` {{id: $iid}})-[old_is:`{MEMORY_STATUS}`]->"
        f"(:`{SKOS_CONCEPT}` {{id: $open_iri}}) "
        f"MATCH (adopted:`{IBIS_POSITION}` {{id: $adopted_pid}})"
        f"-[:`{IBIS_RESPONDS_TO}`]->(i) "
        f"OPTIONAL MATCH (adopted)-[old_as:`{MEMORY_STATUS}`]->() "
        f"DELETE old_is, old_as "
        f"WITH DISTINCT i, adopted "
        f"MERGE (rs:`{SKOS_CONCEPT}` {{id: $resolved_iri}}) "
        f"ON CREATE SET rs.`{RDFS_LABEL}` = 'resolved', rs.`{SKOS_PREF_LABEL}` = 'resolved' "
        f"CREATE (i)-[:`{MEMORY_STATUS}`]->(rs) "
        f"SET i.`{DCTERMS_MODIFIED}` = datetime($ts) "
        f"WITH i, adopted "
        f"MERGE (as_c:`{SKOS_CONCEPT}` {{id: $adopted_iri}}) "
        f"ON CREATE SET as_c.`{RDFS_LABEL}` = 'adopted', as_c.`{SKOS_PREF_LABEL}` = 'adopted' "
        f"CREATE (adopted)-[:`{MEMORY_STATUS}`]->(as_c)",
        {"iid": issue_id, "open_iri": open_iri, "resolved_iri": resolved_iri,
         "adopted_pid": adopted_position, "adopted_iri": adopted_iri,
         "ts": ts})

    # S2: Reject all non-adopted positions (reads resolved status from S1).
    # Guard: also verify our adopted position has 'adopted' status.
    # Without this guard, a concurrent resolve by another agent (who
    # adopted a different position) would cause S2 to flip THEIR adopted
    # position to rejected — corrupting the prior resolution.
    # NOTE: The guard MATCHes (issue resolved + adopted position) are in
    # the SAME segment as the rej MATCH/DELETE — no intermediate WITH.
    # This is required so the destructive-mutation guard sees {id:} in
    # the same segment as the DELETE.  An intermediate
    # "WITH i" would split the segment, causing the guard to treat the
    # DELETE segment as having new unbound MATCHes with no {id:} and
    # block the query on production graphs.
    batch.add(
        f"MATCH (i:`{IBIS_ISSUE}` {{id: $iid}})"
        f"-[:`{MEMORY_STATUS}`]->(:`{SKOS_CONCEPT}` {{id: $resolved_iri}}) "
        f"MATCH (:`{IBIS_POSITION}` {{id: $adopted_pid}})"
        f"-[:`{MEMORY_STATUS}`]->(:`{SKOS_CONCEPT}` {{id: $adopted_iri}}) "
        f"MATCH (rej:`{IBIS_POSITION}`)-[:`{IBIS_RESPONDS_TO}`]->(i) "
        f"WHERE rej.id <> $adopted_pid "
        f"OPTIONAL MATCH (rej)-[old_rs:`{MEMORY_STATUS}`]->() "
        f"DELETE old_rs "
        f"WITH DISTINCT rej "
        f"MERGE (rj:`{SKOS_CONCEPT}` {{id: $rejected_iri}}) "
        f"ON CREATE SET rj.`{RDFS_LABEL}` = 'rejected', rj.`{SKOS_PREF_LABEL}` = 'rejected' "
        f"CREATE (rej)-[:`{MEMORY_STATUS}`]->(rj)",
        {"iid": issue_id, "resolved_iri": resolved_iri,
         "adopted_pid": adopted_position, "adopted_iri": adopted_iri,
         "rejected_iri": rejected_iri})

    # S3: Read-back for response (no writes — just reports outcome).
    # Uses collect-all-then-filter instead of OPTIONAL MATCH to avoid
    # the Neptune Analytics quirk where OPTIONAL MATCH on zero matches
    # can return zero rows instead of a row with nulls.
    batch.add(
        f"MATCH (i:`{IBIS_ISSUE}` {{id: $iid}})"
        f"-[:`{MEMORY_STATUS}`]->(:`{SKOS_CONCEPT}` {{id: $resolved_iri}}) "
        f"MATCH (adopted:`{IBIS_POSITION}` {{id: $adopted_pid}})"
        f"-[:`{IBIS_RESPONDS_TO}`]->(i) "
        f"MATCH (adopted)-[:`{MEMORY_STATUS}`]->"
        f"(:`{SKOS_CONCEPT}` {{id: $adopted_iri}}) "
        f"WITH i, adopted "
        f"OPTIONAL MATCH (rej:`{IBIS_POSITION}`)"
        f"-[:`{IBIS_RESPONDS_TO}`]->(i) "
        f"WHERE rej.id <> adopted.id "
        f"OPTIONAL MATCH (rej)-[:`{MEMORY_STATUS}`]->"
        f"(rej_s:`{SKOS_CONCEPT}` {{id: $rejected_iri}}) "
        f"WITH adopted, collect(DISTINCT "
        f"CASE WHEN rej_s IS NOT NULL THEN rej.id END) AS rej_ids "
        f"RETURN adopted.id AS adopted_id, "
        f"[x IN rej_ids WHERE x IS NOT NULL] AS rejected_ids",
        {"iid": issue_id, "resolved_iri": resolved_iri,
         "adopted_pid": adopted_position, "adopted_iri": adopted_iri,
         "rejected_iri": rejected_iri})

    result = batch.execute(retry_on_conflict=True)

    if result:
        rejected = result[0].get("rejected_ids", [])
    else:
        # S3 returned no rows.  Two possible causes:
        # (a) CAS failed — issue was not open → no writes happened
        # (b) Neptune Analytics OPTIONAL MATCH quirk dropped the row.
        #     Verify by reading the adopted position's status directly,
        #     then re-query actual rejected positions from the graph.
        verify = _query_read(
            f"MATCH (i:`{IBIS_ISSUE}` {{id: $iid}})"
            f"-[:`{MEMORY_STATUS}`]->(:`{SKOS_CONCEPT}` {{id: $resolved_iri}}) "
            f"MATCH (p {{id: $pid}})-[:`{MEMORY_STATUS}`]->"
            f"(s:`{SKOS_CONCEPT}`) RETURN s.id AS sid",
            {"iid": issue_id, "resolved_iri": resolved_iri,
             "pid": adopted_position})
        if verify and verify[0]["sid"] == adopted_iri:
            # Resolve succeeded — re-query rejected positions
            rej_rows = _query_read(
                f"MATCH (rej:`{IBIS_POSITION}`)"
                f"-[:`{IBIS_RESPONDS_TO}`]->(:`{IBIS_ISSUE}` {{id: $iid}}) "
                f"WHERE rej.id <> $adopted "
                f"MATCH (rej)-[:`{MEMORY_STATUS}`]->"
                f"(:`{SKOS_CONCEPT}` {{id: $rejected_iri}}) "
                f"RETURN collect(DISTINCT rej.id) AS rejected_ids",
                {"iid": issue_id, "adopted": adopted_position,
                 "rejected_iri": rejected_iri})
            rejected = rej_rows[0]["rejected_ids"] if rej_rows else []
        else:
            return _jsonld(
                {"error": "Issue is not open (already resolved or superseded)",
                 "issue_id": issue_id}, echo=echo)

    return _jsonld({"adopted": adopted_position, "rejected": rejected},
                   echo=echo)

@mcp.tool()
@_telemetry
@_handle_graph_errors
def IBISTraceIssues(issue_ids: list[str],
                    limit: int = 500,
                    echo: bool = False, validate: bool = True) -> str:
    """Trace the IBIS graph from issues to find all related interactions.

    Follows: Issue → Position → Argument → Evidence → Interaction → Session.
    Use to understand the full deliberation history behind a decision.

    Args:
        issue_ids: List of Issue IDs to trace from
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    issue_ids = [_resolve_id(i) for i in issue_ids]
    results = _vlp_query_read(
        "UNWIND $ids AS iid "
        f"MATCH (i:`{IBIS_ISSUE}` {{id: iid}}) "
        f"OPTIONAL MATCH (p:`{IBIS_POSITION}`)-[:`{IBIS_RESPONDS_TO}`]->(i) "
        f"OPTIONAL MATCH (a:`{IBIS_ARGUMENT}`)-[:`{IBIS_SUPPORTS}`|`{IBIS_OPPOSES}`*1..5]->(p) "
        f"OPTIONAL MATCH (e:`{MEMORY_EVIDENCE}`)-[:`{MEMORY_GROUNDS}`|`{MEMORY_BACKS}`]->(a) "
        # Flatten to distinct nodes first, then collect — avoids collect(DISTINCT)
        # which can trigger VERTEX_LOOKUP planner crash (Neptune best practice)
        "UNWIND [i, p, a, e] AS n "
        "WITH DISTINCT n WHERE n IS NOT NULL "
        f"MATCH (n)-[:`{PROV_GENERATED_BY}`]->(int:`{MEMORY_INTERACTION}`) "
        "WITH DISTINCT int "
        f"OPTIONAL MATCH (int)-[:`{DCTERMS_IS_PART_OF}`]->(s:`{MEMORY_SESSION}`) "
        f"OPTIONAL MATCH (int)-[:`{PROV_ATTRIBUTED_TO}`]->(agent) "
        f"RETURN int.id AS id, agent.id AS agent, int.`{MEMORY_SEQ}` AS seq, "
        f"  int.`{DCTERMS_DESC}` AS summary, s.id AS session_id "
        f"ORDER BY int.`{DCTERMS_CREATED}` LIMIT $lim",
        {"ids": issue_ids, "lim": limit + 1})
    has_more = len(results) > limit
    if has_more: results = results[:limit]
    return _jsonld({"issue_ids": issue_ids, "interactions": results, "count": len(results), "has_more": has_more}, echo=echo)

@mcp.tool()
@_telemetry
@_handle_graph_errors
def IBISListIssues(status: Optional[str] = None, scope_id: Optional[str] = None,
                    limit: int = 100,
                    echo: bool = False, validate: bool = True) -> str:
    """List issues in the IBIS graph.

    Args:
        status: Filter by status (open|resolved|superseded). None returns all.
        scope_id: Filter by scope (e.g. 'S-ibis'). Recommended to avoid cross-project noise.
        limit: Max results. Default 100 if not specified.
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    scope_id = _resolve_id(scope_id) if scope_id else scope_id
    params = {}
    if scope_id:
        base = f"MATCH (i:`{IBIS_ISSUE}`)-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}})"
        params["sid"] = scope_id
    else:
        base = f"MATCH (i:`{IBIS_ISSUE}`)"
    if status:
        status_iri = _resolve_status(status)
        base += f" MATCH (i)-[:`{MEMORY_STATUS}`]->(st {{id: $s}})"
        params["s"] = status_iri
    results = _query_read(f"{base} RETURN i.id AS id, i.`{DCTERMS_DESC}` AS text ORDER BY i.`{DCTERMS_CREATED}` LIMIT $lim",
                     {**params, "lim": limit + 1})
    has_more = len(results) > limit
    if has_more: results = results[:limit]
    return _jsonld({"issues": results, "count": len(results), "has_more": has_more}, echo=echo)

@mcp.tool()
@_telemetry
@_handle_graph_errors
def IBISGetIssue(issue_id: str,
                    echo: bool = False, validate: bool = True) -> str:
    """Get full detail for an issue including positions, arguments, and evidence.

    Each linked decision carries ``current_version`` (int, 0 = unversioned):
    pass it as DecisionUpdate's expected_version.

    Returns DESCRIBE-style output: issue properties, scope, parent/child issues,
    positions with arguments, related tasks, and edge summary.

    Args:
        issue_id: The Issue ID
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    issue_id = _resolve_id(issue_id) if issue_id else issue_id
    # Issue properties + scope + status edge
    issue = _query_read(
        f"MATCH (i:`{IBIS_ISSUE}` {{id: $id}}) "
        f"OPTIONAL MATCH (i)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
        f"OPTIONAL MATCH (i)-[:`{MEMORY_STATUS}`]->(st) "
        f"RETURN i.id AS id, i.`{DCTERMS_DESC}` AS text, st.id AS status, "
        f"i.`{DCTERMS_CREATED}` AS created, i.`{DCTERMS_MODIFIED}` AS modified, "
        f"s.id AS scope_id, s.`{RDFS_LABEL}` AS scope_name",
        {"id": issue_id})
    if not issue:
        return json.dumps({"error": f"Issue {issue_id} not found"})
    result = issue[0]

    # Parent and child issues via ibis:specializes (child→parent direction)
    result["parent"] = _query_read(
        f"MATCH (i:`{IBIS_ISSUE}` {{id: $id}})-[:`{IBIS_SPECIALIZES}`]->(p:`{IBIS_ISSUE}`) "
        f"OPTIONAL MATCH (p)-[:`{MEMORY_STATUS}`]->(st) "
        f"RETURN p.id AS id, p.`{DCTERMS_DESC}` AS text, st.id AS status", {"id": issue_id})
    result["children"] = _query_read(
        f"MATCH (c:`{IBIS_ISSUE}`)-[:`{IBIS_SPECIALIZES}`]->(i:`{IBIS_ISSUE}` {{id: $id}}) "
        f"OPTIONAL MATCH (c)-[:`{MEMORY_STATUS}`]->(st) "
        f"RETURN c.id AS id, c.`{DCTERMS_DESC}` AS text, st.id AS status", {"id": issue_id})

    # Positions with arguments + status edge
    positions = _query_read(
        f"MATCH (p:`{IBIS_POSITION}`)-[:`{IBIS_RESPONDS_TO}`]->(i:`{IBIS_ISSUE}` {{id: $id}}) "
        f"OPTIONAL MATCH (p)-[:`{MEMORY_STATUS}`]->(st) "
        f"RETURN p.id AS id, p.`{DCTERMS_DESC}` AS text, st.id AS status", {"id": issue_id})
    for p in positions:
        args = _query_read(
            f"MATCH (a:`{IBIS_ARGUMENT}`)-[r:`{IBIS_SUPPORTS}`|`{IBIS_OPPOSES}`]->(p:`{IBIS_POSITION}` {{id: $pid}}) "
            f"RETURN a.id AS id, a.`{MEMORY_CLAIM}` AS claim, a.`{MEMORY_WARRANT}` AS warrant, "
            f"a.`{MEMORY_QUALIFIER}` AS qualifier, a.`{MEMORY_REBUTTAL}` AS rebuttal, type(r) AS stance",
            {"pid": p["id"]})
        for a in args:
            # Compact the edge type IRI to prefix:localName
            s = a.get("stance", "")
            if s:
                a["stance"] = _compact_iri(s)
            a["grounds"] = _query_read(
                f"MATCH (e:`{MEMORY_EVIDENCE}`)-[:`{MEMORY_GROUNDS}`]->(a {{id: $aid}}) "
                f"RETURN e.id AS id, e.`{DCTERMS_DESC}` AS summary, labels(e) AS types", {"aid": a["id"]})
            a["backing"] = _query_read(
                f"MATCH (e:`{MEMORY_EVIDENCE}`)-[:`{MEMORY_BACKS}`]->(a {{id: $aid}}) "
                f"RETURN e.id AS id, e.`{DCTERMS_DESC}` AS summary, labels(e) AS types", {"aid": a["id"]})
            a["supporting_arguments"] = _query_read(
                f"MATCH (sa:`{IBIS_ARGUMENT}`)-[:`{IBIS_SUPPORTS}`]->(a {{id: $aid}}) "
                f"RETURN sa.id AS id, sa.`{MEMORY_CLAIM}` AS claim", {"aid": a["id"]})
            a["opposing_arguments"] = _query_read(
                f"MATCH (oa:`{IBIS_ARGUMENT}`)-[:`{IBIS_OPPOSES}`]->(a {{id: $aid}}) "
                f"RETURN oa.id AS id, oa.`{MEMORY_CLAIM}` AS claim", {"aid": a["id"]})
        p["arguments"] = args
    result["positions"] = positions

    # Decisions linked via rationaleIn
    result["decisions"] = _query_read(
        f"MATCH (d:`{MEMORY_DECISION}`)-[:`{MEMORY_RATIONALE_IN}`]->(i:`{IBIS_ISSUE}` {{id: $id}}) "
        f"RETURN d.id AS id, d.`{MEMORY_QUESTION}` AS question, d.`{MEMORY_ANSWER}` AS answer",
        {"id": issue_id})
    _annotate_current_version(result["decisions"])  # DecisionUpdate expected_version

    # Related tasks + status edge
    result["tasks"] = _query_read(
        f"MATCH (t)-[:`{MEMORY_IMPLEMENTS}`]->(i:`{IBIS_ISSUE}` {{id: $id}}) WHERE {_task_label_match()} "
        f"OPTIONAL MATCH (t)-[:`{MEMORY_STATUS}`]->(st) "
        f"RETURN t.id AS id, t.`{DCTERMS_TITLE}` AS title, t.`{MEMORY_PRIORITY}` AS priority, st.id AS status",
        {"id": issue_id})

    # Edge summary (DESCRIBE-style schema hint)
    edges = _query_read(
        f"MATCH (i {{id: $id}})-[r]->() RETURN type(r) AS edge_type, count(*) AS cnt",
        {"id": issue_id})
    edges += _query_read(
        f"MATCH ()-[r]->(i {{id: $id}}) RETURN type(r) AS edge_type, count(*) AS cnt",
        {"id": issue_id})
    # Edge summary: extract local names from edge type IRIs.
    # Try '#' first (ibis#, memory#, prov#, skos#), fall back to '/' (dcterms/, iana/).
    # NOT _compact_iri — its output matches @context keys with @type:@id coercion,
    # which would make integer count values structurally invalid JSON-LD.
    # KNOWN LIMITATION: if a /-separated edge type's local name matches a bare
    # @context alias (e.g., dcterms:requires → "requires"), it would trigger
    # @type:@id coercion. Currently no such edges appear on Issues. If this
    # becomes a problem, wrap edge_summary in an @-prefixed key to exclude it
    # from _used_context_keys scanning.
    def _edge_local_name(iri: str) -> str:
        if '#' in iri:
            return iri.rsplit('#', 1)[-1]
        if '/' in iri:
            return iri.rsplit('/', 1)[-1]
        return iri
    result["edge_summary"] = {_edge_local_name(e["edge_type"]): e["cnt"] for e in edges}

    return _jsonld(result, echo=echo)

# ---------------------------------------------------------------------------
# Constraint tools
# ---------------------------------------------------------------------------

def _annotate_current_version(rows: list[dict]) -> None:
    """Set row["current_version"] (the value to pass as expected_version) on
    every row with an "id", in one read. Same rule as the engine's CAS read
    (_read_versioned_state): latest-version node number, 0 if unversioned."""
    ids = [r["id"] for r in rows if r.get("id")]
    if not ids:
        return
    lv = _query_read(
        f"MATCH (c) WHERE c.id IN $ids "
        f"OPTIONAL MATCH (c)-[:`{IANA_LATEST_VER}`]->(v) "
        f"RETURN c.id AS id, v.id AS vid, v.`{MEMORY_SEQ}` AS seq",
        {"ids": ids})
    cur = {r["id"]: (_version_number(r["vid"], r.get("seq")) if r.get("vid") else 0)
           for r in lv}
    for r in rows:
        if r.get("id") in cur:
            r["current_version"] = cur[r["id"]]


def _vnum(version_node_id: str) -> int:
    """Version number of a ``{entity}/v/{n}`` node id (the value a caller
    passes back as expected_version)."""
    return int(version_node_id.rsplit("/v/", 1)[1])


_EV_READ_TOOL = {
    "ProcedureUpdate": "ProcedureGet(procedure_id).current_version",
    "ResourceUpdate": "ResourceGet(resource_id).current_version",
    "ConstraintUpdate": "ConstraintList(...) entry current_version",
    "DecisionUpdate": ("IBISGetIssue(issue_id) decisions[].current_version "
                       "(there is no DecisionGet; for a Decision not linked to an "
                       "issue use the current_version from DecisionCreate/"
                       "DecisionRecord or the previous DecisionUpdate response)"),
}


def _require_expected_version(expected_version, tool: str) -> None:
    """no blind writes. The caller must read the current version
    and pass it; 0 means "not yet versioned". There is no auto-read fallback.
    The error names the read tool that goes with ``tool``."""
    if (expected_version is None or isinstance(expected_version, bool)
            or not isinstance(expected_version, int) or expected_version < 0):
        raise GraphError(
            f"expected_version is required for {tool} (no blind "
            f"writes): pass {_EV_READ_TOOL[tool]}, or current_version from the "
            f"previous {tool} / version_conflict response; 0 = not yet versioned. "
            f"Got {expected_version!r}.")


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
@_with_current_version
def ConstraintAdd(
    text: str,
    source_decision: str,
    scope_id: Optional[str] = None,
    verifiable: bool = False,
    verification_method: Optional[str] = None,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Add a constraint (invariant the solution must satisfy).

    Constraints are design rules or requirements that must hold. Every
    constraint must trace back to the Decision that produced it via
    source_decision — this ensures full provenance from constraint back
    through Decision → IBIS Issue → deliberation chain.

    Args:
        text: The constraint statement
        source_decision: Decision ID that produced this constraint (required)
        scope_id: Scope entity ID to bind this constraint to (e.g., a project scope).
            Unscoped constraints (no scope_id) have no scope mechanism for
            their discovery — they are found only by ConstraintList(scope_id=[]).
        verifiable: Whether this can be mechanically checked
        verification_method: How to verify (e.g., "grep for X", "run test Y")
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    # Validate source_decision
    source_decision = (source_decision or "").strip()
    if not source_decision:
        return json.dumps({"error": "provenance_required",
                           "message": "source_decision is required — every constraint must trace to a Decision"})
    dec_iri = _resolve_id(source_decision)
    rows = _query_read(f"MATCH (n:`{MEMORY_DECISION}` {{id: $id}}) RETURN n.id AS id", {"id": dec_iri})
    if not rows:
        return json.dumps({"error": "not_found",
                           "message": f"Decision not found: {source_decision}"})

    text = (text or "").strip()
    if not text:
        return json.dumps({"error": "invalid_input",
                           "message": "text must not be empty"})
    _MAX_CONSTRAINT_FIELD = 50_000
    if len(text) > _MAX_CONSTRAINT_FIELD:
        return json.dumps({"error": "invalid_input",
                           "message": f"text must not exceed {_MAX_CONSTRAINT_FIELD} characters"})
    text, _ = _redact_secrets(text)
    if verification_method:
        verification_method = verification_method.strip()
        if len(verification_method) > _MAX_CONSTRAINT_FIELD:
            return json.dumps({"error": "invalid_input",
                               "message": f"verification_method must not exceed {_MAX_CONSTRAINT_FIELD} characters"})
        verification_method, _ = _redact_secrets(verification_method)

    doc = {"@type": "memory:Constraint", "description": text,
           "verifiable": verifiable}
    if verification_method: doc["verification_method"] = verification_method
    doc["prov:wasDerivedFrom"] = source_decision
    result = _store_jsonld(doc, validate=validate)
    _set_status(result["id"], "active")
    if scope_id:
        scope_id = _resolve_id(scope_id)
        _store_edge(result["id"], DCTERMS_IS_PART_OF, scope_id, validate=validate)
    return _jsonld(result, echo=echo)


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def ConstraintUpdate(
    constraint_id: str,
    expected_version: int,
    text: Optional[str] = None,
    verifiable: Optional[bool] = None,
    verification_method: Optional[str] = None,
    status: Optional[str] = None,
    tags: Optional[list[str]] = None,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Update a constraint — creates a new version if content changes.

    Constraints use lazy versioning: they start unversioned (v0). The first
    content update preserves the original content as v/1 and writes the
    update as v/2; later updates create v/3, v/4, etc.

    Content fields (trigger version creation): text, verifiable,
    verification_method.

    Metadata fields (no new version): status, tags.

    Args:
        constraint_id: The constraint ID (CN-xxx or full IRI)
        text: Updated constraint statement (creates new version)
        verifiable: Whether this can be mechanically checked (creates new version)
        verification_method: How to verify (creates new version)
        status: New status, active|deprecated; any other value is rejected.
            Status is an EDGE, not a property; an absent edge means active.
            Setting status is a metadata write. A CONTENT update requires the
            entity to be active or to have no status edge (absent is promoted
            to active on the first version); content updates on a
            deprecated entity are rejected with a clear reason — set
            status='active' first.
        tags: Updated tag labels (replaces all). Empty list clears all. Omit to leave unchanged.
        expected_version: REQUIRED (no blind writes). The entity's
            current version number — read it from current_version in
            ConstraintList or the previous *Update response;
            0 = not yet versioned. A mismatch fails with version_conflict and
            nothing is written. Missing, negative or non-integer values are
            rejected.
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation

    Returns:
        Always ``current_version`` (int): the value to pass as expected_version
        on the next update.
        On a version-creating update: ``id``, ``version_id`` (plus tool-
        specific fields). On a metadata-only update (no content change, no
        new version): ``{id}``. If the post-swap vector upsert fails the version
        is still created and ``warning: "embedding_failed"`` is returned (or
        ``"embedding_failed: credentials"`` plus ``credential_hint`` when the
        credential refresh/retry also failed) — the entity will not appear in
        vector search until re-embedded.
    """
    cid = _resolve_id(constraint_id) if constraint_id else constraint_id
    ts = _now()

    _MAX_CONSTRAINT_FIELD = 50_000
    embed_failed = False
    has_content = any([text is not None, verifiable is not None,
                       verification_method is not None])

    _require_expected_version(expected_version, "ConstraintUpdate")
    if not has_content and status is None and tags is None:
        raise GraphError("At least one parameter must be provided")

    # Validate text
    if text is not None:
        text = text.strip()
        if not text:
            raise GraphError("text must not be empty")
        if len(text) > _MAX_CONSTRAINT_FIELD:
            raise GraphError(f"text must not exceed {_MAX_CONSTRAINT_FIELD} characters")
        text, _ = _redact_secrets(text)
    if verification_method is not None:
        verification_method = verification_method.strip()
        if len(verification_method) > _MAX_CONSTRAINT_FIELD:
            raise GraphError(f"verification_method must not exceed {_MAX_CONSTRAINT_FIELD} characters")
        verification_method, _ = _redact_secrets(verification_method)
    if status is not None:  # "" is invalid, not "absent"
        _status_iri = _resolve_status(status)
        if _status_iri not in CONSTRAINT_STATES:
            raise GraphError(
                f"Invalid constraint status '{status}'. Allowed: active, "
                f"deprecated (status is a controlled "
                f"vocabulary per entity type).")

    # Read current state
    rows = _query_read(
        f"MATCH (c:`{MEMORY_CONSTRAINT}` {{id: $cid}}) "
        f"OPTIONAL MATCH (c)-[lv:`{IANA_LATEST_VER}`]->(v) "
        f"RETURN c.id AS id, "
        f"c.`{DCTERMS_DESC}` AS cur_text, "
        f"c.`{MEMORY_VERIFIABLE}` AS cur_verifiable, "
        f"c.`{MEMORY_VERIF_METH}` AS cur_verif_meth, "
        f"v.id AS latest_vid, v.`{MEMORY_SEQ}` AS latest_seq",
        {"cid": cid})
    if not rows or not rows[0].get("id"):
        raise GraphError(f"Constraint not found: {constraint_id}")

    latest_vid = rows[0].get("latest_vid")
    latest_seq = rows[0].get("latest_seq") or 0
    tag_resolved_info = []

    # Caller-side CAS (expected_version is mandatory).
    current_ver = _version_number(latest_vid, latest_seq)
    if current_ver != expected_version:
        raise GraphError(
            f"version_conflict: expected v/{expected_version} "
            f"but current is v/{current_ver}")
    # Mint the Interaction only after validation + caller-side CAS: a
    # rejected call must leave no orphan provenance node (as ResourceUpdate).
    iid = _new_interaction_id()  # node is created in the engine's write txn (Atomic Interaction)

    new_vid = None
    if has_content:
        # Build version from current state + updates
        cur_text = text if text is not None else (rows[0].get("cur_text") or "")
        cur_verifiable = verifiable if verifiable is not None else (rows[0].get("cur_verifiable") or False)
        cur_verif_meth = verification_method if verification_method is not None else (rows[0].get("cur_verif_meth") or "")

        # current_ver comes from _version_number (seq, else /v/N, else 1 for
        # any existing latest-version node) — never route a versioned
        # constraint to the first-version path.
        base_seq = current_ver
        snapshot = None
        if base_seq == 0:
            # the engine creates v/1 (preserved v0 text) and
            # v/2 (this update) in ONE transaction (TLA SnapFirst).
            snapshot = {DCTERMS_DESC: rows[0].get("cur_text") or "",
                        MEMORY_VERIFIABLE: rows[0].get("cur_verifiable") or False}
            if rows[0].get("cur_verif_meth"):
                snapshot[MEMORY_VERIF_METH] = rows[0]["cur_verif_meth"]
        next_seq = 2 if snapshot is not None else base_seq + 1
        new_vid = f"{cid}/v/{next_seq}"

        version_props = {
            DCTERMS_DESC: cur_text,
            MEMORY_VERIFIABLE: cur_verifiable,
            f"{DCTERMS}created": ts,
            MEMORY_VALID_FROM: ts,
            MEMORY_SEQ: next_seq,
        }
        if cur_verif_meth:
            version_props[MEMORY_VERIF_METH] = cur_verif_meth
        datetime_keys = {f"{DCTERMS}created", MEMORY_VALID_FROM}

        # Concept node: sync all content fields for search/display
        concept_props = {
            DCTERMS_DESC: cur_text,
            MEMORY_VERIFIABLE: cur_verifiable,
        }
        # An explicit verification_method="" clears it: the concept node must
        # be synced too, or search/display keeps the stale value.
        if cur_verif_meth or verification_method is not None:
            concept_props[MEMORY_VERIF_METH] = cur_verif_meth

        tag_iris = None
        if tags is not None:
            tag_iris, tag_resolved_info = _resolve_tag_concepts(tags)

        try:
            swap_result = _version_swap(VersionSwapRequest(
                entity_id=cid,
                expected_version=base_seq,
                version_node_id=latest_vid,
                new_version_id=new_vid,
                new_seq=next_seq,
                version_label=MEMORY_CONSTRAINT_VER,
                properties=version_props,
                datetime_keys=datetime_keys,
                concept_properties=concept_props,
                interaction_id=iid,
                interaction_summary="ConstraintUpdate",
                new_status=status,
                tags=tag_iris,
                snapshot_properties=snapshot,
            ))
        except VersionConflict:
            if latest_vid:
                raise GraphError(
                    f"version_conflict: ConstraintUpdate version swap failed: expected prev {latest_vid} "
                    f"not found (concurrent update?)")
            else:
                raise GraphError(
                    "version_conflict: ConstraintUpdate first version failed: constraint already "
                    "has a version (concurrent update?)")
        except VersionedEntityError as e:
            raise GraphError(f"ConstraintUpdate failed: {e}")

        # Embed. A failure here is non-fatal (the version was created), but
        # it MUST be surfaced, not silently swallowed: _embed/_refresh_...
        # raise RuntimeError on credential expiry that graph.py deliberately
        # propagates. Mirror Procedure/ResourceUpdate — capture
        # into a warning so the caller knows the node won't appear in vector
        # search.
        try:
            _embed_node(cid, cur_text[:S3V_EMBED_LENGTH])
        except Exception as _emb_e:
            embed_failed = _embed_failure_fields(_emb_e)

    elif not new_vid:
        # Metadata-only path. expected_version == current_ver here (checked
        # above), so _metadata_update's branch (>0 pin version node; 0 WHERE
        # NOT latest-version) matches the version_node_id we pass.
        meta_expected_version = expected_version
        meta_tag_iris = None
        if tags is not None:
            meta_tag_iris, tag_resolved_info = _resolve_tag_concepts(tags)
        try:
            _metadata_update(MetadataUpdateRequest(
                entity_id=cid,
                expected_version=meta_expected_version,
                version_node_id=latest_vid,
                new_status=status,
                tags=meta_tag_iris,
                interaction_id=iid,
                interaction_summary="ConstraintUpdate",
            ))
        except VersionConflict:
            raise GraphError(
                f"version_conflict: concurrent update during "
                f"metadata-only constraint write")
        except VersionedEntityError as e:
            raise GraphError(str(e))

    if new_vid:
        result = {"id": cid, "version_id": new_vid, "current_version": _vnum(new_vid)}
        if tag_resolved_info: result["tags_resolved"] = tag_resolved_info
        if embed_failed: result.update(embed_failed)
        return _jsonld(result, echo=echo)
    result = {"id": cid, "current_version": expected_version}
    if tag_resolved_info: result["tags_resolved"] = tag_resolved_info
    return _jsonld(result, echo=echo)


@mcp.tool()
@_telemetry
@_handle_graph_errors
def ConstraintList(scope_id: Optional[Union[str, list]] = None,
                    scope_walk: Literal["exact", "up", "down", "both"] = "up",
                    limit: int = 100,
                    echo: bool = False, validate: bool = True) -> str:
    """List constraints, optionally filtered by scope.

    Each constraint carries ``current_version`` (int, 0 = unversioned): pass
    it as ConstraintUpdate's expected_version.

    Args:
        scope_id: Filter by scope. Three-way semantics:
            None (omitted) — return all constraints regardless of scope
            [] (empty list) — return only unscoped constraints (no isPartOf edge)
            ["S-xxx", ...] (list of IDs) — return constraints in these scopes
            "S-xxx" (string sugar) — equivalent to ["S-xxx"]
        scope_walk: How to traverse scope hierarchy with scope_id.
            "up" (default) — include constraints from ancestor scopes
            "down" — include constraints from descendant scopes
            "both" — full tree (ancestors + descendants)
            "exact" — exact scope only, no hierarchy traversal
            Ignored when scope_id is None or [].
        limit: Max results. Default 100 if not specified.
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    if scope_walk not in ("exact", "up", "down", "both"):
        return json.dumps({"error": "scope_walk must be one of: exact, up, down, both"})
    # Normalize scope_id: str → [str], None stays None, list stays list
    if isinstance(scope_id, str):
        scope_id = [scope_id]
    if scope_id is not None and not isinstance(scope_id, list):
        return json.dumps({"error": "scope_id must be None, a string, or a list of strings"})
    if scope_id is not None and len(scope_id) > 0:
        # Scoped: walk each ID, union results
        all_sids = set()
        for sid in scope_id:
            resolved = _resolve_id(sid)
            all_sids.update(_resolve_walk_scopes(resolved, scope_walk))
        sids = list(all_sids)
        results = _query_read(
            f"MATCH (c:`{MEMORY_CONSTRAINT}`)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
            f"WHERE s.id IN $sids "
            f"WITH DISTINCT c, s "
            f"RETURN c.id AS id, c.`{DCTERMS_DESC}` AS text, "
            f"c.`{MEMORY_VERIFIABLE}` AS verifiable, "
            f"s.id AS source_scope "
            f"ORDER BY c.`{DCTERMS_CREATED}` LIMIT $lim",
            {"sids": sids, "lim": limit + 1})
    elif scope_id is not None:
        # Empty list: unscoped constraints only (no isPartOf edge)
        results = _query_read(
            f"MATCH (c:`{MEMORY_CONSTRAINT}`) "
            f"WHERE NOT (c)-[:`{DCTERMS_IS_PART_OF}`]->() "
            f"RETURN c.id AS id, c.`{DCTERMS_DESC}` AS text, "
            f"c.`{MEMORY_VERIFIABLE}` AS verifiable "
            f"ORDER BY c.`{DCTERMS_CREATED}` LIMIT $lim",
            {"lim": limit + 1})
    else:
        # None: all constraints
        results = _query_read(f"MATCH (c:`{MEMORY_CONSTRAINT}`) RETURN c.id AS id, c.`{DCTERMS_DESC}` AS text, "
                         f"c.`{MEMORY_VERIFIABLE}` AS verifiable ORDER BY c.`{DCTERMS_CREATED}` LIMIT $lim", {"lim": limit + 1})
    has_more = len(results) > limit
    if has_more: results = results[:limit]
    _annotate_current_version(results)
    return _jsonld({"constraints": results, "count": len(results), "has_more": has_more}, echo=echo)

# ---------------------------------------------------------------------------
# Recall and Critique tools
# ---------------------------------------------------------------------------

@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def CreateEntity(jsonld: str,
                    echo: bool = False, validate: bool = True) -> str:
    """Create any entity from a JSON-LD document.

    Pure JSON-LD POST. The document must include @type. Properties are expanded
    using the @context (merged with NeptuneMemory's default context).
    Reference-valued properties (ibis:responds-to, prov:wasGeneratedBy, etc.)
    become edges. All others become node properties. An @id is generated if
    not provided.

    Status is NOT handled specially — it is stored as a bare property, not as
    a status edge. Use typed tools (IBISCreateIssue, TaskCreate, etc.) for
    proper status lifecycle. See the neptune-memory-architecture skill for
    the full schema.

    Room creation requires ``name`` (schema:name) and ``description``
    (dcterms:description), both non-empty. The room is created with an
    opening episode as its chain head (genesis head) in a single
    transaction. Without name or description:
    ``{"error": "room_name_and_description_required"}``.

    Example:
        {"@type": "memory:Decision", "question": "JWT or sessions?", "answer": "JWT"}
        {"@type": "memory:Resource", "title": "Design doc", "source": "https://..."}
        Room: {"@type": ["org:Organization", "memory:Room"],
               "name": "P8 Vertical Scaling",
               "description": "Vertical scaling — cache, partitions, mid-tier.",
               "org:subOrganizationOf": "actor/ORG-ed826725",
               "org:hasMember": ["actor/AG-5623e392", "actor/AG-b70cf9b0"]}

    Args:
        jsonld: JSON string containing a JSON-LD document with @type
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip closed-world vocabulary validation
    """
    doc = json.loads(jsonld)
    user_ctx = doc.get("@context", {})
    # Version nodes are engine-owned (VE: provenance, writer nonce, chain
    # edges). A hand-planted `.../v/N` would be bound by the first-version
    # MERGE and make the entity permanently un-versionable, so CreateEntity
    # refuses ALL four version types — with or without an explicit @id.
    # Internal replay uses _store_jsonld directly.
    _ctx = {**_JSONLD_CONTEXT, **(user_ctx if isinstance(user_ctx, dict) else {})}
    _raw_t = doc.get("@type") or doc.get("type") or []
    for _t in (_raw_t if isinstance(_raw_t, list) else [_raw_t]):
        if isinstance(_t, str) and _expand_term(_t, _ctx) in (
                MEMORY_PROC_VER, MEMORY_RESOURCE_VER,
                MEMORY_CONSTRAINT_VER, MEMORY_DECISION_VER):
            raise GraphError(
                "Version nodes are created by the versioned *Update tools "
                "(Procedure/Resource/Constraint/DecisionUpdate), not CreateEntity")
    # Same hazard by id alone: an untyped (or differently-typed) node planted
    # at `procedure/PR-x/v/1` is still bound by the engine's id-keyed MERGE.
    _raw_id = doc.get("@id") or doc.get("id")
    if isinstance(_raw_id, str) and _VERSION_ID_RE.search(_raw_id):
        raise GraphError(
            f"@id {_raw_id!r} is a version-node id (…/v/N); version nodes are "
            "created by the versioned *Update tools, not CreateEntity")
    result = _store_jsonld(doc, validate=validate)
    return _jsonld(result, echo=echo, extra_context=user_ctx or None)

@mcp.tool()
@_telemetry
@_handle_graph_errors
def GraphQuery(
    cypher: str,
    params: Optional[dict] = None,
                    echo: bool = False,
) -> str:
    """Execute a raw openCypher query against Neptune Analytics.

    This is the open-world escape hatch — raw Cypher with no schema
    validation and no GraphVersion check (by design).  Use typed tools
    for mutations; they handle provenance, embeddings, and validation.

    Neptune Analytics uses the One Graph data model — openCypher over an
    RDF-compatible property graph where node labels, edge types, and property
    keys can be full IRIs (backtick-quoted in queries).

    Key differences from Neo4j Cypher:
    - Labels/edges/properties can be IRIs: backtick-quote them
    - Prefixes are NOT expanded: `skos:Concept` is a literal label, not
      the SKOS IRI. Always use full IRIs; prefixed names silently match
      nothing on reads and create corrupt parallel labels on writes.
    - Parameters use $name syntax (no curly braces)
    - Some Neo4j functions (e.g., apoc.*) are not available
    - Vector search via neptune.algo.vectors.* procedures

    Examples:
        # List recent episodes (IRI label)
        MATCH (n:`http://aws.amazon.com/neptune/memory/vocab#Episode`)
        RETURN n.`http://purl.org/dc/terms/title` AS title
        ORDER BY n.`http://purl.org/dc/terms/created` DESC LIMIT 5

        # Find tasks in a scope (edge traversal)
        MATCH (t:`http://aws.amazon.com/neptune/memory/vocab#Task`)
              -[:`http://purl.org/dc/terms/isPartOf`]->(s {id: $scope})
        RETURN t.`http://purl.org/dc/terms/title` AS title,
               t.`http://aws.amazon.com/neptune/memory/vocab#priority` AS priority
        params: {"scope": "https://{endpoint}/scope/S-00008008"}

        # Count entities by type
        MATCH (n) RETURN labels(n) AS type, count(n) AS cnt ORDER BY cnt DESC

    Args:
        cypher: openCypher query string (Neptune Analytics dialect)
        params: Optional dict of query parameters, e.g. {"key": "value"} referenced as $key in the query
        echo: If false, omit echo (graph operations) from response

    Auditing: any query containing a write keyword (CREATE, MERGE, SET,
    DELETE, REMOVE, DROP, LOAD, CALL, FOREACH) is written to the local
    audit log with query, params, caller, session and result/error
    (redacted, size-capped). Read-only queries are not audited.
    """
    p = params if params else None
    if not _cypher_may_write(cypher):
        rows = _raw_query(cypher, p)
        return _jsonld({"results": rows, "count": len(rows)}, echo=echo)

    # audit every GraphQuery that can mutate the
    # graph. The destructive-mutation guard still runs first
    # inside _raw_query; rejected writes are audited with err.
    t0 = _time.time()
    try:
        rows = _raw_query(cypher, p)
    except Exception as e:
        _gq_audit(cypher, p, None, err=str(e), t0=t0)
        raise
    _gq_audit(cypher, p, {"count": len(rows),
                          "results": rows[:_GRAPHQUERY_AUDIT_MAX_ROWS],
                          "rows_truncated": len(rows) > _GRAPHQUERY_AUDIT_MAX_ROWS},
              t0=t0)
    return _jsonld({"results": rows, "count": len(rows)}, echo=echo)


def _gq_audit(cypher, params, res, *, t0, err=None):
    """Write a GraphQuery audit entry. Never raises: auditing must not
    change GraphQuery's outcome (a committed write must not look failed,
    and a GraphError must still reach _handle_graph_errors).

    Runs AFTER _raw_query (so after the destructive guard), and does
    nothing at all when NEPTUNE_MEMORY_AUDIT=0 — no context gathering,
    no serialization."""
    if os.environ.get("NEPTUNE_MEMORY_AUDIT", "1") == "0":
        return
    try:
        dur_ms = int((_time.time() - t0) * 1000)
        req = {"cypher": _gq_cap(cypher), "params": _gq_cap(params)}
        if res is not None:
            res = dict(res, results=_gq_cap(res.get("results")))
        audit_write("GraphQuery", req, res, err=err, dur_ms=dur_ms,
                    extra=_graphquery_audit_context())
    except Exception as audit_err:  # pragma: no cover — defensive
        try:
            print(f"[NeptuneMemory audit] GraphQuery audit failed: "
                  f"{type(audit_err).__name__}", file=sys.stderr)
        except Exception:
            pass


def _gq_cap(value, limit: int = None):
    """Bound an audit field by serialized size. Values over the limit are
    replaced by a marker with the original size and a truncated prefix."""
    limit = limit or _GRAPHQUERY_AUDIT_MAX_BYTES
    if value is None:
        return None
    try:
        s = value if isinstance(value, str) else json.dumps(
            value, ensure_ascii=False, default=str)
    except Exception:
        s = str(value)
    if len(s) <= limit:
        return value
    return {"truncated": True, "bytes": len(s), "head": s[:limit]}


# Mutation detection for GraphQuery auditing. Deliberately over-inclusive:
# a false positive costs one audit line; a false negative loses forensics.
# CALL is included because procedures may write. Keywords inside string
# literals or comments also trigger auditing (fail toward audit).
import re as _gq_re
_RE_CYPHER_MAY_WRITE = _gq_re.compile(
    r'\b(CREATE|MERGE|SET|DELETE|REMOVE|DROP|LOAD|CALL|FOREACH)\b',
    _gq_re.IGNORECASE)
_GRAPHQUERY_AUDIT_MAX_ROWS = 50
_GRAPHQUERY_AUDIT_MAX_BYTES = 32 * 1024  # per field (cypher, params, results)


def _cypher_may_write(cypher) -> bool:
    """True unless the query is clearly read-only. Unknown input → True."""
    if not isinstance(cypher, str):
        return True
    return bool(_RE_CYPHER_MAY_WRITE.search(cypher))


def _graphquery_audit_context() -> dict:
    """Session/agent attribution for GraphQuery audit entries (best-effort).

    Side-effect free: reads the cached session id (else the pinned one, else
    the state file) rather
    than calling graph._get_session_id(), which on a worker's first call
    writes a session→task link (_link_session_to_task)."""
    ctx = {"agent_iri": os.environ.get("NEPTUNE_MEMORY_AGENT_IRI", ""),
           "agent_name": os.environ.get("NEPTUNE_MEMORY_AGENT_NAME", ""),
           "pid": os.getpid()}
    try:
        import neptune_memory.graph as _g
        from neptune_memory import session_identity as _si_audit
        _cached = _g._session_id_cached
        ctx["session"] = (_cached if _cached is not None and _cached is not _g._SESSION_UNRESOLVED
                          else (_si_audit.to_iri(_g._session_pinned) if _g._session_pinned
                                else _si_audit.read_session_id())
                          or "unknown")
    except Exception:
        ctx["session"] = "unknown"
    return ctx


def _context_scope_next(scope_iri: str) -> Optional[str]:
    """The one memory:contextScope target of a scope (run scope -> the scope
    the work was requested from), or None. Shared by _resolve_walk_scopes and
    _context_chain so reads and IBIS placement follow the same link."""
    rows = _query_read(
        f"MATCH (s {{id: $sid}})-[:`{MEMORY_CONTEXT_SCOPE}`]->(ctx) "
        f"RETURN ctx.id AS sid LIMIT 1",
        {"sid": scope_iri})
    return rows[0]["sid"] if rows and rows[0].get("sid") else None


def _context_chain(scope_iri: str) -> list[str]:
    """scope_iri followed by every scope reached over memory:contextScope, in
    order, with the same rule as _resolve_walk_scopes(scope_walk="up"): one
    edge per hop, stop on a cycle; the walk checks its depth bound on entry and
    still includes the scope it entered with, so it reaches hop MAX_SCOPE_DEPTH+1
    and so does this. For a run scope this is [run, ..., origin];
    for any other scope it is [scope_iri]. Only nodes with a scope-kind label
    are returned, as in _explicit_scope_iris and _scope_set: a contextScope
    target that is not a scope is walked through but never placed into."""
    chain = [scope_iri]
    while len(chain) <= MAX_SCOPE_DEPTH + 1:
        nxt = _context_scope_next(chain[-1])
        if not nxt or nxt in chain:
            break
        chain.append(nxt)
    if len(chain) == 1:
        return chain
    rows = _query_read(
        "UNWIND $ids AS i MATCH (s {id: i}) "
        "WHERE any(l IN labels(s) WHERE l IN $labels) RETURN s.id AS sid",
        {"ids": chain[1:], "labels": list(SCOPE_KIND_LABELS.values())}) or []
    scoped = {r["sid"] for r in rows if r.get("sid")}
    return [chain[0]] + [c for c in chain[1:] if c in scoped]


def _resolve_walk_scopes(scope_id: str, scope_walk: str,
                         _depth: int = 0, _visited: set | None = None) -> set:
    """Return set of scope IDs reachable from scope_id via scope_walk direction.

    Always includes the scope_id itself (0-hop).

    For scope_walk="up": after traversing skos:narrower ancestors, also follows
    a single memory:contextScope edge (if present) and recurses. This enables
    context inheritance for run scopes in the __execution namespace — they
    inherit constraints/decisions from their linked governance scope without
    being hierarchical children of it.

    _visited tracks already-processed scope IDs across recursion levels to
    detect cycles efficiently (O(1) per check) rather than relying solely on
    the _depth bound.
    """
    if _visited is None:
        _visited = set()
    if scope_id in _visited or _depth > MAX_SCOPE_DEPTH:
        return {scope_id}
    _visited.add(scope_id)

    if scope_walk == "exact":
        return {scope_id}
    elif scope_walk == "up":
        rows = _vlp_query_read(
            f"MATCH (anc)-[:`{SKOS_NARROWER}`*0..{MAX_SCOPE_DEPTH}]->(s {{id: $sid}}) RETURN DISTINCT anc.id AS sid",
            {"sid": scope_id})
        result = {r["sid"] for r in rows}
        # Follow memory:contextScope if present (execution namespace → governance scope)
        ctx = _context_scope_next(scope_id)
        if ctx and ctx not in _visited:
            result |= _resolve_walk_scopes(ctx, "up", _depth + 1, _visited)
        return result
    elif scope_walk == "down":
        rows = _vlp_query_read(
            f"MATCH (s {{id: $sid}})-[:`{SKOS_NARROWER}`*0..{MAX_SCOPE_DEPTH}]->(desc) RETURN DISTINCT desc.id AS sid",
            {"sid": scope_id})
        return {r["sid"] for r in rows}
    else:  # "both" — union of up + down
        return _resolve_walk_scopes(scope_id, "up", _depth) | \
               _resolve_walk_scopes(scope_id, "down", _depth)


def _to_short_form(iri: str) -> str:
    """Strip graph base URL to get short-form path (scope/S-xxx, episode/E-xxx)."""
    if not iri:
        return iri
    for prefix in ('https://', 'http://'):
        if iri.startswith(prefix):
            idx = iri.find('/', len(prefix))
            if idx >= 0:
                return iri[idx + 1:]
    return iri


def _dedup_key(result: dict) -> str:
    """Extract endpoint-independent ID for dedup (short-form path)."""
    raw = result.get('@id') or result.get('id', '')
    return _to_short_form(raw)


def _merge_results(graph_results: list[dict], daemon_results: list[dict], limit: int, max_text_length: int = 0) -> dict:
    """RRF merge — rank-based, score-agnostic dedup by short-form path ID."""
    _K = 60
    entries = {}  # dedup_key → {score, result, sources}

    for rank, r in enumerate(graph_results):
        key = _dedup_key(r)
        if key not in entries:
            entries[key] = {'score': 0.0, 'result': r, 'sources': []}
        entries[key]['score'] += 1.0 / (_K + rank + 1)
        entries[key]['sources'].append('graph')

    for rank, r in enumerate(daemon_results):
        key = _dedup_key(r)
        if key not in entries:
            entries[key] = {'score': 0.0, 'result': r, 'sources': [], 'bm25_score': r.get('score')}
        else:
            entries[key]['bm25_score'] = r.get('score')
        entries[key]['score'] += 1.0 / (_K + rank + 1)
        entries[key]['sources'].append('local')

    ranked = sorted(entries.values(), key=lambda x: -x['score'])
    results = []
    for e in ranked[:limit]:
        item = dict(e['result'])
        # Graph hits are already cut to max_text_length at the call site
        # (when max_text_length > 0); daemon hits were copied wholesale, making
        # them ~5x larger per result and a default limit=100 hybrid response
        # ~30k tokens. Cap them here so both arms cost the same per hit.
        # When max_text_length is 0 (default), no truncation is applied.
        for _f in ('description', 'abstract', 'agent_response', 'text', 'summary'):
            _v = item.get(_f)
            if isinstance(_v, str) and max_text_length > 0 and len(_v) > max_text_length:
                item[_f] = _v[:max_text_length]
        item['rrf_score'] = round(e['score'], 4)
        item['found_in'] = e['sources']
        if e.get('bm25_score') is not None:
            item['bm25_score'] = e['bm25_score']
        results.append(item)

    has_more = len(ranked) > limit
    overlap = sum(1 for e in entries.values() if len(e['sources']) > 1)
    return {'results': results, 'count': min(len(ranked), limit),
            'has_more': has_more, 'method': 'hybrid',
            'sources': {'graph': len(graph_results), 'local': len(daemon_results), 'overlap': overlap}}


# GraphSearch keyword path: (label, field, extra) per searchable label.  The
# field is both what the keyword arm matches against and what it returns as
# the hit's text.  Episodes use memory:agentResponse, not dcterms:abstract:
# every automated path derives the abstract from the prompt, so matching and
# labelling on it surfaced episodes by the question rather than the answer
# (same defect _display_name_coalesce fixes for the vector and list arms).
_KEYWORD_SEARCH_TARGETS = (
    (IBIS_ISSUE, DCTERMS_DESC, None), (IBIS_POSITION, DCTERMS_DESC, None),
    (IBIS_ARGUMENT, MEMORY_CLAIM, None), (MEMORY_EVIDENCE, DCTERMS_DESC, None),
    (MEMORY_CONSTRAINT, DCTERMS_DESC, None),
    (MEMORY_EPISODE, MEMORY_AGENT_RESP, None), (MEMORY_DECISION, MEMORY_QUESTION, None),
    (MEMORY_PROCEDURE, DCTERMS_TITLE, None), (MEMORY_RESOURCE, DCTERMS_TITLE, None),
    (MEMORY_TASK, DCTERMS_TITLE, None),
    (PROV_PERSON, SCHEMA_NAME, None), (PROV_SOFTWARE_AGENT, SCHEMA_NAME, None),
    (ORG_ORGANIZATION, SCHEMA_NAME, None),
)

@mcp.tool()
@_telemetry
@_handle_graph_errors
def GraphSearch(
    query: str,
    types: Optional[list[str]] = None,
    tags: Optional[list[str]] = None,
    scope_id: Optional[str] = None,
    scope_walk: Literal["exact", "up", "down", "both"] = "exact",
    since: Optional[str] = None,
    until: Optional[str] = None,
    audience: Optional[str] = None,
    include_s3: bool = False,
    limit: Optional[int] = None,
    max_text_length: Optional[int] = None,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Search the IBIS graph for knowledge relevant to a question.

    Uses vector similarity (Titan embeddings) when available, falls back to keyword matching.
    Set include_s3=True to also search S3Vectors cold-tier (overflowed content).

    All filters are AND — results must match every specified filter.

    Behavior by parameter combination:
        query only          → Vector similarity search across all entities
        types only (no query) → Label scan — list entities of those types
        query + types       → Vector search, then filter to matching types
        query + scope_id    → Vector search, then filter to scope members
        No query, no types  → Returns nothing useful — provide at least one

    The query string is embedded via Titan V2 and matched by cosine similarity.
    Entities created outside the MCP server (e.g., by hooks) may not have
    embeddings and won't appear in vector search results. Use GraphQuery with
    openCypher for direct label/property queries when vector search misses.

    Examples:
        Find all episodes:       GraphSearch("", types=["episode"])
        Semantic search:         GraphSearch("authentication approach", types=["decision"])
        Everything in a scope:   GraphSearch("", scope_id="S-abc123")
        Room posts:              GraphSearch("", types=["episode"], audience="actor/ORG-ed826725")

    Args:
        query: Natural language question or keywords
        types: Filter by node type — short names: Issue, Position, Argument, Evidence, Episode, Decision, Procedure, Resource, Constraint, Task, Room. Also accepts prefixed (ibis:Issue, memory:Resource) or full IRIs. Matching is case-insensitive.
        tags: Filter by tag labels (AND — all must match)
        scope_id: Filter by scope
        scope_walk: How to traverse scope hierarchy with scope_id.
            "exact" (default) — exact scope only
            "up" — include entities from ancestor scopes
            "down" — include entities from descendant scopes
            "both" — full tree (ancestors + descendants)
            Ignored when scope_id is not provided.
        since: ISO datetime (UTC, Z suffix) — results created at or after this (inclusive)
        until: ISO datetime (UTC, Z suffix) — results created before this (exclusive)
        audience: Filter by room (as:audience edge). Accepts room IRI or
            short form (actor/ORG-xxxxxxxx, ORG-xxxxxxxx). Merges local
            and graph results as other parameters do. Use with
            types=["episode"] to drill down into a room's posts.
        include_s3: Also search S3Vectors cold-tier for overflowed content
        limit: Max results. Default 100 if not specified.
        max_text_length: Max characters for text fields (description, abstract,
            agent_response, text, summary) in each result. Default None returns
            full text (no truncation). Set to 200 for compact results, or any
            non-negative integer to cap at that length. 0 means no truncation.
            Negative values return an error.
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    scope_id = _resolve_id(scope_id) if scope_id else scope_id
    if scope_walk not in ("exact", "up", "down", "both"):
        return json.dumps({"error": "scope_walk must be one of: exact, up, down, both"})
    if since and not since.endswith('Z'):
        return json.dumps({"error": "since must be UTC (end with Z)"})
    if until and not until.endswith('Z'):
        return json.dumps({"error": "until must be UTC (end with Z)"})
    effective_limit = limit if limit is not None else DEFAULT_SEARCH_LIMIT
    if max_text_length is not None and max_text_length < 0:
        return json.dumps({"error": "max_text_length must be a non-negative integer"})
    effective_text_length = max_text_length if max_text_length is not None else 0
    # Resolve type names to label IRIs. Accepts:
    #   - short names: "issue", "resource"
    #   - prefixed names: "ibis:Issue", "memory:Resource" (using JSON-LD @context prefixes)
    #   - full IRIs: "https://vocab.methodandstructure.com/ibis#Issue"
    _short_map = {
        "issue": IBIS_ISSUE, "position": IBIS_POSITION, "argument": IBIS_ARGUMENT,
        "evidence": MEMORY_EVIDENCE, "episode": MEMORY_EPISODE, "decision": MEMORY_DECISION,
        "procedure": MEMORY_PROCEDURE, "resource": MEMORY_RESOURCE, "constraint": MEMORY_CONSTRAINT,
        "task": MEMORY_TASK, "toolaction": MEMORY_TOOL_ACTION,
        "person": PROV_PERSON, "agent": PROV_SOFTWARE_AGENT, "organization": ORG_ORGANIZATION,
        "room": MEMORY_ROOM,
    }
    type_iris = set()
    for t in (types or []):
        tl = t.lower().strip()
        if tl in _short_map:
            type_iris.add(_short_map[tl])
        elif ":" in t and not t.startswith("http") and not t.startswith("urn:"):
            # prefix:localName — expand using JSON-LD context
            prefix, local = t.split(":", 1)
            base = _JSONLD_CONTEXT.get(prefix)
            if base:
                type_iris.add(f"{base}{local}")
            else:
                type_iris.add(t)  # pass through unknown prefixes
        else:
            type_iris.add(t)  # full IRI or unknown — pass through
    type_iris = type_iris or None
    # Validate all resolved labels before Cypher interpolation.
    # Labels from _short_map and _JSONLD_CONTEXT are safe (known vocabulary
    # IRIs). The pass-through paths accept full IRIs or unresolved prefixed
    # names — validate they are safe for backtick-quoting in Cypher.
    if type_iris:
        for label in type_iris:
            _validate_iri_for_cypher(label)

    # Dual-backend: query daemon when Episode is requested OR when types=None (unfiltered)
    _storage_mode = os.environ.get("NEPTUNE_MEMORY_EPISODE_STORAGE", "local")
    _episode_requested = (type_iris is None or MEMORY_EPISODE in type_iris) and _storage_mode in ("local", "both")

    # Normalize audience for both arms (daemon: canonical short form; graph: full IRI)
    _daemon_audience: Optional[str] = None
    _audience_iri: Optional[str] = None
    if audience:
        from neptune_memory.rooms import _canonical_audience
        try:
            _daemon_audience = _canonical_audience(audience)
        except ValueError:
            return json.dumps({"error": "audience must be a room id (actor/ORG-xxxxxxxx)"})
        _audience_iri = _resolve_id(audience)

    def _merge_daemon(result_dict):
        """If Episode requested, query daemon backend and merge results."""
        if not _episode_requested:
            return result_dict
        # _daemon_scopes is the walk-expanded set, not the exact scope: nothing
        # here can recover a hit the daemon never returned, so scope_walk has to
        # be honoured in the pushdown. Computed once below, with the graph
        # membership set, so both arms filter on the same scopes.
        _idx_t0 = _time.time()
        try:
            daemon_raw = _daemon_search(
                query, since=since, until=until, scope_id=_daemon_scopes,
                audience=_daemon_audience, limit=effective_limit,
            )
        finally:
            _idx_elapsed = int((_time.time() - _idx_t0) * 1000)
            try:
                _timing.index_ms = (getattr(_timing, 'index_ms', 0) or 0) + _idx_elapsed
            except Exception:
                pass
        if not isinstance(daemon_raw, list) or not daemon_raw:
            return result_dict
        daemon_norm = _normalize_daemon(daemon_raw)
        # Scope is filtered by the daemon only (pushed down above). Re-checking
        # it here against the graph can only subtract, and subtracts wrongly
        # whenever the graph lags the index — a missing dcterms:isPartOf edge
        # means "not known yet", not "wrong scope".
        # Known gap: the daemon's scope comes from immutable JSONL, so a later
        # ScopeAddMember is never reflected and scope_id is not AND-enforced on
        # this arm. Fixing that needs a reindex hook, not a post-filter.
        #
        # Tags are filtered here only: a tag is a graph edge the daemon cannot
        # see. tag_ids holds full IRIs and hits hold short paths, so normalize
        # both — comparing across namespaces drops every hit.
        if tag_ids is not None:
            _tag_short = {_to_short_form(x) for x in tag_ids}
            daemon_norm = [
                d for d in daemon_norm
                if _to_short_form(d.get("@id") or d.get("id", "")) in _tag_short
            ]
        merged = _merge_results(result_dict.get("results", []), daemon_norm, effective_limit, effective_text_length)
        result_dict["results"] = merged["results"]
        result_dict["count"] = merged["count"]
        result_dict["has_more"] = merged["has_more"]
        result_dict["method"] = merged["method"]
        result_dict["sources"] = merged["sources"]
        return result_dict

    # Pre-compute scope and tag membership sets for post-filtering
    scope_ids = None
    # Read by _merge_daemon, a closure called only below this point.
    _daemon_scopes = None
    walk_sids = None  # scope IRIs for Cypher push-down (list path)
    if scope_id:
        walk_scopes = _resolve_walk_scopes(scope_id, scope_walk)
        # Drop falsy entries: _daemon_search omits them, and an all-empty list
        # would widen the search to every scope instead of failing.
        _daemon_scopes = sorted(
            {s for s in (_to_short_form(x) for x in walk_scopes if x) if s}
        ) or [_to_short_form(scope_id)]
        walk_sids = list(walk_scopes)
        scope_ids = {r["nid"] for r in _query_read(
            f"MATCH (n)-[:`{DCTERMS_IS_PART_OF}`]->(s) WHERE s.id IN $sids RETURN DISTINCT n.id AS nid",
            {"sids": walk_sids})}
    tag_ids = None
    if tags:
        tag_norms = [t.lower().strip().replace(" ", "-") for t in tags]
        # Nodes that have ALL specified tags (AND semantics)
        for tn in tag_norms:
            tagged = {r["nid"] for r in _query_read(
                f"MATCH (n)-[:`{DCTERMS_SUBJECT}`]->(c:`{SKOS_CONCEPT}` {{`{SKOS_PREF_LABEL}`: $tn}}) RETURN n.id AS nid",
                {"tn": tn})}
            tag_ids = tagged if tag_ids is None else tag_ids & tagged
    # Every graph arm runs regardless of storage mode (graph-resident episodes
    # exist from earlier graph/both runs and other writers), so the audience
    # filter must apply in every mode. It is never materialized
    # (a room's post count is unbounded): the list and keyword
    # arms join on as:audience inside their LIMITed queries, and the vector
    # arm checks only its own topK candidates (_audience_members).
    def _audience_members(ids):
        """The subset of ids addressed to the audience room (bounded by ids)."""
        if not ids:
            return set()
        return {r["nid"] for r in _query_read(
            f"UNWIND $ids AS nid MATCH (n {{id: nid}})-[:`{AS_AUDIENCE}`]->"
            f"(room {{id: $rid}}) RETURN n.id AS nid",
            {"ids": list(ids), "rid": _audience_iri})}

    def _passes_filters(nid):
        if scope_ids is not None and nid not in scope_ids: return False
        if tag_ids is not None and nid not in tag_ids: return False
        return True

    # Try vector search first
    # Bedrock rejects empty inputText (minLength 1). Empty or
    # whitespace queries are the documented list/scope forms — skip the
    # vector arm and fall through to the list/keyword paths below.
    used_vertex_filter = False
    if not (query or "").strip():
        results = []
    else:
        emb = _embed(query, purpose="query")
        emb_str = "[" + ",".join(str(x) for x in emb) + "]"
        # Build vertexFilter for type labels (pushed into HNSW search).
        # Values are escaped via json.dumps to prevent injection.
        import json as _json
        vf_str = ""
        if type_iris:
            items = list(type_iris)
            if len(items) == 1:
                vf_str = f'{{equals:{{property: "~label", value: {_json.dumps(items[0])}}}}}'
            else:
                vf_str = f'{{in:{{property: "~label", value: {_json.dumps(items)}}}}}'
        # Increase topK when scope/tag post-filtering is needed
        base_k = min(effective_limit * 3, 200)
        topk = min(base_k * 5, 1000) if (scope_ids is not None or tag_ids is not None or _audience_iri) else base_k
        vf_param = f", vertexFilter: {vf_str}" if vf_str else ""
        used_vertex_filter = False
        try:
            results = _query_read(
                f"CALL neptune.algo.vectors.topK.byEmbedding({{embedding: {emb_str}, topK: {topk}{vf_param}}}) "
                f"YIELD node, score "
                f"RETURN node.id AS id, labels(node) AS types, "
                f"{_display_name_coalesce('node')} AS text, "
                f"node.`{DCTERMS_CREATED}` AS created, score "
                f"ORDER BY score")
            used_vertex_filter = bool(vf_str)
        except Exception as exc:
            # Fallback: old API without vertexFilter (local container / older Neptune)
            if "topK.byEmbedding" not in str(exc) and "vertexFilter" not in str(exc):
                raise  # Re-raise non-API-compat errors
            results = _query_read(
                f"CALL neptune.algo.vectors.topKByEmbedding({emb_str}, {{topK: {base_k}}}) "
                f"YIELD node, score "
                f"RETURN node.id AS id, labels(node) AS types, "
                f"{_display_name_coalesce('node')} AS text, "
                f"node.`{DCTERMS_CREATED}` AS created, score "
                f"ORDER BY score")
    # Audience: one bounded membership check over the topK candidates.
    _aud_ok = (_audience_members({r["id"] for r in results if r.get("id")})
               if _audience_iri else None)
    filtered = []
    for r in results:
        if not r.get("id"): continue
        if _aud_ok is not None and r["id"] not in _aud_ok: continue
        node_types = r.get("types") or []
        if type_iris and not used_vertex_filter and not any(t in type_iris for t in node_types): continue
        if since and r.get("created") and r["created"] < since: continue
        if until and r.get("created") and r["created"] >= until: continue
        if not _passes_filters(r["id"]): continue
        _txt = (r["text"] or "")
        if effective_text_length > 0:
            _txt = _txt[:effective_text_length]
        filtered.append({"id": r["id"], "type": node_types[0] if node_types else None, "text": _txt,
                         "score": round(r["score"], 1)})
        if len(filtered) > effective_limit: break
    if filtered:
        has_more = len(filtered) > effective_limit
        if has_more: filtered = filtered[:effective_limit]
        result = {"query": query, "method": "vector", "results": filtered, "limit": effective_limit, "max_text_length": effective_text_length, "has_more": has_more}
        if include_s3:
            s3h = []
            for hit in _s3v_search(query, top_k=effective_limit):
                meta = hit.get("metadata", {})
                s3h.append({"id": hit["id"], "type": "s3_overflow",
                            "text": meta.get("summary", "")[:effective_text_length] if effective_text_length > 0 else meta.get("summary", ""),
                            "s3_uri": meta.get("s3_uri", ""),
                            "distance": round(hit.get("distance", 0), 3)})
            if s3h: result["s3_results"] = s3h
        return _jsonld(_merge_daemon(result), echo=echo)

    # Keyword fallback
    words = [w.lower() for w in query.split() if len(w) > 2]
    # GraphSearch("", scope_id=...) is the documented "everything
    # in a scope" form. With no types it used to embed "" (Bedrock rejects it);
    # list every known entity type in the scope instead.
    list_labels = type_iris
    if not list_labels and not (query or "").strip() and walk_sids is not None:
        list_labels = set(_short_map.values())
    if not words and list_labels:
        # No meaningful query but types specified — list all of that type.
        # When scope/tag filtering is active, push filters into Cypher
        # so the LIMIT applies to filtered results, not a global label scan.
        # Without this, a small limit can exhaust on unfiltered nodes
        # and return zero matching hits (the GraphSearch scope_id bug).
        results = []
        seen_ids: set = set()
        # With multiple types, a node with several labels can appear in
        # more than one per-label query.  Fetch limit+1 per label so
        # each label independently signals "there may be more," then
        # dedup, sort, and apply a single has_more over the merged set.
        fetch_limit = effective_limit + 1
        _tag_id_list = sorted(tag_ids) if tag_ids is not None else None
        for label in list_labels:
            # Build WHERE clauses and params for scope/tag push-down
            joins = ""
            wheres = []
            params: dict = {"lim": fetch_limit}
            if walk_sids is not None:
                joins += f"-[:`{DCTERMS_IS_PART_OF}`]->(s) "
                wheres.append("s.id IN $sids")
                params["sids"] = walk_sids
            if _tag_id_list is not None:
                wheres.append("n.id IN $tids")
                params["tids"] = _tag_id_list
            if _audience_iri:
                joins = f"-[:`{AS_AUDIENCE}`]->(aud {{id: $rid}}) " + (
                    f", (n)-[:`{DCTERMS_IS_PART_OF}`]->(s) " if walk_sids is not None else "")
                params["rid"] = _audience_iri
            if since:
                wheres.append(f"(n.`{DCTERMS_CREATED}` IS NULL OR n.`{DCTERMS_CREATED}` >= datetime($since))")
                params["since"] = since
            if until:
                wheres.append(f"(n.`{DCTERMS_CREATED}` IS NULL OR n.`{DCTERMS_CREATED}` < datetime($until))")
                params["until"] = until
            where_clause = f"WHERE {' AND '.join(wheres)} " if wheres else ""
            distinct = "DISTINCT " if joins else ""
            for r in _query_read(
                    f"MATCH (n:`{label}`){joins}"
                    f"{where_clause}"
                    f"RETURN {distinct}n.id AS id, "
                    f"{_display_name_coalesce()} AS text, "
                    f"n.`{DCTERMS_CREATED}` AS created, "
                    f"coalesce(n.`{DCTERMS_SOURCE}`, n.`{MEMORY_URI}`, '') AS uri "
                    f"ORDER BY n.`{DCTERMS_CREATED}` DESC LIMIT $lim",
                    params):
                rid = r["id"]
                if rid in seen_ids:
                    continue
                seen_ids.add(rid)
                _txt = (r["text"] or "")
                if effective_text_length > 0:
                    _txt = _txt[:effective_text_length]
                entry = {"id": rid, "type": label, "text": _txt}
                if r.get("created"): entry["created"] = r["created"]
                if r.get("uri"): entry["uri"] = r["uri"]
                results.append(entry)
        # Sort merged results by created DESC for consistent ordering
        # across types; entries without created sort last.
        results.sort(key=lambda e: e.get("created", ""), reverse=True)
        has_more = len(results) > effective_limit
        return _jsonld(_merge_daemon({"query": query, "method": "list", "results": results[:effective_limit],
                        "limit": effective_limit, "max_text_length": effective_text_length, "has_more": has_more}), echo=echo)
    if not words:
        # The graph arm has nothing, but BM25 indexes the short tokens the
        # >2-char filter above discarded ("s3", "v2"), and query="" + scope_id is
        # the documented "everything in a scope" call. Erroring out here skipped
        # the daemon entirely and lost the lexical arm for both.
        if _episode_requested:
            empty = {"query": query, "method": "keyword", "results": [],
                     "limit": effective_limit, "max_text_length": effective_text_length, "has_more": False}
            merged = _merge_daemon(empty)
            if merged.get("results"):
                return _jsonld(merged, echo=echo)
        return json.dumps({"error": "Query too short"})
    hits = {}
    search_targets = _KEYWORD_SEARCH_TARGETS
    _kw_tag_id_list = sorted(tag_ids) if tag_ids is not None else None
    for w in words[:5]:
        for label, field, extra in search_targets:
            if type_iris and label not in type_iris: continue
            extra_ret = f", n.`{extra}` AS extra" if extra else ""
            # Build query with scope/tag push-down when filters are active
            joins = ""
            wheres = [f"toLower(n.`{field}`) CONTAINS $w"]
            kw_params: dict = {"w": w}
            if walk_sids is not None:
                joins += f"-[:`{DCTERMS_IS_PART_OF}`]->(s) "
                wheres.append("s.id IN $sids")
                kw_params["sids"] = walk_sids
            if _kw_tag_id_list is not None:
                wheres.append("n.id IN $tids")
                kw_params["tids"] = _kw_tag_id_list
            if _audience_iri:
                joins = f"-[:`{AS_AUDIENCE}`]->(aud {{id: $rid}}) " + (
                    f", (n)-[:`{DCTERMS_IS_PART_OF}`]->(s) " if walk_sids is not None else "")
                kw_params["rid"] = _audience_iri
            if since:
                wheres.append(f"(n.`{DCTERMS_CREATED}` IS NULL OR n.`{DCTERMS_CREATED}` >= datetime($since))")
                kw_params["since"] = since
            if until:
                wheres.append(f"(n.`{DCTERMS_CREATED}` IS NULL OR n.`{DCTERMS_CREATED}` < datetime($until))")
                kw_params["until"] = until
            distinct = "DISTINCT " if joins else ""
            rows = _query_read(
                f"MATCH (n:`{label}`){joins}"
                f"WHERE {' AND '.join(wheres)} "
                f"RETURN {distinct}n.id AS id, n.`{field}` AS text, "
                f"n.`{DCTERMS_CREATED}` AS created{extra_ret} LIMIT {_KW_PER_QUERY_LIMIT}",
                kw_params)
            for r in rows:
                nid = r["id"]
                if not _passes_filters(nid): continue
                if nid not in hits:
                    _txt = (r["text"] or "")
                    if effective_text_length > 0:
                        _txt = _txt[:effective_text_length]
                    hits[nid] = {"id": nid, "type": label, "text": _txt, "score": 0}
                    if extra and r.get("extra"): hits[nid]["status"] = r["extra"]
                hits[nid]["score"] += 1
    ranked = sorted(hits.values(), key=lambda x: -x["score"])[:effective_limit + 1]
    has_more = len(ranked) > effective_limit
    if has_more: ranked = ranked[:effective_limit]

    # S3Vectors cold-tier search
    s3_results = []
    if include_s3 and query.strip():
        for hit in _s3v_search(query, top_k=effective_limit):
            meta = hit.get("metadata", {})
            s3_results.append({"id": hit["id"], "type": "s3_overflow",
                               "text": meta.get("summary", "")[:effective_text_length] if effective_text_length > 0 else meta.get("summary", ""),
                               "s3_uri": meta.get("s3_uri", ""),
                               "distance": round(hit.get("distance", 0), 3)})

    result = {"query": query, "method": "keyword", "matches": len(hits), "results": ranked,
              "limit": effective_limit, "max_text_length": effective_text_length, "has_more": has_more}
    if s3_results:
        result["s3_results"] = s3_results
    return _jsonld(_merge_daemon(result), echo=echo)

@mcp.tool()
@_telemetry
@_handle_graph_errors
def MCACritique(echo: bool = False, validate: bool = True) -> str:
    """Run MCA critique checks on the IBIS graph.

    Metacognitive analysis — flags common deliberation problems:
    (1) open issues with no positions (unanswered questions),
    (2) open issues with competing positions and no adoption (unresolved debates),
    (3) arguments with no supporting evidence (unjustified claims),
    (4) evidence with no grounds or backs edges (orphaned research).

    Args:
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    report = {}

    # Unanswered: open issues with no positions
    report["unanswered"] = _query_read(
        f"MATCH (i:`{IBIS_ISSUE}`)-[:`{MEMORY_STATUS}`]->(st {{id: $status_open}}) "
        f"WHERE NOT ()-[:`{IBIS_RESPONDS_TO}`]->(i) "
        f"RETURN i.id AS id, i.`{DCTERMS_DESC}` AS text",
        {"status_open": STATUS_OPEN})

    # Conflicted: open issues with multiple exploring positions
    conflicted_issues = _query_read(
        f"MATCH (i:`{IBIS_ISSUE}`)-[:`{MEMORY_STATUS}`]->({{id: $status_open}}) "
        f"MATCH (p:`{IBIS_POSITION}`)-[:`{IBIS_RESPONDS_TO}`]->(i), (p)-[:`{MEMORY_STATUS}`]->({{id: $status_exploring}}) "
        f"WITH i, collect({{id: p.id, text: p.`{DCTERMS_DESC}`}}) AS positions "
        "WHERE size(positions) > 1 "
        f"RETURN i.id AS id, i.`{DCTERMS_DESC}` AS text, positions",
        {"status_open": STATUS_OPEN, "status_exploring": STATUS_EXPLORING})
    report["conflicted"] = conflicted_issues

    # Unsupported: arguments with no evidence (grounds or backs)
    report["unsupported"] = _query_read(
        f"MATCH (a:`{IBIS_ARGUMENT}`)-[:`{IBIS_SUPPORTS}`|`{IBIS_OPPOSES}`]->(target) "
        f"WHERE (target:`{IBIS_POSITION}` OR target:`{IBIS_ARGUMENT}`) "
        f"AND NOT (:`{MEMORY_EVIDENCE}`)-[:`{MEMORY_GROUNDS}`]->(a) "
        f"AND NOT (:`{MEMORY_EVIDENCE}`)-[:`{MEMORY_BACKS}`]->(a) "
        f"RETURN DISTINCT a.id AS id, a.`{MEMORY_CLAIM}` AS claim")

    # Orphaned evidence: evidence with no grounds or backs edges
    report["orphaned_evidence"] = _query_read(
        f"MATCH (e:`{MEMORY_EVIDENCE}`) "
        f"WHERE NOT (e)-[:`{MEMORY_GROUNDS}`]->() AND NOT (e)-[:`{MEMORY_BACKS}`]->() "
        f"RETURN e.id AS id, e.`{DCTERMS_DESC}` AS summary")

    report["summary"] = {k: len(v) for k, v in report.items() if k != "summary"}
    return _jsonld(report, echo=echo)

# ---------------------------------------------------------------------------
# Scope tools
# ---------------------------------------------------------------------------

_SCOPE_LABELS = SCOPE_KIND_LABELS  # canonical table lives in vocab.py

@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def ScopeCreate(name: str, kind: str,
                    ensure: bool = False,
                    parent_scope_id: Optional[str] = None,
                    echo: bool = False, validate: bool = True) -> str:
    """Create a scope container.

    Scopes organize entities. Use ScopeAddChild to build a hierarchy
    and ScopeAddMember to put entities into scopes.

    The kind resolves to a type in the memory:Scope hierarchy
    (rdfs:subClassOf). Raw openCypher does NOT expand prefixes — always
    use full backtick-quoted IRIs. Query all scopes via the hierarchy:

        MATCH (type)-[:`http://www.w3.org/2000/01/rdf-schema#subClassOf`*0..]->
              (root {id: "http://aws.amazon.com/neptune/memory/vocab#Scope"})

    Or filter by specific kind:

        MATCH (s:`http://aws.amazon.com/neptune/memory/vocab#Sprint`) RETURN s

    ensure=True makes the call idempotent — create-or-adopt instead of
    blind-create. The scope id derives deterministically from (kind, name[,
    parent]), an existing scope with that name (or id) is matched rather than
    duplicated — so a project built by hand adopts cleanly and a re-run
    converges instead of splitting the project's knowledge in two. With
    parent_scope_id, the match is parent-scoped (two projects' generically
    named children never cross-link), the parent joins the id derivation, and
    the skos:narrower link is created (cycle-checked). A half-finished earlier
    run — scope committed, parent link not — is healed by adoption. The reply
    carries "created": false when an existing scope was matched.

    Args:
        name: Human-readable name (e.g., "AuthService", "Sprint 12")
        kind: workspace | project | feature | component | focus |
              initiative | epic | sprint | milestone
        ensure: If true, create-or-adopt idempotently (deterministic id)
        parent_scope_id: With ensure, parent to match under and link to
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    label = _SCOPE_LABELS.get(kind)
    if not label:
        return json.dumps({"error": f"Unknown kind: {kind}. Use: {list(_SCOPE_LABELS.keys())}"})
    if not ensure:
        if parent_scope_id:
            return json.dumps({"error": "parent_scope_id requires ensure=True — "
                               "without ensure, link with ScopeAddChild"})
        doc = {"@type": label, "label": name}
        result = _store_jsonld(doc, validate=validate)
        return _jsonld(result, echo=echo)
    return _scope_ensure(name, kind, label, parent_scope_id, echo=echo)


def _scope_ensure(name: str, kind: str, label_iri: str,
                  parent_scope_id: Optional[str], echo: bool) -> str:
    """Create-or-adopt a scope by deterministic identity.

    Ported from the retired bootstrap engine's scope-ensure. Graph rules it
    keeps: match on the id PROPERTY (never ~id), count-0 after a mutation
    means the write MISSED (re-resolve, never blind-retry), and the label
    scopes every shared-property match — including the parent existence
    probe, which requires the parent to be a memory:Scope (a Task or
    Resource holding the id must not pass as a parent).

    Two accepted limitations (reviewed, kept by design):

    * With parent_scope_id, the label match walks the WHOLE subtree
      (*1..MAX_SCOPE_DEPTH), so a same-named deeper descendant is adopted
      rather than a new direct child being minted. That is dedup by design —
      "docs" existing anywhere under the project is the project's docs scope.
    * A pre-existing hand-built scope NOT yet linked under the parent is not
      found by the parent-scoped walk (only the deterministic-id conflict
      probe can adopt it, and only when its id happens to match). Link it
      under the parent manually first, or run the first ensure without a
      parent so the label leg matches it, then add the parent.
    """
    import hashlib as _hashlib
    import unicodedata as _ud
    # NFC-normalize before validating and hashing:
    # NFD "café" (e + combining accent) and NFC "café" are the same name to
    # a human but hashed to different scope ids — the exact split-project
    # hazard ensure exists to prevent.
    name = _ud.normalize("NFC", (name or "").strip())
    if not name or len(name) > 200 or _re.search(r"[`\x00-\x1f\x7f]|\$[{(]", name):
        return json.dumps({"error": "name must be one safe line (no newline, "
                           "backtick or ${/$( expansion), at most 200 chars"})

    def _local(*parts: str) -> str:
        # 12 hex chars = 48 bits: the 32-bit form's
        # 1%-collision birthday bound is ~9,300 ids — reachable within a
        # large deployment's lifetime once run scopes (one per project per
        # day) share the space. 48 bits moves it to ~2.4M. A collision is
        # loud either way (the taken-id conflict probe refuses), but the
        # recovery is manual, so not hitting it beats handling it.
        return "S-" + _hashlib.md5("\x1f".join(parts).encode()).hexdigest()[:12]

    parent_iri = None
    if parent_scope_id:
        parent_iri = _resolve_id(parent_scope_id)
        # Label-scoped: the parent must BE a scope (a Task or Resource holding
        # the id must not pass as a parent). Checked against MEMORY_SCOPE_TYPE
        # plus the kind table, in Python over labels(p): ensure-created scopes
        # carry the abstract memory:Scope label, but plain ScopeCreate writes
        # only the kind label (memory:Project, ...), and a probe on the
        # abstract label alone would refuse those legitimate parents.
        exists = _vlp_query_read(
            "MATCH (p {id: $pid}) RETURN labels(p) AS labels",
            {"pid": parent_iri})
        _scope_type_labels = set(_SCOPE_LABELS.values()) | {MEMORY_SCOPE_TYPE}
        if not exists or not _scope_type_labels.intersection(
                exists[0].get("labels") or []):
            return json.dumps({"error": "parent_scope_id does not exist or is "
                               f"not a scope: {parent_scope_id}"})

    # Kind is part of the identity, and so is the parent when given: "docs"
    # under project A and "docs" under project B are different scopes.
    legacy_iri = _iri("scope", _local(kind, name))
    scope_iri = (_iri("scope", _local(kind, name, parent_iri))
                 if parent_iri else legacy_iri)

    # Match by label OR deterministic id — label catches the hand-built scope
    # whose id is random; the id leg catches a scope whose label was edited.
    # With a parent, both legs walk down from that parent only.
    if parent_iri:
        rows = _vlp_query_read(
            f"MATCH (p {{id: $pid}})-[:`{SKOS_NARROWER}`*1..{MAX_SCOPE_DEPTH}]->"
            f"(s:`{label_iri}`) "
            f"WHERE s.`{RDFS_LABEL}` = $name OR s.id = $sid OR s.id = $legacy "
            f"RETURN DISTINCT s.id AS id",
            {"pid": parent_iri, "name": name, "sid": scope_iri, "legacy": legacy_iri})
    else:
        rows = _vlp_query_read(
            f"MATCH (s:`{label_iri}`) WHERE s.`{RDFS_LABEL}` = $name OR s.id = $sid "
            f"RETURN s.id AS id",
            {"name": name, "sid": scope_iri})
    ids = sorted(r["id"] for r in rows or [] if r.get("id"))
    found = (scope_iri if scope_iri in ids else ids[0]) if ids else None

    created = False
    if found:
        scope_iri = found
    else:
        conflict = _vlp_query_read("MATCH (n {id: $sid}) RETURN count(n) AS n",
                                   {"sid": scope_iri})
        if conflict and conflict[0].get("n"):
            # Is the "taken" node exactly this scope? A run that died between
            # the scope MERGE (committed) and the parent link (not) leaves it
            # unlinked, so the parent-scoped match above misses it. Adopt it
            # and let the parent link below heal the half-finished run.
            same = _vlp_query_read(
                f"MATCH (s:`{label_iri}` {{id: $sid}}) "
                f"WHERE s.`{RDFS_LABEL}` = $name RETURN s.id AS id",
                {"sid": scope_iri, "name": name})
            if not (same and same[0].get("id")):
                return json.dumps({"error": f"{scope_iri.rsplit('/', 1)[-1]} is taken "
                                   f"by a node that is not a {kind} scope named {name!r}"})
        else:
            rows = _query_write(
                f"MERGE (s:`{label_iri}`:`{MEMORY_SCOPE_TYPE}` {{id: $sid}}) "
                f"ON CREATE SET s.`{RDFS_LABEL}` = $name, "
                f"s.`{DCTERMS_CREATED}` = datetime($ts) RETURN s.id AS id",
                {"sid": scope_iri, "name": name, "ts": _now()},
                retry_on_conflict=True)
            # Re-prove with a differently shaped query: Neptune answers a
            # committed MERGE with an empty result set often enough that the
            # RETURN above is not on its own proof.
            proof = _vlp_query_read(
                f"MATCH (s:`{label_iri}` {{id: $sid}}) RETURN count(s) AS n",
                {"sid": scope_iri})
            if not proof or not proof[0].get("n"):
                return json.dumps({"error": f"scope MERGE missed for {name!r} — "
                                   "re-read and retry"})
            created = True
            # Same graph citizenship as the blind-create path (_store_jsonld):
            # provenance so the audit chain answers "which session made this
            # scope", and an embedding so GraphSearch can find it by meaning.
            # Best-effort — the scope exists either way, and a re-run adopts it.
            try:
                iid = _next_interaction("store:ScopeCreate(ensure)")
                _query_write(
                    f"MATCH (n {{id: $nid}}), (i {{id: $iid}}) "
                    f"MERGE (n)-[:`{PROV_GENERATED_BY}`]->(i)",
                    {"nid": scope_iri, "iid": iid})
                _embed_node(scope_iri, name)
            except Exception:  # noqa: BLE001 — enrichment, never the write's fate
                pass

    if parent_iri:
        if parent_iri == scope_iri:
            return json.dumps({"error": "parent_scope_id and the scope are the same scope"})
        cycle = _vlp_query_read(
            f"MATCH path = (c {{id: $cid}})-[:`{SKOS_NARROWER}`*1..{MAX_SCOPE_DEPTH}]->"
            f"(p {{id: $pid}}) RETURN count(path) AS n",
            {"cid": scope_iri, "pid": parent_iri})
        if cycle and cycle[0].get("n"):
            return json.dumps({"error": "that parent is already a descendant — edge would cycle"})
        # The parent-scoped match walks *1..N, so an adopted hit may be a
        # DEEPER descendant (a grandchild sharing the label). It is already
        # reachable from the parent; a direct edge on top would flatten the
        # hierarchy. Link only when no path exists yet.
        reachable = _vlp_query_read(
            f"MATCH path = (p {{id: $pid}})-[:`{SKOS_NARROWER}`*1..{MAX_SCOPE_DEPTH}]->"
            f"(c {{id: $cid}}) RETURN count(path) AS n",
            {"pid": parent_iri, "cid": scope_iri})
        if not (reachable and reachable[0].get("n")):
            linked = _query_write(
                f"MATCH (p {{id: $pid}}) MATCH (c {{id: $cid}}) "
                f"MERGE (p)-[e:`{SKOS_NARROWER}`]->(c) RETURN count(e) AS n",
                {"pid": parent_iri, "cid": scope_iri}, retry_on_conflict=True)
            if not linked or not linked[0].get("n"):
                return json.dumps({"error": "parent edge MERGE matched 0 rows — "
                                   "re-read the scope and retry"})

    return _jsonld({"id": "/".join(scope_iri.rstrip("/").split("/")[-2:]),
                    "label": name, "type": label_iri, "created": created},
                   echo=echo)

@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def ScopeAddChild(parent: str, child: str,
                    echo: bool = False, validate: bool = True) -> str:
    """Add a child scope to a parent scope (hierarchy).

    Creates a skos:narrower edge from parent to child. Idempotent —
    duplicate calls are safe. A scope can have multiple parents.
    Checks for cycles.

    Args:
        parent: Parent scope ID
        child: Child scope ID
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    parent = _resolve_id(parent) if parent else parent
    child = _resolve_id(child) if child else child
    if parent == child:
        return json.dumps({"error": "A scope cannot be its own child."})
    # Cycle detection: would child→...→parent path exist after adding parent→child?
    cycle = _vlp_query_read(
        f"MATCH path = (c {{id: $cid}})-[:`{SKOS_NARROWER}`*1..{MAX_SCOPE_DEPTH}]->(p {{id: $pid}}) "
        f"RETURN count(path) > 0 AS has_cycle",
        {"cid": child, "pid": parent})
    if cycle and cycle[0].get("has_cycle"):
        return json.dumps({"error": "Adding this edge would create a cycle."})
    _store_edge(parent, SKOS_NARROWER, child, validate=validate)
    return _jsonld({}, echo=echo)

@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def ScopeRemoveChild(parent: str, child: str,
                    echo: bool = False, validate: bool = True) -> str:
    """Remove a child scope from a parent scope (hierarchy).

    Removes the skos:narrower edge from parent to child.

    Args:
        parent: Parent scope ID
        child: Child scope ID
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    parent = _resolve_id(parent) if parent else parent
    child = _resolve_id(child) if child else child
    _remove_edge(parent, SKOS_NARROWER, child)
    return _jsonld({}, echo=echo)

@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def ScopeAddMember(scope: str, entity: str,
                    echo: bool = False, validate: bool = True) -> str:
    """Add an entity as a member of a scope.

    Creates a dcterms:isPartOf edge from entity to scope. Idempotent —
    duplicate calls are safe. Use for putting tasks, issues, decisions,
    etc. into project or focus scopes.

    Args:
        scope: Scope ID to add the entity to
        entity: Entity ID to add
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    entity = _resolve_id(entity) if entity else entity
    scope = _resolve_id(scope) if scope else scope
    _store_edge(entity, DCTERMS_IS_PART_OF, scope, validate=validate,
                edge_props={DCTERMS_CREATED: _now()})
    return _jsonld({}, echo=echo)

@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def ScopeRemoveMember(scope: str, entity: str,
                    echo: bool = False, validate: bool = True) -> str:
    """Remove an entity from a scope.

    Removes the dcterms:isPartOf edge from entity to scope.

    Args:
        scope: Scope ID to remove the entity from
        entity: Entity ID to remove
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    entity = _resolve_id(entity) if entity else entity
    scope = _resolve_id(scope) if scope else scope
    _remove_edge(entity, DCTERMS_IS_PART_OF, scope)
    return _jsonld({}, echo=echo)

@mcp.tool()
@_telemetry
@_handle_graph_errors
def ScopeList(kind: Optional[str] = None,
                    limit: int = 100,
                    echo: bool = False, validate: bool = True) -> str:
    """List scope containers, optionally filtered by kind.

    Each entry carries ``system``: true for system scopes, whose names
    start with ``__`` (reserved, e.g. ``__MCA``); false otherwise.

    Args:
        kind: workspace | project | feature | component | focus |
              initiative | epic | sprint | milestone.
              None returns all.
        limit: Max results. Default 100 if not specified.
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    _SCOPE_KIND_CASE = " ".join(
        f"WHEN s:`{iri}` THEN '{k}'" for k, iri in _SCOPE_LABELS.items()
    )
    _kind_expr = f"CASE {_SCOPE_KIND_CASE} END AS kind"
    if kind and kind in _SCOPE_LABELS:
        label = _SCOPE_LABELS[kind]
        results = _query_read(f"MATCH (s:`{label}`) RETURN s.id AS id, s.`{RDFS_LABEL}` AS name, {_kind_expr} ORDER BY s.`{RDFS_LABEL}` LIMIT $lim", {"lim": limit + 1})
    else:
        # Label disjunction in WHERE: index-backed (VERTEX_LABEL scan with
        # pushed-down label filter) and faster than the previous UNION-of-9.
        # `(s:`A`|`B`)` in the pattern is not supported for node labels.
        label_pred = " OR ".join(f"s:`{l}`" for l in _SCOPE_LABELS.values())
        q = f"MATCH (s) WHERE {label_pred} RETURN s.id AS id, s.`{RDFS_LABEL}` AS name, {_kind_expr}"
        all_results = _query_read(q)
        all_results.sort(key=lambda r: (r.get("name") or ""))
        results = all_results[:limit + 1]
    has_more = len(results) > limit
    if has_more: results = results[:limit]
    # `__` names are reserved for system scopes (e.g. /__MCA).
    for r in results:
        r["system"] = (r.get("name") or "").startswith("__")
    return _jsonld({"scopes": results, "count": len(results), "has_more": has_more}, echo=echo)

@mcp.tool()
@_telemetry
@_handle_graph_errors
def ScopeGetIssues(scope_id: str, status: Optional[str] = None,
                    limit: int = 100,
                    echo: bool = False, validate: bool = True) -> str:
    """List issues within a specific scope.

    Args:
        scope_id: Scope container ID
        status: Filter by status (open|resolved|superseded). None returns all.
        limit: Max results. Default 100 if not specified.
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    scope_id = _resolve_id(scope_id) if scope_id else scope_id
    params = {"sid": scope_id, "lim": limit + 1}
    if status:
        status_iri = _resolve_status(status)
        results = _query_read(
            f"MATCH (i:`{IBIS_ISSUE}`)-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
            f"MATCH (i)-[:`{MEMORY_STATUS}`]->(st {{id: $stid}}) "
            f"RETURN i.id AS id, i.`{DCTERMS_DESC}` AS text ORDER BY i.`{DCTERMS_CREATED}` LIMIT $lim",
            {**params, "stid": status_iri})
    else:
        results = _query_read(
            f"MATCH (i:`{IBIS_ISSUE}`)-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
            f"RETURN i.id AS id, i.`{DCTERMS_DESC}` AS text ORDER BY i.`{DCTERMS_CREATED}` LIMIT $lim",
            params)
    has_more = len(results) > limit
    if has_more: results = results[:limit]
    return _jsonld({"scope_id": scope_id, "issues": results, "count": len(results), "has_more": has_more}, echo=echo)

# ---------------------------------------------------------------------------
# Agent identity and AgentRuns (AgentAssume / AgentRelease / SetModel)
#
# An agent is an actor; a scope is what it works on. These tools bind THIS
# pane (terminal surface) to an agent, a scope and a model, and open or close
# the pane's AgentRun. They are the ONLY places a run is opened or closed.
# This is identity resolution and attribution, not authentication: with
# shared credentials the graph records who an agent says it is.
# ---------------------------------------------------------------------------

_AGENT_ID_RE = re.compile(r"(?:^|/)(AG-[0-9a-f]{8})$")
_SCOPE_ID_RE = re.compile(r"(?:^|/)(S-[0-9a-f]{8,})$")


def _agent_from_reference(ref: str) -> tuple[Optional[dict], Optional[dict]]:
    """Resolve an agent reference to {"iri", "name", "created"}; or an error.

    ``ref`` is an actor/AG- id, an IRI, or a name. A name is matched exactly,
    then case-insensitively, among SoftwareAgents; an unknown name mints a
    prov:SoftwareAgent (idempotently, like ActorCreate).
    """
    ref = (ref or "").strip()
    if not ref:
        return None, {"error": "invalid_input", "message": "agent is required"}
    m = _AGENT_ID_RE.search(ref)
    if m:
        iri = _resolve_id(m.group(1))
        rows = _query_read(
            f"MATCH (a:`{PROV_SOFTWARE_AGENT}` {{id: $id}}) "
            f"RETURN a.id AS id, a.`{SCHEMA_NAME}` AS name", {"id": iri})
        if not rows:
            return None, {"error": "not_found", "message": f"Agent not found: {ref}"}
        return {"iri": rows[0]["id"], "name": rows[0].get("name") or "",
                "created": False}, None
    rows = _query_read(
        f"MATCH (a:`{PROV_SOFTWARE_AGENT}`) "
        f"WHERE toLower(a.`{SCHEMA_NAME}`) = $n "
        f"RETURN a.id AS id, a.`{SCHEMA_NAME}` AS name", {"n": ref.lower()}) or []
    exact = [r for r in rows if r.get("name") == ref]
    rows = exact or rows
    if len(rows) > 1:
        return None, {"error": "ambiguous",
                      "message": f"Several agents are named {ref!r}: "
                                 + ", ".join(_compact_iri(r["id"]) for r in rows)
                                 + ". Pass the actor/AG- id."}
    if rows:
        return {"iri": rows[0]["id"], "name": rows[0].get("name") or ref,
                "created": False}, None
    result = _store_jsonld({"@type": PROV_SOFTWARE_AGENT, "name": ref}, validate=True)
    return {"iri": result["id"], "name": ref, "created": True}, None


def _scope_from_reference(ref: str) -> tuple[Optional[dict], Optional[dict]]:
    """Resolve a scope id, IRI or case-insensitive name to {"iri", "name"}."""
    ref = (ref or "").strip()
    labels = list(SCOPE_KIND_LABELS.values())
    m = _SCOPE_ID_RE.search(ref)
    if m or ref.startswith("scope/") or ref.startswith("http"):
        iri = _resolve_id(m.group(1) if m else ref)
        rows = _query_read(
            "MATCH (s {id: $id}) WHERE any(l IN labels(s) WHERE l IN $labels) "
            f"RETURN s.id AS id, s.`{RDFS_LABEL}` AS name",
            {"id": iri, "labels": labels}) or []
    else:
        rows = _query_read(
            "MATCH (s) WHERE any(l IN labels(s) WHERE l IN $labels) "
            f"AND toLower(s.`{RDFS_LABEL}`) = $n "
            f"RETURN s.id AS id, s.`{RDFS_LABEL}` AS name",
            {"n": ref.lower(), "labels": labels}) or []
    if not rows:
        return None, {"error": "not_found", "message": f"Scope not found: {ref}"}
    if len(rows) > 1:
        return None, {"error": "ambiguous",
                      "message": f"Several scopes are named {ref!r}: "
                                 + ", ".join(_compact_iri(r["id"]) for r in rows)
                                 + ". Pass the scope id."}
    return {"iri": rows[0]["id"], "name": rows[0].get("name") or ""}, None


def _scope_context_fingerprint(scope_iri: str) -> Optional[str]:
    """Fingerprint of the constraints and procedures attached to the scope
    (ids and modification times). None when the lookup fails: a run is
    still opened, just without a ScopeContextSnapshot."""
    try:
        rows = _query_read(
            f"MATCH (n)-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
            f"WHERE n:`{MEMORY_CONSTRAINT}` OR n:`{MEMORY_PROCEDURE}` "
            f"RETURN n.id AS id, n.`{DCTERMS_MODIFIED}` AS mod ORDER BY n.id",
            {"sid": scope_iri}) or []
    except Exception:  # noqa: BLE001 - optional metadata
        return None
    import hashlib as _h
    material = "\n".join(f"{r['id']}|{r.get('mod') or ''}" for r in rows)
    return _h.sha256(material.encode("utf-8")).hexdigest()[:32]


def _short_iri(v):
    from neptune_memory.agent_runs import short_iri
    return short_iri(v)


def _pane_run_reply(*, agent: dict, scope: dict, run_id: str,
                    previous: Optional[str], stuck: bool,
                    model: str = "") -> dict:
    return {"agent_id": _short_iri(agent["iri"]), "name": agent["name"],
            "scope_id": _short_iri(scope["iri"]), "scope_name": scope["name"],
            "model": model, "agent_run_id": _short_iri(run_id),
            "previous_agent_run_id": _short_iri(previous) if previous else None,
            "agent_created": agent["created"], "stuck": stuck}


def _open_pane_run(agent: dict, scope: dict, model: str) -> dict:
    """Open this pane's run for (agent, scope, model) and bind the pane.

    Order: resolve everything first; the graph first (new run opened, the
    runs it replaces closed); only after the graph confirms, write the pane's
    bindings and pointer. If a binding write fails, the new run is closed and
    the previous bindings and pointer are restored. Returns the reply dict,
    or {"error": ...}.
    """
    from neptune_memory import agent_runs as _ar
    from neptune_memory import graph as _g

    session = _g._get_session_id()
    if not session:
        return {"error": "no_session",
                "message": "This process has no session id (see Unified Session Identity); "
                           "run bin/setup --session-only in the project folder."}
    person = _g._ensure_person_node()
    try:
        # The run is part of this Session; a fresh server has no Session node
        # until its first Interaction, so make sure it exists (idempotent MERGE).
        _g._ensure_session_node()
    except RuntimeError as e:
        return {"error": "run_not_created", "message": str(e)}
    harness = os.environ.get("NEPTUNE_MEMORY_CLIENT") or "unknown"
    surface = _ar.surface_id()
    prior_pointer = _ar.active_run_id(session=session)
    prior_bindings = _ar.snapshot_bindings()
    run_id = _g._iri("agent-run", _g._id("AR-"))

    try:
        started = _open_pane_run_start(_ar, _g, session, person, harness, agent, scope,
                                       model, run_id)
    except RuntimeError as e:
        # The graph did not confirm the run: nothing is bound, nothing to undo.
        return {"error": "run_not_created", "message": str(e)}
    return _bind_pane(_ar, _g, session, surface, prior_pointer, prior_bindings,
                      run_id, started, agent, scope, model)


def _open_pane_run_start(_ar, _g, session, person, harness, agent, scope, model, run_id):
    return _ar.start_agent_run(
        scope_id=scope["iri"], session_id=session, agent=agent["name"],
        agent_iri=agent["iri"], person_id=person, harness=harness,
        harness_version=os.environ.get("NEPTUNE_MEMORY_CLIENT_VERSION", ""),
        model=model, context_snapshot=_scope_context_fingerprint(scope["iri"]),
        query=_g._query_write, run_id=run_id,
        entity_id_factory=lambda kind, *parts: _g._iri(
            "entity", "X-" + _ar._default_entity_id(kind, *parts).rsplit("-", 1)[-1]))


def _bind_pane(_ar, _g, session, surface, prior_pointer, prior_bindings,
               run_id, started, agent, scope, model):
    try:
        _ar.write_binding("agent", _ar.short_iri(agent["iri"]))
        _ar.write_binding("scope", _ar.short_iri(scope["iri"]))
        if model:
            _ar.write_binding("model", model)
        else:
            _ar.clear_binding("model")
        _ar.set_active_run_id(run_id, session=session)
    except Exception as e:  # noqa: BLE001 - roll back, never leave a half-bound pane
        # Best effort, each step on its own: one failing must not stop the rest.
        for undo in (lambda: _ar.close_agent_run(query=_g._query_write, run_id=run_id),
                     lambda: _ar.restore_bindings(prior_bindings),
                     lambda: _ar.set_active_run_id(prior_pointer, session=session)):
            try:
                undo()
            except Exception:  # noqa: BLE001
                logger.warning("AgentAssume rollback step failed", exc_info=True)
        return {"error": "binding_failed",
                "message": f"Could not bind this pane ({type(e).__name__}); the new run was closed "
                           "and the previous bindings restored."}

    # The pane's previous run, when start did not already replace it (it was
    # in another scope): close it now that the new binding is in place.
    if prior_pointer and prior_pointer != run_id and prior_pointer != started["previous_id"]:
        _ar.close_agent_run(query=_g._query_write, run_id=prior_pointer)
    return _pane_run_reply(agent=agent, scope=scope, run_id=run_id,
                           previous=started["previous_id"] or prior_pointer,
                           stuck=surface is not None, model=model)


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def AgentAssume(agent: str, scope: str = "", model: str = "",
                echo: bool = False, validate: bool = True) -> str:
    """Bind THIS pane to an agent (and optionally a scope and model) and open an AgentRun.

    An agent is an actor; a scope is what it works on. The binding lasts until
    AgentRelease, survives turns and harness restarts, and never affects other
    panes (a pane is the terminal surface: tmux, cmux, WezTerm, iTerm, ...).
    With no surface id nothing is pinned to a pane (``stuck`` is false) but
    attribution still works. This is identity resolution, not authentication.

    Args:
        agent: actor/AG- id, IRI, or a name. A name is matched among the
            graph's agents; an unknown name mints a prov:SoftwareAgent.
        scope: scope id, IRI or case-insensitive name. Empty keeps the pane's
            current scope (error if there is none).
        model: the model id driving this harness (optional, recorded on the run).
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation

    Returns agent_id, name, scope_id, scope_name, agent_run_id,
    previous_agent_run_id and stuck.
    """
    ag, err = _agent_from_reference(agent)
    if err:
        return json.dumps(err)
    if scope and scope.strip():
        sc, err = _scope_from_reference(scope)
        if err:
            return json.dumps(err)
    else:
        cur = _current_scope_iri()
        if not cur:
            return json.dumps({"error": "scope_required", "message": _SCOPE_REQUIRED_MSG})
        sc, err = _scope_from_reference(cur)
        if err:
            return json.dumps(err)
    from neptune_memory import agent_runs as _ar
    result = _open_pane_run(ag, sc, (model or "").strip() or (_ar.read_binding("model") or ""))
    return json.dumps(result) if "error" in result else _jsonld(result, echo=echo)


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def AgentRelease(echo: bool = False, validate: bool = True) -> str:
    """Close this pane's AgentRun and clear its agent, scope and model bindings.

    The bindings are cleared only after the graph confirms ``prov:endedAtTime``;
    if it does not, the local state is kept so a retry works.

    Args:
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    from neptune_memory import agent_runs as _ar
    from neptune_memory import graph as _g
    session = _g._get_session_id()
    run = _ar.active_run_id(session=session) if session else None
    runs = [run] if run else []
    if not runs and _ar.surface_id():
        # Restarted harness: new session, same pane. Find the pane's open run by fingerprint.
        runs = _ar.open_runs_for_surface(_g._query_write, _ar.surface_fingerprint())
        run = runs[0] if runs else None
    for rid in runs:
        if not _ar.close_agent_run(query=_g._query_write, run_id=rid, session=session):
            return json.dumps({"error": "not_confirmed",
                               "message": "The graph did not confirm the run was closed; "
                                          "bindings kept. Retry AgentRelease."})
    _ar.clear_bindings()
    if session:
        _ar.set_active_run_id(None, session=session)
    return _jsonld({"released": bool(run),
                    "agent_run_id": _compact_iri(run) if run else None}, echo=echo)


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def SetModel(model: str, echo: bool = False, validate: bool = True) -> str:
    """Record a model switch: close this pane's run and open a successor with the new model.

    A model switch is two intervals. The new run is ``prov:wasInformedBy`` the
    old one. The pane must already be bound to an agent (AgentAssume).

    Args:
        model: the new model id
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    from neptune_memory import agent_runs as _ar
    model = (model or "").strip()
    if not model:
        return json.dumps({"error": "invalid_input", "message": "model is required"})
    agent_ref = _ar.read_binding("agent")
    if not agent_ref:
        return json.dumps({"error": "no_agent_bound",
                           "message": "This pane has no agent. Call AgentAssume first."})
    ag, err = _agent_from_reference(agent_ref)
    if err:
        return json.dumps(err)
    scope_ref = _ar.read_binding("scope") or _current_scope_iri()
    if not scope_ref:
        return json.dumps({"error": "scope_required", "message": _SCOPE_REQUIRED_MSG})
    sc, err = _scope_from_reference(scope_ref)
    if err:
        return json.dumps(err)
    result = _open_pane_run(ag, sc, model)
    return json.dumps(result) if "error" in result else _jsonld(result, echo=echo)


# ---------------------------------------------------------------------------
# Actor tools (People, Agents, Organizations)
# ---------------------------------------------------------------------------

@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def ActorCreate(
    kind: str,
    name: str,
    login: Optional[str] = None,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Create a person, software agent, or organization.

    Persons are matched by login, agents and organizations by name: if a
    node with that login/name exists, one is returned unmodified (an
    arbitrary one when several agents share the name), else one is created.

    Note: the agent/organization match is on schema:name only, graph-wide.
    Names are not identities: the graph is shared, so another user's or
    host's agent may carry the same name, and this call would return it.
    An agent's identity is its actor/AG- id. Before creating, look the
    agent up in the registry your integration keeps of its local agents
    and reuse the stored id; do not use this call to find an agent by
    name (it may return another user's agent).

    Args:
        kind: person | agent | organization
        name: Display name (schema:name)
        login: Login/username (memory:login) — required for person, optional otherwise
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    kind_map = {"person": PROV_PERSON, "agent": PROV_SOFTWARE_AGENT, "organization": ORG_ORGANIZATION}
    type_iri = kind_map.get(kind)
    if not type_iri:
        return json.dumps({"error": f"Invalid kind '{kind}'. Must be person, agent, or organization."})
    if kind == "person" and not login:
        return json.dumps({"error": "login is required for person."})
    # Idempotent: check existing via MERGE (atomic, no TOCTOU race)
    if kind == "person":
        rows = _query_read(
            f"MATCH (a:`{type_iri}` {{`{MEMORY_LOGIN}`: $login}}) RETURN a.id AS id",
            {"login": login})
    else:
        rows = _query_read(
            f"MATCH (a:`{type_iri}` {{`{SCHEMA_NAME}`: $name}}) RETURN a.id AS id",
            {"name": name})
    if rows:
        return _jsonld({"id": rows[0]["id"], "created": False}, echo=echo)
    # New actor — use _store_jsonld for provenance + embedding
    doc = {"@type": type_iri, "name": name}
    if login:
        doc["login"] = login
    result = _store_jsonld(doc, validate=validate)
    return _jsonld(result, echo=echo)


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def ActorAddMember(organization: str, member: str,
                    echo: bool = False, validate: bool = True) -> str:
    """Add a person or agent as a member of an organization.

    Creates an org:hasMember edge from organization to member. Idempotent.

    Args:
        organization: Organization ID
        member: Person or agent ID to add
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    organization = _resolve_id(organization)
    member = _resolve_id(member)
    _store_edge(organization, ORG_HAS_MEMBER, member, validate=validate)
    return _jsonld({}, echo=echo)


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def ActorRemoveMember(organization: str, member: str,
                    echo: bool = False, validate: bool = True) -> str:
    """Remove a person or agent from an organization.

    Deletes the org:hasMember edge. No-op if not a member.

    Args:
        organization: Organization ID
        member: Person or agent ID to remove
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    organization = _resolve_id(organization)
    member = _resolve_id(member)
    _remove_edge(organization, ORG_HAS_MEMBER, member)
    return _jsonld({}, echo=echo)


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def ActorAddChild(parent: str, child: str,
                    echo: bool = False, validate: bool = True) -> str:
    """Nest an organization under a parent organization.

    Creates an org:subOrganizationOf edge from child to parent. Checks for cycles.

    Args:
        parent: Parent organization ID
        child: Child organization ID
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    parent = _resolve_id(parent)
    child = _resolve_id(child)
    if parent == child:
        return json.dumps({"error": "Cannot nest an organization under itself."})
    # Cycle detection before edge creation
    cycle = _vlp_query_read(
        f"MATCH path = (p {{id: $pid}})-[:`{ORG_SUB_ORG_OF}`*1..{MAX_SCOPE_DEPTH}]->(c {{id: $cid}}) "
        f"RETURN count(path) > 0 AS has_cycle",
        {"cid": child, "pid": parent})
    if cycle and cycle[0].get("has_cycle"):
        return json.dumps({"error": "Adding this edge would create a cycle."})
    _store_edge(child, ORG_SUB_ORG_OF, parent, validate=validate)
    return _jsonld({}, echo=echo)


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def ActorRemoveChild(parent: str, child: str,
                    echo: bool = False, validate: bool = True) -> str:
    """Remove an organization from under a parent organization.

    Deletes the org:subOrganizationOf edge. No-op if not nested.

    Args:
        parent: Parent organization ID
        child: Child organization ID
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    parent = _resolve_id(parent)
    child = _resolve_id(child)
    _remove_edge(child, ORG_SUB_ORG_OF, parent)
    return _jsonld({}, echo=echo)


@mcp.tool()
@_telemetry
@_handle_graph_errors
def FocusGet(scope_id: str, user: str,
             create: bool = True,
                    echo: bool = False, validate: bool = True) -> str:
    """Get or create a focus scope for a user within a parent scope.

    Focus = (owner, scope) → set of items. One focus per (owner, scope) pair.
    Returns the focus and its members sorted by when they were added.
    Each member includes a Concise Bounded Description (CBD): all
    properties (compacted), type, status/tags/edges when present,
    plus added_at (membership timestamp).

    Args:
        scope_id: Parent scope ID (project, feature, etc.)
        user: Login of the focus owner (required)
        create: If True (default), create focus if it doesn't exist. If False, return error.
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    if not user:
        return json.dumps({"error": "user is required. Set $USER or pass explicitly."})
    scope_id = _resolve_id(scope_id)
    # Resolve person node (find-or-create)
    person = _query_read(f"MATCH (p:`{PROV_PERSON}` {{`{MEMORY_LOGIN}`: $login}}) RETURN p.id AS id",
                    {"login": user})
    if not person:
        if not create:
            return json.dumps({"error": f"No person node for user '{user}'."})
        p_result = json.loads(ActorCreate(kind="person", name=user, login=user, echo=False))
        if "error" in p_result:
            return json.dumps({"error": f"Failed to create person for '{user}': {p_result['error']}"})
        person_id = p_result["id"]
    else:
        person_id = person[0]["id"]
    # Find existing focus for (person, scope)
    rows = _query_read(
        f"MATCH (f:`{MEMORY_FOCUS}`)-[:`{PROV_ATTRIBUTED_TO}`]->(p {{id: $pid}}), "
        f"(s {{id: $sid}})-[:`{SKOS_NARROWER}`]->(f) "
        f"RETURN f.id AS id",
        {"pid": person_id, "sid": scope_id})
    if rows:
        focus_id = rows[0]["id"]
    elif not create:
        return json.dumps({"error": f"No focus for user '{user}' in scope '{scope_id}'."})
    else:
        # Atomic: deterministic ID + MERGE prevents duplicates from concurrent creation.
        # ID is hierarchical: {scope_id}/focus/{person_local} — human-readable, debuggable.
        person_local = person_id.rsplit("/", 1)[-1]
        focus_id = f"{scope_id}/focus/{person_local}"
        scope_label = scope_id.rsplit("/", 1)[-1]
        iid = _next_interaction("FocusGet:create")
        ts = _now()
        _query_write(
            f"MATCH (s {{id: $sid}}), (p {{id: $pid}}) "
            f"MERGE (f:`{MEMORY_FOCUS}` {{id: $fid}}) "
            f"ON CREATE SET f.`{RDFS_LABEL}` = $lbl, "
            f"f.`{DCTERMS_CREATED}` = datetime($ts), f.`{DCTERMS_MODIFIED}` = datetime($ts) "
            f"MERGE (s)-[:`{SKOS_NARROWER}`]->(f) "
            f"MERGE (f)-[:`{PROV_ATTRIBUTED_TO}`]->(p) "
            f"WITH f MATCH (i {{id: $iid}}) MERGE (f)-[:`{PROV_GENERATED_BY}`]->(i)",
            {"sid": scope_id, "pid": person_id, "fid": focus_id,
             "lbl": f"{user} / {scope_label}", "ts": ts, "iid": iid},
            retry_on_conflict=True)
    # Describe each member (CBD) — 3 queries total via batch
    members = _query_read(
        f"MATCH (item)-[r:`{DCTERMS_IS_PART_OF}`]->(f {{id: $fid}}) "
        f"RETURN item.id AS id, r.`{DCTERMS_CREATED}` AS added_at "
        f"ORDER BY r.`{DCTERMS_CREATED}`",
        {"fid": focus_id})
    descs = _describe_batch([m["id"] for m in members]) if members else {}
    items = []
    for m in members:
        desc = descs.get(m["id"], {"id": m["id"]})
        desc["added_at"] = m["added_at"]
        items.append(desc)
    return _jsonld({"id": focus_id, "owner": person_id, "scope": scope_id,
                    "items": items, "count": len(items)}, echo=echo)


# ---------------------------------------------------------------------------
# Task tools
# ---------------------------------------------------------------------------

# Model IDs go into worker argv as the value of --model. Leading char must be
# alphanumeric so a value can't be parsed as a flag (e.g. "--trust-all-tools").
# Always use .fullmatch: re.match with `$` would accept a trailing newline.
_MODEL_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9/_.:-]{0,127}$")


def _normalize_task_model(model: Optional[str]) -> Optional[str]:
    """Strip a TaskCreate model; empty/whitespace means unset (None).

    Raises GraphError if a non-empty value does not fully match _MODEL_ID_RE.
    """
    if model is None:
        return None
    model = model.strip()
    if not model:
        return None
    if not _MODEL_ID_RE.fullmatch(model):
        raise GraphError(f"Invalid model {model!r}: must match {_MODEL_ID_RE.pattern}")
    return model


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def TaskCreate(
    title: str,
    description: Optional[str] = None,
    priority: str = "medium",
    assigned_to: Optional[str] = None,
    implements: Optional[str] = None,
    depends_on: Optional[list[str]] = None,
    parent_task: Optional[str] = None,
    scope_id: str = "",  # str="" not Optional: keeps MCP schema backward-compatible
                         # while runtime validation enforces the requirement (see below)
    types: Optional[list[str]] = None,
    model: Optional[str] = None,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Create a task for tracking work.

    Tasks are concrete work items — bugs, features, chores. For questions
    needing deliberation between alternatives, use IBISCreateIssue instead.
    Link a task to the issue it implements via the implements parameter.

    Args:
        title: What needs to be done
        description: Longer explanation of the task (optional)
        priority: critical | high | medium | low
        assigned_to: Person or agent ID to assign (optional — omit for unassigned)
        implements: IBIS Issue ID this task addresses
        depends_on: Task IDs this task depends on (dcterms:requires edges).
            This task cannot start until all dependencies are done.
        parent_task: Parent task ID (dcterms:isPartOf edge to a Task).
            Use for subtask decomposition — parent is done when all
            subtasks are done.
        scope_id: Scope to assign the task to (required). Every task must
            belong to a scope for discoverability. Subtasks with parent_task
            inherit the parent's scope automatically if scope_id is not
            provided explicitly.
        types: Additional type IRIs (e.g., ["memory:Bug"]). Primary type
            memory:Task is always set. Types become additional vertex labels.
        model: kiro-cli model ID the worker should run with (e.g.
            "claude-sonnet-4.6"; see `kiro-cli chat --list-models`). Passed
            to kiro backend workers (kiro, kiro-v2, kiro-v3) as `--model`.
            Omit (or pass "") to use the default model. Overrides any
            --model in the supervisor's worker options. Stored as
            memory:model; must match ^[a-zA-Z0-9][a-zA-Z0-9/_.:-]{0,127}$.
            Only TaskCreate sets it: TaskUpdate, write_task_dag_atomic and
            ProcedureRun do not. Ignored by the strands backend.
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    if not scope_id and not parent_task:
        raise GraphError("scope_id is required — every task must belong to a scope. "
                         "Subtasks may omit scope_id only when parent_task is set (scope is inherited).")
    model = _normalize_task_model(model)
    type_list = [MEMORY_TASK] + [_expand_term(t, _JSONLD_CONTEXT) for t in (types or [])]
    # ── Pre-validate targets before creating node (atomicity) ──
    dep_iris = [_resolve_id(d) for d in (depends_on or [])]
    parent_iri = _resolve_id(parent_task) if parent_task else None
    assigned_iri = _resolve_id(assigned_to) if assigned_to else None
    scope_iri = _resolve_id(scope_id) if scope_id else None
    impl_iri = _resolve_id(implements) if implements else None
    all_targets = dep_iris + ([parent_iri] if parent_iri else []) + \
                  ([assigned_iri] if assigned_iri else []) + \
                  ([scope_iri] if scope_iri else []) + \
                  ([impl_iri] if impl_iri else [])
    if all_targets and validate:
        rows = _query_read("UNWIND $ids AS tid MATCH (n {id: tid}) RETURN n.id AS id", {"ids": all_targets})
        found = {r["id"] for r in rows}
        missing = [t for t in all_targets if t not in found]
        if missing:
            raise GraphError(f"Target node(s) not found: {missing}")
    # Validate parent_task is actually a Task node
    if parent_iri and validate:
        rows = _query_read(f"MATCH (n {{id: $pid}}) WHERE {_task_label_match('n')} RETURN n.id AS id", {"pid": parent_iri})
        if not rows:
            raise GraphError(f"parent_task {parent_iri} is not a Task node")
    # ── Cycle detection for depends_on ──
    if dep_iris and validate:
        if parent_iri and parent_iri in dep_iris:
            raise GraphError(f"parent_task cannot also be in depends_on (scheduling deadlock)")
        for dep_iri in dep_iris:
            cycle_rows = _vlp_query_read(
                f"MATCH p=(start {{id: $dep}})-[:`{DCTERMS_REQUIRES}`*1..20]->(start) "
                f"RETURN length(p) AS len LIMIT 1",
                {"dep": dep_iri})
            if cycle_rows:
                raise GraphError(f"Cycle detected: {dep_iri} has a self-referencing requires chain")
        # Check no dep reaches parent_task via requires (semantic cycle)
        if parent_iri:
            for dep_iri in dep_iris:
                reach_rows = _vlp_query_read(
                    f"MATCH p=(d {{id: $dep}})-[:`{DCTERMS_REQUIRES}`*1..20]->(t {{id: $parent}}) "
                    f"RETURN length(p) AS len LIMIT 1",
                    {"dep": dep_iri, "parent": parent_iri})
                if reach_rows:
                    raise GraphError(f"Cycle detected: {dep_iri} reaches parent_task {parent_iri} via requires chain")
    # ── Scope inheritance: subtask inherits ALL parent scopes ──
    inherited_scopes = []
    if parent_iri and not scope_id:
        rows = _query_read(
            f"MATCH (p {{id: $pid}})-[:`{DCTERMS_IS_PART_OF}`]->(s) "
            f"WHERE s.id CONTAINS '/scope/' RETURN s.id AS sid",
            {"pid": parent_iri})
        if rows:
            inherited_scopes = [r["sid"] for r in rows]
        else:
            raise GraphError(f"parent_task {parent_iri} has no scope — cannot inherit. Set scope_id explicitly.")
    doc = {"@type": type_list, "title": title, "priority": priority}
    if model:
        doc["memory:model"] = model
    if description:
        description, _ = _redact_secrets(description)
        doc["description"] = description
    if implements: doc["memory:implements"] = implements
    # Scope: canonical edge (dcterms:isPartOf). The denormalized memory:scope_id
    # property is no longer written — the edge is the sole authority.
    # worker-loop resolves scope via edge traversal.
    _effective_scope = scope_iri if scope_iri else (inherited_scopes[0] if inherited_scopes else None)
    if _effective_scope:
        doc["dcterms:isPartOf"] = _effective_scope
    result = _store_jsonld(doc, validate=validate)
    # Add remaining inherited scope edges (first one handled by _store_jsonld)
    for extra_scope in inherited_scopes[1:]:
        _store_edge(result["id"], DCTERMS_IS_PART_OF, extra_scope, validate=validate)
    if assigned_iri:
        _store_edge(result["id"], MEMORY_ASSIGNED_TO, assigned_iri, validate=validate)
    for dep_iri in dep_iris:
        _store_edge(result["id"], DCTERMS_REQUIRES, dep_iri, validate=validate)
    if parent_iri:
        _store_edge(result["id"], DCTERMS_IS_PART_OF, parent_iri, validate=validate)
    _set_status(result["id"], "backlog")
    return _jsonld(result, echo=echo)


def _task_status_cas(task_id: str, target_iri: str, target_label: str,
                     required_source, ts: str,
                     outcome: str | None = None) -> list:
    """Compare-and-swap task status with a required source state guard.

    Args:
        task_id: Task to transition
        target_iri: Target status concept IRI
        target_label: Short label for ON CREATE
        required_source: One of:
            - str: single required source status IRI (cs.id = $src)
            - list: allowed source IRIs (cs.id IN $src_list)
            - "not_terminal": guard NOT cs.id IN [done, superseded] (CN-037)
        ts: ISO timestamp for modified
        outcome: Optional outcome to set

    Returns:
        Query result rows (empty = CAS failed, source state didn't match)
    """
    outcome_set = f", t.`{MEMORY_OUTCOME}` = $outcome" if outcome else ""
    outcome_params = {"outcome": outcome} if outcome else {}

    # Set completed_at on completion states (done, failed, blocked)
    _COMPLETION_STATES = {STATUS_DONE, STATUS_FAILED, STATUS_BLOCKED}
    completed_set = f", t.`{MEMORY_COMPLETED_AT}` = datetime($ts)" if target_iri in _COMPLETION_STATES else ""

    if required_source == "not_terminal":
        guard = "AND (NOT cs.id IN [$done, $guard_superseded]) "
        src_params = {"done": STATUS_DONE,
                      "guard_superseded": STATUS_SUPERSEDED}
    elif isinstance(required_source, list):
        guard = "AND cs.id IN $src_list "
        src_params = {"src_list": required_source}
    else:
        guard = "AND cs.id = $src "
        src_params = {"src": required_source}

    return _query_write(
        f"MATCH (t {{id: $id}})-[cur:`{MEMORY_STATUS}`]->(cs) WHERE ({_task_label_match()}) "
        f"{guard}"
        f"DELETE cur "
        f"WITH DISTINCT t "
        f"MERGE (s:`{SKOS_CONCEPT}` {{id: $sid}}) "
        f"ON CREATE SET s.`{RDFS_LABEL}` = $lbl, s.`{SKOS_PREF_LABEL}` = $lbl "
        f"CREATE (t)-[:`{MEMORY_STATUS}`]->(s) "
        f"SET t.`{DCTERMS_MODIFIED}` = datetime($ts){outcome_set}{completed_set} "
        f"RETURN t.id AS id",
        {"id": task_id, "sid": target_iri, "lbl": target_label,
         "ts": ts, **src_params, **outcome_params},
        retry_on_conflict=True)


def _task_worker_live(task_id: str) -> bool:
    """True when this host's dispatch queue shows a worker of the task:
    an active/ entry, or a pid file whose process is alive (starttime
    checked). This host only: a worker under another host's supervisor is
    not seen. Used to refuse an out-of-band done under a running worker;
    a stale active/ entry refuses until the supervisor reaps it."""
    from neptune_memory.dispatch import (is_active, find_pid,
                                         process_alive_with_pid_file)
    if is_active(task_id):
        return True
    found = find_pid(task_id)
    return bool(found) and process_alive_with_pid_file(found[0], found[1])


def _task_done_out_of_band(task_id: str, outcome: str, ts: str) -> bool:
    """backlog/blocked -> done for work finished outside dispatch.

    One transaction (CypherBatch; zero-row propagation): the status CAS, then
    the caller's Interaction and (task)-[prov:wasInfluencedBy]->(Interaction),
    the metadata-update stamp versioned entities use (the task's own
    wasGeneratedBy stays its creation). A miss in the CAS writes nothing.

    The CAS admits backlog or blocked, and only when no Submit generation is
    unclaimed: memory:dispatch_gen must not exceed memory:claimed_gen. The
    same guard applies to both sources, so backlog -> blocked -> done cannot
    skip it. A task Submitted and never Claimed (queued, dropped by the
    supervisor, or cancelled) is refused for good; close it with TaskCancel
    and then superseded, which also releases dependents.

    The guard is a graph check, not a check on the queue file. With
    file-first Submit (supervisor_keeps_future_gen) the pending file is
    written before dispatch_gen is bumped, so a close can win in that
    window. Then Submit's bump CAS misses (the task is not backlog), Submit
    reports the task not submitted, and the supervisor drops the future
    file (drop_future_terminal). The task stays done and no worker runs.
    Claim needs backlog: a task closed here makes a later Claim return
    not_ready and the supervisor drops its file (evict_unclaimable).
    Writes to the status edge and dcterms:modified are shared with Submit's
    bump and with Claim, so concurrent ones conflict under MVCC and one
    loses; keep that shared write.

    The caller (TaskUpdate) refuses first while a worker of the task is
    live (_task_worker_live). That check is outside the transaction, but a
    new worker needs a Claim, which needs backlog and conflicts with this
    CAS, so no worker can start between the check and the write.

    Returns True when the task moved to done.
    """
    batch = CypherBatch()
    batch.add(
        f"MATCH (t {{id: $id}})-[cur:`{MEMORY_STATUS}`]->(cs) WHERE {_task_label_match()} "
        f"AND cs.id IN [$blocked, $backlog] "
        f"AND coalesce(t.`{MEMORY_DISPATCH_GEN}`, 0) <= coalesce(t.`{MEMORY_CLAIMED_GEN}`, 0) "
        f"DELETE cur "
        f"WITH DISTINCT t "
        f"MERGE (s:`{SKOS_CONCEPT}` {{id: $done}}) "
        f"ON CREATE SET s.`{RDFS_LABEL}` = 'done', s.`{SKOS_PREF_LABEL}` = 'done' "
        f"CREATE (t)-[:`{MEMORY_STATUS}`]->(s) "
        f"SET t.`{DCTERMS_MODIFIED}` = datetime($ts), t.`{MEMORY_OUTCOME}` = $outcome, "
        f"    t.`{MEMORY_COMPLETED_AT}` = datetime($ts)",
        {"id": task_id, "blocked": STATUS_BLOCKED, "backlog": STATUS_BACKLOG,
         "done": STATUS_DONE, "ts": ts, "outcome": outcome})
    from neptune_memory.graph import _prepare_interaction, _interaction_create_stmt
    prep = _prepare_interaction("TaskUpdate done (out of band)")
    if prep is not None:
        cy, ip = _interaction_create_stmt(prep)
        batch.add(cy, ip)
        batch.add(
            f"MATCH (t {{id: $id}}), (i {{id: $iid}}) "
            f"CREATE (t)-[:`{PROV_INFLUENCED_BY}`]->(i)",
            {"id": task_id, "iid": prep["iid"]})
    batch.execute(retry_on_conflict=True)
    # Separate read-back: the batch result cannot tell a lost
    # response from a CAS miss. Our Interaction id is unique to this call.
    if prep is not None:
        rows = _query_read(
            f"MATCH (t {{id: $id}})-[:`{PROV_INFLUENCED_BY}`]->(i {{id: $iid}}) "
            f"RETURN t.id AS id", {"id": task_id, "iid": prep["iid"]})
    else:
        rows = _query_read(
            f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(:`{SKOS_CONCEPT}` {{id: $done}}) "
            f"WHERE t.`{MEMORY_COMPLETED_AT}` = datetime($ts) RETURN t.id AS id",
            {"id": task_id, "done": STATUS_DONE, "ts": ts})
    return bool(rows)


#: Statuses the v2 executor writes through the fence.
_FENCED_TARGETS = {"done": STATUS_DONE, "blocked": STATUS_BLOCKED, "failed": STATUS_FAILED}


@_audited
def _task_update_fenced(task_id: str, *, gen: int, status: Optional[str] = None,
                        outcome: str) -> list:
    """A task update that lands only while the caller still holds its lease.

    Private and v2-only: the v2 executor (``neptune_memory.backfill.executor``)
    is its one caller, for every heartbeat and its terminal update. It shares
    only the audit wrapper with ``TaskUpdate``: the MCP tool's schema is
    unchanged and the existing hand-done branch (``_task_done_out_of_band``)
    never runs fenced.

    One statement, a compare-and-set on the lease: the task is ``active`` and
    both ``memory:dispatch_gen`` and ``memory:claimed_gen`` equal ``gen``, the
    generation the caller claimed under. ``status`` (``done`` | ``blocked`` |
    ``failed``) moves the status edge in the same statement; without it only
    ``memory:outcome`` and ``dcterms:modified`` change (a heartbeat). The
    outcome is redacted like ``TaskUpdate``'s.

    Returns the matched rows: empty means the lease was lost (the task was
    reaped, requeued or finished by someone else) and nothing was written.
    """
    if status is not None and status not in _FENCED_TARGETS:
        raise GraphError(f"fenced update cannot set status {status!r}")
    if isinstance(gen, bool) or not isinstance(gen, int) or gen < 1:
        raise GraphError("fenced update needs the claimed generation")
    task_id = _resolve_id(task_id)
    safe, _ = _redact_secrets(outcome or "")
    if len(safe) > 65536:
        raise GraphError("outcome exceeds maximum length (64KB)")
    ts = _now()
    guard = (f"MATCH (t {{id: $id}})-[cur:`{MEMORY_STATUS}`]->(cs {{id: $active}}) "
             f"WHERE {_task_label_match()} "
             f"AND coalesce(t.`{MEMORY_DISPATCH_GEN}`, 0) = $gen "
             f"AND coalesce(t.`{MEMORY_CLAIMED_GEN}`, 0) = $gen ")
    params = {"id": task_id, "active": STATUS_ACTIVE, "gen": gen, "ts": ts, "outcome": safe}
    if status is None:
        cypher = (guard + f"SET t.`{DCTERMS_MODIFIED}` = datetime($ts), "
                  f"t.`{MEMORY_OUTCOME}` = $outcome RETURN t.id AS id")
    else:
        target = _FENCED_TARGETS[status]
        params.update(sid=target, lbl=status)
        cypher = (guard + "DELETE cur WITH DISTINCT t "
                  f"MERGE (s:`{SKOS_CONCEPT}` {{id: $sid}}) "
                  f"ON CREATE SET s.`{RDFS_LABEL}` = $lbl, s.`{SKOS_PREF_LABEL}` = $lbl "
                  f"CREATE (t)-[:`{MEMORY_STATUS}`]->(s) "
                  f"SET t.`{DCTERMS_MODIFIED}` = datetime($ts), t.`{MEMORY_OUTCOME}` = $outcome, "
                  f"t.`{MEMORY_COMPLETED_AT}` = datetime($ts) RETURN t.id AS id")
    # Not passed through the attempt fence (graph._raw_query): this
    # statement is its own lease CAS, and its empty result is how the
    # heartbeat learns the lease was lost.
    from neptune_memory import graph as _g
    with _g._fence_exempt():
        return _query_write(cypher, params, retry_on_conflict=True) or []


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def TaskUpdate(task_id: str, status: Optional[str] = None, priority: Optional[str] = None,
               assigned_to: Optional[str] = None, outcome: Optional[str] = None,
                    echo: bool = False, validate: bool = True) -> str:
    """Update a task's status, priority, or assignment.

    Args:
        task_id: Task ID
        status: backlog | ready | active | blocked | done | superseded | failed
            (ready is deprecated — transition rejected.
             active requires Claim() — transition rejected.
             done: from active (the worker), or from backlog/blocked with an
             outcome for work finished out of band; refused
             while a Submit is unclaimed or a worker is live (to close a
             Submitted task: TaskCancel, then superseded).
             Terminal states done/superseded cannot transition out.
             Failed is absorbing but can retry (→backlog) or close (→superseded).
             blocked only from active or backlog.)
        priority: critical | high | medium | low
        assigned_to: Agent or user ID
        outcome: What actually happened (stored as memory:outcome). Use with
            blocked to explain why, or with done to record results.
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    task_id = _resolve_id(task_id) if task_id else task_id
    rows = _query_read(f"MATCH (t {{id: $id}}) WHERE {_task_label_match()} RETURN t.id AS id", {"id": task_id})
    if not rows:
        raise GraphError(f"Task not found: {task_id}")
    sets = [f"t.`{DCTERMS_MODIFIED}` = datetime($ts)"]
    params = {"id": task_id, "ts": _now()}
    # Store outcome atomically with status if both provided; otherwise as trailing SET
    outcome_in_cas = False
    superseded_now = False
    done_out_of_band = False
    safe_outcome = None
    if outcome:
        safe_outcome, _ = _redact_secrets(outcome)
        if len(safe_outcome) > 65536:
            raise GraphError("outcome exceeds maximum length (64KB)")
    if status:
        status_iri = _resolve_status(status)
        if status_iri not in TASK_STATES:
            raise GraphError(f"Invalid task status: '{status}'. Valid: backlog|ready|active|blocked|done|superseded|failed")
        # Block direct transition to ready — deprecated, has no operational semantics
        if status_iri == STATUS_READY:
            raise GraphError("Deprecated: 'ready' status has no operational semantics. Use backlog + Submit().")
        # Block direct transition to active — must use Claim() for atomic precondition recheck
        if status_iri == STATUS_ACTIVE:
            raise GraphError("Use Claim() to transition tasks to active status (atomic recheck gate)")
        lbl = status if status in _STATUS_MAP else status_iri.rsplit("#", 1)[-1]
        outcome_set = f", t.`{MEMORY_OUTCOME}` = $outcome" if outcome else ""
        outcome_params = {"outcome": safe_outcome} if outcome else {}
        if status_iri == STATUS_BLOCKED:
            # Third path: blocked from active OR backlog
            # active → blocked: worker hit a mid-execution blocker
            # backlog → blocked: supervisor eviction (dep permanently failed)
            result = _task_status_cas(task_id, status_iri, lbl,
                                      required_source=[STATUS_ACTIVE, STATUS_BACKLOG],
                                      ts=params["ts"], outcome=safe_outcome if outcome else None)
            if not result:
                raise GraphError("blocked transition only allowed from active or backlog")
            outcome_in_cas = True
        elif status_iri == STATUS_DONE:
            # Done path 1: active -> done, the worker finishing its run.
            result = _task_status_cas(task_id, status_iri, lbl,
                                      required_source=STATUS_ACTIVE,
                                      ts=params["ts"], outcome=safe_outcome if outcome else None)
            if not result:
                # Done path 2: backlog/blocked -> done for work
                # finished out of band (by hand, in a CR, by another agent).
                # Needs an outcome saying what finished it; refused while a
                # Submit is outstanding (see _task_done_out_of_band).
                cur = _query_read(
                    f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(cs) RETURN cs.id AS s",
                    {"id": task_id})
                cur_state = cur[0]["s"] if cur else None
                if cur_state in {STATUS_DONE, STATUS_SUPERSEDED, STATUS_FAILED}:
                    raise GraphError(
                        f"done transition not allowed: the task is "
                        f"{cur_state.rsplit('-', 1)[-1]} (terminal or failed); "
                        f"a failed task goes to backlog (retry) or superseded")
                if not (safe_outcome or "").strip():
                    raise GraphError(
                        "done from backlog/blocked needs an outcome saying what finished "
                        "the work (out-of-band completion); from active it is the worker's "
                        "own completion")
                if _task_worker_live(task_id):
                    raise GraphError(
                        "done transition not allowed: a worker of this task is still "
                        "running; let it finish, or TaskCancel it")
                if not _task_done_out_of_band(task_id, safe_outcome, params["ts"]):
                    raise GraphError(
                        "done transition not allowed: the task must be active (worker), "
                        "or backlog/blocked with no unclaimed Submit. A Submitted task "
                        "runs; to close it by hand, TaskCancel it, then set superseded")
                done_out_of_band = True
            outcome_in_cas = True
        elif status_iri == STATUS_BACKLOG:
            # Backlog path: from blocked or failed (retry/reset)
            result = _task_status_cas(task_id, status_iri, lbl,
                                      required_source=[STATUS_BLOCKED, STATUS_FAILED],
                                      ts=params["ts"], outcome=safe_outcome if outcome else None)
            if not result:
                raise GraphError("backlog transition only allowed from blocked or failed (retry/reset)")
            outcome_in_cas = True
        elif status_iri in {STATUS_FAILED, STATUS_SUPERSEDED}:
            # Terminal path: failed/superseded — only from NON-TERMINAL states
            result = _task_status_cas(task_id, status_iri, lbl,
                                      required_source="not_terminal",
                                      ts=params["ts"], outcome=safe_outcome if outcome else None)
            if not result:
                raise GraphError("Cannot transition: task is in a terminal state (done/superseded)")
            outcome_in_cas = True
            superseded_now = status_iri == STATUS_SUPERSEDED
        else:
            raise GraphError(f"No transition path for status '{status}'. "
                             f"Valid targets: backlog (from blocked/failed), blocked (from active), "
                             f"done (from active; from backlog/blocked with an outcome), "
                             f"failed/superseded (from non-terminal)")
    if priority: sets.append(f"t.`{MEMORY_PRIORITY}` = $p"); params["p"] = priority
    if outcome and not outcome_in_cas:
        sets.append(f"t.`{MEMORY_OUTCOME}` = $outcome"); params["outcome"] = safe_outcome
    if assigned_to:
        assigned_to = _resolve_id(assigned_to)
        # Atomic: delete old assigned_to edges + create new one in single query
        if validate:
            errs = _validate_edge(task_id, MEMORY_ASSIGNED_TO, assigned_to)
            if errs:
                raise GraphError(errs[0])
        _query_write(
            f"MATCH (t {{id: $id}}) "
            f"OPTIONAL MATCH (t)-[old:`{MEMORY_ASSIGNED_TO}`]->() DELETE old "
            f"WITH t "
            f"MATCH (a {{id: $aid}}) "
            f"MERGE (t)-[:`{MEMORY_ASSIGNED_TO}`]->(a)",
            {"id": task_id, "aid": assigned_to})
    if len(sets) > 1 or (outcome and not outcome_in_cas) or assigned_to:
        _query_write(f"MATCH (t {{id: $id}}) WHERE {_task_label_match()} SET {', '.join(sets)}", params)
    if superseded_now or done_out_of_band:
        # superseded and done satisfy requires, so release dependents the
        # way worker-loop does after done. Optimisation only: the supervisor's
        # dependency poll claims a waiting dependent anyway
        # (DispatchGen_v2). Best-effort: the status change has committed.
        try:
            # The submitter of the released dependents is whoever superseded
            # this task (design 3c "who the hop is"): the caller's session, or
            # none for a non-agent caller (submits without a record).
            _expand_frontier(task_id, _get_session_id())
        except Exception:
            logger.warning("frontier expansion after superseded/out-of-band done failed for %s",
                           task_id, exc_info=True)
    return _jsonld({}, echo=echo)

@mcp.tool()
@_telemetry
@_handle_graph_errors
def TaskList(scope_id: Optional[str] = None, status: Optional[str] = None,
             assigned_to: Optional[str] = None,
                    scope_walk: Literal["exact", "up", "down", "both"] = "exact",
                    brief: bool = False,
                    limit: int = 100,
                    echo: bool = False, validate: bool = True) -> str:
    """List tasks, optionally filtered.

    Returns Concise Bounded Description (CBD) for each task including
    status, edges (parents, dependencies, assignee), tags, and properties.
    Use brief=True for scheduling: returns only ID, title, status, and
    dependency edges (minimal tokens for DAG reasoning).

    Args:
        scope_id: Filter by scope. Recommended to avoid cross-project noise.
        status: Filter by status (backlog|ready|active|blocked|done|superseded|failed)
        assigned_to: Filter by assignee
        scope_walk: How to traverse scope hierarchy with scope_id.
            "exact" (default) — tasks directly in scope_id only
            "up" — include tasks from ancestor scopes
            "down" — include tasks from descendant scopes
            "both" — full tree (ancestors + descendants)
            Ignored when scope_id is not provided.
        brief: If true, return only ID + title + status + dependency edges
        limit: Max results. Default 100 if not specified.
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    scope_id = _resolve_id(scope_id) if scope_id else scope_id
    if scope_walk not in ("exact", "up", "down", "both"):
        return json.dumps({"error": "scope_walk must be one of: exact, up, down, both"})
    warn = None
    if scope_id:
        walk_scopes = _resolve_walk_scopes(scope_id, scope_walk)
        sids = list(walk_scopes)
        base = f"MATCH (t)-[:`{DCTERMS_IS_PART_OF}`]->(s) WHERE s.id IN $sids AND {_task_label_match()}"
        params = {"sids": sids}
    else:
        base = f"MATCH (t) WHERE {_task_label_match()}"
        params = {}
        warn = "WARNING: no scope_id provided — returning tasks from ALL projects. Use scope_id to filter."
    extra_match = ""
    if status:
        extra_match += f" MATCH (t)-[:`{MEMORY_STATUS}`]->(st {{id: $stid}})"
        params["stid"] = _resolve_status(status)
    if assigned_to:
        assigned_to = _resolve_id(assigned_to)
        extra_match += f" MATCH (t)-[:`{MEMORY_ASSIGNED_TO}`]->(at {{id: $atid}})"
        params["atid"] = assigned_to
    rows = _query_read(f"{base}{extra_match} "
                  f"RETURN t.id AS id ORDER BY "
                  f"CASE t.`{MEMORY_PRIORITY}` WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END "
                  f"LIMIT $lim",
                  {**params, "lim": limit + 1})
    has_more = len(rows) > limit
    if has_more: rows = rows[:limit]
    ids = [r["id"] for r in rows]
    if brief:
        # Scheduling mode: ID + title + status + dependency edges only
        brief_rows = _query_read(
            f"UNWIND $ids AS tid "
            f"MATCH (t {{id: tid}}) "
            f"OPTIONAL MATCH (t)-[:`{MEMORY_STATUS}`]->(st) "
            f"OPTIONAL MATCH (t)-[:`{DCTERMS_REQUIRES}`]->(dep) "
            f"RETURN t.id AS id, t.`{DCTERMS_TITLE}` AS title, "
            f"st.`{RDFS_LABEL}` AS status, COLLECT(DISTINCT dep.id) AS requires",
            {"ids": ids}) if ids else []
        # Re-sort to match the priority ordering from the initial query
        id_order = {tid: idx for idx, tid in enumerate(ids)}
        brief_rows.sort(key=lambda r: id_order.get(r["id"], len(ids)))
        tasks = brief_rows
    else:
        descs = _describe_batch(ids) if ids else {}
        tasks = [descs.get(i, {"id": i}) for i in ids]
    result = {"tasks": tasks, "count": len(tasks), "has_more": has_more}
    if warn: result["warning"] = warn
    return _jsonld(result, echo=echo)


@mcp.tool()
@_telemetry
@_handle_graph_errors
def TaskGet(task_id: str, include_children: bool = True,
            brief: bool = False, mode: str = None,
            echo: bool = False, validate: bool = True) -> str:
    """Get a task with full information package for execution.

    Default returns the full information package: task CBD,
    scope-chain constraints, relevant decisions, and children.

    Mode controls detail level:
      full   — (default) complete CBD + constraints + decisions + children
      work   — the worker's package: complete CBD + constraints + children,
               no decisions (decisions are most of a full
               package and workers do not need every scope decision)
      brief  — ID, title, status, priority, timestamps, dependency edges,
               assigned_to (id + name) and memory:model when set
      status — ID, title, status, priority, outcome only (minimal poll)

    Args:
        task_id: Task ID
        include_children: Include subtasks (default True, ignored in brief/status)
        brief: If true, equivalent to mode="brief" (backward compat)
        mode: Detail level: "full" | "work" | "brief" | "status"
              (overrides brief flag); any other value returns
              {"error": "invalid_mode"}
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    task_id = _resolve_id(task_id)

    # Resolve mode: explicit mode > brief flag > default full
    if mode is None:
        mode = "brief" if brief else "full"
    if mode not in ("full", "work", "brief", "status"):
        return json.dumps({"error": "invalid_mode",
                           "message": f"mode must be full|work|brief|status, got {mode!r}"})

    if mode == "status":
        # Minimal: single targeted query, no _describe(), no edges
        rows = _query_read(
            f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) "
            f"WHERE {_task_label_match()} "
            f"RETURN t.`{DCTERMS_TITLE}` AS title, "
            f"  t.`{MEMORY_PRIORITY}` AS priority, "
            f"  t.`{MEMORY_OUTCOME}` AS outcome, "
            f"  t.`{MEMORY_CLAIMED_AT}` AS claimed_at, "
            f"  t.`{MEMORY_COMPLETED_AT}` AS completed_at, "
            f"  t.`{MEMORY_SUBMITTED_AT}` AS submitted_at, "
            f"  t.`{DCTERMS_MODIFIED}` AS modified, "
            f"  s.`{RDFS_LABEL}` AS status",
            {"id": task_id})
        if not rows:
            raise GraphError(f"Task not found: {task_id}")
        row = rows[0]
        task = {"id": task_id, "title": row["title"], "status": row["status"],
                "priority": row.get("priority")}
        if row.get("outcome"):
            task["outcome"] = row["outcome"]
        if row.get("claimed_at"):
            task["claimed_at"] = row["claimed_at"]
        if row.get("completed_at"):
            task["completed_at"] = row["completed_at"]
        if row.get("submitted_at"):
            task["submitted_at"] = row["submitted_at"]
        if row.get("modified"):
            task["modified"] = row["modified"]
        return _jsonld({"task": task}, echo=echo)

    elif mode == "brief":
        # Lightweight: targeted query for core fields + dep edges
        rows = _query_read(
            f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) "
            f"WHERE {_task_label_match()} "
            f"RETURN t.`{DCTERMS_TITLE}` AS title, "
            f"  t.`{MEMORY_PRIORITY}` AS priority, "
            f"  t.`{MEMORY_OUTCOME}` AS outcome, "
            f"  t.`{MEMORY_CLAIMED_AT}` AS claimed_at, "
            f"  t.`{MEMORY_COMPLETED_AT}` AS completed_at, "
            f"  t.`{MEMORY_SUBMITTED_AT}` AS submitted_at, "
            f"  t.`{DCTERMS_MODIFIED}` AS modified, "
            f"  t.`{MEMORY_MODEL}` AS model, "
            f"  s.`{RDFS_LABEL}` AS status",
            {"id": task_id})
        if not rows:
            raise GraphError(f"Task not found: {task_id}")
        row = rows[0]
        task = {"id": task_id, "title": row["title"], "status": row["status"],
                "priority": row.get("priority")}
        if row.get("outcome"):
            task["outcome"] = row["outcome"]
        if row.get("claimed_at"):
            task["claimed_at"] = row["claimed_at"]
        if row.get("completed_at"):
            task["completed_at"] = row["completed_at"]
        if row.get("submitted_at"):
            task["submitted_at"] = row["submitted_at"]
        if row.get("modified"):
            task["modified"] = row["modified"]

        # Dep edges: requires (ID + title)
        dep_rows = _query_read(
            f"MATCH (t {{id: $id}})-[:`{DCTERMS_REQUIRES}`]->(dep) "
            f"WHERE {_task_label_match('dep')} "
            f"RETURN dep.id AS id, dep.`{DCTERMS_TITLE}` AS title",
            {"id": task_id})
        if dep_rows:
            task["requires"] = [{"id": d["id"], "title": d.get("title")} for d in dep_rows]

        # Reverse deps: required_by (ID + title)
        rev_rows = _query_read(
            f"MATCH (t {{id: $id}})<-[:`{DCTERMS_REQUIRES}`]-(dep) "
            f"WHERE {_task_label_match('dep')} "
            f"RETURN dep.id AS id, dep.`{DCTERMS_TITLE}` AS title",
            {"id": task_id})
        if rev_rows:
            task["required_by"] = [{"id": d["id"], "title": d.get("title")} for d in rev_rows]

        # Dispatch fields: worker-loop routes on assignment and
        # launches with the task's model, so brief must carry both — this lets
        # it skip the full information package (tens of KB per call).
        asg_rows = _query_read(
            f"MATCH (t {{id: $id}})-[:`{MEMORY_ASSIGNED_TO}`]->(a) "
            f"RETURN a.id AS id, a.`{SCHEMA_NAME}` AS name",
            {"id": task_id})
        if asg_rows:
            task["assigned_to"] = [{"id": a["id"], "name": a.get("name")} for a in asg_rows]
        if row.get("model"):
            task["memory:model"] = row["model"]

        return _jsonld({"task": task}, echo=echo)

    # mode == "full" | "work" — work omits decisions
    desc = _describe(task_id)
    if not desc or "memory:Task" not in desc.get("type", []):
        raise GraphError(f"Task not found: {task_id}")
    result = {"task": desc}
    if include_children:
        rows = _query_read(
            f"MATCH (c)-[:`{DCTERMS_IS_PART_OF}`]->(t {{id: $tid}}) WHERE {_task_label_match('c')} "
            f"RETURN c.id AS id",
            {"tid": task_id})
        child_ids = [r["id"] for r in rows]
        if child_ids:
            result["children"] = list(_describe_batch(child_ids).values())
    # Scope-chain constraints: task scope → parent scopes (follows memory:contextScope)
    task_scope_rows = _query_read(
        f"MATCH (t {{id: $tid}})-[:`{DCTERMS_IS_PART_OF}`]->(s) "
        f"WHERE s.id CONTAINS '/scope/' RETURN s.id AS sid",
        {"tid": task_id})
    all_scopes: set[str] = set()
    for r in task_scope_rows:
        all_scopes |= _resolve_walk_scopes(r["sid"], "up")
    if all_scopes:
        scope_params = {f"s{i}": sid for i, sid in enumerate(all_scopes)}
        sid_list = ", ".join(f"${k}" for k in scope_params.keys())
        scope_rows = _query_read(
            f"MATCH (cn:`{MEMORY_CONSTRAINT}`)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
            f"WHERE s.id IN [{sid_list}] "
            f"RETURN cn.id AS id, cn.`{DCTERMS_DESC}` AS text, cn.`{MEMORY_VERIFIABLE}` AS verifiable",
            scope_params)
        if scope_rows:
            result["constraints"] = scope_rows
        # Relevant decisions in the same scopes (full mode only)
        decision_rows = None if mode == "work" else _query_read(
            f"MATCH (d:`{MEMORY_DECISION}`)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
            f"WHERE s.id IN [{sid_list}] "
            f"RETURN d.id AS id, d.`{MEMORY_QUESTION}` AS question, d.`{MEMORY_ANSWER}` AS answer",
            scope_params)
        if decision_rows:
            result["decisions"] = decision_rows
    return _jsonld(result, echo=echo)

# ---------------------------------------------------------------------------
# LTM — Long-Term Memory (episodes, decisions, procedures, resources, tags)
# ---------------------------------------------------------------------------

# NOTE: NEPTUNE_MEMORY_EPISODE_STORAGE is read once at process start (in
# hooks/stop) and is fixed for the lifetime of the MCP server process.
# Runtime switching is not supported; restart the server to change mode.
# Future: config reload may support runtime switching.

@mcp.tool()
@_telemetry
@_handle_graph_errors
def EpisodeCreate(
    human_input: str,
    agent_response: str,
    summary: Optional[str] = None,
    tools_used: Optional[str] = None,
    files_modified: Optional[str] = None,
    scope_id: Optional[str] = None,
    related_issues: Optional[list[str]] = None,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Record an episodic memory — one human+agent exchange.

    Typically called by the stop hook, not directly by agents.
    Content >4KB is automatically tiered to S3 with a summary inline.

    Args:
        human_input: The human's input text
        agent_response: The agent's response text
        summary: Short summary for search (auto-generated if omitted)
        tools_used: Comma-separated tool names
        files_modified: Comma-separated file paths
        scope_id: Project scope to assign to
        related_issues: Issue IDs this episode relates to
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    warnings = []
    human_input, w = _redact_secrets(human_input); warnings.extend(w)
    agent_response, w = _redact_secrets(agent_response); warnings.extend(w)

    eid = _episode_id()

    storage_mode = os.environ.get("NEPTUNE_MEMORY_EPISODE_STORAGE", "local")
    if storage_mode not in ("local", "graph", "both"):
        return json.dumps({"error": f"Invalid NEPTUNE_MEMORY_EPISODE_STORAGE: {storage_mode!r}. Must be local|graph|both"})

    # S3 tiering + Bedrock abstract — only needed for graph storage
    if storage_mode in ("graph", "both"):
        h_text, h_uri = _tier_to_s3(human_input, eid, "humanInput")
        a_text, a_uri = _tier_to_s3(agent_response, eid, "agentResponse")
        abstract = summary or _generate_abstract(human_input)
    else:
        h_text, h_uri = human_input, None
        a_text, a_uri = agent_response, None
        abstract = summary or human_input[:300]

    doc = {"@type": "memory:Episode", "@id": eid,
           "description": h_text, "agentResponse": a_text, "abstract": abstract}
    if tools_used: doc["tools_used"] = tools_used
    if files_modified: doc["files_modified"] = files_modified
    if h_uri: doc["source"] = h_uri
    if a_uri: doc["agentResponseUri"] = a_uri
    # With validate=True a missing scope is a validation error (caller asked
    # for it).  With validate=False the guarded store would drop the whole
    # episode for a dangling scope, so the scope is linked after, only when
    # it exists, as before the guard.
    if scope_id and validate: doc["dcterms:isPartOf"] = scope_id

    # Write local first — JSONL is the source of truth for disaster recovery
    local_error = None
    created_ts = _now()
    if storage_mode in ("local", "both"):
        local_doc = {
            "@type": MEMORY_EPISODE, "@id": eid,
            "dcterms:created": created_ts,
            # Full redacted text, never the S3-tiered abstract: the local copy
            # is what EpisodeGet reads first.
            "dcterms:description": human_input or "",
            "memory:agentResponse": agent_response or "",
            "dcterms:abstract": abstract,
        }
        if scope_id: local_doc["memory:scope_id"] = scope_id
        try:
            episode_write(local_doc)
        except Exception as e:
            local_error = str(e)
        if not local_error:
            daemon_index(local_doc)

    result = {}
    if storage_mode in ("graph", "both"):
        result = _store_jsonld(doc, validate=validate)
        if scope_id and not validate:
            # MATCH-guarded MERGE: a no-op when the scope is absent.
            _store_edge(eid, DCTERMS_IS_PART_OF, _resolve_id(scope_id),
                        validate=False, merge=True)
        # Session edge (skip if no session — non-agent process)
        _sid = _get_session_id()
        if _sid:
            _store_edge(eid, DCTERMS_IS_PART_OF, _sid, validate=False, merge=True)
        # Related issues
        for issue_id in (related_issues or []):
            iid = _resolve_id(issue_id)
            _store_edge(eid, DCTERMS_SUBJECT, iid, validate=validate, merge=True)

    r = {"id": eid, "session_id": _get_session_id(), "created": result.get("created", created_ts)}
    if storage_mode == "local":
        r["storage"] = "local"
    if local_error: r["local_error"] = local_error
    if warnings: r["redacted"] = warnings
    merged = {**result, **r}
    return _jsonld(merged, echo=echo)


def _room_post_graph_write(eid, text, room_iri, agent_iri, *, session_iri,
                           scope_id=None, abstract=None, created=None,
                           append=True, validate=True) -> dict:
    """Write one room post to the graph: guarded node + room chain append.

    Shared by RoomPost and bin/rooms-migrate-to-graph.
    *text* is already redacted. append=False writes the node only (the
    migration splices it into the chain itself). *session_iri* is the poster's Session id,
    or a callable returning it (RoomPost MERGEs the current session only
    when it writes). *created* (ISO-8601) overrides dcterms:created, for a
    migrated post. Returns {"stored": <_store_jsonld result>} or a fixed
    error: graph_write_failed (nothing written), created_not_set (migration
    only: node written with the wrong time, not on the chain) or
    chain_append_failed (node written, not on the chain).
    """
    from neptune_memory.rooms import ROOM_CHAIN_APPEND_ATTEMPTS
    # S3 tiering + abstract are part of the guarded write: a failure
    # returns graph_write_failed and nothing is written.
    try:
        desc_text, desc_uri = _tier_to_s3(text, eid, "description")
        if abstract is None:
            abstract = _generate_abstract(text)
    except Exception:
        return {"error": "graph_write_failed", "id": eid}
    try:
        doc = {
            "@type": "memory:Episode",
            "@id": eid,
            "description": desc_text,
            "abstract": abstract,
            "as:audience": room_iri,
            "prov:wasAttributedTo": agent_iri,
        }
        if desc_uri:
            doc["source"] = desc_uri
        # dcterms:isPartOf -> poster's session (provenance, not in the
        # session's chain) and project scope, in the same guarded batch:
        # graph_write_failed always means nothing was written.
        sid = session_iri() if callable(session_iri) else session_iri
        part_of = [sid] if sid else []
        if scope_id:
            part_of.append(scope_id)
        if part_of:
            doc["dcterms:isPartOf"] = part_of
        stored = _store_jsonld(doc, validate=validate)
    except Exception:
        return {"error": "graph_write_failed", "id": eid}
    if created:
        # Migrated post: keep its original time. A failure leaves the node
        # with "now" and off the chain; the migration's next run restores
        # the time and appends it.
        try:
            _query_write(
                f"MATCH (e:`{MEMORY_EPISODE}` {{id: $eid}}) "
                f"SET e.`{DCTERMS_CREATED}` = datetime($ts)",
                {"eid": _resolve_id(eid), "ts": created}, retry_on_conflict=True)
        except Exception:
            return {"error": "created_not_set", "id": eid}
    if not append:
        return {"stored": stored}
    # Room chain append (§3.5): owner_label=MEMORY_ROOM, exponential
    # backoff.  Re-appending the same eid is a no-op once it is the head,
    # so a bounded outer retry is safe (r20 SHOULD 14).
    try:
        for _round in range(2):
            if _round == 1 and _query_read(
                    f"MATCH (:`{MEMORY_EPISODE}`)-[:`{MEMORY_PRECEDED_BY}`]->"
                    f"(e:`{MEMORY_EPISODE}` {{id: $eid}}) RETURN 1 AS x LIMIT 1",
                    {"eid": _resolve_id(eid)}):
                # Already below the head: a re-append would make a cycle.
                break
            try:
                chain_append_episode(
                    room_iri, _resolve_id(eid),
                    attempts=ROOM_CHAIN_APPEND_ATTEMPTS,
                    owner_label=MEMORY_ROOM,
                )
                break
            except GraphError:
                if _round == 1:
                    raise
    except Exception:
        # Any failure after the node is written: never raw exception text
        # (§3.5); the post exists but is not in the feed.
        return {"error": "chain_append_failed", "id": eid}
    return {"stored": stored}


_EPISODE_GET_FIELDS = (
    ("dcterms:created", "created"), ("dcterms:abstract", "abstract"),
    ("memory:session_id", "session_id"), ("memory:scope_id", "scope_id"),
    ("memory:cwd_slug", "cwd_slug"), ("as:audience", "audience"),
    ("memory:prev_episode_id", "prev_episode_id"),
)


def _episode_s3_text(uri: str):
    """Full text of a tiered episode field, from this graph's own bucket only."""
    if not uri or not uri.startswith("s3://"):
        return None
    bucket, _, key = uri[5:].partition("/")
    expected = os.environ.get("NEPTUNE_MEMORY_S3_BUCKET") or \
        f"neptune-memory-{os.environ.get('NEPTUNE_GRAPH_ID', '')}"
    if bucket != expected or not key:
        raise ValueError("episode S3 URI is not in this graph's bucket")
    from neptune_memory.graph import _timed_s3
    with _timed_s3():
        from neptune_memory.graph import _MAX_FETCH_BYTES
        # Whole object under the 512MB fetch bound, so a max_chars cap can
        # report the field's true length. Over the bound is an error.
        obj = _s3_client().get_object(Bucket=bucket, Key=key)
        try:
            data = obj["Body"].read(_MAX_FETCH_BYTES + 1)
        finally:
            obj["Body"].close()
    if len(data) > _MAX_FETCH_BYTES:
        raise ValueError("episode S3 object exceeds the fetch bound")
    return data.decode("utf-8", "replace")   # match the local readers


def _episode_get_bound(out: dict, max_chars):
    """Apply EpisodeGet's optional per-field cap, reporting full lengths."""
    if max_chars is None:
        return out
    for field in ("description", "agent_response"):
        text = out.get(field) or ""
        if len(text) > max_chars:
            out[field] = text[:max_chars]
            out[f"{field}_length"] = len(text)
            out["truncated"] = True
    return out


def _episode_maybe_cut(doc: dict, out: dict) -> list:
    """The fields of a local record that may hold text cut by a pre-2.45.0 writer:
    hooks/stop and bin/neptune-memory-capture kept exactly the first 2000
    chars of the prompt and 4000 of the response. A repaired record
    (memory:revised) holds the full text."""
    if doc.get("memory:revised"):
        return []
    return [f for f, cut in (("description", 2000), ("agent_response", 4000))
            if len(out[f]) == cut]


def _episode_get_graph(suffix: str):
    """EpisodeGet's graph read: the node, with tiered text fetched from S3.
    None when the graph has no such episode."""
    eid = _resolve_id(f"episode/{suffix}")
    rows = _query_read(
        f"MATCH (e:`{MEMORY_EPISODE}` {{id: $eid}}) "
        f"OPTIONAL MATCH (e)-[:`{DCTERMS_IS_PART_OF}`]->(sc) WHERE sc.id CONTAINS '/scope/' "
        f"OPTIONAL MATCH (e)-[:`{AS_AUDIENCE}`]->(rm) "
        f"RETURN e.`{DCTERMS_DESC}` AS description, "
        f"e.`{MEMORY_AGENT_RESP}` AS agent_response, "
        f"e.`{DCTERMS_SOURCE}` AS h_uri, e.`{MEMORY_AGENT_RESP_URI}` AS a_uri, "
        f"e.`{DCTERMS_CREATED}` AS created, e.`{DCTERMS_ABSTRACT}` AS abstract, "
        f"e.`{MEMORY_SESSION_ID}` AS session_id, e.`{MEMORY_CWD_SLUG}` AS cwd_slug, "
        f"head(collect(DISTINCT sc.id)) AS scope_id, head(collect(DISTINCT rm.id)) AS audience",
        {"eid": eid})
    if not rows:
        return None
    r = rows[0]
    out = {"id": eid, "found_in": "graph"}
    warnings = []
    for field, inline, uri in (("description", "description", "h_uri"),
                               ("agent_response", "agent_response", "a_uri")):
        try:
            full = _episode_s3_text(r.get(uri) or "")
        except Exception as exc:
            # The inline value (an abstract when tiered) is still returned.
            print(f"EpisodeGet: S3 fetch failed for {suffix}/{field}: {type(exc).__name__}",
                  file=sys.stderr)
            warnings.append(f"s3_fetch_failed:{field}")
            full = None
        out[field] = full if full is not None else (r.get(inline) or "")
    if warnings:
        out["warning"] = warnings
    for k in ("created", "abstract", "session_id", "scope_id", "cwd_slug", "audience"):
        if r.get(k):
            out[k] = r[k]
    return out


@mcp.tool()
@_telemetry
@_handle_graph_errors
def EpisodeGet(
    episode_id: str,
    max_chars: Optional[int] = None,
) -> str:
    """Read one episode by id with its full, untruncated text.

    Looks in local episode storage first: the files of every run directory
    of this user on this host, so it works from any cwd (e.g. an anonymous
    worker). Falls back to the graph, fetching text that was tiered to S3.
    Episodes stored only locally on another host are not found.

    Returns {"id", "found_in": "local"|"graph", "description" (the human
    input), "agent_response", and created/abstract/session_id/scope_id/
    cwd_slug/audience when present (prev_episode_id: local only)}, or {"error": "invalid_episode_id"} /
    {"error": "not_found"}.

    Local episodes written before 2.45.0 were cut at exactly 2000 chars of
    the prompt / 4000 of the response. A local hit with either length is
    has that field read from the graph copy when the graph has the
    episode ("text_from_graph": [fields]); a field the graph cannot supply
    keeps the local text and adds "possibly_truncated": true. A repaired
    record (memory:revised) is returned as is.

    Args:
        episode_id: E-xxxxxxxx, episode/E-xxxxxxxx, or the full IRI
        max_chars: Default None returns the full text. A positive value
            caps description and agent_response at that many chars each;
            a capped field adds "<field>_length" (its full length) and
            "truncated": true.
    """
    from neptune_memory.episodes import episode_get, _episode_suffix
    suffix = _episode_suffix(episode_id)
    if suffix is None:
        return json.dumps({"error": "invalid_episode_id"})
    if max_chars is not None and (isinstance(max_chars, bool) or not isinstance(max_chars, int)
                                  or max_chars < 1):
        return json.dumps({"error": "invalid_max_chars"})
    doc = episode_get(suffix)
    if doc is not None:
        # The stored @id; never resolve through the graph for a local hit
        # (a local-only worker may have no NEPTUNE_GRAPH_ID).
        out = {"id": doc.get("@id") or f"episode/{suffix}", "found_in": "local",
               "description": doc.get("dcterms:description", doc.get("description", "")) or "",
               "agent_response": doc.get("memory:agentResponse", doc.get("agentResponse", "")) or ""}
        for k, short in _EPISODE_GET_FIELDS:
            if doc.get(k):
                out[short] = doc[k]
        suspect = _episode_maybe_cut(doc, out)
        if suspect:
            # Written before 2.45.0, local text was cut at exactly 2000/4000
            # chars. Each suspect field is read from the
            # graph copy (full text via S3) when the graph has the episode
            # and that field's fetch worked; a field still unresolved is
            # flagged possibly_truncated.
            graph = None
            if os.environ.get("NEPTUNE_GRAPH_ID"):
                try:
                    graph = _episode_get_graph(suffix)
                except Exception as exc:
                    print(f"EpisodeGet: graph read for a possibly cut local episode failed: "
                          f"{type(exc).__name__}", file=sys.stderr)
            failed = set(w.split(":", 1)[1] for w in (graph or {}).get("warning", []))
            unresolved = [f for f in suspect if graph is None or f in failed]
            for f in suspect:
                if f not in unresolved:
                    out[f] = graph[f]
            if graph is not None and len(unresolved) < len(suspect):
                out["text_from_graph"] = [f for f in suspect if f not in unresolved]
            if unresolved:
                out["possibly_truncated"] = True
        return json.dumps(_episode_get_bound(out, max_chars))

    if not os.environ.get("NEPTUNE_GRAPH_ID"):
        return json.dumps({"error": "not_found", "id": f"episode/{suffix}"})
    out = _episode_get_graph(suffix)
    if out is None:
        return json.dumps({"error": "not_found", "id": _resolve_id(f"episode/{suffix}")})
    return json.dumps(_episode_get_bound(out, max_chars))


@mcp.tool()
@_telemetry
@_handle_graph_errors
def RoomPost(
    room: str,
    text: str,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Post a message to a room.

    A room post is a memory:Episode addressed to a room via as:audience.
    Posting does not require membership. The post's scope
    is the poster's current project scope; its author is the current
    agent identity.

    The text is free-form; its shape (decisions, outcomes, IDs) comes from
    steering, not from this API. Content is redacted before any write.

    Posts are always written to the graph, whatever
    NEPTUNE_MEMORY_EPISODE_STORAGE says: a guarded JSON-LD node plus a
    room chain append. The room is validated against the graph first; if
    the graph is unreachable the call returns graph_write_failed and
    writes nothing. chain_append_failed means the post node
    exists but is not in the feed: the caller MUST NOT retry.
    The agent IRI must name a prov:SoftwareAgent node, else unknown_identity.

    Error codes (fixed, never raw exception text):
        not_a_room, unknown_identity, empty_text,
        graph_write_failed, chain_append_failed.

    Args:
        room: Room IRI or short form (actor/ORG-xxxxxxxx, ORG-xxxxxxxx).
            Must be a node labelled memory:Room.
        text: Post content (non-empty). Redacted before write.
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    from neptune_memory.rooms import (
        current_agent_iri, _canonical_audience,
    )

    # ── Input validation ──────────────────────────────────────────────
    if not text or not text.strip():
        return json.dumps({"error": "empty_text"})

    # Identity check: unknown → fail before any write
    try:
        cwd = os.getcwd()
        agent_iri = current_agent_iri(cwd)
    except Exception:
        agent_iri = None
    if not agent_iri:
        return json.dumps({"error": "unknown_identity"})
    # Resolve agent IRI to full form; an unresolvable identity is unknown.
    try:
        agent_full_iri = _resolve_id(agent_iri)
    except Exception:
        return json.dumps({"error": "unknown_identity"})

    # Resolve room to full IRI (and its canonical/short forms).  Any
    # failure (unrecognized prefix, malformed id) is not_a_room, never
    # the raw resolver message.
    try:
        room_iri = _resolve_id(room)
        canonical_room = _canonical_audience(room)
    except Exception:
        return json.dumps({"error": "not_a_room"})

    # Redaction (§3.5): before any write, every sink.  If redaction
    # itself fails, nothing is written (never write unredacted text).
    try:
        text, redact_warnings = _redact_secrets(text)
    except Exception:
        return json.dumps({"error": "graph_write_failed"})

    # ── Validate room exists and is labelled memory:Room (§4.1, T7) ─────
    # Rooms are graph entities (created only by CreateEntity). The Room
    # label must be verified against the graph. If the graph is unreachable, fail (a graph outage
    # is not worked around).
    # The id is minted first so a graph outage can report it (W24).
    eid = _episode_id()
    # W24: the validation read is wrapped;
    # graph unreachable -> graph_write_failed, nothing written.
    # The same read verifies the agent IRI names a prov:SoftwareAgent node
    # (design §6); otherwise unknown_identity.
    try:
        room_rows = _query_read(
            f"OPTIONAL MATCH (r:`{MEMORY_ROOM}` {{id: $rid}}) "
            f"OPTIONAL MATCH (a:`{PROV_SOFTWARE_AGENT}` {{id: $aid}}) "
            "RETURN r.id AS id, a.id AS agent",
            {"rid": room_iri, "aid": agent_full_iri})
    except Exception:
        return json.dumps({"error": "graph_write_failed", "id": eid})
    row = room_rows[0] if room_rows else {}
    if not row.get("agent"):
        return json.dumps({"error": "unknown_identity"})
    if not row.get("id"):
        return json.dumps({"error": "not_a_room"})

    # ── Graph write (§3.5) ────────────────────────────────────────────
    created_ts = _now()
    # A scope id that names no scope node is dropped, not fatal: since posts
    # are graph-only, failing the guarded write would lose the post.
    scope_id = os.environ.get("NEPTUNE_MEMORY_SCOPE_ID")
    if scope_id:
        try:
            resolved = _resolve_id(scope_id)
        except Exception:  # noqa: BLE001 — malformed scope id: drop it
            scope_id = None
        else:
            try:
                if not _query_read(
                        "MATCH (s {id: $s}) WHERE any(l IN labels(s) WHERE l IN $labels) "
                        "RETURN s.id AS id",
                        {"s": resolved, "labels": list(SCOPE_KIND_LABELS.values())}):
                    scope_id = None
            except Exception:  # noqa: BLE001 — read fault: drop the scope, keep the post
                scope_id = None
    result = _room_post_graph_write(
        eid, text, room_iri, agent_full_iri,
        session_iri=_ensure_session_node,
        scope_id=scope_id,
        validate=validate)
    if "error" in result:
        if redact_warnings:
            result["redacted"] = redact_warnings
        return json.dumps(result)
    graph_result = result.get("stored")

    # ── Success response (§4.1) ───────────────────────────────────────
    r = {
        "id": eid,
        "room": canonical_room,
        "storage": "graph",
        "created": graph_result.get("created", created_ts) if graph_result else created_ts,
    }
    if redact_warnings:
        r["redacted"] = redact_warnings
    return _jsonld(r, echo=echo)


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
@_with_current_version
def DecisionRecord(
    question: str,
    answer: str,
    human_statement: str,
    scope_id: Optional[Union[str, list[str]]] = None,
    precedent: Optional[str] = None,
    approved_by: Optional[str] = None,
    overrides: Optional[str] = None,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Record a human-stated decision with full IBIS provenance scaffold.

    Use when a human has stated a decision and the agent needs to record it
    with proper evidentiary structure. The human's actual words become the
    Evidence grounding the argument. The server auto-constructs the complete
    IBIS deliberation chain (Evidence → Argument → Position → Issue, plus
    Decision → Issue via rationaleIn) atomically.

    CONTRACT: This tool is for recording what a human ACTUALLY STATED.
    It is not a shortcut for agents to bypass deliberation. For agent
    decisions backed by structured reasoning, use DecisionCreate with
    a rationale_issue linking to a resolved IBIS deliberation.

    Args:
        question: What was being decided
        answer: What was decided
        human_statement: The human's actual words (minimum 10 chars)
        scope_id: Scope id or list. Applied to all five nodes (Decision,
            Issue, Position, Argument, Evidence). If omitted, the agent's
            active scope; with neither, nothing is written and the result is
            {"error": "scope_required"}.
        precedent: Decision ID that served as precedent
        approved_by: Who approved (for exceptions/overrides)
        overrides: Constraint ID that this decision overrides
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    # ── Input validation ──────────────────────────────────────────────
    _MAX_DECISION_FIELD = 50_000  # chars — prevents graph bloat from oversized inputs
    question = (question or "").strip()
    answer = (answer or "").strip()
    human_statement = (human_statement or "").strip()
    approved_by = (approved_by or "").strip() if approved_by else ""
    if not question:
        return json.dumps({"error": "invalid_input", "message": "question must not be empty"})
    if not answer:
        return json.dumps({"error": "invalid_input", "message": "answer must not be empty"})
    if len(human_statement) < 10:
        return json.dumps({"error": "invalid_input",
                           "message": "human_statement must be at least 10 characters"})
    if len(question) > _MAX_DECISION_FIELD or len(answer) > _MAX_DECISION_FIELD or len(human_statement) > _MAX_DECISION_FIELD:
        return json.dumps({"error": "invalid_input",
                           "message": f"Fields must not exceed {_MAX_DECISION_FIELD} characters"})
    if approved_by and len(approved_by) > _MAX_DECISION_FIELD:
        return json.dumps({"error": "invalid_input",
                           "message": f"approved_by must not exceed {_MAX_DECISION_FIELD} characters"})

    # ── Secrets redaction ─────────────────────────────────────────────
    question, _ = _redact_secrets(question)
    answer, _ = _redact_secrets(answer)
    human_statement, _ = _redact_secrets(human_statement)
    if approved_by:
        approved_by, _ = _redact_secrets(approved_by)

    # ── Scope placement (all five scaffold nodes; DESIGN §2.2) ────────
    # Before the pre-warm: a scope_required call must write nothing.
    scope_iris, scope_source, scope_err = _place_scopes(scope_id, [])
    if scope_err:
        return json.dumps(scope_err)

    # ── Pre-warm caches ───────────────────────────────────────────────
    _ensure_agent_node()
    _ensure_person_node()
    _get_session_id()
    prec_iri = None
    if precedent:
        prec_iri = _resolve_id(precedent)
        rows = _query_read(f"MATCH (n:`{MEMORY_DECISION}` {{id: $id}}) RETURN n.id AS id", {"id": prec_iri})
        if not rows:
            return json.dumps({"error": "not_found", "message": f"Precedent decision not found: {precedent}"})
    over_iri = None
    if overrides:
        over_iri = _resolve_id(overrides)
        rows = _query_read(f"MATCH (n:`{MEMORY_CONSTRAINT}` {{id: $id}}) RETURN n.id AS id", {"id": over_iri})
        if not rows:
            return json.dumps({"error": "not_found", "message": f"Constraint not found: {overrides}"})

    # ── Pre-allocate IDs ──────────────────────────────────────────────
    ev_id = _iri("evidence", f"EV-{uuid.uuid4().hex[:8]}")
    arg_id = _iri("argument", f"A-{uuid.uuid4().hex[:8]}")
    pos_id = _iri("position", f"P-{uuid.uuid4().hex[:8]}")
    iss_id = _iri("issue", f"I-{uuid.uuid4().hex[:8]}")
    dec_id = _iri("decision", f"D-{uuid.uuid4().hex[:8]}")

    # ── Pre-allocate interaction seq (outside retry loop) ─────────────
    from neptune_memory.graph import _interaction_seq_lock
    import neptune_memory.graph as _g
    with _interaction_seq_lock:
        _g._interaction_seq += 1
        _fixed_seq = _g._interaction_seq

    # ── Pre-compute embeddings (Bedrock calls — avoid on retry) ───────
    embed_cache = {}
    # Decision embedding (question + answer)
    dec_text = f"{question} {answer}"[:S3V_EMBED_LENGTH]
    embed_cache["dec"] = _embed(dec_text)
    # Issue embedding (question)
    embed_cache["iss"] = _embed(question[:S3V_EMBED_LENGTH])
    # Evidence embedding (human statement)
    embed_cache["ev"] = _embed(human_statement[:S3V_EMBED_LENGTH])
    # Argument embedding (claim + warrant)
    arg_text = f"{answer} is the adopted decision outcome. Statements by an authorized decision-maker about matters within their authority constitute binding design choices"[:S3V_EMBED_LENGTH]
    embed_cache["arg"] = _embed(arg_text)
    # Position embedding (answer)
    embed_cache["pos"] = _embed(answer[:S3V_EMBED_LENGTH])

    def build():
        batch = CypherBatch()
        iid = _create_interaction_deferred(batch, "DecisionRecord", seq=_fixed_seq)

        # Phase 1: Create all nodes (no cross-references — edges come later)
        _store_jsonld_deferred(
            {"@type": "memory:Evidence", "description": human_statement},
            batch, node_id=ev_id, interaction_id=iid, validate=validate,
            _embed_cache=embed_cache["ev"])

        _store_jsonld_deferred(
            {"@type": "ibis:Argument",
             "claim": f"{answer} is the adopted decision outcome",
             "warrant": "Statements by an authorized decision-maker about matters within their authority constitute binding design choices",
             "qualifier": "presumptively",
             "rebuttal": "Unless later revised or superseded"},
            batch, node_id=arg_id, interaction_id=iid, validate=validate,
            _embed_cache=embed_cache["arg"])

        _store_jsonld_deferred(
            {"@type": "ibis:Position", "description": answer},
            batch, node_id=pos_id, interaction_id=iid, validate=validate,
            _embed_cache=embed_cache["pos"])

        _store_jsonld_deferred(
            {"@type": "ibis:Issue", "description": question},
            batch, node_id=iss_id, interaction_id=iid, validate=validate,
            _embed_cache=embed_cache["iss"])

        dec_doc = {"@type": "memory:Decision", "question": question, "answer": answer}
        if approved_by:
            dec_doc["approvedBy"] = approved_by
        _store_jsonld_deferred(
            dec_doc,
            batch, node_id=dec_id, interaction_id=iid, validate=validate,
            _embed_cache=embed_cache["dec"])

        # Phase 2: Inter-entity edges (all nodes now exist in the batch)
        _store_edge_deferred(batch, arg_id, IBIS_SUPPORTS, pos_id)        # Argument → Position
        _store_edge_deferred(batch, pos_id, IBIS_RESPONDS_TO, iss_id)     # Position → Issue
        _store_edge_deferred(batch, ev_id, MEMORY_GROUNDS, arg_id)        # Evidence → Argument
        _store_edge_deferred(batch, dec_id, MEMORY_RATIONALE_IN, iss_id)  # Decision → Issue

        # Phase 3: Status edges
        _set_status_deferred(batch, iss_id, "resolved")
        _set_status_deferred(batch, pos_id, "adopted")
        _set_status_deferred(batch, dec_id, "active")

        # Phase 4: Scope membership: every scaffold node, every scope
        for _node in (dec_id, iss_id, pos_id, arg_id, ev_id):
            for _s in scope_iris:
                _store_edge_deferred(batch, _node, DCTERMS_IS_PART_OF, _s)

        # Phase 5: Optional edges (precedent, overrides)
        if prec_iri:
            _store_edge_deferred(batch, dec_id, MEMORY_PRECEDED_BY, prec_iri)
        if over_iri:
            _store_edge_deferred(batch, dec_id, MEMORY_OVERRIDES, over_iri)

        # iid is None in a process with no session (no Interaction is
        # written); it must not count in the post-commit check.
        all_ids = [x for x in (ev_id, arg_id, pos_id, iss_id, dec_id, iid) if x is not None]
        return batch, all_ids, iid

    # ── Execute with retry ────────────────────────────────────────────
    for attempt in range(3):
        batch, all_ids, iid_used = build()
        existing = _query_read("UNWIND $ids AS i MATCH (n {id: i}) RETURN n.id AS id",
                          {"ids": all_ids})
        if existing:
            # Re-generate IDs on collision
            ev_id = _iri("evidence", f"EV-{uuid.uuid4().hex[:8]}")
            arg_id = _iri("argument", f"A-{uuid.uuid4().hex[:8]}")
            pos_id = _iri("position", f"P-{uuid.uuid4().hex[:8]}")
            iss_id = _iri("issue", f"I-{uuid.uuid4().hex[:8]}")
            dec_id = _iri("decision", f"D-{uuid.uuid4().hex[:8]}")
            continue
        try:
            batch.execute(retry_on_conflict=True)
        except ConflictRetryExhausted:
            # Conflict on batch write — regenerate IDs and retry
            ev_id = _iri("evidence", f"EV-{uuid.uuid4().hex[:8]}")
            arg_id = _iri("argument", f"A-{uuid.uuid4().hex[:8]}")
            pos_id = _iri("position", f"P-{uuid.uuid4().hex[:8]}")
            iss_id = _iri("issue", f"I-{uuid.uuid4().hex[:8]}")
            dec_id = _iri("decision", f"D-{uuid.uuid4().hex[:8]}")
            continue

        # Post-commit verification
        created = _query_read("UNWIND $ids AS i MATCH (n {id: i}) RETURN n.id AS id",
                         {"ids": all_ids})
        if len(created) < len(all_ids):
            raise GraphError("DecisionRecord: post-commit verification failed — partial creation")
        break
    else:
        raise GraphError("DecisionRecord: ID collision after 3 retries")

    # ── Build response ────────────────────────────────────────────────
    result = {
        "id": dec_id,
        "type": MEMORY_DECISION,
        "question": question,
        "answer": answer,
        "scaffold_issue": iss_id,
        "scaffold_position": pos_id,
        "scaffold_argument": arg_id,
        "scaffold_evidence": ev_id,
    }
    if iid_used is not None:
        result["interaction"] = iid_used
    if approved_by:
        result["approvedBy"] = approved_by
    _with_scope_result(result, scope_iris, scope_source)
    return _jsonld(result, echo=echo, extra_context=_SCOPE_RESULT_CONTEXT)


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
@_with_current_version
def DecisionCreate(
    question: str,
    answer: str,
    rationale_issue: str,
    precedent: Optional[str] = None,
    approved_by: Optional[str] = None,
    overrides: Optional[str] = None,
    scope_id: Optional[Union[str, list[str]]] = None,
    attributed_to: Optional[str] = None,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Record an agent decision backed by a resolved IBIS deliberation.

    REQUIRES a rationale_issue linking to a resolved IBIS Issue with a
    complete argumentation chain. The chain must have:
    1. Issue exists and is resolved
    2. Exactly one adopted Position
    3. At least one Argument supporting the adopted Position
    4. That argument has a non-empty warrant
    5. That argument has at least one Evidence via memory:grounds

    For recording human-stated decisions (testimony), use DecisionRecord
    instead — it auto-scaffolds the IBIS structure from the human's words.

    Args:
        question: What was being decided
        answer: What was decided
        rationale_issue: IBIS Issue ID with deep rationale (REQUIRED)
        precedent: Decision ID that served as precedent
        approved_by: Who approved (for exceptions/overrides)
        overrides: Constraint ID that this decision overrides
        scope_id: Scope id or list. If omitted, the decision takes ALL scopes
            of rationale_issue (the agent's active scope if it has none).
        attributed_to: Person, agent or organization ID the Decision is
            attributed to (prov:wasAttributedTo); it must already exist.
            As ARCHITECTURE.md defines the edge on a Decision, this is the
            committer or last editor of the source the decision was read
            from, not the decider named in its text (the backfill passes its
            source's author, or a quoted comment's author)
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    # ── Input validation ──────────────────────────────────────────────
    _MAX_DECISION_FIELD = 50_000
    question = (question or "").strip()
    answer = (answer or "").strip()
    rationale_issue = (rationale_issue or "").strip()
    approved_by = (approved_by or "").strip() if approved_by else ""
    if not question:
        return json.dumps({"error": "invalid_input", "message": "question must not be empty"})
    if not answer:
        return json.dumps({"error": "invalid_input", "message": "answer must not be empty"})
    if len(question) > _MAX_DECISION_FIELD or len(answer) > _MAX_DECISION_FIELD:
        return json.dumps({"error": "invalid_input",
                           "message": f"Fields must not exceed {_MAX_DECISION_FIELD} characters"})
    if approved_by and len(approved_by) > _MAX_DECISION_FIELD:
        return json.dumps({"error": "invalid_input",
                           "message": f"approved_by must not exceed {_MAX_DECISION_FIELD} characters"})
    if not rationale_issue:
        return json.dumps({"error": "rationale_required",
                           "message": "rationale_issue is required. Use DecisionRecord for human-stated decisions, or create an IBIS deliberation first."})

    # ── Secrets redaction ─────────────────────────────────────────────
    question, _ = _redact_secrets(question)
    answer, _ = _redact_secrets(answer)
    if approved_by:
        approved_by, _ = _redact_secrets(approved_by)

    p_iri = o_iri = None
    if precedent:
        p_iri = _resolve_id(precedent)
        rows = _query_read(f"MATCH (n:`{MEMORY_DECISION}` {{id: $id}}) RETURN n.id AS id", {"id": p_iri})
        if not rows:
            return json.dumps({"error": "not_found", "message": f"Precedent decision not found: {precedent}"})
    if overrides:
        o_iri = _resolve_id(overrides)
        rows = _query_read(f"MATCH (n:`{MEMORY_CONSTRAINT}` {{id: $id}}) RETURN n.id AS id", {"id": o_iri})
        if not rows:
            return json.dumps({"error": "not_found", "message": f"Constraint not found: {overrides}"})
    a_iri = None
    if attributed_to:
        # The prov:wasAttributedTo range (ia_schema.EDGE_SCHEMA): an existing
        # Person, SoftwareAgent or Organization; never created here.
        a_iri = _resolve_id(attributed_to)
        rows = _query_read("MATCH (n {id: $id}) RETURN labels(n) AS labels", {"id": a_iri})
        actor_types = {PROV_PERSON, PROV_SOFTWARE_AGENT, ORG_ORGANIZATION}
        if not rows or not actor_types & set(rows[0].get("labels") or []):
            return json.dumps({"error": "not_found",
                               "message": f"Person, agent or organization not found: {attributed_to}"})

    # ── IBIS chain validation (6 steps) ───────────────────────────────
    ri_iri = _resolve_id(rationale_issue)

    # Step 1: Issue exists (must be an ibis:Issue node)
    iss_rows = _query_read(f"MATCH (i:`{IBIS_ISSUE}` {{id: $id}}) RETURN i.id AS id", {"id": ri_iri})
    if not iss_rows:
        return json.dumps({"error": "chain_incomplete",
                           "message": f"Issue not found: {rationale_issue}"})

    # Step 2: Issue is resolved
    st_rows = _query_read(
        f"MATCH (i {{id: $id}})-[:`{MEMORY_STATUS}`]->(st) RETURN st.id AS status",
        {"id": ri_iri})
    if not st_rows or st_rows[0]["status"] != STATUS_RESOLVED:
        current = st_rows[0]["status"].rsplit("#", 1)[-1] if st_rows else "unknown"
        return json.dumps({"error": "chain_incomplete",
                           "message": f"Issue is not resolved (status: {current}). Resolve via IBISResolveIssue before creating a decision.",
                           "issue": rationale_issue})

    # Step 3: Exactly one adopted position
    pos_rows = _query_read(
        f"MATCH (p:`{IBIS_POSITION}`)-[:`{IBIS_RESPONDS_TO}`]->(i {{id: $id}}), "
        f"(p)-[:`{MEMORY_STATUS}`]->(st {{id: $adopted}}) "
        f"RETURN p.id AS id",
        {"id": ri_iri, "adopted": STATUS_ADOPTED})
    if not pos_rows:
        return json.dumps({"error": "chain_incomplete",
                           "message": "No adopted position found. Resolve the issue via IBISResolveIssue.",
                           "issue": rationale_issue})
    if len(pos_rows) > 1:
        return json.dumps({"error": "chain_incomplete",
                           "message": f"Multiple adopted positions found ({len(pos_rows)}). Exactly one is required.",
                           "issue": rationale_issue})

    adopted_pos = pos_rows[0]["id"]

    # Step 4: At least one supporting argument with warrant + grounds
    arg_rows = _query_read(
        f"MATCH (a:`{IBIS_ARGUMENT}`)-[:`{IBIS_SUPPORTS}`]->(p {{id: $pid}}) "
        f"RETURN a.id AS id, a.`{MEMORY_WARRANT}` AS warrant",
        {"pid": adopted_pos})
    if not arg_rows:
        return json.dumps({"error": "chain_incomplete",
                           "message": f"No supporting arguments for adopted position. Add one via IBISAddArgument(supports='{_compact_iri(adopted_pos)}', ...).",
                           "issue": rationale_issue,
                           "adopted_position": _compact_iri(adopted_pos)})

    # Step 5+6: Find at least one argument with non-empty warrant AND grounds
    valid_arg = None
    for row in arg_rows:
        if not row.get("warrant") or not row["warrant"].strip():
            continue
        # Check for evidence via memory:grounds
        ev_rows = _query_read(
            f"MATCH (ev)-[:`{MEMORY_GROUNDS}`]->(a {{id: $aid}}) RETURN ev.id AS id LIMIT 1",
            {"aid": row["id"]})
        if ev_rows:
            valid_arg = row["id"]
            break

    if not valid_arg:
        # Determine what's missing for a helpful error
        has_warrant = any(r.get("warrant") and r["warrant"].strip() for r in arg_rows)
        if not has_warrant:
            missing = "warrant (no argument has a non-empty warrant)"
        else:
            missing = "evidence via memory:grounds (add via IBISAddEvidence with argument_id)"
        return json.dumps({"error": "chain_incomplete",
                           "message": f"No fully-grounded argument found. Missing: {missing}",
                           "issue": rationale_issue,
                           "adopted_position": _compact_iri(adopted_pos)})

    # ── Scope placement: explicit, else the rationale Issue's scopes ──
    scope_iris, scope_source, scope_err = _place_scopes(
        scope_id, [ri_iri])
    if scope_err:
        return json.dumps(scope_err)

    # ── Chain validated — create decision (atomic batch with retry) ─────
    doc = {"@type": "memory:Decision", "question": question, "answer": answer}
    if approved_by: doc["approvedBy"] = approved_by

    dec_text = f"{question} {answer}"
    dec_embed = _embed(dec_text[:S3V_EMBED_LENGTH])

    # Pre-allocate interaction seq (reused across retries)
    from neptune_memory.graph import _interaction_seq_lock
    import neptune_memory.graph as _g2
    with _interaction_seq_lock:
        _g2._interaction_seq += 1
        _fixed_seq = _g2._interaction_seq
    dec_id = _iri("decision", f"D-{uuid.uuid4().hex[:8]}")
    # ri_iri already resolved above during validation

    def _build_batch():
        batch = CypherBatch()
        iid = _create_interaction_deferred(batch, "DecisionCreate", seq=_fixed_seq)
        _store_jsonld_deferred(doc, batch, node_id=dec_id, interaction_id=iid,
                               validate=validate, _embed_cache=dec_embed)
        # rationaleIn edge (Decision → Issue)
        _store_edge_deferred(batch, dec_id, MEMORY_RATIONALE_IN, ri_iri)
        # Optional edges
        if precedent:
            _store_edge_deferred(batch, dec_id, MEMORY_PRECEDED_BY, p_iri)
        if overrides:
            _store_edge_deferred(batch, dec_id, MEMORY_OVERRIDES, o_iri)
        if a_iri:
            _store_edge_deferred(batch, dec_id, PROV_ATTRIBUTED_TO, a_iri)
        for _s in scope_iris:
            _store_edge_deferred(batch, dec_id, DCTERMS_IS_PART_OF, _s)
        # Status (atomic with node creation)
        _set_status_deferred(batch, dec_id, "active")
        return batch, iid

    for _attempt in range(3):
        # Check for ID collision
        existing = _query_read("MATCH (n {id: $id}) RETURN n.id AS id", {"id": dec_id})
        if existing:
            dec_id = _iri("decision", f"D-{uuid.uuid4().hex[:8]}")
            continue
        batch, iid = _build_batch()
        try:
            batch.execute(retry_on_conflict=True)
        except ConflictRetryExhausted:
            dec_id = _iri("decision", f"D-{uuid.uuid4().hex[:8]}")
            continue
        # Post-commit verification
        created = _query_read("MATCH (n {id: $id}) RETURN n.id AS id", {"id": dec_id})
        if not created:
            raise GraphError("DecisionCreate: post-commit verification failed")
        break
    else:
        raise GraphError("DecisionCreate: ID collision persisted after 3 attempts")

    result = {"id": dec_id, "type": MEMORY_DECISION,
              "question": question, "answer": answer,
              "interaction": iid}
    _with_scope_result(result, scope_iris, scope_source)
    return _jsonld(result, echo=echo, extra_context=_SCOPE_RESULT_CONTEXT)


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def DecisionUpdate(
    decision_id: str,
    expected_version: int,
    outcome: Optional[str] = None,
    status: Optional[str] = None,
    question: Optional[str] = None,
    answer: Optional[str] = None,
    tags: Optional[list[str]] = None,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Update a decision with outcome or status change.

    Record what actually happened after a decision was made, or mark it
    as revised/superseded when circumstances change.

    Decisions use lazy versioning: they start unversioned (v0). The first
    content update preserves the original question/answer as v/1 and writes
    the update as v/2. Content fields that
    trigger version creation: question, answer.

    Metadata fields (no new version): outcome, status, tags.

    Args:
        decision_id: The decision to update
        outcome: What actually happened after the decision
        status: New status (active|upheld|revised|superseded); anything else
            is rejected. Status is an EDGE, not a property. Setting status is
            a metadata write and is always allowed. A CONTENT update
            (question/answer) requires the decision to be active or to have
            NO status edge (absent is silently promoted to active on the first
            version); a content update on an upheld/revised/
            superseded/deprecated decision is rejected with a clear reason,
            not a spurious version_conflict — set status='active' first.
        question: Updated decision question (creates new version)
        answer: Updated decision answer (creates new version)
        tags: Updated tag labels (replaces all). Empty list clears all. Omit to leave unchanged.
        expected_version: REQUIRED (no blind writes). The entity's
            current version number — read it from current_version in
            IBISGetIssue (decisions) or the previous *Update response;
            0 = not yet versioned. A mismatch fails with version_conflict and
            nothing is written. Missing, negative or non-integer values are
            rejected.
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation

    Returns:
        Always ``current_version`` (int): the value to pass as expected_version
        on the next update.
        On a version-creating update: ``id``, ``version_id`` (plus tool-
        specific fields). On a metadata-only update (no content change, no
        new version): ``{id}``. If the post-swap vector upsert fails the version
        is still created and ``warning: "embedding_failed"`` is returned (or
        ``"embedding_failed: credentials"`` plus ``credential_hint`` when the
        credential refresh/retry also failed) — the entity will not appear in
        vector search until re-embedded.
    """
    decision_id = _resolve_id(decision_id) if decision_id else decision_id
    ts = _now()

    has_content = any([question is not None, answer is not None])

    _require_expected_version(expected_version, "DecisionUpdate")
    if outcome is not None and not outcome.strip():
        raise GraphError("outcome must not be empty (omit it to leave unchanged)")
    if not has_content and outcome is None and status is None and tags is None:
        raise GraphError("At least one parameter must be provided")

    if status is not None:  # "" is invalid, not "absent"
        _status_iri = _resolve_status(status)
        if _status_iri not in DECISION_STATES:
            raise GraphError(
                f"Invalid decision status '{status}'. Allowed: active, "
                f"upheld, revised, superseded (status is "
                f"a controlled vocabulary per entity type).")

    # Validate text fields
    _MAX_DECISION_FIELD = 50_000  # same cap as DecisionRecord/DecisionCreate
    if question is not None:
        question = question.strip()
        if not question:
            raise GraphError("question must not be empty")
        if len(question) > _MAX_DECISION_FIELD:
            raise GraphError("question exceeds maximum length (50,000 chars)")
        question, _ = _redact_secrets(question)
    if answer is not None:
        answer = answer.strip()
        if not answer:
            raise GraphError("answer must not be empty")
        if len(answer) > _MAX_DECISION_FIELD:
            raise GraphError("answer exceeds maximum length (50,000 chars)")
        answer, _ = _redact_secrets(answer)
    if outcome:
        outcome, _ = _redact_secrets(outcome)
        if len(outcome) > _MAX_DECISION_FIELD:
            raise GraphError("outcome exceeds maximum length (50,000 chars)")

    tag_resolved_info = []
    new_vid = None
    embed_failed = False

    if has_content:
        # Version-creating path: read current state
        rows = _query_read(
            f"MATCH (d:`{MEMORY_DECISION}` {{id: $did}}) "
            f"OPTIONAL MATCH (d)-[:`{MEMORY_STATUS}`]->(st) "
            f"OPTIONAL MATCH (d)-[lv:`{IANA_LATEST_VER}`]->(v) "
            f"RETURN d.id AS id, "
            f"d.`{MEMORY_QUESTION}` AS cur_q, "
            f"d.`{MEMORY_ANSWER}` AS cur_a, "
            f"st.id AS status_id, "
            f"v.id AS latest_vid, v.`{MEMORY_SEQ}` AS latest_seq",
            {"did": decision_id})
        if not rows or not rows[0].get("id"):
            raise GraphError(f"Decision not found: {decision_id}")

        # Pre-check status before routing to the swap. The engine's guards
        # admit only absent-or-active status; a decision with an explicit
        # non-active status (upheld|revised|superseded) would be refused by
        # the engine too, but this gives the Decision-specific, actionable
        # message. The status is the STORED one: a
        # status='active' passed in this same call is applied after the
        # content guard, so reactivation must be a separate call.
        # deprecated is left to the engine's own message.
        # Compare by concept IRI, never by suffix/label:
        # a non-vocabulary target is reported verbatim.
        _status_id = rows[0].get("status_id")
        if _status_id and _status_id not in (STATUS_ACTIVE, STATUS_DEPRECATED):
            _st = _status_short(_status_id)
            raise GraphError(
                f"Cannot version a decision with status '{_st}': content "
                f"updates require status 'active'. First call "
                f"DecisionUpdate(status='active', expected_version=<current_version>) on its own, then update "
                f"question/answer in a separate call.")

        latest_vid = rows[0].get("latest_vid")
        latest_seq = rows[0].get("latest_seq") or 0

        # Caller-side CAS (expected_version is mandatory).
        current_ver = _version_number(latest_vid, latest_seq)
        if current_ver != expected_version:
            raise GraphError(
                f"version_conflict: expected v/{expected_version} "
                f"but current is v/{current_ver}")
        # Mint the Interaction only after validation + caller-side CAS: a
        # rejected call must leave no orphan provenance node (as ResourceUpdate).
        iid = _new_interaction_id()  # node is created in the engine's write txn (Atomic Interaction)

        cur_q = question if question is not None else (rows[0].get("cur_q") or "")
        cur_a = answer if answer is not None else (rows[0].get("cur_a") or "")

        # Single version reader.
        base_seq = current_ver
        snapshot = None
        if base_seq == 0:
            # v/1 (original question/answer) + v/2 (this update),
            # created by the engine in ONE transaction (TLA SnapFirst).
            snapshot = {MEMORY_QUESTION: rows[0].get("cur_q") or "",
                        MEMORY_ANSWER: rows[0].get("cur_a") or ""}
        next_seq = 2 if snapshot is not None else base_seq + 1
        new_vid = f"{decision_id}/v/{next_seq}"

        version_props = {
            MEMORY_QUESTION: cur_q,
            MEMORY_ANSWER: cur_a,
            f"{DCTERMS}created": ts,
            MEMORY_VALID_FROM: ts,
            MEMORY_SEQ: next_seq,
        }
        datetime_keys = {f"{DCTERMS}created", MEMORY_VALID_FROM}

        # Concept: sync question/answer for search
        concept_props = {MEMORY_QUESTION: cur_q, MEMORY_ANSWER: cur_a}
        if outcome:
            concept_props[MEMORY_OUTCOME] = outcome

        tag_iris = None
        if tags is not None:
            tag_iris, tag_resolved_info = _resolve_tag_concepts(tags)

        try:
            swap_result = _version_swap(VersionSwapRequest(
                entity_id=decision_id,
                expected_version=base_seq,
                version_node_id=latest_vid,
                new_version_id=new_vid,
                new_seq=next_seq,
                version_label=MEMORY_DECISION_VER,
                properties=version_props,
                datetime_keys=datetime_keys,
                concept_properties=concept_props,
                interaction_id=iid,
                interaction_summary="DecisionUpdate",
                new_status=status,
                tags=tag_iris,
                snapshot_properties=snapshot,
            ))
        except VersionConflict:
            if latest_vid:
                raise GraphError(
                    f"version_conflict: DecisionUpdate version swap failed: expected prev {latest_vid} "
                    f"not found (concurrent update?)")
            else:
                raise GraphError(
                    "version_conflict: DecisionUpdate first version failed: decision already "
                    "has a version (concurrent update?)")
        except VersionedEntityError as e:
            raise GraphError(f"DecisionUpdate failed: {e}")

        # Non-fatal, but surface rather than swallow (parity with
        # Procedure/Resource/ConstraintUpdate; credential-expiry
        # RuntimeError).
        try:
            _embed_node(decision_id, f"{cur_q} {cur_a}"[:S3V_EMBED_LENGTH])
        except Exception as _emb_e:
            embed_failed = _embed_failure_fields(_emb_e)
    else:
        # Metadata-only path (outcome, status, tags — no new version).
        # Route through the CAS-guarded _metadata_update engine, exactly
        # as ConstraintUpdate does. This gives us: (1) an existence check
        # (a nonexistent id → clean GraphError, not a silent no-op success),
        # and (2) expected_version conflict detection via a caller-side CAS
        # check (a stale expected_version → version_conflict). The prior
        # bare _query_write
        # path had neither guard, contradicting this tool's own docstring
        # and diverging from ConstraintUpdate's sibling behavior.
        # Existence check MUST be label-constrained to memory:Decision so a
        # non-Decision id returns "not found" instead of silently mutating a
        # wrong-typed node. The content path above uses a labeled MATCH;
        # _read_versioned_state matches ANY id (no label), so use it only to
        # read version state AFTER confirming the node is a Decision.
        _drows = _query_read(
            f"MATCH (n:`{MEMORY_DECISION}` {{id: $id}}) RETURN n.id AS id",
            {"id": decision_id})
        if not _drows or not _drows[0].get("id"):
            raise GraphError(f"Decision not found: {decision_id}")
        try:
            _vs = _read_versioned_state(decision_id)
        except VersionedEntityError:
            raise GraphError(f"Decision not found: {decision_id}")
        # Caller-side CAS: detect a stale expected_version. Passing the
        # freshly-read version_node_id to _metadata_update alone is NOT
        # sufficient — the engine guard would always match current state,
        # so the mismatch must be caught here (as ConstraintUpdate does).
        if expected_version != _vs.version:
            raise GraphError(
                f"version_conflict: expected v/{expected_version} "
                f"but current is v/{_vs.version}")
        # Mint the Interaction only after validation + caller-side CAS: a
        # rejected call must leave no orphan provenance node (as ResourceUpdate).
        iid = _new_interaction_id()  # node is created in the engine's write txn (Atomic Interaction)
        # Engine guard baseline (== expected_version after the check above).
        meta_expected_version = _vs.version

        concept_props = {MEMORY_OUTCOME: outcome} if outcome else None

        meta_tag_iris = None
        if tags is not None:
            meta_tag_iris, tag_resolved_info = _resolve_tag_concepts(tags)

        try:
            _metadata_update(MetadataUpdateRequest(
                entity_id=decision_id,
                expected_version=meta_expected_version,
                version_node_id=_vs.version_node_id,
                concept_properties=concept_props,
                new_status=status,
                tags=meta_tag_iris,
                interaction_id=iid,
                interaction_summary="DecisionUpdate",
            ))
        except VersionConflict:
            raise GraphError(
                "version_conflict: concurrent update during "
                "metadata-only decision write")
        except VersionedEntityError as e:
            raise GraphError(f"DecisionUpdate failed: {e}")

    if new_vid:
        result = {"id": decision_id, "version_id": new_vid, "current_version": _vnum(new_vid)}
        if tag_resolved_info: result["tags_resolved"] = tag_resolved_info
        if embed_failed: result.update(embed_failed)
        return _jsonld(result, echo=echo)
    result = {"id": decision_id, "current_version": expected_version}  # parity with ConstraintUpdate
    if tag_resolved_info: result["tags_resolved"] = tag_resolved_info
    return _jsonld(result, echo=echo)


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
@_with_current_version
def ProcedureCreate(
    title: str,
    body: str,
    format: Optional[str] = None,
    executable: bool = False,
    tags: Optional[list[str]] = None,
    scope_id: Optional[str] = None,
    source_episode: Optional[str] = None,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Create a procedure (reusable knowledge — code, runbook, SOP).

    Procedures are versioned. Updating the body via ProcedureUpdate creates
    a new version. Use tags to classify and AnnotationCreate to rate.
    Bodies >4KB are automatically tiered to S3 with a Bedrock-generated abstract inline.

    Args:
        title: Procedure title
        body: The procedure content (code, markdown, etc.)
        format: IANA media type (text/x-python, text/markdown, text/x-sh). Default: text/markdown
        executable: DEPRECATED — ignored. ProcedureRun works on any procedure with a signature.
        tags: Tag labels to classify (resolved or created automatically)
        scope_id: Project scope
        source_episode: Episode ID this was derived from
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    warnings = []
    body, w = _redact_secrets(body); warnings.extend(w)
    fmt = format or "text/markdown"

    # Create stable concept via _store_jsonld
    doc = {"@type": "memory:Procedure", "title": title}
    if scope_id: doc["dcterms:isPartOf"] = scope_id
    result = _store_jsonld(doc, validate=validate)
    pid = result["id"]
    _set_status(pid, "active")

    # Create version 1 (versioning is procedure-specific, not generic)
    vid = f"{pid}/v/1"
    ts = _now()
    body_text, body_uri = _tier_to_s3(body, vid, "body", content_type=fmt)
    props = {"vid": vid, "body": body_text, "fmt": fmt, "agent": os.environ.get("NEPTUNE_MEMORY_AGENT_NAME", "kiro-cli"), "ts": ts}
    p_str = f"id: $vid, `{MEMORY_BODY}`: $body, `{DCTERMS_FORMAT}`: $fmt, `{DCTERMS_CREATOR}`: $agent, `{DCTERMS_CREATED}`: datetime($ts), `{MEMORY_VALID_FROM}`: datetime($ts)"
    if body_uri: p_str += f", `{DCTERMS_SOURCE}`: $buri"; props["buri"] = body_uri
    _query_write(f"CREATE (v:`{MEMORY_PROC_VER}` {{{p_str}}})", props)
    # Set abstract on the Procedure node (describes current content)
    proc_abstract = _generate_abstract(body, content_type=fmt)
    _query_write(f"MATCH (p {{id: $pid}}) SET p.`{DCTERMS_ABSTRACT}` = $abs",
           {"pid": pid, "abs": proc_abstract})
    # Validate abstract against procedure summary format spec (warn mode)
    from neptune_memory.validate_procedure_summary import _validate_procedure_summary
    summary_violations = _validate_procedure_summary(proc_abstract)

    _store_edge(pid, IANA_LATEST_VER, vid, validate=False, merge=False)
    _store_edge(vid, IANA_VER_HISTORY, pid, validate=False, merge=False)
    if source_episode:
        _store_edge(vid, PROV_DERIVED_FROM, _resolve_id(source_episode), validate=validate, merge=False)

    resolved = _resolve_tags(tags or [], pid)
    r = {**result, "version_id": vid, "tags_resolved": resolved}
    if warnings: r["redacted"] = warnings
    if summary_violations: r["summary_warnings"] = summary_violations
    # Mechanical unfilled-placeholder signal: a body still carrying {{name}}
    # tokens is usually a template rendered without its values. A WARNING
    # field, never a refusal — templates are legitimately stored with
    # placeholders (a procedure template is one).
    unfilled = list(dict.fromkeys(
        _re.findall(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}", body)))
    if unfilled: r["unfilled_placeholders"] = unfilled
    return _jsonld(r, echo=echo)


import re as _re
import uuid

# Boundary markers for procedure signature truncation.
# The signature is everything BEFORE these markers.
_SIGNATURE_BOUNDARY_RE = _re.compile(
    r'^(?:'
    r'---\s*$'              # horizontal rule separator
    r'|## (?:Steps|Work|Activities|Procedure|Implementation)\b'  # imperative section headings
    r')',
    _re.MULTILINE
)


def _truncate_to_signature(body: str) -> str:
    """Return only the signature prefix of a procedure body.

    Truncates at the first boundary marker (--- or imperative heading).
    Returns full body (rstripped) if no boundary found.
    """
    m = _SIGNATURE_BOUNDARY_RE.search(body)
    if m:
        return body[:m.start()].rstrip()
    return body.rstrip()


@mcp.tool()
@_telemetry
@_handle_graph_errors
def ProcedureGet(
    procedure_id: str,
    version: Optional[int] = None,
    include_body: bool = True,
    signature_only: bool = False,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Retrieve a procedure and its content.

    Includes ``current_version`` (int, 0 = unversioned): pass it as
    ProcedureUpdate's expected_version.

    Returns the procedure metadata (title, status, tags, format) and the
    body of the latest version (or a specific version if requested).
    ``status`` is the short name (``active``/``deprecated``); an absent
    status edge is reported as ``active``.
    Bodies >4KB that were tiered to S3 are fetched automatically.

    Args:
        procedure_id: Procedure ID (e.g. PR-abc123, procedure/PR-abc123, or full IRI)
        version: Specific version number to retrieve (default: latest)
        include_body: If false, return metadata only (skip body + S3 fetch)
        signature_only: If true, return only the signature prefix of the body
            (parameters, outputs, exit criteria) — truncates at the first
            '---' separator or imperative section heading (## Steps, ## Work,
            ## Activities, ## Procedure). Falls back to full body if no
            boundary marker found.
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    pid = _resolve_id(procedure_id)

    # Fetch procedure concept + status + tags
    rows = _query_read(
        f"MATCH (p:`{MEMORY_PROCEDURE}` {{id: $pid}}) "
        f"OPTIONAL MATCH (p)-[:`{MEMORY_STATUS}`]->(st) "
        f"OPTIONAL MATCH (p)-[:`{DCTERMS_SUBJECT}`]->(tag:`{SKOS_CONCEPT}`) "
        f"RETURN p.`{DCTERMS_TITLE}` AS title, "
        f"p.`{DCTERMS_ABSTRACT}` AS abstract, "
        f"p.`{DCTERMS_CREATED}` AS created, "
        f"p.`{DCTERMS_MODIFIED}` AS modified, "
        f"st.id AS status, "
        f"collect(DISTINCT tag.`{SKOS_PREF_LABEL}`) AS tags",
        {"pid": pid})
    if not rows or rows[0].get("title") is None:
        return json.dumps({"error": f"Procedure not found: {procedure_id}"})
    r = rows[0]

    # Status: canonical short name derived from the concept IRI;
    # an absent status edge means active (ARCHITECTURE.md).
    _st = _status_short(r.get("status"))
    result = {"id": pid, "title": r["title"],
              "status": "active" if _st == "none" else _st}
    if r.get("abstract"): result["abstract"] = r["abstract"]
    if r.get("created"): result["created"] = r["created"]
    if r.get("modified"): result["modified"] = r["modified"]
    tags = [t for t in (r.get("tags") or []) if t]
    if tags: result["tags"] = tags

    # Fetch version
    if version is not None:
        vid = f"{pid}/v/{version}"
        ver_rows = _query_read(
            f"MATCH (v:`{MEMORY_PROC_VER}` {{id: $vid}}) "
            f"RETURN v.id AS vid, v.`{MEMORY_BODY}` AS body, v.`{DCTERMS_FORMAT}` AS format, "
            f"v.`{MEMORY_EXECUTABLE}` AS executable, v.`{DCTERMS_CREATOR}` AS creator, "
            f"v.`{DCTERMS_CREATED}` AS created, v.`{DCTERMS_SOURCE}` AS source",
            {"vid": vid})
    else:
        ver_rows = _query_read(
            f"MATCH (p {{id: $pid}})-[:`{IANA_LATEST_VER}`]->(v) "
            f"RETURN v.id AS vid, v.`{MEMORY_BODY}` AS body, v.`{DCTERMS_FORMAT}` AS format, "
            f"v.`{MEMORY_EXECUTABLE}` AS executable, v.`{DCTERMS_CREATOR}` AS creator, "
            f"v.`{DCTERMS_CREATED}` AS created, v.`{DCTERMS_SOURCE}` AS source",
            {"pid": pid})

    if not ver_rows and version is not None:
        return json.dumps({"error": f"Version {version} not found for {procedure_id}"})
    if ver_rows:
        vr = ver_rows[0]
        result["version_id"] = vr["vid"]
        if vr.get("format"): result["format"] = vr["format"]
        if vr.get("executable") is not None: result["executable"] = vr["executable"]
        if vr.get("creator"): result["creator"] = vr["creator"]
        if vr.get("created"): result["version_created"] = vr["created"]

        if include_body:
            body = vr.get("body") or ""
            s3_uri = vr.get("source") or ""
            # Fetch full body from S3 if tiered
            if s3_uri and s3_uri.startswith("s3://"):
                parts = s3_uri[5:].split("/", 1)
                bucket = parts[0]
                expected = os.environ.get("NEPTUNE_MEMORY_S3_BUCKET") or \
                    f"neptune-memory-{os.environ.get('NEPTUNE_GRAPH_ID', '')}"
                if bucket != expected:
                    return json.dumps({"error": "S3 source bucket mismatch"})
                if len(parts) < 2 or not parts[1]:
                    return json.dumps({"error": "Malformed S3 URI for procedure body"})
                try:
                    from neptune_memory.graph import _timed_s3
                    with _timed_s3():
                        obj = _s3_client().get_object(Bucket=bucket, Key=parts[1])
                        body = obj["Body"].read().decode("utf-8")
                except Exception as exc:
                    print(f"ProcedureGet: S3 fetch failed for {pid}: {exc}", file=sys.stderr)
                    return json.dumps({"error": "Failed to retrieve tiered procedure body"})
            result["body"] = body
            if signature_only and body:
                result["body"] = _truncate_to_signature(body)

    # the value to pass back as expected_version (0 = unversioned).
    _annotate_current_version([result])
    return _jsonld(result, echo=echo)


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def ProcedureUpdate(
    procedure_id: str,
    expected_version: int,
    body: Optional[str] = None,
    title: Optional[str] = None,
    format: Optional[str] = None,
    tags: Optional[list[str]] = None,
    status: Optional[str] = None,
    executable: bool = False,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Update a procedure — creates a new version if body changes.

    Version swap is CAS-guarded: the MATCH clause pins the expected
    previous version ID, so a concurrent update that changes the
    latest-version pointer causes the swap to fail with GraphError
    rather than silently creating an orphaned version node. The
    first-version path guards with ``WHERE NOT (p)-[:latest-version]->()``
    to prevent concurrent first-version creation. Both paths use
    ``retry_on_conflict=True`` to handle MVCC conflicts.

    When body is provided alongside title or status, all updates are
    bundled into a single CypherBatch.  Title and status statements are
    guard-chained to the version swap via MATCH on the new version node
    — if the CAS swap fails, no title/status writes occur.

    Args:
        procedure_id: The stable procedure ID
        body: New body content (creates new version)
        title: Updated title
        format: Updated IANA media type
        tags: Updated tag labels (replaces all existing tags). Empty list clears all tags. Omit to leave unchanged.
        status: New status, active|deprecated; any other value is rejected.
            Status is an EDGE, not a property; an absent edge means active.
            Setting status is a metadata write. A CONTENT update requires the
            entity to be active or to have no status edge (absent is promoted
            to active on the first version); content updates on a
            deprecated entity are rejected with a clear reason — set
            status='active' first.
        executable: DEPRECATED — ignored. ProcedureRun works on any procedure with a signature.
        expected_version: REQUIRED (no blind writes). The entity's
            current version number — read it from current_version in
            ProcedureGet or the previous *Update response;
            0 = not yet versioned. A mismatch fails with version_conflict and
            nothing is written. Missing, negative or non-integer values are
            rejected.
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation

    Returns:
        Always ``current_version`` (int): the value to pass as expected_version
        on the next update.
        On a version-creating update: ``id``, ``version_id`` (plus tool-
        specific fields). On a metadata-only update (no content change, no
        new version): ``{id}``. If the post-swap vector upsert fails the version
        is still created and ``warning: "embedding_failed"`` is returned (or
        ``"embedding_failed: credentials"`` plus ``credential_hint`` when the
        credential refresh/retry also failed) — the entity will not appear in
        vector search until re-embedded.
    """
    procedure_id = _resolve_id(procedure_id) if procedure_id else procedure_id
    ts = _now()
    params = {"pid": procedure_id, "ts": ts}

    _require_expected_version(expected_version, "ProcedureUpdate")
    # Validate status early — before S3 upload and Bedrock calls. Domain-
    # restricted like Constraint/Decision: a Task/Issue status
    # must not land on a Procedure.
    if status is not None:  # "" is invalid, not "absent"
        if _resolve_status(status) not in PROCEDURE_STATES:
            raise GraphError(
                f"Invalid procedure status '{status}'. Allowed: active, deprecated.")
    if not body and title is None and status is None and tags is None:
        # Parity with the sibling *Update tools: an empty call (or format
        # without body) must not report success.
        raise GraphError("At least one of body, title, status or tags must be provided")
    # Label-constrained existence check (parity with Constraint/Resource/
    # DecisionUpdate): the engine matches on id alone, so a
    # non-Procedure id would otherwise get a ProcedureVersion — and, via
    # absent→active promotion, a status edge — attached to the wrong node.
    if not _query_read(
            f"MATCH (p:`{MEMORY_PROCEDURE}` {{id: $pid}}) RETURN p.id AS id",
            {"pid": procedure_id}):
        raise GraphError(f"Procedure not found: {procedure_id}")

    new_vid = None
    prev_vid = None
    embed_failed = False
    redact_warnings = []
    summary_violations = []
    meta_warnings = []
    tag_resolved_info = []  # populated by whichever path resolves tags
    if body:
        # ── Procedure-specific prep: S3 tiering, abstract, embedding ──
        # Find current latest version (needed for version number).
        # NOTE: this uses the server-module _query_read (not the engine's)
        # so that tests (e.g., CR17) can patch it to simulate stale reads.
        rows = _query_read(
            f"MATCH (p {{id: $pid}})-[r:`{IANA_LATEST_VER}`]->(v) "
            f"RETURN v.id AS vid, v.`{MEMORY_SEQ}` AS seq", params)
        prev_vid = rows[0]["vid"] if rows else None

        # Single version reader: seq, else /v/N, else 1 for any existing
        # latest-version node. Legacy ProcedureVersions minted with a generic
        # entity/X-... id previously read as v0 and were routed to the
        # first-version path → permanent spurious conflict.
        current_ver = _version_number(prev_vid, rows[0].get("seq") if rows else None)
        ver_num = current_ver + 1

        # Caller-side CAS (expected_version is mandatory).
        if current_ver != expected_version:
            raise GraphError(
                f"version_conflict: expected v/{expected_version} "
                f"but current is v/{current_ver}")
        # Mint the Interaction only after validation + caller-side CAS: a
        # rejected call must leave no orphan provenance node (as ResourceUpdate).
        iid = _new_interaction_id()  # node is created in the engine's write txn (Atomic Interaction)

        new_vid = f"{procedure_id}/v/{ver_num}"
        fmt = format or "text/markdown"
        body, w = _redact_secrets(body)
        redact_warnings = w
        body_text, body_uri = _tier_to_s3(body, new_vid, "body", content_type=fmt)

        # Pre-compute side effects BEFORE the swap so they can be
        # bundled into the atomic transaction.
        proc_abstract = _generate_abstract(body, content_type=fmt)
        from neptune_memory.validate_procedure_summary import _validate_procedure_summary
        summary_violations = _validate_procedure_summary(proc_abstract)
        embed_text = f"{title or ''} {body_text[:500]}"

        # ── Build version node properties ────────────────────────────
        version_props = {
            MEMORY_BODY: body_text,
            DCTERMS_FORMAT: fmt,
            DCTERMS_CREATOR: os.environ.get("NEPTUNE_MEMORY_AGENT_NAME", "kiro-cli"),
            f"{DCTERMS}created": ts,
            MEMORY_VALID_FROM: ts,
            MEMORY_SEQ: ver_num,
        }
        datetime_keys = {f"{DCTERMS}created", MEMORY_VALID_FROM}
        if body_uri:
            version_props[DCTERMS_SOURCE] = body_uri

        # ── Build concept node properties (title, abstract) ──────────
        concept_props = {DCTERMS_ABSTRACT: proc_abstract}
        if title:
            concept_props[DCTERMS_TITLE] = title

        # ── Delegate to shared engine ────────────────────────────────
        try:
            # Pre-resolve tag concepts (find-or-create) before the atomic swap
            tag_iris = None
            if tags is not None:
                tag_iris, tag_resolved_info = _resolve_tag_concepts(tags)

            swap_result = _version_swap(VersionSwapRequest(
                entity_id=procedure_id,
                expected_version=ver_num - 1,  # what we read
                version_node_id=prev_vid,
                new_version_id=new_vid,
                new_seq=ver_num,
                version_label=MEMORY_PROC_VER,
                properties=version_props,
                datetime_keys=datetime_keys,
                concept_properties=concept_props,
                interaction_id=iid,
                interaction_summary="ProcedureUpdate",
                new_status=status,
                tags=tag_iris,
            ))
        except VersionConflict as e:
            # Translate to GraphError for backward-compatible error handling.
            # Preserve the original "version swap failed" phrasing that
            # tests (CR17) expect in the error message.
            if prev_vid:
                raise GraphError(
                    f"version_conflict: ProcedureUpdate version swap failed: expected prev {prev_vid} "
                    f"not found (concurrent update?)")
            else:
                raise GraphError(
                    f"version_conflict: ProcedureUpdate first version failed: procedure already "
                    f"has a version (concurrent update?)")
        except VersionedEntityError as e:
            # Non-conflict errors (deprecated, validation, missing interaction_id)
            # — pass through the actual message, don't suggest retrying
            raise GraphError(f"ProcedureUpdate failed: {e}")

        # Post-swap: vector embedding (idempotent upsert, separate API)
        try:
            _embed_node(procedure_id, embed_text)
        except Exception as _emb_e:
            embed_failed = _embed_failure_fields(_emb_e)
            meta_warnings.append(f"Version created but embedding failed: {_sanitize_error(str(_emb_e))}")

    # Title/status updates for the NO-BODY path (title-only or status-only).
    # When body is provided, title/status are bundled into the CAS batch above.
    if not body:
        # Determine current version for CAS guard (expected_version mandatory).
        rows = _query_read(
            f"MATCH (p {{id: $pid}})-[:`{IANA_LATEST_VER}`]->(v) "
            f"RETURN v.id AS vid, v.`{MEMORY_SEQ}` AS seq", params)
        _expected_vid = rows[0]["vid"] if rows else None
        # Same single reader as the body path: a versioned
        # procedure must never pick the unversioned guard.
        _cur = _version_number(_expected_vid, rows[0].get("seq") if rows else None)
        # Caller-side CAS (expected_version is mandatory).
        if _cur != expected_version:
            raise GraphError(
                f"version_conflict: expected v/{expected_version} "
                f"but current is v/{_cur}")
        # Mint the Interaction only after validation + caller-side CAS: a
        # rejected call must leave no orphan provenance node (as ResourceUpdate).
        iid = _new_interaction_id()  # node is created in the engine's write txn (Atomic Interaction)
        meta_expected_version = expected_version

        if title or status or tags is not None:
            concept_props = {}
            if title:
                concept_props[DCTERMS_TITLE] = title
            meta_tag_iris = None
            if tags is not None:
                meta_tag_iris, tag_resolved_info = _resolve_tag_concepts(tags)
            try:
                _metadata_update(MetadataUpdateRequest(
                    entity_id=procedure_id,
                    expected_version=meta_expected_version,
                    version_node_id=_expected_vid,
                    concept_properties=concept_props or None,
                    new_status=status,
                    tags=meta_tag_iris,
                    # format without body updates the current version node
                    # (copy-on-write, parity with ResourceUpdate)
                    version_properties=({DCTERMS_FORMAT: format}
                                        if format and _expected_vid else None),
                    interaction_id=iid,
                    interaction_summary="ProcedureUpdate",
                ))
            except VersionConflict as e:
                raise GraphError(
                    f"version_conflict: concurrent update detected during "
                    f"metadata-only write (expected version node {_expected_vid})")
            except VersionedEntityError as e:
                raise GraphError(str(e))

    # Tags are now resolved atomically in the engine CypherBatch (D2).
    # Collect the resolved info from whichever path was taken.
    # tag_resolved / meta_tag_resolved are set in the respective branches.
    if new_vid:
        result = {"id": procedure_id, "version_id": new_vid, "current_version": _vnum(new_vid)}
        if prev_vid: result["prev_version_id"] = prev_vid
        if tag_resolved_info: result["tags_resolved"] = tag_resolved_info
        if redact_warnings: result["redacted"] = redact_warnings
        if summary_violations: result["summary_warnings"] = summary_violations
        if meta_warnings: result["warnings"] = meta_warnings
        # Machine-readable flag, uniform across the four versioned *Update
        # tools; the human-readable detail stays in `warnings`.
        if embed_failed: result.update(embed_failed)
        return _jsonld(result, echo=echo)
    result = {"id": procedure_id, "current_version": expected_version}  # parity with siblings
    if tag_resolved_info: result["tags_resolved"] = tag_resolved_info
    if meta_warnings: result["warnings"] = meta_warnings
    return _jsonld(result, echo=echo)


_MIME_EXT = {"text/markdown": ".md", "text/plain": ".txt", "text/html": ".html",
             "text/x-python": ".py", "application/json": ".json", "application/pdf": ".pdf"}

def _ext_for_type(ct: str) -> str:
    return _MIME_EXT.get(ct, "")


# ── Submit outcome as a run reports it ──
_NO_SUPERVISOR_WORDS = ("No worker supervisor is running: the task is queued but "
                        "will not run until one is started.")


def _submit_error_words(resp: dict) -> str:
    """Plain words for a Submit error reply (no ids, no internal codes)."""
    code = str(resp.get("error") or "")
    if code == "queue_full":
        return ("The task could not be queued because the dispatch queue is full; "
                "run it again once the queue drains.")
    if code == "terminal":
        return "The task could not be queued because it has already finished."
    if code == "not_ready":
        return "The task could not be queued because it is not waiting to run."
    if code == "worker_too_old":
        # Same line as step and the retries.
        from neptune_memory.backfill.step import WORKER_TOO_OLD
        return WORKER_TOO_OLD
    return "The task could not be queued; run it again to retry."


#: Submit statuses a run counts as queued; every other status is a failure.
#: "submitted" also needs its
#: dispatch file (_submit_outcome).
_SUBMIT_QUEUED = ("submitted", "already_submitted")


def _submit_status_words(status: str, resp: dict) -> str:
    """Plain words for a Submit reply whose status is neither queued nor an
    error code (``timeout`` from an awaited Submit, or a status this server
    does not know): the status and Submit's own reason, if it gave one."""
    reason = next((str(resp[k]) for k in ("reason", "message", "note")
                   if resp.get(k)), "")
    words = f"The task was not confirmed as queued: Submit answered status '{status}'"
    if reason:
        words += f" ({reason[:200]})"
    return words + "; run it again to retry."


def _submit_error_entry(task_iri: str, status: str, words: str, resp: dict) -> dict:
    """One ``submit_errors`` entry. A worker_too_old refusal names its code
    (step reads it); a non-error status that is not queued names that status."""
    entry = {"task_id": task_iri, "error": words}
    if resp.get("error") == "worker_too_old":
        entry["submit_error"] = "worker_too_old"
    elif status != "error":
        entry["submit_status"] = status
    return entry


def _dispatch_file_present(task_iri: str, gen) -> bool:
    """A pending or active dispatch file exists for (task, dispatch_gen).

    With a supervisor that does not read generations (supervisor_reads_gen()
    false) Submit writes the bare legacy name, so that name counts too."""
    from neptune_memory.dispatch import (list_active_entries, _entries,
                                         supervisor_reads_gen)
    gens = {g for _i, g, _n in _entries("pending", task_iri)}
    gens |= {g for _i, g, _n in list_active_entries(task_iri)}
    try:
        gen = int(gen)
    except (TypeError, ValueError):
        return False
    # A NEWER generation also counts: a concurrent keyed re-call
    # may have queued g+1 and the supervisor dropped g, so the task is still
    # queued under its current dispatch_gen. An older file never counts.
    if gen and any(g and g >= gen for g in gens):
        return True
    return 0 in gens and not supervisor_reads_gen()


def _dispatch_task_queued(task_iri: str) -> bool:
    """Any pending or active dispatch file exists for the task (any gen)."""
    from neptune_memory.dispatch import is_active, is_pending
    return is_pending(task_iri) or is_active(task_iri)


def _submit_outcome(task_iri: str, resp: dict,
                    terminal_ok: bool = False) -> tuple[str, Optional[str]]:
    """(status, error words) a run may report for one Submit reply.

    "submitted" only when the dispatch file for this generation (or a newer
    one) exists — or the task already left backlog (a supervisor claimed it
    between the enqueue and this check). An error reply is never
    "submitted". "already_submitted" (the task is active) is queued too;
    any other status is returned with error words that name it.
    With ``terminal_ok`` (a DAG task, not the DECOMPOSE task),
    Submit's ``terminal`` answer — the task is already done or superseded —
    is "already_terminal", not an error: there is nothing left to queue
   ."""
    if terminal_ok and resp.get("error") == "terminal":
        return "already_terminal", None
    if "error" in resp:
        return "error", _submit_error_words(resp)
    st = resp.get("status")
    if st == "submitted":
        if _dispatch_file_present(task_iri, resp.get("dispatch_gen")):
            return "submitted", None
        # A transient graph error here must not abort a run whose
        # earlier tasks were already queued; it is reported for this task.
        try:
            rows = _query_read(
                f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS status",
                {"id": task_iri})
        except Exception as exc:  # noqa: BLE001 — reported, never raised
            logger.warning("submit check: status read failed for %s: %s", task_iri, exc)
            return "error", ("The task's queue state could not be confirmed; "
                             "run it again to retry.")
        # Submit answered "submitted", so the task WAS queued. Any later
        # non-backlog status (active, done, blocked, failed, superseded)
        # means a supervisor claimed it or it was cancelled after queueing;
        # the supervisor drops the file in both cases. Only a task still in
        # backlog with no file was never queued (reviewed and kept).
        if rows and rows[0].get("status") != STATUS_BACKLOG:
            return "submitted", None
        return "error", "The task was not queued: no dispatch file was written for it."
    if st == "already_submitted":
        return st, None
    # Any other status (``timeout`` from an awaited Submit, or one this server
    # does not know) is a failure that names the status, never a silent pass:
    # with no error, the run would neither count nor report the task.
    status = str(st or "unknown")
    return status, _submit_status_words(status, resp)


# ── Backfill v2 planner branch ── A pin is v2 iff its latest
# ProcedureVersion's memory:template_version is an integer >= the first v2
# template number, read from the committed template ledger, never a constant:
# the smallest key whose entry has "engine": "backfill-v2". No ledger, or no
# such entry (a checkout without the v2 template), makes every pin legacy, so
# the branch is dark. A string (the tv8 pins write "8") or a bool is never v2.
_TEMPLATE_LEDGER = (Path(__file__).resolve().parents[1]
                    / "resources" / "procedures" / "template-ledger.json")
#: Most SourceRegistration nodes one plan reads (bounded read). The read asks
#: for one more: a project over the bound is refused, never planned from a
#: partial list.
# The registration read's bound lives with the registry reader.
from neptune_memory.backfill.registry import LIMIT as _V2_SOURCE_LIMIT  # noqa: E402
from neptune_memory.backfill.registry import MIGRATION_WORDS as _V2_MIGRATION_TEXT  # noqa: E402
_V2_NO_SOURCE_WORDS = ("No source is switched on for this project, so nothing was "
                       "planned. Switch a source on and run it again.")
_V2_TOO_MANY_WORDS = (f"This project has too many sources to plan in one run (more "
                      f"than {_V2_SOURCE_LIMIT}), so nothing was planned.")
_V2_MIGRATION_WORDS = (f"{_V2_MIGRATION_TEXT[0].upper()}{_V2_MIGRATION_TEXT[1:]}: at least one "
                       f"of its sources is still registered the old way, so nothing was planned.")
#: A v2 pin is planned only for the ``engine_key`` that
#: ``neptune-memory-backfill step`` passes (``pin.engine_key``: the project's
#: scope id and the pin's template digest). Anything else is refused.
_V2_ENGINE_KEY_WORDS = ("This backfill can only be started with the backfill step command "
                        "for this project, so nothing was planned.")

def _first_v2_template_number() -> Optional[int]:
    """Smallest template-ledger key with ``"engine": "backfill-v2"``, or None."""
    try:
        ledger = json.loads(_TEMPLATE_LEDGER.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(ledger, dict):
        return None
    nums = []
    for key, entry in ledger.items():
        if isinstance(entry, dict) and entry.get("engine") == "backfill-v2":
            try:
                nums.append(int(key))
            except (TypeError, ValueError):
                continue
    return min(nums) if nums else None


def _is_v2_pin(template_version) -> bool:
    """True iff ``template_version`` is an integer >= the first v2 number."""
    if isinstance(template_version, bool) or not isinstance(template_version, int):
        return False
    first = _first_v2_template_number()
    return first is not None and template_version >= first


def _decompose_v2(procedure_id: str, title: str, run_scope_iri: str,
                  project_scope_iri: str, echo: bool, *, engine_key=None,
                  template_digest: Optional[str] = None) -> str:
    """Plan a v2 pin's run in code: no DECOMPOSE prompt, no model.

    First: ``engine_key`` must equal ``pin.engine_key(project
    scope, the pin's template digest)``, the value ``step`` passes; otherwise
    the run is refused with one plain line before any read, and nothing is
    written (ProcedureRun releases its claim). Then a running
    worker-supervisor whose supervisor.meta does not advertise backfill_v2
    refuses the run the same way ("cause": "worker-too-old").

    Reads the project's SourceRegistration nodes (one bounded read), plans one
    work + one gate task per enabled source with deterministic ids, and writes
    them together with a ``done`` bookkeeping task titled ``DECOMPOSE:
    <title>`` in ONE batch (``write_task_dag_atomic`` with caller ids).
    The reply has ProcedureRun's ``_decompose`` shape, with the bookkeeping
    task as ``task_id``; it is already done, so ProcedureRun's await returns
    at once and its Step 4 submits the planned tasks.
    """
    from neptune_memory.backfill import pin, planner, registry

    expected_key = pin.engine_key(project_scope_iri, template_digest or "")
    # Bytes, not str: compare_digest raises TypeError on a non-ASCII str
    # , and a bad key must get the plain refusal.
    if not isinstance(engine_key, str) or not hmac.compare_digest(
            engine_key.encode("utf-8"), expected_key.encode("utf-8")):
        return _jsonld({"error": _V2_ENGINE_KEY_WORDS, "cause": "engine-key",
                        "procedure_id": procedure_id, "planner": "backfill-v2"}, echo=echo)
    # A running worker-supervisor too old to run backfill tasks would hand
    # every planned task to an assistant as a prompt: plan and write nothing, so ProcedureRun
    # releases its claim and a later call plans the run.
    if _bf2_supervisor_too_old():
        return _jsonld({"error": _submit_error_words({"error": "worker_too_old"}),
                        "cause": "worker-too-old",
                        "procedure_id": procedure_id, "planner": "backfill-v2"}, echo=echo)

    # The registry dual reader. One bounded, ordered read; contract-2
    # registrations are read strictly, untagged ones as registry-list reads
    # them today.
    try:
        reg = registry.read(project_scope_iri, query_fn=lambda c, p: _query_read(c, p) or [])
    except registry.TooManySources:
        return _jsonld({"error": _V2_TOO_MANY_WORDS, "procedure_id": procedure_id,
                        "planner": "backfill-v2"}, echo=echo)
    if registry.blocks_v2(reg):
        # The code planner runs only when every enabled registration is
        # contract-2; nothing is written.
        return _jsonld({"error": _V2_MIGRATION_WORDS, "cause": "needs-migration",
                        "procedure_id": procedure_id, "planner": "backfill-v2"}, echo=echo)
    try:
        planned = planner.plan(registry.plannable(reg), run_scope_iri)
    except planner.NoEnabledSources:
        return _jsonld({"error": _V2_NO_SOURCE_WORDS, "procedure_id": procedure_id,
                        "planner": "backfill-v2"}, echo=echo)

    book_id = _resolve_id(planner.bookkeeping_id(run_scope_iri))
    tasks = [{"ref": "bookkeeping", "id": book_id, "title": f"DECOMPOSE: {title}",
              "description": (f"Planned in code by neptune-memory {_SERVER_VERSION} "
                              f"(backfill v2): {len(planned)} tasks."),
              "priority": "high", "status": "done"}]
    for t in planned:
        iri = _resolve_id(t.id)
        tasks.append({"ref": t.ref, "id": iri, "title": t.title,
                      "description": planner.brief(iri, _SERVER_VERSION),
                      "depends_on": list(t.depends_on), "status": "backlog"})

    _bf2_fault_point("planner_before_batch")
    write_task_dag_atomic(tasks, run_scope_iri)
    return _jsonld({
        "task_id": book_id,
        "title": f"DECOMPOSE: {title}",
        "procedure_id": procedure_id,
        "status": "done",
        "planner": "backfill-v2",
        "dag_tasks": len(planned),
        "message": "Planned in code; the run's tasks are ready to submit.",
    }, echo=echo)


@_audited
@_handle_graph_errors
def _decompose(
    procedure_id: str,
    scope_id: str,
    inputs: Optional[str | dict] = None,
    context_scope_id: Optional[str] = None,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Decompose a procedure into a task DAG with work + gate tasks.

    Internal — called by ProcedureRun(). Not a public MCP tool.

    Reads the procedure body, validates inputs against declared parameters,
    then creates a decomposition task and submits it. The worker produces
    work tasks (each with a paired verification gate task) and a final
    gate that checks exit criteria.

    Returns the decomposition task ID. Await it with TaskAwait() to get
    the resulting DAG.

    Well-known global parameters (available to every procedure):
        scope_id: Scope for created tasks — always passed to the worker
        constraints: Auto-loaded from scope via ConstraintList(scope_id)
        decisions: Auto-loaded from scope via GraphSearch(types=["Decision"])

    Procedures declare their own parameters in the signature block.
    The inputs dict is validated against those declared parameters
    (required must be present, unknown rejected). Well-known globals
    (scope_id, constraints, decisions) are injected by the runtime and
    need not be declared in the procedure signature.

    Args:
        procedure_id: Procedure to decompose (e.g. PR-0000f006)
        scope_id: Target scope for created tasks
        inputs: JSON object (str or dict) mapping parameter names to values/entity IDs.
            Validated against the procedure's declared Parameters: section.
        echo: If false, omit echo from response
        validate: If false, skip validation
    """
    from neptune_memory.decompose import (
        _build_decompose_description,
        _parse_signature_params,
        _validate_inputs,
    )

    # Resolve procedure
    procedure_id = _resolve_id(procedure_id)
    scope_iri = _resolve_id(scope_id)
    inputs_dict = inputs if isinstance(inputs, dict) else json.loads(inputs) if inputs else {}

    # Load procedure
    proc_rows = _query_read(
        f"MATCH (p {{id: $pid}}) "
        f"RETURN p.`{DCTERMS_TITLE}` AS title, p.`{DCTERMS_ABSTRACT}` AS abstract",
        {"pid": procedure_id})
    if not proc_rows:
        raise GraphError(f"Procedure not found: {procedure_id}")
    title = proc_rows[0].get("title", "")
    abstract = proc_rows[0].get("abstract", "")

    # Load body from latest version
    ver_rows = _query_read(
        f"MATCH (p {{id: $pid}})-[:`{IANA_LATEST_VER}`]->(v) "
        f"RETURN v.`{MEMORY_BODY}` AS body, v.`{DCTERMS_SOURCE}` AS source, "
        f"v.`{MEMORY_TEMPLATE_VER}` AS template_version, "
        f"v.`{MEMORY_TEMPLATE_DIG}` AS template_digest",
        {"pid": procedure_id})
    if not ver_rows:
        raise GraphError(f"No version found for procedure: {procedure_id}")
    # Row 21 / 12.3: a v2 pin is planned in code, before any body, input or
    # context read (the code DAG uses none of them); a legacy pin goes on.
    if _is_v2_pin(ver_rows[0].get("template_version")):
        ctx_iri = _resolve_id(context_scope_id) if context_scope_id else scope_iri
        return _decompose_v2(procedure_id, title, scope_iri, ctx_iri, echo,
                             engine_key=inputs_dict.get("engine_key"),
                             template_digest=ver_rows[0].get("template_digest"))
    body = ver_rows[0].get("body", "")
    # If body is tiered to S3, fetch it. A tiered version stores the Bedrock ABSTRACT in memory:body
    # (graph._tier_to_s3), so a non-empty body is no sign the full text is local: fetch whenever the source is
    # s3://. A failed fetch fails the run (below).
    source = ver_rows[0].get("source") or ""
    if source.startswith("s3://"):
        # Fetch failure: the abstract is the alternative rejected, so a body
        # that cannot be read FAILS the run instead of silently
        # decomposing the summary. Checked before any task is
        # written, so ProcedureRun releases its claim.
        body_holder = {}
        _fetch_version_body(source, body_holder)
        # An empty object is treated as unreadable: only bodies over 4 KB are
        # tiered, and an empty body would fall back to the abstract below.
        if not body_holder.get("body"):
            logger.warning("decompose: S3 body unreadable for %s: %s", procedure_id,
                           body_holder.get("content_error") or "bucket not readable here")
            return _jsonld({
                "error": (f"The full procedure text could not be read from {source}, "
                          f"so the run was not started. Check that the storage bucket "
                          f"is reachable from this host and run it again."),
                "body_source": source,
                "procedure_id": procedure_id,
            }, echo=echo)
        body = body_holder["body"]

    # Validate inputs against declared parameters (signature is in body;
    # fall back to abstract for legacy procedures without body signature)
    signature_text = _truncate_to_signature(body) if body else ""
    if not signature_text or "Parameters:" not in signature_text:
        signature_text = abstract or ""
    input_violations = _validate_inputs(signature_text, inputs_dict)
    if input_violations:
        return _jsonld({"error": "Input validation failed", "violations": input_violations}, echo=echo)

    # CONSTRAINT: When auto-loading scope context (constraints, decisions) for
    # procedure decomposition or task execution, the loader MUST traverse
    # ancestor scopes (scope_walk=up) to include inherited context from parent
    # scopes. This ensures child scopes inherit all governing constraints and
    # decisions from their ancestry chain.
    # Load scope context (constraints + decisions) — traverse ancestor scopes
    # to include inherited context from parent scopes (scope_walk="up").
    # Use context_scope_id (feature scope) if explicitly provided, otherwise
    # fall back to scope_id. When scope_id is a run scope under __execution,
    # the walker automatically follows memory:contextScope to the governance
    # scope and continues up from there — no special handling needed here.
    ctx_iri = _resolve_id(context_scope_id) if context_scope_id else scope_iri
    context_scopes = list(_resolve_walk_scopes(ctx_iri, "up"))
    constraint_rows = _query_read(
        f"MATCH (c:`{MEMORY_CONSTRAINT}`)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
        f"WHERE s.id IN $sids "
        f"WITH DISTINCT c "
        f"RETURN c.`{DCTERMS_DESC}` AS text",
        {"sids": context_scopes})
    constraints_text = "\n".join(f"- {r['text']}" for r in constraint_rows if r.get('text'))

    decision_rows = _query_read(
        f"MATCH (d:`{MEMORY_DECISION}`)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
        f"WHERE s.id IN $sids "
        f"WITH DISTINCT d "
        f"RETURN d.`{MEMORY_QUESTION}` AS q, d.`{MEMORY_ANSWER}` AS a",
        {"sids": context_scopes})
    decisions_text = "\n".join(f"- Q: {r.get('q','')} A: {r.get('a','')}" for r in decision_rows)

    # Build decomposition task description
    desc = _build_decompose_description(
        procedure_id=procedure_id,
        title=title,
        abstract=abstract,
        body=body,
        scope_id=scope_id,
        inputs=inputs_dict,
        constraints_text=constraints_text,
        decisions_text=decisions_text,
    )

    # Create and submit the decomposition task
    task_title = f"DECOMPOSE: {title}"
    task_doc = {
        "@type": "memory:Task",
        "title": task_title,
        "dcterms:description": desc,
        "dcterms:isPartOf": scope_iri,
        "memory:priority": "high",
    }
    task_result = _store_jsonld(task_doc, validate=validate)
    task_id = task_result["id"]
    _set_status(task_id, "backlog")

    # Submit for execution via the dispatch queue
    submit_response = json.loads(Submit(task_id=task_id, echo=echo, validate=validate))

    # A Submit error is an error reply, never "submitted"; the task stays in
    # backlog, so a keyed re-call can re-submit it (_resume_keyed_run). The
    # no-supervisor warning reaches the caller.
    submit_status, submit_err = _submit_outcome(task_id, submit_response)
    if submit_err:
        reply = {
            "error": submit_err,
            "submit_error": submit_response.get("error") or (
                "no_dispatch_file" if submit_status == "error" else "unconfirmed_status"),
            "task_id": task_id,
            "title": task_title,
            "procedure_id": procedure_id,
        }
        if submit_status != "error":
            # A status that is not queued: named, never passed.
            reply["submit_status"] = submit_status
        return _jsonld(reply, echo=echo)
    reply = {
        "task_id": task_id,
        "title": task_title,
        "procedure_id": procedure_id,
        "status": submit_status,
        "message": "Decomposition task submitted. Use TaskAwait() to wait for DAG creation.",
    }
    if submit_response.get("warning"):
        reply["warning"] = _NO_SUPERVISOR_WORDS
    return _jsonld(reply, echo=echo)


# Backward-compat alias for tests
Decompose = _decompose


# --- __execution namespace helpers ---
# Run scopes live under __execution/{YYYY-MM} to avoid polluting
# project/feature scope hierarchies with ephemeral execution state.
_EXECUTION_ROOT_NAME = "__execution"


def _ensure_execution_root(*, echo: bool = False, validate: bool = True) -> str:
    """Find or create the __execution root scope. Returns scope short-ID.

    Backward-compatible: finds existing root by label (may have random ID from
    pre-2.20 code). If none exists, uses MERGE on a deterministic ID for
    atomic creation under concurrency.
    """
    # Check for existing (may have random ID from earlier versions)
    existing = _query_read(
        f"MATCH (s:`{MEMORY_WORKSPACE}`) "
        f"WHERE s.`{RDFS_LABEL}` = $name "
        f"RETURN s.id AS id LIMIT 1",
        {"name": _EXECUTION_ROOT_NAME})
    if existing:
        iri = existing[0]["id"]
        return iri.rsplit("/", 1)[-1] if "/" in iri else iri
    # None exists — atomic MERGE with deterministic ID (atomic-create rule)
    import hashlib
    hex8 = hashlib.md5(b"__execution").hexdigest()[:8]
    root_iri = _iri("scope", f"S-{hex8}")
    results = _query_write(
        f"MERGE (s:`{MEMORY_WORKSPACE}`:`{MEMORY_SCOPE_TYPE}` {{id: $id}}) "
        f"ON CREATE SET s.`{RDFS_LABEL}` = $name, s.`{DCTERMS_CREATED}` = datetime($ts) "
        f"RETURN s.id AS id",
        {"id": root_iri, "name": _EXECUTION_ROOT_NAME, "ts": _now()})
    if results:
        iri = results[0]["id"]
        return iri.rsplit("/", 1)[-1] if "/" in iri else iri
    raise RuntimeError("MERGE returned no results for __execution root — should never happen")


def _ensure_execution_partition(year_month: str, *, echo: bool = False, validate: bool = True) -> str:
    """Find or create __execution/{YYYY-MM} partition. Returns scope short-ID.

    Backward-compatible: finds existing partition by label. If none exists,
    uses MERGE on a deterministic ID for atomic creation.
    """
    partition_name = f"__execution/{year_month}"
    # Check for existing (may have random ID from earlier versions)
    existing = _query_read(
        f"MATCH (s:`{MEMORY_WORKSPACE}`) "
        f"WHERE s.`{RDFS_LABEL}` = $name "
        f"RETURN s.id AS id LIMIT 1",
        {"name": partition_name})
    if existing:
        iri = existing[0]["id"]
        partition_id = iri.rsplit("/", 1)[-1] if "/" in iri else iri
    else:
        # Atomic MERGE with deterministic ID (atomic-create rule)
        import hashlib
        hex8 = hashlib.md5(partition_name.encode()).hexdigest()[:8]
        partition_iri = _iri("scope", f"S-{hex8}")
        results = _query_write(
            f"MERGE (s:`{MEMORY_WORKSPACE}`:`{MEMORY_SCOPE_TYPE}` {{id: $id}}) "
            f"ON CREATE SET s.`{RDFS_LABEL}` = $name, s.`{DCTERMS_CREATED}` = datetime($ts) "
            f"RETURN s.id AS id",
            {"id": partition_iri, "name": partition_name, "ts": _now()})
        if not results:
            raise RuntimeError(f"MERGE returned no results for {partition_name} — should never happen")
        iri = results[0]["id"]
        partition_id = iri.rsplit("/", 1)[-1] if "/" in iri else iri
    # Ensure hierarchy (idempotent — ScopeAddChild checks for existing edge)
    exec_root = _ensure_execution_root(echo=echo, validate=validate)
    ScopeAddChild(parent=exec_root, child=partition_id, echo=echo, validate=validate)
    return partition_id


def _run_scope_enrich(run_scope_iri: str, run_name: str) -> None:
    """Give a run_key scope the same graph citizenship as keyless ones.

    The raw MERGE carries no prov:wasGeneratedBy and no embedding, which
    made run_key runs strictly poorer graph citizens than keyless ones.
    Claim-winner only (incl. a stale-claim rescuer — a rescued scope must
    not stay permanently unenriched): a resume must not mint a fresh
    Interaction per re-call. Best-effort, MERGE-idempotent.
    """
    try:
        iid = _next_interaction("store:ProcedureRun(run_key)")
        _query_write(
            f"MATCH (n {{id: $nid}}), (i {{id: $iid}}) "
            f"MERGE (n)-[:`{PROV_GENERATED_BY}`]->(i)",
            {"nid": run_scope_iri, "iid": iid})
        _embed_node(run_scope_iri, run_name)
    except Exception:  # noqa: BLE001 — enrichment, never the run's fate
        pass


def _run_claim_release(run_scope_iri: str, claim_token: str) -> None:
    """Winner failed BEFORE a decompose task exists: clear the claim.

    Without this, the failed winner's fresh claim wedges the run_key
    for the whole TTL — every re-call finds no DAG and no decompose
    task, sees a fresh claim, and answers decompose_in_progress,
    masking a hard failure as progress. CAS on our own
    token so a rescuer that legitimately re-took a stale claim is
    never clobbered. Best-effort: on a miss the TTL still bounds it.
    """
    try:
        _query_write(
            f"MATCH (s {{id: $sid}}) "
            f"WHERE s.`{MEMORY}run_claimed` = $tok "
            f"REMOVE s.`{MEMORY}run_claimed`",
            {"sid": run_scope_iri, "tok": claim_token},
            retry_on_conflict=True)
    except Exception:  # noqa: BLE001 — release, never the error's fate
        pass


def _resume_keyed_run(run_scope_iri: str, run_key: str, run_hex: str,
                      run_name: str, echo: bool, validate: bool):
    """The claim-lost path of a keyed ProcedureRun: resume, judge, or rescue.

    Returns ``(reply, rescued_claim_token)`` — exactly one is non-None:

    * ``reply`` — a terminal JSON-LD string the caller returns as-is
      (a resume answer, a fragment/in-progress verdict, or an error).
    * ``rescued_claim_token`` — this call CAS-re-took a stale claim and
      is now the decompose winner; the caller proceeds to decompose
      holding this token (explicit return, not nonlocal reassignment —
      the closure-over-mutable-token pattern is what wedged an earlier version).
    """
    # Another invocation holds (or held) the decompose claim — this
    # is a retry/resume, not a new run. The DECOMPOSE bookkeeping
    # task is NOT part of the DAG: counting it made a run that died
    # after decompose-task creation but before the DAG materialized
    # resume forever with task_count=1 and the decompose task as
    # root (title prefix "DECOMPOSE: " is set by _decompose).
    task_rows = _query_read(
        f"MATCH (t:`{MEMORY_TASK}`)-[:`{DCTERMS_IS_PART_OF}`]->"
        f"(s {{id: $sid}}) "
        f"RETURN t.id AS id, t.`{DCTERMS_TITLE}` AS title",
        {"sid": run_scope_iri}) or []
    _is_dec = lambda r: str(r.get("title") or "").startswith("DECOMPOSE: ")  # noqa: E731
    dag_rows = [r for r in task_rows if not _is_dec(r)]
    dec_rows = [r for r in task_rows if _is_dec(r)]
    if not dag_rows:
        if dec_rows:
            dtid = dec_rows[0]["id"]
            dt_short = dtid.rsplit("/", 1)[-1]
            st_rows = _query_read(
                f"MATCH (t {{id: $tid}})-[:`{MEMORY_STATUS}`]->(st) "
                f"RETURN st.id AS status", {"tid": dtid})
            status = str((st_rows or [{}])[0].get("status")
                         or "").rsplit("status-", 1)[-1]
            if status == "blocked":
                # Resumable, not failed — same verdict as the first call's
                # Step 3 so a keyed re-call never contradicts it.
                return _jsonld({
                    "resumed": True,
                    "run_key": run_key,
                    "run_scope_id": f"S-{run_hex}",
                    "decompose_task_id": dtid,
                    "decompose_status": status,
                    "decompose_blocked": True,
                    "note": _decompose_blocked_note(dtid, run_key),
                }, echo=echo), None
            if status == "failed":
                return _jsonld({
                    "resumed": True,
                    "run_key": run_key,
                    "run_scope_id": f"S-{run_hex}",
                    "decompose_task_id": dtid,
                    "error": f"decomposition failed — inspect task "
                             f"{dt_short}, TaskUpdate it to superseded "
                             f"and re-call with a new run_key",
                }, echo=echo), None
            if status == "backlog" and not _dispatch_task_queued(dtid):
                # Recovery: the first call's Submit failed (queue full,
                # enqueue error), so the task sits in backlog with no
                # dispatch file and nothing will ever run it. Re-submit it
                # now; a second failure is surfaced as an error again.
                sub = json.loads(Submit(task_id=dt_short, echo=echo, validate=validate))
                sub_status, sub_err = _submit_outcome(dtid, sub)
                if sub_err:
                    reply = {
                        "resumed": True,
                        "run_key": run_key,
                        "run_scope_id": f"S-{run_hex}",
                        "decompose_task_id": dtid,
                        "error": sub_err,
                        "submit_error": sub.get("error") or (
                            "no_dispatch_file" if sub_status == "error"
                            else "unconfirmed_status"),
                    }
                    if sub_status != "error":
                        reply["submit_status"] = sub_status
                    return _jsonld(reply, echo=echo), None
                reply = {
                    "resumed": True,
                    "run_key": run_key,
                    "run_scope_id": f"S-{run_hex}",
                    "decompose_task_id": dtid,
                    "decompose_in_progress": True,
                    "resubmitted": 1,
                    "note": "the decomposition task had not been queued; it "
                            "is queued now — await and re-call",
                }
                if sub.get("warning"):
                    reply["warning"] = _NO_SUPERVISOR_WORDS
                return _jsonld(reply, echo=echo), None
            if status in ("backlog", "active"):
                return _jsonld({
                    "resumed": True,
                    "run_key": run_key,
                    "run_scope_id": f"S-{run_hex}",
                    "decompose_task_id": dtid,
                    "decompose_in_progress": True,
                    "note": "another invocation holds the decompose "
                            "claim — await and re-call",
                }, echo=echo), None
            if status != "done":
                # NOT a terminal success, despite falling past the
                # failed/blocked guard: "superseded" is an abandoned
                # task, and no status edge at all is the absence of
                # evidence rather than evidence of success. Reporting
                # either as a benign SPIRAL-BACK contradicted the
                # first-call path, which answers "Decomposition
                # failed" for exactly these states — so a
                # keyed retry of that advice denied the failure it
                # was retrying.
                return _jsonld({
                    "resumed": True,
                    "run_key": run_key,
                    "run_scope_id": f"S-{run_hex}",
                    "decompose_task_id": dtid,
                    "decompose_status": status,
                    "error": f"decomposition did not succeed — task "
                             f"{dt_short} is "
                             f"{status or 'missing its status'} with "
                             f"no DAG tasks; re-call with a new "
                             f"run_key",
                }, echo=echo), None
            # Decompose reached a terminal success state yet created
            # no DAG tasks — the decomposer may have reported
            # SPIRAL-BACK. Resume with the (empty) real DAG.
            return _jsonld({
                "resumed": True,
                "run_key": run_key,
                "run_scope_id": f"S-{run_hex}",
                "decompose_task_id": dtid,
                "dag_tasks": 0,
                "root_tasks": [],
                "note": "run_key matched an existing run whose "
                        "decomposition finished with no DAG tasks "
                        "(possible SPIRAL-BACK) — inspect the "
                        "decompose task outcome",
            }, echo=echo), None
        # Claim held but the decompose task is not visible yet.
        # Either the other invocation is between claim and task
        # creation (fresh claim — wait), or it DIED there (stale
        # claim, the wedge a crashed winner leaves). Expire the stale one:
        # CAS re-take keyed on the exact old timestamp, so two
        # rescuers racing still elect exactly one winner.
        old_ts = _query_read(
            f"MATCH (s {{id: $sid}}) "
            f"RETURN s.`{MEMORY}run_claimed` AS ts",
            {"sid": run_scope_iri})
        old = str((old_ts or [{}])[0].get("ts") or "")
        stale = False
        if old:
            try:
                from datetime import datetime, timezone
                # Token shape: <iso-ts>#<uuid8>; older claims are bare ts.
                ts_part = old.split("#", 1)[0]
                claimed_at = datetime.fromisoformat(ts_part.replace("Z", "+00:00"))
                age_s = (datetime.now(timezone.utc) - claimed_at).total_seconds()
                stale = age_s > 600  # 10 min: decompose-task creation is seconds
            except ValueError:
                stale = True  # unparseable claim is a dead claim
        if stale:
            retake_token = f"{_now()}#{uuid.uuid4().hex[:8]}"
            retake = _query_write(
                f"MATCH (s {{id: $sid}}) "
                f"WHERE s.`{MEMORY}run_claimed` = $old "
                f"SET s.`{MEMORY}run_claimed` = $ts "
                f"RETURN count(s) AS n",
                {"sid": run_scope_iri, "old": old,
                 "ts": retake_token},
                retry_on_conflict=True)
            retake_won = bool(retake and retake[0].get("n"))
            if not retake_won:
                # Re-prove before believing the loss — the same rule the
                # fresh claim applies: Neptune answers a
                # committed write with an empty result set often enough
                # that n=0 alone is no proof. If the stored claim IS the
                # token this call wrote, the SET committed and the TRUE
                # rescuer is us — believing the loss would answer
                # decompose_in_progress while our own fresh-timestamped
                # token holds the claim for another full TTL window.
                check = _query_read(
                    f"MATCH (s {{id: $sid}}) "
                    f"RETURN s.`{MEMORY}run_claimed` AS ts",
                    {"sid": run_scope_iri})
                if check and str(check[0].get("ts") or "") == retake_token:
                    retake_won = True
            if retake_won:
                # We are the rescuer — the caller falls through to
                # decompose, with the winner's enrichment (a
                # rescued scope must not stay unenriched forever). The
                # retake token becomes THE claim token, returned
                # explicitly: without it a rescuer's failed decompose
                # could never release (guaranteed CAS miss on the
                # original token) and the run_key re-wedged for the
                # whole TTL.
                _run_scope_enrich(run_scope_iri, run_name)
                return None, retake_token
        return _jsonld({
            "resumed": True,
            "run_key": run_key,
            "run_scope_id": f"S-{run_hex}",
            "decompose_in_progress": True,
            "note": "another invocation holds the decompose claim "
                    "— await and re-call",
        }, echo=echo), None
    # The DAG exists — but a non-empty task list is NOT proof the
    # decomposition finished: a
    # decomposer that died mid-write leaves partial tasks, and
    # resuming those as a complete DAG runs a fragment forever.
    # The DECOMPOSE bookkeeping task's status is the completeness
    # signal: non-terminal → still writing; failed/blocked → the
    # partial tasks are a fragment, remediate, never resume. A DAG
    # with no decompose task at all is a legacy run — treated as
    # complete for compatibility.
    if dec_rows:
        dtid = dec_rows[0]["id"]
        st_rows = _query_read(
            f"MATCH (t {{id: $tid}})-[:`{MEMORY_STATUS}`]->(st) "
            f"RETURN st.id AS status", {"tid": dtid})
        dstat = str((st_rows or [{}])[0].get("status")
                    or "").rsplit("status-", 1)[-1]
        if dstat in ("backlog", "active"):
            return _jsonld({
                "resumed": True,
                "run_key": run_key,
                "run_scope_id": f"S-{run_hex}",
                "decompose_task_id": dtid,
                "decompose_in_progress": True,
                "dag_tasks": len(dag_rows),
                "note": "decomposition has not finished — the task "
                        "list is partial; await and re-call",
            }, echo=echo), None
        if dstat in ("failed", "blocked"):
            return _jsonld({
                "resumed": True,
                "run_key": run_key,
                "run_scope_id": f"S-{run_hex}",
                "decompose_task_id": dtid,
                "dag_tasks": len(dag_rows),
                "error": f"decomposition failed after creating "
                         f"{len(dag_rows)} task(s) — the DAG is a "
                         f"fragment, not resumable. Inspect task "
                         f"{dtid.rsplit('/', 1)[-1]}, TaskUpdate it "
                         f"to superseded and re-call with a new "
                         f"run_key",
            }, echo=echo), None
        if dstat == "superseded":
            # Terminal, but the REMEDIATED terminal: this is the
            # state the failed-fragment remediation itself creates,
            # so a re-call with the old key must not resume the
            # quarantined fragment it quarantines (review
            # observation: "partial DAG, re-decompose from scratch":
            # the fresh key is the from-scratch).
            return _jsonld({
                "resumed": True,
                "run_key": run_key,
                "run_scope_id": f"S-{run_hex}",
                "decompose_task_id": dtid,
                "dag_tasks": len(dag_rows),
                "error": "this run's decomposition was superseded — "
                         "its tasks are a quarantined fragment. "
                         "Re-call with a new run_key",
            }, echo=echo), None
    # Complete DAG — return it in the same shape as the fresh path
    # (run_scope_id, dag_tasks, root_tasks [{id, title}]), excluding
    # the DECOMPOSE bookkeeping task from both the count and the
    # roots.
    # The winner may have crashed after the DAG materialized
    # but before its Submit loop finished — tasks then exist
    # yet were never enqueued, and TaskAwait on the returned
    # roots hangs forever. Re-drive the
    # SATISFIED FRONTIER only — backlog tasks whose task-typed
    # deps are all done/superseded — not the whole DAG:
    # the supervisor's frontier expansion submits
    # dependents as deps clear, so submitting unready tasks only
    # floods the queue, and the frontier also covers the crashed
    # -mid-expansion case a roots-only re-drive would miss. On a
    # fresh crash-before-submit resume the frontier IS the roots.
    dag_ids = {r["id"] for r in dag_rows}
    frontier = _query_read(
        f"MATCH (t:`{MEMORY_TASK}`)-[:`{DCTERMS_IS_PART_OF}`]->"
        f"(s {{id: $sid}}) "
        f"WHERE (t)-[:`{MEMORY_STATUS}`]->"
        f"(:`{SKOS_CONCEPT}` {{id: $backlog}}) "
        f"WITH t "
        f"OPTIONAL MATCH (t)-[:`{DCTERMS_REQUIRES}`]->(prereq) "
        f"  WHERE {_task_label_match('prereq')} "
        f"    AND NOT (prereq)-[:`{MEMORY_STATUS}`]->"
        f"(:`{SKOS_CONCEPT}` {{id: $done}}) "
        f"    AND NOT (prereq)-[:`{MEMORY_STATUS}`]->"
        f"(:`{SKOS_CONCEPT}` {{id: $superseded}}) "
        f"WITH t, count(prereq) AS unsatisfied "
        f"WHERE unsatisfied = 0 "
        f"RETURN t.id AS id",
        {"sid": run_scope_iri, "backlog": STATUS_BACKLOG,
         "done": STATUS_DONE,
         "superseded": STATUS_SUPERSEDED}) or []
    resubmitted = 0
    submit_errors = []
    already_terminal = []
    run_warning = None
    for r in frontier:
        if r["id"] not in dag_ids:  # never the DECOMPOSE task
            continue
        try:
            sub = json.loads(Submit(
                task_id=r["id"].rsplit("/", 1)[-1],
                echo=echo, validate=validate))
        except Exception as exc:  # noqa: BLE001 — reported, never raised
            # A task cancelled meanwhile gets an error REPLY from Submit, not a raise; a raise is an
            # enqueue/graph fault, so report it rather than drop the task silently.
            logger.warning("ProcedureRun resume: Submit raised for %s: %s", r["id"], exc)
            submit_errors.append({"task_id": r["id"], "error": _submit_error_words({})})
            continue
        # Only a queued task counts; an error is surfaced. A task that
        # finished meanwhile is reported apart, never as an error.
        sub_status, sub_err = _submit_outcome(r["id"], sub, terminal_ok=True)
        if sub_err:
            submit_errors.append(_submit_error_entry(r["id"], sub_status, sub_err, sub))
        elif sub_status == "already_terminal":
            already_terminal.append(r["id"])
        elif sub_status in _SUBMIT_QUEUED:
            resubmitted += 1
        else:
            # Every status has a branch: one with no error words
            # and no known meaning is a failure, never a silent skip.
            submit_errors.append(_submit_error_entry(
                r["id"], sub_status, _submit_status_words(sub_status, sub), sub))
        if sub.get("warning"):
            run_warning = _NO_SUPERVISOR_WORDS
    root_rows = _query_read(
        f"MATCH (t:`{MEMORY_TASK}`)-[:`{DCTERMS_IS_PART_OF}`]->"
        f"(s {{id: $sid}}) "
        f"WHERE NOT (t)-[:`{DCTERMS_REQUIRES}`]->(:`{MEMORY_TASK}`) "
        f"RETURN t.id AS id, t.`{DCTERMS_TITLE}` AS title",
        {"sid": run_scope_iri}) or []
    reply = {
        "resumed": True,
        "run_key": run_key,
        "run_scope_id": f"S-{run_hex}",
        "dag_tasks": len(dag_rows),
        "resubmitted": resubmitted,
        "root_tasks": [{"id": r["id"], "title": r.get("title", "")}
                       for r in root_rows if r["id"] in dag_ids],
        "note": "run_key matched an existing run — no new DAG was "
                "created; its satisfied frontier was re-submitted "
                "(idempotent), await the roots",
    }
    if submit_errors:
        # Never a top-level "error" on a resume: the
        # run exists and its other tasks may be running; the failures are
        # listed in "submit_errors" and named in "submit_warning".
        reply["submit_warning"] = (f"{len(submit_errors)} task(s) could not be queued: "
                                   f"{submit_errors[0]['error']}")
        reply["submit_errors"] = submit_errors
        # A root listed in submit_errors is also in root_tasks but nothing
        # will run it, so "await the roots" alone would wait forever
        # : say to re-call first.
        reply["note"] = ("run_key matched an existing run — no new DAG was "
                         "created; the tasks in submit_errors were not queued: "
                         "re-call with the same run_key to retry them, then "
                         "await the roots")
    if already_terminal:
        reply["already_terminal"] = already_terminal
    if run_warning:
        reply["warning"] = run_warning
    return _jsonld(reply, echo=echo), None


def _procedure_run_keyed(procedure_id: str, scope_id: str, run_key: str,
                         proc_title: str, echo: bool, validate: bool):
    """The keyed (idempotent) entry of ProcedureRun: derive, claim, or resume.

    Returns ``(reply, ctx)`` — exactly one is non-None:

    * ``reply`` — a terminal JSON-LD string the caller returns as-is.
    * ``ctx`` — ``{"run_scope_iri", "claim_token"}``: this call holds the
      decompose claim (won fresh, or rescued from a stale holder) and the
      caller proceeds to decompose the DAG into that scope. The token is
      passed explicitly so the caller's release is a plain function call,
      not a closure over a mutable variable.
    """
    import unicodedata as _ud
    # NFC-normalize before validating and hashing, mirroring _scope_ensure:
    # the validation admits non-ASCII, so NFD/NFC spellings of one key would
    # otherwise derive two run scopes — breaking the idempotency run_key
    # exists to provide (a review follow-up).
    run_key = _ud.normalize("NFC", str(run_key).strip())
    if not run_key or len(run_key) > 128 or _re.search(r"[`\x00-\x1f\x7f]|\$[{(]", run_key):
        return _jsonld({"error": "run_key must be one safe token, "
                        "at most 128 chars"}, echo=echo), None
    # Deterministic run scope: a re-call with the same key finds this
    # run instead of minting a twin DAG. Both identity inputs are
    # RESOLVED before hashing — the raw procedure_id arrives as PR-x,
    # procedure/PR-x or a full IRI (three spellings, one run), and the
    # target scope joins the hash so the same (procedure, run_key)
    # against a different target is a different run.
    resolved_pid = _resolve_id(procedure_id)
    resolved_target_iri = _resolve_id(scope_id)
    import hashlib as _hl
    # 12 hex = 48 bits: run scopes accumulate one
    # per project per day (~18K/year at 50 projects), crossing the 32-bit
    # form's 1%-collision birthday bound (~9,300 ids) within a year at
    # deployment scale. 48 bits moves the bound to ~2.4M.
    run_hex = _hl.md5(
        f"procedure-run\x1f{resolved_pid}\x1f{resolved_target_iri}"
        f"\x1f{run_key}".encode()).hexdigest()[:12]
    run_scope_iri = _iri("scope", f"S-{run_hex}")
    run_name = f"run:{proc_title[:40]}:{run_key}"
    _query_write(
        f"MERGE (s:`{MEMORY_FEATURE}`:`{MEMORY_SCOPE_TYPE}` {{id: $sid}}) "
        f"ON CREATE SET s.`{RDFS_LABEL}` = $name, "
        f"s.`{DCTERMS_CREATED}` = datetime($ts) RETURN s.id AS id",
        {"sid": run_scope_iri, "name": run_name, "ts": _now()},
        retry_on_conflict=True)
    # Re-prove with a differently shaped query (same rationale as
    # _scope_ensure): Neptune answers a committed MERGE with an empty
    # result set often enough that the RETURN above is no proof. The
    # proof also carries the labels + name: like
    # _scope_ensure's taken-id guard, an md5 collision or a foreign
    # node already holding this id must be REFUSED, not silently
    # adopted as the run — a MERGE on {id} alone would have matched it.
    proof = _query_read(
        f"MATCH (s {{id: $sid}}) "
        f"RETURN count(s) AS n, collect(s.`{RDFS_LABEL}`)[0] AS name",
        {"sid": run_scope_iri})
    if not proof or not proof[0].get("n"):
        return _jsonld({"error": f"run scope MERGE missed for run_key "
                        f"{run_key!r} — re-read and retry"}, echo=echo), None
    held_name = str(proof[0].get("name") or "")
    if held_name and not held_name.startswith("run:"):
        return _jsonld({
            "error": f"the derived run-scope id S-{run_hex} is held by a "
                     f"foreign node ({held_name!r}) — refusing to adopt "
                     f"it as a run. Use a different run_key",
        }, echo=echo), None
    # CAS claim on decomposition: between "probe existing tasks" and
    # "decompose" there is otherwise no claim, so two concurrent
    # same-key calls both see 0 tasks and both decompose. The guarded
    # identity-keyed SET is atomic under MVCC — exactly one caller
    # sees n=1 and decomposes; everyone else resumes.
    #
    # The claim carries its timestamp so it can EXPIRE: a winner that
    # dies after claiming but before creating the DECOMPOSE task would
    # otherwise wedge this run_key forever (every re-call answering
    # decompose_in_progress with no way out). A claim older than the
    # TTL with no decompose task behind it is dead — CAS re-take it.
    # The claim token must be unique PER CALLER: _now() has millisecond
    # resolution, and two racing schedulers can mint the same instant —
    # the read-back disambiguation below would then crown both.
    # A uuid suffix makes the token unforgeable-by-
    # coincidence while keeping the timestamp prefix the TTL parses.
    claim_token = f"{_now()}#{uuid.uuid4().hex[:8]}"
    claim = _query_write(
        f"MATCH (s {{id: $sid}}) "
        f"WHERE s.`{MEMORY}run_claimed` IS NULL "
        f"SET s.`{MEMORY}run_claimed` = $ts "
        f"RETURN count(s) AS n",
        {"sid": run_scope_iri, "ts": claim_token},
        retry_on_conflict=True)
    claim_won = bool(claim and claim[0].get("n"))
    if not claim_won:
        # Re-prove before believing the loss: Neptune answers a
        # committed write with an empty result set often enough that
        # n=0 alone is no proof (the same rule as the MERGE above).
        # If the stored claim IS the timestamp this call wrote, the SET
        # committed and the TRUE winner is us — treating it as a loss
        # would park the run as decompose_in_progress until the TTL.
        check = _query_read(
            f"MATCH (s {{id: $sid}}) "
            f"RETURN s.`{MEMORY}run_claimed` AS ts",
            {"sid": run_scope_iri})
        if check and str(check[0].get("ts") or "") == claim_token:
            claim_won = True
    if claim_won:
        _run_scope_enrich(run_scope_iri, run_name)
        return None, {"run_scope_iri": run_scope_iri,
                      "claim_token": claim_token}
    reply, rescued_token = _resume_keyed_run(
        run_scope_iri, run_key, run_hex, run_name,
        echo=echo, validate=validate)
    if reply is not None:
        return reply, None
    return None, {"run_scope_iri": run_scope_iri,
                  "claim_token": rescued_token}


# How long ProcedureRun blocks on decomposition before answering. Named so
# the in-progress reply can cite it and a test can pin it. NOT a bound on
# the work: a decomposition slower than this keeps running in its worker,
# which is why exceeding it is reported as in-progress, never as failure.
_DECOMPOSE_AWAIT_TIMEOUT = 600


def _decompose_await_timeout() -> int:
    """The decomposition await deadline, env-overridable.

    Read per call rather than at import so the deadline can be lowered
    for a run that must EXERCISE the in-progress branch. With only the
    600s default, that branch is reachable only by a decomposition
    slower than ten minutes — it cannot be provoked, so an end-to-end
    validation of the timeout/failure distinction is left to chance. A
    real run observed 613s and 485s decompositions on the same
    procedure, which is exactly the coin-flip this removes.

    A non-numeric or non-positive value falls back to the default: a
    zero or negative deadline would make TaskAwait answer before the
    worker is even claimed, parking every run as in-progress.
    """
    raw = os.environ.get("NEPTUNE_MEMORY_DECOMPOSE_AWAIT_TIMEOUT", "")
    try:
        override = int(raw)
    except (TypeError, ValueError):
        return _DECOMPOSE_AWAIT_TIMEOUT
    return override if override > 0 else _DECOMPOSE_AWAIT_TIMEOUT


def _decompose_status_now(task_id: str) -> tuple[str, str]:
    """Read a decompose task's CURRENT status and outcome from the graph.

    TaskAwait's answer is a snapshot taken at its deadline, and its poll
    backoff caps at 60s (``_AWAIT_BACKOFF``), so a task that reaches a
    terminal state inside the final sleep is still reported "timeout".
    The graph is the authority on whether the work finished; the await
    result is not. Returns ``("", "")`` when the task has no status edge.
    """
    rows = _query_read(
        f"MATCH (t {{id: $tid}})-[:`{MEMORY_STATUS}`]->(st) "
        f"RETURN st.id AS status, t.`{MEMORY_OUTCOME}` AS outcome",
        {"tid": task_id}) or []
    if not rows:
        return "", ""
    status = str(rows[0].get("status") or "").rsplit("status-", 1)[-1]
    return status, str(rows[0].get("outcome") or "")


def _decompose_in_progress_note(task_id: str, run_scope_id: str,
                                run_key: Optional[str]) -> str:
    """Remediation for a decomposition still running past the await.

    Spelled out because the WRONG remediation — superseding the task and
    re-decomposing — discards a DAG that is still being written, and the
    reply this note rides on used to be an "error" that invited exactly
    that. Only a keyed run can be resumed by re-calling ProcedureRun; a
    keyless run has no resume entry, so it is told to await the task and
    read the DAG from the run scope instead.
    """
    short = task_id.rsplit("/", 1)[-1]
    head = (f"decomposition did not finish within "
            f"{_decompose_await_timeout()}s and is still running — it has "
            f"NOT failed. ")
    tail = ("Do NOT supersede the decompose task or re-decompose: that "
            "discards a DAG that may be materializing.")
    if run_key is not None:
        return (f"{head}Re-call ProcedureRun with the SAME run_key "
                f"('{run_key}') to resume once it is done, or "
                f"TaskAwait('{short}') for longer. {tail}")
    return (f"{head}TaskAwait('{short}') until it reaches a terminal "
            f"state, then read the DAG from run scope {run_scope_id} and "
            f"Submit its tasks. Pass a run_key to make a run resumable by "
            f"re-calling ProcedureRun. {tail}")


def _decompose_blocked_note(task_id: str, run_key: Optional[str]) -> str:
    """Remediation for a decompose task the worker plane marked blocked.

    Blocked is the resumable state, so the remediation is to unblock, not
    to supersede: superseding discards any DAG tasks the decomposer already
    wrote into the run scope, and a new run_key orphans them.
    """
    short = task_id.rsplit("/", 1)[-1]
    resume = (f"then re-call ProcedureRun with the SAME run_key ('{run_key}') "
              f"to resume" if run_key is not None else
              f"then TaskAwait('{short}') and read the DAG from the run scope")
    return (f"decompose task {short} is BLOCKED, not failed — a crashed or "
            f"retry-exhausted worker leaves it blocked so it can be resumed. "
            f"Read its outcome, fix the cause, TaskUpdate('{short}', "
            f"status='backlog') and Submit('{short}'), {resume}. Supersede "
            f"and re-decompose only if the outcome shows the decomposition "
            f"itself is wrong.")


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def ProcedureRun(
    procedure_id: str,
    scope_id: str,
    inputs: Optional[str | dict] = None,
    run_key: Optional[str] = None,
    echo: bool = False, validate: bool = True,
) -> str:
    """Run a procedure: decompose into task DAG, submit all tasks, return root.

    This is the top-level "execute a procedure" tool. It:
    1. Decomposes the procedure into a task DAG (work + gate tasks)
    2. Awaits decomposition to complete (DAG materialized)
    3. Finds all root tasks in the DAG (no unsatisfied dependencies)
    4. Submits all tasks in the DAG for execution
    5. Returns the DAG root task IDs for the caller to await

    The run scope is created under __execution/{YYYY-MM} (not under the
    target scope) and linked back via memory:contextScope for constraint
    and decision inheritance. scope_walk="up" follows this edge, so
    ConstraintList, GraphSearch, and TaskGet automatically resolve the
    governance scope chain.

    run_key makes the call idempotent: the run scope derives
    deterministically from (resolved procedure, resolved target scope,
    run_key), so a re-call — a retried cron, a crash-restarted scheduler —
    finds the existing run and resumes it instead of decomposing a second
    DAG: it verifies the DECOMPOSE bookkeeping task reached terminal
    success (a partial DAG from a mid-write failure is remediated, never
    resumed), re-submits only the satisfied frontier (backlog tasks whose
    deps are all done — a repeat Submit only queues a newer generation), and returns the roots for
    TaskAwait; the supervisor's frontier expansion drives dependents. A
    CAS claim on the run scope guarantees exactly one concurrent caller
    decomposes; losers resume, and while the winner's DAG has not
    materialized yet the resume reply carries "decompose_in_progress":
    true (await and re-call). A failed decomposition is reported with
    remediation (supersede the decompose task, re-call with a new
    run_key). Scheduled runs SHOULD pass a run_key (e.g. the date:
    "daily-2026-09-23"). Without run_key every call is a fresh run
    (previous behavior).

    A decomposition that outlives this call's await is NOT reported as a
    failure: the status is re-read from the graph (TaskAwait's verdict is
    a deadline snapshot and its backoff caps at 60s) and a task still in
    backlog/active answers "decompose_in_progress": true with a resume
    note, holding the claim so no concurrent caller builds a second DAG.
    A blocked task (crashed or retry-exhausted worker) is resumable and
    answers "decompose_blocked": true with unblock-and-resume advice,
    also holding the claim. Only a failed/superseded/statusless task answers
    "Decomposition failed" — whose remediation discards the DAG and must
    never be reached by a run that is merely slow.

    Submit failures are reported, never counted: a task
    counts as submitted only when its dispatch file exists or it has
    already left backlog. If the DECOMPOSE task cannot be queued the reply
    is an "error" with "submit_error", "decompose_task_id" and
    "run_scope_id", and the run claim is kept so a keyed re-call
    re-submits that task. DAG tasks that could not be queued are listed in
    "submit_errors" and "submit_warning" names how many; a top-level
    "error" is set only when no DAG task of a new run was queued (the call
    started nothing), never when other tasks were queued and never on a
    resume of a keyed run. DAG tasks that had already finished
    are listed in "already_terminal", not as errors; a Submit that raised is
    listed in "submit_errors" too, and so is a Submit that answered any
    status other than submitted/already_submitted (e.g. "timeout"), with
    that status in "submit_status". A backfill v2 run whose
    running worker-supervisor is too old to run backfill tasks is refused
    before any task is written ("cause": "worker-too-old"), and such a
    task's Submit is listed with "submit_error": "worker_too_old".
    "warning" carries the
    no-worker-supervisor notice. A tiered procedure whose S3 body cannot
    be read fails with an "error" naming the key before any task is
    written; the abstract is never decomposed.

    Use ProcedureGet(procedure_id, signature_only=True) to discover
    required parameters before calling this tool.

    Well-known global parameters (available to every procedure):
        scope_id: Scope for created tasks — always passed to the worker
        constraints: Auto-loaded from scope via ConstraintList(scope_id)
        decisions: Auto-loaded from scope via GraphSearch(types=["Decision"])

    Args:
        procedure_id: Procedure to run (e.g. PR-0000f006)
        scope_id: Target scope for created tasks
        inputs: JSON object (str or dict) mapping parameter names to values/entity IDs.
            Validated against the procedure's declared Parameters: section.
            Use ProcedureGet(procedure_id, signature_only=True) to discover
            required parameters before calling this tool.
        run_key: Idempotency key for this run (deterministic run scope;
            re-call resumes instead of double-running)
        echo: If false, omit echo from response
        validate: If false, skip validation
    """
    # Step 1: Create a run scope (child of target scope) to isolate this DAG
    # CONSTRAINT: Run scopes created by ProcedureRun MUST be either
    # (a) marked as ephemeral with a TTL for automated cleanup, or
    # (b) transitioned to a terminal status upon procedure completion so they
    # can be identified for archival. Without lifecycle management, run scopes
    # accumulate unbounded over time.
    # TODO: Implement run-scope cleanup/archival mechanism per this constraint.
    proc_title = ""
    try:
        proc_info = json.loads(ProcedureGet(procedure_id=procedure_id, include_body=False,
                                            echo=echo, validate=validate))
        proc_title = proc_info.get("title", procedure_id)
    except Exception:
        proc_title = procedure_id

    if run_key is not None:
        reply, keyed = _procedure_run_keyed(
            procedure_id, scope_id, run_key, proc_title,
            echo=echo, validate=validate)
        if reply is not None:
            return reply
        run_scope_iri = keyed["run_scope_iri"]
        # Explicit binding, not closure-over-mutable state (rev-5
        # review): the token is fixed here — a rescued claim already
        # arrived as the rescuer's own token from _procedure_run_keyed,
        # so there is no late reassignment for a closure to observe.
        _release_claim = functools.partial(
            _run_claim_release, run_scope_iri, keyed["claim_token"])
        run_scope_result = {"id": run_scope_iri}
    else:
        def _release_claim():  # keyless run: no claim exists to release
            pass

        run_scope_result = json.loads(ScopeCreate(
            name=f"run:{proc_title[:40]}:{_now()[:19]}",
            kind="feature",
            echo=echo, validate=validate,
        ))
        if "error" in run_scope_result or not run_scope_result.get("id"):
            return _jsonld({
                "error": "Failed to create run scope",
                "detail": run_scope_result,
            }, echo=echo)
    run_scope_id = run_scope_result["id"].split("/")[-1] if "/" in run_scope_result.get("id", "") else run_scope_result.get("id", "")

    # Nest under __execution/{YYYY-MM} partition (not the target scope)
    year_month = _now()[:7]  # "2026-08"
    partition_id = _ensure_execution_partition(year_month, echo=echo, validate=validate)
    child_result = json.loads(ScopeAddChild(parent=partition_id, child=run_scope_id, echo=echo, validate=validate))
    if "error" in child_result:
        # Best-effort cleanup: mark the orphaned run scope so it's identifiable
        try:
            _query_write(f"MATCH (s {{id: $sid}}) SET s.`{MEMORY}orphaned` = true",
                   {"sid": run_scope_result["id"]})
        except Exception:
            pass
        _release_claim()
        return _jsonld({
            "error": "Failed to nest run scope under __execution partition",
            "detail": child_result,
        }, echo=echo)

    # Link run scope to target scope via memory:contextScope (context inheritance)
    target_scope_iri = _resolve_id(scope_id)
    _store_edge(run_scope_result["id"], MEMORY_CONTEXT_SCOPE, target_scope_iri,
                validate=validate, merge=True)

    # Step 2: Decompose into the run scope
    decompose_result = json.loads(_decompose(
        procedure_id=procedure_id,
        scope_id=run_scope_id,
        context_scope_id=scope_id,  # Feature scope for constraint/decision loading
        inputs=inputs,
        echo=echo,
        validate=validate,
    ))

    if "error" in decompose_result:
        if decompose_result.get("submit_error"):
            # The DECOMPOSE task exists (backlog) but could not be queued.
            # Keep the claim: a keyed re-call resumes and re-submits that task
            # instead of decomposing a twin (_resume_keyed_run);
            # _run_claim_release is only for a failure BEFORE the task exists.
            decompose_result["decompose_task_id"] = decompose_result.pop("task_id", None)
            decompose_result["run_scope_id"] = run_scope_id
            return _jsonld(decompose_result, echo=echo)
        # No DECOMPOSE task was created (validation failed before storage) —
        # release the claim or the run_key parks as decompose_in_progress
        # for the whole TTL while masking this hard error.
        _release_claim()
        return _jsonld(decompose_result, echo=echo)

    decompose_task_id = decompose_result["task_id"]
    # The no-supervisor warning reaches the caller on every reply below.
    run_warning = decompose_result.get("warning")

    def _with_warning(d: dict) -> dict:
        if run_warning:
            d["warning"] = run_warning
        return d

    # Step 3: Await decomposition completion
    await_result = json.loads(TaskAwait(
        task_id=decompose_task_id,
        mode="self",
        timeout=_decompose_await_timeout(),
        echo=echo,
        validate=validate,
    ))

    # Check if decompose succeeded
    await_status = await_result.get("status", "")
    await_outcome = await_result.get("outcome", "")
    if await_status != "done":
        # An await TIMEOUT is not a decomposition FAILURE, and conflating
        # them is destructive: the remediations are opposite. A timed-out
        # run is resumed (its worker still owns the task and the DAG may
        # be materializing); a failed one is superseded and re-decomposed.
        # Answering "Decomposition failed" for both made a caller abandon
        # a healthy 20-task DAG that completed 13s past the deadline, fall
        # back to single-session execution, and exhaust its context —
        # while the real DAG sat orphaned in backlog (f-BUG-12).
        #
        # TaskAwait's verdict is a snapshot at its deadline and its poll
        # backoff caps at 60s, so re-read the graph — the authority on
        # whether the work finished — and answer with the same vocabulary
        # _resume_keyed_run already uses for this exact distinction.
        status_now, outcome_now = _decompose_status_now(decompose_task_id)
        if status_now == "done":
            # Completed inside the final sleep. Fall through to Step 4,
            # which reads the DAG from the graph rather than from await.
            await_status, await_outcome = "done", outcome_now
        elif status_now in ("backlog", "active"):
            # Still running. Hold the claim: releasing it would let a
            # concurrent re-call become the decompose winner and build a
            # SECOND DAG, which is what the claim exists to prevent. The
            # keyed-resume path answers this same reply on re-call.
            return _jsonld(_with_warning({
                "decompose_task_id": decompose_task_id,
                "run_scope_id": run_scope_id,
                "decompose_status": status_now,
                "decompose_in_progress": True,
                "note": _decompose_in_progress_note(
                    decompose_task_id, run_scope_id, run_key),
            }), echo=echo)
        elif status_now == "blocked":
            # Blocked is NOT failed: the supervisor and worker-loop mark a
            # crashed or retry-exhausted worker's task blocked precisely so
            # it stays resumable (TaskUpdate backlog + Submit re-runs only
            # that task). Telling the caller to supersede and re-decompose
            # discards whatever DAG it already wrote — the BUG-12 remediation
            # mistake by another route. Hold the claim for the same reason
            # as the in-progress branch.
            return _jsonld(_with_warning({
                "decompose_task_id": decompose_task_id,
                "run_scope_id": run_scope_id,
                "decompose_status": status_now,
                "decompose_blocked": True,
                "outcome": outcome_now or await_outcome,
                "note": _decompose_blocked_note(decompose_task_id, run_key),
            }), echo=echo)
        else:
            return _jsonld(_with_warning({
                "error": "Decomposition failed",
                "decompose_task_id": decompose_task_id,
                "run_scope_id": run_scope_id,
                "decompose_status": status_now or await_status,
                "outcome": outcome_now or await_outcome,
                "remediation": "TaskUpdate the decompose task to "
                               "superseded and re-call with a new run_key",
            }), echo=echo)

    # Step 4: Find all tasks in the run scope (ONLY this run's tasks)
    run_scope_iri = _resolve_id(run_scope_id)
    dag_tasks = _query_read(
        f"MATCH (t:`{MEMORY_TASK}`)-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
        f"WHERE t.id <> $dtid "
        f"RETURN t.id AS id, t.`{DCTERMS_TITLE}` AS title",
        {"sid": run_scope_iri, "dtid": decompose_task_id})

    if not dag_tasks:
        return _jsonld(_with_warning({
            "error": "No tasks created by decomposition",
            "decompose_task_id": decompose_task_id,
            "run_scope_id": run_scope_id,
            "message": "Decomposer may have reported SPIRAL-BACK. Check task outcome.",
            "outcome": await_outcome,
        }), echo=echo)

    # Step 5: Submit all DAG tasks (frontier expansion handles ordering)
    # Tasks live in run_scope under __execution namespace.
    # Callers find tasks via the returned run_scope_id, not via
    # scope_walk="down" from the target scope.
    task_ids = [r["id"] for r in dag_tasks]
    submitted = []
    submit_errors = []
    already_terminal = []
    for tid in task_ids:
        try:
            sub_result = json.loads(Submit(task_id=tid, echo=echo, validate=validate))
        except Exception as exc:  # noqa: BLE001 — reported, never raised
            # Dependencies are checked at Claim, not Submit, so a raise here
            # is an enqueue/graph fault: the task was not queued. Report it
            # instead of dropping it from the reply, or a caller would await
            # a root nothing runs.
            logger.warning("ProcedureRun: Submit raised for %s: %s", tid, exc)
            submit_errors.append({"task_id": tid, "error": _submit_error_words({})})
            continue
        # Count a task as submitted only when its dispatch file exists; an
        # error reply is surfaced, never counted. A DAG task the decomposer
        # (or a fast worker) already finished is not a queue failure.
        sub_status, sub_err = _submit_outcome(tid, sub_result, terminal_ok=True)
        if sub_err:
            submit_errors.append(_submit_error_entry(tid, sub_status, sub_err, sub_result))
        elif sub_status == "already_terminal":
            already_terminal.append(tid)
        elif sub_status in _SUBMIT_QUEUED:
            submitted.append({"task_id": tid, "status": sub_status})
        else:
            # Every status has a branch: one with no error words
            # and no known meaning is a failure, never a silent skip.
            submit_errors.append(_submit_error_entry(
                tid, sub_status, _submit_status_words(sub_status, sub_result), sub_result))
        if sub_result.get("warning") and not run_warning:
            run_warning = _NO_SUPERVISOR_WORDS

    # Step 6: Find root tasks (no depends_on edges to other DAG tasks)
    root_tasks = _query_read(
        f"MATCH (t:`{MEMORY_TASK}`)-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
        f"WHERE t.id <> $dtid "
        f"AND NOT (t)-[:`{DCTERMS_REQUIRES}`]->(:`{MEMORY_TASK}`) "
        f"RETURN t.id AS id, t.`{DCTERMS_TITLE}` AS title",
        {"sid": run_scope_iri, "dtid": decompose_task_id})

    # CX Relevance: bump executionCount on the procedure (best-effort)
    try:
        proc_iri = _resolve_id(procedure_id)
        _query_write(
            f"MATCH (p {{id: $pid}}) "
            f"SET p.`{MEMORY_EXECUTION_COUNT}` = coalesce(p.`{MEMORY_EXECUTION_COUNT}`, 0) + 1",
            {"pid": proc_iri})
    except Exception:
        pass  # best-effort, never block ProcedureRun

    final = {
        "procedure_id": _resolve_id(procedure_id),
        "decompose_task_id": decompose_task_id,
        "run_scope_id": run_scope_id,
        "dag_tasks": len(task_ids),
        "submitted": len(submitted),
        "root_tasks": [{"id": r["id"], "title": r.get("title", "")} for r in root_tasks],
        "message": f"Procedure running. {len(task_ids)} tasks in run scope {run_scope_id}. "
                   f"Await root task(s) with TaskAwait(task_id, mode='all').",
    }
    if submit_errors:
        words = (f"{len(submit_errors)} of {len(task_ids)} tasks could not be "
                 f"queued: {submit_errors[0]['error']}")
        # A top-level "error" says this call started nothing: only when no DAG task was
        # queued. A run with queued tasks is live, so its per-task failures
        # are "submit_errors" plus "submit_warning", never an "error" that a
        # caller would read as a dead run.
        if submitted:
            final["submit_warning"] = words
        else:
            final["error"] = words
        final["submit_errors"] = submit_errors
        # A root in submit_errors is also in root_tasks but nothing will run
        # it, so "await the roots" alone would wait forever (same as _resume_keyed_run's note): say how to retry first.
        retry = ("re-call ProcedureRun with the same run_key to retry them"
                 if run_key is not None else
                 "re-submit each with Submit(task_id)")
        final["message"] = (f"Procedure running. {len(task_ids)} tasks in run scope "
                            f"{run_scope_id}; the tasks in submit_errors were not "
                            f"queued: {retry}, then await root task(s) with "
                            f"TaskAwait(task_id, mode='all').")
    if already_terminal:
        final["already_terminal"] = already_terminal
    return _jsonld(_with_warning(final), echo=echo)


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
@_with_current_version
def ResourceCreate(
    source: Optional[str] = None,
    copy_to_s3: bool = False,
    content_body: Optional[str] = None,
    format: Optional[str] = None,
    title: Optional[str] = None,
    summary: Optional[str] = None,
    types: Optional[list[str]] = None,
    tags: Optional[list[str]] = None,
    scope_id: Optional[str] = None,
                    echo: bool = False, validate: bool = True,
    # Deprecated — use 'source' instead.  Kept for backward compat.
    uri: Optional[str] = None,
) -> str:
    """Register a resource (file, doc, URL) for discovery.

    Text content (content_body or text/* with copy_to_s3) is embedded for
    vector search. PDFs (application/pdf) with copy_to_s3 get automatic
    text extraction via Bedrock and are also embedded. Other binary formats
    are stored but not embedded.

    Args:
        source: Resource location (file://, https://, s3://) — stored as dcterms:source
        copy_to_s3: If true, fetch content at source URI and upload to our S3 bucket
            (dcterms:source becomes the S3 URI)
        content_body: Inline text content (uploaded to S3, dcterms:source = S3 URI)
        format: IANA media type (e.g. text/markdown, application/pdf)
        title: Human-readable title (defaults to source basename)
        summary: Description of the resource
        types: Additional type IRIs (resolved via @context). The primary
               type memory:Resource is always included. Examples:
               ["memory:DesignDoc"], ["myonto:Runbook"]
        tags: Tag labels to classify
        scope_id: Project scope
        uri: (Deprecated — use source) Backward-compatible alias for source
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    # Backward compat: old 'uri' param maps to 'source'
    if uri and not source:
        source = uri

    if not source and not content_body:
        raise GraphError("Must provide source or content_body")
    if source and content_body:
        raise GraphError("Provide source or content_body, not both")
    if copy_to_s3 and not source:
        raise GraphError("copy_to_s3 requires source")

    # Determine title
    t = title
    if not t:
        if source:
            t = source.rsplit("/", 1)[-1]
        else:
            t = "untitled"

    # Build resource node
    type_list = [MEMORY_RESOURCE] + [_expand_term(t2, _JSONLD_CONTEXT) for t2 in (types or [])]
    doc = {"@type": type_list,
           "title": t,
           "creator": os.environ.get("NEPTUNE_MEMORY_AGENT_NAME", "kiro-cli")}
    if summary:
        doc["description"] = summary

    # Handle content
    s3_uri = None
    ct = None
    redact_warnings = []
    if copy_to_s3:
        ct = format or "application/octet-stream"
        # Strip query string from filename to prevent tokens/keys leaking into S3 key
        import urllib.parse as _up
        parsed_path = _up.urlparse(source).path
        filename = parsed_path.rsplit("/", 1)[-1] if "/" in parsed_path else "content"
        rid = _resource_id()
        try:
            if source.startswith("file://"):
                import urllib.parse
                local_path = os.path.realpath(
                    urllib.parse.unquote(urllib.parse.urlparse(source).path))
                if not os.path.isfile(local_path):
                    raise ValueError("Not a regular file")
                file_size = os.path.getsize(local_path)
                if file_size > _MAX_FETCH_BYTES:
                    raise ValueError(
                        f"File size {file_size} exceeds {_MAX_FETCH_BYTES} byte limit")
                s3_uri = _upload_resource_from_file(
                    local_path, rid, content_type=ct, filename=filename)
            elif source.startswith("s3://"):
                parts = source[5:].split("/", 1)
                if len(parts) < 2 or not parts[1]:
                    raise ValueError("s3:// URI must include a key path")
                s3_uri = _upload_resource_from_s3(
                    parts[0], parts[1], rid, content_type=ct, filename=filename)
            elif source.startswith("https://"):
                # HTTPS: download then upload (can't stream across)
                raw = _fetch_content(source)
                s3_uri = _upload_resource_to_s3(
                    raw, rid, content_type=ct, filename=filename)
            elif source.startswith("http://"):
                raise ValueError("http:// not supported — use https://")
            else:
                raise ValueError(f"Unsupported URI scheme: {source}")
        except ValueError as e:
            raise GraphError(f"Failed to fetch content: {e}") from e
        except GraphError:
            raise
        except Exception:
            raise GraphError("Failed to upload content to S3")
        doc["@id"] = rid
        doc["source"] = s3_uri
    elif content_body:
        # Redact secrets from inline text (agent-generated, may contain accidental leaks)
        content_body, redact_warnings = _redact_secrets(content_body)
        rid = _resource_id()
        ct = format or "text/plain"
        raw = content_body.encode("utf-8", errors="replace")
        if len(raw) > _MAX_CONTENT_BODY_BYTES:
            raise GraphError(f"content_body exceeds {_MAX_CONTENT_BODY_BYTES // (1024*1024)} MB limit")
        filename = (t if t != "untitled" else "content") + _ext_for_type(ct)
        try:
            s3_uri = _upload_resource_to_s3(raw, rid, content_type=ct, filename=filename)
        except Exception:
            raise GraphError("Failed to upload content to S3")
        doc["@id"] = rid
        doc["source"] = s3_uri
    else:
        # Bookmark — source is the content location
        doc["source"] = source

    if scope_id:
        doc["dcterms:isPartOf"] = scope_id
    if format:
        doc["format"] = format

    # Write graph node — compensate S3 on failure
    # Suppress auto-embed when content embedding will override immediately
    skip_embed = bool(content_body or (copy_to_s3 and ct and (ct.startswith("text/") or ct == "application/pdf")))
    try:
        result = _store_jsonld(doc, validate=validate, embed=not skip_embed)
    except Exception:
        if s3_uri:
            try:
                parts = s3_uri[5:].split("/", 1)
                from neptune_memory.graph import _timed_s3
                with _timed_s3():
                    _s3_client().delete_object(Bucket=parts[0], Key=parts[1])
            except Exception:
                pass  # best-effort cleanup
        raise
    _set_status(result["id"], "active")

    # Single embedding call → graph vector + S3Vectors (one Bedrock invocation)
    # Best-effort: resource is durable after graph write; embedding failure
    # means it won't appear in vector search until re-embedded.
    embed_failed = False
    embed_summary = summary or t
    try:
        if content_body:
            _embed_resource(result["id"], content_body, s3_uri, embed_summary)
        elif copy_to_s3 and ct and ct.startswith("text/"):
            if source.startswith("https://"):
                embed_text = raw.decode("utf-8", errors="replace")[:S3V_EMBED_LENGTH]
            else:
                prefix = _read_prefix(s3_uri, S3V_EMBED_LENGTH * 4)
                embed_text = prefix.decode("utf-8", errors="replace")[:S3V_EMBED_LENGTH] if prefix else ""
            if embed_text:
                _embed_resource(result["id"], embed_text, s3_uri, embed_summary)
        elif copy_to_s3 and ct == "application/pdf":
            embed_text = _extract_pdf_text(s3_uri)
            if embed_text:
                _embed_resource(result["id"], embed_text, s3_uri, embed_summary)
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning("ResourceCreate embedding failed for %s: %s", result["id"], e)
        embed_failed = _embed_failure_fields(e)

    resolved = _resolve_tags(tags or [], result["id"])
    result["tags_resolved"] = resolved
    result["source"] = doc["source"]
    if redact_warnings:
        result["redacted"] = redact_warnings
    if embed_failed:
        result.update(embed_failed)
        result["warning"] += " — resource exists but won't appear in vector search"
    return _jsonld(result, echo=echo)


#: Labels of engine bookkeeping a ``ResourceUpdate(references=...)`` edge must
#: not point at: the tool adds edges and never
#: removes one, so a link to these would stay for good. Backfill pass, stamp
#: and record Resources carry no label of their own (only tags), so they are
#: not refused here; the backfill links unit concepts only.
_REFERENCE_INTERNAL_LABELS = frozenset({
    MEMORY_INTERACTION, MEMORY_SESSION, MEMORY_TOOL_ACTION, MEMORY_GRAPH_VERSION,
    MEMORY_PROC_VER, MEMORY_RESOURCE_VER, MEMORY_CONSTRAINT_VER, MEMORY_DECISION_VER,
})


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def ResourceUpdate(
    resource_id: str,
    expected_version: int,
    content_body: Optional[str] = None,
    source: Optional[str] = None,
    copy_to_s3: bool = False,
    format: Optional[str] = None,
    title: Optional[str] = None,
    summary: Optional[str] = None,
    tags: Optional[list[str]] = None,
    status: Optional[str] = None,
    source_episode: Optional[str] = None,
    references: Optional[list[str]] = None,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Update a resource — creates a new version if content is provided.

    Three modes:
    1. Version-creating: content_body or source+copy_to_s3 → new ResourceVersion
    2. Metadata-only: title/summary/tags/status/format → updates concept node
    3. Bookmark URL: source (no copy_to_s3) on unversioned resource → in-place

    Args:
        resource_id: The stable resource ID (R-xxx or full IRI)
        content_body: Inline text content (creates new version, uploaded to S3)
        source: URI for content (file://, https://, s3://) or new bookmark URL
        copy_to_s3: If true, fetch source and upload (creates new version)
        format: IANA media type. With content: applies to version. Alone: metadata update.
        title: Updated title (concept node)
        summary: Updated summary/description (concept node)
        tags: Updated tags (replaces all). Empty list clears all. Omit to leave unchanged.
        status: New status, active|deprecated; any other value is rejected.
            Status is an EDGE, not a property; an absent edge means active.
            Setting status is a metadata write. A CONTENT update requires the
            entity to be active or to have no status edge (absent is promoted
            to active on the first version); content updates on a
            deprecated entity are rejected with a clear reason — set
            status='active' first.
        source_episode: Episode ID for prov:wasDerivedFrom edge (only with content)
        references: IDs of existing nodes this resource cites or points to:
            one dcterms:references edge to each.
            Additive: this tool never removes a references edge, so a wrong
            one stays until removed by other means. A metadata write: no new
            version, inside the expected_version check with this call's
            Interaction. Not with content, source or tags. Every target must
            exist and must not be engine bookkeeping (an Interaction,
            Session, ToolAction or version node); edges already there are
            skipped, so a call whose targets are all linked already writes
            nothing (and returns no ``modified``). The response lists
            ``references_added``.
        expected_version: REQUIRED (no blind writes). The entity's
            current version number — read it from current_version in
            ResourceGet or the previous *Update response;
            0 = not yet versioned. A mismatch fails with version_conflict and
            nothing is written. Missing, negative or non-integer values are
            rejected.
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation

    Returns:
        Always ``current_version`` (int): the value to pass as expected_version
        on the next update.
        On a version-creating update: ``id``, ``version_id`` (plus tool-
        specific fields). On a metadata-only update (no content change, no
        new version): ``{id, modified}``; ``modified`` is left out when the
        call wrote nothing (every reference already there). If the post-swap vector upsert fails the version
        is still created and ``warning: "embedding_failed"`` is returned (or
        ``"embedding_failed: credentials"`` plus ``credential_hint`` when the
        credential refresh/retry also failed) — the entity will not appear in
        vector search until re-embedded.
    """
    rid = _resolve_id(resource_id)
    ts = _now()

    # ── Validation ──────────────────────────────────────────────────
    _require_expected_version(expected_version, "ResourceUpdate")
    if source_episode and not (content_body or (source and copy_to_s3)):
        raise GraphError("source_episode is only valid when creating a new version")
    if source_episode and not _query_read(
            f"MATCH (e:`{MEMORY_EPISODE}` {{id: $eid}}) RETURN e.id AS id",
            {"eid": _resolve_id(source_episode)}):
        # Fail before the S3 upload; the engine re-checks.
        raise GraphError(f"source_episode not found: {source_episode}")
    if copy_to_s3 and not source:
        raise GraphError("copy_to_s3 requires source")
    if content_body and source:
        raise GraphError("Provide content_body or source, not both")
    if not any([content_body, source, title, summary, status, format]) and tags is None \
            and references is None:
        raise GraphError("At least one parameter must be provided")
    if status is not None and _resolve_status(status) not in RESOURCE_STATES:
        # Domain-restricted like Constraint/Decision.
        raise GraphError(
            f"Invalid resource status '{status}'. Allowed: active, deprecated.")
    if content_body is not None and not content_body.strip():
        raise GraphError("content_body cannot be empty or whitespace-only")
    ref_ids: list = []
    if references is not None:
        if not isinstance(references, list) or not all(
                isinstance(r, str) and r.strip() for r in references):
            raise GraphError("references must be a list of node IDs")
        if content_body or source:
            raise GraphError("references is a metadata update: send it without content "
                             "or source")
        if tags is not None:
            # The tag phase zero-rows when a tag concept is gone, and every
            # later phase of the batch with it: refs sent with tags could be
            # skipped silently and then reported as a removed target.
            raise GraphError("references is sent without tags: update tags in a "
                             "separate call")

    # Check resource exists
    rows = _query_read(
        f"MATCH (r:`{MEMORY_RESOURCE}` {{id: $rid}}) "
        f"OPTIONAL MATCH (r)-[:`{MEMORY_STATUS}`]->(st) "
        f"OPTIONAL MATCH (r)-[lv:`{IANA_LATEST_VER}`]->(v) "
        f"RETURN r.id AS id, st.id AS status_iri, "
        f"v.id AS latest_vid, v.`{MEMORY_SEQ}` AS latest_seq",
        {"rid": rid})
    if not rows or not rows[0].get("id"):
        raise GraphError(f"Resource not found: {resource_id}")

    if references is not None:
        # After the existence read, so an unknown resource_id is reported as
        # such first.
        ref_ids = list(dict.fromkeys(_resolve_id(r) for r in references))
        if rid in ref_ids:
            raise GraphError("a resource cannot reference itself")
        if len(ref_ids) > _MAX_REFERENCES:
            raise GraphError(f"at most {_MAX_REFERENCES} references per call")
        found = {r["id"]: r.get("labels") or [] for r in _query_read(
            "UNWIND $ids AS i MATCH (n {id: i}) RETURN n.id AS id, labels(n) AS labels",
            {"ids": ref_ids}) or []}
        missing = [r for r in ref_ids if r not in found]
        if missing:
            # Fail before any write, as source_episode does.
            raise GraphError(f"Reference target not found: {missing[0]}")
        internal = [r for r in ref_ids if set(found[r]) & _REFERENCE_INTERNAL_LABELS]
        if internal:
            # An edge cannot be removed through this tool: never let one
            # point at engine bookkeeping.
            raise GraphError(f"Reference target is engine-internal (an Interaction, "
                             f"Session, ToolAction or version node): {internal[0]}")
        have = {r["id"] for r in _query_read(
            f"MATCH (r {{id: $rid}})-[:`{DCTERMS_REFERENCES}`]->(t) WHERE t.id IN $ids "
            f"RETURN t.id AS id", {"rid": rid, "ids": ref_ids}) or []}
        ref_ids = [r for r in ref_ids if r not in have]

    # Status identity is the concept IRI, not its label.
    r_status_iri = rows[0].get("status_iri")
    has_latest = rows[0].get("latest_vid") is not None
    latest_vid = rows[0].get("latest_vid")
    latest_seq = rows[0].get("latest_seq") or 0

    # Caller-side CAS (expected_version is mandatory).
    # Single version reader: seq, else /v/N, else 1 for any existing
    # latest-version node — a versioned resource is never routed to the
    # first-version path.
    current_ver = _version_number(latest_vid, latest_seq)
    latest_seq = current_ver
    if current_ver != expected_version:
        raise GraphError(
            f"version_conflict: expected v/{expected_version} "
            f"but current is v/{current_ver}")

    # Deprecated check
    if r_status_iri == STATUS_DEPRECATED and (content_body or (source and copy_to_s3)):
        raise GraphError("Cannot add content to a deprecated resource. "
                         "Set status='active' first (ResourceUpdate(status='active', expected_version=<current_version>)), then update content.")

    # Bookmark URL on versioned resource is an error
    if source and not copy_to_s3 and not content_body and has_latest:
        raise GraphError("Use source + copy_to_s3 to create a new version, or use "
                         "title/summary for metadata updates. Bookmark URL updates "
                         "are only valid for unversioned resources.")

    # ── Mode 1/2: Version-creating update ───────────────────────────
    iid = _new_interaction_id()  # node is created in the engine's write txn (Atomic Interaction)
    new_vid = None
    prev_vid = None
    s3_uri = None
    redact_warnings = []
    embed_failed = False
    tag_resolved_info = []  # populated by whichever path resolves tags
    meta_written = False  # set when the metadata engine write is sent

    if content_body or (source and copy_to_s3):
        # Determine format
        ct = format or ("text/plain" if content_body else "application/octet-stream")

        # Determine version number and check for S3-backed promotion
        if not has_latest:
            # Check if resource already has S3 content (S3-backed promotion)
            r_source = _query_read(f"MATCH (r {{id: $rid}}) RETURN r.`{DCTERMS_SOURCE}` AS src, "
                                   f"r.`{DCTERMS_FORMAT}` AS fmt, r.`{DCTERMS_CREATOR}` AS creator, "
                                   f"r.`{DCTERMS_CREATED}` AS created",
                                   {"rid": rid})
            existing_source = r_source[0].get("src") if r_source else None
            is_s3_backed = existing_source and existing_source.startswith("s3://")
            next_seq = 2 if is_s3_backed else 1
        else:
            is_s3_backed = False
            next_seq = latest_seq + 1
            r_source = None  # not needed for normal swap

        new_vid = f"{rid}/v/{next_seq}"

        # Prepare content
        if content_body:
            content_body, redact_warnings = _redact_secrets(content_body)
            raw = content_body.encode("utf-8", errors="replace")
            if len(raw) > _MAX_CONTENT_BODY_BYTES:
                raise GraphError(f"content_body exceeds {_MAX_CONTENT_BODY_BYTES // (1024*1024)} MB limit")
            filename = "content" + _ext_for_type(ct)
            # S3-backed promotion uploads to v/2 in the promo section;
            # uploading here to v/1 is wasted (v/1 gets old content).
            if not is_s3_backed:
                s3_uri = _upload_resource_to_s3(raw, new_vid, content_type=ct, filename=filename, writer=iid)
        else:
            # copy_to_s3 path
            import urllib.parse as _up
            parsed_path = _up.urlparse(source).path
            filename = parsed_path.rsplit("/", 1)[-1] if "/" in parsed_path else "content"
            if source.startswith("file://"):
                import urllib.parse
                local_path = os.path.realpath(
                    urllib.parse.unquote(urllib.parse.urlparse(source).path))
                if not os.path.isfile(local_path):
                    raise GraphError("Not a regular file")
                file_size = os.path.getsize(local_path)
                if file_size > _MAX_FETCH_BYTES:
                    raise GraphError(f"File size {file_size} exceeds {_MAX_FETCH_BYTES} byte limit")
                if ct.startswith("text/"):
                    with open(local_path, "rb") as _f:
                        raw = _f.read()
                    text = raw.decode("utf-8", errors="replace")
                    text, redact_warnings = _redact_secrets(text)
                    raw = text.encode("utf-8", errors="replace")
                    s3_uri = _upload_resource_to_s3(raw, new_vid, content_type=ct, filename=filename, writer=iid)
                else:
                    s3_uri = _upload_resource_from_file(local_path, new_vid, content_type=ct, filename=filename, writer=iid)
            elif source.startswith("s3://"):
                parts = source[5:].split("/", 1)
                if len(parts) < 2 or not parts[1]:
                    raise GraphError("s3:// URI must include a key path")
                if ct.startswith("text/"):
                    raw = _fetch_content(source)
                    text = raw.decode("utf-8", errors="replace")
                    text, redact_warnings = _redact_secrets(text)
                    raw = text.encode("utf-8", errors="replace")
                    s3_uri = _upload_resource_to_s3(raw, new_vid, content_type=ct, filename=filename, writer=iid)
                else:
                    s3_uri = _upload_resource_from_s3(parts[0], parts[1], new_vid, content_type=ct, filename=filename, writer=iid)
            elif source.startswith("https://"):
                raw = _fetch_content(source)
                # Infer format from Content-Type if not specified
                if not format:
                    ct = "application/octet-stream"  # _fetch_content doesn't return headers
                if ct.startswith("text/"):
                    text = raw.decode("utf-8", errors="replace")
                    text, redact_warnings = _redact_secrets(text)
                    raw = text.encode("utf-8", errors="replace")
                s3_uri = _upload_resource_to_s3(raw, new_vid, content_type=ct, filename=filename, writer=iid)
            else:
                raise GraphError(f"Unsupported URI scheme: {source}")

        # ── Graph write: delegate to shared versioned entity engine ──
        # S3 uploads are done; now do the atomic version swap.
        agent_name = os.environ.get("NEPTUNE_MEMORY_AGENT_NAME", "kiro-cli")
        ep_id = _resolve_id(source_episode) if source_episode else None

        # Version node properties (same for all paths)
        version_props = {
            DCTERMS_SOURCE: s3_uri,
            DCTERMS_FORMAT: ct,
            DCTERMS_CREATOR: agent_name,
            f"{DCTERMS}created": ts,
            MEMORY_VALID_FROM: ts,
            MEMORY_SEQ: next_seq,
        }
        datetime_keys = {f"{DCTERMS}created", MEMORY_VALID_FROM}

        # Concept node properties: sync source/format (Resource-specific)
        concept_props = {
            DCTERMS_SOURCE: s3_uri,
            DCTERMS_FORMAT: ct,
        }
        if title:
            concept_props[DCTERMS_TITLE] = title
        if summary:
            concept_props[DCTERMS_DESC] = summary

        # Pre-resolve tag concepts (find-or-create) for atomic replacement
        tag_iris = None
        if tags is not None:
            tag_iris, tag_resolved_info = _resolve_tag_concepts(tags)

        if is_s3_backed:
            # ── S3-backed promotion: ONE engine transaction ──────────
            # The existing S3 content becomes v/1 and the new content v/2 in
            # a single transaction — the engine's snapshot-first path
            # (TLA SnapshotMode in both models), exactly as
            # Constraint/DecisionUpdate do. A lost race writes nothing and
            # reports version_conflict honestly (the former
            # two-call promotion could commit v/1 and then report a conflict).
            promo_src = r_source[0].get("src") if r_source else None
            promo_fmt = r_source[0].get("fmt") if r_source else None
            promo_creator = r_source[0].get("creator") or agent_name
            # handle NULL source/format on concept node
            # (promo_src is guaranteed to be s3:// here — is_s3_backed
            # is only True when existing_source.startswith("s3://"))
            if not promo_fmt:
                # NULL-source fallback, edge case 3: NULL format — recover
                promo_fmt = "application/octet-stream"
            # v/1's created/validFrom come from the concept's dcterms:created
            # (set by the engine's snapshot MERGE), so only content props here.
            snapshot = {
                DCTERMS_SOURCE: promo_src,
                DCTERMS_FORMAT: promo_fmt,
                DCTERMS_CREATOR: promo_creator,
            }
            new_vid = f"{rid}/v/2"
            next_seq = 2
            prev_vid = f"{rid}/v/1"   # the preserved original (response field)
            if content_body:
                s3_uri = _upload_resource_to_s3(raw, new_vid, content_type=ct, filename=filename, writer=iid)
            version_props[DCTERMS_SOURCE] = s3_uri
            version_props[MEMORY_SEQ] = 2
            concept_props[DCTERMS_SOURCE] = s3_uri
            try:
                swap_result = _version_swap(VersionSwapRequest(
                    entity_id=rid,
                    expected_version=0,
                    version_node_id=None,
                    new_version_id=new_vid,
                    new_seq=2,
                    version_label=MEMORY_RESOURCE_VER,
                    properties=version_props,
                    datetime_keys=datetime_keys,
                    concept_properties=concept_props,
                    snapshot_properties=snapshot,
                    interaction_id=iid,
                    interaction_summary="ResourceUpdate",
                    source_episode=ep_id,
                    new_status=status,
                    tags=tag_iris,
                ))
            except VersionConflict:
                raise GraphError(
                    "version_conflict: ResourceUpdate first version failed: resource already "
                    "versioned (concurrent update?)")
            except VersionedEntityError as e:
                raise GraphError(
                    f"version_conflict: ResourceUpdate first version failed: {e}")

        elif not has_latest:
            # ── Non-S3 first version: engine first_version path ──────
            try:
                swap_result = _version_swap(VersionSwapRequest(
                    entity_id=rid,
                    expected_version=0,
                    version_node_id=None,
                    new_version_id=new_vid,
                    new_seq=1,
                    version_label=MEMORY_RESOURCE_VER,
                    properties=version_props,
                    datetime_keys=datetime_keys,
                    concept_properties=concept_props,
                    interaction_id=iid,
                    interaction_summary="ResourceUpdate",
                    source_episode=ep_id,
                    new_status=status,
                    tags=tag_iris,
                ))
            except VersionConflict:
                raise GraphError(
                    "version_conflict: ResourceUpdate first version failed: resource already "
                    "has a version (concurrent update?)")
            except VersionedEntityError as e:
                raise GraphError(
                    f"version_conflict: ResourceUpdate first version failed: {e}")

        else:
            # ── Normal swap: engine normal path ──────────────────────
            try:
                swap_result = _version_swap(VersionSwapRequest(
                    entity_id=rid,
                    expected_version=latest_seq,
                    version_node_id=latest_vid,
                    new_version_id=new_vid,
                    new_seq=next_seq,
                    version_label=MEMORY_RESOURCE_VER,
                    properties=version_props,
                    datetime_keys=datetime_keys,
                    concept_properties=concept_props,
                    interaction_id=iid,
                    interaction_summary="ResourceUpdate",
                    source_episode=ep_id,
                    new_status=status,
                    tags=tag_iris,
                ))
                prev_vid = latest_vid
            except VersionConflict as e:
                raise GraphError(
                    f"version_conflict: ResourceUpdate version swap failed: expected prev {latest_vid} "
                    f"not found (concurrent update?)")
            except VersionedEntityError as e:
                raise GraphError(
                    f"version_conflict: ResourceUpdate version swap failed: {e}")

        # Post-swap: vector embedding (idempotent upsert, separate API)
        embed_summary = summary or title or ""
        try:
            if content_body:
                _embed_resource(rid, content_body, s3_uri, embed_summary)
            elif s3_uri:
                prefix = _read_prefix(s3_uri, 4096)
                embed_text = prefix.decode("utf-8", errors="replace")[:4096] if prefix else ""
                if embed_text:
                    _embed_resource(rid, embed_text, s3_uri, embed_summary)
        except Exception as _emb_e:
            embed_failed = _embed_failure_fields(_emb_e)

    # ── Mode 3: Bookmark URL update (unversioned only) ──────────────
    elif source and not copy_to_s3:
        # Guarded against concurrent promotion
        bookmark_result = _query_write(
            f"MATCH (r {{id: $rid}}) "
            f"WHERE NOT (r)-[:`{IANA_LATEST_VER}`]->() "
            f"SET r.`{DCTERMS_SOURCE}` = $src, r.`{DCTERMS_MODIFIED}` = datetime($ts) "
            f"RETURN r.id AS updated",
            {"rid": rid, "src": source, "ts": ts})
        if not bookmark_result:
            raise GraphError("Use source + copy_to_s3 to create a new version, or use "
                             "title/summary for metadata updates. Bookmark URL updates "
                             "are only valid for unversioned resources.")

    # ── Metadata-only updates (concept node) ────────────────────────
    # Skip if version was just created (concept props already in engine batch).
    # References whose edges all exist already add nothing: no write at all.
    if not new_vid and any([title, summary, status, tags is not None, ref_ids,
                            format and not (content_body or (source and copy_to_s3))]):
        # Delegate metadata update to shared engine (expected_version mandatory per)
        concept_props = {}
        if title:
            concept_props[DCTERMS_TITLE] = title
        if summary:
            concept_props[DCTERMS_DESC] = summary

        version_props = None
        if format and not (content_body or (source and copy_to_s3)):
            concept_props[DCTERMS_FORMAT] = format
            version_props = {DCTERMS_FORMAT: format}

        meta_tag_iris = None
        if tags is not None:
            meta_tag_iris, tag_resolved_info = _resolve_tag_concepts(tags)

        # expected_version == current_ver (checked above), so the engine's
        # branch selection matches the version_node_id we pass.
        meta_written = True
        try:
            _metadata_update(MetadataUpdateRequest(
                entity_id=rid,
                expected_version=expected_version,
                version_node_id=latest_vid,
                concept_properties=concept_props or None,
                new_status=status,
                tags=meta_tag_iris,
                version_properties=version_props,
                references=ref_ids or None,
                interaction_id=iid,
                interaction_summary="ResourceUpdate",
            ))
        except VersionConflict:
            raise GraphError(
                f"version_conflict: concurrent update detected during "
                f"metadata-only resource write")
        except VersionedEntityError as e:
            raise GraphError(str(e))

    # Tags (replace semantics: None=no-op, []=clear, [x]=replace)
    resolved = tag_resolved_info  # populated by whichever path resolved tags

    # Re-embed if title/summary changed (metadata-only)
    if (title or summary) and not new_vid:
        try:
            _embed_node(rid, f"{title or ''} {summary or ''}")
        except Exception as _emb_e:
            embed_failed = _embed_failure_fields(_emb_e)

    # ── Response ────────────────────────────────────────────────────
    if new_vid:
        result = {"id": rid, "version_id": new_vid, "current_version": _vnum(new_vid)}
        if prev_vid:
            result["prev_version_id"] = prev_vid
        if s3_uri:
            result["source"] = s3_uri
        if resolved:
            result["tags_resolved"] = resolved
        if redact_warnings:
            result["redacted"] = redact_warnings
        if embed_failed:
            result.update(embed_failed)
        return _jsonld(result, echo=echo)
    else:
        result = {"id": rid, "modified": ts, "current_version": expected_version}
        if references is not None and not meta_written:
            # Nothing was written: no fresh modified time to report.
            del result["modified"]
        if references is not None:
            if ref_ids:
                # Read the new edges back: a target removed between the
                # existence read and the write is reported, not claimed.
                got = {r["id"] for r in _query_read(
                    f"MATCH (r {{id: $rid}})-[:`{DCTERMS_REFERENCES}`]->(t) "
                    f"WHERE t.id IN $ids RETURN t.id AS id",
                    {"rid": rid, "ids": ref_ids}) or []}
                result["references_added"] = [r for r in ref_ids if r in got]
                lost = [r for r in ref_ids if r not in got]
                if lost:
                    result["references_missing"] = lost
            else:
                result["references_added"] = []
        if resolved:
            result["tags_resolved"] = resolved
        if embed_failed:
            result.update(embed_failed)
        return _jsonld(result, echo=echo)


def _fetch_version_body(s3_source: str, target_dict: dict, key: str = "body"):
    """Fetch S3 content body and add to target dict. Best-effort."""
    parts = s3_source[5:].split("/", 1)
    bucket = parts[0]
    expected = os.environ.get("NEPTUNE_MEMORY_S3_BUCKET") or \
        f"neptune-memory-{os.environ.get('NEPTUNE_GRAPH_ID', '')}"
    if bucket == expected and len(parts) == 2 and parts[1]:
        try:
            from neptune_memory.graph import _timed_s3
            with _timed_s3():
                obj = _s3_client().get_object(Bucket=bucket, Key=parts[1])
                body_stream = obj["Body"]
                try:
                    target_dict[key] = body_stream.read().decode("utf-8")
                finally:
                    body_stream.close()
        except Exception:
            target_dict["content_error"] = "Failed to retrieve content from S3"


@mcp.tool()
@_telemetry
@_handle_graph_errors
def ResourceGet(
    resource_id: str,
    version: Optional[int] = None,
    include_content: bool = False,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Retrieve a resource's metadata and optionally its content.

    Includes ``current_version`` (int, 0 = unversioned): pass it as
    ResourceUpdate's expected_version.

    Returns title, source URI, format, summary, status, tags, scope,
    and timestamps. ``status`` is the short name (absent edge = ``active``);
    ``scope`` is the containing scope IRI (dcterms:isPartOf). If include_content=True and the source is in the
    graph's own S3 bucket, fetches and returns the content body.

    Args:
        resource_id: Resource ID (e.g. R-abc123, resource/R-abc123, or full IRI)
        version: Specific version number to retrieve (default: latest)
        include_content: If true, fetch content from S3 (only for resources stored in our bucket)
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    rid = _resolve_id(resource_id)

    # Fetch resource node + status + tags + scope + latest version
    rows = _query_read(
        f"MATCH (r:`{MEMORY_RESOURCE}` {{id: $rid}}) "
        f"OPTIONAL MATCH (r)-[:`{MEMORY_STATUS}`]->(st) "
        f"OPTIONAL MATCH (r)-[:`{DCTERMS_SUBJECT}`]->(tag:`{SKOS_CONCEPT}`) "
        f"OPTIONAL MATCH (r)-[:`{DCTERMS_IS_PART_OF}`]->(scope) "
        f"OPTIONAL MATCH (r)-[:`{IANA_LATEST_VER}`]->(latest_v) "
        f"RETURN r.`{DCTERMS_TITLE}` AS title, "
        f"r.`{DCTERMS_SOURCE}` AS source, "
        f"r.`{DCTERMS_FORMAT}` AS format, "
        f"r.`{DCTERMS_DESC}` AS description, "
        f"r.`{DCTERMS_CREATED}` AS created, "
        f"r.`{DCTERMS_MODIFIED}` AS modified, "
        f"r.`{DCTERMS_CREATOR}` AS creator, "
        f"st.id AS status, "
        f"collect(DISTINCT tag.`{SKOS_PREF_LABEL}`) AS tags, "
        f"collect(DISTINCT scope.id) AS scope_ids, "
        f"latest_v.id AS latest_vid",
        {"rid": rid})

    if not rows:
        raise GraphError(f"Resource not found: {resource_id}")

    r = rows[0]
    result = {"id": rid}
    if r.get("title"):       result["title"] = r["title"]
    # Same status rule as ProcedureGet: IRI-derived short name,
    # absent edge = active.
    _st = _status_short(r.get("status"))
    result["status"] = "active" if _st == "none" else _st
    if r.get("description"): result["description"] = r["description"]
    if r.get("created"):     result["created"] = r["created"]
    if r.get("modified"):    result["modified"] = r["modified"]
    if r.get("creator"):     result["creator"] = r["creator"]
    scopes = [s for s in (r.get("scope_ids") or []) if s]
    if scopes: result["scope"] = scopes[0] if len(scopes) == 1 else scopes
    tags_list = [t for t in (r.get("tags") or []) if t]
    if tags_list: result["tags"] = tags_list

    has_latest = r.get("latest_vid") is not None

    if version is not None:
        # Request specific version
        if version < 1:
            raise GraphError("version must be a positive integer")
        vid = f"{rid}/v/{version}"
        ver_rows = _query_read(
            f"MATCH (v:`{MEMORY_RESOURCE_VER}` {{id: $vid}}) "
            f"RETURN v.`{DCTERMS_SOURCE}` AS source, v.`{DCTERMS_FORMAT}` AS format, "
            f"v.`{DCTERMS_CREATOR}` AS creator, v.`{DCTERMS_CREATED}` AS created, "
            f"v.`{MEMORY_SEQ}` AS seq, v.`{MEMORY_VALID_FROM}` AS validFrom, "
            f"v.`{MEMORY_VALID_UNTIL}` AS validUntil",
            {"vid": vid})
        if not ver_rows:
            raise GraphError(f"Version {version} not found for {resource_id}. "
                             "Resource may not be versioned — use ResourceUpdate "
                             "to create the first version.")
        vr = ver_rows[0]
        ver_obj = {"id": vid, "seq": vr.get("seq"), "source": vr.get("source"),
                   "format": vr.get("format"), "creator": vr.get("creator"),
                   "created": vr.get("created"), "validFrom": vr.get("validFrom")}
        if vr.get("validUntil"):
            ver_obj["validUntil"] = vr["validUntil"]
        if include_content and vr.get("source") and vr["source"].startswith("s3://"):
            _fetch_version_body(vr["source"], ver_obj)
        result["version"] = ver_obj
        cnt_rows = _query_read(f"MATCH (v)-[:`{IANA_VER_HISTORY}`]->(r {{id: $rid}}) RETURN count(v) AS cnt", {"rid": rid})
        result["version_count"] = cnt_rows[0]["cnt"] if cnt_rows else 0

    elif has_latest:
        # Return latest version info
        latest_vid = r["latest_vid"]
        ver_rows = _query_read(
            f"MATCH (v {{id: $vid}}) "
            f"RETURN v.`{DCTERMS_SOURCE}` AS source, v.`{DCTERMS_FORMAT}` AS format, "
            f"v.`{DCTERMS_CREATOR}` AS creator, v.`{DCTERMS_CREATED}` AS created, "
            f"v.`{MEMORY_SEQ}` AS seq, v.`{MEMORY_VALID_FROM}` AS validFrom",
            {"vid": latest_vid})
        if ver_rows:
            vr = ver_rows[0]
            ver_obj = {"id": latest_vid, "seq": vr.get("seq"), "source": vr.get("source"),
                       "format": vr.get("format"), "creator": vr.get("creator"),
                       "created": vr.get("created"), "validFrom": vr.get("validFrom")}
            if include_content and vr.get("source") and vr["source"].startswith("s3://"):
                _fetch_version_body(vr["source"], ver_obj)
            result["version"] = ver_obj
        else:
            result["version"] = None
        cnt_rows = _query_read(f"MATCH (v)-[:`{IANA_VER_HISTORY}`]->(r {{id: $rid}}) RETURN count(v) AS cnt", {"rid": rid})
        result["version_count"] = cnt_rows[0]["cnt"] if cnt_rows else 0

    else:
        # Unversioned — return source/format directly from concept node
        if r.get("source"):  result["source"] = r["source"]
        if r.get("format"):  result["format"] = r["format"]
        result["version"] = None
        result["version_count"] = 0
        if include_content and r.get("source"):
            source_uri = r["source"]
            if source_uri.startswith("s3://"):
                _fetch_version_body(source_uri, result, key="content")

    # CX Relevance: bump fetchCount only when content was actually retrieved.
    # Skips when fetch failed, resource has no S3 source, or
    # source is a non-S3 bookmark that was never read.
    # result["version"] may be None (key present, value None) —
    # result.get("version", {}) returns None not {} in that case.
    _ver = result.get("version") or {}
    if include_content and ("content" in result or _ver.get("body")):
        try:
            _query_write(
                f"MATCH (r {{id: $rid}}) "
                f"SET r.`{MEMORY_FETCH_COUNT}` = coalesce(r.`{MEMORY_FETCH_COUNT}`, 0) + 1",
                {"rid": rid})
        except Exception:
            pass  # best-effort, never block ResourceGet

    # the value to pass back as expected_version (0 = unversioned).
    _annotate_current_version([result])
    return _jsonld(result, echo=echo)


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def SteeringRuleCreate(
    trigger: str,
    action: str,
    scope_id: str,
    title: Optional[str] = None,
    echo: bool = False, validate: bool = True,
) -> str:
    """Create a self-steering rule.

    Steering rules inject situational guidance into agent context when the
    user's prompt semantically matches the trigger text. The result is a
    Resource tagged 'steering', editable via ResourceUpdate.

    Args:
        trigger: What the user might say that should activate this rule.
            Include near-synonyms and phrasings (e.g., "read the CR,
            look at the code review, check the diff").
        action: Guidance injected when the rule fires. Keep to 1-3 sentences.
            Reference a Procedure or Resource ID for detailed instructions.
        scope_id: Scope where the rule applies. Rules in a parent scope
            fire for all agents in child scopes.
        title: Human-readable name shown in listings. Defaults to a
            truncation of the trigger text.
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    if not trigger or not trigger.strip():
        raise GraphError("trigger must be non-empty")
    if not action or not action.strip():
        raise GraphError("action must be non-empty")
    if not scope_id or not scope_id.strip():
        raise GraphError("scope_id is required")

    if not title:
        title = trigger[:50].strip()
        if len(trigger) > 50:
            title += "…"

    return ResourceCreate(
        title=title,
        content_body=trigger,
        summary=action,
        tags=["steering"],
        scope_id=scope_id,
        echo=echo,
        validate=validate,
    )


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def AnnotationCreate(
    target_id: str,
    rating: int,
    comment: Optional[str] = None,
    context: Optional[str] = None,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Annotate any entity with a rating and optional comment.

    Works on any entity by ID — procedures, resources, decisions, episodes, etc.
    Ratings feed into GraphSearch filtering.

    Args:
        target_id: ID of the entity to annotate
        rating: 1-5 utility rating
        comment: Free text comment
        context: What situation this rating applies to
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    target_id = _resolve_id(target_id) if target_id else target_id
    iid = _next_interaction("AnnotationCreate")
    aid = _annotation_id()
    ts = _now()
    rating = max(1, min(5, rating))

    props = {"id": "$aid", f"`{SCHEMA_RATING}`": "$rating", f"`{SCHEMA_BEST_RATING}`": "5",
             f"`{DCTERMS_CREATOR}`": "$agent", f"`{DCTERMS_CREATED}`": "datetime($ts)"}
    params = {"aid": aid, "rating": rating, "agent": os.environ.get("NEPTUNE_MEMORY_AGENT_NAME", "kiro-cli"), "ts": ts}
    if comment: props[f"`{OA_BODY_VALUE}`"] = "$comment"; params["comment"] = comment
    if context: props[f"`{MEMORY_CONTEXT}`"] = "$ctx"; params["ctx"] = context

    prop_str = ", ".join(f"{k}: {v}" for k, v in props.items())
    _query_write(f"CREATE (a:`{OA_ANNOTATION}` {{{prop_str}}})", params)
    _store_edge(aid, OA_HAS_TARGET, target_id, validate=validate)
    _store_edge(aid, PROV_GENERATED_BY, iid, validate=False)

    # Compute new average rating for target
    avg_rows = _query_read(
        f"MATCH (a:`{OA_ANNOTATION}`)-[:`{OA_HAS_TARGET}`]->(t {{id: $tid}}) "
        f"RETURN avg(a.`{SCHEMA_RATING}`) AS avg, count(a) AS cnt", {"tid": target_id})
    avg = round(avg_rows[0]["avg"], 2) if avg_rows and avg_rows[0]["avg"] else rating

    return _jsonld({"id": aid, "new_avg_rating": avg}, echo=echo)


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def SteeringFeedback(
    target_id: str,
    signal: str,
    reason: Optional[str] = None,
    echo: bool = False,
) -> str:
    """Report whether a steering injection was useful.

    Call when a steering rule, cross-scope connection, expert
    reflection, or other injected information changed your
    approach, was already known, was irrelevant, or was wrong.

    Args:
        target_id: The entity that was surfaced — steering rule
            Resource, cross-scope Issue, MCA steering Resource,
            or any entity referenced by the injection.
        signal: One of:
            "aha"   — changed my trajectory or reminded me of
                      something I was losing track of
            "known" — relevant but I was already aware of it
            "noise" — irrelevant to current work
            "wrong" — actively misleading or incorrect
        reason: Why the injection was useful (aha) or incorrect
            (wrong). Required for aha and wrong. Optional for
            known and noise.
        echo: If false, omit echo (graph operations) from response
    """
    VALID_SIGNALS = {"aha", "known", "noise", "wrong"}
    REASON_REQUIRED = {"aha", "wrong"}

    signal = signal.lower().strip()
    if signal not in VALID_SIGNALS:
        return json.dumps({
            "error": "invalid_signal",
            "message": f"signal must be one of: {', '.join(sorted(VALID_SIGNALS))}"
        })

    if signal in REASON_REQUIRED and not (reason and reason.strip()):
        return json.dumps({
            "error": "reason_required",
            "message": f"reason is required for signal '{signal}'"
        })

    target_id = _resolve_id(target_id)

    # Pre-validate target existence BEFORE creating any nodes.
    # If target is missing, fail early — no orphaned annotation.
    target_check = _query_read(
        f"MATCH (t {{id: $tid}}) RETURN t.id AS id", {"tid": target_id})
    if not target_check:
        return json.dumps({
            "error": "not_found",
            "message": f"Target entity not found: {target_id}"
        })

    # Create annotation (no rating — signal carried by SKOS tag)

    # Pre-validate: look up SKOS concept BEFORE creating any nodes/edges.
    # If the concept is missing (bootstrap not run), fail early with no
    # orphaned annotation.
    # Constrain to children of memory:steering-feedback
    # so a concept with same prefLabel in another facet can't bind here.
    tag_label = f"steering-{signal}"
    steering_parent = f"{MEMORY}steering-feedback"
    tag_rows = _query_read(
        f"MATCH (p {{id: $pid}})-[:`{SKOS_NARROWER}`]->"
        f"(c:`{SKOS_CONCEPT}` {{`{SKOS_PREF_LABEL}`: $tag}}) "
        f"RETURN c.id AS cid",
        {"pid": steering_parent, "tag": tag_label})
    if not tag_rows:
        return json.dumps({
            "error": "tag_not_found",
            "message": f"SKOS concept '{tag_label}' not found — run bootstrap"
        })
    tag_cid = tag_rows[0]["cid"]

    # All pre-validation passed — allocate IDs and create nodes.
    iid = _next_interaction("SteeringFeedback")
    aid = _annotation_id()
    ts = _now()

    props = {
        "id": "$aid",
        f"`{DCTERMS_CREATOR}`": "$agent",
        f"`{DCTERMS_CREATED}`": "datetime($ts)",
    }
    params = {
        "aid": aid,
        "agent": os.environ.get("NEPTUNE_MEMORY_AGENT_NAME", "kiro-cli"),
        "ts": ts,
    }
    if reason:
        reason = reason.strip()
    if reason:
        reason, _ = _redact_secrets(reason)
        props[f"`{OA_BODY_VALUE}`"] = "$reason"
        params["reason"] = reason

    prop_str = ", ".join(f"{k}: {v}" for k, v in props.items())

    # Atomic batch: create annotation + all edges in one transaction.
    # Statement 1 folds target + concept MATCH into CREATE so the
    # annotation is only created when edges can be formed.
    from neptune_memory.graph import CypherBatch
    batch = CypherBatch()

    # Statement 1: MATCH target + concept, CREATE annotation + edges
    batch.add(
        f"MATCH (t {{id: $tid}}), (c {{id: $cid}}) "
        f"CREATE (a:`{OA_ANNOTATION}` {{{prop_str}}}) "
        f"MERGE (a)-[:`{OA_HAS_TARGET}`]->(t) "
        f"MERGE (a)-[:`{DCTERMS_SUBJECT}`]->(c)",
        {**params, "tid": target_id, "cid": tag_cid})

    # Statement 2: wasGeneratedBy edge (Interaction created by _next_interaction)
    batch.add(
        f"MATCH (a {{id: $aid}}), (i {{id: $iid}}) "
        f"MERGE (a)-[:`{PROV_GENERATED_BY}`]->(i)",
        {"aid": aid, "iid": iid})

    batch.execute(retry_on_conflict=True)

    # Verify annotation was actually created (MATCH in
    # Statement 1 yields no rows if target/concept deleted between
    # pre-check and execute — batch silently creates nothing)
    verify = _query_read(
        f"MATCH (a {{id: $aid}}) RETURN a.id AS id", {"aid": aid})
    if not verify:
        return json.dumps({
            "error": "create_failed",
            "message": "Annotation was not created — target or concept "
                       "may have been deleted during execution"
        })

    return _jsonld({
        "id": aid,
        "signal": signal,
        "signal_concept": tag_cid,
        "target": target_id,
    }, echo=echo, extra_context={
        "signal": MEMORY_SIGNAL,
        "signal_concept": {"@id": DCTERMS_SUBJECT, "@type": "@id"},
        "target": {"@id": OA_HAS_TARGET, "@type": "@id"},
    })


def _caller_scope_iri() -> Optional[str]:
    """The caller's scope IRI, or None. Worker: NEPTUNE_MEMORY_SCOPE_ID;
    interactive agent: its run dir's neptune-memory-state/scope-id file (the
    hooks read the same pair). An id that is not a scope node is dropped."""
    try:
        scope_env = _run_scope_id()  # the same trust rule
    except Exception:  # noqa: BLE001 — no scope rather than a failed filing
        scope_env = None
    if not scope_env:
        return None
    try:
        cand = _resolve_id(scope_env)
        if _query_read(
                "MATCH (s {id: $s}) WHERE any(l IN labels(s) WHERE l IN $labels) "
                "RETURN s.id AS id",
                {"s": cand, "labels": list(SCOPE_KIND_LABELS.values())}):
            return cand
    except Exception:  # noqa: BLE001 — a bad scope id is dropped, not fatal
        pass
    return None


_MEACULPA_RCA_PROC = "MeaCulpaRCAProc.md"


def _ensure_mca_scope() -> Optional[str]:
    """Ensure the /__MCA system scope exists (ScopeCreate(ensure=True), a
    MERGE on its deterministic id). Returns its full IRI, or None on failure."""
    try:
        r = json.loads(_scope_ensure(MCA_SCOPE_NAME, MCA_SCOPE_KIND,
                                     _SCOPE_LABELS[MCA_SCOPE_KIND], None, echo=False))
    except Exception:  # noqa: BLE001 — the filing must not depend on it
        return None
    if "error" in r or not r.get("id"):
        return None
    return _resolve_id(r["id"])


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def MeaCulpa(
    severity: str,
    what_went_wrong: str,
    episodes: Optional[list[dict]] = None,
    echo: bool = False, validate: bool = True,
) -> str:
    """Record a fault in your own behaviour (MCA self-report).

    Systematic data about how agents fail, so recurring failures can be
    found and prevented, worked around or compensated for. A filing is not
    a bug report and not an escalation: a defect in a tool or system is
    still filed as a Bug or Issue.

    File when your behaviour departed from what you knew or should have
    checked (guessing, forgetting, drifting, not verifying), at any
    severity. Do not file expected outcomes: a failing test on work in
    progress, ordinary exploration, an outage, a question the user
    answered. File at the next pause, not mid-fix. File a repeated
    identical slip once. Filing does not escalate: if a person should
    know, escalate yourself, right after filing.

    Severity (S1 is the most severe; a rough first rating, re-rated by the
    root-cause analysis):
        S1 Critical       customer or production impact, a significant
                          security exposure, or permanent loss of data or
                          work; no workaround
        S2 High           serious damage to shared state or others' work (a
                          bad graph write, a defect pushed to a shared
                          branch) that needs a human to repair
        S3 Medium         limited impact on others: another agent or a
                          human redid work, or a short delay
        S4 Low            only your own effort was wasted, and you fully
                          reversed it
        S5 Informational  no impact: a near miss caught before any effect

    The filing is one graph write (memory:MeaCulpa, graph only). A
    root-cause analysis task is then queued in /__MCA with Submit(); if
    queueing fails the filing stays and rca_queued is false.

    Args:
        severity: S1 | S2 | S3 | S4 | S5 (required)
        what_went_wrong: In your own words: what happened and what you
            should have done (required). Secrets are redacted.
        episodes: Earlier episodes the fault spans (optional), each
            {"id": "E-xxxxxxxx", "summary": "..."}. The summary is required:
            your own short account of that episode, redacted. A local
            episode stays local: only its id and your summary are recorded.
            With no graph-stored episode cited, the filing targets your
            current Session (a filing about this turn cites none).
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    # ── Validation: nothing is written on any failure here ────────────
    sev = (severity or "").strip().upper()
    m = _re.fullmatch(r"(S[1-5])(?:\s+([A-Z]+))?", sev)
    if m and m.group(2):
        full = next(l for l in MEACULPA_SCHEMES[FACET_MEACULPA_SEVERITY]
                    if l.startswith(m.group(1)))
        if full.upper() != f"{m.group(1)} {m.group(2)}":
            m = None
    if not m:
        return json.dumps({"error": "invalid_severity",
                           "message": "severity must be one of S1, S2, S3, S4, S5"})
    sev = m.group(1)
    if not what_went_wrong or not what_went_wrong.strip():
        return json.dumps({"error": "empty_what_went_wrong",
                           "message": "what_went_wrong is required"})
    body, redact_warnings = _redact_secrets(what_went_wrong.strip())

    sev_label = next(l for l in MEACULPA_SCHEMES[FACET_MEACULPA_SEVERITY]
                     if l.startswith(sev))
    sev_cid = meaculpa_concept_iri(FACET_MEACULPA_SEVERITY, sev_label)
    if not _query_read(
            f"MATCH (c:`{SKOS_CONCEPT}` {{id: $cid}})-[:`{SKOS_IN_SCHEME}`]->"
            f"(s {{id: $sid}}) RETURN c.id AS id",
            {"cid": sev_cid, "sid": FACET_MEACULPA_SEVERITY}):
        return json.dumps({"error": "severity_concept_missing",
                           "message": f"{sev_label} not found — run bootstrap"})

    targets = []
    cited = []
    for e in episodes or []:
        if not isinstance(e, dict) or not isinstance(e.get("id"), str):
            return json.dumps({"error": "invalid_episode",
                               "message": "each episode is {id, summary}"})
        summ = e.get("summary")
        if not isinstance(summ, str) or not summ.strip():
            return json.dumps({"error": "episode_summary_required",
                               "message": f"summary required for {e['id']}"})
        from neptune_memory.episodes import episode_get, _episode_suffix
        suffix = _episode_suffix(e["id"])
        if suffix is None:
            return json.dumps({"error": "invalid_episode", "message": f"bad id: {e['id']}"})
        if any(c["id"] == f"episode/{suffix}" for c in cited):
            continue
        s_red, s_warn = _redact_secrets(summ.strip())
        redact_warnings = list(redact_warnings or []) + list(s_warn or [])
        # A graph-stored episode gets an oa:hasTarget edge. One stored only
        # locally stays local: its id is a literal, never an
        # edge or a node.
        full = _resolve_id(f"episode/{suffix}")
        if _query_read(
                f"MATCH (e:`{MEMORY_EPISODE}` {{id: $id}}) RETURN e.id AS id",
                {"id": full}):
            stored = "graph"
            targets.append(full)
        elif episode_get(suffix) is not None:
            stored = "local"
        else:
            return json.dumps({"error": "episode_not_found",
                               "missing": [f"episode/{suffix}"]})
        cited.append({"id": f"episode/{suffix}", "summary": s_red, "stored": stored})
    session = None
    if not targets:
        session = _ensure_session_node()
        if not session:
            return json.dumps({"error": "no_target",
                               "message": "no graph episode cited and no session"})
        targets = [session]

    # The caller session's latest local episode: the RCA's starting point
    # for the current turn, which has no episode yet.
    prior = None
    try:
        from neptune_memory.episodes import episode_search
        sid = (session or _get_session_id() or "").rsplit("/", 1)[-1]
        if sid:
            hits, _ = episode_search(session=sid, limit=1)
            if hits and hits[0].get("@id"):
                prior = "episode/" + hits[0]["@id"].rsplit("/", 1)[-1]
    except Exception:  # noqa: BLE001 — a starting point, not the filing's fate
        prior = None
    from neptune_memory.episodes import _HOST as filed_host

    scope_iri = _caller_scope_iri()

    # ── The filing: one atomic write ──────────────────────────────────
    iid = _next_interaction("MeaCulpa")
    fid = _iri("annotation", _id("AN-"))
    from neptune_memory.graph import CypherBatch
    batch = CypherBatch()
    batch.add(
        f"MATCH (c {{id: $cid}}) "
        f"CREATE (a:`{MEMORY_MEACULPA}` {{id: $fid, `{OA_BODY_VALUE}`: $body, "
        f"`{MEMORY_CITED_EPISODES}`: $cited, `{MEMORY_FILED_ON_HOST}`: $host, "
        f"`{DCTERMS_CREATED}`: datetime($ts)}}) "
        f"MERGE (a)-[:`{MEMORY_REPORTED_SEVERITY}`]->(c)",
        {"cid": sev_cid, "fid": fid, "body": body, "ts": _now(),
         "cited": json.dumps(cited), "host": filed_host})
    if prior:
        batch.add(f"MATCH (a {{id: $fid}}) SET a.`{MEMORY_PRIOR_EPISODE}` = $prior",
                  {"fid": fid, "prior": prior})
    batch.add(
        f"MATCH (a {{id: $fid}}) UNWIND $tids AS tid MATCH (t {{id: tid}}) "
        f"MERGE (a)-[:`{OA_HAS_TARGET}`]->(t)",
        {"fid": fid, "tids": targets})
    if scope_iri:
        batch.add(
            f"MATCH (a {{id: $fid}}), (s {{id: $sid}}) "
            f"MERGE (a)-[:`{DCTERMS_IS_PART_OF}`]->(s)",
            {"fid": fid, "sid": scope_iri})
    if iid:
        batch.add(
            f"MATCH (a {{id: $fid}}), (i {{id: $iid}}) "
            f"MERGE (a)-[:`{PROV_GENERATED_BY}`]->(i)",
            {"fid": fid, "iid": iid})
    batch.execute(retry_on_conflict=False)
    if not _query_read("MATCH (a {id: $fid}) RETURN a.id AS id", {"fid": fid}):
        return json.dumps({"error": "create_failed"})
    # A later batch phase that matches nothing skips the phases after it
    # while the node commits: read every edge back and report a gap.
    got = _query_read(
        f"MATCH (a {{id: $fid}}) "
        f"OPTIONAL MATCH (a)-[:`{OA_HAS_TARGET}`]->(t) "
        f"WITH a, count(DISTINCT t) AS nt "
        f"OPTIONAL MATCH (a)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
        f"WITH a, nt, count(DISTINCT s) AS ns "
        f"OPTIONAL MATCH (a)-[:`{PROV_GENERATED_BY}`]->(i) "
        f"RETURN nt, ns, count(DISTINCT i) AS ni", {"fid": fid})[0]
    gaps = [k for k, ok in (("targets", got["nt"] == len(targets)),
                            ("scope", got["ns"] == (1 if scope_iri else 0)),
                            ("provenance", got["ni"] == (1 if iid else 0))) if not ok]
    if gaps:
        return json.dumps({"error": "partial_write", "id": fid, "missing": gaps,
                           "message": "the filing exists; do not file it again"})

    # ── RCA: queued after, never the filing's fate ────────────────────
    rca_queued, rca_task = False, None
    try:
        mca = _ensure_mca_scope()
        if mca:
            from neptune_memory.global_procedures import procedure_path, MCA_GROUP
            proc = procedure_path(MCA_GROUP, _MEACULPA_RCA_PROC)
            t = json.loads(TaskCreate(
                title=f"MeaCulpa RCA: {fid.rsplit('/', 1)[-1]}",
                description=(
                    f"Run the root-cause analysis in {proc} for the MeaCulpa "
                    f"filing {fid}. Write only in /__MCA ({mca}). Never edit "
                    f"the filing."),
                priority="medium", scope_id=mca))
            rca_task = t.get("id")
            if rca_task:
                s = json.loads(Submit(task_id=rca_task))
                rca_queued = isinstance(s, dict) and "error" not in s
    except Exception:  # noqa: BLE001 — the filing stays; report not queued
        rca_queued = False

    r = {"id": fid, "severity": sev, "rca_queued": rca_queued}
    if redact_warnings:
        r["redacted"] = redact_warnings
    return _jsonld(r, echo=echo, extra_context={"severity": MEMORY_REPORTED_SEVERITY})


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def TagCreate(
    label: str,
    facet: str,
    broader: Optional[str] = None,
    alt_labels: Optional[list[str]] = None,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Create a classification tag (SKOS Concept) in a facet.

    Checks for near-duplicates before creating. Returns existing tag if found.
    Use TagSearch first to avoid creating duplicates.

    Tags are cross-cutting labels — use alongside scopes for classification
    like "blocker", "security", or "migration".

    Args:
        label: Tag label (e.g., "neptune-analytics", "debugging")
        facet: Facet scheme (domain, task-type, lifecycle)
        broader: Parent tag label for hierarchy
        alt_labels: Alternative labels / synonyms
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    _next_interaction("TagCreate")
    # Map facet name to scheme IRI
    scheme_map = {"domain": FACET_DOMAIN, "task-type": FACET_TASK_TYPE, "lifecycle": FACET_LIFECYCLE}
    scheme = scheme_map.get(facet)
    if not scheme:
        return json.dumps({"error": f"Unknown facet '{facet}'. Use: domain, task-type, lifecycle"})

    norm = label.lower().strip().replace(" ", "-")
    alts = ",".join(a.lower().strip() for a in alt_labels) if alt_labels else ""

    # Phase 1: check for pre-existing concept (random-ID legacy or bootstrap vocab).
    # This handles backward compat with concepts created before deterministic IDs.
    existing = _query_read(
        f"MATCH (c:`{SKOS_CONCEPT}`)-[:`{SKOS_IN_SCHEME}`]->(s {{id: $sid}}) "
        f"WHERE c.`{SKOS_PREF_LABEL}` = $norm "
        f"RETURN c.id AS id",
        {"sid": scheme, "norm": norm})
    if existing:
        cid = existing[0]["id"]
        is_new = False
    else:
        # Phase 2: MERGE on deterministic ID — race-safe for concurrent new creation.
        cid = _deterministic_concept_id(norm, scheme)
        ts = _now()
        _query_write(
            f"MERGE (s:`{SKOS_CONCEPT_SCHEME}` {{id: $sid}}) ON CREATE SET s.`{RDFS_LABEL}` = $title "
            f"WITH s "
            f"MERGE (c:`{SKOS_CONCEPT}` {{id: $cid}}) "
            f"ON CREATE SET c.`{SKOS_PREF_LABEL}` = $label, c.`{SKOS_ALT_LABEL}` = $alts, "
            f"c.`{DCTERMS_CREATED}` = datetime($ts) "
            f"MERGE (c)-[:`{SKOS_IN_SCHEME}`]->(s)",
            {"sid": scheme, "title": facet, "cid": cid, "label": norm, "alts": alts, "ts": ts},
            retry_on_conflict=True)
        # Re-read to determine if WE created it (handles same-millisecond race).
        # NOTE: is_new is reconstructed from a
        # timestamp-prefix match — fragile because Neptune's datetime()
        # serialization need not byte-match the original ts, and two
        # same-millisecond creators can both read is_new=True. This value is
        # INFORMATIONAL ONLY (echoed in tags_resolved / resolved lists); it
        # drives no control flow, versioning, or correctness. A robust fix
        # would surface creation from the MERGE summary (nodesCreated) rather
        # than a prefix match. Same pattern recurs in this helper family below.
        check = _query_read(
            f"MATCH (c:`{SKOS_CONCEPT}` {{id: $cid}}) RETURN c.`{DCTERMS_CREATED}` AS created",
            {"cid": cid})
        is_new = bool(check and str(check[0]["created"]).startswith(ts[:23]))

    if broader:
        broader_norm = broader.lower().strip().replace(" ", "-")
        broader_rows = _query_read(f"MATCH (b:`{SKOS_CONCEPT}` {{`{SKOS_PREF_LABEL}`: $bn}}) RETURN b.id AS id", {"bn": broader_norm})
        if broader_rows:
            _store_edge(broader_rows[0]["id"], SKOS_NARROWER, cid, validate=False, merge=True)

    return _jsonld({"id": cid, "is_new": is_new, "merged_with": None if is_new else norm}, echo=echo)


@mcp.tool()
@_telemetry
@_handle_graph_errors
def TagSearch(
    query: Optional[str] = None,
    facet: Optional[str] = None,
    limit: int = 20,
                    echo: bool = False, validate: bool = True,
) -> str:
    """Search classification tags.

    Args:
        query: Search string (prefix match on label)
        facet: Filter by facet (domain, task-type, lifecycle)
        limit: Max results
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    """
    scheme_map = {"domain": FACET_DOMAIN, "task-type": FACET_TASK_TYPE, "lifecycle": FACET_LIFECYCLE}
    if facet:
        scheme = scheme_map.get(facet)
        if not scheme:
            return json.dumps({"error": f"Unknown facet '{facet}'"})
        base = f"MATCH (c:`{SKOS_CONCEPT}`)-[:`{SKOS_IN_SCHEME}`]->(s {{id: $sid}})"
        params = {"sid": scheme}
    else:
        base = f"MATCH (c:`{SKOS_CONCEPT}`)"
        params = {}

    if query:
        norm = query.lower().strip()
        where = f" WHERE c.`{SKOS_PREF_LABEL}` STARTS WITH $q"
        params["q"] = norm
    else:
        where = ""

    results = _query_read(f"{base}{where} RETURN c.id AS id, c.`{SKOS_PREF_LABEL}` AS label, "
                     f"c.`{SKOS_ALT_LABEL}` AS alt_labels LIMIT $lim", {**params, "lim": limit + 1})
    has_more = len(results) > limit
    if has_more: results = results[:limit]
    return _jsonld({"concepts": results, "count": len(results), "has_more": has_more}, echo=echo)


def _resolve_tag_concepts(tag_labels: list[str]) -> tuple[list[str], list[dict]]:
    """Resolve tag labels to concept IRIs without creating edges.

    For each label: normalize, deduplicate, find existing concept by
    prefLabel, or MERGE a new concept in the domain facet. Returns:
      (concept_iris, resolved_info)
    where concept_iris is a list of concept IRIs suitable for
    VersionSwapRequest.tags, and resolved_info is the list of
    {label, id, is_new} dicts for the response.
    """
    concept_iris: list[str] = []
    resolved: list[dict] = []
    seen_norms: set[str] = set()  # Bug 6 fix: dedup normalized labels
    for label in tag_labels:
        norm = label.lower().strip().replace(" ", "-")
        if norm in seen_norms:
            continue
        seen_norms.add(norm)
        rows = _query_read(
            f"MATCH (c:`{SKOS_CONCEPT}`) WHERE c.`{SKOS_PREF_LABEL}` = $n "
            f"RETURN c.id AS id", {"n": norm})
        if rows:
            cid = rows[0]["id"]
            resolved.append({"label": norm, "id": cid, "is_new": False})
        else:
            cid = _deterministic_concept_id(norm, FACET_DOMAIN)
            ts = _now()
            _query_write(
                f"MERGE (s:`{SKOS_CONCEPT_SCHEME}` {{id: $sid}}) "
                f"ON CREATE SET s.`{RDFS_LABEL}` = 'domain' "
                f"WITH s "
                f"MERGE (c:`{SKOS_CONCEPT}` {{id: $cid}}) "
                f"ON CREATE SET c.`{SKOS_PREF_LABEL}` = $n, "
                f"c.`{SKOS_ALT_LABEL}` = '', "
                f"c.`{DCTERMS_CREATED}` = datetime($ts) "
                f"MERGE (c)-[:`{SKOS_IN_SCHEME}`]->(s)",
                {"sid": FACET_DOMAIN, "cid": cid, "n": norm, "ts": ts},
                retry_on_conflict=True)
            check = _query_read(
                f"MATCH (c:`{SKOS_CONCEPT}` {{id: $cid}}) "
                f"RETURN c.`{DCTERMS_CREATED}` AS created", {"cid": cid})
            is_new = bool(check and str(check[0]["created"]).startswith(ts[:23]))
            resolved.append({"label": norm, "id": cid, "is_new": is_new})
        concept_iris.append(cid)
    return concept_iris, resolved


def _resolve_tags(tag_labels: list[str], entity_id: str, replace: bool = False) -> list[dict]:
    """Resolve tag labels to Concept IDs and create dcterms:subject edges.

    replace=False (default): additive — new tags are added, old tags kept.
    replace=True: old dcterms:subject edges are removed first, atomically
    with the first new tag edge creation.
    """
    need_delete = replace
    resolved = []
    for label in tag_labels:
        norm = label.lower().strip().replace(" ", "-")
        # Phase 1: check for pre-existing concept (any facet, backward compat).
        rows = _query_read(f"MATCH (c:`{SKOS_CONCEPT}`) WHERE c.`{SKOS_PREF_LABEL}` = $n RETURN c.id AS id", {"n": norm})
        if rows:
            cid = rows[0]["id"]
            resolved.append({"label": norm, "id": cid, "is_new": False})
        else:
            # Phase 2: MERGE on deterministic ID in domain facet — race-safe.
            cid = _deterministic_concept_id(norm, FACET_DOMAIN)
            ts = _now()
            _query_write(
                f"MERGE (s:`{SKOS_CONCEPT_SCHEME}` {{id: $sid}}) ON CREATE SET s.`{RDFS_LABEL}` = 'domain' "
                f"WITH s "
                f"MERGE (c:`{SKOS_CONCEPT}` {{id: $cid}}) "
                f"ON CREATE SET c.`{SKOS_PREF_LABEL}` = $n, c.`{SKOS_ALT_LABEL}` = '', "
                f"c.`{DCTERMS_CREATED}` = datetime($ts) "
                f"MERGE (c)-[:`{SKOS_IN_SCHEME}`]->(s)",
                {"sid": FACET_DOMAIN, "cid": cid, "n": norm, "ts": ts},
                retry_on_conflict=True)
            # Re-read to determine if WE created it (handles concurrent creation race).
            check = _query_read(
                f"MATCH (c:`{SKOS_CONCEPT}` {{id: $cid}}) RETURN c.`{DCTERMS_CREATED}` AS created",
                {"cid": cid})
            is_new = bool(check and str(check[0]["created"]).startswith(ts[:23]))
            resolved.append({"label": norm, "id": cid, "is_new": is_new})
        if need_delete:
            # Atomic: delete all old subject edges + create first new one
            _query_write(
                f"MATCH (e {{id: $eid}}) "
                f"OPTIONAL MATCH (e)-[old:`{DCTERMS_SUBJECT}`]->() DELETE old "
                f"WITH DISTINCT e "
                f"MATCH (c {{id: $cid}}) "
                f"CREATE (e)-[:`{DCTERMS_SUBJECT}`]->(c)",
                {"eid": entity_id, "cid": cid})
            need_delete = False
        else:
            _store_edge(entity_id, DCTERMS_SUBJECT, cid, validate=False, merge=False)
    if need_delete and not tag_labels:
        # replace=True with empty list: just delete all
        _query_write(f"MATCH (e {{id: $eid}})-[r:`{DCTERMS_SUBJECT}`]->() DELETE r", {"eid": entity_id})
    return resolved


CONSULT_TITLE_PREFIX = "Expert consult"
_CONSULT_MAX_ARTIFACTS = 5
_CONSULT_MAX_CHARS = 8000
_CONSULT_MAX_OPTIONS = 8
_CONSULT_MAX_ITEM_CHARS = 500


def _consult_description(problem, expertise, options, artifacts):
    opts = "\n".join(f"  - {o}" for o in options) or "  (none given)"
    arts = "\n".join(f"  - {a}" for a in artifacts) or "  (none)"
    return (
        f"You are an independent expert in {expertise}. This is an EXPERT "
        f"CONSULT: answer from your own knowledge (principles, precedent, "
        f"standard practice). Do NOT gather evidence: no code or repo reading, "
        f"no GraphSearch, no web, no research. You may read only the "
        f"artifacts listed below, and only if the question is about them. Do "
        f"not call ConsultExpert. If the problem is framed toward one option, "
        f"say so.\n\n"
        f"Problem:\n{problem}\n\nOptions (no order of preference):\n{opts}\n\n"
        f"Artifacts:\n{arts}\n\n"
        f"Answer in at most about 600 words: your recommendation, the reasons "
        f"for and against each option, the main risks, and what would change "
        f"your mind. Write nothing to the graph. Finish with TaskUpdate("
        f"status=\"done\", outcome=<your full answer>).")


@mcp.tool()
@_telemetry
@_handle_graph_errors
def ConsultExpert(problem: str,
                  expertise: Optional[str] = None,
                  options: Optional[list[str]] = None,
                  artifacts: Optional[list[str]] = None,
                  echo: bool = False, validate: bool = True) -> str:
    """Ask an independent domain expert, run as its own task via Submit().

    An expert consult draws on parametric knowledge: what a practitioner in
    the field knows (principles, precedent, standard practice). The expert
    runs as a separate anonymous worker, decoupled from you, and gathers no
    evidence. Research (reading code, docs, history, logs) is a different
    task: create it with TaskCreate + Submit and do not call it a consult.

    Frame the problem honestly and neutrally: state the problem, the
    constraints and the options without your preferred answer. You may
    list artifacts (designs, formal models) when the question is about
    them; the expert reads only those. For a panel, call once per expert
    with the same problem and options.

    Returns at once with the task id. Wait with TaskAwait(task_id); the
    expert's answer is the task outcome. Use at design decisions where the
    approach matters, not for routine work. A consult cannot start another.

    Args:
        problem: The problem, constraints and question, stated neutrally.
        expertise: The expert's domain (e.g. "formal methods"). Default: a
            senior practitioner in the problem's domain.
        options: Candidate answers, in no order of preference (at most 8,
            500 chars each).
        artifacts: At most 5 graph ids or file paths on this host the
            expert may read (500 chars each).
        echo: If false, omit echo (graph operations) from response
        validate: If false, skip vocabulary validation
    Returns:
        {task_id, status: "submitted"[, redacted]}. Refusals, with nothing
        created: empty_problem, too_many_artifacts, too_many_options,
        item_too_long (an option or artifact over 500 chars),
        problem_too_long, no_scope, consult_depth. task_create_failed: the
        task could not be created. submit_failed: the task exists but was not
        queued; "superseded" says whether it was closed (if false it may
        still run).
    """
    if os.environ.get("NEPTUNE_TASK_TITLE", "").startswith(CONSULT_TITLE_PREFIX):
        return json.dumps({"error": "consult_depth",
                           "message": "an expert consult cannot start another"})
    if not problem or not problem.strip():
        return json.dumps({"error": "empty_problem", "message": "problem is required"})
    options = [o for o in (options or []) if isinstance(o, str) and o.strip()]
    artifacts = [a for a in (artifacts or []) if isinstance(a, str) and a.strip()]
    if len(artifacts) > _CONSULT_MAX_ARTIFACTS:
        return json.dumps({"error": "too_many_artifacts",
                           "message": f"at most {_CONSULT_MAX_ARTIFACTS} artifacts"})
    if len(problem) > _CONSULT_MAX_CHARS:
        return json.dumps({"error": "problem_too_long",
                           "message": f"at most {_CONSULT_MAX_CHARS} characters"})
    if len(options) > _CONSULT_MAX_OPTIONS:
        return json.dumps({"error": "too_many_options",
                           "message": f"at most {_CONSULT_MAX_OPTIONS} options"})
    if any(len(x) > _CONSULT_MAX_ITEM_CHARS for x in options + artifacts):
        return json.dumps({"error": "item_too_long",
                           "message": f"each option and artifact: at most "
                                      f"{_CONSULT_MAX_ITEM_CHARS} characters"})
    scope = _caller_scope_iri()
    if not scope:
        return json.dumps({"error": "no_scope",
                           "message": "the consult task needs your scope (scope-id)"})
    expertise = (expertise or "").strip() or "the problem's domain (a senior practitioner)"
    warns = []

    def _red(x):
        out, w = _redact_secrets(x.strip())
        warns.extend(w or [])
        return out
    text = _red(problem)
    expertise = _red(expertise)
    options = [_red(o) for o in options]
    artifacts = [_red(a) for a in artifacts]
    first = " ".join(text.split())[:80]
    t = json.loads(TaskCreate(
        title=f"{CONSULT_TITLE_PREFIX} ({' '.join(expertise.split())[:40]}): {first}",
        description=_consult_description(text, expertise, options, artifacts),
        priority="medium", scope_id=scope))
    tid = t.get("id")
    if not tid:
        return json.dumps({"error": "task_create_failed", "detail": t})
    try:
        sub = json.loads(Submit(task_id=tid))
        ok = isinstance(sub, dict) and "error" not in sub
    except Exception as exc:  # noqa: BLE001
        ok, sub = False, {"error": type(exc).__name__}
    if not ok:
        # Close the task so it cannot run later. If the close is refused (a
        # Submit that bumped the generation before failing leaves the task
        # asked), say so: the task may still run.
        superseded, why = False, None
        try:
            u = json.loads(TaskUpdate(task_id=tid, status="superseded",
                                      outcome="consult not queued: Submit failed"))
            superseded = isinstance(u, dict) and "error" not in u
            why = None if superseded else u
        except Exception as exc:  # noqa: BLE001
            why = {"error": type(exc).__name__}
        r = {"error": "submit_failed", "task_id": tid, "detail": sub,
             "superseded": superseded}
        if not superseded:
            r["message"] = ("the consult task could not be closed and may still "
                            "run; check it with TaskGet or close it with TaskCancel")
            r["supersede_error"] = why
        return json.dumps(r)
    r = {"task_id": tid, "status": "submitted"}
    if warns:
        r["redacted"] = warns
    return _jsonld(r, echo=echo)


# ---------------------------------------------------------------------------
# Async Worker — Submit / Claim
# ---------------------------------------------------------------------------

from neptune_memory.dispatch import enqueue as _dispatch_enqueue, is_pending, is_active, list_pending as _dispatch_list_pending, unlink_pending as _dispatch_unlink_pending, unlink_active as _dispatch_unlink_active, find_pid as _dispatch_find_pid, unlink_pid as _dispatch_unlink_pid, process_alive as _dispatch_process_alive, read_pid_starttime as _dispatch_read_starttime, pending_count as _dispatch_pending_count


def _emit_submit_after_bump_failure(task_id: str, step: str, exc) -> None:
    """EMF for a Submit step that failed AFTER the dispatch_gen bump
    The task is asked. ``exc`` is an exception or None (a
    CAS miss). Telemetry never breaks Submit."""
    try:
        err = exc if isinstance(exc, BaseException) else RuntimeError(step)
        telemetry.emit("SubmitAfterBumpFailure", 0, "error", _categorize_error(err),
                       properties={"task_id": str(task_id).split("/")[-1],
                                   "step": step,
                                   "error_type": type(exc).__name__ if exc else "cas_miss",
                                   "error_message": _sanitize_error_for_telemetry(str(exc or step)),
                                   "server_version": _SERVER_VERSION})
    except Exception:
        pass


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def Submit(task_id: str, await_completion: bool = False,
           timeout: int = 300,
           echo: bool = False, validate: bool = True) -> str:
    """Submit a task for async execution by a local worker.

    Queues pending/<iri>.g<n+1>, records dispatch provenance (a
    memory:dispatchedBy edge from the Task to the calling agent's Session)
    and bumps memory:dispatch_gen to n+1 (file-first, below; an older
    supervisor gets the bump-first order).

    Order (design 3c + DispatchGen_v2):
    1. Status check — task must be backlog (active returns already_submitted).
    2. Capacity precheck — queue full rejects before any graph write.
    2b. File first (supervisor >= FILE_FIRST_MIN_VERSION): read gen n and
       create pending/<iri>.g(n+1) (EEXIST ok) BEFORE the bump, so an asked
       task always has its file; step 5 is then skipped. A lost CAS never
       unlinks the file. With an older supervisor, steps 3-5 run as below.
    3. Bump — CAS on backlog (and on gen n when file-first), dispatch_gen += 1.
       File-first order is precheck, file, record (CAS on gen n), bump.
    4. Record — dispatchedBy CREATE, CAS-guarded on backlog AND this
       generation (one edge per accepted Submit).  If the write fails,
       Submit fails with no pending file; the bumped generation has no file
       and the next Submit makes g+1 (no rollback).  Non-agent callers (no
       session) skip this step.
    5. Enqueue — creates the pending file.  If the enqueue fails after the
       record, the record stays (it means "this agent asked"; Q7 (a)).

    The task stays in backlog until the supervisor calls Claim().
    Dependencies are checked atomically by Claim().

    Safe to call multiple times on the same task. Each call on a backlog
    task queues pending/<iri>.g<n+1> and bumps memory:dispatch_gen to n+1.
    The supervisor claims only the newest generation, drops older files, and
    keeps a waiting task's file until its dependencies are final (or one
    fails: then the task is marked blocked), so repeats never run the task
    twice and nothing waits on frontier expansion:
    - backlog → enqueues a new generation, returns {status: "submitted", dispatch_gen}
    - active (already claimed) → returns {status: "already_submitted"}
    - done/superseded → returns {error: "terminal"}
    - failed/blocked → returns {error: "not_ready"}

    Workers have NO timeout — they run until the agent marks the task
    terminal (done/blocked/failed) or until cancelled via TaskCancel.
    The orchestrator's responsibility is RIGHT-SIZED DECOMPOSITION:

    - Each task should be scoped to what one agent can accomplish in a
      single focused session (typically 15-60 minutes of wall time).
    - Tasks that are too large degrade quality as the agent's context
      fills. Tasks that are too small add coordination overhead.
    - Every worker task SHOULD have a corresponding validation gate task
      that verifies the work product independently.

    Workers launch in an anonymous temporary run directory with no
    project context. The task description MUST use absolute paths
    for any file references (e.g., "/home/user/project/src/file.cpp").
    Relative paths resolve against the worker's temp directory and WILL
    fail. The task description MAY instruct the worker to cd to a
    desired working directory (e.g., "cd /path/to/repo and work there").

    Concurrency rule: each submitted task gets its own worker process.
    Submitting N tasks launches up to N parallel workers (limited by
    --max-workers on the supervisor). Dependencies (dcterms:requires)
    are checked at Claim time — tasks with unsatisfied deps stay queued
    until their dependencies complete, then execute on the next tick.

    DAG patterns:
    1. Submit-all: orchestrator calls Submit() on every task in the DAG.
       Supervisor ticks claim tasks as deps clear. Simple, explicit.
    2. Submit-root + frontier: orchestrator submits only the root task.
       After each task completes, worker-loop auto-submits dependents
       whose deps are now satisfied. The chain executes end-to-end
       without manual intervention.

    WARNING: submitting tasks that share a workspace without dependency
    edges WILL cause parallel writes and corrupt the workspace. Use
    dcterms:requires to serialize tasks that touch the same files.

    Unblocking (human-in-the-loop resume):
    When a worker marks a task 'blocked' (e.g., waiting for human input
    or a precondition fix), the DAG pauses at that point. To resume:
      1. Fix the blocking condition (close issues, update CR, etc.)
      2. TaskUpdate(task_id, status="backlog")
      3. Submit(task_id)
    The worker re-executes that single task (re-checks preconditions,
    which now pass), marks it done, and downstream tasks resume via
    frontier expansion. The DAG does NOT re-run from the root — only
    the unblocked task and its dependents execute.

    Holding a task: use status 'blocked', not 'backlog'. A backlog task
    whose current-generation file survives is runnable as soon as its
    dependencies are final, with no new Submit.

    Args:
        task_id: Task to submit (must be in 'backlog' state for new submission)
        await_completion: If True, poll until done/failed/blocked/superseded.
            WARNING: blocks the MCP event loop — only use in
            single-client or headless contexts.
        timeout: Max seconds to wait (default 300)
        echo: If false, omit echo from response
        validate: If false, skip validation
    """
    return _submit(task_id, await_completion=await_completion, timeout=timeout,
                   echo=echo, on_behalf_of=None)


_NO_RECORD = object()  # frontier hop with no known run session: enqueue, no record


def _write_dispatch_record(task_id: str, gen: int, on_behalf_of) -> Optional[str]:
    """USI design 3c dispatch record, CAS-guarded on backlog AND
    coalesce(dispatch_gen, 0) == gen. Returns None on success (or no record
    for this caller), else the record_failed JSON. Shared by both Submit
    orders: file-first calls it with gen = n BEFORE the bump;
    bump-first calls it with the bumped generation after the bump."""
    # 4. Record dispatch provenance — who requested execution (design 3c).
    #    Bump-first order: capacity check → bump → record → enqueue.
    #    File-first order: capacity check → file → record → bump.  The record is
    #    CAS-guarded on backlog AND this generation, and CREATEs one edge per
    #    accepted Submit.  If the graph write fails, Submit fails and nothing
    #    is queued (T-PROV-01 negative); the generation is not rolled back.
    #    A failed enqueue after the record keeps the record — it means "this
    #    agent asked" (Q7 (a); T-PROV-03).
    #    Non-agent callers with no known run session skip the record.
    #    Agent attribution is decoupled (best-effort MERGE) so a stale
    #    agent cache cannot suppress the primary dispatch edge.
    if on_behalf_of is None:
        _sid = _get_session_id()
    elif on_behalf_of is _NO_RECORD:
        _sid = None
    else:
        _sid = _resolve_id(on_behalf_of)
    _ts = _now()
    if _sid is not None:
        # An agent's own Submit may create its Session node.  A frontier hop
        # only MATCHes the run's session (written by the claim transaction):
        # worker-loop never creates a Session (T-PROV-04).
        if on_behalf_of is None:
            _session_clause = (f"MERGE (s:`{MEMORY_SESSION}` {{id: $sid}}) "
                               f"ON CREATE SET s.`{DCTERMS_CREATED}` = datetime($ts) ")
        else:
            _session_clause = f"MATCH (s:`{MEMORY_SESSION}` {{id: $sid}}) "
        # CAS: task must still be backlog at write time
        result = _query_write(
            f"MATCH (t {{id: $tid}})-[:`{MEMORY_STATUS}`]->(:`{SKOS_CONCEPT}` {{id: $backlog}}) "
            f"WHERE {_task_label_match()} AND coalesce(t.`{MEMORY_DISPATCH_GEN}`, 0) = $gen "  # gen 0: never bumped (file-first record)
            + _session_clause +
            f"WITH DISTINCT t, s "
            f"CREATE (t)-[e:`{MEMORY_DISPATCHED_BY}`]->(s) "
            f"SET e.`{DCTERMS_CREATED}` = datetime($ts), "
            f"    t.`{MEMORY_SUBMITTED_AT}` = coalesce(t.`{MEMORY_SUBMITTED_AT}`, datetime($ts)) "
            f"RETURN t.id AS tid",
            {"sid": _sid, "tid": task_id, "ts": _ts, "backlog": STATUS_BACKLOG,
             "gen": gen},
            # Retry on ConflictException only: two Submits racing
            # on one backlog task. The loser was rolled back (no edge), and
            # the CAS on backlog re-checks the precondition, so a retry
            # records the loser's ask exactly once. Not an EF10 fix.
            retry_on_conflict=True)
        if not result:
            # CAS failed: task left backlog or a newer Submit bumped the
            # generation between the bump and this write, or the task node
            # was deleted.  Refuse to enqueue (the newer Submit queues its own).
            return json.dumps({"error": "record_failed",
                               "message": f"dispatchedBy record failed for {task_id} — "
                                          f"task may no longer be in backlog"})
        # Best-effort: Session→Agent attribution (cannot suppress dispatch edge).
        # Skipped on a frontier hop: the run's session is attributed by the
        # run's own MCP server; worker-loop's agent node must not be used.
        if on_behalf_of is None:
            try:
                _aid = _ensure_agent_node()
                _query_write(
                    f"MATCH (s {{id: $sid}}), (a {{id: $aid}}) "
                    f"MERGE (s)-[:`{PROV_ATTRIBUTED_TO}`]->(a)",
                    {"sid": _sid, "aid": _aid},
                    retry_on_conflict=True)
            except Exception:
                logger.debug("Session→Agent attribution failed for %s", _sid, exc_info=True)
    return None


def _bf2_supervisor_too_old() -> bool:
    """True when backfill v2 tasks must not be queued: a worker-supervisor is
    running and its ``supervisor.meta`` does not advertise ``backfill_v2``
    (``dispatch.running_supervisor_too_old_for_backfill_v2``, the rule of
    ``step`` and ``settle.worker_too_old``)."""
    from neptune_memory.dispatch import running_supervisor_too_old_for_backfill_v2
    return running_supervisor_too_old_for_backfill_v2()


def _bf2_titled(title) -> bool:
    """A title in the backfill v2 namespace (``backfill-v2 ``), the rule
    worker-loop's ``_bf2_named`` uses to keep such a task off an assistant."""
    from neptune_memory.backfill.verdict import TITLE_PREFIX
    return isinstance(title, str) and title.startswith(TITLE_PREFIX)


def _submit_not_backlog(task_id: str, current_status: str, echo: bool) -> str:
    """Submit's answer for a task that is not in backlog. Idempotent for an
    active (claimed) task; an error for terminal and other states."""
    short = current_status.split("#")[-1].replace("status-", "")
    if current_status == STATUS_ACTIVE:
        return _jsonld({"status": "already_submitted", "task_id": task_id,
                       "note": "task is already active (claimed)"}, echo=echo)
    if current_status in {STATUS_DONE, STATUS_SUPERSEDED}:
        return json.dumps({"error": "terminal",
                           "message": f"Task is in terminal state '{short}', cannot submit"})
    return json.dumps({"error": "not_ready",
                       "message": f"Task status is '{short}', must be 'backlog' to submit"})


def _submit(task_id: str, await_completion: bool = False, timeout: int = 300,
            echo: bool = False, on_behalf_of=None) -> str:
    """Submit body. ``on_behalf_of`` is None for an agent's own Submit (the
    record names the caller's session). For a frontier hop (design 3c "who the
    hop is") it is the session IRI of the run that completed the
    upstream task: the record names that session, and the calling process
    (worker-loop, not an agent) writes nothing else of its own — no
    Interaction, no Session->Agent attribution, no session of its own.
    Internal only: not an MCP parameter, so agents cannot name another session.
    """
    task_id = _resolve_id(task_id) if task_id else task_id

    # 1. Verify task exists and check status
    rows = _query_read(
        f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) WHERE {_task_label_match()} "
        f"RETURN t.id AS id, s.id AS status, t.`{DCTERMS_TITLE}` AS title",
        {"id": task_id})
    if not rows:
        raise GraphError(f"Task not found: {task_id}")
    current_status = rows[0]["status"]
    if current_status != STATUS_BACKLOG:
        return _submit_not_backlog(task_id, current_status, echo)

    # 1b. A backfill v2 task is never queued for a running worker-supervisor
    #     too old to run it (its worker-loop would hand it to an assistant as
    #     a prompt). Checked here,
    #     before any write, so every path that queues one is covered: a direct
    #     Submit, ProcedureRun, frontier expansion by a worker that outlived a
    #     supervisor restart from an older checkout, the retries and the sweep.
    if _bf2_titled(rows[0].get("title")) and _bf2_supervisor_too_old():
        return json.dumps({"error": "worker_too_old",
                           "message": _submit_error_words({"error": "worker_too_old"})})


    # 2. Capacity precheck (design 3c, Q7 (d)) — reject before any graph
    #    write so a full queue causes no bump and no record.  Same count
    #    (TASKS queued, not files) and the same limit as dispatch.enqueue,
    #    read at call time; a task already queued holds its slot.
    from neptune_memory.dispatch import (max_pending as _dispatch_max_pending,
                                         encode_task_iri as _dispatch_enc,
                                         _pending_task_keys)
    _max_pending = _dispatch_max_pending()
    if (_dispatch_pending_count() >= _max_pending
            and _dispatch_enc(task_id) not in _pending_task_keys()):
        return json.dumps({"error": "queue_full",
                           "message": f"Dispatch queue at capacity ({_max_pending} pending tasks). "
                                      f"Wait for workers to drain or raise NEPTUNE_DISPATCH_MAX_PENDING."})

    # 3. File first (features/tlaplus/dispatch/DispatchGen_v2),
    #    when the most recently started supervisor keeps future-generation
    #    files (FILE_FIRST_MIN_VERSION): read gen n, create
    #    pending/<iri>.g(n+1) (EEXIST is success: a concurrent Submit made
    #    it), write the dispatch record CAS-guarded on gen n, then CAS-bump
    #    n -> n+1. The graph says "asked" only after both the file and the
    #    record exist, so a crash, ENOSPC, ELOOP or a failed record never
    #    strands an asked task or loses its record (DispatchGen_v2
    #    NotStranded; TaskDAGProv_v2 CallsRecorded, record before the ask).
    #    A crash before the bump leaves an inert future file the supervisor
    #    keeps and the next Submit reuses. A lost bump CAS NEVER unlinks the
    #    file: the Submit that won bumped to exactly this generation relying
    #    on it, so this Submit's ask is served and it returns submitted.
    #    Otherwise (older supervisor) the USI order below: bump, record,
    #    enqueue, because an older supervisor drops a file whose bump has
    #    not landed yet.
    from neptune_memory.dispatch import supervisor_reads_gen, supervisor_keeps_future_gen
    file_first = supervisor_keeps_future_gen()
    if file_first:
        cur = _query_read(
            f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s {{id: $backlog}}) "
            f"WHERE {_task_label_match()} "
            f"RETURN coalesce(t.`{MEMORY_DISPATCH_GEN}`, 0) AS gen",
            {"id": task_id, "backlog": STATUS_BACKLOG})
        if not cur:
            # Left backlog since the check above (claimed or completed by a
            # concurrent run): answer from its current status, as that check
            # would have.
            now = _query_read(
                f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) WHERE {_task_label_match()} "
                f"RETURN s.id AS status", {"id": task_id})
            if not now:
                raise GraphError(f"Task not found: {task_id}")
            return _submit_not_backlog(task_id, now[0]["status"], echo)
        n = int(cur[0]["gen"] or 0)
        try:
            _dispatch_enqueue(task_id, n + 1)          # False = EEXIST: already queued
        except OSError as e:
            # Graph untouched: nothing asked, nothing recorded.
            if e.errno == errno.ENOSPC:
                return json.dumps({"error": "queue_full",
                                   "message": "Dispatch queue at capacity; nothing was submitted."})
            return json.dumps({"error": "enqueue_failed",
                               "message": f"Could not enqueue {task_id}: "
                                          f"{os.strerror(e.errno) if e.errno else e}; nothing was submitted."})
        # Before the record, on purpose: _next_interaction MERGEs the caller's
        # Session, which the dispatchedBy record (step 4) points at.  The
        # Interaction records that this Submit call happened, so it stays when a
        # later step (record_failed, queue_full, enqueue_failed) fails the call;
        # it is the call's provenance, not a claim that the task was queued.
        if on_behalf_of is None:
            _next_interaction("Submit")
        _rec_err = _write_dispatch_record(task_id, n, on_behalf_of)
        if _rec_err is not None:
            return _rec_err                             # file kept; no ask
        gen_rows = _query_write(
            f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s {{id: $backlog}}) "
            f"WHERE {_task_label_match()} AND coalesce(t.`{MEMORY_DISPATCH_GEN}`, 0) = $n "
            f"WITH DISTINCT t "
            f"SET t.`{MEMORY_DISPATCH_GEN}` = $n + 1, "
            f"    t.`{DCTERMS_MODIFIED}` = datetime($ts) "
            f"RETURN t.`{MEMORY_DISPATCH_GEN}` AS gen",
            {"id": task_id, "backlog": STATUS_BACKLOG, "ts": _now(), "n": n},
            retry_on_conflict=True)  # CAS-guarded: a retry after a commit misses
        if gen_rows:
            dispatch_gen = int(gen_rows[0]["gen"])
        else:
            # Lost the bump: a concurrent Submit bumped n -> n+1 onto the same
            # file (EEXIST), or the task left backlog. The record stands (Q7 (a):
            # "asked while backlog"); report the current state.
            st, g = None, 0
            _r = _query_read(
                f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) WHERE {_task_label_match()} "
                f"RETURN s.id AS status, coalesce(t.`{MEMORY_DISPATCH_GEN}`, 0) AS gen, "
                f"t.`{MEMORY_CLAIMED_GEN}` AS claimed_gen",
                {"id": task_id})
            cg = None
            if _r:
                st, g = _r[0]["status"], int(_r[0]["gen"] or 0)
                cg = _r[0].get("claimed_gen")
            if st == STATUS_BACKLOG and g >= n + 1 and cg is not None and int(cg) >= g:
                # Generation g already ran and the task was reset while this
                # Submit was in flight: nothing is queued for it, so do not
                # report "submitted" (claim mark).
                return json.dumps({"error": "conflict",
                                   "message": "Task ran and was reset while this Submit "
                                              "was in flight; Submit again"})
            if st == STATUS_BACKLOG and g >= n + 1:
                dispatch_gen = g
            elif st == STATUS_ACTIVE:
                return _jsonld({"status": "already_submitted", "task_id": task_id,
                               "note": "task is already active (claimed)"}, echo=echo)
            elif st in {STATUS_DONE, STATUS_SUPERSEDED}:
                return json.dumps({"error": "terminal",
                                   "message": "Task reached a terminal state before it could be submitted"})
            else:
                return json.dumps({"error": "not_ready",
                                   "message": "Task left backlog before it could be submitted"})
        newly_created = True
    else:
        # 3. Bump memory:dispatch_gen — CAS on backlog, one ACID write — then
        #    enqueue pending/<iri>.g<gen>. Each Submit names its OWN file, so a
        #    stale pending file can never make Submit a no-op, and a supervisor
        #    decision about an older generation can only remove that file
        #    (features/tlaplus/dispatch/DispatchGen_v1/DispatchGen_v1.tla). Retrying after a
        #    ConflictException is safe: the loser's write was rolled back.
        #    The CAS and the bump are ONE statement (one transaction): either the
        #    task was backlog and its generation advanced, or nothing was written.
        #    If the CAS misses but a re-read finds backlog again (the task left
        #    and re-entered backlog in between), it is still submittable: retry
        #    the bump a bounded number of times.
        for _attempt in range(3):
            gen_rows = _query_write(
                f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s {{id: $backlog}}) "
                f"WHERE {_task_label_match()} "
                f"WITH DISTINCT t "
                f"SET t.`{MEMORY_DISPATCH_GEN}` = coalesce(t.`{MEMORY_DISPATCH_GEN}`, 0) + 1, "
                f"    t.`{DCTERMS_MODIFIED}` = datetime($ts) "
                f"RETURN t.`{MEMORY_DISPATCH_GEN}` AS gen",
                {"id": task_id, "backlog": STATUS_BACKLOG, "ts": _now()},
                retry_on_conflict=True)
            if gen_rows:
                break
            # Lost a race: re-read. Claimed meanwhile -> already submitted.
            _now_rows = _query_read(
                f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) WHERE {_task_label_match()} "
                f"RETURN s.id AS status", {"id": task_id})
            raced_status = _now_rows[0]["status"] if _now_rows else None
            if raced_status == STATUS_BACKLOG:
                continue
            if raced_status == STATUS_ACTIVE:
                return _jsonld({"status": "already_submitted", "task_id": task_id,
                               "note": "task is already active (claimed)"}, echo=echo)
            if raced_status in {STATUS_DONE, STATUS_SUPERSEDED}:
                # Same contract as the pre-check above.
                return json.dumps({"error": "terminal",
                                   "message": "Task reached a terminal state before it could be submitted"})
            return json.dumps({"error": "not_ready",
                               "message": "Task left backlog before it could be submitted"})
        if not gen_rows:
            return json.dumps({"error": "conflict",
                               "message": "Task kept changing status; retry Submit"})
        dispatch_gen = int(gen_rows[0]["gen"])

        # Before the record, on purpose: _next_interaction MERGEs the caller's
        # Session, which the dispatchedBy record (step 4) points at.  The
        # Interaction records that this Submit call happened, so it stays when a
        # later step (record_failed, queue_full, enqueue_failed) fails the call;
        # it is the call's provenance, not a claim that the task was queued.
        if on_behalf_of is None:
            _next_interaction("Submit")

        _rec_err = _write_dispatch_record(task_id, dispatch_gen, on_behalf_of)
        if _rec_err is not None:
            _emit_submit_after_bump_failure(task_id, "dispatch_record", None)
            return _rec_err

        # 5. Enqueue pending/<iri>.g<gen> (design 3c: after the record).
        #    Mixed-version rollout: name the file .g<n> only if the most recently
        #    started supervisor reported a gen-aware version; otherwise the bare
        #    legacy name, which every supervisor claims gen-blind (Claim(gen=None)).
        #    If the enqueue fails (e.g. ELOOP from a symlink), Submit returns an
        #    error but the dispatchedBy record stays — it means "asked" (Q7 (a)).
        from neptune_memory.dispatch import supervisor_reads_gen
        file_gen = dispatch_gen if supervisor_reads_gen() else 0
        try:
            newly_created = _dispatch_enqueue(task_id, file_gen)
        except OSError as e:
            _emit_submit_after_bump_failure(task_id, "enqueue", e)
            if e.errno == errno.ENOSPC:
                # Queue filled between our precheck and here (rare TOCTOU).
                # The record stays — it means "asked" (Q7 (a)).
                return json.dumps({"error": "queue_full",
                                   "message": "Dispatch queue at capacity (filled between the "
                                              "capacity check and the enqueue); the dispatch record stays."})
            # Any other enqueue failure (e.g. ELOOP: symlink refused): the record
            # stays and means "asked" (Q7 (a)); report it as a JSON error.
            return json.dumps({"error": "enqueue_failed",
                               "message": f"Could not enqueue {task_id}: {os.strerror(e.errno) if e.errno else e}; "
                                          f"the dispatch record stays."})
    # newly_created is False only for the legacy bare name (file_gen 0: the
    # last supervisor is not gen-aware) when that file already exists. It is
    # queued and claims gen-blind; the generation was bumped and recorded.
    _already_pending = not newly_created

    # 3. Check if supervisor is running — warn if not
    supervisor_warning = None
    try:
        from neptune_memory.dispatch import supervisor_running
        if not supervisor_running():
            supervisor_warning = ("No supervisor detected. Task is queued but will not execute "
                                  "until a supervisor is started (bin/worker-supervisor).")
    except Exception:
        pass  # Best-effort check — don't fail Submit over this

    # 4. Await if requested
    if await_completion:
        deadline = time.time() + timeout
        terminal = {STATUS_DONE, STATUS_FAILED, STATUS_BLOCKED, STATUS_SUPERSEDED}
        _sub_step = 0
        while time.time() < deadline:
            time.sleep(min(_AWAIT_BACKOFF[min(_sub_step, len(_AWAIT_BACKOFF) - 1)],
                           max(0, deadline - time.time())))
            _sub_step += 1
            st = _query_read(
                f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.id AS sid",
                {"id": task_id})
            if st and st[0]["sid"] in terminal:
                return TaskGet(task_id=task_id, echo=echo)
        return _jsonld({"status": "timeout", "task_id": task_id}, echo=echo)

    resp = {"status": "submitted", "task_id": task_id, "dispatch_gen": dispatch_gen}
    if _already_pending:
        resp["note"] = "already pending"
    if supervisor_warning:
        resp["warning"] = supervisor_warning
    return _jsonld(resp, echo=echo)


def _expand_frontier(task_id: str, submitter_session: str | None) -> list[str]:
    """Find and submit dependents whose deps are now all satisfied.

    ``submitter_session`` is the session of the run that completed ``task_id``
    (anonymous: the run session minted at claim; named: that agent's own
    session). Each dependent's dispatchedBy names it (design 3c,
    TaskDAGProv_v2 RecordNamesCause). The caller (worker-loop) passes it
    explicitly; it never mints or uses a session of its own. None (legacy
    caller with no known run session) submits without a record, as before.

    Called after a task reaches 'done' or 'superseded' (both satisfy
    requires). Finds direct dependents (tasks that
    have dcterms:requires -> this task) that are:
    1. In 'backlog' status (not yet submitted/active/terminal)
    2. Have ALL of their task-typed deps in {done, superseded}

    Returns list of task IDs that were submitted. Concurrent calls
    (diamond DAG) are safe: each Submit is its own dispatch generation and
    the supervisor drops the older file (stale_gen).

    Non-task deps (Resource, Constraint) are excluded from satisfaction
    checks — they are information deps, not execution ordering.
    """
    task_id = _resolve_id(task_id) if task_id else task_id
    submitted = []
    for row in _frontier_ready_rows(task_id):
        dep_id = row["id"]
        if submitter_session is None:
            logger.warning("frontier: no run session for %s; %s submitted without a record",
                           task_id, dep_id)
            result = json.loads(_submit(dep_id, on_behalf_of=_NO_RECORD))
        else:
            result = json.loads(_submit(dep_id, on_behalf_of=submitter_session))
        if result.get("status") in ("submitted", "already_submitted"):
            submitted.append(dep_id)
        elif result.get("note") in ("already pending",):
            submitted.append(dep_id)
        else:
            # A dep cancelled between query and Submit is expected; any other
            # error leaves the dep in backlog until a new Submit.
            logger.warning("frontier: Submit of %s after %s failed: %s",
                           dep_id, task_id, result.get("error") or result)

    return submitted


def _frontier_ready_rows(task_id: str) -> list[dict]:
    """The frontier read of _expand_frontier: backlog dependents of task_id
    whose task-typed deps are all done/superseded. Separate so a failing test
    can re-run exactly this read and report its rows."""
    # Find dependents that are backlog with all task-typed deps satisfied.
    # Uses count-based approach (no destructive ops here, so the guard's
    # segment rule doesn't apply — unlike Claim, which uses a pattern
    # comprehension to keep DELETE in the same {id:} segment).
    return _query_read(
        f"MATCH (t {{id: $id}})<-[:`{DCTERMS_REQUIRES}`]-(dep) "
        f"WHERE {_task_label_match('dep')} "
        f"  AND (dep)-[:`{MEMORY_STATUS}`]->(:`{SKOS_CONCEPT}` {{id: $backlog}}) "
        f"WITH dep "
        f"OPTIONAL MATCH (dep)-[:`{DCTERMS_REQUIRES}`]->(prereq) "
        f"  WHERE {_task_label_match('prereq')} "
        f"    AND NOT (prereq)-[:`{MEMORY_STATUS}`]->(:`{SKOS_CONCEPT}` {{id: $done}}) "
        f"    AND NOT (prereq)-[:`{MEMORY_STATUS}`]->(:`{SKOS_CONCEPT}` {{id: $superseded}}) "
        f"WITH dep, count(prereq) AS unsatisfied "
        f"WHERE unsatisfied = 0 "
        f"RETURN dep.id AS id",
        {"id": task_id, "backlog": STATUS_BACKLOG,
         "done": STATUS_DONE, "superseded": STATUS_SUPERSEDED})


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def Claim(task_id: str, gen: Optional[int] = None, mode: str = "full",
          echo: bool = False, validate: bool = True,
          named_session_id: str | None = None) -> str:
    """Claim a submitted task for execution.

    Atomic gate: backlog → active. The sole entry to execution.
    Verifies all dependencies are satisfied (done OR superseded),
    then transitions the task to 'active' with claimed_at timestamp.

    No HMAC verification. The caller's authority derives from possessing
    the task in its local dispatch queue — a property of the execution
    environment, not a graph property.

    gen: the dispatch generation of the pending file being claimed. When
    given, the claim also requires memory:dispatch_gen == gen, so only the
    newest Submit's file can start the task; an older file gets
    'stale_gen' and the supervisor drops it. None skips the check (tests;
    the supervisor migrates legacy bare files to .g<n> names first).

    Claim mark: the same write sets memory:claimed_gen = gen
    and requires claimed_gen to be absent or below gen, so a generation is
    consumed at most once. A file for a consumed generation (recreated by a
    stale file-first Submit, or left by a crash before the rename to
    active/) gets 'gen_consumed' after a reset, and the supervisor drops it.
    A reset task still runs on a surviving never-claimed file.

    The supervisor is the only caller. Agents work tasks; they do not claim.

    Error codes: not_ready, already_claimed, deps_unsatisfied, stale_gen,
                 gen_consumed, named_session_invalid, assigned_during_claim.

    Args:
        task_id: Task to claim (must be 'backlog')
        gen: Dispatch generation of the queue entry (memory:dispatch_gen)
        mode: Detail of the success response, as TaskGet's mode:
            "full" (default, the task package), "brief" or "status".
            The supervisor passes "status": it reads only the error code,
            and the full package (constraints + decisions of the whole
            scope chain) can be ~100 KB.
        echo: If false, omit echo from response
        validate: If false, skip validation
        named_session_id: For named/live workers (design 3b): the agent's
            own session from its workspace.json entry. When provided, Claim
            uses this session (MERGE) instead of minting an anonymous one.
            The session must already exist in the graph (created by the
            launcher). When not provided, Claim mints an anonymous run
            session (design 3a), except on an assigned task: then it claims
            without minting or linking any session (session_id null). Must be a valid session id
            (session_identity.valid_session_id).
    """
    if mode not in ("full", "brief", "status"):
        # Rejected before any write: the claim must not happen.
        return json.dumps({"error": "invalid_mode",
                           "message": f"mode must be full, brief or status, got {mode!r}"})
    task_id = _resolve_id(task_id) if task_id else task_id

    # 1. Verify task exists and is in backlog
    rows = _query_read(
        f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) WHERE {_task_label_match()} "
        f"RETURN t.id AS id, s.id AS status, "
        f"size([(t)-[:`{MEMORY_ASSIGNED_TO}`]->(a) | a]) AS n_assigned",
        {"id": task_id})
    if not rows:
        raise GraphError(f"Task not found: {task_id}")

    row = rows[0]

    # USI r16 (MUST 1b, r17 fix): an assigned (named) task never gets an
    # anonymous run session. Without named_session_id, Claim still claims
    # (a direct call on an assigned task; agents do not claim today) but mints
    # no session and writes no Session isPartOf Task link: session_id null.
    no_mint = named_session_id is None and int(row.get("n_assigned") or 0) > 0

    if row["status"] != STATUS_BACKLOG:
        if row["status"] == STATUS_ACTIVE:
            return json.dumps({"error": "already_claimed",
                           "message": "Task is already active"})
        return json.dumps({"error": "not_ready",
                       "message": f"Task status is {row['status']}, not backlog"})

    # 2. Atomic claim: backlog → active with dep verification + run session.
    #    v4-C3: done OR superseded satisfies a dep.
    #    Uses pattern comprehension to check deps inline (no WITH before
    #    DELETE) so the destructive-mutation guard sees {id:} in the same
    #    segment as the DELETE.  A dep is unsatisfied if its
    #    status edge points to a concept that is NOT done AND NOT superseded.
    #
    #    USI v10 design 3a/3c (TaskDAGProv_v2 SupClaimP,
    #    RunDiscoverable): the same Cypher that transitions backlog→active
    #    also mints an anonymous run Session and writes its
    #    Session dcterms:isPartOf Task edge. This guarantees that every
    #    claimed anonymous run is linked to its task even if the worker is
    #    killed before its first MCP call (T-PROV-05). The HookPipeline
    #    write of the same edge later is a MERGE and stays idempotent.
    #
    #    USI v10 design 3b (NamedTaskNoWorkerSession,
    #    NamedDoneLinked): for named/live workers, the claim uses the
    #    agent's own session from workspace.json (passed as named_session_id
    #    by the supervisor). No session is minted; the MERGE links the
    #    pre-existing Session to the Task. Re-claims (AgentBusy, NoSlot,
    #    LockLost retries) are safe because MERGE is idempotent.
    from neptune_memory import session_identity as _si
    if named_session_id is not None:
        # Named/live worker: use the agent's own session, never mint.
        if not _si.valid_session_id(named_session_id):
            return json.dumps({"error": "named_session_invalid",
                           "message": f"named_session_id is not a valid session id: {named_session_id!r}"})
        run_session_id = named_session_id
    elif no_mint:
        # Assigned task, no named session: claim only, mint nothing.
        run_session_id = None
    else:
        # Anonymous worker: mint a fresh per-run session.
        run_session_id = _si.mint_session_id()
    run_session_iri = (_resolve_id(_si.to_iri(run_session_id))
                       if run_session_id is not None else None)
    ts = _now()

    claimed = _query_write(
        f"MATCH (t {{id: $id}}) WHERE {_task_label_match()} "
        f"MATCH (t)-[r:`{MEMORY_STATUS}`]->(s {{id: $backlog}}) "
        f"WHERE size([(t)-[:`{DCTERMS_REQUIRES}`]->(dep) "
        f"  WHERE ({_task_label_match('dep')}) "
        f"    AND NOT (dep)-[:`{MEMORY_STATUS}`]->(:`{SKOS_CONCEPT}` {{id: $done}}) "
        f"    AND NOT (dep)-[:`{MEMORY_STATUS}`]->(:`{SKOS_CONCEPT}` {{id: $superseded}}) "
        f"  | dep]) = 0 "
        f"  AND ($gen IS NULL OR coalesce(t.`{MEMORY_DISPATCH_GEN}`, 0) = $gen) "
        # Claim mark (DispatchGen_v2 Fix "claimMark"): a
        # generation is consumed at most once. A queue file recreated by a
        # stale Submit, or left by a crash between this write and the
        # rename to active/, can never be claimed again after a reset.
        f"  AND ($gen IS NULL OR t.`{MEMORY_CLAIMED_GEN}` IS NULL "
        f"       OR t.`{MEMORY_CLAIMED_GEN}` < $gen) "
        f"  AND ($named OR $no_mint OR size([(t)-[:`{MEMORY_ASSIGNED_TO}`]->(a) | a]) = 0) "
        f"DELETE r "
        f"WITH DISTINCT t "
        f"MERGE (active_s:`{SKOS_CONCEPT}` {{id: $active}}) "
        f"ON CREATE SET active_s.`{RDFS_LABEL}` = 'active', active_s.`{SKOS_PREF_LABEL}` = 'active' "
        f"CREATE (t)-[:`{MEMORY_STATUS}`]->(active_s) "
        f"SET t.`{MEMORY_CLAIMED_AT}` = datetime($ts), "
        f"    t.`{DCTERMS_MODIFIED}` = datetime($ts), "
        # A gen-blind Claim marks the current generation as consumed.
        f"    t.`{MEMORY_CLAIMED_GEN}` = coalesce($gen, coalesce(t.`{MEMORY_DISPATCH_GEN}`, 0)) "
        + (f"RETURN t.id AS id, null AS session_id" if no_mint else
           f"WITH t "
           f"MERGE (rs:`{MEMORY_SESSION}` {{id: $rsid}}) "
           f"ON CREATE SET rs.`{DCTERMS_CREATED}` = datetime($ts) "
           f"MERGE (rs)-[:`{DCTERMS_IS_PART_OF}`]->(t) "
           f"RETURN t.id AS id, rs.id AS session_id"),
        {"id": task_id,
         "backlog": STATUS_BACKLOG, "done": STATUS_DONE,
         "superseded": STATUS_SUPERSEDED,
         "active": STATUS_ACTIVE, "ts": ts,
         "rsid": run_session_iri,
         "named": named_session_id is not None,
         "no_mint": no_mint,
         "gen": None if gen is None else int(gen)},
        retry_on_conflict=True)

    if not claimed:
        # Distinguish: stale generation vs deps not satisfied vs claimed
        recheck = _query_read(
            f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) WHERE {_task_label_match()} "
            f"RETURN s.id AS status, coalesce(t.`{MEMORY_DISPATCH_GEN}`, 0) AS gen, "
            f"t.`{MEMORY_CLAIMED_GEN}` AS claimed_gen, "
            f"size([(t)-[:`{MEMORY_ASSIGNED_TO}`]->(a) | a]) AS n_assigned",
            {"id": task_id})
        if (recheck and recheck[0]["status"] == STATUS_BACKLOG
                and named_session_id is None and not no_mint
                and int(recheck[0].get("n_assigned") or 0) > 0):
            # Assigned between the read and the write: the write guard kept
            # the anonymous mint off the now-assigned task; nothing claimed.
            # The caller re-reads the assignment and retries (r16 MUST 1b).
            return json.dumps({"error": "assigned_during_claim",
                               "message": "Task was assigned between read and claim; "
                                          "no anonymous session minted, nothing claimed"})
        if (recheck and recheck[0]["status"] == STATUS_BACKLOG
                and gen is not None and int(recheck[0]["gen"]) != int(gen)):
            return json.dumps({"error": "stale_gen",
                               "message": f"Queue entry gen {gen} is superseded by "
                                          f"gen {recheck[0]['gen']}"})
        if (recheck and recheck[0]["status"] == STATUS_BACKLOG
                and gen is not None and recheck[0].get("claimed_gen") is not None
                and int(recheck[0]["claimed_gen"]) >= int(gen)):
            return json.dumps({"error": "gen_consumed",
                               "message": f"Queue entry gen {gen} was already claimed "
                                          f"(claimed_gen {recheck[0]['claimed_gen']}); "
                                          f"a new Submit is needed to run the task again"})
        if recheck and recheck[0]["status"] == STATUS_BACKLOG:
            return json.dumps({"error": "deps_unsatisfied",
                           "message": "Not all dependencies are in done or superseded status"})
        return json.dumps({"error": "already_claimed",
                       "message": "Task was claimed by another worker (no longer in backlog)"})

    _next_interaction("Claim")

    # 3. Return task info package (detail per mode) with session_id for
    # the supervisor
    result = json.loads(TaskGet(task_id=task_id, mode=mode, echo=echo))
    result["session_id"] = run_session_id
    return json.dumps(result)


@mcp.tool()
@_telemetry
@_handle_graph_errors
def TaskAwait(task_id: str, mode: str = "self", timeout: int = 300,
              echo: bool = False, validate: bool = True) -> str:
    """Block until task(s) reach a completion state, then return result.

    Polls with exponential backoff: 2s → 5s → 10s → 30s → 60s cap.
    Completion states: done/failed/blocked/superseded.

    Modes:
        self — Await this single task. Returns its status/outcome.
        all  — Find all transitive dependents (tasks with requires path
               to this task, up to MAX_CASCADE_DEPTH hops). Wait until
               ALL reach a completion state. Returns aggregate counts.
        any  — Same subgraph discovery. Return as soon as ANY dependent
               reaches a completion state. Returns that task's id/status/outcome
               plus remaining count.
        run  — Await the whole run: this task, its transitive dependents and,
               when it is in a ProcedureRun run scope, every task of that
               scope. ``status`` is the run verdict: ``done`` only when every
               task is done or superseded; ``incomplete`` at once when any
               task failed (this outranks blocked); ``blocked`` at once when
               any task is blocked; ``incomplete`` at the timeout
               (``timed_out``). Also returns ``task_status`` (this
               task's own status), ``blocked``/``failed``/``pending`` id lists,
               ``counts`` and ``polls``. Each poll is one read capped at 5000
               tasks; a larger run is never reported ``done`` and carries
               ``truncated``. Use mode=run to await a run's root.

    Use mode=self after Submit() to wait for one task.
    Use mode=all after submitting a DAG root to wait for completion.
    Use mode=any to react to the first completion/failure in a fan-out.

    Args:
        task_id: Root task to await (or whose dependents to monitor)
        mode: self | all | any | run
        timeout: Max seconds to wait (default 300)
        echo: If false, omit echo from response
        validate: If false, skip validation
    """
    task_id = _resolve_id(task_id) if task_id else task_id

    terminal = {STATUS_DONE, STATUS_FAILED, STATUS_BLOCKED, STATUS_SUPERSEDED}
    deadline = time.time() + timeout
    poll_step = 0

    if mode == "self":
        # Original behavior: poll single task
        while time.time() < deadline:
            rows = _query_read(
                f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) WHERE {_task_label_match()} "
                f"RETURN s.id AS status, t.`{MEMORY_OUTCOME}` AS outcome, "
                f"t.`{DCTERMS_TITLE}` AS title",
                {"id": task_id})
            if not rows:
                return json.dumps({"error": "not_found", "message": f"Task not found: {task_id}"})

            status_iri = rows[0]["status"]
            if status_iri in terminal:
                status_short = status_iri.split("#")[-1].replace("status-", "")
                return _jsonld({
                    "task_id": task_id,
                    "status": status_short,
                    "outcome": rows[0].get("outcome") or "",
                    "title": rows[0].get("title") or "",
                }, echo=echo)
            time.sleep(min(_AWAIT_BACKOFF[min(poll_step, len(_AWAIT_BACKOFF) - 1)],
                           max(0, deadline - time.time())))
            poll_step += 1

        return _jsonld({
            "task_id": task_id,
            "status": "timeout",
            "message": f"Task did not reach terminal state within {timeout}s",
        }, echo=echo)

    elif mode == "all":
        # Find all transitive dependents and wait until all are terminal
        total = 0
        pending = 0
        counts = {"done": 0, "failed": 0, "blocked": 0, "superseded": 0}
        while time.time() < deadline:
            rows = _vlp_query_read(
                f"MATCH (target {{id: $id}}) "
                f"MATCH (dep)-[:`{DCTERMS_REQUIRES}`*1..{MAX_CASCADE_DEPTH}]->(target) "
                f"WHERE ({_task_label_match('dep')}) "
                f"WITH DISTINCT dep "
                f"MATCH (dep)-[:`{MEMORY_STATUS}`]->(s) "
                f"RETURN dep.id AS id, s.id AS status",
                {"id": task_id})

            total = len(rows)
            if total == 0:
                # No dependents — nothing to wait for
                return _jsonld({
                    "task_id": task_id,
                    "status": "done",
                    "total": 0,
                    "done": 0, "failed": 0, "blocked": 0, "superseded": 0,
                    "message": "No transitive dependents found",
                }, echo=echo)

            # Count statuses
            counts = {"done": 0, "failed": 0, "blocked": 0, "superseded": 0}
            pending = 0
            for row in rows:
                s = row["status"]
                if s == STATUS_DONE:
                    counts["done"] += 1
                elif s == STATUS_FAILED:
                    counts["failed"] += 1
                elif s == STATUS_BLOCKED:
                    counts["blocked"] += 1
                elif s == STATUS_SUPERSEDED:
                    counts["superseded"] += 1
                else:
                    pending += 1

            if pending == 0:
                # All terminal
                return _jsonld({
                    "task_id": task_id,
                    "status": "done" if counts["failed"] == 0 else "failed",
                    "total": total,
                    **counts,
                }, echo=echo)

            if counts["failed"] > 0:
                # Early return — failed tasks block dependents from ever completing
                return _jsonld({
                    "task_id": task_id,
                    "status": "failed",
                    "total": total,
                    "pending": pending,
                    **counts,
                    "message": f"{counts['failed']} task(s) failed; dependents cannot proceed",
                }, echo=echo)
            time.sleep(min(_AWAIT_BACKOFF[min(poll_step, len(_AWAIT_BACKOFF) - 1)],
                           max(0, deadline - time.time())))
            poll_step += 1

        # Timed out
        return _jsonld({
            "task_id": task_id,
            "status": "timeout",
            "total": total,
            "pending": pending,
            **counts,
            "message": f"Not all dependents terminal within {timeout}s",
        }, echo=echo)

    elif mode == "any":
        # Find all transitive dependents and return as soon as one is terminal
        total = 0
        while time.time() < deadline:
            rows = _vlp_query_read(
                f"MATCH (target {{id: $id}}) "
                f"MATCH (dep)-[:`{DCTERMS_REQUIRES}`*1..{MAX_CASCADE_DEPTH}]->(target) "
                f"WHERE ({_task_label_match('dep')}) "
                f"WITH DISTINCT dep "
                f"MATCH (dep)-[:`{MEMORY_STATUS}`]->(s) "
                f"RETURN dep.id AS id, s.id AS status, "
                f"dep.`{MEMORY_OUTCOME}` AS outcome, dep.`{DCTERMS_TITLE}` AS title",
                {"id": task_id})

            total = len(rows)
            if total == 0:
                return _jsonld({
                    "task_id": task_id,
                    "status": "done",
                    "total": 0,
                    "message": "No transitive dependents found",
                }, echo=echo)

            # Find first terminal
            for row in rows:
                if row["status"] in terminal:
                    status_short = row["status"].split("#")[-1].replace("status-", "")
                    remaining = sum(1 for r in rows if r["status"] not in terminal)
                    return _jsonld({
                        "task_id": row["id"],
                        "status": status_short,
                        "outcome": row.get("outcome") or "",
                        "title": row.get("title") or "",
                        "remaining": remaining,
                        "total": total,
                    }, echo=echo)
            time.sleep(min(_AWAIT_BACKOFF[min(poll_step, len(_AWAIT_BACKOFF) - 1)],
                           max(0, deadline - time.time())))
            poll_step += 1

        # Timed out
        return _jsonld({
            "task_id": task_id,
            "status": "timeout",
            "total": total,
            "message": f"No dependent reached terminal within {timeout}s",
        }, echo=echo)

    elif mode == "run":
        # One verdict for the whole run.
        polls = 0
        verdict = None
        while True:
            polls += 1
            rows = _run_await_rows(task_id)
            if rows is None:
                return json.dumps({"error": "not_found", "message": f"Task not found: {task_id}"})
            verdict = _run_await_verdict(task_id, rows, final=time.time() >= deadline)
            if verdict is not None:
                break
            time.sleep(min(_AWAIT_BACKOFF[min(poll_step, len(_AWAIT_BACKOFF) - 1)],
                           max(0, deadline - time.time())))
            poll_step += 1
        verdict["polls"] = polls
        return _jsonld(verdict, echo=echo)

    else:
        return json.dumps({"error": "invalid_mode",
                           "message": f"mode must be 'self', 'all', 'any', or 'run', got: {mode}"})


# Cap on the tasks one TaskAwait(mode="run") poll reads.
# The read asks for one more than the cap, so the verdict can tell a run
# that fits from one that was cut short (see _run_await_verdict).
_RUN_AWAIT_MAX_TASKS = 5000


def _run_await_rows(task_id: str):
    """[{id, status}] for the awaited task, its transitive dependents and —
    when it sits in a run scope (a scope with memory:contextScope, i.e. a
    ProcedureRun scope) — every task of that run scope. None if the awaited
    task does not exist. A task with no status edge is still returned
    (status None, counted as pending), so it can never let the run read
    "done".

    One bounded read per poll: root, dependents (at most
    MAX_CASCADE_DEPTH hops) and run peers are gathered in a single query
    with LIMIT _RUN_AWAIT_MAX_TASKS + 1 on one row per task. The awaited
    task leads the result and each task appears once."""
    # No collect(DISTINCT node): it can trip the VLP VERTEX_LOOKUP planner
    # crash, so nodes are flattened with UNWIND + WITH DISTINCT
    # first (as IBISTraceIssues does) and only then collected.
    rows = _vlp_query_read(
        f"MATCH (t {{id: $id}}) WHERE {_task_label_match()} "
        f"OPTIONAL MATCH (dep)-[:`{DCTERMS_REQUIRES}`*1..{MAX_CASCADE_DEPTH}]->(t) "
        f"WHERE ({_task_label_match('dep')}) "
        f"UNWIND [t, dep] AS x "
        f"WITH DISTINCT t, x WHERE x IS NOT NULL "
        f"WITH t, collect(x) AS xs "
        f"OPTIONAL MATCH (t)-[:`{DCTERMS_IS_PART_OF}`]->(rs)-[:`{MEMORY_CONTEXT_SCOPE}`]->(), "
        f"(peer)-[:`{DCTERMS_IS_PART_OF}`]->(rs) WHERE {_task_label_match('peer')} "
        f"WITH xs, collect(peer) AS ps "
        f"UNWIND xs + ps AS y "
        f"WITH DISTINCT y "
        f"OPTIONAL MATCH (y)-[:`{MEMORY_STATUS}`]->(s) "
        # One row per task, so LIMIT counts tasks (a task with two status
        # edges cannot push another task past the cap).
        f"RETURN y.id AS id, head(collect(s.id)) AS status "
        f"LIMIT $limit",
        {"id": task_id, "limit": _RUN_AWAIT_MAX_TASKS + 1}) or []
    if not rows:
        return None  # the required MATCH on the awaited task found nothing
    by_id = {}
    for r in rows:
        by_id.setdefault(r["id"], r.get("status"))
    # Any row means the awaited task matched; past the cap LIMIT may still
    # have cut its own row, which then reads as pending (status None).
    out = [{"id": task_id, "status": by_id.pop(task_id, None)}]
    out.extend({"id": i, "status": st} for i, st in by_id.items())
    return out


def _run_await_verdict(task_id: str, rows: list, final: bool):
    """The run verdict in {done, incomplete, blocked}, or None to keep waiting.

    "done" only when every task is done or superseded — never inferred from
    zero failures or zero dependents. Any failed task answers "incomplete"
    at once (its dependents can never run), even when a task is also
    blocked; otherwise any blocked task answers "blocked" at once (it needs
    a person, waiting cannot help). Otherwise a pending
    task keeps the await going until the deadline (``final``), which answers
    "incomplete" with the pending tasks named."""
    def short(iri):
        return str(iri or "").split("#")[-1].replace("status-", "") or "unknown"

    by = {"done": [], "superseded": [], "blocked": [], "failed": [], "pending": []}
    root_status = "unknown"
    for r in rows:
        st = r.get("status")
        if r["id"] == task_id:
            root_status = short(st)
        if st == STATUS_DONE:
            by["done"].append(r["id"])
        elif st == STATUS_SUPERSEDED:
            by["superseded"].append(r["id"])
        elif st == STATUS_BLOCKED:
            by["blocked"].append(r["id"])
        elif st == STATUS_FAILED:
            by["failed"].append(r["id"])
        else:
            by["pending"].append(r["id"])
    # Precedence failed > blocked > incomplete (timeout) > done: a run
    # holding both a failed and a blocked task reads failed first. The
    # verdict set stays {done, incomplete, blocked}: a failed task makes the run
    # "incomplete" (it cannot finish by unblocking alone), with every
    # blocked task still listed.
    # More rows than the cap means the read was cut short:
    # an all-done page then proves nothing, so "done" waits for the deadline
    # and answers "incomplete" with ``truncated``.
    truncated = len(rows) > _RUN_AWAIT_MAX_TASKS
    if by["failed"]:
        status = "incomplete"
    elif by["blocked"]:
        status = "blocked"
    elif not by["pending"] and not truncated:
        status = "done"
    elif final:
        status = "incomplete"
    else:
        return None
    out = {"task_id": task_id, "status": status, "task_status": root_status,
           "total": len(rows), "counts": {k: len(v) for k, v in by.items()},
           "blocked": by["blocked"], "failed": by["failed"], "pending": by["pending"]}
    if status == "incomplete" and not by["failed"]:
        out["timed_out"] = True
    if truncated:
        out["truncated"] = True
    return out


def _finished_root_dependents(task_id: str) -> list:
    """[{id, statuses, requires}] for every transitive dependent of
    ``task_id``: its status ids and the ids it requires directly. One read;
    the cascade plan is computed from it (_finished_root_cascade_plan)."""
    return _vlp_query_read(
        f"MATCH (target {{id: $id}}) "
        f"MATCH (dep)-[:`{DCTERMS_REQUIRES}`*1..{MAX_CASCADE_DEPTH}]->(target) "
        f"WHERE ({_task_label_match('dep')}) "
        f"WITH DISTINCT dep "
        f"OPTIONAL MATCH (dep)-[:`{MEMORY_STATUS}`]->(s) "
        f"OPTIONAL MATCH (dep)-[:`{DCTERMS_REQUIRES}`]->(up) "
        f"RETURN dep.id AS id, collect(DISTINCT s.id) AS statuses, "
        f"collect(DISTINCT up.id) AS requires",
        {"id": task_id}) or []


def _finished_root_cascade_plan(root_id: str, rows: list) -> tuple[list, list]:
    """(fail_ids, left_running) for a cascade from a finished root.

    Walks requires edges backwards from the root. An active task is reached
    (and reported in ``left_running``) but never walked through, so a
    dependent whose every path to the root passes through an active task is
    not reached and is left as it is (a two-level chain
    A done <- X active <- Y backlog leaves Y backlog). A dependent with at
    least one active-free path is reached and, unless final or active,
    failed: in a diamond where Y also requires a non-active Z that is
    failed here, Y could never run anyway. ``left_running`` lists only
    active dependents."""
    # OPEN: the diamond where Y requires X (active, left running) and Z
    # (done or superseded) is reached via Z and failed here, although Y
    # waits only on X. This code fails Y; a review proposed sparing it.
    # Do not change the walk until that is resolved.
    final = {STATUS_DONE, STATUS_FAILED, STATUS_SUPERSEDED}
    statuses = {r["id"]: set(r.get("statuses") or []) for r in rows}
    order = [r["id"] for r in rows]
    required_by: dict = {}
    for r in rows:
        for up in r.get("requires") or []:
            required_by.setdefault(up, []).append(r["id"])
    reached, stack = set(), [root_id]
    while stack:
        for dep in required_by.get(stack.pop(), ()):
            if dep in reached or dep == root_id:
                continue
            reached.add(dep)
            if STATUS_ACTIVE not in statuses.get(dep, set()):
                stack.append(dep)
    fail_ids = [i for i in order if i in reached
                and not statuses[i] & (final | {STATUS_ACTIVE})]
    left_running = [i for i in order if STATUS_ACTIVE in statuses[i]]
    return fail_ids, left_running


@mcp.tool()
@_telemetry
@_audited
@_handle_graph_errors
def TaskCancel(task_id: str, cascade: bool = False,
               echo: bool = False, validate: bool = True) -> str:
    """Cancel a task — sets failed with outcome 'cancelled' and returns at once.

    Contract:
      - Sets the task failed, outcome 'cancelled'. failed never satisfies
        dcterms:requires, so dependents stay blocked on it.
      - Returns as soon as the status is set. It does NOT wait for, kill,
        or report on the worker. The supervisor alone stops a running
        worker of a failed/superseded task (SIGTERM, SIGKILL after the
        grace) and alone removes its pid/ and active/ dispatch files.
        Observe completion with TaskGet / TaskAwait.
      - Touches no dispatch file: a queued file of a failed task fails
        Claim and the supervisor drops it, so it never launches.
      - cascade=True also fails every non-final transitive dependent
        (dcterms:requires in-edges, up to MAX_CASCADE_DEPTH=25 hops), outcome
        'dependency cancelled: <task_id>'. Cascade follows requires edges
        across scope boundaries.
      - Already done/failed/superseded: the root is left unchanged
        (cancelled=False when cascade=False); with cascade=True the cascade
        still runs on non-final dependents — except that for a DONE or
        SUPERSEDED root, active dependents are left running and listed in
        ``left_running``, and so is every dependent reachable from the root
        only through one of them (in-flight work, and the work waiting on
        it, is never cancelled through a finished task).

    To give up on a task deliberately (and release its dependents) use
    TaskUpdate(status='superseded') instead — superseded satisfies requires.

    Args:
        task_id: Task to cancel
        cascade: If True, also fail all transitive dependents (depth-bounded)
        echo: If false, omit echo from response
        validate: Accepted for API uniformity; no effect (no vocabulary input)
    """
    task_id = _resolve_id(task_id) if task_id else task_id

    # 1. Check current status
    rows = _query_read(
        f"MATCH (t {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) WHERE {_task_label_match()} "
        f"RETURN s.id AS status, t.`{DCTERMS_TITLE}` AS title",
        {"id": task_id})
    if not rows:
        return json.dumps({"error": "not_found", "message": f"Task not found: {task_id}"})

    status_iri = rows[0]["status"]
    terminal = {STATUS_DONE, STATUS_FAILED, STATUS_SUPERSEDED}

    # Already terminal — skip root transition but still cascade if requested
    if status_iri in terminal:
        if not cascade:
            status_short = status_iri.split("#")[-1].replace("status-", "")
            return _jsonld({
                "task_id": task_id,
                "status": status_short,
                "cancelled": False,
                "message": f"Task already terminal ({status_short})",
            }, echo=echo)
        # Root is terminal but cascade=True — skip root, cascade to dependents below
        cancelled_ids = []

    # 2. Transition target task to failed with outcome "cancelled"
    #    No authorization gate — any MCP caller can cancel (v4: auth on queue, not task).
    #    Skip if root is already terminal (cascade-only path).
    if status_iri not in terminal:
        cancel_result = _query_write(
            f"MATCH (t {{id: $id}})-[cur:`{MEMORY_STATUS}`]->(cs) WHERE {_task_label_match()} "
            f"AND NOT cs.id IN [$done, $guard_failed, $guard_superseded] "
            f"DELETE cur "
            f"WITH DISTINCT t "
            f"MERGE (s:`{SKOS_CONCEPT}` {{id: $failed}}) "
            f"ON CREATE SET s.`{RDFS_LABEL}` = 'failed', s.`{SKOS_PREF_LABEL}` = 'failed' "
            f"CREATE (t)-[:`{MEMORY_STATUS}`]->(s) "
            f"SET t.`{MEMORY_OUTCOME}` = $outcome, "
            f"    t.`{DCTERMS_MODIFIED}` = datetime($ts) "
            f"RETURN t.id AS id",
            {"id": task_id, "failed": STATUS_FAILED,
             "done": STATUS_DONE, "guard_failed": STATUS_FAILED,
             "guard_superseded": STATUS_SUPERSEDED,
             "outcome": "cancelled",
             "ts": _now()})

        if not cancel_result:
            # Task reached terminal between check and transition — treat as idempotent
            return _jsonld({
                "task_id": task_id,
                "status": "already_terminal",
                "cancelled": False,
                "message": "Task completed before cancel could execute (race)",
            }, echo=echo)

        cancelled_ids = [task_id]

    # 3. Cascade: fail all transitive dependents (tasks that require this task)
    #    Single atomic query: finds non-terminal transitive dependents AND transitions
    #    them to failed in one pass. No phantom-read gap.
    left_running = []
    if cascade:
        ts = _now()
        # A FINISHED root (done, or superseded, which satisfies requires exactly like done)
        # has nothing left to cancel, so an in-flight (active) dependent of it is real work,
        # not an orphan. The guard protects the whole path: the active dependent is left
        # running AND so is every dependent
        # reachable from the root only through a left-running task, because failing those
        # would leave the running task's downstream unable to finish (the same orphaning
        # one level down). Only dependents with a path to the root free of active tasks are
        # cascaded. An active (or backlog/blocked) root, and a failed root, cascade exactly
        # as before.
        skip = [STATUS_DONE, STATUS_FAILED, STATUS_SUPERSEDED]
        cascade_cypher = (
            f"MATCH (target {{id: $id}}) "
            f"MATCH (dep)-[:`{DCTERMS_REQUIRES}`*1..{MAX_CASCADE_DEPTH}]->(target) "
            f"WHERE ({_task_label_match('dep')}) "
            f"{{only}}"
            f"MATCH (dep)-[cur:`{MEMORY_STATUS}`]->(cs) "
            f"WHERE NOT cs.id IN $skip "
            f"DELETE cur "
            f"WITH DISTINCT dep, $outcome AS outcome, $ts AS ts "
            f"MERGE (s:`{SKOS_CONCEPT}` {{id: $failed}}) "
            f"ON CREATE SET s.`{RDFS_LABEL}` = 'failed', s.`{SKOS_PREF_LABEL}` = 'failed' "
            f"CREATE (dep)-[:`{MEMORY_STATUS}`]->(s) "
            f"SET dep.`{MEMORY_OUTCOME}` = outcome, "
            f"    dep.`{DCTERMS_MODIFIED}` = datetime(ts) "
            f"RETURN dep.id AS id")
        params = {"id": task_id, "failed": STATUS_FAILED, "skip": skip,
                  "outcome": f"dependency cancelled: {task_id}",
                  "ts": ts}
        if status_iri in (STATUS_DONE, STATUS_SUPERSEDED):
            # Two-phase: read the dependent subgraph once, decide
            # in Python which dependents a cascade may reach without passing
            # through an active task, then fail exactly those. The write still
            # re-checks each status (active stays in $skip), so a dependent
            # that turned active since the read is never failed.
            fail_ids, left_running = _finished_root_cascade_plan(
                task_id, _finished_root_dependents(task_id))
            cascade_rows = []
            if fail_ids:
                skip.append(STATUS_ACTIVE)
                params["fail_ids"] = fail_ids
                cascade_rows = _query_write(
                    cascade_cypher.replace("{only}", "AND dep.id IN $fail_ids "),
                    params)
        else:
            cascade_rows = _query_write(cascade_cypher.replace("{only}", ""), params)
        cancelled_ids.extend(row["id"] for row in cascade_rows)

    # 4. TaskCancel touches NO dispatch file. The supervisor alone owns them:
    #    a queued file of a failed task fails Claim and is dropped; reconcile
    #    walks active/ to stop the worker, then unlinks pid before active.
    #    Unlinking pid/active here (v2.17.0, and whenever this call wrongly
    #    judged the worker dead) left the worker running
    #    unkilled; unlinking pending/ here could delete a retried task's new
    #    Submit file (DispatchQueue_v1 counterexample).
    _next_interaction("TaskCancel")

    root_status = status_iri.split("#")[-1].replace("status-", "")
    reply = {
        "task_id": task_id,
        "status": root_status if status_iri in terminal else "failed",
        "cancelled": True,
        "cancelled_ids": cancelled_ids,
    }
    if left_running:
        reply["left_running"] = left_running
    return _jsonld(reply, echo=echo)
