# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 coverage reads: what the writer's records say about a source (design R9, §4.6).

``status`` (the read verb) decides done from these reads only; the
gate re-reads the same. Every read is bounded, id-anchored or
anchored on the project's scope tree, and matches tags by concept IRI, never
by label.

A unit is **covered** when its newest pass (the pass derived from the unit
concept that no other pass of the unit names with ``memory:precededBy``;
on a concept another source of the project also wrote a pass on, the newest
pass whose construal record is this item's, :func:`own_pass`):

1. has an ``nm-pass`` line that parses, whose ``rev`` is the manifest's rev;
2. has its construal record (``nm-construal`` line, sha-checked JSON) and its
   construed stamp (``resource/R-<local_id(pass, "construed", g)>``);
3. has a complete claim chain: every id the stored construal implies exists
   and is not torn (no ``memory:writerNonce`` left), every Issue has a status
   edge, and every decided Issue is resolved with exactly one non-superseded
   ``rationaleIn`` Decision (R24 items 5a, 5b).

Counters (R9; the gating set is ``status.GATING``): ``malformed`` (a line
that fails the grammar, a sha mismatch, a torn node), ``duplicate_ids`` (a
pass fork, two Decisions on one Issue), ``uncovered``, ``unembedded`` (the
registry's ``unemb=`` field on a pass line; 0 when absent). The writer does
not set ``unemb=`` yet: it records the ids whose create answered
``embedding_failed`` per unit, but a pass line is written before its claims
and no v2 write updates a pass, so the carrier waits for an owner ruling;
until then ``unembedded`` reads 0.

``watermark_origin`` has no carrier in the IA: it is inferred.
A watermark the gate moved carries a ``prov:wasInfluencedBy`` stamp whose
Interaction description is the watermark CAS's summary (``backfill watermark
<source_key>``, ``watermark.advance``); a watermark without one was
seeded (registration or migration), so it is ``seed`` and never coverage.

The prior-claims reader (:func:`prior_claims`) serves delta construal: the
claims already recorded for a canonical URL in the harvested child scope and
the project scope (design R24 item 7). Asked for a unit's own URL it leaves
out the claims of the unit's own concept, so
another source of the project that read the same URL is shown its claims.

@module neptune_memory.backfill.coverage
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional, Sequence

from neptune_memory.backfill import nm_lines, records as R
from neptune_memory.vocab import (
    DCTERMS_CREATED, DCTERMS_DESC, DCTERMS_IS_PART_OF, DCTERMS_REFERENCES, DCTERMS_SOURCE,
    DCTERMS_SUBJECT,
    IANA_LATEST_VER, IBIS_ARGUMENT, IBIS_ISSUE, IBIS_OPPOSES, IBIS_POSITION, IBIS_RESPONDS_TO,
    IBIS_SUPPORTS, MEMORY_GROUNDS,
    MEMORY_WARRANT,
    MEMORY_CONTEXT_SCOPE, MEMORY_DECISION, MEMORY_EVIDENCE, MEMORY_INTERACTION,
    MEMORY_PRECEDED_BY, MEMORY_RATIONALE_IN, MEMORY_RESOURCE, MEMORY_STATUS,
    MEMORY_LOGIN, MEMORY_URI, MEMORY_WATERMARK, PROV_DERIVED_FROM, PROV_INFLUENCED_BY,
    PROV_PERSON, SKOS_NARROWER, STATUS_OPEN, STATUS_SUPERSEDED,
)

#: Rows per id-anchored read (PERF X-H2).
BATCH = 500
#: Row bound of the multi-row reads (passes, issues). A read that returns
#: more rows than this may have dropped some, so it is never trusted
#: (:class:`ReadTruncated`; the queries ask for one row more).
READ_LIMIT = 20000
#: Manifests read per source (newest first); a source runs at most daily.
MANIFEST_LIMIT = 20
#: Bound of the adoption read; reaching it adopts nothing (fails closed).
ADOPTION_LIMIT = 20000
#: Bound of the prior-claims read for one URL.
PRIOR_LIMIT = 200
#: The watermark CAS's Interaction summary prefix (watermark.advance).
GATE_SUMMARY = "backfill watermark "

_RESOURCE = MEMORY_RESOURCE


def _chunks(items: Sequence, n: int = BATCH):
    items = list(items)
    for i in range(0, len(items), n):
        yield items[i:i + n]


# ── passes ─────────────────────────────────────────────────────────────────

PASSES = (
    f"UNWIND $ids AS u MATCH (p:`{_RESOURCE}`)-[:`{PROV_DERIVED_FROM}`]->(x {{id: u}}) "
    f"OPTIONAL MATCH (p)-[:`{MEMORY_PRECEDED_BY}`]->(q) "
    f"RETURN u AS unit, p.id AS id, p.`{DCTERMS_DESC}` AS description, collect(q.id) AS prev "
    f"LIMIT {READ_LIMIT + 1}")


class ReadTruncated(RuntimeError):
    """A bounded read reached its bound: its rows may be incomplete."""


class FetchFailed(RuntimeError):
    """A construal object could not be fetched, and a repeat failed in a way
    a later read can clear (throttling, a dropped connection, expired keys).
    The source is not judged on that read: the error is raised like any
    failed graph read, never counted as a malformed object."""


#: S3 error codes a repeat can clear.
TRANSIENT_CODES = frozenset({
    "SlowDown", "Throttling", "ThrottlingException", "RequestLimitExceeded",
    "TooManyRequestsException", "RequestTimeout", "RequestTimeoutException",
    "InternalError", "ServiceUnavailable", "503", "500"})


def transient(exc: BaseException) -> bool:
    """True for a fetch error a later read can clear: expired or missing keys
    (``graph._is_credential_error``), a throttled or server-side S3 error, or
    a connection or timeout error. A missing or oversized object, a bad URI
    or a redirect is not transient: that object is unreadable."""
    from neptune_memory import graph
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    try:
        if graph._is_credential_error(exc):
            return True
    except Exception:  # noqa: BLE001 — a classifier never fails the check
        pass
    try:
        from botocore import exceptions as be
    except ImportError:  # pragma: no cover — boto is a dependency of the graph layer
        return False
    if isinstance(exc, (be.HTTPClientError, be.ConnectionError)):  # reset, timeout, no endpoint
        return True
    if isinstance(exc, be.ClientError):
        err = getattr(exc, "response", None) or {}
        code = str((err.get("Error") or {}).get("Code") or "")
        status = (err.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        return code in TRANSIENT_CODES or (isinstance(status, int) and status >= 500)
    return False


def newest_passes(read: Callable, unit_iris: Sequence[str], counters: Optional[dict] = None,
                  chains: Optional[dict] = None) -> dict:
    """unit iri -> its newest pass ``{id, rev, sha256, gen, coverage, unemb, ...}``.

    Passes are found by ``prov:wasDerivedFrom`` plus a valid ``nm-pass`` line
    naming the unit, never by tag. Two newest passes of one unit is a fork:
    counted in ``duplicate_ids`` and the unit has no newest pass.

    @param chains when given, filled with unit iri -> {pass id: pass} for
        every valid pass of the unit (:func:`own_pass` walks it)
    """
    counters = counters if counters is not None else {}
    by_unit: dict = {}
    for chunk in _chunks(unit_iris):
        rows = read(PASSES, {"ids": chunk}) or []
        if len(rows) > READ_LIMIT:
            # A dropped row could be the newest pass: an older one would then
            # look newest. Never trust it.
            raise ReadTruncated("malformed: pass read truncated")
        for r in rows:
            line = nm_lines.parse(r.get("description"))
            if not line or line.kind != "nm-pass":
                # Only passes derive from a unit concept (construal records and
                # stamps derive from passes), so a record here without a valid
                # nm-pass line is a pass whose line was overwritten or broken
                # (e.g. a chat ResourceUpdate(summary=...), F28): malformed.
                counters["malformed"] = counters.get("malformed", 0) + 1
                continue
            if line.fields.get("unit") != r["unit"]:
                continue
            by_unit.setdefault(r["unit"], []).append(
                dict(line.fields, id=r["id"], prev=[p for p in (r.get("prev") or []) if p]))
    out = {}
    for unit, passes in by_unit.items():
        if chains is not None:
            chains[unit] = {x["id"]: x for x in passes}
        pointed = {p for x in passes for p in x["prev"]}
        newest = [x for x in passes if x["id"] not in pointed]
        if len(newest) == 1:
            out[unit] = newest[0]
        elif len(newest) > 1:
            counters["duplicate_ids"] = counters.get("duplicate_ids", 0) + len(newest) - 1
    return out


def record_unit(read: Callable, load_json: Callable, resolve: Callable, p: dict,
                rows: Optional[dict] = None, blobs: Optional[dict] = None,
                asked: frozenset = frozenset()) -> Optional[str]:
    """The item key a pass's construal record was written for, or None when
    the pass has no readable record yet (not construed, or unreadable).

    A pass line names its unit concept, not its source; the record's batch
    names the item (``records.load_construal``). Two sources of a project
    can write passes on one concept: a v1 Resource both adopted (design §4.6
    adoption), or the writer's adoption of another source's unit concept.

    @param rows record id -> its ``RECORDS``/``RECORD`` row, already read
        (filled with what this call reads, so no record is read twice)
    @param blobs stored-object uri -> bytes, already loaded (filled likewise)
    @param asked record ids already read and found absent from ``rows``
    """
    from neptune_memory.backfill import construal as C
    rows = rows if rows is not None else {}
    blobs = blobs if blobs is not None else {}
    rid = resolve(R.construal_id(p["id"], int(p.get("gen") or 0)))
    if rid not in rows:
        if rid in asked:
            return None
        got = read(RECORD, {"nid": rid}) or []
        if not got:
            return None
        rows[rid] = dict(got[0], id=rid)
    row = rows[rid]
    line = nm_lines.parse(row.get("description"))
    if not line or line.kind != "nm-construal" or line.fields.get("pass") != p["id"]:
        return None
    try:
        data = _blob(load_json, blobs, row.get("source") or "").decode("utf-8")
        if R.sha256_text(data) != line.fields["sha256"]:
            return None
        # A record with targets (cross-source links CR) is a StoredBatch.
        batch = C.StoredBatch.model_validate_json(data)
    except Exception:  # noqa: BLE001 — unreadable: not attributable, the caller keeps the pass
        return None
    return batch.units[0].unit if len(batch.units) == 1 else None


def _blob(load_json: Callable, blobs: dict, uri: str) -> bytes:
    """``load_json(uri)``, once per uri (a failed load is not kept)."""
    if uri not in blobs:
        blobs[uri] = load_json(uri)
    return blobs[uri]


def own_pass(read: Callable, load_json: Callable, resolve: Callable, unit_key: str,
             newest: Optional[dict], chain: Optional[dict], rows: Optional[dict] = None,
             blobs: Optional[dict] = None, *, own_home: Optional[Callable] = None,
             asked: frozenset = frozenset()) -> Optional[dict]:
    """The pass of ``unit_key`` on a concept that may carry passes of other
    sources (reviews 1-5).

    A pass names its unit concept, not its item; only its construal record
    names the item (:func:`record_unit`). From the concept's newest pass
    back along ``memory:precededBy``, the answer is the newest pass whose
    record is this item's ("own"). A newer pass with no readable record
    ("unknown": not construed yet, or damaged) is taken instead only when it
    can be this item's newer revision: its rev differs from the own pass's
    and no other item's readable pass is on the concept. Otherwise it is
    another source's or this item's same-rev copy, and the own pass stands
    (the manifest's rev still decides coverage). With no own pass, the
    newest unknown pass; with neither, None.

    A concept with one pass is not walked; ``rows``/``blobs`` make the
    item's own newest pass cost no graph read beyond those status already
    makes. Other items' records are read only when an unknown pass is newer
    than the own one at another rev: first the passes walked, then, unless
    ``own_home()`` says the concept is this source's own unit (review 6: a
    pass of another source sits there only after this source's own, as the
    302e3b3d writer chained it, so the walk has met it), the rest."""
    if newest is None or not chain or len(chain) < 2:
        return newest
    owners: dict = {}

    def owner_of(q):
        if q["id"] not in owners:
            owners[q["id"]] = record_unit(read, load_json, resolve, q, rows, blobs, asked)
        return owners[q["id"]]

    own = unknown = None
    p, seen = newest, set()
    while p is not None and p["id"] not in seen:
        seen.add(p["id"])
        owner = owner_of(p)
        if owner == unit_key:
            own = p
            break
        if owner is None and unknown is None:
            unknown = p
        p = _prev(p, chain)
    if own is None or unknown is None:
        return own or unknown
    if str(unknown.get("rev")) == str(own.get("rev")):
        return own
    def other(o):
        return o is not None and o != unit_key

    if any(other(owners.get(i)) for i in seen):
        return own
    if own_home is not None and own_home():
        return unknown
    others = any(other(owner_of(q)) for q in chain.values())
    return own if others else unknown


def _own_home(read: Callable, unit_iri: str, source_key: Optional[str]) -> Callable:
    """A call: is ``unit_iri`` this source's own unit concept (its ``nm-unit``
    line names ``source_key``)? One RECORD read, made only when asked."""
    def ask() -> bool:
        if not source_key:
            return False
        got = read(RECORD, {"nid": unit_iri}) or []
        line = nm_lines.parse(got[0].get("description")) if got else None
        return getattr(line, "kind", None) == "nm-unit" \
            and line.fields.get("source_key") == source_key
    return ask


def _prev(p: dict, chain: dict) -> Optional[dict]:
    """A pass's one predecessor in ``chain``, or None (none, or a fork)."""
    prev = [q for q in p.get("prev") or [] if q in chain]
    return chain[prev[0]] if len(prev) == 1 else None


# ── adoption ───────────────────────────────────────────────────────────────

ADOPTION = (
    f"MATCH (root {{id: $project}})-[:`{SKOS_NARROWER}`*0..2]->(s) "
    f"MATCH (r:`{_RESOURCE}`)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
    f"WHERE r.`{DCTERMS_SOURCE}` IN $urls OR r.`{MEMORY_URI}` IN $urls "
    f"RETURN DISTINCT r.id AS id, r.`{DCTERMS_SOURCE}` AS source, r.`{MEMORY_URI}` AS uri, "
    f"r.`{DCTERMS_DESC}` AS description "
    f"LIMIT {ADOPTION_LIMIT + 1}")


class AdoptionTruncated(RuntimeError):
    """The adoption read reached its bound: adopt nothing (malformed)."""


def _unit_of_other_source(description, source_key: Optional[str]) -> bool:
    """True when ``description`` carries an ``nm-unit`` line of a source other
    than ``source_key``: another source's v2 unit concept."""
    if source_key is None or not isinstance(description, str):
        return False
    line = nm_lines.parse(description)
    if getattr(line, "kind", None) != "nm-unit":
        return False
    return line.fields.get("source_key") != source_key


def adoption_map(read: Callable, project: str, urls: Sequence[str],
                 source_key: Optional[str] = None, *, load_json: Optional[Callable] = None,
                 resolve: Optional[Callable] = None) -> dict:
    """url -> the existing Resource whose https ``dcterms:source`` or
    ``memory:uri`` is that url, in the project's tree (F12, once per source
    per run). Two candidates for one url adopt the lower id (stable).

    ``source_key``: the reading source. Another source's v2 unit concept (an
    ``nm-unit`` line naming another source) is never adopted: adoption is for concepts that are not v2 units (design §4.6,
    "adopted concepts keep their description, no ``nm-unit``"), and two
    sources may read different parts of one item, so each keeps its own
    concept, pass and construal. With ``load_json`` and ``resolve`` also given, neither is
    a concept without ``nm-unit`` (a v1 Resource) that only another source
    has written on: every pass's construal record names an item of another
    source (:func:`_only_others`; one pass read, then one record read per
    pass walked). None: every candidate."""
    urls = sorted({u for u in urls if isinstance(u, str) and u.startswith("https://")})
    if not urls:
        return {}
    rows = read(ADOPTION, {"project": project, "urls": urls}) or []
    if len(rows) > ADOPTION_LIMIT:
        raise AdoptionTruncated("malformed: adoption truncated")
    out: dict = {}
    for r in rows:
        if _unit_of_other_source(r.get("description"), source_key):
            continue
        for url in {r.get("source"), r.get("uri")}:
            if url in urls and (url not in out or r["id"] < out[url]):
                out[url] = r["id"]
    if source_key is None or load_json is None or resolve is None or not out:
        return out
    # A v1 Resource another source already wrote a pass on: that source's pass would be this one's predecessor, and the
    # two sources' parts differ, so this source mints its own concept. The
    # source's own unit concept carries nm-unit and is not checked here.
    plain = {resolve(r["id"]) for r in rows if r["id"] in out.values()
             and getattr(nm_lines.parse(r.get("description")), "kind", None) != "nm-unit"}
    taken = set()
    if plain:
        chains: dict = {}
        newest = newest_passes(read, sorted(plain), {}, chains)
        for iri, p in newest.items():
            if _only_others(read, load_json, resolve, p, chains.get(iri) or {}, source_key):
                taken.add(iri)
    return {u: c for u, c in out.items() if resolve(c) not in taken}


def _only_others(read, load_json, resolve, newest: dict, chain: dict, source_key: str) -> bool:
    """True when every pass of a concept, from ``newest`` back, has a
    readable construal record of another source's item. A pass of this source, or one whose record cannot be read yet,
    stops the walk: the concept may be this source's, so it is adopted as
    before and re-reading the source replays."""
    p, seen = newest, set()
    while p is not None and p["id"] not in seen:
        seen.add(p["id"])
        owner = record_unit(read, load_json, resolve, p)
        if owner is None or owner.startswith(source_key + ":"):
            return False
        p = _prev(p, chain)
    return bool(seen)


#: The claim -> construal (or fill) record -> pass -> unit concept path
#: (every link ``prov:wasDerivedFrom``, ``records``): a claim of the concept
#: ``own`` is bound by the OPTIONAL MATCH, any other leaves ``own`` null.
_OF_OWN_UNIT = (
    f"-[:`{PROV_DERIVED_FROM}`]->(:`{MEMORY_RESOURCE}`)"
    f"-[:`{PROV_DERIVED_FROM}`]->(:`{MEMORY_RESOURCE}`)"
    f"-[:`{PROV_DERIVED_FROM}`]->(own {{id: $unit}})")

# ── cross-source links ─────────────────────────────────────────────────────

#: Most ``dcterms:references`` edges one :data:`REFERENCES` read returns.
REFERENCES_LIMIT = 20000

REFERENCES = (
    f"MATCH (a)-[:`{DCTERMS_REFERENCES}`]->(b) WHERE a.id IN $ids "
    f"RETURN a.id AS src, b.id AS tgt LIMIT {REFERENCES_LIMIT + 1}")


class ReferencesTruncated(RuntimeError):
    """A links read reached its bound: the caller sends nothing."""


def link_targets(read: Callable, project: str, urls: Sequence[str]) -> dict:
    """url -> sorted unit concept ids for that url in the project's tree,
    whichever source wrote them (cross-source links). The same rows as the
    adoption read (:data:`ADOPTION`): a unit concept is a Resource with an
    ``nm-unit`` line, or one without that a source writes its passes on (a v1
    Resource it adopted: one or more passes derive from it). Two concepts of
    one url (two package sources of one review) are both
    returned. A Resource with neither is not a unit and is never linked. A
    url no unit has is absent.

    @raises AdoptionTruncated when the read reaches its bound
    """
    urls = sorted({u for u in urls if isinstance(u, str) and u.startswith("https://")})
    if not urls:
        return {}
    rows = read(ADOPTION, {"project": project, "urls": urls}) or []
    if len(rows) > ADOPTION_LIMIT:
        raise AdoptionTruncated("malformed: link target read truncated")
    units, plain = {}, {}
    for r in rows:
        kind = getattr(nm_lines.parse(r.get("description")), "kind", None)
        for url in {r.get("source"), r.get("uri")}:
            if url in urls:
                (units if kind == "nm-unit" else plain).setdefault(url, set()).add(r["id"])
    if plain:
        chains: dict = {}
        newest_passes(read, sorted({i for ids in plain.values() for i in ids}), {}, chains)
        for url, ids in plain.items():
            for i in ids:
                if chains.get(i):
                    units.setdefault(url, set()).add(i)
    return {u: sorted(ids) for u, ids in units.items()}


def references(read: Callable, ids: Sequence[str]) -> dict:
    """src id -> set of ids its ``dcterms:references`` edges point to, for
    ``ids`` (one read per :data:`BATCH`).

    @raises ReferencesTruncated when a read reaches its bound
    """
    out: dict = {}
    for chunk in _chunks(list(ids)):
        rows = read(REFERENCES, {"ids": chunk}) or []
        if len(rows) > REFERENCES_LIMIT:
            raise ReferencesTruncated("malformed: links read truncated")
        for r in rows:
            out.setdefault(r["src"], set()).add(r["tgt"])
    return out


#: Most Issues one :data:`LINKED_ISSUES` read returns (per url).
LINKED_LIMIT = 200

#: The Issues whose Positions a unit's Evidence (``memory:uri`` = its url)
#: argues, in ``scopes``: the claim chains a linked unit recorded. Only
#: Evidence of ``$passes`` (the linked units' newest stamped passes, through
#: its record) counts, so a torn chain or an older pass's claims get no
#: handle; a record in ``$skip`` (an enrich record
#: whose enrich stamp is absent: half written) does not count either.
LINKED_ISSUES = (
    f"MATCH (e:`{MEMORY_EVIDENCE}`)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
    f"WHERE s.id IN $scopes AND e.`{MEMORY_URI}` = $url "
    f"MATCH (e)-[:`{PROV_DERIVED_FROM}`]->(rec:`{MEMORY_RESOURCE}`)"
    f"-[:`{PROV_DERIVED_FROM}`]->(pas:`{MEMORY_RESOURCE}`) "
    f"WHERE pas.id IN $passes AND NOT rec.id IN $skip "
    f"MATCH (e)-[:`{MEMORY_GROUNDS}`]->(a:`{IBIS_ARGUMENT}`)-[]->(p:`{IBIS_POSITION}`)"
    f"-[:`{IBIS_RESPONDS_TO}`]->(i:`{IBIS_ISSUE}`) "
    # An Issue the reading unit's own concept recorded is not its linked
    # claim (a commit that enriched it): left out, as PRIOR_OTHERS does.
    f"OPTIONAL MATCH (i){_OF_OWN_UNIT} "
    f"WITH DISTINCT i, own WHERE own IS NULL "
    f"OPTIONAL MATCH (i)-[:`{MEMORY_STATUS}`]->(st) "
    f"RETURN DISTINCT i.id AS id, i.`{DCTERMS_DESC}` AS question, st.id AS status "
    f"ORDER BY id LIMIT {LINKED_LIMIT + 1}")

#: The Positions of ``$ids`` (Issues), with their status and the warrants of
#: the Arguments that support or oppose them. Only a Position of ``$passes``
#: (the linked units' newest stamped passes, through its record, as for
#: :data:`LINKED_ISSUES`) counts, and none of a record in ``$skip``: a third
#: unit's Position, or one of a torn or older pass, gets no handle (review of
#: ). A Position the reading unit's own concept (``$unit``)
#: recorded (an option it weighed for a linked Issue on an earlier read) is
#: left out, as its own Issues are, so it is never enriched again by the unit
#: that wrote it.
LINKED_POSITIONS = (
    f"MATCH (p:`{IBIS_POSITION}`)-[:`{IBIS_RESPONDS_TO}`]->(i:`{IBIS_ISSUE}`) "
    f"WHERE i.id IN $ids "
    f"MATCH (p)-[:`{PROV_DERIVED_FROM}`]->(rec:`{MEMORY_RESOURCE}`)"
    f"-[:`{PROV_DERIVED_FROM}`]->(pas:`{MEMORY_RESOURCE}`) "
    f"WHERE pas.id IN $passes AND NOT rec.id IN $skip "
    f"OPTIONAL MATCH (p){_OF_OWN_UNIT} "
    f"WITH DISTINCT i, p, own WHERE own IS NULL "
    f"OPTIONAL MATCH (p)-[:`{MEMORY_STATUS}`]->(st) "
    f"OPTIONAL MATCH (a:`{IBIS_ARGUMENT}`)-[:`{IBIS_SUPPORTS}`]->(p) "
    f"WITH i, p, st, collect(DISTINCT a.`{MEMORY_WARRANT}`) AS warrants "
    f"OPTIONAL MATCH (o:`{IBIS_ARGUMENT}`)-[:`{IBIS_OPPOSES}`]->(p) "
    f"RETURN i.id AS issue, p.id AS id, p.`{DCTERMS_DESC}` AS text, st.id AS status, "
    f"warrants, collect(DISTINCT o.`{MEMORY_WARRANT}`) AS against "
    f"ORDER BY issue, id LIMIT {READ_LIMIT + 1}")


def _short_status(iri) -> Optional[str]:
    return str(iri).rsplit("status-", 1)[-1] if iri else None


#: The key :func:`stamped_passes` keeps the record ids to leave out under.
SKIP = "\x00skip"


def stamped_passes(read: Callable, resolve: Callable, project: str,
                   urls: Sequence[str]) -> dict:
    """url -> the newest passes of its unit concepts (:func:`link_targets`)
    whose stamp (``records.stamp_id`` of the pass's own ``gen``) exists and
    is not torn: what the linked-claims table reads. A url whose units have
    no such pass is absent. Under :data:`SKIP`, the enrich records of those
    passes whose enrich stamp is absent (half written): their claims get no
    handle. One target read, one pass read and one presence read for all
    ``urls`` (a caller with many units reads once and passes the result to
    :func:`linked_claims`)."""
    targets = link_targets(read, project, urls)
    units = sorted({i for ids in targets.values() for i in ids})
    if not units:
        return {}
    newest: dict = {}
    for chunk in _chunks(units):
        newest.update(newest_passes(read, chunk))
    stamp, enrich = {}, {}
    for p in newest.values():
        try:
            g = int(p.get("gen") or 0)
        except (TypeError, ValueError):
            continue
        stamp[resolve(R.stamp_id(p["id"], g))] = p["id"]
        enrich[resolve(R.enrich_id(p["id"], R.ENRICH_GEN))] = resolve(
            R.enrich_stamp_id(p["id"], R.ENRICH_GEN))
    present: dict = {}
    for chunk in _chunks(sorted({*stamp, *enrich, *enrich.values()})):
        present.update({r["id"]: bool(r.get("torn")) for r in read(PRESENT, {"ids": chunk}) or []})
    done = {stamp[i] for i, torn in present.items() if i in stamp and not torn}
    out: dict = {}
    for url, ids in targets.items():
        passes = sorted(newest[u]["id"] for u in ids if u in newest and newest[u]["id"] in done)
        if passes:
            out[url] = passes
    # An enrich record counts only with its enrich stamp present and not torn
    # (a torn stamp is a half-written one, as for the pass stamp above).
    skip = sorted(r for r, st in enrich.items() if r in present and present.get(st) is not False)
    if out:
        out[SKIP] = skip
    return out


def linked_claims(read: Callable, resolve: Callable, project: str, scopes: Sequence[str],
                  urls: Sequence[str], own: str = "", *, passes: Optional[dict] = None) -> list:
    """The claim chains the units of ``urls`` recorded (cross-source links
    CR): ``[{id, question, status, positions: [{id, text, status,
    warrants}]}]``, Issues in url order then id order, each once, positions
    in id order. Only claims of each linked unit's newest stamped pass are
    read (:func:`stamped_passes`). Read-only and bounded: one read per url
    (:data:`LINKED_LIMIT` Issues, a truncated read gives none of that url),
    one for their Positions (of the same passes). The writer turns it into the handle table
    (``construal.handle_table``). ``own``: the reading unit's concept, whose
    own Issues and Positions are left out. ``passes``: :func:`stamped_passes`
    already read for (at least) these urls, so a caller asking for many
    units reads them once (``enrich.candidates``)."""
    order: list = []
    rows: dict = {}
    read_passes: set = set()
    if passes is None:
        passes = stamped_passes(read, resolve, project,
                                [u for u in urls if isinstance(u, str) and u])
    for url in dict.fromkeys(u for u in urls if isinstance(u, str) and u):
        if url not in passes:
            continue
        got = read(LINKED_ISSUES, {"scopes": list(scopes), "url": url, "unit": own,
                                   "passes": passes[url], "skip": passes.get(SKIP, [])}) or []
        if len(got) > LINKED_LIMIT:
            continue
        read_passes.update(passes[url])
        for r in got:
            if r["id"] not in rows:
                rows[r["id"]] = {"id": r["id"], "question": r.get("question"),
                                 "status": _short_status(r.get("status")), "positions": []}
                order.append(r["id"])
    if not order:
        return []
    for chunk in _chunks(order):
        got = read(LINKED_POSITIONS, {"ids": chunk, "unit": own,
                                      "passes": sorted(read_passes),
                                      "skip": passes.get(SKIP, [])}) or []
        if len(got) > READ_LIMIT:
            raise ReadTruncated("malformed: linked positions read truncated")
        for r in got:
            iss = rows.get(r.get("issue"))
            if iss is not None:
                iss["positions"].append({"id": r["id"], "text": r.get("text"),
                                         "status": _short_status(r.get("status")),
                                         "warrants": sorted(w for w in (r.get("warrants") or ())
                                                            if isinstance(w, str)),
                                         "against": sorted(w for w in (r.get("against") or ())
                                                           if isinstance(w, str))})
    return [rows[i] for i in order]


# ── prior claims (delta construal) ─────────────────────────────────────────

PRIOR = (
    f"MATCH (e:`{MEMORY_EVIDENCE}`)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
    f"WHERE s.id IN $scopes AND e.`{MEMORY_URI}` = $url "
    f"RETURN e.id AS id, e.`{DCTERMS_DESC}` AS description ORDER BY e.id LIMIT {PRIOR_LIMIT}")

#: :data:`PRIOR` for a unit's own canonical URL: the Evidence of that URL
#: that is not derived from the unit's own concept, i.e. what another source
#: of the project recorded for it. The own concept's earlier passes are left
#: out.
PRIOR_OTHERS = (
    f"MATCH (e:`{MEMORY_EVIDENCE}`)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
    f"WHERE s.id IN $scopes AND e.`{MEMORY_URI}` = $url "
    f"OPTIONAL MATCH (e){_OF_OWN_UNIT} "
    f"WITH DISTINCT e, own WHERE own IS NULL "
    f"RETURN e.id AS id, e.`{DCTERMS_DESC}` AS description ORDER BY e.id LIMIT {PRIOR_LIMIT}")


def prior_claims(read: Callable, scopes: Sequence[str], url: str,
                 exclude_unit: Optional[str] = None) -> list:
    """The claims already recorded for ``url``: the Evidence in ``scopes``
    (the harvested child scope and the project scope) whose ``memory:uri`` is
    the url, as text with the claim marker removed. Passed read-only to the
    construer for a delta construal; never written back.

    @param exclude_unit A unit concept IRI: its own claims are left out
        (:data:`PRIOR_OTHERS`, the read of a unit's own URL)
    """
    if exclude_unit:
        rows = read(PRIOR_OTHERS, {"scopes": list(scopes), "url": url, "unit": exclude_unit})
    else:
        rows = read(PRIOR, {"scopes": list(scopes), "url": url})
    out = []
    for r in rows or []:
        text = r.get("description") or ""
        m = nm_lines.match_marker("claim_marker", text)
        out.append(text[m.end():] if m else text)
    return out


# ── open issues of a project (repeats across units) ───

#: Bound of the open-issues read of one project; a read that reaches it is
#: not trusted (no repeat is found, so nothing is lost: the issue is written).
OPEN_ISSUES_LIMIT = 5000

#: The open Issues the backfill recorded in a project's harvested scope
#: (tagged ``backfill-derived``) for any unit concept but ``$unit``, with
#: their Positions' ids and text. Keyed by the project, not by the source:
#: a walk of Issue <- record <- pass <- unit <- registration would miss an
#: open question another source of the project (or an adopted v1 concept,
#: which has no edge to a registration) had already recorded, and write it
#: again.
OPEN_ISSUES = (
    f"MATCH (i:`{IBIS_ISSUE}`)-[:`{DCTERMS_IS_PART_OF}`]->(h {{id: $harvested}}) "
    f"MATCH (i)-[:`{MEMORY_STATUS}`]->(s {{id: $open}}) "
    f"MATCH (i)-[:`{DCTERMS_SUBJECT}`]->(t {{id: $tag}}) "
    f"OPTIONAL MATCH (i){_OF_OWN_UNIT} "
    f"WITH DISTINCT i, own WHERE own IS NULL "
    f"OPTIONAL MATCH (q)-[:`{IBIS_RESPONDS_TO}`]->(i) "
    f"RETURN i.id AS id, i.`{DCTERMS_DESC}` AS question, "
    f"collect(DISTINCT [q.id, q.`{DCTERMS_DESC}`]) AS positions "
    f"ORDER BY id LIMIT {OPEN_ISSUES_LIMIT + 1}")


def open_issues(read: Callable, harvested: str, unit_iri: str, tag: str) -> list:
    """``(issue id, question, {option words: position id})`` for every open
    Issue the project's other units recorded, whichever source wrote them: what
    ``construal.repeat_of`` compares an open issue with. It is read from the
    graph, never from a writer's memory, so it does not depend on which task
    or process wrote the other units. [] when the read reaches
    :data:`OPEN_ISSUES_LIMIT`.

    @param harvested The project's harvested scope (``records.Context.harvested``)
    @param unit_iri The unit's own concept: its own Issues are left out
    @param tag The ``backfill-derived`` tag concept (``Context.tag``)
    """
    from neptune_memory.backfill import construal as C
    rows = read(OPEN_ISSUES, {"harvested": harvested, "unit": unit_iri, "open": STATUS_OPEN,
                              "tag": tag}) or []
    if len(rows) > OPEN_ISSUES_LIMIT:
        import sys
        print(f"[bf2-write] the project has more than {OPEN_ISSUES_LIMIT} open questions; "
              "repeated questions are not looked for", file=sys.stderr, flush=True)
        return []
    out = []
    for r in rows:
        opts = {}
        for pid, text in r.get("positions") or []:
            if pid and isinstance(text, str):
                (w,) = C.position_words([text])
                opts.setdefault(w, pid)
        if r.get("id") and isinstance(r.get("question"), str):
            out.append((r["id"], r["question"], opts))
    return out


# ── evidence for status ────────────────────────────────────────────────────

MANIFESTS = (
    f"MATCH (m:`{_RESOURCE}`)-[:`{PROV_DERIVED_FROM}`]->(reg {{id: $reg}}) "
    f"MATCH (m)-[:`{DCTERMS_IS_PART_OF}`]->(run)-[:`{MEMORY_CONTEXT_SCOPE}`]->(p {{id: $project}}) "
    f"RETURN m.id AS id, m.`{DCTERMS_DESC}` AS description, m.`{DCTERMS_SOURCE}` AS source, "
    f"toString(m.`{DCTERMS_CREATED}`) AS created, run.id AS run "
    f"ORDER BY created DESC, id DESC LIMIT {MANIFEST_LIMIT}")

ORIGIN = (
    f"MATCH (w {{id: $reg}})-[:`{PROV_INFLUENCED_BY}`]->(i:`{MEMORY_INTERACTION}`) "
    f"WHERE i.`{DCTERMS_DESC}` STARTS WITH $summary RETURN count(i) AS n LIMIT 1")

def _present_query() -> str:
    from neptune_memory.graph import _CREATE_GUARD_NONCE
    return (f"UNWIND $ids AS i MATCH (n {{id: i}}) "
            f"RETURN n.id AS id, n.`{_CREATE_GUARD_NONCE}` IS NOT NULL AS torn")


#: id -> torn for the ids that exist (the C18 writer token still on a node).
PRESENT = _present_query()

#: description and source of the ids that exist (stamps, construal records).
RECORDS = (f"UNWIND $ids AS i MATCH (n {{id: i}}) RETURN n.id AS id, "
           f"n.`{DCTERMS_DESC}` AS description, n.`{DCTERMS_SOURCE}` AS source")

ISSUES = (
    f"UNWIND $ids AS i MATCH (n:`{IBIS_ISSUE}` {{id: i}}) "
    f"OPTIONAL MATCH (n)-[:`{MEMORY_STATUS}`]->(s) "
    f"OPTIONAL MATCH (d:`{MEMORY_DECISION}`)-[:`{MEMORY_RATIONALE_IN}`]->(n) "
    f"OPTIONAL MATCH (d)-[:`{MEMORY_STATUS}`]->(ds) "
    f"RETURN n.id AS id, s.id AS status, collect(DISTINCT [d.id, ds.id]) AS decisions "
    f"LIMIT {READ_LIMIT + 1}")


#: An Issue's status and its positions' statuses (the resolve replay read).
POSITIONS = (
    f"MATCH (i {{id: $iid}}) OPTIONAL MATCH (i)-[:`{MEMORY_STATUS}`]->(s) "
    f"OPTIONAL MATCH (p)-[:`{IBIS_RESPONDS_TO}`]->(i) "
    f"OPTIONAL MATCH (p)-[:`{MEMORY_STATUS}`]->(ps) "
    f"RETURN s.id AS status, collect(DISTINCT [p.id, ps.id]) AS positions LIMIT 1")

#: The Decisions whose rationale is one Issue (the Decision replay read).
DECISIONS = (f"MATCH (d:`{MEMORY_DECISION}`)-[:`{MEMORY_RATIONALE_IN}`]->(i {{id: $iid}}) "
             f"RETURN d.id AS id LIMIT 2")

#: The Person NeptuneMemory keys on a login (``ActorCreate`` matches the same
#: property); the lowest id when several exist, so every writer picks the same
#: one (decision attribution).
PERSON = (f"MATCH (p:`{PROV_PERSON}` {{`{MEMORY_LOGIN}`: $login}}) "
          f"RETURN p.id AS id ORDER BY id LIMIT 1")

#: A pass's latest version's S3 object (the body replay read).
BODY = (f"MATCH (p {{id: $pid}})-[:`{IANA_LATEST_VER}`]->(v) "
        f"RETURN v.`{DCTERMS_SOURCE}` AS src LIMIT 1")

#: Items of a source with a construal record created since ``$since`` (the
#: run's start, same ``toString`` form): unit concept <- pass <- record, every
#: link ``prov:wasDerivedFrom`` (``records``). One aggregate row: status's
#: "items read (not yet checked)" count, never coverage.
READ_SINCE = (
    f"MATCH (u:`{_RESOURCE}`)-[:`{PROV_DERIVED_FROM}`]->(reg {{id: $reg}}) "
    f"MATCH (p:`{_RESOURCE}`)-[:`{PROV_DERIVED_FROM}`]->(u) "
    f"MATCH (c:`{_RESOURCE}`)-[:`{PROV_DERIVED_FROM}`]->(p) "
    f"WHERE c.`{DCTERMS_DESC}` CONTAINS 'nm-construal v' "
    f"AND toString(c.`{DCTERMS_CREATED}`) >= $since "
    f"RETURN count(DISTINCT u) AS n LIMIT 1")

#: A record's description and source (construal, manifest).
RECORD = (f"MATCH (n {{id: $nid}}) RETURN n.`{DCTERMS_DESC}` AS description, "
          f"n.`{DCTERMS_SOURCE}` AS source LIMIT 1")


@dataclass
class Evidence:
    """One source's evidence; the fields of ``status.SourceEvidence``."""

    manifest: Optional[object] = None
    covered: frozenset = frozenset()
    watermark: Optional[str] = None
    watermark_origin: Optional[str] = None
    fetched: int = 0
    counters: dict = field(default_factory=dict)
    depth: dict = field(default_factory=dict)
    construer_calls: int = 0
    tokens: int = 0
    tasks_done: bool = False
    blocked: Optional[str] = None
    manifest_iri: Optional[str] = None
    units: dict = field(default_factory=dict)
    #: Reason -> documents the newest manifest's listing left out (a docs
    #: source). ``{}`` when it counted none.
    skipped: dict = field(default_factory=dict)
    #: Items asked again alone because they answered nothing though their
    #: text carries decision markers, and the ones still empty after that
    #: (the construal records' ``retried`` and ``low_yield``).
    retried: int = 0
    low_yield: int = 0


def watermark_origin(read: Callable, reg: dict) -> Optional[str]:
    """``gate`` when the watermark CAS stamped the registration, ``seed``
    when a watermark exists without that stamp, None without a watermark."""
    if not reg.get("watermark"):
        return None
    iri = reg.get("_iri") or reg.get("id")
    if not iri:
        return "seed"
    rows = read(ORIGIN, {"reg": iri, "summary": GATE_SUMMARY + str(reg.get("source_key"))}) or []
    return "gate" if rows and int(rows[0].get("n") or 0) > 0 else "seed"


def _manifest(read, load_json, reg_iri, project, counters, skip_runs=frozenset(),
              by_id: Optional[tuple] = None):
    """(core.Manifest, unit entries, manifest iri, skip counts) of the newest
    contiguous manifest, or (None, [], None, {}). A manifest of a run in
    ``skip_runs`` (a run stopped by hand) is not the source's list and
    is passed over. The skip counts are the listing's left-out documents
    (``records.manifest_skipped``).

    @param by_id ``(run scope, manifest iri)`` of the newest run: that list
        is read by its id first (one read, no fan-out)"""
    from neptune_memory.backfill import core
    import json as _json

    def parsed(r, counts):
        line = nm_lines.parse(r.get("description"))
        if not line or line.kind != "nm-manifest":
            counts["malformed"] = counts.get("malformed", 0) + 1
            return None
        if not line.fields.get("contiguous"):
            return None  # a repair window reports coverage only (R9)
        try:
            data = load_json(r.get("source") or "").decode("utf-8")
            if R.sha256_text(data) != line.fields["sha256"]:
                raise ValueError("sha mismatch")
            doc = _json.loads(data)
            units = doc["units"]
            if len(units) != line.fields["units"]:
                raise ValueError("unit count mismatch")
        except Exception:  # noqa: BLE001 — an unreadable manifest is malformed, never trusted
            counts["malformed"] = counts.get("malformed", 0) + 1
            return None
        entries = [core.ManifestEntry(u["key"], u["cursor"], bool(u.get("lookback")))
                   for u in units]
        # The line's counts, then every count the manifest JSON keeps (a
        # count can have no line field).
        skipped = dict(R.manifest_skipped(line.fields), **R.manifest_json_skipped(doc))
        return (core.Manifest(line.fields["source_key"], "", tuple(entries), True,
                              bool(line.fields.get("exhausted"))), units, r["id"], skipped)

    if by_id is not None and by_id[0] not in skip_runs:
        # The newest run's own list, read by its id (status-slowness §5.5):
        # MANIFESTS matches every Resource derived from the registration
        # (11,236 on valkey-github) to find one, and the newest run's list
        # is the newest one it would return. Only a valid list is taken
        # here, and nothing is counted: anything else (no list yet, a repair
        # window, a damaged list) goes to the list read below, which counts
        # and passes over it as before.
        got = read(RECORD, {"nid": by_id[1]}) or []
        hit = parsed(dict(got[0], id=by_id[1]), {}) if got else None
        if hit is not None:
            return hit
    for r in read(MANIFESTS, {"reg": reg_iri, "project": project}) or []:
        if r.get("run") in skip_runs:
            continue
        hit = parsed(r, counters)
        if hit is not None:
            return hit
    return None, [], None, {}


def _rev_covered(pass_rev: str, manifest_rev) -> bool:
    if isinstance(manifest_rev, int):
        try:
            return int(pass_rev) >= manifest_rev
        except (TypeError, ValueError):
            return False
    return pass_rev == str(manifest_rev)


def chain_complete(read: Callable, plans: Sequence, counters: dict) -> bool:
    """R24 5a/5b over one pass's claims: nodes present and not torn, Issue
    status present, decided Issues resolved with exactly one live Decision.

    An open issue whose Issue was not written is complete when its
    Arguments and Evidence are: it repeated another unit's open
    issue and was written onto that one, or it quotes nothing.
    Claims are written parent first, so an absent Issue with its Arguments
    present happens only then.

    One unit of :func:`chain_complete_batch`, which holds the rules."""
    return 0 in chain_complete_batch(read, {0: plans}, counters)


def chain_complete_batch(read: Callable, plans_by_unit: dict, counters: dict,
                         progress=None) -> set:
    """The units of ``plans_by_unit`` (unit -> its pass's claim plans) whose
    claim chain is complete (:func:`chain_complete`'s rules, per unit).

    The reads are shared: one PRESENT over every unit's node ids and one
    ISSUES over every candidate unit's Issues, each in chunks of
    :data:`BATCH` (status on valkey-github, 2026-11-26: about 19,400
    sequential reads, two per unit, became about 130). Each unit is then
    decided from the shared maps alone. Node ids are deterministic per pass
    and every read is by id, so a unit's answer and its counter increments
    are what a read of its own ids gives (``test_bf2_status_fast`` checks
    this against the one-unit call, also with ids shared across units).

    One difference: an ISSUES chunk that comes back truncated
    marks every candidate with an Issue in that chunk malformed, where the
    one-unit read marked only the unit whose own read truncated. It needs an
    Issue with more than about 40 status rows in a chunk of 500 ids, so it is
    not expected; when it happens the answer errs towards "not covered".

    @param progress optional :class:`Progress` (status only): a line per
        chunk phase, at most about every 5 s
    """
    ids_by = {u: [i for p in plans for i in p.node_ids()] for u, plans in plans_by_unit.items()}
    every = list(dict.fromkeys(i for ids in ids_by.values() for i in ids))
    have: dict = {}
    _start(progress, "PRESENT", len(every), "ids")
    done = 0
    for chunk in _chunks(every):
        for r in read(PRESENT, {"ids": chunk}) or []:
            have[r["id"]] = bool(r.get("torn"))
        done += len(chunk)
        _tick(progress, "PRESENT", done)
    out: set = set()
    candidates: dict = {}
    for u, plans in plans_by_unit.items():
        ids = ids_by[u]
        if not ids:
            out.add(u)
            continue
        mine = {i: have[i] for i in ids if i in have}
        torn = sum(1 for t in mine.values() if t)
        if torn:
            counters["malformed"] = counters.get("malformed", 0) + torn
            continue
        elsewhere = {p.issue for p in plans if p.kind == "issue" and p.issue not in mine}
        # A reason for a linked unit's Position (cross-source links CR)
        # writes only its own Argument, Evidence and rejected Positions, never
        # an Issue or Decision: it needs only those, and the linked Issue's
        # status and one live Decision stay with the unit that owns it.
        elsewhere |= {p.issue for p in plans if p.kind == "reason"}
        need = set()
        for p in plans:
            if p.kind == "reason":
                need |= set(p.node_ids())
            elif p.issue in elsewhere:
                need |= {i for q in p.positions if q.argument for i in (q.argument, *q.evidences)}
            else:
                need |= set(p.node_ids())
        if need - set(mine):
            continue
        candidates[u] = [p for p in plans if p.issue not in elsewhere]
    issue_ids = list(dict.fromkeys(p.issue for plans in candidates.values() for p in plans))
    issues: dict = {}
    truncated: set = set()
    _start(progress, "ISSUES", len(issue_ids), "ids")
    done = 0
    for chunk in _chunks(issue_ids):
        rows = read(ISSUES, {"ids": chunk}) or []
        done += len(chunk)
        _tick(progress, "ISSUES", done)
        if len(rows) > READ_LIMIT:
            # A truncated read is never trusted: every unit with an Issue in
            # it is malformed once, as the one-unit read counted it.
            truncated |= set(chunk)
            continue
        for r in rows:
            issues[r["id"]] = r
    for u, plans in candidates.items():
        if any(p.issue in truncated for p in plans):
            counters["malformed"] = counters.get("malformed", 0) + 1
            continue
        ok = True
        for p in plans:
            row = issues.get(p.issue)
            if not row or not row.get("status"):
                ok = False
                continue
            if p.kind != "decision":
                continue
            live = [d for d, s in (row.get("decisions") or []) if d and s != STATUS_SUPERSEDED]
            if not str(row["status"]).endswith("status-resolved") or not live:
                ok = False
            elif len(live) > 1:
                counters["duplicate_ids"] = counters.get("duplicate_ids", 0) + len(live) - 1
                ok = False
        if ok:
            out.add(u)
    return out


# ── progress lines of a long check (status only) ───────────────────────────

#: Seconds between two progress lines of one phase (its last line is always
#: printed).
PROGRESS_EVERY_S = 5.0
#: Construal objects fetched at once (S3 GETs are independent and idempotent).
FETCH_WORKERS = 12


def eta_text(seconds: float) -> str:
    """``40s``, ``2m40s`` or ``1h05m``."""
    s = max(0, int(round(seconds)))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


class Progress:
    """Flushed stderr lines while one source's coverage is checked:
    ``[bf2-status] <source> <phase> <done> of <total> <what>, <rate> per s,
    ETA <time>``. The ETA is what is left of the phase at its own rate so
    far. Operator output: the source key and phase names are not owner
    lines."""

    def __init__(self, source_key: str, *, write: Optional[Callable] = None,
                 every_s: float = PROGRESS_EVERY_S, clock: Optional[Callable] = None):
        import time
        self.key = source_key
        self.every_s = every_s
        self.clock = clock or time.monotonic
        self.write = write or self._stderr
        self.phases: dict = {}

    @staticmethod
    def _stderr(line: str) -> None:
        import sys
        print(line, file=sys.stderr, flush=True)

    def start(self, phase: str, total: int, what: str = "units") -> None:
        if int(total) <= 1:
            # One step (the list read by id): no progress line.
            self.phases.pop(phase, None)
            return
        now = self.clock()
        self.phases[phase] = {"t0": now, "last": now, "total": int(total), "what": what}

    def tick(self, phase: str, done: int) -> None:
        ph = self.phases.get(phase)
        if ph is None:
            return
        now = self.clock()
        if done < ph["total"] and now - ph["last"] < self.every_s:
            return
        ph["last"] = now
        took = max(now - ph["t0"], 1e-6)
        rate = done / took
        eta = (ph["total"] - done) / rate if rate > 0 else 0.0
        self.write(f"[bf2-status] {self.key} {phase} {done} of {ph['total']} {ph['what']}, "
                   f"{rate:.0f} per s, ETA {eta_text(eta)}")


def _start(progress, phase: str, total: int, what: str = "units") -> None:
    if progress is not None:
        progress.start(phase, total, what)


def _tick(progress, phase: str, done: int) -> None:
    if progress is not None:
        progress.tick(phase, done)


def _fetch_all(load_json: Callable, blobs: dict, uris: Sequence[str], progress=None) -> dict:
    """uri -> bytes or the exception its load raised, for ``uris`` not yet in
    ``blobs``, fetched :data:`FETCH_WORKERS` at a time; loaded bytes are kept
    in ``blobs`` (:func:`_blob`'s cache). A failed load is not kept there."""
    todo = [u for u in dict.fromkeys(uris) if u not in blobs]
    out: dict = {u: blobs[u] for u in uris if u in blobs}
    _start(progress, "construal fetch", len(todo))

    def one(uri):
        try:
            return uri, load_json(uri)
        except Exception as exc:  # noqa: BLE001 — the caller counts it malformed
            return uri, exc

    if len(todo) <= 1:
        got = map(one, todo)
    else:
        from concurrent.futures import ThreadPoolExecutor
        pool = ThreadPoolExecutor(max_workers=min(FETCH_WORKERS, len(todo)))
        got = pool.map(one, todo)
    done = 0
    try:
        for uri, data in got:
            out[uri] = data
            if not isinstance(data, Exception):
                blobs[uri] = data
            done += 1
            _tick(progress, "construal fetch", done)
    finally:
        if len(todo) > 1:
            # cancel_futures: a loop stopped early (an exception, Ctrl+C)
            # waits only for the fetches already running, each bounded by
            # the S3 client's botocore timeouts, never for the whole queue.
            # After a full loop nothing is queued.
            pool.shutdown(wait=True, cancel_futures=True)
    return out


def _fetch_again(load_json: Callable, blobs: dict, got: dict) -> None:
    """Fetch once more, one at a time, each object of ``got`` whose fetch
    failed transiently (:func:`transient`); the pool's 12 concurrent fetches
    make throttling likelier. Still transient: :class:`FetchFailed`. Any other
    failure stays in ``got`` and is counted malformed by the caller."""
    for uri, data in list(got.items()):
        if not isinstance(data, Exception) or not transient(data):
            continue
        try:
            got[uri] = blobs[uri] = load_json(uri)
        except Exception as exc:  # noqa: BLE001 — classified here
            if transient(exc):
                raise FetchFailed(f"a construal object was not read after a repeat: "
                                  f"{type(exc).__name__}") from exc
            got[uri] = exc


def source_evidence(read: Callable, load_json: Callable, resolve: Callable, project: str,
                    reg: dict, skip_runs=frozenset(), *, newest_run: Optional[str] = None,
                    progress=None) -> Evidence:
    """The evidence of one registered source (``registry.Registry`` entry).
    ``skip_runs``: run scopes whose manifests are passed over.

    @param newest_run the newest run's scope: its list is read by id first
        (:func:`_manifest`)
    @param progress optional :class:`Progress` (status only)

    The claim chains are checked together (:func:`chain_complete_batch`)
    after every construal object is fetched, :data:`FETCH_WORKERS` at a
    time; each unit's answer is the one-unit check's."""
    counters: dict = {}
    ev = Evidence(watermark=reg.get("watermark"))
    ev.watermark_origin = watermark_origin(read, reg)
    reg_iri = reg.get("_iri") or reg.get("id")
    by_id = None
    if newest_run and reg.get("source_key"):
        by_id = (newest_run, resolve(R.manifest_id(newest_run, reg["source_key"])))
    _start(progress, "manifest", 1)
    manifest, units, miri, skipped = _manifest(read, load_json, reg_iri, project, counters,
                                               frozenset(skip_runs or ()), by_id)
    _tick(progress, "manifest", 1)
    ev.manifest_iri = miri
    ev.skipped = skipped
    if manifest is None:
        ev.counters = counters
        return ev
    from neptune_memory.backfill import core
    ev.manifest = core.Manifest(manifest.source_key, reg.get("watermark_kind") or "",
                                manifest.units, True, manifest.exhausted,
                                manifest.lookback_s)
    unit_iris = [u["unit"] for u in units if u.get("unit")]
    chains: dict = {}
    _start(progress, "passes", len(unit_iris))
    try:
        newest = newest_passes(read, unit_iris, counters, chains)
    except ReadTruncated:
        counters["malformed"] = counters.get("malformed", 0) + 1
        counters["uncovered"] = len(units)
        ev.counters = counters
        return ev
    # Each item's own pass: a concept another source
    # also wrote a pass on is walked back to this item's pass, so that
    # source's pass is neither this one's newest nor its damage. Keyed by
    # item key: two items of one manifest never share a concept, but the
    # pass is chosen per item, not per concept.
    passes = {u["key"]: newest[u["unit"]] for u in units if u.get("unit") in newest}

    def _ids(keys):
        out = {}
        for k in keys:
            g = int(passes[k].get("gen") or 0)
            out[k] = (resolve(R.stamp_id(passes[k]["id"], g)),
                      resolve(R.construal_id(passes[k]["id"], g)))
        return out

    asked: set = set()

    def _read_present(ids, present):
        asked.update(i for pair in ids.values() for i in pair)
        for chunk in _chunks([i for pair in ids.values() for i in pair]):
            for r in read(RECORDS, {"ids": chunk}) or []:
                present[r["id"]] = r

    _tick(progress, "passes", len(unit_iris))
    ids = _ids(passes)
    present: dict = {}
    _start(progress, "records", len(ids))
    _read_present(ids, present)
    _tick(progress, "records", len(ids))
    blobs: dict = {}
    moved = []
    for u in units:
        k, chain = u["key"], chains.get(u.get("unit"))
        if k not in passes or not chain or len(chain) < 2:
            continue
        p = own_pass(read, load_json, resolve, k, passes[k], chain, present, blobs,
                     own_home=_own_home(read, u["unit"], reg.get("source_key")),
                     asked=frozenset(asked))
        if p is None:
            del passes[k]
        elif p["id"] != passes[k]["id"]:
            passes[k] = p
            moved.append(k)
    if moved:
        more = _ids(moved)
        _read_present(more, present)
        ids.update(more)
    ev.fetched = len(passes)
    stamp_ids = {k: v[0] for k, v in ids.items() if k in passes}
    record_ids = {k: v[1] for k, v in ids.items() if k in passes}
    for p in passes.values():
        counters["unembedded"] = counters.get("unembedded", 0) + int(p.get("unemb") or 0)
    covered = set()
    #: unit key -> (pass, record row, parsed line): claimed units, checked below.
    claimed: dict = {}
    for u in units:
        k = u["key"]
        p = passes.get(k)
        if not p or not _rev_covered(p.get("rev"), u.get("rev", u["cursor"])):
            continue
        if stamp_ids[k] not in present or record_ids[k] not in present:
            continue
        rec = present[record_ids[k]]
        line = nm_lines.parse(rec.get("description"))
        if not line or line.kind != "nm-construal" or line.fields.get("pass") != p["id"]:
            counters["malformed"] = counters.get("malformed", 0) + 1
            continue
        # Model calls and tokens of the batch, on its first pass's record
        # only (records.construal_doc), so this sum counts each batch once.
        # A record written by an older version carries neither.
        ev.construer_calls += int(line.fields.get("calls") or 0)
        ev.tokens += int(line.fields.get("tokens") or 0)
        # Low-yield items of this pass; a record written
        # by an older version carries neither.
        ev.retried += int(line.fields.get("retried") or 0)
        ev.low_yield += int(line.fields.get("low_yield") or 0)
        if line.fields.get("claims", 0) > 0:
            claimed[k] = (p, rec, line)
            continue
        covered.add(u["key"])
    # The construal objects of every claimed unit, fetched together (each
    # record has its own object, so the cache never hits on valkey-github).
    got = _fetch_all(load_json, blobs, [rec.get("source") or "" for _p, rec, _l in
                                        claimed.values()], progress)
    _fetch_again(load_json, blobs, got)
    plans_by_unit: dict = {}
    _start(progress, "decide", len(claimed))
    for n, (k, (p, rec, line)) in enumerate(claimed.items(), 1):
        try:
            data = got.get(rec.get("source") or "")
            if data is None or isinstance(data, Exception):
                raise ValueError("unreadable")
            data = data.decode("utf-8")
            if R.sha256_text(data) != line.fields["sha256"]:
                raise ValueError("sha mismatch")
            uc, targets = R.load_stored(data, k)
        except Exception:  # noqa: BLE001 — unreadable record: malformed, not covered
            counters["malformed"] = counters.get("malformed", 0) + 1
        else:
            plans_by_unit[k] = R.plan_claims(p["id"], int(p.get("gen") or 0), uc, resolve,
                                             targets=targets)
        _tick(progress, "decide", n)
    covered |= chain_complete_batch(read, plans_by_unit, counters, progress)
    ev.covered = frozenset(covered)
    ev.units = {u["key"]: u.get("unit") for u in units}
    counters["uncovered"] = len([u for u in units if u["key"] not in covered])
    ev.counters = counters
    return ev


def read_evidence(project: str, reg, *, read: Callable = None, load_json: Callable = None,
                  resolve: Callable = None, skip_runs=frozenset(), newest_run: Optional[str] = None,
                  progress: Optional[Callable] = None, keys=None) -> dict:
    """source_key -> :class:`Evidence` for every enabled source of ``reg``
    (a ``registry.Registry``). ``skip_runs``: run scopes stopped by hand,
    whose manifests are not the source's list (``runs.revoked_ids``).

    @param newest_run the newest run's scope (its lists are read by id)
    @param progress source key -> :class:`Progress` (status only)
    @param keys only these source keys (None: every enabled source)"""
    if read is None or load_json is None or resolve is None:
        from neptune_memory.backfill.writer import GraphStore
        gs = GraphStore()
        read, load_json, resolve = read or gs.read, load_json or gs.load_json, resolve or gs.resolve
    out = {}
    for s in reg.sources:
        if s.get("enabled") is True and (keys is None or s.get("source_key") in keys):
            kw = {}
            if newest_run:
                kw["newest_run"] = newest_run
            if progress:
                kw["progress"] = progress(s["source_key"])
            out[s["source_key"]] = source_evidence(read, load_json, resolve, project, s,
                                                   skip_runs, **kw)
    return out


__all__ = ["newest_passes", "own_pass", "record_unit", "ReadTruncated", "FetchFailed", "transient", "READ_LIMIT", "adoption_map", "AdoptionTruncated", "prior_claims", "Evidence",
           "PRIOR_OTHERS",
           "OPEN_ISSUES", "OPEN_ISSUES_LIMIT", "open_issues",
           "watermark_origin", "chain_complete", "chain_complete_batch", "source_evidence",
           "read_evidence", "Progress",
           "GATE_SUMMARY", "PASSES", "ADOPTION", "PRIOR", "MANIFESTS", "ORIGIN", "ISSUES", "PRESENT",
           "RECORDS", "POSITIONS", "PERSON"]
