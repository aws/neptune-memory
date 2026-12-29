#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""MeaCulpa tool tests: MC-01..MC-19 (MC-11/12 replaced by MI-01/02).

Written from the spec and design only. On a tree
without the tool every test fails with "MeaCulpa tool missing".

A pytest file: collecting it needs no graph. The module fixture fails the
cases (never skips) when the endpoint or graph id is not a local test graph,
then gives them a temp HOME (local episode storage, dispatch queue,
telemetry) and restores the environment afterwards. The graph is the shard's
local container, cleared by the harness preamble per test.
"""
import glob
import inspect
import io
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from neptune_memory.vocab import (  # noqa: E402 — constants only, no graph
    DCTERMS_CREATED, DCTERMS_IS_PART_OF, MEMORY, MEMORY_CONTEXT_SCOPE, OA_BODY_VALUE, PROV,
    OA_HAS_TARGET, ORG_ORGANIZATION, PROV_GENERATED_BY, RDFS_LABEL, SKOS_CONCEPT,
    SKOS_IN_SCHEME, SKOS_PREF_LABEL,
)

_LOCAL_HOSTS = ("://localhost", "://127.0.0.1", "://[::1]")
MEACULPA = f"{MEMORY}MeaCulpa"
REPORTED_SEVERITY = f"{MEMORY}reportedSeverity"
ASSESSED_SEVERITY = f"{MEMORY}assessedSeverity"
FACET_SEVERITY = f"{MEMORY}facet-meaculpa-severity"
TASK = f"{MEMORY}Task"
INTERACTION = f"{MEMORY}Interaction"
SEVERITIES = ("S1", "S2", "S3", "S4", "S5")
MCA_NAME = "__MCA"
_HEX12 = re.compile(r"/scope/S-[0-9a-f]{12}$")
# detect-secrets "AWS Access Key" plugin matches the quoted secret-key form
# (same fixture as test_rooms_post_errors.py, the RoomPost redaction test).
# Split into pieces so repository secret scanners (gitleaks) do not match it.
RAW_SECRET = "Zq8vT1mN" + "4pR7sW2yB5cE" + "9hK3jL6oU0aXdFgHiJkL"

# Bound by graph_env: the temp HOME, its local episode dir, the harness and
# the neptune_memory modules.
TMP_HOME = EPISODE_BASE = None
H = G = S = None


def _require_local_graph():
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep or not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"test_meaculpa.py requires a local endpoint; got {ep!r}", pytrace=False)
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid or gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)


pytestmark = pytest.mark.usefixtures("pin_module_home")


@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """Check the target, point HOME at a temp dir, import the harness.

    The environment is restored and the temp HOME removed afterwards:
    another file may share the pytest process.
    """
    global TMP_HOME, EPISODE_BASE, H, G, S
    _require_local_graph()
    saved = os.environ.copy()
    real_home = os.path.expanduser("~")
    for k, f in (("AWS_SHARED_CREDENTIALS_FILE", "credentials"), ("AWS_CONFIG_FILE", "config")):
        p = os.path.join(real_home, ".aws", f)
        if k not in os.environ and os.path.isfile(p):
            os.environ[k] = p
    TMP_HOME = tempfile.mkdtemp(prefix="meaculpa-home-")
    os.environ["HOME"] = TMP_HOME
    os.environ.pop("NEPTUNE_MEMORY_EPISODE_DIR", None)
    for k in ("NEPTUNE_MEMORY_SCOPE_ID", "NEPTUNE_MEMORY_SESSION_ID", "NEPTUNE_TASK_ID",
              "NEPTUNE_MEMORY_TASK_ID", "NEPTUNE_TASK_TITLE", "NEPTUNE_WORKER_MODE"):
        os.environ.pop(k, None)
    os.environ["NEPTUNE_MEMORY_EPISODE_STORAGE"] = "both"
    os.environ.setdefault("NEPTUNE_MEMORY_USER_LOGIN", os.environ.get("USER") or "testuser")
    EPISODE_BASE = os.path.join(TMP_HOME, ".local", "share", "neptune-memory", "episodes")
    os.environ["NEPTUNE_MEMORY_TELEMETRY_DIR"] = os.path.join(
        TMP_HOME, ".local", "share", "neptune-memory", "telemetry")
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import harness as H
    import neptune_memory.graph as G
    import neptune_memory.server as S
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)
        shutil.rmtree(TMP_HOME, ignore_errors=True)


@pytest.fixture
def fresh_graph():
    """The harness preamble: clear the graph and re-bootstrap."""
    H._preamble()


# ── Helpers ───────────────────────────────────────────────────────────

def q(cypher, params=None):
    return S._raw_query(cypher, params or {})


def tool():
    fn = getattr(S, "MeaCulpa", None)
    assert fn is not None, "MeaCulpa tool missing from neptune_memory.server"
    return fn


def call(**kw):
    return json.loads(tool()(**kw))


def _setup(scope=True):
    """Pin a fresh caller session and (optionally) a caller scope."""
    sid = "session/s-" + secrets.token_hex(6)
    G.pin_session_id(sid)
    os.environ.pop("NEPTUNE_MEMORY_SCOPE_ID", None)
    scope_id = None
    if scope:
        scope_id = json.loads(S.ScopeCreate(
            name=f"mc-filer-{secrets.token_hex(4)}", kind="project"))["id"]
        os.environ["NEPTUNE_MEMORY_SCOPE_ID"] = scope_id
    return G._resolve_id(sid), scope_id


def _meaculpa_ids():
    return sorted(r["id"] for r in q(f"MATCH (n:`{MEACULPA}`) RETURN n.id AS id"))


def _task_ids():
    return sorted(r["id"] for r in q(f"MATCH (t:`{TASK}`) RETURN t.id AS id"))


def _mca_scopes():
    """All scope nodes named __MCA, with whether the id is 12-hex (system)."""
    rows = q(f"MATCH (s) WHERE s.`{RDFS_LABEL}` = $n RETURN s.id AS id", {"n": MCA_NAME})
    return [r["id"] for r in rows]


def _system_mca():
    ids = [i for i in _mca_scopes() if _HEX12.search(i)]
    assert len(ids) == 1, f"expected exactly one 12-hex /__MCA scope, got {ids}"
    return ids[0]


def _files(root):
    out = {}
    for p in glob.glob(os.path.join(root, "**", "*"), recursive=True):
        if os.path.isfile(p):
            st = os.stat(p)
            out[p] = (st.st_size, st.st_mtime_ns)
    return out


def _out_edges(nid):
    rows = q("MATCH (n {id: $id})-[e]->(m) RETURN type(e) AS t, m.id AS m", {"id": nid})
    return sorted((r["t"], r["m"]) for r in rows)


def _props(nid):
    rows = q("MATCH (n {id: $id}) RETURN properties(n) AS p, labels(n) AS l", {"id": nid})
    assert rows, f"node {nid} not found"
    return rows[0]["p"], rows[0]["l"]


def _filing_id(resp):
    assert "error" not in resp, f"unexpected error: {resp}"
    assert resp.get("id"), f"response has no id: {resp}"
    return G._resolve_id(resp["id"])


def _rca_queued(resp):
    """Read the response's RCA-queued report. True / False; None if absent."""
    for k, v in resp.items():
        if re.search(r"rca|queued", k, re.I):
            if isinstance(v, bool):
                return v
            if v is None:
                return False
            s = json.dumps(v).lower()
            if re.search(r"\bnot\b|false|fail|reject|none", s):
                return False
            return True
    return None


