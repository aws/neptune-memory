# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 status: the fast lines first, the coverage check only when it
can change the verdict, and the batched check.

``status`` read every item's claim chain, about 19,400 sequential graph reads
and 9,700 S3 reads on valkey-github, before it printed a line, and timed out
at 900 s. Now it prints the run, each source's task line and its fix
command, and the items read, then checks coverage only for a source whose
work task finished in a run not yet settled (``--coverage`` forces it), and
that check shares its reads across units.
"""
from __future__ import annotations

import io
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from neptune_memory.backfill import cli  # noqa: E402
from neptune_memory.backfill import core  # noqa: E402
from neptune_memory.backfill import coverage as CV  # noqa: E402
from neptune_memory.backfill import records as RC  # noqa: E402
from neptune_memory.backfill import registry as R  # noqa: E402
from neptune_memory.backfill import status as ST  # noqa: E402
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402

MIN_COLLECTED = 34

SCOPE = "https://g.example/scope/S-0000abcdef12"
#: Started a day ago, never a fixed date: the run budget (ST.RUN_BUDGET_S, 7
#: days) turned every unsettled-run test into "paused, too long" once a fixed
#: start fell a week behind the clock (2026-12-01).
_STARTED = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=1)
RUN = {"key": "initial", "id": "https://g.example/scope/S-run000000000",
       "started": _STARTED.strftime("%Y-%m-%dT%H:%M:%SZ"), "settled": False}
_V = "http://aws.amazon.com/neptune/memory/vocab#status-"
CMD = ("neptune-memory-fetch-v2 code --root {root} --watermark-kind git-sha "
       "--remote https://github.com/example/{root}.git")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:8182")
    return tmp_path


def _reg(*roots):
    import hashlib
    rows = []
    for root in roots:
        cmd = CMD.format(root=root)
        rows.append({"id": f"https://g.example/entity/X-{root}", "source_key": f"code:{root}",
                     "adapter": "code", "root_id": root, "enabled": True, "watermark": None,
                     "watermark_kind": "git-sha", "checked_at": None, "fetch": "builtin",
                     "fetch_command": cmd,
                     "fetch_command_sha256": hashlib.sha256(cmd.encode()).hexdigest(),
                     "description": "x\nnm-reg v2 | contract=2 | disabled=none"})
    return R.classify(rows)


def _work(key, status, outcome="", **over):
    row = {"id": f"https://g.example/task/T-{abs(hash((key, 'w'))) % 16**12:012x}",
           "title": f"backfill-v2 work: {key}", "status": _V + status, "outcome": outcome,
           "gen": 1, "modified": "2026-11-25T18:53:12Z"}
    row.update(over)
    return row


def _gate(key, status="backlog"):
    return {"id": f"https://g.example/task/T-{abs(hash((key, 'g'))) % 16**12:012x}",
            "title": f"backfill-v2 gate: {key}", "status": _V + status, "outcome": "",
            "gen": 1, "modified": "2026-11-24T10:09:19Z"}


def _full_ev(n=3, covered=3):
    units = [core.ManifestEntry(f"code:pkg:{i:040x}", f"{i:040x}") for i in range(1, n + 1)]
    m = core.Manifest("code:pkg", "git-sha", tuple(units))
    return ST.SourceEvidence(manifest=m, covered=frozenset(u.key for u in units[:covered]),
                             watermark=units[covered - 1].cursor if covered else None,
                             fetched=covered)


class FastDeps(ST.Deps):
    """Hermetic: every read the verb makes is a method here; ``evidence`` (the
    coverage check) records that it was called and what ``out`` held then."""

    def __init__(self, reg, rows, *, run=RUN, full=None, fast=None, body=None, out=None):
        self._reg, self._rows, self._run = reg, rows, run
        self._full = full or {}
        self._fast = fast or {}
        self._body = body
        self._out = out
        self.checked = []
        self.progress_calls = []

    def read_registry(self, scope):
        return self._reg

    def run(self, scope):
        return self._run

    def _run_tasks(self, run):
        return self._rows

    def evidence(self, scope, reg, **kw):
        self.checked.append({"kw": kw, "out_then": self._out.getvalue() if self._out else ""})
        return dict(self._full)

    def progress(self, scope, reg, run, *, live=None, count=frozenset()):
        self.progress_calls.append(set(count))
        return dict(self._fast)

    def recorded(self, scope):
        return self._body

    def notify(self, scope, kind, **kw):
        return True

    def worker_signin(self):
        return None

    def worker_too_old(self, run):
        return []

    def nested_project(self, scope):
        return None

    def revoked_counts(self, scope, reg, run, keys):
        return {}

    def requeue(self, scope, run):
        return {}


#: Run numbers as settle records them beside a verdict.
NUMS = {"fetched": 3, "construer_calls": 2, "tokens": 900, "retried": 0, "low_yield": 0,
        "counters": {}}


def _run_status(deps, *extra):
    out = io.StringIO()
    deps._out = out
    ctx = cli.Context(verb="status", args=None, scope_iri=SCOPE, environ={},
                      extra=list(extra), out=out)
    code = ST.handler(ctx, deps=deps)
    return code, out.getvalue().strip().splitlines()


# ── when the check runs (pure) ─────────────────────────────────────────────

def test_coverage_plan_checks_only_a_finished_work_task_of_an_unsettled_run():
    reg = _reg("run", "queue", "stop", "fail", "done", "none")
    rows = [_work("code:run", "active"), _work("code:queue", "backlog"),
            _work("code:stop", "blocked", "[config] x"), _work("code:fail", "failed", "y"),
            _work("code:done", "done", "read 3 of 3 items"), _gate("code:done")]
    check, skipped = ST.coverage_plan(reg, RUN, rows)
    # A source the run has no work task for is checked, as before.
    assert check == {"code:done", "code:none"}
    assert skipped == {"code:run": "running", "code:queue": "running",
                       "code:stop": "paused", "code:fail": "paused"}
    assert ST.coverage_plan(reg, RUN, rows, forced=True) == (
        {"code:run", "code:queue", "code:stop", "code:fail", "code:done", "code:none"}, {})
    settled = dict(RUN, settled=True)
    assert ST.coverage_plan(reg, settled, rows)[0] == set()
    assert set(ST.coverage_plan(reg, settled, rows)[1].values()) == {"settled"}
    # No run, or a task read that failed: the check decides, as before.
    assert ST.coverage_plan(reg, None, rows)[0] == check | set(skipped)
    assert ST.coverage_plan(reg, RUN, None)[0] == check | set(skipped)


def test_not_checked_line_names_why_and_the_command():
    for why in ("running", "paused", "settled"):
        line = ST.not_checked_line({"code:pkg": why}, "proj")
        assert owner_text_ok(line) and ST.NOT_CHECKED_WHY[why] in line, line
        assert line.endswith("status --project proj --coverage."), line
    both = ST.not_checked_line({"code:a": "paused", "code:b": "running"}, "proj")
    assert "a reading step is still running and a reading step is paused" in both
    assert ST.not_checked_line({}, "proj") is None


def test_unchecked_source_is_never_done():
    rep = ST.evaluate(_reg("pkg"), {"code:pkg": ST.SourceEvidence(
        checked=False, enumerated=3, exhausted=True, read=3)})
    (row,) = rep.sources
    assert (row["state"], row["verdict"], row["checked"]) == ("reading", "incomplete", False)
    assert rep.lines == ["code:pkg: 3 of 3 items read (not yet checked)."]
    assert rep.verdict == "incomplete" and all(owner_text_ok(x) for x in rep.lines)
    listing = ST.evaluate(_reg("pkg"), {"code:pkg": ST.SourceEvidence(
        checked=False, enumerated=0, exhausted=False)})
    assert listing.lines == ["code:pkg: the list of items is not finished yet."]
    none = ST.evaluate(_reg("pkg"), {"code:pkg": ST.SourceEvidence(checked=False)})
    assert none.lines == ["code:pkg: not started yet."]


def test_a_settled_run_reads_the_recorded_verdict():
    body = {"sources": {"code:pkg": "done", "code:two": "incomplete"},
            "counts": {"code:pkg": [3, 3], "code:two": [1, 5]},
            "numbers": {"code:pkg": NUMS, "code:two": dict(NUMS, fetched=1)}}
    ev = {k: ST.from_record(body, k) for k in ("code:pkg", "code:two")}
    rep = ST.evaluate(_reg("pkg", "two"), ev)
    assert rep.lines == ["code:pkg: done, 3 items read.",
                         "code:two: 1 of 5 items read when the run ended."]
    assert [r["verdict"] for r in rep.sources] == ["done", "incomplete"]
    # settle drops done sources from a long body (done_omitted): a source the
    # body does not name may be done or may be one registered after that
    # settle, so it is checked, never read as done.
    assert ST.from_record({"sources": {}, "done_omitted": 1}, "code:pkg") is None
    assert ST.from_record({"sources": {}}, "code:pkg") is None
    # The counts dropped with done_omitted: an explicit done says no count.
    rec = ST.from_record({"sources": {"code:pkg": "done"}, "done_omitted": 3,
                          "numbers": {"code:pkg": NUMS}}, "code:pkg")
    assert ST.evaluate(_reg("pkg"), {"code:pkg": rec}).lines == ["code:pkg: done."]
    # A verdict settle does not show (a source off at settle): checked.
    assert ST.from_record({"sources": {"code:pkg": "off"}, "counts": {"code:pkg": [0, 0]}},
                          "code:pkg") is None


def test_a_record_without_run_numbers_is_checked_never_read_as_zero():
    """A record written before settle kept the run numbers
    (or one whose numbers were dropped for size, or are not counts) cannot
    say what the run fetched or what its model calls cost: the check decides,
    so status never reports a number it has not read as 0."""
    body = {"sources": {"code:pkg": "done"}, "counts": {"code:pkg": [3, 3]}}
    assert ST.from_record(body, "code:pkg") is None
    for bad in ({}, dict(NUMS, tokens=None), dict(NUMS, fetched=-1), dict(NUMS, fetched=True),
                {k: v for k, v in NUMS.items() if k != "counters"},
                dict(NUMS, counters={"malformed": "2"})):
        assert ST.from_record(dict(body, numbers={"code:pkg": bad}), "code:pkg") is None, bad
    assert ST.from_record(dict(body, numbers=["x"]), "code:pkg") is None
    # Counters a newer writer adds are ignored, not a reason to check.
    rec = ST.from_record(dict(body, numbers={"code:pkg": dict(
        NUMS, counters={"malformed": 1, "from_a_newer_writer": 4})}), "code:pkg")
    assert (rec.fetched, rec.construer_calls, rec.tokens, rec.counters) == \
        (3, 2, 900, {"malformed": 1})


def test_a_settled_run_reports_the_run_numbers_settle_recorded(home, capsys, monkeypatch):
    """The real settle writes the record from the
    full check, then status of the settled run reads it with no coverage read,
    and ``--json`` reports the run's own fetched, model calls, tokens, low-yield
    retries and counters, as the full check does."""
    from neptune_memory.backfill import settle as SE
    for name in ("read_evidence", "source_evidence", "chain_complete",
                 "chain_complete_batch", "newest_passes"):
        monkeypatch.setattr(CV, name, lambda *a, **k: pytest.fail("coverage read"))
    full = {"code:pkg": _full_ev(n=12, covered=12), "code:two": _full_ev(n=5, covered=2)}
    full["code:pkg"].watermark_origin = "gate"
    for ev, (calls, tokens, retried, empty) in zip(full.values(), ((4, 9100, 2, 1),
                                                                    (1, 333, 0, 0))):
        ev.construer_calls, ev.tokens, ev.retried, ev.low_yield = calls, tokens, retried, empty
    full["code:two"].counters = {"uncovered": 3, "unembedded": 1}
    reg = _reg("pkg", "two")
    checked = ST.evaluate(reg, full)
    want = {r["source_key"]: r for r in checked.sources}

    class Record:
        rec = None

        def read_registry(self, scope):
            return reg

        def evidence(self, scope, r):
            return dict(full)

        def read(self, cypher, params):
            if cypher != SE.RECORD or self.rec is None:
                return []
            return [{"id": params["rid"], "vid": f"{params['rid']}/v/1", "seq": 1,
                     "src": "s3://b/x"}]

        def resolve(self, node_id):
            return "https://g.example/" + node_id

        def load_body(self, src):
            return dict(self.rec)

        def create(self, doc):
            return {"id": doc["@id"]}

        def update(self, rid, *, body, summary, tags, expected):
            self.rec = json.loads(body)
            return {"id": rid, "current_version": expected + 1}

        def tag_iri(self, label):
            return "https://g.example/concept/CT-" + label

        def notify(self, scope, kind, **kw):
            return True

        def now(self):
            return "2026-11-25T10:00:00Z"

    store = Record()
    SE.settle(SCOPE, run_scope=RUN["id"], run_key="initial", deps=store)
    d = FastDeps(reg, [_work(k, "done") for k in full] + [_gate(k, "done") for k in full],
                 run=dict(RUN, settled=True), body=store.rec)
    code, lines = _run_status(d, "--json")
    assert d.checked == []
    rows = {r["source_key"]: r for r in json.loads(lines[0])["sources"]}
    for key, row in rows.items():
        assert row["checked"] is False and row["verdict"] == want[key]["verdict"], row
        got = {f: row.get(f) for f in ("fetched", "construer_calls", "tokens", "counters",
                                       "low_yield", "covered", "enumerated")}
        assert got == {f: want[key].get(f) for f in got}, (key, got)
    assert rows["code:pkg"]["fetched"] == 12 and rows["code:pkg"]["construer_calls"] == 4
    assert rows["code:pkg"]["low_yield"] == {"retried": 2, "empty": 1}
    assert rows["code:two"]["counters"]["unembedded"] == 1
    # A record settle wrote before it kept the numbers: that source is
    # checked again (correct, slower), never shown with 0s.
    old = dict(store.rec, numbers={k: v for k, v in store.rec["numbers"].items()
                                   if k != "code:two"})
    d = FastDeps(reg, [_work(k, "done") for k in full], run=dict(RUN, settled=True), body=old,
                 full={"code:two": full["code:two"]})
    code, lines = _run_status(d, "--json")
    assert len(d.checked) == 1 and d.checked[0]["kw"]["keys"] == {"code:two"}
    rows = {r["source_key"]: r for r in json.loads(lines[0])["sources"]}
    assert "checked" not in rows["code:two"] and rows["code:two"]["tokens"] == 333
    assert rows["code:pkg"]["checked"] is False and rows["code:pkg"]["tokens"] == 9100


def test_the_record_must_describe_this_run_and_this_registration():
    """The record is the newest run's only when it names that run,
    and only for a registration that has not moved since it was written."""
    body = {"sources": {"code:pkg": "done"}, "counts": {"code:pkg": [3, 3]},
            "numbers": {"code:pkg": NUMS}, "run": RUN["id"], "updated": "2026-11-25T10:00:00Z"}
    assert ST.from_record(body, "code:pkg", run=RUN).recorded == "done"
    # The same run named by its short id still matches.
    short = dict(body, run="scope/S-run000000000")
    assert ST.from_record(short, "code:pkg", run=RUN).recorded == "done"
    # Another run's record (a revoked run is settled before it is reported),
    # or a record that names no run: checked.
    other = dict(body, run="https://g.example/scope/S-older0000000")
    assert ST.from_record(other, "code:pkg", run=RUN) is None
    assert ST.from_record({k: v for k, v in body.items() if k != "run"}, "code:pkg",
                          run=RUN) is None
    # The watermark moved after the record was written: checked.
    reg = {"source_key": "code:pkg", "checked_at": "2026-11-25T11:00:00Z"}
    assert ST.from_record(body, "code:pkg", run=RUN, registered=reg) is None
    reg["checked_at"] = "2026-11-25T09:59:00Z"
    assert ST.from_record(body, "code:pkg", run=RUN, registered=reg).recorded == "done"
    # The gate's own move in the second settle wrote (milliseconds against
    # seconds) is not a later move.
    reg["checked_at"] = "2026-11-25T10:00:00.734Z"
    assert ST.from_record(body, "code:pkg", run=RUN, registered=reg).recorded == "done"
    reg["checked_at"] = "2026-11-25T10:00:01.000Z"
    assert ST.from_record(body, "code:pkg", run=RUN, registered=reg) is None
    # A moved registration and a body with no time to compare: checked.
    no_time = {k: v for k, v in body.items() if k != "updated"}
    assert ST.from_record(no_time, "code:pkg", run=RUN, registered=reg) is None
    assert ST.from_record(no_time, "code:pkg", run=RUN,
                          registered={"checked_at": None}).recorded == "done"


def test_a_source_the_record_never_saw_is_checked_not_done(home, capsys):
    """A settled run whose record dropped its done
    sources (done_omitted) and a source the record does not name: the check
    decides, so status never says done without a check."""
    body = {"sources": {}, "done_omitted": 30, "run": RUN["id"],
            "updated": "2026-11-25T10:00:00Z"}
    d = FastDeps(_reg("newsrc"), [], run=dict(RUN, settled=True), body=body,
                 full={"code:newsrc": ST.SourceEvidence()})
    code, lines = _run_status(d)
    assert len(d.checked) == 1 and d.checked[0]["kw"]["keys"] == {"code:newsrc"}
    assert code == cli.NEEDS_PERSON and "code:newsrc: not started yet." in lines
    assert not any("done" in x for x in lines[1:])
    # The record of another run is not this run's verdict either.
    body = {"sources": {"code:pkg": "done"}, "counts": {"code:pkg": [3, 3]},
            "numbers": {"code:pkg": NUMS}, "run": "https://g.example/scope/S-older0000000"}
    d = FastDeps(_reg("pkg"), [_work("code:pkg", "done")], run=dict(RUN, settled=True),
                 body=body, full={"code:pkg": _full_ev(covered=1)})
    code, lines = _run_status(d)
    assert len(d.checked) == 1 and code == cli.NEEDS_PERSON
    assert lines[1].startswith("code:pkg: 1 of 3 items read")


def test_heartbeat_count():
    assert ST.hb_count("[running] host=h v=2 41/9666 t0=2026-11-26T08:00:00Z") \
        == (False, 41, 9666)
    assert ST.hb_count("[running] host=h v=2 list 3/7 t0=x") == (True, 3, 7)
    assert ST.hb_count("[config] 1 of 11245 items need a person") is None


# ── the verb: no coverage read while the task decides ──────────────────────

@pytest.mark.parametrize("status,outcome,why", [
    ("blocked", "[config] 1 of 11245 items need a person before they can be saved", "paused"),
    ("failed", "worker_crashed", "paused"),
    ("active", "[running] host=h v=2.52.9 41/9666 t0=2026-11-26T08:00:00Z", "running"),
    ("backlog", "", "running")])
def test_a_blocked_or_running_run_makes_no_coverage_read(home, capsys, monkeypatch, status,
                                                         outcome, why):
    """No ``coverage.*`` read at all (the slow part). The assertion that
    matters is ``d.checked == []``: ``FastDeps.evidence`` is a stub, so the
    patches below fire only if a later change reaches the coverage functions
    some other way than ``Deps.evidence``."""
    for name in ("read_evidence", "source_evidence", "chain_complete",
                 "chain_complete_batch", "newest_passes"):
        monkeypatch.setattr(CV, name, lambda *a, **k: pytest.fail("coverage read"))
    fast = {"code:pkg": ST.SourceEvidence(checked=False, enumerated=9666, exhausted=True,
                                          read=41)}
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # An active task's heartbeat is fresh, so its attempt is live.
    work = _work("code:pkg", status, outcome, **({"modified": now} if status == "active" else {}))
    d = FastDeps(_reg("pkg"), [work, _gate("code:pkg")], fast=fast)
    code, lines = _run_status(d)
    assert code == cli.NEEDS_PERSON and d.checked == []
    assert lines[0].startswith(f"Run initial started {_STARTED:%Y-%m-%d %H:%M} UTC")
    assert lines[-1] == ST.not_checked_line({"code:pkg": why}, "<project_key>")
    err = capsys.readouterr().err
    assert "[bf2-status] task " in err and f"work code:pkg: {status}" in err
    assert f"coverage not checked: code:pkg ({why})" in err
    if why == "running":
        assert "code:pkg: 41 of 9666 items read (not yet checked)" in lines[1]
        # Counted only when no live attempt gives the count.
        assert d.progress_calls == [set() if status == "active" else {"code:pkg"}]
    else:
        assert lines[1].startswith("code:pkg: paused, ")
        assert lines[2].startswith("  Retry it: ")
    assert all(owner_text_ok(x) for x in lines)


def test_a_settled_run_makes_no_coverage_read_and_says_so(home, capsys):
    # The record names the run it describes (one that does not is checked).
    body = {"sources": {"code:pkg": "done"}, "counts": {"code:pkg": [3, 3]},
            "numbers": {"code:pkg": NUMS}, "run": RUN["id"]}
    d = FastDeps(_reg("pkg"), [_work("code:pkg", "done"), _gate("code:pkg", "done")],
                 run=dict(RUN, settled=True), body=body)
    code, lines = _run_status(d)
    assert code == cli.OK and d.checked == []
    assert lines[1:] == ["code:pkg: done, 3 items read.",
                         ST.not_checked_line({"code:pkg": "settled"}, "<project_key>")]
    # No record of it: the check decides, as before.
    d = FastDeps(_reg("pkg"), [_work("code:pkg", "done")], run=dict(RUN, settled=True),
                 full={"code:pkg": _full_ev()})
    code, lines = _run_status(d)
    assert code == cli.OK and len(d.checked) == 1 and lines[1:] == [
        "code:pkg: done, 3 items read."]


def test_a_finished_work_task_is_checked_and_coverage_forces_it(home, capsys):
    rows = [_work("code:pkg", "done", "read 3 of 3 items"), _gate("code:pkg")]
    d = FastDeps(_reg("pkg"), rows, full={"code:pkg": _full_ev()})
    code, lines = _run_status(d)
    assert code == cli.OK and len(d.checked) == 1
    kw = d.checked[0]["kw"]
    assert kw["keys"] == {"code:pkg"} and kw["newest_run"] == RUN["id"]
    assert kw["progress"] is CV.Progress
    assert lines[1:] == ["code:pkg: done, 3 items read."]
    # --coverage checks a blocked source too.
    d = FastDeps(_reg("pkg"), [_work("code:pkg", "blocked", "[config] x")],
                 full={"code:pkg": _full_ev()})
    code, lines = _run_status(d, "--coverage")
    assert len(d.checked) == 1 and ST.NOT_CHECKED_WHY["paused"] not in "\n".join(lines)
    assert _run_status(FastDeps(_reg("pkg"), [], full={"code:pkg": _full_ev()}),
                       "--deep")[0] == cli.OK


def test_the_fast_lines_are_written_before_the_check(home, capsys):
    """Streaming: the run line and every source the check leaves alone
    are on stdout before the check starts; the checked source comes after."""
    reg = _reg("stop", "pkg")
    rows = [_work("code:stop", "blocked", "[config] fix it"), _work("code:pkg", "done")]
    d = FastDeps(reg, rows, full={"code:pkg": _full_ev()},
                 fast={"code:stop": ST.SourceEvidence(checked=False, enumerated=5,
                                                      exhausted=True, read=2),
                       "code:pkg": ST.SourceEvidence(checked=False, enumerated=3,
                                                     exhausted=True, read=3)})
    code, lines = _run_status(d)
    before = d.checked[0]["out_then"].splitlines()
    assert before[0].startswith("Run initial started")
    assert before[1].startswith("code:stop: paused, fix it")
    assert before[2].startswith("  Retry it: ")
    assert not any(x.startswith("code:pkg") for x in before)
    # Nothing printed twice; the checked source and the note follow.
    assert lines[:3] == before[:3]
    assert lines[3:] == ["code:pkg: done, 3 items read.",
                         ST.not_checked_line({"code:stop": "paused"}, "<project_key>")]
    assert code == cli.NEEDS_PERSON
    # The local status file was written from the fast reads first, then
    # from the check.
    from neptune_memory.backfill import local_status
    assert {s["source_key"]: s["verdict"] for s in local_status.read(SCOPE)["sources"]} == {
        "code:stop": "blocked", "code:pkg": "done"}


def test_json_is_one_document_naming_what_was_checked(home, capsys):
    rows = [_work("code:stop", "blocked", "[config] x"), _work("code:pkg", "done")]
    d = FastDeps(_reg("stop", "pkg"), rows, full={"code:pkg": _full_ev()})
    code, lines = _run_status(d, "--json")
    assert len(lines) == 1
    doc = json.loads(lines[0])
    assert doc["coverage"] == {"checked": ["code:pkg"], "not_checked": {"code:stop": "paused"}}
    rows = {r["source_key"]: r for r in doc["sources"]}
    assert rows["code:stop"]["checked"] is False and "checked" not in rows["code:pkg"]


def test_default_progress_reads_the_list_by_id_and_one_count(monkeypatch):
    """The real fast reads: the newest run's list by its id (no MANIFESTS
    fan-out, no S3 read) and one aggregate count; never a coverage read."""
    from neptune_memory.backfill import writer
    seen = []
    mid = "https://g.example/" + RC.manifest_id(RUN["id"], "code:pkg")

    class GS:
        def read(self, cypher, params):
            seen.append((cypher, dict(params)))
            if cypher == CV.RECORD and params["nid"] == mid:
                return [{"description": "The list.\nnm-manifest v2 | source_key=code:pkg | "
                                        "origin=code | until=0000abcdef12cdef0000abcdef12cdef01234567 | contiguous=true | exhausted=true | "
                                        "units=11245 | sha256=" + "0" * 64,
                         "source": "s3://b/m.json"}]
            if cypher == CV.READ_SINCE:
                return [{"n": 7}]
            return []

        def resolve(self, nid):
            return "https://g.example/" + nid

        def load_json(self, uri):
            pytest.fail("an S3 read")
    monkeypatch.setattr(writer, "GraphStore", GS)
    got = ST.Deps().progress(SCOPE, _reg("pkg"), RUN, count={"code:pkg"})["code:pkg"]
    assert (got.checked, got.enumerated, got.exhausted, got.read) == (False, 11245, True, 7)
    assert [c for c, _p in seen] == [CV.RECORD, CV.READ_SINCE]
    assert seen[1][1] == {"reg": "https://g.example/entity/X-pkg", "since": RUN["started"]}
    seen.clear()
    live = {"code:pkg": {"count": (False, 41, 11245)}}
    got = ST.Deps().progress(SCOPE, _reg("pkg"), RUN, live=live, count=set())["code:pkg"]
    assert got.read == 41 and [c for c, _p in seen] == [CV.RECORD]


def test_runs_are_listed_once_per_status(monkeypatch):
    """Runs.newest and the revoked-runs read shared one listing."""
    from neptune_memory import graph as G
    from neptune_memory.backfill import runs as RU
    from neptune_memory.backfill import write_shapes as WS
    seen = []

    def read(cypher, params):
        seen.append(cypher)
        if cypher == RU.RUNS:
            return [{"id": RUN["id"], "label": "run:p:initial", "created": RUN["started"]}]
        if cypher == RU.TASKS:
            return [{"id": RUN["id"], "tasks": 2, "terminal": 0, "revoked": 0, "closed": 0}]
        return []
    monkeypatch.setattr(WS, "graph_read", read)
    monkeypatch.setattr(G, "_resolve_id", lambda x: x if "://" in x else "https://g.example/" + x)
    got = {}
    monkeypatch.setattr(CV, "read_evidence", lambda scope, reg, **kw: got.update(kw) or {})
    d = ST.Deps()
    assert d.run(SCOPE)["id"] == RUN["id"]
    d.evidence(SCOPE, _reg("pkg"))
    assert seen.count(RU.RUNS) == 1 and seen.count(RU.TASKS) == 1
    assert got["skip_runs"] == frozenset()


# ── the batched check gives the one-unit answer ────────────────────────────

class _Graph:
    """PRESENT and ISSUES over a dict: node id -> torn, issue id -> row."""

    def __init__(self, nodes, issues):
        self.nodes, self.issues, self.reads = nodes, issues, []

    def read(self, cypher, params):
        self.reads.append(cypher)
        if cypher == CV.PRESENT:
            return [{"id": i, "torn": self.nodes[i]} for i in params["ids"] if i in self.nodes]
        if cypher == CV.ISSUES:
            return [dict(self.issues[i], id=i) for i in params["ids"] if i in self.issues]
        raise AssertionError(cypher[:60])


def _pos(u, k, j, *, argument=True, evidences=1):
    ev = tuple(f"evidence/EV-{u}{k}{j}{c}" for c in range(evidences))
    return RC.PositionPlan(j=j, position=f"position/P-{u}{k}{j}",
                           argument=f"argument/A-{u}{k}{j}" if argument else None,
                           evidences=ev if argument else (), text="t", claim=None, warrant=None,
                           qualifier=None, rebuttal=None, quotes=("q",) * len(ev))


def _claim(u, k, kind, positions):
    return RC.ClaimPlan(k=k, kind=kind, issue=f"issue/I-{u}{k}", question="q?",
                        answer="a" if kind == "decision" else None, positions=tuple(positions))


RESOLVED = "http://aws.amazon.com/neptune/memory/vocab#status-resolved"
OPEN = "http://aws.amazon.com/neptune/memory/vocab#status-open"
SUPERSEDED = CV.STATUS_SUPERSEDED


def _fixture():
    """Units: complete decision; torn node; Issue written elsewhere (open
    issue whose Arguments exist); elsewhere but an Argument missing; two
    live Decisions; a superseded second Decision; unresolved decision; Issue
    without status; no claims at all; open issue complete."""
    plans, nodes, issues = {}, {}, {}

    def put(u, claims, *, torn=(), missing=(), issue_rows=None):
        plans[u] = claims
        for c in claims:
            for i in c.node_ids():
                if i not in missing:
                    nodes[i] = i in torn
        for iid, row in (issue_rows or {}).items():
            issues[iid] = row

    ok = _claim("a", 1, "decision", [_pos("a", 1, 1), _pos("a", 1, 2, argument=False)])
    put("ok", [ok], issue_rows={ok.issue: {"status": RESOLVED, "decisions": [["D-1", None]]}})
    tc = _claim("b", 1, "decision", [_pos("b", 1, 1, evidences=2)])
    put("torn", [tc], torn={tc.positions[0].evidences[1], tc.issue},
        issue_rows={tc.issue: {"status": RESOLVED, "decisions": [["D-2", None]]}})
    ec = _claim("c", 1, "issue", [_pos("c", 1, 1)])
    put("elsewhere", [ec], missing={ec.issue, ec.positions[0].position})
    em = _claim("d", 1, "issue", [_pos("d", 1, 1)])
    put("elsewhere-gap", [em], missing={em.issue, em.positions[0].evidences[0]})
    dd = _claim("e", 1, "decision", [_pos("e", 1, 1)])
    put("dup", [dd], issue_rows={dd.issue: {"status": RESOLVED,
                                            "decisions": [["D-3", None], ["D-4", None]]}})
    ds = _claim("f", 1, "decision", [_pos("f", 1, 1)])
    put("dup-superseded", [ds], issue_rows={ds.issue: {
        "status": RESOLVED, "decisions": [["D-5", None], ["D-6", SUPERSEDED]]}})
    ur = _claim("g", 1, "decision", [_pos("g", 1, 1)])
    put("unresolved", [ur], issue_rows={ur.issue: {"status": OPEN, "decisions": []}})
    ns = _claim("h", 1, "issue", [_pos("h", 1, 1)])
    put("no-status", [ns], issue_rows={ns.issue: {"status": None, "decisions": []}})
    put("empty", [])
    op = _claim("i", 1, "issue", [_pos("i", 1, 1)])
    put("open", [op, _claim("i", 2, "decision", [_pos("i", 2, 1)])],
        issue_rows={op.issue: {"status": OPEN, "decisions": []},
                    "issue/I-i2": {"status": RESOLVED, "decisions": [["D-7", None]]}})
    return plans, nodes, issues


def test_batch_check_equals_the_one_unit_check():
    plans, nodes, issues = _fixture()
    one_counters, one = {}, set()
    for u, p in plans.items():
        if CV.chain_complete(_Graph(nodes, issues).read, p, one_counters):
            one.add(u)
    g = _Graph(nodes, issues)
    batch_counters = {}
    got = CV.chain_complete_batch(g.read, plans, batch_counters)
    assert got == one == {"ok", "elsewhere", "dup-superseded", "empty", "open"}
    assert batch_counters == one_counters == {"malformed": 2, "duplicate_ids": 1}
    # Shared reads: one PRESENT and one ISSUES chunk for all ten units.
    assert g.reads == [CV.PRESENT, CV.ISSUES]


def test_batch_check_reads_in_chunks_of_500(monkeypatch):
    plans = {f"u{n}": [_claim(f"u{n}-", 1, "issue", [_pos(f"u{n}-", 1, 1)])]
             for n in range(300)}
    nodes = {i: False for p in plans.values() for c in p for i in c.node_ids()}
    issues = {c.issue: {"status": OPEN, "decisions": []} for p in plans.values() for c in p}
    g = _Graph(nodes, issues)
    assert CV.chain_complete_batch(g.read, plans, {}) == set(plans)
    # 1,200 node ids and 300 Issues: three PRESENT chunks and one ISSUES.
    assert g.reads == [CV.PRESENT] * 3 + [CV.ISSUES]


def test_progress_lines_shape_and_pace():
    lines, now = [], [0.0]
    p = CV.Progress("code:pkg", write=lines.append, clock=lambda: now[0])
    p.start("PRESENT", 9666, "ids")
    now[0] = 1.0
    p.tick("PRESENT", 41)      # under 5 s since the start: no line
    now[0] = 78.0
    p.tick("PRESENT", 3200)
    now[0] = 79.0
    p.tick("PRESENT", 3300)    # under 5 s since the last line: no line
    now[0] = 236.0
    p.tick("PRESENT", 9666)    # the phase's last line is always printed
    assert lines == ["[bf2-status] code:pkg PRESENT 3200 of 9666 ids, 41 per s, ETA 2m38s",
                     "[bf2-status] code:pkg PRESENT 9666 of 9666 ids, 41 per s, ETA 0s"]
    assert CV.eta_text(3900) == "1h05m"


def test_source_evidence_reads_the_newest_runs_list_by_id():
    """With the newest run named, its list is read by id; MANIFESTS (the
    fan-out over every Resource of the registration) is not read. A run with
    no list yet still falls back to the list read."""
    import hashlib
    units = [{"key": "code:pkg:a", "cursor": "a", "unit": "https://g.example/resource/R-u1"}]
    data = json.dumps({"units": units})
    sha = hashlib.sha256(data.encode()).hexdigest()
    mid = "https://g.example/" + RC.manifest_id(RUN["id"], "code:pkg")
    seen = []

    def read(cypher, params):
        seen.append(cypher)
        if cypher == CV.RECORD and params.get("nid") == mid:
            return [{"description": "The list.\nnm-manifest v2 | source_key=code:pkg | "
                                    f"origin=code | until=0000abcdef12cdef0000abcdef12cdef01234567 | contiguous=true | exhausted=true | units=1 | "
                                    f"sha256={sha}", "source": "s3://b/m.json"}]
        return []
    reg = dict(_reg("pkg").sources[0])
    ev = CV.source_evidence(read, lambda uri: data.encode(), lambda x: "https://g.example/" + x,
                            SCOPE, reg, newest_run=RUN["id"])
    assert ev.manifest is not None and ev.manifest_iri == mid
    assert CV.MANIFESTS not in seen
    seen.clear()
    ev = CV.source_evidence(read, lambda uri: data.encode(), lambda x: "https://g.example/" + x,
                            SCOPE, reg, newest_run="https://g.example/scope/S-other0000000")
    assert ev.manifest is None and CV.MANIFESTS in seen


# ── the streamed path, a queued next run, the interim file ────────────────

def _hb_now():
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return now, ("[running] host=h v=2.52.9 41/9666 t0=2026-11-26T08:00:00Z "
                 "done=2026-11-26T08:10:00Z at=code:run:abc")


def _freeze_status_clock(monkeypatch):
    """Pin ``status``'s wall clock (``_age_s`` reads ``datetime.now`` when no
    ``now`` is passed). Its live words carry two clock-derived values: the
    stall gap (to the minute) and "s per item by the clock" (run age over
    items read, to 0.1 s, so it moves every ~4 s here). Two status calls that
    straddle a change print different lines (about 1 run in 60 in CI).
    Returns the pinned time as status writes it."""
    fixed = datetime.now(timezone.utc).replace(microsecond=0)

    class _Pinned(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed if tz is None else fixed.astimezone(tz)

    monkeypatch.setattr(ST, "datetime", _Pinned)
    return fixed.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_a_running_source_beside_a_checked_one_keeps_its_live_words(home, capsys, monkeypatch):
    """The running source is printed before the
    check, and its line carries the heartbeat's live words as it does when
    nothing is checked. Both calls run at one pinned clock, so they compare
    the words, not the moments they were printed at."""
    now = _freeze_status_clock(monkeypatch)
    hb = _hb_now()[1]
    fast = {"code:run": ST.SourceEvidence(checked=False, enumerated=9666, exhausted=True,
                                          read=41),
            "code:pkg": ST.SourceEvidence(checked=False, enumerated=3, exhausted=True, read=3)}
    alone = FastDeps(_reg("run"), [_work("code:run", "active", hb, modified=now)],
                     fast={"code:run": fast["code:run"]})
    _code, lines = _run_status(alone)
    (want,) = [x for x in lines if x.startswith("code:run")]
    assert "stalled" in want or "by the clock" in want, want
    d = FastDeps(_reg("run", "pkg"), [_work("code:run", "active", hb, modified=now),
                                      _work("code:pkg", "done")],
                 fast=fast, full={"code:pkg": _full_ev()})
    _code, lines = _run_status(d)
    assert len(d.checked) == 1
    (mixed,) = [x for x in lines if x.startswith("code:run")]
    assert mixed == want
    assert mixed in d.checked[0]["out_then"]


def test_a_queued_next_run_does_not_turn_a_finished_source_into_not_started(home, capsys):
    """After a settled run, the next run's work task waits in
    backlog and has written no list of its own. The source is checked on the
    newest list there is (the earlier run's), as before this was fast, so a
    finished source stays done (exit 0) and nothing reads done unchecked."""
    rows = [_work("code:pkg", "backlog"), _gate("code:pkg")]
    d = FastDeps(_reg("pkg"), rows, fast={"code:pkg": ST.SourceEvidence(checked=False)},
                 full={"code:pkg": _full_ev()})
    code, lines = _run_status(d)
    assert code == cli.OK and len(d.checked) == 1
    assert d.checked[0]["kw"]["keys"] == {"code:pkg"}
    assert lines[1:] == ["code:pkg: done, 3 items read."]
    # A queued task whose run has a list already is not checked (its count
    # is the task's), as before.
    d = FastDeps(_reg("pkg"), rows, fast={"code:pkg": ST.SourceEvidence(
        checked=False, enumerated=3, exhausted=True, read=1)})
    code, lines = _run_status(d)
    assert code == cli.NEEDS_PERSON and d.checked == []
    assert lines[-1] == ST.not_checked_line({"code:pkg": "running"}, "<project_key>")


def test_an_active_source_is_never_checked_because_its_fast_read_failed_or_is_empty(home, capsys):
    """The queued-run fallback applies only to a
    queued work task. An active one whose fast read failed (a transient graph
    error) or has no list yet keeps the unchecked row and the "not checked"
    line (exit 3), never the slow check's "done" on the previous run's list."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    hb = ("[running] host=h v=2.52.9 41/9666 t0=2026-11-26T08:00:00Z "
          "done=2026-11-26T08:10:00Z at=code:run:abc")

    class Failing(FastDeps):
        def progress(self, *a, **kw):
            raise RuntimeError("graph read failed")
    for status in ("active", "backlog"):
        d = Failing(_reg("run"), [_work("code:run", status, hb, modified=now)],
                    full={"code:run": _full_ev()})
        code, lines = _run_status(d)
        assert d.checked == [] and code == cli.NEEDS_PERSON, status
        assert lines[-1] == ST.not_checked_line({"code:run": "running"}, "<project_key>")
        assert "items read not read: RuntimeError" in capsys.readouterr().err
    d = FastDeps(_reg("run"), [_work("code:run", "active", "", modified=now)],
                 fast={"code:run": ST.SourceEvidence(checked=False)},
                 full={"code:run": _full_ev()})
    code, lines = _run_status(d)
    assert d.checked == [] and code == cli.NEEDS_PERSON
    assert "code:run: done, 3 items read." not in lines


