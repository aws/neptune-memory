# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 ``status``: the single done predicate and its consumers
(test plan §3.8; design R9, R40).

U tier: no graph. The registry rows and per-source evidence are injected; the
local status file lives under a temp ``HOME``.

Not covered here: preflight's ``backfilled`` key, report-emit's
status line and the enable-sync gate read the status *record*, which the write
verb (settle) writes (status splits into a read verb and a write verb); the
observed-version replay and ``--operator`` lines land with it;
"as of"/stale-after-two-intervals needs a sync schedule, which R43 does not
ship; ``--project`` and ``--retry`` resolution land with ``--retry``.
"""
import json
import stat
import sys
import time
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(TEST_DIR))

import argparse  # noqa: E402
import re  # noqa: E402

from neptune_memory.backfill import cli  # noqa: E402
from neptune_memory.backfill import core  # noqa: E402
from neptune_memory.backfill import local_status as L  # noqa: E402
from neptune_memory.backfill import registry as R  # noqa: E402
from neptune_memory.backfill import status as ST  # noqa: E402
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402

MIN_COLLECTED = 258

SCOPE = "https://g.example/scope/S-0000abcdef12"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    # The graph the per-graph local files are keyed by: pinned
    # here, so a row reads the same layout in a dev shell as in CI.
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:8182")
    return tmp_path


def _path(home):
    """This graph's status file (per graph; flat with no graph)."""
    from neptune_memory.backfill import notify
    return notify.graph_dir("backfill-status", home) / "0000abcdef12.json"


def test_local_file_mode_and_nofollow(home):
    L.write(SCOPE, {"verdict": "incomplete"})
    p = _path(home)
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert stat.S_IMODE(p.parent.stat().st_mode) == 0o700
    assert L.read(SCOPE)["verdict"] == "incomplete"
    p.unlink()
    target = home / "elsewhere"
    target.write_text("keep")
    p.symlink_to(target)
    with pytest.raises(OSError):
        L.write(SCOPE, {"verdict": "done"})
    assert target.read_text() == "keep"


def test_local_file_redacted(home):
    L.write(SCOPE, {"reason": "the reply held AKIAIOSFODNN7EXAMPLE"})
    assert "AKIAIOSFODNN7EXAMPLE" not in _path(home).read_text()


def test_update_merges_and_records_attempt(home):
    L.write(SCOPE, {"verdict": "done", "host": "h1"})
    L.record_attempt(SCOPE, verb="step", code=3, reason="needs a person",
                     now="2026-11-02T08:00:00Z")
    got = L.read(SCOPE)
    assert got["verdict"] == "done"
    assert got["last_sync_attempt"] == {"time": "2026-11-02T08:00:00Z", "verb": "step",
                                        "result": 3, "reason": "needs a person"}


# ── the done predicate (R9) ─────────────────────────────────────────────────

#: The stored command of a test's code source: the registry reads it as an
#: opaque string, so ``{root}`` may be any name.
CMD = "neptune-memory-fetch code --branch main -- {root}"


def _reg(*roots, enabled=True, disabled="none"):
    import hashlib
    rows = []
    for root in roots:
        cmd = CMD.format(root=root)
        rows.append({"id": f"https://g.example/entity/X-{root}", "source_key": f"code:{root}",
                     "adapter": "code", "root_id": root, "enabled": enabled, "watermark": None,
                     "watermark_kind": "git-sha", "checked_at": None, "fetch": "builtin",
                     "fetch_command": cmd,
                     "fetch_command_sha256": hashlib.sha256(cmd.encode()).hexdigest(),
                     "description": f"x\nnm-reg v2 | contract=2 | disabled={disabled}"})
    return R.classify(rows)


SHAS = [f"{i:040x}" for i in range(1, 4)]


def _manifest(n=3, **over):
    units = [core.ManifestEntry(f"code:pkg:{SHAS[i]}", SHAS[i]) for i in range(n)]
    kw = dict(source_key="code:pkg", kind="git-sha", units=units)
    kw.update(over)
    return core.Manifest(**kw)


def _ev(covered=3, watermark=SHAS[2], **over):
    m = over.pop("manifest", _manifest())
    kw = dict(manifest=m, covered=frozenset(u.key for u in m.units[:covered]),
              watermark=watermark, fetched=len(m.units))
    kw.update(over)
    return ST.SourceEvidence(**kw)


def _eval(reg, ev, **kw):
    return ST.evaluate(reg, {"code:pkg": ev} if ev is not None else {}, **kw)


def test_done_when_covered_equals_enumerated_and_watermark_at_prefix():
    rep = _eval(_reg("pkg"), _ev())
    assert rep.verdict == "done" and rep.exit_code == cli.OK
    (s,) = rep.sources
    assert (s["fetched"], s["covered"], s["enumerated"]) == (3, 3, 3)


def test_hand_marked_done_without_coverage_is_incomplete():
    """A work task marked done by hand does not make a
    source done; only covered == enumerated does."""
    rep = _eval(_reg("pkg"), _ev(covered=1, watermark=SHAS[0], tasks_done=True))
    assert rep.verdict == "incomplete" and rep.exit_code == cli.NEEDS_PERSON
    assert rep.sources[0]["missing"] == [f"code:pkg:{SHAS[1]}", f"code:pkg:{SHAS[2]}"]


def test_seed_is_not_coverage():
    m = _manifest(0)
    rep = _eval(_reg("pkg"), ST.SourceEvidence(manifest=None, watermark=SHAS[0],
                                               watermark_origin="seed"))
    (s,) = rep.sources
    assert s["covered"] == 0 and rep.verdict == "incomplete" and s["state"] == "not started"
    rep = _eval(_reg("pkg"), ST.SourceEvidence(manifest=m, watermark=SHAS[0],
                                               watermark_origin="seed"))
    assert rep.verdict == "incomplete"


def test_depth_counters_do_not_gate():
    rep = _eval(_reg("pkg"), _ev(depth={"ws4_depth": 7}))
    assert rep.verdict == "done"


@pytest.mark.parametrize("counter", ST.GATING)
def test_each_gating_counter_blocks_done(counter):
    rep = _eval(_reg("pkg"), _ev(counters={counter: 1}))
    assert rep.verdict == "incomplete" and rep.sources[0]["counters"][counter] == 1


def test_unexhausted_listing_and_lagging_watermark_are_incomplete():
    assert _eval(_reg("pkg"), _ev(manifest=_manifest(exhausted=False))).verdict == "incomplete"
    assert _eval(_reg("pkg"), _ev(watermark=SHAS[1])).verdict == "incomplete"


def test_not_started_before_first_run():
    rep = _eval(_reg("pkg"), None)
    (s,) = rep.sources
    assert s["state"] == "not started" and s["fetched"] == 0 and rep.verdict == "incomplete"


def test_oc18_zero_enabled_blocked():
    reg = _reg("a", "b", enabled=False, disabled="decision")
    rep = ST.evaluate(reg, {})
    assert rep.verdict == "blocked" and rep.exit_code == cli.NEEDS_PERSON
    assert re.search(r"(?i)no source is switched on", rep.lines[0])
    assert [l for l in rep.lines if l.startswith("code:a")] and \
        [l for l in rep.lines if l.startswith("code:b")]


def test_untagged_enabled_registration_blocks_needs_migration():
    reg = R.classify([{"id": "X-1", "source_key": "code:old", "adapter": "code", "root_id": "old",
                       "enabled": True, "watermark": None, "watermark_kind": "commit-sha",
                       "fetch": None, "fetch_command": None, "fetch_command_sha256": None,
                       "description": "legacy"}])
    rep = ST.evaluate(reg, {})
    assert rep.verdict == "blocked" and rep.cause == "needs-migration"


def _legacy(key, *, enabled=True, **over):
    adapter, root = key.split(":", 1)
    row = {"id": f"https://g.example/entity/X-{root}", "source_key": key, "adapter": adapter,
           "root_id": root, "enabled": enabled, "watermark": None, "watermark_kind": "commit-sha",
           "fetch": None, "fetch_command": None, "fetch_command_sha256": None,
           "description": "legacy"}
    row.update(over)
    return row


def test_old_format_source_printed_once_as_needs_migration():
    """Each old-format registration once got "not
    started yet" (or "switched off") AND "needs migration". It gets one line,
    the migration one; a contract-2 source keeps its own line."""
    import hashlib
    cmd = CMD.format(root="pkg")
    v2 = {"id": "https://g.example/entity/X-pkg", "source_key": "code:pkg", "adapter": "code",
          "root_id": "pkg", "enabled": True, "watermark": None, "watermark_kind": "git-sha",
          "checked_at": None, "fetch": "builtin", "fetch_command": cmd,
          "fetch_command_sha256": hashlib.sha256(cmd.encode()).hexdigest(),
          "description": "x\nnm-reg v2 | contract=2 | disabled=none"}
    reg = R.classify([_legacy("code:old-repo"), _legacy("slack:C0000EXAMPLE"),
                      _legacy("code:old-off", enabled=False),
                      _legacy("code:old-broken", adapter=None), v2])
    rep = ST.evaluate(reg, {})
    assert rep.verdict == "blocked" and rep.cause == "needs-migration"
    for key in ("code:old-repo", "slack:C0000EXAMPLE", "code:old-off", "code:old-broken"):
        mine = [l for l in rep.lines if key in l]
        assert mine == [f"{key}: needs migration to the new backfill"], (key, rep.lines)
    # A broken old-format row also keeps its one malformed line, named by its
    # node id (test_bf2_registry).
    broken = [l for l in rep.lines if "X-old-broken" in l]
    assert len(broken) == 1 and "needs migration" not in broken[0], rep.lines
    assert [l for l in rep.lines if l.startswith("code:pkg")] == ["code:pkg: not started yet."]
    states = {r["source_key"]: (r["state"], r["verdict"]) for r in rep.sources}
    assert states["code:old-repo"] == ("needs migration", "blocked")
    assert states["code:old-off"] == ("needs migration", "off")
    assert states["code:pkg"] == ("not started", "incomplete")
    for line in rep.lines:
        assert owner_text_ok(line), line


def test_lines_pass_owner_text():
    for reg, ev in ((_reg("pkg"), _ev()), (_reg("pkg"), _ev(covered=1, watermark=SHAS[0])),
                    (_reg("pkg"), None), (_reg("a", enabled=False, disabled="auth"), None)):
        for line in _eval(reg, ev).lines:
            assert owner_text_ok(line), line


def test_run_budget_breach_blocks(home):
    """R36: a run older than its budget blocks every unfinished source, with
    one notify event; construer and token counters are in --json."""
    run = {"key": "initial", "started": "2026-11-02T07:00:00Z", "settled": False}
    ev = _ev(covered=1, watermark=SHAS[0], construer_calls=4, tokens=900)
    rep = _eval(_reg("pkg"), ev, run=run, now="2026-11-02T08:00:00Z", budget_s=120)
    assert rep.verdict == "blocked" and rep.sources[0]["state"] == "blocked"
    assert rep.sources[0]["construer_calls"] == 4 and rep.sources[0]["tokens"] == 900
    assert rep.over_budget
    under = _eval(_reg("pkg"), ev, run=run, now="2026-11-02T07:01:00Z", budget_s=120)
    assert under.verdict == "incomplete" and not under.over_budget


# ── the status verb ───────────────────────────────────────────────────────

class StatusDeps(ST.Deps):
    def __init__(self, reg, evidence=None, run=None, exc=None):
        self._reg, self._ev, self._run, self._exc = reg, evidence or {}, run, exc
        self.notes = []

    def read_registry(self, scope):
        if self._exc:
            raise self._exc
        return self._reg

    #: Every ``evidence`` call's options (the status verb passes keys,
    #: newest_run and progress; settle passes none).
    evidence_calls: list = []

    def evidence(self, scope, reg, **kw):
        self.evidence_calls = [*self.evidence_calls, kw]
        return self._ev

    def progress(self, scope, reg, run, *, live=None, count=frozenset()):
        # Hermetic fast reads: the given evidence as the
        # fast path would see it, never checked and never a graph read.
        out = {}
        for k, ev in self._ev.items():
            m = getattr(ev, "manifest", None)
            out[k] = ST.SourceEvidence(
                checked=False, watermark=getattr(ev, "watermark", None),
                enumerated=len(m.units) if m is not None else None,
                exhausted=bool(m.exhausted) if m is not None else None,
                read=len(getattr(ev, "covered", ()) or ()) if m is not None else None,
                skipped=dict(getattr(ev, "skipped", None) or {}))
        return out

    recorded_body = None

    def recorded(self, scope):
        # Hermetic: the settled run's status record body a test gives.
        return self.recorded_body

    def run(self, scope):
        return self._run

    def _run_tasks(self, run):
        # No run-task rows unless a test gives them. Every reader that shares
        # this one read (paused, stopped, revoked and the requeue sweep's) then
        # stays off the graph: a reader a double does not override would
        # otherwise issue a real read, which on a host without AWS
        # credentials is an expired sign-in (exit 4).
        return []

    def notify(self, scope, kind, **kw):
        self.notes.append(kind)
        return True

    signin = None

    def worker_signin(self):
        # Hermetic: never this computer's supervisor marker.
        return self.signin

    held_old: list = []

    def worker_too_old(self, run):
        # Hermetic: never this computer's supervisor.meta.
        return list(self.held_old)

    nested = None

    def nested_project(self, scope):
        # Hermetic: the other backfill project a test gives, no graph read.
        if isinstance(self.nested, Exception):
            raise self.nested
        return self.nested

    stopped_counts: dict = {}

    def revoked_counts(self, scope, reg, run, keys):
        # Hermetic: the stopped run's counts a test gives, no graph read.
        return dict(self.stopped_counts)


def _lines_after_run(out: str) -> list:
    """The text lines after the first ``Run <key> started ...`` line."""
    lines = out.strip().splitlines()
    assert lines and lines[0].startswith("Run "), lines
    return lines[1:]


def _status(deps, *extra, capsys=None):
    handlers = {"status": lambda ctx: ST.handler(ctx, deps=deps)}
    q = lambda c, p=None, **k: [{"id": SCOPE, "labels": [  # noqa: E731
        "http://aws.amazon.com/neptune/memory/vocab#Project"]}]
    return cli.main(["status", "--scope", "S-0000abcdef12", *extra],
                    environ={"NEPTUNE_GRAPH_ID": "g-x"}, handlers=handlers, query=q)


class _Expired(Exception):
    pass


@pytest.mark.parametrize("case,want", [("done", 0), ("incomplete", 3), ("blocked", 3),
                                       ("signin", 4), ("error", 1)])
def test_status_exit_codes(case, want, home, capsys):
    reg, ev, exc = _reg("pkg"), {"code:pkg": _ev()}, None
    if case == "incomplete":
        ev = {"code:pkg": _ev(covered=1, watermark=SHAS[0])}
    elif case == "blocked":
        reg = _reg("pkg", enabled=False, disabled="decision")
    elif case == "signin":
        exc = _Expired("An error occurred (ExpiredTokenException) when calling ExecuteQuery")
    elif case == "error":
        exc = RuntimeError("boom")
    assert _status(StatusDeps(reg, ev, exc=exc)) == want
    for line in capsys.readouterr().out.splitlines():
        assert owner_text_ok(line), line


def test_status_json_and_local_mirror(home, capsys):
    assert _status(StatusDeps(_reg("pkg"), {"code:pkg": _ev()}), "--json") == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["verdict"] == "done" and doc["sources"][0]["source_key"] == "code:pkg"
    assert L.read(SCOPE)["verdict"] == "done"


# ── a pair nested before the refusal is reported, never removed ──────────

_NESTED = {"relation": "inside", "scope_id": "https://g.example/scope/S-0000a1b2c3d4",
           "label": "Team", "project_key": "team", "self_project": True}


def test_status_reports_a_nested_project_with_a_plain_line(home, capsys):
    """Status on a project set up inside (or above) another one
    says so in one owner line, in text, ``--json`` and ``--diagnose``; the
    verdict and exit code are what they were, and neither stream shows the
    other scope's id (stderr names its key)."""
    from neptune_memory.backfill import registry
    want = registry.nested_line(dict(_NESTED, self_project=True), status=True)
    for extra in ((), ("--json",), ("--diagnose",)):
        d = StatusDeps(_reg("pkg"), {"code:pkg": _ev()})
        d.nested = dict(_NESTED)
        plain = StatusDeps(_reg("pkg"), {"code:pkg": _ev()})
        assert _status(plain, *extra) == 0
        before = capsys.readouterr().out
        assert _status(d, *extra) == 0
        got = capsys.readouterr()
        assert "pinned as 'team'" in got.err
        assert "S-0000c3d4e5f6" not in got.err + got.out
        if extra == ("--json",):
            doc = json.loads(got.out)
            assert doc["nested"] == {"relation": "inside", "line": want}
            assert {k: v for k, v in doc.items() if k != "nested"} == json.loads(before)
        else:
            assert got.out.splitlines() == [want] + before.splitlines()
            assert owner_text_ok(got.out)
    assert L.read(SCOPE)["verdict"] == "done"


def test_status_on_a_scope_that_is_no_project_itself_says_where_to_add(home, capsys):
    """A selected scope with no pin and no registration of its own,
    inside (or above) a backfill project: the other project still takes
    sources, so the line does not say "neither"."""
    from neptune_memory.backfill import registry
    d = StatusDeps(_reg("pkg"), {"code:pkg": _ev()})
    d.nested = dict(_NESTED, self_project=False)
    assert _status(d) == 0
    first = capsys.readouterr().out.splitlines()[0]
    assert first == registry.nested_line(d.nested, status=True) and "neither" not in first
    assert 'Add the sources to "Team" instead' in first and owner_text_ok(first)


def test_status_with_no_nesting_or_a_failed_read_is_unchanged(home, capsys):
    """No other project: no line and no ``nested`` key. A failed read never
    fails status: one stderr line, the report as without the check."""
    d = StatusDeps(_reg("pkg"), {"code:pkg": _ev()})
    assert _status(d, "--json") == 0
    assert "nested" not in json.loads(capsys.readouterr().out)
    d = StatusDeps(_reg("pkg"), {"code:pkg": _ev()})
    d.nested = RuntimeError("boom")
    assert _status(d) == 0
    got = capsys.readouterr()
    assert "nested-project check not read: RuntimeError" in got.err
    assert "inside" not in got.out and "contains" not in got.out


def test_status_deps_asks_the_registry_check(monkeypatch):
    from neptune_memory import graph
    from neptune_memory.backfill import registry
    asked = []
    # The variable-length read with its retry.
    monkeypatch.setattr(graph, "_vlp_query_read", lambda q, p: asked.append((q, p)) or [])
    assert ST.Deps().nested_project(SCOPE) is None
    assert asked == [(registry.NESTED, {"sid": SCOPE})]


def test_status_budget_breach_notifies_once(home):
    run = {"key": "initial", "started": "2000-01-01T00:00:00Z", "settled": False}
    d = StatusDeps(_reg("pkg"), {"code:pkg": _ev(covered=1, watermark=SHAS[0])}, run=run)
    assert _status(d) == 3 and d.notes == ["over-budget"]


# ── every entry point: the local file first (R40, R43) ────────────────────

def test_local_file_before_graph(home, capsys):
    from neptune_memory.backfill import verbs
    seen = []

    def query(cypher, params=None, **kw):
        seen.append(_path(home).exists())
        raise _Expired("An error occurred (ExpiredTokenException) when calling ExecuteQuery")

    code = verbs.main(["status", "--scope", "S-0000abcdef12"],
                      environ={"NEPTUNE_GRAPH_ID": "g-x"}, query=query)
    assert code == cli.PAUSED_SIGNIN and seen == [True]
    assert stat.S_IMODE(_path(home).stat().st_mode) == 0o600
    attempt = L.read(SCOPE)["last_sync_attempt"]
    assert attempt["verb"] == "status" and attempt["result"] == cli.PAUSED_SIGNIN


def test_verbs_table_lists_every_verb():
    from neptune_memory.backfill import verbs
    # register, pin, status, record-answers and step; settle, the status
    # write verb; revoke-run, pause, resume, disable, enable, link and
    # enrich. exec is dispatched by verbs.main itself (it takes no --scope).
    assert set(verbs.HANDLERS) == {"register", "pin", "status", "record-answers", "step",
                                   "settle", "revoke-run", "pause", "resume", "disable",
                                   "enable", "link", "enrich"}
    assert set(verbs.HANDLERS) <= set(cli.VERBS)


def test_symlinked_status_dir_is_refused(home):
    """The status directory may not be a symlink."""
    root = home / ".local/share/neptune-memory"
    root.mkdir(parents=True)
    elsewhere = home / "elsewhere"
    elsewhere.mkdir()
    (root / "backfill-status").symlink_to(elsewhere)
    with pytest.raises(OSError):
        L.write(SCOPE, {"verdict": "done"})
    assert list(elsewhere.iterdir()) == []


def test_injected_verb_also_records_attempt(home):
    """The local-file gate uses the dispatched table."""
    from neptune_memory.backfill import verbs
    q = lambda c, p=None, **k: [{"id": SCOPE, "labels": [  # noqa: E731
        "http://aws.amazon.com/neptune/memory/vocab#Project"]}]
    code = verbs.main(["exec", "--scope", "S-0000abcdef12"], environ={"NEPTUNE_GRAPH_ID": "g-x"},
                      handlers={"exec": lambda ctx: cli.OK}, query=q)
    assert code == cli.OK and L.read(SCOPE)["last_sync_attempt"]["verb"] == "exec"


def test_budget_age_with_naive_now_does_not_crash():
    """A 'now' without an offset is read as UTC."""
    run = {"key": "initial", "started": "2026-11-02T07:00:00Z", "settled": False}
    rep = _eval(_reg("pkg"), _ev(covered=1, watermark=SHAS[0]), run=run,
                now="2026-11-02T08:00:00", budget_s=120)
    assert rep.over_budget


def test_finished_run_past_budget_is_not_over_budget():
    """An old run whose sources are all done reports
    done and raises no over-budget notice."""
    run = {"key": "initial", "started": "2026-11-01T07:00:00Z", "settled": False}
    rep = _eval(_reg("pkg"), _ev(), run=run, now="2026-11-02T08:00:00Z", budget_s=120)
    assert rep.verdict == "done" and not rep.over_budget


