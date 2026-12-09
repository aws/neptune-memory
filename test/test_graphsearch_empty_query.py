#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""GraphSearch must never send an empty query to Bedrock.

Bedrock InvokeModel rejects empty inputText ("expected minLength: 1").
Each documented empty-query form must skip the vector arm entirely:

    GraphSearch("", types=[...])      label scan
    GraphSearch("", scope_id=...)     everything in a scope
    GraphSearch("   ", ...)           whitespace counts as empty

The embed spy raises exactly like Bedrock on empty input, so any path that
still embeds "" fails loudly.
"""
import json
import os
import sys
from unittest import mock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

assert os.environ.get("NEPTUNE_GRAPH_ID"), "Set NEPTUNE_GRAPH_ID"
_ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
assert _ep and any(h in _ep for h in ("localhost", "127.0.0.1", "[::1]")), \
    f"NEPTUNE_ANALYTICS_ENDPOINT_URL must be a local endpoint, got: {_ep!r}"

from neptune_memory.server import (  # noqa: E402
    GraphSearch, ScopeCreate, ActorCreate, ScopeAddMember,
)


def _bedrock_like_embed(text, **kw):
    if not text or not text.strip():
        raise RuntimeError("ValidationException: Malformed input request: "
                           "expected minLength: 1, actual: 0")
    return [0.1] * 1024


@pytest.fixture
def embed_spy():
    with mock.patch("neptune_memory.server._embed",
                    side_effect=_bedrock_like_embed) as spy:
        yield spy


@pytest.fixture
def scoped_agent():
    scope = json.loads(ScopeCreate(name="gs-empty-query-scope", kind="feature",
                                   echo=False, validate=False))
    scope_short = scope["id"].split("/")[-1]
    agent = json.loads(ActorCreate(kind="agent", name="gs-empty-query-agent",
                                   echo=False, validate=False))
    json.loads(ScopeAddMember(scope=scope_short, entity=agent["id"].split("/")[-1],
                              echo=False, validate=False))
    return scope_short, agent["id"]


def _ids(result):
    return [r.get("id", "") for r in result.get("results", [])]


@pytest.mark.parametrize("q", ["", "   "])
def test_empty_query_with_types_lists_without_embedding(embed_spy, scoped_agent, q):
    _, agent_id = scoped_agent
    r = json.loads(GraphSearch(q, types=["agent"], limit=500, echo=False, validate=False))
    assert "error" not in r, r
    assert r.get("method") == "list", r
    assert any(agent_id in i for i in _ids(r)), "agent missing from label scan"
    assert embed_spy.call_count == 0, embed_spy.call_args_list


@pytest.mark.parametrize("q", ["", "   "])
def test_empty_query_with_scope_lists_scope_members(embed_spy, scoped_agent, q):
    scope_short, agent_id = scoped_agent
    r = json.loads(GraphSearch(q, scope_id=scope_short, echo=False, validate=False))
    assert "error" not in r, r
    assert r.get("method") == "list", r
    assert any(agent_id in i for i in _ids(r)), f"scope member missing: {r}"
    assert embed_spy.call_count == 0, embed_spy.call_args_list


def test_empty_query_with_types_and_scope(embed_spy, scoped_agent):
    scope_short, agent_id = scoped_agent
    r = json.loads(GraphSearch("", types=["agent"], scope_id=scope_short,
                               echo=False, validate=False))
    assert _ids(r) and all(agent_id in i for i in _ids(r)), r
    assert embed_spy.call_count == 0


def test_empty_query_no_filters_does_not_embed(embed_spy):
    # Documented as "returns nothing useful" — but it must not hit Bedrock.
    json.loads(GraphSearch("", echo=False, validate=False))
    assert embed_spy.call_count == 0


def test_nonempty_query_still_embeds(embed_spy, scoped_agent):
    json.loads(GraphSearch("empty query agent", types=["agent"],
                           echo=False, validate=False))
    assert embed_spy.call_count >= 1
