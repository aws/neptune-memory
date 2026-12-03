# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 ``enrich``: the enrich-only pass over units already read (cross-source links CR).

``enrich --project K [--plan]`` (a dry run: graph reads only, no model call;
prints how many units would get an enrich pass) and ``enrich --project K
--apply [--limit N] [--plan]`` (runs it for at most N units, default
:data:`LIMIT`).

Since the cross-source links CR a unit is shown the claim chains of the units
it links to as a handle table, and may attach a reason, a weighed option or a
follow-up question to one of them (``enriches``; ``Writer._enrich``). A unit
read before the CR was never shown them, and a new pull request or issue read
since then was shown only the units its own ``linked_urls`` name. This verb
gives each GitHub pull request and issue already read one enrich-only pass
(``Writer.enrich``), so a pull request read before its commits were linked
still adds the reason a commit lacked.

* Candidates: the project's GitHub units (``github:`` sources) whose newest
  pass is stamped (read and written, under its own ``gen``), has no enrich
  stamp of this generation (``records.enrich_stamp_id``), and whose
  construal record was not shown a handle table already (a record written
  since the CR with linked claims carries ``targets``; reading it again
  would add its reasons twice).
* Their linked units: the units joined to them by ``dcterms:references`` in
  either direction (``link --apply`` adds the edges of units already read).
  ``--plan`` also counts the links ``link`` would add (``link.plan``), which
  reads every unit's stored copy; without it a run reads only the graph's
  edges and the GitHub units' own records, so repeated ``--apply --limit``
  runs stay cheap.
* A candidate whose linked units' newest stamped passes recorded no claim
  chain (``coverage.linked_claims``, its own claims left out) needs no pass
  and is not counted.

Commits are not candidates: a commit read before its pull request is
enriched by the pull request's pass, which is shown the commit's claims.
``--apply`` writes only through the writer's typed tools (``CreateEntity``,
``ResourceUpdate`` is not used: an enrich pass has no body of its own) and
each unit's record and stamp make a rerun skip it, so the verb is bounded
(``--limit``) and resumable. It needs the session file and the project's
pin at template ``construal.ENRICH_TEMPLATE`` or newer (rule 15 of its
construal rules is the enrich rule; an older pin is refused).

``--limit`` counts the units sent to the model. A unit refused before that
(no saved copy, a source no longer registered, no linked claims left) does
not use the limit, so the same failing units at the head of the list cannot
take every run's budget; each is printed on stderr with its reason, every
run, and counted in the run's last lines.

@module neptune_memory.backfill.enrich
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import sys
from dataclasses import dataclass, field
from typing import Optional

from neptune_memory.backfill import answers, cli, coverage, link as L
from neptune_memory.vocab import (
    DCTERMS_REFERENCES, DCTERMS_SOURCE, DCTERMS_TITLE, MEMORY_COMPONENT, RDFS_LABEL, SKOS_NARROWER,
)

#: Most units one ``--apply`` run enriches.
LIMIT = 20
#: Units per writer call (one model batch at most).
CHUNK = 6

#: A unit's linked units, either direction, with their urls.
NEIGHBOURS = (
    f"MATCH (a)-[:`{DCTERMS_REFERENCES}`]-(b) WHERE a.id IN $ids "
    f"RETURN DISTINCT a.id AS src, b.id AS id, b.`{DCTERMS_SOURCE}` AS url "
    f"LIMIT {coverage.REFERENCES_LIMIT + 1}")
#: The project's harvested scope (read-only; the work task ensures it).
HARVESTED = (
    f"MATCH (root {{id: $project}})-[:`{SKOS_NARROWER}`]->(s:`{MEMORY_COMPONENT}`) "
    f"WHERE s.`{RDFS_LABEL}` = 'harvested' RETURN s.id AS id ORDER BY id LIMIT 1")
#: The titles of ``$ids`` (unit concepts).
TITLES = f"MATCH (r) WHERE r.id IN $ids RETURN r.id AS id, r.`{DCTERMS_TITLE}` AS title"

# ── owner lines (each passes owner_text_ok; asserted by test_bf2_enrich) ───
PLANNED = ("Dry run: {n} items already read would get one more reading to add to the items "
           "they link to ({kinds}). Nothing was written and the assistant was not asked. "
           "Run this again with --apply to do it.")
