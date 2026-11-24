# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""NeptuneMemory Learning Cards — standalone showcase server.

A tiny FastAPI app that turns the live NeptuneMemory graph into stories:
incidents the agent learned from, forensic deliberations it reasoned
through, decisions it made, and playbooks it crystallized.

It reuses the production graph client (neptune_memory.graph) but targets
its own graph id so it never depends on the repo's working .env.

    Run:
        bash integrations/showcase/run.sh
    or:
        NEPTUNE_GRAPH_ID=g-example001 \
        python3 -m uvicorn integrations.showcase.app:app --port 8900

The API contract matches the documented /api/memgraph?view=cards shape:
    { hero: {...}, cards: [...], timeline: [...] }
"""
import logging
import os
import pathlib
import sys

# ── Graph target ──────────────────────────────────────────────────────────
# Deployment coordinates are NEVER hardcoded in the repo. Resolution order:
#   1. NEPTUNE_GRAPH_ID env var
#   2. showcase/.graph — a gitignored local file: line 1 graph id,
#      optional line 2 region (create it once on your machine)
_LOCAL_GRAPH_FILE = pathlib.Path(__file__).resolve().parent / ".graph"


def _load_local_graph():
    if "NEPTUNE_GRAPH_ID" in os.environ:
        return
    try:
        lines = [l.strip() for l in _LOCAL_GRAPH_FILE.read_text().splitlines() if l.strip()]
    except OSError:
        return
    if lines:
        os.environ["NEPTUNE_GRAPH_ID"] = lines[0]
        if len(lines) > 1:
            os.environ.setdefault("AWS_DEFAULT_REGION", lines[1])


_load_local_graph()
if not os.environ.get("NEPTUNE_GRAPH_ID"):
    sys.exit("showcase: no graph configured. Set NEPTUNE_GRAPH_ID, or create "
             f"{_LOCAL_GRAPH_FILE} (line 1: graph id, line 2: region). "
             "This file is gitignored — deployment coordinates stay local.")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
# Do NOT set NEPTUNE_ANALYTICS_ENDPOINT_URL to the full graph host — the
# neptune-graph data-plane client prepends the graph id to the host itself
# (g-xxx.<region>.neptune-graph…), so the full host doubles the prefix. Drop
# only that misuse; an explicit local endpoint (a test container) is kept.
if ".neptune-graph." in os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", ""):
    os.environ.pop("NEPTUNE_ANALYTICS_ENDPOINT_URL")

# Make the repo root importable so we can reuse the production graph client.
_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]  # integrations/showcase/ -> repo
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

try:
    from fastapi import FastAPI  # noqa: E402
    from fastapi.responses import FileResponse, JSONResponse  # noqa: E402
    from fastapi.staticfiles import StaticFiles  # noqa: E402
except ImportError:  # the web extra is optional; the core does not need it
    sys.exit('showcase: fastapi is not installed. Install the web extra: pip install ".[web]"')

from neptune_memory.graph import _raw_query, _resolve_id, GraphError  # noqa: E402
from neptune_memory.vocab import (  # noqa: E402
    DCTERMS_IS_PART_OF, DCTERMS_SUBJECT, FACET_TASK_TYPE, MEMORY_BUG,
    MEMORY_TASK, SKOS_IN_SCHEME, SKOS_PREF_LABEL)

from . import cost as _cost  # noqa: E402
from . import scope_runs as _scope_runs  # noqa: E402

import time as _time  # noqa: E402

# ── TTL cache for /api/cards (data changes infrequently) ────────────────────
_CACHE_TTL = int(os.environ.get("SHOWCASE_CACHE_TTL", "30"))  # seconds
_cards_cache: dict = {"data": None, "ts": 0}
_EP_CACHE_TTL = 300  # episode count: 5 min TTL (changes slowly)
_ep_cache: dict = {"val": 0, "ts": 0}

app = FastAPI(title="NeptuneMemory Showcase", docs_url=None, redoc_url=None, openapi_url=None)

_log = logging.getLogger(__name__)


@app.exception_handler(GraphError)
async def _graph_error(request, exc):
    """Every GraphError (a malformed id, a failed query or write) is a 400
    with no graph details. Routes do not answer it themselves; the details
    go to the server log only."""
    _log.warning("graph error on %s: %s", request.url.path, exc)
    return JSONResponse({"error": "graph query failed"}, status_code=400)


# ── Loopback only ────────────────────────────────────────────────────────────
# The server has no authentication and two routes write to the graph (ratings,
# wiki edits). run.sh binds to loopback, but the app can be started by other
# means (uvicorn --host ...), so the app itself refuses any request that does
# not come from this machine, or whose Host header is not a loopback name: a
# web page on another site cannot reach it by DNS rebinding. From another
# machine, use an SSH tunnel (ssh -L 8900:127.0.0.1:8900 <host>).
#
# Loopback does not stop cross-site request forgery: a page on any site the
# user visits can make the browser POST here, and that request comes from
# loopback with a loopback Host header. So a request that is not GET or HEAD
# is refused when the browser marks it as coming from another origin: an
# Origin header that is not this server's own origin, or a Sec-Fetch-Site
# header other than same-origin or none. "same-site" is refused too, because
# every port on localhost is the same site. A request with neither header
# (curl, a script) is not from a web page and is served.
_LOOPBACK_NAMES = {"localhost", "127.0.0.1", "::1"}
_SAFE_METHODS = {"GET", "HEAD"}
_SAME_ORIGIN_FETCH_SITES = {"same-origin", "none"}


def _is_loopback(addr: str | None) -> bool:
    import ipaddress
    if not addr:
        return False
    try:
        return ipaddress.ip_address(addr).is_loopback
    except ValueError:
        return False


def _origin_key(scheme: str | None, host: str | None, port: int | None):
    scheme = (scheme or "").lower()
    default = {"http": 80, "https": 443}.get(scheme)
    return scheme, (host or "").lower(), port or default


def _is_cross_origin(request) -> bool:
    from urllib.parse import urlsplit
    site = request.headers.get("sec-fetch-site")
    if site is not None and site.lower() not in _SAME_ORIGIN_FETCH_SITES:
        return True
    origin = request.headers.get("origin")
    if origin is None:
        return False
    try:
        o = urlsplit(origin)
        theirs = _origin_key(o.scheme, o.hostname, o.port)
    except ValueError:  # "null", or a malformed port
        return True
    ours = _origin_key(request.url.scheme, request.url.hostname, request.url.port)
    return theirs != ours


@app.middleware("http")
async def _loopback_only(request, call_next):
    client = request.client.host if request.client else None
    host = (request.url.hostname or "").lower()
    if not _is_loopback(client) or not (host in _LOOPBACK_NAMES or _is_loopback(host)):
        return JSONResponse({"error": "the showcase serves only this machine (loopback)"},
                            status_code=403)
    if request.method not in _SAFE_METHODS and _is_cross_origin(request):
        return JSONResponse({"error": "cross-origin writes are refused"}, status_code=403)
    return await call_next(request)

# Read-only by default: the server writes to the graph only when a person
# acts in the UI (a rating, a wiki edit). There is no background writer; nodes
# without a dcterms:title get a headline derived from their text when shown
# (_fallback_title).

_STATIC_DIR = pathlib.Path(__file__).resolve().parent / "static"

# ── Vocabulary IRIs (single source of truth: ARCHITECTURE.md) ───────────────
V = "http://aws.amazon.com/neptune/memory/vocab#"
DC = "http://purl.org/dc/terms/"
IBIS = "https://vocab.methodandstructure.com/ibis#"
RDFS = "http://www.w3.org/2000/01/rdf-schema#"
PROV = "http://www.w3.org/ns/prov#"
SKOS = "http://www.w3.org/2004/02/skos/core#"

EPISODE = f"{V}Episode"
CONSTRAINT = f"{V}Constraint"
DECISION = f"{V}Decision"
PROCEDURE = f"{V}Procedure"
ISSUE = f"{IBIS}Issue"
POSITION = f"{IBIS}Position"
ARGUMENT = f"{IBIS}Argument"

# Injection-telemetry property IRIs (written by hooks/userPromptSubmit).
INJ_COUNT = f"{V}injectionCount"
INJ_LAST = f"{V}lastInjectedAt"

# Tie each card's friendly framing to the REAL NeptuneMemory concept, with a
# one-line explainer of what the concept is and how it comes to exist.
CONCEPTS = {
    "incident": {
        "concept": "Constraint",
        "explainer": "An invariant the agent must always respect. Minted from a mistake or deliberation, then auto-injected into every future turn.",
    },
    "deliberation": {
        "concept": "IBIS Issue",
        "explainer": "A question reasoned through with competing Positions and Toulmin Arguments (claim · warrant · confidence) — the agent thinking like a detective.",
    },
    "decision": {
        "concept": "Decision",
        "explainer": "A recorded choice — question, answer, and the interaction that produced it. May link to the deliberation behind it.",
    },
    "playbook": {
        "concept": "Procedure",
        "explainer": "A reusable, versioned recipe distilled from repeated work so any agent, any session, can execute it.",
    },
}


# ── Retrieval provenance: per-request cypher log ─────────────────────────────
# Same idea as Cousteau's _cypher_log: every query that builds a response is
# recorded (query text, row count, latency, stage) and shipped back so the UI
# can offer "show the cypher used" on every card. contextvars keep the log
# request-scoped even if the server ever handles concurrent requests.
import contextvars  # noqa: E402

_cy_log: contextvars.ContextVar = contextvars.ContextVar("cypher_log", default=None)
_cy_stage: contextvars.ContextVar = contextvars.ContextVar("cypher_stage", default="")


def q(cypher: str, params: dict | None = None) -> list[dict]:
    """Run a read query against the showcase graph, logging it when a request
    has an active cypher log (see /api/cards and /api/inspect)."""
    t0 = _time.time()
    try:
        rows = _raw_query(cypher, params)
    except Exception as e:
        log = _cy_log.get()
        if log is not None:
            log.append({"stage": _cy_stage.get(), "query": cypher, "rows": 0,
                        "ms": round((_time.time() - t0) * 1000), "error": str(e)[:120]})
        raise
    log = _cy_log.get()
    if log is not None:
        log.append({"stage": _cy_stage.get(), "query": cypher, "rows": len(rows),
                    "ms": round((_time.time() - t0) * 1000)})
    return rows


def _date(s):
    """Normalize a dcterms:created value to YYYY-MM-DD (best effort)."""
    if not s:
        return None
    return str(s)[:10]


def _fallback_title(text: str, limit: int = 60) -> str:
    """Derive a short headline from body text when a node has no dcterms:title.

    Constraints, Decisions and Issues carry their content in
    description/question fields and usually have no title, so the UI derives a
    headline instead of dumping the full body. This trims editorial
    prefixes ("UPDATED 2026-… (supersedes …):"), takes the first sentence/clause,
    and caps length so a card always has a scannable headline.
    """
    if not text:
        return "(untitled)"
    t = " ".join(str(text).split())  # collapse whitespace/newlines
    # Drop a leading "UPDATED <date> (… ):" editorial prefix if present.
    import re
    t = re.sub(r"^UPDATED[^:]{0,80}:\s*", "", t, flags=re.IGNORECASE)
    # First sentence or clause boundary.
    for sep in (". ", " — ", "; ", ": "):
        i = t.find(sep)
        if 0 < i <= limit:
            return t[:i].strip()
    if len(t) <= limit:
        return t
    # Cap at a word boundary.
    cut = t[:limit].rsplit(" ", 1)[0]
    return (cut or t[:limit]).strip() + "…"


# ── Card builders ───────────────────────────────────────────────────────────

def _episode_count() -> int:
    """Episode count — cached with longer TTL since episodes grow slowly."""
    now = _time.time()
    if _ep_cache["ts"] and (now - _ep_cache["ts"]) < _EP_CACHE_TTL:
        return _ep_cache["val"]
    rows = q(f"MATCH (n:`{EPISODE}`) RETURN count(n) AS c")
    val = rows[0]["c"] if rows else 0
    _ep_cache["val"] = val
    _ep_cache["ts"] = now
    return val


def _one_row_per(rows: list[dict], key, prefer: tuple = ()) -> list[dict]:
    """One row per key, in first-seen order.

    Chained OPTIONAL MATCHes return a row per combination of their matches, so
    a node that is part of two Projects, or was written by two Interactions,
    comes back as several rows. The row kept for a key is the one with values
    in ``prefer`` (in that order); ties go to the smallest value, so the
    choice does not depend on the order the graph returns rows in.
    """
    keyf = key if callable(key) else (lambda r: r.get(key))
    best: dict = {}
    for r in rows:
        k = keyf(r)
        rank = tuple((r.get(f) is None, str(r.get(f) or "")) for f in prefer)
        if k not in best or rank < best[k][0]:
            best[k] = (rank, r)
    return [r for _rank, r in best.values()]


_PROVENANCE_PREFER = ("session_id", "seq", "author", "operator", "derived_from_issue",
                      "origin_project", "origin_scope_id")


def build_incident_cards() -> list[dict]:
    """Incident cards backed by REAL provenance.

    Each Constraint carries prov:wasGeneratedBy → Interaction, which gives the
    author, session, sequence position, and timestamp of the exact write that
    minted the learning. We surface those facts on the card and expose the full
    trail (sibling writes in the same session, IBIS derivation) via
    /api/provenance/{id}. No timestamp-guessed "trigger episode" — that implied
    a causal link the graph does not assert.
    """
    rows = q(
        f"MATCH (c:`{CONSTRAINT}`) "
        f"OPTIONAL MATCH (c)-[:`{PROV}wasGeneratedBy`]->(i:`{V}Interaction`) "
        f"OPTIONAL MATCH (i)-[:`{PROV}wasAttributedTo`]->(ag) "
        f"OPTIONAL MATCH (i)-[:`{DC}isPartOf`]->(:`{V}Session`)"
        f"-[:`{PROV}wasAttributedTo`]->(sp:`{PROV}Person`) "
        f"OPTIONAL MATCH (ag)-[:`{PROV}actedOnBehalfOf`]->(person) WHERE sp IS NULL "
        f"OPTIONAL MATCH (c)-[:`{PROV}wasDerivedFrom`]->(iss:`{ISSUE}`) "
        f"OPTIONAL MATCH (c)-[:`{DC}isPartOf`]->(proj:`{V}Project`) "
        f"OPTIONAL MATCH (c)-[:`{DC}isPartOf`]->(gen:`{V}Workspace`) "
        f"RETURN c.id AS id, c.`{DC}title` AS title, "
        f"  coalesce(c.`{DC}description`, c.`{V}text`) AS learning, "
        f"  c.`{DC}created` AS created, "
        f"  c.`{INJ_COUNT}` AS inj_count, c.`{INJ_LAST}` AS inj_last, "
        f"  i.`{V}session_id` AS session_id, i.`{V}seq` AS seq, "
        f"  coalesce(ag.`https://schema.org/name`, ag.`{V}name`) AS author, "
        f"  coalesce(sp.`{V}login`, sp.`https://schema.org/name`, "
        f"  person.`{V}login`, person.`https://schema.org/name`) AS operator, "
        f"  iss.id AS derived_from_issue, "
        f"  coalesce(proj.id, gen.id) AS origin_scope_id, coalesce(proj.`{RDFS}label`, gen.`{RDFS}label`) AS origin_project "
        f"ORDER BY created DESC"
    )
    cards = []
    for r in _one_row_per(rows, "id", _PROVENANCE_PREFER):
        if not r.get("learning"):
            continue
        cards.append({
            "type": "incident",
            "id": r.get("id"),
            "title": r.get("title") or _fallback_title(r["learning"]),
            "title_generated": not r.get("title"),
            "learning": r["learning"],
            "created": _date(r.get("created")),
            "author": r.get("author"),
            "operator": r.get("operator"),
            "session_id": r.get("session_id"),
            "seq": r.get("seq"),
            "derived_from_issue": r.get("derived_from_issue"),
            "has_provenance": bool(r.get("session_id")),
            "injection_count": r.get("inj_count") or 0,
            "last_injected": _date(r.get("inj_last")),
            "origin_project": r.get("origin_project"),
            "origin_scope_id": (r.get("origin_scope_id") or "").split("/")[-1] or None,
        })
    return cards


def build_deliberation_cards() -> list[dict]:
    # Single query with COLLECT to avoid N+2 roundtrips per issue.
    rows = q(
        f"MATCH (i:`{ISSUE}`) "
        f"OPTIONAL MATCH (p:`{POSITION}`)-[:`{IBIS}responds-to`]->(i) "
        f"OPTIONAL MATCH (p)-[:`{V}status`]->(st) "
        f"OPTIONAL MATCH (a:`{ARGUMENT}`)-[:`{IBIS}supports`]->(p) "
        f"OPTIONAL MATCH (i)-[:`{DC}isPartOf`]->(proj:`{V}Project`) "
        f"OPTIONAL MATCH (i)-[:`{DC}isPartOf`]->(gen:`{V}Workspace`) "
        f"RETURN i.id AS id, i.`{DC}title` AS title, "
        f"  coalesce(i.`{DC}description`, i.`{V}question`) AS question, "
        f"  i.`{DC}created` AS created, "
        f"  coalesce(proj.id, gen.id) AS origin_scope_id, "
        f"  coalesce(proj.`{RDFS}label`, gen.`{RDFS}label`) AS origin_project, "
        f"  collect(DISTINCT [p.`{DC}description`, st.id]) AS positions_raw, "
        f"  collect(DISTINCT [a.`{V}claim`, a.`{V}warrant`, a.`{V}qualifier`, a.`{V}rebuttal`]) AS args_raw"
    )
    cards = []
    # The origin columns are grouping keys next to the collect()s: an Issue in
    # two Projects is two rows.
    for r in _one_row_per(rows, "id", ("origin_project", "origin_scope_id")):
        positions = []
        for pair in r.get("positions_raw") or []:
            if pair[0] is None:
                continue
            st = (pair[1] or "")
            status = st.split("status-")[-1] if "status-" in st else (st.rsplit("/", 1)[-1] or "exploring")
            positions.append({"desc": pair[0], "status": status})
        arguments = []
        for a in r.get("args_raw") or []:
            if a[0] is None:
                continue
            arguments.append({
                "claim": a[0],
                "warrant": a[1] or "",
                "qualifier": (a[2] or "unknown"),
                "rebuttal": a[3] or "",
            })
        question = r.get("question") or "(untitled investigation)"
        cards.append({
            "type": "deliberation",
            "id": r["id"],
            "title": r.get("title") or _fallback_title(question),
            "title_generated": not r.get("title"),
            "question": question,
            "positions": positions,
            "arguments": arguments,
            "created": _date(r.get("created")),
            "origin_project": r.get("origin_project"),
            "origin_scope_id": (r.get("origin_scope_id") or "").split("/")[-1] or None,
        })
    return cards


def build_decision_cards() -> list[dict]:
    rows = q(
        f"MATCH (d:`{DECISION}`) "
        f"WHERE d.`{V}question` IS NOT NULL OR d.`{DC}description` IS NOT NULL "
        f"OPTIONAL MATCH (d)-[:`{PROV}wasGeneratedBy`]->(i:`{V}Interaction`) "
        f"OPTIONAL MATCH (i)-[:`{PROV}wasAttributedTo`]->(ag) "
        f"OPTIONAL MATCH (i)-[:`{DC}isPartOf`]->(:`{V}Session`)"
        f"-[:`{PROV}wasAttributedTo`]->(sp:`{PROV}Person`) "
        f"OPTIONAL MATCH (ag)-[:`{PROV}actedOnBehalfOf`]->(person) WHERE sp IS NULL "
        f"OPTIONAL MATCH (d)-[:`{V}rationaleIn`]->(iss:`{ISSUE}`) "
        f"OPTIONAL MATCH (d)-[:`{DC}isPartOf`]->(proj:`{V}Project`) "
        f"OPTIONAL MATCH (d)-[:`{DC}isPartOf`]->(gen:`{V}Workspace`) "
        f"RETURN coalesce(d.`{V}question`, d.`{DC}description`) AS question, "
        f"  coalesce(d.`{V}answer`, d.`{V}outcome`) AS answer, d.`{DC}title` AS title, "
        f"  d.id AS id, d.`{DC}created` AS created, "
        f"  d.`{INJ_COUNT}` AS inj_count, d.`{INJ_LAST}` AS inj_last, "
        f"  i.`{V}session_id` AS session_id, i.`{V}seq` AS seq, "
        f"  coalesce(ag.`https://schema.org/name`, ag.`{V}name`) AS author, "
        f"  coalesce(sp.`{V}login`, sp.`https://schema.org/name`, "
        f"  person.`{V}login`, person.`https://schema.org/name`) AS operator, "
        f"  iss.id AS derived_from_issue, "
        f"  coalesce(proj.id, gen.id) AS origin_scope_id, coalesce(proj.`{RDFS}label`, gen.`{RDFS}label`) AS origin_project "
        f"ORDER BY created DESC"
    )
    return [
        {
            "type": "decision",
            "id": r.get("id"),
            "title": r.get("title") or _fallback_title(r["question"]),
            "title_generated": not r.get("title"),
            "question": r["question"],
            "answer": r.get("answer") or "",
            "created": _date(r.get("created")),
            "author": r.get("author"),
            "operator": r.get("operator"),
            "session_id": r.get("session_id"),
            "seq": r.get("seq"),
            "derived_from_issue": r.get("derived_from_issue"),
            "has_provenance": bool(r.get("session_id")),
            "injection_count": r.get("inj_count") or 0,
            "last_injected": _date(r.get("inj_last")),
            "origin_project": r.get("origin_project"),
            "origin_scope_id": (r.get("origin_scope_id") or "").split("/")[-1] or None,
        }
        for r in _one_row_per(rows, "id", _PROVENANCE_PREFER)
        if r.get("question")
    ]


def build_playbook_cards() -> list[dict]:
    rows = q(
        f"MATCH (p:`{PROCEDURE}`) "
        f"OPTIONAL MATCH (p)-[:`http://www.iana.org/assignments/relation/version-history`]->(v) "
        f"OPTIONAL MATCH (p)-[:`{DC}isPartOf`]->(proj:`{V}Project`) "
        f"OPTIONAL MATCH (p)-[:`{DC}isPartOf`]->(gen:`{V}Workspace`) "
        f"RETURN p.id AS id, p.`{DC}title` AS title, "
        f"  p.`{DC}created` AS created, count(v) AS versions, "
        f"  p.`{INJ_COUNT}` AS inj_count, p.`{INJ_LAST}` AS inj_last, "
        f"  coalesce(proj.id, gen.id) AS origin_scope_id, coalesce(proj.`{RDFS}label`, gen.`{RDFS}label`) AS origin_project "
        f"ORDER BY created DESC"
    )
    return [
        {
            "type": "playbook",
            "id": r.get("id"),
            "title": r.get("title") or "(untitled procedure)",
            "versions": r.get("versions") or 0,
            "created": _date(r.get("created")),
            "injection_count": r.get("inj_count") or 0,
            "last_injected": _date(r.get("inj_last")),
            "origin_project": r.get("origin_project"),
            "origin_scope_id": (r.get("origin_scope_id") or "").split("/")[-1] or None,
        }
        for r in _one_row_per(rows, "id", ("origin_project", "origin_scope_id"))
        if r.get("title")
    ]


def build_timeline(cards) -> list[dict]:
    """Cumulative learning count over time, for the growth chart."""
    dated = sorted(
        ({"date": c["created"], "type": c["type"]} for c in cards if c.get("created")),
        key=lambda x: x["date"],
    )
    out, total = [], 0
    for d in dated:
        total += 1
        out.append({"date": d["date"], "type": d["type"], "cumulative": total})
    return out


# ── Routes ───────────────────────────────────────────────────────────────────

@app.get("/api/cards")
def cards():
    now = _time.time()
    if _cards_cache["data"] and (now - _cards_cache["ts"]) < _CACHE_TTL:
        return _cards_cache["data"]
    # Activate the per-request cypher log so the page can show its own
    # retrieval provenance ("this page was built with N queries").
    log_token = _cy_log.set([])
    try:
        _cy_stage.set("hero")
        _episode_count()  # warm inside the log so the hero query is captured
        _cy_stage.set("constraints")
        incident = build_incident_cards()
        _cy_stage.set("deliberations")
        deliberation = build_deliberation_cards()
        _cy_stage.set("decisions")
        decision = build_decision_cards()
        _cy_stage.set("playbooks")
        playbook = build_playbook_cards()
        _cy_stage.set("ratings")
        ratings = _ratings_by_target()
        _cy_stage.set("")
        all_cards = incident + deliberation + decision + playbook
        # Usefulness loop: attach avg rating + count where annotations exist.
        for c in all_cards:
            rt = ratings.get(c.get("id"))
            if rt:
                c["rating_avg"] = rt["avg"]
                c["rating_count"] = rt["count"]
        # Tie every card to its real NeptuneMemory concept + explainer.
        for c in all_cards:
            meta = CONCEPTS.get(c["type"], {})
            c["concept"] = meta.get("concept")
            c["concept_explainer"] = meta.get("explainer")
        # "Memory in action": total times ANY tracked memory (Constraints,
        # Decisions, Procedures) was retrieved into an agent's context.
        tracked_cards = [c for c in all_cards
                         if c["type"] in ("incident", "decision", "playbook")]
        total_injections = sum(c.get("injection_count") or 0 for c in tracked_cards)
        guarded = sum(1 for c in tracked_cards if (c.get("injection_count") or 0) > 0)
        result = {
            "graph": os.environ["NEPTUNE_GRAPH_ID"],
            "hero": {
                "episodes": _episode_count(),
                "rules": len(incident),
                "decisions": len(decision),
                "deliberations": len(deliberation),
                "playbooks": len(playbook),
            },
            "counts": {
                "incident": len(incident),
                "deliberation": len(deliberation),
                "decision": len(decision),
                "playbook": len(playbook),
            },
            "memory_in_action": {
                "total_injections": total_injections,
                "active_constraints": guarded,
                "tracking_since": min((c["last_injected"] for c in tracked_cards
                                       if c.get("last_injected")), default=None),
            },
            "cards": all_cards,
            "timeline": build_timeline(all_cards),
            # Retrieval provenance: the exact openCypher that built this page.
            "cypher_queries": _cy_log.get() or [],
        }
        _cards_cache["data"] = result
        _cards_cache["ts"] = now
        return result
    except GraphError:
        raise  # the app-level handler logs it and answers 400
    except Exception:  # noqa: BLE001 — do not expose internal error details to the UI
        _log.exception("Unhandled error in /api/cards")
        return JSONResponse({"error": "An internal error has occurred."}, status_code=500)
    finally:
        _cy_log.reset(log_token)


@app.get("/api/provenance/{kind}/{local}")
def provenance(kind: str, local: str):
    """The REAL audit trail behind a learning or decision.

    Given a node (e.g. constraint/CN-xxxx or decision/D-xxxx), trace:
      1. The generating Interaction — author, session, seq, timestamp.
      2. The ordered sequence of sibling graph writes in that same session
         (what the agent recorded just before and after) — the actual
         "what led to the action" trail.
      3. Co-sessioned conversation episodes, clearly labeled as time-
         correlated context (the graph does not assert they caused the write).
    """
    suffix = f"{kind}/{local}"
    gen = q(
        f"MATCH (n) WHERE n.id ENDS WITH $suffix "
        f"OPTIONAL MATCH (n)-[:`{PROV}wasGeneratedBy`]->(i:`{V}Interaction`) "
        f"OPTIONAL MATCH (i)-[:`{PROV}wasAttributedTo`]->(ag) "
        f"OPTIONAL MATCH (i)-[:`{DC}isPartOf`]->(:`{V}Session`)"
        f"-[:`{PROV}wasAttributedTo`]->(sp:`{PROV}Person`) "
        f"OPTIONAL MATCH (ag)-[:`{PROV}actedOnBehalfOf`]->(person) WHERE sp IS NULL "
        f"RETURN i.`{V}session_id` AS session_id, i.`{V}seq` AS seq, "
        f"  i.`{DC}created` AS created, "
        f"  coalesce(ag.`https://schema.org/name`, ag.`{V}name`) AS author, "
        f"  coalesce(sp.`{V}login`, sp.`https://schema.org/name`, "
        f"  person.`{V}login`, person.`https://schema.org/name`) AS operator LIMIT 1",
        {"suffix": suffix},
    )
    if not gen or not gen[0].get("session_id"):
        return {"has_provenance": False, "trail": [], "episodes": []}
    g = gen[0]
    sid, seq = g["session_id"], g.get("seq")

    # Ordered sibling writes in the same session — the recorded reasoning trail.
    # Each interaction links back to the node it created (wasGeneratedBy), so a
    # trail step can be clicked to open that node's full detail.
    trail = q(
        f"MATCH (i:`{V}Interaction`)-[:`{DC}isPartOf`]->(s) WHERE s.id = $sid "
        f"OPTIONAL MATCH (created)-[:`{PROV}wasGeneratedBy`]->(i) "
        f"RETURN i.`{V}seq` AS seq, i.`{DC}description` AS what, "
        f"  i.`{DC}created` AS created, "
        f"  collect(DISTINCT created.id)[0] AS node_id "
        f"ORDER BY seq ASC",
        {"sid": sid},
    )
    this_id = f"{kind}/{local}"
    for t in trail:
        # "store:memory:Constraint" → "Constraint"
        w = (t.get("what") or "")
        t["what"] = w.split(":")[-1].split("#")[-1] if w else w
        nid = t.get("node_id") or ""
        # Expose the short ref (kind/local) the detail endpoint expects.
        t["ref"] = "/".join(nid.split("/")[-2:]) if nid else None
        t["is_this"] = (t.get("seq") == seq) or (t.get("ref") == this_id)

    # Co-sessioned episodes (time-correlated context, not asserted cause).
    episodes = q(
        f"MATCH (e:`{EPISODE}`)-[:`{DC}isPartOf`]->(s) WHERE s.id = $sid "
        f"RETURN e.`{DC}abstract` AS abstract, e.`{DC}description` AS prompt, "
        f"  e.`{DC}created` AS created ORDER BY created ASC LIMIT 12",
        {"sid": sid},
    )

    return {
        "has_provenance": True,
        "author": g.get("author"),
        "operator": g.get("operator"),
        "session": sid.split("/")[-1],
        "seq": seq,
        "created": g.get("created"),
        "trail": trail,
        "episodes": episodes,
    }


# Human-readable label per property IRI, in display order. Anything not listed
# is shown generically (last segment of the IRI).
_FIELD_LABELS = [
    (f"{DC}title", "Title"),
    (f"{V}question", "Question"),
    (f"{V}answer", "Answer"),
    (f"{V}outcome", "Outcome"),
    (f"{V}claim", "Claim"),
    (f"{V}warrant", "Warrant"),
    (f"{V}qualifier", "Confidence"),
    (f"{V}rebuttal", "Rebuttal"),
    (f"{DC}description", "Description"),
    (f"{V}text", "Text"),
    (f"{V}relevance", "Relevance"),
    (f"{V}scope", "Scope"),
    (f"{V}priority", "Priority"),
    (f"{V}body", "Body"),
    (f"{RDFS}label", "Name"),
    (f"{DC}abstract", "Summary"),
    (f"{V}agentResponse", "Agent response"),
]
_SKIP_PROPS = {"id", f"{V}seq", f"{V}session_id"}
# Edges worth surfacing as navigable relations, with friendly labels.
_REL_LABELS = {
    f"{PROV}wasDerivedFrom": "derived from",
    f"{V}rationaleIn": "rationale in",
    f"{IBIS}responds-to": "responds to",
    f"{IBIS}supports": "supports",
    f"{IBIS}opposes": "opposes",
    f"{V}grounds": "grounds",
    f"{V}backs": "backs",
    f"{V}precededBy": "preceded by",
    f"{V}overrides": "overrides",
    f"{V}implements": "implements",
    f"{DC}subject": "about",
}
_TYPE_NAMES = {
    EPISODE: "Episode", CONSTRAINT: "Constraint", DECISION: "Decision",
    PROCEDURE: "Procedure", ISSUE: "Issue", POSITION: "Position",
    ARGUMENT: "Argument", f"{V}Evidence": "Evidence", f"{V}Resource": "Resource",
    f"{V}Task": "Task", f"{V}Project": "Project",
}


def _short_label(iri: str) -> str:
    return iri.split("#")[-1].split("/")[-1] if iri else iri


@app.get("/api/node/{kind}/{local}")
def node_detail(kind: str, local: str):
    """Full detail for any node, for the audit-trail drawer drill-down.

    Returns the node's human-readable fields (in a sensible order) plus its
    outgoing relations as navigable refs — a mini graph explorer.
    """
    suffix = f"{kind}/{local}"
    rows = q(
        f"MATCH (n) WHERE n.id ENDS WITH $suffix "
        f"RETURN labels(n) AS labels, properties(n) AS props LIMIT 1",
        {"suffix": suffix},
    )
    if not rows:
        return JSONResponse({"error": "node not found"}, status_code=404)
    labels, props = rows[0].get("labels") or [], rows[0].get("props") or {}
    type_name = next((_TYPE_NAMES[l] for l in labels if l in _TYPE_NAMES),
                     _short_label(labels[0]) if labels else "Node")

    # Ordered, labeled fields.
    fields, seen = [], set()
    for iri, label in _FIELD_LABELS:
        if iri in props and props[iri] not in (None, ""):
            fields.append({"label": label, "value": str(props[iri])})
            seen.add(iri)
    for iri, val in props.items():
        if iri in _SKIP_PROPS or iri in seen or val in (None, ""):
            continue
        if iri == f"{DC}created":
            fields.append({"label": "Created", "value": str(val)[:19].replace("T", " ")})
        else:
            fields.append({"label": _short_label(iri), "value": str(val)})

    # Outgoing relations worth navigating.
    rels = q(
        f"MATCH (n)-[r]->(t) WHERE n.id ENDS WITH $suffix AND t.id IS NOT NULL "
        f"RETURN type(r) AS edge, t.id AS target, labels(t) AS tl "
        f"LIMIT 30",
        {"suffix": suffix},
    )
    relations = []
    for r in rels:
        edge = r.get("edge") or ""
        if edge not in _REL_LABELS:
            continue
        tid = r.get("target") or ""
        tl = r.get("tl") or []
        relations.append({
            "rel": _REL_LABELS[edge],
            "ref": "/".join(tid.split("/")[-2:]),
            "target_type": next((_TYPE_NAMES[l] for l in tl if l in _TYPE_NAMES),
                                _short_label(tl[0]) if tl else "Node"),
        })

    return {"type": type_name, "ref": suffix, "fields": fields, "relations": relations}


# ── Retrieval provenance per card: subgraph + cypher used ────────────────────
# The per-card equivalent of Cousteau's per-answer "🔗 Graph (N nodes)" +
# "📝 Cypher (N)" buttons: given any node the UI shows, return the subgraph
# that informs it ({nodes[], edges[]}, same contract as Cousteau's graph_shape)
# plus the exact openCypher executed to collect it. Every node/edge returned is
# a REAL graph element — nothing inferred or generated.

# Edges surfaced in the inspect subgraph, with friendly verbs. Superset of
# _REL_LABELS: includes provenance + telemetry edges the drawer doesn't list.
_SHAPE_RELS = {
    f"{PROV}wasGeneratedBy": "generated by",
    f"{PROV}wasAttributedTo": "attributed to",
    f"{PROV}actedOnBehalfOf": "on behalf of",
    f"{PROV}wasDerivedFrom": "derived from",
    f"{V}rationaleIn": "rationale in",
    f"{IBIS}responds-to": "responds to",
    f"{IBIS}supports": "supports",
    f"{IBIS}opposes": "opposes",
    f"{V}grounds": "grounds",
    f"{V}backs": "backs",
    f"{V}precededBy": "preceded by",
    f"{V}overrides": "overrides",
    f"{V}implements": "implements",
    f"{DC}isPartOf": "part of",
    f"{V}retrievedInto": "retrieved into",
    f"{DC}subject": "tagged",
    f"{V}status": "status",
}
_SKOS = "http://www.w3.org/2004/02/skos/core#"
_SHAPE_TYPE_EXTRA = {
    f"{V}Interaction": "Interaction", f"{PROV}Person": "Person",
    f"{PROV}SoftwareAgent": "Agent", f"{V}Scope": "Scope",
    f"{V}Session": "Session", f"{V}ProcedureVersion": "Version",
    # skos:Concept is how NeptuneMemory stores tags (TagCreate) and status
    # values — "Tag" is the informative name for what these nodes DO here.
    f"{_SKOS}Concept": "Tag",
}


def _shape_type(labels: list) -> str:
    for l in labels or []:
        if l in _TYPE_NAMES:
            return _TYPE_NAMES[l]
        if l in _SHAPE_TYPE_EXTRA:
            return _SHAPE_TYPE_EXTRA[l]
    return _short_label(labels[0]) if labels else "Node"


def _shape_name(props: dict) -> str:
    for iri in (f"{DC}title", f"{_SKOS}prefLabel", f"{RDFS}label",
                "https://schema.org/name", f"{V}name", f"{V}login",
                f"{V}question", f"{V}claim",
                f"{DC}description", f"{V}text", f"{DC}abstract"):
        v = (props or {}).get(iri)
        if v:
            return _fallback_title(str(v), 50)
    return ""


@app.get("/api/inspect/{kind}/{local}")
def inspect(kind: str, local: str, depth: int = 2):
    """Retrieval provenance for one card: the subgraph that informs it plus the
    exact openCypher executed to collect it.

    Walks real typed edges (both directions) from the node out to `depth` hops,
    restricted to the relation vocabulary the showcase understands
    (_SHAPE_RELS) so the picture stays meaningful rather than exploding into
    every episode in a session. Returns Cousteau's graph_shape contract:
    {nodes: [{id,label,name,is_this}], edges: [{source,target,type}]} +
    cypher_queries. Read-only.
    """
    depth = max(1, min(int(depth or 2), 3))  # clamp: 1..3 hops
    suffix = f"{kind}/{local}"
    log_token = _cy_log.set([])
    try:
        _cy_stage.set("resolve")
        root = q(
            f"MATCH (n) WHERE n.id ENDS WITH $suffix "
            f"RETURN n.id AS id, labels(n) AS labels, properties(n) AS props LIMIT 1",
            {"suffix": suffix})
        if not root:
            return JSONResponse({"error": "node not found"}, status_code=404)
        root_id = root[0]["id"]
        nodes = {root_id: {"id": suffix, "label": _shape_type(root[0]["labels"]),
                           "name": _shape_name(root[0]["props"]), "is_this": True}}
        edges, edge_seen = [], set()
        rel_iris = list(_SHAPE_RELS)

        frontier = [root_id]
        for hop in range(depth):
            if not frontier:
                break
            _cy_stage.set(f"hop-{hop + 1}")
            rows = q(
                "UNWIND $ids AS nid MATCH (n {id: nid}) "
                "MATCH (n)-[r]-(m) WHERE type(r) IN $rels AND m.id IS NOT NULL "
                "RETURN n.id AS nid, type(r) AS rel, "
                "  (startNode(r) = n) AS outgoing, "
                "  m.id AS mid, labels(m) AS ml, properties(m) AS mp "
                "LIMIT 120",
                {"ids": frontier, "rels": rel_iris})
            nxt = []
            for r in rows:
                mid = r["mid"]
                if mid not in nodes:
                    label = _shape_type(r.get("ml"))
                    nodes[mid] = {"id": "/".join(mid.split("/")[-2:]),
                                  "label": label,
                                  "name": _shape_name(r.get("mp")), "is_this": False}
                    # Hub nodes (containers + shared tags) are shown but not
                    # expanded — walking through a Session/Project/Tag would
                    # pull in every sibling that shares it, diluting "what
                    # informs this card" into "everything nearby".
                    if label not in ("Session", "Project", "Scope", "Tag"):
                        nxt.append(mid)
                src, tgt = (r["nid"], mid) if r.get("outgoing") else (mid, r["nid"])
                key = (src, tgt, r["rel"])
                if key not in edge_seen:
                    edge_seen.add(key)
                    edges.append({"source": "/".join(src.split("/")[-2:]),
                                  "target": "/".join(tgt.split("/")[-2:]),
                                  "type": _SHAPE_RELS.get(r["rel"], _short_label(r["rel"]))})
            frontier = nxt
        _cy_stage.set("")
        return {"ref": suffix, "depth": depth,
                "graph_shape": {"nodes": list(nodes.values()), "edges": edges},
                "cypher_queries": _cy_log.get() or []}
    except GraphError:
        raise  # the app-level handler logs it and answers 400
    except Exception:  # noqa: BLE001
        _log.exception("Unhandled error in /api/inspect/%s/%s", kind, local)
        return JSONResponse({"error": "internal server error"}, status_code=500)
    finally:
        _cy_log.reset(log_token)


# ── Value loop 1: annotations — "was it USEFUL?", not just "was it used?" ────
# Retrieval telemetry proves memory was pulled into context; ratings close the
# loop on whether it helped. Reads aggregate real oa:Annotation nodes; writes
# go through the production AnnotationCreate tool (same code path agents use),
# attributed to showcase-wiki on behalf of the human operator.
_OA = "http://www.w3.org/ns/oa#"
_SCHEMA = "https://schema.org/"
OA_ANNOTATION = f"{_OA}Annotation"
OA_HAS_TARGET = f"{_OA}hasTarget"
OA_BODY_VALUE = f"{_OA}bodyValue"
SCHEMA_RATING = f"{_SCHEMA}ratingValue"


def _ratings_by_target() -> dict:
    """Aggregate ratings per annotated node: {full_iri: {avg, count}}.

    `avg` is None when a target's annotations carry no ratingValue at all.
    An AnnotationCreate without a rating is legitimate — a comment-only
    annotation — and `avg()` over all-null returns null, so the average must
    be allowed to be absent. It is NOT coerced to 0, which would read as
    "rated zero" rather than "not rated"; `count` still reports the
    annotations, because they exist.

    Guarded because this is the whole page's blast radius: a single
    comment-only annotation on an otherwise unrated node used to raise
    TypeError here, 500 /api/cards, and render the entire UI empty.
    """
    rows = q(
        f"MATCH (a:`{OA_ANNOTATION}`)-[:`{OA_HAS_TARGET}`]->(t) "
        f"WHERE t.id IS NOT NULL "
        f"RETURN t.id AS tid, avg(a.`{SCHEMA_RATING}`) AS avg, count(a) AS cnt"
    )
    out = {}
    for r in rows:
        tid = r.get("tid")
        if not tid:
            continue
        av = r.get("avg")
        out[tid] = {"avg": round(av, 1) if av is not None else None,
                    "count": r.get("cnt") or 0}
    return out


from pydantic import BaseModel  # noqa: E402


class RatePayload(BaseModel):
    rating: int
    comment: str | None = None


@app.post("/api/rate/{kind}/{local}")
def rate(kind: str, local: str, payload: RatePayload):
    """Rate a memory 1–5 ('did this actually help?') via the production
    AnnotationCreate tool — full provenance (Interaction, agent, on behalf of
    the human), and the rating feeds GraphSearch ranking. Append-only."""
    if not (1 <= payload.rating <= 5):
        return JSONResponse({"error": "rating must be 1–5"}, status_code=400)
    try:
        import json as _json
        from neptune_memory import server as _srv
        from neptune_memory.graph import _current_login
        comment = (payload.comment or "").strip()[:500] or None
        res = _json.loads(_srv.AnnotationCreate(
            target_id=f"{kind}/{local}", rating=payload.rating,
            comment=comment, context="showcase-ui rating", echo=False))
        if res.get("error"):
            return JSONResponse({"error": res["error"]}, status_code=400)
        _cards_cache["data"] = None  # ratings show on cards — bust the cache
        return {"ok": True, "id": res.get("id"),
                "new_avg_rating": res.get("new_avg_rating"),
                "operator": _current_login()}
    except GraphError:
        raise  # the app-level handler logs it and answers 400
    except Exception:  # noqa: BLE001
        # The rating (an AnnotationCreate write) was lost: log it.
        _log.exception("Unhandled error in /api/rate/%s/%s", kind, local)
        return JSONResponse({"error": "Internal server error."}, status_code=500)


@app.get("/api/annotations/{kind}/{local}")
def annotations(kind: str, local: str):
    """The individual ratings behind a card's average — who, when, why."""
    suffix = f"{kind}/{local}"
    rows = q(
        f"MATCH (a:`{OA_ANNOTATION}`)-[:`{OA_HAS_TARGET}`]->(t) "
        f"WHERE t.id ENDS WITH $suffix "
        f"RETURN a.`{SCHEMA_RATING}` AS rating, a.`{OA_BODY_VALUE}` AS comment, "
        f"  a.`{DC}creator` AS by, a.`{DC}created` AS created "
        f"ORDER BY created DESC LIMIT 50",
        {"suffix": suffix})
    return {"ref": suffix, "ratings": [
        {"rating": r.get("rating"), "comment": r.get("comment"),
         "by": r.get("by"), "created": _date(r.get("created"))} for r in rows]}


