# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 enrichment across linked units (cross-source links).

A unit is shown the claim chains of the units it links to as a handle table
(``construal.handle_table``) and may attach to one with ``enriches``:

* a reason for a linked Position (``I1.P1``): an Argument and Evidence under
  the unit's own pass ids, on that Position (``ibis:supports``);
* an option weighed for a linked Issue (a rejected entry naming ``I1``): the
  unit's own rejected Position responding to that Issue;
* a follow-up question (``I1``): the unit's own Issue, ``ibis:specializes``
  that Issue, decided by the unit's own Decision when decided.

The linked Issue's status and Decision never change. The real-shaped fixture
is valkey PR 47 and its merge commit 39d0f457 (live graph, 2026-11-30): the
commit's warrant says only that it is "titled as a versioning update", the
pull request gives the reason, "decided not to break existing redis clients".

Over the in-memory store (``test/_bf2/mem_store.MemStore``).
"""
import io
import json
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(TEST_DIR))

import neptune_memory.graph as graph  # noqa: E402
from _bf2.mem_store import BASE, MemStore  # noqa: E402
from neptune_memory.backfill import (  # noqa: E402
    cli, construal as C, coverage, delimiters, enrich as E, link as L, pin, records as R,
    writer as W,
)
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402
from neptune_memory.backfill.units import Unit, UnitRef  # noqa: E402
from neptune_memory.vocab import STATUS_REJECTED, STATUS_RESOLVED  # noqa: E402

MIN_COLLECTED = 73

#: The shipped template's rule 15 (template 17): the enrich method. A rules
#: block without it is a pin older than 17 (``test_a_pin_older_than_17_*``).
RULE_15 = next(ln for ln in pin.rules_block(
    (ROOT / "resources" / "procedures" / "project-backfill-v2-template.md").read_text(
        encoding="utf-8")).splitlines() if ln.startswith("15. "))
OLD_RULES = C.RULE_NO_CHOICE + "\n" + C.RULE_ONE_DECISION
RULES = OLD_RULES + "\n" + RULE_15
TAGS = {t: f"{BASE}concept/CT-{t}" for t in (
    R.TAG_UNIT, R.TAG_PASS, R.TAG_CONSTRUAL, R.TAG_CONSTRUED, R.TAG_DERIVED, R.TAG_MANIFEST)}
REPO = "valkey-io/valkey"
CODE_KEY, GH_KEY = f"code:github.com/{REPO}", f"github:github.com/{REPO}"
SHA = "39d0f457a2a332cd511e45a8b28e65524ff4dea6"
COMMIT_URL = f"https://github.com/{REPO}/commit/{SHA}"
PR_URL = f"https://github.com/{REPO}/pull/47"

COMMIT_BODY = (
    f"commit {SHA}\nAuthor: a <a@example.com>\nDate:   2024-03-28T00:00:00Z\n\n"
    "    Update server version and keep the Redis compatibility version (#47)\n\n"
    "    Introduce SERVER_NAME and SERVER_VERSION; REDIS_VERSION stays as the\n"
    "    compatibility version.\n\ndiff --git a/src/version.h b/src/version.h\n"
    "+#define SERVER_VERSION \"255.255.255\"\n")
PR_BODY = (
    f'GitHub review "Update server version" in repository {REPO} ({PR_URL})\n\n'
    "Pull request #47 by alice, merged.\n\n# Description\n\n"
    "We decided not to break existing redis clients, so REDIS_VERSION keeps reporting 7.2.4.\n"
    "Dropping REDIS_VERSION outright was considered and not done.\n"
    "When should REDIS_VERSION be removed? Maybe at 9.0, maybe never.\n")

QUESTION = "How should the server version be defined relative to the Redis compatibility version?"
ANSWER = ("Introduce separate SERVER_NAME/SERVER_VERSION defines and keep REDIS_VERSION as a "
          "compatibility version.")
COMMIT_WARRANT = "The commit is titled as a versioning update made for compatibility"
PR_REASON = "The project decided not to break existing redis clients"


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.setattr(graph, "_endpoint", None)
    monkeypatch.setattr(graph, "_client", None)
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:1")
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    for name in ("_query", "_query_write"):
        monkeypatch.setattr(graph, name, lambda *a, **k: pytest.fail("touched the graph"))


def _arg(claim, warrant, quote, stance="supports"):
    return {"claim": claim, "warrant": warrant, "qualifier": "probably", "rebuttal": None,
            "citations": [{"quote": quote}], "stance": stance}


COMMIT_SCRIPT = {"decisions": [{
    "question": QUESTION, "answer": ANSWER,
    "argument": _arg("A separate server version keeps Redis compatibility.", COMMIT_WARRANT,
                     "Introduce SERVER_NAME and SERVER_VERSION")}]}

#: The pull request's answer once it is shown the commit's chain as [I1].
PR_SCRIPT = {"decisions": [
    {"question": QUESTION, "answer": ANSWER, "enriches": "I1.P1",
     "argument": _arg("Keeping REDIS_VERSION avoids breaking clients.", PR_REASON,
                      "We decided not to break existing redis clients"),
     "rejected": [{"text": "Drop REDIS_VERSION outright",
                   "argument": _arg("It was considered and not done.", "the unit says so",
                                    "Dropping REDIS_VERSION outright was considered and not done",
                                    "opposes")}]}],
    "open_issues": [
    {"question": "When should REDIS_VERSION be removed?", "enriches": "I1",
     "positions": [{"text": "At 9.0", "argument": _arg(
         "9.0 is named as a time to remove it.", "no reason given",
         "Maybe at 9.0, maybe never.")}, {"text": "Never", "argument": None}]}]}


class _Scripted:
    name = "scripted"

    def __init__(self, script):
        self.script, self.calls, self.prompts = script, 0, []

    def describe(self):
        return {"harness": "none", "model": "scripted", "provider": "test"}

    def complete(self, prompt):
        self.calls += 1
        self.prompts.append(prompt)
        units = [dict(self.script.get(u.key, {"decisions": [], "open_issues": []}), unit=u.uid)
                 for u in prompt.units]
        return C.Completion(text=json.dumps({"schema_version": 1, "units": units}),
                            stop_reason="end_turn")


def _store():
    s = MemStore()
    proj = s.add_scope("scope/S-proj")
    s.add_scope("scope/S-harv", proj)
    s.plant("entity/X-reg", "SourceRegistration")
    for iri in TAGS.values():
        s.plant(iri, "Concept")
    return s


def _ctx(s, key):
    return R.Context(project=s.resolve("scope/S-proj"), harvested=s.resolve("scope/S-harv"),
                     registration=s.resolve("entity/X-reg"), source_key=key, tags=TAGS)


def _commit():
    return Unit(ref=UnitRef(adapter="code", root_id=f"github.com/{REPO}", unit_id=SHA, rev=SHA),
                canonical_url=COMMIT_URL, title="valkey: update server version", body=COMMIT_BODY,
                complete=True)


def _pr(links=(COMMIT_URL,)):
    return Unit(ref=UnitRef(adapter="github", root_id=f"github.com/{REPO}", unit_id="pull/47",
                            rev=1711584000000000),
                canonical_url=PR_URL, title="valkey: PR #47 Update server version", body=PR_BODY,
                complete=True, linked_urls=list(links) or None)


def _write(s, key, unit, script):
    con = _Scripted({unit.ref.key: script})
    res = W.Writer(s, _ctx(s, key), construer=con, rules=RULES).run([unit])[0]
    assert res.blocked is None, res.blocked
    return res, con


def _of(s, type_, **edges):
    return [i for i, n in s.nodes.items() if n["type"] == type_
            and all(v in n["edges"].get(k, []) for k, v in edges.items())]


def _commit_chain(s, c_res):
    """The commit's Issue and its adopted Position."""
    (iss,) = [i for i in _of(s, "Issue") if s.nodes[i]["props"].get("dcterms:description")
              == QUESTION]
    (pos,) = [p for p in _of(s, "Position", **{"ibis:responds-to": iss})
              if s.nodes[p]["edges"].get("memory:status") != [STATUS_REJECTED]]
    return iss, pos


