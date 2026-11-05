# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Guard for the StagingPoolId_v1 TLC VIEW.

ViewId projects out resume, cperm and leng (the session-file rule removed env_s/cfg_s;
file_s is read by consumers and stays in the view). That is
sound only while they stay a closed sink: no guard and no update of any other
variable reads them. This test fails when a definition outside the sink's own
writers reads one of them unprimed (``v[...]`` not as ``[v EXCEPT ...]``).
If it fails, add the variable back to ViewId (or justify a new allowlisted
writer) and re-run the cfg and its mutants.
"""
import re
import sys
from pathlib import Path

import pytest

MODEL = Path(__file__).resolve().parent.parent / "features" / "tlaplus" / "StagingPoolId_v1.tla"
VIEW_CFG = MODEL.with_name("StagingPoolId_v1_safety.cfg")
SINK = ("resume", "cperm", "leng")
# Definitions that may read sink variables: they write only sink variables
# (RefreshResume, CfgRewrite, FileLost), or are type/witness predicates.
# InitId reads cperm only as set by the same Init conjunct (cperm =
# ShapePerm(e0[a])), i.e. inside the step that sets it.
# idVars is the frame tuple (used only in UNCHANGED / [][...]_idVars).
ALLOWED = {"idVars", "TypeOKId", "InitId", "RefreshResume", "CfgRewrite",
           "WitnessResumeChanged", "WitnessBothEngines"}


def _definitions(text):
    text = re.sub(r"\\\*.*", "", text)  # strip TLA+ line comments
    out = {}
    for chunk in re.split(r"\n(?=[A-Za-z_]\w*(?:\([^)]*\))?\s*==)", text):
        m = re.match(r"([A-Za-z_]\w*)(?:\([^)]*\))?\s*==", chunk)
        if m:
            out[m.group(1)] = chunk
    return out


def _unprimed_reads(body, var):
    # Any unprimed use of v: indexed (v[x]), whole-function (DOMAIN v,
    # x \in v, F(v)), etc. Not reads: the primed target (v'), the
    # "[v EXCEPT" update form, and UNCHANGED tuples (frame conditions).
    body = re.sub(r"(?ms)^VARIABLES\b.*?(?=^\S|\Z)", "", body)  # declarations
    body = re.sub(r"UNCHANGED\s*<<[^>]*>>", "", body)
    body = re.sub(r"UNCHANGED\s+\w+", "", body)
    return [m for m in re.finditer(r"(?<![\w\[])" + var + r"(?![\w'])", body)
            if not body[m.end():].lstrip().startswith("EXCEPT")]


def test_view_in_cfg():
    assert "VIEW ViewId" in VIEW_CFG.read_text()


def test_view_omits_exactly_the_sink():
    defs = _definitions(MODEL.read_text())
    view = defs["ViewId"]
    for v in SINK:
        assert not re.search(r"\b" + v + r"\b", view), f"{v} unexpectedly in ViewId"


def test_sink_variables_only_read_by_their_writers():
    bad = []
    for name, body in _definitions(MODEL.read_text()).items():
        if name in ALLOWED:
            continue
        for v in SINK:
            if _unprimed_reads(body, v):
                bad.append(f"{name} reads {v}")
    assert not bad, ("VIEW ViewId is unsound if these reads stay: "
                     + "; ".join(bad) + ". Put the variable back in ViewId.")


def test_guard_detects_a_new_reader():
    text = MODEL.read_text() + "\nProbe == leng[\"a1\"] = NULL\n"
    defs = _definitions(text)
    assert _unprimed_reads(defs["Probe"], "leng")


def test_guard_detects_a_non_indexed_reader():
    text = MODEL.read_text() + "\nProbe2 == DOMAIN leng = {}\n"
    defs = _definitions(text)
    assert _unprimed_reads(defs["Probe2"], "leng")


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
