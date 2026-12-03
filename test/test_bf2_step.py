# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 ``step``: the one directive (test plan §3.56; design R14, R15, R19,
R32, R42, R10).

U tier: no graph, no supervisor, no model. The pin, answers, registry,
supervisor probe, model check and ``ProcedureRun`` are injected (the Bedrock
probe itself is tested in test_bf2_construer_select, because it drives the
construer client).

Not covered here: the in-session fallback and its exit 6 need
the executor; the KiroCrew queue/partition/credential rows read
``supervisor.meta`` fields; the command-job rows land with the daily sync job
(R43; ``step --scheduled``, at the end of this file), except the
closed-template stdout masking and the verdict-change notice rule, still
lowered; ``--retry`` and the previous-run line read the status record the
write verb writes.
"""
import argparse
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
from neptune_memory.backfill import model_check as MC  # noqa: E402
from neptune_memory.backfill import pin as P  # noqa: E402
from neptune_memory.backfill import registry as R  # noqa: E402
from neptune_memory.backfill import runs as RU  # noqa: E402
from neptune_memory.backfill import step as SP  # noqa: E402
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402

MIN_COLLECTED = 94

SCOPE = "https://g.example/scope/S-0000abcdef12"
#: The stored command of a test's code source (an opaque string here).
CMD = "neptune-memory-fetch code --branch main -- pkg"
DIGEST = "d" * 64
V2 = P.PinState(pinned=True, v2=True, procedure_id="PR-0000000a",
                version_id="procedure/PR-0000000a/v/1", project_key="pkg",
                template_digest=DIGEST, template_version=12)


def _reg(enabled=True, tagged=True):
    row = {"id": "https://g.example/entity/X-a", "source_key": "code:pkg", "adapter": "code",
           "root_id": "pkg", "enabled": enabled, "watermark": None, "watermark_kind": "git-sha",
           "checked_at": None, "fetch": "builtin", "fetch_command": CMD,
           "fetch_command_sha256": hashlib.sha256(CMD.encode()).hexdigest(),
           "description": "x\nnm-reg v2 | contract=2 | disabled=none" if tagged else "legacy"}
    return R.classify([row])


class StepDeps(SP.Deps):
    def __init__(self, *, pin=V2, consent=(True, None), reg=None, supervisor=True,
                 model=None, runs=(), reply=None):
        self._pin, self._consent, self._reg = pin, consent, reg or _reg()
        self._sup, self._model, self._runs = supervisor, model, list(runs)
        self._reply = reply if reply is not None else {"run_scope": "S-run", "submitted": 2}
        self.runs_called, self.notes = [], []

    def pin_state(self, scope):
        return self._pin

    def consent(self, scope):
        return self._consent

    def read_registry(self, scope):
        return self._reg

    def supervisor_running(self):
        return self._sup

    #: Hermetic: never this computer's supervisor.meta.
    runs_bf2 = True

    def supervisor_runs_backfill_v2(self):
        return self.runs_bf2

    def model_check(self, scope):
        if self._model:
            raise self._model

    def runs(self, scope):
        return self._runs

    def procedure_run(self, **kw):
        self.runs_called.append(kw)
        return self._reply

    def notify(self, scope, kind, **kw):
        self.notes.append((kind, kw.get("once_per_day")))
        return True

    def requeue_view(self, scope, rows):
        # Hermetic: never this computer's requeue file.
        return {}

    signin = None

    def supervisor_auth_failed(self):
        # Hermetic: never this computer's supervisor marker.
        return self.signin


def _ctx(*extra):
    return cli.Context(verb="step", args=argparse.Namespace(scope="S-0000abcdef12"),
                       scope_iri=SCOPE, environ={}, extra=list(extra), out=sys.stdout)


def _ok_lines(capsys):
    out = capsys.readouterr().out
    assert all(owner_text_ok(l) for l in out.splitlines()), out
    return out


def test_hands_off_with_engine_key_and_run_key(capsys):
    d = StepDeps()
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.OK
    (kw,) = d.runs_called
    assert kw["procedure_id"] == "PR-0000000a" and kw["scope_id"] == SCOPE
    assert kw["run_key"] == "initial"
    assert kw["inputs"] == {"engine_key": P.engine_key(SCOPE, DIGEST)}
    assert d.notes == [("started", None)]
    _ok_lines(capsys)


def test_a_template_14_pin_hands_off_with_its_own_digest(capsys):
    """A project still pinned at template 14 (the
    daily sync runs this same ``step --project``) is handed off like a 15
    pin, with the engine key of its own pin digest, which is the one the
    planner recomputes from the stored version (``server._decompose_v2``), so
    the run is planned; no line asks the owner to do anything about it."""
    import json as _json
    ledger = _json.loads(P.LEDGER.read_text(encoding="utf-8"))
    d14 = ledger["14"]["sha256"]
    first = min(int(k) for k, e in ledger.items() if e.get("engine") == P.ENGINE)
    # v2 is computed by pin.state from the raw version 14, never injected.
    pin = P.state(SCOPE, project_state=lambda s: {
        "pinned": True, "procedure_id": "PR-0000000a", "version_id": "procedure/PR-0000000a/v/1",
        "project_key": "pkg", "template_digest": d14}, raw_version=lambda vid: 14,
        first_v2=lambda: first)
    assert pin.v2 and pin.template_version == 14
    d = StepDeps(pin=pin)
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.OK
    (kw,) = d.runs_called
    assert kw["inputs"] == {"engine_key": P.engine_key(SCOPE, d14)}
    assert d.notes == [("started", None)]
    out = _ok_lines(capsys)
    assert SP.HANDED_OFF.format(project="pkg") in out


def test_engine_key_is_scope_and_digest_bound():
    ek = P.engine_key(SCOPE, DIGEST)
    assert ek == hashlib.sha256(("S-0000abcdef12" + DIGEST).encode()).hexdigest()[:16]
    assert P.engine_key(SCOPE, "e" * 64) != ek
    assert P.engine_key(SCOPE.replace("abcdef12", "abcdef34"), DIGEST) != ek


def test_resumed_run_does_not_announce_again(capsys):
    runs = [RU.RunInfo("initial", "2026-11-02T07:00:00Z", tasks=2, terminal=1)]
    d = StepDeps(runs=runs)
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.OK
    assert d.runs_called[0]["run_key"] == "initial" and d.notes == []
    _ok_lines(capsys)


def test_no_supervisor_exit3_never_forks(capsys, monkeypatch):
    import subprocess
    spawned = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: spawned.append(a))
    d = StepDeps(supervisor=False)
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.NEEDS_PERSON
    assert d.runs_called == [] and spawned == []
    assert "background worker" in _ok_lines(capsys)


def test_legacy_pin_exit2_notifies_once_per_day(capsys):
    d = StepDeps(pin=P.PinState(pinned=True, v2=False, procedure_id="PR-old",
                                version_id="procedure/PR-old/v/1", project_key="pkg"))
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.REFUSED
    assert d.runs_called == [] and d.notes == [("needs-migration", "legacy-pin")]
    assert "moved to the new backfill first" in _ok_lines(capsys)


@pytest.mark.parametrize("pin", [P.PinState(pinned=False),
                                 P.PinState(pinned=True, procedure_id="PR-x", project_key="pkg")])
def test_not_pinned_exit2(pin, capsys):
    d = StepDeps(pin=pin)
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.REFUSED and d.runs_called == []
    _ok_lines(capsys)


def test_consent_missing_or_expired_exit2(capsys):
    d = StepDeps(consent=(False, "no-consent"))
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.REFUSED and d.notes == []
    d = StepDeps(consent=(False, "consent-expired"))
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.REFUSED
    assert d.runs_called == [] and d.notes == [("consent-expired", "consent-expired")]
    _ok_lines(capsys)


def test_old_registration_exit2_and_no_source_exit3(capsys):
    d = StepDeps(reg=_reg(tagged=False))
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.REFUSED and d.runs_called == []
    d = StepDeps(reg=_reg(enabled=False))
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.NEEDS_PERSON and d.runs_called == []
    _ok_lines(capsys)


@pytest.mark.parametrize("cause,code", [("not-permitted", 3), ("construer-config", 3),
                                        ("model-not-found", 3), ("auth-expired", 4)])
def test_model_check_failure_stops_before_hand_off(cause, code, capsys):
    d = StepDeps(model=MC.CheckFailed(cause))
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == code and d.runs_called == []
    _ok_lines(capsys)


def test_procedure_run_error_is_surfaced(capsys):
    d = StepDeps(reply={"error": "Submit refused"})
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.ERROR
    _ok_lines(capsys)


def test_an_older_supervisor_gets_nothing_handed_off(capsys):
    """A supervisor whose worker-loop cannot run backfill
    tasks would run them as assistant prompts. step checks first: exit 3,
    one plain line, no ProcedureRun, no notice."""
    d = StepDeps()
    d.runs_bf2 = False
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.NEEDS_PERSON
    assert d.runs_called == [] and d.notes == []
    out = _ok_lines(capsys)
    assert SP.WORKER_TOO_OLD in out


def test_supervisor_meta_backfill_field_rules(tmp_path, monkeypatch):
    """dispatch.supervisor_runs_backfill_v2 reads the field the last
    supervisor to start wrote: absent, malformed, a bool or below the protocol
    number is False; the number itself is True (not a version compare)."""
    from neptune_memory import dispatch as D
    monkeypatch.setattr(D, "_dispatch_root", lambda: tmp_path)
    meta = tmp_path / "supervisor.meta"
    assert not D.supervisor_runs_backfill_v2()
    for bad in ("{", json.dumps([1]), json.dumps({"version": "9.9.9"}),
                json.dumps({"backfill_v2": True}), json.dumps({"backfill_v2": "1"}),
                json.dumps({"backfill_v2": 0})):
        meta.write_text(bad)
        assert not D.supervisor_runs_backfill_v2(), bad
    meta.write_text(json.dumps({"pid": 1, "backfill_v2": D.BACKFILL_V2_RUNNER}))
    assert D.supervisor_runs_backfill_v2()


def test_the_supervisor_writes_the_backfill_field():
    """bin/worker-supervisor's supervisor.meta carries ``backfill_v2`` from
    dispatch.BACKFILL_V2_RUNNER (the field step reads)."""
    src = (ROOT / "bin" / "worker-supervisor").read_text(encoding="utf-8")
    assert "BACKFILL_V2_RUNNER as _BACKFILL_V2_RUNNER" in src
    start = src.index('meta = json.dumps({')
    meta_block = src[start:src.index('separators=(",", ":"))', start)]
    assert '"backfill_v2": _BACKFILL_V2_RUNNER' in meta_block


def test_a_live_run_with_an_unqueued_task_is_not_handed_off(capsys):
    """ProcedureRun no longer sets a top-level
    error when some tasks were queued; step still reads the unqueued task in
    submit_errors as not handed off (R8, exit 1) and sends no "started"."""
    d = StepDeps(reply={"run_scope_id": "S-run", "submitted": 1,
                        "submit_errors": [{"task_id": "task/T-1", "error": "queue full"}],
                        "submit_warning": "1 of 2 tasks could not be queued: queue full"})
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.ERROR
    assert d.notes == []
    _ok_lines(capsys)


@pytest.mark.parametrize("reply", [
    {"error": SP.WORKER_TOO_OLD, "cause": "worker-too-old", "planner": "backfill-v2"},
    {"run_scope_id": "S-run", "submitted": 0, "resumed": True,
     "submit_errors": [{"task_id": "task/T-1", "error": SP.WORKER_TOO_OLD,
                        "submit_error": "worker_too_old"}]},
], ids=["planner-refused", "tasks-refused"])
def test_a_supervisor_restarted_old_after_the_check_gets_the_same_line(reply, capsys):
    """The supervisor passed step's own check,
    then was restarted from an older checkout before the hand-off. The server
    refuses the run (planner) or its tasks (resume); step prints
    WORKER_TOO_OLD and exits 3 as its own check does, and sends no notice."""
    d = StepDeps(reply=reply)
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.NEEDS_PERSON
    assert d.notes == []
    out = _ok_lines(capsys)
    assert out.strip().splitlines() == [SP.WORKER_TOO_OLD], out


@pytest.mark.parametrize("args,code", [
    (["--repair", "code:pkg", "--from", "0" * 40], cli.ERROR),
    (["--repair", "code:other", "--from", "0" * 40], cli.ERROR),
    (["--repair", "code:pkg", "--from", "abc"], cli.ERROR),
])
def test_repair_args_validated_and_held_until_the_executor(args, code, capsys):
    d = StepDeps()
    assert SP.handler(_ctx(*args), deps=d, today="2026-11-02") == code and d.runs_called == []
    _ok_lines(capsys)


def test_repair_key_is_never_a_resume():
    runs = [RU.RunInfo("repair-2026-11-02-1", "2026-11-02T07:00:00Z", tasks=2, terminal=0)]
    assert RU.next_run_key(runs, today="2026-11-02") == "initial"
    assert RU.repair_run_key(runs, today="2026-11-02") == "repair-2026-11-02-2"


# ── settled runs: the real ``Deps.runs`` reads ``reported=`` ─────
# settle writes ``reported=<run_key>`` on the status record; a ``Deps.runs``
# that read the runs without it would settle no run, and every ``step`` would
# resume the newest run. These rows drive the real ``Deps.runs`` over a fake graph.

RUN_A = "https://g.example/scope/S-0000aaaaaaaa"
RUN_B = "https://g.example/scope/S-0000bbbbbbbb"


def _status_desc(key):
    return ("The backfill of this project is done.\n"
            f"nm-status v1 | run={RUN_A} | reported={key}") if key else None


class _Graph:
    """Answers the runs, tasks and status-record reads by query."""

    def __init__(self, runs, tasks, description):
        self.runs, self.tasks, self.description = runs, tasks, description
        self.record_reads = []

    def __call__(self, cypher, params):
        if cypher == RU.RUNS:
            return self.runs
        if cypher == RU.TASKS:
            return self.tasks
        if "rid" in (params or {}):
            self.record_reads.append(params["rid"])
            return ([{"id": params["rid"], "description": self.description}]
                    if self.description is not None else [])
        raise AssertionError(f"unexpected read: {cypher[:80]}")


def _real_runs(monkeypatch, runs, tasks, reported=None, *, description=None):
    """``reported`` is a run key the record reports (None: no record);
    ``description`` is a raw record description, used as given (the
    malformed-line rows must reach the parser unwrapped)."""
    from neptune_memory import graph as G
    from neptune_memory.backfill import write_shapes as WS
    g = _Graph(runs, tasks, description if description is not None else _status_desc(reported))
    monkeypatch.setattr(WS, "graph_read", g)
    monkeypatch.setattr(G, "_resolve_id", lambda x: x if "://" in x else "https://g.example/" + x)
    return g


class RealRunsDeps(StepDeps):
    """Every touch faked except ``runs``: the class default reads the graph."""

    runs = SP.Deps.runs


def _run_row(rid, key, created):
    return {"id": rid, "label": f"run:Backfill pkg:{key}", "created": created}


def test_settled_run_starts_an_inc_run(monkeypatch, capsys):
    """A run whose tasks are all terminal and that the status record reports
    is settled: ``step`` mints ``inc-<today>-1`` and announces it."""
    g = _real_runs(monkeypatch, [_run_row(RUN_A, "initial", "2026-11-01T07:00:00Z")],
                   [{"id": RUN_A, "tasks": 2, "terminal": 2}], "initial")
    d = RealRunsDeps()
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.OK
    (kw,) = d.runs_called
    assert kw["run_key"] == "inc-2026-11-02-1"
    assert d.notes == [("started", None)]
    assert g.record_reads, "the status record was not read"
    _ok_lines(capsys)


@pytest.mark.parametrize("terminal,reported", [(1, "initial"), (2, None), (2, "other-key")])
def test_unsettled_run_is_resumed(monkeypatch, capsys, terminal, reported):
    """Not every task terminal, or the record does not report this run (none
    yet, or another key): the newest run is resumed, with no new notice."""
    _real_runs(monkeypatch, [_run_row(RUN_A, "initial", "2026-11-01T07:00:00Z")],
               [{"id": RUN_A, "tasks": 2, "terminal": terminal}], reported)
    d = RealRunsDeps()
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.OK
    (kw,) = d.runs_called
    assert kw["run_key"] == "initial" and d.notes == []


def test_runs_before_the_reported_run_count_as_settled(monkeypatch):
    """The record names only the newest reported run; a run older than it was
    reported before it (a run is minted only after the newest one settles), so
    today's count includes it and no settled key is used twice."""
    _real_runs(monkeypatch, [_run_row(RUN_B, "inc-2026-11-02-2", "2026-11-02T09:00:00Z"),
                             _run_row(RUN_A, "inc-2026-11-02-1", "2026-11-02T07:00:00Z")],
               [{"id": RUN_A, "tasks": 2, "terminal": 2}, {"id": RUN_B, "tasks": 2, "terminal": 2}],
               "inc-2026-11-02-2")
    runs = SP.Deps().runs(SCOPE)
    assert [r.reported for r in runs] == ["inc-2026-11-02-2", "inc-2026-11-02-1"]
    assert RU.next_run_key(runs, today="2026-11-02") == "inc-2026-11-02-3"


