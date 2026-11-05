# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Install inventory: everything this app wrote outside its own directory.

Nothing in KiroCrew records that. ``deregister_app`` removes exactly four
bridge-created things — app-prefixed agent symlinks, skill links,
``app-crons.json`` and ``{app}:``-prefixed crew ``mcp.json`` entries — and
explicitly does not remove the app directory. There is no ownership field on a
``ScriptHook``, on a per-agent ``mcpServers`` entry, or on ``resources[]``. So the
app owns its inventory, and every ``remove_*`` reads from here rather than
re-deriving what it thinks it must have written.

Five planes, closed:

``disk``      hooks.json entry ids, every per-agent config touched, the
              ``resources[]`` steering string, files created
``graph``     project scope id, registry node ids, procedure version
``s3``        prefixes under the graph's own bucket
``kirocrew``  cron names, MCP entry names, agent and skill names
``host``      systemd ``--user`` units, crontab lines

**The ledger is not trusted.** ``uninstall_app(name, *, keep_data=True)`` leaves
``data/`` and ``data/kv`` in place, so after a reinstall a record describing the
host is a record of a host that no longer exists. Two guards:

* every effect carries the **install epoch** it was recorded under —
  ``installed.json``'s ``installedAt`` plus the project scope id — so a record
  from a previous install is visibly not this install's;
* :func:`verify` re-observes each effect against reality. An inventory is
  trusted only when its effects agree with observation — none stale, none
  unknown.

``verify`` takes an injectable prober so it needs neither the network nor graph
access to run; a plane this process cannot see degrades to ``observed:
"unknown"`` rather than to a guess in either direction.

@module nmcore.ledger
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import threading
from pathlib import Path

from . import (
    APP_NAME,
    data_dir,
    kirocrew_config_dir,
    line_error,
    log,
    now_iso,
    read_json_checked,
    validate_project_key,
    write_json,
)

# ============================================================================
# Closed sets and validation
# ============================================================================

LEDGER_VERSION = 1

_LEDGER_SUBDIR = "ledger"

PLANES = ("disk", "graph", "s3", "kirocrew", "host")

#: Effect kinds per plane. Closed, because the kind selects both the removal
#: verb at teardown and the observation at verify time — an unrecognized kind is
#: an effect nobody will ever undo or check.
EFFECT_KINDS: dict[str, tuple[str, ...]] = {
    "disk": ("hook", "agent-config", "steering-resource", "file"),
    "graph": ("scope", "registry-node", "procedure-version"),
    "s3": ("prefix",),
    "kirocrew": ("cron", "mcp-entry", "agent", "skill"),
    "host": ("systemd-unit", "crontab-line"),
}

#: Per-kind id shapes. ``fullmatch`` is used throughout — see the note in
#: ``nmcore.line_error`` on why ``$`` alone is not enough.
_ID_RE: dict[str, re.Pattern] = {
    "hook": re.compile(r"^[A-Za-z0-9._-]{4,64}$"),
    "agent-config": re.compile(r"^/[A-Za-z0-9._/-]{2,255}$"),
    "file": re.compile(r"^/[A-Za-z0-9._/-]{2,255}$"),
    "steering-resource": re.compile(r"^file:///[A-Za-z0-9._/*-]{2,255}$"),
    "scope": re.compile(r"^(scope/)?S-[A-Za-z0-9_-]{4,64}$"),
    "registry-node": re.compile(r"^[A-Za-z0-9][A-Za-z0-9:/._#-]{3,255}$"),
    "procedure-version": re.compile(r"^PR-[A-Za-z0-9]{4,32}(/v/[0-9]{1,6})?$"),
    "prefix": re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,254}$"),
    # The platform namespaces a manifest cron to ``<app>/<name>``, so the bare
    # name is never what registration produces. Refusing the slash made every
    # cron effect verify as absent — a permanently distrusted inventory.
    "cron": re.compile(r"^[a-z][a-z0-9-]{1,64}(/[a-z][a-z0-9-]{1,64})?$"),
    "mcp-entry": re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._-]{0,64}$"),
    "agent": re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,64}$"),
    "skill": re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,64}$"),
    "systemd-unit": re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._-]{0,64}\.(service|timer)$"),
    # A whole crontab line: spaces, ``*``, redirections. Bounded and single-line
    # by ``line_error`` rather than by shape.
    "crontab-line": re.compile(r"^[^\n\r]{8,512}$"),
}

#: ``installedAt`` is an id component, so it must not carry the epoch separator.
_INSTALLED_AT_RE = re.compile(r"^[0-9TZ:.+-]{8,40}$")

