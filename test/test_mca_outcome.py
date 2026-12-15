# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Critic outcome contract (neptune_memory.mca.parse_critic_outcome) and its
telemetry in the prompt hook (steering._report_critic_outcome)."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from neptune_memory.mca import MCA_ERROR_PREFIX, parse_critic_outcome  # noqa: E402
from neptune_memory import steering  # noqa: E402

IRI = "https://g-x.us-east-1.neptune-graph.amazonaws.com/resource/R-00008000"


@pytest.mark.parametrize("outcome,ids", [
    ("R-00008000", ["R-00008000"]),
    ("R-00008000, R-00008003", ["R-00008000", "R-00008003"]),
    (IRI, ["R-00008000"]),                                   # preferred form
    (f"{IRI},R-00008003", ["R-00008000", "R-00008003"]),
    ("NOTHING", []),
    ("NOTHING — insufficient episodes", []),
    ("NOTHING - insufficient episodes", []),
])
def test_compliant(outcome, ids):
    got, errs, ok = parse_critic_outcome(outcome)
    assert (got, errs, ok) == (ids, [], True)


@pytest.mark.parametrize("outcome", [
    "Created R-00008000 for the P critic",       # prose around ids
    "NOTHING. The agent did fine.",               # prose after NOTHING
    "NOTHING —",                                  # dash without reason
    "R-00008000\nR-89abcdef",                     # ids on two lines
    "R-0123ABCD",                                 # not a valid id
    "",
])
def test_non_compliant_still_salvages_ids(outcome):
    got, _, ok = parse_critic_outcome(outcome)
    assert ok is False
    if "R-00008000" in outcome:
        assert "R-00008000" in got


def test_none_is_non_compliant():
    assert parse_critic_outcome(None) == ([], [], False)


def test_error_lines_are_extracted_and_do_not_break_compliance():
    out = (f"{MCA_ERROR_PREFIX} episode E-1 full text unavailable\n"
           f"R-00008000\n"
           f"{MCA_ERROR_PREFIX}   GraphSearch failed: timeout")
    ids, errs, ok = parse_critic_outcome(out)
    assert ids == ["R-00008000"] and ok is True
    assert errs == ["episode E-1 full text unavailable", "GraphSearch failed: timeout"]


def test_duplicate_ids_are_deduplicated_in_order():
    ids, _, ok = parse_critic_outcome(f"R-00008003, {IRI}, R-00008003")
    assert ids == ["R-00008003", "R-00008000"] and ok is True


def test_report_emits_one_record_per_error_and_one_for_non_compliance(monkeypatch):
    from neptune_memory import telemetry
    calls = []
    monkeypatch.setattr(telemetry, "emit",
                        lambda name, d, status, **kw: calls.append((name, status, kw)))
    steering._report_critic_outcome("T-1", "MCACriticProc", "bad prose",
                                    ["a", "b"], False)
    names = [c[0] for c in calls]
    assert names == ["MCACriticRun", "MCACriticError", "MCACriticError",
                     "MCAOutcomeNonCompliant"]
    assert all(c[1] == "error" and c[2]["component"] == "hooks" for c in calls)
    assert calls[1][2]["properties"]["task_id"] == "T-1"


def test_report_compliant_without_errors_emits_only_the_run(monkeypatch):
    from neptune_memory import telemetry
    calls = []
    monkeypatch.setattr(telemetry, "emit", lambda *a, **k: calls.append(a))
    steering._report_critic_outcome("T-1", "P", "R-00008000", [], True)
    assert [c[0] for c in calls] == ["MCACriticRun"]


def test_report_never_raises(monkeypatch):
    from neptune_memory import telemetry

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(telemetry, "emit", boom)
    steering._report_critic_outcome("T-1", "P", "x", ["e"], False)


def test_prompt_hook_uses_the_parser():
    src = open(steering.__file__, encoding="utf-8").read()
    assert "parse_critic_outcome(outcome)" in src
    assert "re.findall(r'R-[a-f0-9]{8}', outcome)" not in src


def test_over_long_id_is_not_truncated_into_a_valid_one():
    ids, _, ok = parse_critic_outcome("R-00008000ef")
    assert ids == [] and ok is False
    ids, _, ok = parse_critic_outcome(f"{IRI}ff")
    assert ids == [] and ok is False


@pytest.mark.parametrize("outcome", ["PR-00008000", "QR-00008000", "xR-00008000"])
def test_ids_inside_other_ids_are_not_salvaged(outcome):
    ids, _, ok = parse_critic_outcome(outcome)
    assert ids == [] and ok is False


def test_report_uses_procedure_uri_from_pending_entry():
    src = open(steering.__file__, encoding="utf-8").read()
    assert 'entry.get("procedure_uri") or proc_id' in src


def test_report_carries_no_outcome_text(monkeypatch):
    """structure only; the text goes to the local diag log."""
    from neptune_memory import telemetry
    calls, diags = [], []
    monkeypatch.setattr(telemetry, "emit",
                        lambda name, d, status, **kw: calls.append(kw["properties"]))
    monkeypatch.setattr(steering, "_diag", lambda m: diags.append(m))
    outcome_text = "user said: deploy to prod with key hunter2"
    steering._report_critic_outcome("T-1", "file:///p.md", outcome_text, [outcome_text], False)
    flat = json.dumps(calls)
    assert "hunter2" not in flat and "deploy" not in flat
    assert all("error_message" not in c for c in calls)
    assert calls[-1]["reason"] == "bad_token" and calls[-1]["outcome_chars"] == len(outcome_text)
    assert any("hunter2" in d for d in diags)


@pytest.mark.parametrize("outcome,reason", [
    ("", "empty"), ("a\nb", "multi_line"),
    ("NOTHING. fine", "nothing_with_text"), ("Created R-00008000", "bad_token")])
def test_noncompliance_reason(outcome, reason):
    assert steering._noncompliance_reason(outcome) == reason


@pytest.mark.parametrize("critics, want", [
    (["ibis_connections"], "ibis_connections"),
    (["no_such_critic"], None),  # none known: the procedure's whole set
    ([], None),
    (None, None),
])
def test_critic_run_record_never_has_an_empty_critic(monkeypatch, critics, want):
    """ (steering.py:142): unknown critic names fall back to the procedure's set."""
    from neptune_memory import telemetry
    from neptune_memory.global_procedures import MCA_PROCEDURE_CRITICS
    calls = []
    monkeypatch.setattr(telemetry, "emit", lambda name, d, status, **kw: calls.append((name, kw)))
    steering._report_critic_run("T-1", "MCACriticProc", "R-00008000", [], True, critics=critics)
    got = calls[0][1]["properties"]["critic"]
    assert got == (want or ",".join(MCA_PROCEDURE_CRITICS["MCACriticProc.md"]))
    assert got