def _episode(text):
    r = json.loads(S.EpisodeCreate(human_input=f"human {text}", agent_response=f"agent {text}"))
    assert r.get("id"), r
    return G._resolve_id(r["id"])


def _local_episode(text):
    """An episode stored only locally (the default)."""
    old = os.environ.get("NEPTUNE_MEMORY_EPISODE_STORAGE")
    os.environ["NEPTUNE_MEMORY_EPISODE_STORAGE"] = "local"
    try:
        r = json.loads(S.EpisodeCreate(human_input=f"human {text}", agent_response=f"agent {text}"))
    finally:
        if old is None:
            os.environ.pop("NEPTUNE_MEMORY_EPISODE_STORAGE", None)
        else:
            os.environ["NEPTUNE_MEMORY_EPISODE_STORAGE"] = old
    assert r.get("id"), r
    suffix = r["id"].rsplit("/", 1)[-1]
    assert not q(f"MATCH (e:`{MEMORY}Episode`) WHERE e.id ENDS WITH $s RETURN e.id AS id",
                 {"s": "/" + suffix}), f"{suffix} reached the graph"
    return "episode/" + suffix


def _capture_emf(fn, **kw):
    buf, old = io.StringIO(), sys.stderr
    sys.stderr = buf
    try:
        res = fn(**kw)
    finally:
        sys.stderr = old
    recs = []
    for line in buf.getvalue().splitlines():
        try:
            rec = json.loads(line.strip())
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(rec, dict) and "_aws" in rec:
            recs.append(rec)
    return res, recs


