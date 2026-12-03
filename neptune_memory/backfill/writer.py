# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 writer: construal output to graph records (design R24, R25, R26, R38).

Per source: the manifest record (once, when the listing is exhausted); per
unit, in this order (design §4.3 v3.3):

    unit concept (CreateEntity, adopted by URL when one exists)
      -> pass record (CreateEntity, no dcterms:source)
      -> body (ResourceUpdate(content_body, expected_version=0), lazy v/1)
      -> construe in memory (one call per batch of <= 12 units, k in flight)
      -> construal record (content-addressed S3 JSON, then CreateEntity)
      -> claims parent-first: Issue -> Position -> Argument -> Evidence
         (CreateEntity each) -> IBISResolveIssue -> [Person] -> DecisionCreate
      -> construed stamp (CreateEntity, last)

What makes it safe to retry and replay:

* **Deterministic ids** (``records.py``) and 5-guard's explicit-``@id`` MERGE
  guard: a second create of an id is ``Entity already exists`` and is treated
  as present (R24).
* **The construal record is the transform.** A pass that has one is never
  sent to the model again; its claims are written from the stored JSON, so
  ordinals are stable whatever the model would say now. The loser of a
  concurrent construal-record create discards its own batch and loads the
  winner's (R24 item 1).
* **Id-keyed resume.** An attempt that did not create the construal record
  reads which claim ids exist (one ``UNWIND``, with a torn flag) and writes
  only the missing ones; an attempt that created it skips the read.
* **The resolve CAS is the Decision token**: only the writer whose own
  ``IBISResolveIssue`` moved the Issue open -> resolved calls
  ``DecisionCreate``. A writer that finds it already resolved pre-reads the
  Decision; none found means the resolving writer died, and the unit waits
  one requeue (:class:`TokenLost`) unless the caller says this attempt is
  that requeue.
* **Single writer thread** per work task: construal calls run ``k`` at a time,
  graph writes only on the calling thread (F12, PERF P2-M3). The next batch's
  model calls may run one batch ahead on one ``bf2-prefetch`` thread
  (:class:`Prefetch`); they share the ``k`` slots and write nothing.
* **Reads a create already answers are not sent**: a unit
  concept, pass or Issue this call's own ``CreateEntity`` made has no
  newest pass, body, stamp, construal record, adopted Position or Decision
  yet, since each of those is written after it (parent first) and a stale
  attempt's writes are refused (R35). Every read is still sent for a node
  that existed before the call.
* **Fail-closed redaction**: every harvested string the
  writer stores passes ``redact_harvested``; a missing scanner raises
  ``RedactionUnavailable`` before the first write.
* **The attempt fence** (R35): a write the fence refused raises
  ``graph.LeaseLost``. It is never one unit's block: it goes through every
  catch-all here to the executor, which writes nothing more.

Rules: the MERGE guard carrier is ``memory:writerNonce``; claims stay in
the harvested child scope; the model is recorded on each construal; each
Evidence carries the citation sentence.

Not here: the torn-node repair form (needs a fourth raw write shape),
adoption of the s3 and file shapes, the shrink guard's
Slack part rules, the executor.

