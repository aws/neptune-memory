# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 unit model (design C1; R1, R4, R26, R40).

A *unit* is one item of a source: a commit of a code repo, a pull request or
an issue of a GitHub repository. Every fetcher returns ``Unit`` values and the run core reads only
``UnitRef`` keys and cursors, so these models are the contract between them.

* ``UnitRef.key`` is identity only, ``adapter:root_id:unit_id`` (R1): it never
  carries a revision. ``rev`` is the coverage revision (a commit sha, or the
  newest reply time of a thread, or a document's update time, in integer
  microseconds); two refs that
  differ only in ``rev`` name the same unit.
* All three models are frozen and JSON-only (``strict``): a fetcher hands the
  run core plain data, never live objects, and nothing mutates a unit after
  it is listed. ``schema_version`` is closed; another version is rejected,
  never coerced.
* A fetcher that cannot deliver a complete unit raises (``IncompleteUnit``,
  ``UnitGone``, ``AuthExpired``); it never returns an empty or shortened body
  (R26). They share ``FetchError`` so a caller can catch "the fetch did not
  produce a unit" in one place.

Pure: imports nothing from the server, the graph or a harness, so
the run core can import it (design §9.4).

@module neptune_memory.backfill.units
"""

from __future__ import annotations

from typing import List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt, StrictStr

#: The one schema version this build reads and writes.
SCHEMA_VERSION = 1

_FROZEN = ConfigDict(frozen=True, strict=True, extra="forbid")


class UnitRef(BaseModel):
    """Identity and coverage revision of one unit.

    @property adapter Source family (``code``, ``github``)
    @property root_id The source's root (``github.com/<owner>/<repo>``)
    @property unit_id The item within the root (a commit sha, a pull request
        or issue number)
    @property rev Coverage revision: a sha (``str``) or integer microseconds
    """

    model_config = _FROZEN

    schema_version: Literal[1] = SCHEMA_VERSION
    adapter: StrictStr
    root_id: StrictStr
    unit_id: StrictStr
    rev: Union[StrictInt, StrictStr]

    @property
    def key(self) -> str:
        """The unit key ``adapter:root_id:unit_id`` (R1); never includes ``rev``."""
        return f"{self.adapter}:{self.root_id}:{self.unit_id}"


class Unit(BaseModel):
    """One fetched unit, complete by construction (R26).

    @property ref The unit's identity and revision
    @property canonical_url The https URL a person opens (R25)
    @property title One line, e.g. ``"<repo>: <commit subject>"``
    @property body The full fetched text, before redaction
    @property complete Always True for a returned unit; a fetcher that cannot
        deliver all of it raises IncompleteUnit instead
    @property source_id The reader's own id of the item, when it differs from
        ``ref.unit_id`` (agent fetch, design C5); None otherwise
    @property former_source Where the item came from before this source held
        it (a document imported from another system keeps its old id there);
        the unit concept records it as ``memory:formerSource``. None otherwise
    @property linked_urls The canonical URLs of other units this one restates
        (a review's commits, as the code family names them);
        the writer shows the claims already recorded for them to the
        construer as ``prior``, read-only. None otherwise
    """

    model_config = _FROZEN

    schema_version: Literal[1] = SCHEMA_VERSION
    ref: UnitRef
    canonical_url: StrictStr
    title: StrictStr
    body: StrictStr
    complete: StrictBool
    source_id: Optional[StrictStr] = None
    former_source: Optional[StrictStr] = None
    linked_urls: Optional[List[StrictStr]] = None


class Window(BaseModel):
    """The time window of one run of one source, frozen at plan time.

    ``until`` is fixed when the run is planned and never moves during it, so
    every attempt of the run reads the same window (R1: the manifest freezes
    ``until``). ``lookback_s`` bounds how old a Slack parent may be and still
    be re-read for late replies (R4; default 14 days in the Slack fetcher).

    @property start The watermark the run started from (µs, a sha) or None
    @property until Integer microseconds, UTC
    @property lookback_s Seconds; 0 for sources without lookback (code)
    """

    model_config = _FROZEN

    schema_version: Literal[1] = SCHEMA_VERSION
    start: Optional[Union[StrictInt, StrictStr]] = None
    until: StrictInt
    lookback_s: StrictInt = 0

    def in_lookback(self, parent_us: int) -> bool:
        """True when a parent posted at ``parent_us`` is young enough to be re-read.

        @param parent_us The parent's time, integer microseconds UTC
        """
        return parent_us >= self.until - self.lookback_s * 1_000_000

    def listing_since_us(self) -> Optional[int]:
        """The oldest parent time a listing must read (integer µs UTC).

        The watermark or the lookback edge (``until - lookback_s``), whichever
        is older, so new parents and lookback parents are both listed (R4).
        None before the first run: the listing starts at the beginning.

        @raises TypeError when ``start`` is not a time (a sha watermark has no time)
        """
        if self.start is None:
            return None
        if isinstance(self.start, bool) or not isinstance(self.start, int):
            raise TypeError("a commit-id start has no time")
        return min(self.start, self.until - self.lookback_s * 1_000_000)


class FetchError(Exception):
    """Base of the errors a fetcher raises instead of returning a unit."""


class IncompleteUnit(FetchError):
    """The fetch returned only part of the unit (a cut diff, a missing page)."""

    def __init__(self, unit_key: str, missing: Optional[List[str]] = None, detail: str = ""):
        self.unit_key = unit_key
        self.missing = list(missing or [])
        self.detail = detail
        super().__init__(f"{unit_key}: incomplete ({', '.join(self.missing) or detail or 'unknown part'})")


class UnitGone(FetchError):
    """The unit was listed but no longer exists at the source."""

    def __init__(self, unit_key: str, detail: str = ""):
        self.unit_key = unit_key
        self.detail = detail
        super().__init__(f"{unit_key}: gone{': ' + detail if detail else ''}")


class AuthExpired(FetchError):
    """A credential the fetch needs is missing or expired (R40, Floor 7).

    @param credential Which one (``git-ssh``, ``git-https``, ``github``, ...)
    @param source_key The source that needs it
    @param detail A short, already-redacted reason
    """

    def __init__(self, credential: str, source_key: str, detail: str = ""):
        self.credential = credential
        self.source_key = source_key
        self.detail = detail
        super().__init__(f"{source_key}: {credential} sign-in needed")
