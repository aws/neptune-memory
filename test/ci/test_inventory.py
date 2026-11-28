# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Inventory of every test file in the tree and the lanes that execute it (R13, R12c).

The inventory is generated from the tree, never from a hand count: the file
list comes from ``registry_lib.discover_test_files`` and each file's lanes
come from its entry in ``tests/registry.toml``. Every file must execute on at
least one lane, unless the registry records a disposition for it, and only
the two dispositions the design records are allowed (R13b).

Lanes a file executes on, derived from its registry entry:

- ``hosted``: the hosted ``unit-h`` job (lanes H, H/T, H/I in a public root,
  the same selection as ``tests/registry_gen.py``) or a root the hosted
  test-roots workflow runs whole (``[roots].hosted``). Files that are vacuous
  on a hosted runner (R12c) never count here: their cases need a graph or a
  harness the runner lacks, so a pass there executes nothing.
- ``trusted``: a trusted-lane shard (direct, or through its ``via`` wrapper).
- ``fargate``: a shard of the mirror's Fargate suite, which runs every shard
  file, including lane I files.
- ``hydra``: the Fargate lane's launcher, which the pipeline's test gate runs directly.

Public: reads only ``tests/registry.toml`` and the public part of the tree,
never ``edition/``. In the internal tree the files under internal roots are
listed in ``edition/test/registry.internal.toml`` and their inventory is
``edition/test/test_internal_inventory.py``; here they are left out, so this
file gives the same answer on the public export and on the internal tree.
"""
import builtins
import copy
import os
import shutil
import sys
from pathlib import Path

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tests import registry_lib  # noqa: E402

# Same selection as tests/registry_gen.py (kept here so this file imports no
# generator internals): lanes the hosted unit-h job runs, and lanes a trusted
# shard may run.
HOSTED_LANES = ("H", "H/T", "H/I")
TRUSTED_LANES = ("H", "H?", "H/T", "T", "H/I")

# Files that pass on a hosted runner while executing nothing (design R12c).
# They count toward the trusted and Fargate lanes only. The list is the whole
# R12c set: test/test_slack_bridge_kiro_integration.py is governed by open
# decision OD-9, and whether its entry is in the public registry follows the
# committed answer (tests/registry_gen.py places it), not this list.
HOSTED_VACUOUS = frozenset({
    "test/test_sess_09.py",
    "test/test_sess_11.py",
    "test/test_sess_12.py",
    "test/test_sess_14.py",
    "test/test_sess_15.py",
    "test/test_context_scope.py",
    "test/test_prov_attribution_walk.py",
    "test/_batch2_tests.py",
    "test/test_slack_bridge_kiro_integration.py",
})

# The Fargate lane's launcher: the pipeline's test gate runs it, it is never on a shard.
LANE_LAUNCHERS = frozenset({"ci/hydra/test_fargate_shards.py"})

# Checks that run only inside an image they test, as root (the image build's
# own check step, e.g. T61's `docker run ... pytest /opt/nm/...`). They are
# never on a shard: anywhere else they skip, which a shard would count as 0
# executed.
IMAGE_CHECKS = frozenset({"ci/trusted/test/test_shard_entrypoint_container.py"})

# The only recorded reductions (design R13b): path -> disposition kind.
RECORDED_DISPOSITIONS = {
    "test/test_procedure_run_integ.py": "superseded",
    "test/test_worker_contract_kiro_v3.py": "parked",
    "bin/tmux/test-workspace-trust-live.sh": "parked",
}


def executing_lanes(entry, registry):
    """The lanes that execute ``entry``'s cases, as a sorted list."""
    path = entry["path"]
    if "disposition" in entry:
        return []
    root = registry_lib.root_of(path)
    public_roots = set(registry_lib.roots(registry))
    lanes = set()
    if path not in HOSTED_VACUOUS:
        if entry["lane"] in HOSTED_LANES and root in public_roots:
            lanes.add("hosted")
        if root in registry_lib.hosted_roots(registry):
            lanes.add("hosted")
    if entry.get("shard"):
        lanes.add("fargate")
        if entry["lane"] in TRUSTED_LANES:
            lanes.add("trusted")
    elif entry.get("via"):
        # A wrapped file with no shard of its own runs as a case of its
        # wrapper, on the wrapper's shard.
        wrapper = next((w for w in registry_lib.entries(registry)
                        if w["path"] == entry["via"]), None)
        if wrapper and wrapper.get("shard"):
            lanes.add("fargate")
            if wrapper["lane"] in TRUSTED_LANES:
                lanes.add("trusted")
    if path in LANE_LAUNCHERS:
        lanes.add("hydra")
    if path in IMAGE_CHECKS:
        lanes.add("image")
    return sorted(lanes)


