# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Sidecar fixtures for the v2 writer (G/C tier).

``writer_env`` gives a test, inside its ``disposable_scope``:

* an in-process S3 double (FX-S3, as ``test_bf2_g_body``): the server under
  test runs in this process, so the double replaces the S3 client that
  ``ResourceUpdate(content_body)``, ``graph._upload_resource_to_s3`` and
  ``graph._fetch_content`` use; S3 vector writes are no-ops;
* a pinned session (the writer's ``CreateEntity`` calls mint Interactions);
* the v2 tags (``tags.ensure``), the project's ``harvested`` child scope, a
  contract-2 code registration and run scopes (``memory:contextScope`` -> the
  project), all inside the footprint;
* ``make(mode)``: a ``writer.Writer`` over the real ``GraphStore`` with the
  stub construer (``NM_CONSTRUER_LOG`` counts its calls).
"""
from __future__ import annotations

import hashlib
import io
import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from _bf2 import repo_fixture
from _bf2 import scope as S
from neptune_memory import graph as G
from neptune_memory import server
from neptune_memory.backfill import _stub_construer, construal, records, tags as T, writer
from neptune_memory.backfill.units import Unit, UnitRef

BUCKET = "neptune-memory-local"
RULES = construal.RULE_NO_CHOICE + "\n" + construal.RULE_ONE_DECISION
#: The registration's fetch command; its branch is the local fixture repo's.
CMD = "neptune-memory-fetch code --branch " + repo_fixture.BRANCH + " -- {root}"


class FakeS3:
    """put_object/get_object over a dict, keyed (bucket, key); counts GETs."""

    def __init__(self):
        self.objects = {}
        self.gets = 0
        self.puts = 0

    def put_object(self, Bucket, Key, Body, ContentType=None, **_):
        self.puts += 1
        self.objects[(Bucket, Key)] = Body if isinstance(Body, bytes) else Body.encode()
        return {}

    def get_object(self, Bucket, Key, **_):
        self.gets += 1
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}

    def body(self, uri: str) -> bytes:
        bucket, key = uri[len("s3://"):].split("/", 1)
        return self.objects[(bucket, key)]


class RecordingStore(writer.GraphStore):
    """The real store, recording each write call (tool, payload) in order."""

    def __init__(self):
        super().__init__()
        self.calls = []

    def create(self, doc):
        self.calls.append(("CreateEntity", doc))
        return super().create(doc)

    def update_body(self, pass_iri, body):
        self.calls.append(("ResourceUpdate", {"id": pass_iri}))
        return super().update_body(pass_iri, body)

    def upload_json(self, record_id, name, data):
        self.calls.append(("S3Put", {"record": record_id, "name": name}))
        return super().upload_json(record_id, name, data)

    def resolve_issue(self, issue_iri, position_iri):
        self.calls.append(("IBISResolveIssue", {"issue": issue_iri}))
        return super().resolve_issue(issue_iri, position_iri)

    def decision_create(self, question, answer, issue_iri, scope, attributed_to=None):
        self.calls.append(("DecisionCreate", {"issue": issue_iri, "attributed_to": attributed_to}))
        return super().decision_create(question, answer, issue_iri, scope,
                                       attributed_to=attributed_to)


@dataclass
class WriterEnv:
    scope: object
    s3: FakeS3
    log: Path
    project: str
    harvested: str
    registration: str
    tags: dict
    store: RecordingStore = field(default_factory=RecordingStore)
    source_key: str = "code:pkg"

    def ctx(self, project=None, harvested=None, registration=None, g=0) -> records.Context:
        return records.Context(project=project or self.project,
                               harvested=harvested or self.harvested,
                               registration=registration or self.registration,
                               source_key=self.source_key, tags=self.tags, g=g)

    def make(self, mode="fixed", ctx=None, **kw) -> writer.Writer:
        return writer.Writer(self.store, ctx or self.ctx(),
                             construer=_stub_construer.StubConstruer(mode, log_path=str(self.log)),
                             rules=RULES, **kw)

    def construer_calls(self) -> int:
        return len(self.log.read_text().splitlines()) if self.log.exists() else 0

    def run_scope(self) -> str:
        sid = f"scope/S-{uuid.uuid4().hex[:12]}"
        r = json.loads(server.CreateEntity(json.dumps({
            "@type": "memory:Project", "@id": sid, "rdfs:label": f"run {sid[-6:]}",
            "memory:contextScope": self.project})))
        assert "id" in r, r
        return S.full_iri(sid)

    def child_project(self, name: str) -> tuple:
        """A second output scope inside the footprint, with its harvested child."""
        r = json.loads(server.ScopeCreate(name, kind="project", ensure=True,
                                          parent_scope_id=self.project))
        proj = S.full_iri(r["id"])
        h = json.loads(server.ScopeCreate("harvested", kind="component", ensure=True,
                                          parent_scope_id=proj))
        return proj, S.full_iri(h["id"])


def unit(n: int, text: str, rev: str = None, root: str = "pkg") -> Unit:
    sha = f"{n:040x}"
    return Unit(ref=UnitRef(adapter="code", root_id=root, unit_id=sha, rev=rev or sha),
                canonical_url=f"https://code.example/{root}/commit/{sha}",
                title=f"{root}: change {n}", body=text, complete=True)


def entries(units, results) -> list:
    return [{"key": u.ref.key, "cursor": u.ref.unit_id, "lookback": False,
             "unit": r.unit_iri, "rev": u.ref.rev} for u, r in zip(units, results)]


FIELDS = {"origin": "code", "contiguous": True, "exhausted": True}


def registration(project: str, root: str = "pkg") -> str:
    cmd = CMD.format(root=root)
    doc = {"@type": "memory:SourceRegistration", "@id": f"entity/X-{uuid.uuid4().hex[:12]}",
           "dcterms:title": f"code:{root}", "memory:source_key": f"code:{root}",
           "memory:adapter": "code", "memory:root_id": root, "memory:enabled": True,
           "memory:watermark_kind": "git-sha", "memory:fetch": "builtin",
           "memory:fetch_command": cmd,
           "memory:fetch_command_sha256": hashlib.sha256(cmd.encode()).hexdigest(),
           "dcterms:description": "A source.\nnm-reg v2 | contract=2 | disabled=none",
           "dcterms:isPartOf": project}
    r = json.loads(server.CreateEntity(json.dumps(doc)))
    assert "id" in r, r
    return S.full_iri(doc["@id"])


@pytest.fixture
def writer_env(disposable_scope, monkeypatch, tmp_path):
    s3 = FakeS3()
    monkeypatch.setenv("NEPTUNE_MEMORY_S3_BUCKET", BUCKET)
    monkeypatch.setenv("HOME", str(tmp_path))
    for mod in (G, server):
        monkeypatch.setattr(mod, "_s3_client", lambda: s3, raising=False)
    monkeypatch.setattr(G, "_s3v_put", lambda *a, **k: None)
    monkeypatch.setattr(G, "_generate_abstract", lambda content, *a, **k: content[:200] + "...")
    G.pin_session_id("s-" + uuid.uuid4().hex[:12])
    project = S.full_iri(disposable_scope.id)
    h = json.loads(server.ScopeCreate("harvested", kind="component", ensure=True,
                                      parent_scope_id=project))
    assert "id" in h, h
    env = WriterEnv(scope=disposable_scope, s3=s3, log=tmp_path / "construer.jsonl",
                    project=project, harvested=S.full_iri(h["id"]),
                    registration=registration(project), tags=T.ensure())
    disposable_scope.s3_exists = lambda uri: _exists(s3, uri)
    yield env
    G.pin_session_id(None)


def _exists(s3: FakeS3, uri: str) -> bool:
    try:
        s3.body(uri)
        return True
    except KeyError:
        return False


def count(cypher: str, params: dict) -> int:
    rows = S._q(cypher, params)
    return int(rows[0]["c"]) if rows else 0