@pytest.mark.parametrize("description", [
    "The backfill is done.\nnm-status v1 | reported=",
    "The backfill is done.\nnm-status v9 | run=https://g.example/scope/S-0000aaaaaaaa | reported=initial",
    "The backfill is done.\nnm-status v1 | run=https://g.example/scope/S-0000aaaaaaaa | reported=initial | x=1",
    "The backfill is done. reported=initial",
    "The backfill is done.\nnm-reg v2 | contract=2 | disabled=none"])
def test_unreadable_status_line_resumes(monkeypatch, description):
    """A record whose ``nm-status`` line is missing or malformed reports
    nothing: the newest run is resumed (an idempotent re-call), never skipped."""
    g = _real_runs(monkeypatch, [_run_row(RUN_A, "initial", "2026-11-01T07:00:00Z")],
                   [{"id": RUN_A, "tasks": 2, "terminal": 2}], description=description)
    assert g.description == description
    runs = SP.Deps().runs(SCOPE)
    assert runs[0].reported is None
    assert RU.next_run_key(runs, today="2026-11-02") == "initial"


# ── resuming a run that cannot move says paused ───────────────

_BLOCKED = "http://aws.amazon.com/neptune/memory/vocab#status-blocked"
_BACKLOG = "http://aws.amazon.com/neptune/memory/vocab#status-backlog"
_ACTIVE = "http://aws.amazon.com/neptune/memory/vocab#status-active"


