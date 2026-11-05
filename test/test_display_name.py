# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# @steered SNARE-1 2026-09-23
"""Tests for the display-name COALESCE builder in neptune_memory.graph.

Bug: episodes were labelled with the prompt that produced them. An episode
stores the human prompt in dcterms:description and the substance of the turn
in memory:agentResponse, and the generic column order put description fourth
while agentResponse was not a candidate at all. Promptless episodes store
description as "" rather than omitting it, and COALESCE treats "" as a value,
so those resolved to a blank label.

Fix: episodes select agentResponse > abstract > description, and every
candidate is NULLed when empty so COALESCE falls through.  The resolver picks
WHICH property to show and returns it in full; each call site owns how much
of it to display (CBD caps episode edge names at _CBD_EPISODE_EDGE_NAME_MAX).

The abstract does not lead: neptune-memory-capture derives it from
`human_input or agent_response`, so on a prompted turn it summarises the
prompt. Ranking it first would relabel the episode with the prompt reworded.
The GraphSearch keyword arm had the same defect through its own field map, so
it now matches and labels episodes on agentResponse too.

The expression and CBD tests need no infrastructure. The behavioural tests
build their own nodes and are skipped unless a local Neptune container is set.
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import neptune_memory.graph as graph_mod
from neptune_memory.graph import (
    _CBD_EPISODE_EDGE_NAME_MAX,
    _DISPLAY_NAME_COLS,
    _EPISODE_DISPLAY_COLS,
    _display_name_col,
    _display_name_coalesce,
)
from neptune_memory.vocab import (
    DCTERMS_ABSTRACT,
    DCTERMS_DESC,
    DCTERMS_TITLE,
    IBIS_ISSUE,
    MEMORY_AGENT_RESP,
    MEMORY_EPISODE,
    MEMORY_QUESTION,
)


def _branches(var="n"):
    """Split the built expression into its (episode, generic) branches."""
    expr = _display_name_coalesce(var)
    head, _, generic = expr.partition(" ELSE ")
    _, _, episode = head.partition(" THEN ")
    return episode, generic


# ---------------------------------------------------------------------------
# Column ordering
# ---------------------------------------------------------------------------

def test_episode_columns_prefer_response_then_abstract_then_description():
    """agentResponse is the only column guaranteed to describe the turn."""
    assert _EPISODE_DISPLAY_COLS == (
        f"`{MEMORY_AGENT_RESP}`", f"`{DCTERMS_ABSTRACT}`", f"`{DCTERMS_DESC}`",
    )


def test_episode_branch_orders_response_before_description():
    """Regression: description ahead of the response is what showed the
    prompt, since description holds the human prompt on an episode."""
    episode, _ = _branches()
    assert episode.index(MEMORY_AGENT_RESP) < episode.index(DCTERMS_DESC)


def test_episode_branch_does_not_lead_with_the_abstract():
    """The abstract is derived from `human_input or agent_response`, so on a
    prompted turn it summarises the prompt. Leading with it would relabel the
    episode with the prompt in different words."""
    episode, _ = _branches()
    assert episode.index(MEMORY_AGENT_RESP) < episode.index(DCTERMS_ABSTRACT)


def test_episode_branch_keeps_abstract_ahead_of_description():
    """It is still a better fallback than the raw prompt: on a promptless turn
    the capture expression falls through and summarises the response."""
    episode, _ = _branches()
    assert episode.index(DCTERMS_ABSTRACT) < episode.index(DCTERMS_DESC)


def test_generic_branch_keeps_documented_order():
    """Non-episode labels are untouched by this fix."""
    _, generic = _branches()
    positions = [generic.index(c.strip("`")) for c in _DISPLAY_NAME_COLS]
    assert positions == sorted(positions)


def test_generic_branch_still_leads_with_title():
    _, generic = _branches()
    assert generic.index(DCTERMS_TITLE) < generic.index(DCTERMS_DESC)


def test_generic_branch_omits_agent_response():
    """agentResponse is episode-only; it must not leak into other labels."""
    _, generic = _branches()
    assert MEMORY_AGENT_RESP not in generic


def test_question_outranks_description_for_ibis_labels():
    """Issue and Decision resolve on question, so they keep their wording."""
    _, generic = _branches()
    assert generic.index(MEMORY_QUESTION) < generic.index(DCTERMS_DESC)


# ---------------------------------------------------------------------------
# Empty-string guarding; the resolver never truncates
# ---------------------------------------------------------------------------

def test_candidate_nulls_empty_string():
    """Regression: COALESCE treats "" as a value, yielding a blank label."""
    col = _display_name_col("n", f"`{DCTERMS_DESC}`")
    assert "<> ''" in col
    assert col.startswith("CASE WHEN ")
    assert col.endswith(" END")


def test_candidate_returns_the_property_itself():
    col = _display_name_col("n", f"`{MEMORY_AGENT_RESP}`")
    assert col == (f"CASE WHEN n.`{MEMORY_AGENT_RESP}` <> '' "
                   f"THEN n.`{MEMORY_AGENT_RESP}` END")


def test_every_candidate_is_empty_guarded_in_both_branches():
    """An empty string must never win over the candidate behind it."""
    for branch in _branches():
        for col in set(_DISPLAY_NAME_COLS) | set(_EPISODE_DISPLAY_COLS):
            if col.strip("`") not in branch:
                continue
            assert f"CASE WHEN n.{col} <> '' THEN " in branch


def test_resolver_does_not_truncate_either_branch():
    """Display budget belongs to each call site.  A cap in the shared
    resolver would silently truncate any caller whose own budget is larger."""
    for branch in _branches():
        assert "left(" not in branch
        assert "substring(" not in branch


# ---------------------------------------------------------------------------
# CBD owns its own episode edge-name budget
# ---------------------------------------------------------------------------

def _fake_describe(monkeypatch, edge_rows):
    """Run _describe_batch against canned rows: one node plus its edges."""
    def fake_query_read(query, params=None, *args, **kwargs):
        if "properties(n) AS props" in query:
            return [{"nid": "root", "props": {"id": "root"}, "labels": [],
                     "status": None, "tags": []}]
        return edge_rows if "AS tid" in query else []
    monkeypatch.setattr(graph_mod, "_query_read", fake_query_read)
    monkeypatch.setattr(graph_mod, "_resolve_id", lambda nid: nid)
    return graph_mod._describe_batch(["root"])["root"]["edges"]


def _edge(target, labels, name):
    return {"nid": "root", "edge": "http://example.org/rel", "tid": target,
            "ttypes": labels, "name": name}


def test_cbd_caps_episode_edge_names(monkeypatch):
    edges = _fake_describe(monkeypatch, [
        _edge("ep", [MEMORY_EPISODE], "r" * 5000)])
    (entry,) = next(iter(edges.values()))
    assert entry["name"] == "r" * _CBD_EPISODE_EDGE_NAME_MAX


def test_cbd_leaves_non_episode_edge_names_uncapped(monkeypatch):
    """Issue, Decision, etc. have always reached CBD uncapped."""
    long_name = "i" * (_CBD_EPISODE_EDGE_NAME_MAX + 200)
    edges = _fake_describe(monkeypatch, [
        _edge("issue", [IBIS_ISSUE], long_name)])
    (entry,) = next(iter(edges.values()))
    assert entry["name"] == long_name


def test_cbd_keeps_short_episode_edge_names_intact(monkeypatch):
    edges = _fake_describe(monkeypatch, [
        _edge("ep", [MEMORY_EPISODE], "Rebased and reran the suite")])
    (entry,) = next(iter(edges.values()))
    assert entry["name"] == "Rebased and reran the suite"


def test_cbd_tolerates_a_non_string_episode_name(monkeypatch):
    """`<> ''` admits a non-string property; slicing it must not raise."""
    edges = _fake_describe(monkeypatch, [_edge("ep", [MEMORY_EPISODE], 42)])
    (entry,) = next(iter(edges.values()))
    assert entry["name"] == 42


# ---------------------------------------------------------------------------
# GraphSearch keyword arm
# ---------------------------------------------------------------------------

def test_keyword_arm_matches_episodes_on_the_response():
    """The keyword arm returns its search field as the hit text, so the
    prompt-derived abstract both matched and labelled episodes by the
    question.  It must use agentResponse, like the resolver."""
    from neptune_memory.server import _KEYWORD_SEARCH_TARGETS
    episode_fields = [f for label, f, _ in _KEYWORD_SEARCH_TARGETS
                      if label == MEMORY_EPISODE]
    assert episode_fields == [MEMORY_AGENT_RESP]


def test_keyword_arm_leaves_other_labels_unchanged():
    from neptune_memory.server import _KEYWORD_SEARCH_TARGETS
    fields = {label: f for label, f, _ in _KEYWORD_SEARCH_TARGETS}
    assert fields[IBIS_ISSUE] == DCTERMS_DESC
    assert len(_KEYWORD_SEARCH_TARGETS) == 13


# ---------------------------------------------------------------------------
# Label gating and variable binding
# ---------------------------------------------------------------------------

def test_gates_on_the_episode_label():
    assert f"'{MEMORY_EPISODE}' IN labels(n)" in _display_name_coalesce("n")


@pytest.mark.parametrize("var", ["n", "x", "node"])
def test_honours_the_node_variable(var):
    """CBD passes 'x' and the vector paths pass 'node'."""
    expr = _display_name_coalesce(var)
    assert f"IN labels({var})" in expr
    assert f"{var}.`{DCTERMS_ABSTRACT}`" in expr


def test_default_variable_is_n():
    assert _display_name_coalesce() == _display_name_coalesce("n")


def test_expression_is_balanced():
    """A malformed CASE/COALESCE would fail at query time, not here."""
    expr = _display_name_coalesce()
    assert expr.count("(") == expr.count(")")
    assert expr.count("CASE ") == expr.count(" END")


# ---------------------------------------------------------------------------
# Behaviour against a real graph
# ---------------------------------------------------------------------------

_ENDPOINT = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
_LOCAL = bool(os.environ.get("NEPTUNE_GRAPH_ID")) and any(
    h in _ENDPOINT for h in ("localhost", "127.0.0.1", "[::1]"))

pytestmark_local = pytest.mark.skipif(
    not _LOCAL, reason="needs a local Neptune Analytics container")


def _display_text(node_id):
    from neptune_memory.graph import _query_read
    rows = _query_read(
        f"MATCH (n {{id: $id}}) RETURN {_display_name_coalesce()} AS text",
        {"id": node_id})
    return rows[0]["text"] if rows else None


def _make_episode(suffix, **props):
    from neptune_memory.graph import _query_write
    node_id = f"test-display-{suffix}"
    assignments = ", ".join(
        f"n.`{k}` = ${k.split('#')[-1].split('/')[-1]}" for k in props)
    params = {k.split("#")[-1].split("/")[-1]: v for k, v in props.items()}
    params["id"] = node_id
    _query_write(
        f"MERGE (n:`{MEMORY_EPISODE}` {{id: $id}}) SET {assignments}", params)
    return node_id


@pytestmark_local
def test_promptless_episode_is_not_blank():
    """The 61 promptless episodes in the trial graph rendered as empty text."""
    node_id = _make_episode(
        "promptless",
        **{DCTERMS_DESC: "", DCTERMS_ABSTRACT: "Rebased onto mainline",
           MEMORY_AGENT_RESP: "Rebased with no conflicts and reran the suite"})
    assert _display_text(node_id) == (
        "Rebased with no conflicts and reran the suite")


@pytestmark_local
def test_prompted_episode_shows_the_response_not_the_prompt():
    """The abstract here is a summary of the prompt, which is what capture
    produces on a prompted turn; it must not win."""
    node_id = _make_episode(
        "prompted",
        **{DCTERMS_DESC: "what are we doing about Book2Screen?",
           DCTERMS_ABSTRACT: "Cristobal asks what is happening on Book2Screen",
           MEMORY_AGENT_RESP: "Step 1 of the Book2Screen plan is under review"})
    assert _display_text(node_id) == (
        "Step 1 of the Book2Screen plan is under review")


@pytestmark_local
def test_episode_falls_back_to_abstract_when_response_empty():
    """EpisodeCreate callers are not held to the capture CLI's contract, so a
    response-less episode can exist; it must not fall to the prompt."""
    node_id = _make_episode(
        "no-response",
        **{DCTERMS_DESC: "what is the scoreboard?", MEMORY_AGENT_RESP: "",
           DCTERMS_ABSTRACT: "Scoreboard now 16 green, 3 pending"})
    assert _display_text(node_id) == "Scoreboard now 16 green, 3 pending"


@pytestmark_local
def test_episode_falls_back_to_description_when_all_else_empty():
    node_id = _make_episode(
        "desc-only",
        **{DCTERMS_DESC: "what is the scoreboard?", MEMORY_AGENT_RESP: "",
           DCTERMS_ABSTRACT: ""})
    assert _display_text(node_id) == "what is the scoreboard?"


@pytestmark_local
def test_episode_display_is_returned_in_full():
    """The resolver returns the whole response; truncation is per caller."""
    node_id = _make_episode(
        "long", **{DCTERMS_ABSTRACT: "", MEMORY_AGENT_RESP: "x" * 5000})
    assert len(_display_text(node_id)) == 5000


@pytestmark_local
def test_non_episode_keeps_its_description():
    """A Resource is described by dcterms:description; do not invert it."""
    from neptune_memory.graph import _query_write
    from neptune_memory.vocab import MEMORY_RESOURCE
    node_id = "test-display-resource"
    _query_write(
        f"MERGE (n:`{MEMORY_RESOURCE}` {{id: $id}}) "
        f"SET n.`{DCTERMS_DESC}` = $d, n.`{DCTERMS_ABSTRACT}` = $a",
        {"id": node_id, "d": "The runbook for credential refresh",
         "a": "runbook"})
    assert _display_text(node_id) == "The runbook for credential refresh"


@pytestmark_local
def test_non_episode_text_is_not_capped():
    """IBIS text reaches CBD callers uncapped today; keep it that way."""
    from neptune_memory.graph import _query_write
    from neptune_memory.vocab import IBIS_ARGUMENT, MEMORY_CLAIM
    node_id = "test-display-argument"
    claim = "y" * 800
    _query_write(
        f"MERGE (n:`{IBIS_ARGUMENT}` {{id: $id}}) SET n.`{MEMORY_CLAIM}` = $c",
        {"id": node_id, "c": claim})
    assert _display_text(node_id) == claim
