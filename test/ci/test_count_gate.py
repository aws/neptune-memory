# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the per-file count gate tests/count_gate.py (R13, R12; design 7.4).

The gate compares each file's executed count with its ``min_executed`` floor
in tests/registry.toml. A total that grows is not enough: one file's growth
can hide another's loss. A file may run fewer cases than its floor only under
a recorded disposition or an unexpired, approved quarantine; an expired
quarantine counts as a loss. Quarantines are capped at 1% of cases and 3
files. Growth yields the exact registry diff that ratchets the floor up.

The change rules against the base revision (removal and floor-lowering need
a reason) live in tests/registry_lib.py and are tested in
test_registry_schema.py; here we only check that the gate applies them.
"""
import copy
import datetime
import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tests import count_gate, registry_lib  # noqa: E402
from tests.fleet_env import git_available, is_git_checkout  # noqa: E402

TODAY = datetime.date(2026, 10, 29)


def _entry(path, floor, **over):
    e = {
        "path": path,
        "lane": "H",
        "harness": "none",
        "kiro_auth": False,
        "supervisor": False,
        "needs_claude": False,
        "needs_kirocrew": False,
        "needs_neptune": False,
        "min_executed": floor,
        "baseline": "new",
    }
    e.update(over)
    return e


def _doc(*entries, removed=()):
    doc = {"schema_version": registry_lib.SCHEMA_VERSION, "baseline_run": "run-1", "file": list(entries)}
    if removed:
        doc["removed"] = list(removed)
    return doc


def _quarantine(cases, since="2026-10-20", expires="2026-11-03", **over):
    q = {"cases": list(cases), "reason": "flaky on a slow runner, fix in progress",
         "approved_by": "a-codeowner", "since": since, "expires": expires}
    q.update(over)
    return q


def _gate(reg, counts, base=None, today=TODAY, **kw):
    assert registry_lib.validate(reg) == [], registry_lib.validate(reg)
    return count_gate.gate(reg, counts, base=base, today=today, **kw)


# --- per-file floors -----------------------------------------------------------


def test_one_file_drop_fails_even_when_total_grows():
    reg = _doc(_entry("test/test_a.py", 10), _entry("test/test_b.py", 10))
    # 9 + 30 = 39 > 20: the total grew, but test_a lost a case.
    result = _gate(reg, {"test/test_a.py": 9, "test/test_b.py": 30})
    assert not result.ok
    assert any("test/test_a.py" in p and "10" in p and "9" in p for p in result.problems), result.problems
    assert not any("test/test_b.py" in p for p in result.problems)


def test_counts_at_or_above_the_floor_pass():
    reg = _doc(_entry("test/test_a.py", 10), _entry("test/test_b.py", 4))
    result = _gate(reg, {"test/test_a.py": 10, "test/test_b.py": 5})
    assert result.ok, result.problems


def test_zero_executed_fails():
    reg = _doc(_entry("test/test_a.py", 3))
    assert not _gate(reg, {"test/test_a.py": 0}).ok


def test_a_file_that_failed_to_collect_is_a_loss_not_a_skip():
    reg = _doc(_entry("test/test_a.py", 3))
    result = _gate(reg, {"test/test_a.py": None})
    assert not result.ok
    assert any("test/test_a.py" in p and "collect" in p for p in result.problems), result.problems


def test_a_registered_file_missing_from_the_run_is_a_loss():
    reg = _doc(_entry("test/test_a.py", 3), _entry("test/test_b.py", 2))
    result = _gate(reg, {"test/test_a.py": 3})
    assert not result.ok
    assert any("test/test_b.py" in p and "no executed count" in p for p in result.problems), result.problems


def test_an_executed_file_with_no_registry_entry_fails():
    reg = _doc(_entry("test/test_a.py", 3))
    result = _gate(reg, {"test/test_a.py": 3, "test/test_new.py": 4})
    assert not result.ok
    assert any("test/test_new.py" in p and "registry" in p for p in result.problems), result.problems


def test_shard_scope_checks_only_that_shards_files():
    reg = _doc(_entry("test/test_a.py", 3, shard="nm-shard-1"), _entry("test/test_b.py", 2, shard="nm-shard-2"))
    assert _gate(reg, {"test/test_a.py": 3}, shard="nm-shard-1").ok
    assert not _gate(reg, {"test/test_a.py": 2}, shard="nm-shard-1").ok


def test_files_scope_checks_only_those_files():
    """unit-h (T56) checks one registry root's hosted files per matrix job."""
    reg = _doc(_entry("test/test_a.py", 3), _entry("test/test_b.py", 2))
    assert _gate(reg, {"test/test_a.py": 3}, files={"test/test_a.py"}).ok
    assert not _gate(reg, {"test/test_a.py": 2}, files={"test/test_a.py"}).ok
    # A listed file with no count is still a loss, and a count for a file
    # outside the scope but in the registry is not a problem.
    assert not _gate(reg, {}, files={"test/test_a.py"}).ok
    assert _gate(reg, {"test/test_a.py": 3, "test/test_b.py": 0}, files={"test/test_a.py"}).ok
    # Combined with a shard, both must hold.
    reg = _doc(_entry("test/test_a.py", 3, shard="nm-shard-1"), _entry("test/test_b.py", 2, shard="nm-shard-1"))
    assert _gate(reg, {"test/test_a.py": 3}, shard="nm-shard-1", files={"test/test_a.py"}).ok


