#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""T-SESS-09: bare CLI session convergence (2d), kiro-cli V2, graph sidecar.

Entry file: the cases live in test/_sess_integration.py. Needs the Neptune
sidecar and kiro auth (Fargate).

A pytest file: one case per gate case of test/_sess_integration.py with key
"09", in its order, then the real-HOME isolation check the script ran last.
Collecting it touches nothing; the module fixture does the isolation the
script did at import (temp HOME, temp cwd, session env stripped) and undoes
it afterwards, since other files may share the pytest process.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _sess_integration as S  # noqa: E402  (registers the cases; runs nothing)

KEY = "09"
CASES = [(name, fn) for name, key, fn in S.CASES if key == KEY]


@pytest.fixture(scope="module", autouse=True)
def sess_env():
    S._begin(only={KEY})
    try:
        yield
    finally:
        S._end()


@pytest.mark.parametrize("fn", [fn for _, fn in CASES], ids=[name for name, _ in CASES])
def test_gate(fn):
    if fn() == "SKIP":
        pytest.skip("the case's preconditions are not met here (see its output)")


def test_real_home_isolation():
    """G11b M2: nothing the gate cases ran wrote under the real HOME."""
    S._real_home_guard()


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