# ── Value loop 2: memory moments — retrievals with their origin story ────────

@app.get("/api/moments")
def moments():
    """Retrievals worth telling as stories: each memory that has actually been
    pulled into an agent's context, paired with where it CAME FROM (origin
    project, derived-from deliberation, minting session/date) and where it
    WENT (retrievedInto scopes). Honesty rule, same as the audit trail: the
    graph records that memory was injected/retrieved — it does not assert what
    the agent did next because of it. We show the recorded journey and let the
    reader connect it; we never claim an unrecorded outcome.
    """
    out = []
    for label, kind in ((CONSTRAINT, "Constraint"), (PROCEDURE, "Procedure"),
                        (DECISION, "Decision")):
        rows = q(
            f"MATCH (n:`{label}`) WHERE n.`{INJ_COUNT}` IS NOT NULL "
            f"OPTIONAL MATCH (n)-[:`{PROV}wasGeneratedBy`]->(i:`{V}Interaction`) "
            f"OPTIONAL MATCH (i)-[:`{PROV}wasAttributedTo`]->(ag) "
            f"OPTIONAL MATCH (n)-[:`{PROV}wasDerivedFrom`]->(iss:`{ISSUE}`) "
            f"OPTIONAL MATCH (n)-[:`{DC}isPartOf`]->(proj:`{V}Project`) "
            f"OPTIONAL MATCH (n)-[r:`{V}retrievedInto`]->(sc) "
            f"RETURN n.id AS id, n.`{DC}title` AS title, "
            f"  coalesce(n.`{DC}description`, n.`{V}text`, n.`{V}question`) AS body, "
            f"  n.`{INJ_COUNT}` AS uses, n.`{INJ_LAST}` AS last_used, "
            f"  n.`{V}lastRetrievalSource` AS source, n.`{DC}created` AS born, "
            # Every optional value is aggregated, so the rows group by the
            # node alone: one row per memory, and LIMIT 15 counts memories.
            f"  collect(DISTINCT coalesce(ag.`https://schema.org/name`, ag.`{V}name`)) AS authors, "
            f"  collect(DISTINCT [iss.id, iss.`{DC}title`, coalesce(iss.`{DC}description`, '')]) AS issues, "
            f"  collect(DISTINCT proj.`{RDFS}label`) AS origins, "
            f"  collect(DISTINCT sc.`{RDFS}label`) AS into_scopes "
            f"ORDER BY uses DESC, id LIMIT 15"
        )
        for r in rows:
            into = [s for s in (r.get("into_scopes") or []) if s]
            # collect() has no order: take the smallest of each, so a memory
            # with two authors, Issues or Projects reads the same every time.
            author = min((a for a in r.get("authors") or [] if a), default=None)
            issue = min((i for i in r.get("issues") or [] if i and i[0]), default=None)
            origin = min((o for o in r.get("origins") or [] if o), default=None)
            out.append({
                "kind": kind,
                "ref": "/".join((r.get("id") or "").split("/")[-2:]),
                "title": r.get("title") or _fallback_title(r.get("body") or ""),
                "uses": r.get("uses") or 0,
                "last_used": _date(r.get("last_used")),
                "source": r.get("source"),
                "born": _date(r.get("born")),
                "author": author,
                "origin_project": origin,
                "derived_from": ({"ref": "/".join(issue[0].split("/")[-2:]),
                                  "title": issue[1] or _fallback_title(issue[2] or "")}
                                 if issue else None),
                "into_scopes": into,
                "cross_pollinated": bool(into and origin and
                                         any(s != origin for s in into)),
            })
    out.sort(key=lambda m: m["uses"], reverse=True)
    return {"moments": out, "count": len(out)}


