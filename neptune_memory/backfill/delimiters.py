# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The one module that spells the v2 prompt delimiters (design C5 "Delimiters";
test plan §3.6, §3.21 ``test_one_delimiter_module``).

Untrusted text (a unit's body, a reader's output) is wrapped between an
opening and a closing delimiter that carry a per-batch random nonce. The
nonce is drawn after the text is known, so no text can contain a matching
closing delimiter; the stem is also stripped from the text before wrapping
(:func:`strip`), so a forged delimiter with a guessed or static nonce cannot
appear inside a block either.

No other v2 file spells a delimiter stem: code and tests build delimiters
through :class:`Delimiters` and the names below.

Shapes (``<nonce>`` = 16 lowercase hex characters)::

    <<<UNTRUSTED-UNIT-<nonce> u3>>>        open, with an optional label
    <<<END-UNTRUSTED-UNIT-<nonce>>>        close

@module neptune_memory.backfill.delimiters
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from typing import Optional

#: Parts of every delimiter. ``STEM`` is the only place the three angle
#: brackets are written; everything else is built from these.
STEM = "<" * 3
TAIL = ">" * 3
END = "END-"
SEP = "-"

#: Block names. UNIT wraps one unit's text; CONSTRUAL_JSON frames the
#: construer's answer; TASK and DATA are the agent-fetch brief's blocks.
UNIT = "UNTRUSTED-UNIT"
TASK = "NM-TASK"
DATA = "NM-DATA"
CONSTRUAL_JSON = "NM-CONSTRUAL-JSON"
NAMES = (UNIT, TASK, DATA, CONSTRUAL_JSON)

_NONCE = re.compile(r"^[0-9a-f]{16}$")

#: Any delimiter stem, opening or closing, in any letter case, with or
#: without whitespace after the brackets. Only the names above (and any
#: ``NM-`` name) are matched, so ordinary text such as a git conflict marker
#: is left alone.
_STEM_RE = re.compile(
    re.escape(STEM) + r"\s*(?:" + re.escape(END) + r")?(?:" + re.escape(UNIT)
    + r"|NM-[A-Z][A-Z0-9-]*)", re.IGNORECASE)


@dataclass(frozen=True)
class Delimiters:
    """The delimiters of one batch, all carrying the same nonce."""

    nonce: str

    def __post_init__(self):
        if not _NONCE.match(self.nonce or ""):
            raise ValueError("a delimiter nonce is 16 lowercase hex characters")

    def open(self, name: str, label: Optional[str] = None) -> str:
        """Opening delimiter of block ``name``, optionally labelled (e.g. ``u3``)."""
        _check_name(name)
        if label and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,40}", label):
            raise ValueError(f"bad delimiter label {label!r}")
        tag = f" {label}" if label else ""
        return f"{STEM}{name}{SEP}{self.nonce}{tag}{TAIL}"

    def close(self, name: str) -> str:
        """Closing delimiter of block ``name``."""
        _check_name(name)
        return f"{STEM}{END}{name}{SEP}{self.nonce}{TAIL}"

    def block_re(self, name: str) -> "re.Pattern[str]":
        """A pattern matching one whole ``name`` block of this batch; group 1
        is the block's content."""
        return re.compile(re.escape(self.open(name)) + r"(.*?)" + re.escape(self.close(name)),
                          re.DOTALL)


def _check_name(name: str) -> None:
    if name not in NAMES:
        raise ValueError(f"unknown delimiter block {name!r}")


def new() -> Delimiters:
    """Delimiters with a fresh random nonce, for one batch."""
    return Delimiters(secrets.token_hex(8))


def strip(text: str) -> str:
    """``text`` with every delimiter stem removed, so it cannot open or close a
    block once wrapped."""
    return _STEM_RE.sub("", text)


def has_stem(text: str) -> bool:
    """True when ``text`` holds any delimiter stem (any nonce, any case)."""
    return bool(_STEM_RE.search(text))
