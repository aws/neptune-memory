# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Trusted-trigger policy: fork-reachable privileged triggers are banned, and
no workflow reaches AWS or an in-account runner.

Credentialed CI never runs on GitHub compute in the default credential
mechanism: it is triggered from outside GitHub, so no workflow needs AWS,
a CodeBuild-hosted runner, the reserved internal ``ci/`` tree, a parameter
store, or a fetch from a non-public host. These tests enforce that on every
shipped workflow and prove each rule against a planted-bad fixture. The
rules themselves live in ``test_workflow_policy.py``.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_workflow_policy import assert_checks_enforced  # noqa: E402


def test_no_pull_request_target_issue_comment_or_workflow_run() -> None:
    """pull_request_target, issue_comment and workflow_run never appear."""
    assert_checks_enforced({"trigger-banned"})


def test_no_workflow_invokes_aws() -> None:
    """No AWS action, CLI, SDK or credential variable in any workflow."""
    assert_checks_enforced({"aws-invocation", "ssm-read"})


def test_no_codebuild_runner_label() -> None:
    assert_checks_enforced({"codebuild-runner"})


def test_no_reserved_internal_path_or_private_host() -> None:
    """No step touches the reserved ``ci/`` tree or fetches from a private host."""
    assert_checks_enforced({"reserved-path", "external-fetch"})


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