# ── Value loop 3: time-to-outcome — what a Procedure encapsulates ────────────

@app.get("/api/effort")
def effort():
    """The reuse economics of Procedures: how many recorded graph-write steps
    (and how much wall-clock span) went into the session that MINTED each
    procedure, vs. how many times agents have since retrieved it as a ready
    recipe. Honest framing: minting-session size is the recorded investment
    around creation, not a controlled before/after benchmark — and a retrieval
    is a recorded fetch, not a guaranteed execution.
    """
    rows = q(
        f"MATCH (p:`{PROCEDURE}`)-[:`{PROV}wasGeneratedBy`]->(i:`{V}Interaction`)"
        f"-[:`{DC}isPartOf`]->(s) "
        f"MATCH (i2:`{V}Interaction`)-[:`{DC}isPartOf`]->(s) "
        f"OPTIONAL MATCH (p)-[:`{DC}isPartOf`]->(proj:`{V}Project`) "
        f"RETURN p.id AS id, p.`{DC}title` AS title, p.`{DC}created` AS born, "
        f"  p.`{INJ_COUNT}` AS uses, p.`{INJ_LAST}` AS last_used, "
        f"  collect(DISTINCT proj.`{RDFS}label`)[0] AS origin_project, "
        f"  count(DISTINCT i2) AS mint_steps, "
        f"  min(i2.`{DC}created`) AS t0, max(i2.`{DC}created`) AS t1 "
        f"ORDER BY coalesce(p.`{INJ_COUNT}`, 0) DESC, mint_steps DESC LIMIT 30"
    )
    items, total_steps_reused = [], 0
    for r in rows:
        if not r.get("title"):
            continue
        uses = r.get("uses") or 0
        steps = r.get("mint_steps") or 0
        # Wall-clock span of the minting session (hours, best effort).
        span_h = None
        try:
            from datetime import datetime
            t0 = datetime.fromisoformat(str(r["t0"]).replace("Z", "+00:00"))
            t1 = datetime.fromisoformat(str(r["t1"]).replace("Z", "+00:00"))
            span_h = round((t1 - t0).total_seconds() / 3600, 1)
        except (KeyError, TypeError, ValueError):
            pass  # a missing or unparseable timestamp: the span stays unknown
        total_steps_reused += steps * uses
        items.append({
            "ref": "/".join((r.get("id") or "").split("/")[-2:]),
            "title": r.get("title"),
            "born": _date(r.get("born")),
            "origin_project": r.get("origin_project"),
            "mint_steps": steps,
            "mint_span_hours": span_h,
            "uses": uses,
            "last_used": _date(r.get("last_used")),
        })
    return {
        "procedures": items,
        "totals": {
            "procedures_reused": sum(1 for i in items if i["uses"] > 0),
            "recorded_steps_encapsulated": sum(i["mint_steps"] for i in items),
            # steps × retrievals: recorded work made re-runnable, not re-derived
            "steps_times_retrievals": total_steps_reused,
        },
    }


