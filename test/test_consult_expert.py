#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""ConsultExpert tests: CE-01..CE-09.

ConsultExpert submits an independent expert consult as its own anonymous
task via Submit() (expert-consult rule: parametric knowledge
only, neutral frame, listed artifacts only, no evidence gathering).

A pytest file: collecting it needs no graph. The module fixture fails the
cases (never skips) when the endpoint or graph id is not a local test graph,
then gives them a temp HOME (dispatch queue, telemetry) and restores the
environment afterwards. The graph is the CI test engine (see test/README.md),
cleared per test by the fresh_graph fixture. The live worker run is
test_consult_expert_live.py.
"""
import io
import json
import os
import secrets
import shutil
import sys
import tempfile

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from neptune_memory.vocab import (  # noqa: E402 — constants only, no graph
    DCTERMS_DESC, DCTERMS_IS_PART_OF, DCTERMS_TITLE, MEMORY,
)

_LOCAL_HOSTS = ("://localhost", "://127.0.0.1", "://[::1]")
TASK = f"{MEMORY}Task"
# Split into pieces so repository secret scanners (gitleaks) do not match it.
RAW_SECRET = "Zq8vT1mN" + "4pR7sW2yB5cE" + "9hK3jL6oU0aXdFgHiJkL"

# Bound by graph_env: the temp HOME and the neptune_memory modules.
TMP_HOME = None
G = S = None


def _require_local_graph():
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep or not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"test_consult_expert.py requires a local endpoint; got {ep!r}", pytrace=False)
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
    global TMP_HOME, G, S
    _require_local_graph()
    saved = os.environ.copy()
    real_home = os.path.expanduser("~")
    for k, f in (("AWS_SHARED_CREDENTIALS_FILE", "credentials"), ("AWS_CONFIG_FILE", "config")):
        p = os.path.join(real_home, ".aws", f)
        if k not in os.environ and os.path.isfile(p):
            os.environ[k] = p
    TMP_HOME = tempfile.mkdtemp(prefix="consult-home-")
    os.environ["HOME"] = TMP_HOME
    for k in ("NEPTUNE_MEMORY_SCOPE_ID", "NEPTUNE_MEMORY_SESSION_ID", "NEPTUNE_TASK_ID",
              "NEPTUNE_MEMORY_TASK_ID", "NEPTUNE_TASK_TITLE", "NEPTUNE_WORKER_MODE"):
        os.environ.pop(k, None)
    os.environ["NEPTUNE_MEMORY_TELEMETRY_DIR"] = os.path.join(
        TMP_HOME, ".local", "share", "neptune-memory", "telemetry")
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import harness  # noqa: F401 — re-guards the endpoint; the tests use its preamble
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
    import harness
    harness._preamble()


# ── Helpers ───────────────────────────────────────────────────────────

def q(cypher, params=None):
    return S._raw_query(cypher, params or {})


def _setup(scope=True):
    G.pin_session_id("session/s-" + secrets.token_hex(6))
    os.environ.pop("NEPTUNE_MEMORY_SCOPE_ID", None)
    os.environ.pop("NEPTUNE_TASK_TITLE", None)
    if not scope:
        return None
    sid = json.loads(S.ScopeCreate(name=f"ce-{secrets.token_hex(4)}", kind="project"))["id"]
    os.environ["NEPTUNE_MEMORY_SCOPE_ID"] = sid
    return G._resolve_id(sid)


def _tasks():
    return sorted(r["id"] for r in q(f"MATCH (t:`{TASK}`) RETURN t.id AS id"))


def _task(tid):
    r = q(f"MATCH (t {{id: $id}}) OPTIONAL MATCH (t)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
          f"OPTIONAL MATCH (t)-[:`{MEMORY}status`]->(st) "
          f"RETURN t.`{DCTERMS_TITLE}` AS title, t.`{DCTERMS_DESC}` AS d, "
          f"t.`{MEMORY}dispatch_gen` AS gen, collect(s.id) AS scopes, st.id AS st",
          {"id": tid})
    return r[0] if r else None


def call(**kw):
    return json.loads(S.ConsultExpert(**kw))


def test_ce01(fresh_graph):
    """CE-01: a consult creates one anonymous task in the caller's scope and Submits it"""
    scope = _setup()
    before = set(_tasks())
    r = call(problem="Pick a commit protocol for a two-node store. Constraint: no coordinator.",
             expertise="distributed systems", options=["two-phase commit", "Paxos"],
             artifacts=["R-00000000"])
    assert r.get("status") == "submitted" and r.get("task_id"), r
    new = set(_tasks()) - before
    tid = G._resolve_id(r["task_id"])
    assert new == {tid}, (new, tid)
    t = _task(tid)
    assert t["scopes"] == [scope], t
    assert t["title"].startswith("Expert consult (distributed systems): Pick a commit"), t["title"]
    assert t["gen"] == 1, f"task was not Submitted: {t}"
    assert not q(f"MATCH (t {{id: $id}})-[:`{MEMORY}assigned_to`]->(a) RETURN a.id AS a",
                 {"id": tid}), "consult must be anonymous"


