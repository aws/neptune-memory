# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for procedure summary format validation.

Tests _validate_procedure_summary() against the spec.
Pure Python — no graph, no container needed.
"""

import sys
import os

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from neptune_memory.validate_procedure_summary import _validate_procedure_summary, validate_and_report

# ─── Test infrastructure ─────────────────────────────────────────────────


# Each @test case is registered here and runs as one pytest case
# (test_case at the end of the file), in definition order. A script run goes
# through pytest.main, so every lane runs and counts the same cases.
_CASES = []


def test(name):
    def decorator(fn):
        _CASES.append((name, fn))
    return decorator


test.__test__ = False  # the registering decorator, not a case


# ─── Valid summaries ─────────────────────────────────────────────────────

print("Valid summaries:")

@test("docstring only — minimal valid")
def _():
    v = _validate_procedure_summary("Run the test suite.")
    assert v == [], f"Expected no violations, got {v}"

@test("docstring only — multiline")
def _():
    v = _validate_procedure_summary("Break the design into an executable task DAG\nwith dependency ordering.")
    assert v == [], f"Expected no violations, got {v}"

@test("full spec example — all sections")
def _():
    text = """Break the design into an executable task DAG with dependency
ordering and verification predicates.

Parameters:
  design_doc    Resource    required    Design document to decompose
  test_spec     Resource    required    Test specification

Outputs:
  - Task DAG with depends_on edges
  - Each task carries verification predicate and acceptance criteria
  - Gate verification subtasks

Exit Criteria:
  - Task DAG created with no cycles
  - Every task has verification predicate
  - Human approved decomposition"""
    v = _validate_procedure_summary(text)
    assert v == [], f"Expected no violations, got {v}"

@test("parameters only — no outputs or exit criteria")
def _():
    text = """Execute iterative design review on a code review.

Parameters:
  cr_id         string    required    Code review identifier
  round         integer   optional    Review round number"""
    v = _validate_procedure_summary(text)
    assert v == [], f"Expected no violations, got {v}"

@test("outputs only — no parameters or exit criteria")
def _():
    text = """Generate OWL 2 QL ground truth for benchmark evaluation.

Outputs:
  - TSV result files per query template
  - Coverage report"""
    v = _validate_procedure_summary(text)
    assert v == [], f"Expected no violations, got {v}"

@test("exit criteria only")
def _():
    text = """Run full sanitizer suite (ASan, TSan, UBSan).

Exit Criteria:
  - All sanitizer builds pass with zero findings
  - No new suppressions added"""
    v = _validate_procedure_summary(text)
    assert v == [], f"Expected no violations, got {v}"

@test("parameters + exit criteria — no outputs")
def _():
    text = """Rebase monorepo feature branch onto mainline safely.

Parameters:
  branch_name    string    required    Branch to rebase

Exit Criteria:
  - Branch rebased with no conflicts
  - All tests pass on rebased branch"""
    v = _validate_procedure_summary(text)
    assert v == [], f"Expected no violations, got {v}"

@test("optional parameter")
def _():
    text = """Bootstrap a new Trident project in the monorepo.

Parameters:
  project_name    string    required    Name of the new project
  template        string    optional    Template to use"""
    v = _validate_procedure_summary(text)
    assert v == [], f"Expected no violations, got {v}"

@test("custom type in parameter")
def _():
    text = """Deploy transport binary to metal instance.

Parameters:
  instance_id    EC2Instance    required    Target metal instance"""
    v = _validate_procedure_summary(text)
    assert v == [], f"Expected no violations, got {v}"


# ─── Invalid summaries ───────────────────────────────────────────────────

print("\nInvalid summaries:")

@test("empty string")
def _():
    v = _validate_procedure_summary("")
    assert len(v) == 1
    assert "empty" in v[0].lower()

@test("whitespace only")
def _():
    v = _validate_procedure_summary("   \n  \n  ")
    assert len(v) >= 1
    assert "required" in v[0].lower() or "empty" in v[0].lower()

@test("well-known parameter — scope_id")
def _():
    text = """Do something.

Parameters:
  scope_id    Scope    required    Target scope"""
    v = _validate_procedure_summary(text)
    assert len(v) == 1
    assert "well-known" in v[0].lower()

@test("well-known parameter — working_directory")
def _():
    text = """Do something.

Parameters:
  working_directory    path    required    Where to work"""
    v = _validate_procedure_summary(text)
    assert len(v) == 1
    assert "well-known" in v[0].lower()

@test("well-known parameter — constraints")
def _():
    text = """Do something.

Parameters:
  constraints    list    required    Active constraints"""
    v = _validate_procedure_summary(text)
    assert len(v) == 1
    assert "well-known" in v[0].lower()

@test("well-known parameter — decisions")
def _():
    text = """Do something.

