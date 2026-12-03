# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 source registry: the dual reader and write shape 2.

Design R11 and R41.

A registration is **contract-2** when its ``dcterms:description`` ends in an
``nm-reg v2 | contract=2 | ...`` line (``nm_lines``). Contract-2 nodes are read
strictly; every other ("untagged") node gets exactly the verdict
``registry-list`` gives today (``bootstrap_engine.sources.classify_rows``),
plus one plain "needs migration" line. The strict legacy reader ships last
(R41), after a team-graph dry run counts 0 untagged registrations.

Strict rules (contract-2 only):

* ``memory:enabled`` is a real boolean;
* ``source_key == adapter + ":" + root_id`` and ``adapter`` matches
  ``^[a-z][a-z0-9-]{1,40}$``;
* ``memory:watermark_kind`` is one of ``watermark_kinds.KINDS``;
* the presence of ``memory:fetch_command``, not ``memory:fetch``, selects the
  command path; on it an absent ``fetch_command_sha256`` is
  malformed. The sha is a consistency check; the tamper control
  is "only committed fetchers run" plus provenance;
* a builtin source without a command has no approved way to be read.

Malformed registrations are reported by ``source_key`` with a plain reason,
never fetched, never assumed enabled.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Callable, Optional

from neptune_memory.backfill import nm_lines
from neptune_memory.backfill import write_shapes as WS
from neptune_memory.backfill.owner_text import plain_problems, source_name
from neptune_memory.backfill.planner import Source
from neptune_memory.backfill.watermark import ADAPTER_RE
from neptune_memory.backfill.watermark_kinds import KINDS
from neptune_memory.bootstrap_engine import (
    FETCH_BUILTIN, FETCH_COMMAND_MAX, _UNSAFE_TEXT_RE, short_id,
)
from neptune_memory.bootstrap_engine.sources import classify_rows
from neptune_memory.vocab import (
    DCTERMS_DESC, DCTERMS_IS_PART_OF, MEMORY_ADAPTER, MEMORY_CHECKED_AT, MEMORY_ENABLED,
    MEMORY_FETCH, MEMORY_FETCH_CMD_SHA, MEMORY_FETCH_COMMAND, MEMORY_ROOT_ID,
    MEMORY_SOURCE_KEY, MEMORY_SOURCE_REGISTRATION, MEMORY_WATERMARK,
    MEMORY_PROCEDURE, MEMORY_PROJECT, MEMORY_PROJECT_KEY, MEMORY_WATERMARK_KIND, RDFS_LABEL,
    SKOS_NARROWER,
)

#: More registrations than this in one project is refused, never truncated.
LIMIT = 500
_DEPTH = WS.SCOPE_DEPTH  # == bootstrap_engine.REGISTRY_SCOPE_DEPTH

READ = (
    f"MATCH (root {{id: $sid}})-[:`{SKOS_NARROWER}`*0..{_DEPTH}]->(s) "
    f"MATCH (w:`{MEMORY_SOURCE_REGISTRATION}`)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
    f"WITH DISTINCT w "
    f"RETURN w.id AS id, w.`{MEMORY_SOURCE_KEY}` AS source_key, "
    f"w.`{MEMORY_ADAPTER}` AS adapter, w.`{MEMORY_ROOT_ID}` AS root_id, "
    f"w.`{MEMORY_ENABLED}` AS enabled, w.`{MEMORY_WATERMARK}` AS watermark, "
    f"w.`{MEMORY_WATERMARK_KIND}` AS watermark_kind, w.`{MEMORY_CHECKED_AT}` AS checked_at, "
    f"w.`{MEMORY_FETCH}` AS fetch, w.`{MEMORY_FETCH_COMMAND}` AS fetch_command, "
    f"w.`{MEMORY_FETCH_CMD_SHA}` AS fetch_command_sha256, w.`{DCTERMS_DESC}` AS description "
    f"ORDER BY source_key, id LIMIT {LIMIT + 1}")

MIGRATION_WORDS = "this project needs to be moved to the new backfill first"


