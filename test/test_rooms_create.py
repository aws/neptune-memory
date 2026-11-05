#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Rooms integration tests — T1 (room creation, genesis head) and T2 (rooms
are seen by existing Organization queries).

Spec: features/rooms/rooms-test-spec.md §Fixture, T1, T2.
Design: features/rooms/rooms-design.md §3.2, §3.3, §3.6 items 2-4;
genesis head, room = org:Organization.

No mocks. Real local Neptune Analytics container (endpoint from the
environment) and real Bedrock embeddings, as the rest of the suite.
Shared container: every entity name carries a uuid suffix, cleanup deletes
only ids this file created, and the graph is never cleared
(@test(..., preamble=False)).

Usage:
    NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:<port> \\
      AWS_DEFAULT_REGION=us-east-1 python3 test/test_rooms_create.py
"""
import json, os, sys, tempfile, uuid
from urllib.parse import urlparse
import logging; logging.getLogger("botocore").setLevel(logging.WARNING)

# ── Module-level local-endpoint guard ──────
# Checked before anything imports the graph client. harness.py repeats it.
_EP = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
if (urlparse(_EP).hostname or "") not in ("localhost", "127.0.0.1", "::1"):
    print(f"FATAL: test_rooms_create.py must run against a local container; "
          f"NEPTUNE_ANALYTICS_ENDPOINT_URL={_EP!r}")
    sys.exit(1)
if not os.environ.get("NEPTUNE_GRAPH_ID") or os.environ["NEPTUNE_GRAPH_ID"].startswith("g-"):
    print(f"FATAL: NEPTUNE_GRAPH_ID={os.environ.get('NEPTUNE_GRAPH_ID')!r} "
          "looks like a managed (production) graph")
    sys.exit(1)

# ── Temp HOME (harness rule) — keep AWS credentials resolvable ────────
_real_home = os.path.expanduser("~")
os.environ.setdefault("AWS_CONFIG_FILE", os.path.join(_real_home, ".aws", "config"))
os.environ.setdefault("AWS_SHARED_CREDENTIALS_FILE",
                      os.path.join(_real_home, ".aws", "credentials"))
_TMP_HOME = tempfile.mkdtemp(prefix="rooms-create-")
os.environ["HOME"] = _TMP_HOME
# Own session so Interaction counts are not disturbed by parallel workers.
# USI v10.1: no session env var and no on-demand mint; the
# session is pinned in-process below (after the harness import).
import secrets  # noqa: E402
_SESSION = f"s-{secrets.token_hex(6)}"

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403,E402
_graph.pin_session_id(f"session/{_SESSION}")  # this process is the agent
import boto3  # noqa: E402
from botocore.config import Config  # noqa: E402

U = uuid.uuid4().hex[:8]
_created: list[str] = []   # every id this file created (id-scoped cleanup)

ROOM_TYPES = ["org:Organization", "memory:Room"]


# ── helpers ───────────────────────────────────────────────────────────

def q(cypher, params=None):
    return _raw_query(cypher, params or {})


def full(i):
    return _graph._resolve_id(i)


def track(i):
    _created.append(full(i))
    return full(i)


def mk_agent(label):
    r = json.loads(ActorCreate(kind="agent", name=f"{label}-{U}"))
    return track(r["id"])


def mk_room(name, description="purpose", parent=None, members=None,
            types=None, validate=True):
    doc = {"@type": types or ROOM_TYPES, "name": name, "description": description}
    if parent:
        doc["org:subOrganizationOf"] = parent
    if members:
        doc["org:hasMember"] = members
    r = json.loads(CreateEntity(json.dumps(doc), validate=validate))
    assert "id" in r, f"room create failed: {r}"
    track(r["id"])
    if r.get("opening_episode"):
        track(r["opening_episode"])
    return r


def labels(i):
    rows = q("MATCH (n {id: $id}) RETURN labels(n) AS l", {"id": i})
    return set(rows[0]["l"]) if rows else None


def out_edges(i, etype):
    rows = q(f"MATCH (n {{id: $id}})-[:`{etype}`]->(m) RETURN m.id AS m", {"id": i})
    return [r["m"] for r in rows]


def nodes_named(name):
    rows = q(f"MATCH (n) WHERE n.`{SCHEMA_NAME}` = $n RETURN n.id AS id, labels(n) AS l",
             {"n": name})
    return rows


def opening_episodes_for(name):
    rows = q(f"MATCH (e:`{MEMORY_EPISODE}`) WHERE e.`{DCTERMS}description` "
             f"STARTS WITH $p RETURN e.id AS id", {"p": f'Room "{name}" opened.'})
    return [r["id"] for r in rows]


def session_iri():
    return _graph._resolve_id(f"session/{_SESSION}")


def interaction_count():
    rows = q(f"MATCH (i:`{MEMORY_INTERACTION}`) WHERE i.`{MEMORY}session_id` = $s "
             "RETURN count(i) AS c", {"s": session_iri()})
    return rows[0]["c"]


def assert_nothing_written(name, before_interactions, extra_ids=()):
    """'nothing is written' (spec T1, W25): no room node by name,
    no opening Episode, no new Interaction in this session, and none of the
    given ids exist."""
    assert nodes_named(name) == [], f"node named {name!r} was written: {nodes_named(name)}"
    assert opening_episodes_for(name) == [], \
        f"opening Episode for {name!r} was written: {opening_episodes_for(name)}"
    after = interaction_count()
    assert after == before_interactions, \
        f"Interaction minted on a failed create ({before_interactions} -> {after})"
    for i in extra_ids:
        assert labels(i) is None, f"{i} exists after failed create"


def create_err(doc, validate=True):
    """Call CreateEntity and return its error string (raises if it succeeded)."""
    try:
        r = json.loads(CreateEntity(json.dumps(doc), validate=validate))
    except Exception as e:  # GraphError surfaced without the handler
        return str(e)
    if "id" in r:
        track(r["id"])
        if r.get("opening_episode"):
            track(r["opening_episode"])
        raise AssertionError(f"create unexpectedly succeeded: {r}")
    return r.get("error", "")


def second_connection():
    """A graph client independent of neptune_memory.graph's cached client."""
    return boto3.Session(
        profile_name=_graph._get_profile(),
        region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
    ).client("neptune-graph", endpoint_url=_EP,
             config=Config(retries={"total_max_attempts": 1, "mode": "standard"}))


