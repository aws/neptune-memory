# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for TaskAwait exponential backoff."""
import pytest

# Import the constant directly
from neptune_memory.server import _AWAIT_BACKOFF


class TestAwaitBackoff:
    """Verify the backoff schedule properties."""

    def test_schedule_starts_at_2s(self):
        assert _AWAIT_BACKOFF[0] == 2

    def test_schedule_caps_at_60s(self):
        assert _AWAIT_BACKOFF[-1] == 60

    def test_schedule_is_monotonically_non_decreasing(self):
        for i in range(1, len(_AWAIT_BACKOFF)):
            assert _AWAIT_BACKOFF[i] >= _AWAIT_BACKOFF[i - 1], \
                f"Backoff decreased at step {i}: {_AWAIT_BACKOFF[i-1]} -> {_AWAIT_BACKOFF[i]}"

    def test_schedule_has_at_least_5_steps(self):
        """Enough steps to ramp before capping."""
        assert len(_AWAIT_BACKOFF) >= 5

    def test_total_backoff_before_cap_is_reasonable(self):
        """Total time to reach 60s cap should be under 3 minutes."""
        total = sum(_AWAIT_BACKOFF[:-1])  # exclude the final cap value
        assert total < 180, f"Ramp time {total}s exceeds 3 minutes"

    def test_index_past_end_clamps_to_cap(self):
        """The poll loop indexes min(step, len-1) — verify the cap works."""
        step = 1000  # way past end
        interval = _AWAIT_BACKOFF[min(step, len(_AWAIT_BACKOFF) - 1)]
        assert interval == 60

    def test_schedule_values_match_issue_proposal(self):
        """An issue proposed 2→5→10→30→60. Verify we hit those."""
        values = set(_AWAIT_BACKOFF)
        for expected in (2, 5, 10, 30, 60):
            assert expected in values, f"Missing {expected}s from schedule"
