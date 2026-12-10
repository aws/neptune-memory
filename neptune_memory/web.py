# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Linked data browser for NeptuneMemory.

Single faceted browse page with type/status/scope/tag dimensions.
Entity dereference with linked metadata. Vector search.

    python -m neptune_memory.web
"""
import os, re as _re, sys
from collections import defaultdict
from html import escape, unescape
from urllib.parse import quote, urlencode

from fastapi import FastAPI, Query
from fastapi.responses import Response, RedirectResponse

from neptune_memory.graph import (
    _describe, _graph_endpoint, _vlp_query_read, _resolve_id,
    _display_name_coalesce, _compact_iri, _embed, GraphError,
    _s3_client, _LOCAL_PREFIX_MAP,
)
from neptune_memory.server import MAX_SCOPE_DEPTH
from neptune_memory.vocab import (
    MEMORY_TASK, MEMORY_DECISION, MEMORY_PROCEDURE,
    MEMORY_RESOURCE, MEMORY_CONSTRAINT, MEMORY_EVIDENCE,
    MEMORY_BODY, MEMORY_AGENT_RESP_URI,
    IBIS_ISSUE, IBIS_POSITION, IBIS_ARGUMENT,
    PROV_PERSON, PROV_SOFTWARE_AGENT, ORG_ORGANIZATION,
    DCTERMS_CREATED, DCTERMS_IS_PART_OF, DCTERMS_SUBJECT, RDFS_LABEL,
    DCTERMS_SOURCE, IANA_LATEST_VER,
    MEMORY_STATUS, SKOS_PREF_LABEL, SKOS_CONCEPT, SKOS_CONCEPT_SCHEME,
    SKOS_IN_SCHEME, SKOS_NARROWER, OA_ANNOTATION,
)

app = FastAPI(title="NeptuneMemory Linked Data", docs_url=None, redoc_url=None, openapi_url=None)

@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'self'; img-src 'self'"
    return response
XHTML_CT = "application/xhtml+xml; charset=utf-8"

# ── Type facet model ──────────────────────────────────────────────────────
_TYPE_GROUPS = [
    ("Deliberation", [
        ("Issues", IBIS_ISSUE), ("Positions", IBIS_POSITION),
        ("Arguments", IBIS_ARGUMENT), ("Evidence", MEMORY_EVIDENCE),
    ]),
    ("Work", [
        ("Tasks", MEMORY_TASK), ("Decisions", MEMORY_DECISION),
        ("Constraints", MEMORY_CONSTRAINT), ("Procedures", MEMORY_PROCEDURE),
        ("Resources", MEMORY_RESOURCE), ("Annotations", OA_ANNOTATION),
    ]),
]
_ACTOR_TYPES = [
    ("People", PROV_PERSON), ("Agents", PROV_SOFTWARE_AGENT),
    ("Organizations", ORG_ORGANIZATION),
]
_LABEL_BY_IRI = {iri: lbl for _, ts in _TYPE_GROUPS for lbl, iri in ts}
_LABEL_BY_IRI.update({iri: lbl for lbl, iri in _ACTOR_TYPES})
_IRI_BY_COMPACT = {_compact_iri(iri): iri for iri in _LABEL_BY_IRI}

def _fetch_s3_body(s3_uri: str) -> str | None:
    """Fetch content from an S3 URI. Returns None on failure."""
    if not s3_uri or not s3_uri.startswith("s3://"):
        return None
    parts = s3_uri[5:].split("/", 1)
    if len(parts) < 2 or not parts[1]:
        return None
    try:
        from neptune_memory.graph import _timed_s3
        with _timed_s3():
            obj = _s3_client().get_object(Bucket=parts[0], Key=parts[1])
            return obj["Body"].read().decode("utf-8")
    except Exception as exc:
        print(f"Web: S3 fetch failed for {s3_uri}: {exc}", file=sys.stderr)
        return None

def _fetch_procedure_body(proc_iri: str) -> str | None:
    """Follow latest-version edge, fetch full body from S3 if tiered."""
    rows = _vlp_query_read(
        f"MATCH (p {{id: $pid}})-[:`{IANA_LATEST_VER}`]->(v) "
        f"RETURN v.`{DCTERMS_SOURCE}` AS source, "
        f"v.`{MEMORY_BODY}` AS body",
        {"pid": proc_iri})
    if not rows:
        return None
    s3_uri = rows[0].get("source") or ""
    if not s3_uri.startswith("s3://"):
        return rows[0].get("body")
    return _fetch_s3_body(s3_uri)


def _fetch_resource_body(resource_iri: str) -> str | None:
    """Follow latest-version edge for a resource, fetch body from S3.
    Falls back to concept node source for unversioned resources."""
    rows = _vlp_query_read(
        f"MATCH (r {{id: $rid}})-[:`{IANA_LATEST_VER}`]->(v) "
        f"RETURN v.`{DCTERMS_SOURCE}` AS source, "
        f"v.`{MEMORY_BODY}` AS body",
        {"rid": resource_iri})
    if not rows:
        # Unversioned resource — check concept node source directly
        r_rows = _vlp_query_read(
            f"MATCH (r {{id: $rid}}) RETURN r.`{DCTERMS_SOURCE}` AS source",
            {"rid": resource_iri})
        if r_rows and r_rows[0].get("source", "").startswith("s3://"):
            return _fetch_s3_body(r_rows[0]["source"])
        return None
    s3_uri = rows[0].get("source") or ""
    if not s3_uri.startswith("s3://"):
        return rows[0].get("body")
    return _fetch_s3_body(s3_uri)

def _fetch_episode_s3_fields(iri: str) -> dict[str, str]:
    """Fetch tiered episode fields (humanInput, agentResponse) from S3."""
    rows = _vlp_query_read(
        f"MATCH (e {{id: $eid}}) "
        f"RETURN e.`{DCTERMS_SOURCE}` AS h_uri, "
        f"e.`{MEMORY_AGENT_RESP_URI}` AS a_uri",
        {"eid": iri})
    if not rows:
        return {}
    result = {}
    h_uri = rows[0].get("h_uri") or ""
    a_uri = rows[0].get("a_uri") or ""
    if h_uri:
        body = _fetch_s3_body(h_uri)
        if body:
            result["humanInput"] = body
    if a_uri:
        body = _fetch_s3_body(a_uri)
        if body:
            result["agentResponse"] = body
    return result

_ID_RE = _re.compile(
    r'^(' + '|'.join(_re.escape(p) for p in
        sorted(_LOCAL_PREFIX_MAP, key=len, reverse=True))
    + r')[0-9a-fA-F]{6,}$')

def _short_id(iri: str) -> str | None:
    """Extract short ID (e.g. 'PR-0000f001') from a full IRI, or None.

    Works on both full IRIs (splits on last '/') and bare IDs.
    Returns None for IRIs whose local name doesn't match the hex ID pattern.
    """
    tail = iri.rsplit("/", 1)[-1] if "/" in iri else iri
    return tail if _ID_RE.match(tail) else None

def _looks_like_id(q: str) -> bool:
    """True if q (after stripping whitespace) matches an entity ID pattern.

    Requires the hex suffix after the prefix to avoid false positives
    on natural language like 'T-shirt' or 'E-commerce'.
    """
    return bool(_ID_RE.match(q.strip()))

def _resolve_type(t: str) -> str:
    """Accept compact (memory:Task) or full IRI. Returns None if unknown."""
    iri = _IRI_BY_COMPACT.get(t, t if t in _LABEL_BY_IRI else None)
    if iri and "`" in iri:
        return None  # Defense-in-depth: reject backticks to prevent Cypher injection
    return iri

# ── Query engine ──────────────────────────────────────────────────────────

def _build_base(type_iri=None, status=None, scope=None, tag=None):
    """Build MATCH clauses for active filters. Returns (cypher, params)."""
    parts = []
    params = {}
    if type_iri:
        parts.append(f"MATCH (n:`{type_iri}`)")
    else:
        parts.append("MATCH (n) WHERE n.id IS NOT NULL")
    if status:
        parts.append(f"MATCH (n)-[:`{MEMORY_STATUS}`]->(st_f) WHERE st_f.`{SKOS_PREF_LABEL}` = $status")
        params["status"] = status
    if scope:
        parts.append(f"MATCH (sc_anc)-[:`{SKOS_NARROWER}`*0..5]->(sc_desc) WHERE sc_anc.id = $scope "
                     f"MATCH (n)-[:`{DCTERMS_IS_PART_OF}`]->(sc_desc)")
        params["scope"] = scope
    if tag:
        parts.append(f"MATCH (n)-[:`{DCTERMS_SUBJECT}`]->(tg_f) WHERE tg_f.`{SKOS_PREF_LABEL}` = $tag")
        params["tag"] = tag
    return " WITH n ".join(parts), params


def _results(type_iri=None, status=None, scope=None, tag=None, limit=25, offset=0):
    """Paginated results + total count. Returns (rows, has_next, total)."""
    base, p = _build_base(type_iri, status, scope, tag)
    pag_params = {**p, "_offset": offset, "_limit": limit + 1}
    rows = _vlp_query_read(
        f"{base} OPTIONAL MATCH (n)-[:`{MEMORY_STATUS}`]->(st_d) "
        f"WITH DISTINCT n, st_d "
        f"RETURN n.id AS id, labels(n) AS labels, "
        f"{_display_name_coalesce('n')} AS name, "
        f"n.`{DCTERMS_CREATED}` AS created, "
        f"st_d.`{SKOS_PREF_LABEL}` AS status "
        f"ORDER BY n.`{DCTERMS_CREATED}` DESC SKIP $_offset LIMIT $_limit",
        pag_params)
    has_next = len(rows) > limit
    # Total count (no pagination params)
    cnt_rows = _vlp_query_read(f"{base} RETURN count(DISTINCT n) AS cnt", p)
    total = cnt_rows[0]["cnt"] if cnt_rows else 0
    return rows[:limit], has_next, total


def _facet_data(type_iri=None, status=None, scope=None, tag=None):
    """ALL facet counts + scope tree in ONE UNION ALL query.

    Returns dict with keys: type_counts, status_counts, scope_counts,
    tag_counts, scope_tree, scope_names.
    """
    # Each facet dimension excludes ITS OWN filter so counts reflect
    # what you'd get by switching that facet value (standard faceted search).
    base_no_type, p_no_type = _build_base(None, status, scope, tag)
    base_no_status, p_no_status = _build_base(type_iri, None, scope, tag)
    base_no_scope, p_no_scope = _build_base(type_iri, status, None, tag)
    base_no_tag, p_no_tag = _build_base(type_iri, status, scope, None)

    unions = []
    # Type counts (exclude type filter)
    unions.append(
        f"{base_no_type} WITH n UNWIND labels(n) AS lbl "
        f"RETURN 'type' AS dim, lbl AS val, NULL AS facet, NULL AS facet_id, count(*) AS cnt")
    # Status counts (exclude status filter)
    unions.append(
        f"{base_no_status} WITH n MATCH (n)-[:`{MEMORY_STATUS}`]->(st) "
        f"RETURN 'status' AS dim, st.`{SKOS_PREF_LABEL}` AS val, NULL AS facet, NULL AS facet_id, count(DISTINCT n) AS cnt")
    # Tag counts (exclude tag filter)
    unions.append(
        f"{base_no_tag} WITH n MATCH (n)-[:`{DCTERMS_SUBJECT}`]->(tg:`{SKOS_CONCEPT}`)"
        f"-[:`{SKOS_IN_SCHEME}`]->(cs:`{SKOS_CONCEPT_SCHEME}`) "
        f"WHERE cs.`{RDFS_LABEL}` IS NOT NULL "
        f"RETURN 'tag' AS dim, tg.`{SKOS_PREF_LABEL}` AS val, cs.`{RDFS_LABEL}` AS facet, cs.id AS facet_id, count(DISTINCT n) AS cnt")
    # Scope member counts — recursive (includes descendants)
    unions.append(
        f"{base_no_scope} WITH n MATCH (n)-[:`{DCTERMS_IS_PART_OF}`]->(desc) "
        f"MATCH (s)-[:`{SKOS_NARROWER}`*0..5]->(desc) "
        f"WHERE s.`{RDFS_LABEL}` IS NOT NULL "
        f"RETURN 'scope' AS dim, COALESCE(s.id, s.`~id`) AS val, s.`{RDFS_LABEL}` AS facet, NULL AS facet_id, count(DISTINCT n) AS cnt")
    # Scope tree edges (use COALESCE for nodes missing .id)
    unions.append(
        f"MATCH (p)-[:`{SKOS_NARROWER}`]->(c) "
        f"RETURN 'tree' AS dim, COALESCE(p.id, p.`~id`) AS val, COALESCE(c.id, c.`~id`) AS facet, NULL AS facet_id, 0 AS cnt")
    # Scope names (include all nodes in the hierarchy)
    unions.append(
        f"MATCH (s) WHERE s.`{RDFS_LABEL}` IS NOT NULL "
        f"AND (()-[:`{SKOS_NARROWER}`]->(s) OR (s)-[:`{SKOS_NARROWER}`]->()) "
        f"RETURN 'sname' AS dim, COALESCE(s.id, s.`~id`) AS val, s.`{RDFS_LABEL}` AS facet, NULL AS facet_id, 0 AS cnt")

    # Merge params — each sub-query uses a different subset but param names
    # don't collide (status, scope, tag are the only named params).
    merged_params = {**p_no_type, **p_no_status, **p_no_scope, **p_no_tag}

    rows = _vlp_query_read(" UNION ALL ".join(unions), merged_params or None)

    # Parse results
    type_counts = {}
    status_counts = {}
    scope_counts = {}  # {scope_id: (name, member_count)}
    tag_counts = {}    # {facet_name: (scheme_iri, [(tag, cnt)])}
    tree_edges = {}    # {parent_id: [child_id, ...]}
    scope_names = {}   # {scope_id: name}

    _tag_tmp = defaultdict(lambda: [None, []])

    for r in rows:
        d = r["dim"]
        if d == "type":
            type_counts[r["val"]] = r["cnt"]
        elif d == "status" and r["val"]:
            status_counts[r["val"]] = r["cnt"]
        elif d == "tag" and r["val"]:
            _tag_tmp[r["facet"]][0] = r["facet_id"]
            _tag_tmp[r["facet"]][1].append((r["val"], r["cnt"]))
        elif d == "scope" and r["val"]:
            scope_counts[r["val"]] = (r["facet"], r["cnt"])
        elif d == "tree":
            tree_edges.setdefault(r["val"], []).append(r["facet"])
        elif d == "sname":
            scope_names[r["val"]] = r["facet"]

    tag_counts = {k: (v[0], sorted(v[1], key=lambda x: -x[1])) for k, v in _tag_tmp.items()}

    return {
        "type_counts": type_counts,
        "status_counts": status_counts,
        "scope_counts": scope_counts,
        "tag_counts": tag_counts,
        "tree_edges": tree_edges,
        "scope_names": scope_names,
    }


def _scope_ancestors(scope_id):
    """Path from root to scope_id via skos:narrower."""
    rows = _vlp_query_read(
        f"MATCH path = (root)-[:`{SKOS_NARROWER}`*1..{MAX_SCOPE_DEPTH}]->(target) "
        f"WHERE target.id = $sid AND NOT ()-[:`{SKOS_NARROWER}`]->(root) "
        f"RETURN [n IN nodes(path) | n.id] AS ids, "
        f"[n IN nodes(path) | n.`{RDFS_LABEL}`] AS names",
        {"sid": scope_id})
    if rows:
        return [(i, n) for i, n in zip(rows[0]["ids"], rows[0]["names"]) if i is not None]
    return []

# ── HTML helpers ──────────────────────────────────────────────────────────

_CSS = """\
body{font-family:system-ui,-apple-system,sans-serif;max-width:72em;
  margin:0 auto;padding:0 1em 3em;color:#1a1a1a;background:#fdfdfd}
nav{background:#f0f2f5;padding:.5em 1em;margin:0 -1em 1.5em;
  border-bottom:2px solid #d0d0d0;font-size:.92em}
nav a{color:#0969da;text-decoration:none;font-weight:700}
h1{font-size:1.4em;margin:.6em 0 .2em}
h2{font-size:1.05em;margin-top:1.2em;border-bottom:1px solid #ddd;padding-bottom:.2em}
h3{font-size:.95em;margin:.8em 0 .2em;color:#333}
dl{margin:.5em 0}dt{font-weight:600;color:#444;margin-top:.4em}
dd{margin:0 0 .2em 1.5em}
table{border-collapse:collapse;width:100%;margin:.5em 0}
td,th{border:1px solid #d0d0d0;padding:.35em .5em;text-align:left;vertical-align:top}
th{background:#f0f2f5;font-weight:600}
a{color:#0969da;text-decoration:none}a:hover{text-decoration:underline}
.meta{color:#555;font-size:.9em}
.iri{font-family:monospace;font-size:.85em;background:#f0f0f0;
  padding:.1em .3em;border-radius:3px;word-break:break-all}
.badge{display:inline-block;padding:.1em .4em;border-radius:3px;
  font-size:.85em;font-weight:600;margin-right:.2em}
.badge-status{background:#ddf4dd;color:#1a7f37}
.badge-tag{background:#dbeafe;color:#1d4ed8}
.badge-type{background:#f3e8ff;color:#7c3aed}
form.search{margin:.6em 0}
form.search input[type=text]{padding:.3em .5em;width:100%;max-width:100%;
  border:1px solid #ccc;border-radius:3px;font-size:.95em;box-sizing:border-box}
form.search input[type=submit]{padding:.3em .7em;background:#0969da;color:#fff;
  border:none;border-radius:3px;cursor:pointer;margin-top:.3em}
.error{color:#b91c1c}
.cnt{color:#888;font-size:.85em}
ul.rl{list-style:none;padding:0}
ul.rl li{padding:.3em 0;border-bottom:1px solid #eee}
.fbox{background:#f8f9fa;border:1px solid #e0e0e0;border-radius:4px;
  padding:.4em .7em;margin:.4em 0}
.fbox summary{font-weight:600;font-size:.95em;cursor:pointer;color:#333}
.fv{list-style:none;padding:0;margin:.2em 0}
.fv li{margin-bottom:.15em}
.fv .active{font-weight:700}
.fv .indent{padding-left:1.2em}
.fv .d1{padding-left:1.2em}.fv .d2{padding-left:2.4em}.fv .d3{padding-left:3.6em}
.fv .d4{padding-left:4.8em}.fv .d5{padding-left:6em}
.clear{font-size:.85em;color:#666}
.layout{display:flex;gap:1.5em;align-items:flex-start}
.facets{flex:0 0 17em;min-width:14em}
.results{flex:1 1 auto;min-width:0}
"""

_NAV = '<nav><a href="/">NeptuneMemory</a></nav>\n'


@app.get("/style.css")
def stylesheet():
    return Response(content=_CSS, media_type="text/css")


def _xhtml(title, body, status_code=200):
    return Response(content=(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN" '
        '"http://www.w3.org/TR/xhtml1/DTD/xhtml1-strict.dtd">\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="en" lang="en">\n'
        f'<head><title>{_esc(title)} \u2014 NeptuneMemory</title>\n'
        '<link rel="stylesheet" type="text/css" href="/style.css" /></head>\n'
        f'<body>{_NAV}{body}'
        f'<hr /><p class="meta">NeptuneMemory</p>'
        f'</body></html>'
    ), media_type=XHTML_CT, status_code=status_code)


def _esc(s):
    """Escape for XHTML, handling pre-escaped data from the graph."""
    return escape(unescape(str(s))) if s else ""


def _link(iri, label=None):
    if not iri: return _esc(label or "?")
    return f'<a href="/entity?iri={quote(str(iri), safe="")}">{_esc(label or iri)}</a>'

def _badge(text, cls):
    return f'<span class="badge {cls}">{_esc(text)}</span>'

def _trunc(s, n=100):
    return s[:n-1] + "\u2026" if s and len(s) > n else (s or "")

def _burl(**kw):
    """Build XHTML-safe browse URL. None values omitted. Uses / as base."""
    clean = {k: v for k, v in kw.items() if v is not None}
    if not clean: return "/"
    return "/?" + urlencode(clean).replace("&", "&amp;")

def _validate_iri(iri):
    try:
        ep = _graph_endpoint()
        if not ep: raise ValueError
    except Exception:
        return "Graph endpoint not configured"
    # Accept graph-local IRIs and vocabulary IRIs (materialized as nodes)
    if iri.startswith(ep + "/") or iri.startswith("http://") or iri.startswith("https://"):
        return None
    return f"Not a valid IRI: {iri}"

# ── Facet sidebar renderer ────────────────────────────────────────────────

def _render_facets(type_iri, status, scope, tag):
    """Render the full facet sidebar. Uses single _facet_data() query."""
    fd = _facet_data(type_iri, status, scope, tag)
    parts = ['<div class="facets">\n']
    parts.append(
        '<form class="search" action="/" method="get">'
        '<input type="text" name="q" placeholder="Search\u2026" />'
        '<input type="submit" value="Go" /></form>\n')

    ct = _compact_iri(type_iri) if type_iri else None

    def _sec(title, subtitle, tip, content, is_open=False):
        op = ' open="open"' if is_open else ""
        sub = f' <span class="meta">({_esc(subtitle)})</span>' if subtitle else ""
        return f'<details class="fbox"{op}><summary title="{_esc(tip)}">{_esc(title)}{sub}</summary>\n{content}</details>\n'

    # — Type —
    tc = fd["type_counts"]
    type_items = ""
    for gname, types in _TYPE_GROUPS:
        gi = []
        for lbl, iri in types:
            cnt = tc.get(iri, 0)
            if cnt == 0 and iri != type_iri: continue
            cls = ' class="active"' if iri == type_iri else ""
            gi.append(f'<li><a href="{_burl(type=_compact_iri(iri), status=status, scope=scope, tag=tag)}"{cls}>{_esc(lbl)}</a> <span class="cnt">({cnt})</span></li>')
        if gi:
            type_items += f'<strong>{_esc(gname)}</strong><ul class="fv">{"".join(gi)}</ul>'
    if type_iri:
        type_items += f'<p class="clear"><a href="{_burl(status=status, scope=scope, tag=tag)}">clear type</a></p>'
    parts.append(_sec("Type", "what kind of entity", "Filter by entity type", type_items, is_open=True))

    # — Status —
    sc = fd["status_counts"]
    if sc:
        items = '<ul class="fv">'
        if status:
            items += f'<li class="clear"><a href="{_burl(type=ct, scope=scope, tag=tag)}">all</a></li>'
        for val, cnt in sorted(sc.items(), key=lambda x: -x[1]):
            cls = ' class="active"' if val == status else ""
            items += f'<li><a href="{_burl(type=ct, status=val, scope=scope, tag=tag)}"{cls}>{_esc(val)}</a> <span class="cnt">({cnt})</span></li>'
        items += '</ul>'
        parts.append(_sec("Status", "lifecycle state", "Filter by lifecycle status", items, is_open=bool(status)))

    # — Scope (hierarchical, children/members counts) —
    tree = fd["tree_edges"]
    snames = fd["scope_names"]
    scounts = fd["scope_counts"]  # {scope_id: (name, member_count)}
    ancestors = _scope_ancestors(scope) if scope else []
    ancestor_ids = {a[0] for a in ancestors}

    # Find roots (in tree as parents but not as any child)
    all_children = {c for kids in tree.values() for c in kids}
    roots = sorted(
        [(pid, snames.get(pid, "?")) for pid in tree if pid not in all_children],
        key=lambda x: x[1])

    def _render_scope_node(sid, depth, auto_depth=2, _visited=None):
        if _visited is None: _visited = set()
        if sid in _visited or depth > 10: return ""
        _visited.add(sid)
        out = ""
        children = sorted(
            [(cid, snames.get(cid, "?")) for cid in tree.get(sid, [])],
            key=lambda x: x[1])
        for cid, cname in children:
            if cid in _visited: continue
            is_active = cid == scope
            is_ancestor = cid in ancestor_ids
            mc = scounts.get(cid, (cname, 0))[1]
            cc = len(tree.get(cid, []))
            if mc == 0 and cc == 0 and not is_active and not is_ancestor: continue
            expand = is_active or is_ancestor or depth < auto_depth
            dcls = f" d{min(depth, 5)}" if depth > 0 else ""
            cls = f' class="active{dcls}"' if is_active else (f' class="{dcls.strip()}"' if dcls else "")
            count_str = f'{cc}/{mc}' if cc > 0 else str(mc)
            out += f'<li{cls}><a href="{_burl(type=ct, status=status, scope=cid, tag=tag)}">{_esc(cname)}</a> <span class="cnt">({count_str})</span></li>'
            if expand:
                out += _render_scope_node(cid, depth + 1, auto_depth, _visited)
        return out

    if roots:
        items = '<ul class="fv">'
        if scope:
            items += f'<li class="clear"><a href="{_burl(type=ct, status=status, tag=tag)}">all</a></li>'
        for rid, rname in roots:
            is_active = rid == scope
            is_ancestor = rid in ancestor_ids
            mc = scounts.get(rid, (rname, 0))[1]
            cc = len(tree.get(rid, []))
            if mc == 0 and cc == 0 and not is_active and not is_ancestor: continue
            cls = ' class="active"' if is_active else ""
            count_str = f'{cc}/{mc}' if cc > 0 else str(mc)
            items += f'<li><a href="{_burl(type=ct, status=status, scope=rid, tag=tag)}"{cls}>{_esc(rname)}</a> <span class="cnt">({count_str})</span></li>'
            items += _render_scope_node(rid, 1, auto_depth=2)
        items += '</ul>'
        parts.append(_sec("Scope", "project structure",
                          "Filter by scope. Counts show children/members.",
                          items, is_open=bool(scope)))

    # — Actors —
    actor_items = []
    for lbl, iri in _ACTOR_TYPES:
        cnt = tc.get(iri, 0)
        if cnt == 0 and iri != type_iri: continue
        cls = ' class="active"' if iri == type_iri else ""
        actor_items.append(f'<li><a href="{_burl(type=_compact_iri(iri), status=status, scope=scope, tag=tag)}"{cls}>{_esc(lbl)}</a> <span class="cnt">({cnt})</span></li>')
    if actor_items:
        parts.append(_sec("Actors", "people, agents, teams",
                          "Filter by participant type",
                          f'<ul class="fv">{"".join(actor_items)}</ul>',
                          is_open=type_iri in {iri for _, iri in _ACTOR_TYPES}))

    # — Tag facets —
    _FACET_TIPS = {
        "domain": ("subject area", "Filter by technical domain or subject area"),
        "task-type": ("kind of activity", "Filter by work activity type"),
        "lifecycle": ("development phase", "Filter by lifecycle phase"),
    }
    for facet_name, (scheme_iri, tags) in sorted(fd["tag_counts"].items()):
        subtitle, tip = _FACET_TIPS.get(facet_name, ("classification", "Classification tags"))
        scheme_link = f'<a href="/entity?iri={quote(str(scheme_iri), safe="")}" title="{_esc(tip)}">{_esc(facet_name)}</a>' if scheme_iri else _esc(facet_name)
        items = '<ul class="fv">'
        if tag and tag in dict(tags):
            items += f'<li class="clear"><a href="{_burl(type=ct, status=status, scope=scope)}">all</a></li>'
        for tval, tcnt in tags[:15]:
            cls = ' class="active"' if tval == tag else ""
            items += f'<li><a href="{_burl(type=ct, status=status, scope=scope, tag=tval)}"{cls}>{_esc(tval)}</a> <span class="cnt">({tcnt})</span></li>'
        items += '</ul>'
        op = ' open="open"' if (tag and tag in dict(tags)) else ""
        sub = f' <span class="meta">({_esc(subtitle)})</span>'
        parts.append(f'<details class="fbox"{op}><summary title="{_esc(tip)}">{scheme_link}{sub}</summary>\n{items}</details>\n')

    parts.append('</div>\n')
    return "".join(parts)
# ── Entity rendering ─────────────────────────────────────────────────────

def _entity_title(cbd):
    types = cbd.get("type", [])
    ts = types[0].split(":")[-1] if types else "Entity"
    for k in ("title", "label", "name", "question", "claim"):
        v = cbd.get(k)
        if v and isinstance(v, str): return f"{ts}: {_trunc(v, 80)}"
    eid = cbd.get("id", "")
    return f"{ts} {eid.rsplit('/', 1)[-1] if '/' in eid else eid}"


def _render_entity(cbd, iri):
    title = _entity_title(cbd)
    skip = {"id", "type", "status", "tags", "edges"}
    types = cbd.get("type", [])

    # Linked badges — each links back to browse filtered
    type_links = " ".join(
        f'<a href="{_burl(type=t)}">{_badge(t, "badge-type")}</a>' for t in types)
    status_link = ""
    if "status" in cbd and types:
        status_link = f'<a href="{_burl(type=types[0], status=cbd["status"])}">{_badge(cbd["status"], "badge-status")}</a>'
    tag_links = " ".join(
        f'<a href="{_burl(tag=t)}">{_badge(t, "badge-tag")}</a>' for t in cbd.get("tags", []))

    desc_keys = {"description", "title", "claim", "question", "answer", "abstract", "warrant", "qualifier", "rebuttal"}
    # For procedures, fetch full body from S3 if tiered
    full_body = None
    if "memory:Procedure" in types:
        full_body = _fetch_procedure_body(iri)
        if full_body:
            desc_keys.add("body")
    if "memory:Resource" in types:
        resource_body = _fetch_resource_body(iri)
        if resource_body:
            full_body = resource_body
            desc_keys.add("body")
    # For episodes, fetch tiered humanInput/agentResponse from S3
    episode_s3 = {}
    if "memory:Episode" in types:
        episode_s3 = _fetch_episode_s3_fields(iri)
        if episode_s3:
            desc_keys.update(episode_s3.keys())
    desc = "".join(
        f"<dt>{_esc(k)}</dt><dd>{_esc(v)}</dd>"
        for k in ("title", "question", "claim", "warrant", "qualifier", "rebuttal", "description", "answer", "abstract")
        if (v := cbd.get(k)) and isinstance(v, str))
    if full_body:
        desc += (f'<dt>body</dt><dd><details><summary>Show full body</summary>'
                 f'<pre style="white-space:pre-wrap">{_esc(full_body)}</pre></details></dd>')
    for label, key in [("humanInput", "humanInput"), ("agentResponse", "agentResponse")]:
        if key in episode_s3:
            desc += (f'<dt>{_esc(label)}</dt><dd><details><summary>Show full {label}</summary>'
                     f'<pre style="white-space:pre-wrap">{_esc(episode_s3[key])}</pre></details></dd>')
    props = "".join(
        f"<dt>{_esc(k)}</dt><dd>{_esc(str(v))}</dd>"
        for k, v in cbd.items() if k not in skip and k not in desc_keys)

    edge_rows = []
    for etype, targets in cbd.get("edges", {}).items():
        for t in targets:
            tid = t.get("id", "")
            nm = _trunc(t.get("name") or (tid.rsplit("/", 1)[-1] if "/" in tid else tid), 100)
            tt = ", ".join(t.get("type", []))
            tn = f' <span class="meta">({_esc(tt)})</span>' if tt else ""
            edge_rows.append(f"<tr><td>{_esc(etype)}</td><td>{_link(tid, nm)}{tn}</td></tr>")
    if not edge_rows:
        edge_rows.append('<tr><td colspan="2"><em>none</em></td></tr>')

    body = (
        f"<h1>{_esc(title)}</h1>\n"
        f'<p>{type_links} {status_link} {tag_links}</p>\n')
    sid = _short_id(iri)
    if sid:
        body += f'<p class="meta">ID: <code>{_esc(sid)}</code></p>\n'
    body += f'<p class="meta">IRI: <span class="iri">{_esc(iri)}</span></p>\n'
    if desc: body += f"<dl>{desc}</dl>\n"
    if props: body += f"<h2>Properties</h2>\n<dl>{props}</dl>\n"
    body += (f"<h2>Relationships</h2>\n<table><tr><th>Edge</th><th>Target</th></tr>\n"
             f"{''.join(edge_rows)}\n</table>")
    return _xhtml(title, body)


# ── Routes ────────────────────────────────────────────────────────────────

@app.get("/health")
def health():
    return Response("ok", media_type="text/plain")


@app.get("/")
def browse(q: str = Query(None), type: str = Query(None),
           status: str = Query(None), scope: str = Query(None),
           tag: str = Query(None),
           limit: int = Query(25, ge=1, le=200),
           offset: int = Query(0, ge=0)):
    """Unified landing page: faceted browse + search."""
    type_iri = _resolve_type(type) if type else None
    if type and type_iri is None:
        return _xhtml("400", '<h1 class="error">400</h1><p>Unknown type: ' + _esc(type) + '</p>', status_code=400)

    # Vector search mode
    if q:
        q = q[:500]  # Cap input length to limit Bedrock cost
        # Exact-match redirect: if query looks like an entity ID, go straight there
        if _looks_like_id(q):
            try:
                resolved = _resolve_id(q.strip())
                if _describe(resolved) is not None:
                    return RedirectResponse(f"/entity?iri={quote(resolved, safe='')}", status_code=303)
            except Exception as exc:
                print(f"ID-redirect failed for {q!r}: {exc}", file=sys.stderr)
        try:
            emb = _embed(q, purpose="query")
            emb_str = "[" + ",".join(str(x) for x in emb) + "]"
            rows = _vlp_query_read(
                f"CALL neptune.algo.vectors.topKByEmbedding({emb_str}, {{topK: 20}}) "
                f"YIELD node, score RETURN node.id AS id, labels(node) AS labels, "
                f"{_display_name_coalesce('node')} AS name, score ORDER BY score ASC")
        except Exception:
            return _xhtml("Search error",
                '<p class="error">Search unavailable. Please try again later.</p>')
        items = "".join(
            '<li>' + " ".join(_badge(_compact_iri(l), "badge-type")
                for l in (r["labels"] or []) if not l.startswith("~"))
            + " " + _link(r.get("id"), _trunc(r["name"] or "?", 100)) + '</li>'
            for r in rows)
        sidebar = (
            '<div class="facets">\n'
            '<form class="search" action="/" method="get">'
            f'<input type="text" name="q" value="{_esc(q)}" />'
            '<input type="submit" value="Go" /></form>\n'
            f'<p><a href="/">Clear search</a></p>\n'
            '</div>\n')
        body = (
            f'<div class="layout">\n{sidebar}'
            f'<div class="results">\n'
            f'<h1>Search: {_esc(_trunc(q, 40))}</h1>\n'
            f'<p class="cnt">{len(rows)} results</p><ul class="rl">{items}</ul>\n'
            f'</div>\n</div>')
        return _xhtml(f"Search: {q}", body)

    # Faceted browse mode
    rows, has_next, total = _results(type_iri, status, scope, tag, limit, offset)

    sidebar = _render_facets(type_iri, status, scope, tag)

    items = []
    for r in rows:
        lbl = [_compact_iri(l) for l in (r["labels"] or []) if not l.startswith("~")]
        ct = _compact_iri(type_iri) if type_iri else None
        tb = " ".join(_badge(l, "badge-type") for l in lbl if l != ct) if not type_iri else ""
        sb = _badge(r["status"], "badge-status") if r.get("status") else ""
        nm = _trunc(r["name"] or (r["id"].rsplit("/", 1)[-1] if r.get("id") and "/" in r["id"] else "?"), 100)
        items.append(f'<li>{sb}{_link(r.get("id"), nm)} {tb}</li>')

    desc_parts = []
    if type: desc_parts.append(_LABEL_BY_IRI.get(type_iri, type))
    if status: desc_parts.append(status)
    if scope:
        anc = _scope_ancestors(scope)
        scope_name = anc[-1][1] if anc and anc[-1][1] else scope.rsplit("/", 1)[-1]
        desc_parts.append(scope_name)
    if tag: desc_parts.append(tag)
    desc = " / ".join(desc_parts) if desc_parts else "All entities"

    pag = ""
    pbase = dict(type=type, status=status, scope=scope, tag=tag,
                 limit=limit if limit != 25 else None)
    if offset > 0:
        pag += f'<a href="{_burl(**pbase, offset=max(0, offset-limit) or None)}">\u2190 Previous</a> '
    if has_next:
        pag += f'<a href="{_burl(**pbase, offset=offset+limit)}">Next \u2192</a>'

    showing = f'{offset+1}\u2013{offset+len(items)}' if items else "none"
    body = (
        f'<div class="layout">\n{sidebar}'
        f'<div class="results">\n'
        f'<h1>{_esc(desc)}</h1>\n'
        f'<p class="cnt">{total} total, showing {showing}</p>\n'
        f'<ul class="rl">{"".join(items)}</ul>\n')
    if pag: body += f'<p>{pag}</p>\n'
    body += '</div>\n</div>'
    return _xhtml(f"NeptuneMemory: {desc}", body)


@app.get("/entity")
def entity(iri: str = Query(...)):
    try:
        iri = _resolve_id(iri)
    except GraphError:
        return _xhtml("400", f'<h1 class="error">400</h1><p>{_esc(f"Not a valid IRI: {iri}")}</p>', status_code=400)
    err = _validate_iri(iri)
    if err:
        return _xhtml("400", f'<h1 class="error">400</h1><p>{_esc(err)}</p>', status_code=400)
    cbd = _describe(iri)
    if cbd is None:
        return _xhtml("404", f'<h1 class="error">404</h1><p>{_esc(iri)}</p>', status_code=404)
    return _render_entity(cbd, iri)


if __name__ == "__main__":
    import uvicorn
    _host = os.environ.get("NEPTUNE_MEMORY_WEB_HOST", "127.0.0.1")
    if _host not in ("127.0.0.1", "::1", "localhost"):
        import sys
        print(f"WARNING: Binding to {_host} exposes the graph browser to the network.", file=sys.stderr)
        print(f"  There is NO authentication. All graph data will be accessible.", file=sys.stderr)
    uvicorn.run(app, host=_host,
        port=int(os.environ.get("NEPTUNE_MEMORY_WEB_PORT", "8787")))
