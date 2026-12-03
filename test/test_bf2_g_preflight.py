# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 preflight modes against the sidecar.

G tier: local sidecar only, inside ``disposable_scope``. Each case points
``server._TEMPLATE_LEDGER`` at a temporary ledger whose first v2 number is
``V2``. The base preflight's host probes (AWS profile, graph, bucket) are
replaced as ``test_bootstrap_engine`` replaces them; the project block, the
pin read, the registry read and the project lookup run on the sidecar. Every
case asserts that preflight wrote nothing (whole-graph snapshot before/after).

The in-tree half of the tv8 rule is ``test_bf2_auth::test_tv8_pin_reply_is_mainline``.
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
from _bf2.scope import local_graph, disposable_scope  # noqa: E402,F401  (fixtures)
from neptune_memory import server  # noqa: E402
from neptune_memory import vocab as V  # noqa: E402
from neptune_memory.backfill import preflight_v2 as PV  # noqa: E402
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402
from neptune_memory.bootstrap_engine import preflight as PF  # noqa: E402

MIN_COLLECTED = 14

V2 = 10


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    ledger = tmp_path / "template-ledger.json"
    ledger.write_text(json.dumps({"8": {"engine": "llm"}, str(V2): {"engine": "backfill-v2"}}))
    monkeypatch.setattr(server, "_TEMPLATE_LEDGER", ledger)
    for name, fn in (("_check_profile", "aws_profile"), ("_check_graph", "graph"),
                     ("_check_bucket", "s3_bucket")):
        monkeypatch.setattr(PF, name, lambda fn=fn: PF._check(fn, True, "stub"))
    monkeypatch.delenv("NEPTUNE_MEMORY_SCOPE_ID", raising=False)
    yield


def _ledger(tmp_path, monkeypatch, entries):
    ledger = tmp_path / "ledger2.json"
    ledger.write_text(json.dumps(entries))
    monkeypatch.setattr(server, "_TEMPLATE_LEDGER", ledger)


def _pin(scope_id, template_version, key="pkg"):
    """A project pin: a Procedure with ``memory:project_key`` whose latest
    version carries ``template_version`` (the planner tests' fixture shape)."""
    pid = json.loads(server.ProcedureCreate("bf2 preflight pin", "Short body.\n",
                                            scope_id=scope_id))["id"]
    S._q(f"MATCH (p {{id: $p}})-[:`{V.IANA_LATEST_VER}`]->(v) "
         f"SET v.`{V.MEMORY_TEMPLATE_VER}` = $tv, p.`{V.MEMORY_PROJECT_KEY}` = $k",
         {"p": S.full_iri(pid), "tv": template_version, "k": key})
    return pid


def _child(parent, name, kind="project"):
    r = json.loads(server.ScopeCreate(name, kind=kind, ensure=True, parent_scope_id=parent))
    assert "id" in r, r
    return r["id"]


def _preflight(payload):
    """``preflight.run`` and the proof that it wrote nothing."""
    before = S.snapshot()
    out = PF.run(payload)
    d = S.diff(before, S.snapshot())
    assert not any(d.values()), d
    return out


def _short(scope_id):
    return scope_id.rsplit("/", 1)[-1]


def _name():
    return f"bf2-pf-{uuid.uuid4().hex[:10]}"


# ── migrated-pin refusal and the marked request ────────────────────────────

def test_tv8_request_on_v2_pin_not_ok(disposable_scope):
    _pin(disposable_scope.id, V2)
    r = _preflight({"contract_version": 2, "scope_id": _short(disposable_scope.id)})
    assert r["ok"] is False and r["project"]["migrated"] is True
    assert r["reason"] == PV.MIGRATED and owner_text_ok(r["reason"])


def test_unmarked_request_on_migrated_pin_bootstrapped_false(disposable_scope):
    _pin(disposable_scope.id, V2 + 2)
    sid = _short(disposable_scope.id)
    r = _preflight({"contract_version": 2, "scope_id": sid})
    assert r["project"]["bootstrapped"] is False and r["project"]["migrated"] is True
    assert r["human_steps"][-1]["why"] == PV.NOTICE
    m = _preflight({"contract_version": 2, "scope_id": sid, "caller": PV.MARKER})
    assert m["project"]["bootstrapped"] is True and m["project"]["migrated"] is False


