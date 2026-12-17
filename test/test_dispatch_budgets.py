# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Parked dispatch readiness budgets fit inside the caller's kill.

tmux-dispatch-task waits for the prompt (its own budget) and then, for V3,
for the neptune-memory MCP connect (a separate budget).
live_dispatch kills the script at _PARKED_DISPATCH_TIMEOUT_S, so the two
budgets together, plus launch and rollback time, must end before that kill.
Reads the shipped script and module; no graph, no tmux.
"""
import pathlib
import re

import pytest  # noqa: F401  (run-shard runs a file under pytest only if it imports pytest)

from neptune_memory import live_dispatch

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = (REPO / "bin" / "tmux" / "tmux-dispatch-task").read_text()

# Seconds left for staging, launch, the capture and the rollback after both waits.
MARGIN_S = 20


def _default(name):
    m = re.search(rf"^\s*{name}=(\d+)\s*$", SCRIPT, re.M)
    assert m, f"{name} default not found in tmux-dispatch-task"
    return int(m.group(1))


def test_budgets_are_separate():
    prompt, mcp = _default("_PROMPT_BUDGET"), _default("_MCP_BUDGET")
    assert prompt > 0 and mcp > 0
    # Both waits are wall-clock bounds (each poll can take more than its
    # sleep), and the MCP wait is timed from its own start.
    assert '$((SECONDS - _PROMPT_T0)) -lt "$_PROMPT_BUDGET"' in SCRIPT
    assert '$((SECONDS - _MCP_T0)) -lt "$_MCP_BUDGET"' in SCRIPT
    assert 'seq 1 "$_PROMPT_BUDGET"' not in SCRIPT


def test_prompt_clock_starts_before_the_home_trust_answer():
    t0 = SCRIPT.index("_PROMPT_T0=$SECONDS")
    answer = SCRIPT.index('answer_home_trust_dialog "$STAGING_PANE_ID"')
    assert t0 < answer
    assert SCRIPT.count("_PROMPT_T0=$SECONDS") == 1
    mcp_t0 = SCRIPT.index("_MCP_T0=$SECONDS")
    assert t0 < mcp_t0


def test_budgets_end_before_the_caller_kill():
    total = _default("_PROMPT_BUDGET") + _default("_MCP_BUDGET")
    assert total + MARGIN_S <= live_dispatch._PARKED_DISPATCH_TIMEOUT_S, (
        f"prompt+MCP budgets {total}s + {MARGIN_S}s margin exceed the "
        f"{live_dispatch._PARKED_DISPATCH_TIMEOUT_S}s parked dispatch kill")
