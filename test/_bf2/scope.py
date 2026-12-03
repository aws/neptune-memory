# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``local_graph`` and ``disposable_scope`` (backfill v2 test plan §2.1, §2.2).

Graph-tier tests (``test_bf2_g_*``, ``test_bf2_c_*``, ``test_bf2_e2e_*``) use
ONLY these fixtures to touch the graph, and never wipe it. ``local_graph``
proves the sidecar; ``disposable_scope`` gives each test a fresh project scope
and, at teardown, proves the test changed nothing outside its footprint.

* **Footprint** (§2.2 v1.2/v1.4): the project subtree (``skos:narrower*``
  plus everything ``dcterms:isPartOf`` it, transitively) ∪ every run scope
  whose ``memory:contextScope`` targets a footprint node ∪ every node
  ``isPartOf`` those run scopes ∪ every node with ``iana:version-history`` →
  a footprint node. Bounded walk (``LIMIT 20000``), count asserted below it.
* **Snapshot**: content-addressed — per node ``sha256(sorted(labels) +
  sorted(properties))`` and the set of edge triples. The full scan is allowed
  only because ``local_graph`` proved the sidecar (``LIMIT 200000``).
* **Allowed delta** at teardown: footprint nodes; the ``__execution`` root
  and ``__execution/{YYYY-MM}`` partition scopes ProcedureRun ensures, the
  root -> partition edge, and the partition's ``skos:narrower`` edge to each
  in-footprint run scope; edges whose
  source is inside; Session/Interaction/actor nodes and their edges;
  Episode/ToolAction not ``isPartOf`` another scope; SKOS Concepts in
  ``ALLOWED_TAGS`` and their ``skos:inScheme`` edge.
* **Surface check** over the footprint AND every node the diff
  reports anywhere: labels ⊆ the surface baseline; properties of a known type
  ⊆ ``ia_schema.allowed_properties(type)``, plus the pre-existing
  ``memory:run_claimed`` on a run scope (one with ``memory:contextScope``)
  and ``memory:executionCount`` on a Procedure.
* **Dispatch**: ProcedureRun Submits its tasks and no supervisor runs on a
  G-tier test, so a test that runs one calls ``release_dispatch()``; any
  pending/active entry left for a footprint task is a finding.

Every local-only override here is honoured only when
``graph._is_local_endpoint()`` is true.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import sys
import time
import urllib.request
import uuid
from pathlib import Path

import pytest