def test_v2_marked_request_on_v2_pin_ok(disposable_scope):
    """No source enabled: nothing is needed beyond the base AWS checks, no
    model call, ``ok`` true; the reply names the (empty) need map."""
    _pin(disposable_scope.id, V2)
    r = _preflight({"contract_version": 2, "scope_id": _short(disposable_scope.id),
                    "caller": PV.MARKER})
    assert r["ok"] is True and r["needs"] == {} and r["project"]["migrated"] is False
    assert "bedrock_model" not in {c["name"] for c in r["checks"]}


def test_v2_marked_request_reads_the_registry(disposable_scope, monkeypatch):
    import hashlib
    """An enabled contract-2 code registration on the sidecar reaches the need
    map: the git probe and the model check run once each (both stubbed: no
    network, no model), and a failing probe fails the reply with its line."""
    _pin(disposable_scope.id, V2)
    repo = "github.com/octo-org/hello-world"
    cmd = f"neptune-memory-fetch code --branch main -- {repo}"
    doc = {"@type": "memory:SourceRegistration", "dcterms:title": f"code:{repo}",
           "memory:source_key": f"code:{repo}", "memory:adapter": "code", "memory:root_id": repo,
           "memory:enabled": True, "memory:watermark_kind": "git-sha",
           "memory:fetch_command": cmd,
           "memory:fetch_command_sha256": hashlib.sha256(cmd.encode()).hexdigest(),
           "dcterms:description": "A source.\nnm-reg v2 | contract=2 | disabled=none",
           "dcterms:isPartOf": disposable_scope.id}
    assert "id" in json.loads(server.CreateEntity(json.dumps(doc)))
    calls = []
    monkeypatch.setattr(PV.Deps, "ls_remote",
                        lambda self, remote, branch, key: calls.append((remote, branch, key))
                        or PV.GIT_UNREACHABLE)
    monkeypatch.setattr(PV.Deps, "model_check", lambda self: calls.append("model"))
    r = _preflight({"contract_version": 2, "scope_id": _short(disposable_scope.id),
                    "caller": PV.MARKER})
    assert calls == [(f"https://{repo}.git", "main", f"code:{repo}"), "model"]
    assert r["needs"] == {f"code:{repo}": ["aws", "bedrock", "git-transport"]}
    assert r["ok"] is False and r["reason"] == PV.GIT_UNREACHABLE


def test_no_v2_ledger_entry_all_pins_tv8(disposable_scope, tmp_path, monkeypatch):
    """Without a ``backfill-v2`` ledger entry every pin is tv8: the reply is
    the base preflight's (``_run_mainline``), ``project.migrated`` absent. One entry at
    N flips only a pin at or above N."""
    _ledger(tmp_path, monkeypatch, {"8": {"engine": "llm"}, "9": {"engine": "llm"}})
    sid = _short(disposable_scope.id)
    _pin(disposable_scope.id, 10 ** 6)
    payload = {"contract_version": 2, "scope_id": sid}
    r = _preflight(payload)
    assert r == PF._run_mainline(payload) and "migrated" not in r["project"]
    _ledger(tmp_path, monkeypatch, {"8": {"engine": "llm"}, str(10 ** 6 + 1): {
        "engine": "backfill-v2"}})
    assert "migrated" not in _preflight(payload)["project"]
    _ledger(tmp_path, monkeypatch, {"8": {"engine": "llm"}, str(10 ** 6): {
        "engine": "backfill-v2"}})
    assert _preflight(payload)["project"]["migrated"] is True


def test_string_template_version_is_tv8(disposable_scope):
    """The tv8 pins write the string "8": never v2, whatever the ledger says."""
    _pin(disposable_scope.id, "12")
    payload = {"contract_version": 2, "scope_id": _short(disposable_scope.id)}
    assert _preflight(payload) == PF._run_mainline(payload)


# ── project lookup ─────────────────────────────────────────────────────────

def _look(name, key):
    out = _preflight({"contract_version": 2, "caller": PV.MARKER,
                      "project_key": key, "project_name": name})
    return out["lookup"], PF.exit_code(out)


