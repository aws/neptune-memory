# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Anonymous-worker contract for the 'kiro-v3' backend (see test/worker_contract.py).

PARKED: not in the required suite until V3 workers pass;
run on demand. Real graph, real bin/worker-loop, real backend and model — no mocks.
"""
import pytest

import worker_contract as wc


def test_worker_contract_kiro_v3():
    wc.run_contract("kiro-v3")


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-xvs", "-p", "no:cacheprovider"]))