def test_negative_or_non_integer_counts_are_rejected():
    reg = _doc(_entry("test/test_a.py", 3))
    for bad in (-1, 3.5, "3", True):
        assert not _gate(reg, {"test/test_a.py": bad}).ok, bad


# --- dispositions ----------------------------------------------------------------


def test_a_dispositioned_file_may_run_nothing():
    reg = _doc(_entry("test/test_a.py", 3),
               _entry("test/test_old.py", 20, disposition={"kind": "parked", "reason": "parked until the backend returns"}))
    result = _gate(reg, {"test/test_a.py": 3})
    assert result.ok, result.problems


# --- change rules (T04's, applied by the gate) ------------------------------------


def test_gate_applies_the_registry_change_rules():
    base = _doc(_entry("test/test_a.py", 9), _entry("test/test_b.py", 4))
    # test_b deleted with no [[removed]] record; test_a's floor lowered with no reason.
    head = _doc(_entry("test/test_a.py", 1))
    result = _gate(head, {"test/test_a.py": 1}, base=base)
    assert not result.ok
    assert any("test/test_b.py" in p and "removed" in p for p in result.problems), result.problems
    assert any("test/test_a.py" in p and "floor_reason" in p for p in result.problems), result.problems


def test_rename_without_a_removed_record_fails_and_with_one_passes():
    base = _doc(_entry("test/test_a.py", 4))
    head = _doc(_entry("test/test_a2.py", 4))
    assert not _gate(head, {"test/test_a2.py": 4}, base=base).ok
    ok = _doc(_entry("test/test_a2.py", 4), removed=[{"path": "test/test_a.py", "reason": "renamed to test_a2.py"}])
    assert _gate(ok, {"test/test_a2.py": 4}, base=base).ok


