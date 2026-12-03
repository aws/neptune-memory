# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 ``pin`` against the sidecar (test plan §3.34, design R16, R12).

G tier: local sidecar only, inside ``disposable_scope``. Each case points
``pin.LEDGER``/``pin.PROCEDURES`` and ``server._TEMPLATE_LEDGER`` at a
temporary ledger and template whose v2 number is 10, so it does not depend
on the shipped template.

The rows over the shipped v2 template's own text (no report_channel, under
4 KB with ``engine_key``, worst-case parameters) point the three paths
back at the committed files.

Not covered here: the S3 read-back mismatch row needs a body
over the tiering threshold, which pin refuses.
"""
import argparse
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
from neptune_memory.backfill import answers as A  # noqa: E402
from neptune_memory.backfill import cli  # noqa: E402
from neptune_memory.backfill import pin as P  # noqa: E402
from neptune_memory.bootstrap_engine import pinning  # noqa: E402

#: 11 collected; the S3 read-back row is not covered yet.
MIN_COLLECTED = 11

#: The committed ledger and templates (the autouse fixture repoints them).
SHIPPED = (P.LEDGER, P.PROCEDURES, server._TEMPLATE_LEDGER)
STOP_LINE = "Stop: this project needs a newer NeptuneMemory on this computer."
ENGINE_KEY_DESC = "set by neptune-memory-backfill; never fill it by hand"
#: integrations/kirocrew/nmcore ``_TEMPLATE_VERSION_RE``, re-stated.
TEMPLATE_VERSION_RE = re.compile(r"^template_version:\s*(\S+)", re.MULTILINE)
LONGEST_KEY = "p" + "k" * 48

RULES = ("```construal-rules nm-norun reason=model-prompt\n"
         "Record only decisions the unit states.\n```\n")
TEMPLATE = ("Stop: this project needs a newer NeptuneMemory on this computer.\n---\n"
            "project_key: {{project_key}}\nscope: {{scope_id}}\n"
            "template_version: {{template_version}}\n" + RULES)
WORDS = "Yes, start the backfill for this project."


def _write(tmp_path, monkeypatch, text):
    (tmp_path / "t.md").write_text(text)
    ledger = tmp_path / "template-ledger.json"
    ledger.write_text(json.dumps({"8": {"engine": "llm"}, "10": {
        "engine": "backfill-v2", "file": "t.md",
        "sha256": hashlib.sha256(text.encode()).hexdigest()}}))
    monkeypatch.setattr(P, "LEDGER", ledger)
    monkeypatch.setattr(P, "PROCEDURES", tmp_path)
    monkeypatch.setattr(server, "_TEMPLATE_LEDGER", ledger)


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("NEPTUNE_TASK_ID", raising=False)
    G.pin_session_id("s-" + uuid.uuid4().hex[:12])
    _write(tmp_path, monkeypatch, TEMPLATE)
    yield
    G.pin_session_id(None)


def _pin(scope_id):
    ctx = cli.Context(verb="pin", args=argparse.Namespace(scope=scope_id.rsplit("/", 1)[-1]),
                      scope_iri=scope_id, environ={}, extra=["--project-key", "pkg"],
                      out=sys.stdout)
    return P.handler(ctx)


def _procedures(scope_id):
    return S._q(f"MATCH (p:`{V.MEMORY_PROCEDURE}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
                f"RETURN p.id AS id LIMIT 5", {"sid": scope_id})


def _yes(scope_id):
    A.record(scope_id, "start", "yes", WORDS)


def test_version_and_digest_written(disposable_scope):
    _yes(disposable_scope.id)
    assert _pin(disposable_scope.id) == cli.OK
    st = pinning.project_state(disposable_scope.id.rsplit("/", 1)[-1])
    assert st["pinned"] and st["version_present"] and st["project_key"] == "pkg"
    assert st["template_digest"] == hashlib.sha256(TEMPLATE.encode()).hexdigest()
    ps = P.state(disposable_scope.id)
    assert ps.v2 and ps.template_version == 10 and isinstance(ps.template_version, int)


def test_readback_byte_equal(disposable_scope):
    _yes(disposable_scope.id)
    _pin(disposable_scope.id)
    body = json.loads(server.ProcedureGet(P.procedure_id(disposable_scope.id)))["body"]
    assert body == P.render(TEMPLATE, project_key="pkg", scope_iri=disposable_scope.id,
                            template_version=10)


def test_idempotent_repin(disposable_scope):
    _yes(disposable_scope.id)
    _pin(disposable_scope.id)
    v1 = json.loads(server.ProcedureGet(P.procedure_id(disposable_scope.id)))["current_version"]
    assert _pin(disposable_scope.id) == cli.OK
    v2 = json.loads(server.ProcedureGet(P.procedure_id(disposable_scope.id)))["current_version"]
    assert v1 == v2 == 1 and len(_procedures(disposable_scope.id)) == 1


def test_pin_decision_recorded(disposable_scope):
    _yes(disposable_scope.id)
    _pin(disposable_scope.id)
    rows = S._q(f"MATCH (d:`{V.MEMORY_DECISION}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
                f"WHERE d.`{V.MEMORY_QUESTION}` = $q RETURN d.id AS id LIMIT 5",
                {"sid": disposable_scope.id, "q": P.QUESTION})
    (d,) = rows
    (sc,) = S._q(A.SCAFFOLD, {"did": d["id"]})
    assert sc["words"] == WORDS
    n = S._q(f"UNWIND $ids AS i MATCH (x {{id: i}})-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
             f"RETURN count(x) AS c", {"ids": [d["id"], sc["issue"], sc["position"],
                                                sc["argument"], sc["evidence"]],
                                       "sid": disposable_scope.id})
    assert n[0]["c"] == 5


def test_pin_refuses_without_yes_consent(disposable_scope):
    assert _pin(disposable_scope.id) == cli.REFUSED
    assert _procedures(disposable_scope.id) == []
    A.record(disposable_scope.id, "start", "no", WORDS)
    assert _pin(disposable_scope.id) == cli.REFUSED and _procedures(disposable_scope.id) == []


def test_oc6_leftover_placeholder_refused(disposable_scope, tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch, TEMPLATE + "channel: {{report_channel}}\n")
    _yes(disposable_scope.id)
    assert _pin(disposable_scope.id) == cli.REFUSED and _procedures(disposable_scope.id) == []


def test_pin_refuses_body_without_construal_rules(disposable_scope, tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch, TEMPLATE.replace(RULES, ""))
    _yes(disposable_scope.id)
    assert _pin(disposable_scope.id) == cli.ERROR and _procedures(disposable_scope.id) == []


# ── the shipped v2 template (test plan §3.0 / R16 / R42) ──────────────────

def _shipped(monkeypatch):
    ledger, procedures, server_ledger = SHIPPED
    monkeypatch.setattr(P, "LEDGER", ledger)
    monkeypatch.setattr(P, "PROCEDURES", procedures)
    monkeypatch.setattr(server, "_TEMPLATE_LEDGER", server_ledger)
    entries = json.loads(ledger.read_text(encoding="utf-8"))
    # The newest v2 entry is the template pin uses (key 10 stays as the
    # first v2 number).
    tv, entry = max(((int(k), e) for k, e in entries.items() if e.get("engine") == P.ENGINE),
                    key=lambda te: te[0])
    return tv, (procedures / entry["file"]).read_text(encoding="utf-8")


def _pin_key(scope_id, key):
    ctx = cli.Context(verb="pin", args=argparse.Namespace(scope=scope_id.rsplit("/", 1)[-1]),
                      scope_iri=scope_id, environ={}, extra=["--project-key", key],
                      out=sys.stdout)
    return P.handler(ctx)


def _stored(scope_id):
    return json.loads(server.ProcedureGet(P.procedure_id(scope_id)))["body"]


def _versions(scope_id):
    rows = S._q(f"MATCH (v:`{V.MEMORY_PROC_VER}`)-[:`{V.IANA_VER_HISTORY}`]->"
                f"(p)-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) RETURN count(v) AS c",
                {"sid": scope_id})
    return rows[0]["c"] if rows else 0


def test_v2_template_has_no_report_channel(disposable_scope, monkeypatch):
    """PC M-PINCHAN, M-LEDGER: the shipped v2 template's config block and
    Parameters carry no ``report_channel``; the pinned body carries none and
    its ``template_version:`` line, read with the app's regex, is the int ledger
    key whose sha matches the template. (The interview.json half of this row
    waits for interview.json, which does not exist yet.)"""
    tv, text = _shipped(monkeypatch)
    assert "report_channel" not in text
    _yes(disposable_scope.id)
    assert _pin(disposable_scope.id) == cli.OK
    body = _stored(disposable_scope.id)
    assert "report_channel" not in body
    m = TEMPLATE_VERSION_RE.search(body)
    assert m and int(m.group(1)) == tv
    assert P.state(disposable_scope.id).template_version == tv


def test_v2_body_under_4kb_with_required_param(disposable_scope, monkeypatch):
    """F15, G9: the pinned body is under 4096 bytes, its first line is
    the stop line, it declares ``engine_key`` required with its fixed
    description; on this server ``ProcedureRun(inputs={})`` is refused by the v2
    planner (0 tasks) and with the key ``step`` passes it is planned."""
    from neptune_memory.backfill import runs
    from neptune_memory.decompose import _parse_signature_params
    _shipped(monkeypatch)
    monkeypatch.setenv("NEPTUNE_MEMORY_DECOMPOSE_AWAIT_TIMEOUT", "1")
    sid = disposable_scope.id
    key = "code:github.com/example/bf2-pin"
    doc = {"@type": "memory:SourceRegistration", "dcterms:title": key,
           "memory:source_key": key, "memory:adapter": "code",
           "memory:root_id": key.split(":", 1)[1],
           "memory:enabled": True, "memory:watermark_kind": "git-sha",
           "dcterms:description": "A source.\nnm-reg v2 | contract=2 | disabled=none",
           "dcterms:isPartOf": sid}
    assert "id" in json.loads(server.CreateEntity(json.dumps(doc)))
    _yes(sid)
    assert _pin(sid) == cli.OK
    body = _stored(sid)
    assert len(body.encode("utf-8")) < P.MAX_BODY_BYTES
    assert body.splitlines()[0] == STOP_LINE
    (ek,) = [p for p in _parse_signature_params(body) if p["name"] == "engine_key"]
    assert ek["required"] and ek["description"] == ENGINE_KEY_DESC
    pid = S.full_iri(P.procedure_id(sid))

    def tasks(key):
        rs = S.full_iri("scope/S-" + runs.run_scope_hex(pid, S.full_iri(sid), key))
        return S._q(f"MATCH (t:`{V.MEMORY_TASK}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(r {{id: $r}}) "
                    f"RETURN t.`{V.DCTERMS_TITLE}` AS title LIMIT 10", {"r": rs})

    try:
        r = json.loads(server.ProcedureRun(procedure_id=pid, scope_id=sid, inputs={},
                                           run_key="old"))
        assert r.get("error") == server._V2_ENGINE_KEY_WORDS, r
        assert tasks("old") == []
        digest = P.state(sid).template_digest
        r = json.loads(server.ProcedureRun(procedure_id=pid, scope_id=sid, run_key="initial",
                                           inputs={"engine_key": P.engine_key(sid, digest)}))
        assert "error" not in r, r
        assert sorted(t["title"] for t in tasks("initial")) == [
            "DECOMPOSE: Backfill pkg", f"backfill-v2 gate: {key}", f"backfill-v2 work: {key}"]
    finally:
        disposable_scope.release_dispatch()


def test_render_with_max_params_under_threshold(disposable_scope, tmp_path, monkeypatch):
    """G15: the longest project key ``pin`` accepts pins the shipped
    template under the tiering threshold (also checked for a 12-hex scope id);
    a fixture template one byte over at that worst case is refused with a
    plain line and writes 0 ProcedureVersions."""
    tv, text = _shipped(monkeypatch)
    wide = "https://g.example/scope/S-0000456789ab"
    worst = P.render(text, project_key=LONGEST_KEY, scope_iri=wide, template_version=tv)
    assert len(worst.encode("utf-8")) < P.MAX_BODY_BYTES
    sid = disposable_scope.id
    _yes(sid)
    assert _pin_key(sid, LONGEST_KEY) == cli.OK
    assert len(_stored(sid).encode("utf-8")) < P.MAX_BODY_BYTES
    before = _versions(sid)
    assert before == 1
    over = text + "x" * (P.MAX_BODY_BYTES - len(worst.encode("utf-8")))
    _write(tmp_path, monkeypatch, over)
    assert _pin_key(sid, LONGEST_KEY) == cli.ERROR
    assert _versions(sid) == before


# ── no pin inside, or above, another backfill project ───────────────────
# ``registry.NESTED`` runs
# on the sidecar here: siblings pin, a scope two hops below a pinned one and
# the scope that holds a pinned one are refused with nothing written, and a
# project's own pin never counts.

def _scope(parent, kind="project"):
    name = f"bf2-nest-{uuid.uuid4().hex[:8]}"
    r = json.loads(server.ScopeCreate(name, kind=kind, ensure=True, parent_scope_id=parent))
    assert "id" in r, r
    return S.full_iri(r["id"]), name


def test_nested_pins_refused_siblings_and_self_allowed(disposable_scope, capsys):
    from neptune_memory.backfill import register as RG
    from neptune_memory.backfill import registry as R
    ws, _ = _scope(disposable_scope.id, kind="workspace")
    a, a_name = _scope(ws)
    b, _ = _scope(ws)
    for s in (a, b):
        _yes(s)
        assert _pin(s) == cli.OK                           # siblings: both pin
    assert _pin(a) == cli.OK                               # its own pin never counts
    assert R.nested_project(a) is None and R.nested_project(b) is None
    hit = R.nested_project(ws)
    assert hit["relation"] == "contains" and hit["scope_id"] in (a, b)
    assert hit["scope_id"] == min(a, b)                    # ORDER BY, LIMIT 1 per arm

    comp, _ = _scope(a, kind="component")
    deep, _ = _scope(comp)                                 # two hops below a
    assert R.nested_project(deep) == {"relation": "inside", "scope_id": a, "label": a_name,
                                      "project_key": "pkg", "self_project": False}
    capsys.readouterr()
    for s, want in ((deep, R.nested_line(R.nested_project(deep), pinned=False)),
                    (ws, R.nested_line(hit, pinned=False))):
        _yes(s)
        before = S.snapshot()
        assert _pin(s) == cli.NEEDS_PERSON
        d = S.diff(before, S.snapshot())
        assert not any(d.values()), d                      # refused before any write
        assert capsys.readouterr().out.strip() == want
        assert _procedures(s) == []
    assert f'"{a_name}"' in R.nested_line(R.nested_project(deep))
    # A memory:Project with a registration of its own and no pin is
    # a backfill project too (the bootstrap registers before it pins); a
    # Component holding a registration below its project is not.
    x, x_name = _scope(a)
    for s, key in ((x, "code:github.com/example/bf2-nest-x"),
                   (comp, "code:github.com/example/bf2-nest-c")):
        cmd = f"neptune-memory-fetch code --branch main -- {key.split(':', 1)[1]}"
        got = json.loads(server.CreateEntity(json.dumps({
            "@type": "memory:SourceRegistration", "@id": RG.registration_id(s, key),
            "dcterms:title": key, "memory:source_key": key, "memory:adapter": "code",
            "memory:root_id": key.split(":", 1)[1], "memory:enabled": True,
            "memory:watermark_kind": "git-sha", "memory:fetch": "builtin",
            "memory:fetch_command": cmd, "memory:fetch_command_sha256": R.command_sha(cmd),
            "dcterms:description": "bf2 nesting row", "dcterms:isPartOf": s})))
        assert "error" not in got, got
    assert R.nested_project(a) == {"relation": "contains", "scope_id": x, "label": x_name,
                                   "project_key": None, "self_project": True}
    assert R.nested_project(x)["scope_id"] == a and R.nested_project(x)["self_project"] is True
    assert R.nested_project(deep)["scope_id"] == a                 # the component is no project
    # The two sibling pins wrote their own local status files; the teardown
    # allows only the disposable scope's, so this row removes the ones it made,
    # each with its lock sidecar (local_status._file_lock).
    from neptune_memory.backfill import local_status
    for s in (a, b):
        p = local_status.path(s)
        p.unlink()
        p.with_name(f"{p.name}.lock").unlink()
