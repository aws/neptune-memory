# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Scope runs: a showcase view computed from Episodes when the page is read.

A scope run is a stretch of consecutive turns (Episodes) in one Session that
all belong to the same Scope. It answers "which scopes did this agent work
on, in what order, and for how long" when one agent moves between projects
in a single session.

Nothing is written to the graph and no run id exists: a scope run is derived
each time from data the core already stores.

- The Episode's ``dcterms:isPartOf`` edges give its Scope and its Session.
- The Episode's ``dcterms:created`` orders the turns of a Session.
- The Session's ``prov:wasAttributedTo`` edges give the agent and the person.
- The Episode's ``memory:engine`` gives the harness that ran the turn.
- A worker Session's ``dcterms:isPartOf`` Task gives the task and its
  task-type tags (``dcterms:subject`` Concepts in the task-type facet).

Rules:

- A new scope run starts only when the Session's next turn is in a different
  Scope. Turns with no Scope form scope runs whose scope is None, so an
  unscoped turn between two turns in the same Scope splits them.
- A run's start and end are its first and last turn's ``dcterms:created``.
  The Episode is written when a turn ends, so the start is the end of the
  first turn, and a one-turn run spans zero seconds.
- Room posts (Episodes with an ``as:audience``) are not agent turns and are
  left out.