class PausedDeps(StepDeps):
    def __init__(self, tasks, **kw):
        runs = [RU.RunInfo("initial", "2026-11-02T07:00:00Z", tasks=2, terminal=1,
                           id="https://g.example/scope/S-run")]
        super().__init__(runs=runs, **kw)
        self.tasks, self.task_reads = tasks, []

    def run_tasks(self, run_scope):
        self.task_reads.append(run_scope)
        return self.tasks


def _t(role, status, outcome=""):
    return {"id": f"https://g.example/task/T-{role}", "title": f"backfill-v2 {role}: code:pkg",
            "status": status, "outcome": outcome}


def test_resume_of_a_blocked_run_is_paused_exit3_no_hand_off(capsys):
    why = "the task stopped at the time limit after making progress"
    d = PausedDeps([_t("work", _BLOCKED, f"[timeout-progress 1/3] {why}"),
                    _t("gate", _BACKLOG)])
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.NEEDS_PERSON
    assert d.runs_called == [] and d.notes == []
    cap = capsys.readouterr()
    assert cap.out.splitlines() == [SP.PAUSED, f"code:pkg: paused, {why}."]
    assert all(owner_text_ok(x) for x in cap.out.splitlines())
    assert "blocked task https://g.example/task/T-work; next: settle --retry code:pkg" in cap.err
    from neptune_memory.backfill import settle
    assert SP.PAUSED == settle.SUMMARY["blocked"]


def test_resume_of_a_run_the_sweep_starts_again_hands_off_not_paused(capsys):
    """The work task is blocked [transient], and the requeue sweep has
    decided to start it again after its backoff. The run is moving on its
    own, so ``step`` hands off (an idempotent re-call) and does not say
    paused."""
    tasks = [_t("work", _BLOCKED, "[transient 1/3] the source could not be read this time"),
             _t("gate", _BACKLOG)]
    d = PausedDeps(tasks)
    seen = []
    d.requeue_view = lambda scope, rows: seen.append(scope) or {
        "code:pkg": {"state": "waiting", "task": "https://g.example/task/T-work"}}
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.OK
    assert seen == [SCOPE] and d.runs_called[0]["run_key"] == "initial"
    assert SP.PAUSED not in _ok_lines(capsys)


@pytest.mark.parametrize("tasks", [
    [_t("work", _ACTIVE), _t("gate", _BACKLOG)],
    [_t("work", _BACKLOG), _t("gate", _BACKLOG)]])
def test_resume_of_a_run_that_can_move_still_hands_off(capsys, tasks):
    d = PausedDeps(tasks)
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.OK
    assert d.runs_called[0]["run_key"] == "initial" and d.task_reads
    _ok_lines(capsys)


def test_a_failed_task_read_keeps_the_hand_off(capsys):
    d = PausedDeps([])
    d.run_tasks = lambda scope: (_ for _ in ()).throw(RuntimeError("graph down"))
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.OK
    assert "run tasks not read: RuntimeError" in capsys.readouterr().err


# ── a revoked run is never resumed ────────────────────────────

def test_list_runs_reads_how_many_tasks_were_revoked(monkeypatch):
    """The task-count read carries the revoked count (no extra read)."""
    _real_runs(monkeypatch, [_run_row(RUN_A, "initial", "2026-11-01T07:00:00Z")],
               [{"id": RUN_A, "tasks": 2, "terminal": 2, "revoked": 2, "closed": 2}])
    (run,) = SP.Deps().runs(SCOPE)
    assert (run.revoked, run.closed) == (2, 2) and RU.settled(run)
    assert "revoked: " in RU.TASKS and RU.REVOKED_PREFIX == "revoked: "


