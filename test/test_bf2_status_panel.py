# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 status for the Kiro Crew panel (2026-11-26): the Retry offer
and ``status --list-projects``.

The panel shows a Retry button only for a source that status reports paused
on a stopped step whose fix is ``settle --retry`` (``status.retry_offer``),
and its Project key list groups each backfill project by its newest run's
steps, from two graph reads (``status.list_projects``).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from neptune_memory.backfill import cli  # noqa: E402
from neptune_memory.backfill import status as ST  # noqa: E402
from neptune_memory.backfill import writer as W  # noqa: E402
from test_bf2_status_fast import (  # noqa: E402,F401
    FastDeps, _full_ev, _gate, _reg, _run_status, _work, home,
)

# Lower than the tree this was ported from: its private-project case needs one of the source
# families this repository does not ship (Slack, document folders, code reviews).
MIN_COLLECTED = 55

_V = "http://aws.amazon.com/neptune/memory/vocab#status-"
HELD = ("[config] 1 of 11245 items need a person before they can be saved; the first is "
        "github:valkey:pr/123: the assistant's answer named one item twice.")


def _row(outcome, *, state="blocked", status="blocked", task="https://g.example/task/T-1",
         **over):
    row = {"source_key": "github:valkey", "state": state, "verdict": "blocked",
           "blocked_task": task, "blocked_status": status, "blocked_outcome": outcome}
    row.update(over)
    return row


# ── the eligibility rule (pure) ────────────────────────────────────────────

def test_a_held_item_stop_is_offered_with_its_item_and_reason():
    got = ST.retry_offer(_row(HELD))
    assert got == {"source": "github:valkey", "status": "blocked", "cause": "waiting-on-blocked",
                   "outcome": HELD, "item": "github:valkey:pr/123",
                   "reason": "the assistant's answer named one item twice"}


@pytest.mark.parametrize("status,outcome,rq,cause", [
    ("blocked", "[config] this source is not switched on", None, "waiting-on-blocked"),
    ("failed", "[config] the backfill step has no run session, so nothing was read", None,
     "waiting-on-blocked"),
    ("failed", "worker_crashed: exit -9", None, "worker-lost"),
    ("blocked", "[transient] another run is reading this source", None, "claimed-elsewhere"),
    # Left for a person by the requeue sweep, for a reason whose step is a retry.
    ("blocked", "[timeout 3/3] the task made no progress before the time limit", "cap",
     "timed-out"),
    ("blocked", "[transient 3/3] the source could not be read this time", "cap", "stalled"),
    ("blocked", "[lost 3/3] the worker process was lost", "cap", "worker-lost"),
    ("failed", "worker_crashed: exit -9", "crash", "worker-lost"),
    ("blocked", "[config] x", "no-age", "waiting-on-blocked"),
])
def test_a_stop_whose_fix_is_a_retry_is_offered(status, outcome, rq, cause):
    extra = {"requeue": {"state": "needs a person", "why": rq}} if rq else {}
    got = ST.retry_offer(_row(outcome, status=status, **extra))
    assert got["cause"] == cause and got["status"] == status and got["item"] is None
    assert got["outcome"] == outcome


@pytest.mark.parametrize("why,row", [
    ("torn node (owner ruling)", _row("[transient 1/3] torn-node: a create's reply was lost")),
    ("torn node left for a person", _row("[transient 3/3] torn-node: a reply was lost",
                                         requeue={"state": "needs a person", "why": "cap"})),
    # A requeue-class stop the sweep has not decided on starts again on its own.
    ("timeout, sweep not decided", _row("[timeout-progress 1/3] the task stopped at the time "
                                        "limit after making progress")),
    ("lost, sweep not decided", _row("[lost 1/3] the worker process was lost")),
    ("transient, sweep not decided", _row("[transient 1/3] the source could not be read")),
    ("sign-in", _row("[auth] your GitHub sign-in has expired")),
    ("sign-in, left by the sweep", _row("[config] x", requeue={"state": "needs a person",
                                                                "why": "auth"})),
    ("run budget, left by the sweep", _row("[config] x", requeue={"state": "needs a person",
                                                                   "why": "over-budget"})),
    ("go-ahead expired", _row("[config] x", requeue={"state": "needs a person",
                                                      "why": "consent"})),
    ("history rewritten", _row("[config] the repository history was rewritten")),
    ("assistant settings", _row("[config] ~/.kiro/settings/cli.json could not be read")),
    ("running", _row("", state="reading", blocked_task=None)),
    ("starts again on its own", _row("[transient 1/3] x", state="waiting")),
    ("stopped by hand", _row("revoked: wrong source (by alice at 2026-11-26)", state="revoked")),
    ("gate never queued", _row("", state="gate waiting", blocked_task=None)),
    ("done", _row("", state="done", verdict="done", blocked_task=None)),
    ("not started", _row("", state="not started", blocked_task=None)),
    ("run over budget", _row("", blocked_task=None)),
])
def test_a_stop_whose_fix_is_not_a_retry_is_not_offered(why, row):
    assert ST.retry_offer(row) is None, why


