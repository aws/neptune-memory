# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""R12 fixture: a pytest file whose cases all skip, so 0 execute, and pytest
still exits 0.

This is what a conftest.py or marker skip does to a whole file. (A
module-level ``pytest.skip(allow_module_level=True)`` would not do: it
collects 0 items and pytest exits 5, which today's runner already fails.)
A runner that trusts the exit code reports this file PASSED with nothing
run. The skip reason is synthetic.
"""
import sys

import pytest

pytestmark = pytest.mark.skip(reason="fixture: synthetic whole-file skip")


def test_never_runs_a():
    assert False, "unreachable: every case in this file is skipped"


def test_never_runs_b():
    assert False, "unreachable: every case in this file is skipped"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
