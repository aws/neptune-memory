# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The write CLI's three sanctioned raw graph writes.

No typed tool can write a source's watermark, a registration's fields or a
pin's digest, so exactly three keyed ``GraphQuery`` write shapes exist, and
nothing else in Backfill v2 writes the graph through raw Cypher:

1. :data:`WATERMARK_CAS` - compare-and-set ``memory:watermark`` (and
   ``memory:checked_at``) on one registration, keyed by project scope and
   ``source_key``, conditional on the expected old value.
2. :data:`REGISTRATION_FIELDS` - rewrite a registration's fetch command, its
   sha256 (computed here, never taken from a caller), ``memory:enabled`` and
   its description line, keyed by id, conditional on the expected old sha.
3. :data:`PIN_DIGEST` - set ``memory:template_digest`` and
   ``memory:template_version`` on a pin's ProcedureVersion, keyed by id,
   conditional on it still being the procedure's latest version.

Each shape is a fixed, parameterised constant whose property keys are checked
against ``ia_schema.allowed_properties`` (``test_bf2_registry``), and each
creates, in the same statement, the run's Interaction (``isPartOf`` its
Session) and one ``prov:wasInfluencedBy`` edge from the written node to it.
A zero-row result is read back by that Interaction id before anyone calls it
a loss (a committed write whose reply was lost is not a loss).

Writes go through ``server.GraphQuery`` so each lands in the local GraphQuery
audit log (``_gq_audit``); read-backs use the plain read path.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Callable, Optional

from neptune_memory.vocab import (
    DCTERMS_CREATED, DCTERMS_DESC, DCTERMS_IS_PART_OF, DCTERMS_MODIFIED,
    IANA_LATEST_VER, MEMORY_CHECKED_AT, MEMORY_ENABLED, MEMORY_FETCH_CMD_SHA,
    MEMORY_FETCH_COMMAND, MEMORY_INTERACTION, MEMORY_PROC_VER, MEMORY_PROCEDURE,
    MEMORY_SEQ, MEMORY_SESSION_ID, MEMORY_SOURCE_KEY, MEMORY_SOURCE_REGISTRATION,
    MEMORY_TEMPLATE_DIG, MEMORY_TEMPLATE_VER, MEMORY_WATERMARK,
    MEMORY_WATERMARK_KIND, PROV_ATTRIBUTED_TO, PROV_INFLUENCED_BY, SKOS_NARROWER,
)

#: Registry nodes hang off the project scope or a component one or two hops
#: down; the CAS, the registry reader and registry-list walk the same depth
#: (one constant).
from neptune_memory.bootstrap_engine import REGISTRY_SCOPE_DEPTH as SCOPE_DEPTH  # noqa: E402


#: How a lost MVCC race reads in a GraphQuery error reply. GraphQuery returns
#: the error as text, so the exception's Code is gone; the authoritative test is
#: graph._is_conflict (applied to the message in :func:`_is_conflict`), and this
#: regex only adds the case-insensitive spellings it does not match.
_CONFLICT = re.compile(r"(?i)conflictexception|concurrent_modification|concurrent modification")


def _is_conflict(e: Exception) -> bool:
    """True when a shape's refusal is a lost MVCC race, per the graph layer."""
    from neptune_memory.graph import _is_conflict as graph_is_conflict
    return graph_is_conflict(e) or bool(_CONFLICT.search(str(e)))


class NoSession(RuntimeError):
    """The process has no session, so the write could not be stamped with an
    Interaction. Nothing was written."""


class WriteShapeError(RuntimeError):
    """The graph refused a shape (GraphQuery returned an error)."""


@dataclass(frozen=True)
class Shape:
    name: str
    #: The node label the statement writes.
    label: str
    #: Property IRIs the statement SETs on that node.
    set_keys: tuple
    cypher: str


def _stamp(var: str) -> str:
    """The Interaction tail every shape ends with: the Interaction node (same
    properties as graph._interaction_create_stmt), its Session and agent
    edges, and the written node's wasInfluencedBy edge to it."""
    return (
        f"CREATE (i:`{MEMORY_INTERACTION}` {{id: $iid, `{MEMORY_SESSION_ID}`: $sid, "
        f"`{MEMORY_SEQ}`: $seq, `{DCTERMS_DESC}`: $summary, `{DCTERMS_CREATED}`: datetime($ts)}}) "
        f"CREATE (i)-[:`{DCTERMS_IS_PART_OF}`]->(sess) "
        f"CREATE (i)-[:`{PROV_ATTRIBUTED_TO}`]->(agent) "
        f"CREATE ({var})-[:`{PROV_INFLUENCED_BY}`]->(i) ")


WATERMARK_CAS = Shape(
    name="watermark-cas",
    label=MEMORY_SOURCE_REGISTRATION,
    set_keys=(MEMORY_WATERMARK, MEMORY_CHECKED_AT),
    cypher=(
        f"MATCH (root {{id: $scope}})-[:`{SKOS_NARROWER}`*0..{SCOPE_DEPTH}]->(s) "
        f"MATCH (w:`{MEMORY_SOURCE_REGISTRATION}` {{`{MEMORY_SOURCE_KEY}`: $key}})"
        f"-[:`{DCTERMS_IS_PART_OF}`]->(s) "
        f"WITH DISTINCT w "
        f"WHERE coalesce(w.`{MEMORY_WATERMARK}`, '') = $expected "
        f"AND w.`{MEMORY_WATERMARK_KIND}` = $kind "
        f"WITH w LIMIT 1 "
        f"MATCH (sess {{id: $sid}}), (agent {{id: $aid}}) "
        f"SET w.`{MEMORY_WATERMARK}` = $new, w.`{MEMORY_CHECKED_AT}` = $ts "
        + _stamp("w") +
        f"RETURN w.id AS won"),
)