# ── nested projects (decision) ─────────────────────
#
# A project inside another one, or holding another one, is not supported: the
# registry read, the watermark compare-and-set, unit adoption and the
# harvested scope all walk ``skos:narrower`` down from the project, so the
# outer project reads the inner one's sources as its own. ``register``, ``pin`` and the bootstrap's project answer refuse such
# a project before any write; ``status`` reports one already set up.
#
# Another scope is a backfill project when it holds a pin (a Procedure with
# ``memory:project_key``, as ``pinning.project_state`` reads it, any engine),
# or when it is a ``memory:Project`` scope holding a source registration
# directly (the bootstrap registers the sources before it pins, so a project
# can be set up and not pinned yet). Registrations on a per-source Component
# or Feature below the project (depth 1 or 2,
# ``bootstrap_engine.REGISTRY_SCOPE_DEPTH``) are normal and make no project.

#: How far up and down the check looks (``bootstrap_engine.MAX_SCOPE_DEPTH``;
#: the server's harvested-scope label leg walks the same ``*1..10``).
NEST_DEPTH = 10

_UP = "(o{label})-[:`" + SKOS_NARROWER + f"`*1..{NEST_DEPTH}]->(r {{{{id: $sid}}}})"
_DOWN = "(r {{id: $sid}})-[:`" + SKOS_NARROWER + f"`*1..{NEST_DEPTH}]->(o{{label}})"
_PINNED = (f"MATCH (p:`{MEMORY_PROCEDURE}`)-[:`{DCTERMS_IS_PART_OF}`]->(o) "
           f"WHERE p.`{MEMORY_PROJECT_KEY}` IS NOT NULL ")
_REGISTERED = f"MATCH (p:`{MEMORY_SOURCE_REGISTRATION}`)-[:`{DCTERMS_IS_PART_OF}`]->(o) "


def _nest_arm(path: str, relation: str, holds: str, label: str = "") -> str:
    key = f"p.`{MEMORY_PROJECT_KEY}`" if holds is _PINNED else "null"
    return (f"MATCH {path.format(label=label)} WHERE o.id <> $sid {holds}"
            f"RETURN '{relation}' AS relation, o.id AS scope_id, o.`{RDFS_LABEL}` AS label, "
            f"{key} AS project_key ORDER BY scope_id LIMIT 1")


def _self_arm(holds: str, label: str = "") -> str:
    return (f"MATCH (o{label} {{id: $sid}}) {holds}"
            f"RETURN 'self' AS relation, o.id AS scope_id, null AS label, null AS project_key "
            f"LIMIT 1")


#: The one bounded read, six arms of at most one row each: a pinned scope, and
#: a ``memory:Project`` scope with a registration of its own, above the
#: project and below it (the lowest id of each); and whether this scope is a
#: backfill project itself (a pin, or a project scope with a registration of
#: its own; a per-source Component never is). Paths start
#: at one hop and this scope's id is excluded, so a project is never refused
#: because of itself (a re-run of register or pin); a sibling (same parent) is
#: on neither path.
NESTED = " UNION ".join((
    _nest_arm(_UP, "inside", _PINNED),
    _nest_arm(_UP, "inside", _REGISTERED, f":`{MEMORY_PROJECT}`"),
    _nest_arm(_DOWN, "contains", _PINNED),
    _nest_arm(_DOWN, "contains", _REGISTERED, f":`{MEMORY_PROJECT}`"),
    _self_arm(_PINNED),
    _self_arm(_REGISTERED, f":`{MEMORY_PROJECT}`"),
))


def nested_project(scope_iri: str, *, read: Callable = None) -> Optional[dict]:
    """The other backfill project this one is inside (checked first) or holds,
    as ``{relation, scope_id, label, project_key, self_project}``, or None.
    ``project_key`` is None for an unpinned project; ``self_project`` says
    whether this scope is a backfill project too (the pair exists). Read-only,
    on the graph this process is configured for (the variable-length read
    retries the planner crash), so a project on another graph never
    counts."""
    if read is None:
        from neptune_memory.graph import _vlp_query_read as read
    rows = [r for r in read(NESTED, {"sid": scope_iri}) or [] if isinstance(r, dict)]
    me = any(r.get("relation") == "self" and r.get("scope_id") == scope_iri for r in rows)
    hits = [r for r in rows if r.get("scope_id") and r.get("scope_id") != scope_iri
            and r.get("relation") in ("inside", "contains")]
    hits.sort(key=lambda r: (r["relation"] != "inside", not r.get("project_key"),
                             str(r["scope_id"])))
    return dict(hits[0], self_project=me) if hits else None


