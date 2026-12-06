# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Room feed constants, identity, run directories, and feed read/save.

Shared by ``server.py`` (RoomPost) and ``hooks/userPromptSubmit`` (feed
section).  Graph and episode imports are inside the functions (§3.6 item 6)
so the hook pays for the graph client only when it reads the graph chain.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import tempfile
import unicodedata
from pathlib import Path
from typing import Optional


# ── §6 constants ─────────────────────────────────────────────────────

ROOM_FEED_MAX_POSTS: int = 20
"""Maximum posts injected per room per turn."""

ROOM_ANCESTOR_MAX_DEPTH: int = 7
"""Most ``org:subOrganizationOf`` hops from a member's room to an ancestor
room whose posts it receives (§4.3 step 2).  Arbitrary; raise it if room
trees get deeper, watching fan-out (paths grow with branching)."""

ROOM_CHAIN_APPEND_ATTEMPTS: int = 6
"""CAS attempts for a room chain append, with exponential backoff (§3.5)."""

ROOM_FEED_POST_MAX_CHARS: int = 500
"""Maximum characters of one post's text rendered into steering; longer
text is cut and ends with an ellipsis (r20 blocker 2)."""

ROOM_FEED_NAME_MAX_CHARS: int = 100
"""Maximum characters of a room or author name rendered into steering."""

# No "untrusted data" notice is rendered: the feed is a list of events from
# members of the same rooms, and who may read and post is an access-control
# (FGAC) question. A blanket distrust line inside STEERING made agents
# distrust our own steering, constraint and MCA lines too (MCA live fire,
# 2026-10-21). Post text is still sanitized below (no forged delimiters).

ROOM_RUN_ROOT: str = os.path.join(
    os.path.expanduser("~"), ".local", "share", "neptune-memory", "rooms",
)
"""Room run directories live under this root."""

from neptune_memory.session_identity import STATE_DIR_NAME as ROOMS_STATE_DIR  # noqa: E402
"""Per-agent state directory under cwd (USI Layer 1: the run dir's
neptune-memory-state, shared with session-id)."""


# ── Patterns ──────────────────────────────────────────────────────────

_ORG_SHORT_RE = re.compile(r"^ORG-[0-9a-f]{8}$")
"""Match a room short id like ``ORG-ed826725``."""

_AGENT_IRI_RE = re.compile(r"^actor/AG-[0-9a-f]{8}$")
"""Match a short-form agent IRI like ``actor/AG-5623e392``."""

_AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
"""Match a valid agent name (same rule as hooks/stop line 229,
hooks/userPromptSubmit line 20)."""


# ── Identity placeholder (§6) ────────────────────────────────────────

def current_agent_iri(cwd: str) -> Optional[str]:
    """The agent this pane acts as, or *None* on unknown identity.

    A pane bound by AgentAssume (neptune_memory.agent_runs) wins; otherwise
    the launcher's ``agent-iri`` file is read as before. This is identity
    resolution, not authentication.
    """
    try:
        from neptune_memory import agent_runs
        bound = agent_runs.short_iri(agent_runs.read_binding("agent"))
        if bound and _AGENT_IRI_RE.fullmatch(bound):
            return bound
    except Exception:  # noqa: BLE001 - fall through to the file
        pass
    return _agent_iri_from_file(cwd)