def test_local_write_is_atomic(home, monkeypatch):
    """A write that dies part way leaves the old file."""
    import os as _os
    L.write(SCOPE, {"verdict": "done"})
    real = _os.write

    def boom(fd, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(_os, "write", boom)
    with pytest.raises(OSError):
        L.write(SCOPE, {"verdict": "incomplete"})
    monkeypatch.setattr(_os, "write", real)
    assert L.read(SCOPE)["verdict"] == "done"
    assert [p.name for p in _path(home).parent.iterdir()] == [_path(home).name]


def test_real_run_dep_reads_reported(monkeypatch):
    """``Deps.run`` passes the status record's
    ``reported=`` key to the runs read, so a settled run is not budgeted
    (before, ``settled`` was always false and a settled run with a blocked
    source read as over budget after 7 days)."""
    from neptune_memory import graph as G
    from neptune_memory.backfill import runs as RU
    from neptune_memory.backfill import write_shapes as WS
    run = "https://g.example/scope/S-0000aaaaaaaa"

    def read(cypher, params):
        if cypher == RU.RUNS:
            return [{"id": run, "label": "run:Backfill pkg:initial",
                     "created": "2026-10-01T07:00:00Z"}]
        if cypher == RU.TASKS:
            return [{"id": run, "tasks": 2, "terminal": 2}]
        assert "rid" in params, cypher[:80]
        return [{"id": params["rid"],
                 "description": f"Done.\nnm-status v1 | run={run} | reported=initial"}]

    monkeypatch.setattr(WS, "graph_read", read)
    monkeypatch.setattr(G, "_resolve_id", lambda x: x if "://" in x else "https://g.example/" + x)
    got = ST.Deps().run("https://g.example/scope/S-0000abcdef12")
    # The run scope's id rides along, for the paused read, and whether the
    # run was stopped by hand, for the revoked read.
    assert got == {"key": "initial", "started": "2026-10-01T07:00:00Z", "settled": True,
                   "id": run, "revoked": False}


# ── a run in progress is not a repair ────────────────────────────────────

def test_in_progress_run_is_not_a_repair():
    """30 s after step, status once read ``0 of 849 items read; some need a
    repair.`` with every counter 0 except ``uncovered``. Units still to read are progress, not
    a repair: the line says how far the run is and the state is ``reading``."""
    ev = _ev(covered=1, watermark=SHAS[0], counters={"uncovered": 2})
    rep = _eval(_reg("pkg"), ev)
    (s,) = rep.sources
    assert rep.verdict == "incomplete" and rep.exit_code == cli.NEEDS_PERSON
    assert s["state"] == "reading"
    assert rep.lines == ["code:pkg: 1 of 3 items read."]


@pytest.mark.parametrize("counter", [c for c in ST.GATING if c != "uncovered"])
def test_other_gating_counter_is_a_repair(counter):
    ev = _ev(covered=1, watermark=SHAS[0], counters={"uncovered": 2, counter: 1})
    rep = _eval(_reg("pkg"), ev)
    (s,) = rep.sources
    assert rep.verdict == "incomplete"
    assert s["state"] == "needs repair"
    assert rep.lines == ["code:pkg: 1 of 3 items read; some need a repair."]
    for line in rep.lines:
        assert owner_text_ok(line)


def test_json_missing_list_is_bounded():
    """``status --json`` once printed all 849 missing keys on one line. The
    list is cut to the first ``MISSING_SHOWN`` keys, with the full count."""
    n = ST.MISSING_SHOWN + 30
    shas = [f"{i:040x}" for i in range(1, n + 1)]
    m = core.Manifest(source_key="code:pkg", kind="git-sha",
                      units=[core.ManifestEntry(f"code:pkg:{s}", s) for s in shas])
    ev = ST.SourceEvidence(manifest=m, covered=frozenset(), watermark=None, fetched=0,
                           counters={"uncovered": n})
    rep = _eval(_reg("pkg"), ev)
    (s,) = rep.sources
    assert s["missing"] == [f"code:pkg:{x}" for x in shas[:ST.MISSING_SHOWN]]
    assert s["missing_count"] == n and s["enumerated"] == n
    assert rep.lines == [f"code:pkg: 0 of {n} items read."]


# ── a blocked task is "paused", not "still reading" ─────────────────────

PAUSED_WHY = "the task stopped at the time limit after making progress"
#: The command line under a paused source.
PAUSE_CMDS = ("  Retry it: ~/.local/bin/neptune-memory-backfill status --project <project_key> "
              "--retry code:pkg; or disable it: ~/.local/bin/neptune-memory-backfill disable "
              "--project <project_key> --source code:pkg --reason \"<why>\"")


def test_blocked_task_reads_paused_with_its_task_and_next_step():
    """0 of 251 read, the only work task blocked. The line
    is "<key>: paused, <reason>."; --json names the task and the
    retry; a done source is never shown as paused."""
    tid = "https://g.example/task/T-0000abcdef12"
    ev = _ev(covered=0, watermark=None)
    rep = _eval(_reg("pkg"), ev, paused={"code:pkg": (tid, PAUSED_WHY)})
    row = rep.sources[0]
    assert rep.verdict == "blocked" and rep.exit_code == 3
    assert (row["state"], row["verdict"], row["blocked_task"]) == ("blocked", "blocked", tid)
    assert row["next"] == "status --retry code:pkg"
    assert rep.lines == [f"code:pkg: paused, {PAUSED_WHY}."]
    assert all(owner_text_ok(x) for x in rep.lines)
    done = _eval(_reg("pkg"), _ev(), paused={"code:pkg": (tid, PAUSED_WHY)})
    assert done.verdict == "done" and "blocked_task" not in done.sources[0]
    # A reason that would not pass owner_text_ok is replaced, never shown.
    odd = _eval(_reg("pkg"), ev, paused={"code:pkg": (tid, "see T-0000abcd")})
    assert odd.lines == ["code:pkg: paused, it needs a person."]


class _PausedDeps(StatusDeps):
    def paused(self, run):
        assert run == {"key": "initial", "id": "https://g.example/scope/S-run"}
        return {"code:pkg": ("https://g.example/task/T-0000abcdef12", PAUSED_WHY)}

    # The other run-task readers would issue a real graph read; on a host
    # without AWS credentials that is an expired sign-in (exit 4).
    def stopped(self, run):
        return {}

    def revoked(self, run):
        return {}


def test_status_verb_says_paused_and_names_the_task_on_stderr(home, capsys):
    deps = _PausedDeps(_reg("pkg"), {"code:pkg": _ev(covered=0, watermark=None)},
                       run={"key": "initial", "id": "https://g.example/scope/S-run"})
    assert _status(deps) == 3
    cap = capsys.readouterr()
    assert _lines_after_run(cap.out) == [f"code:pkg: paused, {PAUSED_WHY}.", PAUSE_CMDS]
    assert "blocked task https://g.example/task/T-0000abcdef12" in cap.err
    assert "next: status --retry code:pkg" in cap.err


def test_default_paused_reads_the_runs_tasks_once(monkeypatch):
    from neptune_memory.backfill import settle as SE
    from neptune_memory.backfill import write_shapes as WS
    seen = []

    def read(cypher, params):
        seen.append((cypher, params))
        return [{"id": "t1", "title": "backfill-v2 work: code:pkg",
                 "status": "http://aws.amazon.com/neptune/memory/vocab#status-blocked",
                 "outcome": f"[timeout-progress 1/3] {PAUSED_WHY}"}]
    monkeypatch.setattr(WS, "graph_read", read)
    assert ST.Deps().paused({"key": "initial", "id": "R"}) == {"code:pkg": ("t1", PAUSED_WHY)}
    assert seen == [(SE.RUN_TASKS, {"run": "R"})]
    assert ST.Deps().paused({"key": "initial"}) == {} and len(seen) == 1


def test_a_failed_paused_read_keeps_status_but_not_a_sign_in_error(monkeypatch, capsys):
    """The one extra read failing leaves the paused
    lines out (status still reports); an expired sign-in still propagates, so
    the CLI's exit 4 is not lost."""
    from neptune_memory.backfill import write_shapes as WS
    monkeypatch.setattr(WS, "graph_read", lambda c, p: (_ for _ in ()).throw(
        RuntimeError("throttled")))
    assert ST.Deps().paused({"key": "initial", "id": "R"}) == {}
    assert "run tasks not read: RuntimeError" in capsys.readouterr().err
    monkeypatch.setattr(WS, "graph_read", lambda c, p: (_ for _ in ()).throw(_Expired(
        "An error occurred (ExpiredTokenException) when calling ExecuteQuery")))
    with pytest.raises(_Expired):
        ST.Deps().paused({"key": "initial", "id": "R"})


# ── a run stopped by hand reads "stopped", not reading or paused ─────────

STOP = {"why": "start again with a 14-day bound", "by": "jdoe", "at": "2026-11-03T18:00:00Z"}


def test_a_revoked_source_reads_stopped_by_hand():
    rep = _eval(_reg("pkg"), None, revoked={"code:pkg": STOP})
    (row,) = rep.sources
    assert (row["state"], row["verdict"]) == ("revoked", "incomplete")
    assert row["revoked"] == STOP and rep.verdict == "incomplete" and rep.exit_code == 3
    assert rep.lines == [ST.REVOKED_LINE.format(key="code:pkg")]
    assert owner_text_ok(rep.lines[0]) and "paused" not in rep.lines[0]
    # A source the stopped run had already finished stays done.
    assert _eval(_reg("pkg"), _ev(), revoked={"code:pkg": STOP}).verdict == "done"


class _RevokedDeps(StatusDeps):
    def revoked(self, run):
        assert run["revoked"] is True
        return {"code:pkg": dict(STOP)}

    # As in _PausedDeps: no real graph read from the other readers.
    def paused(self, run):
        return {}

    def stopped(self, run):
        return {}


def test_status_verb_says_stopped_and_json_names_who(home, capsys):
    run = {"key": "initial", "id": "https://g.example/scope/S-run", "revoked": True,
           "settled": True, "started": "2026-11-03T08:26:00Z"}
    assert _status(_RevokedDeps(_reg("pkg"), {}, run=run)) == 3
    cap = capsys.readouterr()
    assert _lines_after_run(cap.out) == [ST.REVOKED_LINE.format(key="code:pkg")]
    assert "run initial revoked by jdoe at 2026-11-03T18:00:00Z; next: step" in cap.err
    assert _status(_RevokedDeps(_reg("pkg"), {}, run=run), "--json") == 3
    doc = json.loads(capsys.readouterr().out)
    assert doc["sources"][0]["state"] == "revoked" and doc["sources"][0]["revoked"] == STOP


def test_default_revoked_reads_tasks_only_for_a_revoked_run(monkeypatch):
    from neptune_memory.backfill import settle as SE
    from neptune_memory.backfill import write_shapes as WS
    seen = []
    out = SE.revoked_outcome(STOP["why"], STOP["by"], STOP["at"])

    def read(cypher, params):
        seen.append((cypher, params))
        return [{"id": "t1", "title": "backfill-v2 work: code:pkg",
                 "status": "http://aws.amazon.com/neptune/memory/vocab#status-superseded",
                 "outcome": out},
                {"id": "t2", "title": "backfill-v2 gate: code:pkg",
                 "status": "http://aws.amazon.com/neptune/memory/vocab#status-superseded",
                 "outcome": out}]
    monkeypatch.setattr(WS, "graph_read", read)
    assert ST.Deps().revoked({"key": "initial", "id": "R", "revoked": True}) == \
        {"code:pkg": STOP}
    assert seen == [(SE.RUN_TASKS, {"run": "R"})]
    assert ST.Deps().revoked({"key": "initial", "id": "R", "revoked": False}) == {}
    assert ST.Deps().revoked(None) == {} and len(seen) == 1


def test_default_evidence_skips_the_lists_of_revoked_runs(monkeypatch):
    from neptune_memory.backfill import coverage, runs
    monkeypatch.setattr(runs, "revoked_ids", lambda scope: frozenset({"R2"}))
    got = {}

    def read_evidence(scope, reg, **kw):
        got.update(kw)
        return {}
    monkeypatch.setattr(coverage, "read_evidence", read_evidence)
    assert ST.Deps().evidence(SCOPE, _reg("pkg")) == {}
    assert got == {"skip_runs": frozenset({"R2"})}


def test_revoked_ids_are_the_runs_with_revoked_tasks():
    from neptune_memory.backfill import runs as RU

    def read(cypher, params):
        if cypher == RU.RUNS:
            return [{"id": "R2", "label": "run:p:inc-2026-11-03-1", "created": "2026-11-03"},
                    {"id": "R1", "label": "run:p:initial", "created": "2026-11-02"}]
        assert params["superseded"].endswith("status-superseded")
        return [{"id": "R2", "tasks": 2, "terminal": 0, "revoked": 0},
                {"id": "R1", "tasks": 2, "terminal": 2, "revoked": 2}]
    assert RU.revoked_ids(SCOPE, read_fn=read) == frozenset({"R1"})


def test_status_reads_a_revoked_runs_tasks_once(monkeypatch):
    """Paused() and revoked() both need the run's
    tasks; one status call reads them once."""
    from neptune_memory.backfill import settle as SE
    from neptune_memory.backfill import write_shapes as WS
    seen = []
    out = SE.revoked_outcome(STOP["why"], STOP["by"], STOP["at"])

    def read(cypher, params):
        seen.append((cypher, params))
        return [{"id": "t1", "title": "backfill-v2 gate: code:pkg",
                 "status": "http://aws.amazon.com/neptune/memory/vocab#status-superseded",
                 "outcome": out}]
    monkeypatch.setattr(WS, "graph_read", read)
    d, run = ST.Deps(), {"key": "initial", "id": "R", "revoked": True}
    assert d.paused(run) == {} and d.revoked(run) == {"code:pkg": STOP}
    assert seen == [(SE.RUN_TASKS, {"run": "R"})]


# ── a failed step is named, not the gate waiting on it ──────────────────
#
# A work task ended FAILED "worker_crashed" (the supervisor's reaper) and its
# gate BLOCKED "Dependency failed: <work iri>". status once said "paused, it needs a person." and named the gate, so the
# operator looked for a person-needed block that did not exist.

_VOCAB_STATUS = "http://aws.amazon.com/neptune/memory/vocab#status-"
WORK_T = "https://g.example/task/T-0000aaaa0001"
GATE_T = "https://g.example/task/T-0000aaaa0002"


def _failed_rows():
    return [{"id": GATE_T, "title": "backfill-v2 gate: code:pkg", "status": _VOCAB_STATUS + "blocked",
             "outcome": f"Dependency failed: {WORK_T}"},
            {"id": WORK_T, "title": "backfill-v2 work: code:pkg", "status": _VOCAB_STATUS + "failed",
             "outcome": "worker_crashed"}]


#: The line under a source whose work task stopped: its coverage is not
#: checked, the task gives the verdict.
NOT_CHECKED_PAUSED = ST.not_checked_line({"code:pkg": "paused"}, "<project_key>")


class _FailedStepDeps(StatusDeps):
    """The real paused/stopped readers over a failed work task and its gate."""

    def _run_tasks(self, run):
        return _failed_rows()


def test_status_names_the_failed_work_task_its_outcome_and_the_retry(home, capsys):
    deps = _FailedStepDeps(_reg("pkg"), {"code:pkg": _ev(covered=1, watermark=None)},
                      run={"key": "initial", "id": "https://g.example/scope/S-run"})
    assert _status(deps) == 3
    cap = capsys.readouterr()
    # One wording per cause: a crashed step reads as the requeue
    # sweep's verdict will, whether or not the sweep has looked yet.
    assert _lines_after_run(cap.out) == [
        "code:pkg: paused, the backfill step stopped before it finished; it stopped before it "
        "finished and read nothing new, so it is not started again on its own; retry it.",
        PAUSE_CMDS, NOT_CHECKED_PAUSED]
    assert owner_text_ok("the backfill step stopped before it finished.")
    err = [l for l in cap.err.splitlines() if l.startswith("[bf2-status] code:pkg:")]
    assert err == [f'[bf2-status] code:pkg: failed task {WORK_T} (outcome "worker_crashed"); '
                   f"next: status --retry code:pkg"]
    # Every step of the run is listed first with its own state ("each task
    # with status and outcome"); no other line names
    # the gate (the stopped step is the work task).
    listed = [l for l in cap.err.splitlines() if l.startswith("[bf2-status] task ")]
    assert [l.split()[2:5] for l in listed] == [[GATE_T, "gate", "code:pkg:"],
                                                [WORK_T, "work", "code:pkg:"]]
    assert GATE_T not in "\n".join(l for l in cap.err.splitlines() if l not in listed)


def test_status_json_carries_the_stopped_tasks_state_and_outcome(home, capsys):
    deps = _FailedStepDeps(_reg("pkg"), {"code:pkg": _ev(covered=1, watermark=None)},
                      run={"key": "initial", "id": "https://g.example/scope/S-run"})
    assert _status(deps, "--json") == 3
    (row,) = json.loads(capsys.readouterr().out)["sources"]
    assert (row["blocked_task"], row["blocked_status"], row["blocked_outcome"], row["next"]) \
        == (WORK_T, "failed", "worker_crashed", "status --retry code:pkg")


def test_a_blocked_work_task_still_wins_and_reads_as_before(home, capsys):
    """The classed reason of a blocked task is unchanged; its state reads
    blocked."""
    rows = [{"id": WORK_T, "title": "backfill-v2 work: code:pkg", "status": _VOCAB_STATUS + "blocked",
             "outcome": "[auth] this computer's sign-in to the memory service has expired"},
            {"id": GATE_T, "title": "backfill-v2 gate: code:pkg", "status": _VOCAB_STATUS + "backlog",
             "outcome": ""}]
    deps = _FailedStepDeps(_reg("pkg"), {"code:pkg": _ev(covered=1, watermark=None)},
                      run={"key": "initial", "id": "https://g.example/scope/S-run"})
    deps._run_tasks = lambda run: rows
    assert _status(deps) == 3
    cap = capsys.readouterr()
    assert _lines_after_run(cap.out) == [
        "code:pkg: paused, this computer's sign-in to the memory service has expired; it is "
        "not started again on its own: sign in again, then retry.", PAUSE_CMDS,
        NOT_CHECKED_PAUSED]
    assert f"code:pkg: blocked task {WORK_T} (outcome " in cap.err


def test_a_failed_step_with_its_own_verdict_keeps_that_reason():
    from neptune_memory.backfill import settle as SE
    rows = [{"id": WORK_T, "title": "backfill-v2 work: code:pkg", "status": _VOCAB_STATUS + "failed",
             "outcome": "[config] the backfill step has no run session, so nothing was read"}]
    assert SE.paused_tasks(rows) == {"code:pkg": (
        WORK_T, "the backfill step has no run session, so nothing was read")}


# ── the time estimate ──────────────────────────────────────────
# The total backfill estimate is shown before starting, so the owner knows
# how long the backfill takes. Units come from the source's list of items
# (the manifest the work task writes before its first item); the rate is the
# family's learned rate on this computer, else its measured seed (code 24.7
# s/unit, measured on a real run).

NOT_COUNTED = "making the list of items, the final check and any stops are not counted."
#: A requirement number (R36) is design vocabulary, not owner words.
_REQ_NO = re.compile(r"\bR\d{1,3}\b")


def _est_ev(n, covered=0, root="pkg", watermark=None):
    shas = [f"{i:040x}" for i in range(1, n + 1)]
    units = [core.ManifestEntry(f"code:{root}:{s}", s) for s in shas]
    m = core.Manifest(source_key=f"code:{root}", kind="git-sha", units=units)
    return ST.SourceEvidence(manifest=m, covered=frozenset(u.key for u in units[:covered]),
                             watermark=watermark, fetched=covered)


class _EstDeps(StatusDeps):
    def __init__(self, *a, workers=4, **kw):
        super().__init__(*a, **kw)
        self._workers = workers

    def workers(self):
        return self._workers


def test_estimate_line_has_the_measured_shape():
    est = ST.estimate([("code:NeptuneMemory", 251, 0)], learned={}, workers=4)
    (row,) = est["sources"]
    assert row["line"] == ("code:NeptuneMemory: 251 items, ~1h43m of reading if nothing stops "
                           "it, at 24.7 s per item (code, measured)")
    assert (row["units"], row["left"], row["s_per_unit"], row["rate"], row["family"]) == \
        (251, 251, 24.7, "measured", "code")
    assert row["seconds"] == pytest.approx(251 * 24.7)
    assert owner_text_ok(row["line"])
    assert est["total"]["mode"] == "one source"
    assert est["total"]["line"] == ("Total: 251 items, ~1h43m of reading if nothing stops it; "
                                    "one worker reads a source, one item at a time; " + NOT_COUNTED)


def test_estimate_total_is_the_longest_source_when_sources_run_side_by_side():
    est = ST.estimate([("code:a", 251, 0), ("code:b", 3062, 0)], learned={}, workers=4)
    t = est["total"]
    assert t["mode"] == "side by side" and t["workers"] == 4
    assert t["seconds"] == pytest.approx(3062 * 24.7)
    assert t["serial_seconds"] == pytest.approx((251 + 3062) * 24.7)
    # 3062 x 24.7 s = 1260.5 min, rounded to the nearest minute.
    assert t["line"] == ("Total: 3313 items in 2 sources, ~21h01m of reading if nothing stops "
                         "it, with the sources read side by side (up to 4 at once), ~22h44m one "
                         "after another; one worker reads a source, one item at a time; "
                         + NOT_COUNTED)
    assert all(owner_text_ok(l) for l in est["lines"])


def test_estimate_total_is_the_sum_with_one_worker():
    est = ST.estimate([("code:a", 100, 0), ("code:b", 100, 0)], learned={}, workers=1)
    t = est["total"]
    assert t["mode"] == "one after another"
    assert t["seconds"] == pytest.approx(200 * 24.7) == pytest.approx(t["serial_seconds"])
    assert "one after another" in t["line"] and "side by side" not in t["line"]


def test_estimate_with_more_sources_than_workers_packs_them_in_turns():
    # 3 sources, 2 workers: the longest source alone, the other two share a
    # worker (100 + 100 > 150), so the wall clock is 200 units' worth.
    est = ST.estimate([("code:a", 150, 0), ("code:b", 100, 0), ("code:c", 100, 0)],
                      learned={}, workers=2)
    t = est["total"]
    assert t["mode"] == "in turns"
    assert t["seconds"] == pytest.approx(200 * 24.7)
    assert "with 2 sources read at a time" in t["line"] and owner_text_ok(t["line"])


@pytest.mark.parametrize("n,words", [
    # The requeue sweep starts a stopped step again on its own, so the
    # words "a person must start it again" are not used.
    (3500, "more than a day: one reading step stops after 24 hours and starts again on its "
           "own from where it stopped, for up to 7 days"),
    (25000, "more than 7 days, the longest a run may last, so this run will be stopped before "
            "it finishes"),
])
def test_estimate_over_a_day_says_so_and_names_the_7_day_budget(n, words):
    est = ST.estimate([("code:big", n, 0)], learned={}, workers=4)
    (row,) = est["sources"]
    assert row["over_one_day"] is True and row["line"].endswith("; " + words)
    assert est["total"]["over_one_day"] is True
    assert owner_text_ok(row["line"])
    small = ST.estimate([("code:small", 100, 0)], learned={}, workers=4)
    assert small["sources"][0]["over_one_day"] is False
    assert "24 hours" not in small["sources"][0]["line"]


@pytest.mark.parametrize("workers,rows,mode", [
    (1, [("code:a", 2000, 0), ("code:b", 2000, 0)], "one after another"),
    (2, [("code:a", 2000, 0), ("code:b", 2000, 0), ("code:c", 2000, 0)], "in turns"),
])
def test_a_total_over_a_day_says_so_although_no_source_is(workers, rows, mode):
    """2000 units at 24.7 s is ~13.7 h each: no source is over 24 h, but
    read one after another (or two at a time for three) the total is."""
    est = ST.estimate(rows, learned={}, workers=workers)
    assert not any(s["over_one_day"] for s in est["sources"])
    t = est["total"]
    assert t["mode"] == mode and t["seconds"] > ST.ONE_DAY_S
    assert t["over_one_day"] is True
    assert t["line"].endswith("; more than a day: one reading step stops after 24 hours "
                              "and starts again on its own from where it stopped, for up to "
                              "7 days; " + NOT_COUNTED)
    assert owner_text_ok(t["line"])


def test_a_total_under_a_day_has_no_day_caveat():
    t = ST.estimate([("code:a", 100, 0), ("code:b", 100, 0)], learned={}, workers=1)["total"]
    assert t["over_one_day"] is False and "24 hours" not in t["line"]


def test_an_unmeasured_family_uses_the_code_rate_and_says_so():
    est = ST.estimate([("slack:C0123", 100, 0)], learned={}, workers=4)
    (row,) = est["sources"]
    assert (row["family"], row["rate"], row["s_per_unit"]) == ("slack", "unmeasured", 24.7)
    assert row["line"].endswith("(slack, unmeasured, using the code rate)")


def test_a_learned_rate_replaces_the_seed_and_is_named():
    learned = {"code": {"s_per_unit": 18.0, "units": 288, "seconds": 5184.0, "samples": 2}}
    est = ST.estimate([("code:pkg", 100, 40)], learned=learned, workers=4)
    (row,) = est["sources"]
    assert (row["rate"], row["s_per_unit"], row["left"]) == ("learned", 18.0, 60)
    assert row["line"] == ("code:pkg: 60 of 100 items left, ~18m of reading if nothing stops "
                           "it, at 18.0 s per item (code, learned from 288 items on this "
                           "computer)")
    # The code rate a family without one borrows is the learned one too.
    (slack,) = ST.estimate([("slack:C1", 10, 0)], learned=learned, workers=4)["sources"]
    assert slack["s_per_unit"] == 18.0 and slack["rate"] == "unmeasured"


def test_status_shows_the_time_left_of_a_reading_source_and_the_total(home, capsys):
    d = _EstDeps(_reg("pkg"), {"code:pkg": _est_ev(251, covered=11)})
    assert _status(d) == 3
    out = capsys.readouterr().out.strip().splitlines()
    assert out == ["code:pkg: 11 of 251 items read; 240 left, ~1h39m of reading if nothing stops "
                   "it, at 24.7 s per item (code, measured).",
                   "Total: 240 items left, ~1h39m of reading if nothing stops it; one worker "
                   "reads a source, one item at a time; " + NOT_COUNTED]
    assert all(owner_text_ok(l) for l in out)


def _iso_ago(s):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - s))