#: The other project's name in an owner line when its label cannot be shown.
OTHER_PROJECT = "another backfill project"
#: Markup an owner line may be rendered with (Slack, markdown) never comes from a label.
_MARKUP = frozenset("*_`[]<>|#~\\")


def _other_name(hit: dict) -> str:
    """``"<label>"``, else ``"<project key>"``, else :data:`OTHER_PROJECT`;
    only text fit to show an owner (no ids, no control characters, no markup)."""
    from neptune_memory.backfill.owner_text import mask, owner_text_ok
    for value in (hit.get("label"), hit.get("project_key")):
        if not isinstance(value, str):
            continue
        value = value.strip()
        if (value and len(value) <= 80 and value.isprintable() and '"' not in value
                and not _MARKUP & set(value) and mask(value) == value
                and owner_text_ok(value)):
            return f'the backfill project "{value}"'
    return OTHER_PROJECT


_WHERE = {"inside": "is inside", "contains": "contains"}

_NOT_SUPPORTED = ("This project {where} {other}, and a backfill project inside another one is "
                  "not supported, so nothing was changed. ")
_MOVE_OUT = ("Ask the person who looks after NeptuneMemory on this computer to move one of the "
             "two projects out of the other.")
_ELSEWHERE = ("Add the sources to {other_short} instead, or start a separate project with a "
              "new name: a new project is set up on its own, not inside another.")
#: Refusal at register, pin and the bootstrap's project answer (exit 3) when
#: this scope is not a backfill project yet: the other project still is.
NESTED_LINE = _NOT_SUPPORTED + _ELSEWHERE
#: The same refusal when this scope is a backfill project too (a pair set up
#: by an older version): neither of the two can take the sources, so a person
#: has to separate them.
NESTED_PAIR = _NOT_SUPPORTED + _MOVE_OUT
#: ``status`` on such a pair: reported, nothing removed.
NESTED_STATUS = ("This project {where} {other}. A backfill project inside another one is not "
                 "supported, because the outer project reads the inner one's sources as its "
                 "own. " + _MOVE_OUT + " Until then neither project takes new sources.")
#: ``status`` on a scope that is not a backfill project itself.
NESTED_STATUS_SCOPE = ("This project {where} {other}, and a backfill project inside another "
                       "one is not supported, so no sources can be added here. " + _ELSEWHERE)


def nested_line(hit: dict, *, pinned: bool = False, status: bool = False) -> str:
    """The owner line for a :func:`nested_project` hit. The pair lines are
    used when this scope is a backfill project too: ``pinned`` (its pin, known
    to the caller) or the read's ``self_project``."""
    other = _other_name(hit)
    short = other[len("the backfill project "):] if other != OTHER_PROJECT else "that project"
    pair = bool(pinned or hit.get("self_project"))
    text = ((NESTED_STATUS if pair else NESTED_STATUS_SCOPE) if status
            else NESTED_PAIR if pair else NESTED_LINE)
    return text.format(where=_WHERE.get(hit.get("relation"), "is inside"), other=other,
                       other_short=short)


def nested_detail(verb: str, hit: dict) -> str:
    """The operator line (stderr). No scope id: the bootstrap agent reads
    stderr too and repeats ids it sees (E-A1); the key finds the scope."""
    from neptune_memory.backfill.owner_text import mask, owner_text_ok
    from neptune_memory.bootstrap_engine import PROJECT_KEY_RE
    key = hit.get("project_key")
    shown = (isinstance(key, str) and PROJECT_KEY_RE.match(key) and mask(key) == key
             and owner_text_ok(key))     # review 3: only a key fit to show
    what = (f"the project pinned as {key!r}" if shown else "a pinned project" if key
            else "an unpinned project with sources")
    return (f"[bf2-{verb}] this project {_WHERE.get(hit.get('relation'), 'is inside')} {what}; "
            f"nested backfill projects are refused")


