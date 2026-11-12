#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""MeaCulpa integration test MI-05: bootstrap on a fresh graph via real bin/setup.

No fakes: the graph is wiped (no harness bootstrap), then the real
`bin/setup --bootstrap-only` runs as a subprocess against the shard's local
Neptune container, with a temp HOME. The test then reads the graph.
"""
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile

# ── Local-endpoint guard ───────────────────
_EP = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
if not _EP or not any(h in _EP for h in ("://localhost", "://127.0.0.1", "://[::1]")):
    print(f"FATAL: test_meaculpa_setup_integ.py requires a local endpoint; got {_EP!r}")
    sys.exit(1)
if not os.environ.get("NEPTUNE_GRAPH_ID") or os.environ["NEPTUNE_GRAPH_ID"].startswith("g-"):
    print("FATAL: NEPTUNE_GRAPH_ID must name a local test graph")
    sys.exit(1)

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REAL_HOME = os.path.expanduser("~")
for _k, _f in (("AWS_SHARED_CREDENTIALS_FILE", "credentials"), ("AWS_CONFIG_FILE", "config")):
    _p = os.path.join(_REAL_HOME, ".aws", _f)
    if _k not in os.environ and os.path.isfile(_p):
        os.environ[_k] = _p
TMP_HOME = tempfile.mkdtemp(prefix="meaculpa-setup-home-")
os.environ["HOME"] = TMP_HOME
for _k in ("NEPTUNE_MEMORY_SCOPE_ID", "NEPTUNE_MEMORY_SESSION_ID", "NEPTUNE_TASK_ID"):
    os.environ.pop(_k, None)
import atexit  # noqa: E402
atexit.register(shutil.rmtree, TMP_HOME, True)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: E402,F401,F403
from harness import _clear  # noqa: E402
import neptune_memory.bootstrap as bs  # noqa: E402
import neptune_memory.graph as G  # noqa: E402
import neptune_memory.server as S  # noqa: E402

MEACULPA = f"{MEMORY}MeaCulpa"
MCA_NAME = "__MCA"
_HEX12 = re.compile(r"/scope/S-[0-9a-f]{12}$")
SCHEMES = {
    f"{MEMORY}facet-meaculpa-severity": 5,
    f"{MEMORY}facet-meaculpa-failure-mode": 9,
    f"{MEMORY}facet-meaculpa-conditions": 6,
    f"{MEMORY}facet-meaculpa-outcome": 5,
}


def q(cypher, params=None):
    return S._raw_query(cypher, params or {})


def _mca_ids():
    rows = q(f"MATCH (s) WHERE s.`{RDFS_LABEL}` = $n RETURN s.id AS id", {"n": MCA_NAME})
    return sorted(r["id"] for r in rows)


@test("MI-05: fresh graph + real bin/setup --bootstrap-only: four schemes, subclass edge, "
      "/__MCA with the id the tool ensures", preamble=False)
def _():
    _clear()                                   # fresh graph: nothing bootstrapped
    G._session_id_cached = G._SESSION_UNRESOLVED
    G.pin_session_id(None)
    G._agent_node_id_cached = None
    G._interaction_seq = 0
    for scheme in SCHEMES:
        assert not q("MATCH (s {id: $s}) RETURN s.id AS id", {"s": scheme}), \
            f"graph not fresh: {scheme} exists before setup"
    assert not _mca_ids(), f"graph not fresh: /__MCA exists before setup: {_mca_ids()}"

    env = {**os.environ, "HOME": TMP_HOME, "PYTHONPATH": PROJECT_DIR}
    r = subprocess.run([sys.executable, os.path.join(PROJECT_DIR, "bin", "setup"),
                        "--bootstrap-only"],
                       env=env, cwd=PROJECT_DIR, capture_output=True, text=True, timeout=300)
    out = f"\n--- bin/setup rc={r.returncode} ---\n{r.stdout[-4000:]}\n{r.stderr[-4000:]}"
    print(out)
    assert "Bootstrap failed" not in r.stdout + r.stderr, f"bin/setup bootstrap failed{out}"
    assert "/__MCA scope skipped" not in r.stdout + r.stderr, f"bin/setup skipped /__MCA{out}"

    for scheme, n in SCHEMES.items():
        rows = q(f"MATCH (c:`{SKOS_CONCEPT}`)-[:`{SKOS_IN_SCHEME}`]->"
                 f"(s:`{SKOS_CONCEPT_SCHEME}` {{id: $s}}) RETURN c.id AS c", {"s": scheme})
        assert len(rows) == n, f"{scheme}: {len(rows)} concepts after bin/setup, expected {n}{out}"
    assert q(f"MATCH (c {{id: $c}})-[:`{RDFS_SUB_CLASS_OF}`]->(p {{id: $p}}) RETURN p.id AS p",
             {"c": MEACULPA, "p": OA_ANNOTATION}), \
        f"no memory:MeaCulpa rdfs:subClassOf oa:Annotation after bin/setup{out}"
    ids = _mca_ids()
    assert len(ids) == 1 and _HEX12.search(ids[0]), f"/__MCA after bin/setup: {ids}{out}"
    assert ids[0] == bs.mca_scope_iri(), (ids, bs.mca_scope_iri())

    # The tool ensures the same scope: no second /__MCA after a filing.
    G.pin_session_id("session/s-" + secrets.token_hex(6))
    resp = json.loads(S.MeaCulpa(severity="S5", what_went_wrong="MI-05 ensure after setup"))
    assert "error" not in resp, resp
    assert _mca_ids() == ids, f"the tool ensured a different /__MCA: {_mca_ids()} vs {ids}"
