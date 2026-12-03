# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 record shapes: ids, JSON-LD documents and description lines (design R24, §4.6).

Pure: no graph access, no model. The writer (``writer.py``) sends what this
module builds; the coverage reads (``coverage.py``) re-derive the same ids.

Every record is an existing type (``memory:Resource``, ``ibis:Issue``,
``ibis:Position``, ``ibis:Argument``, ``memory:Evidence``); no new label,
property or edge is introduced. Ids are deterministic, so a replay or a
second writer lands on the same node and 5-guard's explicit-``@id`` MERGE
guard makes the create exactly-once:

* unit concept  ``resource/R-<local_id(output_scope, source_key, unit_key)>``
* pass record   ``resource/R-<local_id(unit_iri, rev, sha256)>``
* construal     ``resource/R-<local_id(pass_iri, "construal", g)>``
* construed stamp ``resource/R-<local_id(pass_iri, "construed", g)>``
* manifest      ``resource/R-<local_id(run_scope, source_key, "manifest")>``
* claims        ``issue/I-<local_id(pass_iri, g, k, "iss")>``,
  ``position/P-<local_id(pass_iri, g, k, j, "pos")>``,
  ``argument/A-<local_id(pass_iri, g, k, j, "arg")>``,
  ``evidence/EV-<local_id(pass_iri, g, k, j, "ev")>`` for an argument's first
  citation and ``evidence/EV-<local_id(pass_iri, g, k, j, "ev", c)>`` for its
  citation ``c`` >= 2 (every citation is Evidence)

``k`` is the 1-based claim ordinal in the stored construal (decisions first,
then open issues, each in the stored order); ``j`` is the 1-based position
of the claim (a decision's adopted answer is ``j = 1``, and its rejected
alternatives, are ``j >= 2`` in stored order). Ids never derive
from model text: the stored construal record fixes the ordinals (R24 item 1).
An argument is written ``ibis:supports`` or ``ibis:opposes`` by the stance
the model gave it; a rejected option's argument keeps its stance too (architecture review M4: forcing ``opposes`` there would invert a true
reason for the option, "B was faster, but we chose A for cost").

A pass some of whose pieces could not be read has its construal
record name them (``gaps``); a later run reads those pieces only and stores
their claims in a fill record ``resource/R-<local_id(pass_iri, "construal",
g, "fill", n)>`` whose claim ordinals continue after the earlier records'.

A claim's ``dcterms:description`` is its plain text. Its
provenance is on edges: ``prov:wasDerivedFrom`` to the construal record, whose
``nm-construal`` line names the pass and generation; ``k`` and the node kind
are fixed by the deterministic id and the node's type. Claims written by an
older version start with a ``[pass <hex> g<n> claim <k> node <x>]`` marker, which
``coverage.prior_claims`` still drops when it reads them.

Every harvested string a record carries has already passed
``redact_harvested`` in :func:`redacted_construal` /
the writer; this module never sees raw harvested text it would write.

@module neptune_memory.backfill.records
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, replace as _replace
from datetime import datetime, timezone
from typing import Callable, Optional, Sequence

from neptune_memory.backfill import nm_lines
from neptune_memory.bootstrap_engine import local_id

#: Tag labels the records reference (``tags.py``); resolved to IRIs by
#: the caller's tag preflight, never matched by label (design §4.6 Tags).
TAG_UNIT = "backfill-unit"
TAG_PASS = "backfill-pass"
TAG_CONSTRUAL = "backfill-construal"
TAG_CONSTRUED = "backfill-construed"
TAG_DERIVED = "backfill-derived"
TAG_MANIFEST = "backfill-manifest"

STATUS_OPEN = "http://aws.amazon.com/neptune/memory/vocab#status-open"
STATUS_EXPLORING = "http://aws.amazon.com/neptune/memory/vocab#status-exploring"
STATUS_REJECTED = "http://aws.amazon.com/neptune/memory/vocab#status-rejected"

#: Every free-text field the writer stores, each passed through the
#: harvested redactor once (R38; test_bf2_redaction).
WRITER_TEXT_FIELDS = ("title", "body", "question", "answer", "position", "claim", "warrant",
                      "rebuttal", "quote", "citation_who", "citation_alias", "citation_where",
                      "citation_when")

#: Evidence relevance for a construal citation (``memory:relevance``).
RELEVANCE = "high"


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ── git's shortened object ids in a code body ──────────────────────────────

#: A ``git show`` blob-id line: ``index <old>..<new>`` with an optional file
#: mode, or a combined diff's ``index <a>,<b>..<c>``. The code fetcher's
#: header prints the full commit id (``%H``), so these are the only lines of
#: its text where git may shorten an object id. git shortens to at least 7
#: characters unless ``core.abbrev`` is set lower, and lengthens the
#: shortening as the repository grows (valkey-github, 2026-11-29: 8 became 9).
_INDEX_LINE = re.compile(
    r"^(index )([0-9a-f]{4,40}(?:,[0-9a-f]{4,40})*)(\.\.)([0-9a-f]{4,40})((?: [0-7]{6})?)$",
    re.MULTILINE)
_HEX = re.compile(r"[0-9a-f]{4,40}")
#: The length :func:`normalise_code_body` cuts every blob id to: git's
#: shortest automatic shortening, so any copy it printed has at least this.
CANON_ABBREV = 7