def _snapshot(s, iri):
    n = s.nodes[iri]
    return (dict(n["props"]), {k: list(v) for k, v in n["edges"].items()})


# ── the handle table and the answer's enriches ─────────────────────────────

def test_handle_table_lists_issues_positions_and_flags_no_reason():
    t = C.handle_table([{"id": "i1", "question": "Q one?", "status": "resolved", "positions": [
        {"id": "p1", "text": "A", "status": "adopted", "warrants": ["because X"]},
        {"id": "p2", "text": "B", "status": "rejected", "warrants": ["No reason given"]},
        {"id": "p3", "text": "C", "status": "exploring", "warrants": []}]}])
    assert t.lines == ("[I1] (resolved) Q one?", "  [I1.P1] (adopted) A -- warrant: because X",
                       "  [I1.P2] (rejected) B -- NO REASON GIVEN",
                       "  [I1.P3] (exploring) C -- NO REASON GIVEN")
    assert t.targets == {"I1": "i1", "I1.P1": "p1", "I1.P2": "p2", "I1.P3": "p3"}


def test_handle_table_is_bounded():
    many = [{"id": f"i{n}", "question": "q" * 290, "status": "open",
             "positions": [{"id": f"p{n}.{m}", "text": "t" * 290, "warrants": ["w" * 290]}
                           for m in range(9)]} for n in range(40)]
    t = C.handle_table(many)
    assert sum(len(x) + 1 for x in t.lines) <= C.HANDLE_TABLE_CAP
    assert all(len([h for h in t.targets if h.startswith(f"I{n}.")]) <= C.MAX_HANDLE_POSITIONS
               for n in range(1, 21))


def _prompt(tables=None):
    return C.build_prompt([C.BatchUnit(key="k1", text=PR_BODY)], rules=RULES,
                          tables={"k1": tables} if tables else None)


def _answer(prompt, entry):
    d = prompt.delims
    body = json.dumps({"schema_version": 1, "units": [dict(entry, unit="u1")]})
    return f"{d.open(delimiters.CONSTRUAL_JSON)}\n{body}\n{d.close(delimiters.CONSTRUAL_JSON)}"


TABLE = C.HandleTable(lines=("[I1] (resolved) Q?", "  [I1.P1] (adopted) A -- NO REASON GIVEN"),
                      targets={"I1": BASE + "issue/I-x", "I1.P1": BASE + "position/P-x"})


def test_prompt_shows_the_table_as_data_with_the_rule():
    p = _prompt(TABLE)
    assert "[I1.P1] (adopted) A -- NO REASON GIVEN" in p.text
    assert C.ENRICH_HEADER.format(uid="u1") in p.text and '"enriches": null' in p.text
    assert BASE not in p.text  # the ids are the writer's, never sent
    assert p.units[0].handles == {"I1", "I1.P1"}
    assert C.ENRICH_ONLY not in p.text


@pytest.mark.parametrize("entry", [
    {"decisions": [dict(PR_SCRIPT["decisions"][0], rejected=[])]},
    {"decisions": [dict(PR_SCRIPT["decisions"][0], enriches="I1", rejected=[])]},
    {"open_issues": [PR_SCRIPT["open_issues"][0]]},
])
def test_valid_handles_are_accepted(entry):
    p = _prompt(TABLE)
    got = C.validate(_answer(p, dict({"decisions": [], "open_issues": []}, **entry)), p)
    assert got.units[0].unit == "k1"


@pytest.mark.parametrize("handle,why", [
    ("I2", "not in its table"),                                    # unknown handle
    ("I1.P2", "not in its table"),
    (BASE + "position/P-x", "string_pattern_mismatch"),             # a model-written id
    ("position/P-x", "string_pattern_mismatch"),
    ("https://github.com/valkey-io/valkey/pull/47", "string_pattern_mismatch"),
])
def test_unknown_handles_and_ids_are_refused(handle, why):
    p = _prompt(TABLE)
    entry = {"decisions": [dict(PR_SCRIPT["decisions"][0], enriches=handle, rejected=[])],
             "open_issues": []}
    with pytest.raises(C._Invalid) as e:
        C.validate(_answer(p, entry), p)
    assert why in str(e.value)


def test_an_open_issue_names_an_issue_and_no_table_means_no_handles():
    p = _prompt(TABLE)
    bad = {"decisions": [], "open_issues": [dict(PR_SCRIPT["open_issues"][0], enriches="I1.P1")]}
    with pytest.raises(C._Invalid, match="must name an issue"):
        C.validate(_answer(p, bad), p)
    p = _prompt(None)
    entry = {"decisions": [dict(PR_SCRIPT["decisions"][0], rejected=[])], "open_issues": []}
    with pytest.raises(C._Invalid, match="not in its table"):
        C.validate(_answer(p, entry), p)


def test_a_stored_record_names_no_targets_in_a_model_answer():
    """``targets`` is the writer's: a model answer carrying it is refused."""
    p = _prompt(TABLE)
    d = p.delims
    body = json.dumps({"schema_version": 1, "targets": {"I1": "x"},
                       "units": [{"unit": "u1", "decisions": [], "open_issues": []}]})
    with pytest.raises(C._Invalid, match="targets"):
        C.validate(f"{d.open(delimiters.CONSTRUAL_JSON)}\n{body}\n"
                   f"{d.close(delimiters.CONSTRUAL_JSON)}", p)


# ── the writer: cases a, b and c on the PR 47 / commit 39d0f457 fixture ─────

def _pr47():
    s = _store()
    c_res, _ = _write(s, CODE_KEY, _commit(), COMMIT_SCRIPT)
    iss, pos = _commit_chain(s, c_res)
    before = {i: _snapshot(s, i) for i in (iss, pos)}
    decisions = _of(s, "Decision", **{"memory:rationaleIn": iss})
    s.mark = len(s.calls)
    p_res, con = _write(s, GH_KEY, _pr(), PR_SCRIPT)
    return s, c_res, p_res, con, iss, pos, before, decisions


def test_pr_is_shown_the_commits_chain_with_its_weak_warrant():
    s, c_res, p_res, con, iss, pos, before, decisions = _pr47()
    (sent,) = [u for pr in con.prompts for u in pr.units]
    assert sent.table[0] == f"[I1] (resolved) {QUESTION}"
    assert sent.table[1].startswith("  [I1.P1] (adopted) Introduce separate SERVER_NAME") \
        and COMMIT_WARRANT in sent.table[1]
    assert sent.handles == {"I1", "I1.P1"}


def test_case_a_the_reason_is_an_argument_on_the_commits_position():
    s, c_res, p_res, con, iss, pos, before, decisions = _pr47()
    args = [a for a in _of(s, "Argument", **{"ibis:supports": pos})
            if s.nodes[a]["props"]["memory:warrant"] == PR_REASON]
    (arg,) = args
    rec = s.nodes[arg]["edges"]["prov:wasDerivedFrom"][0]
    assert s.nodes[rec]["edges"]["prov:wasDerivedFrom"] == [p_res.pass_iri]  # the PR's own ids
    (ev,) = _of(s, "Evidence", **{"memory:grounds": arg})
    assert s.nodes[ev]["props"]["memory:uri"] == PR_URL
    # No Issue or Decision of the PR restates the commit's question.
    assert [i for i in _of(s, "Issue") if s.nodes[i]["props"]["dcterms:description"] == QUESTION] \
        == [iss]


def test_case_b_the_weighed_option_is_a_rejected_position_of_the_commits_issue():
    s, c_res, p_res, con, iss, pos, before, decisions = _pr47()
    (alt,) = [p for p in _of(s, "Position", **{"ibis:responds-to": iss}) if p != pos]
    n = s.nodes[alt]
    assert n["props"]["dcterms:description"] == "Drop REDIS_VERSION outright"
    assert n["edges"]["memory:status"] == [STATUS_REJECTED]
    (arg,) = _of(s, "Argument", **{"ibis:opposes": alt})
    assert _of(s, "Evidence", **{"memory:grounds": arg})


