# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 registry dual reader (design R11, R41), the write shapes, and
the ``register`` verb.

U tier: rows are fed to the pure classifier; shape 2 runs against a recorder.
A registration whose description ends in an ``nm-reg v2 | contract=2 | ...``
line is read strictly; any other ("untagged") registration gets exactly the
verdict ``registry-list`` gives today, plus one "needs migration" line.

``test_report_lists_by_key_with_reason`` covers the report-emit text;
``test_status_red_when_enabled_malformed`` is the status verb's. Every
``register`` row is hermetic: the GitHub checks and the default-branch lookup
are answered by the fakes, never the network.
"""
import ast
import hashlib
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from neptune_memory import vocab as V  # noqa: E402
from neptune_memory.backfill import registry as R  # noqa: E402
from neptune_memory.backfill import write_shapes as WS  # noqa: E402
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402
from neptune_memory.bootstrap_engine import sources as legacy  # noqa: E402
from neptune_memory.ia_schema import allowed_properties  # noqa: E402

MIN_COLLECTED = 181

#: The GitHub repository the register rows use, and its source key.
REPO = "github.com/example/pkg"
KEY = f"code:{REPO}"
# The stored command is what register writes (fetchers.code.canonical_fetch_command).
# The strings are literals here;
# test_bf2_watermark::test_registry_reads_the_canonical_code_command pins the
# form to the fetcher.
CMD = f"neptune-memory-fetch code --branch main -- {REPO}"
SHA = hashlib.sha256(CMD.encode()).hexdigest()
LINE = "nm-reg v2 | contract=2 | disabled=none"
FREE_TEXT_KINDS = ["commit-sha", "git-commit", "commit_committer_iso8601", "commit-date",
                   "iso8601-updated", "issue_updated_at", "pull_request_last_fetch_at",
                   "issue updatedAt (ISO 8601 UTC); absent = read from the beginning"]


def _row(tagged=True, **over):
    r = {"id": "https://g.example/entity/X-a", "source_key": KEY, "adapter": "code",
         "root_id": REPO, "enabled": True, "watermark": None, "watermark_kind": "git-sha",
         "checked_at": None, "fetch": "builtin", "fetch_command": CMD,
         "fetch_command_sha256": SHA,
         "description": f"Code source pkg.\n{LINE}" if tagged else "Code source pkg."}
    r.update(over)
    return r


def _one(row):
    return R.classify([row])


def _reason(reg):
    (m,) = reg.malformed
    return m["reason"]


def test_tagged_valid():
    reg = _one(_row())
    assert [s["source_key"] for s in reg.sources] == ["code:github.com/example/pkg"] and not reg.malformed
    assert reg.sources[0]["contract"] == 2 and reg.needs_migration == []


def test_tagged_sha_removed():
    reg = _one(_row(fetch_command_sha256=None))
    assert not reg.sources and re.search(r"(?i)integrity record missing", _reason(reg))


def test_tagged_sha_mismatch():
    reg = _one(_row(fetch_command_sha256="0" * 64))
    assert re.search(r"(?i)changed since it was approved", _reason(reg))


def test_tagged_enabled_string():
    reg = _one(_row(enabled="true"))
    assert re.search(r"(?i)switched on.*not a yes/no", _reason(reg))


_LEGACY = {"valid": {}, "sha_removed": {"fetch_command_sha256": None},
           "mismatch": {"fetch_command_sha256": "0" * 64}, "enabled_string": {"enabled": "true"}}


@pytest.mark.parametrize("case", sorted(_LEGACY))
def test_untagged_legacy(case):
    row = _row(tagged=False, **_LEGACY[case])
    reg = _one(row)
    want_sources, want_bad = legacy.classify_rows([row])
    assert [s["source_key"] for s in reg.sources] == [s["source_key"] for s in want_sources]
    assert [m["problems"] for m in reg.malformed] == [m["problems"] for m in want_bad]
    lines = [l for l in reg.lines() if re.search(r"(?i)needs migration", l)]
    assert len(lines) == 1 and "code:github.com/example/pkg" in lines[0]


def test_source_key_equals_adapter_root():
    assert _one(_row(source_key="code:github.com/example/other")).malformed


def test_adapter_regex():
    assert _one(_row(adapter="Code", source_key="Code:pkg")).malformed


def test_disabled_reason_line():
    reg = _one(_row(description="x\nnm-reg v2 | contract=2 | disabled=server-unwired | private=false"))
    (s,) = reg.sources
    assert s["disabled"] == "server-unwired" and s["private"] is False
    assert R.plannable(reg) == []
    assert _one(_row(description="x\nnm-reg v2 | contract=2 | disabled=bogus")).malformed


def test_sha_over_canonical_command():
    assert R.command_sha(CMD) == hashlib.sha256(CMD.encode()).hexdigest()


@pytest.mark.parametrize("kind", FREE_TEXT_KINDS)
def test_untagged_free_text_kind_reads_as_today(kind):
    row = _row(tagged=False, watermark_kind=kind)
    reg = _one(row)
    want, bad = legacy.classify_rows([row])
    assert len(reg.sources) == len(want) == 1 and not reg.malformed and not bad
    assert any(re.search(r"(?i)needs migration", l) for l in reg.lines())
    strict = _one(_row(watermark_kind=kind))
    assert re.search(r"(?i)unknown (watermark )?kind", _reason(strict))


def test_unapproved_builtin_source_refused_plain():
    """owner_text::test_refusal_plain's subject: a builtin source with no
    approved command (design R13)."""
    reg = _one(_row(fetch_command=None, fetch_command_sha256=None))
    assert re.search(r"(?i)not approved|no approved way to read", _reason(reg))


def test_command_selects_run_path_not_fetch_flag():
    """The presence of fetch_command, not fetch='builtin', selects
    the command path, so its integrity is checked either way."""
    reg = _one(_row(fetch=None, fetch_command_sha256="0" * 64))
    assert re.search(r"(?i)changed since it was approved", _reason(reg))


def test_old_nm_reg_line_fails_closed():
    reg = _one(_row(description="x\nnm-reg v1 | disabled=none"))
    assert reg.malformed and not reg.sources


def test_duplicate_key_across_contracts_is_malformed():
    reg = R.classify([_row(), _row(tagged=False, id="https://g.example/entity/X-b")])
    assert not reg.sources and len(reg.malformed) == 2


def test_reasons_pass_owner_text():
    rows = [_row(fetch_command_sha256=None, id="i1"),
            _row(enabled="true", id="i2", source_key="code:github.com/example/b", root_id="github.com/example/b"),
            _row(watermark_kind="date", id="i3", source_key="code:github.com/example/c", root_id="github.com/example/c")]
    reg = R.classify(rows)
    assert len(reg.malformed) == 3
    for line in reg.lines():
        assert owner_text_ok(line), line


def test_plannable_and_migration_block():
    tagged = _row()
    untagged_on = _row(tagged=False, id="X-u", source_key="code:github.com/example/u", root_id="github.com/example/u")
    untagged_off = _row(tagged=False, id="X-v", source_key="code:github.com/example/v", root_id="github.com/example/v", enabled=False)
    reg = R.classify([tagged, untagged_off])
    assert [s.source_key for s in R.plannable(reg)] == ["code:github.com/example/pkg"]
    assert R.blocks_v2(reg) is False
    assert R.blocks_v2(R.classify([tagged, untagged_on])) is True


def test_read_is_bounded_ordered_and_walks_the_scope():
    seen = []

    def q(cypher, params):
        seen.append((cypher, params))
        return [_row()]

    reg = R.read("https://g.example/scope/S-00000123abcd", query_fn=q)
    (cypher, params), = seen
    assert reg.sources and params == {"sid": "https://g.example/scope/S-00000123abcd"}
    assert V.SKOS_NARROWER in cypher and V.MEMORY_SOURCE_REGISTRATION in cypher
    assert cypher.index("ORDER BY") < cypher.index(f"LIMIT {R.LIMIT + 1}")
    with pytest.raises(R.TooManySources):
        R.read("s", query_fn=lambda c, p: [_row(id=f"x{i}") for i in range(R.LIMIT + 1)])


# ── write shapes ───────────────────────────────────────────────────────────

def test_write_shapes_are_three():
    """Exactly three raw write shapes, and no v2 module sends any other: every
    call of write_shapes.run in neptune_memory/backfill passes a shape constant."""
    assert [s.name for s in WS.SHAPES] == ["watermark-cas", "registration-fields", "pin-digest"]
    names = {"WATERMARK_CAS", "REGISTRATION_FIELDS", "PIN_DIGEST"}
    files = sorted((ROOT / "neptune_memory" / "backfill").rglob("*.py"))
    calls = 0
    for f in files:
        tree = ast.parse(f.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr == "run" and isinstance(node.func.value, ast.Name) \
                    and node.func.value.id == "WS":
                calls += 1
                arg = node.args[0]
                assert isinstance(arg, ast.Attribute) and arg.attr in names, f"{f}:{node.lineno}"
        src = f.read_text()
        if f.name != "write_shapes.py":
            assert "GraphQuery(" not in src and "_query_write(" not in src, f
    assert len(files) >= 10 and calls >= 2


@pytest.mark.parametrize("shape", WS.SHAPES, ids=lambda s: s.name)
def test_write_shape_keys_allowlisted(shape):
    allowed = allowed_properties(shape.label)
    assert set(shape.set_keys) <= allowed
    for key in re.findall(r"SET (.*?) (?:CREATE|RETURN)", shape.cypher)[0].split(", "):
        iri = re.search(r"`([^`]+)`", key).group(1)
        assert iri in shape.set_keys, iri
    assert shape.cypher.count(f"`{V.PROV_INFLUENCED_BY}`") == 1


class _Rec:
    def __init__(self, rows=None, back=None):
        self.calls, self.rows, self.back = [], [{"won": "x"}] if rows is None else rows, back or []

    def write(self, c, p):
        self.calls.append(("write", c, p))
        return self.rows

    def read(self, c, p):
        self.calls.append(("read", c, p))
        return self.back


PREP = {"sid": "https://g.example/session/s-0123456789ab", "aid": "a", "iid": "https://g.example/interaction/int-1",
        "seq": 1, "summary": "s", "ts": "2026-11-01T10:00:00.000000Z"}


CMD2 = f"neptune-memory-fetch code --branch release -- {REPO}"


def _update(rec, **kw):
    args = dict(reg_iri="https://g.example/entity/X-a", expected_sha=SHA, fetch_command=CMD2,
                enabled=True, description=f"Code source pkg.\n{LINE}")
    args.update(kw)
    return R.update_fields(**args, write_fn=rec.write, read_fn=rec.read,
                           prepare=lambda s: dict(PREP))


def test_update_sets_sha_in_same_statement():
    rec = _Rec()
    assert _update(rec) == 1
    (_k, cypher, params), = rec.calls
    assert cypher == WS.REGISTRATION_FIELDS.cypher
    assert params["sha"] == hashlib.sha256(CMD2.encode()).hexdigest()
    assert params["expected_sha"] == SHA and params["rid"].endswith("X-a")


def test_update_lost_cas_raises_and_reads_back():
    rec = _Rec(rows=[], back=[{"stamped": 0}])
    with pytest.raises(R.RegistrationChanged):
        _update(rec)
    assert [k for k, *_ in rec.calls] == ["write", "read"]


def test_update_refuses_bad_line_or_command_before_writing():
    rec = _Rec()
    with pytest.raises(R.RegistryError):
        _update(rec, description="no machine line")
    with pytest.raises(R.RegistryError):
        _update(rec, fetch_command="git log `rm -rf x`")
    with pytest.raises(R.RegistryError):
        _update(rec, enabled="true")
    assert rec.calls == []


# ── tag identity preflight ─────────────────────────────────────────────────

from neptune_memory.backfill import tags as T  # noqa: E402


def _concepts(*rows):
    return lambda c, p: [dict(r) for r in rows if r["label"] in p["labels"]]


def _ok_rows():
    rows = [{"id": "c/v2", "label": "backfill-v2", "schemes": [V.FACET_DOMAIN], "broader": []},
            {"id": "c/m", "label": "backfill-manifest", "schemes": [V.FACET_DOMAIN], "broader": []}]
    rows += [{"id": f"c/{t}", "label": t, "schemes": [V.FACET_LIFECYCLE], "broader": ["backfill-v2"]}
             for t in T.LIFECYCLE]
    return rows


def test_tag_set_is_d12():
    assert len(T.LIFECYCLE) == 10 and T.MANIFEST == "backfill-manifest"
    assert set(T.ALL_LABELS) == set(T.LIFECYCLE) | {"backfill-manifest", "backfill-v2"}


def test_tag_preflight_all_present_returns_iris():
    found, missing = T.preflight(_concepts(*_ok_rows()))
    assert missing == [] and found["backfill-construed"] == "c/backfill-construed"


@pytest.mark.parametrize("bad", ["other_facet", "duplicate", "not_under_broader"])
def test_tag_preflight_malformed_identity_creates_nothing(bad):
    rows = _ok_rows()
    i = next(n for n, r in enumerate(rows) if r["label"] == "backfill-construed")
    if bad == "other_facet":
        rows[i] = dict(rows[i], schemes=[V.FACET_DOMAIN])
    elif bad == "duplicate":
        rows.append(dict(rows[i], id="c/twin"))
    else:
        rows[i] = dict(rows[i], broader=[])
    created = []
    with pytest.raises(T.TagIdentityError, match="malformed: tag identity"):
        T.ensure(_concepts(*rows), lambda *a: created.append(a))
    assert created == []


def test_tag_ensure_creates_missing_broader_first():
    present = [r for r in _ok_rows() if r["label"] in ("backfill-manifest",)]
    state = {"rows": list(present)}
    created = []

    def create(label, facet, broader):
        created.append((label, facet, broader))
        scheme = V.FACET_DOMAIN if facet == "domain" else V.FACET_LIFECYCLE
        state["rows"].append({"id": f"c/{label}", "label": label, "schemes": [scheme],
                              "broader": [broader] if broader else []})

    found = T.ensure(lambda c, p: [dict(r) for r in state["rows"]], create)
    assert created[0] == ("backfill-v2", "domain", None)
    assert ("backfill-manifest", "domain", None) not in created
    assert {c[0] for c in created[1:]} == set(T.LIFECYCLE)
    assert all(c[1:] == ("lifecycle", "backfill-v2") for c in created[1:])
    assert set(found) == set(T.ALL_LABELS)
    again = []
    T.ensure(lambda c, p: [dict(r) for r in state["rows"]], lambda *a: again.append(a))
    assert again == []


def test_tag_preflight_fails_closed_at_its_read_bound():
    """A read that hits its bound may have dropped a
    duplicate, so it is malformed, never a clean preflight."""
    rows = _ok_rows() + [dict(_ok_rows()[2], id=f"c/twin{i}") for i in range(T.READ_LIMIT)]
    seen = []

    def q(c, p):
        seen.append(c)
        return rows[:T.READ_LIMIT + 1]

    with pytest.raises(T.TagIdentityError, match="malformed: tag identity"):
        T.preflight(q)
    assert f"LIMIT {T.READ_LIMIT + 1}" in seen[0]


def test_shape_conflict_is_read_back_but_other_errors_surface():
    """Only a concurrent-modification refusal is
    classified by the stamp read-back; any other refusal (a guard, a schema
    error) reaches the caller instead of reading as a lost compare-and-set."""
    reads = []

    def conflict(c, p):
        raise WS.WriteShapeError("ConflictException: CONCURRENT_MODIFICATION")

    won, _ = WS.run(WS.WATERMARK_CAS, {"iid": "i"}, write_fn=conflict,
                    read_fn=lambda c, p: reads.append(c) or [{"stamped": 0}])
    assert won is False and len(reads) == 1

    def refused(c, p):
        raise WS.WriteShapeError("BLOCKED: DELETE/SET target variable not ID-constrained")

    with pytest.raises(WS.WriteShapeError, match="BLOCKED"):
        WS.run(WS.WATERMARK_CAS, {"iid": "i"}, write_fn=refused,
               read_fn=lambda c, p: reads.append(c) or [])
    assert len(reads) == 1


def test_shape_conflict_uses_the_graph_classifier():
    """Every message graph._is_conflict treats as an
    MVCC loss (including 'Operation failed due to conflicting concurrent
    operations') is read back, so the two classifiers cannot drift."""
    reads = []

    def lost(c, p):
        raise WS.WriteShapeError("Operation failed due to conflicting concurrent operations")

    won, _ = WS.run(WS.WATERMARK_CAS, {"iid": "i"}, write_fn=lost,
                    read_fn=lambda c, p: reads.append(c) or [{"stamped": 1}])
    assert won is True and len(reads) == 1


def test_legacy_malformed_line_names_the_registration():
    """A broken untagged registration is reported by
    its node id, as registry-list does, not as an anonymous 'a source'."""
    row = _row(tagged=False, fetch_command_sha256="0" * 64)
    reg = _one(row)
    (want,) = legacy.classify_rows([row])[1]  # registry-list's id for the row
    bad = [l for l in reg.lines() if not re.search(r"(?i)needs migration", l)]
    assert want["id"] and bad == [f"{want['id']}: {'; '.join(want['problems'])}"]


def test_scope_walk_depth_is_one_constant():
    """The reader, the CAS and registry-list walk
    the same depth, from one constant."""
    from neptune_memory.bootstrap_engine import REGISTRY_SCOPE_DEPTH
    assert WS.SCOPE_DEPTH is REGISTRY_SCOPE_DEPTH
    walk = f"*0..{REGISTRY_SCOPE_DEPTH}]"
    assert walk in R.READ and walk in WS.WATERMARK_CAS.cypher



# ── the register verb (design R11, R12 Order) ──────────────────────────────

import argparse  # noqa: E402
import json  # noqa: E402

from neptune_memory.backfill import cli  # noqa: E402
from neptune_memory.backfill import nm_lines  # noqa: E402
from neptune_memory.backfill import register as RG  # noqa: E402
from neptune_memory.backfill.answers import Answer  # noqa: E402
from neptune_memory.backfill.pin import PinState  # noqa: E402

SCOPE = "https://g.example/scope/S-00000123abcd"
WORDS = "Yes, read the pkg repository the standard way."


class RegDeps(RG.Deps):
    """Recording fakes for every graph touch of register."""

    def __init__(self, *, rows=None, pin=None, reader="yes", session="s-1", update_ok=True,
                 unfinished=None, revoke_reply=(0, "The run initial is stopped. The next step "
                                                   "starts a new run."), reply=None):
        self.rows = list(rows or [])
        # What check_root answers (None: the repository and branch are fine)
        # and the checks asked for.
        self.reply, self.checked = reply, []
        # The run still reading the source (None: none), and the stops asked for.
        self._unfinished, self._revoke_reply, self.revokes, self.order = (
            unfinished, revoke_reply, [], [])
        self.created, self.updates, self.decisions, self.members, self.notes = [], [], [], [], []
        self._pin = pin or PinState(pinned=False)
        self._reader = reader
        self._session = session
        self._update_ok = update_ok

    def session(self):
        return self._session

    def pin_state(self, scope):
        return self._pin

    nested = None
    nested_reads = 0

    def nested_project(self, scope):
        # Hermetic: the other backfill project a test gives.
        self.nested_reads += 1
        return self.nested

    def answer(self, scope, qid):
        assert qid == "reader_code"
        return Answer("https://g.example/decision/D-r", self._reader, "2026-11-01") \
            if self._reader else None

    def read_registry(self, scope):
        return R.classify(self.rows)

    def create(self, doc):
        self.created.append(doc)
        self.rows.append({"id": doc["@id"], "source_key": doc["memory:source_key"],
                          "adapter": doc["memory:adapter"], "root_id": doc["memory:root_id"],
                          "enabled": doc["memory:enabled"], "watermark": None,
                          "watermark_kind": doc["memory:watermark_kind"], "checked_at": None,
                          "fetch": doc["memory:fetch"], "fetch_command": doc["memory:fetch_command"],
                          "fetch_command_sha256": doc["memory:fetch_command_sha256"],
                          "description": doc["dcterms:description"]})
        return {"id": doc["@id"]}

    def unfinished_run(self, scope, source_key):
        return self._unfinished

    def revoke(self, scope, run_key, reason):
        self.revokes.append((run_key, reason))
        self.order.append("revoke")
        if self._revoke_reply[0] == 0:
            self._unfinished = None
        return self._revoke_reply

    def update_fields(self, **kw):
        self.order.append("update")
        self.updates.append(kw)
        if not self._update_ok:
            raise R.RegistrationChanged("changed")
        for r in self.rows:
            if r["id"] == kw["reg_iri"]:
                r["fetch_command"] = kw["fetch_command"]
                r["fetch_command_sha256"] = R.command_sha(kw["fetch_command"])
        return 1

    def has_decision(self, scope, question, answer):
        return any(x["question"] == question and x["answer"] == answer for x in self.decisions)

    def decision_record(self, **kw):
        self.decisions.append(kw)
        return {"id": "https://g.example/decision/D-u", "scaffold_position": "P-u",
                "scaffold_argument": "A-u", "scaffold_evidence": "EV-u"}

    def scope_add_member(self, scope, entity):
        self.members.append(entity)
        return {}

    def notify(self, scope, kind, **kw):
        self.notes.append(kind)
        return True

    def check_root(self, adapter, key, root, cmd):
        """Answers from ``reply`` and records the call (the real one runs one
        ls-remote; its lines are tested with a fake runner)."""
        self.checked.append((adapter, key, root, cmd))
        return self.reply

    #: What the repository's default-branch lookup answers (the real one runs
    #: one ls-remote; its lines are tested with a fake runner in
    #: test_bf2_fetch_code_github). Hermetic: never the network.
    default = ("main", None)
    defaults_asked: list = None

    def default_branch(self, root, remote=None):
        if self.defaults_asked is None:
            self.defaults_asked = []
        self.defaults_asked.append((root, remote))
        return self.default


def _reg_ctx(extra):
    return cli.Context(verb="register", args=argparse.Namespace(scope="S-00000123abcd"),
                       scope_iri=SCOPE, environ={}, extra=extra, out=sys.stdout)


def _register(deps, *extra):
    return RG.handler(_reg_ctx(["--adapter", "code", "--root", REPO, *extra]), deps=deps)


def _out_ok(capsys):
    out = capsys.readouterr().out
    for line in out.splitlines():
        assert owner_text_ok(line), line
    return out


def test_register_creates_contract2_registration(capsys):
    d = RegDeps()
    assert _register(d) == cli.OK
    (doc,) = d.created
    assert doc["@type"] == "memory:SourceRegistration"
    assert doc["@id"] == RG.registration_id(SCOPE, "code:github.com/example/pkg")
    assert doc["memory:source_key"] == "code:github.com/example/pkg" and doc["memory:enabled"] is True
    assert doc["memory:fetch_command"] == CMD and doc["memory:fetch_command_sha256"] == SHA
    assert doc["memory:watermark_kind"] == "git-sha" and doc["dcterms:isPartOf"] == SCOPE
    line = nm_lines.parse(doc["dcterms:description"])
    assert line.kind == "nm-reg" and line.fields["contract"] == "2" \
        and line.fields["disabled"] == "none"
    # Read back through the strict reader.
    (s,) = R.classify(d.rows).sources
    assert s["contract"] == 2 and s["fetch_command"] == CMD
    _out_ok(capsys)


def test_register_replay_writes_nothing(capsys):
    d = RegDeps()
    _register(d)
    assert _register(d) == cli.OK and len(d.created) == 1 and d.updates == []
    _out_ok(capsys)


def test_registration_id_is_deterministic_per_scope_and_key():
    a = RG.registration_id(SCOPE, "code:github.com/example/pkg")
    assert a == RG.registration_id(SCOPE, "code:github.com/example/pkg")
    assert a != RG.registration_id(SCOPE, "code:github.com/example/other")
    assert a != RG.registration_id(SCOPE.replace("0123", "4567"), "code:github.com/example/pkg")
    assert re.fullmatch(r"entity/X-[0-9a-f]{12}", a)


def test_register_needs_reader_confirmation(capsys):
    for reader in (None, "no"):
        d = RegDeps(reader=reader)
        assert _register(d) == cli.NEEDS_PERSON and d.created == []
    assert re.search(r"(?i)owner", _out_ok(capsys))


def test_register_refuses_without_session(capsys):
    d = RegDeps(session=None)
    assert _register(d) == cli.ERROR and d.created == []
    assert "session" in _out_ok(capsys).lower()


def test_register_on_legacy_pin_exit2_notifies(capsys):
    d = RegDeps(pin=PinState(pinned=True, v2=False, project_key="proj"))
    assert _register(d) == cli.REFUSED and d.created == [] and d.notes == ["needs-migration"]
    assert re.search(R.MIGRATION_WORDS, _out_ok(capsys), re.I)


def test_register_over_untagged_registration_needs_migration(capsys):
    d = RegDeps(rows=[_row(tagged=False)])
    assert _register(d) == cli.REFUSED and d.created == [] and d.updates == []
    assert re.search(R.MIGRATION_WORDS, _out_ok(capsys), re.I)


def test_register_changed_command_needs_update(tmp_path, capsys):
    d = RegDeps()
    _register(d)
    assert _register(d, "--branch", "release") == cli.NEEDS_PERSON and d.updates == []
    f = tmp_path / "a.json"
    f.write_text(json.dumps({"answer": "yes", "human_statement": WORDS}))
    assert _register(d, "--branch", "release", "--update", "--answer-file", str(f)) == cli.OK
    (u,) = d.updates
    assert u["expected_sha"] == SHA
    assert u["fetch_command"] == CMD2
    (dec,) = d.decisions
    assert dec["human_statement"] == WORDS and dec["scope_id"] == SCOPE
    assert d.members == ["P-u", "A-u", "EV-u"]
    _out_ok(capsys)


def test_register_update_lost_cas_writes_no_decision(tmp_path, capsys):
    d = RegDeps(rows=[_row(id=RG.registration_id(SCOPE, "code:github.com/example/pkg"))], update_ok=False)
    f = tmp_path / "a.json"
    f.write_text(json.dumps({"answer": "yes", "human_statement": WORDS}))
    assert _register(d, "--branch", "release", "--update", "--answer-file", str(f)) \
        == cli.NEEDS_PERSON
    assert d.decisions == []
    _out_ok(capsys)


@pytest.mark.parametrize("extra", [["--root", "--x"], ["--root", "a;b"], ["--branch", "-x"],
                                   ["--remote", "ext::sh -c x"],
                                   ["--remote", "https://evil.example/pkg"],
                                   ["--root", "pkg"], ["--root", "gitlab.com/example/pkg"]])
def test_register_refuses_bad_arguments_before_any_write(extra, capsys):
    d = RegDeps()
    argv = ["--adapter", "code", "--root", REPO]
    for i in range(0, len(extra), 2):
        if extra[i] in argv:
            argv[argv.index(extra[i]) + 1] = extra[i + 1]
        else:
            argv += extra[i:i + 2]
    assert RG.handler(_reg_ctx(argv), deps=d) == cli.ERROR and d.created == []
    _out_ok(capsys)


def test_register_takes_only_the_code_and_github_families(capsys):
    assert RG.FAMILIES == ("code", "github")
    for fam in ("slack", "jira", "Code"):
        d = RegDeps()
        argv = ["--adapter", fam, "--root", "C0123456"]
        assert RG.handler(_reg_ctx(argv), deps=d) == cli.ERROR and d.created == []
        assert capsys.readouterr().out.strip() == RG.NOT_YET


@pytest.mark.parametrize("adapter", ["code", "github"])
@pytest.mark.parametrize("value", ["yes", "true", "public"])
def test_register_refuses_a_private_option(adapter, value, capsys):
    """No family has a private option: any ``--private`` value other than
    ``no`` is refused (exit 2) before any read or write."""
    d = RegDeps()
    argv = ["--adapter", adapter, "--root", REPO, "--private", value]
    assert RG.handler(_reg_ctx(argv), deps=d) == cli.REFUSED
    assert (d.created, d.checked, d.defaults_asked) == ([], [], None)
    assert capsys.readouterr().out.strip() == RG.PRIVATE_NOT_YET
    assert owner_text_ok(RG.PRIVATE_NOT_YET)


def test_status_red_when_enabled_malformed():
    """R11: an enabled registration that fails the strict reader makes the
    project's status blocked, exit 3, and names the source."""
    from neptune_memory.backfill import status as ST
    reg = R.classify([_row(), _row(id="https://g.example/entity/X-b", source_key="code:github.com/example/b",
                                   root_id="github.com/example/b", fetch_command_sha256="0" * 64)])
    rep = ST.evaluate(reg, {})
    assert rep.verdict == "blocked" and rep.exit_code == 3
    assert any(l.startswith("code:github.com/example/b: ") and re.search(r"(?i)changed since it was approved", l)
               for l in rep.lines)


def test_register_update_heals_missing_decision_on_replay(tmp_path, capsys):
    """The command changed but its DecisionRecord
    failed; the replay with --update writes the missing record, not a second
    update."""
    d = RegDeps()
    _register(d)
    f = tmp_path / "a.json"
    f.write_text(json.dumps({"answer": "yes", "human_statement": WORDS}))
    real = d.decision_record
    d.decision_record = lambda **kw: {"error": "boom"}
    assert _register(d, "--branch", "release", "--update", "--answer-file", str(f)) == cli.ERROR
    assert len(d.updates) == 1 and d.decisions == []
    d.decision_record = real
    assert _register(d, "--branch", "release", "--update", "--answer-file", str(f)) == cli.OK
    assert len(d.updates) == 1 and len(d.decisions) == 1
    assert _register(d, "--branch", "release", "--update", "--answer-file", str(f)) == cli.OK
    assert len(d.decisions) == 1
    _out_ok(capsys)


# ── bounds on a code source's first read ──────────────────────────────────

@pytest.mark.parametrize("extra,want", [
    (["--lookback-days", "14"], f"neptune-memory-fetch code --branch main --lookback-days 14 -- {REPO}"),
    (["--max-units", "250"], f"neptune-memory-fetch code --branch main --max-units 250 -- {REPO}"),
])
def test_register_bounds_a_code_source(extra, want, capsys):
    """A code source accepts a bound for its first read (a number of days or
    of commits), stored in the canonical command."""
    d = RegDeps()
    assert _register(d, *extra) == cli.OK
    (doc,) = d.created
    assert doc["memory:fetch_command"] == want
    assert doc["memory:fetch_command_sha256"] == R.command_sha(want)
    _out_ok(capsys)


@pytest.mark.parametrize("extra", [["--lookback-days", "0"], ["--max-units", "0"],
                                   ["--lookback-days", "100000"], ["--private", "no"],
                                   ["--reader", "gh"]])
def test_register_code_refusal_names_what_is_accepted(extra, capsys):
    """A refused code source says which options a code source takes; a code
    source takes no ``--reader`` and no ``--private`` value at all."""
    d = RegDeps()
    assert _register(d, *extra) == cli.ERROR and d.created == []
    out = _out_ok(capsys)
    assert RG.BAD_CODE in out
    for word in ("github.com/owner/name", "branch", "days", "changes"):
        assert word in RG.BAD_CODE


class _RangeDeps(RegDeps):
    """``resolve_commit_range`` answers from a fixed map (the refusals are
    tested in test_bf2_fetch_code, which may import fetchers)."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.asked = []

    def resolve_commit_range(self, root, branch, remote, value):
        self.asked.append((root, branch, remote, value))
        base, tip = value.split("..")
        return f"{base.ljust(40, 'a')}..{tip.ljust(40, 'b')}"


def test_register_takes_short_commit_ids_and_stores_full_ones(capsys):
    """``--commit-range`` with 12-character ids: the ids are written out in
    full (on the repository's default branch) and the stored command holds
    those."""
    d = _RangeDeps()
    assert _register(d, "--commit-range", "1234567890ab..cdef01234567") == cli.OK
    assert d.asked == [(REPO, "main", None, "1234567890ab..cdef01234567")]
    (doc,) = d.created
    assert f"--commit-range {'1234567890ab'.ljust(40, 'a')}..{'cdef01234567'.ljust(40, 'b')}" \
        in doc["memory:fetch_command"]
    _out_ok(capsys)


# ── a GitHub code source ──────────────────────────────────────────────────

#: The register fakes; the GitHub check and default-branch fakes live on
#: RegDeps, so every register row is hermetic.
_GitHubDeps = RegDeps


def _register_gh(deps, root, *extra):
    return RG.handler(_reg_ctx(["--adapter", "code", "--root", root, *extra]), deps=deps)


@pytest.mark.parametrize("root", ["https://github.com/octo-org/hello.world",
                                  "https://github.com/octo-org/hello.world.git",
                                  "github.com/octo-org/hello.world"])
def test_register_a_github_repository_and_list_it(root, capsys):
    d = _GitHubDeps()
    assert _register_gh(d, root) == cli.OK
    key = "code:github.com/octo-org/hello.world"
    cmd = "neptune-memory-fetch code --branch main -- github.com/octo-org/hello.world"
    (doc,) = d.created
    assert doc["memory:source_key"] == key and doc["memory:fetch_command"] == cmd
    assert doc["memory:root_id"] == "github.com/octo-org/hello.world"
    assert d.checked == [("code", key, "github.com/octo-org/hello.world", cmd)]
    (s,) = R.classify(d.rows).sources
    assert (s["source_key"], s["contract"], s["fetch_command"]) == (key, 2, cmd)
    # A replay changes nothing and checks nothing.
    assert _register_gh(d, root) == cli.OK and len(d.created) == 1 and len(d.checked) == 1
    _out_ok(capsys)


@pytest.mark.parametrize("root,extra", [
    ("gitlab.com/octo-org/hello.world", []),
    ("https://gitlab.com/octo-org/hello.world", []),
    ("github.com/octo-org/hello.world", ["--remote", "https://gitlab.com/octo-org/x.git"]),
    ("octo-org/hello.world", ["--remote", "https://github.com/octo-org/hello.world.git"]),
    ("github.com/octo-org/hello.world",
     ["--remote", "https://tok@github.com/octo-org/hello.world"]),
])
def test_register_refuses_other_hosts_and_crossed_remotes(root, extra, capsys):
    d = _GitHubDeps()
    assert _register_gh(d, root, *extra) == cli.ERROR and d.created == [] and d.checked == []
    out = _out_ok(capsys)
    assert RG.BAD_CODE in out and "GitHub" in RG.BAD_CODE


def test_register_github_takes_the_repository_default_branch(capsys):
    """With no --branch, a GitHub code source uses the
    repository's own default branch (github.com/octocat/Hello-World is
    ``master``), not an assumed ``main``."""
    d = _GitHubDeps()
    d.default = ("master", None)
    root = "github.com/octocat/Hello-World"
    assert _register_gh(d, root) == cli.OK
    cmd = f"neptune-memory-fetch code --branch master -- {root}"
    (doc,) = d.created
    assert doc["memory:fetch_command"] == cmd
    assert d.defaults_asked == [(root, None)]
    assert d.checked == [("code", f"code:{root}", root, cmd)]
    # A re-run keeps the stored branch: no lookup, no check, unchanged.
    assert _register_gh(d, root) == cli.OK and len(d.created) == 1
    assert d.defaults_asked == [(root, None)] and len(d.checked) == 1
    _out_ok(capsys)


def test_register_github_existing_source_keeps_its_branch(capsys):
    """A source registered on ``main`` is not moved by a re-run with no
    --branch, and the re-run needs no GitHub read."""
    root = "github.com/octocat/Hello-World"
    d = _GitHubDeps()
    assert _register_gh(d, root, "--branch", "main") == cli.OK
    d.default = (None, (cli.PAUSED_SIGNIN, RG.GITHUB_SIGNIN))  # GitHub unreachable now
    assert _register_gh(d, root) == cli.OK and d.defaults_asked is None
    assert RG.UNCHANGED in capsys.readouterr().out
    assert len(d.created) == 1 and d.updates == []


def test_register_github_lookup_uses_the_given_remote(capsys):
    """An ssh-only reader's --remote is the remote the
    default branch is read through."""
    root, ssh = "github.com/o/r", "ssh://git@github.com/o/r.git"
    d = _GitHubDeps()
    d.default = ("trunk", None)
    assert _register_gh(d, root, "--remote", ssh) == cli.OK
    assert d.defaults_asked == [(root, ssh)]
    assert "--branch trunk" in d.created[0]["memory:fetch_command"]
    _out_ok(capsys)


class _GitHubRangeDeps(_GitHubDeps):
    """A GitHub source with --commit-range: the short ids are written out
    from the chosen branch (recorded, never git)."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.asked = []

    def resolve_commit_range(self, root, branch, remote, value):
        self.asked.append((root, branch, remote, value))
        base, tip = value.split("..")
        return f"{base.ljust(40, 'a')}..{tip.ljust(40, 'b')}"


def test_register_github_commit_range_uses_the_chosen_branch(capsys):
    """With --commit-range and no --branch, the
    ids are resolved on the repository's default branch for a new source,
    and on the stored branch for a registered one (no lookup, unchanged)."""
    root, rng = "github.com/octocat/Hello-World", "1234567890ab..cdef01234567"
    d = _GitHubRangeDeps()
    d.default = ("master", None)
    assert _register_gh(d, root, "--commit-range", rng) == cli.OK
    assert d.asked == [(root, "master", None, rng)] and d.defaults_asked == [(root, None)]
    assert "--branch master" in d.created[0]["memory:fetch_command"]
    capsys.readouterr()
    d = _GitHubRangeDeps()
    assert _register_gh(d, root, "--branch", "dev", "--commit-range", rng) == cli.OK
    d.defaults_asked, d.default = None, ("master", None)
    assert _register_gh(d, root, "--commit-range", rng) == cli.OK
    assert d.defaults_asked is None and d.asked[-1] == (root, "dev", None, rng)
    assert len(d.created) == 1 and d.updates == []
    assert RG.UNCHANGED in capsys.readouterr().out


def test_register_github_lookup_comes_after_the_reader_answer(capsys):
    d = _GitHubDeps(reader=None)
    d.default = (None, (cli.PAUSED_SIGNIN, RG.GITHUB_SIGNIN))
    assert _register_gh(d, "github.com/o/r") == cli.NEEDS_PERSON
    assert d.defaults_asked is None and RG.NEEDS_READER in _out_ok(capsys)


def test_register_github_explicit_branch_makes_no_default_lookup(capsys):
    d = _GitHubDeps()
    d.default = ("master", None)
    assert _register_gh(d, "github.com/octocat/Hello-World", "--branch", "dev") == cli.OK
    assert d.defaults_asked is None
    assert d.created[0]["memory:fetch_command"].startswith("neptune-memory-fetch code --branch dev")
    _out_ok(capsys)


def test_register_default_branch_lookup_comes_after_input_checks(capsys):
    d = _GitHubDeps()
    # A root that is not github.com/<owner>/<repo> is refused with no lookup.
    assert _register_gh(d, "pkg") == cli.ERROR and d.defaults_asked is None
    assert d.created == [] and d.checked == []
    capsys.readouterr()
    # A crossed --remote is refused as bad input before any lookup.
    d = _GitHubDeps()
    assert _register_gh(d, "github.com/octo-org/hello.world", "--remote",
                        "https://gitlab.com/octo-org/x.git") == cli.ERROR
    assert d.defaults_asked is None and d.created == []
    capsys.readouterr()


def test_register_default_branch_refusal_stops_before_any_write(capsys):
    d = _GitHubDeps()
    d.default = (None, (cli.PAUSED_SIGNIN, RG.GITHUB_SIGNIN))
    assert _register_gh(d, "github.com/o/r") == cli.PAUSED_SIGNIN
    assert d.created == [] and d.checked == []
    assert RG.GITHUB_SIGNIN in _out_ok(capsys)


def test_register_check_stops_before_any_write(capsys):
    d = _GitHubDeps(reply=(cli.PAUSED_SIGNIN, RG.GITHUB_SIGNIN))
    assert _register_gh(d, "github.com/o/r", "--branch", "dev") == cli.PAUSED_SIGNIN
    assert d.created == [] and d.checked[0][3].startswith("neptune-memory-fetch code --branch dev")
    assert RG.GITHUB_SIGNIN in _out_ok(capsys)


# ── --update refuses while a run still reads the source ─────────────────────

def _answer_file(tmp_path):
    f = tmp_path / "a.json"
    f.write_text(json.dumps({"answer": "yes", "human_statement": WORDS}))
    return str(f)


def test_update_refuses_while_a_run_still_reads_the_source(tmp_path, capsys):
    """Step resumes an unfinished run, whose list is already made, so a
    changed command would not apply to it. The update is refused before any
    write and names the run and the stop."""
    d = RegDeps(rows=[_row(id=RG.registration_id(SCOPE, "code:github.com/example/pkg"))], unfinished="initial")
    code = _register(d, "--lookback-days", "14", "--update", "--answer-file", _answer_file(tmp_path))
    assert code == cli.NEEDS_PERSON
    assert d.updates == [] and d.decisions == [] and d.revokes == []
    cap = capsys.readouterr()
    assert cap.out.strip() == RG.RUN_STILL_READING.format(run="initial")
    assert owner_text_ok(cap.out) and "revoke-run --run initial" in cap.out
    assert "revoke-run --scope S-00000123abcd --run initial --reason" in cap.err


def test_update_with_revoke_run_stops_the_run_first(tmp_path, capsys):
    d = RegDeps(rows=[_row(id=RG.registration_id(SCOPE, "code:github.com/example/pkg"))], unfinished="initial")
    code = _register(d, "--lookback-days", "14", "--update", "--answer-file",
                     _answer_file(tmp_path), "--revoke-run", "initial")
    assert code == cli.OK and d.order == ["revoke", "update"]
    assert d.revokes == [("initial", WORDS)]  # the owner's words are the reason
    (u,) = d.updates
    assert u["fetch_command"] == f"neptune-memory-fetch code --branch main " \
                                 f"--lookback-days 14 -- {REPO}"
    assert len(d.decisions) == 1
    _out_ok(capsys)


def test_update_with_the_wrong_run_or_a_failed_stop_writes_nothing(tmp_path, capsys):
    d = RegDeps(rows=[_row(id=RG.registration_id(SCOPE, "code:github.com/example/pkg"))], unfinished="initial")
    code = _register(d, "--lookback-days", "14", "--update", "--answer-file",
                     _answer_file(tmp_path), "--revoke-run", "inc-2026-11-03-1")
    assert code == cli.NEEDS_PERSON and d.revokes == [] and d.updates == []
    assert RG.RUN_STILL_READING.format(run="initial") in capsys.readouterr().out
    d = RegDeps(rows=[_row(id=RG.registration_id(SCOPE, "code:github.com/example/pkg"))], unfinished="initial",
                revoke_reply=(3, "A step of the run initial is running now, so nothing was "
                                 "stopped. Wait for it to end, then run this again."))
    code = _register(d, "--lookback-days", "14", "--update", "--answer-file",
                     _answer_file(tmp_path), "--revoke-run", "initial")
    assert code == 3 and d.updates == [] and d.decisions == []
    _out_ok(capsys)


def test_update_without_a_reading_run_needs_no_stop(tmp_path, capsys):
    d = RegDeps(rows=[_row(id=RG.registration_id(SCOPE, "code:github.com/example/pkg"))])
    assert _register(d, "--lookback-days", "14", "--update", "--answer-file",
                     _answer_file(tmp_path)) == cli.OK
    assert d.revokes == [] and len(d.updates) == 1
    # --revoke-run is an update option only.
    assert _register(RegDeps(), "--revoke-run", "initial") == cli.ERROR
    _out_ok(capsys)


def test_default_unfinished_run_is_the_newest_unsettled_run_reading_the_source(monkeypatch):
    from neptune_memory.backfill import runs as RU, settle as SE
    from neptune_memory.vocab import STATUS_BACKLOG, STATUS_BLOCKED, STATUS_DONE
    # The vocabulary's constants, as the graph returns them.
    state = {"runs": [RU.RunInfo("initial", "2026-11-02T08:00:00Z", 2, 1, id="R1")],
             "tasks": [{"id": "w", "title": "backfill-v2 work: code:github.com/example/pkg", "status": STATUS_BLOCKED},
                       {"id": "g", "title": "backfill-v2 gate: code:github.com/example/pkg", "status": STATUS_BACKLOG},
                       {"id": "w2", "title": "backfill-v2 work: code:github.com/example/b", "status": STATUS_DONE}]}
    monkeypatch.setattr(RU, "list_runs", lambda scope, reported=None: state["runs"])
    monkeypatch.setattr(SE, "reported_key", lambda scope: None)
    reads = []
    monkeypatch.setattr(RG, "_run_tasks", lambda run: reads.append(run) or state["tasks"])
    d = RG.Deps()
    assert d.unfinished_run(SCOPE, "code:github.com/example/pkg") == "initial" and reads == ["R1"]
    assert d.unfinished_run(SCOPE, "code:github.com/example/b") is None          # done in that run
    assert d.unfinished_run(SCOPE, "code:github.com/example/other") is None      # not in that run
    state["runs"] = [RU.RunInfo("initial", "2026-11-02T08:00:00Z", 2, 2, "initial", id="R1")]
    assert d.unfinished_run(SCOPE, "code:github.com/example/pkg") is None        # settled
    state["runs"] = []
    assert d.unfinished_run(SCOPE, "code:github.com/example/pkg") is None


# ── broken sources by name ─────────────────────────────────────────────────

def _slack_row(tagged, **over):
    r = _row(tagged=tagged, source_key="slack:C0PRIV0001", adapter="slack",
             root_id="C0PRIV0001", watermark_kind="slack-ts", fetch=None, fetch_command=None,
             fetch_command_sha256=None,
             description="Slack.\nnm-reg v2 | contract=2 | disabled=none" if tagged else "Slack.")
    r.update(over)
    return r


def test_malformed_carries_owner_name_and_plain_reason():
    """Every malformed entry carries ``name`` (owner_text.source_name: never
    the node id; the neutral label for Slack) and ``plain`` (a plain reason);
    ``reason`` and ``Registry.lines()`` are unchanged."""
    from neptune_memory.backfill.owner_text import PRIVATE_SLACK
    reg = R.classify([
        _row(fetch_command_sha256="0" * 64),                                  # tagged, tampered
        _row(tagged=False, id="https://g.example/entity/X-b", source_key="code:github.com/example/legacy",
             root_id="github.com/example/legacy", fetch_command=None),                           # legacy, no command
        _slack_row(False, id="https://g.example/entity/X-c", enabled="yes"),  # legacy slack
    ])
    by = {m["name"]: m for m in reg.malformed}
    assert set(by) == {"code:github.com/example/pkg", "code:github.com/example/legacy", PRIVATE_SLACK}, reg.malformed
    assert by["code:github.com/example/pkg"]["plain"] == "its read command changed since it was approved"
    assert by["code:github.com/example/legacy"]["plain"] == "there is no approved way to read this source"
    assert by[PRIVATE_SLACK]["plain"] == ("it is switched on or off with a value that is "
                                          "not a yes/no")
    assert by["code:github.com/example/legacy"]["reason"] == "fetch_command(missing)"
    for m in reg.malformed:
        assert owner_text_ok(m["name"]) and owner_text_ok(m["plain"]), m
        assert "X-" not in m["name"] + m["plain"]


def test_report_lists_by_key_with_reason(monkeypatch):
    """report-emit lists each broken source by
    key with a plain reason, a private Slack one under the neutral label, a
    nameless one as such; never "N malformed", a node id or a problem code."""
    from neptune_memory.backfill.owner_text import PRIVATE_SLACK, UNNAMED
    from neptune_memory.bootstrap_engine import report as RP
    rows = [_row(fetch_command_sha256="0" * 64),
            _row(tagged=False, id="https://g.example/entity/X-b", source_key="code:github.com/example/legacy",
                 root_id="github.com/example/legacy", fetch_command=None),
            _slack_row(False, id="https://g.example/entity/X-c", enabled="yes"),
            _row(tagged=False, id="https://g.example/entity/X-d", source_key=None,
                 adapter=None, root_id=None)]
    monkeypatch.setattr(RP, "graph_id", lambda: "g-example001")
    monkeypatch.setattr(RP, "resolve_id", lambda s: f"https://g.example/scope/{s}")
    monkeypatch.setattr(RP, "read_registry_rows", lambda sid: rows)
    monkeypatch.setattr(RP, "query", lambda c, p=None: [{"id": p["sid"], "label": "Project A"}]
                        if "RETURN s." in c else [])
    out = RP.run({"scope_id": "S-0000aaaa"})
    md, blocks = out["markdown"], json.dumps(out["blocks"], ensure_ascii=False)
    for want in ("code:github.com/example/pkg — its read command changed since it was approved",
                 "code:github.com/example/legacy — there is no approved way to read this source",
                 f"{PRIVATE_SLACK} — it is switched on or off with a value that is not a yes/no",
                 f"{UNNAMED} — a required part of its registration is missing"):
        assert want in md and want in blocks, want
    assert "4 source(s) need to be set up again" in md
    for leak in ("malformed", "X-b", "X-c", "X-d", "C0PRIV0001", "fetch_command", "enabled("):
        assert leak not in md + blocks, leak
    assert "registry:malformed=4" in out["deliverables"]


# ── A refused code root names what was given and what to pass ─────────────
# An agent that passes the repository's local folder as --root gets BAD_CODE
# (exit 1), which alone does not say which value was wrong. The line after
# BAD_CODE names the value and gives the accepted form, github.com/owner/name,
# with an example only when the input names a GitHub repository.

#: How the line after BAD_CODE ends for a folder with no GitHub repository in it.
_FOLDER_END = "Run register again with the repository written github.com/owner/name."


def _hint(out):
    """The line(s) register printed after BAD_CODE (empty when none)."""
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert lines[0] == RG.BAD_CODE, lines
    return "\n".join(lines[1:])


@pytest.mark.parametrize("given", [
    "/tmp/work/git-host/demo.git",
    "/home/me/ws/src/my-repo/",
    "~/work/src/my-repo",
    "./my-repo",
    "../src/my-repo.git",
    "src/my-repo",
    "file:///srv/git/my-repo.git",
    "demo.git/",
    "my-repo.git/sub/my-repo",
])
def test_a_folder_root_names_it_and_asks_for_the_github_repository(given, capsys):
    """A local folder is named as one; no folder or package name is offered
    as a root, since a code root is only github.com/<owner>/<repo>."""
    d = RegDeps()
    assert _register_gh(d, given) == cli.ERROR and d.created == [] and d.checked == []
    hint = _hint(_out_ok(capsys))
    assert f'"{given}"' in hint and "folder on this computer" in hint
    assert hint.endswith(_FOLDER_END) and "--root" not in hint


@pytest.mark.parametrize("given,example", [
    ("git@github.com:octo-org/hello.world.git", "github.com/octo-org/hello.world"),
    ("ssh://git@github.com/octo-org/hello.world", "github.com/octo-org/hello.world"),
    ("http://github.com/octo-org/hello.world/", "github.com/octo-org/hello.world"),
    ("https://github.com/octo-org/hello.world/tree/main", "github.com/octo-org/hello.world"),
])
def test_an_address_root_gives_the_root_it_names(given, example, capsys):
    d = _GitHubDeps()
    assert _register_gh(d, given) == cli.ERROR and d.created == [] and d.checked == []
    hint = _hint(_out_ok(capsys))
    assert f'"{given}"' in hint and "address" in hint
    assert f"(for example --root {example})." in hint and "register again" in hint
    assert _register_gh(d, example) == cli.OK and len(d.created) == 1  # register accepts it


def test_a_short_ssh_address_without_a_user_is_an_address(capsys):
    d = _GitHubDeps()
    assert _register_gh(d, "github.com:octo-org/hello.world.git") == cli.ERROR
    hint = _hint(_out_ok(capsys))
    assert "is an address" in hint
    assert "(for example --root github.com/octo-org/hello.world)." in hint


@pytest.mark.parametrize("given", ["gitlab.com:octo-org/hello.world",
                                   "file://[x/my-repo", "C:\\work\\my-repo"])
def test_odd_values_do_not_crash_or_guess_another_host(given, capsys):
    d = RegDeps()
    assert _register_gh(d, given) == cli.ERROR and d.created == []
    hint = _hint(_out_ok(capsys))
    assert "register again" in hint and "--root" not in hint
    if given.startswith("C:"):
        assert "folder on this computer" in hint and hint.endswith(_FOLDER_END)


def test_control_characters_cannot_split_the_line(capsys):
    d = RegDeps()
    assert _register_gh(d, "/tmp/a\nForged line.\x1b[2J/my-repo") == cli.ERROR
    out = _out_ok(capsys)
    hint = _hint(out)
    assert "\n" not in hint and "\x1b" not in hint and "Forged line" in hint
    assert not any(ln.startswith("Forged") for ln in out.splitlines())


@pytest.mark.parametrize("given,example", [
    ("~/go/src/github.com/octo-org/hello", "github.com/octo-org/hello"),
    ("/home/me/ghq/github.com/octo-org/hello.git", "github.com/octo-org/hello"),
    ("src/github.com/octo-org/hello/", "github.com/octo-org/hello"),
    ("/home/me/ghq/gitlab.com/octo-org/hello", None),
    ("/home/me/ghq/github.com/octo-org/hello/sub", None),
    ("/home/me/ghq/github.com/octo-org/hello.world", "github.com/octo-org/hello.world"),
])
def test_a_folder_laid_out_by_host_names_its_repository_or_nothing(given, example, capsys):
    """A GOPATH/ghq folder names its GitHub repository; a folder under another
    host's name gets no guess."""
    d = RegDeps()
    assert _register_gh(d, given) == cli.ERROR and d.created == []
    hint = _hint(_out_ok(capsys))
    assert "folder on this computer" in hint
    if example:
        assert hint.endswith(f"(for example --root {example}).")
    else:
        assert "--root" not in hint


@pytest.mark.parametrize("given", ["https://github.com/orgs/octo-org/repositories",
                                   "https://github.com/topics/git/popular",
                                   "https://github.com/trending/python?since=daily",
                                   "https://github.com/issues/assigned/x"])
def test_a_github_page_that_is_not_a_repository_gets_no_guess(given, capsys):
    d = _GitHubDeps()
    assert _register_gh(d, given) == cli.ERROR and d.created == []
    hint = _hint(_out_ok(capsys))
    assert "--root" not in hint and "register again" in hint


@pytest.mark.parametrize("given,end", [
    ("https://x-access-token:" + "ghp_" + "abcdefghijklmnopqrstuvwxyz0123456789" + "@github.com/o/r.git",
     "(for example --root github.com/o/r)."),
    ("https://me:secret@gitlab.com/team/my-repo", "Run register again with one."),
    ("ssh://deploy@gitlab.com/team/my-repo", "Run register again with one."),
    ("user:token123@github.com/o/r", "(for example --root github.com/o/r)."),
    ("https://github.com/o/r/tree/main?access_token=" + "ghp_" + "abcdef0123456789",
     "(for example --root github.com/o/r)."),
])
def test_an_address_with_sign_in_details_is_not_quoted(given, end, capsys):
    """A token or password in the address never reaches the line; the
    suggestion, taken from the path of a GitHub address, still does."""
    d = _GitHubDeps()
    assert _register_gh(d, given) == cli.ERROR and d.created == []
    hint = _hint(_out_ok(capsys))
    assert hint.startswith("That value is ") and "@" not in hint and "token123" not in hint
    assert "secret" not in hint and "ghp_" not in hint and "deploy" not in hint
    assert hint.endswith(end)
    if "github.com" in given:
        assert "is an address" in hint


@pytest.mark.parametrize("given,example", [("git@github.com/o/r", "github.com/o/r"),
                                           ("me@gitlab.com/o/r", None)])
def test_a_user_before_the_host_is_an_address(given, example, capsys):
    """user@host/path is an address, never a folder."""
    d = _GitHubDeps()
    assert _register_gh(d, given) == cli.ERROR and d.created == []
    hint = _hint(_out_ok(capsys))
    assert "folder" not in hint and "register again" in hint
    if example:
        assert "is an address" in hint and hint.endswith(f"(for example --root {example}).")
    else:
        assert "--root" not in hint and "me@" not in hint


@pytest.mark.parametrize("given", ["/home/alice/my.ws/src/my-repo",
                                   "/Users/alice/my.src/my-repo", "~/my.app/my-repo"])
def test_a_dotted_folder_name_is_still_a_folder(given, capsys):
    """A dotted user or folder name is not read as a host."""
    d = RegDeps()
    assert _register_gh(d, given) == cli.ERROR
    hint = _hint(_out_ok(capsys))
    assert "folder on this computer" in hint and hint.endswith(_FOLDER_END)


def test_a_slack_shaped_last_part_is_not_suggested(capsys):
    d = RegDeps()
    assert _register_gh(d, "/srv/share/C0123ABCDE") == cli.ERROR
    hint = _hint(_out_ok(capsys))
    assert "C0123ABCDE" not in hint and "--root" not in hint


@pytest.mark.parametrize("given", ["gitlab.com/octo-org/hello.world",
                                   "https://gitlab.com/octo-org/hello.world",
                                   "https://bitbucket.org/team/my-repo",
                                   "ssh://git.example.com/pkg/my-repo",
                                   "https://git.example.com/packages/my-repo/trees/main",
                                   "My Package", "pkg", "pkg;rm"])
def test_another_root_names_it_and_the_accepted_form_without_a_guess(given, capsys):
    """A package name, or an address on another host, is not a code root;
    the line names it and the accepted form and suggests nothing."""
    d = _GitHubDeps()
    assert _register_gh(d, given) == cli.ERROR and d.created == []
    hint = _hint(_out_ok(capsys))
    assert f'"{given}"' in hint and "github.com/owner/name" in hint
    assert "--root" not in hint and "register again" in hint


@pytest.mark.parametrize("given", ["/tmp/***", "/", "~"])
def test_a_folder_with_no_usable_name_gets_no_example(given, capsys):
    d = RegDeps()
    assert _register_gh(d, given) == cli.ERROR
    hint = _hint(_out_ok(capsys))
    assert "folder on this computer" in hint and "--root" not in hint
    assert hint.endswith(_FOLDER_END)


def test_the_given_value_is_masked_and_bounded(capsys):
    """An id-shaped part of the value is masked (the line stays plain) and a
    long value is cut, so the line stays one readable line."""
    given = "/tmp/D-0000abcd/" + "x" * 400 + "/my-repo"
    d = RegDeps()
    assert _register_gh(d, given) == cli.ERROR
    hint = _hint(_out_ok(capsys))
    assert "D-0000abcd" not in hint and len(hint) < 400
    assert hint.endswith(_FOLDER_END)


def test_a_value_not_fit_to_show_is_not_quoted(capsys):
    """A value the plain-language check refuses even masked is not quoted, so
    the line is not replaced by the generic one."""
    given = "/srv/watermark/R12/my-repo"
    assert not owner_text_ok(given)
    d = RegDeps()
    assert _register_gh(d, given) == cli.ERROR
    hint = _hint(_out_ok(capsys))
    assert hint.startswith("That value is a folder on this computer")
    assert hint.endswith(_FOLDER_END) and "watermark" not in hint


def test_a_pasted_github_address_is_quoted_as_typed_and_accepted_one_is_unchanged(capsys):
    """The line quotes what was typed, not the rewritten root; a pasted
    address register accepts, with another value refused, gets no line (its
    root is fine)."""
    d = _GitHubDeps()
    typed = "https://github.com/octo-org/hello.world/tree/main"
    assert _register_gh(d, typed) == cli.ERROR
    assert _hint(_out_ok(capsys)).startswith(f'"{typed}" is an address')
    assert _register_gh(d, "https://github.com/octo-org/hello.world",
                        "--lookback-days", "0") == cli.ERROR
    assert _hint(_out_ok(capsys)) == ""


@pytest.mark.parametrize("extra", [["--lookback-days", "0"], ["--max-units", "0"],
                                   ["--branch", "a..b"], ["--remote", "/tmp/r.git"]])
def test_an_accepted_root_with_another_refused_value_is_unchanged(extra, capsys):
    """The root is fine: only BAD_CODE, with no line about the root."""
    d = RegDeps()
    assert _register(d, *extra) == cli.ERROR and d.created == []
    assert _hint(_out_ok(capsys)) == ""


# ── A project inside, or above, another backfill project ──────────────────
# The registry read, the
# watermark compare-and-set, unit adoption and the harvested scope walk
# skos:narrower down from the project, so a backfill project nested in
# another one has its sources read as the outer one's. register refuses such
# a project before any write, naming the other one; the project's own pin
# never counts. ``R.NESTED`` itself runs on the sidecar in test_bf2_g_pin;
# here a small tree model answers it the way its six arms read (one to ten
# narrower hops up, or down, to a scope that is not this one and holds a pin,
# or is a memory:Project holding a registration of its own; and whether this
# scope holds either), so the rows also prove what is asked and of which graph.

_G = "https://g.example/scope/"


class _Tree:
    """One graph: narrower edges (parent -> children), pins (scope -> key),
    scopes with a registration of their own, project-kind scopes, labels."""

    def __init__(self, edges=(), pins=None, labels=None, regs=(), projects=None):
        self.down = {}
        for parent, child in edges:
            self.down.setdefault(_G + parent, []).append(_G + child)
        self.pins = {_G + k: v for k, v in (pins or {}).items()}
        self.labels = {_G + k: v for k, v in (labels or {}).items()}
        self.regs = {_G + k for k in regs}
        nodes = {n for e in edges for n in e} | set(pins or {}) | set(regs)
        self.projects = {_G + k for k in (nodes if projects is None else projects)}
        self.asked = []

    def _walk(self, start, step):
        seen, frontier = set(), [start]
        for _ in range(R.NEST_DEPTH):
            frontier = [n for f in frontier for n in step(f) if n not in seen]
            seen.update(frontier)
        return seen

    def read(self, cypher, params):
        self.asked.append((cypher, params))
        assert cypher == R.NESTED
        sid = params["sid"]
        up = {}
        for parent, kids in self.down.items():
            for k in kids:
                up.setdefault(k, []).append(parent)
        rows = []
        # The contains arms first: UNION order is not guaranteed, and the
        # caller, not the query, puts an inside hit first.
        for rel, nodes in (("contains", self._walk(sid, lambda n: self.down.get(n, []))),
                           ("inside", self._walk(sid, lambda n: up.get(n, [])))):
            pinned = sorted(n for n in nodes if n != sid and n in self.pins)
            if pinned:
                rows.append({"relation": rel, "scope_id": pinned[0],
                             "label": self.labels.get(pinned[0]),
                             "project_key": self.pins[pinned[0]]})
            unpinned = sorted(n for n in nodes if n != sid and n in self.regs
                              and n in self.projects)
            if unpinned:
                rows.append({"relation": rel, "scope_id": unpinned[0],
                             "label": self.labels.get(unpinned[0]), "project_key": None})
        if sid in self.pins or (sid in self.regs and sid in self.projects):
            rows.append({"relation": "self", "scope_id": sid, "label": None,
                         "project_key": None})
        return rows


def _nested_of(tree, scope):
    return R.nested_project(_G + scope, read=tree.read)


def test_query_is_one_bounded_read_both_ways_that_never_matches_itself():
    q = R.NESTED
    arms = q.split(" UNION ")
    assert len(arms) == 6 and all(a.endswith("LIMIT 1") for a in arms)
    assert q.count(f"*1..{R.NEST_DEPTH}]") == 4 and "*0.." not in q and "*.." not in q
    assert q.count("o.id <> $sid") == 4
    up = f"-[:`{V.SKOS_NARROWER}`*1..10]->(r {{id: $sid}})"
    down = f"(r {{id: $sid}})-[:`{V.SKOS_NARROWER}`*1..10]->(o"
    pinned = (f"MATCH (p:`{V.MEMORY_PROCEDURE}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(o) "
              f"WHERE p.`{V.MEMORY_PROJECT_KEY}` IS NOT NULL")
    registered = f"MATCH (p:`{V.MEMORY_SOURCE_REGISTRATION}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(o)"
    project = f"(o:`{V.MEMORY_PROJECT}`)"
    assert up in arms[0] and pinned in arms[0] and "'inside'" in arms[0]
    assert up in arms[1] and registered in arms[1] and arms[1].startswith(f"MATCH {project}")
    assert down in arms[2] and pinned in arms[2] and "'contains'" in arms[2]
    assert down + f":`{V.MEMORY_PROJECT}`)" in arms[3] and registered in arms[3]
    assert arms[4].startswith("MATCH (o {id: $sid})") and pinned in arms[4]
    assert arms[5].startswith(f"MATCH (o:`{V.MEMORY_PROJECT}` {{id: $sid}})")
    assert registered in arms[5]
    assert not re.search(r"\b(CREATE|MERGE|SET|DELETE|REMOVE)\b", q)


def test_ancestor_descendant_sibling_self_and_depth():
    t = _Tree(edges=[("S-team", "S-proj"), ("S-proj", "S-comp"), ("S-comp", "S-sub"),
                     ("S-team", "S-sib"), ("S-root", "S-team")],
              pins={"S-team": "team", "S-sub": "sub", "S-sib": "sib"},
              labels={"S-team": "Team", "S-sub": "Sub"})
    assert _nested_of(t, "S-proj")["relation"] == "inside"            # ancestor wins
    assert _nested_of(t, "S-proj")["scope_id"] == _G + "S-team"
    assert _nested_of(t, "S-root") == {"relation": "contains", "scope_id": _G + "S-sib",
                                       "label": None, "project_key": "sib",
                                       "self_project": False}
    alone = _Tree(edges=[("S-ws", "S-a"), ("S-ws", "S-b"), ("S-a", "S-comp")],
                  pins={"S-a": "a", "S-b": "b"})
    assert _nested_of(alone, "S-a") is None                           # sibling, own component
    assert _nested_of(alone, "S-b") is None
    assert _nested_of(alone, "S-ws")["relation"] == "contains"        # the workspace holds them
    chain = [(f"S-{i}", f"S-{i + 1}") for i in range(12)]
    deep = _Tree(edges=chain, pins={"S-0": "top", "S-11": "deep"})
    assert _nested_of(deep, "S-10")["scope_id"] == _G + "S-0"         # ten hops up
    assert _nested_of(deep, "S-11") is None                           # S-0 is eleven hops up
    down = _Tree(edges=chain, pins={"S-11": "deep"})
    assert _nested_of(down, "S-1")["scope_id"] == _G + "S-11"         # ten hops down
    assert _nested_of(_Tree(edges=chain, pins={"S-12": "deeper"}), "S-1") is None   # eleven


def test_an_unpinned_project_with_sources_counts_but_a_component_does_not():
    """The bootstrap registers before it pins, so a
    project can hold sources and no pin. Nested under (or above) a pinned
    project it is found too; a per-source Component holding a registration
    below its project is the normal layout and is not a project."""
    t = _Tree(edges=[("S-y", "S-x"), ("S-y", "S-comp")], pins={"S-y": "y"},
              regs=["S-x", "S-comp", "S-y"], projects=["S-y", "S-x"], labels={"S-x": "X"})
    hit = _nested_of(t, "S-y")
    assert hit == {"relation": "contains", "scope_id": _G + "S-x", "label": "X",
                   "project_key": None, "self_project": True}
    assert _nested_of(t, "S-x") == {"relation": "inside", "scope_id": _G + "S-y", "label": None,
                                    "project_key": "y", "self_project": True}
    comp_only = _Tree(edges=[("S-y", "S-comp")], pins={"S-y": "y"}, regs=["S-comp"],
                      projects=["S-y"])
    assert _nested_of(comp_only, "S-y") is None
    # Registering on the Component is still refused (it is inside a backfill
    # project), with the line for a scope that is no project itself.
    on_comp = _nested_of(comp_only, "S-comp")
    assert on_comp["relation"] == "inside" and on_comp["self_project"] is False
    both = _Tree(edges=[("S-a", "S-b"), ("S-a", "S-c")], pins={"S-c": "c"}, regs=["S-b"])
    assert _nested_of(both, "S-a")["scope_id"] == _G + "S-c"          # a pinned hit first


def test_the_project_itself_never_counts():
    """A row naming this scope as a conflict (a narrower cycle, or a reply
    that repeats it) is dropped, and so is a row the query cannot have made;
    the ``self`` row only says whether this scope is a project."""
    rows = [{"relation": "inside", "scope_id": SCOPE, "project_key": "proj"},
            {"relation": "sideways", "scope_id": _G + "S-x", "project_key": "x"},
            {"relation": "contains", "scope_id": "", "project_key": "y"},
            {"relation": "self", "scope_id": SCOPE}, "junk", None]
    assert R.nested_project(SCOPE, read=lambda q, p: rows) is None
    cyc = _Tree(edges=[("S-a", "S-b"), ("S-b", "S-a")], pins={"S-a": "a"})
    assert _nested_of(cyc, "S-a") is None and _nested_of(cyc, "S-b")["scope_id"] == _G + "S-a"
    # A self row for another scope never marks this one.
    other = [{"relation": "inside", "scope_id": _G + "S-x", "project_key": "x"},
             {"relation": "self", "scope_id": _G + "S-x"}]
    assert R.nested_project(SCOPE, read=lambda q, p: other)["self_project"] is False


def test_default_read_is_the_variable_length_read_with_retry(monkeypatch):
    """The variable-length read uses ``graph._vlp_query_read`` (the read
    that retries a planner crash), not the plain read."""
    from neptune_memory import graph
    asked = []
    monkeypatch.setattr(graph, "_vlp_query_read", lambda q, p: asked.append((q, p)) or [])
    monkeypatch.setattr(WS, "graph_read", lambda q, p: pytest.fail("plain read used"))
    assert R.nested_project(SCOPE) is None and asked == [(R.NESTED, {"sid": SCOPE})]


@pytest.mark.parametrize("label,key,shown", [
    ("Team", "team", '"Team"'),
    (None, "team-a", '"team-a"'),
    ("S-00000123abcd", "team", '"team"'),        # an id-shaped label is never shown
    ("a\nb", None, "another backfill project"),
    ('say "hi"', None, "another backfill project"),
    ("*bold* [x](y)", "k", '"k"'),               # markup never reaches the line
    ("x" * 81, None, "another backfill project"),
    (None, None, "another backfill project"),
])
def test_lines_name_the_other_project_in_plain_words(label, key, shown):
    for rel, where in (("inside", "is inside"), ("contains", "contains")):
        hit = {"relation": rel, "scope_id": _G + "S-00000123abcd", "label": label,
               "project_key": key}
        for pinned, me in ((False, False), (True, False), (False, True)):
            line = R.nested_line(dict(hit, self_project=me), pinned=pinned)
            assert owner_text_ok(line) and "\n" not in line and "S-00000123" not in line, line
            assert line.startswith(f"This project {where} ") and shown in line, line
            assert "nothing was changed" in line
            if pinned or me:    # a pair: neither project can take the sources
                assert line.endswith(R.NESTED_PAIR.split("nothing was changed. ")[1])
            else:               # the other project can, or a new top-level one
                assert "Add the sources to" in line and "start a separate project with a new " \
                    "name" in line
        pair = R.nested_line(dict(hit, self_project=True), status=True)
        assert owner_text_ok(pair) and shown in pair and "reads the inner one's sources" in pair
        assert pair.endswith("Until then neither project takes new sources.")
        lone = R.nested_line(dict(hit, self_project=False), status=True)
        assert owner_text_ok(lone) and shown in lone and "neither" not in lone
        assert "no sources can be added here" in lone and "Add the sources to" in lone


def test_operator_line_names_no_scope_id():
    """register, pin and status run on the bootstrap agent's own path, and
    the agent repeats ids it reads, so the operator line names no scope id."""
    for hit in ({"relation": "inside", "scope_id": _G + "S-0000a1b2c3d4", "project_key": "t"},
                {"relation": "contains", "scope_id": _G + "S-0000a1b2c3d4", "project_key": None}):
        line = R.nested_detail("register", hit)
        assert "S-0000a1b2" not in line and "scope/" not in line
        assert line.endswith("nested backfill projects are refused")
    assert "pinned as 'tt'" in R.nested_detail("pin", {"relation": "inside", "project_key": "tt"})
    # A key not fit to show (id-shaped, or outside the key grammar) is not printed.
    for bad in ("S-00000123abcd", "a b\nc", "x" * 60):
        line = R.nested_detail("pin", {"relation": "inside", "project_key": bad})
        assert "a pinned project" in line and bad not in line


def _nested_hit(rel="inside", me=False):
    return {"relation": rel, "scope_id": _G + "S-0000a1b2c3d4", "label": "Team",
            "project_key": "team", "self_project": me}


@pytest.mark.parametrize("rel", ["inside", "contains"])
@pytest.mark.parametrize("pinned,me", [(False, False), (True, False), (False, True)])
def test_register_refuses_a_nested_project_before_anything_else(rel, pinned, me, capsys):
    """Refused with exit 3 before the reader answer, the registry read,
    the root check and any write; the line names the other project."""
    pin = PinState(pinned=True, v2=True, project_key="proj") if pinned else None

    class D(RegDeps):
        def answer(self, scope, qid):
            raise AssertionError("the reader answer is read after the nesting check")

        def read_registry(self, scope):
            raise AssertionError("the registry is read after the nesting check")

        def check_root(self, *a):
            raise AssertionError("the root is checked after the nesting check")

    d = D(pin=pin)
    d.nested = _nested_hit(rel, me)
    assert _register(d) == cli.NEEDS_PERSON
    captured = capsys.readouterr()
    assert captured.out.splitlines() == [R.nested_line(d.nested, pinned=pinned)]
    assert (R.NESTED_PAIR if pinned or me else R.NESTED_LINE).split("{")[0] in captured.out
    assert owner_text_ok(captured.out) and '"Team"' in captured.out
    assert "S-0000a1b2c3d4" not in captured.out + captured.err
    assert "pinned as 'team'" in captured.err
    assert (d.created, d.updates, d.decisions, d.members, d.revokes) == ([], [], [], [], [])
    assert d.nested_reads == 1


def test_register_allows_a_project_with_no_other_project_and_reruns_unchanged(capsys):
    """A sibling (or no other project at all) is no hit, so register writes as
    before; the re-run with the same command is unchanged, because the
    project's own pin is never a hit."""
    d = RegDeps(pin=PinState(pinned=True, v2=True, project_key="proj"))
    assert _register(d) == cli.OK and len(d.created) == 1
    assert RG.REGISTERED in _out_ok(capsys)
    assert _register(d) == cli.OK and len(d.created) == 1
    assert RG.UNCHANGED in _out_ok(capsys) and d.nested_reads == 2


def test_the_real_check_reads_only_this_graph(monkeypatch, capsys):
    """The wiring: register's own ``Deps.nested_project`` sends ``R.NESTED``
    through ``graph._vlp_query_read``, the read of the graph this process is
    configured for (the fake routes by ``NEPTUNE_GRAPH_ID``), so the same
    scope ids nested on graph A are not a conflict on graph B."""
    graphs = {"g-example001": _Tree(edges=[("S-team", "S-00000123abcd")],
                                    pins={"S-team": "team"}, labels={"S-team": "Team"}),
              "g-example002": _Tree(edges=[("S-team", "S-00000123abcd")])}
    import os
    from neptune_memory import graph
    monkeypatch.setattr(graph, "_vlp_query_read",
                        lambda q, p: graphs[os.environ["NEPTUNE_GRAPH_ID"]].read(q, p))

    class D(RegDeps):
        nested_project = RG.Deps.nested_project

    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-example002")
    d = D()
    assert _register(d) == cli.OK and len(d.created) == 1
    assert graphs["g-example002"].asked == [(R.NESTED, {"sid": SCOPE})]
    assert graphs["g-example001"].asked == []
    capsys.readouterr()
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-example001")
    d = D()
    assert _register(d) == cli.NEEDS_PERSON and d.created == []
    assert '"Team"' in _out_ok(capsys)
