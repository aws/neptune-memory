#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""ScopeList system-scope marking: SL-01.

ScopeList marks scopes whose names start with `__` as system scopes.

A pytest file: collecting it needs no graph. The cases run only against a
local Neptune container; the module fixture fails them (never skips) when
the endpoint or graph id is not a local test graph.
"""
import json
import os
import secrets
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_LOCAL_HOSTS = ("://localhost", "://127.0.0.1", "://[::1]")
_BASE_KEYS = {"id", "name", "kind"}

H = S = None  # the harness and neptune_memory.server, bound by graph_env


def _require_local_graph():
    ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    if not ep or not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"test_scope_list_system.py requires a local endpoint; got {ep!r}",
                    pytrace=False)
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid or gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)


@pytest.fixture(scope="module", autouse=True)
def graph_env():
    """Check the target, then import the harness (it needs the graph env)."""
    global H, S
    _require_local_graph()
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import harness as H
    import neptune_memory.server as S
    yield


@pytest.fixture
def fresh_graph():
    """The harness preamble: clear the graph and re-bootstrap."""
    H._preamble()


def _marks(entry):
    """Keys beyond id/name/kind that carry a truthy value."""
    return {k for k, v in entry.items() if k not in _BASE_KEYS and v}


def test_sl01_system_scopes_are_marked(fresh_graph):
    """SL-01: ScopeList marks __-prefixed scopes as system scopes; other scopes are unmarked."""
    tag = secrets.token_hex(4)
    sys_names = [f"__sys-{tag}", "__MCA"]
    user_names = [f"user-{tag}", f"_single-{tag}", f"mid__dunder-{tag}"]
    for n in sys_names + user_names:
        r = json.loads(S.ScopeCreate(name=n, kind="project"))
        assert "id" in r, r
    scopes = json.loads(S.ScopeList(limit=1000))["scopes"]
    by_name = {}
    for s in scopes:
        by_name.setdefault(s.get("name"), []).append(s)
    for n in sys_names:
        assert n in by_name, f"{n} missing from ScopeList"
        for e in by_name[n]:
            assert _marks(e), f"system scope {n} is not marked: {e}"
    sys_marks = set().union(*(_marks(e) for n in sys_names for e in by_name[n]))
    for n in user_names:
        assert n in by_name, f"{n} missing from ScopeList"
        for e in by_name[n]:
            assert not (_marks(e) & sys_marks), f"non-system scope {n} is marked: {e}"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
