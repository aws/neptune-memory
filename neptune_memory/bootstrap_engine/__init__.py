# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Host-neutral project bootstrap engine.

Six operations, one per ``bin/neptune-memory-project`` subcommand, each a
``run(payload) -> dict`` over the same JSON envelope ``neptune-memory-context``
and ``neptune-memory-capture`` already speak. Nothing here imports a host:
KiroCrew, KiRoom and a bare shell drive it through the same contract.

The engine reads and writes the registry, scopes, pins and reports; it never
FETCHES a source. Fetching — every adapter — belongs to the run agent, through
each adapter's MCP server or a builtin node's registered command, under the
daily-sync SOP and the backfill/operations skills.

Graph rules every module here obeys, because Neptune Analytics fails silently:

* nodes are matched on the ``id`` PROPERTY holding the full IRI, never on
  Neptune's ``~id`` — registry nodes carry UUID ``~id``s,
* every mutation RETURNs a count; count 0 means the write MISSED, so
  re-resolve and re-read rather than blind-retry,
* every MATCH keyed on a shared property (``dcterms:source``,
  ``memory:source_key``) is label-scoped, or it silently mutates the registry
  alongside the Resources.

@module neptune_memory.bootstrap_engine
"""

from __future__ import annotations

import hashlib
import os
import re

from neptune_memory.vocab import (
    MEMORY_ADAPTER, MEMORY_CHECKED_AT, MEMORY_ENABLED, MEMORY_FETCH,
    MEMORY_SOURCE_REGISTRATION,
    MEMORY_FETCH_COMMAND, MEMORY_ROOT_ID,
    MEMORY_SOURCE_KEY, MEMORY_WATERMARK, MEMORY_WATERMARK_KIND,
)

# ── Source-registry vocabulary ──────────────────────────────────────────
#
# The registry terms are defined ONCE, in ``neptune_memory/vocab.py``, and
# re-exported above for this package's modules and tests. A second spelling
# here would silently diverge the registry read from the schema allowlist
# (``ia_schema.py`` imports the same names from vocab).

#: Shape of any adapter family name — mirrors the app configSchema's
#: ``bootstrap_enabled_adapters`` item pattern. There is deliberately NO
#: closed list of adapter families anywhere in this engine: the registry is
#: open, and FETCHING — every family — is the run agent's job under the
#: daily-sync SOP, through the source's MCP server or, for a node carrying
#: ``memory:fetch`` = :data:`FETCH_BUILTIN`, its registered command. This
#: engine reads and writes the registry; it never fetches, so it never needs
#: to know a family by name. What IS refused is a family name that could not
#: have come out of the interview's validation — wrong case, spaces,
#: injection characters.
ADAPTER_RE = re.compile(r"^[a-z][a-z0-9-]{1,32}$")

#: Marker value on ``memory:fetch``: this source is fetched by the run agent
#: itself with its builtin tools, running ``memory:fetch_command`` verbatim.
#: The engine only ENUMERATES such nodes (registry-list); it never runs the
#: command.
FETCH_BUILTIN = "builtin"

#: Longest ``memory:fetch_command`` registry-list will enumerate. One line,
#: interview-vetted; anything longer is malformed rather than truncated.
FETCH_COMMAND_MAX = 512

#: Fields without which a registry node cannot be acted on. A node missing any
#: of them is MALFORMED: reported, never fetched, and never assumed enabled.
REGISTRY_REQUIRED = ("source_key", "adapter", "root_id", "enabled")

#: Registry nodes hang off the project scope itself in the VC precedent, and
#: off a per-source Component (depth 1) or Feature→Component (depth 2) in the
#: scope template. Two hops covers every observed shape without letting the
#: walk escape into a sibling project.
REGISTRY_SCOPE_DEPTH = 2

#: Mirrors server.MAX_SCOPE_DEPTH — importing it would drag fastmcp into a
#: CLI that must start in milliseconds.
MAX_SCOPE_DEPTH = 10

WINDOW_DAYS_DEFAULT = 7
WINDOW_DAYS_MAX = 90

# ── Validation ──────────────────────────────────────────────────────────

#: Partition key for every per-project artifact. Shared verbatim with the app.
PROJECT_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,48}$")
#: Bare or path form. Full IRIs are rejected: every producer in this contract
#: (--list-scopes, scope-ensure) emits path form, and an IRI in a scope field
#: is a sign the caller pasted an endpoint.
SCOPE_ID_RE = re.compile(r"^(?:scope/)?S-[A-Za-z0-9_-]{4,64}$")
#: Root-id shape, one pattern for EVERY family — like the adapter name, the
#: engine validates that the identity is a single safe token (no whitespace,
#: no injection characters), not that it matches some family's grammar. The
#: family's own fetcher is what dereferences it, and a wrong-but-safe id
#: fetches nothing rather than breaking anything.
ROOT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")

#: Single-line free text may not carry a newline, a backtick or a shell/Cypher
#: expansion: it ends up inside a generated cron prompt and inside interpolated
#: Cypher identifiers.
_UNSAFE_TEXT_RE = re.compile(r"[`\x00-\x1f\x7f]|\$[{(]")


class BootstrapError(Exception):
    """Operational failure — the request was well-formed, the world was not."""

    exit_code = 1


class InvalidRequest(BootstrapError):
    """The request itself is unusable. Nothing was attempted."""

    exit_code = 2


def safe_text(value, field: str, max_len: int) -> str:
    """Validate a single-line, human-authored string."""
    if not isinstance(value, str) or not value.strip():
        raise InvalidRequest(f"missing/empty required field: {field}")
    text = value.strip()
    if len(text) > max_len:
        raise InvalidRequest(f"{field} exceeds {max_len} characters")
    if _UNSAFE_TEXT_RE.search(text):
        raise InvalidRequest(
            f"{field} contains a newline, backtick, control character or ${{")
    return text


def require_scope_id(value, field: str = "scope_id") -> str:
    """Validate a scope reference and return it in path form."""
    if not isinstance(value, str) or not value.strip():
        raise InvalidRequest(f"missing required field: {field}")
    text = value.strip()
    if not SCOPE_ID_RE.match(text):
        raise InvalidRequest(
            f"{field} must be a scope id (S-0000abcd or scope/S-0000abcd)")
    return text if text.startswith("scope/") else f"scope/{text}"


def require_adapter(value, field: str = "adapter") -> str:
    """Validate an adapter family name by SHAPE — there is no closed list."""
    if not isinstance(value, str) or not ADAPTER_RE.match(value):
        raise InvalidRequest(
            f"{field} must be a lowercase adapter family name "
            f"(letters, digits, dashes; 2-33 chars)")
    return value


def require_root_id(value, adapter: str, field: str = "root_id") -> str:
    if not isinstance(value, str) or not ROOT_ID_RE.match(value.strip()):
        raise InvalidRequest(
            f"{field} is not a safe {adapter} root id (one token: letters, "
            f"digits, . _ / -)")
    return value.strip()


def bounded_int(value, default: int, low: int, high: int, field: str) -> int:
    """Coerce an optional integer into [low, high]. A hard cap, not a hint."""
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidRequest(f"{field} must be an integer")
    return max(low, min(int(value), high))


def graph_id() -> str:
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid:
        raise InvalidRequest("NEPTUNE_GRAPH_ID not set")
    return gid


# ── Graph access ────────────────────────────────────────────────────────
#
# Imported per call, not at module import: the validation paths must run
# without boto3, and tests patch neptune_memory.graph directly.


def query(cypher: str, params: dict | None = None, **kwargs) -> list[dict]:
    from neptune_memory.graph import _query
    return _query(cypher, params, **kwargs)


def resolve_id(id_str: str) -> str:
    from neptune_memory.graph import _resolve_id
    return _resolve_id(id_str)


def iri(type_prefix: str, local_name: str) -> str:
    from neptune_memory.graph import _iri
    return _iri(type_prefix, local_name)


def now() -> str:
    from neptune_memory.graph import _now
    return _now()


def short_id(value: str | None) -> str | None:
    """Compact a full entity IRI to path form (scope/).

    Version IRIs (ProcedureVersion/ResourceVersion) end in ``/v/{n}``: the
    plain two-segment compaction would answer the meaningless ``v/1``, so
    for those the concept path is kept — ``procedure//v/1``.
    """
    if not value:
        return None
    if "://" in value:
        parts = value.rstrip("/").split("/")
        if len(parts) >= 4 and parts[-2] == "v":
            return "/".join(parts[-4:])
        return "/".join(parts[-2:])
    return value


def local_id(prefix: str, *parts: str) -> str:
    """Deterministic local name, e.g..

    Follows the deterministic-id MERGE recipe of the server's _scope_ensure:
    md5 of the NFC-normalized identifying text, first 12 hex (48 bits —
    widened from 8 in lockstep with the server). Same input → same node, so a re-run matches instead of minting
    a twin. NFC per part matches the server's normalize-before-hash: for
    ASCII parts (kinds, IRIs) it is the identity, and for non-ASCII names
    it predicts the same id the server derives rather than an NFD twin.
    """
    import unicodedata
    digest = hashlib.md5("\x1f".join(
        unicodedata.normalize("NFC", p) for p in parts
    ).encode("utf-8")).hexdigest()[:12]
    return f"{prefix}{digest}"


# This package is deliberately NOT called `bootstrap`: a package beats a
# same-named module on sys.path, and `neptune_memory/bootstrap.py` is the graph
# schema bootstrap that bin/setup, the trusted CI shard runner and test/harness.py
# import. The two are unrelated and must stay separately importable.
