# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Test roots (R13): every test file lives in exactly one registered root.

A test root is a directory that holds test files directly. Public roots are
listed in ``tests/registry.toml [roots]``; internal roots in
``edition/test/registry.internal.toml``, which the public export does not
carry (hosted mode). A file belongs to the root that is its own directory, so
a test in a new directory fails here until that directory is registered, and
no file can belong to two roots.

The roots named in ``[roots].hosted`` are run whole by the hosted workflow
``.github/workflows/test-roots.yml``; this module also checks that the
workflow runs exactly those roots. Which Fargate shard runs each file is
checked by the internal ``edition/test/test_lane_schedule.py``.
"""
import os
import sys
from pathlib import Path

import pytest
import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tests import registry_lib  # noqa: E402

HOSTED_WORKFLOW = Path(ROOT) / ".github" / "workflows" / "test-roots.yml"
PATHS_FILE = Path(ROOT) / "edition" / "PATHS"


def _plant(root, *rels):
    for rel in rels:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("def test_x():\n    pass\n")


def _internal_globs():
    # edition/PATHS lists the internal paths; absent in the public export.
    if not PATHS_FILE.is_file():
        return []
    return [line.strip() for line in PATHS_FILE.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")]


# --- coverage by root --------------------------------------------------------


def test_test_file_under_unregistered_root_fails(tmp_path):
    # A ci/trusted/test-like directory that neither registry names.
    _plant(tmp_path, "test/test_a.py", "ci/trusted/test/test_b.py", "ci/newlane/test/test_c.py")
    tree = registry_lib.discover_test_files(tmp_path)
    problems = registry_lib.root_problems(tree, ["test"], ["ci/trusted/test"])
    assert len(problems) == 1, problems
    assert "ci/newlane/test/test_c.py" in problems[0]
    # Registering the directory clears it.
    assert registry_lib.root_problems(tree, ["test"], ["ci/trusted/test", "ci/newlane/test"]) == []


def test_a_file_in_a_subdirectory_of_a_root_is_not_covered_by_the_parent(tmp_path):
    # Roots are not recursive: test/sub/ is its own root, never part of test/.
    _plant(tmp_path, "test/test_a.py", "test/sub/test_b.py")
    tree = registry_lib.discover_test_files(tmp_path)
    problems = registry_lib.root_problems(tree, ["test"], [])
    assert any("test/sub/test_b.py" in p for p in problems), problems


def test_a_root_listed_twice_or_holding_no_test_fails(tmp_path):
    _plant(tmp_path, "test/test_a.py")
    tree = registry_lib.discover_test_files(tmp_path)
    twice = registry_lib.root_problems(tree, ["test"], ["test"])
    assert any("more than once" in p for p in twice), twice
    dead = registry_lib.root_problems(tree, ["test", "test/gone"], [])
    assert any("test/gone" in p and "no test file" in p for p in dead), dead


def test_every_test_file_in_repo_falls_under_exactly_one_registered_root():
    public, internal = registry_lib.load_roots()
    assert public, "tests/registry.toml names no [roots]"
    tree = registry_lib.discover_test_files(ROOT)
    assert len(tree) > 200, "discovery found too few files; the glob is broken"
    assert registry_lib.root_problems(tree, public, internal) == []
    # Exactly one: the roots are disjoint, and each file's root is its directory.
    for path in tree:
        owners = [r for r in public + internal if registry_lib.root_of(path) == r]
        assert len(owners) == 1, (path, owners)


# --- public / internal split -------------------------------------------------


def test_public_registry_names_no_internal_root():
    # Hosted mode (public export): there is no internal registry and no
    # edition/PATHS, so a public root naming an internal directory would name
    # a directory the export lacks. In the internal tree the root must also be
    # outside every edition/PATHS glob and absent from the internal registry.
    public, internal = registry_lib.load_roots()
    for root in public:
        assert (Path(ROOT) / root).is_dir(), f"public root {root} is not a directory of this tree"
    assert registry_lib.internal_root_problems(public, internal, _internal_globs()) == []


@pytest.mark.parametrize("leaked", ["edition/test", "ci/trusted/test"])
def test_a_public_root_inside_an_internal_path_fails(leaked):
    problems = registry_lib.internal_root_problems(["test", leaked], [], ["edition/**", "ci/**"])
    assert len(problems) == 1 and leaked in problems[0], problems
    problems = registry_lib.internal_root_problems(["test", leaked], [leaked], [])
    assert len(problems) == 1 and leaked in problems[0], problems


def test_internal_registry_shape():
    path = registry_lib.INTERNAL_REGISTRY_PATH
    if path.is_file():
        assert registry_lib.validate_internal(registry_lib.load(path)) == []
    bad = {"schema_version": 1, "roots": {"paths": ["edition/test", "edition/test"]}}
    assert registry_lib.validate_internal(bad)
    assert registry_lib.validate_internal({"schema_version": 1, "roots": {"paths": []}})
    assert registry_lib.validate_internal({"schema_version": 1, "roots": {"paths": ["a"]}, "x": 1})


# --- hosted lane -------------------------------------------------------------


def test_hosted_roots_are_public_roots():
    registry = registry_lib.load()
    public = registry_lib.roots(registry)
    hosted = registry_lib.hosted_roots(registry)
    assert hosted, "no root is run by the hosted lane"
    assert set(hosted) <= set(public)
    bad = {"schema_version": 1, "baseline_run": "r", "roots": {"paths": ["test"], "hosted": ["test/ci"]},
           "file": registry["file"][:1]}
    assert any("hosted" in p for p in registry_lib.validate(bad))


def _workflow_pytest_targets(doc, job_id=None):
    """Path arguments of every ``python -m pytest`` line in a workflow's run
    steps (of job *job_id* only, when given)."""
    targets = []
    jobs = doc.get("jobs") or {}
    for job in ([jobs[job_id]] if job_id else jobs.values()):
        for step in job.get("steps") or []:
            for line in str(step.get("run", "")).splitlines():
                words = line.split()
                # -P keeps the checkout off sys.path (wave-6 1c re-review 5, R5-1).
                if words[1:2] == ["-P"]:
                    words = words[:1] + words[2:]
                if words[:3] == ["python", "-m", "pytest"]:
                    targets += [w for w in words[3:] if not w.startswith("-") and w != "no:cacheprovider"]
    return targets


def test_hosted_workflow_runs_exactly_the_hosted_roots():
    doc = yaml.safe_load(HOSTED_WORKFLOW.read_text(encoding="utf-8"))
    hosted = registry_lib.hosted_roots(registry_lib.load())
    assert sorted(_workflow_pytest_targets(doc, "test-roots")) == sorted(hosted)
    # Any other job (the H? promotion job, wave-6 1c re-review M-F) runs only
    # files inside those roots, so it adds no root of its own.
    for job_id in set(doc["jobs"]) - {"test-roots"}:
        for target in _workflow_pytest_targets(doc, job_id):
            assert registry_lib.root_of(target) in hosted, (job_id, target)


def test_a_workflow_that_drops_a_hosted_root_is_caught():
    doc = {"jobs": {"j": {"steps": [{"run": "python -m pytest -q -p no:cacheprovider test/ci"}]}}}
    assert sorted(_workflow_pytest_targets(doc)) != sorted(["test/ci", "test/edition_contract"])


def test_every_file_under_a_hosted_root_is_registered_lane_h():
    registry = registry_lib.load()
    hosted = set(registry_lib.hosted_roots(registry))
    for e in registry["file"]:
        if registry_lib.root_of(e["path"]) in hosted:
            assert e["lane"] == "H", e["path"]
            assert "unscheduled" not in e, f"{e['path']} is run by the hosted lane; clear unscheduled"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