_RUN_WINDOWS = {"7d": 7, "30d": 30, "90d": 90}


def _since(window: str) -> str | None:
    """The UTC start of a window ("7d", "30d", "90d"), or None for "all"."""
    import datetime as _dt
    days = _RUN_WINDOWS.get(window)
    if not days:
        return None
    day = _dt.datetime.now(_dt.timezone.utc).date() - _dt.timedelta(days=days - 1)
    return day.isoformat() + "T00:00:00Z"


@app.get("/api/scope-runs")
def scope_runs_all(window: str = "30d"):
    """Scope runs across every Session, newest first (scope_runs.py: a run is
    a stretch of a Session's turns in one Scope; nothing is stored).

    window: 7d | 30d | 90d | all (default 30d), by the turn's creation time.
    A run that started before the window shows only its turns inside it.
    """
    if window not in _RUN_WINDOWS and window != "all":
        window = "30d"
    runs = _scope_runs.scope_runs(q, since=_since(window))
    return {"window": window, "runs": runs, "summary": _scope_runs.summarize(runs),
            "note": _scope_runs.REQUIREMENT_NOTE}


@app.get("/api/scopes/{scope_id:path}/runs")
def scope_runs_api(scope_id: str):
    """The scope runs in one Scope, newest first. Each run is still numbered
    within its whole Session, so a Session that moved between scopes shows
    where this Scope fell in it."""
    canonical_id = _resolve_id(scope_id)
    runs = _scope_runs.scope_runs(q, scope_iri=canonical_id)
    return {"scope_id": canonical_id, "runs": runs, "sample_size": len(runs),
            "note": _scope_runs.REQUIREMENT_NOTE}


