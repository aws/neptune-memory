# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The v2 executor, the fetcher contract and worker-loop's executor branch (U tier).

Cases over an in-process executor: the in-memory
graph double (``test/_bf2/mem_store.MemStore``, which answers the coverage
query constants, so the real writer and the real coverage reads run), a fake
task store with the fenced update's semantics, a fake code fetcher behind the
real fetcher contract (``fetch_proc.LocalFetch`` over ``fetch_proc.Session``),
and the stub construer. Also: ``bin/neptune-memory-fetch`` run as a real
child, and the executor branch of the real ``bin/worker-loop`` with a stub
executor child (idle deadline, verdict when the child wrote none).

The real Cypher (fenced update, run-task reads, the status record) runs on
the sidecar (``test_bf2_g_exec``).
"""
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(TEST_DIR))

import neptune_memory.graph as graph  # noqa: E402
from _bf2.mem_store import BASE, MemStore  # noqa: E402
from neptune_memory.backfill import (  # noqa: E402
    _stub_construer, construal, coverage, executor as EX, faults, fetch_proc as FP, planner,
    records as R, registry, settle as ST, verdict as V,
)
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402
from neptune_memory.backfill.units import AuthExpired, Unit, UnitRef  # noqa: E402
from neptune_memory.vocab import STATUS_ACTIVE  # noqa: E402

# Lower than the tree this was ported from: its cases for source families this repository does not
# ship (Slack, document folders, code reviews) are gone.
MIN_COLLECTED = 320

PROJECT = BASE + "scope/S-proj"
HARV = BASE + "scope/S-harv"
RUN = BASE + "scope/S-run1"
REG = BASE + "entity/X-reg"
#: The source most in-process tests read: an opaque key for the doubles
#: (the fake fetcher never parses a stored command).
KEY = "code:pkg"
#: A code source as register stores it, for the tests that run the real fetch
#: process (``fetch_proc.ProcessFetch`` parses the stored command).
GH_ROOT = "github.com/example/repo"
FETCH_KEY = f"code:{GH_ROOT}"
CMD = f"neptune-memory-fetch code --branch main -- {GH_ROOT}"
RULES = construal.RULE_NO_CHOICE + "\n" + construal.RULE_ONE_DECISION
BODY = ("# pin\n```construal-rules nm-norun reason=model-prompt\n" + RULES + "\n```\n")
TAGS = {t: f"{BASE}concept/CT-{t}" for t in (
    R.TAG_UNIT, R.TAG_PASS, R.TAG_CONSTRUAL, R.TAG_CONSTRUED, R.TAG_DERIVED, R.TAG_MANIFEST)}
DEC = "DECISION: Use X? => Yes\n"


@pytest.fixture(autouse=True)
def _local(monkeypatch, tmp_path):
    # The stub construer and the fault seam are local-endpoint only; nothing
    # here reaches a graph (every read and write goes to the doubles).
    monkeypatch.setattr(graph, "_endpoint", None)
    monkeypatch.setattr(graph, "_client", None)
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:1")
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("NM_FAULT_AT", raising=False)
    monkeypatch.setattr(faults, "_fired", False)
    # requeue.main pins the sweep's own session: put the process's
    # session globals back after each test so no pin leaks into the next.
    from neptune_memory import session_identity as _si
    monkeypatch.setattr(graph, "_session_pinned", graph._session_pinned)
    monkeypatch.setattr(graph, "_session_id_cached", graph._session_id_cached)
    monkeypatch.setattr(_si, "_pinned", _si._pinned)
    for name in ("_query", "_query_write", "_raw_query"):
        monkeypatch.setattr(graph, name, lambda *a, **k: pytest.fail("touched the graph"))


# ── doubles ──────────────────────────────────────────────────────────────

def _sha(n):
    return f"{n:040x}"


class FakeCode:
    """The code fetcher's contract over a fixed commit list (oldest first)."""

    kind = "git-sha"

    def __init__(self, texts, root="pkg"):
        self.texts = list(texts)
        self.root = root
        self.source_key = f"code:{root}"
        self.fetched = []
        self.listed = 0

    def _refs(self):
        return [UnitRef(adapter="code", root_id=self.root, unit_id=_sha(i + 1), rev=_sha(i + 1))
                for i in range(len(self.texts))]

    def list_units(self, wm=None, horizon_us=None):
        self.listed += 1
        refs = self._refs()
        if wm:
            ids = [r.unit_id for r in refs]
            refs = refs[ids.index(wm) + 1:]
        return refs

    def canonical_url(self, ref):
        return f"https://code.example/{self.root}/commit/{ref.unit_id}"

    def fetch_unit(self, ref):
        self.fetched.append(ref.unit_id)
        i = int(ref.unit_id, 16) - 1
        return Unit(ref=ref, canonical_url=self.canonical_url(ref),
                    title=f"{self.root}: change {i + 1}", body=f"c{i + 1}\n{self.texts[i]}",
                    complete=True)

    def newest_change(self):
        return _sha(len(self.texts))

    def is_ancestor(self, a, b):
        return int(a, 16) <= int(b, 16)


class Tasks:
    """The task side of the graph: the fenced update's CAS and the task read."""

    def __init__(self):
        self.rows = {}
        self.updates = []
        self.order = []
        self.lose_after = None  # updates after which the lease is lost

    def add(self, role, *, gen=1, claimed=None, status=STATUS_ACTIVE, key=KEY, run=RUN,
            tid=None, claimed_at="2026-11-02T10:00:00Z", modified=None):
        tid = tid or BASE + planner.task_id(run, key, role)
        self.rows[tid] = {"id": tid, "title": planner.title(role, key), "status": status,
                          "dispatch_gen": gen, "claimed_gen": gen if claimed is None else claimed,
                          "outcome": "", "run": run, "run_label": "run:pin:initial",
                          "project": PROJECT, "claimed_at": claimed_at,
                          "modified": modified or EX._now_iso()}
        return tid

    def update(self, tid, *, gen, status, outcome):
        self.order.append(("update", status))
        row = self.rows.get(tid)
        if self.lose_after is not None and len(self.updates) >= self.lose_after:
            row["dispatch_gen"] = gen + 1
        if not row or row["status"] != STATUS_ACTIVE or row["dispatch_gen"] != gen \
                or row["claimed_gen"] != gen:
            return []
        self.updates.append((status, outcome))
        row["outcome"] = outcome
        row["modified"] = EX._now_iso()
        if status:
            row["status"] = f"http://aws.amazon.com/neptune/memory/vocab#status-{status}"
        return [{"id": tid}]


class Deps(EX.Deps):
    def __init__(self, store, tasks, fetcher, *, session="session/s-abc", entry=None,
                 pin_body=BODY, v2=True, construer=None):
        self.s = store
        self.t = tasks
        self.f = fetcher
        self.sess = session
        self.entry = entry or {"_iri": REG, "source_key": KEY, "adapter": "code",
                               "root_id": "pkg", "enabled": True, "disabled": "none",
                               "watermark": None, "watermark_kind": "git-sha",
                               "fetch_command": CMD, "contract": 2}
        self.pin_body = pin_body
        self.v2 = v2
        self.construer_obj = construer
        self.log = []
        self.settles = []
        self.cas = []
        self.fetch_clients = []
        self.settle_kw = []

    def session(self):
        self.log.append("session")
        return self.sess

    def resolve(self, node_id):
        return node_id if node_id.startswith("http") else BASE + node_id

    def read(self, cypher, params):
        self.log.append("read")
        if cypher == EX._TASK:
            row = self.t.rows.get(params["tid"])
            return [dict(row)] if row else []
        if cypher == EX._PIN_BODY:
            return [{"body": self.pin_body}]
        if cypher == EX._COMPETITORS:
            return [{"id": r["id"], "claimed_at": r["claimed_at"], "modified": r["modified"]}
                    for r in self.t.rows.values()
                    if r["title"] == params["title"] and r["status"] == STATUS_ACTIVE]
        return self.s.read(cypher, params)

    def update(self, task_iri, *, gen, status, outcome):
        return self.t.update(task_iri, gen=gen, status=status, outcome=outcome)

    def pin(self, project):
        return SimpleNamespace(pinned=True, v2=self.v2, version_id="procedure/PR-x/v/1")

    def registry(self, project):
        return registry.Registry(sources=[self.entry])

    def tags(self):
        return TAGS

    def harvested(self, project):
        return HARV

    def store(self):
        return self.s

    def construer(self):
        if isinstance(self.construer_obj, Exception):
            raise self.construer_obj
        return self.construer_obj or _stub_construer.StubConstruer("fixed")

    def fetch(self, entry):
        c = FP.LocalFetch(FP.Session(self.f, "code"))
        self.fetch_clients.append(c)
        return c

    def repo(self, entry):
        return self.f

    def evidence(self, project, entry):
        return coverage.source_evidence(self.s.read, self.s.load_json, self.s.resolve, project,
                                        entry)

    def advance(self, project, entry, expected, new, repo):
        self.cas.append((expected, new))
        entry["watermark"] = new
        self.s.influenced.setdefault(entry["_iri"], []).append(
            coverage.GATE_SUMMARY + entry["source_key"])
        return 1

    def settle(self, project, *, run_scope, run_key, source, paused=None, **kw):
        self.settles.append((source, run_key, paused))
        self.settle_kw.append(kw)  # skipped / skipped_count when units were skipped

    def version(self):
        return "9.9.9"

    def host(self):
        return "h-1"


def _store():
    s = MemStore()
    proj = s.add_scope("scope/S-proj")
    s.add_scope("scope/S-harv", proj)
    s.add_scope("scope/S-run1")
    s.context[RUN] = PROJECT
    s.plant("entity/X-reg", "SourceRegistration")
    for iri in TAGS.values():
        s.plant(iri, "Concept")
    return s


def _env(texts=(DEC, "no decision\n", DEC), **kw):
    s, t = _store(), Tasks()
    return s, t, FakeCode(texts), kw


def _run(s, t, f, role="work", tmp=None, **kw):
    tid = t.add(role) if not any(r["title"] == planner.title(role, KEY)
                                 for r in t.rows.values()) else \
        next(r["id"] for r in t.rows.values() if r["title"] == planner.title(role, KEY))
    d = Deps(s, t, f, **kw)
    out = io.StringIO()
    ex = EX.Executor(tid, deps=d, cwd=tmp, heartbeat_s=3600, out=out)
    return ex.run(), d, ex


# ── session, task identity ──────────────────────────────────────

def test_executor_resolves_session_first(tmp_path):
    s, t, f, _ = _env()
    res, d, _ = _run(s, t, f, tmp=tmp_path)
    assert d.log[0] == "session"
    assert res.status == "done"


def test_no_session_fails_config_zero_writes(tmp_path):
    s, t, f, _ = _env()
    res, d, _ = _run(s, t, f, tmp=tmp_path, session=None)
    assert (res.status, res.cls) == ("failed", V.CONFIG)
    assert s.calls == [] and f.listed == 0
    assert t.updates[-1][1].startswith("[config] ") and owner_text_ok(res.reason)


def test_forged_task_refused(tmp_path):
    s, t, f, _ = _env()
    tid = t.add("work", tid=BASE + "task/T-0000000000f0")
    d = Deps(s, t, f)
    res = EX.Executor(tid, deps=d, cwd=tmp_path, heartbeat_s=3600).run()
    assert (res.status, res.cls) == ("failed", V.CONFIG)
    assert f.listed == 0 and s.calls == [] and d.settles == []


def test_not_claimed_for_this_gen_writes_nothing(tmp_path):
    # The generation moved: the task is another attempt's, so this one has
    # lost its lease (exit 3, lease_lost) and worker-loop writes nothing
    # either.
    s, t, f, _ = _env()
    tid = t.add("work", gen=2, claimed=1)
    res = EX.Executor(tid, deps=Deps(s, t, f), cwd=tmp_path, heartbeat_s=3600).run()
    assert res.code == 3 and res.lease_lost and t.updates == [] and f.listed == 0


@pytest.mark.parametrize("status", ["backlog", "blocked"])
def test_task_no_longer_running_is_lease_lost(tmp_path, status):
    from neptune_memory import vocab
    s, t, f, _ = _env()
    tid = t.add("work", status=getattr(vocab, "STATUS_" + status.upper()))
    res = EX.Executor(tid, deps=Deps(s, t, f), cwd=tmp_path, heartbeat_s=3600).run()
    assert res.code == 3 and res.lease_lost and t.updates == [] and f.listed == 0


def test_malformed_generation_is_exit_1(tmp_path):
    s, t, f, _ = _env()
    tid = t.add("work", gen=0, claimed=0)
    res = EX.Executor(tid, deps=Deps(s, t, f), cwd=tmp_path, heartbeat_s=3600).run()
    assert res.code == 1 and not res.lease_lost and t.updates == []


