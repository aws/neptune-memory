#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Phase 9-10: Replay entity and edge tests.

Replays individual audit entries into a fresh graph (port 9876) and verifies results.

A pytest file: collecting it needs no graph. Each @test case of the former
script is one pytest case, in the script's order. The module fixture fails
every case (never skips) when the endpoint or graph id is not a local test
graph, then imports the harness and binds the names the cases use.
"""
import importlib.util, json, os, sys, tempfile
from pathlib import Path

import pytest

_dir = os.path.dirname(os.path.abspath(__file__))
_project = os.path.dirname(_dir)

_LOCAL_HOSTS = ("://localhost", "://127.0.0.1", "://[::1]")
_GRAPH_CACHES = ("_client", "_graph_id", "_endpoint", "_gv_cache", "_gv_cache_ts",
                 "_session_id_cached", "_session_pinned", "_agent_node_id_cached",
                 "_person_node_id_cached", "_interaction_seq")
_VOCAB_NAMES = (
    "IBIS_RESPONDS_TO", "IBIS_SUPPORTS", "IBIS_OPPOSES",
    "MEMORY_GROUNDS", "MEMORY_BACKS", "MEMORY_STATUS", "MEMORY_ASSIGNED_TO",
    "DCTERMS_IS_PART_OF", "DCTERMS_TITLE",
    "ORG_HAS_MEMBER", "ORG_SUB_ORG_OF",
    "SKOS_NARROWER", "SKOS_PREF_LABEL",
    "IANA_LATEST_VER", "IANA_VER_HISTORY",
    "PROV", "OA_HAS_TARGET", "SCHEMA_RATING",
)

# Bound by graph_env (the script bound them at import): the harness
# preamble, neptune_memory.graph, the replay module, the endpoint IRI and
# the _VOCAB_NAMES constants (declared here so ruff's F821 check sees them).
_preamble = _clear = _graph = _replay_mod = IRI = None
(IBIS_RESPONDS_TO, IBIS_SUPPORTS, IBIS_OPPOSES,
    MEMORY_GROUNDS, MEMORY_BACKS, MEMORY_STATUS, MEMORY_ASSIGNED_TO,
    DCTERMS_IS_PART_OF, DCTERMS_TITLE,
    ORG_HAS_MEMBER, ORG_SUB_ORG_OF,
    SKOS_NARROWER, SKOS_PREF_LABEL,
    IANA_LATEST_VER, IANA_VER_HISTORY,
    PROV, OA_HAS_TARGET, SCHEMA_RATING) = (None,) * len(_VOCAB_NAMES)


@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """Default the target as the script did (NEPTUNE_GRAPH_ID=local, endpoint
    http://localhost:9876), check it is a local test graph, then import the
    harness, graph.py, the vocabulary names and bin/replay-audit.py. Every
    case fails (never skips) when the target is not a local test graph.

    os.environ, sys.path and graph.py's module caches are restored
    afterwards: another file may share the pytest process.
    """
    global _preamble, _clear, _graph, _replay_mod, IRI
    saved_env = os.environ.copy()
    saved_path = list(sys.path)
    saved_caches = None
    try:
        os.environ.setdefault("NEPTUNE_GRAPH_ID", "local")
        os.environ.setdefault("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:9876")
        ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
        if not ep or not any(h in ep for h in _LOCAL_HOSTS):
            pytest.fail(f"_batch56_tests.py requires a local endpoint; got {ep!r}",
                        pytrace=False)
        gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
        if not gid or gid.startswith("g-"):
            pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)
        sys.path.insert(0, _project)
        sys.path.insert(0, os.path.join(_project, "bin"))
        if _dir not in sys.path:
            sys.path.insert(0, _dir)
        import harness
        import neptune_memory.graph as g
        import neptune_memory.vocab as vocab
        saved_caches = {k: getattr(g, k) for k in _GRAPH_CACHES if hasattr(g, k)}
        _preamble, _clear, _graph = harness._preamble, harness._clear, g
        for n in _VOCAB_NAMES:
            globals()[n] = getattr(vocab, n)
        # Import replay module
        spec = importlib.util.spec_from_file_location(
            "replay_audit", os.path.join(_project, "bin", "replay-audit.py"))
        _replay_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_replay_mod)
        IRI = os.environ["NEPTUNE_ANALYTICS_ENDPOINT_URL"]
        yield
    finally:
        for n in _VOCAB_NAMES:
            globals()[n] = None
        os.environ.clear()
        os.environ.update(saved_env)
        sys.path[:] = saved_path
        if saved_caches is not None:
            import neptune_memory.graph as g
            for k, v in saved_caches.items():
                setattr(g, k, v)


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


def test_9_1_scopecreate_node_exists_with_correct_type():
    # Old case: '9.1 ScopeCreate → node exists with correct type'
    _preamble()
    oid = f"{IRI}/scope/S-test1"
    _replay_entry(_mk("ScopeCreate", {"name": "test-scope", "kind": "project"}, {"id": oid}))
    assert _node_exists(oid)


def test_9_2_taskcreate_node_status_backlog():
    # Old case: '9.2 TaskCreate → node + status(backlog)'
    _preamble()
    oid = f"{IRI}/task/T-test1"
    _replay_entry(_mk("TaskCreate", {"title": "my task", "priority": "high"}, {"id": oid}))
    assert _node_exists(oid)
    assert _get_status(oid) == "backlog"


def test_9_3_taskcreate_with_scope_id_ispartof_edge():
    # Old case: '9.3 TaskCreate with scope_id → isPartOf edge'
    _preamble()
    scope_id = f"{IRI}/scope/S-sc1"
    _store_node("memory:Project", scope_id, {"label": "sc"})
    oid = f"{IRI}/task/T-test2"
    _replay_entry(_mk("TaskCreate", {"title": "t", "scope_id": "scope/S-sc1"}, {"id": oid}))
    assert _edge_exists(oid, DCTERMS_IS_PART_OF, scope_id)


def test_9_4_taskcreate_with_assigned_to_assigned_to_edge():
    # Old case: '9.4 TaskCreate with assigned_to → assigned_to edge'
    _preamble()
    actor_id = f"{IRI}/actor/U-act1"
    _store_node("prov:Person", actor_id, {"name": "dev"})
    oid = f"{IRI}/task/T-test3"
    _replay_entry(_mk("TaskCreate", {"title": "t", "assigned_to": "actor/U-act1"}, {"id": oid}))
    assert _edge_exists(oid, MEMORY_ASSIGNED_TO, actor_id)


def test_9_5_ibiscreateissue_node_status_open():
    # Old case: '9.5 IBISCreateIssue → node + status(open)'
    _preamble()
    oid = f"{IRI}/issue/I-test1"
    _replay_entry(_mk("IBISCreateIssue", {"text": "question?"}, {"id": oid}))
    assert _node_exists(oid)
    assert _get_status(oid) == "open"


def test_9_6_ibisaddposition_responds_to_edge_to_issue():
    # Old case: '9.6 IBISAddPosition → responds-to edge to issue'
    _preamble()
    issue_id = f"{IRI}/issue/I-iss1"
    _store_node("ibis:Issue", issue_id, {"description": "q?"})
    oid = f"{IRI}/position/P-test1"
    _replay_entry(_mk("IBISAddPosition", {"text": "answer", "addresses": "issue/I-iss1"}, {"id": oid}))
    assert _edge_exists(oid, IBIS_RESPONDS_TO, issue_id)


def test_9_7_ibisaddargument_supports_edge_to_position():
    # Old case: '9.7 IBISAddArgument → supports edge to position'
    _preamble()
    pos_id = f"{IRI}/position/P-pos1"
    _store_node("ibis:Position", pos_id, {"description": "pos"})
    oid = f"{IRI}/argument/A-test1"
    _replay_entry(_mk("IBISAddArgument", {"claim": "because", "supports": "position/P-pos1"}, {"id": oid}))
    assert _edge_exists(oid, IBIS_SUPPORTS, pos_id)


def test_9_8_ibisaddargument_with_grounds_evidence_argument_edge():
    # Old case: '9.8 IBISAddArgument with grounds → evidence→argument edge'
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


def test_9_9_ibisaddevidence_grounds_edge_to_argument():
    # Old case: '9.9 IBISAddEvidence → grounds edge to argument'
    _preamble()
    arg_id = f"{IRI}/argument/A-arg1"
    _store_node("ibis:Argument", arg_id, {"claim": "c"})
    oid = f"{IRI}/evidence/EV-test1"
    _replay_entry(_mk("IBISAddEvidence",
                       {"summary": "data", "argument_id": "argument/A-arg1"},
                       {"id": oid}))
    assert _edge_exists(oid, MEMORY_GROUNDS, arg_id)


def test_9_10_ibisresolveissue_issue_resolved_position_adopted():
    # Old case: '9.10 IBISResolveIssue → issue resolved, position adopted'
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


def test_9_11_decisioncreate_node_status_active_rationale_edge():
    # Old case: '9.11 DecisionCreate → node + status(active) + rationale edge'
    _preamble()
    issue_id = f"{IRI}/issue/I-rat1"
    _store_node("ibis:Issue", issue_id, {"description": "why?"})
    oid = f"{IRI}/decision/D-test1"
    _replay_entry(_mk("DecisionCreate",
                       {"question": "q?", "answer": "a", "rationale_issue": "issue/I-rat1"},
                       {"id": oid}))
    assert _node_exists(oid)
    assert _get_status(oid) == "active"


def test_9_12_procedurecreate_procedure_procedureversion_nodes():
    # Old case: '9.12 ProcedureCreate → Procedure + ProcedureVersion nodes'
    _preamble()
    oid = f"{IRI}/procedure/PR-test1"
    ver_id = f"{IRI}/procedure/PR-test1-v1"
    _replay_entry(_mk("ProcedureCreate",
                       {"title": "proc", "body": "step 1"},
                       {"id": oid, "version_id": ver_id}))
    assert _node_exists(oid)
    assert _node_exists(ver_id)


def test_9_13_procedurecreate_latest_version_edge_proc_ver():
    # Old case: '9.13 ProcedureCreate → latest-version edge (Proc→Ver)'
    _preamble()
    oid = f"{IRI}/procedure/PR-test2"
    ver_id = f"{IRI}/procedure/PR-test2-v1"
    _replay_entry(_mk("ProcedureCreate",
                       {"title": "proc2", "body": "b"},
                       {"id": oid, "version_id": ver_id}))
    assert _edge_exists(oid, IANA_LATEST_VER, ver_id)


def test_9_14_procedurecreate_version_history_edge_ver_proc():
    # Old case: '9.14 ProcedureCreate → version-history edge (Ver→Proc)'
    _preamble()
    oid = f"{IRI}/procedure/PR-test3"
    ver_id = f"{IRI}/procedure/PR-test3-v1"
    _replay_entry(_mk("ProcedureCreate",
                       {"title": "proc3", "body": "b"},
                       {"id": oid, "version_id": ver_id}))
    assert _edge_exists(ver_id, IANA_VER_HISTORY, oid)


def test_9_15_procedureupdate_new_version_latest_version_updated():
    # Old case: '9.15 ProcedureUpdate → new version, latest-version updated'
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


def test_9_16_resourcecreate_node_status_active_source_property():
    # Old case: '9.16 ResourceCreate → node + status(active) + source property'
    _preamble()
    oid = f"{IRI}/resource/R-test1"
    _replay_entry(_mk("ResourceCreate",
                       {"uri": "https://example.com", "title": "doc"},
                       {"id": oid}))
    assert _node_exists(oid)
    assert _get_status(oid) == "active"


def test_9_16b_resourcecreate_with_tags_dcterms_subject_edges():
    # Old case: '9.16b ResourceCreate with tags → dcterms:subject edges'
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


def test_9_16c_resourcecreate_replay_with_new_params_source_format():
    # Old case: '9.16c ResourceCreate replay with new params (source, format)'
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


def test_9_16d_resourcecreate_replay_backward_compat_old_uri_param():
    # Old case: '9.16d ResourceCreate replay backward compat (old uri param)'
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


def test_9_17_constraintadd_node_no_status_edge():
    # Old case: '9.17 ConstraintAdd → node, NO status edge'
    _preamble()
    oid = f"{IRI}/constraint/CN-test1"
    _replay_entry(_mk("ConstraintAdd", {"text": "must do X", "source_decision": "decision/D-fake1"}, {"id": oid}))
    assert _node_exists(oid)
    assert _get_status(oid) is None


def test_9_18_constraintadd_with_source_issue_old_audit_wasderivedfrom_edge():
    # Old case: '9.18 ConstraintAdd with source_issue (old audit) → wasDerivedFrom edge'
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


def test_9_19_constraintadd_with_source_decision_new_wasderivedfrom_edge():
    # Old case: '9.19 ConstraintAdd with source_decision (new) → wasDerivedFrom edge'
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


def test_9_20_annotationcreate_oa_annotation_hastarget_edge_rating():
    # Old case: '9.20 AnnotationCreate → oa:Annotation + hasTarget edge + rating'
    _preamble()
    target_id = f"{IRI}/task/T-tgt1"
    _store_node("memory:Task", target_id, {"title": "tgt"})
    oid = f"{IRI}/annotation/AN-test1"
    _replay_entry(_mk("AnnotationCreate",
                       {"target_id": "task/T-tgt1", "rating": 4, "comment": "good"},
                       {"id": oid}))
    assert _node_exists(oid)
    assert _edge_exists(oid, OA_HAS_TARGET, target_id)


def test_9_21_tagcreate_skos_concept_preflabel_normalized():
    # Old case: '9.21 TagCreate → skos:Concept + prefLabel normalized'
    _preamble()
    oid = f"{IRI}/concept/CT-test1"
    _replay_entry(_mk("TagCreate", {"label": "My Tag", "facet": "domain"}, {"id": oid}))
    assert _node_exists(oid)
    rows = _graph._raw_query(
        f"MATCH (n {{id: $id}}) RETURN n.`{SKOS_PREF_LABEL}` AS lbl", {"id": oid})
    assert rows[0]["lbl"] == "my-tag"


def test_9_22_actorcreate_person_with_login():
    # Old case: '9.22 ActorCreate → person with login'
    _preamble()
    oid = f"{IRI}/actor/U-test1"
    _replay_entry(_mk("ActorCreate",
                       {"name": "Alice", "kind": "person", "login": "alice"},
                       {"id": oid}))
    assert _node_exists(oid)


def test_9_23_createentity_raw_json_ld_with_explicit_id():
    # Old case: '9.23 CreateEntity → raw JSON-LD with explicit @id'
    _preamble()
    oid = f"{IRI}/entity/X-test1"
    _replay_entry(_mk("CreateEntity",
                       {"jsonld": json.dumps({"@type": "memory:Task", "@id": oid, "title": "raw"})},
                       {"id": oid}))
    assert _node_exists(oid)


def test_9_24_taskupdate_status_change():
    # Old case: '9.24 TaskUpdate → status change'
    _preamble()
    task_id = f"{IRI}/task/T-upd1"
    _store_node("memory:Task", task_id, {"title": "t"})
    _graph._set_status(task_id, "backlog")
    _replay_entry(_mk("TaskUpdate",
                       {"task_id": "task/T-upd1", "status": "done"},
                       {"id": task_id}))
    assert _get_status(task_id) == "done"


def test_9_25_decisionupdate_status_change():
    # Old case: '9.25 DecisionUpdate → status change'
    _preamble()
    dec_id = f"{IRI}/decision/D-upd1"
    _store_node("memory:Decision", dec_id, {"question": "q", "answer": "a"})
    _graph._set_status(dec_id, "active")
    _replay_entry(_mk("DecisionUpdate",
                       {"decision_id": "decision/D-upd1", "status": "superseded"},
                       {"id": dec_id}))
    assert _get_status(dec_id) == "superseded"


def test_9_26_invalid_property_on_known_type_with_validate_true_rejected():
    # Old case: '9.26 Invalid property on known @type with validate=True → rejected'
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


def test_9_27_same_invalid_property_with_no_validate_passes_through():
    # Old case: '9.27 Same invalid property with --no-validate → passes through'
    _preamble()
    oid = f"{IRI}/task/T-bad2"
    entry = _mk("CreateEntity",
                {"jsonld": json.dumps({"@type": "memory:Task", "@id": oid, "bogus:fakeProp": "y"})},
                {"id": oid})
    _replay_entry_no_validate(entry)
    assert _node_exists(oid)


def test_9_28_entry_with_res_id_none_for_create_op_skipped_gracefully():
    # Old case: '9.28 Entry with res.id=None for CREATE op → skipped gracefully'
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


def test_10_1_scopeaddchild_skos_narrower_edge_parent_child():
    # Old case: '10.1 ScopeAddChild → skos:narrower edge (parent→child)'
    _preamble()
    parent = f"{IRI}/scope/S-par1"
    child = f"{IRI}/scope/S-ch1"
    _store_node("memory:Project", parent, {"label": "parent"})
    _store_node("memory:Project", child, {"label": "child"})
    _replay_entry(_mk("ScopeAddChild",
                       {"parent": "scope/S-par1", "child": "scope/S-ch1"},
                       {}))
    assert _edge_exists(parent, SKOS_NARROWER, child)


def test_10_2_scoperemovechild_edge_removed():
    # Old case: '10.2 ScopeRemoveChild → edge removed'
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


def test_10_3_scopeaddmember_ispartof_edge_entity_scope():
    # Old case: '10.3 ScopeAddMember → isPartOf edge (entity→scope)'
    _preamble()
    scope_id = f"{IRI}/scope/S-mem1"
    entity_id = f"{IRI}/task/T-mem1"
    _store_node("memory:Project", scope_id, {"label": "s"})
    _store_node("memory:Task", entity_id, {"title": "t"})
    _replay_entry(_mk("ScopeAddMember",
                       {"entity": "task/T-mem1", "scope": "scope/S-mem1"},
                       {}))
    assert _edge_exists(entity_id, DCTERMS_IS_PART_OF, scope_id)


def test_10_4_actoraddmember_hasmember_edge_org_member():
    # Old case: '10.4 ActorAddMember → hasMember edge (org→member)'
    _preamble()
    org_id = f"{IRI}/actor/ORG-org1"
    member_id = f"{IRI}/actor/U-mem1"
    _store_node("org:Organization", org_id, {"name": "org"})
    _store_node("prov:Person", member_id, {"name": "person"})
    _replay_entry(_mk("ActorAddMember",
                       {"organization": "actor/ORG-org1", "member": "actor/U-mem1"},
                       {}))
    assert _edge_exists(org_id, ORG_HAS_MEMBER, member_id)


def test_10_5_actoraddchild_suborganizationof_edge_child_parent():
    # Old case: '10.5 ActorAddChild → subOrganizationOf edge (child→parent)'
    _preamble()
    parent_id = f"{IRI}/actor/ORG-par1"
    child_id = f"{IRI}/actor/ORG-ch1"
    _store_node("org:Organization", parent_id, {"name": "parent"})
    _store_node("org:Organization", child_id, {"name": "child"})
    _replay_entry(_mk("ActorAddChild",
                       {"child": "actor/ORG-ch1", "parent": "actor/ORG-par1"},
                       {}))
    assert _edge_exists(child_id, ORG_SUB_ORG_OF, parent_id)


def test_10_6_edge_op_with_missing_field_skipped_no_crash():
    # Old case: '10.6 Edge op with missing field → skipped, no crash'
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


def test_10_7_scoperemovemember_ispartof_edge_removed():
    # Old case: '10.7 ScopeRemoveMember → isPartOf edge removed'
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


def test_10_8_actorremovemember_hasmember_edge_removed():
    # Old case: '10.8 ActorRemoveMember → hasMember edge removed'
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


def test_10_9_actorremovechild_suborganizationof_edge_removed():
    # Old case: '10.9 ActorRemoveChild → subOrganizationOf edge removed'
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


def test_10_10_episodecreate_no_handler_warning_skipped():
    # Old case: '10.10 EpisodeCreate → no handler warning, skipped'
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


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