def test_moved_files_keep_min_executed():
    # Synthetic: a file moved to a new path with ``moved_from`` keeps the old
    # path's floor and baseline. It needs no [[removed]] record and is not a
    # new registration, so the gate holds it to the base floor.
    base = _doc(_entry("test/test_a.py", 9, lane="I", baseline="fargate"), _entry("test/test_b.py", 4))
    moved = _doc(_entry("edition/test/test_a.py", 9, lane="I", baseline="fargate",
                        moved_from="test/test_a.py"), _entry("test/test_b.py", 4))
    counts = {"edition/test/test_a.py": 9, "test/test_b.py": 4}
    result = _gate(moved, counts, base=base)
    assert result.ok, result.problems
    assert registry_lib.new_entries(base, moved) == []
    # A run where the moved file lost a case is a loss under its new path.
    lost = _gate(moved, {**counts, "edition/test/test_a.py": 8}, base=base)
    assert any("edition/test/test_a.py" in p and "9" in p for p in lost.problems), lost.problems
    # A move that lowers the floor needs a new floor_reason, as any drop does.
    lowered = copy.deepcopy(moved)
    lowered["file"][0]["min_executed"] = 7
    problems = _gate(lowered, {**counts, "edition/test/test_a.py": 7}, base=base).problems
    assert any("edition/test/test_a.py" in p and "floor_reason" in p for p in problems), problems
    # moved_from must name the base path: a move from nowhere is a new file.
    stray = copy.deepcopy(moved)
    stray["file"][0]["moved_from"] = "test/test_never.py"
    problems = _gate(stray, counts, base=base).problems
    assert any("test/test_a.py" in p and "removed" in p for p in problems), problems
    # Real tree: every moved entry's floor equals its old path's floor at the
    # base revision (per-file diff 0). In the public export no entry is moved
    # into an internal root, so this checks the public registry alone.
    # The base revision comes from git unless NM_REGISTRY_BASE_FILE names it;
    # the synthetic checks above have already run.
    if not os.environ.get("NM_REGISTRY_BASE_FILE") and not is_git_checkout(ROOT):
        pytest.skip("no git checkout or no git binary, and NM_REGISTRY_BASE_FILE unset "
                    "(an archive or export of the source has no .git): no base registry "
                    "for the real-tree moved-floor check")
    _label, base_reg = registry_lib.base_registry(ROOT, combined=True)
    before = {e["path"]: e for e in registry_lib.entries(base_reg)} if base_reg else {}
    head = registry_lib.load_combined(ROOT)
    # Cases split out of a file into another (split_from on the receiver)
    # still count toward its floor, as in registry_lib.baseline_problems, on
    # each side: a file split after the base and then moved (E6 moved files
    # T35 had split) keeps its floor through min_executed plus the split cases.
    split = registry_lib.split_out(head)
    split_before = registry_lib.split_out(base_reg) if base_reg else {}
    diffs = {e["path"]: e["min_executed"] + split.get(e["path"], 0)
             - before[e["moved_from"]]["min_executed"]
             - split_before.get(e["moved_from"], 0)
             for e in registry_lib.entries(head)
             if e.get("moved_from") in before}
    assert {p: d for p, d in diffs.items() if d != 0} == {}
    for e in registry_lib.entries(head):
        if e.get("moved_from") in before:
            assert e["baseline"] == before[e["moved_from"]]["baseline"], e["path"]


def test_gate_rejects_an_invalid_registry():
    reg = _doc(_entry("test/test_a.py", 0))  # schema floor is 1
    result = count_gate.gate(reg, {"test/test_a.py": 1}, today=TODAY)
    assert not result.ok


# --- quarantine --------------------------------------------------------------------


def test_unexpired_quarantine_covers_its_cases():
    reg = _doc(_entry("test/test_a.py", 10, quarantine=_quarantine(["test_x", "test_y"])),
               *[_entry(f"test/test_f{i}.py", 100) for i in range(3)])
    counts = {"test/test_a.py": 8, **{f"test/test_f{i}.py": 100 for i in range(3)}}
    result = _gate(reg, counts)
    assert result.ok, result.problems


def test_quarantine_covers_no_more_than_its_cases():
    reg = _doc(_entry("test/test_a.py", 10, quarantine=_quarantine(["test_x"])),
               *[_entry(f"test/test_f{i}.py", 100) for i in range(3)])
    counts = {"test/test_a.py": 8, **{f"test/test_f{i}.py": 100 for i in range(3)}}
    assert not _gate(reg, counts).ok


def test_expired_quarantine_counts_as_loss():
    q = _quarantine(["test_x"], since="2026-10-10", expires="2026-10-24")
    reg = _doc(_entry("test/test_a.py", 10, quarantine=q), *[_entry(f"test/test_f{i}.py", 100) for i in range(3)])
    counts = {"test/test_a.py": 9, **{f"test/test_f{i}.py": 100 for i in range(3)}}
    result = _gate(reg, counts)
    assert not result.ok
    assert any("test/test_a.py" in p and "expired" in p for p in result.problems), result.problems
    # The same record is honoured on its last day.
    assert _gate(reg, counts, today=datetime.date(2026, 10, 24)).ok