def test_ce02(fresh_graph):
    """CE-02: the task description carries the consult rules, the problem, options and artifacts"""
    _setup()
    r = call(problem="Which lock order avoids the deadlock?", options=["A before B", "B before A"],
             artifacts=["docs/x/DESIGN.md"])
    d = _task(G._resolve_id(r["task_id"]))["d"]
    for needle in ("own knowledge", "Do NOT gather evidence", "Do not call ConsultExpert",
                   "framed toward one option", "Which lock order avoids the deadlock?",
                   "A before B", "B before A", "docs/x/DESIGN.md",
                   "TaskUpdate(status=\"done\""):
        assert needle in d, f"description lacks {needle!r}"


def test_ce03(fresh_graph):
    """CE-03: empty or too-long problem, too many artifacts or options, too-long items: refused, nothing created"""
    _setup()
    before = _tasks()
    for kw in ({"problem": "  "},
               {"problem": "x", "artifacts": [f"R-{i:08x}" for i in range(6)]},
               {"problem": "y" * 8001},
               {"problem": "z", "options": [f"o{i}" for i in range(9)]},
               {"problem": "z", "options": ["o" * 501]},
               {"problem": "z", "artifacts": ["a" * 501]}):
        r = call(**kw)
        assert "error" in r and "task_id" not in r, (kw, r)
    assert _tasks() == before


def test_ce04(fresh_graph):
    """CE-04: no caller scope: refused with no_scope, nothing created"""
    _setup(scope=False)
    before = _tasks()
    old = os.getcwd()
    os.chdir(tempfile.mkdtemp())
    try:
        r = call(problem="anything")
    finally:
        os.chdir(old)
    assert r.get("error") == "no_scope", r
    assert _tasks() == before


def test_ce05(fresh_graph):
    """CE-05: a consult worker cannot start another consult (consult_depth)"""
    _setup()
    before = _tasks()
    os.environ["NEPTUNE_TASK_TITLE"] = "Expert consult (x): y"
    try:
        r = call(problem="nested")
    finally:
        os.environ.pop("NEPTUNE_TASK_TITLE", None)
    assert r.get("error") == "consult_depth", r
    assert _tasks() == before


def test_ce06(fresh_graph):
    """CE-06: real full queue: Submit fails, the task is superseded, the call says submit_failed"""
    from neptune_memory.dispatch import pending_count
    _setup()
    before = set(_tasks())
    old = os.environ.get("NEPTUNE_DISPATCH_MAX_PENDING")
    os.environ["NEPTUNE_DISPATCH_MAX_PENDING"] = str(pending_count())
    try:
        r = call(problem="the queue is full")
    finally:
        if old is None:
            os.environ.pop("NEPTUNE_DISPATCH_MAX_PENDING", None)
        else:
            os.environ["NEPTUNE_DISPATCH_MAX_PENDING"] = old
    assert r.get("error") == "submit_failed" and r.get("task_id"), r
    assert r.get("superseded") is True, f"the supersede result must be reported: {r}"
    new = set(_tasks()) - before
    assert len(new) == 1, new
    t = _task(new.pop())
    assert t["st"] and t["st"].endswith("status-superseded"), t
    assert not t["gen"], f"task was bumped despite a full queue: {t}"


def test_ce07(fresh_graph):
    """CE-07: a secret in the problem, expertise, options or artifacts is redacted in the task"""
    _setup()
    secret = f'aws_secret_access_key = "{RAW_SECRET}"'
    r = call(problem=f"Is this config safe? {secret}", expertise=f"security {secret}",
             options=[f"keep {secret}"], artifacts=[f"/tmp/cfg {secret}"])
    t = _task(G._resolve_id(r["task_id"]))
    assert RAW_SECRET not in (t["d"] + t["title"]), "secret reached the task"
    assert "[REDACTED:" in t["d"], t["d"]
    assert len(r.get("redacted") or []) >= 4, f"warnings from all four fields: {r}"


def test_ce08(fresh_graph):
    """CE-08: the tool-call record carries no problem text"""
    _setup()
    marker = f"ce08-{secrets.token_hex(5)}"
    buf, old = io.StringIO(), sys.stderr
    sys.stderr = buf
    try:
        S.ConsultExpert(problem=f"telemetry check {marker}")
    finally:
        sys.stderr = old
    recs = [ln for ln in buf.getvalue().splitlines() if '"_aws"' in ln and '"ConsultExpert"' in ln]
    assert recs, "no ConsultExpert telemetry record"
    assert not any(marker in ln for ln in recs), "telemetry leaks the problem text"


def test_ce09(fresh_graph):
    """CE-09: newlines in expertise are normalized out of the task title"""
    _setup()
    r = call(problem="title check", expertise="formal\nmethods\r\nand\ttla")
    t = _task(G._resolve_id(r["task_id"]))
    assert "\n" not in t["title"] and "\r" not in t["title"] and "\t" not in t["title"], t["title"]
    assert t["title"].startswith("Expert consult (formal methods and tla): title check"), t["title"]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