MAX_ID_CHARS = 512
MAX_DETAIL_CHARS = 512
MAX_EFFECTS_PER_PLANE = 500
MAX_PER_CALL = 50

_OBSERVATIONS = ("present", "absent", "unknown")

#: In-process half of the write guard: serializes threads inside one gateway.
_LOCK = threading.Lock()


@contextlib.contextmanager
def _file_lock(path: Path):
    """Cross-process half of the write guard.

    This module is imported by the long-lived gateway backend AND by
    subprocess entrypoints, so a ``threading.Lock`` alone lets two processes
    interleave the read-merge-write and drop each other's effects — teardown
    then "succeeds" while skipping effects it never learned about, the exact
    inventory-becomes-a-lie failure the module docstring warns against.

    The lock lives on a sibling ``.lock`` file, not the ledger itself, because
    :func:`write_json` replaces the ledger's inode on every write and a lock
    on a replaced inode guards nothing.
    """
    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def ledger_path(project_key: str) -> Path:
    """Path to one project's install inventory.

    @raises ValueError when *project_key* is not a valid slug
    """
    reason = validate_project_key(project_key)
    if reason:
        raise ValueError(reason)
    return data_dir() / _LEDGER_SUBDIR / f"{project_key}.json"


def project_keys() -> list:
    """Every project with an install inventory on disk, sorted.

    Not the same set as ``bootstrap.project_keys()``: recording an inventory
    needs no interview state and no phase, so a project that only ever wrote a
    ledger owns a scope the interview store never mentions, and a scope-ownership
    check built on half the projects refuses nothing.

    Stems are re-validated rather than trusted, like the interview store's: a
    file dropped into the directory by hand must not become a project key
    nothing else would accept.
    """
    try:
        entries = sorted((data_dir() / _LEDGER_SUBDIR).glob("*.json"))
    except OSError:
        return []
    return [p.stem for p in entries if not validate_project_key(p.stem)]


def _blank(project_key: str) -> dict:
    return {
        "version": LEDGER_VERSION,
        "project_key": project_key,
        "epoch": "",
        "updated_at": now_iso(),
        "planes": {plane: [] for plane in PLANES},
    }


def _normalize(raw: dict, project_key: str) -> dict:
    """Project a stored inventory onto the schema, dropping anything malformed."""
    doc = _blank(project_key)
    stored = raw.get("epoch")
    if isinstance(stored, str) and not line_error("epoch", stored, MAX_ID_CHARS):
        doc["epoch"] = stored
    if isinstance(raw.get("updated_at"), str):
        doc["updated_at"] = raw["updated_at"][:64]
    planes = raw.get("planes")
    if not isinstance(planes, dict):
        return doc
    for plane in PLANES:
        seen: set[tuple[str, str]] = set()
        for item in planes.get(plane) or []:
            if not isinstance(item, dict) or len(doc["planes"][plane]) >= MAX_EFFECTS_PER_PLANE:
                continue
            entry = _normalize_effect(plane, item)
            if entry is None:
                continue
            ident = (entry["kind"], entry["id"])
            # One effect per (kind, id) per plane; the first wins, like every
            # other identity in this app's ledgers.
            if ident in seen:
                continue
            seen.add(ident)
            doc["planes"][plane].append(entry)
    return doc


def _normalize_effect(plane: str, item: dict) -> dict | None:
    kind = item.get("kind")
    if kind not in EFFECT_KINDS[plane]:
        return None
    effect_id = item.get("id")
    if not isinstance(effect_id, str) or _effect_id_error(kind, effect_id):
        return None
    detail = item.get("detail")
    if not isinstance(detail, str) or line_error("detail", detail, MAX_DETAIL_CHARS):
        detail = ""
    return {
        "kind": kind,
        "id": effect_id,
        "detail": detail,
        "epoch": str(item.get("epoch") or "")[:MAX_ID_CHARS],
        "recorded_at": str(item.get("recorded_at") or "")[:64],
    }


def _effect_id_error(kind: str, effect_id: object) -> str:
    """Validate one effect id against its kind.

    @returns "" when acceptable, else a human-readable reason
    """
    err = line_error("id", effect_id, MAX_ID_CHARS)
    if err:
        return err
    text = str(effect_id)
    if not _ID_RE[kind].fullmatch(text):
        return f"id is not a valid {kind}"
    # Path-shaped ids reach ``os.path`` and, at teardown, a removal. A ``..``
    # segment in one of those is how an inventory entry becomes a delete
    # somewhere the app never wrote.
    if kind in ("agent-config", "file", "prefix", "steering-resource") and ".." in text.split("/"):
        return 'id must not contain ".." segments'
    return ""