DONE = "{n} items were read again to add to the items they link to; {left} are left."
NONE_TO_DO = "No item already read has linked items with saved decisions to add to."
#: Without ``--plan`` only links already added count (``link --apply``).
LINKS_ONLY = ("Only links already added were counted. Run link with --apply first, or run "
              "this with --plan to count the links it would add.")
FAILED = ("{n} items could not be read again; they are tried on the next run.")
NOTHING_LINKED = ("{n} items had nothing left to add to once read again; they are tried on "
                  "the next run.")
NO_HARVESTED = "This project has nothing read yet, so there is nothing to add to."
NO_PIN = ("This project's backfill procedure is not set up for this version, so nothing was "
          "read again. Set it up with pin, then retry.")
#: A v2 pin older than the template whose rules carry the enrich rule.
OLD_PIN = ("This project's backfill procedure is older than this step needs, so nothing was "
           "read again. Set it up again with pin, then retry.")
STOPPED = ("The items could not be read again, so nothing more was written. Run this again; "
           "it goes on from the last item written.")
#: Another ``enrich --apply`` of the project holds this computer's run lock.
BUSY = ("Another reading of this project's items is running on this computer, so nothing "
        "was read again. Run this again when it ends.")


class NotReady(RuntimeError):
    """``--apply`` cannot start: the owner line says why."""


class Busy(RuntimeError):
    """Another ``enrich --apply`` of the project runs on this computer."""


@contextlib.contextmanager
def run_lock(path):
    """One ``enrich --apply`` of a project at a time on this computer: an
    ``fcntl`` lock on ``path``, not waited for. The resume branch of
    ``Writer.enrich`` relies on it (a record without its stamp is a stopped
    run's, not a live one's). Runs on two computers are not serialised (no
    graph lease); the SOP says to run it from one.

    @raises Busy when another process holds it
    """
    path = os.fspath(path)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    if os.path.islink(path):
        raise OSError("refusing a symlinked run lock: " + path)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy(BUSY) from None
        yield
    finally:
        os.close(fd)


@dataclass
class Candidates:
    """What :func:`candidates` found."""

    #: ``[{id, url, source_key, unit_key, pass, rev, sha256, linked: [url]}]``
    units: list = field(default_factory=list)
    #: "pull request" / "issue" -> count of :attr:`units`
    kinds: dict = field(default_factory=dict)
    github: int = 0
    unstamped: int = 0
    enriched: int = 0
    #: Read since the CR with their linked claims shown (no pass needed).
    shown: int = 0
    no_claims: int = 0


def harvested(read, project: str) -> Optional[str]:
    rows = read(HARVESTED, {"project": project}) or []
    return rows[0]["id"] if rows else None


