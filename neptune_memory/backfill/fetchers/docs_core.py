# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The document model the GitHub fetcher reads a pull request or an issue into.

The GitHub fetcher (``fetchers/github.py``) builds each pull request or issue
with these helpers, and the writer (``records.py``) and the construal step
(``construal.py``) read the same shape back. It is kept apart from the fetcher
because what a document is once read does not depend on where it came from:

* **Sections** (:func:`split_sections`): a markdown body split at its ATX
  headings (``#`` to ``######``), outside fenced code blocks. Text before the
  first heading is its own ``(preamble)`` part. A section's id is its heading
  path (``Top > Sub``); a repeated path gets ``#2``, ``#3``... The split is
  lossless: the sections' texts joined are the body.
* **Part digests** (:func:`parts`, :func:`parts_digest`): one sha256 per
  section over its text with surrounding blank lines dropped (so appending a
  section does not mark the previous one changed), and ``<count>:<sha256>``
  over the ``(id, sha)`` list in document order, the shape a pass's
  ``parts=`` uses.
* **Delta** (:func:`delta`): the ids of the sections that are new or changed
  since a prior part list; the writer construes only those, the prior claims
  read-only.
* **The unit text** (:func:`document_text`): the framing line a construer reads
  first (family, title, place, link, last editor and time), then the body.
* **Comments** (:func:`with_comments`): a document's comment threads
  after its body, each comment headed by its author and time;
  :func:`comment_segments` reads them back for per-citation attribution.
  A code review's unit (a pull request) is built the same way: framing line
  (noun ``review``), description, then its review threads.

Callers redact first (``redaction.redact_harvested``) and split after, so a
heading never carries an unredacted secret into a part id.

Kept as plain functions with no reader and no graph, so a later per-family
gate stage in the executor, ahead of the construer, can use them unchanged.

@module neptune_memory.backfill.fetchers.docs_core
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Tuple

PREAMBLE = "(preamble)"
#: The nouns a unit's framing line may use (:func:`document_text`): a
#: document, or a code review. ``records._DOC_HEAD`` and
#: ``construal._FRAME`` / ``_LEAD`` match both.
FRAME_NOUNS = ("document", "review")
#: Separator of a heading path in a part id.
PATH_SEP = " > "

_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_FENCE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")


@dataclass(frozen=True)
class Section:
    """One heading section: its id (heading path) and its exact text."""

    part_id: str
    text: str


def split_sections(body: str) -> List[Section]:
    """The body's heading sections, in order; their texts joined are ``body``.

    @param body Markdown text, already redacted
    """
    out: List[Section] = []
    stack: List[Tuple[int, str]] = []
    seen: dict = {}
    cur_id = PREAMBLE
    cur: List[str] = []
    fence = None
    for line in body.splitlines(keepends=True):
        bare = line.rstrip("\r\n")
        m = _FENCE.match(bare)
        # CommonMark: a fence closes only on the same character, at least as
        # long as the opening run.
        if fence is None and m:
            fence = (m.group(1)[0], len(m.group(1)))
        elif fence is not None and m and m.group(1)[0] == fence[0] \
                and len(m.group(1)) >= fence[1]:
            fence = None
        h = _HEADING.match(bare) if fence is None and not m else None
        if h:
            if cur:
                # Even blank lines before the first heading are kept (as the
                # preamble), so the split stays lossless.
                out.append(Section(cur_id, "".join(cur)))
            level = len(h.group(1))
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, " ".join(h.group(2).split())))
            path = PATH_SEP.join(t for _, t in stack)
            seen[path] = seen.get(path, 0) + 1
            cur_id = path if seen[path] == 1 else f"{path}#{seen[path]}"
            cur = [line]
            continue
        cur.append(line)
    if cur:
        out.append(Section(cur_id, "".join(cur)))
    return out


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parts(sections: Iterable[Section]) -> List[Tuple[str, str]]:
    """``(part id, sha256)`` per section, in document order.

    The digest is over the section's text with surrounding whitespace dropped:
    a section added after this one only moves the blank line between them.
    """
    return [(s.part_id, _sha(s.text.strip())) for s in sections]


def parts_digest(rows: Sequence[Tuple[str, str]]) -> str:
    """``<count>:<sha256>`` over the parts in document order (the pass ``parts=``)."""
    h = _sha("\n".join(f"{pid} {sha}" for pid, sha in rows))
    return f"{len(rows)}:{h}"


def delta(current: Sequence[Tuple[str, str]], prior: Sequence[Tuple[str, str]]) -> List[str]:
    """The ids of the parts in ``current`` that are new or changed since ``prior``."""
    before = dict(prior)
    return [pid for pid, sha in current if before.get(pid) != sha]


def one_line(text: str) -> str:
    """``text`` with every run of whitespace, newlines included, as one space."""
    return " ".join(str(text or "").split())