def second_conn_delete(node_id):
    c = second_connection()
    c.execute_query(graphIdentifier=os.environ["NEPTUNE_GRAPH_ID"],
                    queryString="MATCH (n {id: $id}) DETACH DELETE n",
                    parameters={"id": node_id}, language="OPEN_CYPHER")


# ── Fixture (spec §Fixture, the parts T1/T2 use) ──────────────────────
# Top └ Engine ├ Scaling └ Cache └ Deep ; └ Other ; Lone ; Team (org only)
# Agents A (Scaling), B (Scaling, Lone), C (no room), D (Deep).

FX = {}

@test("fixture: Top/Engine/Scaling/Cache/Deep/Other/Lone/Team, agents A-D", preamble=False)
def _fixture():
    for a in "ABCD":
        FX[a] = mk_agent(f"rooms-agent-{a}")
    FX["Top"] = mk_room(f"Top-{U}", "top of the fixture tree")["id"]
    FX["Engine"] = mk_room(f"Engine-{U}", "engine work", parent=FX["Top"])["id"]
    _s = mk_room(f"Scaling-{U}", "vertical scaling",
                 parent=FX["Engine"], members=[FX["A"], FX["B"]])
    FX["Scaling"], FX["Scaling_open"] = full(_s["id"]), full(_s["opening_episode"])
    FX["Cache"] = mk_room(f"Cache-{U}", "cache tuning", parent=FX["Scaling"])["id"]
    FX["Deep"] = mk_room(f"Deep-{U}", "deep nesting", parent=FX["Cache"],
                         members=[FX["D"]])["id"]
    FX["Other"] = mk_room(f"Other-{U}", "other engine work", parent=FX["Engine"])["id"]
    FX["Lone"] = mk_room(f"Lone-{U}", "no parent", members=[FX["B"]])["id"]
    team = json.loads(ActorCreate(kind="organization", name=f"Team-{U}"))
    FX["Team"] = track(team["id"])
    assert labels(FX["Team"]) == {ORG_ORGANIZATION}, labels(FX["Team"])