def _agent_iri_from_file(cwd: str) -> Optional[str]:
    """Return the current agent IRI, or *None* on unknown identity.

    Reads ``agent-iri`` from the state directory, written by every launch
    beside ``session-id`` (USI Layer 1, nm-run-state). Callers do not change.

    Opens the state directory and file with ``O_NOFOLLOW`` and validates
    each with ``fstat`` (owned by the current user, not group- or
    world-writable).  Symlinks are rejected. Only a file a launcher could
    have written counts: ours, not group- or world-writable (a 0644 file
    passes; no 0600 is required) and not tracked by git, so a repository
    that commits ``agent-iri`` cannot make RoomPost speak as another agent
    (``state_trust``).
    """
    from neptune_memory import state_trust

    if not state_trust.trusted_state_file(cwd, "agent-iri"):
        return None
    state_dir = os.path.join(cwd, ROOMS_STATE_DIR)
    try:
        dir_fd = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        ds = os.fstat(dir_fd)
        if not stat.S_ISDIR(ds.st_mode):
            return None
        if ds.st_uid != os.getuid():
            return None
        if ds.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return None

        try:
            # O_NONBLOCK: O_NOFOLLOW does not exclude a FIFO, whose open would
            # block until a writer appears; S_ISREG below then rejects it.
            file_fd = os.open(
                "agent-iri", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=dir_fd,
            )
        except OSError:
            return None
        try:
            fs = os.fstat(file_fd)
            if not stat.S_ISREG(fs.st_mode):
                return None
            if fs.st_uid != os.getuid():
                return None
            if fs.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                return None

            raw = os.read(file_fd, 256).decode("utf-8", errors="replace").strip()
        finally:
            os.close(file_fd)
    finally:
        os.close(dir_fd)

    if _AGENT_IRI_RE.fullmatch(raw):
        return raw
    return None


# ── Room run directory (§6) ───────────────────────────────────────────

def _short_id(room: str) -> str:
    """Reduce a room IRI or short form to its bare short id.

    Accepts ``actor/ORG-xxxxxxxx``, ``ORG-xxxxxxxx`` or a full IRI ending
    with ``/actor/ORG-xxxxxxxx``.  Raises ``ValueError`` on anything else.
    """
    candidate = room.rsplit("/", 1)[-1]
    # Exactly the three documented forms; anything else (e.g. "../ORG-x",
    # "foo/ORG-x") is rejected (design §6).
    ok = _ORG_SHORT_RE.fullmatch(candidate) and (
        room == candidate
        or room == f"actor/{candidate}"
        or (room.startswith(("https://", "http://"))
            and room.endswith(f"/actor/{candidate}"))
    )
    if not ok:
        raise ValueError(f"Invalid room id: {room!r}")
    return candidate


def room_run_path(room: str) -> Optional[str]:
    """Return the room's run directory path without creating anything.

    Used by the migration (rooms_migrate) to find a room's legacy local
    files. Validates *room*, then returns the path when the
    directory exists and passes the ``O_NOFOLLOW``/``fstat`` checks, or
    ``None`` when it is absent.  Never creates directories.

    Raises :class:`ValueError` on invalid room ids and :class:`OSError`
    when an existing entry fails the safety checks.
    """
    sid = _short_id(room)
    if ".." in sid or "/" in sid or "\\" in sid or "\x00" in sid:
        raise ValueError(f"Path traversal rejected: {sid!r}")
    target = os.path.join(ROOM_RUN_ROOT, sid)
    try:
        fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            raise OSError(f"Not a directory: {target}")
        if st.st_uid != os.getuid():
            raise OSError(f"Wrong owner on {target}")
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise OSError(f"Unsafe permissions on {target}")
    finally:
        os.close(fd)
    return target


# Set by feed_read for the hook's HookExecution record: whether the read was
# a first turn and how many posts it rendered (counts only, no content).
LAST_READ_STATS: dict = {}


# ── Feed state (§5) ──────────────────────────────────────────────────

def _session_id_from_file(cwd: str) -> Optional[str]:
    """The agent's session id (USI Layer 1b): ``{cwd}/neptune-memory-state/
    session-id`` through the shared resolver, else *None* when unreadable.
    Returns the short id ``s-{hex}``.
    """
    try:
        from neptune_memory.session_identity import read_session_id
        return read_session_id(cwd)
    except Exception:  # noqa: BLE001 — feed state never breaks the hook
        return None