def _live_deps(done_ago, *, at="code:pkg:" + "0" * 39 + "c"):
    """A reading source whose work task beats now: its last item
    finished ``done_ago`` seconds ago; the run started 30 minutes ago."""
    run = {"key": "initial", "id": "https://g.example/scope/S-run", "started": _iso_ago(1800)}
    d = _EstDeps(_reg("pkg"), {"code:pkg": _est_ev(251, covered=11)}, run=run)
    hb = f"[running] host=h v=1 11/251 t0={_iso_ago(1700)} done={_iso_ago(done_ago)} at={at}"
    d._run_tasks = lambda r: [{"id": WORK_T, "title": "backfill-v2 work: code:pkg",
                               "status": _VOCAB_STATUS + "active", "outcome": hb,
                               "modified": _iso_ago(20)}]
    return d


def test_status_names_when_the_last_item_finished_and_a_stalled_source(home, capsys):
    """One line per source, its last item's age, and "stalled" past
    3 times the expected time of one batch (at least 120 s); the clock rate
    (items over the run's time) beside the learned one."""
    assert _status(_live_deps(240)) == 3
    (line,) = [l for l in _lines_after_run(capsys.readouterr().out) if l.startswith("code:pkg")]
    assert "; last item finished ~4m ago" in line and "stalled" not in line, line
    assert re.search(r"; so far 16[34]\.\d s per item by the clock", line) and owner_text_ok(line)
    assert _status(_live_deps(4 * 3600)) == 3
    (line,) = [l for l in _lines_after_run(capsys.readouterr().out) if l.startswith("code:pkg")]
    assert "; stalled: no item finished for ~4h00m, now reading code:pkg:" in line, line
    assert _status(_live_deps(4 * 3600), "--json") == 3
    live = json.loads(capsys.readouterr().out)["sources"][0]["live"]
    assert live["stalled"] is True and live["current"].startswith("code:pkg:")
    assert live["limit_s"] == pytest.approx(3 * 24.7 * 12)


def test_diagnose_names_a_live_but_stalled_source_and_its_last_log_line(home, capsys):
    d = _live_deps(4 * 3600, at="code:pkg:abc")
    d.item_log = lambda task, key: "[bf2-construe] call units=1 n=2 at=x items=code:pkg:abc"
    assert _status(d, "--diagnose") == 3
    got = _lines_after_run(capsys.readouterr().out)
    assert got[0] == ("code:pkg is still running, but no item has finished for ~4h00m; it is "
                      "reading code:pkg:abc. Its last log line for that item: [bf2-construe] "
                      "call units=1 n=2 at=x items=code:pkg:abc"), got
    assert all(owner_text_ok(x) for x in got)


# ── the stall limit counts the parts ──────────────────────────────────────

_NOW_PARTS = "2026-11-16T10:43:51Z"


def _hb_split(gap_s, *, parts=None, done=False):
    """Heartbeat fields of a live attempt whose last item finished (``done``)
    or which started (else) ``gap_s`` seconds before :data:`_NOW_PARTS`."""
    from datetime import datetime, timedelta, timezone
    now = datetime.fromisoformat(_NOW_PARTS.replace("Z", "+00:00"))
    t = (now - timedelta(seconds=gap_s)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    hb = {"task": WORK_T, "t0": t, "at": "code:pkg:" + "0" * 39 + "c"}
    if done:
        hb["done"] = t
    if parts is not None:
        hb["parts"] = parts
    return hb


def test_a_split_item_reading_its_parts_is_not_stalled():
    """2 items in 11 parts (one document in 10), no item finished 13 minutes into the batch, no learned rate. The
    item limit (3 x 24.7 s x 2 items = 148 s) read "stalled"; the batch's 11
    parts at the item rate per part give 3 x 24.7 x 11 = 815 s."""
    row = {"source_key": "code:pkg", "enumerated": 2, "covered": 0}
    lv = ST.stall(row, _hb_split(780, parts="11"), {}, now=_NOW_PARTS)
    assert lv["gap_s"] == pytest.approx(780, abs=1)
    assert lv["limit_s"] == pytest.approx(3 * 24.7 * 11)
    assert lv["stalled"] is False and lv["finished"] is False
    assert ST.live_words(lv) == "no item finished yet; this attempt started ~13m ago"
    # A rate per part learned on this computer is used.
    learned = {"code": {"s_per_unit": 30.0, "units": 100, "s_per_part": 71.0, "parts": 22}}
    lv = ST.stall(row, _hb_split(2000, parts="11"), learned, now=_NOW_PARTS)
    assert lv["limit_s"] == pytest.approx(3 * 71.0 * 11) and lv["stalled"] is False


def test_a_split_item_where_nothing_moves_is_still_stalled():
    """Past the parts limit with no item finished, the same
    source reads "stalled", with the item in hand; an extrapolated count
    (``~``) is used the same way."""
    row = {"source_key": "code:pkg", "enumerated": 2, "covered": 0}
    for parts in ("11", "~11"):
        lv = ST.stall(row, _hb_split(900, parts=parts), {}, now=_NOW_PARTS)
        assert lv["stalled"] is True, parts
        assert lv["limit_s"] == pytest.approx(3 * 24.7 * 11)
        assert ST.live_words(lv) == ("stalled: no item finished for ~15m, now reading "
                                     "code:pkg:" + "0" * 39 + "c")
    # After an item finished the gap counts from it.
    lv = ST.stall(row, _hb_split(900, parts="10", done=True), {}, now=_NOW_PARTS)
    assert lv["stalled"] is True and lv["finished"] is True
    assert lv["limit_s"] == pytest.approx(3 * 24.7 * 10)


def test_more_items_than_a_batch_take_their_share_of_the_parts():
    """100 items left in about 129 parts: one batch (12 items) is its share,
    ceil(129 x 12 / 100) = 16 parts, 3 x 24.7 x 16 = 1186 s, above the item
    limit 3 x 24.7 x 12 = 889 s."""
    row = {"source_key": "code:pkg", "enumerated": 120, "covered": 20}
    lv = ST.stall(row, _hb_split(1000, parts="~129"), {}, now=_NOW_PARTS)
    assert lv["limit_s"] == pytest.approx(3 * 24.7 * 16) and lv["stalled"] is False
    lv = ST.stall(row, _hb_split(1200, parts="~129"), {}, now=_NOW_PARTS)
    assert lv["stalled"] is True


@pytest.mark.parametrize("parts", [None, "240", "0", "bad", "~"])
def test_one_part_items_and_no_parts_keep_the_item_limit(parts):
    """No ``parts=``, one part per item, 0 parts or an unreadable field: the
    limit is the item limit it was (3 x 24.7 x 12 = 889 s), so a source of one-part items is flagged as soon as before."""
    row = {"source_key": "code:pkg", "enumerated": 251, "covered": 11}
    lv = ST.stall(row, _hb_split(900, parts=parts, done=True), {}, now=_NOW_PARTS)
    assert lv["limit_s"] == pytest.approx(3 * 24.7 * 12) and lv["stalled"] is True
    # A short source keeps the 120 s floor.
    short = {"source_key": "code:pkg", "enumerated": 1, "covered": 0}
    lv = ST.stall(short, _hb_split(121, parts=None if parts is None else "1"), {},
                  now=_NOW_PARTS)
    assert lv["limit_s"] == ST.STALL_MIN_S and lv["stalled"] is True


def test_a_part_rate_below_the_item_rate_never_lowers_the_limit():
    """A learned rate per part below the rate per item (many
    short parts) leaves the item limit, 3 x 30 x 12 = 1080 s, not the parts
    term 3 x 5 x ceil(260 x 12 / 240) = 195 s."""
    learned = {"code": {"s_per_unit": 30.0, "units": 100, "s_per_part": 5.0, "parts": 300}}
    row = {"source_key": "code:pkg", "enumerated": 251, "covered": 11}
    lv = ST.stall(row, _hb_split(900, parts="~260", done=True), learned, now=_NOW_PARTS)
    assert lv["limit_s"] == pytest.approx(3 * 30.0 * 12) and lv["stalled"] is False


def test_one_part_items_with_a_learned_part_rate_keep_the_item_limit():
    """One part per item and a learned rate per part above the
    rate per item (the two come from different samples): the item limit,
    3 x 10 x 12 = 360 s, not 3 x 30 x 12."""
    learned = {"code": {"s_per_unit": 10.0, "units": 100, "s_per_part": 30.0, "parts": 40}}
    row = {"source_key": "code:pkg", "enumerated": 12, "covered": 0}
    lv = ST.stall(row, _hb_split(400, parts="12"), learned, now=_NOW_PARTS)
    assert lv["limit_s"] == pytest.approx(3 * 10.0 * 12) and lv["stalled"] is True
    lv = ST.stall(row, _hb_split(400, parts="13"), learned, now=_NOW_PARTS)
    assert lv["limit_s"] == pytest.approx(3 * 30.0 * 13) and lv["stalled"] is False


def test_the_batch_share_starts_past_one_batch_of_items():
    """12 items left use all their parts; 13 use their share,
    ceil(26 x 12 / 13) = 24."""
    lv = ST.stall({"source_key": "code:pkg", "enumerated": 12, "covered": 0},
                  _hb_split(10, parts="26"), {}, now=_NOW_PARTS)
    assert lv["limit_s"] == pytest.approx(3 * 24.7 * 26)
    lv = ST.stall({"source_key": "code:pkg", "enumerated": 13, "covered": 0},
                  _hb_split(10, parts="26"), {}, now=_NOW_PARTS)
    assert lv["limit_s"] == pytest.approx(3 * 24.7 * 24)


def test_the_parts_term_is_capped_at_one_work_tasks_wall_cap():
    """A huge ``parts=`` (7 digits) gives at most 24 h, the
    longest one work task runs (``verdict.WALL_CAP_S``)."""
    from neptune_memory.backfill.verdict import WALL_CAP_S
    row = {"source_key": "code:pkg", "enumerated": 2, "covered": 0}
    lv = ST.stall(row, _hb_split(WALL_CAP_S + 60, parts="9999999"), {}, now=_NOW_PARTS)
    assert lv["limit_s"] == WALL_CAP_S and lv["stalled"] is True


def _split_live_deps(t0_ago):
    """A 2-item source whose work task beats now with ``parts=11`` and no item
    finished; the attempt started ``t0_ago`` seconds ago."""
    run = {"key": "initial", "id": "https://g.example/scope/S-run", "started": _iso_ago(t0_ago)}
    d = _EstDeps(_reg("pkg"), {"code:pkg": _est_ev(2)}, run=run)
    hb = (f"[running] host=h v=1 0/2 t0={_iso_ago(t0_ago)} parts=11 "
          f"at=code:pkg:{'0' * 39}c")
    d._run_tasks = lambda r: [{"id": WORK_T, "title": "backfill-v2 work: code:pkg",
                               "status": _VOCAB_STATUS + "active", "outcome": hb,
                               "modified": _iso_ago(20)}]
    return d


def test_status_does_not_call_a_split_item_reading_its_parts_stalled(home, capsys):
    """The owner line of a split item: 13 minutes in, "no item finished
    yet"; 20 minutes in (past 815 s), "stalled", with the same words as
    before."""
    assert _status(_split_live_deps(780)) == 3
    (line,) = [l for l in _lines_after_run(capsys.readouterr().out) if l.startswith("code:pkg")]
    assert "; no item finished yet; this attempt started ~13m ago" in line, line
    assert "stalled" not in line and owner_text_ok(line)
    assert _status(_split_live_deps(1200)) == 3
    (line,) = [l for l in _lines_after_run(capsys.readouterr().out) if l.startswith("code:pkg")]
    assert "; stalled: no item finished for ~20m, now reading code:pkg:" in line, line
    assert _status(_split_live_deps(780), "--json") == 3
    live = json.loads(capsys.readouterr().out)["sources"][0]["live"]
    assert live["stalled"] is False and live["limit_s"] == pytest.approx(3 * 24.7 * 11)


@pytest.mark.parametrize("extra", [(), ("--diagnose",)])
def test_status_output_names_no_scope_id(extra, home, capsys):
    """Owner output never asks for a scope id; the retry command
    names the project by its key."""
    L.update(SCOPE, project_key="valkey")
    deps = _FailedStepDeps(_reg("pkg"), {"code:pkg": _ev(covered=1, watermark=None)}, run=_DRUN)
    _status(deps, *extra)
    out = capsys.readouterr().out
    assert "scope_id" not in out and "--scope" not in out, out
    if extra:
        assert out.rstrip().endswith("Retry code:pkg: ~/.local/bin/neptune-memory-backfill "
                                     "status --project valkey --retry code:pkg\n"
                                     "Or disable code:pkg: ~/.local/bin/neptune-memory-backfill "
                                     "disable --project valkey --source code:pkg --reason "
                                     "\"<why>\"")


def test_status_json_carries_the_estimate(home, capsys):
    d = _EstDeps(_reg("pkg"), {"code:pkg": _est_ev(251)})
    assert _status(d, "--json") == 3
    doc = json.loads(capsys.readouterr().out)
    (row,) = doc["estimate"]["sources"]
    assert (row["source_key"], row["units"], row["left"], row["rate"]) == \
        ("code:pkg", 251, 251, "measured")
    assert row["line"] == ("code:pkg: 251 items, ~1h43m of reading if nothing stops it, at "
                           "24.7 s per item (code, measured)")
    assert doc["estimate"]["total"]["seconds"] == pytest.approx(251 * 24.7)
    assert doc["estimate"]["waiting_for_list"] == []


def test_status_has_no_estimate_for_a_source_without_its_list_or_one_that_is_done(home, capsys):
    reg = _reg("pkg", "two")
    d = _EstDeps(reg, {"code:pkg": _ev(), "code:two": None})
    assert _status(d, "--json") == 3
    est = json.loads(capsys.readouterr().out)["estimate"]
    assert est["sources"] == [] and est["waiting_for_list"] == ["code:two"]
    assert _status(d) == 3
    out = capsys.readouterr().out
    assert "of reading" not in out and "Total:" not in out


def test_a_source_with_every_item_read_has_nothing_left_to_estimate(home, capsys):
    # All 3 covered, watermark not moved yet (the gate has not run): reading,
    # but no "0 units left" line.
    d = _EstDeps(_reg("pkg"), {"code:pkg": _est_ev(3, covered=3, watermark=None)})
    assert _status(d, "--json") == 3
    doc = json.loads(capsys.readouterr().out)
    assert doc["sources"][0]["state"] == "reading"
    assert doc["estimate"]["sources"] == [] and doc["estimate"]["waiting_for_list"] == []


def test_status_over_a_day_names_the_run_budget_for_the_operator(home, capsys):
    d = _EstDeps(_reg("pkg"), {"code:pkg": _est_ev(3500)})
    assert _status(d) == 3
    cap = capsys.readouterr()
    assert "one reading step stops after 24 hours" in cap.out
    assert ("[bf2-status] code:pkg: estimate over 24 h; a work task stops at the R36 24 h wall "
            "cap and the requeue sweep starts it again while it progresses (settle --sweep); "
            "the run budget is 7 days") in cap.err
    assert "a person must start" not in cap.out


def test_status_uses_the_rate_learned_on_this_computer(home, capsys):
    L.record_rate("code", 144, 144 * 20.0)
    d = _EstDeps(_reg("pkg"), {"code:pkg": _est_ev(60)})
    assert _status(d) == 3
    out = capsys.readouterr().out
    assert "code:pkg: 0 of 60 items read; ~20m of reading if nothing stops it, at 20.0 s per " \
           "item (code, learned from 144 items on this computer)." in out


def test_rate_file_is_private_keeps_the_last_samples_and_refuses_bad_values(home):
    p = L.rates_path()
    for i in range(L.RATES_STORED + 2):
        L.record_rate("code", 12, 12 * (10.0 + i), now=f"2026-11-05T{i:02d}:00:00Z")
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert stat.S_IMODE(p.parent.stat().st_mode) == 0o700
    stored = json.loads(p.read_text())["families"]["code"]["samples"]
    # The oldest two dropped from the file: 12..31 s per item stored.
    assert len(stored) == L.RATES_STORED and stored[0]["seconds"] == 12 * 12.0
    got = L.read_rates()["code"]
    # The rate is over the newest samples that reach RATE_WINDOW_UNITS items:
    # nine 12-item samples (108 items), 23..31 s per item, mean 27.0.
    assert got["samples"] == 9 and got["units"] == 108
    assert got["s_per_unit"] == pytest.approx(27.0)
    for bad in [("code", 0, 10.0), ("code", 12, -1.0), ("code", 12, float("nan")),
                ("Code!", 12, 10.0), ("code", True, 10.0)]:
        with pytest.raises(ValueError):
            L.record_rate(*bad)
    assert len(json.loads(p.read_text())["families"]["code"]["samples"]) == L.RATES_STORED
    # A planted symlink is refused, and a broken file reads as no rates.
    p.unlink()
    target = home / "elsewhere"
    target.write_text("keep")
    p.symlink_to(target)
    with pytest.raises(OSError):
        L.record_rate("code", 12, 120.0)
    assert target.read_text() == "keep" and L.read_rates() == {}
    p.unlink()
    p.write_text("{not json")
    assert L.read_rates() == {}


@pytest.mark.parametrize("body", [
    '{"families": ["code"]}',
    '{"families": "code"}',
    '{"families": {"code": ["x"]}}',
    '{"families": {"code": {"samples": {"units": 12}}}}',
    '{"families": {"code": {"samples": [1, null, {"units": 12, "seconds": "x"}]}}}',
])
def test_a_rate_file_of_the_wrong_shape_reads_as_no_rates_and_is_replaced(home, body):
    """A file that is JSON but not the rates shape is no rate, and the next
    attempt's measurement replaces it rather than failing on it for good."""
    p = L.rates_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body)
    assert L.read_rates() == {}
    L.record_rate("code", 12, 120.0)
    got = L.read_rates()["code"]
    assert (got["units"], got["samples"], got["s_per_unit"]) == (12, 1, 10.0)


# ── owner words, small samples, JSON ─────────────────────────────────────

@pytest.mark.parametrize("n", [100, 3500, 25000])
def test_estimate_lines_name_no_requirement_and_say_items(n):
    """Owner lines say "items" (as the status lines above them do), never
    "units" or a requirement number like R36, and owner_text_ok enforces the
    second (R13), so a later line cannot slip one in."""
    for rows, workers in (([("code:a", n, 0)], 4), ([("code:a", n, 0), ("slack:C1", n, 3)], 1)):
        for line in ST.estimate(rows, learned={}, workers=workers)["lines"]:
            assert not _REQ_NO.search(line) and owner_text_ok(line), line
            assert "unit" not in line and " items" in line, line
            assert "if nothing stops it" in line, line
    assert not owner_text_ok("more than 24 h; the R36 run budget is 7 days")


def test_status_owner_output_names_no_requirement(home, capsys):
    d = _EstDeps(_reg("pkg"), {"code:pkg": _est_ev(25000, covered=10)})
    assert _status(d) == 3
    cap = capsys.readouterr()
    assert cap.out.strip() and not _REQ_NO.search(cap.out)
    assert "R36" in cap.err  # the operator keeps the design's name


def test_small_daily_samples_cannot_outvote_a_first_read():
    """One 144-item measurement at 24.7 s, then five 12-item daily runs at
    15.5 s: the rate is over the newest samples that reach RATE_WINDOW_UNITS
    items, so the first read still counts."""
    for i, (units, rate) in enumerate([(144, 24.7)] + [(12, 15.5)] * 5):
        L.record_rate("code", units, units * rate, now=f"2026-11-0{i + 1}T00:00:00Z")
    got = L.read_rates()["code"]
    assert (got["samples"], got["units"]) == (6, 204)
    assert got["s_per_unit"] == pytest.approx((144 * 24.7 + 60 * 15.5) / 204)
    # Five large samples: the newest RATES_KEPT, as before.
    L.rates_path().unlink()
    for i in range(7):
        L.record_rate("code", 144, 144 * (20.0 + i), now=f"2026-11-0{i + 1}T00:00:00Z")
    got = L.read_rates()["code"]
    assert (got["samples"], got["units"]) == (L.RATES_KEPT, 144 * L.RATES_KEPT)
    assert got["s_per_unit"] == pytest.approx(24.0)


def test_a_total_with_an_unmeasured_source_says_so():
    est = ST.estimate([("code:a", 100, 0), ("slack:C1", 100, 0)], learned={}, workers=4)
    assert "; some sources have no measured rate of their own yet; " in est["total"]["line"]
    only_code = ST.estimate([("code:a", 100, 0)], learned={}, workers=4)
    assert "measured rate" not in only_code["total"]["line"]


def test_an_empty_estimate_has_no_owner_sentence():
    est = ST.estimate([], learned={}, workers=4)
    assert est["sources"] == [] and est["lines"] == []
    assert est["total"] == {"units": 0, "left": 0, "seconds": 0.0, "serial_seconds": 0.0,
                            "mode": "one source", "workers": 4, "over_one_day": False,
                            "line": ""}


