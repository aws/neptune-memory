# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 run core: the gate's decision over one run of one source (design C6; R1, R4, R9).

Every source run follows enumerate -> manifest -> bounded construal batches ->
verify coverage -> advance watermark (R1). This module is the last two steps,
as pure functions over the run's frozen manifest and the covered set the gate
re-read from the graph:

* **Contiguous prefix.** Units are in cursor order after the watermark ``W``.
  ``P`` is the cursor of the last unit of the covered run that starts at the
  first unit; a gap stops it (a skipped unit is a gap too).
* **Advance target** ``max(W, min(P, oldest_uncovered + lookback - margin))``
  for time kinds with a lookback (Slack, R4); ``P`` otherwise (code). A
  lookback unit (an older parent re-read for late replies) gates ``done`` but
  never blocks the advance.
* **Forward only.** A target older than ``W`` raises
  :class:`ForwardOnlyViolation` before the CAS is called; the only backward
  move is the operator's ``reset-watermark`` (R33).
* **Verdict.** ``done`` only when the listing is exhausted and every unit,
  lookback units included, is covered (R9). First unit uncovered: exit 3, no
  advance. A later gap: advance to ``P``, exit 0, ``incomplete``. A repair
  manifest (``contiguous=False``) reports coverage only. An empty listing
  without the exhausted signal after a non-empty one blocks the source.
* **Exhausted** iff the last page read says ``hasMore == false``; a page with
  ``hasMore == true`` and no ``nextCursor``, or no ``hasMore`` at all, is a
  listing that cannot be trusted (:class:`ListingBlocked`, R4).

The CAS is injected (``cas(expected, new) -> rows``): the watermark CAS query
is ``watermark.advance``'s. Imports nothing from the server, the graph or a
harness (design §9.4 PC X4).

@module neptune_memory.backfill.core
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Collection, List, Optional, Sequence, Union

from neptune_memory.backfill import watermark_kinds as wk
from neptune_memory.backfill.units import Window

#: One run interval (R1 ``margin``): late replies newer than this are re-read.
DEFAULT_MARGIN_S = 86_400

Cursor = Union[int, str]

#: Owner lines (each passes owner_text_ok; asserted by test_bf2_core).
FIRST_MISSING = ("The oldest new item of this source could not be read yet, so nothing "
                 "was counted. The next run tries it again.")
GAP = "{n} of this source's items are not read yet. The next run tries them again."
LIST_UNFINISHED = "The list of items for this source is not finished yet. The next run continues it."
EMPTY_BLOCK = ("This source listed no items although it had some before, so it was stopped "
               "and nothing was changed. Ask the person who set this up to check it.")
REPAIR = "A repair run only checks which items are read; it changes nothing else."
DONE = "Every item of this source is read."


class ForwardOnlyViolation(Exception):
    """An advance would move the watermark backwards."""


class ListingBlocked(Exception):
    """A listing page cannot be trusted (``hasMore`` missing, or true without a cursor)."""


@dataclass(frozen=True)
class ManifestEntry:
    """One manifest unit: its key and cursor (µs for time kinds, a sha for git)."""

    key: str
    cursor: Cursor
    lookback: bool = False


@dataclass(frozen=True)
class Manifest:
    """The run's frozen list of units for one source (R1)."""

    source_key: str
    kind: str
    units: Sequence[ManifestEntry] = ()
    contiguous: bool = True
    exhausted: bool = True
    lookback_s: int = 0


@dataclass
class GateResult:
    """The gate's decision. ``verdict`` is None for a repair window."""

    exit_code: int
    verdict: Optional[str]
    target: Optional[str]
    missing: List[str] = field(default_factory=list)
    reason: str = ""
    outcome: str = ""
    cas_rows: int = 0


def _stored(c: Cursor, kind: str) -> str:
    return wk.format_us(c, kind) if isinstance(c, int) else c