_UNCLASSIFIED = "(unclassified)"


@app.get("/api/task-types")
def task_types_api(scope_id: str = ""):
    """Tasks and Bugs by task type: the Concepts in the task-type facet that
    a task is tagged with (dcterms:subject). A task with no task-type tag
    counts as "(unclassified)" rather than being dropped, and a task with
    two tags counts under both. Optional scope_id keeps the tasks in that
    Scope."""
    params = {"facet": FACET_TASK_TYPE}
    head = f"MATCH (t) WHERE (t:`{MEMORY_TASK}` OR t:`{MEMORY_BUG}`) "
    canonical_id = None
    if scope_id:
        canonical_id = _resolve_id(scope_id)
        head = (f"MATCH (t)-[:`{DCTERMS_IS_PART_OF}`]->({{id: $scope}}) "
                f"WHERE (t:`{MEMORY_TASK}` OR t:`{MEMORY_BUG}`) ")
        params["scope"] = canonical_id
    rows = q(
        head +
        f"OPTIONAL MATCH (t)-[:`{DCTERMS_SUBJECT}`]->(c)-[:`{SKOS_IN_SCHEME}`]->"
        f"(f {{id: $facet}}) "
        f"OPTIONAL MATCH (t)-[:`{DCTERMS_IS_PART_OF}`]->(sc) "
        f"WHERE sc.id CONTAINS '/scope/' "
        f"RETURN t.id AS task, collect(DISTINCT c.`{SKOS_PREF_LABEL}`) AS types, "
        f"  collect(DISTINCT coalesce(sc.`{RDFS}label`, sc.`{DC}title`)) AS scopes",
        params)
    totals: dict = {}
    by_scope: dict = {}
    classified = 0
    for r in rows:
        types = sorted({x for x in r.get("types") or [] if x}) or [_UNCLASSIFIED]
        if types != [_UNCLASSIFIED]:
            classified += 1
        for label in types:
            totals[label] = totals.get(label, 0) + 1
            for name in {x for x in r.get("scopes") or [] if x}:
                by_scope.setdefault(name, {})
                by_scope[name][label] = by_scope[name].get(label, 0) + 1
    total = len(rows)
    return {
        "scope_id": canonical_id,
        "total_tasks": total,
        "classified_tasks": classified,
        "coverage": (classified / total) if total else 0.0,
        "totals": totals,
        "by_scope": by_scope,
        "note": ("Task types come from the task-type tags on Tasks and Bugs. "
                 "Interactive turns carry no task type."),
    }


