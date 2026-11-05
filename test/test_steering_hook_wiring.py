#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Static regression tests for userPromptSubmit hook wiring.

These tests parse the hook source file and verify structural properties
that MUST hold for the self-steering feature to work. They require no
graph, no container, no network — just the source file on disk.

This is THE regression test that would have caught the silent loss of
steering when the hook was deployed but never committed, then overwritten
by bin/setup from a commit that lacked the wiring.
"""
import ast
import os
import sys

import pytest

SELF_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SELF_DIR)
SUBMIT_HOOK = os.path.join(PROJECT_DIR, "hooks", "userPromptSubmit")


@pytest.fixture
def hook_source():
    with open(SUBMIT_HOOK) as f:
        return f.read()


class TestSteeringHookWiring:
    """Regression tests: verify the hook calls match_steering."""

    def test_imports_match_steering(self, hook_source):
        """CRITICAL: If match_steering is not imported, 26 steering rules
        in the production graph are silently inert across the entire fleet."""
        assert "from neptune_memory.steering import match_steering" in hook_source

    def test_calls_match_steering_with_state(self, hook_source):
        """Hook must call match_steering with the shared state dict, stats, and agent_ctx."""
        assert "match_steering(prompt, scope_id, state" in hook_source
        assert "stats=" in hook_source
        assert "agent_ctx=" in hook_source

    def test_has_load_state(self, hook_source):
        assert "def _load_state" in hook_source

    def test_has_save_state(self, hook_source):
        assert "def _save_state" in hook_source

    def test_calls_save_state(self, hook_source):
        """State must be persisted at the end of the hook, onto what the file
        holds then: _save_state is called inside prompt_file.locked(...)."""
        def is_lock(item):
            return ast.unparse(item.context_expr).startswith("prompt_file.locked(")

        saves = [w for w in ast.walk(ast.parse(hook_source))
                 if isinstance(w, ast.With) and any(is_lock(i) for i in w.items)
                 and any(isinstance(n, ast.Call) and ast.unparse(n.func) == "_save_state"
                         for n in ast.walk(w))]
        assert saves, "_save_state is not called inside prompt_file.locked(...)"

    def test_increments_turn(self, hook_source):
        """Turn counter must increment on each hook invocation."""
        assert 'state["turn"]' in hook_source and "+ 1" in hook_source

    def test_has_constraint_dedup(self, hook_source):
        """Constraint injection must use turn-based dedup with hash punch-through."""
        assert "COOLDOWN_TURNS" in hook_source
        assert "constraints_hash" in hook_source
        assert "constraints_turn" in hook_source

    def test_has_telemetry(self, hook_source):
        """Steering telemetry must be present — no way to know if the feature works otherwise."""
        assert "_log_steering" in hook_source or "steering-audit" in hook_source

    def test_valid_python(self, hook_source):
        """Hook must be valid Python."""
        ast.parse(hook_source)

    def test_steering_before_constraints(self, hook_source):
        """Steering must fire before constraints (state dict flows through both)."""
        steering_pos = hook_source.find("match_steering(")
        constraint_pos = hook_source.find("MEMORY_CONSTRAINT")
        assert steering_pos > 0, "match_steering not found in hook"
        assert constraint_pos > 0, "MEMORY_CONSTRAINT not found in hook"
        assert steering_pos < constraint_pos
