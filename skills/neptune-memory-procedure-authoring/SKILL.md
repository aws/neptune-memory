# Procedure Authoring

Sources: `features/procedure-authoring-guide.md`, summary format.

## Rules

- Every procedure is self-contained and independently invocable. The graph
  body stands alone: no pointers to local files or drafts. Compose by
  procedure ID.
- Summary follows the procedure-summary spec: docstring, `Parameters:`, `Outputs:`,
  `Exit Criteria:`. Every procedure has its own exit criteria.
- Terse and imperative. Steps are exact commands or checks. Rationale goes
  in the design doc. A long body signals a problem: the procedure is not
  terse and imperative, or its encapsulation boundaries are wrong.
- Gates are predicates on actual state, never on upstream task status.
- A step that cannot be followed as written, or that changes anything it
  did not declare: BLOCK.

## Revising

1. Change the design doc.
2. Review it with `--parent` = prior version.
3. Update the procedure to match.