@app.get("/api/cost")
def cost(window: str = "all", scope_id: str = ""):
    """Cost placeholder (cost.py). Answers available: false until a cost
    source is registered; then the source's table, unchanged in shape."""
    return _cost.report(window=window, scope_id=scope_id or None)


# Friendly type label per tracked node label IRI, for the cross-pollination view.
_XPOLL_KIND = {CONSTRAINT: "Constraint", PROCEDURE: "Procedure", DECISION: "Decision"}


@app.get("/api/crosspollination")
def crosspollination():
    """Where has each learning travelled? Lists retrievedInto edges, comparing a
    node's ORIGIN project against the scope it was pulled INTO. When they differ,
    that's cross-pollination — memory reused beyond its birth project. Covers all
    tracked types (Constraints, Procedures, Decisions). Counts start when
    telemetry began; empty until retrievals happen.
    """
    rows = q(
        f"MATCH (c)-[r:`{V}retrievedInto`]->(into) "
        f"WHERE '{CONSTRAINT}' IN labels(c) OR '{PROCEDURE}' IN labels(c) "
        f"   OR '{DECISION}' IN labels(c) "
        f"OPTIONAL MATCH (c)-[:`{DC}isPartOf`]->(origin:`{V}Project`) "
        f"RETURN c.id AS cid, labels(c) AS labels, c.`{DC}title` AS title, "
        f"  origin.`{RDFS}label` AS origin, into.`{RDFS}label` AS into_name, "
        f"  into.id AS into_id, r.`{V}count` AS count, r.`{V}lastAt` AS last_at, "
        f"  r.`{V}lastRetrievalSource` AS source "
        f"ORDER BY r.`{V}count` DESC"
    )
    edges = []
    rows = _one_row_per(rows, lambda r: (r.get("cid"), r.get("into_id")), ("origin",))
    for r in rows:
        origin, into = r.get("origin"), r.get("into_name")
        kind = next((_XPOLL_KIND[l] for l in (r.get("labels") or [])
                     if l in _XPOLL_KIND), "Memory")
        edges.append({
            "node_id": (r.get("cid") or "").split("/")[-1],
            "constraint_id": (r.get("cid") or "").split("/")[-1],  # back-compat
            "kind": kind,
            "title": r.get("title"),
            "origin_project": origin,
            "into_project": into,
            "count": r.get("count") or 0,
            "last_at": _date(r.get("last_at")),
            "source": r.get("source"),
            # An unknown origin is not evidence of travel (same rule as moments()).
            "is_cross_pollination": bool(into) and bool(origin) and origin != into,
        })
    return {
        "edges": edges,
        "cross_count": sum(1 for e in edges if e["is_cross_pollination"]),
        "tracking": bool(edges),
    }