def advance_target(manifest: Manifest, covered: Collection[str], watermark: Optional[str],
                   *, margin_s: int = DEFAULT_MARGIN_S) -> Optional[str]:
    """The watermark the gate may move to, or None (first new unit uncovered, or nothing new).

    @param covered Keys of covered units (skipped units already removed)
    @param watermark The stored watermark ``W`` (None before the first run)
    """
    fresh = [u for u in manifest.units if not u.lookback]
    prefix_end = None
    for u in fresh:
        if u.key not in covered:
            break
        prefix_end = u.cursor
    if prefix_end is None:
        return None
    uncovered = [u.cursor for u in manifest.units if u.key not in covered]
    if manifest.lookback_s > 0 and uncovered and isinstance(prefix_end, int):
        cap = min(uncovered) + manifest.lookback_s * 1_000_000 - margin_s * 1_000_000
        target = min(prefix_end, cap)
        if watermark is not None:
            target = max(wk.to_us(watermark, manifest.kind), target)
        return _stored(target, manifest.kind)
    return _stored(prefix_end, manifest.kind)


def check_forward(watermark: Optional[str], new: str, kind: str,
                  compare: Optional[Callable[[str, str], int]] = None) -> None:
    """@raises ForwardOnlyViolation when ``new`` is older than ``watermark``."""
    if watermark is None:
        return
    cmp = compare or (lambda a, b: wk.compare(a, b, kind))
    if cmp(new, watermark) < 0:
        raise ForwardOnlyViolation(f"{new} is older than {watermark}")


def advance(cas: Callable[[Optional[str], str], int], expected: Optional[str], new: str,
            kind: str, compare: Optional[Callable[[str, str], int]] = None) -> int:
    """Check forward-only, then call the CAS; returns its row count."""
    check_forward(expected, new, kind, compare)
    return cas(expected, new)


def gate(manifest: Manifest, covered: Collection[str], watermark: Optional[str], *,
         cas: Callable[[Optional[str], str], int],
         compare: Optional[Callable[[str, str], int]] = None,
         skipped: Collection[str] = (), previous_units: Optional[int] = None,
         margin_s: int = DEFAULT_MARGIN_S) -> GateResult:
    """Decide one source's gate from its manifest and the covered set.

    @param covered Keys the gate re-read as covered from the graph
    @param cas ``cas(expected, new) -> rows``, called at most once
    @param compare ``compare(a, b) -> -1|0|1`` for the kind (git needs the repo)
    @param skipped Keys the run skipped with a reason; a skip is a gap
    @param previous_units How many units the source's previous manifest had
    """
    covered_now = set(covered) - set(skipped)
    units = list(manifest.units)
    missing = [u.key for u in units if u.key not in covered_now]
    if not manifest.contiguous:
        k = len(units) - len(missing)
        return GateResult(0, None, None, missing, REPAIR,
                          f"repair: {k}/{len(units)} covered, watermark unchanged")
    if not units and not manifest.exhausted and previous_units:
        return GateResult(3, "blocked", None, [], EMPTY_BLOCK, "watermark unchanged")
    if not manifest.exhausted:
        return GateResult(0, "incomplete", None, missing, LIST_UNFINISHED, "watermark unchanged")
    target = advance_target(manifest, covered_now, watermark, margin_s=margin_s)
    if target is None and any(not u.lookback for u in units):
        return GateResult(3, "incomplete", None, missing, FIRST_MISSING, "watermark unchanged")
    rows, outcome = 0, "watermark unchanged"
    if target is not None and target != watermark:
        rows = advance(cas, watermark, target, manifest.kind, compare)
        outcome = (f"watermark {watermark} -> {target}" if rows
                   else "watermark unchanged: another run moved it first")
    reason = DONE if not missing else GAP.format(n=len(missing))
    return GateResult(0, "done" if not missing else "incomplete", target, missing, reason,
                      outcome, rows)


def in_lookback(window: Window, parent_us: int) -> bool:
    """True when a parent is young enough to be re-read for late replies (R4)."""
    return window.in_lookback(parent_us)


def listing_exhausted(pages: Sequence[dict]) -> bool:
    """True iff the last page read says ``hasMore == false``.

    @raises ListingBlocked for a page with no boolean ``hasMore``, or with
        ``hasMore == true`` and an absent or empty ``nextCursor``
    """
    for page in pages:
        more = page.get("hasMore")
        if not isinstance(more, bool):
            raise ListingBlocked("a page has no hasMore")
        if more and not page.get("nextCursor"):
            raise ListingBlocked("a page says there is more but gives no cursor")
    return bool(pages) and pages[-1]["hasMore"] is False


#: A thread is complete exactly when its own reply listing is exhausted.
thread_complete = listing_exhausted