def _cut_ids(text: str, n: int) -> str:
    """``text`` with every object id of its ``index`` lines cut to at most
    ``n`` characters; every other character unchanged."""
    def line(m):
        ids = _HEX.sub(lambda h: h.group(0)[:n], m.group(2) + m.group(3) + m.group(4))
        return m.group(1) + ids + m.group(5)
    return _INDEX_LINE.sub(line, text)


def normalise_code_body(text: str) -> str:
    """A code unit's body with git's shortened object ids made canonical.

    Two ``git show`` texts of one commit can differ only in how far git
    shortened the blob ids of its ``index`` lines: the shortening grows with
    the repository, and ``--full-index`` prints them whole. Each id is cut to
    :data:`CANON_ABBREV` characters, so those copies normalise to the same
    text, while any other change to the text still shows. For comparing two
    reads of the same commit only (the pass keeps the exact text it read).
    """
    return _cut_ids(text, CANON_ABBREV)


def ids_could_explain(text: str, nbytes: int) -> bool:
    """Whether a copy of ``nbytes`` bytes can differ from ``text`` in its
    ``index`` lines' blob ids only: its length lies between ``text`` with
    every id cut to :data:`CANON_ABBREV` characters and that plus every id
    whole. Lets the writer refuse most changed texts without reading the
    stored copy (the R26 guard reads no S3 object for them, PERF C-H2)."""
    ids = sum(len(_HEX.findall(m.group(2) + m.group(3) + m.group(4)))
              for m in _INDEX_LINE.finditer(text))
    if not ids:
        return False
    low = len(normalise_code_body(text).encode("utf-8"))
    return low <= nbytes <= low + (40 - CANON_ABBREV) * ids


def same_code_body(text: str, sha: str) -> Optional[str]:
    """The text whose sha256 is ``sha`` that ``text`` gives when its blob ids
    are shortened, or None when there is none.

    A pass stores only its body's hash; a pass whose first version was never
    written has no copy to compare. So a re-read of the same commit is tried
    with its ``index`` ids cut to each length from :data:`CANON_ABBREV` up:
    a match is byte for byte the text the pass was made from. It cannot find
    a copy in which git lengthened one id more than the others (an id that
    was ambiguous at the shorter length); the caller then compares with the
    stored copy, when there is one (:func:`normalise_code_body`).
    """
    prev = None
    for n in range(CANON_ABBREV, 41):
        cut = _cut_ids(text, n)
        if cut == prev:
            break  # no id is longer than n - 1: every longer cut is this text
        if sha256_text(cut) == sha:
            return cut
        prev = cut
    return None


# ── ids ────────────────────────────────────────────────────────────────────

def unit_id(output_scope: str, source_key: str, unit_key: str) -> str:
    """The v2-minted unit concept id; the output scope is in it, so two
    projects that share a source never share a concept (STM A-2)."""
    return "resource/" + local_id("R-", output_scope, source_key, unit_key)


def pass_id(unit_iri: str, rev, sha: str) -> str:
    return "resource/" + local_id("R-", unit_iri, str(rev), sha)


def construal_id(pass_iri: str, g: int = 0) -> str:
    return "resource/" + local_id("R-", pass_iri, "construal", str(g))


def fill_id(pass_iri: str, g: int, n: int) -> str:
    """The ``n``-th fill record of a pass: the claims of pieces an
    earlier record of the pass named as unread (``gaps``)."""
    return "resource/" + local_id("R-", pass_iri, "construal", str(g), "fill", str(n))


def stamp_id(pass_iri: str, g: int = 0) -> str:
    return "resource/" + local_id("R-", pass_iri, "construed", str(g))


#: The enrichment generation the ``enrich`` verb and ``Writer.enrich`` use
#: (cross-source links CR): one per pass so far.
ENRICH_GEN = 1


def enrich_id(pass_iri: str, e: int = 1) -> str:
    """The ``e``-th enrich-only record of a pass (cross-source links CR):
    what a unit read before adds to its linked units' claims."""
    return "resource/" + local_id("R-", pass_iri, "enrich", str(e))


def enrich_stamp_id(pass_iri: str, e: int = 1) -> str:
    """The stamp written once the ``e``-th enrich-only pass's claims are."""
    return "resource/" + local_id("R-", pass_iri, "enriched", str(e))


def enrich_salt(e: int = 1) -> str:
    """The ``g`` the claims of an enrich-only pass are planned with, so their
    ids never meet the pass's own claims' (``plan_claims``)."""
    return f"enrich-{e}"


def manifest_id(run_scope: str, source_key: str) -> str:
    return "resource/" + local_id("R-", run_scope, source_key, "manifest")


