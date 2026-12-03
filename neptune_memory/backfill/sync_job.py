# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The daily sync job of a Backfill v2 project (design R43).

"Enable scheduled sync for a project" (``sops/backfill-v2/enable-sync.sop.md``)
makes one KiroCrew command job per v2 project, ``nm-<project_key>-sync``. It
runs no assistant: KiroCrew runs :data:`COMMAND` daily at :data:`CRON_EXPR`
UTC (plus KiroCrew's own jitter, up to an hour) with a ``timeout`` of
:data:`TIMEOUT` seconds: ``step`` waits up to the server's decomposition
await (600 s) after its own reads, so the job keeps 1200 s past it and
stays within KiroCrew's 0..3600. ``step --scheduled`` exits only 0, 1 or 2 and tells
the owner when the run needs a person (``step.scheduled_result``), so a down
worker, an expired sign-in or an expired go-ahead never auto-pauses the job
(except a sign-in that fails on the pin lookup of a project with no local
selection: no scope is known, so its exit 4 stands).
The job keeps KiroCrew's default pause after five failed runs (it passes no
``auto_pause_after_failures``): what still fails is a real error or a
refusal a person must fix.

This module holds that spec, which the SOP and its lint copy, and reads
KiroCrew's job store (``<KIROCREW_HOME>/crons.json``, read-only) for
``status --sync-job`` and the ``sync-not-armed`` / ``legacy-run-on-v2-pin``
lines of ``status --diagnose``. KiroCrew's own tools list only the calling
chat's jobs, so a job made in another chat is found here, never by
``cron_list``. KiroCrew's ``cron_update`` takes no ``command`` and no
``enabled``: the SOP updates an existing job's agent and timeout in place and
leaves its schedule (the owner may have changed it), a job with another
command is removed and made again, and a paused job is resumed in the
Schedule view.

@module neptune_memory.backfill.sync_job
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Mapping, Optional

#: The job's name, schedule, command and limits (the SOP's ``cron_add``).
NAME = "nm-{key}-sync"
CRON_EXPR = "0 3 * * *"
TIMEZONE = "UTC"
COMMAND = "~/.local/bin/neptune-memory-backfill step --project {key} --scheduled"
AGENT = "NeptuneMemory"
TIMEOUT = 1800
#: The tv8 daily job a moved project may still carry (``diagnose`` names it).
#: It is an agent job (no command); the v2 job of a project whose key ends in
#: ``-daily`` has the same name but is a command job (:func:`find`).
LEGACY_NAME = "nm-{key}-daily-sync"
_LEGACY_SUFFIX = "-daily"

#: KiroCrew's job store under its home (``kiro_crew.cron_service.store``).
STORE_FILE = "crons.json"
#: Larger than any real store; a bigger file is not read.
_MAX_BYTES = 8 * 1024 * 1024


def spec(key: str) -> dict:
    """The job's fields for project ``key``."""
    return {"name": NAME.format(key=key), "cron_expr": CRON_EXPR, "timezone": TIMEZONE,
            "command": COMMAND.format(key=key), "agent": AGENT, "timeout": TIMEOUT}


def _home(environ: Optional[Mapping[str, str]] = None) -> str:
    """``HOME`` from ``environ`` (default ``os.environ``), else the process's
    home. The one HOME every helper here resolves, so the store path and a
    job command's expanded ``~`` never come from two different homes."""
    env = os.environ if environ is None else environ
    return (env.get("HOME") or "").strip() or os.path.expanduser("~")


def kirocrew_home(environ: Optional[Mapping[str, str]] = None) -> Path:
    """``$KIROCREW_HOME``, else ``<HOME>/.kiro/crew`` with :func:`_home`'s HOME."""
    env = os.environ if environ is None else environ
    root = (env.get("KIROCREW_HOME") or "").strip()
    return Path(root) if root else Path(_home(environ)) / ".kiro" / "crew"


def jobs(environ: Optional[Mapping[str, str]] = None) -> Optional[list]:
    """KiroCrew's jobs on this computer, or None when that cannot be told.

    None: no KiroCrew home (not a KiroCrew computer), or a store that is a
    link, too large, or not in the shape KiroCrew 0.13.1.2 writes
    (``cron_service.store.decode_store``: an object holding a ``jobs`` list
    and an integer ``version``; each job an object with a string ``id`` and
    ``name``). A store in another shape is "cannot be told", never "no job":
    on "no job" the enable-sync SOP makes a second one. ``[]``: a KiroCrew
    home with no store yet. Never raises.
    """
    home = kirocrew_home(environ)
    if not home.is_dir():
        return None
    path = home / STORE_FILE
    try:
        if path.is_symlink():
            return None
        if not path.exists():
            return []
        if path.stat().st_size > _MAX_BYTES:
            return None
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), list):
        return None
    version = doc.get("version")
    if version is not None and (not isinstance(version, int) or isinstance(version, bool)):
        return None
    rows = doc["jobs"]
    if not all(isinstance(r, dict) and isinstance(r.get("id"), str)
               and isinstance(r.get("name"), str) for r in rows):
        return None
    return rows