def test_quarantine_above_cap_fails():
    # Case cap: 1% of 1,000 floor cases is 10; 11 quarantined cases fail.
    big = [_entry(f"test/test_f{i}.py", 100) for i in range(9)]
    over = _doc(_entry("test/test_a.py", 100, quarantine=_quarantine([f"c{i}" for i in range(11)])), *big)
    result = _gate(over, {e["path"]: e["min_executed"] for e in over["file"]})
    assert not result.ok
    assert any("1%" in p for p in result.problems), result.problems
    at_cap = _doc(_entry("test/test_a.py", 100, quarantine=_quarantine([f"c{i}" for i in range(10)])), *big)
    assert _gate(at_cap, {e["path"]: e["min_executed"] for e in at_cap["file"]}).ok

    # File cap: 4 quarantined files fail even when the case share is tiny.
    files = [_entry(f"test/test_q{i}.py", 100, quarantine=_quarantine(["c"])) for i in range(4)]
    many = _doc(*files, *[_entry(f"test/test_f{i}.py", 100) for i in range(96)])
    result = _gate(many, {e["path"]: e["min_executed"] for e in many["file"]})
    assert not result.ok
    assert any("3 files" in p for p in result.problems), result.problems
    three = _doc(*files[:3], *[_entry(f"test/test_f{i}.py", 100) for i in range(96)])
    assert _gate(three, {e["path"]: e["min_executed"] for e in three["file"]}).ok


def test_expired_quarantines_do_not_count_toward_the_cap():
    files = [_entry(f"test/test_q{i}.py", 100, quarantine=_quarantine(["c"])) for i in range(3)]
    stale = _entry("test/test_q3.py", 100, quarantine=_quarantine(["c"], since="2026-10-01", expires="2026-10-15"))
    reg = _doc(*files, stale, *[_entry(f"test/test_f{i}.py", 100) for i in range(96)])
    # Every file at its floor: the stale record covers nothing and the cap holds.
    assert _gate(reg, {e["path"]: e["min_executed"] for e in reg["file"]}).ok


def test_future_dated_quarantine_is_not_active():
    # Review T07-1: a quarantine that has not started yet covers nothing. On the
    # real registry, test-agent-iri.sh dropping 62 vs its floor of 63 under a
    # 2030 record must fail today, not pass for three years.
    reg = registry_lib.load()
    e = next(x for x in reg["file"] if x["path"] == "bin/tmux/test-agent-iri.sh")
    e["quarantine"] = _quarantine(["test_x"], since="2030-01-01", expires="2030-01-14")
    counts = {x["path"]: x["min_executed"] for x in reg["file"]
              if x.get("shard") == e["shard"] and "disposition" not in x}
    counts[e["path"]] = e["min_executed"] - 1
    result = count_gate.gate(reg, counts, today=datetime.date(2026, 10, 30), shard=e["shard"])
    assert not result.ok, result.warnings
    assert any(e["path"] in p and "2030-01-01" in p for p in result.problems), result.problems


def test_a_quarantine_is_active_only_from_since_to_expires():
    q = _quarantine(["c"], since="2026-10-20", expires="2026-11-03")
    assert not count_gate._active(q, datetime.date(2026, 10, 19))
    assert count_gate._active(q, datetime.date(2026, 10, 20))
    assert count_gate._active(q, datetime.date(2026, 11, 3))
    assert not count_gate._active(q, datetime.date(2026, 11, 4))


def test_validate_rejects_a_quarantine_that_starts_after_today():
    reg = _doc(_entry("test/test_a.py", 5, quarantine=_quarantine(["c"], since="2026-10-30",
                                                                   expires="2026-11-05")))
    problems = registry_lib.validate(reg, today=datetime.date(2026, 10, 29))
    assert any("quarantine" in p and "2026-10-30" in p for p in problems), problems
    # Starting today is allowed.
    assert registry_lib.validate(reg, today=datetime.date(2026, 10, 30)) == []


def test_future_dated_quarantines_do_not_count_toward_the_cap():
    # Bypassing validation (the gate validates first), a not-yet-started record
    # must still not count as active for the caps.
    files = [_entry(f"test/test_q{i}.py", 100, quarantine=_quarantine(["c"])) for i in range(3)]
    early = _entry("test/test_q3.py", 100, quarantine=_quarantine(["c"], since="2030-01-01",
                                                                    expires="2030-01-14"))
    reg = _doc(*files, early, *[_entry(f"test/test_f{i}.py", 100) for i in range(96)])
    assert count_gate.cap_problems(reg, TODAY) == []


