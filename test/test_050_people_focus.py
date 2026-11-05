# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""People, Focus & Agent Delegation tests.

Scenario: Bob and Alice build a payment service across 3 projects.
A kiro-cli agent assists both. Exercises focus management, team
collaboration, agent delegation, task assignment, and provenance.

Design: features/people-focus-design.md
Scenario: features/people-focus-test-scenario.md
"""
import json, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__)))
from harness import (  # noqa: E402
    test, _preamble, _raw_query, json,
    ActorCreate, ActorAddMember, ActorRemoveMember,
    ActorAddChild, ActorRemoveChild, FocusGet,
    ScopeCreate, ScopeAddChild, ScopeAddMember, ScopeRemoveMember,
    TaskCreate, TaskUpdate, TaskList, Submit, Claim,
    GraphSearch, IBISCreateIssue, IBISAddPosition, TagCreate,
    PROV_PERSON, PROV_SOFTWARE_AGENT, ORG_ORGANIZATION,
    PROV_ATTRIBUTED_TO, PROV_GENERATED_BY, PROV_ACTED_ON_BEHALF,
    ORG_HAS_MEMBER, ORG_SUB_ORG_OF,
    MEMORY_ASSIGNED_TO, MEMORY_LOGIN, SCHEMA_NAME,
    MEMORY_TASK, MEMORY_STATUS,
    MEMORY_SESSION, MEMORY_INTERACTION,
    DCTERMS_IS_PART_OF, DCTERMS_CREATED, DCTERMS_TITLE, SKOS_NARROWER,
    MEMORY_FOCUS,
)

IDS = {}
_setup_done = False


def _setup():
    global _setup_done
    if _setup_done:
        return
    _setup_done = True
    _preamble()

    # ── Actors ──
    bob = json.loads(ActorCreate(kind="person", name="Bob", login="bob"))
    IDS["U_BOB"] = bob["id"]

    alice = json.loads(ActorCreate(kind="person", name="Alice", login="alice"))
    IDS["U_ALICE"] = alice["id"]

    agent = json.loads(ActorCreate(kind="agent", name="kiro-cli"))
    IDS["AG_KIRO"] = agent["id"]

    org = json.loads(ActorCreate(kind="organization", name="payments-team"))
    IDS["ORG_PAY"] = org["id"]

    # ── Team membership ──
    ActorAddMember(organization=IDS["ORG_PAY"], member=IDS["U_BOB"])
    ActorAddMember(organization=IDS["ORG_PAY"], member=IDS["U_ALICE"])

    # ── Projects ──
    s_pay = json.loads(ScopeCreate(name="payments-api", kind="project"))
    IDS["S_PAY"] = s_pay["id"]
    s_fraud = json.loads(ScopeCreate(name="fraud-detection", kind="project"))
    IDS["S_FRAUD"] = s_fraud["id"]
    s_merch = json.loads(ScopeCreate(name="merchant-portal", kind="project"))
    IDS["S_MERCH"] = s_merch["id"]

    # ── Tasks (T1 assigned, T2-T5 unassigned) ──
    t1 = json.loads(TaskCreate(title="Implement Stripe webhook", priority="critical",
                               assigned_to=IDS["U_BOB"], scope_id=IDS["S_PAY"]))
    IDS["T1"] = t1["id"]
    for i, title in enumerate(["Add idempotency keys", "Write PCI docs",
                                "Payment retry logic", "Implement refund API"], 2):
        t = json.loads(TaskCreate(title=title, priority="medium", scope_id=IDS["S_PAY"]))
        IDS[f"T{i}"] = t["id"]

    # Tasks for other projects
    t6 = json.loads(TaskCreate(title="Fraud scoring model", priority="high", scope_id=IDS["S_FRAUD"]))
    IDS["T6"] = t6["id"]
    t7 = json.loads(TaskCreate(title="Merchant onboarding flow", priority="medium", scope_id=IDS["S_MERCH"]))
    IDS["T7"] = t7["id"]


# ── Phase 1: Actor creation ───────────────────────────────────────────

@test("People: ActorCreate person with login", preamble=False)
def _():
    _setup()
    rows = _raw_query(f"MATCH (p:`{PROV_PERSON}` {{`{MEMORY_LOGIN}`: 'bob'}}) "
                      f"RETURN p.`{SCHEMA_NAME}` AS name", {})
    assert rows and rows[0]["name"] == "Bob"


@test("People: ActorCreate agent", preamble=False)
def _():
    rows = _raw_query(f"MATCH (a:`{PROV_SOFTWARE_AGENT}` {{`{SCHEMA_NAME}`: 'kiro-cli'}}) "
                      f"RETURN a.id AS id", {})
    assert rows


@test("People: ActorCreate organization", preamble=False)
def _():
    rows = _raw_query(f"MATCH (o:`{ORG_ORGANIZATION}` {{`{SCHEMA_NAME}`: 'payments-team'}}) "
                      f"RETURN o.id AS id", {})
    assert rows


@test("People: ActorCreate idempotent for same login", preamble=False)
def _():
    r = json.loads(ActorCreate(kind="person", name="Bob", login="bob"))
    assert r["id"] == IDS["U_BOB"]
    assert r.get("created") is False


@test("People: ActorCreate person requires login", preamble=False)
def _():
    r = json.loads(ActorCreate(kind="person", name="NoLogin"))
    assert "error" in r


@test("People: ActorCreate invalid kind returns error", preamble=False)
def _():
    r = json.loads(ActorCreate(kind="robot", name="Beep"))
    assert "error" in r


# ── Phase 1: Team membership ──────────────────────────────────────────

@test("People: ActorAddMember creates hasMember edge", preamble=False)
def _():
    rows = _raw_query(
        f"MATCH (o {{id: $oid}})-[:`{ORG_HAS_MEMBER}`]->(p {{id: $pid}}) RETURN p.id AS id",
        {"oid": IDS["ORG_PAY"], "pid": IDS["U_BOB"]})
    assert rows, "Bob should be a member of payments-team"


@test("People: ActorRemoveMember removes hasMember edge", preamble=False)
def _():
    # Add a temp member, then remove
    temp = json.loads(ActorCreate(kind="person", name="Temp", login="temp_user"))
    ActorAddMember(organization=IDS["ORG_PAY"], member=temp["id"])
    rows = _raw_query(f"MATCH (o {{id: $oid}})-[:`{ORG_HAS_MEMBER}`]->(p {{id: $pid}}) RETURN p.id",
                      {"oid": IDS["ORG_PAY"], "pid": temp["id"]})
    assert rows, "temp should be a member"
    ActorRemoveMember(organization=IDS["ORG_PAY"], member=temp["id"])
    rows = _raw_query(f"MATCH (o {{id: $oid}})-[:`{ORG_HAS_MEMBER}`]->(p {{id: $pid}}) RETURN p.id",
                      {"oid": IDS["ORG_PAY"], "pid": temp["id"]})
    assert not rows, "temp should be removed"


# ── Phase 1: Org nesting ─────────────────────────────────────────────

@test("People: ActorAddChild nests org under parent", preamble=False)
def _():
    parent = json.loads(ActorCreate(kind="organization", name="engineering"))
    ActorAddChild(parent=parent["id"], child=IDS["ORG_PAY"])
    rows = _raw_query(
        f"MATCH (c {{id: $cid}})-[:`{ORG_SUB_ORG_OF}`]->(p {{id: $pid}}) RETURN p.id AS id",
        {"cid": IDS["ORG_PAY"], "pid": parent["id"]})
    assert rows, "payments-team should be under engineering"
    # Cleanup
    ActorRemoveChild(parent=parent["id"], child=IDS["ORG_PAY"])


@test("People: ActorAddChild detects cycle", preamble=False)
def _():
    o1 = json.loads(ActorCreate(kind="organization", name="cycle-a"))
    o2 = json.loads(ActorCreate(kind="organization", name="cycle-b"))
    ActorAddChild(parent=o1["id"], child=o2["id"])
    r = json.loads(ActorAddChild(parent=o2["id"], child=o1["id"]))
    assert "error" in r, "Should detect cycle"


@test("People: ActorAddChild self-reference returns error", preamble=False)
def _():
    r = json.loads(ActorAddChild(parent=IDS["ORG_PAY"], child=IDS["ORG_PAY"]))
    assert "error" in r


# ── Phase 1: Task assignment as edge ──────────────────────────────────

@test("People: TaskCreate with assigned_to creates edge", preamble=False)
def _():
    rows = _raw_query(
        f"MATCH (t {{id: $tid}})-[:`{MEMORY_ASSIGNED_TO}`]->(p {{id: $pid}}) RETURN p.id AS id",
        {"tid": IDS["T1"], "pid": IDS["U_BOB"]})
    assert rows, "T1 should be assigned to Bob via edge"


@test("People: TaskCreate without assigned_to has no edge", preamble=False)
def _():
    rows = _raw_query(
        f"MATCH (t {{id: $tid}})-[:`{MEMORY_ASSIGNED_TO}`]->(p) RETURN p.id AS id",
        {"tid": IDS["T2"]})
    assert not rows, "T2 should be unassigned"


# ── Phase 2: Focus creation and context switching ─────────────────────

@test("Focus: FocusGet creates focus for (bob, payments-api)", preamble=False)
def _():
    r = json.loads(FocusGet(scope_id=IDS["S_PAY"], user="bob"))
    IDS["FC_B_PAY"] = r["id"]
    assert r["owner"] == IDS["U_BOB"]
    assert r["scope"] == IDS["S_PAY"]
    assert r["count"] == 0


@test("Focus: FocusGet is idempotent", preamble=False)
def _():
    r = json.loads(FocusGet(scope_id=IDS["S_PAY"], user="bob"))
    assert r["id"] == IDS["FC_B_PAY"], "Should return same focus"


@test("Focus: owner edge exists (wasAttributedTo)", preamble=False)
def _():
    rows = _raw_query(
        f"MATCH (f {{id: $fid}})-[:`{PROV_ATTRIBUTED_TO}`]->(p {{id: $pid}}) RETURN p.id AS id",
        {"fid": IDS["FC_B_PAY"], "pid": IDS["U_BOB"]})
    assert rows, "Focus should have wasAttributedTo edge to Bob"


@test("Focus: parent scope edge exists (narrower)", preamble=False)
def _():
    rows = _raw_query(
        f"MATCH (s {{id: $sid}})-[:`{SKOS_NARROWER}`]->(f {{id: $fid}}) RETURN f.id AS id",
        {"sid": IDS["S_PAY"], "fid": IDS["FC_B_PAY"]})
    assert rows, "payments-api should have narrower edge to focus"


@test("Focus: add items and query with append order", preamble=False)
def _():
    for tid in ["T1", "T2", "T3", "T4", "T5"]:
        ScopeAddMember(scope=IDS["FC_B_PAY"], entity=IDS[tid])
    r = json.loads(FocusGet(scope_id=IDS["S_PAY"], user="bob"))
    assert r["count"] == 5
    # Verify append order — T1 added first, T5 last
    ids = [item["id"] for item in r["items"]]
    assert ids[0] == IDS["T1"], "First item should be T1"
    assert ids[-1] == IDS["T5"], "Last item should be T5"
    # CBD: items include type, status, priority, created, added_at
    t1 = r["items"][0]
    assert "type" in t1, "CBD should include type"
    assert t1.get("status") == "backlog", f"Expected backlog, got {t1.get('status')}"
    assert "created" in t1, "CBD should include created"
    assert t1.get("title"), "CBD should include title for tasks"
    assert t1.get("priority"), "CBD should include priority"
    assert t1.get("added_at"), "CBD should include added_at"


@test("Focus: membership edge has dcterms:created", preamble=False)
def _():
    rows = _raw_query(
        f"MATCH (t {{id: $tid}})-[r:`{DCTERMS_IS_PART_OF}`]->(f {{id: $fid}}) "
        f"RETURN r.`{DCTERMS_CREATED}` AS added_at",
        {"tid": IDS["T1"], "fid": IDS["FC_B_PAY"]})
    assert rows and rows[0]["added_at"], "Membership edge should have dcterms:created"


@test("Focus: context switch — bob creates focus for fraud-detection", preamble=False)
def _():
    r = json.loads(FocusGet(scope_id=IDS["S_FRAUD"], user="bob"))
    IDS["FC_B_FRAUD"] = r["id"]
    assert r["count"] == 0
    ScopeAddMember(scope=IDS["FC_B_FRAUD"], entity=IDS["T6"])
    r2 = json.loads(FocusGet(scope_id=IDS["S_FRAUD"], user="bob"))
    assert r2["count"] == 1


@test("Focus: context switch — bob creates focus for merchant-portal", preamble=False)
def _():
    r = json.loads(FocusGet(scope_id=IDS["S_MERCH"], user="bob"))
    IDS["FC_B_MERCH"] = r["id"]
    ScopeAddMember(scope=IDS["FC_B_MERCH"], entity=IDS["T7"])
    r2 = json.loads(FocusGet(scope_id=IDS["S_MERCH"], user="bob"))
    assert r2["count"] == 1, "Merchant focus should have 1 item"


@test("Focus: FocusGet create=False returns error when no focus", preamble=False)
def _():
    r = json.loads(FocusGet(scope_id=IDS["S_PAY"], user="nobody", create=False))
    assert "error" in r


@test("Focus: FocusGet empty user returns error", preamble=False)
def _():
    r = json.loads(FocusGet(scope_id=IDS["S_PAY"], user=""))
    assert "error" in r


# ── Phase 3: Focus split workflow ─────────────────────────────────────

@test("Focus: split — move low-priority items to sub-focus", preamble=False)
def _():
    # Create sub-focus for deferred items
    later = json.loads(ScopeCreate(name="bob-pay-later", kind="focus"))
    IDS["FC_LATER"] = later["id"]
    ScopeAddChild(parent=IDS["FC_B_PAY"], child=IDS["FC_LATER"])
    # Move T3 (PCI docs, low priority) and T5 (refund API) to later
    for tid in ["T3", "T5"]:
        ScopeRemoveMember(scope=IDS["FC_B_PAY"], entity=IDS[tid])
        ScopeAddMember(scope=IDS["FC_LATER"], entity=IDS[tid])
    # Verify
    r = json.loads(FocusGet(scope_id=IDS["S_PAY"], user="bob"))
    assert r["count"] == 3, f"Main focus should have 3 items, got {r['count']}"
    later_items = _raw_query(
        f"MATCH (t)-[:`{DCTERMS_IS_PART_OF}`]->(f {{id: $fid}}) RETURN t.id AS id",
        {"fid": IDS["FC_LATER"]})
    assert len(later_items) == 2, "Later focus should have 2 items"


# ── Phase 3: Team shared focus ────────────────────────────────────────

@test("Focus: team shared focus via organization owner", preamble=False)
def _():
    # Create alice's person node and a team focus
    alice_focus = json.loads(FocusGet(scope_id=IDS["S_PAY"], user="alice"))
    IDS["FC_A_PAY"] = alice_focus["id"]
    # Alice adds T2 to her focus (Bob also has it in his)
    ScopeAddMember(scope=IDS["FC_A_PAY"], entity=IDS["T2"])
    # Verify multi-owner: T2 is in both Bob's and Alice's focus
    bob_r = json.loads(FocusGet(scope_id=IDS["S_PAY"], user="bob"))
    alice_r = json.loads(FocusGet(scope_id=IDS["S_PAY"], user="alice"))
    bob_ids = [i["id"] for i in bob_r["items"]]
    alice_ids = [i["id"] for i in alice_r["items"]]
    assert IDS["T2"] in bob_ids, "T2 should be in Bob's focus"
    assert IDS["T2"] in alice_ids, "T2 should be in Alice's focus"


# ── Phase 4: Task reassignment ────────────────────────────────────────

@test("Focus: reassign task — TaskUpdate replaces edge", preamble=False)
def _():
    # T1 is assigned to Bob. Reassign to Alice via TaskUpdate.
    TaskUpdate(task_id=IDS["T1"], assigned_to=IDS["U_ALICE"])
    rows = _raw_query(
        f"MATCH (t {{id: $tid}})-[:`{MEMORY_ASSIGNED_TO}`]->(p) RETURN p.id AS id",
        {"tid": IDS["T1"]})
    assert len(rows) == 1 and rows[0]["id"] == IDS["U_ALICE"], "T1 should be assigned to Alice"


# ── Phase 4b: CBD (_compact_iri, _describe) ───────────────────────────

@test("CBD: _compact_iri compacts known properties and prefixes", preamble=False)
def _():
    from neptune_memory.graph import _compact_iri, DCTERMS_TITLE, MEMORY
    assert _compact_iri(DCTERMS_TITLE) == "title"
    assert _compact_iri(MEMORY + "priority") == "priority"
    assert _compact_iri(MEMORY + "xyzzy") == "memory:xyzzy"  # prefix fallback
    assert _compact_iri("http://example.org/foo") == "http://example.org/foo"  # unknown
    # Namespace IRI itself should NOT compact to bare prefix name
    assert _compact_iri(MEMORY) == "memory:", f"Namespace IRI should get prefix:, got {_compact_iri(MEMORY)}"


@test("CBD: _describe returns None for nonexistent node", preamble=False)
def _():
    from neptune_memory.graph import _describe
    assert _describe("http://localhost:9876/task/T-00000000") is None


@test("CBD: _describe_batch empty list returns empty dict", preamble=False)
def _():
    from neptune_memory.graph import _describe_batch
    assert _describe_batch([]) == {}


@test("CBD: _describe returns properties, type, status, edges for task", preamble=False)
def _():
    from neptune_memory.graph import _describe, _store_edge, DCTERMS_SUBJECT
    # Tag T1 so we can test tags in CBD
    tag = json.loads(TagCreate(label="cbd-test-tag", facet="domain", echo=False))
    _store_edge(IDS["T1"], DCTERMS_SUBJECT, tag["id"], validate=False)
    desc = _describe(IDS["T1"])
    assert desc is not None
    assert desc["id"] == IDS["T1"]
    assert "memory:Task" in desc["type"]
    assert desc.get("status") == "backlog", f"Expected backlog, got {desc.get('status')}"
    assert desc.get("created"), "Task should have created"
    assert desc.get("title"), "Task should have title"
    assert desc.get("priority"), "Task should have priority"
    assert "cbd-test-tag" in desc.get("tags", []), f"Expected tag in {desc.get('tags')}"
    # T1 is in FC_B_PAY scope → outbound dcterms:isPartOf edge
    edges = desc.get("edges", {})
    assert "dcterms:isPartOf" in edges, f"Expected dcterms:isPartOf in {list(edges)}"
    # T1 was assigned to Alice → outbound memory:assigned_to edge with name
    assert "memory:assigned_to" in edges, f"Expected memory:assigned_to in {list(edges)}"
    assigned = edges["memory:assigned_to"]
    assert any(t.get("name") for t in assigned), "Assigned person should have name"
    # Scope target should have a name
    scope_targets = edges["dcterms:isPartOf"]
    assert any(t.get("name") for t in scope_targets), "Scope edge target should have name"


@test("CBD: _describe on issue shows inbound position edges", preamble=False)
def _():
    from neptune_memory.graph import _describe
    # Create an issue with a position to test inbound edges and description display name
    issue = json.loads(IBISCreateIssue(text="CBD test question?", scope_id=IDS["S_PAY"], echo=False))
    pos = json.loads(IBISAddPosition(text="CBD test answer", addresses=issue["id"], echo=False))
    desc = _describe(issue["id"])
    assert desc is not None
    assert "ibis:Issue" in desc["type"]
    assert desc.get("status") == "open"
    assert desc.get("description") == "CBD test question?"
    edges = desc.get("edges", {})
    # Position responds-to Issue → inbound edge on Issue
    assert "^ibis:responds-to" in edges, f"Expected ^ibis:responds-to in {list(edges)}"
    # The position target should have a name (from dcterms:description)
    pos_entries = edges["^ibis:responds-to"]
    assert any(e.get("name") for e in pos_entries), "Position should have name from description"


@test("CBD: _describe_batch returns multiple nodes", preamble=False)
def _():
    from neptune_memory.graph import _describe_batch
    descs = _describe_batch([IDS["T1"], IDS["T2"]])
    assert IDS["T1"] in descs and IDS["T2"] in descs
    assert descs[IDS["T1"]]["id"] != descs[IDS["T2"]]["id"]
    # Mix of existing and nonexistent
    descs2 = _describe_batch([IDS["T1"], "http://localhost:9876/task/T-00000000"])
    assert IDS["T1"] in descs2
    assert "http://localhost:9876/task/T-00000000" not in descs2


# ── Phase 5: Cross-project focus query ────────────────────────────────

@test("Focus: cross-project query — all of bob's focus items", preamble=False)
def _():
    rows = _raw_query(
        f"MATCH (f:`{MEMORY_FOCUS}`)-[:`{PROV_ATTRIBUTED_TO}`]->(p {{`{MEMORY_LOGIN}`: 'bob'}}), "
        f"(item)-[:`{DCTERMS_IS_PART_OF}`]->(f) "
        f"RETURN item.id AS id, f.id AS focus_id",
        {})
    # Bob has items in payments (3 after split), fraud (1), merchant (1) = 5
    assert len(rows) == 5, f"Bob should have 5 focus items across projects, got {len(rows)}"


# ── Phase 6: Focus ≠ assignment ───────────────────────────────────────

@test("Focus: assignment and focus are orthogonal", preamble=False)
def _():
    # T1 is assigned to Alice but still in Bob's focus (he's tracking it)
    bob_r = json.loads(FocusGet(scope_id=IDS["S_PAY"], user="bob"))
    bob_ids = [i["id"] for i in bob_r["items"]]
    assert IDS["T1"] in bob_ids, "T1 should still be in Bob's focus"
    assigned = _raw_query(
        f"MATCH (t {{id: $tid}})-[:`{MEMORY_ASSIGNED_TO}`]->(p) RETURN p.id AS id",
        {"tid": IDS["T1"]})
    assert assigned[0]["id"] == IDS["U_ALICE"], "T1 should be assigned to Alice"


# ── Phase 6: Done-item cleanup ────────────────────────────────────────

@test("Focus: complete task and remove from focus", preamble=False)
def _():
    Submit(task_id=IDS["T1"])
    Claim(task_id=IDS["T1"])
    TaskUpdate(task_id=IDS["T1"], status="done")
    ScopeRemoveMember(scope=IDS["FC_B_PAY"], entity=IDS["T1"])
    r = json.loads(FocusGet(scope_id=IDS["S_PAY"], user="bob"))
    item_ids = [i["id"] for i in r["items"]]
    assert IDS["T1"] not in item_ids, "T1 should be removed from focus after done"
    assert r["count"] == 2, f"Focus should have 2 items after cleanup, got {r['count']}"


# ── GraphSearch integration ───────────────────────────────────────────

@test("People: GraphSearch finds person by type", preamble=False)
def _():
    r = json.loads(GraphSearch("Bob", types=["person"]))
    assert len(r.get("results", [])) > 0, "Should find Bob via GraphSearch"


@test("People: GraphSearch finds organization by type", preamble=False)
def _():
    r = json.loads(GraphSearch("payments-team", types=["organization"]))
    assert len(r.get("results", [])) > 0, "Should find payments-team via GraphSearch"


# ═══════════════════════════════════════════════════════════════════════
# Missing UC tests
# ═══════════════════════════════════════════════════════════════════════

@test("People: ActorAddMember idempotent re-add", preamble=False)
def _():
    ActorAddMember(organization=IDS["ORG_PAY"], member=IDS["U_BOB"])
    rows = _raw_query(
        f"MATCH (o {{id: $oid}})-[r:`{ORG_HAS_MEMBER}`]->(p {{id: $pid}}) RETURN count(r) AS cnt",
        {"oid": IDS["ORG_PAY"], "pid": IDS["U_BOB"]})
    assert rows[0]["cnt"] == 1, "Should have exactly one hasMember edge"

@test("People: ActorRemoveMember preserves person node", preamble=False)
def _():
    temp = json.loads(ActorCreate(kind="person", name="PreserveMe", login="preserve_me"))
    ActorAddMember(organization=IDS["ORG_PAY"], member=temp["id"])
    ActorRemoveMember(organization=IDS["ORG_PAY"], member=temp["id"])
    rows = _raw_query(f"MATCH (p {{id: $pid}}) RETURN p.id AS id", {"pid": temp["id"]})
    assert rows, "Person node should still exist after removal from org"

@test("People: no humanId property on any node", preamble=False)
def _():
    rows = _raw_query("MATCH (n) WHERE n.`http://aws.amazon.com/neptune/memory/vocab#humanId` IS NOT NULL RETURN count(n) AS c", {})
    assert rows[0]["c"] == 0, "No nodes should have humanId property"

@test("Focus: ScopeAddMember idempotent preserves timestamp", preamble=False)
def _():
    # Use T2 which is still in Bob's focus (T1 was removed in done-cleanup test)
    rows1 = _raw_query(
        f"MATCH (t {{id: $tid}})-[r:`{DCTERMS_IS_PART_OF}`]->(f {{id: $fid}}) "
        f"RETURN r.`{DCTERMS_CREATED}` AS ts",
        {"tid": IDS["T2"], "fid": IDS["FC_B_PAY"]})
    ts1 = rows1[0]["ts"]
    ScopeAddMember(scope=IDS["FC_B_PAY"], entity=IDS["T2"])  # re-add
    rows2 = _raw_query(
        f"MATCH (t {{id: $tid}})-[r:`{DCTERMS_IS_PART_OF}`]->(f {{id: $fid}}) "
        f"RETURN r.`{DCTERMS_CREATED}` AS ts",
        {"tid": IDS["T2"], "fid": IDS["FC_B_PAY"]})
    assert rows2[0]["ts"] == ts1, "Idempotent re-add should preserve original timestamp"

@test("Focus: done item still exists in graph", preamble=False)
def _():
    # T1 was marked done and removed from focus in earlier test
    rows = _raw_query(f"MATCH (t {{id: $tid}}) RETURN t.`{DCTERMS_TITLE}` AS title",
                      {"tid": IDS["T1"]})
    assert rows, "Done task should still exist in graph"

@test("Focus: move item between focuses", preamble=False)
def _():
    # Move T4 from Bob's payments focus to fraud focus
    ScopeRemoveMember(scope=IDS["FC_B_PAY"], entity=IDS["T4"])
    ScopeAddMember(scope=IDS["FC_B_FRAUD"], entity=IDS["T4"])
    pay_r = json.loads(FocusGet(scope_id=IDS["S_PAY"], user="bob"))
    fraud_r = json.loads(FocusGet(scope_id=IDS["S_FRAUD"], user="bob"))
    pay_ids = [i["id"] for i in pay_r["items"]]
    fraud_ids = [i["id"] for i in fraud_r["items"]]
    assert IDS["T4"] not in pay_ids, "T4 should not be in payments focus"
    assert IDS["T4"] in fraud_ids, "T4 should be in fraud focus"
    # Move back for other tests
    ScopeRemoveMember(scope=IDS["FC_B_FRAUD"], entity=IDS["T4"])
    ScopeAddMember(scope=IDS["FC_B_PAY"], entity=IDS["T4"])

@test("People: TaskList filter by assignee edge", preamble=False)
def _():
    r = json.loads(TaskList(scope_id=IDS["S_PAY"], assigned_to=IDS["U_ALICE"]))
    ids = [t["id"] for t in r["tasks"]]
    assert IDS["T1"] in ids, "T1 (assigned to Alice) should appear in filtered list"

# ═══════════════════════════════════════════════════════════════════════
# Validation tests — edge domain/range checks
# ═══════════════════════════════════════════════════════════════════════

@test("Validate: ActorAddMember rejects Person as organization", preamble=False)
def _():
    r = json.loads(ActorAddMember(organization=IDS["U_BOB"], member=IDS["U_ALICE"]))
    assert "error" in r, "Person as organization should fail domain check"

@test("Validate: ActorAddMember rejects Task as member", preamble=False)
def _():
    r = json.loads(ActorAddMember(organization=IDS["ORG_PAY"], member=IDS["T2"]))
    assert "error" in r, "Task as member should fail range check"

@test("Validate: ActorAddMember validate=False bypasses check", preamble=False)
def _():
    r = json.loads(ActorAddMember(organization=IDS["U_BOB"], member=IDS["U_ALICE"], validate=False))
    assert "error" not in r, "validate=False should bypass domain check"
    # Cleanup
    _raw_query(f"MATCH (o {{id: $oid}})-[r:`{ORG_HAS_MEMBER}`]->(m {{id: $mid}}) DELETE r",
               {"oid": IDS["U_BOB"], "mid": IDS["U_ALICE"]})

@test("Validate: ActorRemoveMember succeeds regardless of source type", preamble=False)
def _():
    """_remove_edge has no domain/range validation — always allow cleanup."""
    r = json.loads(ActorRemoveMember(organization=IDS["U_BOB"], member=IDS["U_ALICE"]))
    assert "error" not in r, f"Remove should succeed: {r}"

@test("Validate: ActorAddChild rejects Person as parent", preamble=False)
def _():
    r = json.loads(ActorAddChild(parent=IDS["U_BOB"], child=IDS["ORG_PAY"]))
    assert "error" in r, "Person as parent should fail domain check"

@test("Validate: ActorAddChild rejects Person as child", preamble=False)
def _():
    r = json.loads(ActorAddChild(parent=IDS["ORG_PAY"], child=IDS["U_BOB"]))
    assert "error" in r, "Person as child should fail range check"

@test("Validate: ActorAddChild validate=False bypasses check", preamble=False)
def _():
    r = json.loads(ActorAddChild(parent=IDS["U_BOB"], child=IDS["ORG_PAY"], validate=False))
    assert "error" not in r, "validate=False should bypass"
    # Cleanup
    _raw_query(f"MATCH (c {{id: $cid}})-[r:`{ORG_SUB_ORG_OF}`]->(p {{id: $pid}}) DELETE r",
               {"cid": IDS["ORG_PAY"], "pid": IDS["U_BOB"]})

@test("Validate: ActorRemoveChild succeeds regardless of source type", preamble=False)
def _():
    """_remove_edge has no domain/range validation — always allow cleanup."""
    r = json.loads(ActorRemoveChild(parent=IDS["U_BOB"], child=IDS["ORG_PAY"]))
    assert "error" not in r, f"Remove should succeed: {r}"

@test("Validate: TaskCreate rejects Scope as assignee", preamble=False)
def _():
    r = json.loads(TaskCreate(title="Bad assign", priority="low", assigned_to=IDS["S_PAY"],
                              scope_id=IDS["S_PAY"]))
    assert "error" in r, "Scope as assignee should fail range check"

@test("Validate: TaskUpdate rejects Scope as assignee", preamble=False)
def _():
    r = json.loads(TaskUpdate(task_id=IDS["T2"], assigned_to=IDS["S_PAY"]))
    assert "error" in r, "Scope as assignee should fail range check"

@test("Validate: TaskCreate validate=False bypasses assignee check", preamble=False)
def _():
    r = json.loads(TaskCreate(title="Bypass assign", priority="low",
                              assigned_to=IDS["S_PAY"], validate=False,
                              scope_id=IDS["S_PAY"]))
    assert "error" not in r, "validate=False should bypass"
    # Cleanup
    _raw_query(f"MATCH (t {{id: $tid}})-[r:`{MEMORY_ASSIGNED_TO}`]->() DELETE r",
               {"tid": r["id"]})


# ═══════════════════════════════════════════════════════════════════════
# UC6: Provenance chain traversal
# ═══════════════════════════════════════════════════════════════════════

@test("Provenance: full chain Issue → Interaction → Session → Agent → Person", preamble=False)
def _():
    issue = json.loads(IBISCreateIssue(text="RSA or ECDSA for token signing?"))
    ScopeAddMember(scope=IDS["S_PAY"], entity=issue["id"])
    rows = _raw_query(
        f"MATCH (e {{id: $id}})"
        f"-[:`{PROV_GENERATED_BY}`]->(int:`{MEMORY_INTERACTION}`)"
        f"-[:`{DCTERMS_IS_PART_OF}`]->(s:`{MEMORY_SESSION}`)"
        f"-[:`{PROV_ATTRIBUTED_TO}`]->(ag:`{PROV_SOFTWARE_AGENT}`) "
        f"RETURN ag.`{SCHEMA_NAME}` AS agent, s.id AS session",
        {"id": issue["id"]})
    assert rows, "Full provenance chain should be traversable"
    expected_agent = os.environ.get("NEPTUNE_MEMORY_AGENT_NAME", "kiro-cli")
    assert rows[0]["agent"] == expected_agent, f"Agent should be {expected_agent}, got {rows[0]['agent']}"

@test("Provenance: no wasAttributedTo string property in chain", preamble=False)
def _():
    rows = _raw_query(
        f"MATCH (n:`{MEMORY_SESSION}`) WHERE n.`{PROV_ATTRIBUTED_TO}` IS NOT NULL "
        f"RETURN count(n) AS c", {})
    assert rows[0]["c"] == 0, "No Session should have wasAttributedTo as string property"
    rows2 = _raw_query(
        f"MATCH (n:`{MEMORY_INTERACTION}`) WHERE n.`{PROV_ATTRIBUTED_TO}` IS NOT NULL "
        f"RETURN count(n) AS c", {})
    assert rows2[0]["c"] == 0, "No Interaction should have wasAttributedTo as string property"

# ═══════════════════════════════════════════════════════════════════════
# UC5: Agent handoff — new session reuses same agent node
# ═══════════════════════════════════════════════════════════════════════

@test("Handoff: new session reuses same SoftwareAgent node", preamble=False)
def _():
    import neptune_memory.graph as _g
    # Record current session and agent
    ses1 = _g._session_id_cached
    ag1 = _g._agent_node_id_cached
    # USI v10.1: a new session comes only from the launcher (the state file),
    # never minted by the server; simulate a relaunch handing
    # over a fresh id by pinning it in-process.
    import uuid
    _prev_pin = _g._session_pinned
    import neptune_memory.session_identity as _si_pin
    _prev_si_pin = _si_pin._pinned
    _g.pin_session_id(f"session/s-{uuid.uuid4().hex[:12]}")
    try:
        _g._interaction_seq = 0
        # Trigger new session via a tool call
        TaskCreate(title="Handoff test task", priority="low", scope_id=IDS["S_PAY"])
        ses2 = _g._session_id_cached
    finally:
        _g._session_pinned = _prev_pin  # cache keeps ses2, as before
        _si_pin._pinned = _prev_si_pin
    ag2 = _g._agent_node_id_cached
    assert ses2 != ses1, "New session should have different ID"
    assert ag2 == ag1, "Same SoftwareAgent node should be reused"

@test("Handoff: both sessions point to same agent", preamble=False)
def _():
    # Query agent nodes pointed to by sessions. Filter to sessions created
    # in this test run (not leftover from prior families in full suite).
    # The key invariant: all sessions with the same agent name share one node.
    agent_name = os.environ.get("NEPTUNE_MEMORY_AGENT_NAME", "kiro-cli")
    rows = _raw_query(
        f"MATCH (s:`{MEMORY_SESSION}`)-[:`{PROV_ATTRIBUTED_TO}`]->(ag:`{PROV_SOFTWARE_AGENT}`) "
        f"WHERE ag.`{SCHEMA_NAME}` = $name "
        f"RETURN DISTINCT ag.id AS aid",
        {"name": agent_name})
    assert len(rows) == 1, f"All sessions should point to same agent, got {len(rows)} distinct agents"

# ═══════════════════════════════════════════════════════════════════════
# UC8: Vacation — reassign tasks, remove from org
# ═══════════════════════════════════════════════════════════════════════

@test("Vacation: create alice's focus and assign task", preamble=False)
def _():
    t8 = json.loads(TaskCreate(title="3DS verification", priority="high",
                               scope_id=IDS["S_PAY"], assigned_to=IDS["U_ALICE"]))
    IDS["T8"] = t8["id"]
    # Alice's focus already exists from earlier test (FC_A_PAY)
    ScopeAddMember(scope=IDS["FC_A_PAY"], entity=IDS["T8"])
    r = json.loads(FocusGet(scope_id=IDS["S_PAY"], user="alice"))
    ids = [i["id"] for i in r["items"]]
    assert IDS["T8"] in ids, "T8 should be in Alice's focus"

@test("Vacation: reassign alice's task to bob", preamble=False)
def _():
    TaskUpdate(task_id=IDS["T8"], assigned_to=IDS["U_BOB"])
    rows = _raw_query(
        f"MATCH (t {{id: $tid}})-[:`{MEMORY_ASSIGNED_TO}`]->(p) RETURN p.id AS id",
        {"tid": IDS["T8"]})
    assert len(rows) == 1, f"Should have exactly 1 assignee, got {len(rows)}"
    assert rows[0]["id"] == IDS["U_BOB"], "T8 should now be assigned to Bob"
    # Move to Bob's focus
    ScopeRemoveMember(scope=IDS["FC_A_PAY"], entity=IDS["T8"])
    ScopeAddMember(scope=IDS["FC_B_PAY"], entity=IDS["T8"])

@test("Vacation: remove alice from org preserves person node", preamble=False)
def _():
    ActorRemoveMember(organization=IDS["ORG_PAY"], member=IDS["U_ALICE"])
    # Alice's person node still exists
    rows = _raw_query(f"MATCH (p {{id: $pid}}) RETURN p.id AS id", {"pid": IDS["U_ALICE"]})
    assert rows, "Alice's Person node should survive org removal"
    # Alice's focus still exists as historical record
    rows2 = _raw_query(f"MATCH (f {{id: $fid}}) RETURN f.id AS id", {"fid": IDS["FC_A_PAY"]})
    assert rows2, "Alice's focus should survive as historical record"
    # Re-add for subsequent tests
    ActorAddMember(organization=IDS["ORG_PAY"], member=IDS["U_ALICE"])

# ═══════════════════════════════════════════════════════════════════════
# UC10: Bulk cleanup — find and remove done items
# ═══════════════════════════════════════════════════════════════════════

@test("Cleanup: bulk query finds done items in focus", preamble=False)
def _():
    # T1 was marked done earlier. Add it back to focus for this test.
    ScopeAddMember(scope=IDS["FC_B_PAY"], entity=IDS["T1"])
    rows = _raw_query(
        f"MATCH (item)-[:`{DCTERMS_IS_PART_OF}`]->(f {{id: $fid}}), "
        f"(item)-[:`{MEMORY_STATUS}`]->"
        f"({{id: 'http://aws.amazon.com/neptune/memory/vocab#status-done'}}) "
        f"RETURN item.id AS id",
        {"fid": IDS["FC_B_PAY"]})
    done_ids = [r["id"] for r in rows]
    assert IDS["T1"] in done_ids, "T1 (done) should appear in bulk cleanup query"

@test("Cleanup: remove done items preserves graph nodes", preamble=False)
def _():
    # Remove all done items from focus
    rows = _raw_query(
        f"MATCH (item)-[:`{DCTERMS_IS_PART_OF}`]->(f {{id: $fid}}), "
        f"(item)-[:`{MEMORY_STATUS}`]->"
        f"({{id: 'http://aws.amazon.com/neptune/memory/vocab#status-done'}}) "
        f"RETURN item.id AS id",
        {"fid": IDS["FC_B_PAY"]})
    for r in rows:
        ScopeRemoveMember(scope=IDS["FC_B_PAY"], entity=r["id"])
    # Verify items still exist in graph
    for r in rows:
        check = _raw_query(f"MATCH (n {{id: $id}}) RETURN n.id AS id", {"id": r["id"]})
        assert check, f"Node {r['id']} should still exist after focus removal"

# ═══════════════════════════════════════════════════════════════════════
# UC3 deeper: sub-focus hierarchy queries
# ═══════════════════════════════════════════════════════════════════════

@test("Split: sub-focus is child of parent focus via narrower", preamble=False)
def _():
    rows = _raw_query(
        f"MATCH (p {{id: $pid}})-[:`{SKOS_NARROWER}`]->(c {{id: $cid}}) RETURN c.id AS id",
        {"pid": IDS["FC_B_PAY"], "cid": IDS["FC_LATER"]})
    assert rows, "Sub-focus should be linked via skos:narrower"

@test("Split: subtree query finds items in parent and child focuses", preamble=False)
def _():
    rows = _raw_query(
        f"MATCH (f {{id: $fid}})-[:`{SKOS_NARROWER}`*0..]->(sub) "
        f"MATCH (item)-[:`{DCTERMS_IS_PART_OF}`]->(sub) "
        f"RETURN DISTINCT item.id AS id",
        {"fid": IDS["FC_B_PAY"]})
    ids = {r["id"] for r in rows}
    # Parent focus has T2, T4 (T1 done+removed, T3/T5 in sub-focus, T8 added in vacation)
    # Sub-focus has T3, T5
    assert IDS["T3"] in ids, "T3 (in sub-focus) should appear in subtree query"
    assert IDS["T5"] in ids, "T5 (in sub-focus) should appear in subtree query"

# ═══════════════════════════════════════════════════════════════════════
# UC4: org-owned focus via GraphQuery
# ═══════════════════════════════════════════════════════════════════════

@test("OrgFocus: create org-owned focus via ScopeCreate + _store_edge pattern", preamble=False)
def _():
    # FocusGet only supports user (login), not org. Org-owned focus uses primitives.
    from harness import _store_edge
    fc = json.loads(ScopeCreate(name="payments-team-sprint-12", kind="focus"))
    IDS["FC_TEAM"] = fc["id"]
    _store_edge(fc["id"], PROV_ATTRIBUTED_TO, IDS["ORG_PAY"], validate=False, merge=False)
    ScopeAddChild(parent=IDS["S_PAY"], child=fc["id"])
    ScopeAddMember(scope=fc["id"], entity=IDS["T2"])
    # Verify org owns the focus
    rows = _raw_query(
        f"MATCH (f {{id: $fid}})-[:`{PROV_ATTRIBUTED_TO}`]->(o:`{ORG_ORGANIZATION}`) RETURN o.id AS id",
        {"fid": fc["id"]})
    assert rows and rows[0]["id"] == IDS["ORG_PAY"], "Focus should be owned by org"

@test("OrgFocus: query team focus items via org traversal", preamble=False)
def _():
    rows = _raw_query(
        f"MATCH (o {{id: $oid}})<-[:`{PROV_ATTRIBUTED_TO}`]-(f:`{MEMORY_FOCUS}`) "
        f"MATCH (item)-[:`{DCTERMS_IS_PART_OF}`]->(f) "
        f"RETURN item.id AS id",
        {"oid": IDS["ORG_PAY"]})
    ids = {r["id"] for r in rows}
    assert IDS["T2"] in ids, "T2 should be in org-owned focus"

# ═══════════════════════════════════════════════════════════════════════
# UC7: cross-project query excludes sub-focus and org-owned focus
# ═══════════════════════════════════════════════════════════════════════

@test("CrossProject: person's focus items exclude org-owned focus", preamble=False)
def _():
    rows = _raw_query(
        f"MATCH (f:`{MEMORY_FOCUS}`)-[:`{PROV_ATTRIBUTED_TO}`]->"
        f"(p:`{PROV_PERSON}` {{`{MEMORY_LOGIN}`: 'bob'}}) "
        f"MATCH (item)-[:`{DCTERMS_IS_PART_OF}`]->(f) "
        f"RETURN item.id AS id, f.id AS focus_id",
        {})
    focus_ids = {r["focus_id"] for r in rows}
    assert IDS.get("FC_TEAM") not in focus_ids, "Org-owned focus should not appear in person query"

# ═══════════════════════════════════════════════════════════════════════
# UC9: assignment ≠ focus — query delegated items
# ═══════════════════════════════════════════════════════════════════════

@test("Delegated: create task assigned to alice, bob tracks in his focus", preamble=False)
def _():
    t9 = json.loads(TaskCreate(title="Review PCI audit", priority="high",
                               scope_id=IDS["S_PAY"], assigned_to=IDS["U_ALICE"]))
    IDS["T9"] = t9["id"]
    ScopeAddMember(scope=IDS["FC_B_PAY"], entity=IDS["T9"])

@test("Delegated: query items in my focus assigned to someone else", preamble=False)
def _():
    rows = _raw_query(
        f"MATCH (p {{id: $me}})<-[:`{PROV_ATTRIBUTED_TO}`]-(f:`{MEMORY_FOCUS}`) "
        f"MATCH (t:`{MEMORY_TASK}`)-[:`{DCTERMS_IS_PART_OF}`]->(f) "
        f"MATCH (t)-[:`{MEMORY_ASSIGNED_TO}`]->(assignee) "
        f"WHERE assignee.id <> $me "
        f"RETURN t.id AS id, assignee.`{SCHEMA_NAME}` AS assigned_to",
        {"me": IDS["U_BOB"]})
    ids = {r["id"] for r in rows}
    assert IDS["T9"] in ids, "T9 (assigned to alice, in bob's focus) should appear"
    names = {r["assigned_to"] for r in rows}
    assert "Alice" in names or "alice" in names, f"Assignee should be alice, got {names}"


if __name__ == "__main__":
    pass  # tests run via @test decorator registration
