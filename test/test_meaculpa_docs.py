#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""MeaCulpa documentation tests: MD-01..MD-05.

Text checks only: no graph reads or writes, so these run anywhere, with or
without a local Neptune container.
"""
import inspect
import os
import re
import sys
import tempfile

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# The API guide is package data in a tree that ships it inside the package,
# and a resource file beside the package in a tree that does not.
_GUIDES = (os.path.join(ROOT, "neptune_memory", "MCP_API_GUIDE.md"),
           os.path.join(ROOT, "resources", "MCP_API_GUIDE.md"))
GUIDE = next((p for p in _GUIDES if os.path.isfile(p)), _GUIDES[0])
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


def test_md01_guide_decision_table_row():
    """MD-01: MCP_API_GUIDE.md has the decision-table row with the five labels."""
    rows = [l for l in _read(GUIDE).splitlines() if "MeaCulpa" in l and "fault" in l.lower()]
    assert rows, "no MeaCulpa decision-table row"
    assert any(all(lb in r for lb in LABELS) for r in rows), f"row lacks the five labels: {rows}"


def test_md02_architecture_lists_meaculpa():
    """MD-02: ARCHITECTURE.md lists memory:MeaCulpa, its edges, the four schemes and /__MCA."""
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


def test_md03_tool_docstring():
    """MD-03: tool docstring states the five severity tests, when to file, what not to file, timing, no escalation."""
    import neptune_memory.server as S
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


def test_md04_rca_procedure_installs_and_names_required_items():
    """MD-04: MeaCulpaRCAProc.md ships next to MCACriticProc.md in the deploy (no host copy) and its body names the required items."""
    body = _read(RCA)
    from neptune_memory.global_procedures import MCA_GROUP, procedure_path, read_procedure
    for name in ("MCACriticProc.md", "MeaCulpaRCAProc.md"):
        path = procedure_path(MCA_GROUP, name)
        assert os.path.isfile(path), f"{name} not in the deploy at {path}"
        assert read_procedure(MCA_GROUP, name), f"{name} not readable through read_procedure"
    assert read_procedure(MCA_GROUP, "MeaCulpaRCAProc.md") == body, \
        "the deploy's MeaCulpaRCAProc.md is not the checkout's file"
    for needle in ("/__MCA", "prov:wasDerivedFrom", "memory:assessedSeverity") + FACETS3:
        assert needle in body, f"RCA procedure lacks {needle}"
    f = _flat(body)
    assert "roompost" in f and "redact" in f, "RCA procedure lacks RoomPost-style redaction"
    assert re.search(r"(no|never|not)[^.]*steering[- ]tagged", f), \
        "RCA procedure does not say it writes no steering-tagged Resources"
    assert re.search(r"never edit[s]? the filing|not edit the filing|never modif[a-z]* the filing", f), \
        "RCA procedure does not say it never edits the filing"


def test_md06_rca_procedure_gives_exact_severity_edge():
    """MD-06: the RCA procedure gives the full-IRI assessedSeverity edge and the concept IRI spelling, with a count check."""
    b = _read(RCA)
    assert "`http://aws.amazon.com/neptune/memory/vocab#assessedSeverity`" in b
    assert "http://aws.amazon.com/neptune/memory/vocab#meaculpa-severity-sN" in b
    assert "RETURN count(*) AS n" in b


def test_md07_architecture_lists_meaculpa_attribution():
    """MD-07: ARCHITECTURE.md, the tool docstring and the API guide name the MeaCulpa -> SoftwareAgent attribution and the PROV path to the Session; none documents a direct MeaCulpa -> Session dcterms:isPartOf edge (dcterms:isPartOf on a filing is scope membership only)."""
    import neptune_memory.server as S
    arch = _read(ARCH)
    assert re.search(r"prov:wasAttributedTo\s+MeaCulpa . SoftwareAgent", arch)
    assert not re.search(r"dcterms:isPartOf\s+MeaCulpa . Session", arch)
    assert re.search(r"On a MeaCulpa filing,\s+`prov:wasAttributedTo`", re.sub(r"\s+", " ", arch))
    d = _flat(inspect.getdoc(S.MeaCulpa) or "")
    assert "prov:wasattributedto" in d and "agent-iri" in d and "prov:softwareagent" in d
    assert "prov:wasgeneratedby" in d and "dcterms:ispartof -> your session" not in d
    g = _read(GUIDE)
    assert "MeaCulpa filing" in g and "wasAttributedTo" in g and "isPartOf -> your Session" not in g


def test_md05_rca_procedure_cites_local_episodes_by_id():
    """MD-05: the RCA procedure never quotes or copies local episode text; it cites by id and paraphrases."""
    f = _flat(_read(RCA))
    assert "quoted, redacted" not in f, "RCA procedure still lets local episode text out as quoted Evidence"
    assert "cite the episode text" not in f, "RCA procedure still tells the RCA to cite episode text"
    assert re.search(r"never quote or copy its text", f), \
        "RCA procedure does not forbid quoting or copying local episode text"
    assert re.search(r"cite[sd]? a local episode by its id|cites each episode by id", f), \
        "RCA procedure does not say to cite local episodes by id"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
