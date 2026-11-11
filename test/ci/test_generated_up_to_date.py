# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The generated-up-to-date check, split by tree (R13, R27; design 5.5).

tests/check_generated.py runs every generator whose inputs the tree under test
holds and fails on any difference from the committed outputs. Hosted mode (the
GitHub PR check) regenerates only the outputs of public inputs; internal mode
(internal and vendoring CRs) also checks nm-suite.json.

The tests build a small synthetic tree (public registry, internal registry,
infra file) so they run in the public export too, where no internal file
exists. The check under test is always this tree's tests/check_generated.py,
pointed at the synthetic tree with --root.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import registry_gen  # noqa: E402

CHECK = ROOT / "tests" / "check_generated.py"
INTERNAL_PREFIXES = ("edition/", "ci/")

# Runs the check with an audit hook recording every path it opens (data files
# and imported modules alike), so a test sees what hosted mode reads.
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
    code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
else:
    code = 0
with open(os.environ["NM_OPENED_LOG"], "w") as fh:
    json.dump(opened, fh)
sys.exit(code)
"""

_FLAGS = """\
harness = "none"
kiro_auth = false
supervisor = false
needs_claude = false
needs_kirocrew = false
needs_neptune = false
"""

PUBLIC_REGISTRY = f"""\
schema_version = 1
[roots]
paths = ["test/ci"]
hosted = ["test/ci"]

[[file]]
path = "test/ci/test_a.py"
lane = "H"
shard = "nm-shard-1"
{_FLAGS}min_executed = 3
baseline = "new"

[[file]]
path = "test/ci/test_b.py"
lane = "H"
shard = "nm-shard-2"
{_FLAGS}min_executed = 2
baseline = "new"
"""

INTERNAL_REGISTRY = f"""\
schema_version = 1
[roots]
paths = ["edition/test"]