# ── T1: CreateEntity creates a room in one call ───────────────────────

@test("T1 one node with both labels, actor/ORG- id, parent + both members", preamble=False)
def t1_node_labels_edges():
    name = f"T1-Scaling-{U}"
    r = mk_room(name, "t1 purpose", parent=FX["Engine"], members=[FX["A"], FX["B"]])
    rid = full(r["id"])
    # T1: "One node with both labels and an actor/ORG-… id."
    rows = nodes_named(name)
    assert len(rows) == 1, f"expected exactly one node named {name}: {rows}"
    assert rows[0]["id"] == rid
    assert set(rows[0]["l"]) == {ORG_ORGANIZATION, MEMORY_ROOM}, rows[0]["l"]
    assert "/actor/ORG-" in rid, rid
    # T1: "org:subOrganizationOf → parent and org:hasMember → both members"
    assert out_edges(rid, ORG_SUB_ORG_OF) == [FX["Engine"]], out_edges(rid, ORG_SUB_ORG_OF)
    assert sorted(out_edges(rid, ORG_HAS_MEMBER)) == sorted([FX["A"], FX["B"]]), \
        out_edges(rid, ORG_HAS_MEMBER)


@test("T1 parent/member edges exist in the same transaction as the node "
      "(target deleted after validation -> nothing written)", preamble=False)
def t1_member_deleted_after_validation():
    # T1: "all in the same transaction (no state with the node but without
    # its edges)" and "A member deleted after validation, before the write:
    # nothing is written." Mechanism (§3.3): the batch's first phase MATCHes
    # every reference target, so a vanished target writes nothing — not the
    # node without that edge.
    victim = mk_agent("rooms-victim")
    name = f"T1-Race-{U}"
    doc = {"@type": ROOM_TYPES, "name": name, "description": "race purpose",
           "org:subOrganizationOf": FX["Engine"],
           "org:hasMember": [FX["A"], victim]}
    ctx = {**_JSONLD_CONTEXT, "@base": f"{_graph._graph_endpoint()}/"}
    errs = _validate_jsonld_doc(doc, ctx)
    assert errs == [], f"validation should pass before the delete: {errs}"
    second_conn_delete(victim)
    assert labels(victim) is None, "second-connection delete did not take effect"
    before = interaction_count()
    try:
        res = _store_jsonld(doc, validate=False)
    except Exception as e:  # an error is an acceptable signal; the graph state is the assertion
        res = {"error": str(e)}
    assert nodes_named(name) == [], \
        f"room node written although member {victim} was gone: {nodes_named(name)} ({res})"
    assert opening_episodes_for(name) == [], "opening Episode written without its room"
    # No dangling edges from the surviving targets to a phantom room
    rows = q(f"MATCH (o)-[r]-(m {{id: $p}}) WHERE o.`{SCHEMA_NAME}` = $n RETURN count(r) AS c",
             {"p": FX["Engine"], "n": name})
    assert rows[0]["c"] == 0, rows
    # Spec T1 (W25): no Interaction is written either — it is
    # created inside the guarded batch, gated on the room CREATE.
    after = interaction_count()
    assert after == before, \
        f"Interaction minted on a failed create {before} -> {after} ({res})"


