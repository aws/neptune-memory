# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 ``record-answers``: owner answers as DecisionRecords
(design R12, R32, C15).

U tier: no graph. The Decision read and the typed tools are injected.

Covers the answer store, the interview resources (``interview.json``,
``floors.json``), ``--open``, ``--only`` and ``--show --set``;
``test_sop_post_consent_has_no_ask`` reads the v2 bootstrap SOP. Rows that
need a graph-backed run of that SOP are not in this module.
"""
import json
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(TEST_DIR))

from neptune_memory.backfill import answers as A  # noqa: E402
from neptune_memory.backfill import cli  # noqa: E402
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402

MIN_COLLECTED = 122

SCOPE = "https://g.example/scope/S-00000123abcd"
WORDS = "Yes, go ahead and read the repository."


class Tools:
    """Fake DecisionRecord / ScopeAddMember / Decision read."""

    def __init__(self, rows=None, scaffold=None):
        self.rows = rows or []
        self.scaffold = scaffold or []
        self.records, self.members, self.reads = [], [], []

    def read(self, cypher, params):
        self.reads.append((cypher, params))
        if "rationaleIn" in cypher:
            return self.scaffold
        return self.rows

    def decision_record(self, **kw):
        self.records.append(kw)
        n = len(self.records)
        return {"id": f"https://g.example/decision/D-0000000{n}",
                "scaffold_issue": f"https://g.example/issue/I-{n}",
                "scaffold_position": f"https://g.example/position/P-{n}",
                "scaffold_argument": f"https://g.example/argument/A-{n}",
                "scaffold_evidence": f"https://g.example/evidence/EV-{n}"}

    def scope_add_member(self, scope, entity):
        self.members.append((scope, entity))
        return {"ok": True}


def _row(value="yes", did="https://g.example/decision/D-old", created="2026-11-01T08:00:00Z"):
    return {"id": did, "answer": value, "created": created}


def test_record_writes_one_prefixed_decision_and_scopes_scaffold():
    t = Tools()
    res = A.record(SCOPE, "start", "yes", WORDS, tools=t)
    (kw,) = t.records
    assert kw["question"].startswith("[answer start] ") and kw["answer"] == "yes"
    assert kw["human_statement"] == WORDS and kw["scope_id"] == SCOPE and not kw.get("precedent")
    # DecisionRecord scopes the Decision and Issue; the other three are added here.
    assert [e.rsplit("/", 1)[0].rsplit("/", 1)[-1] for _, e in t.members] == \
        ["position", "argument", "evidence"]
    assert res.written == 1


def test_replay_same_answer_writes_no_decision_but_rescopes_scaffold():
    """A fault between DecisionRecord and its ScopeAddMember calls, then a
    replay: 0 new Decisions, the three scaffold nodes are scoped."""
    scaffold = [{"issue": "I-x", "position": "P-x", "argument": "A-x", "evidence": "EV-x"}]
    t = Tools(rows=[_row()], scaffold=scaffold)
    res = A.record(SCOPE, "start", "yes", WORDS, tools=t)
    assert t.records == [] and res.written == 0
    assert [e for _, e in t.members] == ["P-x", "A-x", "EV-x"]


def test_different_answer_needs_supersede():
    t = Tools(rows=[_row("no")])
    with pytest.raises(A.AnswerConflict):
        A.record(SCOPE, "start", "yes", WORDS, tools=t)
    assert t.records == []
    A.record(SCOPE, "start", "yes", WORDS, supersede=True, tools=t)
    (kw,) = t.records
    assert kw["precedent"] == "https://g.example/decision/D-old"


def test_two_current_answers_are_malformed():
    t = Tools(rows=[_row(), _row(did="https://g.example/decision/D-two")])
    with pytest.raises(A.Malformed):
        A.current(SCOPE, "start", read_fn=t.read)


def test_read_is_exact_scope_prefix_keyed_and_bounded():
    t = Tools(rows=[_row()])
    got = A.current(SCOPE, "report_channel", read_fn=t.read)
    (cypher, params), = t.reads
    assert "STARTS WITH $prefix" in cypher and "LIMIT 2" in cypher
    assert "narrower" not in cypher  # exact scope: never the harvested child
    assert params == {"sid": SCOPE, "prefix": "[answer report_channel] "}
    assert got.value == "yes"


@pytest.mark.parametrize("qid", ["", "Start", "1start", "start now", "x" * 65, "a;b"])
def test_question_id_refused_before_any_call(qid):
    t = Tools()
    with pytest.raises(A.BadAnswer):
        A.record(SCOPE, qid, "yes", WORDS, tools=t)
    assert t.reads == [] and t.records == []


@pytest.mark.parametrize("qid,value,ok", [
    ("start", "yes", True), ("start", "maybe", False),
    ("report_channel", "C0OWNER001", True), ("report_channel", "C0OWNER001 --x", False),
    ("report_channel", "none", True), ("reader_code", "no", True),
])
def test_answer_values_validated(qid, value, ok):
    t = Tools()
    if ok:
        A.record(SCOPE, qid, value, WORDS, tools=t)
        assert len(t.records) == 1
    else:
        with pytest.raises(A.BadAnswer):
            A.record(SCOPE, qid, value, WORDS, tools=t)
        assert t.records == []


def test_consent_yes_no_and_expiry():
    now = "2026-11-02T08:00:00Z"
    assert A.consent(SCOPE, now=now, read_fn=Tools(rows=[_row("yes")]).read) == (True, None)
    assert A.consent(SCOPE, now=now, read_fn=Tools(rows=[_row("no")]).read) == (False, "no-consent")
    assert A.consent(SCOPE, now=now, read_fn=Tools().read) == (False, "no-consent")
    old = _row("yes", created="2026-07-01T08:00:00Z")
    assert A.consent(SCOPE, now=now, read_fn=Tools(rows=[old]).read) == (False, "consent-expired")
    for cause in ("no-consent", "consent-expired"):
        assert owner_text_ok(A.CONSENT_LINES[cause])


# ── the verb ──────────────────────────────────────────────────────────────

def _ctx(extra, scope=SCOPE):
    import argparse
    return cli.Context(verb="record-answers", args=argparse.Namespace(scope="S-00000123abcd"),
                       scope_iri=scope, environ={}, extra=extra, out=sys.stdout)


def test_verb_records_from_answer_file(tmp_path, capsys):
    f = tmp_path / "a.json"
    f.write_text(json.dumps({"answer": "yes", "human_statement": WORDS}))
    t = Tools()
    code = A.handler(_ctx(["--question", "start", "--answer-file", str(f)]), tools=t,
                     session=lambda: "https://g.example/session/s-1")
    assert code == cli.OK and len(t.records) == 1
    for line in capsys.readouterr().out.splitlines():
        assert owner_text_ok(line), line


def test_verb_refuses_without_session(tmp_path, capsys):
    f = tmp_path / "a.json"
    f.write_text(json.dumps({"answer": "yes", "human_statement": WORDS}))
    t = Tools()
    code = A.handler(_ctx(["--question", "start", "--answer-file", str(f)]), tools=t,
                     session=lambda: None)
    assert code == cli.ERROR and t.records == [] and t.reads == []
    assert "session" in capsys.readouterr().out.lower()


def test_verb_bad_file_and_conflict(tmp_path):
    t = Tools(rows=[_row("no")])
    f = tmp_path / "a.json"
    f.write_text("{not json")
    sess = lambda: "s"  # noqa: E731
    assert A.handler(_ctx(["--question", "start", "--answer-file", str(f)]), tools=t,
                     session=sess) == cli.ERROR
    f.write_text(json.dumps({"answer": "yes", "human_statement": WORDS}))
    assert A.handler(_ctx(["--question", "start", "--answer-file", str(f)]), tools=t,
                     session=sess) == cli.NEEDS_PERSON
    assert A.handler(_ctx(["--question", "start", "--answer-file", str(f), "--supersede"]),
                     tools=t, session=sess) == cli.OK


def test_verb_show_prints_current_answer(capsys):
    t = Tools(rows=[_row("C0OWNER001")])
    assert A.handler(_ctx(["--show", "--question", "report_channel"]), tools=t,
                     session=lambda: None) == cli.OK
    assert capsys.readouterr().out.strip() == "report_channel=C0OWNER001"


def test_show_rejects_malformed_stored_answer(capsys):
    """A stored value another writer planted is checked again on output."""
    t = Tools(rows=[_row("C0OWNER001 --x")])
    assert A.handler(_ctx(["--show", "--question", "report_channel"]), tools=t,
                     session=lambda: None) == cli.NEEDS_PERSON
    out = capsys.readouterr().out
    assert "C0OWNER001" not in out and "=" not in out
    assert all(owner_text_ok(l) for l in out.splitlines())


def test_statement_returns_the_owners_words():
    scaffold = [{"issue": "I-x", "position": "P-x", "argument": "A-x", "evidence": "EV-x",
                 "words": WORDS}]
    t = Tools(rows=[_row()], scaffold=scaffold)
    assert A.statement(SCOPE, "start", read_fn=t.read) == WORDS
    assert A.statement(SCOPE, "start", read_fn=Tools().read) is None


def test_consent_with_unreadable_now_is_expired_not_a_crash():
    """A ``now`` that does not parse reads as an expired consent."""
    assert A.consent(SCOPE, now="not a time", read_fn=Tools(rows=[_row("yes")]).read) == \
        (False, "consent-expired")


def test_verb_graph_write_failure_is_one_plain_line(tmp_path, capsys):
    """A failed DecisionRecord is exit 1 with a plain
    line from the verb itself, not an exception."""
    f = tmp_path / "a.json"
    f.write_text(json.dumps({"answer": "yes", "human_statement": WORDS}))
    t = Tools()
    t.decision_record = lambda **kw: {"error": "boom"}
    assert A.handler(_ctx(["--question", "start", "--answer-file", str(f)]), tools=t,
                     session=lambda: "s") == cli.ERROR
    assert all(owner_text_ok(l) for l in capsys.readouterr().out.splitlines())


def test_tool_reply_error_is_not_reported_as_a_bad_file(tmp_path, capsys):
    """A ValueError from a tool reply is a save
    failure, not "check the answer file"."""
    f = tmp_path / "a.json"
    f.write_text(json.dumps({"answer": "yes", "human_statement": WORDS}))
    t = Tools()

    def bad_reply(**kw):
        raise ValueError("Expecting value: line 1 column 1")

    t.decision_record = bad_reply
    assert A.handler(_ctx(["--question", "start", "--answer-file", str(f)]), tools=t,
                     session=lambda: "s") == cli.ERROR
    out = capsys.readouterr().out
    assert A.NOT_SAVED in out and A.BAD_INPUT not in out


# ── The interview resources and --open ──────────────────────────────────────

RESOURCES = ROOT / "integrations" / "kirocrew" / "skills" / "neptune-memory-bootstrap" / "resources"
PARKED = {"sync_schedule", "sync_incomplete", "sync_consent"}
WEEKLY_TEXT = ("Post a weekly report of what the project's memory learned? Each week an assistant "
               "runs on its own, reads the project's memory, uses the language model on it and "
               "posts one message. The suggested time is Mondays 08:00 UTC ({weekly_local_time} "
               "your time). Answer yes, no, or a cron expression.")


def _I():
    """The interview module, imported inside each test so that a missing
    module fails each row on its own instead of one collection error."""
    from neptune_memory.backfill import interview
    return interview


def _src(adapter, root, label, connection=None):
    s = {"adapter": adapter, "root_id": root, "label": label}
    if connection:
        s["connection"] = connection
    return s


CODE = _src("code", "github.com/example/cache-proxy", "cache-proxy")
GLIDE = _src("code", "github.com/example/glide", "glide")
GH = _src("github", "github.com/acme/kv", "kv PRs")


class Store:
    """Answers by question id, read the way answers.READ reads them (prefix-keyed)."""

    def __init__(self, answers=None):
        self.answers = dict(answers or {})
        self.records, self.members, self.reads = [], [], []

    def read(self, cypher, params):
        self.reads.append((cypher, params))
        if "rationaleIn" in cypher:
            return []
        qid = params["prefix"][len("[answer "):-2]
        if qid not in self.answers:
            return []
        n = sorted(self.answers).index(qid)
        return [_row(self.answers[qid], did=f"https://g.example/decision/D-{n:08x}")]

    def decision_record(self, **kw):
        self.records.append(kw)
        return {"id": "https://g.example/decision/D-new"}

    def scope_add_member(self, scope, entity):
        self.members.append((scope, entity))
        return {"ok": True}


def _bootstrap_answers(sources=(CODE, GLIDE, GH), **over):
    I = _I()
    srcs = [dict(s) for s in sources]
    got = {"project_name": "Proxy", "purpose": "Make the proxy memory useful.",
           "design_links": "https://w.example/design", "people": "Alice",
           "sources": json.dumps(srcs), "priority": "cache-proxy first",
           "standing_instructions": "none"}
    for fam in {s["adapter"] for s in srcs}:
        got[f"reader_{fam}"] = "yes"
    for s in srcs:
        got[I.horizon_id(s)] = "months:3"
    got.update(over)
    return got


def _open(store, *extra, capsys=None):
    code = A.handler(_ctx(["--open", *extra]), tools=store, session=lambda: None)
    return code, (capsys.readouterr().out if capsys else "")


def test_closed_question_set():
    doc = json.loads((RESOURCES / "interview.json").read_text(encoding="utf-8"))
    items = [e for v in doc["sets"].values() for e in v]
    assert len(items) == 19
    assert all("category" in e for e in items)
    assert {e["category"] for e in items} <= _I().CATEGORIES
    assert not {e["id"] for e in items} & PARKED
    assert set(doc["sets"]) == {"bootstrap", "consent", "human_step", "enable_sync"}
    weekly, = (e for e in items if e["id"] == "weekly_report")
    assert weekly["text"] == WEEKLY_TEXT
    assert [e["id"] for e in doc["sets"]["enable_sync"]] == \
        ["old_jobs_removed", "weekly_report", "report_channel"]
    assert {e["id"] for e in items} >= {"start", "report_channel", "reader_code", "people",
                                        "readers", "reader_github"}
    people, = (e for e in items if e["id"] == "people")
    assert people["text"] == "Who owns this project?"


def test_no_workspace_question():
    import re
    for _, e in _I().entries():
        assert not re.search(r"(?i)workspace", e["category"] + " " + e["text"]), e["id"]


def test_questions_pass_denylist():
    I = _I()
    for _, e in I.entries():
        assert I.DENY.search(e["text"]) is None, e["id"]
        assert owner_text_ok(e["text"]), e["id"]
        for key in ("reason", "reason_github", "default"):  # said with the question
            assert I.DENY.search(e.get(key, "")) is None, (e["id"], key)
            assert owner_text_ok(e.get(key, "")), (e["id"], key)
    for bad in ("Which fetch command should I store?", "Re-pin the template?",
                "Reset the watermark?", "Do you want a recorded yes?"):
        assert I.DENY.search(bad)


def test_reader_confirmation_wording():
    I = _I()
    text = I.render("reader_code", _bootstrap_answers(sources=(CODE,)))
    assert text == ("Read the cache-proxy repo the standard NeptuneMemory way? It only "
                    "reads; nothing there changes. Default: yes. Press enter to accept.")
    assert I.DENY.search(text) is None and owner_text_ok(text)
    two = _bootstrap_answers(sources=(CODE, GLIDE))
    assert I.render("reader_code", two).startswith(
        "Read the cache-proxy and glide repos the standard NeptuneMemory way? It only")


def test_reader_github_question_names_the_sign_in():
    """A github source is read with this computer's GitHub sign-in, through no
    connection; the question says so and gives the public-text warning."""
    I = _I()
    text = I.render("reader_github", _bootstrap_answers(sources=(GH,)))
    assert text.startswith("Read the kv PRs pull requests and issues with this computer's "
                           "GitHub sign-in? It only reads; nothing there changes. A public "
                           "repository's pull requests and issues include text anyone can write")
    assert "through" not in text and "connection" not in text
    assert I.DENY.search(text) is None and owner_text_ok(text)
    assert (I.FAMILY_LABEL, I.DEFAULT_CONNECTION, I.NO_CONNECTION) == ({}, {}, ("code", "github"))


def test_categoriser_flags_uncategorised():
    I = _I()
    assert I.categorise("What fetch command should I use?") is None
    got = _bootstrap_answers()
    assert I.categorise(I.render("start", got)) == "start-consent"
    assert I.categorise(I.render("reader_github", got)) == "reader-confirmation"
    assert I.categorise(I.render("weekly_report", got)) == "weekly-report"
    assert I.categorise("Who owns this project?") == "people"


@pytest.mark.parametrize("case", ["all_yes", "start_declined", "answer_missing"])
def test_record_answers_open_exit_codes(case, capsys):
    got = _bootstrap_answers(start="yes")
    want = {"all_yes": cli.OK, "start_declined": cli.DECLINED, "answer_missing": cli.NEEDS_PERSON}
    if case == "start_declined":
        got["start"] = "not now"
    if case == "answer_missing":
        del got["people"]
    store = Store(got)
    # A yes younger than the 90-day TTL: the fake row's created is fixed, so
    # the consent read is given today's date through the row.
    store.read = _fresh(store.read)
    code, out = _open(store, capsys=capsys)
    assert code == want[case]
    if case == "start_declined":
        assert "declined=start decision=https://g.example/decision/D-" in out
        assert A.DECLINED["start"] in out
    if case == "answer_missing":
        assert out.splitlines()[0] == "people: Who owns this project? They are recorded as the project's owners."
        assert not any(l.startswith("start:") for l in out.splitlines())
    if case == "all_yes":
        assert out == ""
    assert store.records == []  # --open records nothing


def _fresh(read):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def wrapped(cypher, params):
        return [dict(r, created=now) for r in read(cypher, params)]
    return wrapped


def test_open_prints_the_next_unanswered_question_in_order(capsys):
    got = {"project_name": "Proxy", "purpose": "Make the proxy memory useful.",
           "design_links": "none"}
    code, out = _open(Store(got), "--set", "bootstrap", capsys=capsys)
    assert code == cli.NEEDS_PERSON
    lines = out.splitlines()
    assert lines[0] == "people: Who owns this project? They are recorded as the project's owners."
    assert lines[1].startswith("sources: ")
    assert all(owner_text_ok(l.split(": ", 1)[1]) for l in lines)


def test_open_weekly_report_no_exits_0_not_5(capsys):
    store = Store({"old_jobs_removed": "done", "weekly_report": "no", "report_channel": "none"})
    code, out = _open(store, "--set", "enable_sync", "--project-key", "proxy", capsys=capsys)
    assert code == cli.OK and store.records == []
    store = Store({"old_jobs_removed": "later", "weekly_report": "no", "report_channel": "none"})
    code, out = _open(store, "--set", "enable_sync", "--project-key", "proxy", capsys=capsys)
    assert code == cli.DECLINED and "declined=old_jobs_removed" in out
    assert owner_text_ok(A.DECLINED["old_jobs_removed"])


@pytest.mark.parametrize("weekly,listed", [
    (None, False), ("no", False), ("yes", True), ("30 9 * * 2", True)])
def test_open_enable_sync_lists_report_channel_only_after_a_weekly_yes(weekly, listed, capsys):
    """The report channel is asked only once the owner wants the
    weekly report (``yes`` or a schedule of their own); unanswered or ``no``
    leaves it out of ``--open --set enable_sync``."""
    answers = {"old_jobs_removed": "done"}
    if weekly is not None:
        answers["weekly_report"] = weekly
    code, out = _open(Store(answers), "--set", "enable_sync", "--project-key", "proxy",
                      capsys=capsys)
    ids = [l.split(":", 1)[0] for l in out.splitlines()]
    assert ("report_channel" in ids) is listed, out
    if weekly is None:
        assert code == cli.NEEDS_PERSON and ids == ["weekly_report"]
    elif listed:
        assert code == cli.NEEDS_PERSON and ids == ["report_channel"]
    else:
        assert code == cli.OK and out == ""


def test_open_enable_sync_renders_the_job_names(capsys):
    code, out = _open(Store({}), "--set", "enable_sync", "--project-key", "proxy", capsys=capsys)
    assert code == cli.NEEDS_PERSON
    assert out.splitlines()[0].startswith(
        "old_jobs_removed: Remove the job named nm-proxy-daily-sync (and nm-proxy-weekly-report")
    assert "{" not in out
    # Without the key the job name cannot be said: a usage error, not a guess.
    assert _open(Store({}), "--set", "enable_sync")[0] == cli.ERROR


def test_record_answers_open_only_prints_one_rendered_question(tmp_path, capsys):
    f = tmp_path / "a.json"
    f.write_text("untouched")
    store = Store({"weekly_report": "yes"})
    code, out = _open(store, "--only", "weekly_report", capsys=capsys)
    lines = out.splitlines()
    assert code == cli.OK and len(lines) == 2
    assert lines[0].startswith("weekly_report: Post a weekly report") and "{" not in lines[0]
    assert lines[1] == "default=yes"
    assert store.records == [] and f.read_text() == "untouched"
    code, out = _open(Store({}), "--only", "weekly_report", capsys=capsys)
    assert code == cli.OK and out.splitlines()[1] == "default="
    assert _open(Store({}), "--only", "fetch_command")[0] == cli.ERROR


def test_reader_question_once_per_family(capsys):
    I = _I()
    got = _bootstrap_answers()
    for q in [k for k in got if k.startswith("reader_")]:
        del got[q]
    code, out = _open(Store(got), "--set", "bootstrap", capsys=capsys)
    asked = [l.split(":", 1)[0] for l in out.splitlines()]
    assert code == cli.NEEDS_PERSON
    # Two or more open reader questions are asked in one line.
    assert asked == ["readers"]
    assert ("the cache-proxy and glide repos the standard NeptuneMemory way; the kv PRs pull "
            "requests and issues with this computer's GitHub sign-in?") in out
    got["reader_github"] = "yes"
    code, out = _open(Store(got), "--set", "bootstrap", capsys=capsys)
    assert [l.split(":", 1)[0] for l in out.splitlines()][0] == "reader_code"
    # One horizon per source.
    srcs = I.parse_sources(got["sources"])
    assert len({I.horizon_id(s) for s in srcs}) == 3
    assert [q for q in I.bootstrap_ids(srcs) if q.startswith("horizon:")] == \
        [I.horizon_id(s) for s in srcs]


def test_consent_line():
    I = _I()
    got = _bootstrap_answers(**{I.horizon_id(CODE): "beginning"})
    text = I.render("start", got)
    assert "Proxy" in text and "cache-proxy, glide and kv PRs" in text
    assert ("It runs in the background; you'll get a message when each source finishes "
            "(about a few hours).") in text
    assert "{" not in text and owner_text_ok(text) and I.DENY.search(text) is None
    assert I.categorise(text) == "start-consent"
    # A family the owner said no to is not in the plan.
    assert "kv PRs" not in I.render("start", dict(got, reader_github="no"))


def test_start_not_now_creates_no_run(capsys):
    """'not now' is a decline: --open exits 5 naming the Decision, and the
    consent read pin and step gate on says no (they then write nothing;
    test_bf2_step / test_bf2_pin_unit hold their exit-2 rows)."""
    store = Store(_bootstrap_answers(start="not now"))
    code, out = _open(store, capsys=capsys)
    assert code == cli.DECLINED and "decision=" in out
    assert A.consent(SCOPE, read_fn=store.read) == (False, "no-consent")


def test_show_set_enable_sync_normalises_the_schedule(capsys):
    def show(answers):
        code = A.handler(_ctx(["--show", "--set", "enable_sync"]), tools=Store(answers),
                         session=lambda: None)
        return code, capsys.readouterr().out
    assert show({"weekly_report": "yes", "report_channel": "C0OWNER001"}) == \
        (cli.OK, "weekly_schedule=0 8 * * 1\nreport_channel=C0OWNER001\n")
    assert show({"weekly_report": "no", "report_channel": "none"}) == \
        (cli.OK, "weekly_schedule=none\nreport_channel=none\n")
    assert show({"weekly_report": "30 9 * * 2", "report_channel": "none"})[1].startswith(
        "weekly_schedule=30 9 * * 2\n")
    # Planted or missing: no value printed, the question is asked again.
    code, out = show({"weekly_report": "yes", "report_channel": "C0OWNER001 --x"})
    assert code == cli.NEEDS_PERSON and "C0OWNER001" not in out and "open=report_channel" in out


@pytest.mark.parametrize("qid,value", [
    ("weekly_report", "9am"), ("weekly_report", "not now"), ("report_channel", "general"),
    ("start", "maybe"), ("horizon:code-0123456789", "last year"),
    ("sources", json.dumps([{"adapter": "code", "root_id": "example/cache-proxy",
                             "label": "cache-proxy"}])),
])
def test_invalid_answer_is_asked_again_exit3(tmp_path, capsys, qid, value):
    f = tmp_path / "a.json"
    f.write_text(json.dumps({"answer": value, "human_statement": WORDS}))
    store = Store()
    assert A.handler(_ctx(["--question", qid, "--answer-file", str(f)]), tools=store,
                     session=lambda: "s") == cli.NEEDS_PERSON
    assert store.records == [] and A.REASK in capsys.readouterr().out
    assert owner_text_ok(A.REASK)


@pytest.mark.parametrize("qid,value", [
    ("start", "not now"), ("old_jobs_removed", "none"), ("horizon:code-0123456789", "months:6"),
    ("horizon:github-0123456789", "today"), ("weekly_report", "0 8 * * MON"),
    ("weekly_report", "0 8 * jan *"),
    ("sources", json.dumps([CODE, GH])), ("purpose", "x" * 1500),
])
def test_interview_answers_accepted(qid, value):
    t = Tools()
    A.record(SCOPE, qid, value, WORDS, tools=t)
    assert len(t.records) == 1


def test_sources_answer_rules():
    I = _I()
    for bad in ([], [dict(CODE, connection="x")], [dict(GH, connection="x")], [CODE, CODE],
                [_src("jira", "X", "X")], [_src("code", "example/cache-proxy", "x")],
                [_src("github", "https://github.com/acme/kv", "kv")],
                [_src("code", "gitlab.com/acme/kv", "kv")], [dict(CODE, label="a\nb")],
                [dict(CODE, label="a}b")], [dict(CODE, label="a{b")]):
        with pytest.raises(ValueError):
            I.parse_sources(json.dumps(bad))


def test_floors_json_is_plain():
    import re
    doc = json.loads((RESOURCES / "floors.json").read_text(encoding="utf-8"))
    items = doc["items"]
    assert len(items) == 7
    for it in items:
        assert re.fullmatch(r"CN-[0-9a-f]{8}", it["constraint_id"])
        assert "Floor" not in it["text"]
        assert _I().DENY.search(it["text"]) is None


def test_open_only_never_prints_another_question(capsys):
    """--only names one question: one whose text needs the sources answer
    says it cannot be shown yet (exit 3) instead of printing that question."""
    code, out = _open(Store({}), "--only", "reader_code", capsys=capsys)
    assert code == cli.NEEDS_PERSON and A.NOT_YET in out and "sources:" not in out
    assert owner_text_ok(A.NOT_YET)


def test_open_consent_without_answers_prints_each_question_once(capsys):
    code, out = _open(Store({}), "--set", "consent", capsys=capsys)
    lines = [l.split(":", 1)[0] for l in out.splitlines()]
    assert code == cli.NEEDS_PERSON and len(lines) == len(set(lines))
    assert lines[0] == "project_name" and "start" not in lines


def test_owner_words_with_braces_render_as_written(capsys):
    """A brace in the project name is the
    owner's text, not a placeholder; a project key outside pin's grammar is a
    usage error before any read."""
    I = _I()
    got = _bootstrap_answers(project_name="Proxy {v2}")
    assert "Project Proxy {v2} (standalone)" in I.render("start", got)
    store = Store()
    assert _open(store, "--set", "enable_sync", "--project-key", "a{b}")[0] == cli.ERROR
    assert store.reads == []


@pytest.mark.parametrize("doc", [{"human_statement": WORDS}, {"answer": 3, "human_statement": WORDS},
                                 ["yes"]])
def test_answer_file_without_an_answer_string_is_exit1(tmp_path, capsys, doc):
    """Exit 3 is for a value outside the question's rule;
    a file with no answer string is a file to fix (exit 1)."""
    f = tmp_path / "a.json"
    f.write_text(json.dumps(doc))
    assert A.handler(_ctx(["--question", "start", "--answer-file", str(f)]), tools=Store(),
                     session=lambda: "s") == cli.ERROR
    assert A.BAD_INPUT in capsys.readouterr().out


# ── The v2 bootstrap SOP asks nothing after the start answer (R12) ─────────

_ASKS = ("[OPTIONS:", "ask_question", "AskUserQuestion")


def _post_consent_problems(text: str) -> list:
    """Every step after the one whose fence records ``start`` must hold no
    ``Ask`` step and no question card (design G17)."""
    from _bf2 import procedure_lint as L
    lines = text.splitlines()
    st = L.steps(text)
    starts = [i for i, s in enumerate(st)
              if any("--question start" in lines[n] for n in s["lines"])]
    if not starts:
        return ["no step records start"]
    bad = []
    for s in st[starts[0] + 1:]:
        body = "\n".join(lines[n] for n in s["lines"])
        if s["title"].split()[0] == "Ask":
            bad.append(f"step {s['n']} asks")
        bad += [f"step {s['n']} names {a}" for a in _ASKS if a in body]
    return bad


def test_sop_post_consent_has_no_ask():
    """The shipped v2 bootstrap SOP asks nothing after the start answer, and
    no app.json command prompt names a question card."""
    skill = ROOT / "integrations" / "kirocrew" / "skills" / "neptune-memory-bootstrap"
    boot = (skill / "sops" / "backfill-v2" / "bootstrap-project.sop.md").read_text()
    assert _post_consent_problems(boot) == []
    app = json.loads((ROOT / "integrations" / "kirocrew" / "app.json").read_text())
    prompts = {c["id"]: c.get("prompt", "") for c in app["contributes"]["commands"]}
    assert "bootstrap-project-v2" in prompts, sorted(prompts)
    for cid, prompt in prompts.items():
        assert not any(a in prompt for a in _ASKS), cid


def test_post_consent_ask_fixture_fails():
    text = ("### 1. Record the start answer\n\n```bash nm-run expect-exit=0\n"
            "x record-answers --question start\n```\n\n### 2. Ask the owner again\n\n"
            "Use ask_question.\n")
    assert _post_consent_problems(text) == ["step 2 asks", "step 2 names ask_question"]


def test_a_one_word_reply_gets_its_own_line_not_could_not_be_read(tmp_path, capsys):
    """An owner's whole reply of "Yes." is under the 10 characters a
    DecisionRecord keeps. The line names the fix (write the question with
    the short reply) instead of saying the file could not be read."""
    f = tmp_path / "a.json"
    f.write_text(json.dumps({"answer": "yes", "human_statement": "Yes."}))
    store = Store()
    assert A.handler(_ctx(["--question", "reader_code", "--answer-file", str(f)]), tools=store,
                     session=lambda: "s") == cli.ERROR
    out = capsys.readouterr().out
    assert A.SHORT_WORDS in out and A.BAD_INPUT not in out and owner_text_ok(A.SHORT_WORDS)
    f.write_text(json.dumps({"answer": "yes", "human_statement":
                             "Read the bf2e2e repo the standard NeptuneMemory way? Yes."}))
    assert A.handler(_ctx(["--question", "reader_code", "--answer-file", str(f)]), tools=store,
                     session=lambda: "s") == cli.OK


# ── The project-name conflict answer picks the scope ───────────────────────

CONFLICT_DOC = {"question": "Use that one, or choose another name?", "answer": "use existing",
                "human_statement": "Use the existing one.", "project_key": "proxy-b",
                "project_name": "Proxy"}


def _conflict(tmp_path, *, doc=None, adopt=None, session=lambda: "s", store=None):
    f = tmp_path / "conflict.json"
    f.write_text(json.dumps(CONFLICT_DOC if doc is None else doc))
    seen = []

    def _adopt(key, name):
        seen.append((key, name))
        return adopt if adopt is not None else (SCOPE, None)
    store = store if store is not None else Store()
    code = A.handler(_ctx(["--question", "project_name_conflict", "--answer-file", str(f)],
                          scope=None), tools=store, session=session, adopt=_adopt)
    return code, store, seen


def test_conflict_use_existing_picks_the_scope_and_prints_nothing(tmp_path, capsys, monkeypatch):
    """After "use the existing project" the one command picks the scope from
    the request's key and name and records the answer there. It prints
    nothing, so the agent has no scope id to repeat to the owner (the scope
    goes to the selection file, ``test_conflict_use_existing_writes_the_selection``)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    code, store, seen = _conflict(tmp_path)
    out = capsys.readouterr().out
    assert code == cli.OK and seen == [("proxy-b", "Proxy")]
    assert out == "", out
    (kw,) = store.records
    assert kw["scope_id"] == SCOPE and kw["answer"] == "use existing"
    assert kw["question"].startswith("[answer project_name_conflict] ")
    assert kw["human_statement"] == "Use the existing one."