def inventory(registry, tree_files):
    """{path: lanes} for every file of the tree with a registry entry."""
    listed = {e["path"]: e for e in registry_lib.entries(registry)}
    return {p: executing_lanes(listed[p], registry) for p in tree_files if p in listed}


def inventory_problems(registry, tree_files):
    """Problems of the inventory; empty means every tree file executes somewhere.

    - a tree file with no registry entry, or an entry with no file;
    - a file listed more than once;
    - a file no lane executes that has no recorded disposition;
    - a disposition other than the recorded ones (R13b);
    - a superseding file that itself executes nowhere.
    """
    missing, extra, dups = registry_lib.inventory_problems(registry, tree_files)
    problems = [f"{p}: in the tree but not in tests/registry.toml" for p in missing]
    problems += [f"{p}: registry entry but no such file in the tree" for p in extra]
    problems += [f"{p}: listed more than once" for p in dups]
    lanes = inventory(registry, tree_files)
    for e in registry_lib.entries(registry):
        path = e["path"]
        if path not in lanes:
            continue
        disp = e.get("disposition")
        if disp is not None:
            if RECORDED_DISPOSITIONS.get(path) != disp["kind"]:
                problems.append(f"{path}: disposition {disp['kind']!r} is not one of the recorded "
                                f"dispositions {RECORDED_DISPOSITIONS}")
            for other in disp.get("superseded_by", []):
                if not lanes.get(other):
                    problems.append(f"{path}: superseded by {other}, which executes on no lane")
        elif not lanes[path]:
            why = e.get("unscheduled", "no shard, no hosted lane")
            problems.append(f"{path}: executes on no lane ({why})")
    return problems


def hosted_cases(registry, tree_files):
    """Floor cases that count toward the hosted lane (R12c)."""
    listed = {e["path"]: e for e in registry_lib.entries(registry)}
    return sum(listed[p]["min_executed"] for p, lanes in inventory(registry, tree_files).items()
               if "hosted" in lanes)


def public_tree(registry, tree_files, od_internal=frozenset()):
    """The files of ``tree_files`` under a root of the public ``registry``.

    The public export holds only these. In the internal tree the rest are
    under internal roots, or are files under a public root that an open
    decision keeps internal (``od_internal``: the ``od`` entries of the
    internal registry, which the export lacks); a file under no registered
    root at all is test_test_roots.py's failure, not this inventory's.
    """
    public_roots = set(registry_lib.roots(registry))
    return [p for p in tree_files
            if registry_lib.root_of(p) in public_roots and p not in od_internal]


def public_inventory_problems(root, od_internal=frozenset()):
    """Inventory problems of the tree at ``root`` as the public lane sees it:
    ``tests/registry.toml`` against the files under its own roots, less the
    ``od_internal`` files the export does not carry. Opens no file outside
    the public registry."""
    registry = registry_lib.load(Path(root) / "tests" / "registry.toml")
    files = public_tree(registry, registry_lib.discover_test_files(root), od_internal)
    return inventory_problems(registry, files)


# --- synthetic registries -----------------------------------------------------


def _entry(path, **over):
    e = {"path": path, "lane": "H", "harness": "none", "kiro_auth": False, "supervisor": False,
         "needs_claude": False, "needs_kirocrew": False, "needs_neptune": False,
         "min_executed": 3, "baseline": "new"}
    e.update(over)
    return e


def _doc(*entries, hosted=("test/ci",)):
    return {"schema_version": registry_lib.SCHEMA_VERSION, "baseline_run": "run-1",
            "roots": {"paths": ["test", "test/ci"], "hosted": list(hosted)},
            "file": list(entries)}


def _tree(root, *rels):
    for rel in rels:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("def test_x():\n    pass\n")
    return registry_lib.discover_test_files(root)


# --- the real tree ------------------------------------------------------------


@pytest.fixture(scope="module")
def registry():
    return registry_lib.load()


@pytest.fixture(scope="module")
def tree(registry):
    files = registry_lib.discover_test_files(ROOT)
    # Discovery must find the design-time population at least (274 files);
    # the exact number is whatever the tree holds now.
    assert len(files) >= 274, f"discovery found {len(files)} files; the glob is broken"
    return public_tree(registry, files, registry_lib.od_entry_paths(ROOT))


