# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""NeptuneMemory Wiki skin — a parallel projection of the same graph.

The Learning Cards UI (app.py, served at `/`) is an editorial *story* view.
This module adds a second lens over the SAME graph and the SAME graph client:
a Karpathy-style wiki where every node is a page and typed edges become
`[[wikilinks]]`. Served at `/wiki` so the two can be compared side by side.

Design stance (see the wiki-vs-cards IBIS issue):
  - The graph stays the system of record. The wiki is a *rendering*, never a store.
  - Reads project the graph down to a spanning tree of pages + links.
  - The wiki is read-only. Agents change Procedures and Constraints through
    the MCP tools (ProcedureUpdate, ConstraintUpdate), which keep the history.
"""
import logging
import os

from fastapi.responses import FileResponse, JSONResponse

# Reuse the cards app's query helper and short vocabulary names.
from .app import (  # noqa: E402
    q, _date, _fallback_title, _STATIC_DIR,
    V, DC, IBIS, RDFS, PROV,
    CONSTRAINT, DECISION, PROCEDURE, ISSUE,
)
from neptune_memory.vocab import (  # noqa: E402
    MEMORY_FOCUS, MEMORY_INTERACTION, MEMORY_LOGIN, MEMORY_SESSION, PROV_PERSON,
    SCHEMA_NAME)

# ProcedureGet reads a Procedure's latest body (S3-tiered bodies included).
from neptune_memory import server as _srv  # noqa: E402
from neptune_memory.graph import GraphError, resolve_id  # noqa: E402

from .scope_runs import scope_predicate  # noqa: E402

import json as _json  # noqa: E402

# A FastAPI app has no .logger (that is Flask); the route handlers log here.
logger = logging.getLogger(__name__)


# ── Page taxonomy ────────────────────────────────────────────────────────────
# Each "kind" (the URL prefix /wiki/<kind>/<local>) maps to a node label and a
# friendly section name. Order here = order in the sidebar.
KINDS = [
    ("constraint", CONSTRAINT, "Constraints", "🛡️"),
    ("procedure",  PROCEDURE,  "Playbooks",   "📋"),
    ("decision",   DECISION,   "Decisions",   "⚖️"),
    ("issue",      ISSUE,      "Deliberations", "🕵️"),
]
_LABEL_BY_KIND = {k: lbl for k, lbl, _, _ in KINDS}

# Edges surfaced as navigable wikilinks, with friendly relation labels.
_REL_LABELS = {
    f"{PROV}wasDerivedFrom": "derived from",
    f"{V}rationaleIn": "rationale in",
    f"{V}overrides": "overrides",
    f"{V}precededBy": "preceded by",
    f"{V}implements": "implements",
    f"{IBIS}responds-to": "responds to",
    f"{IBIS}supports": "supports",
    f"{IBIS}opposes": "opposes",
    f"{DC}subject": "about",
}
_TYPE_KIND = {CONSTRAINT: "constraint", PROCEDURE: "procedure",
              DECISION: "decision", ISSUE: "issue"}


def _ref(node_id: str) -> str:
    """Full IRI -> 'kind/local' the wiki uses in URLs (best-effort)."""
    return "/".join((node_id or "").split("/")[-2:])


def _title_for(kind: str, props: dict) -> str:
    """A scannable page title for any node."""
    t = props.get(f"{DC}title")
    if t:
        return t
    body = (props.get(f"{V}question") or props.get(f"{DC}description")
            or props.get(f"{V}text") or "")
    return _fallback_title(body) if body else _ref_local(props.get("id"))


def _ref_local(node_id: str) -> str:
    return (node_id or "").split("/")[-1]


def _status_name(iri: str) -> str:
    """memory:status-open -> "open" (the status Concepts are vocabulary IRIs)."""
    return iri.rsplit("status-", 1)[-1] if "status-" in iri else _ref_local(iri.split("#")[-1])


# ── Read: index + pages ───────────────────────────────────────────────────────

def wiki_index() -> dict:
    """All pages grouped by kind — the sidebar / table of contents."""
    sections = []
    for kind, label_iri, section, icon in KINDS:
        rows = q(
            f"MATCH (n:`{label_iri}`) "
            f"RETURN n.id AS id, n.`{DC}title` AS title, "
            f"  coalesce(n.`{V}question`, n.`{DC}description`, n.`{V}text`) AS body, "
            f"  n.`{DC}created` AS created "
            f"ORDER BY created DESC"
        )
        pages = []
        for r in rows:
            if not (r.get("title") or r.get("body")):
                continue
            pages.append({
                "ref": _ref(r["id"]),
                "title": r.get("title") or _fallback_title(r.get("body") or ""),
                "created": _date(r.get("created")),
            })
        sections.append({"kind": kind, "section": section, "icon": icon,
                         "count": len(pages), "pages": pages})
    return {"sections": sections, "graph": os.environ["NEPTUNE_GRAPH_ID"]}


def _resolve(kind: str, local: str):
    """Find a node by its 'kind/local' ref in this graph; return
    (node_id, labels, props)."""
    iri = resolve_id(f"{kind}/{local}")  # a malformed ref is a 400
    rows = q(
        "MATCH (n {id: $iri}) "
        "RETURN n.id AS id, labels(n) AS labels, properties(n) AS props LIMIT 1",
        {"iri": iri},
    )
    if not rows:
        return None, None, None
    return rows[0]["id"], rows[0].get("labels") or [], rows[0].get("props") or {}


def _procedure_body(node_id: str) -> str | None:
    """Latest procedure version body (handles S3 tiering) via ProcedureGet."""
    try:
        res = _json.loads(_srv.ProcedureGet(node_id, include_body=True, echo=False))
    except GraphError:
        raise  # the app-level handler logs it and answers 400
    except Exception:  # noqa: BLE001 — show the abstract, but record why
        logger.exception("ProcedureGet failed for %s", node_id)
        return None
    if res.get("error"):
        logger.warning("ProcedureGet failed for %s: %s", node_id, res["error"])
        return None
    return res.get("body")


def wiki_page(kind: str, local: str) -> dict:
    node_id, labels, props = _resolve(kind, local)
    if not node_id:
        return {"error": "not found"}

    # Body text: procedures fetch their versioned body; others use inline props.
    if PROCEDURE in labels:
        body = _procedure_body(node_id) or props.get(f"{DC}abstract") or ""
        fmt = "markdown"
    elif DECISION in labels:
        qn = props.get(f"{V}question") or props.get(f"{DC}description") or ""
        ans = props.get(f"{V}answer") or props.get(f"{V}outcome") or ""
        body = (f"**Question**\n\n{qn}\n\n**Answer**\n\n{ans}" if ans else qn)
        fmt = "markdown"
    else:  # constraint, issue, fallback
        body = (props.get(f"{DC}description") or props.get(f"{V}text")
                or props.get(f"{V}question") or "")
        fmt = "text"

    # Outgoing wikilinks (typed edges -> other pages).
    out = q(
        "MATCH (n {id: $id})-[r]->(t) WHERE t.id IS NOT NULL "
        "RETURN type(r) AS edge, t.id AS target, labels(t) AS tl LIMIT 40",
        {"id": node_id},
    )
    links = []
    for r in out:
        edge = r.get("edge") or ""
        if edge not in _REL_LABELS:
            continue
        tl = r.get("tl") or []
        tkind = next((_TYPE_KIND[l] for l in tl if l in _TYPE_KIND), None)
        if not tkind:
            continue
        links.append({"rel": _REL_LABELS[edge], "ref": _ref(r["target"]),
                      "target_kind": tkind})

    # Backlinks (pages that point here) — the wiki's signature feature.
    back = q(
        f"MATCH (s)-[r]->(n {{id: $id}}) WHERE s.id IS NOT NULL "
        f"RETURN type(r) AS edge, s.id AS src, labels(s) AS sl, "
        f"  coalesce(s.`{DC}title`, s.`{V}question`, s.`{DC}description`) AS stitle "
        f"LIMIT 40",
        {"id": node_id},
    )
    backlinks = []
    for r in back:
        sl = r.get("sl") or []
        skind = next((_TYPE_KIND[l] for l in sl if l in _TYPE_KIND), None)
        if not skind:
            continue
        backlinks.append({
            "rel": _REL_LABELS.get(r.get("edge") or "", "links here"),
            "ref": _ref(r["src"]), "src_kind": skind,
            "title": r.get("stitle") or _ref_local(r.get("src")),
        })

    # Provenance one-liner (who/which agent on behalf of whom).
    prov = q(
        f"MATCH (n {{id: $id}}) "
        f"OPTIONAL MATCH (n)-[:`{PROV}wasGeneratedBy`]->(i:`{MEMORY_INTERACTION}`) "
        f"OPTIONAL MATCH (i)-[:`{PROV}wasAttributedTo`]->(ag) "
        f"OPTIONAL MATCH (i)-[:`{DC}isPartOf`]->(:`{MEMORY_SESSION}`)"
        f"-[:`{PROV}wasAttributedTo`]->(sp:`{PROV_PERSON}`) "
        f"OPTIONAL MATCH (ag)-[:`{PROV}actedOnBehalfOf`]->(p) WHERE sp IS NULL "
        f"RETURN coalesce(ag.`{SCHEMA_NAME}`, ag.`{V}name`) AS author, "
        f"  coalesce(sp.`{MEMORY_LOGIN}`, sp.`{SCHEMA_NAME}`, "
        f"  p.`{MEMORY_LOGIN}`, p.`{SCHEMA_NAME}`) AS operator LIMIT 1",
        {"id": node_id},
    )
    pr = prov[0] if prov else {}

    # Status and scope are edges, not properties (ARCHITECTURE.md): a
    # memory:status edge to a status Concept, dcterms:isPartOf edges to Scopes.
    st = q(
        f"MATCH (n {{id: $id}}) "
        f"OPTIONAL MATCH (n)-[:`{V}status`]->(s) "
        f"OPTIONAL MATCH (n)-[:`{DC}isPartOf`]->(sc) "
        f"WHERE {scope_predicate('sc', exclude=[MEMORY_FOCUS])} "
        f"RETURN collect(DISTINCT s.id) AS statuses, "
        f"  collect(DISTINCT coalesce(sc.`{RDFS}label`, sc.`{DC}title`)) AS scopes",
        {"id": node_id},
    )
    st = st[0] if st else {}
    statuses = sorted(_status_name(s) for s in st.get("statuses") or [] if s)
    scopes = sorted(s for s in st.get("scopes") or [] if s)

    return {
        "ref": f"{kind}/{local}",
        "kind": kind,
        "title": _title_for(kind, props),
        "body": body,
        "format": fmt,
        "scope": ", ".join(scopes) or None,
        "status": ", ".join(statuses) or None,
        "created": _date(props.get(f"{DC}created")),
        "modified": _date(props.get(f"{DC}modified")),
        "author": pr.get("author"),
        "operator": pr.get("operator"),
        "links": links,
        "backlinks": backlinks,
    }


# ── Route registration ─────────────────────────────────────────────────────────

def register_wiki(app):
    """Attach wiki routes to the existing FastAPI app (same server as cards)."""

    @app.get("/wiki")
    def wiki_home():
        return FileResponse(_STATIC_DIR / "wiki.html")

    @app.get("/api/wiki/index")
    def api_wiki_index():
        try:
            return wiki_index()
        except GraphError:
            raise  # the app-level handler answers 400, like every other route
        except Exception:  # noqa: BLE001
            logger.exception("Unhandled error in /api/wiki/index")
            return JSONResponse({"error": "Internal server error"}, status_code=500)

    @app.get("/api/wiki/page/{kind}/{local}")
    def api_wiki_page(kind: str, local: str):
        try:
            page = wiki_page(kind, local)
            if "error" in page:
                return JSONResponse(page, status_code=404)
            return page
        except GraphError:
            raise  # the app-level handler answers 400, like every other route
        except Exception:  # noqa: BLE001
            logger.exception("Unhandled error in /api/wiki/page/%s/%s", kind, local)
            return JSONResponse({"error": "Internal server error"}, status_code=500)
