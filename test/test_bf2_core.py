# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 run core, unit tier (design C6, R1, R4, R9; test plan §3.2).

``neptune_memory.backfill.core``: the gate's decision over one run's manifest
(contiguous covered prefix, advance target, forward-only, done/incomplete/
blocked) and the listing-exhausted signal. The CAS itself is injected (a
recorder here; the watermark CAS in production).

Catalog rows whose subject is tested elsewhere: the repair planning of ``step --repair``, the
``--retry`` ledger, the agent-fetch attempt cap and the run budget
(notify/status and unit packing). Their core halves are pinned below by
non-catalog tests. The replay and manifest-before-construal rows run over
the writer's in-memory store.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parent
sys.path.insert(0, str(ROOT))
from neptune_memory.backfill import core  # noqa: E402
from neptune_memory.backfill.core import (  # noqa: E402
    ForwardOnlyViolation, ListingBlocked, Manifest, ManifestEntry, gate, listing_exhausted)
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402
from neptune_memory.backfill.units import Window  # noqa: E402
from neptune_memory.backfill.watermark_kinds import format_us, to_us  # noqa: E402

# Plan §3.2 MIN 16 (met); 4 catalog rows are tested elsewhere.
MIN_COLLECTED = 22

DAY = 86_400 * 1_000_000
W_US = 1_790_000_000_000_000
W = format_us(W_US, "slack-ts")


class Cas:
    def __init__(self, rows=1):
        self.calls, self.rows = [], rows

    def __call__(self, expected, new):
        self.calls.append((expected, new))
        return self.rows


def _slack(cov, n=5, lookback=(), exhausted=True, contiguous=True, lookback_s=0):
    """u1..un one hour apart after W; ``lookback`` adds entries at W - k days."""
    units = [ManifestEntry(f"slack:C1:u0{k}", W_US - k * DAY, lookback=True) for k in lookback]
    units += [ManifestEntry(f"slack:C1:u{i}", W_US + i * 3_600_000_000) for i in range(1, n + 1)]
    m = Manifest(source_key="slack:C1", kind="slack-ts", units=tuple(units), contiguous=contiguous,
                 exhausted=exhausted, lookback_s=lookback_s)
    return m, {f"slack:C1:u{i}" for i in cov}


def cursor(i):
    return format_us(W_US + i * 3_600_000_000, "slack-ts")


def test_first_unit_uncovered_no_advance():
    m, cov = _slack({2, 3, 4, 5})
    assert core.advance_target(m, cov, W) is None
    cas = Cas()
    r = gate(m, cov, W, cas=cas)
    assert r.exit_code == 3 and cas.calls == [] and r.verdict == "incomplete"
    assert r.missing == ["slack:C1:u1"]


def test_contiguous_prefix_u3_uncovered():
    m, cov = _slack({1, 2, 4, 5})
    assert core.advance_target(m, cov, W) == cursor(2)
    cas = Cas()
    r = gate(m, cov, W, cas=cas)
    assert r.exit_code == 0 and cas.calls == [(W, cursor(2))]
    assert r.verdict == "incomplete" and r.missing == ["slack:C1:u3"]


def test_full_coverage_newest_cursor():
    m, cov = _slack({1, 2, 3, 4, 5})
    assert core.advance_target(m, cov, W) == cursor(5)
    r = gate(m, cov, W, cas=Cas())
    assert r.verdict == "done" and r.exit_code == 0 and r.missing == []
    assert r.outcome == f"watermark {W} -> {cursor(5)}"


def test_repair_window_gate_exit0_no_cas():
    """Core half of ``test_repair_window_exit0_no_cas`` (the catalog row also
    plans the repair through ``step --repair``)."""
    m, cov = _slack({1, 2, 4}, contiguous=False)
    cas = Cas()
    r = gate(m, cov, W, cas=cas)
    assert r.exit_code == 0 and cas.calls == [] and r.verdict is None
    assert r.outcome == "repair: 3/5 covered, watermark unchanged"


def test_forward_only():
    with pytest.raises(ForwardOnlyViolation):
        core.check_forward(W, format_us(W_US - 1, "slack-ts"), "slack-ts")
    cas = Cas()
    with pytest.raises(ForwardOnlyViolation):
        core.advance(cas, W, format_us(W_US - DAY, "slack-ts"), "slack-ts")
    assert cas.calls == []
    assert core.advance(cas, W, cursor(1), "slack-ts") == 1 and cas.calls == [(W, cursor(1))]