def test_audit_off_logs_warning(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("NEPTUNE_MEMORY_AUDIT", "0")
    s, t, f, _ = _env()
    _run(s, t, f, tmp=tmp_path)
    assert capsys.readouterr().err.count("NM-BACKFILL WARN cause=audit-off") == 1


# ── work ─────────────────────────────────────────────────────────────────

def test_work_writes_manifest_then_units_and_marks_done(tmp_path):
    s, t, f, _ = _env()
    res, d, _ = _run(s, t, f, tmp=tmp_path)
    assert (res.status, res.code, res.reason) == ("done", 0, "read 3 of 3 items")
    names = [c[0] for c in s.calls]
    manifest = R.manifest_id(RUN, KEY)
    creates = [c[1]["@id"] for c in s.calls if c[0] == "CreateEntity"]
    assert creates[0] == BASE + manifest  # the manifest record before any unit
    assert len(s.of_type("Decision")) == 2 and "DecisionCreate" in names
    assert t.updates[-1] == ("done", "read 3 of 3 items")
    ev = coverage.source_evidence(s.read, s.load_json, s.resolve, PROJECT, d.entry)
    assert len(ev.covered) == 3


def test_work_resume_reads_manifest_never_lists_again(tmp_path):
    s, t, f, _ = _env()
    t.lose_after = None
    _run(s, t, f, tmp=tmp_path)
    assert f.listed == 1
    row = next(iter(t.rows.values()))
    row.update(status=STATUS_ACTIVE, dispatch_gen=2, claimed_gen=2)
    f.fetched.clear()
    res, d, _ = _run(s, t, f, tmp=tmp_path)
    assert res.status == "done"
    assert f.listed == 1  # A requeued attempt reads the manifest
    assert f.fetched == []  # every unit is covered: nothing is fetched again


class _ProgressCode(FakeCode):
    """A fetcher with the ``on_progress`` hook the github fetcher has; each fetch touches progress once, as a rate wait does."""

    def __init__(self, texts, tmp):
        super().__init__(texts)
        self.on_progress = None
        self.fail = None
        self.tmp = tmp
        self.hooked = []

    def fetch_unit(self, ref):
        if ref.unit_id == self.fail:
            raise TimeoutError("did not answer")
        p = self.tmp / EX.PROGRESS_FILE
        if p.exists():
            p.unlink()
        hook = self.on_progress
        if hook is not None:
            hook()
        self.hooked.append((hook, p.exists()))
        return super().fetch_unit(ref)


def test_resume_from_the_manifest_keeps_fetch_progress_alive(tmp_path):
    """A fetch-time wait: an attempt that reuses the run's manifest lists
    nothing, yet its fetcher's progress hook is the executor's alive() during
    fetch and a touch then writes the executor's progress file (pinned until
    now only by source order)."""
    s, t = _store(), Tasks()
    f = _ProgressCode((DEC, "no decision\n", DEC), tmp_path)
    f.fail = _sha(2)
    res, _d, _ = _run(s, t, f, tmp=tmp_path)
    assert res.status != "done" and f.listed == 1 and f.fetched == [_sha(1)]
    row = next(iter(t.rows.values()))
    row.update(status=STATUS_ACTIVE, dispatch_gen=2, claimed_gen=2)
    f.fail, f.on_progress, f.fetched, f.hooked = None, None, [], []
    res, _d, ex = _run(s, t, f, tmp=tmp_path)
    assert ex._had_manifest is True and f.listed == 1  # Not listed again
    # Attempt 1 construed nothing before its stop (the writer batches), so
    # every unit is fetched again; each fetch's touch reached alive().
    assert res.status == "done" and f.fetched == [_sha(1), _sha(2), _sha(3)]
    assert f.hooked == [(ex.alive, True)] * 3


def test_replay_zero_construer_calls_zero_creates(tmp_path):
    s, t, f, _ = _env()
    log = tmp_path / "c.jsonl"
    stub = _stub_construer.StubConstruer("fixed", log_path=str(log))
    _run(s, t, f, tmp=tmp_path, construer=stub)
    calls = len(log.read_text().splitlines())
    nodes = len(s.nodes)
    row = next(iter(t.rows.values()))
    row.update(status=STATUS_ACTIVE, dispatch_gen=2, claimed_gen=2)
    _run(s, t, f, tmp=tmp_path, construer=stub)
    assert len(log.read_text().splitlines()) == calls and len(s.nodes) == nodes


def test_resume_after_crash_mid_batch_writes_only_missing(tmp_path, monkeypatch):
    s, t, f, _ = _env()
    monkeypatch.setenv("NM_FAULT_AT", "before_construed_stamp")
    monkeypatch.setenv("NM_FAULT_MODE", "exit")
    with pytest.raises(SystemExit):
        _run(s, t, f, tmp=tmp_path)
    monkeypatch.delenv("NM_FAULT_AT")
    row = next(iter(t.rows.values()))
    row.update(status=STATUS_ACTIVE, dispatch_gen=2, claimed_gen=2)
    res, d, _ = _run(s, t, f, tmp=tmp_path)
    assert res.status == "done"
    assert len(s.of_type("Decision")) == 2  # one Decision per decided unit, no duplicate


def test_requeued_attempt_makes_the_decision_a_died_attempt_left_out(tmp_path, monkeypatch,
                                                                       capsys):
    """An attempt that died between the
    resolve and DecisionCreate leaves the Issue resolved with no Decision. An
    attempt with gen 1 that finds one still waits one requeue, and the worker
    log names the item and why; the requeued attempt (gen 2) makes the
    Decision and the stamp, and every item is covered. Before the fix the
    executor never set ``token_requeued``, so every attempt waited."""
    s, t, f, _ = _env()
    monkeypatch.setenv("NM_FAULT_AT", "after_resolve:1")
    monkeypatch.setenv("NM_FAULT_MODE", "exit")
    with pytest.raises(SystemExit):
        _run(s, t, f, tmp=tmp_path)
    monkeypatch.delenv("NM_FAULT_AT")
    assert len(s.of_type("Issue")) == 1 and s.of_type("Decision") == {}
    capsys.readouterr()
    # Not safe: an attempt with gen 1 cannot tell a dead resolver from one
    # about to create the Decision.
    res, d, _ = _run(s, t, f, tmp=tmp_path)
    assert (res.status, res.cls) == ("blocked", V.TRANSIENT) and res.covered == 2
    assert len(s.of_type("Decision")) == 1  # the other decided unit's, not the waiting one's
    err = capsys.readouterr().err
    waits = [ln for ln in err.splitlines() if ln.startswith("[bf2-exec] not saved yet: ")]
    assert len(waits) == 1 and "TokenLost: code:pkg" in waits[0] \
        and waits[0].endswith(": decision-token"), err
    # The requeue: gen 2 holds the lease, gen 1 can no longer write.
    row = next(iter(t.rows.values()))
    row.update(status=STATUS_ACTIVE, dispatch_gen=2, claimed_gen=2)
    res, d, _ = _run(s, t, f, tmp=tmp_path)
    assert res.status == "done" and res.covered == res.units == 3, res
    assert len(s.of_type("Decision")) == 2  # one per decided unit, no duplicate
    assert "not saved yet" not in capsys.readouterr().err
    ev = d.evidence(PROJECT, d.entry)
    assert len(ev.covered) == 3


def test_stale_attempt_decision_is_fenced_and_the_requeue_makes_one(tmp_path):
    """The died-attempt case with the attempt fence modelled in the store: a gen-1
    writer that resolved the Issue stalls, the task is requeued and claimed
    at gen 2, and the gen-1 DecisionCreate then runs. Its guard runs after
    the gen-2 Claim, so it raises LeaseLost and writes no Decision; the gen-2
    attempt makes exactly one Decision for that Issue."""
    s, t, f, _ = _env()
    s.fence = t.rows
    real = s.decision_create

    def requeued_before_the_write(*a, **kw):
        # The stall: the requeue sweep and the next Claim land between this
        # attempt's resolve and its DecisionCreate.
        if not getattr(requeued_before_the_write, "moved", False):
            requeued_before_the_write.moved = True
            next(iter(t.rows.values())).update(dispatch_gen=2, claimed_gen=2)
        return real(*a, **kw)

    s.decision_create = requeued_before_the_write
    res, _, _ = _run(s, t, f, tmp=tmp_path)
    assert res.lease_lost and res.code == 3, res
    assert s.of_type("Decision") == {}
    assert s.tool_names().count("DecisionCreate") == 1  # tried, and refused
    [issue] = s.of_type("Issue")
    s.decision_create = real
    res, _, _ = _run(s, t, f, tmp=tmp_path)
    assert res.status == "done" and res.covered == res.units == 3, res
    on_issue = [n for n in s.of_type("Decision").values()
                if n["edges"]["memory:rationaleIn"] == [issue]]
    assert len(on_issue) == 1
    assert len(s.of_type("Decision")) == 2  # one per decided unit, no duplicate


def test_blocked_unit_transient_blocks_work_no_settle(tmp_path):
    s, t, f, _ = _env()
    real = s.create

    def flaky(doc):
        if doc["@type"] == "memory:Resource" and "change 2" in str(doc.get("dcterms:title")):
            raise RuntimeError("throttled")
        return real(doc)
    s.create = flaky
    res, d, _ = _run(s, t, f, tmp=tmp_path)
    assert (res.status, res.cls) == ("blocked", V.TRANSIENT)
    assert t.updates[-1][1].startswith("[transient ") and d.settles == []
    assert owner_text_ok(res.reason)


def test_not_saved_lines_are_capped_per_attempt(tmp_path, capsys):
    """One worker-log line per item blocked [transient], at most
    SKIPPED_RECORDED per attempt across batches, then one line with the rest
    counted (as the needs-a-person lines are cut)."""
    n = EX.SKIPPED_RECORDED + 3
    s, t, f, _ = _env(texts=("no decision\n",) * n)
    real = s.create

    def throttled(doc):
        if doc["@type"] == "memory:Resource" and ": change " in str(doc.get("dcterms:title")):
            raise RuntimeError("throttled")
        return real(doc)
    s.create = throttled
    res, _, _ = _run(s, t, f, tmp=tmp_path)
    assert (res.status, res.cls) == ("blocked", V.TRANSIENT) and res.units == n
    lines = [ln for ln in capsys.readouterr().err.splitlines()
             if ln.startswith("[bf2-exec] not saved yet: ")]
    assert len(lines) == EX.SKIPPED_RECORDED + 1, lines
    assert lines[-1] == "[bf2-exec] not saved yet: ... and 3 more"
    assert all("code:pkg" in ln for ln in lines[:-1]), lines


def test_executor_blocks_without_construal_rules(tmp_path):
    s, t, f, _ = _env()
    log = tmp_path / "c.jsonl"
    stub = _stub_construer.StubConstruer("fixed", log_path=str(log))
    res, d, _ = _run(s, t, f, tmp=tmp_path, pin_body="# pin without rules\n", construer=stub)
    assert (res.status, res.cls) == ("blocked", V.CONFIG)
    assert not log.exists() and f.listed == 0
    assert d.settles and d.settles[0][0] == KEY


def test_legacy_pin_blocks_config(tmp_path):
    s, t, f, _ = _env()
    res, d, _ = _run(s, t, f, tmp=tmp_path, v2=False)
    assert (res.status, res.cls) == ("blocked", V.CONFIG) and f.listed == 0


def test_access_denied_is_config_not_auth(tmp_path):
    s, t, f, _ = _env()
    exc = construal.ConstruerUnavailable("construer-not-allowed", "denied", "x")
    res, d, _ = _run(s, t, f, tmp=tmp_path, construer=exc)
    assert (res.status, res.cls, res.reason) == ("blocked", V.CONFIG, EX.NOT_PERMITTED)
    assert res.code != 4


def test_git255_auth_blocks_only_that_source_exit4(tmp_path):
    s, t, f, _ = _env()

    def denied(wm=None, horizon_us=None):
        raise AuthExpired("git-ssh", KEY, "Permission denied (publickey)")
    f.list_units = denied
    res, d, _ = _run(s, t, f, tmp=tmp_path)
    assert (res.status, res.cls, res.code) == ("blocked", V.AUTH, 4)
    assert t.updates[-1][1] == "[auth] " + EX.SIGN_IN["git-ssh"]


def test_fetch_refused_blocks_config_and_settles(tmp_path):
    s, t, f, _ = _env()

    class Refusing:
        def list(self, *a):
            raise FP.FetchProblem("refused", "not canonical")

        def close(self):
            pass

    d = Deps(s, t, f)
    d.fetch = lambda entry: Refusing()
    tid = t.add("work")
    res = EX.Executor(tid, deps=d, cwd=tmp_path, heartbeat_s=3600).run()
    assert (res.status, res.cls) == ("blocked", V.CONFIG) and d.settles
    assert owner_text_ok(res.reason)


# ── single writer ─────────────────────────────────────────────────

def test_tiebreak_lowest_claimed_at_then_id(tmp_path):
    s, t, f, _ = _env()
    me = t.add("work")
    other = BASE + "task/T-0000000000f1"
    t.rows[other] = dict(t.rows[me], id=other, claimed_at="2026-11-02T09:00:00Z")
    res = EX.Executor(me, deps=Deps(s, t, f), cwd=tmp_path, heartbeat_s=3600).run()
    assert (res.status, res.cls, res.reason) == ("blocked", V.TRANSIENT, EX.OTHER_RUN)
    assert f.listed == 0


def test_tiebreak_ignores_stale_heartbeat(tmp_path):
    s, t, f, _ = _env()
    me = t.add("work")
    other = BASE + "task/T-0000000000f1"
    t.rows[other] = dict(t.rows[me], id=other, claimed_at="2026-11-02T09:00:00Z",
                         modified="2026-11-01T00:00:00Z")
    res = EX.Executor(me, deps=Deps(s, t, f), cwd=tmp_path, heartbeat_s=3600).run()
    assert res.status == "done"


# ── heartbeat and lease ────────────────────────────────────────

def test_fenced_update_zero_rows_means_lease_lost(tmp_path):
    s, t, f, _ = _env(texts=[DEC] * 30)
    tid = t.add("work")
    d = Deps(s, t, f)
    ex = EX.Executor(tid, deps=d, cwd=tmp_path, heartbeat_s=3600)
    real = d.f.fetch_unit
    calls = {"n": 0}

    def fetch_then_lose(ref):
        calls["n"] += 1
        if calls["n"] == 12:  # the end of the first batch: a reaper moved the gen
            t.rows[tid]["dispatch_gen"] = 2
            ex.hb.beat()
        return real(ref)
    d.f.fetch_unit = fetch_then_lose
    writes = len(s.calls)
    res = ex.run()
    assert res.lease_lost and res.code == 3
    assert all(st is None for st, _ in t.updates)  # no terminal update
    after = [c for c in s.calls[writes:] if c[0] == "CreateEntity"]
    assert calls["n"] == 12  # the second batch was never fetched
    assert len(after) > 0  # the first batch, guarded by the lease check, before the loss


def test_heartbeat_joined_before_terminal(tmp_path):
    s, t, f, _ = _env()
    tid = t.add("work")
    d = Deps(s, t, f)
    ex = EX.Executor(tid, deps=d, cwd=tmp_path, heartbeat_s=3600)
    res = ex.run()
    assert res.status == "done" and ex.hb.joined
    with pytest.raises(RuntimeError):
        ex.hb.beat()
    assert t.order[-1] == ("update", "done")


def test_heartbeat_text_grammar_and_progress_file(tmp_path):
    text = EX.heartbeat_text("h-1", "9.9.9", "write", 2, 5, "2026-11-02T10:00:00Z", 3)
    assert text == "[running] host=h-1 v=9.9.9 2/5 t0=2026-11-02T10:00:00Z pg=3"
    assert V._HEARTBEAT.match(text)
    assert EX.heartbeat_text("h", "v", "list", 0, 0, "t", None) == "[running] host=h v=v list 0/0 t0=t"
    s, t, f, _ = _env()
    _run(s, t, f, tmp=tmp_path)
    assert (tmp_path / EX.PROGRESS_FILE).exists()


def test_host_id_made_once_0600(tmp_path):
    a = EX.host_id(tmp_path)
    assert a == EX.host_id(tmp_path)
    p = tmp_path / ".local/share/neptune-memory/host-id"
    assert (p.stat().st_mode & 0o777) == 0o600


# ── gate ───────────────────────────────────────────────────────

def test_gate_advances_watermark_and_settles(tmp_path):
    s, t, f, _ = _env()
    _run(s, t, f, tmp=tmp_path)
    res, d, _ = _run(s, t, f, role="gate", tmp=tmp_path)
    assert (res.status, res.code) == ("done", 0)
    assert d.cas == [(None, _sha(3))]
    assert d.settles == [(KEY, "initial", None)]
    assert t.updates[-1][1].startswith(f"watermark None -> {_sha(3)}")


def test_gate_first_missing_blocks_transient_no_cas(tmp_path, monkeypatch):
    s, t, f, _ = _env()
    real = s.create

    def flaky(doc):
        if "change 1" in str(doc.get("dcterms:title")):
            raise RuntimeError("throttled")
        return real(doc)
    s.create = flaky
    _run(s, t, f, tmp=tmp_path)
    s.create = real
    res, d, _ = _run(s, t, f, role="gate", tmp=tmp_path)
    assert (res.status, res.cls) == ("blocked", V.TRANSIENT) and d.cas == []
    assert d.settles


@pytest.mark.parametrize("point", ["before_cas", "after_cas"])
def test_gate_cas_crash_points_then_replay_converges(tmp_path, monkeypatch, point):
    s, t, f, _ = _env()
    _run(s, t, f, tmp=tmp_path)
    monkeypatch.setenv("NM_FAULT_AT", point)
    monkeypatch.setenv("NM_FAULT_MODE", "exit")
    gate = t.add("gate")
    d = Deps(s, t, f)
    with pytest.raises(SystemExit):
        EX.Executor(gate, deps=d, cwd=tmp_path, heartbeat_s=3600).run()
    monkeypatch.delenv("NM_FAULT_AT")
    monkeypatch.setattr(faults, "_fired", False)
    t.rows[gate].update(dispatch_gen=2, claimed_gen=2)
    d2 = Deps(s, t, f, entry=d.entry)
    res = EX.Executor(gate, deps=d2, cwd=tmp_path, heartbeat_s=3600).run()
    assert res.status == "done" and d.entry["watermark"] == _sha(3)
    # before_cas: the CAS runs once, on the replay; after_cas: it already ran,
    # and the replay finds nothing left to move.
    assert len(d.cas) + len(d2.cas) == 1


# ── result line ─────────────────────────────────────────────────────────

def test_result_line_is_last_stdout_line(tmp_path, monkeypatch):
    s, t, f, _ = _env()
    t.add("work")
    out = io.StringIO()
    d = Deps(s, t, f)
    monkeypatch.setattr(EX, "Deps", lambda: d)
    tid = next(iter(t.rows))
    code = EX.main(["--task", tid], deps=d, out=out)
    last = out.getvalue().strip().splitlines()[-1]
    assert last.startswith(EX.RESULT_PREFIX) and code == 0
    assert json.loads(last[len(EX.RESULT_PREFIX):])["status"] == "done"


def test_needs_person_names_the_first_held_item_and_why():
    """A work task that said only "1 of 11245 items need a person before
    they can be saved" left the owner nothing to act on; the outcome names the
    first one and the first sentence of its reason, so status can say what to
    fix."""
    from neptune_memory.backfill import writer as W
    held = [W.WriteBlocked("github:valkey-io/valkey:pr/1234", "body-changed",
                           W.BODY_CHANGED, "config"),
            W.WriteBlocked("github:valkey-io/valkey:pr/99", "torn", W.DAMAGED_ITEM, "config")]
    tail = EX.first_held(held)
    assert tail == ("; the first is github:valkey-io/valkey:pr/1234: a newer copy of this item "
                    "has the same version but different text, so it was not saved")
    line = EX.NEEDS_PERSON.format(b=2, n=11245) + tail
    assert owner_text_ok(line)
    # A key that would not pass the owner check, or none: the count alone.
    assert EX.first_held([W.WriteBlocked("code:x:R-0000abcdef12", "torn", W.DAMAGED_ITEM,
                                         "config")]) == ""
    assert EX.first_held([]) == ""


def test_the_first_held_item_never_pushes_the_outcome_past_its_bound():
    """An item key can be a 400-character URL; the outcome is cut
    at OUTCOME_BYTES, so the key is named only up to FIRST_HELD_KEY_MAX and
    the skipped count comes before it."""
    from neptune_memory.backfill import writer as W
    long_key = "github:https://docs.example/" + "a" * 372
    assert len(long_key) == 400
    held = [W.WriteBlocked(long_key, "torn", W.DAMAGED_ITEM, "config")]
    assert EX.first_held(held) == ""
    ok_key = "github:https://docs.example/" + "b" * 92
    assert len(ok_key) == EX.FIRST_HELD_KEY_MAX
    tail = EX.first_held([W.WriteBlocked(ok_key, "torn", W.DAMAGED_ITEM, "config")])
    assert tail.startswith(f"; the first is {ok_key}: ")
    more = "; skipped 12 the assistant could not read"
    line = EX._cut(EX.NEEDS_PERSON.format(b=1, n=11245) + more + tail)
    assert more in line and len(line.encode()) <= EX.OUTCOME_BYTES and owner_text_ok(line)
    # A name with more capitals or digits keeps its case; a plain word is
    # lowered.
    class B:
        unit_key = "github:valkey-io/valkey:pr/7"
        owner_line = "GitHub refused the read. More words."
    assert EX.first_held([B()]).endswith(": GitHub refused the read")
    B.owner_line = "AWS refused the read."
    assert EX.first_held([B()]).endswith(": AWS refused the read")
    B.owner_line = "The item is torn. More."
    assert EX.first_held([B()]).endswith(": the item is torn")


def test_a_torn_item_is_named_first_and_even_behind_a_long_key():
    """Status knows a torn item (no repair, no Retry) only by
    writer.DAMAGED_ITEM in the outcome, so the needs-a-person tail names a
    damaged item before any other held item, and says why even when its key
    is too long to name (first_held alone gives "" there)."""
    from neptune_memory.backfill import writer as W
    body = W.WriteBlocked("github:valkey-io/valkey:pr/1234", "body-changed", W.BODY_CHANGED,
                          "config")
    torn = W.WriteBlocked("github:valkey-io/valkey:pr/99", "torn", W.DAMAGED_ITEM, "config")
    assert EX.held_tail([body, torn]) == EX.first_held([torn])
    assert EX.held_tail([body]) == EX.first_held([body])
    long_torn = W.WriteBlocked("github:https://docs.example/" + "a" * 372, "torn",
                               W.DAMAGED_ITEM, "config")
    assert EX.first_held([long_torn]) == ""
    tail = EX.held_tail([long_torn])
    assert tail == ("; the first of them: a record of this item was left half written, so it "
                    "is not counted as read")
    line = EX._cut(EX.NEEDS_PERSON.format(b=1, n=5) + tail)
    assert owner_text_ok(line) and len(line.encode()) <= EX.OUTCOME_BYTES
    assert EX.held_tail([]) == ""


def test_owner_lines_plain():
    for line in (EX.NO_SESSION, EX.NOT_V2, EX.NO_RULES, EX.NO_SOURCE, EX.OTHER_RUN,
                 EX.NO_LIST, EX.NOT_PERMITTED, EX.NO_MODEL, EX.STOPPED, EX.SIGN_IN_OTHER,
                 EX.READ_DONE.format(k=1, n=2), EX.NOT_SAVED.format(b=1, n=2),
                 EX.NEEDS_PERSON.format(b=1, n=2), *EX.SIGN_IN.values()):
        assert owner_text_ok(line), line


# ── the fetcher contract ──────────────────────────────────────────

def test_argv_for_maps_only_argv0_to_this_checkout(tmp_path):
    argv = FP.argv_for(CMD, root=tmp_path)
    assert argv[0] == str(tmp_path / "bin" / "neptune-memory-fetch")
    assert " ".join(["neptune-memory-fetch", *argv[1:]]) == CMD
    with pytest.raises(FP.FetchProblem):
        FP.argv_for("git clone x && git log")


def test_process_fetch_popen_argv_and_scrubbed_env(tmp_path):
    seen = {}

    class Proc:
        def __init__(self, argv, **kw):
            seen.update(argv=argv, **kw)
            self.stdin = io.StringIO()
            self.stdout = io.StringIO(json.dumps({"k": "listed", "head": None}) + "\n")

        def wait(self, timeout=None):
            return 0

    env = {"NM_BF2_FENCE": "1", "NEPTUNE_TASK_ID": "t", "NEPTUNE_GRAPH_ID": "g", "PATH": "/bin"}
    pf = FP.ProcessFetch(CMD, FETCH_KEY, root=tmp_path, popen=Proc, environ=env)
    listing = pf.list(None, None)
    assert listing.refs == []
    assert seen["argv"][0] == str(tmp_path / "bin" / "neptune-memory-fetch")
    assert seen["shell"] is False
    assert set(seen["env"]) == {"PATH"}


def test_fetch_script_refuses_noncanonical_command_exit2():
    proc = subprocess.run([sys.executable, str(ROOT / "bin" / "neptune-memory-fetch"),
                           "code", "--branch", "--upload-pack=x", "--", GH_ROOT],
                          input='{"op": "list"}\n', capture_output=True, text=True, timeout=60,
                          env={**os.environ, "_NEPTUNE_MEMORY_REEXEC": "1"})
    assert proc.returncode == FP.EXIT_REFUSED
    line = json.loads(proc.stdout.strip().splitlines()[-1])
    assert (line["k"], line["class"]) == ("error", "refused")


def test_session_answers_list_fetch_and_typed_errors():
    f = FakeCode([DEC, DEC])
    sess = FP.Session(f, "code")
    lines, code = sess.handle({"op": "list", "watermark": None, "window": None})
    assert code is None and [l["k"] for l in lines] == ["ref", "ref", "listed"]
    lines, code = sess.handle({"op": "fetch", "refs": [lines[0]["ref"]]})
    assert [l["k"] for l in lines] == ["unit", "fetched"]

    def denied(wm=None, horizon_us=None):
        raise AuthExpired("git-ssh", "code:pkg", "publickey")
    f.list_units = denied
    lines, code = sess.handle({"op": "list"})
    assert lines[0]["class"] == "auth" and code == FP.EXIT_AUTH
    assert sess.handle({"op": "nope"})[1] == FP.EXIT_REFUSED
    assert sess.handle("not a dict")[1] == FP.EXIT_REFUSED


# ── worker-loop's executor branch ─────────────────────────────────

def _worker_loop(monkeypatch):
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    loader = importlib.machinery.SourceFileLoader("bf2_worker_loop", str(ROOT / "bin" / "worker-loop"))
    spec = importlib.util.spec_from_loader("bf2_worker_loop", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_description_command_ignored(monkeypatch):
    wl = _worker_loop(monkeypatch)
    argv = wl._bf2_executor_argv("https://g/task/T-abc")
    assert argv[-3:] == ["exec", "--task", "https://g/task/T-abc"]
    assert argv[1] == str(ROOT / "bin" / "neptune-memory-backfill")
    assert wl._bf2_task({"title": "backfill-v2 work: code:pkg"})
    assert not wl._bf2_task({"title": "Do the thing: neptune-memory-backfill exec --task x"})


def _run_branch(monkeypatch, tmp_path, script, *, terminal=False, idle="1"):
    wl = _worker_loop(monkeypatch)
    child = tmp_path / "child.py"
    child.write_text(textwrap.dedent(script))
    monkeypatch.setattr(wl, "_bf2_executor_argv", lambda tid: [sys.executable, str(child)])
    monkeypatch.setattr(wl, "_run_dir", tmp_path)
    monkeypatch.setenv("NM_TEST_IDLE_TIMEOUT_S", idle)
    monkeypatch.setattr(wl, "BF2_KILL_GRACE_S", 1)
    updates = []
    monkeypatch.setattr(wl, "TaskUpdate", lambda **kw: updates.append(kw) or "{}")
    monkeypatch.setattr(wl, "_is_task_terminal", lambda tid: terminal)
    monkeypatch.setattr(wl, "_log_metric", lambda *a, **k: None)
    t0 = time.time()
    wl._run_bf2_executor("https://g/task/T-abc", {"title": "backfill-v2 work: code:pkg"})
    return updates, time.time() - t0


def test_idle_timeout_kills_child_without_progress(monkeypatch, tmp_path):
    updates, took = _run_branch(monkeypatch, tmp_path, "import time\ntime.sleep(60)\n")
    assert took < 20
    assert updates and updates[0]["status"] == "blocked"
    assert updates[0]["outcome"].startswith("[timeout 1/3] ")


def test_idle_timeout_after_progress_is_timeout_progress(monkeypatch, tmp_path):
    script = """
        import pathlib, time
        p = pathlib.Path('neptune-memory-state'); p.mkdir(exist_ok=True)
        (p / 'bf2-progress').write_text('x')
        time.sleep(60)
    """
    updates, _ = _run_branch(monkeypatch, tmp_path, script, idle="2")
    assert updates[0]["outcome"].startswith("[timeout-progress ")


@pytest.mark.parametrize("lines,prefix", [
    # The executor's startup / listing touches (k/N 0/0): a run that listed
    # nothing was [timeout-progress] before; nothing was covered.
    (["1.0 0/0", "2.0 0/0"], "[timeout 1/3] "),
    # alive() keeps k: the same count again is not progress either.
    (["1.0 0/0", "2.0 4/9", "3.0 4/9"], "[timeout-progress "),
    (["1.0 3/9", "2.0 3/9"], "[timeout-progress "),
    (["1.0 0/0", "2.0 0/9"], "[timeout 1/3] "),
])
def test_only_a_count_that_advances_is_progress(monkeypatch, tmp_path, lines, prefix):
    """worker-loop's timeout class: any touch of bf2-progress restarts the
    idle deadline, but only a covered count k above the last one read makes
    the stop [timeout-progress] (the executor writes "<time> k/N")."""
    script = f"""
        import pathlib, time
        p = pathlib.Path('neptune-memory-state'); p.mkdir(exist_ok=True)
        for line in {lines!r}:
            (p / 'bf2-progress').write_text(line + '\\n'); time.sleep(0.7)
        time.sleep(60)
    """
    updates, _ = _run_branch(monkeypatch, tmp_path, script, idle="2")
    assert updates and updates[0]["outcome"].startswith(prefix), updates


def test_count_touches_keep_an_attempt_alive_without_progress(monkeypatch, tmp_path):
    """The 0/0 touches still restart the idle deadline (alive()): an attempt
    that touches every 0.6 s outlives a 1 s idle timeout."""
    script = """
        import pathlib, time
        p = pathlib.Path('neptune-memory-state'); p.mkdir(exist_ok=True)
        for i in range(5):
            (p / 'bf2-progress').write_text(f'{i}.0 0/0\\n'); time.sleep(0.6)
        print('NM-EXEC-RESULT {"status": "done"}')
    """
    updates, _ = _run_branch(monkeypatch, tmp_path, script, idle="1", terminal=True)
    assert updates == []


@pytest.mark.parametrize("later,prefix", [
    # Touched once and left empty: the idle deadline still fires (it was
    # restarted on every poll before, so only the wall cap stopped it).
    (None, "[timeout 1/3] "),
    # An empty line that is then written is still read: its count counts.
    ("2.0 3/9", "[timeout-progress "),
])
def test_an_empty_progress_file_does_not_hold_off_the_idle_deadline(
        monkeypatch, tmp_path, later, prefix):
    """An empty read is read again on the next poll, but
    its touch restarts the idle deadline once only."""
    script = f"""
        import pathlib, time
        p = pathlib.Path('neptune-memory-state'); p.mkdir(exist_ok=True)
        (p / 'bf2-progress').write_text('')
        if {later!r} is not None:
            time.sleep(0.5); (p / 'bf2-progress').write_text({later!r} + '\\n')
        time.sleep(60)
    """
    updates, took = _run_branch(monkeypatch, tmp_path, script, idle="2")
    assert took < 20
    assert updates and updates[0]["outcome"].startswith(prefix), updates


def test_slow_progress_is_never_stopped(monkeypatch, tmp_path):
    script = """
        import pathlib, time
        p = pathlib.Path('neptune-memory-state'); p.mkdir(exist_ok=True)
        for i in range(5):
            (p / 'bf2-progress').write_text(str(i)); time.sleep(0.6)
        print('NM-EXEC-RESULT {"status": "done"}')
    """
    updates, _ = _run_branch(monkeypatch, tmp_path, script, idle="1", terminal=True)
    assert updates == []


def test_exit0_without_terminal_is_lost(monkeypatch, tmp_path):
    updates, _ = _run_branch(monkeypatch, tmp_path, "print('hello')\n", idle="30")
    assert updates[0]["outcome"].startswith("[lost 1/3] ")


def test_traceback_without_result_blocks_plain(monkeypatch, tmp_path):
    updates, _ = _run_branch(monkeypatch, tmp_path, "raise RuntimeError('boom')\n", idle="30")
    assert updates[0]["status"] == "blocked"
    assert owner_text_ok(V.parse_outcome(updates[0]["outcome"])[1])


def test_lease_lost_result_writes_nothing(monkeypatch, tmp_path):
    script = "print('NM-EXEC-RESULT {\"lease_lost\": true}')\nraise SystemExit(3)\n"
    updates, _ = _run_branch(monkeypatch, tmp_path, script, idle="30")
    assert updates == []


def test_exit4_does_not_write_the_graph(monkeypatch, tmp_path):
    updates, _ = _run_branch(monkeypatch, tmp_path, "raise SystemExit(4)\n", idle="30")
    assert updates == []


@pytest.mark.parametrize("script,rc,lost", [
    ("import time; time.sleep(0.4); print('NM-EXEC-RESULT {\"status\": \"done\"}')\n", 0, False),
    ("print('NM-EXEC-RESULT {\"lease_lost\": true}')\nraise SystemExit(3)\n", 3, True),
])
def test_executor_branch_writes_outcome_json(monkeypatch, tmp_path, script, rc, lost):
    """The agent path wrote outcome.json for every attempt and the
    executor branch wrote none, so a backfill attempt read as a crash ("no
    outcome.json", the worker-loop docstring) and had no per-attempt duration.
    Every attempt now writes outcome.json in the run dir."""
    monkeypatch.setenv("NEPTUNE_DISPATCH_GEN", "5")
    _run_branch(monkeypatch, tmp_path, script, idle="30", terminal=(rc == 0))
    doc = json.loads((tmp_path / "outcome.json").read_text())
    assert doc["task_id"] == "https://g/task/T-abc" and doc["exit_code"] == rc
    assert doc["attempt"] == 1 and doc["dispatch_gen"] == 5
    assert doc["branch"] == "bf2-executor" and doc["timed_out"] is False
    assert doc["lease_lost"] is lost
    assert isinstance(doc["duration_s"], float) and doc["duration_s"] >= (0.3 if rc == 0 else 0)
    # The agent path's keys, so one reader reads both branches.
    assert {"task_id", "agent", "pid", "attempt", "exit_code", "duration_s", "cwd",
            "timestamp", "cli_options"} <= set(doc)


@pytest.mark.parametrize("outcome", ["lease-lost", "auth"])
def test_main_leaves_a_task_the_branch_left_alone(monkeypatch, tmp_path, outcome):
    # main()'s "not terminal after execute_task" block must not write over a
    # task the executor branch deliberately left.
    wl = _worker_loop(monkeypatch)
    updates = []
    monkeypatch.setattr(wl, "TaskGet", lambda **kw: json.dumps(
        {"task": {"title": "backfill-v2 work: code:pkg"}}))
    monkeypatch.setattr(wl, "_resolve_assignment", lambda *a: (None, None, None))
    monkeypatch.setattr(wl, "_register_run_dir", lambda *a: None)
    monkeypatch.setattr(wl, "_effective_worker_cmd_override", lambda *a, **k: "stub")
    monkeypatch.setattr(wl, "_establish_provenance", lambda: None)

    def execute_task(*a, **k):
        wl._dispatch_result = outcome
    monkeypatch.setattr(wl, "execute_task", execute_task)
    monkeypatch.setattr(wl, "_is_task_terminal", lambda tid: False)
    monkeypatch.setattr(wl, "TaskUpdate", lambda **kw: updates.append(kw) or "{}")
    monkeypatch.setattr(wl.signal, "signal", lambda *a: None)
    monkeypatch.setattr(sys, "argv", ["worker-loop", "--task", "https://g/task/T-abc"])
    wl.main()
    assert updates == []


def test_main_still_blocks_a_task_left_active_otherwise(monkeypatch, tmp_path):
    wl = _worker_loop(monkeypatch)
    updates = []
    monkeypatch.setattr(wl, "TaskGet", lambda **kw: json.dumps({"task": {"title": "x"}}))
    monkeypatch.setattr(wl, "_resolve_assignment", lambda *a: (None, None, None))
    monkeypatch.setattr(wl, "_register_run_dir", lambda *a: None)
    monkeypatch.setattr(wl, "_effective_worker_cmd_override", lambda *a, **k: "stub")
    monkeypatch.setattr(wl, "_establish_provenance", lambda: None)
    monkeypatch.setattr(wl, "execute_task", lambda *a, **k: None)
    monkeypatch.setattr(wl, "_is_task_terminal", lambda tid: False)
    monkeypatch.setattr(wl, "TaskUpdate", lambda **kw: updates.append(kw) or "{}")
    monkeypatch.setattr(wl.signal, "signal", lambda *a: None)
    monkeypatch.setattr(sys, "argv", ["worker-loop", "--task", "https://g/task/T-abc"])
    wl.main()
    assert [u["status"] for u in updates] == ["blocked"]


# ── a backfill task never reaches an assistant ──────────────────────────

def _main_with(monkeypatch, wl, task, *, resolve=(None, None, None)):
    """Run worker-loop main() over ``task``; record every path it could take."""
    seen = {"updates": [], "named": [], "execute": []}
    monkeypatch.setattr(wl, "TaskGet", lambda **kw: json.dumps({"task": task}))
    monkeypatch.setattr(wl, "_resolve_assignment", lambda *a: resolve)
    monkeypatch.setattr(wl, "_dispatch_named_worker",
                        lambda *a, **k: seen["named"].append(a))
    monkeypatch.setattr(wl, "_register_run_dir", lambda *a: None)
    monkeypatch.setattr(wl, "_effective_worker_cmd_override", lambda *a, **k: "stub")
    monkeypatch.setattr(wl, "_establish_provenance", lambda: None)
    monkeypatch.setattr(wl, "execute_task", lambda *a, **k: seen["execute"].append(a))
    monkeypatch.setattr(wl, "_is_task_terminal", lambda tid: bool(seen["updates"]))
    monkeypatch.setattr(wl, "_finalize_task", lambda *a: False)
    monkeypatch.setattr(wl, "TaskUpdate", lambda **kw: seen["updates"].append(kw) or "{}")
    monkeypatch.setattr(wl.signal, "signal", lambda *a: None)
    monkeypatch.setattr(sys, "argv", ["worker-loop", "--task", "https://g/task/T-abc"])
    wl.main()
    return seen


def test_a_named_backfill_task_is_refused_not_prompted(monkeypatch):
    """A backfill task assigned to a named agent went to the named agent's
    pane as a prompt (_dispatch_named_worker -> live dispatch). It is now
    blocked [config] with plain words before any assignee is resolved."""
    wl = _worker_loop(monkeypatch)
    task = {"title": "backfill-v2 work: code:pkg",
            "assigned_to": [{"id": "https://g/actor/AG-00000001", "name": "w1"}]}
    seen = _main_with(monkeypatch, wl, task, resolve=("w1", {"directory": "/tmp"}, None))
    assert seen["named"] == [] and seen["execute"] == []
    (u,) = seen["updates"]
    assert u["status"] == "blocked" and u["outcome"].startswith("[config] "), u
    assert "named agent" in u["outcome"]
    assert owner_text_ok(V.parse_outcome(u["outcome"])[1])


def test_an_unknown_backfill_role_is_refused_not_prompted(monkeypatch):
    """A ``backfill-v2 `` title this worker has no role for took the agent
    path (deadline_for None). Refused instead."""
    wl = _worker_loop(monkeypatch)
    seen = _main_with(monkeypatch, wl, {"title": "backfill-v2 frobnicate: code:pkg"})
    assert seen["execute"] == []
    (u,) = seen["updates"]
    assert u["status"] == "blocked" and u["outcome"].startswith("[config] "), u


def test_no_launcher_refuses_the_backfill_task(monkeypatch, tmp_path):
    wl = _worker_loop(monkeypatch)
    monkeypatch.setattr(wl, "_bf2_executor_argv",
                        lambda tid: [sys.executable, str(tmp_path / "missing"), "exec"])
    seen = _main_with(monkeypatch, wl, {"title": "backfill-v2 gate: code:pkg"})
    assert seen["execute"] == []
    (u,) = seen["updates"]
    assert u["outcome"].startswith("[config] ") and "launcher" in u["outcome"], u


def test_a_runnable_backfill_task_still_goes_to_the_executor(monkeypatch):
    wl = _worker_loop(monkeypatch)
    seen = _main_with(monkeypatch, wl, {"title": "backfill-v2 work: code:pkg"})
    assert len(seen["execute"]) == 1
    assert not any(str(u.get("outcome", "")).startswith("[config] ") for u in seen["updates"])


def test_execute_task_never_prompts_a_backfill_task_with_a_named_dir(monkeypatch, tmp_path):
    """The branch read ``_bf2_task(...) and not _nw_worker_cwd``: with a named
    worker's dir the backfill task fell to the agent path, against the comment
    above it. Now it is refused there too, and the executor is not run."""
    wl = _worker_loop(monkeypatch)
    monkeypatch.setattr(wl, "_named_worker_entry", {"directory": str(tmp_path)})
    monkeypatch.setattr(wl, "_validate_project_dir", lambda d: d)
    monkeypatch.setattr(wl, "_telem", lambda *a, **k: None)
    monkeypatch.setattr(wl, "_log_metric", lambda *a, **k: None)
    monkeypatch.setattr(wl, "_is_task_terminal", lambda tid: True)  # an agent path would stop here
    ran, updates = [], []
    monkeypatch.setattr(wl, "_run_bf2_executor", lambda *a: ran.append(a))
    monkeypatch.setattr(wl, "TaskUpdate", lambda **kw: updates.append(kw) or "{}")
    wl.execute_task("https://g/task/T-abc", "NeptuneMemory",
                    task_data={"title": "backfill-v2 work: code:pkg"})
    assert ran == []
    (u,) = updates
    assert u["status"] == "blocked" and u["outcome"].startswith("[config] "), u


def test_a_non_backfill_task_is_not_checked(monkeypatch):
    wl = _worker_loop(monkeypatch)
    assert wl._bf2_unrunnable({"title": "Do the thing"}, True) is None
    assert wl._bf2_unrunnable({"title": "backfill-v2 work: code:pkg"}, True)


# ── settle: the status record write verb ────────────────────

class SettleDeps(ST.Deps):
    """The status record as a versioned double with ResourceUpdate's CAS."""

    def __init__(self, sources, tasks=None):
        # registry.classify sets "contract" on every source (2 strict, 1 legacy).
        self.entries = [{"source_key": k, "enabled": True, "disabled": "none",
                         "watermark": None, "watermark_kind": "git-sha", "contract": 2}
                        for k in sources]
        self.ev = {}
        self.tasks = tasks or []
        self.rec = None          # {"version": n, "body": dict, "summary": str, "tags": list}
        self.notes = []
        self.creates = 0
        self.writes = 0
        self.loaded = []

    def read_registry(self, scope_iri):
        return registry.Registry(sources=self.entries)

    def evidence(self, scope_iri, reg):
        return {k: v for k, v in self.ev.items()}

    def read(self, cypher, params):
        if cypher == ST.RUN_TASKS:
            return list(self.tasks)
        if cypher == ST.RECORD:
            if self.rec is None:
                return []
            v = self.rec["version"]
            return [{"id": params["rid"], "vid": f"{params['rid']}/v/{v}" if v else None,
                     "seq": v or None, "src": f"s3://b/{params['rid']}/v{v}" if v else None}]
        raise AssertionError(cypher)

    def resolve(self, node_id):
        return BASE + node_id

    def load_body(self, src):
        self.loaded.append(src)
        return dict(self.rec["body"]) if self.rec and self.rec["body"] else None

    def create(self, doc):
        self.creates += 1
        if self.rec is not None:
            return {"error": f"Entity already exists: {doc['@id']}"}
        assert "dcterms:source" not in doc
        self.rec = {"version": 0, "body": None, "summary": doc["dcterms:description"],
                    "tags": [doc["dcterms:subject"]]}
        return {"id": doc["@id"]}

    def update(self, rid, *, body, summary, tags, expected):
        if self.rec["version"] != expected:
            return {"error": f"version_conflict: expected v/{expected}"}
        self.writes += 1
        self.rec.update(version=expected + 1, body=json.loads(body), summary=summary, tags=tags)
        return {"id": rid, "current_version": expected + 1}

    def tag_iri(self, label):
        return BASE + "concept/CT-" + label

    def notify(self, scope_iri, kind, **kw):
        self.notes.append((kind, kw))

    def now(self):
        return "2026-11-02T12:00:00Z"


def _done_ev(n=2):
    from neptune_memory.backfill import core, status
    units = tuple(core.ManifestEntry(f"code:a:{i}", _sha(i)) for i in range(1, n + 1))
    return status.SourceEvidence(manifest=core.Manifest("code:a", "git-sha", units),
                                 covered=frozenset(u.key for u in units), watermark=_sha(n),
                                 watermark_origin="gate", fetched=n)


def _task(role, key, status, outcome=""):
    return {"id": f"t-{role}-{key}", "title": planner.title(role, key),
            "status": f"http://aws.amazon.com/neptune/memory/vocab#status-{status}",
            "outcome": outcome}


def test_status_record_shape_and_line():
    d = SettleDeps(["code:a"])
    d.ev["code:a"] = _done_ev()
    out = ST.settle(PROJECT, run_scope=RUN, run_key="initial",
                    deps=d)
    assert out.won and d.creates == 1 and d.rec["version"] == 1
    body = d.rec["body"]
    assert body["verdict"] == "done" and body["sources"] == {"code:a": "done"}
    assert len(json.dumps(body)) < ST.BODY_MAX
    from neptune_memory.backfill import nm_lines
    line = nm_lines.parse(d.rec["summary"])
    assert line.kind == "nm-status" and line.fields.get("run") == RUN
    assert d.rec["tags"] == [ST.TAG_STATUS, "backfill-done"]
    assert owner_text_ok(d.rec["summary"].splitlines()[0])


def test_every_settle_is_a_version_swap_with_seq():
    d = SettleDeps(["code:a"])
    d.ev["code:a"] = _done_ev()
    ST.settle(PROJECT, deps=d)
    ST.settle(PROJECT, deps=d)
    assert d.rec["version"] == 2 and d.rec["body"]["seq"] == 2 and d.creates == 1
    # The previous body is read from its version's object, not ResourceGet
    # (which would bump memory:fetchCount on the record).
    assert d.loaded == [f"s3://b/{BASE}resource/{ST.record_id(PROJECT).split('/', 1)[1]}/v1"]


def test_settle_never_calls_resourceget():
    """ResourceGet counts the read in memory:fetchCount, a property v2 must not
    write on a Resource: no v2 module calls it."""
    import ast
    for mod in (ST, EX):
        tree = ast.parse(Path(mod.__file__).read_text())
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                 and getattr(n.func, "attr", getattr(n.func, "id", "")) == "ResourceGet"]
        assert calls == [], mod.__name__


def test_two_settles_same_version_one_report():
    d = SettleDeps(["code:a"], tasks=[_task("work", "code:a", "done"),
                                      _task("gate", "code:a", "done")])
    d.ev["code:a"] = _done_ev()
    ST.settle(PROJECT, deps=d)  # v1 exists, nothing reported yet
    real = d.update
    raced = {"n": 0}

    def racing(rid, **kw):
        if raced["n"] == 0:
            raced["n"] += 1
            other = SettleDeps(["code:a"], tasks=d.tasks)
            other.ev, other.rec, other.notify = d.ev, d.rec, d.notify
            ST.settle(PROJECT, run_scope=RUN, run_key="initial", deps=other)  # wins first
        return real(rid, **kw)
    d.update = racing
    loser = ST.settle(PROJECT, run_scope=RUN, run_key="initial", deps=d)
    assert not loser.won
    assert [k for k, _ in d.notes].count("run-done") == 1
    assert d.rec["body"]["reported"] == "initial"


def test_notify_on_state_change_only_and_run_end_once():
    d = SettleDeps(["code:a", "code:b"])
    d.ev["code:a"] = _done_ev()
    ST.settle(PROJECT, run_scope=RUN, run_key="initial", deps=d,
              paused={"code:b": "the sign-in to the code host has expired"})
    kinds = [k for k, _ in d.notes]
    assert kinds == ["source-done", "paused"]
    d.notes.clear()
    ST.settle(PROJECT, run_scope=RUN, run_key="initial", deps=d,
              paused={"code:b": "the sign-in to the code host has expired"})
    assert d.notes == []  # nothing changed, nothing sent
    d.tasks = [_task("work", "code:a", "done"), _task("gate", "code:a", "done"),
               _task("work", "code:b", "blocked", "[auth] the sign-in has expired"),
               _task("gate", "code:b", "backlog")]
    ST.settle(PROJECT, run_scope=RUN, run_key="initial", deps=d,
              paused={"code:b": "the sign-in to the code host has expired"})
    assert [k for k, _ in d.notes] == ["run-paused"]
    for kind, values in d.notes:
        from neptune_memory.backfill import notify
        assert owner_text_ok(notify.render(kind, **values))
    d.notes.clear()
    ST.settle(PROJECT, run_scope=RUN, run_key="initial", deps=d,
              paused={"code:b": "the sign-in to the code host has expired"})
    assert d.notes == []  # reported= already carries the key


def test_run_state_transient_block_keeps_run_open():
    open_ = [_task("work", "code:a", "blocked", "[transient 1/3] throttled"),
             _task("gate", "code:a", "backlog")]
    assert ST.run_state(open_) == (False, {})
    ended, paused = ST.run_state([_task("work", "code:a", "blocked", "[config] fix it"),
                                  _task("gate", "code:a", "backlog")])
    assert ended and paused == {"code:a": "fix it"}
    assert ST.run_state([_task("work", "code:a", "active")])[0] is False
    assert ST.run_state([])[0] is False


def test_settle_verb_refuses_without_session(monkeypatch):
    from neptune_memory.backfill import answers, cli
    monkeypatch.setattr(answers, "session_id", lambda: None)
    out = io.StringIO()
    ctx = cli.Context(verb="settle", args=None, scope_iri=PROJECT, environ={}, extra=[], out=out)
    assert ST.handler(ctx, deps=SettleDeps([])) == cli.ERROR


class RetryFake(ST.RetryDeps):
    def __init__(self, runs, tasks):
        self.runs, self.tasks, self.calls = runs, tasks, []

    def read(self, cypher, params):
        from neptune_memory.backfill import runs as RN
        if cypher == RN.RUNS:
            return [{"id": r, "label": f"run:p:{r}"} for r in self.runs]
        if cypher == ST.RUN_TASKS:
            return [dict(t) for t in self.tasks.get(params["run"], [])]
        raise AssertionError(cypher)

    def task_update(self, tid, status):
        self.calls.append(("TaskUpdate", tid, status))
        return {}

    def submit(self, tid):
        self.calls.append(("Submit", tid))
        return {"status": "submitted"}

    #: Hermetic: never this computer's supervisor.
    sup_running, runs_bf2 = True, True

    def supervisor_running(self):
        return self.sup_running

    def supervisor_runs_backfill_v2(self):
        return self.runs_bf2


def test_retry_one_source_no_cascade():
    tasks = {"r2": [_task("work", "code:a", "blocked", "[config] x"),
                    _task("gate", "code:a", "backlog"),
                    _task("work", "code:b", "done"), _task("gate", "code:b", "done")],
             "r1": [_task("work", "code:a", "failed")]}
    d = RetryFake(["r2", "r1"], tasks)
    assert ST.retry(PROJECT, "code:a", deps=d) == 1
    assert d.calls == [("TaskUpdate", "t-work-code:a", "backlog"), ("Submit", "t-work-code:a")]
    for line in (ST.RETRIED.format(source="code:a", n=1),
                 ST.NOTHING_TO_RETRY.format(source="code:a")):
        assert owner_text_ok(line)


def test_retry_arg_form(monkeypatch):
    from neptune_memory.backfill import answers, cli
    monkeypatch.setattr(answers, "session_id", lambda: "s-1")
    d = RetryFake(["r1"], {"r1": [_task("work", "code:a", "done")]})
    out = io.StringIO()
    ctx = cli.Context(verb="settle", args=None, scope_iri=PROJECT, environ={},
                      extra=["--retry", "code:a"], out=out)
    assert ST.handler(ctx, deps=d) == cli.NEEDS_PERSON and d.calls == []
    assert ST.NOTHING_TO_RETRY.format(source="code:a") in out.getvalue()


def _settle_retry(monkeypatch, d):
    from neptune_memory.backfill import answers, cli
    monkeypatch.setattr(answers, "session_id", lambda: "s-1")
    out = io.StringIO()
    ctx = cli.Context(verb="settle", args=None, scope_iri=PROJECT, environ={},
                      extra=["--retry", "code:a"], out=out)
    return ST.handler(ctx, deps=d), out.getvalue().strip().splitlines()


def test_settle_retry_refuses_an_older_running_supervisor(monkeypatch, capsys):
    """settle --retry Submits tasks again, so it makes step's running-supervisor check first: step's line,
    step's exit code, and no graph read or write."""
    from neptune_memory.backfill import cli
    from neptune_memory.backfill import step as SP
    d = RetryFake(["r1"], {"r1": [_task("work", "code:a", "blocked", "[config] x")]})
    d.runs_bf2 = False
    code, said = _settle_retry(monkeypatch, d)
    assert code == cli.NEEDS_PERSON == 3
    assert said == [SP.WORKER_TOO_OLD] and owner_text_ok(said[0])
    assert d.calls == []
    assert "does not advertise backfill v2" in capsys.readouterr().err


def test_settle_retry_goes_on_with_a_current_or_no_supervisor(monkeypatch):
    """A supervisor that advertises backfill v2, or none running (the retry
    queues for the next one, as before; step's no-worker refusal is a
    separate check), moves the stopped task as before."""
    from neptune_memory.backfill import cli
    for running, runs in ((True, True), (False, False)):
        d = RetryFake(["r1"], {"r1": [_task("work", "code:a", "blocked", "[config] x")]})
        d.sup_running, d.runs_bf2 = running, runs
        code, said = _settle_retry(monkeypatch, d)
        assert code == cli.OK, (running, runs)
        assert d.calls == [("TaskUpdate", "t-work-code:a", "backlog"), ("Submit", "t-work-code:a")]
        assert said == [ST.RETRIED.format(source="code:a", n=1)]


def test_retry_deps_read_the_dispatch_state(monkeypatch):
    """RetryDeps' two checks are dispatch's, the ones step's deps use."""
    from neptune_memory import dispatch as D
    monkeypatch.setattr(D, "supervisor_running", lambda: True)
    monkeypatch.setattr(D, "supervisor_runs_backfill_v2", lambda: False)
    d = ST.RetryDeps()
    assert d.supervisor_running() is True and d.supervisor_runs_backfill_v2() is False


def test_fetch_child_env_drops_the_reexec_guard():
    env = FP.child_env({"_NEPTUNE_MEMORY_REEXEC": "1", "PATH": "/bin", "NM_BF2_FENCE": "1"})
    assert env == {"PATH": "/bin"}


#: The executor's environment in the fetch-child tests: what it keeps, and secrets.
_CHILD_KEEP = {"PATH": "/usr/bin:/bin", "HOME": "/home/x", "LANG": "C.UTF-8", "LC_ALL": "C",
            "TMPDIR": "/tmp", "USER": "x", "KRB5CCNAME": "FILE:/tmp/krb5cc_1",
            "SSH_AUTH_SOCK": "/tmp/agent.1", "NM_MCP_CONFIG": "/x/mcp.json",
            "NEPTUNE_MEMORY_HOME": "/x"}
_CHILD_SECRETS = {"AWS_SECRET_ACCESS_KEY": "".join(("wJalrXUtnFEMI", "K7MDENGbPxRfi", "CYSECRETKEY")),
               "AWS_ACCESS_KEY_ID": "AKIAIOSFODNN7EXAMPLE", "AWS_SESSION_TOKEN": "tok",
               "AWS_PROFILE": "bf2-ci", "AWS_SHARED_CREDENTIALS_FILE": "/x/creds",
               "KIROCREW_TOKEN": "kc-secret", "GITHUB_TOKEN": "ghp_x", "NM_BF2_FENCE": "1",
               "NEPTUNE_GRAPH_ID": "g-1", "BEDROCK_MODEL": "m"}


def test_fetch_child_env_is_an_allowlist():
    """The fetch child gets PATH, HOME, the locale,
    the sign-in variables and its own settings; no AWS_* or other secret."""
    assert FP.child_env({**_CHILD_KEEP, **_CHILD_SECRETS}) == _CHILD_KEEP


def test_process_fetch_passes_no_secret(tmp_path):
    seen = {}

    class Proc:
        def __init__(self, argv, **kw):
            seen.update(kw)
            self.stdin = io.StringIO()
            self.stdout = io.StringIO(json.dumps({"k": "listed", "head": None}) + "\n")

        def wait(self, timeout=None):
            return 0

    FP.ProcessFetch(CMD, FETCH_KEY, root=tmp_path, popen=Proc,
                    environ={**_CHILD_KEEP, **_CHILD_SECRETS}).list(None, None)
    assert seen["env"] == _CHILD_KEEP


def test_wedged_child_after_own_kill_does_not_hold_worker_loop(monkeypatch, tmp_path):
    """A child that survives SIGKILL (D state) must not hang the branch: the
    wait after worker-loop's own kill is bounded."""
    wl = _worker_loop(monkeypatch)

    class Wedged:
        pid = 999999
        returncode = None
        stdout = io.BytesIO(b"")
        waited = []

        def poll(self):
            return None

        def wait(self, timeout=None):
            self.waited.append(timeout)
            raise subprocess.TimeoutExpired("x", timeout)

    monkeypatch.setattr(wl.subprocess, "Popen", lambda *a, **k: Wedged())
    monkeypatch.setattr(wl, "_signal_child", lambda sig: None)
    monkeypatch.setattr(wl, "_start_redacting_pump",
                        lambda src, fd: SimpleNamespace(join=lambda timeout=None: None,
                                                        is_alive=lambda: False))
    monkeypatch.setattr(wl, "_wait_child", lambda: pytest.fail("unbounded wait"))
    monkeypatch.setattr(wl, "_run_dir", tmp_path)
    monkeypatch.setenv("NM_TEST_IDLE_TIMEOUT_S", "1")
    monkeypatch.setattr(wl, "BF2_KILL_GRACE_S", 0.2)
    updates = []
    monkeypatch.setattr(wl, "TaskUpdate", lambda **kw: updates.append(kw) or "{}")
    monkeypatch.setattr(wl, "_is_task_terminal", lambda tid: False)
    monkeypatch.setattr(wl, "_log_metric", lambda *a, **k: None)
    wl._run_bf2_executor("https://g/task/T-abc", {"title": "backfill-v2 work: code:pkg"})
    assert Wedged.waited == [5]
    assert updates and updates[0]["outcome"].startswith("[timeout ")


def test_progress_file_never_follows_a_symlink(tmp_path):
    s, t, f, _ = _env()
    target = tmp_path / "elsewhere"
    (tmp_path / "neptune-memory-state").mkdir()
    (tmp_path / EX.PROGRESS_FILE).symlink_to(target)
    _run(s, t, f, tmp=tmp_path)
    assert not target.exists()


@pytest.mark.parametrize("err,code", [
    (RuntimeError("ExpiredTokenException: the security token has expired"), 4),
    (RuntimeError("boom"), 1)])
def test_task_read_failure_is_classified(tmp_path, err, code):
    s, t, f, _ = _env()
    tid = t.add("work")
    d = Deps(s, t, f)

    def failing(cypher, params):
        raise err
    d.read = failing
    res = EX.Executor(tid, deps=d, cwd=tmp_path, heartbeat_s=3600).run()
    assert res.code == code and t.updates == []
    assert res.line().startswith(EX.RESULT_PREFIX)


@pytest.mark.parametrize("reported_before", [True, False])
def test_unreadable_previous_body_sends_nothing(reported_before):
    """A versioned record whose body cannot be read: nothing is written and
    nothing sent (no duplicate notices, no lost reported=); the next
    readable settle sends the run-end notice exactly once."""
    tasks = [_task("work", "code:a", "done"), _task("gate", "code:a", "done")]
    d = SettleDeps(["code:a"], tasks=tasks if reported_before else [])
    d.ev["code:a"] = _done_ev()
    ST.settle(PROJECT, run_scope=RUN, run_key="initial", deps=d)
    d.tasks = tasks
    d.notes.clear()
    good = d.load_body
    d.load_body = lambda src: None  # a transient S3 read error
    out = ST.settle(PROJECT, run_scope=RUN, run_key="initial", deps=d)
    assert not out.won and d.notes == [] and d.rec["version"] == 1
    d.load_body = good
    ST.settle(PROJECT, run_scope=RUN, run_key="initial", deps=d)
    assert [k for k, _ in d.notes] == ([] if reported_before else ["run-done"])
    assert d.rec["body"]["reported"] == "initial"


@pytest.mark.parametrize("key", ["bf2-e2e-b98870", None])
def test_run_done_names_the_project_never_its_scope_id(key):
    """Settle's notices name the project by the key ``pin`` remembered on
    this computer, else as "this project"; never by its scope id (a notice
    once read "Backfill for S-0000abcdef12 is done")."""
    from neptune_memory.backfill import local_status
    scope = BASE + "scope/S-0000abcdef12"
    if key:
        local_status.update(scope, project_key=key)
    tasks = [_task("work", "code:a", "done"), _task("gate", "code:a", "done")]
    d = SettleDeps(["code:a"], tasks=tasks)
    d.ev["code:a"] = _done_ev()
    ST.settle(scope, run_scope=RUN, run_key="initial", deps=d)
    done = [kw for k, kw in d.notes if k == "run-done"]
    assert done and {kw["project"] for k, kw in d.notes} == {key or "this project"}, d.notes


@pytest.mark.parametrize("local, graph, want", [
    (None, [{"key": "proxy_v2"}], "proxy_v2"),           # worker host: the pinned key
    (None, [], "this project"),                          # no pin readable
    (None, [{"key": "S-0000abcdef12"}], "this project"),  # never a scope id
    ("bf2-local", [{"key": "proxy_v2"}], "bf2-local"),   # the local key wins, no read
])
def test_settle_on_a_worker_names_the_pinned_project(local, graph, want):
    """Settle on a worker computer has no local status file (pin
    ran on the owner's), so it read "this project". It now reads the scope's
    pinned procedure's ``memory:project_key`` from the graph."""
    from neptune_memory.backfill import local_status
    scope = BASE + "scope/S-0000abcdef12"
    if local:
        local_status.update(scope, project_key=local)

    class D(SettleDeps):
        reads = []

        def read(self, cypher, params):
            if cypher == ST.PINNED_KEY:
                D.reads.append(params)
                return graph
            return super().read(cypher, params)

    tasks = [_task("work", "code:a", "done"), _task("gate", "code:a", "done")]
    d = D(["code:a"], tasks=tasks)
    d.ev["code:a"] = _done_ev()
    ST.settle(scope, run_scope=RUN, run_key="initial", deps=d)
    assert {kw["project"] for k, kw in d.notes} == {want}, d.notes
    assert D.reads == ([] if local else [{"sid": d.resolve(scope)}]), D.reads


def test_a_failed_notice_does_not_drop_the_rest():
    d = SettleDeps(["code:a", "code:b"])
    d.ev["code:a"] = _done_ev()
    sent = []

    def notify(scope, kind, **kw):
        if kind == "source-done":
            raise OSError("outbox full")
        sent.append(kind)
    d.notify = notify
    out = ST.settle(PROJECT, deps=d, paused={"code:b": "it needs a person"})
    assert out.won and sent == ["paused"]


def test_competitor_read_ordered_before_its_bound():
    q = EX._COMPETITORS
    assert q.index("ORDER BY claimed_at, id") < q.index(f"LIMIT {EX.COMPETITOR_LIMIT}")


def test_process_fetch_eof_wait_is_bounded():
    class Proc:
        def __init__(self, *a, **kw):
            self.stdin, self.stdout, self.killed = io.StringIO(), io.StringIO(""), False

        def wait(self, timeout=None):
            if timeout is not None and not self.killed:
                raise subprocess.TimeoutExpired("x", timeout)
            return -9

        def kill(self):
            self.killed = True

    pf = FP.ProcessFetch(CMD, FETCH_KEY, root=Path("/x"), popen=Proc)
    with pytest.raises(FP.FetchProblem):
        pf.list(None, None)
    assert pf.proc.killed


def test_exit3_without_a_result_line_writes_nothing(monkeypatch, tmp_path):
    updates, _ = _run_branch(monkeypatch, tmp_path, "raise SystemExit(3)\n", idle="30")
    assert updates == []


def test_host_id_fails_soft_on_an_unwritable_home(tmp_path):
    (tmp_path / ".local").write_text("not a directory")
    assert EX.host_id(tmp_path) == "unknown"


@pytest.mark.parametrize("err,code", [(RuntimeError("boom"), 1),
                                      (RuntimeError("NoCredentialsError: Unable to locate credentials"), 4)])
def test_main_always_prints_the_result_line(tmp_path, err, code):
    s, t, f, _ = _env()
    tid = t.add("work")
    d = Deps(s, t, f)

    def broken():
        raise err
    d.session = broken
    out = io.StringIO()
    assert EX.main(["--task", tid], deps=d, out=out) == code
    assert out.getvalue().strip().splitlines()[-1].startswith(EX.RESULT_PREFIX)


#: What a graph call signed with keys Neptune Analytics does not accept
#: raises (the same text the supervisor's test uses). graph._raw_query wraps the botocore error in a RuntimeError.
_REJECTED = ("Credential retry failed: An error occurred (AccessDeniedException) "
             "when calling the ExecuteQuery operation (reached max retries: 0): "
             "Authentication Failed\nRun:\n  hint")
#: A missing IAM permission: AccessDenied, but not a sign-in.
_AUTHZ = ("An error occurred (AccessDeniedException) when calling the ExecuteQuery "
          "operation: User: arn:aws:sts::111122223333:assumed-role/R/s is not authorized "
          "to perform: neptune-graph:ReadDataViaQuery on resource: "
          "arn:aws:neptune-graph:us-west-2:111122223333:graph/g-example001")


def _rejected_keys_error(form):
    from botocore.exceptions import ClientError
    raw = ClientError({"Error": {"Code": "AccessDeniedException",
                                 "Message": "Authentication Failed"}}, "ExecuteQuery")
    if form == "raw":
        return raw
    wrapped = RuntimeError(_REJECTED)
    wrapped.__cause__ = raw
    return wrapped


def _fail_reads_after(d, n, err):
    """``d.read`` answers its first ``n`` calls, then raises ``err``."""
    real, calls = d.read, [0]

    def read(cypher, params):
        calls[0] += 1
        if calls[0] > n:
            raise err
        return real(cypher, params)
    d.read = read


@pytest.mark.parametrize("form", ["wrapped", "raw"])
@pytest.mark.parametrize("path", ["task-read", "after-read", "terminal", "escaped"])
def test_rejected_keys_are_a_sign_in_failure_on_every_path(tmp_path, path, form):
    """Keys the graph refuses (AccessDenied "Authentication
    Failed") are a sign-in failure, as they are for the supervisor. Every
    executor path that classifies sign-in (the task read, a failure after it,
    an unwritable verdict, an exception escaping the attempt) ends exit 4
    [auth]; after the task is read the verdict is ``blocked [auth]``."""
    err = _rejected_keys_error(form)
    s, t, f, _ = _env()
    tid = t.add("work")
    d = Deps(s, t, f)
    if path == "task-read":
        _fail_reads_after(d, 0, err)
    elif path == "after-read":
        _fail_reads_after(d, 1, err)
    elif path == "terminal":
        real = t.update

        def update(tid_, *, gen, status, outcome):
            if status is not None:
                raise err
            return real(tid_, gen=gen, status=status, outcome=outcome)
        t.update = update
    else:
        def broken():
            raise err
        d.session = broken
        out = io.StringIO()
        assert EX.main(["--task", tid], deps=d, out=out) == 4
        line = json.loads(out.getvalue().strip().splitlines()[-1][len(EX.RESULT_PREFIX):])
        assert line["verdict_class"] == V.AUTH
        return
    res = EX.Executor(tid, deps=d, cwd=tmp_path, heartbeat_s=3600).run()
    assert (res.code, res.cls) == (4, V.AUTH)
    if path == "after-read":
        assert res.status == "blocked"
        assert t.updates[-1] == ("blocked", "[auth] " + EX.SIGN_IN["aws"])
    elif path == "terminal":
        # Only heartbeats (no status) landed; the verdict write itself failed,
        # and the result line says nothing was written.
        assert t.updates and all(status is None for status, _ in t.updates)
        line = json.loads(res.line()[len(EX.RESULT_PREFIX):])
        assert line["status"] == "unwritten"
    else:
        assert t.updates == []


@pytest.mark.parametrize("path", ["task-read", "after-read", "escaped"])
def test_a_missing_permission_is_still_not_a_sign_in_failure(tmp_path, path):
    """An AccessDenied for a missing IAM permission ("... is
    not authorized to perform ...") is never [auth] / exit 4."""
    err = RuntimeError(f"Credential retry failed: {_AUTHZ}")
    s, t, f, _ = _env()
    tid = t.add("work")
    d = Deps(s, t, f)
    if path == "escaped":
        def broken():
            raise err
        d.session = broken
        assert EX.main(["--task", tid], deps=d, out=io.StringIO()) == 1
        return
    _fail_reads_after(d, 0 if path == "task-read" else 1, err)
    res = EX.Executor(tid, deps=d, cwd=tmp_path, heartbeat_s=3600).run()
    assert res.code != 4 and res.cls != V.AUTH
    assert all(not u[1].startswith("[auth]") for u in t.updates)


def test_status_body_stays_under_its_cap_with_many_sources():
    keys = [f"code:pkg-{i:03d}-{'x' * 30}" for i in range(200)]
    d = SettleDeps(keys)
    for k in keys[:190]:
        ev = _done_ev()
        d.ev[k] = ev
    out = ST.settle(PROJECT, deps=d)
    assert out.won and len(json.dumps(d.rec["body"])) <= ST.BODY_MAX
    assert d.rec["body"]["done_omitted"] == 190
    d.notes.clear()
    ST.settle(PROJECT, deps=d)
    assert d.notes == []  # an omitted key reads as done: nothing re-sent
    many = SettleDeps(keys + [f"code:more-{i:03d}-{'y' * 30}" for i in range(200)])
    assert not ST.settle(PROJECT, deps=many).won and many.writes == 0


def test_corrupt_host_id_is_made_again(tmp_path):
    p = tmp_path / ".local/share/neptune-memory"
    p.mkdir(parents=True)
    (p / "host-id").write_text("garbage\n")
    v = EX.host_id(tmp_path)
    assert v != "unknown" and EX.host_id(tmp_path) == v


def test_join_returns_while_a_beat_hangs(tmp_path):
    import threading as th
    s, t, f, _ = _env()
    tid = t.add("work")
    d = Deps(s, t, f)
    ex = EX.Executor(tid, deps=d, cwd=tmp_path, heartbeat_s=0.05)
    ex.task = ex.read_task()
    release = th.Event()

    def hang(*a, **k):
        release.wait(10)
        return [{"id": tid}]
    d.update = hang
    hb = EX.Heartbeat(ex, 0.05)
    hb.join_grace = 0.5
    hb.start()
    time.sleep(0.2)  # the thread is now inside a hung beat
    t0 = time.time()
    hb.join()
    assert time.time() - t0 < 4 and hb.joined
    release.set()


# ── a slow fetch or construer keeps the attempt alive ───────────────────

def _progress_time(tmp_path):
    """The progress file's time. The executor truncates and then writes it,
    from several threads, so a read can land between the two and see it
    empty; read again until it has a line."""
    p = tmp_path / EX.PROGRESS_FILE
    for _ in range(200):
        text = p.read_text()
        if text.strip():
            return float(text.split()[0])
        time.sleep(0.001)
    raise AssertionError("the progress file stayed empty")


class _SlowFetch(FakeCode):
    """A code fetcher whose every unit takes a while (a lazy blob fetch)."""

    def __init__(self, texts, delay=0.05):
        super().__init__(texts)
        self.delay = delay
        self.fetched_at = []

    def fetch_unit(self, ref):
        time.sleep(self.delay)
        u = super().fetch_unit(ref)
        self.fetched_at.append(time.time())
        return u


class _SlowConstruer:
    """The stub construer, slow, recording the progress file at each call."""

    name = "slow"

    def __init__(self, tmp_path, delay=0.05):
        self.inner = _stub_construer.StubConstruer("fixed")
        self.tmp = tmp_path
        self.delay = delay
        self.seen = []

    def describe(self):
        return self.inner.describe()

    def complete(self, prompt):
        # The file first, then the clock: another thread may touch the file
        # at any moment, and a touch is never newer than a later clock read.
        file_at = _progress_time(self.tmp)
        self.seen.append((time.time(), file_at))
        time.sleep(self.delay)
        return self.inner.complete(prompt)


def test_progress_is_touched_per_fetched_unit_and_per_model_call(tmp_path):
    """A work task that listed 849 commits could fetch batch 1's 12 units and
    be killed by the 900 s idle deadline with 0 units written, if the
    progress file only moved after ``writer.run`` returned. A slow fetch or a
    slow construer must keep the idle deadline from firing: the file moves
    after every fetched unit and before every model call."""
    s, t = _store(), Tasks()
    f = _SlowFetch([DEC, "no decision\n", DEC])
    slow = _SlowConstruer(tmp_path)
    res, d, _ = _run(s, t, f, tmp=tmp_path, construer=slow)
    assert res.status == "done", res
    assert slow.seen, "the construer was never called"
    call_at, file_at = slow.seen[0]
    # Touched at or after the last unit of the batch was fetched, and before
    # the model call started (not only at listing time).
    assert file_at >= f.fetched_at[-1] - 1e-3
    assert file_at <= call_at + 1e-3


def test_graph_writes_touch_progress_and_the_heartbeat_names_the_item(tmp_path, monkeypatch):
    """Run proxy-vectored-tls gen 1 (2026-11-12): ~980 graph writes of one
    batch ran 900 s with no progress touch and worker-loop killed it. Each
    store call now counts (every ALIVE_EVERY_CALLS calls or ALIVE_EVERY_S),
    and the heartbeat says when the last item was written and which one."""
    monkeypatch.setattr(EX, "ALIVE_EVERY_CALLS", 1)
    s, t = _store(), Tasks()
    seen, orig = [], s.create

    def create(doc):
        seen.append(_progress_time(tmp_path))
        time.sleep(0.002)
        return orig(doc)
    s.create = create
    res, _, ex = _run(s, t, FakeCode([DEC, "no decision\n", DEC]), tmp=tmp_path)
    assert res.status == "done", res
    assert len(seen) > 2 and seen[-1] > seen[0], seen
    hb = ex.heartbeat_text()
    import re
    assert re.search(r" done=\d{4}-\d\d-\d\dT\S+Z", hb), hb
    assert EX.heartbeat_text("h", "1", "write", 1, 2, "t", None, done="d", at="pull-1") \
        .endswith("t0=t done=d at=pull-1")


def test_active_store_touches_every_n_calls_or_after_the_interval():
    touches, clock = [], [0.0]
    st = EX._ActiveStore(SimpleNamespace(read=lambda *a: 7, label="x"),
                         lambda: touches.append(clock[0]), every=3, every_s=30.0,
                         clock=lambda: clock[0])
    assert [st.read() for _ in range(7)] == [7] * 7 and st.label == "x"
    assert len(touches) == 2
    clock[0] = 31.0
    st.read()
    assert touches[-1] == 31.0


def test_a_write_loop_outlives_a_short_idle_deadline_and_an_idle_one_does_not(
        monkeypatch, tmp_path):
    """The idle deadline measures idleness: 3 s of writes with idle=1 keep the
    executor alive; 3 s doing nothing still stops it."""
    head = f"""
        import sys, time; sys.path.insert(0, {str(ROOT)!r})
        from pathlib import Path
        from neptune_memory.backfill import executor as EX
        EX.ALIVE_EVERY_S = 0.3
        ex = EX.Executor("https://g/task/T-abc", deps=object(), cwd=Path("."), heartbeat_s=60)
        class Slow:
            def create(self, doc):
                time.sleep(0.1)
        st = EX._ActiveStore(Slow(), ex.alive)
    """
    busy = head + """
        for _ in range(30):
            st.create({})
        print('NM-EXEC-RESULT {"status": "done"}')
    """
    updates, _ = _run_branch(monkeypatch, tmp_path, busy, idle="1", terminal=True)
    assert updates == []
    updates, _ = _run_branch(monkeypatch, tmp_path, head + "\n        time.sleep(3)\n", idle="1")
    assert updates and updates[0]["outcome"].startswith("[timeout 1/3] ")


def test_fetch_child_streams_each_unit_as_it_is_read():
    """The fetch child answers one line per unit as it reads it, so the
    executor sees progress inside a batch (it used to answer the whole batch
    at once, after the slowest unit)."""
    f = FakeCode([DEC, DEC, DEC])
    refs = [r.model_dump() for r in f._refs()]
    out = io.StringIO()
    seen_before = []
    orig = f.fetch_unit

    def spy(ref):
        seen_before.append(out.getvalue().count('"k": "unit"'))
        return orig(ref)
    f.fetch_unit = spy
    sess = FP.Session(f, "code")
    code = sess.serve(json.dumps({"op": "fetch", "refs": refs, "v": FP.VERSION}), out.write)
    assert code is None
    assert seen_before == [0, 1, 2]
    kinds = [json.loads(l)["k"] for l in out.getvalue().splitlines()]
    assert kinds == ["unit", "unit", "unit", "fetched"]


def test_fetch_child_streams_then_reports_a_failure_as_one_error_line():
    f = FakeCode([DEC, DEC])
    refs = [r.model_dump() for r in f._refs()]
    orig = f.fetch_unit
    calls = []

    def second_fails(ref):
        calls.append(ref)
        if len(calls) == 2:
            raise RuntimeError("git did not answer within 300 s")
        return orig(ref)
    f.fetch_unit = second_fails
    out = io.StringIO()
    code = FP.Session(f, "code").serve(json.dumps({"op": "fetch", "refs": refs}), out.write)
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert [l["k"] for l in lines] == ["unit", "error"]
    assert lines[1]["class"] == "transient" and code == FP.EXIT_ERROR


def test_fetch_child_is_in_the_executor_process_group(tmp_path):
    """A fetch child in its own session would outlive the executor
    that worker-loop SIGKILLs (it went on fetching units after the
    kill). It stays in the executor's process group, which worker-loop signals."""
    seen = {}

    class Proc:
        def __init__(self, argv, **kw):
            seen.update(kw)
            self.stdin = io.StringIO()
            self.stdout = io.StringIO()

        def wait(self, timeout=None):
            return 0

    FP.ProcessFetch(CMD, FETCH_KEY, root=tmp_path, popen=Proc, environ={"PATH": "/bin"})
    assert not seen.get("start_new_session")
    assert seen.get("process_group") is None


def test_code_window_carries_the_frozen_until_and_head_stays_until(tmp_path):
    """The executor's window for a code source carries ``until``
    (the time a ``--lookback-days`` bound is measured from); the manifest's
    ``until`` is still the fetched head."""
    s, t = _store(), Tasks()
    f = FakeCode([DEC, DEC])
    # The fetcher side reads the bound from its own validated command.
    f.args = SimpleNamespace(lookback_days=7, max_units=None)
    seen = []
    orig = f.list_units

    def spy(wm=None, horizon_us=None):
        seen.append(horizon_us)
        return orig(wm)
    f.list_units = spy
    cmd = "neptune-memory-fetch code --branch main --lookback-days 7 -- pkg"
    entry = {"_iri": REG, "source_key": KEY, "adapter": "code", "root_id": "pkg",
             "enabled": True, "disabled": "none", "watermark": None,
             "watermark_kind": "git-sha", "fetch_command": cmd, "contract": 2}
    before = time.time()
    res, d, _ = _run(s, t, f, tmp=tmp_path, entry=entry)
    assert res.status == "done", res
    (h,) = seen
    assert h is not None
    assert abs(h / 1e6 - (before - 7 * 86_400)) < 120
    manifest = [c for c in s.calls if c[0] == "CreateEntity"][0][1]
    assert _sha(2) in json.dumps(manifest)


# ── the supervisor runs under the checkout's venv ────────────────────────

def test_worker_supervisor_reexecs_into_the_checkout_venv(tmp_path):
    """``bin/worker-supervisor --ensure-running`` run by its shebang can find
    a python without the package's dependencies (``No module named 'mcp'``). Like ``bin/neptune-memory-backfill`` it now
    re-executes itself under ``<checkout>/.venv/bin/python3`` (the checkout is
    ``NEPTUNE_MEMORY_HOME`` here, a stand-in venv that runs this interpreter)."""
    base = getattr(sys, "_base_executable", None) or sys.executable
    bare = tmp_path / "bare"
    subprocess.run([base, "-m", "venv", "--without-pip", str(bare)], check=True, timeout=120)
    bare_py = bare / "bin" / "python3"
    # A build host can hand the dependencies to every interpreter through
    # PYTHONPATH; drop the variables that do.
    clean = {k: v for k, v in os.environ.items()
             if k not in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "_NEPTUNE_MEMORY_REEXEC")}
    probe = subprocess.run([str(bare_py), "-c", "import mcp"], capture_output=True, timeout=60,
                           env=clean)
    if probe.returncode == 0:
        pytest.skip("this host's base python already has the dependencies")
    home = tmp_path / "checkout"
    vbin = home / ".venv" / "bin"
    vbin.mkdir(parents=True)
    marker = tmp_path / "reexec-marker"
    # The stand-in venv runs this interpreter, so it gets back the variables
    # this interpreter finds its dependencies by (on such a host, PYTHONPATH):
    # only the bare python above runs without them.
    restore = "".join(f"export {k}={shlex_quote(os.environ[k])}\n"
                      for k in ("PYTHONPATH", "PYTHONHOME") if k in os.environ)
    (vbin / "python3").write_text(
        f"#!/bin/sh\necho \"$_NEPTUNE_MEMORY_REEXEC\" > {shlex_quote(str(marker))}\n"
        f"{restore}exec {shlex_quote(sys.executable)} \"$@\"\n")
    (vbin / "python3").chmod(0o755)
    env = dict(clean)
    env.update(NEPTUNE_MEMORY_HOME=str(home), HOME=str(tmp_path / "home"))
    env.pop("NEPTUNE_GRAPH_ID", None)
    proc = subprocess.run([str(bare_py), str(ROOT / "bin" / "worker-supervisor"), "--help"],
                          capture_output=True, text=True, timeout=120, env=env)
    assert "ModuleNotFoundError" not in proc.stderr, proc.stderr[-2000:]
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "--ensure-running" in proc.stdout
    assert marker.read_text().strip() == "1"