def _load_feed_state(cwd: str) -> dict:
    """Load the feed state file, or return a fresh state on any error.

    Corrupt state is treated as first turn (§5).  Symlinks are not
    followed.
    """
    path = os.path.join(cwd, ROOMS_STATE_DIR, "room-feed-state.json")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return {}
    try:
        fs = os.fstat(fd)
        if not stat.S_ISREG(fs.st_mode):
            return {}
        raw = os.read(fd, 1 << 20)  # 1 MiB cap
    finally:
        os.close(fd)
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}
    # A valid-but-non-dict document (array, scalar) is corrupt state:
    # treat as first turn.  Likewise a non-dict ``cursors`` value.
    if not isinstance(parsed, dict):
        return {}
    if not isinstance(parsed.get("cursors", {}), dict):
        return {}
    return parsed


def feed_save(cwd: str, session_id: Optional[str], cursors: dict[str, str]) -> None:
    """Save feed cursors and session id to the state file (§4.3 step 8, §5).

    Writes via ``tempfile.mkstemp`` + ``os.replace`` for atomicity.
    No lock — concurrent hooks cost at most repeated posts, never lost ones.
    The state file is ``{cwd}/{ROOMS_STATE_DIR}/room-feed-state.json``,
    0600, ``O_NOFOLLOW``.
    """
    state_dir = os.path.join(cwd, ROOMS_STATE_DIR)
    os.makedirs(state_dir, mode=0o700, exist_ok=True)

    payload = json.dumps(
        {"session_id": session_id, "cursors": cursors},
        separators=(",", ":"),
    )

    fd, tmp = tempfile.mkstemp(dir=state_dir, prefix=".room-feed-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, payload.encode("utf-8"))
        os.close(fd)
        fd = -1  # mark as closed
        os.replace(tmp, os.path.join(state_dir, "room-feed-state.json"))
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ── Feed read (§4.3 steps 2–7) ───────────────────────────────────────

def _canonical_audience(room_id: str) -> str:
    """Normalize a room id to its canonical short form ``actor/ORG-…``."""
    sid = _short_id(room_id)
    return f"actor/{sid}"


def _build_rooms_query() -> str:
    """Build the Cypher query for §4.3 step 2 (rooms + ancestors).

    Bounded variable-length path over ``org:subOrganizationOf``, at most
    :data:`ROOM_ANCESTOR_MAX_DEPTH` hops.  Every node on the path must be a
    room, so the walk stops at the first non-room (Neptune Analytics has no
    ``all()``; the list comprehension is the equivalent).  ``WITH DISTINCT``
    absorbs diamonds and cycles.  Run it with ``_vlp_query_read``
    (the VLP planner-crash workaround).
    """
    # Import vocab lazily
    from neptune_memory.vocab import (  # noqa: F811
        MEMORY_ROOM, ORG_HAS_MEMBER, ORG_SUB_ORG_OF as ORG_SUB, SCHEMA_NAME,
    )

    return (
        f"MATCH (me {{id: $me}})<-[:`{ORG_HAS_MEMBER}`]-(r0:`{MEMORY_ROOM}`) "
        f"MATCH p = (r0)-[:`{ORG_SUB}`*0..{ROOM_ANCESTOR_MAX_DEPTH}]->(r:`{MEMORY_ROOM}`) "
        f"WHERE size([n IN nodes(p) WHERE NOT n:`{MEMORY_ROOM}`]) = 0 "
        "WITH DISTINCT r "
        f"RETURN r.id AS id, r.`{SCHEMA_NAME}` AS name"
    )


def _build_chain_walk_query(max_posts: int) -> str:
    """Build the Cypher query for the graph chain walk (§4.3 step 5).

    Returns each post's id, author (prov:wasAttributedTo) and text
    (dcterms:description), using explicit OPTIONAL MATCH steps, no VLP.
    The number of steps is ``max_posts + 1`` (the extra is a probe for
    "more posts").
    """
    from neptune_memory.vocab import (  # noqa: F811
        DCTERMS_DESC,
        MEMORY_CHAIN_HEAD,
        MEMORY_EPISODE,
        MEMORY_PRECEDED_BY,
        MEMORY_ROOM,
        PROV_ATTRIBUTED_TO,
        SCHEMA_NAME,
    )

    # Build explicit OPTIONAL MATCH steps
    steps = max_posts + 1  # +1 for the probe
    lines = [
        f"MATCH (room:`{MEMORY_ROOM}` {{id: $room}})"
        f"-[:`{MEMORY_CHAIN_HEAD}`]->(p0:`{MEMORY_EPISODE}`)"
    ]
    # Fetch author info for p0
    lines.append(
        f"OPTIONAL MATCH (p0)-[:`{PROV_ATTRIBUTED_TO}`]->(a0) "
    )
    for i in range(1, steps):
        lines.append(
            f"OPTIONAL MATCH (p{i - 1})-[:`{MEMORY_PRECEDED_BY}`]->"
            f"(p{i}:`{MEMORY_EPISODE}`) "
        )
        lines.append(
            f"OPTIONAL MATCH (p{i})-[:`{PROV_ATTRIBUTED_TO}`]->(a{i}) "
        )

    # Build RETURN clause
    returns = []
    for i in range(steps):
        returns.append(f"p{i}.id AS p{i}_id")
        returns.append(f"p{i}.`{DCTERMS_DESC}` AS p{i}_text")
        returns.append(f"a{i}.id AS p{i}_author")
        returns.append(f"a{i}.`{SCHEMA_NAME}` AS p{i}_name")

    lines.append("RETURN " + ", ".join(returns))
    return "\n".join(lines)


def _walk_graph_chain(
    room_id: str,
    cursor: Optional[str],
    max_posts: int,
) -> tuple[list[dict], Optional[str], bool]:
    """Walk a room's graph chain from head to cursor.

    Returns ``(posts, head_id, has_more)`` where *posts* is oldest-first,
    *head_id* is the room's current chain head (for cursor saving), and
    *has_more* is True when the walk hit the limit without reaching the
    cursor.

    Graph imports are deferred (§3.6 item 6).
    """
    from neptune_memory.graph import _query_read  # type: ignore[attr-defined]

    query = _build_chain_walk_query(max_posts)
    try:
        rows = _query_read(query, {"room": room_id})
    except Exception:
        return [], None, False

    if not rows:
        return [], None, False

    row = rows[0]
    steps = max_posts + 1  # the number of posts the query can return

    # Collect non-null posts (head first, oldest last)
    posts_head_first: list[dict] = []
    head_id: Optional[str] = None
    for i in range(steps):
        pid = row.get(f"p{i}_id")
        if pid is None:
            break
        if i == 0:
            head_id = pid
        posts_head_first.append({
            "id": pid,
            # Neptune returns null-valued keys: `or ""`.
            "text": row.get(f"p{i}_text") or "",
            "author": row.get(f"p{i}_author"),
            "author_name": row.get(f"p{i}_name") or None,
        })

    # Trim at cursor
    has_more = False
    trimmed: list[dict] = []
    for p in posts_head_first:
        if cursor is not None and p["id"] == cursor:
            break
        trimmed.append(p)
    else:
        # Did not break — walk ended without finding cursor
        if len(trimmed) > max_posts:
            has_more = True
            trimmed = trimmed[:max_posts]

    # Return oldest-first
    trimmed.reverse()
    return trimmed, head_id, has_more


_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
"""Control characters (C0, DEL, C1) and Unicode line/paragraph separators."""


def _sanitize_untrusted(value: object, max_chars: int) -> str:
    """Render untrusted text as one safe steering line fragment.

    Post text, room names and author names are written by other agents and
    land inside the STEERING block, which the hook splits into lines
    (r20 blocker 2).  Every newline/CR and other control character becomes
    a space, Unicode format characters (Cf) are dropped, whitespace runs
    collapse, ``---`` is replaced by an em dash so
    no fragment can forge a block delimiter, and the result is capped at
    *max_chars* (ending with an ellipsis when cut).
    """
    text = value if isinstance(value, str) else ("" if value is None else str(value))
    text = _CTRL_RE.sub(" ", text)
    # Unicode format characters (Cf: bidi overrides, zero-width) are dropped:
    # they can hide or reorder text in the steering block.
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    text = " ".join(text.split())
    while "---" in text:
        text = text.replace("---", "\u2014")
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "\u2026"
    return text


def _format_author(post: dict) -> str:
    """Format an author as ``name (AG-id)`` or just the id."""
    author = _sanitize_untrusted(post.get("author") or "unknown",
                                 ROOM_FEED_NAME_MAX_CHARS)
    name = _sanitize_untrusted(post.get("author_name"), ROOM_FEED_NAME_MAX_CHARS)
    # Extract short id
    if "/" in author:
        short = author.rsplit("/", 1)[-1]
    else:
        short = author
    if name:
        return f"{name} ({short})"
    return short


def _search_hint(canonical: str) -> str:
    """The GraphSearch call that lists a room's posts (query is required)."""
    return f'GraphSearch("", types=["Episode"], audience="{canonical}")'


def _feed_one_room(room, saved_cursors, first_turn, self_iri,
                   heads, rendering_lines) -> None:
    """One room of feed_read (steps 4-7); appends to heads/rendering_lines."""
    room_id = room["id"]
    room_name = _sanitize_untrusted(room.get("name") or room_id,
                                    ROOM_FEED_NAME_MAX_CHARS)
    cursor = saved_cursors.get(room_id)
    # Keep the saved cursor whenever no new head is known (quiet turn,
    # failed walk, empty first-turn read): dropping it makes the next
    # turn replay old posts (r20 blocker 1).
    if isinstance(cursor, str) and cursor:
        heads[room_id] = cursor

    if first_turn:
        # §4.3 step 4: no posts, set cursor to current head
        from neptune_memory.graph import chain_read_head  # type: ignore[attr-defined]
        from neptune_memory.vocab import MEMORY_EPISODE, MEMORY_ROOM  # noqa: F811
        try:
            head = chain_read_head(room_id, MEMORY_ROOM, MEMORY_EPISODE)
        except Exception:
            head = None

        if head:
            heads[room_id] = head
        canonical = _canonical_audience(room_id)
        rendering_lines.append(
            f"Room {room_name} ({canonical}): "
            f"Search: {_search_hint(canonical)}"
        )
        return

    # Steps 5–7: later turns
    posts, head_id, has_more = _walk_graph_chain(
        room_id, cursor, ROOM_FEED_MAX_POSTS,
    )

    if head_id:
        heads[room_id] = head_id

    # Step 6: drop own posts from rendering (§4.3 step 6).
    # self_iri is the short form (actor/AG-xxx) from current_agent_iri();
    # p["author"] may be a full IRI from the graph walk.  Compare on the
    # bare local-name (AG-xxx) so the form difference doesn't matter.
    self_short = self_iri.rsplit("/", 1)[-1] if self_iri else ""
    display_posts = [
        p for p in posts
        if (p.get("author") or "").rsplit("/", 1)[-1] != self_short
    ]

    if not display_posts and not has_more:
        # Nothing new — no lines for this room (§4.3 step 7)
        return

    canonical = _canonical_audience(room_id)
    rendering_lines.append(f"Room {room_name} ({canonical}):")

    for p in display_posts:
        author_str = _format_author(p)
        text = _sanitize_untrusted(p.get("text"), ROOM_FEED_POST_MAX_CHARS)
        # Bare post id (E-…) as the design's rendering shows (§4.3).
        pid = _sanitize_untrusted((p.get("id") or "").rsplit("/", 1)[-1],
                                  ROOM_FEED_NAME_MAX_CHARS)
        rendering_lines.append(f"- {author_str} {pid}: {text}")

    if has_more:
        rendering_lines.append(
            "- More posts in this room since your last turn are not shown. "
            f"Search: {_search_hint(canonical)}"
        )


def feed_read(
    cwd: str,
    self_iri: str,
) -> tuple[str, dict[str, str]]:
    """Read the room feed (§4.3 steps 2–7).

    Parameters
    ----------
    cwd : str
        Agent's working directory.
    self_iri : str
        Current agent's IRI (from :func:`current_agent_iri`).

    Returns
    -------
    tuple[str, dict[str, str] | None]
        ``(rendering, heads)`` — the rendering text for injection into
        steering (empty string when nothing to show), and a mapping of
        ``room_id → head_id`` for :func:`feed_save`.  *heads* is ``{}``
        when the agent is in no rooms (save it: stale cursors are dropped)
        and ``None`` when the graph is unreachable (do not save).

    Graph unreachable → returns no section and prints an error to stderr;
    MUST NOT hang (bounded by the graph client's timeouts).
    """
    # Room posts are always in the graph: the feed reads the
    # room's graph chain only.
    heads: dict[str, str] = {}

    # Step 2: discover rooms — ALWAYS via graph membership query (design
    # §4.3 step 2).  Room membership is a graph fact (rooms are
    # org:Organization/memory:Room nodes), independent of storage mode.
    rooms: list[dict] = []
    from neptune_memory.graph import _resolve_id, _vlp_query_read  # type: ignore[attr-defined]
    # W24: membership edges point at full-IRI ids;
    # resolve the short form (actor/AG-x) once here so every caller is correct.
    try:
        self_full = _resolve_id(self_iri) if self_iri else self_iri
    except Exception:
        self_full = self_iri
    query = _build_rooms_query()
    try:
        rows = _vlp_query_read(query, {"me": self_full})
        rooms = [{"id": r["id"], "name": r.get("name", "")} for r in rows]
    except Exception as exc:
        print(f"rooms: graph unreachable: {type(exc).__name__}", file=sys.stderr)
        # heads=None: unknown, the caller must not overwrite saved cursors.
        return "", None  # type: ignore[return-value]

    if not rooms:
        return "", {}

    # Load feed state
    state = _load_feed_state(cwd)
    saved_session = state.get("session_id")
    saved_cursors = state.get("cursors", {})

    # Current session id
    current_session = _session_id_from_file(cwd)

    # Step 4: first turn check.  A saved null session id is the same
    # session: the stop hook writes the session-id file only after the
    # first turn (W32).
    # An unreadable session id (None) is not a new session either: treating
    # it as one would move every cursor to the head and drop the posts since
    # the last turn (NoLoss, §5). At worst a real new session repeats posts.
    first_turn = (not state) or (
        saved_session is not None and current_session is not None
        and saved_session != current_session)

    rendering_lines: list[str] = []

    for room in rooms:
        # Per-room error boundary: one bad room (unexpected id form, a
        # failing walk) must not drop the other rooms or their cursors.
        room_lines: list[str] = []
        room_heads: dict[str, str] = {}
        try:
            _feed_one_room(room, saved_cursors, first_turn,
                           self_iri, room_heads, room_lines)
        except Exception as exc:  # noqa: BLE001
            print(f"rooms: room skipped: {type(exc).__name__}", file=sys.stderr)
            # Nothing rendered: keep the saved cursor, never a head read
            # before the failure.
            cursor = saved_cursors.get(room.get("id"))
            if isinstance(cursor, str) and cursor:
                heads[room["id"]] = cursor
            continue
        heads.update(room_heads)
        rendering_lines.extend(room_lines)

    # Counts for the hook's telemetry (no content).
    LAST_READ_STATS["first_turn"] = bool(first_turn)
    LAST_READ_STATS["posts"] = sum(
        1 for ln in rendering_lines
        if ln.startswith("- ") and not ln.startswith("- More posts"))
    return "\n".join(rendering_lines), heads
