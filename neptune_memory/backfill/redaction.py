# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Redaction of v2 harvested text: refuse to write rather than write unscanned
(design R38).

Harvested text (commit messages, review comments, Slack threads) comes from
people who did not choose to put it in the memory graph, so it gets the
strict path: :func:`redact_harvested` raises :class:`RedactionUnavailable`
when the detect-secrets scanner is missing or cannot evaluate a pattern, and
the caller writes nothing. Every other caller of ``graph._redact_secrets``
keeps its pass-through behaviour; a separate v2-only
redactor was rejected, so this module adds no patterns of its own:
it runs the shared graph redactor in fail-closed mode and then the worker-log
redactor (``neptune_memory.redact``), which also knows named AWS secrets,
Bearer values, PEM blocks and cookie-jar lines.

Redact first, then cut (the rule ``verdict._redact`` follows): both
redactors match only complete secrets, so a cut through a token would leave a
fragment no pattern recognises.

@module neptune_memory.backfill.redaction
"""

from __future__ import annotations

from typing import Optional

#: Owner lines (each passes ``owner_text_ok``; asserted by test_bf2_redaction).
#: The first sentence is the design's R38 wording.
SCANNER_MISSING = ("The secret scanner is not installed on this computer, so nothing "
                   "from this source was saved. Reinstall NeptuneMemory, then retry.")
SCANNER_FAILED = ("The secret scanner on this computer could not check this text, so "
                  "nothing from this source was saved. Reinstall NeptuneMemory, then retry.")


class RedactionUnavailable(Exception):
    """Harvested text could not be scanned; nothing may be written.

    ``owner_line`` is the plain sentence to show the owner. The backfill CLI
    turns this into exit 3 ("needs a person"): a person has to install or
    repair the scanner before the source can continue.
    """

    def __init__(self, owner_line: str):
        super().__init__(owner_line)
        self.owner_line = owner_line


def redact_harvested(text: str, *, limit: Optional[int] = None) -> str:
    """Redact v2 harvested text, or refuse.

    @param text The harvested text
    @param limit Keep at most this many characters, cut AFTER redaction
    @returns The redacted (and possibly cut) text
    @raises RedactionUnavailable when the scanner is missing or fails; the
        caller must not write any of this source's text
    """
    from neptune_memory.graph import ScannerUnavailable, _redact_secrets
    from neptune_memory.redact import redact_text

    try:
        clean, _ = _redact_secrets(text, fail_closed=True)
    except ScannerUnavailable as exc:
        raise RedactionUnavailable(
            SCANNER_MISSING if exc.missing else SCANNER_FAILED) from exc
    clean = redact_text(clean)
    return clean if limit is None else clean[:limit]
