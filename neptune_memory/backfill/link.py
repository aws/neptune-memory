# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 ``link``: add the cross-source links of units already written.

``link --project K`` (a dry run: reads only, prints what it would add) and
``link --project K --apply [--limit N]`` (adds them, for at most N units with
new edges when ``--limit`` is given, so a first live run can be one unit;
a rerun adds what is still missing).

Since the cross-source links CR the writer records a ``dcterms:references``
edge from a unit to each unit its ``Unit.linked_urls`` name when that unit
exists (``Writer._link``): a pull request -> its merge commit, a commit -> the
pull requests its message names (``(#N)``, ``Merge pull request #N``), a pull
request -> the issues its closing keywords name, a commit <-> its code
reviews, when it first writes a pass of the unit. Units written before it,
or whose target was written after them, have no edge. This verb recomputes the links of the project's units from what
the graph already holds and adds the missing edges:

* a commit (``code:`` source): ``fetchers.code.commit_links`` over its newest
  pass's stored copy (the same function the fetcher uses);
* a GitHub pull request (``github:`` source): ``fetchers.github.
  closing_issue_links`` over the description of its stored copy. Its merge
  commit is not in the copy, so pull request -> merge commit is not added
  here; the commit's own ``(#N)`` gives commit -> pull request for the same
  pair, and the pull request's edge is written the next time it is read
  with changes (a new pass; the writer links a unit only when it first
  writes a pass of it, so a replay writes nothing);
* any other unit (an issue, a code review, a document): nothing (an issue
  names no unit; a code review's commits are not in its stored copy).

A target is a unit concept of the linked url in the project's tree, whichever
source wrote it (``coverage.link_targets``); a url no unit has links nothing.
Units are read by id in pages; existing edges are read first, so a second run
adds nothing, and ``--apply`` writes only through the typed
``ResourceUpdate(references=...)``, one call per unit
with new edges: a metadata write under the unit's expected version (0 for a
unit not versioned yet; one re-read and retry on a version conflict), so no
unit gets a new version. Nothing is fetched from GitHub or git.

@module neptune_memory.backfill.link
"""
from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Optional

from neptune_memory.backfill import answers, cli, coverage, nm_lines
from neptune_memory.vocab import (
    DCTERMS_DESC, DCTERMS_IS_PART_OF, DCTERMS_SOURCE, MEMORY_RESOURCE, SKOS_NARROWER,
)

#: Units one page of :data:`UNITS` returns.
PAGE = 2000
#: Stored copies read at once (S3 reads; each copy is dropped once parsed).
READERS = 8
#: Urls per target read.
URL_BATCH = 500

#: The project's v2 unit concepts, by id, one page after ``$after``.
UNITS = (
    f"MATCH (root {{id: $project}})-[:`{SKOS_NARROWER}`*0..2]->(s) "
    f"MATCH (r:`{MEMORY_RESOURCE}`)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
    f"WHERE r.id > $after AND r.`{DCTERMS_DESC}` CONTAINS 'nm-unit v2' "
    f"RETURN DISTINCT r.id AS id, r.`{DCTERMS_SOURCE}` AS url, "
    f"r.`{DCTERMS_DESC}` AS description ORDER BY id LIMIT {PAGE}")

# ── owner lines (each passes owner_text_ok; asserted by test_bf2_link) ─────
PLANNED = ("Dry run: {n} links between items would be added ({kinds}), on {units} items; "
           "no item gets a new version. Nothing was written. Run this again with --apply "
           "to add them.")
ADDED = "{n} links between items were added ({kinds})."
ADDED_SOME = "{n} links between items were added; {left} are left for the next run."
NONE_NEW = "Every link between items this project's copies name is already there."
UNREAD = "{n} items have no saved copy yet, so their links were not looked for."
NO_TARGET = "{n} links name an item this project has not read yet; they were left out."
PARTLY = ("{n} links could not be added. Run this again; it adds only what is "
          "still missing.")


@dataclass
class Plan:
    """What :func:`plan` found."""

    #: src unit id -> sorted new target ids.
    edges: dict = field(default_factory=dict)
    #: "<kind> -> <kind>" -> count of new edges.
    kinds: dict = field(default_factory=dict)
    units: int = 0
    #: Units whose newest pass has no stored copy (or none could be read).
    unread: int = 0
    #: Linked urls no unit has.
    no_target: int = 0
    #: Edges already in the graph.
    existing: int = 0

    @property
    def count(self) -> int:
        return sum(len(v) for v in self.edges.values())

    @property
    def writes(self) -> int:
        """Units ``--apply`` writes (one ``ResourceUpdate`` each, a metadata
        write: none of them gets a new version)."""
        return len(self.edges)


def url_kind(url: Optional[str]) -> str:
    """The kind of item a unit url names, for the counts."""
    u = url or ""
    if "/pull/" in u:
        return "pull request"
    if "/issues/" in u:
        return "issue"
    if "/commit/" in u:
        return "commit"
    return "document"


def unit_links(source_key: str, url: str, text: str) -> list:
    """The urls a unit's stored copy names, by its source's family (see the
    module docstring)."""
    from neptune_memory.backfill.fetchers import code, github
    if source_key.startswith("code:"):
        return code.commit_links(text, source_key[len("code:"):])
    if source_key.startswith("github:") and "/pull/" in (url or ""):
        repo = code.github_repo(source_key[len("github:"):])
        if repo:
            return github.closing_issue_links(github.stored_description(text), repo)
    return []


def _wants_copy(source_key: str, url: str) -> bool:
    return source_key.startswith("code:") or (source_key.startswith("github:")
                                              and "/pull/" in (url or ""))


def list_units(read, project: str) -> list:
    """``[{id, url, source_key, unit_key}]`` of the project's v2 unit concepts."""
    out, after = [], ""
    while True:
        rows = read(UNITS, {"project": project, "after": after}) or []
        for r in rows:
            line = nm_lines.parse(r.get("description"))
            if getattr(line, "kind", None) == "nm-unit" and line.fields.get("source_key"):
                out.append({"id": r["id"], "url": r.get("url"),
                            "source_key": line.fields["source_key"],
                            "unit_key": line.fields.get("unit_key")})
        if len(rows) < PAGE:
            return out
        after = rows[-1]["id"]


def plan(store, project: str, *, err=None) -> Plan:
    """The edges the project's units name that are not in the graph yet.
    Reads only."""
    err = err or sys.stderr
    read = store.read
    units = list_units(read, project)
    p = Plan(units=len(units))
    todo = [u for u in units if _wants_copy(u["source_key"], u["url"])]
    newest: dict = {}
    for i in range(0, len(todo), coverage.BATCH):
        newest.update(coverage.newest_passes(read, [u["id"] for u in todo[i:i + coverage.BATCH]]))

    def links_of(u):
        pas = newest.get(u["id"])
        if pas is None:
            return u, None
        try:
            text = store.body_text(pas["id"])
            return u, (None if text is None else unit_links(u["source_key"], u["url"], text))
        except Exception as exc:  # noqa: BLE001 — counted as unread, the run goes on
            # A copy that cannot be read or parsed.
            print(f"[bf2-link] copy of {u['id']} not read: {type(exc).__name__}", file=err)
            return u, None

    want: dict = {}
    with ThreadPoolExecutor(max_workers=READERS) as pool:
        for n, (u, links) in enumerate(pool.map(links_of, todo), 1):
            if links is None:
                p.unread += 1
            elif links:
                want[u["id"]] = (u["url"], [x for x in links if x != u["url"]])
            if n % 1000 == 0:
                print(f"[bf2-link] {n}/{len(todo)} copies read", file=err, flush=True)
    urls = sorted({x for _, xs in want.values() for x in xs})
    found: dict = {}
    for i in range(0, len(urls), URL_BATCH):
        found.update(store.link_targets(project, urls[i:i + URL_BATCH]))
    url_of = {u["id"]: u["url"] for u in units}
    edges = {}
    for src, (_, xs) in want.items():
        p.no_target += sum(1 for x in set(xs) if not found.get(x))
        tgts = sorted({t for x in xs for t in found.get(x, ()) if t != src})
        if tgts:
            edges[src] = tgts
    have = store.references(sorted(edges)) if edges else {}
    target_url = {t: x for x, ts in found.items() for t in ts}
    for src, tgts in edges.items():
        new = [t for t in tgts if t not in have.get(src, ())]
        p.existing += len(tgts) - len(new)
        if new:
            p.edges[src] = new
            for t in new:
                k = f"{url_kind(url_of.get(src))} to {url_kind(target_url.get(t))}"
                p.kinds[k] = p.kinds.get(k, 0) + 1
    return p


def apply(store, p: Plan, *, limit: Optional[int] = None, err=None) -> tuple:
    """Add the planned edges, for at most ``limit`` units (all when None), in
    unit id order. Returns (edges added, edges not added): a unit's write
    that failed, or found none of its targets any more (a target removed
    since the plan read), adds none of its edges."""
    err = err or sys.stderr
    added = failed = 0
    for n, (src, tgts) in enumerate(sorted(p.edges.items())):
        if limit is not None and n >= limit:
            break
        try:
            if store.add_references(src, tgts):
                added += len(tgts)
            else:
                failed += len(tgts)
        except Exception as exc:  # noqa: BLE001 — the rest go on; a rerun adds what is missing
            failed += len(tgts)
            print(f"[bf2-link] links of {src} not added: {type(exc).__name__}: "
                  f"{str(exc)[:200]}", file=err)
    return added, failed


def _kinds(p: Plan) -> str:
    return ", ".join(f"{k}: {v}" for k, v in sorted(p.kinds.items())) or "none"


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise cli._Usage(message)


def add_options(p) -> None:
    """``link``'s own options (its parser and ``--help``)."""
    p.add_argument("--apply", action="store_true",
                   help="add the links (without it, only show how many would be added)")
    p.add_argument("--limit", type=int, default=None,
                   help="most items whose links one run adds (default: all)")


class Deps:
    """Every graph touch of ``link``; tests override them."""

    def session(self):
        return answers.session_id()

    def store(self):
        from neptune_memory.backfill.writer import GraphStore
        return GraphStore()


def handler(ctx: cli.Context, *, deps: Deps = None) -> int:
    """``link --project K [--apply] [--limit N]``."""
    out = ctx.out
    p = _Parser(prog=f"{cli.PROG} link", add_help=False)
    add_options(p)
    try:
        a = p.parse_args(ctx.extra)
    except cli._Usage:
        cli._say(out, cli.USAGE)
        return cli.ERROR
    if a.limit is not None and a.limit < 1:
        cli._say(out, cli.USAGE)
        return cli.ERROR
    d = deps or Deps()
    if a.apply and not d.session():
        cli._say(out, answers.NO_SESSION)
        return cli.ERROR
    store = d.store()
    got = plan(store, ctx.scope_iri)
    if got.unread:
        cli._say(out, UNREAD.format(n=got.unread))
    if got.no_target:
        cli._say(out, NO_TARGET.format(n=got.no_target))
    if not got.count:
        cli._say(out, NONE_NEW)
        return cli.OK
    if not a.apply:
        cli._say(out, PLANNED.format(n=got.count, kinds=_kinds(got), units=got.writes))
        return cli.OK
    added, failed = apply(store, got, limit=a.limit)
    if failed:
        cli._say(out, PARTLY.format(n=failed))
        return cli.ERROR
    if added < got.count - failed:
        # ``--limit`` left units for the next run.
        cli._say(out, ADDED_SOME.format(n=added, left=got.count - added))
        return cli.OK
    cli._say(out, ADDED.format(n=added, kinds=_kinds(got)))
    return cli.OK


__all__ = ["Plan", "plan", "apply", "handler", "add_options", "unit_links", "url_kind",
           "list_units", "UNITS"]
