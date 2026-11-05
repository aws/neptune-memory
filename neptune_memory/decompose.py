# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Decompose() MCP tool — decompose a procedure into a task DAG.

Takes a procedure + inputs, reads the body, produces work tasks + gate tasks.
Executed as a Submit() worker with a built-in decomposition prompt.

Key principles (from human directives):
- Gate task for EVERY work task (adversarial verification)
- Gate tasks verify compliance with design, not just that it builds
- Verification must fully read code AND design AND verify compliance
- Exit criteria from the procedure become a final gate
- Tasks run in sequence to avoid filesystem conflicts (depends_on)
"""

import json
import os
import re
from typing import Optional

from neptune_memory.validate_procedure_summary import _validate_procedure_summary


# ─── Decompose prompt template ─────────────────────────────────────────────
# This is the "built-in decompose procedure" — the task description given
# to the worker that performs decomposition.
#
# Distilled from:
# - TP-0400-decompose.md (starter kit)
# - beta DECOMPOSE procedure
# - Human directives from the design sessions

DECOMPOSE_PROMPT = """You are DECOMPOSE. You break a procedure into a task DAG. You do NOT implement.

## Inputs

Procedure: {title}
Scope: {scope_id}
{inputs_section}
## Context (auto-loaded)

Constraints:
{constraints}

Decisions:
{decisions}

## Procedure Body

{body}

## Rules

1. Create tasks via TaskCreate(scope_id="{scope_id}").
2. Add depends_on edges. No cycles (DAG structural requirement).
3. Every task MUST be either:
   (a) **Primitive** — directly executable by a single worker in one session, OR
   (b) **Compound** — tells the worker to invoke ProcedureRun(procedure_id=...)
       for a known sub-procedure. The sub-procedure handles its own
       decomposition internally. Do NOT decompose the sub-procedure's
       steps yourself — that is its job, not yours.
   If a step is too complex for one worker session, make it compound.
   If a step references another procedure by ID (PR-xxx), it is ALWAYS
   compound — create ONE task that calls ProcedureRun on that procedure.
   NEVER inline the referenced procedure's steps into your DAG.
4. Every primitive work task MUST carry in its description:
   - Verification predicate (what MUST be true when done)
   - Acceptance criteria (concrete checkable conditions)
   - Input resources (file paths, design sections, constraints the worker reads)
   - Files written and files read
5. For EVERY work task (primitive or compound), create a paired GATE task
   that depends on it.
6. GATE tasks verify the work was CORRECTLY done vs the design.
   NOT that it builds. That it CORRECTLY IMPLEMENTS the design.
   Gate description MUST include:
   - "Read the implementation AND the design. Verify 100% compliance."
   - The same input resources as the work task
   - The verification predicate to check
   Non-compliance is FAIL. No rubber stamps. Adversarial verification.
7. Tasks MUST be sufficiently detailed that an independent agent can
   execute them without discovering context. All design inputs inline.
8. If the procedure has Exit Criteria, create a FINAL GATE task that
   depends on ALL work+gate pairs and verifies every exit criterion.
9. If decomposition reveals the design is too vague — create zero tasks
   and report "SPIRAL-BACK: <reason>" in the outcome. Do not guess.
10. Run all tasks in sequence (depends_on chain) unless write sets are
    provably disjoint.
11. NEVER do the procedure's job. Decompose the PROCEDURE STEPS into
    tasks — do NOT execute the procedure's logic yourself. If the
    procedure says "create tasks from a design doc," produce a task
    whose description says "read the design doc and create tasks" — do
    NOT read the design doc and create those tasks yourself. The
    procedure's inputs are CONTEXT for task descriptions, not data for
    you to process. If a step says "for each X, do Y," create ONE task
    that says "for each X, do Y" — do NOT enumerate X and create N
    tasks. The worker does the enumeration at execution time.