def candidates(store, project: str, *, plan: Optional[L.Plan] = None, err=None) -> Candidates:
    """The GitHub units that would get an enrich pass. Reads only; no model call.

    @param plan ``link.plan``'s result: its edges count as links too (the
        ``--plan`` option). None: only the graph's ``dcterms:references``
        edges count, and no stored unit copy is read
    """
    from neptune_memory.backfill import records as R
    err = err or sys.stderr
    read = store.read
    out = Candidates()
    every_unit = L.list_units(read, project)
    url_of = {u["id"]: u["url"] for u in every_unit}
    units = [u for u in every_unit if u["source_key"].startswith("github:")]
    out.github = len(units)
    if not units:
        return out
    harv = harvested(read, project)
    if harv is None:
        return out
    newest: dict = {}
    for i in range(0, len(units), coverage.BATCH):
        newest.update(coverage.newest_passes(read, [u["id"] for u in units[i:i + coverage.BATCH]]))
    stamps = {}
    for u in units:
        p = newest.get(u["id"])
        if p is not None:
            g = _gen(p)
            stamps[u["id"]] = (store.resolve(R.stamp_id(p["id"], g)),
                               store.resolve(R.enrich_stamp_id(p["id"], R.ENRICH_GEN)))
    present = store.present([i for pair in stamps.values() for i in pair]) if stamps else {}
    ready = []
    for u in units:
        pair = stamps.get(u["id"])
        if pair is None or pair[0] not in present:
            out.unstamped += 1
        elif pair[1] in present:
            out.enriched += 1
        elif _shown_table(store, newest[u["id"]]):
            out.shown += 1
        else:
            ready.append(dict(u, **{"pass": newest[u["id"]]["id"],
                                    "rev": newest[u["id"]]["rev"],
                                    "gen": _gen(newest[u["id"]]),
                                    "sha256": newest[u["id"]]["sha256"]}))
    if not ready:
        return out
    linked: dict = {u["id"]: set() for u in ready}
    ids = list(linked)
    for i in range(0, len(ids), coverage.BATCH):
        for r in read(NEIGHBOURS, {"ids": ids[i:i + coverage.BATCH]}) or []:
            if r.get("url"):
                linked[r["src"]].add(r["url"])
    # The edges ``link`` would add, either direction (``--plan``).
    for src, tgts in (plan.edges.items() if plan is not None else ()):
        for t in tgts:
            if src in linked and url_of.get(t):
                linked[src].add(url_of[t])
            if t in linked and url_of.get(src):
                linked[t].add(url_of[src])
    scopes = [harv, project]
    # The linked units' newest stamped passes, read once for every url (not
    # once per candidate).
    every_url = sorted({x for us in linked.values() for x in us})
    passes: dict = {}
    skip: set = set()
    for i in range(0, len(every_url), L.URL_BATCH):
        batch = coverage.stamped_passes(read, store.resolve, project,
                                        every_url[i:i + L.URL_BATCH])
        # Each batch carries its own skip list: keep them all, not only the last batch's.
        skip |= set(batch.pop(coverage.SKIP, ()))
        passes.update(batch)
    if passes:
        passes[coverage.SKIP] = sorted(skip)
    for u in ready:
        urls = sorted(x for x in linked[u["id"]] if x != u["url"])
        # The unit's own Issues and Positions are left out, as the writer's
        # table leaves them out (``Writer._table``): a unit whose only linked
        # claims are its own would be asked for nothing.
        if not urls or not coverage.linked_claims(read, store.resolve, project, scopes, urls,
                                                  u["id"], passes=passes):
            out.no_claims += 1
            continue
        kind = L.url_kind(u["url"])
        out.kinds[kind] = out.kinds.get(kind, 0) + 1
        out.units.append(dict(u, linked=urls))
    return out


def _gen(pas: dict) -> int:
    try:
        return int(pas.get("gen") or 0)
    except (TypeError, ValueError):
        return 0


def _shown_table(store, pas: dict) -> bool:
    """True when the pass's construal record was written with a handle table
    (its stored JSON carries ``targets``, ``records.construal_json``). An
    unreadable record is not: the unit is a candidate, as before."""
    from neptune_memory.backfill import records as R
    try:
        rec = store.record(store.resolve(R.construal_id(pas["id"], _gen(pas))))
        if not rec or not str(rec.get("source") or "").startswith("s3://"):
            return False
        doc = json.loads(store.load_json(rec["source"]).decode("utf-8"))
        return isinstance(doc, dict) and "targets" in doc
    except Exception:  # noqa: BLE001 — a candidate; the writer's own reads decide
        return False


def _kinds(c: Candidates) -> str:
    return ", ".join(f"{k}: {v}" for k, v in sorted(c.kinds.items())) or "none"


@dataclass
class Outcome:
    """What :func:`run` did."""

    enriched: int = 0
    #: Units that failed (refused before the model, or after it), each named
    #: on stderr with its reason.
    failed: int = 0
    #: Units whose linked units had nothing left to add to once read again
    #: (``Writer.enrich``'s ``"no linked claims"``): no model call, no stamp.
    no_claims: int = 0
    #: Units sent to the model (what ``--limit`` counts).
    asked: int = 0


def _say_skip(err, what: str, why) -> None:
    print(f"[bf2-enrich] {what}: not read again: {why}", file=err, flush=True)


