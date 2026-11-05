#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for GraphSearch max_text_length parameter.

Exercises the full GraphSearch tool (not just _merge_results) to verify
max_text_length flows through all code paths: validation, truncation,
and response echo.
"""
import json, os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: F403


@test("negative max_text_length returns error", preamble=False)
def _():
    result = json.loads(GraphSearch("test query", max_text_length=-5))
    assert "error" in result
    assert "non-negative" in result["error"]


@test("max_text_length=0 returns full text")
def _():
    long_text = "Z" * 1000
    r = json.loads(IBISCreateIssue(text=long_text))
    issue_id = r["id"]
    result = json.loads(GraphSearch("ZZZZ", types=["issue"], max_text_length=0))
    assert "error" not in result, f"Unexpected error: {result.get('error')}"
    assert result.get("max_text_length") == 0, \
        f"Expected max_text_length=0 echoed, got {result.get('max_text_length')}"
    found = [h for h in result.get("results", [])
             if h.get("id", "").endswith(issue_id.split("/")[-1])]
    assert len(found) > 0, f"Issue {issue_id} not found in results"
    assert len(found[0].get("text", "")) == 1000, \
        f"Expected full 1000 chars, got {len(found[0].get('text', ''))}"


@test("max_text_length=50 truncates text")
def _():
    long_text = "QWERTY" * 100
    r = json.loads(IBISCreateIssue(text=long_text))
    result = json.loads(GraphSearch("QWERTY", types=["issue"], max_text_length=50))
    assert "error" not in result, f"Unexpected error: {result.get('error')}"
    assert result.get("max_text_length") == 50, \
        f"Expected max_text_length=50 echoed, got {result.get('max_text_length')}"
    assert len(result.get("results", [])) > 0, "No results returned"
    for hit in result.get("results", []):
        txt = hit.get("text", "")
        assert len(txt) <= 50, f"Text length {len(txt)} exceeds max_text_length=50"


@test("response echoes max_text_length=200")
def _():
    r = json.loads(IBISCreateIssue(text="ECHOTEST keyword search"))
    result = json.loads(GraphSearch("ECHOTEST", types=["issue"], max_text_length=200))
    assert "error" not in result, f"Unexpected error: {result.get('error')}"
    assert result.get("max_text_length") == 200, \
        f"Expected max_text_length=200 in response, got {result.get('max_text_length')}"


@test("default max_text_length echoes 0")
def _():
    r = json.loads(IBISCreateIssue(text="DEFAULTECHO test"))
    result = json.loads(GraphSearch("DEFAULTECHO", types=["issue"]))
    assert "error" not in result, f"Unexpected error: {result.get('error')}"
    assert result.get("max_text_length") == 0, \
        f"Default should echo 0, got {result.get('max_text_length')}"
