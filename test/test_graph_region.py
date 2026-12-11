# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Region resolution for graph.py's AWS clients.

A graph outside us-east-1 was unreachable: every client read only
AWS_DEFAULT_REGION, which the KiroCrew app strips on purpose, so the MCP
server always fell back to us-east-1.
"""
import pytest

from neptune_memory import graph


@pytest.fixture
def clean_region_env(monkeypatch):
    for name in ("NEPTUNE_GRAPH_REGION", "AWS_DEFAULT_REGION", "AWS_REGION"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_defaults_to_us_east_1(clean_region_env):
    assert graph._aws_region() == "us-east-1"


def test_aws_default_region_is_used(clean_region_env):
    clean_region_env.setenv("AWS_DEFAULT_REGION", "us-west-2")
    assert graph._aws_region() == "us-west-2"


def test_graph_region_wins_over_aws_default_region(clean_region_env):
    clean_region_env.setenv("AWS_DEFAULT_REGION", "us-west-2")
    clean_region_env.setenv("NEPTUNE_GRAPH_REGION", "eu-west-1")
    assert graph._aws_region() == "eu-west-1"


def test_aws_region_alone_is_ignored(clean_region_env):
    # Older KiroCrew app configs exported AWS_REGION from a shipped us-west-2
    # default; honoring it would move never-configured installs.
    clean_region_env.setenv("AWS_REGION", "us-west-2")
    assert graph._aws_region() == "us-east-1"


def test_empty_graph_region_falls_through(clean_region_env):
    clean_region_env.setenv("NEPTUNE_GRAPH_REGION", "")
    clean_region_env.setenv("AWS_DEFAULT_REGION", "ap-south-1")
    assert graph._aws_region() == "ap-south-1"


def test_graph_region_wins_over_every_other_source(clean_region_env):
    clean_region_env.setenv("NEPTUNE_GRAPH_REGION", "eu-west-1")
    clean_region_env.setenv("AWS_DEFAULT_REGION", "us-west-2")
    clean_region_env.setenv("AWS_REGION", "ap-south-1")
    assert graph._aws_region() == "eu-west-1"


def test_whitespace_region_counts_as_unset(clean_region_env):
    clean_region_env.setenv("NEPTUNE_GRAPH_REGION", "   ")
    clean_region_env.setenv("AWS_DEFAULT_REGION", "ap-south-1")
    assert graph._aws_region() == "ap-south-1"
    clean_region_env.setenv("AWS_DEFAULT_REGION", " ")
    assert graph._aws_region() == "us-east-1"


def test_surrounding_whitespace_is_stripped(clean_region_env):
    clean_region_env.setenv("NEPTUNE_GRAPH_REGION", " eu-west-1\n")
    assert graph._aws_region() == "eu-west-1"


@pytest.mark.parametrize("bad", ["x.example.com/#", "us-east-1.example.com", "../evil", "EU-WEST-1"])
def test_malformed_region_falls_through(clean_region_env, bad):
    clean_region_env.setenv("NEPTUNE_GRAPH_REGION", bad)
    clean_region_env.setenv("AWS_DEFAULT_REGION", "eu-central-1")
    assert graph._aws_region() == "eu-central-1"


@pytest.mark.parametrize("bad", ["not-a-region", "us-east-1.example.com"])
def test_malformed_aws_default_region_falls_back_to_us_east_1(clean_region_env, bad):
    """The second source's warn-and-skip branch, with no first source."""
    clean_region_env.setenv("AWS_DEFAULT_REGION", bad)
    assert graph._aws_region() == "us-east-1"


@pytest.mark.parametrize("bad", ["us-east-1\n", "us-east-1\nevil", "eusc-east-1", "useast-1"])
def test_the_pattern_rejects_near_misses(bad):
    """A trailing newline must not pass: ``$`` would allow it, ``\\Z`` does not."""
    assert not graph.AWS_REGION_RE.match(bad)


@pytest.mark.parametrize("good", ["us-gov-west-1", "us-isob-east-1", "cn-north-1", "il-central-1",
                                  "eusc-de-east-1"])
def test_partition_regions_are_accepted(clean_region_env, good):
    clean_region_env.setenv("NEPTUNE_GRAPH_REGION", good)
    assert graph._aws_region() == good
