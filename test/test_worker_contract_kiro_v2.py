# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Anonymous-worker contract for the 'kiro-v2' backend (see test/worker_contract.py).

Real graph, real bin/worker-loop, real backend and model — no mocks.
"""
import pytest

import worker_contract as wc


def test_worker_contract_kiro_v2():
    # An inherited Strands identity must not leak into kiro's captures (C7,
    # CR r3p4): worker-loop sets the kiro agent name unconditionally.
    wc.run_contract("kiro-v2",
                    extra_env={"NEPTUNE_MEMORY_AGENT_NAME": "strands-anonymous-worker"})


def test_cancel_mid_run_kiro_v2():
    # The 60 s child grace and the redacting output pump apply to kiro too.
    wc.run_cancel_mid_run("kiro-v2")


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-xvs", "-p", "no:cacheprovider"]))