def test_pagination_not_exhausted_never_done():
    m, cov = _slack({1, 2, 3, 4, 5}, exhausted=False)
    cas = Cas()
    r = gate(m, cov, W, cas=cas)
    assert r.verdict == "incomplete" and cas.calls == []
    assert __import__("re").search(r"(?i)list .* not finished", r.reason)


def test_lookback_bounds_parent_age():
    until = W_US
    w = Window(start=W_US - 30 * DAY, until=until, lookback_s=14 * 86_400)
    assert core.in_lookback(w, until - 13 * DAY) is True
    assert core.in_lookback(w, until - 15 * DAY) is False


@pytest.mark.parametrize("pages,want", [
    ([{"messages": [1], "hasMore": True, "nextCursor": "c2"},
      {"messages": [2], "hasMore": False}], True),
    # partial-page: page 2 dropped, the last page read still has a cursor.
    ([{"messages": [1], "hasMore": True, "nextCursor": "c2"}], False),
    # A page shorter than the limit with hasMore true is followed, not the end.
    ([{"messages": [1], "hasMore": True, "nextCursor": "c2"},
      {"messages": [2], "hasMore": True, "nextCursor": "c3"}], False),
])
def test_exhausted_from_pagination(pages, want):
    assert listing_exhausted(pages) is want
    # A thread whose cursor was never followed is not a complete unit.
    assert core.thread_complete(pages) is want


@pytest.mark.parametrize("page", [
    {"messages": [], "hasMore": True},                     # cursor missing
    {"messages": [], "hasMore": True, "nextCursor": ""},   # cursor empty
    {"messages": []},                                       # hasMore missing
])
def test_listing_canary_failures_block(page):
    with pytest.raises(ListingBlocked):
        listing_exhausted([page])


@pytest.mark.parametrize("case", ["u0_uncovered", "u0_covered"])
def test_lookback_unit_does_not_block_advance(case):
    lb = 14 * 86_400
    m, cov = _slack({1, 2, 3, 4, 5}, lookback=(3,), lookback_s=lb)
    if case == "u0_covered":
        cov.add("slack:C1:u03")
    cas = Cas()
    r = gate(m, cov, W, cas=cas)
    u0, u5 = W_US - 3 * DAY, W_US + 5 * 3_600_000_000
    if case == "u0_uncovered":
        want = max(W_US, min(u5, u0 + lb * 1_000_000 - core.DEFAULT_MARGIN_S * 1_000_000))
        assert to_us(r.target, "slack-ts") == want
        assert r.verdict == "incomplete" and r.missing == ["slack:C1:u03"]
    else:
        assert r.target == cursor(5) and r.verdict == "done"
    assert r.exit_code == 0


def test_empty_enumeration_after_nonempty_blocks():
    m = Manifest(source_key="slack:C1", kind="slack-ts", units=(), exhausted=False)
    cas = Cas()
    r = gate(m, set(), W, cas=cas, previous_units=9)
    assert r.verdict == "blocked" and cas.calls == [] and r.exit_code == 3
    # With the exhausted signal an empty listing is "nothing new", not a block.
    r2 = gate(Manifest(source_key="code:pkg", kind="git-sha", units=(), exhausted=True),
              set(), "a" * 40, cas=cas, previous_units=9)
    assert r2.verdict == "done" and cas.calls == []


def test_skipped_unit_is_a_gap():
    """Core half of ``test_skipped_unit_blocks_advance_until_retry`` (the
    ``--retry`` ledger half is tested with ``step --retry``)."""
    m, cov = _slack({1, 2, 3, 4, 5})
    r = gate(m, cov, W, cas=Cas(), skipped={"slack:C1:u3"})
    assert r.target == cursor(2) and r.verdict == "incomplete" and r.missing == ["slack:C1:u3"]


def test_git_sha_manifest_advances_by_position():
    shas = [f"{i:040x}" for i in range(1, 6)]
    m = Manifest(source_key="code:pkg", kind="git-sha",
                 units=tuple(ManifestEntry(f"code:pkg:{s}", s) for s in shas))
    cas = Cas()
    r = gate(m, {f"code:pkg:{s}" for s in shas[:3]}, "f" * 40, cas=cas,
             compare=lambda a, b: -1 if a == "f" * 40 else 0)
    assert r.target == shas[2] and cas.calls == [("f" * 40, shas[2])]