# ── Tool call ─────────────────────────────────────────────────────────

def test_mc01_round_trip(fresh_graph):
    """MC-01: round trip — one memory:MeaCulpa node, bodyValue, created, wasGeneratedBy Interaction; id returned"""
    _setup()
    before = _meaculpa_ids()
    resp = call(severity="S4", what_went_wrong="MC-01 I guessed a path instead of checking it.")
    fid = _filing_id(resp)
    after = _meaculpa_ids()
    assert set(after) - set(before) == {fid}, (before, after)
    props, labels = _props(fid)
    assert labels == [MEACULPA], f"labels must be only memory:MeaCulpa, got {labels}"
    assert props.get(OA_BODY_VALUE) == "MC-01 I guessed a path instead of checking it.", props
    assert props.get(DCTERMS_CREATED), props
    gen = q(f"MATCH (n {{id: $id}})-[:`{PROV_GENERATED_BY}`]->(i:`{INTERACTION}`) RETURN i.id AS i",
            {"id": fid})
    assert gen, "no prov:wasGeneratedBy -> memory:Interaction"


def test_mc02_severity_required(fresh_graph):
    """MC-02: severity required — missing or empty writes nothing, returns a validation error"""
    _setup()
    before, tasks = _meaculpa_ids(), _task_ids()
    try:
        r = json.loads(tool()(what_went_wrong="MC-02 missing severity"))
        assert "error" in r, r
    except TypeError:
        pass  # a required positional parameter: the call is refused outright
    r = call(severity="", what_went_wrong="MC-02 empty severity")
    assert "error" in r, r
    assert _meaculpa_ids() == before and _task_ids() == tasks


def test_mc03_severity_levels(fresh_graph):
    """MC-03: S1..S5 accepted, stored as memory:reportedSeverity to its concept in facet-meaculpa-severity; unknown writes nothing"""
    _setup()
    for sev in SEVERITIES:
        fid = _filing_id(call(severity=sev, what_went_wrong=f"MC-03 {sev}"))
        rows = q(f"MATCH (n {{id: $id}})-[:`{REPORTED_SEVERITY}`]->(c:`{SKOS_CONCEPT}`)"
                 f"-[:`{SKOS_IN_SCHEME}`]->(s {{id: $fs}}) "
                 f"RETURN c.`{SKOS_PREF_LABEL}` AS l", {"id": fid, "fs": FACET_SEVERITY})
        assert len(rows) == 1, f"{sev}: expected one reportedSeverity edge into the scheme, got {rows}"
        assert (rows[0]["l"] or "").upper().startswith(sev), f"{sev} -> concept {rows[0]}"
    before = _meaculpa_ids()
    r = call(severity="S9", what_went_wrong="MC-03 unknown severity")
    assert "error" in r, r
    assert _meaculpa_ids() == before


