# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for Decompose() MCP tool.

Tests input validation, prompt construction, abstract parsing,
and tool wiring (task creation + submission). Does NOT test LLM
output quality — that requires live execution.
"""

import sys, os, json

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from neptune_memory.decompose import (
    _build_decompose_description,
    _parse_parameters_from_abstract,
    _parse_exit_criteria_from_abstract,
    _validate_inputs,
)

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


# ─── Parameter parsing ───────────────────────────────────────────────────

print("Parameter parsing:")

@test("parse parameters from conforming abstract")
def _():
    abstract = """Break design into task DAG.

Parameters:
  design_doc    Resource    required    Design document
  test_spec     Resource    required    Test specification
  mode          string      optional    Execution mode

Outputs:
  - Task DAG"""
    params = _parse_parameters_from_abstract(abstract)
    assert len(params) == 3
    assert params[0] == {"name": "design_doc", "type": "Resource", "required": True, "description": "Design document"}
    assert params[1] == {"name": "test_spec", "type": "Resource", "required": True, "description": "Test specification"}
    assert params[2] == {"name": "mode", "type": "string", "required": False, "description": "Execution mode"}

@test("parse parameters — no Parameters section")
def _():
    abstract = "Just do the thing.\n\nOutputs:\n  - A result"
    params = _parse_parameters_from_abstract(abstract)
    assert params == []

@test("parse parameters — empty abstract")
def _():
    params = _parse_parameters_from_abstract("")
    assert params == []
    params = _parse_parameters_from_abstract(None)
    assert params == []

@test("parse parameters — multi-word description")
def _():
    abstract = """Do something.

Parameters:
  branch_name    string    required    The git branch to rebase onto mainline safely"""
    params = _parse_parameters_from_abstract(abstract)
    assert len(params) == 1
    assert params[0]["description"] == "The git branch to rebase onto mainline safely"


# ─── Exit criteria parsing ───────────────────────────────────────────────

print("\nExit criteria parsing:")

@test("parse exit criteria from conforming abstract")
def _():
    abstract = """Do the thing.

Exit Criteria:
  - All tests pass
  - No cycles in DAG
  - Human approved"""
    criteria = _parse_exit_criteria_from_abstract(abstract)
    assert criteria == ["All tests pass", "No cycles in DAG", "Human approved"]

@test("parse exit criteria — no section")
def _():
    criteria = _parse_exit_criteria_from_abstract("Just do it.")
    assert criteria == []

@test("parse exit criteria — empty")
def _():
    criteria = _parse_exit_criteria_from_abstract("")
    assert criteria == []
    criteria = _parse_exit_criteria_from_abstract(None)
    assert criteria == []


# ─── Input validation ────────────────────────────────────────────────────

print("\nInput validation:")

@test("all required params provided — no violations")
def _():
    abstract = """Do it.

Parameters:
  design_doc    Resource    required    Design
  test_spec     Resource    required    Spec"""
    violations = _validate_inputs(abstract, {"design_doc": "R-abc", "test_spec": "R-def"})
    assert violations == []

@test("missing required param — violation")
def _():
    abstract = """Do it.

Parameters:
  design_doc    Resource    required    Design
  test_spec     Resource    required    Spec"""
    violations = _validate_inputs(abstract, {"design_doc": "R-abc"})
    assert len(violations) == 1
    assert "test_spec" in violations[0]
    assert "not provided" in violations[0].lower()

@test("unknown param — violation")
def _():
    abstract = """Do it.

Parameters:
  design_doc    Resource    required    Design"""
    violations = _validate_inputs(abstract, {"design_doc": "R-abc", "bogus": "X"})
    assert len(violations) == 1
    assert "bogus" in violations[0]
    assert "not declared" in violations[0].lower()

@test("optional param omitted — no violation")
def _():
    abstract = """Do it.

Parameters:
  design_doc    Resource    required    Design
  mode          string      optional    Mode"""
    violations = _validate_inputs(abstract, {"design_doc": "R-abc"})
    assert violations == []

@test("no Parameters section — no validation (best-effort)")
def _():
    abstract = "Just do it."
    violations = _validate_inputs(abstract, {"anything": "goes"})
    assert violations == []

@test("empty inputs dict with required params — violations")
def _():
    abstract = """Do it.

Parameters:
  x    string    required    A thing
  y    string    required    Another"""
    violations = _validate_inputs(abstract, {})
    assert len(violations) == 2

@test("None inputs with required params — violations")
def _():
    abstract = """Do it.

