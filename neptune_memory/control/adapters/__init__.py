# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Harness adapters: one module per harness, each exposing ``ADAPTER``.

Interface (see ``base.py``)::

    detect -> dict           plan(opts) -> dict        install(opts) -> dict
    uninstall(opts) -> dict    refresh(opts) -> dict     status -> dict
    doctor -> list[check rows]

Modules are imported lazily and independently, so a broken adapter shows up
as an error row in ``doctor`` instead of taking every harness down.

@module neptune_memory.control.adapters
"""

from __future__ import annotations

import importlib

#: Harness name → module (in display order).
MODULES = {
    "kiro-cli": "kiro_cli",
    "claude-code": "claude_code",
    "kirocrew": "kirocrew",
    "tmux": "tmux",
    "kiroom": "kiroom",
}

_CACHE: dict = {}
_ERRORS: dict = {}


def names() -> list:
    return list(MODULES)


def get(name: str):
    """The adapter for *name*; raises KeyError (unknown) or ImportError (broken)."""
    if name not in MODULES:
        raise KeyError(f"unknown harness {name!r} (one of {', '.join(MODULES)})")
    if name in _CACHE:
        return _CACHE[name]
    # A module that raised during import is dropped from sys.modules, so
    # without this every call would re-run its whole body. Report the cached
    # failure instead. It cannot outlive a fix: the CLI is a fresh process per
    # command and the daemon re-execs after an update.
    if name in _ERRORS:
        _raise_load_error(name, _ERRORS[name])
    try:
        mod = importlib.import_module(f"{__name__}.{MODULES[name]}")
        adapter = mod.ADAPTER
    except Exception as exc:  # noqa: BLE001 — reported, never fatal
        _ERRORS[name] = exc
        _raise_load_error(name, exc)
    _CACHE[name] = adapter
    return adapter


def _raise_load_error(name: str, exc: BaseException):
    raise ImportError(f"harness adapter {name} failed to load: {type(exc).__name__}: {exc}") from exc


def load_error(name: str):
    return _ERRORS.get(name)
