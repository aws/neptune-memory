#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""TaskGet's scope-chain constraints leave out deprecated ones.

TaskGet(mode=work/full) inlined every constraint of the scope chain, so a
constraint with a deprecated status reached each worker. An ABSENT status edge
is active and stays. ConstraintList is a listing tool and is not changed.

Graph-free: _query_read is faked and honours the status clause in the Cypher
the server actually sent, so this proves the query shape, not Neptune's
execution of it.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from neptune_memory import server  # noqa: E402
from neptune_memory.vocab import MEMORY_STATUS, STATUS_DEPRECATED  # noqa: E402

BASE = "https://g-test.example/"


def _taskget(constraints, monkeypatch, mode="work"):
    """constraints: list of (id, 'active' | None | 'deprecated')."""
    seen = {}
    monkeypatch.setattr(server, "_check_graph_versions", lambda *a, **k: None)
    monkeypatch.setattr(server, "_jsonld", lambda d, echo=False, **k: json.dumps(d))
    monkeypatch.setattr(server, "_task_label_match", lambda v="t": f"{v}:Task")

    def fake(cypher, params=None):
        if "'/scope/'" in cypher:
            return [{"sid": f"{BASE}scope/S-test0001"}]
        if "memory/vocab#Constraint" in cypher:
            seen["cypher"] = cypher
            excl = (f"NOT (cn)-[:`{MEMORY_STATUS}`]->({{id: '{STATUS_DEPRECATED}'}})"
                    in cypher)
            return [{"id": cid, "text": f"text {cid}", "verifiable": False}
                    for cid, st in constraints
                    if not (excl and st == "deprecated")]
        return []

    monkeypatch.setattr(server, "_query_read", fake)
    monkeypatch.setattr(server, "_describe", lambda tid: {"id": tid, "type": ["memory:Task"]})
    monkeypatch.setattr(server, "_resolve_id", lambda x: x)
    monkeypatch.setattr(server, "_resolve_walk_scopes", lambda s, w: {s})
    out = json.loads(server.TaskGet(task_id="T-test0001", mode=mode,
                                    echo=False, validate=False))
    return out, seen


@pytest.mark.parametrize("mode", ["work", "full"])
def test_package_carries_active_and_absent_status_not_deprecated(monkeypatch, mode):
    out, _ = _taskget([("CN-active", "active"), ("CN-nostatus", None),
                       ("CN-deprecated", "deprecated")], monkeypatch, mode)
    assert [c["id"] for c in out["constraints"]] == ["CN-active", "CN-nostatus"]


def test_only_deprecated_constraints_gives_no_constraints_key(monkeypatch):
    out, _ = _taskget([("CN-deprecated", "deprecated")], monkeypatch)
    assert "constraints" not in out


def test_query_is_a_negative_status_test(monkeypatch):
    """A positive 'has an active edge' test would drop absent-status
    constraints, which are active by definition."""
    _, seen = _taskget([("CN-1", None)], monkeypatch)
    assert "status-active" not in seen["cypher"]
    assert "NOT (cn)-[" in seen["cypher"]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
