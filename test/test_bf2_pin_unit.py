# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 ``pin`` and the pin state every v2 verb checks
(test plan §3.16; design R16, R42, R12).

U tier: no graph. The pin read, the template ledger, the template and the
typed tools are injected.
"""
import hashlib
import json
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(TEST_DIR))

from neptune_memory.backfill import cli  # noqa: E402
from neptune_memory.backfill import pin as P  # noqa: E402
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402
from neptune_memory.bootstrap_engine import pinning  # noqa: E402

MIN_COLLECTED = 35

SCOPE = "https://g.example/scope/S-0000456789ab"


def _state(**over):
    s = {"ok": True, "scope_id": "scope/S-0000456789ab", "pinned": True,
         "procedure_id": "PR-0000000a", "version_id": "PR-0000000a/v/1", "project_key": "pkg",
         "template_digest": "d" * 64, "template_version": 12, "version_present": True,
         "template_digest_current": "d" * 64, "drift": False}
    s.update(over)
    return s


# ── pin state (R42) ───────────────────────────────────────────────────────

def _st(raw, first=12, **over):
    return P.state(SCOPE, project_state=lambda s: _state(**over), raw_version=lambda vid: raw,
                   first_v2=lambda: first)


def test_state_v2_needs_integer_at_or_above_first_v2():
    st = _st(12)
    assert st.pinned and st.v2 and st.project_key == "pkg" and st.template_version == 12
    assert not _st(11).v2
    # The tv8 pins write the string "8": a string is never v2, whatever it says.
    assert not _st("8", first=8).v2 and not _st("12").v2 and not _st(True, first=1).v2
    assert not _st(12, first=None).v2   # no ledger entry: every pin is legacy
    assert not _st(12, pinned=False).pinned


def test_legacy_line_passes_owner_text():
    assert owner_text_ok(P.LEGACY_LINE)
    assert P.LEGACY_LINE.lower().startswith("this project needs to be moved to the new backfill first")


# ── the pin verb (R16, R12 Order) ─────────────────────────────────────────

import argparse  # noqa: E402
import re  # noqa: E402

RULES = ("```construal-rules nm-norun reason=model-prompt\n"
         "Record only decisions the unit states.\n```\n")
TEMPLATE = ("Stop: this project needs a newer NeptuneMemory on this computer.\n"
            "Parameters:\n- engine_key (required): set by neptune-memory-backfill; never fill it by hand\n"
            "---\nproject_key: {{project_key}}\nscope: {{scope_id}}\n"
            "template_version: {{template_version}}\n" + RULES)
WORDS = "Yes, start the backfill for pkg."


def _ledger_for(text, key="12"):
    return {key: {"engine": "backfill-v2", "file": "t.md",
                  "sha256": hashlib.sha256(text.encode()).hexdigest()}}


class PinDeps(P.Deps):
    def __init__(self, *, template=TEMPLATE, ledger=None, pin=None, consent=(True, None),
                 session="s-1", worker=False, stored=None, digest_won=True):
        self.template, self._ledger = template, ledger if ledger is not None else _ledger_for(template)
        self._pin = pin or P.PinState(pinned=False)
        self._consent, self._session, self._worker = consent, session, worker
        self.stored, self._digest_won = stored, digest_won
        self.calls = []

    def session(self):
        return self._session

    def in_worker(self):
        return self._worker

    def consent(self, scope):
        return self._consent

    def start_words(self, scope):
        return WORDS

    def pin_state(self, scope):
        return self._pin

    nested = None

    def nested_project(self, scope):
        # Hermetic: the other backfill project a test gives.
        return self.nested

    def ledger(self):
        return self._ledger

    def read_template(self, name):
        assert name == "t.md"
        return self.template.encode()

    def create(self, doc):
        self.calls.append(("create", doc))
        return {"id": doc["@id"]}

    def procedure_update(self, pid, body, expected_version):
        self.calls.append(("update", pid, expected_version))
        if self.stored is None:
            self.stored = body
        return {"id": pid, "version_id": f"{pid}/v/{expected_version + 1}",
                "current_version": expected_version + 1}

    def procedure_get(self, pid):
        self.calls.append(("get", pid))
        return {"id": pid, "body": self.stored, "current_version": 1,
                "version_id": f"{pid}/v/1"}

    def write_digest(self, **kw):
        self.calls.append(("digest", kw))
        return self._digest_won

    def has_decision(self, scope):
        return getattr(self, "has", True)

    def decision_record(self, **kw):
        self.calls.append(("decision", kw))
        return {"id": "D-p", "scaffold_position": "P-p", "scaffold_argument": "A-p",
                "scaffold_evidence": "EV-p"}

    def scope_add_member(self, scope, entity):
        self.calls.append(("member", entity))
        return {}

    def notify(self, scope, kind, **kw):
        self.calls.append(("notify", kind))
        return True


def _pin_ctx():
    return cli.Context(verb="pin", args=argparse.Namespace(scope="S-0000456789ab"),
                       scope_iri=SCOPE, environ={}, extra=["--project-key", "pkg"], out=sys.stdout)


def _kinds(d):
    return [c[0] for c in d.calls]


def _lines_ok(capsys):
    out = capsys.readouterr().out
    assert all(owner_text_ok(l) for l in out.splitlines()), out
    return out


def test_new_pin_creates_procedure_version_then_digest(capsys):
    d = PinDeps()
    assert P.handler(_pin_ctx(), deps=d) == cli.OK
    assert _kinds(d) == ["create", "update", "digest", "get", "decision", "member", "member",
                         "member"]
    doc = d.calls[0][1]
    assert doc["@type"] == "memory:Procedure" and doc["memory:project_key"] == "pkg"
    assert doc["dcterms:isPartOf"] == SCOPE and doc["@id"] == P.procedure_id(SCOPE)
    assert d.calls[1][2] == 0  # the first version, from expected_version 0
    dig = d.calls[2][1]
    assert dig["digest"] == hashlib.sha256(TEMPLATE.encode()).hexdigest()
    assert dig["vid"].endswith("/v/1")
    dec = d.calls[4][1]
    assert dec["question"] == "Which backfill procedure does this project run?"
    assert dec["human_statement"] == WORDS and dec["scope_id"] == SCOPE
    assert "{{" not in d.stored and "project_key: pkg" in d.stored
    _lines_ok(capsys)


def test_template_version_int():
    d = PinDeps()
    P.handler(_pin_ctx(), deps=d)
    (dig,) = [c[1] for c in d.calls if c[0] == "digest"]
    assert isinstance(dig["tv"], int) and not isinstance(dig["tv"], bool) and dig["tv"] == 12
    assert "template_version: 12" in d.stored


def test_idempotent_repin_writes_nothing(capsys):
    body = P.render(TEMPLATE, project_key="pkg", scope_iri=SCOPE, template_version=12)
    pinned = P.PinState(pinned=True, v2=True, procedure_id="PR-x", version_id="procedure/PR-x/v/1",
                        project_key="pkg", template_digest=hashlib.sha256(TEMPLATE.encode()).hexdigest(),
                        template_version=12)
    d = PinDeps(pin=pinned, stored=body)
    assert P.handler(_pin_ctx(), deps=d) == cli.OK
    assert _kinds(d) == ["get"]
    _lines_ok(capsys)


def test_pin_records_the_project_key_for_the_app():
    """A pin writes its key into the project's local status file,
    where the KiroCrew app's ``/backfill/*`` routes find the project's scope;
    a refused pin writes none."""
    from neptune_memory.backfill import local_status
    assert P.handler(_pin_ctx(), deps=PinDeps(worker=True)) == cli.REFUSED
    assert local_status.read(SCOPE) is None
    assert P.handler(_pin_ctx(), deps=PinDeps()) == cli.OK
    assert local_status.read(SCOPE)["project_key"] == "pkg"


def test_pin_refuses_in_worker_context(capsys):
    d = PinDeps(worker=True)
    assert P.handler(_pin_ctx(), deps=d) == cli.REFUSED and d.calls == []
    assert re.search(r"(?i)cannot (be )?pin(ned)? from inside a running task", _lines_ok(capsys))


def test_pin_refuses_without_yes_consent(capsys):
    for cause in ("no-consent", "consent-expired"):
        d = PinDeps(consent=(False, cause))
        assert P.handler(_pin_ctx(), deps=d) == cli.REFUSED
        assert "create" not in _kinds(d) and "update" not in _kinds(d)
    _lines_ok(capsys)


def test_pin_refuses_without_session(capsys):
    d = PinDeps(session=None)
    assert P.handler(_pin_ctx(), deps=d) == cli.ERROR and d.calls == []
    _lines_ok(capsys)


def test_leftover_placeholder_refused(capsys):
    t = TEMPLATE + "channel: {{report_channel}}\n"
    d = PinDeps(template=t, ledger=_ledger_for(t))
    assert P.handler(_pin_ctx(), deps=d) == cli.REFUSED and d.calls == []
    assert re.search(r"(?i)unfilled placeholder", _lines_ok(capsys))


def test_pin_refuses_body_without_construal_rules(capsys):
    t = TEMPLATE.replace(RULES, "")
    d = PinDeps(template=t, ledger=_ledger_for(t))
    assert P.handler(_pin_ctx(), deps=d) == cli.ERROR and d.calls == []
    assert re.search(r"(?i)construal rules", _lines_ok(capsys))


def test_render_at_threshold_refused(capsys):
    # the render shortens the placeholders, so pad past the threshold after render
    t = TEMPLATE + "x" * (P.MAX_BODY_BYTES - len(TEMPLATE) + 60)
    d = PinDeps(template=t, ledger=_ledger_for(t))
    assert P.handler(_pin_ctx(), deps=d) == cli.ERROR and d.calls == []
    _lines_ok(capsys)


@pytest.mark.parametrize("ledger", [{}, {"8": {"engine": "tv8"}},
                                    {"12": {"engine": "backfill-v2", "file": "t.md",
                                            "sha256": "0" * 64}}])
def test_no_matching_v2_template_refused(ledger, capsys):
    d = PinDeps(ledger=ledger)
    assert P.handler(_pin_ctx(), deps=d) == cli.ERROR and d.calls == []
    _lines_ok(capsys)


def test_readback_mismatch_exit1(capsys):
    d = PinDeps(stored="something else")
    assert P.handler(_pin_ctx(), deps=d) == cli.ERROR
    assert "decision" not in _kinds(d)
    assert re.search(r"(?i)stored copy does not match", _lines_ok(capsys))


def test_lost_digest_cas_writes_no_decision(capsys):
    d = PinDeps(digest_won=False)
    assert P.handler(_pin_ctx(), deps=d) == cli.NEEDS_PERSON
    assert "decision" not in _kinds(d)
    _lines_ok(capsys)


def test_pin_on_legacy_pin_exit2(capsys):
    d = PinDeps(pin=P.PinState(pinned=True, v2=False, procedure_id="PR-old",
                               version_id="procedure/PR-old/v/1", project_key="pkg"))
    assert P.handler(_pin_ctx(), deps=d) == cli.REFUSED
    assert _kinds(d) == ["notify"]
    _lines_ok(capsys)


# ── no pin inside, or above, another backfill project ───────────────────

def _hit(rel):
    return {"relation": rel, "scope_id": "https://g.example/scope/S-0000c3d4e5f6",
            "label": "Team", "project_key": "team"}


@pytest.mark.parametrize("rel", ["inside", "contains"])
def test_pin_refuses_a_nested_scope_and_writes_nothing(rel, capsys):
    """Exit 3 before CreateEntity, ProcedureUpdate, the digest or
    the decision; the line names the other project, stderr its key and
    neither stream its scope id."""
    from neptune_memory.backfill import registry
    d = PinDeps()
    d.nested = _hit(rel)
    assert P.handler(_pin_ctx(), deps=d) == cli.NEEDS_PERSON and d.calls == []
    got = capsys.readouterr()
    assert got.out.splitlines() == [registry.nested_line(d.nested, pinned=False)]
    assert owner_text_ok(got.out) and '"Team"' in got.out
    assert "S-0000c3d4e5f6" not in got.out + got.err and "pinned as 'team'" in got.err
    from neptune_memory.backfill import local_status
    assert local_status.read(SCOPE) is None     # a refused pin records no key either


def test_a_pinned_pair_is_refused_too_and_a_lone_repin_is_unchanged(capsys):
    """A pair pinned before the nested-project check: even the identical re-pin is refused,
    with the line for a person (neither project can take the sources). The
    same re-pin with no other project is unchanged: the own pin never counts."""
    from neptune_memory.backfill import registry
    body = P.render(TEMPLATE, project_key="pkg", scope_iri=SCOPE, template_version=12)
    pinned = P.PinState(pinned=True, v2=True, procedure_id="PR-x", version_id="procedure/PR-x/v/1",
                        project_key="pkg", template_digest=hashlib.sha256(TEMPLATE.encode()).hexdigest(),
                        template_version=12)
    d = PinDeps(pin=pinned, stored=body)
    d.nested = _hit("contains")
    assert P.handler(_pin_ctx(), deps=d) == cli.NEEDS_PERSON and d.calls == []
    assert capsys.readouterr().out.strip() == registry.nested_line(d.nested, pinned=True)
    d = PinDeps(pin=pinned, stored=body)
    assert P.handler(_pin_ctx(), deps=d) == cli.OK and _kinds(d) == ["get"]
    assert P.SAME in _lines_ok(capsys)


def test_pin_deps_asks_the_registry_check(monkeypatch):
    """``pin.Deps.nested_project`` is the one bounded read register and
    status make (``registry.nested_project`` over ``registry.NESTED``)."""
    from neptune_memory import graph
    from neptune_memory.backfill import registry
    asked = []
    # The variable-length read with its retry.
    monkeypatch.setattr(graph, "_vlp_query_read", lambda q, p: asked.append((q, p)) or [])
    assert P.Deps().nested_project(SCOPE) is None
    assert asked == [(registry.NESTED, {"sid": SCOPE})]


def test_drift_false_after_pin():
    """The digest pin writes is the one pinning.project_state compares."""
    d = PinDeps()
    P.handler(_pin_ctx(), deps=d)
    (dig,) = [c[1] for c in d.calls if c[0] == "digest"]
    assert dig["digest"] == P.template_digest(TEMPLATE.encode())


def test_half_made_pin_is_completed_not_recreated(capsys):
    """A crash after CreateEntity and before the first version: the next pin
    writes v/1 on the same procedure, with no second CreateEntity."""
    d = PinDeps(pin=P.PinState(pinned=True, procedure_id="PR-0000abcd", project_key="pkg"))
    assert P.handler(_pin_ctx(), deps=d) == cli.OK
    assert _kinds(d)[:2] == ["update", "digest"] and d.calls[0][1:] == ("procedure/PR-0000abcd", 0)
    _lines_ok(capsys)


def test_pin_decision_failure_is_healed_on_replay(capsys):
    """The pin was written but its DecisionRecord
    failed; the verb says so, and the next run records it without a new
    version."""
    d = PinDeps()
    real = d.decision_record
    d.decision_record = lambda **kw: {"error": "boom"}
    assert P.handler(_pin_ctx(), deps=d) == cli.ERROR
    assert re.search(r"(?i)run this again", _lines_ok(capsys))
    pinned = P.PinState(pinned=True, v2=True, procedure_id=P.procedure_id(SCOPE),
                        version_id=P.procedure_id(SCOPE) + "/v/1", project_key="pkg",
                        template_digest=hashlib.sha256(TEMPLATE.encode()).hexdigest(),
                        template_version=12)
    d2 = PinDeps(pin=pinned, stored=d.stored)
    d2.has = False
    assert P.handler(_pin_ctx(), deps=d2) == cli.OK
    assert [k for k in _kinds(d2) if k in ("update", "digest", "decision")] == ["decision"]
    d3 = PinDeps(pin=pinned, stored=d.stored)
    d3.has = True
    assert P.handler(_pin_ctx(), deps=d3) == cli.OK and "decision" not in _kinds(d3)
    _lines_ok(capsys)


# ── the shipped v2 template and its ledger entry (R16, R42, R15) ──────────
# These rows read the committed files through the real ``Deps.ledger``
# and ``Deps.read_template``.

STOP_LINE = "Stop: this project needs a newer NeptuneMemory on this computer."
ENGINE_KEY_DESC = "set by neptune-memory-backfill; never fill it by hand"
DIRECTIVE = "~/.local/bin/neptune-memory-backfill step --project <project_key>"
#: integrations/kirocrew/nmcore ``_TEMPLATE_VERSION_RE`` (the app reads the
#: pinned version with it; re-stated here so a U test needs no app import).
TEMPLATE_VERSION_RE = re.compile(r"^template_version:\s*(\S+)", re.MULTILINE)
#: Worst case pin renders: the longest project key PROJECT_KEY accepts and a
#: 12-hex scope id (ScopeCreate(ensure=True) ids, the widest).
LONGEST_KEY = "p" + "k" * 48
WIDE_SCOPE = "https://g.example/scope/S-0000456789ab"


def _shipped():
    """The newest ``backfill-v2`` ledger entry: the template ``pin`` uses.
    Editing the template adds a key (resources/procedures/README.md); the
    older keys stay, so the first v2 number (the planner's threshold) holds."""
    ledger = json.loads(P.LEDGER.read_text(encoding="utf-8"))
    key, entry = max(((k, e) for k, e in ledger.items() if e.get("engine") == P.ENGINE),
                     key=lambda ke: int(ke[0]))
    return int(key), entry, (P.PROCEDURES / entry["file"]).read_bytes()


def _Ctx(scope=SCOPE):
    return argparse.Namespace(scope_iri=scope)


def _Args(key):
    return argparse.Namespace(project_key=key)


class ShippedDeps(PinDeps):
    """``PinDeps`` with the real ledger and template readers."""
    ledger = P.Deps.ledger
    read_template = P.Deps.read_template


def test_shipped_ledger_matches_template():
    """lint::test_ledger_matches_template + test_ledger_engine_field: every
    ledger entry names its engine; the newest ``backfill-v2`` entry's file is
    under resources/procedures and its sha256 is that file's. Template 10
    stays as the first v2 number; an edit of the file made key 11,
    so key 10's recorded sha256 no longer matches and ``pin`` never takes it."""
    ledger = json.loads(P.LEDGER.read_text(encoding="utf-8"))
    assert ledger and all(isinstance(e, dict) and e.get("engine") for e in ledger.values())
    tv, entry, data = _shipped()
    assert set(entry) == {"engine", "file", "sha256"}
    assert "/" not in entry["file"] and entry["file"].endswith(".md")
    assert hashlib.sha256(data).hexdigest() == entry["sha256"]
    assert P.find_template(ledger, P.Deps().read_template) == (tv, data)
    # Key 12 (rule 3 no longer asks for a reason per option; rule 13: an
    # argument's reason is stated in the unit). Key 13 (rule 12: a rejected
    # option's reason keeps its own stance; rule 14: an open issue quotes the
    # unit). Key 14 (rules 13 and 14: a choice or open question stated without
    # a reason is recorded, quoting the sentence that records it). Key 15
    # (step 1 is the directive by project key, step --project <project_key>).
    # R43 under key 16 ("After the first run" names the daily nm-<key>-sync job).
    # Key 17 (rule 15: the enrich rule; the "Run key" section is dropped and
    # two lines shortened to keep the body under 4 KB).
    assert tv == 17 and min(int(k) for k, e in ledger.items() if e.get("engine") == P.ENGINE) == 10
    assert len({ledger[k]["sha256"] for k in ("10", "11", "12", "13", "14", "15", "16")}
               | {entry["sha256"]}) == 8


def test_shipped_template_body_contract():
    """R16, R42, R15: the rendered body passes ``check_body`` (no leftover
    token, construal-rules block, under 4 KB); its first line is the stop line
    an old decomposer reads; it declares ``engine_key`` required with its fixed
    description; it carries ``template_version: <ledger key>`` and the one
    byte-equal step directive; no ``report_channel``."""
    from neptune_memory.decompose import _parse_signature_params
    tv, _entry, data = _shipped()
    text = data.decode("utf-8")
    body = P.render(text, project_key=LONGEST_KEY, scope_iri=WIDE_SCOPE, template_version=tv)
    P.check_body(body)
    assert body.splitlines()[0] == STOP_LINE
    params = {p["name"]: p for p in _parse_signature_params(body)}
    assert params["engine_key"]["required"] is True
    assert params["engine_key"]["description"] == ENGINE_KEY_DESC
    assert [p for p in params.values() if p["required"]] == [params["engine_key"]]
    m = TEMPLATE_VERSION_RE.search(body)
    assert m and int(m.group(1)) == tv
    assert "report_channel" not in text
    assert body.count(DIRECTIVE) == 1
    assert P.rules_block(body)
    for section in ("Parameters:", "Outputs:", "Exit Criteria:"):
        assert f"\n{section}\n" in body


def test_pin_uses_package_template(tmp_path, monkeypatch):
    """A stale copy of the v2 template in the test HOME's skill dirs is
    never read: the pin's digest is the package file's sha256 and the stored
    body is the package file rendered."""
    home = tmp_path / "home"
    for rel in (".kiro/crew/skills/neptune-memory-bootstrap/resources/procedures",
                ".kiro/skills/neptune-memory-bootstrap/resources/procedures"):
        (home / rel).mkdir(parents=True)
        (home / rel / "project-backfill-v2-template.md").write_text("stale v3 copy {{project_key}}")
    monkeypatch.setenv("HOME", str(home))
    tv, _entry, data = _shipped()
    d = ShippedDeps()
    assert P._pin(_Ctx(), _Args("pkg"), d) == cli.OK
    (digest,) = [c[1] for c in d.calls if c[0] == "digest"]
    assert digest["digest"] == hashlib.sha256(data).hexdigest() and digest["tv"] == tv
    assert d.stored == P.render(data.decode(), project_key="pkg", scope_iri=SCOPE,
                                template_version=tv)


# ── a project still pinned at template 14 ───────────────────────────────────

#: The "After the first run" line R43 changed under key 16, and the line of 15
#: and earlier it replaced.
AFTER_16 = "Enable-sync's daily nm-<project_key>-sync job syncs the project; so does running step 1 again."
AFTER_15 = "The project syncs when a person runs step 1 again; this release schedules no daily job."


#: The edits key 17 made to 16, as (16's text, 17's text).
EDITS_17 = (
    ("Reads every enabled source registered in this project and records its decisions. The "
     "run is planned in code; the steps below are the operator's.\n",
     "Records the decisions of this project's enabled sources; the steps below are the "
     "operator's.\n"),
    ("    status_record      The project's backfill status record and local status file\n",
     "    status_record      The project's status record and local status file\n"),
    ("    run_report         One report, emitted by the task that settles the run\n",
     "    run_report         One report from the task that settles the run\n"),
    ("## Run key\n\n`step` chooses it: `initial` when the pin has no run; the newest run's key "
     "while that run is unsettled; otherwise `inc-<UTC yyyy-mm-dd>-<n>`, n = 1 + runs settled "
     "that day. Only run scopes holding a backfill task count. A `repair-…` key is never "
     "resumed.\n\n## After the first run",
     "## After the first run"),
)


def _rule_15(text):
    (line,) = [ln for ln in text.splitlines() if ln.startswith("15. ")]
    return line


def _template_16():
    """Template 16's bytes, rebuilt from the shipped 17 by undoing its edits
    (:data:`EDITS_17`) and its rule 15. The ledger's key-16 sha256 proves the
    rebuild is byte-exact."""
    t17 = _shipped()[2].decode("utf-8")
    t16 = t17.replace(_rule_15(t17) + "\n", "")
    for old16, new17 in EDITS_17:
        assert t16.count(new17) == 1, new17
        t16 = t16.replace(new17, old16)
    ledger = json.loads(P.LEDGER.read_text(encoding="utf-8"))
    assert hashlib.sha256(t16.encode()).hexdigest() == ledger["16"]["sha256"]
    return t16


def _template_15():
    """Template 15's bytes, rebuilt from 16 (itself rebuilt from the shipped
    17, :func:`_template_16`): R43 changed only the "After the first run"
    line. The ledger's key-15 sha256 proves the rebuild is byte-exact."""
    t16 = _template_16()
    assert t16.count(AFTER_16) == 1
    t15 = t16.replace(AFTER_16, AFTER_15)
    ledger = json.loads(P.LEDGER.read_text(encoding="utf-8"))
    assert hashlib.sha256(t15.encode()).hexdigest() == ledger["15"]["sha256"]
    return t15


def _template_14():
    """Template 14's bytes, rebuilt from 15 (itself rebuilt from the shipped
    16, :func:`_template_15`): key 15 changed only step 1 (the directive by
    project key). The ledger's key-14 sha256 proves the rebuild is byte-exact,
    so the rows below read the real template 14."""
    t15 = _template_15()
    t14 = t15.replace(
        "```bash nm-run expect-exit=0|3|4|6 params=project_key\n" + DIRECTIVE + "\n```",
        "```bash nm-run expect-exit=0|3|4|6 params=scope_id\n"
        "~/.local/bin/neptune-memory-backfill step --scope <scope_id>\n```").replace(
        "go on to step 2. Any other exit: show",
        "go on to step 2. Any other exit (2 is not listed above): show")
    ledger = json.loads(P.LEDGER.read_text(encoding="utf-8"))
    assert hashlib.sha256(t14.encode()).hexdigest() == ledger["14"]["sha256"]
    return t14


def _first_v2_shipped():
    return min(int(k) for k, e in json.loads(P.LEDGER.read_text(encoding="utf-8")).items()
               if e.get("engine") == P.ENGINE)


def pin14_state(scope=SCOPE):
    """A 14 pin as ``pin.state`` reads it: v2 is computed from the raw version
    14 and the shipped ledger's first v2 number, never injected."""
    dig = hashlib.sha256(_template_14().encode()).hexdigest()
    pid = P.procedure_id(scope)
    return P.state(scope, project_state=lambda s: _state(
        procedure_id=pid, version_id=pid + "/v/1", template_digest=dig, template_version=14),
        raw_version=lambda vid: 14, first_v2=_first_v2_shipped)


def _pin14():
    body = P.render(_template_14(), project_key="pkg", scope_iri=SCOPE, template_version=14)
    return pin14_state(), body


def test_a_template_14_pin_is_v2_and_its_rules_are_template_15s():
    """A 14 pin reads as v2 (14 >= the ledger's first v2 number), so ``step``,
    ``register`` and the executor take it; the executor reads only its
    construal-rules block, which is template 16's byte for byte, so its runs
    construe exactly as a 16 pin's (17 adds rule 15:
    :func:`test_template_17_adds_rule_15_and_changes_no_other_rule`). Its body
    differs from 15 only in the agent-facing step 1, and from 16 also in
    "After the first run"; no verb runs either (the planner is code)."""
    assert P.is_v2(14, _first_v2_shipped())
    st = pin14_state()
    assert st.v2 and st.template_version == 14 and st.project_key == "pkg"
    _, body14 = _pin14()
    shipped = P.render(_template_16(), project_key="pkg", scope_iri=SCOPE, template_version=16)
    P.check_body(body14)
    assert P.rules_block(body14) == P.rules_block(shipped) is not None
    diff = [a for a, b in zip(body14.splitlines(), shipped.splitlines()) if a != b]
    # 4 lines differ from 15; 16 also changes "After the first run" (R43).
    assert len(body14.splitlines()) == len(shipped.splitlines()) and len(diff) == 5, diff
    assert AFTER_15 in diff, diff
    assert diff[0] == "template_version: 14", diff
    assert all("step" in ln or "params=" in ln or "Any other exit" in ln for ln in diff[1:]), diff


def test_a_template_15_pin_is_v2_and_its_rules_are_template_16s():
    """R43 (key 16) changed only "After the first run", which no verb runs: a
    15 pin, the version projects pinned after key 15 shipped hold, reads as v2 with
    its own digest, and its construal-rules block is template 16's byte for
    byte, so its runs construe as a 16 pin's."""
    t15 = _template_15()
    dig = hashlib.sha256(t15.encode()).hexdigest()
    pid = P.procedure_id(SCOPE)
    st = P.state(SCOPE, project_state=lambda s: _state(
        procedure_id=pid, version_id=pid + "/v/1", template_digest=dig, template_version=15),
        raw_version=lambda vid: 15, first_v2=_first_v2_shipped)
    assert st.v2 and st.template_version == 15 and st.template_digest == dig
    tv = 16
    body15 = P.render(t15, project_key="pkg", scope_iri=SCOPE, template_version=15)
    shipped = P.render(_template_16(), project_key="pkg", scope_iri=SCOPE, template_version=tv)
    P.check_body(body15)
    assert P.rules_block(body15) == P.rules_block(shipped) is not None
    diff = [(a, b) for a, b in zip(body15.splitlines(), shipped.splitlines()) if a != b]
    assert diff == [("template_version: 15", f"template_version: {tv}"), (AFTER_15, AFTER_16)], diff


def test_pin_on_a_template_14_project_moves_it_to_15_with_its_key(capsys, monkeypatch):
    """The working path off 14 is the ordinary ``pin`` (a re-pin): it writes
    the next version from the shipped template (17) with the same project key and the
    owner's ``start`` words, no new Procedure, and prints one plain line."""
    monkeypatch.setattr(P, "_remember_key", lambda scope, key: None)  # hermetic: no status file
    st, body14 = _pin14()
    d = ShippedDeps(pin=st, stored=body14)
    real_get, real_update = d.procedure_get, d.procedure_update
    # The stored body is the 14 render until the update lands.
    d.procedure_get = lambda pid: dict(real_get(pid), body=d.stored)

    def update(pid, body, expected_version):
        d.stored = body
        return real_update(pid, body, expected_version)

    d.procedure_update = update
    assert P.handler(_pin_ctx(), deps=d) == cli.OK
    assert capsys.readouterr().out.splitlines() == [P.PINNED]
    tv, _e, data = _shipped()
    kinds = _kinds(d)
    assert "create" not in kinds and kinds.count("update") == 1, kinds
    (upd,) = [c for c in d.calls if c[0] == "update"]
    assert upd[2] == 1  # the next version after v/1
    (dig,) = [c[1] for c in d.calls if c[0] == "digest"]
    assert dig["tv"] == tv == 17 and dig["digest"] == hashlib.sha256(data).hexdigest()
    assert d.stored == P.render(data.decode(), project_key="pkg", scope_iri=SCOPE, template_version=17)
    (dec,) = [c[1] for c in d.calls if c[0] == "decision"]
    assert dec["human_statement"] == WORDS

def test_interview_resume_takes_a_template_14_project():
    """Preflight's project lookup (the interview's resume) calls a 14-pinned
    project ``backfill-v2`` and resumes it, as for a 15 pin."""
    from neptune_memory.backfill import preflight_v2 as PV
    rows = [{"scope_id": "S-0000456789ab", "label": "Pkg", "parent_label": None,
             "created": "2026-11-01T00:00:00Z", "pin_key": "pkg", "tv": 14}]
    hits = PV.existing(rows, 10)
    assert hits[0]["engine"] == "backfill-v2"
    v = PV.verdict(hits, project_key="pkg", project_name="Pkg")
    assert v["verdict"] == "resume" and v["scope_id"] == "S-0000456789ab", v


def test_status_and_diagnose_never_read_the_pin_template():
    """``status`` (``--diagnose`` included) reads the registry, the run scopes
    and this computer's files, never the pin's version or template number, so
    a 14 pin shows exactly what a 15 pin shows. Held here so a later change
    that makes them template-aware comes with its own 14-pin rows."""
    import ast
    for mod in ("status", "diagnose"):
        src = (ROOT / "neptune_memory" / "backfill" / f"{mod}.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        names = {a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
                 for a in n.names}
        froms = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        assert not any(x == "pin" or x.endswith(".pin") for x in names | froms), (mod, names, froms)
        idents = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} \
            | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        banned = {"MEMORY_TEMPLATE_VER", "MEMORY_TEMPLATE_DIG", "pin_state", "is_v2",
                  "_is_v2_pin", "_first_v2", "_first_v2_template_number", "engine_key"}
        assert not idents & banned, (mod, idents & banned)
        assert "template_version" not in src and "template_digest" not in src, mod


