#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for ProcedureGet signature_only truncation.

Unit tests (no graph) for _truncate_to_signature, plus integration tests
for ProcedureGet(signature_only=True) against the local container.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from neptune_memory.server import ProcedureCreate, ProcedureGet, _truncate_to_signature


# ---------------------------------------------------------------------------
# Unit tests — _truncate_to_signature (no graph needed)
# ---------------------------------------------------------------------------

@test("SIG01: Truncates at --- separator")
def _():
    body = """# My Procedure

Brief description.

Parameters:
  scope_id    Scope    required    Parent scope

Outputs:
  - Task DAG

Exit Criteria:
  - DAG created

---

## Steps

1. Load design
2. Create tasks
"""
    result = _truncate_to_signature(body)
    assert "Parameters:" in result
    assert "Exit Criteria:" in result
    assert "## Steps" not in result
    assert "Load design" not in result


@test("SIG02: Truncates at ## Steps heading")
def _():
    body = """# Procedure Title

Parameters:
  input_file    string    required    File to process

Outputs:
  - Processed output

## Steps

1. Read file
2. Process
3. Write output
"""
    result = _truncate_to_signature(body)
    assert "Parameters:" in result
    assert "Outputs:" in result
    assert "## Steps" not in result
    assert "Read file" not in result


@test("SIG03: Truncates at ## Work heading")
def _():
    body = """# Do Something

Exit Criteria:
  - Done

## Work

Step 1...
"""
    result = _truncate_to_signature(body)
    assert "Exit Criteria:" in result
    assert "## Work" not in result


@test("SIG04: Truncates at ## Activities heading")
def _():
    body = """# Phase 3b

Parameters:
  design_doc    Resource    required

## Activities

### 1. Define targets
"""
    result = _truncate_to_signature(body)
    assert "Parameters:" in result
    assert "## Activities" not in result


@test("SIG05: Truncates at ## Procedure heading")
def _():
    body = """# Coverage Gate

Exit Criteria:
  - Coverage met

## Procedure

1. Run coverage tool
"""
    result = _truncate_to_signature(body)
    assert "Exit Criteria:" in result
    assert "## Procedure" not in result


@test("SIG06: Truncates at ## Implementation heading")
def _():
    body = """# Feature

Outputs:
  - Code

## Implementation

Write the code.
"""
    result = _truncate_to_signature(body)
    assert "Outputs:" in result
    assert "## Implementation" not in result


@test("SIG07: Returns full body when no boundary marker found")
def _():
    body = """# Simple Procedure

Just do the thing. No structured sections here.
This has no separator or steps heading.
"""
    result = _truncate_to_signature(body)
    assert result == body.rstrip()  # full body, just trailing whitespace stripped


@test("SIG08: --- inside a code block is NOT a boundary (known limitation)")
def _():
    # This is a known limitation — we don't track fenced code blocks.
    # Documenting the behavior: --- in a code block WILL truncate.
    # Procedures should put --- on its own line ONLY as a separator.
    body = """# Proc

Parameters:
  x    string    required

```
---
```

## Steps

1. Do thing
"""
    result = _truncate_to_signature(body)
    # Truncates at the --- inside the code block (known limitation)
    assert "## Steps" not in result


@test("SIG09: Empty body returns empty string")
def _():
    result = _truncate_to_signature("")
    assert result == ""


@test("SIG10: --- as first line returns empty prefix")
def _():
    body = """---
## Steps
1. Do thing
"""
    result = _truncate_to_signature(body)
    assert result == ""


@test("SIG11: Multiple boundaries — truncates at first")
def _():
    body = """# Proc

Parameters:
  a    string    required

---

## Steps

1. First

---

## More Steps
"""
    result = _truncate_to_signature(body)
    assert "Parameters:" in result
    assert "## Steps" not in result
    assert "## More Steps" not in result


# ---------------------------------------------------------------------------
# Integration tests — ProcedureGet(signature_only=True) against container
# ---------------------------------------------------------------------------

@test("SIG20: ProcedureGet signature_only=True returns truncated body")
def _():
    body = """# Test Signature Proc

Brief one-liner.

Parameters:
  scope_id    Scope    required    Target scope
  name        string   required    Item name

Outputs:
  - Created item in scope

Exit Criteria:
  - Item exists and is queryable

---

## Steps

1. ScopeCreate(name=name, kind="feature")
2. Verify with GraphQuery
"""
    r = json.loads(ProcedureCreate(
        title="NM-test SIG20: signature truncation",
        body=body, format="text/markdown"))
    proc_id = r["id"]

    # Full body
    full = json.loads(ProcedureGet(procedure_id=proc_id))
    assert "## Steps" in full["body"]
    assert "ScopeCreate" in full["body"]

    # Signature only
    sig = json.loads(ProcedureGet(procedure_id=proc_id, signature_only=True))
    assert "Parameters:" in sig["body"]
    assert "Exit Criteria:" in sig["body"]
    assert "## Steps" not in sig["body"]
    assert "ScopeCreate" not in sig["body"]


@test("SIG21: signature_only=True with no boundary returns full body")
def _():
    body = "Just a simple one-liner procedure with no structure."
    r = json.loads(ProcedureCreate(
        title="NM-test SIG21: no boundary",
        body=body, format="text/markdown"))
    proc_id = r["id"]

    sig = json.loads(ProcedureGet(procedure_id=proc_id, signature_only=True))
    assert sig["body"] == body


@test("SIG22: signature_only with include_body=False — signature_only ignored")
def _():
    body = """# Proc

Parameters:
  x    string    required

---

## Steps
1. Do thing
"""
    r = json.loads(ProcedureCreate(
        title="NM-test SIG22: include_body false",
        body=body, format="text/markdown"))
    proc_id = r["id"]

    # include_body=False should not return body at all, regardless of signature_only
    result = json.loads(ProcedureGet(procedure_id=proc_id, include_body=False, signature_only=True))
    assert "body" not in result


# ---------------------------------------------------------------------------
if __name__ == "__main__":
    print(f"\n{'='*60}")
    print(f"  Results: {_counts['pass']} passed, {_counts['fail']} failed")
    print(f"{'='*60}")