def test_mc04_what_went_wrong_required(fresh_graph):
    """MC-04: what_went_wrong required — missing or empty writes nothing"""
    _setup()
    before, tasks = _meaculpa_ids(), _task_ids()
    try:
        r = json.loads(tool()(severity="S4"))
        assert "error" in r, r
    except TypeError:
        pass
    for text in ("", "   "):
        r = call(severity="S4", what_went_wrong=text)
        assert "error" in r, r
    assert _meaculpa_ids() == before and _task_ids() == tasks


def test_mc05_secret_redacted(fresh_graph):
    """MC-05: a secret in what_went_wrong is redacted in the stored body, as RoomPost redacts"""
    _setup()
    text = f'MC-05 I pasted config aws_secret_access_key = "{RAW_SECRET}" into a log'
    fid = _filing_id(call(severity="S2", what_went_wrong=text))
    props, _ = _props(fid)
    body = props.get(OA_BODY_VALUE) or ""
    assert "[REDACTED:" in body, body
    assert RAW_SECRET not in json.dumps(props), props


def test_mc06_cited_episodes_are_targets(fresh_graph):
    """MC-06: each cited episode is an oa:hasTarget; with none, the single target is the caller's Session"""
    sess, _ = _setup()
    e1, e2 = _episode("mc06-a"), _episode("mc06-b")
    fid = _filing_id(call(severity="S3", what_went_wrong="MC-06 spans two turns",
                          episodes=[{"id": e1, "summary": "turn a"}, {"id": e2, "summary": "turn b"}]))
    t = sorted(r["t"] for r in q(f"MATCH (n {{id: $id}})-[:`{OA_HAS_TARGET}`]->(t) RETURN t.id AS t",
                                  {"id": fid}))
    assert t == sorted([e1, e2]), t
    fid2 = _filing_id(call(severity="S5", what_went_wrong="MC-06 about this turn"))
    t2 = [r["t"] for r in q(f"MATCH (n {{id: $id}})-[:`{OA_HAS_TARGET}`]->(t) RETURN t.id AS t",
                             {"id": fid2})]
    assert t2 == [sess], f"expected the caller's Session {sess}, got {t2}"


def test_mc07_part_of_caller_scope(fresh_graph):
    """MC-07: the node has dcterms:isPartOf -> the caller's scope"""
    _, scope = _setup()
    fid = _filing_id(call(severity="S4", what_went_wrong="MC-07 scope"))
    rows = q(f"MATCH (n {{id: $id}})-[:`{DCTERMS_IS_PART_OF}`]->(s) RETURN s.id AS s", {"id": fid})
    assert [r["s"] for r in rows] == [G._resolve_id(scope)], rows


def test_mc07b_scope_from_state_file(fresh_graph):
    """MC-07b: an interactive caller's scope comes from neptune-memory-state/scope-id"""
    _, scope = _setup()
    os.environ.pop("NEPTUNE_MEMORY_SCOPE_ID", None)
    import tempfile
    d = tempfile.mkdtemp()
    os.makedirs(os.path.join(d, "neptune-memory-state"))
    with open(os.path.join(d, "neptune-memory-state", "scope-id"), "w") as f:
        f.write(scope.rsplit("/", 1)[-1] + "\n")
    old = os.getcwd()
    os.chdir(d)
    try:
        fid = _filing_id(call(severity="S4", what_went_wrong="MC-07b file scope"))
    finally:
        os.chdir(old)
    rows = q(f"MATCH (n {{id: $id}})-[:`{DCTERMS_IS_PART_OF}`]->(s) RETURN s.id AS s", {"id": fid})
    assert [r["s"] for r in rows] == [G._resolve_id(scope)], rows


def test_mc03b_mismatched_severity_name(fresh_graph):
    """MC-03b: a severity name that does not match its number writes nothing"""
    _setup()
    before = _meaculpa_ids()
    for bad in ("S1 Low", "s3 whatever"):
        r = call(severity=bad, what_went_wrong="MC-03b mismatched name")
        assert "error" in r, (bad, r)
    assert _meaculpa_ids() == before
    assert "error" not in call(severity="S2 High", what_went_wrong="MC-03b full label")