def test_a_revoked_run_starts_a_new_run_with_a_new_key(monkeypatch, capsys):
    """An unbounded run was stopped by hand; the next step plans a
    fresh run (new key: the revoked run counts as settled today) and never
    resumes it, whether or not the status record reports it yet. R15: n = 1 +
    runs settled today, and the revoked run (created today) is one."""
    _real_runs(monkeypatch, [_run_row(RUN_A, "initial", "2026-11-02T07:00:00Z")],
               [{"id": RUN_A, "tasks": 2, "terminal": 2, "revoked": 2, "closed": 2}])
    d = RealRunsDeps()
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.OK
    (kw,) = d.runs_called
    assert kw["run_key"] == "inc-2026-11-02-2"
    assert d.notes == [("started", None)]
    _ok_lines(capsys)


def test_a_partly_revoked_run_is_not_resumed(capsys):
    """A stop that did not finish (one task left open) is not resumed: step
    hands nothing off and names the stop command again."""
    runs = [RU.RunInfo("initial", "2026-11-02T07:00:00Z", tasks=2, terminal=1, revoked=1,
                       closed=1, id="https://g.example/scope/S-run")]
    d = StepDeps(runs=runs)
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.NEEDS_PERSON
    assert d.runs_called == [] and d.notes == []
    cap = capsys.readouterr()
    assert cap.out.splitlines() == [SP.REVOKE_UNFINISHED.format(run="initial")]
    assert owner_text_ok(cap.out)
    assert "revoke-run --scope S-0000abcdef12 --run initial" in cap.err


def test_a_revoked_run_with_a_blocked_task_left_is_not_resumed(monkeypatch, capsys):
    """A blocked task counts as terminal for settled(), but a stop leaves no
    task open: the revoked run with one still blocked is not finished."""
    _real_runs(monkeypatch, [_run_row(RUN_A, "initial", "2026-11-02T07:00:00Z")],
               [{"id": RUN_A, "tasks": 2, "terminal": 2, "revoked": 1, "closed": 1}])
    d = RealRunsDeps()
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.NEEDS_PERSON
    assert d.runs_called == []
    assert capsys.readouterr().out.strip() == SP.REVOKE_UNFINISHED.format(run="initial")


def test_a_revoked_run_without_a_closed_count_is_never_called_finished():
    """``terminal`` counts blocked and failed tasks,
    so it cannot stand in for ``closed``; a revoked run whose reader gave no
    closed count is not finished (fail closed: step asks for the stop again)."""
    run = RU.RunInfo("initial", "2026-11-02T07:00:00Z", tasks=2, terminal=2, revoked=1)
    assert run.closed is None
    assert not RU.revoke_finished(run) and not RU.settled(run)
    assert RU.next_run_key([run], today="2026-11-02") == "initial"  # step then refuses


def test_hand_off_points_at_status_for_the_time_estimate(capsys):
    """Each source's list of items is made by its work task, right
    after the hand-off; the status command shows the time estimate from it
    before the first item is read. The hand-off says where to look."""
    d = StepDeps()
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.OK
    out = _ok_lines(capsys).splitlines()
    # The hand-off stays the last line (test_bf2_e2e_operator reads it).
    assert out == [SP.ESTIMATE_HINT, SP.HANDED_OFF.format(project="pkg")]
    # It promises what status shows (reading time), not when the run ends, and
    # no unmeasured wait ("a few minutes": the Slack listing is not measured).
    assert "reading time" in SP.ESTIMATE_HINT and "how long" not in SP.ESTIMATE_HINT
    assert "minute" not in SP.ESTIMATE_HINT and owner_text_ok(SP.ESTIMATE_HINT)
    # Nothing else changed: the refusals print no hint.
    d = StepDeps(supervisor=False)
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.NEEDS_PERSON
    assert SP.ESTIMATE_HINT not in capsys.readouterr().out


# ── a supervisor that cannot sign in ─────────────────────────

def test_supervisor_that_cannot_sign_in_exit4_hands_nothing_off(capsys):
    """When the supervisor holds its lock while every graph call fails
    on sign-in, step must not say "running in the background"."""
    d = StepDeps()
    d.signin = {"since": "2026-11-05T20:00:00Z", "error": "RuntimeError", "ticks": 3}
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.PAUSED_SIGNIN
    assert d.runs_called == [] and d.notes == []
    cap = capsys.readouterr()
    assert cap.out.strip() == SP.WORKER_SIGNIN and owner_text_ok(cap.out)
    assert "running in the background" not in cap.out
    assert "2026-11-05T20:00:00Z" in cap.err and "auth-failed" in cap.err


def test_a_malformed_marker_still_reads_as_failing(capsys, tmp_path, monkeypatch):
    from neptune_memory import dispatch as D
    monkeypatch.setattr(D, "_dispatch_root", lambda: tmp_path)
    assert D.supervisor_auth_failed() is None
    (tmp_path / D.AUTH_FAILED_MARKER).write_text("not json")
    assert D.supervisor_auth_failed() == {}
    (tmp_path / D.AUTH_FAILED_MARKER).write_text('{"since": "s", "error": "E", "ticks": 3}')
    assert D.supervisor_auth_failed()["error"] == "E"
    d = StepDeps()
    d.signin = {}
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.PAUSED_SIGNIN
    assert "since ?" in capsys.readouterr().err


# ── pause and resume ──────────────────────────────────────────────────────

def test_pause_parks_step_and_resume_releases(tmp_path, monkeypatch, capsys):
    """``pause`` marks the project on this computer (no graph read); ``step``
    then starts nothing (exit 3) until ``resume``; both are idempotent."""
    from neptune_memory.backfill import local_status as L, pause as PZ, verbs
    monkeypatch.setenv("HOME", str(tmp_path))
    assert verbs.main(["pause", "--scope", "S-0000abcdef12", "--reason", "keys end 05:00"],
                      environ={}) == cli.OK
    got = capsys.readouterr()
    assert got.out.strip() == PZ.PAUSED and owner_text_ok(PZ.PAUSED)
    assert "kill -TERM <pid>" in got.err and "resume --scope S-0000abcdef12" in got.err
    assert L.paused(SCOPE)["reason"] == "keys end 05:00"
    assert verbs.main(["pause", "--scope", "S-0000abcdef12"], environ={}) == cli.OK
    assert capsys.readouterr().out.strip() == PZ.ALREADY_PAUSED
    d = StepDeps()
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.NEEDS_PERSON
    assert d.runs_called == [] and _ok_lines(capsys).strip() == PZ.IS_PAUSED
    assert verbs.main(["resume", "--scope", "S-0000abcdef12"], environ={}) == cli.OK
    assert capsys.readouterr().out.strip() == PZ.RESUMED and L.paused(SCOPE) is None
    assert verbs.main(["resume", "--scope", "S-0000abcdef12"], environ={}) == cli.OK
    assert capsys.readouterr().out.strip() == PZ.NOT_PAUSED
    assert SP.handler(_ctx(), deps=StepDeps(), today="2026-11-02") == cli.OK
    for line in (PZ.ALREADY_PAUSED, PZ.RESUMED, PZ.NOT_PAUSED, PZ.IS_PAUSED, PZ.NOT_SAVED):
        assert owner_text_ok(line), line


