# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Anonymous-worker contract for the 'strands' backend (see test/worker_contract.py).

Real graph, real bin/worker-loop, real backend and model — no mocks.
"""
import os

import pytest

import worker_contract as wc


@pytest.fixture(autouse=True)
def _worker_model_from_claude_model(monkeypatch):
    """The worker's Bedrock model: NM_WORKER_MODEL when set, else
    NM_CLAUDE_MODEL, the Claude model a needs_claude CI shard is granted
    (the trusted shard entrypoint's MODEL_ENV). Unset both and
    bin/strands-worker keeps its own default."""
    if not os.environ.get("NM_WORKER_MODEL") and os.environ.get("NM_CLAUDE_MODEL"):
        monkeypatch.setenv("NM_WORKER_MODEL", os.environ["NM_CLAUDE_MODEL"])


def test_worker_contract_strands():
    # Selection path (a): NM_WORKER_COMMAND=strands straight into worker-loop.
    wc.run_contract("strands")


def test_worker_contract_strands_via_supervisor_flag():
    # Selection path (c): the supervisor's --worker-mode flag.
    wc.run_contract_via_supervisor("strands", select="flag")


def test_worker_contract_strands_via_supervisor_config():
    # Selection path (b): config.yaml supervisor.worker_command, NO flag.
    wc.run_contract_via_supervisor("strands", select="config")


def test_capture_failures_are_surfaced():
    wc.run_capture_failures_surfaced("strands")


def test_unknown_config_backend_refused():
    wc.run_unknown_config_backend_refused()


def test_unknown_backend_refused():
    # Backend-independent (worker-loop refuses before spawning anything);
    # lives in one shard only.
    wc.run_unknown_backend_refused()


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-xvs", "-p", "no:cacheprovider"]))
