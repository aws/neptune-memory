"""AgentRun lifecycle and per-pane bindings.

An agent is an actor; a scope is what it works on. An AgentRun is one stretch
of work by one agent in one scope (``memory:AgentRun``, a ``prov:Activity``).
Runs are opened and closed ONLY by AgentAssume, SetModel and AgentRelease
(server tools). Nothing else, including Interaction and Episode writes, may
start, rotate or close a run: those only link to the pane's open run.

Every public function takes an injected ``query`` callable
(``query(cypher, params) -> list[dict]``) so the logic is testable without a
graph. This module is identity resolution and attribution, not
authentication.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from neptune_memory.vocab import (
    DCTERMS_CREATED, DCTERMS_IS_PART_OF, MEMORY_AGENT_RUN,
    MEMORY_CONTEXT_FINGERPRINT, MEMORY_HARNESS_VERSION, MEMORY_INTERACTION,
    MEMORY_MODEL_VERSION, MEMORY_PARENT_RUN, MEMORY_SCOPE_CONTEXT_SNAPSHOT,
    MEMORY_SESSION, MEMORY_SURFACE_FINGERPRINT, MEMORY_VERSION,
    PROV_ENDED_AT, PROV_STARTED_AT, PROV_USED, PROV_WAS_ASSOCIATED_WITH,
    PROV_WAS_INFORMED_BY, SCHEMA_NAME,
)

Query = Callable[[str, dict], list]

UNKNOWN_SURFACE = "(unknown)"
DEFAULT_STALE_HOURS = 12.0

# Checked in order; the first one set wins.
SURFACE_ENV_VARS = (
    "NEPTUNE_MEMORY_SURFACE_ID", "CMUX_SURFACE_ID", "TMUX_PANE",
    "WEZTERM_PANE", "ZELLIJ_PANE_ID", "KITTY_WINDOW_ID",
    "ITERM_SESSION_ID", "WT_SESSION", "TERM_SESSION_ID",
)


# ── Time ────────────────────────────────────────────────────────────────────

def _utc(now: Optional[datetime] = None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _iso(now: Optional[datetime] = None) -> str:
    d = _utc(now)
    return d.strftime("%Y-%m-%dT%H:%M:%S.") + f"{d.microsecond // 1000:03d}Z"


def _parse_time(value) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def stale_hours() -> float:
    try:
        return float(os.environ.get("NEPTUNE_MEMORY_RUN_STALE_HOURS", ""))
    except ValueError:
        return DEFAULT_STALE_HOURS


# ── Surface fingerprint ─────────────────────────────────────────────────────

def _state_root() -> Path:
    return Path(os.environ.get("NEPTUNE_MEMORY_HOME")
                or Path.home() / ".neptune-memory")


def _private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _write_private(path: Path, text: str) -> None:
    """Atomic write, mode 0600, in a 0700 folder."""
    _private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _host_key() -> bytes:
    """Per-host secret for pseudonymising surface ids (created on first use)."""
    path = _state_root() / "surface-key"
    try:
        return bytes.fromhex(path.read_text().strip())
    except (OSError, ValueError):
        pass
    key = secrets.token_hex(32)
    _write_private(path, key + "\n")
    return bytes.fromhex(key)


def surface_id() -> Optional[str]:
    for name in SURFACE_ENV_VARS:
        v = os.environ.get(name, "").strip()
        if v:
            return v
    return None


def surface_fingerprint(surface: Optional[str] = None, *,
                        key: Optional[bytes] = None) -> str:
    """HMAC-SHA256 of the pane's surface id; raw terminal ids never reach the
    graph. No surface is allowed: the result is ``(unknown)``."""
    sid = surface if surface is not None else surface_id()
    if not sid:
        return UNKNOWN_SURFACE
    k = key if key is not None else _host_key()
    return hmac.new(k, sid.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


# ── Active-run pointer (per session and surface) ────────────────────────────

def _pointer_dir() -> Path:
    override = os.environ.get("NEPTUNE_MEMORY_AGENT_RUN_DIR")
    return Path(override) if override else _state_root() / "pane-agent-run"


def _current_session() -> Optional[str]:
    from neptune_memory import session_identity
    sid = session_identity.pinned_session_id()
    if sid:
        return sid
    from neptune_memory import graph
    return graph._get_session_id()


def _norm_session(session: str) -> str:
    from neptune_memory.session_identity import short_id
    return short_id(session)


def _pointer_key(session: str, surface: Optional[str]) -> str:
    session = _norm_session(session)
    material = session + "\0" + surface if surface else session
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _pointer_paths(session: Optional[str], surface: Optional[str]) -> list[Path]:
    """Most specific first. The session-only key is an old pointer that is
    still read (never written when a surface exists)."""
    if not session:
        return []
    d = _pointer_dir()
    paths = []
    if surface:
        paths.append(d / _pointer_key(session, surface))
    paths.append(d / _pointer_key(session, None))
    return paths


def active_run_id(*, session: Optional[str] = None,
                  surface: Optional[str] = None) -> Optional[str]:
    session = session or _current_session()
    surface = surface if surface is not None else surface_id()
    for p in _pointer_paths(session, surface):
        try:
            v = p.read_text().strip()
        except OSError:
            continue
        if v:
            return v
    return None


def set_active_run_id(run_id: Optional[str], *, session: Optional[str] = None,
                      surface: Optional[str] = None) -> None:
    """Point this pane at ``run_id``; ``None`` clears the pointer."""
    session = session or _current_session()
    surface = surface if surface is not None else surface_id()
    paths = _pointer_paths(session, surface)
    if not paths:
        return
    if run_id is None:
        for p in paths:
            try:
                p.unlink()
            except OSError:
                pass
        return
    _write_private(paths[0], run_id + "\n")
    # A session-only pointer left by an older version must not shadow it.
    for p in paths[1:]:
        try:
            p.unlink()
        except OSError:
            pass


# ── Version / snapshot nodes ────────────────────────────────────────────────

def _default_entity_id(kind: str, *parts: str) -> str:
    h = hashlib.sha256("\0".join((kind,) + parts).encode("utf-8")).hexdigest()[:12]
    return f"{kind}-{h}"


def _ensure_entity(query: Query, label: str, eid: str, props: dict) -> None:
    sets = "".join(f", n.`{k}` = ${p}" for p, k in
                   ((f"p{i}", k) for i, k in enumerate(props)))
    params = {"id": eid, **{f"p{i}": v for i, v in enumerate(props.values())}}
    query(f"MERGE (n:`{label}` {{id: $id}}) "
          f"ON CREATE SET n.`{DCTERMS_CREATED}` = datetime($ts){sets}",
          {**params, "ts": _iso()})


# ── Start / close ───────────────────────────────────────────────────────────

def _decide_closures(open_runs: list[dict], *, session_id: str, surface: str,
                     now: datetime) -> tuple[list[str], Optional[str]]:
    """Which open runs in the scope does the new run replace?

    Close only a run from the same pane, a plain-terminal run of the same
    session, or a stale run. Never a run from another pane that is active.
    """
    cutoff = now - timedelta(hours=stale_hours())
    close: list[str] = []
    pred: Optional[tuple[datetime, str]] = None
    mine = surface != UNKNOWN_SURFACE
    for r in open_runs:
        rfp = r.get("fp") or UNKNOWN_SURFACE
        same_pane = mine and rfp == surface
        plain = (not mine and rfp == UNKNOWN_SURFACE
                 and r.get("sid") == session_id)
        last = _parse_time(r.get("last")) or _parse_time(r.get("started"))
        stale = last is not None and last < cutoff
        if same_pane or plain or stale:
            close.append(r["id"])
        if same_pane or plain:
            started = _parse_time(r.get("started")) or datetime.min.replace(tzinfo=timezone.utc)
            if pred is None or started > pred[0]:
                pred = (started, r["id"])
    return close, (pred[1] if pred else None)


def _open_runs_query(scope_id: str) -> tuple[str, dict]:
    return (
        f"MATCH (r:`{MEMORY_AGENT_RUN}`)-[:`{DCTERMS_IS_PART_OF}`]->(sc {{id: $scope}}) "
        f"WHERE r.`{PROV_ENDED_AT}` IS NULL "
        f"AND NOT (r)-[:`{MEMORY_PARENT_RUN}`]->() "
        f"OPTIONAL MATCH (r)-[:`{DCTERMS_IS_PART_OF}`]->(se:`{MEMORY_SESSION}`) "
        f"OPTIONAL MATCH (i:`{MEMORY_INTERACTION}`)-[:`{DCTERMS_IS_PART_OF}`]->(r) "
        f"RETURN r.id AS id, r.`{MEMORY_SURFACE_FINGERPRINT}` AS fp, "
        f"se.id AS sid, r.`{PROV_STARTED_AT}` AS started, "
        f"max(i.`{DCTERMS_CREATED}`) AS last",
        {"scope": scope_id})


def open_runs_for_surface(query: Query, fp: str) -> list[str]:
    """Ids of the open top-level runs of this pane, in any scope or session.

    A restarted harness has a new session, so its pointer no longer matches the
    run it left open; the pane's fingerprint still does. Used by AgentRelease.
    """
    rows = query(
        f"MATCH (r:`{MEMORY_AGENT_RUN}` {{`{MEMORY_SURFACE_FINGERPRINT}`: $fp}}) "
        f"WHERE r.`{PROV_ENDED_AT}` IS NULL AND NOT (r)-[:`{MEMORY_PARENT_RUN}`]->() "
        f"RETURN r.id AS id", {"fp": fp}) or []
    return [r["id"] for r in rows if r.get("id")]


def start_agent_run(*, scope_id: str, session_id: str, agent: str,
                    agent_iri: str, person_id: Optional[str], harness: str,
                    harness_version: str, model: str,
                    context_snapshot: Optional[str], query: Query,
                    run_id: str,
                    entity_id_factory: Callable[..., str] = _default_entity_id,
                    now: Optional[datetime] = None,
                    parent_run_id: Optional[str] = None,
                    surface: Optional[str] = None) -> dict:
    """Open a run and close the runs it replaces, in one mutation.

    ``agent`` is the display name (recorded on nothing but kept for callers);
    ``agent_iri`` is the SoftwareAgent node id. Returns
    ``{"id": run_id, "previous_id": <same-pane predecessor or None>}``.
    """
    ts = _iso(now)
    t = _utc(now)
    fp = surface_fingerprint(surface)

    if parent_run_id:
        close_ids, previous = [], None  # a subagent never closes its parent
    else:
        cy, pr = _open_runs_query(scope_id)
        close_ids, previous = _decide_closures(
            query(cy, pr) or [], session_id=session_id, surface=fp, now=t)

    used: list[str] = []
    if harness:
        hid = entity_id_factory("hv", harness, harness_version or "")
        _ensure_entity(query, MEMORY_HARNESS_VERSION, hid,
                       {SCHEMA_NAME: harness, MEMORY_VERSION: harness_version or ""})
        used.append(hid)
    if model:
        mid = entity_id_factory("mv", model)
        _ensure_entity(query, MEMORY_MODEL_VERSION, mid, {SCHEMA_NAME: model})
        used.append(mid)
    if context_snapshot:
        sid_ = entity_id_factory("sc", scope_id, context_snapshot)
        _ensure_entity(query, MEMORY_SCOPE_CONTEXT_SNAPSHOT, sid_,
                       {MEMORY_CONTEXT_FINGERPRINT: context_snapshot})
        used.append(sid_)

    params = {"rid": run_id, "scope": scope_id, "sid": session_id,
              "agent": agent_iri, "ts": ts, "fp": fp, "used": used}

    def build(with_close: bool, with_prev: bool) -> tuple[str, dict]:
        p = dict(params)
        parts = []
        if with_close:
            parts.append(
                f"MATCH (old:`{MEMORY_AGENT_RUN}`) "
                f"WHERE old.id IN $close_ids AND old.`{PROV_ENDED_AT}` IS NULL "
                f"SET old.`{PROV_ENDED_AT}` = datetime($ts) "
                f"WITH collect(old) AS closed ")
            p["close_ids"] = close_ids
        match = "MATCH (sc {id: $scope}), (se {id: $sid}), (ag {id: $agent})"
        if person_id:
            match += ", (pe {id: $person})"
            p["person"] = person_id
        if with_prev and previous:
            match += ", (pv {id: $prev})"
            p["prev"] = previous
        if parent_run_id:
            match += ", (pr {id: $parent})"
            p["parent"] = parent_run_id
        parts.append(match + " ")
        create = (
            f"CREATE (r:`{MEMORY_AGENT_RUN}` {{id: $rid, `{PROV_STARTED_AT}`: datetime($ts), "
            f"`{MEMORY_SURFACE_FINGERPRINT}`: $fp}}) "
            f"CREATE (r)-[:`{DCTERMS_IS_PART_OF}`]->(sc) "
            f"CREATE (r)-[:`{DCTERMS_IS_PART_OF}`]->(se) "
            f"CREATE (r)-[:`{PROV_WAS_ASSOCIATED_WITH}`]->(ag)")
        if person_id:
            create += f" CREATE (r)-[:`{PROV_WAS_ASSOCIATED_WITH}`]->(pe)"
        if with_prev and previous:
            create += f" CREATE (r)-[:`{PROV_WAS_INFORMED_BY}`]->(pv)"
        if parent_run_id:
            create += f" CREATE (r)-[:`{MEMORY_PARENT_RUN}`]->(pr)"
        parts.append(create)
        for i, uid in enumerate(used):
            p[f"u{i}"] = uid
        if used:
            # Attach used entities with id-bound MATCHes in the same statement.
            tail = ""
            for i in range(len(used)):
                tail += (f" WITH r MATCH (u{i} {{id: $u{i}}}) "
                         f"CREATE (r)-[:`{PROV_USED}`]->(u{i})")
            parts.append(tail)
        parts.append(" RETURN r.id AS id")
        return "".join(parts), p

    # Close + create in one mutation. If it returns no row (a node it must
    # match is gone), create the run on its own instead of failing.
    attempts = [(True, True), (False, False)] if close_ids else [(False, False)]
    rows = []
    for with_close, with_prev in attempts:
        rows = query(*build(with_close, with_prev))
        if rows:
            break
    if not rows:
        raise RuntimeError("agent run was not created (scope, session or agent not found)")
    return {"id": run_id, "previous_id": previous}


def close_agent_run(*, query: Query, now: Optional[datetime] = None,
                    run_id: Optional[str] = None,
                    session: Optional[str] = None,
                    surface: Optional[str] = None) -> bool:
    """Close this pane's active run. True only when the graph confirmed
    ``prov:endedAtTime``; otherwise the pointer is kept so a retry works."""
    rid = run_id or active_run_id(session=session, surface=surface)
    if not rid:
        return False
    rows = query(
        f"MATCH (r:`{MEMORY_AGENT_RUN}` {{id: $rid}}) "
        f"SET r.`{PROV_ENDED_AT}` = coalesce(r.`{PROV_ENDED_AT}`, datetime($ts)) "
        f"RETURN r.id AS id, r.`{PROV_ENDED_AT}` AS ended",
        {"rid": rid, "ts": _iso(now)})
    if not rows or not rows[0].get("ended"):
        return False
    set_active_run_id(None, session=session, surface=surface)
    return True


# ── Per-pane bindings (agent, scope, model) ─────────────────────────────────
#
# One small file per pane under ~/.neptune-memory/pane-<kind>/, named by the
# surface FINGERPRINT (never the raw terminal id). With no surface nothing is
# pinned to a pane: attribution still works, but the binding is not "stuck".

BINDING_KINDS = ("agent", "scope", "model")


def _binding_path(kind: str, surface: Optional[str]) -> Optional[Path]:
    if kind not in BINDING_KINDS:
        raise ValueError(f"unknown binding kind: {kind}")
    sid = surface if surface is not None else surface_id()
    if not sid:
        return None
    override = os.environ.get("NEPTUNE_MEMORY_PANE_DIR")
    base = Path(override) if override else _state_root()
    return base / f"pane-{kind}" / surface_fingerprint(sid)



_SHORT_TAIL = re.compile(r"((?:actor|scope|agent-run)/[A-Za-z]+-[0-9a-f]{8,})$")


def short_iri(value):
    """``actor/AG-1234abcd`` from a full or short instance IRI (unchanged if it
    has no such tail). Bindings and pointers store this form, never a host URL."""
    if not isinstance(value, str):
        return value
    m = _SHORT_TAIL.search(value.strip())
    return m.group(1) if m else value


def read_binding(kind: str, *, surface: Optional[str] = None) -> Optional[str]:
    p = _binding_path(kind, surface)
    if p is None:
        return None
    try:
        v = p.read_text().strip()
    except OSError:
        return None
    return v or None


def write_binding(kind: str, value: str, *, surface: Optional[str] = None) -> bool:
    """False when there is no surface (nothing is pinned)."""
    p = _binding_path(kind, surface)
    if p is None:
        return False
    _write_private(p, value.strip() + "\n")
    return True


def clear_binding(kind: str, *, surface: Optional[str] = None) -> None:
    p = _binding_path(kind, surface)
    if p is not None:
        try:
            p.unlink()
        except OSError:
            pass


def snapshot_bindings(*, surface: Optional[str] = None) -> dict:
    return {k: read_binding(k, surface=surface) for k in BINDING_KINDS}


def restore_bindings(snapshot: dict, *, surface: Optional[str] = None) -> None:
    for k in BINDING_KINDS:
        v = snapshot.get(k)
        if v:
            write_binding(k, v, surface=surface)
        else:
            clear_binding(k, surface=surface)


def clear_bindings(*, surface: Optional[str] = None) -> None:
    for k in BINDING_KINDS:
        clear_binding(k, surface=surface)


def pane_context(*, session: Optional[str] = None) -> dict:
    """What this pane is bound to, for the prompt record the hooks save.

    Keys present only when set: ``agent_run`` (the active run id),
    ``bound_agent``, ``bound_scope``, ``bound_model``, ``harness``. Never raises.
    """
    ctx: dict = {}
    try:
        run = active_run_id(session=session)
        if run:
            ctx["agent_run"] = run
        for kind in BINDING_KINDS:
            v = read_binding(kind)
            if v:
                ctx[f"bound_{kind}"] = v
        if ctx:
            ctx["harness"] = os.environ.get("NEPTUNE_MEMORY_CLIENT") or "unknown"
    except Exception:  # noqa: BLE001 - a hook must never fail on this
        return {}
    return ctx