def test_pause_refuses_a_bad_scope(tmp_path, monkeypatch, capsys):
    from neptune_memory.backfill import verbs
    monkeypatch.setenv("HOME", str(tmp_path))
    assert verbs.main(["pause", "--scope", "nope"], environ={}) == cli.ERROR
    assert verbs.main(["resume"], environ={}) == cli.ERROR


# ── status --retry argument form (test plan §3.56, design C15) ───────────

_VS = "http://aws.amazon.com/neptune/memory/vocab#status-"
_WORK = "https://g.example/task/T-0000abcdef12"


def _retry_fake():
    from neptune_memory.backfill import settle as SE

    class Fake(SE.RetryDeps):
        reads, writes = [], []

        def read(self, cypher, params):
            self.reads.append(cypher)
            return [{"id": "r1", "label": "run:pkg:initial"}] if cypher == RU.RUNS else [
                    {"id": _WORK, "title": "backfill-v2 work: code:pkg",
                     "status": _VS + "blocked", "outcome": "[lost 3/3] x"},
                    {"id": "https://g.example/task/T-00000000000b",
                     "title": "backfill-v2 gate: code:pkg", "status": _VS + "backlog"}]

        def task_update(self, tid, status):
            self.writes.append(("TaskUpdate", tid, status))
            return {}

        def submit(self, tid):
            self.writes.append(("Submit", tid))
            return {"status": "submitted"}

        #: Hermetic: never this computer's supervisor.
        runs_bf2 = True

        def supervisor_running(self):
            return True

        def supervisor_runs_backfill_v2(self):
            return self.runs_bf2
    return Fake()


@pytest.mark.parametrize("form,target", [
    ("source_key", "code:pkg"), ("task_short_id", "T-0000abcdef12"),
    ("task_iri", "task/T-0000abcdef12"), ("unknown", "pkg")])
def test_retry_arg_form(form, target, monkeypatch, capsys):
    """A source key or ``T-<hex>`` / ``task/T-…`` is moved by settle; anything
    else exits 1 with one plain line and no graph read or write."""
    import io
    from neptune_memory.backfill import answers
    from neptune_memory.backfill import status as ST
    monkeypatch.setattr(answers, "session_id", lambda: "s-0000abcdef12")
    d = _retry_fake()
    out = io.StringIO()
    ctx = cli.Context(verb="status", args=None, scope_iri=SCOPE, environ={},
                      extra=["--retry", target], out=out)
    code = ST.handler(ctx, deps=d)
    said = out.getvalue().strip().splitlines()
    assert len(said) == 1 and owner_text_ok(said[0]), said
    if form == "unknown":
        assert code == cli.ERROR and said == [ST.BAD_TARGET]
        assert d.reads == [] and d.writes == []
    else:
        assert code == cli.OK
        assert d.writes == [("TaskUpdate", _WORK, "backlog"), ("Submit", _WORK)]


@pytest.mark.parametrize("target", ["code:pkg", "T-0000abcdef12", "task/T-0000abcdef12"])
def test_status_retry_refuses_an_older_running_supervisor(target, monkeypatch, capsys):
    """Every status --retry form
    Submits tasks again, so it makes step's running-supervisor check first:
    step's line, step's exit code (3), and no graph read or write."""
    import io
    from neptune_memory.backfill import answers
    from neptune_memory.backfill import status as ST
    monkeypatch.setattr(answers, "session_id", lambda: "s-0000abcdef12")
    d = _retry_fake()
    d.runs_bf2 = False
    out = io.StringIO()
    ctx = cli.Context(verb="status", args=None, scope_iri=SCOPE, environ={},
                      extra=["--retry", target], out=out)
    assert ST.handler(ctx, deps=d) == cli.NEEDS_PERSON == 3
    assert out.getvalue().strip().splitlines() == [SP.WORKER_TOO_OLD]
    assert d.reads == [] and d.writes == []
    assert "does not advertise backfill v2" in capsys.readouterr().err


def test_hand_off_never_names_the_scope_id(capsys, tmp_path, monkeypatch):
    """A pin with no project key names the project as the
    key this computer remembered, else "this project"; never its scope id."""
    import dataclasses
    monkeypatch.setenv("HOME", str(tmp_path))
    d = StepDeps(pin=dataclasses.replace(V2, project_key=""))
    assert SP.handler(_ctx(), deps=d, today="2026-11-02") == cli.OK
    out = _ok_lines(capsys)
    assert "S-0123" not in out and SP.HANDED_OFF.format(project="this project") in out, out


# ── The daily sync job: step --scheduled (R43) ────────────────────────────
#
# KiroCrew runs nm-<project_key>-sync's command with no marker of its own and
# counts every non-zero exit as a failure (5 in a row pause the job), so the
# job runs ``step --scheduled``: 3 and 4 exit 0 with an owner notice, 1 and 2
# still fail. A terminal ``step`` keeps its codes.

def _sched_main(monkeypatch, tmp_path, code, line, *argv):
    """``verbs.main`` on a handler that prints ``line`` and returns ``code``."""
    from neptune_memory.backfill import verbs
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    seen = []

    def handler(ctx):
        seen.append(list(ctx.extra))
        print(line, file=ctx.out)
        return code
    q = lambda c, p=None, **k: [{"id": SCOPE, "labels": [  # noqa: E731
        "http://aws.amazon.com/neptune/memory/vocab#Project"]}]
    got = verbs.main(["step", "--scope", "S-0000abcdef12", *argv],
                     environ={"NEPTUNE_GRAPH_ID": "local"}, handlers={"step": handler}, query=q)
    return got, seen


def _outbox(tmp_path):
    from neptune_memory.backfill import notify as N
    box = N.graph_dir("backfill-notify", tmp_path, {"NEPTUNE_GRAPH_ID": "local"}) / "0000abcdef12.jsonl"
    return [json.loads(l) for l in box.read_text().splitlines()] if box.exists() else []


@pytest.mark.parametrize("code,want,kind", [
    (cli.OK, cli.OK, None), (cli.ERROR, cli.ERROR, None), (cli.REFUSED, cli.REFUSED, None),
    # A worker that is down gets the notice that carries its line (r5, nm F1).
    (cli.NEEDS_PERSON, cli.OK, "sync-held-no-worker"), (cli.PAUSED_SIGNIN, cli.OK, "sync-signin"),
    (cli.PROGRESSED, cli.OK, None)])
def test_command_job_exit_codes_only_0_1_2(code, want, kind, monkeypatch, tmp_path, capsys):
    """Each terminal exit -> the job's exit, and the owner notice it files."""
    got, seen = _sched_main(monkeypatch, tmp_path, code, SP.NO_WORKER, "--scheduled")
    assert got == want and seen == [["--scheduled"]]
    assert [e["kind"] for e in _outbox(tmp_path)] == ([kind] if kind else [])
    # The step's own line still reaches the job's output, unchanged.
    assert capsys.readouterr().out.strip() == SP.NO_WORKER
    # The local file records what a terminal would have seen.
    from neptune_memory.backfill import local_status as LS
    att = LS.read(SCOPE)["last_sync_attempt"]
    assert (att["verb"], att["result"]) == ("step --scheduled", code)