_EST_KEYS = {"sources", "total", "lines", "waiting_for_list"}
_ROW_TYPES = {"source_key": str, "family": str, "units": int, "covered": int, "left": int,
              "s_per_unit": float, "rate": str, "seconds": float, "over_one_day": bool,
              "line": str}
_TOTAL_TYPES = {"units": int, "left": int, "seconds": float, "serial_seconds": float,
                "mode": str, "workers": int, "over_one_day": bool, "line": str}


def test_status_json_estimate_contract(home, capsys):
    """The ``estimate`` key of ``status --json``: exact
    key sets, types, the closed rate and mode words, and the arithmetic that
    ties the numbers together."""
    reg = _reg("pkg", "two", "three")
    d = _EstDeps(reg, {"code:pkg": _est_ev(251, covered=11), "code:two": _est_ev(40, root="two"),
                       "code:three": None}, workers=1)
    assert _status(d, "--json") == 3
    est = json.loads(capsys.readouterr().out)["estimate"]
    assert set(est) == _EST_KEYS
    assert est["waiting_for_list"] == ["code:three"]
    assert len(est["sources"]) == 2 and est["lines"] == \
        [r["line"] for r in est["sources"]] + [est["total"]["line"]]
    for r in est["sources"]:
        assert set(r) == set(_ROW_TYPES)
        for k, t in _ROW_TYPES.items():
            assert type(r[k]) is t, (k, r[k])
        assert r["rate"] in {"learned", "measured", "unmeasured"}
        assert r["left"] == r["units"] - r["covered"]
        assert r["seconds"] == pytest.approx(r["left"] * r["s_per_unit"])
    t = est["total"]
    assert set(t) == set(_TOTAL_TYPES)
    for k, ty in _TOTAL_TYPES.items():
        assert type(t[k]) is ty, (k, t[k])
    assert t["mode"] in {"one source", "one after another", "side by side", "in turns"}
    assert t["mode"] == "one after another" and t["workers"] == 1
    assert t["left"] == sum(r["left"] for r in est["sources"])
    assert t["units"] == sum(r["units"] for r in est["sources"])
    assert t["seconds"] <= t["serial_seconds"] + 1e-9


# ── the requeue sweep's decisions in status ───────────────────────────────

def _started_an_hour_ago() -> str:
    """A run start inside the run budget by the real clock. The budget check
    (status._age_s) reads datetime.now, so a fixed date such as
    2026-11-04T10:00:00Z put these runs over budget once a week had passed
    (both tests went red at 2026-11-11 10:00 UTC)."""
    from datetime import datetime, timedelta, timezone
    t = datetime.now(timezone.utc) - timedelta(hours=1)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class _RequeueDeps(StatusDeps):
    """A source whose work task is blocked [transient] and that the requeue
    sweep starts again on its own at 14:05 UTC."""

    def __init__(self, view):
        super().__init__(_reg("pkg"), {"code:pkg": ST.SourceEvidence(
            manifest=core.Manifest("code:pkg", "git-sha", tuple(
                core.ManifestEntry(f"code:pkg:{i}", f"{i:040x}") for i in range(1, 11))),
            covered=frozenset(f"code:pkg:{i}" for i in range(1, 6)))},
            run={"id": "https://g.example/scope/S-run", "key": "initial",
                 "started": _started_an_hour_ago(), "settled": False})
        self.view = view

    def paused(self, run):
        return {"code:pkg": ("https://g.example/task/T-work",
                             "the source could not be read this time")}

    def stopped(self, run):
        return {}

    def revoked(self, run):
        return {}

    def requeue(self, scope, run):
        return self.view


def test_status_verb_doubles_make_no_graph_read(home, capsys, monkeypatch):
    """On a host with no AWS credentials: the requeue reader shares the
    run-task read, which the paused and revoked doubles once did not stub,
    so the verb read the graph and exited 4. The read below is never
    reached."""
    from neptune_memory.backfill import write_shapes as WS
    seen = []
    monkeypatch.setattr(WS, "graph_read", lambda c, p: seen.append(c) or [])
    paused = _PausedDeps(_reg("pkg"), {"code:pkg": _ev(covered=0, watermark=None)},
                         run={"key": "initial", "id": "https://g.example/scope/S-run"})
    revoked = _RevokedDeps(_reg("pkg"), {}, run={
        "key": "initial", "id": "https://g.example/scope/S-run", "revoked": True,
        "settled": True, "started": "2026-11-03T08:26:00Z"})
    assert _status(paused) == 3 and _status(revoked) == 3
    assert seen == []


def test_status_json_shows_a_requeue_and_the_line_says_it_starts_again(home, capsys):
    """Status once said "paused, the source could not be read this time."
    although the step was about to start again."""
    view = {"code:pkg": {"state": "waiting", "task": "https://g.example/task/T-work",
                         "count": 1, "class": "transient", "why": "backoff",
                         "reason": "the source could not be read this time",
                         "next_epoch": 1793801100.0, "next_at": "2026-11-04T14:05:00Z"}}
    d = _RequeueDeps(view)
    assert _status(d) == 3
    cap = capsys.readouterr()
    assert any(x.startswith("code:pkg: the source could not be read this time; it starts again "
                            "on its own at about 14:05 UTC") for x in cap.out.splitlines())
    assert "paused" not in cap.out
    assert ("[bf2-status] code:pkg: requeue waiting task https://g.example/task/T-work "
            "[transient] (backoff); started again on its own 1 times; next attempt at "
            "2026-11-04T14:05:00Z") in cap.err
    assert _status(_RequeueDeps(view), "--json") == 3
    doc = json.loads(capsys.readouterr().out)
    row = doc["sources"][0]
    assert row["state"] == "waiting" and row["verdict"] == "incomplete"
    assert row["requeue"] == {k: v for k, v in view["code:pkg"].items() if k != "next_epoch"}
    assert "blocked_task" not in row and doc["verdict"] == "incomplete"


# ── the worker cannot sign in ─────────────────────────────────────────────

_SIGNIN = {"since": "2026-11-05T20:00:00Z", "error": "RuntimeError", "ticks": 3}


def test_status_says_the_worker_cannot_sign_in_exit4(home, capsys):
    """Status once read "reading" while the supervisor could not sign
    in; it now prints a sign-in line and exits 4."""
    d = StatusDeps(_reg("pkg"), {"code:pkg": _ev(covered=1, watermark=SHAS[0])})
    d.signin = dict(_SIGNIN)
    assert _status(d) == cli.PAUSED_SIGNIN
    cap = capsys.readouterr()
    lines = cap.out.splitlines()
    assert lines[0] == ST.WORKER_SIGNIN and all(owner_text_ok(l) for l in lines)
    assert "2026-11-05T20:00:00Z" in cap.err
    assert _status(d, "--json") == cli.PAUSED_SIGNIN
    doc = json.loads(capsys.readouterr().out)
    assert doc["exit"] == cli.PAUSED_SIGNIN and doc["lines"][0] == ST.WORKER_SIGNIN
    assert doc["worker_signin"] == {"failing": True, "since": "2026-11-05T20:00:00Z",
                                    "error": "RuntimeError"}


def test_status_done_stays_done_with_a_sign_in_marker(home, capsys):
    d = StatusDeps(_reg("pkg"), {"code:pkg": _ev()})
    d.signin = dict(_SIGNIN)
    assert _status(d) == cli.OK
    assert ST.WORKER_SIGNIN not in capsys.readouterr().out


# ── an older running supervisor holds backfill tasks ──────────────────────
# Status once said nothing about a running supervisor that
# does not advertise backfill_v2, although that supervisor claims the
# project's queued tasks with its own code and hands them to an assistant.

_OLD_HELD = ["https://g.example/task/T-0000000000f1", "https://g.example/task/T-0000000000f2"]


def test_status_names_an_older_worker_holding_tasks_exit3(home, capsys):
    from neptune_memory.backfill.step import WORKER_TOO_OLD
    d = StatusDeps(_reg("pkg"), {"code:pkg": _ev(covered=1, watermark=SHAS[0])})
    d.held_old = list(_OLD_HELD)
    assert _status(d) == cli.NEEDS_PERSON
    cap = capsys.readouterr()
    lines = cap.out.splitlines()
    assert lines[:2] == [WORKER_TOO_OLD, ST.too_old_lines(2)[1]], lines
    assert "2 backfill steps" in lines[1] and "updated NeptuneMemory checkout" in lines[1]
    assert all(owner_text_ok(x) for x in lines), lines
    assert "supervisor.meta has no backfill_v2" in cap.err and "T-0000000000f1" in cap.err
    assert _status(d, "--json") == cli.NEEDS_PERSON
    doc = json.loads(capsys.readouterr().out)
    assert doc["exit"] == cli.NEEDS_PERSON and doc["lines"][0] == WORKER_TOO_OLD, doc
    assert doc["worker_too_old"] == {"tasks": 2}, doc


def test_a_done_project_with_tasks_held_by_an_older_worker_exits3(home, capsys):
    """The exit for "a person must act": a queued task would reach an
    assistant whatever the coverage says, so a project that reads done
    exits 3 too (status's code for every other needs-a-person state)."""
    d = StatusDeps(_reg("pkg"), {"code:pkg": _ev()})
    d.held_old = _OLD_HELD[:1]
    assert _status(d) == cli.NEEDS_PERSON
    out = capsys.readouterr().out
    assert "1 backfill step of this project is waiting" in out and "give it to" in out, out


def test_a_sign_in_pause_keeps_exit4_with_both_lines(home, capsys):
    from neptune_memory.backfill.step import WORKER_TOO_OLD
    d = StatusDeps(_reg("pkg"), {"code:pkg": _ev(covered=1, watermark=SHAS[0])})
    d.signin, d.held_old = dict(_SIGNIN), list(_OLD_HELD)
    assert _status(d) == cli.PAUSED_SIGNIN
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == WORKER_TOO_OLD and ST.WORKER_SIGNIN in lines, lines


def test_diagnose_names_an_older_worker_holding_tasks(home, capsys):
    from neptune_memory.backfill.step import WORKER_TOO_OLD
    d = StatusDeps(_reg("pkg"), {"code:pkg": _ev()})
    d.held_old = list(_OLD_HELD)
    assert _status(d, "--diagnose") == cli.NEEDS_PERSON
    out = capsys.readouterr().out
    assert WORKER_TOO_OLD in out and "2 backfill steps" in out, out
    # The counts never say nothing is stuck beside it.
    assert "Nothing is stuck" not in out, out


def test_no_older_worker_means_no_line(home, capsys):
    d = StatusDeps(_reg("pkg"), {"code:pkg": _ev()})
    assert _status(d) == cli.OK
    from neptune_memory.backfill.step import WORKER_TOO_OLD
    assert WORKER_TOO_OLD not in capsys.readouterr().out


def _held_row(n, status, gen=1, title="backfill-v2 work: code:pkg"):
    return {"id": f"https://g.example/task/T-0000000000f{n}", "title": title,
            "status": f"http://aws.amazon.com/neptune/memory/vocab#status-{status}", "gen": gen}


def test_waiting_on_worker_counts_active_and_locally_queued_only():
    rows = [_held_row(1, "active"), _held_row(2, "backlog", gen=3), _held_row(3, "backlog"),
            _held_row(4, "done"), _held_row(5, "blocked"), _held_row(6, "failed"),
            _held_row(7, "backlog", gen=5), _held_row(8, "active", title="Write the docs"),
            {"id": "x", "title": None, "status": None, "gen": None}]
    files = {rows[1]["id"]: 3, rows[6]["id"]: 4}  # task 7's file is an older attempt
    here = {rows[0]["id"], rows[7]["id"]}  # active files on this computer
    got = ST.waiting_on_worker(rows, lambda tid, gen: files.get(tid, -1) >= gen,
                               lambda tid: tid in here)
    assert got == [rows[0]["id"], rows[1]["id"]], got


def test_an_active_task_another_computer_runs_is_not_counted():
    """RUN_TASKS has every task of the run, wherever it
    runs; an active task with no active file here is not this worker's."""
    rows = [_held_row(1, "active"), _held_row(2, "active")]
    got = ST.waiting_on_worker(rows, lambda tid, gen: False,
                               lambda tid: tid == rows[1]["id"])
    assert got == [rows[1]["id"]], got


def test_deps_reads_tasks_only_for_an_older_running_supervisor(monkeypatch):
    from neptune_memory import dispatch as D
    reads = []

    class Dp(ST.Deps):
        def _run_tasks(self, run):
            reads.append(run["id"])
            return [_held_row(1, "backlog", gen=2), _held_row(2, "backlog", gen=2),
                    _held_row(3, "active")]
    run = {"id": "https://g.example/scope/S-000000000aaa", "key": "initial"}
    monkeypatch.setattr(D, "running_supervisor_too_old_for_backfill_v2", lambda: False)
    assert Dp().worker_too_old(run) == [] and reads == []
    monkeypatch.setattr(D, "running_supervisor_too_old_for_backfill_v2", lambda: True)
    monkeypatch.setattr(D, "list_pending_entries", lambda: [
        (_held_row(1, "x")["id"], 2, "a.g2"), (_held_row(2, "x")["id"], 1, "b.g1")])
    active = {_held_row(3, "x")["id"]: [(_held_row(3, "x")["id"], 1, "c.g1")]}
    monkeypatch.setattr(D, "list_active_entries", lambda t=None: active.get(t, []))
    assert Dp().worker_too_old(run) == [_held_row(1, "x")["id"], _held_row(3, "x")["id"]]
    active.clear()  # task 3 runs on another computer: not counted
    assert Dp().worker_too_old(run) == [_held_row(1, "x")["id"]]
    assert Dp().worker_too_old(None) == []


def test_status_reads_the_marker_only_while_a_supervisor_runs(monkeypatch, tmp_path):
    from neptune_memory import dispatch as D
    monkeypatch.setattr(D, "_dispatch_root", lambda: tmp_path)
    (tmp_path / D.AUTH_FAILED_MARKER).write_text("{}")
    monkeypatch.setattr(D, "supervisor_running", lambda: False)
    assert ST.Deps().worker_signin() is None
    monkeypatch.setattr(D, "supervisor_running", lambda: True)
    assert ST.Deps().worker_signin() == {}


# ── a gate nothing picks up; a stopped run's counts ────────────────────
#
# A source whose work task was done and whose gate sat in backlog once read "3 of 3 items read." (still reading) for ~30 h, and a
# source whose only list was in a stopped run read "0 items".

_VOCAB_STATUS = "http://aws.amazon.com/neptune/memory/vocab#status-"
GW = {"task": "https://g.example/task/T-gate", "since": "2026-11-04T13:45:00Z"}


def test_a_gate_waiting_behind_finished_work_says_since_when():
    rep = _eval(_reg("pkg"), _ev(covered=3, watermark=None), gate_waiting={"code:pkg": GW})
    (row,) = rep.sources
    assert rep.lines == ["code:pkg: 3 of 3 items read; the final check has been waiting to "
                         "be picked up since 2026-11-04 13:45 UTC."]
    assert owner_text_ok(rep.lines[0])
    assert (row["state"], row["verdict"], row["gate_waiting"]) == ("gate waiting", "incomplete",
                                                                   GW)
    assert rep.verdict == "incomplete" and rep.exit_code == cli.NEEDS_PERSON
    # Done, paused or stopped sources keep their own line.
    assert _eval(_reg("pkg"), _ev(), gate_waiting={"code:pkg": GW}).verdict == "done"
    rep = _eval(_reg("pkg"), _ev(covered=3, watermark=None), gate_waiting={"code:pkg": GW},
                paused={"code:pkg": ("t", "the task stopped")})
    assert rep.sources[0]["state"] == "blocked"


class _GateDeps(StatusDeps):
    """The real gate_waiting reader over run-task rows: work done, gate in
    backlog since 13:45 UTC."""

    def _run_tasks(self, run):
        return [{"id": "https://g.example/task/T-work", "title": "backfill-v2 work: code:pkg",
                 "status": _VOCAB_STATUS + "done", "outcome": "read 3", "gen": 1,
                 "modified": "2026-11-04T13:40:00Z"},
                {"id": GW["task"], "title": "backfill-v2 gate: code:pkg",
                 "status": _VOCAB_STATUS + "backlog", "outcome": "", "gen": 1,
                 "modified": GW["since"]}]


def test_status_verb_names_a_gate_nothing_picks_up(home, capsys, monkeypatch):
    import time as _t
    from neptune_memory.backfill import requeue as RQ
    run = {"key": "initial", "id": "https://g.example/scope/S-run",
           "started": _started_an_hour_ago(), "settled": False}
    since = 1793799900.0  # 2026-11-04T13:45:00Z
    monkeypatch.setattr(_t, "time", lambda: since + RQ.GATE_STALE_S + 1)
    d = _GateDeps(_reg("pkg"), {"code:pkg": _ev(covered=3, watermark=None)}, run=run)
    assert _status(d) == 3
    cap = capsys.readouterr()
    assert "the final check has been waiting to be picked up since 2026-11-04 13:45 UTC" \
        in cap.out
    assert f"gate task {GW['task']} in backlog since {GW['since']}" in cap.err
    assert _status(d, "--json") == 3
    assert json.loads(capsys.readouterr().out)["sources"][0]["gate_waiting"] == GW
    # Not yet stale: still the plain reading line.
    monkeypatch.setattr(_t, "time", lambda: since + 60)
    assert _status(d) == 3 and "final check" not in capsys.readouterr().out


def test_a_revoked_source_keeps_the_stopped_runs_counts(home, capsys):
    stop = dict(STOP, enumerated=251, covered=144)
    rep = _eval(_reg("pkg"), None, revoked={"code:pkg": stop})
    (row,) = rep.sources
    assert rep.lines == ["code:pkg: its last run was stopped by hand after 144 of 251 items "
                         "were read; the next step starts a new one."]
    assert owner_text_ok(rep.lines[0])
    assert (row["state"], row["enumerated"], row["covered"]) == ("revoked", 251, 144)
    assert row["revoked"] == stop
    # A newer list of the source's own keeps its own counts.
    rep = _eval(_reg("pkg"), _ev(covered=1, watermark=None), revoked={"code:pkg": stop})
    assert (rep.sources[0]["enumerated"], rep.sources[0]["covered"]) == (3, 1)
    # Through the verb: the counts reader feeds the line and --json.
    run = {"key": "initial", "id": "https://g.example/scope/S-run", "revoked": True,
           "settled": True, "started": "2026-11-03T08:26:00Z"}
    d = _RevokedDeps(_reg("pkg"), {}, run=run)
    d.stopped_counts = {"code:pkg": {"enumerated": 251, "covered": 144}}
    assert _status(d, "--json") == 3
    got = json.loads(capsys.readouterr().out)["sources"][0]
    assert (got["enumerated"], got["revoked"]["covered"]) == (251, 144)


def test_revoked_counts_read_only_the_stopped_runs_own_list(monkeypatch):
    """The stopped run's list is read for its sources only, with that run not
    skipped (the other stopped runs still are), and kept only when the list
    found is that run's own manifest."""
    from neptune_memory.backfill import coverage, records, runs, writer
    run = {"key": "initial", "id": "https://g.example/scope/S-run", "revoked": True}
    calls = []
    monkeypatch.setattr(runs, "revoked_ids", lambda scope: frozenset({run["id"], "R-old"}))

    class GS:
        read = load_json = None

        def resolve(self, nid):
            return "https://g.example/" + nid
    monkeypatch.setattr(writer, "GraphStore", GS)
    own = "https://g.example/" + records.manifest_id(run["id"], "code:pkg")

    def evidence(read, load_json, resolve, project, reg, skip):
        calls.append((reg["source_key"], frozenset(skip)))
        ev = coverage.Evidence()
        ev.manifest = _manifest()
        ev.manifest_iri = own if reg["source_key"] == "code:pkg" else "https://g.example/other"
        ev.covered = frozenset(u.key for u in ev.manifest.units[:2])
        return ev
    monkeypatch.setattr(coverage, "source_evidence", evidence)
    got = ST.Deps().revoked_counts(SCOPE, _reg("pkg", "two"), run, {"code:pkg", "code:two"})
    assert got == {"code:pkg": {"enumerated": 3, "covered": 2}}
    assert calls == [("code:pkg", frozenset({"R-old"})), ("code:two", frozenset({"R-old"}))]
    assert ST.Deps().revoked_counts(SCOPE, _reg("pkg"), dict(run, revoked=False),
                                    {"code:pkg"}) == {}


# ── the run key, the output budget and another operator's sweep ─────────

_RUN = {"key": "inc-2026-11-10-1", "id": "https://g.example/scope/S-run0000000a",
        "started": "2026-11-10T03:39:00Z", "settled": False, "revoked": False}


def test_status_names_current_run_key(home, capsys):
    """The run key is the first text line and ``run`` in ``--json``."""
    deps = StatusDeps(_reg("pkg"), {"code:pkg": _ev(covered=1, watermark=SHAS[0])}, run=_RUN)
    _status(deps)
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "Run inc-2026-11-10-1 started 2026-11-10 03:39 UTC."
    assert owner_text_ok(out[0])
    _status(deps, "--json")
    doc = json.loads(capsys.readouterr().out)
    assert doc["run"] == {"key": "inc-2026-11-10-1", "id": _RUN["id"],
                          "started": "2026-11-10T03:39:00Z", "settled": False}


def test_status_prints_construer_max_tokens_and_source(home, tmp_path, monkeypatch, capsys):
    """The output budget in use and where it came from, text and JSON;
    a value below the default is a warning, never a refusal."""
    DEFAULT_MAX_TOKENS = 24576  # construer_bedrock's default
    data = tmp_path / "opdata"
    data.mkdir()
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(data))
    deps = StatusDeps(_reg("pkg"), {"code:pkg": _ev()})
    _status(deps, "--json")
    got = capsys.readouterr()
    assert json.loads(got.out)["construer_max_tokens"] == {"value": DEFAULT_MAX_TOKENS,
                                                           "source": "default"}
    assert f"construer_max_tokens {DEFAULT_MAX_TOKENS} (from the default)" in got.err
    (data / "config.json").write_text(json.dumps({"construer_max_tokens": 8192}))
    code = _status(deps, "--json")
    got = capsys.readouterr()
    assert code == 0
    assert json.loads(got.out)["construer_max_tokens"] == {
        "value": 8192, "source": str(data / "config.json")}
    assert f"construer_max_tokens 8192 (from config file {data / 'config.json'})" in got.err
    assert "warning: construer_max_tokens 8192" in got.err and "set 24576" in got.err


def test_status_says_paused(home, capsys):
    """A paused project says so first, and ``--json`` carries the mark."""
    L.set_paused(SCOPE, {"at": "2026-11-10T04:00:00Z", "reason": "keys expire"})
    deps = StatusDeps(_reg("pkg"), {"code:pkg": _ev(covered=1, watermark=SHAS[0])}, run=_RUN)
    _status(deps)
    from neptune_memory.backfill.pause import PAUSED
    assert capsys.readouterr().out.splitlines()[1] == PAUSED
    _status(deps, "--json")
    assert json.loads(capsys.readouterr().out)["paused"]["reason"] == "keys expire"