def _torn(key, *others):
    from neptune_memory.backfill import executor as EX
    held = [*others, W.WriteBlocked(key, "torn", W.DAMAGED_ITEM, "config", detail="x")]
    return "[config] " + EX.NEEDS_PERSON.format(b=len(held), n=11245) + EX.held_tail(held)


def _rewritten():
    from neptune_memory.backfill import fetch_proc as F
    return "[config] " + F.HISTORY_REWRITTEN.rstrip(".")


@pytest.mark.parametrize("why,outcome,cause", [
    ("torn item", lambda: _torn("github:valkey:pr/123"), "torn-node"),
    ("torn item behind a key too long to name", lambda: _torn("github:" + "x" * 150),
     "torn-node"),
    ("torn item held after another", lambda: _torn("github:valkey:pr/9", W.WriteBlocked(
        "github:valkey:pr/1", "body-changed", W.BODY_CHANGED, "config")), "torn-node"),
    ("rewritten history", _rewritten, "history-rewritten"),
])
def test_the_executors_own_torn_and_rewritten_outcomes_are_never_offered(why, outcome, cause):
    """The exclusion is pinned on the outcomes the executor and
    the fetcher really write (writer.DAMAGED_ITEM behind NEEDS_PERSON, and
    fetch_proc.HISTORY_REWRITTEN), not on invented ones; diagnose names the
    cause, so its owner line is the "no repair" one, and no Retry is offered."""
    from neptune_memory.backfill import diagnose
    row = _row(outcome())
    assert diagnose.cause_of(row) == cause, why
    assert ST.retry_offer(row) is None, why


def test_no_offer_while_paused_by_the_owner_or_the_worker_cannot_sign_in():
    rep = ST.Report("blocked", cli.NEEDS_PERSON, [_row(HELD)], [])
    assert [o["source"] for o in ST.retry_offers(rep)] == ["github:valkey"]
    assert ST.retry_offers(rep, held=True) == [] == ST.retry_offers(rep, signin=True)


# ── the offer lines status prints ──────────────────────────────────────────

def _offers(err: str) -> list:
    return [json.loads(ln[len(ST.RETRY_OFFER):]) for ln in err.splitlines()
            if ln.startswith(ST.RETRY_OFFER)]


def test_status_prints_one_offer_line_for_a_paused_source(home, capsys):
    rows = [_work("code:stop", "blocked", HELD), _gate("code:stop"),
            _work("code:run", "active")]
    d = FastDeps(_reg("stop", "run"), rows)
    code, lines = _run_status(d)
    assert code == cli.NEEDS_PERSON
    (got,) = _offers(capsys.readouterr().err)
    assert got["source"] == "code:stop" and got["item"] == "github:valkey:pr/123"
    assert not any(ST.RETRY_OFFER.strip() in ln for ln in lines)  # stderr only


