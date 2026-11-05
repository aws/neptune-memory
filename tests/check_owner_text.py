#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fail while any owner text is still a placeholder.

Some public files need verbatim text that only the project owner can supply
(the inbound contribution statement, the organisation-default security policy
and code of conduct, the licence, how maintainership is granted). Until it is
supplied the file holds a ``<<OWNER-TEXT-REQUIRED:name>>`` placeholder. This
script finds them so the export refuses a tree that still has one.

Usage::

    python tests/check_owner_text.py [PATH ...]

With no PATH the default owner-text files are checked. A directory PATH is
walked recursively.

Exit codes: 0 no placeholder, 1 a placeholder was found (one
``file:line: name`` line each on stdout), 2 a target is missing, a file is
not valid UTF-8, or there is nothing to check, so the check can never pass
vacuously. An undecodable file fails closed rather than being skipped: owner
text lives in text files, and a skipped file could hide a placeholder.

A placeholder is matched loosely so that a mangled one is still caught: in
any case, after invisible characters (format characters such as ZWSP, and
every other Unicode default-ignorable code point) are dropped, across line
breaks, and with any name.
Any other ``OWNER-TEXT-REQUIRED`` left in a file is reported as
``<malformed>``.
"""

import re
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# The files that hold owner text. Each one must exist.
DEFAULT_TARGETS = (
    "SECURITY.md",
    "CODE_OF_CONDUCT.md",
    ".github/pull_request_template.md",
    "integrations/kirocrew/app.json",
    "CONTRIBUTING.md",
)

# The marker in any case, with whitespace (including a line break) allowed
# around its hyphens.
_TOKEN = r"owner\s*-\s*text\s*-\s*required"
TOKEN_RE = re.compile(_TOKEN, re.IGNORECASE)
# A whole placeholder: spaces or line breaks around the colon, any name
# (dotted, empty or wrapped). Wider than the repository identity scan on
# purpose: this check gates the export.
PLACEHOLDER_RE = re.compile(r"<<\s*" + _TOKEN + r"\s*:\s*([^<>]*?)\s*>>",
                            re.IGNORECASE | re.DOTALL)

# Default_Ignorable_Code_Point ranges (Unicode 15.1 DerivedCoreProperties),
# inclusive. A copy of edition/oss_gate/fold.py's table, which is checked
# against the UCD file: this script ships in the public tree and cannot import
# edition/. edition/oss_gate/test/test_fold_table.py pins the two equal.
# Many of these are not format (Cf) characters: variation selectors, the
# combining grapheme joiner, Hangul fillers, and unassigned code points such
# as U+2065 and the U+E0080 tag block, any of which would otherwise split a
# marker invisibly.
_DEFAULT_IGNORABLE = (
    (0x00AD, 0x00AD),
    (0x034F, 0x034F),
    (0x061C, 0x061C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x206F),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)
_IGNORABLE = frozenset(cp for lo, hi in _DEFAULT_IGNORABLE for cp in range(lo, hi + 1))


def _fold(text):
    """``text`` without invisible characters. Line breaks are kept, so line
    numbers do not move."""
    return "".join(c for c in text
                   if unicodedata.category(c) != "Cf" and ord(c) not in _IGNORABLE)


def _printable(name):
    return "".join(c if c.isprintable() else f"\\u{ord(c):04x}" for c in name)


def placeholders(text):
    """``(line_number, name)`` for each placeholder in ``text``.

    A marker outside a well-formed placeholder is reported as ``<malformed>``.
    """
    text = _fold(text)
    found, spans = [], []
    for m in PLACEHOLDER_RE.finditer(text):
        name = re.sub(r"\s+", "", m.group(1))
        found.append((m.start(), _printable(name) or "<unnamed>"))
        spans.append((m.start(), m.end()))
    for m in TOKEN_RE.finditer(text):
        if not any(a <= m.start() < b for a, b in spans):
            found.append((m.start(), "<malformed>"))
    return [(text.count("\n", 0, pos) + 1, name) for pos, name in sorted(found)]


def _files(target):
    if target.is_dir():
        return sorted(p for p in target.rglob("*") if p.is_file())
    return [target]


def main(argv):
    targets = [Path(a) for a in argv] or [ROOT / t for t in DEFAULT_TARGETS]
    files = []
    for target in targets:
        if not target.exists():
            print(f"check_owner_text: {target}: no such file or directory", file=sys.stderr)
            return 2
        files += _files(target)
    if not files:
        print("check_owner_text: nothing to check", file=sys.stderr)
        return 2
    found = undecodable = 0
    for path in files:
        try:
            text = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError as exc:
            # Fail closed: a skipped file could still hold a placeholder.
            print(f"check_owner_text: {path}: not valid UTF-8 (byte {exc.start})",
                  file=sys.stderr)
            undecodable += 1
            continue
        for line, name in placeholders(text):
            print(f"{path}:{line}: {name}")
            found += 1
    if undecodable:
        return 2
    if found:
        print(f"check_owner_text: {found} owner text placeholder(s) left", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