def test_case_c_the_follow_up_is_the_prs_own_issue_specializing_the_commits():
    s, c_res, p_res, con, iss, pos, before, decisions = _pr47()
    (follow,) = _of(s, "Issue", **{"ibis:specializes": iss})
    n = s.nodes[follow]
    assert n["props"]["dcterms:description"] == "When should REDIS_VERSION be removed?"
    assert len(_of(s, "Position", **{"ibis:responds-to": follow})) == 2


def test_the_commits_issue_and_decision_are_left_untouched():
    s, c_res, p_res, con, iss, pos, before, decisions = _pr47()
    assert {i: _snapshot(s, i) for i in (iss, pos)} == before
    assert s.nodes[iss]["edges"]["memory:status"] == [STATUS_RESOLVED]
    assert _of(s, "Decision", **{"memory:rationaleIn": iss}) == decisions and len(decisions) == 1
    # The PR's write sent no resolve or Decision for the commit's Issue.
    assert not [c for c in s.calls[s.mark:] if c[0] in ("IBISResolveIssue", "DecisionCreate")
                and c[1].get("issue") == iss]


def test_the_record_stores_its_targets_and_replay_writes_nothing():
    s, c_res, p_res, con, iss, pos, before, decisions = _pr47()
    rid = s.resolve(R.construal_id(p_res.pass_iri, 0))
    data = s.load_json(s.nodes[rid]["props"]["dcterms:source"]).decode()
    uc, targets = R.load_stored(data, _pr().ref.key)
    assert targets == {"I1": iss, "I1.P1": pos} and uc.decisions[0].enriches == "I1.P1"
    n = len(s.calls)
    # Replay after the commit's chain changed: the stored targets decide.
    s.plant("issue/I-other", "Issue", {"dcterms:description": "x"})
    _, con2 = _write(s, GH_KEY, _pr(), PR_SCRIPT)
    assert con2.calls == 0 and not [c for c in s.calls[n:] if c[0] == "CreateEntity"]


def test_resume_after_the_record_writes_the_enrichment_onto_the_stored_targets():
    """An attempt that stopped after its construal record (no claims): the
    next attempt reads the stored targets, not a new table."""
    s = _store()
    _write(s, CODE_KEY, _commit(), COMMIT_SCRIPT)
    w = W.Writer(s, _ctx(s, GH_KEY), construer=_Scripted({_pr().ref.key: PR_SCRIPT}), rules=RULES)
    real = w._claims
    w._claims = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stopped"))
    res = w.run([_pr()])[0]
    assert res.blocked is not None
    w._claims = real
    w2 = W.Writer(s, _ctx(s, GH_KEY), construer=_Scripted({}), rules=RULES)
    res = w2.run([_pr()])[0]
    assert res.blocked is None and res.construed
    iss, pos = _commit_chain(s, None)
    assert [a for a in _of(s, "Argument", **{"ibis:supports": pos})
            if s.nodes[a]["props"]["memory:warrant"] == PR_REASON]


def _evidence(s, key):
    reg = {"_iri": s.resolve("entity/X-reg"), "source_key": key, "enabled": True,
           "watermark": None, "watermark_kind": "iso-utc-us"}
    return coverage.source_evidence(s.read, s.load_json, s.resolve, s.resolve("scope/S-proj"), reg)


def test_coverage_needs_only_the_enriching_units_own_ids():
    s, c_res, p_res, con, iss, pos, before, decisions = _pr47()
    plans = R.plan_claims(p_res.pass_iri, 0, R.load_stored(s.load_json(s.nodes[s.resolve(
        R.construal_id(p_res.pass_iri, 0))]["props"]["dcterms:source"]).decode(),
        _pr().ref.key)[0], s.resolve, targets={"I1": iss, "I1.P1": pos})
    kinds = [p.kind for p in plans]
    assert kinds == ["reason", "issue"]
    reason = plans[0]
    assert iss not in reason.node_ids() and pos not in reason.node_ids()
    assert coverage.chain_complete(s.read, plans, {}) is True
    # The foreign Issue's own Decision is not required of the PR: delete it
    # and the PR's chain is still complete (the commit's no longer is).
    for d in decisions:
        del s.nodes[d]
    assert coverage.chain_complete(s.read, plans, {}) is True


def test_coverage_with_a_torn_enriching_node_is_malformed():
    s, c_res, p_res, con, iss, pos, before, decisions = _pr47()
    rid = s.resolve(R.construal_id(p_res.pass_iri, 0))
    uc, targets = R.load_stored(s.load_json(s.nodes[rid]["props"]["dcterms:source"]).decode(),
                                _pr().ref.key)
    plans = R.plan_claims(p_res.pass_iri, 0, uc, s.resolve, targets=targets)
    s.torn.add(plans[0].positions[0].argument)
    counters: dict = {}
    assert coverage.chain_complete(s.read, plans, counters) is False
    assert counters["malformed"] == 1
    # The writer's replay blocks it too (the repair form is a person's).
    n = len(s.calls)
    s.nodes[s.resolve(R.stamp_id(p_res.pass_iri, 0))] and \
        s.nodes.pop(s.resolve(R.stamp_id(p_res.pass_iri, 0)))
    res = W.Writer(s, _ctx(s, GH_KEY), construer=_Scripted({}), rules=RULES).run([_pr()])[0]
    assert res.blocked is not None and res.blocked.cause == "torn"
    assert not [c for c in s.calls[n:] if c[0] == "CreateEntity"]


def test_a_handle_missing_from_the_stored_targets_is_planned_as_the_units_own_claim():
    uc = C.UnitConstrual(unit="k", decisions=[C.Decision(**{k: v for k, v in
                         PR_SCRIPT["decisions"][0].items() if k != "rejected"})])
    (plan,) = R.plan_claims(BASE + "resource/R-p", 0, uc, targets={})
    assert plan.kind == "decision" and not plan.positions[0].foreign


# ── the enrich-only pass over units already read ───────────────────────────

class _Pin:
    pinned, v2, version_id = True, True, BASE + "procedure/PR-x/v/1"
    template_version = C.ENRICH_TEMPLATE


class _Reg:
    def __init__(self, s):
        self.sources = [{"_iri": s.resolve("entity/X-reg"), "source_key": GH_KEY,
                         "enabled": True, "disabled": "none", "contract": 2}]
        self.malformed = []


class _ExecDeps:
    def __init__(self, s, script):
        self.s, self.con = s, _Scripted(script)

    def pin(self, project):
        return _Pin()

    def resolve(self, i):
        return self.s.resolve(i)

    def read(self, cypher, params):
        return [{"body": "```construal-rules nm-norun reason=model-prompt\n" + RULES +
                 "\n```\n"}]

    def registry(self, project):
        return _Reg(self.s)

    def construer(self):
        return self.con

    def tags(self):
        return TAGS


class _Deps(E.Deps):
    def __init__(self, s, script, session="s-0000456789ab"):
        self.s, self.ex, self.sid = s, _ExecDeps(s, script), session

    def session(self):
        return self.sid

    def store(self):
        return self.s

    def executor(self):
        return self.ex

    def lock(self, project):
        # A lock file of this test's own, never the real status dir.
        import tempfile
        return E.run_lock(Path(tempfile.gettempdir()) / f"nm-bf2-enrich-test-{id(self.s)}.lock")


#: The enrich-only answer: the reason (kept) and a claim of its own (dropped).
ENRICH_SCRIPT = {"decisions": [PR_SCRIPT["decisions"][0], {
    "question": "Should REDIS_VERSION keep reporting 7.2.4?", "answer": "Yes",
    "argument": _arg("It keeps clients working.", "stated",
                     "so REDIS_VERSION keeps reporting 7.2.4")}], "open_issues": []}


def _link(s):
    """``link --apply``: the edges the units' stored copies name."""
    added, failed = L.apply(s, L.plan(s, s.resolve("scope/S-proj"), err=io.StringIO()))
    assert failed == 0
    return added