@pytest.mark.parametrize("bad", [
    {"cases": []},
    {"reason": "short"},
    {"approved_by": ""},
    {"approved_by": "not a login!"},
    {"since": "29/10/2026"},
    {"expires": "2026-13-01"},
    {"extra": "field"},
])
def test_schema_rejects_a_bad_quarantine(bad):
    q = _quarantine(["c"])
    q.update(bad)
    assert registry_lib.validate(_doc(_entry("test/test_a.py", 5, quarantine=q)))


@pytest.mark.parametrize("since, expires", [
    ("2026-10-01", "2026-10-16"),  # 15 days: longer than the 14-day limit
    ("2026-10-20", "2026-10-19"),  # expires before it starts
])
def test_quarantine_lasts_at_most_14_days(since, expires):
    reg = _doc(_entry("test/test_a.py", 5, quarantine=_quarantine(["c"], since=since, expires=expires)))
    assert any("quarantine" in p for p in registry_lib.validate(reg))


def test_quarantine_cannot_cover_more_cases_than_the_floor():
    reg = _doc(_entry("test/test_a.py", 2, quarantine=_quarantine(["a", "b", "c"])))
    assert any("quarantine" in p for p in registry_lib.validate(reg))


def test_a_dispositioned_file_cannot_also_be_quarantined():
    reg = _doc(_entry("test/test_a.py", 2, quarantine=_quarantine(["a"]),
                      disposition={"kind": "parked", "reason": "parked until the backend returns"}))
    assert any("quarantine" in p for p in registry_lib.validate(reg))


# --- ratchet -----------------------------------------------------------------------

_REG_TEXT = '''schema_version = 1
baseline_run = "run-1"

[[file]]
path = "test/test_a.py"
lane = "H"
harness = "none"
kiro_auth = false
supervisor = false
needs_claude = false
needs_kirocrew = false
needs_neptune = false
baseline = "new"

[[file]]
path = "test/test_b.py"
lane = "H"
harness = "none"
kiro_auth = false
supervisor = false
needs_claude = false
needs_kirocrew = false
needs_neptune = false
baseline = "new"
'''

# The floors of _REG_TEXT, in the floors baseline (tests/floors-baseline.toml).
_FLOORS_TEXT = '''schema_version = 1

[min_executed]
"test/test_a.py" = 100
"test/test_b.py" = 7
'''

_RATCHET_DIFF = '''--- a/tests/floors-baseline.toml
+++ b/tests/floors-baseline.toml
@@ -1,5 +1,5 @@
 schema_version = 1
 
 [min_executed]
-"test/test_a.py" = 100
+"test/test_a.py" = 110
 "test/test_b.py" = 7
'''


def _merged(floors_text=_FLOORS_TEXT, reg_text=_REG_TEXT):
    import tomllib
    return registry_lib.merge_floors(tomllib.loads(reg_text), tomllib.loads(floors_text))


def test_growth_emits_exact_registry_ratchet_diff():
    reg = _merged()
    counts = {"test/test_a.py": 110, "test/test_b.py": 7}
    result = _gate(reg, counts)
    assert result.ok
    assert result.ratchet == {"test/test_a.py": (100, 110)}
    assert any("test/test_a.py" in w and "by 10" in w for w in result.warnings), result.warnings
    diff = count_gate.ratchet_diff(_FLOORS_TEXT, result.ratchet)
    assert diff == _RATCHET_DIFF

    # Applying the diff raises the floor; a later drop back to 100 fails.
    raised = _merged(count_gate.apply_ratchet(_FLOORS_TEXT, result.ratchet))
    assert registry_lib.history_problems(reg, raised) == []
    assert _gate(raised, counts, base=reg).ok
    assert not _gate(raised, {"test/test_a.py": 100, "test/test_b.py": 7}, base=raised).ok


def test_no_growth_emits_no_diff():
    reg = _merged()
    result = _gate(reg, {"test/test_a.py": 100, "test/test_b.py": 7})
    assert result.ratchet == {}
    assert count_gate.ratchet_diff(_FLOORS_TEXT, result.ratchet) == ""


def test_ratchet_never_lowers_and_rejects_unknown_paths():
    with pytest.raises(ValueError):
        count_gate.apply_ratchet(_FLOORS_TEXT, {"test/test_a.py": (100, 90)})
    with pytest.raises(ValueError):
        count_gate.apply_ratchet(_FLOORS_TEXT, {"test/test_zz.py": (1, 2)})