Parameters:
  x    string    required    A thing"""
    violations = _validate_inputs(abstract, None)
    assert len(violations) == 1


# ─── Prompt construction ─────────────────────────────────────────────────

print("\nPrompt construction:")

@test("prompt contains procedure title")
def _():
    desc = _build_decompose_description(
        procedure_id="PR-test",
        title="DECOMPOSE: Test Procedure",
        abstract="Test.",
        body="## Work\n### 1. Do the thing",
        scope_id="S-abc",
        inputs={"design_doc": "R-xyz"},
        constraints_text="- CN-001: no stubs",
        decisions_text="- Q: use real? A: yes",
    )
    assert "DECOMPOSE: Test Procedure" in desc

@test("prompt contains procedure body")
def _():
    desc = _build_decompose_description(
        procedure_id="PR-test",
        title="Test",
        abstract="Test.",
        body="## Work\n### 1. Create the widget\n### 2. Test the widget",
        scope_id="S-abc",
        inputs={},
        constraints_text="",
        decisions_text="",
    )
    assert "Create the widget" in desc
    assert "Test the widget" in desc

@test("prompt contains scope_id")
def _():
    desc = _build_decompose_description(
        procedure_id="PR-test",
        title="Test",
        abstract="Test.",
        body="body",
        scope_id="S-myscope",
        inputs={},
        constraints_text="",
        decisions_text="",
    )
    assert "S-myscope" in desc
    # scope_id should appear in TaskCreate instruction
    assert 'scope_id="S-myscope"' in desc

@test("prompt contains constraints")
def _():
    desc = _build_decompose_description(
        procedure_id="PR-test",
        title="Test",
        abstract="Test.",
        body="body",
        scope_id="S-abc",
        inputs={},
        constraints_text="- CN-001: All code must have tests\n- CN-002: No mocks",
        decisions_text="",
    )
    assert "CN-001" in desc
    assert "CN-002" in desc

@test("prompt contains decisions")
def _():
    desc = _build_decompose_description(
        procedure_id="PR-test",
        title="Test",
        abstract="Test.",
        body="body",
        scope_id="S-abc",
        inputs={},
        constraints_text="",
        decisions_text="- Q: Use JWT? A: Yes, with rotation",
    )
    assert "Use JWT" in desc

@test("prompt contains inputs when provided")
def _():
    desc = _build_decompose_description(
        procedure_id="PR-test",
        title="Test",
        abstract="Test.",
        body="body",
        scope_id="S-abc",
        inputs={"design_doc": "R-xyz789", "test_spec": "R-abc123"},
        constraints_text="",
        decisions_text="",
    )
    assert "design_doc: R-xyz789" in desc
    assert "test_spec: R-abc123" in desc

@test("prompt has no inputs section when none provided")
def _():
    desc = _build_decompose_description(
        procedure_id="PR-test",
        title="Test",
        abstract="Test.",
        body="body",
        scope_id="S-abc",
        inputs={},
        constraints_text="",
        decisions_text="",
    )
    assert "Arguments provided" not in desc

@test("prompt contains all 11 rules")
def _():
    desc = _build_decompose_description(
        procedure_id="PR-test",
        title="Test",
        abstract="Test.",
        body="body",
        scope_id="S-abc",
        inputs={},
        constraints_text="",
        decisions_text="",
    )
    # Check key rule phrases are present
    assert "GATE task" in desc
    assert "depends on it" in desc or "depends_on" in desc
    assert "CORRECTLY" in desc
    assert "Non-compliance is FAIL" in desc
    assert "SPIRAL-BACK" in desc
    assert "verification predicate" in desc.lower()
    assert "acceptance criteria" in desc.lower()
    # Rule 11: ~id prohibition
    assert "NEVER" in desc and "~id" in desc

@test("prompt contains (none) for empty constraints/decisions")
def _():
    desc = _build_decompose_description(
        procedure_id="PR-test",
        title="Test",
        abstract="Test.",
        body="body",
        scope_id="S-abc",
        inputs={},
        constraints_text="",
        decisions_text="",
    )
    assert "(none)" in desc

@test("prompt prohibits ~id and mandates typed MCP tools for graph lookup")
def _():
    desc = _build_decompose_description(
        procedure_id="PR-test",
        title="Test",
        abstract="Test.",
        body="body",
        scope_id="S-abc",
        inputs={},
        constraints_text="",
        decisions_text="",
    )
    # Must warn against ~id
    assert "~id" in desc, "prompt must mention ~id to prohibit it"
    assert "internal UUID" in desc, "prompt must explain ~id is an internal UUID"
    # Must recommend typed MCP tools
    assert "typed MCP tools" in desc.lower() or "GraphSearch" in desc, \
        "prompt must recommend typed MCP tools or GraphSearch"
    # Must explain the correct pattern
    assert '{id: "' in desc, \
        "prompt must show the correct {id:} match pattern"

@test("server.py contains no ~id matching on application IRIs")
def _():
    """Regression: server.py:840 and :3473 used {`~id`: $param} where
    $param was an application IRI (scope/S-xxx). ~id is Neptune's
    internal UUID — these patterns silently match zero rows."""
    import pathlib
    server_py = pathlib.Path(__file__).parent.parent / "neptune_memory" / "server.py"
    text = server_py.read_text()
    # ~id should not appear in server.py at all — it belongs only in
    # graph.py (destructive-mutation guard) and web.py (COALESCE fallback).
    # Note: this checks backtick-quoted `~id` (the openCypher form).
    # If adding comments about ~id to server.py, use plain text without backticks.
    assert "`~id`" not in text, \
        "server.py must not use `~id` — use {id: $param} for application IRI matching"


@pytest.mark.parametrize("fn", [fn for _, fn in _CASES], ids=[name for name, _ in _CASES])
def test_case(fn):
    fn()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