def _read_before_enrich(link=True):
    """The commit (naming "(#47)") and the PR, both read with no links; then
    ``link --apply`` (the order the SOP gives) unless ``link`` is False."""
    s = _store()
    s.nodes[s.resolve("scope/S-harv")]["props"]["rdfs:label"] = "harvested"
    _write(s, CODE_KEY, _commit(), COMMIT_SCRIPT)
    p_res, _ = _write(s, GH_KEY, _pr(links=()), {"decisions": [], "open_issues": []})
    if link:
        assert _link(s) == 1
    return s, p_res


def _ectx(s, *extra):
    return cli.Context(verb="enrich", args=None, scope_iri=s.resolve("scope/S-proj"), environ={},
                       extra=list(extra), out=io.StringIO())


def test_enrich_dry_run_counts_without_a_model_call_or_a_write():
    s, p_res = _read_before_enrich()
    d = _Deps(s, {_pr().ref.key: ENRICH_SCRIPT})
    n = len(s.calls)
    ctx = _ectx(s)
    assert E.handler(ctx, deps=d) == cli.OK
    assert ctx.out.getvalue().splitlines() == [E.PLANNED.format(n=1, kinds="pull request: 1"),
                                               E.LINKS_ONLY]
    assert d.ex.con.calls == 0 and s.calls[n:] == []


def test_enrich_reads_no_saved_copy_without_plan_and_counts_links_link_would_add_with_it():
    """An earlier ``enrich`` read every unit's stored
    copy (``link.plan``). Without ``--plan`` only the graph's edges count, so
    before ``link --apply`` the PR is not a candidate and no copy is read;
    ``--plan`` counts the link ``link`` would add."""
    s, p_res = _read_before_enrich(link=False)
    d = _Deps(s, {_pr().ref.key: ENRICH_SCRIPT})
    real = s.body_text
    s.body_text = lambda *a, **k: pytest.fail("read a saved copy")
    ctx = _ectx(s)
    assert E.handler(ctx, deps=d) == cli.OK
    assert ctx.out.getvalue().splitlines() == [E.NONE_TO_DO, E.LINKS_ONLY]
    s.body_text = real
    ctx = _ectx(s, "--plan")
    assert E.handler(ctx, deps=d) == cli.OK
    assert ctx.out.getvalue().splitlines() == [E.PLANNED.format(n=1, kinds="pull request: 1")]
    assert d.ex.con.calls == 0


def test_enrich_apply_adds_only_enrichments_and_a_rerun_does_nothing():
    s, p_res = _read_before_enrich()
    d = _Deps(s, {_pr().ref.key: ENRICH_SCRIPT})
    claims_before = {i for i, n in s.nodes.items() if n["type"] in ("Issue", "Decision")}
    ctx = _ectx(s, "--apply")
    assert E.handler(ctx, deps=d) == cli.OK, ctx.out.getvalue()
    assert ctx.out.getvalue().splitlines()[0] == E.DONE.format(n=1, left=0)
    sent = d.ex.con.prompts[0]
    assert C.ENRICH_ONLY in sent.text and sent.units[0].handles == {"I1", "I1.P1"}
    iss, pos = _commit_chain(s, None)
    assert [a for a in _of(s, "Argument", **{"ibis:supports": pos})
            if s.nodes[a]["props"]["memory:warrant"] == PR_REASON]
    # No standalone claim: no new Issue or Decision (the dropped decision's).
    assert {i for i, n in s.nodes.items() if n["type"] in ("Issue", "Decision")} == claims_before
    rid, stamp = (s.resolve(R.enrich_id(p_res.pass_iri)), s.resolve(R.enrich_stamp_id(p_res.pass_iri)))
    assert rid in s.nodes and stamp in s.nodes
    uc, targets = R.load_stored(s.load_json(s.nodes[rid]["props"]["dcterms:source"]).decode(),
                                _pr().ref.key)
    assert [x.enriches for x in uc.decisions] == ["I1.P1"] and targets == {"I1": iss, "I1.P1": pos}
    n, calls = len(s.calls), d.ex.con.calls
    ctx = _ectx(s, "--apply")
    assert E.handler(ctx, deps=d) == cli.OK
    # No "run link first" line after an --apply that found nothing left.
    assert ctx.out.getvalue().splitlines() == [E.NONE_TO_DO]
    assert d.ex.con.calls == calls and not [c for c in s.calls[n:] if c[0] == "CreateEntity"]


def test_enrich_resumes_a_stopped_pass_from_its_record():
    s, p_res = _read_before_enrich()
    d = _Deps(s, {_pr().ref.key: ENRICH_SCRIPT})
    real = W.Writer._create

    def stop_at_stamp(self, doc, result=None):
        if doc["@id"] == s.resolve(R.enrich_stamp_id(p_res.pass_iri)):
            raise RuntimeError("stopped")
        return real(self, doc, result)
    W.Writer._create = stop_at_stamp
    try:
        assert E.handler(_ectx(s, "--apply"), deps=d) == cli.ERROR
    finally:
        W.Writer._create = real
    calls = d.ex.con.calls
    assert E.handler(_ectx(s, "--apply"), deps=d) == cli.OK
    assert d.ex.con.calls == calls  # the stored record, not a new model call
    assert s.resolve(R.enrich_stamp_id(p_res.pass_iri)) in s.nodes


def test_enrich_skips_units_whose_links_recorded_nothing_and_needs_a_session():
    s = _store()
    s.nodes[s.resolve("scope/S-harv")]["props"]["rdfs:label"] = "harvested"
    _write(s, CODE_KEY, _commit(), {"decisions": [], "open_issues": []})
    _write(s, GH_KEY, _pr(links=()), {"decisions": [], "open_issues": []})
    _link(s)
    d = _Deps(s, {})
    ctx = _ectx(s)
    assert E.handler(ctx, deps=d) == cli.OK
    assert ctx.out.getvalue().splitlines()[0] == E.NONE_TO_DO
    ctx = _ectx(s, "--apply")
    assert E.handler(ctx, deps=_Deps(s, {}, session=None)) == cli.ERROR


@pytest.mark.parametrize("line", [
    E.PLANNED.format(n=3, kinds="issue: 1, pull request: 2"), E.DONE.format(n=2, left=1),
    E.NONE_TO_DO, E.FAILED.format(n=1), E.NO_HARVESTED, E.LINKS_ONLY,
    E.NOTHING_LINKED.format(n=2), E.OLD_PIN, E.NO_PIN, E.STOPPED, W.LINKED_MISSING])
def test_owner_lines_are_plain(line):
    assert owner_text_ok(line)


# ── attribution, own issues and stamps ──────────────────────────────────────

def test_a_record_with_targets_is_still_attributed_to_its_item():
    """``coverage.record_unit`` reads a StoredBatch: a record with targets
    names its item, so a shared concept's passes stay attributable."""
    s, c_res, p_res, con, iss, pos, before, decisions = _pr47()
    p = s.newest_pass(p_res.unit_iri)
    assert coverage.record_unit(s.read, s.load_json, s.resolve, p) == _pr().ref.key


def test_a_units_own_issue_is_not_in_its_table():
    """PR 47 read first, then a commit that links it and gives the reason for
    its position (so the commit's Evidence argues the PR's Position): when the
    PR is read again, its own Issue is not listed as a linked claim."""
    s = _store()
    pr_own = {"decisions": [{"question": QUESTION, "answer": ANSWER, "argument": _arg(
        "It keeps clients working.", PR_REASON, "We decided not to break existing redis clients")}]}
    p_res, _ = _write(s, GH_KEY, _pr(links=()), pr_own)
    commit = Unit(ref=_commit().ref, canonical_url=COMMIT_URL, title="c", body=COMMIT_BODY,
                  complete=True, linked_urls=[PR_URL])
    c_script = {"decisions": [dict(COMMIT_SCRIPT["decisions"][0], enriches="I1.P1")]}
    c_res, con = _write(s, CODE_KEY, commit, c_script)
    assert con.prompts[0].units[0].handles == {"I1", "I1.P1"}
    again = Unit(ref=UnitRef(adapter="github", root_id=f"github.com/{REPO}", unit_id="pull/47",
                             rev=1711584000000001), canonical_url=PR_URL, title="t",
                 body=PR_BODY + "\nedited\n", complete=True, linked_urls=[COMMIT_URL])
    _, con2 = _write(s, GH_KEY, again, {"decisions": [], "open_issues": []})
    (sent,) = [u for pr in con2.prompts for u in pr.units]
    assert sent.table == () and sent.handles == frozenset()