# ── claims ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class PositionPlan:
    """One Position with its Argument and Evidence (parent-first order).

    ``evidences`` and ``quotes`` hold one Evidence id and quote per citation of
    the argument, in order. ``evidence`` and ``quote`` are the first of each.
    """

    j: int
    position: str
    argument: Optional[str]
    evidences: tuple
    text: str
    claim: Optional[str]
    warrant: Optional[str]
    qualifier: Optional[str]
    rebuttal: Optional[str]
    quotes: tuple
    #: ``supports`` or ``opposes``: the edge the Argument is
    #: written with (``ibis:supports`` / ``ibis:opposes``).
    stance: str = "supports"
    #: ``position`` is a linked unit's Position (cross-source links CR, an
    #: ``enriches`` reason): only this plan's Argument and Evidence are
    #: written, onto it.
    foreign: bool = False
    #: The linked unit's Issue this plan's own Position responds to (an
    #: option weighed for it); written rejected. None: the claim's own Issue.
    on_issue: Optional[str] = None

    @property
    def evidence(self) -> str:
        return self.evidences[0]

    @property
    def quote(self) -> str:
        return self.quotes[0]

    def node_ids(self) -> list:
        """The Position, then its Argument and Evidence when it has them (a
        rejected alternative the unit gives no reason for has neither). A
        ``foreign`` plan's Position is another unit's: its own ids only."""
        own = [self.argument, *self.evidences] if self.argument else []
        return own if self.foreign else [self.position] + own


@dataclass(frozen=True)
class ClaimPlan:
    """One claim of a pass: an Issue and its positions; a decision also
    resolves the Issue (adopting its first Position; ``IBISResolveIssue``
    rejects the others, the decision's rejected alternatives) and
    gets a Decision."""

    k: int
    kind: str           # "decision" | "issue" | "reason" (cross-source links CR)
    issue: str
    question: str
    answer: Optional[str]
    positions: tuple
    #: A linked unit's Issue this claim's own Issue specializes (a follow-up,
    #: ``enriches: "I<n>"``), or None.
    specializes: Optional[str] = None
    #: For a ``reason``: the linked unit's Issue whose Position it argues.
    on_issue: Optional[str] = None

    def node_ids(self) -> list:
        """This claim's own nodes. A ``reason`` (a decision that is a linked
        unit's Position, ``enriches: "I<n>.P<m>"``) has no Issue of its own:
        its Argument and Evidence, and its rejected options' own Positions."""
        out = [] if self.kind == "reason" else [self.issue]
        for p in self.positions:
            out += p.node_ids()
        return out


def plan_claims(pass_iri: str, g, unit_construal,
                full: Callable[[str], str] = lambda x: x, start: int = 0,
                targets: Optional[dict] = None) -> list:
    """The claims of one stored ``UnitConstrual``, with their ids.

    @param g The revoke generation (an int), or :func:`enrich_salt` for an
        enrich-only record: every id is salted with it
    @param unit_construal ``construal.UnitConstrual`` (already redacted)
    @param full Maps a path-form id to the full IRI the graph stores
    @param start The claims of the pass's earlier records (a fill record's
        ordinals continue after them); 0 for the construal record
    @param targets The stored record's handle -> id map (``construal.
        StoredBatch.targets``, cross-source links CR). An entry whose
        ``enriches`` handle is not in it is planned as the unit's own claim,
        so a replay depends on the stored record alone:

        * a decision naming ``I<n>.P<m>`` is a ``reason``: its Argument and
          Evidence go onto that Position, its rejected options become
          rejected Positions of that Issue; no Issue or Decision of its own;
        * a decision or open issue naming ``I<n>`` is the unit's own claim
          whose Issue ``specializes`` that Issue;
        * a rejected option naming ``I<n>`` is a rejected Position of that
          Issue; naming ``I<n>.P<m>``, its reason is an Argument on that
          Position (no Position of its own; with no reason it is not written)
    """
    targets = targets or {}
    out = []
    k = start

    def target(h):
        return full(targets[h]) if h and h in targets else None

    def is_position(h):
        return bool(h) and "." in h

    def ids(k, j, n):
        # The first citation keeps the id older passes used, so an
        # id-keyed resume of an older pass finds its Evidence.
        evs = tuple(full("evidence/" + (local_id("EV-", pass_iri, str(g), str(k), str(j), "ev")
                                        if c == 1 else
                                        local_id("EV-", pass_iri, str(g), str(k), str(j), "ev",
                                                 str(c))))
                    for c in range(1, n + 1))
        return (full("position/" + local_id("P-", pass_iri, str(g), str(k), str(j), "pos")),
                full("argument/" + local_id("A-", pass_iri, str(g), str(k), str(j), "arg")),
                evs)

    def issue(k):
        return full("issue/" + local_id("I-", pass_iri, str(g), str(k), "iss"))

    def plan(k, j, text, a):
        """One PositionPlan; ``a`` None = a position with no argument (a
        rejected alternative the unit gives no reason for)."""
        if a is None:
            pos, _arg, _evs = ids(k, j, 0)
            return PositionPlan(j, pos, None, (), text, None, None, None, None, ())
        pos, arg, evs = ids(k, j, len(a.citations))
        return PositionPlan(j, pos, arg, evs, text, a.claim, a.warrant, a.qualifier,
                            a.rebuttal, tuple(c.quote for c in a.citations), a.stance)

    def alternative(k, j, alt, on_issue):
        """A rejected option's plan, or None when it names a linked Position
        and gives no reason (nothing of its own to write)."""
        h = getattr(alt, "enriches", None)
        if is_position(h) and target(h):
            if alt.argument is None:
                return None
            return _replace(plan(k, j, alt.text, alt.argument), position=target(h), foreign=True)
        own_issue = (target(h) or on_issue) if (h and not is_position(h)) else on_issue
        q = plan(k, j, alt.text, alt.argument)
        return _replace(q, on_issue=own_issue) if own_issue else q

    for dec in unit_construal.decisions:
        k += 1
        h = getattr(dec, "enriches", None)
        if is_position(h) and target(h) and target(h.split(".", 1)[0]):
            # A reason for a linked unit's Position (cross-source links CR).
            ti = target(h.split(".", 1)[0])
            first = _replace(plan(k, 1, dec.answer, dec.argument), position=target(h),
                             foreign=True)
            alts = [alternative(k, j, a, ti) for j, a in enumerate(dec.rejected, 2)]
            out.append(ClaimPlan(k, "reason", issue(k), dec.question, dec.answer,
                                 (first, *[a for a in alts if a]), on_issue=ti))
            continue
        # j = 1 is the adopted answer (the id older passes used);
        # j >= 2 are the options the unit says were not chosen.
        plans = [plan(k, 1, dec.answer, dec.argument)]
        # A rejected option's argument keeps the stance the model gave it.
        # Forcing "opposes" here would write a true reason for an option
        # not chosen against it.
        alts = [alternative(k, j, a, None) for j, a in enumerate(dec.rejected, 2)]
        plans += [a for a in alts if a]
        spec = target(h) if (h and not is_position(h)) else None
        out.append(ClaimPlan(k, "decision", issue(k), dec.question, dec.answer, tuple(plans),
                             specializes=spec))
    for iss in unit_construal.open_issues:
        k += 1
        plans = [plan(k, j, p.text, p.argument) for j, p in enumerate(iss.positions, 1)]
        h = getattr(iss, "enriches", None)
        spec = target(h) if (h and not is_position(h)) else None
        out.append(ClaimPlan(k, "issue", issue(k),
                             iss.question, None, tuple(plans), specializes=spec))
    return out


