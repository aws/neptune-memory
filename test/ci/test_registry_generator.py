# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Hosted-mode tests of the registry generator tests/registry_gen.py (R13, R20).

The public tree generates the GitHub unit-h matrix and the trusted-lane shard
lists from tests/registry.toml alone. These tests run the generator in a copy
of the public inputs with no internal path present, and check that it reads
none, that the committed outputs are current, and that every public test file
is registered exactly once across the registries.
"""
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import registry_gen, registry_lib  # noqa: E402

GEN = ROOT / "tests" / "registry_gen.py"
INTERNAL_PREFIXES = ("edition/", "ci/")

# Runs the generator with an audit hook that records every path it opens, so
# the test sees reads, not just the outputs.
_AUDIT_RUNNER = """
import json, os, runpy, sys
opened = []
def hook(event, args):
    if event == "open" and isinstance(args[0], (str, bytes, os.PathLike)):
        opened.append(os.fsdecode(args[0]))
sys.addaudithook(hook)
sys.argv = [sys.argv[1]] + sys.argv[3:]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
except SystemExit as exc:
    code = exc.code or 0
else:
    code = 0
with open(os.environ["NM_OPENED_LOG"], "w") as fh:
    json.dump(opened, fh)
sys.exit(code)
"""


def _public_tree(tmp_path):
    """A copy of the generator's public inputs and outputs; no internal path."""
    root = tmp_path / "public"
    for rel in ("tests/registry.toml", "tests/registry_gen.py",
                registry_gen.UNIT_H_MATRIX, registry_gen.TRUSTED_SHARDS):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, root / rel)
    return root