def test_owner_reasons_are_plain():
    for r in (gate(*_slack({2})[:2], W, cas=Cas()),
              gate(*_slack({1}, exhausted=False)[:2], W, cas=Cas()),
              gate(Manifest("slack:C1", "slack-ts", (), exhausted=False), set(), W,
                   cas=Cas(), previous_units=2)):
        assert r.reason and owner_text_ok(r.reason), r.reason


def test_core_imports_nothing_from_the_server():
    """The run core imports no server, graph or boto3, so a fetcher can use it alone."""
    code = ("import sys, neptune_memory.backfill.core as c; "
            "bad = [m for m in ('neptune_memory.server', 'neptune_memory.graph', 'boto3') "
            "if m in sys.modules]; print(json.dumps(bad))")
    # No NEPTUNE_* or AWS env; PYTHONPATH is kept so a split-dir install
    # still finds pydantic.
    env = {"PATH": "/usr/bin:/bin"}
    if os.environ.get("PYTHONPATH"):
        env["PYTHONPATH"] = os.environ["PYTHONPATH"]
    out = subprocess.run([sys.executable, "-c", "import json; " + code], cwd=str(ROOT),
                         capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == []


# ── rows over the writer ───────────────────────────────────────────────────

def _writer_env(monkeypatch, tmp_path):
    import neptune_memory.graph as graph
    sys.path.insert(0, str(TEST_DIR))
    from _bf2.mem_store import BASE, MemStore
    from neptune_memory.backfill import _stub_construer, construal, records, writer
    monkeypatch.setattr(graph, "_endpoint", None)
    monkeypatch.setattr(graph, "_client", None)
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:1")
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    monkeypatch.setenv("NM_CONSTRUER_LOG", str(tmp_path / "construer.jsonl"))
    tags = {t: f"{BASE}concept/CT-{t}" for t in (
        records.TAG_UNIT, records.TAG_PASS, records.TAG_CONSTRUAL, records.TAG_CONSTRUED,
        records.TAG_DERIVED, records.TAG_MANIFEST)}
    s = MemStore()
    proj = s.add_scope("scope/S-proj")
    s.add_scope("scope/S-harv", proj)
    s.plant("entity/X-reg", "SourceRegistration")
    for iri in tags.values():
        s.plant(iri, "Concept")
    run = s.add_scope("scope/S-run")
    s.context[run] = proj
    ctx = records.Context(project=proj, harvested=s.resolve("scope/S-harv"),
                          registration=s.resolve("entity/X-reg"), source_key="code:pkg", tags=tags)
    rules = construal.RULE_NO_CHOICE + "\n" + construal.RULE_ONE_DECISION

    def make(events=None):
        return writer.Writer(s, ctx, construer=_stub_construer.StubConstruer("fixed"), rules=rules,
                             events=events)
    return s, run, make


def _git_units(n):
    from neptune_memory.backfill.units import Unit, UnitRef
    out = []
    for i in range(1, n + 1):
        sha = f"{i:040x}"
        out.append(Unit(ref=UnitRef(adapter="code", root_id="pkg", unit_id=sha, rev=sha),
                        canonical_url=f"https://code.example/pkg/commit/{sha}",
                        title=f"pkg: change {i}", body=f"c{i}\nDECISION: Use {i}? => Yes\n",
                        complete=True))
    return out


def _entries(units):
    return [{"key": u.ref.key, "cursor": u.ref.unit_id, "lookback": False, "rev": u.ref.rev}
            for u in units]


_FIELDS = {"origin": "code", "until": "0" * 40, "contiguous": True, "exhausted": True}


def test_replay_batch_counts_unchanged(monkeypatch, tmp_path):
    """R1, R24: run a batch, count the entities; replay -> the count is the
    same and the second run creates nothing (0 create calls)."""
    s, run, make = _writer_env(monkeypatch, tmp_path)
    units = _git_units(5)
    make().run_listed(run, _entries(units), _FIELDS, units)
    n = len(s.nodes)
    s.calls.clear()
    res = make().run_listed(run, _entries(units), _FIELDS, units)
    assert all(r.blocked is None for r in res)
    assert len(s.nodes) == n
    assert [c for c in s.calls if c[0] == "CreateEntity"] == []


def test_manifest_before_first_construal(monkeypatch, tmp_path):
    """R1: in the work task's event log the manifest is written before the
    first construer call."""
    s, run, make = _writer_env(monkeypatch, tmp_path)
    events = []
    units = _git_units(3)
    make(lambda name, **kw: events.append(name)).run_listed(run, _entries(units), _FIELDS, units)
    assert "manifest_written" in events and "construe_call" in events
    assert events.index("manifest_written") < events.index("construe_call")


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
