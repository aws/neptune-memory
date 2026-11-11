# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for SteeringRuleCreate MCP tool.

Tests the thin wrapper logic: validation, title generation, delegation
to ResourceCreate with correct parameters.
"""
import json
import os
import sys
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from neptune_memory.server import SteeringRuleCreate


class TestSteeringRuleCreate:
    """Test SteeringRuleCreate wrapper behavior."""

    @patch("neptune_memory.server.ResourceCreate")
    def test_delegates_to_resource_create(self, mock_rc):
        """Passes correct parameters to ResourceCreate."""
        mock_rc.return_value = json.dumps({"@id": "resource/R-test123"})

        result = SteeringRuleCreate(
            trigger="read the PR, look at the code review",
            action="Use other-builder agent.",
            scope_id="S-0000f007",
            title="Read PR",
        )

        mock_rc.assert_called_once_with(
            title="Read PR",
            content_body="read the PR, look at the code review",
            summary="Use other-builder agent.",
            tags=["steering"],
            scope_id="S-0000f007",
            echo=False,
            validate=True,
        )

    @patch("neptune_memory.server.ResourceCreate")
    def test_auto_generates_title_from_trigger(self, mock_rc):
        """Title defaults to first 50 chars of trigger when not provided."""
        mock_rc.return_value = json.dumps({"@id": "resource/R-test123"})

        SteeringRuleCreate(
            trigger="short trigger",
            action="Do something.",
            scope_id="S-abc",
        )

        call_kwargs = mock_rc.call_args[1] if mock_rc.call_args[1] else {}
        call_args = mock_rc.call_args
        # Check title was set to the trigger text
        assert call_args[1]["title"] == "short trigger" if call_args[1] else call_args.kwargs["title"] == "short trigger"

    @patch("neptune_memory.server.ResourceCreate")
    def test_long_trigger_title_truncated(self, mock_rc):
        """Trigger longer than 50 chars gets truncated with ellipsis."""
        mock_rc.return_value = json.dumps({"@id": "resource/R-test123"})

        long_trigger = "a" * 60
        SteeringRuleCreate(
            trigger=long_trigger,
            action="Act.",
            scope_id="S-abc",
        )

        called_title = mock_rc.call_args.kwargs.get("title") or mock_rc.call_args[1].get("title")
        assert called_title == "a" * 50 + "…"
        assert len(called_title) == 51  # 50 chars + ellipsis

    def test_empty_trigger_raises(self):
        """Empty trigger returns error."""
        result = SteeringRuleCreate(trigger="", action="Act.", scope_id="S-abc")
        assert "error" in json.loads(result)
        assert "trigger" in json.loads(result)["error"]

    def test_whitespace_trigger_raises(self):
        """Whitespace-only trigger returns error."""
        result = SteeringRuleCreate(trigger="   ", action="Act.", scope_id="S-abc")
        assert "error" in json.loads(result)

    def test_empty_action_raises(self):
        """Empty action returns error."""
        result = SteeringRuleCreate(trigger="test", action="", scope_id="S-abc")
        assert "error" in json.loads(result)
        assert "action" in json.loads(result)["error"]

    def test_empty_scope_raises(self):
        """Empty scope_id returns error."""
        result = SteeringRuleCreate(trigger="test", action="Act.", scope_id="")
        assert "error" in json.loads(result)
        assert "scope_id" in json.loads(result)["error"]

    @patch("neptune_memory.server.ResourceCreate")
    def test_always_tags_steering(self, mock_rc):
        """Tags always include 'steering' regardless of input."""
        mock_rc.return_value = json.dumps({"@id": "resource/R-test123"})

        SteeringRuleCreate(
            trigger="test",
            action="Act.",
            scope_id="S-abc",
        )

        assert mock_rc.call_args.kwargs["tags"] == ["steering"]

    @patch("neptune_memory.server.ResourceCreate")
    def test_returns_resource_create_result(self, mock_rc):
        """Returns whatever ResourceCreate returns (pass-through)."""
        expected = json.dumps({"@id": "resource/R-new456", "@type": "memory:Resource"})
        mock_rc.return_value = expected

        result = SteeringRuleCreate(
            trigger="test trigger",
            action="Do the thing.",
            scope_id="S-scope1",
            title="Test",
        )

        assert result == expected