Episodes reach the graph only when ``NEPTUNE_MEMORY_EPISODE_STORAGE`` is
``graph`` or ``both`` (the default, ``local``, writes none), so a graph
without Episodes has no scope runs.
"""

from __future__ import annotations

from datetime import datetime
from typing import Callable, Iterable

from neptune_memory.vocab import (
    AS_AUDIENCE, DCTERMS_CREATED, DCTERMS_IS_PART_OF, DCTERMS_SUBJECT,
    DCTERMS_TITLE, FACET_TASK_TYPE, MEMORY_BUG, MEMORY_ENGINE, MEMORY_EPISODE,
    MEMORY_LOGIN, MEMORY_SESSION, MEMORY_TASK, PROV_ATTRIBUTED_TO, PROV_PERSON,
    PROV_SOFTWARE_AGENT, RDFS_LABEL, SCHEMA_NAME, SCOPE_KIND_LABELS,
    SKOS_IN_SCHEME, SKOS_PREF_LABEL,
)

Query = Callable[[str, dict | None], list]

REQUIREMENT_NOTE = (
    "Scope runs are computed from the Episodes in the graph. Episodes are "
    "written to the graph only when NEPTUNE_MEMORY_EPISODE_STORAGE is graph or "
    "both; with the default (local) there are none to show.")


def scope_predicate(var: str, exclude: Iterable[str] = ()) -> str:
    """An openCypher predicate that is true when ``var`` is a Scope.

    A node's type is its labels (ARCHITECTURE.md), so a Scope is a node with
    one of the scope kind labels in vocab.SCOPE_KIND_LABELS. Its id says
    nothing: ids are IRIs under the graph's @base. ``exclude`` drops kinds
    (for example memory:Focus) by label IRI.
    """
    skip = set(exclude)
    labels = sorted(iri for iri in SCOPE_KIND_LABELS.values() if iri not in skip)
    return "(" + " OR ".join(f"{var}:`{iri}`" for iri in labels) + ")"


def _episode_columns() -> str:
    return (f"e.id AS episode, toString(e.`{DCTERMS_CREATED}`) AS created, "
            f"e.`{MEMORY_ENGINE}` AS engine, "
            f"collect(DISTINCT sc.id) AS scopes, "
            f"count(rm) AS room_posts")


def episode_rows(query: Query, since: str | None = None,
                 scope_iri: str | None = None) -> list[dict]:
    """One row per Episode that is part of a Session: session, episode,
    created, engine and scope.

    ``scope_iri`` keeps every Episode of each Session that has at least one
    turn in that Scope: a run is only found by segmenting the whole Session.
    ``since`` (ISO date-time) keeps Episodes created at or after it.
    """
    params: dict = {}
    if scope_iri:
        # Sessions that worked the scope (an Episode in both), then every
        # Episode of those Sessions.
        head = (f"MATCH (t:`{MEMORY_EPISODE}`)-[:`{DCTERMS_IS_PART_OF}`]->({{id: $scope}}), "
                f"(t)-[:`{DCTERMS_IS_PART_OF}`]->(s:`{MEMORY_SESSION}`) "
                f"WITH DISTINCT s "
                f"MATCH (e:`{MEMORY_EPISODE}`)-[:`{DCTERMS_IS_PART_OF}`]->(s) ")
        params["scope"] = scope_iri
    else:
        head = (f"MATCH (e:`{MEMORY_EPISODE}`)-[:`{DCTERMS_IS_PART_OF}`]->"
                f"(s:`{MEMORY_SESSION}`) ")
    where = ""
    if since:
        where = f"WHERE e.`{DCTERMS_CREATED}` >= datetime($since) "
        params["since"] = since
    cypher = (
        head + where +
        f"OPTIONAL MATCH (e)-[:`{DCTERMS_IS_PART_OF}`]->(sc) "
        f"WHERE {scope_predicate('sc')} "
        f"OPTIONAL MATCH (e)-[:`{AS_AUDIENCE}`]->(rm) "
        f"WITH s, e, sc, rm "
        f"RETURN s.id AS session, " + _episode_columns())
    rows = query(cypher, params or None)
    return [r for r in rows if not r.get("room_posts")]


def _parse_time(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def segment(rows: Iterable[dict]) -> list[dict]:
    """Group Episode rows into scope runs.

    Each Session's turns are ordered by (created, episode id); a new run
    starts whenever the Scope differs from the previous turn's. An Episode
    linked to more than one Scope (not written by the hooks) is assigned the
    smallest scope id, so the result does not depend on row order, and the
    run is marked ``ambiguous_scope``.
    """
    by_session: dict[str, list[dict]] = {}
    for r in rows:
        sid = r.get("session")
        if sid and r.get("episode"):
            by_session.setdefault(sid, []).append(r)
    runs: list[dict] = []
    for sid, eps in by_session.items():
        eps.sort(key=lambda r: (str(r.get("created") or ""), r["episode"]))
        current = None
        for r in eps:
            scopes = sorted(set(r.get("scopes") or []))
            scope = scopes[0] if scopes else None
            if current is None or current["scope"] != scope:
                current = {"session": sid, "scope": scope, "position": 0,
                           "start": r.get("created"), "end": r.get("created"),
                           "turns": 0, "engines": [], "ambiguous_scope": False,
                           "first_episode": r["episode"],
                           "last_episode": r["episode"]}
                runs.append(current)
            current["turns"] += 1
            current["end"] = r.get("created")
            current["last_episode"] = r["episode"]
            current["ambiguous_scope"] = current["ambiguous_scope"] or len(scopes) > 1
            engine = r.get("engine")
            if engine and engine not in current["engines"]:
                current["engines"].append(engine)
    position: dict[str, int] = {}
    for run in runs:
        position[run["session"]] = position.get(run["session"], 0) + 1
        run["position"] = position[run["session"]]
        t0, t1 = _parse_time(run["start"]), _parse_time(run["end"])
        run["span_s"] = round((t1 - t0).total_seconds(), 1) if t0 and t1 else None
        run["engines"].sort()
    for run in runs:
        run["runs_in_session"] = position[run["session"]]
    return runs


def session_details(query: Query, session_iris: list[str]) -> dict[str, dict]:
    """Agent, person and (for worker sessions) task of each Session."""
    if not session_iris:
        return {}
    rows = query(
        f"MATCH (s:`{MEMORY_SESSION}`) WHERE s.id IN $sids "
        f"OPTIONAL MATCH (s)-[:`{PROV_ATTRIBUTED_TO}`]->(a:`{PROV_SOFTWARE_AGENT}`) "
        f"OPTIONAL MATCH (s)-[:`{PROV_ATTRIBUTED_TO}`]->(p:`{PROV_PERSON}`) "
        f"OPTIONAL MATCH (s)-[:`{DCTERMS_IS_PART_OF}`]->(t) "
        f"WHERE t:`{MEMORY_TASK}` OR t:`{MEMORY_BUG}` "
        f"OPTIONAL MATCH (t)-[:`{DCTERMS_SUBJECT}`]->(c)-[:`{SKOS_IN_SCHEME}`]->"
        f"(f {{id: $facet}}) "
        f"RETURN s.id AS session, a.id AS agent_id, a.`{SCHEMA_NAME}` AS agent, "
        f"  p.`{MEMORY_LOGIN}` AS person, t.id AS task_id, t.`{DCTERMS_TITLE}` AS task, "
        f"  collect(DISTINCT c.`{SKOS_PREF_LABEL}`) AS task_types",
        {"sids": list(session_iris), "facet": FACET_TASK_TYPE})
    out: dict[str, dict] = {}
    for r in rows:
        sid = r.get("session")
        if not sid:
            continue
        d = out.setdefault(sid, {"agent": None, "agent_id": None, "person": None,
                                 "task_id": None, "task": None, "task_types": []})
        for key in ("agent", "agent_id", "person", "task_id", "task"):
            if d[key] is None and r.get(key):
                d[key] = r[key]
        for label in r.get("task_types") or []:
            if label and label not in d["task_types"]:
                d["task_types"].append(label)
    for d in out.values():
        d["task_types"].sort()
    return out


def scope_names(query: Query, scope_iris: Iterable[str]) -> dict[str, str]:
    ids = sorted({s for s in scope_iris if s})
    if not ids:
        return {}
    rows = query(
        f"MATCH (n) WHERE n.id IN $ids "
        f"RETURN n.id AS id, coalesce(n.`{RDFS_LABEL}`, n.`{DCTERMS_TITLE}`) AS name",
        {"ids": ids})
    return {r["id"]: r.get("name") or r["id"].rsplit("/", 1)[-1]
            for r in rows if r.get("id")}


def _short(iri: str | None) -> str | None:
    return "/".join(iri.split("/")[-2:]) if iri else None


def scope_runs(query: Query, since: str | None = None,
               scope_iri: str | None = None) -> list[dict]:
    """Scope runs, newest first, with agent, person, task and scope names.

    With ``scope_iri`` only the runs in that Scope are returned (each still
    numbered within its whole Session).
    """
    runs = segment(episode_rows(query, since=since, scope_iri=scope_iri))
    if scope_iri:
        runs = [r for r in runs if r["scope"] == scope_iri]
    details = session_details(query, sorted({r["session"] for r in runs}))
    names = scope_names(query, (r["scope"] for r in runs))
    out = []
    for r in runs:
        d = details.get(r["session"], {})
        out.append({
            "session": _short(r["session"]),
            "scope_id": _short(r["scope"]),
            "scope": names.get(r["scope"]) if r["scope"] else None,
            "agent": d.get("agent"),
            "agent_id": _short(d.get("agent_id")),
            "person": d.get("person"),
            "task_id": _short(d.get("task_id")),
            "task": d.get("task"),
            "task_types": d.get("task_types") or [],
            "engines": r["engines"],
            "turns": r["turns"],
            "start": r["start"],
            "end": r["end"],
            "span_s": r["span_s"],
            "position": r["position"],
            "runs_in_session": r["runs_in_session"],
            "ambiguous_scope": r["ambiguous_scope"],
            "first_episode": _short(r["first_episode"]),
            "last_episode": _short(r["last_episode"]),
        })
    out.sort(key=lambda r: (str(r["end"] or ""), r["session"] or "", r["position"]),
             reverse=True)
    return out


def summarize(runs: list[dict]) -> dict:
    """Totals for the page header: runs, sessions, scopes, agents, engines,
    and the sessions that worked more than one scope."""
    sessions: dict[str, set] = {}
    for r in runs:
        sessions.setdefault(r["session"], set()).add(r["scope_id"])
    return {
        "runs": len(runs),
        "turns": sum(r["turns"] for r in runs),
        "sessions": len(sessions),
        "multi_scope_sessions": sum(1 for s in sessions.values()
                                    if len({x for x in s if x}) > 1),
        "scopes": len({r["scope_id"] for r in runs if r["scope_id"]}),
        "agents": len({r["agent_id"] or r["agent"] for r in runs
                       if r["agent_id"] or r["agent"]}),
        "engines": sorted({e for r in runs for e in r["engines"]}),
    }