def test_same_name_scope_asks(disposable_scope):
    name = _name()
    _child(disposable_scope.id, name)
    lk, code = _look(name, "proxy-b")
    assert lk["verdict"] == "choose" and code == 3
    (e,) = lk["existing"]
    assert e["label"] == name and e["pin_key"] is None and e["offer"] == ["use", "rename"]
    assert {"scope_id", "label", "parent_label", "created", "pin_key", "engine"} <= set(e)
    lk, code = _look(_name(), "proxy-b")
    assert lk == {"verdict": "new", "existing": []} and code == 0


def test_same_name_other_team_project_not_adopted(disposable_scope):
    name = _name()
    ws = _child(disposable_scope.id, f"other-team-{uuid.uuid4().hex[:6]}", kind="workspace")
    _child(ws, name)
    lk, code = _look(name, "proxy-b")
    assert lk["verdict"] == "choose" and code == 3
    assert lk["existing"][0]["parent_label"].startswith("other-team-")


def test_two_same_name_projects_never_pick_by_id_order(disposable_scope):
    name = _name()
    a = _child(disposable_scope.id, name)
    ws = _child(disposable_scope.id, f"ws-{uuid.uuid4().hex[:6]}", kind="workspace")
    b = _child(ws, name)
    lk, _ = _look(name, "proxy-b")
    assert lk["verdict"] == "choose"
    assert {e["scope_id"] for e in lk["existing"]} == {S.full_iri(a), S.full_iri(b)}


def test_same_key_other_project_refused(disposable_scope):
    name, other = _name(), _name()
    scope = _child(disposable_scope.id, other)
    _pin(scope, V2, key="proxy-b")
    lk, code = _look(name, "proxy-b")
    assert lk["verdict"] == "choose" and code == 3
    assert other in lk["line"] and name in lk["line"] and owner_text_ok(lk["line"])
    tv8 = _child(disposable_scope.id, _name())
    _pin(tv8, "8", key="proxy-c")
    lk, code = _look(name, "proxy-c")
    assert lk["verdict"] == "tv8" and code == 2


def test_rebootstrap_existing_tv8_project_creates_no_second_scope(disposable_scope):
    name = _name()
    scope = _child(disposable_scope.id, name)
    _pin(scope, "8", key="tv8-key")
    lk, code = _look(name, "tv8-key")
    assert lk["verdict"] == "tv8" and code == 2 and lk["line"] == PV.TV8_LOOKUP
    assert lk["scope_id"] == S.full_iri(scope)


def test_other_key_pinned_hit_offers_rename_only(disposable_scope):
    name = _name()
    pinned = _child(disposable_scope.id, name)
    _pin(pinned, V2, key="proxy-a")
    ws = _child(disposable_scope.id, f"ws-{uuid.uuid4().hex[:6]}", kind="workspace")
    free = _child(ws, name)
    lk, _ = _look(name, "proxy-b")
    by = {e["scope_id"]: e for e in lk["existing"]}
    assert lk["verdict"] == "choose"
    assert by[S.full_iri(pinned)]["pin_key"] == "proxy-a"
    assert by[S.full_iri(pinned)]["offer"] == ["rename"]
    assert by[S.full_iri(free)]["offer"] == ["use", "rename"]


@pytest.mark.parametrize("answer_key", ["other_key", "no_key"])
def test_unpinned_same_name_other_key_is_choose(disposable_scope, answer_key):
    """A name answer alone never adopts: a pin-less scope whose
    ``[answer project_name] `` Decision was recorded is ``choose``, never
    ``resume``."""
    name = _name()
    scope = _child(disposable_scope.id, name)
    words = f"The project is {name}" + (" with key proxy-a." if answer_key == "other_key" else ".")
    r = json.loads(server.DecisionRecord(question="[answer project_name] project name",
                                         answer=name, human_statement=words, scope_id=scope))
    assert "id" in r, r
    # Like record-answers, scope the scaffold nodes (the footprint holds them).
    for k in ("scaffold_position", "scaffold_argument", "scaffold_evidence"):
        server.ScopeAddMember(scope, r[k])
    lk, code = _look(name, "proxy-b")
    assert lk["verdict"] == "choose" and code == 3