# ── machine lines ──────────────────────────────────────────────────────────

def _describe(sentence: str, line: str) -> str:
    """One human sentence, then the ``nm-`` line last (design §4.6 Placement).

    ``line`` is ``nm_lines.render(<kind literal>, {<literal keys>})`` at the
    call site, so ``test_every_writer_field_in_registry`` can check every field
    name against the registry statically.
    """
    # One line: str.split() splits on every line boundary str.splitlines()
    # knows (\n, \v, \x1c-\x1e, \x85, \u2028 ...), so the nm- line stays last.
    sentence = " ".join(sentence.split())
    text = sentence + "\n" + line
    lim = nm_lines.registry()["limits"]["description_bytes"]
    if len(text.encode("utf-8")) > lim:
        # The line itself is bounded; cut the sentence, never the line.
        room = lim - len(line.encode("utf-8")) - 2
        sentence = sentence.encode("utf-8")[:max(room, 0)].decode("utf-8", "ignore")
        text = sentence.rstrip() + "\n" + line
    return text


def _text(meta: Optional[dict], key: str) -> Optional[str]:
    val = (meta or {}).get(key)
    return val if isinstance(val, str) and val else None


def _count(meta: Optional[dict], key: str) -> Optional[int]:
    """A positive whole number from ``meta``, or None (left off the line)."""
    val = (meta or {}).get(key)
    return val if isinstance(val, int) and not isinstance(val, bool) and val > 0 else None


