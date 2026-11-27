# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Cost: the Cost tab's extension point.

The showcase registers one source at start-up: the agent usage recorded in
this machine's telemetry (usage.py, registered in app.py). Without a
registered source, ``report`` answers ``available: false`` with a note, and
the tab is hidden.

A cost source is a function registered with :func:`register_provider`. It is
called as ``provider(window=..., scope_id=...)`` and returns a table:

    {
      "source":     "where the figures come from (shown on the page)",
      "as_of":      "ISO date-time the figures were read (optional)",
      "note":       "caveats to show with the table (optional)",
      "dimensions": [{"key": "scope", "label": "Scope"}, ...],
      "metrics":    [{"key": "usd", "label": "Cost", "unit": "USD"}, ...],
      "rows":       [{"dimensions": {"scope": "auth-api"},
                      "metrics": {"usd": 1.25}}, ...],
    }

The page draws whatever dimensions and metrics the source declares, so the
shape of future cost data does not need to be fixed here. ``window`` is one
of ``WINDOWS``; ``scope_id`` is a scope id or None for every scope.
"""

from __future__ import annotations

import logging
from typing import Callable

_log = logging.getLogger(__name__)

WINDOWS = ("today", "7d", "30d", "all")

UNAVAILABLE_NOTE = "Cost is not available in this build: no cost source is configured."

_provider: Callable[..., dict] | None = None


def register_provider(provider: Callable[..., dict] | None) -> None:
    """Set the cost source (None removes it)."""
    global _provider
    _provider = provider


def _check_table(table: dict) -> dict:
    """Keep only the documented keys, and only rows whose dimension and
    metric keys were declared, so a source cannot put arbitrary fields in
    front of the page."""
    if not isinstance(table, dict):
        raise ValueError("cost source did not return a table")
    dims = [d for d in table.get("dimensions") or []
            if isinstance(d, dict) and isinstance(d.get("key"), str)]
    mets = [m for m in table.get("metrics") or []
            if isinstance(m, dict) and isinstance(m.get("key"), str)]
    dkeys = {d["key"] for d in dims}
    mkeys = {m["key"] for m in mets}
    rows = []
    for r in table.get("rows") or []:
        if not isinstance(r, dict):
            continue
        rd = {k: v for k, v in (r.get("dimensions") or {}).items() if k in dkeys}
        rm = {k: v for k, v in (r.get("metrics") or {}).items()
              if k in mkeys and (v is None or isinstance(v, (int, float)))}
        rows.append({"dimensions": rd, "metrics": rm})
    return {
        "source": str(table.get("source") or ""),
        "as_of": table.get("as_of"),
        "note": str(table.get("note") or ""),
        "dimensions": [{"key": d["key"], "label": str(d.get("label") or d["key"])}
                       for d in dims],
        "metrics": [{"key": m["key"], "label": str(m.get("label") or m["key"]),
                     "unit": str(m.get("unit") or "")} for m in mets],
        "rows": rows,
    }


def report(window: str = "all", scope_id: str | None = None) -> dict:
    """The cost table for the page, or ``available: false`` when there is no
    source or the source failed."""
    if window not in WINDOWS:
        window = "all"
    base = {"window": window, "scope_id": scope_id}
    if _provider is None:
        return {**base, "available": False, "note": UNAVAILABLE_NOTE,
                "dimensions": [], "metrics": [], "rows": []}
    try:
        table = _check_table(_provider(window=window, scope_id=scope_id))
    except Exception as exc:  # noqa: BLE001 — a failing source must not break the page
        _log.exception("cost source failed")
        return {**base, "available": False,
                "note": f"The cost source failed ({type(exc).__name__}).",
                "dimensions": [], "metrics": [], "rows": []}
    return {**base, "available": True, **table}
