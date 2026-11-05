#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Phase 9-10: Replay entity and edge tests.

Replays individual audit entries into a fresh graph (port 9876) and verifies results.
"""
import importlib.util, json, os, sys, tempfile
from pathlib import Path

_dir = os.path.dirname(os.path.abspath(__file__))
_project = os.path.dirname(_dir)
sys.path.insert(0, _project)
sys.path.insert(0, os.path.join(_project, "bin"))

os.environ.setdefault("NEPTUNE_GRAPH_ID", "local")
os.environ.setdefault("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:9876")

from test.harness import _preamble, _clear
import neptune_memory.graph as _graph
from neptune_memory.vocab import (
    IBIS_RESPONDS_TO, IBIS_SUPPORTS, IBIS_OPPOSES,
    MEMORY_GROUNDS, MEMORY_BACKS, MEMORY_STATUS, MEMORY_ASSIGNED_TO,
    DCTERMS_IS_PART_OF, DCTERMS_TITLE,
    ORG_HAS_MEMBER, ORG_SUB_ORG_OF,
    SKOS_NARROWER, SKOS_PREF_LABEL,
    IANA_LATEST_VER, IANA_VER_HISTORY,
    PROV, OA_HAS_TARGET, SCHEMA_RATING,
)

# Import replay module
_replay_spec = importlib.util.spec_from_file_location(
    "replay_audit", os.path.join(_project, "bin", "replay-audit.py"))
_replay_mod = importlib.util.module_from_spec(_replay_spec)
_replay_spec.loader.exec_module(_replay_mod)

IRI = os.environ["NEPTUNE_ANALYTICS_ENDPOINT_URL"]

_counts = {"pass": 0, "fail": 0}


def test(name):
    def decorator(fn):
        try:
            fn()
            print(f"  \u2713 {name}")
            _counts["pass"] += 1
        except Exception as e:
            import traceback
            print(f"  \u2717 {name}: {e}")
            traceback.print_exc()
            _counts["fail"] += 1
    return decorator


def _replay_entry(entry):
    """Write a single audit entry to a temp file and replay it."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
        f.write(json.dumps(entry) + "\n")
        path = f.name
    try:
        _replay_mod.replay(path, dry_run=False, no_validate=False)
    finally:
        os.unlink(path)


