# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Workflow hardening baseline: token scope, pins, injection and hosted-job
hygiene.

Each test enforces one group of rules on every shipped workflow and proves
the group against planted-bad fixtures. The rules themselves live in
``test_workflow_policy.py``.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_workflow_policy import assert_checks_enforced  # noqa: E402


def test_every_uses_is_full_sha_or_in_actions_lock() -> None:
    """Remote actions are pinned to a 40-hex SHA and, when actions.lock
    exists, listed in it; images are pinned by digest."""
    assert_checks_enforced({"uses-not-pinned", "uses-not-locked", "image-not-digest"})


def test_top_level_permissions_are_empty() -> None:
    assert_checks_enforced({"top-permissions"})


def test_no_write_scopes_on_the_job_token() -> None:
    """No checks, statuses, contents or pull-requests write, and no write-all."""
    assert_checks_enforced({"write-scope"})


def test_checkout_does_not_persist_credentials() -> None:
    assert_checks_enforced({"checkout-persist-credentials"})


def test_no_event_or_head_ref_expression_in_run() -> None:
    """Attacker-controlled context reaches a script (run: or a script input
    such as actions/github-script with.script) only through env:."""
    assert_checks_enforced({"run-injection"})


def test_hosted_run_steps_use_umask_022() -> None:
    assert_checks_enforced({"umask-missing"})


def test_trusted_jobs_publish_no_artifact_and_restore_no_cache() -> None:
    assert_checks_enforced({"trusted-artifact", "trusted-cache"})


def test_unparseable_workflow_is_rejected() -> None:
    assert_checks_enforced({"workflow-parse"})


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