#: The fields this reader uses on a matched job, and the types it knows.
_ROW_TYPES = (("enabled", bool), ("user_paused", bool), ("auto_paused", bool),
              ("command", (str, type(None))))


def _row_ok(row: dict) -> bool:
    """``row``'s fields this reader uses have the types KiroCrew writes."""
    return all(k not in row or isinstance(row[k], t) for k, t in _ROW_TYPES)


def enabled(row: dict) -> bool:
    """Whether KiroCrew runs ``row``: neither user-paused nor auto-paused,
    with the stored ``enabled`` standing in for ``user_paused`` only when
    that is absent (a store from before it). The same rule as KiroCrew
    0.13.1.2's ``cron_service.store._record_is_enabled`` and
    ``_record_user_paused``, which rebuild ``enabled`` on every load."""
    user_paused = bool(row.get("user_paused", not row.get("enabled", True)))
    return not user_paused and not row.get("auto_paused", False)


def _is_command_job(row: dict) -> bool:
    return bool(str(row.get("command") or "").strip())


def find(key: str, environ: Optional[Mapping[str, str]] = None, *,
         name: str = NAME) -> Optional[list]:
    """The jobs named ``name`` (default :data:`NAME`) for ``key``, or None when
    the store cannot be read (:func:`jobs`) or a matched job's fields have
    types this reader does not know.

    The v2 and tv8 names overlap: ``nm-foo-daily-sync`` is both project
    ``foo-daily``'s v2 job and project ``foo``'s tv8 job. A tv8 job is an
    agent job (no command), so :data:`LEGACY_NAME` matches agent jobs only,
    and for a key ending in ``-daily`` :data:`NAME` matches command jobs only.
    """
    rows = jobs(environ)
    if rows is None:
        return None
    want = name.format(key=key)
    found = [r for r in rows if r["name"] == want]
    if not all(_row_ok(r) for r in found):
        return None
    if name == LEGACY_NAME:
        return [r for r in found if not _is_command_job(r)]
    if name == NAME and key.endswith(_LEGACY_SUFFIX):
        return [r for r in found if _is_command_job(r)]
    return found


def runs_spec(key: str, row: dict, environ: Optional[Mapping[str, str]] = None) -> bool:
    """True when ``row``'s command is :data:`COMMAND` for ``key``, with ``~``
    or its expansion. KiroCrew's ``cron_update`` cannot change a command, so
    a job with any other command must be removed and made again."""
    want = COMMAND.format(key=key)
    home = _home(environ)
    got = str(row.get("command") or "").strip()
    return got in (want, want.replace("~", home, 1))


def armed(key: str, environ: Optional[Mapping[str, str]] = None) -> Optional[bool]:
    """True when an enabled ``nm-<key>-sync`` job runs :data:`COMMAND`;
    False when none does; None when it cannot be told."""
    found = find(key, environ)
    if found is None:
        return None
    return any(enabled(r) and runs_spec(key, r, environ) for r in found)


def legacy_enabled(key: str, environ: Optional[Mapping[str, str]] = None) -> Optional[bool]:
    """True when this computer still runs the tv8 ``nm-<key>-daily-sync``
    agent job; None when it cannot be told."""
    found = find(key, environ, name=LEGACY_NAME)
    if found is None:
        return None
    return any(enabled(r) for r in found)


def job_line(key: str, environ: Optional[Mapping[str, str]] = None) -> str:
    """``status --sync-job``'s one line, for the enable-sync SOP:

    * ``sync_job=none``: no such job on this computer;
    * ``sync_job=unknown``: KiroCrew's store cannot be read, or is in a
      shape this reader does not know (:func:`jobs`, :func:`find`);
    * ``sync_job=<id> enabled=<true|false> command=<ok|other>``: the newest
      such job (by ``created_ts``), whether it is switched on (:func:`enabled`;
      KiroCrew pauses
      a job after five failed runs, and ``cron_update`` cannot switch it back
      on), and whether it runs :data:`COMMAND`.
    """
    found = find(key, environ)
    if found is None:
        return "sync_job=unknown"
    rows = [r for r in found if r["id"]]
    if not rows:
        return "sync_job=none"
    newest = max(enumerate(rows), key=lambda ir: (_ts(ir[1].get("created_ts")), ir[0]))[1]
    on = "true" if enabled(newest) else "false"
    ok = "ok" if runs_spec(key, newest, environ) else "other"
    return f"sync_job={newest['id']} enabled={on} command={ok}"


def _ts(value) -> float:
    """A ``created_ts`` as a number (KiroCrew writes epoch seconds); 0 when absent."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0