def test_the_interim_status_file_keeps_the_previous_row_of_a_checked_source(home, capsys):
    """While the check runs, the file holds the previous row of
    the source being checked (not "0 of N" from the fast reads); a source
    with no previous row has covered unknown."""
    from neptune_memory.backfill import local_status

    class Watch(FastDeps):
        def evidence(self, scope, reg, **kw):
            self.file_then = local_status.read(SCOPE)
            return super().evidence(scope, reg, **kw)
    local_status.update(SCOPE, verdict="done", sources=[
        {"source_key": "code:pkg", "verdict": "done", "covered": 3, "enumerated": 3}])
    rows = [_work("code:stop", "blocked", "[config] fix it"), _work("code:pkg", "done"),
            _work("code:new", "done")]
    fast = {"code:stop": ST.SourceEvidence(checked=False, enumerated=5, exhausted=True, read=2),
            "code:pkg": ST.SourceEvidence(checked=False, enumerated=3, exhausted=True),
            "code:new": ST.SourceEvidence(checked=False, enumerated=4, exhausted=True)}
    d = Watch(_reg("stop", "pkg", "new"), rows, fast=fast,
              full={"code:pkg": _full_ev(), "code:new": _full_ev()})
    _run_status(d)
    then = {x["source_key"]: x for x in d.file_then["sources"]}
    assert then["code:pkg"] == {"source_key": "code:pkg", "verdict": "done", "covered": 3,
                                "enumerated": 3}
    assert then["code:new"]["covered"] is None
    assert then["code:stop"]["verdict"] == "blocked"
    after = {x["source_key"]: x for x in local_status.read(SCOPE)["sources"]}
    assert after["code:new"]["covered"] == 3 and after["code:new"]["verdict"] == "done"