@pytest.mark.parametrize("code", [cli.NEEDS_PERSON, cli.PAUSED_SIGNIN, cli.PROGRESSED])
def test_command_job_non_terminal_exits_zero_and_a_terminal_step_keeps_its_code(code, monkeypatch,
                                                                                 tmp_path):
    assert _sched_main(monkeypatch, tmp_path, code, SP.NO_WORKER)[0] == code
    assert _outbox(tmp_path) == []
    assert _sched_main(monkeypatch, tmp_path, code, SP.NO_WORKER, "--scheduled")[0] == cli.OK


def test_supervisor_down_renotifies_next_day_and_once_a_day(tmp_path, monkeypatch):
    """One notice a day per cause: a second run the same day adds none, a new
    cause the same day adds one, the next day the same cause is told again."""
    from neptune_memory.backfill import notify as N
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    day = {"now": "2026-11-25T03:10:00Z"}

    def send(scope, kind, **kw):
        return N.notify_local(scope, kind, now=day["now"], **kw)
    for line in (SP.NO_WORKER, SP.NO_WORKER, SP.WORKER_TOO_OLD):
        assert SP.scheduled_result(SCOPE, "pkg", cli.NEEDS_PERSON, line, notify_fn=send) == cli.OK
    day["now"] = "2026-11-26T03:10:00Z"
    assert SP.scheduled_result(SCOPE, "pkg", cli.NEEDS_PERSON, SP.NO_WORKER, notify_fn=send) == cli.OK
    got = _outbox(tmp_path)
    assert [(e["kind"], e["time"][:10]) for e in got] == [
        ("sync-held-no-worker", "2026-11-25"), ("sync-held-worker-old", "2026-11-25"),
        ("sync-held-no-worker", "2026-11-26")]
    assert all(owner_text_ok(e["text"]) and "pkg" in e["text"] for e in got), got


def test_command_job_auth_pause_exits_0_with_the_sign_in_notice(monkeypatch, tmp_path, capsys):
    """A sign-in failure before the verb starts (``cli._exit_for`` -> 4) is
    the job's exit 0 too, with the sign-in notice; five runs, no failure."""
    from neptune_memory.backfill import verbs
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")

    def expired(c, p=None, **k):
        raise RuntimeError("ExpiredTokenException: The security token included in the request is expired")
    for _ in range(5):
        code = verbs.main(["step", "--scope", "S-0000abcdef12", "--scheduled"],
                          environ={"NEPTUNE_GRAPH_ID": "local"}, handlers={"step": lambda ctx: 0},
                          query=expired)
        assert code == cli.OK
    assert verbs.main(["step", "--scope", "S-0000abcdef12"], environ={"NEPTUNE_GRAPH_ID": "local"},
                      handlers={"step": lambda ctx: 0}, query=expired) == cli.PAUSED_SIGNIN
    assert [e["kind"] for e in _outbox(tmp_path)] == ["sync-signin"]
    assert all(owner_text_ok(l) for l in capsys.readouterr().out.splitlines())


def test_from_command_job_never_forks(monkeypatch, capsys):
    """No supervisor: the real handler starts none (no Popen, no fork) and
    accepts ``--scheduled``; the job's exit is 0, its terminal exit 3."""
    import os
    import subprocess

    def boom(*a, **k):
        raise AssertionError("step forked a process")
    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(os, "fork", boom)
    d = StepDeps(supervisor=False)
    code = SP.handler(_ctx("--scheduled"), deps=d, today="2026-11-25")
    assert code == cli.NEEDS_PERSON and d.runs_called == []
    sent = []
    assert SP.scheduled_result(SCOPE, "pkg", code, SP.NO_WORKER,
                               notify_fn=lambda s, k, **kw: sent.append(k) or True) == cli.OK
    assert sent == ["sync-held-no-worker"]
    _ok_lines(capsys)


def test_scheduled_run_with_no_scope_fails_and_a_failed_notice_keeps_the_mapping(capsys):
    """No scope: no notice can be filed, so the terminal exit stands and the
    job's failure is the signal. A notice that cannot be written: still 0."""
    assert SP.scheduled_result(None, "pkg", cli.NEEDS_PERSON, "x") == cli.NEEDS_PERSON
    assert SP.scheduled_result(None, "pkg", cli.PAUSED_SIGNIN, "x") == cli.PAUSED_SIGNIN
    assert SP.scheduled_result(None, "pkg", cli.PROGRESSED, "x") == cli.OK
    assert "no owner notice could be filed" in capsys.readouterr().err

    def fails(*a, **k):
        raise OSError("read-only")
    assert SP.scheduled_result(SCOPE, "pkg", cli.PAUSED_SIGNIN, "x", notify_fn=fails) == cli.OK
    assert "owner notice not written: OSError" in capsys.readouterr().err


@pytest.mark.parametrize("code,kind", [(cli.NEEDS_PERSON, "sync-held-no-worker"),
                                       (cli.PAUSED_SIGNIN, "sync-signin")])
def test_command_job_reads_the_graph_id_from_app_config_before_the_project_scope(
        code, kind, monkeypatch, tmp_path):
    """A KiroCrew command job runs with no NEPTUNE_GRAPH_ID (env {}): the graph
    id is only in the app config. The project lookup files are per graph, so
    ``--project`` must be resolved after the config fills the environment, or
    the scope is None: no last_sync_attempt, and 3/4 stay unmapped with no
    notice (5 such runs pause the job)."""
    import os
    from neptune_memory.backfill import local_status as LS
    from neptune_memory.backfill import selection, verbs
    monkeypatch.setenv("HOME", str(tmp_path))
    for var in ("KIROCREW_HOME", "NM_KIROCREW_DATA_DIR") + tuple(v for _, v in cli._CONFIG_ENV):
        # setenv first: delenv records nothing for an absent key, so the
        # values fill_env writes would outlive this test.
        monkeypatch.setenv(var, "x")
        monkeypatch.delenv(var)
    cfg = tmp_path / ".kiro" / "crew" / "apps" / "neptune-memory" / "data" / "config.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"graph_id": "local"}))
    selection.write("pkg", SCOPE, environ={"NEPTUNE_GRAPH_ID": "local"})

    def handler(ctx):
        print(SP.NO_WORKER, file=ctx.out)
        return code
    q = lambda c, p=None, **k: [{"id": SCOPE, "labels": [  # noqa: E731
        "http://aws.amazon.com/neptune/memory/vocab#Project"]}]
    got = verbs.main(["step", "--project", "pkg", "--scheduled"], environ=os.environ,
                     handlers={"step": handler}, query=q)
    assert got == cli.OK
    assert [e["kind"] for e in _outbox(tmp_path)] == [kind]
    att = LS.read(SCOPE)["last_sync_attempt"]
    assert (att["verb"], att["result"]) == ("step --scheduled", code)


def test_step_help_names_scheduled(capsys):
    from neptune_memory.backfill import verbs
    assert verbs.main(["step", "--help"], environ={}) == cli.OK
    assert "--scheduled" in capsys.readouterr().out


# ── the daily sync job's scope, records, notices and usage errors ─────────

_PROJECT_ROW = [{"id": SCOPE, "labels": ["http://aws.amazon.com/neptune/memory/vocab#Project"]}]