def shlex_quote(s):
    import shlex
    return shlex.quote(s)


# ── construal failures are item-level; paused surfaces ──────────────────

class _CutsOffUnit:
    """The fixed stub, except that any batch holding unit ``bad`` (1-based
    commit number) is cut off, so that unit is cut off even alone. Reports
    usage so the counters can be checked."""

    name = "cuts-off"

    def __init__(self, bad, mode="truncate"):
        self.bad = _sha(bad)
        self.mode = mode
        self.inner = _stub_construer.StubConstruer("fixed")

    def describe(self):
        return self.inner.describe()

    def complete(self, prompt):
        usage = {"input_tokens": 50, "output_tokens": 10}
        if any(u.key.endswith(self.bad) for u in prompt.units):
            if self.mode == "truncate":
                return construal.Completion(text="{", stop_reason="max_tokens", usage=usage)
            return construal.Completion(text="not json at all", stop_reason="end_turn",
                                        usage=usage)
        got = self.inner.complete(prompt)
        return construal.Completion(text=got.text, stop_reason=got.stop_reason, usage=usage)


@pytest.mark.parametrize("mode,cause,why", [
    ("truncate", "construer-truncated", construal.ITEM_TRUNCATED),
    ("reject", "construal-rejected", construal.ITEM_REJECTED)])
