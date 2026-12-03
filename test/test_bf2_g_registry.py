# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 registry dual reader and write shape 2 against the sidecar
(test plan §3.32, design R11, R41).

G tier: local sidecar only, inside ``disposable_scope``.

Not covered here: the rows over the ``register`` and
``migrate-project`` verbs (shipped update, register-created node,
private channel, strict-reader gate, DecisionRecord, branch switch, reader
read set) are tested with those verbs.
"""
import hashlib
import json
import re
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
from neptune_memory.backfill import write_shapes as WS  # noqa: E402
from neptune_memory.bootstrap_engine import sources as legacy  # noqa: E402

# Plan §3.32 MIN 10: 2 catalog rows land here, 8 are lowered; plus 3 rows.
MIN_COLLECTED = 8

# What register writes (fetchers.code.canonical_fetch_command), as literals.
ROOT = "github.com/example/pkg"
KEY = f"code:{ROOT}"
C1 = f"neptune-memory-fetch code --branch main -- {ROOT}"
C2 = f"neptune-memory-fetch code --branch release -- {ROOT}"
LINE = f"Code source {ROOT}.\nnm-reg v2 | contract=2 | disabled=none"


@pytest.fixture(autouse=True)
def _session():
    G.pin_session_id("s-" + uuid.uuid4().hex[:12])
    yield
    G.pin_session_id(None)


def _sha(c):
    return hashlib.sha256(c.encode()).hexdigest()


def _reg(scope_id, *, tagged=True, cmd=C1, sha=None, key=KEY):
    doc = {"@type": "memory:SourceRegistration", "dcterms:title": key,
           "memory:source_key": key, "memory:adapter": "code",
           "memory:root_id": key.split(":", 1)[1], "memory:enabled": True,
           "memory:watermark_kind": "git-sha", "memory:fetch": "builtin",
           "memory:fetch_command": cmd, "memory:fetch_command_sha256": sha or _sha(cmd),
           "dcterms:description": LINE if tagged else f"Code source {ROOT}.",
           "dcterms:isPartOf": scope_id}
    r = json.loads(server.CreateEntity(json.dumps(doc)))
    assert "id" in r, r
    return S.full_iri(r["id"])


def _props(rid):
    (row,) = S._q(f"MATCH (w {{id: $id}}) RETURN w.`{V.MEMORY_FETCH_COMMAND}` AS cmd, "
                  f"w.`{V.MEMORY_FETCH_CMD_SHA}` AS sha, w.`{V.DCTERMS_MODIFIED}` AS modified "
                  f"LIMIT 1", {"id": rid})
    return row


def test_untagged_needs_migration_line(disposable_scope):
    _reg(disposable_scope.id, tagged=False)
    reg = R.read(disposable_scope.id)
    want_ok, want_bad = legacy.read_registry(disposable_scope.id)
    assert [s["source_key"] for s in reg.sources] == [s["source_key"] for s in want_ok]
    assert not want_bad and not reg.malformed
    assert [l for l in reg.lines() if re.search(r"(?i)needs migration", l)] == \
        [f"{KEY}: needs migration to the new backfill"]


def test_tagged_registration_read_strictly(disposable_scope):
    _reg(disposable_scope.id, sha="0" * 64)
    reg = R.read(disposable_scope.id)
    assert not reg.sources
    assert re.search(r"(?i)changed since it was approved", reg.malformed[0]["reason"])


def test_update_sets_sha_in_same_statement(disposable_scope, monkeypatch):
    seen = []
    real = server.audit_write

    def spy(op, req, res, **kw):
        seen.append((op, req))
        return real(op, req, res, **kw)

    monkeypatch.setattr(server, "audit_write", spy)
    rid = _reg(disposable_scope.id)
    assert R.update_fields(reg_iri=rid, expected_sha=_sha(C1), fetch_command=C2,
                           enabled=True, description=LINE) == 1
    gq = [r["cypher"] for op, r in seen if op == "GraphQuery"]
    assert gq == [WS.REGISTRATION_FIELDS.cypher]
    assert f"`{V.MEMORY_FETCH_COMMAND}` = $cmd" in gq[0] and f"`{V.MEMORY_FETCH_CMD_SHA}` = $sha" in gq[0]
    p = _props(rid)
    assert p["cmd"] == C2 and p["sha"] == _sha(C2)
    (s,) = R.read(disposable_scope.id).sources
    assert s["fetch_command"] == C2


def test_update_stamps_modified_and_influenced_by(disposable_scope):
    rid = _reg(disposable_scope.id)
    R.update_fields(reg_iri=rid, expected_sha=_sha(C1), fetch_command=C2, enabled=True,
                    description=LINE)
    assert _props(rid)["modified"]
    rows = S._q(f"MATCH (w {{id: $id}})-[:`{V.PROV_INFLUENCED_BY}`]->(i:`{V.MEMORY_INTERACTION}`)"
                f"-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) RETURN i.id AS iid LIMIT 5",
                {"id": rid, "sid": G._get_session_id()})
    assert len(rows) == 1


def test_update_lost_cas_writes_nothing(disposable_scope):
    rid = _reg(disposable_scope.id)
    with pytest.raises(R.RegistrationChanged):
        R.update_fields(reg_iri=rid, expected_sha="0" * 64, fetch_command=C2, enabled=True,
                        description=LINE)
    p = _props(rid)
    assert p["cmd"] == C1 and p["sha"] == _sha(C1)
    assert S._q(f"MATCH (w {{id: $id}})-[:`{V.PROV_INFLUENCED_BY}`]->(i) RETURN i.id AS i LIMIT 5",
                {"id": rid}) == []


# ── the register verb ──────────────────────────────────────────────────────

import argparse  # noqa: E402

from neptune_memory.backfill import answers as A  # noqa: E402
from neptune_memory.backfill import cli  # noqa: E402
from neptune_memory.backfill import nm_lines  # noqa: E402
from neptune_memory.backfill import register as RG  # noqa: E402

WORDS = "Yes, read the pkg repository the standard way."


@pytest.fixture
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))


class _OfflineDeps(RG.Deps):
    """The real register deps without the GitHub reads: the repository is
    taken as readable and its default branch is ``main``."""

    def check_root(self, adapter, key, root, cmd):
        return None

    def default_branch(self, root, remote=None):
        return "main", None


def _register(scope_id, *extra):
    ctx = cli.Context(verb="register", args=argparse.Namespace(scope=scope_id.rsplit("/", 1)[-1]),
                      scope_iri=scope_id, environ={},
                      extra=["--adapter", "code", "--root", ROOT, *extra], out=sys.stdout)
    return RG.handler(ctx, deps=_OfflineDeps())


def _confirm_reader(scope_id):
    A.record(scope_id, "reader_code", "yes", WORDS)


def _decisions(scope_id, prefix):
    return S._q(f"MATCH (d:`{V.MEMORY_DECISION}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
                f"WHERE d.`{V.MEMORY_QUESTION}` STARTS WITH $p RETURN d.id AS id LIMIT 5",
                {"sid": scope_id, "p": prefix})


def test_register_creates_tagged_node(disposable_scope, _home):
    _confirm_reader(disposable_scope.id)
    assert _register(disposable_scope.id) == cli.OK
    rid = S.full_iri(RG.registration_id(disposable_scope.id, KEY))
    (row,) = S._q(f"MATCH (w {{id: $id}}) RETURN labels(w) AS labels, "
                  f"w.`{V.DCTERMS_DESC}` AS d LIMIT 1", {"id": rid})
    assert set(row["labels"]) == {V.MEMORY_SOURCE_REGISTRATION}
    assert nm_lines.parse(row["d"]).fields["contract"] == "2"
    assert _props(rid)["sha"] == _sha(C1)
    (s,) = R.read(disposable_scope.id).sources
    assert s["contract"] == 2 and s["fetch_command"] == C1
    # A replay writes nothing new.
    assert _register(disposable_scope.id) == cli.OK
    assert len(R.read(disposable_scope.id).sources) == 1


def test_shipped_update_keeps_integrity(disposable_scope, _home, tmp_path):
    _confirm_reader(disposable_scope.id)
    _register(disposable_scope.id)
    f = tmp_path / "a.json"
    f.write_text(json.dumps({"answer": "yes", "human_statement": WORDS}))
    assert _register(disposable_scope.id, "--branch", "release", "--update",
                     "--answer-file", str(f)) == cli.OK
    # registry-list lists it valid (its sha check passed) with the new command.
    ok, bad = legacy.read_registry(disposable_scope.id)
    assert not bad and [s["fetch_command"] for s in ok] == [C2]
    assert _props(S.full_iri(RG.registration_id(disposable_scope.id, KEY)))["sha"] == _sha(C2)


def test_update_records_by_and_decision(disposable_scope, _home, tmp_path, monkeypatch):
    _confirm_reader(disposable_scope.id)
    _register(disposable_scope.id)
    f = tmp_path / "a.json"
    f.write_text(json.dumps({"answer": "yes", "human_statement": WORDS}))
    _register(disposable_scope.id, "--branch", "release", "--update", "--answer-file", str(f))
    rid = S.full_iri(RG.registration_id(disposable_scope.id, KEY))
    assert _props(rid)["modified"]
    assert len(S._q(f"MATCH (w {{id: $id}})-[:`{V.PROV_INFLUENCED_BY}`]->(i)-[:`{V.DCTERMS_IS_PART_OF}`]"
                    f"->(s {{id: $sid}}) RETURN i.id AS i LIMIT 5",
                    {"id": rid, "sid": G._get_session_id()})) == 1
    (dec,) = _decisions(disposable_scope.id, f"How is the source {KEY} read?")
    (sc,) = S._q(A.SCAFFOLD, {"did": dec["id"]})
    assert sc["words"] == WORDS
    for nid in (sc["issue"], sc["position"], sc["argument"], sc["evidence"]):
        assert S._q(f"MATCH (n {{id: $n}})-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
                    f"RETURN n.id AS n LIMIT 1", {"n": nid, "sid": disposable_scope.id})
    # Without the session file the verb refuses and writes nothing.
    monkeypatch.setattr(A, "session_id", lambda: None)
    assert _register(disposable_scope.id, "--branch", "other", "--update",
                     "--answer-file", str(f)) == cli.ERROR
    assert _props(rid)["cmd"] == C2