@test("T1 an existing org:Organization with the same name is not adopted", preamble=False)
def t1_no_adoption():
    # T1: "An existing org:Organization with the same name is not adopted."
    team_name = f"Team-{U}"
    r = mk_room(team_name, "a room sharing Team's name")
    rid = full(r["id"])
    assert rid != FX["Team"], "CreateEntity adopted the existing Organization"
    named = {row["id"]: set(row["l"]) for row in nodes_named(team_name)}
    assert named == {FX["Team"]: {ORG_ORGANIZATION},
                     rid: {ORG_ORGANIZATION, MEMORY_ROOM}}, named
    # The pre-existing org gained no Room label and no chain head
    assert out_edges(FX["Team"], MEMORY_CHAIN_HEAD) == []


@test("T1 label order [memory:Room, org:Organization] also mints actor/ORG-", preamble=False)
def t1_label_order():
    # T1: "Label order ["memory:Room", "org:Organization"] also mints actor/ORG-…."
    name = f"T1-Reversed-{U}"
    r = mk_room(name, "reversed labels", types=["memory:Room", "org:Organization"])
    rid = full(r["id"])
    assert "/actor/ORG-" in rid, rid
    assert labels(rid) == {ORG_ORGANIZATION, MEMORY_ROOM}, labels(rid)
    assert len(out_edges(rid, MEMORY_CHAIN_HEAD)) == 1


@test("T1 missing or wrong-type member/parent fails and writes nothing", preamble=False)
def t1_bad_references():
    # T1: "A member or parent id that does not exist, or is not an agent /
    # room, fails the call and writes nothing."
    missing_agent = f"actor/AG-{uuid.uuid4().hex[:8]}"
    missing_org = f"actor/ORG-{uuid.uuid4().hex[:8]}"
    cases = {
        "missing-member": {"org:hasMember": [FX["A"], missing_agent]},
        "missing-parent": {"org:subOrganizationOf": missing_org},
        # an Episode (neither agent nor Organization/room) as a member
        "wrongtype-member": {"org:hasMember": [FX["Scaling_open"]]},
        # an agent where an Organization/room is required
        "wrongtype-parent": {"org:subOrganizationOf": FX["C"]},
    }
    # Expected pre-write validation message per case (_validate_jsonld_doc
    # reference-existence + range check). This pins the mechanism: if the
    # check is skipped, a missing target surfaces only from the guarded
    # write ("reference_target_missing") and a wrong-type target is written.
    expect = {
        "missing-member": ("Reference target not found", full(missing_agent)),
        "missing-parent": ("Reference target not found", full(missing_org)),
        "wrongtype-member": ("has labels", FX["Scaling_open"]),
        "wrongtype-parent": ("has labels", FX["C"]),
    }
    for label, refs in cases.items():
        name = f"T1-Bad-{label}-{U}"
        before = interaction_count()
        hm_before = {a: len(q(f"MATCH (o)-[:`{ORG_HAS_MEMBER}`]->(m {{id: $id}}) RETURN o.id AS o",
                              {"id": a})) for a in (FX["A"], FX["C"])}
        err = create_err({"@type": ROOM_TYPES, "name": name,
                          "description": f"bad {label}", **refs})
        assert err, f"{label}: expected an error"
        phrase, target = expect[label]
        assert "reference_target_missing" not in err and phrase in err \
            and target.rsplit("/", 1)[-1] in err, \
            f"{label}: not rejected by pre-write validation: {err!r}"
        try:
            assert_nothing_written(name, before)
        except AssertionError as e:
            raise AssertionError(f"{label}: {e}")
        for a, n in hm_before.items():
            now = len(q(f"MATCH (o)-[:`{ORG_HAS_MEMBER}`]->(m {{id: $id}}) RETURN o.id AS o",
                        {"id": a}))
            assert now == n, f"{label}: hasMember edges to {a} changed {n} -> {now}"


@test("T1 genesis head: one chainHead -> opening Episode, text, as:audience, "
      "wasAttributedTo creating agent, no precededBy", preamble=False)