@app.get("/api/scopes")
def scopes():
    """Project/component scopes for the graph picker (Focus working-sets excluded)."""
    rows = q(
        f"MATCH (n) WHERE n.id CONTAINS '/scope/' AND NOT n:`{V}Focus` "
        f"RETURN n.id AS id, coalesce(n.`{RDFS}label`, n.`{DC}title`) AS name, "
        f"labels(n)[0] AS lab"
    )
    out = []
    for r in rows:
        nid = r.get("id") or ""
        sid = nid.split("/")[-1]
        if not sid.startswith("S-"):
            continue
        out.append({"id": sid, "name": r.get("name") or sid,
                    "kind": _short_label(r.get("lab") or "")})
    out.sort(key=lambda s: s["name"].lower())
    return {"scopes": out}


@app.get("/api/graph")
def graph(scope: str = "", limit: int = 300, episodes: bool = False):
    """Scoped subgraph for the Graph tab (visual explorer of cross-connections +
    mutation-over-time). Returns the scope's KNOWLEDGE nodes — Decisions,
    Constraints, Procedures, the IBIS chain (Issue/Position/Argument/Evidence),
    Resources, Tasks — plus ONE hop of meaningful neighbours, and every edge among
    that set. Episodes are EXCLUDED by default (thousands = hairball); pass
    episodes=true. Each node carries `created` so the client can animate the
    graph growing over time."""
    if not scope:
        return {"scope": "", "nodes": [], "edges": [], "node_count": 0,
                "edge_count": 0, "truncated": False}
    # Same bound idea as /api/inspect's depth: the page asks for 500.
    return _scope_graph(scope, max(1, min(int(limit), _GRAPH_LIMIT_MAX)), episodes)