def test_local_status_binds_first_writer_operator_dir(home, tmp_path, monkeypatch):
    """The first write records the operator dir and graph; later writes
    from elsewhere keep them."""
    a, b = tmp_path / "op-a", tmp_path / "op-b"
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(a))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-exampleaaa")
    L.record_attempt(SCOPE, verb="register", code=0, reason="ok")
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(b))
    L.record_attempt(SCOPE, verb="status", code=0, reason="ok")
    doc = L.read(SCOPE)
    assert doc["operator_dir"] == str(a) and doc["graph_id"] == "g-exampleaaa"


@pytest.mark.parametrize("doc,env,want", [
    ({"operator_dir": "/op/a"}, {"NM_KIROCREW_DATA_DIR": "/op/a"}, True),
    ({"operator_dir": "/op/a"}, {"NM_KIROCREW_DATA_DIR": "/op/b"}, False),
    ({}, {"NM_KIROCREW_DATA_DIR": "/op/b"}, False),
    ({}, {}, True),
    ({}, {"KIROCREW_HOME": "/kc", "NM_KIROCREW_DATA_DIR": "/kc/apps/neptune-memory/data"}, True),
    ({"operator_dir": "/op/a", "graph_id": "g-exampleaaa"},
     {"NM_KIROCREW_DATA_DIR": "/op/a", "NEPTUNE_GRAPH_ID": "g-examplebbb"}, False),
    ({"operator_dir": "/op/a", "paused": {"at": "x"}}, {"NM_KIROCREW_DATA_DIR": "/op/a"}, False),
])
def test_sweep_allows_only_its_own_operator_dir(doc, env, want):
    """Bound elsewhere, unbound under an isolated operator, another graph,
    or paused: the sweep does not resume it."""
    assert L.sweep_allows(doc, env)[0] is want


def test_sweep_ignores_scope_of_other_operator_dir(home, tmp_path, monkeypatch):
    """A sweep started from another operator
    data dir skips the project, and its own still runs."""
    from neptune_memory.backfill import requeue as RQ
    other, mine = "scope/S-0000abcdef12", "scope/S-00000000000b"
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(tmp_path / "run6"))
    L.record_attempt(other, verb="register", code=0, reason="ok")
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(tmp_path / "run7"))
    L.record_attempt(mine, verb="register", code=0, reason="ok")
    swept, logs = [], []

    class D(RQ.Deps):
        def projects(self):
            return [other, mine]

        def log(self, line):
            logs.append(line)

    monkeypatch.setattr(RQ, "sweep_project", lambda sid, d: swept.append(sid) or [])
    RQ.sweep(D())
    assert swept == [mine]
    assert any(other in x and "operator dir" in x for x in logs)


# ── status --diagnose and status --retry (design R27, R12, C15) ─────────

_DRUN = {"key": "initial", "id": "https://g.example/scope/S-run"}
_RETRY_LINE = ("Retry code:pkg: ~/.local/bin/neptune-memory-backfill status --project "
               "<project_key> --retry code:pkg")
#: Under each retry line.
_DISABLE_LINE = ("Or disable code:pkg: ~/.local/bin/neptune-memory-backfill disable --project "
                 "<project_key> --source code:pkg --reason \"<why>\"")
_RETRY_ERR = ("[bf2-diagnose] retry: ~/.local/bin/neptune-memory-backfill status --scope "
              "S-0000abcdef12 --retry code:pkg")


def _work(status, outcome):
    return [{"id": WORK_T, "title": "backfill-v2 work: code:pkg", "status": _VOCAB_STATUS + status,
             "outcome": outcome},
            {"id": GATE_T, "title": "backfill-v2 gate: code:pkg", "status": _VOCAB_STATUS + "backlog",
             "outcome": ""}]


@pytest.mark.parametrize("status,outcome,cause,starts", [
    ("failed", "worker_crashed", "worker-lost",
     "code:pkg stopped because the program reading it on this computer was stopped"),
    ("blocked", "[lost 3/3] the worker process was lost", "worker-lost", "code:pkg stopped"),
    ("blocked", "[timeout 3/3] the task made no progress before the time limit", "timed-out",
     "code:pkg ran for a long time without reading anything new"),
    ("blocked", "[auth] this computer's sign-in to the memory service has expired",
     "auth-expired", "code:pkg is paused because a sign-in on this computer has expired"),
    ("blocked", "[config] this computer's account is not allowed to use the language model",
     "not-permitted", "code:pkg wasn't read: this computer's account is not allowed"),
    ("failed", "[config] the backfill step has no run session, so nothing was read",
     "waiting-on-blocked", "code:pkg is waiting on a step that stopped: the backfill step "
     "has no run session, so nothing was read. Fix the cause"),
])
def test_diagnose_one_cause_line_per_stuck_source(status, outcome, cause, starts, home, capsys):
    """One cause line, the counts, the retry command; ids on stderr; exit 3."""
    deps = _FailedStepDeps(_reg("pkg", "two"), {"code:pkg": _ev(covered=1, watermark=None),
                                           "code:two": _ev()}, run=_DRUN)
    deps._run_tasks = lambda run: _work(status, outcome)
    assert _status(deps, "--diagnose") == 3
    cap = capsys.readouterr()
    got = _lines_after_run(cap.out)
    assert got[0].startswith(starts), got
    assert got[1] == "1 of 2 sources need a person; 1 are done and 0 are still reading."
    assert all(owner_text_ok(x) for x in got[:2])
    assert got[2:] == [_RETRY_LINE, _DISABLE_LINE] and _RETRY_ERR in cap.err.splitlines()
    assert f"[bf2-diagnose] cause={cause} task={WORK_T}" in cap.err


def test_diagnose_names_a_final_check_nothing_picked_up(home, capsys):
    """Every item read, the gate waits in backlog."""
    deps = StatusDeps(_reg("pkg"), {"code:pkg": _ev(covered=3, watermark=None)}, run=_DRUN)
    deps.gate_waiting = lambda run: {"code:pkg": {"task": GATE_T,
                                                  "since": "2026-11-10T09:00:00Z"}}
    assert _status(deps, "--diagnose") == 3
    cap = capsys.readouterr()
    got = _lines_after_run(cap.out)
    assert got[0].startswith("code:pkg: A task that was ready to run was never queued.")
    assert got[-2:] == [_RETRY_LINE, _DISABLE_LINE]
    assert f"cause=never-queued task={GATE_T}" in cap.err


def test_diagnose_with_nothing_stuck_keeps_the_status_exit(home, capsys):
    deps = StatusDeps(_reg("pkg"), {"code:pkg": _ev()}, run=_DRUN)
    assert _status(deps, "--diagnose") == 0
    got = _lines_after_run(capsys.readouterr().out)
    assert got == ["Nothing is stuck: 1 of 1 sources are done and the rest are still reading "
                   "or start again on their own."]
    reading = StatusDeps(_reg("pkg"), {"code:pkg": _ev(covered=1, watermark=SHAS[0])}, run=_DRUN)
    assert _status(reading, "--diagnose") == 3
    assert "[bf2-diagnose]" not in capsys.readouterr().err
    for extra in (("--diagnose", "--json"), ("--retry", "code:pkg", "--diagnose")):
        assert _status(deps, *extra) == cli.ERROR


def test_diagnose_project_causes_sign_in_and_old_format(home, capsys, monkeypatch):
    """The sign-in marker reads the pinned line, profile filled; exit 4."""
    monkeypatch.setenv("AWS_PROFILE", "nm-prod")
    deps = StatusDeps(_reg("pkg"), {"code:pkg": _ev(covered=1, watermark=SHAS[0])}, run=_DRUN)
    deps.signin = {"since": "2026-11-10T09:00:00Z", "error": "ExpiredToken"}
    assert _status(deps, "--diagnose") == 4
    got = _lines_after_run(capsys.readouterr().out)
    assert got[0] == ("The background worker cannot sign in. Sign in again to the AWS profile "
                      "nm-prod (for example aws sso login --profile nm-prod), then press "
                      "Diagnose on the NeptuneMemory app page.")
    assert got[1] == "0 of 1 sources are done; the others wait for the step above."
    from neptune_memory.backfill import diagnose as DG
    rep = ST.Report("blocked", 3, [], [], cause="needs-migration")
    ((cause, _, line),) = DG.lines(rep, project="S-0000abcdef12")
    assert cause == "needs-migration" and owner_text_ok(line)


from neptune_memory.backfill import runs as _RN  # noqa: E402
from neptune_memory.backfill import settle as _SE  # noqa: E402


class _RetryStatusDeps(StatusDeps, _SE.RetryDeps):
    """status --retry over a fake of settle's typed tools (no graph)."""

    def __init__(self, rows):
        super().__init__(_reg("a", "b"))
        self.rows, self.writes = rows, []

    def read(self, cypher, params):
        return ([{"id": "r1", "label": "run:p:initial"}] if cypher == _RN.RUNS
                else [dict(r) for r in self.rows])

    def task_update(self, tid, status):
        self.writes.append(("TaskUpdate", tid, status))
        return {}

    def submit(self, tid):
        self.writes.append(("Submit", tid))
        return {"status": "submitted"}

    # Hermetic: never this computer's supervisor.
    def supervisor_running(self):
        return True

    def supervisor_runs_backfill_v2(self):
        return True


_retry_deps = _RetryStatusDeps


def _row(role, key, status, n):
    return {"id": f"https://g.example/task/T-{0xf0 + n:012x}", "title": f"backfill-v2 {role}: {key}",
            "status": _VOCAB_STATUS + status, "outcome": ""}


def test_status_retry_moves_only_that_source(home, capsys, monkeypatch):
    """R12: A's stopped work and gate are Submitted again; B is not touched."""
    from neptune_memory.backfill import answers
    monkeypatch.setattr(answers, "session_id", lambda: "s-0000abcdef12")
    rows = [_row("work", "code:a", "blocked", 1), _row("gate", "code:a", "blocked", 2),
            _row("work", "code:b", "done", 3), _row("gate", "code:b", "done", 4)]
    d = _retry_deps(rows)
    assert _status(d, "--retry", "code:a") == cli.OK
    a1, a2 = rows[0]["id"], rows[1]["id"]
    assert d.writes == [("TaskUpdate", a1, "backlog"), ("Submit", a1),
                        ("TaskUpdate", a2, "backlog"), ("Submit", a2)]
    assert capsys.readouterr().out.strip() == \
        "code:a will be read again: 2 of its steps were started again."


def test_status_retry_needs_the_session_and_writes_nothing_without_it(home, capsys,
                                                                       monkeypatch):
    from neptune_memory.backfill import answers
    monkeypatch.setattr(answers, "session_id", lambda: None)
    d = _retry_deps([_row("work", "code:a", "blocked", 1)])
    assert _status(d, "--retry", "code:a") == cli.ERROR
    out = capsys.readouterr().out
    assert d.writes == [] and ST.NO_PROJECT_SESSION in out and owner_text_ok(out.strip())
    # Never "has to be run from the assistant's session".
    assert answers.NO_SESSION not in out


def test_status_retry_of_a_step_outside_the_backfill_writes_nothing(home, capsys,
                                                                    monkeypatch):
    """A task id no run of this project has: one plain line, exit 1, no write."""
    from neptune_memory.backfill import answers
    monkeypatch.setattr(answers, "session_id", lambda: "s-0000abcdef12")
    d = _retry_deps([_row("work", "code:a", "blocked", 1)])
    assert _status(d, "--retry", "T-0000f3f9") == cli.ERROR
    out = capsys.readouterr().out.strip()
    assert out == _SE.TASK_NOT_OURS and owner_text_ok(out) and d.writes == []
    done = _retry_deps([_row("work", "code:a", "done", 1)])
    assert _status(done, "--retry", "T-0000000000f1") == cli.NEEDS_PERSON
    assert done.writes == [] and capsys.readouterr().out.strip() == _SE.TASK_NOT_WAITING


# ── disable / enable, and the commands under a paused source ────────────
# The registry rows are classified by the real reader
# and every write goes to a fake Deps.

from neptune_memory.backfill import nm_lines  # noqa: E402
from neptune_memory.backfill import switch as SW  # noqa: E402

SW_SCOPE = "https://g.example/scope/S-0000abcdef12"
SW_KEY = "github:github.com/example/repo"
SW_CMD = "neptune-memory-fetch github -- github.com/example/repo"


def _sw_row(key=SW_KEY, enabled=True, disabled="none", private=None, cmd=SW_CMD):
    fields = {"contract": "2", "disabled": disabled}
    if private is not None:
        fields["private"] = private
    adapter, root = key.split(":", 1)
    return {"id": "https://g.example/entity/X-1", "source_key": key, "adapter": adapter,
            "root_id": root, "enabled": enabled, "watermark": None,
            "watermark_kind": "iso-utc-us", "checked_at": None, "fetch": "builtin",
            "fetch_command": cmd, "fetch_command_sha256": R.command_sha(cmd),
            "description": f"Backfill v2 source {key} (pull requests and issues).\n"
                           + nm_lines.render("nm-reg", fields)}


class _SwitchDeps(SW.Deps):
    def __init__(self, rows, session="s-1"):
        self.rows, self._session = rows, session
        self.updates, self.decisions = [], []

    def session(self):
        return self._session

    def read_registry(self, scope_iri):
        return R.classify(self.rows)

    def update_fields(self, **kw):
        self.updates.append(kw)
        row = self.rows[0]
        row.update(enabled=kw["enabled"], description=kw["description"])
        return 1

    def decision_record(self, **kw):
        self.decisions.append(kw)
        return {"id": "https://g.example/decision/D-1"}

    def scope_add_member(self, scope, entity):
        return {}

    def has_decision(self, scope_iri, question, answer):
        return any(x["question"] == question and x["answer"] == answer
                   for x in self.decisions)


def _sw_run(verb, *extra, deps, project="example-project"):
    ctx = cli.Context(verb=verb, args=argparse.Namespace(scope=SW_SCOPE, project=project),
                      scope_iri=SW_SCOPE, environ={}, extra=list(extra), out=sys.stdout)
    h = SW.disable_handler if verb == "disable" else SW.enable_handler
    return h(ctx, deps=deps)


SW_REASON = "GitHub answers in a shape the backfill does not know yet"


def test_disable_switches_the_source_off_and_records_why(capsys):
    d = _SwitchDeps([_sw_row(private=True)])
    assert _sw_run("disable", "--source", SW_KEY, "--reason", SW_REASON, deps=d) == cli.OK
    (up,) = d.updates
    assert up["enabled"] is False and up["fetch_command"] == SW_CMD
    assert up["expected_sha"] == R.command_sha(SW_CMD)
    line = nm_lines.parse(up["description"])
    assert line.fields["disabled"] == "decision" and line.fields["private"] is True
    assert up["description"].startswith("Backfill v2 source github:")
    (dec,) = d.decisions
    assert dec["human_statement"] == SW_REASON and dec["scope_id"] == SW_SCOPE
    assert dec["question"] == SW.question(SW_KEY) and dec["answer"].startswith("No")
    out = capsys.readouterr().out.strip()
    assert out == SW.DISABLED.format(key=SW_KEY,
                                     cmd=SW.command("enable", "example-project", SW_KEY))
    assert "enable --project example-project --source " + SW_KEY in out and owner_text_ok(out)


def test_a_disabled_source_is_not_planned():
    d = _SwitchDeps([_sw_row()])
    assert [s.source_key for s in R.plannable(d.read_registry(SW_SCOPE))] == [SW_KEY]
    SW.switch(SW_SCOPE, SW_KEY, False, SW_REASON, "p", deps=d)
    assert R.plannable(d.read_registry(SW_SCOPE)) == []
    SW.switch(SW_SCOPE, SW_KEY, True, SW_REASON, "p", deps=d)
    assert [s.source_key for s in R.plannable(d.read_registry(SW_SCOPE))] == [SW_KEY]


def test_enable_switches_it_on_again(capsys):
    d = _SwitchDeps([_sw_row(enabled=False, disabled="decision")])
    assert _sw_run("enable", "--source", SW_KEY, "--reason", SW_REASON, deps=d) == cli.OK
    (up,) = d.updates
    assert up["enabled"] is True
    assert nm_lines.parse(up["description"]).fields["disabled"] == "none"
    assert d.decisions[0]["answer"].startswith("Yes")
    assert capsys.readouterr().out.strip() == SW.ENABLED.format(key=SW_KEY)


@pytest.mark.parametrize("verb,row,line", [
    ("disable", _sw_row(enabled=False, disabled="decision"), SW.ALREADY_OFF),
    ("enable", _sw_row(), SW.ALREADY_ON)])
def test_switching_to_the_state_it_is_in_writes_nothing(verb, row, line, capsys):
    """Nothing is switched; a reason a previous run could not record is
    recorded once, then nothing at all."""
    d = _SwitchDeps([row])
    assert _sw_run(verb, "--source", SW_KEY, "--reason", SW_REASON, deps=d) == cli.OK
    assert d.updates == [] and len(d.decisions) == 1
    assert _sw_run(verb, "--source", SW_KEY, "--reason", SW_REASON, deps=d) == cli.OK
    assert d.updates == [] and len(d.decisions) == 1
    assert capsys.readouterr().out.strip().splitlines() == [line.format(key=SW_KEY)] * 2


def test_enable_does_not_override_another_reason(capsys):
    d = _SwitchDeps([_sw_row(enabled=False, disabled="untrusted")])
    assert _sw_run("enable", "--source", SW_KEY, "--reason", SW_REASON, deps=d) == cli.REFUSED
    assert d.updates == []
    out = capsys.readouterr().out.strip()
    assert "its reader is not trusted" in out and owner_text_ok(out)
    # Switching such a source off keeps its reason, so enable cannot clear it.
    d = _SwitchDeps([_sw_row(enabled=True, disabled="untrusted")])
    assert _sw_run("disable", "--source", SW_KEY, "--reason", SW_REASON, deps=d) == cli.OK
    assert nm_lines.parse(d.updates[0]["description"]).fields["disabled"] == "untrusted"
    assert _sw_run("enable", "--source", SW_KEY, "--reason", SW_REASON, deps=d) == cli.REFUSED


def test_refusals_write_nothing(capsys):
    d = _SwitchDeps([_sw_row()])
    assert _sw_run("disable", "--source", "github:github.com/example/other", "--reason", SW_REASON, deps=d) == cli.ERROR
    assert capsys.readouterr().out.strip() == SW.NO_SOURCE.format(key="github:github.com/example/other")
    assert _sw_run("disable", "--source", SW_KEY, "--reason", "short", deps=d) == cli.ERROR
    assert capsys.readouterr().out.strip() == SW.BAD_REASON
    no_session = _SwitchDeps([_sw_row()], None)
    assert _sw_run("disable", "--source", SW_KEY, "--reason", SW_REASON,
                   deps=no_session) == cli.ERROR
    assert _sw_run("disable", "--reason", SW_REASON, deps=d) == cli.ERROR  # no --source
    assert d.updates == [] and d.decisions == []


def test_a_lost_compare_and_set_changes_nothing(capsys):
    d = _SwitchDeps([_sw_row()])

    def lost(**kw):
        raise R.RegistrationChanged("changed")

    d.update_fields = lost
    assert _sw_run("disable", "--source", SW_KEY, "--reason", SW_REASON, deps=d) == cli.NEEDS_PERSON
    assert d.decisions == []
    assert capsys.readouterr().out.strip() == SW.CHANGED.format(key=SW_KEY)


def test_every_owner_line_is_plain():
    for line in (SW.DISABLED.format(key=SW_KEY, cmd=SW.command("enable", "p", SW_KEY)),
                 SW.ENABLED, SW.ALREADY_OFF, SW.ALREADY_ON, SW.NO_SOURCE, SW.DAMAGED,
                 SW.CHANGED, SW.NOT_RECORDED, SW.BAD_REASON,
                 SW.OTHER_REASON.format(key=SW_KEY, why="its sign-in is not set up")):
        assert owner_text_ok(line.format(key=SW_KEY)), line


# ── status: one wording per cause, and the exact commands under it ─────────

def _sw_report(rows):
    reg = R.classify(rows)
    return reg, ST.evaluate(reg, {})


def test_status_says_disabled_by_the_owner_and_how_to_read_it_again():
    reg, rep = _sw_report([_sw_row(enabled=False, disabled="decision")])
    assert f"{SW_KEY}: disabled by the owner." in rep.lines
    lines = ST.with_commands(list(rep.lines), rep, reg, "example-project")
    at = lines.index(f"{SW_KEY}: disabled by the owner.")
    assert lines[at + 1] == "  To read it again: " + SW.command(
        "enable", "example-project", SW_KEY)
    assert all(map(owner_text_ok, lines))


def test_a_paused_source_offers_retry_or_disable_with_the_exact_commands():
    reg, _ = _sw_report([_sw_row()])
    row = {"source_key": SW_KEY, "state": "blocked", "verdict": "blocked",
           "blocked_task": "https://g.example/task/T-0000aaaa0003",
           "blocked_outcome": "[config] GitHub answered in a shape the "
                              "backfill does not know"}
    (line,) = ST.command_lines(row, reg.sources[0], "example-project")
    assert line == ("  Retry it: ~/.local/bin/neptune-memory-backfill status --project "
                    f"example-project --retry {SW_KEY}; or disable it: "
                    + SW.command("disable", "example-project", SW_KEY))
    assert owner_text_ok(line) and "scope" not in line


def test_one_wording_for_one_cause_whether_or_not_the_sweep_has_looked():
    """Two sources paused on the same [config] stop once read differently
    while only one had been decided by the requeue sweep. The status line now reads the same either way."""
    reg = R.classify([_sw_row()])
    outcome = ("[config] GitHub answered in a shape the backfill does not "
               "know, so this source was stopped and nothing was changed")
    task = "https://g.example/task/T-0000aaaa0003"
    why = "GitHub answered in a shape the backfill does not know"
    paused = {SW_KEY: (task, why)}
    stopped = {SW_KEY: {"id": task, "status": "blocked", "outcome": outcome}}
    before = ST.evaluate(reg, {}, paused=paused, stopped=stopped).lines[0]
    held = {SW_KEY: {"state": "needs a person", "why": "config", "reason": why}}
    after = ST.evaluate(reg, {}, paused=paused, stopped=stopped, requeue=held).lines[0]
    assert before == after
    assert before.endswith("it is not started again on its own; retry it once the cause is "
                           "fixed.")


# ── the owner-facing items of a retry run ─────────────────────────────────
# ``--diagnose`` once said "Nothing is stuck" while a source read "needs
# repair"; stderr said
# "settle --retry" where the owner text said "status ... --retry"; the
# printed retry needed the assistant's session directory as the cwd; the
# estimate said "~1m" for 2 items in 11 parts that took 13 minutes.

import os  # noqa: E402
import shlex  # noqa: E402

from neptune_memory.backfill import diagnose as _DG  # noqa: E402

_START_LINE = ("Start or resume the run: ~/.local/bin/neptune-memory-backfill step --project "
               "<project_key>")
_REPAIR_EV = dict(covered=2, watermark=SHAS[1], counters={"malformed": 1, "uncovered": 1})


