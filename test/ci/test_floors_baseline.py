# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The per-file floors baseline (R13, R12): ``tests/floors-baseline.toml``.

The count gate's floors (``min_executed``, and ``hosted_min_executed`` for an
H/T file) of registered files live in one baseline file that a test-adding
change does not edit. A file registered in a change still carries its floor
in its own registry entry (its collected count, ``registration_problems``)
until the next ``python tests/registry_gen.py --refresh-floors``, run per
release, moves it into the baseline and raises grown floors. A floor lives in
exactly one place; the merged view (``registry_lib.load``) is what every
gate reads, so every rule that held on the old inline floors holds on it.

Also here: the unit-h matrix is generated at check time, never committed,
and every generation is byte-identical.
"""
import copy
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tests import count_gate, registry_gen, registry_lib  # noqa: E402
from tests.fleet_env import GIT_MISSING, git_available, require_git, run_git  # noqa: E402

REG_HEAD = '''schema_version = 1
baseline_run = "run-1"

[roots]
paths = ["test"]

'''


def _block(path, *extra, lane="H"):
    lines = [f'path = "{path}"', f'lane = "{lane}"', 'harness = "none"', "kiro_auth = false",
             "supervisor = false", "needs_claude = false", "needs_kirocrew = false",
             "needs_neptune = false", *extra, 'baseline = "new"']
    return "[[file]]\n" + "\n".join(lines) + "\n"


def _floors(min_executed=None, hosted=None):
    text = "schema_version = 1\n"
    if min_executed:
        text += "\n[min_executed]\n" + "".join(f'"{p}" = {n}\n' for p, n in min_executed.items())
    if hosted:
        text += "\n[hosted_min_executed]\n" + "".join(f'"{p}" = {n}\n' for p, n in hosted.items())
    return text


def _tree(tmp_path, registry_text, floors_text=None):
    (tmp_path / "tests").mkdir(parents=True, exist_ok=True)
    (tmp_path / "tests" / "registry.toml").write_text(registry_text, encoding="utf-8")
    if floors_text is not None:
        (tmp_path / "tests" / "floors-baseline.toml").write_text(floors_text, encoding="utf-8")
    return tmp_path


# --- merge ----------------------------------------------------------------------


def test_load_merges_the_sibling_baseline(tmp_path):
    root = _tree(tmp_path, REG_HEAD + _block("test/test_a.py") + "\n"
                 + _block("test/test_b.py", "min_executed = 4"),
                 _floors({"test/test_a.py": 9}))
    doc = registry_lib.load(root / "tests" / "registry.toml")
    floors = {e["path"]: e["min_executed"] for e in doc["file"]}
    assert floors == {"test/test_a.py": 9, "test/test_b.py": 4}
    assert registry_lib.validate(doc) == []
    raw = registry_lib.load(root / "tests" / "registry.toml", floors=False)
    assert "min_executed" not in raw["file"][0]


def test_a_floor_in_two_places_fails(tmp_path):
    root = _tree(tmp_path, REG_HEAD + _block("test/test_a.py", "min_executed = 3"),
                 _floors({"test/test_a.py": 9}))
    with pytest.raises(registry_lib.FloorsError, match="both"):
        registry_lib.load(root / "tests" / "registry.toml")


def test_a_floor_for_an_unregistered_file_fails(tmp_path):
    root = _tree(tmp_path, REG_HEAD + _block("test/test_a.py"),
                 _floors({"test/test_a.py": 9, "test/test_gone.py": 2}))
    with pytest.raises(registry_lib.FloorsError, match="test/test_gone.py"):
        registry_lib.load(root / "tests" / "registry.toml")


def test_an_entry_with_no_floor_anywhere_is_invalid(tmp_path):
    root = _tree(tmp_path, REG_HEAD + _block("test/test_a.py"), _floors({}))
    doc = registry_lib.load(root / "tests" / "registry.toml")
    assert any("min_executed" in p for p in registry_lib.validate(doc))


@pytest.mark.parametrize("bad", [
    'schema_version = 2\n',
    'schema_version = 1\nextra = 1\n',
    'schema_version = 1\n[min_executed]\n"test/test_a.py" = true\n',
    'schema_version = 1\n[min_executed]\n"test/test_a.py" = 0\n',
    'schema_version = 1\n[min_executed]\n"test/test_a.py" = "9"\n',
])
def test_a_malformed_baseline_fails(tmp_path, bad):
    root = _tree(tmp_path, REG_HEAD + _block("test/test_a.py"), bad)
    with pytest.raises(registry_lib.FloorsError):
        registry_lib.load(root / "tests" / "registry.toml")


def test_an_open_decision_entry_keeps_its_floor_inline():
    # It moves between the registries with its block (registry_gen.od_placement),
    # so its floor must move with it.
    entry = tomllib.loads(_block("test/test_od.py"))["file"][0]
    doc = {"file": [dict(entry, od="OD-9")]}
    with pytest.raises(registry_lib.FloorsError, match="open-decision"):
        registry_lib.merge_floors(doc, tomllib.loads(_floors({"test/test_od.py": 2})))


def test_migration_kept_every_floor():
    # The baseline is the old inline floors moved, value for value: the merged
    # view equals the base revision's merged view wherever the base has a floor.
    if not os.environ.get("NM_REGISTRY_BASE_FILE"):
        require_git()  # the base is then read from git history
    try:
        _label, base = registry_lib.base_registry(ROOT, combined=True)
    except RuntimeError as exc:
        pytest.skip(str(exc))
    if base is None:
        pytest.skip("no base registry")
    head = registry_lib.load_combined(ROOT)
    assert registry_lib.history_problems(base, head) == []


# --- inline floors only on new registrations ------------------------------------


def test_an_existing_file_may_not_move_its_floor_back_inline():
    base = tomllib.loads(REG_HEAD + _block("test/test_a.py"))
    head = tomllib.loads(REG_HEAD + _block("test/test_a.py", "min_executed = 9"))
    problems = registry_lib.inline_floor_problems(base, head)
    assert len(problems) == 1 and "test/test_a.py" in problems[0], problems
    # A new file registers with its floor inline.
    new = tomllib.loads(REG_HEAD + _block("test/test_a.py") + "\n"
                        + _block("test/test_b.py", "min_executed = 2"))
    assert registry_lib.inline_floor_problems(base, new) == []
    # A floor that was inline at the base (not yet refreshed) may stay inline.
    assert registry_lib.inline_floor_problems(head, head) == []


def test_real_tree_inline_floors_are_new_registrations():
    if not os.environ.get("NM_REGISTRY_BASE_FILE"):
        require_git()  # the base is then read from git history
    try:
        _label, base = registry_lib.base_registry(ROOT, combined=True, merged=False)
    except RuntimeError as exc:
        pytest.skip(str(exc))
    head = registry_lib.combine(registry_lib.load(floors=False),
                                registry_lib.load_internal(floors=False))
    assert registry_lib.inline_floor_problems(base, head) == []


# --- lowering in the baseline is a drop, under the same rule --------------------


def test_lowering_a_baseline_floor_needs_a_new_floor_reason(tmp_path):
    reg = REG_HEAD + _block("test/test_a.py")
    base = registry_lib.merge_floors(tomllib.loads(reg), tomllib.loads(_floors({"test/test_a.py": 9})))
    head = registry_lib.merge_floors(tomllib.loads(reg), tomllib.loads(_floors({"test/test_a.py": 7})))
    assert any("lowered 9 -> 7" in p for p in registry_lib.history_problems(base, head))
    reasoned = registry_lib.merge_floors(
        tomllib.loads(REG_HEAD + _block("test/test_a.py", 'floor_reason = "two cases moved to test_c"')),
        tomllib.loads(_floors({"test/test_a.py": 7})))
    assert registry_lib.history_problems(base, reasoned) == []


def test_dropping_a_baseline_line_is_not_a_silent_pass(tmp_path):
    reg = REG_HEAD + _block("test/test_a.py")
    base = registry_lib.merge_floors(tomllib.loads(reg), tomllib.loads(_floors({"test/test_a.py": 9})))
    head = registry_lib.merge_floors(tomllib.loads(reg), tomllib.loads(_floors({})))
    assert registry_lib.validate(head) != []
    assert not count_gate.gate(head, {"test/test_a.py": 9}, base=base).ok


# --- refresh --------------------------------------------------------------------


def _refresh(root, *args):
    return subprocess.run([sys.executable, os.path.join(ROOT, "tests", "registry_gen.py"),
                           "--root", str(root), "--mode", "hosted", "--refresh-floors", *args],
                          capture_output=True, text=True)


def test_refresh_moves_inline_floors_into_the_baseline(tmp_path):
    root = _tree(tmp_path, REG_HEAD + _block("test/test_a.py") + "\n"
                 + _block("test/test_b.py", "min_executed = 4", lane="H/T")
                 .replace('baseline = "new"', 'hosted_min_executed = 2\nbaseline = "new"'),
                 _floors({"test/test_a.py": 9}))
    before = registry_lib.load(root / "tests" / "registry.toml")
    r = _refresh(root)
    assert r.returncode == 0, r.stdout + r.stderr
    raw = registry_lib.load(root / "tests" / "registry.toml", floors=False)
    assert not any(f in e for e in raw["file"] for f in registry_lib.FLOOR_FIELDS)
    after = registry_lib.load(root / "tests" / "registry.toml")
    assert after == before or [
        {k: e[k] for k in sorted(e)} for e in after["file"]] == [
        {k: e[k] for k in sorted(e)} for e in before["file"]]
    floors = tomllib.loads((root / "tests" / "floors-baseline.toml").read_text())
    assert floors["min_executed"] == {"test/test_a.py": 9, "test/test_b.py": 4}
    assert floors["hosted_min_executed"] == {"test/test_b.py": 2}
    # Idempotent: a second refresh changes no byte.
    texts = [(root / p).read_bytes() for p in ("tests/registry.toml", "tests/floors-baseline.toml")]
    assert _refresh(root).returncode == 0
    assert [(root / p).read_bytes() for p in ("tests/registry.toml", "tests/floors-baseline.toml")] == texts


def test_refresh_only_raises(tmp_path):
    root = _tree(tmp_path, REG_HEAD + _block("test/test_a.py") + "\n" + _block("test/test_b.py"),
                 _floors({"test/test_a.py": 9, "test/test_b.py": 5}))
    counts = tmp_path / "counts.json"
    counts.write_text(json.dumps({"test/test_a.py": 12, "test/test_b.py": 3}))
    base = registry_lib.load(root / "tests" / "registry.toml")
    r = _refresh(root, "--counts", str(counts))
    assert r.returncode == 0, r.stdout + r.stderr
    head = registry_lib.load(root / "tests" / "registry.toml")
    assert {e["path"]: e["min_executed"] for e in head["file"]} == {
        "test/test_a.py": 12, "test/test_b.py": 5}
    assert "test/test_b.py" in r.stderr  # a count below its floor is reported, never applied
    assert registry_lib.history_problems(base, head) == []


def test_refresh_refuses_a_count_for_an_unregistered_file(tmp_path):
    root = _tree(tmp_path, REG_HEAD + _block("test/test_a.py"), _floors({"test/test_a.py": 9}))
    counts = tmp_path / "counts.json"
    counts.write_text(json.dumps({"test/test_zz.py": 12}))
    before = (root / "tests" / "floors-baseline.toml").read_bytes()
    r = _refresh(root, "--counts", str(counts))
    assert r.returncode == 2 and "test/test_zz.py" in r.stderr
    assert (root / "tests" / "floors-baseline.toml").read_bytes() == before


def test_refresh_refuses_a_non_canonical_inline_floor(tmp_path):
    root = _tree(tmp_path, REG_HEAD + _block("test/test_a.py", "min_executed=9"), _floors({}))
    r = _refresh(root)
    assert r.returncode == 2 and "test/test_a.py" in r.stderr


def test_committed_baselines_are_canonical():
    # The committed baselines are in the form a refresh writes (sorted, one
    # line per file), so a refresh diff shows only real changes.
    public = Path(ROOT) / registry_gen.PUBLIC_FLOORS
    assert public.is_file(), "the public floors baseline is missing"
    for rel in (registry_gen.PUBLIC_FLOORS, registry_gen.INTERNAL_FLOORS):
        path = Path(ROOT) / rel
        if path.is_file():  # the internal one is absent from the public export
            text = path.read_text(encoding="utf-8")
            assert registry_gen.render_floors(rel, tomllib.loads(text)) == text, rel


def test_refresh_of_the_real_tree_only_moves_new_registrations():
    # A refresh with no counts changes no floor of the merged view.
    mode = registry_gen.default_mode(ROOT)
    texts = registry_gen.refresh_floors(ROOT, mode)
    scratch = Path(ROOT)  # read only: compare parsed views
    before = registry_lib.load_combined(scratch)
    pub = registry_lib.merge_floors(tomllib.loads(texts[registry_gen.PUBLIC_REGISTRY]),
                                    tomllib.loads(texts[registry_gen.PUBLIC_FLOORS]))
    internal = None
    if registry_gen.INTERNAL_REGISTRY in texts:
        internal = registry_lib.merge_floors(tomllib.loads(texts[registry_gen.INTERNAL_REGISTRY]),
                                             tomllib.loads(texts[registry_gen.INTERNAL_FLOORS]))
    after = registry_lib.combine(pub, internal)

    def view(doc):
        return {e["path"]: tuple(e.get(f) for f in registry_lib.FLOOR_FIELDS) for e in doc["file"]}
    assert view(after) == view(before)


# --- the unit-h matrix: generated at check time, deterministic -------------------


def test_unit_h_matrix_is_not_committed():
    # The HOSTED_OUTPUTS half needs no git, so it runs first; the tracked-file
    # half needs a git binary and is reported as skipped (not passed) without one.
    assert "tests/generated/unit_h_matrix.json" not in registry_gen.HOSTED_OUTPUTS
    if not git_available():
        pytest.skip(GIT_MISSING + ": HOSTED_OUTPUTS checked; git ls-files half not run")
    proc = run_git(["ls-files", "tests/generated/unit_h_matrix.json"], cwd=ROOT,
                   capture_output=True, text=True)
    if proc.returncode == 0:
        assert proc.stdout.strip() == ""


def test_generation_is_byte_identical():
    raw = registry_lib.load(floors=False)
    first = registry_gen.render(registry_gen.unit_h_matrix(copy.deepcopy(raw)))
    second = registry_gen.render(registry_gen.unit_h_matrix(registry_lib.load(floors=False)))
    assert first == second
    mode = registry_gen.default_mode(ROOT)
    assert registry_gen.outputs(ROOT, mode) == registry_gen.outputs(ROOT, mode)
    assert registry_gen.refresh_floors(ROOT, mode) == registry_gen.refresh_floors(ROOT, mode)


def test_unit_h_matrix_carries_no_floor():
    # The floors come from the merged registry at gate time; a matrix that
    # carried them would change on every floor raise.
    matrix = registry_gen.unit_h_matrix(registry_lib.load(floors=False))
    assert all(set(item) <= {"path", "via"} for g in matrix["groups"].values() for item in g)


def test_unit_h_matrix_needs_no_baseline(tmp_path):
    # The matrix reads the registry alone: a tree with no floors file still
    # selects the same files (the count gate then fails on the missing floors).
    root = tmp_path / "t"
    (root / "tests").mkdir(parents=True)
    shutil.copy(registry_lib.REGISTRY_PATH, root / "tests" / "registry.toml")
    a = registry_gen.unit_h_matrix(registry_lib.load(root / "tests" / "registry.toml", floors=False))
    assert a == registry_gen.unit_h_matrix(registry_lib.load(floors=False))


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
