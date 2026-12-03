# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 watermark CAS advance (design R2, C7).

The kinds (``git-sha``, ``slack-ts``, ``iso-utc-us``), their comparison and
their errors live in :mod:`neptune_memory.backfill.watermark_kinds`;
this module imports them and adds the one watermark writer.

:func:`advance` validates the registration first, refuses a non-forward move
and a malformed first value, and sends write shape 1
(``write_shapes.WATERMARK_CAS``), stamped with the run's Interaction.
A lost compare-and-set raises :class:`CasLost`.
"""
from __future__ import annotations

import re
from typing import Callable, Optional

from neptune_memory.backfill import write_shapes as WS
from neptune_memory.backfill.watermark_kinds import (  # noqa: F401  (re-exported)
    KINDS, HistoryRewritten, MalformedRegistration, check_kind, compare, newer, to_us,
    validate as validate_value,
)
from neptune_memory.vocab import (
    DCTERMS_IS_PART_OF, MEMORY_INTERACTION, MEMORY_SOURCE_KEY,
    MEMORY_SOURCE_REGISTRATION, MEMORY_WATERMARK, PROV_INFLUENCED_BY, SKOS_NARROWER,
)

#: source_key adapter shape on a contract-2 registration (design R11).
ADAPTER_RE = re.compile(r"^[a-z][a-z0-9-]{1,40}$")


class NotForward(ValueError):
    """The new watermark is not after the expected one."""


class CasLost(RuntimeError):
    """Another run moved this source's watermark first; nothing was written."""

    def __init__(self, observed):
        self.observed = observed
        super().__init__("another run moved this source's watermark first")


def validate(reg: dict) -> None:
    """The registration fields the CAS needs, checked before any write."""
    for f in ("source_key", "adapter", "root_id", "watermark_kind"):
        if not isinstance(reg.get(f), str) or not reg[f]:
            raise MalformedRegistration(f"registration field {f} is missing")
    if not ADAPTER_RE.match(reg["adapter"]):
        raise MalformedRegistration("adapter is not a lowercase family name")
    if reg["source_key"] != f"{reg['adapter']}:{reg['root_id']}":
        raise MalformedRegistration("source_key is not adapter:root_id")
    check_kind(reg["watermark_kind"])


_READBACK = (
    f"MATCH (root {{id: $scope}})-[:`{SKOS_NARROWER}`*0..{WS.SCOPE_DEPTH}]->(s) "
    f"MATCH (w:`{MEMORY_SOURCE_REGISTRATION}` {{`{MEMORY_SOURCE_KEY}`: $key}})"
    f"-[:`{DCTERMS_IS_PART_OF}`]->(s) "
    f"WITH DISTINCT w LIMIT 1 "
    f"OPTIONAL MATCH (w)-[:`{PROV_INFLUENCED_BY}`]->(i:`{MEMORY_INTERACTION}` {{id: $iid}}) "
    f"RETURN w.`{MEMORY_WATERMARK}` AS watermark, count(i) AS stamped")


def advance(scope_iri: str, reg: dict, expected: Optional[str], new: str, *,
            repo=None, write_fn: Callable = None, read_fn: Callable = None,
            prepare: Callable = None) -> int:
    """Move ``reg``'s watermark from ``expected`` (None = absent) to ``new``.

    ``repo`` is what ``watermark_kinds.compare`` takes for ``git-sha``: the
    mirror's git dir, or the code fetcher (``is_ancestor``).

    Returns 1 when this call moved it; raises :class:`CasLost` when another
    run did first, :class:`NotForward` for a backward or equal move,
    :class:`MalformedRegistration` before any write when the registration or
    value is unusable, and ``write_shapes.NoSession`` without a session.
    """
    validate(reg)
    kind = reg["watermark_kind"]
    # A value of the wrong shape never reaches the graph, also on a first
    # advance, where there is no expected value to compare against.
    validate_value(new, kind)
    if expected is not None and compare(new, expected, kind, repo) <= 0:
        raise NotForward("the new watermark is not after the current one")
    prep = (prepare or WS.prepare_interaction)(f"backfill watermark {reg['source_key']}")
    params = dict(WS.stamp_params(prep), scope=scope_iri, key=reg["source_key"],
                  expected=expected or "", new=new, kind=kind)
    won, rows = WS.run(WS.WATERMARK_CAS, params, write_fn=write_fn, read_fn=read_fn,
                       readback=(_READBACK, {"scope": scope_iri, "key": reg["source_key"],
                                             "iid": params["iid"]}))
    if won:
        return 1
    raise CasLost(rows[0].get("watermark") if rows else None)
