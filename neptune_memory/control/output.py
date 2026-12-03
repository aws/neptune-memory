# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Output helpers shared by every command: check rows, glyphs, ``--json``.

Every read command prints human text by default and ``{"schema": 1, ...}``
with ``--json``. Check rows use one shape everywhere — the same shape
``nmcore.doctor`` and ``preflight.run`` return (``name``/``ok``/``detail``)
plus ``section``/``status``/``remedy`` — so one renderer shows all three.

@module neptune_memory.control.output
"""

from __future__ import annotations

import json
import os
import sys

JSON_SCHEMA = 1

OK, WARN, ERROR, SKIP = "ok", "warn", "error", "skip"
_GLYPHS = {OK: "✓", WARN: "!", ERROR: "✗", SKIP: "-"}
_ASCII = {OK: "[ok]", WARN: "[!!]", ERROR: "[XX]", SKIP: "[--]"}
_COLORS = {OK: "32", WARN: "33", ERROR: "31", SKIP: "90"}


def check(name: str, status: str, detail: str = "", remedy: str = "", section: str = "", **extra) -> dict:
    """One check row."""
    row = {"name": name, "section": section, "status": status, "ok": status in (OK, SKIP),
           "detail": detail, "remedy": remedy}
    row.update(extra)
    return row


def _tty(stream) -> bool:
    try:
        return stream.isatty()
    except (AttributeError, ValueError):
        return False


def attended() -> bool:
    """Is a person at a terminal (stdin and stdout are TTYs)?

    Standing consent — anything recorded that later lets unattended
    automation act (accepting a checkout, a confirmed symlinked config, the
    unattended-update consent) — needs this; ``--yes`` without a terminal
    acts for that run only."""
    return _tty(sys.stdin) and _tty(sys.stdout)


def glyph(status: str, stream=None) -> str:
    stream = stream or sys.stdout
    if os.environ.get("NO_COLOR") is not None or not _tty(stream):
        return _ASCII.get(status, "[??]") if os.environ.get("NEPTUNE_MEMORY_ASCII") else _GLYPHS.get(status, "?")
    return f"\033[{_COLORS.get(status, '0')}m{_GLYPHS.get(status, '?')}\033[0m"


def render_checks(rows: list, *, stream=None, verbose: bool = False) -> None:
    """Sectioned human rendering of check rows."""
    stream = stream or sys.stdout
    section = None
    for row in rows:
        if row.get("status") == SKIP and not verbose:
            continue  # its section header is printed by the first row shown (no empty headers)
        sec = row.get("section") or ""
        if sec != section:
            section = sec
            if sec:
                stream.write(f"\n{sec}\n")
        line = f"  {glyph(row.get('status', ''), stream)} {row.get('name', '')}"
        if row.get("detail"):
            line += f" — {row['detail']}"
        stream.write(line + "\n")
        if row.get("remedy") and row.get("status") in (WARN, ERROR):
            stream.write(f"      → {row['remedy']}\n")


def summary_counts(rows: list) -> dict:
    counts = {OK: 0, WARN: 0, ERROR: 0, SKIP: 0}
    for r in rows:
        counts[r.get("status", OK)] = counts.get(r.get("status", OK), 0) + 1
    return counts


def emit_json(payload: dict, stream=None) -> None:
    stream = stream or sys.stdout
    doc = {"schema": JSON_SCHEMA}
    doc.update(payload)
    stream.write(json.dumps(doc, indent=2, default=str) + "\n")


def ask(question: str, *, stream=None) -> str:
    """Prompt on *stream* and read one answer line from stdin.

    The default is ``input`` on stdout. Under ``--json``, callers pass
    ``sys.stderr`` so the prompt never lands in the JSON on stdout. Raises
    EOFError at the end of input, like ``input``.
    """
    if stream is None or stream is sys.stdout:
        return input(question)
    stream.write(question)
    stream.flush()
    line = sys.stdin.readline()
    if not line:
        raise EOFError
    return line.rstrip("\n")


def error(msg: str, remedy: str = "") -> None:
    """Uniform CLI error: what failed · why · how to fix (stderr)."""
    sys.stderr.write(f"neptune-memory: {msg}\n")
    if remedy:
        sys.stderr.write(f"  → {remedy}\n")