_GRAPH_LIMIT_MAX = 1000


def _scope_graph(scope: str, limit: int, episodes: bool) -> dict:
    """The body of /api/graph. A GraphError (a malformed scope id, a failed
    query) goes to the app-level handler: a 400."""
    sid = _resolve_id(scope)
    types = [DECISION, CONSTRAINT, PROCEDURE, ISSUE, POSITION, ARGUMENT,
             f"{V}Evidence", f"{V}Resource", f"{V}Task"]
    if episodes:
        types = types + [EPISODE]
    _NAMES = {DECISION: "Decision", CONSTRAINT: "Constraint", PROCEDURE: "Procedure",
              ISSUE: "Issue", POSITION: "Position", ARGUMENT: "Argument",
              f"{V}Evidence": "Evidence", f"{V}Resource": "Resource",
              f"{V}Task": "Task", EPISODE: "Episode"}
    # Neptune openCypher has no `any()` predicate — filter by OR of label
    # predicates, and derive the kind with a CASE rather than labels().
    seed_pred = " OR ".join(f"seed:`{t}`" for t in types)
    nbr_pred = " OR ".join(f"nbr:`{t}`" for t in types)
    kind_case = ("CASE " + " ".join(
        f"WHEN n:`{t}` THEN '{_NAMES.get(t, _short_label(t))}'" for t in types)
        + " ELSE 'Node' END")
    node_rows = q(
        f"MATCH (seed)-[:`{DC}isPartOf`]->(sc) WHERE sc.id = $sid AND ({seed_pred}) "
        f"OPTIONAL MATCH (seed)-[]-(nbr) WHERE ({nbr_pred}) "
        f"UNWIND [seed, nbr] AS n "
        f"WITH DISTINCT n WHERE n IS NOT NULL "
        f"RETURN n.id AS id, {kind_case} AS kind, "
        f"  coalesce(n.`{DC}title`, n.`{V}question`, n.`{V}text`, n.`{RDFS}label`, "
        f"           n.`{DC}abstract`, n.`{DC}description`) AS label, "
        f"  toString(n.`{DC}created`) AS created "
        f"LIMIT $limit",
        {"sid": sid, "limit": int(limit)},
    )

    nodes, idset = [], []
    for r in node_rows:
        nid = r.get("id")
        if not nid:
            continue
        idset.append(nid)
        ref = "/".join(nid.split("/")[-2:])
        lab = (r.get("label") or "").strip()
        nodes.append({
            "ref": ref, "kind": r.get("kind") or "Node",
            "label": (lab[:80] if lab else ref),
            "created": r.get("created") or None,
        })

    # Include the scope itself as the central hub, so EVERY member's isPartOf
    # edge is drawn — otherwise members render as isolated dots even though they
    # all belong to the scope. Adding sid to idset lets the edge query below
    # surface every (member)-[:isPartOf]->(scope) link.
    srow = q(f"MATCH (n) WHERE n.id = $sid "
             f"RETURN coalesce(n.`{RDFS}label`, n.`{DC}title`) AS name", {"sid": sid})
    scope_name = (srow[0].get("name") if srow else None) or scope
    nodes.insert(0, {"ref": "/".join(sid.split("/")[-2:]), "kind": "Scope",
                     "label": scope_name, "created": None})
    idset.append(sid)

    edges = []
    if idset:
        for e in q(
            "MATCH (a)-[r]->(b) WHERE a.id IN $ids AND b.id IN $ids "
            "RETURN a.id AS s, type(r) AS rel, b.id AS t",
            {"ids": idset},
        ):
            s, t, rel = e.get("s"), e.get("t"), e.get("rel") or ""
            if not s or not t or s == t:
                continue
            edges.append({
                "source": "/".join(s.split("/")[-2:]),
                "target": "/".join(t.split("/")[-2:]),
                "rel": _REL_LABELS.get(rel, _short_label(rel)),
            })
    return {"scope": scope, "nodes": nodes, "edges": edges,
            "node_count": len(nodes), "edge_count": len(edges),
            "truncated": len(node_rows) >= int(limit)}


@app.get("/")
def index():
    # The separate v1 page was retired once its remaining exclusive — the
    # openCypher provenance viewer — was ported into the instrument. "/" and
    # "/v2" serve the same page; "/v2" is kept because existing links and
    # docs point at it.
    return FileResponse(_STATIC_DIR / "index-v2.html")


@app.get("/v2")
def index_v2():
    """Editorial-instrument redesign — kept beside / for A/B comparison until
    the launch team signs off (or reverts). No content changes; presentation only."""
    return FileResponse(_STATIC_DIR / "index-v2.html")


@app.get("/graph")
def graph_page():
    """Visual graph explorer — force-directed scoped subgraph with a time
    scrubber to watch the graph grow (nodes/edges revealed by `created`).
    Backed by /api/graph."""
    return FileResponse(_STATIC_DIR / "graph.html")


@app.get("/healthz")
def healthz():
    return {"ok": True, "graph": os.environ["NEPTUNE_GRAPH_ID"]}


# ── Wiki skin ─────────────────────────────────────────────────────────────────
# A parallel projection of the SAME graph at /wiki (every node a page, edges as
# wikilinks, append-only human edits). Registered last so it can reuse this
# module's query helpers and vocabulary. See showcase/wiki.py.
from .wiki import register_wiki  # noqa: E402
register_wiki(app)


# ── Onboarding & configuration health ────────────────────────────────────────
# Not available in this build. The onboarding page (harness health probes and
# the seeding preview/apply) depends on the host and seeding modules
# (neptune_memory.hosts, .seeding, .seed_sources), which are not part of this
# package yet. Every endpoint answers with that message, in the shape the main
# page already renders, rather than failing with an ImportError.

_ONBOARDING_UNAVAILABLE = (
    "Onboarding is not available in this build: the harness health checks and "
    "folder seeding need modules (neptune_memory.hosts, neptune_memory.seeding) "
    "that are not installed.")


def _onboarding_unavailable(**extra) -> JSONResponse:
    return JSONResponse({"available": False, "error": _ONBOARDING_UNAVAILABLE, **extra},
                        status_code=501)


@app.get("/onboarding")
def onboarding_page():
    from fastapi.responses import HTMLResponse
    return HTMLResponse(
        "<!doctype html><meta charset=utf-8><title>Onboarding · NeptuneMemory</title>"
        "<body style=\"font-family:system-ui;max-width:40em;margin:4em auto;line-height:1.5\">"
        "<h1>Onboarding</h1><p>" + _ONBOARDING_UNAVAILABLE + "</p>"
        "<p><a href=\"/\">Back to the showcase</a></p></body>",
        status_code=501)


@app.get("/api/onboarding/health")
def onboarding_health():
    """The health panel's shape with one `unknown` check that says why:
    unknown never reads as healthy."""
    check = {"name": "Onboarding checks", "status": "unknown",
             "detail": _ONBOARDING_UNAVAILABLE, "fix": "", "looked_at": ""}
    return _onboarding_unavailable(
        overall="unknown", completeness=0,
        counts={"ok": 0, "warn": 0, "fail": 0, "unknown": 1, "absent": 0},
        groups=[{"harness": "Onboarding", "checks": [check]}])


@app.get("/api/onboarding/harnesses")
def onboarding_harnesses():
    return _onboarding_unavailable(harnesses=[])


@app.get("/api/onboarding/check-path")
def onboarding_check_path(path: str = ""):
    return _onboarding_unavailable()


@app.post("/api/onboarding/impact")
def onboarding_impact():
    return _onboarding_unavailable()


@app.post("/api/onboarding/seed-preview")
def onboarding_seed_preview():
    return _onboarding_unavailable()


@app.post("/api/onboarding/seed-apply")
def onboarding_seed_apply():
    return _onboarding_unavailable()


app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