def test_diagnose_names_a_source_that_needs_a_repair_and_the_command_to_start(home,
                                                                                      capsys):
    deps = StatusDeps(_reg("pkg"), {"code:pkg": _ev(**_REPAIR_EV)}, run=_DRUN)
    assert _status(deps, "--diagnose") == 3
    cap = capsys.readouterr()
    got = _lines_after_run(cap.out)
    assert got == [
        "code:pkg needs a repair: it has 1 saved record that could not be read back, so "
        "some of its items do not count as read. Reading it again may fix this; to do that "
        "now, run the start command below. If this line is still here after that run, ask "
        "the person who looks after the backfill.",
        "1 of 1 sources need a person; 0 are done and 0 are still reading.",
        _START_LINE], got
    assert all(owner_text_ok(x) for x in got)
    assert not any(x.startswith("Nothing is stuck") for x in got)
    assert "[bf2-diagnose] cause=needs-repair task=None" in cap.err
    assert ("[bf2-diagnose] start: ~/.local/bin/neptune-memory-backfill step --scope "
            "S-0000abcdef12") in cap.err.splitlines()


def test_the_11_16_shape_never_reads_nothing_is_stuck(home, capsys):
    """Four sources, three done and one in "needs repair" (10:56Z)."""
    deps = StatusDeps(_reg("pkg", "two", "three", "four"),
                      {"code:pkg": _ev(**_REPAIR_EV), "code:two": _ev(), "code:three": _ev(),
                       "code:four": _ev()}, run=_DRUN)
    assert _status(deps, "--diagnose") == 3
    got = _lines_after_run(capsys.readouterr().out)
    assert got[0].startswith("code:pkg needs a repair: ")
    assert got[1] == "1 of 4 sources need a person; 3 are done and 0 are still reading."
    assert got[-1] == _START_LINE and not any("Nothing is stuck" in x for x in got)


def test_diagnose_names_a_source_whose_run_was_stopped_by_hand(home, capsys):
    deps = StatusDeps(_reg("pkg"), {"code:pkg": _ev(covered=1, watermark=SHAS[0])}, run=_DRUN)
    deps.revoked = lambda run: {"code:pkg": {"by": "jdoe", "at": "2026-11-16T10:00:00Z",
                                             "why": "stopped to test the retry"}}
    assert _status(deps, "--diagnose") == 3
    got = _lines_after_run(capsys.readouterr().out)
    assert got[0] == ("code:pkg's last run was stopped by hand, so nothing is reading it. To "
                      "start a new run, run the start command below.")
    assert got[-1] == _START_LINE and all(owner_text_ok(x) for x in got)


@pytest.mark.parametrize("state", ["needs repair", "revoked", "needs migration",
                                   "a state added later"])
def test_nothing_is_stuck_only_when_every_source_is_done_or_moving(state):
    """A state with no cause line is counted as waiting for a person, never
    hidden behind "Nothing is stuck" (the guard below the cause table)."""
    rows = [{"source_key": "code:a", "state": "done", "verdict": "done"},
            {"source_key": "code:b", "state": state, "verdict": "incomplete"}]
    line = _DG.counts_line(ST.Report("incomplete", 3, rows, []), 0)
    assert not line.startswith("Nothing is stuck") and owner_text_ok(line), line
    moving = [dict(r, state=s) for r, s in zip(rows, ("done", "reading"))]
    assert _DG.counts_line(ST.Report("incomplete", 3, moving, []), 0).startswith(
        "Nothing is stuck")


@pytest.mark.parametrize("counters,words", [
    # Counted per saved record, not per item.
    ({"malformed": 3}, "it has 3 saved records that could not be read back, so some of its "
                       "items do not count as read"),
    ({"duplicate_ids": 1, "clobbered_sources": 2},
     "it has 1 record saved twice and 2 records another run wrote over, so some of its items "
     "do not count as read"),
    ({}, "it has saved records that could not be checked, so some of its items do not count "
         "as read"),
])
def test_the_repair_cause_names_each_counter_in_plain_words(counters, words):
    assert _DG.repair_words(counters) == words
    line = _DG.render("needs-repair", source="github:github.com/example/repo", reason=words)
    assert owner_text_ok(line) and not _DG._PLACEHOLDER.search(line)


def test_the_operator_line_names_the_same_retry_verb_as_the_owner_line(home, capsys):
    """stderr ``next:`` and the owner's "Retry it:" both say ``status --retry``."""
    deps = _FailedStepDeps(_reg("pkg"), {"code:pkg": _ev(covered=1, watermark=None)},
                      run={"key": "initial", "id": "https://g.example/scope/S-run"})
    _status(deps)
    cap = capsys.readouterr()
    (err,) = [l for l in cap.err.splitlines() if l.startswith("[bf2-status] code:pkg:")]
    (owner,) = [l for l in cap.out.splitlines() if "Retry it: " in l]
    nxt = err.split("next: ", 1)[1].split()
    cmd = shlex.split(owner.split("Retry it: ", 1)[1].split(";", 1)[0])
    assert nxt[0] == cmd[1] == "status" and nxt[1] == "--retry" and "--retry" in cmd
    assert "settle" not in err


class _OwnerTerminalDeps(_RetryStatusDeps):
    """``status --retry`` from the owner's terminal: the project's newest run
    was handed out by the assistant session ``sid`` (``dispatchedBy``)."""

    def __init__(self, rows, sessions):
        super().__init__(rows)
        self.sessions, self.on_session = sessions, []

    def read(self, cypher, params):
        # getattr: the same row runs on a tree without DISPATCHERS.
        if cypher == getattr(ST, "DISPATCHERS", None):
            assert params == {"run": "r1"}
            return [{"session": f"https://g.example/session/{s}", "at": "2026-11-12T09:39:10Z"}
                    for s in self.sessions]
        return super().read(cypher, params)

    def submit(self, tid):
        # The session the write would carry, as a short id: the pin, else the
        # cwd file. Not graph._get_session_id(): its full IRI needs the graph
        # endpoint, which a CI host may not have (RuntimeError, exit 1).
        from neptune_memory import graph
        from neptune_memory.session_identity import read_session_id
        self.on_session.append(graph._session_pinned or read_session_id())
        return super().submit(tid)


def _session_dir(home, sid, *, value=None):
    """The KiroCrew shim's run directory for ``sid`` under the app's data dir."""
    state = home / ".kiro/crew/apps/neptune-memory/data/mcp-run" / sid / "neptune-memory-state"
    state.mkdir(parents=True)
    os.chmod(state, 0o700)
    f = state / "session-id"
    f.write_text(f"session/{value or sid}\n")
    os.chmod(f, 0o600)
    return state.parent


@pytest.fixture
def _no_session(monkeypatch):
    from neptune_memory import graph
    from neptune_memory import session_identity as _si
    monkeypatch.setattr(graph, "_session_pinned", None)
    monkeypatch.setattr(graph, "_session_id_cached", graph._SESSION_UNRESOLVED)
    monkeypatch.setattr(_si, "_pinned", None)
    # A session IRI is built on the graph endpoint (graph._iri); a set one
    # keeps graph._get_client() (a real describe call) out of the row, which
    # a CI host refuses.
    monkeypatch.setattr(graph, "_endpoint", "https://g.example")
    return graph


def _printed_retry(project="example-project", key="code:a") -> list:
    """The argv of the "Retry it:" command ``status`` prints under a paused source."""
    row = {"source_key": key, "state": "blocked", "blocked_task": "T-0000000000f1"}
    (line,) = ST.command_lines(row, None, project)
    cmd = shlex.split(line.split("Retry it: ", 1)[1].split(";", 1)[0])
    assert cmd[0] == "~/.local/bin/neptune-memory-backfill", cmd
    return cmd[1:]


def _run_printed(argv, deps):
    from neptune_memory.backfill import selection
    handlers = {"status": lambda ctx: ST.handler(ctx, deps=deps)}
    q = lambda c, p=None, **k: [{"id": SCOPE, "labels": [  # noqa: E731
        "http://aws.amazon.com/neptune/memory/vocab#Project"]}]
    orig = selection.resolve
    selection.resolve = lambda key, query, **kw: "S-0000abcdef12"
    try:
        return cli.main(argv, environ={"NEPTUNE_GRAPH_ID": "g-x"}, handlers=handlers, query=q)
    finally:
        selection.resolve = orig


def test_the_printed_retry_command_works_from_an_unrelated_directory(
        home, tmp_path, capsys, monkeypatch, _no_session):
    """A retry once had to cd into data/mcp-run/<session>; the command as
    printed, run from another directory, records the retry on the project's
    assistant session and clears the pin after."""
    sid = "s-0000aa637f92"
    _session_dir(home, sid)
    elsewhere = tmp_path / "an-unrelated-dir"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    rows = [_row("work", "code:a", "blocked", 1), _row("gate", "code:a", "blocked", 2)]
    d = _OwnerTerminalDeps(rows, ["s-0000000000f0", sid])
    assert _run_printed(_printed_retry(), d) == cli.OK
    cap = capsys.readouterr()
    assert cap.out.strip() == "code:a will be read again: 2 of its steps were started again."
    assert d.on_session == [sid] * 2
    assert [w[0] for w in d.writes] == ["TaskUpdate", "Submit", "TaskUpdate", "Submit"]
    assert f"assistant session {sid}" in cap.err and "has to be run from" not in cap.out
    assert _no_session._session_pinned is None  # the pin is cleared after the verb


@pytest.mark.parametrize("shape", ["absent", "other-id", "symlink", "loose-mode"])
def test_a_session_directory_that_is_not_the_projects_own_is_never_used(
        shape, home, tmp_path, capsys, monkeypatch, _no_session):
    sid = "s-0000aa637f92"
    root = home / ".kiro/crew/apps/neptune-memory/data/mcp-run"
    if shape == "other-id":
        _session_dir(home, sid, value="s-bbbbbbbbbbbb")
    elif shape == "symlink":
        real = _session_dir(home, "s-cccccccccccc", value=sid)
        (root / sid).symlink_to(real)
    elif shape == "loose-mode":
        os.chmod(_session_dir(home, sid) / "neptune-memory-state" / "session-id", 0o666)
    monkeypatch.chdir(tmp_path)
    d = _OwnerTerminalDeps([_row("work", "code:a", "blocked", 1)], [sid])
    assert _run_printed(_printed_retry(), d) == cli.ERROR
    out = capsys.readouterr().out.strip()
    assert out == ST.NO_PROJECT_SESSION and owner_text_ok(out) and d.writes == []


def test_a_session_file_in_the_current_directory_still_wins(home, tmp_path, capsys,
                                                                 monkeypatch, _no_session):
    """The chat's own session (cwd file) is used as before; no graph read for
    the project's sessions."""
    mine = "s-0000abcdef12"
    here = _session_dir(home, mine).parent.parent / "chat"
    (here / "neptune-memory-state").mkdir(parents=True)
    os.chmod(here / "neptune-memory-state", 0o700)
    (here / "neptune-memory-state" / "session-id").write_text(f"session/{mine}\n")
    os.chmod(here / "neptune-memory-state" / "session-id", 0o600)
    monkeypatch.chdir(here)

    class _NoLookup(_OwnerTerminalDeps):
        def read(self, cypher, params):
            assert cypher != ST.DISPATCHERS, "looked for the project's session"
            return super().read(cypher, params)
    d = _NoLookup([_row("work", "code:a", "blocked", 1)], ["s-4aa637f92269"])
    assert _run_printed(_printed_retry(), d) == cli.OK
    assert d.on_session == [mine]


# The estimate by part: a github rate of 44.7 s per item learned from 168
# items, 2 items in 10 + 1 parts, 13m04s of wall clock.
_LEARNED_PARTS = {"github": {"s_per_unit": 44.7, "units": 168, "seconds": 7509.6, "samples": 5}}
_PT = "github:github.com/example/repo"


def test_a_split_items_estimate_counted_by_part_is_not_about_a_minute():
    (row,) = ST.estimate([(_PT, 2, 0, (11, True))], learned=_LEARNED_PARTS,
                         workers=1)["sources"]
    assert row["line"] == (f"{_PT}: 2 items in 11 parts, ~8m of reading if nothing stops it, "
                           "at 44.7 s per part (github, learned from 168 items on this computer, "
                           "each counted as one part)")
    assert row["seconds"] == pytest.approx(11 * 44.7) and row["parts"] == 11
    assert "~1m" not in row["line"] and owner_text_ok(row["line"])
    (about,) = ST.estimate([(_PT, 20, 4, (40, False))], learned=_LEARNED_PARTS,
                           workers=1)["sources"]
    assert about["line"].startswith(f"{_PT}: 16 of 20 items left, in about 40 parts, ")


def test_a_rate_learned_by_part_is_used_and_named():
    learned = {"github": dict(_LEARNED_PARTS["github"], s_per_part=60.0, parts=300)}
    (row,) = ST.estimate([(_PT, 2, 0, (11, True))], learned=learned, workers=1)["sources"]
    assert row["line"].endswith("~11m of reading if nothing stops it, at 60.0 s per part "
                                "(github, learned from 300 parts on this computer)")
    assert row["s_per_part"] == 60.0


def test_an_estimate_without_parts_says_so_for_a_family_read_in_parts():
    est = ST.estimate([(_PT, 2, 0)], learned=_LEARNED_PARTS, workers=1)
    assert ST.PARTS_UNKNOWN in est["total"]["line"] and owner_text_ok(est["total"]["line"])
    assert "parts" not in est["sources"][0]  # the documented --json row is unchanged
    code = ST.estimate([("code:pkg", 3, 0)], learned={}, workers=1)
    assert ST.PARTS_UNKNOWN not in code["total"]["line"]


def test_status_counts_the_parts_a_live_reading_step_reports(home, capsys):
    """The work task's heartbeat carries ``parts=`` once it has fetched items."""
    run = {"key": "initial", "id": "https://g.example/scope/S-run", "started": _iso_ago(600)}
    d = _EstDeps(_reg("pkg"), {"code:pkg": _est_ev(20, covered=4)}, run=run)
    hb = f"[running] host=h v=1 4/20 t0={_iso_ago(500)} pg=1 parts=~40 done={_iso_ago(30)}"
    d._run_tasks = lambda r: [{"id": WORK_T, "title": "backfill-v2 work: code:pkg",
                               "status": _VOCAB_STATUS + "active", "outcome": hb,
                               "modified": _iso_ago(20)}]
    assert _status(d) == 3
    (line,) = [l for l in _lines_after_run(capsys.readouterr().out) if l.startswith("code:pkg")]
    assert "; 16 left, in about 40 parts, ~16m of reading if nothing stops it, at 24.7 s per " \
           "part (code, measured, each counted as one part)" in line, line
    assert owner_text_ok(line)


@pytest.mark.parametrize("text,want", [("parts=11", (11, True)), ("parts=~40", (40, False)),
                                       ("parts=x", None), ("parts=-1", None), ("", None)])
def test_the_heartbeat_parts_field(text, want):
    hb = dict(ST._HB_FIELD.findall(f"[running] host=h v=1 1/2 t0=x {text}"))
    assert ST.hb_parts(hb) == want


def test_the_rates_file_keeps_parts_and_gives_a_rate_per_part(home):
    L.record_rate("github", 168, 168 * 44.7)  # an older sample: no parts
    assert "s_per_part" not in L.read_rates()["github"]
    L.record_rate("github", 2, 784.0, parts=11)
    got = L.read_rates()["github"]
    assert got["parts"] == 11 and got["s_per_part"] == pytest.approx(784.0 / 11)
    assert got["units"] == 170  # the item rate is over every sample, as before
    L.record_rate("github", 3, 30.0, parts=2)  # fewer parts than items: not a count
    assert L.read_rates()["github"]["parts"] == 11


def test_json_estimate_rows_add_the_parts_keys_only_when_the_parts_are_known(home,
                                                                                   capsys):
    """The documented key set plus parts, parts_exact and
    s_per_part (types pinned) on a live source that reports its parts."""
    run = {"key": "initial", "id": "https://g.example/scope/S-run", "started": _iso_ago(600)}
    d = _EstDeps(_reg("pkg", "two"), {"code:pkg": _est_ev(20, covered=4),
                                      "code:two": _est_ev(5, root="two")}, run=run)
    hb = f"[running] host=h v=1 4/20 t0={_iso_ago(500)} pg=1 parts=40"
    d._run_tasks = lambda r: [{"id": WORK_T, "title": "backfill-v2 work: code:pkg",
                               "status": _VOCAB_STATUS + "active", "outcome": hb,
                               "modified": _iso_ago(20)}]
    assert _status(d, "--json") == 3
    rows = {r["source_key"]: r for r in json.loads(capsys.readouterr().out)["estimate"]["sources"]}
    live, other = rows["code:pkg"], rows["code:two"]
    # clock_s_per_unit: a covered row of a started run.
    assert set(live) - {"clock_s_per_unit"} == set(_ROW_TYPES) | {"parts", "parts_exact",
                                                                 "s_per_part"}
    assert (type(live["parts"]), type(live["parts_exact"]), type(live["s_per_part"])) == \
        (int, bool, float)
    assert (live["parts"], live["parts_exact"]) == (40, True)
    assert live["seconds"] == pytest.approx(40 * live["s_per_part"])
    assert set(other) == set(_ROW_TYPES)


# ── one directory of local files per graph ────────────────────────────────

import os  # noqa: E402

HEX7 = "0000abcdef12"


def _graph(monkeypatch, graph, endpoint=None):
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", graph)
    if endpoint is None:
        monkeypatch.delenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", raising=False)
    else:
        monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", endpoint)


def _data(home):
    return home / ".local/share/neptune-memory"


def _plant_flat(home, graph_id="g-a", key="proxy-b"):
    """The older flat files of one project (status bound to ``graph_id``,
    or to none when it is None)."""
    root = _data(home)
    for d in ("backfill-status", "backfill-requeue", "backfill-notify", "backfill-selection"):
        (root / d).mkdir(parents=True, exist_ok=True)
    doc = {"project_key": key, "verdict": "incomplete"}
    if graph_id is not None:
        doc["graph_id"] = graph_id
    files = {
        f"backfill-status/{HEX7}.json": json.dumps(doc),
        f"backfill-requeue/{HEX7}.json": json.dumps({"v": 1, "tasks": {"t": {"touched": 1}}}),
        f"backfill-notify/{HEX7}.jsonl": json.dumps({"event": "notify", "text": "old"}) + "\n",
        f"backfill-notify/{HEX7}.sent.json": json.dumps({"k": "2026-11-17"}),
        f"backfill-selection/{key}.json": json.dumps(
            {"project_key": key, "scope_id": f"S-{HEX7}", "graph_id": graph_id or ""}),
    }
    for rel, text in files.items():
        (root / rel).write_text(text)
    return {rel: (root / rel).read_bytes() for rel in files}


def test_graph_key_is_the_dispatch_partition_name(home, monkeypatch):
    """The key is the graph id; none with no graph;
    with an endpoint too (it was ``dispatch.partition_name``, ``<host>_<port>``,
    which is now :func:`alias_key`, the directory the files move from)."""
    from neptune_memory import dispatch
    from neptune_memory.backfill import notify as N
    assert N.graph_key({}) is None and N.graph_key({"NEPTUNE_GRAPH_ID": " "}) is None
    assert N.graph_key({"NEPTUNE_GRAPH_ID": "g-a"}) == "g-a"
    env = {"NEPTUNE_GRAPH_ID": "local", "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://localhost:8192"}
    assert N.graph_key(env) == "local"
    assert N.alias_key(env) == "localhost_8192" == dispatch.partition_name(env)
    for bad in ("a/b", "..", "a\\b"):
        with pytest.raises(ValueError):
            N.graph_key({"NEPTUNE_GRAPH_ID": bad})
    _graph(monkeypatch, "g-zz")
    assert dispatch._dispatch_root().name == N.graph_key() == "g-zz"
    assert L.path(SCOPE) == _data(home) / "backfill-status" / "g-zz" / f"{HEX7}.json"
    monkeypatch.delenv("NEPTUNE_GRAPH_ID")
    assert L.path(SCOPE) == _data(home) / "backfill-status" / f"{HEX7}.json"


def test_two_graphs_keep_separate_local_files(home, monkeypatch):
    """Register/status/pause on graph A never shows on graph B, and B's own
    writes leave A's files byte for byte."""
    from neptune_memory.backfill import notify as N
    from neptune_memory.backfill import requeue as RQ
    from neptune_memory.backfill import selection as SEL
    _graph(monkeypatch, "g-a")
    L.update(SCOPE, project_key="proxy-b", verdict="incomplete")
    L.set_paused(SCOPE, {"at": "t", "reason": "r"})
    L.record_attempt(SCOPE, verb="status", code=0, reason="ok")
    with RQ.ledger(SCOPE) as doc:
        doc["tasks"]["task/T-1"] = {"touched": time.time()}
    SEL.write("proxy-b", SCOPE)
    N.notify_local(SCOPE, "started", project="proxy-b", n=1)
    # The status file's lock sidecar holds no data: it is
    # empty and is checked here, not counted among A's files.
    locks = [p for p in _data(home).rglob("*.json.lock") if "/g-a/" in str(p)]
    assert [(p.name, p.stat().st_size) for p in locks] == [("0000abcdef12.json.lock", 0)]
    a_files = sorted(p for p in _data(home).rglob("*") if p.is_file() and "/g-a/" in str(p)
                     and p not in locks)
    a_bytes = {p: p.read_bytes() for p in a_files}
    assert len(a_files) == 5, a_files
    _graph(monkeypatch, "g-b")
    assert L.read(SCOPE) is None and L.paused(SCOPE) is None
    assert RQ.read_ledger(SCOPE)["tasks"] == {}
    assert SEL.read("proxy-b") is None
    L.update(SCOPE, project_key="proxy-b", verdict="done")
    SEL.write("proxy-b", SCOPE)
    assert L.read(SCOPE)["graph_id"] == "g-b" and L.read(SCOPE)["verdict"] == "done"
    assert {p: p.read_bytes() for p in a_files} == a_bytes
    _graph(monkeypatch, "g-a")
    assert L.read(SCOPE)["graph_id"] == "g-a" and L.paused(SCOPE) == {"at": "t", "reason": "r"}


def test_a_flat_file_of_this_graph_moves_on_first_use_and_again_is_a_no_op(home, monkeypatch):
    """An older flat status file bound to this graph moves (link then
    unlink: the same inode, nothing copied) with its ledger, outbox, daily
    marker and selection; a second use moves nothing."""
    from neptune_memory.backfill import notify as N
    from neptune_memory.backfill import requeue as RQ
    from neptune_memory.backfill import selection as SEL
    before = _plant_flat(home, "g-a")
    root = _data(home)
    inodes = {rel: (root / rel).stat().st_ino for rel in before}
    _graph(monkeypatch, "g-a")
    assert L.read(SCOPE)["verdict"] == "incomplete"
    assert SEL.read("proxy-b") == f"S-{HEX7}"
    for rel, data in before.items():
        sub, name = rel.split("/")
        new = root / sub / "g-a" / name
        assert not (root / rel).exists() and new.read_bytes() == data, rel
        assert new.stat().st_ino == inodes[rel], rel
    assert N.read_moved(root / "backfill-notify") == {f"{HEX7}.jsonl": f"g-a/{HEX7}.jsonl"}
    assert L.adopt_legacy(SCOPE) == []
    assert RQ.read_ledger(SCOPE)["tasks"] == {"t": {"touched": 1}}
    assert sorted(p.name for p in (root / "backfill-status").iterdir()) == ["g-a"]


