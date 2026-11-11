# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Engine and embedding source of every T-lane graph file (R18; T15).

There is no public graph engine (design 2 "Graph engine"; OD-10). Under the
chosen option, OD-10(a), every trusted graph test runs against the local P8
engine container, which the task definition references only as
``<repo>@sha256:<ENGINE_IMAGE_DIGEST>``, never by a tag (design 5.6 "Graph
engine"). Most graph suites also embed through Bedrock Titan V2, and only a
few patch ``_embed`` for the whole file (design 2; tci 3).

R18 asks that the registry entry of every T-lane graph file say where its
engine image and embeddings come from, so this test holds the registry to:

- A T-lane graph file is an entry with lane ``T`` or ``H/T`` whose shard runs
  the engine (``needs_neptune = true``). Each one carries
  ``engine_image = "ENGINE_IMAGE_DIGEST"`` (the SSM parameter that pins the
  image; the schema allows no other value, so no tag can be recorded) and an
  ``embedding_source``.
- ``embedding_source = "patched"`` only when the file patches
  ``neptune_memory.graph._embed`` or ``neptune_memory.server._embed`` at
  module level, outside any function or class, so every case runs on the
  stub and none reaches Bedrock. Every other T-lane graph file says
  ``"bedrock-titan-v2"``: some case may embed through the trusted lane's task
  role. The two directions are both checked, so the column cannot claim a
  stub that is not there, nor hide one that is.
- No other entry carries either column: a hosted or internal-only file has no
  trusted-lane engine to name.

Both registries are read (``registry_lib.load_combined``): an internal entry
an open decision keeps internal (``od``) moves to the public registry with its
columns when the decision is answered public. In the public export the
internal registry is absent and only the public one is checked.
"""
import ast
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import registry_lib  # noqa: E402

#: Lanes whose files run on the trusted lane's engine shards.
T_LANES = ("T", "H/T")
#: The only engine_image value: the SSM parameter holding the P8 digest.
ENGINE_IMAGE = "ENGINE_IMAGE_DIGEST"
EMBED_PATCHED = "patched"
EMBED_BEDROCK = "bedrock-titan-v2"
#: Patch targets that replace the embedder for callers of graph and server.
EMBED_TARGETS = ("neptune_memory.graph._embed", "neptune_memory.server._embed")
COLUMNS = ("engine_image", "embedding_source")


def is_t_lane_graph_file(entry):
    """True for an entry the trusted lane runs on an engine shard."""
    return entry["lane"] in T_LANES and bool(entry["needs_neptune"])


def _constant_truth(test):
    """``True``/``False`` for an ``if``/``while`` test that is a constant
    (``if False:``, ``if 0:``), else None."""
    return bool(test.value) if isinstance(test, ast.Constant) else None


def _module_level_nodes(tree):
    """Every node of ``tree`` that runs at import: outside a function,
    lambda or class body, and outside a branch a constant test never takes
    (``if False:``, the ``else`` of ``if True:``; T167)."""
    stack = list(tree.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        yield node
        if isinstance(node, (ast.If, ast.While)):
            truth = _constant_truth(node.test)
            if truth is not None:
                stack.extend(node.body if truth else node.orelse)
                continue
        stack.extend(ast.iter_child_nodes(node))


def _is_embed_patch(node):
    """True for a call ``<alias>.patch("<EMBED_TARGETS>", ...)``."""
    if not isinstance(node, ast.Call) or not node.args:
        return False
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
    first = node.args[0]
    return name == "patch" and isinstance(first, ast.Constant) and first.value in EMBED_TARGETS


def _start_receiver(node):
    """The expression whose ``.start()`` *node* calls, or None."""
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "start"):
        return node.func.value
    return None


def patches_embed_module_wide(source):
    """True when ``source`` starts a ``patch("<EMBED_TARGETS>", ...)`` at
    import (``unittest.mock.patch`` under any alias). A patch inside a test,
    fixture or helper covers only some cases, so it does not count.

    The patch must take effect (T167): ``patch(...).start()``; a name bound
    to the patcher and ``.start()``ed; or a list/tuple of patchers that a
    module-level ``for`` loop starts. A patcher never started, started under
    a constant-false branch, or used as a ``with`` block that ends at import
    does not count."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    nodes = list(_module_level_nodes(tree))
    started_names = set()   # names whose .start() runs at import
    loop_started = set()    # iterables a module-level loop .start()s each item of
    for node in nodes:
        receiver = _start_receiver(node)
        if receiver is not None:
            if _is_embed_patch(receiver):
                return True  # patch(...).start()
            if isinstance(receiver, ast.Name):
                started_names.add(receiver.id)
        if isinstance(node, ast.For) and isinstance(node.target, ast.Name) \
                and isinstance(node.iter, ast.Name):
            body = list(_module_level_nodes(ast.Module(body=node.body, type_ignores=[])))
            if any(isinstance(_start_receiver(n), ast.Name)
                   and _start_receiver(n).id == node.target.id for n in body):
                loop_started.add(node.iter.id)
    for node in nodes:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1 \
                or not isinstance(node.targets[0], ast.Name):
            continue
        name, value = node.targets[0].id, node.value
        if _is_embed_patch(value) and name in started_names:
            return True
        if isinstance(value, (ast.List, ast.Tuple)) and name in loop_started \
                and any(_is_embed_patch(v) for v in value.elts):
            return True
    return False


def _patched(root, path):
    if not path.endswith(".py"):
        return False  # shell suites never patch the Python embedder
    return patches_embed_module_wide((Path(root) / path).read_text(encoding="utf-8"))


def engine_source_problems(registry, root=ROOT):
    """Problems of the engine/embedding columns; empty means R18 holds."""
    problems = []
    for e in registry_lib.entries(registry):
        path = e["path"]
        present = [c for c in COLUMNS if c in e]
        if not is_t_lane_graph_file(e):
            if present:
                problems.append(f"{path}: lane {e['lane']} with needs_neptune="
                                f"{str(e['needs_neptune']).lower()} is not a T-lane graph "
                                f"file and must not carry {', '.join(present)}")
            continue
        missing = [c for c in COLUMNS if c not in e]
        if missing:
            problems.append(f"{path}: T-lane graph file without {', '.join(missing)}")
            continue
        if e["engine_image"] != ENGINE_IMAGE:
            problems.append(f"{path}: engine_image must be {ENGINE_IMAGE!r}, "
                            f"not {e['engine_image']!r}")
        if not (Path(root) / path).is_file():
            problems.append(f"{path}: registered T-lane graph file is not in the tree")
            continue
        want = EMBED_PATCHED if _patched(root, path) else EMBED_BEDROCK
        if e["embedding_source"] != want:
            why = ("patches _embed at module level" if want == EMBED_PATCHED
                   else "has no module-level _embed patch")
            problems.append(f"{path}: embedding_source must be {want!r} "
                            f"(the file {why}), not {e['embedding_source']!r}")
    return problems


# --- fixtures for the checker -------------------------------------------------


def _entry(**over):
    e = {
        "path": "test/test_a.py", "lane": "T", "shard": "nm-shard-1", "harness": "none",
        "kiro_auth": False, "supervisor": False, "needs_claude": False,
        "needs_kirocrew": False, "needs_neptune": True, "min_executed": 1,
        "baseline": "new", "engine_image": ENGINE_IMAGE, "embedding_source": EMBED_BEDROCK,
    }
    e.update(over)
    return {k: v for k, v in e.items() if v is not None}


def _reg(*files):
    return {"schema_version": 1, "baseline_run": "r", "roots": {"paths": ["test"]},
            "file": list(files)}


def _tree(tmp_path, files):
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return tmp_path


MODULE_PATCH = (
    "import unittest.mock as _um\n"
    "_p = _um.patch(\"neptune_memory.graph._embed\", return_value=[0.1] * 1024)\n"
    "_p.start()\n"
)
CASE_PATCH = (
    "from unittest.mock import patch\n"
    "def test_x():\n"
    "    with patch(\"neptune_memory.graph._embed\", return_value=[0.0]):\n"
    "        pass\n"
)


# --- the real registry ----------------------------------------------------------


def test_every_t_lane_graph_file_names_engine_and_embedding_source():
    registry = registry_lib.load_combined(ROOT)
    problems = engine_source_problems(registry)
    assert not problems, "\n".join(problems)
    graph_files = [e for e in registry_lib.entries(registry) if is_t_lane_graph_file(e)]
    # Non-vacuous: today's T lane holds about 100 graph files (design 2).
    assert len(graph_files) >= 90, len(graph_files)
    assert {e["embedding_source"] for e in graph_files} == {EMBED_PATCHED, EMBED_BEDROCK}


def test_schema_accepts_the_columns_and_only_their_values():
    assert not registry_lib.validate(_reg(_entry()))
    assert not registry_lib.validate(_reg(_entry(embedding_source=EMBED_PATCHED)))
    assert registry_lib.validate(_reg(_entry(engine_image="neptune-sidecar-latest")))
    assert registry_lib.validate(_reg(_entry(engine_image="sha256:" + "a" * 64)))
    assert registry_lib.validate(_reg(_entry(embedding_source="titan")))


# --- the checker ----------------------------------------------------------------


def test_a_t_lane_graph_file_without_the_columns_fails(tmp_path):
    root = _tree(tmp_path, {"test/test_a.py": "x = 1\n"})
    for col in COLUMNS:
        problems = engine_source_problems(_reg(_entry(**{col: None})), root)
        assert any("test/test_a.py" in p and col in p for p in problems), problems


def test_an_h_t_graph_file_needs_the_columns_too(tmp_path):
    root = _tree(tmp_path, {"test/test_a.py": "x = 1\n"})
    problems = engine_source_problems(
        _reg(_entry(lane="H/T", engine_image=None, embedding_source=None)), root)
    assert any("without engine_image, embedding_source" in p for p in problems), problems


def test_a_wrong_engine_value_fails_the_checker(tmp_path):
    root = _tree(tmp_path, {"test/test_a.py": "x = 1\n"})
    problems = engine_source_problems(_reg(_entry(engine_image="latest")), root)
    assert any("engine_image must be" in p for p in problems), problems


def test_patched_needs_a_module_level_patch(tmp_path):
    root = _tree(tmp_path, {"test/test_a.py": CASE_PATCH})
    problems = engine_source_problems(_reg(_entry(embedding_source=EMBED_PATCHED)), root)
    assert any("must be 'bedrock-titan-v2'" in p for p in problems), problems


def test_a_module_level_patch_must_say_patched(tmp_path):
    root = _tree(tmp_path, {"test/test_a.py": MODULE_PATCH})
    problems = engine_source_problems(_reg(_entry()), root)
    assert any("must be 'patched'" in p for p in problems), problems
    assert not engine_source_problems(_reg(_entry(embedding_source=EMBED_PATCHED)), root)


def test_a_shell_suite_is_never_patched(tmp_path):
    root = _tree(tmp_path, {"bin/tmux/test-a.sh": "neptune_memory.graph._embed\n"})
    e = _entry(path="bin/tmux/test-a.sh", embedding_source=EMBED_PATCHED)
    problems = engine_source_problems(_reg(e), root)
    assert any("must be 'bedrock-titan-v2'" in p for p in problems), problems


def test_columns_outside_the_t_lane_graph_files_fail(tmp_path):
    root = _tree(tmp_path, {"test/test_a.py": "x = 1\n"})
    for over in ({"lane": "H"}, {"lane": "H?"}, {"lane": "I"}, {"lane": "H/I"},
                 {"needs_neptune": False}):
        problems = engine_source_problems(_reg(_entry(**over)), root)
        assert any("must not carry engine_image, embedding_source" in p
                   for p in problems), (over, problems)


def test_a_missing_file_fails(tmp_path):
    problems = engine_source_problems(_reg(_entry()), tmp_path)
    assert any("not in the tree" in p for p in problems), problems


def test_detector_reads_the_patch_forms_the_tree_uses():
    # The forms of test_025, test_031 (a list of patches, then a loop of
    # .start()) and a ``from unittest import mock`` alias.
    assert patches_embed_module_wide(MODULE_PATCH)
    assert patches_embed_module_wide(
        "import unittest.mock as _um\n"
        "_ps = [_um.patch(\"neptune_memory.server._embed\", return_value=[0.1])]\n"
        "for _p in _ps:\n    _p.start()\n")
    assert patches_embed_module_wide(
        "from unittest import mock\n"
        "if True:\n    mock.patch(\"neptune_memory.graph._embed\").start()\n")
    # Not module-wide: inside a test, a fixture, a class, or another target.
    assert not patches_embed_module_wide(CASE_PATCH)
    assert not patches_embed_module_wide(
        "import pytest\nfrom unittest import mock\n@pytest.fixture\ndef f():\n"
        "    with mock.patch(\"neptune_memory.server._embed\"):\n        yield\n")
    assert not patches_embed_module_wide(
        "from unittest import mock\nclass T:\n"
        "    p = mock.patch(\"neptune_memory.graph._embed\")\n")
    assert not patches_embed_module_wide(
        "from unittest import mock\nmock.patch(\"neptune_memory.graph._embed_node\")\n")
    assert not patches_embed_module_wide("def (:\n")


@pytest.mark.parametrize("source", (
    # T167 (wave6-2 review L3): a patch that never takes effect is no stub.
    # A patcher made but never started:
    "import unittest.mock as _um\n"
    "_p = _um.patch(\"neptune_memory.graph._embed\", return_value=[0.1])\n",
    # started only under a branch that never runs:
    "import unittest.mock as _um\n"
    "if False:\n    _um.patch(\"neptune_memory.graph._embed\").start()\n",
    "import unittest.mock as _um\n"
    "_p = _um.patch(\"neptune_memory.graph._embed\")\n"
    "if 0:\n    _p.start()\n",
    "import unittest.mock as _um\n"
    "if True:\n    pass\nelse:\n    _um.patch(\"neptune_memory.server._embed\").start()\n",
    # a list of patchers nobody starts, or a loop that starts another list:
    "import unittest.mock as _um\n"
    "_ps = [_um.patch(\"neptune_memory.server._embed\")]\n",
    "import unittest.mock as _um\n"
    "_ps = [_um.patch(\"neptune_memory.server._embed\")]\n_qs = []\n"
    "for _p in _qs:\n    _p.start()\n",
    # started only inside a function nobody calls at import:
    "import unittest.mock as _um\n"
    "_p = _um.patch(\"neptune_memory.graph._embed\")\n"
    "def setup():\n    _p.start()\n",
    # a context manager at module level ends before any test runs:
    "import unittest.mock as _um\n"
    "with _um.patch(\"neptune_memory.graph._embed\"):\n    pass\n",
))
def test_a_patch_that_never_takes_effect_does_not_count(source):
    assert not patches_embed_module_wide(source)


def test_the_live_start_forms_still_count():
    assert patches_embed_module_wide(
        "from unittest import mock\n"
        "_p = mock.patch(\"neptune_memory.graph._embed\")\n"
        "if True:\n    _p.start()\n")
    assert patches_embed_module_wide(
        "import unittest.mock as _um\n"
        "_ps = (_um.patch(\"neptune_memory.server._embed\"),)\n"
        "for _p in _ps:\n    _p.start()\n")


def test_test_025_patches_both_embed_targets():
    # test_031 lines 36-39: server imports _embed into its own namespace, so
    # a file that patches only graph._embed leaves server._embed real when
    # another file in the shard imported server first (T167).
    src = (ROOT / "test" / "test_025_resource_versioning.py").read_text(encoding="utf-8")
    for target in EMBED_TARGETS:
        assert f'patch("{target}"' in src, target


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