def test_mc08_no_local_episode_writes(fresh_graph):
    """MC-08: graph only — the call writes nothing to local episode storage"""
    _setup()
    _episode("mc08-fixture")             # the local store exists and is in use
    before = _files(EPISODE_BASE)
    _filing_id(call(severity="S4", what_went_wrong="MC-08 graph only"))
    assert _files(EPISODE_BASE) == before, "MeaCulpa wrote to local episode storage"


def test_mc09_signature():
    """MC-09: no extra parameters — signature is exactly (severity, what_went_wrong, episodes)"""
    params = list(inspect.signature(tool()).parameters)
    # echo / validate are the server-wide plumbing flags every tool carries,
    # not caller inputs; everything else must be exactly the design's three.
    inputs = [p for p in params if p not in ("echo", "validate")]
    assert inputs == ["severity", "what_went_wrong", "episodes"], params
    ep = inspect.signature(tool()).parameters["episodes"]
    assert ep.default in ([], None, ()), f"episodes must be optional, default {ep.default!r}"


def test_mc10_single_writer(fresh_graph):
    """MC-10: single writer — no property or edge is added to the filing after the call returns"""
    _setup()
    fid = _filing_id(call(severity="S3", what_went_wrong="MC-10 single writer"))
    p0, e0 = _props(fid)[0], _out_edges(fid)
    time.sleep(3)
    assert _props(fid)[0] == p0, "filing properties changed after the call"
    assert _out_edges(fid) == e0, "edges added to the filing after the call"
    assert not any(t == ASSESSED_SEVERITY for t, _ in e0), \
        "assessedSeverity belongs on the RCA Issue, never on the filing"


# ── RCA queueing ──────────────────────────────────────────────────────

def _new_rca_task(before):
    new = set(_task_ids()) - before
    assert len(new) == 1, f"expected one new RCA task, got {new}"
    return new.pop()


def test_mi01_real_submit_queues_rca(fresh_graph):
    """MI-01: real Submit queues the RCA: pending file for its generation, dispatch_gen bumped, dispatchedBy edge"""
    from neptune_memory.dispatch import _dispatch_root, entry_name, supervisor_reads_gen
    sess, _ = _setup()
    before = set(_task_ids())
    resp = call(severity="S3", what_went_wrong="MI-01 queue the RCA for real")
    _filing_id(resp)
    tid = _new_rca_task(before)
    rows = q(f"MATCH (t {{id: $id}}) RETURN t.`{MEMORY}dispatch_gen` AS g", {"id": tid})
    gen = rows[0]["g"] if rows else None
    assert gen == 1, f"RCA task dispatch_gen must be 1 after one Submit, got {gen!r}"
    # Submit names the file .g<gen> when the newest supervisor reads
    # generations, else the legacy bare name (no supervisor in this shard).
    pending = _dispatch_root() / "pending" / entry_name(tid, gen if supervisor_reads_gen() else 0)
    assert pending.is_file(), (f"no pending file {pending.name} for {tid}; pending/ holds "
                               f"{sorted(os.listdir(pending.parent))}")
    by = [r["s"] for r in q(f"MATCH (t {{id: $id}})-[:`{MEMORY}dispatchedBy`]->(s) RETURN s.id AS s",
                            {"id": tid})]
    assert by == [sess], f"dispatchedBy edges {by}, expected the filer's Session {sess}"
    assert _rca_queued(resp) is True, f"response must say the RCA was queued: {resp}"