def pinned_rules(deps, project: str) -> str:
    """The project's pinned construal rules, when its pin can run an enrich
    pass (v2, template ``construal.ENRICH_TEMPLATE`` or newer, rules with the
    enrich rule).

    @raises NotReady otherwise
    """
    from neptune_memory.backfill import construal as C
    from neptune_memory.backfill import pin as pins
    from neptune_memory.backfill.executor import _PIN_BODY
    pin = deps.pin(project)
    if not getattr(pin, "pinned", False) or not getattr(pin, "v2", False):
        raise NotReady(NO_PIN)
    rows = deps.read(_PIN_BODY, {"vid": deps.resolve(pin.version_id)}) or []
    rules = pins.rules_block(rows[0].get("body") if rows else "")
    if rules is None:
        raise NotReady(NO_PIN)
    tv = getattr(pin, "template_version", None)
    if not isinstance(tv, int) or isinstance(tv, bool) or tv < C.ENRICH_TEMPLATE \
            or not C.rules_enrich(rules):
        # The enrich method is the pinned rules' rule 15 (template 17): an
        # older pin would be shown handles with no rule for them.
        raise NotReady(OLD_PIN)
    return rules


def run(deps, store, project: str, todo: list, *, limit: Optional[int] = None,
        err=None, rules: Optional[str] = None) -> Outcome:
    """Run the enrich pass over ``todo`` (``Candidates.units``, in order)
    until ``limit`` units were sent to the model (all of them when None). A
    unit refused before the model does not count against ``limit``; every
    unit not enriched is printed on stderr with its reason.

    @param rules :func:`pinned_rules` already read (read here when None)
    @raises NotReady when the pin is not v2 or is older than
        ``construal.ENRICH_TEMPLATE`` (its rules carry no enrich rule)
    """
    from neptune_memory.backfill import records as R
    from neptune_memory.backfill.units import Unit, UnitRef
    from neptune_memory.backfill.writer import Staged, UnitResult, Writer
    err = err or sys.stderr
    if rules is None:
        rules = pinned_rules(deps, project)
    reg = deps.registry(project)
    entries = {s["source_key"]: s for s in reg.sources}
    construer = deps.construer()
    harv = harvested(store.read, project)
    titles = {r["id"]: r.get("title") for r in store.read(TITLES, {"ids": [u["id"] for u in todo]})
              or []}
    by_source: dict = {}
    for u in todo:
        # One writer per source and pass generation (its ids carry ctx.g).
        by_source.setdefault((u["source_key"], u.get("gen", 0)), []).append(u)
    out = Outcome()
    tags = deps.tags()

    def room() -> bool:
        return limit is None or out.asked < limit

    for (key, gen), units in sorted(by_source.items()):
        if not room():
            break
        entry = entries.get(key)
        if entry is None or not key.startswith("github:"):
            for u in units:
                out.failed += 1
                _say_skip(err, u["id"], f"its source {key} is not registered in this project")
            continue
        ctx = R.Context(project=project, harvested=harv, registration=entry["_iri"],
                        source_key=key, tags=tags, g=gen)
        w = Writer(store, ctx, construer=construer, rules=rules)
        root = key[len("github:"):]
        i = 0
        while i < len(units) and room():
            # At most what the limit has left, so one chunk never passes it.
            n = CHUNK if limit is None else min(CHUNK, limit - out.asked)
            chunk, i = units[i:i + n], i + n
            staged = []
            for u in chunk:
                try:
                    if not str(u.get("unit_key") or "").startswith(key + ":"):
                        raise ValueError("the unit's line names another source")
                    unit_id = u["unit_key"][len(key) + 1:]
                    body = store.body_text(u["pass"])
                    if body is None:
                        raise ValueError("no saved copy")
                    title = titles.get(u["id"]) or u["url"]
                    unit = Unit(ref=UnitRef(adapter="github", root_id=root, unit_id=unit_id,
                                            rev=int(u["rev"])),
                                canonical_url=u["url"], title=title, body=body, complete=True,
                                linked_urls=list(u["linked"]))
                except Exception as exc:  # noqa: BLE001 — this unit only; the rest go on
                    out.failed += 1
                    _say_skip(err, u["id"], f"{type(exc).__name__}: {str(exc)[:200]}")
                    continue
                staged.append(Staged(unit, u["id"], u["pass"], u["sha256"], body,
                                     R.CitationContext(where=title, link=u["url"]),
                                     UnitResult(unit.ref.key)))
            for res in w.enrich(staged):
                out.asked += int(res.asked)
                if res.construed:
                    out.enriched += 1
                elif res.skipped == "enriched":
                    continue
                elif res.skipped == "no linked claims":
                    out.no_claims += 1
                    _say_skip(err, res.unit_key, "its linked items have nothing left to add to")
                else:
                    out.failed += 1
                    why = res.blocked if res.blocked is not None else res.skipped
                    _say_skip(err, res.unit_key, why)
    return out


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise cli._Usage(message)


