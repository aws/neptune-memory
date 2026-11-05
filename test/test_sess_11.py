#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""T-SESS-11: Interactive convergence with the MCP server env stripped (F8).

Entry file: the cases live in test/_sess_integration.py (USI integration
gates T-SESS-11..14, kiro-cli V2). One file per gate so each fits a Fargate
shard. Needs the Neptune sidecar (NEPTUNE_GRAPH_ID=local) and kiro auth: Fargate.
"""
import os
import sys

os.environ["NM_SESS_ONLY"] = "11"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _sess_integration as S  # noqa: E402  (runs the selected cases on import)


def test_gates_passed():
    """Under pytest (a file named explicitly; directory collection ignores
    it, see conftest.py) the cases ran at import: fail on any failed case
    rather than passing silently. The script path is still _finish()."""
    assert S.FAIL == 0, [r for r in S.RESULTS if r[1] not in ("PASS", "SKIP")]


if __name__ == "__main__":
    S._finish()