# ============================================================================
# Install epoch
# ============================================================================


def _installed_at() -> str:
    """``installedAt`` from the app's own ``installed.json``.

    The gateway writes that file beside the data dir and rewrites it on every
    install — which is the one observable difference between "this ledger is
    mine" and "this ledger belongs to the install whose data dir I inherited".
    """
    doc, _usable = read_json_checked(data_dir().parent / "installed.json")
    val = doc.get("installedAt")
    if isinstance(val, str) and _INSTALLED_AT_RE.fullmatch(val):
        return val
    return ""


def _scope_of(doc: dict) -> str:
    """The project scope id recorded on the graph plane, normalized.

    Both spellings appear in practice (``S-0000f00a`` in the graph,
    ``scope/S-0000f00a`` in this app's bindings). Normalizing here keeps one
    scope from producing two epochs.
    """
    for effect in doc["planes"]["graph"]:
        if effect["kind"] == "scope":
            return effect["id"].split("/", 1)[-1]
    return ""


def _epoch_of(doc: dict) -> str:
    """The current install epoch for a ledger, or "" when it cannot be known."""
    installed_at = _installed_at()
    scope = _scope_of(doc)
    return f"{installed_at}|{scope}" if installed_at and scope else ""


def epoch(project_key: str) -> str:
    """The current install epoch for a project.

    ``""`` means it cannot be established yet — no ``installed.json``, or no
    project scope recorded. Callers must read that as "cannot be trusted", never
    as "matches": :func:`inventory` reports such a ledger stale for exactly that
    reason.
    """
    if validate_project_key(project_key):
        return ""
    raw, usable = read_json_checked(ledger_path(project_key))
    return _epoch_of(_normalize(raw, project_key) if usable else _blank(project_key))


# ============================================================================
# Record
# ============================================================================


def record(project_key: str, plane: str, effects: object) -> dict:
    """Record effects on one plane. Idempotent per ``(kind, id)``.

    Refuses when the ledger exists and will not parse: an inventory silently
    replaced by an empty one is worse than no inventory at all, because teardown
    then reports success having removed nothing.

    @returns ``{ok, recorded, rejected:[{id, reason}], changed, epoch}``
    """
    reason = validate_project_key(project_key)
    if reason:
        return {"ok": False, "error": reason}
    if plane not in PLANES:
        return {"ok": False, "error": f"plane must be one of {', '.join(PLANES)}"}
    if not isinstance(effects, list):
        return {"ok": False, "error": "effects must be a list"}
    if len(effects) > MAX_PER_CALL:
        return {"ok": False, "error": f"at most {MAX_PER_CALL} effects per call"}

    with _LOCK:
        path = ledger_path(project_key)
        with _file_lock(path):
            return _record_locked(path, project_key, plane, effects)


def _record_locked(path: Path, project_key: str, plane: str, effects: list) -> dict:
    """The read-merge-write, entered only under both halves of the guard."""
    raw, usable = read_json_checked(path)
    if not usable:
        log(f"ledger: refused a write for {project_key} — {path} will not parse")
        return {
            "ok": False,
            "error": (
                f"the install ledger at {path} exists but could not be parsed; "
                "refusing to overwrite it"
            ),
        }
    doc = _normalize(raw, project_key)
    rows = doc["planes"][plane]
    known = {(e["kind"], e["id"]) for e in rows}

    recorded = 0
    rejected: list[dict] = []
    added: list[dict] = []
    for item in effects:
        refusal, entry = _prepare_effect(plane, item, known, len(rows) + len(added))
        if refusal:
            rejected.append(refusal)
            continue
        recorded += 1
        if entry is not None:
            added.append(entry)

    # The epoch is computed AFTER the merge, so the call that records the
    # project scope stamps itself with the epoch it just made knowable.
    rows.extend(added)
    current = _epoch_of(doc)
    for entry in added:
        entry["epoch"] = current
    # An effect recorded before the epoch was knowable carries "", which means
    # "not established", not "recorded under a different install" — so it is
    # upgraded once the epoch exists. A previous install's effects are never
    # laundered this way: those carry a non-empty, differing epoch.
    stamped = _stamp_missing_epochs(doc, current)
    changed = bool(added) or stamped or doc["epoch"] != current
    doc["epoch"] = current

    if changed:
        doc["updated_at"] = now_iso()
        if not write_json(path, doc):
            return {"ok": False, "error": f"could not write {path}"}
        log(f"ledger: {project_key} {plane} +{len(added)} effect(s)")
    return {
        "ok": True,
        "recorded": recorded,
        "rejected": rejected,
        "changed": changed,
        "epoch": current,
    }