def test_ratchet_against_the_real_baseline_touches_one_line():
    text = registry_lib.FLOORS_PATH.read_text(encoding="utf-8")
    import tomllib
    path, floor = next(iter(tomllib.loads(text)["min_executed"].items()))
    diff = count_gate.ratchet_diff(text, {path: (floor, floor + 5)})
    minus = [line for line in diff.splitlines() if line.startswith("-") and not line.startswith("---")]
    plus = [line for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++")]
    assert minus == [f'-"{path}" = {floor}']
    assert plus == [f'+"{path}" = {floor + 5}']


def test_ratchet_leaves_out_a_floor_still_in_its_registry_entry():
    floors = {"min_executed": {"test/test_a.py": 100}}
    inside, inline = count_gate.baselined(
        {"test/test_a.py": (100, 110), "test/test_new.py": (3, 4)}, {}, floors)
    assert inside == {"test/test_a.py": (100, 110)} and inline == {"test/test_new.py": (3, 4)}


# --- command line ------------------------------------------------------------------


def test_cli_exit_codes_and_ratchet_file(tmp_path):
    reg = tmp_path / "registry.toml"
    reg.write_text(_REG_TEXT, encoding="utf-8")
    (tmp_path / "floors-baseline.toml").write_text(_FLOORS_TEXT, encoding="utf-8")
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"test/test_a.py": 110, "test/test_b.py": 7}))
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"test/test_a.py": 120, "test/test_b.py": 6}))
    out = tmp_path / "ratchet.diff"
    env = {**os.environ, "NM_REGISTRY_BASE_FILE": str(reg)}

    def run(counts, *extra):
        return subprocess.run(
            [sys.executable, os.path.join(ROOT, "tests", "count_gate.py"), "--registry", str(reg),
             "--counts", str(counts), "--today", "2026-10-29", *extra],
            capture_output=True, text=True, env=env, cwd=tmp_path)

    ok = run(good, "--ratchet-diff", str(out))
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert out.read_text(encoding="utf-8") == _RATCHET_DIFF
    failed = run(bad)
    assert failed.returncode == 1
    assert "test/test_b.py" in failed.stdout + failed.stderr


# --- dispositions new versus the base --------------------------------------

_PARKED = {"kind": "parked", "reason": "parked until the backend returns"}


def test_a_disposition_new_versus_base_is_warned():
    base = _doc(_entry("test/test_a.py", 3), _entry("test/test_old.py", 20))
    head = _doc(_entry("test/test_a.py", 3), _entry("test/test_old.py", 20, disposition=_PARKED))
    result = _gate(head, {"test/test_a.py": 3}, base=base)
    assert result.ok, result.problems
    assert any("test/test_old.py" in w and "disposition" in w and "new" in w
               for w in result.warnings), result.warnings


def test_a_disposition_already_in_base_is_not_warned():
    reg = _doc(_entry("test/test_a.py", 3), _entry("test/test_old.py", 20, disposition=_PARKED))
    result = _gate(reg, {"test/test_a.py": 3}, base=reg)
    assert result.ok and not any("disposition" in w for w in result.warnings), result.warnings


def test_a_changed_disposition_kind_is_warned():
    base = _doc(_entry("test/test_old.py", 20, disposition=_PARKED), _entry("test/test_new.py", 5))
    head = _doc(_entry("test/test_new.py", 5), _entry("test/test_old.py", 20,
                       disposition={"kind": "superseded", "reason": "replaced by test_new.py",
                                    "superseded_by": ["test/test_new.py"]}))
    result = _gate(head, {"test/test_new.py": 5}, base=base)
    assert any("test/test_old.py" in w and "changed" in w for w in result.warnings), result.warnings


def test_a_new_file_registered_with_a_disposition_is_warned():
    base = _doc(_entry("test/test_a.py", 3))
    head = _doc(_entry("test/test_a.py", 3), _entry("test/test_new.py", 5, disposition=_PARKED))
    result = _gate(head, {"test/test_a.py": 3}, base=base)
    assert any("test/test_new.py" in w and "disposition" in w for w in result.warnings), result.warnings