def test_every_tree_file_executes_on_a_lane(registry, tree):
    assert inventory_problems(registry, tree) == []
    lanes = inventory(registry, tree)
    assert sorted(lanes) == tree, "the inventory must list every tree file exactly once"


def test_only_the_recorded_dispositions_exist(registry):
    disposed = {e["path"]: e["disposition"]["kind"]
                for e in registry_lib.entries(registry) if "disposition" in e}
    assert disposed == RECORDED_DISPOSITIONS


def test_hosted_vacuous_files_are_registered(registry):
    # The list names real files: a rename must update it, never drop out of it.
    # A file an open decision keeps internal under the committed answer is an
    # ``od`` entry of the internal registry instead (empty in the export,
    # where the placed public registry lists every exported file).
    listed = {e["path"] for e in registry_lib.entries(registry)}
    listed |= registry_lib.od_entry_paths(ROOT)
    unlisted = HOSTED_VACUOUS - listed
    if not (Path(ROOT) / "edition" / "test" / "registry.internal.toml").is_file():
        # The public export: a file an open decision keeps out of it is not
        # in the tree and has no entry here; edition/test/test_od_registry.py
        # checks its registration in the internal tree.
        unlisted = {p for p in unlisted if (Path(ROOT) / p).exists()}
    assert unlisted == set(), sorted(unlisted)
    # LANE_LAUNCHERS are internal files; their registration is checked by
    # edition/test/test_internal_inventory.py.


def _export_of_public_registry(dest):
    """A tree shaped like the public export: the public registry, and one
    test file for every entry under a public root. Internal files are not
    exported, so no internal path is created."""
    (dest / "tests").mkdir(parents=True)
    shutil.copy(registry_lib.REGISTRY_PATH, dest / "tests" / "registry.toml")
    registry = registry_lib.load()
    public_roots = set(registry_lib.roots(registry))
    for e in registry_lib.entries(registry):
        if registry_lib.root_of(e["path"]) in public_roots:
            p = dest / e["path"]
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("def test_x():\n    pass\n")
    return dest


def test_public_inventory_reads_no_internal_path(tmp_path, monkeypatch):
    # Hosted mode: on the public export the inventory is complete from the
    # public registry alone. An entry for an internal file would be an entry
    # with no file there, so the public registry must list none.
    export = _export_of_public_registry(tmp_path / "export")
    # The internal tree's internal files and registry, present but poisoned:
    # reading either one fails the run.
    internal = export / "edition" / "test"
    internal.mkdir(parents=True)
    (internal / "registry.internal.toml").write_text("not = [valid toml\n")
    (internal / "test_internal_only.py").write_text("def test_x():\n    pass\n")
    opened = []
    real_open = builtins.open

    def recording_open(file, *args, **kwargs):
        opened.append(os.path.abspath(os.fspath(file)))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", recording_open)
    problems = public_inventory_problems(export)
    monkeypatch.setattr(builtins, "open", real_open)
    assert problems == []
    edition = os.path.abspath(export / "edition")
    assert [p for p in opened if p.startswith(edition + os.sep)] == []
    # Without the internal paths it is the same answer: nothing was read there.
    shutil.rmtree(export / "edition")
    assert public_inventory_problems(export) == []


def test_public_inventory_of_the_real_tree_is_complete():
    # In the internal tree, open-decision files are internal registry entries;
    # the export has no internal registry, so this set is empty there.
    assert public_inventory_problems(ROOT, registry_lib.od_entry_paths(ROOT)) == []


# --- planted defects ----------------------------------------------------------


def test_glob_file_missing_from_registry_fails(tmp_path):
    tree = _tree(tmp_path, "test/test_a.py", "test/test_b.py")
    reg = _doc(_entry("test/test_a.py", shard="s1"))
    problems = inventory_problems(reg, tree)
    assert problems == ["test/test_b.py: in the tree but not in tests/registry.toml"]
    # The same tree with the entry added is clean.
    reg["file"].append(_entry("test/test_b.py", shard="s1"))
    assert inventory_problems(reg, tree) == []


def test_registry_entry_without_file_fails(tmp_path):
    tree = _tree(tmp_path, "test/test_a.py")
    reg = _doc(_entry("test/test_a.py", shard="s1"), _entry("test/test_gone.py", shard="s1"))
    assert inventory_problems(reg, tree) == [
        "test/test_gone.py: registry entry but no such file in the tree"]