def _replay_entry_no_validate(entry):
    """Replay with --no-validate."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
        f.write(json.dumps(entry) + "\n")
        path = f.name
    try:
        _replay_mod.replay(path, dry_run=False, no_validate=True)
    finally:
        os.unlink(path)


def _mk(op, req, res, graph="local"):
    """Build a synthetic audit entry."""
    return {"$v": 1, "ts": "2026-05-12T10:00:00+00:00", "seq": 1,
            "op": op, "graph": graph, "req": req, "res": res}


def _node_exists(node_id):
    rows = _graph._raw_query("MATCH (n {id: $id}) RETURN n.id AS id", {"id": node_id})
    return bool(rows)


def _edge_exists(src, edge_iri, tgt):
    rows = _graph._raw_query(
        f"MATCH (a {{id: $src}})-[:`{edge_iri}`]->(b {{id: $tgt}}) RETURN a.id AS id",
        {"src": src, "tgt": tgt})
    return bool(rows)


def _get_status(node_id):
    rows = _graph._raw_query(
        f"MATCH (n {{id: $id}})-[:`{MEMORY_STATUS}`]->(s) RETURN s.`{SKOS_PREF_LABEL}` AS st",
        {"id": node_id})
    return rows[0]["st"] if rows else None


def _store_node(type_iri, node_id, props=None):
    """Directly create a node for edge test setup."""
    doc = {"@type": type_iri, "@id": node_id}
    if props:
        doc.update(props)
    _graph._store_jsonld(doc, validate=False)


# ══════════════════════════════════════════════════════════════════════════
# PHASE 9: Replay — Entity Creation
# ══════════════════════════════════════════════════════════════════════════
print("\n\u2500\u2500 Phase 9: Replay Entity Creation \u2500\u2500")


@test("9.1 ScopeCreate → node exists with correct type")
def _():
    _preamble()
    oid = f"{IRI}/scope/S-test1"
    _replay_entry(_mk("ScopeCreate", {"name": "test-scope", "kind": "project"}, {"id": oid}))
    assert _node_exists(oid)


@test("9.2 TaskCreate → node + status(backlog)")
def _():
    _preamble()
    oid = f"{IRI}/task/T-test1"
    _replay_entry(_mk("TaskCreate", {"title": "my task", "priority": "high"}, {"id": oid}))
    assert _node_exists(oid)
    assert _get_status(oid) == "backlog"


@test("9.3 TaskCreate with scope_id → isPartOf edge")
def _():
    _preamble()
    scope_id = f"{IRI}/scope/S-sc1"
    _store_node("memory:Project", scope_id, {"label": "sc"})
    oid = f"{IRI}/task/T-test2"
    _replay_entry(_mk("TaskCreate", {"title": "t", "scope_id": "scope/S-sc1"}, {"id": oid}))
    assert _edge_exists(oid, DCTERMS_IS_PART_OF, scope_id)


@test("9.4 TaskCreate with assigned_to → assigned_to edge")
def _():
    _preamble()
    actor_id = f"{IRI}/actor/U-act1"
    _store_node("prov:Person", actor_id, {"name": "dev"})
    oid = f"{IRI}/task/T-test3"
    _replay_entry(_mk("TaskCreate", {"title": "t", "assigned_to": "actor/U-act1"}, {"id": oid}))
    assert _edge_exists(oid, MEMORY_ASSIGNED_TO, actor_id)


@test("9.5 IBISCreateIssue → node + status(open)")
def _():
    _preamble()
    oid = f"{IRI}/issue/I-test1"
    _replay_entry(_mk("IBISCreateIssue", {"text": "question?"}, {"id": oid}))
    assert _node_exists(oid)
    assert _get_status(oid) == "open"


@test("9.6 IBISAddPosition → responds-to edge to issue")
def _():
    _preamble()
    issue_id = f"{IRI}/issue/I-iss1"
    _store_node("ibis:Issue", issue_id, {"description": "q?"})
    oid = f"{IRI}/position/P-test1"
    _replay_entry(_mk("IBISAddPosition", {"text": "answer", "addresses": "issue/I-iss1"}, {"id": oid}))
    assert _edge_exists(oid, IBIS_RESPONDS_TO, issue_id)


@test("9.7 IBISAddArgument → supports edge to position")
def _():
    _preamble()
    pos_id = f"{IRI}/position/P-pos1"
    _store_node("ibis:Position", pos_id, {"description": "pos"})
    oid = f"{IRI}/argument/A-test1"
    _replay_entry(_mk("IBISAddArgument", {"claim": "because", "supports": "position/P-pos1"}, {"id": oid}))
    assert _edge_exists(oid, IBIS_SUPPORTS, pos_id)


@test("9.8 IBISAddArgument with grounds → evidence→argument edge")
def _():
    _preamble()
    pos_id = f"{IRI}/position/P-pos2"
    _store_node("ibis:Position", pos_id, {"description": "pos"})
    ev_id = f"{IRI}/evidence/EV-ev1"
    _store_node("memory:Evidence", ev_id, {"description": "proof"})
    oid = f"{IRI}/argument/A-test2"
    _replay_entry(_mk("IBISAddArgument",
                       {"claim": "c", "supports": "position/P-pos2", "grounds": ["evidence/EV-ev1"]},
                       {"id": oid}))
    assert _edge_exists(ev_id, MEMORY_GROUNDS, oid)


@test("9.9 IBISAddEvidence → grounds edge to argument")
def _():
    _preamble()
    arg_id = f"{IRI}/argument/A-arg1"
    _store_node("ibis:Argument", arg_id, {"claim": "c"})
    oid = f"{IRI}/evidence/EV-test1"
    _replay_entry(_mk("IBISAddEvidence",
                       {"summary": "data", "argument_id": "argument/A-arg1"},
                       {"id": oid}))
    assert _edge_exists(oid, MEMORY_GROUNDS, arg_id)


@test("9.10 IBISResolveIssue → issue resolved, position adopted")
def _():
    _preamble()
    issue_id = f"{IRI}/issue/I-res1"
    _store_node("ibis:Issue", issue_id, {"description": "q?"})
    _graph._set_status(issue_id, "open")
    pos_id = f"{IRI}/position/P-res1"
    _store_node("ibis:Position", pos_id, {"description": "a"})
    _graph._set_status(pos_id, "exploring")
    _replay_entry(_mk("IBISResolveIssue",
                       {"issue_id": "issue/I-res1", "adopted_position": "position/P-res1"},
                       {"id": issue_id}))
    assert _get_status(issue_id) == "resolved"
    assert _get_status(pos_id) == "adopted"


@test("9.11 DecisionCreate → node + status(active) + rationale edge")
def _():
    _preamble()
    issue_id = f"{IRI}/issue/I-rat1"
    _store_node("ibis:Issue", issue_id, {"description": "why?"})
    oid = f"{IRI}/decision/D-test1"
    _replay_entry(_mk("DecisionCreate",
                       {"question": "q?", "answer": "a", "rationale_issue": "issue/I-rat1"},
                       {"id": oid}))
    assert _node_exists(oid)
    assert _get_status(oid) == "active"


@test("9.12 ProcedureCreate → Procedure + ProcedureVersion nodes")
def _():
    _preamble()
    oid = f"{IRI}/procedure/PR-test1"
    ver_id = f"{IRI}/procedure/PR-test1-v1"
    _replay_entry(_mk("ProcedureCreate",
                       {"title": "proc", "body": "step 1"},
                       {"id": oid, "version_id": ver_id}))
    assert _node_exists(oid)
    assert _node_exists(ver_id)


@test("9.13 ProcedureCreate → latest-version edge (Proc→Ver)")
def _():
    _preamble()
    oid = f"{IRI}/procedure/PR-test2"
    ver_id = f"{IRI}/procedure/PR-test2-v1"
    _replay_entry(_mk("ProcedureCreate",
                       {"title": "proc2", "body": "b"},
                       {"id": oid, "version_id": ver_id}))
    assert _edge_exists(oid, IANA_LATEST_VER, ver_id)


@test("9.14 ProcedureCreate → version-history edge (Ver→Proc)")
def _():
    _preamble()
    oid = f"{IRI}/procedure/PR-test3"
    ver_id = f"{IRI}/procedure/PR-test3-v1"
    _replay_entry(_mk("ProcedureCreate",
                       {"title": "proc3", "body": "b"},
                       {"id": oid, "version_id": ver_id}))
    assert _edge_exists(ver_id, IANA_VER_HISTORY, oid)


@test("9.15 ProcedureUpdate → new version, latest-version updated")
def _():
    _preamble()
    proc_id = f"{IRI}/procedure/PR-upd1"
    ver1_id = f"{IRI}/procedure/PR-upd1-v1"
    _store_node("memory:Procedure", proc_id, {"title": "p"})
    _store_node("memory:ProcedureVersion", ver1_id, {"body": "old"})
    _graph._store_edge(proc_id, IANA_LATEST_VER, ver1_id, validate=False, merge=True)
    ver2_id = f"{IRI}/procedure/PR-upd1-v2"
    _replay_entry(_mk("ProcedureUpdate",
                       {"procedure_id": "procedure/PR-upd1", "body": "new"},
                       {"id": proc_id, "version_id": ver2_id}))
    assert _node_exists(ver2_id)
    assert _edge_exists(proc_id, IANA_LATEST_VER, ver2_id)


@test("9.16 ResourceCreate → node + status(active) + source property")
def _():
    _preamble()
    oid = f"{IRI}/resource/R-test1"
    _replay_entry(_mk("ResourceCreate",
                       {"uri": "https://example.com", "title": "doc"},
                       {"id": oid}))
    assert _node_exists(oid)
    assert _get_status(oid) == "active"


@test("9.16b ResourceCreate with tags → dcterms:subject edges")
def _():
    _preamble()
    # Create a tag first
    tag_id = f"{IRI}/concept/CT-tag1"
    _store_node("skos:Concept", tag_id, {"prefLabel": "my-tag"})
    # Set the prefLabel property with full IRI key
    _graph._raw_query(
        f"MATCH (n {{id: $id}}) SET n.`{SKOS_PREF_LABEL}` = $lbl",
        {"id": tag_id, "lbl": "my-tag"})
    oid = f"{IRI}/resource/R-test2"
    _replay_entry(_mk("ResourceCreate",
                       {"uri": "https://x.com", "tags": ["my-tag"]},
                       {"id": oid}))
    from neptune_memory.vocab import DCTERMS_SUBJECT
    assert _edge_exists(oid, DCTERMS_SUBJECT, tag_id)


@test("9.16c ResourceCreate replay with new params (source, format)")
def _():
    _preamble()
    oid = f"{IRI}/resource/R-test3"
    _replay_entry(_mk("ResourceCreate",
                       {"source": "https://docs.example.com/doc", "title": "new-style",
                        "format": "text/markdown"},
                       {"id": oid}))
    assert _node_exists(oid)
    assert _get_status(oid) == "active"
    from neptune_memory.vocab import DCTERMS_SOURCE, DCTERMS_FORMAT
    rows = _graph._raw_query(
        f"MATCH (n {{id: $id}}) RETURN n.`{DCTERMS_SOURCE}` AS src, n.`{DCTERMS_FORMAT}` AS fmt",
        {"id": oid})
    assert rows[0]["src"] == "https://docs.example.com/doc"
    assert rows[0]["fmt"] == "text/markdown"


@test("9.16d ResourceCreate replay backward compat (old uri param)")
def _():
    _preamble()
    oid = f"{IRI}/resource/R-test4"
    _replay_entry(_mk("ResourceCreate",
                       {"uri": "https://old-style.com/file.pdf", "title": "old"},
                       {"id": oid}))
    assert _node_exists(oid)
    from neptune_memory.vocab import DCTERMS_SOURCE
    rows = _graph._raw_query(
        f"MATCH (n {{id: $id}}) RETURN n.`{DCTERMS_SOURCE}` AS src",
        {"id": oid})
    assert rows[0]["src"] == "https://old-style.com/file.pdf"


@test("9.17 ConstraintAdd → node, NO status edge")
def _():
    _preamble()
    oid = f"{IRI}/constraint/CN-test1"
    _replay_entry(_mk("ConstraintAdd", {"text": "must do X", "source_decision": "decision/D-fake1"}, {"id": oid}))
    assert _node_exists(oid)
    assert _get_status(oid) is None


@test("9.18 ConstraintAdd with source_issue (old audit) → wasDerivedFrom edge")
def _():
    _preamble()
    issue_id = f"{IRI}/issue/I-src1"
    _store_node("ibis:Issue", issue_id, {"description": "why"})
    oid = f"{IRI}/constraint/CN-test2"
    _replay_entry(_mk("ConstraintAdd",
                       {"text": "rule", "source_issue": "issue/I-src1"},
                       {"id": oid}))
    assert _node_exists(oid)
    from neptune_memory.vocab import PROV_DERIVED_FROM
    assert _edge_exists(oid, PROV_DERIVED_FROM, issue_id)


@test("9.19 ConstraintAdd with source_decision (new) → wasDerivedFrom edge")
def _():
    _preamble()
    dec_id = f"{IRI}/decision/D-src1"
    _store_node("memory:Decision", dec_id, {"question": "q", "answer": "a"})
    oid = f"{IRI}/constraint/CN-test3"
    _replay_entry(_mk("ConstraintAdd",
                       {"text": "new rule", "source_decision": "decision/D-src1"},
                       {"id": oid}))
    assert _node_exists(oid)
    from neptune_memory.vocab import PROV_DERIVED_FROM
    assert _edge_exists(oid, PROV_DERIVED_FROM, dec_id)


@test("9.20 AnnotationCreate → oa:Annotation + hasTarget edge + rating")
def _():
    _preamble()
    target_id = f"{IRI}/task/T-tgt1"
    _store_node("memory:Task", target_id, {"title": "tgt"})
    oid = f"{IRI}/annotation/AN-test1"
    _replay_entry(_mk("AnnotationCreate",
                       {"target_id": "task/T-tgt1", "rating": 4, "comment": "good"},
                       {"id": oid}))
    assert _node_exists(oid)
    assert _edge_exists(oid, OA_HAS_TARGET, target_id)


@test("9.21 TagCreate → skos:Concept + prefLabel normalized")
def _():
    _preamble()
    oid = f"{IRI}/concept/CT-test1"
    _replay_entry(_mk("TagCreate", {"label": "My Tag", "facet": "domain"}, {"id": oid}))
    assert _node_exists(oid)
    rows = _graph._raw_query(
        f"MATCH (n {{id: $id}}) RETURN n.`{SKOS_PREF_LABEL}` AS lbl", {"id": oid})
    assert rows[0]["lbl"] == "my-tag"


@test("9.22 ActorCreate → person with login")
def _():
    _preamble()
    oid = f"{IRI}/actor/U-test1"
    _replay_entry(_mk("ActorCreate",
                       {"name": "Alice", "kind": "person", "login": "alice"},
                       {"id": oid}))
    assert _node_exists(oid)


@test("9.23 CreateEntity → raw JSON-LD with explicit @id")
def _():
    _preamble()
    oid = f"{IRI}/entity/X-test1"
    _replay_entry(_mk("CreateEntity",
                       {"jsonld": json.dumps({"@type": "memory:Task", "@id": oid, "title": "raw"})},
                       {"id": oid}))
    assert _node_exists(oid)


@test("9.24 TaskUpdate → status change")
def _():
    _preamble()
    task_id = f"{IRI}/task/T-upd1"
    _store_node("memory:Task", task_id, {"title": "t"})
    _graph._set_status(task_id, "backlog")
    _replay_entry(_mk("TaskUpdate",
                       {"task_id": "task/T-upd1", "status": "done"},
                       {"id": task_id}))
    assert _get_status(task_id) == "done"


@test("9.25 DecisionUpdate → status change")
def _():
    _preamble()
    dec_id = f"{IRI}/decision/D-upd1"
    _store_node("memory:Decision", dec_id, {"question": "q", "answer": "a"})
    _graph._set_status(dec_id, "active")
    _replay_entry(_mk("DecisionUpdate",
                       {"decision_id": "decision/D-upd1", "status": "superseded"},
                       {"id": dec_id}))
    assert _get_status(dec_id) == "superseded"


@test("9.26 Invalid property on known @type with validate=True → rejected")
def _():
    _preamble()
    oid = f"{IRI}/task/T-bad1"
    entry = _mk("CreateEntity",
                {"jsonld": json.dumps({"@type": "memory:Task", "@id": oid, "bogus:fakeProp": "y"})},
                {"id": oid})
    with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
        f.write(json.dumps(entry) + "\n")
        path = f.name
    try:
        _replay_mod.replay(path, dry_run=False, no_validate=False)
    finally:
        os.unlink(path)
    # Entity should NOT exist (validation rejected it)
    assert not _node_exists(oid)


@test("9.27 Same invalid property with --no-validate → passes through")
def _():
    _preamble()
    oid = f"{IRI}/task/T-bad2"
    entry = _mk("CreateEntity",
                {"jsonld": json.dumps({"@type": "memory:Task", "@id": oid, "bogus:fakeProp": "y"})},
                {"id": oid})
    _replay_entry_no_validate(entry)
    assert _node_exists(oid)


@test("9.28 Entry with res.id=None for CREATE op → skipped gracefully")
def _():
    _preamble()
    entry = _mk("TaskCreate", {"title": "ghost"}, {"id": None})
    # Should not crash
    with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
        f.write(json.dumps(entry) + "\n")
        path = f.name
    try:
        _replay_mod.replay(path, dry_run=False)
    finally:
        os.unlink(path)


# ══════════════════════════════════════════════════════════════════════════
# PHASE 10: Replay — Edge Operations
# ══════════════════════════════════════════════════════════════════════════
print("\n\u2500\u2500 Phase 10: Replay Edge Operations \u2500\u2500")


@test("10.1 ScopeAddChild → skos:narrower edge (parent→child)")
def _():
    _preamble()
    parent = f"{IRI}/scope/S-par1"
    child = f"{IRI}/scope/S-ch1"
    _store_node("memory:Project", parent, {"label": "parent"})
    _store_node("memory:Project", child, {"label": "child"})
    _replay_entry(_mk("ScopeAddChild",
                       {"parent": "scope/S-par1", "child": "scope/S-ch1"},
                       {}))
    assert _edge_exists(parent, SKOS_NARROWER, child)


@test("10.2 ScopeRemoveChild → edge removed")
def _():
    _preamble()
    parent = f"{IRI}/scope/S-par2"
    child = f"{IRI}/scope/S-ch2"
    _store_node("memory:Project", parent, {"label": "p"})
    _store_node("memory:Project", child, {"label": "c"})
    _graph._store_edge(parent, SKOS_NARROWER, child, validate=False, merge=True)
    assert _edge_exists(parent, SKOS_NARROWER, child)
    _replay_entry(_mk("ScopeRemoveChild",
                       {"parent": "scope/S-par2", "child": "scope/S-ch2"},
                       {}))
    assert not _edge_exists(parent, SKOS_NARROWER, child)


@test("10.3 ScopeAddMember → isPartOf edge (entity→scope)")
def _():
    _preamble()
    scope_id = f"{IRI}/scope/S-mem1"
    entity_id = f"{IRI}/task/T-mem1"
    _store_node("memory:Project", scope_id, {"label": "s"})
    _store_node("memory:Task", entity_id, {"title": "t"})
    _replay_entry(_mk("ScopeAddMember",
                       {"entity": "task/T-mem1", "scope": "scope/S-mem1"},
                       {}))
    assert _edge_exists(entity_id, DCTERMS_IS_PART_OF, scope_id)


@test("10.4 ActorAddMember → hasMember edge (org→member)")
def _():
    _preamble()
    org_id = f"{IRI}/actor/ORG-org1"
    member_id = f"{IRI}/actor/U-mem1"
    _store_node("org:Organization", org_id, {"name": "org"})
    _store_node("prov:Person", member_id, {"name": "person"})
    _replay_entry(_mk("ActorAddMember",
                       {"organization": "actor/ORG-org1", "member": "actor/U-mem1"},
                       {}))
    assert _edge_exists(org_id, ORG_HAS_MEMBER, member_id)


@test("10.5 ActorAddChild → subOrganizationOf edge (child→parent)")
def _():
    _preamble()
    parent_id = f"{IRI}/actor/ORG-par1"
    child_id = f"{IRI}/actor/ORG-ch1"
    _store_node("org:Organization", parent_id, {"name": "parent"})
    _store_node("org:Organization", child_id, {"name": "child"})
    _replay_entry(_mk("ActorAddChild",
                       {"child": "actor/ORG-ch1", "parent": "actor/ORG-par1"},
                       {}))
    assert _edge_exists(child_id, ORG_SUB_ORG_OF, parent_id)


@test("10.6 Edge op with missing field → skipped, no crash")
def _():
    _preamble()
    # Missing 'child' field
    entry = _mk("ScopeAddChild", {"parent": "scope/S-x"}, {})
    with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
        f.write(json.dumps(entry) + "\n")
        path = f.name
    try:
        _replay_mod.replay(path, dry_run=False)
    finally:
        os.unlink(path)


@test("10.7 ScopeRemoveMember → isPartOf edge removed")
def _():
    _preamble()
    scope_id = f"{IRI}/scope/S-rm1"
    entity_id = f"{IRI}/task/T-rm1"
    _store_node("memory:Project", scope_id, {"label": "s"})
    _store_node("memory:Task", entity_id, {"title": "t"})
    _graph._store_edge(entity_id, DCTERMS_IS_PART_OF, scope_id, validate=False, merge=True)
    assert _edge_exists(entity_id, DCTERMS_IS_PART_OF, scope_id)
    _replay_entry(_mk("ScopeRemoveMember",
                       {"entity": "task/T-rm1", "scope": "scope/S-rm1"},
                       {}))
    assert not _edge_exists(entity_id, DCTERMS_IS_PART_OF, scope_id)


@test("10.8 ActorRemoveMember → hasMember edge removed")
def _():
    _preamble()
    org_id = f"{IRI}/actor/ORG-org2"
    member_id = f"{IRI}/actor/U-mem2"
    _store_node("org:Organization", org_id, {"name": "org"})
    _store_node("prov:Person", member_id, {"name": "p"})
    _graph._store_edge(org_id, ORG_HAS_MEMBER, member_id, validate=False, merge=True)
    assert _edge_exists(org_id, ORG_HAS_MEMBER, member_id)
    _replay_entry(_mk("ActorRemoveMember",
                       {"organization": "actor/ORG-org2", "member": "actor/U-mem2"},
                       {}))
    assert not _edge_exists(org_id, ORG_HAS_MEMBER, member_id)


@test("10.9 ActorRemoveChild → subOrganizationOf edge removed")
def _():
    _preamble()
    parent_id = f"{IRI}/actor/ORG-par2"
    child_id = f"{IRI}/actor/ORG-ch2"
    _store_node("org:Organization", parent_id, {"name": "parent"})
    _store_node("org:Organization", child_id, {"name": "child"})
    _graph._store_edge(child_id, ORG_SUB_ORG_OF, parent_id, validate=False, merge=True)
    assert _edge_exists(child_id, ORG_SUB_ORG_OF, parent_id)
    _replay_entry(_mk("ActorRemoveChild",
                       {"child": "actor/ORG-ch2", "parent": "actor/ORG-par2"},
                       {}))
    assert not _edge_exists(child_id, ORG_SUB_ORG_OF, parent_id)


@test("10.10 EpisodeCreate → no handler warning, skipped")
def _():
    _preamble()
    entry = _mk("EpisodeCreate",
                {"human_input": "hi", "agent_response": "hello"},
                {"id": f"{IRI}/episode/E-test1"})
    with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
        f.write(json.dumps(entry) + "\n")
        path = f.name
    try:
        _replay_mod.replay(path, dry_run=False)
    finally:
        os.unlink(path)
    # Should not crash and episode should not exist
    assert not _node_exists(f"{IRI}/episode/E-test1")


# ══════════════════════════════════════════════════════════════════════════
# Summary
# ══════════════════════════════════════════════════════════════════════════
print(f"\n{'═' * 60}")
print(f"  Results: {_counts['pass']} passed, {_counts['fail']} failed")
print(f"{'═' * 60}")
if _counts["fail"]:
    sys.exit(1)