def test_enrich_drops_a_follow_up_its_own_records_already_ask():
    s, p_res = _read_before_enrich()
    own_q = "When should REDIS_VERSION be removed?"
    # The PR's own record already asks the follow-up.
    rid = s.resolve(R.construal_id(p_res.pass_iri, 0))
    uc = C.UnitConstrual(unit=_pr().ref.key, open_issues=[C.OpenIssue(
        question=own_q, positions=[C.Position(text="At 9.0")])])
    data = R.construal_json(uc)
    s.objects[s.nodes[rid]["props"]["dcterms:source"]] = data.encode()
    line = s.nodes[rid]["props"]["dcterms:description"]
    s.nodes[rid]["props"]["dcterms:description"] = line.replace(
        line.split("sha256=")[1].split(" ")[0].split("\n")[0], R.sha256_text(data))
    script = {"decisions": [], "open_issues": [PR_SCRIPT["open_issues"][0]]}
    d = _Deps(s, {_pr().ref.key: script})
    assert E.handler(_ectx(s, "--apply"), deps=d) == cli.OK
    assert any("(this item) " + own_q in c for c in d.ex.con.prompts[0].units[0].prior)
    assert not _of(s, "Issue", **{"ibis:specializes": _commit_chain(s, None)[0]})


def test_enrich_skips_a_unit_already_shown_its_table():
    s, c_res, p_res, con, iss, pos, before, decisions = _pr47()
    s.nodes[s.resolve("scope/S-harv")]["props"]["rdfs:label"] = "harvested"
    found = E.candidates(s, s.resolve("scope/S-proj"), err=io.StringIO())
    assert found.units == [] and found.shown == 1


def test_enrich_reads_the_stamp_of_the_passs_own_generation():
    s = _store()
    s.nodes[s.resolve("scope/S-harv")]["props"]["rdfs:label"] = "harvested"
    _write(s, CODE_KEY, _commit(), COMMIT_SCRIPT)
    con = _Scripted({_pr().ref.key: {"decisions": [], "open_issues": []}})
    ctx = R.Context(project=s.resolve("scope/S-proj"), harvested=s.resolve("scope/S-harv"),
                    registration=s.resolve("entity/X-reg"), source_key=GH_KEY, tags=TAGS, g=2)
    res = W.Writer(s, ctx, construer=con, rules=RULES).run([_pr(links=())])[0]
    assert res.blocked is None
    p = s.newest_pass(res.unit_iri)
    assert int(p["gen"]) == 2
    _link(s)
    found = E.candidates(s, s.resolve("scope/S-proj"), err=io.StringIO())
    assert [u["gen"] for u in found.units] == [2] and found.unstamped == 0


def test_enrich_apply_without_a_v2_pin_says_so():
    s, p_res = _read_before_enrich()
    d = _Deps(s, {})
    d.ex.pin = lambda project: type("P", (), {"pinned": True, "v2": False, "version_id": "v"})()
    ctx = _ectx(s, "--apply")
    assert E.handler(ctx, deps=d) == cli.ERROR
    assert ctx.out.getvalue().strip() == E.NO_PIN


def test_table_shows_reasons_against_and_handles_stay_in_range():
    t = C.handle_table([{"id": "i", "question": "Q?", "status": "open", "positions": [
        {"id": "p", "text": "A", "warrants": ["for it"], "against": ["against it"]}]}])
    assert t.lines[1].endswith("warrant: for it -- against: against it")
    many = [{"id": f"i{n}", "question": "q", "positions": []} for n in range(30)]
    assert len(C.handle_table(many).targets) == C.MAX_HANDLE_ISSUES
    with pytest.raises(Exception):
        C.Decision(question="q", answer="a", argument=C.Argument(
            claim="c", warrant="w", citations=[C.Citation(quote="q")]), enriches="I21")



# ── follow-ups, handles and prefetch ────────────────────────────────────────

FOLLOW_Q = "When should REDIS_VERSION be removed?"
#: A decided follow-up of the commit's Issue: the PR's own Issue (specializing
#: it), resolved, with its own Decision.
DECIDED_FOLLOW_UP = {"decisions": [{
    "question": FOLLOW_Q, "answer": "At 9.0", "enriches": "I1",
    "argument": _arg("9.0 is named as a time to remove it.", "no reason given",
                     "Maybe at 9.0, maybe never.")}], "open_issues": []}


def test_enrich_resume_finishes_a_follow_up_resolved_without_its_decision():
    """An ``enrich --apply`` that stopped after resolving a decided follow-up
    and before its Decision: the next run resumes from the record and writes
    the Decision (it is the only writer: ``token_requeued``), instead of
    waiting for a requeue that never comes (``TokenLost`` on every run)."""
    s, p_res = _read_before_enrich()
    d = _Deps(s, {_pr().ref.key: DECIDED_FOLLOW_UP})
    real = s.decision_create

    def lost(*a, **k):
        raise RuntimeError("stopped before the Decision")
    s.decision_create = lost
    assert E.handler(_ectx(s, "--apply"), deps=d) == cli.ERROR
    s.decision_create = real
    (follow,) = _of(s, "Issue", **{"ibis:specializes": _commit_chain(s, None)[0]})
    assert s.nodes[follow]["edges"]["memory:status"] == [STATUS_RESOLVED]
    assert not _of(s, "Decision", **{"memory:rationaleIn": follow})
    calls = d.ex.con.calls
    ctx = _ectx(s, "--apply")
    assert E.handler(ctx, deps=d) == cli.OK, ctx.out.getvalue()
    assert d.ex.con.calls == calls  # replayed from the stored record
    assert len(_of(s, "Decision", **{"memory:rationaleIn": follow})) == 1
    assert s.resolve(R.enrich_stamp_id(p_res.pass_iri)) in s.nodes


def _read_pr_again(s, rev=1711584000000009):
    """The PR read again (a new pass, no links shown): its record is plain."""
    again = Unit(ref=UnitRef(adapter="github", root_id=f"github.com/{REPO}", unit_id="pull/47",
                             rev=rev), canonical_url=PR_URL, title="t",
                 body=PR_BODY + "\nedited\n", complete=True)
    res, _ = _write(s, GH_KEY, again, {"decisions": [], "open_issues": []})
    return res


def test_enrich_of_a_new_pass_does_not_ask_an_earlier_passs_follow_up_again():
    """Enriched under pass P1, read again since (P2, no table): P2 is a
    candidate, and its enrich pass is shown P1's enrich record's follow-up as
    its own, so it is not written twice."""
    s, p_res = _read_before_enrich()
    script = {"decisions": [], "open_issues": [PR_SCRIPT["open_issues"][0]]}
    d = _Deps(s, {_pr().ref.key: script})
    assert E.handler(_ectx(s, "--apply"), deps=d) == cli.OK
    iss = _commit_chain(s, None)[0]
    assert len(_of(s, "Issue", **{"ibis:specializes": iss})) == 1
    p2 = _read_pr_again(s)
    assert p2.pass_iri != p_res.pass_iri
    found = E.candidates(s, s.resolve("scope/S-proj"), err=io.StringIO())
    assert [u["pass"] for u in found.units] == [p2.pass_iri]
    d2 = _Deps(s, {_pr().ref.key: script})
    assert E.handler(_ectx(s, "--apply"), deps=d2) == cli.OK
    assert any("(this item) " + FOLLOW_Q in c for c in d2.ex.con.prompts[0].units[0].prior)
    assert len(_of(s, "Issue", **{"ibis:specializes": iss})) == 1