def test_a_flat_file_of_another_graph_stays(home, monkeypatch):
    """Graph B does not see, move or change a flat project bound to graph A;
    A later moves it; B's own files are separate."""
    from neptune_memory.backfill import requeue as RQ
    from neptune_memory.backfill import selection as SEL
    before = _plant_flat(home, "g-a")
    root = _data(home)
    _graph(monkeypatch, "g-b")
    assert L.read(SCOPE) is None and L.adopt_legacy(SCOPE) == []
    assert RQ.read_ledger(SCOPE)["tasks"] == {} and SEL.read("proxy-b") is None
    L.update(SCOPE, verdict="mine")
    assert {rel: (root / rel).read_bytes() for rel in before} == before
    assert RQ.Deps().projects() == [f"scope/S-{HEX7}"]  # B's own subdir file
    _graph(monkeypatch, "g-a")
    assert L.read(SCOPE)["verdict"] == "incomplete"
    assert not (root / f"backfill-status/{HEX7}.json").exists()
    _graph(monkeypatch, "g-b")
    assert L.read(SCOPE)["verdict"] == "mine"


def test_an_unbound_flat_file_goes_to_the_first_graph_that_uses_it(home, monkeypatch):
    """A flat file written with no graph set belongs to none: the first graph
    to use it takes it, and a second graph then sees nothing of it."""
    _plant_flat(home, None)
    _graph(monkeypatch, "g-a")
    assert L.read(SCOPE)["verdict"] == "incomplete"
    _graph(monkeypatch, "g-b")
    assert L.read(SCOPE) is None and L.adopt_legacy(SCOPE) == []


def test_remnants_with_no_flat_status_stay_when_another_graph_holds_the_project(
        home, monkeypatch):
    """A flat ledger or outbox with no flat status file moves only when no
    other graph's directory holds the project's status file."""
    root = _data(home)
    _graph(monkeypatch, "g-a")
    L.update(SCOPE, verdict="a")
    (root / "backfill-requeue").mkdir(parents=True, exist_ok=True)
    flat = root / f"backfill-requeue/{HEX7}.json"
    flat.write_text("{}")
    _graph(monkeypatch, "g-b")
    assert L.adopt_legacy(SCOPE) == [] and flat.exists()
    _graph(monkeypatch, "g-a")
    assert L.adopt_legacy(SCOPE) == [root / f"backfill-requeue/g-a/{HEX7}.json"]


def test_a_move_never_overwrites_and_finishes_an_interrupted_one(home, monkeypatch):
    """A graph directory that already holds another file keeps it and the
    flat one stays; a link left by an interrupted move is completed."""
    _plant_flat(home, "g-a")
    root = _data(home)
    _graph(monkeypatch, "g-a")
    keep = root / f"backfill-status/g-a/{HEX7}.json"
    keep.parent.mkdir(parents=True)
    keep.write_text(json.dumps({"graph_id": "g-a", "verdict": "newer"}))
    flat_ledger = root / f"backfill-requeue/{HEX7}.json"
    os.makedirs(root / "backfill-requeue/g-a")
    os.link(flat_ledger, root / f"backfill-requeue/g-a/{HEX7}.json")  # the interrupted move
    assert L.read(SCOPE)["verdict"] == "newer"
    assert json.loads((root / f"backfill-status/{HEX7}.json").read_text())["verdict"] == "incomplete"
    assert not flat_ledger.exists()
    assert (root / f"backfill-requeue/g-a/{HEX7}.json").exists()


def test_the_sweep_lists_only_this_graphs_projects(home, monkeypatch):
    """The requeue sweep's project list: this graph's directory, after moving
    this graph's flat files in; another graph's flat project is not listed."""
    from neptune_memory.backfill import requeue as RQ
    _plant_flat(home, "g-b")
    other = "https://g.example/scope/S-000089abcdef"
    _graph(monkeypatch, "g-a")
    L.update(other, verdict="x")
    assert RQ.Deps().projects() == ["scope/S-000089abcdef"]
    _graph(monkeypatch, "g-b")
    assert RQ.Deps().projects() == [f"scope/S-{HEX7}"]
    assert (_data(home) / f"backfill-status/g-b/{HEX7}.json").exists()


def test_selection_legacy_rule(home, monkeypatch):
    """A flat selection file moves to the graph it names, or to the first graph
    when it names none; one of another graph stays and is not read."""
    from neptune_memory.backfill import selection as SEL
    root = _data(home)
    _plant_flat(home, "g-a")
    _graph(monkeypatch, "g-b")
    assert SEL.read("proxy-b") is None and (root / "backfill-selection/proxy-b.json").exists()
    _graph(monkeypatch, "g-a")
    assert SEL.read("proxy-b") == f"S-{HEX7}"
    assert (root / "backfill-selection/g-a/proxy-b.json").exists()
    (root / "backfill-selection/other-key.json").write_text(json.dumps(
        {"project_key": "other-key", "scope_id": f"S-{HEX7}", "graph_id": ""}))
    _graph(monkeypatch, "g-b")
    assert SEL.read("other-key") == f"S-{HEX7}"
    assert (root / "backfill-selection/g-b/other-key.json").exists()


def test_a_move_the_file_system_refuses_leaves_the_flat_file_in_use(home, monkeypatch):
    """No hard links (EPERM): nothing moves, the outbox record is dropped,
    and the flat files stay this graph's files (read, written, swept), so a
    paused project stays paused."""
    from neptune_memory.backfill import notify as N
    from neptune_memory.backfill import requeue as RQ
    _plant_flat(home, "g-a")
    root = _data(home)
    _graph(monkeypatch, "g-a")

    def no_link(*_a, **_k):
        raise PermissionError(1, "no hard links")

    monkeypatch.setattr(os, "link", no_link)
    assert L.read(SCOPE)["verdict"] == "incomplete"
    assert L.path(SCOPE) == root / f"backfill-status/{HEX7}.json"
    L.set_paused(SCOPE, {"at": "t", "reason": "r"})
    assert json.loads((root / f"backfill-status/{HEX7}.json").read_text())["paused"]["reason"] == "r"
    assert RQ.read_ledger(SCOPE)["tasks"] == {"t": {"touched": 1}}
    assert RQ.Deps().projects() == [f"scope/S-{HEX7}"]
    assert N.read_moved(root / "backfill-notify") == {}
    assert N.notify_local(SCOPE, "started", project="proxy-b", n=1) is True
    assert list((root / "backfill-status").rglob(f"g-a/{HEX7}.json")) == []
    assert (root / f"backfill-notify/{HEX7}.jsonl").exists()


def test_a_file_another_process_moved_first_counts_as_moved(home, monkeypatch):
    """A second mover on the same graph (the executor and the sweep) moves the
    file between this one's lstat and link: no error, the file is moved once."""
    from neptune_memory.backfill import notify as N
    _plant_flat(home, "g-a")
    root = _data(home)
    _graph(monkeypatch, "g-a")
    real = os.link

    def raced(src, dst, **kw):
        real(src, dst, **kw)
        os.unlink(src)  # the other process finished first
        raise FileNotFoundError(2, "gone", str(src))

    monkeypatch.setattr(os, "link", raced)
    assert L.read(SCOPE)["verdict"] == "incomplete"
    assert sorted(p.name for p in (root / "backfill-status").iterdir()) == ["g-a"]
    assert N.read_moved(root / "backfill-notify") == {f"{HEX7}.jsonl": f"g-a/{HEX7}.jsonl"}
    one = root / "backfill-status/one.json"
    one.write_text("{}")
    assert N._move(one, root / "backfill-status/g-a/one.json") is True


def test_a_symlinked_graph_directory_is_refused_and_the_flat_file_kept(home, monkeypatch):
    """A symlink planted as this graph's directory is never followed: the move
    is refused, the flat file is still the one read and written."""
    _plant_flat(home, "g-a")
    root = _data(home)
    elsewhere = home / "elsewhere"
    elsewhere.mkdir()
    (root / "backfill-status/g-a").symlink_to(elsewhere)
    _graph(monkeypatch, "g-a")
    assert L.read(SCOPE)["verdict"] == "incomplete"
    L.update(SCOPE, verdict="done")
    assert json.loads((root / f"backfill-status/{HEX7}.json").read_text())["verdict"] == "done"
    assert list(elsewhere.iterdir()) == []


def test_reads_refuse_a_symlinked_data_dir(home, monkeypatch):
    """A read refuses every symlinked directory from ``neptune-memory`` down,
    the extra graph level included (as the writer does)."""
    real = home / "real"
    (real / "backfill-status/g-a").mkdir(parents=True)
    (real / f"backfill-status/g-a/{HEX7}.json").write_text(json.dumps({"verdict": "planted"}))
    (home / ".local/share").mkdir(parents=True)
    (home / ".local/share/neptune-memory").symlink_to(real)
    _graph(monkeypatch, "g-a")
    assert L._read_json(_data(home) / f"backfill-status/g-a/{HEX7}.json") is None


def test_an_outbox_another_process_moved_keeps_its_move_record(home, monkeypatch):
    """This process finds the flat outbox gone when it looks (the other mover
    took it whole): its move reports nothing moved, and the record the other
    mover relies on stays."""
    from neptune_memory.backfill import notify as N
    _plant_flat(home, "g-a")
    root = _data(home)
    _graph(monkeypatch, "g-a")
    real = N._move

    def other_first(src, dst):
        if src.name.endswith(".jsonl"):
            os.link(src, dst)
            os.unlink(src)
            return False  # what _move returns when src is gone at its lstat
        return real(src, dst)

    monkeypatch.setattr(N, "_move", other_first)
    N.adopt_outbox(root, HEX7, "g-a")
    assert N.read_moved(root / "backfill-notify") == {f"{HEX7}.jsonl": f"g-a/{HEX7}.jsonl"}


def test_the_sweep_lists_nothing_for_a_graph_with_no_safe_directory_name(home, monkeypatch,
                                                                              capsys):
    """A graph id dispatch accepts but no safe directory name holds (a space):
    the sweep lists no project, rather than raising or reading flat files."""
    from neptune_memory.backfill import requeue as RQ
    _plant_flat(home, None)
    _graph(monkeypatch, "bad id")
    assert RQ.Deps().projects() == []
    assert "no local files swept" in capsys.readouterr().err
    assert (_data(home) / f"backfill-status/{HEX7}.json").exists()


def test_an_ipv6_endpoint_names_a_graph_directory(home, monkeypatch):
    """``http://[::1]:8182`` gives dispatch's ``::1_8182``; the local files of
    older versions took the same name (the directory they move from,
    :func:`alias_key`; the key is the graph id)."""
    from neptune_memory import dispatch
    from neptune_memory.backfill import notify as N
    env = {"NEPTUNE_GRAPH_ID": "local", "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://[::1]:8182"}
    assert N.alias_key(env) == "::1_8182" == dispatch.partition_name(env)
    assert N.graph_key(env) == "local"


def test_a_file_replaced_during_its_move_is_kept(home, monkeypatch):
    """A writer replaces the flat file between the link and the unlink (a
    process of an older version still running): its new file is not deleted."""
    from neptune_memory.backfill import notify as N
    root = _data(home)
    (root / "backfill-status").mkdir(parents=True)
    src, dst = root / "backfill-status/x.json", root / "backfill-status/g-a/x.json"
    src.write_text("old")
    real = os.link

    def link_then_replace(a, b, **kw):
        real(a, b, **kw)
        tmp = root / "backfill-status/x.json.tmp"
        tmp.write_text("new")
        os.replace(tmp, a)

    monkeypatch.setattr(os, "link", link_then_replace)
    assert N._move(src, dst) is True
    assert dst.read_text() == "old" and src.read_text() == "new"


def test_the_status_file_stays_flat_while_its_outbox_cannot_move(home, monkeypatch):
    """A refused outbox move (a symlinked graph outbox dir) keeps the flat
    status file too, so another graph's hook still sees whose outbox it is."""
    from neptune_memory.backfill import notify as N
    _plant_flat(home, "g-a")
    root = _data(home)
    elsewhere = home / "elsewhere"
    elsewhere.mkdir()
    (root / "backfill-notify/g-a").symlink_to(elsewhere)
    _graph(monkeypatch, "g-a")
    assert L.read(SCOPE)["verdict"] == "incomplete"
    assert (root / f"backfill-status/{HEX7}.json").exists()
    assert (root / f"backfill-notify/{HEX7}.jsonl").exists() and list(elsewhere.iterdir()) == []
    texts = [ev["text"] for _n, _e, ev in N.unread(root / "backfill-notify", {}, "g-b", "g-b") if ev]
    assert texts == []


def test_the_sweep_leaves_an_unbound_flat_project_to_an_owner_verb(home, monkeypatch):
    """A flat project bound to no graph is not claimed by a supervisor's
    sweep tick; the owner's next verb on a graph takes it."""
    from neptune_memory.backfill import requeue as RQ
    _plant_flat(home, None)
    _graph(monkeypatch, "g-a")
    assert RQ.Deps().projects() == []
    assert (_data(home) / f"backfill-status/{HEX7}.json").exists()
    assert L.read(SCOPE)["verdict"] == "incomplete"
    assert RQ.Deps().projects() == [f"scope/S-{HEX7}"]


def test_another_graph_does_not_finish_an_interrupted_move_of_an_unbound_project(
        home, monkeypatch):
    """Graph A's move of an unbound flat project stops after the outbox link
    (a kill): graph B moves nothing of it; A's next access finishes it."""
    from neptune_memory.backfill import notify as N
    _plant_flat(home, None)
    root = _data(home)
    _graph(monkeypatch, "g-a")
    box = root / f"backfill-notify/{HEX7}.jsonl"
    (root / "backfill-notify/g-a").mkdir()
    N.record_moved(root / "backfill-notify", box.name, f"g-a/{box.name}")
    os.link(box, root / f"backfill-notify/g-a/{box.name}")  # killed before the unlink
    _graph(monkeypatch, "g-b")
    assert L.adopt_legacy(SCOPE) == [] and L.read(SCOPE) is None
    assert N.read_moved(root / "backfill-notify") == {box.name: f"g-a/{box.name}"}
    assert not (root / "backfill-notify/g-b").exists()
    _graph(monkeypatch, "g-a")
    assert L.read(SCOPE)["verdict"] == "incomplete"
    assert not box.exists() and not (root / f"backfill-status/{HEX7}.json").exists()


@pytest.mark.parametrize("kill", ["record-only", "marker-moved", "ledger-moved"])
def test_each_sign_of_a_begun_move_keeps_an_unbound_project_with_its_graph(
        home, monkeypatch, kill):
    """Each kill point of graph A's move of an unbound project leaves one sign
    alone (the move record, A's daily marker, A's ledger): graph B moves nothing."""
    from neptune_memory.backfill import notify as N
    _plant_flat(home, None)
    root = _data(home)
    if kill == "record-only":
        N.record_moved(root / "backfill-notify", f"{HEX7}.jsonl", f"g-a/{HEX7}.jsonl")
    else:
        sub, name = (("backfill-notify", f"{HEX7}.sent.json") if kill == "marker-moved"
                     else ("backfill-requeue", f"{HEX7}.json"))
        (root / sub / "g-a").mkdir()
        os.rename(root / sub / name, root / sub / "g-a" / name)
    _graph(monkeypatch, "g-b")
    assert L.adopt_legacy(SCOPE) == [] and L.read(SCOPE) is None
    assert (root / f"backfill-status/{HEX7}.json").exists()


def test_a_move_that_fails_after_its_link_keeps_its_record(home, monkeypatch):
    """The unlink fails (EIO) after the link: the two names are one file, so
    the move record stays and the readers read the outbox once, under its new key."""
    import errno as _errno
    from neptune_memory.backfill import notify as N
    _plant_flat(home, "g-a")
    root = _data(home)
    _graph(monkeypatch, "g-a")
    real = os.unlink

    def eio(p, *a, **k):
        if str(p).endswith(".jsonl"):
            raise OSError(_errno.EIO, "I/O error", str(p))
        return real(p, *a, **k)

    monkeypatch.setattr(os, "unlink", eio)
    N.adopt_outbox(root, HEX7, "g-a")
    monkeypatch.setattr(os, "unlink", real)
    assert N.read_moved(root / "backfill-notify") == {f"{HEX7}.jsonl": f"g-a/{HEX7}.jsonl"}
    keys = [k for k, _p in N.boxes(root / "backfill-notify")]
    assert keys == [f"g-a/{HEX7}.jsonl"]


def test_an_outbox_recorded_as_moved_elsewhere_is_left_as_it_is(home, monkeypatch):
    """A flat outbox whose record names another graph's existing outbox is not
    moved and its record not replaced (two keys, or an older writer)."""
    from neptune_memory.backfill import notify as N
    _plant_flat(home, "g-b")
    root = _data(home)
    (root / "backfill-notify/g-a").mkdir()
    (root / f"backfill-notify/g-a/{HEX7}.jsonl").write_text("")
    N.record_moved(root / "backfill-notify", f"{HEX7}.jsonl", f"g-a/{HEX7}.jsonl")
    _graph(monkeypatch, "g-b")
    L.read(SCOPE)
    assert N.read_moved(root / "backfill-notify") == {f"{HEX7}.jsonl": f"g-a/{HEX7}.jsonl"}
    assert (root / f"backfill-notify/{HEX7}.jsonl").exists()
    assert not (root / f"backfill-notify/g-b/{HEX7}.jsonl").exists()


def test_a_refused_ledger_directory_does_not_stop_the_outbox_move(home, monkeypatch):
    """A symlinked graph ledger directory refuses the ledger move only: the
    outbox and status still move, the ledger stays flat and in use."""
    from neptune_memory.backfill import requeue as RQ
    _plant_flat(home, "g-a")
    root = _data(home)
    elsewhere = home / "elsewhere"
    elsewhere.mkdir()
    (root / "backfill-requeue/g-a").symlink_to(elsewhere)
    _graph(monkeypatch, "g-a")
    assert L.read(SCOPE)["verdict"] == "incomplete"
    assert (root / f"backfill-notify/g-a/{HEX7}.jsonl").exists()
    assert (root / f"backfill-status/g-a/{HEX7}.json").exists()
    assert RQ.ledger_path(SCOPE) == root / f"backfill-requeue/{HEX7}.json"
    assert RQ.read_ledger(SCOPE)["tasks"] == {"t": {"touched": 1}}
    assert list(elsewhere.iterdir()) == []


def test_the_graph_that_claimed_an_unbound_project_finishes_its_move(home, monkeypatch):
    """Graph A claims an unbound flat project and dies after its ledger move;
    graph B then uses the same project name (and writes its own status file):
    B takes nothing of A's, and A's next access finishes the move."""
    _plant_flat(home, None)
    root = _data(home)
    (root / "backfill-adopt").mkdir()
    (root / f"backfill-adopt/{HEX7}.claim").write_text("g-a")
    (root / "backfill-requeue/g-a").mkdir()
    os.rename(root / f"backfill-requeue/{HEX7}.json", root / f"backfill-requeue/g-a/{HEX7}.json")
    _graph(monkeypatch, "g-b")
    assert L.read(SCOPE) is None
    L.record_attempt(SCOPE, verb="status", code=1, reason="none")
    assert (root / f"backfill-status/g-b/{HEX7}.json").exists()
    assert (root / f"backfill-status/{HEX7}.json").exists()
    _graph(monkeypatch, "g-a")
    assert L.read(SCOPE)["verdict"] == "incomplete"
    assert not (root / f"backfill-status/{HEX7}.json").exists()
    assert (root / f"backfill-notify/g-a/{HEX7}.jsonl").exists()


def test_a_first_move_writes_the_claim(home, monkeypatch):
    """The first move of a scope's flat files records which graph took them."""
    _plant_flat(home, None)
    _graph(monkeypatch, "g-a")
    L.read(SCOPE)
    assert L.read_claim(_data(home), HEX7) == "g-a"


def test_an_endpoint_graph_moves_its_flat_files_under_its_partition_name(home, monkeypatch):
    """With an endpoint the binding is the graph id: a flat file bound to
    ``local`` moves to ``local/`` (the directory is the graph id's, not
    ``localhost_8182/`` as in an older version), and the same graph
    reached through another endpoint reads the same file."""
    _plant_flat(home, "local")
    root = _data(home)
    _graph(monkeypatch, "local", "http://localhost:8182")
    assert L.read(SCOPE)["verdict"] == "incomplete"
    assert (root / f"backfill-status/local/{HEX7}.json").exists()
    assert not (root / "backfill-status/localhost_8182").exists()
    _graph(monkeypatch, "local", "http://localhost:8192")
    assert L.read(SCOPE)["verdict"] == "incomplete"
    _graph(monkeypatch, "other", "http://localhost:8182")
    assert L.read(SCOPE) is None


# ── one folder per graph, with or without an endpoint ─────────────────────

ALIAS = "localhost_8182"


def _plant_alias(home, graph_id="local", key="proxy-b"):
    """One project's files as an older version wrote them for a process with
    ``NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:8182`` (the folder named
    ``<host>_<port>``)."""
    root = _data(home)
    doc = {"project_key": key, "verdict": "incomplete"}
    if graph_id is not None:
        doc["graph_id"] = graph_id
    files = {
        f"backfill-status/{ALIAS}/{HEX7}.json": json.dumps(doc),
        f"backfill-requeue/{ALIAS}/{HEX7}.json": json.dumps({"v": 1, "tasks": {"t": {"touched": 1}}}),
        f"backfill-notify/{ALIAS}/{HEX7}.jsonl": json.dumps({"event": "notify", "text": "old"}) + "\n",
        f"backfill-notify/{ALIAS}/{HEX7}.sent.json": json.dumps({"k": "2026-11-17"}),
        f"backfill-selection/{ALIAS}/{key}.json": json.dumps(
            {"project_key": key, "scope_id": f"S-{HEX7}", "graph_id": graph_id or ""}),
    }
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return {rel: (root / rel).read_bytes() for rel in files}


def test_the_endpoint_folder_moves_into_the_graph_ids_folder(home, monkeypatch):
    """Every file of the project (status, ledger, outbox, marker,
    selection) leaves ``localhost_8182/`` for ``local/`` on first use with the
    endpoint, byte for byte; without the endpoint the same graph then reads
    them from the same folder."""
    from neptune_memory.backfill import requeue as RQ
    from neptune_memory.backfill import selection as SEL
    planted = _plant_alias(home)
    root = _data(home)
    _graph(monkeypatch, "local", "http://localhost:8182")
    assert L.read(SCOPE)["verdict"] == "incomplete"
    assert SEL.read("proxy-b") == f"S-{HEX7}"
    for rel, data in planted.items():
        assert not (root / rel).exists(), rel
        assert (root / rel.replace(f"/{ALIAS}/", "/local/")).read_bytes() == data, rel
    _graph(monkeypatch, "local")
    assert L.read(SCOPE)["verdict"] == "incomplete"
    assert RQ.read_ledger(SCOPE)["tasks"] == {"t": {"touched": 1}}
    assert SEL.read("proxy-b") == f"S-{HEX7}"


def test_an_endpoint_folder_of_another_graph_stays(home, monkeypatch):
    """The endpoint folder's status file is bound to another graph reached
    through the same endpoint: nothing moves and nothing of it is read."""
    from neptune_memory.backfill import selection as SEL
    planted = _plant_alias(home, graph_id="g-other")
    root = _data(home)
    _graph(monkeypatch, "local", "http://localhost:8182")
    assert L.read(SCOPE) is None and SEL.read("proxy-b") is None
    for rel, data in planted.items():
        assert (root / rel).read_bytes() == data, rel
    assert L.adopt_legacy(SCOPE) == []