def test_render_with_max_params_under_threshold():
    """R16 G15: the worst-case render pins; a template one byte over the
    threshold at the worst case is refused and writes no version."""
    tv, _entry, data = _shipped()
    d = ShippedDeps()
    assert P._pin(_Ctx(WIDE_SCOPE), _Args(LONGEST_KEY), d) == cli.OK
    worst = P.render(data.decode(), project_key=LONGEST_KEY, scope_iri=WIDE_SCOPE,
                     template_version=tv)
    pad = P.MAX_BODY_BYTES - len(worst.encode("utf-8"))
    assert pad > 0
    over = data.decode() + "x" * pad
    big = PinDeps(template=over)
    with pytest.raises(P.Refused) as e:
        P._pin(_Ctx(WIDE_SCOPE), _Args(LONGEST_KEY), big)
    assert e.value.line == P.TOO_LONG and not [c for c in big.calls if c[0] == "update"]


def test_template_17_adds_rule_15_and_changes_no_other_rule():
    """Key 17: its construal rules are 16's plus rule 15, the
    enrich rule (the method ``construal.ENRICH_HEADER`` no longer carries);
    rules 0 to 14 are byte for byte 16's, so a project pinned at 16 or below
    construes as before and is shown no handle table until it is pinned again
    (``construal.rules_enrich``). The rest of the body changes only by
    :data:`EDITS_17`."""
    from neptune_memory.backfill import construal as C
    tv, _e, data = _shipped()
    r17 = P.rules_block(P.render(data.decode(), project_key="pkg", scope_iri=SCOPE,
                                 template_version=tv))
    r16 = P.rules_block(P.render(_template_16(), project_key="pkg", scope_iri=SCOPE,
                                 template_version=16))
    assert r17 == r16 + _rule_15(r17) + "\n"
    assert C.rules_enrich(r17) and not C.rules_enrich(r16) and tv == C.ENRICH_TEMPLATE
    rule = _rule_15(r17)
    for word in ('"enriches"', "I1.P1", "I1", "read-only", "Only listed handles"):
        assert word in rule, word
    assert "enriches" not in C.ENRICH_HEADER and "{uid}" in C.ENRICH_HEADER
