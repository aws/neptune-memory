# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""R12 fixture: pytest-style test functions with no pytest import and no
__main__ block.

run-shard.py runs a file without the pytest import as a plain script. Here
that only defines the functions, so the script exits 0 having executed none
of them. The functions pass if pytest ever collects this file, so the fixture
is harmless under directory collection.
"""


def test_one():
    assert 1 + 1 == 2


def test_two():
    assert "a" * 2 == "aa"
