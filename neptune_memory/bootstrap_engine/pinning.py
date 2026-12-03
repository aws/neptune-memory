# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""pinning — read a project's procedure pin under the no-pin-node model.

There is no ``memory:ProcedurePin`` node. A project's backfill procedure IS
the pin: a ``memory:Procedure`` carrying ``memory:project_key``, linked
``dcterms:isPartOf`` to the project scope, whose latest
``memory:ProcedureVersion`` carries the template digest it was rendered
from. The act of pinning is recorded as a DecisionRecord by the interview
(attended), so provenance lives in the deliberation graph, not on a lookup
node.

This module only READS. Creating the procedure is the interview's job through
the typed tools (ProcedureCreate + ScopeAddMember/DecisionRecord); re-pinning
is a deliberate human act, and nothing here or anywhere else does it
automatically.

Read-side invariants kept from the retired pin node:

* one project, one procedure — two ``project_key``-carrying procedures in one
  scope is reported as damage to repair by hand, never silently tie-broken,
* drift — the committed template's digest differing from the pinned
  version's is REPORTED; nothing re-pins,
* the version node is probed for existence rather than trusted.

@module neptune_memory.bootstrap_engine.pinning
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from neptune_memory.bootstrap_engine import (
    BootstrapError, query, short_id,
)
from neptune_memory.vocab import (
    DCTERMS_IS_PART_OF, DCTERMS_TITLE, IANA_LATEST_VER, MEMORY_PROC_VER,
    MEMORY_PROCEDURE, MEMORY_PROJECT_KEY, MEMORY_TEMPLATE_DIG,
    MEMORY_TEMPLATE_VER, SCOPE_KIND_LABELS,
)

_SCOPE_LABELS = frozenset(SCOPE_KIND_LABELS.values())

#: The committed backfill template (backfill v2's; the earlier backfill's
#: template does not ship). The digest of this file vs the pinned version's
#: recorded digest is the drift signal.
TEMPLATE_PATH = (Path(__file__).resolve().parent.parent.parent
                 / "resources" / "procedures" / "project-backfill-v2-template.md")


def load_template() -> str:
    """The template as committed. Raises if the file is missing."""
    try:
        return TEMPLATE_PATH.read_bytes().decode("utf-8")
    except OSError as exc:
        raise BootstrapError(f"cannot read {TEMPLATE_PATH}: {exc}") from exc


def template_digest() -> str:
    """sha256 of the template file, so a project can detect method drift."""
    return hashlib.sha256(load_template().encode("utf-8")).hexdigest()


def _require_scope_short(scope_id) -> str:
    """Validate and return the BARE short id (no scope/ prefix).

    require_scope_id answers in path form; every consumer here builds
    "/scope/{short}" or "scope/{short}" around the bare id, so returning the
    path form would double the prefix and the suffix match would never hit.
    """
    from neptune_memory.bootstrap_engine import require_scope_id
    return require_scope_id(scope_id, "scope_id").rsplit("/", 1)[-1]


def _resolve_scope(q, short: str) -> str:
    """The scope's full IRI, read from the graph.

    Label-bound: one UNION arm per Scope class, with the label in MATCH
    pattern position — a label test in boolean WHERE position is one of this
    graph's silent-empty traps. The label re-check in Python stays as the
    belt to this suspender.
    """
    arms = " UNION ".join(
        f"MATCH (s:`{label}`) WHERE s.id ENDS WITH $suffix "
        "RETURN s.id AS id, labels(s) AS labels"
        for label in sorted(_SCOPE_LABELS))
    rows = q(arms, {"suffix": f"/scope/{short}"})
    hits = [r for r in rows or []
            if r.get("id") and _SCOPE_LABELS.intersection(r.get("labels") or [])]
    if not hits:
        raise BootstrapError(
            f"scope {short} not found in the graph — create it first "
            f"(ScopeCreate ensure=true)")
    if len(hits) > 1:
        raise BootstrapError(
            f"scope {short} resolved to {len(hits)} nodes: "
            f"{', '.join(sorted(str(h['id']) for h in hits))}")
    return hits[0]["id"]


def project_state(scope_id: str, *, q=None) -> dict:
    """Is this project bootstrapped, according to the graph alone?

    Answered from the scope's own procedure, not a local flag: bootstrapped =
    a project_key-carrying Procedure is part of the scope AND its latest
    version exists. ``drift`` compares the version's recorded template digest
    against the committed template.
    """
    short = _require_scope_short(scope_id)
    q = q or query

    scope_iri = _resolve_scope(q, short)
    digest_now = template_digest()

    rows = q(
        f"MATCH (p:`{MEMORY_PROCEDURE}`)-[:`{DCTERMS_IS_PART_OF}`]->"
        f"(s {{id: $sid}}) "
        f"WHERE p.`{MEMORY_PROJECT_KEY}` IS NOT NULL "
        f"OPTIONAL MATCH (p)-[:`{IANA_LATEST_VER}`]->(v:`{MEMORY_PROC_VER}`) "
        f"RETURN p.id AS pid, p.`{MEMORY_PROJECT_KEY}` AS project_key, "
        f"p.`{DCTERMS_TITLE}` AS title, v.id AS vid, "
        f"v.`{MEMORY_TEMPLATE_DIG}` AS template_digest, "
        f"v.`{MEMORY_TEMPLATE_VER}` AS template_version",
        {"sid": scope_iri})
    rows = [r for r in rows or [] if r.get("pid")]
    # Dedupe by pid FIRST: a doubled dcterms:isPartOf or iana:latest-version
    # edge yields one row per edge for the SAME procedure, and that must not
    # misfire the "repair by hand" error below. Only >1 DISTINCT procedures
    # is damage; the first row per pid wins (rows for one pid differ only by
    # the duplicated edge).
    by_pid: dict = {}
    for r in rows:
        by_pid.setdefault(r["pid"], r)
    rows = list(by_pid.values())

    if not rows:
        return {
            "ok": True,
            "scope_id": f"scope/{short}",
            "pinned": False,
            "procedure_id": "",
            "version_id": "",
            "project_key": "",
            "template_digest": "",
            "template_version": 0,
            "version_present": False,
            "template_digest_current": digest_now,
            "drift": False,
        }
    if len(rows) > 1:
        # One project, one procedure. Two project_key procedures in one scope
        # is damage a human repairs; silently tie-breaking would let two
        # methods run one project.
        raise BootstrapError(
            f"scope {short} holds {len(rows)} project_key procedures "
            f"({', '.join(sorted(short_id(r['pid']) for r in rows))}) — "
            f"repair by hand")

    row = rows[0]
    digest = str(row.get("template_digest") or "")
    version_present = bool(row.get("vid"))
    return {
        "ok": True,
        "scope_id": f"scope/{short}",
        "pinned": True,
        "procedure_id": short_id(str(row.get("pid") or "")),
        "version_id": short_id(str(row.get("vid") or "")) if version_present else "",
        "project_key": str(row.get("project_key") or ""),
        "template_digest": digest,
        "template_version": int(row.get("template_version") or 0),
        "version_present": version_present,
        "template_digest_current": digest_now,
        "drift": bool(digest) and digest != digest_now,
    }
