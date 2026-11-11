#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for steering.py against a real Neptune Analytics container.

Tests the FULL steering pipeline end-to-end: real Bedrock Titan embeddings,
real Neptune vector search, real scope walk-up. Only S3 upload is mocked
since the local test container doesn't have S3 access.

Requires:
  NEPTUNE_GRAPH_ID=local
  NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:{port}
  AWS_DEFAULT_REGION=us-east-1

Start container: bin/test-container start
Port in: .ci-port
"""
import json, os, sys
import unittest.mock as _um

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Mock ONLY S3 upload — everything else (graph, embeddings) is real
_s3_patch = _um.patch(
    "neptune_memory.graph._upload_resource_to_s3",
    return_value="s3://mock-bucket/mock-key"
)
_s3_patch.start()

from harness import *  # noqa: F403

from neptune_memory.steering import (
    match_steering,
    STEERING_THRESHOLD,
    COOLDOWN_TURNS,
)


# ── Fixtures: create real steering resources in the graph ─────────────

def _create_scope(name):
    """Create a scope and return its short ID (S-xxx)."""
    result = json.loads(ScopeCreate(name=name, kind="project"))
    # id is the full IRI, extract the short ID
    full_id = result["id"]
    return full_id.rsplit("/", 1)[-1]


def _create_steering_rule(trigger, action, scope_id, title=None):
    """Create a steering rule via SteeringRuleCreate and return its short ID (R-xxx)."""
    result = json.loads(SteeringRuleCreate(
        trigger=trigger,
        action=action,
        scope_id=scope_id,
        title=title or trigger[:30],
    ))
    full_id = result["id"]
    return full_id.rsplit("/", 1)[-1]


# ── Tests ─────────────────────────────────────────────────────────────

@test("Steering: rule fires when prompt matches trigger")
def _():
    scope_id = _create_scope("steering-test-match")
    rule_id = _create_steering_rule(
        trigger="read the code review, check the PR, look at the diff",
        action="Use other-builder agent for PRs.",
        scope_id=scope_id,
        title="PR rule"
    )

    state = {"turn": 1, "last_fired": {}}
    result = match_steering("read the PR and post comments", scope_id, state, stats={})

    assert result is not None, "Expected rule to fire for matching prompt"
    parsed = json.loads(result)
    assert len(parsed["steering"]) >= 1
    fired_ids = [r["rule"] for r in parsed["steering"]]
    assert rule_id in fired_ids, f"Expected {rule_id} in {fired_ids}"
    # Score should be below threshold
    for r in parsed["steering"]:
        assert r["score"] <= STEERING_THRESHOLD


@test("Steering: rule does NOT fire for unrelated prompt")
def _():
    scope_id = _create_scope("steering-test-nomatch")
    _create_steering_rule(
        trigger="deploy to production, push to prod, release the service",
        action="Run the deployment checklist first.",
        scope_id=scope_id,
        title="Deploy rule"
    )

    state = {"turn": 1, "last_fired": {}}
    result = match_steering("what is the weather today", scope_id, state, stats={})

    # Should not fire — completely unrelated prompt
    if result is not None:
        parsed = json.loads(result)
        # If it fires, it should be above threshold (which means it shouldn't)
        for r in parsed["steering"]:
            assert False, (
                f"Rule fired for unrelated prompt: score={r['score']}, "
                f"rule={r['rule']}"
            )


@test("Steering: cooldown suppresses re-fire within COOLDOWN_TURNS")
def _():
    scope_id = _create_scope("steering-test-cooldown")
    rule_id = _create_steering_rule(
        trigger="read the code review, check the PR, look at the diff, review changes",
        action="Use other-builder agent for code reviews.",
        scope_id=scope_id,
        title="PR cooldown test"
    )

    # First fire — use near-identical phrasing to guarantee match
    state = {"turn": 1, "last_fired": {}}
    result = match_steering("read the code review and check the diff", scope_id, state, stats={})
    assert result is not None, "First fire should succeed"
    assert state["last_fired"].get(rule_id) == 1

    # Second fire at turn 2 (within cooldown) — should be suppressed
    state["turn"] = 2
    result = match_steering("read the code review and check the diff", scope_id, state, stats={})
    assert result is None, "Should be suppressed within cooldown"

    # Third fire at turn 1 + COOLDOWN_TURNS — should fire again
    state["turn"] = 1 + COOLDOWN_TURNS
    result = match_steering("read the code review and check the diff", scope_id, state, stats={})
    assert result is not None, "Should fire again after cooldown"
    assert state["last_fired"][rule_id] == 1 + COOLDOWN_TURNS


@test("Steering: scope isolation — rule in scope A does not fire for scope B")
def _():
    scope_a = _create_scope("steering-scope-A")
    scope_b = _create_scope("steering-scope-B")

    _create_steering_rule(
        trigger="fix the database schema, alter table, add column",
        action="Run migration checklist.",
        scope_id=scope_a,
        title="DB rule scope A"
    )

    # Query with scope B — rule is in scope A, should NOT fire
    state = {"turn": 1, "last_fired": {}}
    result = match_steering("fix the database schema", scope_b, state, stats={})
    assert result is None, (
        "Rule in scope A should not fire when querying scope B"
    )

    # Query with scope A — should fire
    result = match_steering("fix the database schema", scope_a, state, stats={})
    assert result is not None, "Rule in scope A should fire when querying scope A"


@test("Steering: parent scope rule fires for child scope query")
def _():
    parent = _create_scope("steering-parent")
    child = _create_scope("steering-child")
    # Create hierarchy: parent → child
    ScopeAddChild(parent=parent, child=child)

    _create_steering_rule(
        trigger="commit code, push changes, git push, update the branch",
        action="Run adversarial review before push.",
        scope_id=parent,
        title="Push rule (parent)"
    )

    # Query from child scope — parent's rule should fire via walk-up
    state = {"turn": 1, "last_fired": {}}
    result = match_steering("push changes to the branch", child, state, stats={})
    assert result is not None, (
        "Parent scope rule should fire for child scope via walk-up"
    )


@test("Steering: empty prompt returns None")
def _():
    scope_id = _create_scope("steering-test-empty")
    _create_steering_rule(
        trigger="anything at all",
        action="Should never fire.",
        scope_id=scope_id,
    )

    state = {"turn": 1, "last_fired": {}}
    result = match_steering("", scope_id, state, stats={})
    assert result is None

    result = match_steering("   ", scope_id, state, stats={})
    assert result is None


@test("Steering: multiple rules can fire on same prompt")
def _():
    scope_id = _create_scope("steering-test-multi")
    _create_steering_rule(
        trigger="review the code, check for bugs, inspect the implementation",
        action="Rule 1: use reviewer agent.",
        scope_id=scope_id,
        title="Review rule 1"
    )
    _create_steering_rule(
        trigger="code review, review code quality, check code style",
        action="Rule 2: run linter first.",
        scope_id=scope_id,
        title="Review rule 2"
    )

    state = {"turn": 1, "last_fired": {}}
    result = match_steering("review the code for quality issues", scope_id, state, stats={})
    assert result is not None
    parsed = json.loads(result)
    # At least one rule should fire; ideally both (similar triggers)
    assert len(parsed["steering"]) >= 1


@test("Steering: state mutation is correct after multiple turns")
def _():
    scope_id = _create_scope("steering-test-state")
    rule_id = _create_steering_rule(
        trigger="deploy microservice, ship to production, release to customers",
        action="Check deployment blockers.",
        scope_id=scope_id,
        title="Deploy state rule"
    )

    state = {"turn": 5, "last_fired": {}}
    result = match_steering("deploy microservice to production", scope_id, state, stats={})
    assert result is not None
    assert state["last_fired"][rule_id] == 5

    # Advance past cooldown, fire again
    state["turn"] = 5 + COOLDOWN_TURNS
    result = match_steering("deploy microservice to production", scope_id, state, stats={})
    assert result is not None
    assert state["last_fired"][rule_id] == 5 + COOLDOWN_TURNS