def test_construal_failure_skips_the_unit_names_it_and_the_run_goes_on(
        tmp_path, capsys, mode, cause, why):
    """A unit the construer cannot answer for (cut off or
    rejected, even alone) is skipped and named; the work task is done (not
    "unexpected error"), the other units are covered, and the status record
    is settled with the skipped unit."""
    s, t, f, _ = _env(texts=(DEC, "no decision\n", DEC, "no decision\n"))
    res, d, _ = _run(s, t, f, tmp=tmp_path, construer=_CutsOffUnit(3, mode))
    bad = f"{KEY}:{_sha(3)}"
    assert (res.status, res.cls, res.code) == ("done", None, 0)
    assert res.reason == f"read 3 of 4 items; skipped 1 because {why}: {bad}"
    assert owner_text_ok(res.reason) and EX.STOPPED not in res.reason
    assert t.updates[-1] == ("done", res.reason)
    assert [x.unit_key for x in res.skipped] == [bad]
    assert json.loads(res.line()[len(EX.RESULT_PREFIX):])["skipped"] == 1
    assert d.settles and d.settle_kw[-1] == {
        "skipped": {KEY: [{"unit": bad, "why": why}]}, "skipped_count": {KEY: 1}}
    ev = coverage.source_evidence(s.read, s.load_json, s.resolve, PROJECT, d.entry)
    assert len(ev.covered) == 3 and bad not in ev.covered
    err = capsys.readouterr().err
    assert f"[bf2-exec] skipped {bad}: {cause}" in err
    assert "[bf2-exec] stopped" not in err


def test_status_counters_count_construer_calls_and_tokens(tmp_path):
    """After a work task, the source's evidence (status --json's
    construer_calls and tokens) counts the calls made, cut-off ones included."""
    s, t, f, _ = _env(texts=(DEC, "no decision\n", DEC, "no decision\n"))
    res, d, _ = _run(s, t, f, tmp=tmp_path, construer=_CutsOffUnit(4))
    ev = coverage.source_evidence(s.read, s.load_json, s.resolve, PROJECT, d.entry)
    # 4 units: [1-4] cut off, [1,2] ok, [3,4] cut off, [3] ok, [4] cut off
    # (once each; unit 4 is too short to split further).
    assert ev.construer_calls == 5 and ev.tokens == 5 * 60
    from neptune_memory.backfill import status
    row = status.evaluate(registry.Registry(sources=[d.entry]),
                          {KEY: status.from_coverage(ev)}).sources[0]
    assert (row["construer_calls"], row["tokens"]) == (5, 300)


def test_real_deps_settle_passes_the_skipped_units_on(monkeypatch):
    """The executor's settle names the skipped units, and the real
    Deps.settle hands them to settle.settle (a Deps.settle that did not take
    them failed with "settle failed: TypeError")."""
    seen = []
    monkeypatch.setattr(ST, "settle", lambda project, **kw: seen.append((project, kw)))
    skipped = {KEY: [{"unit": f"{KEY}:{_sha(30)}", "why": construal.ITEM_TRUNCATED}]}
    EX.Deps().settle(PROJECT, run_scope="scope/S-r", run_key="rk", source=KEY,
                     skipped=skipped, skipped_count={KEY: 1})
    assert seen == [(PROJECT, {"run_scope": "scope/S-r", "run_key": "rk", "source": KEY,
                               "paused": None, "skipped": skipped,
                               "skipped_count": {KEY: 1}})]


def test_a_failed_settle_logs_its_traceback(tmp_path, capsys):
    """A failed settle once logged only "settle failed: TypeError". The line carries the
    error and its traceback; the task's own verdict is unchanged."""
    class Broken(Deps):
        def settle(self, project, *, run_scope, run_key, source, paused=None):
            raise AssertionError("unreachable")  # an older signature, without skipped
    s, t, f, _ = _env(texts=(DEC, "no decision\n", DEC, "no decision\n"))
    tid = t.add("work")
    d = Broken(s, t, f, construer=_CutsOffUnit(3))
    res = EX.Executor(tid, deps=d, cwd=tmp_path, heartbeat_s=3600, out=io.StringIO()).run()
    assert (res.status, res.code) == ("done", 0)
    err = capsys.readouterr().err
    assert "[bf2-exec] settle failed: TypeError: " in err
    assert "Traceback (most recent call last):" in err and "unexpected keyword argument" in err


def test_a_construal_failure_out_of_the_writer_skips_its_batch(tmp_path, monkeypatch):
    """A ConstrualFailed raised by the writer itself (no halving on that
    path) skips that batch's units by name and the run goes on."""
    from neptune_memory.backfill import writer as W
    s, t, f, _ = _env(texts=(DEC, "no decision\n"))
    monkeypatch.setattr(W.Writer, "run", lambda self, units, citations=None, **kw: (
        _ for _ in ()).throw(construal.ConstrualTruncated(len(units), "pkg", 2)))
    res, d, _ = _run(s, t, f, tmp=tmp_path)
    assert (res.status, res.code) == ("done", 0)
    assert len(res.skipped) == 2 and owner_text_ok(res.reason)
    assert res.reason.startswith("read 0 of 2 items; skipped 2 because "
                                 + construal.ITEM_TRUNCATED)


def test_a_construal_failure_elsewhere_is_a_retryable_block_not_a_crash(tmp_path, monkeypatch):
    s, t, f, _ = _env()
    monkeypatch.setattr(EX.Executor, "work", lambda self, rules, entry: (_ for _ in ()).throw(
        construal.ConstrualRejected("bad", 3)))
    res, _d, _ = _run(s, t, f, tmp=tmp_path)
    assert (res.status, res.cls) == ("blocked", V.TRANSIENT) and res.code == 3
    assert res.reason == EX.CONSTRUAL_STOPPED and owner_text_ok(res.reason)
    assert t.updates[-1][1].startswith("[transient ")


def test_skipped_line_fits_the_outcome_bound_and_falls_back_to_a_count():
    fails = [construal.ItemFailure(f"{KEY}:{_sha(i)}", "construer-truncated",
                                   construal.ITEM_TRUNCATED) for i in range(1, 13)]
    line = EX.skipped_line(239, 251, fails)
    assert len(line.encode()) <= EX.OUTCOME_BYTES - 24 and owner_text_ok(line)
    assert line.startswith("read 239 of 251 items; skipped 12 because ")
    assert fails[0].unit_key in line and line.endswith(" more")
    odd = [construal.ItemFailure("code:T-0000abcd:x", "construer-truncated", "why")]
    assert EX.skipped_line(0, 1, odd) == EX.SKIPPED_COUNT.format(k=0, n=1, m=1)


def test_settle_names_skipped_units_and_a_done_source_drops_them():
    d = SettleDeps(["code:a"])
    bad = [{"unit": f"code:a:{_sha(i)}", "why": construal.ITEM_TRUNCATED} for i in (2, 5)]
    ST.settle(PROJECT, run_scope=RUN, run_key="initial", deps=d,
              skipped={"code:a": bad}, skipped_count={"code:a": 2})
    body = d.rec["body"]
    assert body["skipped"] == {"code:a": bad} and body["skipped_count"] == {"code:a": 2}
    line = next(x for x in body["lines"] if "skipped" in x)
    assert line == (f"code:a: skipped 2 items the assistant could not read: "
                    f"{bad[0]['unit']}, {bad[1]['unit']}.") and owner_text_ok(line)
    # A later settle without a list keeps it; once the source is done it goes.
    ST.settle(PROJECT, run_scope=RUN, run_key="initial", deps=d)
    assert d.rec["body"]["skipped"] == {"code:a": bad}
    d.ev["code:a"] = _done_ev()
    ST.settle(PROJECT, run_scope=RUN, run_key="initial", deps=d)
    assert "skipped" not in d.rec["body"]


@pytest.mark.parametrize("outcome", [
    "[timeout-progress 1/3] the task stopped at the time limit after making progress",
    "[transient 1/3] the source could not be read this time",
    "the backfill step hit an unexpected error"])
def test_settle_says_paused_when_the_only_work_task_is_blocked(outcome):
    """A blocked work task pauses its source whatever its class
    (nothing requeues a block yet); the record says paused, not still reading."""
    d = SettleDeps(["code:a"], tasks=[_task("work", "code:a", "blocked", outcome),
                                      _task("gate", "code:a", "backlog")])
    out = ST.settle(PROJECT, run_scope=RUN, run_key="initial", deps=d)
    assert out.verdict == "blocked"
    assert d.rec["summary"].startswith(ST.SUMMARY["blocked"])
    reason = outcome.split("] ", 1)[-1]
    assert f"code:a: paused, {reason}." in d.rec["body"]["lines"]
    assert ST.paused_tasks(d.tasks) == {"code:a": ("t-work-code:a", reason)}
    ended, _blocked, live = ST.run_view(d.tasks)
    assert not live


def test_run_view_live_unless_every_movable_task_is_blocked():
    assert ST.run_view([_task("work", "code:a", "backlog"), _task("gate", "code:a", "backlog")]
                       )[2] is True
    assert ST.run_view([_task("work", "code:a", "active")])[2] is True
    assert ST.run_view([_task("work", "code:a", "blocked", "[transient 1/3] x"),
                        _task("gate", "code:a", "backlog"),
                        _task("work", "code:b", "active")])[2] is True
    assert ST.run_view([_task("work", "code:a", "done"),
                        _task("gate", "code:a", "blocked", "[transient 1/3] y")])[2] is False


def test_settle_by_hand_reads_the_newest_run_without_moving_reported(monkeypatch):
    from neptune_memory.backfill import answers, cli
    monkeypatch.setattr(answers, "session_id", lambda: "session/s-abc")
    d = SettleDeps(["code:a"], tasks=[_task("work", "code:a", "blocked", "[config] fix it"),
                                      _task("gate", "code:a", "backlog")])
    d.newest_run = lambda scope: {"key": "initial", "id": RUN}
    out = io.StringIO()
    ctx = cli.Context(verb="settle", args=SimpleNamespace(scope="S-proj"), scope_iri=PROJECT,
                      environ={}, extra=[], out=out)
    assert ST.handler(ctx, deps=d) == cli.NEEDS_PERSON
    assert out.getvalue().strip() == ST.SUMMARY["blocked"]
    assert d.rec["body"]["reported"] is None  # a settle by hand never moves reported=


def test_a_previous_skip_list_without_its_count_does_not_break_settle():
    """The previous body is read back from the
    graph; a list with no (or a bad) count must not crash the settle."""
    d = SettleDeps(["code:a"])
    bad = [{"unit": f"code:a:{_sha(i)}", "why": construal.ITEM_TRUNCATED} for i in (1, 2)]
    ST.settle(PROJECT, run_scope=RUN, run_key="initial", deps=d, skipped={"code:a": bad})
    for broken in ({}, {"code:a": "two"}, {"code:a": 0}):
        d.rec["body"]["skipped_count"] = broken
        ST.settle(PROJECT, run_scope=RUN, run_key="initial", deps=d)
        assert d.rec["body"]["skipped_count"] == {"code:a": 2}


# ── revoke-run abandons an unfinished run ─────────────────────────────────

from neptune_memory.backfill import revoke as RV  # noqa: E402
from neptune_memory.backfill import runs as RN  # noqa: E402

WHY = "the first read listed every commit; start again with a 14-day bound"
_SUP = "http://aws.amazon.com/neptune/memory/vocab#status-superseded"


class RevokeDeps(RV.Deps, SettleDeps):
    """The run list, its tasks (TaskUpdate's CAS on not-terminal) and the
    status record double of :class:`SettleDeps`."""

    def __init__(self, tasks, *, key="initial", reported=None, created="2026-11-03T08:26:00Z"):
        SettleDeps.__init__(self, ["code:a"], tasks=tasks)
        self.key, self.reported_, self.created = key, reported, created
        self.updates = []
        self.fail_on = None

    def runs(self, scope_iri):
        rows = self.tasks
        info = RN.RunInfo(self.key, self.created, tasks=len(rows),
                          terminal=sum(1 for t in rows if t["status"].rsplit("-", 1)[-1]
                                       in RN.TERMINAL),
                          id=RUN,
                          revoked=sum(1 for t in rows if t["status"] == _SUP and
                                      (t.get("outcome") or "").startswith(RN.REVOKED_PREFIX)),
                          closed=sum(1 for t in rows if t["status"].rsplit("-", 1)[-1]
                                     in ("done", "superseded")))
        rep = (self.rec or {}).get("body") or {}
        reported = rep.get("reported") or self.reported_
        return [RN.RunInfo(info.key, info.created, info.tasks, info.terminal,
                           reported if reported == info.key else None, info.id, info.revoked,
                           info.closed)]

    def run_tasks(self, run_scope):
        assert run_scope == RUN
        return [dict(t) for t in self.tasks]

    def task_update(self, tid, *, status, outcome):
        self.updates.append((tid, status, outcome))
        if self.fail_on == tid:
            return {"error": "graph went away"}
        t = next(t for t in self.tasks if t["id"] == tid)
        if t["status"].rsplit("-", 1)[-1] in ("done", "superseded"):
            return {"error": "Cannot transition: task is in a terminal state (done/superseded)"}
        t.update(status=_SUP, outcome=outcome)
        return {}

    def who(self):
        return "jdoe"


def _run2b():
    return [_task("work", "code:a", "blocked",
                  "[timeout-progress 1/3] the task stopped at the time limit after making progress"),
            _task("gate", "code:a", "backlog")]


def test_revoke_supersedes_gate_then_work_and_reports_the_run():
    d = RevokeDeps(_run2b())
    code, line = RV.revoke(PROJECT, "initial", WHY, deps=d)
    assert (code, line) == (0, RV.STOPPED.format(run="initial")) and owner_text_ok(line)
    # Gates first: superseding the work task releases its dependents, and the
    # gate must not be submitted by that.
    assert [(t, s) for t, s, _ in d.updates] == [("t-gate-code:a", "superseded"),
                                                  ("t-work-code:a", "superseded")]
    outcome = d.updates[0][2]
    assert outcome == f"revoked: {WHY} (by jdoe at 2026-11-02T12:00:00Z)"
    assert ST.revoked_tasks(d.tasks) == {"code:a": {"why": WHY, "by": "jdoe",
                                                    "at": "2026-11-02T12:00:00Z"}}
    body = d.rec["body"]
    assert body["reported"] == "initial"  # settle moved reported=
    assert body["revoked"] == {"initial": {"run": RUN, "why": WHY, "by": "jdoe",
                                           "at": "2026-11-02T12:00:00Z"}}
    # A stopped run sends no run-end notice ("done" would be false).
    assert [k for k, _ in d.notes if k.startswith("run-")] == []
    assert "code:a: its last run was stopped by hand; the next step starts a new one." \
        in body["lines"]
    (run,) = d.runs(PROJECT)
    assert RN.settled(run) and RN.next_run_key([run], today="2026-11-03") == "inc-2026-11-03-2"


def test_revoke_twice_writes_nothing_the_second_time():
    d = RevokeDeps(_run2b())
    RV.revoke(PROJECT, "initial", WHY, deps=d)
    n, writes = len(d.updates), d.writes
    assert RV.revoke(PROJECT, "initial", WHY, deps=d) == (0, RV.ALREADY.format(run="initial"))
    assert len(d.updates) == n and d.writes == writes


def test_revoke_refuses_a_finished_run():
    d = RevokeDeps([_task("work", "code:a", "done"), _task("gate", "code:a", "done")],
                   reported="initial")
    assert RV.revoke(PROJECT, "initial", WHY, deps=d) == (2, RV.FINISHED.format(run="initial"))
    assert d.updates == [] and d.writes == 0
    # Done but not reported yet is finished too: nothing is left to stop.
    d = RevokeDeps([_task("work", "code:a", "done"), _task("gate", "code:a", "done")])
    assert RV.revoke(PROJECT, "initial", WHY, deps=d)[0] == 2 and d.updates == []


def test_revoke_refuses_while_a_step_runs():
    d = RevokeDeps([_task("work", "code:a", "active"), _task("gate", "code:a", "backlog")])
    code, line = RV.revoke(PROJECT, "initial", WHY, deps=d)
    assert (code, line) == (3, RV.RUNNING.format(run="initial")) and owner_text_ok(line)
    assert d.updates == [] and d.writes == 0


@pytest.mark.parametrize("key", ["inc-2026-11-03-9", "repair-2026-11-03-1"])
def test_revoke_unknown_or_repair_run_exit1(key):
    d = RevokeDeps(_run2b(), key="repair-2026-11-03-1" if key.startswith("repair") else "initial")
    assert RV.revoke(PROJECT, key, WHY, deps=d) == (1, RV.NO_RUN.format(run=key))
    assert d.updates == []


def test_revoke_dry_run_changes_nothing():
    d = RevokeDeps(_run2b())
    code, line = RV.revoke(PROJECT, "initial", WHY, deps=d, dry_run=True)
    assert (code, line) == (0, RV.WOULD.format(run="initial", n=2)) and owner_text_ok(line)
    assert d.updates == [] and d.writes == 0 and d.creates == 0


def test_a_stop_cut_short_is_finished_by_running_it_again():
    d = RevokeDeps(_run2b())
    d.fail_on = "t-work-code:a"
    assert RV.revoke(PROJECT, "initial", WHY, deps=d) == (1, RV.PARTLY.format(run="initial"))
    assert d.writes == 0  # nothing reported while a task is still open
    (run,) = d.runs(PROJECT)
    assert RN.revoked(run) and not RN.settled(run)
    d.fail_on = None
    assert RV.revoke(PROJECT, "initial", WHY, deps=d)[0] == 0
    assert d.rec["body"]["reported"] == "initial"


def test_a_stop_whose_record_write_failed_is_reported_on_the_next_try():
    d = RevokeDeps(_run2b())
    real = d.update
    d.update = lambda rid, **kw: (_ for _ in ()).throw(RuntimeError("s3 down"))
    with pytest.raises(RuntimeError):
        RV.revoke(PROJECT, "initial", WHY, deps=d)
    d.update = real
    assert RV.revoke(PROJECT, "initial", WHY, deps=d) == (0, RV.STOPPED.format(run="initial"))
    assert d.rec["body"]["reported"] == "initial"
    assert d.rec["body"]["revoked"]["initial"] == {"run": RUN, "why": WHY, "by": "jdoe",
                                                   "at": "2026-11-02T12:00:00Z"}


def test_settle_by_hand_after_a_revoke_says_stopped_not_paused():
    d = RevokeDeps(_run2b())
    RV.revoke(PROJECT, "initial", WHY, deps=d)
    out = ST.settle(PROJECT, run_scope=RUN, deps=d)
    assert out.verdict == "incomplete"
    assert d.rec["body"]["reported"] == "initial"  # kept
    assert "initial" in d.rec["body"]["revoked"]   # kept from the previous body
    assert not any("paused" in x for x in d.rec["body"]["lines"])


def test_revoke_verb_args_session_and_reason(monkeypatch):
    from neptune_memory.backfill import answers, cli, verbs
    assert verbs.HANDLERS["revoke-run"] is RV.handler

    def run(extra, session="session/s-abc"):
        monkeypatch.setattr(answers, "session_id", lambda: session)
        out = io.StringIO()
        ctx = cli.Context(verb="revoke-run", args=SimpleNamespace(scope="S-proj"),
                          scope_iri=PROJECT, environ={}, extra=extra, out=out)
        d = RevokeDeps(_run2b())
        return RV.handler(ctx, deps=d), out.getvalue(), d
    code, text, d = run(["--run", "initial", "--reason", WHY], session=None)
    assert code == cli.ERROR and d.updates == []
    code, text, d = run(["--run", "initial"])
    assert code == cli.ERROR and d.updates == []
    code, text, d = run(["--run", "initial", "--reason", "too short"])
    assert code == cli.ERROR and RV.BAD_REASON in text and d.updates == []
    code, text, d = run(["--run", "initial", "--reason", WHY])
    assert code == cli.OK and text.strip() == RV.STOPPED.format(run="initial")
    assert len(d.updates) == 2
    code, text, d = run(["--run", "initial", "--reason", WHY, "--dry-run"])
    assert code == cli.OK and d.updates == []


def test_a_dry_run_on_a_stop_left_unreported_says_what_it_would_do():
    """Every task is stopped but the record write
    failed; a dry run must not claim the stop was completed."""
    d = RevokeDeps(_run2b())
    real = d.update
    d.update = lambda rid, **kw: (_ for _ in ()).throw(RuntimeError("s3 down"))
    with pytest.raises(RuntimeError):
        RV.revoke(PROJECT, "initial", WHY, deps=d)
    d.update = real
    code, line = RV.revoke(PROJECT, "initial", WHY, deps=d, dry_run=True)
    assert (code, line) == (0, RV.WOULD_REPORT.format(run="initial")) and owner_text_ok(line)
    assert d.writes == 0


def test_revoke_refuses_a_settled_run_but_stops_a_reported_run_step_would_resume():
    """A settled run (every task terminal, reported) is finished:
    step starts the next run anyway, so the stop is refused. A run the record
    reports but whose gate still waits on a blocked work task is resumed by
    step (runs.settled is false), so it can be stopped."""
    d = RevokeDeps([_task("work", "code:a", "blocked", "[config] fix it"),
                    _task("gate", "code:a", "blocked", "[config] fix it")], reported="initial")
    (run,) = d.runs(PROJECT)
    assert RN.settled(run)
    assert RV.revoke(PROJECT, "initial", WHY, deps=d) == (2, RV.FINISHED.format(run="initial"))
    assert d.updates == [] and d.writes == 0
    d = RevokeDeps([_task("work", "code:a", "blocked", "[config] fix it"),
                    _task("gate", "code:a", "backlog")], reported="initial")
    (run,) = d.runs(PROJECT)
    assert run.reported == "initial" and not RN.settled(run)
    assert RV.revoke(PROJECT, "initial", WHY, deps=d)[0] == 0 and len(d.updates) == 2


# ── the fetcher's errors reach the worker log ─────────────────────────────

GIT_LINE = "fatal: could not fetch 0000abcdef12 from promisor remote"


def _fake_fetcher(root, body):
    """A ``<root>/bin/neptune-memory-fetch`` that runs ``body`` (Python) as the
    fetcher child: argv_for maps argv[0] to it, as it does for the real one."""
    exe = root / "bin" / FP.ENTRY
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_text(f"#!{sys.executable}\nimport json, sys\n" + textwrap.dedent(body))
    exe.chmod(0o755)
    return exe


@pytest.mark.parametrize("body", [
    # No error line: the reader just dies (EOF path).
    f"sys.stderr.write({GIT_LINE!r} + '\\n'); sys.stderr.flush(); sys.exit(1)\n",
    # The fetcher's own error line, then exit.
    f"sys.stdin.readline()\nsys.stderr.write({GIT_LINE!r} + '\\n'); sys.stderr.flush()\n"
    "print(json.dumps({'k': 'error', 'class': 'transient', 'detail': 'GitError: git show'}),"
    " flush=True)\nsys.exit(1)\n",
], ids=["eof", "error-line"])
def test_fetch_problem_carries_the_fetchers_stderr(tmp_path, body):
    """A block [transient] once named no git error, because the
    fetcher's stderr went to DEVNULL. A fetcher that writes a
    known line to stderr and exits non-zero yields a FetchProblem whose
    detail carries that line."""
    _fake_fetcher(tmp_path, body)
    pf = FP.ProcessFetch(CMD, FETCH_KEY, root=tmp_path)
    try:
        with pytest.raises(FP.FetchProblem) as got:
            pf.list(None, None)
    finally:
        pf.close()
    assert got.value.cls == "transient"
    assert GIT_LINE in got.value.detail


def test_fetch_problem_stderr_is_bounded_and_redacted(tmp_path):
    """The captured stderr is the last 4 KB only, and goes through the
    redactors first (a secret in it never reaches the worker log)."""
    secret = "aws_secret_access_key=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
    _fake_fetcher(tmp_path, f"""
        sys.stderr.write('x' * 200000 + '\\n')
        sys.stderr.write({secret!r} + '\\n' + {GIT_LINE!r} + '\\n')
        sys.stderr.flush(); sys.exit(1)
    """)
    pf = FP.ProcessFetch(CMD, FETCH_KEY, root=tmp_path)
    try:
        with pytest.raises(FP.FetchProblem) as got:
            pf.list(None, None)
    finally:
        pf.close()
    detail = got.value.detail
    assert GIT_LINE in detail
    assert "wJalrXUtnFEMI" not in detail and "[REDACTED]" in detail
    assert len(detail.encode("utf-8")) <= FP.STDERR_TAIL_BYTES + 512


def _failing_fetch(f, at=2, text=GIT_LINE):
    """FakeCode whose ``at``-th fetched unit fails the way a stalled git show
    does: the fetcher turns it into one transient error line."""
    real = f.fetch_unit
    seen = []

    def fetch_unit(ref):
        seen.append(ref.key)
        if len(seen) == at:
            raise RuntimeError(text)
        return real(ref)
    f.fetch_unit = fetch_unit
    return seen


def test_fetch_problem_is_logged_with_detail_unit_source_and_attempt(tmp_path, capsys):
    """The executor's FetchProblem branch writes the detail, the
    unit in flight, the source key and the attempt to the worker output
    (stderr, which worker-loop pumps into output.log) before it blocks."""
    s, t, f, _ = _env()
    seen = _failing_fetch(f)
    tid = t.add("work", gen=2)
    res = EX.Executor(tid, deps=Deps(s, t, f), cwd=tmp_path, heartbeat_s=3600).run()
    assert (res.status, res.cls) == ("blocked", V.TRANSIENT)
    err = capsys.readouterr().err
    line = next(l for l in err.splitlines() if "FetchProblem" in l)
    assert GIT_LINE in line
    assert f"source={KEY}" in line and f"unit={seen[1]}" in line and "attempt=2" in line


def test_listing_fetch_problem_names_the_listing(tmp_path, capsys):
    s, t, f, _ = _env()

    def broken(wm=None, horizon_us=None):
        raise RuntimeError(GIT_LINE)
    f.list_units = broken
    res, _, _ = _run(s, t, f, tmp=tmp_path)
    assert (res.status, res.cls) == ("blocked", V.TRANSIENT)
    line = next(l for l in capsys.readouterr().err.splitlines() if "FetchProblem" in l)
    assert GIT_LINE in line and "unit=listing" in line and "attempt=1" in line


@pytest.mark.parametrize("gen,shown", [(1, "1/3"), (2, "2/3"), (3, "3/3"), (5, "3/3")])
def test_transient_block_renders_the_real_attempt(tmp_path, gen, shown):
    """Every requeue-class block read [transient 1/3], whatever
    the attempt. The count is the task's dispatch_gen (one Submit per
    attempt), shown capped at 3."""
    s, t, f, _ = _env()
    _failing_fetch(f)
    tid = t.add("work", gen=gen)
    res = EX.Executor(tid, deps=Deps(s, t, f), cwd=tmp_path, heartbeat_s=3600).run()
    assert res.cls == V.TRANSIENT
    assert t.updates[-1] == ("blocked",
                             f"[transient {shown}] the source could not be read this time")


def test_config_block_has_no_attempt_count(tmp_path):
    s, t, f, _ = _env()
    tid = t.add("work", gen=2)
    res = EX.Executor(tid, deps=Deps(s, t, f, v2=False), cwd=tmp_path, heartbeat_s=3600).run()
    assert res.cls == V.CONFIG and t.updates[-1][1] == "[config] " + EX.NOT_V2


class _Clock:
    """worker-loop's clock: ``time()`` can jump (a host sleep moves the wall
    clock) while ``monotonic()`` only moves with ``sleep()``."""

    def __init__(self, jump_after=None, jump=0.0):
        self.wall, self.mono = 1_800_000_000.0, 500.0
        self.jump_after, self.jump = jump_after, jump

    def time(self):
        return self.wall

    def monotonic(self):
        return self.mono

    def sleep(self, s):
        self.wall += s
        self.mono += s
        if self.jump_after is not None and self.mono - 500.0 >= self.jump_after:
            self.wall += self.jump  # the host slept: only the wall clock moved
            self.jump_after = None

    def __getattr__(self, name):
        return getattr(time, name)


def _clocked_branch(monkeypatch, tmp_path, clock, *, runs_for, idle="900"):
    """worker-loop's executor branch over a child that never touches the
    progress file and exits on its own after ``runs_for`` monotonic seconds."""
    wl = _worker_loop(monkeypatch)
    signals = []

    class Child:
        pid = 999998
        stdout = io.BytesIO(b"")

        def __init__(self):
            self.returncode = None
            self.until = clock.mono + runs_for

        def poll(self):
            if self.returncode is None and clock.mono >= self.until:
                self.returncode = 0
            return self.returncode

        def wait(self, timeout=None):
            return self.poll()

    monkeypatch.setattr(wl, "time", clock)
    monkeypatch.setattr(wl.subprocess, "Popen", lambda *a, **k: Child())
    monkeypatch.setattr(wl, "_signal_child", signals.append)
    monkeypatch.setattr(wl, "_start_redacting_pump",
                        lambda src, fd: SimpleNamespace(join=lambda timeout=None: None,
                                                        is_alive=lambda: False))
    monkeypatch.setattr(wl, "_wait_child", lambda: None)
    monkeypatch.setattr(wl, "_run_dir", tmp_path)
    monkeypatch.setenv("NM_TEST_IDLE_TIMEOUT_S", idle)
    monkeypatch.setattr(wl, "BF2_KILL_GRACE_S", 0.2)
    updates = []
    monkeypatch.setattr(wl, "TaskUpdate", lambda **kw: updates.append(kw) or "{}")
    monkeypatch.setattr(wl, "_is_task_terminal", lambda tid: False)
    monkeypatch.setattr(wl, "_log_metric", lambda *a, **k: None)
    wl._run_bf2_executor("https://g/task/T-abc", {"title": "backfill-v2 work: code:pkg"})
    return signals, updates


def test_a_host_sleep_does_not_read_as_idleness(monkeypatch, tmp_path):
    """The idle deadline used time.time(), so a host sleep longer
    than the idle timeout read as idleness and the attempt was reaped on wake.
    The wall clock jumps 2000 s (asleep) while the monotonic clock advances
    10 s: the worker is not stopped."""
    clock = _Clock(jump_after=2.0, jump=2000.0)
    signals, updates = _clocked_branch(monkeypatch, tmp_path, clock, runs_for=10.0)
    assert clock.wall - 1_800_000_000.0 > 2000  # the jump happened
    assert signals == []
    assert not any(str(u.get("outcome", "")).startswith("[timeout") for u in updates)


def test_real_idleness_on_the_monotonic_clock_is_still_reaped(monkeypatch, tmp_path):
    """The same branch, no sleep: 1000 monotonic seconds with no progress
    pass the 900 s idle deadline and the child is stopped [timeout]."""
    import signal as sig
    clock = _Clock()
    signals, updates = _clocked_branch(monkeypatch, tmp_path, clock, runs_for=1000.0)
    assert sig.SIGTERM in signals
    assert updates and updates[0]["outcome"].startswith("[timeout ")


def test_a_failed_unit_read_names_its_key_on_the_error_line():
    """The fetcher names the unit it failed on (the executor batches, so it
    cannot tell which unit of an unstreamed answer failed)."""
    f = FakeCode([DEC, DEC, DEC])
    refs = f._refs()
    _failing_fetch(f)
    out = io.StringIO()
    FP.Session(f, "code").serve(json.dumps({"op": "fetch",
                                            "refs": [r.model_dump() for r in refs]}), out.write)
    err = json.loads(out.getvalue().splitlines()[-1])
    assert (err["k"], err["key"]) == ("error", refs[1].key)
    with pytest.raises(FP.FetchProblem) as got:
        list(FP._fetched([err], KEY))
    assert got.value.unit == refs[1].key
    lines, _ = FP.Session(f, "code").handle({"op": "list", "watermark": None, "window": None})
    assert all("key" not in l for l in lines)


