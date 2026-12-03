# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An in-memory graph + S3 double for the v2 writer and coverage reads (U tier).

Implements ``writer.Store`` with the semantics the real tools have, as far as
the writer relies on them:

* ``create``: explicit ``@id`` only; a second create of an id answers
  ``{"error": "Entity already exists: <id>"}`` as ``server.CreateEntity`` does
  (``duplicate_shape = "raise"`` raises it instead, as a graph call would); every reference target must exist
  (``reference_target_missing``); ``memory:status`` targets are vocabulary
  concepts and always exist;
* ``update_body``: lazy first version only (``expected_version=0``); a pass
  that already has one answers ``version_conflict``;
* ``resolve_issue``: the open -> resolved CAS, ``Issue is not open`` after;
* ``decision_create``: refuses ``chain_incomplete`` unless the Issue is
  resolved, has one adopted Position, an Argument supporting it with a
  warrant, and Evidence grounding that Argument (server.DecisionCreate).

* the attempt fence (design R35), when ``fence`` is set to the test's task
  rows (``{tid: row}``) and the executor armed it (``NM_BF2_FENCE=1``): every
  graph write first checks that the armed task is active with both
  generations equal to the armed one, and raises ``graph.LeaseLost``
  otherwise, writing nothing (``graph._fenced_query``, with the guard always
  run after the Claim: the snapshot window is not modelled).