def _prepare_effect(
    plane: str, item: object, known: set, count: int
) -> tuple[dict | None, dict | None]:
    """Validate one effect.

    @returns ``(refusal, entry)``; *entry* is None when the effect is already
        recorded, which is a success and not a write
    """
    if not isinstance(item, dict):
        return {"id": "", "reason": "each effect must be an object"}, None
    kind = item.get("kind")
    if kind not in EFFECT_KINDS[plane]:
        return (
            {
                "id": str(item.get("id") or "")[:MAX_ID_CHARS],
                "reason": f"kind must be one of {', '.join(EFFECT_KINDS[plane])} on plane {plane}",
            },
            None,
        )
    effect_id = item.get("id")
    err = _effect_id_error(kind, effect_id)
    if err:
        return {"id": str(effect_id or "")[:MAX_ID_CHARS], "reason": err}, None
    detail = "" if item.get("detail") is None else item.get("detail")
    err = line_error("detail", detail, MAX_DETAIL_CHARS)
    if err:
        return {"id": str(effect_id), "reason": err}, None
    if (kind, effect_id) in known:
        return None, None
    if count >= MAX_EFFECTS_PER_PLANE:
        full = f"plane {plane} already holds {MAX_EFFECTS_PER_PLANE} effects"
        return {"id": str(effect_id), "reason": full}, None
    known.add((kind, effect_id))
    return None, {
        "kind": kind,
        "id": str(effect_id),
        "detail": str(detail),
        "epoch": "",
        "recorded_at": now_iso(),
    }


def _stamp_missing_epochs(doc: dict, current: str) -> bool:
    """Stamp the now-known epoch onto effects recorded before it existed."""
    if not current:
        return False
    touched = False
    for plane in PLANES:
        for effect in doc["planes"][plane]:
            if not effect["epoch"]:
                effect["epoch"] = current
                touched = True
    return touched


# ============================================================================
# Read and verify
# ============================================================================


def inventory(project_key: str) -> dict:
    """Everything recorded for a project, with staleness.

    Fails soft on an unreadable file — an empty inventory is the safe direction
    for a *read*, because it claims ownership of nothing.

    @returns ``{ok, project_key, epoch, stale, unreadable, planes, counts}``
    """
    reason = validate_project_key(project_key)
    if reason:
        return {"ok": False, "error": reason}
    raw, usable = read_json_checked(ledger_path(project_key))
    doc = _normalize(raw, project_key) if usable else _blank(project_key)
    current = _epoch_of(doc)
    planes: dict[str, list] = {}
    stale = False
    for plane in PLANES:
        rows = []
        for effect in doc["planes"][plane]:
            # No epoch means it could not be established, either then or now.
            # Unknown provenance is treated as stale: the safe direction, since
            # the alternative is trusting a record a reinstall may have orphaned.
            effect_stale = not current or effect["epoch"] != current
            stale = stale or effect_stale
            rows.append({**effect, "stale": effect_stale})
        planes[plane] = rows
    return {
        "ok": True,
        "project_key": project_key,
        "epoch": current,
        "recorded_epoch": doc["epoch"],
        "stale": stale,
        "unreadable": not usable,
        "updated_at": doc["updated_at"],
        "planes": planes,
        "counts": {plane: len(planes[plane]) for plane in PLANES},
    }


def _kiro_agents_dir() -> Path:
    """kiro-cli's global agent directory.

    Reads ``HOME``, not ``KIROCREW_HOME``, because that is where kiro-cli itself
    looks. Read-only here — but this is the same resolution that let a test's
    tmpdir reach 17 real agent configs, so every test touching this isolates
    ``HOME`` as well as ``KIROCREW_HOME``.
    """
    return Path(os.environ.get("HOME") or Path.home()) / ".kiro" / "agents"