def test_items_read_are_not_counted_for_a_run_with_no_start(monkeypatch):
    """``since ""`` would count every record of the source ever."""
    class GS:
        def read(self, cypher, params):
            pytest.fail("a count with no start")
    assert ST.Deps()._read_count(GS(), {"_iri": "x"}, dict(RUN, started="")) is None
    assert ST.Deps()._read_count(GS(), {"_iri": "x"}, {"id": RUN["id"]}) is None


# ── tests of the fast reads and the batch ─────────────────────────────────

def test_progress_prints_no_line_for_a_one_step_phase():
    """The list read by id is one step; it printed "1 of 1 units,
    1000000 per s, ETA 0s" every time."""
    lines = []
    p = CV.Progress("code:pkg", write=lines.append, clock=lambda: 0.0)
    p.start("manifest", 1)
    p.tick("manifest", 1)
    p.start("passes", 0)
    p.tick("passes", 0)
    assert lines == []


def test_fetch_all_keeps_errors_as_values_caches_only_loads_and_uses_a_pool():
    """The pool's own contract. A load that raises is that uri's
    value (never raised, never cached); a loaded object is cached and not
    fetched again; more than one uri is fetched on up to FETCH_WORKERS
    threads."""
    import threading
    calls, threads = [], set()

    def lj(uri):
        calls.append(uri)
        threads.add(threading.get_ident())
        if uri.endswith("bad"):
            raise RuntimeError("boom")
        return uri.encode()
    blobs = {"s3://b/cached": b"old"}
    uris = ["s3://b/bad", "s3://b/ok", "s3://b/cached", "s3://b/ok"] + \
        [f"s3://b/n{i}" for i in range(30)]
    out = CV._fetch_all(lj, blobs, uris)
    assert isinstance(out["s3://b/bad"], RuntimeError)
    assert out["s3://b/ok"] == b"s3://b/ok" and out["s3://b/cached"] == b"old"
    assert "s3://b/bad" not in blobs and blobs["s3://b/ok"] == b"s3://b/ok"
    # Each uri fetched once, the cached one never.
    assert sorted(calls) == sorted(set(uris) - {"s3://b/cached"})
    assert 1 <= len(threads) <= CV.FETCH_WORKERS
    calls.clear()
    assert CV._fetch_all(lj, blobs, ["s3://b/ok", "s3://b/bad"])["s3://b/ok"] == b"s3://b/ok"
    assert calls == ["s3://b/bad"]  # a failed load is tried again next time


