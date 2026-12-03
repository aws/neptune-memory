# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 tag identity against the sidecar (test plan §3.62,
design §4.3 Tags).

G tier: local sidecar only, inside ``disposable_scope``. The v2 concepts are
graph-wide and outlive a test (``ALLOWED_TAGS`` in test/_bf2/scope.py), so a
case that needs a conflicting concept creates it inside the disposable scope's
footprint (``dcterms:isPartOf`` the scope), which teardown removes.

The rows over the coverage read and the manifest writer (marker matched by
IRI in the coverage read, agent tag without a chain, manifest tagged by a
run) run through the writer, ``test/_bf2/writer_g.py``.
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
from neptune_memory import server  # noqa: E402
from neptune_memory import vocab as V  # noqa: E402
from neptune_memory.backfill import tags as T  # noqa: E402
from _bf2 import writer_g as WG  # noqa: E402
from _bf2.writer_g import writer_env  # noqa: E402,F401  (fixture)

# Plan §3.62 MIN 5: the 5 catalog rows plus 2 rows.
MIN_COLLECTED = 7


def _concepts(label):
    return S._q(f"MATCH (c:`{V.SKOS_CONCEPT}`) WHERE c.`{V.SKOS_PREF_LABEL}` = $l "
                f"RETURN c.id AS id LIMIT 10", {"l": label})


def test_preexisting_label_other_facet_fails_preflight(disposable_scope):
    T.ensure()  # the real v2 concepts exist (created now or by an earlier test)
    twin = f"{S.full_iri(disposable_scope.id).rsplit('/scope/', 1)[0]}/concept/CT-{uuid.uuid4().hex[:12]}"
    S._q(f"MATCH (sc {{id: $scope}}), (f {{id: $facet}}) "
         f"CREATE (c:`{V.SKOS_CONCEPT}` {{id: $cid, `{V.SKOS_PREF_LABEL}`: 'backfill-construed'}}) "
         f"CREATE (c)-[:`{V.SKOS_IN_SCHEME}`]->(f) CREATE (c)-[:`{V.DCTERMS_IS_PART_OF}`]->(sc)",
         {"scope": S.full_iri(disposable_scope.id), "facet": V.FACET_DOMAIN, "cid": twin})
    created = []
    with pytest.raises(T.TagIdentityError, match="malformed: tag identity"):
        T.ensure(create_fn=lambda *a: created.append(a))
    assert created == [], "no v2 write after a failed tag preflight"


def test_tags_created_under_backfill_v2_broader(disposable_scope):
    found = T.ensure()
    assert set(found) == set(T.ALL_LABELS)
    rows = S._q(f"MATCH (b {{id: $b}})-[:`{V.SKOS_NARROWER}`]->(c) RETURN c.id AS id LIMIT 50",
                {"b": found[T.BROADER]})
    assert {found[t] for t in T.LIFECYCLE} <= {r["id"] for r in rows}
    for t in T.LIFECYCLE:
        (row,) = S._q(f"MATCH (c {{id: $c}})-[:`{V.SKOS_IN_SCHEME}`]->(s) RETURN s.id AS s LIMIT 2",
                      {"c": found[t]})
        assert row["s"] == V.FACET_LIFECYCLE
    again = []
    assert T.ensure(create_fn=lambda *a: again.append(a)) == found
    assert again == [], "a second run creates no concept"


def test_manifest_tag_is_one_concept(disposable_scope):
    found = T.ensure()
    assert [r["id"] for r in _concepts(T.MANIFEST)] == [found[T.MANIFEST]]
    T.ensure()
    assert len(_concepts(T.MANIFEST)) == 1