def test_mi02_full_queue_keeps_filing(fresh_graph):
    """MI-02: real full queue — the filing is kept; the response says no RCA was queued"""
    from neptune_memory.dispatch import _dispatch_root, pending_count
    _setup()
    old = os.environ.get("NEPTUNE_DISPATCH_MAX_PENDING")
    os.environ["NEPTUNE_DISPATCH_MAX_PENDING"] = str(pending_count())
    try:
        before = set(_task_ids())
        files = sorted(os.listdir(_dispatch_root() / "pending"))
        resp = call(severity="S4", what_went_wrong="MI-02 the queue is full")
    finally:
        if old is None:
            os.environ.pop("NEPTUNE_DISPATCH_MAX_PENDING", None)
        else:
            os.environ["NEPTUNE_DISPATCH_MAX_PENDING"] = old
    fid = _filing_id(resp)
    assert fid in _meaculpa_ids(), "filing was rolled back"
    assert _rca_queued(resp) is False, f"response must say no RCA was queued: {resp}"
    assert sorted(os.listdir(_dispatch_root() / "pending")) == files, "a pending file was written"
    for tid in set(_task_ids()) - before:
        g = q(f"MATCH (t {{id: $id}}) RETURN t.`{MEMORY}dispatch_gen` AS g", {"id": tid})
        assert not (g and g[0]["g"]), f"RCA task {tid} was bumped despite a full queue: {g}"


# ── /__MCA ────────────────────────────────────────────────────────────

def test_mc13_ensures_mca_scope(fresh_graph):
    """MC-13: the tool ensures /__MCA — idempotent, one node after many calls, deterministic 12-hex id"""
    _setup()
    for i in range(3):
        _filing_id(call(severity="S5", what_went_wrong=f"MC-13 call {i}"))
    first = _system_mca()
    assert len(_mca_scopes()) == 1, _mca_scopes()
    # Deterministic: a fresh graph derives the same id.
    H._preamble()
    _setup()
    _filing_id(call(severity="S5", what_went_wrong="MC-13 after reset"))
    assert _system_mca() == first


def test_mc15_rca_context_scope(fresh_graph):
    """MC-15: the RCA run's context scope is /__MCA, not the filer's scope"""
    _, scope = _setup()
    scope = G._resolve_id(scope)
    before = set(_task_ids())
    _filing_id(call(severity="S3", what_went_wrong="MC-15 context scope"))
    (tid,) = set(_task_ids()) - before
    mca = _system_mca()
    rows = q(f"MATCH (t {{id: $id}})-[:`{DCTERMS_IS_PART_OF}`]->(s) "
             f"OPTIONAL MATCH (s)-[:`{MEMORY_CONTEXT_SCOPE}`]->(c) "
             f"RETURN s.id AS s, c.id AS c", {"id": tid})
    chain = {r["s"] for r in rows} | {r["c"] for r in rows if r["c"]}
    assert mca in chain, f"RCA task {tid} scope chain {chain} lacks /__MCA {mca}"
    assert scope not in chain, f"RCA task runs in the filer's scope {scope}"


# ── Telemetry ─────────────────────────────────────────────────────────

def test_mc16_telemetry_record(fresh_graph):
    """MC-16: the tool-call record carries the severity term and no body text, episode ids or scope id"""
    _, scope = _setup()
    ep = _episode("mc16")
    body = f"MC-16 body text {secrets.token_hex(6)}"
    res, recs = _capture_emf(tool(), severity="S2", what_went_wrong=body,
                              episodes=[{"id": ep, "summary": "mc16 turn"}])
    _filing_id(json.loads(res))
    mine = [r for r in recs if r.get("Tool") == "MeaCulpa"]
    assert len(mine) == 1, f"expected one MeaCulpa record, got {[r.get('Tool') for r in recs]}"
    rec = mine[0]
    vals = [v for k, v in rec.items() if k != "_aws" and isinstance(v, str)]
    assert any(v == "S2" or v.startswith("S2 ") for v in vals), f"no severity term in {rec}"
    dump = json.dumps(rec)
    for secret_bit in (body, body.split()[-1], ep, ep.rsplit("/", 1)[-1],
                       G._resolve_id(scope), G._resolve_id(scope).rsplit("/", 1)[-1]):
        assert secret_bit not in dump, f"telemetry leaks {secret_bit!r}: {rec}"