def default_prober(plane: str, kind: str, effect_id: str) -> str:
    """Observe one recorded effect on this host. Local reads only.

    ``unknown`` is the honest answer wherever this process cannot see the plane
    without a network call (graph nodes, S3 prefixes) or a subprocess (the
    crontab). A caller that can reach those passes its own prober to
    :func:`verify`.

    @returns one of ``present`` | ``absent`` | ``unknown``
    """
    try:
        if kind == "hook":
            doc, _ok = read_json_checked(kirocrew_config_dir() / "hooks.json")
            return _seen(_named(doc.get("hooks"), effect_id))
        if kind == "cron":
            doc, _ok = read_json_checked(kirocrew_config_dir() / "crons.json")
            return _seen(_named(doc.get("jobs"), *_cron_spellings(effect_id)))
        if kind == "mcp-entry":
            doc, _ok = read_json_checked(kirocrew_config_dir() / "mcp.json")
            servers = doc.get("mcpServers")
            return _seen(isinstance(servers, dict) and effect_id in servers)
        if kind == "skill":
            return _seen((kirocrew_config_dir() / "skills" / effect_id).is_dir())
        if kind == "agent":
            return _seen((_kiro_agents_dir() / f"{effect_id}.json").is_file())
        if kind in ("agent-config", "file"):
            return _seen(Path(effect_id).exists())
        if kind == "steering-resource":
            # A weaker check than the others by necessity: the entry is a glob in
            # a rendered agent config, so the directory existing is the strongest
            # thing observable without parsing every agent file.
            body = effect_id[len("file://") :]
            return _seen(Path(body).parent.is_dir())
        if kind == "systemd-unit":
            home = Path(os.environ.get("HOME") or Path.home())
            base = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
            return _seen((base / "systemd" / "user" / effect_id).is_file())
    except OSError:
        return "unknown"
    return "unknown"


def _named(rows: object, *wanted: str) -> bool:
    """Is any of *wanted* the ``id`` or the ``name`` of a record in *rows*?

    Both fields, because the app records a cron by the name it declares in the
    manifest while the store keys it by a generated id, and a hook the other way
    round.
    """
    if not isinstance(rows, list):
        return False
    accept = set(wanted)
    return any(
        isinstance(r, dict) and (accept & {r.get("id"), r.get("name")}) for r in rows
    )


def _cron_spellings(effect_id: str) -> tuple[str, ...]:
    """Both spellings of a cron effect id.

    The app declares ``daily-sync``; registration namespaces it to
    ``neptune-memory/daily-sync``. A ledger that recorded one and observed only
    the other reported every cron as gone, which pinned the project below the
    done phase forever.
    """
    bare = effect_id.split("/", 1)[-1]
    return (effect_id, bare, f"{APP_NAME}/{bare}")


def _seen(found: bool) -> str:
    return "present" if found else "absent"


def verify(project_key: str, prober=None) -> dict:
    """Re-observe every recorded effect. Never raises, never needs the network.

    A phase may be treated as done only when ``agrees`` is True, ``stale`` is
    False and ``summary["unknown"]`` is 0. Anything else means the ledger and the
    host disagree, or that the ledger belongs to a different install.

    @param prober ``(plane, kind, id) -> "present"|"absent"|"unknown"``; defaults
        to :func:`default_prober`
    @returns ``{ok, project_key, epoch, stale, agrees, summary,
        effects:[{plane, kind, recorded, detail, observed, agrees, stale}]}``
    """
    inv = inventory(project_key)
    if not inv.get("ok"):
        return inv
    probe = prober or default_prober
    effects: list[dict] = []
    summary = {name: 0 for name in _OBSERVATIONS}
    for plane in PLANES:
        for effect in inv["planes"][plane]:
            observed = _observe(probe, plane, effect)
            summary[observed] += 1
            effects.append(
                {
                    "plane": plane,
                    "kind": effect["kind"],
                    "recorded": effect["id"],
                    "detail": effect["detail"],
                    "observed": observed,
                    # None, not False, when nothing could be observed: reporting
                    # a disagreement we never established would send a caller
                    # tearing down effects that are probably still there.
                    "agrees": None if observed == "unknown" else observed == "present",
                    "stale": effect["stale"],
                }
            )
    return {
        "ok": True,
        "project_key": project_key,
        "epoch": inv["epoch"],
        "stale": inv["stale"],
        "agrees": summary["absent"] == 0,
        "summary": summary,
        "effects": effects,
    }


def _observe(probe, plane: str, effect: dict) -> str:
    """Run one probe, coercing anything unexpected to ``unknown``."""
    try:
        observed = probe(plane, effect["kind"], effect["id"])
    except Exception as exc:  # noqa: BLE001 — a prober must not fail a verify
        log(f"ledger: prober raised on {plane}/{effect['kind']}: {exc}")
        return "unknown"
    return observed if observed in _OBSERVATIONS else "unknown"
