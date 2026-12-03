# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Policy tests for the test registry tests/registry.toml (R13, R12).

The registry is the one authoritative list of test files: every lane's
selection is generated from it, and its ``min_executed`` column is the
per-file floor of the count gate. These tests check its shape only; they
read no internal file. The baseline comparison lives with the internal
baseline fixture (edition/test/test_registry_baseline.py).

Planted ids and markers are built by concatenation, so this file never
contains a literal one itself.
"""
import json
import os
import shutil
import sys
import tomllib

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tests import registry_lib  # noqa: E402
from tests.fleet_env import is_git_checkout  # noqa: E402

DISPOSED = {"test/test_procedure_run_integ.py", "test/test_worker_contract_kiro_v3.py",
            "bin/tmux/test-workspace-trust-live.sh",
            "integrations/kirocrew/test/test_e2e_isolated.py",
            "integrations/kirocrew/test/test_manifest.py",
            "integrations/kirocrew/test/test_hook_swap_safety.py",
            "test/test_control_integ_kiro_cli.py",
            "test/test_control_integ_claude_code.py"}


@pytest.fixture(scope="module")
def registry():
    return registry_lib.load()


@pytest.fixture(scope="module")
def tree_registry():
    """The registry that lists the tree under test: the public one on the
    public export (hosted mode), both registries in the internal tree, where
    edition/test/registry.internal.toml lists the files under internal roots."""
    return registry_lib.load_combined(ROOT)


def _entry(**over):
    base = {
        "path": "test/test_example.py",
        "lane": "H",
        "harness": "none",
        "kiro_auth": False,
        "supervisor": False,
        "needs_claude": False,
        "needs_kirocrew": False,
        "needs_neptune": False,
        "min_executed": 3,
        "baseline": "new",
    }
    base.update(over)
    return base


def _doc(*entries):
    return {"schema_version": registry_lib.SCHEMA_VERSION, "baseline_run": "run-1", "file": list(entries)}


# --- inventory ---------------------------------------------------------------


def test_every_test_file_in_tree_listed_exactly_once(tree_registry):
    tree = registry_lib.discover_test_files(ROOT)
    assert len(tree) > 200, "discovery found too few files; the glob is broken"
    missing, extra, dups = registry_lib.inventory_problems(tree_registry, tree)
    assert not missing, f"test files with no registry entry: {missing}"
    assert not extra, f"registry entries with no file: {extra}"
    assert not dups, f"files listed more than once: {dups}"


def test_inventory_check_catches_missing_extra_and_duplicate():
    tree = ["test/test_a.py", "test/test_b.py"]
    reg = _doc(_entry(path="test/test_a.py"), _entry(path="test/test_a.py"), _entry(path="test/test_c.py"))
    missing, extra, dups = registry_lib.inventory_problems(reg, tree)
    assert missing == ["test/test_b.py"]
    assert extra == ["test/test_c.py"]
    assert dups == ["test/test_a.py"]


def test_discovery_uses_the_glob_not_a_list(tmp_path):
    # A file added to the tree is discovered without touching registry_lib.
    for rel in ("test/test_one.py", "test/_batch9_tests.py", "test/test_all.py", "test/helper.py",
                "integrations/kirocrew/test/test_k.py", "bin/tmux/test-x.sh", "bin/tmux/test-lib.sh"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("")
    (tmp_path / "bin/tmux/run-tests-safe.sh").write_text('source "$(dirname "$0")/test-lib.sh"\n')
    assert registry_lib.discover_test_files(tmp_path) == [
        "bin/tmux/test-x.sh",
        "integrations/kirocrew/test/test_k.py",
        "test/_batch9_tests.py",
        "test/test_one.py",
    ]


# Directory names whose test-named files are data, never tests: sample trees,
# virtualenvs, caches. Independent of registry_lib on purpose.
_NOT_TEST_DIRS = {"fixtures", "__pycache__", "node_modules", "build", "dist", "venv"}


def _independent_inventory(root):
    """Every test-named file under ``root``, found without registry_lib."""
    out = []
    for pattern in ("test_*.py", "_batch*_tests.py"):
        for p in root.rglob(pattern):
            rel = p.relative_to(root)
            if any(part in _NOT_TEST_DIRS or part.startswith(".") for part in rel.parts[:-1]):
                continue
            if rel.as_posix() == "test/test_all.py":
                continue
            out.append(rel.as_posix())
    return sorted(out)


def test_discovery_covers_every_test_root_in_the_tree():
    # Every test-named Python file in the tree, wherever it lives (test/ci/,
    # edition/test/, ci/trusted/test/ ...), is discovered and so must have an
    # entry. A test moved into a subdirectory cannot leave the inventory.
    from pathlib import Path

    found = set(registry_lib.discover_test_files(ROOT))
    expected = set(_independent_inventory(Path(ROOT)))
    assert expected - found == set(), f"test files outside discovery: {sorted(expected - found)}"
    # A nested public file is in every tree. The internal nested file is
    # asserted only where its root exists: edition/** is internal, so the
    # public export has no edition/test/ and naming it there would fail a
    # correct discovery (public-export group E).
    nested = ["test/ci/test_registry_schema.py"]
    if (Path(ROOT) / "edition" / "test").is_dir():
        nested.append("edition/test/test_registry_baseline.py")
    for rel in nested:
        assert rel in found, rel


def test_discovery_recurses_and_skips_fixture_trees(tmp_path):
    for rel in ("test/sub/test_moved.py", "test/ci/test_policy.py", "edition/test/test_e.py",
                "ci/trusted/test/test_t.py", "edition/test/fixtures/tree/test/test_data.py",
                ".venv/lib/test_vendored.py", "pkg/__pycache__/test_cached.py",
                "node_modules/x/test_js.py", "test/test_all.py"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("")
    assert registry_lib.discover_test_files(tmp_path) == [
        "ci/trusted/test/test_t.py",
        "edition/test/test_e.py",
        "test/ci/test_policy.py",
        "test/sub/test_moved.py",
    ]


def test_moving_a_test_into_a_subdirectory_fails_inventory(tmp_path):
    # Reproduces the review bypass: move a registered file into test/sub/ and
    # drop its entry. The moved file is still discovered, so it is "missing".
    (tmp_path / "test" / "sub").mkdir(parents=True)
    (tmp_path / "test" / "sub" / "test_edition_contract.py").write_text("")
    tree = registry_lib.discover_test_files(tmp_path)
    missing, extra, _ = registry_lib.inventory_problems(_doc(), tree)
    assert missing == ["test/sub/test_edition_contract.py"]


# --- schema ------------------------------------------------------------------


def test_registry_validates_against_schema(registry):
    assert registry_lib.validate(registry) == []


@pytest.mark.parametrize(
    "bad",
    [
        {"lane": "X"},
        {"harness": "selenium"},
        {"min_executed": 0},
        {"kiro_auth": "yes"},
        {"baseline": "guess"},
        {"unknown_column": 1},
    ],
)
def test_schema_rejects_bad_entries(bad):
    assert registry_lib.validate(_doc(_entry(**bad))), f"accepted {bad}"


def test_schema_rejects_missing_required_column():
    entry = _entry()
    del entry["min_executed"]
    assert registry_lib.validate(_doc(entry))


def test_semantic_checks_flags_and_shards():
    # A key flag needs a shard to carry it; a via file must be registered.
    problems = registry_lib.validate(_doc(_entry(kiro_auth=True)))
    assert any("shard" in p for p in problems), problems
    problems = registry_lib.validate(_doc(_entry(shard="s-1", via="test/test_missing.py")))
    assert any("via" in p for p in problems), problems


def test_shard_flags_agree_within_a_shard(registry):
    # A shard's flags are one value per shard; files must not disagree.
    by_shard = {}
    for e in registry["file"]:
        if "shard" in e and "via" not in e:
            flags = tuple(e[k] for k in registry_lib.SHARD_FLAGS)
            by_shard.setdefault(e["shard"], set()).add(flags)
    assert by_shard
    assert {s: f for s, f in by_shard.items() if len(f) > 1} == {}


def test_schema_file_is_the_one_validate_uses():
    with open(registry_lib.SCHEMA_PATH, encoding="utf-8") as fh:
        schema = json.load(fh)
    assert schema["properties"]["schema_version"]["const"] == registry_lib.SCHEMA_VERSION


# --- change rules against the base revision -----------------------------------
#
# Floors are append-only: a file registered in the base revision may only leave
# the registry with a [[removed]] record carrying a reason, and its floor may
# only drop with a new floor_reason. A file registered in this change gets its
# current collected count as its floor.


def _reg(*entries, removed=()):
    doc = _doc(*entries)
    if removed:
        doc["removed"] = list(removed)
    return doc


def test_deleting_a_registered_file_without_a_reason_fails():
    base = _reg(_entry(path="test/test_a.py"), _entry(path="test/test_b.py"))
    head = _reg(_entry(path="test/test_a.py"))
    problems = registry_lib.history_problems(base, head)
    assert any("test/test_b.py" in p and "removed" in p for p in problems), problems


def test_deleting_a_registered_file_with_a_reason_passes():
    base = _reg(_entry(path="test/test_a.py"), _entry(path="test/test_b.py"))
    head = _reg(_entry(path="test/test_a.py"),
                removed=[{"path": "test/test_b.py", "reason": "merged into test_a, same cases"}])
    assert registry_lib.validate(head) == []
    assert registry_lib.history_problems(base, head) == []


def test_renaming_a_registered_file_needs_a_reason_and_a_new_floor():
    base = _reg(_entry(path="test/test_a.py", min_executed=9))
    renamed = _reg(_entry(path="test/test_a2.py", min_executed=9))
    problems = registry_lib.history_problems(base, renamed)
    assert any("test/test_a.py" in p for p in problems), problems
    ok = _reg(_entry(path="test/test_a2.py", min_executed=9),
              removed=[{"path": "test/test_a.py", "reason": "renamed to test_a2.py"}])
    assert registry_lib.history_problems(base, ok) == []
    # The renamed file is a new registration: its floor is checked against its count.
    assert registry_lib.new_entries(base, ok) == [ok["file"][0]]


def test_lowering_a_floor_needs_a_new_floor_reason():
    base = _reg(_entry(path="test/test_a.py", min_executed=9))
    lowered = _reg(_entry(path="test/test_a.py", min_executed=1))
    problems = registry_lib.history_problems(base, lowered)
    assert any("test/test_a.py" in p and "floor_reason" in p for p in problems), problems
    reasoned = _reg(_entry(path="test/test_a.py", min_executed=1,
                           floor_reason="eight cases moved to test_b.py"))
    assert registry_lib.validate(reasoned) == []
    assert registry_lib.history_problems(base, reasoned) == []


def test_a_reused_floor_reason_does_not_lower_again():
    base = _reg(_entry(path="test/test_a.py", min_executed=5, floor_reason="eight cases moved out"))
    head = _reg(_entry(path="test/test_a.py", min_executed=2, floor_reason="eight cases moved out"))
    assert registry_lib.history_problems(base, head)


def test_raising_a_floor_needs_no_reason():
    base = _reg(_entry(path="test/test_a.py", min_executed=3))
    head = _reg(_entry(path="test/test_a.py", min_executed=8))
    assert registry_lib.history_problems(base, head) == []


def test_a_file_registered_after_the_baseline_is_marked_new():
    base = _reg(_entry(path="test/test_a.py"))
    head = _reg(_entry(path="test/test_a.py"), _entry(path="test/test_b.py", baseline="static"))
    problems = registry_lib.history_problems(base, head)
    assert any("test/test_b.py" in p and "new" in p for p in problems), problems


def test_removed_record_must_not_name_a_registered_file():
    head = _reg(_entry(path="test/test_a.py"),
                removed=[{"path": "test/test_a.py", "reason": "still here, this is wrong"}])
    assert any("removed" in p for p in registry_lib.validate(head))


@pytest.mark.parametrize("bad", [{"reason": "short"}, {"why": "a field the schema lacks"}, {}])
def test_schema_rejects_a_removed_record_without_a_reason(bad):
    assert registry_lib.validate(_reg(_entry(), removed=[{"path": "test/test_gone.py", **bad}]))


def test_schema_rejects_a_short_floor_reason():
    assert registry_lib.validate(_doc(_entry(floor_reason="less")))


def test_registration_floor_must_equal_current_count():
    new = [_entry(path="test/test_a.py", min_executed=4), _entry(path="test/test_b.py", min_executed=1),
           _entry(path="test/test_c.py", min_executed=1), _entry(path="test/test_d.py", min_executed=1)]
    counts = {"test/test_a.py": 4, "test/test_b.py": 6, "test/test_c.py": None, "test/test_d.py": 0}
    problems = registry_lib.registration_problems(new, counts)
    assert not any("test/test_a.py" in p for p in problems)
    assert any("test/test_b.py" in p and "6" in p for p in problems), problems
    assert any("test/test_c.py" in p and "collect" in p for p in problems), problems
    assert any("test/test_d.py" in p for p in problems), problems


def test_count_cases_reports_a_collection_error_not_zero(tmp_path):
    (tmp_path / "test").mkdir()
    (tmp_path / "test" / "test_ok.py").write_text("def test_a():\n    pass\n\ndef test_b():\n    pass\n")
    (tmp_path / "test" / "test_broken.py").write_text("import no_such_module_for_registry\n")
    (tmp_path / "bin" / "tmux").mkdir(parents=True)
    (tmp_path / "bin" / "tmux" / "test-x.sh").write_text("check one\ncheck two\ncheck three\n")
    counts = registry_lib.count_cases(
        tmp_path, ["test/test_ok.py", "test/test_broken.py", "bin/tmux/test-x.sh"])
    assert counts == {"test/test_ok.py": 2, "test/test_broken.py": None, "bin/tmux/test-x.sh": 3}


def _require_base_registry():
    """Skip when base_registry has neither git nor NM_REGISTRY_BASE_FILE."""
    if not os.environ.get("NM_REGISTRY_BASE_FILE") and not is_git_checkout(ROOT):
        pytest.skip("no git checkout or no git binary, and NM_REGISTRY_BASE_FILE unset "
                    "(an archive or export of the source has no .git): no base registry "
                    "to compare with")


def test_registry_changes_since_base_carry_reasons(tree_registry):
    _require_base_registry()
    # Both registries on both sides, so a file that moved from the public
    # registry to the internal one is followed, not lost.
    _label, base = registry_lib.base_registry(ROOT, combined=True)
    assert registry_lib.history_problems(base, tree_registry) == []


def test_files_registered_since_base_have_their_current_count_as_floor(tree_registry):
    _require_base_registry()
    label, base = registry_lib.base_registry(ROOT, combined=True)
    new = [e for e in registry_lib.new_entries(base, tree_registry) if e["baseline"] == "new"]
    counts = registry_lib.count_cases(ROOT, [e["path"] for e in new])
    assert registry_lib.registration_problems(new, counts) == [], f"base {label}"


# --- dispositions ------------------------------------------------------------


def test_dispositions_name_only_procedure_run_integ_and_worker_contract_kiro_v3(registry):
    disposed = {e["path"]: e["disposition"] for e in registry["file"] if "disposition" in e}
    assert set(disposed) == DISPOSED
    for path, d in disposed.items():
        assert d["reason"].strip(), path
        entry = next(e for e in registry["file"] if e["path"] == path)
        assert "shard" not in entry, f"{path} is disposed but still scheduled"
    split = disposed["test/test_procedure_run_integ.py"]
    assert split["kind"] == "superseded"
    listed = {e["path"] for e in registry["file"]}
    assert len(split["superseded_by"]) == 6
    assert set(split["superseded_by"]) <= listed
    assert disposed["test/test_worker_contract_kiro_v3.py"]["kind"] == "parked"
    assert disposed["bin/tmux/test-workspace-trust-live.sh"]["kind"] == "parked"
    assert disposed["integrations/kirocrew/test/test_e2e_isolated.py"]["kind"] == "parked"
    assert disposed["integrations/kirocrew/test/test_manifest.py"]["kind"] == "parked"
    assert disposed["integrations/kirocrew/test/test_hook_swap_safety.py"]["kind"] == "parked"
    assert disposed["test/test_control_integ_kiro_cli.py"]["kind"] == "parked"
    assert disposed["test/test_control_integ_claude_code.py"]["kind"] == "parked"


def test_undisposed_files_outside_lane_i_are_scheduled(registry):
    # Every file a lane must run either has a shard, or a via file that does,
    # or sits in a root the hosted lane runs whole ([roots].hosted; that the
    # hosted workflow really runs those roots is test_test_roots.py's check).
    shards = {e["path"]: e.get("shard") for e in registry["file"]}
    hosted = set(registry_lib.hosted_roots(registry))
    # A file no lane runs yet must say so in ``unscheduled``, with a reason.
    unscheduled = [
        e["path"]
        for e in registry["file"]
        if "disposition" not in e and "unscheduled" not in e and e["lane"] != "I"
        and not (e.get("shard") or shards.get(e.get("via")))
        and registry_lib.root_of(e["path"]) not in hosted
    ]
    assert unscheduled == []


def test_unscheduled_files_have_no_shard():
    problems = registry_lib.validate(_doc(_entry(shard="s-1", unscheduled="no lane runs this directory yet")))
    assert any("unscheduled" in p for p in problems), problems
    assert registry_lib.validate(_doc(_entry(unscheduled="short")))


# --- public content ----------------------------------------------------------


def _registry_texts():
    out = {}
    for path in (registry_lib.REGISTRY_PATH, registry_lib.SCHEMA_PATH, registry_lib.FLOORS_PATH):
        with open(path, encoding="utf-8") as fh:
            out[path] = fh.read()
    return out


def test_registry_carries_no_internal_ticket_or_graph_id():
    for path, text in _registry_texts().items():
        assert registry_lib.find_internal_ids(text) == [], path


@pytest.mark.parametrize(
    "planted",
    [
        "T-" + "59652393",
        "EV-" + "4022a221",
        "I-" + "2c4711aa",
        "D-" + "96a2d219",
        "CR-" + "317534206",
        "1234" + "56789012",
        "https://code." + "amazon" + ".com/x",
        "task" + "ei." + "amazon" + ".dev/tasks/X",
    ],
)
def test_planted_internal_id_fails(tmp_path, planted):
    copy = tmp_path / "registry.toml"
    shutil.copy(registry_lib.REGISTRY_PATH, copy)
    text = copy.read_text(encoding="utf-8").replace(
        'kind = "parked"', f'kind = "parked"\n# see {planted}', 1
    )
    copy.write_text(text, encoding="utf-8")
    assert registry_lib.find_internal_ids(copy.read_text(encoding="utf-8")), planted
    assert tomllib.loads(text)  # still valid TOML: the scan, not the parser, catches it


def test_combine_without_an_internal_registry_returns_a_copy_of_public():
    # The public export has no edition/test/registry.internal.toml, so
    # load_internal returns None and combine must not touch it.
    public = _doc(_entry())
    public["roots"] = {"paths": ["test"], "hosted": ["test"]}
    doc = registry_lib.combine(public, None)
    assert doc == public
    assert doc is not public and doc["file"] is not public["file"]


def test_load_combined_reads_a_tree_without_an_internal_registry(tmp_path):
    # The public-export (hosted) path: only tests/registry.toml exists.
    (tmp_path / "tests").mkdir()
    shutil.copy(registry_lib.REGISTRY_PATH, tmp_path / "tests" / "registry.toml")
    shutil.copy(registry_lib.FLOORS_PATH, tmp_path / "tests" / "floors-baseline.toml")
    assert not (tmp_path / "edition").exists()
    doc = registry_lib.load_combined(tmp_path)
    assert registry_lib.entries(doc) == registry_lib.entries(registry_lib.load())


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))


# --- hosted floors of H/T files (per-part floors, test-plan H/T row) ---------


def test_hosted_floor_only_on_h_t_and_not_above_min_executed():
    ok = _reg(_entry(path="test/test_a.py", lane="H/T", min_executed=9, hosted_min_executed=6))
    assert registry_lib.validate(ok) == []
    for lane in ("H", "T", "H?", "H/I"):
        bad = _reg(_entry(path="test/test_a.py", lane=lane, min_executed=9, hosted_min_executed=6))
        assert any("hosted_min_executed" in p for p in registry_lib.validate(bad)), lane
    above = _reg(_entry(path="test/test_a.py", lane="H/T", min_executed=9, hosted_min_executed=10))
    assert any("hosted_min_executed 10 > min_executed 9" in p for p in registry_lib.validate(above))
    zero = _reg(_entry(path="test/test_a.py", lane="H/T", min_executed=9, hosted_min_executed=0))
    assert registry_lib.validate(zero)


def test_recording_a_hosted_floor_below_the_hosted_one_needs_a_floor_reason():
    # Before, the hosted lane held the file to min_executed: a hosted floor
    # below it is a drop, under the same rule as min_executed.
    base = _reg(_entry(path="test/test_a.py", lane="H", min_executed=9))
    head = _reg(_entry(path="test/test_a.py", lane="H/T", min_executed=9, hosted_min_executed=6))
    problems = registry_lib.history_problems(base, head)
    assert any("hosted floor lowered 9 -> 6" in p for p in problems), problems
    reasoned = _reg(_entry(path="test/test_a.py", lane="H/T", min_executed=9,
                           hosted_min_executed=6, floor_reason="three cases need the graph"))
    assert registry_lib.history_problems(base, reasoned) == []


def test_lowering_a_hosted_floor_needs_a_new_floor_reason():
    base = _reg(_entry(path="test/test_a.py", lane="H/T", min_executed=9,
                       hosted_min_executed=6, floor_reason="three cases need the graph"))
    same = _reg(_entry(path="test/test_a.py", lane="H/T", min_executed=9,
                       hosted_min_executed=4, floor_reason="three cases need the graph"))
    assert any("hosted floor lowered 6 -> 4" in p
               for p in registry_lib.history_problems(base, same))
    raised = _reg(_entry(path="test/test_a.py", lane="H/T", min_executed=9,
                         hosted_min_executed=8, floor_reason="three cases need the graph"))
    assert registry_lib.history_problems(base, raised) == []
    # A file leaving the hosted lane has no hosted floor to lower.
    trusted = _reg(_entry(path="test/test_a.py", lane="T", min_executed=9,
                          floor_reason="three cases need the graph"))
    assert registry_lib.history_problems(base, trusted) == []
