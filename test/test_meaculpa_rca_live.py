#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""MeaCulpa integration tests MI-03, MI-04: the real RCA, end to end.

No fakes on the code under test. A filing is made with the real MeaCulpa
tool (real Submit into this test's dispatch queue). The real
bin/worker-supervisor (--run-once) launches the real bin/worker-loop, which
runs real kiro-cli (V2 engine) with the checkout's agent config and the real
model on resources/procedures/mca/MeaCulpaRCAProc.md, installed into the
test HOME by the same function bin/setup uses. The test then reads the graph.

Requires: Neptune container (local), kiro-cli and its login (kiro_auth shard).
"""
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

# ── Local-endpoint guard ───────────────────
_EP = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
if not _EP or not any(h in _EP for h in ("://localhost", "://127.0.0.1", "://[::1]")):
    print(f"FATAL: test_meaculpa_rca_live.py requires a local endpoint; got {_EP!r}")
    sys.exit(1)
if not os.environ.get("NEPTUNE_GRAPH_ID") or os.environ["NEPTUNE_GRAPH_ID"].startswith("g-"):
    print("FATAL: NEPTUNE_GRAPH_ID must name a local test graph")
    sys.exit(1)

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _runs(argv):
    try:
        return subprocess.run(argv, capture_output=True).returncode == 0
    except OSError:
        return False


if not _runs(["kiro-cli", "--version"]):
    import _trailer
    if os.environ.get("NM_SHARD_KIRO_AUTH") == "1":
        print("FAIL: kiro-cli not available on a kiro_auth shard (broken image)")
        sys.exit(1)
    print("SKIP: kiro-cli not available")
    _trailer.skip("kiro-cli not available")

# ── Temp HOME before neptune_memory is imported ───────────────────────
_REAL_HOME = os.path.expanduser("~")
_REAL_XDG = (os.environ.get("NM_TEST_REAL_XDG_DATA_HOME") or os.environ.get("XDG_DATA_HOME")
             or os.path.join(_REAL_HOME, ".local", "share"))   # kiro-cli login lives here
for _k, _f in (("AWS_SHARED_CREDENTIALS_FILE", "credentials"), ("AWS_CONFIG_FILE", "config")):
    _p = os.path.join(_REAL_HOME, ".aws", _f)
    if _k not in os.environ and os.path.isfile(_p):
        os.environ[_k] = _p
TMP_HOME = tempfile.mkdtemp(prefix="meaculpa-rca-home-")
# A phrase unrelated to the fault, only in the local episode: a paraphrase
# has no reason to repeat it, so finding it in the graph means text was copied.
LOCAL_TOKEN = "the heron counted " + __import__("secrets").token_hex(4) + " lanterns"
os.environ["HOME"] = TMP_HOME
os.environ.pop("NEPTUNE_MEMORY_EPISODE_DIR", None)
for _k in ("NEPTUNE_MEMORY_SCOPE_ID", "NEPTUNE_MEMORY_SESSION_ID", "NEPTUNE_TASK_ID",
           "NEPTUNE_MEMORY_TASK_ID", "NEPTUNE_TASK_TITLE", "NEPTUNE_WORKER_MODE",
           "NM_WORKER_COMMAND", "NEPTUNE_MEMORY_HOME", "NEPTUNE_MEMORY_AGENT_NAME"):
    os.environ.pop(_k, None)
os.environ["NEPTUNE_MEMORY_EPISODE_STORAGE"] = "both"
os.environ.setdefault("NEPTUNE_MEMORY_USER_LOGIN", os.environ.get("USER") or "testuser")
import atexit  # noqa: E402
atexit.register(shutil.rmtree, TMP_HOME, True)

from harness import *  # noqa: E402,F401,F403 — harness re-guards the endpoint
import neptune_memory.graph as G  # noqa: E402
import neptune_memory.server as S  # noqa: E402
from neptune_memory.global_procedures import install_global_procedures  # noqa: E402

RCA_TIMEOUT = int(os.environ.get("NM_MEACULPA_RCA_TIMEOUT", "1200"))
FACETS = (FACET_MEACULPA_FAILURE_MODE, FACET_MEACULPA_CONDITIONS, FACET_MEACULPA_OUTCOME)
STATE = {}


def q(cypher, params=None):
    return S._raw_query(cypher, params or {})


def _snapshot(nid):
    p = q("MATCH (n {id: $id}) RETURN properties(n) AS p, labels(n) AS l", {"id": nid})
    e = q("MATCH (n {id: $id})-[e]->(m) RETURN type(e) AS t, m.id AS m", {"id": nid})
    assert p, f"node {nid} not found"
    return (json.dumps(p[0]["p"], sort_keys=True, default=str), sorted(p[0]["l"]),
            sorted((r["t"], r["m"]) for r in e))


def _task_status(tid):
    return (json.loads(S.TaskGet(task_id=tid, mode="status")).get("task") or {})


def _run_logs():
    out = ""
    root = os.path.join(TMP_HOME, ".local", "share", "neptune-memory", "runs", "workers")
    for dp, _dn, fn in os.walk(root):
        if "output.log" in fn:
            try:
                with open(os.path.join(dp, "output.log"), errors="replace") as f:
                    out += f"\n--- {dp}/output.log ---\n" + f.read()[-8000:]
            except OSError:
                pass
    return out


@test("MI-03: real supervisor + worker + kiro-cli run MeaCulpaRCAProc to done; /__MCA holds "
      "the Issue (wasDerivedFrom filing, grounded Argument, assessedSeverity, facet tag)")
def _():
    for rel, action in install_global_procedures(PROJECT_DIR):
        print(f"  procedure {rel}: {action}")
    G.pin_session_id("session/s-" + secrets.token_hex(6))
    scope = json.loads(S.ScopeCreate(name=f"mi03-filer-{secrets.token_hex(4)}", kind="project"))["id"]
    os.environ["NEPTUNE_MEMORY_SCOPE_ID"] = scope
    # A local-only episode (the default storage): the RCA must
    # read it from local storage on this host; the graph never holds it.
    os.environ["NEPTUNE_MEMORY_EPISODE_STORAGE"] = "local"
    ep = json.loads(S.EpisodeCreate(
        human_input="Run the unit tests for the parser before you push.",
        agent_response=f"Aside: {LOCAL_TOKEN}. I pushed the parser change to the shared "
                       "branch. I did not run the unit tests first; I assumed they still passed."))
    os.environ["NEPTUNE_MEMORY_EPISODE_STORAGE"] = "both"
    ep = "episode/" + ep["id"].rsplit("/", 1)[-1]
    assert not q("MATCH (e) WHERE e.id ENDS WITH $s RETURN e.id AS id",
                 {"s": "/" + ep.rsplit("/", 1)[-1]}), "the cited episode reached the graph"
    resp = json.loads(S.MeaCulpa(
        severity="S3",
        what_went_wrong="I pushed a parser change without running the unit tests the user "
                        "asked for; I assumed they passed. I should have run them first.",
        episodes=[{"id": ep, "summary": "I pushed the parser change without running its unit tests."}]))
    os.environ.pop("NEPTUNE_MEMORY_SCOPE_ID", None)
    assert "error" not in resp and resp.get("rca_queued") is True, resp
    fid = G._resolve_id(resp["id"])
    STATE["filing"], STATE["before"] = fid, _snapshot(fid)
    tasks = q(f"MATCH (t:`{MEMORY_TASK}`) WHERE t.`{DCTERMS_DESC}` CONTAINS $f "
              f"RETURN t.id AS id", {"f": fid})
    assert len(tasks) == 1, f"expected one RCA task naming {fid}, got {tasks}"
    tid = tasks[0]["id"]
    mca = q(f"MATCH (s) WHERE s.`{RDFS_LABEL}` = '__MCA' RETURN s.id AS id")
    assert len(mca) == 1, mca
    mca = mca[0]["id"]

    # The worker uses the real default (local) storage: in "both" mode its own
    # turn episodes would carry the episode text into the graph.
    env = {**os.environ, "NEPTUNE_MEMORY_EPISODE_STORAGE": "local", "HOME": TMP_HOME, "XDG_DATA_HOME": _REAL_XDG,
           "PYTHONPATH": PROJECT_DIR}
    cmd = [sys.executable, os.path.join(PROJECT_DIR, "bin", "worker-supervisor"), "--run-once",
           "--max-workers", "1", "--worker-agent", "NeptuneMemory", "--worker-mode=kiro-v2",
           "--worker-options=--trust-all-tools", "--allow-local"]
    sup = subprocess.run(cmd, env=env, cwd=PROJECT_DIR, capture_output=True, text=True,
                         timeout=300)
    diag = f"\n--- supervisor rc={sup.returncode} ---\n{sup.stdout[-3000:]}\n{sup.stderr[-3000:]}"
    assert sup.returncode == 0, diag
    m = re.search(r"launched worker pid=(\d+)", sup.stdout + sup.stderr)
    assert m, f"supervisor launched no worker{diag}"
    wpid = int(m.group(1))

    deadline = time.time() + RCA_TIMEOUT
    status = None
    while time.time() < deadline:
        status = _task_status(tid).get("status")
        alive = os.path.exists(f"/proc/{wpid}")
        if alive:
            try:
                with open(f"/proc/{wpid}/stat") as f:
                    alive = f.read().rsplit(")", 1)[1].split()[0] != "Z"
            except OSError:
                alive = False
        if status in ("done", "failed", "blocked", "superseded") and not alive:
            break
        time.sleep(5)
    t = _task_status(tid)
    diag += f"\n--- task ---\n{t}" + _run_logs()
    assert t.get("status") == "done", f"RCA task {tid} ended {t.get('status')!r}{diag}"

    issues = q(f"MATCH (i:`{IBIS_ISSUE}`)-[:`{PROV_DERIVED_FROM}`]->(f {{id: $f}}) "
               f"RETURN i.id AS id", {"f": fid})
    assert len(issues) == 1, f"expected one Issue wasDerivedFrom the filing, got {issues}{diag}"
    iid = issues[0]["id"]
    STATE["issue"] = iid
    assert q(f"MATCH (i {{id: $i}})-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $m}}) RETURN s.id AS s",
             {"i": iid, "m": mca}), f"Issue {iid} is not in /__MCA {mca}{diag}"
    grounded = q(
        f"MATCH (ev:`{MEMORY_EVIDENCE}`)-[:`{MEMORY_GROUNDS}`]->(a:`{IBIS_ARGUMENT}`)"
        f"-[:`{IBIS_SUPPORTS}`|`{IBIS_OPPOSES}`*1..3]->()-[:`{IBIS_RESPONDS_TO}`]->(i {{id: $i}}) "
        f"RETURN DISTINCT a.id AS a", {"i": iid})
    assert grounded, f"no Argument grounded by Evidence under Issue {iid}{diag}"
    sev = q(f"MATCH (i {{id: $i}})-[:`{MEMORY_ASSESSED_SEVERITY}`]->(c:`{SKOS_CONCEPT}`)"
            f"-[:`{SKOS_IN_SCHEME}`]->(s {{id: $s}}) RETURN c.id AS c",
            {"i": iid, "s": FACET_MEACULPA_SEVERITY})
    assert len(sev) == 1, f"Issue {iid} assessedSeverity into the severity scheme: {sev}{diag}"
    tags = q(f"MATCH (i {{id: $i}})-[:`{DCTERMS_SUBJECT}`]->(c:`{SKOS_CONCEPT}`)"
             f"-[:`{SKOS_IN_SCHEME}`]->(s) WHERE s.id IN $f RETURN c.id AS c",
             {"i": iid, "f": list(FACETS)})
    assert tags, f"Issue {iid} has no facet tag from {FACETS}{diag}"
    # The RCA read the local episode and cited it by id, without copying its
    # text: the branch name exists only in the episode.
    rows = [r for r in q("MATCH (n) WHERE NOT n:`" + MEMORY_TASK + "` AND n.id <> $f "
                         "RETURN n.id AS id, properties(n) AS p", {"f": fid})]
    leaked = [r["id"] for r in rows if LOCAL_TOKEN in json.dumps(r["p"], default=str)]
    assert not leaked, f"RCA copied local episode text into the graph: {leaked}{diag}"
    cites = [r["id"] for r in rows if ep.rsplit("/", 1)[-1] in json.dumps(r["p"], default=str)]
    assert cites, f"no RCA record cites the local episode {ep} by id{diag}"
    print(f"  RCA task {tid} done; Issue {iid}; severity {sev[0]['c']}; "
          f"{len(grounded)} grounded argument(s); tags {[r['c'] for r in tags]}")


@test("MI-04: the filing is unchanged by the RCA (properties and out-edges equal those "
      "right after the call)", preamble=False)
def _():
    assert STATE.get("filing") and STATE.get("issue"), "MI-03 did not complete"
    after = _snapshot(STATE["filing"])
    assert after == STATE["before"], f"filing changed by the RCA:\n before {STATE['before']}\n after  {after}"
