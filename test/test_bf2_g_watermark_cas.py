# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 watermark CAS against the sidecar (test plan §3.26,
design R2, R38).

G tier: local sidecar only, inside ``disposable_scope``. The
CAS is write shape 1, sent through ``server.GraphQuery`` (audited) and stamped
with the run's Interaction.

Not covered here: the shipped-advance leg and the
gate-outcome / force-push / lookback rows run through ``exec --task <gate>``
and are tested there.
"""
import json
import sys
import uuid
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEST_DIR))
sys.path.insert(0, str(TEST_DIR.parent))

from _bf2 import scope as S  # noqa: E402
from _bf2.scope import footprint, local_graph, disposable_scope  # noqa: E402,F401  (fixtures)
from neptune_memory import graph as G  # noqa: E402
from neptune_memory import server  # noqa: E402
from neptune_memory import vocab as V  # noqa: E402
from neptune_memory.backfill import registry as R  # noqa: E402
from neptune_memory.backfill import watermark as W  # noqa: E402
from neptune_memory.backfill import write_shapes as WS  # noqa: E402

# Plan §3.26 MIN 7: 2 catalog rows land here, 5 are lowered; plus 2 rows on
# the audited shape and the first advance from an absent watermark.
MIN_COLLECTED = 4

W0 = "2026-10-01T10:16:02.492329Z"
W1 = "2026-10-01T10:16:40.000000Z"
W2 = "2026-10-01T10:18:20.000000Z"
LINE = "GitHub pull requests and issues.\nnm-reg v2 | contract=2 | disabled=none"


@pytest.fixture(autouse=True)
def _session():
    """A session of this test's own, so every shape can be stamped."""
    G.pin_session_id("s-" + uuid.uuid4().hex[:12])
    yield
    G.pin_session_id(None)


def _reg(scope_id, watermark=W0, key="github:github.com/example/cas-repo"):
    doc = {"@type": "memory:SourceRegistration", "dcterms:title": key,
           "memory:source_key": key, "memory:adapter": "github",
           "memory:root_id": key.split(":", 1)[1], "memory:enabled": True,
           "memory:watermark_kind": "iso-utc-us", "dcterms:description": LINE,
           "dcterms:isPartOf": scope_id}
    if watermark is not None:
        doc["memory:watermark"] = watermark
    r = json.loads(server.CreateEntity(json.dumps(doc)))
    assert "id" in r, r
    return S.full_iri(r["id"])


def _entry(scope_iri):
    (s,) = R.read(scope_iri).sources
    return s


def _stored(rid):
    (row,) = S._q(f"MATCH (w {{id: $id}}) RETURN w.`{V.MEMORY_WATERMARK}` AS wm, "
                  f"w.`{V.MEMORY_CHECKED_AT}` AS checked LIMIT 1", {"id": rid})
    return row


def _stamps(rid):
    return S._q(
        f"MATCH (w {{id: $id}})-[:`{V.PROV_INFLUENCED_BY}`]->(i:`{V.MEMORY_INTERACTION}`) "
        f"OPTIONAL MATCH (i)-[:`{V.DCTERMS_IS_PART_OF}`]->(s:`{V.MEMORY_SESSION}`) "
        f"RETURN i.id AS iid, s.id AS sid LIMIT 10", {"id": rid})


def test_cas_1_then_0(disposable_scope):
    rid = _reg(disposable_scope.id)
    assert W.advance(disposable_scope.id, _entry(disposable_scope.id), W0, W1) == 1
    assert _stored(rid)["wm"] == W1
    with pytest.raises(W.CasLost) as e:
        W.advance(disposable_scope.id, _entry(disposable_scope.id), W0, W2)
    assert e.value.observed == W1 and _stored(rid)["wm"] == W1


def test_cas_has_influenced_by_stamp(disposable_scope):
    rid = _reg(disposable_scope.id)
    W.advance(disposable_scope.id, _entry(disposable_scope.id), W0, W1)
    (stamp,) = _stamps(rid)
    assert stamp["sid"] == G._get_session_id(), stamp
    n_before = S._q(f"MATCH (i:`{V.MEMORY_INTERACTION}`)-[:`{V.DCTERMS_IS_PART_OF}`]->"
                    f"(s {{id: $sid}}) RETURN count(i) AS n", {"sid": G._get_session_id()})
    with pytest.raises(W.CasLost):
        W.advance(disposable_scope.id, _entry(disposable_scope.id), W0, W2)
    assert len(_stamps(rid)) == 1, "a lost CAS adds no stamp"
    n_after = S._q(f"MATCH (i:`{V.MEMORY_INTERACTION}`)-[:`{V.DCTERMS_IS_PART_OF}`]->"
                   f"(s {{id: $sid}}) RETURN count(i) AS n", {"sid": G._get_session_id()})
    assert n_after == n_before, "a lost CAS creates no Interaction"


def test_cas_audited_with_shape_and_checked_at(disposable_scope, monkeypatch):
    """R38: the write lands in the local GraphQuery audit as shape 1, and
    memory:checked_at is set (GraphQuery itself is not @_audited)."""
    seen = []
    real = server.audit_write

    def spy(op, req, res, **kw):
        seen.append((op, req))
        return real(op, req, res, **kw)

    monkeypatch.setattr(server, "audit_write", spy)
    rid = _reg(disposable_scope.id)
    W.advance(disposable_scope.id, _entry(disposable_scope.id), W0, W1)
    gq = [r for op, r in seen if op == "GraphQuery"]
    assert [r["cypher"] for r in gq] == [WS.WATERMARK_CAS.cypher]
    assert _stored(rid)["checked"]


def test_first_advance_from_absent_watermark(disposable_scope):
    rid = _reg(disposable_scope.id, watermark=None)
    assert W.advance(disposable_scope.id, _entry(disposable_scope.id), None, W0) == 1
    assert _stored(rid)["wm"] == W0
