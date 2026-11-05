# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Load ``nmcore`` fresh once per in-gateway app load.

Why this module exists: KiroCrew reloads an app without a gateway restart —
on enable, on a reinstall (hook signature changed) and on a trust grant — by
tearing the old generation down and calling ``unload_app_modules``, which
drops every ``sys.modules`` key under ``_kirocrew_app_<name>.*``. Our backend
modules live there, but ``nmcore`` is imported as a plain TOP-LEVEL package
(``sys.path`` + ``import nmcore``), so it survives the cleanup and every
reload silently re-binds the previous generation's code. That is why a
purge-and-reinstall, or a Re-wire after an upgrade, used to need a restart.

This module sits inside the app namespace, so KiroCrew evicts it on each
teardown and the next load runs this body exactly once. ``hooks.py`` and
``routes.py`` both import ``nmcore``/``wiring`` from here, so one load
generation shares one fresh copy instead of each re-reading the cache.

Outside the gateway (tests, ``python3 backend/hooks.py unwire``) there is no
stale generation to clear, and evicting a copy a test already holds would
split it from the one under test — so the purge only runs in-gateway.

@module backend._nm
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent

#: KiroCrew's synthetic package prefix for app modules (module_loader.py).
_GATEWAY_NAMESPACE_PREFIX = "_kirocrew_app_"


def _in_gateway() -> bool:
    return __name__.startswith(_GATEWAY_NAMESPACE_PREFIX)


def _purge_cached_nmcore() -> list[str]:
    """Drop every cached ``nmcore`` / ``nmcore.*`` module.

    All of them, not only copies under ``APP_ROOT``: a copy imported from an
    earlier install path is exactly as stale, and no other code in the gateway
    owns a package named ``nmcore``.

    @returns The evicted module names (for tests and debugging)
    """
    # list(): another thread may import while we scan, and iterating the live
    # dict would raise "dictionary changed size during iteration".
    evicted = [k for k in list(sys.modules) if k == "nmcore" or k.startswith("nmcore.")]
    for key in evicted:
        sys.modules.pop(key, None)
    return evicted


def _ensure_app_root_first() -> None:
    root = str(APP_ROOT)
    if sys.path and sys.path[0] == root:
        return
    # Remove older entries so a stale root earlier on the path cannot shadow it.
    sys.path[:] = [p for p in sys.path if p != root]
    sys.path.insert(0, root)


def _admin_job_running() -> bool:
    """True while the previous generation's Maintenance job is running.

    Purging then would hand that job's deferred imports the NEW generation's
    submodules while it still holds the old ones, and a second Update could
    start against the same checkout (the job slot lives in the old module).
    """
    admin = sys.modules.get("nmcore.admin")
    try:
        return bool(admin is not None and admin.running())
    except Exception:  # noqa: BLE001
        return False


_ensure_app_root_first()
#: Set when the purge was deferred because a Maintenance job was running:
#: this load reuses the previous generation, and the next reload (KiroCrew's
#: reconciler re-checks every tick) picks up the new code.
DEFERRED = _in_gateway() and _admin_job_running()
EVICTED: list[str] = _purge_cached_nmcore() if _in_gateway() and not DEFERRED else []
importlib.invalidate_caches()

nmcore = importlib.import_module("nmcore")
wiring = importlib.import_module("nmcore.wiring")
#: Edition app extensions (edition hooks v4, E6), same load generation.
extensions = importlib.import_module("nmcore.extensions")

if DEFERRED:
    nmcore.log("app load: Maintenance job running; reusing the loaded nmcore "
               "until it finishes")

__all__ = ["APP_ROOT", "DEFERRED", "EVICTED", "extensions", "nmcore", "wiring"]