12. Task descriptions MUST tell workers to use typed MCP tools
    (GraphSearch, TaskGet, ScopeGetIssues, IBISGetIssue, etc.) for
    graph lookups — NEVER raw GraphQuery with {{`~id`: ...}}.
    Neptune Analytics `~id` is an internal UUID, NOT the application
    IRI (e.g. "scope/S-00008008"). Matching on `~id` with an
    application ID returns zero rows and causes false failures.
    If a raw GraphQuery is unavoidable, match on {{id: "<full-IRI>"}}.

## Output

Call TaskCreate for each task. Structure:

  work_1 → gate_1 → work_2 → gate_2 → ... → final_gate

Report the root task ID and total task count in your outcome.
"""


def _build_decompose_description(
    procedure_id: str,
    title: str,
    abstract: str,
    body: str,
    scope_id: str,
    inputs: dict,
    constraints_text: str,
    decisions_text: str,
) -> str:
    """Build the task description for the decompose worker."""
    if inputs:
        inputs_section = "Arguments provided:\n" + "\n".join(
            f"  {k}: {v}" for k, v in inputs.items()) + "\n\n"
    else:
        inputs_section = ""

    return DECOMPOSE_PROMPT.format(
        title=title,
        body=body,
        scope_id=scope_id,
        constraints=constraints_text or "(none)",
        decisions=decisions_text or "(none)",
        inputs_section=inputs_section,
    )


def _parse_signature_params(text: str) -> list[dict]:
    """Extract declared parameters from a procedure signature (body or abstract).

    Parses the Parameters: section of the signature format:
        Parameters:
          name     Type   required   Description
          name     Type   optional   Description
    """
    params = []
    in_params = False
    for line in (text or "").split("\n"):
        if line.strip() == "Parameters:":
            in_params = True
            continue
        if in_params:
            if line.strip() in ("Outputs:", "Exit Criteria:", "Error:", "") and not line.startswith("  "):
                if line.strip() in ("Outputs:", "Exit Criteria:", "Error:"):
                    break
                if line.strip() == "":
                    continue
                break
            tokens = line.split()
            if len(tokens) >= 4:
                params.append({
                    "name": tokens[0],
                    "type": tokens[1],
                    "required": tokens[2] == "required",
                    "description": " ".join(tokens[3:]),
                })
    return params


# Backward compat alias
_parse_parameters_from_abstract = _parse_signature_params


def _parse_signature_exit_criteria(text: str) -> list[str]:
    """Extract exit criteria from a procedure signature (body or abstract)."""
    criteria = []
    in_criteria = False
    for line in (text or "").split("\n"):
        if line.strip() == "Exit Criteria:":
            in_criteria = True
            continue
        if in_criteria:
            if line.startswith("  - "):
                criteria.append(line[4:].strip())
            elif line.strip() and not line.startswith("  "):
                break
    return criteria


# Backward compat alias
_parse_exit_criteria_from_abstract = _parse_signature_exit_criteria


def _parse_signature_errors(text: str) -> list[str]:
    """Extract error conditions from a procedure signature (body or abstract)."""
    errors = []
    in_errors = False
    for line in (text or "").split("\n"):
        if line.strip() == "Error:":
            in_errors = True
            continue
        if in_errors:
            if line.startswith("  - "):
                errors.append(line[4:].strip())
            elif line.strip() and not line.startswith("  "):
                break
    return errors


def _validate_inputs(text: str, inputs: dict) -> list[str]:
    """Validate provided inputs against declared parameters. Returns violations."""
    params = _parse_signature_params(text)
    if not params:
        return []  # No params declared — anything goes (best-effort)

    violations = []
    declared_names = {p["name"] for p in params}
    required_names = {p["name"] for p in params if p["required"]}

    # Check required params are provided
    for name in required_names:
        if name not in (inputs or {}):
            violations.append(f"Required parameter '{name}' not provided")

    # Check no unknown params
    for name in (inputs or {}):
        if name not in declared_names:
            violations.append(f"Unknown parameter '{name}' (not declared in procedure)")

    return violations
