# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Watermark kinds: the closed ``memory:watermark_kind`` dispatch (design R2, C7).

A watermark is compared by its source's kind, never as a byte string (a
byte compare of ``...27.858019Z`` with ``...27.858Z`` never advances, and
``1000000000.1`` sorts before ``999999999.9``):

* ``git-sha``: first-parent ancestry in the source's repository. Two commits
  of which neither is an ancestor of the other mean the branch history was
  rewritten (a force push): :class:`HistoryRewritten`, and the source blocks.
* ``slack-ts``: ``<seconds>.<micros>`` as integer microseconds.
* ``iso-utc-us``: an ISO 8601 time with up to 6 fractional digits, naive read
  as UTC, as integer microseconds.

An absent or unknown kind is a malformed registration, never a guess
(R2, R41). This module holds only the kinds; the compare-and-set that moves a
stored watermark is the watermark CAS.

Pure apart from git ancestry, which runs through the code fetcher's hermetic
``GitRunner`` (imported on first use, so the run core can import this module
without git).

@module neptune_memory.backfill.watermark_kinds
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Optional, Union

#: The closed set of watermark kinds (R2).
KINDS = ("git-sha", "slack-ts", "iso-utc-us")

_SHA = re.compile(r"[0-9a-f]{40}")
_SLACK = re.compile(r"(\d{1,12})(?:\.(\d{1,6}))?")
_ISO = re.compile(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?"
                  r"(Z|[+-]\d{2}:?\d{2})?")
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class MalformedRegistration(ValueError):
    """A registration field the backfill cannot read (here: a watermark or its kind)."""


class HistoryRewritten(Exception):
    """A stored commit is not an ancestor of the branch head (force push), or is gone."""


def check_kind(kind: Optional[str]) -> str:
    """Return ``kind`` if it is one of :data:`KINDS`.

    @raises MalformedRegistration for an absent or unknown kind
    """
    if kind not in KINDS:
        shown = "missing" if not kind else repr(kind)
        raise MalformedRegistration(f"unknown watermark kind ({shown})")
    return kind


def to_us(value: str, kind: str) -> int:
    """A ``slack-ts`` or ``iso-utc-us`` value as integer microseconds UTC.

    @raises MalformedRegistration for a value its kind cannot read, or for
        ``git-sha`` (a sha has no time)
    """
    check_kind(kind)
    if not isinstance(value, str):
        raise MalformedRegistration(f"{kind} value is not text")
    if kind == "slack-ts":
        m = _SLACK.fullmatch(value)
        if not m:
            raise MalformedRegistration(f"not a Slack time: {value!r}")
        return int(m.group(1)) * 1_000_000 + int((m.group(2) or "").ljust(6, "0"))
    if kind == "iso-utc-us":
        m = _ISO.fullmatch(value)
        if not m:
            raise MalformedRegistration(f"not an ISO time: {value!r}")
        y, mo, d, h, mi, s, frac, tz = m.groups()
        try:
            dt = datetime(int(y), int(mo), int(d), int(h), int(mi), int(s), tzinfo=timezone.utc)
        except ValueError:
            raise MalformedRegistration(f"not an ISO time: {value!r}") from None
        if tz and tz != "Z":
            sign = 1 if tz[0] == "+" else -1
            digits = tz[1:].replace(":", "")
            dt -= sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
        whole = (dt - _EPOCH) // timedelta(seconds=1)
        return whole * 1_000_000 + int((frac or "").ljust(6, "0"))
    raise MalformedRegistration("a commit id has no time")


def format_us(us: int, kind: str) -> str:
    """The stored form of a time watermark (``slack-ts`` keeps 6 digits; ISO ends ``Z``)."""
    check_kind(kind)
    if kind == "slack-ts":
        return f"{us // 1_000_000}.{us % 1_000_000:06d}"
    if kind == "iso-utc-us":
        dt = _EPOCH + timedelta(microseconds=us)
        base = dt.strftime("%Y-%m-%dT%H:%M:%S")
        return f"{base}.{dt.microsecond:06d}Z" if dt.microsecond else f"{base}Z"
    raise MalformedRegistration("a commit id has no time")


def validate(value: str, kind: str) -> str:
    """Return ``value`` if its kind can read it.

    @raises MalformedRegistration otherwise
    """
    check_kind(kind)
    if kind == "git-sha":
        if not isinstance(value, str) or not _SHA.fullmatch(value):
            raise MalformedRegistration(f"not a commit id: {value!r}")
        return value
    to_us(value, kind)
    return value


def compare(a: str, b: str, kind: Optional[str], repo: Union[str, object, None] = None) -> int:
    """-1, 0 or 1 as ``a`` is older than, equal to or newer than ``b``.

    @param kind One of :data:`KINDS`
    @param repo For ``git-sha``: a git dir path, or an object with
        ``is_ancestor(a, b)`` (the code fetcher)
    @raises MalformedRegistration for an unknown kind or unreadable value;
        HistoryRewritten when two commits are not on one first-parent line;
        the code fetcher's GitError when git cannot answer (retried, not a
        rewrite)
    """
    check_kind(kind)
    if kind != "git-sha":
        x, y = to_us(a, kind), to_us(b, kind)
        return (x > y) - (x < y)
    validate(a, kind)
    validate(b, kind)
    if a == b:
        return 0
    if repo is None:
        raise MalformedRegistration("comparing commit ids needs their repository")
    is_ancestor = getattr(repo, "is_ancestor", None)
    if is_ancestor is None:
        from neptune_memory.backfill.fetchers.code import GitRunner
        runner = GitRunner()
        path = str(repo)

        def is_ancestor(x, y):  # noqa: E306 - binds the path for the two calls below
            return runner.is_ancestor(path, x, y)
    if is_ancestor(a, b):
        return -1
    if is_ancestor(b, a):
        return 1
    raise HistoryRewritten("the two commits are not on one line of history")


def newer(a: str, b: str, kind: Optional[str], repo: Union[str, object, None] = None) -> bool:
    """True when ``a`` is strictly newer than ``b`` by its kind."""
    return compare(a, b, kind, repo) > 0