def test_label_resolved_tag_is_the_preflight_iri(disposable_scope):
    """A tag written by label (ResourceUpdate(tags=...)) resolves to the same
    concept preflight returned (one concept per (facet, label))."""
    found = T.ensure()
    r = json.loads(server.ResourceCreate(source="https://example.com/bf2-tag-probe", title="bf2 tag probe", summary="probe",
                                         scope_id=disposable_scope.id))
    rid = S.full_iri(r["id"])
    u = json.loads(server.ResourceUpdate(rid, expected_version=0, tags=["backfill-construed"]))
    assert "error" not in u, u
    rows = S._q(f"MATCH (n {{id: $id}})-[:`{V.DCTERMS_SUBJECT}`]->(c) RETURN c.id AS id LIMIT 5",
                {"id": rid})
    assert [x["id"] for x in rows] == [found["backfill-construed"]]


# ── coverage read and manifest writer ──────────────────────────────────────

DEC = "c1 body\nDECISION: Use X? => Yes\n"


def _evidence(env):
    from neptune_memory.backfill import coverage, registry
    reg = registry.read(env.project)
    return coverage.read_evidence(env.project, reg)[env.source_key]


def _manifest(env, units, results):
    ents = WG.entries(units, results)
    return env.make().write_manifest(env.run_scope(), ents,
                                     dict(WG.FIELDS, until=units[-1].ref.unit_id))


def test_marker_written_by_label_matches_iri_read(writer_env):
    """G2: the construed marker is the stamp's dcterms:subject, written by
    IRI (the preflight's); the coverage read finds the stamp by id, so a
    label-resolved tag on another Resource is the same concept and is never
    what makes a unit covered."""
    from neptune_memory.backfill import records as R
    env = writer_env
    units = [WG.unit(1, DEC)]
    res = env.make().run(units)
    stamp = S.full_iri(R.stamp_id(res[0].pass_iri))
    rows = S._q(f"MATCH (n {{id: $id}})-[:`{V.DCTERMS_SUBJECT}`]->(c) RETURN c.id AS id LIMIT 5",
                {"id": stamp})
    assert [r["id"] for r in rows] == [env.tags["backfill-construed"]]
    assert [r["id"] for r in _concepts("backfill-construed")] == [env.tags["backfill-construed"]]
    _manifest(env, units, res)
    assert _evidence(env).covered == frozenset({units[0].ref.key})


def test_agent_tag_on_pass_without_chain_is_not_covered(writer_env):
    """R9: a pass tagged backfill-construed by a plain ResourceUpdate, with
    no construal record, claim chain or stamp behind it -> not covered."""
    env = writer_env
    units = [WG.unit(1, DEC)]
    w = env.make()
    (st,) = w.stage(units)
    u = json.loads(server.ResourceUpdate(st.pass_iri, expected_version=1,
                                         tags=["backfill-pass", "backfill-construed"]))
    assert "error" not in u, u
    _manifest(env, units, [st.result])
    ev = _evidence(env)
    assert ev.fetched == 1 and ev.covered == frozenset()


def test_backfill_manifest_reuses_existing_concept(writer_env):
    """F30: a run tags its manifest with the one backfill-manifest concept
    (created by tags.ensure or pre-existing) and creates no second one; the
    gate's manifest read is structural (run scope + registration)."""
    from neptune_memory.backfill import coverage
    env = writer_env
    before = [r["id"] for r in _concepts(T.MANIFEST)]
    assert before == [env.tags[T.MANIFEST]]
    units = [WG.unit(1, DEC)]
    res = env.make().run(units)
    manifest = _manifest(env, units, res)
    assert [r["id"] for r in _concepts(T.MANIFEST)] == before
    # The manifest record (the unit concepts also derive from the registration,
    # so it is read by its id, not by that edge).
    rows = S._q(f"MATCH (m {{id: $m}})-[:`{V.DCTERMS_SUBJECT}`]->(c) RETURN c.id AS c LIMIT 5",
                {"m": manifest})
    assert [r["c"] for r in rows] == before
    assert "subject" not in coverage.MANIFESTS
    assert _evidence(env).manifest is not None