def _run_hosted(root, tmp_path, *args):
    log = tmp_path / "opened.json"
    env = dict(os.environ, NM_OPENED_LOG=str(log), PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.run(
        [sys.executable, "-c", _AUDIT_RUNNER, str(root / "tests" / "registry_gen.py"), "--",
         "--root", str(root), *args],
        capture_output=True, text=True, env=env, timeout=120)
    opened = json.loads(log.read_text())
    rel = []
    for p in opened:
        try:
            rel.append(Path(p).resolve().relative_to(root.resolve()).as_posix())
        except ValueError:
            continue
    return proc, rel


def test_unit_h_matrix_generated_from_public_registry_only(tmp_path):
    root = _public_tree(tmp_path)
    proc, opened = _run_hosted(root, tmp_path)  # default mode: hosted (no internal registry)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not [p for p in opened if p.startswith(INTERNAL_PREFIXES)], opened
    assert "tests/registry.toml" in opened
    # The committed matrix is exactly what the public registry generates.
    want = registry_gen.unit_h_matrix(registry_lib.load())
    assert json.loads((ROOT / registry_gen.UNIT_H_MATRIX).read_text()) == want


def test_hosted_mode_writes_only_public_outputs(tmp_path):
    root = _public_tree(tmp_path)
    for rel in (registry_gen.UNIT_H_MATRIX, registry_gen.TRUSTED_SHARDS):
        (root / rel).unlink()
    proc, opened = _run_hosted(root, tmp_path, "--write")
    assert proc.returncode == 0, proc.stderr
    written = sorted(p.relative_to(root).as_posix() for p in root.rglob("*.json"))
    assert written == sorted([registry_gen.TRUSTED_SHARDS, registry_gen.UNIT_H_MATRIX])
    for rel in written:
        assert (root / rel).read_text() == (ROOT / rel).read_text()


def test_hosted_check_fails_when_registry_drifts(tmp_path):
    root = _public_tree(tmp_path)
    reg = root / "tests" / "registry.toml"
    text = reg.read_text()
    # Move one hosted file to the trusted-only lane: the matrix must change.
    old = 'path = "test/ci/test_tools_lock.py"\nlane = "H"'
    assert old in text
    reg.write_text(text.replace(old, 'path = "test/ci/test_tools_lock.py"\nlane = "T"'))
    proc, _ = _run_hosted(root, tmp_path, "--check")
    assert proc.returncode == 1
    assert "test/ci/test_tools_lock.py" in proc.stdout
    assert "stale" in proc.stderr


def test_committed_hosted_outputs_are_current():
    assert registry_gen.drift(ROOT, "hosted") == []


def test_every_public_file_once_in_combined_registry():
    public = registry_lib.load()
    internal_path = ROOT / registry_gen.INTERNAL_REGISTRY
    internal = tomllib.loads(internal_path.read_text()) if internal_path.is_file() else None
    entries = registry_gen.combined_entries(public, internal)
    paths = [e["path"] for e in entries]
    public_roots = set(registry_lib.roots(public))
    tree_public = [p for p in registry_lib.discover_test_files(ROOT)
                   if registry_lib.root_of(p) in public_roots]
    assert tree_public
    for p in tree_public:
        assert paths.count(p) == 1, p


def test_combined_registry_rejects_a_duplicate_and_an_internal_entry_for_a_public_file():
    public = {"roots": {"paths": ["test"]},
              "file": [{"path": "test/test_a.py"}]}
    internal = {"roots": {"paths": ["edition/test"]},
                "file": [{"path": "test/test_a.py"}, {"path": "test/test_b.py"}]}
    with pytest.raises(registry_gen.GeneratorError) as exc:
        registry_gen.combined_entries(public, internal)
    msg = str(exc.value)
    assert "test/test_a.py: listed more than once" in msg
    assert "test/test_b.py: an internal registry entry names a public file" in msg


def test_unit_h_matrix_holds_only_hosted_lanes_with_floors():
    public = registry_lib.load()
    matrix = registry_gen.unit_h_matrix(public)
    listed = {i["path"]: i for g in matrix["groups"].values() for i in g}
    by_path = {e["path"]: e for e in registry_lib.entries(public)}
    for path, item in listed.items():
        assert by_path[path]["lane"] in registry_gen.HOSTED_LANES
        # The hosted floor: an H/T file's hosted_min_executed, else min_executed.
        e = by_path[path]
        assert item["min_executed"] == e.get("hosted_min_executed", e["min_executed"])
    public_roots = set(registry_lib.roots(public))
    for e in registry_lib.entries(public):
        hosted = e["lane"] in registry_gen.HOSTED_LANES and registry_lib.root_of(e["path"]) in public_roots
        assert (e["path"] in listed) == hosted, e["path"]
    assert matrix["matrix"]["group"] == list(matrix["groups"])


def test_trusted_shards_never_drop_a_scheduled_public_file():
    public = registry_lib.load()
    out = registry_gen.trusted_shards(public)
    on = {}
    for s in out["shards"]:
        for p in s["files"] + s.get("wrapped", []):
            on.setdefault(p, []).append(s["id"])
    public_roots = set(registry_lib.roots(public))
    for e in registry_lib.entries(public):
        want = (e.get("shard") and e["lane"] in registry_gen.TRUSTED_LANES
                and registry_lib.root_of(e["path"]) in public_roots)
        if want:
            assert on.get(e["path"]) == [e["shard"]], e["path"]
        else:
            assert e["path"] not in on, e["path"]
        if e["lane"] == "I":
            assert e["path"] not in on


def test_unit_h_matrix_holds_an_h_t_file_to_its_hosted_floor():
    # Per-part floors (test-plan, H/T row): the hosted lane holds the hosted
    # part's floor; the trusted shard list keeps the whole-file min_executed.
    e = {"path": "test/test_split.py", "lane": "H/T", "shard": "nm-shard-1", "harness": "none",
         "kiro_auth": False, "supervisor": False, "needs_claude": False,
         "needs_kirocrew": False, "needs_neptune": True, "min_executed": 9,
         "hosted_min_executed": 6, "baseline": "new"}
    doc = {"schema_version": 1, "baseline_run": "r", "roots": {"paths": ["test"], "hosted": []},
           "file": [e, {**e, "path": "test/test_whole.py", "lane": "H"}]}
    doc["file"][1].pop("hosted_min_executed")
    matrix = registry_gen.unit_h_matrix(doc)
    assert matrix["groups"]["test"] == [{"path": "test/test_split.py", "min_executed": 6},
                                         {"path": "test/test_whole.py", "min_executed": 9}]
