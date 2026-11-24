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
  - Writes are APPEND-ONLY and route through the production typed tools so every
    invariant (provenance, versioning, validation, embeddings) is preserved:
      * Procedure edit  -> ProcedureUpdate(body=...) mints a NEW version,
        chaining the predecessor. The old version is kept.
      * Constraint "enhance" -> a NEW superseding Constraint linked to the old
        via memory:overrides + memory:precededBy. The original is never mutated.
  - Edits are attributed to a `showcase-wiki` SoftwareAgent acting on behalf of
    the human operator ($USER / NEPTUNE_MEMORY_USER). The operator is read from
    the writing Session's wasAttributedTo -> Person edge (legacy data falls back
    to the old agent actedOnBehalfOf edge). So a human edit is as traceable as an
    agent write.
"""
import logging
import os

from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse

# The wiki server writes on behalf of the human, through a dedicated agent
# identity so provenance reads cleanly ("showcase-wiki on behalf of vjservin").
# setdefault so an explicit env still wins; must run before the first write.
os.environ.setdefault("NEPTUNE_MEMORY_AGENT_NAME", "showcase-wiki")

# Reuse the cards app's vocabulary + query helper (single source of truth).
from .app import (  # noqa: E402
    q, _date, _fallback_title, _STATIC_DIR,
    V, DC, IBIS, RDFS, PROV,
    EPISODE, CONSTRAINT, DECISION, PROCEDURE, ISSUE, POSITION, ARGUMENT,
)

# Production typed write tools — same code path the MCP agents use.
from neptune_memory import server as _srv  # noqa: E402
from neptune_memory.graph import GraphError, _current_login  # noqa: E402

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
_EDITABLE = {"procedure", "constraint"}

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
                "editable": kind in _EDITABLE,
            })
        sections.append({"kind": kind, "section": section, "icon": icon,
                         "count": len(pages), "pages": pages})
    return {"sections": sections, "graph": os.environ["NEPTUNE_GRAPH_ID"],
            "operator": _current_login(), "can_edit": True}


def _resolve(kind: str, local: str):
    """Find a node by 'kind/local' suffix; return (node_id, labels, props)."""
    suffix = f"{kind}/{local}"
    rows = q(
        f"MATCH (n) WHERE n.id ENDS WITH $suffix "
        f"RETURN n.id AS id, labels(n) AS labels, properties(n) AS props LIMIT 1",
        {"suffix": suffix},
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
        f"MATCH (n)-[r]->(t) WHERE n.id ENDS WITH $suffix AND t.id IS NOT NULL "
        f"RETURN type(r) AS edge, t.id AS target, labels(t) AS tl LIMIT 40",
        {"suffix": f"{kind}/{local}"},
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
        f"MATCH (s)-[r]->(n) WHERE n.id ENDS WITH $suffix AND s.id IS NOT NULL "
        f"RETURN type(r) AS edge, s.id AS src, labels(s) AS sl, "
        f"  coalesce(s.`{DC}title`, s.`{V}question`, s.`{DC}description`) AS stitle "
        f"LIMIT 40",
        {"suffix": f"{kind}/{local}"},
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
        f"MATCH (n) WHERE n.id ENDS WITH $suffix "
        f"OPTIONAL MATCH (n)-[:`{PROV}wasGeneratedBy`]->(i:`{V}Interaction`) "
        f"OPTIONAL MATCH (i)-[:`{PROV}wasAttributedTo`]->(ag) "
        f"OPTIONAL MATCH (i)-[:`{DC}isPartOf`]->(:`{V}Session`)"
        f"-[:`{PROV}wasAttributedTo`]->(sp:`{PROV}Person`) "
        f"OPTIONAL MATCH (ag)-[:`{PROV}actedOnBehalfOf`]->(p) WHERE sp IS NULL "
        f"RETURN coalesce(ag.`https://schema.org/name`, ag.`{V}name`) AS author, "
        f"  coalesce(sp.`{V}login`, sp.`https://schema.org/name`, "
        f"  p.`{V}login`, p.`https://schema.org/name`) AS operator LIMIT 1",
        {"suffix": f"{kind}/{local}"},
    )
    pr = prov[0] if prov else {}

    # Status and scope are edges, not properties (ARCHITECTURE.md): a
    # memory:status edge to a status Concept, dcterms:isPartOf edges to Scopes.
    st = q(
        f"MATCH (n {{id: $id}}) "
        f"OPTIONAL MATCH (n)-[:`{V}status`]->(s) "
        f"OPTIONAL MATCH (n)-[:`{DC}isPartOf`]->(sc) WHERE sc.id CONTAINS '/scope/' "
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
        "editable": kind in _EDITABLE,
        # The editor sends this back as expected_version (no blind writes).
        "version": _current_version(node_id) if kind in _EDITABLE else None,
    }


# ── Write: append-only edits through production tools ──────────────────────────

def edit_procedure(local: str, body: str, expected_version: int) -> dict:
    """Enhance a Procedure: mint a NEW version (old kept). Human-attributed.
    ``expected_version`` is the version the editor loaded; a stale one fails
    with version_conflict and writes nothing."""
    node_id, labels, _ = _resolve("procedure", local)
    if not node_id or PROCEDURE not in labels:
        return {"error": "procedure not found"}
    res = _json.loads(_srv.ProcedureUpdate(node_id, expected_version, body=body,
                                           echo=False))
    if "error" in res:
        return {"error": res["error"], "current_version": res.get("current_version")}
    return {"ok": True, "ref": f"procedure/{local}",
            "operator": _current_login(),
            "message": "New version created. Previous version retained."}


def enhance_constraint(local: str, text: str, expected_version: int) -> dict:
    """Enhance a Constraint: ConstraintUpdate mints a NEW version of the same
    constraint and keeps the previous one in its version history. A stale
    ``expected_version`` fails with version_conflict and writes nothing."""
    node_id, labels, _ = _resolve("constraint", local)
    if not node_id or CONSTRAINT not in labels:
        return {"error": "constraint not found"}
    res = _json.loads(_srv.ConstraintUpdate(node_id, expected_version, text=text,
                                            echo=False))
    if "error" in res:
        return {"error": res["error"], "current_version": res.get("current_version")}
    return {"ok": True, "ref": f"constraint/{local}",
            "operator": _current_login(),
            "message": "New version created. Previous version retained."}


def _current_version(node_id: str) -> int:
    """The version an edit must name as expected_version (0 = unversioned)."""
    rows = [{"id": node_id}]
    _srv._annotate_current_version(rows)
    return int(rows[0].get("current_version") or 0)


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

    @app.post("/api/wiki/page/{kind}/{local}/edit")
    async def api_wiki_edit(kind: str, local: str, request: Request):
        if kind not in _EDITABLE:
            return JSONResponse({"error": f"{kind} pages are not editable"}, status_code=400)
        # request.json() ignores Content-Type. Requiring application/json means
        # a browser can send this only after a CORS preflight, which the app
        # never answers, so a form or text/plain POST from another site fails
        # even where the browser sends no Origin header.
        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return JSONResponse({"error": "the request body must be application/json"},
                                status_code=415)
        try:
            payload = await request.json()
        except ValueError:  # json.JSONDecodeError, and a body that is not UTF-8
            payload = None
        if not isinstance(payload, dict):
            return JSONResponse({"error": "the request body must be a JSON object"},
                                status_code=400)
        body = payload.get("body")
        if not isinstance(body, str) or not body.strip():
            return JSONResponse({"error": "body is required"}, status_code=400)
        text = body.strip()
        expected = payload.get("expected_version")
        if isinstance(expected, bool) or not isinstance(expected, int) or expected < 0:
            return JSONResponse({"error": "expected_version is required: reload the "
                                          "page and edit again"}, status_code=400)
        try:
            if kind == "procedure":
                result = edit_procedure(local, text, expected)
            else:  # constraint
                result = enhance_constraint(local, text, expected)
            status = 200 if result.get("ok") else 400
            return JSONResponse(result, status_code=status)
        except GraphError:
            raise  # the app-level handler answers 400, like every other route
        except Exception:  # noqa: BLE001
            logger.exception("Unhandled error in /api/wiki/page/%s/%s/edit", kind, local)
            return JSONResponse({"error": "Internal server error"}, status_code=500)