@pytest.mark.parametrize("planted", ["no-file", "other-graph"])
def test_scheduled_run_found_through_the_pin_uses_the_scope_cli_resolved(planted, monkeypatch,
                                                                         tmp_path):
    """With no selection file for this graph
    (none, or one written for another graph id) ``cli.main`` still finds the
    project through its pin. The job must then use that scope: a started and
    a terminal ``last_sync_attempt``, exit 3 -> 0 and one owner notice, with
    no graph read beyond the two ``cli.main`` already makes."""
    from neptune_memory.backfill import local_status as LS
    from neptune_memory.backfill import selection, verbs
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    env = {"NEPTUNE_GRAPH_ID": "local"}
    if planted == "other-graph":
        p = selection.path("pkg", environ=env)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"project_key": "pkg", "scope_id": "S-0000abcdef12",
                                 "graph_id": "g-elsewhere"}))
    assert selection.read("pkg", environ=env) is None
    seen, kept, queries = [], [], []

    def handler(ctx):
        seen.append((LS.read(SCOPE) or {}).get("last_sync_attempt"))
        kept.append((LS.read(SCOPE) or {}).get("last_scheduled_attempt"))
        print(SP.NO_WORKER, file=ctx.out)
        return cli.NEEDS_PERSON

    def q(c, p=None, **k):
        queries.append(c)
        return _PROJECT_ROW
    got = verbs.main(["step", "--project", "pkg", "--scheduled"], environ=env,
                     handlers={"step": handler}, query=q)
    assert got == cli.OK
    assert len(_outbox(tmp_path)) == 1
    assert len(queries) == 2  # the pin lookup and the scope check, as before
    assert seen and seen[0] and (seen[0]["verb"], seen[0]["result"], seen[0]["reason"]) == (
        "step --scheduled", None, "started")
    att = LS.read(SCOPE)["last_sync_attempt"]
    assert (att["verb"], att["result"]) == ("step --scheduled", cli.NEEDS_PERSON)
    # The job's own record is written on the pin path too.
    assert kept and kept[0] and (kept[0]["verb"], kept[0]["result"], kept[0]["reason"]) == (
        "step --scheduled", None, "started")
    assert LS.read(SCOPE)["last_scheduled_attempt"] == att


@pytest.mark.parametrize("scheduled", [True, False])
def test_started_record_names_the_verb_that_runs(scheduled, monkeypatch, tmp_path):
    """The ``started`` record of a scheduled run says
    ``step --scheduled``, so a run the job's timeout killed is told apart
    from a person's ``step``."""
    from neptune_memory.backfill import local_status as LS
    from neptune_memory.backfill import verbs
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    seen = []

    def handler(ctx):
        seen.append(dict(LS.read(SCOPE)["last_sync_attempt"]))
        return cli.OK
    argv = ["step", "--scope", "S-0000abcdef12"] + (["--scheduled"] if scheduled else [])
    assert verbs.main(argv, environ={"NEPTUNE_GRAPH_ID": "local"}, handlers={"step": handler},
                      query=lambda c, p=None, **k: _PROJECT_ROW) == cli.OK
    want = "step --scheduled" if scheduled else "step"
    assert [(s["verb"], s["result"], s["reason"]) for s in seen] == [(want, None, "started")]
    assert LS.read(SCOPE)["last_sync_attempt"]["verb"] == want


def test_later_command_keeps_the_scheduled_runs_result(monkeypatch, tmp_path):
    """Every verb records ``last_sync_attempt`` (R40), so a later
    ``status`` replaced the daily job's record. The scheduled run's own
    record is kept in ``last_scheduled_attempt``, at its ``started`` point
    too."""
    from neptune_memory.backfill import local_status as LS
    from neptune_memory.backfill import verbs
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    env = {"NEPTUNE_GRAPH_ID": "local"}
    seen = []

    def step_handler(ctx):
        seen.append((LS.read(SCOPE) or {}).get("last_scheduled_attempt"))
        return cli.OK

    def status_handler(ctx):
        return cli.OK
    handlers = {"step": step_handler, "status": status_handler}
    q = lambda c, p=None, **k: _PROJECT_ROW  # noqa: E731
    assert verbs.main(["step", "--scope", "S-0000abcdef12", "--scheduled"], environ=env,
                      handlers=handlers, query=q) == cli.OK
    assert seen and seen[0] and (seen[0]["verb"], seen[0]["result"], seen[0]["reason"]) == (
        "step --scheduled", None, "started")
    assert verbs.main(["status", "--scope", "S-0000abcdef12", "--sync-job"], environ=env,
                      handlers=handlers, query=q) == cli.OK
    doc = LS.read(SCOPE)
    kept = doc["last_scheduled_attempt"]
    assert (kept["verb"], kept["result"], kept["reason"]) == (
        "step --scheduled", cli.OK, cli.EXIT_MEANING[cli.OK])
    assert set(kept) == {"time", "verb", "result", "reason"}
    assert doc["last_sync_attempt"]["verb"] == "status"


def test_unscheduled_step_writes_no_scheduled_attempt(monkeypatch, tmp_path):
    """Only ``step --scheduled`` writes ``last_scheduled_attempt``;
    a person's ``step`` records ``last_sync_attempt`` alone."""
    from neptune_memory.backfill import local_status as LS
    from neptune_memory.backfill import verbs
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    assert verbs.main(["step", "--scope", "S-0000abcdef12"],
                      environ={"NEPTUNE_GRAPH_ID": "local"},
                      handlers={"step": lambda ctx: cli.OK},
                      query=lambda c, p=None, **k: _PROJECT_ROW) == cli.OK
    doc = LS.read(SCOPE)
    assert doc["last_sync_attempt"]["verb"] == "step"
    assert "last_scheduled_attempt" not in doc


@pytest.mark.parametrize("line,kind", [
    (SP.NO_WORKER, "sync-held-no-worker"),
    (SP.NO_WORKER_APP.format(project="pkg"), "sync-held-worker-app"),
    (SP.WORKER_TOO_OLD, "sync-held-worker-old")])
def test_worker_down_notice_carries_the_steps_own_next_step(line, kind, monkeypatch, tmp_path):
    """nm F1: for a worker that is down or too old, ``status`` prints no next
    step, so the notice carries the step's own line (the one its dedupe key
    hashes) instead of only "run the status command". The key is unchanged."""
    from neptune_memory.backfill import notify as N
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    keys = []

    def send(scope, k, **kw):
        keys.append(kw["once_per_day"])
        return N.notify_local(scope, k, **kw)
    assert SP.scheduled_result(SCOPE, "pkg", cli.NEEDS_PERSON, line, notify_fn=send) == cli.OK
    (ev,) = _outbox(tmp_path)
    assert ev["kind"] == kind and line in ev["text"], ev
    assert "pkg" in ev["text"] and owner_text_ok(ev["text"]), ev
    assert keys == [f"scheduled:{cli.NEEDS_PERSON}:{hashlib.sha256(line.encode()).hexdigest()[:8]}"]


def test_other_held_causes_keep_the_status_notice(monkeypatch, tmp_path):
    """Exit 3 causes ``status`` explains (a paused project, no source on)
    keep ``sync-held``, and a worker line of another project is not matched."""
    from neptune_memory.backfill import pause
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    for line in (pause.IS_PAUSED, SP.NO_SOURCE, SP.PAUSED, "", SP.NO_WORKER + " extra"):
        assert SP.scheduled_result(SCOPE, "pkg", cli.NEEDS_PERSON, line) == cli.OK
    assert {e["kind"] for e in _outbox(tmp_path)} == {"sync-held"}


@pytest.mark.parametrize("argv", [["frob", "--scheduled"], ["--nope"], ["step", "--scope"],
                                  ["step", "--project"]])