class RegistryError(ValueError):
    """A registration write was refused before anything was sent."""


class TooManySources(RegistryError):
    pass


class RegistrationChanged(RuntimeError):
    """Shape 2 lost its compare-and-set: the command changed since it was read."""


@dataclass
class Registry:
    sources: list = field(default_factory=list)
    malformed: list = field(default_factory=list)
    #: Untagged registrations, by source key (or id when the key is missing).
    needs_migration: list = field(default_factory=list)
    #: Untagged registrations whose memory:enabled is the boolean true.
    untagged_enabled: list = field(default_factory=list)

    def lines(self) -> list[str]:
        """One plain line per broken or unmigrated source (R11, R41)."""
        # Fall back to the node id (legacy rows carry no trusted source_key),
        # as registry-list does. A broken
        # old-format row keeps this one malformed line (named by node id) next
        # to its needs-migration line: two different facts, not one source
        # printed twice.
        out = [f"{m['source_key'] or m.get('id') or 'a source'}: {m['reason']}"
               for m in self.malformed]
        out += [f"{k}: needs migration to the new backfill" for k in self.needs_migration]
        return out


def command_sha(cmd: str) -> str:
    return hashlib.sha256(cmd.encode("utf-8")).hexdigest()


def _strict(row: dict) -> tuple[Optional[dict], Optional[str]]:
    """(source entry, None) or (None, plain reason) for a contract-2 row."""
    line = nm_lines.parse(row.get("description"))
    if not isinstance(line, nm_lines.Line) or line.kind != "nm-reg":
        return None, "its machine line could not be read, so it was not used"
    if not isinstance(row.get("enabled"), bool):
        return None, "it is switched on or off with a value that is not a yes/no"
    for f in ("source_key", "adapter", "root_id"):
        if not isinstance(row.get(f), str) or not row[f]:
            return None, "a required part of its registration is missing"
    if not ADAPTER_RE.match(row["adapter"]):
        return None, "its source family name is not valid"
    if row["source_key"] != f"{row['adapter']}:{row['root_id']}":
        return None, "its name does not match its source family and location"
    if row.get("watermark_kind") not in KINDS:
        return None, "its progress marker is of an unknown kind, so its progress cannot be read"
    cmd = row.get("fetch_command")
    if cmd is not None:
        if not isinstance(cmd, str) or not cmd.strip() or len(cmd) > FETCH_COMMAND_MAX \
                or _UNSAFE_TEXT_RE.search(cmd):
            return None, "its read command is not one safe line"
        recorded = row.get("fetch_command_sha256")
        if not recorded:
            return None, "its read command was not run: integrity record missing"
        if command_sha(cmd) != str(recorded):
            return None, "its read command changed since it was approved"
    elif row.get("fetch") == FETCH_BUILTIN:
        return None, "there is no approved way to read this source"
    f = line.fields
    entry = {"_iri": row.get("id"), "source_key": row["source_key"], "adapter": row["adapter"],
             "root_id": row["root_id"], "enabled": row["enabled"],
             "watermark": row.get("watermark"), "watermark_kind": row["watermark_kind"],
             "checked_at": row.get("checked_at"), "contract": 2,
             "disabled": f["disabled"], "private": f.get("private", False)}
    if cmd is not None:
        entry["fetch_command"] = cmd
    # The description as read, for a writer that keeps its other fields
    # (``switch``).
    entry["_description"] = row.get("description")
    return entry, None


def _is_tagged(row: dict) -> bool:
    last = nm_lines.last_line(row.get("description"))
    return bool(last) and last.startswith("nm-reg")


def _owner_name(row: dict) -> str:
    """What an owner report that can leave the host calls this registration
    (``owner_text.source_name``; 12.27)."""
    return source_name(row.get("source_key"), row.get("adapter"), row.get("root_id"),
                       row.get("description"))