@module neptune_memory.backfill.writer
"""
from __future__ import annotations

import contextlib
import json
import sys
import threading
from dataclasses import dataclass, field, replace as _replace
from typing import Callable, Iterable, Optional, Protocol, Sequence

from pydantic import ValidationError

from neptune_memory.backfill import construal as C
from neptune_memory.backfill import faults, records as R
from neptune_memory.backfill.redaction import RedactionUnavailable
from neptune_memory.backfill.units import Unit
from neptune_memory.graph import LeaseLost

#: Owner lines (each passes owner_text_ok; test_bf2_writer pins them). Each
#: starts with a plain word: executor.first_held lowers that first letter
#: (review-2 N7), and diagnose.cause_of matches DAMAGED_ITEM's first sentence.
#: Neither body-changed line promises a retry: the pass's saved copy does not
#: change, so the next run would stop on it again (valkey-github).
#: BODY_CHANGED is any adapter's (a saved copy that is not the pass's text);
#: BODY_CHANGED_CODE is a code re-read of the same commit (R26).
BODY_CHANGED = ("A newer copy of this item has the same version but different text, so it "
                "was not saved. Its text differs from the saved copy and running again stops "
                "here again, so ask the person who looks after NeptuneMemory on this computer "
                "to compare the two.")
BODY_CHANGED_CODE = ("A newer copy of this item has the same version but different text, so "
                     "it was not saved. The commit's own text differs from the saved copy, not "
                     "only git's shortened ids, and reading it again gives the same text, so "
                     "ask the person who looks after NeptuneMemory on this computer to compare "
                     "the two.")
CONSTRUAL_UNREADABLE = ("What the backfill read in this item could not be loaded back, so "
                        "nothing new was saved for it. The next run tries again.")
WAITING_FOR_DECISION = ("Another run is finishing this item's decision. The next run checks "
                        "it again.")
DAMAGED_ITEM = ("A record of this item was left half written, so it is not counted as read. "
                "Ask the person who looks after NeptuneMemory on this computer to repair it.")
NOT_SAVED = "Something from this item could not be saved. The next run tries again."
#: A claim of a linked item this item adds to is no longer in the graph
#: (cross-source links CR; ``Writer._linked_targets``).
LINKED_MISSING = ("Something this item adds to is no longer saved, so this item was not "
                  "finished. Ask the person who looks after NeptuneMemory on this computer "
                  "to check it.")
#: ``CreateEntity``'s refusals of a reference to a node that does not exist:
#: the pre-write validation's, and the guarded write's when the node went
#: between the two (``graph.py``).
NOT_FOUND = ("Reference target not found", "reference_target_missing")
#: ``ResourceUpdate(references=...)``'s refusal of a target that does not exist.
REFERENCE_GONE = "Reference target not found"

ALREADY = "already exists"


class WriteBlocked(Exception):
    """One unit could not be written; nothing after the failed write ran.

    @property cause Machine cause (``body-changed``, ``construal-unreadable``,
        ``decision-token``, ``torn``, ``write-failed``)
    @property owner_line Plain sentence for the owner
    @property verdict_class ``transient`` (retry) or ``config`` (needs a person)
    """

    def __init__(self, unit_key: str, cause: str, owner_line: str,
                 verdict_class: str = "transient", detail: str = ""):
        super().__init__(f"{unit_key}: {cause}{': ' + detail if detail else ''}")
        self.unit_key = unit_key
        self.cause = cause
        self.owner_line = owner_line
        self.verdict_class = verdict_class
        self.detail = detail


class TokenLost(WriteBlocked):
    """The Issue was resolved by another attempt and no Decision exists yet:
    wait one requeue (design R24 3a)."""


class _Stopped(Exception):
    """A :class:`Prefetch` was closed before all its calls were made."""


class _Stoppable:
    """The construer of a :class:`Prefetch`: once it is closed, the next
    model call raises :class:`_Stopped` instead of being sent (it is not a
    ``ConstrualFailed``, so ``construe_halving`` does not halve on it)."""

    def __init__(self, inner, stop: threading.Event):
        self._inner, self._stop = inner, stop

    def complete(self, prompt):
        if self._stop.is_set():
            raise _Stopped()
        return self._inner.complete(prompt)

    def __getattr__(self, name):
        return getattr(self._inner, name)


# ── the store seam ─────────────────────────────────────────────────────────

class Store(Protocol):
    """Every graph and S3 touch of the writer. ``GraphStore`` is the real one
    (typed tools in-process); tests pass an in-memory double."""

    def resolve(self, node_id: str) -> str: ...

    def create(self, doc: dict) -> dict: ...

    def update_body(self, pass_iri: str, body: str) -> dict: ...

    def body_sha(self, pass_iri: str) -> Optional[str]: ...

    def body_text(self, pass_iri: str) -> Optional[str]: ...

    def upload_json(self, record_id: str, name: str, data: bytes) -> str: ...

    def load_json(self, uri: str) -> bytes: ...

    def record(self, node_id: str) -> Optional[dict]: ...

    def present(self, ids: Sequence[str]) -> dict: ...

    def issue_state(self, issue_iri: str) -> tuple: ...

    def resolve_issue(self, issue_iri: str, position_iri: str) -> dict: ...

    def decisions_for(self, issue_iri: str) -> list: ...

    def decision_create(self, question: str, answer: str, issue_iri: str, scope: str,
                        attributed_to: Optional[str] = None) -> dict: ...

    def person(self, login: str) -> Optional[str]: ...

    def newest_pass(self, unit_iri: str) -> Optional[dict]: ...

    def unit_passes(self, unit_iri: str) -> list: ...

    def by_url(self, project: str, urls: Sequence[str],
               source_key: Optional[str] = None) -> dict: ...

    def prior_claims(self, scopes: Sequence[str], url: str,
                     exclude_unit: Optional[str] = None) -> list: ...

    def open_issues(self, harvested: str, unit_iri: str, tag: str) -> list: ...

    def link_targets(self, project: str, urls: Sequence[str]) -> dict: ...

    def linked_claims(self, project: str, scopes: Sequence[str], urls: Sequence[str],
                      own: str = "", passes: Optional[dict] = None) -> list: ...

    def stamped_passes(self, project: str, urls: Sequence[str]) -> dict: ...

    def references(self, ids: Sequence[str]) -> dict: ...

    def add_references(self, src: str, tgts: Sequence[str]) -> bool: ...


def _first_difference(stored: Optional[str], body: str) -> str:
    """Operator detail of a ``body-changed`` code re-read: the first line
    that differs from the saved copy after normalising git's shortened ids,
    or that the pass has no saved copy to compare (only its hash)."""
    if stored is None:
        return "no saved copy; the text matches the pass's hash at no id length"
    a = R.normalise_code_body(stored).split("\n")
    b = R.normalise_code_body(body).split("\n")
    for i, (x, y) in enumerate(zip(a, b), 1):
        if x != y:
            return f"line {i} differs"
    return f"saved copy has {len(a)} lines, this read {len(b)}"


def _unit_of(key: str) -> str:
    """The unit key of an item key: a unit's, a part's (``#part``) or a
    piece's (``#sub``)."""
    return C.part_unit(key.split("#sub", 1)[0])


@dataclass
class _Chain:
    """The stored records of one pass: ``records`` holds
    ``(record id, UnitConstrual, fill number)`` in order, the construal
    record first (fill 0); ``gaps`` the items the last one names as unread
    (none: the pass is fully read), and ``next_fill`` the number of the fill
    record that will hold their claims."""

    records: list = field(default_factory=list)
    gaps: list = field(default_factory=list)
    next_fill: int = 0

    def claims(self) -> int:
        return sum(len(uc.decisions) + len(uc.open_issues) for _, uc, _ in self.records)


def _is_already(reply_or_exc) -> bool:
    return ALREADY in str(reply_or_exc)


def _failed(unit_key: str, exc: Exception) -> "WriteBlocked":
    """A store call that raised: this unit is blocked [transient], the rest
    of the batch goes on (the next run retries it)."""
    return WriteBlocked(unit_key, "write-failed", NOT_SAVED,
                        detail=f"{type(exc).__name__}: {str(exc)[:160]}")


@dataclass
class UnitResult:
    """What the writer did for one unit."""

    unit_key: str
    unit_iri: str = ""
    pass_iri: str = ""
    adopted: bool = False
    construed: bool = False
    construer_calls: int = 0
    created: list = field(default_factory=list)
    unembedded: list = field(default_factory=list)
    blocked: Optional[WriteBlocked] = None
    #: The construer could not answer for this unit, even alone
    #: (``construal.ItemFailure``): skipped and named, not blocked.
    skipped: Optional[object] = None
    #: The unit was sent to the construer (``Writer.enrich``: what the
    #: ``enrich`` verb's ``--limit`` counts).
    asked: bool = False


@dataclass
class Staged:
    unit: Unit
    unit_iri: str
    pass_iri: str
    sha: str
    body: str
    citation: R.CitationContext
    result: UnitResult
    #: This attempt's own ``CreateEntity`` created the pass record:
    #: its stamp and construal record cannot exist yet, since both
    #: are written after the pass (parent first), so they are not read.
    fresh: bool = False


@dataclass
class Prefetch:
    """Model calls for the next batch, started before it is staged:
    one batch ahead, on one ``bf2-prefetch`` thread. Built on the
    writer thread (redaction, prompts and the linked-prior reads stay
    there); the thread only calls the model. Nothing it returns is written
    until :meth:`Writer.write` folds it, after that batch is staged, and
    only when the units needing the model are exactly the ones it asked
    about with the same text; otherwise it is discarded and the batch is
    construed as before. Its calls are counted either way."""

    keys: list
    shas: dict
    plan: object
    stop: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    results: list = field(default_factory=list)
    error: Optional[BaseException] = None
    thread: Optional[threading.Thread] = None

    def wait(self) -> None:
        self.done.wait()

    def close(self) -> None:
        """Stop after the call in flight (abort): nothing more is asked and
        nothing is folded. The thread is a daemon, so a call still in flight
        never holds the process's exit."""
        self.stop.set()


class Writer:
    """Writes one source's units. One instance per work task.

    @param store The graph seam (``GraphStore()`` in production)
    @param ctx Where the records go (``records.Context``; full IRIs)
    @param construer The selected construer (``construer_select.select``)
    @param rules The pin's Construal rules block
    @param redact ``redact_harvested``; tests may wrap it
    @param concurrency Construal calls in flight (``construal.concurrency``)
    @param pool The host pool (``construal.HostPool.default()`` in production)
    @param token_requeued True when this attempt is the requeue after a
        :class:`TokenLost` (the executor knows). The executor sets
        it on an attempt with ``dispatch_gen > 1``; an attempt with gen 1
        waits (a task Submitted twice before its first Claim starts at gen 2).
        The attempt fence (R35) refuses an earlier attempt's write whose
        guard runs after this attempt's Claim. Neptune Analytics checks that
        guard against a snapshot, so a batch of gen N-1 whose snapshot
        predates the gen N Claim can still commit (a window of about one
        batch, after a stall of at least ``executor.LEASE_S``, 600 s); a
        second Decision is then counted by ``status`` (``duplicate_ids``) and
        repaired by superseding it. The full close, a MERGE on a Decision id
        derived from the Issue, is a follow-up
    @param events Optional ``events(name, **kw)`` recorder (tests, telemetry)
    @param prior unit key -> claims already recorded (delta construal); the
        caller reads them with ``coverage.prior_claims``
    """

    def __init__(self, store: Store, ctx: R.Context, *, construer=None, rules: str = "",
                 redact: Optional[Callable] = None, concurrency: int = 1, pool=None,
                 token_requeued: bool = False, events: Optional[Callable] = None,
                 source_label: str = "", prior: Optional[dict] = None):
        if redact is None:
            from neptune_memory.backfill.redaction import redact_harvested as redact
        self.store = store
        self.ctx = ctx
        self.construer = construer
        self.rules = rules
        self.redact = redact
        self.k = C.concurrency(concurrency)
        #: Model calls of this writer in flight, the next batch's included
        #: : at most ``k``.
        self._slots = threading.BoundedSemaphore(self.k)
        #: The next batch's model calls, started one batch ahead.
        self._ahead: Optional[Prefetch] = None
        self.pool = pool
        self.token_requeued = token_requeued
        self._events = events
        self.source_label = source_label or ctx.source_key
        self.prior = dict(prior or {})
        #: unit key -> ``construal.HandleTable``: the claims of the units it
        #: links to, by handle (cross-source links CR; :meth:`_linked_prior`).
        self.tables: dict = {}
        #: record id -> the handle -> id map its stored JSON carries.
        self._record_targets: dict = {}
        #: An enrich-only pass (:meth:`enrich`): the prompt says so, and only
        #: entries that enrich a linked claim are kept.
        self.enrich_only = False
        #: The enrichment generation of :meth:`enrich` (record and stamp ids).
        self.enrich_gen = R.ENRICH_GEN
        #: url -> the linked units' newest stamped passes, read once per
        #: batch (:meth:`_prime_passes`) for the tables of its units.
        self._passes: Optional[dict] = None
        #: unit key -> the questions its own stored records ask (:meth:`enrich`).
        self._own_questions: dict = {}
        self.construer_calls = 0
        #: Tokens the model reported for this writer's calls.
        self.input_tokens = 0
        self.output_tokens = 0
        #: Units of the last :meth:`write` the construer could not answer
        #: for, even alone (unit key -> ``construal.ItemFailure``).
        self.construal_failed: dict = {}
        #: (calls, tokens) of batches whose every unit was skipped, not on any
        #: construal record yet; the next batch's first record takes them. A
        #: work task whose last batches are all skipped leaves them in the
        #: worker log only.
        self._carry: tuple = (0, 0)
        self.input_bytes = 0
        self.writer_threads: set = set()
        self.blocked: list = []
        self._url_map: Optional[dict] = None
        #: URLs the run's adoption reads have asked: a URL the
        #: map has no entry for was asked and has no concept, or was never
        #: asked; only the second kind is read.
        self._asked: set = set()
        #: unit key -> the concept its manifest entry names: the run's frozen list (R36) decides the concept of
        #: every unit it holds, on every attempt (:meth:`use_manifest`).
        self._manifest_units: dict = {}
        #: login -> Person IRI, read or created once per writer.
        self._actors: dict = {}
        #: unit key -> (item keys not read, cause) for the units of the
        #: current :meth:`write` whose answer is partial.
        self._gaps: dict = {}
        #: unit key -> [items asked again for low yield, still empty], for
        #: the units of the current :meth:`write`.
        self._low: dict = {}

    # ── plumbing ───────────────────────────────────────────────────────────

    def _event(self, name: str, **kw) -> None:
        if self._events is not None:
            self._events(name, **kw)

    def _create(self, doc: dict, result: Optional[UnitResult] = None) -> bool:
        """Create one node; True when this call created it, False when it
        already existed. Graph writes happen on this thread only.

        Any other failure of a unit's create blocks that unit only
        ([transient], ``write-failed``); without a unit (the manifest) it
        raises, because the source cannot go on without its manifest.
        """
        self.writer_threads.add(threading.get_ident())
        try:
            reply = self.store.create(doc)
        except LeaseLost:
            raise  # R35: the attempt stops, not this unit
        except Exception as exc:  # noqa: BLE001 — the tool raises GraphError on a duplicate
            if _is_already(exc):
                self._event("exists", id=doc["@id"])
                return False
            if result is None:
                raise
            raise WriteBlocked(result.unit_key, "write-failed", NOT_SAVED,
                               detail=str(exc)[:200]) from exc
        if isinstance(reply, dict) and reply.get("error"):
            if _is_already(reply.get("error")) or _is_already(reply.get("message")):
                self._event("exists", id=doc["@id"])
                return False
            if result is None:
                raise RuntimeError(str(reply.get("error")))
            raise WriteBlocked(result.unit_key, "write-failed", NOT_SAVED,
                               detail=str(reply.get("error"))[:200])
        self._event("create", id=doc["@id"], type=doc["@type"])
        if result is not None:
            result.created.append(doc["@id"])
            if isinstance(reply, dict) and reply.get("warning") == "embedding_failed":
                result.unembedded.append(doc["@id"])
        return True

    def _full(self, node_id: str) -> str:
        return self.store.resolve(node_id)

    # ── manifest ───────────────────────────────────────────────────────────

    def write_manifest(self, run_scope: str, units: Sequence[dict], fields: dict,
                       skipped: Optional[dict] = None) -> str:
        """The manifest record of this source for one run, written once,
        when the listing is exhausted (design §4.6 Manifest record).

        @param units ``[{key, cursor, lookback, unit, rev}]`` in cursor order
        @param fields The ``nm-manifest`` fields other than ``source_key``,
            ``units`` and ``sha256``
        @param skipped The listing's skip counts by reason, every reason the
            fetcher counts; kept in the manifest JSON
            (``records.manifest_json``), as the line has no room for all
        @returns The record's full IRI
        """
        # Row 31: a missing scanner stops the source before its first write,
        # the manifest included (an empty string never reaches the scanner).
        self.redact("scanner probe")
        run_scope = self._full(run_scope)
        rid = self._full(R.manifest_id(run_scope, self.ctx.source_key))
        data = R.manifest_json(units, skipped)
        sha = R.sha256_text(data)
        if self.store.record(rid) is None:
            uri = self.store.upload_json(rid, f"manifest-{sha}.json", data.encode("utf-8"))
            self._create(R.manifest_doc(self.ctx, rid, run_scope, uri,
                                        dict(fields, units=len(units), sha256=sha)))
        self._event("manifest_written", id=rid)
        faults.fault_point("after_manifest")
        return rid

    # ── units ──────────────────────────────────────────────────────────────

    def _known(self, url: str) -> bool:
        """Whether the run's adoption map answers for ``url``."""
        return self._url_map is not None and (url in self._asked or url in self._url_map)

    def _adopt(self, urls: Sequence[str]) -> dict:
        """url -> existing concept id, for ``urls`` and every URL asked before.

        Another source's unit concept is not adopted (two package sources of one review each keep theirs). The executor's
        first attempt asks every URL of its list at once (one read per source
        per run, F12). A URL not asked yet is read when it is first met
       : before, the map of the first call was kept
        for the whole run, so a later batch's URL a v1 Resource holds was
        minted a new concept. An entry already in the map is kept."""
        missing = list(dict.fromkeys(u for u in urls if not self._known(u)))
        if self._url_map is None or missing:
            got = dict(self.store.by_url(self.ctx.project, missing,
                                         source_key=self.ctx.source_key) or {})
            if self._url_map is None:
                self._url_map = {}
            for k, v in got.items():
                self._url_map.setdefault(k, v)
            self._asked.update(missing)
        return self._url_map

    def use_manifest(self, entries: Sequence[dict]) -> None:
        """Write each unit of the run's manifest under the concept its entry
        names.

        The manifest is written once, before the first unit, with the
        concept :meth:`unit_iri` picked for every listed URL (R36: never
        listed twice in a run), and ``status`` reads each item's passes on
        that concept (``coverage.source_evidence``). A resumed attempt reads
        the stored manifest and asks no adoption read for its units, so a
        unit is written where status looks for it, as on the first attempt.

        @param entries The manifest's ``[{key, unit, ...}]``; an entry with
            no ``unit`` is left to the adoption read

        The entry is followed as written, without a new adoption read
        (L2, accepted): another source writing on a v1 Resource
        between this source's attempts is the concurrent shape the writer
        reads per item (``coverage.own_pass``), and a concept removed since
        the listing makes the pass write fail for that unit (a reference to
        a missing node), never a silent write elsewhere.
        """
        for e in entries or ():
            if isinstance(e, dict) and e.get("key") and e.get("unit"):
                self._manifest_units[e["key"]] = self._full(e["unit"])

    def unit_iri(self, url: str, unit_key: str, urls: Sequence[str] = ()) -> str:
        """The concept a unit is written under: the one its manifest entry
        names, else the adopted one for its URL, else the v2-minted id (the
        rule :meth:`stage` applies). The executor needs it for the manifest,
        which is written before the first unit.

        @param urls Every URL of the run (the adoption read runs once for all)
        """
        if unit_key in self._manifest_units:
            return self._manifest_units[unit_key]
        adopted = self._adopt(list(urls) or [url])
        if url in adopted:
            return self._full(adopted[url])
        return self._full(R.unit_id(self.ctx.project, self.ctx.source_key, unit_key))

    def stage(self, units: Sequence[Unit], citations: Optional[dict] = None) -> list:
        """Unit concept, pass record and body for each unit; no model call.

        @param citations unit key -> ``records.CitationContext`` (fetcher
            metadata); a unit without one cites its title and link
        @returns ``Staged`` per unit not blocked; blocked units are added to
            :attr:`blocked`
        """
        citations = citations or {}
        # A unit its manifest names needs no adoption read.
        rest = [u.canonical_url for u in units if u.ref.key not in self._manifest_units]
        adopted = self._adopt(rest) if rest else (self._url_map or {})
        out = []
        for u in units:
            res = UnitResult(u.ref.key)
            try:
                out.append(self._stage_one(u, adopted, citations.get(u.ref.key), res))
            except WriteBlocked as exc:
                res.blocked = exc
                self.blocked.append(res)
            except (RedactionUnavailable, LeaseLost):
                raise  # row 31: nothing of this source may be written; R35: lease lost
            except Exception as exc:  # noqa: BLE001 — a graph/S3 error blocks this unit only
                res.blocked = _failed(u.ref.key, exc)
                self.blocked.append(res)
        self._link(out)
        return out

    def _link(self, staged: Sequence[Staged]) -> None:
        """``dcterms:references`` edges from each staged unit to the units its
        ``Unit.linked_urls`` name that exist now, whichever source wrote them
        (cross-source links: a pull request -> its merge commit, a commit ->
        its pull request, a pull request -> the issues it closes, a code
        review <-> its commits). One target read and one edge read per batch;
        one ``ResourceUpdate(references=...)`` per unit with a new edge (a
        metadata write under the unit's expected version, no new version), none when every edge is already there.

        Only a unit whose pass this attempt created (``Staged.fresh``) is
        linked: the links are written when the unit is first written, and a
        unit whose pass exists already (a replay or a resumed attempt of the
        same run, or a later run that reads it unchanged) is not read for
        links, so a replay writes nothing at all, whichever unit another
        source wrote since (replaying a review after its
        commit was written added the review's edge, an Interaction and a
        modified Resource; ``test_bf2_g_multisource``). A unit read again
        with changes gets a new pass and is linked again.

        A url no unit has yet links nothing and is not an error: when that
        unit is written later, its own links point back where its fetcher
        knows them (a merge commit's ``(#N)``), and the ``link`` verb writes
        the rest for units already written (``backfill.link``). A failed
        read or write is reported on stderr and leaves the unit as it is:
        links are not part of a unit's coverage. A lost lease still stops
        the attempt (R35)."""
        want = {st.unit_iri: [u for u in (st.unit.linked_urls or ()) if u != st.unit.canonical_url]
                for st in staged if st.fresh and st.unit_iri and st.unit.linked_urls}
        want = {k: v for k, v in want.items() if v}
        if not want:
            return
        try:
            found = self.store.link_targets(self.ctx.project, sorted({u for us in want.values()
                                                                      for u in us}))
            edges = {src: sorted({t for u in urls for t in found.get(u, ()) if t != src})
                     for src, urls in want.items()}
            edges = {k: v for k, v in edges.items() if v}
            have = self.store.references(sorted(edges)) if edges else {}
        except (RedactionUnavailable, LeaseLost):
            raise
        except Exception as exc:  # noqa: BLE001 — links are not coverage
            print(f"[bf2-write] links not read: {type(exc).__name__}: {str(exc)[:200]}",
                  file=sys.stderr, flush=True)
            return
        for src, tgts in edges.items():
            new = [t for t in tgts if t not in have.get(src, ())]
            if not new:
                continue
            try:
                self.writer_threads.add(threading.get_ident())
                wrote = self.store.add_references(src, new)
            except LeaseLost:
                raise
            except Exception as exc:  # noqa: BLE001 — links are not coverage
                print(f"[bf2-write] links of {src} not written: {type(exc).__name__}: "
                      f"{str(exc)[:200]}", file=sys.stderr, flush=True)
                continue
            if not wrote:
                # No target left at write time, or the write did not commit:
                # nothing to report; the ``link`` verb adds what is missing.
                print(f"[bf2-write] links of {src} not written: no target was found, or the "
                      "write did not commit", file=sys.stderr, flush=True)
                continue
            self._event("references", id=src, targets=new)

    def _stage_one(self, u: Unit, adopted: dict, cc, res: UnitResult) -> Staged:
        ctx = self.ctx
        title = self.redact(u.title)
        body = self.redact(u.body)
        url = u.canonical_url
        minted = self._full(R.unit_id(ctx.project, ctx.source_key, u.ref.key))
        made_unit = False
        named = self._manifest_units.get(u.ref.key)
        hit = self._full(adopted[url]) if url in adopted else None
        if named is not None and named != minted:
            # The manifest names an adopted concept: the one
            # the first attempt's adoption read found, on every attempt.
            unit_iri = named
            res.adopted = True
        elif hit is not None and (named is None or hit == named):
            # Found by URL: an adopted concept, or this source's own unit
            # from an earlier run (no create).
            unit_iri = hit
            res.adopted = unit_iri != minted
        else:
            # Minted, or the manifest names the minted id and the run's map
            # does not say it exists (a resumed attempt asks no adoption
            # read for listed units): it may not exist yet (an earlier
            # attempt stopped before this unit), and the create is a no-op
            # when it does.
            unit_iri = minted
            made_unit = self._create(R.unit_doc(ctx, unit_iri, u.ref.key, url, title, ref=u.ref,
                                                former_source=u.former_source), res)
            faults.fault_point("after_unit_create")
        res.unit_iri = unit_iri
        sha = R.sha256_text(body)
        from neptune_memory.backfill.coverage import ReadTruncated
        if made_unit:
            # This call created the unit concept, so no pass of it
            # exists. A pass derives from its unit and is written after it
            # (parent first), so an earlier attempt that wrote one would have
            # made this create find the unit; a stale attempt's writes are
            # refused by the fence (R35).
            prev = None
        else:
            try:
                prev = self.store.newest_pass(unit_iri)
            except ReadTruncated:
                # Without a trusted newest pass a new pass would fork the chain.
                raise WriteBlocked(u.ref.key, "read-truncated", DAMAGED_ITEM, "config") from None
        rev = str(u.ref.rev)
        same_pass = None
        if prev is not None and prev.get("rev") == rev and prev.get("sha256") != sha \
                and u.ref.adapter == "code":
            # A commit cannot change: a different hash for the same sha is a
            # truncated or altered fetch (R26, code units). Code only: a
            # document's rev is its update time, and a Slack thread's
            # its newest reply, so neither is a content hash. A copy that
            # differs only in git's shortened blob ids is the same body
            # (valkey-github 2026-11-29): it continues under the existing
            # pass with the exact text that pass was made from.
            body = self._same_code_body(u.ref.key, prev, body)
            sha = prev["sha256"]
            same_pass = prev["id"]
        pass_iri = same_pass or self._full(R.pass_id(unit_iri, rev, sha))
        res.pass_iri = pass_iri
        fresh = False
        if prev is None or prev.get("id") != pass_iri:
            line = R.PassLine(unit=unit_iri, rev=rev, coverage=f"{rev}/{rev}", sha256=sha,
                              bytes=len(body.encode("utf-8")), parts=f"1:{sha}", complete=True,
                              gen=ctx.g)
            fresh = self._create(R.pass_doc(ctx, pass_iri, line, title,
                                            prev.get("id") if prev else None), res)
        faults.fault_point("after_pass_create")
        self._write_body(u.ref.key, pass_iri, body, sha, fresh=fresh)
        faults.fault_point("after_pass_body")
        if cc is None:
            cc = R.CitationContext(where=title, link=url)
        else:
            # Fetcher metadata is harvested text too: every part but
            # the link, which is the unit's canonical URL.
            cc = R.CitationContext(
                where=self.redact(cc.where), link=cc.link,
                who=self.redact(cc.who) if cc.who else None,
                alias=self.redact(cc.alias) if cc.alias else None,
                when=self.redact(cc.when) if cc.when else None)
        return Staged(u, unit_iri, pass_iri, sha, body, cc, res, fresh=fresh)

    def _write_body(self, unit_key: str, pass_iri: str, body: str, sha: str, *,
                    fresh: bool = False) -> None:
        """The pass's body as its v/1. ``fresh``: this call created the pass
       , so it has no version yet and the read is skipped; a
        version another attempt wrote first is still caught by the
        ``expected_version=0`` conflict below."""
        stored = None if fresh else self.store.body_sha(pass_iri)
        if stored is not None:
            if stored == sha:
                return  # replay: already written
            raise WriteBlocked(unit_key, "body-changed", BODY_CHANGED, "config")
        self.writer_threads.add(threading.get_ident())
        reply = self.store.update_body(pass_iri, body)
        if isinstance(reply, dict) and reply.get("error"):
            if "version_conflict" in str(reply.get("error")):
                # Another attempt wrote v/1 between the read and this write.
                if self.store.body_sha(pass_iri) == sha:
                    return
                raise WriteBlocked(unit_key, "body-changed", BODY_CHANGED, "config")
            raise WriteBlocked(unit_key, "write-failed", NOT_SAVED, detail=str(reply["error"]))
        self._event("body", id=pass_iri)

    def _same_code_body(self, unit_key: str, prev: dict, body: str) -> str:
        """The text of ``prev`` (the newest pass of this commit, made from a
        text with another hash) when ``body`` differs from it only in git's
        shortened blob ids; else :class:`WriteBlocked` ``body-changed``.

        First without a read: ``body`` with its ids cut to the length that
        gives ``prev``'s hash (``records.same_code_body``), which also serves
        a pass whose first version was never written. Then, only when the
        pass's byte count allows a difference in ids alone
        (``records.ids_could_explain``), its stored copy, if it has one, is
        read and the two are compared normalised
        (``records.normalise_code_body``): git lengthens an id that would be
        ambiguous, so one copy can mix two lengths."""
        same = R.same_code_body(body, prev["sha256"])
        if same is None:
            try:
                nbytes = int(prev.get("bytes"))
            except (TypeError, ValueError):
                nbytes = -1
            if not R.ids_could_explain(body, nbytes):
                # Most real changes: no stored copy is read (PERF C-H2).
                raise WriteBlocked(unit_key, "body-changed", BODY_CHANGED_CODE, "config",
                                   detail="its length differs by more than shortened ids")
            stored = self.store.body_text(prev["id"])
            if stored is None or R.normalise_code_body(stored) != R.normalise_code_body(body):
                raise WriteBlocked(unit_key, "body-changed", BODY_CHANGED_CODE, "config",
                                   detail=_first_difference(stored, body))
            same = stored
        print(f"[bf2-write] {unit_key}: same text as its saved pass but for git's shortened "
              f"ids; kept under that pass", file=sys.stderr, flush=True)
        self._event("same_body", id=prev["id"])
        return same

    # ── construal and claims ───────────────────────────────────────────────

    def _stored(self, st: Staged):
        """The stored records of a pass, or None when it has none: a
        :class:`_Chain` of its construal record and the fill records that
        follow it, with the items the last one names as unread."""
        rid = self._full(R.construal_id(st.pass_iri, self.ctx.g))
        rec = self.store.record(rid)
        if rec is None:
            return None
        chain = _Chain()
        uc, fields = self._load_fields(st, rec, rid)
        chain.records.append((rid, uc, 0))
        n = 0
        while fields.get("gaps"):
            try:
                gaps = C.gap_keys(st.unit.ref.key, fields["gaps"])
            except ValueError as exc:
                raise WriteBlocked(st.unit.ref.key, "construal-unreadable", CONSTRUAL_UNREADABLE,
                                   detail=str(exc)[:200]) from None
            n += 1
            fid = self._full(R.fill_id(st.pass_iri, self.ctx.g, n))
            frec = self.store.record(fid)
            if frec is None:
                chain.gaps, chain.next_fill = gaps, n
                break
            uc, fields = self._load_fields(st, frec, fid)
            chain.records.append((fid, uc, n))
        return chain

    def _load(self, st: Staged, rec: dict):
        return self._load_fields(st, rec)[0]

    def _load_fields(self, st: Staged, rec: dict, rid: Optional[str] = None,
                     pass_iri: Optional[str] = None):
        """(the stored ``UnitConstrual``, its ``nm-construal`` fields). With
        ``rid``, the record's stored targets (cross-source links CR) are kept
        for :meth:`_claims` of that record. ``pass_iri``: the pass the record
        must name (default ``st``'s; another pass of the same unit for
        :meth:`_earlier_enrichments`)."""
        from neptune_memory.backfill import nm_lines
        line = nm_lines.parse(rec.get("description"))
        try:
            if not line or line.kind != "nm-construal" \
                    or line.fields.get("pass") != (pass_iri or st.pass_iri):
                raise ValueError("no construal line for this pass")
            data = self.store.load_json(rec.get("source") or "")
            if R.sha256_text(data.decode("utf-8")) != line.fields["sha256"]:
                raise ValueError("sha mismatch")
            uc, targets = R.load_stored(data.decode("utf-8"), st.unit.ref.key)
            if rid is not None:
                self._record_targets[rid] = targets
            return uc, dict(line.fields)
        except LeaseLost:
            raise  # R35: the attempt stops, not this unit
        except Exception as exc:  # noqa: BLE001 — any unreadable record blocks the unit
            raise WriteBlocked(st.unit.ref.key, "construal-unreadable", CONSTRUAL_UNREADABLE,
                               detail=str(exc)[:200]) from None

    def _construe(self, todo: Sequence[Staged], gap_todo: Optional[dict] = None) -> dict:
        """Model output for the passes without a construal record:
        unit key -> (UnitConstrual, meta). Calls run ``k`` at a time and
        write nothing; their results come back to this thread.

        A batch whose answer is cut off or rejected is halved down to single
        units (``construal.construe_halving``); a unit that fails
        alone is left out of the map and put in :attr:`construal_failed`
        (unit key -> ``construal.ItemFailure``): it is skipped, its
        neighbours go on. The batch's calls and tokens, the
        failed calls included, go on the ``meta`` of the first unit of its
        first good sub-batch, so the construal records count every call once
       ; a batch with no good sub-batch hands them to the next
        batch (:attr:`_carry`).

        A pass longer than ``construal.UNIT_CAP`` is construed as its parts
        (``construal.split_text``) and merged back by
        :meth:`_merge`: still one map entry, one construal record and one
        stamp per pass, so ids, coverage and replays are unchanged.

        ``gap_todo`` (unit key -> ``[(item key, text)]``) names the
        units whose stored records left items unread: only those items are
        sent (their text from ``construal.gap_text``), and their answers are merged into one entry
        under the unit key, for the unit's next fill record. A unit whose
        items are partly answered is in :attr:`_gaps`."""
        # A body longer than the cap is sent as its parts, each
        # one prompt item under a part key, so every character reaches the
        # model; a short body is one item under its unit key, as before. The
        # parts' answers are merged back into the unit's one construal below.
        plan = self._plan(todo, gap_todo)
        results, error = self._ask(plan)
        return self._fold(plan, results, error, todo)

    def _prime_passes(self, todo: Sequence[Staged]) -> None:
        """Read the newest stamped passes of every unit the batch's units link
        to, once (``coverage.stamped_passes``), for their tables
        (:meth:`_table`); None when the rules carry no enrich rule or no unit
        links any. A failed read leaves it None: each table then reads its own."""
        self._passes = None
        if not C.rules_enrich(self.rules):
            return
        urls = sorted({u for st in todo for u in (st.unit.linked_urls or ())
                       if u != st.unit.canonical_url})
        if not urls:
            return
        try:
            self._passes = self.store.stamped_passes(self.ctx.project, urls)
        except LeaseLost:
            raise
        except Exception as exc:  # noqa: BLE001 — the tables read their own
            print(f"[bf2-write] linked passes not read: {type(exc).__name__}",
                  file=sys.stderr, flush=True)

    def _plan(self, todo: Sequence[Staged], gap_todo: Optional[dict] = None) -> dict:
        """The prompts of :meth:`_construe`, built on the writer's thread:
        the linked-prior reads, the split into parts and the packing."""
        self._prime_passes(todo)
        entries: list = []
        parts_of: dict = {}  # unit key -> its part keys, in order
        gap_todo = gap_todo or {}
        # One uncached adoption read for a prefetched batch's URLs the run
        # has not asked yet: what _concept_of needs.
        need = [s.unit.canonical_url for s in todo
                if not s.unit_iri and s.unit.canonical_url
                and s.unit.ref.key not in self._manifest_units
                and not self._known(s.unit.canonical_url)]
        ahead = dict(self.store.by_url(self.ctx.project, need, source_key=self.ctx.source_key)
                     or {}) if need else {}
        for s in todo:
            self._linked_prior(s, ahead)
        for s in todo:
            key = s.unit.ref.key
            if key in gap_todo:
                # Only the items an earlier record names as unread.
                parts_of[key] = [k for k, _ in gap_todo[key]]
                entries += [C.BatchUnit(key=k, text=t) for k, t in gap_todo[key]]
                continue
            texts = C.split_text(s.body, adapter=s.unit.ref.adapter)
            if len(texts) == 1:
                entries.append(C.BatchUnit(key=key, text=s.body))
                continue
            keys = [C.part_key(key, i, len(texts)) for i in range(1, len(texts) + 1)]
            parts_of[key] = keys
            entries += [C.BatchUnit(key=k, text=t) for k, t in zip(keys, texts)]
        # Packed by expected output and by the prior claims each item is
        # shown, as well as by its text.
        max_tokens = getattr(getattr(self.construer, "cfg", None), "max_tokens", None)
        if not isinstance(max_tokens, int) or isinstance(max_tokens, bool):
            max_tokens = C.CALL_TOKENS
        batches = C.pack(entries,
                         prior={u.key: [*self.prior.get(_unit_of(u.key), ()),
                                        *getattr(self.tables.get(_unit_of(u.key)), "lines", ())]
                                for u in entries
                                if _unit_of(u.key) in self.prior or _unit_of(u.key) in self.tables},
                         max_tokens=max_tokens)
        # Prompts (and so redaction) are built here, on the writer's thread:
        # detect-secrets keeps process-global settings and is not safe to run
        # on several threads at once. The k construal threads only call the
        # model and validate (a halved batch is re-rendered from the text as
        # already sent, never redacted again). Prior claims are a unit's, so
        # every part of it is shown them.
        prompts = [C.build_prompt(batch, rules=self.rules,
                                  prior={u.key: self.prior[_unit_of(u.key)] for u in batch
                                         if _unit_of(u.key) in self.prior},
                                  tables={u.key: self.tables[_unit_of(u.key)] for u in batch
                                          if _unit_of(u.key) in self.tables},
                                  enrich_only=self.enrich_only)
                   for batch in batches]
        self._event("construe_call", batches=len(batches))
        return {"parts_of": parts_of, "prompts": prompts, "max_tokens": max_tokens}

    def _ask(self, plan: dict, stop: Optional[threading.Event] = None) -> tuple:
        """Model calls only (any thread): ``(results, error)``, ``results[i]``
        the answer to ``plan["prompts"][i]`` or None. ``error`` is the first
        failure in prompt order; the answers before it are kept, as
        ``ThreadPoolExecutor.map`` gives them.

        At most ``k`` calls of this writer are in flight at once, the next
        batch's included (:attr:`_slots`, ``construal_concurrency``); with
        ``k`` = 1 they run one after another on the calling thread, as before.
        ``stop`` (an aborted :class:`Prefetch`) ends it before the next call.
        """
        prompts = plan["prompts"]
        max_tokens = plan["max_tokens"]
        results: list = [None] * len(prompts)
        errors: list = [None] * len(prompts)
        # A closed prefetch stops before its next model call, halving and
        # retry calls inside one prompt included.
        construer = self.construer if stop is None else _Stoppable(self.construer, stop)

        def one(i):
            if stop is not None and stop.is_set():
                errors[i] = _Stopped()
                return
            with self._slots:
                try:
                    # One budget per batch: an item or
                    # a batch past it is skipped as ``budget``, never retried on.
                    results[i] = C.construe_halving(
                        prompts[i], construer, pool=self.pool,
                        source_label=self.source_label,
                        budget=C.Budget(call_tokens=max_tokens))
                except BaseException as exc:  # noqa: BLE001 — handed to the writer thread
                    errors[i] = exc

        if self.k == 1 or len(prompts) <= 1:
            for i in range(len(prompts)):
                one(i)
                if errors[i] is not None:
                    break
        else:
            # Daemon threads, at most k (construal_concurrency): a call still in
            # flight when the attempt stops never holds the process's exit.
            nxt = iter(range(len(prompts)))
            lock = threading.Lock()

            def drain():
                while True:
                    with lock:
                        i = next(nxt, None)
                    if i is None:
                        return
                    one(i)

            workers = [threading.Thread(target=drain, name="bf2-construe", daemon=True)
                       for _ in range(min(self.k, len(prompts)))]
            for t in workers:
                t.start()
            for t in workers:
                t.join()
        for i, exc in enumerate(errors):
            if exc is not None:
                return results[:i], exc
        return results, None

    def _fold(self, plan: dict, results: list, error: Optional[BaseException],
              todo: Sequence[Staged]) -> dict:
        """The answers of :meth:`_ask` into ``unit key -> (UnitConstrual,
        meta)``, on the writer's thread, in prompt order; then ``error``, if
        any, is raised (the batch writes nothing)."""
        out: dict = {}
        failed = self.construal_failed
        partial: dict = {}  # item key -> (its unread piece keys, cause)
        for res in results:
            if res is None:
                continue
            self.construer_calls += res.calls
            self.input_tokens += res.input_tokens
            self.output_tokens += res.output_tokens
            # Calls of an earlier batch whose every unit was skipped ride on
            # this batch's first record.
            spent_calls = res.calls + self._carry[0]
            spent_tokens = res.input_tokens + res.output_tokens + self._carry[1]
            self._carry = (0, 0)
            for part in res.construals:
                meta = dict(part.meta)
                for i, uc in enumerate(part.batch.units):
                    if i == 0 and spent_calls:
                        out[uc.unit] = (uc, dict(meta, calls=spent_calls,
                                                 tokens=spent_tokens))
                        spent_calls = spent_tokens = 0
                    else:
                        out[uc.unit] = (uc, meta)
            if spent_calls:
                # No record of this batch was produced to carry them: the
                # next batch of this writer takes them.
                self._carry = (spent_calls, spent_tokens)
            for key in res.retried:
                self._low.setdefault(_unit_of(key), [0, 0])[0] += 1
            for key in res.low_yield:
                self._low.setdefault(_unit_of(key), [0, 0])[1] += 1
            for key, gaps in res.gaps.items():
                partial[key] = (list(gaps), res.gap_causes.get(key, "construal-rejected"))
            for f in res.failed:
                failed[f.unit_key] = f
                if _unit_of(f.unit_key) == f.unit_key:
                    # A part's failure is reported once, for its unit,
                    # by _merge.
                    self._event("skipped", unit=f.unit_key, cause=f.cause)
        if error is not None:
            raise error
        for key, keys in plan["parts_of"].items():
            self._merge(key, keys, out, failed, partial)
        for key, (gaps, cause) in partial.items():
            if key in out and _unit_of(key) == key:
                self._partly(key, gaps, cause, out, failed)
        self.input_bytes += sum(len(s.body.encode("utf-8")) for s in todo)
        return out

    # ── the next batch, one ahead ─────────────────────────────

    def prefetch(self, units: Sequence[Unit]) -> Optional[Prefetch]:
        """Start the model calls for ``units`` (the next batch) on one
        ``bf2-prefetch`` thread, before they are staged; :meth:`run` uses the
        answers when they still fit (:class:`Prefetch`). Nothing is written.

        Best effort: any failure here (redaction, a linked-prior read) returns
        None, and the batch is construed as before, where that failure is
        met again at its usual place. One prefetch at a time per writer.
        """
        if not units or self.construer is None:
            return None
        if self._ahead is not None and not self._ahead.done.is_set():
            return None  # never two: the earlier one is still asking
        try:
            seen = []
            for u in units:
                body = self.redact(u.body)
                seen.append(Staged(u, "", "", R.sha256_text(body), body,
                                   R.CitationContext(where="", link=""), UnitResult(u.ref.key)))
            plan = self._plan(seen)
        except (LeaseLost, KeyboardInterrupt):
            raise
        except Exception as exc:  # noqa: BLE001 — the normal path meets it again
            print(f"[bf2-construe] next batch not asked ahead: {type(exc).__name__}",
                  file=sys.stderr, flush=True)
            return None
        pf = Prefetch(keys=[s.unit.ref.key for s in seen], shas={s.unit.ref.key: s.sha for s in seen},
                      plan=plan)

        def work():
            try:
                pf.results, pf.error = self._ask(plan, stop=pf.stop)
            except BaseException as exc:  # noqa: BLE001 — handed to the writer thread
                pf.error = exc
            finally:
                pf.done.set()

        pf.thread = threading.Thread(target=work, name="bf2-prefetch", daemon=True)
        self._ahead = pf
        pf.thread.start()
        return pf

    def _take(self, pf: Prefetch, todo: Sequence[Staged], gap_todo: dict) -> Optional[dict]:
        """``pf``'s answers folded for ``todo``, or None when they do not fit.

        They fit when every unit of ``todo`` was asked about with the same
        text and none has unread items (``gap_todo``). Units asked about but
        no longer in ``todo`` (blocked when staged, or with stored records)
        are dropped from the answers; their calls move to the
        first kept unit's record. When the answers do not fit, or the
        prefetch was stopped, the calls still to come are stopped
        (:meth:`Prefetch.close`), the answers are discarded, and only their
        calls are counted, on the next record, as for a batch whose every unit
        was skipped; the batch is then construed as before."""
        keys = [s.unit.ref.key for s in todo]
        fits = bool(keys) and not gap_todo and all(
            pf.shas.get(s.unit.ref.key) == s.sha for s in todo)
        if not fits:
            pf.close()
        pf.wait()
        if self._ahead is pf:
            self._ahead = None
        if fits and not isinstance(pf.error, _Stopped):
            # A model error is raised here as the synchronous path raises it
            # (the answers before it folded first).
            out = self._fold(pf.plan, pf.results, pf.error, todo)
            extra = set(pf.keys) - set(keys)
            if extra:
                self._drop(out, extra, keys)
            return out
        for res in pf.results:
            if res is not None:
                self.construer_calls += res.calls
                self.input_tokens += res.input_tokens
                self.output_tokens += res.output_tokens
                self._carry = (self._carry[0] + res.calls,
                               self._carry[1] + res.input_tokens + res.output_tokens)
        self._event("prefetch_discarded", units=len(pf.keys))
        return None

    def _drop(self, out: dict, extra: set, keys: Sequence[str]) -> None:
        """Remove the answers of units no longer needing the model from a
        folded prefetch; their calls and tokens go on the first kept unit's
        entry (or :attr:`_carry`), so every call is still counted once."""
        calls = tokens = 0
        for k in [k for k in out if _unit_of(k) in extra]:
            _uc, meta = out.pop(k)
            calls += meta.get("calls", 0)
            tokens += meta.get("tokens", 0)
        for k in extra:
            self.construal_failed.pop(k, None)
            self._gaps.pop(k, None)
            self._low.pop(k, None)
        if not calls:
            return
        for k in keys:
            if k in out:
                uc, meta = out[k]
                out[k] = (uc, dict(meta, calls=meta.get("calls", 0) + calls,
                                   tokens=meta.get("tokens", 0) + tokens))
                return
        self._carry = (self._carry[0] + calls, self._carry[1] + tokens)

    def _linked_prior(self, st: Staged, ahead: Optional[dict] = None) -> None:
        """The claims already recorded that a unit is shown as ``prior``,
        read-only, so the construer does not record again a decision another
        unit already gave (delta construal, ``construal.PRIOR_HEADER``):

        * those recorded for the unit's own canonical URL by any other unit
          concept of the project: another
          source that read the same URL.
          The unit's own concept's claims are left out
          (``coverage.PRIOR_OTHERS``);
        * those recorded for the units it restates (``Unit.linked_urls``: a
          code review's commits, and a commit's reviews). The links go both ways, so the family written second sees the
          first's claims, whichever runs first.

        Two units written at the same time can still both record a claim.
        Claims the caller passed for the unit come first; nothing is
        written. Whether a claim shown is left out of the answer is the
        model's (the prompt says not to repeat them): nothing here drops a
        decided claim from an answer."""
        from neptune_memory.backfill import coverage
        key = st.unit.ref.key
        own = st.unit.canonical_url
        asks = [(own, self._concept_of(st, ahead))] if own else []
        asks += [(url, None) for url in (st.unit.linked_urls or ()) if url != own]
        claims = list(self.prior.get(key, ()))
        scopes = [self.ctx.harvested, self.ctx.project]
        for url, exclude in asks:
            for c in self.store.prior_claims(scopes, url, exclude_unit=exclude) or ():
                if c not in claims and len(claims) < coverage.PRIOR_LIMIT:
                    claims.append(c)
        if claims:
            self.prior[key] = claims
        self._table(st, scopes, ahead)

    def _table(self, st: Staged, scopes: Sequence[str], ahead: Optional[dict] = None) -> None:
        """The handle table of a unit's linked units' claim chains
        (cross-source links CR; ``coverage.linked_claims``, bounded): what
        ``enriches`` may name. Built once per unit per writer; an Issue the
        unit's own concept recorded is left out. A failed read leaves the
        unit without a table (it is construed as before). ``ahead``: as for
        :meth:`_concept_of` (a prefetch of a resumed attempt's first batch)."""
        key = st.unit.ref.key
        if key in self.tables or not C.rules_enrich(self.rules):
            # Rules pinned before template 17 carry no enrich rule (rule 15):
            # the unit is construed exactly as its pin says, with no table.
            return
        own = st.unit.canonical_url
        urls = [u for u in (st.unit.linked_urls or ()) if u != own]
        if not urls:
            return
        try:
            issues = self.store.linked_claims(self.ctx.project, scopes, urls,
                                              self._concept_of(st, ahead),
                                              passes=self._passes) or []
        except LeaseLost:
            raise
        except Exception as exc:  # noqa: BLE001 — the table is optional context
            print(f"[bf2-write] {key}: linked claims not read: {type(exc).__name__}",
                  file=sys.stderr, flush=True)
            return
        table = C.handle_table(issues)
        if table.targets:
            self.tables[key] = table

    def _concept_of(self, st: Staged, ahead: Optional[dict] = None) -> str:
        """The unit concept whose claims the own-URL prior read leaves out:
        the staged one, or, for a :meth:`prefetch` (not staged yet), the one
        :meth:`stage` will pick: the concept its manifest entry names, else from the run's adoption map when the run has asked for
        the URL (:meth:`_known`), else from ``ahead``, the uncached adoption
        read of the batch's URLs not asked yet that :meth:`_plan` makes (a
        resumed attempt prefetches its first batch before any adoption read,
        since its manifest exists: review 1 M1). The prefetch never writes
        the run's map."""
        if st.unit_iri:
            return st.unit_iri
        u = st.unit
        if u.ref.key in self._manifest_units:
            return self._manifest_units[u.ref.key]
        if self._known(u.canonical_url):
            hit = self._url_map.get(u.canonical_url)
        else:
            hit = (ahead or {}).get(u.canonical_url)
        return self._full(hit or R.unit_id(self.ctx.project, self.ctx.source_key, u.ref.key))

    def _merge(self, key: str, keys: Sequence[str], out: dict, failed: dict,
               partial: Optional[dict] = None) -> None:
        """Fold the parts of one unit (``keys``, in order) in ``out`` and
        ``failed`` into one entry under ``key``.

        The answered parts are kept: a part that
        failed, or the unread pieces of a part (``partial``), are the unit's
        gaps (:meth:`_partly`); the next run reads only those. If no part was answered, the
        merged unit is past ``construal.STORED_MAX_CLAIMS``, or its gaps
        cannot be recorded (``construal.gap_code``), the unit is an item
        failure (skipped and named; the next run tries it again) and its
        parts' calls go to the next batch's record (:attr:`_carry`). Otherwise
        its entry carries the first part's ``meta`` with the calls and tokens
        of all its parts summed, so the construal records still count every
        call once.
        """
        partial = partial if partial is not None else {}
        got = [out.pop(k) for k in keys if k in out]
        gaps: list = []  # in item order
        cause = None
        for k in keys:
            if k in failed:
                gaps.append(k)
                cause = cause or failed[k].cause
            elif k in partial:
                gaps += partial[k][0]
                cause = cause or partial[k][1]
        bad = [failed.pop(k) for k in keys if k in failed]
        calls = sum(m.get("calls", 0) for _, m in got)
        tokens = sum(m.get("tokens", 0) for _, m in got)
        uc = None
        if got and len(got) + len(bad) == len(keys) and (not gaps or C.gap_code(key, gaps)):
            try:
                uc = C.merge_parts(key, [p for p, _ in got])
            except ValidationError:
                uc = None
        if uc is None:
            first = bad[0] if bad else None
            failed[key] = C.ItemFailure(key, first.cause if first else "construal-rejected",
                                        first.reason if first else C.ITEM_REJECTED)
            self._event("skipped", unit=key, cause=failed[key].cause)
            self._carry = (self._carry[0] + calls, self._carry[1] + tokens)
            return
        meta = {k: v for k, v in got[0][1].items() if k not in ("calls", "tokens")}
        if calls:
            meta.update(calls=calls, tokens=tokens)
        out[key] = (uc, meta)
        if gaps:
            self._gaps[key] = (gaps, cause or "construal-rejected")
            # Reported once, for its unit, as a skip: it stays uncovered.
            self._event("skipped", unit=key, cause=self._gaps[key][1])
            print(f"[bf2-construe] {key}: {len(gaps)} of its items could not be read; "
                  "the others are kept", file=sys.stderr, flush=True)

    def _partly(self, key: str, gaps: list, cause: str, out: dict, failed: dict) -> None:
        """A unit sent whole (one item) some of whose pieces failed: its
        answered pieces are kept and the failed ones are its gaps,
        or, when the gaps cannot be recorded (``construal.gap_code``), the
        unit is skipped whole as before."""
        if C.gap_code(key, gaps) is None:
            _uc, meta = out.pop(key)
            failed[key] = C.ItemFailure(key, cause, {"construer-truncated": C.ITEM_TRUNCATED,
                                                     "budget": C.ITEM_BUDGET}.get(
                                                         cause, C.ITEM_REJECTED))
            self._event("skipped", unit=key, cause=cause)
            self._carry = (self._carry[0] + meta.get("calls", 0),
                           self._carry[1] + meta.get("tokens", 0))
            return
        self._gaps[key] = (gaps, cause)
        self._event("skipped", unit=key, cause=cause)
        print(f"[bf2-construe] {key}: {len(gaps)} of its pieces could not be read; "
              "the others are kept", file=sys.stderr, flush=True)

    def write(self, staged: Sequence[Staged], *, spec: Optional[Prefetch] = None,
              ahead: Optional[Callable[[], None]] = None) -> list:
        """Construe the passes that need it, then write each pass's claims and
        stamp. Returns one ``UnitResult`` per staged unit (blocked ones carry
        ``blocked``; units the construer could not answer for, even alone,
        carry ``skipped`` and write nothing). Any other construal error raises
        (the batch writes nothing).

        A pass part of which could not be read has
        its other claims written and no stamp; it is reported ``skipped``
        (``construal.ITEM_PARTLY``) and stays uncovered. The next run reads
        its stored records, construes only the unread items, and writes their
        claims in a fill record; the stamp is written once nothing is unread.

        ``spec`` is this batch's :meth:`prefetch`, used when it
        fits (:meth:`_take`); ``ahead`` is called once the model answers are
        in and before the first claim is written, so the caller can start the
        next batch's model calls while these claims are written. A pass this
        attempt created (``Staged.fresh``) has no stamp or construal record
        yet, so neither is read."""
        todo: list = []
        loaded: dict = {}
        gap_todo: dict = {}
        stamp_of = {st.pass_iri: self._full(R.stamp_id(st.pass_iri, self.ctx.g)) for st in staged}
        ask = [stamp_of[st.pass_iri] for st in staged if not st.fresh]
        stamps = self.store.present(ask) if ask else {}
        for st in staged:
            stamp = stamp_of[st.pass_iri]
            if stamp in stamps and not stamps[stamp]:
                loaded[st.pass_iri] = None  # construed already: nothing to do
                continue
            if st.fresh and st.result.blocked is None:
                todo.append(st)  # created by this call: nothing stored for it yet
                continue
            try:
                stored = self._stored(st)
            except WriteBlocked as exc:
                st.result.blocked = exc
                continue
            except LeaseLost:
                raise  # R35: the attempt stops, not this unit
            except Exception as exc:  # noqa: BLE001 — a read error blocks this unit only
                st.result.blocked = _failed(st.unit.ref.key, exc)
                continue
            if stored is None:
                todo.append(st)
                continue
            loaded[st.pass_iri] = stored
            if stored.gaps:
                key = st.unit.ref.key
                try:
                    gap_todo[key] = [(k, C.gap_text(st.body, st.unit.ref.adapter, key, k))
                                     for k in stored.gaps]
                except ValueError as exc:
                    # The stored gaps no longer match how the body splits.
                    st.result.blocked = WriteBlocked(key, "construal-unreadable",
                                                     CONSTRUAL_UNREADABLE, detail=str(exc)[:200])
                    continue
                todo.append(st)
        self.construal_failed = {}
        self._low = {}
        self._gaps = {}
        fresh = None
        if spec is not None:
            fresh = self._take(spec, todo, gap_todo)
        if fresh is None:
            if not todo:
                fresh = {}
            else:
                fresh = self._construe(todo, gap_todo) if gap_todo else self._construe(todo)
        if ahead is not None:
            ahead()
        failed = self.construal_failed
        out = []
        for st in staged:
            res = st.result
            key = st.unit.ref.key
            chain = loaded.get(st.pass_iri)
            if res.blocked is None and st.pass_iri in loaded and chain is None:
                res.construed = True  # stamped already: nothing to do
                out.append(res)
                continue
            if res.blocked is None and key in failed and chain is None:
                # The construer could not answer for this unit even alone: it
                # is skipped (nothing written for it, so it stays uncovered and
                # the next run tries it again), not blocked.
                res.skipped = failed[key]
                out.append(res)
                continue
            if res.blocked is None:
                try:
                    # The executor's heartbeat names the item and when one was
                    # last written.
                    self._event("unit_write", key=key)
                    gaps = self._write_unit(st, chain, fresh.get(key), key in failed)
                    self._event("unit_written", key=key)
                    res.construed = True
                    if gaps:
                        res.skipped = C.ItemFailure(key, gaps[1], C.ITEM_PARTLY)
                    elif key in failed:
                        res.skipped = failed[key]
                except WriteBlocked as exc:
                    res.blocked = exc
                except (RedactionUnavailable, LeaseLost):
                    raise  # row 31: nothing of this source may be written; R35: lease lost
                except Exception as exc:  # noqa: BLE001 — a graph/S3 error blocks this unit only
                    res.blocked = _failed(key, exc)
            out.append(res)
        return out

    def _write_unit(self, st: Staged, chain: Optional["_Chain"], got, failed: bool):
        """Write one pass's claims: the stored records' (a replay), then the
        fresh answer's under a new record; the stamp last, when nothing of
        the pass is unread. Returns ``(unread item keys, cause)`` or None."""
        key = st.unit.ref.key
        if chain is not None:
            before = 0
            for rid, uc, _n in chain.records:
                self._claims(st, uc, created_record=False, rid=rid, start=before)
                before += len(uc.decisions) + len(uc.open_issues)
            if not chain.gaps:
                self._stamp(st)
                return None
            if got is None:
                if failed:
                    # The unread items failed again: nothing new; the stored
                    # record still names them, so the next run asks again.
                    return (list(chain.gaps), self.construal_failed[key].cause)
                raise WriteBlocked(key, "construal-missing", NOT_SAVED)
            uc, meta = got
            st.result.construer_calls = 1
            stored_gaps = self._record_and_claims(st, uc, meta, n=chain.next_fill,
                                                  start=chain.claims())
        elif got is None:
            # construal.validate answers every unit of a batch, so this is a
            # defect upstream; it blocks this unit only.
            raise WriteBlocked(key, "construal-missing", NOT_SAVED)
        else:
            uc, meta = got
            st.result.construer_calls = 1
            stored_gaps = self._record_and_claims(st, uc, meta)
        if stored_gaps:
            return (stored_gaps, self._gaps.get(key, ((), "construal-rejected"))[1])
        self._stamp(st)
        return None

    def _record_and_claims(self, st: Staged, uc, meta: dict, *, n: int = 0,
                           start: int = 0, rid_override: Optional[str] = None) -> list:
        """Store one answer of a pass (its construal record, or its ``n``-th
        fill record) and write its claims. Returns the item keys the stored
        record names as unread ([] when none)."""
        ctx = self.ctx
        uc = R.redacted_construal(uc, self.redact)
        # The stored record is this unit's own answer, never filtered by
        # what other units recorded: its
        # bytes depend on the unit and the model answer only, whatever the
        # task split or run order. A repeat of another unit's open issue is
        # decided when the claims are written (_claims).
        retried, empty = self._low.get(st.unit.ref.key, (0, 0))
        if retried:
            meta = dict(meta, retried=retried, low_yield=empty)
        gaps = self._gaps.get(st.unit.ref.key, ((), ""))[0]
        if gaps:
            meta = dict(meta, gaps=C.gap_code(st.unit.ref.key, gaps))
        if n:
            meta = dict(meta, fill=n)
        if self.enrich_only:
            # An enrich-only pass keeps only what enriches a linked claim, and
            # no follow-up the unit's own records already ask.
            uc = C.enriching_only(uc, self._own_questions.get(st.unit.ref.key, ()))
        # The ids its handles named, stored with it (replay is deterministic);
        # {} (not None) when it was shown a table and named none, so the
        # record says it was shown its linked claims (``enrich`` skips it).
        table = self.tables.get(st.unit.ref.key)
        targets = C.used_targets(uc, table) if table is not None else None
        data = R.construal_json(uc, targets)
        sha = R.sha256_text(data)
        rid = self._full(rid_override) if rid_override else \
            self._full(R.fill_id(st.pass_iri, ctx.g, n) if n
                       else R.construal_id(st.pass_iri, ctx.g))
        self._record_targets[rid] = targets
        faults.fault_point("after_model_before_upload")
        uri = self.store.upload_json(rid, f"construal-{sha}.json", data.encode("utf-8"))
        claims = len(uc.decisions) + len(uc.open_issues)
        won = self._create(R.construal_doc(ctx, rid, st.pass_iri, uri, sha, claims, meta),
                           st.result)
        faults.fault_point("after_construal_record")
        stored = list(gaps)
        if not won:
            # SE8-2: the loser discards its own batch and continues from the
            # stored record only, as a non-creating attempt.
            uc, fields = self._load_fields(st, self.store.record(rid) or {}, rid)
            stored = C.gap_keys(st.unit.ref.key, fields["gaps"]) if fields.get("gaps") else []
        self._claims(st, uc, created_record=won, rid=rid, start=start)
        return stored

    def _stamp(self, st: Staged) -> None:
        stamp = self._full(R.stamp_id(st.pass_iri, self.ctx.g))
        faults.fault_point("before_construed_stamp")
        self._create(R.stamp_doc(self.ctx, stamp, st.pass_iri), st.result)
        self._event("stamp", id=stamp)

    def _claims(self, st: Staged, uc, *, created_record: bool, rid: Optional[str] = None,
                start: int = 0) -> None:
        """Write the claims of one stored record (``rid``; the pass's
        construal record by default), parent first, skipping the ids that
        exist. ``start``: the claims of the pass's earlier records (a fill
        record's ordinals continue after them)."""
        ctx = self.ctx
        rid = rid or self._full(R.construal_id(st.pass_iri, ctx.g))
        plans = R.plan_claims(st.pass_iri, self._salt(), uc, self._full, start=start,
                              targets=self._record_targets.get(rid))
        have: dict = {}
        if not created_record:
            # Id-keyed resume (R24 item 5): one read over the ids the stored
            # record implies; the attempt that created the record skips it.
            ids = [i for p in plans for i in p.node_ids()]
            have = self.store.present(ids) if ids else {}
            torn = sorted(i for i, t in have.items() if t)
            if torn:
                # The repair form (R24 item 5) needs a raw write shape the
                # sanctioned shapes (write_shapes.SHAPES) do not include: not covered, needs
                # a person (CR description, deferred).
                raise WriteBlocked(st.unit.ref.key, "torn", DAMAGED_ITEM, "config",
                                   detail=",".join(torn[:3]))
        recorded = None
        for p in plans:
            if p.kind == "issue" and not any(q.argument for q in p.positions):
                # A stored open issue that quotes nothing (written by an older
                # version; validate refuses one now) is not written: nothing
                # would tie it to the source text.
                print(f"[bf2-write] {st.unit.ref.key}: an open question with no quote was not "
                      "written", file=sys.stderr, flush=True)
                continue
            if p.kind == "reason":
                with self._linked_targets(st, p):
                    self._enrich(st, p, rid, have)
                continue
            if p.kind == "issue" and p.issue not in have and not p.specializes:
                if recorded is None:
                    # Every source of the project.
                    recorded = list(self.store.open_issues(ctx.harvested, st.unit_iri,
                                                           ctx.tag(R.TAG_DERIVED)) or ())
                hit = C.repeat_of(p.question, [q.text for q in p.positions], recorded)
                if hit is not None:
                    self._repeat(st, p, rid, have, hit)
                    continue
                if any(q.argument in have for q in p.positions if q.argument):
                    continue  # written onto another unit's Issue by an earlier attempt
            with self._linked_targets(st, p):
                self._claim(st, p, rid, have)

    @contextlib.contextmanager
    def _linked_targets(self, st: Staged, p: R.ClaimPlan):
        """A claim that names a linked unit's Issue or Position (cross-source
        links CR): a write refused because that node is gone (removed by
        hand; the backfill never deletes, Floor 4) fails the same way on
        every replay, since the stored record names it. That needs a person
        [config], not a retry, as a torn record does."""
        linked = {x for x in (p.on_issue, p.specializes) if x}
        linked |= {q.on_issue for q in p.positions if q.on_issue}
        linked |= {q.position for q in p.positions if q.foreign}
        try:
            yield
        except WriteBlocked as exc:
            detail = exc.detail or ""
            # The missing node must be one of the linked ones: read which of
            # them exist (the guarded write's refusal names the node being
            # created, not the missing one). An own node gone is not this case.
            if exc.cause == "write-failed" and any(x in detail for x in NOT_FOUND) \
                    and linked and len(self.store.present(sorted(linked))) < len(linked):
                raise WriteBlocked(st.unit.ref.key, "linked-missing", LINKED_MISSING, "config",
                                   detail=exc.detail) from exc
            raise

    def _salt(self):
        """The ``g`` claim ids are planned with: the revoke generation, or the
        enrich-only pass's salt (``records.enrich_salt``)."""
        return R.enrich_salt(self.enrich_gen) if self.enrich_only else self.ctx.g

    def _enrich(self, st: Staged, p: R.ClaimPlan, rid: str, have: dict) -> None:
        """A reason for a linked unit's Position (``enriches: "I<n>.P<m>"``,
        cross-source links CR), generalising :meth:`_repeat`: its Argument
        and Evidence, under this pass's own ids, go onto that Position
        (``ibis:supports`` / ``ibis:opposes``), and its rejected options
        become this pass's own rejected Positions of that Issue, with their
        Arguments and Evidence. The linked Issue's status, Positions and
        Decision are never changed: no resolve, no Decision."""
        ctx, res = self.ctx, st.result
        url = st.unit.canonical_url
        self._event("enrich", unit=st.unit.ref.key, issue=p.on_issue)
        for q in p.positions:
            if not q.foreign and q.position not in have:
                self._create(R.position_doc(ctx, p, q, rid), res)
            if q.argument is None:
                continue
            if q.argument not in have:
                self._create(self._argument(st, q, rid), res)
            for ev, quote in zip(q.evidences, q.quotes):
                if ev not in have:
                    self._create(R.evidence_doc(ctx, q, ev, rid,
                                                R.citation(quote, st.citation), url), res)

    def _repeat(self, st: Staged, p: R.ClaimPlan, rid: str, have: dict, hit: tuple) -> None:
        """An open issue another unit of the source already has (M1
        and M2): its Arguments and Evidence, under this pass's own ids, are
        written onto that Issue's Positions with the same options; its own
        Issue and Positions are not written, and the repeat's quotes are kept."""
        issue, _question, options = hit
        print(f"[bf2-write] {st.unit.ref.key}: an open question another item already recorded "
              f"was written onto it ({len(p.positions)} options)", file=sys.stderr, flush=True)
        self._event("repeat_dropped", unit=st.unit.ref.key, issue=issue)
        url = st.unit.canonical_url
        for q in p.positions:
            if q.argument is None:
                continue
            (words,) = C.position_words([q.text])
            q2 = _replace(q, position=options[words])
            if q.argument not in have:
                self._create(self._argument(st, q2, rid), st.result)
            for ev, quote in zip(q.evidences, q.quotes):
                if ev not in have:
                    self._create(R.evidence_doc(self.ctx, q2, ev, rid,
                                                R.citation(quote, st.citation), url), st.result)

    def _claim(self, st: Staged, p: R.ClaimPlan, rid: str, have: dict) -> None:
        ctx, res = self.ctx, st.result
        url = st.unit.canonical_url

        def put(doc):
            if doc["@id"] not in have:
                return self._create(doc, res)
            return False

        # Parent-first (R24 item 4): every node is reachable when it commits.
        made_issue = put(R.issue_doc(ctx, p, rid))
        faults.fault_point("after_issue", p.k)
        for q in p.positions:
            if not q.foreign:
                # A foreign plan argues a linked unit's Position (a rejected
                # option naming "I<n>.P<m>"): only its Argument is written.
                put(R.position_doc(ctx, p, q, rid))
            faults.fault_point("after_position", p.k)
            if q.argument is None:
                continue  # a rejected alternative given without a reason
            if q.argument not in have:
                put(self._argument(st, q, rid))
            faults.fault_point("after_argument", p.k)
            # One Evidence per citation, each grounding the Argument.
            for ev, quote in zip(q.evidences, q.quotes):
                put(R.evidence_doc(ctx, q, ev, rid, R.citation(quote, st.citation), url))
                faults.fault_point("after_evidence", p.k)
        if p.kind == "decision":
            self._resolve_and_decide(st, p, made_issue=made_issue)

    def _argument(self, st: Staged, q: R.PositionPlan, rid: str) -> dict:
        """The Argument of ``q``: one quoted from a document comment is that
        comment's author's; one from the document's own text is
        attributed to nobody."""
        adoc = R.argument_doc(self.ctx, q, rid)
        if R.comment_quote(st.unit.ref.adapter, st.body, q.quotes):
            who = self._actor(st, q.quotes)
            if who:
                adoc["prov:wasAttributedTo"] = who
        return adoc

    def _resolve_and_decide(self, st: Staged, p: R.ClaimPlan, *, made_issue: bool = False) -> None:
        """``made_issue``: this call's own ``CreateEntity`` created the Issue.
        It is then open with no adopted Position, and no
        Decision can name it (only the writer whose resolve moves it creates
        one), so neither the state read nor, once this resolve moved it, the
        Decision pre-read is sent. A resolve that does not move it still
        reads the state, as before."""
        pos = p.positions[0].position
        status, adopted = (None, None) if made_issue else self.store.issue_state(p.issue)
        moved = False
        if status != "resolved":
            self.writer_threads.add(threading.get_ident())
            reply = self.store.resolve_issue(p.issue, pos)
            err = reply.get("error") if isinstance(reply, dict) else None
            if err and "not open" not in str(err):
                raise WriteBlocked(st.unit.ref.key, "write-failed", NOT_SAVED, detail=str(err))
            moved = not err
            if not moved:
                status, adopted = self.store.issue_state(p.issue)
        if not moved and adopted not in (None, pos):
            raise WriteBlocked(st.unit.ref.key, "write-failed", NOT_SAVED,
                               detail="issue resolved with another position")
        faults.fault_point("after_resolve", p.k)
        faults.fault_point("after_resolve_before_decision", p.k)
        found = [] if (made_issue and moved) else self.store.decisions_for(p.issue)
        faults.fault_point("after_decision_preread", p.k)
        if found:
            return  # sequential replay: done
        if not moved and not self.token_requeued:
            # SE8-4: another attempt moved the Issue and no Decision exists
            # yet: wait one requeue (the requeue sweep's delay; the executor
            # sets token_requeued on an attempt with gen > 1).
            raise TokenLost(st.unit.ref.key, "decision-token", WAITING_FOR_DECISION)
        actor = self._actor(st, p.positions[0].quotes)
        self.writer_threads.add(threading.get_ident())
        reply = self.store.decision_create(p.question, p.answer or "", p.issue, self.ctx.harvested,
                                           attributed_to=actor)
        if isinstance(reply, dict) and reply.get("error"):
            raise WriteBlocked(st.unit.ref.key, "write-failed", NOT_SAVED,
                               detail=str(reply.get("error")))
        self._event("decision", issue=p.issue)
        faults.fault_point("after_decision", p.k)

    def _actor(self, st: Staged, quotes: Sequence[str] = ()) -> Optional[str]:
        """The Person a claim is attributed to, or None when
        nobody can be named. Per citation
        (``records.citation_author``): a claim quoted from a document comment
        is the comment's author's; any other is its unit's author, from its
        fetcher's header (``records.unit_author``).

        The Person NeptuneMemory already has for the login is used, as
        ``ActorCreate`` would; only when there is none, and the login was
        named by an authenticated service (``Author.verified``), is one
        created, under the login's deterministic id (``records.person_id``),
        so concurrent writers create it once, named by its login. A commit's
        self-asserted git author is never created: with no Person for its
        login the claim is written unattributed.
        Read or created once per writer per login; called only just before a
        Decision is created, so a replay whose
        Decision exists reads and writes nothing for it.
        """
        author = R.citation_author(st.unit.ref.adapter, st.body, quotes)
        if author is None:
            return None
        # Keyed with ``verified``: an unverified miss must not hide a later
        # verified create of the same login in this writer.
        key = (author.login, author.verified)
        if key not in self._actors:
            found = self.store.person(author.login)
            if found:
                iri = found
            elif not author.verified:
                iri = None  # unverifiable login: unattributed
            else:
                iri = self._full(R.person_id(author.login))
                self._create(R.person_doc(iri, author), st.result)
            self._actors[key] = iri
        return self._actors[key]

    # ── enrich-only pass (cross-source links CR) ───────────────────────────

    def enrich_ids(self, pass_iri: str) -> tuple:
        """(record id, stamp id) of this writer's enrich-only pass of a pass."""
        return (self._full(R.enrich_id(pass_iri, self.enrich_gen)),
                self._full(R.enrich_stamp_id(pass_iri, self.enrich_gen)))

    def _own(self, st: Staged) -> None:
        """Show an enrich-only unit its own saved claims (as prior, so it
        does not ask them again) and keep their questions, so a follow-up it
        already recorded is dropped (``construal.enriching_only``). The
        saved claims are the pass's own records and the enrich records of
        the unit's earlier passes: a unit enriched under one pass and read
        again since (a new pass, whose record shows no table) would
        otherwise ask the same follow-up again."""
        chain = self._stored(st)
        ucs = [uc for _rid, uc, _n in (chain.records if chain else ())]
        ucs += self._earlier_enrichments(st)
        questions = [c.question for uc in ucs for c in (*uc.decisions, *uc.open_issues)]
        self._own_questions[st.unit.ref.key] = tuple(questions)
        if questions:
            mine = [f"(this item) {q}" for q in questions]
            self.prior[st.unit.ref.key] = list(dict.fromkeys(
                [*self.prior.get(st.unit.ref.key, ()), *mine]))

    def _earlier_enrichments(self, st: Staged) -> list:
        """The stored enrich records (each ``UnitConstrual``) of the unit's
        passes other than ``st``'s, every enrichment generation up to this
        writer's. An unreadable one blocks the unit, as an own record does."""
        if not st.unit_iri:
            return []
        out = []
        for pas in self.store.unit_passes(st.unit_iri):
            if pas == st.pass_iri:
                continue
            for e in range(1, self.enrich_gen + 1):
                rec = self.store.record(self._full(R.enrich_id(pas, e)))
                if rec is not None:
                    out.append(self._load_fields(st, rec, pass_iri=pas)[0])
        return out

    def enrich(self, staged: Sequence[Staged]) -> list:
        """An enrich-only pass over units already read (their passes are
        stamped): each unit is shown the claim chains of the units it links
        to (``Unit.linked_urls``; the ``enrich`` verb fills them from the
        graph's links) and only its entries that enrich one are kept
        (``construal.enriching_only``): its own claims are never written
        again. Keyed by the enrichment generation (:attr:`enrich_gen`): one
        record (``records.enrich_id``) and one stamp (``records.
        enrich_stamp_id``) per pass, claim ids salted with
        ``records.enrich_salt``, so a rerun reads the stamp and writes
        nothing, and an attempt that stopped after its record replays it
        (id-keyed, like a construal record). A unit with no linked claims is
        skipped without a model call.

        @returns ``UnitResult`` per unit; ``skipped`` says why one was not
            enriched (``"enriched"``, ``"no linked claims"``, or the
            construal failure)
        """
        self.enrich_only = True
        out, todo = [], []
        self._prime_passes(staged)
        for st in staged:
            res = st.result
            out.append(res)
            rid, stamp = self.enrich_ids(st.pass_iri)
            try:
                if self.store.record(stamp) is not None:
                    res.skipped = "enriched"
                    continue
                rec = self.store.record(rid)
                if rec is not None:
                    # The record exists and the stamp does not: an earlier
                    # ``enrich`` run stopped after it. Runs are sequential (one
                    # CLI process at a time), so that writer is gone: a
                    # follow-up Issue it resolved without writing its Decision
                    # is finished here, not waited on (``TokenLost`` waits for
                    # a requeue the executor makes; ``enrich`` has none).
                    uc, _fields = self._load_fields(st, rec, rid)
                    requeued, self.token_requeued = self.token_requeued, True
                    try:
                        self._claims(st, uc, created_record=False, rid=rid)
                    finally:
                        self.token_requeued = requeued
                    self._create(R.stamp_doc(self.ctx, stamp, st.pass_iri), res)
                    res.construed = True
                    continue
                self._table(st, [self.ctx.harvested, self.ctx.project])
                if st.unit.ref.key not in self.tables:
                    res.skipped = "no linked claims"
                    continue
                self._own(st)
                res.asked = True
                todo.append(st)
            except WriteBlocked as exc:
                res.blocked = exc
            except (RedactionUnavailable, LeaseLost):
                raise
            except Exception as exc:  # noqa: BLE001 — blocks this unit only
                res.blocked = _failed(st.unit.ref.key, exc)
        if not todo:
            return out
        got = self._construe(todo)
        for st in todo:
            res, key = st.result, st.unit.ref.key
            if key not in got:
                fail = self.construal_failed.get(key)
                res.skipped = getattr(fail, "cause", None) or "construal-failed"
                continue
            uc, meta = got[key]
            rid, stamp = self.enrich_ids(st.pass_iri)
            try:
                if self._record_and_claims(st, uc, meta, rid_override=rid):
                    # Pieces of a long item that could not be read: an
                    # enrich pass has no fill record, so they are not asked
                    # again; the stamp is still written (bounded, one pass).
                    print(f"[bf2-write] {key}: part of it could not be read again; the rest "
                          "was added", file=sys.stderr, flush=True)
                self._create(R.stamp_doc(self.ctx, stamp, st.pass_iri), res)
                res.construed = True
            except WriteBlocked as exc:
                res.blocked = exc
            except (RedactionUnavailable, LeaseLost):
                raise
            except Exception as exc:  # noqa: BLE001 — blocks this unit only
                res.blocked = _failed(key, exc)
        return out

    # ── one call ───────────────────────────────────────────────────────────

    def run_listed(self, run_scope: str, entries: Sequence[dict], fields: dict,
                   units: Sequence[Unit], citations: Optional[dict] = None) -> list:
        """The work task's order (R1): the manifest record first, written once
        the listing is exhausted, then the units. Returns ``run``'s result."""
        self.write_manifest(run_scope, entries, fields)
        return self.run(units, citations)

    def run(self, units: Sequence[Unit], citations: Optional[dict] = None, *,
            spec: Optional[Prefetch] = None, ahead: Optional[Callable[[], None]] = None) -> list:
        """Stage then write; returns one ``UnitResult`` per unit (input order).
        ``spec`` and ``ahead``: see :meth:`write`."""
        self.blocked = []
        try:
            staged = self.stage(units, citations)
        except BaseException:
            if spec is not None:
                spec.close()
            raise
        done = {r.unit_key: r for r in self.write(staged, spec=spec, ahead=ahead)}
        for r in self.blocked:
            done[r.unit_key] = r
        return [done[u.ref.key] for u in units]


# ── the real store ─────────────────────────────────────────────────────────

def _keys_read_again(call):
    """Run one S3 call; on a credential error drop the cached clients (they
    hold the keys read when they were made), read the keys again and repeat
    it once.

    Neptune queries already do this (``graph._raw_query``); the S3 helpers do
    not, so after a long run's keys expired the next manifest or construal
    upload still signed with the old keys. A put or get of the same key is
    safe to repeat. Any other error, or a second failure, is raised.

    Several threads may fail on the same expired keys (the coverage check
    fetches in a pool): the refresh is shared (``graph._refresh_credentials_shared``),
    so the keys are vended once, not once per thread.
    """
    from neptune_memory import graph
    seen = graph.credential_generation()
    try:
        return call()
    except Exception as exc:  # noqa: BLE001 — classified by the graph layer's own test
        if not graph._is_credential_error(exc):
            raise
    graph._refresh_credentials_shared(seen)
    return call()


class GraphStore:
    """``Store`` over the typed tools, in-process (R38): every write is a
    ``CreateEntity``, ``ResourceUpdate``, ``IBISResolveIssue`` or
    ``DecisionCreate`` call; reads use the plain read path, bounded and
    id-anchored (query constants in ``coverage.py``). Machine JSON is
    uploaded by ``graph._upload_resource_to_s3`` under a content-addressed
    name (v3.4 M-6)."""

    def __init__(self, read_fn: Optional[Callable] = None):
        from neptune_memory.backfill.write_shapes import graph_read
        self.read = read_fn or graph_read

    def resolve(self, node_id: str) -> str:
        from neptune_memory.graph import _resolve_id
        return _resolve_id(node_id)

    def create(self, doc: dict) -> dict:
        from neptune_memory import server
        return json.loads(server.CreateEntity(json.dumps(doc)))

    def update_body(self, pass_iri: str, body: str) -> dict:
        from neptune_memory import server
        return json.loads(server.ResourceUpdate(pass_iri, expected_version=0, content_body=body,
                                                format="text/plain"))

    def body_sha(self, pass_iri: str) -> Optional[str]:
        """sha256 of the pass's stored body (its latest version's S3 object),
        or None when it has no version yet."""
        text = self.body_text(pass_iri)
        return None if text is None else R.sha256_text(text)

    def body_text(self, pass_iri: str) -> Optional[str]:
        """The pass's stored body (its latest version's S3 object), or None
        when it has no version yet."""
        from neptune_memory.backfill import coverage
        rows = self.read(coverage.BODY, {"pid": pass_iri})
        if not rows or not rows[0].get("src"):
            return None
        return self.load_json(rows[0]["src"]).decode("utf-8")

    def upload_json(self, record_id: str, name: str, data: bytes) -> str:
        from neptune_memory import graph
        return _keys_read_again(lambda: graph._upload_resource_to_s3(
            data, record_id, content_type="application/json", filename=name))

    def load_json(self, uri: str) -> bytes:
        from neptune_memory import graph
        if not isinstance(uri, str) or not uri.startswith("s3://"):
            raise ValueError("not an S3 object")
        return _keys_read_again(lambda: graph._fetch_content(uri))

    def record(self, node_id: str) -> Optional[dict]:
        from neptune_memory.backfill import coverage
        rows = self.read(coverage.RECORD, {"nid": node_id})
        return dict(rows[0]) if rows else None

    def present(self, ids: Sequence[str]) -> dict:
        """id -> torn (the C18 writer token still on the node) for the ids
        that exist; one ``UNWIND`` per 500 ids."""
        from neptune_memory.backfill import coverage
        out: dict = {}
        ids = list(ids)
        for i in range(0, len(ids), coverage.BATCH):
            for r in self.read(coverage.PRESENT, {"ids": ids[i:i + coverage.BATCH]}) or []:
                out[r["id"]] = bool(r.get("torn"))
        return out

    def issue_state(self, issue_iri: str) -> tuple:
        """(status short name or None, adopted position id or None)."""
        from neptune_memory.backfill import coverage
        from neptune_memory.vocab import STATUS_ADOPTED
        rows = self.read(coverage.POSITIONS, {"iid": issue_iri})
        if not rows:
            return None, None
        st = rows[0].get("status")
        adopted = [p for p, s in (rows[0].get("positions") or []) if p and s == STATUS_ADOPTED]
        return (st.rsplit("status-", 1)[-1] if st else None), (adopted[0] if adopted else None)

    def resolve_issue(self, issue_iri: str, position_iri: str) -> dict:
        from neptune_memory import server
        return json.loads(server.IBISResolveIssue(issue_iri, position_iri))

    def decisions_for(self, issue_iri: str) -> list:
        from neptune_memory.backfill import coverage
        return [r["id"] for r in self.read(coverage.DECISIONS, {"iid": issue_iri}) or []]

    def decision_create(self, question: str, answer: str, issue_iri: str, scope: str,
                        attributed_to: Optional[str] = None) -> dict:
        from neptune_memory import server
        return json.loads(server.DecisionCreate(question=question, answer=answer,
                                                rationale_issue=issue_iri, scope_id=scope,
                                                attributed_to=attributed_to))

    def person(self, login: str) -> Optional[str]:
        """The id of the Person NeptuneMemory keys on ``login`` (the lowest,
        when several exist), or None."""
        from neptune_memory.backfill import coverage
        rows = self.read(coverage.PERSON, {"login": login}) or []
        return rows[0]["id"] if rows else None

    def newest_pass(self, unit_iri: str) -> Optional[dict]:
        """The unit's newest pass with its ``nm-pass`` fields, or None."""
        from neptune_memory.backfill import coverage
        return coverage.newest_passes(self.read, [unit_iri]).get(unit_iri)

    def unit_passes(self, unit_iri: str) -> list:
        """The ids of every valid pass of the unit (``coverage.newest_passes``
        chains), sorted."""
        from neptune_memory.backfill import coverage
        chains: dict = {}
        coverage.newest_passes(self.read, [unit_iri], {}, chains)
        return sorted(chains.get(unit_iri, {}))

    def by_url(self, project: str, urls: Sequence[str],
               source_key: Optional[str] = None) -> dict:
        """url -> existing Resource id whose https ``dcterms:source`` or
        ``memory:uri`` is one of ``urls``, in the project's tree (F12);
        never another source's unit concept nor a v1 Resource another source
        already wrote on (``source_key``)."""
        from neptune_memory.backfill import coverage
        return coverage.adoption_map(self.read, project, urls, source_key,
                                     load_json=self.load_json, resolve=self.resolve)

    def prior_claims(self, scopes: Sequence[str], url: str,
                     exclude_unit: Optional[str] = None) -> list:
        """The claims already recorded for ``url`` in ``scopes``, without
        ``exclude_unit``'s own (``coverage.prior_claims``; read-only)."""
        from neptune_memory.backfill import coverage
        return coverage.prior_claims(self.read, scopes, url, exclude_unit=exclude_unit)

    def open_issues(self, harvested: str, unit_iri: str, tag: str) -> list:
        """The open Issues the project's other units recorded, whichever
        source wrote them (``coverage.open_issues``; read-only)."""
        from neptune_memory.backfill import coverage
        return coverage.open_issues(self.read, harvested, unit_iri, tag)

    def link_targets(self, project: str, urls: Sequence[str]) -> dict:
        """url -> the unit concepts of that url in the project's tree, any
        source's (``coverage.link_targets``; read-only)."""
        from neptune_memory.backfill import coverage
        return coverage.link_targets(self.read, project, urls)

    def linked_claims(self, project: str, scopes: Sequence[str], urls: Sequence[str],
                      own: str = "", passes: Optional[dict] = None) -> list:
        """The claim chains the newest stamped passes of the units of ``urls``
        recorded, without ``own``'s (``coverage.linked_claims``; read-only,
        bounded). ``passes``: :meth:`stamped_passes` already read."""
        from neptune_memory.backfill import coverage
        return coverage.linked_claims(self.read, self.resolve, project, scopes, urls, own,
                                      passes=passes)

    def stamped_passes(self, project: str, urls: Sequence[str]) -> dict:
        """``coverage.stamped_passes`` (read-only)."""
        from neptune_memory.backfill import coverage
        return coverage.stamped_passes(self.read, self.resolve, project, urls)

    def references(self, ids: Sequence[str]) -> dict:
        """src -> the ids its ``dcterms:references`` edges point to."""
        from neptune_memory.backfill import coverage
        return coverage.references(self.read, ids)

    def add_references(self, src: str, tgts: Sequence[str]) -> bool:
        """Add the edges ``src -[dcterms:references]-> tgts`` through the
        typed ``ResourceUpdate(references=...)`` (no
        raw write shape), at most
        ``graph._MAX_REFERENCES`` targets per call. Each call sends the
        unit's current version (0 for a unit not versioned yet); on a
        ``version_conflict`` the version is read again and the call retried
        once; a target removed since the plan read is dropped and the rest of
        its chunk sent once more. True only when every chunk's edges exist
        afterwards: a caller
        counting the targets as added must not count a chunk that did not.

        @raises GraphError (from the tool's reply) on any other refusal
        """
        from neptune_memory.graph import _MAX_REFERENCES
        tgts = [t for t in dict.fromkeys(tgts) if t and t != src]
        wins = [self._references(src, tgts[i:i + _MAX_REFERENCES])
                for i in range(0, len(tgts), _MAX_REFERENCES)]
        return bool(wins) and all(wins)

    def _references(self, src: str, tgts: Sequence[str]) -> bool:
        from neptune_memory import server
        from neptune_memory.graph import GraphError
        from neptune_memory.versioned_entity import _read_versioned_state
        tgts = list(tgts)
        conflict_retried = gone_dropped = False
        while True:
            version = _read_versioned_state(src).version
            reply = json.loads(server.ResourceUpdate(src, expected_version=version,
                                                     references=list(tgts)))
            err = reply.get("error") if isinstance(reply, dict) else None
            if err is None:
                # A dropped gone target is not added: the chunk is not a win.
                return not reply.get("references_missing") and not gone_dropped
            if "version_conflict" in str(err) and not conflict_retried:
                conflict_retried = True
                continue  # another writer moved the unit: read its version again
            if REFERENCE_GONE in str(err):
                # A target removed since the plan read. The tool refuses the
                # whole call before any write; drop that id and send the rest
                # of the chunk once, so its other edges do not wait for the
                # next ``link``.
                gone = str(err).split(REFERENCE_GONE, 1)[1].lstrip(": ").strip()
                rest = [t for t in tgts if t != gone]
                if gone_dropped or len(rest) == len(tgts) or not rest:
                    return False
                tgts, gone_dropped = rest, True
                continue
            raise GraphError(str(err))


__all__ = ["Writer", "Store", "GraphStore", "Prefetch", "WriteBlocked", "TokenLost",
           "UnitResult", "Staged",
           "BODY_CHANGED", "BODY_CHANGED_CODE", "CONSTRUAL_UNREADABLE", "WAITING_FOR_DECISION",
           "DAMAGED_ITEM", "NOT_SAVED"]