def test_usage_error_leaves_the_callers_environ_alone(argv, tmp_path, capsys):
    """An argument the parser refuses (an unknown verb, a missing
    value, no verb) exits 1 and never fills the caller's environment from the
    app config."""
    from neptune_memory.backfill import verbs
    data = tmp_path / "crew" / "apps" / "neptune-memory" / "data"
    data.mkdir(parents=True)
    (data / "config.json").write_text(json.dumps({"graph_id": "g-cfg", "aws_profile": "prof"}))
    env = {"HOME": str(tmp_path), "KIROCREW_HOME": str(tmp_path / "crew"),
           "AWS_DEFAULT_PROFILE": "inherited"}
    before = dict(env)
    assert verbs.main(argv, environ=env) == cli.ERROR
    assert env == before


# ── the consent cause and the paused cause of the sync job ────────────────

@pytest.mark.parametrize("cause", ["no-consent", "consent-expired"])
def test_handler_names_the_consent_cause_and_the_job_files_its_own_notice(cause, capsys):
    """A missing or expired go-ahead sets ``Context.cause`` (the structured
    cause, not the printed text). Under ``--scheduled`` the handler files no
    ``consent-expired`` notice of its own: the job's ``sync-consent`` names
    how to give it again."""
    for extra, own in (((), cause == "consent-expired"), (("--scheduled",), False)):
        d, ctx = StepDeps(consent=(False, cause)), _ctx(*extra)
        assert SP.handler(ctx, deps=d, today="2026-11-25") == cli.REFUSED
        assert ctx.cause == cause and d.runs_called == []
        assert d.notes == ([("consent-expired", "consent-expired")] if own else [])
    _ok_lines(capsys)


def _job_main(monkeypatch, tmp_path, code, cause, line, *, scheduled=True):
    from neptune_memory.backfill import verbs
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")

    def handler(ctx):
        ctx.cause = cause
        print(line, file=ctx.out)
        return code
    argv = ["step", "--scope", "S-0000abcdef12"] + (["--scheduled"] if scheduled else [])
    return verbs.main(argv, environ={"NEPTUNE_GRAPH_ID": "local"}, handlers={"step": handler},
                      query=lambda c, p=None, **k: _PROJECT_ROW)


def test_scheduled_consent_refusal_exits_0_with_one_notice_a_day(monkeypatch, tmp_path):
    """Exit 2 for a missing or expired go-ahead is the job's exit 0 plus one
    ``sync-consent`` notice a day per cause, naming the command that gives it
    again; a terminal run keeps 2."""
    from neptune_memory.backfill import answers
    from neptune_memory.backfill import local_status as LS
    for _ in range(2):
        assert _job_main(monkeypatch, tmp_path, cli.REFUSED, "consent-expired",
                         answers.CONSENT_LINES["consent-expired"]) == cli.OK
    assert _job_main(monkeypatch, tmp_path, cli.REFUSED, "no-consent",
                     answers.CONSENT_LINES["no-consent"]) == cli.OK
    got = _outbox(tmp_path)
    assert [e["kind"] for e in got] == ["sync-consent", "sync-consent"]
    for e in got:
        assert "Bootstrap a project into NeptuneMemory" in e["text"] and "this project" in e["text"]
        assert "expired" in e["text"] and owner_text_ok(e["text"]), e
    att = LS.read(SCOPE)["last_sync_attempt"]
    assert (att["verb"], att["result"]) == ("step --scheduled", cli.REFUSED)
    assert _job_main(monkeypatch, tmp_path, cli.REFUSED, "consent-expired",
                     answers.CONSENT_LINES["consent-expired"], scheduled=False) == cli.REFUSED


def test_scheduled_other_refusals_still_fail(monkeypatch, tmp_path):
    """Every exit 2 that is not about the go-ahead (a project still on the
    earlier backfill, a legacy source) stays the job's failure, even when its
    printed line is the consent line: the cause decides, not the text."""
    from neptune_memory.backfill import answers
    from neptune_memory.backfill import pin as PN
    for cause, line in ((None, PN.LEGACY_LINE), (None, answers.CONSENT_LINES["no-consent"]),
                        ("something-else", PN.LEGACY_LINE)):
        assert _job_main(monkeypatch, tmp_path, cli.REFUSED, cause, line) == cli.REFUSED
    assert _outbox(tmp_path) == []


def test_owner_paused_project_is_a_quiet_scheduled_run(monkeypatch, tmp_path, capsys):
    """A project its owner paused (``local_status.set_paused``) is the
    job's exit 0 with no notice and ``last_sync_attempt`` reason ``paused by
    owner``; the real handler sets the cause before any graph read. Other
    exit-3 causes keep ``sync-held``, and a terminal run keeps 3."""
    from neptune_memory.backfill import local_status as LS
    from neptune_memory.backfill import pause, verbs
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    LS.set_paused(SCOPE, {"at": "2026-11-25T10:00:00Z", "reason": "owner"})

    def no_graph(c, p=None, **k):
        return _PROJECT_ROW
    argv = ["step", "--scope", "S-0000abcdef12"]
    for _ in range(2):
        assert verbs.main(argv + ["--scheduled"], environ={"NEPTUNE_GRAPH_ID": "local"},
                          handlers={"step": SP.handler}, query=no_graph) == cli.OK
    assert _outbox(tmp_path) == []
    att = LS.read(SCOPE)["last_sync_attempt"]
    assert (att["verb"], att["result"], att["reason"]) == (
        "step --scheduled", cli.NEEDS_PERSON, "paused by owner")
    assert LS.read(SCOPE)["last_scheduled_attempt"] == att
    assert pause.IS_PAUSED in capsys.readouterr().out
    assert verbs.main(argv, environ={"NEPTUNE_GRAPH_ID": "local"},
                      handlers={"step": SP.handler}, query=no_graph) == cli.NEEDS_PERSON
    assert LS.read(SCOPE)["last_sync_attempt"]["reason"] == cli.EXIT_MEANING[cli.NEEDS_PERSON]
    # The person's step leaves the job's record as it was.
    assert LS.read(SCOPE)["last_scheduled_attempt"] == att
    # The printed pause line without the cause (another exit-3 path) is held.
    assert _job_main(monkeypatch, tmp_path, cli.NEEDS_PERSON, None, pause.IS_PAUSED) == cli.OK
    assert [e["kind"] for e in _outbox(tmp_path)] == ["sync-held"]


def test_scheduled_signin_failure_on_the_pin_lookup_keeps_its_exit(monkeypatch, tmp_path, capsys):
    """With no selection file the scope comes from the
    pin in the graph; when that lookup itself fails on a sign-in no scope is
    known, so no notice can be filed and the job keeps exit 4 (the runbook,
    README and CHANGELOG say so). Pins the documented edge."""
    from neptune_memory.backfill import local_status as LS
    from neptune_memory.backfill import verbs
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")

    def expired(c, p=None, **k):
        raise RuntimeError("ExpiredTokenException: The security token included in the request is expired")
    assert verbs.main(["step", "--project", "pkg", "--scheduled"],
                      environ={"NEPTUNE_GRAPH_ID": "local"}, handlers={"step": lambda ctx: 0},
                      query=expired) == cli.PAUSED_SIGNIN
    assert _outbox(tmp_path) == [] and LS.read(SCOPE) is None
    assert "no project scope, so no owner notice could be filed" in capsys.readouterr().err
