# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 tag identity (design §4.3 Tags).

Every v2 tag is identified by (facet, label), never by label alone:
``TagCreate`` looks for an existing concept only inside the requested scheme,
while label resolution elsewhere matches across every facet. So before any v2
write, :func:`preflight` reads the concepts carrying the v2 labels and requires
exactly one per label in its expected facet. Zero means "create it"
(:func:`ensure`); two, or one in another facet, is ``malformed: tag identity``
and v2 writes stop. Writers and readers then use the returned IRIs.

* ``backfill-manifest`` reuses the existing domain concept;
* the ten lifecycle tags hang under ``backfill-v2`` (``skos:narrower`` from
  it), created with ``TagCreate(label, facet="lifecycle", broader="backfill-v2")``;
* ``backfill-v2`` itself is the domain concept the team graph already holds
  (CT-b8eb04c1f8f6e95e); on a fresh graph it is created there.

No new ConceptScheme and no new vocabulary class.
"""
from __future__ import annotations

from typing import Callable

from neptune_memory.vocab import (
    FACET_DOMAIN, FACET_LIFECYCLE, SKOS_CONCEPT, SKOS_IN_SCHEME, SKOS_NARROWER,
    SKOS_PREF_LABEL,
)

BROADER = "backfill-v2"
MANIFEST = "backfill-manifest"
#: The ten lifecycle tags.
LIFECYCLE = ("backfill-unit", "backfill-pass", "backfill-construed", "backfill-construal",
             "backfill-derived", "backfill-status", "backfill-done", "backfill-incomplete",
             "backfill-blocked", "registry-contract-2")
#: label -> (facet name for TagCreate, facet scheme IRI, broader label or None)
EXPECTED = {BROADER: ("domain", FACET_DOMAIN, None),
            MANIFEST: ("domain", FACET_DOMAIN, None),
            **{t: ("lifecycle", FACET_LIFECYCLE, BROADER) for t in LIFECYCLE}}
#: Every label a v2 run may create (test/_bf2/scope.py's allowed concepts).
ALL_LABELS = tuple(EXPECTED)

#: Bound of the identity read; hitting it is malformed (a dropped row could
#: hide a duplicate).
READ_LIMIT = 200

READ = (
    f"MATCH (c:`{SKOS_CONCEPT}`) WHERE c.`{SKOS_PREF_LABEL}` IN $labels "
    f"OPTIONAL MATCH (c)-[:`{SKOS_IN_SCHEME}`]->(s) "
    f"OPTIONAL MATCH (b:`{SKOS_CONCEPT}`)-[:`{SKOS_NARROWER}`]->(c) "
    f"RETURN c.id AS id, c.`{SKOS_PREF_LABEL}` AS label, collect(DISTINCT s.id) AS schemes, "
    f"collect(DISTINCT b.`{SKOS_PREF_LABEL}`) AS broader LIMIT {READ_LIMIT + 1}")


class TagIdentityError(RuntimeError):
    """``malformed: tag identity`` - v2 writes must not start."""


def _read(read_fn: Callable) -> dict:
    rows = read_fn(READ, {"labels": list(ALL_LABELS)}) or []
    if len(rows) > READ_LIMIT:
        raise TagIdentityError(f"malformed: tag identity (more than {READ_LIMIT} concepts "
                               f"carry the v2 labels)")
    by_label: dict = {}
    for r in rows:
        by_label.setdefault(r.get("label"), []).append(r)
    return by_label


def preflight(read_fn: Callable = None) -> tuple[dict, list]:
    """(label -> concept IRI for the tags that exist, labels still missing).

    Raises :class:`TagIdentityError` on two concepts for one label, a concept
    in another facet, or a lifecycle tag not under ``backfill-v2``.
    """
    from neptune_memory.backfill.write_shapes import graph_read
    by_label = _read(read_fn or graph_read)
    found, missing, problems = {}, [], []
    for label, (_facet, scheme, broader) in EXPECTED.items():
        rows = by_label.get(label, [])
        if not rows:
            missing.append(label)
            continue
        if len(rows) > 1:
            problems.append(f"{label}: {len(rows)} concepts carry this label")
            continue
        (row,) = rows
        if list(row.get("schemes") or []) != [scheme]:
            problems.append(f"{label}: not in its expected facet")
            continue
        if broader and broader not in (row.get("broader") or []):
            problems.append(f"{label}: not under {broader}")
            continue
        found[label] = row["id"]
    if problems:
        raise TagIdentityError("malformed: tag identity (" + "; ".join(problems) + ")")
    return found, missing


def _tag_create(label: str, facet: str, broader) -> None:
    import json
    from neptune_memory import server
    reply = json.loads(server.TagCreate(label, facet, broader=broader))
    if reply.get("error"):
        raise TagIdentityError(f"malformed: tag identity ({label}: {reply['error']})")


def ensure(read_fn: Callable = None, create_fn: Callable = None) -> dict:
    """Preflight, create what is missing (broader first), preflight again.
    Returns label -> IRI for every v2 tag. Creates nothing when preflight
    fails."""
    found, missing = preflight(read_fn)
    create = create_fn or _tag_create
    order = sorted(missing, key=lambda l: (EXPECTED[l][2] is not None, l))
    for label in order:
        facet, _scheme, broader = EXPECTED[label]
        create(label, facet, broader)
    if not missing:
        return found
    found, missing = preflight(read_fn)
    if missing:
        raise TagIdentityError("malformed: tag identity (not created: " + ", ".join(missing) + ")")
    return found