def test_table_shows_only_the_linked_units_newest_stamped_pass():
    """The PR read with a decision (P1), then read again with none (P2): a
    commit linking the PR is shown no table, since the PR's newest pass
    recorded nothing; P1's claims get no handle."""
    s = _store()
    pr_own = {"decisions": [{"question": QUESTION, "answer": ANSWER, "argument": _arg(
        "It keeps clients working.", PR_REASON, "We decided not to break existing redis clients")}]}
    _write(s, GH_KEY, _pr(links=()), pr_own)
    _read_pr_again(s)
    commit = Unit(ref=_commit().ref, canonical_url=COMMIT_URL, title="c", body=COMMIT_BODY,
                  complete=True, linked_urls=[PR_URL])
    _, con = _write(s, CODE_KEY, commit, COMMIT_SCRIPT)
    assert con.prompts[0].units[0].table == ()


def test_table_leaves_out_a_linked_unit_whose_newest_pass_is_not_stamped():
    s = _store()
    c_res, _ = _write(s, CODE_KEY, _commit(), COMMIT_SCRIPT)
    del s.nodes[s.resolve(R.stamp_id(c_res.pass_iri, 0))]
    assert C.ENRICH_RULE_MARK in RULES
    issues = coverage.linked_claims(s.read, s.resolve, s.resolve("scope/S-proj"),
                                    [s.resolve("scope/S-harv"), s.resolve("scope/S-proj")],
                                    [COMMIT_URL])
    assert issues == []


def test_table_leaves_out_the_readers_own_positions():
    """PR 47 wrote a rejected Position on the commit's Issue (case b): read
    again, it is shown the commit's Issue and adopted Position, not its own
    rejected one, so it cannot enrich its own option."""
    s, c_res, p_res, con, iss, pos, before, decisions = _pr47()
    (alt,) = [x for x in _of(s, "Position", **{"ibis:responds-to": iss}) if x != pos]
    again = Unit(ref=UnitRef(adapter="github", root_id=f"github.com/{REPO}", unit_id="pull/47",
                             rev=1711584000000002), canonical_url=PR_URL, title="t",
                 body=PR_BODY + "\nedited\n", complete=True, linked_urls=[COMMIT_URL])
    _, con2 = _write(s, GH_KEY, again, {"decisions": [], "open_issues": []})
    (sent,) = [u for pr in con2.prompts for u in pr.units]
    assert sent.handles == {"I1", "I1.P1"}
    assert not any("Drop REDIS_VERSION outright" in ln for ln in sent.table)
    assert alt in s.nodes


def test_table_leaves_out_a_third_units_positions_on_a_linked_issue():
    """PR 47 wrote a rejected Position on the commit's Issue (case b). A third
    unit linking the commit reads only the commit's newest stamped pass, so
    PR 47's Position (of another pass) gets no handle: LINKED_POSITIONS is
    filtered by the same ``$passes``/``$skip`` chain as LINKED_ISSUES."""
    s, c_res, p_res, con, iss, pos, before, decisions = _pr47()
    (alt,) = [x for x in _of(s, "Position", **{"ibis:responds-to": iss}) if x != pos]
    assert "pas.id IN $passes AND NOT rec.id IN $skip" in coverage.LINKED_POSITIONS
    issues = coverage.linked_claims(s.read, s.resolve, s.resolve("scope/S-proj"),
                                    [s.resolve("scope/S-harv"), s.resolve("scope/S-proj")],
                                    [COMMIT_URL])
    (got,) = [i for i in issues if i["id"] == iss]
    assert [p["id"] for p in got["positions"]] == [pos]
    assert alt in s.nodes


def test_a_pin_older_than_17_is_shown_no_table_and_enrich_refuses_it():
    """The enrich method is the pinned rules' rule 15 (template 17): rules
    without it construe as before (no table, no handles), and ``enrich
    --apply`` refuses a pin below 17."""
    s = _store()
    _write(s, CODE_KEY, _commit(), COMMIT_SCRIPT)
    con = _Scripted({})
    W.Writer(s, _ctx(s, GH_KEY), construer=con, rules=OLD_RULES).run([_pr()])
    (sent,) = [u for pr in con.prompts for u in pr.units]
    assert sent.table == () and sent.handles == frozenset()
    s, p_res = _read_before_enrich()
    d = _Deps(s, {_pr().ref.key: ENRICH_SCRIPT})

    class Old(_Pin):
        template_version = 16
    d.ex.pin = lambda project: Old()
    ctx = _ectx(s, "--apply")
    assert E.handler(ctx, deps=d) == cli.ERROR and ctx.out.getvalue().strip() == E.OLD_PIN
    assert d.ex.con.calls == 0


def test_a_linked_target_removed_since_the_record_needs_a_person():
    """A stopped write replayed after the linked Position was removed by hand:
    the stored record names it, so every replay fails the same way. That is
    config (a person), not a transient retry."""
    s = _store()
    _write(s, CODE_KEY, _commit(), COMMIT_SCRIPT)
    w = W.Writer(s, _ctx(s, GH_KEY), construer=_Scripted({_pr().ref.key: PR_SCRIPT}), rules=RULES)
    real = w._claims
    w._claims = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stopped"))
    assert w.run([_pr()])[0].blocked is not None
    w._claims = real
    iss, pos = _commit_chain(s, None)
    for a in _of(s, "Argument", **{"ibis:supports": pos}):
        del s.nodes[a]
    del s.nodes[pos]
    res = W.Writer(s, _ctx(s, GH_KEY), construer=_Scripted({}), rules=RULES).run([_pr()])[0]
    assert res.blocked is not None and res.blocked.cause == "linked-missing"
    assert res.blocked.verdict_class == "config" and res.blocked.owner_line == W.LINKED_MISSING


def test_shown_table_reads_the_records_key_not_a_quoted_text():
    """A plain record whose text quotes '"targets":' is not one shown a table:
    the stored JSON is parsed and its own key read. (A quote in a JSON string
    is escaped, so the old substring check did not match this either; the
    parse removes the dependence on that encoding detail.)"""
    s, p_res = _read_before_enrich()
    rid = s.resolve(R.construal_id(p_res.pass_iri, 0))
    uc = C.UnitConstrual(unit=_pr().ref.key, open_issues=[C.OpenIssue(
        question='Should the JSON keep "targets": {} ?', positions=[C.Position(text="Yes")])])
    data = R.construal_json(uc)
    assert "targets" in data and "targets" not in json.loads(data)
    s.objects[s.nodes[rid]["props"]["dcterms:source"]] = data.encode()
    pas = s.newest_pass(p_res.unit_iri)
    assert E._shown_table(s, pas) is False
    s.objects[s.nodes[rid]["props"]["dcterms:source"]] = R.construal_json(uc, {}).encode()
    assert E._shown_table(s, pas) is True


def test_candidates_leave_out_a_unit_whose_only_linked_claims_are_its_own():
    """The PR read first with a decision; a commit linking it gave the reason
    for the PR's Position (its Evidence argues the PR's Issue). The PR's
    linked unit (the commit) argues only the PR's own Issue, so the PR is no
    candidate (``own`` is passed as the writer's table passes it)."""
    s = _store()
    s.nodes[s.resolve("scope/S-harv")]["props"]["rdfs:label"] = "harvested"
    pr_own = {"decisions": [{"question": QUESTION, "answer": ANSWER, "argument": _arg(
        "It keeps clients working.", PR_REASON, "We decided not to break existing redis clients")}]}
    _write(s, GH_KEY, _pr(links=()), pr_own)
    commit = Unit(ref=_commit().ref, canonical_url=COMMIT_URL, title="c", body=COMMIT_BODY,
                  complete=True, linked_urls=[PR_URL])
    _write(s, CODE_KEY, commit, {"decisions": [dict(COMMIT_SCRIPT["decisions"][0],
                                                    enriches="I1.P1")]})
    found = E.candidates(s, s.resolve("scope/S-proj"), err=io.StringIO())
    assert found.units == [] and found.no_claims == 1


