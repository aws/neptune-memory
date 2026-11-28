#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""MeaCulpa integration test MI-05: bootstrap on a fresh graph via real bin/setup.

No fakes: the graph is wiped (no harness bootstrap), then bin/setup's real
graph bootstrap step (``_bootstrap_graph_and_s3``, which every setup run
takes) runs in a subprocess against the shard's local Neptune container, with
a temp HOME. The test then reads the graph.

A pytest file: collecting it needs no graph. The case runs only against a
local Neptune container; the module fixture fails it (never skips) when the
endpoint or graph id is not a local test graph.
"""
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(HERE)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from neptune_memory.vocab import (  # noqa: E402 — constants only, no graph
    MEMORY, OA_ANNOTATION, RDFS_LABEL, RDFS_SUB_CLASS_OF, SKOS_CONCEPT,
    SKOS_CONCEPT_SCHEME, SKOS_IN_SCHEME,
)

_LOCAL_HOSTS = ("://localhost", "://127.0.0.1", "://[::1]")
MEACULPA = f"{MEMORY}MeaCulpa"
MCA_NAME = "__MCA"
_HEX12 = re.compile(r"/scope/S-[0-9a-f]{12}$")
SCHEMES = {
    f"{MEMORY}facet-meaculpa-severity": 5,
    f"{MEMORY}facet-meaculpa-failure-mode": 9,
    f"{MEMORY}facet-meaculpa-conditions": 6,
    f"{MEMORY}facet-meaculpa-outcome": 5,
}

# Bound by graph_env: the temp HOME, the harness and neptune_memory modules.
TMP_HOME = None
H = G = S = bs = None


def _require_local_graph():
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep or not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"test_meaculpa_setup_integ.py requires a local endpoint; got {ep!r}",
                    pytrace=False)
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
    global TMP_HOME, H, G, S, bs
    _require_local_graph()
    saved = os.environ.copy()
    real_home = os.path.expanduser("~")
    for k, f in (("AWS_SHARED_CREDENTIALS_FILE", "credentials"), ("AWS_CONFIG_FILE", "config")):
        p = os.path.join(real_home, ".aws", f)
        if k not in os.environ and os.path.isfile(p):
            os.environ[k] = p
    TMP_HOME = tempfile.mkdtemp(prefix="meaculpa-setup-home-")
    os.environ["HOME"] = TMP_HOME
    for k in ("NEPTUNE_MEMORY_SCOPE_ID", "NEPTUNE_MEMORY_SESSION_ID", "NEPTUNE_TASK_ID"):
        os.environ.pop(k, None)
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import harness as H
    import neptune_memory.bootstrap as bs
    import neptune_memory.graph as G
    import neptune_memory.server as S
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)
        shutil.rmtree(TMP_HOME, ignore_errors=True)


def q(cypher, params=None):
    return S._raw_query(cypher, params or {})


def _mca_ids():
    rows = q(f"MATCH (s) WHERE s.`{RDFS_LABEL}` = $n RETURN s.id AS id", {"n": MCA_NAME})
    return sorted(r["id"] for r in rows)


#: Runs bin/setup's own graph step (graph check, schema bootstrap, bucket),
#: the step every setup run takes, without the rest of install(): the agent
#: configs, CloudWatch, daemon, config file and supervisor write to the host.
#: argv: the bin/setup path, the graph id.
_SETUP_BOOTSTRAP = """
import importlib.machinery, importlib.util, os, sys
path, graph_id = sys.argv[1], sys.argv[2]
loader = importlib.machinery.SourceFileLoader("nm_setup", path)
mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("nm_setup", loader, origin=path))
mod.__file__ = path
loader.exec_module(mod)
mod._bootstrap_graph_and_s3(graph_id, region=os.environ.get("AWS_DEFAULT_REGION") or "us-east-1")
"""


def test_mi05_real_setup_bootstraps_a_fresh_graph():
    """MI-05: fresh graph + bin/setup's real graph bootstrap step: four schemes, subclass edge, /__MCA with the id the tool ensures."""
    H._clear()                                 # fresh graph: nothing bootstrapped
    G._session_id_cached = G._SESSION_UNRESOLVED
    G.pin_session_id(None)
    G._agent_node_id_cached = None
    G._interaction_seq = 0
    for scheme in SCHEMES:
        assert not q("MATCH (s {id: $s}) RETURN s.id AS id", {"s": scheme}), \
            f"graph not fresh: {scheme} exists before setup"
    assert not _mca_ids(), f"graph not fresh: /__MCA exists before setup: {_mca_ids()}"

    env = {**os.environ, "HOME": TMP_HOME, "PYTHONPATH": PROJECT_DIR}
    r = subprocess.run([sys.executable, "-c", _SETUP_BOOTSTRAP, os.path.join(PROJECT_DIR, "bin", "setup"),
                        os.environ["NEPTUNE_GRAPH_ID"]],
                       env=env, cwd=PROJECT_DIR, capture_output=True, text=True, timeout=300)
    out = f"\n--- bin/setup bootstrap rc={r.returncode} ---\n{r.stdout[-4000:]}\n{r.stderr[-4000:]}"
    print(out)
    assert r.returncode == 0, f"bin/setup's graph bootstrap exited {r.returncode}{out}"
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


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