def classify(rows: list[dict]) -> Registry:
    """The dual reader over already-read registration rows (pure)."""
    reg = Registry()
    tagged = [r for r in rows if _is_tagged(r)]
    untagged = [r for r in rows if not _is_tagged(r)]
    valid: list[dict] = []
    for row in tagged:
        entry, reason = _strict(row)
        if entry is None:
            reg.malformed.append({"id": row.get("id"), "source_key": row.get("source_key"),
                                  "reason": reason, "name": _owner_name(row), "plain": reason})
        else:
            valid.append(entry)
    legacy_ok, legacy_bad = classify_rows(untagged)
    for s in legacy_ok:
        valid.append(dict(s, contract=1, disabled="none", private=False))
    by_id = {short_id(r.get("id")): r for r in untagged}
    for m in legacy_bad:
        # registry-list's own verdict, kept as is (problems), plus a reason.
        # ``name``/``plain`` are what an owner report shows (12.27): named from
        # the row, never by node id, with the problem codes in plain words.
        reg.malformed.append(dict(m, source_key=None, reason="; ".join(m["problems"]),
                                  name=_owner_name(by_id.get(m["id"]) or {}),
                                  plain=plain_problems(m["problems"])))
    for row in untagged:
        reg.needs_migration.append(row.get("source_key") or row.get("id"))
        if row.get("enabled") is True:
            reg.untagged_enabled.append(row.get("source_key") or row.get("id"))
    # One key, one registration, across both contracts (a CAS keyed on
    # source_key would hit both).
    counts: dict = {}
    for s in valid:
        counts[s["source_key"]] = counts.get(s["source_key"], 0) + 1
    for s in valid:
        if counts[s["source_key"]] > 1:
            reg.malformed.append({"id": s.get("_iri"), "source_key": s["source_key"],
                                  "reason": "two registrations share this name",
                                  "name": _owner_name(dict(s, description=s.get("_description"))),
                                  "plain": "two registrations share this name"})
        else:
            reg.sources.append(s)
    reg.sources.sort(key=lambda s: s["source_key"])
    reg.needs_migration.sort(key=str)
    return reg


def read(scope_iri: str, *, query_fn: Callable = None) -> Registry:
    """One bounded, ordered read of a project's registrations, classified."""
    q = query_fn or WS.graph_read
    rows = q(READ, {"sid": scope_iri}) or []
    if len(rows) > LIMIT:
        raise TooManySources(f"this project has more than {LIMIT} sources registered")
    return classify(rows)


def plannable(reg: Registry) -> list[Source]:
    """What the v2 planner may plan: valid, enabled, not disabled, contract-2."""
    return [Source(s["source_key"], s["enabled"] is True)
            for s in reg.sources
            if s["contract"] == 2 and s["disabled"] == "none" and s["enabled"] is True]


def blocks_v2(reg: Registry) -> bool:
    """R41: a v2 pin is planned only when every enabled registration is
    contract-2."""
    return bool(reg.untagged_enabled)


def update_fields(*, reg_iri: str, expected_sha: Optional[str], fetch_command: str,
                  enabled: bool, description: str, write_fn: Callable = None,
                  read_fn: Callable = None, prepare: Callable = None) -> int:
    """Write shape 2: replace a registration's command (its sha computed here),
    ``memory:enabled`` and description, conditional on the sha the caller read.

    Returns 1; raises :class:`RegistrationChanged` on a lost compare-and-set,
    :class:`RegistryError` before any write for a bad value, and
    ``write_shapes.NoSession`` without a session.
    """
    if not isinstance(enabled, bool):
        raise RegistryError("enabled must be a yes/no")
    if not isinstance(fetch_command, str) or not fetch_command.strip() \
            or len(fetch_command) > FETCH_COMMAND_MAX or _UNSAFE_TEXT_RE.search(fetch_command):
        raise RegistryError("the read command is not one safe line")
    line = nm_lines.parse(description)
    if not isinstance(line, nm_lines.Line) or line.kind != "nm-reg":
        raise RegistryError("the description has no valid nm-reg line")
    prep = (prepare or WS.prepare_interaction)("backfill register update")
    params = dict(WS.stamp_params(prep), rid=reg_iri, expected_sha=expected_sha or "",
                  cmd=fetch_command, sha=command_sha(fetch_command), enabled=enabled,
                  description=description)
    won, _rows = WS.run(WS.REGISTRATION_FIELDS, params, write_fn=write_fn, read_fn=read_fn)
    if not won:
        raise RegistrationChanged("this source's registration changed since it was read")
    return 1