def t1_genesis_head():
    # T1: "the new room has exactly one memory:chainHead edge
    # pointing to an opening Episode."
    name = f"T1-Genesis-{U}"
    desc = "genesis purpose text"
    before = interaction_count()
    r = mk_room(name, desc, parent=FX["Engine"], members=[FX["A"]])
    rid = full(r["id"])
    heads = q(f"MATCH (r {{id: $id}})-[:`{MEMORY_CHAIN_HEAD}`]->(e) "
              "RETURN e.id AS e, labels(e) AS l", {"id": rid})
    assert len(heads) == 1, f"expected exactly one chainHead: {heads}"
    ep = heads[0]["e"]
    assert MEMORY_EPISODE in heads[0]["l"], heads[0]["l"]
    assert r.get("opening_episode") and full(r["opening_episode"]) == ep, (r, ep)
    # dcterms:description is 'Room "{name}" opened. Purpose: {description}'
    d = q(f"MATCH (e {{id: $id}}) RETURN e.`{DCTERMS}description` AS d", {"id": ep})
    assert d[0]["d"] == f'Room "{name}" opened. Purpose: {desc}', d
    # Opening episode is addressed to the room like a post (as:audience),
    # not scoped to it: rooms are actors, not scopes (ARCHITECTURE.md).
    assert out_edges(ep, AS_AUDIENCE) == [rid], out_edges(ep, AS_AUDIENCE)
    assert rid not in out_edges(ep, DCTERMS_IS_PART_OF), out_edges(ep, DCTERMS_IS_PART_OF)
    # GraphSearch(audience=room) returns it
    gs = json.loads(GraphSearch("", types=["Episode"], audience=r["id"]))
    assert any(full(x.get("id", "")) == ep for x in gs.get("results", [])), gs
    # "prov:wasAttributedTo → the creating agent": the SoftwareAgent the
    # CreateEntity Interaction is attributed to (CN-011).
    attributed = q(f"MATCH (e {{id: $id}})-[:`{PROV}wasAttributedTo`]->(a) "
                   "RETURN a.id AS a, labels(a) AS l", {"id": ep})
    assert len(attributed) == 1, attributed
    assert PROV_SOFTWARE_AGENT in attributed[0]["l"], attributed
    inter = full(r["interaction"])
    caller = out_edges(inter, f"{PROV}wasAttributedTo")
    assert caller == [attributed[0]["a"]], (caller, attributed)
    # "it has no outgoing memory:precededBy (chain terminus)"
    assert out_edges(ep, MEMORY_PRECEDED_BY) == []
    # Same call, one Interaction (one CypherBatch for room + episode + head)
    assert interaction_count() == before + 1, (before, interaction_count())


@test("T1 missing/blank name or description -> room_name_and_description_required, "
      "short/prefixed/full-IRI keys, validate True and False, nothing written", preamble=False)