_TEST_DIR = Path(__file__).resolve().parents[1]
_ROOT = _TEST_DIR.parent
for _p in (str(_ROOT), str(_TEST_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import _wipe  # noqa: E402
from neptune_memory import graph as _graph  # noqa: E402
from neptune_memory import vocab as V  # noqa: E402
from neptune_memory.ia_schema import allowed_properties  # noqa: E402

FOOTPRINT_LIMIT = 20000
SNAPSHOT_LIMIT = 200000
ROOT_TEST_SCOPE = "__test"

# Design §9.1 D12 (test plan §2.2): the committed v2 tag list
# (neptune_memory/backfill/tags.py): the ten lifecycle tags,
# backfill-manifest, and their broader concept backfill-v2.
from neptune_memory.backfill.tags import ALL_LABELS as _V2_TAGS  # noqa: E402
ALLOWED_TAGS = frozenset(_V2_TAGS)
_FREE_LABELS = {V.MEMORY_SESSION, V.MEMORY_INTERACTION, V.PROV_PERSON, V.PROV_SOFTWARE_AGENT}
#: Parent label -> subtype labels written together with it on one node
#: (bootstrap's rdfs:subClassOf; hooks/tooltrap_stage writes Resource:ToolAction).
_SUBTYPES = {V.MEMORY_RESOURCE: (V.MEMORY_TOOL_ACTION,)}
_TERMINAL = {V.STATUS_DONE, V.STATUS_SUPERSEDED, V.STATUS_FAILED}
_WORKSPACE = V.MEMORY_WORKSPACE
# Written by the existing ProcedureRun (run_key CAS claim, server.py) on run
# scopes but not declared in ia_schema; it predates backfill v2. Allowed on
# run scopes only, never on other nodes.
PRE_EXISTING_RUN_SCOPE_PROPS = frozenset({f"{V.MEMORY}run_claimed"})
# Written by the existing ProcedureRun on the procedure once a run's DAG exists
# (CX Relevance counter memory:executionCount, server.py) but not declared in
# ia_schema. Allowed on that label only.
PRE_EXISTING_LABEL_PROPS = {V.MEMORY_PROCEDURE: frozenset({V.MEMORY_EXECUTION_COUNT})}
_EXECUTION_LABEL = re.compile(r"__execution(/[0-9]{4}-[0-9]{2})?")


class ScopeEscape(AssertionError):
    """A test changed the graph outside its footprint."""


class SurfaceViolation(AssertionError):
    """A node carries a label or property outside the IA surface."""


def _q(cypher: str, params: dict | None = None) -> list:
    return _graph._raw_query(cypher, params or {})


def full_iri(node_id: str) -> str:
    """The full IRI of ``node_id`` (``S-x``, ``scope/S-x`` or a full IRI).

    Graph nodes carry full IRIs in ``id`` while the typed tools reply with
    the compact ``scope/S-…`` form, so a raw ``{id: $x}`` match or an edge
    comparison on the compact form silently matches nothing. Resolved through the graph base (``graph._resolve_id``); anything
    that does not resolve to an http(s) IRI is refused."""
    iri = _graph._resolve_id(node_id)
    if not isinstance(iri, str) or not iri.startswith(("http://", "https://")):
        raise ValueError(f"not a resolvable node id: {node_id!r} -> {iri!r}")
    return iri


def _local_problems() -> list[str]:
    # One implementation with the wipe guard: it checks the client that
    # sends the query, not only the env.
    return _wipe._local_graph_problems()


def _assert_local(query_fn=None) -> None:
    """Refuse unless the graph is the local sidecar, right now.

    Called by ``local_graph`` (session), and again by every ``snapshot()``
    scan and every ``disposable_scope`` setup and teardown: the endpoint can
    change mid-session, so one session check is not enough.
    """
    problems = _local_problems()
    if not problems and not _wipe.sentinel_ids(query_fn or _q):
        problems.append(f"the sidecar sentinel scope ({_wipe.SENTINEL_LABEL!r}) is absent")
    if problems:
        raise RuntimeError("local_graph refused: " + "; ".join(problems))


# ── Surface ─────────────────────────────────────────────────────────────

def surface_labels() -> frozenset:
    """Allowed node labels: the IA's known type labels from vocab."""
    labels = set()
    for name in dir(V):
        val = getattr(V, name)
        if not isinstance(val, str) or "#" not in val and "/" not in val:
            continue
        local = val.rsplit("#", 1)[-1].rsplit("/", 1)[-1]
        if local[:1].isupper() and not local.startswith("status"):
            labels.add(val)
    return frozenset(labels)


def surface_findings(nodes: dict, labels_ok: frozenset, run_scopes=frozenset()) -> list[str]:
    """``nodes``: {id: (labels, props)}. One finding per bad label/property.
    ``run_scopes``: ids that may also carry ``PRE_EXISTING_RUN_SCOPE_PROPS``."""
    out = []
    for nid, (labels, props) in sorted(nodes.items()):
        for lbl in labels:
            if lbl not in labels_ok:
                out.append(f"{nid}: label {lbl} is not in the IA surface")
        for lbl in labels:
            allowed = allowed_properties(lbl)
            if allowed is None:
                continue
            # A subtype's own properties ride on its parent label too: a
            # ToolAction carries both memory:Resource and memory:ToolAction.
            for sub in _SUBTYPES.get(lbl, ()):
                if sub in labels:
                    allowed = allowed | (allowed_properties(sub) or frozenset())
            pre = PRE_EXISTING_LABEL_PROPS.get(lbl, frozenset())
            extra = sorted(k for k in props if k != "id" and k not in allowed
                           and k not in pre
                           and not (nid in run_scopes and k in PRE_EXISTING_RUN_SCOPE_PROPS))
            if extra:
                out.append(f"{nid}: properties {extra} not allowed on {lbl}")
    return out


# ── Snapshot ────────────────────────────────────────────────────────────

def _node_hash(labels, props) -> str:
    body = json.dumps([sorted(labels), sorted((k, json.dumps(v, sort_keys=True, default=str))
                                              for k, v in props.items())])
    return hashlib.sha256(body.encode()).hexdigest()


def snapshot(query_fn=None) -> dict:
    """{"nodes": {id: (hash, labels, props)}, "edges": {(src, type, dst)}}."""
    q = query_fn or _q
    _assert_local(q)  # the full scan is allowed only on the sidecar
    rows = q(f"MATCH (n) RETURN n.id AS id, labels(n) AS l, properties(n) AS p LIMIT {SNAPSHOT_LIMIT}")
    assert len(rows) < SNAPSHOT_LIMIT, "graph larger than the snapshot bound"
    nodes = {}
    for r in rows:
        props = dict(r.get("p") or {})
        nodes[r["id"]] = (_node_hash(r.get("l") or [], props), tuple(sorted(r.get("l") or [])), props)
    erows = q(f"MATCH (a)-[e]->(b) RETURN a.id AS s, type(e) AS t, b.id AS d LIMIT {SNAPSHOT_LIMIT}")
    assert len(erows) < SNAPSHOT_LIMIT, "graph has more edges than the snapshot bound"
    return {"nodes": nodes, "edges": {(r["s"], r["t"], r["d"]) for r in erows}}


def diff(before: dict, after: dict) -> dict:
    b, a = before["nodes"], after["nodes"]
    return {
        "added": sorted(set(a) - set(b)),
        "removed": sorted(set(b) - set(a)),
        "changed": sorted(n for n in set(a) & set(b) if a[n][0] != b[n][0]),
        "edges_added": sorted(after["edges"] - before["edges"]),
        "edges_removed": sorted(before["edges"] - after["edges"]),
    }


# ── Footprint ───────────────────────────────────────────────────────────

def footprint(scope_id: str, query_fn=None) -> set:
    q = query_fn or _q
    scope_id = full_iri(scope_id)  # nodes carry full IRIs
    lim = FOOTPRINT_LIMIT
    sub = {r["id"] for r in q(
        f"MATCH (s {{id: $sid}})-[:`{V.SKOS_NARROWER}`*0..20]->(c) RETURN DISTINCT c.id AS id LIMIT {lim}",
        {"sid": scope_id})}
    fp = set(sub)
    # Everything isPartOf the subtree, transitively (tasks of subtasks, ...).
    frontier = set(sub)
    for _ in range(20):
        if not frontier:
            break
        rows = q(f"MATCH (m)-[:`{V.DCTERMS_IS_PART_OF}`]->(x) WHERE x.id IN $ids "
                 f"RETURN DISTINCT m.id AS id LIMIT {lim}", {"ids": sorted(frontier)})
        new = {r["id"] for r in rows} - fp
        fp |= new
        frontier = new
    # Run scopes whose contextScope targets a footprint node, and their members.
    runs = {r["id"] for r in q(
        f"MATCH (r)-[:`{V.MEMORY_CONTEXT_SCOPE}`]->(x) WHERE x.id IN $ids "
        f"RETURN DISTINCT r.id AS id LIMIT {lim}", {"ids": sorted(fp)})}
    fp |= runs
    frontier = set(runs)
    for _ in range(20):
        if not frontier:
            break
        rows = q(f"MATCH (m)-[:`{V.DCTERMS_IS_PART_OF}`]->(x) WHERE x.id IN $ids "
                 f"RETURN DISTINCT m.id AS id LIMIT {lim}", {"ids": sorted(frontier)})
        new = {r["id"] for r in rows} - fp
        fp |= new
        frontier = new
    # Version nodes of footprint concepts (v1.4, M-2).
    vers = {r["id"] for r in q(
        f"MATCH (v)-[:`{V.IANA_VER_HISTORY}`]->(x) WHERE x.id IN $ids "
        f"RETURN DISTINCT v.id AS id LIMIT {lim}", {"ids": sorted(fp)})}
    fp |= vers
    assert len(fp) < lim, "footprint walk hit its bound"
    return fp


# ── Fixtures ────────────────────────────────────────────────────────────

class LocalGraph:
    def __init__(self, root_scope_id: str, baseline: set):
        self.root_scope_id = full_iri(root_scope_id)
        self.baseline_ids = baseline
        self.query = _q


@pytest.fixture(scope="session")
def local_graph():
    _assert_local()
    ep = os.environ["NEPTUNE_ANALYTICS_ENDPOINT_URL"].rstrip("/")
    with urllib.request.urlopen(f"{ep}/status", timeout=10) as resp:
        assert resp.status == 200, f"sidecar /status answered {resp.status}"
    import neptune_memory.bootstrap as _bs
    _bs.bootstrap(_q)
    _clear_dispatch()
    baseline = {r["id"] for r in _q(f"MATCH (n) RETURN n.id AS id LIMIT {SNAPSHOT_LIMIT}")}
    from neptune_memory import server as _srv
    r = json.loads(_srv.ScopeCreate(ROOT_TEST_SCOPE, kind="workspace", ensure=True))
    assert "id" in r, r
    yield LocalGraph(r["id"], baseline)


def _clear_dispatch() -> None:
    from neptune_memory.dispatch import (list_active, list_pending, unlink_active,
                                         unlink_pending, find_pid, unlink_pid)
    for t in list_pending():
        unlink_pending(t)
    for t in list_active():
        unlink_active(t)
        if find_pid(t):
            unlink_pid(t)


class DisposableScope:
    """The scope handle a graph-tier test receives."""

    def __init__(self, scope_id: str, root_scope_id: str, before: dict):
        # Full IRIs: snapshot edges and footprint ids are full IRIs, so the
        # teardown's own-link exemption and footprint(self.id) compare like
        # with like.
        self.id = full_iri(scope_id)
        self.root_scope_id = full_iri(root_scope_id)
        self.before = before
        self.pgids: list[int] = []
        self.s3_keys = None            # callable -> iterable of s3 URIs written, or None
        self.s3_exists = None          # callable(uri) -> bool, or None
        self.kirocrew_session_dirs: list[Path] = []
        self._kirocrew_before = _kirocrew_listing()
        self.t0 = time.time()

    def register_pgid(self, pgid: int) -> None:
        self.pgids.append(pgid)

    # -- checks -----------------------------------------------------------

    def check(self) -> list[str]:
        """Delta, non-graph, surface and record checks; returns findings."""
        after = snapshot()
        fp = footprint(self.id)
        d = diff(self.before, after)
        nodes = after["nodes"]
        findings = []
        findings += [f"ScopeEscape: {x}" for x in self._escapes(d, fp, nodes, after)]
        labels_ok = surface_labels()
        touched = set(fp) | set(d["added"]) | set(d["changed"])
        surf = {n: (nodes[n][1], nodes[n][2]) for n in touched if n in nodes}
        run_scopes = {s for (s, t, _d) in after["edges"] if t == V.MEMORY_CONTEXT_SCOPE}
        findings += [f"SurfaceViolation: {x}" for x in surface_findings(surf, labels_ok, run_scopes)]
        findings += self._nonce_findings(nodes)
        findings += self._record_findings(fp, nodes, d)
        findings += self._non_graph_findings(fp)
        return findings

    def _escapes(self, d, fp, nodes, after) -> list[str]:
        out = []
        free = set()
        for nid in set(d["added"]) | set(d["changed"]):
            labels = set(nodes[nid][1])
            props = nodes[nid][2]
            if nid in fp:
                continue
            if labels & _FREE_LABELS:
                free.add(nid)
                continue
            if labels & {V.MEMORY_EPISODE, V.MEMORY_TOOL_ACTION}:
                # An Episode in a chat Session and a ToolAction in an Episode
                # (the turn hooks a harness agent runs) stay free:
                # neither a Session nor an Episode is another scope.
                other = [t for (s, t2, t) in after["edges"]
                         if s == nid and t2 == V.DCTERMS_IS_PART_OF and t not in fp
                         and not set(nodes.get(t, ((), (), {}))[1])
                         & {V.MEMORY_SESSION, V.MEMORY_EPISODE}]
                if not other:
                    free.add(nid)
                    continue
            if V.SKOS_CONCEPT in labels and (props.get(V.SKOS_PREF_LABEL) in ALLOWED_TAGS
                                             or props.get(V.RDFS_LABEL) in ALLOWED_TAGS):
                free.add(nid)
                continue
            if _is_execution_scope(labels, props):
                # Allowed node, but NOT free: its edges must match the two
                # __execution narrower rules below, not ride `inside`.
                continue
            out.append(f"{'added' if nid in d['added'] else 'changed'} node {nid} outside the scope")
        # A removed node existed before the test, so it was never this test's.
        for nid in d["removed"]:
            out.append(f"removed node {nid} outside the scope")
        inside = set(fp) | free
        for (s, t, dst) in d["edges_added"]:
            if s in inside:
                continue
            if (s, t, dst) == (self.root_scope_id, V.SKOS_NARROWER, self.id):
                continue  # the scope's own link under the __test root
            if t == V.SKOS_NARROWER and dst in fp and _is_execution_scope(
                    set(nodes.get(s, ((), (), {}))[1]), nodes.get(s, ((), (), {}))[2]):
                continue
            if t == V.SKOS_NARROWER and _is_execution_scope(
                    set(nodes.get(s, ((), (), {}))[1]), nodes.get(s, ((), (), {}))[2]) and \
                    _is_execution_scope(set(nodes.get(dst, ((), (), {}))[1]),
                                        nodes.get(dst, ((), (), {}))[2]):
                continue  # __execution root -> partition
            if t == V.SKOS_IN_SCHEME and s in free:
                continue
            out.append(f"added edge ({s})-[{t}]->({dst}) outside the scope")
        for (s, t, dst) in d["edges_removed"]:
            if s not in inside and dst not in inside:
                out.append(f"removed edge ({s})-[{t}]->({dst}) outside the scope")
        return out

    # The C18 writer token (row 12.11: memory:writerNonce,
    # graph._CREATE_GUARD_NONCE) is removed in the transaction that sets it, so
    # it never survives on a created node. It stays, by design, on the v/1 of
    # the four *Version types (ia_schema allows it only there).
    _NONCE_KEEPERS = frozenset({V.MEMORY_PROC_VER, V.MEMORY_RESOURCE_VER,
                                V.MEMORY_CONSTRAINT_VER, V.MEMORY_DECISION_VER})

    @classmethod
    def _nonce_findings(cls, nodes) -> list[str]:
        token = _graph._CREATE_GUARD_NONCE
        out = []
        for nid, (_h, labels, props) in nodes.items():
            if token in props and not (set(labels) & cls._NONCE_KEEPERS):
                out.append(f"malformed: node {nid} carries the transaction nonce "
                           f"{token} (truncated batch)")
        return out

    def _record_findings(self, fp, nodes, d) -> list[str]:
        out = []
        for nid in fp:
            if nid not in nodes:
                continue
            _h, labels, props = nodes[nid]
            src = props.get(V.DCTERMS_SOURCE)
            if V.MEMORY_RESOURCE in labels and isinstance(src, str) and src.startswith("s3://"):
                if self.s3_exists is not None and not self.s3_exists(src):
                    out.append(f"record {nid}: dcterms:source {src} names no object in FX-S3")
        # A pass record (tag backfill-pass) created with a dcterms:source (G2).
        # The pass's body is its lazy v/1 (ResourceUpdate(content_body,
        # expected_version=0)), whose copy-on-write sets the concept's source
        # to v/1's S3 object: harmless (design §4.6 v3.2 "Pass record - write
        # path"). Created WITH a source shows as a source and no version, or
        # as S3-backed promotion (the latest version has a predecessor).
        if d["added"]:
            rows = _q(f"MATCH (r)-[:`{V.DCTERMS_SUBJECT}`]->(c) WHERE r.id IN $ids "
                      f"AND (c.`{V.SKOS_PREF_LABEL}` = 'backfill-pass' OR c.`{V.RDFS_LABEL}` = 'backfill-pass') "
                      f"OPTIONAL MATCH (r)-[:`{V.IANA_LATEST_VER}`]->(v) "
                      f"OPTIONAL MATCH (v)-[:`{V.IANA_PRED_VER}`]->(p) "
                      f"RETURN r.id AS id, count(DISTINCT v) AS versions, count(DISTINCT p) AS older "
                      f"LIMIT {FOOTPRINT_LIMIT}", {"ids": d["added"]})
            for r in rows:
                src = nodes.get(r["id"], (None, (), {}))[2].get(V.DCTERMS_SOURCE)
                if src and (not r.get("versions") or r.get("older")):
                    out.append(f"record {r['id']}: pass record created with a dcterms:source")
        return out

    def _non_graph_findings(self, fp) -> list[str]:
        out = []
        from neptune_memory.dispatch import list_active, list_pending
        for kind, items in (("pending", list_pending()), ("active", list_active())):
            for t in items:
                if t in fp:
                    out.append(f"dispatch leftover: {kind}/ entry for scope task {t}")
        try:
            from neptune_memory.dispatch import _dispatch_root
            pids = _dispatch_root() / "pids"
            for f in (pids.iterdir() if pids.is_dir() else ()):
                if any(f.name.startswith(_encode(t)) for t in fp):
                    out.append(f"dispatch leftover: pids/{f.name}")
        except Exception:  # noqa: BLE001 — layout differences are not this check's subject
            pass
        if self.s3_keys is not None:
            sources = set(self._footprint_sources(fp))
            for key in self.s3_keys():
                if key not in sources:
                    out.append(f"S3 object {key} is not the dcterms:source of a scope node")
        after_kc = _kirocrew_listing()
        if after_kc is not None and self._kirocrew_before is not None:
            for f in sorted(after_kc - self._kirocrew_before):
                if not any(str(f).startswith(str(d)) for d in self.kirocrew_session_dirs):
                    out.append(f"KIROCREW_HOME changed outside the test's session dir: {f}")
        status_dir = Path(os.environ.get("HOME", "~")).expanduser() / ".local" / "share" / \
            "neptune-memory" / "backfill-status"
        if status_dir.is_dir():
            want = self.id.rsplit("/", 1)[-1].lower().replace("s-", "") + ".json"
            # The status file's own fcntl lock sidecar (local_status._file_lock)
            # stays after a write by design: unlinking a flock
            # file races a waiter. It is this scope's file; another scope's
            # sidecar is still a finding.
            mine = (want, want + ".lock")
            # One directory per graph: look one level down.
            files = [g for f in status_dir.iterdir()
                     for g in (sorted(f.iterdir()) if f.is_dir() and not f.is_symlink() else [f])]
            for f in files:
                if f.name not in mine and not f.name.endswith(want):
                    out.append(f"status dir holds {f.name}, not only this scope's file")
        return out

    def _footprint_sources(self, fp):
        rows = _q(f"MATCH (n) WHERE n.id IN $ids AND n.`{V.DCTERMS_SOURCE}` IS NOT NULL "
                  f"RETURN n.`{V.DCTERMS_SOURCE}` AS s LIMIT {FOOTPRINT_LIMIT}", {"ids": sorted(fp)})
        return [r["s"] for r in rows]

    def release_dispatch(self) -> list[str]:
        """Unlink the pending/ entries of this scope's footprint tasks (what
        ProcedureRun's Submit queued; no supervisor runs on a G-tier test).
        Returns the released task ids. Other scopes' entries are untouched."""
        from neptune_memory import dispatch
        fp = footprint(self.id)
        mine = [t for t in dispatch.list_pending() if t in fp]
        for t in mine:
            dispatch.unlink_pending(t)
        return mine

    # -- teardown -----------------------------------------------------------

    def teardown(self) -> list[str]:
        findings = self.check()
        for pgid in self.pgids:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
        fp = footprint(self.id)
        # Supersede every non-terminal task first, so the next test's
        # supervisor sweep can never claim a leftover.
        rows = _q(f"MATCH (t:`{V.MEMORY_TASK}`) WHERE t.id IN $ids "
                  f"OPTIONAL MATCH (t)-[:`{V.MEMORY_STATUS}`]->(s) RETURN t.id AS id, s.id AS s "
                  f"LIMIT {FOOTPRINT_LIMIT}", {"ids": sorted(fp)})
        live = sorted({r["id"] for r in rows if r.get("s") not in _TERMINAL})
        for tid in live:
            _q(f"MATCH (t {{id: $tid}}) "
               f"OPTIONAL MATCH (t {{id: $tid}})-[old:`{V.MEMORY_STATUS}`]->() DELETE old "
               f"WITH DISTINCT t MATCH (s {{id: $sup}}) CREATE (t)-[:`{V.MEMORY_STATUS}`]->(s)",
               {"tid": tid, "sup": V.STATUS_SUPERSEDED})
        _clear_dispatch()
        ids = sorted(fp)
        if ids:
            _q("MATCH (n) WHERE n.id IN $ids DETACH DELETE n", {"ids": ids})
        return findings


def _encode(task_iri: str) -> str:
    from urllib.parse import quote
    return quote(task_iri, safe="")


def _is_execution_scope(labels, props) -> bool:
    """The ``__execution`` root or an ``__execution/{YYYY-MM}`` partition, as
    server._ensure_execution_root/_partition write them (Workspace + Scope)."""
    lbl = props.get(V.RDFS_LABEL) or ""
    return _WORKSPACE in set(labels) and bool(_EXECUTION_LABEL.fullmatch(lbl))


def _kirocrew_listing():
    home = os.environ.get("KIROCREW_HOME")
    if not home or not Path(home).is_dir():
        return None
    return {p for p in Path(home).rglob("*") if p.is_file()}


def raise_findings(findings: list[str]) -> None:
    """Raise the most specific error for a findings list."""
    if not findings:
        return
    msg = "\n".join(findings)
    if any(f.startswith("ScopeEscape") for f in findings):
        raise ScopeEscape(msg)
    if any(f.startswith("SurfaceViolation") for f in findings):
        raise SurfaceViolation(msg)
    raise AssertionError(msg)


def _disposable_scope(local_graph):
    """The ``disposable_scope`` body, a plain generator so its locality
    re-checks can be unit-tested without a sidecar."""
    from neptune_memory import server as _srv
    _assert_local()  # setup: before the snapshot scan and the ScopeCreate
    before = snapshot()
    r = json.loads(_srv.ScopeCreate(f"t-{uuid.uuid4().hex[:8]}", kind="project", ensure=True,
                                    parent_scope_id=local_graph.root_scope_id))
    assert "id" in r, r
    # The new scope and its parent link are this test's footprint, not a delta.
    scope = DisposableScope(r["id"], local_graph.root_scope_id, before)
    yield scope
    _assert_local()  # teardown: before its scan and its DETACH DELETE
    raise_findings(scope.teardown())


@pytest.fixture
def disposable_scope(local_graph):
    yield from _disposable_scope(local_graph)
