#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Replay audit log entries into a Neptune Analytics graph.

Usage:
    # Prepare: merge and sort multiple audit files
    python3 bin/replay-audit.py --prepare ./recovery-audit/ -o merged.jsonl

    # Replay into the current graph (uses NEPTUNE_GRAPH_ID env)
    python3 bin/replay-audit.py --replay merged.jsonl

    # Dry-run: show what would be replayed without writing
    python3 bin/replay-audit.py --replay merged.jsonl --dry-run

    # Replay only operations within the PITR gap window
    python3 bin/replay-audit.py --replay merged.jsonl --after 2026-04-30T15:00:00Z --before 2026-05-12T03:14:22Z

    # Replay only entries from a specific graph
    python3 bin/replay-audit.py --replay merged.jsonl --graph g-example002

Requires: NEPTUNE_GRAPH_ID, NEPTUNE_ANALYTICS_ENDPOINT_URL in environment.
"""

import argparse, gzip, json, os, sys
from pathlib import Path
from datetime import datetime, timezone

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# --- Operation classification ---

_CREATE_OPS = {
    "TaskCreate", "IBISCreateIssue", "IBISAddPosition", "IBISAddArgument",
    "IBISAddEvidence", "DecisionCreate", "DecisionRecord", "ProcedureCreate", "ResourceCreate",
    "ConstraintAdd", "AnnotationCreate", "TagCreate",
    "ActorCreate", "ScopeCreate", "CreateEntity",
}

_UPDATE_OPS = {
    "TaskUpdate", "DecisionUpdate", "ProcedureUpdate", "ResourceUpdate", "IBISResolveIssue",
}

_EDGE_OPS = {
    "ScopeAddChild", "ScopeRemoveChild", "ScopeAddMember", "ScopeRemoveMember",
    "ActorAddMember", "ActorRemoveMember", "ActorAddChild", "ActorRemoveChild",
}


# ---------------------------------------------------------------------------
# PREPARE: merge and topologically sort audit files
# ---------------------------------------------------------------------------

def prepare(input_dir: str, output_file: str):
    """Merge and topologically sort audit files."""
    entries = []
    input_path = Path(input_dir)

    for gz in input_path.rglob("*.jsonl.gz"):
        with gzip.open(gz, "rt", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        entries.append(json.loads(line))
                    except json.JSONDecodeError:
                        print(f"WARN: skipping corrupt line in {gz}", file=sys.stderr)

    for jl in input_path.rglob("*.jsonl"):
        with open(jl, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        entries.append(json.loads(line))
                    except json.JSONDecodeError:
                        print(f"WARN: skipping corrupt line in {jl}", file=sys.stderr)

    # Filter to successful mutations only
    entries = [e for e in entries if "res" in e and "err" not in e]

    # Build ID creation index
    id_to_idx = {}
    for i, e in enumerate(entries):
        if e["op"] in _CREATE_OPS and "id" in e.get("res", {}):
            id_to_idx[e["res"]["id"]] = i

    # Stable sort by timestamp
    entries.sort(key=lambda e: (e.get("ts", ""), e.get("seq", 0)))

    # Topological sort: iterative fixed-point
    created_so_far = set()
    reordered = []
    deferred = []

    for e in entries:
        req_str = json.dumps(e.get("req", {}))
        missing_deps = any(
            f'"{eid}"' in req_str and eid not in created_so_far
            for eid in id_to_idx
        )
        if missing_deps:
            deferred.append(e)
        else:
            reordered.append(e)
            if e["op"] in _CREATE_OPS and "id" in e.get("res", {}):
                created_so_far.add(e["res"]["id"])

    # Iterative retry until no progress
    while deferred:
        progress = False
        still_deferred = []
        for e in deferred:
            req_str = json.dumps(e.get("req", {}))
            missing = any(
                f'"{eid}"' in req_str and eid not in created_so_far
                for eid in id_to_idx
            )
            if missing:
                still_deferred.append(e)
            else:
                reordered.append(e)
                if e["op"] in _CREATE_OPS and "id" in e.get("res", {}):
                    created_so_far.add(e["res"]["id"])
                progress = True
        deferred = still_deferred
        if not progress:
            for e in deferred:
                print(f"WARN: unresolvable dep: {e['op']} {e.get('res',{}).get('id','?')}",
                      file=sys.stderr)
                reordered.append(e)
            break

    with open(output_file, "w", encoding="utf-8") as f:
        for e in reordered:
            f.write(json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n")

    print(f"Prepared {len(reordered)} entries → {output_file}", file=sys.stderr)


# ---------------------------------------------------------------------------
# REPLAY: execute audit entries against the graph
# ---------------------------------------------------------------------------

def replay(input_file: str, dry_run: bool = False, after: str | None = None,
           before: str | None = None, graph: str | None = None,
           no_validate: bool = False, emit_cypher: bool = False):
    """Replay audit entries into the graph using per-tool handlers."""
    after_dt = datetime.fromisoformat(after) if after else None
    before_dt = datetime.fromisoformat(before) if before else None

    # Cross-graph safety: warn if replaying into a different graph than source
    target_graph = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if graph and target_graph and graph != target_graph:
        print(f"WARNING: Replaying entries from graph '{graph}' into target '{target_graph}'.",
              file=sys.stderr)
        if not dry_run:
            confirm = input(f"Type YES to confirm cross-graph replay: ")
            if confirm.strip() != "YES":
                print("Aborted.", file=sys.stderr)
                return

    # Multi-graph detection: warn if file contains entries from multiple graphs and no --graph filter
    if not graph and not dry_run:
        graphs_in_file = set()
        with open(input_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        g = json.loads(line).get("graph")
                        if g:
                            graphs_in_file.add(g)
                    except json.JSONDecodeError:
                        pass
        if len(graphs_in_file) > 1:
            print(f"WARNING: File contains entries from {len(graphs_in_file)} graphs: "
                  f"{sorted(graphs_in_file)}. Use --graph to filter.", file=sys.stderr)
            confirm = input("Type YES to replay ALL graphs into target: ")
            if confirm.strip() != "YES":
                print("Aborted.", file=sys.stderr)
                return

    stats = {"replayed": 0, "skipped_exists": 0, "skipped_time": 0,
             "skipped_graph": 0, "skipped_error": 0, "errors": 0}

    checkpoint_path = Path(input_file + ".checkpoint")
    start_line = int(checkpoint_path.read_text()) if checkpoint_path.exists() else 0

    with open(input_file, "r", encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            if lineno <= start_line:
                continue
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                print(f"WARN: line {lineno}: corrupt JSON, skipping", file=sys.stderr)
                stats["skipped_error"] += 1
                continue

            # Filter by graph ID
            if graph and entry.get("graph") != graph:
                stats["skipped_graph"] += 1
                continue

            # Filter by time window
            if entry.get("ts"):
                entry_dt = datetime.fromisoformat(entry["ts"].replace("Z", "+00:00"))
                if after_dt and entry_dt <= after_dt:
                    stats["skipped_time"] += 1
                    continue
                if before_dt and entry_dt > before_dt:
                    stats["skipped_time"] += 1
                    continue

            op = entry.get("op")
            req = entry.get("req", {})
            res = entry.get("res", {})
            original_id = res.get("id")

            if dry_run and not emit_cypher:
                print(f"[DRY-RUN] {op} → {original_id or '(edge)'}")
                stats["replayed"] += 1
                continue

            if emit_cypher:
                # Intercept _raw_query to capture Cypher without executing
                collected = []
                import neptune_memory.graph as _g
                from neptune_memory.graph import REQUIRED_GRAPH_VERSION
                _orig_raw = _g._raw_query
                def _capture(cypher, params=None):
                    collected.append(cypher)
                    if "GraphVersion" in cypher:
                        return [{"id": REQUIRED_GRAPH_VERSION,
                                 "emb_model": "amazon.titan-embed-text-v2:0",
                                 "status": "active"}]
                    if "RETURN n.id AS id LIMIT 1" in cypher:
                        return [{"id": original_id or "fake"}]
                    return []
                _g._raw_query = _capture
                try:
                    _dispatch_replay(op, req, res, original_id, no_validate)
                except Exception:
                    pass
                finally:
                    _g._raw_query = _orig_raw
                for q in collected:
                    if "GraphVersion" not in q:
                        print(q)
                stats["replayed"] += 1
                continue

            try:
                result = _dispatch_replay(op, req, res, original_id, no_validate)
                if result == "skipped_exists":
                    stats["skipped_exists"] += 1
                elif result == "skipped_error":
                    stats["skipped_error"] += 1
                else:
                    stats["replayed"] += 1
                checkpoint_path.write_text(str(lineno))
            except Exception as e:
                print(f"ERROR: line {lineno} ({op}): {e}", file=sys.stderr)
                stats["errors"] += 1
                checkpoint_path.write_text(str(lineno))

    checkpoint_path.unlink(missing_ok=True)
    print(f"\nReplay complete:", file=sys.stderr)
    for k, v in stats.items():
        print(f"  {k}: {v}", file=sys.stderr)


def _entity_exists(entity_id: str) -> bool:
    """Check if an entity already exists in the graph."""
    from neptune_memory.graph import _query, _resolve_id
    full_iri = _resolve_id(entity_id)
    result = _query(
        "MATCH (n {id: $id}) RETURN n.id AS id LIMIT 1",
        {"id": full_iri})
    return bool(result)


def _dispatch_replay(op: str, req: dict, res: dict, original_id: str | None,
                     no_validate: bool) -> str:
    """Route to per-tool replay handler. Returns 'ok', 'skipped_exists', or 'skipped_error'."""
    validate = not no_validate

    if op in _CREATE_OPS and original_id:
        if _entity_exists(original_id):
            return "skipped_exists"
    elif op in _CREATE_OPS and not original_id:
        print(f"  WARN: CREATE op {op} has no res.id, skipping", file=sys.stderr)
        return "skipped_error"

    handler = _REPLAY_HANDLERS.get(op)
    if handler:
        if op in _EDGE_OPS:
            req = {**req, "_op": op}  # inject op name for edge handler
        handler(req, res, original_id, validate)
        return "ok"
    else:
        print(f"  WARN: no handler for {op}, skipping", file=sys.stderr)
        return "skipped_error"


# ---------------------------------------------------------------------------
# PER-TOOL REPLAY HANDLERS
# Each mirrors the actual tool implementation: create node, set status, create edges.
# ---------------------------------------------------------------------------

def _placed_scopes(req, res):
    """The scopes a replayed IBIS/Decision node was placed in.

    Since IBIS scope placement the response carries
    the full set (``scope_ids``: explicit, inherited or the active scope).
    Older records have only the request's ``scope_id``, a string or a list.
    """
    ids = (res or {}).get("scope_ids") if isinstance(res, dict) else None
    if ids:
        return list(ids)
    sid = (req or {}).get("scope_id")
    if not sid:
        return []
    return [sid] if isinstance(sid, str) else [x for x in sid if x]


def _scope_refs(req, res):
    from neptune_memory.vocab import DCTERMS_IS_PART_OF
    return [(DCTERMS_IS_PART_OF, s) for s in _placed_scopes(req, res)]


def _link_refs(oid, refs, op_name):
    """Link replayed reference edges after the node is stored, each only
    when its target exists.

    _store_jsonld's guarded first phase writes nothing when any reference
    target in the doc is missing, and audit history may cite a scope,
    issue, decision or task that no longer exists (or never made it into
    this graph). Replay therefore stores the node without reference
    properties and adds each edge here (MERGE, idempotent), skipping and
    reporting dangling targets, as the pre-guard partial write did.
    """
    from neptune_memory.graph import _store_edge, _resolve_id
    for edge_iri, target in refs:
        if not target:
            continue
        tid = _resolve_id(target)
        if _entity_exists(tid):
            _store_edge(oid, edge_iri, tid, validate=False, merge=True)
        else:
            print(f"  \u26a0 {op_name} replay {oid}: {tid} not in graph; "
                  f"{edge_iri.rsplit('/', 1)[-1].rsplit('#', 1)[-1]} edge skipped")


def _replay_task_create(req, res, oid, validate):
    from neptune_memory.graph import _store_jsonld, _set_status, _store_edge, _resolve_id
    from neptune_memory.vocab import DCTERMS_IS_PART_OF, MEMORY_ASSIGNED_TO
    from neptune_memory.vocab import MEMORY_IMPLEMENTS
    doc = {"@type": "memory:Task", "@id": oid, "title": req.get("title", "")}
    if req.get("priority"):
        doc["priority"] = req["priority"]
    _store_jsonld(doc, validate=validate)
    _link_refs(oid, [(DCTERMS_IS_PART_OF, req.get("scope_id")),
                     (MEMORY_IMPLEMENTS, req.get("implements"))], "TaskCreate")
    _set_status(oid, req.get("status", "backlog"))
    if req.get("assigned_to"):
        _store_edge(oid, MEMORY_ASSIGNED_TO, _resolve_id(req["assigned_to"]),
                    validate=False, merge=True)
    # depends_on uses dcterms:requires (feature not yet on this branch — future-proof)
    for dep in (req.get("depends_on") or []):
        _store_edge(oid, "http://purl.org/dc/terms/requires", _resolve_id(dep),
                    validate=False, merge=True)
    if req.get("parent_task"):
        _store_edge(oid, DCTERMS_IS_PART_OF, _resolve_id(req["parent_task"]),
                    validate=False, merge=True)


def _replay_task_update(req, res, oid, validate):
    from neptune_memory.graph import _set_status, _resolve_id, _query, _redact_secrets
    from neptune_memory.vocab import MEMORY_OUTCOME, MEMORY_PRIORITY, MEMORY_ASSIGNED_TO
    task_id = req.get("task_id")
    if not task_id:
        return
    task_id = _resolve_id(task_id)
    if req.get("status"):
        _set_status(task_id, req["status"])
    if req.get("outcome"):
        outcome = req["outcome"]
        outcome, _ = _redact_secrets(outcome)
        _query(f"MATCH (t {{id: $tid}}) SET t.`{MEMORY_OUTCOME}` = $outcome",
               {"tid": task_id, "outcome": outcome})
    if req.get("priority"):
        _query(f"MATCH (t {{id: $tid}}) SET t.`{MEMORY_PRIORITY}` = $pri",
               {"tid": task_id, "pri": req["priority"]})
    if req.get("assigned_to"):
        assignee = _resolve_id(req["assigned_to"])
        _query(
            f"MATCH (t {{id: $tid}}) "
            f"OPTIONAL MATCH (t)-[old:`{MEMORY_ASSIGNED_TO}`]->() DELETE old "
            f"WITH t "
            f"MATCH (a {{id: $aid}}) MERGE (t)-[:`{MEMORY_ASSIGNED_TO}`]->(a)",
            {"tid": task_id, "aid": assignee})


def _replay_ibis_create_issue(req, res, oid, validate):
    from neptune_memory.graph import _store_jsonld, _set_status, _store_edge, _resolve_id
    from neptune_memory.vocab import IBIS_SPECIALIZES, DCTERMS_IS_PART_OF
    doc = {"@type": "ibis:Issue", "@id": oid, "description": req.get("text", "")}
    _store_jsonld(doc, validate=validate)
    _link_refs(oid, _scope_refs(req, res), "IBISCreateIssue")
    _set_status(oid, req.get("status", "open"))
    if req.get("parent_issue"):
        _store_edge(oid, IBIS_SPECIALIZES, _resolve_id(req["parent_issue"]),
                    validate=False, merge=True)


def _replay_ibis_add_position(req, res, oid, validate):
    from neptune_memory.graph import _store_jsonld, _set_status, _store_edge, _resolve_id
    from neptune_memory.vocab import IBIS_RESPONDS_TO
    doc = {"@type": "ibis:Position", "@id": oid, "description": req.get("text", "")}
    _store_jsonld(doc, validate=validate)
    _set_status(oid, req.get("status", "exploring"))
    if req.get("addresses"):
        _store_edge(oid, IBIS_RESPONDS_TO, _resolve_id(req["addresses"]),
                    validate=False, merge=True)
    _link_refs(oid, _scope_refs(req, res), "IBISAddPosition")


def _replay_ibis_add_argument(req, res, oid, validate):
    from neptune_memory.graph import _store_jsonld, _set_status, _store_edge, _resolve_id
    from neptune_memory.vocab import IBIS_SUPPORTS, IBIS_OPPOSES, MEMORY_GROUNDS, MEMORY_BACKS
    doc = {"@type": "ibis:Argument", "@id": oid, "claim": req.get("claim", "")}
    if req.get("warrant"):
        doc["warrant"] = req["warrant"]
    if req.get("qualifier"):
        doc["qualifier"] = req["qualifier"]
    if req.get("rebuttal"):
        doc["rebuttal"] = req["rebuttal"]
    _store_jsonld(doc, validate=validate)
    if req.get("supports"):
        _store_edge(oid, IBIS_SUPPORTS, _resolve_id(req["supports"]),
                    validate=False, merge=True)
    if req.get("opposes"):
        _store_edge(oid, IBIS_OPPOSES, _resolve_id(req["opposes"]),
                    validate=False, merge=True)
    for g in (req.get("grounds") or []):
        _store_edge(_resolve_id(g), MEMORY_GROUNDS, oid, validate=False, merge=True)
    for b in (req.get("backing") or []):
        _store_edge(_resolve_id(b), MEMORY_BACKS, oid, validate=False, merge=True)
    refs = _scope_refs(req, res)
    _link_refs(oid, refs, "IBISAddArgument")
    for e in list(req.get("grounds") or []) + list(req.get("backing") or []):
        _link_refs(_resolve_id(e), refs, "IBISAddArgument")


def _replay_ibis_add_evidence(req, res, oid, validate):
    from neptune_memory.graph import _store_jsonld, _store_edge, _resolve_id
    from neptune_memory.vocab import MEMORY_GROUNDS, MEMORY_BACKS
    doc = {"@type": "memory:Evidence", "@id": oid, "description": req.get("summary", "")}
    if req.get("uri"):
        doc["source"] = req["uri"]
    if req.get("relevance"):
        doc["relevance"] = req["relevance"]
    _store_jsonld(doc, validate=validate)
    if req.get("argument_id"):
        edge_type = MEMORY_BACKS if req.get("edge_type") == "backs" else MEMORY_GROUNDS
        _store_edge(oid, edge_type, _resolve_id(req["argument_id"]),
                    validate=False, merge=True)
    _link_refs(oid, _scope_refs(req, res), "IBISAddEvidence")


def _replay_ibis_resolve_issue(req, res, oid, validate):
    from neptune_memory.graph import _set_status, _resolve_id, _query
    from neptune_memory.vocab import IBIS_RESPONDS_TO
    issue_id = _resolve_id(req["issue_id"])
    adopted_id = _resolve_id(req["adopted_position"])
    _set_status(issue_id, "resolved")
    _set_status(adopted_id, "adopted")
    # Reject all other positions on this issue
    other_positions = _query(
        f"MATCH (p)-[:`{IBIS_RESPONDS_TO}`]->(i {{id: $iid}}) "
        f"WHERE p.id <> $adopted RETURN p.id AS pid",
        {"iid": issue_id, "adopted": adopted_id})
    for row in other_positions:
        _set_status(row["pid"], "rejected")


def _replay_decision_create(req, res, oid, validate):
    from neptune_memory.graph import _store_jsonld, _set_status, _redact_secrets
    if _entity_exists(oid):
        return
    _MAX_REPLAY_FIELD = 50_000
    question = req.get("question", "")
    answer = req.get("answer", "")
    for field_name, field_val in [("question", question), ("answer", answer)]:
        if len(field_val) > _MAX_REPLAY_FIELD:
            print(f"  ⚠ Skipping DecisionCreate replay {oid}: {field_name} exceeds {_MAX_REPLAY_FIELD} chars")
            return
    question, _ = _redact_secrets(question)
    answer, _ = _redact_secrets(answer)
    doc = {"@type": "memory:Decision", "@id": oid,
           "question": question, "answer": answer}
    if req.get("approved_by"):
        ab = req["approved_by"]
        if len(ab) > _MAX_REPLAY_FIELD:
            print(f"  ⚠ Skipping DecisionCreate replay {oid}: approved_by exceeds {_MAX_REPLAY_FIELD} chars")
            return
        ab, _ = _redact_secrets(ab)
        doc["memory:approvedBy"] = ab
    _store_jsonld(doc, validate=validate)
    from neptune_memory.vocab import (
        DCTERMS_IS_PART_OF, MEMORY_OVERRIDES, MEMORY_PRECEDED_BY, MEMORY_RATIONALE_IN)
    _link_refs(oid, [(MEMORY_RATIONALE_IN, req.get("rationale_issue")),
                     (MEMORY_PRECEDED_BY, req.get("precedent")),
                     (MEMORY_OVERRIDES, req.get("overrides")),
                     ] + _scope_refs(req, res), "DecisionCreate")
    _set_status(oid, "active")


def _replay_decision_record(req, res, oid, validate):
    """Replay DecisionRecord by reconstructing the 5-entity scaffold."""
    import re
    from neptune_memory.graph import _store_jsonld, _store_edge, _set_status, _resolve_id
    from neptune_memory.graph import _redact_secrets
    from neptune_memory.vocab import (MEMORY_GROUNDS, IBIS_SUPPORTS,
        IBIS_RESPONDS_TO, MEMORY_RATIONALE_IN, MEMORY_PRECEDED_BY,
        MEMORY_OVERRIDES, DCTERMS_IS_PART_OF)

    _MAX_REPLAY_FIELD = 50_000  # same limit as live API
    # Validate path portion only — during DR replay, source graph endpoint differs from target
    _SCAFFOLD_ID_RE = re.compile(r"^https?://[^/]+/(evidence/EV|argument/A|position/P|issue/I)-[0-9a-f]{8}$")

    # Reconstruct all 5 entities using IDs from the original response
    ev_id = (res or {}).get("scaffold_evidence")
    arg_id = (res or {}).get("scaffold_argument")
    pos_id = (res or {}).get("scaffold_position")
    iss_id = (res or {}).get("scaffold_issue")

    # Validate scaffold IDs match expected patterns
    for sid, label in [(ev_id, "evidence"), (arg_id, "argument"),
                       (pos_id, "position"), (iss_id, "issue")]:
        if not sid:
            print(f"  ⚠ Skipping DecisionRecord replay {oid}: missing scaffold ID for {label}")
            return
        if not _SCAFFOLD_ID_RE.match(sid):
            print(f"  ⚠ Skipping DecisionRecord replay {oid}: invalid scaffold ID for {label}: {sid!r}")
            return

    # Redact secrets from free-text fields (audit log stores pre-redaction request)
    human_statement = req.get("human_statement") or ""
    question = req.get("question") or ""
    answer = req.get("answer") or ""
    approved_by = req.get("approved_by") or ""

    # Enforce field length limits (prevent oversized entries from poisoning graph)
    for field_name, field_val in [("human_statement", human_statement),
                                  ("question", question), ("answer", answer),
                                  ("approved_by", approved_by)]:
        if len(field_val) > _MAX_REPLAY_FIELD:
            print(f"  ⚠ Skipping DecisionRecord replay {oid}: {field_name} exceeds {_MAX_REPLAY_FIELD} chars")
            return
    if human_statement:
        human_statement, _ = _redact_secrets(human_statement)
    if question:
        question, _ = _redact_secrets(question)
    if answer:
        answer, _ = _redact_secrets(answer)
    if approved_by:
        approved_by, _ = _redact_secrets(approved_by)
    # Evidence
    if ev_id and not _entity_exists(ev_id):
        _store_jsonld({"@type": "memory:Evidence", "@id": ev_id,
                       "description": human_statement}, validate=validate)
    # Argument
    if arg_id and not _entity_exists(arg_id):
        _store_jsonld({"@type": "ibis:Argument", "@id": arg_id,
                       "claim": f"{answer} is the adopted decision outcome",
                       "warrant": "Statements by an authorized decision-maker about matters within their authority constitute binding design choices",
                       "qualifier": "presumptively",
                       "rebuttal": "Unless later revised or superseded"}, validate=validate)
    # Position
    if pos_id and not _entity_exists(pos_id):
        _store_jsonld({"@type": "ibis:Position", "@id": pos_id,
                       "description": answer}, validate=validate)
    # Issue
    if iss_id and not _entity_exists(iss_id):
        _store_jsonld({"@type": "ibis:Issue", "@id": iss_id,
                       "description": question}, validate=validate)
    # Decision
    if not _entity_exists(oid):
        doc = {"@type": "memory:Decision", "@id": oid,
               "question": question, "answer": answer}
        if approved_by:
            doc["memory:approvedBy"] = approved_by
        _store_jsonld(doc, validate=validate)
    # Edges (merge=True for idempotent replay)
    if ev_id and arg_id:
        _store_edge(ev_id, MEMORY_GROUNDS, arg_id, validate=False, merge=True)
    if arg_id and pos_id:
        _store_edge(arg_id, IBIS_SUPPORTS, pos_id, validate=False, merge=True)
    if pos_id and iss_id:
        _store_edge(pos_id, IBIS_RESPONDS_TO, iss_id, validate=False, merge=True)
    if oid and iss_id:
        _store_edge(oid, MEMORY_RATIONALE_IN, iss_id, validate=False, merge=True)
    # Status
    if iss_id:
        _set_status(iss_id, "resolved")
    if pos_id:
        _set_status(pos_id, "adopted")
    _set_status(oid, "active")
    # Optional edges
    if req.get("precedent"):
        _store_edge(oid, MEMORY_PRECEDED_BY, _resolve_id(req["precedent"]), validate=False, merge=True)
    if req.get("overrides"):
        _store_edge(oid, MEMORY_OVERRIDES, _resolve_id(req["overrides"]), validate=False, merge=True)
    refs = _scope_refs(req, res)
    # A record from after IBIS scope placement carries scope_ids and scoped all
    # five scaffold nodes; an older record (request scope_id only) scoped just
    # the Decision and its Issue, so replay must not invent the other three
    # edges.
    has_response_scopes = isinstance(res, dict) and bool(res.get("scope_ids"))
    targets = (oid, iss_id, pos_id, arg_id, ev_id) if has_response_scopes else (oid, iss_id)
    for node in targets:
        if node:
            _link_refs(node, refs, "DecisionRecord")


def _replay_decision_update(req, res, oid, validate):
    from neptune_memory.graph import _set_status, _resolve_id, _query, _redact_secrets
    from neptune_memory.vocab import MEMORY_OUTCOME
    dec_id = req.get("decision_id")
    if not dec_id:
        return
    dec_id = _resolve_id(dec_id)
    if req.get("status"):
        _set_status(dec_id, req["status"])
    if req.get("outcome"):
        outcome = req["outcome"]
        outcome, _ = _redact_secrets(outcome)
        _query(f"MATCH (d {{id: $did}}) SET d.`{MEMORY_OUTCOME}` = $outcome",
               {"did": dec_id, "outcome": outcome})


def _replay_actor_create(req, res, oid, validate):
    from neptune_memory.graph import _store_jsonld
    kind = req.get("kind", "agent")
    type_map = {"person": "prov:Person", "agent": "prov:SoftwareAgent",
                "organization": "org:Organization"}
    doc = {"@type": type_map.get(kind, "prov:SoftwareAgent"), "@id": oid,
           "name": req.get("name", "")}
    if req.get("login"):
        doc["login"] = req["login"]
    _store_jsonld(doc, validate=validate)


def _replay_scope_create(req, res, oid, validate):
    from neptune_memory.graph import _store_jsonld
    kind = req.get("kind", "project")
    doc = {"@type": f"memory:{kind.capitalize()}", "@id": oid,
           "label": req.get("name", "")}
    _store_jsonld(doc, validate=validate)


def _replay_procedure_create(req, res, oid, validate):
    from neptune_memory.graph import _store_jsonld, _set_status, _store_edge, _resolve_id
    from neptune_memory.vocab import IANA_LATEST_VER, IANA_VER_HISTORY
    from neptune_memory.vocab import DCTERMS_IS_PART_OF
    doc = {"@type": "memory:Procedure", "@id": oid, "title": req.get("title", "")}
    _store_jsonld(doc, validate=validate)
    _link_refs(oid, [(DCTERMS_IS_PART_OF, req.get("scope_id"))], "ProcedureCreate")
    _set_status(oid, "active")
    # Reconstruct version node if version_id in response
    ver_id = res.get("version_id")
    if ver_id:
        ver_doc = {"@type": "memory:ProcedureVersion", "@id": ver_id}
        if req.get("body"):
            ver_doc["body"] = req["body"]
        if req.get("format"):
            ver_doc["format"] = req["format"]
        _store_jsonld(ver_doc, validate=validate)
        # latest-version: Procedure → Version
        _store_edge(oid, IANA_LATEST_VER, _resolve_id(ver_id),
                    validate=False, merge=True)
        # version-history: Version → Procedure (back-link)
        _store_edge(_resolve_id(ver_id), IANA_VER_HISTORY, oid,
                    validate=False, merge=True)


def _replay_procedure_update(req, res, oid, validate):
    from neptune_memory.graph import _store_jsonld, _store_edge, _remove_edge, _set_status, _resolve_id, _query
    from neptune_memory.vocab import IANA_LATEST_VER, IANA_VER_HISTORY
    proc_id = req.get("procedure_id")
    if not proc_id:
        return
    proc_id = _resolve_id(proc_id)
    ver_id = res.get("version_id")
    if ver_id and not _entity_exists(ver_id):
        ver_doc = {"@type": "memory:ProcedureVersion", "@id": ver_id}
        if req.get("body"):
            ver_doc["body"] = req["body"]
        _store_jsonld(ver_doc, validate=validate)
        # Remove old latest-version edge before creating new one
        old_ver = _query(
            f"MATCH (p {{id: $pid}})-[:`{IANA_LATEST_VER}`]->(v) RETURN v.id AS vid",
            {"pid": proc_id})
        if old_ver:
            _remove_edge(proc_id, IANA_LATEST_VER, old_ver[0]["vid"])
            # Create predecessor-version edge (new → old)
            from neptune_memory.vocab import IANA_PRED_VER
            _store_edge(_resolve_id(ver_id), IANA_PRED_VER, old_ver[0]["vid"],
                        validate=False, merge=True)
        _store_edge(proc_id, IANA_LATEST_VER, _resolve_id(ver_id),
                    validate=False, merge=True)
        _store_edge(_resolve_id(ver_id), IANA_VER_HISTORY, proc_id,
                    validate=False, merge=True)
    if req.get("status"):
        _set_status(proc_id, req["status"])


def _replay_resource_create(req, res, oid, validate):
    from neptune_memory.graph import _store_jsonld, _set_status, _store_edge, _resolve_id
    from neptune_memory.vocab import DCTERMS_SUBJECT
    doc = {"@type": "memory:Resource", "@id": oid}
    # Determine dcterms:source from the original response (has the actual stored
    # value — S3 URI for uploads, bookmark URL otherwise).
    # Content re-upload is NOT replayed — S3 content must survive independently.
    stored_source = (res or {}).get("source") or req.get("source") or req.get("uri", "")
    if stored_source:
        doc["source"] = stored_source
    if req.get("title"):
        doc["title"] = req["title"]
    if req.get("summary"):
        doc["description"] = req["summary"]
    if req.get("format"):
        doc["format"] = req["format"]
    _store_jsonld(doc, validate=validate)
    from neptune_memory.vocab import DCTERMS_IS_PART_OF
    _link_refs(oid, [(DCTERMS_IS_PART_OF, req.get("scope_id"))], "ResourceCreate")
    _set_status(oid, "active")
    # Replay tag associations (tags should already exist from earlier TagCreate entries)
    for tag_label in (req.get("tags") or []):
        # Find tag by prefLabel
        from neptune_memory.graph import _query
        from neptune_memory.vocab import SKOS_PREF_LABEL
        rows = _query(
            f"MATCH (t {{`{SKOS_PREF_LABEL}`: $label}}) RETURN t.id AS id LIMIT 1",
            {"label": tag_label.strip().lower().replace(" ", "-")})
        if rows:
            _store_edge(oid, DCTERMS_SUBJECT, rows[0]["id"], validate=False, merge=True)


def _replay_resource_update(req, res, oid, validate):
    """Replay ResourceUpdate: version creation + metadata + status."""
    import re
    from neptune_memory.graph import _store_jsonld, _store_edge, _remove_edge, _set_status, _resolve_id, _query
    from neptune_memory.graph import _redact_secrets
    from neptune_memory.vocab import IANA_LATEST_VER, IANA_VER_HISTORY, IANA_PRED_VER, DCTERMS_SUBJECT
    from neptune_memory.vocab import SKOS_PREF_LABEL

    _MAX_REPLAY_FIELD = 50_000
    # Validate path portion only — during DR replay, source graph endpoint differs
    _VER_ID_RE = re.compile(r"^https?://[^/]+/resource/R-[0-9a-f]{8}/v/\d+$")

    rid = _resolve_id(req.get("resource_id", ""))
    if not rid:
        return
    if not _entity_exists(rid):
        print(f"  ⚠ Skipping ResourceUpdate replay {oid}: resource {rid} not found")
        return

    # Version creation (if response has version_id)
    ver_id = (res or {}).get("version_id")
    if ver_id:
        # Validate version ID pattern
        if not _VER_ID_RE.match(ver_id):
            print(f"  ⚠ Skipping ResourceUpdate replay {oid}: invalid version_id: {ver_id!r}")
            return
        if not _entity_exists(ver_id):
            ver_doc = {"@type": "memory:ResourceVersion", "@id": ver_id}
            s3_source = (res or {}).get("source")
            if s3_source:
                ver_doc["source"] = s3_source
            if req.get("format"):
                ver_doc["format"] = req["format"]
            _store_jsonld(ver_doc, validate=validate)
        # Edge operations outside guard — merge=True makes them idempotent
        # even if node already exists from a partial previous replay
        old_ver = _query(
            f"MATCH (r {{id: $rid}})-[:`{IANA_LATEST_VER}`]->(v) "
            f"WHERE v.id <> $vid RETURN v.id AS vid",
            {"rid": rid, "vid": _resolve_id(ver_id)})
        if old_ver:
            _remove_edge(rid, IANA_LATEST_VER, old_ver[0]["vid"])
            _store_edge(_resolve_id(ver_id), IANA_PRED_VER, old_ver[0]["vid"],
                        validate=False, merge=True)
        _store_edge(rid, IANA_LATEST_VER, _resolve_id(ver_id),
                    validate=False, merge=True)
        _store_edge(_resolve_id(ver_id), IANA_VER_HISTORY, rid,
                    validate=False, merge=True)
    else:
        # Metadata-only update (title/summary/tags/format — no new version)
        from neptune_memory.vocab import DCTERMS_TITLE, DCTERMS_DESC, DCTERMS_FORMAT
        updates = {}
        if req.get("title"):
            title = req["title"]
            if len(title) > _MAX_REPLAY_FIELD:
                print(f"  ⚠ Skipping ResourceUpdate replay {oid}: title exceeds {_MAX_REPLAY_FIELD} chars")
                return
            title, _ = _redact_secrets(title)
            updates[DCTERMS_TITLE] = title
        if req.get("summary"):
            summary = req["summary"]
            if len(summary) > _MAX_REPLAY_FIELD:
                print(f"  ⚠ Skipping ResourceUpdate replay {oid}: summary exceeds {_MAX_REPLAY_FIELD} chars")
                return
            summary, _ = _redact_secrets(summary)
            updates[DCTERMS_DESC] = summary
        if req.get("format"):
            updates[DCTERMS_FORMAT] = req["format"]
        if updates:
            sets = ", ".join(f"r.`{k}` = $p{i}" for i, k in enumerate(updates))
            params = {"rid": rid}
            params.update({f"p{i}": v for i, v in enumerate(updates.values())})
            _query(f"MATCH (r {{id: $rid}}) SET {sets}", params)
        # Replace tags if provided
        if req.get("tags") is not None:
            # Remove old tag edges
            _query(f"MATCH (r {{id: $rid}})-[e:`{DCTERMS_SUBJECT}`]->(t) DELETE e",
                   {"rid": rid})
            for tag_label in (req.get("tags") or []):
                rows = _query(
                    f"MATCH (t {{`{SKOS_PREF_LABEL}`: $label}}) RETURN t.id AS id LIMIT 1",
                    {"label": tag_label.strip().lower().replace(" ", "-")})
                if rows:
                    _store_edge(rid, DCTERMS_SUBJECT, rows[0]["id"], validate=False, merge=True)
    # Status update
    if req.get("status"):
        _set_status(rid, req["status"])


def _link_constraint_source(req, oid):
    """Idempotently add Constraint -> source wasDerivedFrom when the source exists."""
    source = req.get("source_decision") or req.get("source_issue")
    if not source:
        return
    from neptune_memory.graph import _store_edge, _resolve_id
    from neptune_memory.vocab import PROV_DERIVED_FROM
    src_id = _resolve_id(source)
    if _entity_exists(src_id):
        _store_edge(oid, PROV_DERIVED_FROM, src_id, validate=False, merge=True)
    else:
        print(f"  ⚠ ConstraintAdd replay {oid}: source {src_id} not in graph; wasDerivedFrom edge skipped")


def _replay_constraint_add(req, res, oid, validate):
    from neptune_memory.graph import _store_jsonld, _redact_secrets, _set_status
    from neptune_memory.vocab import DCTERMS_IS_PART_OF
    if _entity_exists(oid):
        # A previous replay may have skipped the source/scope edge; retry (MERGE).
        _link_constraint_source(req, oid)
        _link_refs(oid, [(DCTERMS_IS_PART_OF, req.get("scope_id"))], "ConstraintAdd")
        return
    _MAX_REPLAY_FIELD = 50_000
    text = req.get("text") or ""
    if len(text) > _MAX_REPLAY_FIELD:
        print(f"  ⚠ Skipping ConstraintAdd replay {oid}: text exceeds {_MAX_REPLAY_FIELD} chars")
        return
    text, _ = _redact_secrets(text)
    doc = {"@type": "memory:Constraint", "@id": oid, "description": text}
    if req.get("scope"):
        doc["memory:scope"] = req["scope"]
    if req.get("verifiable") is not None:
        doc["memory:verifiable"] = req["verifiable"]
    if req.get("verification_method"):
        vm = req["verification_method"]
        if len(vm) > _MAX_REPLAY_FIELD:
            print(f"  ⚠ Skipping ConstraintAdd replay {oid}: verification_method exceeds {_MAX_REPLAY_FIELD} chars")
            return
        vm, _ = _redact_secrets(vm)
        doc["memory:verification_method"] = vm
    # Accept both old (source_issue) and new (source_decision) for backward compat.
    # The source edge is NOT put in the doc: _store_jsonld's guarded first
    # phase writes nothing when a reference target is missing, and audit
    # history may cite a Decision/Issue that no longer exists (or never made
    # it into this graph). Replay restores the Constraint regardless and
    # links its provenance only when the source is present.
    # The scope edge (dcterms:isPartOf) is linked after for the same reason.
    _store_jsonld(doc, validate=validate)
    _link_constraint_source(req, oid)
    _link_refs(oid, [(DCTERMS_IS_PART_OF, req.get("scope_id"))], "ConstraintAdd")



def _replay_annotation_create(req, res, oid, validate):
    from neptune_memory.graph import _store_jsonld, _store_edge, _resolve_id
    from neptune_memory.vocab import OA_HAS_TARGET
    doc = {"@type": "oa:Annotation", "@id": oid}
    if req.get("rating"):
        doc["schema:ratingValue"] = req["rating"]
    if req.get("comment"):
        doc["oa:bodyValue"] = req["comment"]
    if req.get("context"):
        doc["memory:context"] = req["context"]
    _store_jsonld(doc, validate=validate)
    if req.get("target_id"):
        _store_edge(oid, OA_HAS_TARGET, _resolve_id(req["target_id"]),
                    validate=False, merge=True)


def _replay_tag_create(req, res, oid, validate):
    from neptune_memory.graph import _store_jsonld, _store_edge, _query
    from neptune_memory.vocab import SKOS_IN_SCHEME, SKOS_NARROWER, MEMORY
    label = req.get("label", "").strip().lower().replace(" ", "-")
    doc = {"@type": "skos:Concept", "@id": oid, "prefLabel": label}
    _store_jsonld(doc, validate=validate)
    # Facet scheme edge — use well-known IRIs
    facet = req.get("facet")
    if facet:
        scheme_map = {"domain": f"{MEMORY}facet-domain",
                      "task-type": f"{MEMORY}facet-task-type",
                      "lifecycle": f"{MEMORY}facet-lifecycle"}
        scheme_iri = scheme_map.get(facet)
        if scheme_iri:
            # Ensure scheme exists
            _query(f"MERGE (s {{id: $sid}})", {"sid": scheme_iri})
            _store_edge(oid, SKOS_IN_SCHEME, scheme_iri, validate=False, merge=True)
    if req.get("broader"):
        # broader tag → narrower edge from broader to this tag
        # We'd need to resolve the broader tag by label — best effort
        pass


def _replay_create_entity(req, res, oid, validate):
    from neptune_memory.graph import (
        _store_jsonld, _store_edge, _resolve_id, _expand_term, _is_ref_prop,
        _JSONLD_CONTEXT, _NON_EDGE_REF_KEYS, _NON_EDGE_REF_IRIS)
    jsonld_str = req.get("jsonld", "{}")
    doc = json.loads(jsonld_str) if isinstance(jsonld_str, str) else jsonld_str
    doc["@id"] = oid
    # Split reference properties out of the doc (same reason as
    # _link_refs): the guarded store would drop the whole entity when an
    # audit-history target is gone.  Link each edge after, when present.
    ctx = {**_JSONLD_CONTEXT, **doc.get("@context", {})}
    refs, rev = [], []
    for k in list(doc.keys()):
        if k in ("@context", "@type", "@id", "type", "id"):
            continue
        if k == "@reverse" and isinstance(doc[k], dict):
            for rk, rv in doc.pop(k).items():
                for t in (rv if isinstance(rv, list) else [rv]):
                    rev.append((_expand_term(rk, ctx), t))
            continue
        ek = _expand_term(k, ctx)
        if (k not in _NON_EDGE_REF_KEYS and ek not in _NON_EDGE_REF_IRIS
                and (_is_ref_prop(k, ctx) or _is_ref_prop(ek, ctx))):
            v = doc.pop(k)
            for t in (v if isinstance(v, list) else [v]):
                refs.append((ek, t))
    _store_jsonld(doc, validate=validate)
    _link_refs(oid, refs, "CreateEntity")
    for edge_iri, src in rev:
        sid = _resolve_id(src)
        if _entity_exists(sid):
            _store_edge(sid, edge_iri, oid, validate=False, merge=True)
        else:
            print(f"  \u26a0 CreateEntity replay {oid}: {sid} not in graph; reverse edge skipped")


# ---------------------------------------------------------------------------
# EDGE REPLAY
# ---------------------------------------------------------------------------

def _replay_edge_op(req, res, oid, validate):
    """Generic edge replay for ScopeAdd/Remove*, ActorAdd/Remove*."""
    from neptune_memory.graph import _store_edge, _remove_edge, _resolve_id
    from neptune_memory.vocab import (
        SKOS_NARROWER, ORG_HAS_MEMBER, ORG_SUB_ORG_OF, DCTERMS_IS_PART_OF,
    )
    op = req.get("_op")  # injected by _dispatch_replay
    edge_map = {
        "ScopeAddChild": ("parent", "child", SKOS_NARROWER, False),
        "ScopeRemoveChild": ("parent", "child", SKOS_NARROWER, False),
        "ScopeAddMember": ("entity", "scope", DCTERMS_IS_PART_OF, False),
        "ScopeRemoveMember": ("entity", "scope", DCTERMS_IS_PART_OF, False),
        "ActorAddMember": ("organization", "member", ORG_HAS_MEMBER, False),
        "ActorRemoveMember": ("organization", "member", ORG_HAS_MEMBER, False),
        "ActorAddChild": ("child", "parent", ORG_SUB_ORG_OF, False),  # child→parent
        "ActorRemoveChild": ("child", "parent", ORG_SUB_ORG_OF, False),
    }
    if op not in edge_map:
        return
    src_field, tgt_field, edge_type, _ = edge_map[op]
    src_val = req.get(src_field)
    tgt_val = req.get(tgt_field)
    if not src_val or not tgt_val:
        return
    src = _resolve_id(src_val)
    tgt = _resolve_id(tgt_val)

    is_remove = "Remove" in op
    if is_remove:
        _remove_edge(src, edge_type, tgt)
    else:
        _store_edge(src, edge_type, tgt, validate=False, merge=True)


# ---------------------------------------------------------------------------
# HANDLER DISPATCH TABLE
# ---------------------------------------------------------------------------

_REPLAY_HANDLERS = {
    "TaskCreate": _replay_task_create,
    "TaskUpdate": _replay_task_update,
    "IBISCreateIssue": _replay_ibis_create_issue,
    "IBISAddPosition": _replay_ibis_add_position,
    "IBISAddArgument": _replay_ibis_add_argument,
    "IBISAddEvidence": _replay_ibis_add_evidence,
    "IBISResolveIssue": _replay_ibis_resolve_issue,
    "DecisionCreate": _replay_decision_create,
    "DecisionRecord": _replay_decision_record,
    "DecisionUpdate": _replay_decision_update,
    "ActorCreate": _replay_actor_create,
    "ScopeCreate": _replay_scope_create,
    "ProcedureCreate": _replay_procedure_create,
    "ProcedureUpdate": _replay_procedure_update,
    "ResourceCreate": _replay_resource_create,
    "ResourceUpdate": _replay_resource_update,
    "ConstraintAdd": _replay_constraint_add,
    "AnnotationCreate": _replay_annotation_create,
    "TagCreate": _replay_tag_create,
    "CreateEntity": _replay_create_entity,
    # Edge ops
    "ScopeAddChild": _replay_edge_op,
    "ScopeRemoveChild": _replay_edge_op,
    "ScopeAddMember": _replay_edge_op,
    "ScopeRemoveMember": _replay_edge_op,
    "ActorAddMember": _replay_edge_op,
    "ActorRemoveMember": _replay_edge_op,
    "ActorAddChild": _replay_edge_op,
    "ActorRemoveChild": _replay_edge_op,
}


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Replay NeptuneMemory audit logs")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--prepare", metavar="DIR", help="Merge and sort audit files from DIR")
    group.add_argument("--replay", metavar="FILE", help="Replay merged audit file")
    parser.add_argument("-o", "--output", default="merged-audit.jsonl",
                        help="Output file for --prepare (default: merged-audit.jsonl)")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be replayed")
    parser.add_argument("--emit-cypher", action="store_true",
                        help="Dry-run that emits the openCypher queries (no network, no writes)")
    parser.add_argument("--after", metavar="ISO",
                        help="Skip entries at or before this timestamp (PITR lower bound)")
    parser.add_argument("--before", metavar="ISO",
                        help="Skip entries after this timestamp (PITR upper bound)")
    parser.add_argument("--graph", metavar="ID",
                        help="Only replay entries from this graph ID")
    parser.add_argument("--no-validate", action="store_true",
                        help="Skip schema validation during replay (use with caution)")
    args = parser.parse_args()

    if args.prepare:
        prepare(args.prepare, args.output)
    elif args.replay:
        replay(args.replay, dry_run=args.dry_run or args.emit_cypher,
               after=args.after, before=args.before, graph=args.graph,
               no_validate=args.no_validate, emit_cypher=args.emit_cypher)