REGISTRATION_FIELDS = Shape(
    name="registration-fields",
    label=MEMORY_SOURCE_REGISTRATION,
    set_keys=(MEMORY_FETCH_COMMAND, MEMORY_FETCH_CMD_SHA, MEMORY_ENABLED, DCTERMS_DESC,
              DCTERMS_MODIFIED),
    cypher=(
        f"MATCH (w:`{MEMORY_SOURCE_REGISTRATION}` {{id: $rid}}) "
        f"WHERE coalesce(w.`{MEMORY_FETCH_CMD_SHA}`, '') = $expected_sha "
        f"WITH w LIMIT 1 "
        f"MATCH (sess {{id: $sid}}), (agent {{id: $aid}}) "
        f"SET w.`{MEMORY_FETCH_COMMAND}` = $cmd, w.`{MEMORY_FETCH_CMD_SHA}` = $sha, "
        f"w.`{MEMORY_ENABLED}` = $enabled, w.`{DCTERMS_DESC}` = $description, "
        f"w.`{DCTERMS_MODIFIED}` = datetime($ts) "
        + _stamp("w") +
        f"RETURN w.id AS won"),
)

PIN_DIGEST = Shape(
    name="pin-digest",
    label=MEMORY_PROC_VER,
    set_keys=(MEMORY_TEMPLATE_DIG, MEMORY_TEMPLATE_VER),
    cypher=(
        f"MATCH (p:`{MEMORY_PROCEDURE}` {{id: $pid}})-[:`{IANA_LATEST_VER}`]->"
        f"(v:`{MEMORY_PROC_VER}` {{id: $vid}}) "
        f"WITH v LIMIT 1 "
        f"MATCH (sess {{id: $sid}}), (agent {{id: $aid}}) "
        f"SET v.`{MEMORY_TEMPLATE_DIG}` = $digest, v.`{MEMORY_TEMPLATE_VER}` = $tv "
        + _stamp("v") +
        f"RETURN v.id AS won"),
)

#: The three shapes. ``test_bf2_registry::test_write_shapes_are_three`` pins
#: the count and that no other v2 module sends a raw write.
SHAPES = (WATERMARK_CAS, REGISTRATION_FIELDS, PIN_DIGEST)

#: Read-back after a zero-row write: did this call's Interaction commit?
STAMP_READBACK = (
    f"MATCH (n)-[:`{PROV_INFLUENCED_BY}`]->(i:`{MEMORY_INTERACTION}` {{id: $iid}}) "
    f"RETURN count(n) AS stamped LIMIT 1")


def graphquery_write(cypher: str, params: dict) -> list:
    """Run one shape through ``server.GraphQuery`` (audited write path)."""
    from neptune_memory import server
    reply = json.loads(server.GraphQuery(cypher, params))
    if isinstance(reply, dict) and reply.get("error"):
        raise WriteShapeError(str(reply["error"]))
    return list(reply.get("results") or [])


def graph_read(cypher: str, params: dict) -> list:
    from neptune_memory.graph import _query_read
    return _query_read(cypher, params) or []


def prepare_interaction(summary: str) -> Optional[dict]:
    from neptune_memory.graph import _prepare_interaction
    return _prepare_interaction(summary)


def stamp_params(prep: Optional[dict]) -> dict:
    """The Interaction parameters every shape takes; NoSession without one."""
    if not prep:
        raise NoSession("this process has no session, so the change could not be recorded "
                        "and nothing was written")
    return {k: prep[k] for k in ("sid", "aid", "iid", "seq", "summary", "ts")}


def run(shape: Shape, params: dict, *, write_fn: Callable = None,
        read_fn: Callable = None, readback: Optional[tuple] = None) -> tuple[bool, list]:
    """Send ``shape``; return (won, rows).

    On zero rows, read the Interaction stamp back (``readback`` = a
    ``(cypher, params)`` pair whose first row carries ``stamped``, default
    :data:`STAMP_READBACK`): present means this call's write committed and only
    its reply was lost, so it is won. ``rows`` is then the read-back rows, which
    lets a caller report what it found on a loss.
    """
    write_fn = write_fn or graphquery_write
    read_fn = read_fn or graph_read
    try:
        rows = write_fn(shape.cypher, params)
    except WriteShapeError as e:
        # Only a concurrent-modification loss is classified by the read-back;
        # any other refusal (a guard, a schema or Cypher error) is a real
        # failure and reaches the caller as one.
        if not _is_conflict(e):
            raise
        rows = []
    if rows:
        return True, rows
    cypher, rparams = readback or (STAMP_READBACK, {"iid": params["iid"]})
    back = read_fn(cypher, rparams) or []
    stamped = bool(back and int(back[0].get("stamped") or 0) > 0)
    return stamped, back