# ── comments ───────────────────────────────────────────────────────────────
#
# A document's comment threads are read as extra parts of its unit:
# after the body, under :data:`COMMENTS_HEADING`, one ``## Comment thread``
# section per thread (so construal's heading split keeps a thread whole),
# each comment as ``Comment by <who> at <time>:`` (a reply ``Reply by``) then
# its text. The writer reads those lines back to attribute a claim quoted
# from a comment to that comment's author (``records.citation_author``), so
# no other line may look like one: :func:`escape_markers` puts a backslash in
# front of any body or comment line that would.

#: The heading that starts a document's comments in its unit text.
COMMENTS_HEADING = "# Comments on this document"
#: How a thread's heading starts; the thread's state follows in brackets.
THREAD_PREFIX = "## Comment thread "
#: The two comment header words: a thread's first comment, and a reply.
COMMENT, REPLY = "Comment", "Reply"

#: A body or comment line that could be read as one of the lines above.
_MARKER = re.compile(r"^[ \t]*(?:#{1,6}[ \t]+Comments?[ \t]|(?:Comment|Reply) by )")
_THREAD_LINE = re.compile(r"^## Comment thread \((?:open|resolved)\) on [^\n]*$")
_COMMENT_LINE = re.compile(r"^(?:Comment|Reply) by (?P<who>[^\n]+?) at (?P<when>\S+):$")


def escape_markers(text: str) -> str:
    """``text`` with a backslash before every line that reads as a comment
    marker line (:data:`COMMENTS_HEADING`, a thread heading, a comment
    header); every other line is unchanged."""
    return "".join("\\" + line if _MARKER.match(line) else line
                   for line in (text or "").splitlines(keepends=True))


def comment_block(kind: str, who: str, when: str, text: str) -> str:
    """One comment: its header line, then its (escaped) text."""
    who = one_line(who) or "an unknown person"
    return f"{kind} by {who} at {when}:\n{escape_markers(text).strip()}\n"


def thread_text(state: str, anchor: str, comments: Sequence[str]) -> str:
    """One thread's section: its heading (state, what it is pinned to), then
    its comment blocks (:func:`comment_block`), oldest first.

    @param state ``open`` or ``resolved``
    @param anchor What the thread is on: ``"<quoted text>"``, ``the document``...
    """
    return f"{THREAD_PREFIX}({state}) on {one_line(anchor)}\n\n" + "\n".join(comments)


def with_comments(body: str, threads: Sequence[str]) -> str:
    """``body``, then its comment threads under :data:`COMMENTS_HEADING`; the
    body alone when there are none."""
    if not threads:
        return body
    sep = "" if body.endswith("\n") or not body else "\n"
    return f"{body}{sep}\n{COMMENTS_HEADING}\n\n" + "\n".join(threads)


@dataclass(frozen=True)
class Segment:
    """A stretch of a document unit's text and who wrote it: ``who`` is the
    comment author as the header names it, or None for the document's own
    text (and for thread headings)."""

    who: Optional[str]
    text: str


def comment_segments(text: str) -> List[Segment]:
    """``text`` (a document unit, as :func:`document_text` of
    :func:`with_comments`) cut at its comment marker lines: first the document
    itself, then each thread heading and each comment, in order. Lossless:
    the segments' texts joined are ``text``."""
    out: List[Segment] = []
    who: Optional[str] = None
    cur: List[str] = []
    in_comments = False
    for line in text.splitlines(keepends=True):
        bare = line.rstrip("\r\n")
        start = None
        if not in_comments:
            if bare == COMMENTS_HEADING:
                in_comments, start = True, (None,)
        elif _THREAD_LINE.match(bare):
            start = (None,)
        else:
            m = _COMMENT_LINE.match(bare)
            if m:
                start = (m["who"],)
        if start is not None:
            if cur:
                out.append(Segment(who, "".join(cur)))
            who, cur = start[0], []
        cur.append(line)
    if cur:
        out.append(Segment(who, "".join(cur)))
    return out


def document_text(*, family_label: str, title: str, where: str, url: str, editor: str,
                  edited: str, body: str, version=None, noun: str = "document") -> str:
    """The unit text a construer reads: one framing line, one edit line, the body.

    @param family_label The source's name, e.g. ``GitHub``
    @param where The place the document lives, e.g. ``repository owner/repo``
    @param noun What the unit is: ``document``, or ``review`` for a code
        review (``records`` and ``construal`` read both)
    """
    if noun not in FRAME_NOUNS:
        raise ValueError(f"unknown unit noun {noun!r}")
    edit = f"Last edited by {one_line(editor) or 'an unknown person'} at {edited}"
    if version is not None:
        edit += f", version {version}"
    head = f'{family_label} {noun} "{one_line(title)}" in {one_line(where)} ({url})'
    return f"{head}\n{edit}.\n\n{body}"
