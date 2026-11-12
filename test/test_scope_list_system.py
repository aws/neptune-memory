#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""ScopeList system-scope marking: SL-01.

ScopeList marks scopes whose names start with `__` as system scopes.
"""
import json
import os
import secrets
import sys

_EP = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
if not _EP or not any(h in _EP for h in ("://localhost", "://127.0.0.1", "://[::1]")):
    print(f"FATAL: test_scope_list_system.py requires a local endpoint; got {_EP!r}")
    sys.exit(1)
if not os.environ.get("NEPTUNE_GRAPH_ID") or os.environ["NEPTUNE_GRAPH_ID"].startswith("g-"):
    print("FATAL: NEPTUNE_GRAPH_ID must name a local test graph")
    sys.exit(1)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import *  # noqa: E402,F401,F403
import neptune_memory.server as S  # noqa: E402

_BASE_KEYS = {"id", "name", "kind"}


def _marks(entry):
    """Keys beyond id/name/kind that carry a truthy value."""
    return {k for k, v in entry.items() if k not in _BASE_KEYS and v}


@test("SL-01: ScopeList marks __-prefixed scopes as system scopes; other scopes are unmarked")
def _():
    tag = secrets.token_hex(4)
    sys_names = [f"__sys-{tag}", f"__MCA"]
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