# ── Local-only episodes ───────────────

def test_mc17_local_episode_cited_by_id(fresh_graph):
    """MC-17: a cited local-only episode is an id literal plus the redacted summary; no edge, no node, no episode text in the graph"""
    sess, _ = _setup()
    marker = f"mc17-private-{secrets.token_hex(4)}"
    ep = _local_episode(marker)
    summ = f'MC-17 I guessed an id; key aws_secret_access_key = "{RAW_SECRET}"'
    fid = _filing_id(call(severity="S4", what_went_wrong="MC-17 local cite",
                          episodes=[{"id": ep, "summary": summ}]))
    props, _ = _props(fid)
    cited = json.loads(props.get(f"{MEMORY}citedEpisodes") or "[]")
    assert [c["id"] for c in cited] == [ep] and cited[0]["stored"] == "local", cited
    assert "[REDACTED:" in cited[0]["summary"] and RAW_SECRET not in json.dumps(props), cited
    t = [r["t"] for r in q(f"MATCH (n {{id: $id}})-[:`{OA_HAS_TARGET}`]->(t) RETURN t.id AS t",
                           {"id": fid})]
    assert t == [sess], f"a local episode must not be a target: {t}"
    suffix = ep.rsplit("/", 1)[-1]
    assert not q("MATCH (e) WHERE e.id ENDS WITH $s RETURN e.id AS id", {"s": "/" + suffix}), \
        "a node was created for the local episode"
    leak = [r["id"] for r in q("MATCH (n) RETURN n.id AS id, properties(n) AS p")
            if marker in json.dumps(r["p"], default=str)]
    assert not leak, f"local episode text reached the graph: {leak}"


def test_mc18_bad_citation_refused(fresh_graph):
    """MC-18: a cited episode without a summary, or an unknown id, is refused and nothing is written"""
    _setup()
    ep = _local_episode("mc18")
    before, tasks = _meaculpa_ids(), _task_ids()
    for eps in ([{"id": ep}], [{"id": ep, "summary": "  "}], [ep],
                [{"id": "E-00000000", "summary": "nope"}]):
        r = call(severity="S4", what_went_wrong="MC-18", episodes=eps)
        assert "error" in r, (eps, r)
    assert _meaculpa_ids() == before and _task_ids() == tasks


def test_mc19_prior_episode_and_host(fresh_graph):
    """MC-19: the filing records the session's latest local episode and the filing host"""
    _setup()
    _local_episode("mc19-older")
    time.sleep(0.01)
    latest = _local_episode("mc19-latest")
    fid = _filing_id(call(severity="S5", what_went_wrong="MC-19 this turn"))
    props, _ = _props(fid)
    assert props.get(f"{MEMORY}priorEpisode") == latest, props
    import platform
    assert props.get(f"{MEMORY}filedOnHost") == platform.node().split(".")[0], props


def test_mc22_plain_scope_has_no_abstract_label_and_filing_succeeds(fresh_graph):
    """MC-22: a caller scope made by plain ScopeCreate carries only its kind label (no memory:Scope); the filing still succeeds with no partial_write, and its only dcterms:isPartOf edge is that scope"""
    _, scope = _setup()
    labels = q("MATCH (s {id: $s}) RETURN labels(s) AS l", {"s": G._resolve_id(scope)})[0]["l"]
    assert f"{MEMORY}Project" in labels and f"{MEMORY}Scope" not in labels, labels
    r = call(severity="S4", what_went_wrong="MC-22 plain scope")
    assert r.get("error") is None, r
    fid = _filing_id(r)
    rows = q(f"MATCH (n {{id: $id}})-[:`{DCTERMS_IS_PART_OF}`]->(s) RETURN s.id AS s",
             {"id": fid})
    assert [x["s"] for x in rows] == [G._resolve_id(scope)], rows