def test_a_secret_cut_by_the_error_line_bound_never_reaches_the_log(tmp_path, capsys):
    """The fetcher once cut an error to 200 characters before
    any redaction, so a key straddling the cut left a fragment no pattern
    matches; now that the detail reaches the worker log, it is redacted
    first and cut after."""
    s, t, f, _ = _env()
    # The key starts at character 190 of 200: the cut keeps "AKIAIOSFOD".
    _failing_fetch(f, text="x" * 189 + " AKIAIOSFODNN7EXAMPLE tail")
    tid = t.add("work")
    res = EX.Executor(tid, deps=Deps(s, t, f), cwd=tmp_path, heartbeat_s=3600).run()
    assert res.cls == V.TRANSIENT
    err = capsys.readouterr().err
    assert "FetchProblem" in err and "AKIAIOSFO" not in err


def test_process_fetch_close_closes_every_pipe(tmp_path):
    """close() once closed stdin and waited, but left the
    child's stdout open (an unclosed-file ResourceWarning per fetch); the new
    stderr pipe is closed by its drain thread."""
    _fake_fetcher(tmp_path, "sys.stderr.write('bye\\n'); sys.exit(0)\n")
    pf = FP.ProcessFetch(CMD, FETCH_KEY, root=tmp_path)
    pf.close()
    pf._stderr_pump.join(timeout=5)
    assert pf.proc.stdin.closed and pf.proc.stdout.closed and pf.proc.stderr.closed


# ── one exec outlives its host keys ─────────────────────────────────────
#
# A work task can outlive the keys it started with: a construer client built
# once at the start from the static keys in ~/.aws/credentials gets
# ExpiredTokenException partway through. Before, the executor exited 4 with
# no verdict written (the supervisor then recorded "failed worker_crashed"),
# no stop line, no construer totals, and a result line of status "" units 0.
# These rows run the real BedrockConstruer over
# fake boto3 sessions: each boto3.Session() stands for one read of the
# credentials file, and a client from an old read answers ExpiredToken once
# the keys it holds have expired.

_CFG = None


def _bedrock_cfg():
    from neptune_memory.backfill.construer_bedrock import ConstruerConfig
    return ConstruerConfig(model_id="us.anthropic.claude-sonnet-5-5", region="us-east-1",
                           account="111122223333")


class _Keys:
    """The credentials file over time: ``reads`` boto3 sessions were made;
    keys read by session ``i`` expire after ``good[i]`` calls (None: never)."""

    def __init__(self, good):
        import threading
        self.good = list(good)
        self.reads = 0
        self.calls = []
        self.lock = threading.Lock()
        self.prompt = threading.local()
        self.stub = _stub_construer.StubConstruer("fixed")

    def session(self, *a, **kw):
        with self.lock:
            i = self.reads
            self.reads += 1
        keys = self

        class _Client:
            used = 0

            def invoke_model(self, **kw):
                from botocore.exceptions import ClientError
                with keys.lock:
                    keys.calls.append(i)
                    limit = keys.good[i] if i < len(keys.good) else None
                    self.used += 1
                    expired = limit is not None and self.used > limit
                if expired:
                    raise ClientError({"Error": {
                        "Code": "ExpiredTokenException",
                        "Message": "The security token included in the request is expired "
                                   "(key ASIAQ3EXAMPLEKEY0001)"}}, "InvokeModel")
                text = keys.stub.complete(keys.prompt.value).text
                return {"body": io.BytesIO(json.dumps(
                    {"content": [{"type": "text", "text": text}],
                     "stop_reason": "end_turn"}).encode())}

        return SimpleNamespace(client=lambda *a, **kw: _Client())


def _bedrock(monkeypatch, keys):
    """The production construer (``from_config`` with no session), over
    ``keys``' fake sessions; the prompt reaches the fake client thread-locally
    (the stub answers from the prompt's units)."""
    import boto3
    from neptune_memory.backfill.construer_bedrock import BedrockConstruer
    monkeypatch.setattr(boto3, "Session", keys.session)

    class Capturing(BedrockConstruer):
        def complete(self, prompt):
            keys.prompt.value = prompt
            return super().complete(prompt)
    return Capturing.from_config(_bedrock_cfg())


def test_keys_expiring_mid_run_the_next_batch_completes(tmp_path, monkeypatch):
    """15 units, two write batches. The keys read at the start
    expire after the first batch's call; the second batch's call is answered
    ExpiredToken, the construer reads the credentials file again and the run
    finishes in this one exec instead of exit 4."""
    keys = _Keys(good=[1, None])
    s, t, f, _ = _env(texts=[DEC] * 15)
    res, d, _ = _run(s, t, f, tmp=tmp_path, construer=_bedrock(monkeypatch, keys))
    assert (res.status, res.code, res.reason) == ("done", 0, "read 15 of 15 items")
    assert t.updates[-1] == ("done", "read 15 of 15 items")
    assert keys.reads == 2 and keys.calls == [0, 0, 1]


def test_keys_that_stay_expired_block_auth_with_the_verdict_written(tmp_path, monkeypatch,
                                                                    capsys):
    """When the keys read again are expired too, the attempt
    writes ``blocked [auth]`` through the fenced update before exit 4
    ("blocked, never failed"), so the supervisor never records it as a crash.
    The worker log names the error (redacted), the class and the
    real counts, the construer totals are printed, and the result line says
    what was written."""
    keys = _Keys(good=[1, 0, 0])
    s, t, f, _ = _env(texts=[DEC] * 15)
    res, d, _ = _run(s, t, f, tmp=tmp_path, construer=_bedrock(monkeypatch, keys))
    assert (res.status, res.cls, res.code) == ("blocked", V.AUTH, 4)
    assert t.updates[-1] == ("blocked", "[auth] " + EX.SIGN_IN["aws"])
    assert (res.units, res.covered) == (15, 12)
    err = capsys.readouterr().err
    stop = [l for l in err.splitlines() if l.startswith("[bf2-exec] stopped:")]
    assert len(stop) == 1, err
    assert "ClientError" in stop[0] and "ExpiredTokenException" in stop[0]
    assert "verdict=auth" in stop[0] and "covered=12/15" in stop[0]
    assert "ASIAQ3EXAMPLEKEY0001" not in err
    assert any(l.startswith("[bf2-exec] construer calls=") for l in err.splitlines())
    line = json.loads(res.line()[len(EX.RESULT_PREFIX):])
    assert (line["status"], line["verdict_class"], line["units"], line["covered"]) == \
        ("blocked", "auth", 15, 12)


def test_an_unexpected_error_names_its_class_message_and_counts(tmp_path, capsys):
    """Every non-zero exit logs the exception class and message
    (redacted), the verdict class and the real counts."""
    s, t, f, _ = _env(texts=[DEC] * 15)
    stub = _stub_construer.StubConstruer("fixed")
    n = {"calls": 0}

    class Breaks:
        name = "stub"

        def complete(self, prompt):
            n["calls"] += 1
            if n["calls"] > 1:
                raise RuntimeError("the socket broke near AKIAIOSFODNN7EXAMPLE")
            return stub.complete(prompt)

        def describe(self):
            return stub.describe()
    res, d, _ = _run(s, t, f, tmp=tmp_path, construer=Breaks())
    assert (res.status, res.cls, res.code) == ("blocked", None, 1)
    err = capsys.readouterr().err
    stop = [l for l in err.splitlines() if l.startswith("[bf2-exec] stopped:")]
    assert len(stop) == 1, err
    assert "RuntimeError: the socket broke near" in stop[0]
    assert "verdict=none" in stop[0] and "covered=12/15" in stop[0]
    assert "AKIAIOSFODNN7EXAMPLE" not in err
    assert any(l.startswith("[bf2-exec] construer calls=") for l in err.splitlines())
    line = json.loads(res.line()[len(EX.RESULT_PREFIX):])
    assert (line["status"], line["units"], line["covered"]) == ("blocked", 15, 12)


@pytest.mark.parametrize("secret", [
    "https://g-example001.us-west-2.neptune-graph.amazonaws.com",
    "arn:aws:sts::111122223333:assumed-role/Admin/worker",
])
def test_a_graph_error_logs_no_endpoint_or_arn(tmp_path, capsys, secret):
    """The stop lines print the exception message, and
    a graph or STS error names the graph endpoint (an infrastructure secret,
    graph._sanitize_error) or an account's role ARN. The line keeps the
    message but never either value."""
    s, t, f, _ = _env(texts=[DEC] * 15)
    stub = _stub_construer.StubConstruer("fixed")
    n = {"calls": 0}

    class Breaks:
        name = "stub"

        def complete(self, prompt):
            n["calls"] += 1
            if n["calls"] > 1:
                raise RuntimeError(f'Could not connect to "{secret}/opencypher"')
            return stub.complete(prompt)

        def describe(self):
            return stub.describe()
    res, _d, _ = _run(s, t, f, tmp=tmp_path, construer=Breaks())
    assert res.code == 1
    err = capsys.readouterr().err
    stop = [l for l in err.splitlines() if l.startswith("[bf2-exec] stopped:")]
    assert len(stop) == 1 and "RuntimeError: Could not connect to" in stop[0], err
    assert secret not in err and "111122223333" not in err
    assert "g-example002" not in err


def test_an_unwritable_auth_verdict_still_logs_and_says_unwritten(tmp_path, monkeypatch,
                                                                  capsys):
    """When the memory service's own sign-in has expired too, the verdict
    cannot be written: the attempt still logs why and its result line says
    nothing was written (never an empty status)."""
    keys = _Keys(good=[1, 0, 0])
    s, t, f, _ = _env(texts=[DEC] * 15)
    construer = _bedrock(monkeypatch, keys)
    real = t.update

    def update(tid, *, gen, status, outcome):
        if status is not None:
            raise RuntimeError("An error occurred (ExpiredTokenException) when calling "
                               "ExecuteQuery")
        return real(tid, gen=gen, status=status, outcome=outcome)
    t.update = update
    res, d, _ = _run(s, t, f, tmp=tmp_path, construer=construer)
    assert res.code == 4 and res.cls == V.AUTH
    err = capsys.readouterr().err
    assert "[bf2-exec] terminal update failed: RuntimeError" in err
    line = json.loads(res.line()[len(EX.RESULT_PREFIX):])
    assert line["status"] == "unwritten" and (line["units"], line["covered"]) == (15, 12)


@pytest.mark.parametrize("case,status", [("read-auth", "unwritten"), ("read-boom", "unwritten"),
                                         ("lease", "lease-lost")])
def test_the_result_status_is_never_empty(tmp_path, case, status):
    s, t, f, _ = _env()
    if case == "lease":
        tid = t.add("work", gen=2, claimed=1)
        d = Deps(s, t, f)
    else:
        tid = t.add("work")
        d = Deps(s, t, f)
        err = RuntimeError("ExpiredTokenException" if case == "read-auth" else "boom")

        def failing(cypher, params):
            raise err
        d.read = failing
    res = EX.Executor(tid, deps=d, cwd=tmp_path, heartbeat_s=3600).run()
    line = json.loads(res.line()[len(EX.RESULT_PREFIX):])
    assert line["status"] == status


def test_the_store_reads_keys_again_once_on_an_expired_s3_call(monkeypatch):
    """The graph side: Neptune queries already drop the cached
    clients and retry once on a credential error (graph._raw_query), but the
    backfill's own S3 calls (manifest and construal JSON) had no retry, so
    right after the construer read new keys the next upload still signed
    with the expired ones."""
    from neptune_memory.backfill.writer import GraphStore
    calls, refreshed = [], []

    def flaky(kind):
        def call(*a, **kw):
            calls.append(kind)
            if calls.count(kind) == 1:
                raise RuntimeError("An error occurred (ExpiredToken) when calling the "
                                   f"{kind} operation")
            return "s3://b/k" if kind == "PutObject" else b"{}"
        return call
    monkeypatch.setattr(graph, "_upload_resource_to_s3", flaky("PutObject"))
    monkeypatch.setattr(graph, "_fetch_content", flaky("GetObject"))
    monkeypatch.setattr(graph, "_refresh_credentials_for_retry",
                        lambda: refreshed.append(1))
    gs = GraphStore()
    assert gs.upload_json("resource/R-x", "m.json", b"{}") == "s3://b/k"
    assert gs.load_json("s3://b/k") == b"{}"
    assert calls == ["PutObject", "PutObject", "GetObject", "GetObject"]
    assert len(refreshed) == 2
    # Anything else is not retried.
    monkeypatch.setattr(graph, "_fetch_content",
                        lambda uri: (_ for _ in ()).throw(RuntimeError("NoSuchKey")))
    with pytest.raises(RuntimeError, match="NoSuchKey"):
        gs.load_json("s3://b/other")
    assert len(refreshed) == 2