def test_a_paused_sources_offer_is_printed_before_the_slow_check(home, capsys):
    """The app reads offers from stderr and cuts status at its
    timeout. A paused source is never checked, so its offer line comes before
    "checking coverage" (printed once), and none while signed out."""
    class Watch(FastDeps):
        def evidence(self, scope, reg, **kw):
            self.err_then = capsys.readouterr().err
            return super().evidence(scope, reg, **kw)
    rows = [_work("code:stop", "blocked", HELD), _gate("code:stop"), _work("code:pkg", "done")]
    fast = {"code:pkg": ST.SourceEvidence(checked=False, enumerated=3, exhausted=True)}
    d = Watch(_reg("stop", "pkg"), rows, fast=fast, full={"code:pkg": _full_ev()})
    code, _lines = _run_status(d)
    assert len(d.checked) == 1 and d.checked[0]["kw"]["keys"] == {"code:pkg"}
    (early,) = _offers(d.err_then)
    assert early["source"] == "code:stop"
    assert d.err_then.index(ST.RETRY_OFFER) < d.err_then.index("checking coverage")
    assert _offers(capsys.readouterr().err) == []  # not printed twice

    class SignedOut(Watch):
        def worker_signin(self):
            return {"since": "2026-11-26T08:00:00Z", "error": "ExpiredToken"}
    d = SignedOut(_reg("stop", "pkg"), rows, fast=fast, full={"code:pkg": _full_ev()})
    _run_status(d)
    assert _offers(d.err_then) == [] == _offers(capsys.readouterr().err)


def test_status_json_carries_the_offers(home, capsys):
    rows = [_work("code:stop", "failed", "worker_crashed: exit -9"), _gate("code:stop")]
    code, lines = _run_status(FastDeps(_reg("stop"), rows), "--json")
    doc = json.loads(lines[0])
    assert [(o["source"], o["cause"]) for o in doc["retry_offers"]] == [("code:stop",
                                                                         "worker-lost")]


def test_no_offer_for_a_running_or_signed_out_project(home, capsys):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _run_status(FastDeps(_reg("pkg"), [_work("code:pkg", "active", modified=now)]))
    assert _offers(capsys.readouterr().err) == []

    class SignedOut(FastDeps):
        def worker_signin(self):
            return {"since": "2026-11-26T08:00:00Z", "error": "ExpiredToken"}
    code, _ = _run_status(SignedOut(_reg("pkg"), [_work("code:pkg", "blocked", HELD)]))
    assert code == cli.PAUSED_SIGNIN and _offers(capsys.readouterr().err) == []


# ── status --list-projects ─────────────────────────────────────────────────

def test_the_project_list_is_two_bounded_reads_by_label():
    """One read of every pinned project's runs with work (by label, with the
    run's task count aggregated in the read), one of the newest runs' steps;
    neither is per project or per item."""
    q = ST.PROJECT_RUNS
    assert "memory/vocab#Procedure`" in q and "memory/vocab#project_key`" in q
    assert "memory/vocab#contextScope`" in q and "STARTS WITH 'run:'" in q
    assert "STARTS WITH 'backfill-v2 '" in q and "count(t) AS tasks" in q
    assert q.endswith(f"ORDER BY created DESC LIMIT {ST.PROJECT_RUNS_LIMIT}")
    assert "$" not in q  # graph-wide: no per-project parameter
    t = ST.PROJECT_TASKS
    assert t.startswith("UNWIND $runs AS rid ") and "memory/vocab#status`" in t
    assert t.endswith(f"LIMIT {ST.PROJECT_TASKS_LIMIT}")


def _t(run, role, src, status, outcome=""):
    return {"run": run, "title": f"backfill-v2 {role}: {src}", "status": _V + status,
            "outcome": outcome}


class Graph:
    def __init__(self, runs, tasks):
        self.runs, self.tasks, self.calls = runs, tasks, []

    def read(self, cypher, params):
        self.calls.append((cypher, params))
        if cypher == ST.PROJECT_RUNS:
            return self.runs
        assert cypher == ST.PROJECT_TASKS
        return [t for t in self.tasks if t["run"] in params["runs"]]


def _run(scope, key, run, created, label_key=None):
    return {"scope": f"https://g.example/scope/{scope}", "key": key,
            "run": f"https://g.example/scope/{run}", "created": created,
            "label": f"run:backfill {key}:{label_key or run}", "tasks": 2}


def _ids(rows):
    return [(p["project_key"], p["group"], p["run_key"], p["reason"]) for p in rows]