def _run_dir_with_agent(name):
    """A run directory whose neptune-memory-state/agent-iri names a new SoftwareAgent."""
    ag = json.loads(S.ActorCreate(kind="agent", name=name))["id"]
    d = tempfile.mkdtemp()
    st = os.path.join(d, "neptune-memory-state")
    os.makedirs(st, mode=0o700)
    fd = os.open(os.path.join(st, "agent-iri"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.write(fd, ("actor/" + ag.rsplit("/", 1)[-1] + "\n").encode())
    os.close(fd)
    return d, ag


def test_mc20_attributed_to_filing_agent_and_session(fresh_graph):
    """MC-20: the filing has prov:wasAttributedTo -> the run directory's agent; its only dcterms:isPartOf is the scope, and the caller's Session is reached by prov:wasGeneratedBy -> Interaction -> dcterms:isPartOf (also when episodes are cited)"""
    sess, scope = _setup()
    d, ag = _run_dir_with_agent(f"mc20-{secrets.token_hex(3)}")
    ep = _episode("mc20 cited")
    old = os.getcwd()
    os.chdir(d)
    try:
        f1 = _filing_id(call(severity="S4", what_went_wrong="MC-20 no episodes"))
        f2 = _filing_id(call(severity="S4", what_went_wrong="MC-20 cited",
                             episodes=[{"id": ep, "summary": "mc20"}]))
    finally:
        os.chdir(old)
    for fid in (f1, f2):
        who = [r["g"] for r in q(f"MATCH (n {{id: $id}})-[:`{PROV}wasAttributedTo`]->(g) RETURN g.id AS g", {"id": fid})]
        assert who == [ag], (fid, who)
        part = [r["s"] for r in q(f"MATCH (n {{id: $id}})-[:`{DCTERMS_IS_PART_OF}`]->(s) RETURN s.id AS s", {"id": fid})]
        assert part == [G._resolve_id(scope)], (fid, part)
        via = [r["s"] for r in q(
            f"MATCH (n {{id: $id}})-[:`{PROV_GENERATED_BY}`]->(i)-[:`{DCTERMS_IS_PART_OF}`]->(s:`{MEMORY}Session`) "
            f"RETURN DISTINCT s.id AS s", {"id": fid})]
        assert via == [sess], (fid, via)


def test_mc21_unknown_identity_still_files(fresh_graph):
    """MC-21: with no agent-iri the filing is written with no wasAttributedTo edge (never a generic agent)"""
    _setup()
    d = tempfile.mkdtemp()
    old = os.getcwd()
    os.chdir(d)
    try:
        fid = _filing_id(call(severity="S4", what_went_wrong="MC-21 no identity"))
    finally:
        os.chdir(old)
    assert not q(f"MATCH (n {{id: $id}})-[:`{PROV}wasAttributedTo`]->(g) RETURN g.id AS g", {"id": fid})


def test_mc23_agent_iri_naming_a_non_agent_gets_no_attribution(fresh_graph):
    """MC-23: an agent-iri of the valid actor/AG- form that names a node which is not a prov:SoftwareAgent (here an org:Organization) gives no wasAttributedTo edge, as RoomPost refuses it; the filing still succeeds"""
    _setup()
    short = "actor/AG-" + secrets.token_hex(4)
    full = G._resolve_id(short)
    q(f"CREATE (o:`{ORG_ORGANIZATION}` {{id: $id}})", {"id": full})
    d = tempfile.mkdtemp()
    st = os.path.join(d, "neptune-memory-state")
    os.makedirs(st, mode=0o700)
    fd = os.open(os.path.join(st, "agent-iri"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.write(fd, (short + "\n").encode())
    os.close(fd)
    old = os.getcwd()
    os.chdir(d)
    try:
        r = call(severity="S4", what_went_wrong="MC-23 non-agent identity")
    finally:
        os.chdir(old)
    assert r.get("error") is None, r
    fid = _filing_id(r)
    assert not q(f"MATCH (n {{id: $id}})-[:`{PROV}wasAttributedTo`]->(g) RETURN g.id AS g", {"id": fid})

if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