def test_threads_that_fail_on_the_same_expired_keys_refresh_them_once(monkeypatch):
    """The coverage check fetches from up to 12 threads; when the
    keys expire every thread's fetch fails at once. One thread drops the
    clients and vends the keys again; the others wait for it and retry with
    the new keys, so the vend runs once, not once per thread, under the
    lock that making the S3 client takes."""
    import threading
    import time
    from neptune_memory.backfill import writer as WR
    workers = 12
    barrier = threading.Barrier(workers)
    refreshed, fresh = [], threading.Event()
    lock_held = []

    def refresh():
        lock_held.append(graph._client_lock._is_owned())
        refreshed.append(1)
        time.sleep(0.05)
        fresh.set()
    monkeypatch.setattr(graph, "_refresh_credentials_for_retry", refresh)

    def call():
        if not fresh.is_set():
            barrier.wait(timeout=10)
            raise RuntimeError("An error occurred (ExpiredToken) when calling GetObject")
        return b"{}"
    got = []
    threads = [threading.Thread(target=lambda: got.append(WR._keys_read_again(call)))
               for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert got == [b"{}"] * workers
    assert len(refreshed) == 1 and lock_held == [True]
    # The next expiry is a new generation: refreshed again, once.
    fresh.clear()
    barrier.reset()
    threads = [threading.Thread(target=lambda: got.append(WR._keys_read_again(call)))
               for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert len(refreshed) == 2 and len(got) == 2 * workers


@pytest.mark.parametrize("getter,cache", [("_get_s3v", "_s3v_client"),
                                          ("_get_bedrock", "_bedrock")])
def test_s3v_and_bedrock_clients_are_made_under_the_refresh_lock(monkeypatch, getter, cache):
    """The S3 Vectors and Bedrock clients are made under
    ``_client_lock``, as the S3 client is. Many threads asking at once make
    one client, and a thread that asks while a credential refresh holds the
    lock waits for it, so it never caches a client made from the keys being
    replaced."""
    import threading
    import time
    import boto3
    keys = {"now": "old"}
    built, lock_held = [], []

    class FakeSession:
        def __init__(self, **kw):
            self.keys = keys["now"]

        def client(self, name, **kw):
            lock_held.append(graph._client_lock._is_owned())
            time.sleep(0.02)  # widen the window two unlocked builders would race in
            built.append(self.keys)
            return SimpleNamespace(service=name, keys=self.keys)
    monkeypatch.setattr(boto3, "Session", FakeSession)
    monkeypatch.setattr(graph, cache, None)
    get = getattr(graph, getter)

    workers = 12
    barrier = threading.Barrier(workers)
    got = []

    def ask():
        barrier.wait(timeout=10)
        got.append(get())
    threads = [threading.Thread(target=ask) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert len(got) == workers and len({id(c) for c in got}) == 1
    assert built == ["old"] and lock_held == [True]

    # A refresh holds the lock while it drops the clients and vends new keys;
    # a thread that asks meanwhile gets a client made from the new keys.
    dropped, asked = threading.Event(), threading.Event()
    late = []

    def refresh():
        with graph._client_lock:
            graph._invalidate_clients()
            dropped.set()
            asked.wait(timeout=10)
            time.sleep(0.05)
            keys["now"] = "new"

    def ask_during_refresh():
        dropped.wait(timeout=10)
        asked.set()
        late.append(get())
    r = threading.Thread(target=refresh)
    a = threading.Thread(target=ask_during_refresh)
    r.start()
    a.start()
    r.join(timeout=20)
    a.join(timeout=20)
    assert [c.keys for c in late] == ["new"]
    assert built == ["old", "new"] and lock_held == [True, True]


def test_settle_names_the_failed_work_task_not_its_gate():
    """A work task FAILED worker_crashed and its gate BLOCKED
    Dependency failed. The record pauses the source on the work task with a
    plain line, never the raw token or the gate's graph id."""
    rows = [_task("gate", "code:a", "blocked", "Dependency failed: https://g/task/T-0000abcdef12"),
            _task("work", "code:a", "failed", "worker_crashed")]
    assert ST.paused_tasks(rows) == {"code:a": (
        "t-work-code:a", "the backfill step stopped before it finished")}
    d = SettleDeps(["code:a"], tasks=rows)
    out = ST.settle(PROJECT, run_scope=RUN, run_key="initial", deps=d)
    assert out.verdict == "blocked"
    assert "code:a: paused, the backfill step stopped before it finished." in \
        d.rec["body"]["lines"]


def test_retry_starts_a_failed_step_and_its_blocked_gate_again():
    """``settle --retry`` moves a FAILED work task and the
    gate blocked on it back to backlog and submits both, work first (the
    supervisor's crash reaper writes failed; server TaskUpdate allows
    failed -> backlog)."""
    tasks = {"r1": [_task("gate", "code:a", "blocked", "Dependency failed: https://g/task/T-1"),
                    _task("work", "code:a", "failed", "worker_crashed")]}
    d = RetryFake(["r1"], tasks)
    assert ST.retry(PROJECT, "code:a", deps=d) == 2
    assert d.calls == [("TaskUpdate", "t-work-code:a", "backlog"), ("Submit", "t-work-code:a"),
                       ("TaskUpdate", "t-gate-code:a", "backlog"), ("Submit", "t-gate-code:a")]


# ── the time estimate and the learned rate ──────────────────────────────
# The work task lists its source, writes the list of items, and before the
# first item says how long it will take (worker log; the status command shows
# the same from the list). Each attempt that covered at least
# ``EX.RATE_MIN_UNITS`` items records its seconds per item for its family on
# this computer (local_status rates file); the next estimate uses it.

from neptune_memory.backfill import local_status as LS  # noqa: E402


class _ItemClock:
    def __init__(self):
        self.t = time.time()


class _ClockCode(FakeCode):
    """Every item fetched takes ``per_unit`` seconds on the test clock."""

    def __init__(self, texts, clock, per_unit=30.0, gaps=None):
        super().__init__(texts)
        self.clock, self.per_unit = clock, per_unit
        #: item number (1-based, in fetch order) -> extra seconds before it,
        #: a host sleep or a long stall between two items.
        self.gaps, self._nth = dict(gaps or {}), 0

    def fetch_unit(self, ref):
        self._nth += 1
        self.clock.t += self.per_unit + self.gaps.get(self._nth, 0.0)
        return super().fetch_unit(ref)


class _ClockDeps(Deps):
    def __init__(self, *a, clock, **kw):
        super().__init__(*a, **kw)
        self.clock = clock

    def now(self):
        return self.clock.t


class _ExpiresAfter:
    """A construer whose sign-in expires after ``calls`` model calls."""

    def __init__(self, calls):
        self.inner = _stub_construer.StubConstruer("fixed")
        self.calls, self.n = calls, 0
        self.name = getattr(self.inner, "name", "stub")

    def complete(self, prompt):
        self.n += 1
        if self.n > self.calls:
            raise RuntimeError("An error occurred (ExpiredTokenException) when calling the "
                               "InvokeModel operation")
        return self.inner.complete(prompt)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def _clock_run(tmp_path, n, *, per_unit=30.0, gaps=None, **kw):
    clock = _ItemClock()
    s, t = _store(), Tasks()
    f = _ClockCode([DEC] * n, clock, per_unit, gaps)
    tid = t.add("work")
    d = _ClockDeps(s, t, f, clock=clock, **kw)
    res = EX.Executor(tid, deps=d, cwd=tmp_path, heartbeat_s=3600, out=io.StringIO()).run()
    return res, d


def test_work_logs_the_time_estimate_after_listing_before_the_first_item(tmp_path, capsys):
    s, t, f, _ = _env()
    res, d, _ = _run(s, t, f, tmp=tmp_path)
    assert res.status == "done"
    err = capsys.readouterr().err.splitlines()
    est = [l for l in err if l.startswith("[bf2-exec] estimate: ")]
    assert est == ["[bf2-exec] estimate: code:pkg: 3 items, ~1m of reading if nothing stops "
                   "it, at 24.7 s per item (code, measured); one worker reads this source, "
                   "one item at a time"]
    assert owner_text_ok(est[0][len("[bf2-exec] estimate: "):])


class _LoggedFetchCode(FakeCode):
    """FakeCode that marks each item read on stderr, so a test can see the
    order of the estimate line and the first read."""

    def fetch_unit(self, ref):
        print(f"[test] fetch {ref.unit_id}", file=sys.stderr)
        return super().fetch_unit(ref)


def test_work_logs_the_estimate_before_the_first_item_is_read(tmp_path, capsys):
    s, t = _store(), Tasks()
    f = _LoggedFetchCode([DEC, "no decision\n", DEC])
    res, d, _ = _run(s, t, f, tmp=tmp_path)
    assert res.status == "done"
    err = capsys.readouterr().err.splitlines()
    est_at = [i for i, l in enumerate(err) if l.startswith("[bf2-exec] estimate: ")]
    fetch_at = [i for i, l in enumerate(err) if l.startswith("[test] fetch ")]
    assert len(est_at) == 1 and len(fetch_at) == 3
    assert est_at[0] < fetch_at[0]


def test_a_rate_whose_family_cannot_be_named_never_changes_the_verdict(tmp_path, capsys,
                                                                      monkeypatch):
    """``_record_rate`` runs in ``work``'s finally: anything it raises would
    replace the attempt's verdict, so the family lookup is guarded too."""
    from neptune_memory.backfill import status as _status

    def broken(key):
        raise RuntimeError("no family")
    res0, _ = _clock_run(tmp_path / "a", 12)
    assert (res0.status, res0.code) == ("done", 0)
    capsys.readouterr()
    monkeypatch.setattr(_status, "family", broken)
    clock = _ItemClock()
    s, t = _store(), Tasks()
    f = _ClockCode([DEC] * 12, clock)
    tid = t.add("work")
    d = _ClockDeps(s, t, f, clock=clock)
    res = EX.Executor(tid, deps=d, cwd=tmp_path, heartbeat_s=3600, out=io.StringIO()).run()
    assert (res.status, res.code) == ("done", 0)
    assert "[bf2-exec] rate not recorded: RuntimeError" in capsys.readouterr().err


def test_work_estimate_uses_the_rate_learned_on_this_computer(tmp_path, capsys):
    LS.record_rate("code", 144, 144 * 20.0)
    s, t, f, _ = _env()
    _run(s, t, f, tmp=tmp_path)
    err = capsys.readouterr().err
    assert ("[bf2-exec] estimate: code:pkg: 3 items, ~1m of reading if nothing stops it, at "
            "20.0 s per item (code, learned from 144 items on this computer)") in err


def test_work_records_its_seconds_per_item_for_its_family(tmp_path, capsys):
    res, d = _clock_run(tmp_path, 24)
    assert (res.status, res.covered) == ("done", 24)
    got = LS.read_rates()["code"]
    assert (got["units"], got["samples"]) == (24, 1)
    assert got["s_per_unit"] == pytest.approx(30.0)
    assert "[bf2-exec] rate: code 30.0 s per item over 24 items (recorded)" in \
        capsys.readouterr().err


def test_a_short_attempt_records_no_rate(tmp_path):
    res, d = _clock_run(tmp_path, EX.RATE_MIN_UNITS - 1)
    assert res.status == "done"
    assert LS.read_rates() == {}


def test_an_attempt_stopped_by_an_expired_sign_in_still_records_its_rate(tmp_path):
    """An attempt that covered many items and then stopped on an expired
    sign-in is a good measurement, so a stopped attempt records what it
    covered too (up to the last item covered, not the batch
    in flight)."""
    res, d = _clock_run(tmp_path, 36, construer=_ExpiresAfter(2))
    assert res.code == 4 and res.cls == V.AUTH and res.covered == 24
    got = LS.read_rates()["code"]
    assert got["units"] == 24 and got["s_per_unit"] == pytest.approx(30.0)


def test_a_rate_that_cannot_be_recorded_never_changes_the_verdict(tmp_path, capsys):
    clock = _ItemClock()
    s, t = _store(), Tasks()
    f = _ClockCode([DEC] * 12, clock)
    tid = t.add("work")
    d = _ClockDeps(s, t, f, clock=clock)

    def broken(family, units, seconds, **kw):
        raise OSError("disk full")
    d.record_rate = broken
    res = EX.Executor(tid, deps=d, cwd=tmp_path, heartbeat_s=3600, out=io.StringIO()).run()
    assert (res.status, res.code) == ("done", 0)
    assert "[bf2-exec] rate not recorded: OSError" in capsys.readouterr().err


def test_a_long_pause_between_items_is_left_out_of_the_rate(tmp_path, capsys):
    """An attempt can end in a laptop sleep. A 20-minute pause between two
    items (a host sleep, or a stall inside the idle deadline) is not reading
    time: the batch it falls in is left out of the rate, so it cannot inflate
    every later estimate on this computer. 36 items at 30 s, the pause before
    item 18 (second batch)."""
    res, d = _clock_run(tmp_path, 36, gaps={18: 20 * 60.0})
    assert (res.status, res.covered) == ("done", 36)
    got = LS.read_rates()["code"]
    assert (got["units"], got["samples"]) == (24, 1)
    assert got["s_per_unit"] == pytest.approx(30.0)
    assert ("[bf2-exec] rate: code 30.0 s per item over 24 items (recorded; 1 batch left "
            "out as a pause)") in capsys.readouterr().err


def test_an_attempt_that_was_all_pause_records_no_rate(tmp_path, capsys):
    """One batch with a 20-minute pause in it: nothing is left to measure, so
    nothing is recorded (not a rate of the pause)."""
    res, d = _clock_run(tmp_path, 12, gaps={5: 20 * 60.0})
    assert res.status == "done"
    assert LS.read_rates() == {}
    assert "[bf2-exec] rate: " not in capsys.readouterr().err


# ── automatic requeue: settle --sweep ── The sweep's decisions over a fake
# graph and a real requeue file (under the test HOME).

SPROJ = BASE + "scope/S-0000abcdef12"
DAY = 86_400.0
#: A fixed "now" for the sweep (2026-11-04T13:46:40Z). It may be far behind the
#: real clock: the sweep ages its requeue file by its own clock (Deps.now), the
#: one that stamped the entries.
T0 = 1_793_800_000.0


def _rq():
    from neptune_memory.backfill import requeue
    return requeue


def _iso_at(epoch):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rq_task(role, key, status, outcome="", *, gen=1, at=T0 - 60):
    return {"id": f"{BASE}task/T-{role}-{key.split(':')[-1]}", "title": planner.title(role, key),
            "status": f"http://aws.amazon.com/neptune/memory/vocab#status-{status}",
            "outcome": outcome, "gen": gen, "modified": _iso_at(at)}


def _reg1():
    return registry.Registry(sources=[{"source_key": KEY, "enabled": True, "disabled": "none",
                                       "watermark": None, "watermark_kind": "git-sha",
                                       "contract": 2}])


def _cov(n, units=10):
    from neptune_memory.backfill import core, status
    m = core.Manifest(KEY, "git-sha", tuple(core.ManifestEntry(f"{KEY}:{i}", _sha(i))
                                            for i in range(1, units + 1)))
    return status.SourceEvidence(manifest=m, covered=frozenset(f"{KEY}:{i}"
                                                              for i in range(1, n + 1)))


class SweepFake:
    """The sweep's graph, host and clock, over task rows the test sets."""

    def __new__(cls, *a, **kw):
        # Subclass requeue.Deps lazily, so this module still collects on a
        # tree without requeue.py.
        real = type("SweepFakeReal", (_SweepBody, _rq().Deps), {})
        obj = object.__new__(real)
        obj.__init__(*a, **kw)
        return obj


class _SweepBody:
    def __init__(self, tasks, *, covered=None, host="h-me", manifest_host="h-me",
                 started=T0 - DAY, now=T0, consent=(True, None), budget=7 * DAY):
        self.tasks = {t["id"]: t for t in tasks}
        self.cov = covered
        self.me, self.mhost = host, manifest_host
        self.started, self.clock = started, now
        self.consent_v, self.budget = consent, budget
        self.calls, self.lines, self.settled, self.evidence_reads = [], [], 0, 0
        self.queue = set()      # (task id, gen) in this computer's dispatch queue
        self.revoked_run = False

    def queued(self, tid, gen):
        return any(t == tid and g >= gen for t, g in self.queue)

    def projects(self):
        return ["scope/S-0000abcdef12"]

    def resolve(self, node_id):
        return node_id if node_id.startswith("http") else BASE + node_id

    def newest_run(self, scope):
        started = _iso_at(self.started) if self.started is not None else None
        return {"id": RUN, "key": "initial", "started": started, "revoked": self.revoked_run}

    def read(self, cypher, params):
        if cypher == ST.RUN_TASKS:
            return [dict(t) for t in self.tasks.values()]
        raise AssertionError(cypher)

    def registry(self, scope):
        return _reg1()

    def evidence(self, scope, reg):
        self.evidence_reads += 1
        return {KEY: _cov(self.cov)} if self.cov is not None else {}

    def manifest_host(self, run, key):
        return self.mhost

    def host(self):
        return self.me

    def consent(self, scope):
        return self.consent_v

    def budget_s(self):
        return self.budget

    def task_state(self, tid):
        t = self.tasks[tid]
        return t["status"].rsplit("-", 1)[-1], t["gen"], t["outcome"]

    def task_update(self, tid, status, outcome):
        self.calls.append(("TaskUpdate", tid.rsplit("/", 1)[-1], status))
        t = self.tasks[tid]
        t["status"] = f"http://aws.amazon.com/neptune/memory/vocab#status-{status}"
        t["outcome"] = outcome
        return {"id": tid}

    def submit(self, tid):
        self.calls.append(("Submit", tid.rsplit("/", 1)[-1]))
        self.tasks[tid]["gen"] += 1
        # Submit sets dcterms:modified with the gen bump (server._submit).
        self.tasks[tid]["modified"] = _iso_at(self.clock)
        return {"status": "submitted"}

    def settle(self, scope, run):
        self.settled += 1

    def now(self):
        return self.clock

    def log(self, line):
        self.lines.append(line)

    # A stop of the work task at gen ``gen``, ``at`` seconds before now.
    def stop(self, status, outcome, *, gen, ago=60.0, role="work"):
        t = self.tasks[f"{BASE}task/T-{role}-pkg"]
        t.update(status=f"http://aws.amazon.com/neptune/memory/vocab#status-{status}",
                 outcome=outcome, gen=gen, modified=_iso_at(self.clock - ago))


def _start(gen, covered, *, manifest=True):
    _rq().record_start(SPROJ, f"{BASE}task/T-work-pkg", gen, covered=covered, manifest=manifest)


def _sweep(d):
    return _rq().sweep_project("scope/S-0000abcdef12", d)


def _work_gate(status, outcome, gen=1, gate="backlog", gate_outcome=""):
    return [_rq_task("work", KEY, status, outcome, gen=gen),
            _rq_task("gate", KEY, gate, gate_outcome, gen=1)]


def test_timeout_progress_is_requeued_while_coverage_increases():
    """A [timeout-progress] stop whose attempt raised the covered
    count in the graph is set back to backlog and submitted at once, without
    a cap: four stops, each with more items read, four requeues."""
    d = SweepFake(_work_gate("blocked", "[timeout-progress 1/3] the task stopped at the time "
                                         "limit after making progress"), covered=40)
    for gen, start in ((1, 0), (2, 40), (3, 80), (4, 120)):
        _start(gen, start)
        d.cov = start + 40
        d.stop("blocked", "[timeout-progress 3/3] the task stopped at the time limit after "
                          "making progress", gen=gen)
        res = _sweep(d)
        assert res.requeued == [KEY], gen
    assert [c for c in d.calls if c[0] == "Submit"] == [("Submit", "T-work-pkg")] * 4
    # The gate waits in backlog behind its work task: it is not touched.
    assert not any(c[1] == "T-gate-pkg" for c in d.calls)
    assert d.settled == 4


def test_timeout_progress_without_more_coverage_counts_toward_the_cap():
    """No coverage increase → the attempt counts (it waits its backoff
    first), and the third such attempt is left for a person."""
    rq = _rq()
    d = SweepFake(_work_gate("blocked", "[timeout-progress 1/3] stopped"), covered=10)
    _start(1, 10)
    d.stop("blocked", "[timeout-progress 1/3] stopped", gen=1, ago=10)
    assert _sweep(d).waiting == [KEY] and d.calls == []
    d.clock += rq.BACKOFF_S
    assert _sweep(d).requeued == [KEY]
    for gen in (2, 3):
        _start(gen, 10)
        d.stop("blocked", "[timeout-progress 1/3] stopped", gen=gen, ago=24 * 3600)
        res = _sweep(d)
    assert res.held == [KEY]
    assert [c[0] for c in d.calls].count("Submit") == 2


def test_transient_is_requeued_with_exponential_backoff_and_capped_at_3():
    rq = _rq()
    d = SweepFake(_work_gate("blocked", "[transient 1/3] the source could not be read this "
                                        "time"), covered=5)
    stopped_at = d.clock
    for gen, wait in ((1, rq.BACKOFF_S), (2, 2 * rq.BACKOFF_S)):
        _start(gen, 5)
        d.stop("blocked", "[transient 1/3] the source could not be read this time", gen=gen,
               ago=0)
        stopped_at = d.clock
        d.clock = stopped_at + wait - 1
        assert _sweep(d).waiting == [KEY], gen       # not yet: the backoff runs
        d.clock = stopped_at + wait
        assert _sweep(d).requeued == [KEY], gen      # now
    _start(3, 5)
    d.stop("blocked", "[transient 3/3] the source could not be read this time", gen=3, ago=0)
    d.clock += 10 * rq.BACKOFF_S
    assert _sweep(d).held == [KEY]                   # 3 attempts without progress
    assert [c[0] for c in d.calls].count("Submit") == 2
    assert any("left for a person: cap" in line for line in d.lines)


def test_transient_count_resets_when_an_attempt_reads_more():
    rq = _rq()
    d = SweepFake(_work_gate("blocked", "[transient 1/3] x"), covered=5)
    _start(1, 5)
    d.stop("blocked", "[transient 1/3] x", gen=1, ago=rq.BACKOFF_S)
    assert _sweep(d).requeued == [KEY]
    _start(2, 5)
    d.cov = 9                                        # attempt 2 read 4 more items
    d.stop("blocked", "[transient 2/3] x", gen=2, ago=0)
    assert _sweep(d).requeued == [KEY]               # at once: progress, no backoff
    _start(3, 9)
    d.stop("blocked", "[transient 3/3] x", gen=3, ago=0)
    res = _sweep(d)
    assert res.waiting == [KEY]                      # counts from 1 again, not held
    entry = rq.read_ledger(SPROJ)["tasks"][f"{BASE}task/T-work-pkg"]
    assert entry["pg"] == 2 and entry["decided"]["count"] == 1


@pytest.mark.parametrize("status,outcome,why", [
    ("blocked", "[auth] your sign-in has expired", "auth"),
    ("blocked", "[config] this source is not switched on or not set up for the new backfill",
     "config"),
    ("blocked", "the backfill step hit an unexpected error", "config"),
    ("blocked", "[transient 1/3] another run is reading this source", "other-run"),
    ("failed", "[config] the assistant's configuration was refused", "failed"),
    ("failed", "dependency cancelled: x", "failed"),
])
def test_auth_malformed_and_other_run_blocks_are_left_for_a_person(status, outcome, why):
    """[auth], [config] (malformed), a plain block, the loser of a source read and a
    failure that is not a worker crash are never set back by the sweep; the
    status line says why and what to do."""
    from neptune_memory.backfill import status as STA
    rq = _rq()
    d = SweepFake(_work_gate(status, outcome), covered=3)
    _start(1, 0)
    d.clock += 30 * DAY / 30
    res = _sweep(d)
    assert res.held == [KEY] and d.calls == []
    assert _sweep(d).held == [] and d.calls == []    # decided once, not again
    view = rq.view(rq.read_ledger(SPROJ), list(d.tasks.values()))[KEY]
    assert view["state"] == "needs a person" and view["why"] == why
    line = rq.owner_line(KEY, view["reason"], view)
    assert owner_text_ok(line) and "not started again on its own" in line, line
    rep = STA.evaluate(_reg1(),
                       {KEY: _cov(3)}, paused={KEY: (view["task"], view["reason"])},
                       requeue={KEY: view})
    assert rep.lines == [line] and rep.sources[0]["requeue"]["state"] == "needs a person"


def test_auth_line_says_sign_in_and_other_run_line_says_wait_for_it():
    rq = _rq()
    auth = rq.owner_line(KEY, "your sign-in has expired",
                         {"state": "needs a person", "why": "auth"})
    assert auth == ("code:pkg: paused, your sign-in has expired; it is not started "
                    "again on its own: sign in again, then retry.")
    other = rq.owner_line(KEY, "another run is reading this source",
                          {"state": "needs a person", "why": "other-run"})
    assert "retry it once that run is done" in other and owner_text_ok(other)
    for key, step in rq.STEPS.items():
        assert owner_text_ok(step.format(n=3)), key


def test_a_crashed_worker_that_read_more_is_requeued_once_per_window():
    """A worker can die twice (an expired key, then an idle kill after
    the laptop slept) after reading 144 and 84 items; the reaper wrote
    failed worker_crashed and the gate was blocked on it. With progress the
    sweep sets back the work task and then its gate, at most once an hour."""
    rq = _rq()
    d = SweepFake(_work_gate("failed", "worker_crashed", gate="blocked",
                             gate_outcome="Dependency failed: x"), covered=156)
    _start(1, 12)
    assert _sweep(d).requeued == [KEY]
    assert d.calls == [("TaskUpdate", "T-work-pkg", "backlog"), ("Submit", "T-work-pkg"),
                       ("TaskUpdate", "T-gate-pkg", "backlog"), ("Submit", "T-gate-pkg")]
    # Attempt 2 dies too, 20 minutes later, having read more: wait for the window.
    _start(2, 156)
    d.cov = 240
    d.stop("failed", "worker_crashed", gen=2, ago=0)
    d.tasks[f"{BASE}task/T-gate-pkg"]["status"] = \
        "http://aws.amazon.com/neptune/memory/vocab#status-blocked"
    d.clock += 20 * 60
    assert _sweep(d).waiting == [KEY]
    view = rq.view(rq.read_ledger(SPROJ), list(d.tasks.values()), now=d.clock)[KEY]
    assert view["state"] == "waiting" and view["next_at"] == _iso_at(T0 + rq.CRASH_WINDOW_S)
    d.clock = T0 + rq.CRASH_WINDOW_S
    assert _sweep(d).requeued == [KEY]
    assert [c[0] for c in d.calls].count("Submit") == 4


def test_a_crashed_worker_that_read_nothing_new_waits_for_a_person():
    d = SweepFake(_work_gate("failed", "worker_crashed"), covered=12)
    _start(1, 12)
    assert _sweep(d).held == [KEY] and d.calls == []
    assert any("left for a person: crash" in line for line in d.lines)


def test_nothing_is_requeued_after_the_run_budget_and_the_line_says_so():
    """A run older than its 7-day budget is not started again, however
    much it read; status says the run was stopped."""
    from neptune_memory.backfill import status as STA
    d = SweepFake(_work_gate("blocked", "[timeout-progress 1/3] stopped"), covered=50,
                  started=T0 - 7 * DAY - 60)
    _start(1, 0)
    assert _sweep(d).held == [KEY] and d.calls == []
    rq = _rq()
    view = rq.view(rq.read_ledger(SPROJ), list(d.tasks.values()))[KEY]
    assert view["why"] == "over-budget"
    rep = STA.evaluate(_reg1(),
                       {KEY: _cov(50)}, run={"started": _iso_at(T0 - 8 * DAY), "settled": False},
                       now=_iso_at(T0), paused={KEY: (view["task"], view["reason"])},
                       requeue={KEY: view})
    assert rep.lines == [f"{KEY}: paused, {STA.OVER_BUDGET}."]


def test_expired_consent_blocks_requeue():
    """The owner's
    go-ahead is older than its TTL → no requeue."""
    rq = _rq()
    d = SweepFake(_work_gate("blocked", "[timeout-progress 1/3] stopped"), covered=50,
                  consent=(False, "consent-expired"))
    _start(1, 0)
    assert _sweep(d).held == [KEY] and d.calls == []
    view = rq.view(rq.read_ledger(SPROJ), list(d.tasks.values()))[KEY]
    assert view["why"] == "consent"
    assert "go-ahead for this backfill has expired" in rq.owner_line(KEY, "x", view)


def test_a_moving_source_is_left_alone():
    """No double run: a source whose work task waits in backlog or runs, or
    whose gate runs, is not touched."""
    for tasks in (_work_gate("backlog", ""), _work_gate("active", "[running] host=h"),
                  _work_gate("done", "read 3 of 3 items", gate="active")):
        d = SweepFake(tasks, covered=3)
        assert _sweep(d).requeued == [] and d.calls == []


def test_a_task_moved_since_the_read_is_not_set_back_twice():
    """The sweep re-reads the task before it moves it: settle --retry (or
    another sweep) got there first → no second TaskUpdate/Submit."""
    d = SweepFake(_work_gate("blocked", "[timeout-progress 1/3] stopped"), covered=50)
    _start(1, 0)
    real = d.task_state
    d.task_state = lambda tid: ("backlog", 2, "") if tid.endswith("work-pkg") else real(tid)
    assert _sweep(d).requeued == [] and d.calls == []


def test_only_the_home_computer_requeues():
    """A task whose list of items was made on another computer is
    left to that computer; nothing is written."""
    d = SweepFake(_work_gate("blocked", "[timeout-progress 1/3] stopped"), covered=50,
                  manifest_host="h-other")
    assert _sweep(d).requeued == [] and d.calls == [] and d.settled == 0
    assert any("another computer" in line for line in d.lines)
    # Before a list exists, the computer that ran the attempt is its home.
    d = SweepFake(_work_gate("blocked", "[transient 1/3] the source could not be read this "
                                        "time"), covered=None, manifest_host=None)
    _start(1, None, manifest=False)
    d.stop("blocked", "[transient 1/3] the source could not be read this time", gen=1,
           ago=_rq().BACKOFF_S)
    assert _sweep(d).requeued == [KEY]


def test_the_sweep_never_plans_lists_or_starts_a_run():
    """"Never list twice in a run": a requeue is TaskUpdate + Submit on
    the run's own task, so its manifest is reused; the module calls no
    ProcedureRun, planner, fetcher or Claim."""
    import ast
    tree = ast.parse(Path(_rq().__file__).read_text())
    names = {getattr(n.func, "attr", getattr(n.func, "id", "")) for n in ast.walk(tree)
             if isinstance(n, ast.Call)}
    assert not names & {"ProcedureRun", "plan", "Claim", "fetch", "list_units", "TaskCreate",
                        "CreateEntity"}
    assert {"TaskUpdate", "Submit"} <= names


def test_every_requeue_is_logged_and_shown_in_status_json(tmp_path):
    from neptune_memory.backfill import status as STA
    rq = _rq()
    d = SweepFake(_work_gate("blocked", "[timeout-progress 1/3] stopped"), covered=50)
    _start(1, 10)
    _sweep(d)
    assert any(line.startswith(f"{KEY}: requeued work task") for line in d.lines)
    rows = list(d.tasks.values())
    assert rows[0]["outcome"].startswith(rq.REQUEUED_PREFIX)
    view = rq.view(rq.read_ledger(SPROJ), rows)
    assert view[KEY]["state"] == "started again" and view[KEY]["count"] == 1
    rep = STA.evaluate(_reg1(),
                       {KEY: _cov(50)}, requeue=view)
    got = rep.as_json()["sources"][0]["requeue"]
    assert got["state"] == "started again" and got["count"] == 1 and "next_epoch" not in got


def test_a_task_waiting_for_its_backoff_reads_starts_again_not_paused():
    from neptune_memory.backfill import status as STA
    rq = _rq()
    d = SweepFake(_work_gate("blocked", "[transient 1/3] the source could not be read this "
                                        "time"), covered=5)
    _start(1, 5)
    d.stop("blocked", "[transient 1/3] the source could not be read this time", gen=1, ago=0)
    _sweep(d)
    view = rq.view(rq.read_ledger(SPROJ), list(d.tasks.values()), now=d.clock)
    rep = STA.evaluate(_reg1(),
                       {KEY: _cov(5)}, paused={KEY: (view[KEY]["task"], "x")}, requeue=view)
    when = _iso_at(T0 + rq.BACKOFF_S)[11:16]
    assert rep.lines == [f"{KEY}: the source could not be read this time; it starts again "
                         f"on its own at about {when} UTC."]
    assert rep.sources[0]["state"] == "waiting" and rep.verdict == "incomplete"
    assert owner_text_ok(rep.lines[0])


def test_settle_does_not_pause_a_source_whose_step_starts_again_on_its_own():
    """The status record agrees with status: a [transient] task waiting for
    its backoff keeps the run open and sends no paused notice."""
    rq = _rq()
    sd = SweepFake(_work_gate("blocked", "[transient 1/3] the source could not be read this "
                                         "time"), covered=5)
    _start(1, 5)
    sd.stop("blocked", "[transient 1/3] the source could not be read this time", gen=1, ago=0)
    _sweep(sd)
    rows = list(sd.tasks.values())
    d = SettleDeps([KEY], tasks=rows)
    d.ev[KEY] = _cov(5)
    d.requeue_view = lambda scope, r: rq.view(rq.read_ledger(SPROJ), r, now=sd.clock)
    out = ST.settle(SPROJ, run_scope=RUN, run_key="initial", deps=d)
    assert out.won and not out.run_ended
    assert [k for k, _ in d.notes] == [] and d.rec["body"]["sources"] == {KEY: "incomplete"}


def test_settle_ends_the_run_when_the_sweep_left_a_transient_block_for_a_person():
    """A [transient] block at its cap is source-terminal-blocked, so the
    run end is reported (before, a requeue-class block kept the run open
    forever because nothing requeued it)."""
    rq = _rq()
    sd = SweepFake(_work_gate("blocked", "[transient 3/3] x"), covered=5)
    for gen in (1, 2, 3):
        _start(gen, 5)
    sd.stop("blocked", "[transient 3/3] x", gen=3, ago=0)
    assert _sweep(sd).held == [KEY]
    rows = list(sd.tasks.values())
    d = SettleDeps([KEY], tasks=rows)
    d.ev[KEY] = _cov(5)
    d.requeue_view = lambda scope, r: rq.view(rq.read_ledger(SPROJ), r)
    out = ST.settle(SPROJ, run_scope=RUN, run_key="initial", deps=d)
    assert out.run_ended and ("run-paused" in [k for k, _ in d.notes])
    assert any("stopped 3 times without reading anything new" in line
               for line in d.rec["body"]["lines"])


def test_record_start_keeps_the_count_and_is_private(tmp_path):
    rq = _rq()
    _start(1, None, manifest=False)
    _start(1, 7)
    _start(1, None, manifest=False)           # a later None never erases the count
    doc = rq.read_ledger(SPROJ)
    assert doc["tasks"][f"{BASE}task/T-work-pkg"]["starts"]["1"]["covered"] == 7
    p = rq.ledger_path(SPROJ)
    import stat as _st
    assert _st.S_IMODE(p.stat().st_mode) == 0o600
    p.unlink()
    p.symlink_to(tmp_path / "elsewhere.json")
    with pytest.raises(OSError):
        _start(2, 1)


def test_the_sweeps_file_is_aged_by_the_sweeps_own_clock():
    """The requeue file once dropped entries untouched for KEEP_S before
    the real clock, while the sweep stamped them with its own (Deps.now). With
    the sweep's clock more than KEEP_S behind the real one, everything the
    sweep wrote vanished on write (17 sweep tests at a fixed T0 failed from
    2026-11-12T13:46:40Z). Both sides now read the same clock."""
    rq = _rq()
    tid = f"{BASE}task/T-x"
    for clock, kept in ((T0, True), (T0 + rq.KEEP_S + 1, False)):
        with rq.ledger(SPROJ, now=T0) as doc:
            doc["tasks"][tid] = {"touched": T0}
        with rq.ledger(SPROJ, now=clock):
            pass
        assert (tid in rq.read_ledger(SPROJ)["tasks"]) is kept, clock
    d = SweepFake([], now=T0)
    with d.ledger(SPROJ) as doc:
        doc["tasks"][tid] = {"touched": T0}
    assert tid in rq.read_ledger(SPROJ)["tasks"]


def test_executor_records_each_attempt_start_and_logs_a_requeue(tmp_path, capsys):
    """The sweep's progress evidence: the first attempt makes the list (no
    count: listing is progress); the next records the graph's covered count
    it starts from. An attempt the sweep started says so in the worker log."""
    s, t, f, _ = _env()
    seen = []

    class Rec(Deps):
        def record_start(self, project, task_iri, gen, *, covered, manifest):
            seen.append((gen, covered, manifest))

    tid = t.add("work")
    EX.Executor(tid, deps=Rec(s, t, f), cwd=tmp_path, heartbeat_s=3600,
                out=io.StringIO()).run()
    assert seen == [(1, None, False)]
    row = t.rows[tid]
    row.update(status=STATUS_ACTIVE, dispatch_gen=2, claimed_gen=2,
               outcome=_rq().REQUEUED_PREFIX + "attempt 1 stopped [transient] (backoff)")
    capsys.readouterr()
    EX.Executor(tid, deps=Rec(s, t, f), cwd=tmp_path, heartbeat_s=3600,
                out=io.StringIO()).run()
    assert seen[1:] == [(2, None, False), (2, 3, True)]
    assert ("[bf2-exec] started again on its own: attempt 1 stopped [transient] (backoff)"
            in capsys.readouterr().err)


def test_executor_estimate_over_a_day_names_the_requeue_not_a_person(tmp_path, capsys):
    """The estimate once said "settle --retry continues it"; with the sweep the 24 h cap is
    followed by an automatic restart while the source progresses."""
    s, t, f, _ = _env()
    tid = t.add("work")
    ex = EX.Executor(tid, deps=Deps(s, t, f), cwd=tmp_path, heartbeat_s=3600, out=io.StringIO())
    ex.task = SimpleNamespace(source_key=KEY)
    ex.d.rates = lambda: {"code": {"s_per_unit": 100.0, "units": 200}}
    ex._log_estimate(5000)
    err = capsys.readouterr().err
    assert "the requeue sweep starts it again while it progresses" in err
    assert "settle --retry" not in err


def test_settle_sweep_is_dispatched_without_a_scope(monkeypatch):
    from neptune_memory.backfill import verbs
    rq = _rq()
    got = []
    monkeypatch.setattr(rq, "main", lambda argv: got.append(argv) or 0)
    assert verbs.main(["settle", "--sweep"]) == 0 and got == [["--sweep"]]


def test_a_second_sweep_on_the_same_computer_does_nothing(monkeypatch, capsys):
    import fcntl as _f
    rq = _rq()
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    swept = []
    monkeypatch.setattr(rq, "sweep", lambda d=None: swept.append(1) or [])
    from neptune_memory.backfill.notify import private_dir
    private_dir(rq.ledger_dir())
    fd = os.open(str(rq.ledger_dir() / "sweep.lock"), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        _f.flock(fd, _f.LOCK_EX | _f.LOCK_NB)
        assert rq.main(["--sweep"]) == 0 and swept == []
        assert "another sweep is running" in capsys.readouterr().err
    finally:
        os.close(fd)
    assert rq.main(["--sweep"]) == 0 and swept == [1]


def test_the_sweep_requeues_nothing_for_an_older_running_supervisor(monkeypatch, capsys):
    """A sweep that outlived a supervisor
    restart from an older checkout (or one run by hand beside it) sets no
    task back to backlog: that supervisor's worker-loop would run it as an
    assistant prompt. Checked before the sweep's Session is minted; exit 3,
    step's exit for the same case. With a current supervisor it sweeps."""
    from neptune_memory import dispatch as D
    rq = _rq()
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    swept, minted = [], []
    monkeypatch.setattr(rq, "sweep", lambda d=None: swept.append(1) or [])
    monkeypatch.setattr(rq, "sweep_session", lambda: minted.append(1) or "s-0000aaaa0000")
    monkeypatch.setattr(D, "running_supervisor_too_old_for_backfill_v2", lambda: True)
    assert rq.main(["--sweep"]) == 3 and swept == [] and minted == []
    assert ("the running worker-supervisor does not advertise backfill v2"
            in capsys.readouterr().err)
    monkeypatch.setattr(D, "running_supervisor_too_old_for_backfill_v2", lambda: False)
    from neptune_memory import graph as G
    monkeypatch.setattr(G, "pin_session_id", lambda sid: None)
    assert rq.main(["--sweep"]) == 0 and swept == [1] and minted == [1]


# ── The sweep's own Session ───────────────────────────────────────────────
# The supervisor launches the sweep, a process with no session. Its settle
# went through ResourceUpdate with _get_session_id() None, so the engine's
# batch had no Interaction: the swap committed, the zero-row provenance phase
# skipped the rest, and the read-back called the call's own v/2 a concurrent
# update.

@pytest.fixture
def _no_operator_session(monkeypatch, tmp_path):
    """A process like the supervisor's sweep: nothing pinned, no cached id,
    and a cwd with no session file. Restores the session globals after."""
    from neptune_memory import session_identity as SI
    monkeypatch.setattr(graph, "_session_id_cached", graph._SESSION_UNRESOLVED)
    monkeypatch.setattr(graph, "_session_pinned", None)
    monkeypatch.setattr(SI, "_pinned", None)
    cwd = tmp_path / "supervisor-cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(graph, "_ensure_agent_node", lambda: "actor/AG-0000test")
    monkeypatch.setattr(graph, "_ensure_person_node", lambda: None)
    assert graph._get_session_id() is None
    monkeypatch.setattr(graph, "_session_id_cached", graph._SESSION_UNRESOLVED)
    return cwd


def _sweep_session_file():
    from neptune_memory import dispatch, session_identity as SI
    return SI.session_file(dispatch._dispatch_root() / _rq().SWEEP_RUN_DIR)


def test_a_sweep_settle_without_an_operator_session_writes_its_interaction(
        monkeypatch, _no_operator_session):
    """The status record's write batch carries the Interaction statements.
    The sweep's settle reaches the engine through settle.settle and
    ResourceUpdate (Deps.settle); the session is process-wide, so this drives
    the engine's swap from inside the real requeue.main."""
    from neptune_memory import versioned_entity as ve
    from neptune_memory.vocab import (
        MEMORY_BODY, MEMORY_INTERACTION, MEMORY_RESOURCE_VER, MEMORY_SEQ, PROV_GENERATED_BY,
    )
    rq = _rq()
    eid = BASE + "resource/R-0000abcdef12"
    iid = BASE + "interaction/int-0000abcd"
    sent = []

    class _Sent(Exception):
        pass

    def execute(self, *, retry_on_conflict=False):
        sent.append(self.build()[0])
        raise _Sent()  # stop after the write: only the batch is checked
    monkeypatch.setattr(graph.CypherBatch, "execute", execute)
    monkeypatch.setattr(ve, "_query_read", lambda *a, **k: [])
    monkeypatch.setattr(ve, "_check_edge_cardinality", lambda e: None)
    req = ve.VersionSwapRequest(
        entity_id=eid, expected_version=1, version_node_id=eid + "/v/1",
        new_version_id=eid + "/v/2", new_seq=2, version_label=MEMORY_RESOURCE_VER,
        properties={MEMORY_BODY: "status body", MEMORY_SEQ: 2},
        interaction_id=iid, interaction_summary="ResourceUpdate")

    def sweep(d=None):
        with pytest.raises(_Sent):
            ve._version_swap(req)
        return []
    monkeypatch.setattr(rq, "sweep", sweep)
    assert rq.main(["--sweep"]) == 0
    assert len(sent) == 1, sent
    batch = sent[0]
    assert f"CREATE (n:`{MEMORY_INTERACTION}`" in batch, "swap batch without its Interaction"
    assert PROV_GENERATED_BY in batch
    sid = graph._get_session_id()
    assert sid and sid.endswith(_sweep_session_file().read_text().strip().rsplit("/", 1)[-1])


def test_the_sweep_session_is_its_own_stable_and_private(monkeypatch, _no_operator_session):
    """One Session per computer and graph, minted once, read back by every
    later sweep; 0600 in a 0700 dir. An agent's session file in the
    supervisor's cwd is not the sweep's."""
    import stat as _st
    from neptune_memory import session_identity as SI
    rq = _rq()
    SI.write_session_file(_no_operator_session, "session/s-abcdef010000")  # an agent's run dir
    monkeypatch.setattr(rq, "sweep", lambda d=None: [])
    assert rq.main(["--sweep"]) == 0
    f = _sweep_session_file()
    first = f.read_text().strip()
    assert SI.valid_state_file_id(first) and first != "session/s-abcdef010000"
    assert _st.S_IMODE(f.stat().st_mode) == 0o600
    assert _st.S_IMODE(f.parent.stat().st_mode) == 0o700
    assert _st.S_IMODE(f.parent.parent.stat().st_mode) == 0o700
    assert graph._get_session_id().endswith(SI.short_id(first))
    monkeypatch.setattr(graph, "_session_id_cached", graph._SESSION_UNRESOLVED)
    monkeypatch.setattr(graph, "_session_pinned", None)
    assert rq.main(["--sweep"]) == 0
    assert f.read_text().strip() == first
    assert graph._get_session_id().endswith(SI.short_id(first))


def test_a_sweep_without_a_usable_session_writes_nothing(monkeypatch, capsys, tmp_path,
                                                         _no_operator_session):
    """A planted symlink where the sweep's run directory goes: no session,
    so no sweep (its writes would commit without their Interaction)."""
    from neptune_memory import dispatch
    rq = _rq()
    swept = []
    monkeypatch.setattr(rq, "sweep", lambda d=None: swept.append(1) or [])
    root = dispatch._dispatch_root()
    root.mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    os.symlink(tmp_path / "elsewhere", root / rq.SWEEP_RUN_DIR)
    assert rq.main(["--sweep"]) == 1 and swept == []
    assert "sweep session not set" in capsys.readouterr().err
    assert graph._get_session_id() is None
    assert not (tmp_path / "elsewhere" / "neptune-memory-state").exists()


def test_projects_are_this_computers_recent_local_files(tmp_path):
    from neptune_memory.backfill import local_status as LSx
    rq = _rq()
    LSx.update(SPROJ, verdict="incomplete")
    old = BASE + "scope/S-00000000aaaa"
    LSx.update(old, verdict="incomplete")
    stale = LSx.path(old)
    os.utime(stale, (time.time() - rq.KEEP_S - 60,) * 2)
    assert rq.Deps().projects() == ["scope/S-0000abcdef12"]


def test_a_waiting_stop_reads_coverage_once_and_holds_no_lock_while_reading():
    """The coverage read can take minutes (~2 min for 251 items), and
    the executor writes its attempt start to the same file at the start of
    every attempt: the sweep holds the file's lock only to write its result,
    and reads coverage once per stop, not once per sweep."""
    import fcntl as _f
    rq = _rq()
    d = SweepFake(_work_gate("blocked", "[transient 1/3] x"), covered=5)
    _start(1, 5)
    d.stop("blocked", "[transient 1/3] x", gen=1, ago=0)
    free = []
    real = d.evidence

    def evidence(scope, reg):
        fd = os.open(str(rq.ledger_path(SPROJ).with_suffix(".lock")), os.O_WRONLY)
        try:
            _f.flock(fd, _f.LOCK_EX | _f.LOCK_NB)   # raises if the sweep held it
            free.append(True)
        finally:
            os.close(fd)
        return real(scope, reg)
    d.evidence = evidence
    for _ in range(3):
        assert _sweep(d).waiting == [KEY]
        d.clock += 60
    assert free == [True] and d.evidence_reads == 1
    d.clock += rq.BACKOFF_S
    assert _sweep(d).requeued == [KEY] and d.evidence_reads == 1


def test_a_decision_matches_its_stop_when_the_graph_returns_the_gen_as_text():
    """The decision keeps the gen as an int; a row
    whose dispatch_gen comes back as "1" is the same stop."""
    rq = _rq()
    d = SweepFake(_work_gate("blocked", "[transient 1/3] x"), covered=5)
    _start(1, 5)
    d.stop("blocked", "[transient 1/3] x", gen=1, ago=0)
    assert _sweep(d).waiting == [KEY]
    rows = [dict(r, gen=str(r["gen"])) for r in d.tasks.values()]
    assert rq.view(rq.read_ledger(SPROJ), rows, now=d.clock)[KEY]["state"] == "waiting"


def test_a_requeue_whose_submit_failed_is_submitted_by_the_next_sweep():
    """TaskUpdate(backlog) landed but Submit did not
    (or the sweep was stopped between them). The task sits in backlog with
    the requeue note at the attempt the note names; the next sweep submits
    it instead of reading it as moving forever."""
    d = SweepFake(_work_gate("blocked", "[timeout-progress 1/3] stopped"), covered=50)
    _start(1, 10)
    real = d.submit
    d.submit = lambda tid: {"error": "queue full"}
    assert _sweep(d).requeued == [KEY]
    work = d.tasks[f"{BASE}task/T-work-pkg"]
    assert work["status"].endswith("backlog") and work["gen"] == 1
    d.submit = real
    _sweep(d)
    assert ("Submit", "T-work-pkg") in d.calls and work["gen"] == 2
    _sweep(d)                                     # submitted once, not again
    assert d.calls.count(("Submit", "T-work-pkg")) == 1


def test_a_task_that_stops_before_the_executor_records_still_counts_toward_the_cap():
    """A task whose attempts stop before the executor records
    anything (worker-loop dies first, the executor fails at start) has no
    attempt starts. The first stop the sweep saw counts from there, so it is
    left for a person at the third attempt instead of "1 attempt" forever."""
    rq = _rq()
    d = SweepFake(_work_gate("blocked", "[lost 1/3] the worker process was lost"), covered=5)
    held = []
    for gen in (1, 2, 3):
        d.stop("blocked", "[lost 1/3] the worker process was lost", gen=gen,
               ago=10 * rq.BACKOFF_S)
        res = _sweep(d)
        held.append((res.requeued, res.held))
    assert held == [([KEY], []), ([KEY], []), ([], [KEY])]


def test_a_waiting_decision_no_sweep_acted_on_reads_paused_again():
    """When no sweep runs any more (the supervisor stopped), a
    "starts again at 14:05" line would stay forever. Past three sweep periods
    after its time the decision is stale and the source reads paused."""
    rq = _rq()
    d = SweepFake(_work_gate("blocked", "[transient 1/3] x"), covered=5)
    _start(1, 5)
    d.stop("blocked", "[transient 1/3] x", gen=1, ago=0)
    assert _sweep(d).waiting == [KEY]
    rows = list(d.tasks.values())
    due = T0 + rq.BACKOFF_S
    assert rq.view(rq.read_ledger(SPROJ), rows, now=due + rq.STALE_S)[KEY]["state"] == "waiting"
    assert KEY not in rq.view(rq.read_ledger(SPROJ), rows, now=due + rq.STALE_S + 1)


def test_a_gate_moved_since_the_read_is_left_alone():
    """The gate is re-read before it is set back,
    like its work task; a gate someone retried meanwhile is not moved twice."""
    d = SweepFake(_work_gate("failed", "worker_crashed", gate="blocked",
                             gate_outcome="Dependency failed: x"), covered=156)
    _start(1, 12)
    real = d.task_state
    d.task_state = lambda tid: ("backlog", 2, "") if tid.endswith("gate-pkg") else real(tid)
    assert _sweep(d).requeued == [KEY]
    assert d.calls == [("TaskUpdate", "T-work-pkg", "backlog"), ("Submit", "T-work-pkg")]


def test_a_run_whose_start_time_cannot_be_read_is_not_requeued():
    """Without a start time the 7-day budget cannot
    be checked, so nothing is started again (fail safe), and the line says
    why."""
    rq = _rq()
    d = SweepFake(_work_gate("blocked", "[timeout-progress 1/3] stopped"), covered=50,
                  started=None)
    _start(1, 0)
    assert _sweep(d).held == [KEY] and d.calls == []
    view = rq.view(rq.read_ledger(SPROJ), list(d.tasks.values()), now=d.clock)[KEY]
    line = rq.owner_line(KEY, view["reason"], view)
    assert view["why"] == "no-age" and "could not be read" in line and owner_text_ok(line)


def test_a_stop_with_an_unreadable_time_still_reaches_its_backoff():
    """With no readable dcterms:modified the stop
    time is the first sweep that saw it, kept with the decision, so the
    backoff ends instead of moving out on every sweep."""
    rq = _rq()
    d = SweepFake(_work_gate("blocked", "[transient 1/3] x"), covered=5)
    _start(1, 5)
    d.stop("blocked", "[transient 1/3] x", gen=1, ago=0)
    d.tasks[f"{BASE}task/T-work-pkg"]["modified"] = "not a time"
    assert _sweep(d).waiting == [KEY]
    d.clock += rq.BACKOFF_S - 1
    assert _sweep(d).waiting == [KEY]
    d.clock += 1
    assert _sweep(d).requeued == [KEY]


# ── a gate nothing picks up, and revoke reasons ─────────────────────────
#
# The sweep once left a backlog gate behind a done work task alone
# ("moving") however long it sat, and revoke-run rewrote "(" to "[".

def _stale_gate(d, *, ago=None):
    """Work done, gate in backlog untouched for ``ago`` seconds (default just
    past GATE_STALE_S)."""
    rq = _rq()
    d.tasks[f"{BASE}task/T-work-pkg"].update(
        status="http://aws.amazon.com/neptune/memory/vocab#status-done", outcome="read 10 of 10")
    gate = d.tasks[f"{BASE}task/T-gate-pkg"]
    gate["modified"] = _iso_at(d.clock - (rq.GATE_STALE_S + 60 if ago is None else ago))
    return gate


def test_a_gate_nothing_picks_up_is_submitted_again_at_most_three_times():
    """A gate can sit in backlog for hours behind its done work task with no
    queue file, and nothing submits it. The sweep submits it again (typed
    Submit only), once per stale period, at most GATE_RESUBMITS times, and
    then logs once that it is left for a person."""
    rq = _rq()
    d = SweepFake(_work_gate("done", "read 10 of 10"), covered=10)
    gate = _stale_gate(d)
    for n in range(1, rq.GATE_RESUBMITS + 1):
        res = _sweep(d)
        assert res.requeued == [KEY], n
        assert d.calls.count(("Submit", "T-gate-pkg")) == n
        assert _sweep(d).requeued == []            # fresh again: not submitted twice
        d.clock += rq.GATE_STALE_S + 1             # still nothing picked it up
    assert [c for c in d.calls if c[0] != "Submit"] == []   # no TaskUpdate, no other task
    assert _sweep(d).requeued == [] and d.calls.count(("Submit", "T-gate-pkg")) == 3
    left = [x for x in d.lines if "left for a person" in x]
    assert len(left) == 1 and "T-gate-pkg" in left[0]
    _sweep(d)
    assert len([x for x in d.lines if "left for a person" in x]) == 1   # logged once
    entry = rq.read_ledger(SPROJ)["tasks"][gate["id"]]
    assert entry["gate_resubmits"] == 3 and "starts" not in entry


@pytest.mark.parametrize("case", ["queued", "fresh", "other-host", "consent", "over-budget",
                                  "no-age", "revoked", "work-blocked"])
def test_a_waiting_gate_is_submitted_only_when_nothing_has_it(case):
    """The stale-gate pass keeps the requeue sweep's rules: the home computer only, within the run budget with a current go-ahead, never on
    a run stopped by hand, never while this computer's queue holds it, never
    for a gate touched recently, and never for a gate whose work task is not
    finished (the sweep's rule table decides those)."""
    kw = {"other-host": {"manifest_host": "h-other"},
          "consent": {"consent": (False, "consent-expired")},
          "over-budget": {"started": T0 - 7 * DAY - 60},
          "no-age": {"started": None}}.get(case, {})
    d = SweepFake(_work_gate("done", "read 10 of 10"), covered=10, **kw)
    gate = _stale_gate(d, ago=60 if case == "fresh" else None)
    if case == "queued":
        d.queue.add((gate["id"], gate["gen"]))
    if case == "revoked":
        d.revoked_run = True
    if case == "work-blocked":
        d.stop("blocked", "[config] fix it", gen=1)
    _sweep(d)
    assert ("Submit", "T-gate-pkg") not in d.calls, case
    if case in ("consent", "over-budget", "no-age"):
        assert any("T-gate-pkg" in x and "not submitted again" in x for x in d.lines), d.lines


def test_a_waiting_gate_moved_since_the_read_is_not_submitted():
    d = SweepFake(_work_gate("done", "read 10 of 10"), covered=10)
    _stale_gate(d)
    d.task_state = lambda tid: ("active", 1, "")
    assert _sweep(d).requeued == [] and d.calls == []
    assert any("changed since it was read" in x for x in d.lines)


def test_a_gate_the_unfinished_submit_pass_sent_is_not_sent_twice():
    """A gate set back by the sweep whose Submit failed sits in backlog with the
    requeue note at its gen: _finish_submits sends it, and the stale-gate pass
    of the same sweep does not send it again."""
    rq = _rq()
    d = SweepFake(_work_gate("done", "read 10 of 10"), covered=10)
    gate = _stale_gate(d)
    gate["outcome"] = f"{rq.REQUEUED_PREFIX}attempt 1 with its reading step"
    _sweep(d)
    assert d.calls.count(("Submit", "T-gate-pkg")) == 1


def test_stale_gates_reads_backlog_gates_behind_finished_work_only():
    rq = _rq()
    rows = _work_gate("done", "ok", gate="backlog")
    rows[1]["modified"] = _iso_at(T0 - rq.GATE_STALE_S - 1)
    got = rq.stale_gates(rows, T0)
    assert got == {KEY: {"task": rows[1]["id"], "gen": 1,
                         "since": _iso_at(T0 - rq.GATE_STALE_S - 1),
                         "work": rows[0]["id"], "work_gen": 1}}
    assert rq.stale_gates(rows, T0 - 2) == {}                     # not old enough yet
    rows[0]["status"] = rows[0]["status"].replace("done", "superseded")
    assert KEY in rq.stale_gates(rows, T0)
    for st in ("backlog", "active", "blocked", "failed"):
        rows[0]["status"] = rows[0]["status"].rsplit("-", 1)[0] + "-" + st
        assert rq.stale_gates(rows, T0) == {}, st
    rows[0]["status"] = rows[0]["status"].rsplit("-", 1)[0] + "-done"
    rows[1]["modified"] = "not a time"
    assert rq.stale_gates(rows, T0) == {}                         # age unknown


def test_queued_reads_this_computers_pending_and_active_files():
    from neptune_memory import dispatch
    rq = _rq()
    tid = f"{BASE}task/T-gate-pkg"
    q = rq.Deps()
    assert not q.queued(tid, 1)
    dispatch.enqueue(tid, 2)
    assert q.queued(tid, 2) and q.queued(tid, 1) and not q.queued(tid, 3)
    dispatch.accept(tid, 2)
    assert q.queued(tid, 2) and not q.queued(f"{BASE}task/T-other", 1)


def test_revoke_keeps_parentheses_in_the_reason():
    """The reader's greedy ``why`` takes parentheses, so the
    reason is kept as written (one line); who and when stay paren-free."""
    why = "lookback too wide (365 days) for\n this repo"
    d = RevokeDeps(_run2b())
    d.who = lambda: "j(d)oe"
    assert RV.revoke(PROJECT, "initial", why, deps=d)[0] == 0
    outcome = d.updates[0][2]
    assert outcome == ("revoked: lookback too wide (365 days) for this repo "
                       "(by j[d]oe at 2026-11-02T12:00:00Z)")
    assert ST.revoked_tasks(d.tasks)["code:a"] == {
        "why": "lookback too wide (365 days) for this repo", "by": "j[d]oe",
        "at": "2026-11-02T12:00:00Z"}
    assert d.rec["body"]["revoked"]["initial"]["why"] == \
        "lookback too wide (365 days) for this repo"


# ── the attempt fence on data writes and the request budget ── These run the
# real ``graph._raw_query`` / ``graph._send_query`` against a fake Neptune
# client that applies the fence's guard prefix the way the engine would: a
# guarded write runs only while the task row is ``active`` and both of its
# generations equal the guard's.

from neptune_memory import server as _server  # noqa: E402
from neptune_memory.vocab import MEMORY_TASK, STATUS_BLOCKED  # noqa: E402

_REAL_RAW_QUERY = graph._raw_query  # captured before the autouse fixture patches it
_REAL_QUERY = graph._query
_REAL_QUERY_WRITE = graph._query_write
#: The environment the fence uses; literal so this module collects on a tree without
#: the fence.
_FENCE_KEYS = ("NM_BF2_FENCE", "NEPTUNE_TASK_ID", "NEPTUNE_DISPATCH_GEN")
_W = "CREATE (n {id: $id}) RETURN n.id AS id"


class _Payload:
    def __init__(self, rows):
        self._b = json.dumps({"results": rows}).encode()

    def read(self):
        return self._b


class FenceGraph:
    """A Neptune client double: records every request sent, applies the
    attempt fence's guard against ``tasks`` and records the writes that ran."""

    exceptions = SimpleNamespace(AccessDeniedException=type("AccessDeniedException",
                                                            (Exception,), {}))

    def __init__(self, tasks, clock=None):
        self.tasks = tasks
        self.sent = []      # every queryString, in order
        self.applied = []   # (query without the guard, params) that ran
        self.replies = {}   # query -> rows (default: one row with the id)
        self.raises = []    # exceptions to raise on the next requests
        self.clock = clock

    def _row(self, tid):
        return self.tasks.rows.get(tid) if self.tasks else None

    def execute_query(self, **kw):
        q, p = kw["queryString"], dict(kw.get("parameters") or {})
        self.sent.append(q)
        if self.clock is not None:
            self.clock.t += 0.17  # one measured round trip
        if self.raises:
            raise self.raises.pop(0)
        if q == graph._FENCE_READ:
            r = self._row(p["nmFenceTid"])
            rows = [] if r is None else [{"g": r["dispatch_gen"], "c": r["claimed_gen"],
                                          "s": r["status"]}]
            return {"payload": _Payload(rows)}
        body = q
        if q.startswith(graph._FENCE_GUARD):
            r = self._row(p["nmFenceTid"])
            if r is None or r["status"] != p["nmFenceActive"] \
                    or r["dispatch_gen"] != p["nmFenceGen"] or r["claimed_gen"] != p["nmFenceGen"]:
                return {"payload": _Payload([])}  # the guard matched nothing: no write ran
            body = q[len(graph._FENCE_GUARD):]
        self.applied.append((body, p))
        rows = self.replies.get(body, [{"id": p.get("id")}])
        return {"payload": _Payload(rows)}


class _FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.slept = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


@pytest.fixture
def fence_graph(monkeypatch):
    """The real query path over a :class:`FenceGraph`; returns a factory."""
    for k in _FENCE_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(graph, "_raw_query", _REAL_RAW_QUERY)
    monkeypatch.setattr(graph, "_query", _REAL_QUERY)
    monkeypatch.setattr(graph, "_query_write", _REAL_QUERY_WRITE)
    monkeypatch.setattr(graph, "_check_graph_versions", lambda: None)
    monkeypatch.setattr(graph, "_task_type_labels", [MEMORY_TASK])
    monkeypatch.setattr(graph, "_fence_lost", None)
    monkeypatch.setattr(graph, "_request_budget", None)
    made = {}

    def make(tasks=None, clock=None):
        g = FenceGraph(tasks, clock)
        monkeypatch.setattr(graph, "_get_client", lambda *a, **k: (g, "local"))
        made["g"] = g
        return g
    yield make
    for k in _FENCE_KEYS:
        os.environ.pop(k, None)


def _armed(tasks, gen=1, role="work"):
    tid = tasks.add(role, gen=gen)
    return tid, graph._fence_arm(tid, gen)


def test_fence_off_sends_the_query_byte_unchanged(fence_graph):
    """Without NM_BF2_FENCE the query path is unchanged."""
    g = fence_graph()
    assert graph._raw_query(_W, {"id": "x"}) == [{"id": "x"}]
    assert g.sent == [_W] and g.applied == [(_W, {"id": "x"})]


def test_fence_guards_every_write_on_a_live_lease(fence_graph):
    t = Tasks()
    g = fence_graph(t)
    tid, saved = _armed(t)
    try:
        assert graph._raw_query(_W, {"id": "x"}) == [{"id": "x"}]
        read = "MATCH (n {id: $id}) RETURN n.id AS id"
        graph._raw_query(read, {"id": "x"})
    finally:
        graph._fence_disarm(saved)
    assert g.sent[0] == graph._FENCE_GUARD + _W
    assert g.sent[1] == read  # a read is not fenced
    body, p = g.applied[0]
    assert body == _W and (p["nmFenceTid"], p["nmFenceGen"]) == (tid, 1) and p["id"] == "x"
    assert os.environ.get(graph.FENCE_ENV) is None  # disarm restored the environment


def test_stale_attempt_write_is_refused_and_writes_nothing(fence_graph):
    """Attempt 1 superseded by attempt 2's claim (gen 2): attempt 1's next
    write matches nothing, one bounded task read confirms, LeaseLost; every
    later write of attempt 1 is refused without a request."""
    t = Tasks()
    g = fence_graph(t)
    tid, saved = _armed(t)
    try:
        graph._raw_query(_W, {"id": "before"})
        t.rows[tid].update(dispatch_gen=2, claimed_gen=2)  # attempt 2 claimed
        with pytest.raises(graph.LeaseLost):
            graph._raw_query(_W, {"id": "late-1"})
        sent = len(g.sent)
        with pytest.raises(graph.LeaseLost):
            graph._raw_query(_W, {"id": "late-2"})
    finally:
        graph._fence_disarm(saved)
    assert [p["id"] for _b, p in g.applied] == ["before"]  # nothing late landed
    assert g.sent[-1] == graph._FENCE_READ and len(g.sent) == sent  # latched: no request
    assert issubclass(EX.LeaseLost, graph.LeaseLost) and not issubclass(graph.LeaseLost,
                                                                         graph.GraphError)


def test_fence_refuses_a_task_that_is_no_longer_active(fence_graph):
    t = Tasks()
    g = fence_graph(t)
    tid, saved = _armed(t)
    t.rows[tid]["status"] = STATUS_BLOCKED  # reaped
    try:
        with pytest.raises(graph.LeaseLost):
            graph._raw_query(_W, {"id": "x"})
    finally:
        graph._fence_disarm(saved)
    assert g.applied == []


def test_fence_cas_miss_on_a_live_lease_is_not_lease_lost(fence_graph):
    """Zero rows from a fenced write on a live lease (a watermark CAS miss)
    come back unchanged after one task read."""
    t = Tasks()
    g = fence_graph(t)
    cas = "MATCH (r {id: $id}) WHERE r.w = $old SET r.w = $new RETURN r.id AS id"
    g.replies[cas] = []
    _tid, saved = _armed(t)
    try:
        assert graph._raw_query(cas, {"id": "r", "old": 1, "new": 2}) == []
        assert graph._raw_query(_W, {"id": "next"}) == [{"id": "next"}]  # not latched
    finally:
        graph._fence_disarm(saved)
    assert g.sent.count(graph._FENCE_READ) == 1


def test_fence_union_write_is_checked_first(fence_graph):
    t = Tasks()
    g = fence_graph(t)
    q = "MATCH (a {id: $id}) SET a.x = 1 RETURN a.id AS id UNION MATCH (b {id: $id}) RETURN b.id AS id"
    tid, saved = _armed(t)
    try:
        graph._raw_query(q, {"id": "u"})
        assert g.sent[-2:] == [graph._FENCE_READ, q]
        t.rows[tid].update(dispatch_gen=2, claimed_gen=2)
        with pytest.raises(graph.LeaseLost):
            graph._raw_query(q, {"id": "u"})
    finally:
        graph._fence_disarm(saved)
    assert len(g.applied) == 1


def test_fence_fails_closed_when_armed_without_its_task(fence_graph, monkeypatch):
    g = fence_graph(Tasks())
    monkeypatch.setenv(graph.FENCE_ENV, "1")
    with pytest.raises(graph.LeaseLost):
        graph._raw_query(_W, {"id": "x"})
    monkeypatch.setenv(graph.FENCE_ENV, "0")
    graph._raw_query(_W, {"id": "x"})  # only "1" turns it on
    assert [p["id"] for _b, p in g.applied] == ["x"]
    with pytest.raises(graph.GraphError):
        graph._fence_arm("", 1)
    with pytest.raises(graph.GraphError):
        graph._fence_arm(BASE + "task/T-x", 0)


def test_fence_parameter_collision_is_refused(fence_graph):
    t = Tasks()
    g = fence_graph(t)
    _tid, saved = _armed(t)
    try:
        with pytest.raises(graph.GraphError):
            graph._raw_query(_W, {"id": "x", "nmFenceGen": 9})
    finally:
        graph._fence_disarm(saved)
    assert g.sent == []


def test_fence_write_classifier_matches_graphquery_audit():
    assert graph._RE_FENCE_MAY_WRITE.pattern == _server._RE_CYPHER_MAY_WRITE.pattern
    assert graph._RE_FENCE_MAY_WRITE.flags == _server._RE_CYPHER_MAY_WRITE.flags


def test_task_update_fenced_is_not_fenced_twice(fence_graph):
    """The heartbeat's own CAS: with the lease lost it still returns no rows
    (the heartbeat's signal), it does not raise, and it is sent unprefixed."""
    t = Tasks()
    g = fence_graph(t)
    tid, saved = _armed(t)
    t.rows[tid].update(dispatch_gen=2, claimed_gen=2)
    real_exec = g.execute_query

    def cas(**kw):  # the statement's own CAS: gen 1 matches nothing any more
        real_exec(**kw)
        return {"payload": _Payload([])}
    g.execute_query = cas
    try:
        assert _server._task_update_fenced(tid, gen=1, outcome="[running] beat") == []
    finally:
        graph._fence_disarm(saved)
    assert g.sent and not g.sent[0].startswith(graph._FENCE_GUARD)
    assert graph._FENCE_READ not in g.sent


# ── executor: the fence around the attempt's data writes ─────────────────

def _routed(s):
    """MemStore whose writes are sent through the real graph query path first
    (as the typed tools are), so the fence decides whether they land."""
    real_create, real_body = s.create, s.update_body

    def create(doc):
        graph._raw_query(_W, {"id": doc["@id"]})
        return real_create(doc)

    def update_body(pass_iri, body):
        graph._raw_query("MATCH (p {id: $id}) CREATE (p)-[:v]->(:V) RETURN p.id AS id",
                         {"id": pass_iri})
        return real_body(pass_iri, body)
    s.create, s.update_body = create, update_body
    return s


class _Supersede(FakeCode):
    """Attempt 2 claims the task while attempt 1 fetches unit ``at``."""

    def __init__(self, texts, tasks, at):
        super().__init__(texts)
        self.tasks, self.at = tasks, at

    def fetch_unit(self, ref):
        if int(ref.unit_id, 16) == self.at:
            for row in self.tasks.rows.values():
                row.update(dispatch_gen=row["dispatch_gen"] + 1,
                           claimed_gen=row["dispatch_gen"] + 1)
        return super().fetch_unit(ref)


def _supersede_after_stamp(s, tasks, n):
    """Attempt 2 claims the task right after attempt 1 writes unit ``n``'s
    stamp (its last write), so attempt 1 is between batches (the next batch is fetched before this batch's claims, so a claim during
    that fetch no longer falls between batches; see the pipeline row)."""
    real = s.create
    stamps = [0]

    def create(doc):
        out = real(doc)
        if doc.get("dcterms:subject") == TAGS[R.TAG_CONSTRUED]:
            stamps[0] += 1
            if stamps[0] == n:
                for row in tasks.rows.values():
                    row.update(dispatch_gen=row["dispatch_gen"] + 1,
                               claimed_gen=row["dispatch_gen"] + 1)
        return out
    s.create = create
    return s


def test_superseded_attempt_next_write_batch_writes_nothing(tmp_path, fence_graph, capsys):
    """Attempt 1 writes batch 1, attempt 2
    claims the task (gen 2) between attempt 1's batches. Attempt 1's next
    write batch is refused by the fence with no graph write: no unit, pass or
    claim of batch 2, no terminal update, exit 3 lease lost."""
    s, t = _routed(_store()), Tasks()
    g = fence_graph(t)
    texts = [DEC if i % 2 == 0 else "no decision\n" for i in range(EX.BATCH + 2)]
    f = FakeCode(texts)
    _supersede_after_stamp(s, t, EX.BATCH)
    applied_ids = lambda: {p.get("id") for _b, p in g.applied}  # noqa: E731
    res, d, _ = _run(s, t, f, tmp=tmp_path)
    assert res.code == 3 and res.lease_lost and res.status == ""
    # The refused write ended the attempt at once (not as blocked units whose
    # verdict then failed to land).
    assert "lease lost: nothing more is written covered=12/14" in capsys.readouterr().err
    late = {doc["@id"] for name, doc in s.calls if name == "CreateEntity"
            and "change 13" in str(doc.get("dcterms:title"))}
    assert late == set()  # MemStore never saw batch 2's first unit
    assert not any(str(i or "").endswith(_sha(EX.BATCH + 1)) for i in applied_ids())
    assert g.sent.count(graph._FENCE_READ) == 1  # one write refused, then latched
    assert all(st is None for st, _o in t.updates)  # heartbeat only, no verdict
    assert res.covered == EX.BATCH and d.settles == []
    assert all(os.environ.get(k) is None for k in _FENCE_KEYS)


def test_fenced_attempt_happy_path_and_request_counts(tmp_path, fence_graph):
    """Every data write of a live attempt carries the guard and lands; the
    fence is off for the terminal update and the settle; the budget sees
    every request once, and at ~0.17 s per request nothing waits."""
    clock = _FakeClock()
    s, t = _routed(_store()), Tasks()
    g = fence_graph(t, clock=clock)
    seen = {}

    class D(Deps):
        def budget(self):
            self.b = EX.RequestBudget(10, clock=clock, sleep=clock.sleep)
            return self.b

        def settle(self, project, **kw):
            seen["settle"] = os.environ.get(graph.FENCE_ENV)
            return super().settle(project, **kw)

    real_update = t.update

    def update(tid, *, gen, status, outcome):
        if status is not None:
            seen["terminal"] = os.environ.get(graph.FENCE_ENV)
        return real_update(tid, gen=gen, status=status, outcome=outcome)
    t.update = update
    f = FakeCode([DEC, "no decision\n", DEC])
    tid = t.add("work")
    d = D(s, t, f)
    t0 = clock.t
    res = EX.Executor(tid, deps=d, cwd=tmp_path, heartbeat_s=3600, out=io.StringIO()).run()
    assert res.status == "done" and res.covered == 3
    writes = [q for q in g.sent if q != graph._FENCE_READ]
    assert len(writes) >= 3 * 3 and all(q.startswith(graph._FENCE_GUARD) for q in writes)
    assert graph._FENCE_READ not in g.sent and len(g.applied) == len(writes)
    assert seen == {"terminal": None}  # the work task is not settled when done
    # Every request passed the budget exactly once; at the measured ~0.17 s
    # per request one task sends ~5.9 per second, under 10, so none waited.
    assert d.b.requests == len(g.sent) and d.b.delayed == 0 and clock.slept == []
    assert d.b.requests / (clock.t - t0) < 10
    assert graph._request_budget is None  # uninstalled after the attempt
    assert all(os.environ.get(k) is None for k in _FENCE_KEYS)
    # The gate settles after its terminal update: both run with the fence off.
    gate = t.add("gate")
    res = EX.Executor(gate, deps=D(s, t, f), cwd=tmp_path, heartbeat_s=3600,
                      out=io.StringIO()).run()
    assert res.status == "done" and seen == {"terminal": None, "settle": None}


def test_stale_gate_watermark_cas_writes_nothing(tmp_path, fence_graph):
    """A watermark CAS from a stale gate attempt raises LeaseLost; the
    watermark is unchanged."""
    s, t, f, _ = _env()
    g = fence_graph(t)
    res, _d, _ = _run(s, t, f, tmp=tmp_path)
    assert res.status == "done"
    gate = t.add("gate")
    cas_q = "MATCH (r {id: $id}) WHERE r.w IS NULL SET r.w = $new RETURN r.id AS id"

    class D(Deps):
        def advance(self, project, entry, expected, new, repo):
            t.rows[gate].update(dispatch_gen=2, claimed_gen=2)  # reaped and claimed again
            rows = graph._raw_query(cas_q, {"id": entry["_iri"], "new": new})
            return len(rows)
    d = D(s, t, f)
    res = EX.Executor(gate, deps=d, cwd=tmp_path, heartbeat_s=3600, out=io.StringIO()).run()
    assert res.code == 3 and res.lease_lost
    assert not any(b == cas_q for b, _p in g.applied) and d.entry["watermark"] is None
    assert d.settles == []


# ── the request budget ──────────────────────────────────────────────

def test_budget_requests_under_the_rate_never_wait():
    clock = _FakeClock()
    b = EX.RequestBudget(10, clock=clock, sleep=clock.sleep)
    for _ in range(60):  # one unit's ~60 requests at the measured 0.17 s each
        b.take()
        clock.t += 0.17
    assert (b.requests, b.delayed, clock.slept) == (60, 0, [])


def test_budget_burst_above_the_rate_is_delayed():
    clock = _FakeClock()
    b = EX.RequestBudget(10, clock=clock, sleep=clock.sleep)
    t0 = clock.t
    for _ in range(25):
        b.take()
    assert b.requests == 25 and b.delayed == 15  # the burst of 10 passes at once
    assert clock.t - t0 == pytest.approx(1.5) and b.waited_s == pytest.approx(1.5)
    assert "graph requests=25 delayed=15" in b.line()


def test_budget_one_token_per_request_retries_included(fence_graph, monkeypatch):
    """The request budget counts requests sent, once each: a conflict retry and a credential
    retry are second requests and take a second token; nothing else does."""
    clock = _FakeClock()
    g = fence_graph()
    b = EX.RequestBudget(10, clock=clock, sleep=clock.sleep)
    graph._set_request_budget(b.take)
    monkeypatch.setattr(graph, "_CONFLICT_BASE_DELAY", 0.0)
    monkeypatch.setattr(graph, "_refresh_credentials_for_retry", lambda: None)
    try:
        graph._query(_W, {"id": "a"}, retry_on_conflict=True)
        assert b.requests == len(g.sent) == 1
        conflict = type("ConflictException", (Exception,), {})
        g.raises.append(conflict("ConflictException: concurrent"))
        graph._query(_W, {"id": "b"}, retry_on_conflict=True)
        assert b.requests == len(g.sent) == 3
        g.raises.append(RuntimeError("ExpiredTokenException"))
        graph._raw_query(_W, {"id": "c"})
        assert b.requests == len(g.sent) == 5
    finally:
        graph._set_request_budget(None)


def test_budget_wait_is_not_counted_as_graph_time(fence_graph):
    clock = _FakeClock()
    fence_graph()
    b = EX.RequestBudget(1, burst=1, clock=clock, sleep=clock.sleep)
    graph._set_request_budget(b.take)
    try:
        graph._timing.neptune_ms = 0
        graph._raw_query(_W, {"id": "a"})
        graph._raw_query(_W, {"id": "b"})  # waits 1 s on the fake clock
    finally:
        graph._set_request_budget(None)
    assert b.delayed == 1 and graph._timing.neptune_ms < 1000


@pytest.mark.parametrize("raw,local,want", [
    (None, False, 10.0), ("5", False, 5.0), ("50", False, 10.0), ("50", True, 50.0),
    ("0", True, None), ("0", False, 10.0), ("x", False, 10.0), ("-1", True, 10.0),
    ("inf", True, 10.0), ("0.01", False, 0.1)])
def test_graph_rps_knob(monkeypatch, raw, local, want):
    """NM_BF2_GRAPH_RPS: default 10; more than 10, or 0 (no budget), only on a
    local endpoint; anything else falls back to 10."""
    if raw is None:
        monkeypatch.delenv(EX.GRAPH_RPS_ENV, raising=False)
    else:
        monkeypatch.setenv(EX.GRAPH_RPS_ENV, raw)
    if not local:
        monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL",
                           "https://g-abc.us-west-2.neptune-graph.amazonaws.com")
    assert EX.graph_rps() == want


def test_executor_installs_one_budget_per_attempt(tmp_path, monkeypatch):
    """The default Deps.budget is the knob's bucket, installed only for the
    attempt; a budget that cannot be made never stops it."""
    monkeypatch.setenv(EX.GRAPH_RPS_ENV, "4")
    s, t, f, _ = _env()
    seen = []

    class D(Deps):
        def update(self, task_iri, *, gen, status, outcome):
            seen.append(graph._request_budget)
            return super().update(task_iri, gen=gen, status=status, outcome=outcome)
    tid = t.add("work")
    ex = EX.Executor(tid, deps=D(s, t, f), cwd=tmp_path, heartbeat_s=3600, out=io.StringIO())
    assert ex.run().status == "done"
    assert ex.budget.rate == 4.0 and all(x == ex.budget.take for x in seen)
    assert graph._request_budget is None

    class Broken(Deps):
        def budget(self):
            raise RuntimeError("no clock")
    t2 = Tasks()
    s2 = _store()
    tid2 = t2.add("work")
    ex2 = EX.Executor(tid2, deps=Broken(s2, t2, FakeCode([DEC])), cwd=tmp_path,
                      heartbeat_s=3600, out=io.StringIO())
    assert ex2.run().status == "done" and ex2.budget is None


# ── the docs skip summary in a live run ───────────────────────────────────

GH_ITEMS_KEY = f"github:{GH_ROOT}"


def _github_child(tmp_path, skipped):
    """A github source over the real fetch process: its canonical stored
    command, and a ``<root>/bin/neptune-memory-fetch`` that answers the list
    op with no items and ``skipped`` counts, writing nothing else."""
    from neptune_memory.backfill.fetchers import github as GH
    _fake_fetcher(tmp_path / "root", f"""
        for line in sys.stdin:
            op = json.loads(line).get("op")
            if op == "list":
                print(json.dumps({{"k": "listed", "head": None, "skipped": {skipped!r}}}),
                      flush=True)
            else:
                break
    """)
    return {"_iri": REG, "source_key": GH_ITEMS_KEY, "adapter": "github", "root_id": GH_ROOT,
            "enabled": True, "disabled": "none", "watermark": None,
            "watermark_kind": "iso-utc-us", "fetch_command": GH.canonical_fetch_command(GH_ROOT),
            "contract": 2}


def test_docs_skip_summary_reaches_the_worker_output_and_status(tmp_path, capsys):
    """A docs fetcher's skip counts reach the executor on the ``listed``
    line, not the fetch child's stderr (which the real ProcessFetch keeps only
    as an error tail). Over the real fetch process and the real executor, the
    summary is in the worker output (stderr, pumped into output.log) and in
    ``status``."""
    from neptune_memory.backfill import status as STS
    entry = _github_child(tmp_path, {"bot_only": 1, "unreadable": 2})

    class D(Deps):
        def fetch(self, e):
            c = FP.ProcessFetch(e["fetch_command"], e["source_key"], root=tmp_path / "root",
                                environ=dict(os.environ))
            self.fetch_clients.append(c)
            return c
    s, t = _store(), Tasks()
    tid = t.add("work", key=entry["source_key"])
    d = D(s, t, None, entry=entry)
    res = EX.Executor(tid, deps=d, cwd=tmp_path, heartbeat_s=3600, out=io.StringIO()).run()
    assert res.status == "done", res
    err = capsys.readouterr().err
    want = f"[bf2-fetch] {GH_ITEMS_KEY}: skipped 1 only bots wrote in, 2 no longer shown"
    assert want in err.splitlines()
    ev = STS.from_coverage(d.evidence(PROJECT, entry))
    assert ev.skipped == {"bot_only": 1, "unreadable": 2}
    rep = STS.evaluate(registry.Registry(sources=[entry]), {GH_ITEMS_KEY: ev})
    (row,) = rep.sources
    assert row["skipped"] == {"bot_only": 1, "unreadable": 2}
    skip = [ln for ln in rep.lines if "no longer shown" in ln]
    # Indented under the source's own line.
    assert skip == ["  skipped 1 only bots wrote in, 2 no longer shown."]
    assert owner_text_ok(skip[0])


def test_no_skip_line_and_no_skip_field_when_nothing_was_skipped(tmp_path, capsys):
    """The line is absent when every count is 0 (code sources too)."""
    from neptune_memory.backfill import status as STS
    s, t, f, _ = _env()
    res, d, _ = _run(s, t, f, tmp=tmp_path)
    assert res.status == "done"
    assert "[bf2-fetch]" not in capsys.readouterr().err
    ev = STS.from_coverage(d.evidence(PROJECT, d.entry))
    assert ev.skipped == {}
    rep = STS.evaluate(registry.Registry(sources=[d.entry]), {KEY: ev})
    assert "skipped" not in rep.sources[0] and len(rep.lines) == 1


def test_listed_line_carries_the_skip_counts():
    """The structured field: ``listed`` carries ``skipped`` for a fetcher that
    counts, and the executor side reads it into ``Listing.skipped``."""
    class Counting(FakeCode):
        def list_units(self, wm=None, horizon_us=None):
            self.skipped = {"kind": 2, "private": 0}
            return super().list_units(wm, horizon_us)
    sess = FP.Session(Counting([DEC]), "code")
    lines, _ = sess.handle({"op": "list", "watermark": None, "window": None})
    assert lines[-1]["k"] == "listed" and lines[-1]["skipped"] == {"kind": 2, "private": 0}
    assert FP.LocalFetch(FP.Session(Counting([DEC]), "code")).list(None, None).skipped == \
        {"kind": 2, "private": 0}
    assert "skipped" not in FP.Session(FakeCode([DEC]), "code").handle(
        {"op": "list", "watermark": None, "window": None})[0][-1]


@pytest.mark.parametrize("skipped", [{"kind": -1}, {"kind": True}, {"kind": "2"}, ["kind"],
                                     {"": 1}])
def test_a_malformed_skip_field_is_a_broken_reader(skipped):
    with pytest.raises(FP.FetchProblem) as got:
        FP._listing([{"k": "listed", "head": None, "skipped": skipped}], KEY)
    assert got.value.cls == "transient"


def test_skip_lines_per_docs_family():
    """The owner wording stays with the github fetcher; zero counts give no
    line, and a family that does not count skips has none."""
    assert FP.skip_line(GH_ITEMS_KEY, {"bot_only": 2, "unreadable": 1}) == (
        f"[bf2-fetch] {GH_ITEMS_KEY}: skipped 2 only bots wrote in, 1 no longer shown")
    assert FP.skip_line(GH_ITEMS_KEY, {"bot_only": 0, "unreadable": 0}) is None
    assert FP.skip_line(GH_ITEMS_KEY, {}) is None
    assert FP.skip_line(FETCH_KEY, {}) is None
    assert FP.skip_line(FETCH_KEY, {"kind": 1}) is None


def test_manifest_skip_fields_round_trip_through_the_manifest_line():
    """The counts ride the manifest's ``nm-manifest`` line as optional
    ``skipped_<reason>`` ints; an unknown reason is not a field."""
    from neptune_memory.backfill import nm_lines
    fields = R.manifest_skip_fields({"archived": 1, "private": 0, "unconfirmed": 2, "other": 5})
    assert fields == {"skipped_archived": 1, "skipped_private": 0, "skipped_unconfirmed": 2}
    names = {f["name"] for f in nm_lines.registry()["kinds"]["nm-manifest"]["fields"]}
    assert set(R.MANIFEST_SKIP_FIELDS) <= names
    ctx = R.Context(project=PROJECT, harvested=HARV, registration=REG,
                    source_key=GH_ITEMS_KEY, tags=TAGS)
    doc = R.manifest_doc(ctx, BASE + "resource/R-m", RUN, "s3://b/k", dict(
        fields, origin="code", until="1", contiguous=True, exhausted=True, units=0,
        sha256="0" * 64))
    line = nm_lines.parse(doc["dcterms:description"])
    assert R.manifest_skipped(line.fields) == {"archived": 1, "private": 0, "unconfirmed": 2}
    plain = R.manifest_doc(ctx, BASE + "resource/R-m", RUN, "s3://b/k", dict(
        origin="code", until="1", contiguous=True, exhausted=True, units=0, sha256="0" * 64))
    assert R.manifest_skipped(nm_lines.parse(plain["dcterms:description"]).fields) == {}


# ── one batch ahead; construal_concurrency; a busy model ─────────────────
# The next batch is fetched and construed while this batch is written, the
# executor reads construal_concurrency, and a throttled model past the
# construer's retries is a retryable block, not an unexpected error.

import threading  # noqa: E402

from neptune_memory.backfill import writer as _WR  # noqa: E402


class _Watched:
    """The stub construer, timing each call against the store's writes:
    ``starts[key]`` is the number of store calls made when the call for the
    batch holding ``key`` started. A call for a unit in ``hold`` waits until
    a claim write of an earlier batch lands after it started (or 3 s)."""

    def __init__(self, s, hold=()):
        self.inner = _stub_construer.StubConstruer("fixed")
        self.s, self.hold = s, set(hold)
        self.starts, self.overlapped, self.calls = {}, {}, 0
        self.lock = threading.Lock()

    def describe(self):
        return self.inner.describe()

    def complete(self, prompt):
        keys = [u.key for u in prompt.units]
        at = len(self.s.calls)
        with self.lock:
            self.calls += 1
            for k in keys:
                self.starts.setdefault(k, at)
        if self.hold & set(keys):
            deadline = time.time() + 3
            while time.time() < deadline:
                if any(c[0] == "CreateEntity" and c[1].get("@type") == "ibis:Issue"
                       for c in self.s.calls[at:]):
                    self.overlapped[keys[0]] = True
                    break
                time.sleep(0.01)
            else:
                self.overlapped[keys[0]] = False
        return self.inner.complete(prompt)


def _key(n):
    return f"{KEY}:{_sha(n)}"


def _stamps_at(s):
    """Indexes in ``s.calls`` of every construed-stamp create, in order."""
    return [i for i, c in enumerate(s.calls) if c[0] == "CreateEntity"
            and c[1].get("dcterms:subject") == TAGS[R.TAG_CONSTRUED]]


def _first_create_of(s, n):
    return next(i for i, c in enumerate(s.calls) if c[0] == "CreateEntity"
                and c[1].get("dcterms:title") == f"pkg: change {n}")


def test_the_next_batch_is_asked_while_this_batch_is_written(tmp_path):
    """A: batch 2's model call starts before batch 1's claims are written
    and runs while they are; nothing of batch 2 is written before batch 1's
    last write (its last stamp)."""
    texts = [DEC] * (2 * EX.BATCH)
    s, t, f, _ = _env(texts=texts)
    c = _Watched(s, hold={_key(EX.BATCH + 1)})
    res, d, _ = _run(s, t, f, tmp=tmp_path, construer=c)
    assert (res.status, res.covered) == ("done", 2 * EX.BATCH)
    stamps = _stamps_at(s)
    assert len(stamps) == 2 * EX.BATCH
    last_of_batch1 = stamps[EX.BATCH - 1]
    assert c.starts[_key(EX.BATCH + 1)] < last_of_batch1        # asked ahead
    assert c.overlapped == {_key(EX.BATCH + 1): True}           # ran beside the writes
    assert _first_create_of(s, EX.BATCH + 1) > last_of_batch1   # written after batch 1
    assert c.calls == 2


def test_the_graph_ends_the_same_as_one_batch_at_a_time(tmp_path, monkeypatch):
    texts = [DEC if i % 3 else "QUESTION: Keep Y?\n" for i in range(2 * EX.BATCH + 3)]
    s, t, f, _ = _env(texts=texts)
    res, _d, _ = _run(s, t, f, tmp=tmp_path / "a")
    with monkeypatch.context() as m:
        m.setattr(_WR.Writer, "prefetch", lambda self, units: None)
        s2, t2, f2, _ = _env(texts=texts)
        res2, _d2, _ = _run(s2, t2, f2, tmp=tmp_path / "b")
    assert (res.status, res.covered) == (res2.status, res2.covered) == ("done", len(texts))
    assert {n: (v["type"], v["edges"]) for n, v in s.nodes.items()} == \
        {n: (v["type"], v["edges"]) for n, v in s2.nodes.items()}
    assert [c[0] for c in s.calls] == [c[0] for c in s2.calls]


def _lease_lost_on_issue(s, n, wait=None):
    """Raise LeaseLost on the ``n``-th Issue create (inside batch 1's claims,
    after batch 2 was asked ahead); ``wait()`` first, when given."""
    real = s.create
    seen = [0]

    def create(doc):
        if doc.get("@type") == "ibis:Issue":
            seen[0] += 1
            if seen[0] == n:
                if wait is not None:
                    wait()
                raise graph.LeaseLost("the task's lease was lost; this write was not made")
        return real(doc)
    s.create = create


def _until(cond, s=3.0):
    deadline = time.time() + s
    while not cond() and time.time() < deadline:
        time.sleep(0.01)


def test_an_abort_mid_pipeline_leaves_the_state_one_batch_at_a_time_leaves(
        tmp_path, monkeypatch):
    """A crash while batch 1's claims are written and batch 2 is being asked:
    the graph holds exactly what it held when one batch ran at a time (batch 2's answers are
    dropped, nothing of it is written), the prefetch is stopped, and the next
    attempt finishes the run with the ids an unbroken run writes."""
    texts = [DEC] * (2 * EX.BATCH)
    s, t, f, _ = _env(texts=texts)
    c = _Watched(s)
    _lease_lost_on_issue(s, 3, wait=lambda: _until(lambda: c.calls >= 2))
    res, _d, ex = _run(s, t, f, tmp=tmp_path / "a", construer=c)
    with monkeypatch.context() as m:
        m.setattr(_WR.Writer, "prefetch", lambda self, units: None)
        s2, t2, f2, _ = _env(texts=texts)
        _lease_lost_on_issue(s2, 3)
        c2 = _Watched(s2)
        res2, _d2, _ = _run(s2, t2, f2, tmp=tmp_path / "b", construer=c2)
    assert (c.calls, c2.calls) == (2, 1)        # batch 2 was asked ahead, then dropped
    assert res.code == res2.code == 3 and res.lease_lost and res2.lease_lost
    assert {n: v["type"] for n, v in s.nodes.items()} == {n: v["type"] for n, v in s2.nodes.items()}
    assert not any(f"change {n}" in str(v["props"].get("dcterms:title"))
                   for v in s.nodes.values() for n in range(EX.BATCH + 1, 2 * EX.BATCH + 1))
    alive = [th for th in threading.enumerate() if th.name == "bf2-prefetch"]
    for th in alive:
        th.join(5)
    assert not any(th.is_alive() for th in alive)
    # The next attempt resumes and ends with the ids of an unbroken run.
    s.create = MemStore.create.__get__(s)
    res3, _d3, _ = _run(s, t, f, tmp=tmp_path / "c")
    clean, tc, fc_, _ = _env(texts=texts)
    res4, _d4, _ = _run(clean, tc, fc_, tmp=tmp_path / "d")
    assert (res3.status, res4.status) == ("done", "done")
    # Decision ids are minted by DecisionCreate (the double numbers them in
    # call order), not derived: compared by count.
    det = lambda st: {n for n, v in st.nodes.items() if v["type"] != "Decision"}  # noqa: E731
    assert det(s) == det(clean)
    assert len(s.of_type("Decision")) == len(clean.of_type("Decision")) == 2 * EX.BATCH


def test_a_fetch_failure_of_the_next_batch_is_met_at_its_own_turn(tmp_path, capsys):
    """The next batch is fetched ahead, but a fetch that fails there stops
    the attempt only after this batch is written, naming the unit, as before."""
    texts = [DEC] * (EX.BATCH + 3)
    s, t, f, _ = _env(texts=texts)
    seen = _failing_fetch(f, at=EX.BATCH + 2)
    tid = t.add("work", gen=2)
    res = EX.Executor(tid, deps=Deps(s, t, f), cwd=tmp_path, heartbeat_s=3600).run()
    assert (res.status, res.cls, res.covered) == ("blocked", V.TRANSIENT, EX.BATCH)
    assert len(_stamps_at(s)) == EX.BATCH
    line = next(l for l in capsys.readouterr().err.splitlines() if "FetchProblem" in l)
    assert f"unit={seen[EX.BATCH + 1]}" in line and GIT_LINE in line


class _KDeps(Deps):
    def __init__(self, *a, k=None, **kw):
        super().__init__(*a, **kw)
        self.k = k
        self.pools = 0

    def concurrency(self):
        return self.k

    def pool(self):
        self.pools += 1
        return construal.HostPool(Path(os.environ["HOME"]) / "slots")


def _writer_k(tmp_path, monkeypatch, k):
    s, t, f, _ = _env()
    got = {}
    real = EX.Executor._writer

    def capture(self, *a):
        w = real(self, *a)
        got["w"] = w
        return w
    monkeypatch.setattr(EX.Executor, "_writer", capture)
    tid = t.add("work")
    d = _KDeps(s, t, f, k=k)
    res = EX.Executor(tid, deps=d, cwd=tmp_path, heartbeat_s=3600, out=io.StringIO()).run()
    return res, got.get("w"), d, t


@pytest.mark.parametrize("k,want,pools", [(None, 1, 0), (1, 1, 0), (2, 2, 1), (4, 4, 1)])
def test_construal_concurrency_reaches_the_writer(tmp_path, monkeypatch, k, want, pools):
    """C: config.json's construal_concurrency is the writer's k; unset is 1,
    as before (no host pool); above 1 the host pool bounds the computer."""
    res, w, d, _t = _writer_k(tmp_path, monkeypatch, k)
    assert res.status == "done" and w.k == want and d.pools == pools
    assert (w.pool is None) == (pools == 0)


@pytest.mark.parametrize("k", [0, 5, "2", True, 2.0])
def test_a_bad_construal_concurrency_stops_the_task_config(tmp_path, monkeypatch, k):
    res, w, _d, t = _writer_k(tmp_path, monkeypatch, k)
    assert (res.status, res.cls) == ("blocked", V.CONFIG) and w is None
    assert res.reason == EX.BAD_CONCURRENCY and owner_text_ok(EX.BAD_CONCURRENCY)
    assert t.updates[-1][1] == "[config] " + EX.BAD_CONCURRENCY


def test_the_setting_is_read_from_config_json(tmp_path, monkeypatch):
    from neptune_memory.backfill import construer_select as cs
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(tmp_path / "data"))
    from neptune_memory.backfill.cli import config_path
    path = config_path(os.environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"construal_concurrency": 3}))
    assert cs.concurrency_setting(os.environ) == 3 and EX.Deps().concurrency() == 3
    path.write_text(json.dumps({}))
    assert cs.concurrency_setting(os.environ) is None
    path.write_text("not json")
    assert cs.concurrency_setting(os.environ) is None