def today(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d")


# ── documents ──────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Context:
    """Where a source's records go.

    @property project Full IRI of the project (output) scope
    @property harvested Full IRI of its ``harvested`` child scope (claims)
    @property registration Full IRI of the source registration
    @property source_key ``adapter:root_id``
    @property tags label -> concept IRI (tag preflight)
    @property g Revoke generation of the passes written now (0 until a revoke)
    """

    project: str
    harvested: str
    registration: str
    source_key: str
    tags: dict = field(default_factory=dict)
    g: int = 0

    def tag(self, label: str) -> str:
        iri = self.tags.get(label)
        if not iri:
            raise KeyError(f"tag {label} was not resolved by the tag preflight")
        return iri


def unit_identity(ref, former_source: Optional[str] = None) -> dict:
    """Extra identity fields a family's unit concept carries.

    A unit whose fetcher names where it came from before (a document imported
    from another system) carries it as ``memory:formerSource`` (allowed on
    Resource, ``ia_schema``); the two documents are not merged. Other units
    carry nothing extra.

    @param ref The unit's ``UnitRef``, or None (no family adds a field by ref)
    @param former_source The unit's ``Unit.former_source``, or None
    """
    out = {}
    if former_source:
        out["memory:formerSource"] = former_source
    return out


def unit_doc(ctx: Context, unit_iri: str, unit_key: str, url: str, title: str, *,
             ref=None, former_source: Optional[str] = None) -> dict:
    """The unit concept: https URL in ``dcterms:source`` and ``memory:uri``,
    never body-updated (R25 (a)); plus the family's identity fields
    (:func:`unit_identity`) when ``ref`` or ``former_source`` is given."""
    doc = {"@type": "memory:Resource", "@id": unit_iri, "dcterms:title": title,
           "dcterms:source": url, "memory:uri": url,
           "dcterms:description": _describe(
               f"An item of the backfill source {ctx.source_key}.",
               nm_lines.render("nm-unit", {"source_key": ctx.source_key, "unit_key": unit_key})),
           "dcterms:isPartOf": ctx.project, "prov:wasDerivedFrom": ctx.registration,
           "dcterms:subject": ctx.tag(TAG_UNIT)}
    doc.update(unit_identity(ref, former_source))
    return doc


@dataclass(frozen=True)
class PassLine:
    """The ``nm-pass v2`` fields of one pass (``rev`` and coverage as strings)."""

    unit: str
    rev: str
    coverage: str
    sha256: str
    bytes: int
    parts: str
    complete: bool = True
    gen: int = 0
    deleted: Optional[int] = None

    def line(self) -> str:
        return nm_lines.render("nm-pass", {
            "unit": self.unit, "rev": self.rev, "coverage": self.coverage,
            "sha256": self.sha256, "bytes": self.bytes, "parts": self.parts,
            "complete": self.complete, "gen": self.gen, "deleted": self.deleted})


def pass_doc(ctx: Context, pass_iri: str, line: PassLine, title: str,
             previous: Optional[str] = None, *, when: Optional[str] = None) -> dict:
    """The pass record: no ``dcterms:source`` at create (G2); the body is its
    first version, written by ``ResourceUpdate(expected_version=0)``."""
    doc = {"@type": "memory:Resource", "@id": pass_iri,
           "dcterms:title": f"{title} (copy of {when or today()})",
           "dcterms:description": _describe(f"A copy of {title} read by the backfill.",
                                            line.line()),
           "dcterms:isPartOf": ctx.project, "prov:wasDerivedFrom": line.unit,
           "dcterms:subject": ctx.tag(TAG_PASS)}
    if previous:
        doc["memory:precededBy"] = previous
    return doc


def construal_doc(ctx: Context, record_iri: str, pass_iri: str, s3_uri: str, sha: str,
                  claims: int, meta: dict) -> dict:
    """The construal record: the validated batch for this pass, stored before
    any claim (R24 item 1); the model is recorded on it.

    ``meta`` may also carry ``calls`` and ``tokens`` (whole numbers): the
    model calls and input plus output tokens of the batch this pass was
    construed in, recorded on that batch's first pass only, so summing the
    lines counts each batch once (``coverage`` sums them).

    ``meta`` may carry ``retried`` and ``low_yield`` (whole numbers):
    this pass's items (the unit, or its parts and pieces) asked again
    alone because they answered nothing though their text carries decision
    markers, and the ones still empty after that (``construal.Halved``).

    ``meta`` may carry ``gaps`` (``construal.gap_code``): the pieces
    of this pass that could not be read; and ``fill`` (a whole number): this
    is the pass's ``fill``-th fill record (:func:`fill_id`).
    """
    line = nm_lines.render("nm-construal", {
        "pass": pass_iri, "g": ctx.g, "claims": claims, "sha256": sha,
        "harness": _text(meta, "harness"), "model": _text(meta, "model"),
        "provider": _text(meta, "provider"), "calls": _count(meta, "calls"),
        "tokens": _count(meta, "tokens"), "retried": _count(meta, "retried"),
        "low_yield": _count(meta, "low_yield"), "gaps": _text(meta, "gaps"),
        "fill": _count(meta, "fill")})
    return {"@type": "memory:Resource", "@id": record_iri,
            "dcterms:title": "What the backfill read in one item",
            "dcterms:source": s3_uri, "dcterms:format": "application/json",
            "dcterms:description": _describe(
                "The decisions and open questions the backfill read in one item.", line),
            "dcterms:isPartOf": ctx.harvested, "prov:wasDerivedFrom": pass_iri,
            "dcterms:subject": ctx.tag(TAG_CONSTRUAL)}


def stamp_doc(ctx: Context, stamp_iri: str, pass_iri: str) -> dict:
    """The construed stamp: the LAST write of a pass's claim work; no string
    property, so no vector is written for it (v3.4 M-2)."""
    return {"@type": "memory:Resource", "@id": stamp_iri, "prov:wasDerivedFrom": pass_iri,
            "dcterms:isPartOf": ctx.harvested, "dcterms:subject": ctx.tag(TAG_CONSTRUED)}


#: The reasons a listing leaves a unit out (a fetcher's ``skipped`` counts);
#: the manifest keeps each count as ``skipped_<reason>``. A reason not listed
#: here is not a manifest field: ``nm-manifest`` is at the registry's
#: 16-field limit, so that count is in the ``listed`` line and the worker
#: log's skip line only.
SKIP_REASONS = ("archived", "kind", "private", "unconfirmed", "unreadable", "unanswered")
MANIFEST_SKIP_FIELDS = tuple(f"skipped_{r}" for r in SKIP_REASONS)


def manifest_skip_fields(skipped: dict) -> dict:
    """``skipped_<reason>`` manifest fields for a listing's skip counts (only
    the known reasons; another name is not a manifest field)."""
    return {f"skipped_{r}": int(skipped[r]) for r in SKIP_REASONS if r in skipped}


def manifest_skipped(fields: dict) -> dict:
    """Reason -> count from a parsed ``nm-manifest`` line's fields ({} for a
    manifest written without them)."""
    return {r: fields[f"skipped_{r}"] for r in SKIP_REASONS if f"skipped_{r}" in fields}


def manifest_doc(ctx: Context, record_iri: str, run_scope: str, s3_uri: str, fields: dict) -> dict:
    """The manifest record of one source for one run (written once).

    @param fields ``origin``, ``until``, ``contiguous``, ``exhausted``,
        ``units``, ``sha256`` and optionally ``start``, ``host``, ``adopted``
        and the ``skipped_<reason>`` counts (:func:`manifest_skip_fields`)
    """
    unknown = sorted(set(fields) - {"origin", "start", "until", "contiguous", "exhausted",
                                    "units", "sha256", "host", "adopted",
                                    *MANIFEST_SKIP_FIELDS})
    if unknown:
        raise nm_lines.LineError(f"nm-manifest: unknown field(s) {unknown}")
    line = nm_lines.render("nm-manifest", {
        "source_key": ctx.source_key, "origin": fields.get("origin"),
        "start": fields.get("start"), "until": fields.get("until"),
        "contiguous": fields.get("contiguous"), "exhausted": fields.get("exhausted"),
        "units": fields.get("units"), "sha256": fields.get("sha256"),
        "host": fields.get("host"), "adopted": fields.get("adopted"),
        "skipped_archived": fields.get("skipped_archived"),
        "skipped_kind": fields.get("skipped_kind"),
        "skipped_private": fields.get("skipped_private"),
        "skipped_unconfirmed": fields.get("skipped_unconfirmed"),
        # Literal keys keep test_every_writer_field_in_registry static.
        "skipped_unreadable": fields.get("skipped_unreadable"),
        "skipped_unanswered": fields.get("skipped_unanswered")})
    return {"@type": "memory:Resource", "@id": record_iri,
            "dcterms:title": f"The list of items of {ctx.source_key} for one run",
            "dcterms:source": s3_uri, "dcterms:format": "application/json",
            "dcterms:description": _describe(
                f"The list of items the backfill read from {ctx.source_key} in one run.", line),
            "dcterms:isPartOf": run_scope, "prov:wasDerivedFrom": ctx.registration,
            "dcterms:subject": ctx.tag(TAG_MANIFEST)}


def _claim_common(ctx: Context, record_iri: str) -> dict:
    return {"dcterms:isPartOf": ctx.harvested, "dcterms:subject": ctx.tag(TAG_DERIVED),
            "prov:wasDerivedFrom": record_iri}


def issue_doc(ctx: Context, c: ClaimPlan, record_iri: str) -> dict:
    """An own Issue; a follow-up of a linked unit's Issue also
    ``ibis:specializes`` it (cross-source links CR; that Issue is never
    changed)."""
    doc = {"@type": "ibis:Issue", "@id": c.issue,
           "dcterms:description": c.question,
           "memory:status": STATUS_OPEN, **_claim_common(ctx, record_iri)}
    if c.specializes:
        doc["ibis:specializes"] = c.specializes
    return doc


def position_doc(ctx: Context, c: ClaimPlan, p: PositionPlan, record_iri: str) -> dict:
    """An own Position. One weighed for a linked unit's Issue (``on_issue``)
    responds to that Issue and is written rejected: the unit says it was not
    chosen, and no resolve of that Issue is this unit's to make."""
    return {"@type": "ibis:Position", "@id": p.position,
            "dcterms:description": p.text,
            "memory:status": STATUS_REJECTED if p.on_issue else STATUS_EXPLORING,
            "ibis:responds-to": p.on_issue or c.issue,
            **_claim_common(ctx, record_iri)}


def argument_doc(ctx: Context, p: PositionPlan, record_iri: str) -> dict:
    doc = {"@type": "ibis:Argument", "@id": p.argument,
           "dcterms:description": p.claim,
           "memory:claim": p.claim, "memory:warrant": p.warrant,
           "memory:qualifier": p.qualifier,
           # An argument against its position is ibis:opposes (run 5
           # filed about 4 of 18 such arguments as ibis:supports).
           ("ibis:opposes" if p.stance == "opposes" else "ibis:supports"): p.position,
           **_claim_common(ctx, record_iri)}
    if p.rebuttal:
        doc["memory:rebuttal"] = p.rebuttal
    return doc


def evidence_doc(ctx: Context, p: PositionPlan, evidence_iri: str, record_iri: str,
                 citation: str, url: str) -> dict:
    """Evidence for one citation of ``p``'s argument (``evidence_iri``, one of
    ``p.evidences``): the citation sentence, ``memory:uri`` = the
    canonical URL, grounding its Argument."""
    return {"@type": "memory:Evidence", "@id": evidence_iri,
            "dcterms:description": citation,
            "memory:uri": url, "memory:relevance": RELEVANCE, "memory:grounds": p.argument,
            **_claim_common(ctx, record_iri)}


@dataclass(frozen=True)
class CitationContext:
    """Who, where and when of a unit, from the fetcher's metadata (never the
    model). ``who``/``when`` may be unknown for a unit; the citation then
    names only where and the link."""

    where: str
    link: str
    who: Optional[str] = None
    alias: Optional[str] = None
    when: Optional[str] = None


def citation(quote: str, cc: CitationContext) -> str:
    """The harvest citation sentence when who and when are
    known; otherwise the quote, where and the link."""
    from neptune_memory.backfill.construal import citation_text
    if cc.who and cc.when:
        return citation_text(quote, who=cc.who, where=cc.where, when=cc.when, link=cc.link,
                             alias=cc.alias)
    return f"'{quote}' in {cc.where}: {cc.link}"


# ── who decided ────────────────────────────────────────────────

#: A login as NeptuneMemory keys a Person on it (``memory:login``, the corp
#: alias ``graph._current_login`` and ``ActorCreate`` use).
_LOGIN = re.compile(r"[a-z][a-z0-9]{1,31}")
#: The fetchers' own header lines, never the model's: ``git show`` with
#: ``fetchers.code._SHOW_FORMAT`` (line 2 ``Author: <name> <<email>>``) and
#: ``docs_core.document_text`` (line 2 ``Last edited by <editor> at ...``).
_CODE_HEAD = re.compile(r"\Acommit [0-9a-f]{40}\nAuthor: (?P<name>[^\n<]*?) <(?P<email>[^\n<>]*)>\n")
_DOC_HEAD = re.compile(r'\A[A-Z][A-Za-z]* (?:document|review) "[^\n]*\nLast edited by '
                       r'(?P<editor>[^\n]*?) at ')
#: The variable naming the mail domain whose local part is a login
#: (``<login>@<domain>``). Unset: no commit author is attributed.
LOGIN_DOMAIN_ENV = "NEPTUNE_MEMORY_LOGIN_DOMAIN"


def login_domain() -> Optional[str]:
    """The mail domain whose local part is a NeptuneMemory login, or None."""
    import os
    value = (os.environ.get(LOGIN_DOMAIN_ENV) or "").strip().lower()
    return value or None


@dataclass(frozen=True)
class Author:
    """Who a unit's decisions are attributed to: a login and a display name.

    @property verified True when an authenticated service named the login.
        A git commit's ``Author:`` is self-asserted, so a commit's author is
        not verified: the writer attributes to it only when a Person already
        has that ``memory:login``, and never creates one.
    """

    login: str
    name: str
    verified: bool = True


def unit_author(adapter: str, body: str) -> Optional[Author]:
    """The person a unit's decisions are attributed to, from its fetcher's
    header, or None when the header names no login.

    A commit: its author, when the author's mail is ``<login>@<domain>`` with
    the domain :func:`login_domain` names (any other mail, or no domain set,
    names no NeptuneMemory login), unverified, with the login as its name:
    the git author name is never kept. A pull request or issue: none.

    @param body The unit's text as the fetcher built it, already redacted
    """
    if adapter == "code":
        domain_wanted = login_domain()
        m = _CODE_HEAD.match(body or "")
        if not m or domain_wanted is None:
            return None
        local, at, domain = m["email"].strip().rpartition("@")
        if not at or domain.lower() != domain_wanted or not _LOGIN.fullmatch(local):
            return None
        # Never the git author name: anyone can write it.
        return Author(local, local, verified=False)
    return None


#: Families whose unit text carries comment threads with their authors
#: (``docs_core.with_comments``) and whose fetchers escape body lines that
#: would read as a comment header, so only theirs are read. None ships: the
#: GitHub fetcher's threads are not attributed per citation.
COMMENT_ADAPTERS: tuple = ()


def _quote_home(adapter: str, body: str, quotes: Sequence[str]):
    """Where a claim's citations are, in order: ``("body", None)`` when the
    first citation found is in the document's own text, ``("comment", who)``
    when it is in a comment (``who`` as its header names the author), or
    None when none is found (or the family has no comments)."""
    if adapter not in COMMENT_ADAPTERS or not quotes:
        return None
    from neptune_memory.backfill.construal import grounded
    from neptune_memory.backfill.fetchers import docs_core
    segments = docs_core.comment_segments(body or "")
    doc = segments[0].text if segments and segments[0].who is None else ""
    comments = [s for s in segments if s.who is not None]
    for q in quotes:
        if grounded(q, doc):
            return ("body", None)
        for s in comments:
            if grounded(q, s.text):
                return ("comment", s.who.strip())
    return None


def comment_quote(adapter: str, body: str, quotes: Sequence[str]) -> bool:
    """True when a claim's first citation found is in a comment, not in the
    document's own text."""
    home = _quote_home(adapter, body, quotes)
    return bool(home) and home[0] == "comment"


def citation_author(adapter: str, body: str, quotes: Sequence[str]) -> Optional[Author]:
    """The person a claim is attributed to, per citation.

    A claim whose first citation found is in a document comment is that
    comment's author's (when the author is a login; else nobody's, never the
    document editor's); no shipped family attributes comments
    (:data:`COMMENT_ADAPTERS`). Any other claim is its unit's author
    (:func:`unit_author`): a commit's author, when a login domain is set.

    @param quotes The claim's citation quotes, in order
    """
    home = _quote_home(adapter, body, quotes)
    if home and home[0] == "comment":
        who = home[1]
        return Author(who, who) if _LOGIN.fullmatch(who) else None
    return unit_author(adapter, body)


def person_id(login: str) -> str:
    """The id the backfill gives a Person it has to create: deterministic in
    the login, so two writers create it once (the explicit-``@id`` MERGE
    guard). A Person that already exists for the login is used instead
    (``GraphStore.person``), whatever its id."""
    return "actor/" + local_id("U-", "backfill-person", login)


def person_doc(iri: str, author: Author) -> dict:
    """A ``prov:Person`` with the IA's two Person properties. Its name is the
    login, as ``graph._ensure_person_node`` names one: never harvested text,
    which a later session's ``ON CREATE`` would keep."""
    return {"@type": "prov:Person", "@id": iri, "schema:name": author.login,
            "memory:login": author.login}


# ── stored construal (machine JSON) ────────────────────────────────────────

def redacted_construal(unit_construal, redact: Callable[[str], str]):
    """A copy of one ``UnitConstrual`` with every free-text field redacted
    (claims, warrants, rebuttals, quotes, questions, answers, position text;
    R38 ``WRITER_TEXT_FIELDS``). The stored record and every claim written
    from it carry only redacted text."""
    from neptune_memory.backfill import construal as C

    def arg(a):
        if a is None:
            return None
        return C.Argument(claim=redact(a.claim), warrant=redact(a.warrant),
                          qualifier=a.qualifier,
                          rebuttal=redact(a.rebuttal) if a.rebuttal else None,
                          citations=[C.Citation(quote=redact(c.quote)) for c in a.citations],
                          stance=a.stance)

    return C.UnitConstrual(
        unit=unit_construal.unit,
        decisions=[C.Decision(question=redact(d.question), answer=redact(d.answer),
                              argument=arg(d.argument),
                              rejected=[C.Alternative(text=redact(r.text), argument=arg(r.argument),
                                                      enriches=r.enriches)
                                        for r in d.rejected],
                              enriches=d.enriches)
                   for d in unit_construal.decisions],
        open_issues=[C.OpenIssue(question=redact(i.question),
                                 positions=[C.Position(text=redact(p.text), argument=arg(p.argument))
                                            for p in i.positions],
                                 enriches=i.enriches)
                     for i in unit_construal.open_issues])


def construal_json(unit_construal, targets: Optional[dict] = None) -> str:
    """The stored JSON of one pass's construal: a one-unit ``ConstrualBatch``
    in canonical form (sorted keys, no spaces), so its sha256 is stable.
    With ``targets`` (the graph ids its ``enriches`` handles named,
    cross-source links CR; ``{}`` when the unit was shown a handle table and
    named none) it is a ``StoredBatch`` carrying them, so the record says the
    unit was shown its linked claims (``enrich`` skips it)."""
    from neptune_memory.backfill import construal as C
    batch = (C.StoredBatch(units=[unit_construal], targets=dict(targets))
             if targets is not None else C.ConstrualBatch(units=[unit_construal]))
    return json.dumps(batch.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def load_stored(text: str, unit_key: str) -> tuple:
    """(``UnitConstrual``, targets) of a stored construal JSON, checked for
    its unit; targets is ``{}`` for a record with none.

    @raises ValueError when the JSON is not a one-unit batch for ``unit_key``
    """
    from neptune_memory.backfill import construal as C
    batch = C.StoredBatch.model_validate_json(text)
    if len(batch.units) != 1 or batch.units[0].unit != unit_key:
        raise ValueError("the stored construal is not this item's")
    return batch.units[0], dict(batch.targets)


def load_construal(text: str, unit_key: str):
    """The ``UnitConstrual`` of a stored construal JSON, checked for its unit
    (:func:`load_stored` without the targets).

    @raises ValueError when the JSON is not a one-unit batch for ``unit_key``
    """
    return load_stored(text, unit_key)[0]


def manifest_json(units: Sequence[dict], skipped: Optional[dict] = None) -> str:
    """The manifest's unit list: ``[{key, cursor, lookback, unit, rev}]``,
    and the listing's skip counts by reason when it left anything out
    (``skipped``, every reason the fetcher counts: ``nm-manifest`` is at the
    registry's 16-field limit, so a reason with no manifest field reaches
    ``status`` from here; :func:`manifest_json_skipped` reads it back)."""
    doc = {"schema_version": 1, "units": list(units)}
    counts = {str(k): int(v) for k, v in (skipped or {}).items()
              if isinstance(v, int) and not isinstance(v, bool) and v > 0
              and re.fullmatch(r"[a-z][a-z_]{0,31}", str(k))}
    if counts:
        doc["skipped"] = counts
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def manifest_json_skipped(doc: dict) -> dict:
    """Reason -> count from a manifest JSON object (:func:`manifest_json`),
    {} when it has none; anything not a reason and a positive count is left out."""
    got = doc.get("skipped") if isinstance(doc, dict) else None
    if not isinstance(got, dict):
        return {}
    return {k: v for k, v in got.items() if isinstance(k, str)
            and re.fullmatch(r"[a-z][a-z_]{0,31}", k)
            and isinstance(v, int) and not isinstance(v, bool) and v > 0}


__all__ = [
    "WRITER_TEXT_FIELDS", "TAG_UNIT", "TAG_PASS", "TAG_CONSTRUAL", "TAG_CONSTRUED", "TAG_DERIVED", "TAG_MANIFEST",
    "sha256_text", "unit_id", "pass_id", "construal_id", "stamp_id", "manifest_id",
    "CANON_ABBREV", "normalise_code_body", "same_code_body", "ids_could_explain",
    "PositionPlan", "ClaimPlan", "plan_claims", "Context", "unit_doc", "PassLine",
    "pass_doc", "construal_doc", "stamp_doc", "manifest_doc", "issue_doc", "position_doc",
    "argument_doc", "evidence_doc", "CitationContext", "citation", "redacted_construal",
    "construal_json", "load_construal", "manifest_json", "manifest_json_skipped", "today",
    "fill_id",
    "Author", "unit_author", "person_id", "person_doc", "LOGIN_DOMAIN_ENV", "login_domain",
    "COMMENT_ADAPTERS", "citation_author", "comment_quote",
]