def test_hosted_vacuous_files_count_zero_toward_h(registry, tree):
    real = hosted_cases(registry, tree)
    # The R12c list, spelled out here so an emptied HOSTED_VACUOUS fails.
    vacuous = [f"test/test_sess_{n}.py" for n in ("09", "11", "12", "14", "15")] + [
        "test/test_context_scope.py", "test/test_prov_attribution_walk.py",
        "test/_batch2_tests.py"]
    assert real > 0
    # On the real registry none of them is on a hosted lane, and each still
    # executes on the trusted and Fargate lanes.
    lanes = inventory(registry, tree)
    for path in vacuous:
        assert "hosted" not in lanes[path], path
        assert {"trusted", "fargate"} <= set(lanes[path]), (path, lanes[path])
    # Planted: move every vacuous file onto lane H. The hosted count must not
    # change, because a hosted pass of these files executes nothing.
    planted = copy.deepcopy(registry)
    for e in planted["file"]:
        if e["path"] in vacuous:
            e["lane"] = "H"
    assert hosted_cases(planted, tree) == real
    # A non-vacuous file moved onto lane H does count: the check is not blind.
    other = next(e for e in planted["file"]
                 if e["lane"] == "T" and e["path"] not in vacuous and "disposition" not in e
                 and registry_lib.root_of(e["path"]) == "test")
    other["lane"] = "H"
    assert hosted_cases(planted, tree) == real + other["min_executed"]


def test_hosted_vacuous_file_alone_on_hosted_lane_executes_nowhere(tmp_path):
    # A vacuous file with no shard is not covered by its hosted lane.
    tree = _tree(tmp_path, "test/test_sess_09.py")
    problems = inventory_problems(_doc(_entry("test/test_sess_09.py")), tree)
    assert problems == ["test/test_sess_09.py: executes on no lane (no shard, no hosted lane)"]


def test_file_on_no_lane_fails(tmp_path):
    tree = _tree(tmp_path, "test/test_a.py", "test/ci/test_p.py")
    reg = _doc(_entry("test/test_a.py", lane="T"), _entry("test/ci/test_p.py", lane="I"))
    # test/ci is a hosted root, so the policy file runs; the T file has no shard.
    assert inventory_problems(reg, tree) == [
        "test/test_a.py: executes on no lane (no shard, no hosted lane)"]


def test_unrecorded_disposition_fails(tmp_path):
    tree = _tree(tmp_path, "test/test_a.py")
    reg = _doc(_entry("test/test_a.py", lane="T",
                      disposition={"kind": "parked", "reason": "parked for a while"}))
    problems = inventory_problems(reg, tree)
    assert len(problems) == 1 and "not one of the recorded dispositions" in problems[0], problems


def test_superseded_file_needs_executing_successors(tmp_path):
    tree = _tree(tmp_path, "test/test_procedure_run_integ.py", "test/test_split.py")
    disp = {"kind": "superseded", "reason": "split into parts", "superseded_by": ["test/test_split.py"]}
    reg = _doc(_entry("test/test_procedure_run_integ.py", lane="T", disposition=disp),
               _entry("test/test_split.py", lane="T"))
    assert inventory_problems(reg, tree) == [
        "test/test_procedure_run_integ.py: superseded by test/test_split.py, which executes on no lane",
        "test/test_split.py: executes on no lane (no shard, no hosted lane)",
    ]
    reg["file"][1]["shard"] = "s1"
    assert inventory_problems(reg, tree) == []


@pytest.mark.parametrize("entry,expected", [
    (_entry("test/test_a.py"), ["hosted"]),
    (_entry("test/test_a.py", lane="T", shard="s1"), ["fargate", "trusted"]),
    (_entry("test/test_a.py", lane="H?", shard="s1"), ["fargate", "trusted"]),
    (_entry("test/test_a.py", lane="I", shard="s1"), ["fargate"]),
    (_entry("test/ci/test_p.py", lane="I"), ["hosted"]),
    (_entry("ci/hydra/test_fargate_shards.py", lane="I"), ["hydra"]),
    (_entry("test/test_sess_09.py", shard="s1"), ["fargate", "trusted"]),
])
def test_lane_derivation(entry, expected):
    assert executing_lanes(entry, _doc(entry)) == expected


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