class _Throttled:
    """A construer whose every call is throttled past its own retries."""

    name = "bedrock"

    def describe(self):
        return {"model": "m"}

    def complete(self, prompt):
        from botocore.exceptions import ClientError
        raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}},
                          "InvokeModel")


@pytest.mark.parametrize("k", [1, 4])
def test_a_model_throttled_past_its_retries_is_a_retryable_block(tmp_path, monkeypatch, k):
    """C: Bedrock throttling under k > 1 (or 1) ends the attempt blocked
    [transient] with a plain reason, never the unexpected-error block."""
    s, t, f, _ = _env()
    tid = t.add("work")
    d = _KDeps(s, t, f, k=k, construer=_Throttled())
    res = EX.Executor(tid, deps=d, cwd=tmp_path, heartbeat_s=3600, out=io.StringIO()).run()
    assert (res.status, res.cls, res.code) == ("blocked", V.TRANSIENT, 3)
    assert res.reason == EX.MODEL_BUSY and owner_text_ok(EX.MODEL_BUSY)
    assert t.updates[-1][1].startswith("[transient ")


# ── the estimate by part and the budget warning ──────────────────────────
# An estimate of "2 items, ~1m ... at 44.7 s per item" for a document read in
# 10 parts plus one in 1 part took 13 minutes of wall clock, and the
# construer_max_tokens 8192 warning never reached the worker log.