def test_fetch_all_stopped_early_does_not_run_the_queued_fetches():
    """When the loop over the pool stops early (an
    exception or Ctrl+C in the caller's thread), the pool's shutdown must
    cancel the fetches still queued, not run every one of them before the
    error reaches the caller. Only the fetches already running finish."""
    import time

    class Stop(Exception):
        pass

    class Boom:
        def start(self, phase, total, what="units"):
            pass

        def tick(self, phase, done):
            raise Stop()

    calls = []

    def lj(uri):
        calls.append(uri)
        time.sleep(0.02)
        return uri.encode()
    uris = [f"s3://b/n{i}" for i in range(300)]
    with pytest.raises(Stop):
        CV._fetch_all(lj, {}, uris, progress=Boom())
    assert len(calls) <= 3 * CV.FETCH_WORKERS, len(calls)


def test_batch_check_equals_the_one_unit_check_with_ids_shared_across_units():
    """Units whose plans share ids (one unit's
    Issue written by another), in random orders, give the one-unit answers
    and counters."""
    import random
    plans, nodes, issues = _fixture()
    shared = _claim("s", 1, "decision", [_pos("s", 1, 1)])
    plans["X"] = [shared]
    plans["Y"] = [shared, _claim("y", 1, "issue", [_pos("y", 1, 1)])]
    for c in plans["Y"]:
        for i in c.node_ids():
            nodes[i] = False
    issues[shared.issue] = {"status": RESOLVED, "decisions": [["D-9", None]]}
    issues["issue/I-y1"] = {"status": OPEN, "decisions": []}
    w = _claim("w", 1, "issue", [_pos("w", 1, 1)])
    plans["W"] = [w]
    for i in w.node_ids():
        nodes[i] = False
    issues[w.issue] = {"status": OPEN, "decisions": []}
    plans["Z"] = [_claim("w", 1, "issue", [_pos("w", 1, 1), _pos("w", 1, 2)])]
    rng = random.Random(7)
    for _ in range(20):
        keys = list(plans)
        rng.shuffle(keys)
        ordered = {k: plans[k] for k in keys}
        one_c, one = {}, set()
        for u, p in ordered.items():
            if CV.chain_complete(_Graph(nodes, issues).read, p, one_c):
                one.add(u)
        batch_c = {}
        assert CV.chain_complete_batch(_Graph(nodes, issues).read, ordered, batch_c) == one
        assert batch_c == one_c
    assert {"X", "Y", "W"} <= one and "Z" not in one