def t1_name_description_required():
    # T1: "CreateEntity without schema:name or dcterms:description (or either
    # empty/blank) fails with {"error": "room_name_and_description_required"}
    # and writes nothing." W22: all key forms. W23: validate=False too, and
    # validated before an Interaction is minted (W19/W23).
    key_forms = {
        "short": ("name", "description"),
        "prefixed": ("schema:name", "dcterms:description"),
        "full-iri": (SCHEMA_NAME, f"{DCTERMS}description"),
    }
    for form, (nk, dk) in key_forms.items():
        tag = f"{form}-{uuid.uuid4().hex[:6]}"
        name = f"T1-NoDesc-{tag}"
        variants = {
            "missing-name": {dk: f"purpose {tag}"},
            "blank-name": {nk: "   ", dk: f"purpose {tag}"},
            "empty-name": {nk: "", dk: f"purpose {tag}"},
            "missing-desc": {nk: name},
            "blank-desc": {nk: name, dk: " \t "},
            "empty-desc": {nk: name, dk: ""},
        }
        for vname, props in variants.items():
            for validate in (True, False):
                before = interaction_count()
                ep_before = q(f"MATCH (e:`{MEMORY_EPISODE}`) WHERE e.`{DCTERMS}description` "
                              "CONTAINS $t RETURN count(e) AS c", {"t": tag})[0]["c"]
                try:
                    raw = CreateEntity(json.dumps({"@type": ROOM_TYPES, **props}),
                                       validate=validate)
                    res = json.loads(raw)
                except Exception as e:
                    raise AssertionError(f"{form}/{vname}/validate={validate}: raised {e!r}")
                if "id" in res:
                    track(res["id"])
                assert res == {"error": "room_name_and_description_required"}, \
                    f"{form}/{vname}/validate={validate}: {res}"
                assert nodes_named(name) == [], f"{form}/{vname}: room node written"
                rooms_with_desc = q(f"MATCH (n:`{MEMORY_ROOM}`) WHERE n.`{DCTERMS}description` "
                                    "CONTAINS $t RETURN n.id AS id", {"t": tag})
                assert rooms_with_desc == [], f"{form}/{vname}: {rooms_with_desc}"
                ep_after = q(f"MATCH (e:`{MEMORY_EPISODE}`) WHERE e.`{DCTERMS}description` "
                             "CONTAINS $t RETURN count(e) AS c", {"t": tag})[0]["c"]
                assert ep_after == ep_before == 0, f"{form}/{vname}: opening Episode written"
                assert interaction_count() == before, \
                    f"{form}/{vname}/validate={validate}: Interaction minted"


# ── T2: rooms are seen by existing Organization queries ───────────────

def t2_own_room(label, members=None):
    """A parentless room owned by one T2 test. T2 does not depend on the
    shared _fixture tree, so its own assertions run even when the fixture
    fails (under M21 the fixture's room parents are rejected)."""
    r = mk_room(f"T2-{label}-{U}-{uuid.uuid4().hex[:4]}", f"t2 {label}", members=members)
    return full(r["id"])


@test("T2 GraphSearch(types=[organization]) returns a room", preamble=False)
def t2_graphsearch_org():
    # T2: "GraphSearch(types=["organization"]) returns Scaling."
    scaling = t2_own_room("Scaling")
    res = json.loads(GraphSearch("", types=["organization"], limit=100000))
    items = res.get("results", res.get("@graph", res if isinstance(res, list) else []))
    ids = {full(x.get("id") or x.get("@id")) for x in items if isinstance(x, dict)}
    assert scaling in ids, f"room not in organization search ({len(ids)} results)"
    # Mechanism (§3.2): visible via the materialized org:Organization label
    assert ORG_ORGANIZATION in labels(scaling), labels(scaling)


@test("T2 ActorAddMember(Scaling, C) and ActorAddChild(Engine, Lone) succeed", preamble=False)
def t2_actor_edges():
    # T2: "ActorAddMember(Scaling, C) and ActorAddChild(Engine, Lone) succeed
    # (EDGE_SCHEMA accepts the node via its org:Organization label)."
    c = mk_agent("rooms-t2-agent-C")
    scaling, engine, lone = (t2_own_room(n) for n in ("Scaling", "Engine", "Lone"))
    r1 = json.loads(ActorAddMember(scaling, c))
    assert "error" not in r1, r1
    assert c in out_edges(scaling, ORG_HAS_MEMBER), out_edges(scaling, ORG_HAS_MEMBER)
    r2 = json.loads(ActorAddChild(engine, lone))
    assert "error" not in r2, r2
    assert out_edges(lone, ORG_SUB_ORG_OF) == [engine], out_edges(lone, ORG_SUB_ORG_OF)


# ── id-scoped cleanup: only what this file created ──────

@test("cleanup: delete created ids", preamble=False)
def _cleanup():
    for i in reversed(_created):
        q("MATCH (n {id: $id}) DETACH DELETE n", {"id": i})
    left = [i for i in _created if labels(i) is not None]
    assert left == [], left


print(f"\n  Results: {_counts['pass']} passed, {_counts['fail']} failed")
