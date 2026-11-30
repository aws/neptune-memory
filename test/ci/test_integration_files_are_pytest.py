# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""R12d: a test file a runner executes as a plain script must be a real pytest file.

``test_all.py`` runs every suite not tagged ``PYTEST`` as ``python file.py``,
and ``run-shard.py`` does the same for a shard file with no ``import pytest``.
A file of pytest-style cases (``def test_*`` / ``class Test*``) that nothing
in the module calls then defines its cases and exits 0 having run none of
them (design.md "Tests that pass without running"; test-plan.md section 1,
convention 2).

The check is static (AST only, nothing is imported or run). A file is in
scope when:

- it is under a registered test root;
- a runner executes it as a plain script: ``test_all.py`` registers it with a
  tag other than ``PYTEST``, or a shard lists it and it has no
  ``import pytest``. The shard lists are the public generated
  ``tests/generated/trusted_shards.json`` plus, in the internal tree only,
  ``ci/fargate/nm-suite.json`` (``ci/**`` is not exported);
- it defines pytest-collectable cases and no module-level code names any of
  them (a legacy script whose ``__main__`` block or top level calls its own
  ``test_*`` functions runs them, prints its own result line, and is the R12
  wrapper's concern, not this one's).

Such a file must ``import pytest`` and end with a ``__main__`` block that
returns ``pytest.main([__file__])`` as the exit code.
"""
import ast
import json
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TEST_ALL = ROOT / "test" / "test_all.py"
NM_SUITE = ROOT / "ci" / "fargate" / "nm-suite.json"
TRUSTED_SHARDS = ROOT / "tests" / "generated" / "trusted_shards.json"
PUBLIC_REGISTRY = ROOT / "tests" / "registry.toml"
INTERNAL_REGISTRY = ROOT / "edition" / "test" / "registry.internal.toml"

_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _registered_roots(registries=(PUBLIC_REGISTRY, INTERNAL_REGISTRY)) -> list:
    """Test roots: ``[roots].paths`` of each registry that exists, in order.

    The registry shape is T104's: ``[roots]`` is a table whose ``paths`` list
    is the roots (``hosted`` is a subset of them, not more roots). A registry
    set that names no root fails loudly: an empty list would make the scan
    check nothing and pass (review B1).
    """
    roots = []
    for reg in registries:
        if not reg.is_file():
            continue
        entry = tomllib.loads(reg.read_text()).get("roots", {})
        paths = entry.get("paths", []) if isinstance(entry, dict) else []
        roots.extend(p for p in paths if p not in roots)
    assert roots, ("no test roots: none of "
                   + ", ".join(str(r) for r in registries)
                   + " has a non-empty [roots].paths, so the convention scan would check nothing")
    return roots


def _test_all_tags() -> dict:
    """{file basename: tag} for every entry in test_all.SUITES."""
    tree = ast.parse(TEST_ALL.read_text())
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == "SUITES"):
            return {e[0]: e[2] for e in ast.literal_eval(node.value)}
    raise AssertionError(f"{TEST_ALL} no longer defines SUITES")


def _is_internal_tree() -> bool:
    """True in the internal tree: it has ``edition/``, the export has not
    (the same discriminator the repo-identity checks use)."""
    return (ROOT / "edition").is_dir()


def _shard_files(trusted=TRUSTED_SHARDS, nm_suite=NM_SUITE,
                 internal_tree=None) -> set:
    """Entries a shard runner runs (every shard's file list), as written.

    ``tests/generated/trusted_shards.json`` (T05, generated from the public
    registry) is in every tree and is required: without it the shard half of
    the scan would silently check nothing. ``ci/fargate/nm-suite.json`` is
    internal (``ci/**`` is not exported); it adds the internal-lane files
    (public-export group F). It is required in the internal tree
    (``internal_tree``, default :func:`_is_internal_tree`), where a rename
    or move would otherwise shrink the scan to the public list unnoticed,
    and read only when present elsewhere.
    """
    data = json.loads(trusted.read_text())
    files = {f for shard in data["shards"] for f in shard.get("files", [])}
    assert files, f"{trusted} lists no shard files, so the shard scan would check nothing"
    if internal_tree is None:
        internal_tree = _is_internal_tree()
    if internal_tree:
        assert nm_suite.is_file(), (
            f"the internal shard list ci/fargate/nm-suite.json ({nm_suite}) "
            "is missing in the internal tree: the shard scan would check "
            "only the public shard list")
    if nm_suite.is_file():
        suite = json.loads(nm_suite.read_text())
        files |= {t for shard in suite["shards"] for t in shard.get("tests", [])}
    return files


def _repo_relative(entry: str) -> str:
    """A shard entry as a repo-relative path, as run-shard.resolve_test_path
    reads it: a bare name is a file of test/, an entry with a slash is
    repo-relative already."""
    return entry if "/" in entry else f"test/{entry}"


def _imports_pytest(tree) -> bool:
    return any(
        (isinstance(n, ast.Import) and any(a.name == "pytest" for a in n.names))
        or (isinstance(n, ast.ImportFrom) and n.module == "pytest")
        for n in ast.walk(tree))


def _has_main_block(tree) -> bool:
    return any(isinstance(n, ast.If) and "__main__" in ast.unparse(n.test) for n in tree.body)


def _has_pytest_main_block(tree) -> bool:
    """A top-level ``if __name__ == "__main__":`` whose body calls pytest.main."""
    for n in tree.body:
        if isinstance(n, ast.If) and "__main__" in ast.unparse(n.test):
            if any(isinstance(s, ast.Call) and ast.unparse(s.func) == "pytest.main"
                   for s in ast.walk(n)):
                return True
    return False


def _uncalled_cases(tree, source: str) -> set:
    """Collectable case names that a plain-script run of the module never runs.

    Empty when the module has no cases, or when it drives them itself:
    module-level code (a helper, the ``__main__`` block) names one, a case
    carries a decorator defined in the module (a legacy ``@test`` that runs
    it at definition), it calls ``unittest.main``, it uses globals() to find them,
    or it has a ``__main__`` block of its own that is not ``pytest.main``
    (a legacy script entry point, e.g. one whose cases run on import). Whether
    such a block really runs and reports cases is checked at run time by the
    R12 wrapper (``_execution_failure``), which fails a script that exits 0
    without a result line.
    """
    defs = [n for n in tree.body
            if (isinstance(n, _FUNCS) and n.name.startswith("test"))
            or (isinstance(n, ast.ClassDef) and n.name.startswith("Test"))]
    cases = {n.name for n in defs}
    if not cases or "globals()" in source or "unittest.main" in source:
        return set()
    if _has_main_block(tree) and not _has_pytest_main_block(tree):
        return set()
    # A decorator defined in this module (a legacy ``@test`` runner) drives
    # the case; pytest marks and aliases of them (needs_x = pytest.mark...)
    # do not.
    local_funcs = {n.name for n in tree.body if isinstance(n, _FUNCS)}
    for d in defs:
        for dec in d.decorator_list:
            root = dec.func if isinstance(dec, ast.Call) else dec
            if isinstance(root, ast.Name) and root.id in local_funcs:
                return set()
    for n in tree.body:
        if isinstance(n, _FUNCS + (ast.ClassDef,)) and n.name in cases:
            continue
        if any(isinstance(s, ast.Name) and s.id in cases for s in ast.walk(n)):
            return set()
    return cases


def _violations(base=ROOT, roots=None, tags=None, shards=None) -> list:
    """One line per in-scope file that is not a real pytest file."""
    roots = _registered_roots() if roots is None else roots
    tags = _test_all_tags() if tags is None else tags
    shards = _shard_files() if shards is None else shards
    shard_paths = {_repo_relative(e) for e in shards}
    bad = []
    for root in roots:
        rdir = base / root
        if not rdir.is_dir():
            continue
        for path in sorted(rdir.glob("test_*.py")):
            source = path.read_text()
            tree = ast.parse(source)
            imports = _imports_pytest(tree)
            # test_all.py SUITES name files in test/ by bare name; shard
            # entries are matched by repo-relative path, so a
            # "test/x.py" entry or an in-place edition/test entry is seen.
            in_test_dir = path.parent == base / "test"
            rel = path.relative_to(base).as_posix()
            script_run = (
                (in_test_dir and path.name in tags and tags[path.name] != "PYTEST")
                or (rel in shard_paths and not imports))
            if not script_run or not _uncalled_cases(tree, source):
                continue
            main = _has_pytest_main_block(tree)
            if imports and main:
                continue
            missing = [m for m, ok in (("import pytest", imports),
                                       ("__main__ pytest.main block", main)) if not ok]
            bad.append(f"{path.relative_to(base)}: missing {', '.join(missing)}")
    return bad


def test_every_test_file_under_registered_roots_imports_pytest_and_has_main_block():
    bad = _violations()
    assert not bad, ("script-run files whose cases a script run never executes:\n"
                     + "\n".join(bad))


_CLASS = "class TestA:\n    def test_a(self):\n        pass\n"
_FUNC = "def test_a():\n    pass\n"
_REAL = "import sys\nimport pytest\n" + _FUNC + (
    "\nif __name__ == '__main__':\n    sys.exit(pytest.main([__file__]))\n")


@pytest.mark.parametrize("tag,in_shard,body,flagged", [
    (None, False, _FUNC, True),                         # test_all script, no main
    ("FASTAPI", False, "import pytest\n" + _CLASS, True),  # imports pytest, no main
    ("PYTEST", True, _CLASS, True),                     # shard file, no import pytest
    ("PYTEST", True, "import pytest\n" + _CLASS, False),  # shard runs it with pytest
    ("PYTEST", False, _FUNC, False),                    # test_all runs it with pytest
    (None, False, _FUNC + "\nif __name__ == '__main__':\n    test_a()\n", False),
    (None, False, _REAL, False),
    (None, False, _REAL.replace("import pytest\n", ""), True),  # pytest.main, no import
    (None, False, "def test(f):\n    f()\n    return f\n\n@test\n" + _FUNC, False),
    ("KIRO_CLI", False, "import pytest\nneeds = pytest.mark.skipif(False, reason='x')\n"
                        "\n@needs\n" + _FUNC, True),  # a mark alias does not run it
], ids=["no-main", "pytest-no-main", "shard-no-import", "shard-pytest", "pytest-tag",
        "legacy-main", "real-pytest", "main-no-import", "legacy-decorator", "mark-alias"])
def test_check_classifies_planted_files(tmp_path, tag, in_shard, body, flagged):
    """The scan is not vacuous: planted holes are reported, real pytest files are not."""
    (tmp_path / "test").mkdir()
    (tmp_path / "test" / "test_planted.py").write_text(body)
    bad = _violations(base=tmp_path, roots=["test"], tags={"test_planted.py": tag},
                      shards={"test_planted.py"} if in_shard else set())
    assert bool(bad) is flagged, bad


# ── N4 (review t104-t03-rr): shard entries match by repo-relative path ───────

@pytest.mark.parametrize("entry", ["test/test_planted.py", "test_planted.py"])
def test_shard_entry_for_a_test_dir_file_is_matched_in_either_form(tmp_path, entry):
    # A repo-relative "test/x.py" entry hid the file from the bare-name match.
    (tmp_path / "test").mkdir()
    (tmp_path / "test" / "test_planted.py").write_text(_CLASS)
    bad = _violations(base=tmp_path, roots=["test"], tags={}, shards={entry})
    assert bad, entry


def test_shard_entry_outside_test_dir_is_checked(tmp_path):
    # nm-shard-14 runs edition/test files in place by repo-relative entry.
    (tmp_path / "edition" / "test").mkdir(parents=True)
    (tmp_path / "edition" / "test" / "test_planted.py").write_text(_FUNC)
    bad = _violations(base=tmp_path, roots=["edition/test"], tags={},
                      shards={"edition/test/test_planted.py"})
    assert bad == ["edition/test/test_planted.py: missing import pytest, "
                   "__main__ pytest.main block"]


def test_same_basename_elsewhere_does_not_match(tmp_path):
    # A bare entry names test/x.py only; edition/test/x.py is another file.
    (tmp_path / "edition" / "test").mkdir(parents=True)
    (tmp_path / "edition" / "test" / "test_planted.py").write_text(_FUNC)
    assert _violations(base=tmp_path, roots=["edition/test"], tags={},
                       shards={"test_planted.py"}) == []


# ── the shard lists (public-export group F) ──────────────────────────────────

def _write_json(path, data):
    path.write_text(json.dumps(data))
    return path


def test_shard_files_without_nm_suite_reads_the_public_list(tmp_path):
    # The public export has no ci/: the generated trusted list alone is read.
    trusted = _write_json(tmp_path / "trusted_shards.json",
                          {"shards": [{"id": "s1", "files": ["test/test_a.py"]}]})
    assert _shard_files(trusted, tmp_path / "absent.json",
                        internal_tree=False) == {"test/test_a.py"}


def test_shard_files_require_nm_suite_in_the_internal_tree(tmp_path):
    # L5: in the internal tree (it has edition/) a missing nm-suite.json
    # would shrink the scan to the public list without a word.
    trusted = _write_json(tmp_path / "trusted_shards.json",
                          {"shards": [{"id": "s1", "files": ["test/test_a.py"]}]})
    with pytest.raises(AssertionError, match="nm-suite.json"):
        _shard_files(trusted, tmp_path / "absent.json", internal_tree=True)


def test_internal_tree_is_told_by_the_edition_dir():
    assert _is_internal_tree() == (ROOT / "edition").is_dir()


def test_shard_files_add_nm_suite_when_present(tmp_path):
    trusted = _write_json(tmp_path / "trusted_shards.json",
                          {"shards": [{"id": "s1", "files": ["test/test_a.py"]}]})
    suite = _write_json(tmp_path / "nm-suite.json",
                        {"shards": [{"id": "s1", "tests": ["test_a.py", "edition/test/test_i.py"]}]})
    assert _shard_files(trusted, suite) == {"test/test_a.py", "test_a.py",
                                            "edition/test/test_i.py"}


def test_shard_files_require_the_public_list(tmp_path):
    with pytest.raises(FileNotFoundError):
        _shard_files(tmp_path / "absent.json", tmp_path / "absent2.json")
    empty = _write_json(tmp_path / "trusted_shards.json", {"shards": [{"id": "s1", "files": []}]})
    with pytest.raises(AssertionError, match="no shard files"):
        _shard_files(empty, tmp_path / "absent2.json")


def test_real_shard_lists_cover_every_public_shard_file():
    # Every file the generated public list schedules is in the scanned set,
    # in the internal tree as in the export.
    data = json.loads(TRUSTED_SHARDS.read_text())
    public = {f for shard in data["shards"] for f in shard["files"]}
    assert public and public <= _shard_files()


# ── the root list itself (B1): a registry with no usable roots must not
# turn the scan above into a pass that checked nothing ──────────────────────

_T104_REGISTRY = (
    'schema_version = 1\n\n[roots]\npaths = [\n  "test",\n  "test/ci",\n]\n'
    'hosted = ["test/ci"]\n')


def test_registered_roots_reads_the_roots_paths_list(tmp_path):
    # T104's shape: [roots] is a table with paths (scanned) and hosted (a
    # subset run by the hosted workflow). The keys are not roots.
    reg = tmp_path / "registry.toml"
    reg.write_text(_T104_REGISTRY)
    assert _registered_roots((reg, tmp_path / "absent.toml")) == ["test", "test/ci"]


def test_registered_roots_unions_both_registries(tmp_path):
    pub, internal = tmp_path / "registry.toml", tmp_path / "registry.internal.toml"
    pub.write_text(_T104_REGISTRY)
    internal.write_text('schema_version = 1\n\n[roots]\npaths = ["edition/test"]\n')
    assert _registered_roots((pub, internal)) == ["test", "test/ci", "edition/test"]


@pytest.mark.parametrize("body", [
    "schema_version = 1\n",                                   # no [roots] (T04's file)
    "schema_version = 1\n\n[roots]\npaths = []\n",          # empty paths
    "schema_version = 1\n\n[roots]\nhosted = [\"test/ci\"]\n",  # hosted only
], ids=["no-roots", "empty-paths", "hosted-only"])
def test_registry_that_yields_no_roots_fails(tmp_path, body):
    reg = tmp_path / "registry.toml"
    reg.write_text(body)
    with pytest.raises(AssertionError, match="no test roots"):
        _registered_roots((reg, tmp_path / "absent.toml"))


def test_no_registry_at_all_fails(tmp_path):
    with pytest.raises(AssertionError, match="no test roots"):
        _registered_roots((tmp_path / "a.toml", tmp_path / "b.toml"))


def test_the_real_registries_name_the_test_dir():
    # The scan's in-scope files all live in test/ (test_all.py SUITES and
    # nm-suite.json name files there); without it the check is vacuous.
    assert "test" in _registered_roots()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))


def test_every_wrapped_python_file_is_run_directly_by_the_trusted_shard():
    """The trusted shard runs a pytest wrapper's files directly only when
    every one of them satisfies exec_proof.uses_pytest_runner (it imports
    pytest and imports no harness); one file that does not leaves the whole
    wrapper as a script, and none of its files is counted (run 2026-11-29.5
    lost the KiroCrew suite that way)."""
    sys.path.insert(0, str(ROOT))
    from tests import exec_proof

    doc = json.loads(TRUSTED_SHARDS.read_text())
    shards = doc["shards"] if isinstance(doc, dict) and "shards" in doc else doc
    wrapped = sorted({f for s in shards for f in s.get("wrapped", []) if f.endswith(".py")})
    assert wrapped, "trusted_shards.json lists no wrapped Python file"
    bad = [f for f in wrapped
           if not exec_proof.uses_pytest_runner((ROOT / f).read_text(encoding="utf-8"))]
    assert bad == [], ("wrapped files the trusted shard would not run as pytest "
                       f"(add `import pytest`): {bad}")