def test_the_sweep_lists_and_moves_an_endpoint_folder_project(home, monkeypatch):
    """The requeue sweep lists a project of this graph's endpoint folder and
    moves it; one bound to another graph is not listed."""
    from neptune_memory.backfill import requeue as RQ
    _plant_alias(home)
    _graph(monkeypatch, "local", "http://localhost:8182")
    assert RQ.Deps().projects() == [f"scope/S-{HEX7}"]
    assert (_data(home) / f"backfill-status/local/{HEX7}.json").exists()
    assert not (_data(home) / f"backfill-status/{ALIAS}/{HEX7}.json").exists()
    _graph(monkeypatch, "g-other", "http://localhost:8182")
    assert RQ.Deps().projects() == []


def test_the_sweep_does_not_list_another_graphs_endpoint_folder_project(home, monkeypatch):
    """An endpoint-folder project bound to another graph behind
    the same endpoint is not listed and nothing of it moves."""
    from neptune_memory.backfill import requeue as RQ
    planted = _plant_alias(home, graph_id="g-other")
    _graph(monkeypatch, "local", "http://localhost:8182")
    assert RQ.Deps().projects() == []
    for rel, data in planted.items():
        assert (_data(home) / rel).read_bytes() == data, rel


def test_an_unmovable_endpoint_folder_file_stays_in_use(home, monkeypatch):
    """No hard links: the endpoint folder's files stay where they are and are
    still this graph's files (read, written, swept), so a pause holds."""
    from neptune_memory.backfill import requeue as RQ
    _plant_alias(home)
    root = _data(home)
    _graph(monkeypatch, "local", "http://localhost:8182")

    def no_link(*_a, **_k):
        raise PermissionError(1, "no hard links")

    monkeypatch.setattr(os, "link", no_link)
    assert L.path(SCOPE) == root / f"backfill-status/{ALIAS}/{HEX7}.json"
    from neptune_memory.backfill import selection as SEL
    assert SEL.read("proxy-b") == f"S-{HEX7}"  # The unmoved selection file
    L.set_paused(SCOPE, {"at": "t", "reason": "r"})
    assert json.loads((root / f"backfill-status/{ALIAS}/{HEX7}.json").read_text())["paused"]
    assert RQ.read_ledger(SCOPE)["tasks"] == {"t": {"touched": 1}}
    assert RQ.Deps().projects() == [f"scope/S-{HEX7}"]
    assert not (root / f"backfill-status/local/{HEX7}.json").exists()
    # This graph's hook reads the endpoint folder's outbox it
    # could not move, once.
    from neptune_memory.backfill import notify as N
    box = root / f"backfill-notify/{ALIAS}/{HEX7}.jsonl"
    with box.open("a") as f:
        f.write(json.dumps({"event": "notify", "kind": "paused", "scope": SCOPE,
                            "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            "text": "kept here"}) + "\n")
    with N.hook_notices(scope=SCOPE) as lines:
        assert lines == [N.HOOK_PREFIX + "kept here"]
    with N.hook_notices(scope=SCOPE) as lines:
        assert lines == []


def test_a_flat_projects_claim_under_the_endpoint_name_is_this_graphs(home, monkeypatch):
    """An unbound flat project an older version began to move under ``localhost_8182``
    (its claim): the same graph with the endpoint finishes it into
    ``local/``; with no endpoint it cannot tell the old name is its own and
    leaves the files for a process that can."""
    _plant_flat(home, None)
    root = _data(home)
    (root / L.CLAIM_DIR).mkdir()
    (root / L.CLAIM_DIR / f"{HEX7}.claim").write_text(ALIAS)
    _graph(monkeypatch, "local")
    assert L.adopt_legacy(SCOPE) == []
    assert (root / f"backfill-status/{HEX7}.json").exists()
    _graph(monkeypatch, "local", "http://localhost:8182")
    assert L.adopt_legacy(SCOPE)
    assert (root / f"backfill-status/local/{HEX7}.json").exists()
    assert not (root / f"backfill-status/{HEX7}.json").exists()


def test_the_endpoint_folder_is_not_another_graph_for_a_flat_project(home, monkeypatch):
    """An unbound flat project whose ledger an older version already moved into
    ``localhost_8182/`` (a move cut short, after it wrote the scope's claim
    under that name) is this graph's: the endpoint folder is its own old
    name, not another graph."""
    _plant_flat(home, None)
    root = _data(home)
    (root / L.CLAIM_DIR).mkdir()
    (root / L.CLAIM_DIR / f"{HEX7}.claim").write_text(ALIAS)
    (root / f"backfill-requeue/{ALIAS}").mkdir(parents=True)
    os.replace(root / f"backfill-requeue/{HEX7}.json", root / f"backfill-requeue/{ALIAS}/{HEX7}.json")
    _graph(monkeypatch, "local", "http://localhost:8182")
    assert L.read(SCOPE)["project_key"] == "proxy-b"
    assert (root / f"backfill-status/local/{HEX7}.json").exists()
    assert (root / f"backfill-requeue/local/{HEX7}.json").exists()


def test_endpoint_folder_files_with_no_status_are_not_taken(home, monkeypatch):
    """The endpoint folder is named by the endpoint
    only, so its ledger and outbox with no status file there may be another
    graph's (same endpoint, same scope hex): nothing moves and the hook does
    not show the outbox, unless the scope's claim names that folder (a move
    of this project an older version began under it)."""
    from neptune_memory.backfill import notify as N
    planted = _plant_alias(home)
    root = _data(home)
    (root / f"backfill-status/{ALIAS}/{HEX7}.json").unlink()
    box = root / f"backfill-notify/{ALIAS}/{HEX7}.jsonl"
    box.write_text(json.dumps({"event": "notify", "kind": "paused", "scope": SCOPE,
                               "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                               "text": "theirs"}) + "\n")
    planted[f"backfill-notify/{ALIAS}/{HEX7}.jsonl"] = box.read_bytes()
    _graph(monkeypatch, "local", "http://localhost:8182")
    assert L.adopt_legacy(SCOPE) == []
    with N.hook_notices(scope=SCOPE) as lines:
        assert lines == []
    monkeypatch.delenv("NEPTUNE_GRAPH_ID")  # a hook of no graph reads every folder
    with N.hook_notices(scope=SCOPE) as lines:
        assert lines == [N.HOOK_PREFIX + "theirs"]
    _graph(monkeypatch, "local", "http://localhost:8182")
    for rel, data in planted.items():
        if "backfill-status" not in rel and "backfill-selection" not in rel:
            assert (root / rel).read_bytes() == data, rel
    (root / L.CLAIM_DIR).mkdir()
    (root / L.CLAIM_DIR / f"{HEX7}.claim").write_text("g-elsewhere")
    assert L.adopt_legacy(SCOPE) == []
    (root / L.CLAIM_DIR / f"{HEX7}.claim").write_text(ALIAS)
    assert L.adopt_legacy(SCOPE)
    assert (root / f"backfill-requeue/local/{HEX7}.json").exists()


# ── The daily sync job on this computer (R43) ─────────────────────────────
#
# ``status --diagnose`` names a v2 project with no armed nm-<key>-sync job
# (``sync-not-armed``) and a tv8 nm-<key>-daily-sync still enabled here
# (``legacy-run-on-v2-pin``), read from KiroCrew's crons.json; off a KiroCrew
# computer it names neither. ``--sync-job`` prints the job's id for the
# enable-sync SOP.

def _crons(home, *jobs):
    crew = home / ".kiro" / "crew"
    crew.mkdir(parents=True, exist_ok=True)
    (crew / "crons.json").write_text(json.dumps({"version": 1, "jobs": list(jobs)}))
    return crew


def _job(name, *, enabled=True, jid="abc12345",
         command="~/.local/bin/neptune-memory-backfill step --project pkg --scheduled"):
    return {"id": jid, "name": name, "enabled": enabled, "command": command}


def test_sync_job_reads_kirocrew_store(home, monkeypatch):
    from neptune_memory.backfill import sync_job as SJ
    assert SJ.jobs() is None and SJ.armed("pkg") is None and SJ.job_line("pkg") == "sync_job=unknown"
    (home / ".kiro" / "crew").mkdir(parents=True)
    assert SJ.jobs() == [] and SJ.armed("pkg") is False and SJ.job_line("pkg") == "sync_job=none"
    _crons(home, _job("nm-pkg-sync", enabled=False))
    assert SJ.armed("pkg") is False
    assert SJ.job_line("pkg") == "sync_job=abc12345 enabled=false command=ok"
    _crons(home, _job("nm-pkg-sync"), _job("nm-pkg-daily-sync", command="", jid="old00001"))
    assert SJ.armed("pkg") is True and SJ.legacy_enabled("pkg") is True
    assert SJ.armed("other") is False
    # Only the scheduled command arms the job; ~ may be expanded.
    plain = "~/.local/bin/neptune-memory-backfill step --project pkg"
    _crons(home, _job("nm-pkg-sync", command=plain))
    assert SJ.armed("pkg") is False
    assert SJ.job_line("pkg") == "sync_job=abc12345 enabled=true command=other"
    _crons(home, _job("nm-pkg-sync", command=f"{home}/.local/bin/neptune-memory-backfill step "
                                              "--project pkg --scheduled"))
    assert SJ.armed("pkg") is True
    # Two jobs: the newest by created_ts, whatever the file order.
    new, old = _job("nm-pkg-sync", jid="new00002"), _job("nm-pkg-sync", jid="old00002")
    new["created_ts"], old["created_ts"] = 2000.0, 1000.0
    _crons(home, new, old)
    assert SJ.job_line("pkg").startswith("sync_job=new00002 ")
    (home / ".kiro" / "crew" / "crons.json").write_text("{not json")
    assert SJ.jobs() is None
    alt = home / "alt-crew"
    alt.mkdir()
    monkeypatch.setenv("KIROCREW_HOME", str(alt))
    assert SJ.jobs() == []
    spec = SJ.spec("pkg")
    assert spec == {"name": "nm-pkg-sync", "cron_expr": "0 3 * * *", "timezone": "UTC",
                    "command": "~/.local/bin/neptune-memory-backfill step --project pkg --scheduled",
                    "agent": "NeptuneMemory", "timeout": 1800}


def test_sync_job_store_and_command_share_the_passed_home(home, tmp_path, monkeypatch):
    """With a passed environ whose HOME differs from the
    process's and no KIROCREW_HOME, the store is read under that HOME and a
    command with that HOME expanded matches; the process HOME is used only
    when the environ has none."""
    from neptune_memory.backfill import sync_job as SJ
    other = tmp_path / "other-home"
    expanded = (f"{other}/.local/bin/neptune-memory-backfill step --project pkg --scheduled")
    _crons(other, _job("nm-pkg-sync", command=expanded))
    env = {"HOME": str(other)}
    monkeypatch.delenv("KIROCREW_HOME", raising=False)
    assert SJ.kirocrew_home(env) == other / ".kiro" / "crew"
    assert SJ.armed("pkg", env) is True
    assert SJ.job_line("pkg", env) == "sync_job=abc12345 enabled=true command=ok"
    # The process HOME (the fixture's) has no store: the same call without
    # the environ cannot tell, and an environ with no HOME falls back to it.
    assert SJ.armed("pkg") is None and SJ.armed("pkg", {}) is None
    assert SJ.kirocrew_home({}) == home / ".kiro" / "crew"


def test_sync_job_store_link_is_not_read(home):
    from neptune_memory.backfill import sync_job as SJ
    crew = _crons(home, _job("nm-pkg-sync"))
    real = home / "real.json"
    (crew / "crons.json").rename(real)
    (crew / "crons.json").symlink_to(real)
    assert SJ.jobs() is None and SJ.armed("pkg") is None


def test_status_sync_job_prints_the_id_with_no_graph_read(home, capsys):
    deps = StatusDeps(_reg("pkg"), {"code:pkg": _ev()}, run=_DRUN)
    L.write(SCOPE, {"project_key": "pkg"})
    assert _status(deps, "--sync-job") == 0
    assert capsys.readouterr().out.strip() == "sync_job=unknown"
    _crons(home)
    assert _status(deps, "--sync-job") == 0
    assert capsys.readouterr().out.strip() == "sync_job=none"
    _crons(home, _job("nm-pkg-sync", jid="def67890"))
    assert _status(deps, "--sync-job") == 0
    assert capsys.readouterr().out.strip() == "sync_job=def67890 enabled=true command=ok"
    for extra in (("--sync-job", "--json"), ("--sync-job", "--diagnose")):
        assert _status(deps, *extra) == cli.ERROR


def test_diagnose_names_a_project_with_no_daily_sync_job(home, capsys):
    from neptune_memory.backfill import diagnose as DG
    deps = StatusDeps(_reg("pkg"), {"code:pkg": _ev()}, run=_DRUN)
    L.write(SCOPE, {"project_key": "pkg"})
    # Off a KiroCrew computer: no line, the status exit (done) is kept.
    assert _status(deps, "--diagnose") == 0
    assert "daily sync" not in capsys.readouterr().out
    _crons(home)
    assert _status(deps, "--diagnose") == cli.NEEDS_PERSON
    cap = capsys.readouterr()
    assert DG.CAUSES["sync-not-armed"] in _lines_after_run(cap.out)
    assert "[bf2-diagnose] cause=sync-not-armed task=None" in cap.err
    _crons(home, _job("nm-pkg-sync"))
    assert _status(deps, "--diagnose") == 0
    assert "daily sync" not in capsys.readouterr().out
    for line in (DG.render("sync-not-armed"), DG.legacy_line("pkg", "here", "here")):
        assert owner_text_ok(line), line


def test_diagnose_names_an_old_daily_job_still_enabled_here(home, capsys):
    from neptune_memory.backfill import diagnose as DG
    deps = StatusDeps(_reg("pkg"), {"code:pkg": _ev()}, run=_DRUN)
    L.write(SCOPE, {"project_key": "pkg"})
    _crons(home, _job("nm-pkg-sync"), _job("nm-pkg-daily-sync", command="", jid="old00001"))
    assert _status(deps, "--diagnose") == cli.NEEDS_PERSON
    got = _lines_after_run(capsys.readouterr().out)
    assert DG.legacy_line("pkg", "here", "here") in got
    assert "this computer" in DG.legacy_line("pkg", "here", "here")
    _crons(home, _job("nm-pkg-sync"), _job("nm-pkg-daily-sync", command="", enabled=False))
    assert _status(deps, "--diagnose") == 0
    assert DG.sync_lines("<project_key>") == [] and DG.sync_lines("pkg", {"KIROCREW_HOME": str(home / "none")}) == []


# ── the daily sync job's timeout, enabled rule and store shapes ──────────

def _cmd(key):
    return f"~/.local/bin/neptune-memory-backfill step --project {key} --scheduled"


def _store(home, doc):
    crew = home / ".kiro" / "crew"
    crew.mkdir(parents=True, exist_ok=True)
    (crew / "crons.json").write_text(json.dumps(doc))
    return crew


def test_sync_job_timeout_leaves_room_past_the_decomposition_await():
    """``step`` waits up to the server's decomposition await
    (600 s; 613 s decompositions are recorded) after its own reads, so the
    job's timeout must leave room past it, within KiroCrew's 0..3600. The
    enable-sync SOP's create and update calls carry the same value (a
    timeout of 600, the await itself, left no room)."""
    from neptune_memory.backfill import sync_job as SJ
    root = Path(__file__).resolve().parent.parent
    server = (root / "neptune_memory" / "server.py").read_text()
    wait = int(re.search(r"^_DECOMPOSE_AWAIT_TIMEOUT = (\d+)$", server, re.M).group(1))
    assert SJ.TIMEOUT == 1800 and SJ.TIMEOUT - wait >= 600 and 0 < SJ.TIMEOUT <= 3600
    sop = (root / "integrations" / "kirocrew" / "skills" / "neptune-memory-bootstrap" / "sops"
           / "backfill-v2" / "enable-sync.sop.md").read_text()
    heads = ('cron_add(name="nm-<project_key>-sync"', 'cron_update(job_id="<sync_job>"')
    calls = [ln for ln in sop.splitlines() if ln.startswith(heads)]
    assert len(calls) == 2 and all(f"timeout={SJ.TIMEOUT}" in c for c in calls), calls


@pytest.mark.parametrize("flags,want", [
    ({"enabled": True, "auto_paused": True}, False),
    ({"enabled": True, "user_paused": True}, False),
    ({"enabled": False, "user_paused": False, "auto_paused": False}, True),
    ({"enabled": False}, False),
    ({}, True),
    ({"enabled": True, "user_paused": False, "auto_paused": False}, True)])
def test_sync_job_enabled_is_kirocrews_own_rule(flags, want, home):
    """A job is on when it is neither user-paused nor
    auto-paused, ``enabled`` standing in for ``user_paused`` only when that
    is absent (``kiro_crew.cron_service.store._record_is_enabled`` and
    ``_record_user_paused``, KiroCrew 0.13.1.2), not only when ``enabled
    is True``."""
    from neptune_memory.backfill import sync_job as SJ
    _store(home, {"version": 3, "jobs": [{"id": "abc12345", "name": "nm-pkg-sync",
                                          "command": _cmd("pkg"), **flags}]})
    assert SJ.armed("pkg") is want
    assert SJ.job_line("pkg") == f"sync_job=abc12345 enabled={str(want).lower()} command=ok"
    _store(home, {"version": 3, "jobs": [{"id": "old00001", "name": "nm-pkg-daily-sync",
                                          "command": None, **flags}]})
    assert SJ.legacy_enabled("pkg") is want


_GOOD = {"id": "abc12345", "name": "nm-pkg-sync", "enabled": True, "command": _cmd("pkg")}


@pytest.mark.parametrize("doc", [
    [_GOOD],                                                    # no store document
    {"version": 3},                                             # no jobs list
    {"version": 3, "jobs": {"abc12345": _GOOD}},                # jobs not a list
    {"version": "3", "jobs": [_GOOD]},                          # version not a number
    {"version": True, "jobs": [_GOOD]},
    {"version": 3, "jobs": [_GOOD, "x"]},                       # a row that is not an object
    {"version": 3, "jobs": [{"title": "nm-pkg-sync", "id": "abc12345",
                             "command": _cmd("pkg")}]},         # name renamed
    {"version": 3, "jobs": [{"name": "nm-pkg-sync", "enabled": True,
                             "command": _cmd("pkg")}]},         # no id
    {"version": 3, "jobs": [{**_GOOD, "id": 7}]},
    {"version": 3, "jobs": [{**_GOOD, "enabled": "true"}]},
    {"version": 3, "jobs": [{**_GOOD, "user_paused": "no"}]},
    {"version": 3, "jobs": [{**_GOOD, "auto_paused": 1}]},
    {"version": 3, "jobs": [{**_GOOD, "command": ["step"]}]}])
def test_sync_job_store_in_another_shape_is_unknown_never_none(doc, home, capsys):
    """A store this reader does not recognise (KiroCrew
    changed its schema) is ``unknown``, never ``none``: on ``none`` the
    enable-sync SOP makes a second job. ``status --diagnose`` then names no
    sync line."""
    from neptune_memory.backfill import diagnose as DG
    from neptune_memory.backfill import sync_job as SJ
    _store(home, doc)
    assert SJ.find("pkg") is None and SJ.armed("pkg") is None
    assert SJ.job_line("pkg") == "sync_job=unknown"
    # A document in another shape hides every job; a matched job's field of
    # another type hides that job's name only (here not the tv8 name).
    assert SJ.legacy_enabled("pkg") is (None if SJ.jobs() is None else False)
    assert DG.sync_lines("pkg") == []


def test_sync_job_store_over_the_8_mb_cap_is_not_read(home):
    from neptune_memory.backfill import sync_job as SJ
    crew = _store(home, {"version": 3, "jobs": [_GOOD], "pad": "x" * SJ._MAX_BYTES})
    assert (crew / "crons.json").stat().st_size > SJ._MAX_BYTES
    assert SJ.jobs() is None and SJ.job_line("pkg") == "sync_job=unknown"
    _store(home, {"version": 3, "jobs": [_GOOD]})
    assert SJ.job_line("pkg") == "sync_job=abc12345 enabled=true command=ok"


def test_a_key_ending_in_daily_is_not_a_tv8_job(home):
    """Project ``foo-daily``'s job ``nm-foo-daily-sync`` has the tv8
    name of project ``foo``'s old job. A v2 job is a command job and a tv8
    job an agent job (no command), so neither is taken for the other
    (otherwise the SOP would have the owner remove ``foo-daily``'s live job)."""
    from neptune_memory.backfill import sync_job as SJ
    v2 = {"id": "v2000001", "name": "nm-foo-daily-sync", "enabled": True,
          "command": _cmd("foo-daily")}
    tv8 = {"id": "tv800001", "name": "nm-foo-daily-sync", "enabled": True, "command": None,
           "message": "Run the daily sync."}
    _store(home, {"version": 3, "jobs": [v2]})
    assert SJ.legacy_enabled("foo") is False and SJ.armed("foo-daily") is True
    _store(home, {"version": 3, "jobs": [tv8]})
    assert SJ.legacy_enabled("foo") is True
    assert SJ.armed("foo-daily") is False and SJ.job_line("foo-daily") == "sync_job=none"
    _store(home, {"version": 3, "jobs": [v2, tv8]})
    assert SJ.legacy_enabled("foo") is True
    assert SJ.job_line("foo-daily") == "sync_job=v2000001 enabled=true command=ok"
    # A project whose key does not end in -daily keeps its agent-named job.
    _store(home, {"version": 3, "jobs": [{**tv8, "name": "nm-pkg-sync"}]})
    assert SJ.job_line("pkg") == "sync_job=tv800001 enabled=true command=other"


@pytest.mark.parametrize("slow", ["job", "person"])
def test_status_file_updates_never_lose_a_concurrent_write(slow, home, monkeypatch):
    """The job's ``record_attempt`` and a person's
    ``pause`` both read, merge and write the project's status file. Whichever
    reads first and is slow to write, the other's field survives (the slow
    writer's stale copy never drops it)."""
    import threading
    target = _path(home)
    real = L._read_json
    first_read = threading.Event()

    def slow_read(p):
        got = real(p)
        if threading.current_thread().name == slow and Path(p) == target \
                and not first_read.is_set():
            first_read.set()
            time.sleep(0.5)
        return got
    L.update(SCOPE, project_key="pkg")
    monkeypatch.setattr(L, "_read_json", slow_read)

    def job():
        if slow != "job":
            first_read.wait(5)
        L.record_attempt(SCOPE, verb="step --scheduled", code=None, reason="started")

    def person():
        if slow != "person":
            first_read.wait(5)
        L.set_paused(SCOPE, {"at": "2026-11-26T03:00:00Z", "reason": "owner"})
    threads = [threading.Thread(target=job, name="job"),
               threading.Thread(target=person, name="person")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    monkeypatch.setattr(L, "_read_json", real)
    doc = L.read(SCOPE)
    assert doc["project_key"] == "pkg"
    assert doc["paused"] == {"at": "2026-11-26T03:00:00Z", "reason": "owner"}
    assert doc["last_sync_attempt"]["reason"] == "started"
    assert not [n for n in os.listdir(target.parent) if n.endswith(".tmp")]
