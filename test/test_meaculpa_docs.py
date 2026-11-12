#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""MeaCulpa documentation tests: MD-01..MD-04.

Text checks only; no graph writes (preamble=False).
"""
import inspect
import os
import re
import sys
import tempfile

_EP = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
if not _EP or not any(h in _EP for h in ("://localhost", "://127.0.0.1", "://[::1]")):
    print(f"FATAL: test_meaculpa_docs.py requires a local endpoint; got {_EP!r}")
    sys.exit(1)
if not os.environ.get("NEPTUNE_GRAPH_ID") or os.environ["NEPTUNE_GRAPH_ID"].startswith("g-"):
    print("FATAL: NEPTUNE_GRAPH_ID must name a local test graph")
    sys.exit(1)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: E402,F401,F403
import neptune_memory.server as S  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GUIDE = os.path.join(ROOT, "resources", "MCP_API_GUIDE.md")
ARCH = os.path.join(ROOT, "ARCHITECTURE.md")
RCA = os.path.join(ROOT, "resources", "procedures", "mca", "MeaCulpaRCAProc.md")
LABELS = ("S1 Critical", "S2 High", "S3 Medium", "S4 Low", "S5 Informational")
SCHEMES = ("memory:facet-meaculpa-severity", "memory:facet-meaculpa-failure-mode",
           "memory:facet-meaculpa-conditions", "memory:facet-meaculpa-outcome")
FACETS3 = SCHEMES[1:]


def _read(p):
    assert os.path.isfile(p), f"missing {p}"
    with open(p, encoding="utf-8") as f:
        return f.read()


def _flat(s):
    return re.sub(r"\s+", " ", s).lower()


@test("MD-01: MCP_API_GUIDE.md has the decision-table row with the five labels", preamble=False)
def _():
    rows = [l for l in _read(GUIDE).splitlines() if "MeaCulpa" in l and "fault" in l.lower()]
    assert rows, "no MeaCulpa decision-table row"
    assert any(all(lb in r for lb in LABELS) for r in rows), f"row lacks the five labels: {rows}"


@test("MD-02: ARCHITECTURE.md lists memory:MeaCulpa, its edges, the four schemes and /__MCA", preamble=False)
def _():
    t = _read(ARCH)
    for needle in ("memory:MeaCulpa", "memory:reportedSeverity", "memory:assessedSeverity",
                   "__MCA") + SCHEMES:
        assert needle in t, f"ARCHITECTURE.md lacks {needle}"
    # The type row and its edges sit together: the type is declared a subclass
    # of oa:Annotation and the hasTarget edge is named with it.
    assert re.search(r"memory:MeaCulpa[^\n]*oa:Annotation|oa:Annotation[^\n]*memory:MeaCulpa", t), \
        "ARCHITECTURE.md does not state memory:MeaCulpa rdfs:subClassOf oa:Annotation"
    assert re.search(r"oa:hasTarget[^\n]*MeaCulpa|MeaCulpa[^\n]*oa:hasTarget", t), \
        "ARCHITECTURE.md does not list the MeaCulpa oa:hasTarget edge"


@test("MD-03: tool docstring states the five severity tests, when to file, what not to file, timing, no escalation", preamble=False)
def _():
    fn = getattr(S, "MeaCulpa", None)
    assert fn is not None, "MeaCulpa tool missing from neptune_memory.server"
    d = _flat(inspect.getdoc(fn) or "")
    for lb in LABELS:
        assert lb.lower() in d, f"docstring lacks severity label {lb}"
    # The five severity tests (design table), by their distinguishing words.
    for phrase in ("no workaround", "needs a human to repair", "redid work",
                   "fully reversed", "near miss"):
        assert phrase in d, f"docstring lacks severity test phrase {phrase!r}"
    # When to file.
    assert "should have checked" in d, "docstring lacks when to file"
    # Do not file expected outcomes.
    assert "expected outcomes" in d, "docstring lacks 'do not file expected outcomes'"
    # File at the next pause; a repeated identical slip once.
    assert "next pause" in d, "docstring lacks 'file at the next pause'"
    assert re.search(r"repeated[^.]*slip[^.]*once", d), "docstring lacks 'file a repeated slip once'"
    # Filing does not escalate.
    assert re.search(r"does not escalate|not an escalation", d), \
        "docstring lacks 'filing does not escalate'"


@test("MD-04: MeaCulpaRCAProc.md exists, installs like MCACriticProc.md, and its body names the required items", preamble=False)
def _():
    body = _read(RCA)
    from neptune_memory.global_procedures import install_global_procedures
    with tempfile.TemporaryDirectory() as root:
        install_global_procedures(ROOT, root=root)
        assert os.path.isfile(os.path.join(root, "mca", "MCACriticProc.md")), "baseline install broken"
        assert os.path.isfile(os.path.join(root, "mca", "MeaCulpaRCAProc.md")), \
            "MeaCulpaRCAProc.md not installed with MCACriticProc.md"
    for needle in ("/__MCA", "prov:wasDerivedFrom", "memory:assessedSeverity") + FACETS3:
        assert needle in body, f"RCA procedure lacks {needle}"
    f = _flat(body)
    assert "roompost" in f and "redact" in f, "RCA procedure lacks RoomPost-style redaction"
    assert re.search(r"(no|never|not)[^.]*steering[- ]tagged", f), \
        "RCA procedure does not say it writes no steering-tagged Resources"
    assert re.search(r"never edit[s]? the filing|not edit the filing|never modif[a-z]* the filing", f), \
        "RCA procedure does not say it never edits the filing"


@test("MD-05: the RCA procedure never quotes or copies local episode text; it cites by id and paraphrases", preamble=False)
def _():
    f = _flat(_read(RCA))
    assert "quoted, redacted" not in f, "RCA procedure still lets local episode text out as quoted Evidence"
    assert "cite the episode text" not in f, "RCA procedure still tells the RCA to cite episode text"
    assert re.search(r"never quote or copy its text", f), \
        "RCA procedure does not forbid quoting or copying local episode text"
    assert re.search(r"cite[sd]? a local episode by its id|cites each episode by id", f), \
        "RCA procedure does not say to cite local episodes by id"
