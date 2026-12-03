# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Construal against the sidecar, with the stub:fixed construer (design R5).

G tier: runs only against the local sidecar, inside
``disposable_scope``, whose teardown fails the test on any write outside the
scope's footprint. Construal is the one judgement step and writes nothing;
the writer stores its result.

* ``NM_CONSTRUER=stub:fixed`` is honoured on the sidecar, construal returns a
  batch keyed by unit key, and the scope's footprint is unchanged.
* A harvested unit with no secret scanner is refused before any model call,
  and nothing is written.
"""
import json
import os
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEST_DIR))
sys.path.insert(0, str(TEST_DIR.parent))

from _bf2.scope import footprint, local_graph, disposable_scope  # noqa: E402,F401  (fixtures)
from neptune_memory import graph as G  # noqa: E402
from neptune_memory.backfill import construal, construer_select  # noqa: E402
from neptune_memory.backfill.redaction import RedactionUnavailable  # noqa: E402

MIN_COLLECTED = 2

RULES = construal.RULE_NO_CHOICE + "\n" + construal.RULE_ONE_DECISION
UNITS = [construal.BatchUnit(key="code:repo@g01", text="g01\nDECISION: Use X? => Yes\n"),
         construal.BatchUnit(key="code:repo@g02", text="g02\nQUESTION: Keep Y?\n")]


def _log(tmp_path):
    return tmp_path / "construer.jsonl"


def test_stub_construal_on_sidecar_writes_nothing(disposable_scope, tmp_path):
    before = footprint(disposable_scope.id)
    env = dict(os.environ, NM_CONSTRUER="stub:fixed", NM_CONSTRUER_LOG=str(_log(tmp_path)))
    sel = construer_select.select(environ=env)
    assert sel.kind == "stub"
    out = construal.construe(UNITS, sel.construer, rules=RULES)
    assert [d.question for d in out.by_unit["code:repo@g01"].decisions] == ["Use X?"]
    assert [i.question for i in out.by_unit["code:repo@g02"].open_issues] == ["Keep Y?"]
    calls = [json.loads(x) for x in _log(tmp_path).read_text().splitlines()]
    assert len(calls) == 1
    assert footprint(disposable_scope.id) == before


def test_scanner_missing_refuses_on_sidecar(disposable_scope, tmp_path, monkeypatch):
    monkeypatch.setattr(G, "_get_secrets_scanner", lambda: False)
    before = footprint(disposable_scope.id)
    env = dict(os.environ, NM_CONSTRUER="stub:fixed", NM_CONSTRUER_LOG=str(_log(tmp_path)))
    sel = construer_select.select(environ=env)
    with pytest.raises(RedactionUnavailable):
        construal.construe(UNITS, sel.construer, rules=RULES)
    assert not _log(tmp_path).exists()
    assert footprint(disposable_scope.id) == before


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-vs", "-p", "no:cacheprovider"]))