``read(cypher, params)`` answers the coverage module's query constants by
identity, so the coverage reads run end to end over the same records the
writer wrote. Any other query fails the test. ``calls`` is the tool-call
recorder (tool name + payload, in order).
"""
from __future__ import annotations

import hashlib
import itertools
import os
from typing import Optional

from neptune_memory import graph
from neptune_memory.backfill import coverage as CV
from neptune_memory.vocab import STATUS_ADOPTED, STATUS_OPEN, STATUS_REJECTED, STATUS_RESOLVED

BASE = "https://local.example/"
REFS = ("dcterms:isPartOf", "prov:wasDerivedFrom", "dcterms:subject", "memory:precededBy",
        "memory:status", "ibis:responds-to", "ibis:supports", "ibis:opposes", "memory:grounds",
        # An Argument quoted from a review comment names its author.
        "prov:wasAttributedTo",
        # A follow-up of a linked unit's Issue (cross-source links).
        "ibis:specializes")
TYPES = {"memory:Resource": "Resource", "ibis:Issue": "Issue", "ibis:Position": "Position",
         "ibis:Argument": "Argument", "memory:Evidence": "Evidence", "prov:Person": "Person"}
STATUS_ACTIVE = "http://aws.amazon.com/neptune/memory/vocab#status-active"
#: The actor types server.DecisionCreate's attributed_to accepts.
ACTOR_TYPES = {"Person", "SoftwareAgent", "Organization"}


class GraphError(Exception):
    pass


class MemStore:
    def __init__(self):
        self.nodes: dict = {}
        self.objects: dict = {}
        self.calls: list = []
        self.versions: dict = {}         # pass iri -> s3 uri of v/1
        self.scopes: dict = {}           # parent -> [children]
        self.context: dict = {}          # run scope -> governance scope
        self.influenced: dict = {}       # node -> [interaction descriptions]
        self.torn: set = set()
        self.fail_embed: set = set()     # ids whose create returns embedding_failed
        self.duplicate_shape = "dict"    # "dict" (server.CreateEntity) or "raise"
        self.seq = itertools.count(1)
        self.fence: Optional[dict] = None  # task rows the armed fence checks
        self.reads: list = []
        self.s3_gets = 0

    # ── helpers ──
    def resolve(self, node_id: str) -> str:
        if not node_id or node_id.startswith(("http://", "https://")):
            return node_id
        return BASE + node_id

    def add_scope(self, iri: str, parent: Optional[str] = None) -> str:
        iri = self.resolve(iri)
        self.nodes.setdefault(iri, {"type": "Scope", "props": {}, "edges": {}, "seq": next(self.seq)})
        if parent:
            self.scopes.setdefault(self.resolve(parent), []).append(iri)
        return iri

    def plant(self, iri: str, type_: str, props: dict = None, edges: dict = None) -> str:
        iri = self.resolve(iri)
        self.nodes[iri] = {"type": type_, "props": dict(props or {}),
                           "edges": {k: list(v) for k, v in (edges or {}).items()},
                           "seq": next(self.seq)}
        return iri

    def _edges(self, nid, key):
        return self.nodes.get(nid, {}).get("edges", {}).get(key, [])

    def _tree(self, root, depth=2):
        out, frontier = {root}, {root}
        for _ in range(depth):
            frontier = {c for f in frontier for c in self.scopes.get(f, [])}
            out |= frontier
        return out

    def _fenced(self) -> None:
        """The attempt fence's guard (``graph._FENCE_GUARD``) over ``fence``."""
        if self.fence is None or os.environ.get(graph.FENCE_ENV) != "1":
            return
        row = self.fence.get(os.environ.get(graph.FENCE_TASK_ENV))
        gen = int(os.environ.get(graph.FENCE_GEN_ENV, "0"))
        if not row or row["status"] != STATUS_ACTIVE or row["dispatch_gen"] != gen \
                or row["claimed_gen"] != gen:
            raise graph.LeaseLost("the task's lease was lost; this write was not made")

    # ── Store ──
    def create(self, doc: dict) -> dict:
        self.calls.append(("CreateEntity", doc))
        self._fenced()
        nid = self.resolve(doc["@id"])
        if nid in self.nodes:
            # server.CreateEntity's own shape (@_handle_graph_errors turns the
            # GraphError into a payload); "raise" is a direct graph call's.
            if self.duplicate_shape == "raise":
                raise GraphError(f"Entity already exists: {nid}")
            return {"error": f"Entity already exists: {nid}"}
        edges, props = {}, {}
        for k, v in doc.items():
            if k in ("@id", "@type"):
                continue
            if k in REFS:
                vals = v if isinstance(v, list) else [v]
                vals = [self.resolve(x) for x in vals]
                for t in vals:
                    if k != "memory:status" and t not in self.nodes:
                        raise GraphError(f"reference_target_missing: {nid}")
                edges[k] = vals
            else:
                props[k] = v
        self.nodes[nid] = {"type": TYPES.get(doc["@type"], doc["@type"]), "props": props,
                           "edges": edges, "seq": next(self.seq)}
        out = {"id": nid, "type": doc["@type"]}
        if nid in self.fail_embed:
            out["warning"] = "embedding_failed"
        return out

    def update_body(self, pass_iri: str, body: str) -> dict:
        self.calls.append(("ResourceUpdate", {"id": pass_iri, "content_body": body}))
        self._fenced()
        if pass_iri in self.versions:
            return {"error": "version_conflict: expected v/0, current v/1"}
        uri = f"s3://bucket/{hashlib.sha256(body.encode()).hexdigest()}/body.txt"
        self.objects[uri] = body.encode("utf-8")
        self.versions[pass_iri] = uri
        self.nodes[pass_iri]["props"]["dcterms:source"] = uri
        return {"id": pass_iri, "current_version": 1}

    def body_sha(self, pass_iri: str) -> Optional[str]:
        rows = self.read(CV.BODY, {"pid": pass_iri})
        if not rows or not rows[0].get("src"):
            return None
        return hashlib.sha256(self.load_json(rows[0]["src"])).hexdigest()

    def body_text(self, pass_iri: str) -> Optional[str]:
        rows = self.read(CV.BODY, {"pid": pass_iri})
        if not rows or not rows[0].get("src"):
            return None
        return self.load_json(rows[0]["src"]).decode("utf-8")

    def upload_json(self, record_id: str, name: str, data: bytes) -> str:
        self.calls.append(("S3Put", {"record": record_id, "name": name}))
        uri = f"s3://bucket/{record_id.rsplit('/', 1)[-1]}/{name}"
        self.objects[uri] = data
        return uri

    def load_json(self, uri: str) -> bytes:
        self.s3_gets += 1
        if uri not in self.objects:
            raise ValueError("no such object")
        return self.objects[uri]

    def record(self, node_id: str):
        rows = self.read(CV.RECORD, {"nid": node_id})
        return dict(rows[0]) if rows else None

    def present(self, ids):
        return {r["id"]: r["torn"] for r in self.read(CV.PRESENT, {"ids": list(ids)})}

    def issue_state(self, issue_iri):
        rows = self.read(CV.POSITIONS, {"iid": issue_iri})
        if not rows:
            return None, None
        st = rows[0]["status"]
        adopted = [p for p, s in rows[0]["positions"] if s == STATUS_ADOPTED]
        return (st.rsplit("status-", 1)[-1] if st else None), (adopted[0] if adopted else None)

    def resolve_issue(self, issue_iri, position_iri):
        self.calls.append(("IBISResolveIssue", {"issue": issue_iri, "position": position_iri}))
        self._fenced()
        n = self.nodes[issue_iri]
        if n["edges"].get("memory:status") != [STATUS_OPEN]:
            return {"error": "Issue is not open (already resolved or superseded)"}
        n["edges"]["memory:status"] = [STATUS_RESOLVED]
        for pid, p in self.nodes.items():
            if p["type"] == "Position" and issue_iri in p["edges"].get("ibis:responds-to", []):
                p["edges"]["memory:status"] = [STATUS_ADOPTED if pid == position_iri else STATUS_REJECTED]
        return {"issue": issue_iri}

    def decisions_for(self, issue_iri):
        return [r["id"] for r in self.read(CV.DECISIONS, {"iid": issue_iri})]

    def decision_create(self, question, answer, issue_iri, scope, attributed_to=None):
        self.calls.append(("DecisionCreate", {"question": question, "answer": answer,
                                              "issue": issue_iri, "scope": scope,
                                              "attributed_to": attributed_to}))
        self._fenced()
        if attributed_to and (attributed_to not in self.nodes
                              or self.nodes[attributed_to]["type"] not in ACTOR_TYPES):
            # server.DecisionCreate: the actor must already exist.
            return {"error": "not_found", "message": "Person, agent or organization not found"}
        iss = self.nodes.get(issue_iri)
        if not iss or iss["edges"].get("memory:status") != [STATUS_RESOLVED]:
            return {"error": "chain_incomplete", "message": "status-open"}
        adopted = [pid for pid, p in self.nodes.items() if p["type"] == "Position"
                   and issue_iri in p["edges"].get("ibis:responds-to", [])
                   and p["edges"].get("memory:status") == [STATUS_ADOPTED]]
        if len(adopted) != 1:
            return {"error": "chain_incomplete", "message": "adopted"}
        args = [aid for aid, a in self.nodes.items() if a["type"] == "Argument"
                and adopted[0] in a["edges"].get("ibis:supports", [])
                and a["props"].get("memory:warrant")]
        evs = [e for e, n in self.nodes.items() if n["type"] == "Evidence"
               and set(n["edges"].get("memory:grounds", [])) & set(args)]
        if not args or not evs:
            return {"error": "chain_incomplete", "message": "argument/evidence"}
        did = self.resolve(f"decision/D-{next(self.seq):08x}")
        self.nodes[did] = {"type": "Decision", "props": {"memory:question": question,
                                                          "memory:answer": answer},
                           "edges": {"memory:rationaleIn": [issue_iri],
                                     "dcterms:isPartOf": [scope],
                                     "memory:status": [STATUS_ACTIVE],
                                     **({"prov:wasAttributedTo": [attributed_to]}
                                        if attributed_to else {})}, "seq": next(self.seq)}
        return {"id": did}

    def person(self, login):
        rows = self.read(CV.PERSON, {"login": login})
        return rows[0]["id"] if rows else None

    def unit_passes(self, unit_iri):
        chains = {}
        CV.newest_passes(self.read, [unit_iri], {}, chains)
        return sorted(chains.get(unit_iri, {}))

    def newest_pass(self, unit_iri):
        return CV.newest_passes(self.read, [unit_iri]).get(unit_iri)

    def by_url(self, project, urls, source_key=None):
        return CV.adoption_map(self.read, project, urls, source_key,
                               load_json=self.load_json, resolve=self.resolve)

    def prior_claims(self, scopes, url, exclude_unit=None):
        return CV.prior_claims(self.read, scopes, url, exclude_unit=exclude_unit)

    def open_issues(self, harvested, unit_iri, tag):
        return CV.open_issues(self.read, harvested, unit_iri, tag)

    def link_targets(self, project, urls):
        return CV.link_targets(self.read, project, urls)

    def linked_claims(self, project, scopes, urls, own="", passes=None):
        return CV.linked_claims(self.read, self.resolve, project, scopes, urls, own,
                                passes=passes)

    def stamped_passes(self, project, urls):
        return CV.stamped_passes(self.read, self.resolve, project, urls)

    def references(self, ids):
        return CV.references(self.read, ids)

    def add_references(self, src, tgts):
        """``ResourceUpdate(references=...)`` as ``GraphStore.add_references``
        sends it: MERGE each edge to an existing Resource target
        other than ``src``, one Interaction stamp when any target matched, no
        new version; fenced like every graph write."""
        self.calls.append(("ResourceUpdate", {"id": src, "references": list(tgts)}))
        self._fenced()
        a = self.nodes.get(src)
        if not a or a["type"] != "Resource":
            return False
        made = [t for t in tgts if t != src and self.nodes.get(t, {}).get("type") == "Resource"]
        if not made:
            return False
        refs = a["edges"].setdefault("dcterms:references", [])
        for t in made:
            if t not in refs:
                refs.append(t)
        self.influenced.setdefault(src, []).append(f"ResourceUpdate references {len(made)}")
        return True

    def _of_unit(self, nid, unit):
        """True when ``nid`` (a claim) derives from ``unit`` through a record
        and a pass (``coverage._OF_OWN_UNIT``)."""
        N = self.nodes

        def derived(x):
            return N.get(x, {}).get("edges", {}).get("prov:wasDerivedFrom", [])
        return any(unit in derived(p) for r in derived(nid) if N.get(r, {}).get("type") == "Resource"
                   for p in derived(r) if N.get(p, {}).get("type") == "Resource")

    # ── reads (coverage query constants) ──
    def read(self, cypher, params):
        self.reads.append(cypher)
        p = params or {}
        N = self.nodes
        if cypher == CV.LINKED_ISSUES:
            out = {}
            for e, n in N.items():
                if n["type"] != "Evidence" or n["props"].get("memory:uri") != p["url"] \
                        or not set(n["edges"].get("dcterms:isPartOf", [])) & set(p["scopes"]):
                    continue
                # Only the Evidence of the linked units' newest stamped passes
                # (``$passes``, through its record).
                if not any(pas in p["passes"] for r in n["edges"].get("prov:wasDerivedFrom", [])
                           if N.get(r, {}).get("type") == "Resource"
                           and r not in p.get("skip", ())
                           for pas in N[r]["edges"].get("prov:wasDerivedFrom", [])
                           if N.get(pas, {}).get("type") == "Resource"):
                    continue
                for a in n["edges"].get("memory:grounds", []):
                    an = N.get(a, {})
                    for pos in an.get("edges", {}).get("ibis:supports", []) + \
                            an.get("edges", {}).get("ibis:opposes", []):
                        for i in N.get(pos, {}).get("edges", {}).get("ibis:responds-to", []):
                            if N.get(i, {}).get("type") == "Issue" \
                                    and not self._of_unit(i, p.get("unit")):
                                st = N[i]["edges"].get("memory:status", [None])
                                out[i] = {"id": i, "question": N[i]["props"].get(
                                    "dcterms:description"), "status": st[0] if st else None}
            return [out[k] for k in sorted(out)]
        if cypher == CV.LINKED_POSITIONS:
            rows = []
            for pid, n in N.items():
                if n["type"] != "Position":
                    continue
                if self._of_unit(pid, p.get("unit")):
                    continue  # the reading unit's own Position
                # Only a Position of ``$passes`` through a record not in
                # ``$skip`` (``coverage.LINKED_POSITIONS``).
                if not any(pas in p["passes"] for r in n["edges"].get("prov:wasDerivedFrom", [])
                           if N.get(r, {}).get("type") == "Resource"
                           and r not in p.get("skip", ())
                           for pas in N[r]["edges"].get("prov:wasDerivedFrom", [])
                           if N.get(pas, {}).get("type") == "Resource"):
                    continue
                for i in n["edges"].get("ibis:responds-to", []):
                    if i not in p["ids"]:
                        continue
                    st = n["edges"].get("memory:status", [None])
                    def ws(edge):
                        return sorted({a["props"].get("memory:warrant") for a in N.values()
                                       if a["type"] == "Argument"
                                       and pid in a["edges"].get(edge, [])
                                       and a["props"].get("memory:warrant")})
                    rows.append({"issue": i, "id": pid, "text": n["props"].get("dcterms:description"),
                                 "status": st[0] if st else None, "warrants": ws("ibis:supports"),
                                 "against": ws("ibis:opposes")})
            return sorted(rows, key=lambda r: (r["issue"], r["id"]))
        if cypher == CV.REFERENCES:
            return [{"src": i, "tgt": t} for i in p["ids"]
                    for t in self._edges(i, "dcterms:references")]
        from neptune_memory.backfill import enrich as EN
        if cypher == EN.HARVESTED:
            kids = [c for c in self.scopes.get(p["project"], [])
                    if N[c]["props"].get("rdfs:label", c.rsplit("/", 1)[-1]) in
                    ("harvested", "S-harv")]
            return [{"id": kids[0]}] if kids else []
        if cypher == EN.TITLES:
            return [{"id": i, "title": N[i]["props"].get("dcterms:title")}
                    for i in p["ids"] if i in N]
        if cypher == EN.NEIGHBOURS:
            out = []
            for i in p["ids"]:
                for t in self._edges(i, "dcterms:references"):
                    out.append({"src": i, "id": t, "url": N[t]["props"].get("dcterms:source")})
                for o, n in N.items():
                    if i in n.get("edges", {}).get("dcterms:references", []):
                        out.append({"src": i, "id": o, "url": n["props"].get("dcterms:source")})
            return out
        from neptune_memory.backfill import link as LK
        if cypher == LK.UNITS:
            tree = self._tree(p["project"])
            rows = sorted(({"id": nid, "url": n["props"].get("dcterms:source"),
                            "description": n["props"].get("dcterms:description")}
                           for nid, n in N.items() if n["type"] == "Resource"
                           and set(n["edges"].get("dcterms:isPartOf", [])) & tree
                           and nid > p["after"]
                           and "nm-unit v2" in (n["props"].get("dcterms:description") or "")),
                          key=lambda r: r["id"])
            return rows[:LK.PAGE]
        if cypher == CV.PRESENT:
            return [{"id": i, "torn": i in self.torn} for i in p["ids"] if i in N]
        if cypher in (CV.RECORDS, CV.RECORD):
            ids = p["ids"] if cypher == CV.RECORDS else [p["nid"]]
            return [{"id": i, "description": N[i]["props"].get("dcterms:description"),
                     "source": N[i]["props"].get("dcterms:source")} for i in ids if i in N]
        if cypher == CV.BODY:
            uri = self.versions.get(p["pid"])
            return [{"src": uri}] if uri else []
        if cypher == CV.PASSES:
            out = []
            for u in p["ids"]:
                for nid, n in N.items():
                    if n["type"] == "Resource" and u in n["edges"].get("prov:wasDerivedFrom", []):
                        out.append({"unit": u, "id": nid,
                                    "description": n["props"].get("dcterms:description"),
                                    "prev": list(n["edges"].get("memory:precededBy", []))})
            return out
        if cypher == CV.ADOPTION:
            tree = self._tree(p["project"])
            out = []
            for nid, n in N.items():
                if n["type"] != "Resource" or not set(n["edges"].get("dcterms:isPartOf", [])) & tree:
                    continue
                src, uri = n["props"].get("dcterms:source"), n["props"].get("memory:uri")
                if src in p["urls"] or uri in p["urls"]:
                    out.append({"id": nid, "source": src, "uri": uri,
                                "description": n["props"].get("dcterms:description")})
            return out
        if cypher in (CV.PRIOR, CV.PRIOR_OTHERS):
            return sorted(({"id": nid, "description": n["props"].get("dcterms:description")}
                           for nid, n in N.items() if n["type"] == "Evidence"
                           and set(n["edges"].get("dcterms:isPartOf", [])) & set(p["scopes"])
                           and n["props"].get("memory:uri") == p["url"]
                           and not (cypher == CV.PRIOR_OTHERS and self._of_unit(nid, p["unit"]))),
                          key=lambda r: r["id"])
        if cypher == CV.OPEN_ISSUES:
            out = []
            for i, n in N.items():
                if n["type"] != "Issue" or p["harvested"] not in n["edges"].get("dcterms:isPartOf", []) \
                        or p["tag"] not in n["edges"].get("dcterms:subject", []) \
                        or n["edges"].get("memory:status") != [p["open"]] \
                        or self._of_unit(i, p["unit"]):
                    continue
                pos = [[q, m["props"].get("dcterms:description")] for q, m in N.items()
                       if i in m["edges"].get("ibis:responds-to", [])]
                out.append({"id": i, "question": n["props"].get("dcterms:description"),
                            "positions": pos or [[None, None]]})
            return sorted(out, key=lambda r: r["id"])
        if cypher == CV.MANIFESTS:
            out = []
            for nid, n in N.items():
                if n["type"] != "Resource" or p["reg"] not in n["edges"].get("prov:wasDerivedFrom", []):
                    continue
                runs = [r for r in n["edges"].get("dcterms:isPartOf", [])
                        if self.context.get(r) == p["project"]]
                if runs:
                    out.append({"id": nid, "description": n["props"].get("dcterms:description"),
                                "source": n["props"].get("dcterms:source"),
                                "created": f"{n['seq']:010d}", "run": runs[0]})
            return sorted(out, key=lambda r: (r["created"], r["id"]), reverse=True)
        if cypher == CV.ORIGIN:
            n = sum(1 for d in self.influenced.get(p["reg"], []) if d.startswith(p["summary"]))
            return [{"n": n}]
        if cypher == CV.ISSUES:
            out = []
            for i in p["ids"]:
                if i not in N or N[i]["type"] != "Issue":
                    continue
                st = (N[i]["edges"].get("memory:status") or [None])[0]
                decs = [[d, (n["edges"].get("memory:status") or [None])[0]] for d, n in N.items()
                        if n["type"] == "Decision" and i in n["edges"].get("memory:rationaleIn", [])]
                out.append({"id": i, "status": st, "decisions": decs or [[None, None]]})
            return out
        if cypher == CV.POSITIONS:
            i = p["iid"]
            if i not in N:
                return []
            st = (N[i]["edges"].get("memory:status") or [None])[0]
            pos = [[pid, (n["edges"].get("memory:status") or [None])[0]] for pid, n in N.items()
                   if i in n["edges"].get("ibis:responds-to", [])]
            return [{"status": st, "positions": pos}]
        if cypher == CV.PERSON:
            return sorted(({"id": nid} for nid, n in N.items() if n["type"] == "Person"
                           and n["props"].get("memory:login") == p["login"]),
                          key=lambda r: r["id"])[:1]
        if cypher == CV.DECISIONS:
            return [{"id": d} for d, n in N.items() if n["type"] == "Decision"
                    and p["iid"] in n["edges"].get("memory:rationaleIn", [])][:2]
        raise AssertionError(f"unexpected read: {cypher[:120]}")

    # ── assertions helpers ──
    def of_type(self, type_):
        return {nid: n for nid, n in self.nodes.items() if n["type"] == type_}

    def tool_names(self):
        return [c[0] for c in self.calls]