@pytest.mark.parametrize("tasks,group,reason", [
    ([("work", "backlog"), ("gate", "backlog")], "in progress", None),
    ([("work", "active"), ("gate", "backlog")], "in progress", None),
    ([("work", "done"), ("gate", "done")], "completed", None),
    ([("work", "blocked", HELD), ("gate", "backlog")], "needs attention",
     "src blocked: 1 of 11245 items need a person before ..."),
    ([("work", "failed", "worker_crashed: exit -9"), ("gate", "backlog")], "needs attention",
     "src failed: worker_crashed: exit -9"),
    # A stop of a requeue class (requeue.kind, as retry_offer) is one the
    # sweep starts again on its own: in progress, as status says "starts again
    # on its own". The sweep's own "needs a person" is read from its file
    # (test_the_sweeps_decision_on_this_computer_groups_a_stop).
    ([("work", "done"), ("gate", "blocked", "[transient 1/3] the source could not be read "
                                            "this time")], "in progress",
     "src starts again on its own"),
    ([("work", "blocked", "[timeout-progress 1/3] the task stopped at the time limit after "
                          "making progress"), ("gate", "backlog")], "in progress",
     "src starts again on its own"),
    ([("work", "blocked", "[auth] your GitHub sign-in has expired"), ("gate", "backlog")],
     "needs attention", "src blocked: your GitHub sign-in has expired"),
    ([("work", "superseded", "revoked: wrong source (by alice at 2026-11-26)"),
      ("gate", "superseded", "revoked: wrong source (by alice at 2026-11-26)")],
     "needs attention", "stopped by hand"),
])
def test_each_group_from_the_newest_runs_steps(tasks, group, reason):
    rows = [_t("https://g.example/scope/S-run1", role, "src", *rest) for role, *rest in tasks]
    g = Graph([_run("S-0000aaaa", "pkg", "S-run1", "2026-11-26T08:00:00Z", "inc-2026-11-26-1")],
              rows)
    got = ST.list_projects(g.read)
    assert _ids(got["projects"]) == [("pkg", group, "inc-2026-11-26-1", reason)]
    assert got["projects"][0]["scope"] == "S-0000aaaa" and got["truncated"] is False
    assert [c for c, _ in g.calls] == [ST.PROJECT_RUNS, ST.PROJECT_TASKS]


def test_the_sweeps_decision_on_this_computer_groups_a_stop(home, capsys):
    """With this computer's requeue file, a stop the sweep left
    for a person (the cap) needs attention, and a crash it starts again after
    the crash window is in progress; a decision for another stop of the task
    (another outcome) is not applied. ``status --list-projects`` reads it."""
    from neptune_memory.backfill import requeue as RQ
    run = "https://g.example/scope/S-r"
    capped = "[transient 3/3] the source could not be read this time"
    rows = [dict(_t(run, "work", "a", "blocked", capped), id="https://g.example/task/T-a", gen=3),
            dict(_t(run, "work", "b", "failed", "worker_crashed: exit -9"),
                 id="https://g.example/task/T-b", gen=2)]

    def decided(tid, status, outcome, gen, action):
        return {"decided": {"status": status, "outcome": outcome, "gen": gen,
                            "action": action, "why": "cap", "next_at": 4102444800.0}}
    ledger = {"tasks": {
        "https://g.example/task/T-a": decided("T-a", "blocked", capped, 3, "person"),
        "https://g.example/task/T-b": decided("T-b", "failed", "worker_crashed: exit -9", 2,
                                              "wait")}}
    runs = [_run("S-0000aaaa", "pkg", "S-r", "2026-11-26T08:00:00Z")]
    seen = []

    def read_ledger(scope):
        seen.append(scope)
        return ledger
    got = ST.list_projects(Graph(runs, rows).read, ledger=read_ledger)["projects"][0]
    assert (got["group"], got["reason"]) == (
        "needs attention", "a blocked: the source could not be read this time")
    assert seen == ["https://g.example/scope/S-0000aaaa"]
    # Without the file the capped stop reads by its kind (the sweep restarts
    # it) and the crash needs attention, as before.
    got = ST.list_projects(Graph(runs, rows).read)["projects"][0]
    assert (got["group"], got["reason"]) == ("needs attention", "b failed: worker_crashed: exit -9")
    # The person decision gone, the crash the sweep waits to start again is
    # in progress.
    del ledger["tasks"]["https://g.example/task/T-a"]
    rows[0] = dict(rows[0], status=_V + "done")
    got = ST.list_projects(Graph(runs, rows).read, ledger=read_ledger)["projects"][0]
    assert (got["group"], got["reason"]) == ("in progress", "b starts again on its own")
    # A decision for an earlier stop of the task does not apply.
    ledger["tasks"]["https://g.example/task/T-b"]["decided"]["outcome"] = "worker_crashed: x"
    got = ST.list_projects(Graph(runs, rows).read, ledger=read_ledger)["projects"][0]
    assert got["group"] == "needs attention"
    # A ledger read that fails groups by kind.

    def broken(scope):
        raise OSError("unreadable")
    assert ST.list_projects(Graph(runs, rows).read, ledger=broken)["projects"][0]["group"] \
        == "needs attention"