def test_conflict_use_existing_replay_prints_nothing(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    store = Store({"project_name_conflict": "use existing"})
    code, store, _ = _conflict(tmp_path, store=store)
    assert code == cli.OK and store.records == []
    assert capsys.readouterr().out == ""


def test_conflict_another_name_records_nothing_and_prints_nothing(tmp_path, capsys):
    doc = dict(CONFLICT_DOC, answer="another name: Proxy Two")
    code, store, seen = _conflict(tmp_path, doc=doc)
    assert code == cli.NEEDS_PERSON and store.records == [] and seen == []
    assert capsys.readouterr().out == ""


def test_conflict_no_usable_scope_says_why_and_records_nothing(tmp_path, capsys):
    from neptune_memory.backfill import preflight_v2 as PV
    for line in (PV.NOT_USABLE, PV.SEVERAL, PV.GONE):
        code, store, _ = _conflict(tmp_path, adopt=(None, line))
        out = capsys.readouterr().out
        assert code == cli.NEEDS_PERSON and store.records == []
        assert out.splitlines() == [line] and owner_text_ok(line)
        assert "S-" not in out


@pytest.mark.parametrize("doc,code,line", [
    (dict(CONFLICT_DOC, answer="maybe"), cli.NEEDS_PERSON, A.REASK),
    ({k: v for k, v in CONFLICT_DOC.items() if k != "project_key"}, cli.ERROR, A.BAD_INPUT),
    ({k: v for k, v in CONFLICT_DOC.items() if k != "project_name"}, cli.ERROR, A.BAD_INPUT),
    (dict(CONFLICT_DOC, human_statement="Use it."), cli.ERROR, A.SHORT_WORDS),
])
def test_conflict_bad_answer_files(tmp_path, capsys, doc, code, line):
    got, store, seen = _conflict(tmp_path, doc=doc)
    assert got == code and store.records == []
    assert capsys.readouterr().out.splitlines() == [line]


def test_conflict_bad_key_is_bad_input(tmp_path, capsys):
    def _adopt(key, name):
        raise ValueError("not a project key")
    f = tmp_path / "c.json"
    f.write_text(json.dumps(dict(CONFLICT_DOC, project_key="bad key")))
    code = A.handler(_ctx(["--question", "project_name_conflict", "--answer-file", str(f)],
                          scope=None), tools=Store(), session=lambda: "s", adopt=_adopt)
    assert code == cli.ERROR and capsys.readouterr().out.splitlines() == [A.BAD_INPUT]


def test_conflict_needs_the_session(tmp_path, capsys):
    code, store, seen = _conflict(tmp_path, session=lambda: None)
    assert code == cli.ERROR and store.records == [] and seen == []
    assert A.NO_SESSION in capsys.readouterr().out


@pytest.mark.parametrize("extra", [
    ["--question", "start", "--answer-file", "x.json"],
    ["--open", "--set", "bootstrap"],
    ["--question", "project_name_conflict", "--answer-file", "x.json", "--supersede"],
    ["--question", "project_name_conflict", "--show"],
])
def test_only_the_conflict_answer_runs_without_a_scope(extra, capsys):
    assert not A.handler.scopeless(extra)
    code = A.handler(_ctx(extra, scope=None), tools=Store(), session=lambda: "s",
                     adopt=lambda k, n: (SCOPE, None))
    assert code == cli.ERROR and capsys.readouterr().out.splitlines() == [cli.USAGE]


def test_scopeless_predicate_takes_the_conflict_answer():
    assert A.handler.scopeless(["--question", "project_name_conflict", "--answer-file", "x"])
    assert not A.handler.scopeless(["--question", "project_name_conflict"])
    assert not A.handler.scopeless(["--bogus"])


def test_conflict_answer_value_rule():
    assert A.check_value("project_name_conflict", "use existing") == "use existing"
    assert A.check_value("project_name_conflict", "another name: Proxy Two")
    for bad in ("Use the existing one.", "another name:", "yes"):
        with pytest.raises(A.BadAnswer):
            A.check_value("project_name_conflict", bad)


def test_conflict_use_existing_writes_the_selection(tmp_path, capsys, monkeypatch):
    """The scope the conflict answer picks goes to this computer's
    selection file, so the later commands take ``--project <project_key>``."""
    from neptune_memory.backfill import selection
    monkeypatch.setenv("HOME", str(tmp_path))
    code, _store, _ = _conflict(tmp_path)
    capsys.readouterr()
    assert code == cli.OK
    assert selection.read("proxy-b", environ={}) == SCOPE.rsplit("/", 1)[-1]
    code, _store, _ = _conflict(tmp_path, doc=dict(CONFLICT_DOC, answer="another name: P2"))
    assert code == cli.NEEDS_PERSON


# ── The project-name answer picks a new or resumed scope ───────────────────

NAME_DOC = {"question": "What is this project called?", "answer": "Proxy",
            "human_statement": "It is called Proxy.", "project_key": "proxy-b"}


def _name(tmp_path, monkeypatch, *, doc=None, pick=None, store=None):
    monkeypatch.setenv("HOME", str(tmp_path))
    f = tmp_path / "name.json"
    f.write_text(json.dumps(NAME_DOC if doc is None else doc))
    seen = []

    def _pick(key, name):
        seen.append((key, name))
        return pick if pick is not None else (SCOPE, None)
    store = store if store is not None else Store()
    code = A.handler(_ctx(["--question", "project_name", "--answer-file", str(f)], scope=None),
                     tools=store, session=lambda: "s", adopt=_pick)
    return code, store, seen


def test_name_answer_records_in_the_picked_scope_and_prints_nothing(tmp_path, capsys,
                                                                     monkeypatch):
    """The new-project path made the scope with ``ScopeCreate``, whose reply
    the agent read; a command now makes it (``preflight_v2.name_scope``) and
    prints no id."""
    from neptune_memory.backfill import selection
    code, store, seen = _name(tmp_path, monkeypatch)
    assert code == cli.OK and seen == [("proxy-b", "Proxy")]
    assert capsys.readouterr().out == ""
    (kw,) = store.records
    assert kw["scope_id"] == SCOPE and kw["answer"] == "Proxy"
    assert kw["question"].startswith("[answer project_name] ")
    assert selection.read("proxy-b", environ={}) == SCOPE.rsplit("/", 1)[-1]


def test_a_nested_new_name_exits_2_and_selects_nothing(tmp_path, capsys, monkeypatch):
    """The name step's refusal of a scope ``ScopeCreate``
    adopted inside (or above) another backfill project is exit 2 with the
    line, so the bootstrap stops (an exit its step does not list) instead of
    running preflight again, which would say ``new`` again; nothing is
    selected or recorded."""
    from neptune_memory.backfill import preflight_v2 as PV
    from neptune_memory.backfill import selection
    line = "This project is inside the backfill project \"Team\", ..."

    def _refuse(key, name):
        raise PV.NestedRefused(line)
    monkeypatch.setenv("HOME", str(tmp_path))
    f = tmp_path / "name.json"
    f.write_text(json.dumps(NAME_DOC))
    store = Store()
    code = A.handler(_ctx(["--question", "project_name", "--answer-file", str(f)], scope=None),
                     tools=store, session=lambda: "s", adopt=_refuse)
    assert code == cli.REFUSED and store.records == []
    assert capsys.readouterr().out.splitlines() == [line]
    assert selection.read("proxy-b", environ={}) is None


def test_name_answer_with_a_conflict_says_why_and_selects_nothing(tmp_path, capsys,
                                                                   monkeypatch):
    from neptune_memory.backfill import preflight_v2 as PV
    from neptune_memory.backfill import selection
    code, store, _ = _name(tmp_path, monkeypatch, pick=(None, PV.CHOOSE))
    assert code == cli.NEEDS_PERSON and store.records == []
    assert capsys.readouterr().out.splitlines() == [PV.CHOOSE]
    assert selection.read("proxy-b", environ={}) is None


@pytest.mark.parametrize("doc,line", [
    ({k: v for k, v in NAME_DOC.items() if k != "project_key"}, A.BAD_INPUT),
    (dict(NAME_DOC, human_statement="Proxy."), A.SHORT_WORDS),
    (dict(NAME_DOC, answer="two\nlines"), A.REASK),
])
def test_name_answer_bad_files(doc, line, tmp_path, capsys, monkeypatch):
    code, store, seen = _name(tmp_path, monkeypatch, doc=doc)
    assert store.records == [] and seen == []
    assert capsys.readouterr().out.splitlines() == [line]


def test_scopeless_predicate_takes_the_name_answer_only_with_a_file():
    assert A.handler.scopeless(["--question", "project_name", "--answer-file", "x"])
    assert not A.handler.scopeless(["--question", "project_name"])
    assert not A.handler.scopeless(["--question", "project_name", "--answer-file", "x",
                                    "--supersede"])
    assert not A.handler.scopeless(["--question", "purpose", "--answer-file", "x"])


def test_choice_that_cannot_select_records_nothing(tmp_path, capsys, monkeypatch):
    """A selection file that cannot be written (a planted
    symlink) is one plain line and exit 1, and no answer is recorded without
    the selection the later --project commands read."""
    from neptune_memory.backfill import selection
    monkeypatch.setenv("HOME", str(tmp_path))
    p = selection.path("proxy-b", environ={})  # the environ the verbs below run with
    p.parent.mkdir(parents=True)
    p.symlink_to(tmp_path / "elsewhere.json")
    code, store, _ = _conflict(tmp_path)
    assert code == cli.ERROR and store.records == []
    assert capsys.readouterr().out.splitlines() == [A.NOT_SAVED]
    code, store, _ = _name(tmp_path, monkeypatch)
    assert code == cli.ERROR and store.records == []
    assert capsys.readouterr().out.splitlines() == [A.NOT_SAVED]


def test_name_answer_whose_scope_cannot_be_made_says_so(tmp_path, capsys, monkeypatch):
    """``ensure_scope`` raising (ScopeCreate refused) is
    one plain line and exit 1; nothing is recorded or selected."""
    from neptune_memory.backfill import selection
    monkeypatch.setenv("HOME", str(tmp_path))
    f = tmp_path / "name.json"
    f.write_text(json.dumps(NAME_DOC))

    def _pick(key, name):
        raise RuntimeError("the project scope was not made")
    store = Store()
    code = A.handler(_ctx(["--question", "project_name", "--answer-file", str(f)], scope=None),
                     tools=store, session=lambda: "s", adopt=_pick)
    assert code == cli.ERROR and store.records == []
    assert capsys.readouterr().out.splitlines() == [A.NOT_SAVED]
    assert selection.read("proxy-b", environ={}) is None


# ── A sources answer names no connection ───────────────────────────────────

def _sources_file(tmp_path, *srcs):
    f = tmp_path / "sources.json"
    f.write_text(json.dumps({"answer": json.dumps(list(srcs)), "human_statement": WORDS}))
    return f


def test_sources_naming_a_connection_is_asked_again(tmp_path, monkeypatch, capsys):
    """A code or github source is read through no connection, so a sources
    answer that names one is asked again (exit 3) and nothing is recorded."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("NM_MCP_CONFIG", raising=False)
    store = Store()
    f = _sources_file(tmp_path, CODE, dict(GH, connection="gh-mcp"))
    code = A.handler(_ctx(["--question", "sources", "--answer-file", str(f)]), tools=store,
                     session=lambda: "s")
    out = capsys.readouterr().out.strip()
    assert code == cli.NEEDS_PERSON and store.records == []
    assert out == A.REASK and "gh-mcp" not in out


def test_sources_need_no_connection_config(tmp_path, monkeypatch, capsys):
    """With no connection config on this computer at all, code and github
    sources are recorded."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("NM_MCP_CONFIG", raising=False)
    store = Store()
    f = _sources_file(tmp_path, CODE, GLIDE, GH)
    code = A.handler(_ctx(["--question", "sources", "--answer-file", str(f)]), tools=store,
                     session=lambda: "s")
    assert code == cli.OK and len(store.records) == 1
    assert capsys.readouterr().out.strip() == A.RECORDED


# ── Sources named in the documents answer ───────────────────────────────────
#
# An owner who pastes the repositories in the documents answer is not asked
# for the sources again; the reader questions are asked in one line.

LINKS = ("code github.com/example/cache-proxy; github github.com/example/cache-proxy, "
         "code github.com/example/glide")


def _links_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("NM_MCP_CONFIG", raising=False)


def _no_connection(name):
    raise AssertionError(f"a code or github source looked up the connection {name!r}")


def _record(tmp_path, qid, answer, store, words=WORDS):
    f = tmp_path / f"{qid.replace(':', '_')}.json"
    f.write_text(json.dumps({"answer": answer, "human_statement": words}))
    return A.handler(_ctx(["--question", qid, "--answer-file", str(f)]), tools=store,
                     session=lambda: "s")


def test_register_lines_parse_into_sources():
    I = _I()
    got = I.sources_from_links(LINKS, has_connection=_no_connection)
    assert [(s["adapter"], s["root_id"], s.get("connection")) for s in got] == [
        ("code", "github.com/example/cache-proxy", None),
        ("github", "github.com/example/cache-proxy", None),
        ("code", "github.com/example/glide", None)]
    assert I.parse_sources(json.dumps(got)) == got
    for words in ("https://w.example/design", "none", "code", "code example/cache-proxy",
                  "code github.com/example/cache-proxy and more",
                  "code github.com/a/b; code github.com/a/b", "slack C0123ABCD"):
        assert I.sources_from_links(words, has_connection=_no_connection) is None, words


def test_documents_answer_with_register_lines_records_sources(tmp_path, monkeypatch, capsys):
    """One answer, two records: the documents and the sources taken from
    them, in the owner's own words; the sources question is not asked."""
    _links_home(tmp_path, monkeypatch)
    store = Store()
    assert _record(tmp_path, "design_links", LINKS, store) == cli.OK
    assert [r["question"].split("]")[0] for r in store.records] == \
        ["[answer design_links", "[answer sources"]
    assert all(r["human_statement"] == WORDS for r in store.records)
    srcs = _I().parse_sources(store.records[1]["answer"])
    assert [s["adapter"] for s in srcs] == ["code", "github", "code"]
    assert capsys.readouterr().out.strip() == A.RECORDED


def test_documents_answer_without_register_lines_records_only_itself(tmp_path, monkeypatch):
    _links_home(tmp_path, monkeypatch)
    store = Store()
    assert _record(tmp_path, "design_links", "https://w.example/design", store) == cli.OK
    assert len(store.records) == 1
    # A root that is not github.com/<owner>/<repo>: sources is asked.
    store = Store()
    assert _record(tmp_path, "design_links", "code example/cache-proxy", store) == cli.OK
    assert len(store.records) == 1
    # A sources answer already recorded is not recorded again.
    store = Store({"sources": json.dumps([CODE])})
    assert _record(tmp_path, "design_links", LINKS, store) == cli.OK
    assert len(store.records) == 1


def _parsed_answers():
    I = _I()
    srcs = I.sources_from_links(LINKS, has_connection=_no_connection)
    return {"project_name": "Cache Proxy TLS", "purpose": "TLS batching in the proxy.",
            "design_links": LINKS, "people": "alice", "sources": json.dumps(srcs)}, srcs


def test_one_readers_line_names_every_source(capsys):
    I = _I()
    got, srcs = _parsed_answers()
    code, out = _open(Store(got), "--set", "bootstrap", capsys=capsys)
    lines = out.splitlines()
    assert code == cli.NEEDS_PERSON and [l.split(":", 1)[0] for l in lines][0] == "readers"
    assert not any(l.startswith(("reader_", "sources:")) for l in lines)
    warn = I.template("readers")["reason_github"]
    assert lines[0] == (
        "readers: Read these sources: the github.com/example/cache-proxy and "
        "github.com/example/glide repos the standard NeptuneMemory way; the "
        "github.com/example/cache-proxy pull requests and issues with this computer's GitHub "
        "sign-in? It only reads; nothing there changes. " + warn +
        " Default: yes. Press enter to accept.")
    assert owner_text_ok(lines[0]) and I.DENY.search(lines[0]) is None


def test_readers_line_gives_the_public_text_warning_for_a_github_source(capsys):
    """With reader_code and reader_github both open the
    interview asks one ``readers`` line; it must still say what reader_github
    says about a public repository's text. Without a github source it does not."""
    I = _I()
    warn = I.template("readers")["reason_github"]
    assert warn in I.template("reader_github")["reason"]
    got = _bootstrap_answers(sources=(CODE, GH))
    for qid in ("reader_code", "reader_github"):
        del got[qid]
    code, out = _open(Store(got), "--set", "bootstrap", capsys=capsys)
    lines = out.splitlines()
    assert code == cli.NEEDS_PERSON and [l.split(":", 1)[0] for l in lines] == ["readers"]
    line = lines[0][len("readers: "):]
    assert line == ("Read these sources: the cache-proxy repo the standard NeptuneMemory "
                    "way; the kv PRs pull requests and issues with this computer's GitHub "
                    "sign-in? It only reads; nothing there changes. " + warn +
                    " Default: yes. Press enter to accept.")
    assert owner_text_ok(line) and I.DENY.search(line) is None
    assert I.categorise(line) == "reader-confirmation"
    plain = I.render("readers", _bootstrap_answers(sources=(CODE, GLIDE)))
    assert warn not in plain and I.categorise(plain) == "reader-confirmation"


def test_readers_answer_records_each_family(tmp_path, capsys):
    got, _srcs = _parsed_answers()
    store = Store(got)
    assert _record(tmp_path, "readers", "yes", store) == cli.OK
    assert sorted(r["question"].split("]")[0] for r in store.records) == \
        ["[answer reader_code", "[answer reader_github"]
    assert {r["answer"] for r in store.records} == {"yes"}
    assert _record(tmp_path, "readers", "maybe", Store(got)) == cli.NEEDS_PERSON


def test_each_linked_source_gets_its_own_horizon():
    I = _I()
    _got, srcs = _parsed_answers()
    ids = I.bootstrap_ids(srcs)
    assert [q for q in ids if q.startswith("horizon:")] == [I.horizon_id(s) for s in srcs]
    assert len(set(ids)) == len(ids)
    assert ids == ["project_name", "purpose", "design_links", "people", "sources",
                   "reader_code", "reader_github", *[I.horizon_id(s) for s in srcs], "priority",
                   "standing_instructions"]


#: The reason and default each bootstrap and consent question says.
SAID = {
    "project_name": ("It names the project in its memory and its reports.", None),
    "purpose": ("It is kept as the project's goal.", None),
    "design_links": ("These are read before the other sources.", "none"),
    "people": ("They are recorded as the project's owners.", None),
    "sources": ("Only what you list here is read.", None),
    "priority": ("Later sources can cite decisions from earlier ones, so the design doc "
                 "usually goes first.", "docs, then pull requests by date"),
    "standing_instructions": ("It is kept as a standing note for the project.", "none"),
}


@pytest.mark.parametrize("qid", sorted(SAID))
def test_every_question_says_why_and_its_default(qid):
    I = _I()
    reason, default = SAID[qid]
    e = I.template(qid)
    text = I.render(qid, _bootstrap_answers())
    tail = f" {reason}" + (f" Default: {default}. Press enter to accept." if default else "")
    assert text == " ".join(e["text"].split()) + tail
    assert owner_text_ok(text) and I.DENY.search(text) is None
    assert I.categorise(text) == e["category"]


def test_order_question_is_the_owner_example():
    text = _I().render("priority", _bootstrap_answers())
    assert text == ("In what order should I read these sources? Later sources can cite decisions "
                    "from earlier ones, so the design doc usually goes first. Default: docs, "
                    "then pull requests by date. Press enter to accept.")


def test_reader_and_horizon_questions_are_short():
    I = _I()
    got = _bootstrap_answers()
    assert I.render("reader_code", got) == (
        "Read the cache-proxy and glide repos the standard NeptuneMemory way? It only reads; "
        "nothing there changes. Default: yes. Press enter to accept.")
    assert I.render(I.horizon_id(GH), got) == (
        "How far back should I read kv PRs: from the beginning, the past N months, or from "
        "today? Older items take longer to read. Default: the past 6 months. Press enter to "
        "accept.")
    start = I.render("start", got)
    assert start.endswith(" Nothing is read until you say yes.") and "Default" not in start


@pytest.mark.parametrize("qid,want", [("priority", "docs, then pull requests by date"),
                                      ("reader_code", "yes"), ("design_links", "none"),
                                      ("horizon:code-0123456789", "months:6")])
def test_default_reply_records_the_default(tmp_path, qid, want):
    store = Store()
    assert _record(tmp_path, qid, "default", store) == cli.OK
    (rec,) = store.records
    assert rec["answer"] == want


def test_no_default_for_start_or_names(tmp_path, capsys):
    """'default' is no answer to a question without one: start is asked
    again, a name keeps the owner's word."""
    assert _record(tmp_path, "start", "default", Store()) == cli.NEEDS_PERSON
    store = Store()
    assert _record(tmp_path, "people", "default", store) == cli.OK
    assert store.records[0]["answer"] == "default"