def test_no_base_no_disposition_warning():
    reg = _doc(_entry("test/test_old.py", 20, disposition=_PARKED))
    assert not any("disposition" in w for w in _gate(reg, {}).warnings)


def test_cli_ratchet_error_exits_2_without_traceback(tmp_path):
    # TOML allows ``"test/test_a.py"=100``; the ratchet writer only edits the
    # canonical ``"path" = N`` line, so it cannot place the diff.
    reg = tmp_path / "registry.toml"
    reg.write_text(_REG_TEXT, encoding="utf-8")
    (tmp_path / "floors-baseline.toml").write_text(
        _FLOORS_TEXT.replace('"test/test_a.py" = 100', '"test/test_a.py"=100'), encoding="utf-8")
    counts = tmp_path / "c.json"
    counts.write_text(json.dumps({"test/test_a.py": 110, "test/test_b.py": 7}))
    out = tmp_path / "ratchet.diff"
    env = {**os.environ, "NM_REGISTRY_BASE_FILE": str(reg)}
    r = subprocess.run(
        [sys.executable, os.path.join(ROOT, "tests", "count_gate.py"), "--registry", str(reg),
         "--counts", str(counts), "--today", "2026-10-29", "--ratchet-diff", str(out)],
        capture_output=True, text=True, env=env, cwd=tmp_path)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "Traceback" not in r.stderr
    assert "test/test_a.py" in r.stderr and "ratchet" in r.stderr


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))


# --- hosted floors (per-part floors of H/T files) -----------------------------


def test_hosted_run_holds_an_h_t_file_to_its_hosted_floor():
    reg = _doc(_entry("test/test_a.py", 9, lane="H/T", hosted_min_executed=6),
               _entry("test/test_b.py", 4))
    assert _gate(reg, {"test/test_a.py": 6, "test/test_b.py": 4}, hosted=True).ok
    low = _gate(reg, {"test/test_a.py": 5, "test/test_b.py": 4}, hosted=True)
    assert low.problems == ["test/test_a.py: executed 5 < hosted_min_executed 6 with no "
                            "disposition or quarantine"]
    # The trusted lane keeps the whole-file floor.
    assert not _gate(reg, {"test/test_a.py": 6, "test/test_b.py": 4}).ok
    assert not _gate(reg, {"test/test_a.py": 6, "test/test_b.py": 3}, hosted=True).ok


def test_hosted_ratchet_raises_the_hosted_floor_line():
    reg = _doc(_entry("test/test_a.py", 9, lane="H/T", hosted_min_executed=6))
    res = _gate(reg, {"test/test_a.py": 7}, hosted=True)
    assert res.ok and res.ratchet == {"test/test_a.py": (6, 7)}
    assert res.ratchet_fields == {"test/test_a.py": "hosted_min_executed"}
    assert "raise hosted_min_executed" in res.warnings[0]
    text = ('[min_executed]\n"test/test_a.py" = 9\n\n'
            '[hosted_min_executed]\n"test/test_a.py" = 6\n')
    assert count_gate.apply_ratchet(text, res.ratchet, res.ratchet_fields) == (
        '[min_executed]\n"test/test_a.py" = 9\n\n[hosted_min_executed]\n"test/test_a.py" = 7\n')
    with pytest.raises(ValueError):
        count_gate.apply_ratchet(text, {"test/test_a.py": (6, 7)})  # min_executed is 9


# ── is_git_checkout (tests/fleet_env.py): the skip decision of the base-ref tests above ──

def test_is_git_checkout_false_without_dot_git(tmp_path):
    """An export of the source has no .git: the git-only checks may skip."""
    assert is_git_checkout(tmp_path) is False


@pytest.mark.skipif(not git_available(), reason="git binary not available on this host")
def test_is_git_checkout_true_for_a_repository(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    assert is_git_checkout(tmp_path) is True


@pytest.mark.skipif(not git_available(), reason="git binary not available on this host")
def test_is_git_checkout_raises_when_git_cannot_read_dot_git(tmp_path):
    """A .git that git cannot read is a real checkout gone wrong, never an
    export: the callers would skip on False, so it raises instead."""
    (tmp_path / ".git").write_text("gitdir: /nonexistent/nm-fleet-env-check\n")
    with pytest.raises(RuntimeError, match="exists but git cannot read it"):
        is_git_checkout(tmp_path)