def test_a_person_s_stop_outranks_one_the_sweep_restarts():
    rows = [_t("https://g.example/scope/S-r", "work", "a", "blocked",
               "[transient 1/3] the source could not be read this time"),
            _t("https://g.example/scope/S-r", "work", "b", "blocked", HELD)]
    g = Graph([_run("S-0000aaaa", "pkg", "S-r", "2026-11-26T08:00:00Z")], rows)
    got = ST.list_projects(g.read)["projects"][0]
    assert (got["group"], got["reason"]) == (
        "needs attention", "b blocked: 1 of 11245 items need a person before ...")


def test_a_run_whose_steps_were_not_read_never_reads_completed():
    """PROJECT_TASKS has a LIMIT. A run with no rows reads in
    progress ("steps not read"), the read is split into chunks of
    PROJECT_TASKS_RUNS runs, and a chunk that reaches the limit turns none
    of its runs completed and marks the list truncated."""
    assert ST.project_group([]) == ("in progress", ST.STEPS_NOT_READ)
    runs = [_run(f"S-{i:08x}", f"p{i}", f"S-r{i}", f"2026-11-26T08:{i % 60:02d}:00Z")
            for i in range(ST.PROJECT_TASKS_RUNS + 3)]
    tasks = [_t(r["run"], "work", "x", "done") for r in runs]
    g = Graph(runs, tasks)
    got = ST.list_projects(g.read)
    chunks = [p["runs"] for c, p in g.calls if c == ST.PROJECT_TASKS]
    assert [len(c) for c in chunks] == [ST.PROJECT_TASKS_RUNS, 3]
    assert {p["group"] for p in got["projects"]} == {"completed"} and got["truncated"] is False

    class Full(Graph):
        def read(self, cypher, params):
            rows = super().read(cypher, params)
            if cypher == ST.PROJECT_TASKS and len(params["runs"]) == 3:
                # The limit reached: some rows of these runs may be missing.
                return rows + [{"run": "elsewhere"}] * (ST.PROJECT_TASKS_LIMIT - len(rows))
            return rows
    got = ST.list_projects(Full(runs, tasks).read)
    groups = [(p["group"], p["reason"]) for p in got["projects"]]
    assert groups.count(("in progress", ST.STEPS_NOT_READ)) == 3
    assert groups.count(("completed", None)) == ST.PROJECT_TASKS_RUNS
    assert got["truncated"] is True


def test_a_reason_is_never_one_long_word():
    """_short cuts at REASON_CHARS too, not only at words."""
    rows = [_t("https://g.example/scope/S-r", "work", "a", "failed",
               "worker_crashed: exit -9 " + "x" * 600)]
    g = Graph([_run("S-0000aaaa", "pkg", "S-r", "2026-11-26T08:00:00Z")], rows)
    reason = ST.list_projects(g.read)["projects"][0]["reason"]
    assert reason.startswith("a failed: worker_crashed: exit -9 xxx") and reason.endswith(" ...")
    assert len(reason) <= len("a failed: ") + ST.REASON_CHARS + len(" ...")


