#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A retry must resume an earlier attempt's work, not redo it.

worker-loop retries a task up to MAX_ATTEMPTS times, and since f-BUG-3 it also
retries a worker that crashed mid-work on a transient backend error. The retry
prompt only said the task was "NOT complete", so a worker that had already
created graph nodes, made commits, or posted a CR revision or a Slack message
did all of it again: none of the create tools dedupe. The retry prompt now
tells the worker to look for what an earlier attempt left before writing
anything, and says when the previous attempt crashed partway.

The real _build_prompt is extracted by name from bin/worker-loop (it imports
the graph at module level, so it is not imported whole), the same way as
test_worker_transient_crash_retry.py.
"""
import ast
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
WORKER_LOOP = REPO / "bin" / "worker-loop"

_NAMES = ("MAX_ATTEMPTS", "_RETRY_RESUME_BLOCK", "_build_prompt")


def _extract(path: Path, names) -> str:
    src = path.read_text()
    tree = ast.parse(src)
    keep = []
    for n in tree.body:
        if isinstance(n, ast.FunctionDef) and n.name in names:
            keep.append(n)
        elif isinstance(n, ast.Assign) and any(
                getattr(t, "id", "") in names for t in n.targets):
            keep.append(n)
    found = {getattr(n, "name", None) or n.targets[0].id for n in keep}
    assert found == set(names), f"missing from {path.name}: {set(names) - found}"
    return "\n\n".join(ast.get_source_segment(src, n) for n in keep)


@pytest.fixture(scope="module")
def build_prompt():
    ns = {}
    exec(compile(_extract(WORKER_LOOP, _NAMES), str(WORKER_LOOP), "exec"), ns)
    return ns["_build_prompt"]


# Each kind of side effect the review named must be covered by the instruction.
_SIDE_EFFECTS = ("Graph", "git", "CR", "Slack")


class TestTheRetryPromptResumes:

    @pytest.mark.parametrize("after_crash", [False, True])
    def test_a_retry_says_to_check_for_earlier_writes(self, build_prompt,
                                                      after_crash):
        p = build_prompt("T-1", 2, after_crash=after_crash)
        assert "RESUME, DO NOT REDO" in p
        assert "Before creating or posting ANYTHING" in p

    @pytest.mark.parametrize("effect", _SIDE_EFFECTS)
    def test_every_kind_of_side_effect_is_named(self, build_prompt, effect):
        assert effect in build_prompt("T-1", 2, after_crash=True)

    def test_the_resume_check_comes_before_the_work_instructions(self,
                                                                 build_prompt):
        p = build_prompt("T-1", 2, after_crash=True)
        assert p.index("RESUME, DO NOT REDO") < p.index("Complete the work")

    def test_a_crash_retry_says_the_attempt_died_partway(self, build_prompt):
        p = build_prompt("T-1", 2, after_crash=True)
        assert "crashed partway" in p
        assert "exited without placing it in a terminal state" not in p

    def test_a_clean_exit_retry_keeps_its_wording(self, build_prompt):
        p = build_prompt("T-1", 2, after_crash=False)
        assert "exited without placing it in a terminal state" in p
        assert "crashed partway" not in p

    def test_the_first_attempt_has_no_resume_block(self, build_prompt):
        assert "RESUME, DO NOT REDO" not in build_prompt("T-1", 1)

    def test_the_default_is_the_clean_exit_wording(self, build_prompt):
        # Existing two-argument callers keep their behaviour.
        assert "crashed partway" not in build_prompt("T-1", 2)


class TestTheCrashFlagReachesThePrompt:
    """The transient-crash branch must set the flag before it `continue`s, and
    the next attempt must pass it to _build_prompt and then clear it."""

    @pytest.fixture(scope="class")
    def src(self):
        return WORKER_LOOP.read_text()

    def test_the_transient_retry_sets_the_flag_before_continuing(self, src):
        branch = src[src.index('_log_metric("attempt_crash_transient"'):]
        # The bare statement, not the word "continues" in its comment.
        end = re.search(r"^\s+continue\s*$", branch, re.M).end()
        assert "_prev_attempt_crashed = True" in branch[:end]

    def test_the_prompt_receives_the_flag_and_it_is_cleared(self, src):
        call = src.index("prompt = _build_prompt(task_id, attempt,")
        window = src[call:call + 200]
        assert "after_crash=_prev_attempt_crashed" in window
        assert "_prev_attempt_crashed = False" in window

    def test_the_flag_is_initialised_before_the_loop(self, src):
        assert (src.index("_prev_attempt_crashed = False")
                < src.index("for attempt in range(1, MAX_ATTEMPTS + 1):"))