def add_options(p) -> None:
    """``enrich``'s own options (its parser and ``--help``)."""
    p.add_argument("--apply", action="store_true",
                   help="read the items again (without it, only count them; nothing is asked)")
    p.add_argument("--limit", type=int, default=LIMIT,
                   help=f"most items one run asks the assistant about (default {LIMIT})")
    p.add_argument("--plan", action="store_true",
                   help="also use the links that link would add (reads every saved copy; "
                        "without it only links already added are used)")


class Deps:
    """Every graph and model touch of ``enrich``; tests override them."""

    def session(self):
        return answers.session_id()

    def store(self):
        from neptune_memory.backfill.writer import GraphStore
        return GraphStore()

    def executor(self):
        from neptune_memory.backfill.executor import Deps as ExecDeps
        return ExecDeps()

    def lock(self, project: str):
        """:func:`run_lock` on a file beside the project's status file."""
        from neptune_memory.backfill import local_status
        p = local_status.path(project)
        return run_lock(p.with_name(p.stem + ".enrich.lock"))


def handler(ctx: cli.Context, *, deps: Deps = None) -> int:
    """``enrich --project K [--apply] [--limit N] [--plan]``."""
    out = ctx.out
    p = _Parser(prog=f"{cli.PROG} enrich", add_help=False)
    add_options(p)
    try:
        a = p.parse_args(ctx.extra)
    except cli._Usage:
        cli._say(out, cli.USAGE)
        return cli.ERROR
    if a.limit < 1:
        cli._say(out, cli.USAGE)
        return cli.ERROR
    d = deps or Deps()
    if a.apply and not d.session():
        cli._say(out, answers.NO_SESSION)
        return cli.ERROR
    store = d.store()
    if harvested(store.read, ctx.scope_iri) is None:
        cli._say(out, NO_HARVESTED)
        return cli.OK
    if not a.apply:
        return _dry_run(out, store, ctx.scope_iri, a.plan)
    try:
        with d.lock(ctx.scope_iri):
            return _apply(out, d, store, ctx.scope_iri, a)
    except Busy as exc:
        cli._say(out, str(exc))
        return cli.ERROR


def _dry_run(out, store, project: str, with_plan: bool) -> int:
    plan = L.plan(store, project) if with_plan else None
    found = candidates(store, project, plan=plan)
    if found.units:
        cli._say(out, PLANNED.format(n=len(found.units), kinds=_kinds(found)))
    else:
        cli._say(out, NONE_TO_DO)
    if not with_plan:
        cli._say(out, LINKS_ONLY)
    return cli.OK


def _apply(out, d: Deps, store, project: str, a) -> int:
    ex = d.executor()
    try:
        # The pin first: an old pin is refused before the candidate reads.
        rules = pinned_rules(ex, project)
        plan = L.plan(store, project) if a.plan else None
        found = candidates(store, project, plan=plan)
        if not found.units:
            cli._say(out, NONE_TO_DO)
            return cli.OK
        got = run(ex, store, project, found.units, limit=a.limit, rules=rules)
    except NotReady as exc:
        cli._say(out, str(exc))
        return cli.ERROR
    except Exception as exc:  # noqa: BLE001 — one plain line; what was written stays
        from neptune_memory.backfill.redaction import RedactionUnavailable
        from neptune_memory.graph import LeaseLost
        if isinstance(exc, (RedactionUnavailable, LeaseLost)):
            raise
        print(f"[bf2-enrich] stopped: {type(exc).__name__}: {str(exc)[:300]}", file=sys.stderr)
        cli._say(out, STOPPED)
        return cli.ERROR
    cli._say(out, DONE.format(n=got.enriched, left=len(found.units) - got.enriched))
    if got.no_claims:
        cli._say(out, NOTHING_LINKED.format(n=got.no_claims))
    if got.failed:
        cli._say(out, FAILED.format(n=got.failed))
        return cli.ERROR
    return cli.OK


__all__ = ["Candidates", "Outcome", "Busy", "candidates", "pinned_rules", "run", "run_lock",
           "handler", "add_options", "NEIGHBOURS"]