def test_a_stopped_step_outranks_a_running_one():
    rows = [_t("https://g.example/scope/S-r", "work", "a", "blocked", HELD),
            _t("https://g.example/scope/S-r", "work", "b", "active")]
    g = Graph([_run("S-0000aaaa", "pkg", "S-r", "2026-11-26T08:00:00Z")], rows)
    assert ST.list_projects(g.read)["projects"][0]["group"] == "needs attention"


def test_the_newest_run_decides_and_the_list_is_grouped_newest_first():
    runs = [_run("S-0000cccc", "c", "S-c2", "2026-11-26T09:00:00Z", "inc-1"),
            _run("S-0000bbbb", "b", "S-b2", "2026-11-26T08:30:00Z", "repair-2026-11-26-1"),
            _run("S-0000aaaa", "a", "S-a1", "2026-11-26T08:00:00Z", "initial"),
            _run("S-0000cccc", "c", "S-c1", "2026-11-25T09:00:00Z", "initial"),
            _run("S-0000bbbb", "b", "S-b1", "2026-11-25T08:00:00Z", "initial"),
            _run("S-0000dddd", "d", "S-d1", "2026-11-24T08:00:00Z", "initial")]
    tasks = [_t("https://g.example/scope/S-c2", "work", "x", "active"),
             _t("https://g.example/scope/S-c1", "work", "x", "blocked", HELD),
             _t("https://g.example/scope/S-a1", "work", "x", "done"),
             _t("https://g.example/scope/S-b2", "work", "x", "failed", "worker_crashed"),
             _t("https://g.example/scope/S-b1", "work", "x", "backlog"),
             _t("https://g.example/scope/S-d1", "work", "x", "active")]
    g = Graph(runs, tasks)
    got = ST.list_projects(g.read)["projects"]
    # A repair run is never the newest; an older run's stop does not count.
    assert [(p["project_key"], p["group"], p["run_key"]) for p in got] == [
        ("c", "in progress", "inc-1"), ("b", "in progress", "initial"),
        ("d", "in progress", "initial"), ("a", "completed", "initial")]
    # One read of the newest runs' steps, not one per project.
    (_, params), = [c for c in g.calls if c[0] == ST.PROJECT_TASKS]
    assert sorted(params["runs"]) == sorted(f"https://g.example/scope/{r}"
                                            for r in ("S-c2", "S-b1", "S-a1", "S-d1"))


def test_a_scope_under_two_keys_is_left_out_and_no_runs_is_one_read(capsys):
    runs = [_run("S-0000aaaa", "one", "S-r", "2026-11-26T08:00:00Z"),
            _run("S-0000aaaa", "two", "S-r", "2026-11-26T08:00:00Z")]
    assert ST.list_projects(Graph(runs, []).read)["projects"] == []
    assert "pinned under 2 keys; left out" in capsys.readouterr().err
    g = Graph([], [])
    assert ST.list_projects(g.read) == {"projects": [], "truncated": False}
    assert [c for c, _ in g.calls] == [ST.PROJECT_RUNS]


def test_list_projects_runs_with_no_scope_and_prints_json(home, capsys, monkeypatch):
    """``status --list-projects`` needs neither ``--scope`` nor ``--project``
    (``handler.scopeless``); stdout is one JSON document."""
    assert ST.handler.scopeless(["--list-projects", "--json"]) is True
    assert ST.handler.scopeless(["--json"]) is False
    g = Graph([_run("S-0000aaaa", "pkg", "S-r", "2026-11-26T08:00:00Z")],
              [_t("https://g.example/scope/S-r", "work", "x", "done")])

    class D(FastDeps):
        def list_read(self, cypher, params):
            return g.read(cypher, params)

    def handler(ctx):
        return ST.handler(ctx, deps=D(None, []))
    handler.scopeless = ST.handler.scopeless
    code = cli.main(["status", "--list-projects", "--json"], handlers={"status": handler},
                    query=lambda *a, **k: pytest.fail("no scope read"))
    assert code == cli.OK
    doc = json.loads(capsys.readouterr().out)
    assert _ids(doc["projects"]) == [("pkg", "completed", "S-r", None)]
    # Without --list-projects a scope is still required.
    assert cli.main(["status", "--json"], handlers={"status": handler}) == cli.ERROR