Parameters:
  decisions    list    required    Prior decisions"""
    v = _validate_procedure_summary(text)
    assert len(v) == 1
    assert "well-known" in v[0].lower()

@test("invalid requiredness value")
def _():
    text = """Do something.

Parameters:
  foo    string    mandatory    A thing"""
    v = _validate_procedure_summary(text)
    assert any("required" in x and "optional" in x for x in v), f"Got {v}"

@test("parameter line too few fields")
def _():
    text = """Do something.

Parameters:
  foo    string"""
    v = _validate_procedure_summary(text)
    assert any("4+" in x or "fields" in x.lower() for x in v), f"Got {v}"

@test("parameter name not an identifier — starts with digit")
def _():
    text = """Do something.

Parameters:
  3foo    string    required    Bad name"""
    v = _validate_procedure_summary(text)
    assert any("identifier" in x.lower() for x in v), f"Got {v}"

@test("parameter name not an identifier — has dash")
def _():
    text = """Do something.

Parameters:
  my-param    string    required    Dashed name"""
    v = _validate_procedure_summary(text)
    assert any("identifier" in x.lower() for x in v), f"Got {v}"

@test("sections out of order — Exit Criteria before Parameters")
def _():
    text = """Do something.

Exit Criteria:
  - Done

Parameters:
  x    string    required    A thing"""
    v = _validate_procedure_summary(text)
    assert any("order" in x.lower() for x in v), f"Got {v}"

@test("sections out of order — Outputs before Parameters")
def _():
    text = """Do something.

Outputs:
  - Something

Parameters:
  x    string    required    A thing"""
    v = _validate_procedure_summary(text)
    assert any("order" in x.lower() for x in v), f"Got {v}"

@test("duplicate section")
def _():
    text = """Do something.

Parameters:
  x    string    required    A thing

Parameters:
  y    string    required    Another thing"""
    v = _validate_procedure_summary(text)
    assert any("duplicate" in x.lower() for x in v), f"Got {v}"

@test("empty Parameters section")
def _():
    text = """Do something.

Parameters:

Outputs:
  - A thing"""
    v = _validate_procedure_summary(text)
    assert any("empty" in x.lower() for x in v), f"Got {v}"

@test("output line missing bullet prefix")
def _():
    text = """Do something.

Outputs:
  Task DAG with edges"""
    v = _validate_procedure_summary(text)
    assert any("- " in x for x in v), f"Got {v}"

@test("exit criteria line missing bullet prefix")
def _():
    text = """Do something.

Exit Criteria:
  All tests pass"""
    v = _validate_procedure_summary(text)
    assert any("- " in x for x in v), f"Got {v}"

@test("multiple well-known params — reports all")
def _():
    text = """Do something.

Parameters:
  scope_id    Scope    required    Target
  working_directory    path    required    Dir
  real_param    string    required    Legit"""
    v = _validate_procedure_summary(text)
    well_known_violations = [x for x in v if "well-known" in x.lower()]
    assert len(well_known_violations) == 2, f"Expected 2 well-known violations, got {well_known_violations}"


# ─── Edge cases ──────────────────────────────────────────────────────────

print("\nEdge cases:")

@test("extra blank lines between sections — tolerated")
def _():
    text = """Do something.

Parameters:
  x    string    required    A thing


Outputs:
  - Something"""
    v = _validate_procedure_summary(text)
    assert v == [], f"Expected no violations, got {v}"

@test("tabs in parameter line — accepted as whitespace")
def _():
    text = """Do something.

Parameters:
  x\tstring\trequired\tA thing"""
    v = _validate_procedure_summary(text)
    assert v == [], f"Expected no violations, got {v}"

@test("trailing whitespace — tolerated")
def _():
    text = "Do something.   \n\nParameters:\n  x    string    required    A thing   "
    v = _validate_procedure_summary(text)
    assert v == [], f"Expected no violations, got {v}"

@test("underscore in parameter name")
def _():
    text = """Do something.

Parameters:
  my_param_2    string    required    Has underscores and digits"""
    v = _validate_procedure_summary(text)
    assert v == [], f"Expected no violations, got {v}"

@test("long docstring — many lines")
def _():
    text = """This procedure does a complex multi-step operation
that involves reading the design document, checking all constraints,
querying prior decisions, loading the test specification, and then
producing a task DAG with proper dependency ordering.

Parameters:
  design_doc    Resource    required    The design"""
    v = _validate_procedure_summary(text)
    assert v == [], f"Expected no violations, got {v}"

@test("validate_and_report returns structured result")
def _():
    r = validate_and_report("Just a simple procedure.")
    assert r['valid'] == True
    assert r['violations'] == []
    assert r['violation_count'] == 0

    r2 = validate_and_report("")
    assert r2['valid'] == False
    assert r2['violation_count'] >= 1


@pytest.mark.parametrize("fn", [fn for _, fn in _CASES], ids=[name for name, _ in _CASES])
def test_case(fn):
    fn()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