[[file]]
path = "edition/test/test_c.py"
lane = "I"
shard = "nm-shard-2"
{_FLAGS}min_executed = 1
baseline = "new"
"""

INFRA = {
    "suite": "nm-synthetic",
    "description": "synthetic suite - {shard_count} shards",
    "excluded": [],
    "config": {"region": "us-west-2"},
    "shard_layout": [
        {"id": "nm-shard-1", "name": "one"},
        {"id": "nm-shard-2", "name": "two"},
    ],
}


def _tree(tmp_path, internal=True):
    """A synthetic tree whose committed outputs are current for its mode."""
    root = tmp_path / "tree"
    files = {registry_gen.PUBLIC_REGISTRY: PUBLIC_REGISTRY}
    if internal:
        files[registry_gen.INTERNAL_REGISTRY] = INTERNAL_REGISTRY
        files[registry_gen.INFRA] = json.dumps(INFRA, indent=2) + "\n"
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    mode = "internal" if internal else "hosted"
    for rel, text in registry_gen.outputs(root, mode).items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return root


def _run(root, tmp_path, *args):
    """Run the check on ``root``; return (process, repo-relative paths it opened)."""
    log = tmp_path / "opened.json"
    env = dict(os.environ, NM_OPENED_LOG=str(log), PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.run(
        [sys.executable, "-c", _AUDIT_RUNNER, str(CHECK), "--", "--root", str(root), *args],
        capture_output=True, text=True, env=env, timeout=120)
    opened = json.loads(log.read_text()) if log.is_file() else []
    rel = []
    for p in opened:
        path = Path(p).resolve()
        for base in (root.resolve(), ROOT.resolve()):
            try:
                rel.append(path.relative_to(base).as_posix())
                break
            except ValueError:
                continue
    return proc, rel


def _snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def _stale_suite(root):
    """Drop a file from a committed nm-suite.json shard (a hand edit)."""
    path = root / registry_gen.SUITE
    suite = json.loads(path.read_text())
    shard = next(s for s in suite["shards"] if s["id"] == "nm-shard-2")
    shard["tests"].remove("edition/test/test_c.py")
    path.write_text(registry_gen.render(suite), encoding="utf-8")


def test_current_tree_passes_in_both_modes(tmp_path):
    root = _tree(tmp_path)
    for mode in ("hosted", "internal"):
        proc, _ = _run(root, tmp_path, "--mode", mode)
        assert proc.returncode == 0, (mode, proc.stdout + proc.stderr)


def test_registry_edit_without_regen_fails_hosted(tmp_path):
    root = _tree(tmp_path, internal=False)
    reg = root / registry_gen.PUBLIC_REGISTRY
    # A floor is in no generated output: raising one needs no regeneration.
    reg.write_text(reg.read_text().replace("min_executed = 3", "min_executed = 4"))
    proc, _ = _run(root, tmp_path, "--mode", "hosted")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    # Moving a file to another shard does.
    reg.write_text(reg.read_text().replace('shard = "nm-shard-1"', 'shard = "nm-shard-2"'))
    proc, _ = _run(root, tmp_path, "--mode", "hosted")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert registry_gen.TRUSTED_SHARDS in proc.stdout
    assert "--mode hosted --write" in proc.stderr
    # Default mode in a tree without the internal registry is hosted.
    proc, _ = _run(root, tmp_path)
    assert proc.returncode == 1
    assert "hosted" in proc.stderr


def test_hosted_mode_never_regenerates_internal_outputs(tmp_path):
    root = _tree(tmp_path)
    _stale_suite(root)
    # A broken internal registry would make any internal generator fail.
    (root / registry_gen.INTERNAL_REGISTRY).write_text("not = [valid toml\n")
    before = _snapshot(root)
    proc, opened = _run(root, tmp_path, "--mode", "hosted")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _snapshot(root) == before, "the check wrote to the tree"
    assert not [p for p in opened if p.startswith(INTERNAL_PREFIXES)], opened
    assert registry_gen.PUBLIC_REGISTRY in opened


def test_internal_mode_detects_stale_nm_suite_shards(tmp_path):
    root = _tree(tmp_path)
    _stale_suite(root)
    before = _snapshot(root)
    proc, _ = _run(root, tmp_path, "--mode", "internal")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert f"a/{registry_gen.SUITE}" in proc.stdout
    assert "edition/test/test_c.py" in proc.stdout
    assert "--mode internal --write" in proc.stderr
    assert _snapshot(root) == before, "the check wrote to the tree"


def test_internal_mode_checks_public_outputs_too(tmp_path):
    root = _tree(tmp_path)
    reg = root / registry_gen.PUBLIC_REGISTRY
    old = 'path = "test/ci/test_b.py"\nlane = "H"\nshard = "nm-shard-2"'
    assert old in reg.read_text()
    reg.write_text(reg.read_text().replace(old, old.replace("nm-shard-2", "nm-shard-1")))
    proc, _ = _run(root, tmp_path, "--mode", "internal")
    assert proc.returncode == 1
    assert registry_gen.TRUSTED_SHARDS in proc.stdout


def test_internal_mode_without_internal_inputs_fails_closed(tmp_path):
    root = _tree(tmp_path, internal=False)
    proc, _ = _run(root, tmp_path, "--mode", "internal")
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert registry_gen.INTERNAL_REGISTRY in proc.stderr


def test_generator_error_is_reported_not_passed(tmp_path):
    root = _tree(tmp_path)
    # A shard the infra layout does not know: the generator refuses.
    reg = root / registry_gen.INTERNAL_REGISTRY
    reg.write_text(reg.read_text().replace('shard = "nm-shard-2"', 'shard = "nm-shard-9"'))
    proc, _ = _run(root, tmp_path, "--mode", "internal")
    assert proc.returncode == 2
    assert "nm-shard-9" in proc.stderr


def test_committed_outputs_are_current():
    """This tree's own committed outputs, in the mode its inputs allow."""
    proc = subprocess.run([sys.executable, str(CHECK)], capture_output=True, text=True,
                          cwd=ROOT, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