def _two_prs():
    """PRs 47 and 48, both read before enrichment, each linked to the commit."""
    s, p_res = _read_before_enrich()
    pr48 = Unit(ref=UnitRef(adapter="github", root_id=f"github.com/{REPO}", unit_id="pull/48",
                            rev=1711584000000000), canonical_url=f"https://github.com/{REPO}/pull/48",
                title="valkey: PR #48", body=PR_BODY.replace("/pull/47", "/pull/48"),
                complete=True)
    r48, _ = _write(s, GH_KEY, pr48, {"decisions": [], "open_issues": []})
    s.add_references(r48.unit_iri, [_commit_chain_unit(s)])
    return s, p_res, r48


def _commit_chain_unit(s):
    (c,) = [i for i, n in s.nodes.items() if n["type"] == "Resource"
            and n["props"].get("dcterms:source") == COMMIT_URL]
    return c


def test_limit_counts_only_units_sent_to_the_model_and_every_refusal_is_named(capsys):
    """``--limit 1`` with the first candidate refused before the model (no
    saved copy): the second is still read, and the refused one is named on
    stderr with its reason and counted."""
    s, p_res, r48 = _two_prs()
    found = E.candidates(s, s.resolve("scope/S-proj"), err=io.StringIO())
    assert len(found.units) == 2
    head = found.units[0]
    del s.versions[head["pass"]]
    s.nodes[head["pass"]]["props"].pop("dcterms:source", None)
    key48 = UnitRef(adapter="github", root_id=f"github.com/{REPO}", unit_id="pull/48",
                    rev=1711584000000000).key
    d = _Deps(s, {_pr().ref.key: ENRICH_SCRIPT, key48: ENRICH_SCRIPT})
    ctx = _ectx(s, "--apply", "--limit", "1")
    assert E.handler(ctx, deps=d) == cli.ERROR
    err = capsys.readouterr().err
    assert f"{head['id']}: not read again: ValueError: no saved copy" in err
    assert d.ex.con.calls == 1
    lines = ctx.out.getvalue().splitlines()
    assert lines[-1] == E.FAILED.format(n=1)


def test_an_unregistered_source_names_each_unit(capsys):
    s, p_res = _read_before_enrich()
    d = _Deps(s, {})
    d.ex.registry = lambda project: type("Reg", (), {"sources": [], "malformed": []})()
    ctx = _ectx(s, "--apply")
    assert E.handler(ctx, deps=d) == cli.ERROR
    assert f"{p_res.unit_iri}: not read again: its source {GH_KEY} is not registered" \
        in capsys.readouterr().err
    assert ctx.out.getvalue().splitlines()[-1] == E.FAILED.format(n=1)


def test_nothing_left_to_add_to_is_counted_on_its_own(capsys):
    """A candidate whose linked claims are gone by the time the writer reads
    them ("no linked claims"): no model call, counted on its own line, and it
    does not use the limit."""
    s, p_res = _read_before_enrich()
    d = _Deps(s, {_pr().ref.key: ENRICH_SCRIPT})
    found = E.candidates(s, s.resolve("scope/S-proj"), err=io.StringIO())
    assert len(found.units) == 1
    real = s.linked_claims
    s.linked_claims = lambda *a, **k: []
    got = E.run(d.ex, s, s.resolve("scope/S-proj"), found.units, limit=1, err=io.StringIO())
    s.linked_claims = real
    assert (got.enriched, got.failed, got.no_claims, got.asked) == (0, 0, 1, 0)
    assert d.ex.con.calls == 0


def test_table_reads_the_concept_a_prefetch_will_stage():
    """``_table`` excludes the concept ``_concept_of`` picks with ``ahead`` (a
    prefetch of a resumed attempt's first batch)."""
    s = _store()
    w = W.Writer(s, _ctx(s, GH_KEY), construer=_Scripted({}), rules=RULES)
    seen = []
    s.linked_claims = lambda project, scopes, urls, own="", **k: seen.append(own) or []
    st = W.Staged(_pr(), "", "", "", PR_BODY, R.CitationContext(where="t", link=PR_URL),
                  W.UnitResult(_pr().ref.key))
    w._table(st, [s.resolve("scope/S-harv")], {PR_URL: "resource/R-ahead"})
    assert seen == [s.resolve("resource/R-ahead")]


# ── retries, the run lock and old pins ──────────────────────────────────────

def test_a_missing_own_node_stays_a_retry_not_linked_missing():
    """``linked-missing`` only when a linked node is really gone (read back):
    the same refusal with every linked node present stays [transient]."""
    s = _store()
    _write(s, CODE_KEY, _commit(), COMMIT_SCRIPT)
    real = s.create

    def refuse(doc):
        if doc["@type"] == "ibis:Argument":
            return {"error": "reference_target_missing: " + doc["@id"]}
        return real(doc)
    s.create = refuse
    res = W.Writer(s, _ctx(s, GH_KEY), construer=_Scripted({_pr().ref.key: PR_SCRIPT}),
                   rules=RULES).run([_pr()])[0]
    assert res.blocked is not None and res.blocked.cause == "write-failed"
    assert res.blocked.verdict_class == "transient"


def test_enrich_apply_holds_a_run_lock(tmp_path):
    """A second ``enrich --apply`` of the project on this computer is refused
    while one runs (the resume branch relies on runs being one at a time)."""
    s, p_res = _read_before_enrich()
    d = _Deps(s, {_pr().ref.key: ENRICH_SCRIPT})
    lock = tmp_path / "p.enrich.lock"
    d.lock = lambda project: E.run_lock(lock)
    with E.run_lock(lock):
        ctx = _ectx(s, "--apply")
        assert E.handler(ctx, deps=d) == cli.ERROR
        assert ctx.out.getvalue().strip() == E.BUSY and d.ex.con.calls == 0
    ctx = _ectx(s, "--apply")
    assert E.handler(ctx, deps=d) == cli.OK


def test_an_old_pin_is_refused_before_the_candidate_reads(monkeypatch):
    s, p_res = _read_before_enrich()
    d = _Deps(s, {})

    class Old(_Pin):
        template_version = 16
    d.ex.pin = lambda project: Old()
    monkeypatch.setattr(E, "candidates", lambda *a, **k: pytest.fail("read the candidates"))
    ctx = _ectx(s, "--apply")
    assert E.handler(ctx, deps=d) == cli.ERROR and ctx.out.getvalue().strip() == E.OLD_PIN


def _linked_issues(s):
    return coverage.linked_claims(s.read, s.resolve, s.resolve("scope/S-proj"),
                                  [s.resolve("scope/S-harv"), s.resolve("scope/S-proj")],
                                  [COMMIT_URL])


def test_a_torn_stamp_is_not_a_finished_pass():
    s = _store()
    c_res, _ = _write(s, CODE_KEY, _commit(), COMMIT_SCRIPT)
    assert _linked_issues(s)
    s.torn.add(s.resolve(R.stamp_id(c_res.pass_iri, 0)))
    assert _linked_issues(s) == []


def test_a_half_written_enrich_record_gets_no_handle():
    """An enrich record whose enrich stamp is absent (a stopped ``enrich``):
    its claims are not shown as handles; with the stamp they are."""
    s, p_res = _read_before_enrich()
    script = {"decisions": [], "open_issues": [PR_SCRIPT["open_issues"][0]]}
    assert E.handler(_ectx(s, "--apply"), deps=_Deps(s, {_pr().ref.key: script})) == cli.OK
    pr = lambda: coverage.linked_claims(  # noqa: E731
        s.read, s.resolve, s.resolve("scope/S-proj"),
        [s.resolve("scope/S-harv"), s.resolve("scope/S-proj")], [PR_URL])
    (follow,) = _of(s, "Issue", **{"ibis:specializes": _commit_chain(s, None)[0]})
    assert follow in [i["id"] for i in pr()]
    stamp = s.resolve(R.enrich_stamp_id(p_res.pass_iri, R.ENRICH_GEN))
    s.torn.add(stamp)  # a torn enrich stamp is not a finished one
    assert follow not in [i["id"] for i in pr()]
    s.torn.discard(stamp)
    del s.nodes[stamp]
    assert follow not in [i["id"] for i in pr()]