#: A commit message past construal.UNIT_CAP: read in 2 parts (line windows).
LONG = DEC + "a plain line of the commit message\n" * 600


def test_an_item_read_in_parts_gets_an_estimate_by_part_once(tmp_path, capsys):
    s, t = _store(), Tasks()
    f = FakeCode([LONG, LONG, DEC])
    res, d, _ = _run(s, t, f, tmp=tmp_path)
    assert res.status == "done"
    err = capsys.readouterr().err.splitlines()
    by_part = [l for l in err if l.startswith("[bf2-exec] estimate by part: ")]
    assert by_part == ["[bf2-exec] estimate by part: code:pkg: 3 items in 5 parts, ~2m of "
                       "reading if nothing stops it, at 24.7 s per part (code, measured, each "
                       "counted as one part); one worker reads this source, one part at a time"]
    assert owner_text_ok(by_part[0][len("[bf2-exec] estimate by part: "):])


def test_no_estimate_by_part_when_no_item_is_split(tmp_path, capsys):
    s, t, f, _ = _env()
    _run(s, t, f, tmp=tmp_path)
    assert "estimate by part" not in capsys.readouterr().err


def test_the_listing_estimate_says_parts_are_not_counted_for_a_family_read_in_parts(
        tmp_path, capsys):
    from neptune_memory.backfill import status as _st
    ex = EX.Executor("task/T-x", deps=Deps(_store(), Tasks(), FakeCode([DEC])), cwd=tmp_path)
    ex.task = SimpleNamespace(source_key=GH_ITEMS_KEY)
    ex.d.rates = lambda: {"github": {"s_per_unit": 44.7, "units": 168}}
    ex._log_estimate(2)
    (line,) = [l for l in capsys.readouterr().err.splitlines() if "estimate: " in l]
    assert line.endswith("one worker reads this source, one item at a time; "
                         + _st.PARTS_UNKNOWN), line
    assert owner_text_ok(line[len("[bf2-exec] estimate: "):])


def _unit(n, text):
    ref = UnitRef(adapter="github", root_id=GH_ROOT, unit_id=f"pull/{n}", rev=_sha(n))
    return Unit(ref=ref, canonical_url=f"https://github.com/example/repo/pull/{n}", title="r",
                body=text, complete=True)


def test_parts_left_is_exact_once_every_item_is_fetched_else_about(tmp_path):
    ex = EX.Executor("task/T-x", deps=Deps(_store(), Tasks(), FakeCode([DEC])), cwd=tmp_path)
    assert ex.parts_left() is None
    ex._unfetched, ex.phase = 4, "write"
    long_doc = "\n".join(f"# Section {i}\n" + "words of the review\n" * 300 for i in range(4))
    a, b = _unit(1, long_doc), _unit(2, "short")
    ex._count_parts([a, b])
    pa = len(construal.split_text(long_doc, adapter="github"))
    assert pa > 1
    # 2 fetched (pa + 1 parts) and 2 not fetched yet at (pa + 1) / 2 per item.
    assert ex.parts_left() == (pa + 1 + -(-2 * (pa + 1) // 2), False)
    assert ex._parts_field() == f"~{ex.parts_left()[0]}"
    ex._count_parts([_unit(3, "x"), _unit(4, "y")])
    assert ex.parts_left() == (pa + 3, True) and ex._parts_field() == str(pa + 3)
    ex._written(a.ref.key)
    assert ex.parts_left() == (3, True)
    assert "parts=3" in ex.heartbeat_text().split()


def test_the_heartbeat_carries_parts_and_status_reads_them():
    from neptune_memory.backfill import status as _st
    text = EX.heartbeat_text("h", "1", "write", 1, 2, "t0", 1, "2026-11-16T10:31:00Z",
                             f"{GH_ITEMS_KEY}:pull/1", "~11")
    assert text.split()[4:] == ["t0=t0", "pg=1", "parts=~11", "done=2026-11-16T10:31:00Z",
                                f"at={GH_ITEMS_KEY}:pull/1"]
    row = {"title": f"backfill-v2 work: {GH_ITEMS_KEY}", "outcome": text, "id": "task/T-x",
           "modified": EX._now_iso()}
    assert _st.hb_parts(_st.live_tasks([row])[GH_ITEMS_KEY]) == (11, False)
    assert "parts=" not in EX.heartbeat_text("h", "1", "write", 1, 2, "t0", None)


def test_the_rate_is_recorded_with_its_parts(tmp_path, capsys):
    res, d = _clock_run(tmp_path, 12)
    assert res.status == "done"
    got = LS.read_rates()["code"]
    assert got["parts"] == 12 and got["s_per_part"] == pytest.approx(got["s_per_unit"])


def _low_budget_config(home):
    cfg = home / ".kiro/crew/apps/neptune-memory/data/config.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({"construer_max_tokens": 8192}))
    return cfg


def test_the_low_output_budget_warning_is_printed_once_per_attempt(tmp_path, capsys):
    """13 items in two batches, each read in 2 parts: one warning line."""
    cfg = _low_budget_config(tmp_path / "home")
    s, t = _store(), Tasks()
    f = FakeCode([LONG] * 13)
    res, d, _ = _run(s, t, f, tmp=tmp_path)
    assert res.status == "done" and len(f.fetched) == 13
    err = capsys.readouterr().err.splitlines()
    warn = [l for l in err if "construer_max_tokens 8192" in l]
    assert warn == [f"[bf2-exec] warning: construer_max_tokens 8192 in {cfg} is below the "
                    "default 24576: long items are cut off and split; set 24576 there"], warn


def test_no_budget_warning_at_the_default(tmp_path, capsys):
    s, t, f, _ = _env()
    _run(s, t, f, tmp=tmp_path)
    assert "construer_max_tokens" not in capsys.readouterr().err


# A batch of long items was once left out of the rate as a pause (bound 75 s
# per item) and fewer than 12 items recorded nothing, so the rate per part
# never learned from long items; and an item skipped at fetch kept
# parts_left extrapolated ("~") for good.

def test_a_batch_of_long_items_is_not_left_out_of_the_rate_as_a_pause(tmp_path, capsys):
    """2 items in many parts at 200 s each (over 75 s per
    item, under 75 s per part) is recorded, with its parts."""
    texts = [DEC + "a plain line of the commit message\n" * 5000, LONG]
    clock = _ItemClock()
    s, t = _store(), Tasks()
    f = _ClockCode(texts, clock, per_unit=200.0)
    tid = t.add("work")
    d = _ClockDeps(s, t, f, clock=clock)
    capsys.readouterr()
    res = EX.Executor(tid, deps=d, cwd=tmp_path / "w", heartbeat_s=3600,
                      out=io.StringIO()).run()
    assert (res.status, res.covered) == ("done", 2)
    parts = sum(len(construal.split_text(f"c{i + 1}\n{x}", adapter="code"))
                for i, x in enumerate(texts))
    assert parts >= 12  # two items, as long a sample as twelve short ones
    got = LS.read_rates()["code"]
    assert got["parts"] == parts and got["s_per_part"] == pytest.approx(400.0 / parts)
    assert "[bf2-exec] rate: code 200.0 s per item over 2 items (recorded)" in \
        capsys.readouterr().err


def test_an_item_skipped_at_fetch_does_not_keep_the_parts_extrapolated(tmp_path):
    ex = EX.Executor("task/T-x", deps=Deps(_store(), Tasks(), FakeCode([DEC])), cwd=tmp_path)
    ex._unfetched, ex.phase = 3, "write"
    ex._count_parts([_unit(1, "a"), _unit(2, "b")])
    assert ex.parts_left() == (3, False)
    # The work loop subtracts the fetch's skips before counting (as in work()).
    ex._unfetched = max(0, ex._unfetched - 1)
    assert ex.parts_left() == (2, True)


class _GoneCode(FakeCode):
    """The second item is gone at the source: skipped at fetch."""

    def fetch_unit(self, ref):
        if ref.unit_id == _sha(2):
            from neptune_memory.backfill.units import UnitGone
            raise UnitGone(ref.key, "deleted")
        return super().fetch_unit(ref)


def test_parts_left_is_exact_after_a_fetch_skip_in_a_real_attempt(tmp_path, monkeypatch):
    seen = []
    orig = EX.Executor._log_parts_estimate

    def spy(self, n, covered):
        seen.append(self.parts_left())
        return orig(self, n, covered)
    monkeypatch.setattr(EX.Executor, "_log_parts_estimate", spy)
    s, t = _store(), Tasks()
    _run(s, t, _GoneCode([LONG, DEC, DEC]), tmp=tmp_path)
    assert seen and seen[0][1] is True, seen


# ── parts= drops as each item is written ──────────────────────────────────

def test_parts_left_drops_as_each_item_of_a_batch_is_written(tmp_path, monkeypatch):
    """Status counts an item covered once its writes land, so
    the heartbeat's ``parts=`` must drop then too, not when the batch's
    results come back; else a part-written batch of one-part items keeps the
    whole batch's parts and the stall limit stays long. A real attempt of 3
    items in one batch (one split in several parts): after each
    ``unit_written`` the parts left fall by that item's parts, ending at 0."""
    seen, before = [], []
    orig = EX.Executor._write_event

    def spy(self, name, **kw):
        out = orig(self, name, **kw)
        if name == "unit_write":
            # While the item's writes are in flight: its parts still count.
            before.append(self.parts_left())
        if name == "unit_written":
            seen.append((kw.get("key"), self.parts_left(), self._parts_of.get(kw.get("key"))))
        return out
    monkeypatch.setattr(EX.Executor, "_write_event", spy)
    s, t = _store(), Tasks()
    _run(s, t, FakeCode([LONG, DEC, DEC]), tmp=tmp_path)
    assert len(seen) == 3 and len(before) == 3, (seen, before)
    total = sum(n for _, _, n in seen)
    assert max(n for _, _, n in seen) > 1  # one item is split in parts
    left = total
    for (key, got, n), at_write in zip(seen, before):
        # Not before the item's write starts: its parts still count then.
        assert at_write == (left, True), (key, at_write, before)
        left -= n
        assert got == (left, True), (key, got, seen)
    assert seen[-1][1] == (0, True)


def test_an_item_dropped_at_its_write_is_not_counted_twice(tmp_path):
    """``_written`` after ``_drop_parts`` (the results loop after the
    writer's event) takes the item's parts off once."""
    ex = EX.Executor("task/T-x", deps=Deps(_store(), Tasks(), FakeCode([DEC])), cwd=tmp_path)
    ex.phase = "write"
    ex._count_parts([_unit(1, "a"), _unit(2, "b")])
    assert ex.parts_left() == (2, True)
    ex._write_event("unit_written", key=_unit(1, "a").ref.key)
    assert ex.parts_left() == (1, True)
    assert ex._parts_of.get(_unit(1, "a").ref.key) == 1  # kept for the rate sample
    ex._written(_unit(1, "a").ref.key)
    ex._written(_unit(1, "a").ref.key)
    assert ex.parts_left() == (1, True)
    ex._written(_unit(2, "b").ref.key)  # skipped without a write: dropped here
    assert ex.parts_left() == (0, True)


# ── a resumed attempt writes where its manifest says ──────────────────────

def test_a_resumed_attempt_writes_each_unit_on_its_manifest_concept(tmp_path, monkeypatch):
    """An attempt whose manifest exists (the first stopped right after it)
    writes every unit under the concept its manifest entry names, so status
    reads each item: before, the adoption read of batch 1 was kept for
    the run, so a later batch's unit whose URL a v1 Resource holds was
    minted a new concept, which status never reads (the item stayed not
    covered) and the model was asked about again."""
    from neptune_memory.backfill import nm_lines
    s, t, f, _ = _env()
    monkeypatch.setattr(EX, "BATCH", 1)
    url2 = f.canonical_url(f._refs()[1])
    legacy = s.plant("resource/R-0legacy2", "Resource",
                     {"dcterms:source": url2, "dcterms:description": "change 2, read by v1"},
                     {"dcterms:isPartOf": [PROJECT]})
    monkeypatch.setenv("NM_FAULT_AT", "after_manifest")
    monkeypatch.setenv("NM_FAULT_MODE", "exit")
    with pytest.raises(SystemExit):
        _run(s, t, f, tmp=tmp_path)
    monkeypatch.delenv("NM_FAULT_AT")
    rec = s.record(BASE + R.manifest_id(RUN, KEY))
    manifest = {u["key"]: u["unit"] for u in json.loads(s.load_json(rec["source"]))["units"]}
    assert manifest[f"{KEY}:{_sha(2)}"] == legacy
    row = next(iter(t.rows.values()))
    row.update(status=STATUS_ACTIVE, dispatch_gen=2, claimed_gen=2)
    s.reads.clear()
    res, d, _ = _run(s, t, f, tmp=tmp_path)
    assert (res.status, res.reason) == ("done", "read 3 of 3 items")
    written = {}
    for nid, v in s.nodes.items():
        line = nm_lines.parse(v["props"].get("dcterms:description"))
        if v["type"] == "Resource" and line is not None and line.kind == "nm-pass":
            (unit,) = v["edges"]["prov:wasDerivedFrom"]
            written.setdefault(unit, []).append(nid)
    assert set(written) == set(manifest.values())        # units written == manifest units
    assert all(len(p) == 1 for p in written.values())
    made = [v for v in s.nodes.values() if v["type"] == "Resource"
            and (nm_lines.parse(v["props"].get("dcterms:description")) or SimpleNamespace(
                kind=None)).kind == "nm-unit"]
    assert len(made) == 2                                # no duplicate concept for change 2
    ev = coverage.source_evidence(s.read, s.load_json, s.resolve, PROJECT, d.entry)
    assert len(ev.covered) == 3
    assert s.reads.count(coverage.ADOPTION) == 0         # the manifest decides


# ── the server's older-supervisor refusals ────────────────────────────────

def test_server_refusal_words_are_steps_worker_too_old_line():
    """Submit's, ProcedureRun's and the planner's worker_too_old words are
    step's WORKER_TOO_OLD line, so an owner reads one sentence for one cause."""
    from neptune_memory.backfill import step as SP
    assert _server._submit_error_words({"error": "worker_too_old"}) == SP.WORKER_TOO_OLD
    assert owner_text_ok(SP.WORKER_TOO_OLD)


def test_v2_planner_plans_nothing_for_an_older_supervisor(monkeypatch):
    """The v2 planner refuses before any read or write (the claim is then
    released by ProcedureRun, as for the engine-key refusal)."""
    from neptune_memory import dispatch as D
    from neptune_memory.backfill import pin
    from neptune_memory.backfill.step import WORKER_TOO_OLD
    monkeypatch.setattr(D, "running_supervisor_too_old_for_backfill_v2", lambda: True)

    def no_graph(*a, **k):
        raise AssertionError("the planner touched the graph although it refused")
    monkeypatch.setattr(_server, "_query_read", no_graph)
    monkeypatch.setattr(_server, "write_task_dag_atomic", no_graph)
    proj = "https://g.example/scope/S-0000abcdef12"
    r = json.loads(_server._decompose_v2(
        "PR-0000aaaa", "Proc", "https://g.example/scope/S-0000eeee0000", proj, False,
        engine_key=pin.engine_key(proj, "d" * 64), template_digest="d" * 64))
    assert r["cause"] == "worker-too-old" and r["error"] == WORKER_TOO_OLD, r
    assert "task_id" not in r and "submit_error" not in r, r


# ── a construal fetch that fails after its repeat ─────────────────────────

class _FetchFails(Deps):
    """Deps whose coverage check raises coverage.FetchFailed from a given
    S3 error (coverage._fetch_again's raise after one repeat)."""

    code = "SlowDown"

    def evidence(self, project, entry):
        from botocore.exceptions import ClientError
        err = ClientError({"Error": {"Code": self.code, "Message": "x"},
                           "ResponseMetadata": {"HTTPStatusCode": 503}}, "GetObject")
        raise coverage.FetchFailed("a construal object was not read after a repeat: "
                                   "ClientError") from err


@pytest.mark.parametrize("role", ["work", "gate"])
def test_a_construal_fetch_that_fails_after_its_repeat_is_a_transient_block(tmp_path, role):
    """S3 throttling (or a dropped connection) that survives
    coverage._fetch_again's repeat ends the work attempt or the gate blocked
    [transient] with a plain reason, so the requeue sweep starts it again;
    before, it fell to the unclassified "unexpected error" block (exit 1),
    which the sweep leaves to a person."""
    from neptune_memory.backfill import requeue as RQ
    s, t, f, _ = _env()
    if role == "gate":
        _run(s, t, f, tmp=tmp_path)
    tid = t.add(role)
    d = _FetchFails(s, t, f)
    res = EX.Executor(tid, deps=d, cwd=tmp_path, heartbeat_s=3600, out=io.StringIO()).run()
    assert (res.status, res.cls, res.code) == ("blocked", V.TRANSIENT, 3)
    assert res.reason == EX.SAVED_UNREAD and owner_text_ok(EX.SAVED_UNREAD)
    outcome = t.updates[-1][1]
    assert outcome.startswith("[transient ")
    assert RQ.kind("blocked", outcome) == ("requeue", V.TRANSIENT)