def test_default_progress_listing_missing_list_and_a_failed_count(monkeypatch, capsys):
    """The real fast reads for a list being made (the heartbeat's
    "list k/n"), a run with no list yet, and a count read that fails (reported
    on stderr, never failing the verb; a sign-in failure is raised)."""
    from neptune_memory.backfill import writer

    class GS:
        fail = None

        def read(self, cypher, params):
            if cypher == CV.READ_SINCE and GS.fail is not None:
                raise GS.fail
            return []

        def resolve(self, nid):
            return "https://g.example/" + nid
    monkeypatch.setattr(writer, "GraphStore", GS)
    live = {"code:pkg": {"count": (True, 3, 7)}}
    got = ST.Deps().progress(SCOPE, _reg("pkg"), RUN, live=live)["code:pkg"]
    assert (got.enumerated, got.exhausted, got.read) == (0, False, None)
    assert ST.evaluate(_reg("pkg"), {"code:pkg": got}).lines == [
        "code:pkg: the list of items is not finished yet."]
    got = ST.Deps().progress(SCOPE, _reg("pkg"), RUN, count={"code:pkg"})["code:pkg"]
    assert (got.enumerated, got.read) == (None, None)
    gs = GS()
    GS.fail = RuntimeError("connection reset")
    assert ST.Deps()._read_count(gs, {"_iri": "x"}, RUN) is None
    assert "items read not counted: RuntimeError" in capsys.readouterr().err
    GS.fail = RuntimeError("An error occurred (ExpiredToken) when calling the operation")
    with pytest.raises(RuntimeError):
        ST.Deps()._read_count(gs, {"_iri": "x"}, RUN)


def test_no_not_checked_line_when_every_source_was_checked(home, capsys):
    """The "were not checked" line appears only when a source was
    skipped."""
    d = FastDeps(_reg("pkg"), [_work("code:pkg", "done")], full={"code:pkg": _full_ev()})
    code, lines = _run_status(d)
    assert code == cli.OK and not any("were not checked" in x for x in lines)
    assert "coverage not checked" not in capsys.readouterr().err