class _RU:
    """``server.ResourceUpdate`` and the engine's version read, scripted."""

    def __init__(self, replies, versions=(0,)):
        self.replies, self.versions, self.calls = list(replies), list(versions), []

    def version(self, eid):
        v = self.versions.pop(0) if len(self.versions) > 1 else self.versions[0]
        return type("V", (), {"version": v})()

    def update(self, rid, expected_version, references=None, **k):
        self.calls.append((rid, expected_version, list(references or ()), k))
        return json.dumps(self.replies.pop(0))


def _graph_store(monkeypatch, ru):
    from neptune_memory import server, versioned_entity
    monkeypatch.setattr(server, "ResourceUpdate", ru.update)
    monkeypatch.setattr(versioned_entity, "_read_versioned_state", ru.version)
    return W.GraphStore(read_fn=lambda c, p: [])


def test_graph_store_links_through_resource_update_on_an_unversioned_unit(monkeypatch):
    """The link write is the typed ResourceUpdate with ``references`` (no raw
    write shape is added): a unit not versioned yet sends
    expected_version 0, and no content, so no new version."""
    ru = _RU([{"id": "a", "current_version": 0, "references_added": ["t1"]}])
    store = _graph_store(monkeypatch, ru)
    assert store.add_references("a", ["t1", "t1", "a"]) is True
    assert ru.calls == [("a", 0, ["t1"], {})]


def test_graph_store_rereads_the_version_once_on_a_conflict(monkeypatch):
    ru = _RU([{"error": "version_conflict: expected v/2 but current is v/3"},
              {"id": "a", "current_version": 3, "references_added": ["t1"]}], versions=[2, 3])
    store = _graph_store(monkeypatch, ru)
    assert store.add_references("a", ["t1"]) is True
    assert [(c[1]) for c in ru.calls] == [2, 3]
    from neptune_memory.graph import GraphError
    ru = _RU([{"error": "version_conflict: x"}, {"error": "version_conflict: y"}], versions=[1, 2])
    store = _graph_store(monkeypatch, ru)
    with pytest.raises(GraphError, match="version_conflict"):
        store.add_references("a", ["t1"])
    assert len(ru.calls) == 2  # one retry only


def test_graph_store_rerun_with_every_edge_present_is_still_a_win(monkeypatch):
    """ResourceUpdate skips targets already linked and writes nothing when
    none is left (``references_added: []``): the edges exist, so it is a win
    and no new version is made."""
    ru = _RU([{"id": "a", "current_version": 0, "references_added": []}])
    assert _graph_store(monkeypatch, ru).add_references("a", ["t1"]) is True


def test_graph_store_a_gone_target_or_a_lost_edge_is_not_added(monkeypatch):
    ru = _RU([{"error": "Reference target not found: t1"}])
    assert _graph_store(monkeypatch, ru).add_references("a", ["t1"]) is False
    ru = _RU([{"id": "a", "current_version": 0, "references_added": [],
               "references_missing": ["t1"]}])
    assert _graph_store(monkeypatch, ru).add_references("a", ["t1"]) is False


def test_graph_store_drops_a_gone_target_and_sends_the_rest_of_its_chunk_once(monkeypatch):
    """The tool refuses a whole call for one removed target; the store drops
    that id and sends the rest of the chunk once more, so the other edges do
    not wait for the next ``link``. The chunk still is not a win (one target
    was not added), and a second gone target ends the chunk."""
    ru = _RU([{"error": "Reference target not found: t1"},
              {"id": "a", "current_version": 0, "references_added": ["t2", "t3"]}])
    assert _graph_store(monkeypatch, ru).add_references("a", ["t1", "t2", "t3"]) is False
    assert [c[2] for c in ru.calls] == [["t1", "t2", "t3"], ["t2", "t3"]]
    ru = _RU([{"error": "Reference target not found: t1"},
              {"error": "Reference target not found: t2"}])
    assert _graph_store(monkeypatch, ru).add_references("a", ["t1", "t2", "t3"]) is False
    assert [c[2] for c in ru.calls] == [["t1", "t2", "t3"], ["t2", "t3"]]
    # An id the store did not send (an unexpected reply) is not retried.
    ru = _RU([{"error": "Reference target not found: zz"}])
    assert _graph_store(monkeypatch, ru).add_references("a", ["t1", "t2"]) is False
    assert len(ru.calls) == 1


def test_graph_store_reports_references_added_only_when_every_chunk_landed(monkeypatch):
    from neptune_memory.graph import _MAX_REFERENCES
    ru = _RU([{"id": "a", "current_version": 0, "references_added": ["x"]},
              {"error": "Reference target not found: t50"}])
    store = _graph_store(monkeypatch, ru)
    assert store.add_references("a", [f"t{i}" for i in range(_MAX_REFERENCES + 1)]) is False
    assert [len(c[2]) for c in ru.calls] == [_MAX_REFERENCES, 1]


def test_a_batch_reads_its_linked_passes_once():
    """The tables of a batch's units share one ``stamped_passes`` read (the
    adoption scan of the project tree), not one per unit."""
    s = _store()
    _write(s, CODE_KEY, _commit(), COMMIT_SCRIPT)
    real, calls, given = s.stamped_passes, [], []
    s.stamped_passes = lambda project, urls: calls.append(list(urls)) or real(project, urls)
    real_lc = s.linked_claims
    s.linked_claims = lambda *a, passes=None, **k: given.append(passes) or real_lc(
        *a, passes=passes, **k)
    pr48 = Unit(ref=UnitRef(adapter="github", root_id=f"github.com/{REPO}", unit_id="pull/48",
                            rev=1), canonical_url=f"https://github.com/{REPO}/pull/48", title="t",
                body=PR_BODY, complete=True, linked_urls=[COMMIT_URL])
    con = _Scripted({})
    W.Writer(s, _ctx(s, GH_KEY), construer=con, rules=RULES).run([_pr(), pr48])
    assert calls == [[COMMIT_URL]] and len(given) == 2 and all(g for g in given)
    assert all(u.handles == {"I1", "I1.P1"} for pr in con.prompts for u in pr.units)


def test_candidates_keep_every_batchs_half_written_records_out(monkeypatch):
    """The candidates' pass read in url batches keeps each batch's skip list:
    with batches of one url, a half-written
    enrich record of the first batch is still left out."""
    s, p_res = _read_before_enrich()
    sha2 = "5e" * 20
    body2 = COMMIT_BODY.replace(SHA, sha2).replace(
        "Update server version and keep the Redis compatibility version (#47)",
        "Follow up on the server version (#47)")
    url2 = f"https://github.com/{REPO}/commit/{sha2}"
    _write(s, CODE_KEY, Unit(ref=UnitRef(adapter="code", root_id=f"github.com/{REPO}",
                                         unit_id=sha2, rev=sha2), canonical_url=url2,
                             title="c2", body=body2, complete=True),
           {"decisions": [], "open_issues": []})
    assert _link(s) == 1
    seen = []
    real = coverage.linked_claims

    def spy(*a, passes=None, **k):
        seen.append(passes)
        return real(*a, passes=passes, **k)
    monkeypatch.setattr(coverage, "linked_claims", spy)
    monkeypatch.setattr(L, "URL_BATCH", 1)
    real_sp = coverage.stamped_passes
    monkeypatch.setattr(coverage, "stamped_passes", lambda read, res, project, urls: dict(
        real_sp(read, res, project, urls), **{coverage.SKIP: [f"skip-{urls[0]}"]}))
    E.candidates(s, s.resolve("scope/S-proj"), err=io.StringIO())
    (passes,) = seen
    assert passes[coverage.SKIP] == sorted([f"skip-{COMMIT_URL}", f"skip-{url2}"])
